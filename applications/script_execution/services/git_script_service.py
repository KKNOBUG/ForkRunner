"""脚本标签配置、历史脚本隐藏和源码预览服务"""

from io import BytesIO
from tokenize import detect_encoding

from starlette.concurrency import run_in_threadpool
from tortoise.timezone import now
from tortoise.transactions import in_transaction

from applications.autotest.models.autotest_project_model import AutoTestProjectModel
from applications.autotest.models.autotest_tag_model import AutoTestTagModel
from applications.script_execution.models.git_script_model import GitScriptModel
from applications.script_execution.schemas.git_script_schema import GitScriptSource, GitScriptTagsUpdate
from applications.script_execution.services.branch_workspace import branch_workspace, read_local_script
from applications.script_execution.services.git_scan_service import GitScanError
from core.exceptions import NoPermissionException, NotFoundException, ParameterException
from enums import ResourceTag
from services import DataScope


async def load_script_tag_data(
    app_codes: set[str], tag_ids: set[int], scope: DataScope, *, lock: bool = False,
) -> tuple[dict[str, AutoTestProjectModel], dict[int, AutoTestTagModel]]:
    """
    批量查询脚本所属应用和已配置标签，列表和保存共用相同的可见范围
    :param app_codes: 从分支名提取的应用编号，区分大小写
    :param tag_ids: 已保存或待保存的标签ID
    :param scope: 当前账号的数据权限
    :param lock: 保存时在事务内锁定用于校验的记录
    :return: 按编号唯一匹配的应用和按ID索引的有效标签
    """
    projects = AutoTestProjectModel.filter(state=0, project_mark__in=app_codes)
    project_filter = (await scope.for_tag(ResourceTag.PROJECT.value)).read_q("created_user")
    if project_filter is not None:
        projects = projects.filter(project_filter)
    if lock:
        projects = projects.select_for_update()
    matched = {}
    for project in await projects.only("id", "project_mark", "project_name"):
        code = project.project_mark
        if code in app_codes:
            matched[code] = project if code not in matched else None
    unique = {code: project for code, project in matched.items() if project is not None}
    if not tag_ids or not unique:
        return unique, {}

    tags = AutoTestTagModel.filter(state=0, id__in=tag_ids, tag_project__in=[p.id for p in unique.values()])
    tag_filter = (await scope.for_tag(ResourceTag.TAG.value)).read_q("created_user")
    if tag_filter is not None:
        tags = tags.filter(tag_filter)
    if lock:
        tags = tags.select_for_update()
    return unique, {tag.id: tag for tag in await tags.only("id", "tag_project", "tag_name") if tag.tag_name}


async def update_git_script_tags(payload: GitScriptTagsUpdate, operator: str, scope: DataScope) -> None:
    """
    先校验整批脚本和标签，再用一次更新覆盖标签并记录操作人
    :param payload: 勾选的脚本ID和按选择顺序排列的标签ID
    :param operator: 当前登录账号
    :param scope: 当前账号可见的应用和标签范围
    :raises NotFoundException: 有脚本或分支已失效
    :raises ParameterException: 跨应用、应用无法唯一匹配或标签不可用
    """
    script_ids = set(payload.script_ids)
    tag_ids = list(dict.fromkeys(payload.tag_ids))
    async with in_transaction():
        scripts = await GitScriptModel.filter(
            id__in=script_ids, state=0, branch__state=0,
        ).select_for_update().only("id", "branch__branch_name")
        if len(scripts) != len(script_ids):
            raise NotFoundException(message="部分脚本或分支已删除，请刷新后重试")
        codes = {script.branch.branch_name.partition("-")[0] for script in scripts}
        if len(codes) != 1:
            raise ParameterException(message="请勾选同一应用内的脚本")
        projects, tags = await load_script_tag_data(codes, set(tag_ids), scope, lock=True)
        if not projects:
            raise ParameterException(message="无法唯一匹配脚本所属应用，请检查应用配置")
        if len(tags) != len(tag_ids):
            raise ParameterException(message="请选择当前应用下有效的脚本标签")
        await GitScriptModel.filter(id__in=script_ids).update(
            script_tags=tag_ids, updated_user=operator, updated_time=now(),
        )


async def hide_history_script(script_id: int, operator: str | None) -> None:
    """
    脚本或所属分支已成为历史时，为所有用户隐藏该脚本，保留脚本信息、执行记录和产出文件
    :param script_id: 要隐藏的脚本主键
    :param operator: 登录账号，只有所属人或ADMIN可以操作
    :raises NotFoundException: 脚本不存在或已经隐藏
    :raises NoPermissionException: 当前账号无权删除
    :raises ParameterException: 脚本和所属分支均未成为历史
    """
    async with in_transaction():
        script = await GitScriptModel.filter(id=script_id, is_hidden=False).select_for_update().only(
            "id", "owner_user", "state", "branch__id", "branch__state",
        ).first()
        if script is None:
            raise NotFoundException(message="Python脚本不存在或已删除")
        if not operator or operator not in ("ADMIN", script.owner_user):
            raise NoPermissionException(message="只有脚本所属人或管理员可以删除历史脚本")
        # 分支删除时脚本自身的状态可能仍为正常，按列表的历史标记判断。
        # if script.state is not None or script.branch.state != 0:
        if script.state is not None and script.branch.state is not None:
            raise ParameterException(message="只能删除历史脚本")
        await GitScriptModel.filter(id=script_id).update(is_hidden=True, updated_user=operator, updated_time=now())


async def get_active_script(script_id: int) -> GitScriptModel:
    """
    查询未删除的脚本及其分支
    :param script_id: 脚本主键
    :return: 脚本模型
    :raises NotFoundException: 脚本或分支不存在或已删除
    """
    script = await GitScriptModel.get_or_none(id=script_id, state=0, branch__state=0).select_related("branch")
    if script is None:
        raise NotFoundException(message="Python脚本不存在或已删除")
    return script


async def get_git_script_source(script_id: int) -> GitScriptSource:
    """
    读取已同步脚本的源码和版本信息
    :param script_id: 脚本主键
    :return: 源码、路径、提交号和Python版本
    :raises NotFoundException: 脚本或分支不存在或已删除
    :raises GitScanError: 未同步、文件不一致或源码无法解码
    """
    script = await get_active_script(script_id)
    branch = script.branch
    if not branch.head_sha:
        raise GitScanError("分支尚未成功同步，请刷新分支后重试")
    with branch_workspace(branch.branch_name) as directory:
        path, contents = await run_in_threadpool(
            read_local_script, directory, branch.head_sha, script.owner_user, script.script_name,
        )
    try:
        encoding, _ = detect_encoding(BytesIO(contents).readline)
        source = contents.decode(encoding)
    except (SyntaxError, UnicodeError, LookupError):
        raise GitScanError("无法按Python源码编码读取此脚本") from None
    return GitScriptSource(
        script_id=script.id, script_name=script.script_name, script_path=path,
        python_version=branch.python_version, commit_sha=branch.head_sha, source=source,
    )
