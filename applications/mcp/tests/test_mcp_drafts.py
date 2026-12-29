"""验证草稿编排、保型传值、离线确认与事务发布。"""

from unittest import IsolatedAsyncioTestCase

from tortoise import Tortoise

from applications.mcp.tests.mysql_fixture import setup_mysql
from applications.autotest.dependencies import get_autotest_api_services
from applications.mcp.services.drafts.compiler import compile_draft
from applications.mcp.services.drafts.publisher import publish
from applications.mcp.schemas.step_schema import Http
from applications.mcp.schemas.draft_schema import Save
from applications.mcp.services.drafts.state import get_draft
from applications.mcp.services.drafts.handler import handle
from applications.mcp.errors import ToolError
from applications.mcp.storage.store import StateStore
from services import CTX_USERNAME
from services.data_scope import DataScope


class Context:
    user_id = 7

    def __init__(self) -> None:
        """使用临时状态库隔离本次测试。

        :return: 无
        """
        self.store = StateStore(self.user_id)

    async def check_project(self, project_id: int) -> None:
        """限定当前测试账号可访问的项目。

        :param project_id: 项目标识
        :return: 无
        """
        if project_id != 1:
            raise ToolError("FORBIDDEN", "应用不可读")

    async def require_route(self, method: str, path: str) -> None:
        """允许本地授权的原生服务。

        :param method: HTTP方法
        :param path: 原生路由
        :return: 无
        """
        assert path.startswith(("/yk/autotest/", "/zsj/autotest/mcp/"))

    async def api(self, method: str, path: str, **kwargs: dict) -> dict | list:
        """为离线测试提供已有环境并拒绝其他请求。

        :param method: HTTP方法
        :param path: 请求路径
        :param kwargs: 请求数据
        :return: 无
        """
        if method == "POST" and path.endswith("/env/list"):
            return {"1": {"APP": [{"env_id": n, "env_name": str(n)} for n in (1, 21)]}}
        if method == "POST" and path.endswith("/config/search"):
            return [
                {"project_id": 1, "env_id": n, "env_type": "APP", "config_mode": mode,
                 "config_name": mode, "config_host": "example.invalid", "config_port": "1234"}
                for n, mode in [(1, "orders"), (21, "orders"), (1, "echo")]
            ]
        raise AssertionError(path)


def script(name: str, steps: list[dict]) -> dict:
    """组装完整的业务脚本。

    :param name: 脚本键
    :param steps: 有序定义
    :return: 脚本输入
    """
    return {"script_key": name, "name": name, "case_attr": "正案例", "tag_ids": [1], "steps": steps}


def http(key: str, body: dict) -> dict:
    """组装引用同一注册接口的HTTP步骤。

    :param key: 步骤键
    :param body: 请求体
    :return: 步骤输入
    """
    return {
        "step_key": key,
        "name": key,
        "kind": "http",
        "asset_case_id": 31,
        "project_id": 1,
        "env_ref": {"env_id": 21, "config_mode": "orders"},
        "request": {"method": "POST", "url": "/orders", "body_kind": "json", "body": body},
    }


