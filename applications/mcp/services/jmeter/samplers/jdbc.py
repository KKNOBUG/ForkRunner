"""解析JMeter连接池配置和单行查询别名。"""

import re

from lxml import etree

from applications.mcp.runtime.jdbc_mapping import target_id
from applications.mcp.runtime.jdbc_query import (
    SQL_SLOT, SQL_TOKEN, bind_select as bind_select, execute_query as execute_query,
    prepare_query as prepare_query, query_rows as query_rows, row_variables as row_variables,
)
from applications.mcp.services.jmeter.sources import DB_SETTING, jdbc_columns

PROCESSORS = {"JDBCPreProcessor": "前置", "JDBCPostProcessor": "后置"}
_REFERENCE = re.compile(r"\$\{([\w.-]+)\}")
_URL = re.compile(r"jdbc:(mysql://|oracle:thin:@(?://)?)([\w.-]+):([0-9]{1,5})/([\w.-]+)", re.I)


def resolve_value(value: str, variables: dict[str, str], used: set[str]) -> str:
    """解析静态别名以及环境选择器并记录引用的变量。

    :param value: 原始值
    :param variables: 计划和线程组的原始初值
    :param used: 已使用的键
    :return: 固定值或空串
    """
    for _ in range(8):
        indirect = re.fullmatch(r"\$\{__V\(([\w.-]+)\$\{([\w.-]+)\}([\w.-]*)\)\}", value)
        alias = _REFERENCE.fullmatch(value)
        if indirect:
            selector = variables.get(indirect[2], "")
            if not re.fullmatch(r"[\w.-]+", selector):
                return ""
            key = indirect[1] + selector + indirect[3]
        elif alias:
            key = alias[1]
        elif _REFERENCE.search(value):
            # 只展开固定的地址片段，拒绝运行期函数和递归拼接。
            keys = set(_REFERENCE.findall(value))
            used.update(keys)
            if not all(re.fullmatch(r"[\w./:-]{1,512}", variables.get(k, "")) for k in keys):
                return ""
            value = _REFERENCE.sub(lambda m: variables[m[1]], value)
            return "" if "$" in value else value.strip()
        else:
            return "" if "$" in value else value.strip()
        used.add(key)
        value = variables.get(key, "")
    return ""


def collect_sources(nodes: list[etree._Element], variables: dict[str, str],
                    initial: dict[str, str]) -> dict[str, tuple[str, str] | None]:
    """识别本组连接池并剔除连接专用初值。

    :param nodes: 数据源定义
    :param variables: 原始初值
    :param initial: 将进入平台会话的变量
    :return: 连接池名到类型和目标摘要的映射，重名或无法解析时为空值
    """
    sources = {}
    private = {k for k, v in variables.items() if DB_SETTING.fullmatch(k) or v.lower().startswith("jdbc:")}
    for node in nodes:
        for key in ("username", "password"):
            resolve_value(node.findtext(f"*[@name='{key}']", ""), variables, private)
        name = resolve_value(node.findtext("*[@name='dataSource']", ""), variables, set())
        url = resolve_value(node.findtext("*[@name='dbUrl']", ""), variables, private)
        match = _URL.fullmatch(url)
        if name in sources or not match or not name or not 0 < int(match[3]) <= 65535:
            sources[name] = None
            continue
        dialect = "mysql" if match[1].lower().startswith("mysql") else "oracle"
        sources[name] = dialect, target_id(dialect, match[2], match[3], match[4])
    for key in private:
        initial.pop(key, None)
    return sources


def single_row_columns(nodes: list[etree._Element]) -> set[str]:
    """识别仅由一个固定单行查询提供的列。

    :param nodes: 线程组内的数据库组件
    :return: 可按第一行引用的唯一列名
    """
    seen, eligible = set(), set()
    for node in nodes:
        columns = set(jdbc_columns(node))
        if not columns:
            continue
        sql = node.findtext("*[@name='query']", "")
        # 只看已完成分词的末尾两个有效词元，忽略注释和字符串中的LIMIT。
        tokens = [m[0].lower() for m in SQL_TOKEN.finditer(sql.strip().removesuffix(";"))
                  if not m[0].isspace() and not m[0].startswith("--")]
        if tokens[-2:] == ["limit", "1"]:
            eligible.update(columns - seen)
        eligible.difference_update(columns & seen)
        seen.update(columns)
    return eligible


def first_row_sql(sql: str, aliases: set[str]) -> str:
    """将已验证的无行号查询参数关联到单行结果。

    :param sql: 已通过绑定检查的只读语句
    :param aliases: 无歧义的列名
    :return: 使用第一行参数的查询模板
    """
    return SQL_SLOT.sub(lambda m: "'" + "$" + "{" + m[1] + "_1}'" if m[1] in aliases else m[0], sql)
