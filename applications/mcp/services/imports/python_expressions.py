"""静态求取Python表达式并记录变量和生成值的来源。"""

import ast
import math
import re
from dataclasses import dataclass
from typing import Any

from .result import Conversion


TEXT_TYPES = (str, int, float, bool, type(None))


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


class ExpressionReader:
    """解析入口作用域内的变量、调用和字面量。"""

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
        if isinstance(node, ast.Constant) and isinstance(node.value, TEXT_TYPES):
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
