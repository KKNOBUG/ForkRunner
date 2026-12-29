"""解析请求地址并匹配可见的应用环境。"""

import asyncio
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from applications.mcp.errors import ToolError
from applications.mcp.services.jmeter.samplers.tcp import tcp_target
from applications.mcp.services.operations.policy import origin
from .rules import issue


def canonical_origin(host: str, port: str | None = None) -> str:
    """将固定HTTP服务地址统一为协议和带非默认端口的主机。

    :param host: 主机或服务地址
    :param port: 平台单独保存的端口
    :return: 用于精确匹配的服务地址
    :raises ToolError: 主机或端口无效
    """
    parts = urlsplit(origin(host, port))
    if parts.port == 0 or parts.netloc.endswith(":"):
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 服务端口无效")
    hostname = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    default = 443 if parts.scheme == "https" else 80
    suffix = f":{parts.port}" if parts.port and parts.port != default else ""
    return f"{parts.scheme}://{hostname}{suffix}"


def request_origin(request: dict) -> str:
    """分离请求中的服务地址和查询参数并保留待确认的目标。

    :param request: 草稿HTTP请求
    :return: 服务地址或代表相对路径的空字符串
    :raises ToolError: 地址无效或查询参数无法无损转换
    """
    url = request["url"]
    try:
        parts = urlsplit(url)
        if "#" in url or "\\" in url or any(c.isspace() for c in url) or parts.path.startswith("//"):
            raise ValueError
        if parts.scheme:
            target = canonical_origin(f"{parts.scheme}://{parts.netloc}")
        elif url.startswith("/") and not url.startswith("//"):
            target = ""
        else:
            raise ValueError
    except (ValueError, ToolError) as exc:
        raise ToolError("INVALID_ARGUMENT", "匹配失败, 请提供不含凭据和片段的HTTP地址或相对路径") from exc
    if parts.query:
        query = request.setdefault("query", {})
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key in query:
                raise ToolError("INVALID_ARGUMENT", "匹配失败, 请先合并重复的查询参数")
            query[key] = value
    request["url"] = target + (parts.path or "/")
    return target


async def visible_configs(ctx: Any, projects: set[int]) -> dict[int, list[dict]]:
    """按应用批量读取当前用户同时可见的环境和APP配置。

    :param ctx: 平台或后台导入上下文
    :param projects: 需要匹配的应用集合
    :return: 按应用分组的配置摘要
    """
    environments, *pages = await asyncio.gather(
        ctx.api("POST", "/yk/autotest/env/list", json={"project_id": sorted(projects)}),
        *(
            ctx.api(
                "POST",
                "/yk/autotest/config/search",
                json={"project_id": project, "env_type": "APP", "state": 0, "page_size": 99999},
            )
            for project in projects
        ),
    )
    names = {
        (project, env["env_id"]): env["env_name"]
        for project in projects
        for env in environments.get(str(project), {}).get("APP", [])
    }
    configs = defaultdict(list)
    for page in pages:
        for row in page:
            project = row["project_id"]
            name = names.get((project, row["env_id"]))
            if not name or row["env_type"] != "APP" or not row.get("config_mode"):
                continue
            try:
                target = canonical_origin(row["config_host"], row.get("config_port"))
            except ToolError:
                # 非固定主机不能用于自动绑定，同名检查仍需保留这条记录。
                target = None
            configs[project].append({
                "env_id": row["env_id"], "env_name": name, "config_mode": row["config_mode"],
                "config_name": row["config_name"], "origin": target,
                "tcp_target": tcp_target(row["config_host"], row.get("config_port")),
            })
    return configs


def available_configs(configs: list[dict], protocol: str, target: str, env_name: str | None = None) -> list[dict]:
    """筛选与请求协议和原服务地址兼容的已有配置。

    :param configs: 应用内可见的配置
    :param protocol: 请求协议
    :param target: 固定服务地址或空字符串
    :param env_name: 用户指定的执行环境名
    :return: 可供用户选择的配置
    """
    field = "tcp_target" if protocol == "tcp" else "origin"
    return [
        row for row in configs if row[field] and (not target or row[field] == target)
        and (not env_name or row["env_name"].casefold() == env_name.casefold())
    ]


def environment_question(
    project: int, protocol: str, target: str, keys: list[str], choices: list[dict], env_name: str | None = None
) -> dict:
    """为同一应用和地址生成一条可回复的环境问题。

    :param project: 应用标识
    :param protocol: 请求协议
    :param target: 接口服务地址
    :param keys: 关联步骤
    :param choices: 可选配置摘要
    :param env_name: 已指定的执行环境名称
    :return: 阻止发布的环境诊断
    """
    prefix = f"应用 {project} 的 {target or protocol.upper() + ' 请求'}"
    if env_name:
        prefix += f"（执行环境 {env_name}）"
    if choices:
        code = "ENV_SELECTION_REQUIRED"
        prompt = f"{prefix} 使用哪个已有环境和配置？请从候选中选择。"
    elif target and env_name:
        code = "ENV_CONFIG_NAME_REQUIRED"
        prompt = f"{prefix} 没有匹配的 APP 配置。新配置叫什么名称？确认后将复用或创建该环境绑定并新增配置。"
    elif target:
        code = "ENV_REQUIRED"
        prompt = f"{prefix} 未匹配到可用配置。请提供执行环境名和新配置名称，确认后可创建。"
    else:
        code = "ENV_REQUIRED"
        prompt = f"{prefix} 未匹配到可用配置。请选择已有配置，或先补充完整的服务地址和端口。"
    problem = issue(code, prompt, *keys)
    options = [
        {k: row[k] for k in ("env_id", "env_name", "config_mode", "config_name")}
        | {"origin": row["tcp_target" if protocol == "tcp" else "origin"]} for row in choices
    ]
    problem.update(choices=options, allow_text=True, project_id=project, origin=target, protocol=protocol)
    problem["can_create"] = bool(target and not choices)
    if env_name:
        problem["env_name"] = env_name
    return problem


def bind_environment(draft: dict, project: int, steps: list[dict], config: dict) -> None:
    """将匹配的环境写入步骤并使用原生接口所需的相对路径。

    :param draft: 当前草稿
    :param project: 目标应用
    :param steps: 同组请求
    :param config: 用户选择的已有配置
    :return: 无
    """
    ref = {"env_id": config["env_id"], "config_type": "APP", "config_mode": config["config_mode"]}
    for step in steps:
        step["env_ref"] = ref
        if step["kind"] == "tcp":
            step["tcp"].pop("request_url", None)
            step["tcp"].pop("request_port", None)
        elif step["kind"] == "http":
            step["request"]["url"] = urlsplit(step["request"]["url"]).path or "/"
        draft["environment_matches"].append({
            "step_key": step["step_key"], "project_id": project, "env_ref": ref,
            "env_name": config["env_name"], "config_name": config["config_name"],
        })
