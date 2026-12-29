"""核对JMeter的具名CSV依赖并静态物化可定位的有限数据行。"""

import csv
from collections.abc import Iterator
from copy import deepcopy
import io
import re
from lxml import etree
from applications.autotest.services.autotest_runtime.datagram.value_adapter import (
    expand_dataset_special_value, is_dataset_not_send_value,
)
from applications.mcp.services.drafts.scenarios import apply_override, safe_override
from applications.mcp.services.imports.result import Conversion, sensitive_name

_KEY = re.compile(r"[a-zA-Z][A-Za-z_0-9]{0,63}\Z")


class CsvNeedsInput(ValueError):
    """保存待人工配置的CSV语义差异。"""


def _csv_fields(request: dict) -> Iterator[tuple[dict, str, bool]]:
    """定位可按原字符串传递的请求头、查询与表单字段。

    :param request: HTTP草稿请求
    :return: 字段所属容器、键与请求头标记
    """
    for channel in ("query", "headers"):
        fields = request[channel]
        for key in tuple(fields):
            yield fields, key, channel == "headers"
    if request["body_kind"] == "form_urlencoded":
        for item in request["body"]:
            yield item, "value", False


def _row_request(
    request: dict, selected: dict[str, list[str]], columns: list[str], index: int, markers: set[str],
) -> list[dict]:
    """为一行CSV生成独立的请求字段和变量。

    :param request: 当前行的请求副本
    :param selected: 引用列的原文数据
    :param columns: 原始列顺序
    :param index: 当前数据行下标
    :param markers: 本次启用的平台标记原文
    :return: 普通文本字段引用的行变量
    """
    variables = {}
    for fields, path, is_header in _csv_fields(request):
        value = fields[path]
        if not value.startswith("${"):
            continue
        col = value[2:-1]
        cell = selected[col][index]
        if cell in markers:
            apply_override(fields, path, "header" if is_header else "query", cell)
            continue
        # 普通文本保留原变量传递方式，避免把类似JSON的内容重新解释为结构。
        key = f"csv_r{index + 1}_c{columns.index(col) + 1}"
        fields[path] = "${" + key + "}"
        variables[col] = {"key": key, "value": cell}
    if request["body_kind"] == "form_urlencoded":
        request["body"] = [item for item in request["body"] if "value" in item]
    return [variables[col] for col in columns if col in variables]


