"""接收Worker送来的脚本和变量，检查资源上限后启动NsJail；任务成功且文件检查通过，才把产出交给下载接口"""

import base64
import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[3] / "output/nsjail/sandbox.cfg"
# 执行器在独立的Linux环境里启动，不能导入后端模型。拼接挂载路径前再核对一次版本
PYTHON_VERSIONS = ("3.8", "3.10", "3.11", "3.12", "3.13")
OUTPUT_ROOT = os.environ.get("NSJAIL_OUTPUT_ROOT")
MEMORY_LIMIT = 512 << 20      #512MiB
OUTPUT_LIMIT = 100 << 20      #100MiB
ENTRY_LIMIT = 100             #最多100个文件/目录项
STREAM_LIMIT = 10 << 20       #stdout stdeer各最多10MiB
#根据cpu架构决定系统库和动态加载器的路径
RUNTIME_PATHS = {
    "aarch64": ("/lib/aarch64-linux-gnu", "/lib/ld-linux-aarch64.so.1"),
    "x86_64": ("/lib/x86_64-linux-gnu", "/lib64/ld-linux-x86-64.so.2"),
}


class ResourceLimitError(RuntimeError):
    """启动前发现资源没有按要求限制，或运行时发现输出超限，就抛出这个异常，停止执行或保存产出"""


def check_limits() -> None:
    """
    启动前核对非 root 身份、cgroup 和 systemd 分配的产出盘，通过后允许创建任务目录。
    :raises ResourceLimitError: 资源未按要求限制或缺少专用产出盘
    :raises OSError: 无法读取系统限制或挂载信息
    """

    #不允许root
    if os.geteuid() == 0:
        raise ResourceLimitError("禁止以root启动脚本")

    #检查cgroup v2内存限制，内存上线不超过512MiB，禁止使用swap
    groups = Path("/proc/self/cgroup").read_text().splitlines()
    group = next((line[3:] for line in groups if line.startswith("0::")), None)
    if not group:
        raise ResourceLimitError("缺少cgroup v2")
    cgroup = Path("/sys/fs/cgroup") / group.lstrip("/")
    maximum = (cgroup / "memory.max").read_text().strip()
    swap = (cgroup / "memory.swap.max").read_text().strip()
    if not maximum.isdecimal() or int(maximum) > MEMORY_LIMIT or swap != "0":
        raise ResourceLimitError("任务需要512MiB以内的内存限制并禁用交换空间")

    #检查产出目录是不是专用tmpfs
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    if not OUTPUT_ROOT or not any(line.split()[4] == str(OUTPUT_ROOT) and " - tmpfs " in line for line in mounts):
        raise ResourceLimitError("缺少产出专用tmpfs")
    fs = os.statvfs(OUTPUT_ROOT)
    # 一共102个inode。现在根目录已经占了1个，稍后任务目录还要占1个，留给脚本的是100个
    if (fs.f_blocks * fs.f_frsize != OUTPUT_LIMIT or fs.f_files != ENTRY_LIMIT + 2
            or fs.f_ffree != ENTRY_LIMIT + 1 or fs.f_bfree != fs.f_blocks):
        raise ResourceLimitError("产出空间已占用或限额不正确")


