"""导入脚本的状态码、批量JSON和正则提取扩展。"""

from functools import partial
from typing import Any, Callable, Optional

from applications.autotest.services.autotest_runtime.context import ExchangeContext
from ..draft_expectations import resolve_matrix_expectations as resolve_matrix_expectations
from ..operation_json import render_json
from ..services.autotest_jmeter_json import JSON_PREFIX, extract_json_rows, stale_json_keys
from ..services.autotest_jmeter_regex import PREFIX, extract_regex
from .response import ResponseHeaders

# 未匹配且无默认值时跳过写入，平台原有的空值仍照常写入。
SKIP_EXTRACTION = object()


def _response_status(ctx: ExchangeContext) -> int | None:
    """读取当前响应附带的状态码。

    :param ctx: 请求响应上下文
    :return: HTTP状态码，其他协议或普通字典返回空值
    """
    headers = ctx.response_headers
    return headers.status_code if isinstance(headers, ResponseHeaders) else None


def http_status(ctx: ExchangeContext, expr: Optional[str], range_type: str, index: Any, operation_type: str) -> int:
    """读取当前HTTP交换的整数状态码。

    :param ctx: 本次请求响应交换
    :param expr: 状态码根表达式
    :param range_type: 提取范围
    :param index: 提取下标
    :param operation_type: 操作名
    :return: HTTP响应状态码
    :raises ValueError: 状态码缺失或表达式无效
    """
    status = _response_status(ctx)
    if status is None:
        raise ValueError(f"【{operation_type}】缺少HTTP响应状态码")
    if expr != "$" or index is not None:
        raise ValueError(f"【{operation_type}】HTTP状态码表达式须为$且不可指定下标")
    return status


def is_database_alias(source: str, ctx: ExchangeContext) -> bool:
    """在数据库步骤中保留与状态码同名的自定义变量来源。

    :param source: 规范化的提取来源
    :param ctx: 请求响应上下文
    :return: 是否应回退到数据库结果提取
    """
    return source == "response status" and _response_status(ctx) is None and isinstance(ctx.response_json, list)


def extract_value(
    native: Callable[..., Any], name: str, values: dict, results: list[dict], **exchange: Any
) -> Any:
    """解析导入规则并将普通规则交给平台提取器。

    :param native: 平台提取器
    :param name: 目标变量名
    :param values: 本次提取的变量
    :param results: 本次提取的明细
    :param exchange: 平台提取参数
    :return: 单项值，已批量写入或无匹配时返回跳过标记
    """
    expr = exchange["expr"]
    source = exchange["source"]
    if expr and expr.startswith(JSON_PREFIX) and source.lower() == "response json":
        rows = extract_json_rows(name, expr, exchange["response_json"], exchange["session_variables_lookup"])
        values.update(rows)
        results.extend(
            dict(name=key, source=source, scope=exchange["range_type"], expr=expr, index=exchange["index"],
                 extract_value=value, error="", success=True) for key, value in rows.items()
        )
        return SKIP_EXTRACTION
    if expr and expr.startswith(PREFIX) and source.lower() in {"response text", "response headers"}:
        value = extract_regex(expr, exchange["index"], source, exchange["response_text"], exchange["response_headers"])
        return SKIP_EXTRACTION if value is None else value
    return native(**exchange)


def render_body(
    value: Any, is_json: bool, variables: Any, resolve: Callable[..., Any], **options: Any
) -> Any:
    """在JSON正文中保留显式声明的类型，其他字段使用调用方的占位符解析器。

    :param value: 请求正文
    :param is_json: 是否为JSON正文
    :param variables: 变量池或执行上下文
    :param resolve: 平台占位符解析器
    :param options: 本次调试或执行的解析参数
    :return: 解析后的正文
    """
    plain = partial(resolve, **options)
    return render_json(value, variables, plain) if is_json else plain(value)


def remove_stale_rows(results: list[dict], lookup: dict | None, rules: list | None, variables: Any) -> None:
    """同步移除调试和执行变量池中的旧行号。

    :param results: 本次提取明细
    :param lookup: 当前变量索引
    :param rules: 原始提取规则
    :param variables: 单步调试变量列表或整脚本执行上下文
    :return: 无
    """
    stale = stale_json_keys(results, lookup, rules or [])
    if stale:
        for key in stale:
            lookup.pop(key, None)
        pool = getattr(variables, "session_variables", variables)
        if isinstance(pool, list):
            pool[:] = [row for row in pool if row.key not in stale]
