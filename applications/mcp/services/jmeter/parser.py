"""解析JMX文档并将测试计划组装为脚本预览。"""

from __future__ import annotations

import hashlib
import re

from lxml import etree
from pydantic import ValidationError

from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateList
from applications.mcp.services.jmeter.samplers.converter import SamplerConverter
from applications.mcp.services.jmeter.samplers.tcp import TCP_SAMPLER
from applications.mcp.services.jmeter.scripting.script import script_text
from core.exceptions import ParameterException
from enums import AutoTestCaseType, AutoTestStepType
from .components import (
    CONTROLLERS, LISTENERS, REFERENCES, SCRIPT_PHASES, SCRIPT_SAMPLERS, SIMPLE_CONTROLLERS, THREAD_GROUPS, Component,
    component_property, is_config, walk_steps,
)
from .controls import BranchCoverage, convert_controller
from .limits import JMX_MAX_BYTES
from .samplers import jdbc
from .sources import invalidate_rows, jdbc_columns
from .tags import JMETER_TAG_NAME


# 输入树和展开后的配置均须受限，避免一个大请求头在数千个采样器中重复展开。
_MAX_ELEMENTS = 50000


class PlanConverter(SamplerConverter):
    """按线程组和控制流组装JMeter脚本预览。"""

    def convert_level(self, items: list[Component], outer: list[Component], available: set[str],
                      blocked: bool) -> tuple[list[dict], set[str]]:
        """转换同一层的步骤并按请求作用域处理输入变量和产出。

        :param items: 当前组件列表
        :param outer: 外层生效的配置
        :param available: 此路径上已知可用的变量名
        :param blocked: 祖先控制逻辑是否已降级
        :return: 步骤列表和此层顺序执行后确定的产出变量
        """
        own_config = [item for item in items if is_config(item.kind)]
        scope = outer + own_config if own_config else outer
        steps: list[dict] = []
        produced: set[str] = set()
        coverage: BranchCoverage | None = None
        missing_query = False
        scoped_execution = any(c.kind.endswith(("Processor", "Timer", "Assertion", "Extractor"))
                               or c.kind == "UserParameters" for c in scope)
        for item in items:
            kind = item.kind
            if is_config(kind) or kind in LISTENERS or kind == "JDBCDataSource":
                continue
            if kind in REFERENCES:
                coverage = None
                self.summary["unsupported_components"] += 1
                self.issue(item, "REFERENCE_UNSUPPORTED", "暂不转换外部引用、模块引用或模板定义", [])
                if kind != "TestFragmentController":
                    available.clear()
                continue
            # 停用子树可引用上文，但它的提取、赋值和处理器不能改变后续步骤的变量来源。
            local = available.copy() if item.disabled else available
            if kind == "DebugSampler" and not scoped_execution and self.debug_sampler(item, local, steps, blocked):
                coverage = None
                continue
            snapshot_name = f"jdbc_{self.file_digest}_{item.ref}.csv"
            if kind == "JDBCSampler" and not scoped_execution and (
                not self.sources or item.ref in self.setup_queries and snapshot_name in self.snapshot_files
            ):
                columns, copies = item.query_shape()
                if columns:
                    coverage = None
                    invalidate_rows(available, columns)
                    names = self.setup_snapshot(item, columns, copies, steps)
                    missing_query |= not names
                    available.update(names)
                    produced.update(names)
                    continue
            if kind == "JDBCSampler" and self.sources:
                nested, names = self.script_sampler(item, scope, local, blocked)
                missing_query |= not names and not item.disabled
            elif kind in SCRIPT_SAMPLERS:
                if missing_query and not item.disabled:
                    self.issue(item, "JMX_JDBC_INPUT", "独立脚本前的查询结果尚未提供，请先配置数据源", [item.ref], True)
                nested, names = self.script_sampler(item, scope, local, blocked or missing_query)
            elif kind in {"HTTPSamplerProxy", TCP_SAMPLER}:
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

    def control(self, item: Component, scope: list[Component], available: set[str],
                blocked: bool) -> tuple[list[dict], set[str]]:
        """转换控制器或在其原位置提取子步骤。

        :param item: 控制器或未知组件
        :param scope: 继承的配置
        :param available: 当前可用变量
        :param blocked: 祖先是否已降级
        :return: 生成的步骤和产出变量，条件分支的产出由同层覆盖范围决定是否可用
        """
        if item.kind in SIMPLE_CONTROLLERS:
            steps, names = self.convert_level(item.children, scope, available, blocked)
            if item.kind == "TransactionController":
                self.issue(item, "TRANSACTION_FLATTENED", "已保留子步骤顺序，事务计时与父样本统计未迁移",
                           self.step_refs(steps))
            return steps, names

        native = None
        reason = "当前导入暂不支持此组件"
        local = available.copy()
        static = {key: value for key, value in self.stable.items() if key in available}
        if item.kind in CONTROLLERS and item.kind != "WhileController":
            native, reason = convert_controller(item.node, static, self.reserved, item.ref, self.error_policy,
                                                available_names=available)
        if native and native.get("loop_value"):
            local.add(native["loop_value"])
        child_blocked = blocked or (native is None and item.kind != "WhileController")
        children, writes = self.convert_level(item.children, scope, local, child_blocked)
        if item.kind == "WhileController":
            native, reason = convert_controller(item.node, static, self.reserved, item.ref, self.error_policy,
                                                while_writes=writes, available_names=available)
            if native and len(item.children) == 1 and item.children[0].ref in self.polls:
                native["loop_timeout"] = 300
                self.issue(item, "JMX_POLL_LIMIT", "查询轮询按平台上限执行，最多100轮或300秒，请核对原等待时长", [item.ref])
                reason = ""
        refs = self.step_refs(children)
        # 分支与循环都可能不执行；子树中原有变量一旦可能被未转换组件改写，就不能沿用旧值。
        available.intersection_update(local)
        if not native:
            self.summary["unsupported_components"] += 1
            if not item.kind.endswith("Controller"):
                for processor in item.children:
                    if processor.kind in SCRIPT_PHASES:
                        self.issue(processor, "JMX_PARENT_UNSUPPORTED",
                                   "脚本依赖未转换的采样器，需先补齐采样器语义", refs, not item.inactive)
            available.difference_update(available.copy() if item.writes is None else item.writes)
            opaque_expression = any("__groovy(" in (prop.text or "") or "__BeanShell(" in (prop.text or "")
                                    or "__javaScript(" in (prop.text or "") for prop in item.node)
            if opaque_expression or (item.kind not in CONTROLLERS and not item.kind.endswith("Controller")):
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

    def group(self, group: Component, outer: list[Component]) -> None:
        """生成一个线程组的独立脚本草稿。

        :param group: 来源线程组
        :param outer: 计划级作用域
        :return: 无
        """
        self.summary["thread_groups"] += 1
        self.error_policy = component_property(group.node, "ThreadGroup.on_sample_error", "continue")
        group_components = [group]
        pending = list(reversed(group.children))
        while pending:
            component = pending.pop()
            # 停用处理器和子树不会在本组运行，不能据此判定组内主机变量已被改写。
            if component.disabled:
                continue
            group_components.append(component)
            pending.extend(reversed(component.children))
        # 快照仅可替代首个业务步骤之前的顺序查询，不能代替运行时查库断言或循环中的查询。
        self.jdbc_names = {name for component in [*outer, *group_components] if component.kind.startswith("JDBC")
                           for name in jdbc_columns(component.node)}
        # 仅对唯一生产者的顶层单行查询关联无行号引用，不猜测多行查询中要使用的行。
        self.single_columns = jdbc.single_row_columns([c.node for c in group_components if c.kind.startswith("JDBC")])
        self.setup_queries.clear()
        for component in group_components[1:]:
            if component.kind in SIMPLE_CONTROLLERS or component.kind in LISTENERS or is_config(component.kind) or component.kind == "JDBCDataSource":
                continue
            if component.kind != "JDBCSampler" or not component.query_shape()[0]:
                break
            self.setup_queries.add(component.ref)
        self.load_variables(group_components)
        pools = self.plan_sources + [c for c in group_components if c.kind == "JDBCDataSource"]
        definitions = [c.node for c in pools]
        targets = jdbc.collect_sources(definitions, self.raw_variables, self.initial) if definitions else {}
        self.sources = {name: target for name, target in targets.items() if target}
        self.pool_refs = {}
        for pool in pools:
            name = jdbc.resolve_value(component_property(pool.node, "dataSource"), self.raw_variables, set())
            if name in self.sources:
                self.pool_refs[pool.ref] = name
        self.row_references = {key: {key + "_1", key + "_#"} for key in self.jdbc_names}
        if self.sources:
            for c in group_components:
                if c.kind in SCRIPT_PHASES or c.kind in SCRIPT_SAMPLERS:
                    self.reserved.update(re.findall(r"""vars\.get\(\s*['"]([\w.-]+_\d+)['"]""", script_text(c.node)))
            for name in self.reserved:
                prefix, _, index = name.rpartition("_")
                if prefix in self.row_references and index.isdecimal() and not index.startswith("0"):
                    self.row_references[prefix].add(name)
        writes: set[str] = set()
        opaque = False
        for component in [*outer, *group_components]:
            mutated = component.writes
            if mutated is None:
                opaque = True
            else:
                writes.update(mutated)
        for row_names in self.row_references.values():
            writes.update(row_names)
        # 含函数的初值在每次平台脚本启动时求值；不能当作导入时已知的地址或条件常量。
        self.stable = {} if opaque else {key: val for key, val in self.initial.items()
                                         if key not in writes and "${" not in val}
        steps, _ = self.convert_level(group.children, outer, set(self.initial), False)
        refs = self.step_refs(steps)
        if group.inactive:
            reason = "原计划或线程组已停用，已保留脚本并默认跳过全部步骤"
            self.issue(group, "THREAD_GROUP_DISABLED", reason, refs, True)
            self.mark_skipped(steps, reason)
        if group.kind not in THREAD_GROUPS:
            self.summary["unsupported_components"] += 1
            reason = "当前导入版本暂不支持此线程组的调度，已提取子步骤并默认跳过，后续可补充调度配置"
            self.issue(group, "THREAD_GROUP_UNSUPPORTED", reason, refs, True)
            self.mark_skipped(steps, reason)
        elif group.kind != "ThreadGroup":
            self.issue(group, "THREAD_GROUP_LIFECYCLE", "初始化或清理线程组已单列，执行时机需手动配置", refs, True)
            self.mark_skipped(steps, "原初始化或清理生命周期需手动配置")
        loop = group.node.find("elementProp[@name='ThreadGroup.main_controller']")
        iterations = component_property(loop, "LoopController.loops", "1") if loop is not None else "1"
        if (component_property(group.node, "ThreadGroup.num_threads", "1") != "1" or iterations != "1"
            or component_property(group.node, "ThreadGroup.scheduler", "false") == "true"
            or self.error_policy not in {"continue", ""}):
            self.issue(group, "THREAD_GROUP_SETTINGS", "仅生成单线程脚本，原负载、主循环、调度或错误策略需核对", refs)
        if not self.mode and any(s["step_type"] in {AutoTestStepType.HTTP, AutoTestStepType.TCP}
                                 for s in walk_steps(steps)):
            self.issue(group, "SAVE_CONFIG_REQUIRED", "保存前请为HTTP和TCP请求选择有效的应用执行配置，默认跳过的请求也需补齐", refs)
        if not self.tags:
            self.issue(group, "CASE_TAGS_REQUIRED", f"保存前请在目标应用中创建或选择{JMETER_TAG_NAME}标签", [])
        if iterations in {"0", "0.0"} or component_property(group.node, "ThreadGroup.num_threads", "1") == "0":
            self.mark_skipped(steps, "原线程组设置为零次执行")
        if not steps:
            self.issue(group, "NO_HTTP_STEPS", "此线程组没有可转换的HTTP或TCP步骤", [])
            return

        node_refs = []
        used_names: set[str] = set()
        for no, step in enumerate(walk_steps(steps), 1):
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

    def plan(self, plan: Component) -> None:
        """继承计划级配置并按来源顺序转换独立的线程组。

        :param plan: 当前测试计划
        :return: 无
        """
        outer = [item for item in plan.children if is_config(item.kind)]
        self.initial, self.function_variable_chars, self.reserved = {}, {}, set()
        self.plan_sources = [c for c in plan.children if c.kind == "JDBCDataSource" and not c.disabled]
        self.raw_variables = {}
        self.load_variables([plan, *outer])
        raw = self.raw_variables
        # 各组从同一份计划初值开始，局部同名变量和循环索引仅在当前脚本生效。
        initial, chars, reserved = self.initial, self.function_variable_chars, self.reserved
        first_script = len(self.scripts)
        first_group = self.summary["thread_groups"]
        for item in plan.children:
            if item.kind.endswith("ThreadGroup"):
                self.raw_variables = raw.copy()
                self.initial = initial.copy()
                self.function_variable_chars = chars.copy()
                self.reserved = reserved.copy()
                self.group(item, outer)
            elif item.kind == "JDBCDataSource" and not item.children:
                self.issue(item, "JMX_JDBC_CONFIG", "仅根据数据库目标匹配平台配置，不导入连接和凭据", [])
            elif not is_config(item.kind) and item.kind not in LISTENERS:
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
    assistance: dict[str, dict] | None = None, snapshot_files: dict[str, tuple[str, bytes]] | None = None,
) -> tuple[dict, etree._Element]:
    """生成脚本预览并保留同一棵已验证的来源树。

    :param content: 上传文件字节
    :param case_project: 所属应用
    :param case_tags: 用户脚本标签
    :param request_config_mode: HTTP环境配置标识
    :param enabled_only: 是否排除停用节点及其子树
    :param assistance: 按节点编号索引的候选及确认状态
    :param snapshot_files: MCP显式绑定的测试数据附件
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
    preview = PlanConverter(case_project, case_tags, request_config_mode, enabled_only)
    preview.assistance = assistance or {}
    preview.snapshot_files = snapshot_files or {}
    preview.file_digest = hashlib.sha256(content).hexdigest()[:12]
    plans = preview.read_tree(root[0])
    if not plans or any(item.kind != "TestPlan" for item in plans):
        raise ParameterException(message="导入失败, 根组件必须是测试计划")
    for plan in plans:
        preview.plan(plan)
    return dict(scripts=preview.scripts, issues=preview.issues, summary=preview.summary), root
