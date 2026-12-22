# -*- coding: utf-8 -*-

'''
    数据生成功能的HTTP接口层
    接受前端请求，调用服务，投递celery任务，把结果转换成统一的HTYP响应
'''

from __future__ import annotations

import hashlib#计算上传文档的哈希值
import os
import mimetypes#根据文件名推断下载文件类型
import traceback#记录完整异常堆栈
from datetime import datetime
from typing import Annotated, Any, Dict, List, Optional
from urllib.parse import quote#对下载文件名进行URL编码
from zoneinfo import ZoneInfo#统一时区

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from pydantic import ValidationError
from starlette.responses import StreamingResponse

from applications.data_generation.constants import MAX_DOCUMENT_SIZE
from applications.data_generation.dependencies import (
    DataGenerationApiServices,
    get_data_generation_api_services,
)
from applications.data_generation.schemas.autotest_data_generate_schema import (
    AutoTestDataGenerateTaskCreate,
    AutoTestDataGenerateTaskSelect,
)
from applications.data_generation.services.autotest_data_generate_service import (
    TestDataGenerationError,
)
from applications.data_generation.services.autotest_data_generate_file_utils import (
    generated_document_name,
)
from applications.data_generation.services.autotest_data_generate_request_snapshot_service import (
    build_request_body_snapshot,
    resolve_generation_request_step,
)
from applications.data_generation.services.autotest_data_generate_submission_common import (
    dispatch_and_load_task,
    remove_uploaded_file_safely,
    uploaded_file_storage_key,
)
from applications.data_generation.services.autotest_data_generate_record_service import (
    AutoTestDataGenerateRecordService,
    resolve_interface_document_path,
)
from applications.data_generation.services.autotest_data_generate_task_crud import AutoTestDataGenerateTaskCrud
from applications.data_generation.services.autotest_intelligent_task_submission_service import (
    AutoTestIntelligentTaskSubmissionService,
    IntelligentTaskSubmissionError,
)
from applications.autotest.services.autotest_data_source_service import DataSourceService
from applications.autotest.services.autotest_project_crud import AutoTestProjectCrud
from applications.data_generation.services.autotest_interface_document_parser import (
    InterfaceDocumentParseError,
    parse_interface_document,
)
from celery_scheduler.tasks.task_autotest_data_generate import dispatch_data_generate_task
from configure import LOGGER, PROJECT_CONFIG
from core.exceptions import NotFoundException, ParameterException
from core.responses import FailureResponse, NotFoundResponse, ParameterResponse, SuccessResponse
from enums import (
    AutoTestDataGenerateMode,
    AutoTestDataGenerateStatus,
    AutoTestInterfaceStyle,
    AutoTestReqArgsType,
)
from services import get_current_username
from services.file_transfer import FileTransfer

#数据生成模块的路由集合
autotest_data_generate = APIRouter()

# 案例名称和应用名会写入 XLSX 的 XML 文本节点。
_CaseDisplayName = Annotated[
    Optional[str],
    Form(max_length=255, pattern=r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]*$"),
]

_INTERFACE_TEMPLATE_FILES = {
    AutoTestInterfaceStyle.ESB: "ESB接口文档模板.xlsx",
    AutoTestInterfaceStyle.PROJECT: "项目接口文档模板.xlsx",
    AutoTestInterfaceStyle.INTEGRATION: "整合接口文档模板.xlsx",
}
_PLATFORM_LOAN_TEMPLATE_FILE = "平台贷模版.xlsx"

_GENERATION_MODE_NAMES = {
    AutoTestDataGenerateMode.NORMAL.value: "常规",
    AutoTestDataGenerateMode.INTELLIGENT.value: "智能",
}


def _format_time(value: Optional[datetime]) -> Optional[str]:
    if not value:
        return None
    display_time = value.astimezone(ZoneInfo("Asia/Shanghai")) if value.tzinfo else value
    return display_time.strftime("%Y-%m-%d %H:%M:%S")


def _serialize_task(task: Any) -> Dict[str, Any]:
    """将生成任务转换为列表及提交响应使用的展示数据。

    :param task: 包含生成方式、状态和文件名的任务记录；缺少方式时按常规生成处理。
    :return: 包含稳定方式取值与简短中文展示名的字典，不暴露报文或解析快照。
    """
    raw_generation_mode = getattr(
        task,
        "generation_mode",
        AutoTestDataGenerateMode.NORMAL,
    )
    generation_mode = str(
        getattr(raw_generation_mode, "value", raw_generation_mode) or ""
    )
    return {
        "task_id": task.id,
        "task_code": task.task_code,
        "generated_file_name": task.generated_file_name,
        "interface_file_name": task.interface_file_name,
        "generation_mode": generation_mode,
        "generation_mode_name": _GENERATION_MODE_NAMES.get(
            generation_mode,
            generation_mode,
        ),
        "task_status": task.task_status.value,
        "generated_count": task.generated_count,
        "created_time": _format_time(task.created_time),
        "finished_time": _format_time(task.finished_time),
        "error_message": task.error_message,
    }


