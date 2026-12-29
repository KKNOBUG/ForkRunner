import json
import unittest
from datetime import datetime
from time import time_ns
from uuid import UUID
from xml.sax.saxutils import escape

from applications.mcp.services.drafts.generated import fixture_value
from applications.mcp.services.drafts.rules import safe_template
from applications.mcp.schemas.draft_schema import GeneratorFixtures
from applications.mcp.schemas.jmeter_schema import JmeterPreviewData
from applications.mcp.runtime.generators import is_imported_text
from applications.autotest.schemas.autotest_step_schema import StepVariablesBase
from applications.mcp.services.jmeter.functions import parse_jmeter_template
from applications.mcp.services.jmeter.parser import import_jmeter_preview
from applications.autotest.services.autotest_runtime.raw_text import render_raw_text
from applications.autotest.services.autotest_step_engine import StepExecutionContext
from applications.mcp.tests.test_jmeter_import import http, preview


def preview_request(body: str, initial: str = "", path: str = "/api") -> JmeterPreviewData:
    """生成含一个原始正文请求的测试计划并调用导入预览。

    :param body: 正文模板
    :param initial: 用户变量shared的初值
    :param path: 采样器请求路径
    :return: 转换后的平台草稿与提示
    """
    plan = f"""<jmeterTestPlan><hashTree>
      <TestPlan><elementProp name="TestPlan.user_defined_variables"><collectionProp name="Arguments.arguments">
        <elementProp elementType="Argument"><stringProp name="Argument.name">shared</stringProp>
        <stringProp name="Argument.value">{escape(initial)}</stringProp></elementProp>
      </collectionProp></elementProp></TestPlan><hashTree><ThreadGroup/><hashTree>
      <HTTPSamplerProxy testname="调用"><stringProp name="HTTPSampler.domain">example.test</stringProp>
        <stringProp name="HTTPSampler.path">{escape(path)}</stringProp><stringProp name="HTTPSampler.method">POST</stringProp>
        <boolProp name="HTTPSampler.postBodyRaw">true</boolProp>
        <elementProp name="HTTPsampler.Arguments"><collectionProp name="Arguments.arguments">
          <elementProp elementType="HTTPArgument"><stringProp name="Argument.value">{escape(body)}</stringProp></elementProp>
        </collectionProp></elementProp>
      </HTTPSamplerProxy><hashTree/></hashTree></hashTree></hashTree></jmeterTestPlan>"""
    return JmeterPreviewData.model_validate(import_jmeter_preview(plan.encode(), 1, [1], "example"))


