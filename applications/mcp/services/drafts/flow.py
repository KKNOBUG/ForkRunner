"""根据请求字段和已授权样例推断业务变量。"""

import re
from datetime import datetime, timezone
from typing import Any, Iterator
from urllib.parse import urlsplit

from applications.mcp.errors import ToolError
from applications.mcp.schemas.step_schema import Assertion, Extract
from applications.mcp.schemas.draft_schema import Binding, FieldRule, Sample, dump
from .rules import MISSING, VARIABLE, digest, read_rule, redact, step_entries, value_type


def leaves(value: Any, path: str = "$") -> Iterator[tuple[str, str, Any]]:
    """枚举对象中可用确定路径提取的叶子。

    :param value: JSON值
    :param path: 当前JSONPath
    :return: 叶子名与路径和值
    """
    if isinstance(value, dict):
        for key, child in value.items():
            if re.fullmatch(r"[\w-]+", key):
                current = path + "." + key
                if isinstance(child, (dict, list)):
                    yield from leaves(child, current)
                else:
                    yield key, current, child
    elif isinstance(value, list):
        for n, child in enumerate(value):
            yield from leaves(child, f"{path}[{n}]")


def proposal_candidates(draft: dict) -> list[dict]:
    """按控制路径为已声明和空白的下游字段生成建议。

    :param draft: 草稿快照
    :return: 可选择的来源建议
    """
    entries = list(step_entries(draft["scripts"]))
    positions = {step["step_key"]: (i, script, scope) for i, (script, step, scope) in enumerate(entries)}
    observed = draft.get("observations", [])
    hints = list(draft.get("input_hints", []))
    scopes = {step["step_key"] for _, step, _ in entries if step.get("skipped")}
    # JMX原文中已给定的空串和变量有明确语义，不能当成等待推断的空白入参。
    imported_requests = {
        step["step_key"]: step["request"]
        for source in draft.get("import_sources", {}).values() if source.get("format") == "jmeter"
        for _, step, _ in step_entries(source.get("scripts", []))
        if step.get("request")
    }
    generated_targets = {
        digest({"script_key": script["script_key"], **dest})
        for script in draft["scripts"]
        for value in script.get("generated_values", [])
        for dest in value["targets"]
    }
    from applications.mcp.services.jmeter.scripting.assist import candidate

    outputs: dict[tuple, set[str]] = {}
    for script, step, scope in entries:
        key = script["script_key"]
        if not step.get("skipped") and not scopes.intersection(scope):
            current = outputs.setdefault((key, scope), set())
            if step.get("python_expression"):
                current.update(candidate(step["python_expression"], "", True).writes)
            if step.get("database"):
                current.update(column + "_1" for column in step["database"]["columns"])
        req = step.get("request") or {}
        if not req:
            continue
        variables = {v["key"] for v in script.get("session_variables", [])} | {
            i["input_key"] for i in draft.get("inputs", [])
        }
        for depth in range(len(scope) + 1):
            variables.update(outputs.get((key, scope[:depth]), ()))
        body_fields = {}
        imported = imported_requests.get(step["step_key"], {})
        original_body = imported.get("body") if imported.get("body_kind") == "json" else None
        stack = [("", req.get("body"), original_body)]
        while stack:
            pointer, node, original = stack.pop()
            if node == original:
                continue
            if isinstance(node, dict):
                old = original if isinstance(original, dict) else {}
                stack.extend(
                    (pointer + "/" + str(k).replace("~", "~0").replace("/", "~1"), v, old.get(k)) for k, v in node.items()
                )
            elif isinstance(node, list):
                prior = original if isinstance(original, list) else []
                stack.extend((pointer + "/" + str(i), v, prior[i] if i < len(prior) else None) for i, v in enumerate(node))
            elif pointer:
                body_fields[pointer] = node
        for part, fields in (
            ("query", req.get("query", {})),
            ("header", req.get("headers", {})),
            ("body", body_fields),
        ):
            original_fields = imported.get("headers" if part == "header" else "query", {})
            for name, value in fields.items():
                # 导入器已逐字段检查来源。只给后续编辑新增或改动的请求头和查询参数推断来源。
                if part != "body" and name in original_fields and original_fields[name] == value:
                    continue
                target = {
                    "script_key": script["script_key"],
                    "step_key": step["step_key"],
                    "part": part,
                    "path": name,
                }
                if (
                    digest(target) in generated_targets
                    or isinstance(value, str)
                    and VARIABLE.fullmatch(value)
                    and VARIABLE.fullmatch(value)[1] in variables
                ):
                    continue
                if (value == "" or isinstance(value, str) and VARIABLE.fullmatch(value)) and not any(
                    h["to"] == target for h in hints
                ):
                    hints.append(
                        {
                            "to": target,
                            "variable": VARIABLE.fullmatch(value)[1]
                            if value and VARIABLE.fullmatch(value)
                            else None,
                        }
                    )
    result = {}
    for hint in hints:
        target = hint["to"]
        target_pos = positions.get(target["step_key"])
        if not target_pos:
            raise ToolError("INVALID_ARGUMENT", "提示引用的消费步骤不存在")
        field_name = target["path"].rsplit("/", 1)[-1]
        matched = False
        for obs in observed:
            producer = obs["step_key"]
            pos = positions.get(producer)
            if (
                not pos
                or producer in scopes
                or any(k in scopes for k in pos[2])
                or pos[0] >= target_pos[0]
                or (pos[1]["script_key"] != target_pos[1]["script_key"] and draft["mode"] != "chain")
                or target_pos[2][: len(pos[2])] != pos[2]
            ):
                continue
            if hint.get("producer_step_key", producer) != producer:
                continue
            for name, path, value in leaves(obs["source"].get("response", {}).get("body")):
                if name.casefold() not in {field_name.casefold(), str(hint.get("variable") or "").casefold()}:
                    continue
                src = {
                    "script_key": pos[1]["script_key"],
                    "step_key": producer,
                    "source": "response_json",
                    "expr": path,
                }
                pid = "p_" + digest([src, target])[:20]
                matched = True
                item = result.setdefault(
                    pid,
                    {
                        "proposal_id": pid,
                        "kind": "flow",
                        "producer_step_key": producer,
                        "source": "response_json",
                        "expr": path,
                        "targets": [target],
                        "value_type": value_type(value),
                        "state": "proposed",
                        "evidence_refs": [],
                        "reason": "前置响应存在同名字段",
                    },
                )
                if value_type(value) != item["value_type"]:
                    item["state"] = "ambiguous_type"
                    item["reason"] = "不同响应中的字段类型不一致，请明确类型"
                if obs["observation_id"] not in item["evidence_refs"]:
                    item["evidence_refs"].append(obs["observation_id"])
        if not matched:
            pid = "p_" + digest(["unresolved", target, hint.get("producer_step_key")])[:20]
            upstream = hint.get("producer_step_key")
            if not upstream:
                reachable = [
                    step["step_key"]
                    for script, step, scope in entries[: target_pos[0]]
                    if step["kind"] == "http"
                    and step["step_key"] not in scopes
                    and (script["script_key"] == target_pos[1]["script_key"] or draft["mode"] == "chain")
                    and target_pos[2][: len(scope)] == scope
                ]
                upstream = reachable[-1] if reachable else None
            result[pid] = {
                "proposal_id": pid,
                "kind": "flow",
                "state": "needs_evidence",
                "targets": [target],
                "producer_step_key": upstream,
                "evidence_refs": [],
                "reason": "请提供上游字段路径或实际响应",
            }
    for item in result.values():
        item["state"] = draft.get("decisions", {}).get(item["proposal_id"], item["state"])
    return list(result.values())


