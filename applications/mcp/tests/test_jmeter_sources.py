"""覆盖JMeter关联变量的预览、草稿与执行。"""

import unittest

from pydantic import ValidationError

from applications.mcp.services.drafts.validation import check_step
from applications.mcp.services.drafts.compiler import compile_step
from applications.mcp.schemas.step_schema import Variable
from applications.mcp.services.imports.jmx_to_draft import convert_jmeter
from applications.mcp.services.imports.merge import source_record
from applications.mcp.services.imports.result import Conversion
from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
from applications.mcp.runtime.execution import CLEANUP_CODE
from applications.mcp.services.jmeter.sources import KEEP_LIST
from applications.autotest.services.autotest_runtime.exchange.pipeline import ExtractAssertPipeline
from applications.autotest.services.autotest_step_engine import PythonStepExecutor, StepExecutionContext, StepVariablesBase
from applications.mcp.tests.test_jmeter_import import http, preview
from applications.mcp.tests.test_jmeter_script import script

VARS = """<Arguments><collectionProp>
<elementProp name="环境"><stringProp name="Argument.value">dev</stringProp></elementProp>
<elementProp name="host_dev"><stringProp name="Argument.value">example.test</stringProp></elementProp>
<elementProp name="host"><stringProp name="Argument.value">${__V(host_${环境})}</stringProp></elementProp>
<elementProp name="机构"><stringProp name="Argument.value">001</stringProp></elementProp>
</collectionProp></Arguments><hashTree/>"""
PARAMS = """<UserParameters><collectionProp name="UserParameters.names"><stringProp>发送方</stringProp></collectionProp>
<collectionProp name="UserParameters.thread_values"><collectionProp><stringProp>${机构}</stringProp></collectionProp>
</collectionProp><boolProp name="UserParameters.per_iteration">false</boolProp></UserParameters><hashTree/>"""
HEADER = """<HeaderManager><collectionProp name="HeaderManager.headers"><elementProp elementType="Header">
<stringProp name="Header.name">X-Ref</stringProp><stringProp name="Header.value">${发送方}</stringProp>
</elementProp></collectionProp></HeaderManager><hashTree/>"""
JDBC = """<JDBCSampler><stringProp name="queryType">Select Statement</stringProp>
<stringProp name="variableNames">柜员,序号</stringProp><stringProp name="query">SELECT a,b FROM sample</stringProp>
</JDBCSampler><hashTree/>"""
JSON = """<JSONPostProcessor><stringProp name="JSONPostProcessor.referenceNames">笔数;记录</stringProp>
<stringProp name="JSONPostProcessor.jsonPathExprs">$..count;$..items.[*]</stringProp>
<stringProp name="JSONPostProcessor.match_numbers">1;-1</stringProp>
<stringProp name="JSONPostProcessor.defaultValues">0;空</stringProp></JSONPostProcessor><hashTree/>"""


