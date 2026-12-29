"""为导入与自然语言建稿的数据库步骤匹配可见的已有配置。"""

import asyncio
from collections import defaultdict
from typing import Any

import orjson

from applications.mcp.runtime.jdbc_mapping import PREFIX, read_mapping
from applications.mcp.services.jmeter.samplers.jdbc import bind_select, target_id
from enums import ResourceTag
from applications.mcp.services.drafts.rules import issue, step_entries
from applications.mcp.schemas.draft_schema import EnvironmentChoice, EnvironmentNames
from applications.mcp.errors import ToolError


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
                "config_mode": row["config_mode"], "database_type": row["database_type"],
            })
    return result


def database_choices(configs: dict, project: int, target: str | None, name: str | None,
                     config_name: str | None) -> list[tuple[str, dict]]:
    """按应用和已指定的条件筛选可见配置。

    :param configs: 可见配置索引
    :param project: 所属应用
    :param target: 已知的数据库目标摘要
    :param name: 环境名
    :param config_name: 配置名
    :return: 目标摘要与配置摘要列表
    """
    return [(key, row) for (owner, key), rows in configs.items()
            if owner == project and (not target or key == target)
            for row in rows if (not name or row["env_name"].casefold() == name.casefold())
            and (not config_name or row["config_name"].casefold() == config_name.casefold())]


def database_operation(step: dict) -> dict:
    """取得草稿已绑定的原生数据库操作。

    :param step: 已解析的数据库步骤
    :return: 自然语言查询或导入查询的操作配置
    """
    if step.get("database"):
        return step.get("database_operation", {})
    return step["jmeter"]["database_operates"][0]


def bind_database(draft: dict, steps: list[dict], target: str, config: dict) -> None:
    """写入平台数据库操作和环境引用。

    :param draft: 当前草稿
    :param steps: 同一目标的查询步骤
    :param target: 数据库目标摘要
    :param config: 已核验的唯一配置
    :return: 无
    :raises ToolError: 查询不适用所选数据库类型
    """
    for step in steps:
        if query := step.get("database"):
            dialect = "mysql" if config["database_type"] == "tdsql" else config["database_type"]
            # 普通查询已在入参层校验，Oracle使用不同的引号和参数规则。
            if dialect == "oracle":
                try:
                    bind_select(query["sql"], dialect)
                except ValueError:
                    raise ToolError("INVALID_ARGUMENT", "匹配失败, 查询语句与数据库类型不符") from None
            step["database_operation"] = {
                "name": step["name"][:128], "project_id": step["project_id"], "expr": query["sql"],
                "variable_name": "mcpDb_" + step["step_key"],
                "desc": PREFIX + orjson.dumps([dialect, target, query["columns"], []]).decode(),
            }
        operation = database_operation(step)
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
        step["project_id"] = step.get("project_id") or script.get("project_id") or draft["project_id"]
        operation = database_operation(step)
        target = read_mapping(operation["desc"])[1] if operation else None
        config_name = (step.get("database") or {}).get("config_name")
        name = step.get("env_name") or names.get(script["script_key"]) or draft.get("env_name")
        ref = step.get("env_ref") or {}
        groups[step["project_id"], target, name, config_name, ref.get("env_id"), ref.get("config_mode")].append(step)
    if not groups:
        return
    configs = await visible_databases(ctx, {k[0] for k in groups})
    for (project, target, name, config_name, env_id, mode), steps in groups.items():
        candidates = database_choices(configs, project, target, name, config_name)
        choices = [row for _, row in candidates]
        matches = [(key, c) for key, c in candidates if not env_id or (c["env_id"], c["config_mode"]) == (env_id, mode)]
        if len(matches) == 1:
            bind_database(draft, steps, *matches[0])
            continue
        for step in steps:
            if not step.get("database"):
                step.pop("env_ref", None)
            operation = database_operation(step)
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
    operation = database_operation(steps[0])
    target = read_mapping(operation["desc"])[1] if operation else None
    config_name = (steps[0].get("database") or {}).get("config_name")
    configs = await visible_databases(ctx, {project})
    candidates = database_choices(configs, project, target, question.get("env_name"), config_name)
    matches = [(key, c) for key, c in candidates
               if (c["env_id"], c["config_mode"]) == (answer.env_id, answer.config_mode)]
    if len(matches) != 1:
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 请核对数据库配置和可见范围")
    bind_database(draft, steps, *matches[0])
    draft["environment_issues"].remove(question)


async def check_databases(services: Any, scope: Any, steps: list[dict]) -> None:
    """在发布事务中核对数据库目标和两级读取权限。

    :param services: 平台服务集合
    :param scope: 数据权限上下文
    :param steps: 已绑定的查询步骤
    :return: 无
    :raises ToolError: 绑定不可见或目标已变化
    """
    operations = [database_operation(s) for s in steps]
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
