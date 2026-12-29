"""脚本执行选项与提交接口。"""

from fastapi import APIRouter, Path, Query

from applications.script_execution.schemas.git_scan_schema import COMMIT_SHA_PATTERN
from applications.script_execution.schemas.script_execution_submission_schema import ScriptExecutionSubmission
from applications.script_execution.services.script_execution_submission_service import (
    get_script_submission_options, submit_script_execution,
)
from applications.user.models.user_model import User
from core.exceptions import NotFoundException, ParameterException
from core.responses import BaseResponse, FailureResponse, NotFoundResponse, ParameterResponse, SuccessResponse
from services import DependAuth

execution_submission = APIRouter()


@execution_submission.get("/script/{script_id}/execution-options_get", summary="查询 Python 脚本提交选项")
async def execution_options(
    script_id: int = Path(..., ge=1, le=2**63 - 1, description="已登记的脚本 ID"),
    current_user: User = DependAuth,
) -> BaseResponse:
    """查询脚本是否可提交，并返回当前用户上次填写的变量。

    :param script_id: 脚本主键
    :param current_user: 当前登录用户
    :return: 提交选项
    """
    try:
        options = await get_script_submission_options(script_id, current_user.id)
    except NotFoundException as error:
        response = NotFoundResponse(message=str(error.message))
    else:
        response = SuccessResponse(data=options)
    response.headers["Cache-Control"] = "no-store"
    return response


@execution_submission.post("/script/{script_id}/executions_execute", summary="提交 Python 脚本执行任务")
async def create_execution(
    submission: ScriptExecutionSubmission,
    script_id: int = Path(..., ge=1, le=2**63 - 1, description="已登记的脚本 ID"),
    current_user: User = DependAuth,
    expected_commit_sha: str | None = Query(
        None, pattern=COMMIT_SHA_PATTERN, description="执行前页面确认的分支提交号",
    ),
) -> BaseResponse:
    """提交脚本执行任务。

    :param submission: 脚本变量
    :param script_id: 脚本主键
    :param current_user: 当前登录用户
    :param expected_commit_sha: 页面确认的分支提交号
    :return: 执行记录 ID 和状态
    """
    try:
        record, dispatched = await submit_script_execution(
            script_id, current_user.id, submission.variables, expected_commit_sha=expected_commit_sha,
        )
    except NotFoundException as error:
        return NotFoundResponse(message=str(error.message))
    except ParameterException as error:
        return ParameterResponse(message=str(error.message))

    data = {"execution_id": record.id, "status": record.status.value}
    if not dispatched:
        return FailureResponse(message=record.error_message, data=data)
    return SuccessResponse(message="执行任务已提交", data=data)
