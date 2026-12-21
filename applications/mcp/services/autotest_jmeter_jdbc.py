"""JMeter只读查询的目标识别、参数绑定及行号变量映射。"""

import asyncio
import hashlib
import re
from typing import Any

import aiomysql
import oracledb
import orjson
from lxml import etree

from ..runtime.database import PREFIX
from .autotest_jmeter_sources import DB_SETTING, invalidate_rows, jdbc_columns

PROCESSORS = {"JDBCPreProcessor": "前置", "JDBCPostProcessor": "后置"}
_REFERENCE = re.compile(r"\$\{([\w.-]+)\}")
_URL = re.compile(r"jdbc:(mysql://|oracle:thin:@(?://)?)([\w.-]+):([0-9]{1,5})/([\w.-]+)", re.I)
_TOKEN = re.compile(r"""--[ \t][^\r\n]*|'(?:[^'\\]|'')*'|"[\w.-]+"|\s+|\w+|[(),.=<>+*/%!-]""")
_SLOT = re.compile(r"'\$\{([\w.-]+(?:_#)?)\}'")
_FORBIDDEN = set("into update delete insert replace alter drop create grant call execute lock for outfile dumpfile "
                 "procedure load_file sleep benchmark nextval".split())
_CALLS = set("exists floor when then sum cast and or round length in concat mod right left count from join select where "
             "max min avg ifnull coalesce upper lower substr substring trim abs distinct not as on".split())
_MAX_ROWS = 1000


def target_id(dialect: str, host: str, port: str, database: str) -> str:
    """生成不包含连接信息的目标摘要。

    :param dialect: 数据库类型
    :param host: 主机
    :param port: 端口
    :param database: 库名
    :return: 目标摘要
    """
    return hashlib.sha256(orjson.dumps([dialect, host.lower(), str(port), database])).hexdigest()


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
    for match in _TOKEN.finditer(sql):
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
        slot = _SLOT.fullmatch(token)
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
        tokens = [m[0].lower() for m in _TOKEN.finditer(sql.strip().removesuffix(";"))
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
    return _SLOT.sub(lambda m: "'" + "$" + "{" + m[1] + "_1}'" if m[1] in aliases else m[0], sql)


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
