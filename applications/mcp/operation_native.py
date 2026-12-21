"""受限功能测试运行的原生接口。"""

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from tortoise.transactions import in_transaction

from applications.autotest.services.autotest_task_crud import AutoTestTaskCrud
from applications.autotest.schemas.autotest_task_schema import AutoTestTaskCreate
from applications.autotest.services.autotest_scope_guard import load_readable_project
from applications.user.models.user_model import User
from core.responses import BaseResponse, FailureResponse, SuccessResponse
from enums import AutoTestReportType, ResourceTag
from services import DependAuth
from services.data_scope import DataScope
from .errors import ToolError
from .operation_chain import ChainOptions, execute_chain, prepare_chain
from .operation_runtime import CaseOptions, execute_case, require_route, snapshot
from .route_policy import TASK_RECEIPT
from .operation_task import MANAGED, chain_task_hash, enable_task, stop_task, task_config_hash, task_snapshot
from .schedule_grants import trusted_schedule_grant

router = APIRouter()
task_router = APIRouter()


class CasePreview(BaseModel):
    """已保存脚本的运行设置。"""

    model_config = ConfigDict(extra="forbid")
    case_id: int = Field(gt=0)
    options: CaseOptions = Field(default_factory=CaseOptions)
    all_datasets: bool = False


class CaseSubmit(CasePreview):
    """需要重新核对的单用例运行意图。"""

    definition_hash: str = Field(pattern="^[a-f0-9]{64}$")
    run_id: str = Field(pattern="^[A-Za-z0-9_-]{12,64}$")


class TaskPreview(BaseModel):
    """待运行的原生任务。"""

    model_config = ConfigDict(extra="forbid")
    task_id: int = Field(gt=0)


class TaskSubmit(TaskPreview):
    """包含快照摘要的任务运行意图。"""

    definition_hash: str = Field(pattern="^[a-f0-9]{64}$")
    run_id: str = Field(pattern="^[A-Za-z0-9_-]{12,64}$")


class TaskSchedule(TaskPreview):
    """包含配置摘要的任务启停意图。"""

    expected_config_hash: str = Field(pattern="^[a-f0-9]{64}$")


class ChainPreview(BaseModel):
    """串联执行预览。"""

    model_config = ConfigDict(extra="forbid")
    chain_id: str = Field(min_length=1, max_length=128)
    options: ChainOptions = Field(default_factory=ChainOptions)


class ChainSubmit(ChainPreview):
    """串联执行的已确认意图。"""

    definition_hash: str = Field(pattern="^[a-f0-9]{64}$")
    run_id: str = Field(pattern="^[A-Za-z0-9_-]{12,64}$")


class ManagedTask(BaseModel):
    """带受托执行绑定的原生任务。"""

    model_config = ConfigDict(extra="forbid")
    native: AutoTestTaskCreate
    chain_id: str | None = Field(default=None, max_length=128)
    chain_options: ChainOptions = Field(default_factory=ChainOptions)
    target_hashes: list[str] = Field(min_length=1, max_length=20)
    plan_id: str | None = Field(default=None, min_length=12, max_length=128)


class TaskReceipt(BaseModel):
    """从已经提交的创建计划恢复任务。"""

    model_config = ConfigDict(extra="forbid")
    plan_id: str = Field(min_length=12, max_length=128)
    project_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=255)


@task_router.post(TASK_RECEIPT, summary="查询受托任务创建回执")
async def created_task(body: TaskReceipt, user: User = DependAuth) -> BaseResponse:
    """核对创建计划与原生任务的持久关联。

    :param body: 已提交的任务计划
    :param user: 计划的发起人
    :return: 已创建的任务或空记录
    """
    try:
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
            return SuccessResponse(
                data={
                    "task_id": task.id,
                    "task_code": task.task_code,
                    "task_name": task.task_name,
                    "config_hash": task_config_hash(task),
                }
            )
        return SuccessResponse(data={})
    except ToolError as exc:
        return tool_failure(exc)


@task_router.post("/task_create", summary="新增受托执行任务")
async def create_managed_task(body: ManagedTask, user: User = DependAuth) -> BaseResponse:
    """在原生任务事务内检查快照并保存受托执行标记。

    :param body: 创建任务与已确认的目标摘要
    :param user: 当前创建人
    :return: 已禁用的任务记录与配置摘要
    """
    try:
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
            return SuccessResponse(
                data={
                    "task_id": task.id,
                    "task_code": task.task_code,
                    "task_name": task.task_name,
                    "config_hash": task_config_hash(task),
                }
            )
    except ToolError as exc:
        return tool_failure(exc)


@task_router.post("/chain_validate", summary="查询串联脚本执行预览")
async def preview_chain(body: ChainPreview, user: User = DependAuth) -> BaseResponse:
    """解析串联脚本和目标场景。

    :param body: 串联标识和输入
    :param user: 当前授权主体
    :return: 解析后的执行意图
    """
    try:
        return SuccessResponse(data=(await prepare_chain(user, body.chain_id, body.options)).preview)
    except ToolError as exc:
        return tool_failure(exc)


