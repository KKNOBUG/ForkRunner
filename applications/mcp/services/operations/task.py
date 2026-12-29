"""原生任务配置与受托调度的执行边界。"""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

from tortoise.transactions import in_transaction

from applications.autotest.models.autotest_task_model import AutoTestTaskModel
from applications.autotest.services.autotest_scope_guard import load_readable_project
from applications.autotest.services.autotest_task_crud import AutoTestTaskCrud
from applications.autotest.services.autotest_task_schedule import TaskSchedule
from applications.user.models.user_model import User
from enums import AutoTestReportType, ResourceTag
from services.data_scope import DataScope
from applications.mcp.errors import ToolError
from applications.mcp.auth.schedule_grants import schedule_grant_valid
from .policy import MAX_CASES, MAX_REQUESTS, digest, reject
from applications.mcp.schemas.execution_schema import CaseOptions, ChainOptions
from .execution import CaseSnapshot, execute_case, require_route, snapshot
from .chain import ChainSnapshot, execute_chain, prepare_chain
from applications.mcp.storage.store import user_store
from applications.mcp.tasks.contract import DELEGATION, MANAGED


async def task_snapshot(
    user: User, task: AutoTestTaskModel, action: str
) -> tuple[dict, ChainSnapshot | list[tuple[CaseSnapshot, int]]]:
    """按当前任务配置加载全部可执行快照。

    :param user: 实际操作用户
    :param task: 原生任务实例
    :param action: 启用或立即执行动作
    :return: 任务摘要与有序用例快照及轮次
    """
    await require_route(user, "POST", "task/" + action)
    scope = await DataScope.from_user(user, ResourceTag.TASK.value)
    await scope.load_owners([task.created_user])
    if not scope.can_read(task.created_user) or (action == "start" and not scope.can_write(task.created_user)):
        raise ToolError("FORBIDDEN", "执行失败, 任务超出当前账号操作范围")
    await load_readable_project(scope, task.task_project)
    binding = (task.reserve_2 or {}).get(MANAGED) or {}
    if binding.get("chain_id"):
        item = await prepare_chain(
            user, binding["chain_id"], ChainOptions.model_validate(binding["options"]), binding["owner"]
        )
        if (
            task.task_project != item.preview["project_id"]
            or task.task_case_ids != item.preview["case_ids"]
            or binding["native_hash"] != chain_task_hash(task)
        ):
            raise ToolError("PLAN_STALE", "执行失败, 链任务配置已改变，请重新创建或恢复原配置")
        h = task_config_hash(task)
        return {
            **item.preview,
            "task_id": task.id,
            "config_hash": h,
            "definition_hash": digest([h, item.preview["definition_hash"]]),
        }, item
    ids = task.task_case_ids or []
    if (
        task.state != 0
        or task.task_type != "多个用例执行"
        or not 0 < len(ids) <= MAX_CASES
        or len(ids) != len(set(ids))
    ):
        reject("执行失败, 当前支持最多20个独立用例")
    config = task.cases_execute_config or {}
    if not isinstance(config, dict) or set(config) - {"env_mode", "env_id", *map(str, ids)}:
        raise ToolError("INVALID_ARGUMENT", "执行失败, 任务中存在未关联的用例配置")
    kwargs = task.task_kwargs or {}
    if not isinstance(kwargs, dict) or set(kwargs) - {"initial_variables"}:
        reject("执行失败, 任务含未受支持的执行参数")
    inputs = {}
    for entry in kwargs.get("initial_variables") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str) or entry["key"] in inputs:
            raise ToolError("INVALID_ARGUMENT", "执行失败, 初始变量格式或名称无效")
        inputs[entry["key"]] = entry.get("value")
    case_options = [config.get(str(i)) or {} for i in ids]
    counts = [c.get("execute_count", 1) for c in case_options]
    if any(type(n) is not int or not 1 <= n <= MAX_REQUESTS for n in counts):
        reject("执行失败, 用例次数超过功能测试限制")
    snapshots = await asyncio.gather(
        *(
            snapshot(
                user,
                i,
                CaseOptions(initial_inputs=inputs, steps_execute_config=c.get("steps_execute_config") or {}),
                bool(task.dataset_enabled),
            )
            for i, c in zip(ids, case_options)
        )
    )
    if any(s.case.case_project != task.task_project for s in snapshots):
        reject("执行失败, 任务与用例须属于同一应用")
    total = sum(s.preview["counts"]["requests_max"] * n for s, n in zip(snapshots, counts))
    if total > MAX_REQUESTS:
        reject("执行失败, 任务请求总数超过功能测试限制")
    config_hash = task_config_hash(task)
    return (
        {
            "task_id": task.id,
            "description": task.task_name,
            "config_hash": config_hash,
            "project_id": task.task_project,
            "definition_hash": digest([config_hash, [item.preview["definition_hash"] for item in snapshots]]),
            "counts": {"requests_max": total, "cases": len(ids)},
            "case_ids": ids,
            "scene_names": [],
            "resolved_environments": [x for s in snapshots for x in s.preview["resolved_environments"]],
        },
        list(zip(snapshots, counts)),
    )


