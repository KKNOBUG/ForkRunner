import json
import unittest
from datetime import datetime
from time import time_ns
from uuid import UUID
from xml.sax.saxutils import escape

from applications.autotest.schemas.autotest_jmeter_import_schema import JmeterPreviewData
from applications.autotest.schemas.autotest_step_schema import StepVariablesBase
from applications.autotest.services.autotest_jmeter_functions import parse_jmeter_template
from applications.autotest.services.autotest_jmeter_import import import_jmeter_preview
from applications.autotest.services.autotest_runtime.raw_text import render_raw_text
from applications.autotest.services.autotest_step_engine import StepExecutionContext
from tests.test_jmeter_import import http, preview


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
    def test_raw_body_and_session_evaluation(self) -> None:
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
        self.assertNotIn("${__", step.request_text)
        self.assertIn("${", step.request_text)
        variables = [StepVariablesBase.model_validate(item) for item in script.case.session_variables]
        context = StepExecutionContext(1, "test", initial_variables=variables)
        results = [json.loads(render_raw_text(step.request_text, context, lambda _: None, engine=True)) for _ in range(2)]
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
