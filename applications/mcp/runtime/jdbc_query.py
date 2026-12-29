"""绑定只读查询，复用平台连接池并按列位置生成行号变量。"""

import asyncio
import re
from typing import Any

import aiomysql
import oracledb
import orjson

from .jdbc_mapping import invalidate_rows, read_mapping, target_id

SQL_TOKEN = re.compile(r"""--[ \t][^\r\n]*|'(?:[^'\\]|'')*'|"[\w.-]+"|\s+|\w+|[(),.=<>+*/%!-]""")
SQL_SLOT = re.compile(r"'\$\{([\w.-]+(?:_#)?)\}'")
_FORBIDDEN = set("into update delete insert replace alter drop create grant call execute lock for outfile dumpfile "
                 "procedure load_file sleep benchmark nextval".split())
_CALLS = set("exists floor when then sum cast and or round length in concat mod right left count from join select where "
             "max min avg ifnull coalesce upper lower substr substring trim abs distinct not as on".split())
_MAX_ROWS = 1000


def bind_select(sql: str, dialect: str) -> tuple[str, list[str]]:
    """将单条查询中完整的字符串变量转换为驱动参数。

    :param sql: 查询模板
    :param dialect: 数据库类型
    :return: 带参数标记的语句和有序变量名
    :raises ValueError: 查询不属于支持的只读子集
    """
    sql = sql.strip().removesuffix(";")
    if not 0 < len(sql) <= 4096 or dialect not in {"mysql", "oracle"} or "/*" in sql:
        raise ValueError
    parts, names, tokens = [], [], []
    offset = 0
    for match in SQL_TOKEN.finditer(sql):
        if match.start() != offset:
            raise ValueError
        offset = match.end()
        token = match[0]
        if token.startswith("--"):
            parts.append(" ")
            continue
        if token.startswith('"') and dialect != "mysql":
            raise ValueError
        if not token.isspace():
            tokens.append(token.lower())
        slot = SQL_SLOT.fullmatch(token)
        if slot:
            names.append(slot[1])
            parts.append("%s" if dialect == "mysql" else f":{len(names)}")
        elif "$" in token:
            raise ValueError
        else:
            parts.append(token.replace("%", "%%") if dialect == "mysql" else token)
    if offset != len(sql) or not tokens or tokens[0] != "select" or _FORBIDDEN.intersection(tokens):
        raise ValueError
    # 同一层的FROM列表还可能以逗号引入其他表。子查询独立识别。
    from_list = [False]
    for i, token in enumerate(tokens):
        if token == "(" and (tokens[i - 1].startswith('"') or re.match(r"\w", tokens[i - 1]) and (
            tokens[i - 1] not in _CALLS or tokens[i - 2] == "."
        )):
            raise ValueError
        if token == "(":
            from_list.append(False)
        elif token == ")":
            if len(from_list) == 1:
                raise ValueError
            from_list.pop()
        elif token in {"from", "join"}:
            from_list[-1] = True
        elif token in {"where", "order", "group", "having", "limit", "union"}:
            from_list[-1] = False
        elif token == "." and from_list[-1] and tokens[i - 2] in {"from", "join", ","}:
            raise ValueError
    if len(from_list) != 1:
        raise ValueError
    return "".join(parts), names


def row_variables(rows: list, columns: list[str], copies: list[str]) -> dict[str, str]:
    """按结果列位置生成JMeter字符串变量。

    :param rows: 顺序结果集
    :param columns: 输出变量前缀
    :param copies: 需要将首行写入第二行的变量
    :return: 每列的行号变量和计数
    :raises ValueError: 行数或列数不符合映射
    """
    if len(rows) > _MAX_ROWS or any(len(row) < len(columns) for row in rows):
        raise ValueError
    values = {key + "_#": str(len(rows)) for key in columns}
    for index, row in enumerate(rows, 1):
        for key, value in zip(columns, row):
            values[f"{key}_{index}"] = "" if value is None else str(value)
    if rows:
        for key in copies:
            values[key + "_2"] = values[key + "_1"]
    return values


def prepare_query(operation: Any, config: Any, context: Any) -> tuple:
    """核对运行目标并在清理旧行号前取得本次输入。

    :param operation: 原生数据库操作
    :param config: 已解析的执行配置
    :param context: 步骤执行上下文
    :return: 方言、参数化查询、参数和结果映射
    :raises ValueError: 目标不一致或参数不是标量
    :raises KeyError: 输入变量不存在
    """
    dialect, target, columns, copies = read_mapping(operation.desc or "")
    if (config.config_mode != operation.config_mode or operation.project_id != config.project_id
            or target_id(dialect, config.config_host.strip(), config.config_port.strip(), config.database_name.strip()) != target):
        raise ValueError
    sql, keys = bind_select(operation.expr, dialect)
    try:
        arguments = tuple(context.get_variable(key) for key in keys)
        if not all(isinstance(v, (str, int, float, bool)) for v in arguments):
            raise ValueError
        return dialect, sql, tuple(map(str, arguments)), columns, copies
    finally:
        # 循环内新结果可能更短，零行和查询失败也不能继续使用上一轮结果。
        existing = {item.key for item in context.session_variables}
        invalidate_rows(existing, columns)
        context.session_variables[:] = [item for item in context.session_variables if item.key in existing]


async def query_rows(pool: Any, dialect: str, sql: str, arguments: tuple) -> list:
    """通过平台连接池按列顺序读取有限行数。

    :param pool: 平台连接池
    :param dialect: 预期数据库类型
    :param sql: 已转换的参数化语句
    :param arguments: 顺序参数
    :return: 含越界探测行的结果
    :raises ValueError: 连接池类型与来源不符
    """
    if dialect == "mysql" and isinstance(pool, aiomysql.Pool):
        async with pool.acquire() as connection:
            try:
                async with connection.cursor(aiomysql.SSCursor) as cursor:
                    await cursor.execute(sql, arguments)
                    return await cursor.fetchmany(_MAX_ROWS + 1)
            except (aiomysql.Error, OSError, asyncio.CancelledError):
                # 流式读取中断后连接可能仍有未读包，沿用平台连接池的丢弃策略。
                connection.close()
                raise
    if dialect != "oracle" or not isinstance(pool, oracledb.ConnectionPool):
        raise ValueError

    def fetch() -> list:
        """在线程内读取Oracle结果。

        :return: 顺序结果行
        """
        with pool.acquire() as connection, connection.cursor() as cursor:
            cursor.execute(sql, arguments)
            return cursor.fetchmany(_MAX_ROWS + 1)

    return await asyncio.to_thread(fetch)


async def execute_query(pool: Any, prepared: tuple, extracts: list[dict], index: int) -> dict:
    """执行已绑定的只读查询并登记行号变量。

    :param pool: 平台连接池
    :param prepared: 已校验的查询参数和列映射
    :param extracts: 步骤提取明细
    :param index: 数据库操作序号
    :return: sql_data为按列映射的行数据，sql_count为返回行数
    """
    dialect, sql, arguments, columns, copies = prepared
    rows = await query_rows(pool, dialect, sql, arguments)
    mapped = row_variables(rows, columns, copies)
    extracts.extend({
        "index": index, "name": key, "source": "数据库请求", "scope": "ALL",
        "expr": "JMeter列映射", "extract_value": value, "success": True, "error": "",
    } for key, value in mapped.items())
    return {
        "sql_data": orjson.loads(orjson.dumps([dict(zip(columns, row)) for row in rows], default=str)),
        "sql_count": len(rows),
    }
