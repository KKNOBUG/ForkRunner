"""JMeter原生HTTP采样器转换。"""
import json
import re
from typing import Any
from urllib.parse import parse_qsl, quote, unquote_plus, urlsplit

from lxml import etree

from applications.mcp.services.autotest_jmeter_json import json_rules
from applications.mcp.services.autotest_jmeter_regex import regex_rule
from applications.mcp.services.autotest_jmeter_functions import parse_jmeter_template
from applications.mcp.services.autotest_request_body import detect_request_body
from common.xml_utils import XmlUtils
from applications.autotest.services.autotest_runtime.protocol_http import encode_http_header_values
from enums import AutoTestReqArgsType, AutoTestStepType, HTTPMethod


# 每项诊断依次记录代码、无报文值的用户提示、是否应跳过本步骤。
Issue = tuple[str, str, bool]
VARIABLE_NAME = re.compile(r"[\w.:-]+")
VARIABLE_REFERENCE = re.compile(r"\$\{([\w.:-]+)\}")
QUERY_PLACEHOLDER = re.compile(r"\$\{[^{}]*}")
SINGLE_JSON_PATH = re.compile(r"\$(?:\.[\w-]+|\[\d+\]|\['[\w.-]+'\])+")
QUERY_METHODS = {"GET", "DELETE", "OPTIONS"}
MANAGED_HEADERS = {"content-length", "transfer-encoding"}
AUTH_HEADERS = {"authorization", "proxy-authorization", "cookie", "x-api-key", "x-auth-token"}
MAX_URL_LENGTH = 2048
_TARGET_FIELDS = ("HTTPSampler.protocol", "HTTPSampler.domain", "HTTPSampler.port")


def _property(node: etree._Element, name: str, default: str = "") -> str:
    """读取组件的直接属性。

    :param node: 组件元素
    :param name: 属性名称
    :param default: 属性缺失时的值
    :return: 属性文本
    """
    return node.findtext(f"*[@name='{name}']", default)


def _settings(elements: list[etree._Element]) -> dict[str, str]:
    """按作用域合并采样器的非空属性。

    :param elements: 从外到内排列的默认配置与采样器
    :return: 生效的属性名和值
    """
    return {prop.get("name"): prop.text for element in elements for prop in element
            if prop.tag in ("boolProp", "stringProp", "intProp", "longProp") and prop.text}


def _expand_url_part(source: str, variables: dict[str, str]) -> str | None:
    """按平台地址长度限制展开静态变量。

    :param source: 地址片段
    :param variables: 已知静态变量
    :return: 展开后的片段或超长时的空值
    """
    start = 0
    result = ""
    for match in VARIABLE_REFERENCE.finditer(source):
        name = match[1]
        value = variables.get(name, match[0])
        if name.startswith("__") and name not in parse_jmeter_template(match[0]).variables:
            value = match[0]
        if len(result) + match.start() - start + len(value) > MAX_URL_LENGTH:
            return None
        result += source[start:match.start()] + value
        start = match.end()
    if len(result) + len(source) - start > MAX_URL_LENGTH:
        return None
    return result + source[start:]


def _valid_authority(authority: str | None) -> bool:
    """判断环境变量展开后是否只包含固定主机和可选端口。

    :param authority: 主机及端口文本
    :return: 是否可用于确定请求目标
    """
    if not authority or authority.endswith(":") or not re.fullmatch(r"[a-zA-Z0-9._:\[\]-]+", authority):
        return False
    try:
        address = urlsplit("//" + authority)
        return bool(address.hostname) and address.port != 0
    except ValueError:
        return False


