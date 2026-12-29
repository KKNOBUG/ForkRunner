"""在已授权原生用例、环境和公共接口上构造固定的执行快照。"""

import asyncio
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from tortoise.expressions import Q, Subquery

from applications.autotest.models.autotest_case_model import AutoTestCaseModel
from applications.autotest.schemas.autotest_step_schema import (
    AutoTestCaseStepTreeLoadResult,
    AutoTestStepTreeUpdateItem,
)
from applications.autotest.services.autotest_case_crud import AutoTestCaseCrud
from applications.autotest.services.autotest_data_source_crud import AutoTestDataSourceCrud
from applications.autotest.services.autotest_dataset_loader import DatasetLoader
from applications.autotest.schemas.autotest_step_schema import step_variables_list_from_storage
from applications.autotest.services.autotest_env_config_crud import AutoTestEnvConfigCrud
from applications.autotest.services.autotest_env_crud import AutoTestEnvCrud
from applications.autotest.services.autotest_scope_guard import load_readable_project
from applications.autotest.services.autotest_step_crud import AutoTestStepCrud
from applications.user.models.user_model import User
from enums import AutoTestReportType, ResourceTag
from services.data_scope import DataScope
from services.dependency import PermissionControl
from applications.mcp.errors import ToolError
from applications.mcp.schemas.execution_schema import CaseOptions, CaseSubmit
from applications.mcp.services.drafts.copy import definition_digest
from .policy import MAX_REQUESTS, check_slots, digest, inspect_tree, origin, reject
from .reference import checked_tree
from .dependencies import RunBindings, dependency_rules
from .parameter_text import adapt_legacy_parameters
from applications.mcp.runtime.execution import ACTIVE_BINDINGS, FROZEN_LOOPS, FROZEN_REFERENCES, FROZEN_SCENES, FrozenReference
from applications.mcp.storage.store import user_store


@dataclass
class CaseSnapshot:
    """本次授权时解析的执行树与原生环境引用。"""

    case: AutoTestCaseModel
    tree: AutoTestCaseStepTreeLoadResult
    options: CaseOptions
    preview: dict
    datasets: dict
    references: dict[int, FrozenReference]
    rules: list
    loops: dict


async def require_route(user: User, method: str, path: str) -> None:
    """使用平台原生路由策略校验实际业务动作。

    :param user: 已鉴权的平台用户
    :param method: 请求方法
    :param path: 业务路由
    :return: 无
    """
    request = Request(
        {
            "type": "http",
            "method": method,
            "path": path if path.startswith("/") else "/yk/autotest/" + path,
            "headers": [],
            "scheme": "http",
            "query_string": b"",
        }
    )
    await PermissionControl.has_permission(request, user)


async def _authorized_tree(
    user: User, case_id: int,
) -> tuple[DataScope, AutoTestCaseModel, AutoTestCaseStepTreeLoadResult]:
    """核对执行路由和应用权限并加载原生步骤树。

    :param user: 当前用户
    :param case_id: 正式用例主键
    :return: 数据范围、用例和已授权的步骤树
    :raises ToolError: 缺少执行权限

    单次调用，仅用于主干解耦，无复用意图
    """
    await asyncio.gather(
        *(
            require_route(user, method, route)
            for method, route in (
                ("GET", "case/get"),
                ("GET", "step/tree"),
                ("GET", "project/get"),
                ("POST", "case/search"),
                ("GET", "env/get"),
                ("POST", "config/query_assign_config_envs"),
                ("POST", "step/execute_or_debugging"),
            )
        )
    )
    scope = await DataScope.from_user(user, ResourceTag.CASE.value)
    case = await AutoTestCaseCrud().get_by_id(case_id, on_error=True, state__not=1)
    await load_readable_project(scope, case.case_project)
    tree = await AutoTestStepCrud().get_case_tree(case_id=case_id, scope=scope)
    return scope, case, tree


