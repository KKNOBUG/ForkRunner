"""把通过检查的业务脚本编译为原生用例及步骤树。"""

from copy import deepcopy

from .runtime import SOURCE_PREFIX
from .runtime.execution import CLEANUP_CODE, CLEANUP_DESC
from .draft_rules import (
    COMPARISONS,
    check_rule,
    digest,
    issue,
    safe_template,
    step_entries,
    target_slot,
    template_values,
    value_type,
)
from .errors import ToolError
from .draft_generated import generated_issues, materialize
from .draft_scenarios import scenario_issues
from .draft_matrix import compile_matrices, attach_expectation_markers
from .draft_schema import DRAFT_STEP_LIMIT, JMX_EXPANDED_LIMIT, TCP_NATIVE_FIELDS

LOOPS = {"count": "次数循环", "list": "列表循环", "dict": "字典循环", "condition": "条件循环"}
ON_ERROR = {"break": "中断循环", "continue": "继续下一次循环", "stop": "停止整个用例执行"}


def tcp_issues(step: dict) -> list[dict]:
    """检查TCP步骤的环境绑定和原生报文是否可供发布。

    :param step: 草稿步骤
    :return: 阻止发布的问题清单

    单次调用，仅用于主干解耦，无复用意图
    """
    key = step["step_key"]
    request = step.get("tcp") or {}
    issues = []
    if not step.get("project_id") or not step.get("env_ref"):
        issues.append(issue("REQUEST_INCOMPLETE", "请补齐TCP请求的目标应用及运行环境", key))
    if request.get("request_body") is None and not request.get("request_text"):
        issues.append(issue("BODY_TYPE", "请补齐TCP请求报文", key))
    names = [row["name"] for row in request.get("extract_variables", [])]
    if len(names) != len(set(names)):
        issues.append(issue("DUPLICATE_RULE", "TCP提取变量名称重复", key))
    # 观察规则会在草稿校验后追加HTTP字段，不能在编译TCP步骤时静默丢弃。
    if step.get("extracts") or step.get("assertions"):
        issues.append(issue("UNSUPPORTED_RULE", "TCP请求仅支持从响应文本提取XML元素内容", key))
    return issues


def check_step(step: dict, *, jmeter: bool = False) -> list[dict]:
    """检查独立节点的保存条件。

    :param step: 草稿步骤
    :param jmeter: 是否为受控导入脚本
    :return: 诊断列表
    """
    key, kind = step["step_key"], step["kind"]
    errors = []
    if kind == "database":
        if not jmeter or not step.get("env_ref") or not step["jmeter"]["database_operates"][0].get("config_mode"):
            errors.append(issue("DATABASE_REQUIRED", "请先匹配数据库环境配置", key))
        return errors
    if kind in {"http", "public_api_ref"}:
        if not step.get("asset_case_id"):
            errors.append(issue("ASSET_REQUIRED", "请选择已注册的公共HTTP接口", key))
        if kind == "public_api_ref" and not step.get("env_ref"):
            errors.append(issue("REQUEST_INCOMPLETE", "请选择引用接口的运行环境", key))
        if kind == "http":
            request = step.get("request") or {}
            body = request.get("body")
            body_kind = request.get("body_kind", "none")
            if not request or not step.get("env_ref"):
                errors.append(issue("REQUEST_INCOMPLETE", "请补齐请求及运行环境", key))
            if (
                body_kind == "json"
                and not isinstance(body, dict)
                or body_kind in {"text", "xml"}
                and not isinstance(body, str)
                or body_kind == "none"
                and body is not None
            ):
                errors.append(issue("BODY_TYPE", "请求正文与声明类型不一致", key))
            if body_kind == "form_urlencoded" and (
                not isinstance(body, list)
                or any(
                    not isinstance(p, dict) or set(p) != {"key", "value"} or not isinstance(p["key"], str)
                    for p in body
                )
            ):
                errors.append(issue("BODY_TYPE", "表单正文应包含有序的键值项", key))
        for rule in step.get("assertions", []) + step.get("extracts", []):
            errors.extend(check_rule(rule, key))
        for field, ident in (("assertions", "assertion_key"), ("extracts", "name")):
            values = [r[ident] for r in step.get(field, [])]
            if len(values) != len(set(values)):
                errors.append(issue("DUPLICATE_RULE", "步骤规则名称重复", key))
    elif kind == "tcp":
        errors.extend(tcp_issues(step))
    elif kind == "wait" and step.get("seconds") is None:
        errors.append(issue("WAIT_REQUIRED", "请填写等待秒数", key))
    elif kind == "if":
        arms = step.get("branches", [])
        types = [b["type"] for b in arms]
        if (
            not types
            or types[0] != "if"
            or types.count("if") != 1
            or "else" in types[:-1]
            or len(set(b["branch_key"] for b in arms)) != len(arms)
        ):
            errors.append(issue("INVALID_BRANCH", "请按 if、elif、else 顺序填写唯一分支", key))
        if any(
            (a["type"] != "else") != bool(a.get("condition"))
            or (a.get("condition") and a["condition"]["condition_compare"] not in COMPARISONS)
            for a in arms
        ):
            errors.append(issue("INVALID_BRANCH_CONDITION", "分支判断条件不完整", key))
    elif kind == "loop":
        loop = step.get("loop") or {}
        mode = LOOPS.get(loop.get("mode"), loop.get("mode"))
        if (
            not step.get("children")
            or mode == "次数循环"
            and not (type(loop.get("count")) is int and 1 <= loop["count"] <= 100)
            or mode in ("列表循环", "字典循环")
            and not loop.get("iterable")
            or mode == "条件循环"
            and (not loop.get("condition") or not loop.get("timeout"))
            or not mode
        ):
            errors.append(issue("INVALID_LOOP", "循环参数、终止条件或子步骤不完整", key))
    if any(
        not safe_template(text, jmeter=jmeter)
        for text in template_values({k: v for k, v in step.items() if k not in {"children", "branches"}})
    ):
        errors.append(issue("UNSUPPORTED_EXPRESSION", "请求包含无法映射的运行表达式", key))
    if any(
        not safe_template(text, jmeter=jmeter)
        for arm in step.get("branches", [])
        for text in template_values(arm.get("condition"))
    ):
        errors.append(issue("UNSUPPORTED_EXPRESSION", "分支条件包含无法映射的运行表达式", key))
    return errors


