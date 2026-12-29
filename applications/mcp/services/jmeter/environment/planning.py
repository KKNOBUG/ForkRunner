"""仅在MCP导入的JMX步骤上生成可审阅的执行环境计划。"""

import re
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from applications.mcp.services.jmeter.samplers.tcp import tcp_target
from applications.mcp.services.drafts.targets import (
    available_configs, bind_environment, environment_question, request_origin,
)
from applications.mcp.services.drafts.rules import issue, step_entries
from applications.mcp.schemas.draft_schema import JmeterEnvironment
from applications.mcp.errors import ToolError
from applications.mcp.services.imports.result import Conversion, sensitive_name
from applications.mcp.services.operations.policy import STATIC_PATH


def _sources(draft: dict) -> dict[str, dict]:
    """按导入时的步骤键取出JMX来源，排除其他脚本与后续增补步骤。

    :param draft: 当前草稿
    :return: 来源步骤键与环境线索
    """
    return {k: v for src in draft.get("import_sources", {}).values() for k, v in src.get("jmeter_targets", {}).items()}


async def environment_sources(ctx: Any, project: int, env_name: str | None, result: Conversion) -> dict:
    """把采样器的来源线索与已授权上传应用和初始目标关联。

    :param ctx: 当前导入账号
    :param project: 上传会话的所属应用
    :param env_name: 用户为整份文件指定的执行环境
    :param result: 受限进程返回的转换清单
    :return: 按步骤键索引的环境依据
    """
    evidence = {i["affected_keys"][0]: i for i in result.items if i["code"] == "JMX_ENV_SOURCE"}
    if not evidence and not env_name:
        return {}
    mark = None
    if any(item.get("paso") for item in evidence.values()):
        row = await ctx.api("GET", "/yk/autotest/project/get", params={"project_id": project})
        mark = row["project_mark"].upper()
    sources = {}
    for _, step, _ in step_entries(result.scripts):
        if step["kind"] == "tcp":
            tcp = step["tcp"]
            target = tcp_target(tcp.get("request_url"), tcp.get("request_port"))
        elif step.get("request"):
            target = request_origin({"url": step["request"]["url"]})
        else:
            continue
        if not target:
            continue
        key = step["step_key"]
        item = evidence.get(key, {})
        paso = item.get("paso")
        sources[key] = {
            "project_id": project, "origin": target, "env_name": env_name or item.get("env_name"),
            "env_candidates": [] if env_name else item.get("env_candidates", []),
            "paso_conflict": item.get("paso_ambiguous", False) or (paso is not None and paso != mark),
        }
    return {"jmeter_targets": sources, "jmeter_env_name": env_name} if sources or env_name else {}


def _proposed_name(step: dict) -> str:
    """按首个采样器名称和协议生成跨环境稳定的服务名。

    :param step: 同一服务的首个请求
    :return: 不带自动重名编号的配置名称
    """
    name = re.sub(r"（[0-9]+）$", "", step["name"])
    if sensitive_name(name) or not re.fullmatch(r"[\w .（）()-]{1,120}", name) or re.search(r"(?:\d+\.){3}\d+", name):
        name = "JMeter"
    return f"{name} {step['kind'].upper()}"


def _conflict(draft: dict, group: dict, message: str) -> None:
    """按目标登记无法自动决定的环境问题。

    :param draft: 当前导入草稿
    :param group: 服务地址和关联步骤
    :param message: 需要用户选择的原因
    :return: 无
    """
    problem = issue("ENV_JMETER_CONFLICT", message, *group["affected_keys"])
    problem.update({k: group[k] for k in ("origin", "protocol", "env_name", "project_id")})
    draft["environment_issues"].append(problem)


def socket_address(origin: str) -> tuple[str, int]:
    """生成用于检查HTTP与TCP端口重叠的主机和有效端口。

    :param origin: 已规范化的目标地址
    :return: 主机名和端口
    """
    parts = urlsplit(origin)
    return parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def _plan_group(draft: dict, configs: list[dict], group: dict, steps: list[dict], reason: str) -> None:
    """在已核验的应用和地址内选择唯一配置或登记待建项。

    :param draft: 当前导入草稿
    :param configs: 所属应用可见的APP配置
    :param group: 当前目标的匹配条件
    :param steps: 同一目标的步骤
    :param reason: 来源存在歧义时的原因
    :return: 无
    """
    project, protocol = group["project_id"], group["protocol"]
    target, name = group["origin"], group["env_name"]
    if reason:
        _conflict(draft, group, reason)
        return
    choices = available_configs(configs, protocol, target, name)
    refs = {(s["env_ref"]["env_id"], s["env_ref"]["config_mode"]) for s in steps if s.get("env_ref")}
    if refs and (len(choices) != 1 or refs != {(choices[0]["env_id"], choices[0]["config_mode"])}):
        _conflict(draft, group, "已绑定的环境配置发生变化，请重新核对目标。")
        return
    if len(choices) == 1:
        chosen = choices[0]
        group.update(action="reuse", env_name=chosen["env_name"], config_name=chosen["config_name"])
    elif choices or not name:
        problem = environment_question(project, protocol, target, group["affected_keys"], choices, name)
        if not choices:
            problem["message"] = f"请指定 {target} 的执行环境，可一次为多个待选地址指定环境。"
        draft["environment_issues"].append(problem)
        return
    else:
        group["action"] = "create"
        if any(c["env_name"].casefold() == name.casefold()
               and c["config_name"].casefold() == group["config_name"].casefold() for c in configs):
            _conflict(draft, group, "同一环境的配置名称已被其他地址占用，请指定新的配置名称。")
            return
    duplicate = None
    for existing in draft["jmeter_environments"]:
        if existing["project_id"] != project or existing["env_name"].casefold() != group["env_name"].casefold():
            continue
        if existing["origin"] == target:
            duplicate = existing
            break
        if existing["protocol"] != protocol and socket_address(existing["origin"]) == socket_address(target):
            _conflict(draft, group, "HTTP与TCP使用相同主机和端口，请核对服务用途和配置。")
            return
        if existing["config_name"].casefold() == group["config_name"].casefold():
            _conflict(draft, group, "不同地址的待建配置名称相同，请为此地址指定其他名称。")
            return
    if choices:
        bind_environment(draft, project, steps, chosen)
        group["env_ref"] = steps[0]["env_ref"]
    if duplicate:
        duplicate["affected_keys"].extend(group["affected_keys"])
    else:
        draft["jmeter_environments"].append(group)