def _communicate(process: subprocess.Popen, data: bytes, deadline: float) -> tuple[bytes, bytes]:
    """
    把data写进沙箱进程process的标准输入，同时读取它的标准输出和错误输出，最后按这个顺序返回两份字节数据
    deadline用time.monotonic()的秒数表示最晚结束时间。超时或任一路输出超过10MiB就抛出异常，
    由调用方负责终止仍在运行的进程。
    """
    streams = {process.stdout: bytearray(), process.stderr: bytearray()}
    pending = memoryview(data)
    # 脚本可能先打印大量内容再读变量。边写边读，避免两端的管道都塞满后互相等待
    with selectors.PollSelector() as poll:
        for pipe in streams:
            poll.register(pipe, selectors.EVENT_READ)
        os.set_blocking(process.stdin.fileno(), False)
        poll.register(process.stdin, selectors.EVENT_WRITE)
        while poll.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("NsJail未在时限内退出")
            for key, _ in poll.select(remaining):
                pipe = key.fileobj
                if pipe is process.stdin:
                    try:
                        if pending:
                            pending = pending[os.write(key.fd, pending):]
                        if pending:
                            continue
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        pass  # 有些脚本没读完输入就关了管道，仍要继续收取输出和退出码
                else:
                    chunk = os.read(key.fd, 65536)
                    if chunk:
                        if len(streams[pipe]) + len(chunk) > STREAM_LIMIT:
                            name = "stdout" if pipe is process.stdout else "stderr"
                            raise ResourceLimitError(f"{name} 超过10MiB")
                        streams[pipe].extend(chunk)
                        continue
                poll.unregister(pipe)
                pipe.close()
    process.wait(timeout=max(0, deadline - time.monotonic()))
    return bytes(streams[process.stdout]), bytes(streams[process.stderr])


def _publish(output: Path, destination: Path) -> None:
    """
    检查脚本在output里生成的文件，全部合格后才让调用方在destination看到完整的产出目录。
    发现特殊文件、硬链接、数量或大小超限时抛出ResourceLimitError。目标已存在时抛出FileExistsError。
    先在目标旁边复制好，再一次改名，避免下载请求读到只复制了一半的文件。
    """
    total = 0
    entries = list(output.iterdir())
    for index, entry in enumerate(entries, 1):
        info = entry.lstat()
        if stat.S_ISDIR(info.st_mode):
            entries.extend(entry.iterdir())
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ResourceLimitError("产出含非法文件")
            # 看文件展开后的长度。稀疏文件在临时盘上占用很小，复制出来却可能大得多
            total += info.st_size
        if index > ENTRY_LIMIT or total > OUTPUT_LIMIT:
            raise ResourceLimitError("产出数量或总大小超限")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    #原子发布，要么是完整产出目录，要么就没有目录
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        ready = Path(staging) / "output_file"
        ready.mkdir(mode=0o700)
        # 只复制文件内容和目录层级。权限由服务端重新设置，脚本写入的权限、时间和扩展属性都不带出去
        for entry in entries:
            target = ready / entry.relative_to(output)
            if entry.is_dir():
                target.mkdir(mode=0o700)
            else:
                with entry.open("rb") as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
        ready.rename(destination)


