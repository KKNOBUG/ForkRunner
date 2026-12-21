"""登记MCP脚本导入的异步中心任务元数据。"""

from enums import AutoTestTaskType
from . import IMPORT_TASK_NAME

IMPORT_TASKS = {
    IMPORT_TASK_NAME: {
        "task_type": AutoTestTaskType.MCP_SCRIPT_IMPORT,
        "task_name": AutoTestTaskType.MCP_SCRIPT_IMPORT.value,
    },
}
