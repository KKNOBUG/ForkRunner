"""在有限步数内推演确定的分支和循环。"""

from collections.abc import Iterator
from typing import Any

from applications.autotest.services.autotest_runtime.exchange.assert_compare import AssertionCompare
from .rules import MISSING, VARIABLE
from applications.mcp.errors import ToolError


def condition_value(value: Any, variables: dict) -> Any:
    """解析离线验证中已知的条件值。

    :param value: 条件操作数
    :param variables: 当前场景中的已知变量
    :return: 字面量、变量值或缺失标记
    """
    if not isinstance(value, str) or "$" + "{" not in value:
        return value
    # JMeter字符串比较在两侧添加等号，避免原生比较器将文本转为数值。
    match = VARIABLE.fullmatch(value.removeprefix("="))
    if not match or match[1] not in variables:
        return MISSING
    actual = variables[match[1]]
    return f"={actual}" if value.startswith("=") else actual


def branch_state(branch: dict, variables: dict) -> bool | None:
    """使用原生比较器判断可确定的分支。

    :param branch: 当前分支
    :param variables: 场景输入和固定初始值
    :return: 是否命中或条件未知
    """
    if branch["type"] == "else":
        return True
    condition = branch.get("condition") or {}
    actual = condition_value(condition.get("condition_expr"), variables)
    expected = condition_value(condition.get("condition_value"), variables)
    if actual is MISSING or expected is MISSING or not condition.get("condition_compare"):
        return None
    try:
        return AssertionCompare.compare_assertion(actual, condition["condition_compare"], expected)
    except (ValueError, TypeError):
        return None


def scene_steps(scripts: list[dict], inputs: dict) -> Iterator[tuple[dict, dict, tuple[int, ...], bool, dict]]:
    """展开本场景确定的控制路径并标记不确定的步骤。

    :param scripts: 有序脚本
    :param inputs: 本场景显式输入
    :return: 脚本、步骤、从一开始的迭代路径、路径不确定标志及本脚本的场景变量
    """
    visited = 0
    for script in scripts:
        variables = {
            v["key"]: v["value"]
            for v in script.get("session_variables", [])
            if condition_value(v["value"], {}) is not MISSING
        }
        variables.update(inputs)
        stack = [(step, (), False) for step in reversed(script.get("steps", []))]
        while stack:
            step, path, unknown = stack.pop()
            if step.get("skipped"):
                continue
            visited += 1
            if visited > 4096:
                raise ToolError("VALIDATION_FAILED", "离线演算展开的步骤超过4096项")
            # 验证器在遍历恢复前回填本步提取值，后续分支读取同一份场景变量。
            yield script, step, path, unknown, variables
            if step["kind"] == "if":
                alternatives = []
                for branch in step.get("branches", []):
                    hit = branch_state(branch, variables)
                    if hit is False:
                        continue
                    unknown = unknown or hit is None
                    alternatives.extend((child, path, unknown) for child in branch.get("steps", []))
                    if hit:
                        break
                stack.extend(reversed(alternatives))
            if step["kind"] == "loop":
                loop = step.get("loop") or {}
                count = loop.get("count") if loop.get("mode") in ("count", "次数循环") else None
                if type(count) is not int or not 1 <= count <= 100:
                    stack.extend((child, path, True) for child in reversed(step.get("children", [])))
                else:
                    for index in reversed(range(1, count + 1)):
                        stack.extend(
                            (child, path + (index,), unknown) for child in reversed(step.get("children", []))
                        )