TASK_CONFIG_FIELDS = (
    "task_code",
    "task_project",
    "task_case_ids",
    "cases_execute_config",
    "task_name",
    "task_execute_mode",
    "task_type",
    "task_periodic_expr",
    "task_schedule_expr",
    "dataset_enabled",
    "task_kwargs",
)


def chain_task_hash(task: AutoTestTaskModel) -> str:
    """校验任务页面保存的串联执行配置。

    :param task: 原生任务
    :return: 与调度日期无关的节点配置摘要
    """
    return digest(
        [
            getattr(task, key)
            for key in (
                "task_project",
                "task_case_ids",
                "cases_execute_config",
                "task_execute_mode",
                "task_type",
                "dataset_enabled",
                "task_kwargs",
            )
        ]
    )


def task_config_hash(task: AutoTestTaskModel | dict) -> str:
    """计算可由任务页面修改的执行配置摘要。

    :param task: 任务记录或原生查询结果
    :return: 配置摘要
    """
    fields = {key: task.get(key) if isinstance(task, dict) else getattr(task, key) for key in TASK_CONFIG_FIELDS}
    # 缺省关闭时保持旧任务摘要，开启发布触发后必须重新确认执行范围。
    publish = task.get("devops_publish_run") if isinstance(task, dict) else task.devops_publish_run
    if publish:
        fields["devops_publish_run"] = True
    return digest(fields)


async def execute_task_snapshot(
    task: AutoTestTaskModel, snapshots: list | ChainSnapshot, report_type: AutoTestReportType, batch: str
) -> dict:
    """按任务的顺序与并行模式执行已经验证的定义。

    :param task: 任务记录
    :param snapshots: 用例与轮次
    :param report_type: 触发类型对应的报告类型
    :param batch: 本次批次号
    :return: 任务结果与逐轮报告
    """
    if isinstance(snapshots, ChainSnapshot):
        return await execute_chain(snapshots, report_type, batch, task.task_code)

    async def rounds(item: CaseSnapshot, count: int) -> list[dict]:
        """执行同一脚本的轮次。

        :param item: 用例快照
        :param count: 执行轮数
        :return: 各轮报告
        """
        reports = []
        for n in range(1, count + 1):
            reports.extend(await execute_case(item, report_type, batch, task.task_code, n))
        if count > 1:
            from applications.autotest.services.autotest_step_crud import AutoTestStepCrud

            await AutoTestStepCrud.finalize_case_execute_state(item.case.id, all(r["success"] for r in reports))
        return reports

    if task.task_execute_mode == "并行执行":
        groups = await asyncio.gather(*(rounds(item, n) for item, n in snapshots))
    else:
        groups = [await rounds(item, n) for item, n in snapshots]
    passed = sum(all(r["success"] for r in group) for group in groups)
    return {
        "batch_code": batch,
        "total_cases": len(groups),
        "success_cases": passed,
        "failed_cases": len(groups) - passed,
        "success_rate": passed * 100 / len(groups),
        "reports": [r for group in groups for r in group],
    }


