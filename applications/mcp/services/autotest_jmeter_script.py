"""静态翻译JMeter脚本的有限语法，未知语句使整个组件转人工处理。"""

import ast
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass

from lxml import etree

from applications.autotest.services.autotest_runtime.sandbox import UserCodeSandbox

_TOKEN = re.compile(
    r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[A-Za-z_]\w*|\d+"""
    r"""|==|!=|>=|<=|\+\+|\+=|->|&&|\|\||\?:|[^\s]""", re.S,
)
_NAME = re.compile(r"[A-Za-z_]\w*")
_VAR = re.compile(r"[\w.-]{1,255}")
_TYPES = {"String", "int", "def", "boolean", "long", "HTTPSamplerProxy"}
_OPERATORS = {"||": "or", "&&": "and", "==": "==", "!=": "!=", ">": ">", "<": "<",
              "<=": "<=", ">=": ">=", "+": "+", "-": "-", "?:": "or"}
_IMPORTS = {"java.net.URLDecoder", "groovy.json.JsonSlurper", "groovy.json.JsonOutput",
            "org.apache.jmeter.protocol.http.sampler.HTTPSamplerProxy", "java.util.Random"}
_SENSITIVE = re.compile(r"password|passwd|secret|authorization|cookie|token|api[_-]?key|credential", re.I)
_DATES = {"yyyy": "%Y", "MM": "%m", "dd": "%d", "HH": "%H", "mm": "%M", "ss": "%S"}
_DECODE = """b''.join(bytes.fromhex(part[1:]) if part.startswith('%') else part.encode()
                     for part in re.findall(r'%[0-9a-fA-F]{{2}}|[^%]', {}.replace('+', ' '))).decode('utf-8', 'replace')"""


@dataclass
class Translation:
    """只保留生成代码和静态可确认的变量产出。"""

    code: str
    writes: set[str]
    assertion: str = ""
    pending: bool = False
    may_write: set[str] | None = None
    definitions: list[dict] | None = None


def script_text(node: etree._Element) -> str:
    """读取内联脚本。

    :param node: 脚本组件
    :return: 原始脚本文本
    """
    return node.findtext("*[@name='script']") or node.findtext("*[@name='BeanShellAssertion.query']") or ""


def checked(code: str) -> str:
    """校验生成结果长度、语法和平台占位符边界。

    :param code: 生成的函数
    :return: 可写入平台的源码
    :raises ValueError: 不可保存或会触发二次插值
    """
    if len(code) > UserCodeSandbox.MAX_CODE_LENGTH or "$" + "{" in code:
        raise ValueError("生成代码无法安全保存")
    ast.parse(code)
    return code


class ScriptCompiler:
    """只输出固定Python模板、转义常量和局部变量。"""

    def __init__(self, text: str, sampler: str, assertion: str) -> None:
        """初始化本次脚本翻译。

        :param text: 内联脚本
        :param sampler: 原采样器名称
        :param assertion: 断言结果变量
        :return: 无
        """
        if not text.strip() or len(text) > 65536 or _SENSITIVE.search(text):
            raise ValueError("需人工核对脚本或敏感字段")
        self.tokens = [m[0] for m in _TOKEN.finditer(text) if not m[0].startswith(("//", "/*"))]
        # 只折叠全脚本单次赋值的变量，避免后一次循环读到前一次重赋的新值。
        self.assignments = Counter(
            name for name, op in zip(self.tokens, self.tokens[1:]) if op in ("=", "+=", "++", "in", "->")
        )
        self.pos = 0
        self.sampler = sampler
        self.assertion = assertion
        self.locals: set[str] = set()
        self.writes: set[str] = set()
        self.may_write: set[str] | None = set()
        self.maps: dict[str, set[str]] = {}
        self.loop_keys: tuple[str, set[str]] | None = None
        self.arrays: set[str] = set()
        self.list_maps: set[str] = set()
        self.literals: dict[str, str] = {}
        self.randoms: set[str] = set()
        self.aliases: dict[str, str] = {}
        self.in_count_loop = False
        self.range_index = ""
        self.handles_argument_error = False
        self.lines = ["def run() -> dict:", "    values = dict(session_variables)", "    output = {}"]
        if assertion:
            self.locals.update({"Failure", "FailureMessage"})
            self.lines.extend(["    v_Failure = False", "    v_FailureMessage = ''"])

    def peek(self) -> str:
        """查看当前词元。

        :return: 当前词元或空串
        """
        return self.tokens[self.pos] if self.pos < len(self.tokens) else ""

    def accept(self, *tokens: str) -> bool:
        """匹配并消费固定语法片段。

        :param tokens: 预期词元
        :return: 是否完整匹配
        """
        if self.tokens[self.pos:self.pos + len(tokens)] != list(tokens):
            return False
        self.pos += len(tokens)
        return True

    def take(self, expected: str = "") -> str:
        """消费一个必需词元。

        :param expected: 固定词元
        :return: 实际词元
        :raises ValueError: 语法不匹配
        """
        token = self.peek()
        if not token or expected and token != expected:
            raise ValueError("语法不匹配")
        self.pos += 1
        return token

    def name(self) -> str:
        """读取局部变量名。

        :return: 符合限定语法的名称
        :raises ValueError: 非标识符
        """
        name = self.take()
        if not _NAME.fullmatch(name):
            raise ValueError("不支持该变量名")
        return name

    def string(self, token: str) -> str:
        """把字面量和字符串中的简单变量编为字典读取。

        :param token: 带引号的字符串
        :return: 转义的Python表达式
        :raises ValueError: 字符串含动态调用
        """
        # JMX在Groovy字符串和正则层分别转义方括号。
        token = re.sub(r"\\{3}([\[\]])", r"\\\\\1", token)
        if re.search(r"\\(?![nrt'\"\\])", token.replace("\\\\", "")):
            raise ValueError("不支持该转义")
        if not token.startswith(("'", '"')):
            raise ValueError("仅支持固定文本")
        text = ast.literal_eval(token)
        parts = re.split(r"\$\{([\w.-]+)\}", text)
        if any("$" + "{" in p or (token[0] == '"' and re.search(r"\$\w", p)) for p in parts[::2]):
            raise ValueError("不支持动态表达式")
        if len(parts) == 1:
            return repr(text)
        for i in range(1, len(parts), 2):
            key = parts[i]
            parts[i] = f"str(v_{key})" if key in self.locals else f"str(session_variables[{key!r}])"
        return "(" + " + ".join(p if i % 2 else repr(p) for i, p in enumerate(parts)) + ")"

    def expression(self) -> str:
        """翻译简单表达式，保持加法与比较的求值优先级。

        :return: 受限表达式源码
        """
        # 两个局部量仍为同一赋值时，短路或的右侧不会执行。只折叠完整的简单比较。
        guard = self.tokens[self.pos:self.pos + 8]
        if (len(guard) == 8 and guard[1::2] == ["==", "||", "==", ")"]
                and self.aliases.get(guard[0]) == guard[2] and guard[4] == guard[0] and _NAME.fullmatch(guard[6])):
            self.pos += 7
            return "True"
        parts = [self.product()]
        while self.peek() in _OPERATORS:
            op = _OPERATORS[self.take()]
            operand = self.product()
            if (op == "+" and self.range_index and operand == "v_" + self.range_index
                    and parts[0].startswith(("'", '"'))):
                operand = f"str({operand})"
            parts.extend([op, operand])
        result = "(" + " ".join(parts) + ")" if len(parts) > 1 else parts[0]
        if self.accept("as", "String"):
            result = f"str({result})"
        if self.accept("?"):
            yes = self.expression()
            self.take(":")
            no = self.expression()
            # 固定标识决定的分支只读取被选中的一侧，另一侧不产生查库依赖。
            if (len(parts) == 3 and parts[1] in ("==", "!=") and parts[0].startswith("v_")
                    and parts[0][2:] in self.literals and parts[2].startswith(("'", '"'))):
                equal = self.literals[parts[0][2:]] == ast.literal_eval(parts[2])
                result = yes if equal == (parts[1] == "==") else no
            else:
                result = f"({yes} if {result} else {no})"
        return result

    def product(self) -> str:
        """按乘除优先级翻译十进制金额计算。

        :return: 数值表达式
        :raises ValueError: 含有字符串字面量的乘除运算
        """
        result = self.atom()
        while self.peek() in ("*", "/"):
            op = self.take()
            right = self.atom()
            if result.startswith(("'", '"')) or right.startswith(("'", '"')):
                raise ValueError("不支持字符串乘除")
            result = f"(decimal.Decimal(str({result})) {op} decimal.Decimal(str({right})))"
        return result

    def atom(self) -> str:
        """映射单个操作数及允许的方法调用。

        :return: Python操作数
        :raises ValueError: 不支持的操作
        """
        if self.accept("-", "("):
            value = self.expression()
            self.take(")")
            return f"(-decimal.Decimal(str({value})))"
        if self.accept("-"):
            number = self.take()
            if not number.isdecimal() or len(number) > 18:
                raise ValueError("仅支持固定负整数")
            if self.peek() == "." and self.pos + 1 < len(self.tokens) and self.tokens[self.pos + 1].isdecimal():
                self.take(".")
                fraction = self.take()
                if len(fraction) > 18:
                    raise ValueError("小数位数超限")
                return f"decimal.Decimal('-{number}.{fraction}')"
            return str(-int(number))
        if self.accept("!"):
            return f"(not {self.atom()})"
        if self.accept("(", "1", ".", "."):
            size = int(self.take())
            if not 1 <= size <= 256 or not self.accept(")", ".", "collect", "{") or self.name() not in self.randoms:
                raise ValueError("不支持的随机序列")
            if not self.accept(".", "nextInt", "(", "10", ")", "}", ".", "join", "(", ")"):
                raise ValueError("仅支持十进制随机串")
            return f"''.join(str(random.randrange(10)) for _ in range({size}))"
        if self.accept("(", "HTTPSamplerProxy", ")", "sampler"):
            return "v_sampler"
        if self.accept("("):
            result = self.expression()
            self.take(")")
        elif self.accept("vars", ".", "get", "("):
            result = f"values.get({self.expression()})"
            self.take(")")
        elif self.accept("new", "JsonSlurper", "(", ")", ".", "parseText", "("):
            result = f"json.loads({self.expression()})"
            self.take(")")
        elif self.accept("JsonOutput", ".", "toJson", "("):
            result = f"json.dumps({self.expression()}, separators=(',', ':'))"
            self.take(")")
        elif self.accept("System", ".", "currentTimeMillis", "(", ")"):
            result = "int(time.time() * 1000)"
        elif self.accept("new", "Random", "(", ")", ".", "nextInt", "("):
            limit = int(self.take())
            if not 0 < limit <= 2147483647:
                raise ValueError("随机边界无效")
            result = f"random.randrange({limit})"
            self.take(")")
        elif self.accept("new", "Date", "(", ")"):
            result = "datetime.now()"
        elif self.accept("new", "Random", "(", ")"):
            result = "random"
        elif self.accept("Math", ".", "abs", "("):
            result = f"abs({self.expression()})"
            self.take(")")
        elif self.accept("Integer", ".", "parseInt", "("):
            result = f"int({self.expression()})"
            self.take(")")
        elif self.accept("ctx", ".", "getCurrentSampler", "(", ")"):
            self.accept(".", "getName", "(", ")")
            result = repr(self.sampler)
        elif self.accept("httpsampler", ".", "getName", "(", ")"):
            result = repr(self.sampler)
        elif self.accept("URLDecoder", ".", "decode", "("):
            value = self.expression()
            self.take(",")
            if self.take().strip("'\"").lower().replace("-", "") != "utf8":
                raise ValueError("编码不受支持")
            self.take(")")
            result = _DECODE.format(value)
        else:
            token = self.take()
            if token.startswith(("'", '"')):
                result = self.string(token)
            elif token in self.locals:
                result = "v_" + token
                if token in self.maps and self.accept("["):
                    key = self.string(self.take())
                    self.take("]")
                    result += f".get({key})"
                elif token in self.arrays and self.accept("["):
                    index = self.take()
                    if index in self.locals:
                        index = "v_" + index
                    elif not index.isdecimal() or len(index) > 4:
                        raise ValueError("数组索引未定义")
                    self.take("]")
                    result += f"[{index}]"
            elif token.isdecimal() and len(token) <= 18:
                result = str(int(token))
                if self.peek() == "." and self.pos + 1 < len(self.tokens) and self.tokens[self.pos + 1].isdecimal():
                    self.take(".")
                    fraction = self.take()
                    if len(fraction) > 18:
                        raise ValueError("小数位数超限")
                    result = f"decimal.Decimal('{result}.{fraction}')"
            elif token in ("false", "true", "null"):
                result = {"false": "False", "true": "True", "null": "None"}[token]
            else:
                raise ValueError("未知表达式")
        while self.accept("."):
            method = self.name()
            self.take("(")
            if len(result) > UserCodeSandbox.MAX_CODE_LENGTH:
                raise ValueError("表达式过长")
            if method in ("toString", "trim", "toInteger", "toUpperCase", "toLowerCase"):
                result = {"toString": f"str({result})", "trim": f"{result}.strip()", "toInteger": f"int({result})",
                          "toUpperCase": f"{result}.upper()", "toLowerCase": f"{result}.lower()"}[method]
            elif method == "toBigDecimal":
                result = f"decimal.Decimal(str({result}))"
            elif method == "stripTrailingZeros":
                result += ".normalize()"
            elif method == "setScale":
                scale = int(self.take())
                if not 0 <= scale <= 18 or not self.accept(",", "BigDecimal", ".", "ROUND_HALF_UP"):
                    raise ValueError("不支持该舍入方式")
                result += f".quantize(decimal.Decimal('1e-{scale}'), rounding=decimal.ROUND_HALF_UP)"
            elif method in ("length", "size"):
                result = f"len({result})"
            elif method == "substring":
                start = int(self.take())
                self.take(",")
                if result.startswith("v_") and self.accept(result[2:], ".", "size", "(", ")"):
                    if not 0 <= start <= 65536:
                        raise ValueError("截取范围无效")
                    result = f"{result}[{start}:]"
                else:
                    end = int(self.take())
                    if not 0 <= start <= end <= 65536:
                        raise ValueError("截取范围无效")
                    result = f"{result}[{start}:{end}]"
            elif method == "format" and (result == "datetime.now()" or result.startswith("v_")):
                fmt = ast.literal_eval(self.take())
                millis = fmt.endswith("SSS")
                if millis:
                    fmt = fmt[:-3]
                if not re.fullmatch(r"(?:yyyy|MM|dd|HH|mm|ss|[- :/])+", fmt):
                    raise ValueError("日期格式未映射")
                fmt = re.sub("|".join(_DATES), lambda m: _DATES[m[0]], fmt)
                if millis:
                    fmt += "%f"
                result = f"{result}.strftime({fmt!r})" + ("[:-3]" if millis else "")
            elif method == "matches":
                token = self.take()
                pattern = self.literals.get(token) if token in self.locals else ast.literal_eval(self.string(token))
                if not pattern or not re.fullmatch(r"\(\.\*\)(?:[^\\*+?^$(){}|\[\]]|\\[\[\].]){1,512}\(\.\*\)", pattern):
                    raise ValueError("仅支持固定文本包含判断")
                # 仅在固定长度的匹配段中查找，避免前后通配符在长响应上反复回溯。
                result = f"(re.search({pattern[4:-4]!r}, {result}) is not None and '\\n' not in {result} and '\\r' not in {result})"
            elif method in ("equals", "get", "startsWith", "contains"):
                arg = self.expression()
                result = {"equals": f"({result} == {arg})", "get": f"{result}.get({arg})",
                          "startsWith": f"{result}.startswith({arg})", "contains": f"({arg} in {result})"}[method]
            else:
                raise ValueError("未知方法")
            self.take(")")
        return result

    def text_list(self) -> str:
        """读取有界的字符串列表。

        :return: Python列表表达式
        :raises ValueError: 元素过多或不是文本
        """
        items = []
        while not self.accept("]"):
            if len(items) >= 128:
                raise ValueError("列表元素过多")
            items.append(self.string(self.take()))
            if not self.accept(","):
                self.take("]")
                break
        return "[" + ", ".join(items) + "]"

    def mapping(self, name: str) -> str:
        """转换静态键的Groovy映射。

        :param name: 映射名称
        :return: Python字典
        """
        items = []
        keys = set()
        nested = False
        while not self.accept("]"):
            key = self.string(self.take())
            if key.startswith(("'", '"')):
                keys.add(ast.literal_eval(key))
            self.take(":")
            is_list = self.accept("[")
            if items and is_list != nested:
                raise ValueError("不支持混合列表和标量")
            nested = is_list
            value = self.text_list() if nested else self.expression()
            items.append(f"{key}: {value}")
            if not self.accept(","):
                self.take("]")
                break
        if nested:
            self.list_maps.add(name)
        self.maps[name] = keys
        return "{" + ", ".join(items) + "}"

    def indexed_loop(self, prefix: str, depth: int, in_loop: bool) -> None:
        """按声明顺序遍历静态映射及其字段列表。

        :param prefix: 当前行缩进
        :param depth: 缩进层数
        :param in_loop: 是否位于外层映射遍历中
        :return: 无
        :raises ValueError: 遍历源不固定或超出支持的层数
        """
        source = self.take()
        self.take(".")
        self.take("eachWithIndex")
        self.take("{")
        key = self.name()
        self.take(",")
        if source in self.list_maps and not in_loop:
            value = self.name()
            self.take(",")
            self.arrays.add(value)
            self.locals.add(value)
            target = f"(v_{key}, v_{value})"
            iterable = f"v_{source}.items()"
        elif source in self.arrays and in_loop and depth <= 4:
            value = ""
            target, iterable = f"v_{key}", f"v_{source}"
        else:
            raise ValueError("仅支持嵌套字段列表")
        index = self.name()
        self.locals.update((key, index))
        self.take("->")
        self.lines.append(prefix + f"for v_{index}, {target} in enumerate({iterable}):")
        self.block(depth + 1, True)
        self.take("}")
        self.arrays.discard(value)

    def block(self, depth: int, in_loop: bool = False) -> set[str]:
        """逐句转换完整代码块。

        :param depth: Python缩进层数
        :param in_loop: 是否已处在映射遍历内
        :return: 当前块确定写入的变量名
        :raises ValueError: 超出支持范围
        """
        if depth > 12:
            raise ValueError("嵌套过深")
        prefix = "    " * depth
        start = len(self.lines)
        written = set()
        while self.peek() and self.peek() != "}":
            if self.accept(";"):
                continue
            if self.accept("if", "("):
                self.lines.append(prefix + "if " + self.expression() + ":")
                self.take(")")
                self.take("{")
                common = self.block(depth + 1, in_loop)
                self.take("}")
                while self.accept("else"):
                    conditional = self.accept("if", "(")
                    if conditional:
                        self.lines.append(prefix + "elif " + self.expression() + ":")
                        self.take(")")
                    else:
                        self.lines.append(prefix + "else:")
                    self.take("{")
                    common.intersection_update(self.block(depth + 1, in_loop))
                    self.take("}")
                    if not conditional:
                        # 只有穷尽分支且每条路径都写入，后续请求才能依赖该值。
                        written.update(common)
                        break
            elif self.in_count_loop and not in_loop and self.accept("continue"):
                self.accept(";")
                self.lines.append(prefix + "continue")
            elif self.accept("String", "[", "]"):
                self.fixed_array(prefix)
            elif self.accept("for", "(", "int"):
                self.count_loop(prefix, depth, in_loop)
            elif self.accept("for", "("):
                index = self.name()
                self.take("in")
                start_index = int(self.take())
                self.take(".")
                self.take(".")
                end_index = int(self.take())
                if self.in_count_loop or in_loop or not 0 <= start_index <= end_index < start_index + 100:
                    raise ValueError("仅支持单层固定升序范围")
                self.take(")")
                self.take("{")
                self.locals.add(index)
                self.lines.append(prefix + f"for v_{index} in range({start_index}, {end_index + 1}):")
                self.in_count_loop = True
                self.range_index = index
                self.block(depth + 1)
                self.range_index = ""
                self.in_count_loop = False
                self.take("}")
            elif self.handles_argument_error and self.accept("throw", "new", "IllegalArgumentException", "("):
                self.string(self.take())
                self.take(")")
                self.lines.append(prefix + "raise ValueError('查询行缺少必要字段')")
            elif self.peek() in self.arrays and self.tokens[self.pos + 1:self.pos + 3] == [".", "each"] and not in_loop:
                source = self.take()
                self.take(".")
                self.take("each")
                self.take("{")
                item = self.name()
                self.take("->")
                self.locals.add(item)
                self.lines.append(prefix + f"for v_{item} in v_{source}:")
                self.block(depth + 1, True)
                self.take("}")
            elif self.tokens[self.pos + 1:self.pos + 3] == [".", "eachWithIndex"]:
                self.indexed_loop(prefix, depth, in_loop)
            elif self.peek() in self.arrays and self.tokens[self.pos + 1:self.pos + 2] == ["["] and not in_loop:
                name = self.take()
                self.take("[")
                position = int(self.take())
                self.take("]")
                self.take("=")
                self.lines.append(prefix + f"v_{name}[{position}] = {self.expression()}")
            elif self.peek() in self.maps and self.tokens[self.pos + 1:self.pos + 2] == ["["] and not in_loop:
                name = self.take()
                self.take("[")
                key = self.string(self.take())
                self.take("]")
                self.take("=")
                self.maps[name].clear()
                self.list_maps.discard(name)
                self.lines.append(prefix + f"v_{name}[{key}] = {self.expression()}")
            elif self.peek() in self.maps and not in_loop:
                name = self.take()
                if not self.accept(".", "each", "{"):
                    raise ValueError("仅允许遍历静态映射")
                key = self.name()
                self.take(",")
                value = self.name()
                self.take("->")
                self.locals.update((key, value))
                self.lines.append(prefix + f"for v_{key}, v_{value} in v_{name}.items():")
                self.loop_keys = (key, self.maps[name]) if depth == 1 else None
                self.block(depth + 1, True)
                self.loop_keys = None
                self.take("}")
            elif self.accept("vars", ".", "put", "("):
                key = self.expression()
                self.take(",")
                value = self.expression()
                self.take(")")
                if key.startswith(("'", '"')):
                    literal = ast.literal_eval(key)
                    if self.may_write is not None:
                        self.may_write.add(literal)
                    written.add(literal)
                elif depth == 2 and self.loop_keys and key == f"('input.' + v_{self.loop_keys[0]})":
                    # 仅在顶层无条件遍历静态键时，后续查询才确定能读取这些输入。
                    fields = {"input." + field for field in self.loop_keys[1]}
                    self.writes.update(fields)
                    if self.may_write is not None:
                        self.may_write.update(fields)
                else:
                    self.may_write = None
                self.lines.extend([prefix + f"key = {key}", prefix + f"values[key] = output[key] = {value}"])
            elif self.assertion and self.accept("AssertionResult", "."):
                method = self.name()
                if method not in {"setFailure", "setFailureMessage"}:
                    raise ValueError("未知断言方法")
                self.take("(")
                name = "v_Failure" if method == "setFailure" else "v_FailureMessage"
                self.lines.append(prefix + name + " = " + self.expression())
                self.take(")")
            elif self.accept("log", ".", "info", "("):
                self.expression()
                self.take(")")
            elif self.accept("import"):
                path = [self.name()]
                while self.accept("."):
                    path.append(self.name())
                if ".".join(path) not in _IMPORTS:
                    raise ValueError("不支持外部依赖")
            else:
                self.assignment(prefix)
        if len(self.lines) == start:
            self.lines.append(prefix + "pass")
        return written

    def fixed_array(self, prefix: str) -> None:
        """编译BeanShell字段核对所用的固定字符串数组。

        :param prefix: 当前行缩进
        :return: 无
        :raises ValueError: 非固定数组或超过支持范围
        """
        name = self.name()
        if not self.accept("=", "{"):
            raise ValueError("不支持动态数组")
        values = []
        while not self.accept("}"):
            values.append(self.string(self.take()))
            if not self.accept(","):
                self.take("}")
                break
        if len(values) > 128:
            raise ValueError("字段数量超限")
        self.locals.add(name)
        self.arrays.add(name)
        self.lines.append(prefix + f"v_{name} = [" + ", ".join(values) + "]")

    def count_loop(self, prefix: str, depth: int, in_loop: bool) -> None:
        """编译按行核对或按字段逐项比较的有界循环。

        :param prefix: 当前行缩进
        :param depth: 当前层数
        :param in_loop: 是否已在映射遍历内
        :return: 无
        :raises ValueError: 非顺序单层计数循环
        """
        index = self.name()
        if self.in_count_loop or in_loop:
            raise ValueError("不支持嵌套计数循环")
        if self.accept("=", "0", ";", index, "<"):
            array = self.name()
            if array not in self.arrays or not self.accept(".", "length"):
                raise ValueError("需要固定字段数组")
            self.lines.append(prefix + f"for v_{index} in range(len(v_{array})):")
        elif self.accept("=", "1", ";", index, "<="):
            limit = self.name()
            if limit not in self.locals:
                raise ValueError("未知循环次数")
            self.lines.extend([prefix + f"if not 0 <= v_{limit} <= 100:",
                               prefix + "    raise ValueError('核对行数超出范围')",
                               prefix + f"for v_{index} in range(1, v_{limit} + 1):"])
        else:
            raise ValueError("不支持该循环")
        if not self.accept(";", index, "++", ")", "{"):
            raise ValueError("未知步长")
        self.locals.add(index)
        self.in_count_loop = True
        self.block(depth + 1)
        self.in_count_loop = False
        self.take("}")

    def assignment(self, prefix: str) -> None:
        """转换局部赋值和计数器。

        :param prefix: 当前行缩进
        :return: 无
        :raises ValueError: 未声明的写操作
        """
        declared = self.peek() in _TYPES
        if declared:
            self.take()
        name = self.name()
        self.aliases = {k: v for k, v in self.aliases.items() if name not in (k, v)}
        if declared and self.accept(";"):
            return
        if name in self.locals and self.accept("++"):
            self.lines.append(prefix + f"v_{name} += 1")
            return
        op = self.take()
        if op not in ("=", "+=") or op == "+=" and name not in self.locals:
            raise ValueError("不支持该赋值")
        self.list_maps.discard(name)
        self.arrays.discard(name)
        if self.accept("["):
            if self.peek() == "]" or self.tokens[self.pos + 1:self.pos + 2] == [":"]:
                value = self.mapping(name)
            else:
                value = self.text_list()
                self.arrays.add(name)
        else:
            value = self.expression()
        if (prefix == "    " and op == "=" and value.startswith("v_") and value[2:] in self.locals
                and self.assignments[name] == self.assignments[value[2:]] == 1):
            self.aliases[name] = value[2:]
        if not value.startswith("{"):
            self.maps.pop(name, None)
        self.locals.add(name)
        self.literals.pop(name, None)
        if value == "random":
            self.randoms.add(name)
        elif (value.startswith(("'", '"')) and op == "=" and prefix == "    "
              and self.assignments[name] == 1 and isinstance(ast.parse(value, mode="eval").body, ast.Constant)):
            self.literals[name] = ast.literal_eval(value)
        self.lines.append(prefix + f"v_{name} {op} {value}")

    def compile(self) -> Translation:
        """生成单函数步骤并检查是否完整消费脚本。

        :return: 脚本的转换结果
        :raises ValueError: 存在未转换的脚本内容
        """
        # 仅支持整个组件由单个try包裹且catch只有日志的模式，其他异常处理交由人工核对。
        if self.accept("try", "{"):
            self.handles_argument_error = True
            self.lines.append("    try:")
            written = self.block(2)
            if not self.accept("}", "catch", "("):
                raise ValueError("不支持该异常处理")
            typed = self.accept("IllegalArgumentException")
            self.name()
            if not self.accept(")", "{", "log", ".", "error", "("):
                raise ValueError("仅支持记录错误的处理器")
            self.string(self.take())
            self.take(")")
            self.accept(";")
            self.take("}")
            self.lines.append("    except ValueError:" if typed else "    except (ValueError, TypeError, KeyError):")
            self.lines.append("        return output")
            if not typed and not any(token in self.tokens for token in ("throw", "for", "if")):
                self.writes.update(written)
        else:
            self.writes.update(self.block(1))
        if self.peek() or (self.assertion and not any(line.strip().startswith("v_Failure = ") for line in self.lines[5:])):
            raise ValueError("不完整脚本")
        if self.assertion:
            self.lines.append(f"    output[{self.assertion!r}] = 'fail' if v_Failure else 'pass'")
        self.lines.append("    return output")
        return Translation(checked("\n".join(self.lines)), self.writes, self.assertion, may_write=self.may_write)


# 只认可逐句核对过的Groovy辅助函数体。按词元（不含注释、空白、请求模板和调用参数）
# 固定 changeField/removeWithPath/setValueByPath/decodeUnicodeLineByLine 的实现，任何改写转人工。
_JSON_HELPERS = {
    "9ac7e150a11996f50ae33b0a847d61fc5a49577c9e2de4799e6283618e9f593e": "",
    "735fbd6edc9269903030be142adb907eb498f08203cfc0ffdc6d0ba1ab986d51": None,
}
_JSON_HEAD = (
    'import groovy . json . JsonOutput import groovy . json . JsonSlurper import java . net . URLDecoder '
    'import groovy . json . JsonBuilder import java . util . Properties def jsonText = "BODY" '
    'def json = new JsonSlurper ( ) . parseText ( jsonText )'
)
_JSON_TAIL = re.compile(
    r'def jsonresult = changeField \( json \) jsonresult \. each \{ key , value -> setValueByPath \( json , key , value \) \} '
    r'def result = removeWithPath \( json \) \{ key , value , parent , path , fullPath -> value == "([^"\\$]+)" \} '
    r'result = removeWithPath \( result \[ 0 \] \) \{ key , value , parent , path , fullPath -> value \. isEmpty \( \) && '
    r'(?:\( (key == "\w+"(?: \|\| key == "\w+")*) \)|(key == "\w+")) \} def filtered = result \[ 0 \] '
    r'def reqmsg = decodeUnicodeLineByLine \( JsonOutput \. prettyPrint \( JsonOutput \. toJson \( filtered \) \) \) '
    r'vars \. put \( "([\w.-]{1,255})" , reqmsg \) ;?'
)
_JSON_BODY = """
    stack = [(body, '')]
    containers = []
    while stack:
        obj, path = stack.pop()
        containers.append(obj)
        if isinstance(obj, list):
            for i, item in enumerate(obj):
                stack.append((item, path + '[' + str(i) + ']'))
        else:
            for key, item in list(obj.items()):
                field = path + '.' + key if path else key
                if isinstance(item, (dict, list)):
                    stack.append((item, field))
                else:
                    value = session_variables.get(field, missing)
                    if value == omit:
                        del obj[key]
                    else:
                        obj[key] = value
    for obj in reversed(containers):
        if isinstance(obj, list):
            obj[:] = [item for item in obj if item]
        else:
            for key in prune:
                if key in obj and not obj[key]:
                    del obj[key]
    return {output: json.dumps(body, ensure_ascii=False, indent=4) + '\\n'}"""


def _body_template(text: str) -> Translation:
    """把已知路径填充模板编译成只遍历固定JSON结构的步骤。

    :param text: 内联Groovy脚本
    :return: 写回报文的原生Python步骤
    :raises ValueError: 模板或辅助函数超出支持范围
    """
    prefix, raw, suffix = text.split("'''")
    compiler = ScriptCompiler(prefix + '"BODY"' + suffix, "", "")
    tokens = compiler.tokens
    start, end = tokens.index("changeField") - 1, tokens.index("jsonresult") - 1
    helper = hashlib.sha256(" ".join(tokens[start:end]).encode()).hexdigest()
    tail = _JSON_TAIL.fullmatch(" ".join(tokens[end:]))
    if not tail or " ".join(tokens[:start]) != _JSON_HEAD or helper not in _JSON_HELPERS:
        raise ValueError("模板调用或辅助函数发生变化")
    omit, condition, single, output = tail.groups()
    prune = re.findall(r'"(\w+)"', condition or single)
    # Groovy模板允许末字段尾逗号，跳过完整字符串以保留值中的逗号和括号。
    normalized = re.sub(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])', lambda m: "" if m[0] == "," else m[0], raw)
    body = json.loads(normalized)
    if not isinstance(body, dict):
        raise ValueError("需要JSON对象")
    # 忽略即将被变量覆盖的原始值，避免把示例数据复制到Python源码。
    stack = [body]
    while stack:
        obj = stack.pop()
        if isinstance(obj, list):
            if len(obj) > 1 or any(not isinstance(item, dict) for item in obj):
                raise ValueError("仅支持单个对象的模板数组")
            stack.extend(obj)
        else:
            for key, value in obj.items():
                if not re.fullmatch(r"\w+", key) or _SENSITIVE.search(key):
                    raise ValueError("模板含不支持的键")
                if isinstance(value, (dict, list)):
                    stack.append(value)
                else:
                    obj[key] = None
    code = (f"def run() -> dict:\n    body = {body!r}\n    missing = {_JSON_HELPERS[helper]!r}\n"
            f"    omit = {omit!r}\n    prune = {prune!r}\n    output = {output!r}" + _JSON_BODY)
    return Translation(checked(code), {output}, may_write={output})



def _response_program(compiler: ScriptCompiler) -> None:
    """将固定的解码或状态标记模板化简为已有编译器支持的语句。

    :param compiler: 当前响应处理器的编译上下文
    :return: 无
    """
    tokens = [token for token in compiler.tokens if token != ";"]
    literals = [token for token in tokens if token.startswith('"')]
    shape = " ".join("STR" if token.startswith('"') else token for token in tokens)
    decode = (
        "import java . io . UnsupportedEncodingException import java . net . URLDecoder "
        "String encodedText1 = vars . get ( STR ) try { String decodedText1 = URLDecoder . decode ( encodedText1 , STR ) "
        "log . info ( STR + decodedText1 ) vars . put ( STR , decodedText1 ) } "
        "catch ( UnsupportedEncodingException e ) { log . error ( STR + e . toString ( ) ) }"
    )
    status = (
        "try { String code = vars . get ( STR ) if ( code != null && STR . equals ( code ) ) "
        "{ vars . put ( STR , STR ) } else { vars . put ( STR , STR ) } log . info ( STR + code ) } "
        "catch ( Exception e ) { log . error ( STR , e ) vars . put ( STR , STR ) }"
    )
    if any("$" in literal for literal in literals):
        return
    if shape == decode and literals[1].upper() == '"UTF-8"':
        # 固定UTF-8解码不触发UnsupportedEncodingException，保留原始读写变量。
        start = tokens.index("try")
        log = tokens.index("log")
        compiler.tokens = (tokens[tokens.index("String"):start] + tokens[start + 2:log]
                           + tokens[tokens.index("vars", log):tokens.index("}")])
    elif (shape == status and literals[2] == literals[4] == literals[8] and literals[5] == literals[9]
          and all(_VAR.fullmatch(literals[i][1:-1]) for i in (0, 1, 2, 3, 5))):
        compiler.tokens = tokens[2:tokens.index("log")]


def translate(node: etree._Element, sampler: str, ref: str) -> Translation | None:
    """转换内联JSR223或BeanShell断言，不执行原文。

    :param node: 组件
    :param sampler: 采样器名称
    :param ref: 稳定的组件和目标编号
    :return: 完整转换结果，无法等价处理时返回空
    """
    language = node.findtext("*[@name='scriptLanguage']", "groovy")
    if (language.lower() not in ("groovy", "java", "beanshell")
            or node.findtext("*[@name='filename']") or node.findtext("*[@name='BeanShellAssertion.filename']")
            or node.findtext("*[@name='parameters']") or node.findtext("*[@name='Sample.scope']", "parent") not in ("", "parent")):
        return None
    text = script_text(node)
    assertion = "jmx_assert_" + ref if node.tag.endswith("Assertion") else ""
    try:
        if node.tag == "JSR223PreProcessor" and "def changeField" in text and "jsonText" in text:
            return _body_template(text)
        compiler = ScriptCompiler(text, sampler, assertion)
        if node.tag == "JSR223PostProcessor" and "catch" in compiler.tokens:
            _response_program(compiler)
        return compiler.compile()
    except (ValueError, SyntaxError, RecursionError, TypeError):
        return None
