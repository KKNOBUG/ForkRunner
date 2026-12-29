"""验证内联只读查询、轮询、多组提取和大型文件导入。"""

import base64
import json
from unittest import IsolatedAsyncioTestCase
from xml.sax.saxutils import escape

from lxml import etree
from pydantic import ValidationError

from applications.mcp.tests.mysql_fixture import setup_mysql
from applications.mcp.services.drafts.compiler import compile_step
from applications.mcp.schemas.step_schema import TcpExtract
from applications.mcp.errors import ToolError
from applications.mcp.http import _upload_call
from applications.mcp.schemas.import_schema import MAX_ATTACHMENT, MAX_FILE
from applications.mcp.services.imports.handler import handle
from applications.mcp.services.imports.uploads import receive_upload
from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
from applications.mcp.services.jmeter.scripting.groovy_jdbc import plan_query
from applications.mcp.services.jmeter.samplers.jdbc import bind_select
from applications.mcp.services.jmeter.extractors.regex import extract_regex, regex_rule
from applications.autotest.services.autotest_runtime.exchange.extract_pipeline import ExtractPipeline
from applications.autotest.services.autotest_step_engine import StepExecutionContext
from applications.mcp.tests.test_jmeter_jdbc import CONFIG, DatabaseContext, QUERY, SAMPLER, SOURCE
from applications.mcp.tests.test_jmeter_script import REGEX, script
from applications.mcp.tests.test_jmeter_sources import convert
from applications.mcp.tests.test_jmeter_tcp_execution import tcp_sampler

DIRECT = """
def key = vars.get("input")
def sql = "SELECT '${key}'"
def fields = ["receipt"]
def conn = DataSourceElement.getConnection("orders")
try {
    def stmt = conn.createStatement()
    def rs = stmt.executeQuery(sql)
    def row = 1
    while (rs.next()) {
        fields.eachWithIndex { field, index ->
            vars.put(field + "_" + row, rs.getString(index + 1))
        }
        row++
    }
} finally { conn.close() }
"""
SWITCH = DIRECT.replace('def conn = DataSourceElement.getConnection("orders")', """
def other = "SELECT 'wrong'"
def choice = key == "42" ? sql : other
def conn = ds.getConnection()
""").replace("executeQuery(sql)", "executeQuery(choice)")

POLL = """
def num = vars.get("count_1")==null?"0":vars.get("count_1")
def left = vars.get("tries").toBigDecimal()
if(left==0){log.info("waiting")}
if(num!="0"){vars.put("pending","0")}
else{Thread.sleep(1000)
vars.put("tries",(left-1).toString())}
"""


def select_query(sql: str, columns: str) -> str:
    """构造测试查询和列映射。

    :param sql: 查询模板
    :param columns: 结果列名
    :return: 采样器及其空子树
    """
    return QUERY.split('name="query">')[0].replace("receipt,num", columns) + 'name="query">' + escape(sql) + (
        "</stringProp></JDBCSampler><hashTree/>")


class AdvancedImportTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        """创建独立的上传上下文。

        :return: 无
        """
        await setup_mysql(self)
        self.ctx = DatabaseContext(1)
        self.ctx.configs = [CONFIG]
        session = await handle("prepare_script_upload", dict(action="open", request_id="open", project_id=1), self.ctx)
        self.session = session["upload_session_id"]

    def test_request_boundary(self) -> None:
        """验证只有附件上传可使用大消息额度。

        :return: 无
        """
        args = dict(action="upload")
        params = dict(name="prepare_script_upload", arguments=args)
        body = dict(method="tools/call", params=params)
        self.assertTrue(_upload_call(bytearray(json.dumps(body).encode())))
        args.update(action="open")
        self.assertFalse(_upload_call(bytearray(json.dumps(body).encode())))
        self.assertFalse(_upload_call(bytearray(b"[]")))
        self.assertFalse(_upload_call(bytearray(b"invalid")))

    async def test_large_upload(self) -> None:
        """覆盖Base64上传和文件、会话大小边界。

        :return: 无
        """
        for name, size in (("big.jmx", MAX_FILE + 1), ("large.py", MAX_ATTACHMENT + 1), ("data.csv", MAX_ATTACHMENT + 1)):
            with self.assertRaises(ToolError):
                await receive_upload(self.ctx, self.session, [(name, b"x" * size)])
        data = b"<jmeterTestPlan>" + b" " * (MAX_FILE - 128) + b"</jmeterTestPlan>"
        files = [dict(name="ok.jmx", content_base64=base64.b64encode(data).decode())]
        receipt = await handle("prepare_script_upload", dict(action="upload", request_id="send",
                               upload_session_id=self.session, files=files), self.ctx)
        self.assertEqual(receipt["files"][0]["bytes"], len(data))
        with self.assertRaises(ToolError):
            await receive_upload(self.ctx, self.session, [("data.csv", b"x" * MAX_ATTACHMENT)])

    def test_direct_query_and_binding(self) -> None:
        """验证固定池查询使用参数绑定并向后续脚本提供行号变量。

        :return: 无
        """
        follow = script("JSR223Sampler", 'vars.put("copy",vars.get("receipt_1"))')
        result = convert(SOURCE + SAMPLER + script("JSR223Sampler", DIRECT) + follow)
        steps = result.scripts[0]["steps"]
        self.assertEqual([s["kind"] for s in steps], ["python", "database", "python"])
        self.assertFalse(any(s["skipped"] for s in steps))
        operation = steps[1]["jmeter"]["database_operates"][0]
        self.assertEqual(bind_select(operation["expr"], "mysql"), ("SELECT %s", ["input"]))
        self.assertNotIn("getConnection", str(steps))
        self.assertIn("JMX_JDBC_INPUT", {i["code"] for i in convert(SOURCE + script("JSR223Sampler", DIRECT)).issues})
        for bad in (DIRECT + "\nunknown()", DIRECT.replace("SELECT", "UPDATE"), DIRECT.replace("orders", "unknown")):
            result = convert(SOURCE + SAMPLER + script("JSR223Sampler", bad))
            self.assertIn("JMX_AI_REQUIRED", {i["code"] for i in result.issues})

    async def test_jdbc_candidate(self) -> None:
        """验证Agent候选先预览后确认且无法注入SQL或替换连接。

        :return: 无
        """
        tree = SOURCE + SAMPLER + script("JSR223Sampler", SWITCH)
        data = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>{tree}
            </hashTree></hashTree></hashTree></jmeterTestPlan>"""
        files = await receive_upload(self.ctx, self.session, [("sample.jmx", data.encode())])
        req = dict(request_id="initial", file_id=files["main_file_id"], project_id=1)
        result = await handle("start_script_import", req, self.ctx)
        issue = next(i for i in result["issues"] if i["code"] == "JMX_AI_REQUIRED")
        ref = issue["source_ref"]["node_ref"]
        hints = next(i["assistance"]["jdbc"] for i in convert(tree).items if i["code"] == "JMX_AI_REQUIRED")
        self.assertNotIn("SELECT", str(hints))
        options = dict(queries=hints["queries"], columns=hints["columns"], pools=hints["pool_refs"] * 2)
        expression = "jdbc:" + json.dumps(options)
        req.update(request_id="preview", candidates=[dict(node_ref=ref, expression=expression)])
        pending = await handle("start_script_import", req, self.ctx)
        self.assertEqual(pending["pending_candidates"], {ref: expression})
        draft = await self.ctx.store.get("draft", pending["draft_id"])
        self.assertTrue(draft["scripts"][0]["steps"][1]["skipped"])
        req.update(request_id="confirm", approved_import_id=pending["import_id"])
        result = await handle("start_script_import", req, self.ctx)
        draft = await self.ctx.store.get("draft", result["draft_id"])
        branch = draft["scripts"][0]["steps"][1]
        self.assertFalse(branch["skipped"])
        self.assertEqual([arm["type"] for arm in branch["branches"]], ["if", "else"])
        for arm in branch["branches"]:
            step, = arm["steps"]
            self.assertEqual(step["kind"], "database")
            self.assertFalse(step["skipped"])
            self.assertTrue(step["env_ref"])
        node = etree.fromstring(script("JSR223Sampler", SWITCH).removesuffix("<hashTree/>"))
        for change in (dict(pools=["n99", "n99"]), dict(queries=["other", "sql"]), dict(columns=["invalid"]),
                       dict(sql="DELETE FROM data")):
            with self.assertRaises(ValueError):
                plan_query(node, {"n4": "orders"}, {"orders": ("mysql", "test")}, "jdbc:" + json.dumps(options | change))
        for change in (SWITCH + "; unknown()", SWITCH.replace("SELECT", "DELETE"), SWITCH.replace("index + 1", "index + 2")):
            altered = etree.fromstring(script("JSR223Sampler", change).removesuffix("<hashTree/>"))
            with self.assertRaises(ValueError):
                plan_query(altered, {"n4": "orders"}, {"orders": ("mysql", "test")}, expression)
        req.update(request_id="changed", candidates=[dict(node_ref=ref, expression=expression + " ")])
        with self.assertRaises(ToolError):
            await handle("start_script_import", req, self.ctx)

    def test_first_row_only(self) -> None:
        """只有唯一单行结果可自动补行号。

        :return: 无
        """
        read = select_query("SELECT '${code}'", "copy")
        one = select_query("SELECT 'first' -- comment\n LIMIT 1", "code")
        result = convert(SOURCE + one + read)
        last = result.scripts[0]["steps"][-1]
        self.assertIn("${code_1}", last["jmeter"]["database_operates"][0]["expr"])
        self.assertFalse(last["skipped"])
        for many in (one + one, select_query("SELECT 'first' -- LIMIT 1", "code"), select_query("SELECT 1 LIMIT 10", "code")):
            self.assertTrue(convert(SOURCE + many + read).scripts[0]["steps"][-1]["skipped"])

    def test_poll(self) -> None:
        """验证循环条件、命中退出和未命中才等待。

        :return: 无
        """
        start = script("JSR223Sampler", 'vars.put("pending","1"); vars.put("tries","3")')
        control = '<WhileController><stringProp name="WhileController.condition">${__jexl3(${pending}=="1",)}</stringProp></WhileController>'
        query = select_query("SELECT count(*) FROM items", "count").replace(
            "<hashTree/>", "<hashTree>" + script("JSR223PostProcessor", POLL) + "</hashTree>")
        plan = SOURCE + start + control + "<hashTree>" + query + "</hashTree>"
        loop = convert(plan).scripts[0]["steps"][1]
        self.assertEqual([s["kind"] for s in loop["children"]], ["database", "python", "if"])
        self.assertFalse(loop["skipped"])
        self.assertEqual(loop["loop"]["timeout"], 300)
        _, update, wait = loop["children"]
        self.assertEqual(wait["branches"][0]["steps"][0]["seconds"], 1)
        for n, expected in (("1", {"pending": "0"}), ("0", {"pending": "1", "tries": "2"})):
            values = dict(pending="1", tries="3", count_1=n)
            out = StepExecutionContext(1, "case").run_python_code(update["jmeter"]["code"], namespace={"session_variables": values})
            self.assertEqual(out, expected)
        self.assertTrue(any(i["severity"] == "blocking" for i in convert(plan.replace("sleep(1000)", "sleep(0)")).issues))

    def test_tcp_groups(self) -> None:
        """验证多标签拼接、默认值、TCP断言及普通草稿隔离。

        :return: 无
        """
        pattern = "<a>(.*?)</a>.*<b>(.*?)</b><c>(.*?)</c>"
        regex = REGEX.replace(">true<", ">false<").replace("X-Receipt: (.*)", escape(pattern)).replace("$1$", "$1$,$2$,$3$")
        check = """<ResponseAssertion><collectionProp name="Asserion.test_strings"><stringProp>ok</stringProp></collectionProp>
        <stringProp name="Assertion.test_field">Assertion.response_data</stringProp>
        <intProp name="Assertion.test_type">16</intProp></ResponseAssertion><hashTree/>"""
        result = convert(tcp_sampler(1234, "test", "<msg/>", regex + check))
        step, = result.scripts[0]["steps"]
        self.assertFalse(step["skipped"])
        with self.assertRaises(ValidationError):
            TcpExtract.model_validate(step["tcp"]["extract_variables"][0])
        step["env_ref"] = {"config_mode": "test"}
        node = AutoTestStepTreeUpdateItem.model_validate(compile_step(step, {}, {step["step_key"]: 1}))
        self.assertEqual(node.assert_validators[0].except_value, "ok")
        for text, value in (("<a>1</a><b>2</b><c>3</c><b>4</b><c>5</c>", "1,4,5"), ("none", "missing")):
            variables, _ = ExtractPipeline.run_extract_variables(extract_variables=node.extract_variables, response_text=text)
            self.assertEqual(variables["receipt"], value)

    def test_json_document(self) -> None:
        """验证JSON字段空白与定长捕获并拒绝任意嵌套正则。

        :return: 无
        """
        for pattern, expected in ((r'"name"\s*:\s*"([^"]*)"', "sample"), (r'"id":"(\d{17}[\dXx])"', "0"*17+"X")):
            xml = REGEX.replace(">true<", ">as_document<").replace("X-Receipt: (.*)", pattern)
            rule = regex_rule(etree.fromstring(xml.removesuffix("<hashTree/>")))
            text = json.dumps({"name": "sample", "id": "0"*17+"X"}, separators=(",", ":"))
            self.assertEqual(extract_regex(rule["expr"], 1, rule["source"], text, None), expected)
            with self.assertRaises(ValueError):
                regex_rule(etree.fromstring(xml.replace(pattern, "(.*)+").removesuffix("<hashTree/>")))
