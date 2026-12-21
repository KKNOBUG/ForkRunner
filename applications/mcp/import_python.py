"""静态识别顺序Python HTTP测试并保留赋值和断言的来源。"""

import ast
from dataclasses import dataclass
import json
import math
import re
from typing import Any
from urllib.parse import urlsplit

from .errors import ToolError
from .import_result import Conversion, sensitive_name


_MODULES = {"requests", "random", "uuid", "datetime", "time", "string"}
_METHODS = {"get", "head", "post", "put", "patch", "delete", "options"}
_TEXT_TYPES = (str, int, float, bool, type(None))


class Unmapped(ValueError):
    """记录当前语句无法静态还原的原因。"""


@dataclass(frozen=True)
class Response:
    """指向某次调用或其响应字段。"""

    step_key: str
    path: str | None = None
    source: str = "response_json"


@dataclass(frozen=True)
class Generated:
    """保留生成器的原始调用位置和类型。"""

    function: str
    kwargs: dict
    value_type: str
    location: int
    variable: str | None = None
    at_step: str | None = None


class ScriptReader:
    """读取一个独立测试入口的静态语句。"""

    def __init__(self, result: Conversion, project: int, name: str, scope: int) -> None:
        """建立入口局部名称与步骤索引。

        :param result: 整份文件的转换结果
        :param project: 草稿所属应用
        :param name: 用户可见脚本名
        :param scope: 入口序号
        :return: 无
        """
        self.result = result
        self.key = f"py_{result.source_prefix}{scope}"
        self.script = {
            "script_key": self.key,
            "name": name,
            "project_id": project,
            "case_attr": "正案例",
            "steps": [],
        }
        self.names: dict[str, Any] = {}
        self.aliases: dict[str, str] = {}
        self.shadowed_builtins: set[str] = set()
        self.steps: dict[str, dict] = {}
        self.extracts: dict[Response, str] = {}
        self.generated: dict[tuple, dict] = {}
        self.generated_names: set[str] = set()
        self.current = self.key
        self.expanded_bytes = 0

    def mark(self, node: ast.AST, category: str, code: str, text: str, **extra: Any) -> None:
        """关联语句在源文件中的位置。

        :param node: 抽象语法节点
        :param category: 转换分类
        :param code: 转换规则
        :param text: 诊断说明
        :param extra: 可公开的来源信息
        :return: 无
        """
        self.result.record(
            {"line_start": node.lineno, "line_end": node.end_lineno},
            category,
            code,
            text,
            [self.current],
            **extra,
        )

    def qualified(self, node: ast.AST) -> str:
        """按当前名称绑定还原静态模块路径。

        :param node: 属性或名称
        :return: 已识别的限定名
        """
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, "")
        if isinstance(node, ast.Attribute):
            base = self.qualified(node.value)
            return f"{base}.{node.attr}" if base else ""
        return ""

    def generator(self, node: ast.Call) -> Generated | None:
        """匹配源语言的字面量生成函数。

        :param node: 调用节点
        :return: 平台生成定义或空值
        """
        name = self.qualified(node.func)
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "round"
            and "round" not in self.shadowed_builtins
            and len(node.args) == 2
            and not node.keywords
        ):
            draw, places = node.args
            if (
                isinstance(draw, ast.Call)
                and self.qualified(draw.func) == "random.uniform"
                and len(draw.args) == 2
                and not draw.keywords
            ):
                low, high = (self.value(arg) for arg in draw.args)
                digits = self.value(places)
                if (
                    type(low) in {int, float}
                    and type(high) in {int, float}
                    and -1e15 <= low <= high <= 1e15
                    and type(digits) is int
                    and 0 <= digits <= 15
                ):
                    return Generated(
                        "generate_random_float",
                        {"min_": low, "max_": high, "num_": digits},
                        "number",
                        node.lineno,
                    )
        if name in {"random.randint", "random.randrange"} and not node.keywords:
            args = [self.value(arg) for arg in node.args]
            if not all(type(arg) is int for arg in args):
                return None
            if name == "random.randint" and len(args) == 2:
                lo, hi = args
            elif name == "random.randrange" and len(args) in {1, 2, 3} and (len(args) < 3 or args[2] == 1):
                lo, hi = (0, args[0] - 1) if len(args) == 1 else (args[0], args[1] - 1)
            else:
                return None
            if -(2**63) <= lo <= hi < 2**63:
                return Generated("generate_random_int", {"min_": lo, "max_": hi}, "integer", node.lineno)
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "join"
            and isinstance(node.func.value, ast.Constant)
            and node.func.value.value == ""
            and len(node.args) == 1
            and not node.keywords
        ):
            draw = node.args[0]
            if (
                isinstance(draw, ast.Call)
                and self.qualified(draw.func) == "random.choices"
                and len(draw.args) == len(draw.keywords) == 1
                and draw.keywords[0].arg == "k"
            ):
                population = draw.args[0]
                alphabet = (
                    "0123456789" if self.qualified(population) == "string.digits" else self.value(population)
                )
                length = self.value(draw.keywords[0].value)
                if (
                    type(length) is int
                    and 0 <= length <= 4096
                    and isinstance(alphabet, str)
                    and 0 < len(alphabet) <= 256
                ):
                    return Generated(
                        "generate_random_string",
                        {"alphabet": alphabet, "length": length},
                        "string",
                        node.lineno,
                    )
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "str"
            and "str" not in self.shadowed_builtins
            and len(node.args) == 1
            and not node.keywords
        ):
            call = node.args[0]
            if (
                isinstance(call, ast.Call)
                and self.qualified(call.func) == "uuid.uuid4"
                and not (call.args or call.keywords)
            ):
                return Generated("generate_uuid", {}, "string", node.lineno)
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "isoformat"
            and isinstance(node.func.value, ast.BinOp)
            and not (node.args or node.keywords)
        ):
            offset = node.func.value
            start, delta = offset.left, offset.right
            if (
                isinstance(offset.op, (ast.Add, ast.Sub))
                and isinstance(start, ast.Call)
                and self.qualified(start.func) == "datetime.date.today"
                and not (start.args or start.keywords)
                and isinstance(delta, ast.Call)
                and self.qualified(delta.func) == "datetime.timedelta"
                and not delta.args
                and len(delta.keywords) == 1
                and delta.keywords[0].arg == "days"
            ):
                days = self.value(delta.keywords[0].value)
                if type(days) is int and abs(days) <= 3650:
                    return Generated(
                        "generate_datetime",
                        {"fmt": "%Y-%m-%d", "day": days if isinstance(offset.op, ast.Add) else -days},
                        "string",
                        node.lineno,
                    )
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Call):
            origin = node.func.value
            if not (origin.args or origin.keywords) and self.qualified(origin.func) in {
                "datetime.datetime.now",
                "datetime.date.today",
            }:
                if (
                    node.func.attr == "isoformat"
                    and self.qualified(origin.func) == "datetime.date.today"
                    and not (node.args or node.keywords)
                ):
                    return Generated("generate_datetime", {"fmt": "%Y-%m-%d"}, "string", node.lineno)
                if node.func.attr == "strftime" and len(node.args) == 1 and not node.keywords:
                    fmt = self.value(node.args[0])
                    pattern = (
                        r"(?:%[Yymd%]|[\w .:/-]){1,100}"
                        if self.qualified(origin.func) == "datetime.date.today"
                        else r"(?:%[YymdHMSf%]|[\w .:/-]){1,100}"
                    )
                    if isinstance(fmt, str) and re.fullmatch(pattern, fmt):
                        kw = {"fmt": fmt}
                        if "%f" in fmt and self.qualified(origin.func) == "datetime.datetime.now":
                            kw["is_microsecond"] = True
                        return Generated("generate_datetime", kw, "string", node.lineno)
        return None

    def value(self, node: ast.AST) -> Any:
        """读取受支持的静态值和响应字段。

        :param node: 表达式
        :return: 值或符号化引用
        :raises Unmapped: 表达式超出已验证子集
        """
        if isinstance(node, ast.Constant) and isinstance(node.value, _TEXT_TYPES):
            if isinstance(node.value, float) and not math.isfinite(node.value):
                raise Unmapped("输入中含非有限数字")
            if isinstance(node.value, str) and "${" in node.value:
                raise Unmapped("Python 字面量含平台占位符，需确认转义")
            return node.value
        if isinstance(node, ast.Name) and node.id in self.names:
            return self.names[node.id]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self.value(node.left), self.value(node.right)
            if isinstance(left, str) and isinstance(right, str) and len(left) + len(right) <= 8192:
                return left + right
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            number = self.value(node.operand)
            if type(number) in {int, float}:
                return -number if isinstance(node.op, ast.USub) else number
        if isinstance(node, ast.Dict):
            pairs = [
                (self.value(key), self.value(val))
                for key, val in zip(node.keys, node.values)
                if key is not None
            ]
            if (
                len(pairs) == len(node.keys)
                and all(isinstance(k, str) for k, _ in pairs)
                and len(dict(pairs)) == len(pairs)
            ):
                return dict(pairs)
        if isinstance(node, ast.List):
            return [self.value(item) for item in node.elts]
        if isinstance(node, ast.Call):
            generated = self.generator(node)
            if generated:
                return generated
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "json"
                and not (node.args or node.keywords)
            ):
                resp = self.value(node.func.value)
                if isinstance(resp, Response) and resp.path is None:
                    return Response(resp.step_key, "$")
        if (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.FloorDiv)
            and isinstance(node.left, ast.Call)
        ):
            call = node.left
            divisor = self.value(node.right)
            if (
                self.qualified(call.func) == "time.time_ns"
                and not (call.args or call.keywords)
                and type(divisor) is int
                and divisor in {10**6, 10**9}
            ):
                return Generated(
                    "generate_epoch_milliseconds", {"divisor": divisor // 10**6}, "integer", node.lineno
                )
        if isinstance(node, ast.Attribute) and node.attr in {"status_code", "headers"}:
            resp = self.value(node.value)
            if isinstance(resp, Response) and resp.path is None:
                return Response(
                    resp.step_key,
                    "$",
                    "response_status" if node.attr == "status_code" else "response_headers",
                )
        if isinstance(node, ast.Subscript):
            resp = self.value(node.value)
            key = self.value(node.slice)
            if isinstance(resp, Response) and resp.path and resp.source != "response_status":
                if isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key):
                    return Response(resp.step_key, f"{resp.path}.{key}", resp.source)
                if resp.source == "response_json" and type(key) is int and key >= 0:
                    return Response(resp.step_key, f"{resp.path}[{key}]", resp.source)
        raise Unmapped("表达式依赖未支持的调用、类型或动态变量")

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
                or not isinstance(expected, _TEXT_TYPES)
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
