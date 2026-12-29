"""通过已登记公共接口试发单个草稿步骤。"""

import json
import time
from copy import deepcopy
from typing import Any

from applications.mcp.services.drafts.compiler import binding_name, binding_placeholder, compile_step
from applications.mcp.services.drafts.validation import check_step
from applications.mcp.services.drafts.generated import materialize
from applications.mcp.services.drafts.rules import SENSITIVE, VARIABLE, redact, step_entries, target_slot, template_values
from applications.mcp.runtime.json_body import TYPED, TYPES
from applications.mcp.services.drafts.state import get_draft
from applications.mcp.errors import ToolError
from applications.mcp.route_policy import RUNTIME
from .resources import BASE
from .policy import check_slots, digest, inspect_tree, reject
from .parameter_text import adapt_legacy_parameters, qualify_legacy_calls


async def trial_request(ctx: Any, target: dict, options: dict) -> tuple[dict, dict]:
    """将当前草稿中的单步绑定到可见公共接口和授权环境。

    :param ctx: 当前用户上下文
    :param target: 修订与步骤定位
    :param options: 本次输入
    :return: 预览与单步调试入参
    """
    if set(options) - {"initial_inputs"}:
        raise ToolError("INVALID_ARGUMENT", "执行失败, 草稿步骤仅支持本次初始输入")
    draft = await get_draft(ctx, target["draft_id"])
    if draft["revision"] != target["revision"]:
        raise ToolError("PLAN_STALE", "执行失败, 草稿版本已改变")
    scripts = deepcopy(draft["scripts"])
    for script in scripts:
        materialize(script)
    selected = next(
        ((s, node) for s, node, _ in step_entries(scripts) if node["step_key"] == target["step_key"]), None
    )
    script, step = selected or ({}, None)
    if not step or step["kind"] != "http" or step.get("skipped") or check_step(step):
        reject("执行失败, 请先选定已就绪且已绑定公共接口的 HTTP 步骤")
    await ctx.require_route("POST", BASE + "step/http_debugging")
    asset = step.get("asset_case_id")
    roots = await ctx.api("GET", BASE + "step/tree", params={"case_id": asset})
    if (
        len(roots) != 1
        or roots[0].get("step_type") != "HTTP请求"
        or roots[0].get("case", {}).get("case_type") != "公共接口"
    ):
        reject("执行失败, 草稿步骤须绑定单一公共 HTTP 接口")
    inputs = options.get("initial_inputs") or {}
    if not isinstance(inputs, dict):
        raise ToolError("INVALID_ARGUMENT", "执行失败, 初始输入须按变量名提供")
    check_slots(inputs)
    variables = {i["input_key"]: i["default"] for i in draft.get("inputs", []) if i.get("default") is not None}
    variables.update({i["key"]: i["value"] for i in script.get("session_variables", [])})
    variables.update(inputs)
    for binding in draft["bindings"]:
        if binding.get("decision", "selected") != "selected":
            continue
        source, dest = binding["from"], binding["to"]
        name = binding_name(binding, scripts)
        if dest["step_key"] == step["step_key"]:
            if source.get("step_key") and name not in inputs:
                raise ToolError(
                    "INPUT_REQUIRED", "执行失败, 独立试发需要提供上游步骤本次产出的值", {"input_key": name}
                )
            if name not in variables or type(variables[name]) not in TYPES[binding["value_type"]]:
                raise ToolError("INPUT_REQUIRED", "执行失败, 本次输入缺失或类型不符", {"input_key": name})
            parent, key = target_slot(step["request"], dest)
            parent[key] = binding_placeholder(name, dest, binding["value_type"])
        if source.get("step_key") == step["step_key"] and not any(
            r["name"] == name for r in step.get("extracts", [])
        ):
            step.setdefault("extracts", []).append(
                {"name": name, **{k: v for k, v in source.items() if k not in {"script_key", "step_key"}}}
            )
    req = compile_step(step, {asset: roots[0]}, {step["step_key"]: 1})
    inspect_tree([req], req["request_project_id"])
    defined = {v["key"] for v in req.get("defined_variables", [])}
    required = set()
    for value in template_values({k: v for k, v in req.items() if k.startswith("request_")}):
        required.update(m[1] for m in VARIABLE.finditer(value))
        if typed := TYPED.fullmatch(value):
            required.add(typed[2])
    missing = required - variables.keys() - defined
    if missing:
        raise ToolError("INPUT_REQUIRED", "执行失败, 请补齐本次试发需要的变量", {"input_keys": sorted(missing)})
    # 确认来源为正式公共接口，并在试发前重新由原生权限接口解析本次环境目标。
    env = step["env_ref"]
    preview = await ctx.api(
        "POST",
        RUNTIME + "run_validate",
        json={"case_id": asset, "options": {"steps_execute_config": {str(roots[0]["step_id"]): env}}},
    )
    endpoint = preview["resolved_environments"][0]
    body = {
        k: v
        for k, v in req.items()
        if k.startswith("request_")
        or k in {"step_name", "defined_variables", "extract_variables", "assert_validators"}
    }
    body.update(
        request_url=endpoint["origin"] + endpoint["path"],
        env_id=env["env_id"],
        session_variables=[{"key": k, "value": v} for k, v in variables.items()],
    )
    adapt_legacy_parameters(
        body["session_variables"],
        body.get("request_header"),
        body.get("request_params"),
        body.get("request_form_urlencoded"),
    )
    body = qualify_legacy_calls(body)
    return (
        {
            **preview,
            "project_id": draft["project_id"],
            "description": step["name"],
            "asset_case_id": asset,
            "definition_hash": digest([preview["definition_hash"], target, body]),
        },
        body,
    )


async def send_trial(ctx: Any, target: dict, options: dict, expected: str) -> dict:
    """执行已核对的单步并保存可供草稿使用的样例。

    :param ctx: 当前用户上下文
    :param target: 草稿步骤定位
    :param options: 本次初始输入
    :param expected: 确认时的定义摘要
    :return: 本次捕获凭证
    """
    preview, body = await trial_request(ctx, target, options)
    if preview["definition_hash"] != expected:
        raise ToolError("PLAN_STALE", "执行失败, 草稿步骤或目标已改变")
    result = await ctx.api("POST", BASE + "step/http_debugging", json=body)
    response = {
        "body": redact(result.get("data")),
        "status": result.get("status"),
        "headers": {k: v for k, v in (result.get("headers") or {}).items() if not SENSITIVE.search(k)},
    }
    actual = result.get("request_info") or {}
    request = {
        "method": body["request_method"],
        "url": preview["resolved_environments"][0]["path"],
        "body": redact(actual.get("body")),
        "body_kind": {"json": "json", "xml": "xml", "raw": "text", "x-www-form-urlencoded": "form_urlencoded"}.get(
            body.get("request_args_type"), "none"
        ),
        "query": redact(actual.get("params") or {}),
        "headers": redact(actual.get("headers") or {}),
    }
    failed = any(
        r.get("success") is False
        for r in [*(result.get("extract_results") or []), *(result.get("validator_results") or [])]
    )
    if len(json.dumps([request, response], ensure_ascii=False).encode()) > 262144:
        return {"status": "failed" if failed else "passed", "capture_status": "too_large"}
    capture = {
        **target,
        "project_id": preview["project_id"],
        "asset_case_id": preview["asset_case_id"],
        "source": "native_http_debug",
        "request": request,
        "response": response,
        "expires_at": int(time.time()) + 3600,
    }
    key = await ctx.store.create("capture", capture)
    return {"status": "failed" if failed else "passed", "capture_id": key}