async def _target_catalog(
    scope: DataScope, case: AutoTestCaseModel, configs: dict, requests: list[dict], references: dict,
) -> tuple[set, dict[int, AutoTestCaseModel], set[int], dict]:
    """按所属应用和数据权限批量读取可用的配置及接口。

    :param scope: 数据范围
    :param case: 正式用例
    :param configs: 步骤配置
    :param requests: HTTP请求
    :param references: 引用步骤映射
    :return: 登记的接口、公共用例、环境主键和地址配置

    单次调用，仅用于主干解耦，无复用意图
    """
    binds = {cfg.env_id for cfg in configs.values()}
    config_scope = await scope.for_tag(ResourceTag.ENV_CONFIG.value)
    env_scope = await scope.for_tag(ResourceTag.ENV.value)
    filter_config = Q(
        env_bind_id__in=binds,
        project_id=case.case_project,
        env_type="APP",
        state=0,
        config_mode__in={cfg.config_mode for cfg in configs.values()},
    )
    filter_env = Q(id__in=binds, project_id=case.case_project, env_type="APP", state=0)
    visible_config = config_scope.read_q("created_user")
    visible_env = env_scope.read_q("created_user")
    case_crud = AutoTestCaseCrud()
    public_ids = case_crud.model.filter(case_project=case.case_project, case_type="公共接口", state=0).values(
        "id"
    )
    registry_filter = Q(
        case_id__in=Subquery(public_ids),
        request_project_id=case.case_project,
        step_type="HTTP请求",
        state=0,
        request_url__in={s["request_url"] for s in requests},
    )
    (_, rows), (_, envs), (_, entries) = await asyncio.gather(
        AutoTestEnvConfigCrud().select_config(
            filter_config if visible_config is None else filter_config & visible_config,
            1,
            len(binds) * len(configs),
            ["id"],
        ),
        AutoTestEnvCrud().select_envs(
            filter_env if visible_env is None else filter_env & visible_env, 1, len(binds), ["id"]
        ),
        AutoTestStepCrud().select_steps(registry_filter, 1, 10000, ["id"]),
    )
    registered = {(e.request_url, e.request_method, e.request_config_mode) for e in entries}
    assets = {}
    if references:
        public = await case_crud.model.filter(
            id__in={i for i, _ in references.values()},
            case_type="公共接口",
            case_project=case.case_project,
            state=0,
        )
        assets = {asset.id: asset for asset in public}
    allowed_envs = {row.id for row in envs}
    hosts = {(row.env_bind_id, row.config_mode): row for row in rows}
    return registered, assets, allowed_envs, hosts


async def _resolve_targets(
    scope: DataScope, case: AutoTestCaseModel, options: CaseOptions, requests: list[dict], references: dict,
) -> tuple[list[dict], dict[int, AutoTestCaseModel]]:
    """按可见环境和公共接口注册信息固定本次请求地址。

    :param scope: 数据范围
    :param case: 正式用例
    :param options: 运行参数
    :param requests: 待绑定地址的请求步骤
    :param references: 引用步骤映射
    :return: 已解析目标和原生公共接口
    :raises ToolError: 目标未登记或环境配置不匹配

    单次调用，仅用于主干解耦，无复用意图
    """
    configs = options.steps_execute_config
    if set(configs) != {str(step["step_id"]) for step in requests}:
        raise ToolError("INVALID_ARGUMENT", "执行失败, 每个 HTTP 步骤须指定自己的环境绑定")
    registered, assets, allowed_envs, hosts = await _target_catalog(scope, case, configs, requests, references)
    targets = []
    for step in requests:
        cfg = configs[str(step["step_id"])]
        path = step["request_url"]
        if (path, step["request_method"], step["request_config_mode"]) not in registered:
            reject("执行失败, 所选应用的公共接口目录中没有此方法、路径和配置")
        env = hosts.get((cfg.env_id, cfg.config_mode))
        if (
            cfg.config_type != "APP"
            or cfg.config_mode != step["request_config_mode"]
            or cfg.env_id not in allowed_envs
            or env is None
        ):
            raise ToolError("FORBIDDEN", "执行失败, 环境绑定与步骤应用或已授权配置不匹配")
        target = origin(env.config_host, env.config_port)
        targets.append(
            {
                "step_id": step["step_id"],
                "env_id": cfg.env_id,
                "config_mode": cfg.config_mode,
                "method": step["request_method"],
                "origin": target,
                "path": path,
            }
        )
        # 原生执行时会重读环境配置；本次实际目的地址必须固定在已验证的授权快照上。
        step["request_url"] = target + path
        if step["step_id"] in references:
            asset_id, own = references[step["step_id"]]
            if asset_id not in assets:
                reject("执行失败, 公共接口引用不再属于已授权应用")
            check_slots(assets[asset_id].session_variables)
            own["request_url"] = target + path
    return targets, assets


