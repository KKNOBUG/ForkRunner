"""第三方单接口导入事务。"""

import traceback
from typing import Any

from tortoise.exceptions import IntegrityError, OperationalError
from tortoise.transactions import in_transaction

from applications.autotest.dependencies import AutoTestServices
from applications.autotest.models.autotest_case_model import AutoTestCaseModel
from applications.autotest.schemas.autotest_case_schema import AutoTestCaseCreate
from applications.autotest.schemas.autotest_env_config_schema import AutoTestEnvConfigCreate
from applications.autotest.schemas.autotest_integration_schema import ImportInterface, ImportReceipt, IntegrationImport
from applications.autotest.schemas.autotest_step_schema import AutoTestStepCreate
from applications.autotest.schemas.autotest_tag_schema import AutoTestTagCreate
from applications.autotest.services.autotest_data_source_service import DataSourceService
from applications.autotest.services.autotest_integration_dataset import build_datasets, request_step
from applications.autotest.services.autotest_runtime.builtin_variables import strip_host_scheme
from applications.autotest.services.autotest_scope_guard import assert_parent_readable
from applications.user.services.user_crud import UserCrud
from configure import LOGGER
from core.exceptions import DataAlreadyExistsException, DataBaseStorageException, NotFoundException, ParameterException
from enums import AutoTestCaseAttr, AutoTestCaseType, AutoTestConfigNodeType, AutoTestStepType, ResourceTag
from services import DataScope

APP = AutoTestConfigNodeType.APP


