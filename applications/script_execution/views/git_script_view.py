"""脚本标签配置、历史脚本删除和源码预览接口。"""

from fastapi import APIRouter, Path

from applications.script_execution.schemas.git_script_schema import GitScriptTagsUpdate
from applications.script_execution.services.git_scan_service import GitScanError
from applications.script_execution.services.git_script_service import (
    get_git_script_source, hide_history_script, update_git_script_tags,
)
from core.exceptions import NoPermissionException, NotFoundException, ParameterException
from core.responses import (
    BaseResponse, FailureResponse, ForbiddenResponse, NotFoundResponse, ParameterResponse, SuccessResponse,
)
from services import DataScope, DependTagScope, get_current_username

git_script = APIRouter()


@git_script.post("/script/tags/update", summary="覆盖同一应用内的 Python 脚本标签")
async def update_script_tags(payload: GitScriptTagsUpdate, scope: DataScope = DependTagScope) -> BaseResponse:
    """为所选脚本保存同一组标签。

    :param payload: 脚本和标签 ID 列表
    :param scope: 当前用户的数据权限
    :return: 保存成功或整批未写入的原因
    """
    try:
        await update_git_script_tags(payload, get_current_username(), scope)
    except NotFoundException as error:
        return NotFoundResponse(message=str(error.message))
    except ParameterException as error:
        return ParameterResponse(message=str(error.message))
    return SuccessResponse(message="标签配置成功")


@git_script.post("/script/{script_id}/delete", summary="删除历史 Python 脚本")
async def delete_script(script_id: int = Path(..., ge=1, le=2**63 - 1, description="历史脚本 ID")) -> BaseResponse:
    """使用当前登录账号将历史脚本从所有用户的列表中隐藏。

    :param script_id: 待删除的历史脚本主键
    :return: 已隐藏的脚本 ID，或脚本不存在、无权限、状态不符的提示
    """
    try:
        await hide_history_script(script_id, get_current_username())
    except NotFoundException as error:
        return NotFoundResponse(message=str(error.message))
    except NoPermissionException as error:
        return ForbiddenResponse(message=str(error.message))
    except ParameterException as error:
        return ParameterResponse(message=str(error.message))
    return SuccessResponse(data={"script_id": script_id}, message="历史脚本已删除")


@git_script.get("/script/{script_id}/source_get", summary="查询已同步 Python 脚本源码")
async def script_source(script_id: int = Path(..., ge=1, le=2**63 - 1, description="已登记的脚本 ID")) -> BaseResponse:
    """查询已同步脚本的源码和版本信息。

    :param script_id: 脚本主键
    :return: 源码、路径和版本信息
    """
    try:
        source = await get_git_script_source(script_id)
    except NotFoundException as error:
        return NotFoundResponse(message=str(error.message))
    except GitScanError as error:
        return FailureResponse(message=str(error))
    response = SuccessResponse(data=source.model_dump(mode="json"))
    response.headers["Cache-Control"] = "no-store"
    return response
