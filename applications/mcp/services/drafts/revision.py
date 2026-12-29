"""按预期版本编辑草稿并重新核对样例和环境。"""

from copy import deepcopy
from typing import Any

from applications.mcp.errors import ToolError
from applications.mcp.schemas.draft_schema import Binding, Input, RevisionInput, Sample, Scenario, dump
from applications.mcp.schemas.step_schema import GeneratedValue, Script, Step
from .environment import answer_environment, resolve_environments
from .flow import add_observations, apply_rules, proposal_candidates, put_key
from .rules import step_entries
from .state import acquire, get_draft, initial_baselines, preview, projects, refresh, release


def edit_list(draft: dict, edit: Any) -> tuple[list, str, str, Any]:
    """定位编辑命令的元素集合和结构模型。

    :param draft: 草稿
    :param edit: 编辑命令
    :return: 集合、键字段、键与模型
    :raises ToolError: 定位键不属于本草稿
    """
    path = edit.key.split("/")
    top = {
        "script": ("scripts", "script_key", Script),
        "binding": ("bindings", "binding_key", Binding),
        "input": ("inputs", "input_key", Input),
        "scenario": ("scenarios", "scene_key", Scenario),
    }
    if len(path) == 2 and path[0] in top:
        family, key, model = top[path[0]]
        return draft[family], key, path[1], model
    if len(path) == 3 and path[0] == "sample":
        return draft["samples"], "step_key", path[2], Sample
    if len(path) == 3 and path[0] in ("step", "generated"):
        script = next((s for s in draft["scripts"] if s["script_key"] == path[1]), None)
        if not script:
            raise ToolError("NOT_FOUND", "未找到所属脚本")
        if path[0] == "generated":
            return script.setdefault("generated_values", []), "value_key", path[2], GeneratedValue
        groups = [script.setdefault("steps", [])]
        for _, step, _ in step_entries([script]):
            if "children" in step:
                groups.append(step["children"])
            groups.extend(b.setdefault("steps", []) for b in step.get("branches", []))
        for group in groups:
            if any(s["step_key"] == path[2] for s in group):
                return group, "step_key", path[2], Step
        parent = edit.parent or {"script_key": path[1]}
        if parent == {"script_key": path[1]}:
            return groups[0], "step_key", path[2], Step
        for _, step, _ in step_entries([script]):
            if step["kind"] == "loop" and parent == {"loop_step_key": step["step_key"]}:
                return step.setdefault("children", []), "step_key", path[2], Step
            for branch in step.get("branches", []):
                if parent == {"if_step_key": step["step_key"], "branch_key": branch["branch_key"]}:
                    return branch.setdefault("steps", []), "step_key", path[2], Step
    raise ToolError("INVALID_ARGUMENT", "编辑目标位置无效")


def apply_edit(draft: dict, edit: Any) -> None:
    """原子修订工作副本中的一项业务内容。

    :param draft: 工作副本
    :param edit: 领域命令
    :return: 无
    """
    if edit.op == "exclude_import_issue":
        issue_id = edit.key.removeprefix("import_issue/")
        record = next((i for i in draft.get("import_issues", []) if i["issue_id"] == issue_id), None)
        if (
            not record
            or not edit.key.startswith("import_issue/")
            or not isinstance(edit.value, str)
            or not edit.value.strip()
        ):
            raise ToolError("INVALID_ARGUMENT", "请指定要排除的导入项及原因")
        if record["code"] in {"JMX_AI_REVIEW", "JMX_AI_INVALID"}:
            raise ToolError("INVALID_ARGUMENT", "请核对候选后通过导入工具重新提交")
        record.update(severity="warning", requires_ack=True, resolution=edit.value)
        return
    if edit.op == "set_mode":
        if edit.key != "mode" or edit.value not in ("single", "chain", "collection"):
            raise ToolError("INVALID_ARGUMENT", "脚本模式无效")
        draft["mode"] = edit.value
        return
    items, key, expected, model = edit_list(draft, edit)
    scene = edit.key.split("/")[1] if model is Sample else None
    index = next(
        (
            i
            for i, v in enumerate(items)
            if v[key] == expected and (not scene or v.get("scene_key", "default") == scene)
        ),
        None,
    )
    if edit.op in ("remove", "move"):
        if index is None:
            raise ToolError("NOT_FOUND", "未找到待编辑项")
        value = items.pop(index)
        if edit.op == "move":
            if edit.parent and model is Step:
                items = edit_list(draft, edit)[0]
            after = (
                next((i for i, v in enumerate(items) if v[key] == edit.after_key), None)
                if edit.after_key
                else -1
            )
            if after is None:
                raise ToolError("INVALID_ARGUMENT", "移动参照不属于目标容器")
            items.insert(after + 1, value)
        return
    required = {
        "script": "put_script",
        "step": "put_step",
        "generated": "put_generated_value",
        "binding": "put_binding",
        "input": "put_input",
        "scenario": "put_scenario",
        "sample": "put_sample",
    }
    if edit.op != required.get(edit.key.split("/")[0]):
        raise ToolError("INVALID_ARGUMENT", "编辑命令与目标种类不一致")
    value = dump(model.model_validate(edit.value))
    if value[key] != expected or scene and value.get("scene_key", "default") != scene:
        raise ToolError("INVALID_ARGUMENT", "编辑键与元素标识不一致")
    if index is None:
        items.append(value)
    else:
        items[index] = value