def convert(tree: str, files: dict | None = None) -> Conversion:
    """执行真实MCP转换和草稿校验。

    :param tree: 测试线程组子树
    :param files: 显式绑定的测试依赖
    :return: 转换结果
    """
    data = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>{tree}
           </hashTree></hashTree></hashTree></jmeterTestPlan>"""
    result = Conversion("test", "sample_")
    convert_jmeter(data.encode(), 1, files or {}, result, enabled_only=True)
    source_record(result, "sample", "sample", "jmeter")
    return result


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_parameters(self) -> None:
        """验证间接引用和中文参数在真实执行时按字符串传递。

        :return: 无
        """
        plan = preview(VARS + http("地址").replace("example.test", "${host}"))
        self.assertEqual(plan.scripts[0].steps[0].request_url, "http://example.test/orders")
        tree = VARS + http("请求", subtree=PARAMS + HEADER)
        result = convert(tree)
        row, = result.scripts
        pre, request = row["steps"]
        self.assertFalse(pre["skipped"] or request["skipped"])
        self.assertNotIn("UNSUPPORTED_EXPRESSION", {x["code"] for x in check_step(request, jmeter=True)})
        with self.assertRaises(ValidationError):
            Variable.model_validate(dict(key="发送方", value="x"))
        ctx = StepExecutionContext(1, "sample", initial_variables=[StepVariablesBase(**v) for v in row["session_variables"]])
        step = AutoTestStepTreeUpdateItem.model_validate(compile_step(pre, {}, {pre["step_key"]: 1}))
        self.assertTrue((await PythonStepExecutor(step, ctx).execute()).success)
        self.assertEqual(ctx.resolve_placeholders(variables=request["request"]["headers"])["X-Ref"], "001")
        for changed in (tree.replace("${机构}", "${缺失}"), tree.replace(">false<", ">true<")):
            self.assertTrue(convert(changed).scripts[0]["steps"][-1]["skipped"])

    def test_snapshot(self) -> None:
        """验证前置查询测试快照、错误列名以及后置查询不能替代。

        :return: 无
        """
        tree = VARS + JDBC + http("请求", subtree=HEADER.replace("发送方", "柜员_1")) + JDBC
        result = convert(tree)
        first, last = [x for x in result.items if x["code"] == "JMX_JDBC_REQUIRED"]
        self.assertNotIn("dependency_name", last)
        self.assertTrue(result.scripts[0]["steps"][0]["skipped"])
        name = first["dependency_name"]
        self.assertEqual(first["columns"], ["柜员", "序号"])
        for body in ("序号,柜员\n1,01", "柜员,序号\n1", "柜员,序号\n${value},1", "柜员,序号\n"):
            rejected = convert(tree, {name: ("sample", body.encode())})
            self.assertIn("JMX_JDBC_INVALID", {it["code"] for it in rejected.issues})
            self.assertTrue(rejected.scripts[0]["steps"][0]["skipped"])
        bound = convert(tree, {name: ("sample", "柜员,序号\n001,1\n002,2".encode())})
        pre, request = bound.scripts[0]["steps"]
        self.assertFalse(request["skipped"])
        ctx = StepExecutionContext(1, "sample")
        data = ctx.run_python_code(pre["jmeter"]["code"], namespace=ctx.clone_state())
        self.assertEqual((data["柜员_1"], data["柜员_2"], data["柜员_#"]), ("001", "002", "2"))
        self.assertEqual(sum(x["code"] == "JMX_JDBC_REQUIRED" for x in bound.issues), 1)

    def test_query_copy(self) -> None:
        """仅在完整识别首行复制时保留该前置数据源。

        :return: 无
        """
        copy = script("JSR223PostProcessor", """
            def varnames = ["柜员"]
            varnames.each{ name -> vars.put(name + "_2",vars.get(name + "_1")) }
        """)
        tree = JDBC.replace("<hashTree/>", f"<hashTree>{copy}</hashTree>") + http(
            "请求", subtree=HEADER.replace("发送方", "柜员_2")
        )
        info = next(i for i in convert(tree).items if i["code"] == "JMX_JDBC_REQUIRED")
        result = convert(tree, {info["dependency_name"]: ("sample", "柜员,序号\n01,2".encode())})
        source, request = result.scripts[0]["steps"]
        self.assertFalse(request["skipped"])
        ctx = StepExecutionContext(1, "sample")
        pool = ctx.run_python_code(source["jmeter"]["code"], namespace=ctx.clone_state())
        self.assertEqual(pool["柜员_2"], "01")
        self.assertNotIn("序号_2", pool)
        rejected = convert(tree.replace("varnames.each", "unknown(); varnames.each"))
        self.assertIn("JMX_PARENT_UNSUPPORTED", {x["code"] for x in rejected.issues})

    def test_unavailable_output(self) -> None:
        """确保缺失的查询结果不能产生后续断言或复用旧行号。

        :return: 无
        """
        initial = VARS.replace('name="机构"', 'name="柜员_1"')
        check = script("JSR223Sampler", 'vars.put("checked", vars.get("柜员_1"))')
        result = convert(initial + JDBC + check + http("校验", subtree=HEADER.replace("发送方", "checked")))
        self.assertTrue(all(s["skipped"] for s in result.scripts[0]["steps"]))
        self.assertIn("JMX_JDBC_INPUT", {it["code"] for it in result.issues})
        unsupported = '<BeanShellPostProcessor><stringProp name="script">vars.clear()</stringProp></BeanShellPostProcessor><hashTree/>'
        self.assertTrue(convert(http("保留", subtree=unsupported)).scripts[0]["steps"][0]["skipped"])

    async def test_cleanup(self) -> None:
        """验证清理程序移除过期变量且保留常驻变量。

        :return: 无
        """
        ctx = StepExecutionContext(1, "sample", initial_variables=[
            StepVariablesBase(key=key, value=value) for key, value in
            [(KEEP_LIST, KEEP_LIST + ",机构"), ("机构", "01"), ("可用柜员", "02"), ("旧值", "03")]
        ])
        draft = dict(kind="python", name="[清理] 会话变量", step_key="cleanup", jmeter={"code": CLEANUP_CODE})
        step = AutoTestStepTreeUpdateItem(**compile_step(draft, {}, {"cleanup": 1}))
        self.assertTrue(step.step_desc.startswith("JMeter来源 "))
        result = await PythonStepExecutor(step, ctx).execute()
        self.assertTrue(result.success, result.error)
        self.assertEqual(result.response["response_body"], {"removed": 1})
        self.assertEqual(set(ctx.clone_state()["session_variables"]), {KEEP_LIST, "机构", "可用柜员"})

    async def test_cleanup_checks_assertions(self) -> None:
        """核对新旧清理步骤均在清理后执行变量池断言。

        :return: 无
        """
        for case_code, desc in (("native", "JMeter来源 会话变量清理"), ("MCP" + "F" * 40, None)):
            with self.subTest(case=case_code):
                ctx = StepExecutionContext(1, case_code, initial_variables=[
                    StepVariablesBase(key=KEEP_LIST, value="keep"),
                    StepVariablesBase(key="keep", value="1"), StepVariablesBase(key="tmp", value="2"),
                ])
                step = AutoTestStepTreeUpdateItem(
                    step_name="[清理] 会话变量", step_type="代码请求(Python)", step_no=1,
                    code=CLEANUP_CODE, step_desc=desc,
                    assert_validators=[dict(name="保留值", source="变量池", expr="$.keep", operation="等于", except_value="1"),
                                       dict(name="故意失败", source="变量池", expr="$.keep", operation="等于", except_value="bad")],
                )
                result = await PythonStepExecutor(step, ctx).execute()
                self.assertFalse(result.success)
                self.assertEqual([item["success"] for item in result.assert_validators], [True, False])
                self.assertEqual(ctx.clone_state()["session_variables"], {"keep": "1"})

    def test_rows(self) -> None:
        """验证多行提取、空结果以及后续条件分支。

        :return: 无
        """
        condition = """<IfController><stringProp name="IfController.condition">${__jexl3(${笔数}==1,)}</stringProp>
            </IfController><hashTree>""" + http("下一步") + "</hashTree>"
        plan = preview(http("查询", subtree=JSON) + condition)
        request, branch = plan.scripts[0].steps
        self.assertFalse(branch.step_is_skipped)
        ctx = StepExecutionContext(1, "sample")
        lookup = {}
        for data in ({"data": {"count": 1, "items": [{"k": 1}, {"k": 2}]}}, {"data": {}}):
            ExtractAssertPipeline.run_extract_and_assert(
                extract_variables=request.extract_variables, assert_validators=[], response_json=data,
                session_variables_lookup=lookup, finished_variables=ctx,
            )
            self.assertEqual(ctx.clone_state()["session_variables"], lookup)
            if data["data"]:
                self.assertEqual(lookup["记录_2"], '{"k":2}')
                self.assertEqual((lookup["笔数"], lookup["记录_matchNr"]), ("1", "2"))
            else:
                self.assertNotIn("记录_1", lookup)
                self.assertEqual((lookup["笔数"], lookup["记录_matchNr"], lookup["记录"]), ("0", "0", "空"))
        bad = convert(http("查询", subtree=JSON.replace("1;-1", "1;0")))
        self.assertIn("JSON_EXTRACTOR_UNSUPPORTED", {i["code"] for i in bad.issues})

    def test_time(self) -> None:
        """验证十二小时制含毫秒的运行时模板。

        :return: 无
        """
        tree = http("时间", subtree=HEADER.replace("${发送方}", "${__time(hhmmssSSS,)}"))
        request = convert(tree).scripts[0]["steps"][0]
        ctx = StepExecutionContext(1, "sample")
        value = ctx.resolve_placeholders(variables=request["request"]["headers"])["X-Ref"]
        self.assertRegex(value, r"^(?:0[1-9]|1[0-2])\d{7}$")
