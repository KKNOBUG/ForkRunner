"""Git 应用与分支收藏服务"""

from tortoise.transactions import in_transaction

from applications.script_execution.models.git_branch_favorite_model import GitBranchFavoriteModel
from applications.script_execution.models.git_branch_model import GitBranchModel
from core.exceptions import NotFoundException


async def list_git_branch_favorites(user_id: int) -> list[int]:
    """
    查询用户收藏的有效分支
    :param user_id: 用户 ID
    :return: 最近收藏优先的分支 ID 列表
    """
    return await GitBranchFavoriteModel.filter(user_id=user_id, branch__state=0).order_by(
        "-created_time", "-id",
    ).values_list("branch_id", flat=True)


async def _active_app_codes() -> set[str]:
    """
    提取当前有效分支中的一级应用编号
    :return: 应用编号集合
    """
    names = await GitBranchModel.filter(state=0).values_list("branch_name", flat=True)
    return {name.partition("-")[0] for name in names}


async def list_git_app_favorites(user_id: int) -> list[str]:
    """
    查询用户收藏且仍存在的应用编号
    :param user_id: 用户ID
    :return: 最近收藏优先的应用编号列表
    """
    codes = await GitBranchFavoriteModel.filter(user_id=user_id, app_code__not_isnull=True).order_by(
        "-created_time", "-id",
    ).values_list("app_code", flat=True)
    if not codes:
        return []
    active = await _active_app_codes()
    return [code for code in codes if code in active]


async def set_git_app_favorite(user_id: int, app_code: str, favorite: bool) -> None:
    """
    设置应用收藏状态(合并收藏和取消收藏两个操作)
    :param user_id: 用户ID
    :param app_code: 应用编号
    :param favorite: True收藏，False取消
    :raises NotFoundException: 应用不存在或已删除
    """
    if not favorite:
        await GitBranchFavoriteModel.filter(user_id=user_id, app_code=app_code).delete()
        return
    if app_code not in await _active_app_codes():
        raise NotFoundException(message="应用目录不存在或已删除")
    await GitBranchFavoriteModel.get_or_create(user_id=user_id, app_code=app_code)


async def set_git_branch_favorite(user_id: int, branch_id: int, favorite: bool) -> None:
    """
    设置分支收藏状态
    :param user_id: 用户ID
    :param branch_id: 分支主键
    :param favorite: True收藏，False取消
    :raises NotFoundException: 分支不存在或已删除
    """
    async with in_transaction():
        # 锁定分支记录，防止查询后被删除
        branch = await GitBranchModel.filter(id=branch_id, state=0).select_for_update().only("id").first()
        if branch is None:
            raise NotFoundException(message="Git分支不存在或已删除")
        if favorite:
            await GitBranchFavoriteModel.get_or_create(user_id=user_id, branch_id=branch_id)
        else:
            await GitBranchFavoriteModel.filter(user_id=user_id, branch_id=branch_id).delete()
