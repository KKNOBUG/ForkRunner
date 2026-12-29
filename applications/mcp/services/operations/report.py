"""依据平台精确报告与明细标识读取执行证据。"""

import asyncio
from typing import Any

from applications.mcp.errors import ToolError
from .resources import BASE, paged, pick, project_id
from .policy import SENSITIVE
from .runs import refresh_run


REPORT_FIELDS = (
    "report_code",
    "case_id",
    "case_code",
    "case_state",
    "report_type",
    "batch_code",
    "task_code",
    "dataset_name",
    "round_no",
    "step_total",
    "step_fail_count",
    "step_pass_count",
)
DETAIL_FIELDS = ("detail_id", "report_code", "step_code", "step_name", "step_type", "step_state")


async def report_rows(selector: dict, ctx: Any) -> tuple[str, list]:
    """按指定定位键取回本次运行的授权报告。

    :param selector: 报告定位条件
    :param ctx: 当前用户上下文
    :return: 状态及原生报告集合
    """
    fields = set(selector)
    if fields == {"report_code"}:
        row = await ctx.api("GET", BASE + "report/get", params=selector)
        return "passed" if row["case_state"] else "failed", [row]
    if fields == {"run_id"}:
        run = await refresh_run(ctx, selector["run_id"])
        codes = run.get("report_codes", [])
        if codes:
            rows = await asyncio.gather(
                *(ctx.api("GET", BASE + "report/get", params={"report_code": code}) for code in codes)
            )
        elif run.get("batch_code") or run.get("status") == "unknown":
            rows = await ctx.api(
                "POST",
                BASE + "report/search_batch_reports",
                json={"batch_code": selector["run_id"], "page_size": 100},
            )
        else:
            rows = []
        return run["status"], rows
    if fields == {"task_code", "batch_code"}:
        await ctx.api("GET", BASE + "task/get", params={"task_code": selector["task_code"]})
        rows = await ctx.api(
            "POST",
            BASE + "report/search_batch_reports",
            json={"batch_code": selector["batch_code"], "page_size": 100},
        )
        rows = [r for r in rows if r.get("task_code") == selector["task_code"]]
    elif fields == {"case_id", "latest"} and selector["latest"] in {"manual", "manual_failed"}:
        case_id = selector["case_id"]
        await ctx.api("GET", BASE + "case/get", params={"case_id": case_id})
        rows = await ctx.api(
            "POST",
            BASE + "report/search",
            json={
                "case_id": case_id,
                "report_type": "异步执行",
                "page_size": 5,
                **({"case_state": False} if selector["latest"] == "manual_failed" else {}),
            },
        )
        rows = rows[:1]
        if rows and rows[0].get("batch_code"):
            batch = rows[0]["batch_code"]
            rows = await ctx.api(
                "POST",
                BASE + "report/search_batch_reports",
                json={"batch_code": batch, "case_id": case_id, "page_size": 100},
            )
    else:
        raise ToolError("INVALID_ARGUMENT", "查询失败, 请指定唯一的运行或报告标识")
    if not rows:
        return "empty", []
    passed = sum(row.get("case_state") is True for row in rows)
    return ("passed" if passed == len(rows) else "partial" if passed else "failed"), rows


async def inspect_report(args: dict, ctx: Any) -> dict:
    """按报告与用例归属返回本次执行的具体断言结果。

    :param args: 报告选择器与分页参数
    :param ctx: 当前用户上下文
    :return: 运行状态、报告与步骤证据
    """
    status, rows = await report_rows(args["selector"], ctx)
    rows = [row for row in rows if row.get("report_code")]
    cases = await asyncio.gather(
        *(
            ctx.api("GET", BASE + "case/get", params={"case_id": key})
            for key in {row["case_id"] for row in rows}
        )
    )
    await asyncio.gather(
        *(ctx.check_project(proj) for proj in {project_id(case["case_project"]) for case in cases})
    )
    reports = [pick(row, REPORT_FIELDS) for row in rows]
    cursor = str(args.get("cursor") or "0:0")
    positions = cursor.split(":")
    if len(positions) != 2 or any(not n.isascii() or not n.isdigit() or len(n) > 8 for n in positions):
        raise ToolError("INVALID_ARGUMENT", "查询失败, 报告分页位置无效")
    report_index, offset = map(int, positions)
    _, size = paged({**args, "cursor": 1})
    if args.get("detail_id"):
        row = await ctx.api("GET", BASE + "detail/get", params={"detail_id": args["detail_id"]})
        if row.get("report_code") not in {r["report_code"] for r in reports}:
            raise ToolError("NOT_FOUND", "查询失败, 明细不属于选定运行")
        details = [row]
        next_cursor = None
    else:
        details, next_cursor = [], None
        if report_index < len(reports):
            # 游标标识一份报告内的偏移，一次读取最多两页，不反复扫描前面报告。
            native_page, skip = divmod(offset, 100)
            query = {
                "report_code": reports[report_index]["report_code"],
                "page_size": 100,
                **({"step_state": False} if args.get("only_failed", True) else {}),
            }
            chunk = await ctx.api("POST", BASE + "detail/search", json={**query, "page": native_page + 1})
            if len(chunk) == 100 and skip + size > 100:
                chunk += await ctx.api("POST", BASE + "detail/search", json={**query, "page": native_page + 2})
            details = chunk[skip : skip + size]
            if skip + len(details) < len(chunk) or (len(details) == size and len(chunk) % 100 == 0):
                next_cursor = f"{report_index}:{offset + size}"
            elif report_index + 1 < len(reports):
                next_cursor = f"{report_index + 1}:0"
    findings = []
    for detail in details[:size]:
        finding = pick(detail, DETAIL_FIELDS)
        rules = []
        for rule in detail.get("assert_validators") or []:
            if not isinstance(rule, dict) or (args.get("only_failed", True) and rule.get("success") is True):
                continue
            brief = pick(rule, ("name", "source", "expr", "operation", "success"))
            # 真实响应可能包含凭证，自由文本/对象不在报告摘要中复制。
            if not SENSITIVE.search(str(brief)) and args.get("detail_id"):
                brief.update(
                    {
                        k: v
                        for k, v in rule.items()
                        if k in {"except_value", "actual_value"} and type(v) in {int, float, bool, type(None)}
                    }
                )
            rules.append(brief)
        finding["assertions"] = rules
        findings.append(finding)
    run_id = args["selector"].get("run_id")
    run = await ctx.store.get("run", run_id) if run_id else {}
    return {
        "run_status": status,
        "reports": reports,
        "findings": findings,
        "blocked_nodes": (run or {}).get("blocked_nodes", []),
        "next_cursor": next_cursor,
    }
