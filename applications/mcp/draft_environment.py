"""按草稿中的接口地址匹配应用环境并处理用户确认。"""

import asyncio
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from applications.mcp.services.autotest_jmeter_tcp import tcp_target

from .draft_rules import issue, step_entries
from .draft_schema import EnvironmentChoice, EnvironmentNames
from .errors import ToolError
from .operation_policy import origin

CREATE_APP_CONFIG = "/yk/autotest/config/app/create"


def canonical_origin(host: str, port: str | None = None) -> str:
    """将固定HTTP服务地址统一为协议和带非默认端口的主机。

    :param host: 主机或服务地址
    :param port: 平台单独保存的端口
    :return: 用于精确匹配的服务地址
    :raises ToolError: 主机或端口无效
    """
    parts = urlsplit(origin(host, port))
    if parts.port == 0 or parts.netloc.endswith(":"):
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 服务端口无效")
    hostname = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    default = 443 if parts.scheme == "https" else 80
    suffix = f":{parts.port}" if parts.port and parts.port != default else ""
    return f"{parts.scheme}://{hostname}{suffix}"


def request_origin(request: dict) -> str:
    """分离请求中的服务地址和查询参数并保留待确认的目标。

    :param request: 草稿HTTP请求
    :return: 服务地址或代表相对路径的空字符串
    :raises ToolError: 地址无效或查询参数无法无损转换
    """
    url = request["url"]
    try:
        parts = urlsplit(url)
        if "#" in url or "\\" in url or any(c.isspace() for c in url) or parts.path.startswith("//"):
            raise ValueError
        if parts.scheme:
            target = canonical_origin(f"{parts.scheme}://{parts.netloc}")
        elif url.startswith("/") and not url.startswith("//"):
            target = ""
        else:
            raise ValueError
    except (ValueError, ToolError) as exc:
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 请提供不含凭据和片段的HTTP地址或相对路径") from exc
    if parts.query:
        query = request.setdefault("query", {})
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key in query:
                raise ToolError("INVALID_ARGUMENT", "匹配失败, 请先合并重复的查询参数")
            query[key] = value
    request["url"] = target + (parts.path or "/")
    return target


async def visible_configs(ctx: Any, projects: set[int]) -> dict[int, list[dict]]:
    """按应用批量读取当前用户同时可见的环境和APP配置。

    :param ctx: 平台或后台导入上下文
    :param projects: 需要匹配的应用集合
    :return: 按应用分组的配置摘要
    """
    environments, *pages = await asyncio.gather(
        ctx.api("POST", "/yk/autotest/env/list", json={"project_id": sorted(projects)}),
        *(
            ctx.api(
                "POST",
                "/yk/autotest/config/search",
                json={"project_id": project, "env_type": "APP", "state": 0, "page_size": 99999},
            )
            for project in projects
        ),
    )
    names = {
        (project, env["env_id"]): env["env_name"]
        for project in projects
        for env in environments.get(str(project), {}).get("APP", [])
    }
    configs = defaultdict(list)
    for page in pages:
        for row in page:
            project = row["project_id"]
            name = names.get((project, row["env_id"]))
            if not name or row["env_type"] != "APP" or not row.get("config_mode"):
                continue
            try:
                target = canonical_origin(row["config_host"], row.get("config_port"))
            except ToolError:
                # 非固定主机不能用于自动绑定，同名检查仍需保留这条记录。
                target = None
            configs[project].append({
                "env_id": row["env_id"], "env_name": name, "config_mode": row["config_mode"],
                "config_name": row["config_name"], "origin": target,
                "tcp_target": tcp_target(row["config_host"], row.get("config_port")),
            })
    return configs


def available_configs(configs: list[dict], protocol: str, target: str, env_name: str | None = None) -> list[dict]:
    """筛选与请求协议和原服务地址兼容的已有配置。

    :param configs: 应用内可见的配置
    :param protocol: 请求协议
    :param target: 固定服务地址或空字符串
    :param env_name: 用户指定的执行环境名
    :return: 可供用户选择的配置
    """
    field = "tcp_target" if protocol == "tcp" else "origin"
    return [
        row for row in configs if row[field] and (not target or row[field] == target)
        and (not env_name or row["env_name"].casefold() == env_name.casefold())
    ]