# 用例对象在树内重复携带最近运行状态，不参与定义哈希。
def _strip_case(item: Any) -> Any:
    """移除步骤携带的用例展示信息。

    :param item: 树节点或字段
    :return: 对定义有影响的原生结构
    """
    if isinstance(item, list):
        return [_strip_case(value) for value in item]
    if isinstance(item, dict):
        return {key: _strip_case(value) for key, value in item.items() if key not in {"case", "quote_case"}}
    return item


async def _resolve_datasets(
    user: User, case: AutoTestCaseModel, options: CaseOptions, requests: list[dict], all_datasets: bool,
) -> tuple[list[str], dict]:
    """校验数据场景并按用例和步骤冻结本轮覆盖值。

    :param user: 当前用户
    :param case: 正式用例
    :param options: 运行参数
    :param requests: 请求步骤
    :param all_datasets: 是否使用全部数据场景
    :return: 场景名及选定的数据集
    :raises ToolError: 场景或覆盖字段无效

    单次调用，仅用于主干解耦，无复用意图
    """
    names = options.selected_dataset_names
    datasets = {}
    if names or all_datasets:
        await require_route(user, "GET", "data_source/get_by_case_step")
        matrices = await AutoTestDataSourceCrud().get_by_case_step(case_id=case.id, state__not=1) or []
        available = list(dict.fromkeys(n for row in matrices for n in (row.dataset_names or [])))
        if all_datasets:
            names = available
        if len(names) != len(set(names)) or set(names) - set(available):
            raise ToolError("INVALID_ARGUMENT", "执行失败, 数据场景不存在或重复")
        for row in matrices:
            for name in names:
                if name in (row.dataset or {}):
                    payload = DatasetLoader._acquire_dataset_payload(row.dataset[name])
                    if payload.get("head"):
                        from applications.mcp.services.drafts.scenarios import safe_override

                        original = next((n for n in requests if n["step_code"] == row.step_code), {})
                        allowed = {h["key"].casefold() for h in original.get("request_header") or []}
                        for path, value in payload["head"].items():
                            header = path.removeprefix("$.")
                            if (
                                not path.startswith("$.")
                                or header.casefold() not in allowed
                                or not safe_override({"part": "header", "path": header}, value)
                            ):
                                reject("执行失败, 数据场景只能覆盖已有的固定业务请求头")
                    check_slots(payload)
                    datasets[(case.id, row.step_code, name)] = payload
    return names, datasets


async def snapshot(user: User, case_id: int, options: CaseOptions, all_datasets: bool = False) -> CaseSnapshot:
    """冻结受托用户可执行的HTTP用例与实际目标地址。

    :param user: 已鉴权的平台用户
    :param case_id: 用例ID
    :param options: 运行时配置
    :param all_datasets: 任务是否遍历全部数据场景
    :return: 可供预览及执行的已核对快照
    """
    scope, case, tree = await _authorized_tree(user, case_id)
    roots = [step.model_dump(mode="json", exclude_none=True) for step in tree.root_steps]
    inspection, references = checked_tree(roots, case.case_project)
    loop_inputs = {v.key: v.value for v in step_variables_list_from_storage(case.session_variables)}
    loops = {}
    requests, count = inspect_tree(
        inspection, case.case_project, {**loop_inputs, **options.initial_inputs}, loops
    )
    check_slots(case.session_variables)
    check_slots(options.initial_inputs)
    targets, assets = await _resolve_targets(scope, case, options, requests, references)
    names, datasets = await _resolve_datasets(user, case, options, requests, all_datasets)
    total = count * max(1, len(names))
    if total > MAX_REQUESTS:
        reject("执行失败, 数据场景使请求总数超出功能测试范围")
    dataset_digest = [[code, name, payload] for (_, code, name), payload in sorted(datasets.items())]
    definition = digest(
        [
            case.id,
            case.case_name,
            case.session_variables,
            case.session_transfer,
            _strip_case(roots),
            options.model_dump(mode="json"),
            names,
            dataset_digest,
            [[i, a.session_variables] for i, a in sorted(assets.items())],
        ]
    )
    preview = {
        "case_id": case.id,
        "project_id": case.case_project,
        "definition_hash": definition,
        "native_digest": definition_digest(
            [step.model_dump(mode="json") for step in tree.root_steps], case.session_variables
        ),
        "description": case.case_name,
        "resolved_environments": targets,
        "counts": {"requests_max": total},
        "scene_names": names,
    }
    # 先用原定义计算摘要，旧版已发布脚本的授权和串联映射不受运行时文本转换影响。
    adapt_legacy_parameters(case.session_variables)
    for step in requests:
        adapt_legacy_parameters(
            step.get("request_header"), step.get("request_params"), step.get("request_form_urlencoded")
        )
    frozen_refs = {
        key: FrozenReference(assets[i], [AutoTestStepTreeUpdateItem.model_validate(node)])
        for key, (i, node) in references.items()
    }
    frozen = tree.model_copy(
        update={"root_steps": [AutoTestStepTreeUpdateItem.model_validate(s) for s in roots]}
    )
    publication = (case.reserve_2 or {}).get("mcp_published_case") if isinstance(case.reserve_2, dict) else None
    if not publication and case.case_code.startswith("MCP"):
        publication = await user_store(user.id).get("case_publication", str(case_id))
    rules = dependency_rules(publication or {}, case_id, frozen)
    return CaseSnapshot(case, frozen, options, preview, datasets, frozen_refs, rules, loops)


