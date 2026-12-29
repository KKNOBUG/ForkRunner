"""检查MCP客户端收到的工具参数说明。"""

import unittest

from applications.mcp.gateway.catalog import TOOLS, catalog


class ParameterDescriptionTest(unittest.TestCase):
    def test_dify_upload_parameters(self) -> None:
        """验证Dify读取顶层字段即可组装三种上传操作且保留原联合校验。

        :return: 无
        """
        tools = {tool.name: tool for tool in catalog(frozenset(TOOLS))}
        schema = tools["prepare_script_upload"].inputSchema
        fields = schema["properties"]
        self.assertEqual(schema["required"], ["action"])
        self.assertEqual(set(fields["action"]["enum"]), {"open", "get", "upload"})
        self.assertEqual(len(schema["anyOf"]), 3)
        self.assertIn("get禁止传入", fields["request_id"]["description"])
        self.assertTrue({"project_id", "request_id", "upload_session_id", "format"} <= fields.keys())
        self.assertEqual(set(fields["files"]["items"]["required"]), {"name", "content_base64"})
        self.assertIn("object", tools["prepare_script"].inputSchema["properties"]["jmeter_environment"]["type"])
        for name in ("start_script_import", "get_script_import"):
            fields = tools[name].outputSchema["properties"]["data"]["properties"]
            self.assertTrue({"draft_id", "revision", "review_id", "state", "review_issues", "next_action"} <= fields.keys())

    def test_output_status_contract(self) -> None:
        """验证客户端可区分工具错误与导入、执行和建稿状态。

        :return: 无
        """
        schemas = {tool.name: tool.outputSchema for tool in catalog(frozenset(TOOLS))}
        for name, field, state in (
            ("prepare_script", "state", "needs_input"),
            ("start_script_import", "status", "failed"),
            ("get_script_import", "status", "partial"),
            ("run_script", "status", "blocked"),
            ("verify_script_samples", "status", "incomplete"),
        ):
            fields = schemas[name]["properties"]
            self.assertIn("工具调用", fields["ok"]["description"])
            self.assertIn(state, fields["data"]["properties"][field]["enum"])
            self.assertIn("retryable", schemas[name]["$defs"]["ToolFailure"]["properties"])

    def test_all_input_properties_have_descriptions(self) -> None:
        """检查所有工具的顶层和嵌套输入字段都有非空说明。

        :return: 无
        """
        tools = catalog(frozenset(TOOLS))
        self.assertEqual({tool.name for tool in tools}, set(TOOLS))
        for tool in tools:
            # 直接遍历定义和联合分支，避免沿引用重复展开递归步骤树。
            pending = [(tool.name, tool.inputSchema)]
            while pending:
                path, node = pending.pop()
                if isinstance(node, dict):
                    for name, field in node.get("properties", {}).items():
                        with self.subTest(parameter=f"{path}.{name}"):
                            description = field.get("description")
                            self.assertIsInstance(description, str)
                            self.assertTrue(description.strip())
                    pending.extend((f"{path}.{key}", value) for key, value in node.items())
                elif isinstance(node, list):
                    pending.extend((f"{path}[{index}]", value) for index, value in enumerate(node))
