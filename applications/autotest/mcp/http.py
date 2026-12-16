"""提供Streamable HTTP门面和浏览器附件交接。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from urllib.parse import urlsplit

from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.datastructures import Headers, UploadFile
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .context import platform_context, service_origin
from .errors import ToolError
from .integration_token import TOKEN_PREFIX, integration_grant
from .oauth import MCP_PATH, OAuthProvider, SCOPES, SECURE_PAGE, digest
from .server import Grant, grant, make_server
from .store import user_store

MAX_BODY = 4 * 1024 * 1024


class RequestBoundary:
    """校验公共来源并在解析前限制请求体积。"""

    def __init__(self, app: ASGIApp, origin: str) -> None:
        """配置公共来源。

        :param app: 下游应用
        :param origin: 可信来源
        :return: 无
        """
        self.app = app
        self.origin = origin

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """向后传递已校验的HTTP请求。

        :param scope: ASGI范围
        :param receive: 请求通道
        :param send: 响应通道
        :return: 无
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if (
            headers.get("host", "").lower() != urlsplit(self.origin).netloc.lower()
            or headers.get("origin", self.origin) != self.origin
        ):
            await Response(status_code=403)(scope, receive, send)
            return
        request = Request(scope, receive)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_BODY:
                await Response(status_code=413)(scope, receive, send)
                return
            body.extend(chunk)

        async def replay() -> dict:
            """交回一次已限量的请求体。

            :return: ASGI请求事件
            """
            nonlocal body
            if body is not None:
                data, body = bytes(body), None
                return {"type": "http.request", "body": data, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class ProtectedMCP:
    """校验统一MCP资源的访问凭证。"""

    def __init__(self, provider: OAuthProvider, manager: StreamableHTTPSessionManager) -> None:
        """绑定受众与传输管理器。

        :param provider: 授权提供方
        :param manager: SDK传输管理器
        :return: 无
        """
        self.provider = provider
        self.manager = manager

    async def authenticate(self, authorization: str, stack: AsyncExitStack) -> Grant | None:
        """校验平台白名单令牌或已有的MCP授权。

        :param authorization: 请求中的认证信息
        :param stack: 当前HTTP请求的资源管理器
        :return: 本次请求的委托或空值
        :raises ToolError: 无法访问平台鉴权服务

        单次调用，仅用于主干解耦，无复用意图
        """
        auth = authorization.split()
        if len(auth) != 2 or auth[0].lower() != "bearer":
            return None
        if auth[1].startswith(TOKEN_PREFIX):
            return await integration_grant(auth[1], self.provider.resource)
        if auth[1].count(".") == 2:
            # JWT形状仅用于分流，签名、当前令牌及有效期全部由平台校验。
            ctx = await stack.enter_async_context(platform_context(auth[1]))
            if ctx.delegated["kind"] != "whitelist":
                return None
            return Grant(auth[1], ctx.user_id, frozenset(SCOPES), context=ctx)
        key = digest(auth[1])
        row = await self.provider.store.get("oauth_access", key)
        if not row or row["resource"] != self.provider.resource:
            return None
        token = self.provider.cipher.decrypt(row["credential"].encode()).decode()
        return Grant(token, row["owner"], frozenset(row["scopes"]), row.get("task_key") or key)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """验证独立的资源令牌并交给官方SDK。

        :param scope: 请求范围
        :param receive: 请求通道
        :param send: 响应通道
        :return: 无
        """
        async with AsyncExitStack() as stack:
            try:
                identity = await self.authenticate(Headers(scope=scope).get("authorization", ""), stack)
            except ToolError as exc:
                if exc.code == "DEPENDENCY_UNAVAILABLE":
                    await Response(status_code=503)(scope, receive, send)
                    return
                identity = None
            if identity is None:
                metadata = self.provider.origin + "/.well-known/oauth-protected-resource" + MCP_PATH
                await Response(
                    status_code=401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{metadata}"'}
                )(scope, receive, send)
                return
            stack.callback(grant.reset, grant.set(identity))
            await self.manager.handle_request(scope, receive, send)


async def upload_page(request: Request) -> Response:
    """显示上传表单或把当前用户选择的附件交给会话。

    :param request: 浏览器请求
    :return: 表单或上传结果
    """
    from .imports import receive_upload

    if request.method == "GET":
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>上传测试脚本</title>'
            "<h1>上传测试脚本</h1><p>选择一份 Python 或 JMX 文件，可一并选择引用的 CSV。</p>"
            '<form method="post" enctype="multipart/form-data"><label>平台访问令牌 '
            '<input type="password" name="token" autocomplete="off" required></label>'
            '<label>脚本和依赖 <input type="file" name="file" multiple accept=".py,.jmx,.csv" required></label>'
            '<button type="submit">上传</button></form></html>',
            headers=SECURE_PAGE,
        )
    if not request.headers.get("origin"):
        return Response(status_code=403)
    try:
        async with request.form(max_files=8, max_fields=1) as form:
            async with platform_context(str(form.get("token", ""))) as ctx:
                files = [
                    (file.filename or "", await file.read())
                    for file in form.getlist("file")
                    if isinstance(file, UploadFile)
                ]
                result = await receive_upload(ctx, request.path_params["session_id"], files)
        return JSONResponse({"ok": True, "data": result}, headers=SECURE_PAGE)
    except ToolError as exc:
        return JSONResponse(
            {"ok": False, "error": {"code": exc.code, "message": exc.message}},
            status_code=400,
            headers=SECURE_PAGE,
        )


def create_app(*, shared_account: bool = False) -> ASGIApp:
    """构建独立运行的MCP网关。

    :param shared_account: 第三方客户端是否通过共享账号调用网关
    :return: 可供Uvicorn加载的应用
    """
    from configure import PROJECT_CONFIG
    from .mysql_store import gateway_database

    origin = service_origin(PROJECT_CONFIG.MCP_PUBLIC_URL)
    provider = OAuthProvider(
        origin, user_store(0), PROJECT_CONFIG.AUTH_SECRET_KEY, PROJECT_CONFIG.MCP_OAUTH_REDIRECT_URIS
    )
    registration = ClientRegistrationOptions(
        enabled=True, valid_scopes=sorted(SCOPES), default_scopes=sorted(SCOPES)
    )
    routes = create_auth_routes(
        provider,
        AnyHttpUrl(origin),
        client_registration_options=registration,
        revocation_options=RevocationOptions(enabled=True),
    )
    routes.extend(
        [
            Route("/consent/{ticket}", provider.consent, methods=["GET", "POST"]),
            Route("/yk/autotest/mcp/upload/{session_id}", upload_page, methods=["GET", "POST"]),
        ]
    )
    routes.extend(
        create_protected_resource_routes(
            AnyHttpUrl(provider.resource), [AnyHttpUrl(origin)], scopes_supported=sorted(SCOPES)
        )
    )
    manager = StreamableHTTPSessionManager(
        make_server("all", shared_account=shared_account),
        stateless=True,
        json_response=True,
        security_settings=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[urlsplit(origin).netloc],
            allowed_origins=[origin],
        ),
    )
    routes.append(Route(MCP_PATH, ProtectedMCP(provider, manager), methods=["GET", "POST", "DELETE"]))

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        """管理网关数据库和统一MCP传输的生命周期。

        :param app: 网关应用
        :return: 服务存活期
        """
        async with gateway_database(load_users=True), manager.run():
            yield

    return RequestBoundary(Starlette(routes=routes, lifespan=lifespan), origin)


# 共享部署仍由同一个OAuth网关执行授权，工号只补充个人来源。
create_shared_app = partial(create_app, shared_account=True)
