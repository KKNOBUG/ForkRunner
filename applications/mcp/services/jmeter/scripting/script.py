"""静态翻译JMeter脚本的有限语法，未知语句使整个组件转人工处理。"""

import hashlib
import json
import re

from lxml import etree

from .compiler import ScriptCompiler, Translation, checked
from .expressions import SENSITIVE_PATTERN, VARIABLE_PATTERN


def script_text(node: etree._Element) -> str:
    """读取内联脚本。

    :param node: 脚本组件
    :return: 原始脚本文本
    """
    if node.tag in {"BeanShellSampler", "BeanShellAssertion"}:
        return node.findtext(f"*[@name='{node.tag}.query']") or node.findtext("*[@name='script']", "")
    return node.findtext("*[@name='script']", "")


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
                if not re.fullmatch(r"\w+", key) or SENSITIVE_PATTERN.search(key):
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
          and all(VARIABLE_PATTERN.fullmatch(literals[i][1:-1]) for i in (0, 1, 2, 3, 5))):
        compiler.tokens = tokens[2:tokens.index("log")]


def translate(node: etree._Element, sampler: str, ref: str) -> Translation | None:
    """转换内联JSR223或BeanShell脚本，不执行原文。

    :param node: 组件
    :param sampler: 采样器名称
    :param ref: 稳定的组件和目标编号
    :return: 完整转换结果，无法等价处理时返回空
    """
    language = node.findtext("*[@name='scriptLanguage']", "groovy")
    if (language.lower() not in ("groovy", "java", "beanshell")
            or node.findtext("*[@name='filename']") or any(
                prop.text for prop in node if prop.get("name") in {
                    "BeanShellSampler.filename", "BeanShellSampler.parameters",
                    "BeanShellAssertion.filename", "BeanShellAssertion.parameters",
                }
            )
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
        result = compiler.compile()
        if node.tag == "BeanShellPreProcessor":
            # 仅当缺省分支回写同一变量时，两个出口都能为后续请求提供该变量。
            default = re.fullmatch(
                r'String (\w+) = vars \. get \( "([\w.-]+)" \) ; if \( \1 == null'
                r'(?: \|\| "" \. equals \( \1 \))? \) \{ vars \. put \( "\2" , "[^"]*" \) ; \}',
                " ".join(compiler.tokens),
            )
            if default:
                result.writes.add(default[2])
        return result
    except (ValueError, SyntaxError, RecursionError, TypeError):
        return None