class IntegrationService:
    """按白名单账号权限导入应用下的公共接口与脚本。"""

    def __init__(self, services: AutoTestServices, scope: DataScope) -> None:
        """绑定当前请求的服务与权限。

        :param services: 自动化服务
        :param scope: 用例数据范围
        :return: 无返回值
        """
        self.services = services
        self.scope = scope

    async def project_id(self, mark: str) -> int:
        """根据应用标识唯一确定可读应用。

        :param mark: 应用标识
        :return: 应用主键
        :raises NotFoundException: 应用不存在
        :raises ParameterException: 应用标识不唯一
        """
        projects = await self.services.project_curd.model.filter(state=0, project_mark__iexact=mark).limit(2)
        if not projects:
            raise NotFoundException(message=f"未找到所属应用[{mark}]")
        if len(projects) != 1:
            raise ParameterException(message=f"应用标识[{mark}]对应多个应用")
        project = projects[0]
        await assert_parent_readable(self.scope, ResourceTag.PROJECT.value, project, "应用")
        return project.id

    async def config_mode(self, project_id: int, template: ImportInterface) -> str:
        """复用环境管理入口创建或恢复APP环境及配置。

        :param project_id: 应用主键
        :param template: 接口模板
        :return: 配置逻辑标识
        :raises ParameterException: 已有配置地址不一致
        """
        env = await self.services.env_curd.get_bind_by_env_name(project_id, template.env_name, APP)
        config = None
        if env:
            await assert_parent_readable(self.scope, ResourceTag.ENV.value, env, "环境")
            config = await self.services.env_config_curd.model.filter(
                env_bind_id=env.id, config_name__iexact=template.config_name, state=0
            ).first()
        if config:
            await assert_parent_readable(self.scope, ResourceTag.ENV_CONFIG.value, config, "环境配置")
            host = strip_host_scheme(config.config_host).rstrip("/")
            if host != str(template.ip) or config.config_port != str(template.port):
                raise ParameterException(message=f"配置[{template.config_name}]的 IP 或端口与已有配置不一致")
        else:
            config = await self.services.env_config_curd.create_config(
                AutoTestEnvConfigCreate(
                    project_id=project_id, env_type=APP, env_name=template.env_name,
                    config_name=template.config_name, config_host=str(template.ip), config_port=str(template.port),
                ),
                scope=await self.scope.for_tag(ResourceTag.ENV_CONFIG.value),
            )
        return config.config_mode

    async def tag_id(self, project_id: int, template: ImportInterface) -> int:
        """按应用和两级标签匹配或新增脚本标签。

        :param project_id: 应用主键
        :param template: 接口模板
        :return: 标签主键
        """
        key = AutoTestTagCreate(tag_project=project_id, tag_mode=template.tag_mode, tag_name=template.tag_name)
        tag = await self.services.tag_curd.model.filter(**key.model_dump(exclude_unset=True), state=0).first()
        if tag:
            await assert_parent_readable(self.scope, ResourceTag.TAG.value, tag, "标签")
        else:
            tag = await self.services.tag_curd.create_tag(key, await self.scope.for_tag(ResourceTag.TAG.value))
        return tag.id

    async def create_script(self, public: AutoTestCaseModel, owner: str, tag_id: int, attr: AutoTestCaseAttr,
                            dataset: dict[str, Any]) -> int:
        """写入用户脚本并将场景绑定到引用步骤。

        :param public: 被引用的公共接口
        :param owner: 脚本归属人工号
        :param tag_id: 标签主键
        :param attr: 正反案例属性
        :param dataset: 平台数据源创建参数
        :return: 写入的场景数
        """
        script = await self.services.case_curd.create_import_case(
            AutoTestCaseCreate(
                case_name=f"{public.case_name}-{attr.value}", case_type=AutoTestCaseType.PRIVATE_SCRIPT,
                case_attr=attr, case_tags=[tag_id], case_project=public.case_project,
            ), owner, self.scope,
        )
        quote = AutoTestStepCreate(
            case_id=script.id, step_no=1, step_type=AutoTestStepType.QUOTE_PUBLIC_API,
            step_name=public.case_name, quote_case_id=public.id,
        )
        step = await self.services.step_curd.create(quote.model_dump(exclude_none=True))
        source = await self.services.data_source_curd.create_data_sources_from_parsed(
            case_id=script.id, case_code=script.case_code, step_id=step.id, step_code=step.step_code,
            file_name=script.case_name, **dataset,
        )
        await DataSourceService.sync_step_data_source_meta(
            self.services, case_id=script.id, step_code=step.step_code, data_source_id=source.id,
            file_name=source.file_name, file_desc=source.file_desc,
        )
        return len(source.dataset_names)

    async def import_one(self, payload: IntegrationImport) -> ImportReceipt:
        """在一次事务中导入公共接口及所有非空场景分组。

        :param payload: 导入报文
        :return: 导入回执
        :raises NotFoundException: 归属人不存在或已停用
        :raises DataAlreadyExistsException: 资源名称冲突
        :raises DataBaseStorageException: 数据库操作失败
        """
        template = payload.interface
        try:
            owner = await UserCrud().get_by_username(payload.created_user, state=0)
            if not owner:
                raise NotFoundException(message=f"接口和脚本归属人工号[{payload.created_user}]不存在或已停用")
            project_id = await self.project_id(template.PASO)
            request = request_step(template)
            datasets = await build_datasets(template, request, payload.cases)
            positive = negative = 0
            async with in_transaction():
                public = await self.services.case_curd.create_import_case(
                    AutoTestCaseCreate(case_project=project_id, case_name=template.interface_name,
                                       case_type=AutoTestCaseType.PUBLIC_API),
                    payload.created_user, self.scope,
                )
                mode = await self.config_mode(project_id, template)
                tag_id = await self.tag_id(project_id, template)
                request.case_id = public.id
                request.request_project_id = project_id
                request.request_config_mode = mode
                await self.services.step_curd.create(request.model_dump(exclude_none=True))
                if data := datasets.get(AutoTestCaseAttr.TRUE_CASE):
                    positive = await self.create_script(public, payload.created_user, tag_id, AutoTestCaseAttr.TRUE_CASE, data)
                if data := datasets.get(AutoTestCaseAttr.FALSE_CASE):
                    negative = await self.create_script(public, payload.created_user, tag_id, AutoTestCaseAttr.FALSE_CASE, data)
        except (IntegrityError, OperationalError) as exc:
            LOGGER.error(f"导入接口失败, PASO={template.PASO}, name={template.interface_name}\n{traceback.format_exc()}")
            if isinstance(exc, IntegrityError):
                raise DataAlreadyExistsException(message="接口、脚本或关联配置重复") from exc
            raise DataBaseStorageException(message="暂时无法导入接口，请稍后重试") from exc
        return ImportReceipt(
            code="000000", message="导入成功", interface_count=1, script_count=len(datasets),
            positive_case_count=positive, negative_case_count=negative,
        )