def binding_issues(draft: dict, entries: list[tuple]) -> list[dict]:
    """检查选中的依赖是否可达且可按原类型写入目标。

    :param draft: 草稿快照
    :param entries: 顺序步骤及控制作用域
    :return: 依赖诊断
    """
    lookup = {step["step_key"]: (i, script, step, scope) for i, (script, step, scope) in enumerate(entries)}
    inputs = {v["input_key"]: v for v in draft.get("inputs", [])}
    seen, issues = set(), []
    for binding in draft.get("bindings", []):
        if binding.get("decision") == "proposed":
            issues.append(issue("BINDING_UNRESOLVED", "请确认依赖的字段、类型及来源", binding["binding_key"]))
        if binding.get("decision", "selected") != "selected":
            continue
        src, dest, key = binding["from"], binding["to"], binding["binding_key"]
        target = lookup.get(dest["step_key"])
        if not target or target[1]["script_key"] != dest["script_key"]:
            issues.append(issue("TARGET_MISSING", "消费步骤不存在", key))
            continue
        try:
            target_slot(target[2].get("request") or {}, dest)
        except ValueError as exc:
            issues.append(issue("TARGET_MISSING", str(exc), key))
        identity = (
            dest["step_key"],
            dest["part"],
            dest["path"].lower() if dest["part"] == "header" else dest["path"],
        )
        if identity in seen:
            issues.append(issue("DUPLICATE_TARGET", "同一目标只能选择一个来源", key))
        seen.add(identity)
        if dest["part"] == "body" and (target[2].get("request") or {}).get("body_kind") != "json":
            issues.append(issue("UNSUPPORTED_TYPED_BINDING", "正文依赖仅支持 JSON 请求", key))
        if dest["part"] != "body" and binding["value_type"] not in {"string", "integer", "number", "boolean"}:
            issues.append(issue("UNSUPPORTED_TYPED_BINDING", "请求头和查询只支持标量参数", key))
        if "input_key" in src:
            declared = inputs.get(src["input_key"])
            if (
                not declared
                or declared["value_type"] != binding["value_type"]
                or "default" in declared
                and value_type(declared["default"]) != declared["value_type"]
                or draft["mode"] != "chain"
                and "default" not in declared
            ):
                issues.append(issue("INPUT_REQUIRED", "输入的声明、默认值和消费类型须一致", key))
            continue
        producer = lookup.get(src.get("step_key"))
        if (
            not producer
            or producer[1]["script_key"] != src["script_key"]
            or producer[0] >= target[0]
            or producer[2].get("skipped")
            or target[3][: len(producer[3])] != producer[3]
        ):
            issues.append(issue("SOURCE_UNREACHABLE", "来源步骤无法保证先于消费步骤产值", key))
        elif producer[2]["kind"] == "tcp":
            issues.append(issue("UNSUPPORTED_TYPED_BINDING", "TCP响应请使用文本提取变量传值", key))
        elif producer[1] is not target[1] and draft["mode"] != "chain":
            issues.append(issue("CHAIN_REQUIRED", "跨脚本变量须采用串联模式", key))
        issues.extend(check_rule(src, key))
    return issues


