"""脚本在NsJail中的本机执行流程"""

import base64
import json
import os
import shutil
import subprocess
import time
from contextlib import ExitStack, suppress
from pathlib import Path

from starlette.concurrency import run_in_threadpool

from applications.script_execution.models.script_execution_record_model import (
    ScriptExecutionRecordModel, ScriptExecutionStatus as Status,
)
from applications.script_execution.schemas.script_execution_submission_schema import ScriptExecutionTask
from applications.script_execution.services.branch_workspace import (
    branch_workspace, execution_output_path, open_directory, read_local_script,
)
from applications.script_execution.services.git_branch_dependencies import (
    DependencyPreparationError, environment_ready, python_executable, site_packages,
)
from applications.script_execution.services.git_scan_service import GitScanError
from applications.script_execution.services.script_execution_lifecycle_service import (
    claim_script_execution, finish_script_execution,
)
from configure import LOGGER, PROJECT_CONFIG

_LAUNCHER = Path(__file__).resolve().parents[3] / "output/nsjail/run-task.sh"


def _launch(task: ScriptExecutionTask, branch: Path, destination: Path) -> Status:
    """
    按快照选取分支依赖，向 Linux 启动脚本传入已校验的解释器和 NsJail 路径，并保存两路日志
    :param task: 执行快照
    :param branch: 已持有共享锁的本机分支目录，作为沙箱只读挂载源
    :param destination: 本次执行的日志目录
    :return: 成功、失败或超时状态
    :raises GitScanError: 脚本、分支依赖、外层解释器或 NsJail 不可用
    """
    with (destination / "stdout.log").open("xb") as stdout, (destination / "stderr.log").open("xb") as stderr:
        _, source = read_local_script(branch, task.commit_sha, task.owner_user, task.script_name)
        packages = site_packages(branch, task.python_version)
        if not environment_ready(packages, task.python_version):
            raise GitScanError("分支虚拟环境不可用，请刷新分支")
        command = [str(_LAUNCHER), str(packages), str(destination / "files"), str(branch)]
        nsjail = PROJECT_CONFIG.SCRIPT_EXECUTION_NSJAIL_BIN
        if not Path(nsjail).is_absolute() or not shutil.which(nsjail):
            raise GitScanError("NsJail 不可用，请检查服务器配置")
        # 路径只取自 Worker 的部署配置，不接受任务消息或脚本变量指定的路径。
        try:
            command.extend([python_executable("3.13"), python_executable(task.python_version), nsjail])
        except DependencyPreparationError as error:
            raise GitScanError(str(error)) from None
        payload = json.dumps({
            "python_version": task.python_version, "source_b64": base64.b64encode(source).decode("ascii"),
            "variables": task.variables,
        })
        started = time.monotonic()
        try:
            result = subprocess.run(
                command,
                input=payload.encode(), stdout=stdout, stderr=stderr, timeout=330, check=False,
            )
        except subprocess.TimeoutExpired:
            return Status.TIMEOUT
        if result.returncode == 0:
            return Status.SUCCESS
        # 非零退出码也可能是脚本超时；结合运行时长判断
        return Status.TIMEOUT if time.monotonic() - started >= 300 else Status.FAILED


async def execute_script(task: ScriptExecutionTask, celery_id: str) -> None:
    """
    领取任务并核对版本，在分支工作区外为本次执行创建独立目录，运行脚本并回写状态
    :param task: 执行快照
    :param celery_id: Celery消息ID
    """
    key = (task.execution_id, celery_id)
    if not await claim_script_execution(*key):
        return
    status, message = Status.FAILED, None
    try:
        record = await ScriptExecutionRecordModel.get(id=task.execution_id).select_related("script__branch")
        script, branch = record.script, record.script.branch
        if (branch.id != task.branch_id or branch.state != 0 or script.state != 0
                or branch.branch_name != task.branch_name or record.branch_name != task.branch_name
                or branch.head_sha != task.commit_sha or record.commit_sha != task.commit_sha
                or script.script_name != task.script_name or record.script_name != task.script_name
                or script.owner_user != task.owner_user or branch.python_version != task.python_version):
            raise GitScanError("任务与已登记脚本不一致，请刷新后重新提交")
        # 最多等待刷新流程 5 秒，避免与分支刷新同时操作目录
        with branch_workspace(task.branch_name, wait_seconds=5) as directory:
            relative = execution_output_path(task.branch_name, script.id, celery_id)
            destination = directory.parent / relative
            with ExitStack() as stack:
                parent = stack.enter_context(open_directory(str(directory.parent)))
                for part in relative.parent.parts:
                    with suppress(FileExistsError):
                        os.mkdir(part, mode=0o700, dir_fd=parent)
                    parent = stack.enter_context(open_directory(part, parent))
                # 只有上级目录可以复用，任务目录已存在时拒绝覆盖。
                os.mkdir(relative.name, mode=0o700, dir_fd=parent)
            updated = await ScriptExecutionRecordModel.filter(id=record.id, status=Status.RUNNING).update(
                log_path=relative.as_posix(),
            )
            if updated != 1:
                return
            status = await run_in_threadpool(_launch, task, directory, destination)
    except GitScanError as error:
        message = str(error)
    except Exception as error:
        # 沙箱失败时不降级到宿主机；异常只记录类型，避免泄露路径和变量
        LOGGER.error("本机脚本任务 {} 异常 {}", task.execution_id, type(error).__name__)
        message = "本机执行环境或产出目录不可用，请联系管理员"
    await finish_script_execution(*key, status, message)
