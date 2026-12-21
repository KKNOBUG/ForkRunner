"""检查MCP客户端收到的工具参数说明。"""

import unittest

from applications.mcp.catalog import TOOLS, catalog


class ParameterDescriptionTest(unittest.TestCase):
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
