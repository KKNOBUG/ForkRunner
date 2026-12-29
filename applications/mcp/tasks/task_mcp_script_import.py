"""领取MCP大文件导入的持久化派发记录。"""

from celery import Task
from celery_scheduler.celery_worker import celery
from common import AsyncEventLoopContextIOPool
from applications.mcp.services.imports.jobs import TASK_NAME, execute_job


@celery.task(
    bind=True, name=TASK_NAME, acks_late=True, reject_on_worker_lost=True, ignore_result=True, max_retries=None
)
def run_script_import(self: Task, owner: int, key: str) -> dict:
    """重新校验原用户授权并静态转换其不可变附件。

    :param self: 当前Celery任务
    :param owner: 原用户标识
    :param key: 导入任务键
    :return: 消息处理状态
    """
    result = AsyncEventLoopContextIOPool.run_in_pool(execute_job(owner, key))
    if "retry_after" in result:
        raise self.retry(countdown=result["retry_after"], max_retries=None)
    return result
