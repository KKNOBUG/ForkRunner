"""在隔离库检验MCP的JMeter环境发布及失败回滚。"""

import asyncio
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from tortoise import Tortoise
from tortoise.transactions import in_transaction

from applications.autotest.dependencies import get_autotest_api_services
from applications.mcp.draft_environment import CREATE_APP_CONFIG
from applications.mcp.errors import ToolError
from applications.mcp.jmeter_publication import apply_jmeter_environments, restore_jmeter_environments
from applications.autotest.models.autotest_env_model import AutoTestEnvModel
from configure import PROJECT_CONFIG
from services import CTX_USERNAME, DataScope
from applications.mcp.tests.test_mcp_drafts import Context


def _draft() -> dict:
    """构建含同址HTTP和独立TCP目标的已审阅环境计划。

    :return: 包含两组待建配置及三个请求的草稿
    """
    return {
        "project_id": 1,
        "scripts": [{"steps": [
            {"step_key": "one", "kind": "http", "request": {"url": "https://example.test:443/query"}},
            {"step_key": "if", "kind": "if", "branches": [{"branch_key": "yes", "steps": [
                {"step_key": "two", "kind": "http", "request": {"url": "https://example.test/check"}},
                {"step_key": "three", "kind": "tcp", "project_id": 1, "skipped": True,
                 "tcp": {"request_url": "example.test", "request_port": "9021", "request_text": "example"}},
            ]}]},
        ]}],
        "jmeter_environments": [
            {"project_id": 1, "env_name": "UAT1", "config_name": "查询", "action": "create",
             "protocol": "http", "origin": "https://example.test", "affected_keys": ["one", "two"]},
            {"project_id": 1, "env_name": "UAT1", "config_name": "签约", "action": "create",
             "protocol": "tcp", "origin": "tcp://example.test:9021", "affected_keys": ["three"]},
        ],
    }


class JmeterPublicationTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        """初始化临时账号和内存平台库。

        :return: 无
        """
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        self.ctx = Context(self.enterContext(TemporaryDirectory()))
        self.addCleanup(CTX_USERNAME.reset, CTX_USERNAME.set("IMPORTER"))
        self.services = await get_autotest_api_services()
        self.scope = DataScope.system()
        self.configs = self.services.env_config_curd.model
        self.bindings = self.services.env_curd.model
        await self.services.project_curd.model.create(id=1, project_name="test", created_user="IMPORTER")

    async def _publish(self, draft: dict) -> list[dict]:
        """以单个发布事务写入环境配置。

        :param draft: 已审阅的草稿
        :return: 环境发布回执
        """
        async with in_transaction():
            return await apply_jmeter_environments(self.ctx, self.services, self.scope, draft)

    async def test_repeat_and_restore(self) -> None:
        """验证重复发布、同址改名及回执重建均保留原环境引用。

        :return: 无
        """
        saved = _draft()
        first = await self._publish(saved)
        self.assertEqual([r["action"] for r in first], ["created", "created"])
        self.assertEqual(await self.bindings.all().count(), 1)
        self.assertEqual(await self.configs.all().count(), 2)
        self.assertEqual(await self.configs.filter(config_name="查询").values_list("config_host", "config_port"),
                         [("https://example.test", "443")])
        self.assertEqual(await self.configs.filter(config_name="签约").values_list("config_host", "config_port"),
                         [("example.test", "9021")])
        retry = _draft()
        retry["jmeter_environments"][0]["config_name"] = "模型另取的名称"
        repeated = await self._publish(retry)
        self.assertEqual([r["action"] for r in repeated], ["reused", "reused"])
        self.assertEqual(saved["environment_matches"], retry["environment_matches"])
        self.assertEqual(await self.configs.all().count(), 2)
        recovered = _draft()
        restore_jmeter_environments(recovered, first)
        restore_jmeter_environments(recovered, first)
        self.assertEqual(recovered, saved)
        self.assertEqual(len(saved["environment_matches"]), 3)
        http, branch = saved["scripts"][0]["steps"]
        other, tcp = branch["branches"][0]["steps"]
        self.assertEqual(http["request"]["url"], "/query")
        self.assertEqual(other["request"]["url"], "/check")
        self.assertEqual(http["env_ref"], other["env_ref"])
        self.assertEqual(tcp["tcp"], {"request_text": "example"})
        self.assertTrue(tcp["skipped"])

    async def test_two_drafts_and_origin_drift(self) -> None:
        """验证两个草稿并发提交和复用配置在审阅后被改址的处理。

        :return: 无
        """
        one, two = _draft(), _draft()
        matches = await asyncio.gather(self._publish(one), self._publish(two))
        self.assertEqual({m[0]["action"] for m in matches}, {"created", "reused"})
        self.assertEqual(await self.configs.all().count(), 2)
        one["jmeter_environments"] = [{**row, "action": "reuse"} for row in matches[0]]
        await self._publish(one)
        await self.configs.filter(config_name="查询").update(config_host="https://other.test")
        with self.assertRaises(ToolError):
            await self._publish(one)
        self.assertEqual(await self.configs.all().count(), 2)

    async def test_conflict_and_deleted_config(self) -> None:
        """验证同名异址及软删配置都不会自动覆盖或恢复。

        :return: 无
        """
        await self._publish(_draft())
        await self.configs.filter(config_name="查询").update(config_host="https://other.test")
        with self.assertRaises(ToolError) as raised:
            await self._publish(_draft())
        self.assertEqual(raised.exception.code, "ENV_CONFIG_CONFLICT")
        await self.configs.filter(config_name="查询").update(config_host="https://example.test", state=1)
        with self.assertRaises(ToolError):
            await self._publish(_draft())
        self.assertEqual(await self.configs.filter(state=1).count(), 1)
        await self.bindings.all().update(state=1)
        with self.assertRaises(ToolError):
            await self._publish(_draft())
        self.assertEqual(await self.bindings.filter(state=1).count(), 1)

    async def test_same_address_across_protocols(self) -> None:
        """验证同一主机端口的HTTP和TCP不能同时自动建两条配置。

        :return: 无
        """
        draft = _draft()
        draft["jmeter_environments"][1]["origin"] = "tcp://example.test:443"
        draft["scripts"][0]["steps"][1]["branches"][0]["steps"][1]["tcp"]["request_port"] = "443"
        with self.assertRaises(ToolError) as raised:
            await self._publish(draft)
        self.assertEqual(raised.exception.code, "ENV_CONFIG_CONFLICT")
        self.assertEqual(await self.configs.all().count(), 0)

    async def test_unreadable_match_cannot_be_replaced(self) -> None:
        """验证可见范围收窄后不得以新增替代不可见的同地址配置。

        :return: 无
        """
        await self._publish(_draft())
        await self.configs.filter(config_name="签约").update(created_user="OTHER")
        self.scope = DataScope("IMPORTER", frozenset(), frozenset(), frozenset(),
                               _owner_depts={"IMPORTER": 1, "OTHER": 2})
        with self.assertRaises(ToolError) as raised:
            await self._publish(_draft())
        self.assertEqual(raised.exception.code, "NOT_FOUND")
        self.assertEqual(await self.configs.all().count(), 2)

    async def test_rollback_and_permission(self) -> None:
        """验证权限不足或调用方发布失败不会留下新建配置和绑定。

        :return: 无
        """
        async def check_route(method: str, path: str) -> None:
            """限制该账号新增APP配置。

            :param method: 请求方法
            :param path: 平台路由
            :return: 无
            :raises ToolError: 访问未授权的创建路由
            """
            if method == "POST" and path == CREATE_APP_CONFIG:
                raise ToolError("FORBIDDEN", "无权限")

        with self.assertRaisesRegex(ToolError, "脚本失败"):
            async with in_transaction():
                await apply_jmeter_environments(self.ctx, self.services, self.scope, _draft())
                raise ToolError("VALIDATION_FAILED", "脚本失败")
        self.ctx.require_route = check_route
        with self.assertRaisesRegex(ToolError, "无权限"):
            await self._publish(_draft())
        self.assertEqual(await self.configs.all().count(), 0)
        self.assertEqual(await self.bindings.all().count(), 0)
        self.assertEqual(await AutoTestEnvModel.all().count(), 0)