async def observation_message(ctx: Any, draft: dict, step: dict, source: dict) -> tuple[dict, dict]:
    """检查来源权限并读取可用于推断的响应材料。

    :param ctx: 当前用户上下文
    :param draft: 当前草稿
    :param step: 关联步骤
    :param source: 来源凭据
    :return: 样例字段与来源引用
    """
    kind = source.get("kind")
    if (
        kind == "inline"
        and not set(source) - {"kind", "request", "response"}
        and isinstance(source.get("response"), dict)
    ):
        return {k: v for k, v in source.items() if k != "kind"}, {"kind": kind}
    project_id = step.get("project_id") or draft["project_id"]
    if kind == "capture" and set(source) == {"kind", "capture_id"} and isinstance(source["capture_id"], str):
        cap = await ctx.store.get("capture", source["capture_id"])
        if (
            not cap
            or cap["project_id"] != project_id
            or cap.get("draft_id", draft["draft_id"]) != draft["draft_id"]
            or cap.get("step_key", step["step_key"]) != step["step_key"]
            or cap.get("revision", draft["revision"]) != draft["revision"]
        ):
            raise ToolError("NOT_FOUND", "未找到当前步骤可用的调试响应")
        expiry = cap.get("expires_at")
        if expiry:
            now = datetime.now(timezone.utc).timestamp()
            if (datetime.fromisoformat(expiry).timestamp() if isinstance(expiry, str) else expiry) <= now:
                raise ToolError("NOT_FOUND", "调试响应已过期")
        await ctx.check_project(project_id)
        if cap.get("asset_case_id"):
            if step.get("asset_case_id") and step["asset_case_id"] != cap["asset_case_id"]:
                raise ToolError("VALIDATION_FAILED", "调试响应与所选公共接口不一致")
            await ctx.api("GET", "/yk/autotest/case/get", params={"case_id": cap["asset_case_id"]})
        request = cap.get("request") or {}
        payload = {"response": cap["response"]}
        if "method" in request and "url" in request:
            payload["request"] = {
                k: v
                for k, v in request.items()
                if k in {"method", "url", "body", "headers", "query", "body_kind"}
            }
        return payload, {
            **source,
            **({"asset_case_id": cap["asset_case_id"]} if cap.get("asset_case_id") else {}),
        }
    if (
        kind == "report_detail"
        and set(source) == {"kind", "report_code", "detail_id"}
        and type(source["detail_id"]) is int
    ):
        report = await ctx.api("GET", "/yk/autotest/report/get", params={"report_code": source["report_code"]})
        detail = await ctx.api("GET", "/yk/autotest/detail/get", params={"detail_id": source["detail_id"]})
        if (
            report.get("report_code") != source["report_code"]
            or detail.get("report_code") != source["report_code"]
            or detail.get("step_type") != "HTTP请求"
        ):
            raise ToolError("NOT_FOUND", "未找到此报告的HTTP步骤明细")
        if detail.get("request_project_id") != project_id:
            raise ToolError("VALIDATION_FAILED", "报告明细所属应用与步骤不一致")
        request = step.get("request") or {}
        if request and (
            detail.get("request_method") != request["method"]
            or urlsplit(detail.get("request_url") or "").path != urlsplit(request["url"]).path
            or step.get("env_ref")
            and detail.get("request_config_mode") != step["env_ref"]["config_mode"]
        ):
            raise ToolError("VALIDATION_FAILED", "报告中的请求方法或路径与步骤不一致")
        resp = {
            key: detail[col]
            for key, col in (
                ("body", "response_body"),
                ("headers", "response_header"),
                ("status", "response_code"),
            )
            if detail.get(col) is not None
        }
        if isinstance(resp.get("headers"), list):
            resp["headers"] = {
                v["key"]: v.get("value")
                for v in resp["headers"]
                if isinstance(v, dict) and isinstance(v.get("key"), str)
            }
        return {"response": resp}, source
    raise ToolError("INVALID_ARGUMENT", "观察来源格式无效")


