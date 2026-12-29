"""导入与执行共用的JDBC映射格式和解码规则。"""

import hashlib
import re

import orjson


MAPPING_NAMESPACE = "@jmeter.jdbc."
PREFIX = MAPPING_NAMESPACE + "v1:"
MAPPING_HEADER = re.compile(re.escape(MAPPING_NAMESPACE) + r"v[0-9]+:")
MAPPING_BODY = re.compile(r'\s*\[\s*"(?:mysql|oracle)"\s*,')


def read_mapping(desc: str) -> tuple[str, str, list[str], list[str]]:
    """读取平台操作描述中的导入映射。

    :param desc: 数据库操作描述
    :return: 类型、目标摘要、顺序列名及复制列名
    :raises ValueError: 描述损坏
    """
    if not desc.startswith(PREFIX):
        raise ValueError
    data = orjson.loads(desc.removeprefix(PREFIX))
    if not isinstance(data, list) or len(data) != 4:
        raise ValueError
    dialect, target, columns, copies = data
    if (dialect not in ("mysql", "oracle") or not isinstance(target, str) or not re.fullmatch("[a-f0-9]{64}", target)
            or not isinstance(columns, list) or not columns or not isinstance(copies, list)
            or not all(isinstance(c, str) and re.fullmatch(r"[\w.-]{1,255}", c) for c in columns + copies)
            or not set(copies) <= set(columns) or len(set(columns)) != len(columns)):
        raise ValueError
    return dialect, target, columns, copies


def target_id(dialect: str, host: str, port: str, database: str) -> str:
    """生成不包含连接信息的目标摘要。

    :param dialect: 数据库类型
    :param host: 主机
    :param port: 端口
    :param database: 库名
    :return: 目标摘要
    """
    return hashlib.sha256(orjson.dumps([dialect, host.lower(), str(port), database])).hexdigest()


def invalidate_rows(available: set[str], columns: list[str]) -> None:
    """清除可能被查询覆盖的行号变量与计数。

    :param available: 当前可用的变量名
    :param columns: 本次查询的输出列名
    :return: 无
    """
    affected = set(columns)
    for key in tuple(available):
        base, _, suffix = key.rpartition("_")
        if base in affected and (suffix.isdecimal() or suffix == "#"):
            available.discard(key)