def environment_question(
    project: int, protocol: str, target: str, keys: list[str], choices: list[dict], env_name: str | None = None
) -> dict:
    """为同一应用和地址生成一条可回复的环境问题。

    :param project: 应用标识
    :param protocol: 请求协议
    :param target: 接口服务地址
    :param keys: 关联步骤
    :param choices: 可选配置摘要
    :param env_name: 已指定的执行环境名称
    :return: 阻止发布的环境诊断
    """
    prefix = f"应用 {project} 的 {target or protocol.upper() + ' 请求'}"
    if env_name:
        prefix += f"（执行环境 {env_name}）"
    if choices:
        code = "ENV_SELECTION_REQUIRED"
        prompt = f"{prefix} 使用哪个已有环境和配置？请从候选中选择。"
    elif target and env_name:
        code = "ENV_CONFIG_NAME_REQUIRED"
        prompt = f"{prefix} 没有匹配的 APP 配置。新配置叫什么名称？确认后将复用或创建该环境绑定并新增配置。"
    elif target:
        code = "ENV_REQUIRED"
        prompt = f"{prefix} 未匹配到可用配置。请提供执行环境名和新配置名称，确认后可创建。"
    else:
        code = "ENV_REQUIRED"
        prompt = f"{prefix} 未匹配到可用配置。请选择已有配置，或先补充完整的服务地址和端口。"
    problem = issue(code, prompt, *keys)
    options = [
        {k: row[k] for k in ("env_id", "env_name", "config_mode", "config_name")}
        | {"origin": row["tcp_target" if protocol == "tcp" else "origin"]} for row in choices
    ]
    problem.update(choices=options, allow_text=True, project_id=project, origin=target, protocol=protocol)
    problem["can_create"] = bool(target and not choices)
    if env_name:
        problem["env_name"] = env_name
    return problem


def bind_environment(draft: dict, project: int, steps: list[dict], config: dict) -> None:
    """将匹配的环境写入步骤并使用原生接口所需的相对路径。

    :param draft: 当前草稿
    :param project: 目标应用
    :param steps: 同组请求
    :param config: 用户选择的已有配置
    :return: 无
    """
    ref = {"env_id": config["env_id"], "config_type": "APP", "config_mode": config["config_mode"]}
    for step in steps:
        step["env_ref"] = ref
        if step["kind"] == "tcp":
            step["tcp"].pop("request_url", None)
            step["tcp"].pop("request_port", None)
        elif step["kind"] == "http":
            step["request"]["url"] = urlsplit(step["request"]["url"]).path or "/"
        draft["environment_matches"].append({
            "step_key": step["step_key"], "project_id": project, "env_ref": ref,
            "env_name": config["env_name"], "config_name": config["config_name"],
        })


async def resolve_environments(ctx: Any, draft: dict) -> None:
    """按应用和接口地址批量匹配草稿中未绑定的请求。

    :param ctx: 原用户的平台上下文
    :param draft: 需要更新的草稿
    :return: 无
    """
    groups = defaultdict(list)
    draft["environment_matches"] = []
    draft["environment_issues"] = []
    from .jmeter_database import resolve_databases

    await resolve_databases(ctx, draft)
    for script, step, _ in step_entries(draft["scripts"]):
        protocol = step["kind"]
        if protocol not in {"http", "tcp", "public_api_ref"}:
            continue
        request = step.get("tcp" if protocol == "tcp" else "request")
        if not request and protocol != "public_api_ref":
            continue
        project = step.get("project_id") or script.get("project_id") or draft["project_id"]
        if protocol == "tcp":
            step["project_id"] = project
            target = tcp_target(request.get("request_url"), request.get("request_port"))
        elif protocol == "public_api_ref":
            target = ""
            protocol = "http"
        else:
            target = request_origin(request)
        ref = step.get("env_ref") or {}
        # 相对路径不能推断同源，已指定的配置也需校验权限、所属应用和地址。
        env_name = step.get("env_name") or draft.get("env_name")
        group = (project, protocol, target, ref.get("env_id"), ref.get("config_mode"),
                 env_name.upper() if env_name else None, "" if target else step["step_key"])
        groups[group].append(step)
    if not groups:
        draft.pop("jmeter_environments", None)
        return
    configs = await visible_configs(ctx, {key[0] for key in groups})
    if "jmeter_environments" in draft or any(src.get("jmeter_targets") for src in draft.get("import_sources", {}).values()):
        from .jmeter_environment import plan_jmeter_environments

        plan_jmeter_environments(draft, groups, configs)
    for (project, protocol, target, env_id, mode, env_name, _), steps in groups.items():
        choices = available_configs(configs[project], protocol, target, env_name)
        matches = choices if env_name and not env_id else [
            row for row in choices if row["env_id"] == env_id and row["config_mode"] == mode
        ]
        if len(matches) == 1:
            bind_environment(draft, project, steps, matches[0])
            continue
        for step in steps:
            step.pop("env_ref", None)
        keys = [step["step_key"] for step in steps]
        draft["environment_issues"].append(environment_question(project, protocol, target, keys, choices, env_name))


