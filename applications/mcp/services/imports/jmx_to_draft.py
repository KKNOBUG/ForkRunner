"""将已有JMX解析器的预览适配为可追溯的MCP草稿。"""

import re

from lxml import etree

from applications.mcp.errors import ToolError
from applications.mcp.schemas.step_schema import JMX_VARIABLE
from applications.mcp.services.drafts.rules import template_values
from applications.mcp.services.jmeter.csv_data import csv_inventory
from applications.mcp.services.jmeter.environment.sources import record_environment_sources, sampler_host_variable
from applications.mcp.services.jmeter.components import include_jmeter_node
from applications.mcp.services.jmeter.parser import parse_jmeter_document
from applications.mcp.services.jmeter.samplers.http import _settings
from applications.mcp.runtime.jdbc_mapping import read_mapping
from applications.mcp.services.jmeter.sources import DB_SETTING
from core.exceptions import ParameterException
from .jmx_steps import VARIABLE_KEY, convert_field, convert_step
from .result import Conversion


def _sampler_rules(root: etree._Element) -> tuple[dict[str, list[int]], set[str], dict[str, str]]:
    """按原生节点编号定位状态断言、调试采样器和主机变量。

    :param root: 已验证的计划
    :return: 状态码映射、调试节点集合和主机变量映射
    """
    refs = {}
    debug = set()
    host_variables = {}
    next_index = 0

    def visit(tree: etree._Element, inherited: bool, depth: int, defaults: dict[str, str]) -> None:
        """按原生预览的组件编号定位采样器属性。

        :param tree: 配对的组件与子树
        :param inherited: 祖先是否还有作用域内的响应断言
        :param depth: 从测试计划开始的层级
        :param defaults: 继承的HTTP默认值
        :return: 无
        """
        nonlocal next_index
        pairs = [
            (node, child)
            for node, child in zip(tree[::2], tree[1::2])
            if include_jmeter_node(node, depth)
        ]
        scoped = inherited or any(node.tag == "ResponseAssertion" for node, _ in pairs)
        defaults = defaults | _settings([node for node, _ in pairs if node.tag == "ConfigTestElement"])
        for node, child in pairs:
            next_index += 1
            ref = f"n{next_index}"
            if variable := sampler_host_variable(node, child, defaults):
                host_variables[ref] = variable
            if node.tag == "DebugSampler" and not len(child):
                debug.add(ref)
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
            visit(child, scoped, depth + 1, defaults)

    visit(root[0], False, 0, {})
    return refs, debug, host_variables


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
        if step["kind"] == "database":
            operation = step["jmeter"]["database_operates"][0]
            columns = set(read_mapping(operation["desc"])[2])
            for name in tuple(available):
                prefix, _, suffix = name.rpartition("_")
                if prefix in columns and (suffix == "#" or suffix.isdecimal()):
                    available.pop(name)
                    written.add(name)
            continue
        if step["kind"] == "python":
            # 脚本可能动态改写变量名，不能再把后续引用绑定到旧HTTP来源。
            written.update(available)
            available.clear()
            continue
        if step["kind"] == "wait":
            continue
        if step["kind"] == "tcp":
            # TCP响应由原生文本提取器写入变量池，后续同名引用不能再绑定到此前的HTTP来源。
            for rule in step["tcp"].get("extract_variables", []):
                available.pop(rule["name"], None)
                written.add(rule["name"])
            continue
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
                    "decision": "selected",
                    "value_type": "string",
                    "from": source,
                    "to": {"script_key": script_key, "step_key": key, "part": part, "path": path},
                }
                result.bindings.append(binding)
                result.record(
                    refs[key],
                    "mapped",
                    "JMX_TEXT_BINDING",
                    "保留原请求头或查询参数对上游提取变量的文本引用",
                    [source["step_key"], key],
                    binding_key=binding_key,
                    field_path=path,
                )
        for rule in step.get("jmeter", {}).get("json_rows", []):
            name = rule["name"]
            for key in list(available):
                if key in {name, name + "_matchNr"} or key.startswith(name + "_") and key[len(name) + 1:].isdigit():
                    available.pop(key)
                    written.add(key)
        for rule in step.get("jmeter", {}).get("regex", []):
            available.pop(rule["name"], None)
            written.add(rule["name"])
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


