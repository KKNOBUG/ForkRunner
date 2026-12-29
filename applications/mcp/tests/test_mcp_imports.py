"""验证附件交接、外部脚本转换及状态码参与实际HTTP调试和执行的行为。"""

import base64
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from applications.mcp.tests.mysql_fixture import setup_mysql
from applications.mcp.services.drafts.compiler import compile_step
from applications.mcp.services.drafts.handler import handle as draft_handle
from applications.mcp.errors import ToolError
from applications.mcp.services.imports.handler import handle
from applications.mcp.services.imports.uploads import receive_upload
from applications.mcp.storage.store import StateStore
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

    def __init__(self, owner: int) -> None:
        """建立独立账号的测试上下文。

        :param owner: 账号标识
        :return: 无
        """
        self.store = StateStore(owner)
        self.user_id = owner
        self.username = f"IMPORTER{owner}"
        self.configs = []

    async def api(self, method: str, path: str, *, json: dict) -> dict | list:
        """提供隔离的只读环境目录。

        :param method: 请求方法
        :param path: 平台路由
        :param json: 查询条件
        :return: 环境或配置列表
        """
        assert method == "POST"
        if path == "/yk/autotest/env/list":
            return {"1": {"APP": [{"env_id": c["env_id"], "env_name": c["env_name"]} for c in self.configs]}}
        assert path == "/yk/autotest/config/search"
        assert json["project_id"] == 1 and json["env_type"] == "APP"
        return self.configs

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
        assert (method, path) == ("POST", "/zsj/autotest/mcp/case/import_jmeter_preview")

    def upload_url(self, session_id: str) -> str:
        """返回测试平台的相对上传地址。

        :param session_id: 会话标识
        :return: 上传地址
        """
        return f"/upload/{session_id}"