def _download_response(file_path: str, file_name: str) -> StreamingResponse:
    if not os.path.isfile(file_path):
        raise NotFoundException(message=f"文件[{file_name}]不存在")
    content_type, _ = mimetypes.guess_type(file_name)
    return StreamingResponse(
        FileTransfer.iter_download_file_chunks(download_file=file_path, add_bom=False),
        media_type=content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(file_name)}"},
    )


def _resolve_template_file(file_name: str) -> tuple[str, str]:
    """在模板目录内定位固定文件名对应的工作簿。

    :param file_name: 服务端预设的模板文件名，不接受请求参数作为文件名。
    :return: 模板的规范化路径及用于下载响应的原始文件名。
    :raises ParameterException: 文件路径解析后超出模板目录。
    :raises NotFoundException: 模板文件尚未放入模板目录。
    """
    template_root = os.path.realpath(os.path.join(PROJECT_CONFIG.OUTPUT_DIR, "template"))
    file_path = os.path.realpath(os.path.join(template_root, file_name))
    if os.path.commonpath((template_root, file_path)) != template_root:
        raise ParameterException(message="接口文档模板路径不合法")
    if not os.path.isfile(file_path):
        raise NotFoundException(
            message=f"{file_name}不存在，请将模板上传至output/template目录"
        )
    return file_path, file_name


def _resolve_interface_template(interface_style: str) -> tuple[str, str]:
    """按接口样式定位常规生成的文档模板。

    :param interface_style: ESB、项目或整合接口的样式标识。
    :return: 对应模板的规范化路径及下载文件名。
    :raises ParameterException: 接口样式不受支持或模板路径不合法。
    :raises NotFoundException: 对应模板文件尚未放入模板目录。
    """
    try:
        style = AutoTestInterfaceStyle.normalize(interface_style)
    except ValueError as exc:
        raise ParameterException(
            message="接口样式仅支持esb、project或integration"
        ) from exc
    return _resolve_template_file(_INTERFACE_TEMPLATE_FILES[style])


