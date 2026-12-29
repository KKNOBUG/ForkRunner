"""按用户和请求键登记写操作，重验权限并恢复已有结果。"""

import hashlib
import logging
import time
from collections.abc import Awaitable, Callable

from tortoise.exceptions import BaseORMException

from applications.mcp.errors import ToolError
from applications.mcp.services.drafts.rules import digest, redact
from applications.mcp.services.platform_context import PlatformContext, recheck_access


Invoke = Callable[[], Awaitable[dict]]
# 这些操作在权限检查前不写入目标，正式保存另有草稿修订和事务回执保护。
PERMISSION_RETRY_TOOLS = {"prepare_script_upload", "prepare_script", "save_script"}


async def _recover_submission(name: str, args: dict, ctx: PlatformContext) -> dict | None:
    """按计划恢复已领取的执行或任务回执。

    :param name: 提交工具名
    :param args: 规范化参数
    :param ctx: 当前用户上下文
    :return: 已受理的回执或未找到时的空值
    :raises ToolError: 提交仍在处理或权限失效

    单次调用，仅用于主干解耦，无复用意图
    """
    plan = await ctx.store.get("plan", args["plan_id"])
    if plan and plan.get("run_id"):
        await ctx.check_project(plan["project_id"])
        await recheck_access(ctx, plan)
        if plan.get("result"):
            return redact(plan["result"])
        if name == "create_execution_task":
            from applications.mcp.services.operations.handler import task_receipt

            return redact(await task_receipt(ctx, args["plan_id"], plan))
        raise ToolError(
            "REQUEST_IN_PROGRESS", "操作已受理，请查询已登记的运行回执", {"run_id": plan["run_id"]}
        )
    return None


async def _replay(
    name: str, args: dict, ctx: PlatformContext, invoke: Invoke, record_key: str, record: dict,
) -> dict | None:
    """重放历史回执或在确认可重试后重新领取请求。

    :param name: 公开工具名
    :param args: 规范化参数
    :param ctx: 当前用户上下文
    :param invoke: 已绑定参数的工具调用
    :param record_key: 账号内请求记录键
    :param record: 重新领取时写入新版本的待处理记录
    :return: 脱敏回执或本次已重新领取时的空值
    :raises ToolError: 重复请求不允许重发

    单次调用，仅用于主干解耦，无复用意图
    """
    key = args["request_id"]
    receipt = await ctx.store.get("request", record_key)
    if receipt["signature"] != record["signature"]:
        raise ToolError("REQUEST_KEY_REUSED", "调用失败, 相同请求键的参数发生变化")
    await recheck_access(ctx, receipt)
    if name == "start_script_import":
        # 导入任务有独立的持久回执，可在代理中断后按同一导入键继续投递。
        return redact(await invoke())
    if receipt["state"] == "done":
        if name == "prepare_script_upload":
            from applications.mcp.services.imports.uploads import owned_record, upload_summary

            session_id = receipt["result"]["upload_session_id"]
            session = await owned_record(ctx, "upload", session_id)
            return redact(upload_summary(session, session_id, ctx))
        return receipt["result"]
    uncertain = receipt.get("error", {}).get("code") in {"RESULT_UNKNOWN", "DEPENDENCY_UNAVAILABLE"}
    abandoned = receipt["state"] == "pending" and time.time() - receipt.get("began", 0) > 300
    if name == "save_script" and (uncertain or abandoned):
        # 发布按草稿修订查原生事务回执，能恢复业务落库后丢失的状态索引。
        return redact(await invoke())
    if (
        (receipt["state"] == "pending" or uncertain)
        and name in {"run_script", "create_execution_task"}
        and args.get("action") == "submit"
    ):
        recovered = await _recover_submission(name, args, ctx)
        if recovered is not None:
            return recovered
    if receipt["state"] == "failed":
        if receipt["error"]["code"] != "FORBIDDEN" or name not in PERMISSION_RETRY_TOOLS:
            raise ToolError(**receipt["error"])
        # 仅一个并发请求可以重领拒绝回执，递增版本防止旧请求覆盖后续结果。
        record["revision"] = receipt["revision"] + 1
        if not await ctx.store.cas("request", record_key, receipt["revision"], record):
            raise ToolError("REQUEST_IN_PROGRESS", "正在重新校验权限，请用原请求键查询回执", {"request_id": key})
    elif time.time() - receipt.get("began", 0) > 300:
        raise ToolError("RESULT_UNKNOWN", "上次操作尚无完成回执，请先查询目标记录", {"request_id": key})
    else:
        raise ToolError("REQUEST_IN_PROGRESS", "操作已受理，请用原请求键查询回执", {"request_id": key})
    return None


async def with_receipt(name: str, args: dict, ctx: PlatformContext, invoke: Invoke) -> dict:
    """在业务调用前后登记幂等记录并恢复重试结果。

    :param name: 工具名
    :param args: 规范化的协议参数
    :param ctx: 当前用户上下文
    :param invoke: 已绑定参数的工具调用
    :return: 脱敏后的工具结果
    :raises ToolError: 参数冲突、业务拒绝或结果未知

    单次调用，仅用于主干解耦，无复用意图
    """
    key = args.get("request_id")
    if not key:
        return redact(await invoke())
    signature = digest(args)
    record_key = hashlib.sha256((name + "/" + key).encode()).hexdigest()
    record = {"revision": 1, "signature": signature, "state": "pending", "began": time.time()}
    if not await ctx.store.cas("request", record_key, 0, record):
        result = await _replay(name, args, ctx, invoke, record_key, record)
        if result is not None:
            return result
    try:
        result = redact(await invoke())
    except (ToolError, OSError, BaseORMException, ValueError, RuntimeError, KeyError, TypeError) as exc:
        if not isinstance(exc, ToolError):
            logging.getLogger(__name__).error("MCP写操作结果待核对 tool=%s type=%s", name, type(exc).__name__)
        if not isinstance(exc, ToolError) or exc.code == "DEPENDENCY_UNAVAILABLE":
            # 平台连接可能在服务端提交之后中断，不能在原键上重发副作用。
            failure = ToolError(
                "RESULT_UNKNOWN", "操作结果暂时无法确认，请先查询目标记录或执行回执，勿更换请求键重复提交",
                {"request_id": key, **({"plan_id": args["plan_id"]} if args.get("plan_id") else {})},
            )
        else:
            failure = exc
        await ctx.store.put(
            "request",
            record_key,
            {
                **record,
                "revision": record["revision"] + 1,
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
            "revision": record["revision"] + 1,
            "state": "done",
            "result": result,
            "project_ids": sorted(project_ids | getattr(ctx, "used_projects", set())),
            "routes": sorted(getattr(ctx, "used_routes", set())),
            "objects": getattr(ctx, "used_objects", []),
        },
    )
    return result
