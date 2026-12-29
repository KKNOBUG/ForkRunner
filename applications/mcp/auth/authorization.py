"""后台委托授权的白名单令牌校验。"""

import hashlib
import hmac

from applications.user.services.accept_user_service import AcceptUserService
from core.exceptions import NotFoundException
from services.dependency import _is_expired


async def token_matches(user_id: int, digest: str) -> bool:
    """核对后台委托绑定的白名单令牌是否仍然有效。

    :param user_id: 受托账号主键
    :param digest: 授权时的令牌摘要
    :return: 账号启用且当前令牌未过期并与授权一致时返回真
    """
    return await resolve_bound_token(user_id, digest) is not None


async def resolve_bound_token(user_id: int, digest: str) -> str | None:
    """按原授权摘要获取仍有效的白名单令牌。

    :param user_id: 受托账号主键
    :param digest: 授权时的令牌摘要
    :return: 仅供内部平台请求使用的当前令牌，失效或补发后返回空值
    """
    try:
        user, meta = await AcceptUserService._load_target(user_id=user_id)
    except NotFoundException:
        return None
    if user.state == 1 or user.is_superuser or not meta.token or _is_expired(meta.expire_time):
        return None
    if not hmac.compare_digest(hashlib.sha256(meta.token.encode()).hexdigest(), digest):
        return None
    return meta.token
