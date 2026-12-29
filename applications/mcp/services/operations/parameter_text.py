"""适配MCP导入和执行的JMeter文本参数。"""

import re
from typing import Any

from applications.mcp.services.drafts.rules import SLOT
from applications.mcp.runtime.generators import GENERATORS

_LEGACY_JSON_PREFIXES = ("${generate_literal_text()}{", "${generate_literal_text()}[")
_LITERAL_LIMIT = 4096
_LEGACY_CALL = re.compile(r"\$\{(?P<name>" + "|".join(GENERATORS) + r")\(")


def qualify_legacy_calls(value: Any) -> Any:
    """给缺少用例编码的MCP试发请求补齐旧版函数前缀。

    :param value: 试发副本中的字段值
    :return: 保留原容器类型和原生函数的模板
    """
    if isinstance(value, str):
        return _LEGACY_CALL.sub(r"${mcp_\g<name>(", value)
    if isinstance(value, list):
        return [qualify_legacy_calls(item) for item in value]
    if isinstance(value, dict):
        return {key: qualify_legacy_calls(item) for key, item in value.items()}
    return value


def adapt_legacy_parameters(*groups: list[dict] | None) -> None:
    """在MCP执行副本中转换旧版JMeter标记的原文参数。

    :param groups: 会话变量或请求键值对列表
    :return: 无
    """
    for rows in groups:
        for row in rows or []:
            value = row.get("value")
            if isinstance(value, str) and value.startswith(_LEGACY_JSON_PREFIXES):
                row["value"] = jmeter_text_template(value)


def jmeter_text_template(value: str) -> str:
    """将JMeter混合文本编译成连续的原生文本占位符。

    :param value: 已转换函数的参数模板
    :return: 保留固定文本和动态值拼接顺序的模板
    """
    slots = list(SLOT.finditer(value))
    if len(slots) < 2:
        return value
    # 新版引擎对夹有固定字符的多个占位符尝试算术解析，JMeter参数仅需要逐段拼接。
    parts = []
    offset = 0
    for slot in slots:
        if slot.start() > offset:
            parts.append(_literal_text(value[offset:slot.start()]))
        parts.append(qualify_legacy_calls(slot[0]))
        offset = slot.end()
    if offset < len(value):
        parts.append(_literal_text(value[offset:]))
    return "".join(parts)


def _literal_text(text: str) -> str:
    """将固定片段编码为平台允许的文本生成函数。

    :param text: 不含动态占位符的文本
    :return: 符合单个生成函数长度限制的连续占位符
    """
    parts = []
    for start in range(0, len(text), _LITERAL_LIMIT):
        # 原生解析器以右花括号结束占位符，JSON括号须在字面量求值时再还原。
        literal = repr(text[start:start + _LITERAL_LIMIT]).replace("{", r"\x7b").replace("}", r"\x7d")
        parts.append("${mcp_generate_literal_text(value=" + literal + ")}")
    return "".join(parts)
