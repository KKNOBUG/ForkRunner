"""在原生变量作用域内编译及演算结构化生成值。"""

from datetime import datetime, timedelta
import re
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from common.generate_utils import GENERATE

from .rules import MISSING, digest, issue, step_entries, target_slot, value_type
from applications.mcp.errors import ToolError
from applications.mcp.runtime.generators import GENERATORS, valid_generator

TYPES = {
    "generate_uuid": "string",
    "generate_random_string": "string",
    "generate_datetime": "string",
    "generate_datetime_milliseconds": "string",
    "generate_epoch_milliseconds": "integer",
    "generate_random_int": "integer",
    "generate_random_float": "number",
}


def call_text(value: dict) -> str:
    """将经过校验的函数编译为字面量关键字参数表达式。

    :param value: 生成值声明
    :return: 原生函数占位符
    """
    args = ", ".join(f"{key}={arg!r}" for key, arg in sorted(value.get("kwargs", {}).items()))
    name = value["function"]
    prefix = "mcp_" if name in GENERATORS else ""
    return "${" + prefix + name + "(" + args + ")}"


def generated_issues(script: dict) -> list[dict]:
    """核验函数签名、物化位置与消费者控制路径。

    :param script: 草稿脚本
    :return: 生成声明诊断
    """
    issues, keys, used = [], set(), set()
    names = {v["key"] for v in script.get("session_variables", [])}
    entries = {step["step_key"]: (n, step, scope) for n, (_, step, scope) in enumerate(step_entries([script]))}
    for value in script.get("generated_values", []):
        key, name = value["value_key"], value.get("variable_name") or value["value_key"]
        if key in keys or name in names or name.startswith("mcp_local_"):
            issues.append(issue("DUPLICATE_GENERATOR", "生成值或变量名重复", key))
        keys.add(key)
        names.add(name)
        kw = value.get("kwargs", {})
        if (
            not valid_generator(value["function"], kw)
            or value["result_type"] != TYPES.get(value["function"])
            or any("}" in str(arg) for arg in kw.values())
        ):
            issues.append(issue("UNSUPPORTED_GENERATOR", "函数、输出类型或字面量参数未受支持", key))
        evaluation = value["evaluation"]
        where, first = evaluation["when"], entries.get(evaluation.get("step_key"))
        if (
            where == "case_start"
            and first
            or where != "case_start"
            and (not first or first[1]["kind"] != "http" or first[1].get("skipped"))
        ):
            issues.append(issue("GENERATOR_SCOPE", "生成位置须为可执行的HTTP步骤或脚本初始化", key))
        if where == "field_read" and (len(value["targets"]) != 1 or value.get("variable_name")):
            issues.append(issue("GENERATOR_SCOPE", "字段调用只支持单一消费位置", key))
        for dest in value["targets"]:
            target = entries.get(dest["step_key"])
            if (
                not target
                or target[1]["kind"] != "http"
                or first
                and (
                    first[0] > target[0]
                    or target[2][: len(first[2])] != first[2]
                    or where == "field_read"
                    and target != first
                )
            ):
                issues.append(issue("GENERATOR_SCOPE", "生成值对目标步骤不可达", key, dest["step_key"]))
                continue
            try:
                target_slot(target[1].get("request", {}), dest)
            except ValueError as exc:
                issues.append(issue("GENERATOR_TARGET", str(exc), key, dest["path"]))
            ident = (
                dest["step_key"],
                dest["part"],
                dest["path"].lower() if dest["part"] == "header" else dest["path"],
            )
            if ident in used:
                issues.append(issue("DUPLICATE_TARGET", "生成值目标重复", key))
            used.add(ident)
    for _, step, _ in step_entries([script]):
        for assertion in step.get("assertions", []):
            ref = assertion.get("expected_from")
            if ref and ("expected" in assertion or ref.get("value_key") not in keys):
                issues.append(issue("INVALID_ASSERTION", "断言生成值缺失或与固定期望重复", step["step_key"]))
            if ref:
                generated = next(
                    (v for v in script.get("generated_values", []) if v["value_key"] == ref.get("value_key")),
                    None,
                )
                if generated and generated["evaluation"]["when"] == "field_read":
                    issues.append(
                        issue("GENERATOR_SCOPE", "断言引用的生成值须有独立物化位置", step["step_key"])
                    )
    return issues


