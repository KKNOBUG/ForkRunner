"""编译JMeter正则提取组件。"""

import json
import re

from lxml import etree

from applications.mcp.runtime.extractors.regex import (
    JSON_FIELD, PREFIX, SOURCES, compile_pattern, compile_xml_pattern, extract_regex as extract_regex,
)
from applications.mcp.runtime.response import ResponseHeaders as ResponseHeaders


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
    if (not re.fullmatch(r"[\w.-]{1,256}", name) or mode not in SOURCES
            or fields.get("Sample.scope", "parent") not in ("", "parent", "all")
            or fields.get("match_number") != "1" or len(pattern) > 512
            or "$" + "{" in pattern + default or len(default) > 512):
        raise ValueError("不支持该正则来源、模板或匹配模式")
    extra = []
    if template in ("$0$", "$1$"):
        group = int(template[1])
        if mode == "as_document" and not JSON_FIELD.match(pattern):
            raise ValueError("文档模式仅支持JSON文本字段")
        compile_pattern(pattern, group)
    elif mode == "false":
        compile_xml_pattern(pattern, template)
        group, extra = 1, [template]
    else:
        raise ValueError("不支持该多组来源")
    # 未配置缺省值时保留旧值，不能用上轮命中值冒充本轮提取结果。
    fallback = default if default or fields.get("default_empty_value") == "true" else None
    expr = PREFIX + json.dumps([mode, pattern, fallback, *extra], ensure_ascii=False)
    if len(expr) > 4096:
        raise ValueError("提取规则过长")
    return dict(name=name, source=SOURCES[mode], expr=expr, scope="SOME", index=group)
