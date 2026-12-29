"""MCP平台接口的业务错误响应。"""

from applications.mcp.errors import ToolError
from core.responses import FailureResponse


def tool_failure(error: ToolError) -> FailureResponse:
    """返回可由MCP适配层消费的受限业务错误。

    :param error: 已脱敏错误
    :return: 平台失败响应
    """
    return FailureResponse(
        message=error.message,
        data={"mcp_error": {"code": error.code, "message": error.message, "details": error.details}},
    )
