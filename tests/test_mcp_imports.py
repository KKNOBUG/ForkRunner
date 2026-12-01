"""验证附件交接、外部脚本转换及状态码参与实际HTTP调试和执行的行为。"""

import base64
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from applications.autotest.mcp.draft_compile import compile_step
from applications.autotest.mcp.drafts import handle as draft_handle
from applications.autotest.mcp.errors import ToolError
from applications.autotest.mcp.imports import handle, receive_upload
from applications.autotest.mcp.store import StateStore
from applications.autotest.schemas.autotest_step_schema import (
    AutoTestHttpDebugRequest,
    AutoTestStepTreeUpdateItem,
    StepVariablesBase,
)
from applications.autotest.services.autotest_step_debug_service import StepDebugService
from applications.autotest.services.autotest_step_engine import (
    HttpStepExecutor,
    LoopStepExecutor,
    StepExecutionContext,
)


class LocalContext:
    """用临时状态库代替账号授权服务。"""

    def __init__(self, path: Path, owner: int) -> None:
        """建立独立账号的测试上下文。

        :param path: 状态库路径
        :param owner: 账号标识
        :return: 无
        """
        self.store = StateStore(path, owner)

    async def check_project(self, project_id: int) -> None:
        """验证测试账号可以访问的项目。

        :param project_id: 项目标识
        :return: 无
        """
        if project_id != 1:
            raise ToolError("NOT_FOUND", "项目不可见")

    async def require_route(self, method: str, path: str) -> None:
        """核对导入服务所使用的平台权限。

        :param method: HTTP方法
        :param path: API地址
        :return: 无
        """
        assert (method, path) == ("POST", "/yk/autotest/case/import_jmeter_preview")

    def upload_url(self, session_id: str) -> str:
        """返回测试平台的相对上传地址。

        :param session_id: 会话标识
        :return: 上传地址
        """
        return f"/upload/{session_id}"


class ImportTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_loopback_source_and_published_order(self) -> None:
        """对照本地受控Python参考程序与发布后从数据库回读的原生脚本。

        :return: 无
        """
        from collections import Counter
        from datetime import date
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import json
        import random
        import sys
        from threading import Thread
        from urllib.parse import parse_qs, urlsplit

        from tortoise import Tortoise
        from configure import PROJECT_CONFIG
        from common.generate_utils import GenerateUtils
        from services import CTX_USERNAME
        from services.data_scope import DataScope
        from applications.autotest.dependencies import get_autotest_api_services
        from applications.autotest.mcp.draft_publisher import publish
        from applications.autotest.mcp.draft_schema import Save
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from applications.autotest.models.autotest_env_config_model import (
            AutoTestEnvBindModel,
            AutoTestEnvConfigModel,
        )
        from applications.autotest.services.autotest_step_engine import AutoTestStepExecutionEngine
        from tests.test_mcp_drafts import Context

        captured = []

        class Orders(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                """记录订单JSON与类型并返回创建状态。

                :return: 无
                """
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                captured.append((self.command, self.path, self.headers["X-Order-Code"], body))
                self.send_response(201)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def do_GET(self) -> None:
                """记录查询参数。

                :return: 无
                """
                parts = urlsplit(self.path)
                captured.append((self.command, parts.path, parse_qs(parts.query)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, format: str, *args: Any) -> None:
                """让受控请求记录保持在测试断言内。

                :param format: HTTP日志格式
                :param args: 格式参数
                :return: 无
                """

        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Orders)
        except PermissionError:
            self.skipTest("当前沙箱未开放真实回环监听")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_port
        base = f"http://127.0.0.1:{port}"
        source = f"""import requests
import random
from datetime import date
today = date.today().isoformat()
code = ''.join(random.choices('0123456789',k=6))
qty = random.randint(1,9)
price = round(random.uniform(1,9),2)
created = requests.post('{base}/orders',headers={{'X-Order-Code':code}},json={{'day':today,'code':code,'qty':qty,'price':price}},allow_redirects=False)
assert created.status_code == 201
lookup = requests.get('{base}/lookup', params={{'code':code,'day':today}},allow_redirects=False)
assert lookup.status_code == 200
"""
        # 参考程序字节由本测试生成，独立进程只运行这一份固定本地样例。
        reference = self.path.parent / "trusted_orders.py"
        reference.write_text(source)
        harness = """import collections,datetime,json,random,runpy,sys
counter=collections.Counter()
codes={getattr(random.Random,k).__code__:k for k in ('choices','randint','uniform')}
def profile(frame,event,arg):
    if event=='call' and frame.f_code in codes:
        counter[codes[frame.f_code]]+=1
    if event=='c_call' and getattr(arg,'__self__',None) is datetime.date and getattr(arg,'__name__','')=='today':
        counter['today']+=1
random.seed(31)
sys.setprofile(profile)
runpy.run_path(sys.argv[1])
sys.setprofile(None)
print(json.dumps(counter))
"""
        baseline = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", harness, str(reference), stdout=asyncio.subprocess.PIPE
        )
        raw, _ = await asyncio.wait_for(baseline.communicate(), 10)
        self.assertEqual(baseline.returncode, 0)
        self.assertEqual(json.loads(raw), {"today": 1, "choices": 1, "randint": 1, "uniform": 1})
        self.assertEqual(len(captured), 2)
        expected = captured[:]
        captured.clear()

        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        services = await get_autotest_api_services()
        owner = CTX_USERNAME.set("IMPORTER")
        self.addCleanup(CTX_USERNAME.reset, owner)
        scope = DataScope("IMPORTER", None, None, None, is_system=True)
        project = await services.project_curd.model.create(project_name="orders", created_user="IMPORTER")
        tag = await services.tag_curd.model.create(
            tag_name="orders", tag_project=project.id, created_user="IMPORTER"
        )
        env = await AutoTestEnvModel.create(env_name="fixture")
        bound = await AutoTestEnvBindModel.create(env_enum=env, project_id=project.id, created_user="IMPORTER")
        await AutoTestEnvConfigModel.create(
            env_bind=bound,
            config_mode="orders",
            project_id=project.id,
            env_type="APP",
            config_name="orders",
            config_host="http://127.0.0.1",
            config_port=str(port),
            created_user="IMPORTER",
        )
        ctx = Context(str(self.path.parent))
        ctx.upload_url = self.ctx.upload_url
        opened = await handle(
            "prepare_script_upload", {"action": "open", "project_id": 1, "request_id": "open"}, ctx
        )
        main = await receive_upload(ctx, opened["upload_session_id"], [("order.py", source.encode())])
        imported = await handle(
            "start_script_import",
            {"project_id": 1, "request_id": "import", "file_id": main["main_file_id"]},
            ctx,
        )
        self.assertEqual(captured, [])
        script = (await ctx.store.get("draft", imported["draft_id"]))["scripts"][0]
        script["tag_ids"] = [tag.id]
        for step in script["steps"]:
            req = step["request"]
            path = urlsplit(req["url"]).path
            asset = await services.case_curd.model.create(
                case_name=path, case_type="公共接口", case_project=project.id, owner_user="IMPORTER"
            )
            await services.step_curd.model.create(
                step_name=path,
                case_id=asset.id,
                step_type="HTTP请求",
                request_url=path,
                request_method=req["method"],
                request_project_id=project.id,
                request_config_mode="orders",
            )
            req["url"] = path
            step.update(
                asset_case_id=asset.id,
                project_id=project.id,
                env_ref={"env_id": bound.id, "config_mode": "orders"},
            )
        reviewed = await draft_handle(
            "prepare_script",
            {
                "action": "revise",
                "request_id": "attach",
                "draft_id": imported["draft_id"],
                "expected_revision": 1,
                "edits": [{"op": "put_script", "key": "script/" + script["script_key"], "value": script}],
            },
            ctx,
        )
        self.assertEqual(reviewed["state"], "ready_for_review", reviewed["issues"])
        published = await publish(
            ctx,
            Save(
                request_id="save",
                draft_id=imported["draft_id"],
                expected_revision=reviewed["revision"],
                review_id=reviewed["review_id"],
                acknowledged_issue_ids=[i["issue_id"] for i in reviewed["issues"] if i.get("requires_ack")],
                decision="confirm",
            ),
            services,
            scope,
        )
        case_id = published["cases"][0]["case_id"]
        case = await services.case_curd.model.get(id=case_id)
        tree = await services.step_curd.get_case_tree(case_id=case_id, scope=scope)
        native_names = (
            "generate_datetime",
            "generate_random_string",
            "generate_random_int",
            "generate_random_float",
        )
        functions = {getattr(GenerateUtils, name).__code__: name for name in native_names}
        counts = Counter()

        def count_native(frame: Any, event: str, arg: Any) -> None:
            """统计真实生成函数调用。

            :param frame: 执行帧
            :param event: 事件
            :param arg: 事件参数
            :return: 无
            """
            if event == "call" and frame.f_code in functions:
                counts[functions[frame.f_code]] += 1

        self.assertEqual(captured, [])
        previous_profile = sys.getprofile()
        previous_state = random.getstate()
        try:
            random.seed(31)
            sys.setprofile(count_native)
            execution = await AutoTestStepExecutionEngine(save_report=True).execute_case(
                {"case_id": case.id, "case_name": case.case_name, "case_code": case.case_code},
                tree.root_steps,
                None,
                initial_variables=[StepVariablesBase(**v) for v in case.session_variables],
                steps_execute_config={
                    str(s.step_id): {"env_id": bound.id, "config_type": "APP", "config_mode": "orders"}
                    for s in tree.root_steps
                },
            )
        finally:
            sys.setprofile(previous_profile)
            random.setstate(previous_state)
        self.assertEqual(counts, {name: 1 for name in native_names})
        self.assertTrue(all(s.success for s in execution[0]), [s.error for s in execution[0]])
        self.assertEqual([row[0:2] for row in captured], [("POST", "/orders"), ("GET", "/lookup")])
        for pair in (expected, captured):
            _, _, header, body = pair[0]
            self.assertIs(type(body["qty"]), int)
            self.assertIs(type(body["price"]), float)
            self.assertEqual(body["day"], date.today().isoformat())
            self.assertRegex(body["code"], r"^\d{6}$")
            self.assertEqual(
                (header, pair[1][2]["code"], pair[1][2]["day"]), (body["code"], [body["code"]], [body["day"]])
            )
        self.assertEqual(captured, expected)

    async def test_background_dispatch_recovery_scope_and_redelivery(self) -> None:
        """验证断队列恢复、后台现时权限及重复投递只生成一份草稿。

        :return: 无
        """
        from kombu.exceptions import OperationalError
        from tortoise import Tortoise
        from configure import PROJECT_CONFIG
        from applications.user.models.user_model import User
        from applications.autotest.models.autotest_project_model import AutoTestProjectModel
        from applications.autotest.mcp.import_jobs import ASYNC_BYTES, execute_job

        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        user = await User.create(username="IMPORTER", alias="test", password="", is_superuser=True)
        await AutoTestProjectModel.create(project_name="orders", created_user=user.username)
        self.ctx.user_id, self.ctx.token_version = user.id, user.token_version
        self.ctx.delegated = {"kind": "platform"}
        src = (
            b"import requests\nrequests.get('http://fixture.test/orders',allow_redirects=False)\n#"
            + b" " * ASYNC_BYTES
        )
        files = await receive_upload(self.ctx, self.session, [("large.py", src)])
        request = {"request_id": "async", "project_id": 1, "file_id": files["main_file_id"]}
        with patch(
            "applications.autotest.mcp.import_jobs.dispatch_task", side_effect=OperationalError("offline")
        ) as sender:
            queued = await handle("start_script_import", request, self.ctx)
            self.assertEqual(queued["dispatch_status"], "unavailable")
            poll = await handle("get_script_import", {"import_id": queued["import_id"]}, self.ctx)
            self.assertEqual(poll["status"], "queued")
            sender.assert_called_once()
        with patch("applications.autotest.mcp.import_jobs.dispatch_task") as sender:
            receipt = await handle("start_script_import", request, self.ctx)
            revoked = await handle("start_script_import", {**request, "request_id": "revoked"}, self.ctx)
            self.assertEqual(sender.call_count, 2)
        with patch("applications.autotest.mcp.import_jobs.user_store", return_value=self.ctx.store):
            await asyncio.gather(*(execute_job(user.id, receipt["import_id"]) for _ in range(2)))
            replay = await execute_job(user.id, receipt["import_id"])
            self.assertEqual(replay["status"], "finished")
            self.assertEqual(len(await self.ctx.store.list("draft")), 1)
            self.assertIsNone(await self.ctx.store.get("file", "import_" + receipt["import_id"]))
            await User.filter(id=user.id).update(is_superuser=False)
            await execute_job(user.id, revoked["import_id"])
        failed = await handle("get_script_import", {"import_id": revoked["import_id"]}, self.ctx)
        self.assertEqual((failed["status"], failed["issues"][0]["code"]), ("failed", "FORBIDDEN"))
        self.assertEqual(len(await self.ctx.store.list("draft")), 1)

    async def test_multi_column_csv_emits_ordered_pairs_and_row_evidence(self) -> None:
        """验证多变化列按来源行发送且保留带分隔符、前导零和空字符串。

        :return: 无
        """
        src = b"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup>
        <elementProp name="ThreadGroup.main_controller"><stringProp name="LoopController.loops">2</stringProp></elementProp>
        </ThreadGroup><hashTree><CSVDataSet><stringProp name="filename">accounts.csv</stringProp>
        <stringProp name="variableNames">code, owner</stringProp><stringProp name="delimiter">;</stringProp>
        <boolProp name="ignoreFirstLine">true</boolProp><boolProp name="quotedData">true</boolProp></CSVDataSet><hashTree/>
        <HTTPSamplerProxy><stringProp name="HTTPSampler.domain">fixture.test</stringProp>
        <stringProp name="HTTPSampler.path">/orders?code=${code}&amp;owner=${owner}</stringProp></HTTPSamplerProxy><hashTree/>
        </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        upload = await receive_upload(
            self.ctx, self.session, [("order.jmx", src), ("accounts.csv", b'Code;Buyer\n001;"team;qa"\n002;\n')]
        )
        result = await handle(
            "start_script_import",
            {
                "project_id": 1,
                "file_id": upload["main_file_id"],
                "dependencies": upload["dependencies"],
                "request_id": "pairs",
            },
            self.ctx,
        )
        self.assertEqual(result["summary"]["step_count"], 2, result)
        manifest = await handle(
            "get_script_import", {"import_id": result["import_id"], "category": "mapped"}, self.ctx
        )
        evidence = [item for item in manifest["items"] if item["code"] == "CSV_ROW_STEP"]
        self.assertEqual([item["source_ref"]["line_start"] for item in evidence], [2, 3])
        self.assertEqual(evidence[0]["source_ref"]["file_id"], upload["dependencies"][0]["file_id"])
        draft = await self.ctx.store.get("draft", result["draft_id"])
        script = draft["scripts"][0]
        fixture = FastAPI()
        actual = []

        @fixture.get("/orders")
        async def read_order(request: Request) -> dict:
            """记录受控服务读到的实际参数。

            :param request: HTTP请求
            :return: 成功响应
            """
            actual.append(dict(request.query_params))
            return {}

        variables = [StepVariablesBase(**v) for v in script["session_variables"]]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixture)) as client:
            async with StepExecutionContext(1, "pairs", http_client=client, initial_variables=variables) as ctx:
                for index, step in enumerate(script["steps"], 1):
                    step.update(asset_case_id=4, env_ref={"env_id": 1, "config_mode": "local"}, project_id=1)
                    asset = {
                        "step_type": "HTTP请求",
                        "case": {"case_type": "公共接口"},
                        "request_project_id": 1,
                        "request_method": "GET",
                        "request_url": step["request"]["url"],
                        "request_config_mode": "local",
                    }
                    native = compile_step(step, {4: asset}, {step["step_key"]: index})
                    executed = await HttpStepExecutor(
                        AutoTestStepTreeUpdateItem.model_validate(native), ctx
                    ).execute()
                    self.assertTrue(executed.success, executed.error)
        self.assertEqual(actual, [{"code": "001", "owner": "team;qa"}, {"code": "002", "owner": ""}])
        req = {"project_id": 1, "file_id": upload["main_file_id"]}
        first = await handle("start_script_import", {**req, "request_id": "missing-csv"}, self.ctx)
        draft = await self.ctx.store.get("draft", first["draft_id"])
        script, step = draft["scripts"][0], draft["scripts"][0]["steps"][0]
        manual = await draft_handle(
            "prepare_script",
            {
                "action": "revise",
                "request_id": "edit-name",
                "draft_id": first["draft_id"],
                "expected_revision": 1,
                "edits": [
                    {
                        "op": "put_step",
                        "key": f"step/{script['script_key']}/{step['step_key']}",
                        "value": {**step, "name": "待保留的用户修改"},
                    }
                ],
            },
            self.ctx,
        )
        conflict = await handle(
            "start_script_import",
            {
                **req,
                "request_id": "conflicting-csv",
                "dependencies": upload["dependencies"],
                "target": {"draft_id": first["draft_id"], "expected_revision": manual["revision"]},
            },
            self.ctx,
        )
        self.assertEqual(conflict["target_outcome"], "separate")
        self.assertNotEqual(conflict["draft_id"], first["draft_id"])
        preserved = await self.ctx.store.get("draft", first["draft_id"])
        self.assertEqual(preserved["scripts"][0]["steps"][0]["name"], "待保留的用户修改")

    async def asyncSetUp(self) -> None:
        """准备独立的数据库和上传会话。

        :return: 无
        """
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "imports.db"
        self.ctx = LocalContext(self.path, 1)
        opened = await handle(
            "prepare_script_upload", {"action": "open", "request_id": "o", "project_id": 1}, self.ctx
        )
        self.session = opened["upload_session_id"]

    async def test_python_qualified_alias_and_persisted_outputs(self) -> None:
        """验证来源定位、生成值及跨请求提取能进入真实草稿。

        :return: 无
        """
        src = b"""import requests as http
from uuid import uuid4 as make_uuid
def test_order():
    code = str(make_uuid())
    placed = http.post('https://example.test/orders', json={'client_code':code},allow_redirects=False)
    order_id = placed.json()['order_id']
    checked = http.get('https://example.test/query',params={'order_id':order_id,'client_code':code},allow_redirects=False)
    assert checked.json()['state'] == 'PAID'
"""
        upload = await handle(
            "prepare_script_upload",
            {
                "action": "upload",
                "request_id": "u",
                "upload_session_id": self.session,
                "files": [{"name": "order.py", "content_base64": base64.b64encode(src).decode()}],
            },
            self.ctx,
        )
        request = {"request_id": "i", "project_id": 1, "file_id": upload["main_file_id"]}
        result = await handle("start_script_import", request, self.ctx)
        self.assertIn("draft_id", result, result)
        draft = await self.ctx.store.get("draft", result["draft_id"])
        self.assertEqual(len(draft["bindings"]), 1)
        self.assertEqual(len(draft["scripts"][0]["steps"]), 2)
        self.assertEqual(draft["scripts"][0]["steps"][1]["assertions"][0]["expected"], "PAID")
        self.assertEqual(len(draft["scripts"][0]["generated_values"][0]["targets"]), 2)
        page = await handle("get_script_import", {"import_id": result["import_id"], "limit": 1}, self.ctx)
        self.assertEqual(len(page["items"]), 1)
        self.assertEqual(
            (await handle("start_script_import", request, self.ctx))["draft_id"], result["draft_id"]
        )
        self.assertEqual(len(await self.ctx.store.list("draft")), 1)

    async def test_immutable_attachments_and_invalid_sources(self) -> None:
        """验证孤立或重复文件和非法源文件产生可定位结果。

        :return: 无
        """
        with self.assertRaises(ToolError):
            await receive_upload(self.ctx, self.session, [("../outside.py", b"x")])
        result = await receive_upload(self.ctx, self.session, [("bad.py", b"def not_valid(")])
        same = await receive_upload(self.ctx, self.session, [("bad.py", b"def not_valid(")])
        self.assertEqual(result, same)
        with self.assertRaises(ToolError):
            await receive_upload(self.ctx, self.session, [("bad.py", b"other")])
        with self.assertRaises(ToolError):
            await receive_upload(LocalContext(self.path, 2), self.session, [("leak.csv", b"x")])
        failed = await handle(
            "start_script_import",
            {"request_id": "bad", "project_id": 1, "file_id": result["main_file_id"]},
            self.ctx,
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["issues"][0]["source_ref"]["line_start"], 1)

    async def test_jmx_native_status_and_missing_file(self) -> None:
        """验证缺CSV的JMX仍保留来源和默认状态判定。

        :return: 无
        """
        src = b"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
        <CSVDataSet><stringProp name="filename">users.csv</stringProp></CSVDataSet><hashTree/>
        <HTTPSamplerProxy testname="query"><stringProp name="HTTPSampler.domain">example.test</stringProp>
        <stringProp name="HTTPSampler.path">/query</stringProp><stringProp name="HTTPSampler.method">GET</stringProp>
        </HTTPSamplerProxy><hashTree/></hashTree></hashTree></hashTree></jmeterTestPlan>"""
        upload = await receive_upload(self.ctx, self.session, [("case.jmx", src)])
        imported = await handle(
            "start_script_import",
            {"request_id": "j", "project_id": 1, "file_id": upload["main_file_id"]},
            self.ctx,
        )
        self.assertEqual(imported["status"], "partial", imported)
        self.assertIn("MISSING_DEPENDENCY", [v["code"] for v in imported["issues"]])
        draft = await self.ctx.store.get("draft", imported["draft_id"])
        self.assertEqual([a["expected"] for a in draft["scripts"][0]["steps"][0]["assertions"]], [200, 400])
        upload = await receive_upload(self.ctx, self.session, [("users.csv", b"id,name\n001,alice\n")])
        repaired = await handle(
            "start_script_import",
            {
                "request_id": "j2",
                "project_id": 1,
                "file_id": upload["main_file_id"],
                "dependencies": upload["dependencies"],
            },
            self.ctx,
        )
        self.assertNotEqual(repaired["draft_id"], imported["draft_id"])
        self.assertNotIn("MISSING_DEPENDENCY", [v["code"] for v in repaired["issues"]])

    async def test_status_checks_http_debug_and_engine(self) -> None:
        """比较HTTP调试和常规引擎对相同响应的实际断言值。

        :return: 无
        """
        for status in (200, 500):
            with self.subTest(status=status):
                target = FastAPI()

                @target.get("/echo")
                async def echo() -> JSONResponse:
                    """生成正文始终相同的状态响应。

                    :return: 当次测试状态码的响应
                    """
                    return JSONResponse({"state": "OK"}, status_code=status)

                endpoint = httpx.ASGITransport(app=target)
                client = httpx.AsyncClient(transport=endpoint)
                rule = {
                    "name": "状态",
                    "source": "response status",
                    "expr": "$",
                    "operation": "小于",
                    "except_value": 400,
                }
                data = dict(
                    step_name="取状态",
                    request_project_id=1,
                    request_method="GET",
                    request_url="http://local.test/echo",
                    assert_validators=[rule],
                )
                with patch(
                    "applications.autotest.services.autotest_step_debug_service.httpx.AsyncClient",
                    return_value=client,
                ):
                    debug = await StepDebugService.debug_http(AutoTestHttpDebugRequest(**data), services=None)
                step = AutoTestStepTreeUpdateItem(step_type="HTTP请求", step_no=1, **data)
                async with httpx.AsyncClient(transport=endpoint) as engine_client:
                    context = StepExecutionContext(1, "case", http_client=engine_client)
                    async with context:
                        executed = await HttpStepExecutor(step, context).execute()
                self.assertTrue(executed.assert_validators, executed.error)
                for check in (debug["validator_results"][0], executed.assert_validators[0]):
                    self.assertEqual(check["actual_value"], status)
                    self.assertEqual(check["success"], status == 200)
                self.assertEqual(executed.success, status == 200)

    async def test_explicit_jmeter_status_preserves_default_and_ignore_status(self) -> None:
        """验证显式等值状态断言与忽略状态选项的差异。

        :return: 无
        """
        for ignore in ("false", "true"):
            with self.subTest(ignore=ignore):
                src = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
                <HTTPSamplerProxy><stringProp name="HTTPSampler.domain">example.test</stringProp>
                <stringProp name="HTTPSampler.path">/check</stringProp></HTTPSamplerProxy><hashTree>
                <ResponseAssertion><collectionProp name="Asserion.test_strings"><stringProp name="v">201</stringProp></collectionProp>
                <stringProp name="Assertion.test_field">Assertion.response_code</stringProp>
                <intProp name="Assertion.test_type">8</intProp><boolProp name="Assertion.assume_success">{ignore}</boolProp>
                </ResponseAssertion><hashTree/></hashTree></hashTree></hashTree></hashTree></jmeterTestPlan>"""
                session = await handle(
                    "prepare_script_upload",
                    {"action": "open", "request_id": ignore, "project_id": 1},
                    self.ctx,
                )
                upload = await receive_upload(
                    self.ctx, session["upload_session_id"], [("explicit.jmx", src.encode())]
                )
                result = await handle(
                    "start_script_import",
                    {"request_id": ignore, "project_id": 1, "file_id": upload["main_file_id"]},
                    self.ctx,
                )
                draft = await self.ctx.store.get("draft", result["draft_id"])
                rules = draft["scripts"][0]["steps"][0]["assertions"]
                self.assertEqual(
                    [rule["expected"] for rule in rules], [200, 400, 201] if ignore == "false" else [200, 400]
                )
                codes = [issue["code"] for issue in result["issues"] if issue["severity"] == "blocking"]
                self.assertEqual("HTTP_SCOPE_UNSUPPORTED" in codes, ignore == "true")

    async def test_csv_rows_merge_and_emit_actual_query(self) -> None:
        """验证补件合并保留手工修订并用真实引擎依次发送原始行值。

        :return: 无
        """
        src = b"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup>
        <elementProp name="ThreadGroup.main_controller"><stringProp name="LoopController.loops">2</stringProp></elementProp>
        </ThreadGroup><hashTree><CSVDataSet><stringProp name="filename">codes.csv</stringProp></CSVDataSet><hashTree/>
        <HTTPSamplerProxy><stringProp name="HTTPSampler.domain">fixture.test</stringProp>
        <stringProp name="HTTPSampler.path">/echo?code=${code}</stringProp></HTTPSamplerProxy><hashTree/>
        </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        initial = await receive_upload(self.ctx, self.session, [("case.jmx", src)])
        req = {"project_id": 1, "file_id": initial["main_file_id"]}
        first = await handle("start_script_import", {**req, "request_id": "before"}, self.ctx)
        original = await self.ctx.store.get("draft", first["draft_id"])
        script = original["scripts"][0]
        renamed = await draft_handle(
            "prepare_script",
            {
                "action": "revise",
                "request_id": "manual",
                "draft_id": first["draft_id"],
                "expected_revision": 1,
                "edits": [
                    {
                        "op": "put_script",
                        "key": "script/" + script["script_key"],
                        "value": {**script, "name": "人工名称"},
                    }
                ],
            },
            self.ctx,
        )
        upload = await receive_upload(self.ctx, self.session, [("codes.csv", b"code\n001\n002\n")])
        req.update(
            dependencies=upload["dependencies"],
            target={"draft_id": first["draft_id"], "expected_revision": renamed["revision"]},
        )
        merged = await handle("start_script_import", {**req, "request_id": "after"}, self.ctx)
        self.assertEqual(
            (merged["draft_id"], merged["revision"], merged["target_outcome"]),
            (first["draft_id"], 3, "merged"),
        )
        current = await self.ctx.store.get("draft", first["draft_id"])
        self.assertEqual(len(current["scripts"]), 1)
        script = current["scripts"][0]
        self.assertEqual(script["name"], "人工名称")
        self.assertNotIn("MISSING_DEPENDENCY", [item["code"] for item in current["issues"]])
        self.assertEqual(
            len((await self.ctx.store.get("draft_revision", first["draft_id"] + ":2"))["scripts"]), 1
        )
        stale = await handle("start_script_import", {**req, "request_id": "stale"}, self.ctx)
        self.assertEqual(stale["target_outcome"], "separate")
        self.assertNotEqual(stale["draft_id"], first["draft_id"])
        actual = []
        fixture = FastAPI()

        @fixture.get("/echo")
        async def echo(code: str) -> dict:
            """记录受控服务实际收到的查询值。

            :param code: HTTP查询值
            :return: 受控响应
            """
            actual.append(code)
            return {"ok": True}

        loop = script["steps"][0]
        child = loop["children"][0]
        child.update(asset_case_id=4, env_ref={"env_id": 1, "config_mode": "local"}, project_id=1)
        asset = {
            "step_type": "HTTP请求",
            "case": {"case_type": "公共接口"},
            "request_project_id": 1,
            "request_method": "GET",
            "request_url": child["request"]["url"],
            "request_config_mode": "local",
        }
        native = compile_step(loop, {4: asset}, {loop["step_key"]: 1, child["step_key"]: 2})
        variables = [StepVariablesBase(**v) for v in script["session_variables"]]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixture)) as client:
            async with StepExecutionContext(1, "csv", http_client=client, initial_variables=variables) as ctx:
                executed = await LoopStepExecutor(
                    AutoTestStepTreeUpdateItem.model_validate(native), ctx
                ).execute()
        self.assertTrue(executed.success, executed.error or [c.error for c in executed.children])
        self.assertEqual(actual, ["001", "002"])

    async def test_rounded_uniform_and_unsupported_side_effects(self) -> None:
        """验证取整随机小数语义并阻止执行来源中的其他调用。

        :return: 无
        """
        marker = self.path.parent / "marker"
        src = f"""import requests
from random import uniform as draw
from datetime import date,timedelta
def test_example():
    price = round(draw(1,9),2)
    requests.post('https://fixture.test/echo',json={{'price':price}},headers={{'Authorization':'private-value'}},allow_redirects=False)
    tomorrow = (date.today()+timedelta(days=1)).isoformat()
    date_alias = tomorrow
    requests.get('https://fixture.test/day',params={{'first':tomorrow,'same':date_alias}},allow_redirects=False)
    open({str(marker)!r},'w').write('bad')
"""
        upload = await receive_upload(self.ctx, self.session, [("price.py", src.encode())])
        result = await handle(
            "start_script_import",
            {"project_id": 1, "request_id": "price", "file_id": upload["main_file_id"]},
            self.ctx,
        )
        draft = await self.ctx.store.get("draft", result["draft_id"])
        self.assertFalse(marker.exists())
        self.assertNotIn("private-value", str(draft))
        self.assertIn("PY_UNSUPPORTED", [item["code"] for item in draft["issues"]])
        value = draft["scripts"][0]["generated_values"][0]
        self.assertEqual(
            (value["function"], value["result_type"], value["kwargs"]),
            ("generate_random_float", "number", {"min_": 1, "max_": 9, "num_": 2}),
        )
        date_value = draft["scripts"][0]["generated_values"][1]
        self.assertEqual(date_value["evaluation"]["when"], "step_enter")
        self.assertEqual(date_value["kwargs"], {"day": 1, "fmt": "%Y-%m-%d"})
        self.assertEqual(len(date_value["targets"]), 2)