def _apply_csv_rows(
    element: etree._Element,
    columns: list[str],
    rows: list[list[str]],
    lines: list[tuple[int, int]],
    file_id: str,
    issues: list[dict],
    result: Conversion,
    csv_special_values: bool,
) -> tuple[int, set[int]]:
    """将单线程有限轮次中的确定数据写入原生变量或列表循环。

    :param element: CSV组件
    :param columns: 原始列名
    :param rows: 已核对行宽的前六十四行
    :param lines: 各数据行在依赖文件中的物理行区间
    :param file_id: 依赖附件句柄
    :param issues: 原生预览诊断
    :param result: 转换结果
    :param csv_special_values: 按平台规则解释CSV特殊值
    :return: 已映射轮数与由此消除的原生诊断下标
    """
    tree = element.getparent()
    group = tree.getprevious()
    if group is None or group.tag != "ThreadGroup" or len(result.scripts) != 1:
        raise CsvNeedsInput("CSV 需直接关联到单个标准线程组")
    components = [node.tag for node in tree[::2] if node.get("enabled", "true").lower() != "false"]
    if sorted(components) != ["CSVDataSet", "HTTPSamplerProxy"]:
        raise CsvNeedsInput("同一线程组包含多采样器或其他控制组件")
    script = result.scripts[0]
    if len(script["steps"]) != 1 or script["steps"][0]["kind"] != "http" or script["session_variables"]:
        raise CsvNeedsInput("需要核对初始变量与采样器作用域")
    props = {p.get("name"): p.text or "" for p in group}
    loops = group.findtext(
        "elementProp[@name='ThreadGroup.main_controller']/*[@name='LoopController.loops']", "1"
    )
    if (
        props.get("ThreadGroup.num_threads", "1") != "1"
        or props.get("ThreadGroup.scheduler", "false") != "false"
        or props.get("ThreadGroup.on_sample_error", "continue") not in {"", "continue"}
        or not re.fullmatch(r"[1-9][0-9]?", loops)
    ):
        raise CsvNeedsInput("线程数、调度、错误策略或主循环次数需要补配")
    count = int(loops)
    # 此子集不会读取EOF，不依赖回卷或停止线程策略。
    if (
        len(rows) < count
        or len(columns) != len(set(columns))
        or not all(_KEY.fullmatch(col) for col in columns)
    ):
        raise CsvNeedsInput("有限行数、EOF 行为或列名无法直接映射")
    step = script["steps"][0]
    request = step.get("request")
    if (
        not request
        or request["body_kind"] not in {"none", "form_urlencoded"}
        or step.get("extracts")
        or len(step["assertions"]) != 2
    ):
        raise CsvNeedsInput("请求正文、响应提取或断言需要核对后生成场景")
    used = set()
    header_columns = {}
    for fields, path, is_header in _csv_fields(request):
        value = fields[path]
        if "${" not in value:
            continue
        key = value[2:-1]
        if value != "${" + key + "}" or key not in columns:
            raise CsvNeedsInput("请求含整字段引用以外的运行表达式")
        used.add(key)
        if is_header:
            header_columns[path] = key
    selected = {col: [row[index] for row in rows[:count]] for index, col in enumerate(columns) if col in used}
    if any(sensitive_name(col) or any("${" in val for val in values) for col, values in selected.items()):
        raise CsvNeedsInput("CSV 凭证列或含平台表达式的值需由受控配置提供")
    markers = {
        cell for values in selected.values() for cell in values
        if is_dataset_not_send_value(cell) or expand_dataset_special_value(cell) is not cell
    } if csv_special_values else set()
    for name, col in header_columns.items():
        for val in selected[col]:
            if val in markers:
                if not safe_override({"part": "header", "path": name}, val):
                    raise CsvNeedsInput("CSV 特殊值不能覆盖目标或传输请求头")
            elif not re.fullmatch(r"[ -~]*", val) or val != val.strip():
                raise CsvNeedsInput("CSV 请求头含不可直接还原的字符或空白")
    changing = [col for col, values in selected.items() if len(set(values)) > 1]
    resolved = set()
    for i, notice in enumerate(issues):
        code, message = notice["code"], notice["message"]
        if (
            code == "RUNTIME_SOURCE"
            and "CSVDataSet" in message
            or code == "THREAD_GROUP_SETTINGS"
            or code == "VARIABLE_SOURCE_MISSING"
            and any(f"[{name}]" in message for name in used)
        ):
            resolved.add(i)
        elif code not in {"SAVE_CONFIG_REQUIRED", "CASE_TAGS_REQUIRED"}:
            raise CsvNeedsInput("采样器还有待确认的转换项")
    if len(changing) > 1 or markers:
        # 删除字段会改变不同迭代的请求结构，不能共用同一个循环模板。
        if sum(cell not in markers for values in selected.values() for cell in values) > 128:
            raise CsvNeedsInput("选取的数据超过草稿的 128 个初始变量上限")
        expanded = []
        for i in range(count):
            copied = deepcopy(step)
            copied["skipped"] = False
            copied["step_key"] = step["step_key"] if i == 0 else f"{step['step_key']}_row_{i + 1}"
            copied["name"] = f"{step['name'][:220]} · CSV 第 {i + 1} 行"
            variables = _row_request(copied["request"], selected, columns, i, markers)
            expanded.append(copied)
            script["session_variables"].extend(variables)
            result.record(
                {"file_id": file_id, "line_start": lines[i][0], "line_end": lines[i][1]},
                "mapped",
                "CSV_ROW_STEP",
                "已按来源迭代生成顺序请求",
                [copied["step_key"]],
                data_row=i + 1,
                step_key=copied["step_key"],
            )
        script["steps"] = expanded
        return count, resolved
    dynamic = changing[0] if changing else None
    stable = [{"key": col, "value": values[0]} for col, values in selected.items() if col != dynamic]
    if count > 1:
        index_name = f"csv_index_{result.source_prefix}1"
        data_name = f"csv_rows_{result.source_prefix}1"
        if {index_name, data_name} & used:
            raise CsvNeedsInput("来源变量名与循环内部变量冲突")
        config = {"mode": "count", "count": count, "index_var": index_name, "on_error": "continue"}
        if dynamic:
            stable.append({"key": data_name, "value": selected[dynamic]})
            config = {
                "mode": "list",
                "iterable": "${" + data_name + "}",
                "value_var": dynamic,
                "index_var": index_name,
                "on_error": "continue",
            }
        script["steps"] = [
            {
                "step_key": script["script_key"] + "_csv_loop",
                "name": "CSV 行迭代",
                "kind": "loop",
                "loop": config,
                "children": [step],
            }
        ]
    script["session_variables"].extend(stable)
    step["skipped"] = False
    return count, resolved


