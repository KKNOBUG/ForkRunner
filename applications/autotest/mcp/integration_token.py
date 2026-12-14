"""管理部署端签发的长期MCP集成令牌。"""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets

from applications.base.schemas.token_schema import JWTPayload
from applications.user.services.user_crud import UserCrud
from configure import PROJECT_CONFIG
from services.password import create_access_token

from .context import service_origin
from .errors import ToolError
from .oauth import MCP_PATH, SCOPES
from .server import Grant
from .store import user_store

TOKEN_PREFIX = "sr_mcp_"
TOKEN_KIND = "integration"
INTERNAL_LIFETIME = timedelta(minutes=5)


def token_key(token: str) -> str:
    """计算可用于撤销和关联后台任务的令牌标识。

    :param token: 集成令牌
    :return: 当前部署的单向摘要
    """
    return hmac.new(
        PROJECT_CONFIG.AUTH_SECRET_KEY.encode(), b"mcp/integration/v1/" + token.encode(), hashlib.sha256
    ).hexdigest()


async def issue_token(owner: int, name: str, origin: str, scopes: set[str]) -> tuple[str, str]:
    """为已启用的平台账号签发仅限指定网关的集成令牌。

    :param owner: 账号主键
    :param name: 集成名称
    :param origin: 网关公开根地址
    :param scopes: 授予的工具权限
    :return: 撤销标识和仅在签发时返回的明文
    :raises ToolError: 账号不可用或权限范围无效
    """
    if not scopes or not scopes <= SCOPES:
        raise ToolError("INVALID_ARGUMENT", "签发失败, 请指定有效的MCP权限")
    user = await UserCrud().get_by_id(owner, on_error=False, state=0)
    if not user:
        raise ToolError("FORBIDDEN", "签发失败, 账号不存在或已停用")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    key = token_key(token)
    await user_store(0).put(TOKEN_KIND, key, {
        "id": key, "name": name, "owner": user.id, "username": user.username,
        "resource": service_origin(origin) + MCP_PATH, "scopes": sorted(scopes),
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    return key, token


async def revoke_token(key: str) -> bool:
    """撤销集成令牌及其关联的后台委托。

    :param key: 签发时返回的撤销标识
    :return: 是否找到并撤销令牌
    """
    return await user_store(0).take(TOKEN_KIND, key) is not None


async def integration_grant(token: str, resource: str) -> Grant | None:
    """核验集成令牌并为本次调用生成短期平台凭证。

    :param token: 外部集成令牌
    :param resource: 当前MCP资源地址
    :return: 本次请求的委托或空值
    """
    key = token_key(token)
    row = await user_store(0).get(TOKEN_KIND, key)
    if not row or row["resource"] != resource:
        return None
    user = await UserCrud().get_by_id(row["owner"], on_error=False, state=0, username=row["username"])
    if not user:
        return None
    # 外部令牌独立于个人登录会话，内部请求仍由平台按实时账号和角色校验。
    access = create_access_token(data=JWTPayload(
        user_id=user.id, username=user.username, state=user.state, is_superuser=False,
        token_version=user.token_version, exp=datetime.now(timezone.utc) + INTERNAL_LIFETIME,
    ))
    return Grant(access, user.id, frozenset(row["scopes"]), key, TOKEN_KIND)


async def integration_allows(key: str, owner: int, scope: str) -> bool:
    """后台执行前确认原集成令牌未撤销且拥有操作权限。

    :param key: 令牌标识
    :param owner: 委托账号主键
    :param scope: 当前操作权限
    :return: 是否允许继续
    """
    row = await user_store(0).get(TOKEN_KIND, key)
    return bool(row and row["owner"] == owner and scope in row["scopes"])
