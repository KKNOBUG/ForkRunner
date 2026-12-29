"""从Groovy内联只读查询生成可审阅的原生数据库步骤计划。"""

import json
import re
from dataclasses import dataclass

from lxml import etree

from applications.mcp.services.jmeter.samplers.jdbc import bind_select
from .expressions import SENSITIVE_PATTERN, TOKEN_PATTERN
from .script import script_text

# 只从源文件读取语句，Agent只引用声明名和已登记的数据源节点。
_SQL = re.compile(r"""(?:def|String) (\w+) = (["'])(select\s+[^"'\\]*(?:'[^'\\]*'[^"'\\]*)*)\2(?= |$)""", re.I)
_INPUT = re.compile(r"""(?:def|String) (\w+) = vars \. get \( ["']([\w.-]{1,128})["'] \)""")
_COLUMNS = re.compile(r"""def \w+ = \[ ((?:["'][\w.-]+["'] , )*["'][\w.-]+["']) \]""")
_SWITCH = re.compile(r"""def (\w+) = (\w+) == ["']([\w.-]{1,100})["'] \? (\w+) : (\w+)""")
_TARGET = re.compile(r"""DataSourceElement \. getConnection \( ["']([\w.-]+)["'] \)""")
_EXECUTE = re.compile(r"""executeQuery \( (\w+) \)""")
_PARAMETER = re.compile(r"\$\{(\w+)\}")
_DYNAMIC_POOL = re.compile(
    r'def ds = props \. get \( vars \. get \( "[\w.-]+" \) '
    r'(?:== null \? "[\w.-]*" : vars \. get \( "[\w.-]+" \) )?\) '
    r'if \( ds == null \) \{ return \} '
)
_ROW_LOCALS = re.compile(
    r'def (\w+) = (\w+) \+ "_" \+ (\w+) def (\w+) = rs \. getString \( (\w+) \+ 1 \) '
    r'vars \. put \( \1 , \4 \)'
)
_LOG = re.compile(r'log \. info \( "(?:[^"{}$]|\$\{\w+\})*" \) ')
# 固定池与Agent映射都必须完整匹配逐行写出循环，避免忽略附带操作。
_QUERY_PROGRAM = re.compile(
    r"""(?:import org \. apache \. jmeter \. protocol \. jdbc \. config \. DataSourceElement )?"""
    r"""(?:import java \. sql \. \* )?(?:INPUT )*SQL (?:(?:SQL COLUMNS|COLUMNS SQL) SWITCH |COLUMNS )"""
    r"""def conn = (?:TARGET|ds \. getConnection \( \)) try \{ def stmt = conn \. createStatement \( \) """
    r"""def rs = stmt \. executeQuery \( (\w+) \) def (\w+) = 1 while \( rs \. next \( \) \) \{ """
    r"""(\w+) \. eachWithIndex \{ (\w+) , (\w+) -> vars \. put \( \4 \+ "_" \+ \2 , """
    r"""rs \. getString \( \5 \+ 1 \) \) \} \2 \+\+ \} \} finally \{ conn \. close \( \) \}"""
)


@dataclass
class QueryPlan:
    """限定查询分支、顺序列和数据源的中间结果。"""

    queries: list[tuple[str, str]]
    columns: list[str]
    selector: str = ""
    expected: str = ""


def _source(node: etree._Element) -> str:
    """规范化内联查询脚本的词元。

    :param node: 脚本组件
    :return: 去除注释后的词元串
    :raises ValueError: 非内联Groovy或包含不支持的副作用
    """
    text = script_text(node)
    if (len(text) > 65536 or node.findtext("*[@name='scriptLanguage']", "groovy").lower() != "groovy"
            or any(node.findtext(f"*[@name='{key}']") for key in ("filename", "parameters"))
            or node.findtext("*[@name='Sample.scope']", "parent") not in ("", "parent")):
        raise ValueError
    code = " ".join(t[0] for t in TOKEN_PATTERN.finditer(text) if not t[0].startswith(("//", "/*")) and t[0] != ";")
    if (code.count("executeQuery") != 1 or re.search(r"\b(?:execute\w*|addBatch|commit|rollback|prepareCall)\b", code.replace("executeQuery", ""))
            or SENSITIVE_PATTERN.search(code) or "jdbc:" in code.lower()):
        raise ValueError
    shape = _TARGET.sub("TARGET", _COLUMNS.sub("COLUMNS", _SQL.sub("SQL", _INPUT.sub("INPUT", code))))
    shape = _SWITCH.sub("SWITCH", shape)
    shape = _DYNAMIC_POOL.sub("", _LOG.sub("", shape))
    shape = _ROW_LOCALS.sub(r'vars . put ( \2 + "_" + \3 , rs . getString ( \5 + 1 ) )', shape)
    match = _QUERY_PROGRAM.fullmatch(shape)
    if not match or "def " + match[3] + " = [" not in code:
        raise ValueError
    return code


