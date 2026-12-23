# -*- coding: utf-8 -*-
import asyncio
import datetime
import traceback
import uuid
from collections import defaultdict
from dataclasses import dataclass
from typing import Optional, List, Dict, Any, Set, Tuple, Awaitable, Callable

from tortoise.exceptions import IntegrityError, FieldError
from tortoise.expressions import Q
from tortoise.transactions import in_transaction

from applications.autotest.models.autotest_case_model import AutoTestCaseModel
from applications.autotest.models.autotest_data_source_model import AutoTestDataSourceModel
from applications.autotest.models.autotest_env_config_model import AutoTestEnvConfigModel
from applications.autotest.models.autotest_step_model import AutoTestStepModel
from applications.autotest.schemas.autotest_case_schema import AutoTestCaseUpdate
from applications.autotest.schemas.autotest_step_schema import (
    AutoTestStepCreate,
    AutoTestStepUpdate,
    AutoTestCaseStepTreeLoadResult,
    AutoTestStepTreeUpdateItem,
    StepTreeCounter,
    StepVariablesBase,
    StepsExecuteConfigBase,
    step_tree_item_from_storage,
    step_variables_list_from_storage,
)
from applications.autotest.services.autotest_case_crud import AutoTestCaseCrud
from applications.autotest.services.autotest_data_source_crud import AutoTestDataSourceCrud, make_cache_key
from applications.autotest.services.autotest_detail_crud import AutoTestDetailCrud
from applications.autotest.services.autotest_report_crud import AutoTestReportCrud
from applications.autotest.services.autotest_scope_guard import (
    CASE_TAG,
    assert_case_writable,
    assert_parent_readable,
)
from applications.autotest.services.autotest_step_engine import AutoTestStepExecutionEngine
from applications.autotest.services.autotest_tool_service import AutoTestToolService
from applications.base.services.scaffold import ScaffoldCrud, unique_identify
from configure import LOGGER
from core.exceptions import (
    NotFoundException,
    ParameterException,
    DataBaseStorageException,
    DataAlreadyExistsException,
)
from enums import (
    AutoTestCaseType,
    AutoTestConfigNodeType,
    AutoTestStepType,
    AutoTestReportType,
    AutoTestTaskExecuteMode,
    AutoTestSessionTransfer,
    PUBLIC_CASE_TYPES
)
from services import DataScope

# 更新时需显式回补为 None 的 JSON 字段，避免 exclude_none 丢弃 null 后旧值残留
STEP_CLEARABLE_JSON_FIELDS: Tuple[str, ...] = (
    "request_header", "request_params", "request_form_data", "request_form_urlencoded", "request_form_file", "request_body",
    "session_variables", "defined_variables", "extract_variables", "assert_validators", "database_operates", "redis_operates",
    "loop_conditions", "loop_index", "loop_key", "loop_value",
    "tcp_response_end_symbol",
)

_ALLOWED_CHILDREN_STEP_TYPES = {AutoTestStepType.LOOP, AutoTestStepType.IF}
_SAVE_UPDATE_BATCH_SIZE = 500
_SAVE_CREATE_BATCH_SIZE = 200


@dataclass
class _StepSaveItem:
    """步骤树批量保存的单个节点及其层级信息。"""

    step_data: AutoTestStepTreeUpdateItem
    parent: Optional["_StepSaveItem"]
    parent_step_id: Optional[int]
    branch_index: Optional[int]
    depth: int
    sibling_index: int
    instance: Optional[AutoTestStepModel] = None
    is_new: bool = False


async def _load_case_dataset_names(case_id: int) -> List[str]:
    """
    加载用例下所有数据源登记的数据场景名称，去重并保持首次出现顺序。

    :param case_id: 用例主键ID
    :return: 数据场景名称列表；无数据源时返回空列表
    """
    rows = await AutoTestDataSourceModel.filter(case_id=case_id, state__not=1).order_by("created_time").all()
    merged: List[str] = []
    seen: Set[str] = set()
    for row in rows:
        if isinstance(row.dataset_names, list):
            for name in row.dataset_names:
                name_str = str(name).strip()
                if name_str and name_str not in seen:
                    seen.add(name_str)
                    merged.append(name_str)
    return merged


async def _get_case_cached(
        case_cache: Dict[int, AutoTestCaseModel],
        case_crud: AutoTestCaseCrud,
        case_id: int,
        on_error: bool,
) -> Optional[AutoTestCaseModel]:
    """
    按 case_id 获取未软删的用例并缓存，同一保存调用内复用已查实例，减少长事务内重复查询。

    :param case_cache: 用例实例缓存（调用方创建并递归传递共享；未命中不缓存 None，避免把“查不到”固定进缓存）
    :param case_crud: 用例CRUD实例
    :param case_id: 用例主键ID
    :param on_error: 未找到时是否抛出异常
    :return: 用例实例或None
    :raises NotFoundException: on_error=True 且用例不存在（由 AutoTestCaseCrud 抛出）
    """
    if case_id in case_cache:
        return case_cache[case_id]
    instance = await case_crud.get_by_id(case_id=case_id, on_error=on_error, state__not=1)
    if instance:
        case_cache[case_id] = instance
    return instance


def _enum_value(value: Any) -> Any:
    """取枚举成员的原始值，非枚举入参原样返回。"""
    return getattr(value, "value", value)


def _normalize_config_mode(value: Any) -> str:
    """将环境配置逻辑标识归一为去空白字符串。"""
    return str(value).strip() if value is not None else ""


def _get_operate_field(operate: Any, field: str) -> Any:
    """读取 DB/Redis 操作字段：兼容 schema 模型与已落库 dict 两种形态。"""
    if isinstance(operate, dict):
        return operate.get(field)
    return getattr(operate, field, None)


def _step_config_reference_requirements(
        *,
        step_type: Optional[AutoTestStepType],
        request_config_mode: Optional[str],
        request_project_id: Optional[int],
        database_operates: Optional[List[Any]],
        redis_operates: Optional[List[Any]],
        step_label: str,
        require_request_mode: bool = True,
) -> List[Tuple[str, Optional[int], str]]:
    """
    按步骤类型收集保存期需校验的环境配置引用：标识、期望所属应用与报错定位。

    :param step_type: 步骤类型
    :param request_config_mode: 请求环境配置逻辑标识
    :param request_project_id: 请求应用ID（非空时校验 APP 节点配置归属）
    :param database_operates: 数据库操作列表
    :param redis_operates: Redis操作列表
    :param step_label: 报错定位用的步骤名称/代码
    :param require_request_mode: 是否要求请求型步骤必须携带标识
    :return: [(config_mode, request_project_id, 报错定位)]
    """
    requirements: List[Tuple[str, Optional[int], str]] = []
    if require_request_mode and step_type in (AutoTestStepType.HTTP, AutoTestStepType.TCP, AutoTestStepType.OPEN_API):
        requirements.append((
            _normalize_config_mode(request_config_mode),
            request_project_id,
            f"步骤[{step_label}]的请求环境配置",
        ))
    if step_type == AutoTestStepType.DATABASE:
        for operate in database_operates or []:
            operate_name: Any = _get_operate_field(operate, "name") or "未命名"
            requirements.append((
                _normalize_config_mode(_get_operate_field(operate, "config_mode")),
                None,
                f"步骤[{step_label}]的数据库操作[{operate_name}]环境配置",
            ))
    if step_type == AutoTestStepType.REDIS:
        for operate in redis_operates or []:
            operate_name: Any = _get_operate_field(operate, "name") or "未命名"
            requirements.append((
                _normalize_config_mode(_get_operate_field(operate, "config_mode")),
                None,
                f"步骤[{step_label}]的Redis操作[{operate_name}]环境配置",
            ))
    return requirements


async def _assert_config_mode_references(requirements: List[Tuple[str, Optional[int], str]]) -> None:
    """
    保存前对本次全部环境配置引用做一次 IN 查询批量校验。

    :param requirements: [(config_mode, request_project_id, 报错定位)]
    :return: None
    :raises ParameterException: 存在空标识、失效标识或跨应用引用
    """
    if not requirements:
        return
    mode_set: List[str] = sorted({mode for mode, _, _ in requirements if mode})
    config_rows: List[Dict[str, Any]] = []
    if mode_set:
        config_rows = await AutoTestEnvConfigModel.filter(
            config_mode__in=mode_set, state=0
        ).values("config_mode", "config_name", "env_type", "project_id")
    configs_by_mode: Dict[str, List[Dict[str, Any]]] = {}
    for row in config_rows:
        configs_by_mode.setdefault(str(row["config_mode"]), []).append(row)

    problems: List[str] = []
    checked: Set[Tuple[str, Optional[int]]] = set()
    for mode, project_id, label in requirements:
        if not mode:
            problems.append(f"{label}不允许为空")
            continue
        check_key: Tuple[str, Optional[int]] = (mode, project_id)
        if check_key in checked:
            continue
        checked.add(check_key)
        configs = configs_by_mode.get(mode)
        if not configs:
            problems.append(f"{label}引用的环境配置不存在或已删除(标识={mode})")
            continue
        if project_id is not None:
            app_configs: List[Dict[str, Any]] = [
                row for row in configs
                if _enum_value(row["env_type"]) == AutoTestConfigNodeType.APP.value
            ]
            if app_configs and all(int(row["project_id"] or 0) != int(project_id) for row in app_configs):
                problems.append(
                    f"{label}引用的环境配置[{app_configs[0]['config_name']}]不属于应用[project_id={project_id}]"
                )
    if problems:
        error_message: str = "步骤环境配置校验失败: " + "；".join(problems[:5])
        if len(problems) > 5:
            error_message += f"；等共{len(problems)}项"
        LOGGER.error(error_message)
        raise ParameterException(message=error_message)


def _collect_tree_config_mode_requirements(
        steps: List[AutoTestStepTreeUpdateItem],
) -> List[Tuple[str, Optional[int], str]]:
    """
    递归收集整棵待保存步骤树的环境配置引用，含children与条件分支子步骤。

    :param steps: 当前层级的步骤节点列表
    :return: [(config_mode, request_project_id, 报错定位)]
    """
    requirements: List[Tuple[str, Optional[int], str]] = []
    for step in steps or []:
        step_type: Optional[AutoTestStepType] = step.step_type
        label: str = step.step_name or step.step_code or (
            f"步骤ID:{step.step_id}" if step.step_id else "新增步骤"
        )
        request_mode_submitted: bool = "request_config_mode" in step.model_fields_set
        requirements.extend(_step_config_reference_requirements(
            step_type=step_type,
            request_config_mode=step.request_config_mode,
            request_project_id=step.request_project_id,
            database_operates=step.database_operates,
            redis_operates=step.redis_operates,
            step_label=label,
            require_request_mode=request_mode_submitted,
        ))
        if step.children:
            requirements.extend(_collect_tree_config_mode_requirements(step.children))
        for branch in step.branch_items or []:
            if branch.branch_children:
                requirements.extend(_collect_tree_config_mode_requirements(branch.branch_children))
    return requirements


