"""在MCP发布事务内复核并补齐JMeter执行环境。"""

import traceback
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from applications.autotest.dependencies import AutoTestServices
from applications.autotest.models.autotest_env_config_model import AutoTestEnvConfigModel
from applications.autotest.schemas.autotest_env_config_schema import APPEnvConfigCreate
from applications.mcp.services.jmeter.samplers.tcp import tcp_target
from configure import LOGGER
from core.exceptions import (
    DataAlreadyExistsException, DataBaseStorageException, NoPermissionException, NotFoundException, ParameterException,
)
from enums import ResourceTag
from services import DataScope, get_current_username

from applications.mcp.services.drafts.environment import CREATE_APP_CONFIG
from applications.mcp.services.drafts.targets import bind_environment, canonical_origin, request_origin
from applications.mcp.services.drafts.rules import step_entries
from applications.mcp.errors import ToolError
from .planning import socket_address


def _check_planned_steps(draft: dict) -> None:
    """核对审阅时的环境目标与待发布步骤的关联。

    :param draft: 待发布的导入草稿
    :return: 无
    :raises ToolError: 步骤归属或环境已变化

    单次调用，仅用于主干解耦，无复用意图
    """
    steps = {
        step["step_key"]: (step.get("project_id") or script.get("project_id") or draft["project_id"], step)
        for script, step, _ in step_entries(draft["scripts"])
    }
    # 同一个APP配置没有独立协议列，同一主机端口的TCP与HTTP不能各自重复新增。
    endpoints = {}
    for plan in draft["jmeter_environments"]:
        endpoint = plan["project_id"], plan["env_name"].upper(), socket_address(plan["origin"])
        previous = endpoints.get(endpoint)
        if previous and "create" in (previous["action"], plan["action"]) and (
            "tcp" in (previous["protocol"], plan["protocol"]) or previous["origin"] == plan["origin"]
        ):
            raise ToolError("ENV_CONFIG_CONFLICT", "发布失败, 同一服务地址存在重复的环境创建计划")
        endpoints[endpoint] = plan
        for key in plan["affected_keys"]:
            project, step = steps.pop(key, (None, None))
            if project != plan["project_id"] or step["kind"] != plan["protocol"]:
                raise ToolError("REVIEW_STALE", "发布失败, 环境计划关联的步骤或应用已变化")
            if step["kind"] == "tcp":
                target = tcp_target(step["tcp"].get("request_url"), step["tcp"].get("request_port"))
            else:
                target = request_origin({"url": step["request"]["url"]})
            # 复用步骤已清空来源地址，只能按审阅时的绑定和快照核对。
            if step.get("env_ref") != plan.get("env_ref") or (not target and plan["action"] == "create"):
                raise ToolError("REVIEW_STALE", "发布失败, 步骤选择的环境已变化")
            if target and target != plan["origin"]:
                raise ToolError("REVIEW_STALE", "发布失败, 步骤的目标地址已变化")


