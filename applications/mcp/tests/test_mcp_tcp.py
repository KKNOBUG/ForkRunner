"""验证TCP草稿到原生步骤的转换和发布权限。"""

from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from pydantic import ValidationError
from tortoise import Tortoise

from applications.autotest.dependencies import get_autotest_api_services
from applications.mcp.draft_compile import check_step, compile_step
from applications.mcp.draft_copy import copy_node
from applications.mcp.draft_flow import verify_samples
from applications.mcp.draft_publisher import publish
from applications.mcp.draft_schema import Save, Step, Verify, dump
from applications.mcp.drafts import handle
from applications.mcp.errors import ToolError
from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
from applications.autotest.models.autotest_env_model import AutoTestEnvModel
from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
from applications.autotest.services.autotest_runtime.exchange.extractors import Extractors
from applications.autotest.services.autotest_runtime.protocol_tcp import resolve_tcp_frame_config
from common.request.tcp_async_utils import AioTcpClient
from services import CTX_USERNAME, DataScope
from applications.mcp.tests.test_mcp_drafts import Context, script


def tcp_step() -> dict:
    """构建含响应提取的TCP请求。

    :return: 绑定测试环境的草稿步骤
    """
    return {
        "step_key": "send", "kind": "tcp", "name": "查询", "project_id": 1,
        "env_ref": {"env_id": 1, "config_mode": "echo"},
        "tcp": {
            "request_args_type": "xml", "request_text": "<name>测试</name>",
            "tcp_radix": "10进制", "tcp_radix_length": 8, "tcp_datagram_length": "不包含长度位",
            "tcp_request_end_symbol": r"\r\n", "tcp_response_end_symbol": "",
            "tcp_connect_type": "短连接", "tcp_encoding": "UTF-8", "tcp_hex_string": False,
            "tcp_response_timeout": 60,
            "extract_variables": [{
                "name": "code", "source": "response text", "scope": "SOME",
                "index": 1, "expr": "<code>(.*?)</code>",
            }],
        },
    }


