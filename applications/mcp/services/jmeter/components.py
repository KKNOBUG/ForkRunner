"""读取JMX组件树并管理转换过程中的共享状态。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import orjson
from lxml import etree

from applications.mcp.services.jmeter.samplers.tcp import TCP_SAMPLER
from core.exceptions import ParameterException
from .functions import parse_jmeter_template
from .sources import copied_columns, indirect_value, jdbc_columns, known_side_effect


_MAX_TREE_DEPTH = 48
_MAX_PREVIEW_BYTES = 16 * 1024 * 1024
_MAX_ISSUES = 10000
_MAX_PATH_LENGTH = 2048

SCRIPT_SAMPLERS = {"JSR223Sampler", "BeanShellSampler"}
SCRIPT_PHASES = {
    "BeanShellPreProcessor": "前置", "BeanShellPostProcessor": "后置", "BeanShellAssertion": "断言",
    "JSR223PreProcessor": "前置", "JSR223PostProcessor": "后置", "JSR223Assertion": "断言",
}
THREAD_GROUPS = {"ThreadGroup", "SetupThreadGroup", "PostThreadGroup"}
CONTROLLERS = {"LoopController", "IfController", "WhileController", "ForeachController"}
SIMPLE_CONTROLLERS = {"GenericController", "TransactionController"}
REFERENCES = {"ModuleController", "IncludeController", "TestFragmentController", "WorkBench"}
_CONFIG = {"Arguments", "ConfigTestElement", "CSVDataSet", "CounterConfig", "UserParameters", "AuthManager"}
LISTENERS = {"ResultCollector", "Summariser", "BackendListener"}
_CONFIG_SUFFIXES = ("Manager", "Timer", "Assertion", "PreProcessor", "PostProcessor", "Extractor", "Config")
_VARIABLE = re.compile(r"[\w.-]{1,255}\Z")
_REFERENCE = re.compile(r"\$\{([\w.-]+)\}")
_IPV4_LITERAL = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}")


def component_kind(node: etree._Element) -> str:
    """取得组件序列化类型。

    :param node: JMX组件
    :return: 组件类型
    """
    return node.get("testclass") or node.tag


def include_jmeter_node(node: etree._Element, depth: int) -> bool:
    """确定当前组件是否参与预览和来源编号。

    :param node: 原始组件
    :param depth: 从测试计划开始的层级
    :return: 保留可生成步骤的停用节点，排除停用的配置与处理器
    """
    if node.get("enabled", "true").lower() != "false":
        return True
    kind = component_kind(node)
    if depth == 0:
        return kind == "TestPlan"
    if depth == 1:
        return kind.endswith("ThreadGroup")
    return kind in {"HTTPSamplerProxy", *SCRIPT_SAMPLERS, TCP_SAMPLER} or (kind.endswith("Controller") and kind not in REFERENCES)


def component_property(node: etree._Element, name: str, default: str = "") -> str:
    """读取指定的直接属性。

    :param node: JMX组件
    :param name: 属性名
    :param default: 属性缺失时的值
    :return: 属性文本
    """
    return node.findtext(f"*[@name='{name}']", default=default)


def is_config(kind: str) -> bool:
    """判断组件是否按采样器作用域生效。

    :param kind: 组件类型
    :return: 是否为配置或修饰组件
    """
    return kind in _CONFIG or kind.endswith(_CONFIG_SUFFIXES)


def _written_names(node: etree._Element) -> set[str] | None:
    """识别组件可能写入的变量。

    :param node: JMX组件
    :return: 写入名称集合，任意代码以及未知列名使用None表示写入范围未知
    """
    kind = component_kind(node)
    # 用户定义变量统一在计划启动时初始化，回写在收集初值时处理。
    if kind in {"TestPlan", "Arguments"}:
        return set()
    if kind.startswith(("JSR223", "BeanShell")) or kind == "UserParameters":
        return None
    names: set[str] = set()
    if kind == "CounterConfig":
        key = component_property(node, "CounterConfig.name")
        if not key or "${" in key:
            return None
        names.add(key)
    elif kind == "CSVDataSet":
        columns = component_property(node, "variableNames")
        if not columns or "${" in columns:
            return None
        names.update(columns.split(","))
    for prop in node.iter():
        value = prop.text or ""
        if "${__" not in value:
            continue
        if kind not in CONTROLLERS and ("${__groovy(" in value or "${__BeanShell(" in value):
            return None
        writes = parse_jmeter_template(value).writes
        if writes is None:
            return None
        names.update(writes)
    for prop in node:
        name = prop.get("name", "").lower()
        if name.endswith((".refname", ".reference", ".referencenames", ".returnval", ".variablename")):
            names.update((prop.text or "").split(";"))
    names.discard("")
    return names


@dataclass
class Component:
    """记录树中的原始组件及其来源。"""

    node: etree._Element
    ref: str
    path: str
    size: int
    inactive: bool = False
    children: list[Component] = field(default_factory=list)
    writes: set[str] | None = field(default_factory=set)

    def query_shape(self) -> tuple[list[str], list[str]]:
        """确认查询及附属脚本的输出范围。

        :return: 查询列和需要复制首行的列，未知处理器使整个查询转人工
        """
        columns = jdbc_columns(self.node)
        if not self.children:
            return columns, []
        if len(self.children) == 1 and not self.children[0].children:
            copies = copied_columns(self.children[0].node, columns)
            if copies:
                return columns, copies
        return [], []

    @property
    def disabled(self) -> bool:
        """判断来源节点是否显式停用。

        :return: 是否停用
        """
        return self.node.get("enabled", "true").lower() == "false"

    @property
    def kind(self) -> str:
        """取得组件类型。

        :return: 组件类型
        """
        return component_kind(self.node)


def walk_steps(steps: list[dict]) -> Iterator[dict]:
    """按执行树的深度优先顺序遍历步骤。

    :param steps: 根步骤
    :return: 步骤迭代器
    """
    for step in steps:
        yield step
        yield from walk_steps(step.get("children", []))
        for branch in step.get("branch_items", []):
            yield from walk_steps(branch.get("branch_children", []))


class ConversionContext:
    """维护单次转换的组件树、变量作用域与预览容量。"""

    def __init__(self, project_id: int, tags: list[int], mode: str | None, enabled_only: bool) -> None:
        """建立本次导入的树索引和报告。

        :param project_id: 所属应用
        :param tags: 用户脚本标签
        :param mode: 请求环境配置标识
        :param enabled_only: 是否排除停用节点及其子树
        :return: 无
        """
        self.project_id = project_id
        self.tags = tags
        self.mode = mode
        self.enabled_only = enabled_only
        self.assistance: dict[str, dict] = {}
        self.polls: set[str] = set()
        self.snapshot_files: dict[str, tuple[str, bytes]] = {}
        self.file_digest = ""
        self.raw_variables: dict[str, str] = {}
        self.sources: dict[str, tuple[str, str]] = {}
        self.pool_refs: dict[str, str] = {}
        self.single_columns: set[str] = set()
        self.plan_sources: list[Component] = []
        self.setup_queries: set[str] = set()
        self.jdbc_names: set[str] = set()
        self.row_references: dict[str, set[str]] = {}
        self.disabled_refs: set[str] = set()
        self.issues: list[dict] = []
        self.scripts: list[dict] = []
        self.summary = dict(thread_groups=0, http_requests=0, tcp_requests=0, generated_steps=0, skipped_steps=0,
                            disabled_nodes=0, unsupported_components=0)
        self.node_count = 0
        self.preview_size = 0
        self.path_bytes = 0
        self.scope_work = 0
        self.initial: dict[str, str] = {}
        self.function_variable_chars: dict[str, str] = {}
        self.reserved: set[str] = set()
        self.stable: dict[str, str] = {}
        self.error_policy = ""
        self.group_names: set[str] = set()

    def charge(self, value: Any) -> None:
        """累计可序列化的预览数据体积。

        :param value: 新增的预览数据
        :return: 无
        :raises ParameterException: 预览超过大小限制
        """
        self.preview_size += len(orjson.dumps(value))
        if self.preview_size > _MAX_PREVIEW_BYTES:
            raise ParameterException(message="导入失败, 展开后的脚本过大，请拆分测试计划")

    def issue(self, item: Component, code: str, message: str, refs: list[str], skip: bool = False) -> None:
        """记录与来源组件关联的转换提示。

        :param item: 来源组件
        :param code: 提示标识
        :param message: 提示内容
        :param refs: 受影响的步骤标识
        :param skip: 是否建议跳过执行
        :return: 无
        """
        if len(self.issues) >= _MAX_ISSUES:
            raise ParameterException(message="导入失败, 转换提示过多，请拆分测试计划")
        issue = dict(code=code, message=message, node_ref=item.ref, source_path=item.path,
                     affected_step_refs=refs, must_skip=skip)
        self.charge(issue)
        self.issues.append(issue)

    def read_tree(self, tree: etree._Element, parent: str = "", depth: int = 0,
                  enabled: bool = True, parent_disabled: bool = False) -> list[Component]:
        """按组件与子树的配对关系还原参与转换的组件。

        :param tree: 当前hashTree
        :param parent: 来源父路径
        :param depth: 当前嵌套层数
        :param enabled: 父组件是否参与转换
        :param parent_disabled: 上级计划、线程组或控制器是否停用
        :return: 当前层参与转换的组件
        :raises ParameterException: 组件树结构或长度无效
        """
        if depth > _MAX_TREE_DEPTH or len(tree) % 2:
            raise ParameterException(message="导入失败, JMX组件树过深或组件缺少配对的hashTree")
        result: list[Component] = []
        # 先固定配对关系，仅启用模式下移除的节点也不再参与后续断言和附件匹配。
        for node, child_tree in zip(tree[::2], tree[1::2]):
            if node.tag == "hashTree" or child_tree.tag != "hashTree" or not isinstance(node.tag, str):
                raise ParameterException(message="导入失败, JMX组件与hashTree配对无效")
            disabled = node.get("enabled", "true").lower() == "false"
            if not enabled or disabled:
                self.summary["disabled_nodes"] += 1
            if not enabled or (self.enabled_only and disabled) or not include_jmeter_node(node, depth):
                self.read_tree(child_tree, depth=depth + 1, enabled=False)
                if enabled and self.enabled_only:
                    tree.remove(node)
                    tree.remove(child_tree)
                continue
            name = node.get("testname") or component_kind(node)
            if len(name) > 255:
                raise ParameterException(message="导入失败, JMX组件名称超过255个字符")
            path = f"{parent} / {name}" if parent else name
            self.path_bytes += len(path.encode("utf-8"))
            if len(path) > _MAX_PATH_LENGTH or self.path_bytes > _MAX_PREVIEW_BYTES:
                raise ParameterException(message="导入失败, JMX组件路径过长，请简化组件名称或层级")
            self.node_count += 1
            item = Component(node, f"n{self.node_count}", path,
                              len(etree.tostring(node, with_tail=False)), inactive=parent_disabled or disabled)
            if item.kind == "BeanShellPostProcessor" and known_side_effect(node) == "timing" and not len(child_tree):
                self.issue(item, "JMX_REPORT_TIMING", "原HTTP耗时由平台报告记录，不再写入本地文件", [])
                continue
            item.writes = _written_names(node)
            item.children = self.read_tree(child_tree, path, depth + 1, parent_disabled=item.inactive)
            result.append(item)
        return result

    def load_variables(self, components: list[Component]) -> None:
        """收集当前计划或线程组内的变量初值和保留名称。

        :param components: 按来源顺序排列的作用域内组件
        :return: 无
        """
        for item in components:
            if item.kind == "TestPlan":
                arguments = item.node.find("elementProp[@name='TestPlan.user_defined_variables']")
            elif item.kind == "Arguments":
                arguments = item.node
            else:
                continue
            if arguments is None:
                continue
            for arg in arguments.findall("collectionProp/elementProp"):
                key = component_property(arg, "Argument.name", arg.get("name", ""))
                value = component_property(arg, "Argument.value")
                self.raw_variables[key] = value
                value = indirect_value(value, self.initial)
                self.initial.pop(key, None)
                self.function_variable_chars.pop(key, None)
                # 环境别名只能引用已声明的固定IP，不能把函数或尚未定义的变量当作主机。
                alias = _REFERENCE.fullmatch(value)
                if alias and _IPV4_LITERAL.fullmatch(self.initial.get(alias[1], "")):
                    value = self.initial[alias[1]]
                template = parse_jmeter_template(value)
                if template.writes is None:
                    self.initial.clear()
                    self.function_variable_chars.clear()
                else:
                    for target in template.writes:
                        self.initial.pop(target, None)
                        self.function_variable_chars.pop(target, None)
                reason = ""
                if not _VARIABLE.fullmatch(key) or template.variables:
                    reason = "动态变量名或依赖其他变量的初值需在平台补充"
                elif template.unsupported:
                    reason = "变量初值含未转换的表达式[" + "、".join(template.unsupported) + "]，请在平台补充"
                if reason:
                    self.issue(item, "VARIABLE_UNRESOLVED", reason, [])
                else:
                    self.initial[key] = template.as_text()
                    if template.has_functions:
                        self.function_variable_chars[key] = "".join(set(template.literal + template.output_chars))
        self.reserved.update(self.initial)
        for item in components:
            for prop in item.node.iter():
                self.reserved.update(_REFERENCE.findall(prop.text or ""))
            self.reserved.update(item.writes or ())

    def step_refs(self, steps: list[dict]) -> list[str]:
        """取得整棵步骤树的预览定位标识。

        :param steps: 平台步骤
        :return: 定位标识列表
        """
        return [step["_ref"] for step in walk_steps(steps)]

    def mark_skipped(self, steps: list[dict], reason: str) -> None:
        """标记控制器下等待用户确认的步骤。

        :param steps: 受影响步骤
        :param reason: 未能保留的控制语义
        :return: 无
        """
        for step in walk_steps(steps):
            step["step_is_skipped"] = True
            step["step_desc"] = (step["step_desc"] + "；" + reason)[:2048]
            self.charge(reason)
