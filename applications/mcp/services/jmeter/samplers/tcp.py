"""转换JMeter自定义TCP采样器的配置和报文。"""

import re
from ipaddress import AddressValueError, IPv6Address
from typing import Any

from lxml import etree

from applications.mcp.services.jmeter.samplers.http import Issue, _expand_url_part, _property, convert_request_body
from applications.autotest.services.autotest_runtime.builtin_variables import strip_host_scheme
from applications.mcp.services.jmeter.extractors.regex import regex_rule
from enums import AutoTestStepType, AutoTestTcpConnectType, AutoTestTcpDatagramLength
from enums import AutoTestTcpEndSymbol, AutoTestTcpRadix


TCP_SAMPLER = "priv.guiyang.jmeter.protocol.tcp.sampler.TCPSampler"
XML_CAPTURE = re.compile(r"<([A-Za-z_][A-Za-z0-9_:-]*)>\(\.\*\?\)</\1>")
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_HOST = re.compile(r"[A-Za-z0-9._:-]+")
# 此插件以选项序号保存进制和连接类型，和标准TCP采样器的参数无关。
_RADIX = {
    "1": AutoTestTcpRadix.DECIMAL.value,
    "10": AutoTestTcpRadix.DECIMAL.value,
    "16": AutoTestTcpRadix.HEX.value,
    **{item.value: item.value for item in AutoTestTcpRadix},
}
_CONNECT = {"0": AutoTestTcpConnectType.SHORT.value, **{item.value: item.value for item in AutoTestTcpConnectType}}
_TAIL = {
    "": AutoTestTcpEndSymbol.NONE.value,
    "\r\n": AutoTestTcpEndSymbol.CRLF.value,
    "\r": AutoTestTcpEndSymbol.CR.value,
    "\n": AutoTestTcpEndSymbol.LF.value,
    **{item.value: item.value for item in AutoTestTcpEndSymbol},
}


def tcp_target(host: str | None, port: str | None) -> str:
    """按平台TCP执行器的独立主机与端口构造匹配键。

    :param host: 服务主机
    :param port: 配置端口
    :return: 固定地址的TCP匹配键或无法匹配时的空串
    """
    name = strip_host_scheme(host) or ""
    number = (port or "").strip()
    if not _HOST.fullmatch(name) or not re.fullmatch(r"[0-9]{1,5}", number) or not 1 <= int(number) <= 65535:
        return ""
    if ":" in name:
        try:
            name = f"[{IPv6Address(name)}]"
        except AddressValueError:
            # 主机字段内嵌端口与平台单独提供端口的寻址方式不兼容。
            return ""
    return f"tcp://{name.lower()}:{int(number)}"


def _frame(props: dict[str, str], issues: list[Issue]) -> dict[str, Any]:
    """转换插件的帧设置和毫秒接收超时。

    :param props: 采样器属性
    :param issues: 当前请求的诊断
    :return: 平台TCP帧字段
    """
    radix = _RADIX.get(props.get("message.head.radix", "1"))
    width = props.get("message.head.length", "8")
    connect = _CONNECT.get(props.get("connect.type", "0"))
    tail = _TAIL.get(props.get("message.tail", ""))
    eol = props.get("response.eol", "")
    encoding = props.get("encoding.type") or "UTF-8"
    hex_flag = props.get("message.type", "false").lower()
    timeout = props.get("timeout", "")
    frame: dict[str, Any] = {
        "tcp_radix": radix, "tcp_connect_type": connect, "tcp_request_end_symbol": tail,
        "tcp_datagram_length": AutoTestTcpDatagramLength.EXCLUDE.value,
    }
    if not radix or not connect or tail is None or hex_flag not in {"true", "false"}:
        issues.append(("TCP_FRAME_REVIEW", "插件帧格式或连接方式未识别，请核对后启用", True))
    if re.fullmatch(r"[2-9]|10", width):
        frame["tcp_radix_length"] = int(width)
    elif radix != AutoTestTcpRadix.NONE.value:
        issues.append(("TCP_HEAD_LENGTH", "报文头长度应为2至10位，请核对后启用", True))
    if len(eol) <= 64:
        frame["tcp_response_end_symbol"] = _TAIL.get(eol, eol) if eol else ""
    else:
        issues.append(("TCP_EOL", "响应结束符超过平台长度限制，请核对后启用", True))
    if timeout:
        if re.fullmatch(r"[0-9]{1,10}", timeout) and int(timeout) > 0:
            frame["tcp_response_timeout"] = int(timeout) / 1000
        else:
            issues.append(("TCP_TIMEOUT", "原接收超时无法转换为平台秒数，请核对后启用", True))
    if len(encoding) <= 32 and re.fullmatch(r"[A-Za-z0-9._-]+", encoding):
        try:
            "".encode(encoding)
        except LookupError:
            pass
        else:
            frame["tcp_encoding"] = encoding
    if "tcp_encoding" not in frame:
        issues.append(("TCP_ENCODING", "原报文编码不可用，请选择平台支持的文本编码", True))
    frame["tcp_hex_string"] = hex_flag == "true"
    return frame


