"""通过平台账号授权MCP客户端并签发限定资源的独立令牌。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from html import escape
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .context import platform_context
from .errors import ToolError
from .store import StateStore

SCOPES = {
    "scripts.read",
    "scripts.write",
    "scripts.execute",
    "tasks.read",
    "tasks.write",
    "tasks.schedule",
    "imports.read",
    "imports.write",
    "reports.read",
}
SECURE_PAGE = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
}


def digest(value: str) -> str:
    """计算不透明票据的存储键。

    :param value: 票据
    :return: 摘要
    """
    return hashlib.sha256(value.encode()).hexdigest()


class OAuthProvider:
    """为官方SDK提供PKCE授权码和按资源隔离的授权状态。"""

    def __init__(self, origin: str, store: StateStore, secret: str, redirects: list[str]) -> None:
        """配置可信发布地址、状态库及重定向范围。

        :param origin: MCP服务来源
        :param store: 服务保留命名空间
        :param secret: 部署的加密根密钥
        :param redirects: 允许的非回环回调地址
        :return: 无
        """
        self.origin = origin
        self.store = store
        self.redirects = frozenset(redirects)
        key = hmac.digest(secret.encode(), b"scriptrunner/mcp/credential-storage/v1", "sha256")
        self.cipher = Fernet(base64.urlsafe_b64encode(key))

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """按标识读取注册客户端。

        :param client_id: 客户端标识
        :return: 已注册元数据
        """
        row = await self.store.get("oauth_client", client_id)
        if row and row.get("client_secret"):
            row["client_secret"] = self.cipher.decrypt(row["client_secret"].encode()).decode()
        return OAuthClientInformationFull.model_validate(row) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """保存回调地址已准入的客户端。

        :param client_info: SDK生成的客户端
        :return: 无
        """
        for uri in client_info.redirect_uris or []:
            url = urlsplit(str(uri))
            loopback = url.hostname in {"localhost", "127.0.0.1", "::1"} and url.scheme in {"http", "https"}
            if url.fragment or url.username or url.password or not (loopback or str(uri) in self.redirects):
                raise RegistrationError("invalid_redirect_uri", "客户端回调地址未登记")
        row = client_info.model_dump(mode="json")
        if row.get("client_secret"):
            row["client_secret"] = self.cipher.encrypt(row["client_secret"].encode()).decode()
        await self.store.put("oauth_client", client_info.client_id, row)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """为当前授权请求开启用户确认页面。

        :param client: 已注册客户端
        :param params: SDK验证过的请求参数
        :return: 平台用户授权页面
        """
        if params.resource not in {self.origin + "/mcp/scripts", self.origin + "/mcp/imports"}:
            raise AuthorizeError("invalid_request", "请指定目标MCP资源")
        if params.scopes is None:
            params.scopes = (client.scope or "").split()
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge)
            or not set(params.scopes or []) <= SCOPES
        ):
            raise AuthorizeError("invalid_request", "授权范围或PKCE参数无效")
        ticket = await self.store.create(
            "oauth_request",
            {
                "params": params.model_dump(mode="json"),
                "client_id": client.client_id,
                "client_name": client.client_name,
                "expires_at": time.time() + 300,
            },
        )
        return f"{self.origin}/consent/{ticket}"

    async def consent(self, request: Request) -> Response:
        """展示委托范围并验证用户主动提交的平台令牌。

        :param request: 浏览器授权请求
        :return: 确认页面或客户端回调
        """
        ticket = request.path_params["ticket"]
        pending = await self.store.get("oauth_request", ticket)
        if not pending:
            return HTMLResponse("授权请求已失效", 400, headers=SECURE_PAGE)
        params = AuthorizationParams.model_validate(pending["params"])
        cookie = "mcp_consent_" + ticket
        if request.method == "GET":
            csrf = secrets.token_urlsafe(24)
            body = (
                f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>授权 ScriptRunner</title>'
                f"<h1>授权 ScriptRunner MCP</h1><p>客户端 {escape(pending.get('client_name') or pending['client_id'])}</p>"
                f"<p>回调地址 {escape(str(params.redirect_uri))}</p><p>目标 {escape(str(params.resource))}</p>"
                f'<p>权限 {escape(" ".join(params.scopes or []))}</p><form method="post">'
                f'<input type="hidden" name="csrf" value="{csrf}">'
                '<label>平台访问令牌 <input type="password" name="token" required autocomplete="off"></label>'
                '<button type="submit">同意授权</button></form></html>'
            )
            reply = HTMLResponse(body, headers=SECURE_PAGE)
            reply.set_cookie(
                cookie,
                csrf,
                path=request.url.path,
                max_age=300,
                httponly=True,
                secure=self.origin.startswith("https:"),
                samesite="strict",
            )
            return reply
        form = await request.form(max_fields=3, max_files=0)
        csrf = request.cookies.get(cookie, "")
        if (
            not csrf
            or not secrets.compare_digest(csrf, str(form.get("csrf", "")))
            or request.headers.get("origin") != self.origin
        ):
            return HTMLResponse("授权请求来源无效", 403, headers=SECURE_PAGE)
        token = str(form.get("token", ""))
        try:
            async with platform_context(token) as ctx:
                owner = ctx.user_id
        except ToolError:
            return HTMLResponse("授权失败，请核对平台令牌和平台连接", 401, headers=SECURE_PAGE)
        if not await self.store.take("oauth_request", ticket):
            return HTMLResponse("授权请求已使用", 400, headers=SECURE_PAGE)
        code = secrets.token_urlsafe(32)
        await self.store.put(
            "oauth_code",
            digest(code),
            {
                **params.model_dump(mode="json"),
                "client_id": pending["client_id"],
                "owner": owner,
                "credential": self.cipher.encrypt(token.encode()).decode(),
                "expires_at": time.time() + 90,
            },
        )
        dest = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)
        reply = RedirectResponse(dest, 303, headers=SECURE_PAGE)
        reply.delete_cookie(cookie, path=request.url.path)
        return reply

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        """读取绑定客户端的短期授权码。

        :param client: 请求客户端
        :param authorization_code: 授权码
        :return: 待验证PKCE的授权信息
        """
        row = await self.store.get("oauth_code", digest(authorization_code))
        if row and row["client_id"] == client.client_id:
            return AuthorizationCode(code=authorization_code, **row)
        return None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """核销通过PKCE检查的授权码并签发访问令牌。

        :param client: 已认证客户端
        :param authorization_code: 授权码
        :return: 限定目标与权限的访问令牌
        """
        row = await self.store.take("oauth_code", digest(authorization_code.code))
        if not row or row["client_id"] != client.client_id:
            raise TokenError("invalid_grant", "授权码已失效")
        token = secrets.token_urlsafe(32)
        if set(row["scopes"]) & {"scripts.execute", "tasks.schedule"}:
            await self.store.put(
                "task_grant",
                digest(token),
                {field: row[field] for field in ("owner", "resource", "scopes", "client_id")}
                | {"active": True},
            )
        await self.store.put("oauth_access", digest(token), {**row, "expires_at": time.time() + 1800})
        return OAuthToken(access_token=token, expires_in=1800, scope=" ".join(row["scopes"]))

    async def load_access_token(self, token: str) -> AccessToken | None:
        """读取用于撤销的资源访问令牌。

        :param token: 资源令牌
        :return: 授权信息
        """
        row = await self.store.get("oauth_access", digest(token))
        if not row:
            row = await self.store.get("task_grant", digest(token))
        if row:
            return AccessToken(
                token=token,
                client_id=row["client_id"],
                scopes=row["scopes"],
                resource=row["resource"],
                expires_at=int(row.get("expires_at", 0)),
            )
        return None

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> None:
        """查询本服务签发的刷新凭证。

        :param client: 客户端
        :param refresh_token: 刷新令牌
        :return: 空值，短期授权需要重新同意
        """
        return None

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        """处理缺少有效刷新凭证的请求。

        :param client: 客户端
        :param refresh_token: 刷新令牌
        :param scopes: 权限列表
        :return: 令牌结果
        :raises TokenError: 刷新凭证无效
        """
        raise TokenError("invalid_grant", "短期授权已结束，请重新授权")

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """立即撤销资源令牌。

        :param token: 待撤销的令牌
        :return: 无
        """
        await self.store.take("oauth_access", digest(token.token))
        await self.store.take("task_grant", digest(token.token))
