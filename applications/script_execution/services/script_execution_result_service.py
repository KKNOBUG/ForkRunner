"""脚本执行结果读取与下载"""

import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import BinaryIO
from zipfile import ZIP_DEFLATED, ZipFile

from applications.script_execution.models.script_execution_record_model import (
    ScriptExecutionRecordModel, ScriptExecutionStatus as Status,
)
from applications.script_execution.schemas.script_execution_result_schema import (
    ExecutionDetail, ExecutionFile, ExecutionTerminal, LogPreview,
)
from applications.script_execution.services.branch_workspace import execution_output_path, open_directory
from configure import PROJECT_CONFIG
from core.exceptions import NotFoundException

_PREVIEW_BYTES = 64 * 1024
# 与 NsJail 的标准输出上限一致，防止大文件一次性读入内存。
_STDOUT_LIMIT = 10 << 20
_LOGS = ("stdout.log", "stderr.log")


class ResultUnavailable(Exception):
    """执行结果尚不可读取或目录不安全"""


async def get_execution(execution_id: int, operator_id: int) -> ScriptExecutionRecordModel:
    """
    查询当前用户的终态执行记录
    :param execution_id: 执行记录ID
    :param operator_id: 当前用户ID
    :return: 已结束的执行记录
    :raises NotFoundException: 记录不存在、非本人提交或脚本已手动隐藏
    :raises ResultUnavailable: 任务仍在排队或运行
    """
    record = await ScriptExecutionRecordModel.filter(
        id=execution_id, operator_user_id=operator_id, script__is_hidden=False,
    ).first()
    if record is None:
        raise NotFoundException(message="执行记录不存在或已删除")
    if record.status in (Status.PENDING, Status.RUNNING):
        raise ResultUnavailable("任务尚未结束，请稍后查看")
    return record


@contextmanager
def _task_directory(record: ScriptExecutionRecordModel) -> Iterator[int | None]:
    """
    按任务身份重新生成统一产出路径，校验执行记录后逐级打开目录
    :param record: 执行记录
    :yields: 任务目录描述符；目录不存在时为None
    :raises ResultUnavailable: 记录路径与任务不匹配
    """
    if not record.log_path:
        yield None
        return
    try:
        relative = execution_output_path(record.branch_name, record.script_id, record.celery_id)
    except ValueError:
        raise ResultUnavailable("执行目录与记录不匹配") from None
    if record.log_path != relative.as_posix():
        raise ResultUnavailable("执行目录与记录不匹配")
    # 退出ExitStack时按逆序关闭所有已打开的目录
    with ExitStack() as stack:
        try:
            parent = stack.enter_context(open_directory(str(Path(PROJECT_CONFIG.SCRIPT_EXECUTION_DIR).resolve())))
            for part in relative.parts:
                parent = stack.enter_context(open_directory(part, parent))
        except FileNotFoundError:
            parent = None
        yield parent


def _open_file(parent: int, name: str) -> BinaryIO:
    """
    从已打开的目录中打开普通文件
    :param parent: 目录文件描述符
    :param name: 文件名
    :return: 二进制文件流，调用方负责关闭
    :raises ResultUnavailable: 文件不是普通文件或存在多个硬链接
    """
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ResultUnavailable("执行目录包含不支持的文件")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _outputs(parent: int, prefix: str = "") -> Iterator[tuple[str, BinaryIO]]:
    """
    递归遍历产出目录，产出相对路径和文件流
    :param parent: 产出目录文件描述符
    :param prefix: 子目录前缀
    :yields: 相对路径和对应的文件流
    :raises ResultUnavailable: 文件名或文件类型不安全
    """
    with os.scandir(parent) as entries:
        for entry in entries:
            name = entry.name
            if not name.isprintable() or "\\" in name or ":" in name:
                raise ResultUnavailable("产出文件名不符合下载要求")
            path = prefix + name
            if entry.is_dir(follow_symlinks=False):
                with open_directory(name, parent) as child:
                    # 递归遍历子目录，yieldfrom将内部文件逐项交给调用方
                    yield from _outputs(child, path + "/")
            else:
                with _open_file(parent, name) as stream:
                    yield path, stream


