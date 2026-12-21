"""编排可恢复的脚本草稿、离线验证和确认发布。"""

from copy import deepcopy
import asyncio
import secrets
import time
from typing import Any

from pydantic import ValidationError

from .draft_compile import evaluate
from .draft_defaults import publication_defaults
from .draft_environment import answer_environment, resolve_environments
from .draft_flow import add_observations, apply_rules, proposal_candidates, put_key, verify_samples
from .draft_rules import digest, issue, redact, step_entries
from .draft_schema import (
    Binding,
    GeneratedValue,
    Input,
    NewDraft,
    RevisionInput,
    Sample,
    Save,
    Scenario,
    Script,
    Step,
    Verify,
    dump,
)
from .errors import ToolError
from .project_selection import select_project

PUBLICATION_PATH = "/yk/autotest/mcp/publication/create"


async def projects(ctx: Any, draft: dict) -> None:
    """检查草稿中涉及的全部应用。

    :param ctx: 当前平台上下文
    :param draft: 草稿快照
    :return: 无
    """
    selected = {draft["project_id"]}
    selected.update(s["project_id"] for s in draft["scripts"] if s.get("project_id"))
    selected.update(s["project_id"] for _, s, _ in step_entries(draft["scripts"]) if s.get("project_id"))
    await asyncio.gather(*(ctx.check_project(project_id) for project_id in selected))


async def get_draft(ctx: Any, draft_id: str, revision: int | None = None) -> dict:
    """读取用户可见的当前或历史草稿。

    :param ctx: 平台上下文
    :param draft_id: 草稿标识
    :param revision: 目标修订
    :return: 完整草稿
    :raises ToolError: 草稿或指定修订不可用
    """
    item = await ctx.store.get("draft", draft_id)
    if item and revision is not None and item["revision"] != revision:
        item = await ctx.store.get("draft_revision", f"{draft_id}:{revision}")
    if not item:
        raise ToolError("NOT_FOUND", "未找到脚本草稿或指定修订")
    await projects(ctx, item)
    reports = {
        (o["source"]["report_code"], o["source"]["detail_id"])
        for o in item.get("observations", [])
        if o["source"]["kind"] == "report_detail"
    }
    assets = {
        o["source"]["asset_case_id"] for o in item.get("observations", []) if o["source"].get("asset_case_id")
    }
    await asyncio.gather(*(ctx.api("GET", "/yk/autotest/case/get", params={"case_id": key}) for key in assets))
    for report_code, detail_id in reports:
        report, detail = await asyncio.gather(
            ctx.api("GET", "/yk/autotest/report/get", params={"report_code": report_code}),
            ctx.api("GET", "/yk/autotest/detail/get", params={"detail_id": detail_id}),
        )
        if report.get("report_code") != report_code or detail.get("report_code") != report_code:
            raise ToolError("NOT_FOUND", "未找到草稿观察对应的报告")
    return item


def upload_history(draft: dict) -> list[dict]:
    """从导入来源读取平台核验的上传身份。

    :param draft: 脚本草稿
    :return: 来源导入编号与上传人快照
    """
    return [
        {"import_id": source["import_id"], "uploader": source["uploader"]}
        for source in draft.get("import_sources", {}).values() if source.get("uploader")
    ]


