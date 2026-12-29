"""检查步骤、绑定与场景的发布条件。"""

from applications.mcp.errors import ToolError
from applications.mcp.schemas.step_schema import DRAFT_STEP_LIMIT, JMX_EXPANDED_LIMIT
from .generated import generated_issues
from .matrix import compile_matrices
from .rules import (
    COMPARISONS, check_rule, issue, safe_template, step_entries, target_slot, template_values, value_type,
)
from .scenarios import scenario_issues


LOOPS = {"count": "次数循环", "list": "列表循环", "dict": "字典循环", "condition": "条件循环"}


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
        from applications.mcp.services.jmeter.environment.database import database_operation

        if (not (jmeter or step.get("database")) or not step.get("env_ref")
                or not database_operation(step).get("config_mode")):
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
        from applications.mcp.services.jmeter.environment.planning import pending_jmeter_fields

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
