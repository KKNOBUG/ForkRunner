"""将JMeter模板中的时间和随机函数转换为平台运行时占位符。"""

import re
from dataclasses import dataclass, field
from string import digits

from applications.mcp.runtime.generators import GENERATORS, MAX_RANDOM_STRING_LENGTH, TEXT_MARKER, is_imported_text
from common.generate_utils import GENERATE

# 只识别不会因JMeter版本或区域设置改变含义的日期字段。
_DATE_FIELDS = {
    "yyyy": "%Y", "yy": "%y", "MM": "%m", "dd": "%d", "HH": "%H", "hh": "%I",
    "mm": "%M", "ss": "%S", "SSS": "%f",
}
_DATE_ALIASES = {"YMD": "yyyyMMdd", "HMS": "HHmmss", "YMDHMS": "yyyyMMdd-HHmmss"}
_FORMAT_CODES = {pattern: code for code, pattern in GENERATE.formats.items()}
_DATE_PART = re.compile(r"'([A-Za-z0-9 :/._-]+)'|([A-Za-z])\2*|[0-9 :/._年月日时分秒-]+")
_LONG = re.compile(r"[+-]?[0-9]{1,19}")
_VARIABLE = re.compile(r"[\w.:-]+")
_ARG_VARIABLE = re.compile(r"\$\{(?!__)[\w.:-]+\}")
_CALL = re.compile(r"(__[A-Za-z]\w*)(?:\(([^(){}\\]*)\))?", re.ASCII)
_CALL_NAME = re.compile(r"(__[A-Za-z]\w{0,63})\b", re.ASCII)
_BRACE = re.compile(r"[{}]")
# 值为最后一个可选回写参数的零基位置。
_WRITE_ARGUMENT = {"__time": 1, "__Random": 2, "__RandomString": 2}
_FUNCTIONS = set(_WRITE_ARGUMENT) | {"__UUID"}
_ARGUMENT_HINTS = {
    "__time": "暂不支持该日期格式或时间戳除数",
    "__Random": "需提供有效的固定整数上下界",
    "__RandomString": f"需提供受支持的字符集及0至{MAX_RANDOM_STRING_LENGTH}的固定长度",
    "__UUID": "该函数不接受参数",
}


@dataclass
class JmeterTemplate:
    """保存转换后的模板及判定执行行为所需的来源信息。"""

    converted: str
    literal: str
    unsupported: list[str] = field(default_factory=list)
    variables: set[str] = field(default_factory=set)
    writes: set[str] | None = field(default_factory=set)
    has_functions: bool = False
    output_chars: str = ""

    def as_text(self) -> str:
        """生成保留JMeter文本插值语义的平台表达式。

        :return: 可用于请求参数或会话变量的原生模板
        """
        if self.unsupported or not (self.has_functions or self.variables):
            return self.converted
        # 把JMeter的插值语义保存在模板内，调试、发布及任务执行无需更改平台算术规则。
        if self.converted.startswith(("{", "[")):
            return TEXT_MARKER + self.converted
        mixed = self.literal and self.converted.count("${") > 1
        numeric = re.fullmatch(r"[\d+\-*/().\s]+", self.literal) and re.search(r"[+\-*/]", self.literal)
        if (mixed or numeric) and not is_imported_text(self.converted):
            return TEXT_MARKER + self.converted
        return self.converted


def _time_call(pattern: str) -> tuple[str, str] | None:
    """为JMeter日期格式选择平台运行时函数。

    :param pattern: 日期格式或毫秒除数
    :return: 平台函数调用文本和可能输出的字符，格式不支持时返回空值
    """
    if not pattern:
        return "generate_epoch_milliseconds()", digits
    if re.fullmatch(r"/[0-9]+", pattern):
        divisor = pattern[1:]
        if len(divisor) <= 19 and 0 < int(divisor) < 2**63:
            return f"generate_epoch_milliseconds(divisor={int(divisor)})", digits
        return None
    pattern = _DATE_ALIASES.get(pattern, pattern)
    fields = []
    output_chars = []
    pos = 0
    while pos < len(pattern):
        match = _DATE_PART.match(pattern, pos)
        if not match:
            return None
        token = match[0]
        if match[2]:
            if token not in _DATE_FIELDS:
                return None
            fields.append(_DATE_FIELDS[token])
            output_chars.append(digits)
        else:
            literal = match[1] if match[1] is not None else token
            fields.append(literal)
            output_chars.append(literal)
        pos = match.end()
    fmt = "".join(fields)
    # 普通日期使用平台格式编号。JMeter的SSS固定为三位，不能套用六位微秒格式。
    if "%f" in fmt:
        return f"generate_datetime_milliseconds(fmt={fmt!r})", "".join(output_chars)
    return f"generate_datetime(fmt={_FORMAT_CODES.get(fmt, fmt)!r})", "".join(output_chars)


