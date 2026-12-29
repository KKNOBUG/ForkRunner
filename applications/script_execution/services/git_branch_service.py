"""Git分支登记、列表与刷新"""

import json
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from starlette.concurrency import run_in_threadpool
from tortoise import connections
from tortoise.exceptions import IntegrityError
from tortoise.timezone import now
from tortoise.transactions import in_transaction

from applications.script_execution.models.git_branch_dependency_model import GitBranchDependencyModel
from applications.script_execution.models.git_branch_model import GitBranchModel, GitBranchUpdateStatus
from applications.script_execution.models.git_branch_update_model import GitBranchUpdateModel, GitBranchUpdateResult
from applications.script_execution.models.git_script_model import GitScriptModel
from applications.script_execution.models.script_execution_record_model import (
    ScriptExecutionRecordModel, ScriptExecutionStatus,
)
from applications.script_execution.schemas.git_branch_schema import (
    GitBranchRefreshResult, GitRegisteredBranch, GitRegisteredScript, GitScriptLatestExecution, GitScriptTag, PythonVersion,
)
from applications.script_execution.schemas.git_scan_schema import GitScanResult, GitScriptEntry
from applications.script_execution.services.branch_workspace import branch_workspace, is_workspace_ready, publish_files
from applications.script_execution.services.git_branch_dependencies import DependencyPreparationError, prepare_branch_dependencies
from applications.script_execution.services.git_scan_service import (
    GitBranchMissingError, GitBranchRef, GitScanError, GitScanInputError, get_remote_branch_sha, read_git_branch_requirements,
    validate_import_branch_name,
)
from applications.script_execution.services.git_script_service import load_script_tag_data
from configure import PROJECT_CONFIG
from core.exceptions import DataAlreadyExistsException, NotFoundException, ParameterException
from services import DataScope


async def list_registered_git_branches(
    operator_user_id: int | None = None, tag_scope: DataScope | None = None,
) -> list[GitRegisteredBranch]:
    """
    列出已登记的分支和未手动隐藏的脚本，分别标明分支和脚本是否为历史记录
    :param operator_user_id: 查询该用户最近一次执行；为空时不查询执行记录
    :param tag_scope: 按当前用户的可见范围加载应用和标签，未传时不查
    :return: 包含空分支的列表，每个分支下的历史脚本排在正常脚本之后
    """
    conn = connections.get("default")
    tag_column = ", s.script_tags AS tag_ids" if tag_scope is not None else ""
    execution_columns = ""
    execution_join = ""
    params = []
    if operator_user_id is not None:
        placeholder = "?" if conn.capabilities.dialect == "sqlite" else "%s"
        execution_columns = (
            ", e.status AS execution_status, e.created_time AS execution_created_time, e.end_time AS execution_end_time"
        )
        execution_join = f"""
        LEFT JOIN tbx_script_execution_record AS e ON e.id = (
            SELECT r.id
            FROM tbx_script_execution_record AS r
            WHERE r.script_id = s.id AND r.operator_user_id = {placeholder}
            ORDER BY r.created_time DESC, r.id DESC
            LIMIT 1
        )
        """
        params = [operator_user_id]
    # 只过滤手动隐藏的脚本，保留历史记录和没有可见脚本的分支
    rows = await conn.execute_query_dict(f"""
        SELECT b.id AS branch_id, b.branch_name, b.python_version, b.head_sha, b.update_status, b.state AS branch_state,
               s.id AS script_id, s.script_name, s.owner_user, s.state AS script_state{tag_column}{execution_columns}
        FROM tbx_git_branch AS b
        LEFT JOIN tbx_git_script AS s ON s.branch_id = b.id AND s.is_hidden = 0
        {execution_join}
        ORDER BY b.branch_name, b.state IS NULL, b.id, s.state IS NULL, s.script_name, s.owner_user, s.id
    """, params)

    projects, tags = {}, {}
    if tag_scope is not None and rows:
        for row in rows:
            if isinstance(row["tag_ids"], (str, bytes)):
                row["tag_ids"] = json.loads(row["tag_ids"])
        projects, tags = await load_script_tag_data(
            {row["branch_name"].partition("-")[0] for row in rows},
            {tag_id for row in rows for tag_id in row["tag_ids"] or []}, tag_scope,
        )
    branches: dict[int, GitRegisteredBranch] = {}
    for row in rows:
        branch_id = row["branch_id"]
        if branch_id not in branches:
            branch = GitRegisteredBranch(**row, is_history=row["branch_state"] is None)
            project = projects.get(branch.branch_name.partition("-")[0])
            if project:
                branch.project_id, branch.project_name = project.id, project.project_name
            branches[branch_id] = branch
        if row["script_id"] is not None:
            script = GitRegisteredScript(
                **row, is_history=branches[branch_id].is_history or row["script_state"] is None,
            )
            script.script_tags = [
                GitScriptTag(tag_id=tag.id, tag_name=tag.tag_name)
                for tag_id in row.get("tag_ids") or []
                if (tag := tags.get(tag_id)) and tag.tag_project == branches[branch_id].project_id
            ]
            if row.get("execution_status") is not None:
                script.latest_execution = GitScriptLatestExecution.model_validate({
                    "status": row["execution_status"], "created_time": row["execution_created_time"],
                    "end_time": row["execution_end_time"],
                })
            branches[branch_id].scripts.append(script)
    return list(branches.values())


