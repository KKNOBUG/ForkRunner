"""通过平台登录确认身份并为限期委托签发短期内部凭证。"""

import json
from datetime import datetime, timezone

import jwt
from cryptography.fernet import Fernet
from pydantic import ValidationError

from applications.base.schemas.token_schema import CredentialsSchema, JWTPayload
from configure import PROJECT_CONFIG
from services.password import create_access_token

from . import context
from .errors import ToolError


async def login_identity(username: str, password: str, cipher: Fernet) -> tuple[int, str]:
    """通过平台登录接口建立绑定原账号和令牌版本的加密委托。

    :param username: 平台账号
    :param password: 平台密码
    :param cipher: 网关凭证加密器
    :return: 用户标识和加密身份
    :raises ToolError: 登录失败或平台凭证无效
    """
    try:
        credentials = CredentialsSchema(username=username, password=password)
    except ValidationError as exc:
        raise ToolError("UNAUTHENTICATED", "登录失败, 请检查账号和密码") from exc
    base = context.service_origin(
        PROJECT_CONFIG.MCP_PLATFORM_URL or f"http://127.0.0.1:{PROJECT_CONFIG.SERVER_PORT}"
    )
    async with context.httpx.AsyncClient(
        base_url=base, follow_redirects=False, trust_env=False, timeout=context.httpx.Timeout(30, connect=10)
    ) as client:
        platform = context.PlatformContext(client)
        result = await platform.api("POST", "/yk/user/login", json=credentials.model_dump())
    try:
        claims = jwt.decode(
            result["access_token"], PROJECT_CONFIG.AUTH_SECRET_KEY,
            algorithms=[PROJECT_CONFIG.AUTH_JWT_ALGORITHM],
            options={"require": ["exp", "user_id", "token_version"]},
        )
        identity = JWTPayload.model_validate(claims)
    except (jwt.InvalidTokenError, ValidationError) as exc:
        raise ToolError("UNAUTHENTICATED", "登录失败, 平台凭证无效") from exc
    # 仅保存签名校验过的账号和原始版本，不保存密码、登录令牌或管理员权限快照。
    subject = identity.model_dump_json(include={"user_id", "username", "token_version"})
    return identity.user_id, cipher.encrypt(subject.encode()).decode()


def delegated_token(subject: str, cipher: Fernet, expires_at: float) -> str:
    """以首次登录的身份版本签发仅供网关调用平台的短期凭证。

    :param subject: 加密的授权身份
    :param cipher: 网关凭证加密器
    :param expires_at: 本次访问的截止时间
    :return: 仍须通过平台实时账号和权限检查的凭证
    """
    identity = json.loads(cipher.decrypt(subject.encode()))
    return create_access_token(data=JWTPayload(
        **identity, state=0, is_superuser=False, exp=datetime.fromtimestamp(expires_at, timezone.utc)
    ))
