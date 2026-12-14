"""校验工具协议并对写操作登记可恢复的回执。"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from pydantic import ValidationError

from .catalog import ADAPTERS, IMPORT_NAMES
from .context import PlatformContext, recheck_access
from .draft_rules import redact
from .errors import ToolError
from .project_selection import ProjectSelection, select_project


async def _invoke(name: str, args: dict, ctx: PlatformContext) -> dict:
    """将通过校验的调用交给对应业务入口。

    :param name: 工具名称
    :param args: 结构化入参
    :param ctx: 当前用户上下文
    :return: 业务结果
    """
    if name in IMPORT_NAMES:
        from .imports import handle
    elif name in {"prepare_script", "verify_script_samples", "save_script"}:
        from .drafts import handle
    else:
        from .operations import handle
    return await handle(name, args, ctx)


async def dispatch(name: str, arguments: dict[str, Any], ctx: PlatformContext) -> dict:
    """按用户和请求键执行工具并登记结果。

    :param name: 已公开的工具名
    :param arguments: 客户端参数
    :param ctx: 已鉴权的平台上下文
    :return: 脱敏业务结果
    :raises ToolError: 参数不正确或请求键冲突
    """
    try:
        parsed = ADAPTERS[name].validate_python(arguments)
    except ValidationError as exc:
        locations = [{"path": list(e["loc"]), "reason": e["type"]} for e in exc.errors(include_input=False)][
            :30
        ]
        raise ToolError("INVALID_ARGUMENT", "调用失败, 请核对参数类型及必填项", locations) from exc
    args = parsed.model_dump(mode="json", by_alias=True, exclude_unset=True)
    # 在登记回执前追问，用户补齐应用后可沿用原请求键，别名统一归一到已有ID。
    if isinstance(parsed, ProjectSelection) and (
        name != "get_script_context" or parsed.project_name or parsed.paso
    ):
        args["project_id"] = await select_project(parsed, ctx)
        args.pop("project_name", None)
        args.pop("paso", None)
    key = args.get("request_id")
    if not key:
        return redact(await _invoke(name, args, ctx))
    signature = hashlib.sha256(
        json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    record_key = hashlib.sha256((name + "/" + key).encode()).hexdigest()
    record = {"revision": 1, "signature": signature, "state": "pending", "began": time.time()}
    if not await ctx.store.cas("request", record_key, 0, record):
        receipt = await ctx.store.get("request", record_key)
        if receipt["signature"] != signature:
            raise ToolError("REQUEST_KEY_REUSED", "调用失败, 相同请求键的参数发生变化")
        await recheck_access(ctx, receipt)
        if name == "start_script_import":
            # 导入任务有独立的持久回执，可在代理中断后按同一导入键继续投递。
            return redact(await _invoke(name, args, ctx))
        if receipt["state"] == "done":
            return receipt["result"]
        uncertain = receipt.get("error", {}).get("code") in {"RESULT_UNKNOWN", "DEPENDENCY_UNAVAILABLE"}
        abandoned = receipt["state"] == "pending" and time.time() - receipt.get("began", 0) > 300
        if name == "save_script" and (uncertain or abandoned):
            # 发布按草稿修订查原生事务回执，能恢复业务落库后丢失的状态索引。
            return redact(await _invoke(name, args, ctx))
        if (
            (receipt["state"] == "pending" or uncertain)
            and name in {"run_script", "create_execution_task"}
            and args.get("action") == "submit"
        ):
            plan = await ctx.store.get("plan", args["plan_id"])
            if plan and plan.get("run_id"):
                await ctx.check_project(plan["project_id"])
                await recheck_access(ctx, plan)
                if plan.get("result"):
                    return redact(plan["result"])
                if name == "create_execution_task":
                    from .operations import task_receipt

                    return redact(await task_receipt(ctx, args["plan_id"], plan))
                raise ToolError(
                    "REQUEST_IN_PROGRESS", "操作已受理，请查询已登记的运行回执", {"run_id": plan["run_id"]}
                )
        if receipt["state"] == "failed":
            raise ToolError(**receipt["error"])
        if time.time() - receipt.get("began", 0) > 300:
            raise ToolError("RESULT_UNKNOWN", "上次操作尚无完成回执，请先查询目标记录", {"request_id": key})
        raise ToolError("REQUEST_IN_PROGRESS", "操作已受理，请用原请求键查询回执", {"request_id": key})
    try:
        result = redact(await _invoke(name, args, ctx))
    except ToolError as exc:
        failure = exc
        if exc.code == "DEPENDENCY_UNAVAILABLE":
            # 平台连接可能在服务端提交之后中断，不能在原键上重发副作用。
            failure = ToolError(
                "RESULT_UNKNOWN", "平台连接中断，请先查询目标记录或执行回执", {"request_id": key}
            )
        await ctx.store.put(
            "request",
            record_key,
            {
                **record,
                "revision": 2,
                "state": "failed",
                "routes": sorted(ctx.used_routes),
                "objects": ctx.used_objects,
                "project_ids": sorted(ctx.used_projects),
                "error": {"code": failure.code, "message": failure.message, "details": redact(failure.details)},
            },
        )
        raise failure
    project_ids = {v for v in (args.get("project_id"), result.get("project_id")) if type(v) is int}
    await ctx.store.put(
        "request",
        record_key,
        {
            **record,
            "revision": 2,
            "state": "done",
            "result": result,
            "project_ids": sorted(project_ids | getattr(ctx, "used_projects", set())),
            "routes": sorted(getattr(ctx, "used_routes", set())),
            "objects": getattr(ctx, "used_objects", []),
        },
    )
    return result
