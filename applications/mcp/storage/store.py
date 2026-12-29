"""按账号持久化草稿版本、导入清单、操作回执与授权状态。"""

from __future__ import annotations

import json
import secrets
import time
from datetime import datetime
from typing import Any

from tortoise.exceptions import IntegrityError
from tortoise.transactions import in_transaction

Record = dict[str, Any]
TABLE = "tbx_autotest_mcp_record"
_TEMPORARY = {"upload", "file", "capture", "oauth_request", "oauth_code", "oauth_access"}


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
        async with in_transaction() as db:
            if not await self.cas("draft", draft["draft_id"], draft["revision"], draft):
                return False
            # 使用当前事务的批量写入，草稿和所有发布索引一起提交或回滚。
            if entries:
                await db.execute_many(
                    f"INSERT INTO {TABLE} (owner,kind,record_key,revision,expiry,payload) "
                    "VALUES (%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                    "revision=VALUES(revision),expiry=VALUES(expiry),payload=VALUES(payload)",
                    [(self.owner, kind, key, *record_fields(kind, value)) for kind, key, value in entries],
                )
        return True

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
    return StateStore(user_id)
