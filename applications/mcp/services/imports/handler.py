"""编排上传会话、导入任务与结果查询。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import PurePath
from typing import Any

from pydantic import ValidationError

from applications.mcp.errors import ToolError
from applications.mcp.schemas.import_schema import GetImport, GetUpload, Open, Start, Upload
from applications.mcp.services.drafts.rules import step_entries
from applications.mcp.services.drafts.state import get_draft
from applications.mcp.services.project_selection import select_project
from .conversion import complete_source
from .jobs import ASYNC_BYTES, enqueue, resume
from .uploads import IMPORT_PERMISSION, SCRIPT_FORMATS, owned_record, receive_upload, upload_summary


async def _assistance(ctx: Any, req: Start, fmt: str) -> dict:
    """核验复审候选与当前文件及用户私有预览一致。

    :param ctx: 账号私有上下文
    :param req: 导入参数
    :param fmt: 已识别的格式
    :return: 组件编号对应的候选和审核状态
    :raises ToolError: 候选重复、来源不符或未经过预览
    """
    proposals = {c.node_ref: c.expression for c in req.candidates}
    if fmt != "jmeter" or not proposals or len(proposals) != len(req.candidates):
        raise ToolError("INVALID_ARGUMENT", "导入失败, 仅JMX支持非空且不重复的候选")
    if req.approved_import_id:
        previous = await owned_record(ctx, "import", req.approved_import_id)
        review = previous.get("candidate_review")
        if review != req.candidate_review(proposals):
            raise ToolError("INVALID_ARGUMENT", "导入失败, 候选或来源已改变，请重新预览")
    return {ref: {"expression": expr, "approved": bool(req.approved_import_id)} for ref, expr in proposals.items()}


async def _start(ctx: Any, req: Start) -> dict:
    """检查清单并幂等生成一个持久草稿。

    :param ctx: 账号上下文
    :param req: 导入请求
    :return: 转换任务回执
    :raises ToolError: 资源归属或清单不符合约定
    """
    await ctx.check_project(req.project_id)
    key = hashlib.sha256(req.request_id.encode()).hexdigest()
    # 关闭的可选转换规则不参与指纹计算，保留旧请求的重试语义。
    excluded = set() if req.enabled_only else {"enabled_only"}
    if not req.csv_special_values:
        excluded.add("csv_special_values")
    if not req.candidates:
        excluded.add("candidates")
    if not req.approved_import_id:
        excluded.add("approved_import_id")
    if req.env_name is None:
        excluded.add("env_name")
    fingerprint = hashlib.sha256(req.model_dump_json(exclude=excluded).encode()).hexdigest()
    existing = await ctx.store.get("import", key)
    if existing:
        if existing["fingerprint"] != fingerprint:
            raise ToolError("REQUEST_KEY_REUSED", "导入失败, 同一请求键对应其他文件清单")
        return await resume(ctx, key, existing)
    session_key, _, file_digest = req.file_id.partition(".")
    if not re.fullmatch(r"[0-9a-f]{64}", file_digest):
        raise ToolError("NOT_FOUND", "导入失败, 文件句柄无效或已过期")
    session = await ctx.store.get("upload", session_key)
    if not session or session["project_id"] != req.project_id:
        raise ToolError("NOT_FOUND", "导入失败, 所选主文件不可见")
    manifest = {f["file_id"]: f for f in session["files"]}
    item = manifest.get(req.file_id)
    if not item or item["role"] != "main":
        raise ToolError("NOT_FOUND", "导入失败, 主文件上传未完成")
    main = {**item, "project_id": req.project_id}
    fmt = SCRIPT_FORMATS[PurePath(main["name"]).suffix.lower()]
    if req.csv_special_values:
        if fmt != "jmeter":
            raise ToolError("INVALID_ARGUMENT", "导入失败, 仅JMX的CSV数据集支持平台特殊值")
        main["csv_special_values"] = True
    if req.candidates or req.approved_import_id:
        main["assistance"] = await _assistance(ctx, req, fmt)
    if req.env_name and fmt != "jmeter":
        raise ToolError("INVALID_ARGUMENT", "导入失败, 仅JMX文件支持指定执行环境")
    if req.enabled_only:
        if fmt != "jmeter" or req.target:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 仅支持新建JMX草稿时选择启用组")
        main["enabled_only"] = True
    if req.format not in {fmt, "auto"}:
        raise ToolError("INVALID_ARGUMENT", "导入失败, 所选格式与主文件不符")
    attachments = {}
    for dep in req.dependencies:
        item = manifest.get(dep.file_id)
        if not item or item["name"] != dep.name or item["role"] != "dependency" or dep.name in attachments:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 依赖清单重复或不属于当前会话")
        attachments[dep.name] = {"file_id": dep.file_id, "content_base64": item["content_base64"]}
    source = {"main": main, "attachments": attachments, "format": fmt, "request": req.model_dump(mode="json")}
    total_bytes = main["bytes"] + sum(manifest[d.file_id]["bytes"] for d in req.dependencies)
    if total_bytes > ASYNC_BYTES:
        return await enqueue(ctx, key, fingerprint, source)
    record = await complete_source(ctx, key, fingerprint, source)
    await ctx.store.cas("import", key, 0, record)
    return (await ctx.store.get("import", key))["result"]


def _review_action(draft: dict) -> str:
    """根据当前草稿给出验证及保存建议。

    :param draft: 已通过权限检查的导入草稿
    :return: 客户端下一步操作
    """
    if draft["state"] == "published":
        return "脚本已保存，请展示cases中的正式ID，勿重复保存"
    if draft["state"] == "needs_input":
        return "请先处理review_issues中的阻塞项，仅在有实际修改或环境回复时调用prepare_script的revise"
    if any(group["action"] == "create" for group in draft.get("jmeter_environments", [])):
        return "请先展示jmeter_environments中的待建配置并确认，保存时再调用save_script"
    if any(issue["code"] == "BASELINE_UNVERIFIED" for issue in draft["issues"]):
        return ("有响应样例时用review_steps中的step_key调用verify_script_samples进行baseline验证，"
                "验证后使用最新preview保存。没有样例时须先确认未验证警告，不要编造样例")
    if any(issue["requires_ack"] for issue in draft["issues"]):
        return "请展示review_issues中的警告，用户确认后将对应issue_id传入save_script的acknowledged_issue_ids"
    return "用户要求保存时直接调用save_script，使用draft_id、revision作为expected_revision、review_id和decision=confirm"


def _conversion_status(result: dict) -> dict:
    """保留转换问题并为未完成的任务指出下一步。

    :param result: 原始导入记录
    :return: 含转换状态和诊断的回执
    """
    if result["status"] in ("queued", "parsing"):
        return {**result, "next_action": "请用import_id调用get_script_import查询进度，勿重复导入"}
    if result["status"] not in ("partial", "failed"):
        return result
    issues = result.get("issues") or []
    issue = next((i for i in issues if i.get("severity") == "blocking"), issues[0] if issues else {})
    partial = result["status"] == "partial"
    return {
        **result,
        "reason": issue.get("code", "IMPORT_PARTIAL" if partial else "IMPORT_FAILED"),
        "message": issue.get("message", "导入存在待确认项" if partial else "暂时无法导入脚本，请稍后重试"),
        "next_action": "请核对issues和待补信息后继续草稿" if partial else "请核对issues中的原因和来源位置后重新导入",
    }


async def import_outcome(ctx: Any, result: dict) -> dict:
    """为同步和异步导入回执补充当前草稿的审阅信息。

    :param ctx: 当前账号上下文
    :param result: 导入任务的当前结果
    :return: 保留原始转换结果并附带同一修订的审阅标识和发布提示
    :raises ToolError: 草稿不存在或无权访问
    """
    outcome = _conversion_status(result)
    if "draft_id" not in result:
        return outcome
    # 离线验证不增加修订号但会更换审阅标识，重试和异步轮询都必须读取当前草稿。
    draft = await get_draft(ctx, result["draft_id"])
    if draft["revision"] != result["revision"]:
        return {**outcome, "next_action": "草稿已修订，请用get_script_context查询kind=draft的最新preview"}
    outcome = {**outcome, "state": draft["state"], "review_issues": draft["issues"]}
    if draft["state"] == "published":
        return {**outcome, "cases": draft["publication"]["cases"], "next_action": _review_action(draft)}
    if draft["state"] == "ready_for_review":
        outcome["review_id"] = draft["review_id"]
    if result["status"] == "converted":
        outcome["next_action"] = _review_action(draft)
        outcome["review_steps"] = [
            {"step_key": step["step_key"], "name": step["name"]}
            for _, step, _ in step_entries(draft["scripts"]) if step["kind"] in ("http", "tcp")
        ]
    return outcome


async def handle(tool: str, args: dict | Open | GetUpload | Upload | Start | GetImport, ctx: Any) -> dict:
    """执行上传交接、开始导入或分页查询。

    :param tool: MCP工具名
    :param args: 请求参数
    :param ctx: 当前用户的平台上下文
    :return: 工具业务结果
    :raises ToolError: 请求无效或当前用户无权操作
    """
    await ctx.require_route("POST", IMPORT_PERMISSION)
    try:
        if tool == "prepare_script_upload":
            if isinstance(args, dict):
                action = args.get("action")
                model = Open if action == "open" else GetUpload if action == "get" else Upload
                args = model.model_validate(args)
                if isinstance(args, Open):
                    args.project_id = await select_project(args, ctx)
            if isinstance(args, Open):
                req = args
                await ctx.check_project(req.project_id)
                expires = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
                session = {
                    "project_id": req.project_id,
                    "format": req.format,
                    **req.attribution(),
                    "revision": 1,
                    "expires_at": expires,
                    "files": [],
                }
                key = await ctx.store.create("upload", session)
                return upload_summary(session, key, ctx)
            if isinstance(args, GetUpload):
                get = args
                session = await owned_record(ctx, "upload", get.upload_session_id)
                return upload_summary(session, get.upload_session_id, ctx)
            upload = args
            try:
                files = [
                    (item.name, base64.b64decode(item.content_base64, validate=True)) for item in upload.files
                ]
            except (ValueError, binascii.Error):
                raise ToolError("INVALID_ARGUMENT", "上传失败, 附件编码无效") from None
            return await receive_upload(ctx, upload.upload_session_id, files)
        if tool == "start_script_import":
            request = args if isinstance(args, Start) else Start.model_validate(args)
            return await import_outcome(ctx, await _start(ctx, request))
        if tool == "get_script_import":
            query = args if isinstance(args, GetImport) else GetImport.model_validate(args)
            row = await owned_record(ctx, "import", query.import_id)
            items = [item for item in row["items"] if not query.category or item["category"] == query.category]
            start = int(query.cursor)
            end = start + query.limit
            page = items[start:end]
            # 后台导入可能有数百条来源记录，首次查询即展示环境选择，不依赖清单翻页。
            questions = page
            if query.category is None:
                selections = [item for item in items if item.get("question")] if start == 0 else []
                questions = selections + [item for item in page if not item.get("question")]
            return {
                **await import_outcome(ctx, row["result"]),
                "items": page,
                "next_cursor": str(end) if end < len(items) else None,
                "questions": [
                    {
                        "question_id": item["item_id"],
                        "code": item["code"],
                        "prompt": item["description"],
                        "affected_keys": item["affected_keys"],
                        "source_ref": item["source_ref"],
                        **item.get("question", {}),
                    }
                    for item in questions
                    if item["category"] in {"config_needed", "unsupported"}
                ],
            }
    except ValidationError as exc:
        raise ToolError(
            "INVALID_ARGUMENT",
            "请求失败, 导入参数无效",
            {"fields": [e["loc"] for e in exc.errors(include_input=False)]},
        ) from None
    raise ToolError("INVALID_ARGUMENT", "查询失败, 未知的导入工具")
