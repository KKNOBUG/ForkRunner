"""使用隔离数据库验证MCP运行与调度边界。"""

import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tortoise import Tortoise

from applications.mcp.tests.mysql_fixture import setup_mysql
from applications.mcp.errors import ToolError
from applications.mcp.services.operations.policy import inspect_tree
from applications.mcp.schemas.execution_schema import CaseOptions
from applications.mcp.services.operations.execution import execute_case, snapshot
from applications.mcp.tasks.contract import DELEGATION
from applications.mcp.services.operations.task import delegated_batch, enable_task, stop_task, task_config_hash
from applications.mcp.runtime.json_body import render_json
from applications.autotest.models.autotest_case_model import AutoTestCaseModel
from applications.autotest.models.autotest_data_source_model import AutoTestDataSourceModel
from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
from applications.autotest.models.autotest_env_model import AutoTestEnvModel
from applications.autotest.models.autotest_project_model import AutoTestProjectModel
from applications.autotest.models.autotest_report_model import AutoTestReportModel
from applications.autotest.models.autotest_step_model import AutoTestStepModel
from applications.autotest.models.autotest_task_model import AutoTestTaskModel
from applications.autotest.schemas.autotest_step_schema import StepVariablesBase
from core.exceptions import ParameterException
from enums import AutoTestReportType
import httpx


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        """创建仅本测试可见的原生表和接口配置。

        :return: 无
        """
        await setup_mysql(self)
        await Tortoise.generate_schemas()
        self.user = SimpleNamespace(id=1, username="TESTER", is_superuser=True, token_version=1)
        self.app = await AutoTestProjectModel.create(project_name="订单", project_mark="orders")
        enum = await AutoTestEnvModel.create(env_name="SANDBOX")
        self.env = await AutoTestEnvBindModel.create(project_id=self.app.id, env_enum=enum, env_type="APP")
        self.config = await AutoTestEnvConfigModel.create(
            env_bind=self.env,
            project_id=self.app.id,
            env_type="APP",
            config_host="https://orders.example.test",
            config_name="订单",
            config_mode="orders",
        )
        asset = await AutoTestCaseModel.create(
            case_name="查询订单", case_type="公共接口", case_project=self.app.id
        )
        self.case = await AutoTestCaseModel.create(
            case_name="订单验证",
            case_type="用户脚本",
            case_project=self.app.id,
            session_variables=[{"key": "count", "value": 42}],
        )
        step = {
            "step_type": "HTTP请求",
            "step_no": 1,
            "step_name": "查询",
            "request_url": "/orders",
            "request_method": "POST",
            "request_project_id": self.app.id,
            "request_config_mode": "orders",
            "request_args_type": "json",
            "request_body": {"n": "${mcp_json_integer(count)}"},
        }
        await AutoTestStepModel.create(case_id=asset.id, **step)
        self.step = await AutoTestStepModel.create(case_id=self.case.id, **step)
        self.configs = {
            str(self.step.id): {"env_id": self.env.id, "config_type": "APP", "config_mode": "orders"}
        }
        self.options = CaseOptions(steps_execute_config=self.configs)

    async def test_schedule_dispatch_arguments(self) -> None:
        """验证普通任务沿用原派发参数且仅委托任务携带触发时间。

        :return: 无
        """
        from celery_scheduler.tasks.task_autotest_case import _scan_and_dispatch_impl, run_autotest_task
        from applications.mcp.tasks.schedule import dispatch_due

        config = dict(
            task_project=self.app.id, task_case_ids=[self.case.id], task_type="多个用例执行",
            task_execute_mode="串行执行", task_enabled=True, last_execute_time=datetime(2019, 1, 1),
            task_schedule_expr={"trigger_dates": ["2020-01-01 09:00:00"]}, task_periodic_expr="执行1次",
        )
        native = await AutoTestTaskModel.create(task_name="普通任务", **config)
        delegated = await AutoTestTaskModel.create(task_name="受托任务", reserve_2={DELEGATION: {"owner": 1}}, **config)
        with patch.object(run_autotest_task, "apply_async") as enqueue:
            self.assertEqual(await _scan_and_dispatch_impl(), {"scanned": 2, "dispatched": 2})
            delegated.task_schedule_expr = {}
            self.assertFalse(dispatch_due(delegated, enqueue))
        self.assertEqual(enqueue.call_count, 2)
        messages = {item.kwargs["__task_id"]: item.kwargs for item in enqueue.call_args_list}
        self.assertEqual(messages[native.id], {"args": [native.id], "__task_id": native.id})
        self.assertEqual(messages[delegated.id], {
            "args": [delegated.id], "__task_id": delegated.id, "kwargs": {"scheduled_for": "2020-01-01T09:00:00"},
        })

    async def test_native_task_keeps_platform_batch_and_report(self) -> None:
        """验证未委托任务按原生配置执行并透传发布批次号。

        :return: 无
        """
        from inspect import signature
        from celery_scheduler.tasks.task_autotest_case import _run_autotest_task_impl, run_autotest_task

        await AutoTestStepModel.filter(id=self.step.id).update(request_body={"count": "${count}"})
        task = await AutoTestTaskModel.create(
            task_name="原生批量执行", task_project=self.app.id, task_case_ids=[self.case.id],
            task_type="多个用例执行", task_execute_mode="串行执行",
            cases_execute_config={str(self.case.id): {"steps_execute_config": self.configs}},
        )
        batch = "native-batch"
        response = httpx.Response(200, json={}, request=httpx.Request("POST", self.config.config_host + "/orders"))
        response.elapsed = timedelta(milliseconds=1)
        args = (task.id, AutoTestReportType.ASYNC_EXEC, None, batch)
        self.assertEqual(signature(run_autotest_task.run).bind(*args).arguments["batch_code"], batch)
        with patch("httpx.AsyncClient.request", AsyncMock(return_value=response)) as send:
            result = await _run_autotest_task_impl(*args)
        self.assertTrue(result["success"])
        self.assertEqual(result["success_cases"], 1)
        self.assertEqual(result["batch_code"], batch)
        self.assertEqual(send.await_count, 1)
        self.assertEqual(send.await_args.kwargs["json"], {"count": "42"})
        self.assertEqual(await AutoTestReportModel.filter(batch_code=batch, task_code=task.task_code).count(), 1)

    async def test_frozen_tree_target_and_typed_wire_value(self) -> None:
        """执行冻结定义并核对最终HTTP参数及原生报告。

        :return: 无
        """
        frozen = await snapshot(self.user, self.case.id, self.options)
        await AutoTestEnvConfigModel.filter(id=self.config.id).update(
            config_host="https://changed.example.test"
        )
        await AutoTestStepModel.filter(id=self.step.id).update(step_type="代码请求(Python)")
        request = httpx.Request("POST", "https://orders.example.test/orders", json={"n": 42})
        response = httpx.Response(200, json={"ok": True}, request=request)
        response.elapsed = timedelta(milliseconds=1)
        transport = AsyncMock(return_value=response)
        with patch("httpx.AsyncClient.request", transport):
            reports = await execute_case(frozen, AutoTestReportType.ASYNC_EXEC, "test_batch")
        self.assertTrue(reports[0]["success"])
        self.assertEqual(transport.await_args.args[1], str(request.url))
        self.assertEqual(transport.await_args.kwargs["json"], {"n": 42})
        self.assertEqual(await AutoTestReportModel.filter(batch_code="test_batch").count(), 1)
        with self.assertRaises(ToolError):
            await snapshot(self.user, self.case.id, self.options)

    async def test_legacy_jmeter_parameters_only_change_in_snapshot(self) -> None:
        """验证旧版JMeter文本在执行时还原且不回写已发布的原始定义。

        :return: 无
        """
        template = '${generate_literal_text()}{  "code" : "${generate_random_string(length=3, alphabet=\'0\')}" }'
        variables = [{"key": "shared", "value": template}]
        params = [{"key": "data", "value": template}, {"key": "copy", "value": "${shared}"}]
        await AutoTestCaseModel.filter(id=self.case.id).update(session_variables=variables)
        await AutoTestStepModel.filter(id=self.step.id).update(request_params=params, request_body={})
        frozen = await snapshot(self.user, self.case.id, self.options)
        response = httpx.Response(200, json={}, request=httpx.Request("POST", "https://orders.example.test/orders"))
        response.elapsed = timedelta(milliseconds=1)
        with patch("httpx.AsyncClient.request", AsyncMock(return_value=response)) as transport:
            reports = await execute_case(frozen, AutoTestReportType.ASYNC_EXEC, "legacy_jmx")
        self.assertTrue(reports[0]["success"])
        expected = '{  "code" : "000" }'
        self.assertEqual(dict(transport.await_args.kwargs["params"]), {"data": expected, "copy": expected})
        await self.case.refresh_from_db()
        await self.step.refresh_from_db()
        self.assertEqual(self.case.session_variables, variables)
        self.assertEqual(self.step.request_params, params)

    async def test_unregistered_method_and_unreadable_env(self) -> None:
        """拒绝未登记接口和其他应用的环境。

        :return: 无
        """
        before = await snapshot(self.user, self.case.id, self.options)
        await AutoTestStepModel.filter(id=self.step.id).update(request_method="DELETE")
        with self.assertRaises(ToolError):
            await snapshot(self.user, self.case.id, self.options)
        await AutoTestStepModel.filter(id=self.step.id).update(request_method="POST")
        other = CaseOptions(
            steps_execute_config={
                str(self.step.id): {"env_id": self.env.id + 555, "config_type": "APP", "config_mode": "orders"}
            }
        )
        with self.assertRaises(ToolError):
            await snapshot(self.user, self.case.id, other)
        self.assertEqual(before.preview["counts"]["requests_max"], 1)

    async def test_typed_json_and_bad_controls(self) -> None:
        """验证精确类型并拒绝动态循环、主机与代码。

        :return: 无
        """
        values = [StepVariablesBase(key="flag", value=False), StepVariablesBase(key="nothing", value=None)]
        value = render_json(
            {"flag": "${mcp_json_boolean(flag)}", "nothing": "${mcp_json_null(nothing)}"}, values, lambda x: x
        )
        self.assertEqual(value, {"flag": False, "nothing": None})
        with self.assertRaises(ParameterException):
            render_json("${mcp_json_integer(flag)}", values, lambda x: x)
        for bad in [
            {"step_type": "循环结构", "loop_mode": "条件循环"},
            {"step_type": "HTTP请求", "request_url": "//elsewhere"},
            {"step_type": "代码请求(Python)"},
        ]:
            with self.subTest(step=bad), self.assertRaises(ToolError):
                inspect_tree([bad], self.app.id)

    async def test_dataset_names_and_digest(self) -> None:
        """矩阵变更可检测且未选场景无法被注入。

        :return: 无
        """
        await AutoTestDataSourceModel.create(
            case_id=self.case.id,
            case_code=self.case.case_code,
            step_id=self.step.id,
            step_code=self.step.step_code,
            dataset={"A": {"body": {"$.n": "one"}}},
            dataset_names=["A"],
            cache_key="test_case_step",
        )
        opts = CaseOptions(steps_execute_config=self.configs, selected_dataset_names=["A"])
        initial = await snapshot(self.user, self.case.id, opts)
        self.assertEqual(initial.preview["scene_names"], ["A"])
        with self.assertRaises(ToolError):
            await snapshot(
                self.user,
                self.case.id,
                CaseOptions(steps_execute_config=self.configs, selected_dataset_names=["B"]),
            )
        await AutoTestDataSourceModel.filter(case_id=self.case.id).update(
            dataset={"A": {"body": {"$.n": "two"}}}
        )
        changed = await snapshot(self.user, self.case.id, opts)
        self.assertNotEqual(initial.preview["definition_hash"], changed.preview["definition_hash"])

    async def test_enable_stop_and_revoked_authority(self) -> None:
        """启用和停用均使用原生任务并验证受托身份。

        :return: 无
        """
        task = await AutoTestTaskModel.create(
            task_name="晚间测试",
            task_project=self.app.id,
            task_case_ids=[self.case.id],
            task_type="多个用例执行",
            task_execute_mode="串行执行",
            cases_execute_config={str(self.case.id): {"steps_execute_config": self.configs}},
            task_schedule_expr={"trigger_cycle": "daily", "trigger_times": ["09:00:00"]},
            task_periodic_expr="执行N次",
        )
        cfg = task_config_hash(task)
        grant = {"kind": "platform", "owner": self.user.id}
        result = await enable_task(self.user, task.id, cfg, grant)
        self.assertTrue(result["enabled"])
        await task.refresh_from_db()
        self.assertEqual(task.reserve_2[DELEGATION]["user_id"], self.user.id)
        with self.assertRaises(ToolError):
            await delegated_batch(task, AutoTestReportType.SCHEDULE_EXEC, None, "2030-01-01T09:00:00")
        self.assertFalse((await stop_task(self.user, task.id, cfg))["enabled"])

    async def test_chain_data_evidence_and_dependency_failure(self) -> None:
        """跨场景执行链时只使用本轮生产者的真实成功提取。

        :return: 无
        """
        from applications.mcp.schemas.execution_schema import ChainOptions
        from applications.mcp.services.operations.chain import execute_chain, prepare_chain
        from applications.mcp.storage.store import StateStore

        await AutoTestStepModel.filter(id=self.step.id).update(
            extract_variables=[{"name": "order_id", "source": "response json", "expr": "$.id"}]
        )
        downstream = await AutoTestCaseModel.create(
            case_name="订单下游", case_type="用户脚本", case_project=self.app.id
        )
        consumer = await AutoTestStepModel.create(
            case_id=downstream.id,
            step_type="HTTP请求",
            step_no=1,
            step_name="消费",
            request_url="/orders",
            request_method="POST",
            request_project_id=self.app.id,
            request_config_mode="orders",
            request_args_type="json",
            request_body={"id": "${mcp_json_integer(order_id)}"},
        )
        entries = [
            {
                "script_key": key,
                "case_id": case.id,
                "case_code": case.case_code,
                "step_map": [{"step_key": name, "step_id": step.id, "step_code": step.step_code}],
                "steps_execute_config": {
                    str(step.id): {"env_id": self.env.id, "config_type": "APP", "config_mode": "orders"}
                },
            }
            for key, name, case, step in (
                ("a", "produce", self.case, self.step),
                ("b", "consume", downstream, consumer),
            )
        ]
        chain = {
            "status": "ready",
            "project_id": self.app.id,
            "publication_id": "pub_demo",
            "cases": entries,
            "inputs": [],
            "scenarios": [{"scene_key": "one", "inputs": {}}, {"scene_key": "two", "inputs": {}}],
            "bindings": [
                {
                    "binding_key": "order",
                    "from": {
                        "script_key": "a",
                        "step_key": "produce",
                        "source": "response_json",
                        "expr": "$.id",
                    },
                    "to": {"script_key": "b", "step_key": "consume", "part": "body", "path": "/id"},
                    "value_type": "integer",
                    "variable_name": "order_id",
                }
            ],
        }
        store = StateStore(1)
        await store.put("chain", "chain", chain)
        with patch("applications.mcp.services.operations.chain.user_store", return_value=store):
            item = await prepare_chain(self.user, "chain", ChainOptions())
        messages = []

        async def send(method: str, url: str, **kwargs: object) -> httpx.Response:
            """模拟受控第三方接口提供一次成功一次缺字段的响应。

            :param method: 请求方法
            :param url: 注册的目标
            :param kwargs: 请求参数
            :return: 外部HTTP响应
            """
            messages.append(kwargs.get("json"))
            payload = {"id": 17} if len(messages) == 1 else {}
            response = httpx.Response(200, json=payload, request=httpx.Request(method, url))
            response.elapsed = timedelta(milliseconds=1)
            return response

        with patch("httpx.AsyncClient.request", AsyncMock(side_effect=send)):
            result = await execute_chain(item, AutoTestReportType.ASYNC_EXEC, "same_chain_run")
        self.assertEqual(messages, [{"n": 42}, {"id": 17}, {"n": 42}])
        self.assertEqual([n["status"] for n in result["nodes"]], ["passed", "passed", "failed", "blocked"])
        self.assertEqual(len(result["reports"]), 3)
        self.assertEqual(await AutoTestReportModel.filter(batch_code="same_chain_run").count(), 3)
        from applications.mcp.schemas.task_schema import ManagedTask
        from applications.mcp.views.task_view import create_managed_task
        from applications.user.models.user_model import User
        from celery_scheduler.tasks.task_autotest_case import _run_autotest_task_impl
        import json

        actor = await User.create(username="CHAINUSER", alias="chain", password="unusable", is_superuser=True)
        options = ChainOptions(scene_keys=["one"])
        configs = {
            str(s["case_id"]): {
                "execute_count": 1,
                "involve_env_ids": [self.env.id],
                "steps_execute_config": s["steps_execute_config"],
            }
            for s in entries
        }
        store = StateStore(actor.id)
        await store.put("chain", "chain", chain)
        with (
            patch("applications.mcp.services.operations.chain.user_store", return_value=store),
            patch("applications.mcp.services.operations.task.user_store", return_value=store),
        ):
            hand = await prepare_chain(actor, "chain", options)
            native = {
                "task_name": "链任务",
                "task_project": self.app.id,
                "task_case_ids": [c["case_id"] for c in entries],
                "task_execute_mode": "串行执行",
                "cases_execute_config": configs,
                "task_schedule_expr": {"trigger_cycle": "daily", "trigger_times": ["09:00:00"]},
                "task_periodic_expr": "执行N次",
            }
            ret = await create_managed_task(
                ManagedTask(
                    native=native,
                    chain_id="chain",
                    chain_options=options,
                    target_hashes=[hand.preview["definition_hash"]],
                ),
                actor,
            )
            task = await AutoTestTaskModel.get(id=json.loads(ret.body)["data"]["task_id"])
            await enable_task(
                actor, task.id, task_config_hash(task), {"kind": "platform", "owner": actor.id}
            )
            messages.clear()
            with patch("httpx.AsyncClient.request", AsyncMock(side_effect=send)):
                fired = await _run_autotest_task_impl(
                    task.id, AutoTestReportType.SCHEDULE_EXEC, scheduled_for="2030-01-01T09:00:00"
                )
            receipt = await store.get("run", fired["batch_code"])
            self.assertEqual(receipt["status"], "passed")
            self.assertEqual(messages, [{"n": 42}, {"id": 17}])
            self.assertEqual([n["script_key"] for n in receipt["nodes"]], ["a", "b"])

    async def test_native_create_worker_fire_once_and_revoke(self) -> None:
        """在真实表中创建、启用、触发一次并拒绝重复和撤权后的触发。

        :return: 无
        """
        import json
        from applications.mcp.schemas.task_schema import ManagedTask, TaskReceipt
        from applications.mcp.views.task_view import create_managed_task, created_task
        from applications.mcp.tasks.contract import MANAGED
        from applications.mcp.storage.store import StateStore
        from applications.user.models.user_model import User

        actor = await User.create(
            username="SCHEDTEST", alias="tester", password="unusable", is_superuser=True, token_version=1
        )
        frozen = await snapshot(actor, self.case.id, self.options)
        spec = {
            "plan_id": "task_plan_confirmed",
            "native": {
                "task_name": "创建任务",
                "task_project": self.app.id,
                "task_case_ids": [self.case.id],
                "task_type": "多个用例执行",
                "task_execute_mode": "串行执行",
                "cases_execute_config": {
                    str(self.case.id): {
                        "steps_execute_config": self.configs,
                        "execute_count": 1,
                        "involve_env_ids": [self.env.id],
                    }
                },
                "task_schedule_expr": {"trigger_cycle": "daily", "trigger_times": ["09:00:00"]},
                "task_periodic_expr": "执行N次",
            },
            "target_hashes": [frozen.preview["definition_hash"]],
        }
        stale = ManagedTask.model_validate({**spec, "target_hashes": ["0" * 64]})
        rejected = await create_managed_task(stale, actor)
        self.assertEqual(json.loads(rejected.body)["data"]["mcp_error"]["code"], "PLAN_STALE")
        self.assertFalse(await AutoTestTaskModel.filter(task_project=self.app.id, task_name="创建任务").exists())
        response = await create_managed_task(ManagedTask.model_validate(spec), actor)
        data = json.loads(response.body)["data"]
        self.assertIn("task_id", data)
        task = await AutoTestTaskModel.get(id=data["task_id"])
        locator = TaskReceipt(plan_id=spec["plan_id"], name="创建任务", project_id=self.app.id)
        replay = await created_task(locator, actor)
        self.assertEqual(json.loads(replay.body)["data"]["task_id"], task.id)
        unrelated = await created_task(locator.model_copy(update={"plan_id": "task_plan_unrelated"}), actor)
        self.assertFalse(json.loads(unrelated.body)["data"])
        self.assertFalse(task.task_enabled)
        self.assertIn(MANAGED, task.reserve_2)
        await enable_task(actor, task.id, task_config_hash(task), {"kind": "platform", "owner": actor.id})
        await task.refresh_from_db()
        external = httpx.Response(
            200, json={}, request=httpx.Request("POST", "https://orders.example.test/orders")
        )
        external.elapsed = timedelta(milliseconds=1)
        with (
            patch("httpx.AsyncClient.request", AsyncMock(return_value=external)) as transport,
        ):
            store = StateStore(actor.id)
            from celery_scheduler.tasks.task_autotest_case import _run_autotest_task_impl

            with patch("applications.mcp.services.operations.task.user_store", return_value=store):
                result = await _run_autotest_task_impl(
                    task.id, AutoTestReportType.SCHEDULE_EXEC, scheduled_for="2030-01-01T09:00:00"
                )
            self.assertEqual(result.get("success_cases"), 1)
            self.assertEqual((await store.get("run", result["batch_code"]))["status"], "passed")
            self.assertEqual(
                await AutoTestReportModel.filter(
                    batch_code=result["batch_code"], task_code=task.task_code
                ).count(),
                1,
            )
            duplicate = await _run_autotest_task_impl(
                task.id, AutoTestReportType.SCHEDULE_EXEC, scheduled_for="2030-01-01T09:00:00"
            )
            self.assertFalse(duplicate["success"])
            await User.filter(id=actor.id).update(token_version=2)
            await task.refresh_from_db()
            with self.assertRaises(ToolError):
                await delegated_batch(task, AutoTestReportType.SCHEDULE_EXEC, None, "2030-01-02T09:00:00")
            self.assertEqual(transport.await_count, 1)

    async def test_publish_batch_requires_current_delegation(self) -> None:
        """验证发布触发沿用外部批次且不消耗定时触发时刻。

        :return: 无
        """
        from applications.mcp.tasks.contract import MANAGED
        from applications.mcp.storage.store import StateStore
        from applications.user.models.user_model import User
        from celery_scheduler.tasks.task_autotest_case import _run_autotest_task_impl

        actor = await User.create(username="PUBLISH", alias="tester", password="unused", is_superuser=True)
        task = await AutoTestTaskModel.create(
            task_name="发布验证",
            task_project=self.app.id,
            task_case_ids=[self.case.id],
            task_type="多个用例执行",
            task_execute_mode="串行执行",
            cases_execute_config={str(self.case.id): {"steps_execute_config": self.configs}},
            task_schedule_expr={"trigger_cycle": "daily", "trigger_times": ["09:00:00"]},
            task_periodic_expr="执行N次",
            reserve_2={MANAGED: {"owner": actor.id}},
        )
        legacy = await task.to_dict()
        legacy.pop("devops_publish_run")
        old_hash = task_config_hash(legacy)
        self.assertEqual(old_hash, task_config_hash(task))
        grant = {"kind": "platform", "owner": actor.id}
        publish = AutoTestReportType.ASYNC_EXEC
        with self.assertRaisesRegex(ToolError, "未开启"):
            await delegated_batch(task, publish, None, None, batch_code="disabled")
        await enable_task(actor, task.id, old_hash, grant)
        await AutoTestTaskModel.filter(id=task.id).update(devops_publish_run=True)
        await task.refresh_from_db()
        self.assertNotEqual(old_hash, task_config_hash(task))
        with self.assertRaisesRegex(ToolError, "已改变"):
            await delegated_batch(task, publish, None, None, batch_code="stale")
        await enable_task(actor, task.id, task_config_hash(task), grant)
        batch = "1700000000-0123456789ABCDEF0123456789ABCDEF"
        response = httpx.Response(200, json={}, request=httpx.Request("POST", "https://orders.example.test/orders"))
        response.elapsed = timedelta(milliseconds=1)
        store = StateStore(actor.id)
        with (
            patch("applications.mcp.services.operations.task.user_store", return_value=store),
            patch("httpx.AsyncClient.request", AsyncMock(return_value=response)) as transport,
        ):
            result = await _run_autotest_task_impl(task.id, publish, batch_code=batch)
            self.assertEqual(result["batch_code"], batch)
            self.assertEqual(result["success_cases"], 1)
            receipt = await store.get("run", batch)
            report = await AutoTestReportModel.get(batch_code=batch, task_code=task.task_code)
            self.assertEqual(receipt["report_codes"], [report.report_code])
            self.assertEqual(receipt["status"], "passed")
            await task.refresh_from_db()
            self.assertIsNone(task.reserve_2[DELEGATION]["last_fire"])
            scheduled = await _run_autotest_task_impl(task.id, scheduled_for="2030-01-01T09:00:00")
            self.assertNotEqual(scheduled["batch_code"], batch)
            self.assertEqual(transport.await_count, 2)
        await stop_task(actor, task.id, task_config_hash(task))
        await task.refresh_from_db()
        with self.assertRaisesRegex(ToolError, "已停用"):
            await delegated_batch(task, publish, None, None, batch_code="stopped")
        await enable_task(actor, task.id, task_config_hash(task), grant)
        await task.refresh_from_db()
        await User.filter(id=actor.id).update(token_version=actor.token_version + 1)
        with self.assertRaisesRegex(ToolError, "授权已失效"):
            await delegated_batch(task, publish, None, None, batch_code="revoked")

    async def test_public_reference_freezes_original_http_and_native_overrides(self) -> None:
        """引用执行仍走原生变量覆盖和断言追加，修改公共接口不会改变已冻结目标。

        :return: 无
        """
        public = await AutoTestCaseModel.get(case_type="公共接口")
        await AutoTestStepModel.filter(case_id=public.id).update(
            defined_variables=[{"key": "count", "value": 3}]
        )
        await AutoTestStepModel.filter(id=self.step.id).update(
            step_type="引用接口",
            quote_case_id=public.id,
            defined_variables=[{"key": "count", "value": 8}],
            assert_validators=[
                {
                    "name": "返回匹配",
                    "source": "response json",
                    "expr": "$.n",
                    "operation": "等于",
                    "except_value": 8,
                }
            ],
        )
        frozen = await snapshot(self.user, self.case.id, self.options)
        await AutoTestStepModel.filter(case_id=public.id).update(step_type="代码请求(Python)")
        external = httpx.Response(
            200, json={"n": 8}, request=httpx.Request("POST", "https://orders.example.test/orders")
        )
        external.elapsed = timedelta(milliseconds=1)
        with patch("httpx.AsyncClient.request", AsyncMock(return_value=external)) as transport:
            reports = await execute_case(frozen, AutoTestReportType.ASYNC_EXEC, "ref_public")
        self.assertTrue(reports[0]["success"])
        self.assertEqual(transport.await_args.kwargs["json"], {"n": 8})
        self.assertEqual(transport.await_args.args[1], "https://orders.example.test/orders")
        with self.assertRaises(ToolError):
            await snapshot(self.user, self.case.id, self.options)

    async def test_jmx_csv_reaches_saved_snapshot_and_runs_bounded_rows(self) -> None:
        """从JMX和CSV编译落库后按原始行顺序执行受限MCP脚本。

        :return: 无
        """
        from applications.mcp.services.imports.jmx_to_draft import convert_jmeter
        from applications.mcp.services.imports.result import Conversion
        from applications.mcp.services.drafts.compiler import compile_step
        from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
        from applications.autotest.services.autotest_step_crud import AutoTestStepCrud

        source = b"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup>
        <elementProp name="ThreadGroup.main_controller"><stringProp name="LoopController.loops">2</stringProp></elementProp>
        </ThreadGroup><hashTree><CSVDataSet><stringProp name="filename">codes.csv</stringProp></CSVDataSet><hashTree/>
        <HTTPSamplerProxy><stringProp name="HTTPSampler.domain">fixture.test</stringProp>
        <stringProp name="HTTPSampler.path">/orders?code=${code}</stringProp></HTTPSamplerProxy><hashTree/>
        </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        conversion = Conversion("main")
        convert_jmeter(source, self.app.id, {"codes.csv": ("csv", b"code\n001\n002\n")}, conversion)
        spec = conversion.scripts[0]
        loop = spec["steps"][0]
        child = loop["children"][0]
        public = await AutoTestCaseModel.get(case_type="公共接口")
        registered = await AutoTestStepModel.get(case_id=public.id)
        await AutoTestStepModel.filter(id=registered.id).update(request_method="GET")
        child.update(
            asset_case_id=public.id,
            env_ref={"env_id": self.env.id, "config_mode": "orders"},
            project_id=self.app.id,
        )
        child["request"]["url"] = "/orders"
        asset = {
            "step_type": "HTTP请求",
            "case": {"case_type": "公共接口"},
            "request_project_id": self.app.id,
            "request_method": "GET",
            "request_url": "/orders",
            "request_config_mode": "orders",
        }
        native = compile_step(loop, {public.id: asset}, {loop["step_key"]: 1, child["step_key"]: 2})
        case = await AutoTestCaseModel.create(
            case_name="CSV导入",
            case_type="用户脚本",
            case_project=self.app.id,
            session_variables=spec["session_variables"],
        )
        native["case_id"] = case.id
        native["children"][0]["case_id"] = case.id
        await AutoTestStepCrud().batch_update_or_create_steps(
            [AutoTestStepTreeUpdateItem.model_validate(native)]
        )
        step = await AutoTestStepModel.get(case_id=case.id, step_no=2)
        opts = CaseOptions(
            steps_execute_config={
                str(step.id): {"env_id": self.env.id, "config_type": "APP", "config_mode": "orders"}
            }
        )
        frozen = await snapshot(self.user, case.id, opts)
        self.assertEqual(frozen.preview["counts"]["requests_max"], 2)
        external = httpx.Response(
            200, json={"ok": True}, request=httpx.Request("GET", "https://orders.example.test/orders")
        )
        external.elapsed = timedelta(milliseconds=1)
        with patch("httpx.AsyncClient.request", AsyncMock(return_value=external)) as transport:
            reports = await execute_case(frozen, AutoTestReportType.ASYNC_EXEC, "import_csv_rows")
        self.assertTrue(reports[0]["success"])
        self.assertEqual([c.kwargs["params"]["code"] for c in transport.await_args_list], ["001", "002"])

    async def test_required_extraction_cannot_use_stale_case_variable(self) -> None:
        """生产者本轮未取到值时下游请求不会使用同名旧值。

        :return: 无
        """
        await AutoTestStepModel.filter(id=self.step.id).update(
            extract_variables=[{"name": "order", "source": "response json", "expr": "$.id"}]
        )
        consumer = await AutoTestStepModel.create(
            case_id=self.case.id,
            step_type="HTTP请求",
            step_no=2,
            step_name="消费旧值",
            request_url="/orders",
            request_method="POST",
            request_project_id=self.app.id,
            request_config_mode="orders",
            request_args_type="json",
            request_body={"id": "${mcp_json_integer(order)}"},
        )
        pub = {
            "cases": [
                {
                    "case_id": self.case.id,
                    "script_key": "orders",
                    "step_map": [
                        {"step_key": "source", "step_code": self.step.step_code},
                        {"step_key": "consumer", "step_code": consumer.step_code},
                    ],
                }
            ],
            "bindings": [
                {
                    "binding_key": "dep",
                    "variable_name": "order",
                    "value_type": "integer",
                    "from": {
                        "script_key": "orders",
                        "step_key": "source",
                        "source": "response_json",
                        "expr": "$.id",
                    },
                    "to": {"script_key": "orders", "step_key": "consumer"},
                }
            ],
        }
        await AutoTestCaseModel.filter(id=self.case.id).update(
            session_variables=[{"key": "count", "value": 3}, {"key": "order", "value": 999}],
            reserve_2={"mcp_published_case": pub},
        )
        opts = CaseOptions(
            steps_execute_config={**self.configs, str(consumer.id): self.configs[str(self.step.id)]}
        )
        frozen = await snapshot(self.user, self.case.id, opts)
        external = httpx.Response(
            200, json={}, request=httpx.Request("POST", "https://orders.example.test/orders")
        )
        external.elapsed = timedelta(milliseconds=1)
        with patch("httpx.AsyncClient.request", AsyncMock(return_value=external)) as transport:
            reports = await execute_case(frozen, AutoTestReportType.ASYNC_EXEC, "blocked_stale")
        self.assertEqual(transport.await_count, 1)
        self.assertFalse(reports[0]["success"])
        self.assertEqual(reports[0]["failed_steps"], 2)