def _http_url(settings: dict[str, str], variables: dict[str, str], issues: list[Issue],
              config_mode: str | None, function_variable_chars: dict[str, str]) -> tuple[str, bool]:
    """用可确定的静态变量合成请求地址。

    :param settings: 采样器的有效属性
    :param variables: 已知静态变量
    :param issues: 转换诊断
    :param config_mode: 指定的平台执行配置
    :param function_variable_chars: 函数初值可能生成的字符
    :return: 请求地址和原路径是否已含协议
    """
    source_path, separator, query = settings.get("HTTPSampler.path", "/").partition("?")
    path = _expand_url_part(source_path, variables)
    if path is not None and separator:
        # 合法模板里的静态变量可以展开，未适配函数的嵌套参数保留原文供核对。
        query_template = parse_jmeter_template(query)
        if not query_template.unsupported:
            query = _expand_url_part(query, variables)
        output_chars = query_template.output_chars + "".join(function_variable_chars.get(key, "")
                                                            for key in query_template.variables)
        if any(char in output_chars for char in "&#+%"):
            issues.append(("QUERY_FUNCTION_ENCODING", "查询串函数可能生成分隔符或转义字符，请核对编码后启用。", True))
        path = path + separator + query if query is not None else None
    full_path = re.match(r"^[a-z][a-z\d+.-]*://", path or "", re.I) is not None
    parts = [path]
    host = settings.get("HTTPSampler.domain", "")
    missing_target = False
    if not full_path and path is not None:
        parts = ["" if path.startswith("/") else "/", path]
        if host:
            port = _expand_url_part(settings.get("HTTPSampler.port", ""), variables)
            protocol = _expand_url_part(settings.get("HTTPSampler.protocol", "http"), variables)
            domain = _expand_url_part(host, variables)
            authority = domain if port in ("", "0") else f"{domain}:{port}"
            # 主机或端口不可确定时仅留空环境，保留路径及其查询串供后续绑定。
            variable_target = any(VARIABLE_REFERENCE.search(settings.get(key, "")) for key in _TARGET_FIELDS)
            if (not config_mode and variable_target
                    and (not protocol or protocol.lower() not in {"http", "https"} or not domain
                         or not _valid_authority(authority))):
                issues.append(("HTTP_TARGET_REQUIRED", "HTTP环境变量无法确定，请为保留的请求路径选择执行配置。", False))
                missing_target = True
            else:
                parts = [protocol, "://", domain, *([":", port] if port != "" and port != "0" else []), *parts]
    if None in parts or sum(len(part) for part in parts) > MAX_URL_LENGTH:
        issues.append(("HTTP_URL_TOO_LONG", "原地址超过平台长度限制，请重新配置请求地址。", True))
        return "", full_path
    url = "".join(parts)
    if "${" in url.partition("?")[0]:
        issues.append(("DYNAMIC_URL", "地址含运行时变量或JMeter函数，请配置目标地址后启用。", True))
    elif not full_path and not host:
        if not config_mode:
            issues.append(("RELATIVE_URL", "相对地址缺少目标应用执行配置，请配置后启用。", True))
    elif not missing_target:
        try:
            parsed = urlsplit(url)
            valid = (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                     and not parsed.username and not parsed.password and parsed.port != 0)
        except ValueError:
            valid = False
        if not valid:
            issues.append(("INVALID_HTTP_URL", "目标地址的协议、主机、端口或认证信息需要人工配置。", True))
    return url, full_path


def _headers(scope: list[etree._Element], issues: list[Issue], variables: dict[str, str],
             available: set[str]) -> list[dict[str, str]]:
    """按作用域合并请求头并标记平台无法发送的请求头。

    :param scope: 请求生效的配置
    :param issues: 转换诊断
    :param variables: 当前可用于地址展开的静态变量
    :param available: 包含上游提取结果的可用变量名
    :return: 平台请求头列表
    """
    headers = {}
    for manager in scope:
        if manager.tag != "HeaderManager":
            continue
        local_names = set()
        for header in manager.findall("collectionProp/elementProp"):
            if header.get("enabled") == "false":
                continue
            name = _property(header, "Header.name")
            key = name.lower()
            value = _property(header, "Header.value")
            if key in MANAGED_HEADERS:
                issues.append(("HTTP_FRAMING_HEADER", "正文长度与传输分帧由平台客户端重新计算。", False))
                continue
            if key in local_names or not re.fullmatch(r"[!#$%&'*+.^_`|~\w-]+", name, re.ASCII):
                issues.append(("HTTP_HEADER_KEY", "请求头含重复名称或不支持的名称，请核对后启用。", True))
            if "\r" in value or "\n" in value:
                issues.append(("HTTP_HEADER_VALUE", "请求头值含换行，请核对后启用。", True))
            local_names.add(key)
            headers[key] = {"key": name, "value": value, "desc": ""}
    # 环境变量缺失时由客户端按最终目标生成Host，避免阻断无关的响应提取和下游请求。
    if "host" in headers:
        host = headers["host"]["value"]
        names = set(VARIABLE_REFERENCE.findall(host))
        static_host = names and names <= variables.keys()
        if names - available or (static_host and not _valid_authority(_expand_url_part(host, variables))):
            del headers["host"]
            issues.append(("HTTP_HOST_FROM_ENV", "Host请求头的环境变量无法确定，已改由客户端按目标地址生成。", False))
    return list(headers.values())


