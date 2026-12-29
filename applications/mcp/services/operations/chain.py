"""基于本轮原生报告中成功提取的值串联已发布脚本。"""

import asyncio
from dataclasses import dataclass, replace, field
from typing import Any

from tortoise.expressions import Q

from applications.autotest.services.autotest_detail_crud import AutoTestDetailCrud
from applications.autotest.services.autotest_scope_guard import load_readable_project
from applications.user.models.user_model import User
from enums import AutoTestReportType, ResourceTag
from services.data_scope import DataScope
from applications.mcp.services.drafts.compiler import binding_placeholder
from applications.mcp.services.drafts.scenarios import apply_case_scenario
from applications.mcp.services.drafts.rules import target_slot, redact
from applications.mcp.errors import ToolError
from applications.mcp.runtime.json_body import TYPES
from .dependencies import dependency_rules
from .policy import MAX_CASES, MAX_REQUESTS, digest
from applications.mcp.schemas.execution_schema import CaseOptions, ChainOptions, ChainSubmit
from .execution import CaseSnapshot, execute_case, require_route, snapshot
from applications.mcp.storage.store import user_store


@dataclass
class ChainSnapshot:
    """串联预览确认后的用例与依赖快照。"""

    definition: dict
    cases: dict[str, CaseSnapshot]
    scenes: dict[str, dict]
    detail_scope: DataScope
    preview: dict
    scene_cases: dict[tuple[str, str], CaseSnapshot] = field(default_factory=dict)


def literal(value: Any) -> bool:
    """判断外部数据是否可作为纯JSON值传递。

    :param value: 已解析的JSON值
    :return: 是否没有运行模板与生成器标记
    """
    if isinstance(value, dict):
        return "mcp_generated" not in value and all(literal(k) and literal(v) for k, v in value.items())
    if isinstance(value, list):
        return all(literal(item) for item in value)
    return not isinstance(value, str) or ("${" not in value and "{{" not in value)


def scene_inputs(chain: dict, options: ChainOptions) -> dict[str, dict]:
    """按场景解析本轮声明输入并验证精确的JSON类型。

    :param chain: 发布定义
    :param options: 选定场景与输入
    :return: 每个场景独立的运行输入
    """
    scenes = {s["scene_key"]: s for s in chain.get("scenarios", [])} or {"default": {}}
    selected = options.scene_keys or list(scenes)
    if len(selected) != len(set(selected)) or set(selected) - scenes.keys():
        raise ToolError("INVALID_ARGUMENT", "执行失败, 存在重复或未知的串联场景")
    declared = {i["input_key"]: i for i in chain.get("inputs", [])}
    result = {}
    for key in selected:
        supplied = {**scenes[key].get("inputs", {}), **options.initial_inputs}
        if supplied.keys() - declared.keys():
            raise ToolError("INVALID_ARGUMENT", "执行失败, 存在未声明的串联输入")
        inputs = {}
        for name, definition in declared.items():
            if name not in supplied and "default" not in definition and definition.get("required", True):
                raise ToolError(
                    "INPUT_REQUIRED", "执行失败, 串联缺少本次必填输入", {"input_key": name, "scene_key": key}
                )
            value = supplied.get(name, definition.get("default"))
            if name not in supplied and value is None and not definition.get("required", True):
                continue
            if type(value) not in TYPES[definition["value_type"]] or not literal(value):
                raise ToolError(
                    "INPUT_REQUIRED",
                    "执行失败, 串联输入缺失、含表达式或类型不符",
                    {"input_key": name, "scene_key": key},
                )
            inputs[name] = value
        result[key] = inputs
    return result