class PlanTests(unittest.IsolatedAsyncioTestCase):
    async def test_execution_failure_receipts(self) -> None:
        """验证提交冲突和平台离线时保留脱敏诊断且不会再次执行。

        :return: 无
        """
        from applications.mcp.services.operations.handler import handle
        from applications.mcp.storage.store import StateStore

        await setup_mysql(self)
        store = StateStore(1)
        preview = {"definition_hash": "checked", "project_id": 3, "resolved_environments": []}
        for code, status in (("PLAN_STALE", "blocked"), ("DEPENDENCY_UNAVAILABLE", "unknown")):
            failure = ToolError(code, "执行失败, 模拟提交异常", {"step_id": 123, "password": "private_value"})
            ctx = SimpleNamespace(store=store, api=AsyncMock(side_effect=[preview, failure]))
            plan = await store.create("plan", {
                "tool": "run_script", "revision": 1, "expires_at": datetime.now().timestamp() + 60,
                "args": {"target": {"case_id": 123}}, "definition_hash": "checked",
            })
            args = {"action": "submit", "plan_id": plan}
            receipt = await handle("run_script", args, ctx)
            self.assertEqual(receipt["status"], status)
            self.assertEqual(receipt["reason"], code)
            self.assertEqual(receipt["message"], failure.message)
            self.assertEqual(receipt["details"]["step_id"], 123)
            self.assertNotIn("private_value", str(receipt))
            self.assertTrue(receipt["next_action"])
            self.assertEqual(await handle("run_script", args, ctx), receipt)
            self.assertEqual(ctx.api.await_count, 2)
            if status == "unknown":
                run_id = receipt["run_id"]
                ctx.check_project = AsyncMock()
                ctx.api = AsyncMock(side_effect=[{}, [{"batch_code": run_id, "report_code": "one", "case_state": True}]])
                verified = await handle("get_script_context", {"kind": "run", "run_id": run_id}, ctx)
                self.assertEqual(verified["status"], "passed")
                self.assertTrue({"reason", "message", "details", "next_action"}.isdisjoint(verified))

    async def test_execution_claim_once_and_retry_checks_current_permissions(self) -> None:
        """两个请求键同时提交同一计划时只允许一次执行，撤权后无法读取旧回执。

        :return: 无
        """
        import asyncio
        from applications.mcp.services.operations.handler import handle
        from applications.mcp.storage.store import StateStore

        await setup_mysql(self)
        store = StateStore(1)
        calls = []
        checked = []
        preview = {
            "case_id": 7,
            "project_id": 3,
            "definition_hash": "a" * 64,
            "resolved_environments": [],
            "counts": {"requests_max": 1},
            "scene_names": [],
        }

        async def api(method: str, path: str, **kwargs: object) -> dict:
            """模拟平台传输并记录实际派发动作。

            :param method: 请求方式
            :param path: 平台路由
            :param kwargs: 请求选项
            :return: 平台回执
            """
            if path.endswith("/run_validate"):
                return preview
            if path.endswith("/execute"):
                calls.append(kwargs["json"]["run_id"])
                await asyncio.sleep(0.01)
                return {"status": "passed", "reports": [{"report_code": "one"}]}
            return {}

        ctx = SimpleNamespace(
            store=store,
            api=api,
            check_project=AsyncMock(),
            require_route=AsyncMock(side_effect=lambda *args: checked.append(args)),
            used_routes={("POST", "/zsj/autotest/mcp/runtime/run_validate")},
            used_projects={3},
            used_objects=[],
        )
        plan = await handle("run_script", {"action": "preview", "target": {"case_id": 7}}, ctx)
        args = {"action": "submit", "plan_id": plan["plan_id"]}
        results = await asyncio.gather(
            handle("run_script", args, ctx), handle("run_script", args, ctx), return_exceptions=True
        )
        self.assertEqual(len(calls), 1)
        self.assertTrue(any(isinstance(r, dict) and r["status"] == "passed" for r in results))
        self.assertEqual((await handle("run_script", args, ctx))["run_id"], calls[0])
        ctx.require_route = AsyncMock(side_effect=ToolError("FORBIDDEN", "权限已撤销"))
        with self.assertRaises(ToolError):
            await handle("run_script", args, ctx)
        self.assertTrue(checked)
