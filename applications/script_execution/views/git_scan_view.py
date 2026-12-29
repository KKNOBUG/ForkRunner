"""Git 仓库分支扫描接口。"""

from fastapi import APIRouter

from applications.script_execution.schemas.git_scan_schema import GitScanRequest
from applications.script_execution.services.git_scan_service import (
    GitScanError, GitScanInputError, list_git_branches, scan_git_branch,
)
from configure import PROJECT_CONFIG
from core.responses import BaseResponse, FailureResponse, ParameterResponse, SuccessResponse

script_execution = APIRouter()


@script_execution.get("/repository/branches_list", summary="查询 Git 仓库全部分支")
def get_repository_branches() -> BaseResponse:
    """查询仓库全部远端分支。

    :return: 分支列表
    """
    try:
        branches = list_git_branches(PROJECT_CONFIG.SCRIPT_EXECUTION_GIT_REPO.get_secret_value())
    except GitScanError as error:
        return FailureResponse(message=str(error))
    return SuccessResponse(message="查询成功", data=[branch.model_dump() for branch in branches], total=len(branches))


# 使用同步函数，让 FastAPI 在线程池中执行较慢的 Git 命令。
@script_execution.post("/branch/scan_query", summary="扫描 Python 脚本分支")
def scan_branch(scan_in: GitScanRequest) -> BaseResponse:
    """扫描指定分支并返回脚本清单。

    :param scan_in: 待扫描的分支名
    :return: 扫描结果
    """
    try:
        result = scan_git_branch(PROJECT_CONFIG.SCRIPT_EXECUTION_GIT_REPO.get_secret_value(), scan_in.branch_name)
    except GitScanInputError as error:
        return ParameterResponse(message=str(error))
    except GitScanError as error:
        return FailureResponse(message=str(error))
    return SuccessResponse(message="扫描成功", data=result.model_dump())
