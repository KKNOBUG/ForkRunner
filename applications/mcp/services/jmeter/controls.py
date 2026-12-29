"""将可静态解释的JMeter控制器转换为平台步骤。"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from lxml import etree

from applications.mcp.services.jmeter.functions import parse_jmeter_template
from enums import (
    AutoTestAssertionOperation,
    AutoTestBranchType,
    AutoTestLoopErrorStrategy,
    AutoTestLoopMode,
    AutoTestStepType,
)


# 只接收可直接引用的变量以及不需要转义的枚举字符串，所有表达式均按文本匹配。
_NAME = r"[A-Za-z_][A-Za-z0-9_.-]*"
_REFERENCE = re.compile(rf"\$\{{({_NAME})\}}")
_LITERAL = r"[A-Za-z0-9_.-]{1,128}"
_GROOVY_CALL = re.compile(r"\$\{__groovy\(([^,{}]+),?\)\}")
_GROOVY_VARIABLE = rf"""vars\.get\(\s*(?P<vq>['"])(?P<name>{_NAME})(?P=vq)\s*\)"""
_GROOVY_VALUE = rf"""(?P<eq>['"])(?P<value>{_LITERAL})(?P=eq)"""
_GROOVY_ENUM = re.compile(rf"{_GROOVY_VARIABLE}\s*(?P<operator>==|!=)\s*{_GROOVY_VALUE}")
_GROOVY_EQUALS = re.compile(rf"{_GROOVY_VARIABLE}\.equals\(\s*{_GROOVY_VALUE}\s*\)")
# 输入的引号、反斜杠或换行可改变替换后的JS语法，只处理可证明仍是单个字面量的值。
_JS_TEXT = r"[\w .:-]{0,128}"
_JS_NUMBER = r"-?(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,15})?"
_JS_TEXT_COMPARE = re.compile(
    rf"""(?P<left>['"])\$\{{(?P<name>{_NAME})\}}(?P=left)\s*(?P<op>==|!=)\s*"""
    rf"""(?P<right>['"])(?P<value>{_JS_TEXT})(?P=right)"""
)
_JS_NUMBER_COMPARE = re.compile(rf"\$\{{(?P<name>{_NAME})\}}\s*(?P<op>==|!=|<=|>=|<|>)\s*(?P<value>{_JS_NUMBER})")
_JS_OPERATIONS = {
    "==": AutoTestAssertionOperation.EQUAL, "!=": AutoTestAssertionOperation.NOT_EQUAL,
    "<": AutoTestAssertionOperation.LESS_THAN, "<=": AutoTestAssertionOperation.LESS_OR_EQUAL,
    ">": AutoTestAssertionOperation.GREATER_THAN, ">=": AutoTestAssertionOperation.GREATER_OR_EQUAL,
}
_LOOP_CONTROLLERS = {"LoopController", "ForeachController", "WhileController"}
_RANDOM_COUNT = re.compile(r"\$\{__Random\(\s*\+?([0-9]{1,3})\s*,\s*\+?([0-9]{1,3})\s*,?\)\}")
_MAX_LOOP_ROUNDS = 100
_MAX_ITERABLE_LENGTH = 512
_WHILE_LIMIT_MESSAGE = "已转换条件循环，平台最多执行100轮，默认超时120秒，请确认原循环的结束条件"


@dataclass
class BranchCoverage:
    """追踪连续枚举分支覆盖的取值和共同写入的变量。"""

    expression: str = ""
    included: set[str] = field(default_factory=set)
    excluded: set[str] | None = None
    common: set[str] = field(default_factory=set)

    def add(self, condition: dict, writes: set[str], stable: dict[str, str]) -> set[str]:
        """仅在同一变量的所有可能取值都有分支处理时返回公共产出。

        :param condition: 当前分支的原生条件
        :param writes: 当前分支执行时确定写入的变量
        :param stable: 不会被步骤改写的静态变量
        :return: 后续步骤可引用的公共变量
        """
        expr = condition["condition_expr"]
        name = _REFERENCE.fullmatch(expr.removeprefix("="))
        if not expr.startswith("=") or not name or name[1] not in stable:
            self.expression = ""
            return set()
        if expr != self.expression:
            self.expression = expr
            self.included.clear()
            self.excluded = None
            self.common = writes.copy()
        else:
            self.common.intersection_update(writes)
        operation = condition["condition_compare"]
        value = condition["condition_value"]
        values = set(json.loads(value)) if operation in {
            AutoTestAssertionOperation.IN_SET, AutoTestAssertionOperation.NOT_IN_SET
        } else {value}
        if operation in {AutoTestAssertionOperation.EQUAL, AutoTestAssertionOperation.IN_SET}:
            self.included.update(values)
        else:
            self.excluded = values if self.excluded is None else self.excluded & values
        # 否定分支留下的缺口必须全部被正向分支覆盖。
        if self.excluded is not None and self.excluded <= self.included:
            self.expression = ""
            return self.common
        return set()


def _condition(expr: str, operation: AutoTestAssertionOperation, value: Any) -> dict[str, Any]:
    """生成平台比较条件。

    :param expr: 条件表达式
    :param operation: 平台比较符
    :param value: 目标值
    :return: 平台分支和条件循环共用的条件字段
    """
    return {"condition_expr": expr, "condition_compare": operation.value, "condition_value": value}


def _enum_condition(expression: str, known_names: set[str]) -> tuple[str, dict[str, Any]] | None:
    """转换按变量名取值并与枚举字符串比较的条件。

    :param expression: 原控制器条件
    :param known_names: 使用前有来源的变量名
    :return: 变量名与平台比较条件或空值
    """
    call = _GROOVY_CALL.fullmatch(expression)
    if not call:
        return None
    body = call[1].strip()
    negated = body.startswith("!(") and body.endswith(")")
    if negated:
        body = body[2:-1]
    name = ""
    values = []
    # 只有同一变量的等值析取才能合并成集合判断，整组取反时用补集。
    for term in body.split("||"):
        text = term.strip()
        match = _GROOVY_EQUALS.fullmatch(text) or _GROOVY_ENUM.fullmatch(text)
        if not match or (name and match["name"] != name):
            return None
        name = match["name"]
        if match.groupdict().get("operator") == "!=":
            if "||" in body:
                return None
            negated = not negated
        values.append("=" + match["value"])
    if name not in known_names or len(name) > 124:
        return None
    # 两侧加相同前缀，避免平台把布尔或数字字符串归一化，保留JMeter的字符串相等语义。
    expr = "=${" + name + "}"
    if len(values) == 1:
        operation = AutoTestAssertionOperation.NOT_EQUAL if negated else AutoTestAssertionOperation.EQUAL
        return name, _condition(expr, operation, values[0])
    operation = AutoTestAssertionOperation.NOT_IN_SET if negated else AutoTestAssertionOperation.IN_SET
    return name, _condition(expr, operation, json.dumps(values, separators=(",", ":")))


def _js_condition(expression: str, variables: dict[str, str]) -> dict[str, Any] | None:
    """转换已知静态变量与字面量之间的简单JS比较。

    :param expression: 原条件
    :param variables: 当前路径已确定的变量值
    :return: 平台比较条件或空值
    """
    match = _JS_TEXT_COMPARE.fullmatch(expression)
    if match:
        name = match["name"]
        if len(name) > 124 or name not in variables or not re.fullmatch(_JS_TEXT, variables[name]):
            return None
        # 强制逐字比较，保留前导零以及大小写不同的布尔文本。
        return _condition("=${" + name + "}", _JS_OPERATIONS[match["op"]], "=" + match["value"])
    match = _JS_NUMBER_COMPARE.fullmatch(expression)
    if not match or len(match["name"]) > 125 or not re.fullmatch(_JS_NUMBER, variables.get(match["name"], "")):
        return None
    return _condition("${" + match["name"] + "}", _JS_OPERATIONS[match["op"]], match["value"])


def _if_condition(props: dict[str, str], variables: dict[str, str], available: set[str]) -> dict[str, Any] | None:
    """转换进入控制器时单次判断的条件。

    :param props: 控制器属性
    :param variables: 已知静态变量
    :param available: 执行到此处时可读取的变量名
    :return: 可表达的平台判断条件或空值
    """
    expression = props.get("IfController.condition", "")
    # 旧JMX缺省采用JavaScript模式，GUI在创建新组件时才会显式勾选变量表达式。
    mode = props.get("IfController.useExpression", "false").lower()
    if mode not in {"true", "false"}:
        return None
    numeric = re.fullmatch(r"\$\{__jexl3\(\$\{([\w]{1,64})\}\s*(==|!=)\s*([01]),?\)\}", expression)
    if numeric and numeric[1] in available:
        return _condition("${" + numeric[1] + "}", _JS_OPERATIONS[numeric[2]], numeric[3])
    enum_condition = _enum_condition(expression, available)
    if enum_condition:
        return enum_condition[1]
    match = _REFERENCE.fullmatch(expression)
    if match and len(expression) <= 128 and match[1] in available:
        # 在JavaScript模式中仅已知的小写布尔字面量能直接作为布尔表达式。
        if mode == "true" or variables.get(match[1]) in {"true", "false"}:
            return _condition(expression, AutoTestAssertionOperation.EQUAL, True)
    if expression in {"true", "false"} or (mode == "true" and expression.lower() in {"true", "false"}):
        return _condition(expression, AutoTestAssertionOperation.EQUAL, True)
    return _js_condition(expression.strip(), variables) if mode == "false" else None


def _while_fields(
    expression: str, variables: dict[str, str], available: set[str], writes: set[str]
) -> tuple[dict[str, Any] | None, str]:
    """以初始值和循环体已迁移的写入判断条件循环的结束语义。

    :param expression: 原控制器条件
    :param variables: 已知初值
    :param available: 使用前有来源的变量名
    :param writes: 循环体中每轮可执行且已迁移的变量写入名
    :return: 条件循环字段和差异说明
    """
    binary = re.fullmatch(r"""\$\{__jexl3\(\s*\$\{([\w.-]{1,120})\}\s*(==|!=)\s*(["']?)([01])\3\s*,?\)\}""", expression)
    if binary and binary[1] in available and binary[1] in writes:
        condition = _condition("${" + binary[1] + "}", _JS_OPERATIONS[binary[2]], binary[4])
        return {"loop_mode": AutoTestLoopMode.CONDITION.value, "loop_conditions": condition}, _WHILE_LIMIT_MESSAGE
    enum_condition = _enum_condition(expression, available)
    if enum_condition and enum_condition[0] in writes:
        return {"loop_mode": AutoTestLoopMode.CONDITION.value, "loop_conditions": enum_condition[1]}, _WHILE_LIMIT_MESSAGE
    ref = _REFERENCE.fullmatch(expression)
    initial = variables.get(ref[1]) if ref else expression
    mutable = ref and ref[1] in available and ref[1] in writes
    if len(expression) <= 128 and (mutable or (initial is not None and initial.lower() == "false")):
        return {
            "loop_mode": AutoTestLoopMode.CONDITION.value,
            "loop_conditions": _condition(expression, AutoTestAssertionOperation.NOT_EQUAL, False),
        }, _WHILE_LIMIT_MESSAGE if mutable else ""
    return None, "While条件依赖采样结果、动态脚本或缺少可确认的退出条件"


def _foreach_fields(
    props: dict[str, str], variables: dict[str, str], reserved_names: set[str]
) -> tuple[dict[str, Any] | None, str]:
    """把确定的连续编号变量按起止边界转换为列表循环。

    :param props: 控制器属性
    :param variables: 确认未受运行时写入影响的静态变量
    :param reserved_names: 源脚本使用的名称
    :return: 列表循环字段或不支持的原因
    """
    prefix = props.get("ForeachController.inputVal", "")
    target = props.get("ForeachController.returnVal", "")
    if not re.fullmatch(_NAME, prefix) or not re.fullmatch(_NAME, target) or len(target) > 64:
        return None, "ForEach输入前缀或输出变量无法映射"
    separator = props.get("ForeachController.useSeparator", "true").lower()
    if separator not in {"true", "false"}:
        return None, "ForEach使用动态分隔符设置"
    prefix += "_" if separator == "true" else ""
    if re.fullmatch(re.escape(prefix) + r"[0-9]+", target):
        return None, "ForEach输出变量会改写遍历中的输入序列"

    start = props.get("ForeachController.startIndex", "") or "0"
    end = props.get("ForeachController.endIndex", "")
    if not re.fullmatch(r"[0-9]{1,9}", start) or (end and not re.fullmatch(r"[0-9]{1,9}", end)):
        return None, "ForEach的起止索引需要静态非负整数"
    index = int(start) + 1
    last = int(end) if end else None
    values: list[str] = []
    while last is None or index <= last:
        key = f"{prefix}{index}"
        if key not in variables:
            if key in reserved_names:
                return None, "ForEach编号变量含有未迁移的运行时值"
            break
        if "${" in variables[key] or len(values) >= _MAX_LOOP_ROUNDS:
            return None, "ForEach输入序列含动态值或超过100轮"
        values.append(variables[key])
        index += 1
    if not values:
        return None, "未找到可确认的ForEach静态编号变量序列"
    iterable = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    if len(iterable) > _MAX_ITERABLE_LENGTH:
        return None, "ForEach输入序列超过平台循环数据源字段长度"
    return {"loop_mode": AutoTestLoopMode.LIST.value, "loop_value": target, "loop_iterable": iterable}, ""


def convert_controller(
    node: etree._Element,
    variables: dict[str, str],
    reserved_names: set[str],
    node_ref: str,
    on_sample_error: str,
    *,
    available_names: set[str] | None = None,
    while_writes: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """生成原生分支或循环的字段及来源差异提示。

    :param node: 控制器元素
    :param variables: 当前位置可确定的静态变量值
    :param reserved_names: 原脚本使用的名称和已分配的循环索引名
    :param node_ref: 原节点位置
    :param on_sample_error: 所属线程组遇到采样失败的处理方式
    :param available_names: 确定进入控制器前已产生的动态变量名
    :param while_writes: 循环体内已成功转换且确定每轮执行的变量写入名
    :return: 原生步骤字段和需要提示的信息，无法等价转换时步骤为空
    """
    kind = node.get("testclass") or node.tag
    props = {item.get("name"): item.text or "" for item in node if item.tag in {"stringProp", "boolProp", "intProp"}}
    available = variables.keys() | (available_names or set())
    if on_sample_error not in {"", "continue"}:
        return None, "原线程组的采样失败处理策略无法在此控制器中等价执行"
    if kind == "IfController":
        if props.get("IfController.evaluateAll", "false").lower() != "false":
            return None, "If设置为对每个子步骤重新判断条件"
        condition = _if_condition(props, variables, available)
        if condition is None:
            return None, "If判断依赖未迁移的变量或不支持的条件表达式"
        return {
            "step_type": AutoTestStepType.IF.value,
            "branch_items": [{"branch_type": AutoTestBranchType.IF.value, "branch_conditions": condition}],
        }, ""
    if kind not in _LOOP_CONTROLLERS:
        return None, "当前导入尚未支持此控制器"
    if f"__jm__{node.get('testname', '')}__idx" in reserved_names:
        return None, "原脚本引用从0开始的JMeter循环索引，平台循环索引从1开始"

    message = ""
    if kind == "LoopController":
        # hashTree前一个元素是所属控制器，非重置的内部循环耗尽后无法按平台规则再次进入。
        if props.get("LoopController.continue_forever", "true").lower() != "true":
            owners = (tree.getprevious() for tree in node.iterancestors("hashTree"))
            if any(owner is not None and (owner.get("testclass") or owner.tag) in _LOOP_CONTROLLERS for owner in owners):
                return None, "内部循环结束后的重置行为与平台不同，请确认再次进入时应执行的次数"
        count = props.get("LoopController.loops", "")
        ref = _REFERENCE.fullmatch(count)
        if len(count) > 512:
            return None, "循环次数表达式超过平台字段长度"
        random_count = _RANDOM_COUNT.fullmatch(count)
        if random_count and 1 <= int(random_count[1]) <= int(random_count[2]) <= _MAX_LOOP_ROUNDS:
            count = parse_jmeter_template(count).converted
        elif ref and ref[1] in available and ref[1] not in variables:
            message = "已保留动态次数循环，请确认运行时变量为1至100的整数后启用"
        else:
            resolved = variables.get(ref[1], "") if ref else count
            if not re.fullmatch(r"[0-9]{1,3}", resolved) or not 1 <= int(resolved) <= _MAX_LOOP_ROUNDS:
                return None, "循环次数来源未知、为无限或超出平台支持的1至100次"
        fields = {"loop_mode": AutoTestLoopMode.COUNT.value, "loop_maximums": count}
    elif kind == "ForeachController":
        fields, message = _foreach_fields(props, variables, reserved_names)
    else:
        fields, message = _while_fields(props.get("WhileController.condition", ""), variables, available, while_writes or set())
        if fields:
            # 沿用脚本编辑器的条件循环超时，MCP编译也要求指定正数超时。
            fields["loop_timeout"] = 120
    if fields is None:
        return None, message
    # 原生循环每轮都会写索引，即使源脚本不用索引也必须分配独立名称。
    prefix = "jmx_loop_" + hashlib.sha256(node_ref.encode()).hexdigest()[:12]
    index_name = prefix
    suffix = 0
    while index_name in reserved_names or index_name == fields.get("loop_value"):
        suffix += 1
        index_name = f"{prefix}_{suffix}"
    reserved_names.add(index_name)
    return {
        "step_type": AutoTestStepType.LOOP.value,
        "loop_index": index_name,
        "loop_on_error": AutoTestLoopErrorStrategy.CONTINUE.value,
        **fields,
    }, message


def query_poll(node: etree._Element, column: str, known: set[str], ref: str) -> tuple[list[dict], str, str] | None:
    """识别查到记录即退出的轮询处理器并将等待放入原生条件分支。

    :param node: 查询后的内联脚本
    :param column: 计数查询的返回列
    :param known: 查询前已知变量
    :param ref: 来源步骤标识
    :return: 更新和等待步骤、标记名及原有计数变量名
    """
    from applications.mcp.services.jmeter.scripting.compiler import ScriptCompiler, checked
    from applications.mcp.services.jmeter.scripting.script import script_text

    if (node.findtext("*[@name='scriptLanguage']", "groovy") != "groovy"
            or any(node.findtext(f"*[@name='{key}']") for key in ("filename", "parameters", "Sample.scope"))):
        return None
    try:
        tokens = ScriptCompiler(script_text(node), "", "").tokens
    except ValueError:
        return None
    # 仅忽略纯日志，不接受额外的跳出、赋值、脚本调用或可执行插值。
    text = " ".join(tokens)
    text = re.sub(r'log \. info \( "(?:[^"{}$]|\$\{\w+\})*" \) ', "", text)
    match = re.fullmatch(
        r'def (\w+) = vars \. get \( "([\w.-]+)" \) == null \? "0" : vars \. get \( "\2" \) '
        r'def (\w+) = vars \. get \( "([\w.-]+)" \) \. toBigDecimal \( \) '
        r'if \( \3 == 0 \) \{ \} if \( \1 != "0" \) \{ vars \. put \( "([\w.-]+)" , "0" \) \} '
        r'else \{ Thread \. sleep \( (\d{1,6}) \) vars \. put \( "\4" , \( \3 - 1 \) \. toString \( \) \) \}', text)
    if not match or match[2] != column + "_1" or not 0 < int(match[6]) <= 300000:
        return None
    row, counter, flag = match[2], match[4], match[5]
    if not {flag, counter} <= known or len({flag, counter, row}) < 3 or match[1] == match[3]:
        return None
    code = checked(f"""def run() -> dict:
    count = session_variables.get({row!r}) or '0'
    left = decimal.Decimal(str(session_variables[{counter!r}]))
    if str(count) != '0':
        return {{{flag!r}: '0'}}
    return {{{flag!r}: session_variables[{flag!r}], {counter!r}: str(left - 1)}}""")
    update = dict(step_type=AutoTestStepType.PYTHON.value, step_name="更新查询轮询标记", code=code, _ref=ref)
    timer = dict(step_type=AutoTestStepType.WAIT.value, step_name="等待下一次查询", wait=int(match[6]) / 1000,
                 _ref=ref + "_retry_wait")
    condition = _condition("$" + "{" + flag + "}", AutoTestAssertionOperation.EQUAL, "1")
    branch = dict(step_type=AutoTestStepType.IF.value, step_name="查询未命中时等待", _ref=ref + "_retry",
                  branch_items=[dict(branch_type=AutoTestBranchType.IF.value, branch_conditions=condition,
                                     branch_children=[timer])])
    return [update, branch], flag, counter
