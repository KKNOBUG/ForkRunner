"""为后台静态导入重新建立限于原用户权限的只读平台上下文。"""

from json import loads
from typing import Any

from fastapi import HTTPException

from core.exceptions import NoPermissionException, NotFoundException
from enums import ResourceTag
from services.data_scope import DataScope
from applications.user.models.user_model import User
from applications.autotest.services.autotest_scope_guard import load_readable_project
from .errors import ToolError
from .store import user_store


class ImportContext:
    """提供草稿归属以及引用资产重新检查所需的读取入口。"""

    def __init__(self, user: User, store: Any) -> None:
        """记录原始用户和其私有状态库。

        :param user: 已经验证的用户
        :param store: 归属该用户的状态库
        :return: 无
        """
        self.user = user
        self.user_id = user.id
        self.username = user.username
        self.store = store

    async def require_route(self, method: str, path: str) -> None:
        """调用平台当前的路由角色校验。

        :param method: HTTP方法
        :param path: 路由全名
        :return: 无
        """
        from .operation_runtime import require_route

        try:
            await require_route(self.user, method, path.removeprefix("/yk/autotest/"))
        except HTTPException as exc:
            raise ToolError("FORBIDDEN", "导入失败, 当前用户缺少对应的平台权限") from exc

    async def check_project(self, project_id: int) -> None:
        """重新检查项目读取路由与有效数据范围。

        :param project_id: 项目标识
        :return: 无
        """
        await self.require_route("GET", "/yk/autotest/project/get")
        scope = await DataScope.from_user(self.user, ResourceTag.PROJECT.value)
        try:
            await load_readable_project(scope, project_id)
        except (NoPermissionException, NotFoundException) as exc:
            raise ToolError("FORBIDDEN", "导入失败, 原用户已无法访问目标应用") from exc

    async def api(
        self, method: str, path: str, *, params: dict | None = None, json: dict | None = None
    ) -> dict | list:
        """按原用户权限读取环境配置和草稿引用的资源。

        :param method: 读取方法
        :param path: 可读取的原生入口
        :param params: 内部定位字段
        :param json: 环境查询条件
        :return: 已校验的资源
        """
        from applications.autotest.dependencies import get_autotest_api_services
        from applications.autotest.views.autotest_case_view import get_case
        from applications.autotest.views.autotest_detail_view import get_step_detail
        from applications.autotest.views.autotest_report_view import get_report
        from applications.autotest.schemas.autotest_env_schema import AutoTestEnvListQuery
        from applications.autotest.schemas.autotest_env_config_schema import AutoTestEnvConfigSelect
        from applications.autotest.views.autotest_env_view import list_environments
        from applications.autotest.views.autotest_env_config_view import search_env_configs
        from applications.autotest.views.autotest_project_view import get_project

        queries = {
            "/yk/autotest/env/list": (list_environments, ResourceTag.ENV, "env_in", AutoTestEnvListQuery),
            "/yk/autotest/config/search": (
                search_env_configs, ResourceTag.ENV_CONFIG, "config_in", AutoTestEnvConfigSelect
            ),
        }
        backends = {
            "/yk/autotest/project/get": (get_project, ResourceTag.PROJECT, {"project_code": None}),
            "/yk/autotest/case/get": (get_case, ResourceTag.CASE, {"case_code": None}),
            "/yk/autotest/detail/get": (
                get_step_detail,
                ResourceTag.DETAIL,
                {"step_code": None, "report_code": None},
            ),
            "/yk/autotest/report/get": (get_report, ResourceTag.REPORT, {"report_id": None}),
        }
        if method == "POST" and path in queries:
            read, tag, field, schema = queries[path]
            arguments = {field: schema.model_validate(json)}
        elif method == "GET" and path in backends and params is not None:
            read, tag, defaults = backends[path]
            arguments = defaults | params
        else:
            raise ToolError("FORBIDDEN", "导入失败, 目标草稿引用无法核验")
        await self.require_route(method, path)
        scope = await DataScope.from_user(self.user, tag.value)
        try:
            response = await read(
                **arguments, services=await get_autotest_api_services(), scope=scope
            )
        except (NoPermissionException, NotFoundException) as exc:
            raise ToolError("FORBIDDEN", "导入失败, 目标草稿引用已不可见") from exc
        envelope = loads(response.body)
        if envelope.get("status") != "success":
            raise ToolError("NOT_FOUND", "导入失败, 目标草稿引用已不可见")
        return envelope["data"]


async def _import_grant_valid(owner: int, actor: dict) -> bool:
    """按授权来源核验后台导入权限。

    :param owner: 消息中的用户标识
    :param actor: 入队时从平台身份取出的受托信息
    :return: 原委托允许继续导入时返回真
    :raises ToolError: 账号不匹配或委托来源无效

    单次调用，仅用于主干解耦，无复用意图
    """
    if actor.get("owner") != owner or actor.get("kind") not in {"platform", "oauth", "integration", "whitelist"}:
        raise ToolError("FORBIDDEN", "导入失败, 原用户委托无效")
    if actor["kind"] == "whitelist":
        from applications.user.services.accept_user_service import AcceptUserService

        return await AcceptUserService.token_matches(owner, actor["grant_key"])
    if actor["kind"] == "oauth":
        grant = await user_store(0).get("oauth_access", actor["grant_key"])
        return bool(grant and grant["owner"] == owner and "imports.write" in grant["scopes"])
    if actor["kind"] == "integration":
        from .integration_token import integration_allows

        return await integration_allows(actor["grant_key"], owner, "imports.write")
    return True


async def worker_context(owner: int, actor: dict, store: Any, project_id: int) -> ImportContext:
    """按原账号状态、工具授权、平台角色和应用范围核验后台操作。

    :param owner: 消息中的用户标识
    :param actor: 入队时从平台身份取出的受托信息
    :param store: 归属账号的存储
    :param project_id: 任务项目
    :return: 受限的草稿上下文
    :raises ToolError: 账号或委托已失效或项目不可见
    """
    if not await _import_grant_valid(owner, actor):
        raise ToolError("FORBIDDEN", "导入失败, 原用户的导入委托已失效")
    if actor["kind"] == "integration":
        user = await User.filter(id=owner, state=0).first()
    else:
        user = await User.filter(id=owner, token_version=actor["token_version"], state__not=1).first()
    if user is None:
        raise ToolError("FORBIDDEN", "导入失败, 原用户或授权版本已失效")
    ctx = ImportContext(user, store)
    await ctx.require_route("POST", "/yk/autotest/case/import_jmeter_preview")
    await ctx.check_project(project_id)
    return ctx
