"""静态识别顺序Python HTTP测试并保留赋值和断言的来源。"""

import ast
import json
import re
from typing import Any
from urllib.parse import urlsplit

from applications.mcp.errors import ToolError
from .python_expressions import TEXT_TYPES, ExpressionReader, Generated, Response, Unmapped
from .result import Conversion, sensitive_name


_MODULES = {"requests", "random", "uuid", "datetime", "time", "string"}
_METHODS = {"get", "head", "post", "put", "patch", "delete", "options"}


class ScriptReader(ExpressionReader):
    """读取一个独立测试入口的静态语句。"""

    def field(self, value: Any, part: str, path: str, node: ast.AST) -> Any:
        """构造请求字段并登记数据来源。

        :param value: 静态值或引用
        :param part: 目标通道
        :param path: 目标字段路径
        :param node: 来源语句
        :return: 原生请求的静态模板值
        """
        self.expanded_bytes += len(value) if isinstance(value, str) else 32
        if self.expanded_bytes > 2_000_000:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 展开后的 Python 数据量过大")
        if isinstance(value, dict):
            values = {}
            for key, entry in value.items():
                target = path + "/" + key.replace("~", "~0").replace("/", "~1") if part == "body" else key
                if sensitive_name(key):
                    self.mark(node, "config_needed", "SECRET_INPUT", "凭证字段需从受控配置补齐")
                    values[key] = ""
                else:
                    values[key] = self.field(entry, part, target, node)
            return values
        if isinstance(value, list):
            return [self.field(v, part, f"{path}/{i}", node) for i, v in enumerate(value)]
        if isinstance(value, Response):
            if value not in self.extracts:
                key = f"{value.step_key}_out_{len(self.extracts) + 1}"
                self.extracts[value] = key
                self.steps[value.step_key].setdefault("extracts", []).append(
                    {"name": key, "source": value.source, "expr": value.path}
                )
            binding = {
                "binding_key": f"{self.current}_b{len(self.result.bindings) + 1}",
                "from": {
                    "script_key": self.key,
                    "step_key": value.step_key,
                    "source": value.source,
                    "expr": value.path,
                },
                "to": {"script_key": self.key, "step_key": self.current, "part": part, "path": path},
                "origin": "source",
            }
            if value.source == "response_json":
                binding.update(decision="proposed", value_type="string")
                self.mark(
                    node,
                    "config_needed",
                    "OUTPUT_TYPE_REQUIRED",
                    "请确认响应 JSON 字段的类型和请求目标的序列化方式",
                )
            else:
                binding.update(decision="selected", value_type="string")
            self.result.bindings.append(binding)
            return "${" + self.extracts[value] + "}"
        if isinstance(value, Generated):
            target = {"step_key": self.current, "part": part, "path": path}
            key = (value.variable,) if value.variable else (self.current, part, path)
            if key not in self.generated:
                value_key = f"{self.key}_value_{len(self.generated) + 1}"
                evaluation = (
                    {"when": "case_start"}
                    if value.variable
                    else {"when": "field_read", "step_key": self.current}
                )
                if value.at_step:
                    evaluation = {"when": "step_enter", "step_key": value.at_step}
                entry = {
                    "value_key": value_key,
                    "function": value.function,
                    "kwargs": value.kwargs,
                    "result_type": value.value_type,
                    "evaluation": evaluation,
                    "targets": [],
                }
                if value.variable:
                    entry["variable_name"] = value.variable
                self.generated[key] = entry
                self.script.setdefault("generated_values", []).append(entry)
            entry = self.generated[key]
            entry["targets"].append(target)
            self.result.record(
                {"line_start": value.location, "line_end": value.location},
                "mapped",
                "PY_GENERATOR",
                "已映射系统函数",
                [self.current],
                field_path=path,
                value_key=entry["value_key"],
                native_call=value.function,
                evaluation=entry["evaluation"],
                result_type=value.value_type,
                rule_version="python-1",
                occurrence_index=0,
            )
            return ""
        return value

    def validate_request_values(self, values: dict) -> None:
        """核对字段类型并按原客户端规则规范化查询值。

        :param values: 来源请求的符号值
        :return: 无
        :raises Unmapped: 字段的编码或类型无法保持

        单次调用，仅用于主干解耦，无复用意图
        """
        for key in ("headers", "params", "json", "data"):
            if key in values and not isinstance(values[key], dict):
                raise Unmapped("仅支持键值形式的请求头、查询参数、对象 JSON 和表单")
        if any(not isinstance(entry, str) for entry in values.get("data", {}).values()):
            raise Unmapped("暂仅支持字符串键值的表单")
        for entry in values.get("headers", {}).values():
            if not (
                isinstance(entry, (str, Response))
                or isinstance(entry, Generated)
                and entry.value_type == "string"
            ):
                raise Unmapped("请求头需要字符串值或已知的字符串来源")
        if "params" in values:
            query = {}
            for key, entry in values["params"].items():
                if isinstance(entry, (list, dict)):
                    raise Unmapped("查询参数中的多值或对象需要核对序列化")
                if entry is not None:
                    query[key] = str(entry) if type(entry) in {bool, int, float} else entry
            values["params"] = query
        pending = [values]
        seen = set()
        while pending:
            entry = pending.pop()
            if isinstance(entry, (dict, list)) and id(entry) not in seen:
                seen.add(id(entry))
                pending.extend(entry.values() if isinstance(entry, dict) else entry)
            elif isinstance(entry, Response) and (not entry.path or entry.source == "response_status"):
                raise Unmapped("整个响应对象或状态值暂不能注入请求")

    def request(self, call: ast.Call) -> Response | None:
        """将识别出的请求写入步骤树。

        :param call: 请求调用
        :return: 响应引用或空值
        :raises Unmapped: 请求包含不可还原的字段
        """
        name = self.qualified(call.func)
        if not name.startswith("requests.") or name[9:] not in _METHODS | {"request"}:
            return None
        args = list(call.args)
        kw = {item.arg: item.value for item in call.keywords}
        allowed = {"url", "headers", "params", "json", "data", "allow_redirects"} | (
            {"method"} if name == "requests.request" else set()
        )
        if set(kw) - allowed or len(kw) != len(call.keywords):
            raise Unmapped("请求参数含未支持的会话、认证、文件、超时或动态参数")
        method = name[9:].upper()
        if method == "REQUEST":
            expr = args.pop(0) if args else kw.pop("method", None)
            method = self.value(expr) if expr else None
        url_expr = args.pop(0) if args else kw.pop("url", None)
        url = self.value(url_expr) if url_expr else None
        if (
            args
            or "url" in kw
            or "method" in kw
            or not isinstance(method, str)
            or method.lower() not in _METHODS
            or not isinstance(url, str)
        ):
            raise Unmapped("需要明确的 HTTP 方法与地址")
        try:
            parts = urlsplit(url)
            if (
                parts.scheme not in {"http", "https"}
                or not parts.hostname
                or parts.username
                or parts.password
                or parts.query
                or parts.fragment
            ):
                raise Unmapped("请通过应用配置补齐安全地址，并用 params 明确列出查询参数")
        except ValueError as error:
            raise Unmapped("请求地址需要重新配置") from error
        if "data" in kw and "json" in kw:
            raise Unmapped("请求同时含多种正文编码，需要确认实际发送内容")
        values = {key: self.value(expr) for key, expr in kw.items()}
        self.validate_request_values(values)
        self.current = f"{self.key}_step_{len(self.steps) + 1}"
        req = {"method": method.upper(), "url": url, "body_kind": "none"}
        for key, part in (("headers", "header"), ("params", "query")):
            if key in values:
                req["headers" if key == "headers" else "query"] = self.field(values[key], part, "", call)
        if "json" in values:
            req.update(body_kind="json", body=self.field(values["json"], "body", "", call))
        if "data" in values:
            rows = self.field(values["data"], "form", "", call)
            req.update(body_kind="form_urlencoded", body=[{"key": k, "value": v} for k, v in rows.items()])
        step = {
            "step_key": self.current,
            "kind": "http",
            "name": f"{method.upper()} {parts.path or '/'}"[:255],
            "request": req,
        }
        self.script["steps"].append(step)
        self.steps[self.current] = step
        self.mark(call, "mapped", "PY_HTTP", "已转换 HTTP 调用")
        if values.get("allow_redirects", method.upper() != "HEAD") is not False:
            self.mark(call, "changed", "REDIRECT_POLICY", "源请求允许重定向，请确认平台单次请求行为")
        return Response(self.current)

    def read(self, node: ast.stmt) -> None:
        """按照源码顺序处理一个语句。

        :param node: 来源语句
        :return: 无
        :raises Unmapped: 当前语句需人工补配
        """
        self.current = self.key
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                root = node.module if isinstance(node, ast.ImportFrom) else alias.name
                local = alias.asname or alias.name
                self.shadowed_builtins.add(local)
                self.aliases.pop(local, None)
                self.names.pop(local, None)
                if root in _MODULES and alias.name != "*" and not getattr(node, "level", 0):
                    self.aliases[local] = root + "." + alias.name if isinstance(node, ast.ImportFrom) else root
                else:
                    raise Unmapped("导入的模块或插件需要人工确认")
            return
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) != 1 or not isinstance(targets[0], ast.Name) or node.value is None:
                raise Unmapped("仅支持给单个变量显式赋值")
            key = targets[0].id
            self.shadowed_builtins.add(key)
            try:
                val = self.request(node.value) if isinstance(node.value, ast.Call) else None
                if val is None:
                    val = self.value(node.value)
            finally:
                self.names.pop(key, None)
                self.aliases.pop(key, None)
            if sensitive_name(key) and isinstance(val, str):
                raise Unmapped("请用受控配置替代源码凭证")
            if isinstance(val, Generated) and not val.variable:
                if key in self.generated_names:
                    raise Unmapped("同名生成变量被重新赋值，需要确认消费范围")
                start = f"{self.key}_step_{len(self.steps) + 1}" if self.steps else None
                val = Generated(val.function, val.kwargs, val.value_type, val.location, key, start)
                self.generated_names.add(key)
            self.names[key] = val
            return
        if isinstance(node, ast.Expr):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                return
            if isinstance(node.value, ast.Call) and self.request(node.value):
                return
        if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare) and len(node.test.ops) == 1:
            ref = self.value(node.test.left)
            expected = self.value(node.test.comparators[0])
            ops = {
                ast.Eq: "等于",
                ast.NotEq: "不等于",
                ast.Gt: "大于",
                ast.GtE: "大于等于",
                ast.Lt: "小于",
                ast.LtE: "小于等于",
            }
            op = ops.get(type(node.test.ops[0]))
            if (
                not isinstance(ref, Response)
                or not ref.path
                or not op
                or not isinstance(expected, TEXT_TYPES)
                or expected is None
            ):
                raise Unmapped("断言需要明确的单个响应字段和字面量期望")
            self.current = ref.step_key
            if ref.source == "response_status" and type(expected) is not int:
                raise Unmapped("状态码断言需要整数期望")
            if ref.source != "response_status" and (
                not isinstance(expected, str)
                or not re.fullmatch(r"[A-Za-z][A-Za-z_ -]*", expected)
                or expected.lower() in {"true", "false", "null"}
                or op not in {"等于", "不等于"}
            ):
                raise Unmapped("源断言的严格类型与平台比较规则需要核对")
            rules = self.steps[ref.step_key].setdefault("assertions", [])
            rules.append(
                {
                    "assertion_key": f"check_{len(rules) + 1}",
                    "source": ref.source,
                    "expr": ref.path,
                    "op": op,
                    "expected": expected,
                }
            )
            self.mark(node, "mapped", "PY_ASSERT", "已映射显式断言")
            return
        if not isinstance(node, ast.Pass):
            raise Unmapped("包含尚未映射的控制流、函数或副作用，未展开其中的请求")


