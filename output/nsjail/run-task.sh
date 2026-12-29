#!/bin/sh
# Linux 上每次由 systemd 限制一个任务的资源。标准输入提供 source_b64、variables 和 python_version。
# 前三个参数为依赖目录、尚未创建的产出目录和当前分支目录。
# 后三个参数为外层 Python 3.13、分支解释器和 NsJail 的绝对路径。
set -eu
test "$(uname -s)" = Linux && test "$#" -eq 6 || exit 2
test -d "$1" && test ! -L "$1" && test "$1" != / || exit 2
test ! -L "$2" && test ! -e "$2" || exit 2
test -d "$3" && test ! -L "$3" || exit 2
branch=$(cd "$3" && pwd -P)
test "$branch" != / && test "$branch" = "$3" && test -f "$branch/.forkrunner.json" || exit 2
base=$(cd "$(dirname "$0")" && pwd -P)
runner=$(cd "$base/../../applications/script_execution/nsjail" && pwd -P)/runner.py
test -f "$runner" || exit 2
deps=$(realpath -e -- "$1")
test -d "$deps" && test "$deps" != / || exit 2
destination=$(realpath -m -- "$2")

# 普通用户不能直接在 /run 下建目录，所以把临时挂载点放进自己的运行目录。
# 即使任务因为内存超限被终止，systemd 也会随服务退出释放挂载。
work=$(mktemp -d "${XDG_RUNTIME_DIR:?}/nsjail.XXXXXXXX")
trap 'rmdir "$work"' EXIT
systemd-run --user --wait --pipe --quiet --collect --service-type=exec \
    --property=MemoryMax=512M --property=MemorySwapMax=0 --property=RuntimeMaxSec=315 \
    --property="TemporaryFileSystem=$work:rw,nosuid,nodev,noexec,size=100m,nr_inodes=102,mode=0700,uid=$(id -u),gid=$(id -g)" \
    --property="RuntimeDirectory=$(basename "$work")-source" --property=RuntimeDirectoryMode=0700 \
    --setenv="NSJAIL_OUTPUT_ROOT=$work" --setenv="TMPDIR=$work-source" \
    "$4" -IB "$runner" "$deps" "$destination" "$branch" "$5" "$6"
