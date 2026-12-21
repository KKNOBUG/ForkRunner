"""JMeter变量初值、用户参数和采样器副作用识别。"""

import csv
import hashlib
import io
import re

from lxml import etree

from applications.mcp.runtime.execution import CLEANUP_CODE as CLEANUP_CODE
from applications.mcp.services.autotest_jmeter_functions import parse_jmeter_template
from applications.mcp.services.autotest_jmeter_script import ScriptCompiler, Translation, checked, script_text

_REFERENCE = re.compile(r"\$\{([\w.-]{1,255})\}")
_INDIRECT = re.compile(r"\$\{__V\(([\w.-]{1,255})\$\{([\w.-]{1,255})\}([\w.-]*)\)\}")
_NAME = re.compile(r"[\w.-]{1,255}")
_PRIVATE = re.compile(r"password|passwd|secret|authorization|cookie|token|api[_-]?key|credential|(?:^|_)pwd(?:_|$)", re.I)
DB_SETTING = re.compile(r"db_\w+_(?:url|acct|pwd)(?:_.+)?", re.I)
# 仅确认过的三个只记录HTTP耗时的文件监听脚本。任意改动都需重新核对副作用。
_TIMING = {
    "2ed733a589cf715f03d31c50bf2aee3a86174d45d90da39d31a128b2a1c31ab1",
    "61bd49787cb7b6bcd23472c1c074a66759862a2cbdb6e7e81499ceaa8f012d49",
    "a5088077e7b57788a71954e684ab83573c2bf6d178ee8f8d3d8931372e428549",
}
_CLEANUP = {
    "9836e3285b7f1fdca41d17707b1aa08665b079ceb3b9dba85401f075483e034b",
    "f132319a10ea0cc30763b6e77bbf0e02a8325db955617d9d5059ea1b088ad19f",
    "2270f7ae7cc29f42b3fb9927cc0ae45b07825299916aabb1e8e44ee9c94dc3a6",
}
KEEP_LIST = "过程不清除的变量名称"


def known_side_effect(node: etree._Element) -> str:
    """识别已审核的内联处理器。

    :param node: 处理器
    :return: 耗时记录、变量清理或空串
    """
    if any(node.findtext(f"*[@name='{key}']") for key in ("filename", "parameters")):
        return ""
    digest = hashlib.sha256(node.findtext("*[@name='script']", "").encode()).hexdigest()
    if node.tag == "BeanShellPostProcessor" and digest in _TIMING:
        return "timing"
    if (node.tag == "JSR223PostProcessor" and digest in _CLEANUP
            and node.findtext("*[@name='scriptLanguage']", "groovy") == "groovy"):
        return "cleanup"
    return ""


def indirect_value(value: str, initial: dict[str, str]) -> str:
    """按已声明的环境选择变量解析固定间接引用。

    :param value: 变量原始初值
    :param initial: 上文已声明的初值
    :return: 唯一可确认的非敏感值或原表达式
    """
    match = _INDIRECT.fullmatch(value)
    if not match:
        return value
    selector = initial.get(match[2], "")
    key = match[1] + selector + match[3]
    if not _NAME.fullmatch(selector) or _PRIVATE.search(key) or DB_SETTING.fullmatch(key):
        return value
    selected = initial.get(key, value)
    return value if "$" + "{" in selected else selected


def user_parameters(node: etree._Element, available: set[str]) -> Translation:
    """将每次请求使用的单行参数按声明顺序写入会话。

    :param node: 用户参数组件
    :param available: 进入该处理器前有来源的变量名
    :return: 有确定产出的原生步骤代码
    :raises ValueError: 依赖未知或超出单行固定参数范围
    """
    names = node.find("collectionProp[@name='UserParameters.names']")
    rows = node.find("collectionProp[@name='UserParameters.thread_values']")
    if (names is None or rows is None or len(rows) != 1 or len(names) != len(rows[0])
            or not 1 <= len(names) <= 128 or node.findtext("*[@name='UserParameters.per_iteration']") == "true"):
        raise ValueError("用户参数需要单行且按请求更新")
    lines = ["def run() -> dict:", "    output = {}"]
    writes = set()
    definitions = []
    for label, cell in zip(names, rows[0]):
        key, value = label.text or "", cell.text or ""
        if (label.tag != "stringProp" or cell.tag != "stringProp" or not _NAME.fullmatch(key)
                or _PRIVATE.search(key + " " + value) or key in writes):
            raise ValueError("用户参数含敏感或动态配置")
        template = parse_jmeter_template(value)
        if template.unsupported or template.variables - available - writes:
            raise ValueError("参数来源未确定")
        # 每个函数用独立的步骤局部变量求值，保留文本拼接和同一行中前列的写入顺序。
        parts = []
        for index, part in enumerate(re.split(r"(\$\{[^{}]+\})", template.converted)):
            if not index % 2:
                if part:
                    parts.append(repr(part))
                continue
            source = part[2:-1]
            if source in template.variables:
                pool = "output" if source in writes else "session_variables"
            else:
                source = f"jmx_parameter_{len(definitions)}"
                definitions.append(dict(key=source, value=part, desc="JMeter用户参数"))
                pool = "defined_variables"
            parts.append(f"str({pool}[{source!r}])")
        expr = " + ".join(parts) or "''"
        lines.append(f"    output[{key!r}] = {expr}")
        writes.add(key)
    return Translation(checked("\n".join(lines + ["    return output"])), writes, may_write=writes,
                       definitions=definitions)


