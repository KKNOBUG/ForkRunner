"""将用户选中的既有调试响应交给同账号的脚本草稿。"""

from fastapi import APIRouter, Request

from applications.autotest.dependencies import AutoTestServices, DependAutoTestServices
from applications.mcp.route_policy import CAPTURE_CREATE
from applications.mcp.schemas.capture_schema import CaptureInput
from applications.mcp.services.drafts.capture import save_capture
from core.exceptions import ParameterException
from core.responses import BaseResponse, FailureResponse, SuccessResponse
from services import DataScope, DependTagScope


capture_router = APIRouter()


@capture_router.post(CAPTURE_CREATE, summary="新增脚本响应样例", response_model=None)
async def create_capture(
    body: CaptureInput,
    request: Request,
    services: AutoTestServices = DependAutoTestServices,
    scope: DataScope = DependTagScope,
) -> BaseResponse:
    """将选中响应保存为当前账号可引用的短期样例。

    :param body: 页面选择的响应
    :param request: 已认证请求
    :param services: 自动化资源服务
    :param scope: 资源数据范围
    :return: 样例引用和时效
    """
    try:
        sample = await save_capture(body, int(request.state.current_user.id), services, scope)
    except ParameterException as exc:
        return FailureResponse(message=exc.message)
    return SuccessResponse(message="新增成功", data=sample)
