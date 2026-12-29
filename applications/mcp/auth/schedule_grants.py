"""将前台委托绑定到原生任务和后台调度主体。"""

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from starlette.requests import Request

from applications.mcp.errors import ToolError
from applications.mcp.route_policy import MCP_PREFIX, RUNTIME_PREFIX
from applications.mcp.storage.store import user_store

_PATHS = {
    MCP_PREFIX + RUNTIME_PREFIX + "/task_start": "tasks.schedule",
    MCP_PREFIX + RUNTIME_PREFIX + "/task_execute": "scripts.execute",
}


def _mac(payload: bytes) -> str:
    """签名当前部署内部的委托材料。

    :param payload: 规范化请求
    :return: 消息认证码
    """
    from configure import PROJECT_CONFIG

    return hmac.new(
        PROJECT_CONFIG.AUTH_SECRET_KEY.encode(), b"mcp/task/v1/" + payload, hashlib.sha256
    ).hexdigest()


def signed_request(method: str, path: str, body: Any, owner: int, delegated: dict) -> dict[str, str]:
    """仅为原生任务执行或启用入口附加短期委托。

    :param method: 请求方法
    :param path: 原生路径
    :param body: 请求参数
    :param owner: 已验证用户
    :param delegated: 网关核实的授权来源
    :return: 下游请求头
    """
    if method != "POST" or path not in _PATHS:
        return {}
    checksum = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    payload = json.dumps(
        [owner, method, path, checksum, int(time.time()), delegated], separators=(",", ":")
    ).encode()
    return {"X-ScriptRunner-Grant": base64.urlsafe_b64encode(payload).decode() + "." + _mac(payload)}


async def schedule_grant_valid(grant: dict, user_id: int) -> bool:
    """重新核验长期任务的委托是否仍有效。

    :param grant: 任务登记的已验证委托
    :param user_id: 任务授权人
    :return: 委托是否有效
    """
    if grant.get("kind") == "platform":
        return grant.get("owner") == user_id
    if grant.get("kind") == "whitelist":
        from .authorization import token_matches

        return grant.get("owner") == user_id and await token_matches(user_id, grant["key"])
    if grant.get("kind") != "oauth" or not isinstance(grant.get("key"), str):
        return False
    return await oauth_grant_valid(grant["key"], user_id, grant.get("scope", ""))


async def oauth_grant_valid(key: str, user_id: int, scope: str) -> bool:
    """核验后台操作的OAuth权限和原白名单凭据。

    :param key: 后台委托标识
    :param user_id: 授权账号
    :param scope: 后台操作所需权限
    :return: 委托与原白名单令牌均有效时返回真
    """
    from .authorization import token_matches

    row = await user_store(0).get("oauth_grant", key)
    return bool(
        row and row["owner"] == user_id and scope in row["scopes"]
        and await token_matches(user_id, row["whitelist_digest"])
    )


async def trusted_schedule_grant(request: Request, user_id: int) -> dict:
    """验证MCP网关为本次平台调用签发的委托。

    :param request: 通过原生权限校验的请求
    :param user_id: 平台认证的账号
    :return: 可保存到执行记录的委托引用
    :raises ToolError: 签名无效或授权已撤销
    """
    encoded, _, signature = request.headers.get("X-ScriptRunner-Grant", "").partition(".")
    try:
        payload = base64.b64decode(encoded, altchars=b"-_", validate=True)
        if not hmac.compare_digest(signature, _mac(payload)):
            raise ValueError("signature")
        owner, method, path, checksum, issued, info = json.loads(payload)
        actual = hashlib.sha256(
            json.dumps(await request.json(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if (
            owner != user_id
            or method != request.method
            or path != request.url.path
            or checksum != actual
            or not 0 <= time.time() - issued < 90
            or path not in _PATHS
        ):
            raise ValueError("binding")
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ToolError("FORBIDDEN", "执行失败, 任务委托无效") from exc
    grant = {**info, "scope": _PATHS[path], "owner": user_id}
    if not await schedule_grant_valid(grant, user_id):
        raise ToolError("FORBIDDEN", "执行失败, 任务委托已失效")
    return grant
