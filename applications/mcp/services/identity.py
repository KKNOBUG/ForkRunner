"""查询当前账号的自动化权限。"""

from applications.base.models.role_model import Role
from applications.base.services.router_crud import RouterCrud
from applications.user.models.user_model import User
from enums import BuiltinRoleCode, UserType
from applications.mcp.route_policy import IMPORT_PERMISSION, MCP_PATH, PUBLICATION_PATH

DRAFT_ROUTES = {"post" + path for path in (PUBLICATION_PATH, IMPORT_PERMISSION)}


async def automation_identity(user: User, roles: list[Role], router_crud: RouterCrud) -> dict:
    """按账号与角色汇总自动化身份和路由权限。

    :param user: 已认证账号
    :param roles: 当前账号角色
    :param router_crud: 路由服务
    :return: 账号标识、用户名、令牌版本、建稿授权、白名单标记和自动化权限键
    """
    role_codes = {role.code for role in roles}
    is_admin = user.is_superuser or BuiltinRoleCode.includes_admin(role_codes)
    keys = await router_crud.list_permission_keys(
        is_admin=is_admin,
        role_ids=[role.id for role in roles],
    )
    return {
        "user_id": user.id,
        "username": user.username,
        "token_version": user.token_version,
        "draft_bearer": (
            user.user_type == UserType.NORMAL.value and not is_admin
            and BuiltinRoleCode.USER.value in role_codes and not DRAFT_ROUTES.isdisjoint(keys)
        ),
        "whitelist": UserType.is_whitelist_user(user.user_type),
        "routes": [key for key in keys if "/yk/autotest/" in key or MCP_PATH in key],
    }
