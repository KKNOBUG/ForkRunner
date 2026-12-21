"""仅为JMX导入的数据库步骤匹配可见的已有配置。"""

import asyncio
from collections import defaultdict
from typing import Any

from applications.mcp.services.autotest_jmeter_jdbc import read_mapping, target_id
from enums import ResourceTag
from .draft_rules import issue, step_entries
from .draft_schema import EnvironmentChoice, EnvironmentNames
from .errors import ToolError


def config_target(row: dict) -> str | None:
    """根据平台数据库配置计算目标摘要。

    :param row: 配置记录
    :return: 完整目标摘要或空值
    """
    dialect = row.get("database_type")
    if dialect == "tdsql":
        dialect = "mysql"
    if dialect not in {"mysql", "oracle"} or not all(row.get(k) for k in ("config_host", "config_port", "database_name")):
        return None
    return target_id(dialect, row["config_host"].strip(), str(row["config_port"]).strip(), row["database_name"].strip())


async def visible_databases(ctx: Any, projects: set[int]) -> dict[tuple, list[dict]]:
    """批量查询当前账号可见的数据库和环境交集。

    :param ctx: 导入账号上下文
    :param projects: 所属应用集合
    :return: 按应用和目标摘要索引的配置摘要
    """
    environments, *pages = await asyncio.gather(
        ctx.api("POST", "/yk/autotest/env/list", json={"project_id": sorted(projects)}),
        *(ctx.api("POST", "/yk/autotest/config/search", json={
            "project_id": project, "env_type": "DB", "state": 0, "page_size": 99999,
        }) for project in projects),
    )
    names = {(p, row["env_id"]): row["env_name"] for p in projects
             for row in environments.get(str(p), {}).get("DB", [])}
    result = defaultdict(list)
    for page in pages:
        for row in page:
            project = row["project_id"]
            name = names.get((project, row["env_id"]))
            if not name or row["env_type"] != "DB" or not row.get("config_mode") or not (target := config_target(row)):
                continue
            result[project, target].append({
                "env_id": row["env_id"], "env_name": name, "config_name": row["config_name"],
                "project_name": row.get("project_name", ""), "config_id": row["config_id"],
                "config_mode": row["config_mode"],
            })
    return result


def bind_database(draft: dict, steps: list[dict], config: dict) -> None:
    """写入平台数据库操作和环境引用。

    :param draft: 当前草稿
    :param steps: 同一目标的查询步骤
    :param config: 已核验的唯一配置
    :return: 无
    """
    for step in steps:
        operation = step["jmeter"]["database_operates"][0]
        operation.update({k: config[k] for k in ("config_id", "config_mode", "project_name")})
        step["env_ref"] = dict(env_id=config["env_id"], config_type="DB", config_mode=config["config_mode"])
        draft["environment_matches"].append({
            "step_key": step["step_key"], "project_id": step["project_id"], "env_ref": step["env_ref"],
            "env_name": config["env_name"], "config_name": config["config_name"],
        })


