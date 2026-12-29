"""MCP客户端Agent提供的受限Python候选，导入期间只处理语法树。"""

import ast
import re

from .compiler import Translation, checked
from .expressions import SENSITIVE_PATTERN, VARIABLE_PATTERN

_METHODS = {"strip", "upper", "lower", "replace", "startswith", "endswith", "get", "split", "join"}
_FUNCTIONS = {"str", "int", "float", "len", "bool", "round", "abs"}
_NODES = (ast.Expression, ast.Constant, ast.Subscript, ast.Slice, ast.Load, ast.Name, ast.Call, ast.Attribute,
          ast.Dict, ast.List, ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.Gt, ast.LtE, ast.GtE,
          ast.IfExp, ast.BinOp, ast.Add, ast.Sub, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub)


def _allowed_call(call: ast.Call) -> bool:
    """判断候选是否只调用允许的纯函数和字符串方法。

    :param call: 调用节点
    :return: 是否在允许范围内
    """
    if call.keywords:
        return False
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in _FUNCTIONS
    if isinstance(func, ast.Attribute):
        if isinstance(func.value, ast.Name) and func.value.id == "json":
            return func.attr in {"loads", "dumps"}
        return func.attr in _METHODS
    return False


def _check_reads(nodes: list[ast.AST]) -> None:
    """限制候选按静态名称读取单个变量，禁止返回整个上下文。

    :param nodes: 候选语法树节点
    :return: 无
    :raises ValueError: 使用动态名称、敏感变量或整个变量池
    """
    reads = set()
    for node in nodes:
        if isinstance(node, ast.Subscript):
            owner, key = node.value, node.slice
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
            owner, key = node.func.value, node.args[0]
        else:
            continue
        if isinstance(owner, ast.Name) and owner.id == "session_variables":
            if (not isinstance(key, ast.Constant) or not isinstance(key.value, str)
                    or not VARIABLE_PATTERN.fullmatch(key.value) or SENSITIVE_PATTERN.search(key.value)):
                raise ValueError("变量名必须为非敏感常量")
            reads.add(owner)
    if any(isinstance(n, ast.Name) and n.id == "session_variables" and n not in reads for n in nodes):
        raise ValueError("禁止读取整个变量池")


def candidate(expression: str, assertion: str, approved: bool) -> Translation:
    """将受限字典表达式编译为待审或已确认的Python步骤。

    :param expression: Agent给出的Python字典表达式
    :param assertion: 断言输出变量
    :param approved: 是否已核验此前候选
    :return: 独立的候选步骤
    :raises ValueError: 输入越权或不满足输出契约
    """
    if len(expression) > 4096 or SENSITIVE_PATTERN.search(expression) or "$" + "{" in expression:
        raise ValueError("候选含敏感字段或模板")
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, RecursionError):
        raise ValueError("候选语法无效") from None
    root = tree.body
    if not isinstance(root, ast.Dict) or not root.keys:
        raise ValueError("候选必须是非空字典")
    keys = {k.value for k in root.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    if len(keys) != len(root.keys) or not all(VARIABLE_PATTERN.fullmatch(k) and not SENSITIVE_PATTERN.search(k) for k in keys):
        raise ValueError("候选必须使用唯一的固定输出名")
    if assertion and keys != {"passed"}:
        raise ValueError("断言只允许返回passed")
    nodes = list(ast.walk(tree))
    if len(nodes) > 128 or any(not isinstance(n, _NODES) for n in nodes):
        raise ValueError("候选超出支持范围")
    _check_reads(nodes)
    calls = {n.func for n in nodes if isinstance(n, ast.Call)}
    for node in nodes:
        if isinstance(node, ast.Name) and node.id not in {"session_variables", "json"} and node not in calls:
            raise ValueError("未知输入")
        if isinstance(node, ast.Attribute) and node not in calls:
            raise ValueError("不能返回方法")
        if isinstance(node, ast.Call) and not _allowed_call(node):
            raise ValueError("不支持该函数")
        if isinstance(node, ast.Dict) and None in node.keys:
            raise ValueError("不支持展开字典")
        if isinstance(node, ast.Constant) and type(node.value) not in (bool, int, float, str, type(None)):
            raise ValueError("不支持该类型")
    # 重建源码，注释、转义换行及多余语句不会进入步骤。
    code = "def run() -> dict:\n    result = " + ast.unparse(root)
    if assertion:
        code += f"\n    return {{{assertion!r}: 'pass' if result['passed'] is True else 'fail'}}"
        keys = set()
    else:
        code += "\n    return result"
    return Translation(checked(code), keys, assertion, pending=not approved)


def guidance(text: str) -> dict:
    """生成给Agent的非执行性线索，不回传原脚本及其业务常量。

    :param text: 原始脚本
    :return: 可识别的变量名称、主要动作和是否需要人工提供原文
    """
    fields = {}
    for op in ("get", "put"):
        names = re.findall(r"""vars\.""" + op + r"""\(\s*['"]([\w.-]{1,128})['"]""", text)
        fields[op] = sorted({name for name in names if not SENSITIVE_PATTERN.search(name)})[:32]
    actions = ["JsonSlurper", "JsonOutput", "URLDecoder", "props.load", "vars.remove", "vars.entrySet",
               "matches", "substring", "equals", "Failure", "getCurrentSampler", "getResponseDataAsString"]
    return {"variables": fields, "operations": [a for a in actions if a in text], "needs_source_review": True}
