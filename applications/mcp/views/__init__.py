"""注册MCP平台接口并保持原有权限依赖。"""

from fastapi import APIRouter, FastAPI

from enums import ResourceTag
from services import DependAuth, DependPermission
from ..route_policy import CAPTURE_PREFIX, IMPORT_PREFIX, MCP_PREFIX, PUBLICATION_PREFIX, RUNTIME_PREFIX
from .execution_view import step_router
from .task_view import task_router
from .jmeter_import_view import autotest_jmeter_import
from .capture_view import capture_router
from .identity_view import identity_router
from .publication_view import autotest_mcp_publication


def register_mcp_routers(app: FastAPI) -> None:
    """将MCP接口按原有鉴权方式接入平台。

    :param app: 平台应用
    :return: 无
    """
    router = APIRouter(prefix=MCP_PREFIX, dependencies=[DependPermission])
    router.include_router(autotest_jmeter_import, prefix=IMPORT_PREFIX, tags=[ResourceTag.CASE.desc])
    router.include_router(capture_router, prefix=CAPTURE_PREFIX, tags=[ResourceTag.CASE.desc])
    router.include_router(autotest_mcp_publication, prefix=PUBLICATION_PREFIX, tags=[ResourceTag.CASE.desc])
    router.include_router(step_router, prefix=RUNTIME_PREFIX, tags=[ResourceTag.STEP.desc])
    router.include_router(task_router, prefix=RUNTIME_PREFIX, tags=[ResourceTag.TASK.desc])
    app.include_router(router)
    app.include_router(identity_router, prefix=MCP_PREFIX + "/identity",
                       tags=[ResourceTag.CASE.desc], dependencies=[DependAuth])