class AutoTestStepCrud(ScaffoldCrud[AutoTestStepModel, AutoTestStepCreate, AutoTestStepUpdate]):
    """自动化测试步骤的读写入口：单条增删改查、整树保存、引用链展开与用例执行编排。"""

    def __init__(self):
        """
        初始化CRUD，绑定模型 AutoTestStepModel；list/create/update/soft_delete_batch 等通用能力由基类提供。
        """
        super().__init__(model=AutoTestStepModel)

    async def get_by_id(self, step_id: int, on_error: bool = False, **kwargs) -> Optional[AutoTestStepModel]:
        """
        根据主键ID查询步骤。

        :param step_id: 步骤主键ID
        :param on_error: 未找到时是否抛出异常
        :param kwargs: 额外过滤条件
        :return: 步骤实例或None
        """
        if not step_id:
            error_message: str = "查询步骤信息失败, 参数[step_id]不允许为空"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)
        instance = await self.model.filter(id=step_id, **kwargs).first()
        if not instance and on_error:
            error_message: str = f"查询步骤信息失败, 记录[id={step_id}]不存在"
            LOGGER.error(error_message)
            raise NotFoundException(message=error_message)
        return instance

    async def get_by_code(self, step_code: str, on_error: bool = False, **kwargs) -> Optional[AutoTestStepModel]:
        """
        根据步骤标识代码查询步骤。

        :param step_code: 步骤标识代码
        :param on_error: 未找到时是否抛出异常
        :param kwargs: 额外过滤条件
        :return: 步骤实例或None
        """
        if not step_code:
            error_message: str = "查询步骤信息失败, 参数[step_code]不允许为空"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)

        instance = await self.model.filter(step_code=step_code, **kwargs).first()
        if not instance and on_error:
            error_message: str = f"查询步骤信息失败, 记录[code={step_code}]不存在"
            LOGGER.error(error_message)
            raise NotFoundException(message=error_message)
        return instance

    async def get_by_unique(self, step_id: int, step_code: str, **kwargs) -> Optional[AutoTestStepModel]:
        """
        按step_id优先、否则step_code定位步骤，两者同时传入时只按step_id查。

        :param step_id: 步骤主键ID
        :param step_code: 步骤标识代码（首尾空白会被去除）
        :param kwargs: 额外过滤条件，原样透传给 get_by_id/get_by_code
        :return: 步骤实例（on_error=True 保证不会返回 None）
        :raises ParameterException: step_id 与 step_code 同时为空
        :raises NotFoundException: 指定记录不存在
        """
        if step_id:
            return await self.get_by_id(step_id=step_id, on_error=True, **kwargs)
        step_code = (step_code or "").strip()
        if step_code:
            return await self.get_by_code(step_code=step_code, on_error=True, **kwargs)
        raise ParameterException(message="查询步骤信息失败, 参数[step_id, step_code]不允许同时为空")

    async def get_case_tree(
            self,
            case_id: Optional[int] = None,
            case_code: Optional[str] = None,
            scope: Optional[DataScope] = None,
    ) -> AutoTestCaseStepTreeLoadResult:
        """
        读取单个用例的步骤树，根步骤按step_no升序，包含引用链展开与步骤统计。

        :param case_id: 用例主键ID，与case_code二选一（同时传入时以case_id为准）
        :param case_code: 用例标识代码，与case_id二选一
        :param scope: 数据权限上下文，传入时校验用例所属人的读范围（步骤权限跟随所属用例，公共用例不受限）
        :return: AutoTestCaseStepTreeLoadResult（root_steps 为 AutoTestStepTreeUpdateItem 列表）
        :raises ParameterException: case_id 与 case_code 同时为空
        :raises NotFoundException: 所属用例不存在；引用用例缺失不抛错，仅置空 quote_case/quote_steps
        """
        case_crud = AutoTestCaseCrud()
        if case_id:
            case_instance: Optional[AutoTestCaseModel] = await case_crud.get_by_id(case_id=case_id, on_error=True, state__not=1)
        else:
            case_instance: Optional[AutoTestCaseModel] = await case_crud.get_by_code(case_code=case_code, on_error=True, state__not=1)
            case_id: int = case_instance.id

        # 公共脚本/公共接口对所有用户可见，不随数据范围收窄；步骤权限跟随所属用例（父资源族）
        await assert_parent_readable(scope, CASE_TAG, case_instance, "用例")

        roots_by_case: Dict[int, List[AutoTestStepModel]] = defaultdict(list)
        children_by_parent: Dict[int, List[AutoTestStepModel]] = defaultdict(list)
        loaded_case_ids: Set[int] = set()

        async def ensure_case_steps_loaded(target_case_id: int) -> None:
            """懒加载指定用例的全部启用步骤并入内存分组；已加载的用例直接跳过，引用链递归时按需触发。"""
            if target_case_id in loaded_case_ids:
                return
            loaded_case_ids.add(target_case_id)
            case_steps: List[AutoTestStepModel] = await self.model.filter(case_id=target_case_id, state__not=1).all()
            for s in case_steps:
                if s.parent_step_id is None:
                    roots_by_case[target_case_id].append(s)
                else:
                    children_by_parent[s.parent_step_id].append(s)

        await ensure_case_steps_loaded(case_id)
        root_steps: List[AutoTestStepModel] = sorted(roots_by_case.get(case_id, []), key=lambda s: s.step_no)
        root_index = [step.step_no for step in root_steps]
        LOGGER.info(f"获取用例[case_id={case_id}]根步骤成功, 共计: {len(root_steps)}个, 根步骤序号: {root_index}")

        # 用例字典缓存：同用例下所有步骤共用同一份用例信息，避免逐步骤重复查询
        case_dict_cache: Dict[int, Dict[str, Any]] = {
            case_id: await case_instance.to_dict(
                exclude_fields={
                    "state",
                    "created_user", "updated_user",
                    "created_time", "updated_time",
                    "reserve_1", "reserve_2", "reserve_3"
                },
                replace_fields={"id": "case_id"}
            )
        }

        # 步骤计数：引用壳不计数；direct_steps 为根步骤，child_steps 为当前用例子步骤，quote_steps 为引用链内步骤
        step_counter = {
            "direct_steps": 0,
            "child_steps": 0,
            "quote_steps": 0,
            "total_steps": 0
        }

        async def build_step_tree(step: AutoTestStepModel, is_quote: bool = False) -> Dict[str, Any]:
            """递归构建单步及其子步骤、引用用例步骤的树形字典并统计各类步骤数量。"""
            # 引用壳步骤不计数：壳本身不执行，实际执行的是被引用用例的内部步骤(quote_steps)，避免双重计数
            if not step.quote_case_id:
                step_counter["total_steps"] += 1
                if is_quote:
                    step_counter["quote_steps"] += 1
                elif step.parent_step_id is None:
                    step_counter["direct_steps"] += 1
                else:
                    step_counter["child_steps"] += 1

            step_dict = await step.to_dict(
                exclude_fields={
                    "state",
                    "created_user", "updated_user",
                    "created_time", "updated_time",
                    "reserve_1", "reserve_2", "reserve_3"
                },
                replace_fields={"id": "step_id"}
            )
            # 用例信息走缓存，避免逐步骤查询
            if step.case_id:
                step_dict["case"] = await self._get_case_dict_cached(
                    case_crud, case_dict_cache, step.case_id, on_error=True
                )

            sibling_steps: List[AutoTestStepModel] = children_by_parent.get(step.id, [])
            if step.step_type == AutoTestStepType.IF and step.branch_items:
                children: List[AutoTestStepModel] = sorted(
                    sibling_steps,
                    key=lambda s: (s.branch_index if s.branch_index is not None else 0, s.step_no)
                )
                grouped = defaultdict(list)
                for child in children:
                    grouped[child.branch_index if child.branch_index is not None else 0].append(child)
                branches_with_children = []
                for i, branch_meta in enumerate(step.branch_items):
                    branch_dict = dict(branch_meta) if isinstance(branch_meta, dict) else branch_meta
                    branch_children = grouped.get(i, [])
                    branch_dict["branch_children"] = [await build_step_tree(c, is_quote=is_quote) for c in branch_children]
                    branches_with_children.append(branch_dict)
                step_dict["branch_items"] = branches_with_children
                step_dict["children"] = []
            else:
                children: List[AutoTestStepModel] = sorted(sibling_steps, key=lambda s: s.step_no)
                step_dict["children"] = [await build_step_tree(child, is_quote=is_quote) for child in children]

            if not step.quote_case_id:
                step_dict["quote_steps"] = []
                step_dict["quote_case"] = None
                return step_dict

            quote_case_dict = await self._get_case_dict_cached(
                case_crud, case_dict_cache, step.quote_case_id, on_error=False
            )
            if not quote_case_dict:
                step_dict["quote_steps"] = []
                step_dict["quote_case"] = None
                return step_dict

            await ensure_case_steps_loaded(step.quote_case_id)
            quote_case_root_steps: List[AutoTestStepModel] = sorted(
                roots_by_case.get(step.quote_case_id, []), key=lambda s: s.step_no
            )
            step_dict["quote_steps"] = [await build_step_tree(quote, is_quote=True) for quote in quote_case_root_steps]
            step_dict["quote_case"] = quote_case_dict
            return step_dict

        return await self._assemble_case_tree_result(
            root_steps=root_steps,
            build_step_tree=build_step_tree,
            case_instance=case_instance,
            step_counter=step_counter,
        )

    async def _get_case_dict_cached(
            self,
            case_crud: AutoTestCaseCrud,
            case_dict_cache: Dict[int, Dict[str, Any]],
            case_id: int,
            on_error: bool,
    ) -> Optional[Dict[str, Any]]:
        """按 case_id 获取用例字典，缓存优先。"""
        if case_id in case_dict_cache:
            return dict(case_dict_cache[case_id])
        case = await case_crud.get_by_id(case_id=case_id, on_error=on_error, state__not=1)
        if not case:
            return None
        case_dict = await case.to_dict(
            exclude_fields={
                "state",
                "created_user", "updated_user",
                "created_time", "updated_time",
                "reserve_1", "reserve_2", "reserve_3"
            },
            replace_fields={"id": "case_id"}
        )
        case_dict_cache[case_id] = case_dict
        return dict(case_dict)

    async def _assemble_case_tree_result(
            self,
            root_steps: List[AutoTestStepModel],
            build_step_tree: Callable[..., Awaitable[Dict[str, Any]]],
            case_instance: AutoTestCaseModel,
            step_counter: Dict[str, int],
    ) -> AutoTestCaseStepTreeLoadResult:
        """构建根步骤树并组装读取结果。"""
        result = []
        for root_step in root_steps:
            result.append(await build_step_tree(root_step))

        # 无启用步骤时返回仅含 case 的单节点，供前端空树编辑
        if not result:
            result.append({
                "case": await case_instance.to_dict(
                    exclude_fields={
                        "state",
                        "created_user", "updated_user",
                        "created_time", "updated_time",
                        "reserve_1", "reserve_2", "reserve_3"
                    },
                    replace_fields={"id": "case_id"}
                )
            })
        meta = StepTreeCounter(**step_counter)
        case_only: Optional[AutoTestCaseUpdate] = None
        # 仅含 case 时按“无步骤”处理，避免误解析为步骤项
        if len(result) == 1 and isinstance(result[0], dict) and list(result[0].keys()) == ["case"]:
            case_only = AutoTestCaseUpdate.model_validate(result[0]["case"])
            root_models: List[AutoTestStepTreeUpdateItem] = []
        else:
            root_models = [step_tree_item_from_storage(r) for r in result]
        return AutoTestCaseStepTreeLoadResult(
            root_steps=root_models,
            step_counter=meta,
            case_only_when_no_steps=case_only,
        )

    async def get_copy_tree(
            self,
            case_id: Optional[int] = None,
            case_code: Optional[str] = None,
            scope: Optional[DataScope] = None,
    ) -> Dict[str, Any]:
        """
        读取用例步骤树并剔除标识字段，生成复制后尚未落库的编辑副本。

        :param case_id: 用例主键ID，与case_code二选一
        :param case_code: 用例标识代码，与case_id二选一
        :param scope: 数据权限上下文，传入时校验用例所属人的读范围
        :return: {"case": {...}, "steps": [...]}；用例无步骤时为 {"case": {...}, "steps": []}
        """
        # 标识字段全部置空（含 case 块的 case_id/case_code），复制得到的树首次保存时由保存链路按新增处理
        load = await self.get_case_tree(case_id=case_id, case_code=case_code, scope=scope)

        def strip_step_for_copy_model(step: AutoTestStepTreeUpdateItem) -> AutoTestStepTreeUpdateItem:
            """
            递归返回脱敏后的节点副本且不修改入参。
            """
            case_block = step.case
            if isinstance(case_block, dict):
                case_block = {**case_block, "case_id": None, "case_code": None}
            children = [strip_step_for_copy_model(c) for c in (step.children or [])]
            quotes = [strip_step_for_copy_model(q) for q in (step.quote_steps or [])]
            branches = [
                branch.model_copy(update={
                    "branch_children": [strip_step_for_copy_model(child) for child in (branch.branch_children or [])] or None,
                })
                for branch in (step.branch_items or [])
            ]
            return step.model_copy(
                update={
                    "step_id": None,
                    "step_no": None,
                    "step_code": None,
                    "parent_step_id": None,
                    "data_source_id": None,
                    "data_source_name": None,
                    "data_source_desc": None,
                    "case": case_block,
                    "children": children or None,
                    "quote_steps": quotes or [],
                    "branch_items": branches or None,
                }
            )

        if load.case_only_when_no_steps is not None:
            c = load.case_only_when_no_steps.model_copy(update={"case_id": None, "case_code": None})
            return {"case": c.model_dump(mode="json"), "steps": []}

        steps: List[Dict[str, Any]] = []
        case_info: Optional[Dict[str, Any]] = None
        for root in load.root_steps:
            stripped = strip_step_for_copy_model(root)
            steps.append(stripped.model_dump(mode="json"))
            if case_info is None and stripped.case is not None and isinstance(stripped.case, dict):
                case_info = {**stripped.case, "case_id": None, "case_code": None}

        return {"case": case_info or {}, "steps": steps}

    async def get_cases_copy_tree(
            self,
            case_ids: Optional[List[int]] = None,
            case_codes: Optional[List[str]] = None,
            scope: Optional[DataScope] = None,
    ) -> List[Dict[str, Any]]:
        """
        批量读取多个用例的步骤树副本并按入参顺序返回。

        :param case_ids: 用例主键ID列表，与case_codes二选一（同时传递时以case_ids为准，重复ID去重保序）
        :param case_codes: 用例标识代码列表，与case_ids二选一（重复编码去重保序）
        :param scope: 数据权限上下文，传入时逐个校验用例所属人的读范围
        :return: [{"case": {...}, "steps": [...]}] 列表，顺序与入参一致，每组结构与单用例复制副本相同
        :raises ParameterException: case_ids 与 case_codes 同时为空
        :raises NotFoundException: 任一所选用例不存在（首个异常立即上抛，不返回部分结果）
        """
        if not case_ids and not case_codes:
            error_message: str = "参数[case_ids, case_codes]不允许同时为空"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)

        if case_ids:
            targets: List[Tuple[Optional[int], Optional[str]]] = [(tid, None) for tid in dict.fromkeys(case_ids)]
        else:
            targets: List[Tuple[Optional[int], Optional[str]]] = [(None, tcd) for tcd in dict.fromkeys(case_codes)]

        copies = await asyncio.gather(*[
            self.get_copy_tree(case_id=target_id, case_code=target_code, scope=scope)
            for target_id, target_code in targets
        ])
        LOGGER.info(f"多用例步骤树副本批量读取完成: 用例数={len(targets)}")
        return list(copies)

    async def get_cases_tree(
            self,
            case_ids: Optional[List[int]] = None,
            case_codes: Optional[List[str]] = None,
            scope: Optional[DataScope] = None,
    ) -> Tuple[List[List[Dict[str, Any]]], int]:
        """
        批量读取多个用例的步骤树，按入参顺序返回每个用例独立的步骤树列表。

        :param case_ids: 用例主键ID列表，与case_codes二选一（同时传递时以case_ids为准，重复ID去重保序）
        :param case_codes: 用例标识代码列表，与case_ids二选一（重复编码去重保序）
        :param scope: 数据权限上下文，传入时逐个校验用例所属人的读范围
        :return: ([[...], [...]], 步骤总数)；每个内层列表结构与单用例/tree接口data一致，外层顺序与入参一致
        :raises ParameterException: case_ids 与 case_codes 同时为空
        :raises NotFoundException: 任一所选用例不存在（首个异常立即上抛，不返回部分结果）
        """
        if not case_ids and not case_codes:
            error_message: str = "参数[case_ids, case_codes]不允许同时为空"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)

        if case_ids:
            targets: List[Tuple[Optional[int], Optional[str]]] = [(tid, None) for tid in dict.fromkeys(case_ids)]
        else:
            targets: List[Tuple[Optional[int], Optional[str]]] = [(None, tcd) for tcd in dict.fromkeys(case_codes)]

        loads = await asyncio.gather(*[
            self.get_case_tree(case_id=target_id, case_code=target_code, scope=scope)
            for target_id, target_code in targets
        ])

        groups: List[List[Dict[str, Any]]] = []
        total_steps: int = 0
        for load in loads:
            if load.root_steps:
                groups.append([s.model_dump(mode="json") for s in load.root_steps])
            elif load.case_only_when_no_steps is not None:
                groups.append([{"case": load.case_only_when_no_steps.model_dump(mode="json")}])
            else:
                groups.append([])
            total_steps += load.step_counter.total_steps

        LOGGER.info(f"多用例步骤树批量读取完成: 用例数={len(targets)}, 步骤总数={total_steps}")
        return groups, total_steps

    async def get_cases_splice_tree(
            self,
            case_ids: Optional[List[int]] = None,
            case_codes: Optional[List[str]] = None,
            scope: Optional[DataScope] = None,
    ) -> Tuple[Dict[str, Any], int]:
        """
        批量读取多个用例的步骤树，并按入参顺序拼接为单一节点列表。

        :param case_ids: 用例主键ID列表，与case_codes二选一（同时传递时以case_ids为准，重复ID去重保序）
        :param case_codes: 用例标识代码列表，与case_ids二选一（重复编码去重保序）
        :param scope: 数据权限上下文，传入时逐个校验用例所属人的读范围
        :return: ({"details": [...], "indexes": {...}}, 所有用例步骤总数)
        :raises ParameterException: case_ids 与 case_codes 同时为空
        :raises NotFoundException: 任一所选用例不存在（首个异常立即上抛，其余并发任务继续执行但结果被丢弃）
        """
        if not case_ids and not case_codes:
            error_message: str = "参数[case_ids, case_codes]不允许同时为空"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)

        if case_ids:
            targets: List[Tuple[Optional[int], Optional[str]]] = [(tid, None) for tid in dict.fromkeys(case_ids)]
        else:
            targets: List[Tuple[Optional[int], Optional[str]]] = [(None, tcd) for tcd in dict.fromkeys(case_codes)]

        loads = await asyncio.gather(*[
            self.get_case_tree(case_id=target_id, case_code=target_code, scope=scope)
            for target_id, target_code in targets
        ])

        total_steps: int = 0
        indexes: Dict[str, List[int]] = {}
        details: List[Dict[str, Any]] = []
        for (target_id, target_code), load in zip(targets, loads):
            start_index: int = len(details)
            if load.root_steps:
                details.extend(s.model_dump(mode="json") for s in load.root_steps)
                resolved_case_id: Optional[int] = load.root_steps[0].case_id
            elif load.case_only_when_no_steps is not None:
                details.append({"case": load.case_only_when_no_steps.model_dump(mode="json")})
                resolved_case_id = load.case_only_when_no_steps.case_id
            else:
                resolved_case_id = target_id
            indexes[str(resolved_case_id)] = list(range(start_index, len(details)))
            # 步数统计取步骤树口径（引用壳不计数），与步骤树接口的 step_counter 保持一致
            total_steps += load.step_counter.total_steps

        LOGGER.info(f"多用例步骤树拼接完成: 用例数={len(targets)}, 拼接节点数={len(details)}, 步骤总数={total_steps}")
        return {"details": details, "indexes": indexes}, total_steps

    async def get_step_usage_projects(
            self,
            case_id: Optional[int] = None,
            case_code: Optional[str] = None,
            scope: Optional[DataScope] = None,
    ) -> List[int]:
        """
        从用例步骤树中提取步骤所选用的应用ID集合，升序去重。

        :param case_id: 用例主键ID，与case_code二选一
        :param case_code: 用例标识代码，与case_id二选一
        :param scope: 数据权限上下文，传入时校验用例所属人的读范围
        :return: 去重后的project_id列表（升序）
        :raises ParameterException: 步骤中的应用ID不是有效整数
        """
        load = await self.get_case_tree(case_id=case_id, case_code=case_code, scope=scope)
        project_ids: Set[int] = set()

        def _collect_project_id(raw_project_id: Any) -> None:
            """收集合法应用ID；非法数据显式失败，避免跳过后削弱父应用可读校验。"""
            if not raw_project_id:
                return
            try:
                project_ids.add(int(raw_project_id))
            except (TypeError, ValueError) as exc:
                error_message: str = f"提取步骤所属应用失败, 应用ID[{raw_project_id}]不是有效整数"
                LOGGER.error(error_message)
                raise ParameterException(message=error_message) from exc

        def _norm_step_type(st: Any) -> Optional[AutoTestStepType]:
            """将原始step_type规范为枚举；非法则返回None。"""
            if st is None:
                return None
            if isinstance(st, AutoTestStepType):
                return st
            try:
                return AutoTestStepType(st)
            except (ValueError, TypeError):
                return None

        def recursive_require_project_ids(step: AutoTestStepTreeUpdateItem) -> None:
            """
            递归收集HTTP/TCP/OpenAPI/DB/Redis步骤上的project_id到外层集合。
            """
            st_e = _norm_step_type(step.step_type)
            if st_e in (AutoTestStepType.HTTP, AutoTestStepType.TCP, AutoTestStepType.OPEN_API):
                _collect_project_id(step.request_project_id)
            elif st_e == AutoTestStepType.DATABASE:
                for db_operate in step.database_operates or []:
                    _collect_project_id(db_operate.project_id)
            elif st_e == AutoTestStepType.REDIS:
                for redis_operate in step.redis_operates or []:
                    _collect_project_id(redis_operate.project_id)
            for child in step.children or []:
                recursive_require_project_ids(child)
            for quote_step in step.quote_steps or []:
                recursive_require_project_ids(quote_step)

        for node in load.root_steps:
            recursive_require_project_ids(node)

        return sorted(project_ids)

    async def create_step(self, step_in: AutoTestStepCreate, scope: DataScope) -> AutoTestStepModel:
        """
        创建单条步骤。

        :param step_in: 步骤创建schema
        :param scope: 数据权限上下文，步骤归属跟随用例所属人
        :return: 创建或恢复后的步骤实例
        :raises NotFoundException: 用例、父步骤或引用用例不存在
        :raises NoPermissionException: 当前用户不在用例的写入范围内（由 assert_case_writable 抛出）
        :raises DataBaseStorageException: 落库冲突（唯一键或外键无效）
        """
        case_id: int = step_in.case_id
        step_no: int = step_in.step_no
        case_crud = AutoTestCaseCrud()
        case_instance = await case_crud.get_by_id(case_id=case_id, on_error=True, state__not=1)
        # 步骤无独立归属，读写范围一律按父用例资源族收敛
        await assert_case_writable(scope, case_instance, "新增步骤")

        if step_in.parent_step_id:
            parent_step_id: int = step_in.parent_step_id
            parent_step = await self.get_by_id(step_id=parent_step_id, on_error=True, state__not=1)

            if parent_step.case_id != step_in.case_id:
                error_message: str = (
                    f"根据(step_id={parent_step_id})条件检查步骤信息失败, "
                    f"父级步骤(case_id={parent_step.case_id})和当前步骤(case_id={case_id})不一致"
                )
                LOGGER.error(error_message)
                raise NotFoundException(message=error_message)

        if step_in.quote_case_id:
            quote_case_id: int = step_in.quote_case_id
            quote_case = await case_crud.get_by_id(case_id=quote_case_id, on_error=False, state__not=1)
            if not quote_case:
                error_message: str = (
                    f"根据(case_id={quote_case_id})条件检查用例信息失败, "
                    f"步骤序号(step_no={step_no})引用公共脚本/接口(case_id={quote_case_id})不存在"
                )
                LOGGER.error(error_message)
                raise NotFoundException(message=error_message)

        # 环境配置引用校验：请求型步骤必填 mode，DB/Redis 逐条操作必填 mode（一次 IN 查询）
        await _assert_config_mode_references(_step_config_reference_requirements(
            step_type=step_in.step_type,
            request_config_mode=step_in.request_config_mode,
            request_project_id=step_in.request_project_id,
            database_operates=step_in.database_operates,
            redis_operates=step_in.redis_operates,
            step_label=step_in.step_name or f"step_no={step_no}",
        ))

        step_dict = step_in.model_dump(exclude_none=True, exclude_unset=True)
        existing_step = await self.model.filter(case_id=case_id, step_no=step_no).first()
        if not existing_step:
            try:
                instance: AutoTestStepModel = await self.create(step_dict)
                return instance
            except IntegrityError as e:
                error_message: str = "新增步骤信息失败, 步骤序号重复或关联用例、父步骤、引用用例无效"
                LOGGER.error(
                    f"{error_message}, "
                    f"关键字段: [case_id={case_id}, step_no={step_no}, parent_step_id={step_in.parent_step_id}, quote_case_id={step_in.quote_case_id}]\n"
                    f"异常回溯: {traceback.format_exc()}"
                )
                raise DataBaseStorageException(message=error_message) from e

        # 命中的存量记录可能是已软删步骤（step_no 定位未过滤 state）：走恢复更新，不新建记录
        try:
            # 恢复软删步骤不得覆盖原创建人
            step_dict.pop("created_user", None)
            step_dict["state"] = 0
            instance: AutoTestStepModel = await self.update(id=existing_step.id, obj_in=step_dict)
            return instance
        except IntegrityError as e:
            # 此处只可能命中落库冲突
            error_message: str = "新增步骤信息失败, 步骤数据与现有记录冲突"
            LOGGER.error(
                f"{error_message}, "
                f"关键字段: [case_id={case_id}, step_no={step_no}, step_id={existing_step.id}]\n"
                f"{traceback.format_exc()}"
            )
            raise DataBaseStorageException(message=error_message) from e

    async def update_step(self, step_in: AutoTestStepUpdate, scope: DataScope) -> AutoTestStepModel:
        """
        更新单条步骤，按step_id优先、否则step_code定位。

        :param step_in: 步骤更新schema
        :param scope: 数据权限上下文，步骤归属跟随用例所属人(含迁移后的目标用例)
        :return: 更新后的步骤实例（空更新时为原实例）
        :raises NotFoundException: 步骤/用例/父步骤不存在，或引用用例不是公共家族用例
        :raises DataAlreadyExistsException: 同用例下 step_no 重复
        :raises DataBaseStorageException: 父步骤指向自身/成环，或落库冲突
        """
        step_id: Optional[int] = step_in.step_id
        step_code: Optional[str] = step_in.step_code

        if step_id:
            instance = await self.get_by_id(step_id=step_id, on_error=True, state__not=1)
        else:
            instance = await self.get_by_code(step_code=step_code, on_error=True, state__not=1)
            step_id: int = instance.id

        update_dict: Dict[str, Any] = step_in.model_dump(
            exclude_none=True,
            exclude_unset=True,
            exclude={"step_id", "step_code"}
        )
        self.explicit_restored_null_fields(
            payload=step_in,
            update_dict=update_dict,
            field_names=STEP_CLEARABLE_JSON_FIELDS
        )
        if not update_dict:
            # 空更新直接返回原实例：不落库，也不触发用例存在性与写权限校验
            return instance

        target_case = await AutoTestCaseCrud().get_by_id(
            case_id=step_in.case_id or instance.case_id, on_error=True, state__not=1
        )
        # 迁移目标用例同样按用例资源族校验读写范围
        await assert_case_writable(scope, target_case, "更新步骤")

        if "step_no" in update_dict:
            case_id = update_dict.get("case_id", instance.case_id)
            step_no = update_dict.get("step_no", instance.step_no)
            existing_step = await self.model.filter(
                case_id=case_id,
                step_no=step_no,
                state__not=1
            ).exclude(id=step_id).first()
            if existing_step:
                error_message: str = f"根据(case_id={case_id}, step_no={step_no})条件检查步骤信息失败, 同一用例下步骤序号不允许重复"
                LOGGER.error(error_message)
                raise DataAlreadyExistsException(message=error_message)

        if "parent_step_id" in update_dict:
            parent_step_id: Optional[int] = update_dict["parent_step_id"]
            if parent_step_id:
                parent_step: AutoTestStepModel = await self.model.filter(
                    id=parent_step_id,
                    state__not=1,
                    step_type__in=[AutoTestStepType.IF.value, AutoTestStepType.LOOP.value]
                ).first()
                if not parent_step:
                    error_message: str = (
                        f"根据(id={parent_step_id}, step_type__in=[条件分支, 循环结构])条件检查父级步骤信息失败, "
                        f"记录[id={parent_step_id}]不存在"
                    )
                    LOGGER.error(error_message)
                    raise NotFoundException(message=error_message)

                case_id: int = update_dict.get("case_id", instance.case_id)
                if parent_step.case_id != case_id:
                    error_message: str = f"父级步骤(case_id={parent_step.case_id})和当前步骤(case_id={case_id})不一致"
                    LOGGER.error(error_message)
                    raise NotFoundException(message=error_message)

                if parent_step.id == step_id:
                    error_message: str = f"父级步骤(id={parent_step.id})和当前步骤(id={step_id})冲突, 不能将自身设置为父级步骤"
                    LOGGER.error(error_message)
                    raise DataBaseStorageException(message=error_message)

                visited: Set[int] = set()
                current_parent_id = parent_step.parent_step_id
                while current_parent_id:
                    if current_parent_id == step_id:
                        error_message: str = f"父级步骤(id={parent_step.id})和当前步骤(id={step_id})冲突, 不能将自身设置为父级步骤"
                        LOGGER.error(error_message)
                        raise DataBaseStorageException(message=error_message)
                    if current_parent_id in visited:
                        break
                    visited.add(current_parent_id)
                    parent = await self.get_by_id(step_id=current_parent_id, on_error=False, state__not=1)
                    if not parent:
                        break
                    current_parent_id = parent.parent_step_id

        if "quote_case_id" in update_dict and update_dict["quote_case_id"]:
            quote_case_id: int = update_dict["quote_case_id"]
            quote_case = await AutoTestCaseCrud().get_by_conditions(
                only_one=True,
                on_error=False,
                id=quote_case_id,
                case_type__in=[t.value for t in PUBLIC_CASE_TYPES],
                state__not=1,
            )
            if not quote_case:
                error_message: str = f"根据(id={quote_case_id}, case_type=公共脚本/公共接口)条件检查用例信息失败, 引用公共用例信息不存在"
                LOGGER.error(error_message)
                raise NotFoundException(message=error_message)

        # 环境配置引用校验：仅校验本次显式提交的引用字段；未提交时沿用库内值，不阻断历史空标识步骤的局部更新
        request_mode_submitted: bool = "request_config_mode" in step_in.model_fields_set
        await _assert_config_mode_references(_step_config_reference_requirements(
            step_type=update_dict.get("step_type", instance.step_type),
            request_config_mode=(
                update_dict.get("request_config_mode") if request_mode_submitted else instance.request_config_mode
            ),
            request_project_id=update_dict.get("request_project_id", instance.request_project_id),
            database_operates=step_in.database_operates,
            redis_operates=step_in.redis_operates,
            step_label=update_dict.get("step_name") or instance.step_name or f"步骤ID:{step_id}",
            require_request_mode=request_mode_submitted or "step_type" in step_in.model_fields_set,
        ))

        try:
            # 此处只可能命中落库冲突
            instance = await self.update(id=step_id, obj_in=update_dict)
            return instance
        except IntegrityError as e:
            error_message: str = "更新步骤信息失败, 步骤序号重复或关联用例、父步骤、引用用例无效"
            LOGGER.error(
                f"{error_message}, "
                f"关键字段: [step_id={step_id}, step_code={step_code}, case_id={instance.case_id}]\n"
                f"{traceback.format_exc()}"
            )
            raise DataBaseStorageException(message=error_message) from e

    async def delete_step(
            self,
            scope: DataScope,
            step_id: Optional[int] = None,
            step_code: Optional[str] = None,
    ) -> AutoTestStepModel:
        """
        物理删除单条步骤，存在未软删子步骤时拒绝。

        :param scope: 数据权限上下文，步骤归属跟随用例所属人
        :param step_id: 步骤主键ID，与step_code二选一
        :param step_code: 步骤标识代码，与step_id二选一
        :return: 删除前的步骤实例快照
        :raises DataAlreadyExistsException: 该步骤仍存在子步骤
        """
        if step_id:
            instance = await self.get_by_id(step_id=step_id, on_error=True, state__not=1)
        else:
            instance = await self.get_by_code(step_code=step_code, on_error=True, state__not=1)
            step_id: int = instance.id

        case_instance = await AutoTestCaseCrud().get_by_id(case_id=instance.case_id, on_error=True, state__not=1)
        await assert_case_writable(scope, case_instance, "删除步骤")

        children_count = await self.model.filter(parent_step_id=step_id, state__not=1).count()
        if children_count > 0:
            error_message: str = (
                f"根据(parent_step_id={step_id})条件检查步骤信息失败, "
                f"记录[id={step_id}]存在{children_count}个子级步骤, 无法直接删除"
            )
            LOGGER.error(error_message)
            raise DataAlreadyExistsException(message=error_message)

        # 单删步骤与单删用例一致为物理删除，软删语义仅保留在批量与淘汰链路
        await instance.delete()
        await AutoTestDataSourceCrud().delete_step_data_sources(case_id=instance.case_id, step_code_list=[instance.step_code])
        return instance

    async def delete_steps_recursive(
            self,
            step_id: Optional[int] = None,
            step_code: Optional[str] = None,
            parent_step_id: Optional[int] = None,
            case_id: Optional[int] = None,
            exclude_step: Optional[Set[Tuple[Optional[int], Optional[str]]]] = None
    ) -> int:
        """
        递归软删除步骤树state=1，返回实际删除数量。

        :param step_id: 单步主键ID，与step_code二选一时删除该步及所有子步骤
        :param step_code: 单步标识代码，与step_id二选一
        :param parent_step_id: 指定父步骤ID时，删除该父步骤下所有子步骤
        :param case_id: 指定用例ID时，删除该用例下所有根步骤(及子步骤)
        :param exclude_step: 不删除的 (step_id, step_code) 集合(仅跳过节点自身，不阻断其子树收集)
        :return: 实际软删除的步骤数量
        :raises NotFoundException: step_id/step_code 定位不到步骤
        """
        if exclude_step is None:
            exclude_step = set()
        # 记录本次软删除的步骤，根据用例归类，事务提交后同步清理其数据源
        deleted_by_case: Dict[int, List[str]] = {}
        # 后序收集待删步骤（先子后父）；exclude_step 仅跳过节点自身
        pending_steps: List[AutoTestStepModel] = []

        async def collect_step_and_children(step_instance: AutoTestStepModel) -> None:
            """后序收集当前步骤及其所有子步骤，先子后父；exclude_step仅跳过节点自身、不阻断子树收集。"""
            children = await self.model.filter(parent_step_id=step_instance.id, state__not=1).all()
            for child in children:
                await collect_step_and_children(step_instance=child)
            if (step_instance.id, step_instance.step_code) not in exclude_step:
                pending_steps.append(step_instance)

        async with in_transaction():
            if step_id is not None or step_code is not None:
                conditions: Dict[str, Any] = {"state__not": 1}
                if step_id is not None:
                    conditions["id"] = step_id
                if step_code is not None:
                    conditions["step_code"] = step_code

                step = await self.get_by_conditions(only_one=True, on_error=True, **conditions)
                if step:
                    LOGGER.warning("单个步骤删除: ")
                    await collect_step_and_children(step_instance=step)

            elif parent_step_id is not None:
                existing_steps = await self.model.filter(
                    parent_step_id=parent_step_id,
                    state__not=1
                ).all()
                LOGGER.warning("删除指定父级步骤下所有的子级步骤: ")
                for step in existing_steps:
                    if (step.id, step.step_code) not in exclude_step:
                        await collect_step_and_children(step_instance=step)

            elif case_id is not None:
                existing_steps = await self.model.filter(
                    case_id=case_id,
                    parent_step_id__isnull=True,
                    state__not=1
                ).all()
                LOGGER.warning("删除指定用例下的所有根步骤(parent_step_id为None的步骤): ")
                for step in existing_steps:
                    if (step.id, step.step_code) not in exclude_step:
                        await collect_step_and_children(step_instance=step)

            deleted_count: int = 0
            if pending_steps:
                await self.soft_delete_batch(ids=[step.id for step in pending_steps])
                deleted_count = len(pending_steps)
                for step_instance in pending_steps:
                    deleted_by_case.setdefault(step_instance.case_id, []).append(step_instance.step_code)
                    LOGGER.warning(
                        f"警告: 删除步骤(step_id={step_instance.id}, "
                        f"step_no={step_instance.step_no}, step_code={step_instance.step_code})成功"
                    )

        # 提交后清理被删步骤的数据源
        if deleted_by_case:
            data_source_curd = AutoTestDataSourceCrud()
            for ds_case_id, step_codes in deleted_by_case.items():
                await data_source_curd.delete_step_data_sources(case_id=ds_case_id, step_code_list=step_codes)

        return deleted_count

    async def select_steps(self, search: Q, page: int, page_size: int, order: List[str]) -> Tuple[int, List[AutoTestStepModel]]:
        """
        根据条件分页查询步骤列表。

        :param search: Tortoise Q查询条件
        :param page: 页码
        :param page_size: 每页条数
        :param order: 排序字段列表
        :return: 由 (总条数, 当前页记录列表) 组成的元组
        :raises ParameterException: 查询或排序条件包含模型不支持的字段
        """
        try:
            return await self.list(page=page, page_size=page_size, search=search, order=order)
        except FieldError as e:
            error_message: str = "查询步骤信息失败, 查询或排序条件包含不支持的字段"
            LOGGER.error(f"{error_message}\n{traceback.format_exc()}")
            raise ParameterException(message=error_message) from e

    @classmethod
    def _iter_tree_steps(cls, steps_data):
        """
        深度优先遍历步骤树的全部节点：先自身，再children，最后branch_items.branch_children。

        :param steps_data: 根级或某一层的步骤项列表，None/空列表直接结束
        :return: 生成器，逐项产出步骤项
        """
        # 不进入 quote_steps：引用链属于被引用用例的树，不参与当前用例的公共家族校验
        for step_data in steps_data or []:
            yield step_data
            yield from cls._iter_tree_steps(getattr(step_data, "children", None))
            for branch in getattr(step_data, "branch_items", None) or []:
                yield from cls._iter_tree_steps(getattr(branch, "branch_children", None))

    @classmethod
    def _validate_public_family_tree(
            cls,
            steps_data: List["AutoTestStepTreeUpdateItem"],
            case_type: "AutoTestCaseType",
            case_project: Optional[int] = None,
    ) -> None:
        """
        校验公共脚本与公共接口家族步骤树约束，并在公共接口场景下就地修正所属应用。

        :param steps_data: 根级步骤树项列表
        :param case_type: 当前用例目标类型(必为公共家族成员)
        :param case_project: 当前用例所属应用ID(公共接口一致性校验与对齐使用)
        :return: None
        :raises ParameterException: 出现引用步骤、数据源绑定或公共接口形态不合法
        """
        if case_type == AutoTestCaseType.PUBLIC_API:
            cls._validate_public_api_tree(steps_data)
            # 公共接口请求步骤所属应用强制对齐用例
            if case_project and len(steps_data) == 1:
                only_step = steps_data[0]
                if getattr(only_step, "request_project_id", None) != case_project:
                    LOGGER.info(
                        f"公共接口请求步骤所属应用自动对齐用例所属应用: "
                        f"{getattr(only_step, 'request_project_id', None)} -> {case_project}"
                    )
                    only_step.request_project_id = case_project
        for step_data in cls._iter_tree_steps(steps_data):
            if step_data.step_type in (AutoTestStepType.QUOTE_PUBLIC_SCRIPT, AutoTestStepType.QUOTE_PUBLIC_API):
                error_message: str = f"用例类型为({case_type.value})时不允许引用其他脚本"
                LOGGER.error(error_message)
                raise ParameterException(message=error_message)
            if getattr(step_data, "data_source_id", None):
                error_message: str = f"用例类型为({case_type.value})时不允许绑定数据源"
                LOGGER.error(error_message)
                raise ParameterException(message=error_message)

    @staticmethod
    def _validate_public_api_tree(steps_data: List["AutoTestStepTreeUpdateItem"]) -> None:
        """
        校验公共接口步骤树形态：有且仅有 1 个 HTTP/TCP/OpenAPI 根步骤，且不携带子级结构与数据源。

        :param steps_data: 根级步骤树项列表
        :return: None
        :raises ParameterException: 根步骤数量、类型或结构不符合公共接口约束
        """
        if len(steps_data) != 1:
            error_message: str = f"公共接口用例有且仅需 1 个请求步骤, 当前提交({len(steps_data)})步"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)
        only_step = steps_data[0]
        if only_step.step_type not in (AutoTestStepType.HTTP, AutoTestStepType.TCP, AutoTestStepType.OPEN_API):
            error_message: str = f"公共接口用例仅支持HTTP/TCP请求步骤，当前步骤类型为({only_step.step_type})"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)
        if getattr(only_step, "children", None) or getattr(only_step, "branch_items", None):
            error_message: str = "公共接口用例的请求步骤不允许携带子级结构"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)
        if getattr(only_step, "data_source_id", None):
            error_message: str = "公共接口用例不允许绑定数据源"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)

    async def batch_update_or_create_steps(
            self,
            steps_data: List[AutoTestStepTreeUpdateItem],
            parent_step_id: Optional[int] = None,
            branch_index: Optional[int] = None,
            parent_step_instance: Optional[AutoTestStepModel] = None,
            case_cache: Optional[Dict[int, AutoTestCaseModel]] = None,
            retained_step_ids: Optional[Set[int]] = None,
            retained_step_codes: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """
        批量保存步骤树：一次性预加载步骤与用例，再按层级批量写入。

        :param steps_data: 当前层级的步骤项列表
        :param parent_step_id: 当前层级的父步骤ID；根级调用为空
        :param branch_index: 当前层级所属分支序号（条件分支子步骤使用）
        :param parent_step_instance: 当前层级父步骤实例（调用方已加载时传入）
        :param case_cache: 用例实例缓存（调用方传入时复用）
        :param retained_step_ids: 本次整树提交中仍保留的 step_id
        :param retained_step_codes: 本次整树提交中仍保留的 step_code
        :return: {"created_count": 新增数, "updated_count": 更新数, "process_detail": {case_id: 已处理 step_code 集合}, "success_detail": 节点摘要列表}
        :raises ParameterException: 跨用例迁移、必填字段缺失、父步骤类型不允许包含子步骤
        :raises DataAlreadyExistsException: 新增时父步骤与当前步骤不属于同一用例
        :raises NotFoundException: 定位的步骤、用例、父步骤或引用用例不存在
        :raises DataBaseStorageException: 落库失败
        """
        case_cache = {} if case_cache is None else case_cache
        case_crud = AutoTestCaseCrud()
        items = self._collect_save_items(steps_data, parent_step_id, branch_index)
        if not items:
            return {"created_count": 0, "updated_count": 0, "process_detail": {}, "success_detail": []}

        if retained_step_ids is None or retained_step_codes is None:
            collected_ids, collected_codes = self._collect_retained_step_identities(steps_data)
            retained_step_ids = collected_ids if retained_step_ids is None else retained_step_ids
            retained_step_codes = collected_codes if retained_step_codes is None else retained_step_codes

        if parent_step_id is None and branch_index is None and steps_data:
            root_case_id: Optional[int] = steps_data[0].case_id
            if root_case_id:
                root_case = await _get_case_cached(
                    case_cache=case_cache,
                    case_crud=case_crud,
                    case_id=root_case_id,
                    on_error=False,
                )
                if root_case and root_case.case_type in PUBLIC_CASE_TYPES:
                    self._validate_public_family_tree(steps_data, root_case.case_type, root_case.case_project)
            await _assert_config_mode_references(_collect_tree_config_mode_requirements(steps_data))

        steps_by_id, steps_by_code = await self._prefetch_save_steps(items, case_cache)
        if parent_step_instance is not None and parent_step_instance.id:
            steps_by_id[parent_step_instance.id] = parent_step_instance
        await self._classify_save_items(items, steps_by_id, steps_by_code, case_cache, case_crud)

        effective_parent_map: Dict[int, Optional[int]] = {}
        for level_items in self._group_items_by_depth(items):
            await self._apply_step_updates(level_items, steps_by_id, case_cache, case_crud, effective_parent_map)
            new_items = await self._apply_step_creates(level_items, steps_by_id, case_cache, case_crud, effective_parent_map)
            if new_items:
                await self._copy_data_sources_for_new_steps(new_items, case_cache)

        await self._cleanup_stale_branch_children(items, retained_step_ids, retained_step_codes)
        return await self._build_save_result(items)

    def _collect_save_items(
            self,
            steps_data: List[AutoTestStepTreeUpdateItem],
            root_parent_step_id: Optional[int],
            root_branch_index: Optional[int],
    ) -> List[_StepSaveItem]:
        """按保存顺序展开步骤树，记录每个节点的父级与层级。"""
        items: List[_StepSaveItem] = []

        def walk(steps, parent, branch_index, depth):
            for index, step_data in enumerate(steps or [], start=1):
                item = _StepSaveItem(
                    step_data=step_data,
                    parent=parent,
                    parent_step_id=root_parent_step_id if parent is None else None,
                    branch_index=root_branch_index if parent is None else branch_index,
                    depth=depth,
                    sibling_index=index,
                )
                items.append(item)
                if step_data.step_type == AutoTestStepType.IF and step_data.branch_items:
                    for bi, branch in enumerate(step_data.branch_items):
                        walk(branch.branch_children, item, bi, depth + 1)
                else:
                    walk(step_data.children, item, None, depth + 1)

        walk(steps_data, None, root_branch_index, 0)
        return items

    @classmethod
    def _collect_retained_step_identities(
            cls,
            steps_data: List[AutoTestStepTreeUpdateItem],
    ) -> Tuple[Set[int], Set[str]]:
        """收集本次整树提交中仍保留的 step_id 与 step_code。"""
        step_ids: Set[int] = set()
        step_codes: Set[str] = set()
        for node in cls._iter_tree_steps(steps_data):
            if node.step_id:
                step_ids.add(node.step_id)
            if node.step_code:
                step_codes.add(node.step_code)
        return step_ids, step_codes

    async def _prefetch_save_steps(
            self,
            items: List[_StepSaveItem],
            case_cache: Dict[int, AutoTestCaseModel],
    ) -> Tuple[Dict[int, AutoTestStepModel], Dict[str, AutoTestStepModel]]:
        """批量预加载本次涉及的步骤与用例。"""
        case_ids: Set[int] = set()
        quote_case_ids: Set[int] = set()
        step_ids: Set[int] = set()
        step_codes: Set[str] = set()
        parent_ids: Set[int] = set()
        model_fields = set(AutoTestStepModel._meta.fields_map.keys())
        case_fields = ["id", "step_code", "case_id", "step_type", "parent_step_id"]
        needed_fields = set(case_fields)
        # 始终覆盖的字段无需读取旧值，只为需要比较的字段回表
        skip_fields = {
            "parent_step_id", "branch_index", "step_is_skipped", "updated_user", "updated_time",
            "step_name", "step_no",
        }
        need_branch_items = False
        need_step_name = False
        need_step_no = False
        for item in items:
            data = item.step_data
            if data.case_id:
                case_ids.add(data.case_id)
            if data.quote_case_id:
                quote_case_ids.add(data.quote_case_id)
            if data.step_id:
                step_ids.add(data.step_id)
            if data.step_code:
                step_codes.add(data.step_code)
            if item.parent_step_id:
                parent_ids.add(item.parent_step_id)
            if data.parent_step_id:
                parent_ids.add(data.parent_step_id)
            needed_fields.update(
                field for field in data.model_fields_set
                if field in model_fields and field not in skip_fields
            )
            if data.step_type == AutoTestStepType.IF and data.branch_items:
                need_branch_items = True
            if data.step_name is None:
                need_step_name = True
            if data.step_no is None:
                need_step_no = True
        if need_branch_items:
            needed_fields.add("branch_items")
        if need_step_name:
            needed_fields.add("step_name")
        if need_step_no:
            needed_fields.add("step_no")
        need_extra_fields = bool(needed_fields - set(case_fields))

        rows_by_id: Dict[int, AutoTestStepModel] = {}
        if case_ids:
            for row in await self.model.filter(case_id__in=case_ids, state__not=1).only(*case_fields).all():
                rows_by_id[row.id] = row
        referenced_ids = step_ids | parent_ids
        if referenced_ids:
            query_ids = referenced_ids if need_extra_fields else referenced_ids - set(rows_by_id.keys())
            if query_ids:
                for row in await self.model.filter(id__in=query_ids, state__not=1).only(*sorted(needed_fields)).all():
                    rows_by_id[row.id] = row
        if step_codes:
            existing_codes = {row.step_code for row in rows_by_id.values()}
            query_codes = step_codes if need_extra_fields else step_codes - existing_codes
            if query_codes:
                for row in await self.model.filter(step_code__in=query_codes, state__not=1).only(*sorted(needed_fields)).all():
                    rows_by_id[row.id] = row

        missing_case_ids = (case_ids | quote_case_ids) - set(case_cache.keys())
        if missing_case_ids:
            case_rows = await AutoTestCaseModel.filter(id__in=missing_case_ids, state__not=1).all()
            for row in case_rows:
                case_cache[row.id] = row

        rows = list(rows_by_id.values())
        return rows_by_id, {row.step_code: row for row in rows}

    async def _classify_save_items(
            self,
            items: List[_StepSaveItem],
            steps_by_id: Dict[int, AutoTestStepModel],
            steps_by_code: Dict[str, AutoTestStepModel],
            case_cache: Dict[int, AutoTestCaseModel],
            case_crud: AutoTestCaseCrud,
    ) -> None:
        """判定每个节点是新增还是更新，并完成基础校验。"""
        for item in items:
            data = item.step_data
            instance: Optional[AutoTestStepModel] = None
            step_code: Optional[str] = None
            if data.step_id:
                instance = steps_by_id.get(data.step_id)
                if not instance:
                    raise NotFoundException(message=f"查询步骤信息失败, 记录[id={data.step_id}]不存在")
                step_code = instance.step_code
            elif data.step_code:
                instance = steps_by_code.get(data.step_code)
                if not instance:
                    raise NotFoundException(message=f"查询步骤信息失败, 记录[code={data.step_code}]不存在")
                step_code = instance.step_code

            if instance and data.case_id and int(instance.case_id or 0) != int(data.case_id):
                raise ParameterException(message=(
                    f"第{item.sibling_index}步骤更新失败, 步骤[{step_code}]不属于用例[case_id={data.case_id}], "
                    f"不允许跨用例迁移"
                ))

            item.instance = instance
            item.is_new = instance is None
            if not item.is_new:
                continue

            if not data.case_id:
                raise ParameterException(message=f"第{item.sibling_index}条步骤新增失败, 参数[case_id]不允许为空")
            if not data.step_no:
                raise ParameterException(message=f"第{item.sibling_index}条步骤新增失败, 参数[step_no]不允许为空")
            if not data.step_type:
                raise ParameterException(message=f"第{item.sibling_index}条步骤新增失败, 参数[step_type]不允许为空")
            await _get_case_cached(case_cache, case_crud, data.case_id, on_error=True)
            if item.parent is None and item.parent_step_id is None and data.parent_step_id:
                item.parent_step_id = data.parent_step_id

    @staticmethod
    def _group_items_by_depth(items: List[_StepSaveItem]) -> List[List[_StepSaveItem]]:
        """按层级分组，保证父节点先于子节点写入。"""
        levels: Dict[int, List[_StepSaveItem]] = defaultdict(list)
        for item in items:
            levels[item.depth].append(item)
        return [levels[depth] for depth in sorted(levels)]

    async def _apply_step_updates(
            self,
            items: List[_StepSaveItem],
            steps_by_id: Dict[int, AutoTestStepModel],
            case_cache: Dict[int, AutoTestCaseModel],
            case_crud: AutoTestCaseCrud,
            effective_parent_map: Dict[int, Optional[int]],
    ) -> None:
        """批量更新当前层级的已有步骤。"""
        updates: List[Tuple[_StepSaveItem, Dict[str, Any]]] = []
        model_fields = set(AutoTestStepModel._meta.fields_map.keys())
        # 这些字段按树位置或载荷直接覆盖，无需比较旧值
        always_update_fields = {
            "parent_step_id", "branch_index", "step_is_skipped", "updated_user", "step_name", "step_no",
        }
        for item in items:
            if item.is_new:
                continue
            data = item.step_data
            parent_instance, final_parent_step_id = self._resolve_parent(item, steps_by_id)
            update_dict = self._build_update_dict(data, final_parent_step_id, item.branch_index)
            case_id = update_dict.get("case_id", item.instance.case_id)
            if "case_id" in update_dict:
                case = await _get_case_cached(case_cache, case_crud, case_id, on_error=False)
                if not case:
                    raise NotFoundException(message=(
                        f"第{item.sibling_index}步骤更新失败, "
                        f"根据(case_id={case_id})条件查询用例信息失败, 所属用例信息不存在"
                    ))
            self._validate_parent(
                item=item,
                parent_instance=parent_instance,
                final_parent_step_id=final_parent_step_id,
                case_id=case_id,
                steps_by_id=steps_by_id,
                effective_parent_map=effective_parent_map,
            )
            if "quote_case_id" in update_dict and update_dict["quote_case_id"]:
                await _get_case_cached(case_cache, case_crud, update_dict["quote_case_id"], on_error=True)
            self.fill_updated_user(update_dict)
            effective_update = {
                key: value for key, value in update_dict.items()
                if key in always_update_fields or (key in model_fields and getattr(item.instance, key, None) != value)
            }
            item.instance.update_from_dict(effective_update)
            item.instance.updated_time = datetime.datetime.now()
            item.parent_step_id = final_parent_step_id
            effective_parent_map[item.instance.id] = final_parent_step_id
            updates.append((item, effective_update))

        if not updates:
            return
        groups: Dict[Tuple[str, ...], List[AutoTestStepModel]] = defaultdict(list)
        for item, effective_update in updates:
            fields = tuple(sorted(set(effective_update.keys()) | {"updated_time"}))
            groups[fields].append(item.instance)
        for fields, instances in groups.items():
            try:
                await AutoTestStepModel.bulk_update(
                    instances,
                    fields=list(fields),
                    batch_size=_SAVE_UPDATE_BATCH_SIZE,
                )
            except Exception as e:
                first_item = updates[0][0]
                error_message = f"第{first_item.sibling_index}步骤更新失败, 请稍后重试"
                LOGGER.error(
                    f"{error_message}, 关键字段: [step_id={first_item.instance.id}, step_code={first_item.instance.step_code}]\n"
                    f"{traceback.format_exc()}"
                )
                raise DataBaseStorageException(message=error_message) from e

    async def _apply_step_creates(
            self,
            items: List[_StepSaveItem],
            steps_by_id: Dict[int, AutoTestStepModel],
            case_cache: Dict[int, AutoTestCaseModel],
            case_crud: AutoTestCaseCrud,
            effective_parent_map: Dict[int, Optional[int]],
    ) -> List[_StepSaveItem]:
        """批量新增当前层级的步骤，并回填数据库主键。"""
        new_items: List[_StepSaveItem] = []
        instances: List[AutoTestStepModel] = []
        for item in items:
            if not item.is_new:
                continue
            data = item.step_data
            await _get_case_cached(case_cache, case_crud, data.case_id, on_error=True)
            parent_instance, final_parent_step_id = self._resolve_parent(item, steps_by_id)
            self._validate_parent(
                item=item,
                parent_instance=parent_instance,
                final_parent_step_id=final_parent_step_id,
                case_id=data.case_id,
                steps_by_id=steps_by_id,
                effective_parent_map=effective_parent_map,
            )
            create_dict = self._build_create_dict(item, final_parent_step_id)
            self.fill_created_user(create_dict)
            instance = AutoTestStepModel(**create_dict)
            item.instance = instance
            item.parent_step_id = final_parent_step_id
            instances.append(instance)
            new_items.append(item)

        if not instances:
            return []
        try:
            await AutoTestStepModel.bulk_create(instances, batch_size=_SAVE_CREATE_BATCH_SIZE)
        except Exception as e:
            first_item = new_items[0]
            error_message = f"第{first_item.sibling_index}条步骤新增失败, 请稍后重试"
            LOGGER.error(
                f"{error_message}, 关键字段: [case_id={first_item.step_data.case_id}, "
                f"step_no={first_item.step_data.step_no}, step_type={first_item.step_data.step_type}]\n"
                f"{traceback.format_exc()}"
            )
            raise DataBaseStorageException(message=error_message) from e

        rows = await AutoTestStepModel.filter(
            step_code__in=[instance.step_code for instance in instances]
        ).only("id", "step_code").all()
        id_by_code = {row.step_code: row.id for row in rows}
        for item in new_items:
            created_id = id_by_code.get(item.instance.step_code)
            if not created_id:
                error_message = f"第{item.sibling_index}条步骤新增失败, 请稍后重试"
                LOGGER.error(error_message)
                raise DataBaseStorageException(message=error_message)
            item.instance.id = created_id
            effective_parent_map[created_id] = item.parent_step_id
        return new_items

    def _resolve_parent(
            self,
            item: _StepSaveItem,
            steps_by_id: Dict[int, AutoTestStepModel],
    ) -> Tuple[Optional[AutoTestStepModel], Optional[int]]:
        """按树位置解析父步骤实例与父步骤ID。"""
        if item.parent is not None:
            parent_instance = item.parent.instance
            if parent_instance is None:
                action = "新增" if item.is_new else "更新"
                raise NotFoundException(message=f"第{item.sibling_index}步骤{action}失败, 父级步骤不存在")
            return parent_instance, parent_instance.id
        if not item.parent_step_id:
            return None, None
        return steps_by_id.get(item.parent_step_id), item.parent_step_id

    def _validate_parent(
            self,
            item: _StepSaveItem,
            parent_instance: Optional[AutoTestStepModel],
            final_parent_step_id: Optional[int],
            case_id: int,
            steps_by_id: Dict[int, AutoTestStepModel],
            effective_parent_map: Dict[int, Optional[int]],
    ) -> None:
        """校验父步骤存在、同用例、类型合法且不构成环。"""
        if not final_parent_step_id:
            return
        if parent_instance is None:
            if item.is_new:
                raise NotFoundException(message=(
                    f"第{item.sibling_index}步骤新增失败, "
                    f"根据(step_id={final_parent_step_id})条件查询步骤信息失败, 父级步骤不存在"
                ))
            raise NotFoundException(message=(
                f"第{item.sibling_index}步骤更新失败, "
                f"根据(step_id={final_parent_step_id})条件查询步骤信息失败, 父级步骤信息不存在"
            ))
        if parent_instance.case_id != case_id:
            if item.is_new:
                raise DataAlreadyExistsException(message=(
                    f"父级步骤(case_id={parent_instance.case_id})和当前步骤(case_id={case_id})不一致"
                ))
            raise DataBaseStorageException(message=(
                f"第{item.sibling_index}步骤更新失败, "
                f"父级步骤(id={final_parent_step_id})和当前步骤(id={case_id})不一致"
            ))
        if parent_instance.step_type not in _ALLOWED_CHILDREN_STEP_TYPES:
            action = "新增" if item.is_new else "更新"
            raise ParameterException(message=(
                f"第{item.sibling_index}步骤{action}失败, "
                f"父级步骤(id={final_parent_step_id})的类型({parent_instance.step_type})不允许包含子步骤"
                f"(仅允许'循环结构'和'条件分支'类型的步骤包含子步骤)"
            ))
        if item.is_new:
            return
        step_id = item.instance.id
        if parent_instance.id == step_id:
            raise DataBaseStorageException(message=(
                f"第{item.sibling_index}步骤更新失败, "
                f"父级步骤(id={final_parent_step_id})和当前步骤(id={step_id})冲突, 不能将自身设置为父步骤"
            ))
        visited: Set[int] = set()
        current = final_parent_step_id
        while current:
            if current == step_id:
                raise DataBaseStorageException(message=(
                    f"第{item.sibling_index}步骤更新失败, "
                    f"父级步骤(id={final_parent_step_id})和当前步骤(id={step_id})冲突, 不能将自身设置为父步骤"
                ))
            if current in visited:
                break
            visited.add(current)
            if current in effective_parent_map:
                current = effective_parent_map[current]
            else:
                parent_step = steps_by_id.get(current)
                current = parent_step.parent_step_id if parent_step else None

    def _build_update_dict(
            self,
            step_data: AutoTestStepTreeUpdateItem,
            parent_step_id: Optional[int],
            branch_index: Optional[int],
    ) -> Dict[str, Any]:
        """生成步骤更新字段。"""
        update_dict = step_data.model_dump(
            exclude_none=True,
            exclude_unset=True,
            exclude={"id", "step_id", "case", "children", "quote_steps", "quote_case", "step_code", "branch_items"},
        )
        self.explicit_restored_null_fields(
            payload=step_data,
            update_dict=update_dict,
            field_names=STEP_CLEARABLE_JSON_FIELDS,
        )
        update_dict["step_is_skipped"] = bool(getattr(step_data, "step_is_skipped", False))
        update_dict["parent_step_id"] = parent_step_id
        if branch_index is not None:
            update_dict["branch_index"] = branch_index
        elif step_data.step_type == AutoTestStepType.IF:
            update_dict["branch_index"] = 0
        else:
            update_dict["branch_index"] = None
        if step_data.step_type == AutoTestStepType.IF and step_data.branch_items:
            update_dict["branch_items"] = [
                branch.model_dump(exclude={"branch_children"}) for branch in step_data.branch_items
            ]
            update_dict.pop("loop_conditions", None)
        return update_dict

    def _build_create_dict(
            self,
            item: _StepSaveItem,
            parent_step_id: Optional[int],
    ) -> Dict[str, Any]:
        """生成步骤新增字段。"""
        step_data = item.step_data
        create_dict = step_data.model_dump(
            exclude_none=True,
            exclude={"id", "step_id", "case", "children", "quote_steps", "quote_case", "step_code", "branch_items"},
        )
        create_dict["step_is_skipped"] = bool(getattr(step_data, "step_is_skipped", False))
        create_dict["parent_step_id"] = parent_step_id
        if item.branch_index is not None:
            create_dict["branch_index"] = item.branch_index
        elif step_data.step_type == AutoTestStepType.IF:
            create_dict["branch_index"] = 0
        else:
            create_dict["branch_index"] = None
        if step_data.step_type == AutoTestStepType.IF and step_data.branch_items:
            create_dict["branch_items"] = [
                branch.model_dump(exclude={"branch_children"}) for branch in step_data.branch_items
            ]
            create_dict.pop("loop_conditions", None)
        create_dict["step_code"] = unique_identify()
        return create_dict

    async def _copy_data_sources_for_new_steps(
            self,
            items: List[_StepSaveItem],
            case_cache: Dict[int, AutoTestCaseModel],
    ) -> None:
        """批量复制新增步骤的数据源，并回写步骤的数据源指针。"""
        targets = [item for item in items if item.step_data.data_source_id]
        if not targets:
            return
        source_ids = {item.step_data.data_source_id for item in targets}
        sources = await AutoTestDataSourceModel.filter(id__in=source_ids, state__not=1).all()
        source_map = {source.id: source for source in sources}

        records: List[Dict[str, Any]] = []
        record_items: List[_StepSaveItem] = []
        for item in targets:
            source = source_map.get(item.step_data.data_source_id)
            case = case_cache.get(item.instance.case_id)
            if source is None or case is None:
                self._clear_step_data_source(item.instance)
                continue
            record = {
                "case_id": item.instance.case_id,
                "case_code": case.case_code,
                "step_id": item.instance.id,
                "step_code": item.instance.step_code,
                "cache_key": make_cache_key(item.instance.case_id, item.instance.step_code),
                "dataset": source.dataset,
                "dataset_names": source.dataset_names or [],
                "dataframe": source.dataframe or [],
                "axis": source.axis,
                "file_name": None,
                "file_desc": None,
                "file_path": None,
                "file_hash": None,
                "data_source_code": unique_identify(),
            }
            self.fill_created_user(record, model=AutoTestDataSourceModel)
            records.append(record)
            record_items.append(item)

        new_by_code: Dict[str, AutoTestDataSourceModel] = {}
        if records:
            codes = [record["data_source_code"] for record in records]
            try:
                await AutoTestDataSourceModel.bulk_create(
                    [AutoTestDataSourceModel(**record) for record in records],
                    batch_size=_SAVE_CREATE_BATCH_SIZE,
                )
                rows = await AutoTestDataSourceModel.filter(data_source_code__in=codes).all()
                new_by_code = {row.data_source_code: row for row in rows}
            except Exception as e:
                LOGGER.error(f"批量复制步骤数据源失败, 将逐条重试: {e}\n{traceback.format_exc()}")
                for record, item in zip(records, record_items):
                    existing = await AutoTestDataSourceModel.filter(
                        data_source_code=record["data_source_code"]
                    ).first()
                    if existing is not None:
                        new_by_code[record["data_source_code"]] = existing
                        continue
                    try:
                        created = await AutoTestDataSourceModel.create(**record)
                        new_by_code[record["data_source_code"]] = created
                    except Exception as inner:
                        LOGGER.error(
                            f"复制步骤数据源失败(step_code={item.instance.step_code}, "
                            f"source_data_source_id={item.step_data.data_source_id}), "
                            f"错误描述: {inner}\n{traceback.format_exc()}"
                        )

        for record, item in zip(records, record_items):
            new_source = new_by_code.get(record["data_source_code"])
            if new_source is None:
                self._clear_step_data_source(item.instance)
            else:
                item.instance.data_source_id = new_source.id
        await AutoTestStepModel.bulk_update(
            [item.instance for item in targets],
            fields=["data_source_id", "data_source_name", "data_source_desc", "updated_time"],
            batch_size=_SAVE_UPDATE_BATCH_SIZE,
        )

    @staticmethod
    def _clear_step_data_source(instance: AutoTestStepModel) -> None:
        """清空步骤的数据源指针。"""
        instance.data_source_id = None
        instance.data_source_name = None
        instance.data_source_desc = None

    async def _cleanup_stale_branch_children(
            self,
            items: List[_StepSaveItem],
            retained_step_ids: Set[int],
            retained_step_codes: Set[str],
    ) -> None:
        """批量淘汰不在本次提交中的条件分支旧子步骤。"""
        if_ids = {
            item.instance.id for item in items
            if item.instance is not None
            and item.step_data.step_type == AutoTestStepType.IF
            and item.step_data.branch_items
        }
        if not if_ids:
            return
        saved_ids = {item.instance.id for item in items if item.instance is not None}
        saved_codes = {item.instance.step_code for item in items if item.instance is not None}
        exclude_ids = retained_step_ids | saved_ids
        exclude_codes = retained_step_codes | saved_codes
        query = self.model.filter(parent_step_id__in=if_ids)
        if exclude_ids:
            query = query.exclude(id__in=exclude_ids)
        if exclude_codes:
            query = query.exclude(step_code__in=exclude_codes)
        stale_rows = await query.values("id", "step_code", "case_id")
        if not stale_rows:
            return
        await self.model.filter(id__in=[row["id"] for row in stale_rows]).delete()
        await AutoTestDataSourceCrud().delete_step_data_sources(
            case_id=int(stale_rows[0]["case_id"] or 0),
            step_code_list=[row["step_code"] for row in stale_rows if row["step_code"]],
        )

    async def _build_save_result(self, items: List[_StepSaveItem]) -> Dict[str, Any]:
        """按树的保存顺序组装返回结果。"""
        success_detail: List[Dict[str, Any]] = []
        processed_step_codes: Dict[int, Set[str]] = {}
        created_count = 0
        updated_count = 0
        for item in items:
            instance = item.instance
            step_dict: Dict[str, Any] = {
                "step_no": item.step_data.step_no if item.step_data.step_no is not None else instance.step_no,
                "step_code": instance.step_code,
                "step_name": item.step_data.step_name if item.step_data.step_name is not None else instance.step_name,
            }
            step_dict["created"] = item.is_new
            step_dict["step_id"] = instance.id
            success_detail.append(step_dict)
            processed_step_codes.setdefault(instance.case_id, set()).add(instance.step_code)
            if item.is_new:
                created_count += 1
            else:
                updated_count += 1
        return {
            "created_count": created_count,
            "updated_count": updated_count,
            "process_detail": processed_step_codes,
            "success_detail": success_detail,
        }

    async def assert_step_no_unique(self, case_id: int) -> None:
        """
        断言同一用例下 step_no 全局唯一，重复即抛异常触发外层事务回滚。

        :param case_id: 用例主键ID
        :return: None
        :raises DataAlreadyExistsException: 同一用例下存在重复 step_no
        """
        # 只统计未软删（state≠1）步骤；整树保存中新增/更新可能瞬时重复（如节点互换 step_no），不在写入途中拦截
        step_nos: List[int] = await self.model.filter(
            case_id=case_id, state__not=1
        ).values_list("step_no", flat=True)
        seen: Set[int] = set()
        duplicates: Set[int] = set()
        for step_no in step_nos:
            if step_no in seen:
                duplicates.add(step_no)
            seen.add(step_no)
        if duplicates:
            error_message: str = f"用例(case_id={case_id})步骤序号重复, 重复的step_no={sorted(duplicates)}, 同一用例下步骤序号必须唯一"
            LOGGER.error(error_message)
            raise DataAlreadyExistsException(message=error_message)

    async def execute_single_case(
            self,
            case_id: int,
            report_type: AutoTestReportType,
            initial_variables: Optional[List[StepVariablesBase]] = None,
            steps_execute_config: Optional[Dict[str, StepsExecuteConfigBase]] = None,
            task_code: Optional[str] = None,
            batch_code: Optional[str] = None,
            dataset_name: Optional[str] = None,
            round_no: Optional[int] = None,
            preloaded_case: Optional[AutoTestCaseModel] = None,
            preloaded_tree: Optional[AutoTestCaseStepTreeLoadResult] = None,
            inherited_variables: Optional[List[StepVariablesBase]] = None,
            update_case_state: bool = True,
    ) -> Dict[str, Any]:
        """
        执行单个用例：引擎执行不持事务，报告、明细与用例状态单事务落库。

        :param case_id: 用例主键ID
        :param report_type: 报告类型枚举
        :param initial_variables: 任务级初始变量列表，每项含key、value、desc（字典项在此边界转为StepVariablesBase）
        :param steps_execute_config: 执行配置（key 为 step_id 或 @@步骤名，DB/Redis 多操作再拼 _@@序号）
        :param task_code: 任务标识代码，可选
        :param batch_code: 批次标识代码，可选
        :param dataset_name: 参数化执行时本次数据集名称，写入报告；数据由HTTP步骤执行器内查表获取
        :param round_no: 执行轮次(外层执行次数序号, 1起)，写入报告供执行历史按轮次下钻；单次执行为空
        :param preloaded_case: 调用方已查询的用例实例，传入时跳过用例查询(多轮执行复用)
        :param preloaded_tree: 调用方已加载的步骤树数据，传入时跳过步骤树查询(多轮执行复用)
        :param inherited_variables: 变量池传递模式下上一条数据源执行后的累积变量池，合并优先级最高(后者同名覆盖)
        :param update_case_state: 本轮事务内是否回写用例状态；多轮(执行次数×数据场景)调用方传False，待全部轮次结束后由调用方通过 finalize_case_execute_state 按全部轮次成功才成功的规则统一回写，防止最后一个数据场景覆盖中间失败结果
        :return: 含 success、total_steps/success_steps/failed_steps/passed_ratio、report_code、saved_to_database、case_id/case_code/case_name、case_ed_time、session_variables、session_transfer 的字典
        :raises ParameterException: 步骤树无任何可执行步骤
        :raises NotFoundException: 用例不存在（未预载时）
        :raises DataBaseStorageException: 报告或明细落库失败（整事务回滚）
        """
        if not initial_variables or not isinstance(initial_variables, list):
            LOGGER.info(f"初始化变量[initial_variables]为空或非列表类型")
            initial_variables = []

        case_crud = AutoTestCaseCrud()
        case_instance = (
            preloaded_case if preloaded_case is not None
            else await case_crud.get_by_id(case_id=case_id, on_error=True, state__not=1)
        )
        case_dict = await case_instance.to_dict(
            include_fields={"id", "case_code", "case_name"},
            replace_fields={"id": "case_id"}
        )
        LOGGER.info(f"查询用例[id={case_id}]成功, 结果: {case_dict}")

        # 变量池传递为用例级全局设置：从用例实例推导开关，供调用方决定是否串联累积池到下一条数据源
        session_transfer_enabled: bool = getattr(
            case_instance, "session_transfer", AutoTestSessionTransfer.DISABLE
        ) == AutoTestSessionTransfer.ENABLED

        load: AutoTestCaseStepTreeLoadResult = (
            preloaded_tree if preloaded_tree is not None else await self.get_case_tree(case_id)
        )
        tree_data_count: Dict[str, int] = load.step_counter.model_dump()
        if load.step_counter.total_steps == 0:
            error_message: str = f"查询步骤为空, 用例[id={case_id}]没有任何可执行的根步骤"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)

        LOGGER.info(f"查询用例[id={case_id}]步骤树数据成功, 结果: {tree_data_count}")

        def _merge_session_variables(*parts: List[StepVariablesBase]) -> List[StepVariablesBase]:
            """按 key 合并多段会话变量，后者覆盖前者；key 为空的项直接丢弃。"""
            merged: Dict[str, StepVariablesBase] = {}
            for part in parts:
                for it in part:
                    if it.key:
                        merged[it.key] = it
            return list(merged.values())

        # 会话变量按 用例 → 步骤树 → 初始变量 → 上一条累积池 合并，后者覆盖前者
        # 任务侧初始变量可能是字典，统一转为模型后再合并
        merge_all_variables: List[StepVariablesBase] = _merge_session_variables(
            step_variables_list_from_storage(getattr(case_instance, "session_variables", None)),
            AutoTestToolService.collect_session_variables(load.root_steps),
            step_variables_list_from_storage(initial_variables),
            list(inherited_variables or []),
        )
        LOGGER.info(f"检查用例[id={case_id}]步骤树数据规范成功, 收集会话变量成功")

        # 仅执行根步骤，避免重复执行子节点
        root_steps: List[AutoTestStepTreeUpdateItem] = [s for s in load.root_steps if s.parent_step_id is None]
        if not root_steps:
            error_message: str = f"获取用例[id={case_id}]根步骤失败, 没有任何可执行的根步骤"
            LOGGER.error(error_message)
            raise ParameterException(message=error_message)

        # 执行阶段不落库，报告、明细与用例状态在同一事务内写入
        engine = AutoTestStepExecutionEngine(save_report=True, task_code=task_code, batch_code=batch_code)
        results, logs, _, statistics, engine_session_variables, defer_create_report, pending_create_details = await engine.execute_case(
            case=case_dict,
            steps=root_steps,
            initial_variables=merge_all_variables,
            steps_execute_config=steps_execute_config,
            report_type=report_type,
            dataset_name=dataset_name,
        )
        # 轮次号由调用方(批次循环)传入后补入报告快照: 引擎不感知批次轮次结构
        if defer_create_report is not None and round_no:
            defer_create_report.round_no = round_no
        async with in_transaction():
            # 报告、明细与用例状态同事务，任一步失败整体回滚
            report_instance = await AutoTestReportCrud().create_report(report_in=defer_create_report)
            await AutoTestDetailCrud().create_details(details_in=list(pending_create_details or []))
            # 单次执行本轮直接回写用例状态；多轮执行(update_case_state=False)延迟到调用方聚合回写
            if update_case_state:
                await self.finalize_case_execute_state(
                    case_id=case_id,
                    success=statistics.get("failed_steps", 0) == 0,
                    case_last_time=defer_create_report.case_ed_time,
                )
        return {
            "success": statistics.get("failed_steps", 0) == 0,
            "total_steps": statistics.get("total_steps", 0),
            "success_steps": statistics.get("success_steps", 0),
            "failed_steps": statistics.get("failed_steps", 0),
            "passed_ratio": statistics.get("passed_ratio", 0.0),
            "report_code": report_instance.report_code,
            "saved_to_database": True,
            "case_id": case_id,
            "case_code": case_dict.get("case_code"),
            "case_name": case_dict.get("case_name"),
            # 用例结束时间：供多轮调用方聚合回写 case_last_time 取最后一轮快照
            "case_ed_time": defer_create_report.case_ed_time,
            # 执行后变量池(字典列表)：供变量池传递模式下串联下一条数据源；调用方消费后应剔除以免膨胀批量结果
            "session_variables": [v.model_dump() for v in (engine_session_variables or [])],
            # 用例级变量池传递开关：调用方据此决定是否将本条累积池串联给下一条数据源
            "session_transfer": session_transfer_enabled,
        }

    @classmethod
    async def finalize_case_execute_state(cls, case_id: int, success: bool, case_last_time: Optional[str] = None) -> None:
        """
        回写用例执行状态与最近执行时间（多轮执行的聚合口径）。

        :param case_id: 用例主键ID
        :param success: 本次执行是否成功（跨全部轮次聚合）
        :param case_last_time: 用例结束时间（取最后一轮报告快照）；为空取当前时间
        """
        datetime_now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        case_update_schema = AutoTestCaseUpdate(
            case_id=case_id,
            case_state=success,
            case_last_time=case_last_time or datetime_now,
        )
        await AutoTestCaseCrud().update_case(case_update_schema, scope=DataScope.system())

    @staticmethod
    def _aggregate_case_runs(
            case_id: int,
            case_results: List[Dict[str, Any]],
            *,
            case_ok: bool,
            empty_error: str,
    ) -> Dict[str, Any]:
        """
        将同一用例多轮执行结果汇总为统一字段。

        :param case_id: 用例主键ID
        :param case_results: 多轮执行结果列表
        :param case_ok: 用例整体是否成功
        :param empty_error: 轮次结果为空时的失败原因
        :return: 聚合后的单用例结果字典（含 execute_runs 实际轮次）
        """
        # 步数逐轮累加，成功率按累计步数重算；标识与报告号取最后一轮
        if not case_results:
            return {
                "case_id": case_id,
                "case_code": None,
                "case_name": None,
                "success": False,
                "error": empty_error,
                "saved_to_database": False,
                "execute_runs": 0,
                "total_steps": 0,
                "success_steps": 0,
                "failed_steps": 0,
                "passed_ratio": 0.0,
                "report_code": None,
            }
        last = case_results[-1]
        total_steps = sum(int(r.get("total_steps") or 0) for r in case_results)
        success_steps = sum(int(r.get("success_steps") or 0) for r in case_results)
        failed_steps = sum(int(r.get("failed_steps") or 0) for r in case_results)
        return {
            "case_id": last.get("case_id", case_id),
            "case_code": last.get("case_code"),
            "case_name": last.get("case_name"),
            "success": case_ok,
            "error": "",
            "saved_to_database": all(bool(r.get("saved_to_database")) for r in case_results),
            "execute_runs": len(case_results),
            "total_steps": total_steps,
            "success_steps": success_steps,
            "failed_steps": failed_steps,
            "passed_ratio": round(success_steps / total_steps * 100, 2) if total_steps > 0 else 0.0,
            "report_code": last.get("report_code"),
        }

    async def batch_execute_cases(
            self,
            case_ids: List[int],
            report_type: AutoTestReportType,
            initial_variables: Optional[List[StepVariablesBase]] = None,
            steps_execute_config: Optional[Dict[str, StepsExecuteConfigBase]] = None,
            cases_execute_config: Optional[Dict[str, Any]] = None,
            task_code: Optional[str] = None,
            dataset_enabled: bool = False,
            execute_mode: Optional[AutoTestTaskExecuteMode] = None,
            batch_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        批量执行多个用例并汇总成功失败与明细。

        :param case_ids: 用例主键ID列表
        :param report_type: 报告类型枚举
        :param initial_variables: 初始变量列表，每项含key、value、desc
        :param steps_execute_config: 全部用例共用的执行配置
        :param cases_execute_config: 按用例覆盖的执行配置（键为 case_id 的字符串或整数形式，支持 execute_count 与 steps_execute_config 两个字段，优先于 steps_execute_config）
        :param task_code: 任务标识代码，可选
        :param dataset_enabled: 任务级数据源全局开关；启用时各用例自动纳入其全部数据场景执行
        :param execute_mode: 任务执行模式(并行执行/串行执行)；为空或串行时用例间顺序执行，并行时用例间并发执行(用例内多轮仍串行)
        :param batch_code: 批次标识代码，可选；外部预生成传入时沿用，缺省自动生成
        :return: 含 batch_code、total_cases、success_cases、failed_cases、success_rate、results 的批次汇总字典
        """
        # 并行时用例间并发派发，其余顺序执行；用例内多轮始终串行
        if not initial_variables or not isinstance(initial_variables, list):
            initial_variables = []

        total_cases: int = len(case_ids)
        success_cases: int = 0
        failed_cases: int = 0
        results: List[Dict[str, Any]] = []
        LOGGER.info(f"{'= ' * 20}批量执行开始{'= ' * 20}")
        LOGGER.info(f"本次批量执行的用例ID列表: {case_ids}")
        batch_code: str = batch_code or f"{int(datetime.datetime.now().timestamp())}-{uuid.uuid4().hex.upper()}"
        cases_cfg_map: Dict[str, Any] = cases_execute_config if isinstance(cases_execute_config, dict) else {}

        # 枚举与存量字符串值等价比较；为空时按串行处理
        is_parallel: bool = execute_mode == AutoTestTaskExecuteMode.PARALLEL
        if is_parallel:
            # gather 保序，汇总结果顺序与串行一致
            results = list(await asyncio.gather(*[
                self._execute_one_case(
                    case_id=case_id,
                    report_type=report_type,
                    initial_variables=initial_variables,
                    steps_execute_config=steps_execute_config,
                    cases_cfg_map=cases_cfg_map,
                    task_code=task_code,
                    batch_code=batch_code,
                    dataset_enabled=dataset_enabled,
                ) for case_id in case_ids
            ]))
        else:
            for case_id in case_ids:
                results.append(await self._execute_one_case(
                    case_id=case_id,
                    report_type=report_type,
                    initial_variables=initial_variables,
                    steps_execute_config=steps_execute_config,
                    cases_cfg_map=cases_cfg_map,
                    task_code=task_code,
                    batch_code=batch_code,
                    dataset_enabled=dataset_enabled,
                ))
        for result in results:
            if result.get("success"):
                success_cases += 1
            else:
                failed_cases += 1

        LOGGER.info(f"{'= ' * 20}批量执行结束{'= ' * 20}")
        success_rate = round(success_cases / total_cases * 100, 2) if total_cases > 0 else 0.0
        return {
            "batch_code": batch_code,
            "total_cases": total_cases,
            "success_cases": success_cases,
            "failed_cases": failed_cases,
            "success_rate": success_rate,
            "results": results,
        }

    async def _run_case_rounds(
            self,
            case_id: int,
            report_type: AutoTestReportType,
            initial_variables: List[StepVariablesBase],
            steps_execute_config: Optional[Dict[str, StepsExecuteConfigBase]],
            task_code: Optional[str],
            batch_code: str,
            execute_count: int,
            dataset_names: List[str],
            preloaded_case: AutoTestCaseModel,
            preloaded_tree: AutoTestCaseStepTreeLoadResult,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """执行当前用例的全部轮次，返回每轮结果与空结果提示。"""
        case_results: List[Dict[str, Any]] = []
        # 下方三个分支的正常路径都至少执行一轮，empty_error 仅在异常空结果时进入汇总
        if dataset_names:
            # 总轮次 = 执行次数 × 数据源数；外层为轮次号, 与执行历史"第N次执行"下钻口径一致
            for round_no in range(1, execute_count + 1):
                # 变量池传递按轮次重置：累积范围仅限同一轮次内的多条数据源
                inherited_variables: List[StepVariablesBase] = []
                for ds_name in dataset_names:
                    one = await self.execute_single_case(
                        case_id=case_id,
                        initial_variables=initial_variables,
                        steps_execute_config=steps_execute_config,
                        report_type=report_type,
                        task_code=task_code,
                        batch_code=batch_code,
                        dataset_name=ds_name,
                        round_no=round_no,
                        preloaded_case=preloaded_case,
                        preloaded_tree=preloaded_tree,
                        inherited_variables=inherited_variables or None,
                        update_case_state=False,
                    )
                    # 串联决策读取本条执行返回的用例级开关，避免额外查询用例表
                    inherited_variables = (
                        step_variables_list_from_storage(one.get("session_variables"))
                        if one.get("session_transfer") else []
                    )
                    # 累积池已串联给下一条数据源，剔除后避免膨胀批量执行结果
                    one.pop("session_variables", None)
                    case_results.append(one)
                    LOGGER.info(
                        f"用例[id={case_id}]第[{round_no}/{execute_count}]次执行完成: "
                        f"[dataset={ds_name}, success={one.get('success', False)}]"
                    )
            empty_error = "未执行任何数据集"
        elif execute_count > 1:
            for run_idx in range(execute_count):
                one = await self.execute_single_case(
                    case_id=case_id,
                    initial_variables=initial_variables,
                    steps_execute_config=steps_execute_config,
                    report_type=report_type,
                    task_code=task_code,
                    batch_code=batch_code,
                    round_no=run_idx + 1,
                    preloaded_case=preloaded_case,
                    preloaded_tree=preloaded_tree,
                    update_case_state=False,
                )
                case_results.append(one)
                LOGGER.info(
                    f"用例[id={case_id}]第[{run_idx + 1}/{execute_count}]次执行完成: "
                    f"[success={one.get('success', False)}]"
                )
            empty_error = "未执行任何次数"
        else:
            case_results.append(await self.execute_single_case(
                case_id=case_id,
                initial_variables=initial_variables,
                steps_execute_config=steps_execute_config,
                report_type=report_type,
                task_code=task_code,
                batch_code=batch_code,
                round_no=1,
                preloaded_case=preloaded_case,
                preloaded_tree=preloaded_tree,
                update_case_state=False,
            ))
            empty_error = "未执行"

        return case_results, empty_error

    async def _execute_one_case(
            self,
            case_id: int,
            report_type: AutoTestReportType,
            initial_variables: List[StepVariablesBase],
            steps_execute_config: Optional[Dict[str, StepsExecuteConfigBase]],
            cases_cfg_map: Dict[str, Any],
            task_code: Optional[str],
            batch_code: str,
            dataset_enabled: bool,
    ) -> Dict[str, Any]:
        """
        执行单个用例的全部轮次并聚合为统一结果，轮次为执行次数乘数据场景。

        :param case_id: 用例主键ID
        :param report_type: 报告类型枚举
        :param initial_variables: 初始变量列表，每项含key、value、desc
        :param steps_execute_config: 全部用例共用的执行配置
        :param cases_cfg_map: 按case_id的执行配置映射，优先于steps_execute_config
        :param task_code: 任务标识代码，可选
        :param batch_code: 批次标识代码
        :param dataset_enabled: 任务级数据源全局开关
        :return: 单用例聚合结果字典（含 execute_runs 实际轮次）
        """
        try:
            # 用例级配置：键兼容 str/int 两种 case_id 写法；非 dict 视为未配置
            case_cfg = (cases_cfg_map.get(str(case_id)) or cases_cfg_map.get(case_id) or {})
            if not isinstance(case_cfg, dict):
                case_cfg = {}
            # 用例级步骤配置优先；缺省（None）才回落全局配置
            per_steps_cfg = case_cfg.get("steps_execute_config")
            if per_steps_cfg is None:
                per_steps_cfg = steps_execute_config
            # 显式空字典与缺省配置都表示无覆盖，不能继续向下游传递None
            per_steps_cfg = per_steps_cfg or {}
            # dataset_enabled为任务级全局开关(独立字段)：启用时各用例自动纳入其全部数据场景(去重，保持出现顺序)
            dataset_names = await _load_case_dataset_names(case_id) if dataset_enabled else []
            if not isinstance(dataset_names, list):
                dataset_names = []
            dataset_names = [str(x) for x in dataset_names if x is not None and str(x).strip()]

            raw_exec_count = case_cfg.get("execute_count", 1)
            try:
                execute_count = int(raw_exec_count)
            except (TypeError, ValueError):
                execute_count = 1
            # 执行次数限制在 1..9999，避免非法/极端配置放大轮次
            execute_count = max(1, min(execute_count, 9999))

            # 预载用例与步骤树各一次：同一用例多轮执行(执行次数×数据场景)复用，不再每轮重复加载
            preloaded_case = await AutoTestCaseCrud().get_by_id(case_id=case_id, on_error=True, state__not=1)
            preloaded_tree = await self.get_case_tree(case_id)

            LOGGER.info(
                f"==> 执行[id={case_id}]开始: "
                f"[execute_count={execute_count}, datasets={len(dataset_names)}]"
            )
            case_results, empty_error = await self._run_case_rounds(
                case_id=case_id,
                report_type=report_type,
                initial_variables=initial_variables,
                steps_execute_config=per_steps_cfg,
                task_code=task_code,
                batch_code=batch_code,
                execute_count=execute_count,
                dataset_names=dataset_names,
                preloaded_case=preloaded_case,
                preloaded_tree=preloaded_tree,
            )

            case_ok = bool(case_results) and all(r.get("success") for r in case_results)
            # 聚合回写：全部轮次成功才成功；case_last_time 取最后一轮报告快照
            await self.finalize_case_execute_state(
                case_id=case_id,
                success=case_ok,
                case_last_time=case_results[-1].get("case_ed_time") if case_results else None,
            )
            result = self._aggregate_case_runs(
                case_id=case_id,
                case_results=case_results,
                case_ok=case_ok,
                empty_error=empty_error,
            )
        except Exception as e:
            error_message: str = "执行用例失败, 请稍后重试"
            LOGGER.error(f"{error_message}, 关键字段: [case_id={case_id}]\n{traceback.format_exc()}")
            result = self._aggregate_case_runs(
                case_id=case_id,
                case_results=[],
                case_ok=False,
                empty_error=error_message,
            )
            # 异常兜底同样回写失败状态，避免用例停留在上一次的成功状态
            try:
                await self.finalize_case_execute_state(case_id=case_id, success=False)
            except Exception as finalize_error:
                LOGGER.error(f"用例[id={case_id}]异常兜底状态回写失败: {finalize_error}")
        LOGGER.info(f"==> 执行用例[id={case_id}]结束")
        return result