async def execute_case(
    item: CaseSnapshot,
    report_type: AutoTestReportType,
    batch_code: str,
    task_code: str | None = None,
    round_no: int | None = None,
) -> list[dict]:
    """执行已验证的步骤快照并登记原生报告。

    :param item: 已授权的用例快照
    :param report_type: 原生报告类型
    :param batch_code: 本次调用的批次关联键
    :param task_code: 原生任务代码
    :param round_no: 任务内用例轮次
    :return: 当前用例报告摘要
    """
    reports = []
    inherited = []
    crud = AutoTestStepCrud()
    token = FROZEN_SCENES.set(item.datasets)
    ref_token = FROZEN_REFERENCES.set(item.references)
    loop_token = FROZEN_LOOPS.set(item.loops)
    try:
        for name in item.preview["scene_names"] or [None]:
            guard = ACTIVE_BINDINGS.set(RunBindings(item.rules) if item.rules else None)
            try:
                raw = await crud.execute_single_case(
                    case_id=item.case.id,
                    report_type=report_type,
                    task_code=task_code,
                    batch_code=batch_code,
                    round_no=round_no,
                    preloaded_case=item.case,
                    # 原生数据源会原地改写JSON，前一场景删除的字段不能影响下一场景或任务轮次。
                    preloaded_tree=item.tree.model_copy(deep=True) if name is not None else item.tree,
                    steps_execute_config=item.options.steps_execute_config,
                    initial_variables=[
                        {"key": key, "value": value} for key, value in item.options.initial_inputs.items()
                    ],
                    dataset_name=name,
                    inherited_variables=inherited,
                    update_case_state=False,
                )
            finally:
                ACTIVE_BINDINGS.reset(guard)
            inherited = (
                step_variables_list_from_storage(raw["session_variables"]) if raw["session_transfer"] else []
            )
            reports.append(
                {
                    **{
                        key: raw[key]
                        for key in ("case_id", "report_code", "success", "total_steps", "failed_steps")
                    },
                    "dataset_name": name,
                }
            )
        await crud.finalize_case_execute_state(item.case.id, all(r["success"] for r in reports))
    finally:
        FROZEN_SCENES.reset(token)
        FROZEN_REFERENCES.reset(ref_token)
        FROZEN_LOOPS.reset(loop_token)
    return reports


async def submit_case(body: CaseSubmit, user: User) -> dict:
    """复核并执行单次用例的授权快照。

    :param body: 确认的运行意图
    :param user: 当前用户
    :return: 真实报告回执
    :raises ToolError: 用例定义或执行环境已改变
    """
    item = await snapshot(user, body.case_id, body.options, body.all_datasets)
    if item.preview["definition_hash"] != body.definition_hash:
        raise ToolError("PLAN_STALE", "执行失败, 脚本或环境配置已改变")
    reports = await execute_case(item, AutoTestReportType.ASYNC_EXEC, body.run_id)
    passed = sum(r["success"] for r in reports)
    return {
        "status": "passed" if passed == len(reports) else "partial" if passed else "failed",
        "reports": reports,
        "batch_code": body.run_id,
    }