async def create_environment_config(
    ctx: Any, question: dict, answer: EnvironmentNames, configs: list[dict]
) -> list[dict]:
    """按草稿中的固定目标创建APP配置并回读当前账号可用的绑定。

    :param ctx: 用户平台上下文
    :param question: 包含原始服务地址和应用的草稿问题
    :param answer: 用户确认的环境和配置名称
    :param configs: 该应用当前可见的配置
    :return: 重新核验应用、环境、协议和地址后的可用配置
    :raises ToolError: 地址缺失、同名冲突或平台拒绝创建
    """
    project, target = question["project_id"], question["origin"]
    protocol = question.get("protocol", "http")
    if not target or not answer.config_name:
        raise ToolError("INVALID_ARGUMENT", "新增失败, 请提供完整请求地址并确认配置名称")
    if any(c["env_name"].casefold() == answer.env_name.casefold()
           and c["config_name"].casefold() == answer.config_name.casefold() for c in configs):
        raise ToolError("ENV_CONFIG_CONFLICT", "新增失败, 同名配置已指向其他地址，请更换配置名称")
    parts = urlsplit(target)
    host = parts.hostname
    if protocol == "http":
        host = f"{parts.scheme}://{parts.netloc.rsplit(':', 1)[0] if parts.port else parts.netloc}"
    payload = {
        "project_id": project, "env_name": answer.env_name.upper(), "env_type": "APP",
        "config_name": answer.config_name, "config_host": host,
        "config_port": str(parts.port or (443 if parts.scheme == "https" else 80)),
    }
    await ctx.require_route("POST", CREATE_APP_CONFIG)
    # 原生配置入口负责复用环境字典、创建绑定、校验归属和分配配置标识。
    try:
        await ctx.api("POST", CREATE_APP_CONFIG, json=payload)
    except ToolError as exc:
        if exc.code != "VALIDATION_FAILED":
            raise
        # 并发创建可能已由另一个草稿完成，只接受回读后地址完全一致的配置。
        current = (await visible_configs(ctx, {project}))[project]
        matched = available_configs(current, protocol, target, answer.env_name)
        if len(matched) != 1:
            raise ToolError("ENV_CONFIG_CONFLICT", "新增失败, 请核对配置名称、地址和环境绑定权限") from exc
        return matched
    current = (await visible_configs(ctx, {project}))[project]
    return available_configs(current, protocol, target, answer.env_name)


async def answer_environment(ctx: Any, draft: dict, answer: EnvironmentNames | EnvironmentChoice) -> None:
    """按最新配置核对用户选择或确认创建并绑定环境。

    :param ctx: 用户平台上下文
    :param draft: 已锁定修订的草稿副本
    :param answer: 用户选择的配置或新增确认
    :return: 无
    :raises ToolError: 问题失效、目标不符或配置无法唯一确定
    """
    questions = draft.get("environment_issues", [])
    question = next((q for q in questions if q["issue_id"] == answer.question_id), None)
    if not question:
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 请核对当前修订的环境问题")
    if question.get("protocol") == "database":
        from .jmeter_database import answer_database

        return await answer_database(ctx, draft, question, answer)
    if question["code"] == "ENV_JMETER_CONFLICT":
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 请先核对应用和地址，再用jmeter_environment修订环境计划")
    project, target = question["project_id"], question["origin"]
    protocol = question.get("protocol", "http")
    env_name = question.get("env_name")
    configs = (await visible_configs(ctx, {project}))[project]
    keys = question["affected_keys"]
    if isinstance(answer, EnvironmentChoice):
        choices = available_configs(configs, protocol, target, env_name)
        matches = [
            c for c in choices if c["env_id"] == answer.env_id and c["config_mode"] == answer.config_mode
        ]
    else:
        if env_name and env_name.casefold() != answer.env_name.casefold():
            raise ToolError("INVALID_ARGUMENT", "匹配失败, 环境名称与草稿指定的执行环境不一致")
        if answer.origin:
            supplied = answer.origin if protocol == "tcp" else canonical_origin(answer.origin)
            if target and supplied != target:
                raise ToolError("INVALID_ARGUMENT", "匹配失败, 确认地址与原始请求不一致")
            target = supplied
        choices = available_configs(configs, protocol, target, answer.env_name)
        matches = choices
        if answer.config_name and not (answer.confirm_create and target and len(choices) == 1):
            matches = [c for c in choices if c["config_name"].casefold() == answer.config_name.casefold()]
        if not choices and answer.confirm_create:
            matches = await create_environment_config(ctx, question, answer, configs)
        elif not choices and not answer.config_name and question["origin"]:
            # 先回答环境名时将待确认的配置名留在草稿，不要求用户重新提交接口。
            questions[questions.index(question)] = environment_question(
                project, protocol, target, keys, [], answer.env_name.upper()
            )
            return
    if len(matches) != 1:
        refreshed = environment_question(project, protocol, target, keys, choices, env_name)
        raise ToolError(refreshed["code"], "匹配失败, 请选择唯一可用的环境和配置", {
            "question_id": answer.question_id, "choices": refreshed["choices"], "prompt": refreshed["message"],
        })
    steps = [step for _, step, _ in step_entries(draft["scripts"]) if step["step_key"] in keys]
    questions.remove(question)
    bind_environment(draft, project, steps, matches[0])
