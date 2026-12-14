"""脚本查询、受限执行、任务调度与报告工具。"""

import asyncio
import secrets
import time
from datetime import datetime, timezone
from typing import Any

from pydantic import ConfigDict, Field, ValidationError

from .errors import ToolError
from .operation_catalog import BASE, context_query, project_id
from .operation_policy import MAX_CASES, MAX_REQUESTS, digest, reject
from .operation_runtime import CaseOptions
from .operation_task import task_config_hash
from .project_selection import ProjectSelection, select_project

RUNTIME = BASE + "mcp_runtime/"
REPORT_FIELDS = (
    "report_code",
    "case_id",
    "case_code",
    "case_state",
    "report_type",
    "batch_code",
    "task_code",
    "dataset_name",
    "round_no",
    "step_total",
    "step_fail_count",
    "step_pass_count",
)
DETAIL_FIELDS = ("detail_id", "report_code", "step_code", "step_name", "step_type", "step_state")
PLAN_TTL_SECONDS = 600


class TaskSpec(ProjectSelection):
    """原生任务的创建参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=255)
    target: dict
    schedule: dict | None = None
    devops_publish_run: bool = False
    timezone: str = "Asia/Shanghai"
    description: str | None = Field(default=None, max_length=2048)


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
        await context_query({"kind": "chain", "chain_id": target["chain_id"]}, ctx)
    else:
        from .drafts import get_draft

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


async def run_preview(ctx: Any, target: dict, options: dict) -> dict:
    """解析一次受托运行的目标和实际环境。

    :param ctx: 用户上下文
    :param target: 单一运行目标
    :param options: 本次参数
    :return: 无副作用的预览
    """
    fields = set(target)
    if fields == {"case_id"}:
        if type(target["case_id"]) is not int or target["case_id"] <= 0:
            raise ToolError("INVALID_ARGUMENT", "执行失败, 用例ID无效")
        normalized = CaseOptions.model_validate(options).model_dump(mode="json")
        if "steps_execute_config" not in options:
            publication = await ctx.store.get("case_publication", str(target["case_id"]))
            if publication:
                await ctx.check_project(publication["project_id"])
                entry = next(c for c in publication["cases"] if c["case_id"] == target["case_id"])
                normalized["steps_execute_config"] = entry["steps_execute_config"]
        return await ctx.api("POST", RUNTIME + "run_validate", json={**target, "options": normalized})
    if fields == {"chain_id"}:
        return await ctx.api("POST", RUNTIME + "chain_validate", json={**target, "options": options})
    if fields == {"task_id"} and not options:
        return await ctx.api("POST", RUNTIME + "task_validate", json=target)
    if fields == {"draft_id", "revision", "step_key"}:
        from .operation_trial import trial_request

        preview, _ = await trial_request(ctx, target, options)
        return preview
    reject("执行失败, 请指定已保存脚本、串联方案、已就绪草稿HTTP步骤或任务")


async def task_preview(ctx: Any, raw: dict) -> tuple[dict, dict]:
    """构建原生任务配置并核对各脚本的实际执行范围。

    :param ctx: 用户上下文
    :param raw: 用户确认前的任务配置
    :return: 预览和可提交的原生入参
    """
    spec = TaskSpec.model_validate(raw)
    spec.project_id = await select_project(spec, ctx)
    await ctx.require_route("POST", BASE + "task/create")
    await ctx.check_project(spec.project_id)
    target = spec.target
    if spec.timezone != "Asia/Shanghai":
        reject("新增失败, 当前平台调度仅支持 Asia/Shanghai 时区")
    if spec.devops_publish_run and spec.schedule is None:
        reject("新增失败, 受托任务开启DevOps发布触发需要配置调度并在创建后授权启动")
    times = []
    if spec.schedule is not None:
        if set(spec.schedule) != {"task_periodic_expr", "task_schedule_expr"}:
            raise ToolError("INVALID_ARGUMENT", "新增失败, 定时表达式字段无效")
        times = await ctx.api("POST", BASE + "task/get_schedule_preview", json=spec.schedule)
        if not times:
            raise ToolError("INVALID_ARGUMENT", "新增失败, 定时配置没有未来触发时刻")
    base = {
        "task_name": spec.name,
        "task_project": spec.project_id,
        "task_desc": spec.description,
        "task_enabled": False,
        "task_type": "多个用例执行",
        **({"devops_publish_run": True} if spec.devops_publish_run else {}),
        **(spec.schedule or {}),
    }
    if "chain_id" in target:
        if set(target) - {"chain_id", "scene_keys", "input_refs"} or target.get("input_refs"):
            reject("新增失败, 链任务支持已发布的持久输入与命名场景")
        chain = await ctx.store.get("chain", target["chain_id"])
        if not chain or chain["project_id"] != spec.project_id:
            raise ToolError("NOT_FOUND", "新增失败, 当前应用中未找到该串联方案")
        options = {"scene_keys": target.get("scene_keys", [])}
        preview = await run_preview(ctx, {"chain_id": target["chain_id"]}, options)
        env_by_step = {e["step_id"]: e["env_id"] for e in preview["resolved_environments"]}
        configs = {
            str(c["case_id"]): {
                "execute_count": 1,
                "steps_execute_config": c["steps_execute_config"],
                "involve_env_ids": sorted({env_by_step[int(s)] for s in c["steps_execute_config"]}),
            }
            for c in chain["cases"]
        }
        native = {
            **base,
            "task_execute_mode": "串行执行",
            "task_case_ids": preview["case_ids"],
            "cases_execute_config": configs,
            "dataset_enabled": False,
        }
        return {
            **preview,
            "normalized_spec": native,
            "timezone": spec.timezone,
            "next_fire_times": times,
            "definition_hash": digest([native, preview["definition_hash"]]),
        }, {
            "native": native,
            "chain_id": target["chain_id"],
            "chain_options": options,
            "target_hashes": [preview["definition_hash"]],
        }
    allowed = {"case_ids", "cases_execute_config", "execute_mode", "dataset_enabled", "input_refs"}
    if (
        set(target) - allowed
        or target.get("input_refs")
        or type(target.get("dataset_enabled", False)) is not bool
    ):
        reject("新增失败, 当前任务支持独立用例、原生数据场景和已有的脚本初始变量")
    ids = target.get("case_ids", [])
    if (
        not isinstance(ids, list)
        or not 0 < len(ids) <= MAX_CASES
        or any(type(i) is not int or i <= 0 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ToolError("INVALID_ARGUMENT", "新增失败, 请指定不重复的有效用例ID")
    configs = target.get("cases_execute_config") or {}
    if not isinstance(configs, dict) or set(configs) - {"env_mode", "env_id", *map(str, ids)}:
        raise ToolError("INVALID_ARGUMENT", "新增失败, 用例环境配置与选定用例不匹配")
    counts, requests = [], []
    for i in ids:
        cfg = configs.get(str(i), {})
        if not isinstance(cfg, dict) or set(cfg) - {"execute_count", "involve_env_ids", "steps_execute_config"}:
            raise ToolError("INVALID_ARGUMENT", "新增失败, 用例执行配置无效")
        count = cfg.get("execute_count", 1)
        if type(count) is not int or not 1 <= count <= MAX_REQUESTS:
            raise ToolError("INVALID_ARGUMENT", "新增失败, 用例执行次数超出功能测试限制")
        counts.append(count)
        requests.append(({"case_id": i}, {"steps_execute_config": cfg.get("steps_execute_config") or {}}))
    previews = await asyncio.gather(
        *(
            ctx.api(
                "POST",
                RUNTIME + "run_validate",
                json={**t, "options": o, "all_datasets": target.get("dataset_enabled", False)},
            )
            for t, o in requests
        )
    )
    normalized = {k: configs[k] for k in ("env_mode", "env_id") if k in configs}
    for case_id, count, p, (_, opts) in zip(ids, counts, previews, requests):
        if p["project_id"] != spec.project_id:
            reject("新增失败, 当前任务要求所有用例归属同一应用")
        env_ids = sorted({e["env_id"] for e in p["resolved_environments"]})
        if (
            "involve_env_ids" in configs.get(str(case_id), {})
            and sorted(configs[str(case_id)]["involve_env_ids"]) != env_ids
        ):
            raise ToolError("INVALID_ARGUMENT", "新增失败, 用例涉及环境与步骤实际配置不匹配")
        normalized[str(case_id)] = {"execute_count": count, "involve_env_ids": env_ids, **opts}
    total = sum(n * p["counts"]["requests_max"] for n, p in zip(counts, previews))
    mode = target.get("execute_mode", "串行执行")
    if mode not in {"串行执行", "并行执行"} or total > MAX_REQUESTS:
        raise ToolError("INVALID_ARGUMENT", "新增失败, 执行模式或总轮数无效")
    body = {
        **base,
        "task_case_ids": ids,
        "task_execute_mode": mode,
        "cases_execute_config": normalized,
        "dataset_enabled": target.get("dataset_enabled", False),
    }
    preview = {
        "project_id": spec.project_id,
        "description": spec.name,
        "normalized_spec": body,
        "timezone": spec.timezone,
        "next_fire_times": times,
        "counts": {"cases": len(ids), "requests_max": total},
        "definition_hash": digest([body, [p["definition_hash"] for p in previews]]),
    }
    return preview, {"native": body, "target_hashes": [p["definition_hash"] for p in previews]}


async def prepare_plan(tool: str, args: dict, ctx: Any) -> dict:
    """保存仅当前账号可消费的短期操作预览。

    :param tool: 工具名
    :param args: 用户意图
    :param ctx: 用户上下文
    :return: 计划及可公开的已解析目标
    """
    if tool == "run_script":
        preview = await run_preview(ctx, args["target"], args.get("options") or {})
    else:
        preview, _ = await task_preview(ctx, args["spec"])
        # 任务提交和回执恢复都使用预览时已经核对的应用ID。
        spec = {key: value for key, value in args["spec"].items() if key not in {"paso", "project_name"}}
        args = {**args, "spec": {**spec, "project_id": preview["project_id"]}}
    # 原生预览在服务端联合查询；在操作记录中明确保留可重复验证的父资源。
    ids = set(preview.get("case_ids", []) or preview.get("normalized_spec", {}).get("task_case_ids", []))
    if preview.get("case_id"):
        ids.add(preview["case_id"])
    lookups = [(BASE + "case/get", {"case_id": i}) for i in ids]
    if args.get("target", {}).get("task_id"):
        lookups.append((BASE + "task/get", args["target"]))
    lookups.extend(
        (BASE + "env/get", {"env_id": i})
        for i in {e["env_id"] for e in preview.get("resolved_environments", [])}
    )
    await asyncio.gather(*(ctx.api("GET", path, params=params) for path, params in lookups))
    expires = int(time.time()) + PLAN_TTL_SECONDS
    key = await ctx.store.create(
        "plan",
        {
            "tool": tool,
            "revision": 1,
            "args": args,
            "project_id": preview["project_id"],
            "project_ids": sorted({preview["project_id"]} | getattr(ctx, "used_projects", set())),
            "routes": sorted(getattr(ctx, "used_routes", set())),
            "objects": getattr(ctx, "used_objects", []),
            "expires_at": expires,
            "definition_hash": preview["definition_hash"],
        },
    )
    return {
        **preview,
        "plan_id": key,
        "expires_at": expires,
        "questions": [],
        "issues": [],
        **({"target": args["target"]} if tool == "run_script" else {}),
    }


async def task_receipt(ctx: Any, plan_id: str, plan: dict, native: dict | None = None) -> dict:
    """在平台已经建好的任务上恢复创建回执，不重复提交创建。

    :param ctx: 当前平台授权
    :param plan_id: 已领取的操作计划
    :param plan: 含确认配置的计划记录
    :param native: 创建时即时获得的原生回执
    :return: 任务标识与调度状态
    """
    from .context import recheck_access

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
    from .context import recheck_access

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
                from .operation_trial import send_trial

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
            result.update(
                status="unknown" if exc.code == "DEPENDENCY_UNAVAILABLE" else "blocked", reason=exc.code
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
            from .operation_report import inspect_report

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
    except (KeyError, ValidationError) as exc:
        raise ToolError("INVALID_ARGUMENT", "操作失败, 必填字段缺失或参数格式无效") from exc
    raise ToolError("INVALID_ARGUMENT", "操作失败, 工具名称无效")
