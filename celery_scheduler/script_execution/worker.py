"""脚本执行专用 Celery Worker。"""

from celery import Celery
from kombu import Queue

from applications.script_execution.services.script_execution_submission_service import (
    SCRIPT_EXECUTION_QUEUE, SCRIPT_EXECUTION_TASK_NAME,
)
from configure import CELERY_CONFIG
from .tasks import receive_snapshot


def create_worker() -> Celery:
    """创建只消费脚本队列的 Celery 应用，并发数由 Celery 启动时决定。

    :return: Celery 应用实例
    :raises ValueError: Broker 或结果后端配置冲突
    """
    broker = CELERY_CONFIG.CELERY_BROKER_URL
    queue = SCRIPT_EXECUTION_QUEUE

    app = Celery("script_execution", broker=broker, set_as_current=False)
    # 检查最终生效的 Broker，避免环境变量覆盖后消费错误队列。
    if app.conf.broker_read_url != broker or app.conf.broker_write_url != broker or app.conf.result_backend:
        raise ValueError("脚本 Worker 存在冲突的 Celery 连接配置")
    app.conf.update(
        task_queues=(Queue(queue),),
        task_default_queue=queue,
        task_create_missing_queues=False,
        task_serializer="json",
        accept_content=["json"],
        task_ignore_result=True,
        # 执行完再确认消息；Worker 意外退出时消息可能重投，执行前会核对领取状态。
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        worker_enable_remote_control=False,
        broker_connection_retry_on_startup=True,
        # 为脚本队列单独设置未确认消息键，避免恢复时处理其他队列的消息。
        broker_transport_options={
            "unacked_key": f"{queue}:unacked",
            "unacked_index_key": f"{queue}:unacked_index",
            "unacked_mutex_key": f"{queue}:unacked_mutex",
        },
    )
    app.task(name=SCRIPT_EXECUTION_TASK_NAME, bind=True, shared=False, lazy=False)(receive_snapshot)
    return app


celery = create_worker()
