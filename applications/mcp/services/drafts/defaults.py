"""预览并在MCP发布事务内补齐默认标签和公共接口。"""

import asyncio
from collections import defaultdict
from typing import Any

from tortoise.exceptions import IntegrityError

from applications.autotest.schemas.autotest_case_schema import AutoTestCaseUpdate
from applications.autotest.schemas.autotest_step_schema import AutoTestStepCreate
from applications.autotest.schemas.autotest_tag_schema import AutoTestTagCreate
from applications.mcp.services.jmeter.tags import JMETER_TAG_MODE, JMETER_TAG_NAME, jmeter_tag_ids
from core.exceptions import DataAlreadyExistsException, DataBaseStorageException, NoPermissionException
from enums import ResourceTag
from services import DataScope, get_current_username
from .rules import digest, step_entries
from applications.mcp.errors import ToolError
from applications.mcp.services.operations.policy import STATIC_PATH

AI_LABEL = "AI生成"


def full_jmeter_scripts(draft: dict) -> list[dict]:
    """找出按完整计划导入的JMeter来源脚本。

    :param draft: 可含多个来源的草稿
    :return: 完整导入的脚本基线
    """
    # 旧来源快照没有格式字段，只对已登记的导入基线按转换器生成的键识别格式。
    return [
        script for source in draft.get("import_sources", {}).values() if not source.get("enabled_only")
        for script in source["scripts"]
        if source.get("format") == "jmeter" or ("format" not in source and script["script_key"].startswith("jmx_"))
    ]


def publication_defaults(draft: dict) -> dict:
    """列出确认发布时需要补齐的标签和接口。

    :param draft: 草稿快照
    :return: 按脚本和步骤稳定键定位的默认资源
    """
    jmeter_keys = {script["script_key"] for script in full_jmeter_scripts(draft)}
    tags = {
        script["script_key"]: {
            "project_id": script.get("project_id") or draft["project_id"],
            "name": JMETER_TAG_NAME if script["script_key"] in jmeter_keys else AI_LABEL,
        }
        for script in draft["scripts"] if not script.get("tag_ids")
    }
    endpoints = {}
    for script, step, _ in step_entries(draft["scripts"]):
        if step["kind"] != "http" or step.get("asset_case_id") or not step.get("env_ref"):
            continue
        req = step.get("request") or {}
        path = req.get("url", "")
        if not STATIC_PATH.fullmatch(path) or "//" in path or any(p in (".", "..") for p in path.split("/")):
            continue
        project = step.get("project_id") or script.get("project_id") or draft["project_id"]
        endpoints[step["step_key"]] = {
            "project_id": project, "config_mode": step["env_ref"]["config_mode"],
            "method": req["method"], "path": path,
        }
    return {"tags": tags, "public_apis": endpoints}


async def fill_tags(ctx: Any, services: Any, scope: DataScope, draft: dict, tags: dict) -> None:
    """复用可读的默认标签并按项目补齐缺失项。

    :param ctx: 发布者上下文
    :param services: 平台资源服务
    :param scope: 用例数据范围
    :param draft: 发布快照
    :param tags: 缺少标签的脚本
    :return: 无
    """
    # 同一应用的混合草稿可以同时包含JMeter导入脚本和其他脚本。
    targets = {key: (row["project_id"], row["name"]) for key, row in tags.items()}
    jmeter_projects = {project for project, name in targets.values() if name == JMETER_TAG_NAME}
    ai_projects = {project for project, name in targets.values() if name == AI_LABEL}
    tag_scope = await scope.for_tag(ResourceTag.TAG.value)
    ids = {}
    if jmeter_projects:
        existing = await jmeter_tag_ids(jmeter_projects, tag_scope, services)
        ids.update(((project, JMETER_TAG_NAME), tag_id) for project, tag_id in existing.items())
    if ai_projects:
        rows = await services.tag_curd.model.filter(
            tag_project__in=ai_projects, tag_mode=AI_LABEL, tag_name=AI_LABEL, state=0
        ).values_list("tag_project", "id")
        ids.update(((project, AI_LABEL), tag_id) for project, tag_id in rows)
    missing = sorted(set(targets.values()) - ids.keys())
    if missing:
        await ctx.require_route("POST", "/yk/autotest/tag/create")
        if not tag_scope.can_write(get_current_username()):
            raise ToolError("FORBIDDEN", "新增失败, 当前账号没有标签写权限")
        created = await asyncio.gather(*(
            services.tag_curd.create_tag(
                AutoTestTagCreate(
                    tag_project=project, tag_mode=JMETER_TAG_MODE if name == JMETER_TAG_NAME else AI_LABEL,
                    tag_name=name,
                ), scope=tag_scope
            ) for project, name in missing
        ))
        ids.update(zip(missing, (item.id for item in created)))
    for script in draft["scripts"]:
        if script["script_key"] in targets:
            script["tag_ids"] = [ids[targets[script["script_key"]]]]


