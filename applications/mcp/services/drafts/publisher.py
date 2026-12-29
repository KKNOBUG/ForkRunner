"""通过平台原生事务发布已确认的脚本草稿。"""

from typing import Any

from tortoise.exceptions import IntegrityError
from tortoise.transactions import in_transaction

from applications.autotest.services.autotest_scope_guard import assert_cases_readable
from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem
from applications.autotest.services.autotest_tool_service import AutoTestToolService
from enums import ResourceTag
from services import get_current_username

from .compiler import binding_name, compile_draft
from .validation import evaluate
from .defaults import apply_defaults, publication_defaults
from .copy import definition_digest
from .rules import digest, step_entries
from applications.mcp.schemas.draft_schema import Save
from .matrix import compile_matrices, save_matrices
from .state import acquire, get_draft, release, upload_history
from applications.mcp.errors import ToolError


async def asset_map(services: Any, draft: dict, scope: Any) -> dict[int, dict]:
    """批量读取本次发布所引用的平台注册HTTP接口。

    :param services: 平台服务
    :param draft: 草稿
    :param scope: 当前操作的数据权限
    :return: 公共接口到原生HTTP根节点的映射
    """
    ids = {s["asset_case_id"] for _, s, _ in step_entries(draft["scripts"]) if s.get("asset_case_id")}
    if not ids:
        return {}
    cases = (
        await services.case_curd.model.filter(id__in=ids, case_type="公共接口", state__not=1)
        .select_for_update()
        .all()
    )
    if {c.id for c in cases} != ids:
        raise ToolError("NOT_FOUND", "未找到已登记的公共接口")
    await assert_cases_readable(scope, ids)
    case_projects = {c.id: c.case_project for c in cases}
    roots = (
        await services.step_curd.model.filter(case_id__in=ids, state__not=1)
        .select_for_update()
        .values(
            "id",
            "case_id",
            "step_type",
            "parent_step_id",
            "request_url",
            "request_method",
            "request_project_id",
            "request_config_mode",
        )
    )
    result = {}
    for root in roots:
        if root["case_id"] in result or root["parent_step_id"] or root["step_type"] != "HTTP请求":
            raise ToolError("VALIDATION_FAILED", "公共接口仅支持唯一的HTTP请求")
        root["case"] = {"case_type": "公共接口", "case_project": case_projects[root["case_id"]]}
        result[root["case_id"]] = root
    if set(result) != ids:
        raise ToolError("VALIDATION_FAILED", "公共接口没有可执行的HTTP请求")
    return result


async def check_environment(
    scope: Any, draft: dict, assets: dict[int, dict], services: Any, tcp_bindings: set[tuple[int, int, str]]
) -> None:
    """批量核验HTTP和TCP请求的应用与环境绑定。

    :param scope: 平台资源范围
    :param draft: 当前草稿
    :param assets: 公共接口
    :param services: 平台资源服务
    :param tcp_bindings: TCP请求使用的应用、环境绑定和配置标识
    :return: 无
    :raises ToolError: 环境不可读或缺少有效的TCP目标
    """
    required = {
        (
            assets[s["asset_case_id"]]["request_project_id"],
            s["env_ref"]["env_id"],
            s["env_ref"]["config_mode"],
        )
        for _, s, _ in step_entries(draft["scripts"])
        if s.get("env_ref") and s.get("asset_case_id")
    }
    bindings = required | tcp_bindings
    if not bindings:
        return
    rows = await services.env_config_curd.model.filter(
        env_bind_id__in={e[1] for e in bindings}, env_type="APP", env_bind__state__not=1, state__not=1
    ).values(
        "project_id", "env_bind_id", "config_mode", "created_user", "env_bind__created_user",
        "env_bind__project_id", "env_bind__env_type", "config_host", "config_port",
    )
    env_scope = await scope.for_tag(ResourceTag.ENV_CONFIG.value)
    await env_scope.load_owners([r["created_user"] for r in rows])
    parent_scope = await scope.for_tag(ResourceTag.ENV.value)
    await parent_scope.load_owners([r["env_bind__created_user"] for r in rows])
    readable = {
        (r["project_id"], r["env_bind_id"], r["config_mode"]): r
        for r in rows
        if env_scope.can_read(r["created_user"]) and parent_scope.can_read(r["env_bind__created_user"])
    }
    if not required <= readable.keys():
        raise ToolError("NOT_FOUND", "未找到可用的公共接口环境绑定")
    if tcp_bindings:
        from applications.mcp.services.jmeter.samplers.tcp import tcp_target

        # TCP没有公共接口快照，须同时核对环境绑定对应的应用、节点类型和实际端口。
        available = {
            key for key, row in readable.items()
            if key in tcp_bindings and row["env_bind__project_id"] == key[0]
            and row["env_bind__env_type"] == "APP" and tcp_target(row["config_host"], row["config_port"])
        }
        if tcp_bindings != available:
            raise ToolError("NOT_FOUND", "未找到可用的TCP请求环境绑定")