class ImportTest(unittest.IsolatedAsyncioTestCase):
    async def test_private_generator_catalog(self) -> None:
        """核对网关专用函数目录与平台目录隔离且兼容旧版平台。

        :return: 无
        """
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from applications.autotest.views.autotest_tool_view import list_funcs
        from applications.mcp.services.drafts.generated import TYPES
        from applications.mcp.services.operations.resource_query import context_query
        from applications.mcp.runtime.generators import GENERATORS, generator_catalog

        native = json.loads((await list_funcs()).body)["data"]
        self.assertTrue(set(GENERATORS).isdisjoint(f["value"].partition("(")[0] for f in native))
        request = {"kind": "capabilities", "family": "functions"}
        for rows in (native, native + generator_catalog()):
            ctx = SimpleNamespace(api=AsyncMock(return_value=rows))
            catalog = await context_query(request, ctx)
            self.assertEqual([item["id"] for item in catalog["items"]], sorted(TYPES))
            subset = await context_query({**request, "query": "generate_random_string"}, ctx)
            self.assertEqual([item["id"] for item in subset["items"]], ["generate_random_string"])

    async def test_real_loopback_source_and_published_order(self) -> None:
        """对照本地受控Python参考程序与发布后从数据库回读的原生脚本。

        :return: 无
        """
        from collections import Counter
        from datetime import date
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import random
        import sys
        from threading import Thread
        from urllib.parse import parse_qs, urlsplit

        from tortoise import Tortoise
        from common.generate_utils import GenerateUtils
        from applications.mcp.runtime.generators import GENERATORS
        from services import CTX_USERNAME
        from services.data_scope import DataScope
        from applications.autotest.dependencies import get_autotest_api_services
        from applications.mcp.services.drafts.publisher import publish
        from applications.mcp.schemas.draft_schema import Save
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from applications.autotest.models.autotest_env_config_model import (
            AutoTestEnvBindModel,
            AutoTestEnvConfigModel,
        )
        from applications.autotest.services.autotest_step_engine import AutoTestStepExecutionEngine
        from applications.mcp.tests.test_mcp_drafts import Context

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
        reference = self.directory / "trusted_orders.py"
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
        ctx = Context()
        from applications.mcp.services.imports.actor import ImportContext
        from applications.user.models.user_model import User

        user = await User.create(username="IMPORTER", alias="test", password="", is_superuser=True)
        ctx.username = user.username
        ctx.api = ImportContext(user, ctx.store).api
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
        question, = imported["questions"]
        self.assertEqual(question["kind"], "ENV_SELECTION_REQUIRED")
        selected = await draft_handle("prepare_script", {
            "action": "revise", "draft_id": imported["draft_id"], "expected_revision": 1, "request_id": "bind",
            "environment_answer": {"question_id": question["question_id"], "env_id": bound.id, "config_mode": "orders"},
        }, ctx)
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
            self.assertEqual(req["url"], path)
            self.assertEqual(step["env_ref"]["env_id"], bound.id)
            step.update(asset_case_id=asset.id, project_id=project.id)
        reviewed = await draft_handle(
            "prepare_script",
            {
                "action": "revise",
                "request_id": "attach",
                "draft_id": imported["draft_id"],
                "expected_revision": selected["revision"],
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
        functions = {(GENERATORS.get(name) or getattr(GenerateUtils, name)).__code__: name for name in native_names}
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
        from applications.user.models.user_model import User
        from applications.autotest.models.autotest_project_model import AutoTestProjectModel
        from applications.mcp.services.imports.jobs import ASYNC_BYTES, execute_job

        await Tortoise.generate_schemas()
        user = await User.create(username="IMPORTER", alias="test", password="", is_superuser=True)
        await AutoTestProjectModel.create(project_name="orders", created_user=user.username)
        self.ctx.user_id, self.ctx.token_version = user.id, user.token_version
        self.ctx.delegated = {"kind": "platform"}
        src = (
            b"import requests\nrequests.get('http://fixture.test/orders',allow_redirects=False)\n#"
            + b" " * ASYNC_BYTES
        )
        opened = await handle("prepare_script_upload", {
            "action": "open", "request_id": "background", "project_id": 1, "employee_no": "00128",
        }, self.ctx)
        files = await receive_upload(self.ctx, opened["upload_session_id"], [("large.py", src)])
        request = {"request_id": "async", "project_id": 1, "file_id": files["main_file_id"]}
        with patch(
            "applications.mcp.services.imports.jobs.dispatch_task", side_effect=OperationalError("offline")
        ) as sender:
            queued = await handle("start_script_import", request, self.ctx)
            self.assertEqual(queued["dispatch_status"], "unavailable")
            poll = await handle("get_script_import", {"import_id": queued["import_id"]}, self.ctx)
            self.assertEqual(poll["status"], "queued")
            self.assertIn("get_script_import", poll["next_action"])
            self.assertNotIn("review_id", poll)
            self.assertEqual(poll["uploader"]["operator"]["employee_no"], "00128")
            sender.assert_called_once()
        with patch("applications.mcp.services.imports.jobs.dispatch_task") as sender:
            receipt = await handle("start_script_import", request, self.ctx)
            revoked = await handle("start_script_import", {**request, "request_id": "revoked"}, self.ctx)
            self.assertEqual(sender.call_count, 2)
        with patch("applications.mcp.services.imports.jobs.user_store", return_value=self.ctx.store):
            await asyncio.gather(*(execute_job(user.id, receipt["import_id"]) for _ in range(2)))
            replay = await execute_job(user.id, receipt["import_id"])
            self.assertEqual(replay["status"], "finished")
            completed = await handle("get_script_import", {"import_id": receipt["import_id"]}, self.ctx)
            self.assertIn("ENV_REQUIRED", [q["code"] for q in completed["questions"]])
            self.assertEqual(completed["state"], "needs_input")
            self.assertNotIn("review_id", completed)
            self.assertEqual(completed["uploader"], poll["uploader"])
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
        await setup_mysql(self)
        self.directory = Path(tmp.name)
        self.ctx = LocalContext(1)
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
        self.assertEqual(page["uploader"], upload["uploader"])
        with self.assertRaises(ToolError) as denied:
            await handle("get_script_import", {"import_id": result["import_id"]}, LocalContext(2))
        self.assertEqual(denied.exception.code, "NOT_FOUND")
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
            await receive_upload(LocalContext(2), self.session, [("leak.csv", b"x")])
        failed = await handle(
            "start_script_import",
            {"request_id": "bad", "project_id": 1, "file_id": result["main_file_id"]},
            self.ctx,
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["issues"][0]["source_ref"]["line_start"], 1)

    async def test_jmx_environment_matches_and_skips_missing(self) -> None:
        """验证多组导入保留未命中请求且不影响其他组的环境和状态断言。

        :return: 无
        """
        config = {
            "project_id": 1, "env_id": 1, "env_name": "测试", "env_type": "APP",
            "config_name": "订单", "config_mode": "orders", "config_host": "https://example.test",
        }
        self.ctx.configs = [config, {**config, "env_id": 2, "project_id": 2, "env_name": "其他应用"}]
        src = b"""<jmeterTestPlan><hashTree><TestPlan/><hashTree>
        <ThreadGroup enabled="false" testname="disabled"/><hashTree>
        <HTTPSamplerProxy testname="unknown"><stringProp name="HTTPSampler.domain">example.test</stringProp>
        <stringProp name="HTTPSampler.port">8080</stringProp>
        <stringProp name="HTTPSampler.path">/list?page=1</stringProp><stringProp name="HTTPSampler.method">GET</stringProp>
        </HTTPSamplerProxy><hashTree/></hashTree></hashTree>
        <TestPlan/><hashTree><ThreadGroup testname="active"/><hashTree>
        <HTTPSamplerProxy testname="matched"><stringProp name="HTTPSampler.domain">EXAMPLE.test</stringProp>
        <stringProp name="HTTPSampler.protocol">https</stringProp><stringProp name="HTTPSampler.port">443</stringProp>
        <stringProp name="HTTPSampler.path">/orders</stringProp><stringProp name="HTTPSampler.method">GET</stringProp>
        </HTTPSamplerProxy><hashTree>
        <ResponseAssertion><collectionProp name="Asserion.test_strings"><stringProp name="v">201</stringProp></collectionProp>
        <stringProp name="Assertion.test_field">Assertion.response_code</stringProp>
        <intProp name="Assertion.test_type">8</intProp></ResponseAssertion><hashTree/>
        </hashTree></hashTree></hashTree></hashTree></jmeterTestPlan>"""
        upload = await receive_upload(self.ctx, self.session, [("orders.jmx", src)])
        result = await handle("start_script_import", {
            "request_id": "mixed", "project_id": 1, "file_id": upload["main_file_id"],
        }, self.ctx)
        self.assertFalse(result["environment_matches"])
        self.assertNotIn("SAVE_CONFIG_REQUIRED", [i["code"] for i in result["issues"]])
        ask, = [q for q in result["questions"] if q["kind"] == "ENV_SELECTION_REQUIRED"]
        self.assertEqual(len(ask["choices"]), 1)
        selected = await draft_handle("prepare_script", {
            "action": "revise", "draft_id": result["draft_id"], "expected_revision": 1, "request_id": "select",
            "environment_answer": {"question_id": ask["question_id"], "env_id": 1, "config_mode": "orders"},
        }, self.ctx)
        self.assertEqual(selected["environment_matches"][0]["env_name"], "测试")
        draft = await self.ctx.store.get("draft", result["draft_id"])
        self.assertEqual(draft["mode"], "collection")
        disabled, active = draft["scripts"]
        self.assertEqual(result["publication_defaults"]["tags"], {
            s["script_key"]: {"project_id": 1, "name": "Jmeter导入"} for s in (disabled, active)
        })
        self.assertTrue(active["script_key"].endswith("_1"))
        missing, matched = disabled["steps"][0], active["steps"][0]
        self.assertTrue(missing["skipped"])
        self.assertNotIn("env_ref", missing)
        self.assertEqual(missing["request"]["url"], "http://example.test:8080/list")
        self.assertEqual(missing["request"]["query"], {"page": "1"})
        self.assertEqual([a["expected"] for a in missing["assertions"]], [200, 400])
        self.assertFalse(matched["skipped"])
        self.assertEqual(matched["env_ref"]["config_mode"], "orders")
        self.assertEqual(matched["request"]["url"], "/orders")
        self.assertEqual([a["expected"] for a in matched["assertions"]], [200, 400, 201])
        self.assertEqual([q["code"] for q in draft["environment_issues"]], ["ENV_REQUIRED"])
        self.assertEqual(draft["environment_issues"][0]["affected_keys"], [missing["step_key"]])

    async def test_jmx_disabled_loop_preserves_existing_edits(self) -> None:
        """验证补入仅含停用请求的控制器不会改变后续请求的手动修订。

        :return: 无
        """
        from applications.mcp.tests.test_jmeter_import import http

        off = http("停用").replace("<HTTPSamplerProxy ", '<HTTPSamplerProxy enabled="false" ')
        source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
            <LoopController><intProp name="LoopController.loops">2</intProp></LoopController><hashTree>
            {off}</hashTree>{http("甲")}{http("乙")}</hashTree></hashTree></hashTree></jmeterTestPlan>"""
        upload = await receive_upload(self.ctx, self.session, [("loop.jmx", source.encode())])
        req = {"project_id": 1, "file_id": upload["main_file_id"]}
        active = await handle("start_script_import", {**req, "request_id": "active", "enabled_only": True}, self.ctx)
        draft = await self.ctx.store.get("draft", active["draft_id"])
        script, = draft["scripts"]
        script["steps"][1]["request"]["headers"]["X-Example"] = "edited"
        edited = await draft_handle("prepare_script", {
            "action": "revise", "request_id": "edit", "draft_id": active["draft_id"], "expected_revision": 1,
            "edits": [{"op": "put_script", "key": "script/" + script["script_key"], "value": script}],
        }, self.ctx)
        full = await handle("start_script_import", {
            **req, "request_id": "full",
            "target": {"draft_id": active["draft_id"], "expected_revision": edited["revision"]},
        }, self.ctx)
        self.assertEqual(full["target_outcome"], "merged")
        merged = await self.ctx.store.get("draft", full["draft_id"])
        loop, first, second = merged["scripts"][0]["steps"]
        self.assertTrue(loop["skipped"] and loop["children"][0]["skipped"])
        self.assertEqual([first["name"], second["name"]], ["甲", "乙"])
        self.assertNotIn("X-Example", first["request"]["headers"])
        self.assertEqual(second["request"]["headers"]["X-Example"], "edited")

    async def test_jmx_disabled_unrepresentable_method_keeps_sibling(self) -> None:
        """验证停用请求的方法无法写入草稿时保留待补步骤及后续合法请求。

        :return: 无
        """
        from applications.mcp.tests.test_jmeter_import import http

        off = http("停用").replace("<HTTPSamplerProxy ", '<HTTPSamplerProxy enabled="false" ').replace("GET", "TRACE")
        source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
            {off}{http("保留")}</hashTree></hashTree></hashTree></jmeterTestPlan>"""
        upload = await receive_upload(self.ctx, self.session, [("methods.jmx", source.encode())])
        result = await handle("start_script_import", {
            "project_id": 1, "request_id": "methods", "file_id": upload["main_file_id"],
        }, self.ctx)
        self.assertIn("JMX_HTTP_METHOD", {i["code"] for i in result["issues"]})
        draft = await self.ctx.store.get("draft", result["draft_id"])
        disabled, active = draft["scripts"][0]["steps"]
        self.assertTrue(disabled["skipped"])
        self.assertIsNone(disabled.get("request"))
        self.assertEqual((active["name"], active["request"]["method"], active["skipped"]), ("保留", "GET", False))

    async def test_jmx_tcp_only_and_unmatched_targets(self) -> None:
        """验证独立TCP脚本和停用请求在环境不明确时仍保留且不挤占HTTP编号。

        :return: 无
        """
        from applications.mcp.tests.test_jmeter_import import http
        from applications.mcp.tests.test_jmeter_tcp_execution import tcp_sampler

        self.ctx.configs = [
            {"project_id": 1, "env_id": n, "env_name": str(n), "env_type": "APP",
             "config_mode": "orders", "config_name": "订单", "config_host": "127.0.0.1", "config_port": "9000"}
            for n in (1, 2)
        ]
        first = tcp_sampler(9000, "同址", "plain")
        second = tcp_sampler(9001, "停用", "<item>bad</other>").replace('enabled="true"', 'enabled="false"')
        source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree>
          <ThreadGroup testname="TCP"/><hashTree>{first}</hashTree>
          <ThreadGroup testname="混合"/><hashTree>{second}{http("后续")}</hashTree>
          </hashTree></hashTree></jmeterTestPlan>"""
        upload = await receive_upload(self.ctx, self.session, [("tcp.jmx", source.encode())])
        result = await handle("start_script_import", {
            "request_id": "tcp", "project_id": 1, "file_id": upload["main_file_id"],
        }, self.ctx)
        self.assertFalse(result["environment_matches"])
        choice, = [q for q in result["questions"] if q["kind"] == "ENV_SELECTION_REQUIRED"]
        self.assertEqual(choice["protocol"], "tcp")
        self.assertEqual(len(choice["choices"]), 2)
        draft = await self.ctx.store.get("draft", result["draft_id"])
        standalone, mixed = draft["scripts"]
        request, = standalone["steps"]
        off, following = mixed["steps"]
        self.assertEqual(request["kind"], "tcp")
        self.assertFalse(request["skipped"])
        self.assertTrue(off["skipped"])
        self.assertEqual(off["tcp"]["request_text"], "<item>bad</other>")
        self.assertEqual(off["tcp"]["request_args_type"], "raw")
        self.assertTrue(following["step_key"].endswith("_1_step_1"))
        self.assertIn("TCP_XML_REVIEW", [i["code"] for i in result["issues"]])
        self.assertEqual({k for q in result["questions"] for k in q["affected_keys"]},
                         {s["step_key"] for s in (request, off, following)})
        selected = await draft_handle("prepare_script", {
            "action": "revise", "draft_id": result["draft_id"], "expected_revision": 1, "request_id": "choose",
            "environment_answer": {"question_id": choice["question_id"], "env_id": 2, "config_mode": "orders"},
        }, self.ctx)
        self.assertEqual(selected["scripts"][0]["steps"][0]["env_ref"]["env_id"], 2)

    async def test_jmx_ambiguous_loop_and_missing_target(self) -> None:
        """验证同址多配置和缺失配置均保留循环及后续请求。

        :return: 无
        """
        from applications.mcp.tests.test_jmeter_import import http

        self.ctx.configs = [
            {"project_id": 1, "env_id": i, "env_name": name, "env_type": "APP",
             "config_mode": "orders", "config_name": "订单", "config_host": "http://example.test"}
            for i, name in ((1, "测试"), (2, "预发"))
        ]
        source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
            <LoopController><intProp name="LoopController.loops">3</intProp></LoopController>
            <hashTree>{http("歧义")}</hashTree>{http("未命中", "https://example.test/other")}
            </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        files = await receive_upload(self.ctx, self.session, [("loop.jmx", source.encode())])
        result = await handle("start_script_import", {
            "project_id": 1, "request_id": "loop", "file_id": files["main_file_id"],
        }, self.ctx)
        self.assertEqual({q["kind"] for q in result["questions"]}, {"ENV_REQUIRED", "ENV_SELECTION_REQUIRED"})
        self.assertFalse(result["environment_matches"])
        draft = await self.ctx.store.get("draft", result["draft_id"])
        loop, sibling = draft["scripts"][0]["steps"]
        self.assertEqual(loop["loop"]["count"], 3)
        self.assertNotIn("INVALID_LOOP", {item["code"] for item in draft["issues"]})
        for request in (loop["children"][0], sibling):
            self.assertNotIn("env_ref", request)
            self.assertFalse(request["skipped"])
        self.assertEqual([q["affected_keys"] for q in result["questions"]],
                         [[loop["children"][0]["step_key"]], [sibling["step_key"]]])
        active = await handle("start_script_import", {
            "project_id": 1, "request_id": "active", "file_id": files["main_file_id"], "enabled_only": True,
        }, self.ctx)
        self.assertEqual({q["kind"] for q in active["questions"]}, {"ENV_REQUIRED", "ENV_SELECTION_REQUIRED"})

    async def test_python_environment_matches_and_questions(self) -> None:
        """验证Python导入仍会询问缺失的环境并在确认时复查配置。

        :return: 无
        """
        config = {
            "project_id": 1, "env_id": 1, "env_name": "测试", "env_type": "APP",
            "config_name": "订单", "config_mode": "orders", "config_host": "https://example.test",
        }
        self.ctx.configs = [config]
        src = b"""import requests
requests.get('https://example.test/orders', allow_redirects=False)
requests.get('http://example.test:8080/list', allow_redirects=False)
"""
        upload = await receive_upload(self.ctx, self.session, [("orders.py", src)])
        result = await handle("start_script_import", {
            "request_id": "mixed", "project_id": 1, "file_id": upload["main_file_id"],
        }, self.ctx)
        page = await handle("get_script_import", {"import_id": result["import_id"]}, self.ctx)
        question = next(q for q in page["questions"] if q["code"] == "ENV_REQUIRED")
        self.assertEqual(question["origin"], "http://example.test:8080")
        command = {"action": "revise", "draft_id": result["draft_id"]}
        first = next(q for q in result["questions"] if q["kind"] == "ENV_SELECTION_REQUIRED")
        await draft_handle("prepare_script", {
            **command, "request_id": "name", "expected_revision": 1,
            "environment_answer": {"question_id": first["question_id"], "env_name": "测试", "config_name": "订单"},
        }, self.ctx)
        self.ctx.configs.append({
            **config, "env_id": 3, "env_name": "预发", "config_host": "example.test", "config_port": "8080",
        })
        ready = await draft_handle("prepare_script", {
            **command, "request_id": "confirm", "expected_revision": 2,
            "environment_answer": {"question_id": question["question_id"], "env_name": "预发", "config_name": "订单"},
        }, self.ctx)
        steps = ready["scripts"][0]["steps"]
        self.assertEqual([s["env_ref"]["env_id"] for s in steps], [1, 3])
        self.assertEqual([s["request_target"]["url"] for s in steps], ["/orders", "/list"])
        self.assertFalse(any(q["kind"].startswith("ENV_") for q in ready["questions"]))

    async def test_environment_choice_and_relative_target(self) -> None:
        """验证同址多配置和相对路径必须由用户选择。

        :return: 无
        """
        self.ctx.configs = [
            {"project_id": 1, "env_id": i, "env_name": name, "env_type": "APP",
             "config_mode": "orders", "config_name": "订单", "config_host": "https://example.test"}
            for i, name in ((1, "测试"), (2, "预发"))
        ]
        draft = await draft_handle("prepare_script", {
            "project_id": 1, "request_id": "a", "action": "create",
            "scripts": [{"script_key": "order", "name": "订单", "steps": [
                {"step_key": key, "kind": "http", "name": key, "request": {"method": "GET", "url": url}}
                for key, url in (("absolute", "https://example.test/list"), ("relative", "/orders"))
            ]}],
        }, self.ctx)
        questions = [q for q in draft["questions"] if q["kind"] == "ENV_SELECTION_REQUIRED"]
        self.assertEqual(len(questions), 2)
        self.assertEqual(len(questions[0]["choices"]), 2)
        self.assertTrue(all(s["env_ref"] is None for s in draft["scripts"][0]["steps"]))
        selected = await draft_handle("prepare_script", {
            "action": "revise", "request_id": "chosen", "draft_id": draft["draft_id"], "expected_revision": 1,
            "environment_answer": {
                "question_id": questions[0]["question_id"], "env_name": "预发", "config_name": "订单",
            },
        }, self.ctx)
        self.assertEqual(selected["scripts"][0]["steps"][0]["env_ref"]["env_id"], 2)
        self.assertIsNone(selected["scripts"][0]["steps"][1]["env_ref"])

    async def test_jmx_dynamic_host_asks_environment(self) -> None:
        """验证仅导入启用项时未解析的JMeter主机保留请求路径并追问环境。

        :return: 无
        """
        src = b"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
        <HTTPSamplerProxy testname="dynamic"><stringProp name="HTTPSampler.domain">${host}</stringProp>
        <stringProp name="HTTPSampler.path">/orders</stringProp><stringProp name="HTTPSampler.method">GET</stringProp>
        </HTTPSamplerProxy><hashTree/></hashTree></hashTree></hashTree></jmeterTestPlan>"""
        files = await receive_upload(self.ctx, self.session, [("dynamic.jmx", src)])
        result = await handle("start_script_import", {
            "project_id": 1, "request_id": "dynamic", "file_id": files["main_file_id"], "enabled_only": True,
        }, self.ctx)
        self.assertEqual(result["questions"][0]["kind"], "ENV_REQUIRED")
        self.assertFalse(result["environment_matches"])
        draft = await self.ctx.store.get("draft", result["draft_id"])
        self.assertEqual(draft["scripts"][0]["steps"][0]["request"]["url"], "/orders")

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

    async def test_jmx_text_parameters_reach_debug_and_execution(self) -> None:
        """验证导入的JSON文本和混合变量在调试和执行时逐字一致。

        :return: 无
        """
        from applications.mcp.services.drafts.rules import safe_template

        source = b"""<jmeterTestPlan><hashTree><TestPlan>
        <elementProp name="TestPlan.user_defined_variables"><collectionProp name="Arguments.arguments">
        <elementProp elementType="Argument"><stringProp name="Argument.name">shared</stringProp>
        <stringProp name="Argument.value">{  "code" : "${__RandomString(3,0,)}" }</stringProp>
        </elementProp></collectionProp></elementProp></TestPlan><hashTree><ThreadGroup/><hashTree>
        <HTTPSamplerProxy testname="query"><stringProp name="HTTPSampler.domain">example.test</stringProp>
        <stringProp name="HTTPSampler.path">/echo?data={  "code" : "${__RandomString(3,0,)}" }&amp;ref=id-${__Random(1,1)}-${__Random(2,2)}&amp;copy=${shared}&amp;sn=${__time(yyyyMMdd,)}362000${__RandomString(14,1234567890,)}</stringProp>
        <stringProp name="HTTPSampler.method">GET</stringProp>
        </HTTPSamplerProxy><hashTree/></hashTree></hashTree></hashTree></jmeterTestPlan>"""
        upload = await receive_upload(self.ctx, self.session, [("params.jmx", source)])
        result = await handle(
            "start_script_import",
            {"request_id": "params", "project_id": 1, "file_id": upload["main_file_id"]},
            self.ctx,
        )
        draft = await self.ctx.store.get("draft", result["draft_id"])
        script = draft["scripts"][0]
        step = script["steps"][0]
        params = step["request"]["query"]
        self.assertTrue(all(safe_template(value) for value in params.values()))
        self.assertEqual(params["copy"], "${shared}")
        self.assertEqual(params["sn"], "${generate_datetime(fmt=21)}362000${mcp_generate_random_string(length=14)}")
        self.assertTrue(params["ref"].startswith("${mcp_generate_literal_text()}id-"))
        actual = []
        target = FastAPI()

        @target.get("/echo")
        async def echo(request: Request) -> dict:
            """记录测试服务实际收到的查询参数。

            :param request: 本次请求
            :return: 空响应
            """
            actual.append(dict(request.query_params))
            return {}

        endpoint = httpx.ASGITransport(app=target)
        data = dict(
            step_name="query", request_project_id=1, request_method="GET", request_url="http://local.test/echo",
            request_params=[{"key": key, "value": value} for key, value in params.items()],
        )
        variables = [StepVariablesBase(**v) for v in script["session_variables"]]
        with patch(
            "applications.autotest.services.autotest_step_debug_service.httpx.AsyncClient",
            return_value=httpx.AsyncClient(transport=endpoint),
        ):
            await StepDebugService.debug_http(AutoTestHttpDebugRequest(**data, session_variables=variables), services=None)
        native = AutoTestStepTreeUpdateItem(step_type="HTTP请求", step_no=1, **data)
        async with httpx.AsyncClient(transport=endpoint) as client:
            async with StepExecutionContext(1, "query", http_client=client, initial_variables=variables) as ctx:
                executed = await HttpStepExecutor(native, ctx).execute()
        self.assertTrue(executed.success, executed.error)
        expected = {"data": '{  "code" : "000" }', "ref": "id-1-2", "copy": '{  "code" : "000" }'}
        for row in actual:
            self.assertRegex(row.pop("sn"), r"^\d{8}362000\d{14}$")
        self.assertEqual(actual, [expected, expected])

    def test_status_without_headers(self) -> None:
        """核对空响应头能提取状态码且不影响后续普通请求。

        :return: 无
        """
        from applications.autotest.services.autotest_runtime.exchange.extractors import Extractors
        from applications.mcp.runtime.response import ResponseHeaders

        headers = ResponseHeaders.from_response(httpx.Response(204))
        self.assertEqual(headers, {})
        rule = dict(source="response status", expr="$", range_type="SOME", index=None, operation_type="提取")
        self.assertEqual(Extractors.extract_from_source(response_headers=headers, **rule), 204)
        with self.assertRaisesRegex(ValueError, "缺少HTTP响应状态码"):
            Extractors.extract_from_source(response_headers={"status_code": "204"}, **rule)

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
                    response = JSONResponse([{"state": "OK"}], status_code=status)
                    response.headers.append("X-Receipt", "first")
                    response.headers.append("X-Receipt", "second")
                    response.headers["status_code"] = "header-value"
                    return response

                endpoint = httpx.ASGITransport(app=target)
                client = httpx.AsyncClient(transport=endpoint)
                rule = {
                    "name": "状态",
                    "source": "response status",
                    "expr": "$",
                    "operation": "小于",
                    "except_value": 400,
                }
                from applications.mcp.tests.test_jmeter_import import http, preview
                from applications.mcp.tests.test_jmeter_script import REGEX

                # ASGI将响应头字段名转为小写，正则按实际字节区分大小写。
                request, = preview(http("取状态", subtree=REGEX.replace("X-Receipt", "x-receipt"))).scripts[0].steps
                data = dict(
                    extract_variables=[
                        dict(name="code", source="response status", expr="$", scope="SOME"),
                        *request.extract_variables,
                    ],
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
                for results in (debug["extract_results"], executed.extract_variables):
                    self.assertEqual({r["name"]: r["extract_value"] for r in results}, {"code": status, "receipt": "first"})
                for headers in (debug["headers"], executed.response["response_header"]):
                    self.assertIs(type(headers), dict)
                    self.assertEqual(headers["status_code"], "header-value")
                    self.assertEqual(headers["x-receipt"], "first, second")
                    self.assertNotIn("response status", headers)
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

    async def test_csv_special_values_opt_in(self) -> None:
        """验证CSV特殊值仅在显式开启时展开并且切换模式不能复用旧回执。

        :return: 无
        """
        src = b"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup>
        <elementProp name="ThreadGroup.main_controller"><stringProp name="LoopController.loops">4</stringProp></elementProp>
        </ThreadGroup><hashTree><CSVDataSet><stringProp name="filename">codes.csv</stringProp></CSVDataSet><hashTree/>
        <HTTPSamplerProxy><stringProp name="HTTPSampler.domain">fixture.test</stringProp>
        <stringProp name="HTTPSampler.path">/echo?code=${code}&amp;fixed=x</stringProp></HTTPSamplerProxy><hashTree/>
        </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        markers = ["#不发送", "#NULL", "#空字符串", "#单个空格"]
        files = [("case.jmx", src), ("codes.csv", "\n".join(["code", *markers]).encode())]
        upload = await receive_upload(self.ctx, self.session, files)
        req = {"project_id": 1, "file_id": upload["main_file_id"], "dependencies": upload["dependencies"],
               "request_id": "literal"}
        initial = await handle("start_script_import", req, self.ctx)
        draft = await self.ctx.store.get("draft", initial["draft_id"])
        self.assertEqual(draft["scripts"][0]["session_variables"][0]["value"], markers)
        retry = await handle("start_script_import", {**req, "csv_special_values": False}, self.ctx)
        self.assertEqual(initial["draft_id"], retry["draft_id"])
        with self.assertRaises(ToolError) as conflict:
            await handle("start_script_import", {**req, "csv_special_values": True}, self.ctx)
        self.assertEqual(conflict.exception.code, "REQUEST_KEY_REUSED")
        converted = await handle("start_script_import", {
            **req, "request_id": "special", "csv_special_values": True,
        }, self.ctx)
        current = await self.ctx.store.get("draft", converted["draft_id"])
        steps = current["scripts"][0]["steps"]
        self.assertEqual([s["request"]["query"] for s in steps], [
            {"fixed": "x"}, {"code": "", "fixed": "x"}, {"code": "", "fixed": "x"}, {"code": " ", "fixed": "x"},
        ])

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
        marker = self.directory / "marker"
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
