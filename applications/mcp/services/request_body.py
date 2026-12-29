"""识别可用原生正文表示的JSON对象和XML报文。"""

import json
import math
from typing import Any

from lxml import etree

from enums import AutoTestReqArgsType


def _json_object(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    """构建不会在平台序列化时丢失字段的JSON对象。

    :param fields: 保留重复键的原始字段
    :return: 按原顺序构建的对象
    :raises ValueError: 字段重复或字段名含动态表达式
    """
    obj = dict(fields)
    if len(obj) != len(fields) or any("${" in key for key in obj):
        raise ValueError("JSON字段名重复或包含动态表达式")
    return obj


def _json_number(text: str) -> float:
    """排除无法按JSON数值发送的非有限数字。

    :param text: 原始数字
    :return: 有限浮点数
    :raises ValueError: 数值非有限
    """
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("非有限数值")
    return value


def detect_request_body(text: str) -> tuple[str, dict | str]:
    """根据实际正文识别平台可表示的请求类型。

    :param text: 原始请求报文
    :return: 原生正文类型及对应的对象或原始文本
    """
    content = text.lstrip("\ufeff \r\n\t")
    # 原生步骤的request_body只接受对象，顶层数组和重复键报文保留原文。
    if content.startswith("{"):
        try:
            body = json.loads(content, object_pairs_hook=_json_object, parse_constant=_json_number, parse_float=_json_number)
        except (ValueError, RecursionError):
            return AutoTestReqArgsType.RAW.value, text
        return AutoTestReqArgsType.JSON.value, body
    if content.startswith("<"):
        parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
        try:
            root = etree.fromstring(content.encode("utf-8"), parser)
        except etree.XMLSyntaxError:
            return AutoTestReqArgsType.RAW.value, text
        if not root.getroottree().docinfo.doctype:
            return AutoTestReqArgsType.XML.value, text
    return AutoTestReqArgsType.RAW.value, text