def preview(draft: dict) -> dict:
    """返回不包含正文和原始响应的草稿摘要。

    :param draft: 草稿数据
    :return: 可供确认的预览
    """
    scripts = []
    for script in draft["scripts"]:
        steps = [
            {
                "step_key": s["step_key"],
                "name": s["name"],
                "kind": s["kind"],
                "skipped": s.get("skipped", False),
                "scope": list(scope),
                "asset_case_id": s.get("asset_case_id"),
                "env_ref": s.get("env_ref"),
                "project_id": s.get("project_id") or script.get("project_id") or draft["project_id"],
                "assertions": len(s.get("assertions", [])) + len(s.get("jmeter", {}).get("assert_validators", [])),
                "extracts": len(s["tcp"].get("extract_variables", []) if s.get("tcp") else s.get("extracts", []))
                            + len(s.get("jmeter", {}).get("regex", [])) + len(s.get("jmeter", {}).get("json_rows", [])),
                "assertion_rules": s.get("assertions", []) + s.get("jmeter", {}).get("assert_validators", []),
                "extract_rules": [
                    {"scope": "SOME", **rule}
                    for rule in (s["tcp"].get("extract_variables", []) if s.get("tcp") else s.get("extracts", []))
                ] + s.get("jmeter", {}).get("regex", []) + s.get("jmeter", {}).get("json_rows", []),
                "request_target": {
                    k: v for k, v in s["tcp"].items() if k.startswith("tcp_") or k == "request_args_type"
                } if s.get("tcp") else {
                    k: v for k, v in (s.get("request") or {}).items() if k in ("method", "url", "body_kind")
                },
            }
            for _, s, scope in step_entries([script])
        ]
        scripts.append(
            {
                "script_key": script["script_key"],
                "name": script["name"],
                "case_attr": script.get("case_attr"),
                "project_id": script.get("project_id") or draft["project_id"],
                "steps": steps,
                "generated_values": script.get("generated_values", []),
            }
        )
    info = {
        k: draft.get(k)
        for k in (
            "draft_id",
            "revision",
            "mode",
            "state",
            "questions",
            "environment_matches",
            "publication_defaults",
            "issues",
            "bindings",
            "proposals",
            "changes",
            "review_id",
        )
    }
    info["uploads"] = upload_history(draft)
    if "jmeter_environments" in draft:
        info["jmeter_environments"] = draft["jmeter_environments"]
    info["auto_save"] = draft.get("auto_save", False)
    if draft.get("publication"):
        info.update({k: draft["publication"][k] for k in ("publication_id", "cases", "chain_id") if k in draft["publication"]})
    if "operator" in draft:
        info["operator"] = draft["operator"]
    obs = [{k: v for k, v in o.items() if k != "source"} for o in draft.get("observations", [])]
    return redact({**info, "scripts": scripts, "scenarios": draft.get("scenarios", []), "observations": obs})


def refresh(draft: dict) -> None:
    """为当前快照重建校验、建议及审阅票据。

    :param draft: 即将写入的快照
    :return: 无
    """
    if draft.get("auto_save"):
        for script in draft["scripts"]:
            if not script.get("case_attr"):
                script["case_attr"] = "正案例"
    draft["publication_defaults"] = publication_defaults(draft)
    environment_issues = draft.get("environment_issues", [])
    awaiting = {key for problem in environment_issues for key in problem["affected_keys"]}
    issues = [
        problem for problem in evaluate(draft)
        if problem["code"] not in {"REQUEST_INCOMPLETE", "ASSET_REQUIRED", "DATABASE_REQUIRED"} or problem["affected_keys"][0] not in awaiting
    ] + environment_issues + draft.get("import_issues", [])
    for scene, baseline in draft.get("baselines", {}).items():
        if baseline["status"] == "passed":
            continue
        problem = (
            issue("BASELINE_FAILED", "基准场景验证失败", scene)
            if baseline["status"] == "failed"
            else issue("BASELINE_UNVERIFIED", "基准场景有未验证的检查", scene)
        )
        if baseline["status"] == "incomplete":
            problem.update(severity="warning", requires_ack=True)
        issues.append(problem)
    draft["proposals"] = proposal_candidates(draft)
    selected = {
        digest(b["to"])
        for b in draft["bindings"]
        if b.get("decision", "selected") in {"selected", "keep_literal"}
    }
    pending = {}
    for proposal in draft["proposals"]:
        target = proposal["targets"][0]
        ident = digest(target)
        if proposal["state"] == "keep_literal":
            selected.add(ident)
        pending.setdefault(ident, []).append(proposal)
    for ident, items in pending.items():
        if ident in selected:
            continue
        target = items[0]["targets"][0]
        if items[0].get("producer_step_key") is None and not any(
            h["to"] == target for h in draft.get("input_hints", [])
        ):
            continue
        message = (
            "请选择要使用的上游字段，或确认保留请求原值"
            if len(items) > 1
            else "请确认参数来源、补充样例或选择保留原值"
        )
        problem = issue(
            "AMBIGUOUS_BINDING" if len(items) > 1 else "BINDING_SOURCE_REQUIRED",
            message,
            target["step_key"],
            target["path"],
        )
        problem["choices"] = [p["proposal_id"] for p in items]
        issues.append(problem)
    draft["issues"] = issues
    draft["questions"] = [
        {
            "question_id": i["issue_id"],
            "kind": i["code"],
            "prompt": i["message"],
            "choices": i.get("choices", []),
            "allow_text": i.get("allow_text", False),
            **{k: i[k] for k in ("project_id", "origin", "protocol", "env_name", "can_create") if k in i},
            "affected_keys": i.get("affected_keys", []),
        }
        for i in issues
        if i.get("severity") == "blocking"
    ]
    draft["state"] = "needs_input" if draft["questions"] else "ready_for_review"
    draft["review_id"] = secrets.token_urlsafe(24) if draft["state"] == "ready_for_review" else None


