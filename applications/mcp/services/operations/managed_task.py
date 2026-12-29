"""受托任务的创建回执、事务保存与手动派发。"""

from starlette.requests import Request
from tortoise.transactions import in_transaction

from applications.autotest.models.autotest_task_model import AutoTestTaskModel
from applications.autotest.services.autotest_scope_guard import load_readable_project
from applications.autotest.services.autotest_task_crud import AutoTestTaskCrud
from applications.mcp.auth.schedule_grants import trusted_schedule_grant
from applications.mcp.errors import ToolError
from applications.mcp.schemas.task_schema import ManagedTask, TaskPreview, TaskReceipt, TaskSubmit
from applications.mcp.tasks.contract import MANAGED
from applications.user.models.user_model import User
from enums import AutoTestReportType, ResourceTag
from services.data_scope import DataScope
from .execution import require_route
from .task import chain_task_hash, task_config_hash, task_snapshot


def _creation_receipt(task: AutoTestTaskModel) -> dict:
    """生成受托任务首次创建和再次查询共用的回执。

    :param task: 已核对的原生任务
    :return: 任务标识、编码、名称和配置摘要
    """
    return {
        "task_id": task.id,
        "task_code": task.task_code,
        "task_name": task.task_name,
        "config_hash": task_config_hash(task),
    }


async def created_task(body: TaskReceipt, user: User) -> dict:
    """核对创建计划与原生任务的持久关联。

    :param body: 已提交的任务计划
    :param user: 计划的发起人
    :return: 已创建的任务或空记录
    :raises ToolError: 任务超出当前账号范围
    """
    await require_route(user, "GET", "task/get")
    scope = await DataScope.from_user(user, ResourceTag.TASK.value)
    await load_readable_project(scope, body.project_id)
    task = (
        await AutoTestTaskCrud()
        .model.filter(task_project=body.project_id, task_name=body.name, state=0)
        .first()
    )
    marker = (task.reserve_2 or {}).get(MANAGED, {}) if task else {}
    if task and marker.get("owner") == user.id and marker.get("plan_id") == body.plan_id:
        await scope.load_owners([task.created_user])
        if not scope.can_read(task.created_user):
            raise ToolError("FORBIDDEN", "查询失败, 任务超出当前账号范围")
        return _creation_receipt(task)
    return {}


async def create_managed_task(body: ManagedTask, user: User) -> dict:
    """在原生任务事务内检查快照并保存受托执行标记。

    :param body: 创建任务与已确认的目标摘要
    :param user: 当前创建人
    :return: 已禁用的任务记录与配置摘要
    :raises ToolError: 任务目标或场景与预览不一致
    """
    await require_route(user, "POST", "task/create")
    scope = await DataScope.from_user(user, ResourceTag.TASK.value)
    native = body.native.model_copy(update={"task_enabled": False, "created_user": user.username})
    async with in_transaction():
        task = await AutoTestTaskCrud().create_task(native, scope)
        metadata = {"owner": user.id, "plan_id": body.plan_id}
        if body.chain_id:
            metadata.update(
                chain_id=body.chain_id,
                options=body.chain_options.model_dump(),
                native_hash=chain_task_hash(task),
            )
        task.reserve_2 = {MANAGED: metadata}
        await task.save(update_fields=["reserve_2"])
        _, items = await task_snapshot(user, task, "create")
        hashes = (
            [items.preview["definition_hash"]]
            if body.chain_id
            else [s.preview["definition_hash"] for s, _ in items]
        )
        if body.target_hashes != hashes:
            raise ToolError("PLAN_STALE", "新增失败, 原生任务选择的脚本或场景已改变")
        return _creation_receipt(task)


async def preview_task(body: TaskPreview, user: User) -> dict:
    """校验当前用户运行整组任务的权限与目标。

    :param body: 待运行任务
    :param user: 当前用户
    :return: 已解析的任务定义摘要
    :raises ToolError: 任务无权执行或目标不可用
    """
    task = await AutoTestTaskCrud().get_by_id(body.task_id, on_error=True, state__not=1)
    preview, _ = await task_snapshot(user, task, "run")
    return preview


async def submit_task(request: Request, body: TaskSubmit, user: User) -> dict:
    """投递携带可追踪批次与受托主体的原生任务。

    :param request: 携带受托凭证的原生请求
    :param body: 任务与预期定义摘要
    :param user: 当前用户
    :return: 可恢复的Celery派发回执
    :raises ToolError: 任务定义变化、已在运行或委托无效
    """
    from celery_scheduler.tasks.task_autotest_case import run_autotest_task

    crud = AutoTestTaskCrud()
    task = await crud.get_by_id(body.task_id, on_error=True, state__not=1)
    preview, _ = await task_snapshot(user, task, "run")
    if preview["definition_hash"] != body.definition_hash:
        raise ToolError("PLAN_STALE", "执行失败, 任务或脚本定义已改变")
    if await crud.is_execution_running(body.task_id):
        raise ToolError("RUNNING", "执行失败, 任务已在运行")
    grant = {
        "delegation": await trusted_schedule_grant(request, user.id),
        "user_id": user.id,
        "token_version": user.token_version,
        "definition_hash": body.definition_hash,
        "batch_code": body.run_id,
    }
    result = run_autotest_task.apply_async(
        kwargs={
            "task_id": body.task_id,
            "created_user": user.username,
            "report_type": AutoTestReportType.ASYNC_EXEC.value,
            "mcp_request": grant,
        },
        __task_id=body.task_id,
    )
    return {"status": "queued", "batch_code": body.run_id, "celery_id": result.id, "reports": []}
