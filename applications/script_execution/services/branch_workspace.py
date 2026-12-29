"""本机分支目录管理与文件校验"""

import json
import os
from contextlib import ExitStack, contextmanager
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Iterator
from uuid import UUID

from portalocker import Lock, LockFlags
from portalocker.exceptions import LockException

from applications.script_execution.schemas.git_scan_schema import GitScanResult, matches_import_name
from applications.script_execution.services.git_branch_dependencies import environment_ready, site_packages
from applications.script_execution.services.git_scan_service import GitScanError
from configure import PROJECT_CONFIG

_MANIFEST = ".forkrunner.json"
_REFRESH_REQUIRED = "本地脚本与分支提交不一致，请刷新分支后重试"


def execution_output_path(branch_name: str, script_id: int, celery_id: str) -> Path:
    """
    校验任务身份并生成与 Git 工作区分离的日志及产出相对路径。
    :param branch_name: 执行时的分支原名
    :param script_id: 已登记脚本的主键
    :param celery_id: Celery 任务的规范 UUID 字符串
    :return: 相对于 SCRIPT_EXECUTION_DIR 的任务目录
    :raises ValueError: 分支名称或任务标识无效
    """
    if not matches_import_name(branch_name) or script_id <= 0 or not celery_id or str(UUID(celery_id)) != celery_id:
        raise ValueError("执行目录标识无效")
    return Path("output_file") / branch_name / f"{script_id}_{celery_id}"


@contextmanager
def open_directory(name: str, parent: int | None = None) -> Iterator[int]:
    """
    读写执行结果时逐级打开目录，禁止跟随符号链接，退出时关闭描述符。
    :param name: 单级目录名，parent 为空时为根目录路径
    :param parent: 上一级目录的文件描述符
    :yields: 当前目录的文件描述符
    :raises OSError: 目录不存在、不是目录或为符号链接
    """
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def branch_workspace(name: str, *, refresh: bool = False, wait_seconds: int = 0) -> Iterator[Path]:
    """
    获取分支目录锁并提供目录路径，退出时自动释放锁
    :param name: 分支名，大小写必须与分支一致
    :param refresh: 为True时获取独占锁并允许创建目录
    :param wait_seconds: 获取锁的最长等待秒数
    :yields: 分支在本机的目录路径
    :raises GitScanError: 分支名、目录或锁异常
    """
    if not matches_import_name(name):
        raise GitScanError("分支名称无效")
    root = Path(PROJECT_CONFIG.SCRIPT_EXECUTION_DIR).resolve()
    branch = root / name
    key = sha256(name.encode()).hexdigest()
    mode = LockFlags.EXCLUSIVE if refresh else LockFlags.SHARED
    try:
        if refresh:
            root.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock = Lock(root / f".{key}.lock", timeout=wait_seconds, flags=mode | LockFlags.NON_BLOCKING)
        lock.acquire()
    except LockException:
        raise GitScanError("分支正在刷新或使用中，请稍后重试") from None
    except OSError:
        raise GitScanError("本地脚本目录不可用，请刷新分支或检查权限") from None
    try:
        if refresh:
            try:
                branch.mkdir(mode=0o700, exist_ok=True)
            except OSError:
                raise GitScanError("无法创建本地分支目录，请检查目录和权限") from None
        if not branch.is_dir() or branch.is_symlink():
            raise GitScanError(_REFRESH_REQUIRED)
        # 某些文件系统不区分大小写，再核对磁盘上的真实目录名。
        try:
            with os.scandir(root) as entries:
                exact_name = any(entry.name == name for entry in entries)
        except OSError:
            raise GitScanError("无法读取本地脚本目录，请检查权限") from None
        if not exact_name:
            raise GitScanError("本地目录与分支名的大小写冲突，请使用区分大小写的脚本目录")
        for item in (branch / ".venv", branch / "output_file", branch / _MANIFEST, branch / "requirements.txt"):
            if item.is_symlink():
                raise GitScanError("本地分支目录存在不安全的链接")
        # 将分支目录交给 with 内的调用方使用。
        yield branch
    finally:
        lock.release()


