"""在多实例部署中使用平台MySQL连接池共享MCP状态。"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from tortoise import Tortoise, connections
from tortoise.exceptions import DBConnectionError, OperationalError

from .store import TABLE


async def purge_expired() -> None:
    """通过独立连接分批回收过期附件和授权票据。

    :return: 无
    """
    db = connections.get("default")
    while True:
        try:
            # 写回执事务中同时清扫 expiry 索引会造成并发 INSERT 的 InnoDB 间隙锁死锁。
            count, _ = await db.execute_query(
                f"DELETE FROM {TABLE} WHERE expiry<=%s ORDER BY expiry LIMIT 100", [time.time()]
            )
        except (OperationalError, DBConnectionError) as exc:
            logging.getLogger(__name__).warning("MCP过期数据清理暂缓 type=%s", type(exc).__name__)
            count = 0
        await asyncio.sleep(1 if count == 100 else 300)


@asynccontextmanager
async def gateway_database(*, load_users: bool = False) -> AsyncIterator[None]:
    """为独立网关的生命周期连接共享平台状态库。

    :param load_users: 是否接入平台用户模型核验白名单委托
    :return: 服务存活期
    """
    from configure import PROJECT_CONFIG

    # 嵌入平台时复用现有模型和连接，独立网关只初始化ORM，不运行迁移。
    if load_users and "models" in Tortoise.apps:
        yield
        return
    apps = {"models": {"models": PROJECT_CONFIG.APPLICATIONS_MODELS}} if load_users else {}
    await Tortoise.init(config={"connections": PROJECT_CONFIG.DATABASE_CONNECTIONS, "apps": apps})
    cleanup = asyncio.create_task(purge_expired())
    try:
        yield
    finally:
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup
        await Tortoise.close_connections()
