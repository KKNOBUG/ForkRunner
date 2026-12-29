"""平台资源目录与权限过滤后的只读摘要。"""

import asyncio
from typing import Any

from applications.mcp.errors import ToolError
from applications.mcp.services.drafts.rules import redact, value_type
from .resources import BASE, CATALOGS, ENVIRONMENT_HINT, list_native, page_items, pick, project_id, tree_summary
from .runs import chain_detail, refresh_run, task_detail


async def _case_detail(args: dict, ctx: Any) -> dict:
    """加载当前用户可见的正式用例和原生步骤。

    :param args: 目录查询选项
    :param ctx: 授权上下文
    :return: 用例摘要和分页步骤

    单次调用，仅用于主干解耦，无复用意图
    """
    kind = args["kind"]
    lookup = {key: args[key] for key in ("case_id", "case_code") if args.get(key)}
    if len(lookup) != 1:
        raise ToolError("INVALID_ARGUMENT", "查询失败, 请指定唯一的用例标识")
    try:
        case = await ctx.api("GET", BASE + "case/get", params=lookup)
    except ToolError as exc:
        if exc.code != "NOT_FOUND":
            raise
        raise ToolError("NOT_FOUND", "查询失败, 未找到可访问的用例，请核对用例标识和所属应用",
                        {"field": next(iter(lookup)), "next_action": "请查询可见的用例列表"}) from exc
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


async def _task_detail(args: dict, ctx: Any) -> dict:
    """汇总任务配置和关联目标。

    :param args: 目录查询选项
    :param ctx: 授权上下文
    :return: 任务摘要

    单次调用，仅用于主干解耦，无复用意图
    """
    kind = args["kind"]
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


async def _configs(args: dict, ctx: Any) -> dict:
    """查询应用下可见的数据库或服务配置。

    :param args: 目录查询选项
    :param ctx: 授权上下文
    :return: 分页环境配置

    单次调用，仅用于主干解耦，无复用意图
    """
    kind = args["kind"]
    await ctx.check_project(args["project_id"])
    if args.get("config_type") == "DB":
        from applications.mcp.services.jmeter.environment.database import visible_databases

        configs = await visible_databases(ctx, {args["project_id"]})
        rows = [pick(row, ("env_id", "env_name", "config_name", "config_mode", "database_type"))
                for group in configs.values() for row in group
                if not args.get("env_id") or row["env_id"] == args["env_id"]]
        return {"kind": kind, "config_type": "DB", **page_items(rows, args)}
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


async def _capabilities(args: dict, ctx: Any) -> dict:
    """合并平台函数目录和当前支持能力。

    :param args: 目录查询选项
    :param ctx: 授权上下文
    :return: 功能目录或函数分页

    单次调用，仅用于主干解耦，无复用意图
    """
    kind = args["kind"]
    if args.get("family") == "functions":
        from applications.mcp.services.drafts.generated import TYPES
        from applications.mcp.runtime.generators import generator_catalog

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
                "label": "脚本建稿与离线推断",
                "supported": ["HTTP", "TCP", "公共接口引用", "分支", "循环", "等待", "提取", "断言",
                              "AI 生成 Python 字典表达式", "已有 DB 配置的只读 SELECT"],
            },
        ],
    }


async def _stored_resources(args: dict, ctx: Any) -> dict:
    """按项目可见范围筛选私有草稿或串联方案。

    :param args: 目录查询选项
    :param ctx: 授权上下文
    :return: 分页资源摘要

    单次调用，仅用于主干解耦，无复用意图
    """
    kind = args["kind"]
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


async def _draft_detail(args: dict, ctx: Any) -> dict:
    """读取草稿快照或展开观察字段。

    :param args: 目录查询选项
    :param ctx: 授权上下文
    :return: 草稿预览或字段分页

    单次调用，仅用于主干解耦，无复用意图
    """
    kind = args["kind"]
    from applications.mcp.services.drafts.state import get_draft, preview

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


async def context_query(args: dict, ctx: Any) -> dict:
    """恢复平台资产、草稿、任务或单次执行的上下文。

    :param args: 目录查询或精确标识
    :param ctx: 授权上下文
    :return: 相应资源的当前状态
    """
    kind = args.get("kind")
    if kind in CATALOGS:
        return await list_native(kind, args, ctx)
    if kind == "case":
        return await _case_detail(args, ctx)
    if kind == "task":
        return await _task_detail(args, ctx)
    if kind == "configs":
        return await _configs(args, ctx)
    if kind == "run":
        return {"kind": kind, **await refresh_run(ctx, args["run_id"])}
    if kind == "capabilities":
        return await _capabilities(args, ctx)
    if kind == "chain":
        return await chain_detail(ctx, args["chain_id"])
    if kind in {"drafts", "chains"}:
        return await _stored_resources(args, ctx)
    if kind in {"draft", "observation"}:
        return await _draft_detail(args, ctx)
    raise ToolError("UNSUPPORTED_CAPABILITY", "查询失败, 当前不支持该资源类别")
