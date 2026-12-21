"""MCP平台路由及其权限和审计约定。"""

from typing import Any

AUTOTEST_PREFIX = "/yk/autotest"
CAPTURE_PREFIX = "/mcp/capture"
RUNTIME_PREFIX = "/mcp_runtime"
CAPTURE_CREATE = "/create"
TASK_RECEIPT = "/task_created"

# 任务回执沿用历史POST路径，权限同步和运行时均应判定为查询。
READ_ONLY_ROUTES = frozenset({("POST", AUTOTEST_PREFIX + RUNTIME_PREFIX + TASK_RECEIPT)})
# 响应样例只进入短期私有存储，即使鉴权或校验失败也不记录正文。
PRIVATE_BODY_PATHS = frozenset({AUTOTEST_PREFIX + CAPTURE_PREFIX + CAPTURE_CREATE})


def apply_audit_summary(state: Any, response: Any) -> None:
    """将审计副本中的导入预览替换为视图给出的摘要。

    :param state: 当前请求状态
    :param response: 已解析的审计响应副本
    :return: 无
    """
    # 原始预览可能包含请求头和凭据，不能进入审计日志。
    summary = getattr(state, "audit_response_data", None)
    if summary is not None:
        response["data"] = summary
