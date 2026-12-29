"""将JMeter预览中的请求和提取规则转换为草稿步骤。"""

import re
from typing import Any, get_args
from urllib.parse import urlsplit

from applications.mcp.errors import ToolError
from applications.mcp.schemas.step_schema import Http, Tcp
from applications.mcp.services.drafts.targets import request_origin
from applications.mcp.services.jmeter.environment.sources import transport_notice
from applications.mcp.services.jmeter.extractors.json import JSON_PREFIX
from applications.mcp.services.jmeter.extractors.regex import PREFIX
from .result import Conversion, sensitive_name


_SOURCES = {
    "response json": "response_json",
    "response headers": "response_headers",
    "request json": "request_json",
    "request headers": "request_headers",
}
_FORM = "x-www-form-urlencoded"
_DRAFT_METHODS = get_args(Http.model_fields["method"].annotation)
VARIABLE_KEY = re.compile(r"[a-zA-Z][A-Za-z_0-9]{0,63}\Z")
_CALL = re.compile(
    r"\$\{(?:mcp_)?(generate_(?:uuid|datetime_milliseconds|datetime|random_int|random_string|epoch_milliseconds))\("
)
_RAW_SECRET = re.compile(
    r"""(?:["'\s<]|^)(?:password|passwd|authorization|cookie|(?:access[_-]?)?token|api[_-]?key|secret)["'\s]*(?:[:=>])""",
    re.I,
)


def convert_field(value: Any, field: str, source: dict, key: str, result: Conversion) -> Any:
    """保护敏感字段并定位已转换函数。

    :param value: 原生转换后的字段
    :param field: 所在字段
    :param source: 来源位置
    :param key: 步骤或脚本键
    :param result: 转换清单
    :return: 可保存的字段值
    """
    if sensitive_name(field.rsplit("/", 1)[-1]) or (isinstance(value, str) and _RAW_SECRET.search(value)):
        result.record(
            source, "config_needed", "SECRET_INPUT", "凭证字段需从受控配置补齐", [key], field_path=field
        )
        return ""
    if isinstance(value, dict):
        return {name: convert_field(child, f"{field}/{name}", source, key, result) for name, child in value.items()}
    if isinstance(value, list):
        return [convert_field(child, f"{field}/{i}", source, key, result) for i, child in enumerate(value)]
    if isinstance(value, str):
        for index, match in enumerate(_CALL.finditer(value)):
            result.record(
                source,
                "mapped",
                "JMX_FUNCTION",
                "已将 JMeter 函数映射为平台函数",
                [key],
                field_path=field,
                occurrence_index=index,
                native_call=match[1],
                rule_version="jmeter-native-2",
                evaluation={"when": "case_start" if field.startswith("session_variables/") else "field_read"},
                result_type="string",
            )
    return value


