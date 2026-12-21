"""覆盖JMX脚本的预览、MCP草稿编译及实际Python执行。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from applications.mcp.draft_compile import compile_step
from applications.mcp.draft_schema import Step
from applications.mcp.errors import ToolError
from applications.mcp.imports import handle, receive_upload
from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem, StepExtractVariableItem
from applications.mcp.services.autotest_jmeter_assist import candidate
from applications.mcp.services.autotest_jmeter_regex import ResponseHeaders
from applications.autotest.services.autotest_runtime.exchange.extract_pipeline import ExtractPipeline
from applications.autotest.services.autotest_step_engine import PythonStepExecutor, StepExecutionContext, StepVariablesBase
from applications.mcp.tests.test_jmeter_import import http, preview
from applications.mcp.tests.test_mcp_imports import LocalContext


def script(kind: str, body: str) -> str:
    """构造内联组件。

    :param kind: 组件类型
    :param body: 原始内容
    :return: 组件和子树
    """
    prop = "BeanShellAssertion.query" if kind == "BeanShellAssertion" else "script"
    return f'<{kind}><stringProp name="{prop}"><![CDATA[{body}]]></stringProp></{kind}><hashTree/>'


REGEX = r"""<RegexExtractor>
<stringProp name="RegexExtractor.refname">receipt</stringProp>
<stringProp name="RegexExtractor.useHeaders">true</stringProp>
<stringProp name="RegexExtractor.regex">X-Receipt: (.*)</stringProp>
<stringProp name="RegexExtractor.template">$1$</stringProp>
<stringProp name="RegexExtractor.match_number">1</stringProp>
<stringProp name="RegexExtractor.default">missing</stringProp>
</RegexExtractor><hashTree/>"""
PRE = script("JSR223PreProcessor", 'def id = vars.get("input"); vars.put("ref", "REQ-" + id)')
POST = script("JSR223PostProcessor", 'vars.put("actual", vars.get("receipt").trim())')
ASSERT = script("BeanShellAssertion", """
String rest = vars.get("actual");
String resMsg = vars.get("message");
if ("ok".equals(rest)) { Failure = false; }
else { Failure = true; FailureMessage = resMsg; }
""")
SAMPLER = script("JSR223Sampler", 'vars.put("input", "42")')


class ScriptTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime(self) -> None:
        """验证前置写入和正则缺省值驱动后置及断言成败。

        :return: 无
        """
        plan = preview(SAMPLER + http("订单", "/orders", PRE + REGEX + POST + ASSERT))
        first, pre, request, post, assertion = plan.scripts[0].steps
        self.assertFalse(any(s.step_is_skipped for s in plan.scripts[0].steps))
        ctx = StepExecutionContext(1, "test")
        for step in (first, pre):
            self.assertTrue((await PythonStepExecutor(step, ctx).execute()).success)
        self.assertEqual(ctx.clone_state()["session_variables"]["ref"], "REQ-42")
        for headers, expected in [([(b"X-Receipt", b"ok "), (b"X-Receipt", b"second")], True), ([], False)]:
            extracted, _ = ExtractPipeline.run_extract_variables(
                extract_variables=request.extract_variables, response_headers=ResponseHeaders({}, headers)
            )
            self.assertEqual(extracted["receipt"], "ok " if expected else "missing")
            ctx.update_variables([StepVariablesBase(key="receipt", value=extracted["receipt"])], scope="session_variables")
            self.assertTrue((await PythonStepExecutor(post, ctx).execute()).success)
            result = await PythonStepExecutor(assertion, ctx).execute()
            self.assertEqual(result.success, expected, result.error)
            self.assertTrue(result.assert_validators)

    def test_body_and_order(self) -> None:
        """校验响应正文、无效表达式和不能重排的处理链。

        :return: 无
        """
        body = REGEX.replace(">true<", ">false<").replace("X-Receipt: (.*)", "id=(\\d+)")
        request, = preview(http("订单", subtree=body)).scripts[0].steps
        values, _ = ExtractPipeline.run_extract_variables(extract_variables=request.extract_variables,
                                                          response_text="id=12 id=23")
        self.assertEqual(values, {"receipt": "12"})
        for parts in [POST + body, body.replace("$1$", "$2$"), body.replace(">1<", ">-1<"),
                      PRE + script("JSR223PostProcessor", 'vars.put("a","ok"); unknown()')]:
            steps = preview(http("订单", subtree=parts)).scripts[0].steps
            self.assertTrue(all(s.step_is_skipped for s in steps))

    def test_scope_and_guard(self) -> None:
        """验证父级处理器与禁用子树，禁止外部自填源码。

        :return: 无
        """
        group = PRE + http("甲") + http("乙").replace("<HTTPSamplerProxy ", '<HTTPSamplerProxy enabled="false" ')
        plan = preview(group)
        self.assertEqual([s.step_is_skipped for s in plan.scripts[0].steps], [False, False, True, True])
        with self.assertRaises(ValidationError):
            Step.model_validate({"kind": "python", "jmeter": {"code": "pass"}, "step_key": "a", "name": "a"})
        for expr in ['{"x":open("a")}', '{"x":session_variables.__class__}', '{"x":(lambda: 3)()}',
                     '{"x":"${unknown}"}', '{"x": [a for a in []]}']:
            with self.assertRaises(ValueError):
                candidate(expr, "", False)

    async def upload(self, tree: str) -> dict:
        """创建测试用的临时导入上下文。

        :param tree: 线程组的子树
        :return: 导入参数
        """
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ctx = LocalContext(Path(tmp.name) / "state.db", 1)
        session = await handle("prepare_script_upload", {"action": "open", "request_id": "open", "project_id": 1}, self.ctx)
        data = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>{tree}
            </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        files = await receive_upload(self.ctx, session["upload_session_id"], [("sample.jmx", data.encode())])
        return {"request_id": "import", "file_id": files["main_file_id"], "project_id": 1}

    async def test_worker_and_compilation(self) -> None:
        """校验导入子进程与原生发布编译路径。

        :return: 无
        """
        req = await self.upload(SAMPLER + http("订单", subtree=PRE + REGEX + POST + ASSERT))
        res = await handle("start_script_import", req, self.ctx)
        draft = await self.ctx.store.get("draft", res["draft_id"])
        steps = draft["scripts"][0]["steps"]
        self.assertEqual([s["kind"] for s in steps], ["python", "python", "http", "python", "python"])
        request = steps[2]
        request.update(asset_case_id=1, env_ref={"config_mode": "dev"})
        assets = {1: dict(step_type="HTTP请求", case={"case_type": "公共接口"}, request_url=request["request"]["url"],
                          request_method="GET", request_config_mode="dev", request_project_id=1)}
        numbers = {s["step_key"]: i for i, s in enumerate(steps, 1)}
        nodes = [AutoTestStepTreeUpdateItem.model_validate(compile_step(s, assets, numbers)) for s in steps]
        self.assertIsInstance(nodes[2].extract_variables[0], StepExtractVariableItem)
        self.assertTrue(nodes[4].assert_validators)

    async def test_agent_review(self) -> None:
        """候选须先预览再对原文件确认且不能被替换。

        :return: 无
        """
        req = await self.upload(script("JSR223Sampler", 'vars.put("x", vars.get("input").reverse())'))
        res = await handle("start_script_import", req, self.ctx)
        item = next(i for i in res["issues"] if i["code"] == "JMX_AI_REQUIRED")
        ref = item["source_ref"]["node_ref"]
        expr = '{"x":session_variables.get("input", "")[::-1]}'
        req.update(request_id="proposal", candidates=[{"node_ref": ref, "expression": expr}])
        review = await handle("start_script_import", req, self.ctx)
        self.assertEqual(review.get("pending_candidates"), {ref: expr}, review)
        draft = await self.ctx.store.get("draft", review["draft_id"])
        self.assertTrue(draft["scripts"][0]["steps"][0]["skipped"])
        req.update(request_id="confirmed", approved_import_id=review["import_id"])
        confirmed = await handle("start_script_import", req, self.ctx)
        draft = await self.ctx.store.get("draft", confirmed["draft_id"])
        step = draft["scripts"][0]["steps"][0]
        self.assertFalse(step["skipped"])
        ctx = StepExecutionContext(1, "sample")
        result = ctx.run_python_code(step["jmeter"]["code"], namespace={"session_variables": {"input": "abc"}})
        self.assertEqual(result, {"x": "cba"})
        req.update(request_id="altered", candidates=[{"node_ref": ref, "expression": '{"x":"changed"}'}])
        with self.assertRaises(ToolError):
            await handle("start_script_import", req, self.ctx)

    async def test_published_loopback(self) -> None:
        """在隔离数据库发布脚本并用回环响应核对实际请求和执行报告。

        :return: 无
        """
        import asyncio
        from tortoise import Tortoise
        from configure import PROJECT_CONFIG
        from services import CTX_USERNAME, DataScope
        from applications.autotest.dependencies import get_autotest_api_services
        from applications.mcp.draft_publisher import publish
        from applications.mcp.draft_schema import Save
        from applications.mcp.drafts import handle as draft_handle
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
        from applications.autotest.services.autotest_step_engine import AutoTestStepExecutionEngine
        from applications.mcp.tests.test_mcp_drafts import Context

        sent = []

        async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """记录发送内容并返回测试头部。

            :param reader: 请求流
            :param writer: 响应流
            :return: 无
            """
            sent.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nX-Receipt: ok\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        try:
            server = await asyncio.start_server(respond, "127.0.0.1", 0)
        except PermissionError:
            self.skipTest("当前沙箱未开放真实回环监听")
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        services = await get_autotest_api_services()
        self.addCleanup(CTX_USERNAME.reset, CTX_USERNAME.set("IMPORTER"))
        scope = DataScope("IMPORTER", None, None, None, is_system=True)
        project = await services.project_curd.model.create(project_name="orders", created_user="IMPORTER")
        env = await AutoTestEnvModel.create(env_name="fixture")
        bound = await AutoTestEnvBindModel.create(env_enum=env, project_id=project.id, created_user="IMPORTER")
        config = dict(config_mode="orders", project_id=project.id, env_type="APP", config_name="orders",
                      config_host="http://127.0.0.1", config_port=str(port))
        await AutoTestEnvConfigModel.create(env_bind=bound, created_user="IMPORTER", **config)
        header = """<HeaderManager><collectionProp name="HeaderManager.headers"><elementProp elementType="Header">
            <stringProp name="Header.name">X-Ref</stringProp><stringProp name="Header.value">${ref}</stringProp>
            </elementProp></collectionProp></HeaderManager><hashTree/>"""
        tree = http("订单", subtree=header + PRE + REGEX + POST + ASSERT)
        tree = tree.replace("example.test</stringProp>", f'127.0.0.1</stringProp><stringProp name="HTTPSampler.port">{port}</stringProp>')
        req = await self.upload(SAMPLER + tree)
        self.ctx.configs = [dict(config, env_id=bound.id, env_name="fixture")]
        result = await handle("start_script_import", req, self.ctx)
        ctx = Context(str(self.ctx.store.path.parent))
        ctx.store = self.ctx.store
        ctx.username = "IMPORTER"
        ctx.api = self.ctx.api
        draft = await ctx.store.get("draft", result["draft_id"])
        if draft["questions"]:
            question, = draft["questions"]
            self.assertEqual(question["kind"], "ENV_SELECTION_REQUIRED", draft["issues"])
            await draft_handle("prepare_script", {
                "action": "revise", "draft_id": draft["draft_id"], "expected_revision": 1, "request_id": "bind",
                "environment_answer": {"question_id": question["question_id"], "env_id": bound.id, "config_mode": "orders"},
            }, ctx)
            draft = await ctx.store.get("draft", result["draft_id"])
        self.assertEqual(draft["state"], "ready_for_review", draft["issues"])
        command = Save(request_id="save", draft_id=draft["draft_id"], expected_revision=draft["revision"],
                       review_id=draft["review_id"], decision="confirm",
                       acknowledged_issue_ids=[i["issue_id"] for i in draft["issues"] if i.get("requires_ack")])
        saved = await publish(ctx, command, services, scope)
        case = await services.case_curd.model.get(id=saved["cases"][0]["case_id"])
        stored = await services.step_curd.get_case_tree(case_id=case.id, scope=scope)
        self.assertEqual(sent, [])
        execution = await AutoTestStepExecutionEngine(save_report=True).execute_case(
            {"case_id": case.id, "case_name": case.case_name, "case_code": case.case_code},
            stored.root_steps, None, initial_variables=[],
            steps_execute_config={str(s.step_id): {"env_id": bound.id, "config_type": "APP", "config_mode": "orders"}
                                  for s in stored.root_steps if s.step_type == "HTTP请求"},
        )
        self.assertEqual(len(execution[0]), 5)
        self.assertTrue(all(s.success for s in execution[0]), [s.error for s in execution[0]])
        self.assertEqual(len(sent), 1)
        self.assertIn(b"x-ref: req-42", sent[0].lower())
        self.assertTrue(execution[0][-1].assert_validators)

    def test_date_map_and_decode(self) -> None:
        """核对日期、随机串、映射遍历及编码转换的结果。

        :return: 无
        """
        source = """
        import java.net.URLDecoder
        def today = new Date()
        def stamp = today.format("yyyyMMddHHmmss")
        def random = new Random()
        def digits = (1..16).collect {random.nextInt(10)}.join()
        def fields = ["date": stamp, "id": stamp + digits]
        fields.each{ key, value -> vars.put(key, value) }
        vars.put("decoded", URLDecoder.decode(vars.get("encoded"), "UTF-8"))
        """
        step, = preview(script("JSR223Sampler", source)).scripts[0].steps
        ctx = StepExecutionContext(1, "demo")
        result = ctx.run_python_code(step.code, namespace={"session_variables": {"encoded": "%E6%B5%8B+ok"}})
        self.assertRegex(result["id"], r"^\d{30}$")
        self.assertEqual(result["id"][:14], result["date"])
        self.assertEqual(result["decoded"], "测 ok")

    async def test_field_array_comparison(self) -> None:
        """按字段核对变量并保留业务失败标志。

        :return: 无
        """
        compare = script("BeanShellAssertion", """
        String[] fields = {"date", "id"};
        int errors = 0;
        for(int i=0; i<fields.length; i++){
            String expected = vars.get("expected_" + fields[i]);
            if(expected.equals(vars.get(fields[i]))){continue;}
            else {errors++;}
        }
        if(errors>0){ Failure = true; }
        """)
        _, step = preview(http("核对", subtree=compare)).scripts[0].steps
        for date in ("01", "02"):
            data = dict(date=date, expected_date="01", id="A", expected_id="A")
            ctx = StepExecutionContext(1, "demo", initial_variables=[
                StepVariablesBase(key=k, value=v) for k, v in data.items()
            ])
            self.assertEqual((await PythonStepExecutor(step, ctx).execute()).success, date == "01")