class TcpDraftTests(IsolatedAsyncioTestCase):
    def test_tcp_json_payload(self) -> None:
        """验证TCP的JSON对象在草稿、编译和复制中保留原始字段类型。

        :return: 无
        """
        step = tcp_step()
        step["tcp"].update(request_args_type="raw", request_text='{"codes":["001",1,true,null]}')
        typed = dump(Step.model_validate(step))
        self.assertFalse(check_step(typed))
        native = compile_step(typed, {}, {"send": 1})
        self.assertEqual(native["step_type"], "TCP请求")
        self.assertEqual(native["request_args_type"], "json")
        self.assertEqual(native["request_body"], {"codes": ["001", 1, True, None]})
        self.assertNotIn("request_text", native)
        restored = copy_node({**native, "step_id": 2}, {"send": typed}, [], {2: "send"})
        self.assertEqual(restored["tcp"], typed["tcp"])
        step["tcp"]["request_body"] = {}
        with self.assertRaises(ValidationError):
            Step.model_validate(step)

    def test_tcp_extraction_samples(self) -> None:
        """验证TCP离线样例与原生响应文本提取使用相同的命中条件。

        :return: 无
        """
        draft = {"scripts": [script("orders", [tcp_step()])], "observations": [], "inputs": [], "bindings": []}
        for text, expected in (("<code>OK</code>", "passed"), ("<missing/>", "failed"), (None, "unverified")):
            samples = [{"step_key": "send", "response": {"body": text}}] if text is not None else []
            result = verify_samples(draft, Verify(draft_id="test", revision=1, samples=samples))
            self.assertEqual(result["checks"][0]["status"], expected)

    def test_copy_compile_frame_and_extract(self) -> None:
        """核对编译和复制保留报文帧及首组提取并丢弃来源地址。

        :return: 无
        """
        step = tcp_step()
        step["tcp"].update(request_url="source.invalid", request_port="1234")
        step["tcp"]["extract_variables"][0].pop("scope")
        native = compile_step(dump(Step.model_validate(step)), {}, {"send": 1})
        self.assertEqual(native["extract_variables"][0]["scope"], "SOME")
        self.assertNotIn("request_url", native)
        self.assertNotIn("request_port", native)
        model = AutoTestStepTreeUpdateItem.model_validate(native)
        frame = resolve_tcp_frame_config(model)
        payload = AioTcpClient()._build_payload(
            model.request_text, frame.frame_mode, frame.radix_length, frame.encoding,
            radix=frame.radix, include_length_prefix=frame.include_length_prefix,
            request_end_symbol=frame.request_end_symbol, hex_string=frame.hex_string,
        )
        self.assertEqual(payload, b"00000019" + "<name>测试</name>".encode())
        rule = model.extract_variables[0]
        extracted = Extractors.extract_from_source(
            source=rule.source, expr=rule.expr, range_type=rule.scope, index=rule.index,
            response_text="<code>001</code><code>002</code>",
        )
        self.assertEqual(extracted, "001")
        node = {**native, "step_id": 4}
        restored = copy_node(node, {"send": step}, [], {4: "send"})
        self.assertEqual(restored["env_ref"], step["env_ref"])
        self.assertEqual(restored["tcp"], tcp_step()["tcp"])
        self.assertNotIn("env_ref", copy_node({**node, "request_project_id": 2}, {"send": step}, [], {4: "send"}))
        with self.assertRaisesRegex(ToolError, "提取规则"):
            copy_node({**node, "extract_variables": [{"expr": ".*"}]}, {}, [], {})

    def test_request_and_capture_limits(self) -> None:
        """验证缺环境可保留草稿且不允许任意正则或混用HTTP字段。

        :return: 无
        """
        step = tcp_step()
        step.pop("env_ref")
        step["skipped"] = True
        self.assertEqual([i["code"] for i in check_step(dump(Step.model_validate(step)))], ["REQUEST_INCOMPLETE"])
        request = step["tcp"]
        rule = request["extract_variables"][0]
        for changes in (
            {"scope": "ALL"}, {"index": 0}, {"source": "request text"},
            {"expr": "<code>(.*)</code>"}, {"expr": "<x>(.*?)</y>"}, {"expr": "(nested(.*))"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                Step.model_validate({**step, "tcp": {**request, "extract_variables": [{**rule, **changes}]}})
        with self.assertRaises(ValidationError):
            Step.model_validate({**step, "asset_case_id": 1})
        with self.assertRaises(ValidationError):
            Step.model_validate({**step, "tcp": {**request, "tcp_radix_length": 11}})
        raw = {**tcp_step(), "tcp": {"request_args_type": "raw", "request_text": "plain"}}
        self.assertFalse(check_step(dump(Step.model_validate(raw))))

    async def test_recheck_environment_before_publication(self) -> None:
        """验证发布时校验TCP配置权限与所属应用并保存真实步骤。

        :return: 无
        """
        modules = ["case", "step", "project", "tag", "env", "env_config", "data_source"]
        await Tortoise.init(
            db_url="sqlite://:memory:",
            modules={"models": ["applications.autotest.models.autotest_" + m + "_model" for m in modules]},
        )
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        ctx = Context(directory.name)
        owner = "MCPTEST"
        self.addCleanup(CTX_USERNAME.reset, CTX_USERNAME.set(owner))
        restricted = DataScope(owner, frozenset(), frozenset(), frozenset(), _owner_depts={"OTHER": 2, owner: 1})
        services = await get_autotest_api_services()
        await services.project_curd.model.create(project_name="echo", created_user=owner)
        await services.tag_curd.model.create(tag_name="test", tag_project=1, created_user=owner)
        env = await AutoTestEnvModel.create(env_name="local")
        bind = await AutoTestEnvBindModel.create(env_enum=env, project_id=1, created_user=owner)
        cfg = await AutoTestEnvConfigModel.create(
            env_bind=bind, config_mode="echo", project_id=1, env_type="APP",
            config_name="echo", config_host="target.invalid", config_port="1234", created_user="OTHER",
        )
        draft = await handle("prepare_script", {
            "request_id": "new", "project_id": 1, "scripts": [script("sample", [tcp_step()])],
        }, ctx)
        self.assertEqual(draft["state"], "ready_for_review")
        command = Save(
            request_id="save", draft_id=draft["draft_id"], expected_revision=1,
            review_id=draft["review_id"], decision="confirm",
        )
        # 未提供响应样例时，必须先确认未验证的提取规则才能进入环境校验。
        with self.assertRaisesRegex(ToolError, "草稿尚有待解决的问题"):
            await publish(ctx, command, services, restricted)
        warnings = [item for item in draft["issues"] if item.get("requires_ack")]
        self.assertEqual([item["code"] for item in warnings], ["BASELINE_UNVERIFIED"])
        command.acknowledged_issue_ids = [item["issue_id"] for item in warnings]
        with self.assertRaisesRegex(ToolError, "TCP请求环境绑定"):
            await publish(ctx, command, services, restricted)
        await AutoTestEnvConfigModel.filter(id=cfg.id).update(created_user=owner, project_id=2)
        with self.assertRaisesRegex(ToolError, "TCP请求环境绑定"):
            await publish(ctx, command, services, restricted)
        await AutoTestEnvConfigModel.filter(id=cfg.id).update(project_id=1, config_port=None)
        with self.assertRaisesRegex(ToolError, "TCP请求环境绑定"):
            await publish(ctx, command, services, restricted)
        self.assertFalse(await services.case_curd.model.all().exists())
        await AutoTestEnvConfigModel.filter(id=cfg.id).update(config_port="1234")
        published = await publish(ctx, command, services, restricted)
        case = published["cases"][0]
        saved = await services.step_curd.model.get(case_id=case["case_id"])
        self.assertEqual(saved.step_type, "TCP请求")
        self.assertEqual(saved.request_config_mode, "echo")
        self.assertEqual(saved.tcp_response_timeout, 60)
        self.assertEqual(saved.extract_variables, tcp_step()["tcp"]["extract_variables"])
        self.assertIsNone(saved.request_url)
        self.assertIsNone(saved.request_port)
        self.assertEqual(await services.case_curd.model.all().count(), 1)
        index = await ctx.store.get("case_publication", str(case["case_id"]))
        self.assertEqual(index["cases"][0]["steps_execute_config"], {
            str(saved.id): {"env_id": bind.id, "config_type": "APP", "config_mode": "echo"},
        })
