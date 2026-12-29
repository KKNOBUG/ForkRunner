"""使用平台当前账号执行经鉴权的数据访问。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import Any

import httpx

from applications.mcp.errors import ToolError
from applications.mcp.settings import GATEWAY_ORIGIN, LOOPBACK
from applications.mcp.route_policy import MCP_PATH, MCP_PREFIX, PUBLICATION_PATH, RUNTIME_PREFIX, UPLOAD_PREFIX
from applications.mcp.storage.store import StateStore, user_store

_ACCESS_ERRORS = {401: "UNAUTHENTICATED", 403: "FORBIDDEN", 404: "NOT_FOUND"}
IDENTITY_PATH = MCP_PATH + "identity/get"
PLATFORM_PREFIXES = ("/yk/autotest/", MCP_PATH)


class PlatformContext:
    """将实时用户身份、原生接口与私有状态关联。"""

    def __init__(self, client: httpx.AsyncClient) -> None:
        """构造单次工具调用上下文。

        :param client: 携带平台凭证的客户端
        :return: 无
        """
        self.client = client
        self.gateway_origin = GATEWAY_ORIGIN
        self.user_id: int
        self.username: str
        self.store: StateStore
        self.token_version: int | None = None
        self.routes: set[str] | None = None
        self.draft_bearer = False
        self.delegated = {"kind": "platform"}
        self.used_routes: set[tuple[str, str]] = set()
        self.used_projects: set[int] = set()
        self.used_objects: list[dict] = []

    async def api(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: Any = None,
        files: Any = None,
        data: Any = None,
    ) -> Any:
        """调用固定平台地址并检查统一业务状态。

        :param method: 请求方法
        :param path: 平台业务路由
        :param json: 请求JSON
        :param params: 查询参数
        :param files: 文件表单
        :param data: 表单数据
        :return: 成功响应中的data
        :raises ToolError: 平台拒绝操作或依赖不可用
        """
        if not path.startswith(PLATFORM_PREFIXES):
            raise ToolError("INVALID_ARGUMENT", "调用失败, 平台路由无效")
        if any(symbol in path for symbol in ("..", "//", "?", "#", "%", "\\")):
            raise ToolError("INVALID_ARGUMENT", "调用失败, 平台路由无效")
        try:
            from applications.mcp.auth.schedule_grants import signed_request

            headers = signed_request(method, path, json, getattr(self, "user_id", 0), self.delegated)
            response = await self.client.request(
                method, path, json=json, params=params, files=files, data=data, headers=headers
            )
        except httpx.RequestError as exc:
            raise ToolError("DEPENDENCY_UNAVAILABLE", "暂时无法访问平台服务，请稍后重试") from exc
        if response.status_code in _ACCESS_ERRORS:
            raise ToolError(_ACCESS_ERRORS[response.status_code], "访问失败, 记录不可见或当前授权不足")
        if not response.is_success:
            code = "INVALID_ARGUMENT" if response.status_code == 422 else "DEPENDENCY_UNAVAILABLE"
            raise ToolError(code, "平台调用失败, 请核对参数或服务状态", {"http_status": response.status_code})
        try:
            envelope = response.json()
        except ValueError as exc:
            raise ToolError("DEPENDENCY_UNAVAILABLE", "读取失败, 平台返回的数据格式无效") from exc
        if not isinstance(envelope, dict):
            raise ToolError("DEPENDENCY_UNAVAILABLE", "读取失败, 平台响应格式无效")
        if str(envelope.get("code")) != "000000" or envelope.get("status") != "success":
            code = str(envelope.get("code"))
            data = envelope.get("data")
            if path.startswith((MCP_PREFIX + RUNTIME_PREFIX + "/", PUBLICATION_PATH)) and isinstance(
                data, dict
            ):
                error = data.get("mcp_error")
                if (
                    isinstance(error, dict)
                    and isinstance(error.get("code"), str)
                    and isinstance(error.get("message"), str)
                ):
                    raise ToolError(error["code"], error["message"], error.get("details"))
            errors = {"400401": "UNAUTHENTICATED", "400403": "FORBIDDEN", "400404": "NOT_FOUND"}
            raise ToolError(
                errors.get(code, "VALIDATION_FAILED"), "操作失败, 平台未接受本次请求", {"platform_code": code}
            )
        # 身份查询仅验证凭证，不属于业务回执需要重验的角色权限。
        if path.startswith(PLATFORM_PREFIXES) and path != IDENTITY_PATH:
            self.used_routes.add((method.upper(), path))
            if method.upper() == "GET" and path.endswith("/get") and isinstance(params, dict):
                lookup = {"path": path, "params": params}
                if lookup not in self.used_objects:
                    self.used_objects.append(lookup)
        return envelope.get("data")

    async def check_project(self, project_id: int) -> None:
        """通过现有应用查询校验项目数据范围。

        :param project_id: 项目主键
        :return: 无
        """
        project = await self.api("GET", "/yk/autotest/project/get", params={"project_id": project_id})
        if not isinstance(project, dict) or project.get("project_id") != project_id:
            raise ToolError("NOT_FOUND", "查询失败, 应用不可见")
        self.used_projects.add(project_id)

    async def require_route(self, method: str, path: str) -> None:
        """核对当前账号对原生路由的访问权限。

        :param method: 请求方法
        :param path: 原生接口路径
        :return: 无
        """
        if self.routes is None:
            self.routes = set((await self.api("GET", IDENTITY_PATH))["routes"])
        if method.lower() + path not in self.routes:
            raise ToolError("FORBIDDEN", "访问失败, 当前账号缺少所需平台权限")
        self.used_routes.add((method.upper(), path))

    def upload_url(self, session_id: str) -> str:
        """生成当前上传会话的传输页面地址。

        :param session_id: 会话标识
        :return: 上传页面地址
        """
        return f"{self.gateway_origin}{UPLOAD_PREFIX}{session_id}"


async def recheck_access(ctx: PlatformContext, record: dict[str, Any]) -> None:
    """按当前权限重新校验生成回执时访问的资源。

    :param ctx: 当前用户上下文
    :param record: 含路由、项目与对象读取记录的回执或计划
    :return: 无
    :raises ToolError: 数据不可见或操作授权已撤销
    """
    for method, path in record.get("routes", []):
        await ctx.require_route(method, path)
    for project_id in record.get("project_ids", []):
        await ctx.check_project(project_id)
    for lookup in record.get("objects", []):
        await ctx.api("GET", lookup["path"], params=lookup["params"])


@asynccontextmanager
async def platform_context(token: str) -> AsyncIterator[PlatformContext]:
    """从平台验证账号并创建单次调用上下文。

    :param token: 用户委托的平台令牌
    :return: 有效账号的上下文
    """
    from configure import PROJECT_CONFIG

    if not token:
        raise ToolError("UNAUTHENTICATED", "鉴权失败, 请先配置平台访问令牌或完成白名单授权", {
            "stdio": "在 MCP 客户端的秘密环境变量 MCP_PLATFORM_TOKEN 中配置平台令牌后重启连接",
            "http": "在客户端配置普通用户或白名单账号的 Bearer 令牌，或使用白名单令牌完成OAuth授权",
        })
    if len(token) > 16384 or not token.isascii() or not token.isprintable():
        raise ToolError("UNAUTHENTICATED", "鉴权失败, 缺少有效的平台令牌")
    base = f"http://{LOOPBACK}:{PROJECT_CONFIG.SERVER_PORT}"
    async with httpx.AsyncClient(
        base_url=base,
        headers={"token": token},
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(180, connect=10),
    ) as client:
        ctx = PlatformContext(client)
        info = await ctx.api("GET", IDENTITY_PATH)
        if (
            not isinstance(info, dict) or type(info.get("user_id")) is not int or info["user_id"] <= 0
            or not isinstance(info.get("routes"), list) or not all(isinstance(key, str) for key in info["routes"])
            or type(info.get("whitelist")) is not bool or "token_version" not in info
            or not isinstance(info.get("username") or "", str)
        ):
            raise ToolError("IDENTITY_SERVICE_ERROR", "鉴权失败, 平台身份接口返回格式无效")
        ctx.user_id = info["user_id"]
        ctx.username = (info.get("username") or "").strip()
        ctx.token_version = info["token_version"]
        ctx.routes = set(info["routes"])
        ctx.draft_bearer = info.get("draft_bearer") is True
        if info["whitelist"]:
            # 后台任务只保存令牌摘要，续签同一令牌可继续执行，补发后须重新授权。
            ctx.delegated = {"kind": "whitelist", "key": sha256(token.encode()).hexdigest()}
        ctx.store = user_store(ctx.user_id)
        yield ctx


@asynccontextmanager
async def bearer_context(token: str) -> AsyncIterator[PlatformContext]:
    """验证网关直连令牌的白名单身份或普通用户建稿资格。

    :param token: 平台访问令牌
    :return: 当前请求的已验证上下文
    :raises ToolError: 账号不在直连范围
    """
    async with platform_context(token) as ctx:
        if ctx.delegated["kind"] != "whitelist" and not ctx.draft_bearer:
            raise ToolError("UNAUTHENTICATED", "授权失败, 请使用已授权的普通用户或白名单令牌")
        yield ctx


@asynccontextmanager
async def whitelist_context(token: str) -> AsyncIterator[PlatformContext]:
    """通过平台核验远程访问所需的白名单身份。

    :param token: 平台访问令牌
    :return: 仅在本次请求中有效的平台上下文
    :raises ToolError: 令牌无效或账号不属于白名单
    """
    async with platform_context(token) as ctx:
        if ctx.delegated["kind"] != "whitelist":
            raise ToolError("UNAUTHENTICATED", "授权失败, 请使用平台白名单令牌")
        yield ctx


@asynccontextmanager
async def bound_whitelist_context(binding: dict) -> AsyncIterator[PlatformContext]:
    """使用原授权绑定的白名单令牌建立平台上下文。

    :param binding: 包含账号和令牌摘要的授权记录
    :return: 经过平台实时鉴权的上下文
    :raises ToolError: 白名单委托已失效或账号不一致
    """
    from applications.mcp.auth.authorization import resolve_bound_token

    token = await resolve_bound_token(binding["owner"], binding["whitelist_digest"])
    if token is None:
        raise ToolError("UNAUTHENTICATED", "授权失败, 白名单令牌已失效")
    async with whitelist_context(token) as ctx:
        if ctx.user_id != binding["owner"]:
            raise ToolError("UNAUTHENTICATED", "授权失败, 平台账号与授权不符")
        yield ctx
