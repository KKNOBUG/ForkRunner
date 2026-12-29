"""脚本执行 Celery 任务。"""

import logging
from uuid import UUID

from celery import Task
from celery.exceptions import Reject
from pydantic import ValidationError

from applications.script_execution.schemas.script_execution_submission_schema import ScriptExecutionTask
from applications.script_execution.services.script_execution_runner import execute_script
from celery_scheduler.celery_base import init_tortoise_orm
from common import AsyncEventLoopContextIOPool

logger = logging.getLogger(__name__)


async def _run(snapshot: ScriptExecutionTask, celery_id: str) -> None:
    """初始化数据库连接并执行脚本。

    :param snapshot: 脚本执行快照
    :param celery_id: Celery 消息 ID
    """
    await init_tortoise_orm()
    await execute_script(snapshot, celery_id)


def receive_snapshot(self: Task, *args: object, **kwargs: object) -> None:
    """接收并校验脚本执行消息，再交给本机执行器。

    :param self: 绑定后的 Celery 任务实例
    :param args: 不允许传入的位置参数
    :param kwargs: 只允许包含 task 的执行快照
    :raises Reject: 消息结构或内容不合法，且不重新入队
    """
    if args or kwargs.keys() != {"task"}:
        raise Reject("脚本任务消息结构错误", requeue=False)
    try:
        snapshot = ScriptExecutionTask.model_validate(kwargs["task"])
        celery_id = self.request.id
        if not isinstance(celery_id, str) or str(UUID(celery_id)) != celery_id:
            raise ValueError
    except (ValidationError, ValueError):
        raise Reject("脚本任务快照校验失败", requeue=False) from None
    logger.info("收到脚本任务 execution_id=%d branch_id=%d", snapshot.execution_id, snapshot.branch_id)
    AsyncEventLoopContextIOPool.run_in_pool(_run, snapshot, celery_id)