async def _restore_publication(draft: dict, services: Any, owner: str, token: str) -> dict | None:
    """锁定首个确定性脚本并核对已提交的原生发布记录。

    :param draft: 当前草稿
    :param services: 平台资源服务
    :param owner: 归属人
    :param token: 发布摘要
    :return: 已提交的回执或尚未提交时的空值
    :raises ToolError: 历史脚本已被移除

    单次调用，仅用于主干解耦，无复用意图
    """
    anchor_code = "MCP" + digest([token, draft["scripts"][0]["script_key"]])[:40].upper()
    anchor = (
        await services.case_curd.model.filter(case_code=anchor_code, owner_user=owner)
        .select_for_update()
        .first()
    )
    committed = (anchor.reserve_2 or {}).get("mcp_publication") if anchor else None
    if committed:
        expected = {r["case_code"] for r in committed["cases"]}
        present = await services.case_curd.model.filter(
            case_code__in=expected, owner_user=owner, state__not=1
        ).values_list("case_code", flat=True)
        if set(present) != expected:
            raise ToolError("REVIEW_STALE", "此前提交的正式脚本已变化")
        if committed.get("jmeter_environments"):
            from applications.mcp.services.jmeter.environment.publication import restore_jmeter_environments

            restore_jmeter_environments(draft, committed["jmeter_environments"])
        return committed
    return None


async def _prepare_resources(draft: dict, ctx: Any, services: Any, scope: Any) -> tuple[dict, list]:
    """在当前事务内应用环境和默认配置并核对资源权限。

    :param draft: 当前草稿
    :param ctx: 平台授权上下文
    :param services: 平台资源服务
    :param scope: 发布数据范围
    :return: 已核实的接口和导入环境
    :raises ToolError: 资源不可见或配置冲突

    单次调用，仅用于主干解耦，无复用意图
    """
    environments = []
    if draft.get("jmeter_environments"):
        from applications.mcp.services.jmeter.environment.publication import apply_jmeter_environments

        # 环境与脚本共享当前事务。收到真实配置标识后才能匹配公共接口并完成校验。
        environments = await apply_jmeter_environments(ctx, services, scope, draft)
        draft["publication_defaults"] = publication_defaults(draft)
        if problems := evaluate(draft):
            raise ToolError("VALIDATION_FAILED", "发布失败, 请核对环境绑定后的脚本配置", problems)
    # 同一配置标识可存在于多个环境，使用三项共同确定执行目标。
    tcp_bindings = {
        (step["project_id"], step["env_ref"]["env_id"], step["env_ref"]["config_mode"])
        for _, step, _ in step_entries(draft["scripts"]) if step["kind"] == "tcp"
    }
    databases = [step for _, step, _ in step_entries(draft["scripts"]) if step["kind"] == "database"]
    if tcp_bindings or databases:
        await ctx.require_route("POST", "/yk/autotest/env/list")
        await ctx.require_route("POST", "/yk/autotest/config/search")
    if databases:
        from applications.mcp.services.jmeter.environment.database import check_databases

        await check_databases(services, scope, databases)
    await apply_defaults(ctx, services, scope, draft)
    tags = {t for s in draft["scripts"] for t in s.get("tag_ids", [])}
    assets = await asset_map(services, draft, scope)
    asset_projects = {
        p for a in assets.values() for p in (a["request_project_id"], a["case"]["case_project"])
    }
    asset_projects.update(key[0] for key in tcp_bindings)
    asset_projects.update(step["project_id"] for step in databases)
    if asset_projects:
        projects = await services.project_curd.model.filter(id__in=asset_projects, state__not=1).values(
            "id", "created_user"
        )
        project_scope = await scope.for_tag(ResourceTag.PROJECT.value)
        await project_scope.load_owners([p["created_user"] for p in projects])
        if {p["id"] for p in projects if project_scope.can_read(p["created_user"])} != asset_projects:
            label = "请求所属应用" if tcp_bindings or databases else "公共接口所属应用"
            raise ToolError("NOT_FOUND", f"未找到可读取的{label}")
    await check_environment(scope, draft, assets, services, tcp_bindings)
    if tags:
        records = await services.tag_curd.get_by_ids(sorted(tags), on_error=True, state__not=1)
        tag_scope = await scope.for_tag(ResourceTag.TAG.value)
        await tag_scope.load_owners([t.created_user for t in records])
        if any(not tag_scope.can_read(t.created_user) for t in records):
            raise ToolError("NOT_FOUND", "未找到可用的脚本标签")
        owners = {t.id: t.tag_project for t in records}
        if any(
            owners.get(t) != (s.get("project_id") or draft["project_id"])
            for s in draft["scripts"]
            for t in s["tag_ids"]
        ):
            raise ToolError("VALIDATION_FAILED", "脚本与所选标签所属应用不一致")
    return assets, environments


