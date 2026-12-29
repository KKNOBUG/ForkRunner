"""在原生数据源中保存独立脚本的逐步场景矩阵。"""

from copy import deepcopy
import json
import re
from typing import Any

from applications.autotest.services.autotest_data_source_parser import DataSourceMatrixParser
from applications.autotest.services.autotest_data_source_service import DataSourceService
from applications.autotest.services.autotest_runtime.datagram.json_replace import JsonDatagram
from applications.autotest.services.autotest_runtime.datagram.value_adapter import (
    DATASET_NOT_SEND_TEXT, expand_dataset_special_value, is_dataset_not_send_value,
)
from applications.mcp.runtime.expectations import MARK
from .rules import digest, issue, step_entries, target_slot
from .scenarios import apply_override, override_order


def cell_path(request: dict, target: dict) -> str:
    """将请求字段转换为原生矩阵JSONPath。

    :param request: 请求模板
    :param target: 字段位置
    :return: 原生JSONPath
    """
    if target["part"] != "body":
        return "$." + target["path"]
    result = "$"
    parent = request.get("body")
    for token in target["path"][1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(parent, list) and key.isdigit():
            result += "[" + key + "]"
            parent = parent[int(key)]
        elif isinstance(parent, dict) and key in parent:
            result += (
                "." + key
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key)
                else "[" + json.dumps(key, ensure_ascii=False) + "]"
            )
            parent = parent[key]
        else:
            raise ValueError("正文位置不存在")
    return result


def prepare_cell(step: dict, override: dict) -> tuple[str, str, str]:
    """用原生矩阵渲染路径核对请求的完整发送语义。

    :param step: 原生可编译的HTTP步骤
    :param override: 一个固定场景改写
    :return: 分区、JSONPath及持久化单元格文本
    :raises ValueError: 原生矩阵会连带覆盖其他字段或改变类型
    """
    req = step.get("request") or {}
    target, value = override["to"], override["value"]
    if isinstance(value, (list, dict)) or target["part"] == "query" and req.get("body_kind") in {"text", "xml"}:
        raise ValueError("原生矩阵无法按请求类型写入")
    expected = deepcopy(req)
    parent, key = target_slot(expected, target)
    apply_override(parent, key, target["part"], value)
    path = cell_path(req, target)
    section = "head" if target["part"] == "header" else "body"
    # 编辑器回读时会省略空白单元格，显式空值必须保存成平台占位文本。
    text = (
        DATASET_NOT_SEND_TEXT if is_dataset_not_send_value(value)
        else DataSourceMatrixParser.dataset_cell_placeholder(expand_dataset_special_value(value))
    )
    if text.strip() != text or text.startswith("'"):
        raise ValueError("原生矩阵单元格会清理空白或前导引号")
    out = JsonDatagram.replace_json_datagram(
        head_map={path: text} if section == "head" else {},
        body_map={path: text} if section == "body" else {},
        request_headers=deepcopy(req.get("headers", {})),
        request_body=deepcopy(req.get("body")),
        params=deepcopy(req.get("query", {})),
    )
    actual = [out["headers"], out["request_body"], out["params"]]
    wanted = [expected.get("headers", {}), expected.get("body"), expected.get("query", {})]
    if json.dumps(actual, sort_keys=True) != json.dumps(wanted, sort_keys=True):
        raise ValueError("原生矩阵会改变字段类型或联动其他同名字段")
    return section, path, text


