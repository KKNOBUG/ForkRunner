"""仅对显式声明的HTTP JSON叶子保留原生变量类型。"""

from collections.abc import Callable
import re
from typing import Any

from applications.autotest.services.autotest_runtime.context import coerce_variable_resolver
from core.exceptions import ParameterException

TYPED = re.compile(
    r"\$\{mcp_json_(integer|number|boolean|array|object|null|string)\(([A-Za-z_][A-Za-z0-9_]{0,63})\)\}\Z"
)
TYPES = {
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
    "null": (type(None),),
    "string": (str,),
}


def render_json(value: Any, variables: Any, plain: Callable[[Any], Any]) -> Any:
    """按显式声明的类型读取变量并保留原生JSON值。

    :param value: JSON请求字段
    :param variables: 原生变量池或执行上下文
    :param plain: 原有占位符解析器
    :return: 可直接序列化的请求正文
    :raises ParameterException: 指定变量缺失或类型不符
    """
    if isinstance(value, dict):
        return {key: render_json(item, variables, plain) for key, item in value.items()}
    if isinstance(value, list):
        return [render_json(item, variables, plain) for item in value]
    slot = TYPED.fullmatch(value) if isinstance(value, str) else None
    if slot is None:
        return plain(value)
    resolver = coerce_variable_resolver(
        finished_variables=variables, is_core_engine=hasattr(variables, "get_variable")
    )
    try:
        if resolver is None:
            raise KeyError(slot[2])
        selected = resolver.get_variable(slot[2])
    except KeyError as exc:
        raise ParameterException(message=f"执行失败, 未取得JSON变量[{slot[2]}]") from exc
    if type(selected) not in TYPES[slot[1]]:
        raise ParameterException(message=f"执行失败, JSON变量[{slot[2]}]的类型与声明不符")
    return selected