def baseline_results(result: dict) -> dict:
    """按场景保留影响发布的基准检查。

    :param result: 单次离线结果
    :return: 各场景状态和可复现检查摘要
    """
    grouped = {}
    for check in result["checks"]:
        grouped.setdefault(check["scene_key"], []).append(check)
    return {
        scene: {
            "status": "failed"
            if any(c["status"] == "failed" for c in checks)
            else "incomplete"
            if any(c["status"] == "unverified" for c in checks)
            else "passed",
            "digest": digest(checks),
        }
        for scene, checks in grouped.items()
    }


def initial_baselines(draft: dict) -> None:
    """为草稿的固定样例和依赖建立初始基准。

    :param draft: 新草稿或修订
    :return: 无
    """
    data = Verify(draft_id=draft["draft_id"], revision=draft["revision"])
    draft["baselines"] = baseline_results(verify_samples(draft, data))


async def create(
    ctx: Any,
    data: NewDraft,
    *,
    draft_id: str | None = None,
    import_issues: list[dict] | None = None,
    source_record: dict | None = None,
) -> dict:
    """建立并持久化脚本草稿。

    :param ctx: 当前用户上下文
    :param data: 建稿意图
    :param draft_id: 导入幂等标识
    :param import_issues: 导入器诊断
    :param source_record: 同源补件定位信息
    :return: 新草稿预览
    """
    key = draft_id or secrets.token_urlsafe(24)
    draft = {
        "draft_id": key,
        "revision": 1,
        "schema_version": 1,
        "auto_save": not data.draft_only,
        "project_id": data.project_id,
        "env_name": data.env_name,
        **data.attribution(),
        "mode": data.mode,
        "scripts": [dump(s) for s in data.scripts],
        "bindings": [dump(b) for b in data.bindings],
        "inputs": [dump(i) for i in data.inputs],
        "samples": [dump(s) for s in data.samples],
        "scenarios": [dump(s) for s in data.scenarios],
        "observations": [],
        "input_hints": [dump(h) for h in data.input_hints],
        "import_issues": import_issues or [],
        "import_sources": {source_record["source_digest"]: source_record} if source_record else {},
        "decisions": {},
        "changes": ["新增脚本草稿"],
    }
    await projects(ctx, draft)
    await resolve_environments(ctx, draft)
    await add_observations(ctx, draft, [dump(o) for o in data.observations])
    apply_rules(draft, data.field_rules)
    initial_baselines(draft)
    refresh(draft)
    if not await ctx.store.cas("draft", key, 0, draft):
        return preview(await get_draft(ctx, key))
    return preview(draft)


async def create_import_draft(
    ctx: Any,
    *,
    project_id: int,
    scripts: list[dict],
    issues: list[dict],
    import_id: str,
    mode: str | None = None,
    bindings: list[dict] | None = None,
    source_record: dict | None = None,
) -> dict:
    """把静态转换结果写入可修订的独立草稿。

    :param ctx: 当前用户上下文
    :param project_id: 项目
    :param scripts: 转换的脚本
    :param issues: 导入诊断
    :param import_id: 导入任务
    :param mode: 组织方式
    :param bindings: 已识别的传值关系
    :param source_record: 同源补件定位信息
    :return: 导入草稿预览
    """
    incoming = NewDraft.model_validate(
        {
            "request_id": import_id,
            "draft_only": True,
            "project_id": project_id,
            "mode": mode or ("single" if len(scripts) == 1 else "collection"),
            "scripts": scripts,
            "bindings": bindings or [],
        },
        context={"jmeter_import": bool(source_record and source_record.get("format") == "jmeter")},
    )
    diagnostics = [
        {
            "issue_id": "im_" + digest([import_id, n, raw])[:20],
            "requires_ack": raw.get("severity") == "warning",
            **raw,
        }
        for n, raw in enumerate(issues)
    ]
    return await create(
        ctx,
        incoming,
        draft_id="d_" + digest(import_id)[:32],
        import_issues=diagnostics,
        source_record=source_record,
    )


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


