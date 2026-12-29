"""管理草稿初始状态、修订快照、预览和写入锁。"""

import asyncio
import secrets
import time
from typing import Any

from applications.mcp.errors import ToolError
from applications.mcp.schemas.draft_schema import NewDraft, Verify, dump
from .validation import evaluate
from .defaults import publication_defaults
from .environment import resolve_environments
from .flow import add_observations, apply_rules, proposal_candidates
from .verification import verify_samples
from .rules import digest, issue, redact, step_entries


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
                **({"python_expression": s["python_expression"]} if s.get("python_expression") else {}),
                **({"database": s["database"]} if s.get("database") else {}),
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
        if baseline["status"] == "failed":
            problem = issue(
                "BASELINE_FAILED", "验证失败, 请核对关联步骤的样例、提取规则和断言",
                scene, *baseline.get("failed_steps", []),
            )
        elif baseline.get("unresolved_steps"):
            problem = issue(
                "BASELINE_UNVERIFIED", "基准场景无法确定样例执行路径，请补充上游提取样例或分支条件输入",
                scene, *baseline["unresolved_steps"],
            )
        else:
            problem = issue("BASELINE_UNVERIFIED", "基准场景有未验证的检查", scene)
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
            "failed_steps": list(dict.fromkeys(c["step_key"] for c in checks if c["status"] == "failed")),
            "unresolved_steps": list(dict.fromkeys(c["step_key"] for c in checks if c["kind"] == "control_path")),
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