def validate_bindings(chain: dict, cases: dict[str, CaseSnapshot]) -> None:
    """核对当前原生步骤与发布映射、写入字段和依赖顺序。

    :param chain: 发布定义
    :param cases: 授权执行树
    :return: 无
    """
    nodes = {}
    positions = {key: i for i, key in enumerate(cases)}
    for entry in chain["cases"]:
        item = cases[entry["script_key"]]
        if entry.get("native_digest") and entry["native_digest"] != item.preview["native_digest"]:
            raise ToolError("PLAN_STALE", "执行失败, 原生节点已偏离发布时的定义")
        stack = list(item.tree.root_steps)
        current = {}
        while stack:
            step = stack.pop()
            current[step.step_id] = step
            stack.extend(step.children or [])
            for branch in step.branch_items or []:
                stack.extend(branch.branch_children or [])
        mapping = entry["step_map"]
        if item.case.case_code != entry["case_code"] or set(current) != {r["step_id"] for r in mapping}:
            raise ToolError("PLAN_STALE", "执行失败, 链节点的原生步骤映射已改变")
        for row in mapping:
            step = current[row["step_id"]]
            if step.step_code != row["step_code"]:
                raise ToolError("PLAN_STALE", "执行失败, 链节点的原生步骤标识已改变")
            nodes[(entry["script_key"], row["step_key"])] = step
    for binding in chain["bindings"]:
        source, dest, name = binding["from"], binding["to"], binding["variable_name"]
        try:
            step = nodes[(dest["script_key"], dest["step_key"])].model_dump(mode="json")
            parent, key = target_slot(
                {
                    "body": step.get("request_body"),
                    "headers": {v["key"]: v["value"] for v in step.get("request_header") or []},
                    "query": {v["key"]: v["value"] for v in step.get("request_params") or []},
                },
                dest,
            )
            expected = binding_placeholder(name, dest, binding["value_type"])
            if parent[key] != expected:
                raise ValueError("target")
            if "script_key" in source:
                if positions[source["script_key"]] > positions[dest["script_key"]]:
                    raise ValueError("order")
                producer = nodes[(source["script_key"], source["step_key"])]
                expr = source["expr"] + (f"[{source['index']}]" if source.get("match") == "index" else "")
                if not any(
                    rule.name == name
                    and rule.source == source["source"].replace("_", " ")
                    and rule.expr == expr
                    for rule in producer.extract_variables or []
                ):
                    raise ValueError("source")
        except (ValueError, KeyError) as exc:
            raise ToolError("PLAN_STALE", "执行失败, 原生提取规则或下游绑定与已发布定义不符") from exc


async def prepare_chain(
    user: User, chain_id: str, options: ChainOptions, owner: int | None = None
) -> ChainSnapshot:
    """在当次授权主体下解析串联完整定义和每个节点的固定目的地址。

    :param user: 当前触发主体
    :param chain_id: 发布的串联标识
    :param options: 本次运行设置
    :param owner: 已绑定原生任务的原始发布人
    :return: 可执行的串联快照
    """
    chain = await user_store(user.id if owner is None else owner).get("chain", chain_id)
    if not chain or chain.get("status") != "ready":
        raise ToolError("NOT_FOUND", "执行失败, 未找到可执行的串联方案")
    await load_readable_project(await DataScope.from_user(user, ResourceTag.PROJECT.value), chain["project_id"])
    entries = chain["cases"]
    keys = [c["script_key"] for c in entries]
    if not 0 < len(keys) <= MAX_CASES or len(keys) != len(set(keys)):
        raise ToolError("INVALID_ARGUMENT", "执行失败, 串联节点数或标识无效")
    await asyncio.gather(require_route(user, "POST", "detail/search"), require_route(user, "GET", "detail/get"))
    scenes = scene_inputs(chain, options)
    snapshots = await asyncio.gather(
        *(
            snapshot(user, c["case_id"], CaseOptions(steps_execute_config=c["steps_execute_config"]))
            for c in entries
        )
    )
    cases = {
        key: replace(s, rules=dependency_rules(chain, s.case.id, s.tree)) for key, s in zip(keys, snapshots)
    }
    validate_bindings(chain, cases)
    total = sum(s.preview["counts"]["requests_max"] for s in snapshots) * len(scenes)
    if total > MAX_REQUESTS:
        raise ToolError("INVALID_ARGUMENT", "执行失败, 串联请求总量超过功能测试限制")
    definitions = {s["scene_key"]: s for s in chain.get("scenarios", [])}
    scene_cases = {}
    for name in scenes:
        scenario = definitions.get(name, {})
        for entry in entries:
            key = entry["script_key"]
            frozen = cases[key]
            scene_cases[(name, key)] = replace(frozen, tree=apply_case_scenario(frozen.tree, entry, scenario))
    preview = {
        "chain_id": chain_id,
        "publication_id": chain["publication_id"],
        "project_id": chain["project_id"],
        "description": " → ".join(s.case.case_name for s in snapshots),
        "case_ids": [c["case_id"] for c in entries],
        "counts": {"cases": len(entries), "scenes": len(scenes), "requests_max": total},
        "scene_names": list(scenes),
        "resolved_environments": [v for s in snapshots for v in s.preview["resolved_environments"]],
        "scenario_changes": [
            {
                "scene_key": name,
                "overrides": redact(definitions.get(name, {}).get("overrides", [])),
                "assertions": [
                    {
                        "script_key": r["script_key"],
                        "step_key": r["step_key"],
                        "assertion_key": r["assertion_key"],
                    }
                    for r in definitions.get(name, {}).get("expectations", [])
                ],
            }
            for name in scenes
        ],
        "definition_hash": digest([chain, scenes, [s.preview["definition_hash"] for s in snapshots]]),
    }
    return ChainSnapshot(
        chain, cases, scenes, await DataScope.from_user(user, ResourceTag.DETAIL.value), preview, scene_cases
    )


