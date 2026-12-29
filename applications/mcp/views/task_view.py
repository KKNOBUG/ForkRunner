"""受托任务和串联脚本的平台接口。"""

from fastapi import APIRouter, Request

from applications.mcp.auth.schedule_grants import trusted_schedule_grant
from applications.mcp.errors import ToolError
from applications.mcp.route_policy import TASK_RECEIPT
from applications.mcp.schemas.execution_schema import ChainPreview, ChainSubmit
from applications.mcp.schemas.task_schema import ManagedTask, TaskPreview, TaskReceipt, TaskSchedule, TaskSubmit
from applications.mcp.services.operations import chain, managed_task
from applications.mcp.services.operations.task import enable_task, stop_task
from applications.user.models.user_model import User
from core.responses import BaseResponse, SuccessResponse
from services import DependAuth
from .responses import tool_failure


task_router = APIRouter()


@task_router.post(TASK_RECEIPT, summary="查询受托任务创建回执")
async def created_task(body: TaskReceipt, user: User = DependAuth) -> BaseResponse:
    """核对创建计划与原生任务的持久关联。

    :param body: 已提交的任务计划
    :param user: 计划的发起人
    :return: 已创建的任务或空记录
    """
    try:
        return SuccessResponse(data=await managed_task.created_task(body, user))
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
        return SuccessResponse(data=await managed_task.create_managed_task(body, user))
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
        return SuccessResponse(data=(await chain.prepare_chain(user, body.chain_id, body.options)).preview)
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
        return SuccessResponse(data=await chain.submit_chain(body, user))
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
        return SuccessResponse(data=await managed_task.preview_task(body, user))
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
    try:
        return SuccessResponse(data=await managed_task.submit_task(request, body, user))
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
