"""提供脚本编排与静态导入的官方MCP协议服务。"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool
from tortoise.exceptions import BaseORMException

from .catalog import IMPORT_NAMES, TOOLS, catalog, tool_scope
from applications.mcp.services.platform_context import PlatformContext, platform_context
from .dispatch import dispatch
from applications.mcp.services.drafts.rules import redact
from applications.mcp.errors import ToolError
from applications.mcp.auth.oauth import SCOPES
from applications.mcp.auth.operator_identity import check_operator


@dataclass(frozen=True)
class Grant:
    token: str
    owner: int | None
    scopes: frozenset[str]
    grant_key: str | None = None
    context: PlatformContext | None = None


grant: ContextVar[Grant] = ContextVar("scriptrunner_mcp_grant")
ContextFactory = Callable[[str], AbstractAsyncContextManager[PlatformContext]]


def make_server(
    family: str, context_factory: ContextFactory = platform_context, *, shared_account: bool | None = None,
) -> Server:
    """为指定工具组注册MCP标准处理器。

    :param family: 工具组
    :param context_factory: 平台上下文工厂
    :param shared_account: 是否共用账号，未指定时按请求是否绑定授权用户判断
    :return: SDK服务端
    """
    groups = {"all": frozenset(TOOLS), "imports": IMPORT_NAMES, "scripts": frozenset(TOOLS) - IMPORT_NAMES}
    names = groups[family]
    server = Server(
        "ScriptRunner" if family == "all" else "ScriptRunner-" + family,
        version="1.0.0",
        instructions=(
            "用户用自然语言要求创建、生成、编排或复制脚本即要求保存正式脚本，无需询问是否保存。"
            "按自然语言生成受限Python字典表达式填入python_expression，数据库查询使用database并选择已有DB配置。"
            "prepare_script默认自动保存。只询问阻塞创建的必要信息，补齐后继续原草稿。"
            "收到published后直接用cases报告正式脚本ID，保留未验证提示，不再重复保存。"
            "提取范围默认选提取部分（SOME）。JSONPath用response_json，XPath用response_xml，仅明确要求整个返回数据时使用ALL。"
            "用户明确要求只预览或暂不保存时传draft_only=true。保存不代表执行授权。用户要求执行时先取得plan_id再提交。"
            "遇到EMPLOYEE_NO_REQUIRED先向用户询问本次工号，等待本人回答后用原request_id补传employee_no。"
            "不得推测工号或沿用其他会话的回答。工号由用户自报，不能用于登录或授权。"
            "所属应用和PASO（paso、appPaso）均指project，名称或标识可传paso，禁止把数字标识当成ID。只能选择已有应用，不得创建应用。"
            "用户说在某应用下创建脚本时，将该应用名或编码传给paso。未指定应用时用get_script_context(kind=projects)获取候选。"
            "选择应用时，遇到PROJECT_REQUIRED或question要展示prompt并等待用户回答。序号仅对应最近一次choices中的number，"
            "选定后仅传对应project_id并沿用原请求键。不得把序号当ID，或依据空结果断言应用不存在。"
            "步骤所属应用可与脚本不同，按步骤PASO查询其project_id。将用户指定的执行环境名传给env_name，保持报文业务字段原值。"
            "即使环境查询为空也要用完整地址创建草稿。按环境和地址唯一匹配直接使用，未指定环境或多项匹配时询问用户。"
            "用prepare_script的revise单独回复environment_answer。选择已有配置传question_id、env_id和config_mode。"
            "缺少配置时询问配置名称，用户明确确认后传question_id、env_name、config_name和confirm_create=true。"
            "JMX导入例外：用户未指定应用且能读取文件时，优先将唯一的初始变量paso或appPaso传给上传会话，禁止根据请求头切换应用。"
            "仅用户指定全脚本环境时给start_script_import传env_name。读取jmeter_environments，按origin汇总复用、待建及待选项。"
            "可用prepare_script的revise单独传jmeter_environment，env_name批量指定待选目标，origins限定地址，"
            "config_names按origin提供不含IP、端口和环境名的稳定服务名。不可推测未确定的目标。"
            "待建项不逐条调用创建接口，展示计划后随save_script一次确认发布。"
            "保存后可说明补齐的公共接口和脚本标签。"
            "导入与样例验证不发送业务请求。用原request_id重试相同写操作。"
            "ok=true只表示工具调用完成。建稿看data.state，导入、验证和执行看data.status。"
            "needs_input、partial、failed或blocked时读取issues、checks或message并说明原因，不能报告成功。"
            "unknown或RESULT_UNKNOWN时先查原回执，禁止换键重复提交。"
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
            if not auth.token:
                check_operator(name, arguments, required=True)
            async with (nullcontext(auth.context) if auth.context else context_factory(auth.token)) as ctx:
                if auth.owner is not None and ctx.user_id != auth.owner:
                    raise ToolError("UNAUTHENTICATED", "鉴权失败, 平台账号与授权不符")
                shared = auth.owner is None if shared_account is None else shared_account
                check_operator(name, arguments, required=shared or not ctx.username)
                if auth.grant_key:
                    ctx.delegated = {"kind": "oauth", "key": auth.grant_key}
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
        except (OSError, BaseORMException, ValueError, RuntimeError, KeyError, TypeError) as exc:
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


async def run_stdio(family: str, *, personal_account: bool = False) -> None:
    """以当前操作系统用户配置的委托凭证运行本地MCP服务。

    :param family: 工具组
    :param personal_account: 是否由单个用户独享平台凭证
    :return: 无
    """
    from configure import PROJECT_CONFIG
    from applications.mcp.storage.mysql_store import gateway_database

    server = make_server(family, shared_account=not personal_account)
    bound = grant.set(Grant(PROJECT_CONFIG.MCP_PLATFORM_TOKEN.get_secret_value(), None, frozenset(SCOPES)))
    try:
        async with gateway_database(), stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        grant.reset(bound)
