"""编排可恢复的脚本草稿、离线验证和确认发布。"""

from typing import Any

from pydantic import ValidationError

from applications.mcp.errors import ToolError, validation_failure
from applications.mcp.route_policy import PUBLICATION_PATH
from applications.mcp.schemas.draft_schema import NewDraft, RevisionInput, Save, Verify, dump
from applications.mcp.schemas.tool_schema import CopyCase
from applications.mcp.services.project_selection import select_project
from .verification import verify_samples
from .revision import revise
from .rules import digest, redact
from .state import acquire, baseline_results, create, get_draft, preview, refresh, release


async def handle(tool: str, args: dict | NewDraft | RevisionInput | CopyCase | Verify | Save, ctx: Any) -> dict:
    """执行当前用户的草稿工具。

    :param tool: 工具名称
    :param args: 已校验的网关模型或独立入口提交的字典
    :param ctx: 当前平台授权上下文
    :return: 脱敏的工具结果
    :raises ToolError: 校验、权限、并发或状态不符合操作要求
    """
    try:
        if isinstance(args, dict):
            # 独立调用保留入参校验，网关已经按动作校验并解析应用。
            if tool == "prepare_script":
                action = args.get("action")
                model = CopyCase if action == "copy_case" else RevisionInput if action == "revise" else NewDraft
                args = model.model_validate(args)
                if isinstance(args, (CopyCase, NewDraft)):
                    args.project_id = await select_project(args, ctx)
            elif tool == "verify_script_samples":
                args = Verify.model_validate(args)
            elif tool == "save_script":
                args = Save.model_validate(args)
        if tool == "prepare_script":
            if isinstance(args, CopyCase):
                from .copy import copy_case

                return await copy_case(ctx, dump(args))
            if isinstance(args, RevisionInput):
                return await revise(ctx, args)
            return await create(ctx, args)
        if tool == "verify_script_samples":
            data = args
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
            return await ctx.api("POST", PUBLICATION_PATH, json=dump(args))
    except ValidationError as exc:
        raise validation_failure(exc) from exc
    except ValueError as exc:
        raise ToolError("INVALID_ARGUMENT", "字段路径或业务输入无效") from exc
    raise ToolError("INVALID_ARGUMENT", "未识别的草稿工具")