def compile_matrices(draft: dict) -> tuple[dict, list[dict]]:
    """为每个适用步骤产生具有相同场景列的原生矩阵。

    :param draft: 草稿
    :return: 步骤矩阵和无法等价转换的诊断
    """
    if draft["mode"] == "chain" or not draft.get("scenarios"):
        return {}, []
    scenes = draft["scenarios"]
    steps = {(s["script_key"], n["step_key"]): n for s, n, _ in step_entries(draft["scripts"])}
    matrices, issues = {}, []
    deletion_order = {}
    for scene in scenes:
        name = scene["scene_key"]
        if scene.get("inputs"):
            issues.append(
                issue(
                    "MATRIX_INPUT_SCOPE",
                    "独立脚本的矩阵数据须指定请求字段；变量池输入请改为字段覆盖或串联场景",
                    name,
                )
            )
        for override in scene.get("overrides", []):
            target = override["to"]
            key = target["step_key"]
            try:
                step = steps[(target["script_key"], key)]
                section, path, text = prepare_cell(step, override)
            except (KeyError, IndexError, ValueError):
                issues.append(
                    issue("MATRIX_FIELD_UNSUPPORTED", "原生矩阵无法无损写入此字段", name, key, target["path"])
                )
                continue
            matrices.setdefault(key, {}).setdefault(name, {})[(section, path)] = text
            if target["part"] == "body" and is_dataset_not_send_value(override["value"]):
                deletion_order[key, (section, path)] = override_order(override)
        for expectation in scene.get("expectations", []):
            key = expectation["step_key"]
            path = "@mcp.expected." + expectation["assertion_key"]
            matrices.setdefault(key, {}).setdefault(name, {})[("assert_body", path)] = json.dumps(
                expand_dataset_special_value(expectation["expected"]), ensure_ascii=False, separators=(",", ":")
            )
    if not matrices and not issues:
        issues.append(issue("MATRIX_EMPTY", "请为至少一个请求字段或断言提供场景数据"))
    result = {}
    for key, scene_cells in matrices.items():
        columns = list(dict.fromkeys(c for cells in scene_cells.values() for c in cells))
        # 编辑器按共享列顺序重建所有场景，任一场景删除的数组元素都须排在更大下标之后。
        columns.sort(key=lambda pair: deletion_order.get((key, pair), (0, 0, 0)))
        # UI分区列须按组排列；空的分区标志列属于数据源编辑器协议。
        keys = [
            (section, path)
            for section in DataSourceMatrixParser.SECTION_MARKS
            for sec, path in columns
            if sec == section
        ]
        header, ordered = ["场景"], []
        for group in DataSourceMatrixParser.SECTION_MARKS:
            header.append(group)
            ordered.append(None)
            for pair in keys:
                if pair[0] == group:
                    header.append(pair[1])
                    ordered.append(pair)
        rows = [header]
        payload = {}
        for scene in scenes:
            name = scene["scene_key"]
            cells = scene_cells.get(name, {})
            record = {section: {} for section in DataSourceMatrixParser.SECTION_MARKS}
            for section, path in keys:
                if (section, path) in cells:
                    record[section][path] = cells[section, path]
            payload[name] = record
            rows.append([name, *[cells.get(pair) if pair else None for pair in ordered]])
        result[key] = {"names": list(payload), "dataset": payload, "dataframe": rows}
    return result, issues


def attach_expectation_markers(trees: list[dict], draft: dict) -> None:
    """为拥有场景期望的原生规则保留无场景执行使用的默认值。

    :param trees: 编译的独立原生脚本
    :param draft: 草稿
    :return: 无
    """
    expected = {
        (v["script_key"], v["step_key"], v["assertion_key"])
        for scene in draft.get("scenarios", [])
        for v in scene.get("expectations", [])
    }
    for tree in trees:
        keys = {n: key for key, n in tree["numbers"].items()}
        stack = list(tree["steps"])
        while stack:
            node = stack.pop()
            for assertion in node.get("assert_validators", []):
                if (tree["script_key"], keys[node["step_no"]], assertion["name"]) in expected:
                    assertion["except_value"] = {
                        MARK: assertion["name"],
                        "default": assertion.get("except_value"),
                    }
            stack.extend(node.get("children", []))
            for arm in node.get("branch_items", []):
                stack.extend(arm.get("branch_children", []))


async def save_matrices(services: Any, case: Any, mapping: list[dict], matrices: dict, owner: str) -> dict:
    """在发布原生用例的事务内通过数据源服务保存矩阵及步骤指针。

    :param services: 业务服务
    :param case: 正式用例
    :param mapping: 原生步骤映射
    :param matrices: 已编译的矩阵
    :param owner: 当前账号
    :return: 正式步骤代码和矩阵摘要
    """
    checksums = {}
    if matrices:
        DataSourceService.ensure_case_allows_data_source(case)
    for row in mapping:
        data = matrices.get(row["step_key"])
        if data is None:
            continue
        entry = await services.data_source_curd.create_data_sources_from_parsed(
            case_id=case.id,
            case_code=case.case_code,
            step_id=row["step_id"],
            step_code=row["step_code"],
            parsed_data=data["dataset"],
            dataset_names=data["names"],
            dataframe=data["dataframe"],
            axis=0,
            created_user=owner,
        )
        await DataSourceService.sync_step_data_source_meta(
            services,
            case_id=case.id,
            step_code=row["step_code"],
            data_source_id=entry.id,
            file_name=None,
            file_desc="脚本场景矩阵",
        )
        checksums[row["step_code"]] = digest([entry.dataset_names, entry.dataset, entry.dataframe, entry.axis])
    return checksums