def csv_inventory(
    root: etree._Element, files: dict[str, tuple[str, bytes]], result: Conversion, native_issues: list[dict],
    csv_special_values: bool = False,
) -> set[int]:
    """核对启用的CSV依赖并登记待确认的数据集行为。

    :param root: 已通过原生校验的测试计划
    :param files: 上传者显式绑定的附件
    :param result: 转换结果
    :param native_issues: 原生解析诊断
    :param csv_special_values: 按平台规则解释CSV特殊值
    :return: 已通过有限迭代转换消除的原生诊断下标
    """
    ignored = set()
    elements = root.xpath("//*[local-name()='CSVDataSet' or @testclass='CSVDataSet']")
    for index, element in enumerate(elements, 1):
        containers = [element, *(tree.getprevious() for tree in element.iterancestors("hashTree"))]
        if any(node is not None and node.get("enabled", "true").lower() == "false" for node in containers):
            continue
        props = {child.get("name"): child.text or "" for child in element}
        logical = props.get("filename", "").strip()
        source = {"tree_path": f"CSVDataSet[{index}]"}
        if logical not in files:
            result.record(
                source,
                "config_needed",
                "MISSING_DEPENDENCY",
                "缺少 CSV 附件，请按逻辑名称补传或修订范围",
                [],
                dependency_name=logical if re.fullmatch(r"[\w.-]{1,160}", logical) else None,
            )
            continue
        file_id, content = files[logical]
        delim = props.get("delimiter", ",") or ","
        delim = "\t" if delim == r"\t" else delim
        encoding = (props.get("fileEncoding") or "utf-8-sig").lower()
        try:
            if encoding not in {"utf-8", "utf-8-sig", "utf8"} or len(delim) != 1:
                raise ValueError
            stream = io.StringIO(content.decode(encoding), newline="")
            header_lines = 0
            if props.get("variableNames"):
                columns = props["variableNames"].split(",")
                if props.get("ignoreFirstLine") == "true":
                    next(stream)
                    header_lines = 1
            else:
                # JMeter首行列名按CSV引号解析，显式列名始终使用逗号分隔。
                columns = next(csv.reader([next(stream)], delimiter=delim, strict=True))
                header_lines = 1
            columns = [col.strip() for col in columns]
            reader = csv.reader(
                stream,
                delimiter=delim,
                strict=True,
                quoting=csv.QUOTE_MINIMAL if props.get("quotedData", "false") == "true" else csv.QUOTE_NONE,
            )
            if not 1 <= len(columns) <= 128 or len(set(columns)) != len(columns) or not all(columns):
                raise ValueError
            count = 0
            rows = []
            lines = []
            first = header_lines + 1
            for row in reader:
                count += 1
                if len(row) != len(columns) or count > 10000:
                    raise ValueError
                if count <= 64:
                    rows.append(row)
                    lines.append((first, header_lines + reader.line_num))
                first = header_lines + reader.line_num + 1
        except (UnicodeDecodeError, StopIteration, csv.Error, ValueError):
            result.record(
                source, "unsupported", "INVALID_CSV", "CSV 编码、列名、行宽或大小不符合可转换范围", []
            )
            continue
        evidence = {"dependency_file_id": file_id, "row_count": count, "column_count": len(columns)}
        try:
            if len(elements) != 1:
                raise CsvNeedsInput("多份 CSV 的行共享关系需要补配")
            mapped, resolved = _apply_csv_rows(
                element, columns, rows, lines, file_id, native_issues, result, csv_special_values,
            )
        except CsvNeedsInput as reason:
            result.record(
                source,
                "config_needed",
                "CSV_SCENARIO_REQUIRED",
                str(reason),
                [s["script_key"] for s in result.scripts],
                **evidence,
            )
        else:
            ignored.update(resolved)
            result.record(
                source,
                "mapped",
                "CSV_ROWS",
                "已按单线程的有限迭代映射 CSV 数据行",
                [result.scripts[0]["script_key"]],
                selected_rows=mapped,
                **evidence,
            )
    return ignored
