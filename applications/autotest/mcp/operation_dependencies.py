"""在确认过的同脚本绑定上验证本轮真实提取。"""

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from .operation_json import TYPES
from .draft_rules import template_values

# 每次原生用例、数据场景与轮次独享一份实际输出，其他入口保持原始行为。
ACTIVE_BINDINGS: ContextVar[Any] = ContextVar("mcp_active_bindings", default=None)


def dependency_rules(publication: dict, case_id: int, tree: Any) -> list[dict]:
    """将同脚本依赖绑定映射到正式步骤与循环结构。

    :param publication: 已发布的绑定
    :param case_id: 当前用例ID
    :param tree: 已授权原生树
    :return: 本次脚本中需核验的生产者和消费者
    """
    script = next((c for c in publication.get("cases", []) if c["case_id"] == case_id), None)
    if not script:
        return []
    codes = {s["step_key"]: s["step_code"] for s in script["step_map"]}
    loops = {}
    stack = [(step, ()) for step in tree.root_steps]
    while stack:
        step, ancestors = stack.pop()
        loops[step.step_code] = ancestors
        parent = ancestors + (step.step_code,) if step.step_type == "循环结构" else ancestors
        stack.extend((c, parent) for c in step.children or [])
        for branch in step.branch_items or []:
            stack.extend((c, parent) for c in branch.branch_children or [])
    result = []
    for b in publication.get("bindings", []):
        src, dest = b["from"], b["to"]
        if src.get("script_key") != script["script_key"] or dest["script_key"] != script["script_key"]:
            continue
        result.append(
            {
                "source": codes[src["step_key"]],
                "dest": codes[dest["step_key"]],
                "binding": b["binding_key"],
                "name": b["variable_name"],
                "type": b["value_type"],
                "scope": loops.get(codes[src["step_key"]], ()),
                "kind": src["source"].replace("_", " "),
                "expr": src["expr"] + (f"[{src['index']}]" if src.get("match") == "index" else ""),
            }
        )
    return result


@dataclass
class RunBindings:
    """本轮原生执行中的已验证输出。"""

    rules: list[dict]
    values: dict = field(default_factory=dict)

    def before(self, step_code: str, context: Any) -> None:
        """在消费请求发出前核对真实来源、作用域和类型。

        :param step_code: 即将执行的步骤代码
        :param context: 当前原生变量作用域
        :return: 无
        """
        for rule in self.rules:
            if rule["dest"] != step_code:
                continue
            key = (rule["binding"], tuple(context.step_cycle_index.get(s) for s in rule["scope"]))
            if key not in self.values:
                raise ValueError("执行阻断, 上游步骤未在本轮产生所需数据")
            current = context.get_variable(rule["name"])
            if type(current) is not type(self.values[key]) or current != self.values[key]:
                raise ValueError("执行阻断, 下游变量已被其他来源覆盖")

    def after(self, result: Any, context: Any) -> None:
        """只接纳同一步骤、规则和本次迭代产生的成功提取。

        :param result: 原生步骤真实结果
        :param context: 本次原生轮次信息
        :return: 无
        """
        for rule in self.rules:
            if rule["source"] != result.step_code:
                continue
            key = (rule["binding"], tuple(context.step_cycle_index.get(s) for s in rule["scope"]))
            self.values.pop(key, None)
            if result.success:
                matches = [
                    r["extract_value"]
                    for r in result.extract_variables
                    if r.get("success") is True
                    and r.get("name") == rule["name"]
                    and r.get("expr") == rule["expr"]
                    and r.get("source") == rule["kind"]
                ]
                if (
                    len(matches) == 1
                    and type(matches[0]) in TYPES[rule["type"]]
                    and not any("${" in text or "{{" in text for text in template_values(matches[0]))
                ):
                    self.values[key] = matches[0]