def _files(
    record: ScriptExecutionRecordModel, logs: bool, *, stdout_only: bool = False,
) -> Iterator[tuple[str, BinaryIO]]:
    """
    按需遍历执行日志或产出文件
    :param record: 执行记录
    :param logs: 为True时读取日志，否则读取产出文件
    :param stdout_only: 为True时只读取标准输出
    :yields: 文件名和文件流
    """
    with _task_directory(record) as task:
        if task is None:
            return
        if logs:
            for name in ("stdout.log",) if stdout_only else _LOGS:
                try:
                    stream = _open_file(task, name)
                except FileNotFoundError:
                    continue
                with stream:
                    yield name, stream
        elif record.status == Status.SUCCESS:
            with ExitStack() as stack:
                try:
                    root = stack.enter_context(open_directory("files", task))
                except FileNotFoundError:
                    return
                yield from _outputs(root)


def execution_detail(record: ScriptExecutionRecordModel) -> ExecutionDetail:
    """
    生成包含产出文件清单的执行详情
    :param record: 已通过权限校验的执行记录
    :return: 执行详情模型
    """
    items = [
        ExecutionFile(file_id=sha256(path.encode()).hexdigest(), path=path, size=os.fstat(stream.fileno()).st_size)
        for path, stream in _files(record, logs=False)
    ]
    return ExecutionDetail(
        id=record.id, commit_sha=record.commit_sha, status=record.status, created_time=record.created_time,
        end_time=record.end_time, branch_name=record.branch_name, script_name=record.script_name,
        error_message=record.error_message, files=sorted(items, key=lambda item: item.path),
    )


def execution_terminal(record: ScriptExecutionRecordModel, full_stdout: bool = False) -> ExecutionTerminal:
    """
    读取执行日志预览
    :param record: 执行记录
    :param full_stdout: 为True时读取完整标准输出
    :return: 标准输出、错误输出和失败原因
    :raises ResultUnavailable: 完整标准输出超过10MiB
    """
    limit = _STDOUT_LIMIT if full_stdout else _PREVIEW_BYTES
    previews = {}
    for name, stream in _files(record, logs=True, stdout_only=full_stdout):
        size = stream.seek(0, os.SEEK_END)
        if full_stdout and size > limit:
            raise ResultUnavailable("标准输出超过10MiB，请下载日志查看")
        stream.seek(max(0, size - limit))
        previews[name] = LogPreview(
            text=stream.read(limit).decode("utf-8", errors="replace"),
            size=size, truncated=size > limit,
        )
    return ExecutionTerminal(
        error_message=None if full_stdout else record.error_message,
        stdout=previews.get("stdout.log"), stderr=previews.get("stderr.log"),
    )


def prepare_download(record: ScriptExecutionRecordModel, logs: bool, file_id: str | None) -> tuple[str, BinaryIO]:
    """
    准备单个文件或 ZIP 压缩包供下载
    :param record: 执行记录
    :param logs: 为True时打包日志，否则打包产出文件
    :param file_id: 可选的单个产出文件标识
    :return: 附件名和文件流
    :raises ResultUnavailable: 指定文件不存在或没有可下载内容
    """
    if file_id is not None:
        for path, stream in _files(record, logs=False):
            if sha256(path.encode()).hexdigest() == file_id:
                # 循环会关闭原文件流，复制文件描述符供响应继续读取
                return Path(path).name, os.fdopen(os.dup(stream.fileno()), "rb")
        raise ResultUnavailable("产出文件不存在或已移除")

    archive = SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
            for path, stream in _files(record, logs):
                with bundle.open(path, "w") as target:
                    shutil.copyfileobj(stream, target)
            if not bundle.filelist:
                raise ResultUnavailable("暂无可下载的日志" if logs else "暂无产出文件")
        archive.seek(0)
        return f"execution-{record.id}-{'logs' if logs else 'files'}.zip", archive
    except BaseException:
        archive.close()
        raise
