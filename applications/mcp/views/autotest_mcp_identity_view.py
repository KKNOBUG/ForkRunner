"""提供当前MCP调用者的身份和自动化权限。"""

from fastapi import APIRouter, Request

from applications.base.dependencies import DependRouterServices
from applications.base.services.router_crud import RouterCrud
from applications.user.models.user_model import User
from core.responses import BaseResponse, SuccessResponse
from enums import BuiltinRoleCode, UserType
from services import DependAuth
from services.dependency import load_request_roles

identity_router = APIRouter()


@identity_router.get("/get", summary="查询MCP调用身份")
async def get_identity(
    request: Request, user: User = DependAuth, router_crud: RouterCrud = DependRouterServices
) -> BaseResponse:
    """查询当前令牌对应的账号和自动化路由权限。

    :param request: 当前请求
    :param user: 已认证账号
    :param router_crud: 路由服务
    :return: 账号标识、用户名、令牌版本、白名单标记和自动化权限键
    """
    roles = await load_request_roles(request, user)
    keys = await router_crud.list_permission_keys(
        is_admin=user.is_superuser or BuiltinRoleCode.includes_admin(role.code for role in roles),
        role_ids=[role.id for role in roles],
    )
    return SuccessResponse(message="查询成功", data={
        "user_id": user.id,
        "username": user.username,
        "token_version": user.token_version,
        "whitelist": UserType.is_whitelist_user(user.user_type),
        "routes": [key for key in keys if "/yk/autotest/" in key],
    })
