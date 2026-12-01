"""按账号持久化草稿版本、导入清单、操作回执与授权状态。"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

Record = dict[str, Any]
_SCHEMA = """CREATE TABLE IF NOT EXISTS mcp_record (
    owner INTEGER NOT NULL, kind TEXT NOT NULL, record_key TEXT NOT NULL,
    revision INTEGER NOT NULL, expiry REAL, payload TEXT NOT NULL,
    PRIMARY KEY (owner,kind,record_key)
)"""
_TEMPORARY = {"upload", "file", "capture", "oauth_request", "oauth_code", "oauth_access", "oauth_refresh"}


def record_fields(kind: str, value: Record) -> tuple[int, float | None, str]:
    """为状态库生成统一的版本、时效与JSON值。

    :param kind: 资源种类
    :param value: 记录数据
    :return: 修订、过期时间及序列化内容
    """
    expiry = value.get("expires_at") if kind in _TEMPORARY else None
    if isinstance(expiry, str):
        expiry = datetime.fromisoformat(expiry).timestamp()
    return int(value.get("revision", 1)), expiry, json.dumps(value, ensure_ascii=False, allow_nan=False)


class StateStore:
    """通过独立连接及原子SQL更新共享同一账号的状态。"""

    def __init__(self, path: Path, owner: int) -> None:
        """绑定状态库和服务端已验证的账号。

        :param path: 数据文件路径
        :param owner: 账号标识
        :return: 无
        """
        self.path = path
        self.owner = owner

    def _execute(self, action: str, kind: str, key: str, value: Record | None, expected: int) -> Any:
        """在一次数据库事务内执行有归属条件的操作。

        :param action: 读写操作
        :param kind: 资源类别
        :param key: 资源键
        :param value: 待写内容
        :param expected: 调用者读取的修订
        :return: 记录、列表或比较交换结果
        """
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute(_SCHEMA)
            db.execute(
                "CREATE INDEX IF NOT EXISTS mcp_record_expiry ON mcp_record(expiry) WHERE expiry IS NOT NULL"
            )
            db.execute("DELETE FROM mcp_record WHERE expiry <= ?", (time.time(),))
            selector = (self.owner, kind, key)
            where = " WHERE owner=? AND kind=? AND record_key=?"
            if action == "list":
                rows = db.execute(
                    "SELECT payload FROM mcp_record WHERE owner=? AND kind=? ORDER BY rowid DESC", selector[:2]
                )
                return [json.loads(row[0]) for row in rows]
            if action in {"get", "take"}:
                row = db.execute("SELECT payload FROM mcp_record" + where, selector).fetchone()
                if action == "take" and row:
                    db.execute("DELETE FROM mcp_record" + where, selector)
                return json.loads(row[0]) if row else None
            assert value is not None
            fields = record_fields(kind, value)
            insert = "INSERT INTO mcp_record(owner,kind,record_key,revision,expiry,payload) VALUES(?,?,?,?,?,?)"
            if action == "put":
                db.execute(
                    insert + " ON CONFLICT(owner,kind,record_key) DO UPDATE SET revision=excluded.revision,"
                    "expiry=excluded.expiry,payload=excluded.payload",
                    selector + fields,
                )
                return True
            if expected == 0:
                return db.execute(insert + " ON CONFLICT DO NOTHING", selector + fields).rowcount == 1
            return (
                db.execute(
                    "UPDATE mcp_record SET revision=?,expiry=?,payload=?" + where + " AND revision=?",
                    fields + selector + (expected,),
                ).rowcount
                == 1
            )

    async def _call(
        self, action: str, kind: str, key: str, value: Record | None = None, expected: int = 0
    ) -> Any:
        """将本地状态库的阻塞操作交给后台线程。

        :param action: 操作名
        :param kind: 资源类别
        :param key: 资源键
        :param value: 待写值
        :param expected: 当前修订
        :return: 数据库结果
        """
        return await asyncio.to_thread(self._execute, action, kind, key, value, expected)

    async def get(self, kind: str, key: str) -> Record | None:
        """读取归属账号的记录。

        :param kind: 资源类别
        :param key: 资源键
        :return: 记录或空值
        """
        return await self._call("get", kind, key)

    async def list(self, kind: str) -> list[Record]:
        """按新建顺序倒序查询账号记录。

        :param kind: 资源类别
        :return: 记录列表
        """
        return await self._call("list", kind, "")

    async def take(self, kind: str, key: str) -> Record | None:
        """原子取走一次性凭证。

        :param kind: 资源类别
        :param key: 资源键
        :return: 未被领取的记录或空值
        """
        return await self._call("take", kind, key)

    async def put(self, kind: str, key: str, value: Record) -> None:
        """保存指定账号的记录。

        :param kind: 资源类别
        :param key: 资源键
        :param value: 记录内容
        :return: 无
        """
        await self._call("put", kind, key, value)

    async def cas(self, kind: str, key: str, expected_revision: int, value: Record) -> bool:
        """在修订一致时保存记录。

        :param kind: 资源类别
        :param key: 资源键
        :param expected_revision: 预期修订，零表示新建
        :param value: 含新修订的记录
        :return: 写入是否成功
        """
        return await self._call("cas", kind, key, value, expected_revision)

    async def commit_publication(self, draft: Record, entries: list[tuple[str, str, Record]]) -> bool:
        """提交草稿状态及其全部发布索引。

        :param draft: 已发布的草稿修订
        :param entries: 多个正式资源索引
        :return: 修订是否仍可写入
        """
        from .draft_commit import commit_publication

        return await commit_publication(self, draft, entries)

    async def create(self, kind: str, value: Record) -> str:
        """分配不透明标识后保存记录。

        :param kind: 资源类别
        :param value: 记录内容
        :return: 资源键
        """
        key = secrets.token_urlsafe(24)
        await self.put(kind, key, value)
        return key


def user_store(user_id: int) -> StateStore:
    """按平台配置创建账号状态库入口。

    :param user_id: 平台已验证账号
    :return: 所有者隔离的状态库
    """
    from configure import PROJECT_CONFIG

    if PROJECT_CONFIG.MCP_STORE_BACKEND == "mysql":
        from .mysql_store import MySQLStore

        return MySQLStore(user_id)
    return StateStore(Path(PROJECT_CONFIG.MCP_STATE_PATH), user_id)
