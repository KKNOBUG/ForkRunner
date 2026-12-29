"""分支依赖环境准备"""

import os
import re
import shutil
import subprocess
import sys
from contextlib import ExitStack
from functools import lru_cache
from importlib.metadata import Distribution
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from applications.script_execution.schemas.git_branch_schema import SUPPORTED_PYTHON_VERSIONS
from configure import PROJECT_CONFIG

_INSTALL_TIMEOUT_SECONDS = 300


class DependencyPreparationError(RuntimeError):
    """Python 解释器缺失、依赖声明无效或安装失败"""


def _requirements_lines(contents: bytes) -> list[Requirement]:
    """
    解析requirements.txt，并拒绝远程地址和非法依赖声明
    :param contents: requirements.txt的原始字节，git命令读取文件内容获得的是原始字节数据
    :return: 去掉空行和注释后的依赖列表
    :raises DependencyPreparationError: 文件编码错误、依赖声明非法或包含下载地址
    """

    #使用utf-8-sig编码，自动处理文件开头的BOM
    try:
        text = contents.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DependencyPreparationError("requirements.txt必须使用UTF-8编码") from None
    requirements = []
    #splitlines()处理常见的不同操作系统换行格式，enumerate为每一行加上序号，方便出错时提示
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        #跳过空行和整行注释
        if not line or line.startswith("#"):
            continue
        #处理行内注释，按照正则表达式切分，然后取第一个元素
        value = re.split(r"\s+#", line, maxsplit=1)[0].strip()
        #解析依赖生命，支持request/request==2.32.3/request>=2.30多种形式
        try:
            requirement = Requirement(value)
        except InvalidRequirement:
            raise DependencyPreparationError(f"requirements.txt第 {number}行不是有效的包依赖声明") from None
        if requirement.url:
            raise DependencyPreparationError(f"requirements.txt第 {number}行必须使用服务器配置的包仓库")
        #没有异常就append进列表
        requirements.append(requirement)
    return requirements


def _run_python(command: list[str], args: list[str], directory: Path, timeout: int, failure: str) -> bytes:
    """
    在指定目录执行Python命令并返回标准输出
    :param command: 以已解析的 Python 解释器路径开头的命令
    :param args: 传给Python的参数
    :param directory: 命令工作目录
    :param timeout: 超时秒数
    :param failure: 失败时展示给用户的提示
    :return: 标准输出字节
    :raises DependencyPreparationError: 命令启动失败、超时或返回非零
    """
    env = {
        key: value for key, value in os.environ.items()
        if key.startswith("PIP_") or key in {
            "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
        }
    }
    try:
        return subprocess.run(
            [*command, "-I", *args], cwd=directory, env=env, check=True, timeout=timeout,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ).stdout
    except subprocess.TimeoutExpired:
        raise DependencyPreparationError(f"{failure}（超过 {timeout} 秒）") from None
    except (OSError, subprocess.CalledProcessError):
        raise DependencyPreparationError(failure) from None


def _installed_packages(directory: Path) -> dict[str, str]:
    """
    读取目录中已安装包及其版本
    :param directory: site-packages目录
    :return: 规范化包名到实际版本的映射
    :raises DependencyPreparationError: 包元数据损坏或字段超长
    """
    packages = {}
    try:
        for metadata in directory.glob("*.dist-info"):
            package = Distribution.at(metadata)
            name = canonicalize_name(package.metadata["Name"], validate=True)
            version = str(Version(package.version))
            if not version or len(name) > 255 or len(version) > 128:
                raise ValueError("metadata exceeds schema limits")
            packages[name] = version
    except (OSError, TypeError, ValueError):
        raise DependencyPreparationError("无法读取已安装的依赖包元数据") from None
    return packages


