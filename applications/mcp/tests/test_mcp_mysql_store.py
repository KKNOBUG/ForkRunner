"""在显式指定的独立MySQL测试库回归并发回执与发布事务。"""

import asyncio
import os
import secrets
import time
import unittest
from unittest.mock import patch

from tortoise import connections
from tortoise.transactions import in_transaction

from applications.mcp.storage.mysql_store import gateway_database
from applications.mcp.storage.store import user_store
from applications.mcp.tests.mysql_fixture import STATE_DDL
from configure import PROJECT_CONFIG


@unittest.skipUnless(os.getenv("MCP_TEST_MYSQL_SOCKET"), "需要独立 MySQL 测试套接字")
class MySQLPublicationTest(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_receipt_expiry_and_group_rollback(self) -> None:
        """验证并发写不争抢过期索引且业务事务回滚全部发布标识。

        :return: 无
        """
        credentials = {
            "unix_socket": os.environ["MCP_TEST_MYSQL_SOCKET"],
            "host": "localhost",
            "port": 0,
            "user": "root",
            "password": "",
            "database": "mcp_isolated_test",
        }
        config = {"default": {"engine": "tortoise.backends.mysql", "credentials": credentials}}
        owner = secrets.randbits(61) + 1
        store = user_store(owner)
        with patch.object(PROJECT_CONFIG, "DATABASE_CONNECTIONS", config):
            async with gateway_database():
                db = connections.get("default")
                await db.execute_script(STATE_DDL)
                draft = {"draft_id": "example", "revision": 1, "state": "ready_for_review"}
                await store.put("capture", "expired", {"expires_at": time.time() - 100})
                try:
                    created = await asyncio.gather(*(store.cas("draft", "example", 0, draft) for _ in range(8)))
                    self.assertEqual(sum(created), 1)
                    new_capture = {"expires_at": time.time() + 60}
                    reused = await asyncio.gather(
                        *(store.cas("capture", "expired", 0, new_capture) for _ in range(8))
                    )
                    self.assertEqual(sum(reused), 1)
                    entries = [
                        ("publication", "example", {"case_id": 42}),
                        ("case_publication", "42", {"draft_id": "example"}),
                    ]
                    await store.put("case_publication", "42", {"draft_id": "previous"})
                    published = {**draft, "state": "published"}
                    with self.assertRaisesRegex(RuntimeError, "模拟事务回滚"):
                        async with in_transaction():
                            self.assertTrue(await store.commit_publication(published, entries))
                            raise RuntimeError("模拟事务回滚")
                    self.assertEqual(await store.get("draft", "example"), draft)
                    self.assertIsNone(await store.get("publication", "example"))
                    self.assertEqual(await store.get("case_publication", "42"), {"draft_id": "previous"})
                    self.assertTrue(await store.commit_publication(published, entries))
                    self.assertEqual(await store.get("publication", "example"), {"case_id": 42})
                    self.assertEqual(await store.get("case_publication", "42"), {"draft_id": "example"})
                    self.assertIsNone(await user_store(owner + 1).get("publication", "example"))
                finally:
                    await db.execute_query("DELETE FROM tbx_autotest_mcp_record WHERE owner=%s", [owner])
