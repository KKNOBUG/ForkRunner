"""把已审核的逐场景固定值编译进私有执行树。"""

from copy import deepcopy
from typing import Any

from applications.autotest.services.autotest_runtime.datagram.value_adapter import (
    expand_dataset_general_value, expand_dataset_special_value, is_dataset_not_send_value,
)
from .rules import issue, step_entries, target_slot
from applications.mcp.runtime.expectations import static_value
from applications.mcp.errors import ToolError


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


def override_order(rule: dict) -> tuple[int, int, int]:
    """先更新字段再从深到浅按下标倒序删除数组元素。

    :param rule: 当前场景的字段覆盖
    :return: 是否删除、删除深度与数组下标的排序键
    """
    target = rule["to"]
    if target["part"] == "body" and is_dataset_not_send_value(rule["value"]):
        path = target["path"]
        last = path.rsplit("/", 1)[-1]
        return 1, -path.count("/"), -int(last) if last.isdecimal() else 0
    return 0, 0, 0


def ordered_overrides(scene: dict) -> list[dict]:
    """按原报文字段位置排列场景覆盖操作。

    :param scene: 测试数据场景
    :return: 不改变原场景定义的有序覆盖列表
    """
    return sorted(scene.get("overrides", []), key=override_order)


def apply_override(parent: dict | list, key: str | int, part: str, value: Any) -> None:
    """按平台数据源语义更新或移除一个已定位字段。

    :param parent: 已复制的请求字段容器
    :param key: 字段名或数组下标
    :param part: 请求分区
    :param value: 场景单元格值
    :return: 无
    """
    if is_dataset_not_send_value(value):
        parent.pop(key)
        return
    expanded = expand_dataset_special_value(value)
    parent[key] = deepcopy(expanded) if part == "body" else expand_dataset_general_value(expanded)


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
        if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
            return False
        return (
            (value.isascii() or is_dataset_not_send_value(value) or expand_dataset_special_value(value) is not value)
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
    overrides = [v for v in ordered_overrides(scene) if v["to"]["script_key"] == case["script_key"]]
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
                apply_override(parent, field, "body", value)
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
                if is_dataset_not_send_value(value):
                    rows.remove(matches[0])
                else:
                    apply_override(matches[0], "value", target["part"], value)
        for rule in expected:
            node = by_step[mapping[rule["step_key"]]]
            matches = [r for r in node.assert_validators or [] if r.name == rule["assertion_key"]]
            if node.step_type != "HTTP请求" or len(matches) != 1 or not static_value(rule["expected"]):
                raise ValueError("assertion")
            matches[0].except_value = deepcopy(expand_dataset_special_value(rule["expected"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise ToolError(
            "PLAN_STALE",
            "场景覆盖与实际步骤字段不一致",
            {"script_key": case["script_key"], "scene_key": scene["scene_key"]},
        ) from exc
    return frozen