async def _create_script(
    services: Any, tree: dict, models: list[AutoTestStepTreeUpdateItem], code: str, owner: str,
) -> tuple[Any, list[dict]]:
    """通过原生写入入口创建用例并保存完整步骤树。

    :param services: 平台资源服务
    :param tree: 已编译的脚本
    :param models: 原生步骤模型
    :param code: 确定性用例编码
    :param owner: 归属人
    :return: 用例对象和正式步骤明细
    :raises ToolError: 应用下存在同名脚本

    单次调用，仅用于主干解耦，无复用意图
    """
    try:
        case = await services.case_curd.create(
            {
                **tree["case"],
                "case_code": code,
                "owner_user": owner,
                "case_version": 1,
                "case_steps": len(tree["numbers"]),
            }
        )
    except IntegrityError as exc:
        conflict = await services.case_curd.get_by_owner(
            case_project=tree["case"]["case_project"],
            case_name=tree["case"]["case_name"],
            case_type="用户脚本",
            owner_user=owner,
        )
        if conflict:
            raise ToolError(
                "NAME_CONFLICT",
                "新增失败, 同一应用下已存在同名脚本",
                {"script_key": tree["script_key"]},
            ) from exc
        raise
    stack = list(models)
    while stack:
        model = stack.pop()
        model.case_id = case.id
        stack.extend(model.children or [])
        for branch in model.branch_items or []:
            stack.extend(branch.branch_children or [])
    result = await services.step_curd.batch_update_or_create_steps(models)
    rows = result["success_detail"]
    await services.step_curd.assert_step_no_unique(case.id)
    return case, rows


