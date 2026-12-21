"""在两个独立进程对照本地master与工作区的原生步骤行为。"""

import asyncio
import importlib.abc
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[3]
SOCKET = os.environ.get("MCP_TEST_MYSQL_SOCKET")


class MasterSources(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """只替换与基线不同的后端源码，配置路径继续指向本地工作区。"""

    def __init__(self, revision: str) -> None:
        """索引本地基线中被修改或删除的模块。

        :param revision: 已解析的基线提交
        :return: 无
        """
        self.revision = revision
        paths = subprocess.check_output(
            ["git", "diff", "--no-renames", "--name-only", "--diff-filter=MD", revision, "--", "*.py"],
            cwd=ROOT, text=True,
        )
        self.paths = {path[:-3].replace("/", ".").removesuffix(".__init__"): path for path in paths.splitlines()}

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        """定位需要从Git加载的模块。

        :param fullname: 模块名
        :param path: 包搜索路径
        :param target: 待重载模块
        :return: 基线模块规格或默认查找标记
        """
        if fullname in self.paths:
            source = ROOT / self.paths[fullname]
            locations = [str(source.parent)] if source.name == "__init__.py" else None
            return importlib.util.spec_from_file_location(fullname, source, loader=self, submodule_search_locations=locations)
        return None

    def exec_module(self, module: ModuleType) -> None:
        """在测试进程中加载指定版本的源码。

        :param module: 待初始化模块
        :return: 无
        """
        path = self.paths[module.__name__]
        source = subprocess.check_output(["git", "show", f"{self.revision}:{path}"], cwd=ROOT)
        exec(compile(source, str(ROOT / path), "exec"), module.__dict__)


async def native_http() -> dict:
    """记录原生调试和执行实际发出的请求以及提取和断言结果。

    :return: 调试正文、执行正文、提取值和断言结果
    """
    import httpx
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse
    from applications.autotest.schemas.autotest_step_schema import AutoTestHttpDebugRequest, AutoTestStepTreeUpdateItem
    from applications.autotest.services.autotest_step_debug_service import StepDebugService
    from applications.autotest.services.autotest_step_engine import HttpStepExecutor, StepExecutionContext

    server = FastAPI()
    sent = []

    @server.post("/orders")
    async def echo(request: Request) -> JSONResponse:
        """记录请求内容并返回固定响应。

        :param request: 进程内请求
        :return: 包含订单和检查头的响应
        """
        sent.append(await request.json())
        return JSONResponse({"order": "R123"}, headers={"x-check": "OK"})

    variables = {"serial": "00009", "year": "2026", "month": "12", "day": "21", "qty": 12}
    data = dict(
        step_name="普通请求", request_project_id=1, request_method="POST",
        request_url="http://example.test/orders", request_args_type="json",
        defined_variables=[dict(key=k, value=v) for k, v in variables.items()],
        request_body={
            "serial": "${serial}-1", "date": "${year}-${month}-${day}", "quantity": "${qty}+1",
            "path": "orders/${year}/${serial}", "plain": "${year}${serial}", "missing": "${missing}",
            "native_function": "${generate_random_int(min_=3, max_=3)}+1",
            "native_pair": "${generate_random_int(min_=3, max_=3)}-${generate_random_int(min_=2, max_=2)}",
            "unregistered": ["${generate_literal_text(value='abc')}", "${generate_epoch_milliseconds()}",
                             "${generate_random_string(length=3)}", "${generate_datetime_milliseconds()}"],
            "nested": [{"id": "${serial}", "ref": "ABC-${serial}"}, 0, False, None],
        },
        extract_variables=[
            dict(name="orderId", source="response json", expr="$.order", scope="SOME"),
            dict(name="check", source="response headers", expr="$.x-check", scope="SOME"),
        ],
        assert_validators=[dict(name="订单", source="response json", expr="$.order", operation="等于", except_value="R123")],
    )
    transport = httpx.ASGITransport(app=server)
    with patch("httpx.AsyncClient", return_value=httpx.AsyncClient(transport=transport)):
        await StepDebugService.debug_http(AutoTestHttpDebugRequest(**data), services=None)
    step = AutoTestStepTreeUpdateItem(step_type="HTTP请求", step_no=1, **data)
    async with httpx.AsyncClient(transport=transport) as client:
        async with StepExecutionContext(1, "case", http_client=client) as ctx:
            result = await HttpStepExecutor(step, ctx).execute()
    return dict(sent=sent, success=result.success, extracts=[x["extract_value"] for x in result.extract_variables],
                checks=[x["success"] for x in result.assert_validators])


async def native_python() -> dict:
    """验证普通脚本的同文清理代码不更改返回值和失败断言。

    :return: 步骤结果、断言状态和更新后的变量池
    """
    from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem, StepVariablesBase
    from applications.autotest.services.autotest_step_engine import PythonStepExecutor, StepExecutionContext
    from applications.mcp.runtime.execution import CLEANUP_CODE

    step = AutoTestStepTreeUpdateItem(
        step_type="代码请求(Python)", step_name="[清理] 会话变量", step_no=1, code=CLEANUP_CODE,
        assert_validators=[dict(name="保留项", source="变量池", expr="$.keep", operation="等于", except_value="bad")],
    )
    values = {"过程不清除的变量名称": "keep", "keep": "1", "tmp": "old"}
    variables = [StepVariablesBase(key=k, value=v) for k, v in values.items()]
    async with StepExecutionContext(1, "native", initial_variables=variables) as ctx:
        result = await PythonStepExecutor(step, ctx).execute()
        return dict(success=result.success, checks=[x["success"] for x in result.assert_validators],
                    body=result.response["response_body"], pool=ctx.clone_state()["session_variables"])


async def native_database() -> dict:
    """使用隔离MySQL对照普通变量和同名变量的查询结果。

    :return: 每个变量的执行状态、停止标记和提取值
    """
    import aiomysql
    from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
    from applications.autotest.services.autotest_step_engine import (
        AutoTestConfigNodeType, DataBaseStepExecutor, ResolvedStepExecuteConfig, StepExecutionContext,
    )
    from common.database.database_connection_pool import DBConnPoolFromConfig

    pool = await aiomysql.create_pool(unix_socket=SOCKET, user="root", minsize=1)
    results = {}
    try:
        with patch.object(DBConnPoolFromConfig, "get_or_create_pool_by_mode", AsyncMock(return_value=pool)):
            for name in ("orders", "jmxJdbc_n1_db_n1", "response status", "notes"):
                desc = "@jmeter.jdbc.notes" if name == "notes" else ""
                operation = dict(project_id=1, project_name="sample", name="普通查询", desc=desc,
                                 expr="SELECT 8 AS result", config_mode="orders", variable_name=name)
                step = AutoTestStepTreeUpdateItem(step_id=10, step_no=1, step_name="普通查询",
                                                  step_type="数据库请求", database_operates=[operation])
                ctx = StepExecutionContext(1, "case")
                ctx.execute_config_index["10_@@0"] = ResolvedStepExecuteConfig(
                    env_id=1, project_id=1, config_mode="orders", config_type=AutoTestConfigNodeType.DB,
                    config_name="test", config_host="localhost", config_port="3306", database_name="mcp_isolated_test",
                )
                result = await DataBaseStepExecutor(step, ctx).execute()
                results[name] = [result.success, result.stop_case_execution,
                                 [x["extract_value"] for x in result.extract_variables]]
    finally:
        pool.close()
        await pool.wait_closed()
    return results


class NativeCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        """使用同一份测试输入分别运行基线和当前实现。

        :return: 无
        """
        baseline = subprocess.run(["git", "rev-parse", "--verify", "master^{commit}"],
                                  cwd=ROOT, capture_output=True, text=True)
        if baseline.returncode:
            raise unittest.SkipTest("原生对照测试需要本地master分支")
        cls.reference = cls.probe(baseline.stdout.strip())
        cls.current = cls.probe("current")

    @staticmethod
    def probe(revision: str) -> dict:
        """启动不共享模块缓存的测试进程。

        :param revision: 本地提交或工作区标识
        :return: 原生请求与查询观测结果
        """
        result = subprocess.run(
            [sys.executable, "-B", "-m", "applications.mcp.tests.test_native_compatibility", revision],
            cwd=ROOT, text=True, stdout=subprocess.PIPE, check=True, timeout=90,
        )
        return json.loads(next(line[7:] for line in result.stdout.splitlines() if line.startswith("RESULT ")))

    def test_native_functions(self) -> None:
        """核对原生辅助函数接口的数量、顺序、签名和说明。

        :return: 无
        """
        self.assertEqual(self.current["functions"], self.reference["functions"])

    def test_native_python(self) -> None:
        """核对同文普通代码照常写回空值并执行断言。

        :return: 无
        """
        actual = self.current["python"]
        self.assertEqual(actual, self.reference["python"])
        self.assertFalse(actual["success"])
        self.assertEqual(actual["checks"], [False])
        self.assertIsNone(actual["pool"]["tmp"])

    def test_native_http(self) -> None:
        """核对普通脚本调试和执行与基线一致。

        :return: 无
        """
        actual = self.current["http"]
        self.assertEqual(actual, self.reference["http"])
        self.assertTrue(actual["success"])
        self.assertEqual(actual["sent"][0], actual["sent"][1])
        self.assertEqual(actual["extracts"], ["R123", "OK"])
        self.assertEqual(actual["checks"], [True])

    @unittest.skipUnless(SOCKET, "需要隔离的MySQL套接字")
    def test_native_database(self) -> None:
        """核对未带导入标记的普通操作均执行原生查询。

        :return: 无
        """
        self.assertEqual(self.current["db"], self.reference["db"])
        for result in self.current["db"].values():
            self.assertEqual(result, [True, False, [[{"result": 8}], 1]])


if __name__ == "__main__":
    if len(sys.argv) == 1:
        unittest.main()
    if sys.argv[1] != "current":
        sys.meta_path.insert(0, MasterSources(sys.argv[1]))
    from applications.autotest.views.autotest_tool_view import list_funcs

    observed = {"http": asyncio.run(native_http()), "python": asyncio.run(native_python()),
                "functions": json.loads(asyncio.run(list_funcs()).body)["data"]}
    if SOCKET:
        observed["db"] = asyncio.run(native_database())
    print("RESULT " + json.dumps(observed))
