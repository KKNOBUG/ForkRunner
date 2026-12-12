# -*- coding: utf-8 -*-
from fastapi import APIRouter

from enums import ResourceTag
from .autotest_case_transfer_view import autotest_case_transfer
from .autotest_case_view import autotest_case
from .autotest_data_source_view import autotest_data_source
from .autotest_datagram_diff_view import datagram_diff_router
from .autotest_detail_view import autotest_detail
from .autotest_env_config_view import autotest_env_config
from .autotest_env_view import autotest_env
from .autotest_http_xml_test_view import autotest_http_xml_test
from .autotest_jmeter_import_view import autotest_jmeter_import
from .autotest_mcp_capture_view import capture_router
from .autotest_mcp_publication_view import autotest_mcp_publication
from ..mcp.operation_native import router as mcp_step_router, task_router as mcp_task_router
from .autotest_open_api_step_view import autotest_open_api_step
from .autotest_project_view import autotest_project
from .autotest_report_view import autotest_report
from .autotest_step_view import autotest_step
from .autotest_tag_view import autotest_tag
from .autotest_task_view import autotest_task, autotest_task_public
from .autotest_tcp_test_view import autotest_tcp_test
from .autotest_tool_view import autotest_tool

autotest = APIRouter()

# tags 取 ResourceTag.xx.desc 唯一事实源
autotest.include_router(autotest_case, prefix="/case", tags=[ResourceTag.CASE.desc])
autotest.include_router(autotest_jmeter_import, prefix="/case", tags=[ResourceTag.CASE.desc])
autotest.include_router(capture_router, prefix="/mcp/capture", tags=[ResourceTag.CASE.desc])
autotest.include_router(autotest_mcp_publication, prefix="/mcp/publication", tags=[ResourceTag.CASE.desc])
autotest.include_router(mcp_step_router, prefix="/mcp_runtime", tags=[ResourceTag.STEP.desc])
autotest.include_router(mcp_task_router, prefix="/mcp_runtime", tags=[ResourceTag.TASK.desc])
autotest.include_router(autotest_case_transfer, prefix="/case/transfer", tags=[ResourceTag.CASE.desc])
autotest.include_router(autotest_step, prefix="/step", tags=[ResourceTag.STEP.desc])
autotest.include_router(autotest_open_api_step, prefix="/step", tags=[ResourceTag.STEP.desc])
autotest.include_router(autotest_report, prefix="/report", tags=[ResourceTag.REPORT.desc])
autotest.include_router(autotest_detail, prefix="/detail", tags=[ResourceTag.DETAIL.desc])
autotest.include_router(autotest_project, prefix="/project", tags=[ResourceTag.PROJECT.desc])
autotest.include_router(autotest_env, prefix="/env", tags=[ResourceTag.ENV.desc])
autotest.include_router(autotest_env_config, prefix="/config", tags=[ResourceTag.ENV_CONFIG.desc])
autotest.include_router(autotest_tag, prefix="/tag", tags=[ResourceTag.TAG.desc])
autotest.include_router(autotest_task, prefix="/task", tags=[ResourceTag.TASK.desc])
autotest.include_router(autotest_tool, prefix="/tool", tags=[ResourceTag.TOOL.desc])
autotest.include_router(autotest_data_source, prefix="/data_source", tags=[ResourceTag.DATASET.desc])
autotest.include_router(autotest_http_xml_test, prefix="/http_xml_test", tags=[ResourceTag.DEBUG.desc])
autotest.include_router(datagram_diff_router, prefix="/datagram_diff", tags=[ResourceTag.HTTP_COMPARE.desc])

# 公开路由蓝图：无需用户认证的入口
autotest_public = APIRouter()
autotest_public.include_router(autotest_tcp_test, prefix="/tcp_test", tags=[ResourceTag.DEBUG.desc])
autotest_public.include_router(autotest_task_public, prefix="/task", tags=[ResourceTag.TASK.desc])
