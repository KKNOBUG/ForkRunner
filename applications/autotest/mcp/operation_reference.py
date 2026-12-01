"""冻结原生公共接口引用的唯一HTTP根步骤。"""

from contextvars import ContextVar

from .errors import ToolError
from .operation_policy import HTTP, check_slots

# 键使用宿主引用步骤ID，同一个公共接口的两次引用可以绑定不同环境。
FROZEN_REFERENCES: ContextVar[dict | None] = ContextVar("scriptrunner_mcp_frozen_references", default=None)


def checked_tree(roots: list[dict], project: int) -> tuple[list[dict], dict]:
    """构建用于准入检查的HTTP视图并保留实际原生引用壳。

    :param roots: 已有权限的完整原生树
    :param project: 当前宿主用例应用
    :return: 检查视图与宿主步骤对应的公共接口根
    """
    refs = {}

    def visit(node: dict) -> dict:
        """展开一个引用并保持其他控制结构的层次。

        :param node: 已加载的原生节点
        :return: 用于核验请求的节点
        """
        if node.get("step_type") == HTTP:
            return node
        if node.get("step_type") != "引用接口":
            return {
                **node,
                "children": [visit(c) for c in node.get("children") or []],
                "branch_items": [
                    {**b, "branch_children": [visit(c) for c in b.get("branch_children") or []]}
                    for b in node.get("branch_items") or []
                ],
            }
        inner = node.get("quote_steps") or []
        case = node.get("quote_case") or {}
        if (
            len(inner) != 1
            or not node.get("quote_case_id")
            or case.get("case_type") != "公共接口"
            or inner[0].get("case_id") != node["quote_case_id"]
            or inner[0].get("step_type") != HTTP
            or inner[0].get("request_project_id") != project
            or inner[0].get("quote_case_id")
            or node.get("children")
            or node.get("branch_items")
            or inner[0].get("children")
            or inner[0].get("branch_items")
            or inner[0].get("quote_steps")
        ):
            raise ToolError(
                "UNSUPPORTED_CAPABILITY",
                "执行失败, 公共接口引用须定位到所属应用中唯一的 HTTP 根步骤",
                {"step_id": node.get("step_id")},
            )
        actual = inner[0]
        fields = ("defined_variables", "extract_variables", "assert_validators")
        for name in fields:
            check_slots(node.get(name))
        refs[node["step_id"]] = (node["quote_case_id"], actual)
        # 真实引擎保留引用壳，变量覆盖与断言追加仍由原生引用执行器完成。
        return {
            **actual,
            "step_id": node["step_id"],
            **{name: [*(actual.get(name) or []), *(node.get(name) or [])] for name in fields},
        }

    return [visit(node) for node in roots], refs