def _tcp_numbers(steps: list[dict]) -> set[int]:
    """标出TCP请求及仅因支持TCP才生成的控制器序号。

    :param steps: 当前层的原生步骤
    :return: 不占用历史HTTP编号的步骤序号
    """
    numbers = set()
    for step in steps:
        if step["step_type"] == "TCP请求":
            numbers.add(step["step_no"])
            continue
        children = step.get("children") or [
            child for branch in step.get("branch_items", []) for child in branch["branch_children"]
        ]
        if children:
            numbers.update(_tcp_numbers(children))
            if all(child["step_type"] == "等待控制" or child["step_no"] in numbers for child in children):
                numbers.add(step["step_no"])
    return numbers


def _step_keys(
    original: dict, source_nodes: list[dict], tcp_numbers: set[int], disabled_steps: set[str],
    prefix: str, refs_to_keys: dict[str, str],
) -> dict[int, dict]:
    """分配稳定步骤键并记录来源节点映射。

    :param original: 线程组预览
    :param source_nodes: 不含等待的节点
    :param tcp_numbers: TCP步骤编号
    :param disabled_steps: 停用节点
    :param prefix: 脚本键
    :param refs_to_keys: 各组共用的节点到步骤键索引
    :return: 按步骤编号索引的来源信息

    单次调用，仅用于主干解耦，无复用意图
    """
    # 插入停用子树时保留原有步骤键，避免补传附件时把用户修订合并到其他请求。
    refs = {}
    active_number = 0
    tcp_number = 0
    for number, ref in enumerate(source_nodes, 1):
        if "_py_" in ref["node_ref"] or "_db_" in ref["node_ref"]:
            key = f"{prefix}_{ref['node_ref']}"
        elif ref["step_no"] in tcp_numbers:
            tcp_number += 1
            key = f"{prefix}_tcp_{tcp_number}"
        elif ref["node_ref"] in disabled_steps:
            key = f"{prefix}_off_{number - tcp_number}"
        else:
            active_number += 1
            key = f"{prefix}_step_{active_number}"
        refs[ref["step_no"]] = {**ref, "step_key": key}
        refs_to_keys[ref["node_ref"]] = key
    for ref in original["node_refs"]:
        if ref["node_ref"].endswith("_wait"):
            key = refs_to_keys[ref["node_ref"].removesuffix("_wait")] + "_wait"
            refs[ref["step_no"]] = {**ref, "step_key": key}
            refs_to_keys[ref["node_ref"]] = key
    return refs


def _session_variables(
    original: dict, source_nodes: list[dict], host_variables: dict[str, str],
    references: set[str], prefix: str, result: Conversion,
) -> list[dict]:
    """筛选初始变量并登记需要补配的来源。

    :param original: 线程组预览
    :param source_nodes: 不含等待的节点
    :param host_variables: 主机变量
    :param references: 业务字段引用的名称
    :param prefix: 脚本键
    :param result: 转换清单
    :return: 排除连接凭据后的初始变量

    单次调用，仅用于主干解耦，无复用意图
    """
    source = {"tree_path": original["source_path"]}
    # 已在地址中展开的环境变量可含连字符，若业务字段仍引用则必须保留不兼容提示。
    consumed = {host_variables[ref["node_ref"]] for ref in source_nodes if ref["node_ref"] in host_variables}
    if any(not VARIABLE_KEY.fullmatch(name) for name in consumed):
        consumed.difference_update(
            name for text in template_values(original["steps"]) for name in re.findall(r"\$\{([^{}]+)\}", text)
        )
    variables = []
    db_settings = 0
    for var in original["case"].get("session_variables") or []:
        # 数据库连接由平台环境管理，不能把原连接、账号和密码带进业务变量池。
        if DB_SETTING.fullmatch(var["key"]):
            if var["key"] in references:
                result.record(source, "config_needed", "SECRET_INPUT", "业务字段引用了数据库连接配置，请单独补配", [prefix])
            db_settings += 1
            continue
        if JMX_VARIABLE.fullmatch(var["key"]):
            variables.append(
                {
                    **var,
                    "value": convert_field(
                        var["value"], "session_variables/" + var["key"], source, prefix, result
                    ),
                }
            )
        elif var["key"] in consumed:
            result.record(source, "mapped", "JMX_HOST_VARIABLE", "主机变量已展开为固定请求地址", [prefix])
        elif var["key"] in references:
            result.record(source, "unsupported", "VARIABLE_NAME", "初始变量名超出草稿稳定键范围", [prefix])
        else:
            result.record(source, "changed", "UNUSED_VARIABLE", "已略过无直接引用且名称不合规的初始变量", [prefix])
    if db_settings:
        result.record(source, "changed", "JMX_DB_SETTINGS_REMOVED", "已排除数据库连接参数和凭据", [prefix])
    return variables