def run_task(
    source: bytes, dependencies: Path, destination: Path, stdin: bytes, timeout: int = 300,
    *, branch: Path, python_version: str, python_bin: str, nsjail_bin: str,
) -> subprocess.CompletedProcess[bytes]:
    """
    在NsJail里按分支选定的版本执行脚本，退出时清理本次的临时目录
    :param source: 脚本原始字节
    :param dependencies: 分支虚拟环境的只读依赖目录
    :param destination: 脚本执行成功且产出检查通过后才会创建的目录
    :param stdin: 传给脚本的输入字节
    :param timeout: 最长运行秒数，默认300
    :param branch: Worker 指定的当前分支只读挂载源，沙箱内为 /branch
    :param python_version: Worker从分支快照中读取的Python版本
    :param python_bin: Worker 指定的分支解释器绝对路径
    :param nsjail_bin: Worker 指定的 NsJail 绝对路径
    :return: 命令、退出码、标准输出和错误输出
    :raises ValueError: 分支目录、版本、解释器路径、运行库或时限无效
    :raises ResourceLimitError: 资源限制未生效或输出超限
    :raises TimeoutError: NsJail超时未退出
    """

    #判断python脚本
    if python_version not in PYTHON_VERSIONS:
        raise ValueError("不支持该Python版本")
    if type(timeout) is not int or not 1 <= timeout <= 300:
        raise ValueError("执行时限必须为1至300秒")
    if branch == Path("/") or branch.resolve() != branch or not branch.is_dir():
        raise ValueError("分支挂载目录无效")

    #检查限制
    check_limits()
    library, loader = RUNTIME_PATHS[os.uname().machine]
    # 解释器和运行库必须来自同一安装目录。
    executable = Path(python_bin)
    if (not executable.is_absolute() or executable.name != f"python{python_version}"
            or executable.parent.name != "bin" or not Path(nsjail_bin).is_absolute()):
        raise ValueError("Python 或 NsJail 路径无效")
    lib = executable.parent.parent / "lib"
    shared_lib = f"libpython{python_version}.so.1.0"
    stdlib = lib / f"python{python_version}"
    if not stdlib.is_dir() or not (lib / shared_lib).is_file():
        raise ValueError("Python 标准库或动态库不可用，请检查安装目录")
    
    #组装python启动参数
    #-S跳过site初始化，-B不生成.pyc，-u标准输出/错误不缓冲，及时回传。-P避免自动搜索脚本目录
    args = ["-PSBu", "/scripts/main.py"]
    if python_version in ("3.8", "3.10"):
        # 旧版本没有-P。-I也会忽略PYTHONPATH，所以要手动补回只读的分支依赖目录
        args = ["-ISBu", "-c", "import runpy, sys; sys.path.insert(0, '/deps'); "
                "runpy.run_path('/scripts/main.py', run_name='__main__')"]
        
    #生成NsJail命令，CONFIG就是sandbox.cfg
    command = [nsjail_bin, "--config", str(CONFIG), "--time_limit", str(timeout),
               "--", str(executable), *args]
    
    #准备临时脚本，创建两个临时目录：task（存放.py文件）和output（输出文件沙箱中的实际物理目录）
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/tmp")) as task, \
            tempfile.TemporaryDirectory(dir=OUTPUT_ROOT) as output:
        #写入源码
        (Path(task) / "main.py").write_bytes(source)
        # 用空文件遮蔽分支清单，避免向脚本暴露平台内部元数据。
        (Path(task) / "empty").touch()
        #构造传给nsjail的环境变量
        env = {"TASK_DIR": task, "BRANCH_DIR": str(branch), "DEPS_DIR": str(dependencies.absolute()), "OUTPUT_DIR": output,
               "LIB_DIR": library, "LOADER": loader, "PYTHON_BIN": str(executable),
               "PYTHON_LIB": str(lib / shared_lib), "JAIL_PYTHON_LIB": f"/lib/{shared_lib}",
               "PYTHON_STDLIB": str(stdlib)}
        #启动NsJail，start_new_session使沙箱拥有独立进程组
        with subprocess.Popen(command, env=env, start_new_session=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                # 比脚本时限多留3秒，让NsJail有时间退出并把剩余日志送完
                stdout, stderr = _communicate(process, stdin, time.monotonic() + timeout + 3)
            finally:
                if process.poll() is None:
                    # 给NsJail两秒时间回收脚本并释放挂载。它还没退出时，再终止整个进程组
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
        #执行成功，检查产出文件
        if process.returncode == 0:
            _publish(Path(output), destination)
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


if __name__ == "__main__":
    # run-task.sh 传入三个目录和两个程序路径，源码和用户变量只从标准输入读取。
    if len(sys.argv) != 6:
        raise ValueError("执行器启动参数无效")
    _, packages, destination, branch, python_bin, nsjail_bin = sys.argv
    payload = json.load(sys.stdin)
    source = base64.b64decode(payload["source_b64"], validate=True)
    result = run_task(source, Path(packages), Path(destination),
                      json.dumps(payload["variables"], ensure_ascii=False).encode(),
                      branch=Path(branch), python_version=payload["python_version"],
                      python_bin=python_bin, nsjail_bin=nsjail_bin)

    #脚本的stdout/stdeer原样返回给worker，推出码也原样返回
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    #负数推出码转换为128+信号编码
    sys.exit(result.returncode if result.returncode >= 0 else 128 - result.returncode)