async def _load_configs(
    services: AutoTestServices, scope: DataScope, plans: list[dict], config_scope: DataScope,
) -> dict[tuple[int, str], list[AutoTestEnvConfigModel]]:
    """在发布事务中批量读取应用和对应APP环境下的配置。

    :param services: 原生资源服务
    :param scope: 当前账号的数据范围
    :param plans: 已审阅的环境计划
    :param config_scope: 环境配置数据范围
    :return: 应用和环境名称对应的配置列表
    :raises ToolError: 应用或环境不可用
    """
    targets = {(p["project_id"], p["env_name"].upper()) for p in plans}
    projects = {item[0] for item in targets}
    project_query = services.project_curd.model.filter(id__in=projects, state=0).order_by("id")
    if any(plan["action"] == "create" for plan in plans):
        # 首次导入没有可锁的环境绑定，按应用顺序串行处理同目标的并发新增。
        project_query = project_query.select_for_update()
    rows = await project_query.only("id", "created_user")
    project_scope = await scope.for_tag(ResourceTag.PROJECT.value)
    await project_scope.load_owners([row.created_user for row in rows])
    if {row.id for row in rows if project_scope.can_read(row.created_user)} != projects:
        raise ToolError("NOT_FOUND", "发布失败, 所属应用不存在或不可见")

    bindings = await services.env_curd.model.filter(
        project_id__in=projects, env_type="APP", env_enum__env_name__in={item[1] for item in targets},
    ).select_related("env_enum").order_by("id").select_for_update()
    env_scope = await scope.for_tag(ResourceTag.ENV.value)
    await env_scope.load_owners([b.created_user for b in bindings])
    by_id = {}
    for binding in bindings:
        # 环境名可跨应用复用，必须同时核对应用和实际绑定。
        target = binding.project_id, binding.env_enum.env_name.upper()
        if target not in targets:
            continue
        if binding.state or not env_scope.can_read(binding.created_user):
            raise ToolError("NOT_FOUND", "发布失败, 目标环境不可用或不可见")
        by_id[binding.id] = target

    query = services.env_config_curd.model.filter(env_bind_id__in=list(by_id))
    configs = await query.order_by("id").select_for_update().only(
        "env_bind_id", "project_id", "env_type", "config_host", "config_port", "config_name",
        "config_mode", "state", "created_user",
    )
    await config_scope.load_owners([row.created_user for row in configs])
    grouped = defaultdict(list)
    for row in configs:
        grouped[by_id[row.env_bind_id]].append(row)
    return grouped


def _existing_config(plan: dict, configs: list[AutoTestEnvConfigModel], scope: DataScope) -> AutoTestEnvConfigModel | None:
    """按归属和协议核验目标并禁止自动覆盖同名异址或已删除配置。

    :param plan: 已审阅的单组环境计划
    :param configs: 同应用同环境内的配置
    :param scope: 当前账号的环境配置数据范围
    :return: 唯一可复用的配置或空值
    :raises ToolError: 目标已变化或配置存在冲突
    """
    matches = []
    for row in configs:
        if plan["protocol"] == "tcp":
            target = tcp_target(row.config_host, row.config_port)
        else:
            try:
                target = canonical_origin(row.config_host, row.config_port)
            except ToolError:
                # 地址无效的历史记录依然占用名称。
                target = None
        same_name = row.config_name.casefold() == plan["config_name"].casefold()
        if target != plan["origin"] and not same_name:
            continue
        if (row.project_id != plan["project_id"] or row.env_type != "APP"
                or not scope.can_read(row.created_user)):
            raise ToolError("NOT_FOUND", "发布失败, 目标配置不可用或不可见")
        if row.state or target != plan["origin"] or not row.config_mode:
            raise ToolError("ENV_CONFIG_CONFLICT", "发布失败, 环境配置已停用或同名配置指向其他地址")
        matches.append(row)

    if len(matches) > 1:
        raise ToolError("ENV_CONFIG_CONFLICT", "发布失败, 同一目标存在多个环境配置")
    selected = matches[0] if matches else None
    if plan["action"] == "reuse":
        ref = plan["env_ref"]
        if not selected or (selected.env_bind_id, selected.config_mode) != (ref["env_id"], ref["config_mode"]):
            raise ToolError("REVIEW_STALE", "发布失败, 已选择的环境配置发生变化")
    return selected


def _config_input(plan: dict) -> APPEnvConfigCreate:
    """将规范化目标拆成原生APP配置的主机和端口。

    :param plan: 已核对的待创建目标
    :return: 原生配置入参
    """
    target = urlsplit(plan["origin"])
    if plan["protocol"] == "tcp":
        host, port = target.hostname, target.port
    else:
        # IPv6的方括号属于HTTP地址，TCP客户端只接受独立主机。
        host = f"{target.scheme}://{target.netloc.rsplit(':', 1)[0] if target.port else target.netloc}"
        port = target.port or (443 if target.scheme == "https" else 80)
    return APPEnvConfigCreate(
        project_id=plan["project_id"], env_name=plan["env_name"], env_type="APP",
        config_name=plan["config_name"], config_host=host, config_port=str(port),
    )


