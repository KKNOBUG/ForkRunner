"""Git分支登记、刷新与收藏接口"""

import re

from fastapi import APIRouter, Path, Query, Request

from applications.script_execution.schemas.git_branch_schema import (
    GitApplicationFavoriteUpdate, GitBranchCreateRequest, GitBranchFavoriteUpdate, GitBranchRefreshResult,
)
from applications.script_execution.services.git_branch_favorite_service import (
    list_git_app_favorites, list_git_branch_favorites, set_git_app_favorite, set_git_branch_favorite,
)
from applications.script_execution.services.git_branch_service import (
    create_git_branch, list_registered_git_branches, refresh_git_branch,
)
from applications.script_execution.services.git_scan_service import GitScanError
from applications.user.models.user_model import User
from core.exceptions import DataAlreadyExistsException, NotFoundException, ParameterException
from core.responses import (
    BaseResponse, DataAlreadyExistsResponse, FailureResponse, ForbiddenResponse, NotFoundResponse, ParameterResponse,
    SuccessResponse,
)
from services import DependAuth, get_current_username
from services.data_scope import get_tag_scope

git_branch = APIRouter()


def _refresh_response(result: GitBranchRefreshResult, message: str) -> BaseResponse:
    """
    把分支刷新结果转换为统一响应
    :param result: 刷新结果
    :param message: 成功提示
    :return: 统一响应
    """
    data = result.model_dump(mode="json")
    if result.error_message is not None:
        return FailureResponse(message=result.error_message, data=data)
    return SuccessResponse(message=message, data=data)


@git_branch.get("/branch/list", summary="查询已登记Git分支及脚本")
async def list_registered_branches(
    request: Request,
    include_execution: bool = Query(False, description="是否附带当前用户最近一次执行"),
    include_tags: bool = Query(False, description="是否附带脚本所属应用和标签"),
    current_user: User = DependAuth,
) -> BaseResponse:
    """
    查询已登记的分支及其脚本
    :param request: 用于解析应用和标签可见范围的当前请求
    :param include_execution: 是否附带当前用户每个脚本的最近一次执行
    :param include_tags: 是否附带可见的应用和标签
    :param current_user: 当前登录用户
    :return: 分支列表
    """
    scope = await get_tag_scope(request, current_user) if include_tags else None
    branches = await list_registered_git_branches(current_user.id if include_execution else None, scope)
    excluded = {}
    script_fields = set()
    if not include_execution:
        script_fields.add("latest_execution")
    if not include_tags:
        excluded.update(project_id=True, project_name=True)
        script_fields.add("script_tags")
    if script_fields:
        excluded["scripts"] = {"__all__": script_fields}
    response = SuccessResponse(
        data=[branch.model_dump(mode="json", exclude=excluded) for branch in branches], total=len(branches),
    )
    if include_execution or include_tags:
        response.headers["Cache-Control"] = "no-store"
    return response


@git_branch.get("/branch/favorites_list", summary="查询当前用户的分支和应用收藏")
async def list_branch_favorites(current_user: User = DependAuth, include_apps: bool = False) -> BaseResponse:
    """
    查询当前用户的收藏
    :param current_user: 当前登录用户
    :param include_apps: 是否同时返回应用和分支两类收藏
    :return: 默认返回分支 ID 列表，包含应用时另按字段返回分支 ID 和应用编号
    """
    branch_ids = await list_git_branch_favorites(current_user.id)
    if include_apps:
        app_codes = await list_git_app_favorites(current_user.id)
        response = SuccessResponse(
            data={"branch_ids": branch_ids, "app_codes": app_codes}, total=len(branch_ids) + len(app_codes),
        )
    else:
        response = SuccessResponse(data=branch_ids, total=len(branch_ids))
    response.headers["Cache-Control"] = "no-store"
    return response


@git_branch.post("/branch/application/favorite/update", summary="设置当前用户的一级应用收藏")
async def update_app_favorite(favorite_in: GitApplicationFavoriteUpdate, current_user: User = DependAuth) -> BaseResponse:
    """
    设置当前用户的应用收藏状态
    :param favorite_in: 应用编号和收藏状态
    :param current_user: 当前登录用户
    :return: 设置结果
    """
    try:
        await set_git_app_favorite(current_user.id, favorite_in.app_code, favorite_in.favorite)
    except NotFoundException as error:
        return NotFoundResponse(message=str(error.message))
    return SuccessResponse(data=favorite_in.model_dump())


@git_branch.post("/branch/{branch_id}/favorite/update", summary="设置当前用户的 Git 分支收藏")
async def update_branch_favorite(
    favorite_in: GitBranchFavoriteUpdate,
    branch_id: int = Path(..., ge=1, le=2**63 - 1, description="已登记的 Git 分支 ID"),
    current_user: User = DependAuth,
) -> BaseResponse:
    """
    设置当前用户的分支收藏状态
    :param favorite_in: 收藏状态
    :param branch_id: 分支主键
    :param current_user: 当前登录用户
    :return: 设置结果
    """
    try:
        await set_git_branch_favorite(current_user.id, branch_id, favorite_in.favorite)
    except NotFoundException as error:
        return NotFoundResponse(message=str(error.message))
    return SuccessResponse(data={"branch_id": branch_id, "favorite": favorite_in.favorite})


@git_branch.post("/branch/create", summary="创建并首次刷新Git分支")
async def create_branch(branch_in: GitBranchCreateRequest) -> BaseResponse:
    """
    仅允许admin和纯数字账号指定Python版本、登记分支并执行首次刷新
    :param branch_in: 分支名和Python版本
    :return: 首次刷新结果或拒绝登记的原因
    """
    username = get_current_username()
    if username != "ADMIN" and not re.fullmatch(r"[0-9]+", username or ""):
        return ForbiddenResponse(message="当前账号无权选择Python版本及保存分支。")
    try:
        result = await create_git_branch(branch_in.branch_name, branch_in.python_version, username)
    except ParameterException as error:
        return ParameterResponse(message=str(error.message))
    except DataAlreadyExistsException as error:
        return DataAlreadyExistsResponse(message=str(error.message))
    except GitScanError as error:
        return FailureResponse(message=str(error))
    return _refresh_response(result, "分支创建并刷新成功")


@git_branch.post("/branch/{branch_id}/refresh_update", summary="刷新Git分支脚本和依赖")
async def refresh_branch(branch_id: int = Path(..., ge=1, description="已登记的Git分支ID")) -> BaseResponse:
    """
    核对远端提交和本地工作区，按需更新指定分支的脚本和依赖。
    :param branch_id: 分支主键
    :return: 刷新结果
    """
    try:
        result = await refresh_git_branch(branch_id, get_current_username())
    except NotFoundException as error:
        return NotFoundResponse(message=str(error.message))
    except GitScanError as error:
        return FailureResponse(message=str(error))
    return _refresh_response(result, "分支刷新成功")
