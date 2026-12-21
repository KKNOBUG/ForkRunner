"""在本机回环上核对JMeter导入的TCP步骤调试、执行和报告。"""

import asyncio
import unittest
from xml.sax.saxutils import escape

from tortoise import Tortoise

from applications.autotest.dependencies import get_autotest_api_services
from applications.autotest.models.autotest_env_config_model import AutoTestEnvBindModel, AutoTestEnvConfigModel
from applications.autotest.models.autotest_env_model import AutoTestEnvModel
from applications.autotest.schemas.autotest_case_schema import AutoTestCaseCreate
from applications.autotest.schemas.autotest_step_schema import (
    AutoTestStepTreeUpdateItem,
    AutoTestTcpDebugRequest,
    StepVariablesBase,
)
from applications.mcp.services.autotest_jmeter_import import import_jmeter_preview
from applications.autotest.services.autotest_step_debug_service import StepDebugService
from applications.autotest.services.autotest_step_engine import AutoTestStepExecutionEngine, StepExecutionContext
from configure import PROJECT_CONFIG
from services import CTX_USERNAME, DataScope


_SAMPLER = "priv.guiyang.jmeter.protocol.tcp.sampler.TCPSampler"
_RESPONSE = "<reply><result>OK-7</result><result>ignored</result></reply>"


def tcp_sampler(port: int, name: str, text: str, children: str = "") -> str:
    """构造与样本使用相同帧配置的本机TCP采样器。

    :param port: 本机监听端口
    :param name: 步骤名称
    :param text: 请求模板
    :param children: 采样器附属组件
    :return: 采样器和子树
    """
    return f"""<{_SAMPLER} testclass="{_SAMPLER}" testname="{name}" enabled="true">
        <stringProp name="TCPSampler.server">127.0.0.1</stringProp>
        <stringProp name="TCPSampler.port">{port}</stringProp>
        <stringProp name="TCPSampler.timeout">2000</stringProp>
        <intProp name="TCPSampler.connect.type">0</intProp>
        <stringProp name="TCPSampler.encoding.type">UTF-8</stringProp>
        <boolProp name="TCPSampler.message.type">false</boolProp>
        <intProp name="TCPSampler.message.head.radix">1</intProp>
        <intProp name="TCPSampler.message.head.length">8</intProp>
        <stringProp name="TCPSampler.message.tail">&#13;&#10;</stringProp>
        <stringProp name="TCPSampler.response.eol"></stringProp>
        <stringProp name="TCPSampler.request">{escape(text)}</stringProp>
        </{_SAMPLER}><hashTree>{children}</hashTree>"""