def restore_jmeter_environments(draft: dict, receipts: list[dict]) -> None:
    """按已提交的环境回执回填请求与执行配置索引。

    :param draft: 待编译或待恢复发布索引的草稿
    :param receipts: 各目标的真实绑定和关联步骤
    :return: 无
    """
    steps = {s["step_key"]: s for _, s, _ in step_entries(draft["scripts"])}
    affected = {key for entry in receipts for key in entry["affected_keys"]}
    draft["environment_matches"] = [
        row for row in draft.get("environment_matches", []) if row["step_key"] not in affected
    ]
    for entry in receipts:
        config = {**entry["env_ref"], "env_name": entry["env_name"], "config_name": entry["config_name"]}
        bind_environment(draft, entry["project_id"], [steps[key] for key in entry["affected_keys"]], config)


async def apply_jmeter_environments(
    ctx: Any, services: AutoTestServices, scope: DataScope, draft: dict,
) -> list[dict]:
    """在调用方的发布事务内复用或创建JMeter导入需要的APP配置。

    :param ctx: 发布账号的平台授权上下文
    :param services: 原生资源服务
    :param scope: 当前账号的数据范围
    :param draft: 已确认的草稿
    :return: 各组的创建或复用动作、配置名称、实际环境引用和步骤键
    :raises ToolError: 环境目标变化、资源冲突或权限不足
    """
    _check_planned_steps(draft)
    await ctx.require_route("POST", "/yk/autotest/env/list")
    await ctx.require_route("POST", "/yk/autotest/config/search")
    plans = draft["jmeter_environments"]
    config_scope = await scope.for_tag(ResourceTag.ENV_CONFIG.value)
    catalog = await _load_configs(services, scope, plans, config_scope)
    selected = [
        _existing_config(plan, catalog[plan["project_id"], plan["env_name"].upper()], config_scope)
        for plan in plans
    ]
    if any(row is None for row in selected):
        await ctx.require_route("POST", CREATE_APP_CONFIG)
        if not config_scope.can_write(get_current_username()):
            raise ToolError("FORBIDDEN", "发布失败, 当前账号没有新增环境配置权限")

    receipts = []
    try:
        # 计划已按目标合并，原生创建入口使用嵌套事务，必须在同一连接按组顺序写入。
        for plan, row in zip(plans, selected):
            action = "reused" if row else "created"
            if not row:
                row = await services.env_config_curd.create_config(_config_input(plan), scope=config_scope)
            receipts.append({
                **plan, "action": action, "config_name": row.config_name,
                "env_ref": {"env_id": row.env_bind_id, "config_type": "APP", "config_mode": row.config_mode},
            })
    except (NoPermissionException, NotFoundException) as exc:
        LOGGER.error("发布JMeter环境配置权限校验异常 draft_id={}\n{}", draft.get("draft_id"), traceback.format_exc())
        raise ToolError("FORBIDDEN", "发布失败, 目标环境不可用或权限不足") from exc
    except (DataAlreadyExistsException, ParameterException) as exc:
        LOGGER.error("发布JMeter环境配置冲突 draft_id={}\n{}", draft.get("draft_id"), traceback.format_exc())
        raise ToolError("ENV_CONFIG_CONFLICT", "发布失败, 请核对环境配置名称和地址") from exc
    except DataBaseStorageException as exc:
        LOGGER.error("发布JMeter环境配置存储异常 draft_id={}\n{}", draft.get("draft_id"), traceback.format_exc())
        raise ToolError("VALIDATION_FAILED", "暂时无法新增环境配置，请稍后重试") from exc
    restore_jmeter_environments(draft, receipts)
    return receipts