def _request_arguments(step: dict[str, Any], elements: list[etree._Element], settings: dict[str, str],
                       full_path: bool, issues: list[Issue]) -> None:
    """转换原始正文以及查询和表单参数。

    :param step: 待填写的HTTP步骤
    :param elements: 有效默认配置与采样器
    :param settings: 采样器的有效属性
    :param full_path: 采样器路径是否为完整地址
    :param issues: 转换诊断
    :return: 无
    """
    args = [arg for element in reversed(elements) for arg in element.findall(
        "elementProp[@name='HTTPsampler.Arguments']/collectionProp/elementProp") if arg.get("enabled") != "false"]
    rows = [{"key": _property(arg, "Argument.name"), "value": _property(arg, "Argument.value"), "desc": ""}
            for arg in args]
    method = step.get("request_method")
    query: list[tuple[str, str]] = []
    # 引擎传给httpx的params即使是空字典也会覆盖URL中的查询串。
    url, has_query, query_text = step["request_url"].partition("?")
    if has_query:
        # 先保护表达式自身的字符，再解码查询串，以免改变函数参数中的加号、百分号等字面量。
        encoded = QUERY_PLACEHOLDER.sub(lambda match: quote(match[0], safe=""), query_text)
        query = parse_qsl(encoded.split("#", 1)[0], keep_blank_values=True)
        if "${" in unquote_plus(QUERY_PLACEHOLDER.sub("", query_text)):
            issues.append(("QUERY_EXPRESSION_ENCODING", "查询串包含编码的占位符或嵌套表达式，请核对后启用。", True))
        step["request_url"] = url
        if "%" in query_text or "+" in query_text or any("=" not in part for part in query_text.split("&")):
            issues.append(("QUERY_ENCODING", "地址中的查询参数将重新编码，请核对编码及签名。", False))
    body_raw = settings.get("HTTPSampler.postBodyRaw") == "true"
    if rows and method in QUERY_METHODS:
        if full_path:
            issues.append(("ABSOLUTE_PATH_ARGUMENTS", "JMeter完整路径已自带地址，独立查询参数未追加。", False))
        else:
            query.extend((row["key"], row["value"]) for row in rows)
        if body_raw:
            issues.append(("HTTP_METHOD_BODY", "此方法的原始正文与查询参数行为需人工确认。", True))
    elif rows and method in {"HEAD", "TRACE", "CONNECT"}:
        issues.append(("HTTP_METHOD_BODY", "原方法使用独立参数，平台请求方法与载荷需要人工确认。", True))
    elif rows and (body_raw or all(not row["key"] for row in rows)):
        step["request_text"] = "".join(row["value"] for row in rows)
        if any(_property(arg, "HTTPArgument.always_encode") == "true" for arg in args):
            issues.append(("RAW_ARGUMENT_ENCODING", "原始正文分段要求URL编码，请核对实际发送内容。", True))
    elif rows:
        step.update(request_args_type=AutoTestReqArgsType.X_WWW_FORM_URLENCODED.value,
                    request_form_urlencoded=rows)
        if method != "POST":
            issues.append(("HTTP_METHOD_FORM", "此方法的具名请求参数需要核对正文格式。", True))
    if query:
        step["request_params"] = [{"key": key, "value": value, "desc": ""} for key, value in query]
        if step["request_args_type"] == AutoTestReqArgsType.NONE.value:
            step["request_args_type"] = AutoTestReqArgsType.PARAMS.value
    for pairs in (step.get("request_params", []), step.get("request_form_urlencoded", [])):
        keys = [row["key"] for row in pairs]
        if any(not key or "${" in key for key in keys) or len(set(keys)) != len(keys):
            issues.append(("HTTP_ARGUMENT_KEYS", "参数含空键、动态键或重复键，请核对后启用。", True))
    if not body_raw and any(_property(arg, "HTTPArgument.always_encode") == "false" or
                            _property(arg, "Argument.metadata", "=") != "=" for arg in args):
        issues.append(("HTTP_ARGUMENT_ENCODING", "JMeter参数的原始编码或分隔符无法直接保留。", True))