def _prepare_refresh(
    branch: GitBranchModel, branch_ref: GitBranchRef | None, directory: Path, staging: Path, rollback: ExitStack,
) -> tuple[GitScanResult, dict[str, str]]:
    """
    准备刷新的扫描结果和依赖环境
    :param branch: 待刷新的分支
    :param branch_ref: 可复用的已校验Git分支引用
    :param directory: 已加锁的本机分支目录
    :param staging: 暂存目录
    :param rollback: 用于回滚文件变更的退出栈
    :return: 扫描结果和实际安装的依赖版本
    :raises GitScanError: 脚本名称重复、超长或Git读取失败
    """
    source = staging / "source"
    source.mkdir()
    result, requirements = read_git_branch_requirements(
        PROJECT_CONFIG.SCRIPT_EXECUTION_GIT_REPO.get_secret_value(), branch.branch_name,
        branch_ref=branch_ref, destination=source,
    )
    # 数据库按工号和文件名去重，防止同一脚本被登记两次
    identities = set()
    for script in result.scripts:
        if len(script.owner_user) > 16 or len(script.script_name) > 255:
            raise GitScanError("脚本工号或文件名超过数据库字段长度")
        identity = (script.owner_user, script.script_name)
        if identity in identities:
            raise GitScanError(f"同一工号 {script.owner_user} 下存在同名脚本 {script.script_name}")
        identities.add(identity)

    packages = prepare_branch_dependencies(directory, branch.python_version, requirements, staging, rollback)
    publish_files(directory, staging, result, rollback)
    return result, packages


async def _sync_scripts(branch_id: int, scripts: list[GitScriptEntry], operator: str | None) -> None:
    """
    按扫描结果同步数据库中的脚本记录
    :param branch_id: 分支主键
    :param scripts: 本次扫描到的脚本
    :param operator: 操作人账号
    """
    existing = await GitScriptModel.filter(branch_id=branch_id, state=0).only("id", "owner_user", "script_name")
    scanned = {(script.owner_user, script.script_name) for script in scripts}
    active = {(script.owner_user, script.script_name) for script in existing}
    removed_ids = [script.id for script in existing if (script.owner_user, script.script_name) not in scanned]
    if removed_ids:
        await GitScriptModel.filter(id__in=removed_ids).update(state=None, updated_user=operator, updated_time=now())
    additions = scanned - active
    if additions:
        await GitScriptModel.bulk_create([
            GitScriptModel(branch_id=branch_id, owner_user=owner, script_name=name, created_user=operator, updated_user=operator)
            for owner, name in sorted(additions)
        ], batch_size=200)


