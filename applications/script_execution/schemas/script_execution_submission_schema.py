"""脚本执行提交的请求模型与任务快照模型"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from applications.script_execution.schemas.git_branch_schema import PythonVersion
from applications.script_execution.schemas.git_scan_schema import COMMIT_SHA_PATTERN, OWNER_PATTERN, matches_import_name

VariableName = Annotated[StrictStr, Field(min_length=1, max_length=128)]
VariableValue = Annotated[StrictStr, Field(max_length=4096)]


class ScriptExecutionSubmission(BaseModel):
    """脚本执行变量：变量名和值都按字符串保存"""

    model_config = ConfigDict(extra="forbid")

    variables: dict[VariableName, VariableValue] = Field(max_length=32, repr=False)

    @field_validator("variables")
    @classmethod
    def validate_variables(cls, variables: dict[str, str]) -> dict[str, str]:
        """校验变量中必须包含env，且变量名不能有首尾空白

        :param variables: 用户填写的变量映射
        :return: 原始变量映射
        :raises ValueError: 缺少env或变量名含首尾空白
        """
        if not variables.get("env", "").strip():
            raise ValueError("请填写 env")
        if any(name != name.strip() for name in variables):
            raise ValueError("变量名不能包含首尾空白")
        return variables


class ScriptExecutionTask(ScriptExecutionSubmission):
    """提交时记录脚本身份、Git提交和分支的Python版本，供Worker核对并选择执行环境"""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    execution_id: int = Field(gt=0, lt=2**63)
    branch_id: int = Field(gt=0, lt=2**63)
    branch_name: str = Field(max_length=255)
    script_name: str = Field(max_length=255, pattern=r"^[^/\\\x00-\x1f\x7f]+\.py$")
    owner_user: str = Field(max_length=16, pattern=OWNER_PATTERN)
    commit_sha: str = Field(pattern=COMMIT_SHA_PATTERN)
    python_version: PythonVersion

    @field_validator("branch_name")
    @classmethod
    def validate_branch(cls, value: str) -> str:
        """
        校验任务快照中的分支名
        :param value: 分支名
        :return: 合法的原始分支名
        :raises ValueError: 分支名不符合导入规则
        """
        if not matches_import_name(value):
            raise ValueError("分支名不合法")
        return value
