"""复核执行目标并按派发记录更新运行回执。"""

import asyncio
import time
from typing import Any

from applications.mcp.errors import ToolError
from .resources import BASE, pick, project_id
from .task import task_config_hash


async def chain_detail(ctx: Any, chain_id: str) -> dict:
    """核对串联方案及每个关联用例的读取权限并返回摘要。

    :param ctx: 授权上下文
    :param chain_id: 串联标识
    :return: 串联方案、用例、场景和绑定摘要
    :raises ToolError: 串联方案不存在或无权读取
    """
    chain = await ctx.store.get("chain", chain_id)
    if not chain:
        raise ToolError("NOT_FOUND", "查询失败, 串联方案不存在")
    await ctx.check_project(chain["project_id"])
    await asyncio.gather(
        *(ctx.api("GET", BASE + "case/get", params={"case_id": c["case_id"]}) for c in chain["cases"])
    )
    return {
        "kind": "chain",
        **pick(chain, ("chain_id", "project_id", "publication_id", "revision", "status")),
        "cases": [pick(c, ("case_id", "case_code", "script_key")) for c in chain["cases"]],
        "scenarios": [pick(s, ("scene_key", "name")) for s in chain.get("scenarios", [])],
        "bindings": [pick(b, ("binding_key", "from", "to", "value_type")) for b in chain["bindings"]],
    }


async def task_detail(ctx: Any, task_id: int) -> dict:
    """回读任务及当前配置摘要。

    :param ctx: 用户上下文
    :param task_id: 平台任务ID
    :return: 当前原生任务与摘要
    """
    task = await ctx.api("GET", BASE + "task/get", params={"task_id": task_id})
    await ctx.check_project(project_id(task["task_project"]))
    return {**task, "config_hash": task_config_hash(task)}


async def refresh_run(ctx: Any, run_id: str) -> dict:
    """按唯一本次派发查询原生执行记录。

    :param ctx: 用户上下文
    :param run_id: MCP运行标识
    :return: 本次运行回执
    """
    run = await ctx.store.get("run", run_id)
    if not run:
        raise ToolError("NOT_FOUND", "查询失败, 运行回执不存在")
    await ctx.check_project(run["project_id"])
    target = run["target"]
    if target.get("task_id"):
        await task_detail(ctx, target["task_id"])
    elif target.get("case_id"):
        await ctx.api("GET", BASE + "case/get", params={"case_id": target["case_id"]})
    elif target.get("chain_id"):
        await chain_detail(ctx, target["chain_id"])
    else:
        from applications.mcp.services.drafts.state import get_draft

        await get_draft(ctx, target["draft_id"], target["revision"])
    if run["status"] not in {"queued", "running", "unknown"}:
        return run
    if not run.get("celery_id"):
        if "draft_id" in target:
            return run
        if run["status"] == "unknown" or time.time() > run.get("settle_by", float("inf")):
            rows = await ctx.api(
                "POST", BASE + "report/search_batch_reports", json={"batch_code": run_id, "page_size": 100}
            )
            run["report_codes"] = [r["report_code"] for r in rows if r.get("batch_code") == run_id]
            passed = sum(r.get("case_state") is True for r in rows)
            if len(run["report_codes"]) == run.get("expected_reports"):
                run["status"] = "passed" if passed == len(rows) else "partial" if passed else "failed"
                # 已通过原生报告确认结果，移除提交中断时的临时提示。
                for field in ("reason", "message", "details", "next_action"):
                    run.pop(field, None)
            else:
                run["status"] = "unknown"
            await ctx.store.put("run", run_id, run)
        return run
    rows = await ctx.api(
        "POST",
        BASE + "task/record/search",
        json={"celery_id": run["celery_id"], "task_id": target["task_id"], "page_size": 10},
    )
    match = next(
        (r for r in rows if r.get("celery_id") == run["celery_id"] and r.get("task_id") == target["task_id"]),
        None,
    )
    if match:
        status = {
            "等待执行": "queued",
            "正在执行": "running",
            "成功": "passed",
            "部分成功": "partial",
            "失败": "failed",
        }.get(match.get("celery_status"), "unknown")
        run.update(status=status, record_id=match.get("record_id"))
        raw = (match.get("task_summary") or {}).get("raw", {})
        if isinstance(raw, dict) and raw.get("batch_code") == run_id:
            run["report_codes"] = [row["report_code"] for row in raw.get("reports", [])]
            run.update({k: raw[k] for k in ("nodes", "blocked_nodes") if k in raw})
        # 记录的成功只说明后台流程结束；没有执行证据时无法确认本次测试通过。
        if status in {"passed", "partial"} and not run["report_codes"]:
            run["status"] = "unknown"
        await ctx.store.put("run", run_id, run)
    elif time.time() > run.get("settle_by", float("inf")):
        run["status"] = "unknown"
        await ctx.store.put("run", run_id, run)
    return run
