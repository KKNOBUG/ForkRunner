"""把通过检查的业务脚本编译为原生用例及步骤树。"""

from copy import deepcopy

from applications.mcp.errors import ToolError
from applications.mcp.runtime import SOURCE_PREFIX
from applications.mcp.runtime.database import DRAFT_QUERY
from applications.mcp.runtime.execution import CLEANUP_CODE, CLEANUP_DESC
from applications.mcp.schemas.step_schema import TCP_NATIVE_FIELDS
from .generated import materialize
from .matrix import attach_expectation_markers
from .rules import digest, step_entries, target_slot
from .validation import LOOPS


ON_ERROR = {"break": "中断循环", "continue": "继续下一次循环", "stop": "停止整个用例执行"}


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
    elif kind == "python" and step.get("python_expression"):
        from applications.mcp.services.jmeter.scripting.assist import candidate

        node["code"] = candidate(step["python_expression"], "", True).code
    elif kind == "database" and step.get("database"):
        node["database_operates"] = [deepcopy(step["database_operation"])]
        node["step_desc"] = DRAFT_QUERY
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
