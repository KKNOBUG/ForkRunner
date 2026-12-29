"""草稿的控制流、依赖推断、报文字段定位与发布检查。"""

import hashlib
import json
import re
from collections.abc import Iterator
from typing import Any
from xml.etree import ElementTree

from applications.mcp.runtime.expectations import template_values as template_values
from applications.mcp.runtime.generators import literal_call, typed_generator


PATH_TOKEN = re.compile(r"(?:\.([\w-]+)|\[([0-9]+)\])")
VARIABLE = re.compile(r"\$\{([A-Za-z][A-Za-z0-9_]{0,63})\}")
SLOT = re.compile(r"\$\{([^{}]*)\}")
SENSITIVE = re.compile(
    r"passw(?:or)?d|token|secret|authorization|cookie|private.?key|api.?key|credential", re.I
)
COMPARISONS = {
    "等于",
    "不等于",
    "大于",
    "大于等于",
    "小于",
    "小于等于",
    "长度等于",
    "数组长度等于",
    "包含",
    "不包含",
    "属于集合",
    "不属于集合",
    "以...开始",
    "以...结束",
    "不为空",
    "为空",
}
MISSING = object()


def digest(value: Any) -> str:
    """计算业务结构的稳定摘要。

    :param value: 可序列化的业务结构
    :return: 十六进制摘要
    """
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def step_entries(scripts: list[dict]) -> Iterator[tuple[dict, dict, tuple]]:
    """按执行顺序返回每步的脚本及控制作用域。

    :param scripts: 脚本列表
    :return: 脚本与步骤以及嵌套控制路径
    """
    for script in scripts:
        stack = [(step, ()) for step in reversed(script.get("steps", []))]
        while stack:
            step, scope = stack.pop()
            yield script, step, scope
            stack.extend((child, scope + (step["step_key"],)) for child in reversed(step.get("children", [])))
            for branch in reversed(step.get("branches", [])):
                stack.extend(
                    (child, scope + (step["step_key"], branch["branch_key"]))
                    for child in reversed(branch.get("steps", []))
                )


def redact(value: Any) -> Any:
    """生成可返回给调用者的业务字段摘要。

    :param value: 结构化数据
    :return: 已屏蔽凭据字段的结构
    """
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        target = value.get("to")
        path = target.get("path", "") if isinstance(target, dict) else ""
        sensitive_value = any(
            SENSITIVE.search(str(v))
            for v in (value.get("key", ""), value.get("name", ""), path, value.get("expr", ""))
        )
        return {
            key: "[已隐藏]"
            if SENSITIVE.search(str(key)) or (key in ("value", "expected", "actual") and sensitive_value)
            else redact(item)
            for key, item in value.items()
        }
    return value


def source_path(expr: str) -> list[str | int]:
    """解析平台支持的单值路径。

    :param expr: JSONPath表达式
    :return: 属性名与数组下标
    :raises ValueError: 路径无法确定唯一位置
    """
    if not expr.startswith("$"):
        raise ValueError("路径须以 $ 开头")
    cursor, parts = 1, []
    while cursor < len(expr):
        token = PATH_TOKEN.match(expr, cursor)
        if not token:
            raise ValueError("只支持确定的属性名或非负下标")
        parts.append(token[1] if token[1] is not None else int(token[2]))
        cursor = token.end()
    return parts


def read_rule(sample: dict, rule: dict) -> Any:
    """读取一次请求或响应中的确定字段。

    :param sample: 请求或响应样例
    :param rule: 来源与路径
    :return: 匹配值或缺失标记
    """
    side, representation = rule["source"].split("_", 1)
    message = sample.get(side)
    if not isinstance(message, dict):
        return MISSING
    if representation == "xml":
        from applications.autotest.services.autotest_runtime.exchange.extractors import Extractors

        try:
            return Extractors.extract_from_source(
                source=rule["source"].replace("_", " "), expr=rule["expr"], range_type=rule.get("scope", "SOME"),
                index=rule.get("index") if rule.get("match") == "index" else None,
                **{f"{side}_text": message.get("body")},
            )
        except ValueError:
            return MISSING
    field = {"json": "body", "headers": "headers", "status": "status"}[representation]
    value = message.get(field, MISSING)
    if rule.get("scope") == "ALL":
        return value
    parts = source_path(rule["expr"])
    if rule.get("match") == "index":
        if type(rule.get("index")) is not int:
            return MISSING
        parts.append(rule["index"])
    for key in parts:
        if isinstance(value, dict) and isinstance(key, str):
            value = value.get(key, MISSING)
        elif isinstance(value, list) and isinstance(key, int) and key < len(value):
            value = value[key]
        else:
            return MISSING
    return value