def jdbc_columns(node: etree._Element) -> list[str]:
    """识别静态查询结果的顺序列名。

    :param node: JDBC采样器或处理器
    :return: 可定位的列名或空列表
    """
    columns = node.findtext("*[@name='variableNames']", "").split(",")
    if (node.findtext("*[@name='queryType']") != "Select Statement"
            or node.findtext("*[@name='resultVariable']") or len(columns) > 128
            or len(set(columns)) != len(columns) or not all(_NAME.fullmatch(key) for key in columns)):
        return []
    return columns


def copied_columns(node: etree._Element, columns: list[str]) -> list[str]:
    """识别将查询首行指定列复制到第二行的固定后处理器。

    :param node: 查询子组件
    :param columns: 顺序输出列名
    :return: 可验证的复制列名或空列表
    """
    if (node.tag != "JSR223PostProcessor" or node.findtext("*[@name='filename']")
            or node.findtext("*[@name='parameters']") or node.findtext("*[@name='scriptLanguage']", "groovy") != "groovy"):
        return []
    try:
        tokens = ScriptCompiler(script_text(node), "", "").tokens
    except ValueError:
        return []
    match = re.fullmatch(
        r'def varnames = \[ ("[\w.-]+"(?: , "[\w.-]+")*) \] varnames \. each \{ name -> '
        r'vars \. put \( name \+ "_2" , vars \. get \( name \+ "_1" \) \) \}', " ".join(tokens)
    )
    if not match:
        return []
    keys = re.findall(r'"([\w.-]+)"', match[1])
    return keys if set(keys) <= set(columns) else []


def snapshot(data: bytes, columns: list[str], copies: list[str]) -> Translation:
    """按原列顺序将显式绑定的测试快照编译为行号变量。

    :param data: 上传的UTF8测试数据
    :param columns: 查询输出列名
    :param copies: 从首行复制到第二行的列
    :return: 静态数据步骤及变量名
    :raises ValueError: 列不符、数据敏感或超过转换预算
    """
    if len(data) > 32768 or any(_PRIVATE.search(name) for name in columns):
        raise ValueError("快照列或大小不支持")
    rows = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    if next(rows, None) != columns:
        raise ValueError("快照表头与查询列不一致")
    values = {}
    count = 0
    for count, row in enumerate(rows, 1):
        if len(row) != len(columns) or count > 100 or any(_PRIVATE.search(cell) for cell in row):
            raise ValueError("快照行不合规")
        values.update({f"{column}_{count}": cell for column, cell in zip(columns, row)})
    if not count:
        raise ValueError("快照无数据")
    values.update({name + "_#": str(count) for name in columns})
    values.update({name + "_2": values[name + "_1"] for name in copies})
    return Translation(checked(f"def run() -> dict:\n    return {values!r}"), set(values))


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



# 仅核对过的日期和流水号脚本。匹配原文摘要以免遗漏其他业务动作。
_SERIAL = "053d8d0b16d2a8a0bbae32d554429162968e08f9a1cf039fde8d5378f67be659"
_DATE_OFFSET = "6ba951d815a68a6869ce2fc3df22126060d703f5e69dca18770e9d0a83a72e7d"


def beanshell_processor(node: etree._Element) -> Translation | None:
    """将已核对的请求流水与日期处理器重建为平台运行时步骤。

    :param node: 内联处理器
    :return: 平台代码或未匹配
    """
    if any(node.findtext(f"*[@name='{key}']") for key in ("filename", "parameters")):
        return None
    text = script_text(node)
    digest = hashlib.sha256(text.encode()).hexdigest()
    if digest == _DATE_OFFSET:
        code = """def run() -> dict:
    return {'currentDatePlus': (datetime.now() - timedelta(days=10)).strftime('%Y%m%d')}"""
        return Translation(checked(code), {"currentDatePlus"}, may_write={"currentDatePlus"})
    if digest != _SERIAL:
        return None
    # 流水中的固定业务段只从该脚本取值，不把原业务常量写入转换规则。
    segment = re.search(r'date\s*\+\s*"(\d{8})"', text)[1]
    code = f"""def run() -> dict:
    now = datetime.now()
    day = now.strftime('%Y%m%d')
    serial = str(random.randrange(100000000000, 9223372036854775808))[:12]
    law = str(random.randrange(1000000000000, 9223372036854775808))[:13]
    return {{'ExSeria0': str(defined_variables['jmx_uuid'])[:32], 'date': day, 'dateMMDD': now.strftime('%m%d'),
            'GloableSerial': day + {segment!r} + serial, 'ExSerial': day + serial, 'serial': serial,
            'SerialLawNo': day + law, 'currentDatePlus3': (now + timedelta(days=3)).strftime('%Y%m%d'),
            'dateString1': (now + timedelta(days=7)).strftime('%Y%m%d')}}"""
    names = {"ExSeria0", "date", "dateMMDD", "GloableSerial", "ExSerial", "serial", "SerialLawNo",
             "currentDatePlus3", "dateString1"}
    definitions = [dict(key="jmx_uuid", value=parse_jmeter_template("$" + "{__UUID}").converted, desc="请求标识")]
    return Translation(checked(code), names, may_write=names, definitions=definitions)