async def _save_scripts(
    services: Any, trees: list[dict], matrices: dict, owner: str, token: str, scope: Any,
) -> tuple[list[dict], dict]:
    """批量定位历史用例并按草稿顺序保存脚本和数据矩阵。

    :param services: 平台资源服务
    :param trees: 编译后的脚本树
    :param matrices: 数据场景矩阵
    :param owner: 归属人
    :param token: 发布摘要
    :param scope: 发布数据范围
    :return: 脚本发布明细及按主键索引的用例
    :raises ToolError: 脚本配置无效或旧回执已失效

    单次调用，仅用于主干解耦，无复用意图
    """
    codes = ["MCP" + digest([token, tree["script_key"]])[:40].upper() for tree in trees]
    existing = await services.case_curd.model.filter(case_code__in=codes, owner_user=owner)
    by_code = {case.case_code: case for case in existing}
    previous_steps: dict[int, list[dict]] = {}
    if existing:
        rows = await services.step_curd.model.filter(
            case_id__in=[case.id for case in existing], state__not=1,
        ).values("case_id", "id", "step_no", "step_code")
        for row in rows:
            previous_steps.setdefault(row["case_id"], []).append(row)
    cases, models_by_id = [], {}
    for tree, code in zip(trees, codes):
        models = [AutoTestStepTreeUpdateItem.model_validate(s) for s in tree["steps"]]
        valid, _ = AutoTestToolService.validate_step_tree_structure(models)
        if not valid or AutoTestToolService.validate_executor_fields(models):
            raise ToolError(
                "VALIDATION_FAILED",
                "步骤结构或请求配置未通过原生校验",
                {"script_key": tree["script_key"]},
            )
        case = by_code.get(code)
        if case is None:
            case, rows = await _create_script(services, tree, models, code, owner)
        elif case.state == 1:
            raise ToolError("REVIEW_STALE", "先前发布的脚本已经删除")
        else:
            rows = previous_steps.get(case.id, [])
        by_number = {r["step_no"]: r for r in rows}
        if set(by_number) != set(tree["numbers"].values()):
            raise ToolError("REVIEW_STALE", "先前发布的脚本步骤已经变化")
        mapping = [
            {
                "step_key": key,
                "step_id": by_number[n].get("step_id") or by_number[n]["id"],
                "step_code": by_number[n]["step_code"],
            }
            for key, n in tree["numbers"].items()
        ]
        checksums = await save_matrices(services, case, mapping, matrices, owner)
        models_by_id[case.id] = case
        cases.append(
            {
                "script_key": tree["script_key"],
                "created_user": case.created_user,
                "case_id": case.id,
                "case_code": case.case_code,
                "case_version": case.case_version,
                "step_map": mapping,
                "matrix_digests": checksums,
            }
        )
    # 使用原生批量入口，按提交顺序读取已写入且通过数据范围检查的完整定义。
    groups, _ = await services.step_curd.get_cases_tree(case_ids=list(models_by_id), scope=scope)
    for entry, nodes in zip(cases, groups, strict=True):
        case = models_by_id[entry["case_id"]]
        entry["native_digest"] = definition_digest(nodes if entry["step_map"] else [], case.session_variables)
    return cases, models_by_id


async def _store_publication(
    draft: dict, services: Any, token: str, cases: list[dict], models_by_id: dict, environments: list,
) -> dict:
    """生成原生回执并批量登记脚本的运行依赖。

    :param draft: 当前草稿
    :param services: 平台资源服务
    :param token: 发布摘要
    :param cases: 脚本发布明细
    :param models_by_id: 主键到用例的索引
    :param environments: 导入环境
    :return: 可恢复的正式发布回执

    单次调用，仅用于主干解耦，无复用意图
    """
    result = {
        "draft_id": draft["draft_id"],
        "revision": draft["revision"],
        "publication_id": "pub_" + token[:32],
        "uploads": upload_history(draft),
        **({"operator": draft["operator"]} if "operator" in draft else {}),
        "status": "ready",
        "cases": cases,
        "issues": [],
        "pending_items": [],
    }
    if environments:
        result["jmeter_environments"] = environments
    # 保留原生发布回执，兼容历史脚本的重试和索引重建。
    publication = next(
        value for kind, _, value in publication_index(draft, result) if kind == "publication"
    )
    for entry in publication["cases"]:
        case = models_by_id[entry["case_id"]]
        local_bindings = [
            b
            for b in publication["bindings"]
            if b["from"].get("script_key") == entry["script_key"] == b["to"]["script_key"]
        ]
        guard = {"cases": [entry], "bindings": local_bindings, "publication_id": result["publication_id"]}
        case.reserve_2 = {"mcp_published_case": guard}
    models_by_id[cases[0]["case_id"]].reserve_2["mcp_publication"] = result
    await services.case_curd.model.bulk_update(list(models_by_id.values()), fields=["reserve_2"])
    return result


async def publish_native(draft: dict, ctx: Any, services: Any, scope: Any) -> dict:
    """在单个数据库事务中新增所有用例并回收正式步骤标识。

    :param draft: 当前修订快照
    :param ctx: 平台授权上下文
    :param services: 平台资源服务
    :param scope: 当前发布操作的数据范围
    :return: 原生发布回执
    """
    owner = get_current_username()
    if not owner or not scope.can_write(owner):
        raise ToolError("FORBIDDEN", "当前用户没有新增脚本权限")
    token = digest([ctx.user_id, draft["draft_id"], draft["revision"]])
    async with in_transaction():
        committed = await _restore_publication(draft, services, owner, token)
        if committed:
            return committed
        assets, environments = await _prepare_resources(draft, ctx, services, scope)
        matrices, matrix_issues = compile_matrices(draft)
        if matrix_issues:
            raise ToolError("VALIDATION_FAILED", "场景矩阵无法表达", matrix_issues)
        trees = compile_draft(draft, assets)
        cases, models_by_id = await _save_scripts(services, trees, matrices, owner, token, scope)
        return await _store_publication(draft, services, token, cases, models_by_id, environments)


