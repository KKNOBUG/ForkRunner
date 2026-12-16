# -*- coding: utf-8 -*-
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import orjson
from lxml import etree
from pydantic import ValidationError

from applications.autotest.dependencies import AutoTestServices
from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateList
from applications.autotest.services.autotest_jmeter_controls import BranchCoverage, convert_controller
from applications.autotest.services.autotest_jmeter_functions import parse_jmeter_template
from applications.autotest.services.autotest_jmeter_http import convert_http
from applications.autotest.services.autotest_jmeter_tag import JMETER_TAG_NAME
from applications.autotest.services.autotest_jmeter_tcp import TCP_SAMPLER, convert_tcp
from applications.autotest.services.autotest_scope_guard import load_readable_project
from core.exceptions import ParameterException
from enums import AutoTestCaseType, AutoTestConfigNodeType, AutoTestStepType
from services import DataScope


# 输入树和展开后的配置均须受限，避免一个大请求头在数千个采样器中重复展开。
JMX_MAX_BYTES = 8 * 1024 * 1024
_MAX_ELEMENTS = 50000
_MAX_TREE_DEPTH = 48
_MAX_PREVIEW_BYTES = 16 * 1024 * 1024
_MAX_SCOPE_WORK = 48 * 1024 * 1024
_MAX_ISSUES = 10000
_MAX_PATH_LENGTH = 2048

_GROUPS = {"ThreadGroup", "SetupThreadGroup", "PostThreadGroup"}
_CONTROLLERS = {"LoopController", "IfController", "WhileController", "ForeachController"}
_SIMPLE = {"GenericController", "TransactionController"}
_REFERENCES = {"ModuleController", "IncludeController", "TestFragmentController", "WorkBench"}
_CONFIG = {"Arguments", "ConfigTestElement", "CSVDataSet", "CounterConfig", "UserParameters", "AuthManager"}
_LISTENERS = {"ResultCollector", "Summariser", "BackendListener"}
_CONFIG_SUFFIXES = ("Manager", "Timer", "Assertion", "PreProcessor", "PostProcessor", "Extractor", "Config")
_VARIABLE = re.compile(r"[\w.-]{1,255}\Z")
_REFERENCE = re.compile(r"\$\{([\w.-]+)\}")
_IPV4_LITERAL = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}")


def _kind(node: etree._Element) -> str:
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
    kind = _kind(node)
    if depth == 0:
        return kind == "TestPlan"
    if depth == 1:
        return kind.endswith("ThreadGroup")
    return kind in {"HTTPSamplerProxy", TCP_SAMPLER} or (kind.endswith("Controller") and kind not in _REFERENCES)


def _property(node: etree._Element, name: str, default: str = "") -> str:
    """读取指定的直接属性。

    :param node: JMX组件
    :param name: 属性名
    :param default: 属性缺失时的值
    :return: 属性文本
    """
    return node.findtext(f"*[@name='{name}']", default=default)


def _is_config(kind: str) -> bool:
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
    kind = _kind(node)
    # 用户定义变量统一在计划启动时初始化，回写在收集初值时处理。
    if kind in {"TestPlan", "Arguments"}:
        return set()
    if kind.startswith(("JSR223", "BeanShell")) or kind == "UserParameters":
        return None
    names: set[str] = set()
    if kind == "CounterConfig":
        key = _property(node, "CounterConfig.name")
        if not key or "${" in key:
            return None
        names.add(key)
    elif kind == "CSVDataSet":
        columns = _property(node, "variableNames")
        if not columns or "${" in columns:
            return None
        names.update(columns.split(","))
    for prop in node.iter():
        value = prop.text or ""
        if "${__" not in value:
            continue
        if kind not in _CONTROLLERS and ("${__groovy(" in value or "${__BeanShell(" in value):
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
class _Component:
    """记录树中的原始组件及其来源。"""

    node: etree._Element
    ref: str
    path: str
    size: int
    inactive: bool = False
    children: list[_Component] = field(default_factory=list)
    writes: set[str] | None = field(default_factory=set)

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
        return _kind(self.node)


