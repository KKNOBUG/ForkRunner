"""保存调试响应供同一账号的草稿使用。"""

import json
import time

from applications.autotest.dependencies import AutoTestServices
from applications.mcp.schemas.capture_schema import CaptureInput
from applications.mcp.storage.store import user_store
from core.exceptions import NoPermissionException, ParameterException
from services import DataScope
from .rules import redact


async def save_capture(body: CaptureInput, owner: int, services: AutoTestServices, scope: DataScope) -> dict:
    """核对项目权限后保存脱敏的短期响应样例。

    :param body: 页面选择的响应
    :param owner: 当前账号标识
    :param services: 自动化资源服务
    :param scope: 资源数据范围
    :return: 样例标识和过期时间
    :raises NoPermissionException: 应用超出当前数据范围
    :raises ParameterException: 样例超过大小限制
    """
    project = await services.project_curd.get_by_id(project_id=body.project_id, on_error=True, state__not=1)
    await scope.load_owners([project.created_user])
    if not scope.can_read(project.created_user):
        raise NoPermissionException(message="新增失败, 应用超出当前数据范围")
    sample = redact(body.response.model_dump(exclude_unset=True))
    if len(json.dumps(sample, ensure_ascii=False).encode()) > 262144:
        raise ParameterException(message="新增失败, 响应样例超过256 KiB")
    expires = int(time.time()) + 1800
    key = await user_store(owner).create(
        "capture", {"origin": "page", "project_id": body.project_id, "response": sample, "expires_at": expires}
    )
    return {"capture_id": key, "expires_at": expires}
