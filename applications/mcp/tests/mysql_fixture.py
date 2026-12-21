"""在显式指定的独立MySQL实例上为每个用例创建临时库。"""

import os
import secrets
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from tortoise import Tortoise, connections

from configure import PROJECT_CONFIG

STATE_DDL = (Path(__file__).resolve().parents[1] / "scripts/mcp_state.sql").read_text(encoding="utf-8")


async def setup_mysql(case: IsolatedAsyncioTestCase) -> None:
    """创建独立测试库并仅在该库安装MCP状态表。

    :param case: 当前异步用例
    :return: 无
    """
    socket = os.environ.get("MCP_TEST_MYSQL_SOCKET")
    if not socket:
        case.skipTest("需要独立 MySQL 测试套接字")
    credentials = {
        "unix_socket": socket,
        "host": "localhost",
        "port": 0,
        "user": "root",
        "password": "",
        "database": "mcp_test_" + secrets.token_hex(10),
    }
    await Tortoise.init(
        config={
            "connections": {"default": {"engine": "tortoise.backends.mysql", "credentials": credentials}},
            "apps": {"models": {"models": PROJECT_CONFIG.APPLICATIONS_MODELS}},
        },
        _create_db=True,
    )
    db = connections.get("default")
    # 清理固定绑定本次创建的连接，避免其他测试切换全局连接后误删数据库。
    case.addAsyncCleanup(db.db_delete)
    case.addAsyncCleanup(Tortoise.close_connections)
    await db.execute_script(STATE_DDL)
