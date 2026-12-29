"""为无法识别个人的MCP连接记录本次操作人自报的工号。"""

from applications.mcp.errors import ToolError


EMPLOYEE_PROMPT = "当前连接无法识别实际操作人，请问你的工号是多少？工号仅用于记录本次脚本来源。"


def check_operator(name: str, arguments: dict, required: bool) -> None:
    """在申请请求键和创建资源之前确认是否需要追问工号。

    :param name: 工具名
    :param arguments: 本次工具调用参数
    :param required: 当前连接无法确定个人身份
    :return: 无
    :raises ToolError: 缺少工号或试图为已识别的个人指定工号
    """
    opening = name == "prepare_script_upload" and arguments.get("action") == "open"
    creating = name == "prepare_script" and arguments.get("action", "create") in ("create", "copy_case")
    if not (opening or creating):
        return
    number = arguments.get("employee_no")
    if required and (number is None or isinstance(number, str) and not number.strip()):
        raise ToolError("EMPLOYEE_NO_REQUIRED", EMPLOYEE_PROMPT, {
            "field": "employee_no", "prompt": EMPLOYEE_PROMPT,
            "next_action": "请向用户询问工号，收到回答后保留原参数和request_id，补充employee_no再次提交。",
        })
    if not required and number is not None:
        raise ToolError("INVALID_ARGUMENT", "操作失败, 当前连接已识别个人账号，无需填写工号")
