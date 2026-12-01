"""将已有JMX解析器的预览适配为可追溯的MCP草稿。"""

import re
from typing import Any
from urllib.parse import urlsplit

from lxml import etree

from applications.autotest.services.autotest_jmeter_import import import_jmeter_preview
from core.exceptions import ParameterException
from .errors import ToolError
from .import_result import Conversion, sensitive_name
from .import_csv import csv_inventory


_SOURCES = {
    "response json": "response_json",
    "response headers": "response_headers",
    "request json": "request_json",
    "request headers": "request_headers",
}
_FORM = "x-www-form-urlencoded"
_KEY = re.compile(r"[a-zA-Z][A-Za-z_0-9]{0,63}\Z")
_CALL = re.compile(
    r"\$\{(generate_(?:uuid|datetime_milliseconds|datetime|random_int|random_string|epoch_milliseconds))\("
)
_RAW_SECRET = re.compile(
    r"""(?:["'\s<]|^)(?:password|passwd|authorization|cookie|(?:access[_-]?)?token|api[_-]?key|secret)["'\s]*(?:[:=>])""",
    re.I,
)


def _field(value: Any, field: str, source: dict, key: str, result: Conversion) -> Any:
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
                rule_version="jmeter-native-1",
                evaluation={"when": "case_start" if field.startswith("session_variables/") else "field_read"},
                result_type="string",
            )
    return value


def _step(native: dict, refs: dict, prefix: str, result: Conversion) -> dict:
    """把一个原生节点转成递归步骤定义。

    :param native: 原生节点
    :param refs: 步骤序号与来源对应表
    :param prefix: 脚本稳定键
    :param result: 转换清单
    :return: 步骤定义
    """
    number = native["step_no"]
    ref = refs[number]
    source = {"tree_path": ref["source_path"], "node_ref": ref["node_ref"]}
    key = f"{prefix}_step_{number}"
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
        step.update(
            kind="loop",
            loop={dest: native[src] for dest, src in mapped.items() if native.get(src) is not None},
            children=[_step(item, refs, prefix, result) for item in native.get("children", [])],
        )
    elif kind == "条件分支":
        branches = []
        for i, branch in enumerate(native.get("branch_items", []), 1):
            branches.append(
                {
                    "branch_key": f"branch_{i}",
                    "type": branch["branch_type"],
                    "condition": branch.get("branch_conditions"),
                    "steps": [_step(item, refs, prefix, result) for item in branch.get("branch_children", [])],
                }
            )
        step.update(kind="if", branches=branches)
    elif kind == "HTTP请求":
        url = native.get("request_url") or "/"
        try:
            parts = urlsplit(url)
            if parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError
        except ValueError:
            url = "/"
            result.record(
                source,
                "config_needed",
                "URL_CONFIGURATION",
                "需去除内嵌凭证或拆分查询参数后核对目标地址",
                [key],
            )
        req = {"method": native.get("request_method", "GET"), "url": url, "body_kind": "none"}
        for name, target in (("request_header", "headers"), ("request_params", "query")):
            req[target] = {
                row["key"]: _field(row["value"], target + "/" + row["key"], source, key, result)
                for row in native.get(name) or []
            }
        if native.get("request_args_type") == _FORM:
            req.update(
                body_kind="form_urlencoded",
                body=[
                    {
                        "key": row["key"],
                        "value": _field(row["value"], "form/" + row["key"], source, key, result),
                    }
                    for row in native.get("request_form_urlencoded") or []
                ],
            )
        elif native.get("request_text") is not None:
            req.update(body_kind="text", body=_field(native["request_text"], "body", source, key, result))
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
            rules.append(
                {
                    "assertion_key": f"rule_{index}",
                    "source": _SOURCES[rule["source"].lower()],
                    "expr": rule["expr"],
                    "op": rule["operation"],
                    "expected": _field(rule["except_value"], rule["expr"], source, key, result),
                }
            )
        extracts = []
        for item in native.get("extract_variables") or []:
            if _KEY.fullmatch(item["name"]):
                extracts.append(
                    {"name": item["name"], "source": _SOURCES[item["source"].lower()], "expr": item["expr"]}
                )
            else:
                result.record(source, "unsupported", "VARIABLE_NAME", "提取变量名超出草稿稳定键范围", [key])
        step.update(kind="http", request=req, extracts=extracts, assertions=rules)
    else:
        raise ToolError("INVALID_ARGUMENT", "导入失败, 预览含当前草稿尚未支持的步骤类型", source)
    result.record(source, "mapped", "JMX_NODE", "已转换启用的来源节点", [key], script_key=prefix, step_key=key)
    return step


