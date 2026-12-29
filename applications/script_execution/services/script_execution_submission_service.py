"""脚本执行提交：创建执行记录并投递到脚本队列"""

import re
from uuid import uuid4

from celery.exceptions import CeleryError
from kombu.exceptions import KombuError
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from tortoise.exceptions import OperationalError
from tortoise.transactions import in_transaction

from applications.script_execution.models.git_branch_model import GitBranchModel
from applications.script_execution.models.git_script_model import GitScriptModel
from applications.script_execution.models.script_execution_record_model import ScriptExecutionRecordModel
from applications.script_execution.schemas.git_branch_schema import SUPPORTED_PYTHON_VERSIONS
from applications.script_execution.schemas.git_scan_schema import COMMIT_SHA_PATTERN
from applications.script_execution.schemas.script_execution_submission_schema import ScriptExecutionTask
from applications.script_execution.services.branch_workspace import branch_workspace, read_local_script
from applications.script_execution.services.git_branch_dependencies import environment_ready, site_packages
from applications.script_execution.services.git_scan_service import GitScanError
from applications.script_execution.services.git_script_service import get_active_script
from applications.script_execution.services.script_execution_lifecycle_service import fail_pending_script_execution
from configure import LOGGER, PROJECT_CONFIG
from core.exceptions import ParameterException

# celery任务投递失败时的提醒
_PUBLISH_FAILURE = "执行任务投递失败，请重试"
#celery注册的任务名称
SCRIPT_EXECUTION_TASK_NAME = "script_execution.run_in_nsjail"
#脚本执行专用队列名称
SCRIPT_EXECUTION_QUEUE = f"{PROJECT_CONFIG.SERVER_PORT}_script_execution"


def _submission_unavailable(script: GitScriptModel) -> str | None:
    """
    根据分支同步结果和 Python 版本判断脚本能否提交
    :param script: 脚本模型
    :return: 不允许提交的原因；可提交时返回None
    """
    if not re.fullmatch(COMMIT_SHA_PATTERN, script.branch.head_sha or ""):
        return "分支尚未成功同步，请先刷新分支"
    # 原先只放行3.13，现在所有可登记的版本都能提交
    if script.branch.python_version not in SUPPORTED_PYTHON_VERSIONS:
        return f"暂不支持Python{script.branch.python_version}"
    return None


async def get_script_submission_options(script_id: int, operator_id: int) -> dict:
    """
    查询脚本提交选项和当前用户上次填写的变量
    :param script_id: 脚本主键
    :param operator_id: 当前用户ID
    :return: 包含enabled、message、variables的字典
    :raises NotFoundException: 脚本或分支不存在或已删除
    """

    #查询有效脚本，判断id是否存在、脚本和所属分支状态
    script = await get_active_script(script_id)
    unavailable = _submission_unavailable(script)
    latest = script.last_variables
    variables = latest.get("variables", {}) if isinstance(latest, dict) and latest.get("operator_id") == operator_id else {}
    return {"enabled": unavailable is None, "message": unavailable, "variables": variables}


def _publish_script_execution(task: ScriptExecutionTask, celery_id: str) -> None:
    """
    投递celery任务，链接fastAPI和Celery的核心函数
    :param task: 执行快照
    :param celery_id: Celery消息ID
    """
    from celery_scheduler.celery_worker import celery

    #根据任务名称向消息队列发送任务
    celery.send_task(
        SCRIPT_EXECUTION_TASK_NAME, kwargs={"task": task.model_dump(mode="json")},
        queue=SCRIPT_EXECUTION_QUEUE, task_id=celery_id, retry=False, ignore_result=True,
        kwargsrepr="{'task': '<execution snapshot>'}",
    )


