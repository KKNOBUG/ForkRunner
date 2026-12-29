"""使用真实平台路由、隔离数据库及官方传输测试MCP授权与交接。"""

import asyncio
import base64
import hashlib
import json
import re
import secrets
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.datastructures import Headers
from tortoise import Tortoise

from applications.mcp.tests.mysql_fixture import setup_mysql
from applications.mcp.services import platform_context as context
from applications.mcp.http import _gateway_origin, create_app
from applications.mcp.route_policy import MCP_PATH
from applications.mcp.settings import GATEWAY_ORIGIN, GATEWAY_PORT, LOOPBACK
from applications.mcp.auth.oauth import digest
from applications.mcp.storage.store import user_store
from applications.autotest.models.autotest_project_model import AutoTestProjectModel
from applications.base.schemas.token_schema import JWTPayload
from applications.user.models.user_model import User
from backend_main import app as platform_app
from configure import PROJECT_CONFIG
from core.initializations.permission_contract import bind_route_contracts, validate_route_contracts
from services.password import create_access_token


class GatewayRejectionTest(unittest.IsolatedAsyncioTestCase):
    def test_connection_rejection_reasons(self) -> None:
        """验证连接信息缺失或地址不合规时只记录首个拒绝原因。

        :return: 无
        """
        local = (LOOPBACK, GATEWAY_PORT)
        for server, client, reason in (
            (None, None, "server_missing"),
            ((LOOPBACK, GATEWAY_PORT + 1), None, "port_mismatch"),
            (("::1", GATEWAY_PORT), None, "invalid_server_ipv4"),
            (("0.0.0.0", GATEWAY_PORT), None, "unspecified_server_ip"),
            (("127.0.0.2", GATEWAY_PORT), local, "loopback_origin_mismatch"),
            (local, None, "client_missing"),
            (local, ("192.0.2.2", 12345), "loopback_client_mismatch"),
        ):
            headers = Headers({"host": f"{server[0]}:{server[1]}"}) if server else Headers()
            with self.subTest(reason=reason), self.assertLogs("applications.mcp.http", "WARNING") as logs:
                self.assertIsNone(_gateway_origin({"server": server, "client": client}, headers))
            self.assertEqual(len(logs.output), 1)
            self.assertIn(f"[MCP-403] reason={reason}", logs.output[0])

    async def test_rejection_logs_exclude_request_secrets(self) -> None:
        """验证拒绝响应保持为空且日志不含请求凭据或上传标识。

        :return: 无
        """
        marker = secrets.token_hex(16)
        host = f"192.0.2.10:{GATEWAY_PORT}"
        transport = httpx.ASGITransport(app=create_app(), client=("172.18.0.5", 50100))
        async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as client:
            for path, headers, reason in (
                (MCP_PATH, [], "host_missing"),
                (MCP_PATH, [("host", marker)], "host_mismatch"),
                (MCP_PATH, [("host", host), ("host", marker)], "host_duplicate"),
                (MCP_PATH, [("origin", marker)], "origin_mismatch"),
                (MCP_PATH, [("origin", f"http://{host}"), ("origin", marker)], "origin_duplicate"),
                (f"/consent/{marker}", [], "remote_path_forbidden"),
                (f"/zsj/autotest/mcp/upload/{marker}", [], "upload_origin_missing"),
            ):
                request = client.build_request("POST", path, headers=headers, params={"token": marker}, content=marker)
                request.headers["authorization"] = f"Bearer {marker}"
                request.headers["cookie"] = f"session={marker}"
                if reason == "host_missing":
                    del request.headers["host"]
                with self.subTest(reason=reason), self.assertLogs("applications.mcp.http", "WARNING") as logs:
                    response = await client.send(request)
                self.assertEqual((response.status_code, response.content), (403, b""))
                self.assertEqual(response.headers["x-mcp-error"], "ORIGIN_REJECTED")
                self.assertEqual(len(logs.output), 1)
                self.assertIn(f"[MCP-403] reason={reason}", logs.output[0])
                self.assertNotIn(marker, logs.output[0])
            with self.assertNoLogs("applications.mcp.http", "WARNING"):
                self.assertEqual((await client.post(MCP_PATH, json={})).status_code, 401)


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        """初始化独立状态库与临时平台账号。

        :return: 无
        """
        self.origin = GATEWAY_ORIGIN
        self.enterContext(patch.object(PROJECT_CONFIG, "AUTH_SECRET_KEY", secrets.token_hex(48)))
        await setup_mysql(self)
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

    async def setup_whitelist(self) -> None:
        """建立独立于管理员的白名单账号并同步业务权限。

        :return: 无
        """
        from applications.base.models.role_model import Role
        from applications.department.models.dept_model import Department
        from enums import BuiltinRoleCode, DataScopeEnum

        await Role.create(code=BuiltinRoleCode.USER.value, name="普通用户", select_scope=DataScopeEnum.ALL)
        dept = await Department.create(code="MCP_TEST", name="测试部门")
        self.assertEqual(validate_route_contracts(platform_app), [])
        refreshed = await self.native.post("/yk/base/router/refresh")
        self.assertEqual(refreshed.json()["code"], "000000")
        created = await self.native.post("/user/accept/create", json={
            "username": "mcp_api", "alias": "集成账号", "dept_id": dept.id, "expire_policy": "永久有效",
        })
        self.assertEqual(created.json()["code"], "000000")
        data = created.json()["data"]
        self.assertIsNone(data["expire_time"])
        self.user = await User.get(id=data["user_id"])
        self.whitelist_token = data["access_token"]

    async def authorize(self, scopes: str) -> str:
        """完成动态注册、用户确认和PKCE授权码兑换。

        :param scopes: 请求范围
        :return: 独立于平台令牌的MCP凭证
        """
        _, tokens = await self.exchange_credentials(scopes)
        return tokens["access_token"]

    async def exchange_credentials(self, scopes: str, *, dify: bool = False) -> tuple[str, dict]:
        """通过真实授权表单和PKCE完成首次授权。

        :param scopes: 请求范围
        :param dify: 使用Dify回调且不提供资源参数
        :return: 客户端标识和授权结果
        """
        callback = "http://127.0.0.1:4381/callback"
        resource = {"resource": self.origin + MCP_PATH}
        if dify:
            callback = "http://127.0.0.1:4381/console/api/mcp/oauth/callback"
            resource = {}
        response = await self.client.post(
            "/register",
            json={
                "client_name": "Dify" if dify else "测试 Agent",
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
                **resource,
            },
        )
        consent = result.headers["location"]
        form = await self.client.get(consent)
        self.assertIn('<div class="service">ScriptRunner</div>', form.text)
        self.assertIn(f'<code>{self.origin}{MCP_PATH}</code>', form.text)
        self.assertNotIn('name="username"', form.text)
        self.assertNotIn('name="password"', form.text)
        self.assertIn('name="token"', form.text)
        self.assertIn("授权有效期跟随平台白名单令牌，可永久有效", form.text)
        nonce = re.search(r'<style nonce="([^"]+)"', form.text).group(1)
        self.assertIn(f"style-src 'nonce-{nonce}'", form.headers["content-security-policy"])
        if dify:
            csrf = re.search(r'name="csrf" value="([^"]+)"', form.text).group(1)
            for headers, value, reason in (
                ({"origin": self.origin, "cookie": ""}, csrf, "consent_csrf_cookie_missing"),
                ({"origin": self.origin}, "", "consent_csrf_mismatch"),
                ({}, csrf, "consent_origin_mismatch"),
            ):
                with self.assertLogs("applications.mcp.auth.oauth", "WARNING") as logs:
                    denied = await self.client.post(consent, headers=headers, data={"token": "invalid", "csrf": value})
                self.assertEqual((denied.status_code, denied.text), (403, "授权请求来源无效"))
                self.assertEqual([row.getMessage() for row in logs.records], [f"[MCP-403] reason={reason}"])
            for invalid in ({"username": "somebody", "password": "unused"}, {"token": self.platform_token},
                            {"token": "invalid"}, {"token": ""}):
                csrf = re.search(r'name="csrf" value="([^"]+)"', form.text).group(1)
                form = await self.client.post(consent, headers={"origin": self.origin}, data={"csrf": csrf, **invalid})
                self.assertEqual(form.status_code, 401)
                self.assertNotIn(self.platform_token, form.text)
                self.assertIn("授权失败", form.text)
        csrf = re.search(r'name="csrf" value="([^"]+)"', form.text).group(1)
        result = await self.client.post(
            consent, headers={"origin": self.origin}, data={"csrf": csrf, "token": self.whitelist_token}
        )
        self.assertEqual(result.status_code, 303)
        self.assertNotIn(self.whitelist_token, result.headers["location"])
        callback_params = parse_qs(urlsplit(result.headers["location"]).query)
        self.assertEqual(callback_params["state"], ["test"])
        code = callback_params["code"][0]
        token_form = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code_verifier": verifier,
            "redirect_uri": callback,
            "code": code,
            **resource,
        }
        if dify:
            wrong_target = await self.client.post("/token", data={**token_form, "resource": self.origin + "/other"})
            self.assertEqual(wrong_target.json()["error"], "invalid_target")
            wrong = await self.client.post("/token", data={**token_form, "code_verifier": secrets.token_urlsafe(48)})
            self.assertEqual(wrong.json()["error"], "invalid_grant")
        token = await self.client.post("/token", data=token_form)
        self.assertEqual(token.status_code, 200)
        self.assertNotIn(self.whitelist_token, token.text)
        self.assertEqual((await self.client.post("/token", data=token_form)).status_code, 400)
        return client_id, token.json()

    async def refresh_form(self, scopes: str) -> dict:
        """通过白名单令牌获取可续期委托。

        :param scopes: 需要的权限
        :return: 刷新请求表单
        """
        await self.setup_whitelist()
        client_id, tokens = await self.exchange_credentials(scopes)
        self.assertEqual(tokens["expires_in"], 1800)
        self.assertNotIn(self.whitelist_token, str(await user_store(0).list("oauth_refresh")))
        return {"client_id": client_id, "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}

    async def test_zsj_permissions(self) -> None:
        """在隔离库重复执行权限脚本并用普通账号与白名单令牌调用新接口。

        :return: 无
        """
        from pathlib import Path
        from tortoise import connections
        from applications.base.models.role_model import Role
        from applications.base.models.router_model import Router
        from applications.mcp.gateway.dispatch import dispatch

        await self.setup_whitelist()
        regular = await User.create(username="mcp_regular", password="unused", alias="普通账号")
        role = await Role.get(code="Users")
        await regular.roles.add(role)
        token = create_access_token(data=JWTPayload(
            user_id=regular.id, username=regular.username, is_superuser=False, state=0,
            token_version=regular.token_version, exp=datetime.now(timezone.utc) + timedelta(minutes=10),
        ))
        expected = {r.path for r in platform_app.routes if r.path.startswith("/zsj/") and "POST" in r.methods}
        self.assertEqual(len(expected), 13)
        self.assertEqual(MCP_PATH, "/zsj/autotest/mcp/")
        self.assertTrue(all(path.startswith(MCP_PATH) for path in expected))
        self.assertEqual(set(await role.routers.filter(path__startswith="/zsj/").values_list("path", flat=True)), expected)
        await Router.filter(path__startswith="/zsj/").delete()
        custom = await Role.create(code="McpTest", name="迁移测试")
        await Router.bulk_create([
            Router(method="POST", path=path, summary="导入历史测试", tags="自动化测试:用例")
            for path in ("/yk/autotest/case/import_jmeter_preview", "/zsj/autotest/case/import_jmeter_preview",
                         "/zsj/autotest/mcp_runtime/run_validate")
        ])
        await custom.routers.add(*await Router.filter(summary="导入历史测试"))
        sql = (Path(__file__).resolve().parents[1] / "scripts/mcp_permissions.sql").read_text()
        db = connections.get("default")
        await db.execute_script(sql)
        await db.execute_script(sql)
        migrated = await custom.routers.filter(path__startswith=MCP_PATH).values_list("path", flat=True)
        self.assertCountEqual(migrated, [MCP_PATH + "case/import_jmeter_preview", MCP_PATH + "runtime/run_validate"])
        for credential in (token, self.whitelist_token):
            async with context.platform_context(credential) as ctx:
                self.assertEqual({p[4:] for p in ctx.routes if p.startswith("post/zsj/")}, expected)
                saved = await dispatch("prepare_script", {
                    "request_id": "zsj", "project_id": self.project.id,
                    "scripts": [{"script_key": "draft", "name": "检查授权", "steps": [
                        {"step_key": "calc", "kind": "python", "name": "计算", "python_expression": "{'value': 1+1}"}
                    ]}],
                }, ctx)
                self.assertEqual(saved["state"], "published")
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            reply = await self.rpc(MCP_PATH, token, "tools/call", {
                "name": "prepare_script", "arguments": {
                    "request_id": "bearer", "project_id": self.project.id, "draft_only": True,
                    "scripts": [{"script_key": "test", "name": "普通账号建稿", "steps": [
                        {"step_key": "value", "name": "计算", "kind": "python", "python_expression": "{'x': 42}"}
                    ]}],
                },
            })
            self.assertTrue(reply.json()["result"]["structuredContent"]["ok"])
            denied = await self.rpc(MCP_PATH, token, "tools/call", {"name": "run_script", "arguments": {}})
            self.assertEqual(denied.json()["result"]["structuredContent"]["error"]["code"], "FORBIDDEN")
            await regular.roles.clear()
            self.assertEqual((await self.rpc(MCP_PATH, token, "tools/list", {})).status_code, 401)
        await self.user.roles.clear()
        await db.execute_script(sql)
        await db.execute_script(sql)
        async with context.platform_context(self.whitelist_token) as ctx:
            self.assertEqual({p[4:] for p in ctx.routes if p.startswith("post/zsj/")},
                             {path for path in expected if "/mcp/runtime/" not in path})
        self.assertEqual((await self.native.post("/yk/base/router/refresh")).json()["code"], "000000")
        self.assertEqual(validate_route_contracts(platform_app), [])

    async def test_python_database_draft(self) -> None:
        """核对自然语言生成的查询与代码经过平台发布后仍可回读。

        :return: 无
        """
        from applications.mcp.errors import ToolError
        from applications.mcp.gateway.dispatch import dispatch
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
        from applications.mcp.tests.test_jmeter_jdbc import CONFIG

        await self.native.post("/yk/base/router/refresh")
        project = self.project.id
        env = await AutoTestEnvModel.create(env_name="dev")
        binding = await AutoTestEnvBindModel.create(env_enum=env, project_id=project, env_type="DB", created_user=self.user.username)
        row = {k: v for k, v in CONFIG.items() if k not in {"project_id", "project_name", "env_name", "env_id", "config_id"}}
        cfg = await AutoTestEnvConfigModel.create(env_bind=binding, project_id=project, created_user=self.user.username, **row)
        async with context.platform_context(self.platform_token) as ctx:
            directory = await dispatch("get_script_context", {"kind": "configs", "config_type": "DB", "project_id": project}, ctx)
            self.assertEqual(directory["items"][0]["env_id"], binding.id)
            self.assertNotIn("config_host", str(directory))
            steps = [
                {"step_key": "init", "name": "初始化", "kind": "python", "python_expression": "{'orderId': '42'}"},
                {"step_key": "read", "name": "读取订单", "kind": "database",
                 "database": {"sql": "SELECT '${orderId}'", "columns": ["receipt"], "config_name": "orders"}},
                {"step_key": "calc", "name": "计算", "kind": "python",
                 "python_expression": "{'total': int(session_variables.get('receipt_1')) + 1}"},
            ]
            args = {"request_id": "python-db", "project_id": project, "env_name": "dev",
                    "scripts": [{"script_key": "order", "name": "订单计算", "steps": steps}]}
            saved = await dispatch("prepare_script", args, ctx)
            self.assertEqual(saved["state"], "published", saved.get("issues"))
            tree = await ctx.api("GET", "/yk/autotest/step/tree", params={"case_id": saved["cases"][0]["case_id"]})
            self.assertIn("def run()", tree[0]["code"])
            self.assertEqual(tree[1]["database_operates"][0]["config_id"], cfg.id)
            self.assertIn("receipt_1", tree[2]["code"])
            await self.execute_query_draft(saved["cases"][0]["case_id"], tree, binding.id)
            for invalid in (dict(steps[0], python_expression="{'x': open('file')}"),
                            dict(steps[1], database={"columns": ["x"], "sql": "DELETE FROM orders"}),
                            dict(steps[0], jmeter={"code": "pass"})):
                with self.assertRaises(ToolError) as caught:
                    await dispatch("prepare_script", {**args, "scripts": [dict(args["scripts"][0], steps=[invalid])]}, ctx)
                self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")

    async def execute_query_draft(self, case_id: int, tree: list[dict], env_id: int) -> None:
        """用隔离库和平台原生执行器核对发布步骤的参数传递。

        :param case_id: 已发布的用例主键
        :param tree: 平台回读的步骤
        :param env_id: 数据库绑定主键
        :return: 无
        """
        import os
        from unittest.mock import AsyncMock
        import aiomysql
        from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
        from applications.autotest.services.autotest_step_engine import (
            DataBaseStepExecutor, PythonStepExecutor, StepExecutionContext,
        )

        steps = [AutoTestStepTreeUpdateItem.model_validate(node) for node in tree]
        refs = {f"{steps[1].step_id}_@@0": {"env_id": env_id, "config_type": "DB", "config_mode": "orders"}}
        runtime = StepExecutionContext(case_id, "test", steps_execute_config=refs)
        await runtime.preload_execute_configs()
        pool = await aiomysql.create_pool(unix_socket=os.environ["MCP_TEST_MYSQL_SOCKET"], user="root", minsize=1)
        self.addAsyncCleanup(pool.wait_closed)
        self.addCleanup(pool.close)
        with patch("applications.autotest.services.autotest_step_engine.get_app_database_pool") as manager:
            manager.return_value.get_or_create_pool_by_mode = AsyncMock(return_value=pool)
            for executor, step in zip((PythonStepExecutor, DataBaseStepExecutor, PythonStepExecutor), steps):
                result = await executor(step, runtime).execute()
                self.assertTrue(result.success, result.error)
        self.assertEqual(runtime.get_variable("total"), 43)

    async def test_whitelist_token(self) -> None:
        """核验平台白名单令牌的权限、有效期和后台委托。

        :return: 无
        """
        from applications.mcp.errors import ToolError
        from applications.mcp.services.imports.actor import worker_context
        from applications.mcp.auth.schedule_grants import schedule_grant_valid
        from applications.base.models.role_model import Role
        from applications.user.models.accept_user_model import AcceptUser

        await self.setup_whitelist()
        owner = self.user.id
        token = self.whitelist_token
        personal = await self.native.post("/user/get_userinfo", headers={"token": token})
        self.assertEqual(personal.json()["code"], "400403")
        async with context.platform_context(token) as ctx:
            self.assertEqual(ctx.user_id, owner)
            self.assertEqual(ctx.used_routes, set())
            await ctx.require_route("GET", "/yk/autotest/project/get")
            with self.assertRaises(ToolError):
                await ctx.require_route("POST", "/user/accept/create")
            delegation = {**ctx.delegated, "owner": owner, "scope": "tasks.schedule"}
            actor = {
                "kind": ctx.delegated["kind"], "owner": owner, "grant_key": ctx.delegated["key"],
                "token_version": ctx.token_version,
            }
        self.assertEqual(delegation["kind"], "whitelist")
        self.assertNotIn(token, json.dumps(delegation))
        self.assertTrue(await schedule_grant_valid(delegation, owner))
        await worker_context(owner, actor, user_store(owner), self.project.id)
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            self.assertEqual((await self.rpc(MCP_PATH, self.platform_token, "tools/list", {})).status_code, 401)
            self.assertEqual((await self.rpc(MCP_PATH, token + "x", "tools/list", {})).status_code, 401)
            response = await self.rpc(MCP_PATH, token, "tools/call", {
                "name": "get_script_context", "arguments": {"kind": "projects", "query": "order"},
            })
            result = response.json()["result"]["structuredContent"]
            self.assertTrue(result["ok"], result.get("error"))
            self.assertEqual(result["data"]["items"][0]["project_id"], self.project.id)
            restricted = await Role.create(code="MCP_LIMITED", name="无项目访问权限")
            removed = await self.native.post("/user/accept/update", json={"user_id": owner, "role_ids": [restricted.id]})
            self.assertEqual(removed.json()["code"], "000000")
            denied = await self.rpc(MCP_PATH, token, "tools/call", {
                "name": "get_script_context", "arguments": {"kind": "projects", "query": "order"},
            })
            self.assertEqual(denied.json()["result"]["structuredContent"]["error"]["code"], "FORBIDDEN")
            await AcceptUser.filter(user_id=owner).update(expire_time=datetime.now(timezone.utc) - timedelta(days=1))
            self.assertEqual((await self.rpc(MCP_PATH, token, "tools/list", {})).status_code, 401)
            self.assertFalse(await schedule_grant_valid(delegation, owner))
            with self.assertRaises(ToolError):
                await worker_context(owner, actor, user_store(owner), self.project.id)
            renewal = await self.native.post("/user/accept/token_renew", json={"user_id": owner})
            self.assertEqual(renewal.json()["code"], "000000")
            self.assertEqual((await self.rpc(MCP_PATH, token, "tools/list", {})).status_code, 200)
            self.assertTrue(await schedule_grant_valid(delegation, owner))
            revoked = await self.native.post("/user/accept/token_revoke", json={"user_id": owner})
            self.assertEqual(revoked.json()["code"], "000000")
            self.assertEqual((await self.rpc(MCP_PATH, token, "tools/list", {})).status_code, 401)
            reissue = await self.native.post("/user/accept/token_renew", json={"user_id": owner})
            replacement = reissue.json()["data"]["access_token"]
            self.assertEqual((await self.rpc(MCP_PATH, replacement, "tools/list", {})).status_code, 200)
            self.assertFalse(await schedule_grant_valid(delegation, owner))
            with self.assertRaises(ToolError):
                await worker_context(owner, actor, user_store(owner), self.project.id)
            disabled = await self.native.post("/user/accept/update", json={"user_id": owner, "state": 1})
            self.assertEqual(disabled.json()["code"], "000000")
            self.assertEqual((await self.rpc(MCP_PATH, replacement, "tools/list", {})).status_code, 401)

    async def test_dify_whitelist_delegation(self) -> None:
        """验证Dify授权与直接访问共用白名单撤销和补发规则。

        :return: 无
        """
        from applications.mcp.errors import ToolError
        from applications.mcp.services.imports.actor import worker_context
        from applications.mcp.auth.schedule_grants import schedule_grant_valid

        await self.setup_whitelist()
        client, tokens = await self.exchange_credentials("scripts.read imports.write tasks.schedule", dify=True)
        refresh = {"client_id": client, "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
        store = user_store(0)
        record = await store.get("oauth_access", digest(tokens["access_token"]))
        self.assertNotIn(self.whitelist_token, str(record))
        self.assertEqual(record["whitelist_digest"], digest(self.whitelist_token))
        owner = self.user.id
        key = record["binding_key"]
        delegation = {"kind": "oauth", "key": key, "scope": "tasks.schedule"}
        actor = {"kind": "oauth", "owner": owner, "grant_key": key, "token_version": self.user.token_version}
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            for credential in (self.whitelist_token, tokens["access_token"]):
                response = await self.rpc(MCP_PATH, credential, "tools/call", {
                    "name": "get_script_context", "arguments": {"kind": "projects", "query": "order"},
                })
                self.assertTrue(response.json()["result"]["structuredContent"]["ok"])
            renewal = await self.native.post("/user/accept/token_renew", json={"user_id": owner})
            self.assertEqual(renewal.json()["code"], "000000")
            rotated = (await self.client.post("/token", data=refresh)).json()
            refresh["refresh_token"] = rotated["refresh_token"]
            access = rotated["access_token"]
            self.assertTrue(await schedule_grant_valid(delegation, owner))
            await worker_context(owner, actor, user_store(owner), self.project.id)
            self.assertEqual((await self.rpc(MCP_PATH, access, "tools/list", {})).status_code, 200)
            await self.native.post("/user/accept/token_revoke", json={"user_id": owner})
            self.assertEqual((await self.rpc(MCP_PATH, access, "tools/list", {})).status_code, 401)
            await self.native.post("/user/accept/token_renew", json={"user_id": owner})
            self.assertEqual((await self.rpc(MCP_PATH, access, "tools/list", {})).status_code, 401)
            self.assertEqual((await self.client.post("/token", data=refresh)).json()["error"], "invalid_grant")
            self.assertFalse(await schedule_grant_valid(delegation, owner))
            with self.assertRaises(ToolError):
                await worker_context(owner, actor, user_store(owner), self.project.id)

    async def test_remote_bearer_access(self) -> None:
        """验证其他机器使用白名单令牌访问工具以及本机授权边界。

        :return: 无
        """
        await self.setup_whitelist()
        oauth = await self.authorize("scripts.read")
        remote = f"http://192.0.2.10:{GATEWAY_PORT}"
        transport = httpx.ASGITransport(app=self.gateway, client=("192.0.2.25", 50100))
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            async with httpx.AsyncClient(transport=transport, base_url=remote) as client:
                denied = await client.post(MCP_PATH, json={})
                self.assertEqual(denied.status_code, 401)
                self.assertEqual(denied.headers["www-authenticate"], "Bearer")
                for token in (self.platform_token, oauth, self.whitelist_token + "x"):
                    denied = await client.post(MCP_PATH, headers={"authorization": "Bearer " + token}, json={})
                    self.assertEqual(denied.status_code, 401)
                self.assertEqual((await client.post("/register", json={})).status_code, 403)
                self.assertEqual((await client.get(self.origin + "/authorize")).status_code, 403)
                for headers in (
                    {"host": f"example.org:{GATEWAY_PORT}"}, {"host": f"{LOOPBACK}:{GATEWAY_PORT}"},
                    {"origin": "https://other.test"},
                    [("origin", remote), ("origin", "https://other.test")],
                ):
                    denied = await client.post(MCP_PATH, headers=headers, json={})
                    self.assertEqual(denied.status_code, 403)
                client.headers.update({
                    "authorization": "Bearer " + self.whitelist_token,
                    "accept": "application/json, text/event-stream",
                    "origin": remote,
                    "x-forwarded-host": "other.test",
                })
                message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
                listed = await client.post(MCP_PATH, json=message)
                self.assertEqual(len(listed.json()["result"]["tools"]), 11)
                query = {"name": "get_script_context", "arguments": {"kind": "projects", "query": "order"}}
                reply = await client.post(MCP_PATH, json={**message, "method": "tools/call", "params": query})
                result = reply.json()["result"]["structuredContent"]
                self.assertEqual(result["data"]["items"][0]["project_id"], self.project.id)
                await self.native.post("/user/accept/token_revoke", json={"user_id": self.user.id})
                self.assertEqual((await client.post(MCP_PATH, json=message)).status_code, 401)

    async def test_platform_cors_and_proxy_upload(self) -> None:
        """通过平台跨域配置验证代理请求和工具上传的存储位置。

        :return: 无
        """
        from tortoise import connections
        from applications.mcp.storage.store import TABLE

        await self.setup_whitelist()
        site = "http://runner.test:8080"
        with patch.multiple(
            PROJECT_CONFIG, CORS_ORIGINS=[site], CORS_ALLOW_HEADERS=["Authorization", "Content-Type"],
            CORS_ALLOW_CREDENTIALS=True, CORS_ALLOW_METHODS=["POST"], CORS_EXPOSE_METHODS=["X-Trace"],
            CORS_MAX_AGE=123,
        ):
            app = create_app()
        transport = httpx.ASGITransport(app=app, client=("192.0.2.25", 50100))
        async with app.app.router.lifespan_context(app.app), httpx.AsyncClient(
            transport=transport, base_url=f"http://192.0.2.10:{GATEWAY_PORT}",
        ) as client:
            cors = {"origin": site, "host": urlsplit(site).netloc}
            preflight = await client.options(MCP_PATH, headers={
                **cors, "access-control-request-method": "POST", "access-control-request-headers": "authorization",
            })
            self.assertEqual(preflight.status_code, 200)
            self.assertEqual(preflight.headers["access-control-allow-origin"], site)
            self.assertEqual(preflight.headers["access-control-max-age"], "123")
            self.assertEqual(preflight.headers["access-control-allow-methods"], "POST")
            self.assertIn("Authorization", preflight.headers["access-control-allow-headers"])
            self.assertEqual(preflight.headers["access-control-allow-credentials"], "true")
            self.assertEqual((await client.post(MCP_PATH, headers=cors, json={})).status_code, 401)
            self.assertEqual((await client.post("/register", headers=cors, json={})).status_code, 403)
            self.assertEqual((await client.post(MCP_PATH, headers={**cors, "origin": "http://other.test"})).status_code, 403)
            client.headers.update({"authorization": "Bearer " + self.whitelist_token,
                                   "accept": "application/json, text/event-stream"})
            rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
            args = {"action": "open", "project_id": self.project.id, "request_id": "proxy-open"}
            opened = await client.post(MCP_PATH, headers=cors, json={
                **rpc, "params": {"name": "prepare_script_upload", "arguments": args},
            })
            self.assertEqual(opened.headers["access-control-expose-headers"], "X-Trace")
            session = opened.json()["result"]["structuredContent"]["data"]["upload_session_id"]
            content = base64.b64encode(b"<jmeterTestPlan/>").decode()
            # 模拟Dify服务端经上游IP直连，不依赖浏览器上传地址或Origin。
            upload = await client.post(MCP_PATH, json={**rpc, "params": {
                "name": "prepare_script_upload", "arguments": {
                    "action": "upload", "request_id": "proxy-file", "upload_session_id": session,
                    "files": [{"name": "orders.jmx", "content_base64": content}],
                },
            }})
            self.assertTrue(upload.json()["result"]["structuredContent"]["ok"])
            record, = await connections.get("default").execute_query_dict(
                f"SELECT payload, expiry FROM {TABLE} WHERE owner=%s AND kind='upload' AND record_key=%s",
                [self.user.id, session],
            )
            self.assertEqual(json.loads(record["payload"])["files"][0]["content_base64"], content)
            self.assertAlmostEqual(record["expiry"] - time.time(), 1800, delta=30)

    async def test_remote_upload_and_local_retry(self) -> None:
        """验证上传会话跨网卡重试时使用当前入口且拒绝非白名单上传。

        :return: 无
        """
        await self.setup_whitelist()
        remote = f"http://192.0.2.10:{GATEWAY_PORT}"
        token = self.whitelist_token
        params = {
            "name": "prepare_script_upload",
            "arguments": {"action": "open", "project_id": self.project.id, "request_id": "remote-upload"},
        }
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            first = await self.rpc(MCP_PATH, token, "tools/call", params)
            local = first.json()["result"]["structuredContent"]["data"]
            retry = await self.rpc(remote + MCP_PATH, token, "tools/call", params)
            data = retry.json()["result"]["structuredContent"]["data"]
            self.assertEqual(local["upload_session_id"], data["upload_session_id"])
            url = data["upload_page_url"]
            self.assertEqual(url, remote + "/zsj/autotest/mcp/upload/" + data["upload_session_id"])
            files = {"file": ("orders.py", b"import requests")}
            headers = {"origin": remote}
            denied = await self.client.post(url, headers=headers, data={"token": self.platform_token}, files=files)
            self.assertEqual(denied.json()["error"]["code"], "UNAUTHENTICATED")
            uploaded = await self.client.post(url, headers=headers, data={"token": token}, files=files)
            self.assertEqual(uploaded.json()["data"]["upload_page_url"], url)

    async def test_local_gateway_without_registered_callbacks(self) -> None:
        """验证默认本机地址和空回调名单的客户端注册范围。

        :return: 无
        """
        gateway = create_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url=self.origin) as client:
            metadata = {"client_name": "local", "token_endpoint_auth_method": "none"}
            local = await client.post("/register", json={**metadata, "redirect_uris": ["http://127.0.0.1:4000/cb"]})
            self.assertEqual(local.status_code, 201)
            remote = await client.post("/register", json={**metadata, "redirect_uris": ["https://example.org/cb"]})
            self.assertEqual(remote.json()["error"], "invalid_redirect_uri")
            rejected = await client.get("/.well-known/oauth-protected-resource" + MCP_PATH, headers={"Host": "example.org"})
            self.assertEqual(rejected.status_code, 403)
        with patch.object(PROJECT_CONFIG, "SERVER_PORT", 9011):
            async with context.platform_context(self.platform_token) as ctx:
                self.assertEqual(str(ctx.client.base_url), "http://127.0.0.1:9011")
                self.assertEqual(ctx.upload_url("ticket"), self.origin + "/zsj/autotest/mcp/upload/ticket")

    async def test_dify_resource_and_callback(self) -> None:
        """校验Dify省略资源时仍须使用允许的回调，且不能指定其他资源。

        :return: 无
        """
        callback = "http://127.0.0.1:4381/console/api/mcp/oauth/callback"
        metadata = {"client_name": "Dify", "token_endpoint_auth_method": "none"}
        denied = await self.client.post("/register", json={
            **metadata, "redirect_uris": ["https://dify.example.org/console/api/mcp/oauth/callback"],
        })
        self.assertEqual(denied.json()["error"], "invalid_redirect_uri")
        other = "http://localhost:4381/callback"
        registered = await self.client.post("/register", json={**metadata, "redirect_uris": [callback, other]})
        params = {
            "response_type": "code", "client_id": registered.json()["client_id"],
            "code_challenge_method": "S256", "code_challenge": secrets.token_urlsafe(32),
        }
        wrong = await self.client.get("/authorize", params={
            **params, "redirect_uri": callback, "resource": self.origin + "/other",
        })
        self.assertEqual(parse_qs(urlsplit(wrong.headers["location"]).query)["error"], ["invalid_request"])
        missing = await self.client.get("/authorize", params={**params, "redirect_uri": other})
        self.assertEqual(parse_qs(urlsplit(missing.headers["location"]).query)["error"], ["invalid_request"])

    async def test_retired_credentials(self) -> None:
        """拒绝原集成令牌和无白名单绑定的历史OAuth凭据。

        :return: 无
        """
        from applications.mcp.errors import ToolError
        from applications.mcp.services.imports.actor import worker_context
        from applications.mcp.auth.schedule_grants import schedule_grant_valid

        store = user_store(0)
        old = secrets.token_urlsafe(32)
        await store.put("oauth_access", digest(old), {"resource": self.origin + MCP_PATH, "credential": "legacy"})
        for token in ("sr_mcp_" + secrets.token_urlsafe(32), old):
            self.assertEqual((await self.rpc(MCP_PATH, token, "tools/list", {})).status_code, 401)
        self.assertFalse(await schedule_grant_valid({"kind": "integration", "key": "legacy"}, self.user.id))
        actor = {"owner": self.user.id, "kind": "integration", "grant_key": "legacy"}
        with self.assertRaises(ToolError):
            await worker_context(self.user.id, actor, user_store(self.user.id), self.project.id)
        registration = await self.client.post("/register", json={
            "redirect_uris": ["http://localhost:4381/callback"], "token_endpoint_auth_method": "none",
        })
        client_id = registration.json()["client_id"]
        await store.put("oauth_refresh", digest(old), {
            "client_id": client_id, "subject": "legacy", "scopes": ["scripts.read"], "expires_at": time.time() + 60,
        })
        response = await self.client.post("/token", data={
            "client_id": client_id, "grant_type": "refresh_token", "refresh_token": old,
        })
        self.assertEqual(response.json()["error"], "invalid_grant")

    async def test_whitelist_rotation(self) -> None:
        """验证短期凭据过期后的轮换、并发核销、权限和关联撤销。

        :return: 无
        """
        form = await self.refresh_form("scripts.read scripts.execute")
        store = user_store(0)
        key = digest(form["refresh_token"])
        first = await store.get("oauth_refresh", key)
        # 模拟升级前仍有效的白名单授权，刷新时应丢弃旧版固定截止时间。
        await store.put("oauth_refresh", key, {**first, "expires_at": time.time() + 30 * 86400})
        outside = await self.client.post("/token", data={**form, "scope": "tasks.write"})
        self.assertEqual(outside.json()["error"], "invalid_scope")
        # 模拟用户三小时后重新调用，MCP访问令牌已过期。
        with patch("time.time", return_value=time.time() + 10800):
            responses = await asyncio.gather(self.client.post("/token", data=form), self.client.post("/token", data=form))
            self.assertEqual(sorted(r.status_code for r in responses), [200, 400])
            fresh = next(r.json() for r in responses if r.is_success)
            self.assertNotEqual(fresh["refresh_token"], form["refresh_token"])
            self.assertEqual((await self.client.post("/token", data=form)).json()["error"], "invalid_grant")
            current = await store.get("oauth_refresh", digest(fresh["refresh_token"]))
            self.assertNotIn("expires_at", current)
            self.assertEqual(current["binding_key"], first["binding_key"])
            async with self.gateway.app.router.lifespan_context(self.gateway.app):
                token = fresh["access_token"]
                self.assertEqual((await self.rpc(MCP_PATH, token, "tools/list", {})).status_code, 200)
                revoke = {"token": fresh["refresh_token"], "client_id": form["client_id"], "client_secret": ""}
                self.assertEqual((await self.client.post("/revoke", data=revoke)).status_code, 200)
                self.assertEqual((await self.rpc(MCP_PATH, token, "tools/list", {})).status_code, 401)
            self.assertIsNone(await store.get("oauth_grant", first["binding_key"]))

    async def test_retired_resources(self) -> None:
        """验证旧入口和发现地址下线且旧授权不能转为统一资源授权。

        :return: 无
        """
        challenge = await self.client.get(MCP_PATH)
        self.assertEqual(challenge.status_code, 401)
        self.assertEqual(challenge.headers["www-authenticate"],
                         f'Bearer resource_metadata="{self.origin}/.well-known/oauth-protected-resource{MCP_PATH}"')
        form = await self.refresh_form("imports.read")
        store = user_store(0)
        key = digest(form["refresh_token"])
        grant = await store.get("oauth_refresh", key)
        self.assertNotIn("binding_key", grant)
        for path in ("/mcp", "/mcp/scripts", "/mcp/imports"):
            with self.subTest(path=path):
                self.assertEqual((await self.client.post(path)).status_code, 404)
                self.assertEqual((await self.client.get("/.well-known/oauth-protected-resource" + path)).status_code, 404)
                resource = self.origin + path
                result = await self.client.get("/authorize", params={
                    "response_type": "code", "client_id": form["client_id"], "scope": "imports.read",
                    "redirect_uri": "http://127.0.0.1:4381/callback", "resource": resource,
                    "code_challenge_method": "S256", "code_challenge": secrets.token_urlsafe(32),
                })
                self.assertEqual(parse_qs(urlsplit(result.headers["location"]).query)["error"], ["invalid_request"])
                old = secrets.token_urlsafe(32)
                await store.put("oauth_access", digest(old), {"resource": resource})
                self.assertEqual((await self.rpc(MCP_PATH, old, "tools/list", {})).status_code, 401)
                await store.put("oauth_refresh", key, {**grant, "resource": resource})
                refresh = await self.client.post("/token", data=form)
                self.assertEqual(refresh.json()["error"], "invalid_grant")

    async def test_existing_task_grant(self) -> None:
        """验证调度在短期访问令牌过期后仍可运行并能随授权撤销。

        :return: 无
        """
        from applications.mcp.auth.schedule_grants import schedule_grant_valid

        form = await self.refresh_form("tasks.schedule")
        store = user_store(0)
        record = await store.get("oauth_refresh", digest(form["refresh_token"]))
        key = record["binding_key"]
        grant = await store.get("oauth_grant", key)
        self.assertEqual(grant["resource"], self.origin + MCP_PATH)
        delegation = {"kind": "oauth", "key": key, "scope": "tasks.schedule"}
        with patch("time.time", return_value=time.time() + 3600):
            self.assertIsNone(await store.get("oauth_access", record["access_key"]))
            self.assertTrue(await schedule_grant_valid(delegation, self.user.id))
            self.assertFalse(await schedule_grant_valid(delegation, self.user.id + 1))
            self.assertFalse(await schedule_grant_valid({**delegation, "scope": "scripts.execute"}, self.user.id))
        revoked = await self.client.post("/revoke", data={
            "client_id": form["client_id"], "token": form["refresh_token"], "client_secret": "",
        })
        self.assertEqual(revoked.status_code, 200)
        self.assertFalse(await schedule_grant_valid(delegation, self.user.id))

    async def test_refresh_client_and_scope(self) -> None:
        """验证客户端隔离、范围收窄和访问令牌撤销。

        :return: 无
        """
        from applications.mcp.auth.schedule_grants import oauth_grant_valid

        form = await self.refresh_form("imports.read imports.write")
        row = await user_store(0).get("oauth_refresh", digest(form["refresh_token"]))
        self.assertTrue(await oauth_grant_valid(row["binding_key"], self.user.id, "imports.write"))
        other = await self.client.post("/register", json={
            "redirect_uris": ["http://127.0.0.1:4381/callback"], "token_endpoint_auth_method": "none"
        })
        mismatch = await self.client.post("/token", data={**form, "client_id": other.json()["client_id"]})
        self.assertEqual(mismatch.json()["error"], "invalid_grant")
        narrowed = await self.client.post("/token", data={**form, "scope": "imports.read"})
        self.assertEqual(narrowed.json()["scope"], "imports.read")
        self.assertFalse(await oauth_grant_valid(row["binding_key"], self.user.id, "imports.write"))
        form["refresh_token"] = narrowed.json()["refresh_token"]
        widened = await self.client.post("/token", data={**form, "scope": "imports.write"})
        self.assertEqual(widened.json()["error"], "invalid_scope")
        revoke = {"token": narrowed.json()["access_token"], "client_id": form["client_id"], "client_secret": ""}
        self.assertEqual((await self.client.post("/revoke", data=revoke)).status_code, 200)
        self.assertEqual((await self.client.post("/token", data=form)).json()["error"], "invalid_grant")

    async def test_permanent_whitelist_grant(self) -> None:
        """验证永久白名单令牌在一年后仍能续期并延续导入委托。

        :return: 无
        """
        from applications.mcp.auth.schedule_grants import oauth_grant_valid

        form = await self.refresh_form("imports.read imports.write")
        store = user_store(0)
        row = await store.get("oauth_refresh", digest(form["refresh_token"]))
        self.assertNotIn("expires_at", row)
        with patch("time.time", return_value=time.time() + 365 * 86400):
            self.assertIsNone(await store.get("oauth_access", row["access_key"]))
            self.assertTrue(await oauth_grant_valid(row["binding_key"], self.user.id, "imports.write"))
            response = await self.client.post("/token", data=form)
            self.assertEqual(response.status_code, 200)
            fresh = response.json()
            self.assertEqual(fresh["expires_in"], 1800)
            self.assertEqual((await self.client.post("/token", data=form)).json()["error"], "invalid_grant")
            self.assertTrue(await oauth_grant_valid(row["binding_key"], self.user.id, "imports.write"))
            async with self.gateway.app.router.lifespan_context(self.gateway.app):
                self.assertEqual((await self.rpc(MCP_PATH, fresh["access_token"], "tools/list", {})).status_code, 200)

    async def test_whitelist_expiry_and_renewal(self) -> None:
        """验证平台令牌到期即阻止访问和刷新，原令牌续签后恢复授权。

        :return: 无
        """
        from applications.user.models.accept_user_model import AcceptUser

        await self.setup_whitelist()
        identity = {"user_id": self.user.id}
        limited = await self.native.post("/user/accept/token_renew", json={**identity, "expire_policy": "1个月"})
        self.assertEqual(limited.json()["code"], "000000")
        self.assertIsNotNone(limited.json()["data"]["expire_time"])
        client_id, tokens = await self.exchange_credentials("scripts.read")
        form = {"client_id": client_id, "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            await AcceptUser.filter(**identity).update(expire_time=datetime.now(timezone.utc) - timedelta(days=1))
            self.assertEqual((await self.rpc(MCP_PATH, tokens["access_token"], "tools/list", {})).status_code, 401)
            self.assertEqual((await self.client.post("/token", data=form)).json()["error"], "invalid_grant")
            renewal = await self.native.post("/user/accept/token_renew", json={**identity, "expire_policy": "永久有效"})
            self.assertEqual(renewal.json()["code"], "000000")
            self.assertEqual((await self.rpc(MCP_PATH, tokens["access_token"], "tools/list", {})).status_code, 200)
            with patch("time.time", return_value=time.time() + 60 * 86400):
                self.assertEqual((await self.client.post("/token", data=form)).status_code, 200)

    async def test_whitelist_grant_invalidated(self) -> None:
        """验证禁用账号和撤销白名单令牌均可阻止续期。

        :return: 无
        """
        form = await self.refresh_form("imports.read")
        await User.filter(id=self.user.id).update(state=1)
        self.assertEqual((await self.client.post("/token", data=form)).json()["error"], "invalid_grant")
        await User.filter(id=self.user.id).update(state=0)
        await self.native.post("/user/accept/token_revoke", json={"user_id": self.user.id})
        self.assertEqual((await self.client.post("/token", data=form)).json()["error"], "invalid_grant")

    async def rpc(self, path: str, token: str, method: str, params: dict) -> httpx.Response:
        """发送一次标准的MCP消息。

        :param path: 网关路径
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

    async def call_whitelist_tool(self, name: str, **arguments: object) -> dict:
        """使用白名单令牌调用工具并核对两种结果的一致性。

        :param name: 工具名称
        :param arguments: 调用参数
        :return: 结构化结果
        """
        response = await self.rpc(MCP_PATH, self.whitelist_token, "tools/call", {"name": name, "arguments": arguments})
        result = response.json()["result"]
        content = result["structuredContent"]
        self.assertEqual(result["isError"], not content["ok"])
        self.assertEqual(json.loads(result["content"][0]["text"]), content)
        return content

    async def test_extracted_branch_blocks_publication(self) -> None:
        """验证提取值覆盖初值并阻止失败的样例自动发布。

        :return: 无
        """
        from applications.autotest.models.autotest_case_model import AutoTestCaseModel

        await self.setup_whitelist()
        await self.add_environment("https://orders.invalid", "8443")
        first = {
            "kind": "http", "step_key": "first", "name": "first",
            "request": {"method": "GET", "url": "https://orders.invalid:8443/a"},
            "extracts": [{"name": "status", "source": "response_json", "expr": "$.status"}],
        }
        second = {
            "kind": "http", "step_key": "second", "name": "second",
            "request": {"method": "GET", "url": "https://orders.invalid:8443/b"},
            "assertions": [{"assertion_key": "check", "source": "response_status", "expr": "$",
                            "op": "等于", "expected": 200}],
        }
        branch = {
            "kind": "if", "step_key": "branch", "name": "branch",
            "branches": [{"branch_key": "primary", "type": "if", "steps": [second], "condition": {
                "condition_expr": "${status}", "condition_compare": "等于", "condition_value": "ok",
            }}],
        }
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            for initial in ("init", "ok"):
                reply = await self.call_whitelist_tool(
                    "prepare_script", request_id=initial, project_id=self.project.id, env_name="集成",
                    scripts=[{"name": initial, "script_key": "demo", "steps": [first, branch],
                              "session_variables": [{"key": "status", "value": initial}]}],
                    samples=[{"step_key": "first", "response": {"body": {"status": "ok"}}},
                             {"step_key": "second", "response": {"status": 500}}],
                )
                self.assertEqual(reply["data"]["state"], "needs_input")
                failed = next(issue for issue in reply["data"]["issues"] if issue["code"] == "BASELINE_FAILED")
                self.assertIn("second", failed["affected_keys"])
        self.assertFalse(await AutoTestCaseModel.all().exists())

    async def test_context_filters_and_missing_fields(self) -> None:
        """核对列表主键筛选、查询必填字段及资源缺失提示。

        :return: 无
        """
        from applications.autotest.models.autotest_case_model import AutoTestCaseModel
        from enums import AutoTestCaseType

        await self.setup_whitelist()
        await AutoTestCaseModel.bulk_create([
            AutoTestCaseModel(case_name=kind.name, case_type=kind, case_project=self.project.id,
                              created_user=self.user.username, owner_user=self.user.username)
            for kind in (AutoTestCaseType.PRIVATE_SCRIPT, AutoTestCaseType.PUBLIC_API)
        ])
        script = await AutoTestCaseModel.get(case_type=AutoTestCaseType.PRIVATE_SCRIPT)
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            for kind, case_id, expected in (("cases", 99999, []), ("assets", 99999, []),
                                            ("cases", script.id, [script.id]), ("assets", script.id, [])):
                result = await self.call_whitelist_tool("get_script_context", kind=kind, case_id=case_id, limit=1)
                self.assertEqual([row["case_id"] for row in result["data"]["items"]], expected)
                self.assertIsNone(result["data"]["next_cursor"])
            for args, field in (({"kind": "task"}, "task_id"), ({"kind": ["projects"]}, "kind"),
                                ({"kind": "cases", "case_type": "invalid"}, "case_type"),
                                ({"kind": "configs", "config_type": "DB"}, "project_id")):
                result = await self.call_whitelist_tool("get_script_context", **args)
                self.assertEqual(result["error"]["code"], "INVALID_ARGUMENT")
                self.assertEqual(result["error"]["details"][0]["path"], [field])
                self.assertIn(field, result["error"]["message"])
            result = await self.call_whitelist_tool("get_script_context", kind="case", case_id=99999)
            self.assertEqual(result["error"]["code"], "NOT_FOUND")
            self.assertIn("用例", result["error"]["message"])

    async def test_step_validation_diagnostics(self) -> None:
        """核对建稿只展示当前动作的准确字段和安全提示。

        :return: 无
        """
        await self.setup_whitelist()
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            for step, field, reason in (
                ({"kind": "python", "python_expression": "1+1"}, ["python_expression"], "PYTHON_DICT_REQUIRED"),
                ({"kind": "python", "python_expression": "["}, ["python_expression"], "PYTHON_SYNTAX"),
                ({"kind": "database", "database": {"columns": ["x", "x"], "sql": "SELECT 1"}},
                 ["database", "columns"], "DUPLICATE_OUTPUT_COLUMN"),
                ({"kind": "database", "database": {"columns": ["x"], "sql": "invalid_private_sql"}},
                 ["database", "sql"], "INVALID_SELECT"),
            ):
                result = await self.call_whitelist_tool(
                    "prepare_script", request_id="bad", project_id=self.project.id,
                    scripts=[{"name": "sample", "script_key": "demo",
                              "steps": [{"name": "step", "step_key": "s", **step}]}],
                    **({"action": "create"} if step["kind"] == "database" else {}),
                )
                error = result["error"]
                self.assertEqual(error["code"], "INVALID_ARGUMENT")
                self.assertEqual(len(error["details"]), 1)
                item = error["details"][0]
                self.assertEqual(item["path"], ["scripts", 0, "steps", 0, *field])
                self.assertEqual(item["reason"], reason)
                self.assertIn(item["hint"], error["message"])
                self.assertNotIn("invalid_private_sql", str(error))

    async def test_legacy_upload_receipt_with_project_alias(self) -> None:
        """按原有请求签名读取上传会话并核对别名归一化和跨账号隔离。

        :return: 无
        """
        await self.setup_whitelist()
        store = user_store(self.user.id)
        tool = "prepare_script_upload"
        request_id = "historical"
        args = {"action": "open", "request_id": request_id, "project_id": self.project.id}
        payload = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        key = hashlib.sha256((tool + "/" + request_id).encode()).hexdigest()
        session = {
            "project_id": self.project.id, "format": "auto", "files": [], "revision": 1,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        }
        await store.put("upload", "original", session)
        await store.put("request", key, {
            "signature": hashlib.sha256(payload).hexdigest(), "state": "done", "revision": 2,
            "began": time.time(), "project_ids": [self.project.id], "routes": [], "objects": [],
            "result": {"upload_session_id": "original"},
        })
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            replay = await self.call_whitelist_tool(tool, action="open", request_id=request_id, paso="order")
            self.assertEqual(replay["data"]["upload_session_id"], "original")
            self.assertEqual(len(await store.list("upload")), 1)
            conflict = await self.call_whitelist_tool(tool, **args, format="jmeter")
            self.assertEqual(conflict["error"]["code"], "REQUEST_KEY_REUSED")
            self.assertIsNone(await user_store(self.user.id + 1).get("request", key))

    async def test_upload_permission_and_expiry_replay(self) -> None:
        """核对补权后同键可恢复且并发重试不会重复创建会话。

        :return: 无
        """
        from applications.base.models.role_model import Role
        from applications.base.models.router_model import Router
        from applications.mcp.route_policy import IMPORT_PERMISSION

        await self.setup_whitelist()
        role = await Role.get(code="Users")
        route = await Router.get(path=IMPORT_PERMISSION)
        args = {"request_id": "retry", "action": "open", "project_id": self.project.id}
        store = user_store(self.user.id)
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            await role.routers.remove(route)
            denied = await self.call_whitelist_tool("prepare_script_upload", **args)
            self.assertEqual(denied["error"]["code"], "FORBIDDEN")
            await role.routers.add(route)
            results = await asyncio.gather(*(self.call_whitelist_tool("prepare_script_upload", **args) for _ in range(2)))
            self.assertTrue(any(r["ok"] for r in results))
            self.assertEqual(len(await store.list("upload")), 1)
            opened = await self.call_whitelist_tool("prepare_script_upload", **args)
            key = opened["data"]["upload_session_id"]
            row = await store.get("upload", key)
            await store.put("upload", key, {**row, "expires_at": time.time() - 1})
            expired = await self.call_whitelist_tool("prepare_script_upload", **args)
            self.assertEqual(expired["error"]["code"], "NOT_FOUND")
            self.assertIn("request_id", expired["error"]["message"])
            args["request_id"] = "io"
            with patch("applications.mcp.gateway.dispatch._invoke", side_effect=OSError("private_io")) as invoke:
                for _ in range(2):
                    result = await self.call_whitelist_tool("prepare_script_upload", **args)
                    self.assertEqual(result["error"]["code"], "RESULT_UNKNOWN")
                    self.assertNotIn("private_io", str(result))
                invoke.assert_awaited_once()

    async def test_identity_and_http_errors(self) -> None:
        """区分身份接口故障和无效凭据并保留协议挑战头。

        :return: 无
        """
        from applications.mcp.errors import ToolError
        from applications.mcp.http import MAX_BODY

        reply = await self.client.post(MCP_PATH, json={})
        self.assertEqual(reply.status_code, 401)
        self.assertIn("Bearer", reply.headers["www-authenticate"])
        self.assertEqual(reply.json()["error"]["code"], "UNAUTHENTICATED")
        with patch.object(context.PlatformContext, "api", return_value={"user_id": 1}):
            malformed = await self.rpc(MCP_PATH, self.platform_token, "tools/list", {})
        self.assertEqual(malformed.status_code, 502)
        self.assertEqual(malformed.json()["error"]["code"], "IDENTITY_SERVICE_ERROR")
        large = await self.client.post(MCP_PATH, content=b" " * (MAX_BODY + 1))
        self.assertEqual(large.status_code, 413)
        self.assertEqual(large.json()["error"]["details"]["max_bytes"], MAX_BODY)
        for code, status in (("NOT_FOUND", 502), ("DEPENDENCY_UNAVAILABLE", 503), ("FORBIDDEN", 403)):
            with patch.object(context.PlatformContext, "api", side_effect=ToolError(code, "private_error")):
                reply = await self.rpc(MCP_PATH, self.platform_token, "tools/list", {})
            self.assertEqual(reply.status_code, status)
            self.assertNotIn("www-authenticate", reply.headers)
            self.assertNotIn("private_error", reply.text)
            self.assertTrue(reply.json()["error"]["message"])

    async def test_import_failure_preserves_diagnostics(self) -> None:
        """验证损坏的JMX在导入和查询时均提供一致的业务失败说明。

        :return: 无
        """
        await self.setup_whitelist()
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            session = await self.call_whitelist_tool(
                "prepare_script_upload", action="open", request_id="open", project_id=self.project.id,
            )
            uploaded = await self.call_whitelist_tool(
                "prepare_script_upload", action="upload", request_id="upload",
                upload_session_id=session["data"]["upload_session_id"],
                files=[{"name": "sample.jmx", "content_base64": base64.b64encode(b"<bad>").decode()}],
            )
            started = await self.call_whitelist_tool(
                "start_script_import", request_id="bad", project_id=self.project.id,
                file_id=uploaded["data"]["main_file_id"],
            )
            queried = await self.call_whitelist_tool("get_script_import", import_id=started["data"]["import_id"])
            for response in (started, queried):
                self.assertTrue(response["ok"])
                result = response["data"]
                self.assertEqual(result["status"], "failed")
                self.assertIn("XML", result["message"])
                self.assertEqual(result["reason"], result["issues"][0]["code"])
                self.assertIn("issues", result["next_action"])

    async def test_oversized_capture_is_not_stored(self) -> None:
        """验证超限响应样例沿用原失败响应且不写入状态库。

        :return: 无
        """
        response = await self.native.post(
            "/zsj/autotest/mcp/capture/create",
            json={"project_id": self.project.id, "response": {"status": 200, "body": "x" * 262144}},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"], "新增失败, 响应样例超过256 KiB")
        self.assertIsNone(response.json()["data"])
        self.assertFalse(await user_store(self.user.id).list("capture"))

    async def test_scopes_capture_and_persistent_draft(self) -> None:
        """验证协议握手、路由权限、样例归属及修订幂等。

        :return: 无
        """
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            await self.exercise_gateway()

    async def add_environment(self, host: str, port: str) -> int:
        """在隔离应用中预置可见的环境和配置。

        :param host: 目标服务主机
        :param port: 独立端口
        :return: 环境绑定标识
        """
        from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel

        env = await AutoTestEnvModel.create(env_name="集成", created_user=self.user.username)
        bind = await AutoTestEnvBindModel.create(
            env_enum=env, project_id=self.project.id, env_type="APP", created_user=self.user.username,
        )
        await AutoTestEnvConfigModel.create(
            env_bind=bind, config_name="订单服务", config_mode="orders", project_id=self.project.id,
            env_type="APP", config_host=host, config_port=port, created_user=self.user.username,
        )
        return bind.id

    async def test_environment_confirmation(self) -> None:
        """核对环境追问只读选择和重复提交的行为。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.mcp.errors import ToolError
        from applications.autotest.models.autotest_env_config_model import AutoTestEnvConfigModel

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        request = {
            "action": "create", "request_id": "missing", "project_id": self.project.id,
            "scripts": [{
                "script_key": "order", "name": "环境追问",
                "steps": [
                    {"step_key": key, "name": key, "kind": "http", "request": {
                        "method": "GET", "url": f"https://orders.invalid:8443/{key}?page=1"
                    }} for key in ("list", "detail")
                ],
            }],
        }
        first = await dispatch("prepare_script", request, ctx)
        questions = [q for q in first["questions"] if q["kind"] == "ENV_REQUIRED"]
        self.assertEqual(len(questions), 1)
        self.assertEqual(questions[0]["affected_keys"], ["list", "detail"])
        answer = {"action": "revise", "draft_id": first["draft_id"], "expected_revision": 1}
        question_id = questions[0]["question_id"]
        with self.assertRaises(ToolError):
            await dispatch("prepare_script", {
                **answer, "request_id": "early",
                "environment_answer": {"question_id": question_id, "confirm_create": True},
            }, ctx)
        with self.assertRaises(ToolError) as failed:
            await dispatch("prepare_script", {
                **answer, "request_id": "names", "environment_answer": {
                    "question_id": question_id, "env_name": "集成", "config_name": "订单服务",
                },
            }, ctx)
        self.assertEqual(failed.exception.code, "ENV_REQUIRED")
        self.assertEqual(await AutoTestEnvConfigModel.all().count(), 0)
        env_id = await self.add_environment("https://orders.invalid", "8443")
        confirm = {
            **answer, "request_id": "yes",
            "environment_answer": {"question_id": question_id, "env_id": env_id, "config_mode": "orders"},
        }
        result = await dispatch("prepare_script", confirm, ctx)
        self.assertEqual(await dispatch("prepare_script", confirm, ctx), result)
        config = await AutoTestEnvConfigModel.get()
        self.assertFalse(any(q["kind"].startswith("ENV_") for q in result["questions"]))
        draft = await ctx.store.get("draft", first["draft_id"])
        for step in draft["scripts"][0]["steps"]:
            self.assertEqual(step["env_ref"]["env_id"], config.env_bind_id)
            self.assertEqual(step["env_ref"]["config_mode"], config.config_mode)
            self.assertEqual(step["request"]["query"], {"page": "1"})
            self.assertEqual(step["request"]["url"], "/" + step["step_key"])
        reused = await dispatch("prepare_script", {**request, "request_id": "existing"}, ctx)
        selection, = [q for q in reused["questions"] if q["kind"] == "ENV_SELECTION_REQUIRED"]
        self.assertFalse(reused["environment_matches"])
        self.assertEqual(len(selection["choices"]), 1)
        for mode in ("create", "copy_case"):
            with self.assertRaises(ToolError) as missing:
                await dispatch("prepare_script", {
                    "action": mode, "request_id": "ask",
                    **({"scripts": request["scripts"]} if mode == "create" else {
                        "case_id": 1, "expected_case_version": 1, "name": "copy",
                    }),
                }, ctx)
            self.assertEqual(missing.exception.code, "PROJECT_REQUIRED")

    async def test_named_environment_create_and_reuse(self) -> None:
        """验证指定环境时先追问配置名再创建，重复请求和同地址步骤复用同一配置。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.mcp.errors import ToolError
        from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from applications.autotest.models.autotest_step_model import AutoTestStepModel

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        await AutoTestEnvModel.create(env_name="UAT2")
        body = {"envName": "UAT1", "code": "001"}
        request = {
            "request_id": "new-named", "paso": "order", "env_name": "uat2",
            "scripts": [{"name": "测试", "script_key": "test", "case_attr": "正案例", "steps": [
                {"step_key": key, "kind": "http", "name": key,
                 "request": {"url": f"http://sample.test:8515/{key}/", "method": "POST", "body": body},
                 "extracts": [{"name": "custNum", "source": "response_json", "expr": "$.data.cust_num"}]}
                for key in ("create", "query")
            ]}],
        }
        draft = await dispatch("prepare_script", request, ctx)
        question, = draft["questions"]
        self.assertEqual(question["kind"], "ENV_CONFIG_NAME_REQUIRED")
        self.assertEqual(question["env_name"], "UAT2")
        self.assertEqual(question["affected_keys"], ["create", "query"])
        self.assertTrue(question["can_create"])
        self.assertFalse(await AutoTestEnvBindModel.all().exists())
        answer = {"question_id": question["question_id"], "env_name": "UAT2", "config_name": "服务",
                  "confirm_create": True}
        revise = {"action": "revise", "expected_revision": 1, "draft_id": draft["draft_id"]}
        for key, edit in (("wrong", {"origin": "https://other.test"}), ("other", {"env_name": "SIT"})):
            with self.assertRaises(ToolError):
                await dispatch("prepare_script", {**revise, "request_id": key, "environment_answer": {**answer, **edit}}, ctx)
        self.assertFalse(await AutoTestEnvConfigModel.all().exists())
        confirm = {**revise, "request_id": "confirm-app", "environment_answer": answer}
        ready = await dispatch("prepare_script", confirm, ctx)
        self.assertEqual(ready, await dispatch("prepare_script", confirm, ctx))
        self.assertEqual(ready["state"], "published", ready["questions"])
        self.assertTrue(ready["cases"][0]["case_id"])
        self.assertIn("BASELINE_UNVERIFIED", [issue["code"] for issue in ready["issues"]])
        self.assertEqual(len(ready["environment_matches"]), 2)
        self.assertEqual(await AutoTestEnvModel.all().count(), 1)
        config = await AutoTestEnvConfigModel.get()
        self.assertEqual((config.config_host, config.config_port), ("http://sample.test", "8515"))
        self.assertEqual(config.config_name, "服务")
        replay = await dispatch("prepare_script", {**request, "request_id": "reuse-app", "draft_only": True}, ctx)
        self.assertEqual(replay["state"], "ready_for_review")
        self.assertNotIn("cases", replay)
        self.assertEqual(replay["environment_matches"], ready["environment_matches"])
        self.assertFalse(replay["questions"])
        self.assertEqual(await AutoTestEnvConfigModel.all().count(), 1)
        saved = await dispatch("save_script", {
            "request_id": "publish-named", "draft_id": ready["draft_id"], "expected_revision": ready["revision"],
            "review_id": ready["review_id"], "decision": "confirm",
            "acknowledged_issue_ids": [i["issue_id"] for i in ready["issues"] if i["requires_ack"]],
        }, ctx)
        self.assertEqual(saved["publication_id"], ready["publication_id"])
        rows = await AutoTestStepModel.filter(case_id=saved["cases"][0]["case_id"]).order_by("step_no")
        self.assertEqual([row.request_url for row in rows], ["/create/", "/query/"])
        self.assertEqual(rows[0].request_body, body)
        self.assertEqual(rows[0].extract_variables[0]["expr"], "$.data.cust_num")
        self.assertEqual(rows[0].request_config_mode, config.config_mode)

    async def test_extract_scope_after_publication(self) -> None:
        """验证JSON和XML提取的默认范围与整段提取在保存和回读后一致。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.mcp.services.drafts.copy import copy_node
        from applications.mcp.services.drafts.rules import read_rule
        from applications.autotest.models.autotest_step_model import AutoTestStepModel
        from applications.autotest.services.autotest_runtime.exchange.extractors import Extractors

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        await self.add_environment("https://orders.invalid", "8443")
        body = {"data": {"id": "001"}}
        xml = "<root><id>002</id><id>003</id></root>"
        steps = [
            {"step_key": "json", "kind": "http", "name": "查询",
             "request": {"method": "GET", "url": "https://orders.invalid:8443/read"},
             "extracts": [
                 {"name": "orderId", "source": "response_json", "expr": "$.data.id"},
                 {"name": "root", "source": "response_json", "expr": "$"},
                 {"name": "whole", "source": "response_json", "scope": "ALL"},
             ]},
            {"step_key": "xml", "kind": "http", "name": "查询明细",
             "request": {"method": "GET", "url": "https://orders.invalid:8443/detail"},
             "extracts": [
                 {"name": "detail", "source": "response_xml", "expr": "//id/text()"},
                 {"name": "first", "source": "response_xml", "expr": "./id", "match": "index", "index": 0},
                 {"name": "allXml", "source": "response_xml", "scope": "ALL"},
             ]},
        ]
        result = await dispatch("prepare_script", {
            "request_id": "scoped", "paso": "order", "env_name": "集成",
            "scripts": [{"script_key": "flow", "name": "提取范围", "steps": steps}],
            "samples": [{"step_key": "json", "response": {"body": body}},
                        {"step_key": "xml", "response": {"body": xml}}],
        }, ctx)
        self.assertEqual(result["state"], "published", result["issues"])
        case_id = result["cases"][0]["case_id"]
        detail = await dispatch("get_script_context", {"kind": "case", "case_id": case_id}, ctx)
        rows = await AutoTestStepModel.filter(case_id=case_id).order_by("step_no")
        self.assertEqual(len(rows), 2)
        for i, row in enumerate(rows):
            rules = result["scripts"][0]["steps"][i]["extract_rules"]
            copied = copy_node({
                "step_id": row.id, "step_type": "引用接口", "step_name": "引用",
                "quote_case_id": 1, "extract_variables": row.extract_variables,
            }, {}, [], {})
            for group in (rules, row.extract_variables, detail["items"][i]["extracts"], copied["extracts"]):
                self.assertEqual([rule["scope"] for rule in group], ["SOME", "SOME", "ALL"])
            sample = {"response": {"body": [body, xml][i]}}
            expected = [["001", body, body], ["003", "002", xml]][i]
            self.assertEqual([read_rule(sample, rule) for rule in rules], expected)
            self.assertEqual([Extractors.extract_from_source(
                source=rule["source"], expr=rule["expr"], range_type=rule["scope"],
                index=rule.get("index"), response_json=body, response_text=xml,
            ) for rule in row.extract_variables], expected)

    async def test_automatic_publication_and_retry(self) -> None:
        """验证多脚本自动保存和重复请求复用并保留同名冲突草稿。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.mcp.errors import ToolError
        from applications.autotest.models.autotest_case_model import AutoTestCaseModel

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        scripts = [{
            "script_key": key, "name": key,
            "steps": [{"step_key": key + "_wait", "kind": "wait", "name": "等待", "seconds": 0}],
        } for key in ("first", "second")]
        scripts[1]["case_attr"] = "反案例"
        request = {"request_id": "auto", "paso": "order", "mode": "collection", "scripts": scripts}
        saved = await dispatch("prepare_script", request, ctx)
        self.assertEqual(saved["state"], "published")
        self.assertEqual(saved, await dispatch("prepare_script", request, ctx))
        cases = await AutoTestCaseModel.all().order_by("case_name").values_list("id", "case_attr")
        self.assertEqual([case[0] for case in cases], [row["case_id"] for row in saved["cases"]])
        self.assertEqual([case[1] for case in cases], ["正案例", "反案例"])
        current = await dispatch("get_script_context", {"kind": "draft", "draft_id": saved["draft_id"]}, ctx)
        self.assertEqual(current["preview"]["cases"], saved["cases"])
        with self.assertRaises(ToolError) as failure:
            await dispatch("prepare_script", {
                **request, "request_id": "duplicate", "scripts": [{**scripts[0], "name": "third"}, scripts[1]],
            }, ctx)
        self.assertEqual(failure.exception.code, "NAME_CONFLICT")
        self.assertEqual(await AutoTestCaseModel.all().count(), 2)
        pending = await ctx.store.get("draft", failure.exception.details["draft_id"])
        self.assertEqual(pending["state"], "ready_for_review")
        self.assertNotIn("publication", pending)

    async def test_automatic_publication_after_baseline(self) -> None:
        """验证基准失败时暂停保存且只在基准恢复后发布。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.autotest.models.autotest_case_model import AutoTestCaseModel

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        await self.add_environment("https://orders.invalid", "8443")
        draft = await dispatch("prepare_script", {
            "request_id": "failed-baseline", "paso": "order", "env_name": "集成",
            "scripts": [{"script_key": "order", "name": "基准恢复", "steps": [{
                "step_key": "read", "name": "查询", "kind": "http",
                "request": {"method": "GET", "url": "https://orders.invalid:8443/detail"},
                "assertions": [{"assertion_key": "ok", "source": "response_status",
                                "expr": "$", "op": "等于", "expected": 200}],
            }]}],
            "samples": [{"step_key": "read", "response": {"status": 500}}],
        }, ctx)
        self.assertEqual(draft["state"], "needs_input")
        self.assertIn("BASELINE_FAILED", [q["kind"] for q in draft["questions"]])
        samples = {"draft_id": draft["draft_id"], "revision": draft["revision"],
                   "samples": [{"step_key": "read", "response": {"status": 200}}]}
        await dispatch("verify_script_samples", {**samples, "purpose": "diagnostic"}, ctx)
        self.assertFalse(await AutoTestCaseModel.all().exists())
        verified = await dispatch("verify_script_samples", samples, ctx)
        self.assertEqual(verified["preview"]["state"], "published")
        case_id = verified["preview"]["cases"][0]["case_id"]
        self.assertEqual((await AutoTestCaseModel.get(id=case_id)).case_name, "基准恢复")

    async def test_new_environment_after_separate_name_answers(self) -> None:
        """验证分次回答环境名和配置名称时只在确认后创建新环境。

        :return: 无
        """
        from applications.mcp.gateway.catalog import catalog
        from applications.mcp.gateway.dispatch import dispatch
        from applications.autotest.models.autotest_env_model import AutoTestEnvModel
        from applications.autotest.models.autotest_env_config_model import AutoTestEnvConfigModel

        tool, = catalog(frozenset({"prepare_script"}))
        self.assertTrue({"env_name", "environment_answer", "scripts"} <= tool.inputSchema["properties"].keys())
        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        draft = await dispatch("prepare_script", {
            "project_id": self.project.id, "request_id": "no-env",
            "scripts": [{"script_key": "flow", "name": "新环境", "case_attr": "正案例", "steps": [
                {"step_key": "read", "kind": "http", "name": "查询",
                 "request": {"method": "GET", "url": "https://orders.invalid/detail"}},
            ]}],
        }, ctx)
        question, = draft["questions"]
        self.assertEqual(question["kind"], "ENV_REQUIRED")
        revise = {"action": "revise", "draft_id": draft["draft_id"]}
        named = await dispatch("prepare_script", {
            **revise, "request_id": "env-only", "expected_revision": draft["revision"],
            "environment_answer": {"question_id": question["question_id"], "env_name": "sit"},
        }, ctx)
        question, = named["questions"]
        self.assertEqual(question["kind"], "ENV_CONFIG_NAME_REQUIRED")
        self.assertFalse(await AutoTestEnvModel.all().exists())
        ready = await dispatch("prepare_script", {
            **revise, "request_id": "new-config", "expected_revision": named["revision"],
            "environment_answer": {"question_id": question["question_id"], "env_name": "SIT",
                                   "config_name": "订单查询", "confirm_create": True},
        }, ctx)
        self.assertFalse(ready["questions"])
        self.assertEqual((await AutoTestEnvModel.get()).env_name, "SIT")
        config = await AutoTestEnvConfigModel.get()
        self.assertEqual((config.config_host, config.config_port), ("https://orders.invalid", "443"))
        self.assertEqual(ready["environment_matches"][0]["env_ref"]["config_mode"], config.config_mode)

    async def test_missing_environment_address_and_conflict(self) -> None:
        """验证不完整地址和同名不同主机不会创建或覆盖配置。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.mcp.errors import ToolError
        from applications.autotest.models.autotest_env_config_model import AutoTestEnvConfigModel

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        await self.add_environment("https://orders.invalid", "8443")
        request = {"request_id": "conflicts", "project_id": self.project.id, "scripts": [{
            "script_key": "mixed", "name": "多环境", "case_attr": "正案例", "steps": [
                {"step_key": "other", "kind": "http", "name": "其他地址", "env_name": "集成",
                 "request": {"url": "https://other.invalid:8443/orders", "method": "GET"}},
                {"step_key": "relative", "kind": "http", "name": "相对地址", "env_name": "预发",
                 "request": {"url": "/orders", "method": "GET"}},
            ],
        }]}
        draft = await dispatch("prepare_script", request, ctx)
        for question in draft["questions"]:
            relative = question["affected_keys"] == ["relative"]
            self.assertEqual(question["can_create"], not relative)
            with self.assertRaises(ToolError) as failure:
                await dispatch("prepare_script", {
                    "action": "revise", "draft_id": draft["draft_id"], "expected_revision": 1,
                    "request_id": question["question_id"], "environment_answer": {
                        "question_id": question["question_id"], "env_name": question["env_name"],
                        "config_name": "订单服务", "confirm_create": True,
                    },
                }, ctx)
            self.assertEqual(failure.exception.code, "INVALID_ARGUMENT" if relative else "ENV_CONFIG_CONFLICT")
        self.assertEqual((await AutoTestEnvConfigModel.get()).config_host, "https://orders.invalid")

    async def test_cb_project_lookup_and_draft(self) -> None:
        """验证跨页查询优先匹配完整PASO且建稿使用相同的应用。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.mcp.errors import ToolError

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        await AutoTestProjectModel.bulk_create([
            AutoTestProjectModel(project_name=f"CB渠道{i}", project_mark=f"CB{i}", created_user=self.user.username)
            for i in range(24)
        ])
        core = await AutoTestProjectModel.create(
            id=1178, project_name="核心系统", project_mark="CB", created_user=self.user.username,
        )
        await AutoTestProjectModel.create(
            project_name="历史系统", project_mark="CB", state=1, created_user=self.user.username,
        )

        async def lookup(**filters: object) -> dict:
            """通过MCP入口按指定条件查应用。

            :param filters: 目录筛选参数
            :return: 应用列表及下一页游标
            """
            return await dispatch("get_script_context", {"kind": "projects", **filters}, ctx)

        result = await lookup(query="CB", limit=1)
        self.assertEqual([row["project_id"] for row in result["items"]], [core.id])
        self.assertEqual(result["items"][0]["project_mark"], "CB")
        self.assertIsNone(result["next_cursor"])
        self.assertEqual(await lookup(query=" cb "), result)
        self.assertEqual(await lookup(query="核心系统"), result)
        self.assertEqual(await lookup(paso="CB"), result)
        self.assertEqual(await lookup(project_name="CB"), result)
        self.assertEqual(await lookup(project_id=core.id, query="CB"), result)
        self.assertFalse((await lookup(project_id=self.project.id, query="CB"))["items"])
        self.assertFalse((await lookup(query="unknown"))["items"])
        self.assertEqual((await lookup(query="核心"))["items"], result["items"])
        first = await lookup(query="CB渠道", limit=1)
        second = await lookup(query="CB渠道", limit=1, cursor=first["next_cursor"])
        self.assertNotEqual(first["items"][0]["project_id"], second["items"][0]["project_id"])
        draft = {
            "request_id": "lookup-core", "paso": "CB",
            "scripts": [{"script_key": "flow", "name": "核心流程", "steps": [
                {"step_key": "read", "kind": "http", "name": "查询", "request": {"url": "/query", "method": "GET"}},
            ]}],
        }
        created = await dispatch("prepare_script", draft, ctx)
        self.assertEqual(created["scripts"][0]["project_id"], core.id)
        with self.assertRaises(ToolError) as partial:
            await dispatch("prepare_script", {**draft, "paso": "核心", "request_id": "partial"}, ctx)
        self.assertEqual(partial.exception.code, "PROJECT_REQUIRED")
        self.assertEqual([row["project_id"] for row in partial.exception.details["choices"]], [core.id])

    async def test_project_questions_and_reply(self) -> None:
        """验证未指定、近似、多项和无权限情形只生成追问并可用候选主键继续。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.mcp.errors import ToolError

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        core = await AutoTestProjectModel.create(
            id=1178, project_name="核心系统", project_mark="CB", created_user=self.user.username,
        )
        await AutoTestProjectModel.bulk_create([
            AutoTestProjectModel(project_name=f"支付渠道{i}", project_mark=f"PAY{i}", created_user=self.user.username)
            for i in range(8)
        ])
        await AutoTestProjectModel.create(project_name="停用", project_mark="CBB", state=1)
        open_request = {"action": "open", "request_id": "pick-app"}
        for label, reason in [
            (None, "missing"), ("  ", "missing"), ("核心", "partial"), ("CBB", "similar"),
            ("CB、order", "multiple"), ("支付渠道", "partial"), ("完全无关的关键词", "not_found"),
        ]:
            with self.subTest(label=label):
                search = await dispatch("get_script_context", {"kind": "projects", "query": label}, ctx)
                question = search["question"]
                self.assertEqual(question["reason"], reason)
                self.assertTrue(1 <= len(question["choices"]) <= 5)
                for i, candidate in enumerate(question["choices"], 1):
                    self.assertEqual(candidate["number"], i)
                    self.assertIn(f"{i}. {candidate['project_name']}", question["prompt"])
                    self.assertIn(candidate["project_mark"], question["prompt"])
                if reason in {"not_found", "similar"}:
                    self.assertFalse(search["items"])
                if reason == "similar":
                    self.assertEqual(question["choices"][0]["project_id"], core.id)
                if reason == "multiple":
                    self.assertEqual(len(question["choices"]), 2)
                with self.assertRaises(ToolError) as missing:
                    await dispatch("prepare_script_upload", {**open_request, "paso": label}, ctx)
                self.assertEqual(missing.exception.code, "PROJECT_REQUIRED")
                self.assertEqual(missing.exception.details, question)
        self.assertFalse(await ctx.store.list("request"))
        self.assertFalse(await ctx.store.list("upload"))
        choice = next(item for item in question["choices"] if item["project_id"] == core.id)
        self.assertNotEqual(choice["number"], core.id)
        reply = await dispatch("prepare_script_upload", {**open_request, "project_id": choice["project_id"]}, ctx)
        self.assertEqual(reply["project_id"], core.id)
        await AutoTestProjectModel.all().update(state=1)
        empty = await dispatch("get_script_context", {"kind": "projects", "query": "CB"}, ctx)
        self.assertEqual(empty["question"]["reason"], "no_visible")
        self.assertEqual(empty["question"]["choices"], [])
        self.assertIn("权限", empty["question"]["prompt"])

    async def test_paso_visible_project_and_ambiguity(self) -> None:
        """验证PASO和应用名称共用可见目录并拒绝冲突与已删除记录。

        :return: 无
        """
        from applications.mcp.gateway.dispatch import dispatch
        from applications.mcp.errors import ToolError

        await self.native.post("/yk/base/router/refresh")
        ctx = context.PlatformContext(self.native)
        ctx.user_id = self.user.id
        ctx.store = user_store(self.user.id)
        await AutoTestProjectModel.filter(id=self.project.id).update(project_mark="0017")
        record = await dispatch("get_script_context", {"kind": "projects", "paso": "0017"}, ctx)
        self.assertEqual(record["items"][0]["project_mark"], "0017")
        create = {
            "request_id": "paso", "paso": "0017",
            "scripts": [{"script_key": "flow", "name": "流程", "steps": [
                {"step_key": "query", "kind": "http", "name": "查询", "request": {"url": "/order", "method": "GET"}},
            ]}],
        }
        other = await AutoTestProjectModel.create(project_name="0017", project_mark="B", created_user=self.user.username)
        both = await dispatch("get_script_context", {"kind": "projects", "query": "0017"}, ctx)
        self.assertEqual([row["project_id"] for row in both["items"]], [self.project.id, other.id])
        self.assertEqual(both["question"]["reason"], "ambiguous")
        with self.assertRaises(ToolError) as duplicate:
            await dispatch("prepare_script", create, ctx)
        self.assertEqual(duplicate.exception.code, "PROJECT_REQUIRED")
        self.assertEqual(len(duplicate.exception.details["choices"]), 2)
        self.assertFalse(await ctx.store.list("draft"))
        await AutoTestProjectModel.filter(id=other.id).update(state=1)
        draft = await dispatch("prepare_script", create, ctx)
        self.assertEqual(draft["scripts"][0]["project_id"], self.project.id)
        self.assertEqual(await AutoTestProjectModel.filter(state=1).count(), 1)
        with self.assertRaises(ToolError):
            await dispatch("prepare_script", {**create, "project_id": self.project.id}, ctx)

    async def test_remote_jmx_defaults_and_attribution(self) -> None:
        """通过OAuth上传脚本并核对账号归属、项目隔离和发布事务。

        :return: 无
        """
        await self.exercise_import_identity(shared=False)

    async def test_shared_account_import_identity(self) -> None:
        """核对共用平台授权时追问工号并保留正式账号归属。

        :return: 无
        """
        from applications.mcp.http import create_shared_app

        self.gateway = create_shared_app()
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=self.gateway), base_url=self.origin)
        )
        await self.exercise_import_identity(shared=True)

    async def exercise_import_identity(self, shared: bool) -> None:
        """验证个人和共享连接从上传到正式脚本的身份记录。

        :param shared: 是否使用共享账号
        :return: 无
        """
        from applications.autotest.models.autotest_case_model import AutoTestCaseModel
        from applications.autotest.models.autotest_step_model import AutoTestStepModel
        from applications.autotest.models.autotest_tag_model import AutoTestTagModel
        from applications.autotest.models.autotest_env_config_model import AutoTestEnvConfigModel
        from applications.autotest.services.autotest_runtime.exchange.assert_pipeline import AssertPipeline
        from applications.autotest.schemas.autotest_step_schema import StepAssertValidatorItem

        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            await self.setup_whitelist()
            token = await self.authorize("imports.read imports.write scripts.read scripts.write")

            async def call(name: str, **args: object) -> dict:
                """使用远端工具并断言业务状态。

                :param name: 工具名称
                :param args: 工具参数
                :return: 业务数据
                """
                reply = await self.rpc(
                    MCP_PATH, token, "tools/call", {"name": name, "arguments": args}
                )
                out = reply.json()["result"]["structuredContent"]
                self.assertTrue(out["ok"], out.get("error"))
                return out["data"]

            opening = {"action": "open", "request_id": "open-default"}
            expected = {"employee_no": "00127", "verified": False, "source": "self_reported"}
            if shared:
                for value, code in ((None, "EMPLOYEE_NO_REQUIRED"), ("  ", "EMPLOYEE_NO_REQUIRED"),
                                    (123, "INVALID_ARGUMENT"), ("invalid/value", "INVALID_ARGUMENT")):
                    args = opening if value is None else {**opening, "employee_no": value}
                    reply = await self.rpc(MCP_PATH, token, "tools/call", {
                        "name": "prepare_script_upload", "arguments": args,
                    })
                    error = reply.json()["result"]["structuredContent"]["error"]
                    self.assertEqual(error["code"], code)
                    if code == "EMPLOYEE_NO_REQUIRED":
                        self.assertIn("工号", error["details"]["prompt"])
                self.assertEqual(await AutoTestProjectModel.all().count(), 1)
                self.assertFalse(await user_store(self.user.id).list("upload"))
                self.assertFalse(await user_store(self.user.id).list("request"))
                opening["employee_no"] = " 00127 "
            else:
                forged = await self.rpc(MCP_PATH, token, "tools/call", {
                    "name": "prepare_script_upload", "arguments": {**opening, "employee_no": "00127"},
                })
                self.assertEqual(forged.json()["result"]["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")
            for extra in ({}, {"project_name": "不存在的应用"}):
                reply = await self.rpc(MCP_PATH, token, "tools/call", {
                    "name": "prepare_script_upload", "arguments": {**opening, **extra},
                })
                error = reply.json()["result"]["structuredContent"]["error"]
                self.assertEqual(error["code"], "PROJECT_REQUIRED")
                self.assertFalse(await user_store(self.user.id).list("upload"))
                self.assertFalse(await user_store(self.user.id).list("request"))
                self.assertEqual(await AutoTestProjectModel.all().count(), 1)
            if shared:
                opening["project_name"] = self.project.project_name
            else:
                opening["paso"] = self.project.project_mark
            opened = await call("prepare_script_upload", **opening)
            project = opened["project_id"]
            self.assertEqual(project, self.project.id)
            self.assertEqual(opened.get("operator"), expected if shared else None)
            self.assertEqual(opened, await call("prepare_script_upload", **opening))
            if shared:
                changed = await self.rpc(MCP_PATH, token, "tools/call", {
                    "name": "prepare_script_upload", "arguments": {**opening, "employee_no": "00228"},
                })
                self.assertEqual(changed.json()["result"]["structuredContent"]["error"]["code"], "REQUEST_KEY_REUSED")
                self.assertEqual(await AutoTestProjectModel.all().count(), 1)
            raw = b"""<jmeterTestPlan><hashTree><TestPlan/><hashTree>
            <ThreadGroup enabled="false"/><hashTree><DebugSampler/><hashTree/></hashTree>
            <ThreadGroup testname="active"/><hashTree>
            <HTTPSamplerProxy enabled="false" testname="skip"/><hashTree/>
            <HTTPSamplerProxy testname="orders">
            <stringProp name="HTTPSampler.domain">orders.invalid</stringProp>
            <stringProp name="HTTPSampler.path">/orders</stringProp>
            <stringProp name="HTTPSampler.method">GET</stringProp></HTTPSamplerProxy><hashTree>
            <JSONPathAssertion><stringProp name="JSON_PATH">$.data.number</stringProp>
            <boolProp name="JSONVALIDATION">false</boolProp></JSONPathAssertion><hashTree/>
            </hashTree><DebugSampler/><hashTree/></hashTree></hashTree></hashTree></jmeterTestPlan>"""
            uploaded = await call(
                "prepare_script_upload", action="upload", request_id="file-default",
                upload_session_id=opened["upload_session_id"],
                files=[{"name": "orders.jmx", "content_base64": base64.b64encode(raw).decode()}],
            )
            self.assertEqual(uploaded["uploader"].get("operator"), expected if shared else None)
            self.assertEqual(uploaded["uploader"]["user_id"], self.user.id)
            self.assertEqual(uploaded["uploader"]["username"].lower(), self.user.username.lower())
            imported = await call(
                "start_script_import", request_id="convert-default", project_id=project,
                file_id=uploaded["main_file_id"], enabled_only=True,
            )
            self.assertEqual(imported["summary"]["script_count"], 1)
            self.assertEqual(uploaded["uploader"], imported["uploader"])
            self.assertEqual(imported["questions"][0]["kind"], "ENV_REQUIRED")
            revision = {"action": "revise", "draft_id": imported["draft_id"]}
            await self.add_environment("http://orders.invalid", "80")
            ready = await call(
                "prepare_script", **revision, expected_revision=1, request_id="names-default",
                environment_answer={"question_id": imported["questions"][0]["question_id"],
                                    "env_name": "集成", "config_name": "订单服务"},
            )
            self.assertEqual(ready["uploads"][0]["uploader"], uploaded["uploader"])
            self.assertEqual(ready["state"], "ready_for_review", ready["questions"])
            self.assertEqual(await AutoTestTagModel.filter(tag_project=project).count(), 0)
            self.assertEqual(await AutoTestCaseModel.filter(case_project=project).count(), 0)
            save = dict(
                request_id="save-default", decision="confirm", draft_id=ready["draft_id"],
                expected_revision=ready["revision"], review_id=ready["review_id"],
                acknowledged_issue_ids=[i["issue_id"] for i in ready["issues"] if i["requires_ack"]],
            )
            # 审阅后配置失效时，事务内已补齐的公共接口和标签也必须回滚。
            config = AutoTestEnvConfigModel.filter(project_id=project)
            self.assertEqual(await config.update(state=1), 1)
            rejected = await self.rpc(
                MCP_PATH, token, "tools/call",
                {"name": "save_script", "arguments": {**save, "request_id": "rollback-default"}},
            )
            failure = rejected.json()["result"]["structuredContent"]
            self.assertFalse(failure["ok"])
            self.assertEqual(failure["error"]["code"], "NOT_FOUND")
            self.assertEqual(await AutoTestTagModel.filter(tag_project=project).count(), 0)
            self.assertEqual(await AutoTestCaseModel.filter(case_project=project).count(), 0)
            await config.update(state=0)
            saved = await call("save_script", **save)
            self.assertEqual(saved["uploads"], ready["uploads"])
            detail = await call("get_script_context", kind="case", case_id=saved["cases"][0]["case_id"])
            self.assertEqual(detail["uploads"], ready["uploads"])
            self.assertEqual(saved, await call("save_script", **save))
            case = await AutoTestCaseModel.get(id=saved["cases"][0]["case_id"])
            self.assertEqual(case.created_user.lower(), self.user.username.lower())
            tag = await AutoTestTagModel.get(tag_project=project, tag_name="AI生成")
            self.assertEqual(case.case_tags, [tag.id])
            asset = await AutoTestCaseModel.get(case_project=project, case_type="公共接口")
            self.assertTrue(asset.case_name.startswith("AI生成"))
            endpoint = await AutoTestStepModel.get(case_id=asset.id)
            self.assertEqual(endpoint.request_url, "/orders")
            self.assertFalse(endpoint.request_header)
            actual = await AutoTestStepModel.get(case_id=case.id)
            rule = StepAssertValidatorItem.model_validate(actual.assert_validators[-1])
            self.assertEqual(rule.expr, "$.data.number")
            for data, expected in (({}, False), ({"number": None}, True), ({"number": ""}, True), ({"number": 1}, True)):
                checks = AssertPipeline.run_assert_validators(assert_validators=[rule], response_json={"data": data})
                self.assertEqual(checks[0]["success"], expected)

    async def test_unbound_script_operator(self) -> None:
        """核对未绑定个人的MCP连接每次独立建稿均追问且工号不能替代鉴权。

        :return: 无
        """
        from mcp.shared.memory import create_connected_server_and_client_session
        from applications.mcp.gateway.server import Grant, grant, make_server

        await self.native.post("/yk/base/router/refresh")
        args = {
            "request_id": "manual", "project_id": self.project.id,
            "scripts": [{"script_key": "manual", "name": "手工建稿", "case_attr": "正案例",
                         "steps": [{"step_key": "wait", "kind": "wait", "name": "等待", "seconds": 0}]}],
        }
        scopes = frozenset({"scripts.write", "scripts.read"})
        for token in ("", self.platform_token):
            bound = grant.set(Grant(token, None, scopes))
            try:
                async with create_connected_server_and_client_session(make_server("scripts")) as client:
                    missing = await client.call_tool("prepare_script", args)
                    self.assertEqual(missing.structuredContent["error"]["code"], "EMPLOYEE_NO_REQUIRED")
                    reply = await client.call_tool("prepare_script", {**args, "employee_no": "A-003"})
                    if not token:
                        self.assertEqual(reply.structuredContent["error"]["code"], "UNAUTHENTICATED")
                        continue
                    draft = reply.structuredContent["data"]
                    self.assertEqual(draft["state"], "published")
                    self.assertEqual(draft["operator"]["employee_no"], "A-003")
                    save = {
                        "request_id": "save-manual", "decision": "confirm", "draft_id": draft["draft_id"],
                        "expected_revision": draft["revision"], "review_id": draft["review_id"],
                        "acknowledged_issue_ids": [i["issue_id"] for i in draft["issues"] if i["requires_ack"]],
                    }
                    saved = (await client.call_tool("save_script", save)).structuredContent["data"]
                    self.assertEqual(saved["operator"], draft["operator"])
                    case = saved["cases"][0]
                    detail = await client.call_tool("get_script_context", {"kind": "case", "case_id": case["case_id"]})
                    self.assertEqual(detail.structuredContent["data"]["operator"], draft["operator"])
                    copy = {
                        "action": "copy_case", "request_id": "copy-manual", "project_id": self.project.id,
                        "case_id": case["case_id"], "expected_case_version": case["case_version"], "name": "副本",
                    }
                    prompt = await client.call_tool("prepare_script", copy)
                    self.assertEqual(prompt.structuredContent["error"]["code"], "EMPLOYEE_NO_REQUIRED")
                    cloned = await client.call_tool("prepare_script", {**copy, "employee_no": "B-004"})
                    self.assertEqual(cloned.structuredContent["data"]["state"], "published")
                    self.assertNotEqual(cloned.structuredContent["data"]["cases"][0]["case_id"], case["case_id"])
                    self.assertEqual(cloned.structuredContent["data"]["operator"]["employee_no"], "B-004")
            finally:
                grant.reset(bound)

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
                    "request": {"url": "https://FIXTURE.invalid:443" + path, "method": "POST", "body_kind": "json", "body": body},
                }
            )
        async with self.gateway.app.router.lifespan_context(self.gateway.app):
            await self.setup_whitelist()
            token = await self.authorize(
                "scripts.read scripts.write scripts.execute reports.read tasks.read tasks.write tasks.schedule "
                "imports.read imports.write"
            )

            async def call(name: str, args: dict) -> dict:
                """调用已获授权的MCP工具并检查返回的业务状态。

                :param name: 工具名
                :param args: 入参
                :return: 成功数据
                """
                reply = await self.rpc(
                    MCP_PATH, token, "tools/call", {"name": name, "arguments": args}
                )
                outcome = reply.json()["result"]["structuredContent"]
                self.assertTrue(outcome["ok"], outcome.get("error"))
                return outcome["data"]

            session = await call(
                "prepare_script_upload",
                {"action": "open", "request_id": "session", "project_id": project},
            )
            source = b"import requests\nrequests.get('https://fixture.invalid/orders',allow_redirects=False)\n"
            upload = await call(
                "prepare_script_upload",
                {
                    "action": "upload",
                    "request_id": "file",
                    "upload_session_id": session["upload_session_id"],
                    "files": [{"name": "orders.py", "content_base64": base64.b64encode(source).decode()}],
                },
            )
            imported = await call(
                "start_script_import",
                {"request_id": "convert", "project_id": project, "file_id": upload["main_file_id"]},
            )
            manifest = await call("get_script_import", {"import_id": imported["import_id"]})
            self.assertEqual(manifest["draft_id"], imported["draft_id"])
            self.assertFalse(manifest["environment_matches"])
            self.assertEqual(manifest["questions"][0]["choices"][0]["env_id"], env.id)

            draft = await call(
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
            publication = await call("save_script", save)
            store = user_store(self.user.id)
            receipt_key = hashlib.sha256(b"save_script/save").hexdigest()
            receipt = await store.get("request", receipt_key)
            await store.put("request", receipt_key, {**receipt, "state": "pending", "began": 0})
            self.assertEqual(await call("save_script", save), publication)
            self.assertEqual(await AutoTestCaseModel.filter(case_name="真实传值").count(), 1)
            case_id = publication["cases"][0]["case_id"]
            creator = (await AutoTestCaseModel.get(id=case_id)).created_user
            self.assertEqual(creator.casefold(), self.user.username.casefold())
            self.assertEqual(publication["cases"][0]["created_user"], creator)
            detail = await call("get_script_context", {"kind":"case","case_id":case_id})
            self.assertEqual(detail["created_user"], creator)
            plan = await call("run_script", {"action": "preview", "target": {"case_id": case_id}})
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
                run = await call("run_script", submit)
                self.assertEqual(await call("run_script", submit), run)
            self.assertEqual(received, [{"sku": "book"}, {"orderId": 42}])
            self.assertEqual(run["status"], "passed")
            report = await call(
                "inspect_script_report",
                {"selector": {"run_id": run["run_id"]}, "only_failed": False},
            )
            self.assertIn(run["report_codes"][0], str(report))

            # 从真实发布回执创建任务，核对网关、原生任务和Worker使用同一授权摘要与发布批次。
            from celery_scheduler.tasks.task_autotest_case import _run_autotest_task_impl
            from enums import AutoTestReportType

            spec = {
                "name": "订单发布验证",
                "paso": "ORDER",
                "target": {
                    "case_ids": [case_id],
                    "cases_execute_config": {
                        str(case_id): {"steps_execute_config": {
                            str(item["step_id"]): {
                                "env_id": item["env_id"], "config_mode": item["config_mode"], "config_type": "APP"
                            }
                            for item in plan["resolved_environments"]
                        }}
                    },
                },
                "devops_publish_run": True,
                "schedule": {
                    "task_periodic_expr": "执行N次",
                    "task_schedule_expr": {"trigger_cycle": "daily", "trigger_times": ["09:00:00"]},
                },
            }
            pending = await call("create_execution_task", {"action": "preview", "spec": spec})
            self.assertTrue(pending["normalized_spec"]["devops_publish_run"])
            created = await call(
                "create_execution_task",
                {"action": "submit", "request_id": "create-task", "plan_id": pending["plan_id"]},
            )
            task_id = created["task_id"]
            self.assertEqual(created["project_id"], project)
            current = await call("get_script_context", {"kind": "task", "task_id": task_id})
            self.assertTrue(current["devops_publish_run"])
            self.assertEqual(current["config_hash"], created["config_hash"])
            await call(
                "set_task_schedule",
                {"task_id": task_id, "expected_config_hash": current["config_hash"], "action": "start", "request_id": "start-task"},
            )
            batch = "1700000000-ABCDEF0123456789ABCDEF0123456789"
            with patch.object(httpx.AsyncClient, "request", receive):
                dispatched = await _run_autotest_task_impl(task_id, AutoTestReportType.ASYNC_EXEC, batch_code=batch)
            self.assertEqual(dispatched["success_cases"], 1)
            receipt = await call("get_script_context", {"kind": "run", "run_id": batch})
            self.assertEqual(receipt["status"], "passed")
            self.assertEqual(receipt["report_codes"], [dispatched["reports"][0]["report_code"]])

    async def exercise_gateway(self) -> None:
        """执行位于同一异步任务的SDK会话。

        :return: 无
        """
        public = await self.client.get("/.well-known/oauth-protected-resource" + MCP_PATH)
        self.assertEqual(public.json()["resource"], self.origin + MCP_PATH)
        await self.setup_whitelist()
        token = await self.authorize("scripts.read scripts.write")
        self.assertNotEqual(token, self.platform_token)
        init = await self.rpc(
            MCP_PATH,
            token,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        self.assertEqual(init.json()["result"]["serverInfo"]["name"], "ScriptRunner")
        tools = (await self.rpc(MCP_PATH, token, "tools/list", {})).json()["result"]["tools"]
        self.assertCountEqual([tool["name"] for tool in tools], [
            "get_script_context", "prepare_script", "verify_script_samples", "save_script",
            "inspect_script_report", "run_script", "create_execution_task", "set_task_schedule",
            "prepare_script_upload", "start_script_import", "get_script_import",
        ])
        denied = await self.rpc(MCP_PATH, token, "tools/call", {
            "name": "prepare_script_upload", "arguments": {"action": "open", "request_id": "denied"},
        })
        self.assertEqual(denied.json()["result"]["structuredContent"]["error"]["code"], "FORBIDDEN")
        for tool, arguments in (
            ("get_script_context", {"kind": "projects"}),
            ("prepare_script", {"request_id": "no-project", "scripts": [{
                "script_key": "flow", "name": "查询", "steps": [
                    {"step_key": "read", "kind": "http", "name": "查询", "request": {"url": "/query", "method": "GET"}},
                ],
            }]}),
        ):
            response = await self.rpc(MCP_PATH, token, "tools/call", {"name": tool, "arguments": arguments})
            result = response.json()["result"]
            content = result["structuredContent"]
            self.assertEqual(json.loads(result["content"][0]["text"]), content)
            if tool == "get_script_context":
                question = content["data"]["question"]
            else:
                self.assertEqual(content["error"]["code"], "PROJECT_REQUIRED")
                question = content["error"]["details"]
            self.assertIn("1. MCP订单（PASO order）", question["prompt"])
            self.assertEqual(question["choices"][0]["project_id"], self.project.id)
        capture = await self.native.post(
            "/zsj/autotest/mcp/capture/create", headers={"token": self.whitelist_token},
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
                MCP_PATH, token, "tools/call", {"name": "prepare_script", "arguments": payload}
            )
            return resp.json()["result"]["structuredContent"]

        first = await prepare(args)
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["data"]["state"], "published")
        self.assertTrue(first["data"]["cases"][0]["case_id"])
        self.assertEqual(first, await prepare(args))
        reader = await self.authorize("scripts.read")
        sample = {"draft_id": first["data"]["draft_id"], "revision": first["data"]["revision"]}
        for purpose, allowed in [("diagnostic", True), ("baseline", False)]:
            check = await self.rpc(
                MCP_PATH,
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
            MCP_PATH,
            token,
            "tools/call",
            {"name": "run_script", "arguments": {"action": "preview", "target": {"case_id": 1}}},
        )
        self.assertEqual(denied.json()["result"]["structuredContent"]["error"]["code"], "FORBIDDEN")
