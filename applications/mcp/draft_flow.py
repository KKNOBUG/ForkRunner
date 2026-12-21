"""根据请求字段和已授权样例推断业务变量。"""

from copy import deepcopy
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit
from typing import Any, Iterator

from .draft_rules import (
    MISSING,
    VARIABLE,
    digest,
    read_rule,
    redact,
    step_entries,
    target_slot,
    value_type,
)
from .draft_schema import Assertion, Binding, Extract, FieldRule, Sample, dump
from .errors import ToolError
from .draft_generated import fixture_value
from .draft_walk import scene_steps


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
    for script, step, _ in entries:
        req = step.get("request") or {}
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
                variables = {v["key"] for v in script.get("session_variables", [])} | {
                    i["input_key"] for i in draft.get("inputs", [])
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


def verify_samples(draft: dict, verification: Any) -> dict:
    """在选定场景下用原生比较器验证断言和依赖。

    :param draft: 草稿快照
    :param verification: 已校验的验证参数
    :return: 检查结果和脱敏前的请求演算
    """
    from applications.autotest.services.autotest_runtime.exchange.assert_compare import AssertionCompare
    from applications.autotest.services.autotest_runtime.exchange.extractors import Extractors

    samples = list(draft.get("samples", []))
    obs_by_id = {o["observation_id"]: o for o in draft["observations"]}
    observation_locations = set()
    for oid in verification.observation_ids:
        if oid not in obs_by_id:
            raise ToolError("NOT_FOUND", "未找到草稿中的观察")
        obs = obs_by_id[oid]
        position = (obs["step_key"], obs.get("scene_key", "default"), tuple(obs.get("iteration_path", [])))
        if position in observation_locations:
            raise ToolError("INVALID_ARGUMENT", "同一场景和迭代只可选择一份步骤观察")
        observation_locations.add(position)
        samples.append({**obs, **obs["source"]})
    samples.extend(dump(s) for s in verification.samples)
    keys = {s["step_key"] for _, s, _ in step_entries(draft["scripts"])}
    if any(sample["step_key"] not in keys for sample in samples):
        raise ToolError("INVALID_ARGUMENT", "样例引用的步骤不存在")
    lookup = {
        (s.get("scene_key", "default"), s["step_key"], tuple(s.get("iteration_path", []))): s for s in samples
    }
    plans = {scene["scene_key"]: scene for scene in draft.get("scenarios", [])}
    scenes = (
        verification.scene_keys or list(dict.fromkeys([*plans, *(key[0] for key in lookup)])) or ["default"]
    )
    inputs = {i["input_key"]: i["default"] for i in draft["inputs"] if "default" in i}
    if set(verification.input_values) - {i["input_key"] for i in draft["inputs"]}:
        raise ToolError("INVALID_ARGUMENT", "验证包含未声明的输入")
    default_inputs = inputs
    checks, rendered = [], []

    for scene in scenes:
        scenario = plans.get(scene, {})
        inputs = {**default_inputs, **scenario.get("inputs", {}), **verification.input_values}
        completed = {}
        generated_path = {}
        for script, step, path, scope in scene_steps(draft["scripts"], inputs):
            key = step["step_key"]
            start = len(checks)
            location = {"scene_key": scene, "step_key": key, "iteration_path": list(path)}
            if step.get("skipped"):
                continue
            if step.get("jmeter"):
                # 离线演算不能运行导入的程序，也没有HTTP原始头部顺序。
                checks.append({**location, "kind": "jmeter", "status": "unverified"})
            request = deepcopy(step.get("request") or {})
            for override in scenario.get("overrides", []):
                if override["to"]["step_key"] == key:
                    parent, field = target_slot(request, override["to"])
                    parent[field] = override["value"]
            fixtures = {}
            for generated in script.get("generated_values", []):
                evaluation = generated["evaluation"]
                when = evaluation["when"]
                ident = (script["script_key"], generated["value_key"])
                if when != "case_start" and key == evaluation.get("step_key"):
                    generated_path[ident] = path if not scope else None
                origin_path = () if when == "case_start" else generated_path.get(ident)
                actual = (
                    fixture_value(
                        generated, verification.generator_fixtures, script["script_key"], scene, origin_path
                    )
                    if origin_path is not None
                    else MISSING
                )
                fixtures[generated["value_key"]] = actual
                for dest in (t for t in generated["targets"] if t["step_key"] == key):
                    status = "unverified" if actual is MISSING or scope else "passed"
                    if status == "passed":
                        try:
                            parent, field = target_slot(request, dest)
                            parent[field] = actual if dest["part"] == "body" else str(actual)
                        except ValueError:
                            status = "failed"
                    checks.append(
                        {
                            **location,
                            "kind": "generation",
                            "value_key": generated["value_key"],
                            "status": status,
                        }
                    )
            rules = [
                b
                for b in draft["bindings"]
                if b["to"]["step_key"] == key and b.get("decision", "selected") == "selected"
            ]
            for binding in rules:
                src = binding["from"]
                ancestry = [path[:depth] for depth in range(len(path), -1, -1)]
                origin = next(
                    ((src.get("step_key"), p) for p in ancestry if (src.get("step_key"), p) in completed),
                    None,
                )
                source = lookup.get((scene, *origin)) if origin else None
                result = (
                    inputs.get(src.get("input_key"), MISSING)
                    if "input_key" in src
                    else read_rule(source, src)
                    if source
                    else MISSING
                )
                unverified_source = (
                    (origin is None or completed.get(origin) != "passed")
                    and "input_key" not in src
                    or ("input_key" not in src and (not source or src["source"].split("_", 1)[0] not in source))
                )
                status = (
                    "unverified"
                    if scope or unverified_source or result is MISSING and "input_key" in src
                    else "failed"
                )
                if origin is not None and completed.get(origin) == "failed":
                    status = "failed"
                if (
                    not scope
                    and not unverified_source
                    and result is not MISSING
                    and value_type(result) == binding["value_type"]
                ):
                    try:
                        container, field = target_slot(request, binding["to"])
                        container[field] = result if binding["to"]["part"] == "body" else str(result)
                        status = "passed"
                    except ValueError:
                        status = "failed"
                checks.append(
                    {**location, "kind": "binding", "binding_key": binding["binding_key"], "status": status}
                )
            sample = lookup.get((scene, key, path))
            for rule in (step.get("tcp") or {}).get("extract_variables", []):
                text = ((sample or {}).get("response") or {}).get("body")
                status = "unverified"
                if isinstance(text, str) and not scope:
                    try:
                        Extractors.extract_from_source(
                            source=rule["source"], expr=rule["expr"], range_type=rule.get("scope", "SOME"),
                            index=rule["index"], response_text=text,
                        )
                    except ValueError:
                        status = "failed"
                    else:
                        status = "passed"
                checks.append({**location, "kind": "extract", "name": rule["name"], "status": status})
            for rule in step.get("extracts", []):
                present = sample and rule["source"].split("_", 1)[0] in sample and not scope
                status = (
                    ("failed" if read_rule(sample, rule) is MISSING else "passed") if present else "unverified"
                )
                checks.append({**location, "kind": "extract", "name": rule["name"], "status": status})
            for rule in step.get("assertions", []):
                status = "unverified"
                if sample and rule["source"].split("_", 1)[0] in sample and not scope:
                    try:
                        actual = read_rule(sample, rule)
                        expected = (
                            fixtures.get(rule["expected_from"]["value_key"], MISSING)
                            if rule.get("expected_from")
                            else rule.get("expected")
                        )
                        expected = next(
                            (
                                e["expected"]
                                for e in scenario.get("expectations", [])
                                if (e["script_key"], e["step_key"], e["assertion_key"])
                                == (script["script_key"], key, rule["assertion_key"])
                            ),
                            expected,
                        )
                        if expected is not MISSING:
                            status = (
                                "passed"
                                if actual is not MISSING
                                and AssertionCompare.compare_assertion(actual, rule["op"], expected)
                                else "failed"
                            )
                    except ValueError:
                        status = "failed"
                checks.append(
                    {
                        **location,
                        "kind": "assertion",
                        "assertion_key": rule["assertion_key"],
                        "status": status,
                    }
                )
            item_statuses = [c["status"] for c in checks[start:]]
            completed[(key, path)] = (
                "failed"
                if "failed" in item_statuses
                else "unverified"
                if scope or "unverified" in item_statuses
                else "passed"
            )
            if request:
                rendered.append({**location, "request": request})
    counts = {
        status: sum(c["status"] == status for c in checks) for status in ("passed", "failed", "unverified")
    }
    status = "failed" if counts["failed"] else "incomplete" if counts["unverified"] or not checks else "passed"
    return {"status": status, "counts": counts, "checks": checks, "rendered_requests": rendered, "issues": []}