def publication_index(draft: dict, result: dict) -> list[tuple[str, str, dict]]:
    """关联原生脚本、环境与本次发布的必需依赖。

    :param draft: 已审阅定义
    :param result: 包含正式步骤映射的发布回执
    :return: 待原子提交的索引数据
    """
    bindings = [
        {**b, "variable_name": binding_name(b, draft["scripts"])}
        for b in draft["bindings"]
        if b.get("decision", "selected") == "selected"
    ]
    envs = {s["step_key"]: s["env_ref"] for _, s, _ in step_entries(draft["scripts"]) if s.get("env_ref")}
    cases = [
        {
            **case,
            "steps_execute_config": {
                str(row["step_id"]) + ("_@@0" if envs[row["step_key"]].get("config_type") == "DB" else ""):
                    {"config_type": "APP", **envs[row["step_key"]]}
                for row in case["step_map"]
                if row["step_key"] in envs
            },
        }
        for case in result["cases"]
    ]
    publication = {
        **result,
        "project_id": draft["project_id"],
        "mode": draft["mode"],
        "cases": cases,
        "inputs": draft["inputs"],
        "bindings": bindings,
        "scenarios": draft.get("scenarios", []),
    }
    records = []
    if draft["mode"] == "chain":
        chain_id = "ch_" + digest([draft["draft_id"], draft["revision"]])[:32]
        result["chain_id"] = chain_id
        publication["chain_id"] = chain_id
        records.append(("chain", chain_id, publication))
    records.append(("publication", result["publication_id"], publication))
    for case in cases:
        records.append(("case_publication", str(case["case_id"]), publication))
    return records


async def publish(ctx: Any, data: Save, services: Any, scope: Any) -> dict:
    """消费当前用户确认的发布修订。

    :param ctx: 当前用户上下文
    :param data: 确认请求
    :param services: 平台服务
    :param scope: 数据范围
    :return: 同一修订的唯一回执
    """
    for method, path in (
        ("POST", "/yk/autotest/case/create"),
        ("POST", "/yk/autotest/step/update_or_create_tree"),
        ("GET", "/yk/autotest/step/tree"),
        ("GET", "/yk/autotest/case/get"),
    ):
        await ctx.require_route(method, path)
    draft = await get_draft(ctx, data.draft_id)
    if draft.get("scenarios") and draft["mode"] != "chain":
        await ctx.require_route("POST", "/yk/autotest/data_source/create")
        await ctx.require_route("GET", "/yk/autotest/data_source/get_by_case_step")
    if draft["revision"] != data.expected_revision or draft.get("review_id") != data.review_id:
        raise ToolError("REVIEW_STALE", "预览已失效，请读取当前修订")
    if draft.get("publication"):
        return draft["publication"]
    required = {i["issue_id"] for i in draft["issues"] if i.get("requires_ack")}
    if required != set(data.acknowledged_issue_ids) or draft["state"] != "ready_for_review" or evaluate(draft):
        raise ToolError("CONFIRMATION_REQUIRED", "草稿尚有待解决的问题")
    gate = await acquire(ctx, draft, "publish:" + data.review_id)
    try:
        current = await get_draft(ctx, data.draft_id)
        if current["revision"] != draft["revision"] or current.get("review_id") != data.review_id:
            raise ToolError("REVISION_CONFLICT", "草稿已被其他请求修改")
        if current.get("publication"):
            return current["publication"]
        async with in_transaction():
            result = await publish_native(current, ctx, services, scope)
            records = publication_index(current, result)
            if result.get("jmeter_environments"):
                current["jmeter_environments"] = result["jmeter_environments"]
            current.update(state="published", publication=result)
            if not await ctx.store.commit_publication(current, records):
                raise ToolError("REVISION_CONFLICT", "发布回执与当前修订不符")
        return result
    finally:
        await release(ctx, gate)