async def refresh_git_branch(branch_id: int, operator: str | None) -> GitBranchRefreshResult:
    """
    核对远端提交和本地工作区，未变化时保留上次刷新时间和记录
    :param branch_id: 分支主键
    :param operator: 操作人账号
    :return: 刷新结果
    :raises NotFoundException: 分支不存在或已删除
    :raises GitScanError: 分支正在使用或Git读取失败
    """
    previous = await GitBranchModel.get_or_none(id=branch_id, state=0)
    if previous is None:
        raise NotFoundException(message="Git分支不存在")
    if previous.update_status != GitBranchUpdateStatus.OK or not previous.head_sha or not previous.last_update_time:
        return await _refresh_registered_branch(previous, operator)

    try:
        ref = await run_in_threadpool(validate_import_branch_name, previous.branch_name)
        repository = PROJECT_CONFIG.SCRIPT_EXECUTION_GIT_REPO.get_secret_value()
        remote_sha = await run_in_threadpool(get_remote_branch_sha, repository, ref)
    except GitScanError as error:
        return await _refresh_registered_branch(previous, operator, check_error=error)

    if remote_sha == previous.head_sha:
        try:
            with branch_workspace(previous.branch_name) as directory:
                scripts = await GitScriptModel.filter(branch_id=branch_id, state=0).values_list("owner_user", "script_name")
                ready = await run_in_threadpool(is_workspace_ready, directory, remote_sha, previous.python_version, scripts)
                # 远端查询期间可能有其他请求完成刷新，持共享锁重新确认发布状态。
                if ready:
                    current = await GitBranchModel.get_or_none(
                        id=branch_id, state=0, head_sha=remote_sha, update_status=GitBranchUpdateStatus.OK,
                    )
        except GitScanError:
            # 目录缺失时由原刷新流程创建，锁冲突和不安全路径仍由独占锁检查。
            ready = False
        if ready:
            if not current or not current.last_update_time:
                raise GitScanError("其他请求已完成本分支的刷新，请查看最新记录或重试")
            return GitBranchRefreshResult(
                branch_id=branch_id, branch_name=current.branch_name, python_version=current.python_version,
                head_sha=remote_sha, last_update_time=current.last_update_time, update_status=current.update_status,
                is_history=False,
            )
    return await _refresh_registered_branch(previous, operator, ref)


async def _refresh_registered_branch(
    previous: GitBranchModel, operator: str | None, branch_ref: GitBranchRef | None = None,
    *, check_error: GitScanError | None = None,
) -> GitBranchRefreshResult:
    """
    在分支锁内执行刷新，区分远端分支消失和其他失败原因
    :param previous: 刷新前读取的分支
    :param operator: 操作人账号
    :param branch_ref: 可复用的已校验分支引用
    :param check_error: 远端查询异常，持独占锁确认没有活动任务后沿用刷新失败记录流程
    :return: 刷新结果
    :raises GitScanError: 分支正在刷新或读取失败
    :raises NotFoundException: 分支在刷新期间被删除
    """
    with branch_workspace(previous.branch_name, refresh=True) as directory:
        if await ScriptExecutionRecordModel.filter(
            # 按分支表原始名称查询排队或运行中的任务，避免大小写不同的分支互相影响
            script__branch__branch_name=previous.branch_name,
            status__in=[ScriptExecutionStatus.PENDING, ScriptExecutionStatus.RUNNING],
        ).exists():
            raise GitScanError("分支有排队或运行中的任务，请在任务结束后刷新")
        if check_error is not None:
            return await _publish_refresh(
                previous, operator, None, str(check_error)[:512], branch_missing=isinstance(check_error, GitBranchMissingError),
            )
        with TemporaryDirectory(dir=directory.parent, prefix=".refresh-") as temp, ExitStack() as rollback:
            try:
                prepared = await run_in_threadpool(_prepare_refresh, previous, branch_ref, directory, Path(temp), rollback)
            except GitBranchMissingError as error:
                return await _publish_refresh(previous, operator, None, str(error), branch_missing=True)
            except (GitScanError, DependencyPreparationError) as error:
                return await _publish_refresh(previous, operator, None, str(error)[:512])
            except (OSError, ValueError):
                return await _publish_refresh(previous, operator, None, "无法更新本地分支，请检查目录、磁盘空间和权限")
            result = await _publish_refresh(previous, operator, prepared, None)
            # 数据库写入成功后才提交文件变更，否则由ExitStack回滚
            if result.error_message is None:
                rollback.pop_all()
            return result


