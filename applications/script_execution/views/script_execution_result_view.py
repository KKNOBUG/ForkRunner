"""脚本执行详情、日志和下载接口。"""

from typing import Annotated, BinaryIO, Literal
from urllib.parse import quote

from fastapi import APIRouter, Path, Query, Response
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from applications.script_execution.services.script_execution_result_service import (
    ResultUnavailable, execution_detail, execution_terminal, get_execution, prepare_download,
)
from applications.user.models.user_model import User
from core.exceptions import NotFoundException
from core.responses import FailureResponse, NotFoundResponse, SuccessResponse
from services import DependAuth

execution_result = APIRouter(prefix="/execution/{execution_id}")
ExecutionId = Annotated[int, Path(ge=1, le=2**63 - 1, description="执行记录 ID")]


def _attachment(name: str, stream: BinaryIO, archive: bool) -> StreamingResponse:
    """构造流式下载响应。

    :param name: 下载文件名
    :param stream: 待发送的文件流
    :param archive: 是否为 ZIP 压缩包
    :return: 流式响应
    """
    encoded = quote(name, safe="")
    return StreamingResponse(
        iter(lambda: stream.read(64 * 1024), b""),
        media_type="application/zip" if archive else "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=utf-8''{encoded}",
            "filename": encoded, "X-Content-Type-Options": "nosniff",
        },
        background=BackgroundTask(stream.close),
    )


async def _result(
    execution_id: int, user: User, kind: Literal["detail", "terminal", "logs", "files"], file_id: str | None = None,
    *, full_stdout: bool = False,
) -> Response:
    """校验执行记录归属并返回详情、日志或下载内容。

    :param execution_id: 执行记录 ID
    :param user: 当前登录用户
    :param kind: 返回内容类型
    :param file_id: 可选的单个产出文件标识
    :param full_stdout: 是否只读取完整标准输出
    :return: 响应对象
    """
    try:
        record = await get_execution(execution_id, user.id)
        if kind in ("detail", "terminal"):
            if kind == "terminal":
                result = await run_in_threadpool(execution_terminal, record, full_stdout)
            else:
                result = await run_in_threadpool(execution_detail, record)
            response = SuccessResponse(data=result.model_dump(mode="json"))
        else:
            name, stream = await run_in_threadpool(prepare_download, record, kind == "logs", file_id)
            response = _attachment(name, stream, archive=file_id is None)
    except NotFoundException as error:
        response = NotFoundResponse(message=error.message)
    except ResultUnavailable as error:
        response = FailureResponse(message=str(error))
    except (OSError, ValueError):
        response = FailureResponse(message="无法读取执行结果，请检查文件是否可用")
    response.headers["Cache-Control"] = "no-store"
    return response


@execution_result.get("/detail_get", summary="查询执行详情及产出清单")
async def detail(execution_id: ExecutionId, current_user: User = DependAuth) -> Response:
    """查询执行详情和产出清单。

    :param execution_id: 执行记录 ID
    :param current_user: 当前登录用户
    :return: 执行详情
    """
    return await _result(execution_id, current_user, "detail")


@execution_result.get("/terminal_get", summary="查看执行终端")
async def terminal(
    execution_id: ExecutionId, current_user: User = DependAuth,
    full_stdout: Annotated[bool, Query(description="只读取完整标准输出")] = False,
) -> Response:
    """查看执行终端日志。

    :param execution_id: 执行记录 ID
    :param current_user: 当前登录用户
    :param full_stdout: 是否读取完整标准输出
    :return: 默认返回日志预览，按需仅返回完整标准输出
    """
    return await _result(execution_id, current_user, "terminal", full_stdout=full_stdout)


@execution_result.get("/logs/download", summary="下载执行日志")
async def download_logs(execution_id: ExecutionId, current_user: User = DependAuth) -> Response:
    """下载执行日志压缩包。

    :param execution_id: 执行记录 ID
    :param current_user: 当前登录用户
    :return: ZIP 附件响应
    """
    return await _result(execution_id, current_user, "logs")


@execution_result.get("/files/download", summary="下载脚本产出")
async def download_files(
    execution_id: ExecutionId, current_user: User = DependAuth,
    file_id: str | None = Query(None, pattern="^[a-f0-9]{64}$", description="产出清单中的文件标识"),
) -> Response:
    """下载脚本产出文件。

    :param execution_id: 执行记录 ID
    :param current_user: 当前登录用户
    :param file_id: 可选的单个文件标识；为空时下载全部产出
    :return: 单个文件或 ZIP 附件响应
    """
    return await _result(execution_id, current_user, "files", file_id)