def _capture(node: etree._Element) -> dict | None:
    """将首个匹配的XML标签捕获转换为原生响应文本提取。

    :param node: 正则提取器
    :return: 平台提取规则或不能等价表示时的空值
    """
    name = _property(node, "RegexExtractor.refname")
    expr = _property(node, "RegexExtractor.regex")
    if (
        not _NAME.fullmatch(name) or len(expr) > 512 or not XML_CAPTURE.fullmatch(expr)
        or _property(node, "RegexExtractor.useHeaders", "false") != "false"
        or _property(node, "RegexExtractor.template") != "$1$"
        or _property(node, "RegexExtractor.match_number") != "1"
        or _property(node, "RegexExtractor.default")
        or _property(node, "Sample.scope", "parent") not in ("", "parent")
    ):
        return None
    return dict(name=name, source="response text", expr=expr, scope="SOME", index=1)


def _body_check(node: etree._Element) -> dict | None:
    """将响应正文单个固定子串断言转换为字面匹配。

    :param node: 响应断言组件
    :return: 原生断言或空值
    """
    values = node.xpath("./collectionProp[@name='Asserion.test_strings']/stringProp/text()")
    if (len(values) != 1 or not 1 <= len(values[0]) <= 256 or "$" + "{" in values[0]
            or _property(node, "Sample.scope", "parent") not in ("", "parent")
            or _property(node, "Assertion.test_field") != "Assertion.response_data"
            or _property(node, "Assertion.test_type") != "16"
            or _property(node, "Assertion.assume_success", "false") != "false"):
        return None
    return dict(name="JMeter响应包含指定文本", source="Response Text", expr=re.escape(values[0]),
                operation="等于", except_value=values[0])


def convert_tcp(
    node: etree._Element, scope: list[etree._Element], variables: dict[str, str],
    available_names: set[str], project_id: int, config_mode: str | None,
) -> tuple[dict, list[Issue], set[str]]:
    """将自定义TCP采样器映射为平台请求和响应提取步骤。

    :param node: 原始采样器
    :param scope: 生效的配置和处理器
    :param variables: 可用于地址匹配的静态变量
    :param available_names: 当前路径已产生的变量名
    :param project_id: 所属应用
    :param config_mode: 手动指定的配置标识
    :return: 原生步骤、转换诊断以及提取的变量名
    """
    props = {p.get("name", "").removeprefix("TCPSampler."): p.text or "" for p in node}
    issues: list[Issue] = []
    body = props.get("request", "")
    step = {
        "step_type": AutoTestStepType.TCP.value, "step_name": node.get("testname") or "TCP请求",
        "request_project_id": project_id, "request_config_mode": config_mode,
        **_frame(props, issues),
    }
    if not body:
        issues.append(("TCP_BODY_EMPTY", "TCP请求报文为空，请补充后启用", True))
    convert_request_body(step, body, available_names, issues)
    # 主机和端口只用于查找APP配置，实际执行由平台环境提供目标。
    if not config_mode:
        host = _expand_url_part(props.get("server", ""), variables)
        port = _expand_url_part(props.get("port", ""), variables)
        if tcp_target(host, port):
            step.update(request_url=host, request_port=port)
        else:
            issues.append(("TCP_TARGET_REQUIRED", "TCP主机或端口无法确定，已保留报文并跳过环境匹配", False))
    extracts = []
    plain = False
    for child in scope:
        if child.tag == "RegexExtractor":
            if rule := _capture(child):
                extracts.append(rule)
                plain = True
                continue
            try:
                rule = regex_rule(child)
                if (rule["source"] != "Response Text" or not _NAME.fullmatch(rule["name"]) or rule["index"] != 1
                        or len(rule["expr"]) > 512 or _property(child, "Sample.scope", "parent") not in ("", "parent")):
                    raise ValueError
            except ValueError:
                issues.append(("TCP_EXTRACT_REVIEW", "正则提取的分组、匹配序号或默认值需要核对", True))
            else:
                extracts.append(dict(rule, source="response text"))
                issues.append(("TCP_JMX_REGEX", "保留响应文本提取的模板和默认值，请核对报文格式", False))
        elif child.tag == "ResponseAssertion" and (rule := _body_check(child)):
            step.setdefault("assert_validators", []).append(rule)
        elif child.tag.endswith("Timer") or child.tag in {"CSVDataSet", "CounterConfig"}:
            issues.append(("RUNTIME_SOURCE", f"TCP请求的{child.tag}运行设置需要在平台补配", False))
        elif child.tag.endswith(("Processor", "Assertion", "Extractor")):
            issues.append(("TCP_SCOPE_UNSUPPORTED", f"TCP请求的{child.tag}需在平台补配，请核对后启用", True))
    if extracts:
        step["extract_variables"] = extracts
    if plain:
        issues.append(("TCP_EXTRACT_MATCH", "已转换响应文本首个匹配的第1组，未匹配时平台会报告提取失败", False))
    return step, list(dict.fromkeys(issues)), {item["name"] for item in extracts}
