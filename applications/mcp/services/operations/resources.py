"""查询平台资源列表并生成经过权限过滤的摘要。"""

from typing import Any

from applications.mcp.errors import ToolError
from applications.mcp.services.project_selection import matching_projects, project_question
from .policy import STATIC_PATH


BASE = "/yk/autotest/"
ENVIRONMENT_HINT = (
    "未查到匹配配置也可继续建稿。调用 prepare_script 传 env_name 和完整请求地址，"
    "由草稿匹配配置。若需要新增，询问用户配置名称并确认后提交 environment_answer。"
)
# 按原生目录指定过滤字段与允许向模型展示的元数据。
CATALOGS = {
    "projects": (
        "project/search",
        "project_name",
        "project_id",
        ("project_id", "project_name", "project_mark", "project_code"),
    ),
    "environments": (
        "env/search_page",
        "env_name",
        "project_id",
        ("env_id", "env_name", "env_type", "project_id"),
    ),
    "tags": (
        "tag/search",
        "tag_name",
        "tag_project",
        ("tag_id", "tag_code", "tag_name", "tag_mode", "tag_project"),
    ),
    "cases": (
        "case/search",
        "case_name",
        "case_project",
        (
            "case_id",
            "case_code",
            "case_name",
            "case_project",
            "case_attr",
            "case_type",
            "created_user",
            "case_version",
            "case_state",
        ),
    ),
    "tasks": (
        "task/search",
        "task_name",
        "task_project",
        ("task_id", "task_code", "task_name", "task_project", "task_enabled", "devops_publish_run", "last_execute_state"),
    ),
}
CATALOGS["assets"] = CATALOGS["cases"]
TREE_FIELDS = (
    "step_id",
    "step_code",
    "step_name",
    "step_type",
    "step_is_skipped",
    "request_method",
    "request_args_type",
    "request_config_mode",
    "request_project_id",
    "loop_mode",
    "loop_maximums",
    "wait",
)


def project_id(value: int | dict) -> int:
    """读取原生响应的应用主键。

    :param value: 应用整数或摘要
    :return: 应用ID
    """
    return value["project_id"] if isinstance(value, dict) else value


def pick(row: dict, fields: tuple) -> dict:
    """选取允许返回的原生字段。

    :param row: 平台记录
    :param fields: 输出白名单
    :return: 脱敏记录
    """
    selected = {key: row[key] for key in fields if key in row}
    if selected.get("case_project"):
        selected["case_project"] = project_id(selected["case_project"])
    return selected


def paged(args: dict, ceiling: int = 100) -> tuple[int, int]:
    """解析支持稳定排序的页游标。

    :param args: 工具参数
    :param ceiling: 每页上限
    :return: 页号与数量
    """
    cursor, size = str(args.get("cursor", "1")), args.get("limit", 20)
    if (
        not cursor.isascii()
        or not cursor.isdigit()
        or len(cursor) > 8
        or int(cursor) < 1
        or type(size) is not int
        or not 1 <= size <= ceiling
    ):
        raise ToolError("INVALID_ARGUMENT", "查询失败, 分页参数无效")
    return int(cursor), size


def page_items(items: list, args: dict) -> dict:
    """分页返回内存中的目录。

    :param items: 可见记录
    :param args: 分页参数
    :return: 当前页及下一页游标
    """
    page, size = paged(args)
    return {
        "items": items[(page - 1) * size : page * size],
        "next_cursor": str(page + 1) if page * size < len(items) else None,
    }


def tree_summary(tree: list, parent: int | None = None) -> list:
    """抽取原生步骤与分支位置并限制引用展示范围。

    :param tree: 已授予读取权限的原生步骤树
    :param parent: 可选步骤筛选ID
    :return: 扁平有序的父子关系
    """
    result = []
    stack = [(node, None, None) for node in reversed(tree)]
    while stack:
        node, parent_id, branch = stack.pop()
        if not node.get("step_id"):
            continue
        row = {**pick(node, TREE_FIELDS), "parent_id": parent_id, "branch": branch}
        path = node.get("request_url") or ""
        if STATIC_PATH.fullmatch(path):
            row["path"] = path
        row["assertions"] = [
            pick(r, ("name", "source", "expr", "operation")) for r in node.get("assert_validators") or []
        ]
        row["extracts"] = [
            {**pick(r, ("name", "source", "expr")), "scope": r.get("scope") or "SOME"}
            for r in node.get("extract_variables") or []
        ]
        if parent is None or row["step_id"] == parent or parent_id == parent:
            result.append(row)
        if node.get("quote_case_id"):
            row["reference"] = True
        stack.extend((child, node["step_id"], None) for child in reversed(node.get("children") or []))
        for branch_info in reversed(node.get("branch_items") or []):
            stack.extend(
                (child, node["step_id"], branch_info["branch_type"])
                for child in reversed(branch_info.get("branch_children") or [])
            )
    return result


async def list_native(kind: str, args: dict, ctx: Any) -> dict:
    """通过现有RBAC查询目录与授权范围内的字段。

    :param kind: 资源类型
    :param args: 筛选及分页参数
    :param ctx: 授权上下文
    :return: 精简列表
    """
    page, size = paged(args)
    path, name, project_filter, fields = CATALOGS[kind]
    # 原生部分分页下限为10；切分为稳定的偏移窗口以保留小页的完整结果。
    native_size = max(size, 10)
    offset = (page - 1) * size
    start, skip = divmod(offset, native_size)
    data = {"page_size": native_size, "order": ["id"]}
    if args.get("project_id"):
        await ctx.check_project(args["project_id"])
        data[project_filter] = args["project_id"]
    project_query = (args.get("query") or "").strip() if kind == "projects" else ""
    if kind != "projects" and args.get("query"):
        data[name] = args["query"]
    if kind in {"cases", "assets"}:
        data.update({k: args[k] for k in ("case_id", "case_code", "case_attr") if args.get(k)})
        if args.get("tag_ids"):
            data["case_tags"] = args["tag_ids"]
        data["case_types"] = (
            ["公共接口"]
            if kind == "assets"
            else ([args["case_type"]] if args.get("case_type") else ["用户脚本", "公共脚本"])
        )
    if project_query:
        matches, reason = await matching_projects(ctx, project_query, args.get("project_id"))
        # 拼写建议和示例不能伪装成搜索命中，避免智能体把第一项当成用户选择。
        if reason in {"not_found", "similar", "no_visible"}:
            empty = {"kind": kind, "items": [], "next_cursor": None}
            if page == 1:
                empty["question"] = project_question(matches, reason)
            return empty
        rows = matches[offset : offset + size]
        has_more = offset + size < len(matches)
    else:
        rows = await ctx.api("POST", BASE + path, json={**data, "page": start + 1})
        if skip + size > native_size and len(rows) == native_size:
            rows += await ctx.api("POST", BASE + path, json={**data, "page": start + 2})
        rows = rows[skip : skip + size]
        has_more = len(rows) == size and "case_id" not in data
        reason = "missing" if rows else "no_visible"
    visible = []
    for row in rows:
        record = pick(row, fields)
        visible.append({**record, "id": row.get(fields[0]), "label": row.get(name)})
    result = {"kind": kind, "items": visible, "next_cursor": str(page + 1) if has_more else None}
    if kind == "environments" and not visible and page == 1:
        result["hint"] = ENVIRONMENT_HINT
    if kind == "projects" and not args.get("project_id") and reason != "exact" and (rows or page == 1):
        result["question"] = project_question(rows, reason)
    return result
