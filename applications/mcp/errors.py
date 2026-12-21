"""对外暴露可定位的工具业务错误。"""

from typing import Any


class ToolError(Exception):
    """携带工具错误码、展示信息及结构化详情。"""

    def __init__(self, code: str, message: str, details: Any = None) -> None:
        """记录工具业务错误。

        :param code: 机器可读错误码
        :param message: 可展示信息
        :param details: 脱敏后的定位详情
        :return: 无
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
