"""将校验后的MCP请求分发到业务服务。"""

from functools import partial
from typing import Any

from pydantic import BaseModel

from applications.mcp.services.drafts.auto_publish import save_ready_script
from applications.mcp.services.platform_context import PlatformContext
from .catalog import IMPORT_NAMES
from .receipts import with_receipt
from .validation import validate_request


async def _invoke(name: str, model: BaseModel, args: dict, ctx: PlatformContext) -> dict:
    """将通过校验的调用交给对应业务入口。

    :param name: 工具名称
    :param model: 按动作校验后的业务模型
    :param args: 规范化的协议参数
    :param ctx: 当前用户上下文
    :return: 业务结果
    """
    if name in IMPORT_NAMES:
        from applications.mcp.services.imports.handler import handle
    elif name in {"prepare_script", "verify_script_samples", "save_script"}:
        from applications.mcp.services.drafts.handler import handle
    else:
        from applications.mcp.services.operations.handler import handle
        return await handle(name, args, ctx)
    return await handle(name, model, ctx)


async def dispatch(name: str, arguments: dict[str, Any], ctx: PlatformContext) -> dict:
    """执行工具并在自然语言脚本补齐信息后直接保存正式版本。

    :param name: 工具名称
    :param arguments: 客户端参数
    :param ctx: 当前授权上下文
    :return: 工具结果或带正式脚本标识的发布结果
    :raises ToolError: 工具调用或正式保存失败
    """
    result = await _dispatch_with_receipt(name, arguments, ctx)
    if name == "prepare_script":
        return await save_ready_script(ctx, result, _dispatch_with_receipt)
    if name == "verify_script_samples" and "preview" in result:
        result["preview"] = await save_ready_script(ctx, result["preview"], _dispatch_with_receipt)
    return result


async def _dispatch_with_receipt(name: str, arguments: dict[str, Any], ctx: PlatformContext) -> dict:
    """按用户和请求键执行工具并登记结果。

    :param name: 已公开的工具名
    :param arguments: 客户端参数
    :param ctx: 已鉴权的平台上下文
    :return: 脱敏业务结果
    :raises ToolError: 参数不正确或请求键冲突
    """
    model, args = await validate_request(name, arguments, ctx)
    return await with_receipt(name, args, ctx, partial(_invoke, name, model, args, ctx))
