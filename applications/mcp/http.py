"""提供Streamable HTTP门面和浏览器附件交接。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from ipaddress import AddressValueError, IPv4Address
from urllib.parse import urlsplit

import orjson
from mcp.server.auth.routes import TOKEN_PATH, create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.datastructures import Headers, UploadFile
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .services.autotest_jmeter_limits import JMX_MESSAGE_BYTES
from .context import bound_whitelist_context, platform_context, whitelist_context
from .errors import ToolError
from .oauth import MCP_PATH, OAuthProvider, SCOPES, SECURE_PAGE, digest
from .server import Grant, grant, make_server
from .settings import GATEWAY_ORIGIN, GATEWAY_PORT, LOOPBACK
from .store import user_store

MAX_BODY = 4 * 1024 * 1024
UPLOAD_PREFIX = "/yk/autotest/mcp/upload/"


def _gateway_origin(scope: Scope, headers: Headers) -> str | None:
    """按实际接收连接的本机地址核对请求来源及允许访问的路径。

    :param scope: 网关连接信息
    :param headers: 请求头
    :return: 可信网关根地址或空值

    单次调用，仅用于主干解耦，无复用意图
    """
    # Uvicorn以套接字的本地端点填充server，不采用客户端声明的转发地址。
    server = scope.get("server")
    if not server or server[1] != GATEWAY_PORT:
        return None
    try:
        address = IPv4Address(server[0])
    except AddressValueError:
        return None
    host = f"{address}:{GATEWAY_PORT}"
    origin = f"http://{host}"
    if address.is_unspecified or headers.getlist("host") != [host]:
        return None
    if headers.getlist("origin") not in ([], [origin]):
        return None
    if address.is_loopback:
        client = scope.get("client")
        if origin != GATEWAY_ORIGIN or not client or client[0] != LOOPBACK:
            return None
    elif scope["path"] != MCP_PATH and not scope["path"].startswith(UPLOAD_PREFIX):
        # OAuth发现、注册、授权和令牌管理只对本机提供。
        return None
    return origin


def _upload_call(body: bytearray) -> bool:
    """确认超过普通消息上限的请求只调用附件上传工具。

    :param body: 已限制大小的请求内容
    :return: 是否为单个上传操作
    """
    try:
        message = orjson.loads(body)
    except orjson.JSONDecodeError:
        return False
    if not isinstance(message, dict) or message.get("method") != "tools/call":
        return False
    params = message.get("params")
    return (isinstance(params, dict) and params.get("name") == "prepare_script_upload"
            and isinstance(params.get("arguments"), dict) and params["arguments"].get("action") == "upload")


class RequestBoundary:
    """校验公共来源并在解析前限制请求体积。"""

    def __init__(self, app: ASGIApp) -> None:
        """绑定网关路由应用。

        :param app: 下游应用
        :return: 无
        """
        self.app = app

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
        origin = _gateway_origin(scope, headers)
        if origin is None:
            await Response(status_code=403)(scope, receive, send)
            return
        request = Request(scope, receive)
        request.state.gateway_origin = origin
        post = scope["method"] == "POST"
        upload = post and scope["path"].startswith(UPLOAD_PREFIX)
        rpc = post and scope["path"] == MCP_PATH
        limit = JMX_MESSAGE_BYTES if upload or rpc else MAX_BODY
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                await Response(status_code=413)(scope, receive, send)
                return
            body.extend(chunk)
        if rpc and len(body) > MAX_BODY and not _upload_call(body):
            await Response(status_code=413)(scope, receive, send)
            return

        async def replay() -> dict:
            """交回一次已限量的请求体。

            :return: ASGI请求事件
            """
            nonlocal body
            if body is not None:
                data, body = bytes(body), None
                return {"type": "http.request", "body": data, "more_body": False}
            return await receive()

        # SDK 1.23的兑换及刷新回调不接收resource，显式指定时在交给SDK前校验。
        if scope["path"] == TOKEN_PATH and scope["method"] == "POST":
            buffered = body
            async with Request(scope, replay).form() as form:
                if any(resource != origin + MCP_PATH for resource in form.getlist("resource")):
                    await JSONResponse({"error": "invalid_target"}, status_code=400)(scope, receive, send)
                    return
            body = buffered
        await self.app(scope, replay, send)


class ProtectedMCP:
    """校验统一MCP资源的访问凭证。"""

    def __init__(self, provider: OAuthProvider, server: Server) -> None:
        """绑定本机授权提供方和工具服务。

        :param provider: 授权提供方
        :param server: MCP工具服务
        :return: 无
        """
        self.provider = provider
        self.server = server

    async def authenticate(self, request: Request, stack: AsyncExitStack) -> Grant | None:
        """校验平台白名单令牌或已有的MCP授权。

        :param request: 通过来源校验的请求
        :param stack: 当前HTTP请求的资源管理器
        :return: 本次请求的委托或空值
        :raises ToolError: 无法访问平台鉴权服务

        单次调用，仅用于主干解耦，无复用意图
        """
        credentials = request.headers.getlist("authorization")
        if len(credentials) != 1:
            return None
        auth = credentials[0].split()
        if len(auth) != 2 or auth[0].lower() != "bearer":
            return None
        token = auth[1]
        if token.count(".") == 2:
            # JWT形状仅用于分流，签名和白名单身份由平台核验。
            ctx = await stack.enter_async_context(whitelist_context(token))
            ctx.gateway_origin = request.state.gateway_origin
            return Grant(token, ctx.user_id, frozenset(SCOPES), context=ctx)
        if request.state.gateway_origin != self.provider.origin:
            return None
        row = await self.provider.store.get("oauth_access", digest(token))
        if not row or row["resource"] != self.provider.resource or "whitelist_digest" not in row:
            return None
        ctx = await stack.enter_async_context(bound_whitelist_context(row))
        return Grant(token, ctx.user_id, frozenset(row["scopes"]), row.get("binding_key"), context=ctx)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """验证独立的资源令牌并交给官方SDK。

        :param scope: 请求范围
        :param receive: 请求通道
        :param send: 响应通道
        :return: 无
        """
        request = Request(scope)
        origin = request.state.gateway_origin
        async with AsyncExitStack() as stack:
            try:
                identity = await self.authenticate(request, stack)
            except ToolError as exc:
                if exc.code == "DEPENDENCY_UNAVAILABLE":
                    await Response(status_code=503)(scope, receive, send)
                    return
                identity = None
            if identity is None:
                challenge = "Bearer"
                if origin == self.provider.origin:
                    metadata = origin + "/.well-known/oauth-protected-resource" + MCP_PATH
                    challenge = f'Bearer resource_metadata="{metadata}"'
                await Response(status_code=401, headers={"WWW-Authenticate": challenge})(scope, receive, send)
                return
            stack.callback(grant.reset, grant.set(identity))
            # 每个无状态请求仅允许本次连接的地址，避免并发访问不同网卡时共享或覆盖白名单。
            manager = StreamableHTTPSessionManager(
                self.server,
                stateless=True,
                json_response=True,
                security_settings=TransportSecuritySettings(
                    enable_dns_rebinding_protection=True,
                    allowed_hosts=[urlsplit(origin).netloc],
                    allowed_origins=[origin],
                ),
            )
            async with manager.run():
                await manager.handle_request(scope, receive, send)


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
            authenticate = platform_context if request.state.gateway_origin == GATEWAY_ORIGIN else whitelist_context
            async with authenticate(str(form.get("token", ""))) as ctx:
                ctx.gateway_origin = request.state.gateway_origin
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

    origin = GATEWAY_ORIGIN
    provider = OAuthProvider(origin, user_store(0), PROJECT_CONFIG.AUTH_SECRET_KEY)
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
            Route(UPLOAD_PREFIX + "{session_id}", upload_page, methods=["GET", "POST"]),
        ]
    )
    routes.extend(
        create_protected_resource_routes(
            AnyHttpUrl(provider.resource), [AnyHttpUrl(origin)], scopes_supported=sorted(SCOPES)
        )
    )
    server = make_server("all", shared_account=shared_account)
    routes.append(Route(MCP_PATH, ProtectedMCP(provider, server), methods=["GET", "POST", "DELETE"]))

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        """管理网关数据库的生命周期。

        :param app: 网关应用
        :return: 服务存活期
        """
        async with gateway_database(load_users=True):
            yield

    return RequestBoundary(Starlette(routes=routes, lifespan=lifespan))


# 共享部署仍由同一个OAuth网关执行授权，工号只补充个人来源。
create_shared_app = partial(create_app, shared_account=True)
