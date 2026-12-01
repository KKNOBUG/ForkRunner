"""脚本编排的事务发布入口。"""

import traceback

from fastapi import APIRouter, Request
from pydantic import ValidationError
from tortoise.exceptions import IntegrityError, OperationalError

from applications.autotest.dependencies import AutoTestServices, DependAutoTestServices
from applications.autotest.mcp.context import platform_context
from applications.autotest.mcp.draft_publisher import publish
from applications.autotest.mcp.draft_schema import Save
from applications.autotest.mcp.errors import ToolError
from configure import LOGGER
from core.responses import FailureResponse, SuccessResponse
from services import DataScope, DependTagScope

autotest_mcp_publication = APIRouter()


@autotest_mcp_publication.post("/create", summary="新增脚本编排发布", response_model=None)
async def create_publication(
    data: Save,
    request: Request,
    services: AutoTestServices = DependAutoTestServices,
    scope: DataScope = DependTagScope,
) -> SuccessResponse | FailureResponse:
    """发布当前用户确认的脚本草稿。

    :param data: 确认请求
    :param request: 已认证的平台请求
    :param services: 资源服务
    :param scope: 用例权限范围
    :return: 发布回执或已定位的失败
    """
    try:
        async with platform_context(request.headers.get("token", "")) as ctx:
            return SuccessResponse(data=await publish(ctx, data, services, scope))
    except ToolError as exc:
        return FailureResponse(
            message=exc.message,
            data={"mcp_error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )
    except ValidationError:
        return FailureResponse(message="新增失败, 编排步骤未通过校验")
    except (IntegrityError, OperationalError):
        LOGGER.error("新增脚本编排发布异常 draft_id={}\n{}", data.draft_id, traceback.format_exc())
        return FailureResponse(message="暂时无法新增脚本编排发布，请稍后重试")