class _Preview:
    """将同一文件中的测试计划转换为平台脚本预览。"""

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

    def issue(self, item: _Component, code: str, message: str, refs: list[str], skip: bool = False) -> None:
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
                  enabled: bool = True, parent_disabled: bool = False) -> list[_Component]:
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
        result: list[_Component] = []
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
            name = node.get("testname") or _kind(node)
            if len(name) > 255:
                raise ParameterException(message="导入失败, JMX组件名称超过255个字符")
            path = f"{parent} / {name}" if parent else name
            self.path_bytes += len(path.encode("utf-8"))
            if len(path) > _MAX_PATH_LENGTH or self.path_bytes > _MAX_PREVIEW_BYTES:
                raise ParameterException(message="导入失败, JMX组件路径过长，请简化组件名称或层级")
            self.node_count += 1
            item = _Component(node, f"n{self.node_count}", path,
                              len(etree.tostring(node, with_tail=False)), inactive=parent_disabled or disabled)
            item.writes = _written_names(node)
            item.children = self.read_tree(child_tree, path, depth + 1, parent_disabled=item.inactive)
            result.append(item)
        return result

    def load_variables(self, components: list[_Component]) -> None:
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
                key = _property(arg, "Argument.name", arg.get("name", ""))
                value = _property(arg, "Argument.value")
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

    def convert_level(self, items: list[_Component], outer: list[_Component], available: set[str],
                      blocked: bool) -> tuple[list[dict], set[str]]:
        """转换同一层的步骤并按请求作用域处理输入变量和产出。

        :param items: 当前组件列表
        :param outer: 外层生效的配置
        :param available: 此路径上已知可用的变量名
        :param blocked: 祖先控制逻辑是否已降级
        :return: 步骤列表和此层顺序执行后确定的产出变量
        """
        own_config = [item for item in items if _is_config(item.kind)]
        scope = outer + own_config if own_config else outer
        steps: list[dict] = []
        produced: set[str] = set()
        coverage: BranchCoverage | None = None
        for item in items:
            kind = item.kind
            if _is_config(kind) or kind in _LISTENERS:
                continue
            if kind in _REFERENCES:
                coverage = None
                self.summary["unsupported_components"] += 1
                self.issue(item, "REFERENCE_UNSUPPORTED", "暂不转换外部引用、模块引用或模板定义", [])
                if kind != "TestFragmentController":
                    available.clear()
                continue
            # 停用子树可引用上文，但它的提取、赋值和处理器不能改变后续步骤的变量来源。
            local = available.copy() if item.disabled else available
            if kind in {"HTTPSamplerProxy", TCP_SAMPLER}:
                nested, names = self.sampler(item, scope, local, blocked)
            else:
                nested, names = self.control(item, scope, local, blocked)
            steps.extend(nested)
            if item.disabled:
                reason = "原组件已停用，保留对应步骤并默认跳过"
                refs = self.step_refs(nested)
                self.disabled_refs.update(refs)
                self.issue(item, "NODE_DISABLED", reason, refs, True)
                self.mark_skipped(nested, reason)
                continue
            if kind == "IfController" and names:
                coverage = coverage or BranchCoverage()
                condition = nested[0]["branch_items"][0]["branch_conditions"]
                names = coverage.add(condition, names, self.stable)
                available.update(names)
            else:
                coverage = None
            produced.update(names)
        return steps, produced & available

    def sampler(self, item: _Component, scope: list[_Component], available: set[str],
                blocked: bool) -> tuple[list[dict], set[str]]:
        """转换请求采样器并更新后续步骤可引用的变量。

        :param item: 采样器
        :param scope: 继承的配置
        :param available: 当前可用变量名
        :param blocked: 祖先是否已降级
        :return: 按执行顺序排列的等待和请求步骤及实际产出的变量名
        :raises ParameterException: 展开作用域超过解析预算
        """
        scope = scope + [c for c in item.children if c.kind not in _LISTENERS]
        self.scope_work += sum(c.size for c in scope) + len(self.stable) * 16
        if self.scope_work > _MAX_SCOPE_WORK:
            raise ParameterException(message="导入失败, 请求配置展开后过大，请拆分测试计划")
        for modifier in scope:
            if modifier.kind.endswith("PreProcessor") or modifier.kind in {"CSVDataSet", "UserParameters", "CounterConfig"}:
                writes = modifier.writes
                available.difference_update(available.copy() if writes is None else writes)
        static = {key: value for key, value in self.stable.items() if key in available}
        modifiers = [c.node for c in scope]
        # 定时器作用于范围内每个采样器，不能只在控制器末尾等待一次。
        delays = [_property(node, "ConstantTimer.delay") for node in modifiers if node.tag == "ConstantTimer"]
        wait = 0
        if delays and all(re.fullmatch(r"[0-9]{1,6}", delay) for delay in delays):
            milliseconds = sum(map(int, delays))
            if milliseconds <= 300000:
                wait = milliseconds / 1000
                modifiers = [node for node in modifiers if node.tag != "ConstantTimer"]
        if item.kind == TCP_SAMPLER:
            self.summary["tcp_requests"] += 1
            # 停用子树仅按组内初值预览目标，匹配后也不自动启用请求。
            if item.inactive:
                static = {key: value for key, value in self.initial.items() if "${" not in value}
            step, notices, produced = convert_tcp(item.node, modifiers, static, available, self.project_id, self.mode)
        else:
            self.summary["http_requests"] += 1
            step, notices, produced = convert_http(item.node, modifiers, static, available, self.project_id,
                                                   self.mode, function_variable_chars=self.function_variable_chars)
        unknown = [c for c in scope if c.kind not in {"Arguments", "ConfigTestElement", "HeaderManager",
                                                      "CSVDataSet", "CounterConfig"}
                   and not c.kind.endswith(("Assertion", "Extractor", "PostProcessor", "Timer", "PreProcessor", "Manager"))]
        for child in unknown:
            self.summary["unsupported_components"] += 1
            self.issue(child, "SAMPLER_CHILD_UNSUPPORTED", "请求包含未识别的附属组件，需核对后启用", [item.ref], True)
        for code, message, skip in notices:
            self.issue(item, code, message, [item.ref], skip)
        step["step_is_skipped"] = blocked or bool(unknown) or any(skip for _, _, skip in notices)
        reasons = [message for _, message, skip in notices if skip]
        step["step_desc"] = ("JMeter来源 " + item.path + ("；" + "；".join(reasons) if reasons else ""))[:2048]
        step["_ref"] = item.ref
        step["_path"] = item.path
        self.charge(step)
        steps = [step]
        if wait:
            timer = dict(step_type=AutoTestStepType.WAIT.value, step_name="请求前等待", wait=wait,
                         step_is_skipped=step["step_is_skipped"], step_desc=step["step_desc"],
                         _ref=item.ref + "_wait", _path=item.path)
            self.charge(timer)
            steps.insert(0, timer)
        for modifier in scope:
            writes = modifier.writes
            available.difference_update(available.copy() if writes is None else writes)
        available.difference_update(available.copy() if item.writes is None else item.writes)
        if step["step_is_skipped"]:
            return steps, set()
        available.update(produced)
        return steps, produced

    def control(self, item: _Component, scope: list[_Component], available: set[str],
                blocked: bool) -> tuple[list[dict], set[str]]:
        """转换控制器或在其原位置提取子步骤。

        :param item: 控制器或未知组件
        :param scope: 继承的配置
        :param available: 当前可用变量
        :param blocked: 祖先是否已降级
        :return: 生成的步骤和产出变量，条件分支的产出由同层覆盖范围决定是否可用
        """
        if item.kind in _SIMPLE:
            steps, names = self.convert_level(item.children, scope, available, blocked)
            if item.kind == "TransactionController":
                self.issue(item, "TRANSACTION_FLATTENED", "已保留子步骤顺序，事务计时与父样本统计未迁移",
                           self.step_refs(steps))
            return steps, names

        native = None
        reason = "当前导入暂不支持此组件"
        local = available.copy()
        static = {key: value for key, value in self.stable.items() if key in available}
        if item.kind in _CONTROLLERS and item.kind != "WhileController":
            native, reason = convert_controller(item.node, static, self.reserved, item.ref, self.error_policy,
                                                available_names=available)
        if native and native.get("loop_value"):
            local.add(native["loop_value"])
        child_blocked = blocked or (native is None and item.kind != "WhileController")
        children, writes = self.convert_level(item.children, scope, local, child_blocked)
        if item.kind == "WhileController":
            native, reason = convert_controller(item.node, static, self.reserved, item.ref, self.error_policy,
                                                while_writes=writes, available_names=available)
        refs = self.step_refs(children)
        # 分支与循环都可能不执行；子树中原有变量一旦可能被未转换组件改写，就不能沿用旧值。
        available.intersection_update(local)
        if not native:
            self.summary["unsupported_components"] += 1
            available.difference_update(available.copy() if item.writes is None else item.writes)
            opaque_expression = any("__groovy(" in (prop.text or "") or "__BeanShell(" in (prop.text or "")
                                    or "__javaScript(" in (prop.text or "") for prop in item.node)
            if opaque_expression or (item.kind not in _CONTROLLERS and not item.kind.endswith("Controller")):
                available.clear()
            if children:
                reason = f"当前导入版本暂不支持此逻辑：{reason}。已提取子步骤并默认跳过，后续可补充控制逻辑"
            self.mark_skipped(children, reason)
            self.issue(item, "CONTROL_FLATTENED" if children else "COMPONENT_UNSUPPORTED", reason, refs, True)
            return children, set()
        if not children:
            self.issue(item, "EMPTY_CONTROLLER", "此控制器没有可转换的子步骤", [])
            return [], set()
        if reason:
            reason += "，确认该限制后可启用循环步骤"
        native.update(_ref=item.ref, _path=item.path, step_name=item.node.get("testname") or item.kind,
                      step_is_skipped=blocked or bool(reason),
                      step_desc=("JMeter来源 " + item.path + ("；" + reason if reason else ""))[:2048])
        self.charge(native)
        if reason:
            self.issue(item, "CONTROL_REVIEW", reason, [item.ref], True)
        # 仅因保留停用请求才出现的容器也应跳过，避免空转或挤占原有启用步骤的编号。
        if not item.disabled and self.disabled_refs.issuperset(refs):
            reason = "所有子步骤均已停用，默认跳过此控制器"
            self.disabled_refs.add(item.ref)
            self.issue(item, "NODE_DISABLED", reason, [item.ref], True)
            self.mark_skipped([native], reason)
        if native["step_type"] == AutoTestStepType.IF:
            native["branch_items"][0]["branch_children"] = children
            return [native], writes
        native["children"] = children
        return [native], set()

    @staticmethod
    def walk_steps(steps: list[dict]) -> Iterator[dict]:
        """按执行树的深度优先顺序遍历步骤。

        :param steps: 根步骤
        :return: 步骤迭代器
        """
        for step in steps:
            yield step
            yield from _Preview.walk_steps(step.get("children", []))
            for branch in step.get("branch_items", []):
                yield from _Preview.walk_steps(branch.get("branch_children", []))

    def step_refs(self, steps: list[dict]) -> list[str]:
        """取得整棵步骤树的预览定位标识。

        :param steps: 平台步骤
        :return: 定位标识列表
        """
        return [step["_ref"] for step in self.walk_steps(steps)]

    def mark_skipped(self, steps: list[dict], reason: str) -> None:
        """标记控制器下等待用户确认的步骤。

        :param steps: 受影响步骤
        :param reason: 未能保留的控制语义
        :return: 无
        """
        for step in self.walk_steps(steps):
            step["step_is_skipped"] = True
            step["step_desc"] = (step["step_desc"] + "；" + reason)[:2048]
            self.charge(reason)

    def group(self, group: _Component, outer: list[_Component]) -> None:
        """生成一个线程组的独立脚本草稿。

        :param group: 来源线程组
        :param outer: 计划级作用域
        :return: 无
        """
        self.summary["thread_groups"] += 1
        self.error_policy = _property(group.node, "ThreadGroup.on_sample_error", "continue")
        group_components = [group]
        pending = list(reversed(group.children))
        while pending:
            component = pending.pop()
            # 停用处理器和子树不会在本组运行，不能据此判定组内主机变量已被改写。
            if component.disabled:
                continue
            group_components.append(component)
            pending.extend(reversed(component.children))
        self.load_variables(group_components)
        writes: set[str] = set()
        opaque = False
        for component in [*outer, *group_components]:
            mutated = component.writes
            if mutated is None:
                opaque = True
            else:
                writes.update(mutated)
        # 含函数的初值在每次平台脚本启动时求值；不能当作导入时已知的地址或条件常量。
        self.stable = {} if opaque else {key: val for key, val in self.initial.items()
                                         if key not in writes and "${" not in val}
        steps, _ = self.convert_level(group.children, outer, set(self.initial), False)
        refs = self.step_refs(steps)
        if group.inactive:
            reason = "原计划或线程组已停用，已保留脚本并默认跳过全部步骤"
            self.issue(group, "THREAD_GROUP_DISABLED", reason, refs, True)
            self.mark_skipped(steps, reason)
        if group.kind not in _GROUPS:
            self.summary["unsupported_components"] += 1
            reason = "当前导入版本暂不支持此线程组的调度，已提取子步骤并默认跳过，后续可补充调度配置"
            self.issue(group, "THREAD_GROUP_UNSUPPORTED", reason, refs, True)
            self.mark_skipped(steps, reason)
        elif group.kind != "ThreadGroup":
            self.issue(group, "THREAD_GROUP_LIFECYCLE", "初始化或清理线程组已单列，执行时机需手动配置", refs, True)
            self.mark_skipped(steps, "原初始化或清理生命周期需手动配置")
        loop = group.node.find("elementProp[@name='ThreadGroup.main_controller']")
        iterations = _property(loop, "LoopController.loops", "1") if loop is not None else "1"
        if (_property(group.node, "ThreadGroup.num_threads", "1") != "1" or iterations != "1"
            or _property(group.node, "ThreadGroup.scheduler", "false") == "true"
            or self.error_policy not in {"continue", ""}):
            self.issue(group, "THREAD_GROUP_SETTINGS", "仅生成单线程脚本，原负载、主循环、调度或错误策略需核对", refs)
        if not self.mode and refs:
            self.issue(group, "SAVE_CONFIG_REQUIRED", "保存前请为HTTP和TCP请求选择有效的应用执行配置，默认跳过的请求也需补齐", refs)
        if not self.tags:
            self.issue(group, "CASE_TAGS_REQUIRED", f"保存前请在目标应用中创建或选择{JMETER_TAG_NAME}标签", [])
        if iterations in {"0", "0.0"} or _property(group.node, "ThreadGroup.num_threads", "1") == "0":
            self.mark_skipped(steps, "原线程组设置为零次执行")
        if not steps:
            self.issue(group, "NO_HTTP_STEPS", "此线程组没有可转换的HTTP或TCP步骤", [])
            return

        node_refs = []
        used_names: set[str] = set()
        for no, step in enumerate(self.walk_steps(steps), 1):
            step["step_no"] = no
            step["step_name"] = self.unique_name(step.get("step_name") or step["_path"].split(" / ")[-1], used_names, no)
            node_refs.append(dict(node_ref=step.pop("_ref"), step_no=no, source_path=step.pop("_path")))
            self.summary["generated_steps"] += 1
            self.summary["skipped_steps"] += int(step["step_is_skipped"])
        name = self.unique_name(group.node.get("testname") or group.kind, self.group_names, len(self.scripts) + 1)
        case = dict(case_name=name, case_type=AutoTestCaseType.PRIVATE_SCRIPT.value,
                    case_project=self.project_id, case_tags=self.tags,
                    session_variables=[dict(key=k, value=v, desc="") for k, v in self.initial.items()])
        self.charge(case)
        self.charge(node_refs)
        draft = dict(case=case, steps=steps, source_path=group.path, node_refs=node_refs)
        try:
            AutoTestStepTreeUpdateList.model_validate(draft)
        except ValidationError:
            raise ParameterException(message="导入失败, 脚本字段超出平台支持范围，请检查步骤名称、变量和请求配置") from None
        self.scripts.append(draft)

    def plan(self, plan: _Component) -> None:
        """继承计划级配置并按来源顺序转换独立的线程组。

        :param plan: 当前测试计划
        :return: 无
        """
        outer = [item for item in plan.children if _is_config(item.kind)]
        self.initial, self.function_variable_chars, self.reserved = {}, {}, set()
        self.load_variables([plan, *outer])
        # 各组从同一份计划初值开始，局部同名变量和循环索引仅在当前脚本生效。
        initial, chars, reserved = self.initial, self.function_variable_chars, self.reserved
        first_script = len(self.scripts)
        first_group = self.summary["thread_groups"]
        for item in plan.children:
            if item.kind.endswith("ThreadGroup"):
                self.initial = initial.copy()
                self.function_variable_chars = chars.copy()
                self.reserved = reserved.copy()
                self.group(item, outer)
            elif not _is_config(item.kind) and item.kind not in _LISTENERS:
                self.summary["unsupported_components"] += 1
                self.issue(item, "PLAN_COMPONENT_UNSUPPORTED", "当前导入暂不支持此计划组件", [])
        if len(self.scripts) - first_script > 1 and any("${" in value for value in initial.values()):
            self.issue(plan, "VARIABLE_PER_SCRIPT", "线程组已拆为独立脚本，函数初值在各脚本启动时分别生成", [])
        if self.summary["thread_groups"] == first_group:
            self.issue(plan, "NO_THREAD_GROUP", "测试计划中没有可转换的线程组", [])

    @staticmethod
    def unique_name(name: str, used: set[str], index: int) -> str:
        """保留名称并为重名步骤或脚本追加顺序编号。

        :param name: 来源名称
        :param used: 已占用的名称
        :param index: 当前顺序号
        :return: 平台名称
        """
        candidate = name.strip()[:255] or "JMeter"
        base = candidate
        while candidate in used:
            suffix = f"（{index}）"
            candidate = base[:255 - len(suffix)] + suffix
            index += 1
        used.add(candidate)
        return candidate


