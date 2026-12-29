"""定义MCP任务委托标识和脚本导入的异步任务元数据。"""

from enums import AutoTestTaskType

from . import IMPORT_TASK_NAME

DELEGATION = "mcp_schedule_v1"
MANAGED = "mcp_task_v1"

IMPORT_TASKS = {
    IMPORT_TASK_NAME: {
        "task_type": AutoTestTaskType.MCP_SCRIPT_IMPORT,
        "task_name": AutoTestTaskType.MCP_SCRIPT_IMPORT.value,
    },
}