def evaluate(draft: dict) -> list[dict]:
    """检查草稿能否形成原生发布物。

    :param draft: 草稿快照
    :return: 需解决的发布诊断
    """
    scripts, issues = draft["scripts"], []
    defaults = draft.get("publication_defaults", {})
    entries = list(step_entries(scripts))
    generated = {
        s["step_key"] for source in draft.get("import_sources", {}).values() if source.get("format") == "jmeter"
        for _, s, _ in step_entries(source.get("scripts", [])) if s["kind"] in {"python", "database"} and s.get("jmeter")
    }
    expanded = sum(s["step_key"] in generated and s["kind"] in {"python", "database"} for _, s, _ in entries)
    if (len(entries) > JMX_EXPANDED_LIMIT or len(entries) - expanded > DRAFT_STEP_LIMIT
            or any(len(scope) > 16 for _, _, scope in entries)):
        raise ToolError("INVALID_ARGUMENT", "步骤总数或嵌套深度超过允许范围")
    for values in (
        [s["script_key"] for s in scripts],
        [s["step_key"] for _, s, _ in entries],
        [b["binding_key"] for b in draft.get("bindings", [])],
        [i["input_key"] for i in draft.get("inputs", [])],
        [sc["scene_key"] for sc in draft.get("scenarios", [])],
    ):
        if len(values) != len(set(values)):
            raise ToolError("INVALID_ARGUMENT", "草稿包含重复稳定键")
    if (draft["mode"] == "single" and len(scripts) != 1) or (draft["mode"] == "chain" and len(scripts) < 2):
        issues.append(issue("MODE_COUNT", "脚本数量与所选模式不符"))
    input_types = {i["input_key"]: i["value_type"] for i in draft.get("inputs", [])}
    for scene in draft.get("scenarios", []):
        issues.extend(scenario_issues(draft, scene))
        if any(input_types.get(k) != value_type(v) for k, v in scene.get("inputs", {}).items()):
            issues.append(issue("INPUT_TYPE", "场景输入与脚本声明类型不符", scene["scene_key"]))
    for script in scripts:
        issues.extend(generated_issues(script))
        has_tag = script.get("tag_ids") or script["script_key"] in defaults.get("tags", {})
        if not has_tag or not script.get("case_attr") or not script.get("steps"):
            issues.append(issue("CASE_INCOMPLETE", "请补齐案例类型、标签和步骤", script["script_key"]))
        if any(not safe_template(text) for text in template_values(script.get("session_variables", []))):
            issues.append(
                issue("UNSUPPORTED_EXPRESSION", "初始变量包含未支持的运行表达式", script["script_key"])
            )
    deferred = {}
    if draft.get("jmeter_environments"):
        from .jmeter_environment import pending_jmeter_fields

        deferred = pending_jmeter_fields(draft)
    jmeter_keys = {script["script_key"] for source in draft.get("import_sources", {}).values()
                   if source.get("format") == "jmeter" for script in source.get("scripts", [])}
    for script, step, _ in entries:
        planned = step["step_key"] in defaults.get("public_apis", {})
        checks = check_step(step, jmeter=script["script_key"] in jmeter_keys)
        issues.extend(i for i in checks if (i["code"] != "ASSET_REQUIRED" or not planned)
                      and i["code"] not in deferred.get(step["step_key"], ()))
    issues.extend(binding_issues(draft, entries))
    issues.extend(compile_matrices(draft)[1])
    return issues


def native_rules(step: dict) -> dict:
    """转换步骤提取及断言字段。

    :param step: 草稿步骤
    :return: 原生提取与断言数组
    """
    extracts = []
    for rule in step.get("extracts", []):
        item = {
            "name": rule["name"], "source": rule["source"].replace("_", " "),
            "scope": rule.get("scope", "SOME"), "expr": rule["expr"],
        }
        if rule.get("match") == "index" and item["scope"] == "SOME":
            if rule["source"].endswith("_xml"):
                item["index"] = rule["index"]
            else:
                item["expr"] += f"[{rule['index']}]"
        extracts.append(item)
    assertions = [
        {
            "name": a["assertion_key"],
            "source": a["source"].replace("_", " "),
            "expr": a["expr"],
            "operation": a["op"],
            "except_value": a.get("expected"),
        }
        for a in step.get("assertions", [])
    ]
    return {
        "extract_variables": extracts + step.get("_exports", []),
        "assert_validators": assertions,
        "defined_variables": step.get("_defined", []),
    }


