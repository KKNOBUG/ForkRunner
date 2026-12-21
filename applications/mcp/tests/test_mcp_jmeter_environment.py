"""通过MCP导入与发布入口回归JMX环境计划。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import IsolatedAsyncioTestCase

from tortoise import Tortoise

from applications.autotest.dependencies import get_autotest_api_services
from applications.mcp.draft_publisher import publish
from applications.mcp.draft_schema import Save
from applications.mcp.drafts import handle as draft_handle, preview
from applications.mcp.errors import ToolError
from applications.mcp.import_actor import ImportContext
from applications.mcp.imports import handle, receive_upload
from applications.autotest.models.autotest_env_model import AutoTestEnvModel
from applications.user.models.user_model import User
from configure import PROJECT_CONFIG
from services import CTX_USERNAME, DataScope
from applications.mcp.tests.test_jmeter_import import http
from applications.mcp.tests.test_mcp_imports import LocalContext


def _source(name: str, paso: str = "ORD") -> bytes:
    """构造同址跨分支请求与不同环境待选目标。

    :param name: 线程组名称
    :param paso: 初始应用标识
    :return: JMX文件字节
    """
    return f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree>
        <ThreadGroup testname="{name}"/><hashTree><Arguments><collectionProp>
            <elementProp name="paso"><stringProp name="Argument.value">{paso}</stringProp></elementProp>
            <elementProp name="UAT1"><stringProp name="Argument.value">orders.test</stringProp></elementProp>
            <elementProp name="ip"><stringProp name="Argument.value">orders.test</stringProp></elementProp>
        </collectionProp></Arguments><hashTree/>
        {http('订单', 'https://${ip}:443/query')}
        <IfController><stringProp name="IfController.condition">true</stringProp></IfController><hashTree>
            {http('查询', 'https://orders.test/detail')}
        </hashTree>{http('客户', 'http://account.test/open')}
        </hashTree></hashTree></hashTree></jmeterTestPlan>""".encode()


class JmeterEnvironmentTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        """准备隔离数据库、平台应用和导入账号。

        :return: 无
        """
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        user = await User.create(username="IMPORTER", alias="test", password="", is_superuser=True)
        self.addCleanup(CTX_USERNAME.reset, CTX_USERNAME.set(user.username))
        local = LocalContext(Path(self.enterContext(TemporaryDirectory())) / "state.db", user.id)
        self.ctx = ImportContext(user, local.store)
        self.ctx.upload_url = local.upload_url
        self.services = await get_autotest_api_services()
        await self.services.project_curd.model.create(id=1, project_name="Orders", project_mark="ORD", created_user=user.username)

    async def _import(self, name: str, source: bytes, **options: Any) -> dict:
        """按独立会话上传文件并取得初始计划。

        :param name: 请求标识
        :param source: JMX内容
        :param options: 本次导入选项
        :return: MCP导入回执
        """
        session = await handle("prepare_script_upload", {
            "action": "open", "request_id": name + "_open", "project_id": 1,
        }, self.ctx)
        files = await receive_upload(self.ctx, session["upload_session_id"], [("orders.jmx", source)])
        return await handle("start_script_import", {
            "request_id": name, "project_id": 1, "file_id": files["main_file_id"], **options,
        }, self.ctx)

    async def _save(self, review: dict) -> dict:
        """发布已完成审阅的导入草稿。

        :param review: 草稿预览
        :return: 事务发布回执
        """
        self.assertEqual(review["state"], "ready_for_review", review["questions"])
        request = Save(
            request_id=review["draft_id"], draft_id=review["draft_id"], expected_revision=review["revision"],
            review_id=review["review_id"], decision="confirm",
            acknowledged_issue_ids=[item["issue_id"] for item in review["issues"] if item["requires_ack"]],
        )
        return await publish(self.ctx, request, self.services, DataScope.system())

    async def test_deferred_creation_and_reuse(self) -> None:
        """验证补选后一次建环境并在下一次独立导入时自动复用。

        :return: 无
        """
        first = await self._import("first", _source("第一份"))
        group, = first["jmeter_environments"]
        self.assertEqual((group["action"], group["env_name"], len(group["affected_keys"])), ("create", "UAT1", 2))
        question, = first["questions"]
        self.assertEqual(question["origin"], "http://account.test")
        review = await draft_handle("prepare_script", {
            "action": "revise", "request_id": "pick", "draft_id": first["draft_id"], "expected_revision": 1,
            "jmeter_environment": {"env_name": "UAT1", "config_names": {"https://orders.test": "订单服务"}},
        }, self.ctx)
        self.assertEqual(await AutoTestEnvModel.all().count(), 0)
        receipt = await self._save(review)
        self.assertEqual(await self._save(review), receipt)
        self.assertEqual([p["action"] for p in receipt["jmeter_environments"]], ["created", "created"])
        second = await self._import("second", _source("第二份"))
        self.assertEqual(len(second["environment_matches"]), 3)
        self.assertFalse(second["questions"])
        self.assertEqual(second["jmeter_environments"][0]["config_name"], "订单服务")
        draft = await self.ctx.store.get("draft", second["draft_id"])
        again = await self._save(preview(draft))
        self.assertEqual([p["action"] for p in again["jmeter_environments"]], ["reused", "reused"])
        self.assertEqual([p["env_ref"] for p in receipt["jmeter_environments"]],
                         [p["env_ref"] for p in again["jmeter_environments"]])
        self.assertEqual(await self.services.env_curd.model.all().count(), 1)
        self.assertEqual(await self.services.env_config_curd.model.all().count(), 2)

    async def test_project_conflict_and_ambiguous_alias(self) -> None:
        """验证文件中的应用冲突和同值别名不会触发自动创建。

        :return: 无
        """
        conflict = await self._import("project", _source("不同应用", "OTHER"))
        self.assertFalse(conflict["jmeter_environments"])
        self.assertEqual({q["kind"] for q in conflict["questions"]}, {"ENV_JMETER_CONFLICT"})
        other = b'<elementProp name="appPaso"><stringProp name="Argument.value">OTHER</stringProp></elementProp>'
        mixed = await self._import("mixed", _source("多个应用").replace(b"<collectionProp>", b"<collectionProp>" + other))
        self.assertFalse(mixed["jmeter_environments"])
        self.assertEqual({q["kind"] for q in mixed["questions"]}, {"ENV_JMETER_CONFLICT"})
        source = _source("多环境").replace(b'name="ip"', b'name="SIT2"').replace(b'${ip}', b'orders.test')
        ambiguous = await self._import("aliases", source)
        self.assertFalse(ambiguous["jmeter_environments"])
        self.assertIn("ENV_JMETER_CONFLICT", {q["kind"] for q in ambiguous["questions"]})
        self.assertEqual(await AutoTestEnvModel.all().count(), 0)

    async def test_merge_keeps_user_selected_environment(self) -> None:
        """补传相同来源时保留用户指定的环境并继续延迟创建。

        :return: 无
        """
        source = _source("补传")
        first = await self._import("original", source, env_name="SIT2")
        target = {"draft_id": first["draft_id"], "expected_revision": first["revision"]}
        merged = await self._import("merge", source, target=target)
        self.assertEqual(merged["target_outcome"], "merged")
        self.assertEqual([p["env_name"] for p in merged["jmeter_environments"]], ["SIT2", "SIT2"])
        self.assertFalse(merged["questions"])
        self.assertEqual(await AutoTestEnvModel.all().count(), 0)

    async def test_conflicting_name_and_dynamic_address(self) -> None:
        """验证同名异址只阻止冲突组且未知目标不能凭环境名创建配置。

        :return: 无
        """
        source = _source("改名").replace("客户".encode(), "订单".encode())
        result = await self._import("duplicate", source, env_name="SIT2")
        self.assertEqual(result["questions"][0]["kind"], "ENV_JMETER_CONFLICT")
        self.assertEqual(len(result["jmeter_environments"]), 1)
        with self.assertRaises(ToolError):
            await draft_handle("prepare_script", {
                "action": "revise", "request_id": "invalid", "draft_id": result["draft_id"], "expected_revision": 1,
                "jmeter_environment": {"config_names": {"https://unknown.test": "其他"}},
            }, self.ctx)
        dynamic = await self._import("dynamic", _source("动态").replace(b'account.test', b'${missing}'), env_name="UAT1")
        self.assertEqual(len(dynamic["jmeter_environments"]), 1)
        self.assertEqual(dynamic["questions"][0]["origin"], "")
        self.assertEqual(await self.services.env_config_curd.model.all().count(), 0)
