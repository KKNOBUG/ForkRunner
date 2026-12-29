"""脚本执行模块的路由入口。"""

from fastapi import APIRouter

from .git_branch_view import git_branch
from .git_scan_view import script_execution as git_scan
from .git_script_view import git_script
from .script_execution_history_view import execution_history
from .script_execution_result_view import execution_result
from .script_execution_submission_view import execution_submission

script_execution = APIRouter()
script_execution.include_router(git_scan)
script_execution.include_router(git_branch)
script_execution.include_router(git_script)
script_execution.include_router(execution_history)
script_execution.include_router(execution_submission)
script_execution.include_router(execution_result)