def _sampler_options(elements: list[etree._Element], settings: dict[str, str], issues: list[Issue]) -> None:
    """记录影响采样器传输行为的配置。

    :param elements: 有效默认配置与采样器
    :param settings: 采样器有效属性
    :param issues: 转换诊断
    :return: 无
    """
    files = any(element.find("elementProp[@name='HTTPsampler.Files']/collectionProp/elementProp") is not None
                for element in elements)
    if files or settings.get("HTTPSampler.FILE_NAME") or settings.get("HTTPSampler.DO_MULTIPART_POST") == "true":
        issues.append(("HTTP_MULTIPART", "文件附件或Multipart编码需要在平台重新配置。", True))
    if any(settings.get(f"HTTPSampler.{field}") for field in ("proxyHost", "proxyPort", "proxyUser", "proxyPass", "ipSource")):
        issues.append(("HTTP_NETWORK_CONFIG", "代理或源网络地址需要重新配置。", True))
    if settings.get("HTTPSampler.contentEncoding", "utf-8").lower() not in ("utf-8", "utf8"):
        issues.append(("HTTP_CHARSET", "原正文使用其他字符编码，请核对平台发送内容。", True))
    if any(settings.get(f"HTTPSampler.{key}") == "true" for key in ("follow_redirects", "auto_redirects")):
        issues.append(("HTTP_REDIRECTS", "原采样器启用了重定向，平台将返回首个响应。", False))
    if settings.get("HTTPSampler.image_parser") == "true":
        issues.append(("HTTP_EMBEDDED_RESOURCES", "页面嵌入资源的额外请求未迁移。", False))
    if any(settings.get(f"HTTPSampler.{field}", "0") != "0" for field in ("connect_timeout", "response_timeout")):
        issues.append(("HTTP_TIMEOUT", "自定义连接或响应超时未迁移，执行时使用平台配置。", False))


def _response_rules(scope: list[etree._Element], step: dict[str, Any], issues: list[Issue], available: set[str]) -> set[str]:
    """转换能由原生响应规则表达的JSON提取与断言。

    :param scope: 各层生效的组件
    :param step: 待填写的HTTP步骤
    :param issues: 转换诊断
    :param available: 请求前可用的筛选变量
    :return: 已生成提取规则的变量名
    """
    produced = set()
    for component in scope:
        tag = component.tag
        if tag in {"JSONPostProcessor", "RegexExtractor"} and _property(component, "Sample.scope") == "all":
            issues.append(("JMX_FINAL_RESPONSE", "平台仅对最终响应提取，需确认不依赖重定向或子样本。", False))
        if tag == "RegexExtractor":
            try:
                rule = regex_rule(component)
                if _property(component, "RegexExtractor.useHeaders") == "as_document":
                    issues.append(("JMX_DOCUMENT_JSON", "文档提取仅按JSON响应文本处理，不解码二进制文档", False))
            except ValueError:
                issues.append(("JMX_REGEX_UNSUPPORTED", "正则来源、分组、模板或匹配策略需要人工核对", True))
            else:
                step.setdefault("extract_variables", []).append(rule)
                produced.add(rule["name"])
        elif tag == "JSONPostProcessor":
            name = _property(component, "JSONPostProcessor.referenceNames")
            path = _property(component, "JSONPostProcessor.jsonPathExprs")
            if (not VARIABLE_NAME.fullmatch(name) or len(name) > 256 or not SINGLE_JSON_PATH.fullmatch(path)
                    or len(path) > 4096 or _property(component, "JSONPostProcessor.match_numbers", "0") not in ("0", "1")
                    or _property(component, "JSONPostProcessor.defaultValues")
                    or _property(component, "JSONPostProcessor.compute_concat") == "true"
                    or _property(component, "Sample.scope", "parent") not in ("", "parent")):
                if rules := json_rules(component, available):
                    step.setdefault("extract_variables", []).extend(rules)
                    for rule, match in zip(rules, _property(component, "JSONPostProcessor.match_numbers").split(";")):
                        if match == "1":
                            produced.add(rule["name"])
                        produced.add(rule["name"] + "_matchNr")
                    continue
                issues.append(("JSON_EXTRACTOR_UNSUPPORTED", "JSON提取规则或筛选变量来源未适配，后续依赖需补配。", "[?(" in path))
                continue
            step.setdefault("extract_variables", []).append(dict(name=name, source="Response Json", scope="SOME", expr=path))
            produced.add(name)
        elif tag == "JSONPathAssertion":
            path = _property(component, "JSON_PATH")
            expected = _property(component, "EXPECTED_VALUE")
            if (_property(component, "JSONVALIDATION") == "false"
                    and _property(component, "Sample.scope", "parent") in {"", "parent"}
                    and all(_property(component, flag, "false") == "false" for flag in ("EXPECT_NULL", "INVERT"))
                    and len(path) <= 512 and re.fullmatch(r"\$(?:\.[A-Za-z_][A-Za-z0-9_]*|\[\d+\])+", path)):
                # 路径未命中时原生提取会失败，命中后空集合不排除任何值，包括空串和null。
                step.setdefault("assert_validators", []).append(dict(
                    name=component.get("testname", "JSON断言")[:256] or "JSON断言",
                    source="Response Json", expr=path, operation="不属于集合", except_value="[]"))
                continue
            # JMeter非正则模式读取JSON期望值，原生等于会归一化数字和布尔值，只映射普通文本。
            if expected.startswith('"'):
                try:
                    expected = json.loads(expected)
                except json.JSONDecodeError:
                    expected = ""
            literal = bool(re.fullmatch(r"[\w -]+", expected) and re.search(r"[^\d .-]", expected)
                           and expected.lower() not in {"null", "true", "false"})
            if (SINGLE_JSON_PATH.fullmatch(path) and len(path) <= 4096 and literal
                    and _property(component, "JSONVALIDATION") == "true"
                    and all(_property(component, flag, "false") == "false" for flag in ("EXPECT_NULL", "INVERT"))
                    and _property(component, "ISREGEX", "true") == "false"):
                step.setdefault("assert_validators", []).append(dict(
                    name=component.get("testname", "JSON断言")[:256] or "JSON断言",
                    source="Response Json", expr=path, operation="等于", except_value=expected))
            else:
                issues.append(("JSON_ASSERTION_UNSUPPORTED", "原JSON断言的存在性、模式或比较条件需要人工补配。", False))
        elif (isinstance(tag, str) and tag != "HeaderManager"
              and tag.endswith(("Assertion", "Extractor", "PostProcessor", "Timer", "PreProcessor", "Manager"))):
            skip = tag.endswith(("PreProcessor", "Manager")) or tag in {"JSR223PostProcessor", "BeanShellPostProcessor"}
            issues.append(("HTTP_SCOPE_UNSUPPORTED", f"请求作用域内的{tag}暂未转换，请核对其影响。", skip))
        elif tag in {"CSVDataSet", "CounterConfig"}:
            issues.append(("RUNTIME_SOURCE", f"{tag}的运行时变量来源需要在平台补配。", False))
    return produced


