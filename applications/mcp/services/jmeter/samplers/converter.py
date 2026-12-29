"""转换JMeter采样器、脚本处理器和查询步骤。"""

from __future__ import annotations

import csv
import re

import orjson
from lxml import etree

from applications.mcp.runtime import SOURCE_PREFIX
from applications.mcp.runtime.execution import CLEANUP_CODE, CLEANUP_DESC, CLEANUP_NAME
from applications.mcp.runtime.jdbc_mapping import PREFIX as JDBC_PREFIX
from applications.mcp.services.jmeter.components import (
    LISTENERS, SCRIPT_PHASES, Component, ConversionContext, component_kind, component_property, walk_steps,
)
from applications.mcp.services.jmeter.controls import query_poll
from applications.mcp.services.jmeter.samplers import jdbc
from applications.mcp.services.jmeter.scripting.assist import candidate, guidance
from applications.mcp.services.jmeter.scripting.groovy_jdbc import plan_query, query_hints
from applications.mcp.services.jmeter.scripting.script import script_text, translate
from applications.mcp.services.jmeter.sources import (
    KEEP_LIST, beanshell_processor, invalidate_rows, jdbc_columns, known_side_effect, snapshot,
    user_parameters,
)
from core.exceptions import ParameterException
from enums import AutoTestStepType
from .http import convert_http
from .tcp import TCP_SAMPLER, convert_tcp


_MAX_SCOPE_WORK = 48 * 1024 * 1024