def resolve_asset(step: dict, asset: dict) -> None:
    """核对草稿目标和已注册公共接口的执行身份。

    :param step: 草稿步骤
    :param asset: 平台公共接口唯一请求步骤
    :return: 无返回值
    :raises ToolError: 目标与公共接口不匹配
    """
    if asset.get("step_type") != "HTTP请求" or asset.get("case", {}).get("case_type") != "公共接口":
        raise ToolError("VALIDATION_FAILED", "所选资产必须为已注册的公共HTTP接口")
    if step["kind"] == "public_api_ref" and step["env_ref"]["config_mode"] != asset.get("request_config_mode"):
        raise ToolError("ASSET_MISMATCH", "引用接口与所选环境配置不一致", {"step_key": step["step_key"]})
    if step["kind"] == "http":
        req, env = step["request"], step["env_ref"]
        if (
            req["url"] != asset.get("request_url")
            or req["method"] != asset.get("request_method")
            or env["config_mode"] != asset.get("request_config_mode")
            or step.get("project_id", asset.get("request_project_id")) != asset.get("request_project_id")
        ):
            raise ToolError(
                "ASSET_MISMATCH",
                "草稿请求方法、路径、应用或配置与公共接口不一致",
                {"step_key": step["step_key"]},
            )


def compile_step(step: dict, assets: dict[int, dict], numbers: dict[str, int]) -> dict:
    """编译一个通过校验的原生节点。

    :param step: 草稿步骤
    :param assets: 已授权的公共接口快照
    :param numbers: 全用例内的稳定键编号
    :return: 原生步骤树节点
    """
    kind = step["kind"]
    names = {
        "http": "HTTP请求",
        "tcp": "TCP请求",
        "public_api_ref": "引用接口",
        "wait": "等待控制",
        "python": "代码请求(Python)",
        "database": "数据库请求",
        "if": "条件分支",
        "loop": "循环结构",
    }
    node = {
        "step_name": step["name"],
        "step_no": numbers[step["step_key"]],
        "step_type": names[kind],
        "step_is_skipped": step.get("skipped", False),
    }
    if kind in {"http", "public_api_ref"}:
        asset = assets[step["asset_case_id"]]
        resolve_asset(step, asset)
        node.update(native_rules(step))
        if step.get("jmeter"):
            node["extract_variables"].extend(deepcopy(step["jmeter"].get("regex", [])))
            node["extract_variables"].extend(deepcopy(step["jmeter"].get("json_rows", [])))
        if kind == "public_api_ref":
            node["quote_case_id"] = step["asset_case_id"]
        else:
            req = step["request"]
            node.update(
                request_url=asset["request_url"],
                request_method=asset["request_method"],
                request_project_id=asset["request_project_id"],
                request_config_mode=asset["request_config_mode"],
                request_args_type={
                    "text": "raw",
                    "xml": "xml",
                    "json": "json",
                    "none": "none",
                    "form_urlencoded": "x-www-form-urlencoded",
                }[req.get("body_kind", "none")],
            )
            for name, dest in (("headers", "request_header"), ("query", "request_params")):
                node[dest] = [{"key": k, "value": v} for k, v in req.get(name, {}).items()]
            field = {
                "json": "request_body",
                "text": "request_text",
                "xml": "request_text",
                "form_urlencoded": "request_form_urlencoded",
            }.get(req.get("body_kind"))
            if field:
                node[field] = req["body"]
    elif kind == "tcp":
        node.update(
            request_project_id=step["project_id"],
            request_config_mode=step["env_ref"]["config_mode"],
            **{field: value for field, value in step["tcp"].items() if field in TCP_NATIVE_FIELDS},
        )
        if step.get("jmeter"):
            node["assert_validators"] = deepcopy(step["jmeter"]["assert_validators"])
        for rule in node.get("extract_variables", []):
            rule.setdefault("scope", "SOME")
    elif kind in {"python", "database"}:
        node.update(deepcopy(step["jmeter"]))
        if kind == "database":
            node["step_desc"] = SOURCE_PREFIX + "JDBC"
        elif node["code"] == CLEANUP_CODE:
            node["step_desc"] = CLEANUP_DESC
    elif kind == "wait":
        node["wait"] = step["seconds"]
    elif kind == "loop":
        loop = step["loop"]
        node.update(
            loop_mode=LOOPS.get(loop["mode"], loop["mode"]),
            loop_on_error=ON_ERROR.get(loop.get("on_error", "stop"), loop.get("on_error")),
        )
        for name, dest in (
            ("count", "maximums"),
            ("iterable", "iterable"),
            ("condition", "conditions"),
            ("interval", "interval"),
            ("timeout", "timeout"),
            ("index_var", "index"),
            ("key_var", "key"),
            ("value_var", "value"),
        ):
            if name in loop:
                node["loop_" + dest] = loop[name]
        node["children"] = [compile_step(child, assets, numbers) for child in step["children"]]
    elif kind == "if":
        node["branch_items"] = [
            {
                "branch_type": b["type"],
                "branch_conditions": b.get("condition"),
                "branch_children": [compile_step(child, assets, numbers) for child in b.get("steps", [])],
            }
            for b in step["branches"]
        ]
    return node


