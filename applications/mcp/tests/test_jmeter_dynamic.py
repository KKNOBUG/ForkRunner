"""验证用户参数、Groovy控制流和动态提取的导入及原生执行。"""

from copy import deepcopy
from datetime import datetime
from unittest import IsolatedAsyncioTestCase

from lxml import etree
from pydantic import ValidationError

from applications.mcp.services.drafts.validation import check_step, evaluate
from applications.mcp.services.drafts.compiler import compile_step
from applications.mcp.services.drafts.flow import proposal_candidates
from applications.mcp.schemas.step_schema import Script
from applications.mcp.errors import ToolError
from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
from applications.mcp.services.jmeter.scripting.script import translate
from applications.autotest.services.autotest_runtime.exchange.pipeline import ExtractAssertPipeline
from applications.autotest.services.autotest_step_engine import PythonStepExecutor, StepExecutionContext, StepVariablesBase
from applications.mcp.tests.test_jmeter_import import http, preview
from applications.mcp.tests.test_jmeter_script import REGEX, script
from applications.mcp.tests.test_jmeter_sources import PARAMS, VARS, convert


def run_groovy(source: str, variables: dict) -> dict:
    """使用平台沙箱执行通过规则编译的代码。

    :param source: 内联脚本
    :param variables: 初始会话变量
    :return: 执行产出
    """
    node = etree.fromstring(script("JSR223Sampler", source).removesuffix("<hashTree/>"))
    result = translate(node, "sample", "n1")
    assert result is not None
    ctx = StepExecutionContext(1, "sample")
    return ctx.run_python_code(result.code, namespace={"session_variables": variables})


