"""处理建稿和样例验证触发的自动发布。"""

from collections.abc import Awaitable, Callable

from applications.mcp.errors import ToolError
from applications.mcp.services.platform_context import PlatformContext
from .rules import digest


async def save_ready_script(
    ctx: PlatformContext, preview: dict, submit: Callable[[str, dict, PlatformContext], Awaitable[dict]],
) -> dict:
    """按草稿当前修订自动发布并保留原有诊断与步骤预览。

    :param ctx: 当前授权上下文
    :param preview: 新建或补充信息后的工具预览
    :param submit: 带独立请求回执的提交入口
    :return: 待补信息的预览或带正式脚本回执的结果
    :raises ToolError: 平台拒绝发布或发布状态待核实
    """
    if not preview.get("auto_save") or preview["state"] != "ready_for_review":
        return preview
    # 建稿和发布分开登记回执，连接中断后可沿用原修订恢复发布，不重复创建草稿。
    draft_id, revision, review_id = preview["draft_id"], preview["revision"], preview["review_id"]
    save = {
        "request_id": "auto_" + digest([draft_id, revision, review_id]),
        "draft_id": draft_id, "expected_revision": revision, "review_id": review_id,
        "decision": "confirm",
        "acknowledged_issue_ids": [item["issue_id"] for item in preview["issues"] if item["requires_ack"]],
    }
    try:
        receipt = await submit("save_script", save, ctx)
    except ToolError as exc:
        details = exc.details if isinstance(exc.details, dict) else {"issues": exc.details}
        raise ToolError(exc.code, exc.message, {**details, "draft_id": draft_id, "revision": revision}) from exc
    return {**preview, **receipt, "state": "published", "issues": preview["issues"]}
