"""注册MCP平台接口并保持原有路径和权限依赖。"""

from fastapi import APIRouter, FastAPI

from enums import ResourceTag
from services import DependAuth, DependPermission
from ..route_policy import AUTOTEST_PREFIX, CAPTURE_PREFIX, RUNTIME_PREFIX
from ..operation_native import router as step_router, task_router
from .autotest_jmeter_import_view import autotest_jmeter_import
from .autotest_mcp_capture_view import capture_router
from .autotest_mcp_identity_view import identity_router
from .autotest_mcp_publication_view import autotest_mcp_publication


def register_mcp_routers(app: FastAPI) -> None:
    """将MCP接口按原有鉴权方式接入平台。

    :param app: 平台应用
    :return: 无
    """
    router = APIRouter(prefix=AUTOTEST_PREFIX, dependencies=[DependPermission])
    router.include_router(autotest_jmeter_import, prefix="/case", tags=[ResourceTag.CASE.desc])
    router.include_router(capture_router, prefix=CAPTURE_PREFIX, tags=[ResourceTag.CASE.desc])
    router.include_router(autotest_mcp_publication, prefix="/mcp/publication", tags=[ResourceTag.CASE.desc])
    router.include_router(step_router, prefix=RUNTIME_PREFIX, tags=[ResourceTag.STEP.desc])
    router.include_router(task_router, prefix=RUNTIME_PREFIX, tags=[ResourceTag.TASK.desc])
    app.include_router(router)
    app.include_router(identity_router, prefix=AUTOTEST_PREFIX + "/mcp/identity",
                       tags=[ResourceTag.CASE.desc], dependencies=[DependAuth])
