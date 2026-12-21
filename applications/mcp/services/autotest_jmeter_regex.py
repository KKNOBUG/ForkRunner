"""JMeter首匹配规则的受限编译与执行。"""

import html
import json
import re

from lxml import etree

from ..runtime.response import ResponseHeaders

PREFIX = "@jmeter.regex.v1:"
_SOURCES = {"true": "Response Headers", "false": "Response Text", "unescaped": "Response Text",
            "as_document": "Response Text"}
_JSON_FIELD = re.compile(r'"[\w.-]{1,100}"(?:\\s\*)?:(?:\\s\*)?"')
_XML_FIELD = re.compile(r"<([A-Za-z_][\w:-]{0,80})>\(\.\*\?\)</\1>")


def _xml_pattern(pattern: str, template: str) -> list[re.Pattern]:
    """将按顺序拼接的XML捕获组拆成连续标签段。

    :param pattern: 原始标签模式
    :param template: 按顺序引用组号的逗号拼接模板
    :return: 只匹配平面标签的分段模式
    :raises ValueError: 标签、连接符或组号不受支持
    """
    fields = list(_XML_FIELD.finditer(pattern))
    if not 2 <= len(fields) <= 10 or template != ",".join(f"${i}$" for i in range(1, len(fields) + 1)):
        raise ValueError("不支持该XML模板")
    segments, end = [""], 0
    for field in fields:
        gap = pattern[end:field.start()]
        if gap == ".*" and end:
            segments.append("")
        elif gap:
            raise ValueError("不支持该标签间隔")
        name = re.escape(field[1])
        segments[-1] += rf"<{name}>([^<\r\n]*)</{name}>"
        end = field.end()
    if end != len(pattern) or len(pattern) > 512:
        raise ValueError("标签提取范围无效")
    return [re.compile(segment) for segment in segments]


def _xml_value(pattern: str, template: str, text: str, fallback: str | None) -> str | None:
    """按贪婪间隔优先级从右向左查找标签段。

    :param pattern: 标签模式
    :param template: 组号模板
    :param text: 原始响应
    :param fallback: 未匹配时的默认值
    :return: 拼接后的各组文本或默认值
    """
    segments = _xml_pattern(pattern, template)
    for line in text.splitlines():
        end, values = len(line), []
        # 保留第一段的首次匹配和后续各段的末次可行匹配，避免多个通配符组合回溯。
        for index in reversed(range(len(segments))):
            chosen = None
            for match in segments[index].finditer(line, 0, end):
                chosen = match
                if index == 0:
                    break
            if chosen is None:
                break
            end = chosen.start()
            values[0:0] = chosen.groups()
        else:
            return ",".join(values)
    return fallback


def _pattern(text: str, group: int) -> re.Pattern:
    """限制输入为固定文本和单个简单捕获组。

    :param text: 正则正文
    :param group: 模板引用的捕获组
    :return: 可用于首次匹配的表达式
    :raises ValueError: 包含不支持的模式
    """
    if not text or len(text) > 512 or group not in (0, 1):
        raise ValueError("仅支持首个匹配的完整内容或第一组")
    literal = r'(?:[^\\(){}*+?|[\]^$]|\\[.\\/?+()[\]{}^$*|-])*'
    atom = r'(?:\.|\\[dswDSW]|\[(?:\\.|[^\]\\]){1,64}\])'
    capture = rf'\({atom}(?:[+*]\??)?\)'
    json_key = _JSON_FIELD.match(text)
    if json_key and text[json_key.end():] in (r'([^"]*)"', r'(\d{17}[\dXx])"'):
        return re.compile(text)
    if not re.fullmatch(rf'(?:\(\?i\))?\^?{literal}(?:\\s\*)?{capture}{literal}\$?', text):
        raise ValueError("正则超出单捕获组范围")
    try:
        return re.compile(text)
    except re.error:
        raise ValueError("正则表达式无效") from None


def regex_rule(node: etree._Element) -> dict:
    """将JMeter正则提取配置编码到原有提取字段。

    :param node: 正则提取组件
    :return: 平台提取规则
    :raises ValueError: 来源、匹配或模板不可等价映射
    """
    fields = {p.get("name", "").removeprefix("RegexExtractor."): p.text or "" for p in node}
    name = fields.get("refname", "")
    mode = fields.get("useHeaders", "false")
    template = fields.get("template", "")
    pattern = fields.get("regex", "")
    default = fields.get("default", "")
    if (not re.fullmatch(r"[\w.-]{1,256}", name) or mode not in _SOURCES
            or fields.get("Sample.scope", "parent") not in ("", "parent", "all")
            or fields.get("match_number") != "1" or len(pattern) > 512
            or "$" + "{" in pattern + default or len(default) > 512):
        raise ValueError("不支持该正则来源、模板或匹配模式")
    extra = []
    if template in ("$0$", "$1$"):
        group = int(template[1])
        if mode == "as_document" and not _JSON_FIELD.match(pattern):
            raise ValueError("文档模式仅支持JSON文本字段")
        _pattern(pattern, group)
    elif mode == "false":
        _xml_pattern(pattern, template)
        group, extra = 1, [template]
    else:
        raise ValueError("不支持该多组来源")
    # 未配置缺省值时保留旧值，不能用上轮命中值冒充本轮提取结果。
    fallback = default if default or fields.get("default_empty_value") == "true" else None
    expr = PREFIX + json.dumps([mode, pattern, fallback, *extra], ensure_ascii=False)
    if len(expr) > 4096:
        raise ValueError("提取规则过长")
    return dict(name=name, source=_SOURCES[mode], expr=expr, scope="SOME", index=group)


def extract_regex(expr: str, index: int, source: str, body: str | None, headers: dict | None) -> str | None:
    """在单次响应内执行JMeter正则规则。

    :param expr: 已编码的模式和缺省策略
    :param index: 捕获组序号
    :param source: 提取来源
    :param body: 响应文本
    :param headers: 有序原始头及平台头部映射
    :return: 首次匹配或缺省值，未设置缺省值时返回空对象通知调用方不写入
    :raises ValueError: 规则被改为无效表达式
    """
    try:
        data = json.loads(expr[len(PREFIX):])
        if not isinstance(data, list) or len(data) not in (3, 4):
            raise ValueError
        mode, pattern, fallback, *extra = data
    except (TypeError, ValueError, RecursionError):
        raise ValueError("JMeter提取配置无效") from None
    if (not isinstance(mode, str) or mode not in _SOURCES or _SOURCES[mode].lower() != source.lower()
            or not isinstance(pattern, str) or (fallback is not None and not isinstance(fallback, str))):
        raise ValueError("JMeter提取来源或缺省值无效")
    text = body or ""
    if extra:
        if mode != "false" or index != 1 or not isinstance(extra[0], str):
            raise ValueError("多组提取配置无效")
        return _xml_value(pattern, extra[0], text, fallback)
    compiled = _pattern(pattern, index)
    if mode == "as_document" and text and not text.lstrip().startswith(("{", "[")):
        raise ValueError("仅支持JSON文档文本提取")
    if mode == "true":
        pairs = ((k.decode("latin1"), v.decode("latin1")) for k, v in headers.raw) if isinstance(
            headers, ResponseHeaders
        ) else (headers or {}).items()
        text = "\n".join(f"{key}: {value}" for key, value in pairs)
    elif mode == "unescaped":
        text = html.unescape(text)
    match = compiled.search(text)
    return match.group(index) if match else fallback