async def acquire(ctx: Any, draft: dict, operation: str) -> tuple[str, int]:
    """取得当前修订的互斥写入权。

    :param ctx: 当前用户上下文
    :param draft: 修订快照
    :param operation: 请求标识
    :return: 锁键与序号
    :raises ToolError: 另一个写操作已领取该修订
    """
    key = f"{draft['draft_id']}:{draft['revision']}"
    record = await ctx.store.get("draft_gate", key)
    serial = record["revision"] if record else 0
    if record and record["operation"] and record.get("lease_until", 0) > time.time():
        raise ToolError("REQUEST_IN_PROGRESS", "草稿正在处理另一项写入", {"revision": draft["revision"]})
    if not await ctx.store.cas(
        "draft_gate",
        key,
        serial,
        {"revision": serial + 1, "operation": operation, "lease_until": time.time() + 300},
    ):
        raise ToolError("REVISION_CONFLICT", "草稿正在处理另一项写入", {"revision": draft["revision"]})
    return key, serial + 1


async def release(ctx: Any, gate: tuple[str, int]) -> None:
    """在操作完成后释放写入权。

    :param ctx: 当前用户上下文
    :param gate: 写入凭据
    :return: 无
    """
    key, serial = gate
    await ctx.store.cas("draft_gate", key, serial, {"revision": serial + 1, "operation": None})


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
                from .jmeter_environment import revise_environments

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


async def handle(tool: str, args: dict, ctx: Any) -> dict:
    """执行当前用户的草稿工具。

    :param tool: 工具名称
    :param args: 工具参数
    :param ctx: 当前平台授权上下文
    :return: 脱敏的工具结果
    :raises ToolError: 校验、权限、并发或状态不符合操作要求
    """
    try:
        if tool == "prepare_script":
            if args.get("action") == "copy_case":
                from .catalog import CopyCase
                from .draft_copy import copy_case

                copy = CopyCase.model_validate(args)
                return await copy_case(ctx, {**dump(copy), "project_id": await select_project(copy, ctx)})
            if args.get("action") == "revise":
                return await revise(ctx, RevisionInput.model_validate(args))
            new = NewDraft.model_validate(args)
            new.project_id = await select_project(new, ctx)
            return await create(ctx, new)
        if tool == "verify_script_samples":
            data = Verify.model_validate(args)
            draft = await get_draft(ctx, data.draft_id, data.revision)
            result = redact(verify_samples(draft, data))
            result.update(draft_id=data.draft_id, revision=data.revision, sample_digest=digest(dump(data)))
            result["verification_id"] = "v_" + digest(result)[:24]
            await ctx.store.put("draft_verification", result["verification_id"], result)
            if data.purpose == "baseline" and not draft.get("publication"):
                gate = await acquire(ctx, draft, "verify:" + result["verification_id"])
                try:
                    current = await ctx.store.get("draft", data.draft_id)
                    if current["revision"] == draft["revision"] and not current.get("publication"):
                        baseline = {**current.get("baselines", {}), **baseline_results(result)}
                        if current.get("baselines") != baseline:
                            current["baselines"] = baseline
                            refresh(current)
                            if not await ctx.store.cas("draft", data.draft_id, current["revision"], current):
                                raise ToolError("REVISION_CONFLICT", "草稿已被其他请求修改")
                        result["preview"] = preview(current)
                finally:
                    await release(ctx, gate)
            return result
        if tool == "save_script":
            return await ctx.api("POST", PUBLICATION_PATH, json=dump(Save.model_validate(args)))
    except ValidationError as exc:
        errors = [{"path": list(e["loc"]), "reason": e["type"]} for e in exc.errors(include_input=False)]
        raise ToolError("INVALID_ARGUMENT", "脚本编排参数无效", errors) from exc
    except ValueError as exc:
        raise ToolError("INVALID_ARGUMENT", "字段路径或业务输入无效") from exc
    raise ToolError("INVALID_ARGUMENT", "未识别的草稿工具")
