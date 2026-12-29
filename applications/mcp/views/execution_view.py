"""已保存脚本的预览和执行接口。"""

from fastapi import APIRouter

from applications.mcp.errors import ToolError
from applications.mcp.schemas.execution_schema import CasePreview, CaseSubmit
from applications.mcp.services.operations import execution
from applications.user.models.user_model import User
from core.responses import BaseResponse, SuccessResponse
from services import DependAuth
from .responses import tool_failure


step_router = APIRouter()


@step_router.post("/run_validate", summary="查询已保存脚本执行预览")
async def preview_case(body: CasePreview, user: User = DependAuth) -> BaseResponse:
    """查询已登记HTTP用例的精确目标。

    :param body: 用例和选定配置
    :param user: 当前用户
    :return: 用例定义摘要
    """
    try:
        item = await execution.snapshot(user, body.case_id, body.options, body.all_datasets)
        return SuccessResponse(data=item.preview)
    except ToolError as exc:
        return tool_failure(exc)


@step_router.post("/execute", summary="执行已授权脚本快照")
async def submit_case(body: CaseSubmit, user: User = DependAuth) -> BaseResponse:
    """复核并执行单次用例的授权快照。

    :param body: 确认的运行意图
    :param user: 当前用户
    :return: 真实报告回执
    """
    try:
        return SuccessResponse(data=await execution.submit_case(body, user))
    except ToolError as exc:
        return tool_failure(exc)
