import unittest

from applications.mcp.schemas.jmeter_schema import JmeterPreviewData
from applications.mcp.services.jmeter.parser import import_jmeter_preview
from core.exceptions import ParameterException


def preview(group_tree: str) -> JmeterPreviewData:
    """转换一个包含标准线程组的测试计划。

    :param group_tree: 线程组内的组件与子树
    :return: 经平台脚本模型校验的转换结果
    """
    plan = f"""<jmeterTestPlan><hashTree><TestPlan testname="计划"/><hashTree>
        <ThreadGroup testname="线程组"/><hashTree>{group_tree}</hashTree>
        </hashTree></hashTree></jmeterTestPlan>"""
    return JmeterPreviewData.model_validate(import_jmeter_preview(plan.encode(), 1, [1], "example"))


def http(name: str, path: str = "/orders", subtree: str = "") -> str:
    """生成带绝对目标的HTTP采样器。

    :param name: 采样器名称
    :param path: 请求路径
    :param subtree: 采样器的附属组件
    :return: 配对的采样器与子树
    """
    return f"""<HTTPSamplerProxy testname="{name}">
        <stringProp name="HTTPSampler.domain">example.test</stringProp>
        <stringProp name="HTTPSampler.path">{path}</stringProp>
        <stringProp name="HTTPSampler.method">GET</stringProp>
        </HTTPSamplerProxy><hashTree>{subtree}</hashTree>"""


