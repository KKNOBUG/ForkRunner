"""为无法识别个人的MCP连接记录本次操作人自报的工号。"""

from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from .errors import ToolError


EmployeeNumber = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, max_length=64, pattern=r"^[^\W_][\w.-]*$")
]
EMPLOYEE_PROMPT = "当前连接无法识别实际操作人，请问你的工号是多少？工号仅用于记录本次脚本来源。"


class OperatorInput(BaseModel):
    """新建上传会话或独立草稿时可补充的来源信息。"""

    employee_no: EmployeeNumber | None = Field(
        default=None, description="仅在收到EMPLOYEE_NO_REQUIRED后填写用户亲自提供的工号，保留前导零"
    )

    def attribution(self) -> dict:
        """生成与平台鉴权身份分开保存的工号记录。

        :return: 用户自报的操作人信息或空字典
        """
        if not self.employee_no:
            return {}
        return {"operator": {"employee_no": self.employee_no, "source": "self_reported", "verified": False}}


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