async def resolve_databases(ctx: Any, draft: dict) -> None:
    """对同目标查询一次性匹配环境，歧义和缺失均阻断发布。

    :param ctx: 导入账号上下文
    :param draft: 当前草稿
    :return: 无
    """
    groups = defaultdict(list)
    names = {s["script_key"]: src.get("jmeter_env_name") for src in draft.get("import_sources", {}).values()
             for s in src.get("scripts", [])}
    for script, step, _ in step_entries(draft["scripts"]):
        if step["kind"] != "database":
            continue
        operation = step["jmeter"]["database_operates"][0]
        target = read_mapping(operation["desc"])[1]
        name = names.get(script["script_key"]) or draft.get("env_name")
        ref = step.get("env_ref") or {}
        groups[step["project_id"], target, name, ref.get("env_id"), ref.get("config_mode")].append(step)
    if not groups:
        return
    configs = await visible_databases(ctx, {k[0] for k in groups})
    for (project, target, name, env_id, mode), steps in groups.items():
        choices = [c for c in configs[project, target] if not name or c["env_name"].casefold() == name.casefold()]
        matches = [c for c in choices if not env_id or (c["env_id"], c["config_mode"]) == (env_id, mode)]
        if len(matches) == 1:
            bind_database(draft, steps, matches[0])
            continue
        for step in steps:
            step.pop("env_ref", None)
            operation = step["jmeter"]["database_operates"][0]
            operation.pop("config_id", None)
            operation.update(config_mode="", project_name="")
        code = "ENV_DB_SELECTION_REQUIRED" if choices else "ENV_DB_REQUIRED"
        prompt = "请选择目标一致的已有数据库配置" if choices else "未匹配到可见的数据库配置，请在所属应用维护同一目标的DB环境后重新匹配"
        problem = issue(code, prompt, *(s["step_key"] for s in steps))
        problem.update(project_id=project, protocol="database", env_name=name, can_create=False,
                       choices=choices, allow_text=False)
        draft["environment_issues"].append(problem)


async def answer_database(ctx: Any, draft: dict, question: dict, answer: EnvironmentChoice | EnvironmentNames) -> None:
    """按最新可见范围验证用户指定的候选。

    :param ctx: 导入账号上下文
    :param draft: 当前草稿
    :param question: 待回答问题
    :param answer: 配置选择
    :return: 无
    :raises ToolError: 选择已失效或无法唯一确定
    """
    if not isinstance(answer, EnvironmentChoice):
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 请选择已有数据库配置")
    project = question["project_id"]
    keys = set(question["affected_keys"])
    steps = [s for _, s, _ in step_entries(draft["scripts"]) if s["step_key"] in keys]
    target = read_mapping(steps[0]["jmeter"]["database_operates"][0]["desc"])[1]
    configs = await visible_databases(ctx, {project})
    name = question.get("env_name")
    matches = [c for c in configs[project, target] if (c["env_id"], c["config_mode"]) == (answer.env_id, answer.config_mode)
               and (not name or c["env_name"].casefold() == name.casefold())]
    if len(matches) != 1:
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 请核对数据库配置和可见范围")
    bind_database(draft, steps, matches[0])
    draft["environment_issues"].remove(question)


async def check_databases(services: Any, scope: Any, steps: list[dict]) -> None:
    """在发布事务中核对数据库目标和两级读取权限。

    :param services: 平台服务集合
    :param scope: 数据权限上下文
    :param steps: 已绑定的查询步骤
    :return: 无
    :raises ToolError: 绑定不可见或目标已变化
    """
    operations = [s["jmeter"]["database_operates"][0] for s in steps]
    rows = await services.env_config_curd.model.filter(
        id__in={op["config_id"] for op in operations}, env_type="DB", env_bind__env_type="DB",
        state=0, env_bind__state=0,
    ).values("id", "project_id", "env_bind_id", "env_bind__project_id", "config_mode", "created_user",
             "env_bind__created_user", "config_host", "config_port", "database_name", "database_type")
    configs = await scope.for_tag(ResourceTag.ENV_CONFIG.value)
    parents = await scope.for_tag(ResourceTag.ENV.value)
    await configs.load_owners([r["created_user"] for r in rows])
    await parents.load_owners([r["env_bind__created_user"] for r in rows])
    readable = {(r["id"], r["project_id"], r["env_bind_id"], r["config_mode"], config_target(r)) for r in rows
                if r["project_id"] == r["env_bind__project_id"] and configs.can_read(r["created_user"])
                and parents.can_read(r["env_bind__created_user"])}
    for step, op in zip(steps, operations):
        ref = step["env_ref"]
        key = (op["config_id"], op["project_id"], ref["env_id"], op["config_mode"], read_mapping(op["desc"])[1])
        if key not in readable or step["project_id"] != op["project_id"] or ref["config_mode"] != op["config_mode"]:
            raise ToolError("NOT_FOUND", "未找到目标一致的可用数据库环境绑定")