class JmeterFunctionsTest(unittest.TestCase):
    def test_imported_and_previously_published_text(self) -> None:
        """核对新导入模板和历史发布模板保留日期与地址的文本格式。

        :return: 无
        """
        values = {"year": "2026", "month": "01", "day": "03", "ip": "192.0.2.3", "port": "8080"}
        variables = [StepVariablesBase(key=key, value=value) for key, value in values.items()]
        native = StepExecutionContext(1, "ordinary", initial_variables=variables)
        plain = StepExecutionContext(1, "MCP_USER", initial_variables=variables)
        published = StepExecutionContext(1, "MCP" + "A" * 40, initial_variables=variables)
        for template, expected in (("${year}-${month}-${day}", "2026-01-03"), ("${ip}:${port}", "192.0.2.3:8080")):
            with self.subTest(template=template):
                # 普通用例名称带MCP前缀时仍应遵循平台原生的算术和拼接规则。
                self.assertFalse(is_imported_text(template, plain))
                self.assertEqual(plain.resolve_placeholders(template), native.resolve_placeholders(template))
                converted = parse_jmeter_template(template).as_text()
                self.assertTrue(is_imported_text(converted, plain))
                self.assertTrue(is_imported_text(template, published))
                self.assertEqual(plain.resolve_placeholders(converted), expected)
                self.assertEqual(published.resolve_placeholders(template), expected)

    def test_body_detection_preserves_protocol_and_values(self) -> None:
        """验证原始正文在HTTP协议内区分JSON、XML和不可无损转换的文本。

        :return: 无
        """
        step = preview_request('  {"code":"${__RandomString(3,0,)}","v":[0,false,null],"empty":""}').scripts[0].steps[0]
        self.assertEqual(step.request_args_type, "json")
        self.assertEqual(StepExecutionContext(1, "test").resolve_placeholders(step.request_body),
                         {"code": "000", "v": [0, False, None], "empty": ""})
        xml = preview_request("<a>${__Random(1,1)}-${__Random(2,2)}</a>").scripts[0].steps[0]
        self.assertEqual(xml.step_type, "HTTP请求")
        self.assertEqual(xml.request_args_type, "xml")
        self.assertEqual(StepExecutionContext(1, "test").resolve_xml_placeholders(xml.request_text), "<a>1-2</a>")
        for text in ('{"a":1,"a":2}', '{"a": NaN}', '{"a":0,// comment\\n}', '[1,2]', 'plain', '<tag>'):
            with self.subTest(text=text):
                raw = preview_request(text).scripts[0].steps[0]
                self.assertEqual(raw.request_args_type, "raw")
                self.assertEqual(raw.request_text, text)
                self.assertIsNone(raw.request_body)

    def test_native_format_codes_and_offline_clock(self) -> None:
        """核对导入格式编号在原生引擎和MCP离线时钟中的含义。

        :return: 无
        """
        clock = GeneratorFixtures(clock_at="2024-02-29T01:02:03.456000+08:00")
        for pattern, code, expected in (
            ("yyyyMMdd", 21, "20240229"), ("yyyy-MM-dd", 22, "2024-02-29"), ("YMD", 21, "20240229"),
            ("HHmmss", 31, "010203"), ("HMS", 31, "010203"), ("HH:mm:ss", 32, "01:02:03"),
            ("yyyyMMddHHmmss", 41, "20240229010203"), ("yyyy-MM-dd HH:mm:ss", 42, "2024-02-29 01:02:03"),
        ):
            with self.subTest(pattern=pattern):
                template = parse_jmeter_template("${__time(" + pattern + ",)}").as_text()
                self.assertEqual(template, "${generate_datetime(fmt=" + str(code) + ")}")
                self.assertTrue(safe_template(template))
                value = {"function": "generate_datetime", "kwargs": {"fmt": code}, "value_key": "time"}
                self.assertEqual(fixture_value(value, clock, "script", "default"), expected)
                self.assertEqual(len(StepExecutionContext(1, "test").resolve_placeholders(template)), len(expected))
        self.assertFalse(safe_template("${generate_datetime(fmt=999)}"))
        self.assertFalse(safe_template("${generate_datetime_milliseconds(fmt=51)}"))
        self.assertEqual(parse_jmeter_template("${__time(yyMMdd,)}").converted, "${generate_datetime(fmt='%y%m%d')}")

    def test_generator_scope_and_limits(self) -> None:
        """核对专用生成器的来源、数值类型和非法参数回退。

        :return: 无
        """
        ctx = StepExecutionContext(1, "ordinary")
        legacy = "${generate_random_string(length=3, alphabet='0')}"
        from applications.mcp.services.operations.parameter_text import qualify_legacy_calls

        self.assertEqual(ctx.resolve_placeholders(legacy), legacy)
        trial = qualify_legacy_calls({"field": [legacy, "${generate_random_int(min_=3, max_=3)}"]})
        self.assertEqual(ctx.resolve_placeholders(trial), {"field": ["000", "3"]})
        self.assertEqual(StepExecutionContext(1, "MCP" + "A" * 40).resolve_placeholders(legacy), "000")
        self.assertEqual(ctx.resolve_placeholders("${mcp_generate_random_string(length=3, alphabet='0')}"), "000")
        for text in ("${mcp_generate_integer:generate_epoch_milliseconds()}",
                     "${mcp_generate_integer:mcp_generate_epoch_milliseconds()}"):
            self.assertIsInstance(ctx.resolve_placeholders(text), int)
        for text in ("${mcp_generate_random_string(length=4097)}", "${mcp_generate_epoch_milliseconds(divisor=0)}",
                     "${mcp_generate_literal_text(value=unknown())}", "${mcp_generate_uuid()}"):
            self.assertEqual(ctx.resolve_placeholders(text), text)
            self.assertFalse(safe_template(text))

    def test_serial_and_jmeter_interpolation(self) -> None:
        """验证流水号和带减号的JMeter文本保留拼接语义。

        :return: 无
        """
        serial = "${__time(yyyyMMdd,)}362000${__RandomString(14,1234567890,)}"
        expected = "${generate_datetime(fmt=21)}362000${mcp_generate_random_string(length=14)}"
        script = preview_request(serial, serial, "/api?serial=" + serial).scripts[0]
        self.assertEqual(script.case.session_variables[0]["value"], expected)
        self.assertEqual(script.steps[0].request_text, expected)
        self.assertEqual(script.steps[0].request_params[0]["value"], expected)
        self.assertTrue(safe_template(expected))
        context = StepExecutionContext(1, "test")
        self.assertRegex(context.resolve_placeholders(expected), r"^\d{8}362000\d{14}$")
        for alphabet in ("00123456789", "0123456789abcdef", "000"):
            text = parse_jmeter_template("${__RandomString(14," + alphabet + ",)}").as_text()
            self.assertIn(f"alphabet={alphabet!r}", text)
        # 同形原生函数的行为由test_native_compatibility对照master校验。
        single = parse_jmeter_template("${__Random(3,3)}+1").as_text()
        self.assertEqual(context.resolve_placeholders(single), "3+1")
        text = parse_jmeter_template("${__Random(3,3)}-${__Random(2,2)}").as_text()
        self.assertEqual(context.resolve_placeholders(text), "3-2")
        legacy = "${generate_datetime(fmt='%Y%m%d')}${generate_literal_text(value='362000')}${generate_random_string(length=14, alphabet='1234567890')}"
        self.assertTrue(safe_template(legacy))
        published = StepExecutionContext(1, "MCP" + "F" * 40)
        self.assertRegex(published.resolve_placeholders(legacy), r"^\d{8}362000\d{14}$")

    def test_json_body_and_session_evaluation(self) -> None:
        """验证样本所用函数按原格式发送且初始化变量只生成一次。

        :return: 无
        """
        initial = "${__UUID()}"
        body = json.dumps({
            "day": "${__time(yyyyMMdd,)}",
            "clock": "${__time(HHmmss,)}",
            "stamp": "${__time(yyyyMMddHHmmssSSS,)}",
            "id": "${__RandomString(14,0,)}${__RandomString(6,a,)}",
            "range": "${__Random(-8,-2,)}",
            "shared": "${shared}",
            "per_request": "${__UUID()}",
        })
        script = preview_request(body, initial).scripts[0]
        step = script.steps[0]
        self.assertFalse(step.step_is_skipped)
        self.assertEqual(step.request_args_type, "json")
        self.assertIsNone(step.request_text)
        self.assertNotIn("${__", json.dumps(step.request_body))
        self.assertIn("${", json.dumps(step.request_body))
        variables = [StepVariablesBase.model_validate(item) for item in script.case.session_variables]
        context = StepExecutionContext(1, "test", initial_variables=variables)
        results = [context.resolve_placeholders(step.request_body) for _ in range(2)]
        for result in results:
            datetime.strptime(result["day"], "%Y%m%d")
            datetime.strptime(result["clock"], "%H%M%S")
            self.assertRegex(result["stamp"], r"^\d{17}$")
            self.assertEqual(result["id"], "0" * 14 + "a" * 6)
            self.assertIn(int(result["range"]), range(-8, -1))
            self.assertEqual(UUID(result["shared"]).version, 4)
        self.assertEqual(results[0]["shared"], results[1]["shared"])
        self.assertNotEqual(results[0]["per_request"], results[1]["per_request"])

    def test_epoch_units(self) -> None:
        """验证无格式时间和按一千整除的时间戳单位。

        :return: 无
        """
        start = time_ns() // 1_000_000
        template = parse_jmeter_template("${__time()}|${__time(/1000,)}")
        self.assertFalse(template.unsupported)
        millis, seconds = map(int, render_raw_text(template.converted, None, lambda _: None).split("|"))
        end = time_ns() // 1_000_000
        self.assertTrue(start <= millis <= end)
        self.assertTrue(start // 1000 <= seconds <= end // 1000)

    def test_query_function_has_a_runtime_value(self) -> None:
        """验证查询参数中的函数在执行前解析。

        :return: 无
        """
        step = preview_request("body", path="/api?code=${__RandomString(4,0,)}").scripts[0].steps[0]
        self.assertFalse(step.step_is_skipped)
        context = StepExecutionContext(1, "test")
        self.assertEqual(context.resolve_placeholders(step.request_params)[0]["value"], "0000")

    def test_numeric_fragments_are_joined_as_text(self) -> None:
        """验证流水号的固定数字和分隔符在请求与初始变量中逐字保留。

        :return: 无
        """
        serial = "${__RandomString(14,0,)}003600${__Random(99,99)}"
        expected = "0" * 14 + "00360099"
        script = preview_request("${shared}", serial, "/api?serial=" + serial).scripts[0]
        step = script.steps[0]
        self.assertFalse(step.step_is_skipped)
        variables = [StepVariablesBase.model_validate(item) for item in script.case.session_variables]
        context = StepExecutionContext(1, "test", initial_variables=variables)
        self.assertEqual(render_raw_text(step.request_text, context, lambda _: None, engine=True), expected)
        self.assertEqual(context.resolve_placeholders(step.request_params)[0]["value"], expected)
        separated = parse_jmeter_template("${__Random(1,1)}-${__Random(2,2)}")
        self.assertEqual(context.resolve_placeholders(separated.as_text()), "1-2")
        indirect = preview_request("body", "${__RandomString(4,0,)}", "/api?id=${shared}-1").scripts[0]
        variables = [StepVariablesBase.model_validate(item) for item in indirect.case.session_variables]
        context = StepExecutionContext(1, "test", initial_variables=variables)
        self.assertEqual(context.resolve_placeholders(indirect.steps[0].request_params)[0]["value"], "0000-1")

    def test_unsupported_invocations_require_review(self) -> None:
        """验证带赋值或未支持参数的函数不能作为普通系统函数执行。

        :return: 无
        """
        for expression, reason in (
                ("${__time(yyyyMMdd,saveAs)}", "写回"), ("${__time(USER1,)}", "日期格式"),
                ("${__Random(${min},10,)}", "动态参数"), ("${__Unknown(123)}", "暂不支持"),
                ("${generate_uuid()}", "未识别")):
            with self.subTest(expression=expression):
                preview = preview_request("prefix:" + expression)
                self.assertTrue(preview.scripts[0].steps[0].step_is_skipped)
                self.assertTrue(any(issue.must_skip and reason in issue.message for issue in preview.issues))

    def test_json_text_stays_verbatim_in_parameters(self) -> None:
        """验证会话变量和请求参数中的JSON样式文本保留原空白和函数结果。

        :return: 无
        """
        template = '{  "code" : "${__RandomString(3,0,)}" }'
        script = preview_request("${shared}", template, "/api?data=" + template).scripts[0]
        step = script.steps[0]
        self.assertFalse(step.step_is_skipped)
        variables = [StepVariablesBase.model_validate(item) for item in script.case.session_variables]
        context = StepExecutionContext(1, "test", initial_variables=variables)
        expected = '{  "code" : "000" }'
        self.assertEqual(render_raw_text(step.request_text, context, lambda _: None, engine=True), expected)
        self.assertEqual(context.resolve_placeholders(step.request_params)[0]["value"], expected)

    def test_unmapped_assignment_invalidates_previous_value(self) -> None:
        """验证函数回写未迁移时后续请求不会误用同名变量的旧值。

        :return: 无
        """
        variables = """<Arguments><collectionProp><elementProp name="token">
          <stringProp name="Argument.value">old</stringProp></elementProp></collectionProp></Arguments><hashTree/>"""
        plan = variables + http("写回", "/api?id=${__Random(1,3,token)}") + http("读取", "/next?id=${token}")
        result = preview(plan)
        self.assertEqual(result.summary.skipped_steps, 2)
        self.assertIn("VARIABLE_SOURCE_MISSING", {issue.code for issue in result.issues})

    def test_random_loop_count(self) -> None:
        """验证可确定上下界的随机次数循环在运行时生成轮数。

        :return: 无
        """
        controller = '<LoopController><stringProp name="LoopController.loops">${__Random(2,3,)}</stringProp></LoopController>'
        loop = preview(f"{controller}<hashTree>{http('循环内')}</hashTree>").scripts[0].steps[0]
        self.assertFalse(loop.step_is_skipped)
        count = StepExecutionContext(1, "test").resolve_placeholders(loop.loop_maximums)
        self.assertIn(int(count), (2, 3))