def _read_plan(code: str) -> tuple[dict[str, str], list[str], str, str]:
    """按实际执行参数还原查询顺序及分支选择变量。

    :param code: 已规范化的词元串
    :return: 查询模板、顺序列名、判断变量和期望值
    :raises ValueError: 执行目标、绑定或列名不确定
    """
    bindings = _INPUT.findall(code)
    inputs = dict(bindings)
    declarations = _SQL.findall(code)
    queries = {name: sql for name, _, sql in declarations}
    columns = _COLUMNS.findall(code)
    call = _EXECUTE.search(code)
    if (not call or not 1 <= len(queries) == len(declarations) <= 2 or len(columns) != 1
            or len(inputs) != len(bindings) or queries.keys() & inputs.keys()):
        raise ValueError
    names = re.findall(r"""["']([\w.-]+)["']""", columns[0])
    if not 1 <= len(names) <= 64 or len(names) != len(set(names)) or any(len(key) > 120 for key in names):
        raise ValueError
    selector = expected = ""
    if len(queries) == 2:
        switch = _SWITCH.search(code)
        if (not switch or switch[1] != call[1] or switch[2] not in inputs
                or {switch[4], switch[5]} != queries.keys()):
            raise ValueError
        selector, expected = inputs[switch[2]], switch[3]
        queries = {key: queries[key] for key in (switch[4], switch[5])}
    elif call[1] not in queries:
        raise ValueError
    for key, sql in queries.items():
        # 仅允许完整的值参数引用，表名、列名和SQL片段不能由变量拼接。
        if set(_PARAMETER.findall(sql)) - inputs.keys():
            raise ValueError
        queries[key] = _PARAMETER.sub(lambda m: "$" + "{" + inputs[m[1]] + "}", sql)
    return queries, names, selector, expected


def query_hints(node: etree._Element, pools: dict[str, str]) -> dict:
    """向Agent返回不含查询正文、连接和凭据的映射线索。

    :param node: 待转换的内联查询脚本
    :param pools: 作用域内可识别的连接池
    :return: 声明顺序、输出列、可选来源编号和分支变量
    """
    try:
        queries, columns, selector, _ = _read_plan(_source(node))
    except ValueError:
        return {"requires_manual_mapping": True}
    return dict(queries=list(queries), columns=columns, selector=selector, pool_refs=list(pools)[:64],
                review_target=True)


def plan_query(node: etree._Element, pools: dict[str, str], sources: dict[str, tuple[str, str]],
               expression: str | None) -> QueryPlan:
    """将完整匹配的固定查询或Agent确认的映射转换为数据库计划。

    :param node: 当前脚本
    :param pools: 数据源节点编号与连接池名称
    :param sources: 作用域内的连接池类型和目标摘要
    :param expression: 待检验的候选映射
    :return: 按执行分支排列的查询及输出列
    :raises ValueError: 无法直接转换或映射与原文不符
    """
    code = _source(node)
    queries, names, selector, expected = _read_plan(code)
    target = _TARGET.search(code)
    if expression is None:
        if not target or target[1] not in sources or len(queries) != 1:
            raise ValueError
        selected = [target[1]]
    else:
        if not expression.startswith("jdbc:"):
            raise ValueError
        try:
            options = json.loads(expression[5:])
        except RecursionError:
            raise ValueError from None
        if (not isinstance(options, dict) or set(options) != {"queries", "columns", "pools"}
                or options["queries"] != list(queries) or options["columns"] != names
                or not isinstance(options["pools"], list) or len(options["pools"]) != len(queries)
                or not all(isinstance(ref, str) and ref in pools for ref in options["pools"])):
            raise ValueError
        selected = [pools[ref] for ref in options["pools"]]
        if target and any(name != target[1] for name in selected):
            raise ValueError
    pairs = list(zip(selected, queries.values()))
    for pool, sql in pairs:
        bind_select(sql, sources[pool][0])
    return QueryPlan(pairs, names, selector, expected)
