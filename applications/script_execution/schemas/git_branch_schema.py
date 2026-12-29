"""Git分支登记、刷新、脚本列表和收藏的请求/响应模型"""

from datetime import datetime
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from tortoise.timezone import is_naive, make_aware

from applications.script_execution.models.script_execution_record_model import ScriptExecutionStatus
from applications.script_execution.schemas.git_scan_schema import APPLICATION_CODE, GitScanRequest

# 分支登记、依赖安装和任务投递共用这份版本列表
PythonVersion = Literal["3.8", "3.10", "3.11", "3.12", "3.13"]
SUPPORTED_PYTHON_VERSIONS = frozenset(get_args(PythonVersion))


class GitBranchCreateRequest(GitScanRequest):
    """登记分支请求：分支名和该分支使用的Python版本"""

    python_version: PythonVersion = Field(..., description="分支脚本运行所用的Python版本")


class GitBranchRefreshResult(BaseModel):
    """分支刷新结果，区分已确认的历史分支和普通刷新失败。"""

    branch_id: int
    branch_name: str
    python_version: str
    head_sha: str | None
    last_update_time: datetime
    update_status: str
    is_history: bool
    error_message: str | None = None


class GitScriptLatestExecution(BaseModel):
    """脚本最近一次执行的状态与时间"""

    status: ScriptExecutionStatus
    created_time: datetime
    end_time: datetime | None

    @field_validator("created_time", "end_time")
    @classmethod
    def add_database_timezone(cls, value: datetime | None) -> datetime | None:
        """
        为数据库返回的无时区时间补上时区
        :param value: 数据库中的时间值，可为空
        :return: 补上时区后的时间；已有或为空时原样返回
        """
        return make_aware(value) if value is not None and is_naive(value) else value


class GitScriptTag(BaseModel):
    """脚本列表用标签名称展示，用平台标签 ID 回显已选项。"""

    tag_id: int
    tag_name: str


class GitRegisteredScript(BaseModel):
    """列表中的脚本及可选的标签和执行摘要，脚本或所属分支失效时标为历史脚本。"""

    script_id: int
    script_name: str
    owner_user: str
    is_history: bool
    script_tags: list[GitScriptTag] = Field(default_factory=list)
    latest_execution: GitScriptLatestExecution | None = None


class GitRegisteredBranch(BaseModel):
    """已登记分支的历史状态和未手动隐藏的脚本，按需附带匹配的应用。"""

    branch_id: int
    branch_name: str
    is_history: bool
    project_id: int | None = None
    project_name: str | None = None
    python_version: str
    head_sha: str | None
    update_status: str | None
    scripts: list[GitRegisteredScript] = Field(default_factory=list)


class GitBranchFavoriteUpdate(BaseModel):
    """收藏状态更新请求"""

    model_config = ConfigDict(extra="forbid")
    favorite: StrictBool


class GitApplicationFavoriteUpdate(GitBranchFavoriteUpdate):
    """应用收藏更新请求，包含应用编号和收藏状态"""

    app_code: str = Field(max_length=255, pattern=rf"^{APPLICATION_CODE}$")
