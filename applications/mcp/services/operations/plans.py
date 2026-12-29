"""预览脚本及任务目标并保存待确认的执行计划。"""

import asyncio
import time
from typing import Any

from applications.mcp.errors import ToolError
from applications.mcp.schemas.execution_schema import CaseOptions
from applications.mcp.schemas.task_schema import TaskSpec
from applications.mcp.services.project_selection import select_project
from .policy import MAX_CASES, MAX_REQUESTS, digest, reject
from applications.mcp.route_policy import RUNTIME
from .resources import BASE
from .trial import trial_request


PLAN_TTL_SECONDS = 600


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