async def evidence(item: ChainSnapshot, script: dict, code: str, outgoing: list[dict]) -> dict:
    """在刚生成的报告中读取能唯一定位的成功提取。

    :param item: 本次串联快照
    :param script: 本次已完成的节点
    :param code: 本次节点产生的唯一报告标识
    :param outgoing: 需要向后传递的提取绑定
    :return: 成功且匹配原始类型的绑定值
    """
    if not outgoing:
        return {}
    step_codes = {r["step_key"]: r["step_code"] for r in script["step_map"]}
    query = Q(
        case_id=script["case_id"],
        report_code=code,
        step_code__in={step_codes[b["from"]["step_key"]] for b in outgoing},
        state=0,
    )
    scope = item.detail_scope.read_q("created_user")
    rows = (
        await AutoTestDetailCrud()
        .model.filter(query if scope is None else query & scope)
        .values("step_code", "step_state", "extract_variables")
    )
    found = {}
    for binding in outgoing:
        source = binding["from"]
        matched = [row for row in rows if row["step_code"] == step_codes[source["step_key"]]]
        if len(matched) != 1 or not matched[0]["step_state"]:
            continue
        values = [
            r["extract_value"]
            for r in matched[0]["extract_variables"] or []
            if r.get("success") is True
            and r.get("name") == binding["variable_name"]
            and r.get("source") == source["source"].replace("_", " ")
            and r.get("expr")
            == source["expr"] + (f"[{source['index']}]" if source.get("match") == "index" else "")
        ]
        if len(values) == 1 and type(values[0]) in TYPES[binding["value_type"]] and literal(values[0]):
            found[binding["binding_key"]] = values[0]
    return found


async def execute_chain(
    item: ChainSnapshot, report_type: AutoTestReportType, batch: str, task_code: str | None = None
) -> dict:
    """将本轮上游提取交给实际消费节点并记录阻断原因。

    :param item: 已确认的串联快照
    :param report_type: 原生报告类型
    :param batch: 本次独立运行标识
    :param task_code: 可选原生任务代码
    :return: 原生报告、逐节点状态与没有发送请求的节点
    """
    reports, nodes = [], []
    bindings = item.definition["bindings"]
    for round_no, (scene, inputs) in enumerate(item.scenes.items(), 1):
        outputs = {}
        for script in item.definition["cases"]:
            key = script["script_key"]
            incoming = [
                b
                for b in bindings
                if b["to"]["script_key"] == key and b["from"].get("script_key") not in {None, key}
            ]
            missing = [b["binding_key"] for b in incoming if b["binding_key"] not in outputs]
            node = {"script_key": key, "case_id": script["case_id"], "scene_key": scene, "round_no": round_no}
            if missing:
                nodes.append({**node, "status": "blocked", "missing_bindings": missing})
                continue
            values = {**inputs, **{b["variable_name"]: outputs[b["binding_key"]] for b in incoming}}
            frozen = item.scene_cases.get((scene, key), item.cases[key])
            runtime = replace(frozen, options=frozen.options.model_copy(update={"initial_inputs": values}))
            current = await execute_case(runtime, report_type, batch, task_code, round_no)
            report = current[0]
            reports.append(report)
            nodes.append(
                {
                    **node,
                    "status": "passed" if report["success"] else "failed",
                    "report_code": report["report_code"],
                }
            )
            if report["success"]:
                outgoing = [
                    b for b in bindings if b["from"].get("script_key") == key and b["to"]["script_key"] != key
                ]
                outputs.update(await evidence(item, script, report["report_code"], outgoing))
    passed = sum(n["status"] == "passed" for n in nodes)
    return {
        "batch_code": batch,
        "status": "passed" if passed == len(nodes) else "partial" if passed else "failed",
        "total_cases": len(nodes),
        "success_cases": passed,
        "failed_cases": len(nodes) - passed,
        "success_rate": 100 * passed / len(nodes),
        "reports": reports,
        "nodes": nodes,
        "blocked_nodes": [node for node in nodes if node["status"] == "blocked"],
    }


async def submit_chain(body: ChainSubmit, user: User) -> dict:
    """冻结本次串联定义后逐节点运行。

    :param body: 已确认的执行意图
    :param user: 当前授权主体
    :return: 所有节点及报告的批次回执
    :raises ToolError: 串联定义或目标配置已改变
    """
    item = await prepare_chain(user, body.chain_id, body.options)
    if item.preview["definition_hash"] != body.definition_hash:
        raise ToolError("PLAN_STALE", "执行失败, 串联定义或目标配置已改变")
    return await execute_chain(item, AutoTestReportType.ASYNC_EXEC, body.run_id)