def _native_call(name: str, args: list[str]) -> tuple[str, str] | None:
    """将已分词且没有回写的参数转换为原生函数调用。

    :param name: JMeter函数名
    :param args: 字面量参数
    :return: 平台函数调用文本和可能输出的字符，参数不支持时返回空值
    """
    if name == "__time" and len(args) <= 2:
        return _time_call(args[0] if args else "")
    if name == "__UUID" and not args:
        return "generate_uuid()", digits + "abcdef-"
    if name == "__Random" and len(args) in (2, 3):
        bounds = [arg.strip() for arg in args[:2]]
        if all(_LONG.fullmatch(bound) for bound in bounds):
            low, high = map(int, bounds)
            # JMeter使用Java long并取max+1作为开区间上界。
            if -(2**63) <= low <= high < 2**63 - 1:
                return f"generate_random_int(min_={low}, max_={high})", digits + ("-" if low < 0 else "")
    if name == "__RandomString" and len(args) in (2, 3):
        length, alphabet = args[0].strip(), args[1].strip(" \t\r\n")
        if (length.isascii() and length.isdecimal() and len(length) <= len(str(MAX_RANDOM_STRING_LENGTH))
                and int(length) <= MAX_RANDOM_STRING_LENGTH and alphabet):
            # 引号和反斜线影响嵌入JSON的调用文本；非BMP字符在Java按UTF-16单元计长。
            if all(char.isprintable() and ord(char) <= 0xFFFF and char not in "'\"${}" for char in alphabet):
                # 完整且等权的十进制字符集使用平台默认值，重复字符必须保留原抽取权重。
                default_digits = len(alphabet) == len(digits) and set(alphabet) == set(digits)
                charset = "" if default_digits else f", alphabet={alphabet!r}"
                return f"generate_random_string(length={int(length)}{charset})", alphabet if int(length) else ""
    return None


def _placeholder_end(text: str, start: int) -> int:
    """寻找整个占位符的结束位置以保留不支持的嵌套表达式。

    :param text: 原模板
    :param start: 起始花括号之后的位置
    :return: 闭合花括号后一位，未闭合为负一
    """
    depth = 1
    for brace in _BRACE.finditer(text, start):
        depth += 1 if brace[0] == "{" else -1
        if not depth:
            return brace.end()
    return -1


def _convert_slot(source: str, result: JmeterTemplate, output_chars: set[str]) -> str | None:
    """转换一个完整占位符并收集其引用和可能的回写。

    :param source: 原始占位符正文
    :param result: 当前模板的转换信息
    :param output_chars: 已转换函数可能输出的字符
    :return: 成功转换的完整原生占位符或空值
    """
    name_match = _CALL_NAME.match(source)
    name = name_match[0] if name_match else ""
    if _VARIABLE.fullmatch(source) and source not in _FUNCTIONS:
        result.variables.add(source)
        return None
    call = _CALL.fullmatch(source)
    dynamic_args = False
    if not call and name in _WRITE_ARGUMENT and "${" in source:
        # 用XML中不会出现的字符标记普通变量引用，从而识别已知位置上的回写目标。
        call = _CALL.fullmatch(_ARG_VARIABLE.sub("\x00", source))
        dynamic_args = bool(call)
    reason = "暂不支持此函数"
    if call and name in _FUNCTIONS:
        args = call[2].split(",") if call[2] else []
        target_index = _WRITE_ARGUMENT.get(name)
        if target_index is not None and len(args) > target_index + 1:
            reason = "参数个数不正确"
        elif target_index is not None and len(args) > target_index and args[target_index].strip():
            reason = "暂不支持将结果写回变量"
            if "\x00" in args[target_index]:
                result.writes = None
            elif result.writes is not None:
                result.writes.add(args[target_index].strip())
        elif dynamic_args:
            reason = "含动态参数或嵌套调用"
        else:
            native = _native_call(name, args)
            if native is not None:
                result.has_functions = True
                call_text, chars = native
                output_chars.update(chars)
                prefix = "mcp_" if call_text.partition("(")[0] in GENERATORS else ""
                return "${" + prefix + call_text + "}"
            reason = _ARGUMENT_HINTS[name]
    elif name in _FUNCTIONS:
        reason = "含动态参数或嵌套调用" if "${" in source else "含不支持的转义字符或参数格式"
    if not call and (name in _WRITE_ARGUMENT or "${__" in source):
        # 动态参数里也可能写变量，未知回写范围由调用方按不确定来源处理。
        result.writes = None
    label = f"{name}（{reason}）" if name else "未识别的占位表达式"
    result.unsupported.append(label)
    return None


def parse_jmeter_template(text: str) -> JmeterTemplate:
    """静态转换模板并收集原变量与未转换的表达式。

    :param text: JMX中的原始字段文本
    :return: 原生模板、字面文本、未转换表达式、变量依赖和回写范围
    """
    result = JmeterTemplate(converted=text, literal=text)
    if "${" not in text:
        return result
    translated = []
    literals = []
    output_chars: set[str] = set()
    pos = 0
    while (start := text.find("${", pos)) != -1:
        end = _placeholder_end(text, start + 2)
        literals.append(text[pos:start])
        translated.append(text[pos:start])
        if end < 0:
            result.unsupported.append("未闭合的占位表达式")
            translated.append(text[start:])
            pos = len(text)
            break
        if start and text[start - 1] == "\\":
            result.unsupported.append("转义占位符")
            replacement = None
        else:
            replacement = _convert_slot(text[start + 2:end - 1], result, output_chars)
        translated.append(text[start:end] if replacement is None else replacement)
        pos = end
    literals.append(text[pos:])
    translated.append(text[pos:])
    result.literal = "".join(literals)
    result.converted = "".join(translated)
    result.output_chars = "".join(sorted(output_chars))
    result.unsupported = list(dict.fromkeys(result.unsupported))
    return result
