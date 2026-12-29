"""验证初始变量提供的请求地址及缺失地址对转换的影响。"""

import unittest

from applications.autotest.schemas.autotest_step_schema import StepVariablesBase
from applications.autotest.services.autotest_step_engine import StepExecutionContext
from applications.mcp.services.imports.jmx_to_draft import convert_jmeter
from applications.mcp.services.imports.result import Conversion
from applications.mcp.services.jmeter.parser import import_jmeter_preview


_TCP = "priv.guiyang.jmeter.protocol.tcp.sampler.TCPSampler"


def _plan(host: str, port: str = "8080") -> bytes:
    """构造通过初始变量指定服务地址并跨请求提取的计划。

    :param host: 主机初值或对其他变量的引用
    :param port: HTTP端口初值
    :return: 含HTTP和自定义TCP请求的JMX内容
    """
    return f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree><ThreadGroup/><hashTree>
        <Arguments><collectionProp>
          <elementProp name="staging"><stringProp name="Argument.value">192.0.2.3</stringProp></elementProp>
          <elementProp name="ip"><stringProp name="Argument.value">{host}</stringProp></elementProp>
          <elementProp name="port"><stringProp name="Argument.value">{port}</stringProp></elementProp>
        </collectionProp></Arguments><hashTree/>
        <HTTPSamplerProxy testname="读取">
          <stringProp name="HTTPSampler.domain">${{ip}}</stringProp>
          <stringProp name="HTTPSampler.port">${{port}}</stringProp>
          <stringProp name="HTTPSampler.path">/query?page=2</stringProp>
        </HTTPSamplerProxy><hashTree>
          <HeaderManager><collectionProp>
            <elementProp><stringProp name="Header.name">Host</stringProp>
              <stringProp name="Header.value">${{ip}}:${{port}}</stringProp></elementProp>
            <elementProp><stringProp name="Header.name">X-Mode</stringProp>
              <stringProp name="Header.value">orders</stringProp></elementProp>
          </collectionProp></HeaderManager><hashTree/>
          <JSONPostProcessor><stringProp name="JSONPostProcessor.referenceNames">number</stringProp>
            <stringProp name="JSONPostProcessor.jsonPathExprs">$.number</stringProp></JSONPostProcessor><hashTree/>
        </hashTree>
        <{_TCP} testname="查询">
          <stringProp name="TCPSampler.server">${{ip}}</stringProp>
          <stringProp name="TCPSampler.port">9010</stringProp>
          <stringProp name="TCPSampler.request">&lt;id&gt;${{number}}&lt;/id&gt;</stringProp>
        </{_TCP}><hashTree/>
        <HTTPSamplerProxy testname="后续">
          <stringProp name="HTTPSampler.domain">example.test</stringProp>
          <stringProp name="HTTPSampler.path">/check?id=${{number}}</stringProp>
        </HTTPSamplerProxy><hashTree/></hashTree></hashTree></hashTree></jmeterTestPlan>""".encode()


class InitialEnvironmentTest(unittest.TestCase):
    def test_address_from_earlier_ip(self) -> None:
        """验证先声明的IP和直接赋值生成相同的环境匹配地址。

        :return: 无
        """
        for host in ("192.0.2.3", "${staging}"):
            data = _plan(host)
            script = import_jmeter_preview(data, 1, [], None)["scripts"][0]
            http, tcp, _ = script["steps"]
            self.assertEqual(http["request_url"], "http://192.0.2.3:8080/query")
            initial = [StepVariablesBase(**item) for item in script["case"]["session_variables"]]
            ctx = StepExecutionContext(1, "test", initial_variables=initial)
            header = http["request_header"][0]["value"]
            self.assertTrue(header.endswith("${ip}:${port}"))
            self.assertEqual(ctx.resolve_placeholders(header), "192.0.2.3:8080")
            self.assertEqual((tcp["request_url"], tcp["request_port"]), ("192.0.2.3", "9010"))
            conversion = Conversion("fixture")
            convert_jmeter(data, 1, {}, conversion)
            first, second, _ = conversion.scripts[0]["steps"]
            self.assertEqual(first["request"]["url"], http["request_url"])
            self.assertEqual(second["tcp"]["request_url"], tcp["request_url"])
            self.assertEqual(second["tcp"]["request_port"], tcp["request_port"])

    def test_missing_environment_keeps_downstream_extraction(self) -> None:
        """验证无效主机或端口只影响目标绑定且保留业务字段与提取链路。

        :return: 无
        """
        for host, port in (("${unknown}", "8080"), ("bad host", "8080"), ("", "8080"), ("192.0.2.3", "bad")):
            with self.subTest(host=host, port=port):
                data = _plan(host, port)
                native = import_jmeter_preview(data, 1, [], None)
                codes = {item["code"] for item in native["issues"]}
                self.assertIn("HTTP_TARGET_REQUIRED", codes)
                self.assertNotIn("VARIABLE_SOURCE_MISSING", codes)
                self.assertEqual(native["summary"]["skipped_steps"], 0)
                http, tcp, later = native["scripts"][0]["steps"]
                self.assertIsNone(http["request_config_mode"])
                self.assertEqual(http["request_url"], "/query")
                self.assertEqual(http["request_params"][0]["value"], "2")
                self.assertEqual([h["key"] for h in http["request_header"]], ["X-Mode"])
                self.assertEqual(http["extract_variables"][0]["name"], "number")
                self.assertEqual(tcp["request_text"], "<id>${number}</id>")
                self.assertEqual(later["request_params"][0]["value"], "${number}")
                conversion = Conversion("fixture")
                convert_jmeter(data, 1, {}, conversion)
                self.assertFalse([i for i in conversion.issues if i["severity"] == "blocking"])
                first, second, third = conversion.scripts[0]["steps"]
                self.assertEqual(first["request"]["url"], "/query")
                self.assertEqual(first["request"]["query"], {"page": "2"})
                self.assertEqual(first["request"]["headers"], {"X-Mode": "orders"})
                self.assertEqual(second["tcp"]["request_text"], tcp["request_text"])
                self.assertEqual(third["request"]["query"], {"id": "${number}"})