class JmeterImportTest(unittest.TestCase):
    def test_multiple_plans_and_group_variable_scopes(self) -> None:
        """验证多计划按线程组拆分脚本并隔离同名变量。

        :return: 无
        """
        request = http("读取", "/${root}/${route}")
        source = f"""<jmeterTestPlan><hashTree>
            <TestPlan testname="计划一"><elementProp name="TestPlan.user_defined_variables">
                <collectionProp><elementProp name="root"><stringProp name="Argument.value">first</stringProp>
                </elementProp></collectionProp></elementProp></TestPlan><hashTree>
            <Arguments><collectionProp><elementProp name="route">
                <stringProp name="Argument.value">shared</stringProp></elementProp></collectionProp></Arguments><hashTree/>
            <ThreadGroup testname="同名组"/><hashTree>
                <Arguments><collectionProp><elementProp name="route">
                    <stringProp name="Argument.value">local</stringProp></elementProp></collectionProp></Arguments><hashTree/>
                {request}</hashTree>
            <ThreadGroup testname="同名组"/><hashTree>{request}</hashTree></hashTree>
            <TestPlan testname="计划二"/><hashTree>
            <Arguments><collectionProp><elementProp name="root">
                <stringProp name="Argument.value">second</stringProp></elementProp></collectionProp></Arguments><hashTree/>
            <ThreadGroup testname="同名组"/><hashTree>{http('读取', '/${root}')}</hashTree></hashTree>
            </hashTree></jmeterTestPlan>"""
        result = JmeterPreviewData.model_validate(import_jmeter_preview(source.encode(), 1, [1], "example"))
        scripts = result.scripts
        self.assertEqual([script.steps[0].request_url for script in scripts], [
            "http://example.test/first/local", "http://example.test/first/shared", "http://example.test/second",
        ])
        variables = [{var["key"]: var["value"] for var in script.case.session_variables} for script in scripts]
        self.assertEqual(variables, [
            {"root": "first", "route": "local"}, {"root": "first", "route": "shared"}, {"root": "second"},
        ])
        self.assertEqual(len({script.case.case_name for script in scripts}), 3)
        self.assertEqual(len({ref.node_ref for script in scripts for ref in script.node_refs}), 3)
        self.assertEqual([script.steps[0].step_no for script in scripts], [1, 1, 1])

    def test_disabled_thread_group_keeps_all_children_as_skipped(self) -> None:
        """验证停用线程组保留为默认跳过的脚本草稿且不影响启用组。

        :return: 无
        """
        source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree>
            <ThreadGroup testname="停用组" enabled="false"/><hashTree>
                <LoopController><intProp name="LoopController.loops">2</intProp></LoopController>
                <hashTree>{http("保留")}<HTTPSamplerProxy testname="单独停用" enabled="false"/><hashTree/></hashTree>
            </hashTree>
            <ThreadGroup testname="启用组"/><hashTree>{http("正常")}</hashTree>
            </hashTree></hashTree></jmeterTestPlan>"""
        result = JmeterPreviewData.model_validate(import_jmeter_preview(source.encode(), 1, [1], "example"))
        skipped, active = result.scripts
        loop, = skipped.steps
        self.assertEqual([child.step_name for child in loop.children], ["保留", "单独停用"])
        self.assertTrue(loop.step_is_skipped)
        self.assertTrue(all(child.step_is_skipped for child in loop.children))
        self.assertFalse(active.steps[0].step_is_skipped)
        self.assertEqual((result.summary.thread_groups, result.summary.http_requests, result.summary.skipped_steps),
                         (2, 3, 3))
        issue = next(item for item in result.issues if item.code == "THREAD_GROUP_DISABLED")
        self.assertTrue(issue.must_skip)
        self.assertCountEqual(issue.affected_step_refs, [node.node_ref for node in skipped.node_refs])

    def test_disabled_plan_keeps_groups_without_affecting_other_plans(self) -> None:
        """验证停用计划中的线程组分别保留为跳过的脚本且不影响其他计划。

        :return: 无
        """
        source = f"""<jmeterTestPlan><hashTree>
            <TestPlan enabled="false"/><hashTree>
                <ThreadGroup testname="继承停用"/><hashTree>{http("甲")}</hashTree>
                <ThreadGroup testname="显式停用" enabled="false"/><hashTree>{http("乙")}</hashTree>
            </hashTree>
            <TestPlan/><hashTree><ThreadGroup testname="启用"/><hashTree>{http("丙")}</hashTree></hashTree>
            </hashTree></jmeterTestPlan>"""
        result = JmeterPreviewData.model_validate(import_jmeter_preview(source.encode(), 1, [1], "example"))
        self.assertEqual([script.case.case_name for script in result.scripts], ["继承停用", "显式停用", "启用"])
        self.assertEqual([script.steps[0].step_is_skipped for script in result.scripts], [True, True, False])
        self.assertEqual(result.summary.skipped_steps, 2)

    def test_enabled_only_skips_disabled_content_before_validation(self) -> None:
        """验证仅启用模式先排除停用项再校验步骤字段。

        :return: 无
        """
        from applications.mcp.services.imports.jmx_to_draft import convert_jmeter
        from applications.mcp.services.imports.result import Conversion

        source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
            <HTTPSamplerProxy enabled="false" testname="{'a' * 256}"/><hashTree/>{http("启用")}
            </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        result = Conversion("source")
        convert_jmeter(source.encode(), 1, {}, result, enabled_only=True)
        self.assertEqual([s["name"] for s in result.scripts[0]["steps"]], ["启用"])
        self.assertIn("DISABLED_EXCLUDED", {item["code"] for item in result.items})

    def test_disabled_subtrees_and_config_do_not_change_active_request(self) -> None:
        """验证停用请求和控制器内的变量与处理器以及停用配置不影响后续请求。

        :return: 无
        """
        processor = "<JSR223PostProcessor/><hashTree/>"
        contents = f"""<Arguments><collectionProp><elementProp name="route">
                <stringProp name="Argument.value">active</stringProp></elementProp></collectionProp></Arguments><hashTree/>
            <ConfigTestElement enabled="false"><stringProp name="HTTPSampler.protocol">https</stringProp>
            </ConfigTestElement><hashTree/>
            <HTTPSamplerProxy testname="停用请求" enabled="false"/><hashTree>{processor}</hashTree>
            <LoopController enabled="false"><intProp name="LoopController.loops">2</intProp></LoopController><hashTree>
                <Arguments><collectionProp><elementProp name="route">
                    <stringProp name="Argument.value">disabled</stringProp></elementProp></collectionProp>
                </Arguments><hashTree/>{http("循环内", subtree=processor)}
            </hashTree>
            {http("后续", "/${route}", '<JSR223PreProcessor enabled="false"/><hashTree/>')}"""
        result = preview(contents)
        script = result.scripts[0]
        disabled, loop, active = script.steps
        self.assertTrue(disabled.step_is_skipped)
        self.assertTrue(loop.step_is_skipped)
        self.assertTrue(loop.children[0].step_is_skipped)
        self.assertFalse(active.step_is_skipped)
        self.assertEqual(active.request_url, "http://example.test/active")
        self.assertEqual({var["key"]: var["value"] for var in script.case.session_variables}, {"route": "active"})
        affected = {ref for issue in result.issues if issue.code == "NODE_DISABLED" for ref in issue.affected_step_refs}
        self.assertEqual(affected, {node.node_ref for node in script.node_refs if node.step_no != active.step_no})

    def test_if_javascript_mode_and_input_types(self) -> None:
        """验证JS比较仅在解释模式和变量类型符合时生成原生分支。

        :return: 无
        """
        for expression, mode, value, expected_operation in (
                ("'${v}' == 'OK'", "false", "OK", "等于"),
                ('"${v}" != "OK"', "false", "ERROR", "不等于"),
                ("${v} &lt; 10", "false", "7", "小于"),
                ("${v} &gt;= 10", "false", "10", "大于等于"),
                ("'${v}' == 'OK'", "true", "OK", None),
                ("${v} &lt; 10", "false", "007", None),
                ("${v} &lt; 10", "false", "text", None),
                ("'${v}' != 'OK'", "false", "can't", None),
                ("${v} &gt; 10 || true", "false", "11", None)):
            with self.subTest(expression=expression, mode=mode, value=value):
                variables = f"""<Arguments><collectionProp><elementProp name="v">
                    <stringProp name="Argument.value">{value}</stringProp></elementProp>
                    </collectionProp></Arguments><hashTree/>"""
                controller = f"""<IfController><stringProp name="IfController.condition">{expression}</stringProp>
                    <boolProp name="IfController.useExpression">{mode}</boolProp></IfController>"""
                step = preview(f"{variables}{controller}<hashTree>{http('受控')}</hashTree>").scripts[0].steps[0]
                if expected_operation:
                    condition = step.branch_items[0].branch_conditions
                    self.assertEqual(condition.condition_compare, expected_operation)
                    self.assertIn("${v}", condition.condition_expr)
                else:
                    self.assertEqual(step.step_type, "HTTP请求")
                    self.assertTrue(step.step_is_skipped)

    def test_dynamic_count_with_reachable_producer(self) -> None:
        """验证保留有来源的动态次数循环且只跳过容器。

        :return: 无
        """
        extract = """<JSONPostProcessor><stringProp name="JSONPostProcessor.referenceNames">n</stringProp>
            <stringProp name="JSONPostProcessor.jsonPathExprs">$.n</stringProp></JSONPostProcessor><hashTree/>"""
        controller = '<LoopController><stringProp name="LoopController.loops">${n}</stringProp></LoopController>'
        result = preview(f"{http('读取次数', subtree=extract)}{controller}<hashTree>{http('循环内')}</hashTree>")
        step = result.scripts[0].steps[1]
        self.assertEqual((step.loop_mode, step.loop_maximums), ("次数循环", "${n}"))
        self.assertTrue(step.step_is_skipped)
        self.assertFalse(step.children[0].step_is_skipped)
        self.assertIn("CONTROL_REVIEW", {issue.code for issue in result.issues})

    def test_nested_if_and_local_fallback(self) -> None:
        """验证原生嵌套步骤与仅限本分支的降级。

        :return: 无
        """
        contents = f"""<LoopController testname="两次"><intProp name="LoopController.loops">2</intProp>
              </LoopController><hashTree>
              <IfController testname="进入"><stringProp name="IfController.condition">true</stringProp>
              </IfController><hashTree>{http("条件内")}</hashTree>
              <IfController testname="复杂"><stringProp name="IfController.condition">unsupported()</stringProp>
              </IfController><hashTree>{http("待确认")}</hashTree>
              </hashTree>{http("后续")}
              <GenericController enabled="false"/><hashTree>{http("禁用")}</hashTree>"""
        result = preview(contents)
        loop, sibling, disabled = result.scripts[0].steps
        condition, retained = loop.children
        guarded = condition.branch_items[0].branch_children[0]
        self.assertEqual([loop.step_no, condition.step_no, guarded.step_no, retained.step_no, sibling.step_no],
                         [1, 2, 3, 4, 5])
        self.assertEqual(loop.loop_maximums, "2")
        self.assertFalse(guarded.step_is_skipped)
        self.assertTrue(retained.step_is_skipped)
        self.assertFalse(sibling.step_is_skipped)
        self.assertEqual((disabled.step_name, disabled.step_no), ("禁用", 6))
        self.assertTrue(disabled.step_is_skipped)
        refs = {node.node_ref: node.step_no for node in result.scripts[0].node_refs}
        issue = next(item for item in result.issues if item.code == "CONTROL_FLATTENED")
        self.assertEqual([refs[key] for key in issue.affected_step_refs], [retained.step_no])
        issue = next(item for item in result.issues if item.code == "NODE_DISABLED")
        self.assertTrue(issue.must_skip)
        self.assertEqual([refs[key] for key in issue.affected_step_refs], [disabled.step_no])

    def test_header_scope_and_branch_variable_dependency(self) -> None:
        """验证同层请求头继承和未必执行的提取规则。

        :return: 无
        """
        extractor = """<JSONPostProcessor><stringProp name="JSONPostProcessor.referenceNames">order_id</stringProp>
            <stringProp name="JSONPostProcessor.jsonPathExprs">$.id</stringProp>
            <stringProp name="JSONPostProcessor.match_numbers">1</stringProp></JSONPostProcessor><hashTree/>"""
        header = """<HeaderManager><collectionProp name="HeaderManager.headers"><elementProp elementType="Header">
            <stringProp name="Header.name">X-Order</stringProp>
            <stringProp name="Header.value">${order_id}</stringProp></elementProp>
            </collectionProp></HeaderManager><hashTree/>"""
        source = http("读取", subtree=extractor)
        consumer = f"<GenericController/><hashTree>{http('使用')}{header}</hashTree>"
        sequential = preview(source + consumer).scripts[0].steps
        self.assertEqual(sequential[0].extract_variables[0].expr, "$.id")
        self.assertEqual(sequential[1].request_header[0]["value"], "${order_id}")
        self.assertFalse(sequential[1].step_is_skipped)
        guarded = '<IfController><stringProp name="IfController.condition">false</stringProp></IfController>'
        result = preview(f"{guarded}<hashTree>{source}</hashTree>{consumer}")
        self.assertTrue(result.scripts[0].steps[-1].step_is_skipped)
        self.assertIn("VARIABLE_SOURCE_MISSING", {issue.code for issue in result.issues})

    def test_malformed_and_empty_plans(self) -> None:
        """验证非计划文件和缺少配对子树时的业务错误。

        :return: 无
        """
        for content in (b"", b"<invalid", b"<file/>",
                        b"<jmeterTestPlan><hashTree><TestPlan/></hashTree></jmeterTestPlan>"):
            with self.subTest(content=content), self.assertRaises(ParameterException):
                import_jmeter_preview(content, 1, [], None)
        result = preview("<ResultCollector/><hashTree/>")
        self.assertFalse(result.scripts)
        self.assertIn("NO_HTTP_STEPS", {issue.code for issue in result.issues})

    def test_foreach_uses_numbered_values_and_exclusive_start(self) -> None:
        """验证编号变量序列的起止位置和循环输出变量。

        :return: 无
        """
        values = "".join(f'<elementProp name="item_{i}" elementType="Argument">'
                         f'<stringProp name="Argument.value">{value}</stringProp></elementProp>'
                         for i, value in enumerate(("A", "B", "C"), 1))
        variables = f'<Arguments><collectionProp name="Arguments.arguments">{values}</collectionProp></Arguments>'
        loop = """<ForeachController testname="逐项">
            <stringProp name="ForeachController.inputVal">item</stringProp>
            <stringProp name="ForeachController.startIndex">1</stringProp>
            <stringProp name="ForeachController.endIndex">3</stringProp>
            <stringProp name="ForeachController.returnVal">current</stringProp></ForeachController>"""
        result = preview(f"{variables}<hashTree/>{loop}<hashTree>{http('循环内')}</hashTree>")
        step = result.scripts[0].steps[0]
        self.assertEqual(step.loop_mode, "列表循环")
        self.assertEqual(step.loop_value, "current")
        self.assertEqual(step.loop_iterable, '["B","C"]')
        self.assertFalse(step.children[0].step_is_skipped)

    def test_non_resetting_inner_loop(self) -> None:
        """验证嵌套循环耗尽后不再重置时的转换提示。

        :return: 无
        """
        outer = '<LoopController><intProp name="LoopController.loops">3</intProp></LoopController>'
        inner = """<LoopController><intProp name="LoopController.loops">2</intProp>
            <boolProp name="LoopController.continue_forever">false</boolProp></LoopController>"""
        result = preview(f"{outer}<hashTree>{inner}<hashTree>{http('内部请求')}</hashTree></hashTree>")
        self.assertEqual(result.scripts[0].steps[0].loop_maximums, "3")
        retained = result.scripts[0].steps[0].children[0]
        self.assertEqual(retained.step_type, "HTTP请求")
        self.assertTrue(retained.step_is_skipped)

    def test_custom_thread_group_and_finite_loop_limits(self) -> None:
        """验证未知线程组与超限循环均保留请求并提示跳过。

        :return: 无
        """
        custom = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree>
            <plugin.ExampleThreadGroup/><hashTree>{http("插件内")}</hashTree>
            </hashTree></hashTree></jmeterTestPlan>"""
        result = JmeterPreviewData.model_validate(import_jmeter_preview(custom.encode(), 1, [], None))
        self.assertTrue(result.scripts[0].steps[0].step_is_skipped)
        for count in ("0", "-1", "101", "${unknown}"):
            with self.subTest(count=count):
                loop = f'<LoopController><stringProp name="LoopController.loops">{count}</stringProp></LoopController>'
                result = preview(f"{loop}<hashTree>{http('超限')}</hashTree>")
                retained = result.scripts[0].steps[0]
                self.assertEqual(retained.step_type, "HTTP请求")
                self.assertTrue(retained.step_is_skipped)
