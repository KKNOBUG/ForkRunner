"""从任意工作目录启动ScriptRunner本地MCP服务。"""

import argparse
import asyncio
import sys
from pathlib import Path


def main() -> None:
    """解析工具组并通过标准输入输出运行。

    :return: 无
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from applications.autotest.mcp.server import run_stdio

    parser = argparse.ArgumentParser(description="ScriptRunner MCP stdio server")
    parser.add_argument("--family", choices=["all", "scripts", "imports"], default="all")
    asyncio.run(run_stdio(parser.parse_args().family))


if __name__ == "__main__":
    main()
