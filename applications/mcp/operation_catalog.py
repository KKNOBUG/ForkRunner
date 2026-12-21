"""平台资源目录与权限过滤后的只读摘要。"""

import asyncio
from typing import Any

from .errors import ToolError
from .draft_rules import redact, value_type
from .operation_policy import STATIC_PATH
from .project_selection import matching_projects, project_question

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
        data.update({k: args[k] for k in ("case_code", "case_attr") if args.get(k)})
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
        has_more = len(rows) == size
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


async def context_query(args: dict, ctx: Any) -> dict:
    """恢复平台资产、草稿、任务或单次执行的上下文。

    :param args: 目录查询或精确标识
    :param ctx: 授权上下文
    :return: 相应资源的当前状态
    """
    from .operations import refresh_run, task_detail

    kind = args.get("kind")
    if kind in CATALOGS:
        return await list_native(kind, args, ctx)
    if kind == "case":
        lookup = {key: args[key] for key in ("case_id", "case_code") if args.get(key)}
        if len(lookup) != 1:
            raise ToolError("INVALID_ARGUMENT", "查询失败, 请指定唯一的用例标识")
        case = await ctx.api("GET", BASE + "case/get", params=lookup)
        await ctx.check_project(project_id(case["case_project"]))
        tree = await ctx.api("GET", BASE + "step/tree", params={"case_id": case["case_id"]})
        datasets = {}
        try:
            names = await ctx.api(
                "GET", BASE + "data_source/scene_names_by_case", params={"case_id": case["case_id"]}
            )
            datasets["selected_dataset_names"] = names.get("data_source_scene_name_set", [])
        except ToolError as exc:
            if exc.code != "FORBIDDEN":
                raise
        # 原生详情会省略审计字段，按正式主键从有读取权限的脚本列表补齐。
        if "created_user" not in case:
            try:
                rows = await ctx.api("POST", BASE + "case/search", json={"case_id": case["case_id"], "page_size": 10})
            except ToolError as exc:
                if exc.code != "FORBIDDEN":
                    raise
            else:
                if rows and rows[0].get("case_id") == case["case_id"]:
                    case.update(pick(rows[0], ("created_user",)))
        publication = await ctx.store.get("case_publication", str(case["case_id"]))
        entries = [
            pick(i, ("input_key", "value_type", "required")) for i in (publication or {}).get("inputs", [])
        ]
        return {
            "kind": kind,
            **pick(case, CATALOGS["cases"][3]),
            "inputs": entries,
            "uploads": (publication or {}).get("uploads", []),
            **pick(publication or {}, ("operator",)),
            **datasets,
            **page_items(tree_summary(tree, args.get("step_id")), args),
        }
    if kind == "task":
        task = await task_detail(ctx, args["task_id"])
        link = await ctx.store.get("task_link", str(args["task_id"]))
        return {
            "kind": kind,
            **(link or {}),
            **pick(task, CATALOGS["tasks"][3]),
            **pick(
                task,
                ("task_case_ids", "task_schedule_expr", "task_execute_mode", "config_hash", "dataset_enabled"),
            ),
        }
    if kind == "configs":
        await ctx.check_project(args["project_id"])
        rows = await ctx.api(
            "GET",
            BASE + "config/config_names",
            params={
                "project_id": args["project_id"],
                "env_type": "APP",
                **({"env_id": args["env_id"]} if args.get("env_id") else {}),
            },
        )
        result = {"kind": kind, **page_items([pick(r, ("config_name", "config_mode")) for r in rows], args)}
        if not rows:
            result["hint"] = ENVIRONMENT_HINT
        return result
    if kind == "run":
        return {"kind": kind, **await refresh_run(ctx, args["run_id"])}
    if kind == "capabilities" and args.get("family") == "functions":
        from .draft_generated import TYPES
        from .runtime.generators import generator_catalog

        native = await ctx.api("GET", BASE + "tool/get")
        # 网关和平台分批升级时，旧平台可能仍在返回专用函数。
        by_name = {row["value"].partition("(")[0]: row for row in [*native, *generator_catalog()]}
        funcs = [by_name[name] for name in sorted(by_name)]
        query = (args.get("query") or "").casefold()
        items = []
        for f in funcs:
            signature = f["value"]
            name = signature.partition("(")[0]
            if name in TYPES and query in (signature + " " + f.get("key", "")).casefold():
                items.append(
                    {
                        "id": name,
                        "label": name,
                        "signature": signature,
                        "result_type": TYPES[name],
                        "description": (f.get("key") or "").split("\n")[0],
                    }
                )
        return {"kind": kind, "family": "functions", "version": 1, **page_items(items, args)}
    if kind == "capabilities":
        return {
            "kind": kind,
            "version": 1,
            "items": [
                {
                    "id": "execution",
                    "label": "已登记HTTP功能测试",
                    "supported": [
                        "已保存脚本",
                        "公共HTTP接口引用",
                        "独立用例任务",
                        "跨用例链和链任务",
                        "定时启停",
                        "有界次数、条件、列表和字典循环",
                        "条件分支",
                        "等待",
                        "原生正文、业务请求头和断言数据场景",
                    ],
                    "requires": ["项目公共接口注册", "正式步骤ID与APP环境绑定"],
                    "unsupported": ["动态主机", "执行代码", "运行时文件读取", "传输层请求头覆写"],
                },
                {
                    "id": "drafts",
                    "label": "HTTP草稿与离线推断",
                    "supported": ["HTTP", "公共接口引用", "分支", "循环", "等待", "提取", "断言"],
                },
            ],
        }
    if kind == "chain":
        chain = await ctx.store.get("chain", args["chain_id"])
        if not chain:
            raise ToolError("NOT_FOUND", "查询失败, 串联方案不存在")
        await ctx.check_project(chain["project_id"])
        await asyncio.gather(
            *(ctx.api("GET", BASE + "case/get", params={"case_id": c["case_id"]}) for c in chain["cases"])
        )
        return {
            "kind": kind,
            **pick(chain, ("chain_id", "project_id", "publication_id", "revision", "status")),
            "cases": [pick(c, ("case_id", "case_code", "script_key")) for c in chain["cases"]],
            "scenarios": [pick(s, ("scene_key", "name")) for s in chain.get("scenarios", [])],
            "bindings": [pick(b, ("binding_key", "from", "to", "value_type")) for b in chain["bindings"]],
        }
    if kind in {"drafts", "chains"}:
        rows = await ctx.store.list("draft" if kind == "drafts" else "chain")
        if args.get("project_id"):
            rows = [r for r in rows if r.get("project_id") == args["project_id"]]
        projects = sorted({r["project_id"] for r in rows})
        checks = await asyncio.gather(*(ctx.check_project(i) for i in projects), return_exceptions=True)
        allowed = set()
        for project, result in zip(projects, checks):
            if isinstance(result, ToolError) and result.code in {"FORBIDDEN", "NOT_FOUND"}:
                continue
            if isinstance(result, BaseException):
                raise result
            allowed.add(project)
        return {
            "kind": kind,
            **page_items(
                [
                    pick(r, ("draft_id", "chain_id", "project_id", "state", "revision", "status"))
                    for r in rows
                    if r["project_id"] in allowed
                ],
                args,
            ),
        }
    if kind in {"draft", "observation"}:
        from .drafts import get_draft, preview

        draft = await get_draft(ctx, args["draft_id"], args.get("revision"))
        if kind == "draft":
            return {"kind": kind, "snapshot": redact(draft), "preview": preview(draft)}
        matches = [
            row
            for row in draft.get("observations", [])
            if row.get("observation_id") == args.get("observation_id")
        ]
        if not matches:
            raise ToolError("NOT_FOUND", "查询失败, 未找到观察记录")
        source = matches[0]["source"]
        fields = []
        for label, envelope, name in (
            ("request_json", "request", "body"),
            ("response_json", "response", "body"),
            ("request_headers", "request", "headers"),
            ("response_headers", "response", "headers"),
            ("response_status", "response", "status"),
        ):
            if name not in (source.get(envelope) or {}):
                continue
            stack = [("$", source[envelope][name])]
            while stack:
                path, value = stack.pop()
                fields.append({"source": label, "expr": path, "value_type": value_type(value), "present": True})
                if isinstance(value, dict):
                    stack.extend((path + "." + k, v) for k, v in reversed(value.items()))
                if isinstance(value, list):
                    stack.extend((f"{path}[{i}]", v) for i, v in reversed(list(enumerate(value))))
        return {"kind": kind, **page_items([r for r in fields if (args.get("query") or "") in r["expr"]], args)}
    raise ToolError("UNSUPPORTED_CAPABILITY", "查询失败, 当前不支持该资源类别")