def binding_name(binding: dict, scripts: list[dict]) -> str:
    """查找同一来源的原生提取名。

    :param binding: 已选择的依赖
    :param scripts: 原始脚本
    :return: 运行时的变量名
    """
    src = binding["from"]
    if "input_key" in src:
        return src["input_key"]
    producer = next(s for _, s, _ in step_entries(scripts) if s["step_key"] == src["step_key"])
    rule = {k: v for k, v in src.items() if k not in {"step_key", "script_key"}}
    existing = next(
        (
            r
            for r in producer.get("extracts", [])
            if all(r.get(k, "one" if k == "match" else None) == v for k, v in rule.items())
        ),
        None,
    )
    signature = {**src, "match": src.get("match", "one")}
    return existing["name"] if existing else "mcp_" + digest(signature)[:24]


def binding_placeholder(name: str, target: dict, value_type: str) -> str:
    """生成原生变量引用或保型的JSON叶子。

    :param name: 变量名称
    :param target: 请求写入位置
    :param value_type: 来源类型
    :return: 原生表达式
    """
    expression = (
        f"mcp_json_{value_type}({name})" if target["part"] == "body" and value_type != "string" else name
    )
    return "$" + "{" + expression + "}"


def compile_draft(draft: dict, assets: dict[int, dict]) -> list[dict]:
    """将草稿编译为带稳定键对应表的原生用例与步骤。

    :param draft: 草稿快照
    :param assets: 授权访问的公共接口请求
    :return: 多份原生用例及其步骤编号映射
    """
    scripts = deepcopy(draft["scripts"])
    for script in scripts:
        materialize(script)
    entries = {step["step_key"]: step for _, step, _ in step_entries(scripts)}
    for binding in draft.get("bindings", []):
        if binding.get("decision", "selected") != "selected":
            continue
        src, target = binding["from"], binding["to"]
        name = binding_name(binding, scripts)
        if "input_key" not in src:
            producer = entries[src["step_key"]]
            rule = {k: v for k, v in src.items() if k not in {"step_key", "script_key"}}
            extracts = producer.setdefault("extracts", [])
            existing = next(
                (
                    r
                    for r in extracts
                    if all(r.get(k, "one" if k == "match" else None) == v for k, v in rule.items())
                ),
                None,
            )
            if not existing:
                extracts.append({"name": name, **rule})
        parent, target_key = target_slot(entries[target["step_key"]]["request"], target)
        parent[target_key] = binding_placeholder(name, target, binding["value_type"])
    result = []
    for script in scripts:
        numbers = {step["step_key"]: i for i, (_, step, _) in enumerate(step_entries([script]), 1)}
        variables = [
            {"key": i["input_key"], "value": i["default"]} for i in draft.get("inputs", []) if "default" in i
        ]
        variables.extend(script.get("session_variables", []))
        result.append(
            {
                "script_key": script["script_key"],
                "numbers": numbers,
                "case": {
                    "case_name": script["name"],
                    "case_type": "用户脚本",
                    "case_project": script.get("project_id") or draft["project_id"],
                    "case_tags": script["tag_ids"],
                    "case_attr": script["case_attr"],
                    "session_variables": variables,
                },
                "steps": [compile_step(s, assets, numbers) for s in script["steps"]],
            }
        )
    if draft["mode"] != "chain":
        attach_expectation_markers(result, draft)
    return result
