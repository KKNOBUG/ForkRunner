"""使用状态后端的一次提交完成已生成脚本的发布索引。"""

from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any

from .store import record_fields


def commit_sqlite(path: Path, owner: int, draft: dict, entries: list[tuple[str, str, dict]]) -> bool:
    """在同一SQLite事务内推进修订状态和全部索引。

    :param path: 已初始化的私有状态库
    :param owner: 已认证账号
    :param draft: 本次已发布快照
    :param entries: 发布、链及用例索引
    :return: 是否成功提交
    """
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        result = db.execute(
            "UPDATE mcp_record SET revision=?,expiry=?,payload=? WHERE owner=? AND kind='draft' AND record_key=? AND revision=?",
            (*record_fields("draft", draft), owner, draft["draft_id"], draft["revision"]),
        )
        if result.rowcount != 1:
            return False
        db.executemany(
            "INSERT INTO mcp_record(owner,kind,record_key,revision,expiry,payload) VALUES(?,?,?,?,?,?) ON CONFLICT(owner,kind,record_key) DO UPDATE SET revision=excluded.revision,expiry=excluded.expiry,payload=excluded.payload",
            [(owner, kind, key, *record_fields(kind, value)) for kind, key, value in entries],
        )
    return True


async def commit_publication(store: Any, draft: dict, entries: list[tuple[str, str, dict]]) -> bool:
    """在后端有效事务中写入正式发布指针。

    :param store: 已认证用户的状态后端
    :param draft: 已生成的回执快照
    :param entries: 发布物索引
    :return: 是否提交成功
    """
    import asyncio
    from .mysql_store import MySQLStore

    if isinstance(store, MySQLStore):
        from tortoise.transactions import in_transaction

        async with in_transaction():
            if not await store.cas("draft", draft["draft_id"], draft["revision"], draft):
                return False
            for kind, key, value in entries:
                await store.put(kind, key, value)
        return True
    return await asyncio.to_thread(commit_sqlite, store.path, store.owner, draft, entries)
