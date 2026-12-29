"""读取脚本词元并翻译支持的表达式和集合。"""

import ast
import re
from collections import Counter

from applications.autotest.services.autotest_runtime.sandbox import UserCodeSandbox


TOKEN_PATTERN = re.compile(
    r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[A-Za-z_]\w*|\d+"""
    r"""|==|!=|>=|<=|\+\+|\+=|->|&&|\|\||\?:|[^\s]""", re.S,
)
_NAME = re.compile(r"[A-Za-z_]\w*")
VARIABLE_PATTERN = re.compile(r"[\w.-]{1,255}")
_OPERATORS = {"||": "or", "&&": "and", "==": "==", "!=": "!=", ">": ">", "<": "<",
              "<=": "<=", ">=": ">=", "+": "+", "-": "-", "?:": "or"}
SENSITIVE_PATTERN = re.compile(r"password|passwd|secret|authorization|cookie|token|api[_-]?key|credential", re.I)
_DATES = {"yyyy": "%Y", "MM": "%m", "dd": "%d", "HH": "%H", "mm": "%M", "ss": "%S"}
_DECODE = """b''.join(bytes.fromhex(part[1:]) if part.startswith('%') else part.encode()
                     for part in re.findall(r'%[0-9a-fA-F]{{2}}|[^%]', {}.replace('+', ' '))).decode('utf-8', 'replace')"""


class ExpressionParser:
    """解析JMeter内联脚本中的受限表达式。"""

    def __init__(self, text: str, sampler: str, assertion: str) -> None:
        """初始化本次脚本翻译。

        :param text: 内联脚本
        :param sampler: 原采样器名称
        :param assertion: 断言结果变量
        :return: 无
        """
        if not text.strip() or len(text) > 65536 or SENSITIVE_PATTERN.search(text):
            raise ValueError("需人工核对脚本或敏感字段")
        self.tokens = [m[0] for m in TOKEN_PATTERN.finditer(text) if not m[0].startswith(("//", "/*"))]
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
            elif method == "replace":
                old = self.string(self.take())
                self.take(",")
                new = self.string(self.take())
                if not old.startswith(("'", '"')) or not new.startswith(("'", '"')):
                    raise ValueError("只支持替换固定文本")
                result = f"{result}.replace({old}, {new})"
            elif method == "isEmpty":
                result = f"(len({result}) == 0)"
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
                if self.peek() == ")" and 0 <= start <= 65536:
                    result = f"{result}[{start}:]"
                    self.take(")")
                    continue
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
