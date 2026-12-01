"""把已审核的逐场景固定值编译进私有执行树。"""

from copy import deepcopy
from typing import Any

from .draft_rules import issue, step_entries, target_slot, template_values
from .errors import ToolError


def static_value(value: Any) -> bool:
    """确认数据可以作为纯字面量进入原生渲染器。

    :param value: 场景值
    :return: 是否仅包含固定数据
    """
    return all(
        "$" + "{" not in text and "{{" not in text and text != "mcp_generated"
        for text in template_values(value)
    )


def address(target: dict) -> tuple:
    """归一化一个请求字段位置。

    :param target: 请求目标
    :return: 脚本、步骤、部分及字段路径
    """
    path = target["path"].casefold() if target["part"] == "header" else target["path"]
    return target["script_key"], target["step_key"], target["part"], path


def overlaps(first: tuple, second: tuple) -> bool:
    """判断两个字段的位置是否相同或互为JSON祖先。

    :param first: 第一处字段
    :param second: 第二处字段
    :return: 是否可能覆盖同一数据
    """
    return first[:3] == second[:3] and (
        first[3] == second[3]
        or first[2] == "body"
        and (first[3].startswith(second[3] + "/") or second[3].startswith(first[3] + "/"))
    )


def safe_override(target: dict, value: Any) -> bool:
    """检查覆盖值的原生序列化与受控HTTP目标。

    :param target: 请求写入位置
    :param value: 场景参数
    :return: 是否可写成确定的请求值
    """
    if not static_value(value):
        return False
    if target["part"] == "header":
        name = target["path"].lower()
        forbidden = {
            "host",
            "forwarded",
            "proxy-authorization",
            "connection",
            "transfer-encoding",
            "content-length",
        }
        return (
            isinstance(value, str)
            and all(32 <= ord(c) < 127 for c in value)
            and name not in forbidden
            and not name.startswith("x-forwarded-")
        )
    if target["part"] == "query":
        return isinstance(value, str)
    return True


def scenario_issues(draft: dict, scene: dict) -> list[dict]:
    """校验场景的绑定冲突、正式断言及覆盖位置。

    :param draft: 草稿定义
    :param scene: 待发布场景
    :return: 须先解决的场景诊断
    """
    key = scene["scene_key"]
    steps = {(s["script_key"], n["step_key"]): n for s, n, _ in step_entries(draft["scripts"])}
    occupied = [address(b["to"]) for b in draft["bindings"] if b.get("decision", "selected") == "selected"]
    occupied.extend(
        address({"script_key": s["script_key"], **t})
        for s in draft["scripts"]
        for g in s.get("generated_values", [])
        for t in g["targets"]
    )
    problems = []
    for override in scene.get("overrides", []):
        target, value = override["to"], override["value"]
        identity = address(target)
        step = steps.get(identity[:2]) or {}
        try:
            req = step.get("request") or {}
            parent, field = target_slot(req, target)
            valid = (
                step.get("kind") == "http"
                and (target["part"] != "body" or req.get("body_kind") == "json")
                and safe_override(target, value)
                and static_value(parent[field])
                and not any(overlaps(identity, other) for other in occupied)
            )
        except ValueError:
            valid = False
        if not valid:
            problems.append(
                issue(
                    "SCENARIO_OVERRIDE_CONFLICT",
                    "覆盖位置缺失、涉及动态来源或无法按原生类型写入",
                    key,
                    target["step_key"],
                    target["path"],
                )
            )
        occupied.append(identity)
    chosen = set()
    for expectation in scene.get("expectations", []):
        ident = tuple(expectation[k] for k in ("script_key", "step_key", "assertion_key"))
        step = steps.get(ident[:2]) or {}
        rule = next((r for r in step.get("assertions", []) if r["assertion_key"] == ident[2]), None)
        if (
            not rule
            or rule.get("expected_from")
            or not static_value(expectation["expected"])
            or ident in chosen
        ):
            problems.append(
                issue("SCENARIO_EXPECTATION_CONFLICT", "场景期望缺少唯一的固定原生断言", key, *ident)
            )
        chosen.add(ident)
    return problems


def apply_case_scenario(tree: Any, case: dict, scene: dict) -> Any:
    """按正式步骤映射给当前场景生成独立执行树。

    :param tree: 已授权且目标被冻结的原生树
    :param case: 已发布的步骤映射
    :param scene: 已确认的场景
    :return: 保留目标环境的场景专属树
    :raises ToolError: 绑定后的正式树无法承载改写
    """
    overrides = [v for v in scene.get("overrides", []) if v["to"]["script_key"] == case["script_key"]]
    expected = [v for v in scene.get("expectations", []) if v["script_key"] == case["script_key"]]
    if not overrides and not expected:
        return tree
    frozen = tree.model_copy(deep=True)
    mapping = {r["step_key"]: (r["step_id"], r["step_code"]) for r in case["step_map"]}
    by_step = {}
    pending = list(frozen.root_steps)
    while pending:
        node = pending.pop()
        by_step[(node.step_id, node.step_code)] = node
        pending.extend(node.children or [])
        for branch in node.branch_items or []:
            pending.extend(branch.branch_children or [])
    try:
        for rule in overrides:
            target, value = rule["to"], rule["value"]
            node = by_step[mapping[target["step_key"]]]
            if node.step_type != "HTTP请求" or not safe_override(target, value):
                raise ValueError("target")
            if target["part"] == "body":
                if node.request_args_type != "json":
                    raise ValueError("body")
                parent, field = target_slot({"body": node.request_body}, target)
                if not static_value(parent[field]):
                    raise ValueError("dynamic")
                parent[field] = deepcopy(value)
            else:
                rows = node.request_header if target["part"] == "header" else node.request_params
                wanted = address(target)[3]
                matches = [
                    r
                    for r in rows or []
                    if (r["key"].casefold() if target["part"] == "header" else r["key"]) == wanted
                ]
                if len(matches) != 1 or not static_value(matches[0].get("value")):
                    raise ValueError("row")
                matches[0]["value"] = value
        for rule in expected:
            node = by_step[mapping[rule["step_key"]]]
            matches = [r for r in node.assert_validators or [] if r.name == rule["assertion_key"]]
            if node.step_type != "HTTP请求" or len(matches) != 1 or not static_value(rule["expected"]):
                raise ValueError("assertion")
            matches[0].except_value = deepcopy(rule["expected"])
    except (KeyError, ValueError, TypeError) as exc:
        raise ToolError(
            "PLAN_STALE",
            "场景覆盖与实际步骤字段不一致",
            {"script_key": case["script_key"], "scene_key": scene["scene_key"]},
        ) from exc
    return frozen
