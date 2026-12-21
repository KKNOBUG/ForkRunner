"""有限JSON路径的JMeter文本提取规则。"""

import json
import re
from collections.abc import Iterator
from typing import Any

from lxml import etree

JSON_PREFIX = "@jmeter.json.v1:"
_PATH = re.compile(r"\$(?:\.\.?[\w-]{1,100}|\[\d{1,5}\]){1,10}(?:\.?\[\*\])?")
_PART = re.compile(r"(\.\.?)([\w-]+)|\[(\d+)\]|\.?\[(\*)\]")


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
        elif wrapped or not _PATH.fullmatch(path):
            return []
        expr = JSON_PREFIX + json.dumps([path, match, default, *selector], ensure_ascii=False)
        rules.append(dict(name=name, source="Response Json", scope="SOME", expr=expr))
    return rules


def _descendants(value: Any, key: str) -> Iterator[Any]:
    """按文档顺序遍历指定键的值。

    :param value: 当前JSON节点
    :param key: 字段名
    :return: 依次命中的字段值
    """
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if key in node:
                yield node[key]
            stack.extend(reversed(node.values()))
        elif isinstance(node, list):
            stack.extend(reversed(node))


def extract_json_rows(name: str, expr: str, body: Any, lookup: dict | None = None) -> dict[str, str]:
    """恢复JSON提取器的文本结果和从一开始的行号变量。

    :param name: 提取名称
    :param expr: 编码的路径、匹配模式和默认值
    :param body: 已解析的响应
    :param lookup: 当前请求的变量池
    :return: 变量名与文本值的映射
    :raises ValueError: 非法表达式或匹配过多
    """
    data = json.loads(expr[len(JSON_PREFIX):])
    if (not isinstance(data, list) or len(data) not in (3, 7) or not all(isinstance(v, str) for v in data)
            or not _PATH.fullmatch(data[0]) or data[1] not in ("1", "-1")):
        raise ValueError("JMeter JSON提取规则无效")
    path, match, default, *selector = data
    if body is None:
        return {name: default, name + "_matchNr": "0"}
    values = [body]
    for op, key, index, wildcard in _PART.findall(path):
        selected = []
        for obj in values:
            if op == "..":
                for found in _descendants(obj, key):
                    selected.append(found)
                    if len(selected) > 10000:
                        raise ValueError("JSON提取结果超过上限")
            elif key and isinstance(obj, dict) and key in obj:
                selected.append(obj[key])
            elif wildcard and isinstance(obj, list):
                selected.extend(obj)
            elif index and isinstance(obj, list) and int(index) < len(obj):
                selected.append(obj[int(index)])
            if len(selected) > 10000:
                raise ValueError("JSON提取结果超过上限")
        values = selected
    if selector:
        field, mode, expected, target = selector
        if mode == "variable":
            if not lookup or expected not in lookup or lookup[expected] is None:
                raise ValueError("JSON筛选变量不存在")
            expected = str(lookup[expected])
        elif mode != "literal":
            raise ValueError("JSON筛选模式无效")
        selected = []
        for group in values:
            if isinstance(group, list):
                for row in group:
                    if isinstance(row, dict) and row.get(field) == expected and target in row:
                        selected.append(row[target])
                        if len(selected) > 10000:
                            raise ValueError("JSON提取结果超过上限")
        values = selected
    outputs = {name + "_matchNr": str(len(values))}
    if not values:
        outputs[name] = default
    for i, value in enumerate(values if match == "-1" else values[:1], 1):
        target = f"{name}_{i}" if match == "-1" else name
        if value is None:
            outputs[target] = ""
        elif isinstance(value, str):
            outputs[target] = value
        else:
            outputs[target] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return outputs


def stale_json_keys(results: list[dict], lookup: dict | None, rules: list) -> set[str]:
    """找出前次提取留下但本次未写入的行号。

    :param results: 本次提取明细
    :param lookup: 当前变量池
    :param rules: 原始规则列表
    :return: 应移除的旧键
    """
    if not lookup:
        return set()
    expressions = set()
    current = set()
    for item in results:
        if not item.get("success"):
            continue
        current.add(item["name"])
        if (item.get("expr") or "").startswith(JSON_PREFIX) and item["source"].lower() == "response json":
            expressions.add(item["expr"])
    stale = set()
    if not expressions:
        return stale
    for rule in rules:
        if rule.expr not in expressions:
            continue
        name = rule.name
        stale.add(name + "_matchNr")
        index = 1
        while f"{name}_{index}" in lookup:
            stale.add(f"{name}_{index}")
            index += 1
    return stale - current