def publish_files(branch: Path, staging: Path, result: GitScanResult, rollback: ExitStack) -> None:
    """
    发布暂存的 Git 文件，跳过仓库根目录的 output_file，保留沙箱隔离挂载点
    :param branch: 本机分支目录，调用方需持有独占锁
    :param staging: 已准备好新文件的暂存目录
    :param result: 本次扫描结果
    :param rollback: 记录文件回滚动作的退出栈
    :raises GitScanError: 脚本路径、本地清单或文件冲突
    """
    source = staging / "source"
    manifest = branch / _MANIFEST
    previous = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
    tracked = previous.get("tracked", [])
    backup = staging / "previous"
    backup.mkdir()
    # 原有的仓库产出合并逻辑已停用，分支内只保留 NsJail 所需的目录。
    (branch / "output_file").mkdir(mode=0o700, exist_ok=True)
    files = [item.name for item in source.iterdir() if item.name != "output_file"]
    scripts = {}
    for script in result.scripts:
        relative = Path(script.script_path)
        if not relative.is_relative_to("scripts") or ".." in relative.parts:
            raise GitScanError("脚本路径必须位于分支根目录的 scripts 下")
        with (source / relative).open("rb") as stream:
            scripts[f"{script.owner_user}/{script.script_name}"] = [str(relative), file_digest(stream, "sha256").hexdigest()]
    (source / _MANIFEST).write_text(json.dumps({
        "sha": result.commit_sha, "tracked": files, "scripts": scripts,
    }, ensure_ascii=False), encoding="utf-8")
    # 先备份旧文件，回滚时按相反顺序恢复
    for name in [*tracked, _MANIFEST]:
        if not name or Path(name).name != name or name in {".", "..", ".venv", "output_file"}:
            raise GitScanError("本地分支清单无效")
        old = branch / name
        if old.exists() or old.is_symlink():
            saved = old.rename(backup / name)
            rollback.callback(saved.rename, old)
    for name in [*files, _MANIFEST]:
        target = branch / name
        if target.exists() or target.is_symlink():
            raise GitScanError("本地存在同名未登记文件，请检查分支目录")
        (source / name).rename(target)
        rollback.callback(target.rename, source / name)


def is_workspace_ready(branch: Path, commit: str, python_version: str, scripts: list[tuple[str, str]]) -> bool:
    """
    在共享锁内核对已发布的脚本、依赖声明和虚拟环境，解释器变更时禁止按相同提交复用
    :param branch: 已加锁的分支目录
    :param commit: 已确认与远端一致的提交号
    :param python_version: 分支登记的Python版本
    :param scripts: 数据库中有效脚本的所属人和文件名
    :return: 本地文件可以直接复用时返回True，缺失、损坏或无法读取时返回False
    """
    try:
        packages = site_packages(branch, python_version)
        if (not environment_ready(packages, python_version)
                or not (branch / "requirements.txt").is_file() or not (branch / "output_file").is_dir()):
            return False
        manifest = json.loads((branch / _MANIFEST).read_text(encoding="utf-8"))
        if manifest["sha"] != commit or len(manifest["scripts"]) != len(scripts):
            return False
        for owner, name in scripts:
            path, digest = resolve_script_entry(branch, commit, owner, name, manifest=manifest)
            with path.open("rb") as stream:
                if file_digest(stream, "sha256").hexdigest() != digest:
                    return False
        return True
    except (GitScanError, OSError, ValueError, TypeError, KeyError):
        return False


def resolve_script_entry(
    branch: Path, commit: str, owner: str, name: str, *, manifest: dict | None = None,
) -> tuple[Path, str]:
    """
    按提交号和脚本身份校验清单中的本地路径
    :param branch: 已加锁的分支目录
    :param commit: 预期提交号
    :param owner: 脚本所属人工号
    :param name: 脚本文件名
    :param manifest: 批量检查时复用同一把锁内读取的清单，省略时从磁盘读取
    :return: 脚本绝对路径和清单记录的内容摘要
    :raises GitScanError: 清单、提交号或脚本路径无效
    """
    try:
        if manifest is None:
            manifest = json.loads((branch / _MANIFEST).read_text(encoding="utf-8"))
        relative, digest = manifest["scripts"][f"{owner}/{name}"]
        path = branch / relative
        if (manifest["sha"] != commit or path.resolve() != path or not path.is_relative_to(branch / "scripts")
                or path.parent.name != owner or path.name != name or not path.is_file()):
            raise GitScanError(_REFRESH_REQUIRED)
        return path, digest
    except (OSError, ValueError, TypeError, KeyError):
        raise GitScanError(_REFRESH_REQUIRED) from None


def read_local_script(branch: Path, commit: str, owner: str, name: str) -> tuple[str, bytes]:
    """
    读取本机脚本源码并核对提交、路径和内容摘要
    :param branch: 已加锁的分支目录
    :param commit: 需要读取的提交号
    :param owner: 脚本所属人（工号）
    :param name: 脚本文件名
    :return: 仓库相对路径和源码字节
    :raises GitScanError: 源码不存在、版本不一致或超过1MiB
    """
    path, digest = resolve_script_entry(branch, commit, owner, name)
    try:
        with path.open("rb") as stream:
            # 多读一个字节，区分刚好1MiB和超限
            contents = stream.read(1024 * 1024 + 1)
        if len(contents) > 1024 * 1024:
            raise GitScanError("脚本源码超过 1 MiB")
        if sha256(contents).hexdigest() != digest:
            raise GitScanError(_REFRESH_REQUIRED)
        return path.relative_to(branch).as_posix(), contents
    except OSError:
        raise GitScanError(_REFRESH_REQUIRED) from None