def _import_script(port: int) -> dict:
    """导入首步提取回执供次步使用的合成测试计划。

    :param port: 本机监听端口
    :return: 原生用户脚本和步骤
    """
    extractor = """<RegexExtractor enabled="true">
        <stringProp name="RegexExtractor.useHeaders">false</stringProp>
        <stringProp name="RegexExtractor.refname">receipt</stringProp>
        <stringProp name="RegexExtractor.regex">&lt;result&gt;(.*?)&lt;/result&gt;</stringProp>
        <stringProp name="RegexExtractor.template">$1$</stringProp>
        <stringProp name="RegexExtractor.default"></stringProp>
        <stringProp name="RegexExtractor.match_number">1</stringProp>
        </RegexExtractor><hashTree/>"""
    first = tcp_sampler(port, "生成", "<order>${label}-${__RandomString(3,0,)}</order>", extractor)
    second = tcp_sampler(port, "查询", "<lookup>${receipt}</lookup>")
    third = tcp_sampler(port, "确认", '{ "id": "${receipt}", "codes": ["${__RandomString(3,0,)}",true,2] }')
    source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
        <Arguments><collectionProp><elementProp name="label">
        <stringProp name="Argument.value">样本</stringProp></elementProp></collectionProp></Arguments><hashTree/>
        {first}{second}{third}</hashTree></hashTree></hashTree></jmeterTestPlan>"""
    preview = import_jmeter_preview(source.encode(), 1, [1], "orders")
    return preview["scripts"][0]


class JmeterTcpExecutionTest(unittest.IsolatedAsyncioTestCase):
    def test_xml_serial_and_separator(self) -> None:
        """验证TCP的XML文本、属性和CDATA独立拼接原始分隔符。

        :return: 无
        """
        from applications.mcp.tests.test_jmeter_import import preview

        pair = "${__Random(1,1)}-${__Random(2,2)}"
        serial = "${__time(yyyyMMdd,)}362000${__RandomString(14,1234567890,)}"
        xml = f'<order id="{pair}"><sn>{serial}</sn><a>{pair}</a><b><![CDATA[{pair}]]></b></order>'
        step = preview(tcp_sampler(9000, "订单", xml)).scripts[0].steps[0]
        self.assertIn("<sn>${generate_datetime(fmt=21)}362000${mcp_generate_random_string(length=14)}</sn>", step.request_text)
        rendered = StepExecutionContext(1, "test").resolve_xml_placeholders(step.request_text)
        self.assertRegex(rendered, r'^<order id="1-2"><sn>\d{8}362000\d{14}</sn><a>1-2</a><b>1-2</b></order>$')

    def test_invalid_frame_and_extractor_do_not_remove_following_tcp(self) -> None:
        """验证插件未知配置和异常正则仅影响当前TCP步骤。

        :return: 无
        """
        rule = """<RegexExtractor><stringProp name="RegexExtractor.regex">(.*</stringProp>
            <stringProp name="RegexExtractor.template">$1$</stringProp></RegexExtractor><hashTree/>"""
        invalid = tcp_sampler(9000, "待核对", "text", rule).replace(
            'name="TCPSampler.message.head.radix">1', 'name="TCPSampler.message.head.radix">99'
        ).replace('name="TCPSampler.message.head.length">8', 'name="TCPSampler.message.head.length">88')
        invalid = invalid.replace("UTF-8", "invalid-encoding").replace(">2000<", ">invalid<")
        valid = tcp_sampler(9000, "后续", "text").replace(">2000<", ">60000<")
        source = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
            {invalid}{valid}</hashTree></hashTree></hashTree></jmeterTestPlan>"""
        result = import_jmeter_preview(source.encode(), 1, [1], "orders")
        first, second = result["scripts"][0]["steps"]
        self.assertTrue(first["step_is_skipped"])
        self.assertFalse(second["step_is_skipped"])
        self.assertEqual(second["tcp_response_timeout"], 60)
        self.assertEqual(second["tcp_datagram_length"], "不包含长度位")
        self.assertEqual({issue["code"] for issue in result["issues"]}, {
            "TCP_FRAME_REVIEW", "TCP_HEAD_LENGTH", "TCP_TIMEOUT", "TCP_ENCODING", "TCP_EXTRACT_REVIEW",
        })

    async def test_debug_and_saved_script_use_same_frames_and_extraction(self) -> None:
        """核对调试和脚本执行实际发送的字节、响应提取、变量传递与报告明细。

        :return: 无
        """
        received: asyncio.Queue[bytes] = asyncio.Queue()

        async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            """读取十进制长度帧并返回带两个匹配值的响应。

            :param reader: 本次连接的请求字节流
            :param writer: 本次连接的响应字节流
            :return: 无
            """
            try:
                prefix = await reader.readexactly(8)
                body = await reader.readexactly(int(prefix))
                reply = _RESPONSE.encode()
                writer.write(f"{len(reply):08d}".encode() + reply)
                await writer.drain()
                # 短连接在收到整帧后关闭，读到末尾可检查长度帧之外是否误发了尾符。
                await received.put(prefix + body + await reader.read())
            finally:
                writer.close()
                await writer.wait_closed()

        try:
            server = await asyncio.start_server(respond, "127.0.0.1", 0)
        except PermissionError:
            self.skipTest("当前沙箱未开放真实回环监听")
        async with server:
            port = server.sockets[0].getsockname()[1]
            script = _import_script(port)
            first, second, third = script["steps"]
            self.assertEqual(third["request_args_type"], "json")
            self.assertNotIn("request_text", third)
            self.assertFalse(first["step_is_skipped"] or second["step_is_skipped"])
            self.assertEqual(first["tcp_response_timeout"], 2)
            self.assertEqual(first["tcp_connect_type"], "短连接")
            self.assertEqual(first["tcp_radix"], "10进制")
            self.assertEqual(first["tcp_radix_length"], 8)
            self.assertEqual(first["tcp_datagram_length"], "不包含长度位")
            self.assertFalse(first["tcp_hex_string"])
            self.assertEqual(first["tcp_encoding"], "UTF-8")
            self.assertEqual(first["tcp_request_end_symbol"], r"\r\n")
            await Tortoise.init(db_url="sqlite://:memory:", modules={"models": PROJECT_CONFIG.APPLICATIONS_MODELS})
            self.addAsyncCleanup(Tortoise.close_connections)
            await Tortoise.generate_schemas()
            owner = CTX_USERNAME.set("IMPORTER")
            self.addCleanup(CTX_USERNAME.reset, owner)
            services = await get_autotest_api_services()
            scope = DataScope.system()
            await services.project_curd.model.create(id=1, project_name="orders")
            await services.tag_curd.model.create(id=1, tag_project=1, tag_name="Jmeter导入")
            env = await AutoTestEnvModel.create(env_name="fixture")
            binding = await AutoTestEnvBindModel.create(env_enum=env, project_id=1)
            await AutoTestEnvConfigModel.create(
                env_bind=binding, config_mode="orders", project_id=1, env_type="APP",
                config_name="orders", config_host="127.0.0.1", config_port=str(port),
            )
            case = await services.case_curd.create_case(AutoTestCaseCreate(**script["case"]), scope)
            steps = [AutoTestStepTreeUpdateItem(**node, case_id=case.id) for node in script["steps"]]
            await services.step_curd.batch_update_or_create_steps(steps)
            tree = await services.step_curd.get_case_tree(case_id=case.id, scope=scope)
            initial = [StepVariablesBase(**item) for item in case.session_variables]
            debug = await StepDebugService.debug_tcp(
                AutoTestTcpDebugRequest(**first, env_id=binding.id, session_variables=initial), services, scope
            )
            execution = await AutoTestStepExecutionEngine(save_report=True).execute_case(
                {"case_id": case.id, "case_name": case.case_name, "case_code": case.case_code},
                tree.root_steps, None, initial_variables=initial,
                steps_execute_config={
                    str(step.step_id): {"env_id": binding.id, "config_type": "APP", "config_mode": "orders"}
                    for step in tree.root_steps
                },
            )
            results, _, _, statistics, variables, report, details = execution
            self.assertEqual(statistics["success_steps"], 3, [result.error for result in results])
            self.assertTrue(report.case_state)
            expected = ["<order>样本-000</order>", "<lookup>OK-7</lookup>", '{"id":"OK-7","codes":["000",true,2]}']
            self.assertEqual(debug["request_info"]["body"], expected[0])
            self.assertEqual(debug["data"], _RESPONSE)
            self.assertEqual([result.request["payload"] for result in results], expected)
            self.assertEqual([detail.request_text for detail in details[:2]], expected[:2])
            self.assertEqual(details[2].request_body, {"id": "OK-7", "codes": ["000", True, 2]})
            self.assertEqual(details[0].response_text, _RESPONSE)
            self.assertEqual({v.key: v.value for v in variables}["receipt"], "OK-7")
            for extracted in (debug["extract_results"][0], details[0].extract_variables[0]):
                self.assertTrue(extracted["success"])
                self.assertEqual(extracted["extract_value"], "OK-7")
            for text in (expected[0], *expected):
                body = text.encode()
                self.assertEqual(await asyncio.wait_for(received.get(), 2), f"{len(body):08d}".encode() + body)
            self.assertTrue(received.empty())