def convert_step(native: dict, refs: dict, prefix: str, result: Conversion, initial: dict[str, str]) -> dict:
    """把一个原生节点转成递归步骤定义。

    :param native: 原生节点
    :param refs: 步骤序号与来源对应表
    :param prefix: 脚本稳定键
    :param result: 转换清单
    :param initial: 本组初始变量
    :return: 步骤定义
    """
    ref = refs[native["step_no"]]
    source = {"tree_path": ref["source_path"], "node_ref": ref["node_ref"]}
    key = ref["step_key"]
    step = {"step_key": key, "name": native["step_name"], "skipped": bool(native.get("step_is_skipped"))}
    kind = native["step_type"]
    if kind == "循环结构":
        mapped = {
            "mode": "loop_mode",
            "count": "loop_maximums",
            "iterable": "loop_iterable",
            "condition": "loop_conditions",
            "interval": "loop_interval",
            "timeout": "loop_timeout",
            "on_error": "loop_on_error",
            "index_var": "loop_index",
            "key_var": "loop_key",
            "value_var": "loop_value",
        }
        loop = {dest: native[src] for dest, src in mapped.items() if native.get(src) is not None}
        # 原生步骤用字符串保存次数，草稿用整数区分固定次数和运行时表达式。
        if "count" in loop and loop["count"].isdigit():
            loop["count"] = int(loop["count"])
        step.update(
            kind="loop",
            loop=loop,
            children=[convert_step(item, refs, prefix, result, initial) for item in native.get("children", [])],
        )
    elif kind == "条件分支":
        branches = []
        for i, branch in enumerate(native.get("branch_items", []), 1):
            branches.append(
                {
                    "branch_key": f"branch_{i}",
                    "type": branch["branch_type"],
                    "condition": branch.get("branch_conditions"),
                    "steps": [convert_step(item, refs, prefix, result, initial) for item in branch.get("branch_children", [])],
                }
            )
        step.update(kind="if", branches=branches)
    elif kind == "数据库请求":
        operations = native["database_operates"]
        step.update(kind="database", project_id=operations[0]["project_id"], jmeter={"database_operates": operations})
        result.record(source, "mapped", "JMX_DATABASE", "已生成原生数据库查询和行号变量映射", [key])
    elif kind == "代码请求(Python)":
        step.update(kind="python", jmeter={"code": native["code"]})
        if native.get("defined_variables"):
            step["jmeter"]["defined_variables"] = native["defined_variables"]
        if native.get("assert_validators"):
            step["jmeter"]["assert_validators"] = native["assert_validators"]
        result.record(source, "mapped", "JMX_PYTHON", "已生成原生Python步骤", [key])
    elif kind == "等待控制":
        step.update(kind="wait", seconds=native["wait"])
    elif kind == "TCP请求":
        tcp = {field: native[field] for field in Tcp.model_fields if field in native}
        body_field = "request_body" if tcp["request_args_type"] == "json" else "request_text"
        tcp[body_field] = convert_field(tcp[body_field], "body", source, key, result)
        step.update(kind="tcp", project_id=native["request_project_id"], tcp=tcp)
        if native.get("assert_validators"):
            step["jmeter"] = {"assert_validators": native["assert_validators"]}
    elif kind == "HTTP请求":
        url = native.get("request_url") or "/"
        try:
            parts = urlsplit(url)
            if parts.query or parts.fragment:
                raise ValueError
            # 运行时主机不能参与静态匹配，保留路径并让用户选择或补充环境。
            if "${" in parts.netloc and parts.hostname and "@" not in parts.netloc:
                url = parts.path or "/"
            request_origin({"url": url})
        except (ValueError, ToolError):
            url = "/"
            result.record(
                source,
                "config_needed",
                "URL_CONFIGURATION",
                "请核对请求地址，去除内嵌凭证并单独填写查询参数",
                [key],
            )
        req = {"method": native.get("request_method"), "url": url, "body_kind": "none"}
        for name, target in (("request_header", "headers"), ("request_params", "query")):
            req[target] = {
                row["key"]: convert_field(row["value"], target + "/" + row["key"], source, key, result)
                for row in native.get(name) or []
            }
        # 传输层根据绑定地址设置主机和连接，不能沿用导出时的目标主机。
        transport = [key for key in req["headers"] if key.lower() in {"host", "connection"}]
        if transport:
            notice = transport_notice(req, initial)
            for header in transport:
                del req["headers"][header]
            result.record(source, "changed", "HTTP_TRANSPORT_HEADERS", notice, [key])
        if native.get("request_args_type") == _FORM:
            req.update(
                body_kind="form_urlencoded",
                body=[
                    {
                        "key": row["key"],
                        "value": convert_field(row["value"], "form/" + row["key"], source, key, result),
                    }
                    for row in native.get("request_form_urlencoded") or []
                ],
            )
        elif native.get("request_body") is not None:
            req.update(body_kind="json", body=convert_field(native["request_body"], "body", source, key, result))
        elif native.get("request_text") is not None:
            kind = "xml" if native.get("request_args_type") == "xml" else "text"
            req.update(body_kind=kind, body=convert_field(native["request_text"], "body", source, key, result))
        rules = [
            {
                "assertion_key": "http_min",
                "source": "response_status",
                "expr": "$",
                "op": "大于等于",
                "expected": 200,
            },
            {
                "assertion_key": "http_max",
                "source": "response_status",
                "expr": "$",
                "op": "小于",
                "expected": 400,
            },
        ]
        for index, rule in enumerate(native.get("assert_validators") or [], 1):
            assertion_key = f"rule_{index}"
            expected = rule["except_value"]
            if rule["operation"] == "不属于集合" and expected == "[]":
                assertion_key = "json_path_exists" if index == 1 else f"json_path_exists_{index}"
                result.record(source, "mapped", "JSON_PATH_EXISTS", "已转换JSON路径存在性断言", [key])
            else:
                expected = convert_field(expected, rule["expr"], source, key, result)
            rules.append(
                {
                    "assertion_key": assertion_key,
                    "source": _SOURCES[rule["source"].lower()],
                    "expr": rule["expr"],
                    "op": rule["operation"],
                    "expected": expected,
                }
            )
        extracts = []
        for item in native.get("extract_variables") or []:
            if (item.get("expr") or "").startswith(PREFIX):
                step.setdefault("jmeter", {}).setdefault("regex", []).append(item)
                result.record(source, "mapped", "JMX_REGEX", "已转换首匹配正则及缺省值", [key])
            elif (item.get("expr") or "").startswith(JSON_PREFIX):
                step.setdefault("jmeter", {}).setdefault("json_rows", []).append(item)
                result.record(source, "mapped", "JMX_JSON_ROWS", "已转换JSON路径、匹配数量和缺省值", [key])
            elif VARIABLE_KEY.fullmatch(item["name"]):
                extracts.append(
                    {"name": item["name"], "source": _SOURCES[item["source"].lower()], "expr": item["expr"]}
                )
            else:
                result.record(source, "unsupported", "VARIABLE_NAME", "提取变量名超出草稿稳定键范围", [key])
        step.update(kind="http", extracts=extracts, assertions=rules)
        if req["method"] in _DRAFT_METHODS:
            step["request"] = req
        else:
            # 原生支持的部分方法无法写入草稿，保留待补步骤，避免改成其他方法或拒绝整份文件。
            step["skipped"] = True
            result.record(source, "unsupported", "JMX_HTTP_METHOD", "草稿暂不支持此请求方法，请补充请求后启用", [key])
    else:
        raise ToolError("INVALID_ARGUMENT", "导入失败, 预览含当前草稿尚未支持的步骤类型", source)
    result.record(source, "mapped", "JMX_NODE", "已转换来源节点", [key], script_key=prefix, step_key=key)
    return step
