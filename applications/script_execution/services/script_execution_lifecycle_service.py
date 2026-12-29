"""脚本执行状态流转"""

from tortoise.timezone import now
from tortoise.transactions import in_transaction

from applications.script_execution.models.script_execution_record_model import (
    ScriptExecutionRecordModel, ScriptExecutionStatus,
)
from core.exceptions import ParameterException


async def _transition(
    execution_id: int, celery_id: str, allowed: tuple[ScriptExecutionStatus, ...],
    status: ScriptExecutionStatus, error_message: str | None = None,
) -> bool:
    """
    按允许的状态和消息ID条件更新执行记录
    :param execution_id: 执行记录ID
    :param celery_id: Celery消息ID
    :param allowed: 允许迁移的源状态
    :param status: 目标状态
    :param error_message: 可选的失败原因
    :return: 更新成功或重复上报相同终态返回True，否则False
    :raises ParameterException: 执行记录ID或Celery任务ID格式错误
    """
    if not isinstance(execution_id, int) or isinstance(execution_id, bool) or not 0 < execution_id < 2**63:
        raise ParameterException(message="执行记录ID无效")
    if not isinstance(celery_id, str) or not celery_id.strip() or len(celery_id) > 255:
        raise ParameterException(message="Celery 任务ID无效")

    async with in_transaction():
        record = await ScriptExecutionRecordModel.filter(id=execution_id).select_for_update().only(
            "id", "celery_id", "status", "error_message",
        ).first()
        # 在Python中逐字比较任务ID，避免数据库比较忽略大小写或尾部空格
        if record is None or record.celery_id != celery_id:
            return False
        # 终态可幂等重复确认；重复标记RUNNING视为重复领取
        if record.status == status:
            return status != ScriptExecutionStatus.RUNNING and record.error_message == error_message
        if record.status not in allowed:
            return False

        return await ScriptExecutionRecordModel.filter(id=execution_id, status=record.status).update(
            status=status, error_message=error_message,
            end_time=None if status == ScriptExecutionStatus.RUNNING else now(),
        ) == 1


async def claim_script_execution(execution_id: int, celery_id: str) -> bool:
    """
    把排队中的执行记录原子地置为运行中
    :param execution_id: 执行记录ID
    :param celery_id: Celery 消息ID
    :return: 领取成功返回True，已领取或状态冲突返回False
    :raises ParameterException: ID格式错误
    """
    return await _transition(execution_id, celery_id, (ScriptExecutionStatus.PENDING,), ScriptExecutionStatus.RUNNING)


async def fail_pending_script_execution(execution_id: int, celery_id: str, error_message: str) -> bool:
    """
    投递失败时，仅将仍在排队的执行记录标记为失败
    :param execution_id: 执行记录ID
    :param celery_id: Celery 消息ID
    :param error_message: 失败原因
    :return: 标记成功返回True，已被领取或消息不符返回False
    :raises ParameterException: ID格式错误
    """
    return await _transition(
        execution_id, celery_id, (ScriptExecutionStatus.PENDING,), ScriptExecutionStatus.FAILED, error_message,
    )


async def finish_script_execution(
    execution_id: int, celery_id: str, status: ScriptExecutionStatus, error_message: str | None = None,
) -> bool:
    """
    写入脚本执行的终态
    :param execution_id: 执行记录ID
    :param celery_id: Celery 消息ID
    :param status: 终态（成功、失败、超时或取消）
    :param error_message: 失败或超时原因
    :return: 写入成功或重复提交相同结果返回True，否则False
    :raises ParameterException: ID、状态或失败原因格式不合法
    """
    allowed = (ScriptExecutionStatus.RUNNING,)
    if status == ScriptExecutionStatus.CANCELED:
        allowed = (ScriptExecutionStatus.PENDING, ScriptExecutionStatus.RUNNING)
    elif status not in (ScriptExecutionStatus.SUCCESS, ScriptExecutionStatus.FAILED, ScriptExecutionStatus.TIMEOUT):
        raise ParameterException(message="执行结果必须是终态")

    if status in (ScriptExecutionStatus.FAILED, ScriptExecutionStatus.TIMEOUT):
        if error_message is not None and not isinstance(error_message, str):
            raise ParameterException(message="执行失败原因必须是文本")
        if not error_message or not error_message.strip():
            error_message = "脚本执行超时" if status == ScriptExecutionStatus.TIMEOUT else "脚本执行失败"
    else:
        error_message = None
    return await _transition(execution_id, celery_id, allowed, status, error_message)