async def revise(ctx: Any, data: RevisionInput) -> dict:
    """在预期修订上合并用户的变更和响应规则。

    :param ctx: 当前用户上下文
    :param data: 修订命令
    :return: 新修订预览
    """
    old = await get_draft(ctx, data.draft_id)
    if old["revision"] != data.expected_revision:
        raise ToolError("REVISION_CONFLICT", "草稿版本已变化", {"revision": old["revision"]})
    has_edits = any((data.edits, data.observations, data.input_hints, data.field_rules, data.decisions))
    if data.jmeter_environment and (has_edits or data.environment_answer):
        raise ToolError("INVALID_ARGUMENT", "修订失败, 请单独提交JMX环境选择")
    if data.environment_answer and has_edits:
        raise ToolError("INVALID_ARGUMENT", "修订失败, 请将环境回复与其他编辑分开提交")
    if not has_edits and not data.environment_answer and not data.jmeter_environment:
        raise ToolError("INVALID_ARGUMENT", "请提供要修订的内容")
    draft = deepcopy(old)
    # 只预览、文件导入和已发布脚本的后续编辑均保留为草稿。
    if data.draft_only or old.get("publication") or old.get("import_sources"):
        draft["auto_save"] = False
    for edit in data.edits:
        apply_edit(draft, edit)
    for hint in data.input_hints:
        draft["input_hints"] = [h for h in draft["input_hints"] if h["to"] != dump(hint.to)] + [dump(hint)]
    await projects(ctx, draft)
    await add_observations(ctx, draft, [dump(o) for o in data.observations])
    apply_rules(draft, data.field_rules)
    candidates = {p["proposal_id"]: p for p in proposal_candidates(draft)}
    lookup = {step["step_key"]: script["script_key"] for script, step, _ in step_entries(draft["scripts"])}
    for decision in data.decisions:
        p = candidates.get(decision.proposal_id)
        if not p:
            raise ToolError("REVISION_CONFLICT", "建议已失效")
        if decision.decision == "keep_literal":
            draft["decisions"][p["proposal_id"]] = "keep_literal"
            continue
        if decision.decision == "reject" and "expr" not in p:
            draft["decisions"][p["proposal_id"]] = "rejected"
            continue
        if "expr" not in p or p["state"] == "ambiguous_type":
            raise ToolError("VALIDATION_FAILED", "无法采纳缺少来源证据的建议")
        state = "selected" if decision.decision == "accept" else "rejected"
        draft["decisions"][p["proposal_id"]] = state
        b = {
            "binding_key": "b_" + p["proposal_id"][2:],
            "from": {
                "script_key": lookup[p["producer_step_key"]],
                "step_key": p["producer_step_key"],
                "source": p["source"],
                "expr": p["expr"],
            },
            "to": p["targets"][0],
            "value_type": p["value_type"],
            "origin": "inferred",
            "decision": state,
        }
        put_key(draft["bindings"], "binding_key", b)
    draft["revision"] += 1
    draft["changes"] = [e.key for e in data.edits] + [d.proposal_id for d in data.decisions]
    draft.pop("publication", None)
    gate = await acquire(ctx, old, "revise:" + data.request_id)
    try:
        if await ctx.store.get("draft", data.draft_id) != old:
            raise ToolError("REVISION_CONFLICT", "草稿确认状态已变化")
        if data.environment_answer:
            await answer_environment(ctx, draft, data.environment_answer)
            draft["changes"].append("处理环境选择 " + data.environment_answer.question_id)
        else:
            if data.jmeter_environment:
                from applications.mcp.services.jmeter.environment.planning import revise_environments

                revise_environments(draft, data.jmeter_environment)
                draft["changes"].append("更新JMX执行环境计划")
            await resolve_environments(ctx, draft)
        initial_baselines(draft)
        refresh(draft)
        await ctx.store.put("draft_revision", f"{data.draft_id}:{old['revision']}", old)
        if not await ctx.store.cas("draft", data.draft_id, old["revision"], draft):
            raise ToolError("REVISION_CONFLICT", "修订版本冲突")
    finally:
        await release(ctx, gate)
    return preview(draft)
