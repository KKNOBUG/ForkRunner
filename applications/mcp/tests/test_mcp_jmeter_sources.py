"""验证MCP的JMX环境来源与连接目标保持一致。"""

import unittest

from applications.mcp.services.drafts.rules import step_entries
from applications.mcp.services.imports.jmx_to_draft import convert_jmeter
from applications.mcp.services.imports.result import Conversion
from applications.mcp.tests.test_jmeter_import import http


_TCP = "priv.guiyang.jmeter.protocol.tcp.sampler.TCPSampler"


def _variables(**values: str) -> str:
    """生成一组线程初始变量。

    :param values: 变量名及初始值
    :return: 用户定义变量和配对子树
    """
    rows = "".join(
        f'<elementProp name="{name}"><stringProp name="Argument.value">{value}</stringProp></elementProp>'
        for name, value in values.items()
    )
    return f"<Arguments><collectionProp>{rows}</collectionProp></Arguments><hashTree/>"


def _convert(groups: str, *, enabled_only: bool = False) -> Conversion:
    """转换带有计划级PASO声明的测试计划。

    :param groups: 线程组和配对子树
    :param enabled_only: 仅保留启用的组件
    :return: 草稿和转换清单
    """
    content = f"""<jmeterTestPlan><hashTree><TestPlan/><hashTree>
        {_variables(paso="0012")}{groups}</hashTree></hashTree></jmeterTestPlan>"""
    result = Conversion("fixture")
    convert_jmeter(content.encode(), 1, {}, result, enabled_only=enabled_only)
    return result


class JmeterEnvironmentSourceTest(unittest.TestCase):
    def test_scope_defaults_disabled_and_tcp(self) -> None:
        """验证默认主机、停用线程、条件内TCP及同名变量的作用域。

        :return: 无
        """
        first = _variables(paso="Orders", ip="192.0.2.1", UAT1="192.0.2.1", port="9010")
        second = _variables(ip="192.0.2.1", SIT2="192.0.2.1")
        groups = f"""<ThreadGroup enabled="false"/><hashTree>
            {first}<IfController><stringProp name="IfController.condition">true</stringProp></IfController><hashTree>
              <HTTPSamplerProxy testname="读取"/><hashTree/>
              <{_TCP} testname="确认"><stringProp name="TCPSampler.server">${{ip}}</stringProp>
                <stringProp name="TCPSampler.port">${{port}}</stringProp>
                <stringProp name="TCPSampler.request">sample</stringProp></{_TCP}><hashTree/>
            </hashTree>
            <ConfigTestElement><stringProp name="HTTPSampler.domain">${{ip}}</stringProp></ConfigTestElement>
            <hashTree/></hashTree>
            <ThreadGroup/><hashTree>{second}{http("另组", "https://${ip}/orders")}</hashTree>"""
        result = _convert(groups)
        rows = [r for r in result.items if r["code"] == "JMX_ENV_SOURCE"]
        steps = {s["step_key"]: s for _, s, _ in step_entries(result.scripts)}
        self.assertEqual([(r["paso"], r["env_name"], r["source_variable"]) for r in rows], [
            ("ORDERS", "UAT1", "ip"), ("ORDERS", "UAT1", "ip"), ("0012", "SIT2", "ip"),
        ])
        requests = [steps[r["affected_keys"][0]] for r in rows]
        self.assertEqual([s["skipped"] for s in requests], [True, True, False])
        self.assertEqual(requests[1]["tcp"]["request_port"], "9010")
        self.assertTrue(all("env_name" not in s and "env_ref" not in s for s in requests))
        active = _convert(groups, enabled_only=True)
        self.assertEqual([r["env_name"] for r in active.items if r["code"] == "JMX_ENV_SOURCE"], ["SIT2"])

    def test_explicit_name_wins_and_address_must_be_static(self) -> None:
        """验证显式引用优先且同址多名及动态目标不得自动确定环境。

        :return: 无
        """
        values = _variables(UAT1="example.test", SIT2="example.test", host="example.test")
        groups = f"""<ThreadGroup/><hashTree>{values}
            {http("歧义", "https://${host}:443/query")}
            {http("指定", "https://${UAT1}:443/query")}
            {http("动态", "https://${missing}/query")}
            {http("其他", "https://other.test/query")}
            <{_TCP}><stringProp name="TCPSampler.server">${{UAT1}}</stringProp>
                <stringProp name="TCPSampler.request">sample</stringProp></{_TCP}><hashTree/>
        </hashTree>"""
        rows = [r for r in _convert(groups).items if r["code"] == "JMX_ENV_SOURCE"]
        self.assertEqual([r["env_name"] for r in rows], [None, "UAT1", None, None, None])
        self.assertEqual(rows[0]["env_candidates"], ["SIT2", "UAT1"])
        self.assertFalse(rows[1]["env_candidates"])

    def test_explicit_port_and_host_header(self) -> None:
        """验证同主机不同端口分开识别且Host头不得覆盖连接地址。

        :return: 无
        """
        values = _variables(SIT2="example.test:8000", UAT1="https://example.test:9000")
        header = """<HeaderManager><collectionProp><elementProp>
            <stringProp name="Header.name">Host</stringProp><stringProp name="Header.value">${SIT2}</stringProp>
            </elementProp></collectionProp></HeaderManager><hashTree/>"""
        groups = f"""<ThreadGroup/><hashTree>{values}
            {http("其他", "https://other.test/query", header)}
            {http("已知", "https://example.test:9000/")}
            {http("协议不符", "http://example.test:9000/")}
            {http("端口", "http://example.test:8000/query")}
        </hashTree>"""
        result = _convert(groups)
        rows = [r for r in result.items if r["code"] == "JMX_ENV_SOURCE"]
        self.assertEqual([r["env_name"] for r in rows], [None, "UAT1", None, "SIT2"])
        issue, = [i for i in result.issues if i["code"] == "HTTP_TRANSPORT_HEADERS"]
        self.assertIn("原Host请求头与采样器地址不同", issue["message"])

    def test_host_only_alias_and_runtime_reference(self) -> None:
        """验证带连字符的环境名仅作为地址使用时无需生成同名运行变量。

        :return: 无
        """
        values = _variables(**{"ORD-UAT1": "example.test"})
        target = http("主机", "https://${ORD-UAT1}/query")
        body = """<HTTPSamplerProxy><stringProp name="HTTPSampler.domain">example.test</stringProp>
            <stringProp name="HTTPSampler.method">POST</stringProp>
            <elementProp name="HTTPsampler.Arguments"><collectionProp>
            <elementProp><stringProp name="Argument.value">${ORD-UAT1}</stringProp></elementProp>
            </collectionProp></elementProp></HTTPSamplerProxy><hashTree/>"""
        for extra in ("", body):
            result = _convert(f"<ThreadGroup/><hashTree>{values}{target}{extra}</hashTree>")
            self.assertEqual(any(i["code"] == "VARIABLE_NAME" for i in result.issues), bool(extra))
            source = next(i for i in result.items if i["code"] == "JMX_ENV_SOURCE")
            self.assertEqual(source["env_name"], "ORD-UAT1")
