"""脚本执行历史查询"""

from starlette.concurrency import run_in_threadpool

from applications.script_execution.models.git_script_model import GitScriptModel
from applications.script_execution.models.script_execution_record_model import ScriptExecutionRecordModel
from applications.script_execution.schemas.script_execution_history_schema import ScriptExecutionHistoryRow
from applications.script_execution.services.branch_workspace import branch_workspace, resolve_script_entry
from applications.script_execution.services.git_scan_service import GitScanError
from core.exceptions import NotFoundException


def _script_directory(script: GitScriptModel) -> str | None:
    branch = script.branch
    if not branch.head_sha:
        return None
    try:
        with branch_workspace(branch.branch_name) as root:
            path, _ = resolve_script_entry(root, branch.head_sha, script.owner_user, script.script_name)
            return path.parent.relative_to(root.parent).as_posix()
    except GitScanError:
        return None


async def list_script_execution_history(
    script_id: int, operator_user_id: int, page: int, page_size: int, *, include_directory: bool = False,
) -> tuple[list[ScriptExecutionHistoryRow], int, str | None]:
    """
    分页查询当前用户对指定脚本的执行历史及每次提交的参数
    :param script_id: 脚本主键
    :param operator_user_id: 提交人用户ID
    :param page: 页码，从1开始
    :param page_size: 每页记录数
    :param include_directory: 是否查询当前脚本目录，历史脚本不读取本地目录
    :return: 当前页记录、记录总数和可用的脚本目录
    :raises NotFoundException: 脚本不存在或已手动隐藏
    """
    scripts = GitScriptModel.filter(id=script_id, is_hidden=False)
    scripts = scripts.select_related("branch") if include_directory else scripts.only("id")
    script = await scripts.first()
    if script is None:
        raise NotFoundException(message="Python脚本不存在或已删除")
    directory = None
    if include_directory and script.state == 0 and script.branch.state == 0:
        directory = await run_in_threadpool(_script_directory, script)

    records = ScriptExecutionRecordModel.filter(
        script_id=script_id, operator_user_id=operator_user_id, script__is_hidden=False,
    )
    total = await records.count()
    rows = await records.order_by("-created_time", "-id").offset((page - 1) * page_size).limit(page_size).values(
        "id", "commit_sha", "status", "created_time", "end_time", "variables",
    )
    return [ScriptExecutionHistoryRow.model_validate(row) for row in rows], total, directory
