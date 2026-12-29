"""第三方导入路由、权限及平台数据源联调。"""

import asyncio
import json
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import FastAPI
from tortoise import Tortoise

from applications.autotest.models.autotest_case_model import AutoTestCaseModel as Case
from applications.autotest.models.autotest_data_source_model import AutoTestDataSourceModel as Source
from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel as Bind, AutoTestEnvConfigModel as Config
from applications.autotest.models.autotest_env_model import AutoTestEnvModel as Env
from applications.autotest.models.autotest_project_model import AutoTestProjectModel as Project
from applications.autotest.models.autotest_step_model import AutoTestStepModel as Step
from applications.autotest.models.autotest_tag_model import AutoTestTagModel as Tag
from applications.autotest.services.autotest_dataset_loader import DatasetLoader
from applications.autotest.services.autotest_runtime.datagram.json_replace import JsonDatagram
from applications.autotest.services.autotest_runtime.datagram.xml_replace import XmlDatagram
from applications.autotest.services.autotest_runtime.protocol_tcp import resolve_tcp_frame_config
from applications.autotest.services.autotest_step_crud import AutoTestStepCrud
from applications.autotest.services.autotest_step_engine import AutoTestStepExecutionEngine
from applications.autotest.schemas.autotest_step_schema import StepsExecuteConfigBase
from applications.base.models.role_model import Role
from applications.base.schemas.token_schema import JWTPayload
from applications.user.models.accept_user_model import AcceptUser
from applications.user.models.user_model import User
from configure import PROJECT_CONFIG
from core.middlewares.auth_middleware import auth_middleware
from core.initializations import register_routers
from core.initializations.permission_contract import bind_route_contracts, validate_route_contracts
from enums import AutoTestReportType, AutoTestCaseType, AutoTestStepType, BuiltinRoleCode, DataScopeEnum
from services import create_access_token

URL = "/yk/autotest/integration/v1/import"


def token(user: User) -> str:
    """为内存数据库测试账号生成短期令牌。

    :param user: 测试账号
    :return: 测试令牌
    """
    return create_access_token(data=JWTPayload(
        user_id=user.id, username=user.username, state=0, is_superuser=user.is_superuser,
        exp=datetime.now(timezone.utc) + timedelta(minutes=5),
    ))


