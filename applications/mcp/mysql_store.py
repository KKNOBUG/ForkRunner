"""在多实例部署中使用平台MySQL连接池共享MCP状态。"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from tortoise import Tortoise, connections
from tortoise.exceptions import DBConnectionError, IntegrityError, OperationalError
from tortoise.transactions import in_transaction

from .store import Record, StateStore, record_fields

TABLE = "tbx_autotest_mcp_record"


class MySQLStore(StateStore):
    """通过原生事务与唯一键实现跨进程回执和草稿互斥。"""

    def __init__(self, owner: int) -> None:
        """绑定服务端校验的账号。

        :param owner: 账号标识
        :return: 无
        """
        self.owner = owner

    async def _call(
        self, action: str, kind: str, key: str, value: Record | None = None, expected: int = 0
    ) -> Any:
        """在当前平台事务连接中读写隔离记录。

        :param action: 读写操作
        :param kind: 资源类别
        :param key: 资源键
        :param value: 待保存内容
        :param expected: 已读取的修订
        :return: 操作结果
        """
        now = time.time()
        where = " WHERE owner=%s AND kind=%s AND record_key=%s"
        selector = [self.owner, kind, key]
        live = " AND (expiry IS NULL OR expiry>%s)"
        async with in_transaction() as db:
            if action in {"get", "take", "list"}:
                condition = " WHERE owner=%s AND kind=%s" if action == "list" else where
                suffix = {"take": " FOR UPDATE", "list": " ORDER BY id DESC"}.get(action, "")
                params = selector[:2] if action == "list" else selector
                rows = await db.execute_query_dict(
                    f"SELECT payload FROM {TABLE}" + condition + live + suffix, [*params, now]
                )
                if action == "list":
                    return [json.loads(row["payload"]) for row in rows]
                if rows and action == "take":
                    await db.execute_query(f"DELETE FROM {TABLE}" + where, selector)
                return json.loads(rows[0]["payload"]) if rows else None
            assert value is not None
            fields = list(record_fields(kind, value))
            insert = f"INSERT INTO {TABLE} (owner,kind,record_key,revision,expiry,payload) VALUES (%s,%s,%s,%s,%s,%s)"
            if action == "put":
                await db.execute_query(
                    insert + " ON DUPLICATE KEY UPDATE revision=%s,expiry=%s,payload=%s",
                    selector + fields + fields,
                )
                return True
            if expected == 0:
                if fields[1] is not None:
                    # 先比较原 expiry，再于同一句最后更新 expiry。插入/替换影响行数均大于零。
                    count, _ = await db.execute_query(
                        insert + " ON DUPLICATE KEY UPDATE revision=IF(expiry<=%s,%s,revision),"
                        "payload=IF(expiry<=%s,%s,payload),expiry=IF(expiry<=%s,%s,expiry)",
                        selector + fields + [now, fields[0], now, fields[2], now, fields[1]],
                    )
                    return count > 0
                try:
                    await db.execute_query(insert, selector + fields)
                except IntegrityError as exc:
                    if not exc.args or "1062" not in str(exc.args[0]):
                        raise
                    return False
                return True
            count, _ = await db.execute_query(
                f"UPDATE {TABLE} SET revision=%s,expiry=%s,payload=%s" + where + " AND revision=%s" + live,
                fields + selector + [expected, now],
            )
            return count == 1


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

    mysql = PROJECT_CONFIG.MCP_STORE_BACKEND == "mysql"
    # 嵌入平台时复用现有模型和连接，独立网关只初始化ORM，不运行迁移。
    if (not mysql and not load_users) or (load_users and "models" in Tortoise.apps):
        yield
        return
    apps = {"models": {"models": PROJECT_CONFIG.APPLICATIONS_MODELS}} if load_users else {}
    await Tortoise.init(config={"connections": PROJECT_CONFIG.DATABASE_CONNECTIONS, "apps": apps})
    cleanup = asyncio.create_task(purge_expired()) if mysql else None
    try:
        yield
    finally:
        if cleanup is not None:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup
        await Tortoise.close_connections()
