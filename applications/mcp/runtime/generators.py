"""MCP模板专用的占位符生成函数。"""

import inspect
import random
import re
import string
import time
from datetime import datetime
from typing import Any

from . import is_published_case

MAX_RANDOM_STRING_LENGTH = 4096
# 仅识别导入器独有的函数，避免把原生日期、整数等函数识别为导入模板。
TEXT_MARKER = "${mcp_generate_literal_text()}"
_TEXT_FUNCTION = re.compile(
    r"\$\{\s*mcp_generate_(?:literal_text|random_string|datetime_milliseconds|epoch_milliseconds)\("
)


def is_imported_text(value: str, context: Any = None) -> bool:
    """识别显式文本标记和已发布脚本使用的导入专用函数。

    :param value: 原生占位符模板
    :param context: 已发布脚本执行上下文或调试变量列表
    :return: 需要按文本顺序拼接时为真
    """
    if _TEXT_FUNCTION.search(value):
        return True
    # 旧版发布器未标记带分隔符的多变量文本，如主机和端口。
    return value.count("${") > 1 and is_published_case(getattr(context, "case_code", None))


class JMeterGenerators:
    """提供导入脚本专用的生成方法。"""

    @staticmethod
    def generate_literal_text(value: str = "") -> str:
        """将固定文本作为占位符参与文本拼接并保留原格式。

        :param value: 固定文本片段
        :return: 原始文本
        """
        return value

    @staticmethod
    def generate_random_string(length: int = 10, alphabet: str = string.digits) -> str:
        """按指定字符集独立抽取每个字符并保持目标长度。

        :param length: 输出字符数
        :param alphabet: 候选字符，重复出现的字符具有相应的抽取权重
        :return: 含指定数量字符的随机文本
        :raises ValueError: 长度超过范围或字符集为空
        """
        if type(length) is not int or not 0 <= length <= MAX_RANDOM_STRING_LENGTH:
            raise ValueError(f"随机文本长度须为0至{MAX_RANDOM_STRING_LENGTH}的整数")
        if not isinstance(alphabet, str) or not alphabet:
            raise ValueError("随机文本的候选字符集不能为空")
        return "".join(random.choices(alphabet, k=length))

    @staticmethod
    def generate_datetime_milliseconds(fmt: str = "%Y%m%d%H%M%S%f") -> str:
        """按指定格式输出本地日期时间并将小数秒保留到三位。

        :param fmt: 日期时间格式，%f输出三位毫秒，%%输出字面百分号
        :return: 格式化后的本地日期时间
        """
        now = datetime.now()
        milliseconds = f"{now.microsecond // 1000:03d}"
        # 一次匹配整对百分号，可区分字面量%%f与毫秒字段%f。
        pattern = re.sub(r"%%|%f", lambda match: milliseconds if match[0] == "%f" else "%%", fmt)
        return now.strftime(pattern)

    @staticmethod
    def generate_epoch_milliseconds(divisor: int = 1) -> int:
        """获取按指定除数整除后的Unix毫秒时间戳。

        :param divisor: 毫秒数的正整数除数
        :return: 自Unix纪元起的毫秒数整除指定数值后的整数
        :raises ValueError: 除数不是正整数
        """
        if type(divisor) is not int or divisor <= 0:
            raise ValueError("毫秒时间戳的除数须为正整数")
        return time.time_ns() // 1_000_000 // divisor


# 名称沿用草稿接口契约，只有编译到平台的占位符使用专用前缀。
GENERATORS = {
    "generate_literal_text": JMeterGenerators.generate_literal_text,
    "generate_random_string": JMeterGenerators.generate_random_string,
    "generate_datetime_milliseconds": JMeterGenerators.generate_datetime_milliseconds,
    "generate_epoch_milliseconds": JMeterGenerators.generate_epoch_milliseconds,
}


def generator_catalog() -> list[dict[str, str]]:
    """按原生目录格式返回MCP专用函数。

    :return: 生成函数签名与说明列表
    """
    items = []
    for name, function in GENERATORS.items():
        parameters = inspect.signature(function).parameters.values()
        args = ", ".join(f"{p.name}={p.default!r}" for p in parameters)
        items.append({"value": f"{name}({args})", "key": inspect.getdoc(function) or ""})
    return items


def resolve_generator(inner: str, context: Any) -> str | int | None:
    """解析专用占位符并兼容旧版已发布脚本。

    :param inner: 去掉外层占位符的表达式
    :param context: 执行上下文或调试变量列表
    :return: 生成值，普通表达式返回空值并交回原生解析器
    :raises AttributeError: 专用表达式参数不合法
    """
    name = inner.partition("(")[0].removeprefix("mcp_")
    if name not in GENERATORS:
        return None
    if not inner.startswith("mcp_") and not is_published_case(getattr(context, "case_code", None)):
        return None
    from ..draft_rules import literal_call

    parsed = literal_call(inner)
    if not parsed:
        raise AttributeError(f"【辅助函数】[{name}]调用失败, 参数不符合生成规则")
    return GENERATORS[name](**parsed[1])


def generate_typed_value(value: str) -> int | float | None:
    """为显式声明数值类型的初始变量生成原生数值。

    :param value: 待解析的变量值
    :return: 生成的数字，普通文本返回空值
    """
    if not value.startswith("$" + "{mcp_generate_"):
        return None
    from ..draft_rules import typed_generator
    from common.generate_utils import GenerateUtils

    generated = typed_generator(value)
    if generated is None:
        return None
    function, kwargs = generated
    if function in GENERATORS:
        return GENERATORS[function](**kwargs)
    return getattr(GenerateUtils(), function)(**kwargs)