def convert_python(content: bytes, name: str, project: int, result: Conversion) -> None:
    """将UTF8源文件静态转换为独立入口草稿。

    :param content: 源文件字节
    :param name: 主文件名称
    :param project: 应用标识
    :param result: 输出清单
    :return: 无
    :raises ToolError: 文件语法或输入规模不符合要求
    """
    try:
        module = ast.parse(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, SyntaxError, ValueError, RecursionError) as exc:
        raise ToolError(
            "INVALID_ARGUMENT",
            "导入失败, Python 语法或编码无效",
            {"line_start": getattr(exc, "lineno", 1) or 1},
        ) from None
    if sum(1 for _ in ast.walk(module)) > 12000:
        raise ToolError("INVALID_ARGUMENT", "导入失败, Python 语法节点超过上限")
    prelude = []
    entries = []
    top = []
    for stmt in module.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name.startswith("test_"):
            entries.append((stmt.name, stmt.body, stmt))
        elif (
            isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign))
            and not top
            and not entries
        ):
            if isinstance(stmt, (ast.Import, ast.ImportFrom)) or (
                getattr(stmt, "value", None) and isinstance(stmt.value, (ast.Constant, ast.Dict, ast.List))
            ):
                prelude.append(stmt)
            else:
                top.append(stmt)
        elif not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top.append(stmt)
        elif stmt.decorator_list or isinstance(stmt, ast.AsyncFunctionDef):
            result.record(
                {"line_start": stmt.lineno, "line_end": stmt.end_lineno},
                "unsupported",
                "PY_ENTRY",
                "异步入口或装饰器需要人工确认",
                [],
            )
    if top or not entries:
        entries.insert(0, (name.removesuffix(".py"), top, None))
    if len(entries) > 64:
        raise ToolError("INVALID_ARGUMENT", "导入失败, 独立测试入口过多")
    module_defs = {
        s.name for s in module.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    for index, (label, body, definition) in enumerate(entries, 1):
        reader = ScriptReader(result, project, label, index)
        if definition and (
            definition.decorator_list
            or definition.args.args
            or definition.args.kwonlyargs
            or definition.args.posonlyargs
            or definition.args.vararg
            or definition.args.kwarg
        ):
            reader.mark(definition, "unsupported", "PY_FIXTURE", "测试依赖参数、装饰器或 fixture，需要配置入口")
        if top and definition:
            reader.mark(
                definition,
                "unsupported",
                "PY_MIXED_ENTRIES",
                "模块顶层有可执行语句，需要选择入口和初始化范围",
            )
        for i, stmt in enumerate([*prelude, *body]):
            if i == len(prelude):
                blocked = set(module_defs)
                if definition:
                    # Python 编译函数时确定局部名称，赋值前不能从同名模块或内建函数读取。
                    blocked.update(
                        n.id
                        for n in ast.walk(definition)
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                    )
                    blocked.update(
                        a.arg
                        for a in [
                            *definition.args.args,
                            *definition.args.kwonlyargs,
                            *definition.args.posonlyargs,
                        ]
                    )
                    for n in ast.walk(definition):
                        if isinstance(n, (ast.Import, ast.ImportFrom)):
                            blocked.update(a.asname or a.name for a in n.names)
                reader.shadowed_builtins.update(blocked)
                for key in blocked:
                    reader.aliases.pop(key, None)
                    reader.names.pop(key, None)
            try:
                reader.read(stmt)
            except (Unmapped, RecursionError) as exc:
                reader.mark(
                    stmt,
                    "unsupported",
                    "PY_UNSUPPORTED",
                    str(exc) if isinstance(exc, Unmapped) else "表达式嵌套过深",
                )
        if reader.steps:
            result.scripts.append(reader.script)
        if len(json.dumps(result.scripts, ensure_ascii=False)) > 2_000_000:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 展开的 Python 请求数据过大")
