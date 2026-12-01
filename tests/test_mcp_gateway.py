"""使用真实平台路由、隔离数据库及官方传输测试MCP授权与交接。"""

import base64
import hashlib
import re
import secrets
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from tortoise import Tortoise

from applications.autotest.mcp import context
from applications.autotest.mcp.http import create_app
from applications.autotest.mcp.store import user_store
from applications.autotest.models.autotest_project_model import AutoTestProjectModel
from applications.base.schemas.token_schema import JWTPayload
from applications.user.models.user_model import User
from backend_main import app as platform_app
from configure import PROJECT_CONFIG
from core.initializations.permission_contract import bind_route_contracts, validate_route_contracts
from services.password import create_access_token


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        """初始化独立状态库与临时平台账号。

        :return: 无
        """
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.origin = "http://localhost:9060"
        self.enterContext(
            patch.multiple(
                PROJECT_CONFIG,
                MCP_STORE_BACKEND="sqlite",
                MCP_PUBLIC_URL=self.origin,
                MCP_STATE_PATH=str(Path(tmp) / "state.db"),
                MCP_PLATFORM_URL="http://localhost:8518",
                AUTH_SECRET_KEY=secrets.token_hex(48),
            )
        )
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        bind_route_contracts(platform_app)
        validate_route_contracts(platform_app)
        user = await User.create(username="mcp_fixture", password="unused", alias="测试账号", is_superuser=True)
        self.project = await AutoTestProjectModel.create(
            project_name="MCP订单", project_mark="order", created_user=user.username
        )
        self.user = user
        self.platform_token = create_access_token(
            data=JWTPayload(
                user_id=user.id,
                username=user.username,
                is_superuser=True,
                token_version=user.token_version,
                state=0,
                exp=datetime.now(timezone.utc) + timedelta(minutes=30),
            )
        )
        transport = httpx.ASGITransport(app=platform_app)
        self.enterContext(
            patch.object(
                context,
                "httpx",
                SimpleNamespace(
                    RequestError=httpx.RequestError,
                    Timeout=httpx.Timeout,
                    AsyncClient=lambda **kw: httpx.AsyncClient(**kw, transport=transport),
                ),
            )
        )
        self.native = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=transport, base_url="http://localhost:8518", headers={"token": self.platform_token}
            )
        )
        gateway = create_app()
        self.gateway = gateway
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url=self.origin)
        )

    async def authorize(self, family: str, scopes: str) -> str:
        """完成动态注册、用户确认和PKCE授权码兑换。

        :param family: 门面名称
        :param scopes: 请求范围
        :return: 独立于平台令牌的MCP凭证
        """
        callback = "http://127.0.0.1:4381/callback"
        response = await self.client.post(
            "/register",
            json={
                "client_name": "测试 Agent",
                "redirect_uris": [callback],
                "token_endpoint_auth_method": "none",
                "scope": scopes,
            },
        )
        self.assertEqual(response.status_code, 201)
        client_id = response.json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        result = await self.client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": callback,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": scopes,
                "state": "test",
                "resource": self.origin + "/mcp/" + family,
            },
        )
        consent = result.headers["location"]
        form = await self.client.get(consent)
        csrf = re.search(r'name="csrf" value="([^"]+)"', form.text).group(1)
        result = await self.client.post(
            consent, headers={"origin": self.origin}, data={"csrf": csrf, "token": self.platform_token}
        )
        self.assertEqual(result.status_code, 303)
        code = parse_qs(urlsplit(result.headers["location"]).query)["code"][0]
        token_form = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code_verifier": verifier,
            "redirect_uri": callback,
            "code": code,
            "resource": self.origin + "/mcp/" + family,
        }
        token = await self.client.post("/token", data=token_form)
        self.assertEqual(token.status_code, 200)
        self.assertEqual((await self.client.post("/token", data=token_form)).status_code, 400)
        return token.json()["access_token"]

    async def rpc(self, path: str, token: str, method: str, params: dict) -> httpx.Response:
        """发送一次标准的MCP消息。

        :param path: 门面路径
        :param token: 资源令牌
        :param method: JSON-RPC方法
        :param params: 参数
        :return: SDK传输响应
        """
        return await self.client.post(
            path,
            headers={
                "authorization": "Bearer " + token,
                "accept": "application/json, text/event-stream",
                "mcp-protocol-version": "2025-06-18",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )

    async def test_scopes_capture_and_persistent_draft(self) -> None:
        """验证协议握手、路由权限、样例归属及修订幂等。

        :return: 无
        """
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            await self.exercise_gateway()

    async def test_tools_import_and_run_native_order_flow(self) -> None:
        """通过远程工具从附件得到草稿，再发布并按真实返回传递数值订单号。

        :return: 无
        """
        from applications.autotest.models.autotest_case_model import AutoTestCaseModel
        from applications.autotest.models.autotest_env_config_model import (
            AutoTestEnvBindModel,
            AutoTestEnvConfigModel,
        )
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from applications.autotest.models.autotest_step_model import AutoTestStepModel
        from applications.autotest.models.autotest_tag_model import AutoTestTagModel
        import json

        project = self.project.id
        stamp = {"created_user": self.user.username}
        tag = await AutoTestTagModel.create(tag_project=project, tag_name="订单", **stamp)
        enum = await AutoTestEnvModel.create(env_name="隔离测试", **stamp)
        env = await AutoTestEnvBindModel.create(env_enum=enum, project_id=project, env_type="APP", **stamp)
        await AutoTestEnvConfigModel.create(
            env_bind=env,
            config_name="订单",
            config_mode="orders",
            env_type="APP",
            project_id=project,
            config_host="https://fixture.invalid",
            **stamp,
        )
        steps = []
        for name, body in (("create_order", {"sku": "book"}), ("lookup_order", {"orderId": ""})):
            asset = await AutoTestCaseModel.create(
                case_project=project, case_type="公共接口", case_name=name, **stamp
            )
            path = "/" + name
            await AutoTestStepModel.create(
                case_id=asset.id,
                step_no=1,
                step_type="HTTP请求",
                step_name=name,
                request_url=path,
                request_method="POST",
                request_project_id=project,
                request_config_mode="orders",
                **stamp,
            )
            steps.append(
                {
                    "step_key": name,
                    "name": name,
                    "kind": "http",
                    "asset_case_id": asset.id,
                    "env_ref": {"env_id": env.id, "config_mode": "orders"},
                    "request": {"url": path, "method": "POST", "body_kind": "json", "body": body},
                }
            )
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            self.assertEqual((await self.native.post("/yk/base/router/refresh")).json()["code"], "000000")
            tokens = {
                "scripts": await self.authorize(
                    "scripts", "scripts.read scripts.write scripts.execute reports.read"
                ),
                "imports": await self.authorize("imports", "imports.read imports.write"),
            }

            async def call(family: str, name: str, args: dict) -> dict:
                """调用已获授权的MCP工具并检查返回的业务状态。

                :param family: 门面
                :param name: 工具名
                :param args: 入参
                :return: 成功数据
                """
                reply = await self.rpc(
                    "/mcp/" + family, tokens[family], "tools/call", {"name": name, "arguments": args}
                )
                outcome = reply.json()["result"]["structuredContent"]
                self.assertTrue(outcome["ok"], outcome.get("error"))
                return outcome["data"]

            session = await call(
                "imports",
                "prepare_script_upload",
                {"action": "open", "request_id": "session", "project_id": project},
            )
            source = b"import requests\nrequests.get('https://fixture.invalid/orders',allow_redirects=False)\n"
            upload = await call(
                "imports",
                "prepare_script_upload",
                {
                    "action": "upload",
                    "request_id": "file",
                    "upload_session_id": session["upload_session_id"],
                    "files": [{"name": "orders.py", "content_base64": base64.b64encode(source).decode()}],
                },
            )
            imported = await call(
                "imports",
                "start_script_import",
                {"request_id": "convert", "project_id": project, "file_id": upload["main_file_id"]},
            )
            manifest = await call("imports", "get_script_import", {"import_id": imported["import_id"]})
            self.assertEqual(manifest["draft_id"], imported["draft_id"])

            draft = await call(
                "scripts",
                "prepare_script",
                {
                    "action": "create",
                    "request_id": "new",
                    "project_id": project,
                    "scripts": [
                        {
                            "script_key": "order",
                            "name": "真实传值",
                            "case_attr": "正案例",
                            "tag_ids": [tag.id],
                            "steps": steps,
                        }
                    ],
                    "observations": [
                        {
                            "step_key": "create_order",
                            "source": {"kind": "inline", "response": {"status": 200, "body": {"orderId": 12}}},
                        }
                    ],
                },
            )
            proposal = draft["proposals"][0]["proposal_id"]
            draft = await call(
                "scripts",
                "prepare_script",
                {
                    "action": "revise",
                    "request_id": "bind",
                    "draft_id": draft["draft_id"],
                    "expected_revision": draft["revision"],
                    "decisions": [{"proposal_id": proposal, "decision": "accept"}],
                },
            )
            save = {
                "decision": "confirm",
                "request_id": "save",
                "draft_id": draft["draft_id"],
                "expected_revision": draft["revision"],
                "review_id": draft["review_id"],
                "acknowledged_issue_ids": [i["issue_id"] for i in draft["issues"] if i.get("requires_ack")],
            }
            publication = await call("scripts", "save_script", save)
            store = user_store(self.user.id)
            receipt_key = hashlib.sha256(b"save_script/save").hexdigest()
            receipt = await store.get("request", receipt_key)
            await store.put("request", receipt_key, {**receipt, "state": "pending", "began": 0})
            self.assertEqual(await call("scripts", "save_script", save), publication)
            self.assertEqual(await AutoTestCaseModel.filter(case_name="真实传值").count(), 1)
            case_id = publication["cases"][0]["case_id"]
            creator = (await AutoTestCaseModel.get(id=case_id)).created_user
            self.assertEqual(creator.casefold(), self.user.username.casefold())
            self.assertEqual(publication["cases"][0]["created_user"], creator)
            detail = await call("scripts", "get_script_context", {"kind":"case","case_id":case_id})
            self.assertEqual(detail["created_user"], creator)
            plan = await call("scripts", "run_script", {"action": "preview", "target": {"case_id": case_id}})
            original = httpx.AsyncClient.request
            received = []

            async def receive(
                client: httpx.AsyncClient, method: str, url: str, **kwargs: object
            ) -> httpx.Response:
                """仅接管订单夹具的HTTP请求。

                :param client: 当前HTTP客户端
                :param method: 请求方法
                :param url: 请求地址
                :param kwargs: 平台请求字段
                :return: 订单夹具或平台接口响应
                """
                if httpx.URL(url).host != "fixture.invalid":
                    return await original(client, method, url, **kwargs)
                payload = kwargs.get("json")
                if payload is None:
                    payload = json.loads(kwargs["content"])
                received.append(payload)
                response = httpx.Response(200, json={"orderId": 42}, request=httpx.Request(method, url))
                response.elapsed = timedelta(milliseconds=1)
                return response

            submit = {"action": "submit", "request_id": "first-run", "plan_id": plan["plan_id"]}
            with patch.object(httpx.AsyncClient, "request", receive):
                run = await call("scripts", "run_script", submit)
                self.assertEqual(await call("scripts", "run_script", submit), run)
            self.assertEqual(received, [{"sku": "book"}, {"orderId": 42}])
            self.assertEqual(run["status"], "passed")
            report = await call(
                "scripts",
                "inspect_script_report",
                {"selector": {"run_id": run["run_id"]}, "only_failed": False},
            )
            self.assertIn(run["report_codes"][0], str(report))

    async def exercise_gateway(self) -> None:
        """执行位于同一异步任务的SDK会话。

        :return: 无
        """
        public = await self.client.get("/.well-known/oauth-protected-resource/mcp/scripts")
        self.assertEqual(public.json()["resource"].rstrip("/"), self.origin + "/mcp/scripts")
        sync = await self.native.post("/yk/base/router/refresh")
        self.assertEqual(sync.json()["code"], "000000")
        token = await self.authorize("scripts", "scripts.read scripts.write")
        self.assertNotEqual(token, self.platform_token)
        init = await self.rpc(
            "/mcp/scripts",
            token,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        self.assertEqual(init.json()["result"]["serverInfo"]["name"], "ScriptRunner-scripts")
        self.assertEqual((await self.rpc("/mcp/imports", token, "tools/list", {})).status_code, 401)
        self.assertEqual(
            len((await self.rpc("/mcp/scripts", token, "tools/list", {})).json()["result"]["tools"]), 8
        )
        capture = await self.native.post(
            "/yk/autotest/mcp/capture/create",
            json={
                "project_id": self.project.id,
                "response": {"status": 201, "body": {"orderId": "O-42"}, "headers": {"Set-Cookie": "private"}},
            },
        )
        key = capture.json()["data"]["capture_id"]
        stored = await user_store(self.user.id).get("capture", key)
        self.assertEqual(stored["response"]["headers"]["Set-Cookie"], "[已隐藏]")
        self.assertIsNone(await user_store(self.user.id + 1).get("capture", key))
        args = {
            "request_id": "create-test",
            "action": "create",
            "project_id": self.project.id,
            "mode": "single",
            "scripts": [
                {
                    "script_key": "order",
                    "name": "订单",
                    "steps": [{"step_key": "wait", "kind": "wait", "name": "等待", "seconds": 0}],
                }
            ],
        }

        async def prepare(payload: dict) -> dict:
            """提交当前测试的草稿。

            :param payload: 草稿输入
            :return: 结构化响应
            """
            resp = await self.rpc(
                "/mcp/scripts", token, "tools/call", {"name": "prepare_script", "arguments": payload}
            )
            return resp.json()["result"]["structuredContent"]

        first = await prepare(args)
        self.assertTrue(first["ok"], first)
        self.assertEqual(first, await prepare(args))
        reader = await self.authorize("scripts", "scripts.read")
        sample = {"draft_id": first["data"]["draft_id"], "revision": first["data"]["revision"]}
        for purpose, allowed in [("diagnostic", True), ("baseline", False)]:
            check = await self.rpc(
                "/mcp/scripts",
                reader,
                "tools/call",
                {
                    "name": "verify_script_samples",
                    "arguments": {**sample, "purpose": purpose},
                },
            )
            result = check.json()["result"]["structuredContent"]
            self.assertEqual(result["ok"], allowed, result)
            if not allowed:
                self.assertEqual(result["error"]["code"], "FORBIDDEN")
        self.assertEqual((await prepare({**args, "mode": "collection"}))["error"]["code"], "REQUEST_KEY_REUSED")
        denied = await self.rpc(
            "/mcp/scripts",
            token,
            "tools/call",
            {"name": "run_script", "arguments": {"action": "preview", "target": {"case_id": 1}}},
        )
        self.assertEqual(denied.json()["result"]["structuredContent"]["error"]["code"], "FORBIDDEN")
