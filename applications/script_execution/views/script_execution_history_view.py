"""脚本执行历史接口。"""

from fastapi import APIRouter, Path, Query

from applications.script_execution.services.script_execution_history_service import list_script_execution_history
from applications.user.models.user_model import User
from core.exceptions import NotFoundException
from core.responses import BaseResponse, NotFoundResponse, SuccessResponse
from services import DependAuth

execution_history = APIRouter()


@execution_history.get("/script/{script_id}/executions_list", summary="查询当前用户的 Python 脚本执行历史")
async def script_executions(
    script_id: int = Path(..., ge=1, le=2**63 - 1, description="已登记的脚本 ID"),
    page: int = Query(1, ge=1, le=2**31 - 1, description="页码，从 1 开始"),
    page_size: int = Query(10, ge=1, le=100, description="每页记录数"),
    include_directory: bool = Query(False, description="同时返回当前脚本所在目录"),
    current_user: User = DependAuth,
) -> BaseResponse:
    """查询当前用户对指定脚本的执行历史。

    :param script_id: 脚本主键
    :param page: 页码，从 1 开始
    :param page_size: 每页记录数
    :param current_user: 当前登录用户
    :param include_directory: 是否在执行记录之外返回当前脚本目录，默认仅返回记录
    :return: 当前页执行记录和总数，按需附带脚本目录
    """
    try:
        records, total, directory = await list_script_execution_history(
            script_id, current_user.id, page, page_size, include_directory=include_directory,
        )
    except NotFoundException as error:
        response = NotFoundResponse(message=str(error.message))
    else:
        rows = [record.model_dump(mode="json") for record in records]
        data = {"records": rows, "directory": directory} if include_directory else rows
        response = SuccessResponse(data=data, total=total)
    response.headers["Cache-Control"] = "no-store"
    return response
