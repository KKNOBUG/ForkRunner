"""第三方接口及测试场景导入入口。"""

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from applications.autotest.dependencies import AutoTestServices, DependAutoTestServices
from applications.autotest.schemas.autotest_integration_schema import ImportReceipt, IntegrationImport
from applications.autotest.services.autotest_integration_service import IntegrationService
from applications.user.models.user_model import User
from core.exceptions import BaseExceptions, DataAlreadyExistsException, DataBaseStorageException, NoPermissionException
from core.responses import FailureResponse
from enums import UserType
from services import DataScope, DependAuth, DependTagScope


class ImportFailure(FailureResponse):
    """将平台失败响应映射为第三方约定的平铺回执。"""

    def render(self, content: dict[str, Any]) -> bytes:
        """输出零计数的失败回执。

        :param content: 平台响应内容
        :return: 回执字节串
        """
        return ImportReceipt(code="999999", message=content["data"]["reason"]).model_dump_json().encode()


class IntegrationRoute(APIRoute):
    """仅转换导入路由的校验和业务错误。"""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        """为导入请求绑定专用回执处理。

        :return: 请求处理函数
        """
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            """将导入失败转换为对外回执。

            :param request: 第三方请求
            :return: 导入回执
            """
            status = 422
            try:
                return await handler(request)
            except RequestValidationError as exc:
                error = exc.errors()[0]
                path = error["loc"]
                location = ".".join(map(str, path[1:] if path[:1] == ("body",) else path))
                reason = error["msg"].removeprefix("Value error, ") if error["type"] == "value_error" else "字段缺失或格式错误"
                message = f"导入失败, {location or '请求体'} {reason}"
            except HTTPException as exc:
                status = exc.status_code
                message = f"导入失败, {exc.detail}"
            except BaseExceptions as exc:
                if isinstance(exc, DataAlreadyExistsException):
                    status = 409
                elif isinstance(exc, NoPermissionException):
                    status = 403
                elif isinstance(exc, DataBaseStorageException):
                    status = 500
                message = exc.message if exc.message.startswith("暂时无法") else f"导入失败, {exc.message}"
            response = ImportFailure(data={"reason": message})
            response.status_code = status
            return response

        return handle


autotest_integration = APIRouter(route_class=IntegrationRoute)


@autotest_integration.post(
    "/v1/import", summary="导入第三方接口与测试场景", response_model=ImportReceipt,
    responses={status: {"model": ImportReceipt} for status in (403, 409, 422, 500)},
)
async def import_interface(
        payload: IntegrationImport, user: User = DependAuth, scope: DataScope = DependTagScope,
        services: AutoTestServices = DependAutoTestServices,
) -> ImportReceipt:
    """导入一个公共接口并按场景类型生成用户脚本。

    :param payload: 接口及场景
    :param user: 已验证令牌的用户
    :param scope: 用例数据权限
    :param services: 自动化服务
    :return: 导入回执
    :raises NoPermissionException: 调用账号不属于白名单
    """
    # AuthControl 已校验白名单账号、当前令牌、版本和有效期。
    if not UserType.is_whitelist_user(user.user_type):
        raise NoPermissionException(message="仅允许白名单用户导入")
    return await IntegrationService(services, scope).import_one(payload)
