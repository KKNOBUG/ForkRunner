"""验证JMX查询的环境、原生执行和变量传递。"""

import os
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch

import aiomysql
from pydantic import ValidationError
from tortoise import Tortoise

from applications.mcp.tests.mysql_fixture import setup_mysql
from applications.autotest.dependencies import get_autotest_api_services
from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
from applications.autotest.services.autotest_runtime.validation.variable_flow import VariableFlowValidation
from applications.mcp.runtime.database import is_imported
from applications.mcp.runtime.jdbc_mapping import PREFIX as JDBC_PREFIX
from applications.mcp.services.drafts.environment import answer_environment, resolve_environments
from applications.mcp.services.drafts.publisher import publish
from applications.mcp.schemas.draft_schema import EnvironmentChoice, Save
from applications.mcp.schemas.step_schema import Step
from applications.mcp.errors import ToolError
from applications.mcp.services.imports.handler import handle
from applications.mcp.services.imports.uploads import receive_upload
from applications.mcp.services.jmeter.environment.database import check_databases
from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
from applications.autotest.models.autotest_env_model import AutoTestEnvModel
from applications.mcp.services.jmeter.samplers import jdbc
from applications.autotest.services.autotest_step_engine import (
    AutoTestStepExecutionEngine, DataBaseStepExecutor, StepExecutionContext, StepVariablesBase,
)
from services import CTX_USERNAME, DataScope
from applications.mcp.tests.test_jmeter_import import http
from applications.mcp.tests.test_jmeter_script import ASSERT, POST, SAMPLER, script
from applications.mcp.tests.test_jmeter_sources import convert
from applications.mcp.tests.test_mcp_imports import LocalContext
from applications.mcp.tests.test_mcp_drafts import Context

SOURCE = """<Arguments><collectionProp>
<elementProp name="stage"><stringProp name="Argument.value">dev</stringProp></elementProp>
<elementProp name="url_dev"><stringProp name="Argument.value">jdbc:mysql://fixture.test:3306/sample</stringProp></elementProp>
<elementProp name="url"><stringProp name="Argument.value">${__V(url_${stage})}</stringProp></elementProp>
<elementProp name="login"><stringProp name="Argument.value">private_fixture</stringProp></elementProp>
</collectionProp></Arguments><hashTree/>
<JDBCDataSource><stringProp name="dataSource">orders</stringProp>
<stringProp name="dbUrl">${url}</stringProp><stringProp name="username">${login}</stringProp>
</JDBCDataSource><hashTree/>"""
QUERY = """<JDBCSampler><stringProp name="queryType">Select Statement</stringProp>
<stringProp name="dataSource">orders</stringProp><stringProp name="variableNames">receipt,num</stringProp>
<stringProp name="query">SELECT 'ok ', '${input}' UNION ALL SELECT 'next', '001'</stringProp>
</JDBCSampler><hashTree/>"""
CONFIG = dict(project_id=1, project_name="orders", config_mode="orders", env_type="DB", config_name="orders",
              config_host="fixture.test", config_port="3306", database_type="mysql", database_name="sample",
              env_id=1, config_id=1, env_name="dev")
CHAIN = SOURCE + SAMPLER + QUERY.replace("<hashTree/>", "<hashTree>" + POST.replace("receipt", "receipt_1") + ASSERT + "</hashTree>")


class DatabaseContext(LocalContext):
    require_route = Context.require_route

    async def api(self, method: str, path: str, *, json: dict) -> dict | list:
        """提供隔离的数据库环境目录。

        :param method: 请求方法
        :param path: 路由
        :param json: 查询条件
        :return: 配置或绑定
        """
        if path.endswith("/env/list"):
            return {"1": {"DB": [{"env_id": c["env_id"], "env_name": c["env_name"]} for c in self.configs]}}
        assert path.endswith("/config/search") and json["env_type"] == "DB" and json["project_id"] == 1
        return self.configs


class JdbcTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        """初始化临时导入会话。

        :return: 无
        """
        await setup_mysql(self)
        self.ctx = DatabaseContext(1)

    def test_guard_and_mapping(self) -> None:
        """验证参数位置及运行时结果映射。

        :return: 无
        """
        sql = "SELECT '${x}', '50%', '${x}' -- extra"
        self.assertEqual(jdbc.bind_select(sql, "mysql"), ("SELECT %s, '50%%', %s  ", ["x", "x"]))
        self.assertEqual(jdbc.bind_select(sql, "oracle")[0], "SELECT :1, '50%', :2  ")
        for expr in ["UPDATE t SET v=1", "SELECT 1;DELETE FROM t", "SELECT 'abc${x}'", "SELECT ${x}",
                     "SELECT load_file('file')", "SELECT 1 INTO OUTFILE 'file'", "SELECT 1 /*! union */",
                     "SELECT * FROM other.tbl", "SELECT * FROM t a, other.tbl b", "SELECT * FROM t FOR UPDATE", "SELECT custom_fn(1)"]:
            with self.assertRaises(ValueError):
                jdbc.bind_select(expr, "mysql")
        self.assertEqual(jdbc.row_variables([], ["v"], []), {"v_#": "0"})
        self.assertEqual(jdbc.row_variables([("01",)], ["v"], ["v"]), {"v_#": "1", "v_1": "01", "v_2": "01"})
        with self.assertRaises(ValueError):
            jdbc.row_variables([(1,)], ["v", "w"], [])
        with self.assertRaises(ValueError):
            jdbc.row_variables([(1,)] * 1001, ["v"], [])

    def test_native_variable_collision(self) -> None:
        """核对变量重名不改变普通查询的校验和执行分支。

        :return: 无
        """
        step = AutoTestStepTreeUpdateItem(
            step_no=1, step_name="普通查询", step_type="数据库请求",
            database_operates=[dict(name="普通查询", expr="SELECT 1", project_name="sample", config_mode="orders",
                                    variable_name="jmxJdbc_n1_db_n1", desc="普通说明")],
        )
        operation = step.database_operates[0]
        self.assertFalse(is_imported(operation))
        self.assertFalse(is_imported(operation, step.step_desc, "MCP" + "A" * 40))
        self.assertEqual(VariableFlowValidation.validate_variable_flow([step]), [])
        operation.desc = "@jmeter.jdbc.notes"
        self.assertFalse(is_imported(operation))
        self.assertEqual(VariableFlowValidation.validate_variable_flow([step]), [])
        operation.name = "[采样] 普通查询"
        self.assertFalse(is_imported(operation, step.step_desc, "MCP_USER"))
        operation.desc = "@jmeter.jdbc.v2:[]"
        note = operation.model_copy(update={"variable_name": "ordinary"})
        self.assertFalse(is_imported(note))
        self.assertTrue(is_imported(note, "JMeter来源 JDBC"))
        self.assertTrue(is_imported(operation))
        self.assertEqual(VariableFlowValidation.validate_variable_flow([step])[0]["field"], "database_operates")

    def test_processor_order(self) -> None:
        """核对前后置查询与脚本顺序以及缺失输入阻断。

        :return: 无
        """
        before = QUERY.replace("JDBCSampler", "JDBCPreProcessor")
        after = QUERY.replace("JDBCSampler", "JDBCPostProcessor").replace("input", "receipt_1")
        chain = before + script("JSR223PreProcessor", 'vars.put("ref",vars.get("receipt_1"))') + after + POST.replace("receipt", "receipt_1") + ASSERT
        result = convert(SOURCE + SAMPLER + http("sample", subtree=chain))
        steps = result.scripts[0]["steps"]
        self.assertEqual([s["kind"] for s in steps], ["python", "database", "python", "http", "database", "python", "python"])
        self.assertFalse(any(s.get("skipped") for s in steps))
        self.assertNotIn("private_fixture", str(result.scripts))
        self.assertNotIn("fixture.test", str(result.scripts))
        with self.assertRaises(ValidationError):
            Step.model_validate(steps[1])
        self.assertIn("JMX_JDBC_INPUT", {i["code"] for i in convert(SOURCE + QUERY).issues})
        self.assertIn("JMX_JDBC_SQL", {i["code"] for i in convert(SOURCE + QUERY.replace("SELECT", "DELETE")).issues})

    def test_snapshot_and_script_inputs(self) -> None:
        """验证快照优先和多行变量来源。

        :return: 无
        """
        query = QUERY.replace("${input}", "02")
        tree = SOURCE + query + script("JSR223Sampler", 'vars.put("second",vars.get("num_2"))')
        result = convert(tree)
        self.assertFalse(any(s["skipped"] for s in result.scripts[0]["steps"]))
        snapshot = next(i for i in result.items if i["code"] == "JMX_JDBC_SNAPSHOT_AVAILABLE")
        attached = convert(tree, {snapshot["dependency_name"]: ("sample", b"receipt,num\nok,01\nnext,02")})
        self.assertEqual([s["kind"] for s in attached.scripts[0]["steps"]], ["python", "python"])
        mapping = script("JSR223Sampler", 'def fields = ["code":"001"]; fields.each { k,v -> vars.put("input."+k,v) }')
        mapped = convert(SOURCE + mapping + QUERY.replace("${input}", "${input.code}"))
        self.assertFalse(any(i["severity"] == "blocking" for i in mapped.issues))
        self.assertEqual(mapped.scripts[0]["steps"][-1]["kind"], "database")

    async def test_authored_query_selection(self) -> None:
        """检查建稿查询环境缺失、重名和用户选择后的配置绑定。

        :return: 无
        """
        step = {"kind": "database", "step_key": "read", "name": "读订单",
                "database": {"sql": "SELECT 1", "columns": ["num"], "config_name": "orders"}}
        draft = {"project_id": 1, "scripts": [{"script_key": "s", "steps": [step]}]}
        self.ctx.configs = []
        await resolve_environments(self.ctx, draft)
        self.assertEqual(draft["environment_issues"][0]["code"], "ENV_DB_REQUIRED")
        self.ctx.configs = [CONFIG, dict(CONFIG, env_id=2, env_name="uat", config_id=2, database_name="other")]
        await resolve_environments(self.ctx, draft)
        question, = draft["environment_issues"]
        self.assertEqual(question["code"], "ENV_DB_SELECTION_REQUIRED")
        self.assertNotIn("config_host", str(question))
        answer = EnvironmentChoice(question_id=question["issue_id"], env_id=2, config_mode="orders")
        await answer_environment(self.ctx, draft, answer)
        self.assertEqual(step["database_operation"]["config_id"], 2)
        self.assertEqual(step["env_ref"]["config_type"], "DB")
        self.ctx.configs = [CONFIG]
        await resolve_environments(self.ctx, draft)
        self.assertEqual(draft["environment_issues"][0]["code"], "ENV_DB_REQUIRED")
        self.assertNotIn("config_id", step["database_operation"])

    async def test_resolution(self) -> None:
        """验证同目标歧义、失效选择和指定环境。

        :return: 无
        """
        draft = {"scripts": convert(CHAIN).scripts}
        self.ctx.configs = [dict(CONFIG, database_name="wrong")]
        await resolve_environments(self.ctx, draft)
        self.assertEqual(draft["environment_issues"][0]["code"], "ENV_DB_REQUIRED")
        self.ctx.configs = [CONFIG, dict(CONFIG, env_id=2, config_id=2, env_name="uat")]
        await resolve_environments(self.ctx, draft)
        question, = draft["environment_issues"]
        self.assertEqual(question["code"], "ENV_DB_SELECTION_REQUIRED")
        answer = EnvironmentChoice(question_id=question["issue_id"], env_id=2, config_mode="orders")
        self.ctx.configs.pop()
        with self.assertRaises(ToolError):
            await answer_environment(self.ctx, draft, answer)
        self.ctx.configs.append(dict(CONFIG, env_id=2, config_id=2, env_name="uat"))
        await answer_environment(self.ctx, draft, answer)
        self.assertEqual(draft["environment_matches"][0]["env_ref"]["env_id"], 2)
        draft = {"scripts": convert(CHAIN).scripts, "env_name": "DEV"}
        await resolve_environments(self.ctx, draft)
        self.assertEqual(draft["environment_matches"][0]["env_ref"]["env_id"], 1)

    async def publish_chain(self) -> tuple:
        """在临时平台库完成上传、导入、审核、发布及回读。

        :return: 用例、原生步骤及数据库配置引用
        """
        await Tortoise.generate_schemas()
        services = await get_autotest_api_services()
        owner = self.ctx.username
        self.addCleanup(CTX_USERNAME.reset, CTX_USERNAME.set(owner))
        scope = DataScope(owner, None, None, None, is_system=True)
        project = await services.project_curd.model.create(project_name="orders", created_user=owner)
        env = await AutoTestEnvModel.create(env_name="dev")
        bound = await AutoTestEnvBindModel.create(env_enum=env, project_id=project.id, env_type="DB", created_user=owner)
        config = {k: v for k, v in CONFIG.items() if k not in {"env_id", "env_name", "project_name", "config_id"}}
        row = await AutoTestEnvConfigModel.create(env_bind=bound, created_user=owner, **config)
        self.ctx.configs = [dict(CONFIG, env_id=bound.id, config_id=row.id)]
        session = await handle("prepare_script_upload", {"action": "open", "request_id": "open", "project_id": 1}, self.ctx)
        data = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>{CHAIN}
            </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        files = await receive_upload(self.ctx, session["upload_session_id"], [("sample.jmx", data.encode())])
        req = {"request_id": "import", "file_id": files["main_file_id"], "project_id": 1}
        result = await handle("start_script_import", req, self.ctx)
        draft = await self.ctx.store.get("draft", result["draft_id"])
        self.assertEqual(draft["state"], "ready_for_review", draft["issues"])
        command = Save(request_id="save", draft_id=draft["draft_id"], expected_revision=draft["revision"],
                       review_id=draft["review_id"], decision="confirm",
                       acknowledged_issue_ids=[i["issue_id"] for i in draft["issues"] if i.get("requires_ack")])
        saved = await publish(self.ctx, command, services, scope)
        case = await services.case_curd.model.get(id=saved["cases"][0]["case_id"])
        stored = await services.step_curd.get_case_tree(case_id=case.id, scope=scope)
        await row.update_from_dict({"database_name": "changed"}).save()
        with self.assertRaises(ToolError):
            await check_databases(services, scope, [draft["scripts"][0]["steps"][1]])
        await row.update_from_dict({"database_name": "sample"}).save()
        return case, stored.root_steps, bound.id

    async def test_publish(self) -> None:
        """核对数据库操作的持久化。

        :return: 无
        """
        _, steps, _ = await self.publish_chain()
        self.assertEqual(len(steps), 4)
        self.assertEqual(steps[1].database_operates[0].config_mode, "orders")
        self.assertTrue(steps[1].database_operates[0].desc.startswith(JDBC_PREFIX))
        renamed = steps[1].database_operates[0].model_copy(update={"variable_name": "renamed"})
        self.assertTrue(is_imported(renamed))

    async def test_corrupted_import_does_not_run_native_sql(self) -> None:
        """核对被清空或损坏的查询映射在取连接前停止。

        :return: 无
        """
        case, steps, env = await self.publish_chain()
        step = steps[1]
        self.assertEqual(step.step_desc, "JMeter来源 JDBC")
        refs = {f"{step.step_id}_@@0": {"env_id": env, "config_type": "DB", "config_mode": "orders"}}
        ctx = StepExecutionContext(case.id, case.case_code, steps_execute_config=refs)
        await ctx.preload_execute_configs()
        operation = step.database_operates[0]
        with patch("applications.autotest.services.autotest_step_engine.get_app_database_pool") as manager:
            for desc in ("", None, "@jmeter.jdbc.notes", JDBC_PREFIX + "[]", "@jmeter.jdbc.v2:[]"):
                with self.subTest(desc=desc):
                    operation.desc = desc
                    errors = VariableFlowValidation.validate_variable_flow([step])
                    self.assertTrue(any(error["message"] == "校验失败, JMeter查询列映射无效" for error in errors))
                    result = await DataBaseStepExecutor(step, ctx).execute()
                    self.assertFalse(result.success)
                    self.assertTrue(result.stop_case_execution)
            step.step_desc = None
            operation.desc = ""
            result = await DataBaseStepExecutor(step, ctx).execute()
            self.assertFalse(result.success)
            self.assertTrue(result.stop_case_execution)
            manager.return_value.get_or_create_pool_by_mode.assert_not_called()
            manager.return_value.execute_sql.assert_not_called()

    @skipUnless(os.environ.get("MCP_TEST_MYSQL_SOCKET"), "需要隔离的MySQL套接字")
    async def test_mixed_database_operations(self) -> None:
        """核对同一步内导入查询和普通查询各自的变量与结果。

        :return: 无
        """
        from common.database.database_connection_pool import DBConnPoolFromConfig

        case, steps, env = await self.publish_chain()
        step = steps[1]
        operation = step.database_operates[0]
        native = operation.model_copy(update={
            "desc": "@jmeter.jdbc.notes", "variable_name": "orders", "expr": "SELECT '${input}' AS reference_id",
        })
        step.database_operates.append(native)
        refs = {
            f"{step.step_id}_@@{index}": {"env_id": env, "config_type": "DB", "config_mode": "orders"}
            for index in range(2)
        }
        ctx = StepExecutionContext(case.id, case.case_code, steps_execute_config=refs)
        await ctx.preload_execute_configs()
        ctx.session_variables = [StepVariablesBase(key="input", value="007")]
        pool = await aiomysql.create_pool(unix_socket=os.environ["MCP_TEST_MYSQL_SOCKET"], user="root", minsize=1)
        self.addAsyncCleanup(pool.wait_closed)
        self.addCleanup(pool.close)
        with patch.object(DBConnPoolFromConfig, "get_or_create_pool_by_mode", AsyncMock(return_value=pool)):
            result = await DataBaseStepExecutor(step, ctx).execute()
        self.assertTrue(result.success, result.error)
        self.assertEqual(ctx.get_variable("num_1"), "007")
        self.assertEqual(ctx.get_variable("orders"), [{"reference_id": "007"}])
        self.assertEqual(ctx.get_variable("orders_count"), 1)

    @skipUnless(os.environ.get("MCP_TEST_MYSQL_SOCKET"), "需要隔离的MySQL套接字")
    async def test_native_mysql(self) -> None:
        """通过隔离MySQL执行真实查询和下游断言。

        :return: 无
        """
        case, steps, env = await self.publish_chain()
        pool = await aiomysql.create_pool(unix_socket=os.environ["MCP_TEST_MYSQL_SOCKET"], user="root", minsize=1)
        self.addAsyncCleanup(pool.wait_closed)
        self.addCleanup(pool.close)
        refs = {f"{steps[1].step_id}_@@0": {"env_id": env, "config_type": "DB", "config_mode": "orders"}}
        with patch("applications.autotest.services.autotest_step_engine.get_app_database_pool") as manager:
            manager.return_value.get_or_create_pool_by_mode = AsyncMock(return_value=pool)
            execution = await AutoTestStepExecutionEngine(save_report=True).execute_case(
                {"case_id": case.id, "case_name": case.case_name, "case_code": case.case_code},
                steps, None, initial_variables=[], steps_execute_config=refs,
            )
            ctx = StepExecutionContext(case.id, case.case_code, steps_execute_config=refs)
            await ctx.preload_execute_configs()
            operation = steps[1].database_operates[0]
            raw = "ab'cd%_"
            ctx.session_variables = [StepVariablesBase(key="input", value=raw)]
            debug = await DataBaseStepExecutor(steps[1], ctx).execute()
            self.assertTrue(debug.success, debug.error)
            self.assertEqual(ctx.get_variable("num_1"), raw)
            self.assertNotIn(raw, str(debug.request))
            operation.expr = "SELECT 'empty', '0' WHERE 1=0"
            empty = await DataBaseStepExecutor(steps[1], ctx).execute()
            self.assertTrue(empty.success, empty.error)
            self.assertEqual(ctx.get_variable("receipt_#"), "0")
            with self.assertRaises(KeyError):
                ctx.get_variable("num_2")
            operation.expr = "SELECT '${missing}', '1'"
            missing = await DataBaseStepExecutor(steps[1], ctx).execute()
            self.assertFalse(missing.success)
            self.assertTrue(missing.stop_case_execution)
            operation.expr = "DELETE FROM sample"
            rejected = await DataBaseStepExecutor(steps[1], ctx).execute()
            self.assertFalse(rejected.success)
            self.assertEqual(manager.return_value.get_or_create_pool_by_mode.await_count, 3)
        results = execution[0]
        self.assertEqual(len(results), 4, [s.error for s in results])
        self.assertTrue(all(s.success for s in results), [s.error for s in results])
        values = {r["name"]: r["extract_value"] for r in results[1].extract_variables}
        self.assertEqual([values[k] for k in ("receipt_#", "num_1", "num_2")], ["2", "42", "001"])
        self.assertTrue(results[-1].assert_validators)
