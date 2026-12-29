"""通过平台白名单令牌授权MCP客户端并签发限定资源的独立令牌。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import time
from html import escape
from pathlib import Path
from string import Template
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

from applications.mcp.route_policy import MCP_PATH
from applications.mcp.services.platform_context import bound_whitelist_context, whitelist_context
from applications.mcp.errors import ToolError
from applications.mcp.storage.store import Record, StateStore

DIFY_CALLBACK_PATH = "/console/api/mcp/oauth/callback"
BACKGROUND_SCOPES = {"scripts.execute", "tasks.schedule", "imports.write"}
GRANT_FIELDS = ("owner", "whitelist_digest", "resource", "scopes", "client_id")
ACCESS_SECONDS = 30 * 60
CONSENT_PAGE = Template(Path(__file__).with_name("consent.html").read_text(encoding="utf-8"))
SCOPE_LABELS = {
    "scripts.read": "查看脚本和应用",
    "scripts.write": "创建和编辑脚本",
    "scripts.execute": "执行脚本",
    "tasks.read": "查看任务",
    "tasks.write": "管理任务",
    "tasks.schedule": "调度任务",
    "imports.read": "查看导入记录",
    "imports.write": "上传和导入文件",
    "reports.read": "查看测试报告",
}
SCOPES = set(SCOPE_LABELS)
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


def consent_page(
    request: Request, pending: Record, params: AuthorizationParams, error: str = "", status: int = 200
) -> HTMLResponse:
    """渲染白名单授权表单并为本次提交签发防伪凭证。

    :param request: 授权请求
    :param pending: 客户端申请
    :param params: 已验证的授权参数
    :param error: 授权提示
    :param status: 响应状态码
    :return: 不缓存的授权页面
    """
    csrf = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    body = CONSENT_PAGE.substitute(
        nonce=nonce,
        family="ScriptRunner",
        client=escape(pending.get("client_name") or pending["client_id"]),
        callback=escape(str(params.redirect_uri)),
        resource=escape(params.resource),
        permissions="".join(
            f'<li title="{scope}">{SCOPE_LABELS[scope]}</li>' for scope in params.scopes
        ) or "<li>未申请权限</li>",
        csrf=csrf,
        error=escape(error),
    )
    headers = SECURE_PAGE.copy()
    # Chrome会对表单的303跳转再次执行form-action检查，仅允许已校验的回调来源。
    callback = urlsplit(str(params.redirect_uri))
    policy = headers["Content-Security-Policy"]
    if callback.scheme in {"http", "https"} and re.fullmatch(r"[a-zA-Z0-9.:\[\]_-]+", callback.netloc):
        policy = policy.replace("form-action 'self'", f"form-action 'self' {callback.scheme}://{callback.netloc}")
    headers["Content-Security-Policy"] = f"{policy}; style-src 'nonce-{nonce}'"
    # 同源表单需要保留Origin供网关校验，跨站回调仍不发送来源。
    headers["Referrer-Policy"] = "same-origin"
    reply = HTMLResponse(body, status, headers=headers)
    reply.set_cookie(
        "mcp_consent_" + request.path_params["ticket"], csrf, path=request.url.path,
        max_age=300, httponly=True, secure=params.resource.startswith("https:"), samesite="strict",
    )
    return reply


class OAuthProvider:
    """为官方SDK提供PKCE授权码和按资源隔离的授权状态。"""

    def __init__(self, origin: str, store: StateStore, secret: str) -> None:
        """配置本机授权地址和状态库。

        :param origin: MCP服务来源
        :param store: 服务保留命名空间
        :param secret: 部署的加密根密钥
        :return: 无
        """
        self.origin = origin
        self.resource = origin + MCP_PATH
        self.store = store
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
            if url.fragment or url.username or url.password or not loopback:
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
        # Dify 1.21省略resource，仅对已通过SDK回调校验的Dify路径绑定本网关唯一资源。
        if params.resource is None and (params.redirect_uri.path or "").endswith(DIFY_CALLBACK_PATH):
            params.resource = self.resource
        if params.resource != self.resource:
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
        """展示委托范围并通过白名单令牌核验授权人。

        :param request: 浏览器授权请求
        :return: 确认页面或客户端回调
        """
        ticket = request.path_params["ticket"]
        pending = await self.store.get("oauth_request", ticket)
        if not pending or pending["params"]["resource"] != self.resource:
            return HTMLResponse("授权请求已失效", 400, headers=SECURE_PAGE)
        params = AuthorizationParams.model_validate(pending["params"])
        cookie = "mcp_consent_" + ticket
        if request.method == "GET":
            return consent_page(request, pending, params)
        form = await request.form(max_fields=3, max_files=0)
        csrf = request.cookies.get(cookie, "")
        reason = None
        if not csrf:
            reason = "consent_csrf_cookie_missing"
        elif not secrets.compare_digest(csrf.encode(), str(form.get("csrf", "")).encode()):
            reason = "consent_csrf_mismatch"
        elif request.headers.get("origin") != self.origin:
            reason = "consent_origin_mismatch"
        if reason:
            logging.getLogger(__name__).warning("[MCP-403] reason=%s", reason)
            return HTMLResponse("授权请求来源无效", 403, headers=SECURE_PAGE)
        try:
            async with whitelist_context(str(form.get("token", "")).strip()) as ctx:
                identity = {"owner": ctx.user_id, "whitelist_digest": ctx.delegated["key"]}
        except ToolError as exc:
            if exc.code == "DEPENDENCY_UNAVAILABLE":
                return consent_page(request, pending, params, "暂时无法验证白名单令牌，请稍后重试", 503)
            return consent_page(request, pending, params, "授权失败, 请检查白名单令牌是否有效", 401)
        if not await self.store.take("oauth_request", ticket):
            return HTMLResponse("授权请求已使用", 400, headers=SECURE_PAGE)
        code = secrets.token_urlsafe(32)
        await self.store.put(
            "oauth_code",
            digest(code),
            {
                **params.model_dump(mode="json"),
                "client_id": pending["client_id"],
                **identity,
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
        if "whitelist_digest" not in row:
            raise TokenError("invalid_grant", "请使用白名单令牌重新授权")
        return await self._issue_tokens(row)

    async def _issue_tokens(self, grant: Record, previous_key: str | None = None) -> OAuthToken:
        """为仍有效的白名单委托签发短期访问凭证和一次性刷新凭证。

        :param grant: 绑定账号与资源的委托
        :param previous_key: 本次待核销的刷新凭证摘要
        :return: 访问凭证及随平台白名单令牌生效的轮换凭证
        :raises TokenError: 授权资源已变更、白名单令牌失效或凭证已使用
        """
        # 旧入口的授权码和刷新令牌不能换取统一入口的权限。
        if grant["resource"] != self.resource:
            raise TokenError("invalid_grant", "授权资源已变更，请重新授权")
        token = secrets.token_urlsafe(32)
        access_key = digest(token)
        access = await self._validated_binding(grant)
        # 先校验平台，再原子核销，避免并发刷新重复签发。
        if previous_key:
            if not await self.store.take("oauth_refresh", previous_key):
                raise TokenError("invalid_grant", "刷新令牌已失效")
            await self.store.take("oauth_access", grant["access_key"])
        refresh = secrets.token_urlsafe(32)
        # 后台导入和任务共用稳定委托，避免访问令牌轮换后丢失关联。
        if BACKGROUND_SCOPES.intersection(grant["scopes"]):
            binding_key = grant.get("binding_key", access_key)
            await self.store.put("oauth_grant", binding_key, access)
            access["binding_key"] = binding_key
        elif "binding_key" in grant:
            await self.store.take("oauth_grant", grant["binding_key"])
        refresh_key = digest(refresh)
        await self.store.put("oauth_refresh", refresh_key, {**access, "access_key": access_key})
        await self.store.put("oauth_access", access_key, {
            **access, "refresh_key": refresh_key, "expires_at": time.time() + ACCESS_SECONDS,
        })
        return OAuthToken(
            access_token=token, refresh_token=refresh, expires_in=ACCESS_SECONDS, scope=" ".join(grant["scopes"])
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        """读取用于撤销的资源访问令牌。

        :param token: 资源令牌
        :return: 授权信息
        """
        row = await self.store.get("oauth_access", digest(token))
        if not row:
            row = await self.store.get("oauth_grant", digest(token))
        if row:
            return AccessToken(
                token=token,
                client_id=row["client_id"],
                scopes=row["scopes"],
                resource=row["resource"],
                expires_at=int(row.get("expires_at", 0)),
            )
        return None

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        """读取属于当前客户端的有效刷新凭证。

        :param client: 客户端
        :param refresh_token: 刷新令牌
        :return: 刷新凭证或空值
        """
        row = await self.store.get("oauth_refresh", digest(refresh_token))
        if not row or "whitelist_digest" not in row or row["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=row["scopes"])

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        """核验平台身份并轮换限定资源的刷新令牌。

        :param client: 客户端
        :param refresh_token: 刷新令牌
        :param scopes: 本次申请的权限范围
        :return: 新的访问令牌和刷新令牌
        :raises TokenError: 委托失效或权限越界
        """
        key = digest(refresh_token.token)
        row = await self.store.get("oauth_refresh", key)
        if not row or "whitelist_digest" not in row or row["client_id"] != client.client_id:
            raise TokenError("invalid_grant", "刷新令牌已失效")
        if not set(scopes) <= set(row["scopes"]):
            raise TokenError("invalid_scope", "请求超出授权范围")
        return await self._issue_tokens({**row, "scopes": scopes}, key)

    async def _validated_binding(self, grant: Record) -> Record:
        """核验平台白名单令牌并提取可延续的授权信息。

        :param grant: 授权码或刷新凭证对应的记录
        :return: 账号、令牌摘要、目标资源、权限范围和客户端标识
        :raises TokenError: 白名单令牌失效或无法验证

        单次调用，仅用于主干解耦，无复用意图
        """
        try:
            async with bound_whitelist_context(grant):
                # 不继承授权码或旧版刷新凭证的截止时间，原令牌续签后即时生效。
                return {key: grant[key] for key in GRANT_FIELDS}
        except ToolError as exc:
            if exc.code == "DEPENDENCY_UNAVAILABLE":
                raise TokenError("invalid_grant", "暂时无法验证平台账号，请稍后重试") from exc
            raise TokenError("invalid_grant", "白名单令牌已失效，请重新授权") from exc

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """撤销当前令牌对及关联的任务委托。

        :param token: 待撤销的令牌
        :return: 无
        """
        access_key = digest(token.token)
        binding_key = access_key
        if isinstance(token, RefreshToken):
            row = await self.store.take("oauth_refresh", access_key)
            if not row:
                return
            access_key = row["access_key"]
            binding_key = row.get("binding_key", access_key)
        access = await self.store.take("oauth_access", access_key)
        if access and "refresh_key" in access:
            await self.store.take("oauth_refresh", access["refresh_key"])
        await self.store.take("oauth_grant", access.get("binding_key", binding_key) if access else binding_key)
