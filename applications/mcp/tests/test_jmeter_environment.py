"""使用内存数据库验证JMeter环境匹配和脚本标签。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from fastapi import FastAPI
from tortoise import Tortoise
from tortoise.transactions import in_transaction

from applications.autotest.dependencies import get_autotest_api_services
from applications.mcp.draft_defaults import apply_defaults, publication_defaults
from applications.mcp.draft_publisher import publish
from applications.mcp.draft_schema import Save
from applications.mcp.drafts import handle as draft_handle
from applications.mcp.errors import ToolError
from applications.mcp.import_actor import ImportContext
from applications.mcp.imports import handle, receive_upload
from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
from applications.autotest.models.autotest_env_model import AutoTestEnvModel
from applications.mcp.services.autotest_jmeter_environment import match_jmeter_environments
from applications.mcp.services.autotest_jmeter_import import import_jmeter_preview, validate_jmeter_import_target
from applications.mcp.services.autotest_jmeter_tag import jmeter_tag_ids
from applications.mcp.views.autotest_jmeter_import_view import autotest_jmeter_import
from applications.user.models.user_model import User
from configure import PROJECT_CONFIG
from core.exceptions import ParameterException
from services import CTX_USERNAME
from services.data_scope import DataScope, get_tag_scope
from applications.mcp.tests.test_jmeter_import import http
from applications.mcp.tests.test_jmeter_tcp_execution import tcp_sampler
from applications.mcp.tests.test_mcp_imports import LocalContext


def _plan(*groups: str) -> bytes:
    """将多组组件拼成一份JMeter测试计划。

    :param groups: 各线程组的组件和子树
    :return: 测试计划字节
    """
    tree = "".join(f"<ThreadGroup/><hashTree>{group}</hashTree>" for group in groups)
    return (
        f"<jmeterTestPlan><hashTree><TestPlan/><hashTree>{tree}</hashTree></hashTree></jmeterTestPlan>"
    ).encode()


class JmeterEnvironmentTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        """初始化隔离的应用和环境目录。

        :return: 无
        """
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        self.services = await get_autotest_api_services()
        project = await self.services.project_curd.model.create(project_name="orders", created_user="IMPORTER")
        self.project = project.id
        self.env = await AutoTestEnvModel.create(env_name="测试")
        self.binding = await AutoTestEnvBindModel.create(
            env_enum=self.env, project_id=project.id, created_user="IMPORTER"
        )
        await AutoTestEnvConfigModel.create(
            env_bind=self.binding, config_mode="orders", config_name="订单", project_id=project.id,
            env_type="APP", config_host="https://example.test", config_port="443", created_user="IMPORTER",
        )
        app = FastAPI()
        app.include_router(autotest_jmeter_import, prefix="/yk/autotest/case")
        app.dependency_overrides[get_tag_scope] = DataScope.system
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def _preview(self, content: bytes, mode: str | None = None) -> dict:
        """通过上传接口读取原生预览。

        :param content: JMeter文件内容
        :param mode: 手动指定的配置逻辑标识
        :return: 预览主体
        """
        data = {"case_project": str(self.project)}
        if mode:
            data["request_config_mode"] = mode
        response = await self.client.post(
            "/yk/autotest/case/import_jmeter_preview", data=data, files={"file": ("orders.jmx", content)}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "success", payload["message"])
        return payload["data"]

    async def test_preview_reuses_only_visible_tags_in_project(self) -> None:
        """验证预览只读复用本应用的可见标签并优先保留显式选择。

        :return: 无
        """
        model = self.services.tag_curd.model
        source = _plan(http("甲"), http("乙"))
        await model.create(tag_project=self.project + 1, tag_name="Jmeter导入", tag_mode="导入来源")
        first = await self._preview(source)
        self.assertEqual([s["case"]["case_tags"] for s in first["scripts"]], [[], []])
        self.assertEqual(await model.filter(tag_project=self.project).count(), 0)
        tag = await model.create(
            tag_project=self.project, tag_name="Jmeter导入", tag_mode="历史分类", created_user="IMPORTER"
        )
        second = await self._preview(source)
        self.assertEqual([s["case"]["case_tags"] for s in second["scripts"]], [[tag.id], [tag.id]])
        self.assertNotIn("CASE_TAGS_REQUIRED", [i["code"] for i in second["issues"]])
        preferred = await model.create(
            tag_project=self.project, tag_name="Jmeter导入", tag_mode="导入来源", created_user="OTHER"
        )
        own = DataScope("IMPORTER", frozenset(), frozenset(), frozenset())
        self.assertEqual(await jmeter_tag_ids({self.project}, own, self.services), {self.project: tag.id})
        self.assertEqual((await self._preview(source))["scripts"][0]["case"]["case_tags"], [preferred.id])
        explicit = await model.create(tag_project=self.project, tag_name="手选")
        response = await self.client.post(
            "/yk/autotest/case/import_jmeter_preview",
            data={"case_project": str(self.project), "case_tags": str(explicit.id)},
            files={"file": ("orders.jmx", source)},
        )
        self.assertEqual(response.json()["data"]["scripts"][0]["case"]["case_tags"], [explicit.id])

    async def test_disabled_steps_and_tags_persist_on_publication(self) -> None:
        """验证多组发布共用一个导入标签并保留各请求的跳过状态。

        :return: 无
        """
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        user = await User.create(username="IMPORTER", alias="test", password="", is_superuser=True)
        self.addCleanup(CTX_USERNAME.reset, CTX_USERNAME.set(user.username))
        local = LocalContext(Path(tmp.name) / "state.db", user.id)
        ctx = ImportContext(user, local.store)
        ctx.upload_url = local.upload_url
        session = await handle("prepare_script_upload", {
            "action": "open", "request_id": "open", "project_id": self.project,
        }, ctx)
        disabled = http("停用请求", "https://example.test/off").replace(
            "<HTTPSamplerProxy ", '<HTTPSamplerProxy enabled="false" '
        )
        source = _plan(
            http("组内请求", "https://example.test/orders"),
            disabled + http("启用请求", "https://example.test/orders"),
        ).replace(b"<ThreadGroup/>", b'<ThreadGroup enabled="false"/>', 1)
        upload = await receive_upload(ctx, session["upload_session_id"], [("orders.jmx", source)])
        result = await handle("start_script_import", {
            "request_id": "all", "project_id": self.project, "file_id": upload["main_file_id"],
        }, ctx)
        self.assertFalse(result["environment_matches"])
        review = result
        for question in result["questions"]:
            self.assertEqual(question["kind"], "ENV_SELECTION_REQUIRED")
            review = await draft_handle("prepare_script", {
                "action": "revise", "request_id": "choose-" + question["question_id"],
                "draft_id": result["draft_id"], "expected_revision": review["revision"],
                "environment_answer": {
                    "question_id": question["question_id"], "env_id": self.binding.id, "config_mode": "orders",
                },
            }, ctx)
        draft = await ctx.store.get("draft", result["draft_id"])
        self.assertEqual(review["state"], "ready_for_review", review["questions"])
        self.assertEqual([s["skipped"] for group in review["scripts"] for s in group["steps"]], [True, True, False])
        self.assertEqual(await self.services.tag_curd.model.all().count(), 0)
        filtered = await handle("start_script_import", {
            "request_id": "active", "project_id": self.project, "file_id": upload["main_file_id"], "enabled_only": True,
        }, ctx)
        active = await ctx.store.get("draft", filtered["draft_id"])
        self.assertEqual(filtered["summary"]["step_count"], 1)
        self.assertEqual(active["scripts"][0]["steps"][0]["step_key"], draft["scripts"][1]["steps"][1]["step_key"])
        saved = await publish(ctx, Save(
            request_id="save", draft_id=draft["draft_id"], expected_revision=draft["revision"],
            review_id=review["review_id"], decision="confirm",
            acknowledged_issue_ids=[i["issue_id"] for i in review["issues"] if i["requires_ack"]],
        ), self.services, DataScope.system())
        tag = await self.services.tag_curd.model.get(tag_project=self.project)
        self.assertEqual((tag.tag_mode, tag.tag_name), ("导入来源", "Jmeter导入"))
        cases = [c["case_id"] for c in saved["cases"]]
        self.assertEqual(await self.services.case_curd.model.filter(id__in=cases).values_list(
            "case_tags", flat=True
        ), [[tag.id], [tag.id]])
        flags = await self.services.step_curd.model.filter(case_id__in=cases).values_list("step_name", "step_is_skipped")
        self.assertEqual(dict(flags), {"组内请求": True, "停用请求": True, "启用请求": False})

    async def test_mixed_draft_recovers_tag_and_respects_permissions(self) -> None:
        """验证软删标签按权限恢复且不同来源与手选标签互不覆盖。

        :return: 无
        """
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        user = await User.create(username="IMPORTER", alias="test", password="")
        self.addCleanup(CTX_USERNAME.reset, CTX_USERNAME.set(user.username))
        ctx = ImportContext(user, LocalContext(Path(tmp.name) / "state.db", user.id).store)
        model = self.services.tag_curd.model
        tag = await model.create(
            tag_project=self.project, tag_mode="导入来源", tag_name="Jmeter导入", state=1, created_user="IMPORTER"
        )
        manual = await model.create(tag_project=self.project, tag_name="手选")
        scripts = [{"script_key": key, "steps": []} for key in ("jmx", "edited", "other")]
        scripts[1]["tag_ids"] = [manual.id]
        draft = {
            "project_id": self.project, "scripts": scripts,
            "import_sources": {"source": {"format": "jmeter", "new_project": True, "scripts": scripts[:2]}},
        }
        draft["publication_defaults"] = publication_defaults(draft)
        with self.assertRaises(ToolError) as denied:
            async with in_transaction():
                await apply_defaults(ctx, self.services, DataScope.system(), draft)
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        self.assertEqual(await model.filter(state=0).count(), 1)
        user.is_superuser = True
        async with in_transaction():
            await apply_defaults(ctx, self.services, DataScope.system(), draft)
        ai = await model.get(tag_project=self.project, tag_name="AI生成")
        self.assertEqual([s["tag_ids"] for s in scripts], [[tag.id], [manual.id], [ai.id]])
        self.assertTrue(await model.filter(id=tag.id, state=0).exists())
        user.is_superuser = False
        async with in_transaction():
            await apply_defaults(ctx, self.services, DataScope.system(), draft)
        self.assertEqual(await model.all().count(), 3)

    def test_legacy_jmeter_source_label(self) -> None:
        """验证缺少格式字段的旧来源仅对登记过的导入脚本补标签。

        :return: 无
        """
        scripts = [{"script_key": key, "steps": []} for key in ("jmx_legacy_1", "jmx_manual")]
        plan = publication_defaults({
            "project_id": self.project, "scripts": scripts, "import_sources": {"legacy": {"scripts": scripts[:1]}},
        })
        self.assertEqual(plan["tags"]["jmx_legacy_1"]["name"], "Jmeter导入")
        self.assertEqual(plan["tags"]["jmx_manual"]["name"], "AI生成")

    async def test_tcp_environment_matches_before_saving_mixed_script(self) -> None:
        """验证TCP按主机及独立端口匹配环境并与HTTP一起导入及发布。

        :return: 无
        """
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        user = await User.create(username="IMPORTER", alias="test", password="", is_superuser=True)
        self.addCleanup(CTX_USERNAME.reset, CTX_USERNAME.set(user.username))
        local = LocalContext(Path(tmp.name) / "state.db", user.id)
        ctx = ImportContext(user, local.store)
        ctx.upload_url = local.upload_url
        session = await handle("prepare_script_upload", {
            "action": "open", "request_id": "open", "project_id": self.project,
        }, ctx)
        server = """<Arguments><collectionProp><elementProp name="host">
            <stringProp name="Argument.value">EXAMPLE.test</stringProp></elementProp></collectionProp>
            </Arguments><hashTree/>"""
        request = tcp_sampler(443, "回执", "<day>${__time(yyyyMMdd,)}</day>").replace("127.0.0.1", "${host}")
        loop = '<LoopController enabled="false"><intProp name="LoopController.loops">2</intProp></LoopController>'
        source = _plan(server + loop + "<hashTree>" + request + "</hashTree>" + http("订单", "https://example.test/list"))
        native = await self._preview(source)
        self.assertEqual((native["summary"]["tcp_requests"], native["summary"]["http_requests"]), (1, 1))
        first = native["scripts"][0]["steps"][0]["children"][0]
        self.assertTrue(first["step_is_skipped"])
        self.assertEqual(first["request_config_mode"], "orders")
        self.assertNotIn("SAVE_CONFIG_REQUIRED", {issue["code"] for issue in native["issues"]})
        upload = await receive_upload(ctx, session["upload_session_id"], [("tcp.jmx", source)])
        result = await handle("start_script_import", {
            "request_id": "mixed", "project_id": self.project, "file_id": upload["main_file_id"],
        }, ctx)
        self.assertFalse(result["environment_matches"])
        review = result
        for question in result["questions"]:
            self.assertEqual(question["kind"], "ENV_SELECTION_REQUIRED")
            review = await draft_handle("prepare_script", {
                "action": "revise", "request_id": "choose-" + question["question_id"],
                "draft_id": result["draft_id"], "expected_revision": review["revision"],
                "environment_answer": {
                    "question_id": question["question_id"], "env_id": self.binding.id, "config_mode": "orders",
                },
            }, ctx)
        draft = await ctx.store.get("draft", result["draft_id"])
        self.assertEqual(review["state"], "ready_for_review", review["questions"])
        self.assertEqual(len(review["environment_matches"]), 2)
        _, tcp, following = review["scripts"][0]["steps"]
        self.assertEqual(tcp["kind"], "tcp")
        self.assertTrue(tcp["skipped"])
        self.assertEqual(tcp["request_target"]["tcp_radix"], "10进制")
        self.assertNotIn("request_text", tcp["request_target"])
        self.assertTrue(following["step_key"].endswith("_step_1"))
        self.assertEqual(list(review["publication_defaults"]["public_apis"]), [following["step_key"]])
        saved = await publish(ctx, Save(
            request_id="save", draft_id=draft["draft_id"], expected_revision=review["revision"], review_id=review["review_id"],
            decision="confirm", acknowledged_issue_ids=[i["issue_id"] for i in review["issues"] if i["requires_ack"]],
        ), self.services, DataScope.system())
        case_id = saved["cases"][0]["case_id"]
        stored = await self.services.step_curd.model.get(case_id=case_id, step_type="TCP请求")
        self.assertTrue(stored.step_is_skipped)
        self.assertEqual(stored.request_text, first["request_text"])
        self.assertNotIn("${__", stored.request_text)
        self.assertIsNone(stored.request_url)
        self.assertIsNone(stored.request_port)
        self.assertEqual(stored.request_config_mode, "orders")
        index = await ctx.store.get("case_publication", str(case_id))
        self.assertEqual(len(index["cases"][0]["steps_execute_config"]), 2)

    async def test_tcp_missing_port_and_ambiguous_targets(self) -> None:
        """验证TCP缺失端口和同址多配置时不自动绑定且保留全部请求。

        :return: 无
        """
        request = tcp_sampler(443, "已配置", "payload").replace("127.0.0.1", "example.test")
        missing = request.replace(">443<", "><")
        other = request.replace(">443<", ">444<")
        source = _plan(request + missing + other)
        preview = await self._preview(source)
        self.assertEqual([s["request_config_mode"] for s in preview["scripts"][0]["steps"]], ["orders", None, None])
        self.assertIn("TCP_TARGET_REQUIRED", {i["code"] for i in preview["issues"]})
        await AutoTestEnvConfigModel.create(
            env_bind=self.binding, config_mode="tcp", config_name="同址", project_id=self.project,
            env_type="APP", config_host="example.test", config_port="443", created_user="IMPORTER",
        )
        ambiguous = await self._preview(source)
        self.assertTrue(all(s["request_config_mode"] is None for s in ambiguous["scripts"][0]["steps"]))
        warning, = [i for i in ambiguous["issues"] if i["code"] == "SAVE_CONFIG_REQUIRED"]
        self.assertEqual(len(warning["affected_step_refs"]), 3)
        self.assertEqual(await AutoTestEnvConfigModel.all().count(), 2)

    async def test_mixed_groups_and_nested_steps(self) -> None:
        """验证多组嵌套请求只绑定唯一地址并保留未命中的步骤与查询参数。

        :return: 无
        """
        group = f"""<LoopController><intProp name="LoopController.loops">2</intProp></LoopController><hashTree>
            <IfController><stringProp name="IfController.condition">true</stringProp></IfController><hashTree>
            {http("已匹配", "https://EXAMPLE.test:443/orders?id=7")}
            {http("其他端口", "https://example.test:8443/order")}
            </hashTree></hashTree>{http("动态地址", "https://${host}/orders")}{http("其他协议")}"""
        preview = await self._preview(_plan(group, http("另一组", "https://example.test/list")))
        first, second = preview["scripts"]
        loop, dynamic, other = first["steps"]
        matched, missing = loop["children"][0]["branch_items"][0]["branch_children"]
        self.assertEqual((matched["request_config_mode"], matched["request_url"]), ("orders", "/orders"))
        self.assertEqual(matched["request_params"][0]["value"], "7")
        self.assertEqual(second["steps"][0]["request_config_mode"], "orders")
        self.assertEqual(second["steps"][0]["request_url"], "/list")
        self.assertEqual([step["request_url"] for step in (missing, dynamic, other)], [
            "https://example.test:8443/order", "https://${host}/orders", "http://example.test/orders",
        ])
        self.assertTrue(all(step["request_config_mode"] is None for step in (missing, dynamic, other)))
        self.assertFalse(missing["step_is_skipped"])
        refs = {ref["step_no"]: ref["node_ref"] for ref in first["node_refs"]}
        warning, = [issue for issue in preview["issues"] if issue["code"] == "SAVE_CONFIG_REQUIRED"]
        self.assertEqual(warning["affected_step_refs"], [refs[s["step_no"]] for s in (missing, dynamic, other)])
        self.assertEqual(await AutoTestEnvConfigModel.all().count(), 1)

    async def test_ambiguous_hidden_and_inactive_configs(self) -> None:
        """验证跨应用及不可见或停用配置不参与匹配且同址多环境不会被代选。

        :return: 无
        """
        other = await AutoTestEnvBindModel.create(
            env_enum=self.env, project_id=self.project + 1, created_user="IMPORTER"
        )
        hidden = await AutoTestEnvBindModel.create(
            env_enum=await AutoTestEnvModel.create(env_name="其他"), project_id=self.project, created_user="OTHER"
        )
        await AutoTestEnvConfigModel.bulk_create([
            AutoTestEnvConfigModel(
                env_bind=binding, project_id=binding.project_id, config_mode=mode, config_name=mode,
                env_type="APP", config_host="https://example.test", state=state, created_user=owner,
            )
            for binding, mode, state, owner in (
                (other, "other", 0, "IMPORTER"),
                (hidden, "orders", 0, "IMPORTER"),
                (self.binding, "hidden", 0, "OTHER"),
                (self.binding, "deleted", 1, "IMPORTER"),
            )
        ])
        source = _plan(http("订单", "https://example.test/orders"))
        restricted = DataScope("IMPORTER", frozenset(), frozenset(), frozenset())
        preview = import_jmeter_preview(source, self.project, [], None)
        await match_jmeter_environments(preview, self.project, restricted, self.services)
        self.assertEqual(preview["scripts"][0]["steps"][0]["request_config_mode"], "orders")
        self.assertNotIn("SAVE_CONFIG_REQUIRED", [issue["code"] for issue in preview["issues"]])
        ambiguous = await self._preview(source)
        request = ambiguous["scripts"][0]["steps"][0]
        self.assertIsNone(request["request_config_mode"])
        self.assertEqual(request["request_url"], "https://example.test/orders")
        self.assertIn("SAVE_CONFIG_REQUIRED", [issue["code"] for issue in ambiguous["issues"]])

    async def test_explicit_config_keeps_original_url_and_validation(self) -> None:
        """验证显式配置保留原始绝对地址并拒绝无效标识。

        :return: 无
        """
        source = _plan(http("订单", "https://example.test/orders"))
        preview = await self._preview(source, "orders")
        step = preview["scripts"][0]["steps"][0]
        self.assertEqual(step["request_url"], "https://example.test/orders")
        self.assertEqual(step["request_config_mode"], "orders")
        self.assertNotIn("SAVE_CONFIG_REQUIRED", [issue["code"] for issue in preview["issues"]])
        with self.assertRaises(ParameterException):
            await validate_jmeter_import_target(self.project, [], "unknown", DataScope.system(), self.services)

    async def test_unavailable_environment_preserves_request(self) -> None:
        """验证无效配置或停用环境均保留原请求并继续预览。

        :return: 无
        """
        source = _plan(http("订单", "https://example.test/orders"))
        await AutoTestEnvConfigModel.filter(env_bind_id=self.binding.id).update(config_port="invalid")
        malformed = await self._preview(source)
        await AutoTestEnvConfigModel.filter(env_bind_id=self.binding.id).update(config_port="443")
        await AutoTestEnvBindModel.filter(id=self.binding.id).update(state=1)
        inactive = await self._preview(source)
        for preview in (malformed, inactive):
            step = preview["scripts"][0]["steps"][0]
            self.assertIsNone(step["request_config_mode"])
            self.assertEqual(step["request_url"], "https://example.test/orders")
            self.assertFalse(step["step_is_skipped"])
            self.assertIn("SAVE_CONFIG_REQUIRED", [issue["code"] for issue in preview["issues"]])