class TestIntegration(unittest.IsolatedAsyncioTestCase):
    """在隔离数据库中使用完整路由和真实权限依赖。"""

    async def asyncSetUp(self) -> None:
        """初始化临时平台并刷新权限。

        :return: 无返回值
        """
        await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
        self.addAsyncCleanup(Tortoise.close_connections)
        await Tortoise.generate_schemas()
        # SQLite 缺少权限查询用到的 MySQL LEFT 函数。
        connection = Tortoise.get_connection("default")._connection
        await connection.create_function("LEFT", 2, lambda value, size: value[:size])
        app = FastAPI()
        app.middleware("http")(auth_middleware)
        register_routers(app)
        bind_route_contracts(app)
        self.assertFalse(validate_route_contracts(app))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        role = await Role.create(code=BuiltinRoleCode.USER.value, name="用户", select_scope=DataScopeEnum.ALL,
                                 update_scope=DataScopeEnum.ALL)
        admin = await User.create(username="TESTADMIN", alias="测试", password=secrets.token_hex(), is_superuser=True)
        self.normal_token = token(admin)
        sync = await self.client.post("/yk/base/router/refresh", headers={"token": self.normal_token})
        self.assertEqual(sync.json()["message"], "刷新成功")
        self.assertTrue(await role.routers.filter(path=URL).exists())
        user = await User.create(username="SYNC", alias="导入", password=secrets.token_hex(), user_type=9)
        await user.roles.add(role)
        self.headers = {"token": token(user)}
        await AcceptUser.create(user_id=user.id, token=self.headers["token"])
        await User.create(username="CS1234", alias="归属", password=secrets.token_hex())
        self.project = await Project.create(project_name="测试应用", project_mark="CRPBC", created_user="SYNC")
        self.template = dict(PASO=" cr Pbc ", interface_name="A0838Q001", env_name="UAT", config_name="crpbc-uat",
                             tag_mode="征信查询", tag_name="个人信用报告", ip="127.0.0.1", port=1234)
        self.payload: dict[str, Any] = {
            "created_user": " cs1234 ",
            "interface": dict(self.template, method="POST", url="/query", body={"code": "04", "num": 1}),
            "cases": [{"type": "正", "name": "场景", "test_data": {"code": "05", "num": 0}},
                      {"type": "正", "name": "场景"}, {"type": "正", "name": "场景", "test_data": {"code": "#NULL"}},
                      {"type": "反", "name": "场景", "test_data": {"code": "#不发送"}}],
        }

    async def submit(self, expected: int = 200) -> dict[str, Any]:
        """提交导入并检查回执。

        :param expected: 预期状态码
        :return: 回执内容
        """
        response = await self.client.post(URL, json=self.payload, headers=self.headers)
        receipt = response.json()
        self.assertEqual(response.status_code, expected, receipt)
        self.assertEqual(receipt["code"], "000000" if expected == 200 else "999999")
        if expected != 200:
            self.assertEqual([v for k, v in receipt.items() if k.endswith("_count")], [0] * 4)
        return receipt

    async def test_import(self) -> None:
        """验证接口和脚本归属、引用、数据源和实际报文替换。

        :return: 无返回值
        """
        receipt = await self.submit()
        self.assertEqual((receipt["interface_count"], receipt["script_count"], receipt["positive_case_count"],
                          receipt["negative_case_count"]), (1, 2, 3, 1))
        public = await Case.get(case_type=AutoTestCaseType.PUBLIC_API)
        self.assertEqual(public.owner_user, "CS1234")
        self.assertFalse(public.case_tags)
        self.assertEqual(await Case.filter(owner_user="CS1234", created_user="SYNC").count(), 3)
        self.assertEqual(await Step.filter(created_user="SYNC").count(), 3)
        self.assertEqual(await Source.filter(created_user="SYNC").count(), 2)
        step = await Step.get(case_id=public.id)
        self.assertEqual(step.request_config_mode, (await Config.get()).config_mode)
        self.assertEqual(step.request_project_id, self.project.id)
        self.assertEqual((await Env.get()).env_name, "UAT")
        script = await Case.get(case_name="A0838Q001-正案例")
        self.assertEqual(script.owner_user, "CS1234")
        self.assertEqual(script.case_tags, [(await Tag.get()).id])
        quote = await Step.get(case_id=script.id)
        self.assertEqual((quote.quote_case_id, quote.step_type), (public.id, AutoTestStepType.QUOTE_PUBLIC_API))
        source = await Source.get(id=quote.data_source_id)
        self.assertEqual(source.dataset_names, ["场景", "场景-1", "场景-2"])
        self.assertEqual(source.dataset["场景-1"]["body"], {})
        self.assertEqual(source.dataframe[1][source.dataframe[0].index("$.code")], "05")
        data = await DatasetLoader.load_dataset_for_request_step(
            case_id=script.id, step_code=quote.step_code, dataset_name="场景", executing_quote_case_id=None,
        )
        # 替换会原地修改请求体，正反场景各自从原始报文开始。
        positive = JsonDatagram.replace_json_datagram(body_map=data["body"], request_body=step.request_body.copy())
        self.assertEqual(positive["request_body"], {"code": "05", "num": 0})
        negative = await Source.exclude(id=source.id).first()
        overrides = negative.dataset["场景"]["body"]
        self.assertEqual(overrides, {"$.code": "#不发送"})
        replaced = JsonDatagram.replace_json_datagram(body_map=overrides, request_body=step.request_body.copy())
        self.assertEqual(replaced["request_body"], {"num": 1})
        sent = await self.execute_http("A0838Q001-反案例", "场景")
        self.assertEqual(json.loads(sent.content), {"num": 1})
        self.assertEqual(str(sent.url), "http://127.0.0.1:1234/query")
        default = await self.execute_http(script.case_name, "场景-1")
        self.assertEqual(json.loads(default.content), {"code": "04", "num": 1})
        null_value = await self.execute_http(script.case_name, "场景-2")
        self.assertIsNone(json.loads(null_value.content)["code"])
        self.assertIn("接口名称重复", (await self.submit(409))["message"])
        self.assertEqual(await Case.all().count(), 3)

    async def test_search_imported_interfaces_by_owner(self) -> None:
        """验证同一令牌为不同归属人导入同名接口后可按所属人筛选。

        :return: 无返回值
        """
        await self.submit()
        await User.create(username="CS5678", alias="另一归属人", password=secrets.token_hex())
        self.payload["created_user"] = "CS5678"
        await self.submit()
        self.assertEqual(await Case.filter(created_user="SYNC").count(), 6)
        response = await self.client.post(
            "/yk/autotest/case/search", headers=self.headers,
            json={"case_types": ["公共接口"], "owner_user": "CS5678", "case_project": self.project.id},
        )
        self.assertEqual(response.status_code, 200)
        rows = response.json()["data"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["owner_user"], "CS5678")
        self.assertEqual(rows[0]["created_user"], "SYNC")
        self.assertEqual(rows[0]["case_name"], self.template["interface_name"])
        scripts = await Case.filter(owner_user="CS5678", case_type=AutoTestCaseType.PRIVATE_SCRIPT).values_list(
            "id", flat=True,
        )
        self.assertEqual(await Step.filter(case_id__in=scripts, quote_case_id=rows[0]["case_id"]).count(), 2)

    async def test_tcp(self) -> None:
        """验证XML路径、长度头与结束符。

        :return: 无返回值
        """
        self.payload["interface"] = dict(self.template, protocol="tcp", body_type="xml",
                                         body="<Request><code>04</code></Request>", tcp_radix="10进制",
                                         tcp_radix_length=8)
        self.payload["cases"] = [{"type": "反", "name": "空格", "test_data": {"code": "#单个空格"}}]
        result = await self.submit()
        self.assertEqual((result["script_count"], result["positive_case_count"]), (1, 0))
        step = await Step.get(step_type=AutoTestStepType.TCP)
        self.assertEqual(resolve_tcp_frame_config(step).radix_length, 8)
        body = (await Source.get()).dataset["空格"]["body"]
        self.assertEqual(body, {"./code": "#单个空格"})
        self.assertIn("<code> </code>", XmlDatagram.replace_xml_datagram(body, step.request_text))
        self.payload["interface"].update(interface_name="第二个", tcp_request_end_symbol=r"\r\n")
        await self.submit(422)
        del self.payload["interface"]["tcp_radix_length"]
        self.payload["interface"].update(tcp_radix="不使用", tcp_response_end_symbol=r"\r\n")
        await self.submit()
        config = resolve_tcp_frame_config(await Step.get(step_name="第二个", step_type=AutoTestStepType.TCP))
        self.assertEqual((config.request_end_symbol, config.response_end_symbol), (b"\r\n", b"\r\n"))
        self.assertEqual(await Config.all().count(), 1)
        self.assertEqual(await Tag.all().count(), 1)

    async def test_get(self) -> None:
        """验证不处理GET查询参数时仍保留场景。

        :return: 无返回值
        """
        self.payload["interface"] = dict(self.template, method="GET", url="/query", get_param={"code": "04"})
        await self.submit()
        step = await Step.get(step_type=AutoTestStepType.HTTP)
        self.assertIsNone(step.request_params)
        self.assertEqual(step.request_url, "/query")
        source = await Source.get(case_id=(await Case.get(case_name="A0838Q001-正案例")).id)
        self.assertEqual(len(source.dataframe), 4)
        self.assertEqual(len(source.dataset_names), 3)
        self.assertEqual(source.dataset["场景"]["body"], {})
        sent = await self.execute_http("A0838Q001-正案例", "场景")
        self.assertEqual((sent.method, sent.url.query, sent.content), ("GET", b"", b""))

    async def test_rollback(self) -> None:
        """在创建反脚本时触发重复校验并核对事务回滚。

        :return: 无返回值
        """
        await Case.create(case_name="A0838Q001-反案例", case_project=self.project.id,
                          owner_user="CS1234", case_type=AutoTestCaseType.PRIVATE_SCRIPT)
        self.assertIn("脚本名称重复", (await self.submit(409))["message"])
        self.assertEqual(await Case.all().count(), 1)
        self.assertFalse(await Step.all().exists())
        self.assertFalse(await Source.all().exists())
        self.assertFalse(await Env.all().exists())
        self.assertFalse(await Config.all().exists())
        self.assertFalse(await Tag.all().exists())

    async def test_restore(self) -> None:
        """验证软删恢复不混入旧请求和旧场景。

        :return: 无返回值
        """
        await self.submit()
        await Case.all().update(state=1)
        await Step.all().update(state=1)
        await Tag.all().update(state=1)
        await Bind.all().update(state=1)
        await Config.all().update(state=1)
        self.payload["interface"].update(body={"new": "01"}, port=5678)
        self.payload["cases"] = [{"type": "正", "name": "新场景", "test_data": {"new": "02"}}]
        await self.submit()
        self.assertEqual(await Case.filter(state=0).count(), 2)
        self.assertEqual(await Step.filter(state=0).count(), 2)
        self.assertEqual((await Source.get(state=0, case_id=(await Case.get(case_name="A0838Q001-正案例")).id))
                         .dataset_names, ["新场景"])
        self.assertEqual((await Config.get()).config_port, "5678")
        self.assertEqual((await Bind.get()).state, 0)
        self.assertEqual((await Tag.get()).state, 0)
        self.payload["interface"].update(interface_name="地址不同", port=1234)
        await self.submit(422)
        self.assertFalse(await Case.filter(case_name="地址不同").exists())

    async def test_auth(self) -> None:
        """拒绝普通用户、失效令牌和不存在的归属人。

        :return: 无返回值
        """
        self.payload["created_user"] = "MISSING"
        self.assertIn("归属人工号", (await self.submit(422))["message"])
        self.headers = {"token": self.normal_token}
        self.assertIn("白名单", (await self.submit(403))["message"])
        meta = await AcceptUser.get()
        self.headers = {"token": meta.token}
        await AcceptUser.all().update(expire_time=datetime.now(timezone.utc) - timedelta(days=1))
        expired = await self.client.post(URL, json=self.payload, headers=self.headers)
        self.assertEqual(expired.status_code, 401)
        await AcceptUser.all().update(expire_time=None, token=None)
        revoked = await self.client.post(URL, json=self.payload, headers=self.headers)
        self.assertEqual(revoked.status_code, 401)
        missing = await self.client.post(URL, json=self.payload)
        self.assertEqual(missing.status_code, 401)
        self.assertFalse(await Case.all().exists())

    async def test_invalid(self) -> None:
        """拒绝无效模板、同一归属人的重复接口和歧义字段。

        :return: 无返回值
        """
        template = self.payload["interface"]
        template.update(body_type="xml", body="<broken>")
        await self.submit(422)
        template.update(body_type="json", body={"one": {"code": 1}, "two": {"code": 2}})
        await self.submit(422)
        self.payload["cases"] = [{"type": "正", "name": "精确路径", "test_data": {"$.one.code": 3}}]
        template.update(port=0)
        await self.submit(422)
        template.update(port=1234)
        await Case.create(case_name=template["interface_name"], case_project=self.project.id,
                          owner_user="CS1234", case_type=AutoTestCaseType.PUBLIC_API)
        self.assertIn("接口名称重复", (await self.submit(409))["message"])
        self.assertFalse(await Config.all().exists())

    async def test_import_with_same_name_from_platform(self) -> None:
        """验证平台和导入入口按归属人区分同名接口，脚本仅引用本次导入的接口。

        :return: 无返回值
        """
        user = await User.get(username="CS1234")
        await user.roles.add(await Role.get(code=BuiltinRoleCode.USER.value))
        name = self.template["interface_name"]
        created = await self.client.post(
            "/yk/autotest/case/create", headers={"token": token(user)},
            json={"case_project": self.project.id, "case_type": "公共接口", "case_name": name},
        )
        old_id = created.json()["data"]["case_id"]
        before = await Case.filter(id=old_id).values()
        self.assertIn("接口名称重复", (await self.submit(409))["message"])
        await User.create(username="CS5678", alias="另一归属人", password=secrets.token_hex())
        self.payload["created_user"] = "CS5678"
        await self.submit()
        imported = await Case.get(case_project=self.project.id, case_type=AutoTestCaseType.PUBLIC_API,
                                  case_name=name, owner_user="CS5678")
        self.assertNotEqual(imported.id, old_id)
        self.assertEqual(await Case.filter(id=old_id).values(), before)
        self.assertEqual(await Step.filter(quote_case_id=imported.id).count(), 2)
        self.assertFalse(await Step.filter(quote_case_id=old_id).exists())
        self.assertIn("接口名称重复", (await self.submit(409))["message"])

    async def test_restore_only_matching_owner(self) -> None:
        """恢复报文归属人的软删接口时保留令牌账号的同名接口。

        :return: 无返回值
        """
        key = dict(case_name=self.template["interface_name"], case_project=self.project.id,
                   case_type=AutoTestCaseType.PUBLIC_API)
        deleted = await Case.create(**key, owner_user="CS1234", state=1)
        other = await Case.create(**key, owner_user="SYNC")
        await self.submit()
        self.assertEqual((await Case.get(id=deleted.id)).state, 0)
        self.assertEqual(await Case.filter(**key, state=0).count(), 2)
        self.assertEqual(await Step.filter(quote_case_id=deleted.id).count(), 2)
        self.assertFalse(await Step.filter(case_id=other.id).exists())

    async def execute_http(self, name: str, scene: str) -> httpx.Request:
        """运行引用脚本并在HTTP传输边界记录报文。

        :param name: 脚本名称
        :param scene: 数据场景
        :return: 引擎发送的请求
        """
        sent = []

        def record(request: httpx.Request) -> httpx.Response:
            """记录完整请求并返回测试响应。

            :param request: HTTP请求
            :return: 成功响应
            """
            sent.append(request)
            response = httpx.Response(200, json={"ok": True})
            response.elapsed = timedelta(milliseconds=1)
            return response

        script = await Case.get(case_name=name)
        tree = await AutoTestStepCrud().get_case_tree(case_id=script.id)
        step = tree.root_steps[0].quote_steps[0]
        config = StepsExecuteConfigBase(env_id=(await Bind.get()).id, config_type="APP",
                                       config_mode=step.request_config_mode)
        async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
            engine = AutoTestStepExecutionEngine(http_client=client)
            result = await engine.execute_case(
                {"case_id": script.id, "case_name": name, "case_code": script.case_code}, tree.root_steps,
                AutoTestReportType.SYNC_EXEC, steps_execute_config={str(step.step_id): config}, dataset_name=scene,
            )
        self.assertEqual(result[3]["failed_steps"], 0, result[1])
        self.assertEqual(len(sent), 1)
        return sent[0]

    async def test_http_formats(self) -> None:
        """验证XML、原文、两种文本表单的步骤存储与执行。

        :return: 无返回值
        """
        self.payload["cases"] = [{"name": "替换", "type": "正", "test_data": {"code": "05"}}]
        template = self.payload["interface"]
        template.update(body_type="xml", body="<Request><code>04</code></Request>", headers={"X-Test": "1"})
        await self.submit()
        xml = await self.execute_http("A0838Q001-正案例", "替换")
        self.assertIn(b"<code>05</code>", xml.content)
        self.assertEqual(xml.headers["X-Test"], "1")
        template.update(interface_name="原文", body_type="raw", body="order|${code}")
        await self.submit()
        self.assertEqual((await self.execute_http("原文-正案例", "替换")).content, b"order|05")
        template.update(interface_name="编码表单", body_type="x-www-form-urlencoded", body={"code": "04"})
        await self.submit()
        self.assertEqual((await self.execute_http("编码表单-正案例", "替换")).content, b"code=05")
        template.update(interface_name="文本表单", body_type="form-data")
        await self.submit()
        form = await self.execute_http("文本表单-正案例", "替换")
        self.assertIn(b"05", form.content)
        self.assertTrue(await Step.filter(step_name="文本表单", request_args_type="form-data").exists())

    async def test_concurrent_duplicate(self) -> None:
        """验证同一白名单账号并发提交同一接口只导入一次。

        :return: 无返回值
        """
        responses = await asyncio.gather(
            self.client.post(URL, json=self.payload, headers=self.headers),
            self.client.post(URL, json=self.payload, headers=self.headers),
        )
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        self.assertEqual(await Case.all().count(), 3)
        self.assertEqual(await Source.all().count(), 2)

    async def test_scene_names_and_paths(self) -> None:
        """验证名称序号避让、同名叶子完整路径及替换标记。

        :return: 无返回值
        """
        self.payload["interface"]["body"] = {"a": {"code": "01"}, "b": {"code": "02"}}
        self.payload["cases"] = [
            {"type": "正", "name": "组合", "test_data": {"$.a.code": "#空字符串", "$.b.code": "#单个空格"}},
            {"type": "正", "name": "组合"},
            {"type": "正", "name": "组合-1"},
        ]
        await self.submit()
        self.assertEqual((await Source.get()).dataset_names, ["组合", "组合-2", "组合-1"])
        sent = await self.execute_http("A0838Q001-正案例", "组合")
        self.assertEqual(json.loads(sent.content), {"a": {"code": ""}, "b": {"code": " "}})
