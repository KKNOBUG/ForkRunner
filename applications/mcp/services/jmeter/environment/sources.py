"""从JMX采样器及其作用域内的初始变量提取环境依据。"""

import re
from collections import defaultdict
from urllib.parse import urlsplit

from lxml import etree

from applications.mcp.services.jmeter.samplers.http import _expand_url_part, _settings
from applications.mcp.services.jmeter.samplers.tcp import TCP_SAMPLER, tcp_target
from applications.mcp.services.drafts.rules import step_entries
from applications.mcp.services.imports.result import Conversion, sensitive_name


# 只从明确的环境标识中选取候选，ip、host和其他业务变量即便同值也不是环境名。
_ENVIRONMENT = re.compile(
    r"(?:[A-Z0-9]+[-_])*(?:SIT|UAT|KFLT|PL|DEV|TEST|QA|FAT|STAGE|STAGING|PRE|PROD|PRD)(?:[-_]?[0-9]+)?",
    re.IGNORECASE | re.ASCII,
)
_HOST_REFERENCE = re.compile(r"\$\{([\w.-]{1,255})\}(?=[:/?#]|$)")
_ABSOLUTE = re.compile(r"^(?:https?|\$\{[\w.-]+\})://", re.IGNORECASE)
_PASO = re.compile(r"[\w.-]{1,255}")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def transport_notice(request: dict, initial: dict[str, str]) -> str:
    """说明由平台客户端设置Host时可能产生的路由差异。

    :param request: 已转换地址的HTTP请求
    :param initial: 本组初始变量
    :return: 不含主机地址或请求头值的转换提示
    """
    host = next((v for k, v in request["headers"].items() if k.lower() == "host"), "")
    target = urlsplit(request["url"])
    if host and target.scheme in _DEFAULT_PORTS:
        supplied = _expand_url_part(host, initial)
        authorities = {target.netloc.casefold()}
        default_port = _DEFAULT_PORTS[target.scheme]
        if target.port in (None, default_port):
            name = target.netloc.casefold().removesuffix(f":{default_port}")
            authorities.update((name, f"{name}:{default_port}"))
        if supplied and "${" not in supplied and supplied.casefold() not in authorities:
            return "原Host请求头与采样器地址不同，平台按实际目标设置Host，请核对虚拟主机路由"
    return "主机和连接头由平台客户端设置"


def sampler_host_variable(
    node: etree._Element, child: etree._Element, defaults: dict[str, str]
) -> str | None:
    """取得实际连接主机位置引用的变量名。

    :param node: 来源采样器
    :param child: 采样器的直接配置子树
    :param defaults: 上层生效的HTTP默认值
    :return: 主机变量名或空值
    """
    kind = node.get("testclass") or node.tag
    if kind == TCP_SAMPLER:
        host = node.findtext("*[@name='TCPSampler.server']") or node.findtext("*[@name='server']", "")
    elif kind == "HTTPSamplerProxy":
        local = [n for n in child[::2] if n.tag == "ConfigTestElement" and n.get("enabled", "true").lower() != "false"]
        settings = defaults | _settings([*local, node])
        path = settings.get("HTTPSampler.path", "")
        # 完整地址优先于domain，请求头Host不决定连接目标。
        absolute = _ABSOLUTE.match(path)
        host = path[absolute.end():] if absolute else settings.get("HTTPSampler.domain", "")
    else:
        return None
    match = _HOST_REFERENCE.match(host)
    return match[1] if match and not sensitive_name(match[1]) else None


def _address_keys(step: dict) -> set[str]:
    """生成与已转换请求的协议及端口一致的初值匹配形式。

    :param step: MCP请求步骤
    :return: 服务主机、带端口的地址和完整来源地址
    """
    if step["kind"] == "tcp":
        tcp = step["tcp"]
        url = tcp_target(tcp.get("request_url"), tcp.get("request_port"))
    else:
        url = step.get("request", {}).get("url", "")
    parts = urlsplit(url)
    if not parts.scheme or not parts.hostname:
        return set()
    host = parts.hostname
    authority = f"[{host}]" if ":" in host else host
    default_port = _DEFAULT_PORTS.get(parts.scheme)
    port = parts.port or default_port
    keys = {host, authority, f"{authority}:{port}", f"{parts.scheme}://{authority}:{port}"}
    if port == default_port:
        keys.add(f"{parts.scheme}://{authority}")
    return keys


def record_environment_sources(
    result: Conversion, script: dict, variables: dict[str, str], locations: dict, host_variables: dict[str, str],
) -> None:
    """为当前线程组的各请求登记可追溯的应用和环境线索。

    :param result: 导入清单
    :param script: 当前线程组的MCP脚本
    :param variables: 原生预览按测试计划继承和线程组覆盖后的初值
    :param locations: 步骤稳定键与来源节点的对应关系
    :param host_variables: 各采样器主机字段引用的变量
    :return: 无
    """
    # 同址多个别名需要保留全部候选，只有采样器直接引用环境名时才能消除歧义。
    environments: dict[str, set[str]] = defaultdict(set)
    marks = set()
    for name, value in variables.items():
        if name.casefold() in {"paso", "apppaso"} and _PASO.fullmatch(value):
            marks.add(value.upper())
        if len(name) <= 64 and _ENVIRONMENT.fullmatch(name) and not sensitive_name(name):
            environments[value.lower().removesuffix("/")].add(name.upper())
    paso = next(iter(marks)) if len(marks) == 1 else None
    if not environments and not marks:
        return
    for _, step, _ in step_entries([script]):
        if step["kind"] not in {"http", "tcp"}:
            continue
        key = step["step_key"]
        source = locations[key]
        variable = host_variables.get(source["node_ref"])
        candidates = {name for address in _address_keys(step) for name in environments.get(address, ())}
        if variable and variable.upper() in candidates:
            candidates = {variable.upper()}
        if candidates or marks:
            result.record(
                source, "mapped", "JMX_ENV_SOURCE", "已识别请求所属应用或执行环境的来源变量", [key],
                paso=paso, paso_ambiguous=len(marks) > 1,
                env_name=next(iter(candidates)) if len(candidates) == 1 else None,
                source_variable=variable, env_candidates=sorted(candidates) if len(candidates) > 1 else [],
            )
