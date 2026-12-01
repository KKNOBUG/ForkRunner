"""选择已发布原生断言在当前数据场景下的期望值。"""

import json
from typing import Any

MARK = "scriptrunner.mcp.matrix.expected.v1"


def resolve_matrix_expectations(rules: Any, payload: dict | None) -> tuple[Any, dict | None]:
    """解析显式标记的场景期望并保留其他原生数据断言。

    :param rules: 原生断言配置
    :param payload: 当前步骤选定的数据源场景
    :return: 本次使用的原生断言及其余数据源断言
    """
    marked = [
        r
        for r in rules or []
        if isinstance(getattr(r, "except_value", None), dict)
        and set(r.except_value) == {MARK, "default"}
        and r.except_value[MARK] == r.name
    ]
    if not marked:
        return rules, payload
    normalized = {**(payload or {}), "assert_body": dict((payload or {}).get("assert_body") or {})}
    effective = {}
    for rule in marked:
        key = "@mcp.expected." + rule.name
        value = rule.except_value["default"]
        if key in normalized["assert_body"]:
            value = json.loads(normalized["assert_body"].pop(key))
            from .draft_scenarios import static_value

            if not static_value(value):
                raise ValueError("场景断言期望值须为固定数据")
        effective[rule.name] = rule.model_copy(update={"except_value": value})
    return [effective.get(r.name, r) for r in rules], normalized if payload is not None else None
