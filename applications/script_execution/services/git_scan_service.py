"""Git分支扫描：列出分支、校验目录并读取指定提交的脚本"""

import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, NewType

from applications.script_execution.schemas.git_scan_schema import (
    COMMIT_SHA_PATTERN, OWNER_PATTERN, GitBranchEntry, GitScanResult, GitScriptEntry, matches_import_name,
)

_BRANCH_REF_PREFIX = "refs/heads/"
_REQUIREMENTS_PATH = "requirements.txt"
_REGULAR_FILE_MODES = {b"100644", b"100755"}
_GIT_TIMEOUT_SECONDS = 30
_MAX_REQUIREMENTS_BYTES = 64 * 1024
GitBranchRef = NewType("GitBranchRef", str)


class GitScanError(RuntimeError):
    """Git仓库配置或命令执行失败"""


class GitScanInputError(GitScanError):
    """分支名或仓库目录不符合导入规则"""


class GitBranchMissingError(GitScanError):
    """远端查询成功且找不到指定分支，刷新服务据此保留历史分支"""


def _run_git(
    git_dir: Path, *args: str, failure_message: str, failure_type: type[GitScanError] = GitScanError,
    output: BinaryIO | None = None,
) -> bytes:
    """
    在临时Git目录执行Git命令
    :param git_dir: 临时Git目录
    :param args: Git子命令及其参数
    :param failure_message: 失败时返回给用户的提示
    :param failure_type: Git命令失败时抛出的异常类型
    :param output: 可选的输出流；传入时直接写入文件流
    :return: 标准输出字节；传入output时返回空字节串
    :raises GitScanError: Git启动失败、超时或命令返回非零
    """
    try:
        result = subprocess.run(
            ["git", "--literal-pathspecs", "-c", f"core.hooksPath={os.devnull}", *args],
            cwd=git_dir,
            env={**os.environ, "GIT_DIR": str(git_dir), "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            stdout=output if output is not None else subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=True,
        )
    except subprocess.TimeoutExpired:
        raise GitScanError(f"{failure_message}（Git 操作超时）") from None
    except subprocess.CalledProcessError:
        raise failure_type(failure_message) from None
    except OSError:
        raise GitScanError("无法启动Git，请检查服务器的Git安装和运行环境") from None
    return result.stdout or b""


def _read_tree_entries(tree: bytes) -> dict[str, bytes]:
    """
    把git ls-tree -z的输出解析为“路径 → Git文件模式”的映射
    :param tree: git ls-tree -z的原始输出
    :return: 仓库相对路径到文件模式的映射
    :raises GitScanInputError: 路径无法按UTF-8解码
    """
    entries = {}
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        header, _, raw_path = entry.partition(b"\t")
        mode = header.split(b" ", 1)[0]
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            raise GitScanInputError("Git文件树存在无法按UTF-8读取的路径") from None
        entries[path] = mode
    return entries


@contextmanager
def _fetch_temporary_repository(
    repository: str, ref: GitBranchRef, *, failure_message: str,
) -> Iterator[Path]:
    """
    浅拉取指定分支，仅在拉取失败时复查远端引用
    :param repository: Git仓库地址
    :param ref: 已校验的完整分支引用
    :param failure_message: 拉取失败时的提示
    :yields: 临时裸仓库路径，退出上下文后自动清理
    :raises GitBranchMissingError: 远端已无该分支
    :raises GitScanError: 初始化、拉取或查询远端失败
    """
    with TemporaryDirectory(prefix="script-execution-git-") as directory:
        git_dir = Path(directory)
        _run_git(
            git_dir, "init", "--bare", "--template=",
            failure_message="初始化临时Git仓库失败",
        )
        try:
            _run_git(
                git_dir, "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", "--", repository, ref,
                failure_message=failure_message,
            )
        except GitScanError:
            # 查询失败会直接抛出异常，只有查询成功且没有匹配的分支才能标记历史
            remote = _run_git(
                git_dir, "ls-remote", "--heads", "--", repository, ref,
                failure_message="无法确认远端分支是否存在，请检查仓库访问配置后重试",
            )
            if not remote:
                raise GitBranchMissingError("远端分支已被删除或改名") from None
            raise
        yield git_dir


def _list_tree_entries(git_dir: Path, revision: str) -> dict[str, bytes]:
    """
    列出指定提交的全部路径和Git文件模式
    :param git_dir: 临时Git目录
    :param revision: 提交号或引用
    :return: 相对路径到文件模式的映射
    :raises GitScanError: 读取目录失败
    """
    # 直接读取仓库根目录，按约定查找 scripts 和 requirements.txt。
    tree = _run_git(
        git_dir, "ls-tree", "-r", "-t", "-z", "--full-tree", revision, "--",
        failure_message="读取分支文件树失败",
    )
    return _read_tree_entries(tree)


def _read_git_blob(
    git_dir: Path, commit_sha: str, path: str, *, description: str, max_bytes: int,
    limit_message: str, limit_error: type[GitScanError] = GitScanError,
) -> bytes:
    """
    读取指定提交中的文件内容，并限制文件大小
    :param git_dir: 临时Git目录
    :param commit_sha: 提交号
    :param path: 仓库内的相对路径
    :param description: 文件类型描述，用于错误提示
    :param max_bytes: 允许的最大字节数
    :param limit_message: 超限时的错误信息
    :param limit_error: 超限时抛出的异常类型
    :return: 文件原始字节
    :raises GitScanError: Git读取失败
    """
    blob = f"{commit_sha}:{path}"
    size = _run_git(git_dir, "cat-file", "-s", blob, failure_message=f"读取{description}大小失败")
    if int(size) > max_bytes:
        raise limit_error(limit_message)
    return _run_git(git_dir, "cat-file", "blob", blob, failure_message=f"读取{description}失败")


def validate_import_branch_name(branch_name: str) -> GitBranchRef:
    """
    校验应用编号、可选业务名和Git引用格式，保留编号的大小写和前导零
    :param branch_name: 分支名
    :return: 形如refs/heads/<branch_name>的引用
    :raises GitScanInputError: 分支名不符合项目规则或Git引用格式
    """
    if not matches_import_name(branch_name):
        raise GitScanInputError(
            "Git分支名不合法，请使用应用编号或应用编号-业务名"
            "应用编号仅支持英文字母、数字和英文句点（.），区分大小写。句点不能出现在首尾或连续使用"
        )
    ref = f"{_BRANCH_REF_PREFIX}{branch_name}"
    with TemporaryDirectory(prefix="script-execution-git-") as directory:
        _run_git(
            Path(directory), "check-ref-format", ref,
            failure_message="Git分支名不合法", failure_type=GitScanInputError,
        )
    return GitBranchRef(ref)


def _import_error(entries: dict[str, bytes]) -> str | None:
    """
    检查分支根目录下的scripts目录和requirements.txt
    :param entries: 提交的文件清单
    :return: 第一项不符合要求的说明；都符合时返回None
    """
    if entries.get("scripts") != b"040000":
        return "分支根目录缺少目录scripts"
    if entries.get(_REQUIREMENTS_PATH) not in _REGULAR_FILE_MODES:
        return f"分支根目录缺少普通文件{_REQUIREMENTS_PATH}"
    return None


def _script_entry(path: str, mode: bytes) -> GitScriptEntry | None:
    """
    把符合规则的Git路径转换成脚本清单项
    :param path: 相对仓库根的路径
    :param mode: Git文件模式
    :return: 脚本清单项；不是合法脚本时返回None
    """
    if mode not in _REGULAR_FILE_MODES or not path.startswith("scripts/") or not path.endswith(".py"):
        return None
    owner_user, script_name = path.rsplit("/", 2)[-2:]
    if not re.fullmatch(OWNER_PATTERN, owner_user):
        return None
    return GitScriptEntry(script_name=script_name, owner_user=owner_user, script_path=path)


def _export_branch(
    git_dir: Path, sha: str, entries: dict[str, bytes], destination: Path, requirements: bytes,
) -> None:
    """
    把指定提交中的目录和普通文件导出到临时目录
    :param git_dir: 临时Git目录
    :param sha: 提交号
    :param entries: 提交的文件清单
    :param destination: 导出目标目录
    :raises GitScanInputError: 存在不安全路径、保留目录、链接或子模块
    """
    for path, mode in entries.items():
        parts = path.split("/")
        if (any(part in ("", ".", "..") or "\\" in part for part in parts)
                or parts[0].casefold() in {".venv", ".git", ".forkrunner.json"}
                or (parts[0].casefold() == "output_file" and parts[0] != "output_file")):
            raise GitScanInputError("分支包含不安全的路径或占用本地保留目录")
        target = destination.joinpath(*parts)
        if mode == b"040000":
            target.mkdir()
        elif mode in _REGULAR_FILE_MODES:
            if parts == ["output_file"]:
                raise GitScanInputError("output_file必须是目录")
            with target.open("xb") as stream:
                if path == _REQUIREMENTS_PATH:
                    stream.write(requirements)
                else:
                    _run_git(git_dir, "cat-file", "blob", f"{sha}:{path}", output=stream, failure_message="写入分支文件失败")
        else:
            raise GitScanInputError("分支不能包含符号链接或子模块")


def _inspect_git_branch(
    repository: str, branch_ref: GitBranchRef, read_requirements: bool, destination: Path | None = None,
) -> tuple[GitScanResult, bytes]:
    """
    读取分支的一次提交，生成脚本清单和依赖声明
    :param repository: Git仓库地址
    :param branch_ref: 已校验的完整分支引用
    :param read_requirements: 是否读取requirements.txt
    :param destination: 可选的导出目录
    :return: 扫描结果和依赖文件字节；不读取依赖时字节串为空
    :raises GitScanInputError: 目录结构不符合约定
    :raises GitScanError: Git访问或读取失败
    """
    if not repository:
        raise GitScanError("未配置SCRIPT_EXECUTION_GIT_REPO")
    branch_name = branch_ref.removeprefix(_BRANCH_REF_PREFIX)
    with _fetch_temporary_repository(
        repository, branch_ref, failure_message="拉取Git分支失败，请检查分支是否存在及仓库访问配置",
    ) as git_dir:
        # 固定本次拉取的提交号，后续目录、依赖和导出都使用同一版本
        commit_sha = _run_git(
            git_dir, "rev-parse", "--verify", "FETCH_HEAD^{commit}", failure_message="获取分支提交SHA失败",
        ).decode("ascii").strip()
        entries = _list_tree_entries(git_dir, commit_sha)
        if error := _import_error(entries):
            raise GitScanInputError(error)
        scripts = [script for path in sorted(entries) if (script := _script_entry(path, entries[path]))]
        result = GitScanResult(
            branch_name=branch_name, commit_sha=commit_sha, requirements_path=_REQUIREMENTS_PATH, scripts=scripts,
        )
        requirements = b""
        if read_requirements or destination is not None:
            requirements = _read_git_blob(
                git_dir, commit_sha, _REQUIREMENTS_PATH, description="依赖声明", max_bytes=_MAX_REQUIREMENTS_BYTES,
                limit_message="requirements.txt不能超过64KiB", limit_error=GitScanInputError,
            )
        if destination is not None:
            _export_branch(git_dir, commit_sha, entries, destination, requirements)
        return result, requirements


def scan_git_branch(repository: str, branch_name: str) -> GitScanResult:
    """
    扫描分支并返回脚本清单，不更新本地分支
    :param repository: Git仓库地址
    :param branch_name: 分支名
    :return: 提交号、脚本清单和依赖文件路径
    :raises GitScanInputError: 分支名或目录不合规
    :raises GitScanError: 拉取或读取失败
    """
    branch_ref = validate_import_branch_name(branch_name)
    result, _ = _inspect_git_branch(repository, branch_ref, read_requirements=False)
    return result


def read_git_branch_requirements(
    repository: str, branch_name: str, *, branch_ref: GitBranchRef | None = None, destination: Path | None = None,
) -> tuple[GitScanResult, bytes]:
    """
    刷新时读取分支脚本清单和依赖文件
    :param repository: Git仓库地址
    :param branch_name: 分支名
    :param branch_ref: 可复用的已校验分支引用
    :param destination: 可选的导出目录
    :return: 扫描结果和requirements.txt字节
    :raises GitScanInputError: 目录不合规或依赖文件过大
    :raises GitScanError: 拉取或读取失败
    """
    if branch_ref is None or branch_ref != f"{_BRANCH_REF_PREFIX}{branch_name}":
        branch_ref = validate_import_branch_name(branch_name)
    return _inspect_git_branch(repository, branch_ref, read_requirements=True, destination=destination)


def get_remote_branch_sha(repository: str, ref: GitBranchRef) -> str:
    """
    只查询目标分支的提交号，按完整引用区分大小写和同名后缀
    :param repository: 服务端配置的仓库地址
    :param ref: 已校验的完整分支引用
    :return: 远端分支的完整提交号
    :raises GitBranchMissingError: 查询成功但没有该分支
    :raises GitScanError: 仓库未配置、查询失败或返回的提交号无效
    """
    if not repository:
        raise GitScanError("未配置SCRIPT_EXECUTION_GIT_REPO")
    with TemporaryDirectory(prefix="script-execution-git-") as directory:
        refs = _run_git(
            Path(directory), "ls-remote", "--heads", "--", repository, ref, failure_message="查询远端分支提交失败",
        )
    for line in refs.splitlines():
        sha, _, name = line.partition(b"\t")
        if not name.startswith(b"refs/heads/") or not re.fullmatch(COMMIT_SHA_PATTERN.encode(), sha):
            raise GitScanError("远端分支引用无效")
        if name == ref.encode():
            return sha.decode("ascii")
    raise GitBranchMissingError("远端分支已被删除或改名")


def list_git_branches(repository: str) -> list[GitBranchEntry]:
    """
    查询仓库全部远端分支
    :param repository: Git仓库地址
    :return: 按分支名排序的分支列表
    :raises GitScanError: 仓库未配置、查询失败或分支名无法解码
    """
    if not repository:
        raise GitScanError("未配置SCRIPT_EXECUTION_GIT_REPO")
    with TemporaryDirectory(prefix="script-execution-git-") as directory:
        refs = _run_git(
            Path(directory), "ls-remote", "--heads", "--", repository, failure_message="获取远端Git分支列表失败",
        )
    try:
        refs_text = refs.decode("utf-8")
    except UnicodeDecodeError:
        raise GitScanError("Git仓库存在无法按UTF-8读取的分支名") from None

    branches = []
    for line in refs_text.split("\n"):
        commit_sha, _, ref = line.partition("\t")
        if ref.startswith(_BRANCH_REF_PREFIX):
            branch_name = ref[len(_BRANCH_REF_PREFIX):]
            branches.append(GitBranchEntry(
                branch_name=branch_name, commit_sha=commit_sha, matches_import_name=matches_import_name(branch_name),
            ))
    return sorted(branches, key=lambda branch: branch.branch_name)
