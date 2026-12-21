"""将用户选中的既有调试响应交给同账号的脚本草稿。"""

import json
import time

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue, PositiveInt

from applications.autotest.dependencies import AutoTestServices, DependAutoTestServices
from applications.mcp.draft_rules import redact
from applications.mcp.route_policy import CAPTURE_CREATE
from applications.mcp.store import user_store
from core.exceptions import NoPermissionException
from core.responses import BaseResponse, FailureResponse, SuccessResponse
from services import DataScope, DependTagScope

capture_router = APIRouter()


class CaptureBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: JsonValue = None
    headers: dict[str, str] = Field(default_factory=dict)
    status: int = Field(ge=100, le=599)


class CaptureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: PositiveInt
    response: CaptureBody


@capture_router.post(CAPTURE_CREATE, summary="新增脚本响应样例", response_model=None)
async def create_capture(
    body: CaptureInput,
    request: Request,
    services: AutoTestServices = DependAutoTestServices,
    scope: DataScope = DependTagScope,
) -> BaseResponse:
    """将选中响应保存为当前账号可引用的短期样例。

    :param body: 页面选择的响应
    :param request: 已认证请求
    :param services: 自动化资源服务
    :param scope: 资源数据范围
    :return: 样例引用和时效
    """
    project = await services.project_curd.get_by_id(project_id=body.project_id, on_error=True, state__not=1)
    await scope.load_owners([project.created_user])
    if not scope.can_read(project.created_user):
        raise NoPermissionException(message="新增失败, 应用超出当前数据范围")
    sample = redact(body.response.model_dump(exclude_unset=True))
    if len(json.dumps(sample, ensure_ascii=False).encode()) > 262144:
        return FailureResponse(message="新增失败, 响应样例超过256 KiB")
    expires = int(time.time()) + 1800
    owner = int(request.state.current_user.id)
    key = await user_store(owner).create(
        "capture", {"origin": "page", "project_id": body.project_id, "response": sample, "expires_at": expires}
    )
    return SuccessResponse(message="新增成功", data={"capture_id": key, "expires_at": expires})