def plan_jmeter_environments(draft: dict, groups: dict, configs: dict[int, list[dict]]) -> None:
    """将已识别的JMX目标从常规环境选择中分离并按应用环境和目标汇总。

    :param draft: 当前草稿
    :param groups: 原有环境解析器按请求目标收集的分组
    :param configs: 各应用当前可见的配置
    :return: 无
    """
    sources = _sources(draft)
    overrides = draft.get("jmeter_overrides", {})
    previous = {key: p for p in draft.get("jmeter_environments", []) for key in p["affected_keys"]}
    draft["jmeter_environments"] = []
    # 以实际服务地址为准，分支、循环和重名采样器共用一份计划。
    selected = defaultdict(list)
    for identity, steps in list(groups.items()):
        project, protocol, address, env_id, _, selected_name, _ = identity
        remaining = []
        for step in steps:
            target, env_name = address, selected_name
            key = step["step_key"]
            src = sources.get(key)
            if not src or project != src["project_id"] or step["kind"] != protocol:
                remaining.append(step)
                continue
            if env_id:
                # 已绑定请求的主机会从步骤移除，修订时仍须保留原审阅地址。
                old = previous.get(key)
                if not old or old.get("env_ref") != step["env_ref"] or (target and target != old["origin"]):
                    remaining.append(step)
                    continue
                target = old["origin"]
                env_name = old["env_name"]
            if target != src["origin"]:
                remaining.append(step)
                continue
            override = overrides.get(key, {})
            name = env_name or override.get("env_name") or src["env_name"]
            reason = ""
            if not env_name and not override.get("env_name"):
                if src["paso_conflict"]:
                    reason = "文件中存在多个PASO或与已选应用不一致，请核对当前应用和执行环境。"
                elif src["env_candidates"]:
                    reason = "同一地址对应多个环境，请选择执行环境：" + "、".join(src["env_candidates"])
            selected[project, protocol, target, name.upper() if name else None, reason].append(step)
        if remaining:
            groups[identity] = remaining
        else:
            del groups[identity]
    for (project, protocol, target, name, reason), steps in selected.items():
        keys = [step["step_key"] for step in steps]
        group = {
            "project_id": project, "protocol": protocol, "origin": target, "env_name": name,
            "config_name": overrides.get(keys[0], {}).get("config_name") or _proposed_name(steps[0]),
            "affected_keys": keys,
        }
        _plan_group(draft, configs[project], group, steps, reason)


def revise_environments(draft: dict, selection: JmeterEnvironment) -> None:
    """仅为当前修订中待选或待建的JMX目标补充环境和服务名。

    :param draft: 当前草稿
    :param selection: 用户确认的环境及模型建议的配置名称
    :return: 无
    :raises ToolError: 选择不属于本次导入或没有可更新的目标
    """
    sources = _sources(draft)
    pending = [p for p in draft.get("jmeter_environments", []) if p["action"] == "create"]
    unresolved = [i for i in draft.get("environment_issues", []) if i.get("origin")
                  and all(k in sources and sources[k]["origin"] == i["origin"] for k in i["affected_keys"])]
    targets = {p["origin"] for p in unresolved + pending}
    if (not targets or not (selection.env_name or selection.config_names)
            or (set(selection.origins) | selection.config_names.keys()) - targets):
        raise ToolError("INVALID_ARGUMENT", "修订失败, 请核对当前JMX草稿的待选地址和环境名称")
    changed = False
    for group in unresolved + pending:
        target = group["origin"]
        fields = {}
        if selection.env_name and (target in selection.origins or (not selection.origins and group in unresolved)):
            fields["env_name"] = selection.env_name
        if target in selection.config_names:
            fields["config_name"] = selection.config_names[target]
        if fields:
            for key in group["affected_keys"]:
                draft.setdefault("jmeter_overrides", {}).setdefault(key, {}).update(fields)
            changed = True
    if not changed:
        raise ToolError("INVALID_ARGUMENT", "修订失败, 没有需要补充环境的JMX请求")


def pending_jmeter_fields(draft: dict) -> dict[str, set[str]]:
    """列出待建配置回填前可以延后校验的具体字段。

    :param draft: 导入草稿
    :return: 按步骤键分组的待回填字段诊断
    """
    pending = {key for p in draft.get("jmeter_environments", []) if p["action"] == "create" for key in p["affected_keys"]}
    fields = {}
    for _, step, _ in step_entries(draft["scripts"]):
        key = step["step_key"]
        if key not in pending or step.get("env_ref"):
            continue
        if step["kind"] == "tcp" and step.get("project_id") and step.get("tcp"):
            fields[key] = {"REQUEST_INCOMPLETE"}
        elif step["kind"] == "http" and step.get("request"):
            fields[key] = {"REQUEST_INCOMPLETE"}
            path = urlsplit(step["request"]["url"]).path or "/"
            if STATIC_PATH.fullmatch(path) and "//" not in path and not any(p in (".", "..") for p in path.split("/")):
                fields[key].add("ASSET_REQUIRED")
    return fields
