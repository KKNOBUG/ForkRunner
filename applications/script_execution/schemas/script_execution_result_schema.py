"""执行详情、终端日志和下载文件的响应模型"""

from pydantic import BaseModel
from .script_execution_history_schema import ScriptExecutionHistoryItem


class ExecutionFile(BaseModel):
    """产出文件信息"""

    file_id: str
    path: str
    size: int


class ExecutionDetail(ScriptExecutionHistoryItem):
    """执行详情：在历史摘要基础上补充分支、脚本、失败原因和产出文件"""

    branch_name: str
    script_name: str
    error_message: str | None
    files: list[ExecutionFile]


class LogPreview(BaseModel):
    """日志预览文本及是否截断"""

    text: str
    size: int
    truncated: bool


class ExecutionTerminal(BaseModel):
    """终端日志预览，包含失败原因、标准输出和错误输出"""

    error_message: str | None
    stdout: LogPreview | None
    stderr: LogPreview | None
