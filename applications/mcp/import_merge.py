"""按不可变来源、预期修订和原生草稿写入锁合并导入结果。"""

from copy import deepcopy
import json
from typing import Any

from .draft_schema import Binding, Script, dump
from .errors import ToolError
from .import_result import Conversion


_ABSENT = object()
_KEYED = {
    "scripts": "script_key",
    "steps": "step_key",
    "children": "step_key",
    "bindings": "binding_key",
    "assertions": "assertion_key",
    "extracts": "name",
    "branches": "branch_key",
    "generated_values": "value_key",
    "session_variables": "key",
    "import_issues": "issue_id",
}
_DYNAMIC_ISSUES = {"SAVE_CONFIG_REQUIRED", "CASE_TAGS_REQUIRED", "RELATIVE_URL", "OUTPUT_TYPE_REQUIRED"}


class MergeConflict(ValueError):
    """表示来源更新与用户修订修改了同一项。"""


def full_jmeter_scripts(draft: dict) -> list[dict]:
    """找出按完整计划导入的JMeter来源脚本。

    :param draft: 可含多个来源的草稿
    :return: 完整导入的脚本基线
    """
    # 旧来源快照没有格式字段，只对已登记的导入基线按转换器生成的键识别格式。
    return [
        script for source in draft.get("import_sources", {}).values() if not source.get("enabled_only")
        for script in source["scripts"]
        if source.get("format") == "jmeter" or ("format" not in source and script["script_key"].startswith("jmx_"))
    ]


def source_record(result: Conversion, digest: str, job: str, source_format: str) -> dict:
    """保留本次原始转换基线以便后续补件对账。

    :param result: 静态转换清单
    :param digest: 主文件指纹
    :param job: 本次导入任务键
    :param source_format: 主文件格式
    :return: 来源标识以及按草稿模式规范化的脚本、绑定和固定诊断
    """
    return {
        "source_digest": digest,
        "format": source_format,
        "import_id": job,
        "scripts": [dump(Script.model_validate(s, context={"jmeter_import": source_format == "jmeter"})) for s in result.scripts],
        "bindings": [dump(Binding.model_validate(b)) for b in result.bindings],
        "import_issues": [i for i in result.issues if i["code"] not in _DYNAMIC_ISSUES],
    }


def _equal(left: Any, right: Any) -> bool:
    """按JSON类型比较草稿字段。

    :param left: 左侧值或缺失标记
    :param right: 右侧值或缺失标记
    :return: 类型与内容是否相同
    """
    if left is _ABSENT or right is _ABSENT:
        return left is right
    return json.dumps(left, sort_keys=True, ensure_ascii=False) == json.dumps(
        right, sort_keys=True, ensure_ascii=False
    )


def _merge(base: Any, head: Any, incoming: Any, path: tuple[str, ...]) -> Any:
    """逐字段合并旧来源、当前稿与新来源并保留用户编排顺序。

    :param base: 上次导入基线或缺失标记
    :param head: 当前草稿值
    :param incoming: 本次转换值
    :param path: 结构路径
    :return: 合并后的字段或缺失标记
    :raises MergeConflict: 双方修改同一字段或元素顺序
    """
    if _equal(base, head):
        return incoming
    if _equal(base, incoming) or _equal(head, incoming):
        return head
    if all(isinstance(value, dict) for value in (base, head, incoming)):
        merged = {}
        for key in dict.fromkeys([*head, *incoming, *base]):
            entry = _merge(
                base.get(key, _ABSENT), head.get(key, _ABSENT), incoming.get(key, _ABSENT), (*path, key)
            )
            if entry is not _ABSENT:
                merged[key] = entry
        return merged
    field = _KEYED.get(path[-1])
    if field and all(
        isinstance(value, list)
        and all(isinstance(row, dict) and isinstance(row.get(field), str) for row in value)
        for value in (base, head, incoming)
    ):
        indexed = [{row[field]: row for row in rows} for rows in (base, head, incoming)]
        old_keys, head_keys, new_keys = (list(index) for index in indexed)
        common = set(old_keys) & set(head_keys) & set(new_keys)
        orders = [[k for k in keys if k in common] for keys in (old_keys, head_keys, new_keys)]
        if orders[1] != orders[0] and orders[2] != orders[0] and orders[1] != orders[2]:
            raise MergeConflict("元素顺序已被双方修改")
        if orders[1] != orders[0] or orders[2] == orders[0]:
            sequence, additions = head_keys.copy(), new_keys
        else:
            sequence, additions = new_keys.copy(), head_keys
        fields = _merge(*indexed, (*path, "items"))
        sequence = [k for k in sequence if k in fields]
        before = None
        for i, key in enumerate(additions):
            if key not in fields:
                continue
            if key not in sequence:
                after = next((k for k in additions[i + 1 :] if k in sequence), None)
                pos = sequence.index(after) if after else len(sequence)
                if before and sequence.index(before) >= pos:
                    raise MergeConflict("新增项的前后位置与现有修订冲突")
                sequence.insert(pos, key)
            before = key
        return [fields[k] for k in sequence]
    raise MergeConflict("同一字段同时发生修改")