def _literal_status_rules(root: etree._Element) -> dict[str, list[int]]:
    """定位直接挂在采样器下且可逐条保持语义的状态等值断言。

    :param root: 已验证的计划
    :return: 原生采样器节点标识与等值状态码
    """
    refs = {}
    next_index = 0

    def visit(tree: etree._Element, inherited: bool) -> None:
        """按原生解析器的启用顺序定位状态断言。

        :param tree: 配对的组件与子树
        :param inherited: 祖先是否还有作用域内的响应断言
        :return: 无
        """
        nonlocal next_index
        pairs = [
            (node, child)
            for node, child in zip(tree[::2], tree[1::2])
            if node.get("enabled", "true").lower() != "false"
        ]
        scoped = inherited or any(node.tag == "ResponseAssertion" for node, _ in pairs)
        for node, child in pairs:
            next_index += 1
            ref = f"n{next_index}"
            if node.tag == "HTTPSamplerProxy" and not scoped:
                statuses = []
                for rule in child[::2]:
                    if rule.get("enabled", "true").lower() == "false" or rule.tag != "ResponseAssertion":
                        continue
                    props = {p.get("name"): p.text or "" for p in rule}
                    values = rule.xpath("./collectionProp[@name='Asserion.test_strings']/stringProp/text()")
                    if (
                        props.get("Assertion.test_field") != "Assertion.response_code"
                        or props.get("Assertion.test_type") != "8"
                        or props.get("Assertion.assume_success", "false") != "false"
                        or props.get("Sample.scope", "parent") not in {"", "parent"}
                        or len(values) != 1
                        or not re.fullmatch(r"[1-5][0-9]{2}", values[0])
                    ):
                        break
                    statuses.append(int(values[0]))
                else:
                    if statuses:
                        refs[ref] = statuses
            visit(child, scoped)

    visit(root[0], False)
    return refs


def _reference_bindings(
    script_key: str,
    steps: list[dict],
    available: dict,
    refs: dict,
    result: Conversion,
) -> set[str]:
    """在可达的控制作用域中登记直接引用提取变量的字段。

    :param script_key: 来源脚本键
    :param steps: 当前顺序执行的步骤
    :param available: 已知到达当前位置的变量生产者
    :param refs: 草稿步骤与来源节点的映射
    :param result: 转换清单
    :return: 当前范围可能写入的变量名
    """
    written = set()
    for step in steps:
        if step.get("skipped"):
            continue
        key = step["step_key"]
        if step["kind"] != "http":
            children = (
                [step["children"]]
                if step["kind"] == "loop"
                else [branch["steps"] for branch in step["branches"]]
            )
            child_writes = set()
            for branch in children:
                child_writes.update(_reference_bindings(script_key, branch, available.copy(), refs, result))
            # 分支可能不执行、循环可能执行零次，容器后不能确认同名变量的生产者。
            for name in child_writes:
                available.pop(name, None)
            written.update(child_writes)
            continue
        request = step["request"]
        for channel, part in (("query", "query"), ("headers", "header")):
            for path, value in request.get(channel, {}).items():
                reference = re.fullmatch(r"\$\{([a-zA-Z][A-Za-z_0-9]{0,63})\}", value)
                if not reference or reference[1] not in available:
                    continue
                source = available[reference[1]]
                binding_key = f"{key}_b{len(result.bindings) + 1}"
                binding = {
                    "binding_key": binding_key,
                    "origin": "source",
                    "decision": "proposed",
                    "value_type": "string",
                    "from": source,
                    "to": {"script_key": script_key, "step_key": key, "part": part, "path": path},
                }
                result.bindings.append(binding)
                result.record(
                    refs[key],
                    "config_needed",
                    "OUTPUT_TYPE_REQUIRED",
                    "已定位前序提取变量，请确认传入请求的标量类型",
                    [source["step_key"], key],
                    binding_key=binding_key,
                    field_path=path,
                )
        for extract in step.get("extracts", []):
            name = extract["name"]
            available[name] = {
                "script_key": script_key,
                "step_key": key,
                "source": extract["source"],
                "expr": extract["expr"],
            }
            written.add(name)
    return written


