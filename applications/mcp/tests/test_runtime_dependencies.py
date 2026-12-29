"""核对平台执行入口的依赖边界及已发布规则兼容性。"""

import ast
import unittest
from importlib.util import resolve_name
from pathlib import Path


class RuntimeDependencies(unittest.TestCase):
    def test_runtime_imports(self) -> None:
        """检查运行模块的顶层及函数内导入均不回指MCP业务服务。

        :return: 无
        """
        root = Path(__file__).resolve().parents[1]
        for path in (root / "runtime").rglob("*.py"):
            package = ".".join(("applications", "mcp", *path.parent.relative_to(root).parts))
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    source = resolve_name("." * node.level + (node.module or ""), package)
                    names = [source + "." + alias.name for alias in node.names]
                else:
                    continue
                for name in names:
                    with self.subTest(module=path.name, line=node.lineno, dependency=name):
                        self.assertFalse(name.startswith(("applications.mcp.services.", "applications.mcp.gateway.")))

    def test_legacy_rule_imports(self) -> None:
        """核对转换入口和已发布脚本使用同一份规则实现。

        :return: 无
        """
        from applications.mcp.runtime import jdbc_query
        from applications.mcp.runtime.extractors import json, regex
        from applications.mcp.services.jmeter.extractors.json import extract_json_rows
        from applications.mcp.services.jmeter.extractors.regex import extract_regex
        from applications.mcp.services.jmeter.samplers import jdbc

        self.assertIs(extract_json_rows, json.extract_json_rows)
        self.assertIs(extract_regex, regex.extract_regex)
        self.assertIs(jdbc.bind_select, jdbc_query.bind_select)
        self.assertIs(jdbc.prepare_query, jdbc_query.prepare_query)
        self.assertIs(jdbc.execute_query, jdbc_query.execute_query)
