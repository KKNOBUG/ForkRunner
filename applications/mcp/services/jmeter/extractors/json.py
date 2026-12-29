"""编译JMeter的JSON提取组件。"""

import json
import re

from lxml import etree

from applications.mcp.runtime.extractors.json import (
    JSON_PATH, JSON_PREFIX, extract_json_rows as extract_json_rows, stale_json_keys as stale_json_keys,
)

# 仅识别数组字段上的字符串等值比较，变量值从会话单独读取，不拼入路径。
_FILTER = re.compile(
    r"(\$\.\.?[\w-]{1,100})\[\?\(@\.([\w-]{1,100})\s*==\s*'([\w.-]{1,200}|\$\{[\w.-]{1,240}\})'\)\]\.([\w-]{1,100})"
)


def json_rules(node: etree._Element, available: set[str] | None = None) -> list[dict]:
    """将分号分隔的同组提取配置整体编译为首项或全量规则。

    :param node: JSON提取器
    :param available: 可用于筛选的会话变量名
    :return: 原生提取项或空列表
    """
    fields = {p.get("name", "").removeprefix("JSONPostProcessor."): p.text or "" for p in node}
    # 部分计划用__V包装整组路径。该串含路径符号，不是平台合法变量名，按未命中的原文处理。
    wrapped = re.fullmatch(r"\$\{__V\((\$\.\..+)\)\}", fields.get("jsonPathExprs", ""))
    if wrapped:
        fields["jsonPathExprs"] = wrapped[1]
    columns = [fields.get(key, "").split(";") for key in
               ("referenceNames", "jsonPathExprs", "match_numbers", "defaultValues")]
    if (fields.get("Sample.scope", "parent") not in ("", "parent", "all") or fields.get("compute_concat") == "true"
            or len(set(map(len, columns))) != 1 or len(columns[0]) > 64 or len(set(columns[0])) != len(columns[0])):
        return []
    rules = []
    for name, path, match, default in zip(*columns):
        if (not re.fullmatch(r"[\w.-]{1,240}", name) or match not in ("1", "-1")
                or len(default) > 512 or "$" + "{" in default):
            return []
        selector = []
        if filtered := _FILTER.fullmatch(path):
            path, field, expected, target = filtered.groups()
            variable = expected.startswith("$" + "{")
            if variable:
                expected = expected[2:-1]
                if available is None or expected not in available:
                    return []
            selector = [field, "variable" if variable else "literal", expected, target]
        elif wrapped or not JSON_PATH.fullmatch(path):
            return []
        expr = JSON_PREFIX + json.dumps([path, match, default, *selector], ensure_ascii=False)
        rules.append(dict(name=name, source="Response Json", scope="SOME", expr=expr))
    return rules
