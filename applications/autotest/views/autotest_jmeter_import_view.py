import traceback
from pathlib import PurePath
from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile
from pydantic import PositiveInt
from starlette.concurrency import run_in_threadpool
from tortoise.exceptions import OperationalError

from applications.autotest.dependencies import AutoTestServices, DependAutoTestServices
from applications.autotest.schemas.autotest_jmeter_import_schema import JmeterPreviewResponse
from applications.autotest.services.autotest_jmeter_environment import match_jmeter_environments
from applications.autotest.services.autotest_jmeter_import import (
    JMX_MAX_BYTES,
    import_jmeter_preview,
    validate_jmeter_import_target,
)
from applications.autotest.services.autotest_jmeter_tag import jmeter_tag_ids
from configure import LOGGER
from core.exceptions import NotFoundException, ParameterException
from core.responses import BaseResponse, FailureResponse, NotFoundResponse, SuccessResponse
from services import DataScope, DependTagScope


autotest_jmeter_import = APIRouter()


@autotest_jmeter_import.post(
    "/import_jmeter_preview",
    summary="导入JMeter脚本预览",
    description="上传一个JMX测试计划并按线程组生成用户脚本草稿。确认转换提示后，"
                "将选中草稿的case和steps提交至POST /yk/autotest/step/update_or_create_tree保存。",
    response_model=JmeterPreviewResponse,
)
async def preview_jmeter_script(
        request: Request,
        file: Annotated[UploadFile, File(description="JMeter测试计划文件，扩展名为.jmx，最大8 MiB")],
        case_project: Annotated[PositiveInt, Form(description="目标应用ID")],
        case_tags: Annotated[list[PositiveInt] | None, Form(description="用户脚本标签，可重复提交同名表单项")] = None,
        request_config_mode: Annotated[str | None, Form(
            min_length=1, max_length=64,
            description="指定配置标识时用于HTTP及TCP请求，HTTP保留绝对地址。未指定时按地址匹配当前应用的唯一可用配置，未命中可在保存前补选。",
        )] = None,
        scope: DataScope = DependTagScope,
        services: AutoTestServices = DependAutoTestServices,
) -> BaseResponse:
    """
    将上传的JMeter测试计划转换为可供确认的用户脚本。

    :param request: 当前请求
    :param file: 测试计划文件
    :param case_project: 目标应用ID
    :param case_tags: 用户脚本标签ID列表
    :param request_config_mode: HTTP及TCP请求环境配置标识
    :param scope: 当前用户的数据权限范围
    :param services: 自动化测试服务
    :return: 候选脚本及其来源、转换提示和统计信息
    """
    try:
        if PurePath(file.filename or "").suffix.lower() != ".jmx":
            raise ParameterException(message="导入失败, 请选择.jmx文件")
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
    except NotFoundException:
        LOGGER.error(f"导入JMeter脚本失败, case_project={case_project}\n{traceback.format_exc()}")
        return NotFoundResponse(message=f"未找到[id={case_project}]的应用记录，请稍后重试")
    except ParameterException as exc:
        LOGGER.error(f"导入JMeter脚本失败, case_project={case_project}\n{traceback.format_exc()}")
        return FailureResponse(message=exc.message)
    except (OSError, OperationalError):
        LOGGER.error(f"导入JMeter脚本异常, case_project={case_project}\n{traceback.format_exc()}")
        return FailureResponse(message="暂时无法导入JMeter脚本，请稍后重试")
    # 草稿含原始请求报文，审计记录保留转换计数即可。
    request.state.audit_response_data = data["summary"]
    return SuccessResponse(message="JMeter脚本转换完成", data=data)
