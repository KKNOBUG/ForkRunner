"""工具调用共用的操作人与项目选择参数。"""

from typing import Annotated, Any

from pydantic import BaseModel, Field, PositiveInt, StringConstraints, field_validator


EmployeeNumber = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, max_length=64, pattern=r"^[^\W_][\w.-]*$")
]
ProjectLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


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


class ProjectSelection(BaseModel):
    """选择已有应用，PASO和所属应用指向同一条项目记录。"""

    project_id: PositiveInt | None = Field(None, description="用户选择的已有应用 ID，不能猜测")
    project_name: ProjectLabel | None = Field(None, description="所属应用全名，与 PASO、ID 三选一")
    paso: ProjectLabel | None = Field(None, description="所属应用的 PASO 标识或全名，保留前导零")

    @field_validator("paso", "project_name", mode="before")
    @classmethod
    def blank_as_missing(cls, value: Any) -> Any:
        """将客户端提交的空白应用字段视为未提供。

        :param value: 原始标识或名称
        :return: 非空输入或空值
        """
        return None if isinstance(value, str) and not value.strip() else value