@autotest_data_generate.post("/tasks_create", summary="创建测试数据生成任务")
async def create_task(
        case_id: int = Form(..., ge=1),
        step_id: int = Form(..., ge=1),
        step_code: str = Form(..., min_length=1, max_length=64),
        interface_style: str = Form(...),
        rule_codes: List[str] = Form(...),
        file: UploadFile = File(..., description="ESB、项目或整合接口文档，仅支持xlsx"),
        services: DataGenerationApiServices = Depends(get_data_generation_api_services),
        step_name: _CaseDisplayName = None,
        project_name: _CaseDisplayName = None,
):
    """校验常规任务并保存报文、文档及案例显示信息的快照，创建任务后投递 Celery。

    :param case_id: 接口文档所属的测试用例 ID。
    :param step_id: 当前脚本的请求步骤或引用接口步骤 ID。
    :param step_code: 用于确认步骤归属的步骤编码。
    :param interface_style: ESB、项目或整合接口的文档样式。
    :param rule_codes: 普通生成任务使用的规则编码列表。
    :param file: 用户上传的 XLSX 接口文档。
    :param services: 提供用例、步骤和任务 CRUD 的接口服务集合。
    :param step_name: 脚本编辑器中的归属步骤名称，未传时使用已保存的步骤名。
    :param project_name: 当前脚本所属应用的显示名称，未传时按脚本所属应用 ID 查询。
    :return: 创建结果的 HTTP 响应；解析失败时仍返回已记录的失败任务。

    任务创建前发生错误会清理上传文件；投递异常只有在任务已回写失败时
    才作为可查询的失败任务返回。
    """
    submitted_at = datetime.now(ZoneInfo("Asia/Shanghai"))
    original_name = os.path.basename(str(file.filename or "").strip())
    if not original_name.lower().endswith(".xlsx"):
        return ParameterResponse(message="接口文档仅支持.xlsx文件")

    file_path: Optional[str] = None
    task = None
    try:
        try:
            normalized_interface_style = AutoTestInterfaceStyle.normalize(interface_style)
        except ValueError as exc:
            raise ParameterException(
                message="接口样式仅支持esb、project或integration"
            ) from exc
        case, step = await DataSourceService.resolve_case_and_step(
            services,
            case_id=case_id,
            step_id=step_id,
            step_code=step_code,
        )
        request_step = await resolve_generation_request_step(services, case, step)
        raw_request_type = getattr(request_step, "request_args_type", None)
        request_type = str(
            getattr(raw_request_type, "value", raw_request_type) or ""
        ).strip()
        if (
                normalized_interface_style == AutoTestInterfaceStyle.INTEGRATION
                and request_type != AutoTestReqArgsType.XML.value
        ):
            raise ParameterException(message="只支持xml格式的报文")
        request_snapshot = build_request_body_snapshot(request_step)

        content = await file.read(MAX_DOCUMENT_SIZE + 1)
        await file.seek(0)
        if len(content) > MAX_DOCUMENT_SIZE:
            return ParameterResponse(
                message=f"接口文档大小不能超过{MAX_DOCUMENT_SIZE // 1024 // 1024}MB"
            )
        # 先解析内存内容，避免无效文档进入异步队列；任务创建后仍会将解析异常记录为失败。
        parsed_document = None
        parse_error = None
        try:
            document = parse_interface_document(
                content,
                normalized_interface_style.value,
            )
        except InterfaceDocumentParseError as exc:
            parse_error = exc
        else:
            # 常规任务下载时会重建工作簿，提交时固定名称可避免改名影响重新导出。
            application = (project_name or "").strip()
            if not application and case.case_project:
                project = await AutoTestProjectCrud().get_by_id(
                    project_id=case.case_project, state__not=1,
                )
                application = project.project_name if project else ""
            parsed_document = {
                **document,
                "case_context": {
                    "step_name": (step_name or "").strip() or step.step_name,
                    "project_name": application,
                },
            }

        destination = os.path.join(
            "autotest_data_generate",
            str(case_id),
            str(step.step_code),
        )
        ok, path_or_error = await FileTransfer.save_upload_file_chunks(
            upload_file=file,
            destination=destination,
            add_timestamp=True,
            check_filename=True,
            check_filetype=True,
            check_filesize=True,
            add_left_identifier=str(step.step_code),
            upload_file_size="tiny",
        )
        if not ok:
            return FailureResponse(message=f"接口文档上传失败: {path_or_error}")
        file_path = path_or_error
        storage_key = uploaded_file_storage_key(
            file_path,
            PROJECT_CONFIG.OUTPUT_UPLOAD_DIR,
        )

        task_in = AutoTestDataGenerateTaskCreate(
            case_id=case.id,
            step_id=step.id,
            step_code=step.step_code,
            interface_style=normalized_interface_style.value,
            rule_codes=rule_codes,
            request_snapshot=request_snapshot,
            interface_schema_snapshot=parsed_document,
            interface_file_name=original_name,
            interface_file_hash=hashlib.sha256(content).hexdigest(),
            interface_storage_key=storage_key,
            generated_file_name=generated_document_name(step.step_name, submitted_at),
            created_user=get_current_username(),
        )
        task = await services.data_generate_task_curd.create_task(task_in)
        if parse_error is not None:
            task = await services.data_generate_task_curd.mark_failure(
                task.id,
                str(parse_error),
                task_summary={"success": False, "error_type": type(parse_error).__name__},
            )
            return SuccessResponse(
                message="任务创建成功，接口文档解析失败",
                data=_serialize_task(task),
                total=1,
            )

        # 原先的无条件失败响应在任务尚未回写失败时会误报；现在核实持久化状态。
        task, dispatch_failed = await dispatch_and_load_task(
            task.id,
            services.data_generate_task_curd,
            dispatch_data_generate_task,
        )
        message = "任务创建成功，但异步任务投递失败" if dispatch_failed else "任务已提交"
        return SuccessResponse(message=message, data=_serialize_task(task), total=1)
    except (ValidationError, ParameterException, TestDataGenerationError) as exc:
        if task is None:
            remove_uploaded_file_safely(file_path, PROJECT_CONFIG.OUTPUT_UPLOAD_DIR)
        message = getattr(exc, "message", None) or str(exc)
        return ParameterResponse(message=message)
    except NotFoundException as exc:
        if task is None:
            remove_uploaded_file_safely(file_path, PROJECT_CONFIG.OUTPUT_UPLOAD_DIR)
        return NotFoundResponse(message=str(exc.message))
    except Exception as exc:
        if task is None:
            remove_uploaded_file_safely(file_path, PROJECT_CONFIG.OUTPUT_UPLOAD_DIR)
        LOGGER.error(f"创建数据生成任务失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="创建数据生成任务失败")


@autotest_data_generate.post("/tasks/intelligent_create", summary="创建智能测试数据生成任务")
async def create_intelligent_task(
        case_id: int = Form(..., ge=1),
        step_id: int = Form(..., ge=1),
        step_code: str = Form(..., min_length=1, max_length=64),
        scenario_file: UploadFile = File(..., description="智能生成场景规则文档，仅支持xlsx"),
        services: DataGenerationApiServices = Depends(get_data_generation_api_services),
):
    """校验上传的场景规则文档并创建智能生成任务，返回提交状态。

    :param case_id: 场景文档所属的测试用例 ID。
    :param step_id: 当前脚本的请求步骤或引用接口步骤 ID。
    :param step_code: 用于确认步骤归属的步骤编码。
    :param scenario_file: 用户上传的 XLSX 场景规则文档。
    :param services: 提供用例、步骤和任务 CRUD 的接口服务集合。
    :return: 任务提交结果；校验、查找或提交失败时返回对应错误响应。
    """
    try:
        result = await AutoTestIntelligentTaskSubmissionService().submit(
            case_id=case_id,
            step_id=step_id,
            step_code=step_code,
            scenario_file=scenario_file,
            services=services,
            created_user=get_current_username(),
        )
        message = (
            "智能生成任务创建成功，但异步任务投递失败"
            if result.dispatch_failed
            else "智能生成任务已提交"
        )
        return SuccessResponse(
            message=message,
            data=_serialize_task(result.task),
            total=1,
        )
    except (ValidationError, ParameterException, TestDataGenerationError) as exc:
        message = getattr(exc, "message", None) or str(exc)
        return ParameterResponse(message=message)
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except IntelligentTaskSubmissionError as exc:
        return FailureResponse(message=str(exc))
    except Exception as exc:
        LOGGER.error(
            f"创建智能生成任务失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}"
        )
        return FailureResponse(message="创建智能生成任务失败")


@autotest_data_generate.get("/records_list", summary="查询数据生成记录")
async def list_records(
        step_code: str = Query(..., min_length=1, max_length=64),
):
    """查询指定步骤最近五条数据生成任务并返回列表。

    :param step_code: 用于筛选任务的步骤编码。
    :return: 生成记录列表和总数；查询失败时返回对应错误响应。
    """
    try:
        selector = AutoTestDataGenerateTaskSelect(
            step_code=step_code,
        )
        tasks = await AutoTestDataGenerateTaskCrud().select_tasks(selector)
        return SuccessResponse(
            message="查询成功",
            data=[_serialize_task(task) for task in tasks],
            total=len(tasks),
        )
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"查询数据生成记录失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="查询数据生成记录失败")


@autotest_data_generate.get("/templates/{interface_style}_download", summary="下载接口文档模板")
async def download_interface_template(interface_style: str):
    """按接口样式定位预设模板并返回下载文件流。

    :param interface_style: ESB、项目或整合接口的样式标识。
    :return: 模板文件流；样式不支持或文件不存在时返回对应错误响应。
    """
    try:
        file_path, file_name = _resolve_interface_template(interface_style)
        return _download_response(file_path, file_name)
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"下载接口文档模板失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="下载接口文档模板失败")


@autotest_data_generate.get("/templates/intelligent/platform-loan_download", summary="下载平台贷场景文档模板")
async def download_platform_loan_template():
    """从模板目录下载平台贷场景文档模板，缺失时返回统一错误响应。

    :return: 模板文件流；文件不存在或读取失败时返回对应的错误响应。
    """
    try:
        file_path, file_name = _resolve_template_file(_PLATFORM_LOAN_TEMPLATE_FILE)
        return _download_response(file_path, file_name)
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"下载平台贷场景文档模板失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="下载平台贷场景文档模板失败")


@autotest_data_generate.get("/{task_id}/detail_get", summary="查询数据生成任务详情")
async def task_detail(task_id: int):
    """读取指定生成任务的详情和结果汇总。

    :param task_id: 待查询的数据生成任务 ID。
    :return: 任务详情；记录不存在或读取失败时返回对应错误响应。
    """
    try:
        detail = await AutoTestDataGenerateRecordService().detail(task_id)
        task = detail["task"]
        data = {
            **_serialize_task(task),
            "interface_style": task.interface_style,
            "rule_codes": task.rule_codes,
            "started_time": _format_time(task.started_time),
            "task_summary": detail["task_summary"],
        }
        return SuccessResponse(message="查询成功", data=data, total=1)
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"查询数据生成任务详情失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="查询数据生成任务详情失败")


@autotest_data_generate.get("/{task_id}/refresh_get", summary="刷新单条数据生成任务")
async def refresh_task(task_id: int):
    """重新读取单条任务的最新状态，不触发任务重新执行。

    :param task_id: 待刷新的数据生成任务 ID。
    :return: 最新任务摘要；记录不存在或读取失败时返回对应错误响应。
    """
    try:
        task = await AutoTestDataGenerateTaskCrud().get_by_id(task_id, on_error=True, state__not=1)
        return SuccessResponse(message="刷新成功", data=_serialize_task(task), total=1)
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"刷新数据生成任务失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="刷新数据生成任务失败")


@autotest_data_generate.post("/{task_id}/apply_update", summary="应用生成结果到数据编辑")
async def apply_task(
        task_id: int,
        services: DataGenerationApiServices = Depends(get_data_generation_api_services),
):
    """将成功任务生成的场景追加到数据编辑的数据源。

    :param task_id: 待应用的数据生成任务 ID。
    :param services: 提供步骤和数据源 CRUD 的接口服务集合。
    :return: 更新后的数据源矩阵；目标数据源不存在时先创建，失败时返回对应错误响应。
    """
    try:
        instance = await AutoTestDataGenerateRecordService().apply(task_id, services)
        return SuccessResponse(
            message="应用成功，全部生成场景已追加到数据编辑",
            data={
                "data_source_id": instance.id,
                "case_id": instance.case_id,
                "step_id": instance.step_id,
                "step_code": instance.step_code,
                "dataset_names": instance.dataset_names,
                # 直接返回本次持久化后的矩阵，前端无需再发起一次可能与页面
                # 其他查询竞争的刷新请求；矩阵列/行顺序即应用后的最终顺序。
                "dataframe": instance.dataframe,
                "axis": instance.axis,
            },
            total=1,
        )
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"应用数据生成任务失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="应用数据生成任务失败")


@autotest_data_generate.delete("/{task_id}_delete", summary="删除数据生成记录")
async def delete_task(task_id: int):
    """软删除指定生成任务，拒绝删除正在执行的任务。

    :param task_id: 待删除的数据生成任务 ID。
    :return: 已删除的任务 ID；任务进行中、不存在或删除失败时返回对应错误响应。
    """
    try:
        crud = AutoTestDataGenerateTaskCrud()
        task = await crud.get_by_id(task_id, on_error=True, state__not=1)
        if task.task_status == AutoTestDataGenerateStatus.IN_PROGRESS:
            return ParameterResponse(message="进行中的数据生成任务不能删除")
        await crud.delete_task(task.id)
        return SuccessResponse(message="删除成功", data={"task_id": task.id}, total=1)
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"删除数据生成任务失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="删除数据生成任务失败")


@autotest_data_generate.get("/{task_id}/generated-document_download", summary="下载数据生成文档")
async def download_generated_document(task_id: int):
    """定位或导出成功任务的生成文档并返回下载文件流。

    :param task_id: 待下载文档的数据生成任务 ID。
    :return: 生成文档文件流；任务未成功、文件不存在或导出失败时返回对应错误响应。
    """
    try:
        service = AutoTestDataGenerateRecordService()
        exported = await service.ensure_generated_file(task_id)
        return _download_response(exported.file_path, exported.file_name)
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"下载数据生成文档失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="下载数据生成文档失败")


@autotest_data_generate.get("/{task_id}/interface-document_download", summary="下载接口文档")
async def download_interface_document(task_id: int):
    """按任务 ID 定位上传时保存的接口文档并返回下载文件流。

    :param task_id: 原始接口文档所属的数据生成任务 ID。
    :return: 接口文档文件流；任务或文件不存在时返回对应错误响应。
    """
    try:
        task = await AutoTestDataGenerateTaskCrud().get_by_id(task_id, on_error=True, state__not=1)
        file_path = resolve_interface_document_path(task.interface_storage_key)
        return _download_response(file_path, task.interface_file_name)
    except NotFoundException as exc:
        return NotFoundResponse(message=str(exc.message))
    except ParameterException as exc:
        return ParameterResponse(message=str(exc.message))
    except Exception as exc:
        LOGGER.error(f"下载接口文档失败, 错误类型={type(exc).__name__}\n{traceback.format_exc()}")
        return FailureResponse(message="下载接口文档失败")
