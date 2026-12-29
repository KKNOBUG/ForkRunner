"""按草稿中的接口地址匹配应用环境并处理用户确认。"""

from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from applications.mcp.errors import ToolError
from applications.mcp.schemas.draft_schema import EnvironmentChoice, EnvironmentNames
from applications.mcp.services.jmeter.samplers.tcp import tcp_target
from .rules import step_entries
from .targets import (
    available_configs, bind_environment, canonical_origin, environment_question, request_origin,
    visible_configs,
)


CREATE_APP_CONFIG = "/yk/autotest/config/app/create"


async def resolve_environments(ctx: Any, draft: dict) -> None:
    """按应用和接口地址批量匹配草稿中未绑定的请求。

    :param ctx: 原用户的平台上下文
    :param draft: 需要更新的草稿
    :return: 无
    """
    groups = defaultdict(list)
    draft["environment_matches"] = []
    draft["environment_issues"] = []
    from applications.mcp.services.jmeter.environment.database import resolve_databases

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
        from applications.mcp.services.jmeter.environment.planning import plan_jmeter_environments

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
        from applications.mcp.services.jmeter.environment.database import answer_database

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