def site_packages(branch: Path, version: str) -> Path:
    """
    按分支选定的 Python 版本定位沙箱使用的 site-packages 目录
    :param branch: 分支目录
    :param version: Python 版本
    :return: site-packages 目录路径
    """
    return branch / ".venv" / "lib" / f"python{version}" / "site-packages"


def _python_fingerprint(executable: str) -> tuple[int, ...]:
    """
    跟随软链接读取解释器文件属性，识别目标替换和原地更新。
    :param executable: 配置解析出的解释器绝对路径
    :return: 设备号、文件编号、大小及纳秒级修改时间和状态变更时间
    :raises DependencyPreparationError: 解释器已消失或无法访问
    """
    try:
        info = os.stat(executable)
    except OSError:
        raise DependencyPreparationError("无法读取 Python 解释器，请检查服务器配置") from None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=32)
def _verify_python_version(executable: str, version: str, fingerprint: tuple[int, ...]) -> None:
    """
    在当前进程内只缓存探测成功的解释器，失败时允许下次重试。
    :param executable: Linux 解释器绝对路径
    :param version: 要求的 Python 主次版本
    :param fingerprint: 探测前的文件属性，参与缓存匹配并用于检查探测期间的变化
    :raises DependencyPreparationError: 探测失败、版本不符或解释器在探测期间变化
    """
    actual = _run_python(
        [executable], ["-S", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
        Path(executable).parent, 5, f"无法校验 Python{version} 的实际版本",
    )
    if actual.strip() != version.encode("ascii"):
        raise DependencyPreparationError(f"Python{version} 解释器实际版本不符，请检查服务器配置")
    if fingerprint != _python_fingerprint(executable):
        raise DependencyPreparationError(f"Python{version} 解释器在校验期间发生变化，请重试")


def python_executable(version: str) -> str:
    """
    仅在 Linux 上按部署配置解析宿主机解释器，校验实际主次版本。
    :param version: 分支登记或外层执行器指定的 Python 主次版本
    :return: 可执行的 Python 路径
    :raises DependencyPreparationError: 平台或版本不支持、配置不是绝对路径、解释器不可用或实际版本不符
    """
    if version not in SUPPORTED_PYTHON_VERSIONS:
        raise DependencyPreparationError(f"暂不支持Python{version}")
    if sys.platform != "linux":
        raise DependencyPreparationError("脚本依赖安装和执行仅支持 Linux")
    homes = PROJECT_CONFIG.SCRIPT_EXECUTION_PYTHON_HOMES
    home = Path(homes.get(version, homes.get("default", "/usr/local")))
    if not home.is_absolute() or ".." in home.parts:
        raise DependencyPreparationError(f"Python{version} 安装目录必须为绝对路径")
    executable = shutil.which(str(home / "bin" / f"python{version}"))
    if not executable:
        raise DependencyPreparationError(f"服务器找不到 python{version}，请检查解释器配置")
    _verify_python_version(executable, version, _python_fingerprint(executable))
    return executable


def environment_ready(packages: Path, version: str) -> bool:
    """
    检查分支依赖目录、虚拟环境和创建该环境时使用的 Linux 解释器。
    :param packages: 当前版本对应的 site-packages 绝对路径
    :param version: 分支登记的 Python 主次版本
    :return: 环境可复用时返回 True，配置无效、目录不安全或解释器变化时返回 False
    """
    cfg = packages.parents[2] / "pyvenv.cfg"
    try:
        if not packages.is_dir() or packages.resolve() != packages or cfg.is_symlink() or not cfg.is_file():
            return False
        executable = Path(python_executable(version))
        settings = {}
        for line in cfg.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            settings[key.strip()] = value.strip()
        # 旧版 Python 只记录 home，新版还可核对符号链接实际指向的解释器。
        return (settings.get("home") == str(executable.parent)
                and settings.get("version", "").startswith(version + ".")
                and ("executable" not in settings or settings["executable"] == str(executable.resolve())))
    except (OSError, ValueError, DependencyPreparationError):
        return False


def prepare_branch_dependencies(
    branch: Path, python_version: str, contents: bytes, staging: Path, rollback: ExitStack,
) -> dict[str, str]:
    """
    用分支指定的Python版本创建或复用虚拟环境，解释器变更时备份旧环境并重新安装依赖
    :param branch: 分支目录
    :param python_version: 分支使用的Python版本
    :param contents: requirements.txt原始字节
    :param staging: 临时安装和备份目录
    :param rollback: 用于回滚本次目录变更的退出栈
    :return: 包名到实际安装版本的映射
    :raises DependencyPreparationError: 环境创建或依赖安装失败
    """
    if python_version not in SUPPORTED_PYTHON_VERSIONS:
        raise DependencyPreparationError(f"暂不支持Python{python_version}")
    requirements = _requirements_lines(contents)
    environment = branch / ".venv"
    packages = site_packages(branch, python_version)
    executable = python_executable(python_version)
    if environment.resolve() != environment:
        raise DependencyPreparationError("分支虚拟环境路径无效")
    ready = environment_ready(packages, python_version)
    if environment.is_dir() and not ready:
        # 在分支独占锁内更换环境，先登记恢复操作，回滚时先清理新环境再恢复旧目录。
        backup = environment.rename(staging / "previous-venv")
        rollback.callback(backup.rename, environment)
    if not environment.exists():
        environment.mkdir(mode=0o700, parents=True)
        rollback.callback(shutil.rmtree, environment)
        _run_python(
            [executable], ["-m", "venv", "--without-pip", str(environment)], staging, _INSTALL_TIMEOUT_SECONDS,
            f"无法创建Python{python_version}虚拟环境",
        )
        ready = environment_ready(packages, python_version)
    if not ready:
        raise DependencyPreparationError("分支虚拟环境无效或Python版本不一致")
    installed = _installed_packages(packages)
    # 已满足要求的普通依赖跳过；extras和条件依赖仍交给pip解析
    previous = branch / "requirements.txt"
    if previous.is_file() and previous.read_bytes() == contents and installed:
        return installed
    pending = []
    for item in requirements:
        version = installed.get(canonicalize_name(item.name))
        if version and not item.marker and not item.extras:
            if not item.specifier.contains(version, prereleases=True):
                raise DependencyPreparationError(f"{item.name} 已安装 {version}，暂不支持更换依赖版本")
            continue
        pending.append(str(item))
    if not pending:
        return installed

    # 先安装到临时目录，失败时不影响原环境
    declarations = staging / "install.txt"
    declarations.write_text("\n".join(pending) + "\n", encoding="utf-8")
    constraints = staging / "constraints.txt"
    # 固定已安装版本，避免pip升级已有包
    constraints.write_text("".join(f"{name}=={version}\n" for name, version in installed.items()), encoding="utf-8")
    candidate = staging / "packages"
    _run_python(
        [executable], [
            "-m", "pip", "install", "--disable-pip-version-check", "--no-input", "--only-binary=:all:",
            "--no-compile", "--target", str(candidate), "-c", str(constraints), "-r", str(declarations),
        ], staging, _INSTALL_TIMEOUT_SECONDS, f"Python{python_version}依赖安装失败，请检查包仓库配置或已有版本冲突",
    )
    resolved = _installed_packages(candidate)
    if any(name in installed and installed[name] != version for name, version in resolved.items()):
        raise DependencyPreparationError("暂不支持更换已安装的依赖版本")
    if resolved.keys() - installed.keys():
        # 合并旧包后整体替换site-packages，保留原环境并支持回滚
        shutil.copytree(packages, candidate, dirs_exist_ok=True, symlinks=True)
        backup = packages.rename(staging / "previous-packages")
        rollback.callback(backup.rename, packages)
        candidate.rename(packages)
        rollback.callback(packages.rename, candidate)
    return _installed_packages(packages)
