"""对外暴露可定位的工具业务错误。"""

from typing import Any

from pydantic import ValidationError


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


class FieldProblem(ValueError):
    """为模型级校验附加可公开的字段和修正建议。"""

    def __init__(self, field: str, reason: str, hint: str) -> None:
        """记录由校验规则提供的固定诊断。

        :param field: 模型内的字段名
        :param reason: 机器可读的原因
        :param hint: 不含原始输入的提示
        :return: 无
        """
        super().__init__(hint)
        self.field = field
        self.reason = reason
        self.hint = hint


_VALIDATION_HINTS = {
    "missing": "缺少必填字段",
    "extra_forbidden": "请移除不支持的字段",
    "literal_error": "请从字段允许的选项中选择一个值",
    "int_type": "请填写整数",
    "string_type": "请填写文本",
    "list_type": "请提供数组",
    "string_too_short": "请补充字段内容",
    "string_too_long": "请缩短字段内容",
}


def validation_failure(exc: ValidationError, prefix: str | None = None) -> ToolError:
    """将参数校验错误转换为不回显输入值或内部异常的字段诊断。

    :param exc: 模型校验错误
    :param prefix: 嵌套对象对应的外层参数名
    :return: 含第一条修正建议和最多三十条诊断的工具错误
    """
    details = []
    for error in exc.errors(include_input=False, include_url=False)[:30]:
        path = ([prefix] if prefix else []) + list(error["loc"])
        reason = error["type"]
        hint = _VALIDATION_HINTS.get(reason, "请核对字段格式和取值范围")
        problem = error.get("ctx", {}).get("error")
        if isinstance(problem, FieldProblem):
            path.append(problem.field)
            reason, hint = problem.reason, problem.hint
        details.append({"path": path, "reason": reason, "hint": hint})
    first = details[0]
    location = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in first["path"])
    message = f"调用失败, 参数{location.lstrip('.') or '输入'}无效, {first['hint']}"
    return ToolError("INVALID_ARGUMENT", message, details)