async def enable_task(user: User, task_id: int, expected: str, grant: dict) -> dict:
    """在同一事务绑定调度主体与已确认任务配置。

    :param user: 启用人
    :param task_id: 原生任务ID
    :param expected: 已确认任务配置摘要
    :param grant: 当前网关核发的调度委托
    :return: 任务启用回执
    """
    async with in_transaction():
        task = await AutoTestTaskModel.filter(id=task_id, state=0).select_for_update().first()
        if task is None:
            raise ToolError("NOT_FOUND", "启用失败, 任务不可见")
        info, _ = await task_snapshot(user, task, "start")
        if info["config_hash"] != expected:
            raise ToolError("CONFIG_CHANGED", "启用失败, 任务配置已改变")
        schedule = TaskSchedule.from_expr(task.task_periodic_expr, task.task_schedule_expr)
        upcoming = schedule.preview_fire_times() if schedule else []
        if not upcoming:
            raise ToolError("INVALID_ARGUMENT", "启用失败, 缺少有效的未来触发时间")
        metadata = dict(task.reserve_2 or {})
        previous = metadata.get(DELEGATION) or {}
        metadata[DELEGATION] = {
            "grant": grant,
            "user_id": user.id,
            "token_version": user.token_version,
            "definition_hash": info["definition_hash"],
            "last_fire": previous.get("last_fire"),
        }
        # reserve_2由后端独占，普通任务编辑与API请求不接受委托信息。
        task.reserve_2 = metadata
        await task.save(update_fields=["reserve_2"])
        scope = await DataScope.from_user(user, ResourceTag.TASK.value)
        await AutoTestTaskCrud().set_task_enabled(task_id, scope, enabled=True, updated_user=user.username)
    return {
        "task_id": task_id,
        "task_code": task.task_code,
        "enabled": True,
        "config_hash": expected,
        "next_fire_times": upcoming,
    }


async def _execution_user(
    task: AutoTestTaskModel, actor: str | None, manual_request: dict | None, automated: bool, publish: bool
) -> User:
    """核验受托任务的执行主体及当前授权。

    :param task: 已抢占的原生任务
    :param actor: 手工触发账号
    :param manual_request: 手工执行委托
    :param automated: 是否使用已确认的调度授权
    :param publish: 是否由DevOps发布触发
    :return: 仍有执行权限的用户
    :raises ToolError: 任务未授权或执行权限已失效

    单次调用，仅用于主干解耦，无复用意图
    """
    delegation = (task.reserve_2 or {}).get(DELEGATION)
    if publish and not task.devops_publish_run:
        raise ToolError("FORBIDDEN", "执行失败, 任务未开启DevOps发布触发")
    if automated and not delegation:
        raise ToolError("FORBIDDEN", "执行失败, 此任务尚未绑定有效调度授权")
    subject = delegation if automated else manual_request
    query = {} if automated else {"username__iexact": actor}
    grant = None
    if subject:
        grant = subject.get("grant" if automated else "delegation")
        query["id"] = subject["user_id"]
        query["token_version"] = subject["token_version"]
    user = await User.filter(state__not=1, **query).first()
    if user is None or (automated and not task.task_enabled):
        raise ToolError("FORBIDDEN", "执行失败, 已停用任务或执行授权已失效")
    if subject:
        if not grant or not await schedule_grant_valid(grant, user.id):
            raise ToolError("FORBIDDEN", "执行失败, 受托授权已撤销")
    if publish:
        await require_route(user, "POST", "task/run")
    return user