def _attach_status_rules(
    result: Conversion, status_rules: dict[str, list[int]], refs_to_keys: dict[str, str],
) -> dict[str, dict]:
    """定位嵌套步骤并挂载状态码断言。

    :param result: 转换结果
    :param status_rules: 状态码断言
    :param refs_to_keys: 来源节点索引
    :return: 脚本步骤键到步骤的映射

    单次调用，仅用于主干解耦，无复用意图
    """
    steps_by_key = {}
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
    return steps_by_key


def _record_issues(
    issues: list[dict], csv_issues: set[int], debug: set[str], status_rules: dict[str, list[int]],
    refs_to_keys: dict[str, str], steps_by_key: dict[str, dict], result: Conversion,
) -> None:
    """合并同源问题并标记已转换的组件。

    :param issues: 原生转换诊断
    :param csv_issues: 已处理的附件诊断编号
    :param debug: 调试节点
    :param status_rules: 状态码断言
    :param refs_to_keys: 节点到步骤键索引
    :param steps_by_key: 草稿步骤索引
    :param result: 转换结果
    :return: 无

    单次调用，仅用于主干解耦，无复用意图
    """
    # 展开前后处理器后来源清单会增大。按请求合并缺失变量提示，保留每个变量名和阻断状态。
    missing: dict[str, list[str]] = {}
    for index, issue in enumerate(issues):
        if index not in csv_issues and issue["code"] == "VARIABLE_SOURCE_MISSING":
            missing.setdefault(issue["node_ref"], []).append(issue["message"])
    for index, issue in enumerate(issues):
        # 草稿阶段会按原用户权限匹配地址并生成具体问题。
        if index in csv_issues or issue["code"] in {"SAVE_CONFIG_REQUIRED", "RELATIVE_URL", "CASE_TAGS_REQUIRED"}:
            continue
        ref = issue["node_ref"]
        if issue["code"] == "VARIABLE_SOURCE_MISSING":
            messages = missing.pop(ref, [])
            if not messages:
                continue
            issue = {**issue, "message": " ".join(dict.fromkeys(messages))}
        location = {"tree_path": issue["source_path"], "node_ref": ref}
        if issue["code"] == "COMPONENT_UNSUPPORTED" and ref in debug:
            result.record(location, "changed", "DEBUG_SAMPLER_SKIPPED", "已略过仅用于查看变量的调试采样器", [])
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
        if issue["code"] == "JMX_AI_APPROVED":
            category = "mapped"
        if issue["code"] in {"THREAD_GROUP_DISABLED", "NODE_DISABLED"}:
            category = "changed"
        if issue["code"] == "CONTROL_REVIEW" and steps_by_key[refs_to_keys[ref]]["loop"].get("condition"):
            # 条件循环已编译为默认跳过的原生步骤，轮数与超时限制需在审阅时确认。
            category = "changed"
        result.record(
            {"tree_path": issue["source_path"], "node_ref": issue["node_ref"]},
            category,
            issue["code"],
            issue["message"],
            [refs_to_keys[key] for key in issue["affected_step_refs"] if key in refs_to_keys],
            **{k: issue[k] for k in ("assistance", "dependency_name", "dependency_file_id", "columns") if k in issue},
        )


