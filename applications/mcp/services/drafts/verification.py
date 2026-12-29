"""使用已授权的离线样例验证草稿规则。"""

from copy import deepcopy

from applications.mcp.errors import ToolError
from applications.mcp.schemas.draft_schema import Verify, dump
from .rules import step_entries, target_slot
from .sample_checks import StepChecks
from .scenarios import apply_override, ordered_overrides
from .walk import scene_steps


def _sample_index(draft: dict, verification: Verify) -> dict:
    """合并观察和样例并按场景、步骤和轮次索引。

    :param draft: 草稿快照
    :param verification: 已校验的验证参数
    :return: 样例位置到请求或响应的映射
    :raises ToolError: 观察或样例引用无效

    单次调用，仅用于主干解耦，无复用意图
    """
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
    return {
        (s.get("scene_key", "default"), s["step_key"], tuple(s.get("iteration_path", []))): s for s in samples
    }


def verify_samples(draft: dict, verification: Verify) -> dict:
    """在选定场景下用原生比较器验证断言和依赖。

    :param draft: 草稿快照
    :param verification: 已校验的验证参数
    :return: 检查结果和脱敏前的请求演算
    """
    lookup = _sample_index(draft, verification)
    plans = {scene["scene_key"]: scene for scene in draft.get("scenarios", [])}
    scenes = (
        verification.scene_keys or list(dict.fromkeys([*plans, *(key[0] for key in lookup)])) or ["default"]
    )
    default_inputs = {i["input_key"]: i["default"] for i in draft["inputs"] if "default" in i}
    if set(verification.input_values) - {i["input_key"] for i in draft["inputs"]}:
        raise ToolError("INVALID_ARGUMENT", "验证包含未声明的输入")
    checks, rendered = [], []

    for scene in scenes:
        scenario = plans.get(scene, {})
        overrides = ordered_overrides(scenario)
        inputs = {**default_inputs, **scenario.get("inputs", {}), **verification.input_values}
        completed = {}
        generated_path = {}
        for script, step, path, scope, variables in scene_steps(draft["scripts"], inputs):
            key = step["step_key"]
            start = len(checks)
            current = StepChecks(script, step, path, scope, scene, checks)
            location = current.location
            if step.get("python_expression") or step.get("database"):
                checks.append({**location, "kind": step["kind"], "status": "unverified"})
            if step.get("jmeter"):
                # 离线演算不能运行导入的程序，也没有HTTP原始头部顺序。
                checks.append({**location, "kind": "jmeter", "status": "unverified"})
            request = deepcopy(step.get("request") or {})
            # 绑定和生成目标使用模板下标，删除数组元素前先完成定位。
            fixtures = current.generate(verification, generated_path, request)
            current.bind(draft["bindings"], lookup, inputs, completed, request)
            for override in overrides:
                if override["to"]["step_key"] == key:
                    parent, field = target_slot(request, override["to"])
                    apply_override(parent, field, override["to"]["part"], override["value"])
            sample = lookup.get((scene, key, path))
            current.extract(sample, variables)
            current.compare(sample, fixtures, scenario)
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