class DraftTests(IsolatedAsyncioTestCase):
    def test_http_body_inference(self) -> None:
        """验证手工草稿根据实际报文修正文本类型并保留表单。

        :return: 无
        """
        for given, body, expected, value in (
            ("raw", '{"id":"001"}', "json", {"id": "001"}),
            ("none", '{"n":2}', "json", {"n": 2}),
            ("text", "<order/>", "xml", "<order/>"),
            ("raw", "plain", "text", "plain"),
            ("form_urlencoded", {"id": "1"}, "form_urlencoded", {"id": "1"}),
        ):
            with self.subTest(given=given, body=body):
                request = Http(method="POST", url="/orders", body_kind=given, body=body)
                self.assertEqual((request.body_kind, request.body), (expected, value))

    async def asyncSetUp(self) -> None:
        """创建测试隔离的用户和项目。

        :return: 无
        """
        await setup_mysql(self)
        self.ctx = Context()

    def test_extract_scope_validation(self) -> None:
        """验证部分提取必须提供有效路径且不能将无效范围当成整段提取。

        :return: 无
        """
        from pydantic import ValidationError
        from applications.mcp.services.drafts.rules import check_rule
        from applications.mcp.schemas.step_schema import Extract
        from applications.mcp.schemas.draft_schema import dump

        for params in ({}, {"expr": " "}, {"scope": "invalid", "expr": "$"}):
            with self.subTest(params=params), self.assertRaises(ValidationError):
                Extract(name="value", source="response_json", **params)
        rule = Extract(name="value", source="response_xml", expr="/root/item/@id")
        self.assertEqual((rule.expr, rule.scope), ("./item/@id", "SOME"))
        self.assertFalse(check_rule(dump(rule), "read"))
        invalid = Extract(name="value", source="response_xml", expr=".//item[")
        self.assertEqual(check_rule(dump(invalid), "read")[0]["code"], "UNSUPPORTED_PATH")

    async def test_inference_verification_and_revision(self) -> None:
        """核验无证据、推荐、采纳、保型及基准失败的完整流程。

        :return: 无
        """
        consumer = http("lookup", {"order": {"id": ""}})
        producer = http("order", {"sku": "book"})
        producer["assertions"] = [
            {"assertion_key": "ok", "source": "response_status", "expr": "$", "op": "小于", "expected": 400}
        ]
        new = {
            "project_id": 1,
            "request_id": "create",
            "mode": "chain",
            "scripts": [script("producer", [producer]), script("consumer", [consumer])],
        }
        original = await handle("prepare_script", new, self.ctx)
        self.assertEqual(original["proposals"][0]["state"], "needs_evidence")
        revision = {
            "action": "revise",
            "request_id": "observe",
            "draft_id": original["draft_id"],
            "expected_revision": 1,
            "observations": [
                {
                    "step_key": "order",
                    "source": {"kind": "inline", "response": {"status": 201, "body": {"data": {"id": 42}}}},
                }
            ],
        }
        observed = await handle("prepare_script", revision, self.ctx)
        proposal = observed["proposals"][0]
        self.assertEqual(proposal["value_type"], "integer")
        draft = await handle(
            "prepare_script",
            {
                "action": "revise",
                "request_id": "accept",
                "draft_id": original["draft_id"],
                "expected_revision": 2,
                "decisions": [{"proposal_id": proposal["proposal_id"], "decision": "accept"}],
            },
            self.ctx,
        )
        self.assertEqual(draft["state"], "ready_for_review")
        verified = await handle(
            "verify_script_samples",
            {"draft_id": draft["draft_id"], "revision": 3, "observation_ids": proposal["evidence_refs"]},
            self.ctx,
        )
        self.assertEqual(verified["status"], "passed")
        self.assertEqual(verified["rendered_requests"][1]["request"]["body"]["order"]["id"], 42)
        raw = await get_draft(self.ctx, draft["draft_id"])
        native = compile_draft(
            raw,
            {
                31: {
                    "case": {"case_type": "公共接口"},
                    "step_type": "HTTP请求",
                    "request_url": "/orders",
                    "request_method": "POST",
                    "request_config_mode": "orders",
                    "request_project_id": 1,
                }
            },
        )
        target = native[1]["steps"][0]["request_body"]["order"]["id"]
        self.assertIn("mcp_json_integer", target)
        self.assertIn(native[0]["steps"][0]["extract_variables"][0]["name"], target)
        self.assertEqual(native[0]["steps"][0]["extract_variables"][0]["scope"], "SOME")
        bad = {
            "draft_id": draft["draft_id"],
            "revision": 3,
            "samples": [{"step_key": "order", "response": {"body": {"data": {"id": True}}, "status": 500}}],
        }
        diagnostic = await handle("verify_script_samples", {**bad, "purpose": "diagnostic"}, self.ctx)
        self.assertEqual(diagnostic["counts"]["failed"], 2)
        self.assertEqual((await get_draft(self.ctx, draft["draft_id"]))["review_id"], raw["review_id"])
        baseline = await handle("verify_script_samples", bad, self.ctx)
        self.assertEqual(baseline["preview"]["state"], "needs_input")
        with self.assertRaises(ToolError):
            await handle("prepare_script", revision, self.ctx)

    async def test_generated_reused_once(self) -> None:
        """验证前导零及步骤生成变量跨请求和断言复用。

        :return: 无
        """
        one = http("create", {"orderCode": ""})
        two = http("fetch", {})
        two["request"]["query"] = {"code": ""}
        two["assertions"] = [
            {
                "assertion_key": "same",
                "source": "response_json",
                "expr": "$.code",
                "op": "等于",
                "expected_from": {"value_key": "code"},
            }
        ]
        item = script("orders", [one, two])
        item["generated_values"] = [
            {
                "value_key": "code",
                "function": "generate_random_string",
                "kwargs": {"length": 6},
                "result_type": "string",
                "evaluation": {"when": "step_enter", "step_key": "create"},
                "targets": [
                    {"step_key": "create", "part": "body", "path": "/orderCode"},
                    {"step_key": "fetch", "part": "query", "path": "code"},
                ],
            }
        ]
        result = await handle(
            "prepare_script", {"project_id": 1, "request_id": "new", "scripts": [item]}, self.ctx
        )
        self.assertEqual(result["state"], "ready_for_review")
        verific = {
            "draft_id": result["draft_id"],
            "revision": 1,
            "generator_fixtures": {
                "values": [{"script_key": "orders", "value_key": "code", "value": "000042"}]
            },
            "samples": [{"step_key": "fetch", "response": {"body": {"code": "000042"}}}],
        }
        checked = await handle("verify_script_samples", verific, self.ctx)
        self.assertEqual(checked["counts"], {"passed": 3, "unverified": 0, "failed": 0})
        self.assertEqual(checked["rendered_requests"][0]["request"]["body"]["orderCode"], "000042")
        self.assertEqual(checked["rendered_requests"][1]["request"]["query"]["code"], "000042")
        raw = await get_draft(self.ctx, result["draft_id"])
        defs = compile_draft(
            raw,
            {
                31: {
                    "case": {"case_type": "公共接口"},
                    "step_type": "HTTP请求",
                    "request_url": "/orders",
                    "request_method": "POST",
                    "request_config_mode": "orders",
                    "request_project_id": 1,
                }
            },
        )[0]
        self.assertEqual(len(defs["steps"][0]["defined_variables"]), 1)
        self.assertEqual(defs["steps"][0]["extract_variables"][0]["name"], "code")
        self.assertEqual(defs["steps"][0]["extract_variables"][0]["scope"], "SOME")
        self.assertEqual(defs["steps"][1]["assert_validators"][0]["except_value"], "$" + "{code}")

    async def test_atomic_native_publish_and_replay(self) -> None:
        """在真实隔离数据库验证两份脚本写入、重放和同名事务回滚。

        :return: 无
        """
        await Tortoise.generate_schemas()
        services = await get_autotest_api_services()
        await services.tag_curd.model.create(tag_name="test", tag_project=1)
        owner = CTX_USERNAME.set("MCPTEST")
        self.addCleanup(CTX_USERNAME.reset, owner)
        scope = DataScope("MCPTEST", None, None, None, is_system=True)

        def waiting(name: str) -> dict:
            """生成单步原生用例。

            :param name: 用例名称
            :return: 草稿用例
            """
            return script(name, [{"step_key": name + "_wait", "kind": "wait", "name": "wait", "seconds": 1}])

        async def review(names: list[str]) -> Save:
            """获得可正式提交的确认票据。

            :param names: 链中脚本名称
            :return: 确认请求
            """
            new = await handle(
                "prepare_script",
                {
                    "project_id": 1,
                    "request_id": "new",
                    "mode": "chain",
                    "scripts": [waiting(n) for n in names],
                },
                self.ctx,
            )
            return Save(
                request_id="commit",
                draft_id=new["draft_id"],
                expected_revision=1,
                review_id=new["review_id"],
                decision="confirm",
            )

        command = await review(["one", "two"])
        before = await get_draft(self.ctx, command.draft_id)
        result = await publish(self.ctx, command, services, scope)
        self.assertEqual(len(result["cases"]), 2)
        self.assertEqual(await services.case_curd.model.all().count(), 2)
        self.assertEqual(await services.step_curd.model.all().count(), 2)
        self.assertEqual(await publish(self.ctx, command, services, scope), result)
        chain = await self.ctx.store.get("chain", result["chain_id"])
        self.assertEqual(chain["cases"][0]["step_map"][0]["step_key"], "one_wait")
        # 模拟早期发布已写入步骤但没有本地索引和主脚本回执的情况。
        await self.ctx.store.put("draft", command.draft_id, before)
        await services.case_curd.model.filter(case_name="one").update(reserve_2=None)
        restored = await publish(self.ctx, command, services, scope)
        self.assertEqual(restored, result)
        await services.case_curd.model.filter(case_name="two").update(state=1)
        with self.assertRaises(ToolError) as error:
            await publish(self.ctx, await review(["three", "two"]), services, scope)
        self.assertEqual(error.exception.code, "NAME_CONFLICT")
        self.assertEqual(await services.case_curd.model.all().count(), 2)
        self.assertEqual(await services.step_curd.model.all().count(), 2)

    async def test_publication_checks_asset_project_and_environment(self) -> None:
        """核验公共接口归属应用与环境范围及原生请求保存结果。

        :return: 无
        """
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from applications.autotest.models.autotest_env_config_model import (
            AutoTestEnvBindModel,
            AutoTestEnvConfigModel,
        )

        await Tortoise.generate_schemas()
        services = await get_autotest_api_services()
        owner = CTX_USERNAME.set("MCPTEST")
        self.addCleanup(CTX_USERNAME.reset, owner)
        restricted = DataScope(
            "MCPTEST", frozenset(), frozenset(), frozenset(), _owner_depts={"OTHER": 2, "MCPTEST": 1}
        )
        project = await services.project_curd.model.create(project_name="orders", created_user="OTHER")
        await services.tag_curd.model.create(tag_name="orders", tag_project=project.id, created_user="MCPTEST")
        case = await services.case_curd.model.create(
            case_name="orders", case_type="公共接口", case_project=project.id, owner_user="OTHER"
        )
        await services.step_curd.model.create(
            step_name="orders",
            case_id=case.id,
            step_type="HTTP请求",
            request_url="/orders",
            request_method="POST",
            request_project_id=project.id,
            request_config_mode="orders",
        )
        enum = await AutoTestEnvModel.create(env_name="local")
        bind = await AutoTestEnvBindModel.create(env_enum=enum, project_id=project.id, created_user="MCPTEST")
        cfg = await AutoTestEnvConfigModel.create(
            env_bind=bind,
            config_mode="orders",
            project_id=project.id,
            env_type="APP",
            config_name="orders",
            config_host="example.invalid",
            created_user="OTHER",
        )
        step = http("order", {"id": 42})
        step.update(asset_case_id=case.id, env_ref={"env_id": bind.id, "config_mode": "orders"})
        new = await handle(
            "prepare_script",
            {"project_id": 1, "request_id": "new", "scripts": [script("book", [step])]},
            self.ctx,
        )
        data = Save(
            request_id="save",
            draft_id=new["draft_id"],
            expected_revision=1,
            review_id=new["review_id"],
            decision="confirm",
        )
        with self.assertRaisesRegex(ToolError, "所属应用"):
            await publish(self.ctx, data, services, restricted)
        await services.project_curd.model.filter(id=project.id).update(created_user="MCPTEST")
        with self.assertRaisesRegex(ToolError, "环境绑定"):
            await publish(self.ctx, data, services, restricted)
        await AutoTestEnvConfigModel.filter(id=cfg.id).update(created_user="MCPTEST")
        receipt = await publish(self.ctx, data, services, restricted)
        saved = await services.step_curd.model.filter(case_id=receipt["cases"][0]["case_id"]).first()
        self.assertEqual(saved.request_url, "/orders")
        self.assertEqual(saved.request_body, {"id": 42})
        from applications.autotest.views.autotest_case_view import get_case
        from applications.autotest.views.autotest_step_view import get_step_tree
        import json

        async def native_read(method: str, path: str, **kwargs: dict) -> dict | list:
            """通过实际路由处理器回读隔离数据库。

            :param method: 读取方法
            :param path: 原生资源路径
            :param kwargs: 用例及环境查询参数
            :return: 原生路由数据
            """
            if method == "POST":
                return await Context.api(self.ctx, method, path, **kwargs)
            params = kwargs["params"]
            view = get_case if path.endswith("/case/get") else get_step_tree
            response = await view(
                case_id=params["case_id"], case_code=None, services=services, scope=restricted
            )
            return json.loads(response.body)["data"]

        self.ctx.api = native_read
        args = {
            "action": "copy_case",
            "request_id": "copy",
            "case_id": receipt["cases"][0]["case_id"],
            "expected_case_version": 1,
            "project_id": 1,
            "name": "copied",
        }
        copied = await handle("prepare_script", args, self.ctx)
        self.assertEqual(copied["state"], "ready_for_review")
        cloned = await get_draft(self.ctx, copied["draft_id"])
        self.assertEqual(cloned["scripts"][0]["steps"][0]["request"]["body"], {"id": 42})
        self.assertEqual(cloned["scripts"][0]["steps"][0]["env_ref"]["env_id"], bind.id)
        with self.assertRaisesRegex(ToolError, "版本"):
            await handle("prepare_script", {**args, "expected_case_version": 2}, self.ctx)

    async def test_typed_generators_and_native_resolver(self) -> None:
        """验证数值生成、固定时钟及字符串与整数的独立类型。

        :return: 无
        """
        from applications.mcp.runtime.json_body import render_json
        from applications.autotest.schemas.autotest_step_schema import StepVariablesBase
        from applications.autotest.services.autotest_runtime.placeholders.resolver import PlaceholderResolver
        from applications.mcp.services.drafts.generated import fixture_value
        from applications.mcp.schemas.draft_schema import GeneratorFixtures
        from applications.mcp.services.drafts.rules import safe_template

        entry = http("item", {"asNumber": 0, "asText": "42", "price": 0})
        item = script("order", [entry])
        item["generated_values"] = [
            {
                "value_key": "number",
                "function": "generate_random_int",
                "kwargs": {"min_": 42, "max_": 42},
                "result_type": "integer",
                "evaluation": {"when": "case_start"},
                "targets": [{"step_key": "item", "part": "body", "path": "/asNumber"}],
            },
            {
                "value_key": "fee",
                "function": "generate_random_float",
                "kwargs": {"min_": -1.25, "max_": -1.25, "num_": 2},
                "result_type": "number",
                "evaluation": {"when": "field_read", "step_key": "item"},
                "targets": [{"step_key": "item", "part": "body", "path": "/price"}],
            },
        ]
        draft = await handle(
            "prepare_script", {"project_id": 1, "request_id": "typed", "scripts": [item]}, self.ctx
        )
        self.assertEqual(draft["state"], "ready_for_review")
        raw = await get_draft(self.ctx, draft["draft_id"])
        tree = compile_draft(
            raw,
            {
                31: {
                    "case": {"case_type": "公共接口"},
                    "step_type": "HTTP请求",
                    "request_url": "/orders",
                    "request_method": "POST",
                    "request_config_mode": "orders",
                    "request_project_id": 1,
                }
            },
        )[0]

        def plain(value: object) -> object:
            """调用原生占位符解析器。

            :param value: 待求值模板
            :return: 已解析的值
            """
            return PlaceholderResolver.resolve_placeholders(value, lambda _: None)

        variables = [StepVariablesBase(**v) for v in tree["case"]["session_variables"]]
        self.assertTrue(safe_template(variables[0].value))
        resolved = plain(variables)
        self.assertIs(type(resolved[0].value), int)
        actual = render_json(tree["steps"][0]["request_body"], resolved, plain)
        self.assertEqual(actual, {"asNumber": 42, "asText": "42", "price": -1.25})
        self.assertIs(type(actual["asNumber"]), int)
        self.assertIs(type(actual["asText"]), str)
        fixtures = GeneratorFixtures(clock_at="2024-02-28T23:59:59.987654+08:00", timezone="Asia/Shanghai")
        weekday = {
            "value_key": "next",
            "function": "generate_datetime",
            "kwargs": {"fmt": "%Y-%m-%d %f", "day": 1, "is_microsecond": True},
            "result_type": "string",
        }
        self.assertEqual(fixture_value(weekday, fixtures, "order", "default"), "2024-02-29 987654")
        self.assertFalse(safe_template("$" + "{mcp_generate_number:unregistered()}"))

    async def test_known_branch_and_loop_sample_paths(self) -> None:
        """验证确定分支仅使用选中路径并隔离循环轮次。

        :return: 无
        """
        good = http("one", {})
        good["assertions"] = [
            {"assertion_key": "ok", "source": "response_status", "expr": "$", "op": "等于", "expected": 200}
        ]
        alternate = http("two", {})
        alternate["assertions"] = [
            {
                "assertion_key": "unused",
                "source": "response_status",
                "expr": "$",
                "op": "等于",
                "expected": 500,
            }
        ]
        fork = {
            "kind": "if",
            "step_key": "choose",
            "name": "choose",
            "branches": [
                {
                    "branch_key": "primary",
                    "type": "if",
                    "condition": {
                        "condition_expr": "yes",
                        "condition_compare": "等于",
                        "condition_value": "yes",
                    },
                    "steps": [good],
                },
                {"branch_key": "fallback", "type": "else", "steps": [alternate]},
            ],
        }
        loop = {
            "kind": "loop",
            "step_key": "repeat",
            "name": "repeat",
            "loop": {"mode": "count", "count": 2},
            "children": [fork],
        }
        data = await handle(
            "prepare_script",
            {"request_id": "create", "project_id": 1, "scripts": [script("branching", [loop])]},
            self.ctx,
        )
        verified = await handle(
            "verify_script_samples",
            {
                "draft_id": data["draft_id"],
                "revision": 1,
                "samples": [
                    {"step_key": "one", "iteration_path": [1], "response": {"status": 200}},
                    {"step_key": "one", "iteration_path": [2], "response": {"status": 400}},
                ],
            },
            self.ctx,
        )
        self.assertEqual(verified["counts"], {"passed": 1, "failed": 1, "unverified": 0})
        self.assertEqual(
            [(c["step_key"], c["iteration_path"]) for c in verified["checks"]], [("one", [1]), ("one", [2])]
        )

    def test_extraction_state_per_iteration_and_scene(self) -> None:
        """验证缺少样例时不沿用上一轮或另一场景的提取值。

        :return: 无
        """
        from applications.mcp.schemas.draft_schema import Verify
        from applications.mcp.services.drafts.state import baseline_results
        from applications.mcp.services.drafts.verification import verify_samples

        extract = {**http("first", {}), "extracts": [{"name": "status", "source": "response_json", "expr": "$.status"}]}
        check = {**http("second", {}), "assertions": [
            {"assertion_key": "ok", "source": "response_status", "expr": "$", "op": "等于", "expected": 200},
        ]}
        branch = {"kind": "if", "name": "choose", "step_key": "choose", "branches": [{
            "branch_key": "primary", "type": "if", "steps": [check], "condition": {
                "condition_expr": "${status}", "condition_compare": "等于", "condition_value": "yes",
            },
        }]}
        loop = {"kind": "loop", "name": "repeat", "step_key": "repeat", "loop": {"mode": "count", "count": 2},
                "children": [extract, branch]}
        draft = {"scripts": [script("loop", [loop])], "observations": [], "inputs": [], "bindings": []}
        result = verify_samples(draft, Verify(draft_id="check", revision=1, samples=[
            {"scene_key": "a", "step_key": "first", "iteration_path": [1], "response": {"body": {"status": "yes"}}},
            {"scene_key": "a", "step_key": "second", "iteration_path": [1], "response": {"status": 200}},
            {"scene_key": "a", "step_key": "second", "iteration_path": [2], "response": {"status": 500}},
            {"scene_key": "b", "step_key": "first", "iteration_path": [1], "response": {"body": {"status": "no"}}},
            {"scene_key": "b", "step_key": "second", "iteration_path": [1], "response": {"status": 500}},
            {"scene_key": "b", "step_key": "first", "iteration_path": [2], "response": {"body": {"status": "yes"}}},
            {"scene_key": "b", "step_key": "second", "iteration_path": [2], "response": {"status": 500}},
        ]))
        self.assertEqual([(c["scene_key"], c["iteration_path"], c["status"]) for c in result["checks"]
                          if c["kind"] == "assertion"], [
            ("a", [1], "passed"), ("a", [2], "unverified"), ("b", [2], "failed"),
        ])
        self.assertEqual(baseline_results(result)["a"]["unresolved_steps"], ["second"])

    async def test_scenario_override_validation(self) -> None:
        """验证可实现的链场景与不兼容字段的发布门槛。

        :return: 无
        """
        request = http("send", {"sku": "default"})
        request["assertions"] = [
            {"assertion_key": "status", "source": "response_status", "expr": "$", "op": "等于", "expected": 200}
        ]
        second = {"kind": "wait", "name": "wait", "step_key": "wait", "seconds": 0}
        data = await handle(
            "prepare_script",
            {
                "request_id": "create",
                "project_id": 1,
                "mode": "chain",
                "scripts": [script("first", [request]), script("second", [second])],
                "scenarios": [
                    {
                        "scene_key": "denied",
                        "name": "拒单",
                        "overrides": [
                            {
                                "to": {
                                    "script_key": "first",
                                    "step_key": "send",
                                    "part": "body",
                                    "path": "/sku",
                                },
                                "value": "denied",
                            }
                        ],
                        "expectations": [
                            {
                                "script_key": "first",
                                "step_key": "send",
                                "assertion_key": "status",
                                "expected": 403,
                            }
                        ],
                    }
                ],
            },
            self.ctx,
        )
        self.assertEqual(data["state"], "ready_for_review")
        sampled = await handle(
            "verify_script_samples",
            {
                "draft_id": data["draft_id"],
                "revision": 1,
                "samples": [{"scene_key": "denied", "step_key": "send", "response": {"status": 403}}],
            },
            self.ctx,
        )
        self.assertEqual(sampled["status"], "passed")
        self.assertEqual(sampled["rendered_requests"][0]["request"]["body"]["sku"], "denied")
        self.assertEqual(sampled["preview"]["state"], "ready_for_review")
        scene = data["scenarios"][0]
        scene["overrides"].append(scene["overrides"][0].copy())
        updated = await handle(
            "prepare_script",
            {
                "action": "revise",
                "draft_id": data["draft_id"],
                "expected_revision": 1,
                "request_id": "edit",
                "edits": [{"op": "put_scenario", "key": "scenario/denied", "value": scene}],
            },
            self.ctx,
        )
        self.assertEqual(updated["state"], "needs_input")
        self.assertIn("SCENARIO_OVERRIDE_CONFLICT", [i["code"] for i in updated["issues"]])

    async def test_special_values_preview_and_matrix(self) -> None:
        """验证离线场景和原生矩阵对特殊值及数组删除的处理一致。

        :return: 无
        """
        from applications.autotest.services.autotest_runtime.datagram.json_replace import JsonDatagram
        from applications.mcp.services.drafts.matrix import compile_matrices

        step = http("send", {"items": [0, 1, 2, 3], "empty": "x", "value": 1, "space": "x", "literal": "#不发送"})
        step["assertions"] = [
            {"assertion_key": "note", "source": "response_json", "expr": "$.note", "op": "等于", "expected": "ok"}
        ]
        values = [("/items/0", "#不发送"), ("/items/2", "#不发送"), ("/items/3", "#NULL"),
                  ("/empty", ""), ("/value", None), ("/space", " ")]
        target = {"script_key": "a", "step_key": "send"}
        scenes = [
            {"scene_key": key, "name": key,
             "overrides": [{"to": {**target, "part": "body", "path": path}, "value": value} for path, value in values],
             "expectations": [{**target, "assertion_key": "note", "expected": marker}]}
            for key, marker in (("empty", "#空字符串"), ("null", "#null"), ("blank", "#单个空格"))
        ]
        created = await handle("prepare_script", {
            "request_id": "special", "project_id": 1, "scripts": [script("a", [step])], "scenarios": scenes,
        }, self.ctx)
        self.assertEqual(created["state"], "ready_for_review", created["issues"])
        verified = await handle("verify_script_samples", {
            "draft_id": created["draft_id"], "revision": 1,
            "samples": [{"step_key": "send", "scene_key": key, "response": {"body": {"note": value}}}
                        for key, value in (("empty", ""), ("null", None), ("blank", " "))],
        }, self.ctx)
        self.assertEqual(verified["counts"], {"passed": 3, "failed": 0, "unverified": 0})
        expected = {"items": [1, None], "empty": "", "value": None, "space": " ", "literal": "#不发送"}
        for row in verified["rendered_requests"]:
            self.assertEqual(row["request"]["body"], expected)
        matrices, problems = compile_matrices(await get_draft(self.ctx, created["draft_id"]))
        self.assertFalse(problems)
        cells = matrices["send"]["dataset"]["empty"]["body"]
        self.assertEqual([cells["$.empty"], cells["$.value"], cells["$.space"]], ["#空字符串", "#NULL", "#单个空格"])
        actual = JsonDatagram.replace_json_datagram(head_map={}, body_map=cells, request_body=step["request"]["body"])
        self.assertEqual(actual["request_body"], expected)

    async def test_shared_array_columns_after_editor_save(self) -> None:
        """验证编辑器重读不同场景共享的数组下标时先改值再按原下标删除。

        :return: 无
        """
        from applications.autotest.services.autotest_data_source_parser import DataSourceMatrixParser
        from applications.autotest.services.autotest_runtime.datagram.json_replace import JsonDatagram
        from applications.mcp.services.drafts.matrix import compile_matrices

        step = http("send", {"items": [0, 1, 2, 3]})
        target = {"script_key": "a", "step_key": "send", "part": "body"}
        scenes = [
            {"scene_key": name, "overrides": [
                {"to": {**target, "path": f"/items/{index}"}, "value": value} for index, value in values
            ]}
            for name, values in (("first", [(0, 7)]), ("second", [(0, "#不发送"), (2, "#不发送"), (3, "#NULL")]))
        ]
        matrices, problems = compile_matrices({"mode": "single", "scripts": [script("a", [step])], "scenarios": scenes})
        self.assertFalse(problems)
        data, _, _, _ = await DataSourceMatrixParser.parse_dataframe_matrix_async(matrices["send"]["dataframe"], axis=0)
        for name, expected in (("first", [7, 1, 2, 3]), ("second", [1, None])):
            result = JsonDatagram.replace_json_datagram(
                head_map={}, body_map=data[name]["body"], request_body={"items": [0, 1, 2, 3]},
            )
            self.assertEqual(result["request_body"]["items"], expected)

    def test_special_header_safety_and_query_collision(self) -> None:
        """验证特殊值仍受目标请求头和同名字段限制。

        :return: 无
        """
        from applications.mcp.services.drafts.matrix import prepare_cell
        from applications.mcp.services.drafts.scenarios import safe_override

        for marker in ("#单个空格", "#NULL", "#不发送", "#空字符串"):
            self.assertTrue(safe_override({"part": "header", "path": "X-Note"}, marker))
            for name in ("Host", "Forwarded", "X-Forwarded-For", "Content-Length", "Transfer-Encoding"):
                self.assertFalse(safe_override({"part": "header", "path": name}, marker))
        for value in ("#不发送\r\n", "中文", "abc\x7f", "${v}"):
            self.assertFalse(safe_override({"part": "header", "path": "X-Note"}, value))
        step = http("send", {"code": "keep"})
        step["request"]["query"] = {"code": "keep"}
        with self.assertRaises(ValueError):
            prepare_cell(step, {"to": {"part": "body", "path": "/code"}, "value": "#不发送"})

    async def test_frozen_scenarios_emit_different_messages_and_assertions(self) -> None:
        """执行两组场景并核对最终请求、原生响应断言及冻结树隔离。

        :return: 无
        """
        import httpx
        from datetime import timedelta
        from unittest.mock import patch
        from types import SimpleNamespace
        from applications.mcp.schemas.execution_schema import ChainOptions
        from applications.mcp.services.operations.chain import prepare_chain, execute_chain
        from applications.autotest.models.autotest_env_config_model import (
            AutoTestEnvBindModel,
            AutoTestEnvConfigModel,
        )
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from enums import AutoTestReportType

        await Tortoise.generate_schemas()
        services = await get_autotest_api_services()
        seed = await services.project_curd.model.create(project_name="test")
        asset = await services.case_curd.model.create(
            case_type="公共接口", case_name="source", case_project=seed.id
        )
        await services.step_curd.model.create(
            case_id=asset.id,
            step_name="asset",
            step_type="HTTP请求",
            request_project_id=seed.id,
            request_config_mode="orders",
            request_url="/orders",
            request_method="POST",
        )
        await services.tag_curd.model.create(tag_name="functional", tag_project=seed.id)
        env = await AutoTestEnvModel.create(env_name="fixture")
        bind = await AutoTestEnvBindModel.create(env_enum=env, project_id=seed.id)
        await AutoTestEnvConfigModel.create(
            env_bind=bind,
            config_name="orders",
            config_mode="orders",
            config_host="https://orders.example.test",
            project_id=seed.id,
            env_type="APP",
        )
        original_body = {"sku": "default", "count": 1, "note": "default", "space": "a", "optional": True}
        one = http("send", original_body.copy())
        one["request"].update(headers={"X-Channel": "default", "X-Optional": "keep", "X-Empty": "v"},
                              query={"channel": "default", "omit": "keep", "empty": "v", "blank": "v"})
        one["assertions"] = [
            {"assertion_key": "ok", "source": "response_status", "expr": "$", "op": "等于", "expected": 200},
            {"assertion_key": "note", "source": "response_json", "expr": "$.note", "op": "等于", "expected": "default"},
        ]
        two = http("second", {"verify": True})
        for step in (one, two):
            step.update(asset_case_id=asset.id, env_ref={"env_id": bind.id, "config_mode": "orders"})
        scenes = []
        for label, status in (("ok", 201), ("invalid", 409)):
            targets = [
                {"to": {"script_key": "a", "step_key": "send", "part": part, "path": path}, "value": label}
                for part, path in (("body", "/sku"), ("header", "x-channel"), ("query", "channel"))
            ]
            targets.extend(
                {"to": {"script_key": "a", "step_key": "send", "part": part, "path": path}, "value": value}
                for part, path, value in (
                    ("body", "/count", "#null"), ("body", "/note", "#空字符串"),
                    ("body", "/space", "#单个空格"), ("body", "/optional", "#不发送"),
                    ("header", "x-optional", "#不发送"), ("header", "X-Empty", "#空字符串"),
                    ("query", "omit", "#不发送"), ("query", "blank", "#单个空格"), ("query", "empty", "#NULL"),
                )
                if label == "ok" or value != "#不发送"
            )
            scenes.append(
                {
                    "scene_key": label,
                    "name": label,
                    "overrides": targets,
                    "expectations": [
                        {"script_key": "a", "step_key": "send", "assertion_key": "ok", "expected": status},
                        {"script_key": "a", "step_key": "send", "assertion_key": "note",
                         "expected": "#NULL" if label == "ok" else "#单个空格"},
                    ],
                }
            )
        draft = await handle(
            "prepare_script",
            {
                "request_id": "prepare",
                "project_id": seed.id,
                "mode": "chain",
                "scripts": [script("a", [one]), script("b", [two])],
                "scenarios": scenes,
            },
            self.ctx,
        )
        owner = CTX_USERNAME.set("MCPTEST")
        self.addCleanup(CTX_USERNAME.reset, owner)
        confirm = Save(
            request_id="confirm",
            draft_id=draft["draft_id"],
            expected_revision=1,
            review_id=draft["review_id"],
            decision="confirm",
            acknowledged_issue_ids=[i["issue_id"] for i in draft["issues"] if i.get("requires_ack")],
        )
        receipt = await publish(
            self.ctx, confirm, services, DataScope("MCPTEST", None, None, None, is_system=True)
        )
        user = SimpleNamespace(id=self.ctx.user_id, username="MCPTEST", is_superuser=True, token_version=1)
        with patch("applications.mcp.services.operations.chain.user_store", return_value=self.ctx.store):
            definition = await prepare_chain(user, receipt["chain_id"], ChainOptions())
        requests = []

        async def send(client: object, method: str, url: str, **kwargs: object) -> httpx.Response:
            """模拟受控下单业务接口。

            :param client: 原生HTTP客户端
            :param method: 实际方法
            :param url: 冻结的目标地址
            :param kwargs: 实际发送字段
            :return: 符合业务场景的响应
            """
            requests.append(kwargs)
            status = {"ok": 201, "invalid": 409}.get(kwargs["json"].get("sku"), 200)
            note = {201: None, 409: " "}.get(status, "default")
            response = httpx.Response(status, json={"status": status, "note": note}, request=httpx.Request(method, url))
            response.elapsed = timedelta(milliseconds=1)
            return response

        with patch("httpx.AsyncClient.request", send):
            result = await execute_chain(definition, AutoTestReportType.ASYNC_EXEC, "scenario_test")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(len(result["reports"]), 4)
        chain_requests = requests[::2]
        first, second = chain_requests
        for row, label in ((first, "ok"), (second, "invalid")):
            keep = label == "invalid"
            self.assertEqual(row["json"], {"sku": label, "count": None, "note": "", "space": " ",
                                           **({"optional": True} if keep else {})})
            self.assertEqual(row["params"], {"channel": label, "empty": "", "blank": " ",
                                             **({"omit": "keep"} if keep else {})})
            self.assertEqual(row["headers"]["X-Channel"], label)
            self.assertEqual(row["headers"]["X-Empty"], "")
            self.assertEqual(row["headers"].get("X-Optional"), "keep" if keep else None)
        saved = await services.step_curd.model.filter(id=receipt["cases"][0]["step_map"][0]["step_id"]).first()
        self.assertEqual(saved.request_body, original_body)
        self.assertEqual(saved.assert_validators[0]["except_value"], 200)

        # 相同场景编为单脚本原生数据源，验证原生页面/任务所消费的数据形态。
        from applications.mcp.schemas.execution_schema import CaseOptions
        from applications.mcp.services.operations.execution import execute_case, snapshot
        from applications.autotest.services.autotest_data_source_parser import DataSourceMatrixParser

        native_spec = script("a", [one])
        native_spec["name"] = "native_matrix"
        private = await handle(
            "prepare_script",
            {"project_id": seed.id, "request_id": "matrix", "scripts": [native_spec], "scenarios": scenes},
            self.ctx,
        )
        self.assertEqual(private["state"], "ready_for_review", private["issues"])
        save = Save(
            request_id="matrix_save",
            draft_id=private["draft_id"],
            expected_revision=1,
            review_id=private["review_id"],
            decision="confirm",
            acknowledged_issue_ids=[i["issue_id"] for i in private["issues"] if i.get("requires_ack")],
        )
        prior_count = await services.case_curd.model.all().count()
        with patch.object(
            services.data_source_curd,
            "create_data_sources_from_parsed",
            side_effect=ToolError("TEST", "中途终止"),
        ):
            with self.assertRaises(ToolError):
                await publish(self.ctx, save, services, DataScope("MCPTEST", None, None, None, is_system=True))
        self.assertEqual(await services.case_curd.model.all().count(), prior_count)
        with patch.object(self.ctx.store, "commit_publication", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                await publish(self.ctx, save, services, DataScope("MCPTEST", None, None, None, is_system=True))
        # 回执和原生用例共用项目事务，索引失败时不得留下脚本或已发布标记。
        self.assertEqual(await services.case_curd.model.all().count(), prior_count)
        unchanged = await get_draft(self.ctx, private["draft_id"])
        self.assertEqual(unchanged["state"], "ready_for_review")
        self.assertFalse(unchanged.get("publication"))
        resumed = await publish(
            self.ctx, save, services, DataScope("MCPTEST", None, None, None, is_system=True)
        )
        self.assertEqual(await services.case_curd.model.all().count(), prior_count + 1)
        case_id = resumed["cases"][0]["case_id"]
        matrix = await services.data_source_curd.model.get(case_id=case_id)
        reparsed, names, _, _ = await DataSourceMatrixParser.parse_dataframe_matrix_async(
            matrix.dataframe, matrix.axis
        )
        self.assertEqual(names, ["ok", "invalid"])
        self.assertEqual(reparsed, matrix.dataset)
        node = await services.step_curd.model.get(id=matrix.step_id)
        self.assertEqual(node.data_source_id, matrix.id)
        self.assertEqual(matrix.dataset["ok"]["assert_body"]["@mcp.expected.ok"], "201")
        self.assertEqual(matrix.dataset["ok"]["body"]["$.count"], "#NULL")
        self.assertEqual(matrix.dataset["ok"]["head"]["$.x-optional"], "#不发送")
        options = CaseOptions(
            steps_execute_config={
                str(node.id): {"env_id": bind.id, "config_mode": "orders", "config_type": "APP"}
            },
            selected_dataset_names=["ok", "invalid"],
        )
        with patch("applications.mcp.services.operations.execution.user_store", return_value=self.ctx.store):
            with_data = await snapshot(user, case_id, options)
            no_data = await snapshot(user, case_id, options.model_copy(update={"selected_dataset_names": []}))
        requests.clear()
        with patch("httpx.AsyncClient.request", send):
            reports = await execute_case(with_data, AutoTestReportType.ASYNC_EXEC, "single_data")
            default = await execute_case(no_data, AutoTestReportType.ASYNC_EXEC, "single_default")
        self.assertEqual([m["json"]["sku"] for m in requests], ["ok", "invalid", "default"])
        self.assertEqual(with_data.tree.root_steps[0].request_body, original_body)
        for single, chained in zip(requests[:2], chain_requests):
            for field in ("json", "params", "headers"):
                self.assertEqual(single[field], chained[field])
        self.assertEqual(requests[2]["json"], original_body)
        self.assertEqual([r["success"] for r in [*reports, *default]], [True, True, True])