def _request_value(source: str, available_names: set[str], issues: list[Issue], function_variable_chars: dict[str, str], *,
                   raw: bool = False, header: str = "") -> str:
    """转换平台会在发送时求值的JMeter请求字段。

    :param source: 原始字段值
    :param available_names: 当前路径可用的变量
    :param issues: 转换诊断
    :param function_variable_chars: 函数初值可能生成的字符
    :param raw: 是否按原始正文逐段插值
    :param header: 所属请求头名称
    :return: 包含平台函数及原变量引用的字段值
    """
    template = parse_jmeter_template(source)
    if template.unsupported:
        issues.append(("JMETER_EXPRESSION", "请求含未转换的表达式[" + "、".join(template.unsupported) + "]，请补配后启用。", True))
    for missing in sorted(template.variables - available_names):
        issues.append(("VARIABLE_SOURCE_MISSING", f"请求变量[{missing}]缺少可用来源，请补配后启用。", True))
    if header:
        chars = template.literal + template.output_chars + "".join(function_variable_chars.get(key, "")
                                                                  for key in template.variables)
        if encode_http_header_values({"v": chars})["v"] != chars:
            issues.append(("HTTP_HEADER_ENCODING", f"请求头[{header}]含平台会进行百分号编码的字符，请核对实际取值。",
                           header.lower() in AUTH_HEADERS))
    return template.converted if raw else template.as_text()