def import_jmeter_preview(content: bytes, case_project: int, case_tags: list[int],
                         request_config_mode: str | None) -> dict:
    """将JMX测试计划转换为可预览的平台用户脚本。

    :param content: 上传文件字节
    :param case_project: 所属应用
    :param case_tags: 用户脚本标签
    :param request_config_mode: HTTP环境配置标识
    :return: scripts为脚本草稿，issues为转换提示，summary为数量统计
    :raises ParameterException: 文件大小或测试计划格式无效
    """
    preview, _ = parse_jmeter_document(content, case_project, case_tags, request_config_mode, enabled_only=False)
    return preview


def parse_jmeter_document(
    content: bytes, case_project: int, case_tags: list[int], request_config_mode: str | None, *, enabled_only: bool,
) -> tuple[dict, etree._Element]:
    """生成脚本预览并保留同一棵已验证的来源树。

    :param content: 上传文件字节
    :param case_project: 所属应用
    :param case_tags: 用户脚本标签
    :param request_config_mode: HTTP环境配置标识
    :param enabled_only: 是否排除停用节点及其子树
    :return: 脚本预览及用于核对断言和附件的来源树
    :raises ParameterException: 文件大小或测试计划格式无效
    """
    if not content or len(content) > JMX_MAX_BYTES:
        raise ParameterException(message="导入失败, JMX文件为空或超过8 MiB")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False,
                             remove_comments=True, remove_pis=True)
    try:
        root = etree.fromstring(content, parser=parser)
    except etree.XMLSyntaxError:
        raise ParameterException(message="导入失败, JMX文件包含无效XML") from None
    if root.getroottree().docinfo.doctype or root.tag != "jmeterTestPlan":
        raise ParameterException(message="导入失败, 文件必须是无DTD的JMeter测试计划")
    if len(root) != 1 or root[0].tag != "hashTree" or sum(1 for _ in root.iter()) > _MAX_ELEMENTS:
        raise ParameterException(message="导入失败, JMX根组件结构无效或节点过多")
    preview = _Preview(case_project, case_tags, request_config_mode, enabled_only)
    plans = preview.read_tree(root[0])
    if not plans or any(item.kind != "TestPlan" for item in plans):
        raise ParameterException(message="导入失败, 根组件必须是测试计划")
    for plan in plans:
        preview.plan(plan)
    return dict(scripts=preview.scripts, issues=preview.issues, summary=preview.summary), root


async def validate_jmeter_import_target(
    case_project: int, case_tags: list[int], request_config_mode: str | None,
    scope: DataScope, services: AutoTestServices,
) -> None:
    """校验用户选择的脚本归属和执行配置。

    :param case_project: 所属应用
    :param case_tags: 用户选择的标签ID
    :param request_config_mode: 应用配置标识
    :param scope: 当前用户的数据权限范围
    :param services: 自动化测试服务
    :return: 无
    :raises NotFoundException: 应用不存在
    :raises NoPermissionException: 应用不可见
    :raises ParameterException: 标签或配置与目标应用不匹配

    单次调用，仅用于主干解耦，无复用意图
    """
    await load_readable_project(scope, case_project)
    if case_tags and not await services.tag_curd.get_by_ids(case_tags, state__not=1, tag_project=case_project):
        raise ParameterException(message="导入失败, 所选标签在目标应用中不可用")
    if request_config_mode and not await services.env_config_curd.exists(
        config_mode=request_config_mode, project_id=case_project, env_type=AutoTestConfigNodeType.APP, state=0,
    ):
        raise ParameterException(message="导入失败, 所选HTTP执行配置在目标应用中不可用")