async def add_observations(ctx: Any, draft: dict, observations: list[dict]) -> None:
    """核对并登记来源明确的响应观察。

    :param ctx: 当前授权上下文
    :param draft: 当前草稿
    :param observations: 本次提交的观察
    :return: 无
    :raises ToolError: 来源或步骤不符合观察规则
    """
    keys = {step["step_key"]: step for _, step, _ in step_entries(draft["scripts"])}
    for observation in observations:
        if observation["step_key"] not in keys:
            raise ToolError("INVALID_ARGUMENT", "观察引用的草稿步骤不存在")
        source = observation["source"]
        message, ref = await observation_message(ctx, draft, keys[observation["step_key"]], source)
        sample = Sample.model_validate(
            {k: v for k, v in observation.items() if k != "source"} | redact(message)
        )
        item = dump(sample)
        source = {**ref, **{k: item.pop(k) for k in ("request", "response") if k in item}}
        item.update(source=source, observation_id="o_" + digest(observation)[:24])
        if not any(o["observation_id"] == item["observation_id"] for o in draft["observations"]):
            draft["observations"].append(item)


def apply_rules(draft: dict, rules: list[FieldRule]) -> None:
    """将显式字段选择编为提取、断言或有效依赖。

    :param draft: 当前草稿
    :param rules: 字段规则列表
    :return: 无
    :raises ToolError: 步骤、样例或规则不合法
    """
    lookup = {s["step_key"]: (script, s) for script, s, _ in step_entries(draft["scripts"])}
    for rule in rules:
        if rule.step_key not in lookup:
            raise ToolError("INVALID_ARGUMENT", "规则引用的步骤不存在")
        script, step = lookup[rule.step_key]
        candidates = [
            o
            for o in draft["observations"]
            if o["step_key"] == rule.step_key
            and (not rule.observation_id or o["observation_id"] == rule.observation_id)
        ]
        if len(candidates) != 1:
            raise ToolError(
                "INVALID_ARGUMENT",
                "请选择当前步骤的一份观察",
                {"observation_ids": [o["observation_id"] for o in candidates]},
            )
        src = {"source": rule.source, "expr": rule.expr}
        actual = read_rule(candidates[0]["source"], src)
        if actual is MISSING or not (rule.extract_as or rule.targets or rule.assertions):
            raise ToolError("INVALID_ARGUMENT", "所选字段不存在或未指定用途")
        if rule.extract_as:
            entry = dump(Extract.model_validate({"name": rule.extract_as, **src}))
            put_key(step.setdefault("extracts", []), "name", entry)
        for assertion in rule.assertions:
            entry = dump(Assertion.model_validate({**assertion, **src}))
            put_key(step.setdefault("assertions", []), "assertion_key", entry)
        for dest in rule.targets:
            target = dump(dest)
            key = "b_" + digest((rule.step_key, src, target))[:20]
            entry = dump(
                Binding.model_validate(
                    {
                        "binding_key": key,
                        "from": {"script_key": script["script_key"], "step_key": rule.step_key, **src},
                        "to": target,
                        "value_type": value_type(actual),
                        "decision": "selected",
                    }
                )
            )
            put_key(draft["bindings"], "binding_key", entry)


def put_key(items: list[dict], field: str, item: dict) -> None:
    """替换同键元素并保留顺序或追加新元素。

    :param items: 有序元素
    :param field: 标识字段
    :param item: 新内容
    :return: 无
    """
    for i, old in enumerate(items):
        if old[field] == item[field]:
            items[i] = item
            return
    items.append(item)