class SamplerConverter(ConversionContext):
    """把采样器及其前后处理器转换为平台步骤。"""

    def setup_snapshot(self, item: Component, columns: list[str], copies: list[str], steps: list[dict]) -> set[str]:
        """为前置查询装配显式授权的测试快照。

        :param item: 原始采样器
        :param columns: 结果列
        :param copies: 同步复制到第二行的列
        :param steps: 当前层步骤
        :return: 确定提供的行号变量

        单次调用，仅用于主干解耦，无复用意图
        """
        if item.ref not in self.setup_queries:
            self.issue(item, "JMX_JDBC_REQUIRED", "运行中查询需配置真实数据源，未执行原始SQL", [], True)
            return set()
        name = f"jdbc_{self.file_digest}_{item.ref}.csv"
        attachment = self.snapshot_files.get(name)
        try:
            result = snapshot(attachment[1], columns, copies) if attachment else None
        except (ValueError, csv.Error):
            self.issue(item, "JMX_JDBC_INVALID", "测试快照列、编码、数据内容或大小不符合要求", [], True)
            return set()
        if not result:
            self.issue(item, "JMX_JDBC_REQUIRED", "前置查询需配置数据源，或显式绑定脱敏测试快照", [], True)
            self.issues[-1].update(dependency_name=name, columns=columns)
            self.charge(columns)
            return set()
        ref = item.ref + "_py_snapshot"
        step = dict(step_type=AutoTestStepType.PYTHON.value, step_name="[测试快照] " + item.ref, code=result.code,
                    step_is_skipped=False, step_desc="固定测试数据，未连接原数据库", _ref=ref, _path=item.path)
        self.charge(step)
        steps.append(step)
        self.issue(item, "JMX_JDBC_SNAPSHOT", "本步骤使用固定测试快照，执行时不会查询数据库", [ref])
        self.issues[-1].update(dependency_name=name, dependency_file_id=attachment[0])
        return result.writes

    def debug_sampler(self, item: Component, available: set[str],
                      steps: list[dict], blocked: bool) -> bool:
        """保留调试采样器附带的受支持清理动作。

        :param item: 调试采样器
        :param available: 当前可用的变量名
        :param steps: 当前层的步骤列表
        :param blocked: 上级是否已经跳过
        :return: 是否完整处理了调试采样器
        """
        if not item.children:
            self.issue(item, "DEBUG_SAMPLER_SKIPPED", "已略过仅用于查看变量的调试采样器", [])
            return True
        if (len(item.children) != 1 or known_side_effect(item.children[0].node) != "cleanup"
                or KEEP_LIST not in available):
            return False
        component = item.children[0]
        ref = item.ref + "_py_" + component.ref
        step = dict(step_type=AutoTestStepType.PYTHON.value, step_name=CLEANUP_NAME, code=CLEANUP_CODE,
                    step_is_skipped=blocked, step_desc=(CLEANUP_DESC + " " + component.path)[:2048],
                    _ref=ref, _path=component.path)
        self.charge(step)
        steps.append(step)
        keep = set(self.initial.get(KEEP_LIST, "").split(","))
        available.intersection_update(keep | {key for key in available if key.startswith("可用")})
        self.issue(component, "JMX_CLEANUP", "保留指定变量和可用前缀变量，清除其余会话项", [ref])
        return True

    def python_step(self, component: Component, owner: Component, phase: str,
                    blocked: bool, available: set[str]) -> tuple[dict | None, set[str]]:
        """按来源和目标采样器生成原生Python步骤。

        :param component: 脚本组件
        :param owner: 实际执行的采样器
        :param phase: 所处阶段
        :param blocked: 祖先是否已跳过
        :param available: 前置阶段已确认的变量来源
        :return: 步骤及其确定产出的变量
        """
        ref = owner.ref + "_py_" + component.ref
        original = owner.node.get("testname") or owner.kind
        if component.kind == "UserParameters":
            try:
                result = user_parameters(component.node, available)
            except ValueError:
                self.issue(component, "JMX_PARAMETERS_REQUIRED", "用户参数行、更新周期或引用来源需补配", [owner.ref], True)
                return None, set()
        else:
            result = translate(component.node, original, ref)
        decision = self.assistance.get(component.ref) if result is None else None
        direct = component.kind in {"JSR223Sampler", "JSR223PreProcessor", "JSR223PostProcessor"} and (
            "executeQuery" in script_text(component.node))
        if direct and result is None:
            try:
                return self.groovy_query(component, owner, phase, blocked, available, decision)
            except ValueError:
                if decision:
                    self.issue(component, "JMX_AI_INVALID", "查询候选与原始语句、列或数据源不符", [owner.ref], True)
                    return None, set()
        elif result is None and decision:
            assertion = "jmx_assert_" + ref if phase == "断言" else ""
            try:
                result = candidate(decision["expression"], assertion, decision["approved"])
            except ValueError:
                self.issue(component, "JMX_AI_INVALID", "候选不符合受限Python表达式规则", [owner.ref], True)
                return None, set()
        if result is None:
            self.summary["unsupported_components"] += 1
            self.issue(component, "JMX_AI_REQUIRED", f"{phase}脚本需核对来源后由Agent提供候选",
                       [owner.ref], True)
            hints = {"phase": phase, **guidance(script_text(component.node))}
            if direct:
                hints["jdbc"] = query_hints(component.node, self.pool_refs)
            self.charge(hints)
            self.issues[-1]["assistance"] = hints
            return None, set()
        if not decision:
            component.writes = result.may_write
        if not blocked and self.jdbc_names and phase in {"前置", "采样"}:
            # 只检查已声明的查询列，普通可选变量仍允许脚本自行提供默认值。
            reads = re.findall(r"""(?:values|session_variables)(?:\.get\(|\[)['"]([\w.-]+_(?:\d+|#))['"]""", result.code)
            if any(key.rsplit("_", 1)[0] in self.jdbc_names and key not in available for key in reads):
                self.issue(component, "JMX_JDBC_INPUT", "脚本依赖尚未提供的查询结果", [owner.ref], True)
                blocked = True
        if result.pending:
            self.issue(component, "JMX_AI_REVIEW", "候选已校验，请核对表达式及执行阶段后确认",
                       [ref, owner.ref], True)
        elif decision:
            self.issue(component, "JMX_AI_APPROVED", "已应用审核后的候选", [ref])
        step = dict(step_type=AutoTestStepType.PYTHON.value, step_name=f"[{phase}] {component.node.get('testname') or component.kind}"[:255],
                    code=result.code, step_is_skipped=blocked or result.pending,
                    step_desc=("JMeter来源 " + component.path)[:2048], _ref=ref, _path=component.path)
        if result.definitions:
            step["defined_variables"] = result.definitions
        if result.assertion:
            step["assert_validators"] = [dict(name="JMeter业务断言", source="变量池", expr="$." + result.assertion,
                                              operation="等于", except_value="pass")]
        self.charge(step)
        return step, result.writes

    def groovy_query(self, component: Component, owner: Component, phase: str, blocked: bool,
                     available: set[str], decision: dict | None) -> tuple[dict | None, set[str]]:
        """复用数据库步骤转换器生成脚本查询及可选的两路分支。

        :param component: 内联查询
        :param owner: 所属采样器
        :param phase: 脚本执行阶段
        :param blocked: 上游是否阻断
        :param available: 已有来源的输入
        :param decision: Agent候选及审核状态
        :return: 原生数据库步骤或条件分支和有效输出
        :raises ValueError: 查询映射不符合原脚本
        """
        plan = plan_query(component.node, self.pool_refs, self.sources, decision["expression"] if decision else None)
        ref = owner.ref + "_db_" + component.ref
        if decision:
            pending = not decision["approved"]
            self.issue(component, "JMX_AI_REVIEW" if pending else "JMX_AI_APPROVED",
                       "请核对查询分支、返回列和原库路由与平台配置的对应关系" if pending else "已应用审核后的数据库查询映射",
                       [ref, owner.ref], pending)
            blocked |= pending
        if plan.selector and plan.selector not in available:
            self.issue(component, "JMX_JDBC_INPUT", "查询分支缺少选择变量", [ref], True)
            blocked = True
        self.jdbc_names.update(plan.columns)
        for key in plan.columns:
            self.row_references.setdefault(key, {key + "_1", key + "_#"})
        children = []
        for pool, sql in plan.queries:
            node = etree.Element("JDBCSampler", testname=component.node.get("testname") or "脚本查询")
            fields = dict(dataSource=pool, queryType="Select Statement", query=sql, variableNames=",".join(plan.columns))
            for name, value in fields.items():
                etree.SubElement(node, "stringProp", name=name).text = value
            query = Component(node, component.ref, component.path, component.size)
            step, names = self.database_step(query, owner, phase, blocked, available)
            if not step:
                return None, set()
            children.append(step)
        component.writes = names
        if not plan.selector:
            return children[0], names
        condition = dict(condition_expr="=$" + "{" + plan.selector + "}", condition_compare="等于",
                         condition_value="=" + plan.expected)
        skipped = any(child["step_is_skipped"] for child in children)
        for index, child in enumerate(children):
            child.update(_ref=ref + "_" + str(index), step_is_skipped=skipped)
        branches = [dict(branch_type="if", branch_conditions=condition, branch_children=children[:1]),
                    dict(branch_type="else", branch_children=children[1:])]
        return dict(step_type=AutoTestStepType.IF.value, step_name="选择脚本查询", step_desc="JMeter脚本查询路由", branch_items=branches,
                    step_is_skipped=skipped, _ref=ref, _path=component.path), names

    def database_step(self, item: Component, owner: Component, phase: str, blocked: bool,
                      available: set[str]) -> tuple[dict | None, set[str]]:
        """按连接池和顺序列生成原生数据库操作。

        :param item: 查询组件
        :param owner: 关联采样器
        :param phase: 执行阶段
        :param blocked: 上文阻断状态
        :param available: 此时有来源的输入
        :return: 数据库步骤和可供后续引用的变量
        """
        columns = jdbc_columns(item.node)
        copies = item.query_shape()[1]
        pool = jdbc.resolve_value(component_property(item.node, "dataSource"), self.raw_variables, set())
        source = self.sources.get(pool)
        sql = component_property(item.node, "query").strip()
        ref = owner.ref + "_db_" + item.ref
        if not source or not columns or (item is not owner and item.children) or component_property(item.node, "queryArguments"):
            self.issue(item, "JMX_JDBC_UNSUPPORTED", "请核对数据源、查询类型、附属组件和输出列名", [owner.ref], True)
            return None, set()
        desc = JDBC_PREFIX + orjson.dumps([*source, columns, copies]).decode()
        try:
            _, reads = jdbc.bind_select(sql, source[0])
        except ValueError:
            self.issue(item, "JMX_JDBC_SQL", "仅支持单条只读查询和完整字符串值参数", [owner.ref], True)
            return None, set()
        if len(desc) > 2048:
            self.issue(item, "JMX_JDBC_COLUMNS", "查询列映射过长，请拆分查询", [owner.ref], True)
            return None, set()
        aliases = {key for key in set(reads) - available if key in self.single_columns
                   and {key + "_1", key + "_#"} <= available}
        if aliases:
            sql = jdbc.first_row_sql(sql, aliases)
            self.issue(item, "JMX_JDBC_FIRST_ROW", "已将单行查询的无行号引用关联到第一行，请核对结果", [ref])
        if missing := set(reads) - available - aliases:
            self.issue(item, "JMX_JDBC_INPUT", "查询缺少输入变量 " + "、".join(sorted(missing))[:256], [ref], True)
            blocked = True
        names = set().union(*(self.row_references.get(key, ()) for key in columns))
        names.update(key + "_2" for key in copies)
        item.writes = names
        name = f"[{phase}] {item.node.get('testname') or item.kind}"[:128]
        operation = dict(name=name, expr=sql, project_id=self.project_id, project_name="", config_mode="",
                         variable_name="jmxJdbc_" + ref, desc=desc)
        step = dict(step_type=AutoTestStepType.DATABASE.value, step_name=name, database_operates=[operation],
                    step_is_skipped=blocked, step_desc=(SOURCE_PREFIX + item.path)[:2048], _ref=ref, _path=item.path)
        self.charge(step)
        if item.ref in self.setup_queries and not item.inactive:
            self.issue(item, "JMX_JDBC_SNAPSHOT_AVAILABLE", "可选择绑定脱敏快照以替代此前置查询", [ref])
            self.issues[-1].update(dependency_name=f"jdbc_{self.file_digest}_{item.ref}.csv", columns=columns)
            self.charge(columns)
        return step, names

    def poll_steps(self, item: Component, component: Component, known: set[str], blocked: bool) -> list[dict]:
        """匹配条件循环中的计数查询与后置等待。

        :param item: 数据库采样器
        :param component: 后置处理器
        :param known: 可用变量名
        :param blocked: 上游是否阻断
        :return: 保留更新和等待顺序的步骤或空列表

        单次调用，仅用于主干解耦，无复用意图
        """
        parent = item.node.getparent().getprevious()
        columns = jdbc_columns(item.node)
        if (component.children or len(item.children) != 1 or len(columns) != 1
                or parent is None or component_kind(parent) != "WhileController"
                or not re.match(r"(?i)\s*select\s+count\s*\(\s*\*\s*\)\s+from\b", component_property(item.node, "query"))):
            return []
        poll = query_poll(component.node, columns[0], known, item.ref + "_py_" + component.ref)
        if not poll:
            return []
        additions, flag, counter = poll
        if component_property(parent, "WhileController.condition") != '${__jexl3(${' + flag + '}=="1",)}':
            return []
        for part in walk_steps(additions):
            part.update(step_is_skipped=blocked, step_desc="JMeter查询轮询", _path=component.path)
        self.charge(additions)
        component.writes = {flag, counter}
        self.polls.add(item.ref)
        return additions

    def script_chain(self, item: Component, scope: list[Component], blocked: bool,
                     available: set[str]) -> tuple[list[dict], list[dict], list[Component], bool, set[str], set[str]]:
        """按阶段编排脚本和提取，无法保序时阻断整个采样器。

        :param item: 目标采样器
        :param scope: 有效作用域
        :param blocked: 祖先跳过标记
        :param available: 请求前已确认的变量名
        :return: 前置、后置、剩余组件、阻断状态及各阶段变量
        """
        before, after, assertions, remaining = [], [], [], []
        inputs, outputs = set(), set()
        if self.sources and any(c.kind in jdbc.PROCESSORS for c in scope):
            # JMeter先完成全部前置处理器，再执行请求和后置处理器，各阶段内按原序。
            scope = sorted(scope, key=lambda c: not (c.kind.endswith("PreProcessor") or c.kind == "UserParameters"))
        for component in scope:
            kind = component.kind
            if kind == "DebugPostProcessor" and not component.children:
                self.issue(component, "JMX_DEBUG_OUTPUT", "使用平台执行报告查看变量，不追加调试子样本", [item.ref])
                continue
            if kind == "BeanShellPreProcessor" and not component.children:
                serial = beanshell_processor(component.node)
                if serial:
                    step = dict(step_type=AutoTestStepType.PYTHON.value, step_name="生成日期和流水参数",
                                step_is_skipped=blocked, code=serial.code, step_desc="JMeter前置参数",
                                _ref=item.ref + "_py_" + component.ref, _path=component.path)
                    if serial.definitions:
                        step["defined_variables"] = serial.definitions
                    self.charge(step)
                    before.append(step)
                    component.writes = serial.writes
                    inputs.update(serial.writes)
                    continue
            if kind == "BeanShellPostProcessor" and not component.children:
                pause = re.fullmatch(r"\s*Thread\.sleep\((\d{1,6})\);\s*", component_property(component.node, "script"))
                if (pause and 0 < int(pause[1]) <= 300000
                        and not any(component_property(component.node, field) for field in ("filename", "parameters"))):
                    # 保持响应提取、固定等待和查库的先后顺序。
                    ref = item.ref + "_py_" + component.ref
                    timer = dict(step_type=AutoTestStepType.WAIT.value, step_name="响应后等待",
                                 wait=int(pause[1]) / 1000, step_is_skipped=blocked,
                                 step_desc=("JMeter来源 " + component.path)[:2048], _ref=ref, _path=component.path)
                    self.charge(timer)
                    after.append(timer)
                    continue
            if kind not in SCRIPT_PHASES and not (self.sources and kind in jdbc.PROCESSORS) and kind != "UserParameters":
                if after and kind.endswith(("Extractor", "PostProcessor")):
                    self.issue(component, "JMX_PROCESSOR_ORDER", "提取与脚本交错，无法保持原顺序", [item.ref], True)
                    blocked = True
                remaining.append(component)
                continue
            phase = jdbc.PROCESSORS.get(kind) or SCRIPT_PHASES.get(kind, "前置")
            known = available | inputs
            if phase != "前置":
                known.update(outputs)
                if item.kind == "JDBCSampler":
                    for column in jdbc_columns(item.node):
                        known.update(self.row_references.get(column, ()))
                for earlier in remaining:
                    if earlier.kind.endswith(("Extractor", "PostProcessor")):
                        known.update(earlier.writes or ())
            if kind == "JSR223PostProcessor" and item.kind == "JDBCSampler":
                poll = self.poll_steps(item, component, known, blocked)
                if poll:
                    after.extend(poll)
                    outputs.update(component.writes)
                    continue
            if kind in jdbc.PROCESSORS:
                step, names = self.database_step(component, item, phase, blocked, known)
                if phase == "前置":
                    invalidate_rows(available, jdbc_columns(component.node))
            else:
                step, names = self.python_step(component, item, phase, blocked, known)
            if not step:
                blocked = True
                continue
            blocked |= step["step_is_skipped"]
            if phase == "前置":
                before.append(step)
                inputs.update(names)
            else:
                (assertions if phase == "断言" else after).append(step)
                outputs.update(names)
        return before, after + assertions, remaining, blocked, inputs, outputs

    def script_sampler(self, item: Component, scope: list[Component], available: set[str],
                       blocked: bool) -> tuple[list[dict], set[str]]:
        """将独立脚本和查询采样器保留在原控制器内部。

        :param item: 采样器
        :param scope: 外层作用域
        :param available: 当前可用变量
        :param blocked: 祖先跳过标志
        :return: 独立步骤及其有效输出
        """
        database = item.kind == "JDBCSampler"
        # 固定复制脚本由查询结果映射直接完成，不再重复执行。
        modifiers = scope if database and item.query_shape()[1] else scope + item.children
        before, after, remaining, blocked, inputs, outputs = self.script_chain(item, modifiers, blocked, available)
        if database:
            main, names = self.database_step(item, item, "采样", blocked, available | inputs)
            invalidate_rows(available, jdbc_columns(item.node))
        else:
            main, names = self.python_step(item, item, "采样", blocked, available | inputs)
        steps = before + ([main] if main else []) + after
        if any(c.kind.endswith(("Timer", "Extractor", "Assertion", "Processor")) for c in remaining):
            self.issue(item, "JMX_SAMPLER_SCOPE", "独立脚本含不支持的处理器或定时器", [item.ref], True)
            blocked = True
        if not main or blocked or main["step_is_skipped"]:
            self.mark_skipped(steps, "独立脚本需确认后执行")
            # 已翻译的固定写入只让对应名称失效，未知脚本仍需作废所有潜在旧值。
            for processor in [item, *scope, *item.children]:
                if processor.writes is None:
                    available.clear()
                    break
                available.difference_update(processor.writes)
            return steps, set()
        produced = inputs | names | outputs
        available.update(produced)
        return steps, produced

    def sampler(self, item: Component, scope: list[Component], available: set[str],
                blocked: bool) -> tuple[list[dict], set[str]]:
        """转换请求采样器并更新后续步骤可引用的变量。

        :param item: 采样器
        :param scope: 继承的配置
        :param available: 当前可用变量名
        :param blocked: 祖先是否已降级
        :return: 按执行顺序排列的等待和请求步骤及实际产出的变量名
        :raises ParameterException: 展开作用域超过解析预算
        """
        scope = scope + [c for c in item.children if c.kind not in LISTENERS]
        self.scope_work += sum(c.size for c in scope) + len(self.stable) * 16
        if self.scope_work > _MAX_SCOPE_WORK:
            raise ParameterException(message="导入失败, 请求配置展开后过大，请拆分测试计划")
        scripts = [c for c in scope if c.kind in SCRIPT_PHASES or c.kind in jdbc.PROCESSORS or c.kind == "UserParameters"]
        before, after, scope, blocked, inputs, outputs = self.script_chain(item, scope, blocked, available)
        for modifier in scope:
            if modifier.kind == "JDBCPreProcessor":
                invalidate_rows(available, jdbc_columns(modifier.node))
            if modifier.kind.endswith("PreProcessor") or modifier.kind in {"CSVDataSet", "UserParameters", "CounterConfig"}:
                writes = modifier.writes
                available.difference_update(available.copy() if writes is None else writes)
        available.update(inputs)
        static = {key: value for key, value in self.stable.items() if key in available and key not in inputs}
        modifiers = [c.node for c in scope]
        # 定时器作用于范围内每个采样器，不能只在控制器末尾等待一次。
        delays = [component_property(node, "ConstantTimer.delay") for node in modifiers if node.tag == "ConstantTimer"]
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
            if modifier.kind == "JDBCPostProcessor":
                invalidate_rows(available, jdbc_columns(modifier.node))
            writes = modifier.writes
            available.difference_update(available.copy() if writes is None else writes)
        available.difference_update(available.copy() if item.writes is None else item.writes)
        steps = before + steps + after
        if step["step_is_skipped"] and blocked:
            for processor in scripts:
                if processor.writes is None:
                    available.clear()
                    break
                available.difference_update(processor.writes)
        if step["step_is_skipped"]:
            self.mark_skipped(before + after, "关联请求已跳过")
            available.difference_update(inputs | outputs | produced)
            return steps, set()
        produced.update(inputs | outputs)
        available.update(produced)
        return steps, produced