async def delegated_batch(
    task: AutoTestTaskModel,
    report_type: AutoTestReportType,
    actor: str | None,
    scheduled_for: str | None,
    manual_request: dict | None = None,
    *,
    batch_code: str | None = None,
) -> dict:
    """对受托任务重新校验权限并执行冻结的脚本。

    :param task: 已抢占的原生任务
    :param report_type: 当前触发类型
    :param actor: 手工触发账号
    :param scheduled_for: Beat扫描得到的触发时刻
    :param manual_request: 入队时的手动执行主体与预期摘要
    :param batch_code: DevOps发布触发时为报告预分配的批次标识
    :return: 原生任务所需的批次汇总
    :raises ToolError: 执行授权失效或任务定义已改变
    """
    delegation = (task.reserve_2 or {}).get(DELEGATION) or {}
    scheduled = report_type == AutoTestReportType.SCHEDULE_EXEC
    publish = (
        report_type == AutoTestReportType.ASYNC_EXEC
        and batch_code is not None
        and actor is None
        and manual_request is None
    )
    automated = scheduled or publish
    user = await _execution_user(task, actor, manual_request, automated, publish)
    info, snapshots = await task_snapshot(user, task, "start" if automated else "run")
    if manual_request and info["definition_hash"] != manual_request["definition_hash"]:
        raise ToolError("PLAN_STALE", "执行失败, 已确认的任务定义已改变")
    if automated and (info["definition_hash"] != delegation["definition_hash"] or (scheduled and not scheduled_for)):
        raise ToolError("PLAN_STALE", "执行失败, 到期计划或脚本定义已改变")
    if scheduled:
        async with in_transaction():
            fresh = (
                await AutoTestTaskModel.filter(id=task.id, state=0, task_enabled=True)
                .select_for_update()
                .first()
            )
            current = (fresh.reserve_2 or {}).get(DELEGATION) if fresh else None
            if current != delegation or (current.get("last_fire") or "") >= scheduled_for:
                raise ToolError("PLAN_STALE", "执行失败, 此次调度已处理或授权已改变")
            fresh.reserve_2 = {**fresh.reserve_2, DELEGATION: {**current, "last_fire": scheduled_for}}
            await fresh.save(update_fields=["reserve_2"])
    if manual_request:
        return await execute_task_snapshot(task, snapshots, report_type, manual_request["batch_code"])
    # 发布批次与外部回执一致，且不消费定时调度的触发时刻。
    if scheduled:
        batch = digest([task.task_code, scheduled_for])[:40]
    else:
        batch = batch_code if publish else uuid4().hex
    store = user_store(user.id)
    receipt = {
        "run_id": batch,
        "batch_code": batch,
        "target": {"task_id": task.id},
        "project_id": task.task_project,
        "status": "running",
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "report_codes": [],
    }
    await store.put("run", batch, receipt)
    completed = False
    try:
        result = await execute_task_snapshot(task, snapshots, report_type, batch)
        passed, total = result["success_cases"], result["total_cases"]
        receipt.update(
            status="passed" if passed == total else "partial" if passed else "failed",
            report_codes=[r["report_code"] for r in result["reports"]],
        )
        receipt.update({k: result[k] for k in ("nodes", "blocked_nodes") if k in result})
        completed = True
        return result
    finally:
        if not completed:
            receipt["status"] = "unknown"
        await store.put("run", batch, receipt)


async def stop_task(user: User, task_id: int, expected: str) -> dict:
    """在任务配置未变化时按原生权限停用调度。

    :param user: 停用人
    :param task_id: 原生任务ID
    :param expected: 预期配置摘要
    :return: 实际调度状态
    """
    await require_route(user, "POST", "task/stop")
    scope = await DataScope.from_user(user, ResourceTag.TASK.value)
    async with in_transaction():
        task = await AutoTestTaskModel.filter(id=task_id, state=0).select_for_update().first()
        if task is None:
            raise ToolError("NOT_FOUND", "停止失败, 任务不可见")
        await scope.load_owners([task.created_user])
        if not scope.can_write(task.created_user):
            raise ToolError("FORBIDDEN", "停止失败, 任务超出当前账号操作范围")
        if task_config_hash(task) != expected:
            raise ToolError("CONFIG_CHANGED", "停止失败, 任务配置已改变")
        await AutoTestTaskCrud().set_task_enabled(task_id, scope, enabled=False, updated_user=user.username)
        return {
            "task_id": task_id,
            "task_code": task.task_code,
            "config_hash": expected,
            "enabled": False,
            "next_fire_times": [],
        }
