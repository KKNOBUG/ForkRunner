"""脚本执行历史的列表项模型"""

from datetime import datetime
from pydantic import BaseModel
from applications.script_execution.models.script_execution_record_model import ScriptExecutionStatus


class ScriptExecutionHistoryItem(BaseModel):
    """一次脚本提交的执行历史摘要"""

    id: int
    commit_sha: str
    status: ScriptExecutionStatus
    created_time: datetime
    end_time: datetime | None


class ScriptExecutionHistoryRow(ScriptExecutionHistoryItem):
    """仅在本人执行历史中附带本次提交的原始参数，旧记录返回空值。"""

    variables: dict[str, str] | None
