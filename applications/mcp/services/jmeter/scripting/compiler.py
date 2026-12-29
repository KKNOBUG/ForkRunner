"""编译脚本语句、控制流和受限变量赋值。"""

import ast
from dataclasses import dataclass

from applications.autotest.services.autotest_runtime.sandbox import UserCodeSandbox
from .expressions import ExpressionParser


_TYPES = {"String", "int", "def", "boolean", "long", "HTTPSamplerProxy"}
_IMPORTS = {"java.net.URLDecoder", "groovy.json.JsonSlurper", "groovy.json.JsonOutput",
            "org.apache.jmeter.protocol.http.sampler.HTTPSamplerProxy", "java.util.Random"}


@dataclass
class Translation:
    """只保留生成代码和静态可确认的变量产出。"""

    code: str
    writes: set[str]
    assertion: str = ""
    pending: bool = False
    may_write: set[str] | None = None
    definitions: list[dict] | None = None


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


class ScriptCompiler(ExpressionParser):
    """只输出固定Python模板、转义常量和局部变量。"""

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
        """编译BeanShell字段核对所用的有界字符串数组。

        :param prefix: 当前行缩进
        :return: 无
        :raises ValueError: 非固定数组或超过支持范围
        """
        name = self.name()
        if self.accept("=", "vars", ".", "get", "("):
            key = self.string(self.take())
            if not self.accept(")", ".", "split", "("):
                raise ValueError("只支持按固定分隔符拆分变量")
            separator = self.string(self.take())
            self.take(")")
            if separator not in {repr(c) for c in ",:;/-_ "}:
                raise ValueError("不支持正则分隔符")
            self.locals.add(name)
            self.arrays.add(name)
            # Java默认丢弃末尾空项，空字符串本身仍返回一个空项。
            self.lines.extend([
                prefix + f"split_text = values[{key}]",
                prefix + f"v_{name} = split_text.rstrip({separator}).split({separator}, 128)",
                prefix + f"if split_text and v_{name} == ['']:",
                prefix + f"    v_{name} = []",
                prefix + f"if len(v_{name}) > 128:",
                prefix + "    raise ValueError('字段数量超限')",
            ])
            return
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
