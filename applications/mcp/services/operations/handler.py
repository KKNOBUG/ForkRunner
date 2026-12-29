"""提交已确认的执行计划并分发脚本查询。"""

import secrets
import time
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from applications.mcp.errors import ToolError, validation_failure
from applications.mcp.services.drafts.rules import redact
from applications.mcp.route_policy import RUNTIME
from .plans import prepare_plan, run_preview, task_preview
from .resource_query import context_query


async def task_receipt(ctx: Any, plan_id: str, plan: dict, native: dict | None = None) -> dict:
    """在平台已经建好的任务上恢复创建回执，不重复提交创建。

    :param ctx: 当前平台授权
    :param plan_id: 已领取的操作计划
    :param plan: 含确认配置的计划记录
    :param native: 创建时即时获得的原生回执
    :return: 任务标识与调度状态
    """
    from applications.mcp.services.platform_context import recheck_access

    await recheck_access(ctx, plan)
    spec = plan["args"]["spec"]
    if native is None:
        native = await ctx.api(
            "POST",
            RUNTIME + "task_created",
            json={"plan_id": plan_id, "name": spec["name"], "project_id": spec["project_id"]},
        )
    if not native:
        raise ToolError("RESULT_UNKNOWN", "查询失败, 尚未找到该计划的任务创建回执", {"plan_id": plan_id})
    result = {
        "task_id": native["task_id"],
        "task_code": native["task_code"],
        "name": native["task_name"],
        "project_id": spec["project_id"],
        "enabled": False,
        "devops_publish_run": spec.get("devops_publish_run", False),
        "config_hash": native["config_hash"],
        "target": spec["target"],
        "timezone": spec.get("timezone", "Asia/Shanghai"),
        "next_fire_times": plan.get("next_fire_times", []),
    }
    if "chain_id" in spec["target"]:
        await ctx.store.put("task_link", str(native["task_id"]), {"target": spec["target"]})
    await ctx.store.put("plan", plan_id, {**plan, "revision": 3, "result": result})
    return result


async def submit(tool: str, args: dict, ctx: Any) -> dict:
    """重新验证计划并通过比较交换领取一次副作用。

    :param tool: 工具名
    :param args: 提交参数
    :param ctx: 用户上下文
    :return: 原生任务或本次执行回执
    """
    key = args["plan_id"]
    plan = await ctx.store.get("plan", key)
    if not plan or plan["tool"] != tool or (plan["revision"] == 1 and plan["expires_at"] <= time.time()):
        raise ToolError("PLAN_EXPIRED", "提交失败, 请重新预览当前配置")
    from applications.mcp.services.platform_context import recheck_access

    await recheck_access(ctx, plan)
    if plan.get("result"):
        return plan["result"]
    if plan["revision"] != 1:
        if tool == "create_execution_task":
            return await task_receipt(ctx, key, plan)
        raise ToolError("REQUEST_IN_PROGRESS", "提交已受理，请按原运行标识查询", {"run_id": plan.get("run_id")})
    original = plan["args"]
    target = original.get("target", {})
    opts = original.get("options") or {}
    if tool == "run_script":
        preview = await run_preview(ctx, target, opts)
    else:
        preview, body = await task_preview(ctx, original["spec"])
    if preview["definition_hash"] != plan["definition_hash"]:
        raise ToolError("PLAN_STALE", "提交失败, 脚本或配置已改变，请重新预览")
    run_id = secrets.token_urlsafe(24)
    claimed = {**plan, "revision": 2, "run_id": run_id, "next_fire_times": preview.get("next_fire_times", [])}
    if not await ctx.store.cas("plan", key, 1, claimed):
        raise ToolError("REQUEST_IN_PROGRESS", "提交已受理，请查询该计划的回执")
    if tool == "create_execution_task":
        try:
            data = await ctx.api("POST", RUNTIME + "task_create", json={**body, "plan_id": key})
        except ToolError as exc:
            if exc.code != "DEPENDENCY_UNAVAILABLE":
                raise
            data = None
        return await task_receipt(ctx, key, claimed, data)
    else:
        expected = max(1, len(preview.get("scene_names", []))) * len(preview.get("case_ids", []) or [None])
        result = {
            "run_id": run_id,
            "target": target,
            "project_id": preview["project_id"],
            "status": "running",
            "report_codes": [],
            "expected_reports": expected,
            "settle_by": int(time.time()) + max(600, 120 * preview.get("counts", {}).get("requests_max", 1)),
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }
        await ctx.store.put("run", run_id, result)
        try:
            if "draft_id" in target:
                from .trial import send_trial

                data = await send_trial(ctx, target, opts, preview["definition_hash"])
            else:
                payload = {**target, "definition_hash": plan["definition_hash"], "run_id": run_id}
                if "case_id" in target or "chain_id" in target:
                    payload["options"] = dict(opts)
                if "case_id" in target and "steps_execute_config" not in opts:
                    payload["options"]["steps_execute_config"] = {
                        str(e["step_id"]): {
                            "env_id": e["env_id"],
                            "config_type": "APP",
                            "config_mode": e["config_mode"],
                        }
                        for e in preview["resolved_environments"]
                    }
                path = (
                    "execute"
                    if "case_id" in target
                    else "chain_execute"
                    if "chain_id" in target
                    else "task_execute"
                )
                data = await ctx.api("POST", RUNTIME + path, json=payload)
            result.update(
                {
                    k: data[k]
                    for k in (
                        "status",
                        "batch_code",
                        "celery_id",
                        "capture_id",
                        "capture_status",
                        "nodes",
                        "blocked_nodes",
                    )
                    if k in data
                }
            )
            result["report_codes"] = [r["report_code"] for r in data.get("reports", [])]
        except ToolError as exc:
            uncertain = exc.code in {"DEPENDENCY_UNAVAILABLE", "RESULT_UNKNOWN", "REQUEST_IN_PROGRESS"}
            result.update(
                status="unknown" if uncertain else "blocked", reason=exc.code,
                message=exc.message, details=redact(exc.details),
                next_action="请用run_id查询运行回执，勿重复提交" if uncertain else "请核对原因并重新预览",
            )
        await ctx.store.put("run", run_id, result)
    await ctx.store.put("plan", key, {**claimed, "revision": 3, "result": result})
    return result


async def handle(tool: str, args: dict, ctx: Any) -> dict:
    """提供已授权的目录、执行、报告与任务动作。

    :param tool: MCP工具名称
    :param args: 通过协议验证的入参
    :param ctx: 平台当前用户上下文
    :return: 脱敏的工具结果
    """
    try:
        if tool == "get_script_context":
            return await context_query(args, ctx)
        if tool == "inspect_script_report":
            from .report import inspect_report

            return await inspect_report(args, ctx)
        if tool == "set_task_schedule":
            action, task_id = args["action"], args["task_id"]
            data = await ctx.api(
                "POST",
                RUNTIME + "task_" + action,
                json={"task_id": task_id, "expected_config_hash": args["expected_config_hash"]},
            )
            return {**data, "timezone": "Asia/Shanghai"}
        if tool in {"run_script", "create_execution_task"}:
            return await (
                prepare_plan(tool, args, ctx) if args["action"] == "preview" else submit(tool, args, ctx)
            )
    except ValidationError as exc:
        prefix = {"run_script": "options", "create_execution_task": "spec"}.get(tool)
        raise validation_failure(exc, prefix) from exc
    raise ToolError("INVALID_ARGUMENT", "操作失败, 工具名称无效")