def convert_request_body(
    step: dict, body: str, available_names: set[str], issues: list[Issue],
) -> None:
    """按实际类型转换JMeter的HTTP和TCP报文模板。

    :param step: 待填写的原生步骤
    :param body: 原始正文
    :param available_names: 已有变量
    :param issues: 转换诊断
    :return: 无
    """
    kind, content = detect_request_body(body)
    step["request_args_type"] = kind

    def convert_json(value: Any) -> Any:
        """按JSON叶子转换函数并保留数字、布尔值与空值。

        :param value: 当前字段值
        :return: 转换后的字段值
        """
        if isinstance(value, dict):
            return {key: convert_json(child) for key, child in value.items()}
        if isinstance(value, list):
            return [convert_json(child) for child in value]
        if isinstance(value, str) and "${" in value:
            return _request_value(value, available_names, issues, {})
        return value

    def convert_segment(segment: str, kind: str, quote: str | None) -> str:
        """按XML执行器的求值范围转换文本和属性值。

        :param segment: 原始片段
        :param kind: XML片段类型
        :param quote: 属性引号
        :return: 保留拼接语义的片段
        """
        if "${" not in segment:
            return segment
        if kind == XmlUtils.SEGMENT_CDATA:
            text = _request_value(segment[9:-3], available_names, issues, {})
            return f"<![CDATA[{text}]]>"
        return _request_value(segment, available_names, issues, {})

    if kind == AutoTestReqArgsType.JSON.value:
        step["request_body"] = convert_json(content)
    elif kind == AutoTestReqArgsType.XML.value:
        step["request_text"] = XmlUtils.replace_text_segments(body, convert_segment)
    else:
        protocol = "TCP" if step["step_type"] == AutoTestStepType.TCP.value else "HTTP"
        source = body.lstrip("\ufeff \r\n\t")
        if source.startswith("<"):
            issues.append((f"{protocol}_XML_REVIEW", "XML报文格式不完整或包含文档类型声明，已保留原文，请核对后启用", True))
        elif source.startswith(("{", "[")):
            issues.append((f"{protocol}_JSON_REVIEW", "正文无法无损转换为JSON对象，已保留原文，请核对报文格式", False))
        step["request_text"] = _request_value(body, available_names, issues, {}, raw=True)


def convert_http(node: etree._Element, scope: list[etree._Element], variables: dict[str, str],
                 available_names: set[str], project_id: int, config_mode: str | None, *,
                 function_variable_chars: dict[str, str] | None = None
                 ) -> tuple[dict[str, Any], list[Issue], set[str]]:
    """将JMeter采样器及生效配置转换为平台HTTP步骤。

    :param node: 启用的HTTP采样器
    :param scope: 从外到内生效的配置及采样器子组件
    :param variables: 已知当前值的静态变量
    :param available_names: 当前控制路径已提供的变量名
    :param project_id: 请求所属应用
    :param config_mode: 应用执行配置
    :param function_variable_chars: 函数初值可能生成的字符
    :return: 平台步骤字段、转换诊断、可供后续步骤引用的提取变量名
    """
    issues: list[Issue] = []
    function_variable_chars = function_variable_chars or {}
    defaults = [element for element in scope if element.tag == "ConfigTestElement" and (
        element.get("guiclass") == "HttpDefaultsGui" or any(
            p.get("name", "").startswith("HTTPSampler.") for p in element))]
    elements = [*defaults, node]
    settings = _settings(elements)
    url, full_path = _http_url(settings, variables, issues, config_mode, function_variable_chars)
    names = available_names | variables.keys()
    step: dict[str, Any] = dict(step_type=AutoTestStepType.HTTP.value,
                                step_name=node.get("testname", "")[:255] or "HTTP请求",
                                request_project_id=project_id, request_url=url, request_config_mode=config_mode,
                                request_args_type=AutoTestReqArgsType.NONE.value,
                                request_header=_headers(scope, issues, variables, names))
    method = settings.get("HTTPSampler.method", "GET").upper()
    if method in HTTPMethod:
        step["request_method"] = method
    else:
        issues.append(("HTTP_METHOD", "原请求方法暂不支持，请选择请求方法后启用。", True))
    _request_arguments(step, elements, settings, full_path, issues)
    _sampler_options(elements, settings, issues)
    if "request_text" in step:
        convert_request_body(step, step.pop("request_text"), names, issues)
    for field in ("request_header", "request_params", "request_form_urlencoded"):
        for row in step.get(field, []):
            row["value"] = _request_value(row["value"], names, issues, function_variable_chars,
                                          header=row["key"] if field == "request_header" else "")
    produced = _response_rules(scope, step, issues, names)
    issues = list(dict.fromkeys(issues))
    step["step_is_skipped"] = any(skip for _, _, skip in issues)
    return step, issues, set() if step["step_is_skipped"] else produced