@task_router.post("/chain_execute", summary="执行已授权串联脚本")
async def submit_chain(body: ChainSubmit, user: User = DependAuth) -> BaseResponse:
    """冻结本次串联定义后逐节点运行。

    :param body: 已确认的执行意图
    :param user: 当前授权主体
    :return: 所有节点及报告的批次回执
    """
    try:
        item = await prepare_chain(user, body.chain_id, body.options)
        if item.preview["definition_hash"] != body.definition_hash:
            raise ToolError("PLAN_STALE", "执行失败, 串联定义或目标配置已改变")
        return SuccessResponse(data=await execute_chain(item, AutoTestReportType.ASYNC_EXEC, body.run_id))
    except ToolError as exc:
        return tool_failure(exc)


def tool_failure(error: ToolError) -> FailureResponse:
    """返回可由MCP适配层消费的受限业务错误。

    :param error: 已脱敏错误
    :return: 平台失败响应
    """
    return FailureResponse(
        message=error.message,
        data={"mcp_error": {"code": error.code, "message": error.message, "details": error.details}},
    )


@router.post("/run_validate", summary="查询已保存脚本执行预览")
async def preview_case(body: CasePreview, user: User = DependAuth) -> BaseResponse:
    """查询已登记HTTP用例的精确目标。

    :param body: 用例和选定配置
    :param user: 当前用户
    :return: 用例定义摘要
    """
    try:
        item = await snapshot(user, body.case_id, body.options, body.all_datasets)
        return SuccessResponse(data=item.preview)
    except ToolError as exc:
        return tool_failure(exc)


@router.post("/execute", summary="执行已授权脚本快照")
async def submit_case(body: CaseSubmit, user: User = DependAuth) -> BaseResponse:
    """复核并执行单次用例的授权快照。

    :param body: 确认的运行意图
    :param user: 当前用户
    :return: 真实报告回执
    """
    try:
        item = await snapshot(user, body.case_id, body.options, body.all_datasets)
        if item.preview["definition_hash"] != body.definition_hash:
            raise ToolError("PLAN_STALE", "执行失败, 脚本或环境配置已改变")
        reports = await execute_case(item, AutoTestReportType.ASYNC_EXEC, body.run_id)
        passed = sum(r["success"] for r in reports)
        return SuccessResponse(
            data={
                "status": "passed" if passed == len(reports) else "partial" if passed else "failed",
                "reports": reports,
                "batch_code": body.run_id,
            }
        )
    except ToolError as exc:
        return tool_failure(exc)


@task_router.post("/task_validate", summary="查询原生任务执行预览")
async def preview_task(body: TaskPreview, user: User = DependAuth) -> BaseResponse:
    """校验当前用户运行整组任务的权限与目标。

    :param body: 待运行任务
    :param user: 当前用户
    :return: 已解析的任务定义摘要
    """
    try:
        task = await AutoTestTaskCrud().get_by_id(body.task_id, on_error=True, state__not=1)
        preview, _ = await task_snapshot(user, task, "run")
        return SuccessResponse(data=preview)
    except ToolError as exc:
        return tool_failure(exc)


@task_router.post("/task_execute", summary="执行已授权原生任务")
async def submit_task(request: Request, body: TaskSubmit, user: User = DependAuth) -> BaseResponse:
    """投递携带可追踪批次与受托主体的原生任务。

    :param request: 携带受托凭证的原生请求
    :param body: 任务与预期定义摘要
    :param user: 当前用户
    :return: 可恢复的Celery派发回执
    """
    from celery_scheduler.tasks.task_autotest_case import run_autotest_task

    try:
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
        return SuccessResponse(
            data={"status": "queued", "batch_code": body.run_id, "celery_id": result.id, "reports": []}
        )
    except ToolError as exc:
        return tool_failure(exc)


@task_router.post("/task_start", summary="启动已授权任务调度")
async def start_task(request: Request, body: TaskSchedule, user: User = DependAuth) -> BaseResponse:
    """绑定可复核的调度主体并启用原生调度。

    :param request: 携带受托凭证的原生请求
    :param body: 任务与预期配置摘要
    :param user: 当前用户
    :return: 启用结果与最近触发时间
    """
    try:
        return SuccessResponse(
            data=await enable_task(
                user, body.task_id, body.expected_config_hash, await trusted_schedule_grant(request, user.id)
            )
        )
    except ToolError as exc:
        return tool_failure(exc)


@task_router.post("/task_stop", summary="停止已授权任务调度")
async def stop_schedule(body: TaskSchedule, user: User = DependAuth) -> BaseResponse:
    """复核配置并停止后续调度。

    :param body: 待停用任务与配置摘要
    :param user: 当前用户
    :return: 停用回执
    """
    try:
        return SuccessResponse(data=await stop_task(user, body.task_id, body.expected_config_hash))
    except ToolError as exc:
        return tool_failure(exc)