class DynamicConversionTests(IsolatedAsyncioTestCase):
    async def test_runtime_parameters(self) -> None:
        """验证按请求计算函数并保持前列及会话值的文本格式。

        :return: 无
        """
        params = PARAMS.replace("发送方</stringProp>", "日期</stringProp><stringProp>流水</stringProp>")
        params = params.replace("${机构}", "${__time(yyyyMMdd,)}</stringProp><stringProp>${机构}-${日期}-${__Random(7,7,)}")
        draft = convert(VARS + http("sample", subtree=params))
        pre = draft.scripts[0]["steps"][0]
        self.assertEqual(check_step(pre, jmeter=True), [])
        step = AutoTestStepTreeUpdateItem.model_validate(compile_step(pre, {}, {pre["step_key"]: 1}))
        self.assertNotIn("${", step.code)
        for value in ("001", "002"):
            ctx = StepExecutionContext(1, "sample", initial_variables=[StepVariablesBase(key="机构", value=value)])
            result = await PythonStepExecutor(step, ctx).execute()
            self.assertTrue(result.success, result.error)
            day = ctx.get_variable("日期")
            datetime.strptime(day, "%Y%m%d")
            self.assertEqual(ctx.get_variable("流水"), value + "-" + day + "-7")
        for bad in ("${__time(yyyyMMdd,target)}", "${unknown}", "${__groovy(1)}"):
            invalid = convert(VARS + http("sample", subtree=params.replace("${__time(yyyyMMdd,)}", bad)))
            self.assertTrue(invalid.scripts[0]["steps"][-1]["skipped"])

    def test_branch_writes(self) -> None:
        """仅在所有分支写入时确认请求变量。

        :return: 无
        """
        source = 'def a=vars.get("a"); if(a=="1"){vars.put("ref","x")} else {vars.put("ref","y")}'
        header = """<HeaderManager><collectionProp name="HeaderManager.headers"><elementProp elementType="Header">
        <stringProp name="Header.name">X-Ref</stringProp><stringProp name="Header.value">${ref}</stringProp>
        </elementProp></collectionProp></HeaderManager><hashTree/>"""
        for text, skipped in ((source.split(" else")[0], True), (source, False)):
            result = convert(http("first") + http("second", subtree=script("JSR223PreProcessor", text) + header))
            self.assertEqual(result.scripts[0]["steps"][-1]["skipped"], skipped)
        draft = {"scripts": result.scripts, "import_sources": {"s": {"format": "jmeter", "scripts": deepcopy(result.scripts)}}}
        self.assertEqual(proposal_candidates(draft), [])
        draft["scripts"][0]["steps"][-1]["request"]["headers"]["X-Ref"] = "${new_value}"
        self.assertTrue(proposal_candidates(draft))
        self.assertEqual(run_groovy(source, {"a": "1"}), {"ref": "x"})

    def test_nested_lists_and_ranges(self) -> None:
        """核对多层字段索引、动态键、分支和循环边界。

        :return: 无
        """
        body = """
        def groups = ["a":["id","name"],"b":["date"]]
        def flags = ["0","0"]
        flags[0]="1"
        int errors=0
        groups.eachWithIndex { key, fields, i ->
            if(flags[i]=="1") {
                fields.eachWithIndex { field,j ->
                    if(vars.get("db"+field)!=vars.get("resp"+field)){ errors++ }
                }
            }
        }
        def names=["a":"first"]
        for(i in 1..2) {
            names["a"]="col_"+i
            vars.put("out_"+i,vars.get(names["a"]))
        }
        vars.put("errors",errors.toString())
        """
        pool = {"dbid":"A", "respid":"A", "dbname":"B", "respname":"C", "col_1":"01", "col_2":"02"}
        self.assertEqual(run_groovy(body, pool), {"errors":"1", "out_1":"01", "out_2":"02"})
        for changed in (body.replace("1..2", "1..101"), body.replace("1..2", "1..n"), body + ";unknown()"):
            self.assertIn("JMX_AI_REQUIRED", {i["code"] for i in convert(script("JSR223Sampler", changed)).issues})

    def test_decimal_and_alias(self) -> None:
        """验证十进制、短路条件和毫秒位数。

        :return: 无
        """
        body = """
        def a = vars.get("value")
        def b = a
        if(b==a||b==absent) {
            def total = (a.toBigDecimal()*1.20/2).setScale(2,BigDecimal.ROUND_HALF_UP)
            vars.put("amount",total.toString())
        }
        def today = new Date()
        vars.put("stamp", today.format("HHmmssSSS"))
        """
        out = run_groovy(body, {"value":"1.025"})
        self.assertEqual(out["amount"], "0.62")
        self.assertRegex(out["stamp"], r"^\d{9}$")
        changed = body.replace("if(b", 'b="changed"; if(b')
        for unsupported in (changed, 'def x = "A"*2'):
            issues = convert(script("JSR223Sampler", unsupported)).issues
            self.assertIn("JMX_AI_REQUIRED", {i["code"] for i in issues})

    def test_loop_and_exception_scope(self) -> None:
        """核对循环重赋值和仅记录异常的处理器。

        :return: 无
        """
        loop = """
        def flag = "A"
        for(i in 1..2) {
            def current = flag == "A" ? "first" : "next"
            vars.put("row_"+i,current)
            flag="B"
        }
        """
        self.assertEqual(run_groovy(loop, {}), {"row_1": "first", "row_2": "next"})
        handler = """
        try {
            vars.put("seen","1")
            if(vars.get("flag")=="bad"){throw new IllegalArgumentException("invalid")}
            vars.put("complete","1")
        } catch (IllegalArgumentException e) {log.error("invalid")}
        """
        self.assertEqual(run_groovy(handler, {"flag": "bad"}), {"seen": "1"})
        self.assertEqual(run_groovy(handler, {"flag": "good"}), {"seen": "1", "complete": "1"})
        changed = handler.replace('log.error("invalid")', 'vars.put("fallback","1")')
        issues = convert(script("JSR223Sampler", changed)).issues
        self.assertIn("JMX_AI_REQUIRED", {i["code"] for i in issues})

    def test_response_scope_and_wait(self) -> None:
        """核对全样本提取提示及固定等待和后置脚本的先后次序。

        :return: 无
        """
        regex = REGEX.replace("<RegexExtractor>", '<RegexExtractor><stringProp name="Sample.scope">all</stringProp>')
        pause = script("BeanShellPostProcessor", "Thread.sleep(1500);")
        post = script("JSR223PostProcessor", 'vars.put("done","1")')
        result = convert(http("first", subtree=regex + pause + post))
        steps = result.scripts[0]["steps"]
        self.assertIn("JMX_FINAL_RESPONSE", {i["code"] for i in result.issues})
        self.assertEqual([s["kind"] for s in steps], ["http", "wait", "python"])
        self.assertFalse(any(s["skipped"] for s in steps))
        self.assertEqual(steps[1]["seconds"], 1.5)
        bad = convert(http("first", subtree=pause.replace("1500", "300001")))
        self.assertTrue(bad.scripts[0]["steps"][0]["skipped"])

    def test_filtered_rows_and_cleanup(self) -> None:
        """验证筛选值按会话精确匹配和旧行清理。

        :return: 无
        """
        rules = """<JSONPostProcessor><stringProp name="JSONPostProcessor.referenceNames">rows</stringProp>
        <stringProp name="JSONPostProcessor.jsonPathExprs">$..items[?(@.id == '${机构}')].value</stringProp>
        <stringProp name="JSONPostProcessor.match_numbers">-1</stringProp>
        <stringProp name="JSONPostProcessor.defaultValues">none</stringProp></JSONPostProcessor><hashTree/>"""
        query = preview(VARS + http("find", subtree=rules)).scripts[0].steps[0]
        self.assertFalse(query.step_is_skipped)
        lookup = {"机构": "x' || true", "rows_1":"stale"}
        ctx = StepExecutionContext(1, "sample")
        for value, count in (("x' || true", "1"), ("001", "0")):
            ExtractAssertPipeline.run_extract_and_assert(
                extract_variables=query.extract_variables, assert_validators=[],
                response_json={"items":[{"id":value,"value":"ok"}, {"id":"other","value": "wrong"}]},
                session_variables_lookup=lookup, finished_variables=ctx,
            )
            self.assertEqual(lookup["rows_matchNr"], count)
            self.assertEqual(lookup.get("rows_1"), "ok" if count == "1" else None)
        self.assertTrue(convert(http("find", subtree=rules)).scripts[0]["steps"][0]["skipped"])

    def test_expansion_limits(self) -> None:
        """额外容量只适用于受控导入生成的脚本步骤。

        :return: 无
        """
        base = convert(script("JSR223Sampler", 'vars.put("x","ok")')).scripts[0]
        base["tag_ids"] = [1]
        template = base["steps"][0]
        base["steps"] = [dict(template, step_key=f"step_{i}") for i in range(300)]
        with self.assertRaises(ValidationError):
            Script.model_validate(base)
        Script.model_validate(base, context={"jmeter_import":True})
        draft = {"scripts":[base], "project_id":1, "mode":"single"}
        with self.assertRaises(ToolError):
            evaluate(draft)
        draft["import_sources"] = {"s":{"scripts":[deepcopy(base)], "format":"jmeter"}}
        self.assertEqual(evaluate(draft), [])
        base["steps"].extend(dict(template, step_key=f"step_{i}") for i in range(300,513))
        with self.assertRaises(ToolError):
            evaluate(draft)
        with self.assertRaises(ValidationError):
            Script.model_validate(base, context={"jmeter_import":True})
