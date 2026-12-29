"""识别由MCP委托的任务及其调度时刻。"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from applications.autotest.models.autotest_task_model import AutoTestTaskModel
from applications.autotest.services.autotest_task_schedule import TaskSchedule
from enums import AutoTestReportType

from .contract import DELEGATION, MANAGED


def delegated_executor(
    task: AutoTestTaskModel, actor: str | None, scheduled_for: str | None, request: dict | None
) -> Callable[..., Awaitable[dict]] | None:
    """为受托任务选择按授权快照执行的批处理入口。

    :param task: 平台任务
    :param actor: 手动触发人
    :param scheduled_for: 调度触发时刻
    :param request: 入队时的手动执行授权
    :return: 受托执行函数，普通任务返回空值
    """
    metadata = task.reserve_2 if isinstance(task.reserve_2, dict) else {}
    if not request and not metadata.get(DELEGATION) and MANAGED not in metadata:
        return None

    async def execute(*, report_type: AutoTestReportType, batch_code: str | None, **native: Any) -> dict:
        """使用重新核验的授权快照执行受托批次。

        :param report_type: 报告类型
        :param batch_code: 发布批次号
        :param native: 仅供普通任务使用的原生批量执行参数
        :return: 批次执行汇总
        """
        from applications.mcp.services.operations.task import delegated_batch

        # 受托任务必须重新核对定义与权限，不采用普通任务传入的用例和变量。
        return await delegated_batch(task, report_type, actor, scheduled_for, request, batch_code=batch_code)

    return execute


def already_dispatched(task: AutoTestTaskModel, scheduled_for: str | None) -> bool:
    """检查委托任务是否处理过本次触发。

    :param task: 平台任务
    :param scheduled_for: 计划触发时刻
    :return: 已处理时为真
    """
    delegation = task.reserve_2.get(DELEGATION) if isinstance(task.reserve_2, dict) else None
    return bool(delegation and scheduled_for and (delegation.get("last_fire") or "") >= scheduled_for)


def dispatch_due(task: AutoTestTaskModel, enqueue: Callable[..., Any]) -> bool:
    """按原平台参数派发到期任务，仅为受托任务绑定计划时刻。

    :param task: 到期任务
    :param enqueue: 平台任务的Celery入队方法
    :return: 已派发返回真，委托任务缺少有效触发时刻时返回假
    """
    if not isinstance(task.reserve_2, dict) or DELEGATION not in task.reserve_2:
        enqueue(args=[task.id], __task_id=task.id)
        return True
    schedule = TaskSchedule.from_expr(task.task_periodic_expr, task.task_schedule_expr)
    fire = schedule.prev_fire_time(datetime.now()) if schedule else None
    if not fire:
        return False
    enqueue(args=[task.id], kwargs={"scheduled_for": fire.isoformat(timespec="seconds")}, __task_id=task.id)
    return True
