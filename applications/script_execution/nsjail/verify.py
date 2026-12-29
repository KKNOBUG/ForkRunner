"""在具备与任务相同资源限制的 Linux 服务中，以 applications.script_execution.nsjail.verify 模块运行自检。"""

import base64
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from applications.script_execution.nsjail.runner import OUTPUT_ROOT, ResourceLimitError, check_limits, run_task
from applications.script_execution.services.git_branch_dependencies import python_executable
from configure import PROJECT_CONFIG


class SandboxTests(unittest.TestCase):
    """每个用例都用自己的目录启动真实沙箱，检查脚本能读写什么、什么时候会被拦下，以及退出后留下哪些文件。"""

    def setUp(self) -> None:
        """核对 Linux 资源限制并读取执行路径，准备临时分支和依赖，结束时检查资源释放并清理文件。"""
        self.assertNotEqual(os.geteuid(), 0)
        check_limits()
        self.python_bin = python_executable("3.13")
        self.nsjail_bin = PROJECT_CONFIG.SCRIPT_EXECUTION_NSJAIL_BIN
        self.task = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.branch = self.task / "branch"
        for name in (".venv", "output_file"):
            (self.branch / name).mkdir(parents=True)
            (self.branch / name / "private.txt").write_text("private")
        (self.branch / ".forkrunner.json").write_text('{"sha":"private"}')
        (self.task / "deps").mkdir()
        (self.task / "deps/example.py").write_text("VALUE = 42\n")
        self.addCleanup(check_limits)

    def run_script(
        self, source: str, variables: dict[str, str] | None = None, timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """
        用配置的 Python 3.13 运行源码 source，将 variables 编成 JSON 输入，timeout 默认 10 秒。
        返回退出码和两路文本，资源超限时抛出 ResourceLimitError。
        """
        # 沿用实际任务的输出上限，避免测试自身把脚本写出的任意多数据都读进内存。
        destination = self.task / "output_file"
        if destination.exists():
            destination = self.task / "fresh-output"
        result = run_task(source.encode(), self.task / "deps", destination,
                          json.dumps(variables or {}, ensure_ascii=False).encode(), timeout or 10,
                          branch=self.branch, python_version="3.13", python_bin=self.python_bin, nsjail_bin=self.nsjail_bin)
        return subprocess.CompletedProcess(result.args, result.returncode, result.stdout.decode(), result.stderr.decode())

    def test_stdin(self) -> None:
        """确认脚本能导入示例包、读到中文和带前导零的字符串，并分别收到标准输出和错误输出。"""
        result = self.run_script("""
import json, sys, example
data = json.load(sys.stdin)
print(sys.version_info[:2], example.VALUE, data['env'], data['amount'])
print('diagnostic', file=sys.stderr)
""", {"env": "测试", "amount": "001"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "(3, 13) 42 测试 001\n")
        self.assertEqual(result.stderr, "diagnostic\n")

    def test_worker_payload(self) -> None:
        """按 Worker 的配置和参数顺序启动执行器，逐个核对版本、导入路径、源码编码、中文输入、日志和产出。"""
        source = """# coding: latin-1
import json, sys, example, ssl, sqlite3, ctypes, zlib, pyexpat, time, select
from pathlib import Path
assert __name__ == '__main__' and __file__ == sys.argv[0] == '/scripts/main.py'
assert not {'', '/', '/scripts'}.intersection(sys.path)
assert list(Path(sys.executable).parent.iterdir()) == [Path(sys.executable)]
time.sleep(0.01)
try:
    select.select([sys.stdin], [], [], 0)
except PermissionError:
    pass
else:
    raise AssertionError('unexpected descriptor access')
data = json.load(sys.stdin)
Path('/output_file/result.txt').write_text(data['env'], encoding='utf-8')
print('café', example.VALUE, '%d.%d' % sys.version_info[:2])
print('done', file=sys.stderr)
"""
        payload = {"source_b64": base64.b64encode(source.encode("latin-1")).decode(), "variables": {"env": "测试"}}
        for version in ("3.8", "3.10", "3.11", "3.12", "3.13"):
            with self.subTest(version=version):
                destination = self.task / f"files-{version}"
                result = subprocess.run(
                    [self.python_bin, "-IB", str(Path(__file__).with_name("runner.py")), self.task / "deps",
                     destination, self.branch, python_executable(version), self.nsjail_bin],
                    input=json.dumps({**payload, "python_version": version}).encode(), capture_output=True,
                    timeout=15, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.decode(), f"café 42 {version}\n")
                self.assertEqual(result.stderr.decode(), "done\n")
                self.assertEqual((destination / "result.txt").read_text(), "测试")

    def test_invalid_python_version(self) -> None:
        """传入有效的程序路径，确认未开放或夹带路径的版本仍被拒绝且不会创建产出。"""
        destination = self.task / "files"
        for version in ("3.9", "3.13/../other"):
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "Python版本"):
                run_task(b"print(1)", self.task / "deps", destination, b"", branch=self.branch, python_version=version,
                         python_bin=self.python_bin, nsjail_bin=self.nsjail_bin)
            self.assertFalse(destination.exists())

    def test_identity_and_limits(self) -> None:
        """在脚本里直接检查进程号、用户身份、环境变量、可用 CPU 数量和资源上限，确认限制对脚本生效。"""
        result = self.run_script("""
import os, resource
assert os.getpid() == 1
assert os.getuid() == os.getgid() == 65534
assert set(os.environ) == {'LANG', 'PYTHONPATH'}, list(os.environ)
assert len(os.sched_getaffinity(0)) == 1
for name, maximum in [('AS', 512 << 20), ('CPU', 300), ('NPROC', 32),
                      ('NOFILE', 64), ('FSIZE', 16 << 20), ('CORE', 0)]:
    limits = resource.getrlimit(getattr(resource, 'RLIMIT_' + name))
    assert limits == (maximum, maximum), (name, limits)
""")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_read_only_branch(self) -> None:
        """验证分支根目录及子目录可读，禁止改写，平台清单、虚拟环境及历史产出仍不可读取。"""
        (self.branch / "scripts").mkdir()
        (self.branch / "scripts/helper.py").write_text("VALUE = 42")
        (self.branch / "data.txt").write_text("data")
        result = self.run_script("""
from pathlib import Path
branch = Path('/branch')
assert Path.cwd() == Path('/')
assert (branch / 'scripts/helper.py').read_text() == 'VALUE = 42'
assert (branch / 'data.txt').read_text() == 'data'
assert not (branch / '.forkrunner.json').read_bytes()
for name in ('.venv', 'output_file'):
    try:
        (branch / name / 'private.txt').read_bytes()
        raise AssertionError(name)
    except (FileNotFoundError, PermissionError):
        pass
for path in (branch / 'data.txt', branch / 'scripts/new.py'):
    try:
        path.write_text('changed')
        raise AssertionError(path)
    except OSError as error:
        assert error.errno in (13, 30), error
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.branch / "data.txt").read_text(), "data")

    def test_filesystem(self) -> None:
        """检查任务间文件隔离、源码和实际标准库的只读挂载、报告发布及临时文件清理。"""
        other = Path(self.enterContext(tempfile.TemporaryDirectory()))
        marker = other / "private.txt"
        marker.write_text("private")
        result = self.run_script("""
import json, sys
from pathlib import Path
data = json.load(sys.stdin)
for name in ['/etc/passwd', '/proc/self', data['nsjail'], '/bin/sh', data['other']]:
    assert not Path(name).exists(), name
for name in ['/scripts/main.py', '/deps/example.py', Path(sys.prefix) / 'lib/python3.13/test-write', '/outside']:
    try:
        with open(name, 'a'):
            raise AssertionError(name)
    except OSError as error:
        assert error.errno in (13, 30), error
Path('/tmp/marker').write_text('temporary')
Path('/output_file/reports').mkdir()
Path('/output_file/reports/result.txt').write_text('done')
""", {"other": str(marker), "nsjail": self.nsjail_bin})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.task / "output_file/reports/result.txt").read_text(), "done")
        self.assertEqual(marker.read_text(), "private")
        fresh = self.run_script("from pathlib import Path; assert not Path('/tmp/marker').exists()")
        self.assertEqual(fresh.returncode, 0, fresh.stderr)

    def test_syscall_filter(self) -> None:
        """确认旧版 Python 能检查标准流，同时禁止 dup 复制其他文件、创建套接字或派生子进程。"""
        result = self.run_script("""
import ctypes, socket, os
dup = ctypes.CDLL(None, use_errno=True).dup
for fd in (0, 1, 2):
    os.close(dup(fd))
with open('/scripts/main.py') as script:
    assert dup(script.fileno()) == -1 and ctypes.get_errno() == 1
for operation in (socket.socket, socket.socketpair, os.fork):
    try:
        if operation() == 0:
            os._exit(1)
    except PermissionError:
        continue
    raise AssertionError(operation)
""")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_memory_limit(self) -> None:
        """尝试申请 513 MiB 虚拟内存，确认超过 512 MiB 限制后申请失败，脚本以非零状态退出。"""
        result = self.run_script("import mmap; mmap.mmap(-1, 513 << 20)")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot allocate memory", result.stderr)

    def test_output_limit(self) -> None:
        """跳到文件的 16 MiB 边界再写一个字节，确认系统拒绝这次写入，文件也没有变大。"""
        result = self.run_script("""
import errno
with open('/output_file/large', 'wb', buffering=0) as output:
    output.seek(16 << 20)
    try:
        output.write(b'x')
    except OSError as error:
        assert error.errno == errno.EFBIG, error
    else:
        raise AssertionError('file size limit')
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.task / "output_file/large").stat().st_size, 0)

    def test_timeout(self) -> None:
        """让脚本睡眠 30 秒，却只给它 1 秒。超时后应保留已经打印的内容，丢弃没写完的产出。"""
        start = time.monotonic()
        result = self.run_script("import time; open('/output_file/partial','w').close(); "
                                 "print('started'); time.sleep(30); print('done')", timeout=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "started\n", result.stderr)
        self.assertLess(time.monotonic() - start, 10)
        self.assertFalse((self.task / "output_file").exists())

    def test_outer_limits(self) -> None:
        """检查当前 systemd 服务的内存和交换空间限制，提前占用产出目录时应拒绝新任务。"""
        groups = Path("/proc/self/cgroup").read_text().splitlines()
        group = Path("/sys/fs/cgroup") / next(line[3:] for line in groups if line.startswith("0::")).lstrip("/")
        self.assertEqual(int((group / "memory.max").read_text()), 512 << 20)
        self.assertEqual(int((group / "memory.swap.max").read_text()), 0)
        with tempfile.TemporaryDirectory(dir=OUTPUT_ROOT), self.assertRaises(ResourceLimitError):
            self.run_script("print('unexpected')")

    def test_output_space(self) -> None:
        """把产出空间写满到 100 MiB，再写一个字节应该收到空间不足的错误。验证完就清掉这些大文件。"""
        result = self.run_script("""
import errno, os
block = b'x' * (1 << 20)
for i in range(10):
    with open('/output_file/' + str(i), 'wb', buffering=0) as out:
        for _ in range(10):
            assert out.write(block) == len(block)
try:
    with open('/output_file/0', 'ab', buffering=0) as out:
        out.write(b'x')
except OSError as error:
    assert error.errno == errno.ENOSPC, error
else:
    raise AssertionError('missing output quota')
for i in range(10):
    os.unlink('/output_file/' + str(i))
""")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_output_count(self) -> None:
        """一个目录加上 99 个文件刚好用完 100 个名额，再创建文件应该失败。"""
        result = self.run_script("""
import errno, os
os.mkdir('/output_file/reports')
for i in range(99):
    open('/output_file/reports/' + str(i), 'w').close()
try:
    open('/output_file/extra', 'w').close()
except OSError as error:
    assert error.errno == errno.ENOSPC, error
else:
    raise AssertionError('missing inode quota')
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list((self.task / "output_file/reports").iterdir())), 99)

    def test_sparse_files(self) -> None:
        """创建实际占用空间很小、文件长度合计却超过限制的稀疏文件，确认执行器在导出前会拦住它们。"""
        with self.assertRaisesRegex(ResourceLimitError, "总大小"):
            self.run_script("""
for i in range(7):
    with open('/output_file/' + str(i), 'wb') as out:
        out.seek((16 << 20) - 1)
        out.write(b'x')
""")
        self.assertFalse((self.task / "output_file").exists())

    def test_stream_limits(self) -> None:
        """先让脚本写满两路日志再读大段输入，检查双方能否顺利读写，且两路日志都能各自保留 10 MiB。"""
        result = self.run_script("""
import sys
for _ in range(10):
    sys.stdout.buffer.write(b'x' * (1 << 20))
    sys.stderr.buffer.write(b'y' * (1 << 20))
assert len(sys.stdin.read()) > 100000
""", {"payload": "a" * 120000})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(result.stdout), 10 << 20)
        self.assertEqual(len(result.stderr), 10 << 20)

    def test_stream_overflow(self) -> None:
        """分别让标准输出和错误输出多写一个字节，检查超限后任务会被终止、临时文件会被清理，下一次仍能正常执行。"""
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream), self.assertRaisesRegex(ResourceLimitError, stream):
                self.run_script(f"""
import sys, time
open('/output_file/partial', 'w').close()
sys.{stream}.buffer.write(b'z' * ((10 << 20) + 1))
time.sleep(30)
""")
            self.assertFalse((self.task / "output_file").exists())
            check_limits()
        self.assertEqual(self.run_script("print('ok')").stdout, "ok\n")

    def test_missing_dependency_mount(self) -> None:
        """删掉测试用的依赖目录，确认沙箱挂载失败时不会继续执行脚本。"""
        (self.task / "deps/example.py").unlink()
        (self.task / "deps").rmdir()
        result = self.run_script("print('unexpected')")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("/deps", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
