"""从当前平台账号可见的应用中确定归属。"""

import re
from difflib import SequenceMatcher
from typing import Annotated, Any

from pydantic import BaseModel, Field, PositiveInt, StringConstraints, field_validator

from .errors import ToolError


ProjectLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
PROJECT_SEARCH = "/yk/autotest/project/search"
PROJECT_CATALOG_LIMIT = 99999
CHOICE_LIMIT = 5
LABEL_SEPARATOR = re.compile(r"[,，、;；\n]+")
SIMILARITY_THRESHOLD = 0.65
QUESTION_TEXT = {
    "missing": "请问本次使用哪个应用？",
    "multiple": "你提供了多个应用，请确认本次使用哪一个。",
    "ambiguous": "有多个应用与输入完全匹配，请确认本次使用哪一个。",
    "partial": "只找到部分匹配的应用，请确认要使用哪一个。",
    "similar": "没有完整匹配，以下是相近的应用。请确认是否有你要的应用。",
    "not_found": "当前账号未匹配到该应用，以下仅为可见应用示例。",
    "no_visible": "当前账号没有可见的启用应用，请核对平台授权账号和应用查询权限。",
}


class ProjectSelection(BaseModel):
    """选择已有应用，PASO和所属应用指向同一条项目记录。"""

    project_id: PositiveInt | None = Field(None, description="用户选择的已有应用 ID，不能猜测")
    project_name: ProjectLabel | None = Field(None, description="所属应用全名，与 PASO、ID 三选一")
    paso: ProjectLabel | None = Field(None, description="所属应用的 PASO 标识或全名，保留前导零")

    @field_validator("paso", "project_name", mode="before")
    @classmethod
    def blank_as_missing(cls, value: Any) -> Any:
        """将客户端提交的空白应用字段视为未提供。

        :param value: 原始标识或名称
        :return: 非空输入或空值
        """
        return None if isinstance(value, str) and not value.strip() else value


def project_question(rows: list[dict], reason: str) -> dict:
    """为智能体生成可直接展示的应用选择问题。

    :param rows: 当前账号可见的候选应用
    :param reason: 需要确认的原因
    :return: 追问原因和文案以及序号对应的候选应用
    """
    choices = []
    lines = [QUESTION_TEXT[reason]]
    for number, row in enumerate(rows[:CHOICE_LIMIT], 1):
        choice = {key: row.get(key) for key in ("project_id", "project_name", "project_mark")}
        choices.append({"number": number, **choice})
        lines.append(f"{number}. {choice['project_name']}（PASO {choice['project_mark'] or '未设置'}）")
    if choices:
        lines.append("请回复序号、应用全名或 PASO。也可以提供更准确的关键词。")
    return {"reason": reason, "prompt": "\n".join(lines), "choices": choices}


def project_candidates(rows: list[dict], label: str) -> tuple[list[dict], str]:
    """按完整匹配、部分匹配和拼写相似度筛选应用。

    :param rows: 已通过数据权限过滤的应用
    :param label: 应用名称或标识关键词
    :return: 候选应用和匹配结果，仅唯一完整匹配可直接采用
    """
    if not rows:
        return [], "no_visible"
    key = label.casefold()
    # 联合唯一键允许不同应用使用同一PASO，必须保留所有完整命中。
    labels = [
        (row, (row["project_name"].casefold(), (row.get("project_mark") or "").casefold()))
        for row in rows
    ]
    exact = [row for row, fields in labels if key in fields]
    if exact:
        return exact, "exact" if len(exact) == 1 else "ambiguous"
    parts = [part.strip() for part in LABEL_SEPARATOR.split(key) if part.strip()]
    if len(parts) > 1:
        candidates = [row for row, fields in labels if any(part in fields for part in parts)]
        if candidates:
            return candidates, "multiple"
    prefixes, partial = [], []
    for row, fields in labels:
        if any(value.startswith(key) for value in fields):
            prefixes.append(row)
        elif any(key in value for value in fields):
            partial.append(row)
    if prefixes or partial:
        return prefixes + partial, "partial"
    # 拼写建议只在没有完整或部分命中时计算，不用于自动建稿。
    similar = []
    for row, fields in labels:
        score = max(SequenceMatcher(None, value, key).ratio() for value in fields)
        if score >= SIMILARITY_THRESHOLD:
            similar.append((score, row))
    if similar:
        similar.sort(key=lambda item: item[0], reverse=True)
        return [row for _, row in similar[:CHOICE_LIMIT]], "similar"
    return rows[:CHOICE_LIMIT], "not_found"


async def matching_projects(ctx: Any, label: str, project_id: int | None = None) -> tuple[list[dict], str]:
    """在可见应用中优先匹配完整名称和PASO。

    :param ctx: 用户平台上下文
    :param label: 应用名称或标识关键词
    :param project_id: 限定查询的应用主键
    :return: 匹配记录与匹配结果
    """
    # 原生搜索只按名称过滤，先读取授权范围再匹配，避免在第一页漏掉后面的PASO。
    filters = {"state": 0, "order": ["id"], "page_size": PROJECT_CATALOG_LIMIT}
    if project_id is not None:
        filters["project_id"] = project_id
    rows = await ctx.api("POST", PROJECT_SEARCH, json=filters)
    return project_candidates(rows, label)


async def select_project(selection: ProjectSelection, ctx: Any) -> int:
    """从可见应用中按名称或PASO精确匹配唯一记录。

    :param selection: 用户提供的应用标识或名称
    :param ctx: 用户平台上下文
    :return: 需要由业务入口复核可见性的应用标识
    :raises ToolError: 未指定应用或无法唯一确定应用
    """
    if sum(value is not None for value in (selection.project_id, selection.project_name, selection.paso)) > 1:
        raise ToolError("INVALID_ARGUMENT", "选择失败, 所属应用 ID、名称和 PASO 只能指定一项")
    if selection.project_id is not None:
        return selection.project_id
    label = selection.paso or selection.project_name
    if label:
        rows, reason = await matching_projects(ctx, label)
        if reason == "exact":
            return rows[0]["project_id"]
    else:
        rows = await ctx.api("POST", PROJECT_SEARCH, json={"state": 0, "page_size": 10, "order": ["id"]})
        reason = "missing" if rows else "no_visible"
    question = project_question(rows, reason)
    raise ToolError("PROJECT_REQUIRED", question["prompt"], question)