def _assemble_scripts(
    preview: dict, result: Conversion, project: int, host_variables: dict[str, str], references: set[str],
) -> dict[str, str]:
    """组装各线程组并保留启用组和停用组的原有编号。

    :param preview: 转换预览
    :param result: 转换结果
    :param project: 应用主键
    :param host_variables: 主机变量
    :param references: 业务字段引用的名称
    :return: 来源节点到步骤键的映射

    单次调用，仅用于主干解耦，无复用意图
    """
    refs_to_keys = {}
    # 旧草稿只按启用组编号，停用组使用独立键，补传附件时才能对齐原脚本。
    disabled_refs = {
        ref for issue in preview["issues"] if issue["code"] == "THREAD_GROUP_DISABLED"
        for ref in issue["affected_step_refs"]
    }
    disabled_steps = {
        ref for issue in preview["issues"] if issue["code"] == "NODE_DISABLED"
        for ref in issue["affected_step_refs"]
    }
    active_index = 0
    original_index = 0
    for index, original in enumerate(preview["scripts"], 1):
        tcp_numbers = _tcp_numbers(original["steps"])
        # 等待步骤跟随请求键，插入定时器不改变原请求的编号。
        source_nodes = [ref for ref in original["node_refs"] if not ref["node_ref"].endswith("_wait")]
        prior = [ref for ref in source_nodes if ref["step_no"] not in tcp_numbers and "_py_" not in ref["node_ref"] and "_db_" not in ref["node_ref"]]
        if not prior and all("_py_" in ref["node_ref"] or "_db_" in ref["node_ref"] for ref in source_nodes):
            prior = source_nodes
        if prior:
            original_index += 1
        if not prior:
            prefix = f"jmx_{result.source_prefix}tcp_{index}"
        elif prior[0]["node_ref"] in disabled_refs or all(ref["node_ref"] in disabled_steps for ref in prior):
            prefix = f"jmx_{result.source_prefix}disabled_{original_index}"
        else:
            active_index += 1
            prefix = f"jmx_{result.source_prefix}{active_index}"
        refs = _step_keys(original, source_nodes, tcp_numbers, disabled_steps, prefix, refs_to_keys)
        initial = {var["key"]: var["value"] for var in original["case"]["session_variables"]}
        variables = _session_variables(original, source_nodes, host_variables, references, prefix, result)
        result.scripts.append(
            {
                "script_key": prefix,
                "name": original["case"]["case_name"],
                "project_id": project,
                "case_attr": "正案例",
                "session_variables": variables,
                "steps": [convert_step(x, refs, prefix, result, initial) for x in original["steps"]],
            }
        )
        locations = {
            ref["step_key"]: {"tree_path": ref["source_path"], "node_ref": ref["node_ref"]}
            for ref in refs.values()
        }
        _reference_bindings(prefix, result.scripts[-1]["steps"], {}, locations, result)
        record_environment_sources(result, result.scripts[-1], initial, locations, host_variables)
    return refs_to_keys


def convert_jmeter(
    content: bytes, project: int, files: dict[str, tuple[str, bytes]], result: Conversion,
    *, enabled_only: bool = False, assistance: dict[str, dict] | None = None, csv_special_values: bool = False,
) -> None:
    """复用平台JMX转换并生成来源清单。

    :param content: 主文件内容
    :param project: 所属应用
    :param files: 上传附件
    :param result: 转换结果
    :param assistance: 已核验来源的Agent候选
    :param csv_special_values: 按平台规则解释CSV特殊值
    :param enabled_only: 仅导入启用的线程组和组件
    :return: 无
    :raises ToolError: 文件无效
    """
    try:
        preview, root = parse_jmeter_document(content, project, [], None, enabled_only=enabled_only,
                                              assistance=assistance, snapshot_files=files)
    except ParameterException as error:
        raise ToolError("INVALID_ARGUMENT", error.message) from None
    if assistance:
        matched = {i["node_ref"] for i in preview["issues"] if i["code"] in {
            "JMX_AI_REVIEW", "JMX_AI_APPROVED", "JMX_AI_INVALID",
        }}
        if matched != set(assistance):
            raise ToolError("INVALID_ARGUMENT", "导入失败, 候选与当前文件的待处理脚本不匹配")
    if enabled_only and preview["summary"]["disabled_nodes"]:
        result.record({}, "mapped", "DISABLED_EXCLUDED", "已按导入选项排除停用节点及其子树", [])
    status_rules, debug, host_variables = _sampler_rules(root)
    # JDBC池名只参与原查询定位，不能当作HTTP或Python仍在消费的运行变量。
    references = {
        name for tree in root.iter("hashTree") for node in tree[::2]
        if node.tag not in {"JDBCDataSource", "JDBCSampler", "JDBCPreProcessor", "JDBCPostProcessor"}
        for text in node.itertext() for name in re.findall(r"\$\{([^{}]+)\}", text)
    }
    refs_to_keys = _assemble_scripts(preview, result, project, host_variables, references)
    steps_by_key = _attach_status_rules(result, status_rules, refs_to_keys)
    csv_issues = csv_inventory(root, files, result, preview["issues"], csv_special_values)
    _record_issues(preview["issues"], csv_issues, debug, status_rules, refs_to_keys, steps_by_key, result)
