"""验证同一份控制器树在原生预览和MCP草稿中的行为。"""

import unittest

from applications.mcp.services.drafts.validation import check_step
from applications.mcp.services.drafts.walk import branch_state
from applications.mcp.services.imports.jmx_to_draft import convert_jmeter
from applications.mcp.services.imports.result import Conversion
from applications.autotest.schemas.autotest_step_schema import StepVariablesBase
from applications.autotest.services.autotest_runtime.exchange.assert_pipeline import AssertPipeline
from applications.autotest.services.autotest_step_engine import ConditionStepExecutor, LoopStepExecutor, StepExecutionContext
from applications.mcp.tests.test_jmeter_import import http, preview


_VARIABLE = """<Arguments><collectionProp><elementProp name="kind">
    <stringProp name="Argument.value">true</stringProp></elementProp></collectionProp></Arguments><hashTree/>"""
_EXTRACT = """<JSONPostProcessor><stringProp name="JSONPostProcessor.referenceNames">number</stringProp>
    <stringProp name="JSONPostProcessor.jsonPathExprs">$.number</stringProp></JSONPostProcessor><hashTree/>"""
_TIMER = '<ConstantTimer><stringProp name="ConstantTimer.delay">200</stringProp></ConstantTimer><hashTree/>'
_TCP = "priv.guiyang.jmeter.protocol.tcp.sampler.TCPSampler"


def _branch(expression: str, child: str) -> str:
    """生成仅在入口判断一次的条件控制器。

    :param expression: Groovy表达式及可选尾逗号
    :param child: 分支内的组件
    :return: 配对子树
    """
    return f"""<IfController><stringProp name="IfController.condition">${{__groovy({expression})}}</stringProp>
        <boolProp name="IfController.useExpression">true</boolProp></IfController><hashTree>{child}</hashTree>"""


