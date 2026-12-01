"""提供脚本编排与静态导入的官方MCP协议服务。"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool
from tortoise.exceptions import BaseORMException

from .catalog import IMPORT_NAMES, TOOLS, catalog, tool_scope
from .context import PlatformContext, platform_context
from .dispatch import dispatch
from .draft_rules import redact
from .errors import ToolError
from .oauth import SCOPES


@dataclass(frozen=True)
class Grant:
    token: str
    owner: int | None
    scopes: frozenset[str]
    grant_key: str | None = None


grant: ContextVar[Grant] = ContextVar("scriptrunner_mcp_grant")
ContextFactory = Callable[[str], AbstractAsyncContextManager[PlatformContext]]


def make_server(family: str, context_factory: ContextFactory = platform_context) -> Server:
    """为指定工具组注册MCP标准处理器。

    :param family: 工具组
    :param context_factory: 平台上下文工厂
    :return: SDK服务端
    """
    groups = {"all": frozenset(TOOLS), "imports": IMPORT_NAMES, "scripts": frozenset(TOOLS) - IMPORT_NAMES}
    names = groups[family]
    server = Server(
        "ScriptRunner-" + family,
        version="1.0.0",
        instructions=(
            "先查上下文再编排，使用中文解释预览。用户要求执行时先取得plan_id再提交。"
            "导入与样例验证不发送业务请求。用原request_id重试相同写操作。"
        ),
    )

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        """列出此门面支持的工具。

        :return: 工具协议列表
        """
        return catalog(names)

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
        """在当前请求的委托身份下调用工具。

        :param name: 工具名
        :param arguments: 工具参数
        :return: 结构化结果与文本结果
        """
        try:
            if name not in names:
                raise ToolError("NOT_FOUND", "调用失败, 当前门面未提供该工具")
            auth = grant.get()
            if tool_scope(name, arguments) not in auth.scopes:
                raise ToolError("FORBIDDEN", "调用失败, 客户端未获此操作的授权")
            async with context_factory(auth.token) as ctx:
                if auth.owner is not None and ctx.user_id != auth.owner:
                    raise ToolError("UNAUTHENTICATED", "鉴权失败, 平台账号与授权不符")
                ctx.delegated = (
                    {"kind": "oauth", "key": auth.grant_key} if auth.grant_key else {"kind": "platform"}
                )
                data = await dispatch(name, arguments, ctx)
            result = {"ok": True, "data": data}
        except ToolError as exc:
            result = {
                "ok": False,
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "retryable": exc.code in {"DEPENDENCY_UNAVAILABLE", "REQUEST_IN_PROGRESS"},
                    "details": redact(exc.details),
                },
            }
        except (OSError, sqlite3.Error, BaseORMException, ValueError, RuntimeError, KeyError, TypeError) as exc:
            logging.getLogger(__name__).error("MCP工具异常 tool=%s type=%s", name, type(exc).__name__)
            result = {
                "ok": False,
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "暂时无法处理脚本操作，请稍后重试",
                    "retryable": False,
                    "details": {},
                },
            }
        return CallToolResult(
            isError=not result["ok"],
            structuredContent=result,
            content=[
                TextContent(type="text", text=json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            ],
        )

    return server


async def run_stdio(family: str) -> None:
    """以当前操作系统用户配置的委托凭证运行本地MCP服务。

    :param family: 工具组
    :return: 无
    """
    from configure import PROJECT_CONFIG
    from .mysql_store import gateway_database

    server = make_server(family)
    bound = grant.set(Grant(PROJECT_CONFIG.MCP_PLATFORM_TOKEN.get_secret_value(), None, frozenset(SCOPES)))
    try:
        async with gateway_database(), stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        grant.reset(bound)
