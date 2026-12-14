"""从当前平台账号可见的应用中确定归属。"""

from typing import Annotated, Any

from pydantic import BaseModel, Field, PositiveInt, StringConstraints

from .errors import ToolError


ProjectLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ProjectSelection(BaseModel):
    """选择已有应用，PASO和所属应用指向同一条项目记录。"""

    project_id: PositiveInt | None = Field(None, description="用户选择的已有应用 ID，不能猜测")
    project_name: ProjectLabel | None = Field(None, description="所属应用全名，与 PASO、ID 三选一")
    paso: ProjectLabel | None = Field(None, description="所属应用的 PASO 标识或全名，保留前导零")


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
    # 平台搜索接口不提供标识筛选，批量读取授权目录后在同一组记录内核对名称和标识。
    rows = await ctx.api("POST", "/yk/autotest/project/search", json={
        "state": 0, "page_size": 99999 if label else 20, "order": ["id"],
    })
    matches = []
    if label:
        matches = [
            row for row in rows
            if label.casefold() in {row["project_name"].casefold(), (row.get("project_mark") or "").casefold()}
        ]
        if len(matches) == 1:
            return matches[0]["project_id"]
    choices = [
        {key: row.get(key) for key in ("project_id", "project_name", "project_mark")}
        for row in (matches or rows)[:20]
    ]
    prompt = "请选择所属应用（PASO），提供已有应用的名称、标识或 ID。"
    if label:
        prompt = "未能唯一匹配已有应用（PASO），请核对标识或选择应用 ID。"
    raise ToolError("PROJECT_REQUIRED", prompt, {"prompt": prompt, "choices": choices})