async def fill_assets(ctx: Any, services: Any, scope: DataScope, draft: dict, endpoints: dict) -> None:
    """按应用、配置、方法和路径复用或批量登记公共接口。

    :param ctx: 发布者上下文
    :param services: 平台资源服务
    :param scope: 用例数据范围
    :param draft: 发布快照
    :param endpoints: 待登记的请求目标
    :return: 无
    """
    # 同一目标只登记一次，公共接口不复制私有脚本的报文、请求头和变量。
    unique = {digest(row): row for row in endpoints.values()}
    projects = {row["project_id"] for row in unique.values()}
    cases = await services.case_curd.model.filter(
        case_project__in=projects, case_type="公共接口", state=0
    ).values_list("id", "case_project")
    project_by_case = dict(cases)
    rows = await services.step_curd.model.filter(case_id__in=list(project_by_case), state=0).values(
        "case_id", "step_type", "parent_step_id", "request_project_id", "request_config_mode",
        "request_method", "request_url"
    )
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["case_id"]].append(row)
    ids = {}
    for case_id, roots in grouped.items():
        root = roots[0]
        if len(roots) != 1 or root["step_type"] != "HTTP请求" or root["parent_step_id"]:
            continue
        if project_by_case[case_id] != root["request_project_id"]:
            continue
        key = digest({
            "project_id": root["request_project_id"], "config_mode": root["request_config_mode"],
            "method": root["request_method"], "path": root["request_url"],
        })
        if key in unique:
            ids[key] = min(case_id, ids.get(key, case_id))
    missing = [key for key in unique if key not in ids]
    if missing:
        await ctx.require_route("POST", "/yk/autotest/step/create")
        names = {
            key: f"{AI_LABEL} {unique[key]['method']} {unique[key]['path'][:200]} {key[:12]}"
            for key in missing
        }
        result = await services.case_curd.batch_update_or_create_cases([
            AutoTestCaseUpdate(
                case_project=unique[key]["project_id"], case_type="公共接口", case_name=names[key],
                case_desc=AI_LABEL, case_steps=1, case_version=1,
            ) for key in missing
        ], scope=scope)
        registered = {row["case_name"]: row["case_id"] for row in result["success_detail"]}
        ids.update((key, registered[names[key]]) for key in missing)
        await services.step_curd.batch_create([
            AutoTestStepCreate(
                case_id=ids[key], step_no=1, step_type="HTTP请求", step_name=names[key],
                request_project_id=unique[key]["project_id"], request_config_mode=unique[key]["config_mode"],
                request_method=unique[key]["method"], request_url=unique[key]["path"], request_args_type="none",
            ).model_dump(exclude_unset=True, mode="json") for key in missing
        ])
    for _, step, _ in step_entries(draft["scripts"]):
        if step["step_key"] in endpoints:
            step["asset_case_id"] = ids[digest(endpoints[step["step_key"]])]


async def apply_defaults(ctx: Any, services: Any, scope: DataScope, draft: dict) -> None:
    """在已确认的发布事务中补齐预览列出的依赖。

    :param ctx: 发布者上下文
    :param services: 平台资源服务
    :param scope: 用例数据范围
    :param draft: 当前草稿
    :return: 无
    :raises ToolError: 权限不足或资源发生冲突
    """
    plan = draft.get("publication_defaults")
    if not plan:
        return
    try:
        if plan["tags"]:
            await fill_tags(ctx, services, scope, draft, plan["tags"])
        if plan["public_apis"]:
            await fill_assets(ctx, services, scope, draft, plan["public_apis"])
    except NoPermissionException as exc:
        raise ToolError("FORBIDDEN", "发布失败, 无权创建或恢复所需资源") from exc
    except (DataAlreadyExistsException, DataBaseStorageException, IntegrityError) as exc:
        raise ToolError("VALIDATION_FAILED", "发布失败, 标签或公共接口存在冲突，请核对后重试") from exc