def target_slot(request: dict, target: dict) -> tuple[dict | list, Any]:
    """定位请求中已有的绑定目标。

    :param request: 请求字段
    :param target: 目标部分与路径
    :return: 父容器与实际键
    :raises ValueError: 路径缺失或非法
    """
    part, path = target["part"], target["path"]
    if part in {"header", "query"}:
        mapping = request.get({"header": "headers", "query": "query"}[part], {})
        key = (
            next((item for item in mapping if item.lower() == path.lower()), path) if part == "header" else path
        )
        if key not in mapping:
            raise ValueError("目标键不存在")
        return mapping, key
    if not path.startswith("/") or re.search(r"~(?![01])", path):
        raise ValueError("目标正文须使用有效的非根 JSON Pointer")
    parent = request.get("body")
    parts = path[1:].split("/")
    for index, raw in enumerate(parts):
        key = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(parent, list) and re.fullmatch(r"0|[1-9]\d*", key) and int(key) < len(parent):
            key = int(key)
        elif not isinstance(parent, dict) or key not in parent:
            raise ValueError("目标路径不存在")
        if index == len(parts) - 1:
            return parent, key
        parent = parent[key]
    raise ValueError("目标路径不存在")


def safe_template(text: str, *, jmeter: bool = False) -> bool:
    """校验文本中的占位符可由受限生成函数或变量解析。

    :param text: 模板字段
    :param jmeter: 是否为受控导入的脚本
    :return: 所有占位符均合法
    """
    if typed_generator(text):
        return True
    for item in SLOT.finditer(text):
        if jmeter:
            from applications.mcp.schemas.step_schema import JMX_VARIABLE
            if JMX_VARIABLE.fullmatch(item[1]):
                continue
        if not VARIABLE.fullmatch(item[0]) and not literal_call(item[1]):
            return False
    return "$" + "{" not in SLOT.sub("", text)


def issue(code: str, message: str, *keys: str) -> dict:
    """构造定位到草稿元素的发布诊断。

    :param code: 诊断代码
    :param message: 显示文本
    :param keys: 关联元素
    :return: 稳定的诊断项
    """
    return {
        "issue_id": digest([code, keys, message])[:24],
        "code": code,
        "severity": "blocking",
        "requires_ack": False,
        "message": message,
        "affected_keys": list(keys),
    }


def value_type(value: Any) -> str:
    """返回JSON值的类型名。

    :param value: JSON值
    :return: 类型名称
    """
    return {
        str: "string",
        bool: "boolean",
        int: "integer",
        float: "number",
        list: "array",
        dict: "object",
        type(None): "null",
    }[type(value)]


def check_rule(rule: dict, key: str) -> list[dict]:
    """检查提取和断言能否映射到平台执行器。

    :param rule: 提取或断言规则
    :param key: 步骤键
    :return: 阻塞问题列表
    """
    if rule.get("scope") == "ALL":
        return []
    if rule["source"].endswith("_xml"):
        # 属性由原生XPathUtils单独读取，仅校验其父元素路径。
        parent = rule["expr"].rsplit("/@", 1)[0]
        try:
            ElementTree.Element("root").findall("." if parent.startswith("@") else parent)
        except (SyntaxError, TypeError, KeyError):
            return [issue("UNSUPPORTED_PATH", "请提供平台支持的 XPath 元素或属性路径", key)]
    else:
        try:
            source_path(rule["expr"])
        except ValueError:
            return [issue("UNSUPPORTED_PATH", "提取路径需要确定的属性名与非负下标", key)]
    if rule.get("match") == "index" and rule.get("index") is None:
        return [issue("MISSING_INDEX", "请选择提取下标", key)]
    if rule["source"] == "response_status" and rule["expr"] != "$":
        return [issue("UNSUPPORTED_STATUS_SOURCE", "状态码来源只支持根路径", key)]
    if "op" in rule and (
        rule["op"] not in COMPARISONS
        or (rule["op"] not in {"为空", "不为空"} and "expected" not in rule and not rule.get("expected_from"))
    ):
        return [issue("INVALID_ASSERTION", "请使用平台比较符并填写期望值", key)]
    return []
