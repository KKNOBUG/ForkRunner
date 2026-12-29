"""编排平台上传的JMeter脚本预览。"""

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from applications.autotest.dependencies import AutoTestServices
from applications.autotest.services.autotest_scope_guard import load_readable_project
from core.exceptions import ParameterException
from enums import AutoTestConfigNodeType
from services import DataScope
from .environment.matching import match_jmeter_environments
from .limits import JMX_MAX_BYTES
from .parser import import_jmeter_preview
from .tags import jmeter_tag_ids


async def validate_jmeter_import_target(
    case_project: int, case_tags: list[int], request_config_mode: str | None,
    scope: DataScope, services: AutoTestServices,
) -> None:
    """校验用户选择的脚本归属和执行配置。

    :param case_project: 所属应用
    :param case_tags: 用户选择的标签ID
    :param request_config_mode: 应用配置标识
    :param scope: 当前用户的数据权限范围
    :param services: 自动化测试服务
    :return: 无
    :raises NotFoundException: 应用不存在
    :raises NoPermissionException: 应用不可见
    :raises ParameterException: 标签或配置与目标应用不匹配

    单次调用，仅用于主干解耦，无复用意图
    """
    await load_readable_project(scope, case_project)
    if case_tags and not await services.tag_curd.get_by_ids(case_tags, state__not=1, tag_project=case_project):
        raise ParameterException(message="导入失败, 所选标签在目标应用中不可用")
    if request_config_mode and not await services.env_config_curd.exists(
        config_mode=request_config_mode, project_id=case_project, env_type=AutoTestConfigNodeType.APP, state=0,
    ):
        raise ParameterException(message="导入失败, 所选HTTP执行配置在目标应用中不可用")


async def preview_upload(
    file: UploadFile, case_project: int, case_tags: list[int] | None, request_config_mode: str | None,
    scope: DataScope, services: AutoTestServices,
) -> dict:
    """核对目标应用后解析JMX并匹配默认标签和环境。

    :param file: 上传的测试计划
    :param case_project: 所属应用
    :param case_tags: 用户选择的标签
    :param request_config_mode: 应用配置标识
    :param scope: 当前账号的数据范围
    :param services: 自动化资源服务
    :return: 候选脚本、转换提示和预览统计
    :raises ParameterException: 标签、配置或测试计划无效
    :raises NotFoundException: 应用不存在
    :raises NoPermissionException: 应用不可见
    """
    tags = case_tags or []
    await validate_jmeter_import_target(case_project, tags, request_config_mode, scope, services)
    if not tags:
        existing = await jmeter_tag_ids({case_project}, scope, services)
        if case_project in existing:
            tags = [existing[case_project]]
    content = await file.read(JMX_MAX_BYTES + 1)
    data = await run_in_threadpool(import_jmeter_preview, content, case_project, tags, request_config_mode)
    if request_config_mode is None and data["scripts"]:
        await match_jmeter_environments(data, case_project, scope, services)
    return data