def _draft(tree: str) -> Conversion:
    """将标准线程组转换为MCP草稿。

    :param tree: 线程组内的组件
    :return: 草稿和转换清单
    """
    source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
        {tree}</hashTree></hashTree></hashTree></jmeterTestPlan>"""
    result = Conversion("fixture")
    convert_jmeter(source.encode(), 1, {}, result)
    return result


class JmeterBranchTest(unittest.TestCase):
    def test_complementary_branches_and_timer(self) -> None:
        """验证三组互补条件保留各自请求且范围内每个请求前均有等待。

        :return: 无
        """
        first = 'vars.get("kind").equals("01") || vars.get("kind").equals("02")'
        second = "vars.get('kind').equals('03')"
        producer = http("读取", subtree=_EXTRACT)
        tcp = f"""<{_TCP} testname="查询"><stringProp name="TCPSampler.server">example.test</stringProp>
            <stringProp name="TCPSampler.port">9100</stringProp>
            <stringProp name="TCPSampler.request">&lt;id&gt;${{number}}&lt;/id&gt;</stringProp>
            </{_TCP}><hashTree/>"""
        branches = (
            _branch(f"!(\n {first} ||\n {second}\n)", producer)
            + _branch(first + ",", producer)
            + _branch(second + ",", producer + tcp)
        )
        tree = _VARIABLE + branches + http("下游", "/check?id=${number}") + _TIMER
        native = preview(tree)
        draft = _draft(tree)
        self.assertFalse(native.issues)
        self.assertFalse([i for i in draft.issues if i["severity"] == "blocking"])
        steps = native.scripts[0].steps
        mapped = draft.scripts[0]["steps"]
        self.assertEqual([s["kind"] for s in mapped], ["if", "if", "if", "wait", "http"])
        self.assertEqual(mapped[-1]["request"]["query"], {"id": "${number}"})
        self.assertFalse(steps[-1].step_is_skipped)
        nested = mapped[2]["branches"][0]["steps"]
        self.assertEqual([s["kind"] for s in nested], ["wait", "http", "wait", "tcp"])
        self.assertEqual([s["seconds"] for s in nested[::2]], [0.2, 0.2])
        self.assertEqual(nested[-1]["tcp"]["request_text"], "<id>${number}</id>")
        self.assertEqual(steps[2].branch_items[0].branch_children[-1].request_text, "<id>${number}</id>")
        for value, expected in (("01", 1), ("02", 1), ("03", 2), ("1", 0), ("other", 0)):
            context = StepExecutionContext(1, "test", initial_variables=[StepVariablesBase(key="kind", value=value)])
            for index, step in enumerate(steps[:3]):
                condition = step.branch_items[0].branch_conditions
                self.assertEqual(ConditionStepExecutor(step, context).evaluate_condition(condition), index == expected)
                self.assertIs(branch_state(mapped[index]["branches"][0], {"kind": value}), index == expected)

    def test_incomplete_coverage_and_unsupported_conditions(self) -> None:
        """验证缺失分支不提供确定产出且混合变量或动态代码不会变成无条件请求。

        :return: 无
        """
        producer = http("读取", subtree=_EXTRACT)
        part = _branch('!(vars.get("kind") == "A" || vars.get("kind") == "B")', producer)
        part += _branch('vars.get("kind") == "A"', producer)
        result = preview(_VARIABLE + part + http("使用", "/check?id=${number}"))
        self.assertTrue(result.scripts[0].steps[-1].step_is_skipped)
        self.assertIn("VARIABLE_SOURCE_MISSING", {item.code for item in result.issues})
        for expression in (
            'vars.get("kind") == "A" || vars.get("other") == "B"',
            'vars.get("kind") != "A" || vars.get("kind") == "B"',
            'vars.get("kind").equals("A"),output',
            'vars.get("kind").equals("A") || check()',
        ):
            result = preview(_VARIABLE + _branch(expression, producer))
            self.assertTrue(result.scripts[0].steps[0].step_is_skipped)
            self.assertIn("CONTROL_FLATTENED", {item.code for item in result.issues})

    def test_while_with_updated_flag(self) -> None:
        """验证循环读取上轮提取值并保留退出条件及审核提示。

        :return: 无
        """
        request = http("轮询", subtree=_EXTRACT.replace(">number<", ">kind<"))
        for expression in ("${kind}", "${__groovy(vars.get('kind') != 'false',)}"):
            tree = f"""{_VARIABLE}<WhileController>
                <stringProp name="WhileController.condition">{expression}</stringProp>
                </WhileController><hashTree>{request}</hashTree>"""
            step, = preview(tree).scripts[0].steps
            self.assertEqual((step.loop_mode, step.loop_timeout), ("条件循环", 120))
            self.assertTrue(step.step_is_skipped)
            self.assertFalse(step.children[0].step_is_skipped)
            draft = _draft(tree)
            self.assertFalse(check_step(draft.scripts[0]["steps"][0]))
            self.assertEqual([(i["code"], i["severity"]) for i in draft.issues], [("CONTROL_REVIEW", "warning")])
            for flag in ("true", "false"):
                context = StepExecutionContext(1, "test", initial_variables=[StepVariablesBase(key="kind", value=flag)])
                self.assertEqual(LoopStepExecutor(step, context).evaluate_condition(step.loop_conditions), flag == "true")

    def test_path_existence(self) -> None:
        """验证原生与MCP只生成一条存在性断言且空值与缺失路径可区分。

        :return: 无
        """
        rule = """<JSONPathAssertion><stringProp name="JSON_PATH">$.number</stringProp>
            <boolProp name="JSONVALIDATION">false</boolProp></JSONPathAssertion><hashTree/>"""
        tree = http("读取", subtree=rule)
        assertion, = preview(tree).scripts[0].steps[0].assert_validators
        rules = _draft(tree).scripts[0]["steps"][0]["assertions"]
        self.assertEqual([r["assertion_key"] for r in rules], ["http_min", "http_max", "json_path_exists"])
        for response, expected in (({}, False), ({"number": None}, True), ({"number": ""}, True)):
            checks = AssertPipeline.run_assert_validators(assert_validators=[assertion], response_json=response)
            self.assertEqual(checks[0]["success"], expected)

    def test_loop_children_keep_source_order(self) -> None:
        """验证循环内的条件分支与普通请求在两个导入入口保持源顺序。

        :return: 无
        """
        branch = _branch("vars.get('kind') == 'true'", http("分支请求"))
        tree = f"""{_VARIABLE}<LoopController><intProp name="LoopController.loops">1</intProp>
            </LoopController><hashTree>{branch}{http("后续")}{_TIMER}</hashTree>"""
        children = preview(tree).scripts[0].steps[0].children
        self.assertEqual([s.step_no for s in children], [2, 5, 6])
        self.assertEqual([s.step_no for s in children[0].branch_items[0].branch_children], [3, 4])
        mapped = _draft(tree).scripts[0]["steps"][0]["children"]
        self.assertEqual([s["kind"] for s in mapped], ["if", "wait", "http"])
        self.assertEqual(mapped[0]["branches"][0]["steps"][1]["name"], "分支请求")
