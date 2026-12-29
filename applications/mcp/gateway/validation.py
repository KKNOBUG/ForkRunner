"""校验工具动作并归一化回执使用的应用标识。"""

from typing import Any

from pydantic import BaseModel, ValidationError

from applications.mcp.errors import ToolError, validation_failure
from applications.mcp.schemas.common_schema import ProjectSelection
from applications.mcp.services.platform_context import PlatformContext
from applications.mcp.services.project_selection import select_project
from .catalog import ACTION_MODELS, ADAPTERS


async def validate_request(name: str, arguments: dict[str, Any], ctx: PlatformContext) -> tuple[BaseModel, dict]:
    """按工具动作生成业务模型和用于签名的规范参数。

    :param name: 已公开的工具名
    :param arguments: 原始工具参数
    :param ctx: 已授权的平台上下文
    :return: 通过校验的模型及保留显式空值的协议参数
    :raises ToolError: 动作无效、字段不合法或需要选择应用

    单次调用，仅用于主干解耦，无复用意图
    """
    try:
        if name in ACTION_MODELS:
            models = ACTION_MODELS[name]
            action = arguments.get("action", "create" if name == "prepare_script" else None)
            if not isinstance(action, str) or action not in models:
                hint = "请选择以下动作之一 " + "、".join(models)
                raise ToolError("INVALID_ARGUMENT", "调用失败, 参数action无效, " + hint, [
                    {"path": ["action"], "reason": "literal_error", "hint": hint},
                ])
            parsed = models[action].model_validate(arguments)
        else:
            parsed = ADAPTERS[name].validate_python(arguments)
    except ValidationError as exc:
        raise validation_failure(exc) from exc
    # 在登记回执前追问，用户补齐应用后可沿用原请求键，别名统一归一到已有ID。
    if isinstance(parsed, ProjectSelection) and (
        name != "get_script_context" or parsed.project_name or parsed.paso
    ):
        parsed.project_id = await select_project(parsed, ctx)
        parsed.project_name = parsed.paso = None
        return parsed, parsed.model_dump(
            mode="json", by_alias=True, exclude_unset=True, exclude={"project_name", "paso"}
        )
    return parsed, parsed.model_dump(mode="json", by_alias=True, exclude_unset=True)