async def merge_target(
    ctx: Any, target: Any, project_id: int, incoming: dict
) -> tuple[dict | None, str | None]:
    """在目标草稿的预期版本上合并明确授权的来源。

    :param ctx: 已授权的平台上下文
    :param target: 目标草稿标识与预期修订
    :param project_id: 导入所属项目
    :param incoming: 规范化的来源快照
    :return: 成功后的草稿预览或另存独立草稿的原因
    :raises ToolError: 目标不可见
    """
    from .draft_environment import resolve_environments
    from .drafts import acquire, get_draft, initial_baselines, preview, refresh, release

    old = await get_draft(ctx, target.draft_id)
    if old["project_id"] != project_id:
        raise ToolError("NOT_FOUND", "导入失败, 目标草稿不可见")
    origins = old.get("import_sources", {})
    origin_key = incoming["source_digest"]
    previous = origins.get(origin_key, {})
    if previous.get("import_id") == incoming["import_id"]:
        return preview(old), None
    if old["revision"] != target.expected_revision:
        return None, "目标修订已变化"
    draft = deepcopy(old)
    try:
        for field in ("scripts", "bindings", "import_issues"):
            draft[field] = _merge(previous.get(field, []), draft[field], incoming[field], (field,))
        names = [(s.get("project_id") or project_id, s["name"]) for s in draft["scripts"]]
        if len(names) != len(set(names)):
            raise MergeConflict("合并后同一项目出现重名脚本")
        if draft["mode"] == "single" and len(draft["scripts"]) > 1:
            draft["mode"] = "collection"
        # 同一份JMX补传附件时沿用首次明确指定的环境，重新选择时以本次入参为准。
        if previous.get("jmeter_env_name") and not incoming.get("jmeter_env_name"):
            incoming["jmeter_env_name"] = previous["jmeter_env_name"]
            targets = incoming.setdefault("jmeter_targets", deepcopy(previous["jmeter_targets"]))
            for target_info in targets.values():
                target_info.update(env_name=incoming["jmeter_env_name"], env_candidates=[])
        draft.setdefault("import_sources", {})[origin_key] = incoming
        draft["revision"] += 1
        draft["changes"] = [f"合并来源脚本 {s['name']}" for s in incoming["scripts"]]
        draft.pop("publication", None)
        await resolve_environments(ctx, draft)
        initial_baselines(draft)
        refresh(draft)
    except MergeConflict as error:
        return None, str(error)
    except ToolError as error:
        if error.code == "INVALID_ARGUMENT":
            return None, "合并后超过草稿字段或规模限制"
        raise
    try:
        gate = await acquire(ctx, old, "merge:" + incoming["import_id"])
    except ToolError as error:
        if error.code in {"REQUEST_IN_PROGRESS", "REVISION_CONFLICT"}:
            return None, "目标草稿正被其他操作修订"
        raise
    try:
        if await ctx.store.get("draft", target.draft_id) != old:
            return None, "目标草稿确认状态已变化"
        await ctx.store.put("draft_revision", f"{target.draft_id}:{old['revision']}", old)
        if not await ctx.store.cas("draft", target.draft_id, old["revision"], draft):
            return None, "目标草稿修订冲突"
    finally:
        await release(ctx, gate)
    return preview(draft), None
