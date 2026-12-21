"""识别导入查询，在执行前绑定参数和输出映射。"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

from . import SOURCE_PREFIX, is_published_case

MAPPING_NAMESPACE = "@jmeter.jdbc."
PREFIX = MAPPING_NAMESPACE + "v1:"
MAPPING_HEADER = re.compile(re.escape(MAPPING_NAMESPACE) + r"v[0-9]+:")
MAPPING_BODY = re.compile(r'\s*\[\s*"(?:mysql|oracle)"\s*,')
VARIABLE = re.compile(r"jmxJdbc_n\d+_db_n\d+")


def _has_source(desc: str | None, variable: str, step_desc: str | None) -> bool:
    """核对查询映射或步骤来源与导入变量组合。

    :param desc: 操作描述
    :param variable: 操作输出变量名
    :param step_desc: 步骤来源描述
    :return: 是否需要校验导入映射
    """
    imported_step = (step_desc or "").startswith(SOURCE_PREFIX)
    imported_variable = bool(VARIABLE.fullmatch(variable or ""))
    # 映射被清空时仍需阻断导入操作，同一步中追加的普通操作继续按原平台处理。
    if imported_step and imported_variable:
        return True
    header = MAPPING_HEADER.match(desc or "")
    if not header:
        return False
    # 旧版步骤可能没有来源且变量已改名，含数据库方言的映射仍需校验，普通备注不触发。
    return imported_step or imported_variable or bool(MAPPING_BODY.match(desc, header.end()))


def is_imported(operation: Any, step_desc: str | None = None, case_code: str | None = None) -> bool:
    """判断数据库操作是否来自导入脚本。

    :param operation: 原生数据库操作
    :param step_desc: 平台步骤来源描述
    :param case_code: 平台用例编码
    :return: 存在导入映射或有来源标识且命中导入变量时为真
    """
    if _has_source(operation.desc, operation.variable_name, step_desc):
        return True
    # 旧版发布器未保存步骤来源，映射被清空时还需核对用例编码和导入阶段。
    return (is_published_case(case_code) and bool(VARIABLE.fullmatch(operation.variable_name))
            and operation.name.startswith(("[采样] ", "[前置] ", "[后置] ", "[断言] ")))


def bind_query(
    operation: Any, config: Any, context: Any, extracts: list[dict], index: int
) -> Callable[..., Awaitable[dict]]:
    """按当前操作的环境和变量快照绑定只读查询。

    :param operation: 数据库操作
    :param config: 已解析的环境配置
    :param context: 步骤执行上下文
    :param extracts: 变量提取明细
    :param index: 操作序号
    :return: 可由平台连接池调用的查询执行函数
    :raises KeyError: 输入变量缺失
    :raises ValueError: 环境或查询映射无效
    """
    from ..services.autotest_jmeter_jdbc import execute_query, prepare_query

    prepared = prepare_query(operation, config, context)

    async def execute(*, pool: Any, **native: Any) -> dict:
        """在平台选定的连接池执行已绑定的查询。

        :param pool: 目标连接池
        :param native: 平台普通数据库操作的原文和返回格式
        :return: 平台数据库步骤的行数据和行数
        """
        # 忽略平台展示用的原文，只允许执行已校验的参数化查询。
        return await execute_query(pool, prepared, extracts, index)

    return execute


def query_error(error: Exception, context: Any, step_code: str) -> str:
    """记录查询异常类型并避免将带有实参的语句写入报告。

    :param error: 查询异常
    :param context: 步骤运行上下文
    :param step_code: 步骤编码
    :return: 脱敏的异常提示
    """
    reason = "查询输入变量缺失" if isinstance(error, KeyError) else "请核对目标配置、查询及结果列映射"
    context.log(f"JMeter数据库请求异常 {type(error).__name__}", step_code=step_code)
    return f"执行数据库查询失败, {reason}"


def collect_columns(operation: Any, step: Any, variable: str, columns: set[str], errors: list[dict]) -> None:
    """收集查询声明的结果列并报告损坏的映射。

    :param operation: 数据库操作
    :param step: 当前步骤
    :param variable: 结果变量
    :param columns: 已声明的列名
    :param errors: 校验错误列表
    :return: 无
    """
    desc = operation.get("desc") if isinstance(operation, dict) else operation.desc
    if _has_source(desc, variable, step.step_desc):
        from ..services.autotest_jmeter_jdbc import read_mapping

        try:
            columns.update(read_mapping(desc or "")[2])
        except ValueError:
            errors.append({"step_code": step.step_code, "step_name": step.step_name,
                           "step_type": str(step.step_type), "field": "database_operates",
                           "variable": variable, "message": "校验失败, JMeter查询列映射无效"})


def is_column_variable(name: str, columns: set[str]) -> bool:
    """判断变量是否引用已声明的查询行或行数。

    :param name: 引用变量名
    :param columns: 查询列名集合
    :return: 是否为查询结果变量
    """
    prefix, _, suffix = name.rpartition("_")
    return prefix in columns and (suffix.isdecimal() or suffix == "#")