async def _remember_submission(script_id: int, execution_id: int, operator_id: int, variables: dict[str, str]) -> None:
    """
    保存最近一次提交的变量，供同一用户下次回填
    :param script_id: 脚本主键
    :param execution_id: 本次执行记录ID，用于防止旧请求覆盖新值
    :param operator_id: 提交人用户ID
    :param variables: 本次提交的变量
    """
    async with in_transaction():
        script = await GitScriptModel.filter(id=script_id, state=0).select_for_update().only("id", "last_variables").first()
        if script is None:
            return
        latest = script.last_variables
        latest_id = latest.get("execution_id") if isinstance(latest, dict) else None
        if isinstance(latest_id, int) and latest_id >= execution_id:
            return
        await GitScriptModel.filter(id=script_id).update(last_variables={
            "execution_id": execution_id, "operator_id": operator_id, "variables": variables,
        })


async def submit_script_execution(
    script_id: int, operator_id: int, variables: dict[str, str], *, expected_commit_sha: str | None = None,
) -> tuple[ScriptExecutionRecordModel, bool]:
    """
    在线程池核对分支解释器和依赖环境，将本次提交的原始参数随执行记录一起保存，再投递到脚本队列
    :param script_id: 脚本主键
    :param operator_id: 提交人用户ID
    :param variables: 传给脚本的变量
    :param expected_commit_sha: 页面确认的提交号；传入后版本变化会拒绝提交
    :return: 执行记录和是否已确认投递
    :raises NotFoundException: 脚本或分支不存在或已删除
    :raises ParameterException: 分支未同步、刷新中、版本变化或环境不可用
    """

    #第一次判断提交条件
    target = await get_active_script(script_id)
    if reason := _submission_unavailable(target):
        raise ParameterException(message=reason)
    celery_id = str(uuid4())
    try:
        # 先保存排队记录再释放共享锁，让刷新流程能看到这条任务
        with branch_workspace(target.branch.branch_name) as directory:
            async with in_transaction():
                await GitBranchModel.filter(id=target.branch_id).select_for_update().only("id").first()
                # 重新查询脚本，确保入库版本与即将读取的版本一致
                script = await get_active_script(script_id)
                branch = script.branch
                if reason := _submission_unavailable(script):
                    raise ParameterException(message=reason)
                if expected_commit_sha is not None and branch.head_sha != expected_commit_sha:
                    raise ParameterException(message="填写变量期间分支已更新，请关闭弹窗后重新点击执行")
                packages = site_packages(directory, branch.python_version)
                if not await run_in_threadpool(environment_ready, packages, branch.python_version):
                    raise ParameterException(message="沙箱依赖尚未就绪，请先刷新分支")
                await run_in_threadpool(read_local_script, directory, branch.head_sha, script.owner_user, script.script_name)
                record = await ScriptExecutionRecordModel.create(
                    script_id=script.id, branch_name=branch.branch_name, script_name=script.script_name,
                    commit_sha=branch.head_sha, variables=variables, operator_user_id=operator_id, celery_id=celery_id,
                )
                task = ScriptExecutionTask(
                    execution_id=record.id, branch_id=branch.id, branch_name=record.branch_name,
                    script_name=record.script_name, owner_user=script.owner_user, commit_sha=record.commit_sha,
                    python_version=branch.python_version, variables=variables,
                )
    except GitScanError as error:
        raise ParameterException(message=str(error)) from None
    except ValidationError:
        raise ParameterException(message="脚本信息或参数不符合沙箱执行要求") from None
    try:
        await run_in_threadpool(_publish_script_execution, task, celery_id)
    except (CeleryError, KombuError, OSError):
        # 投递异常时只标记仍处于排队状态的记录，避免覆盖 Worker 已写入的状态
        failed = await fail_pending_script_execution(record.id, celery_id, _PUBLISH_FAILURE)
        await record.refresh_from_db()
        if failed:
            return record, False

    try:
        await _remember_submission(script.id, record.id, operator_id, variables)
    except OperationalError:
        # 变量回填失败不影响已经投递的任务
        LOGGER.warning("执行任务 {} 已投递，但最近使用的变量未能保存", record.id)
    return record, True