async def _publish_refresh(
    previous: GitBranchModel, operator: str | None, prepared: tuple[GitScanResult, dict[str, str]] | None,
    error_message: str | None, *, branch_missing: bool = False,
) -> GitBranchRefreshResult:
    """
    在同一事务中更新分支并写入刷新记录，分支消失时保留上次提交和脚本
    :param previous: 刷新前读取的分支
    :param operator: 操作人账号
    :param prepared: 扫描结果和依赖版本；准备失败时为None
    :param error_message: 本次失败原因
    :param branch_missing: 仅当成功查询远端且确认分支不存在时传True
    :return: 分支刷新结果
    :raises NotFoundException: 分支不存在或已删除
    """
    branch_id = previous.id
    async with in_transaction():
        branch = await GitBranchModel.filter(id=branch_id, state=0).select_for_update().first()
        if branch is None:
            raise NotFoundException(message="Git分支不存在")
        old_sha = branch.head_sha
        if (branch.last_update_time, old_sha) != (previous.last_update_time, previous.head_sha):
            error_message = "其他请求已完成本分支的刷新，请查看最新记录或重试"
        else:
            branch.last_update_time = now()
            branch.update_status = GitBranchUpdateStatus.FAIL
            branch.updated_user = operator
            if branch_missing:
                branch.state = None
            elif prepared is not None:
                result, packages = prepared
                await _sync_scripts(branch_id, result.scripts, operator)
                await GitBranchDependencyModel.filter(branch_id=branch_id).delete()
                if packages:
                    await GitBranchDependencyModel.bulk_create([
                        GitBranchDependencyModel(branch_id=branch_id, package_name=name, installed_version=version)
                        for name, version in sorted(packages.items())
                    ], batch_size=200)
                branch.head_sha = result.commit_sha
                branch.update_status = GitBranchUpdateStatus.OK
            await branch.save(update_fields=[
                "state", "head_sha", "last_update_time", "update_status", "updated_user", "updated_time",
            ])

        await GitBranchUpdateModel.create(
            branch_id=branch_id,
            old_sha=old_sha,
            new_sha=branch.head_sha if error_message is None else None,
            result=GitBranchUpdateResult.SUCCESS if error_message is None else GitBranchUpdateResult.FAILED,
            message=error_message,
            updated_user=operator,
        )
        return GitBranchRefreshResult(
            branch_id=branch.id, branch_name=branch.branch_name, python_version=branch.python_version,
            head_sha=branch.head_sha, last_update_time=branch.last_update_time, update_status=branch.update_status,
            is_history=branch.state is None, error_message=error_message,
        )


async def create_git_branch(branch_name: str, python_version: PythonVersion, operator: str | None) -> GitBranchRefreshResult:
    """
    登记分支并立即执行首次刷新
    :param branch_name: Git分支名
    :param python_version: 分支使用的Python版本
    :param operator: 操作人账号
    :return: 刷新结果
    :raises ParameterException: 分支名不合法
    :raises DataAlreadyExistsException: 同名分支已登记
    """
    try:
        branch_ref = await run_in_threadpool(validate_import_branch_name, branch_name)
    except GitScanInputError as error:
        raise ParameterException(message=str(error)) from None
    try:
        branch = await GitBranchModel.create(
            branch_name=branch_name, python_version=python_version, created_user=operator, updated_user=operator,
        )
    except IntegrityError:
        if await GitBranchModel.filter(branch_name=branch_name, state=0).exists():
            raise DataAlreadyExistsException(message="Git分支已存在，请刷新已有分支") from None
        raise
    return await _refresh_registered_branch(branch, operator, branch_ref)