def materialize(script: dict) -> None:
    """在脚本副本上写入原生变量、请求模板和提取规则。

    :param script: 已完成发布校验的脚本副本
    :return: 无
    """
    steps = {s["step_key"]: s for _, s, _ in step_entries([script])}
    for value in script.get("generated_values", []):
        name = value.get("variable_name") or value["value_key"]
        first = value["evaluation"].get("step_key")
        when = value["evaluation"]["when"]
        call = call_text(value)
        numeric_call = (
            ("$" + "{mcp_generate_" + value["result_type"] + ":" + call[2:-1] + "}")
            if value["result_type"] in ("integer", "number")
            else call
        )
        local = "mcp_local_" + digest([script["script_key"], value["value_key"]])[:20]
        if when == "case_start":
            script.setdefault("session_variables", []).append({"key": name, "value": numeric_call})
        elif when == "step_enter":
            producer = steps[first]
            producer.setdefault("_defined", []).append({"key": local, "value": numeric_call})
            producer.setdefault("_exports", []).append({"name": name, "source": "变量池", "scope": "SOME", "expr": "$." + local})
        for dest in value["targets"]:
            key = local if when == "step_enter" and first == dest["step_key"] else name
            parent, field = target_slot(steps[dest["step_key"]]["request"], dest)
            expression = (
                f"mcp_json_{value['result_type']}({key})"
                if dest["part"] == "body" and value["result_type"] != "string"
                else key
            )
            parent[field] = (
                (numeric_call if dest["part"] == "body" else call)
                if when == "field_read"
                else "$" + "{" + expression + "}"
            )
        for step in steps.values():
            for rule in step.get("assertions", []):
                if (rule.get("expected_from") or {}).get("value_key") == value["value_key"]:
                    key = local if when == "step_enter" and first == step["step_key"] else name
                    rule["expected"] = "$" + "{" + key + "}"


def fixture_value(value: dict, fixtures: Any, script: str, scene: str, iteration: tuple[int, ...] = ()) -> Any:
    """取得确定性生成测试值或按固定时钟计算时间。

    :param value: 声明
    :param fixtures: 本次离线验证的测试数据
    :param script: 脚本键
    :param scene: 场景键
    :param iteration: 从一开始的循环路径
    :return: 已校验的生成值或缺失标记
    """
    kwargs = value.get("kwargs", {})
    name = value["function"]
    matches = [
        f
        for f in fixtures.values
        if f.script_key == script
        and f.scene_key == scene
        and tuple(f.iteration_path) == iteration
        and f.occurrence == 0
        and f.value_key == value["value_key"]
    ]
    if len(matches) > 1:
        raise ToolError("INVALID_ARGUMENT", "生成测试值重复")
    if matches:
        result = matches[0].value
        valid = value_type(result) == value["result_type"]
        if valid and name == "generate_random_int":
            valid = kwargs.get("min_", 1) <= result <= kwargs.get("max_", 100)
        if valid and name == "generate_random_float":
            digits = kwargs.get("num_", 2)
            valid = round(kwargs.get("min_", 1), digits) <= result <= round(
                kwargs.get("max_", 100), digits
            ) and result == round(result, digits)
        if valid and name == "generate_random_string":
            valid = len(result) == kwargs.get("length", 10) and set(result) <= set(
                kwargs.get("alphabet", "0123456789")
            )
        if valid and name == "generate_uuid":
            try:
                identifier = UUID(result)
                valid = identifier.version == 4 and str(identifier) == result
            except ValueError:
                valid = False
        if not valid:
            raise ToolError("INVALID_ARGUMENT", "生成测试值与函数约束不一致", {"value_key": value["value_key"]})
        return result
    if not fixtures.clock_at or name not in {
        "generate_datetime",
        "generate_datetime_milliseconds",
        "generate_epoch_milliseconds",
    }:
        return MISSING
    try:
        now = datetime.fromisoformat(fixtures.clock_at)
        if now.utcoffset() is None:
            raise ValueError("时钟缺少时区偏移")
        if fixtures.timezone:
            now = now.astimezone(ZoneInfo(fixtures.timezone))
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ToolError("INVALID_ARGUMENT", "离线时钟或时区无效") from exc
    if name == "generate_epoch_milliseconds":
        return int(now.timestamp() * 1000) // kwargs.get("divisor", 1)
    fmt = kwargs.get("fmt", "%Y%m%d%H%M%S%f")
    if isinstance(fmt, int):
        fmt = GENERATE.formats[fmt]
    if name == "generate_datetime_milliseconds":
        fmt = re.sub(
            r"%%|%f", lambda match: "%%" if match[0] == "%%" else f"{now.microsecond // 1000:03d}", fmt
        )
    elif not kwargs.get("is_microsecond"):
        now = now.replace(microsecond=0)
    return (now + timedelta(days=kwargs.get("day", 0))).replace(tzinfo=None).strftime(fmt)
