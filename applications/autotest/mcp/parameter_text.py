"""适配MCP导入和执行的JMeter文本参数。"""

from .draft_rules import SLOT

_LEGACY_JSON_PREFIXES = ("${generate_literal_text()}{", "${generate_literal_text()}[")
_LITERAL_LIMIT = 4096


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
        parts.append(slot[0])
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
        parts.append("${generate_literal_text(value=" + literal + ")}")
    return "".join(parts)