def convert_jmeter(
    content: bytes, project: int, files: dict[str, tuple[str, bytes]], result: Conversion
) -> None:
    """复用平台JMX转换并生成来源清单。

    :param content: 主文件内容
    :param project: 所属应用
    :param files: 上传附件
    :param result: 转换结果
    :return: 无
    :raises ToolError: 文件无效
    """
    try:
        preview = import_jmeter_preview(content, project, [], None)
    except ParameterException as error:
        raise ToolError("INVALID_ARGUMENT", error.message) from None
    root = etree.fromstring(
        content,
        etree.XMLParser(
            resolve_entities=False,
            load_dtd=False,
            no_network=True,
            huge_tree=False,
            remove_comments=True,
            remove_pis=True,
        ),
    )
    status_rules = _literal_status_rules(root)
    refs_to_keys = {}
    steps_by_key = {}
    for index, original in enumerate(preview["scripts"], 1):
        prefix = f"jmx_{result.source_prefix}{index}"
        refs = {ref["step_no"]: ref for ref in original["node_refs"]}
        refs_to_keys.update({r["node_ref"]: f"{prefix}_step_{n}" for n, r in refs.items()})
        source = {"tree_path": original["source_path"]}
        variables = []
        for var in original["case"].get("session_variables") or []:
            if _KEY.fullmatch(var["key"]):
                variables.append(
                    {
                        **var,
                        "value": _field(
                            var["value"], "session_variables/" + var["key"], source, prefix, result
                        ),
                    }
                )
            else:
                result.record(source, "unsupported", "VARIABLE_NAME", "初始变量名超出草稿稳定键范围", [prefix])
        result.scripts.append(
            {
                "script_key": prefix,
                "name": original["case"]["case_name"],
                "project_id": project,
                "case_attr": "正案例",
                "session_variables": variables,
                "steps": [_step(x, refs, prefix, result) for x in original["steps"]],
            }
        )
        locations = {
            f"{prefix}_step_{n}": {"tree_path": ref["source_path"], "node_ref": ref["node_ref"]}
            for n, ref in refs.items()
        }
        _reference_bindings(prefix, result.scripts[-1]["steps"], {}, locations, result)
    pending = [step for script in result.scripts for step in script["steps"]]
    while pending:
        step = pending.pop()
        steps_by_key[step["step_key"]] = step
        pending.extend(step.get("children", []))
        for branch in step.get("branches", []):
            pending.extend(branch["steps"])
    for node_ref, values in status_rules.items():
        key = refs_to_keys.get(node_ref)
        if key in steps_by_key:
            for i, expected in enumerate(values, 1):
                steps_by_key[key]["assertions"].append(
                    {
                        "assertion_key": f"http_code_{i}",
                        "source": "response_status",
                        "expr": "$",
                        "op": "等于",
                        "expected": expected,
                    }
                )
    csv_issues = csv_inventory(root, files, result, preview["issues"])
    for index, issue in enumerate(preview["issues"]):
        if index in csv_issues:
            continue
        if (
            issue["code"] == "HTTP_SCOPE_UNSUPPORTED"
            and "ResponseAssertion" in issue["message"]
            and issue["node_ref"] in status_rules
        ):
            result.record(
                {"tree_path": issue["source_path"], "node_ref": issue["node_ref"]},
                "mapped",
                "JMX_STATUS_ASSERT",
                "已转换显式的HTTP状态码等值断言",
                [refs_to_keys[issue["node_ref"]]],
            )
            continue
        category = "unsupported" if issue["must_skip"] or "UNSUPPORTED" in issue["code"] else "changed"
        if issue["code"] in {"SAVE_CONFIG_REQUIRED", "CASE_TAGS_REQUIRED", "RELATIVE_URL"}:
            category = "config_needed"
        result.record(
            {"tree_path": issue["source_path"], "node_ref": issue["node_ref"]},
            category,
            issue["code"],
            issue["message"],
            [refs_to_keys[key] for key in issue["affected_step_refs"] if key in refs_to_keys],
        )
