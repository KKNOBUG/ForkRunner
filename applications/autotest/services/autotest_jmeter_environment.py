"""为JMeter预览中的HTTP和TCP请求匹配当前应用的已有环境。"""

from collections import defaultdict
from urllib.parse import urlsplit

from applications.autotest.dependencies import AutoTestServices
from applications.autotest.mcp.draft_environment import canonical_origin, request_origin
from applications.autotest.mcp.errors import ToolError
from applications.autotest.services.autotest_jmeter_import import _Preview
from applications.autotest.services.autotest_jmeter_tcp import tcp_target
from enums import AutoTestConfigNodeType, AutoTestStepType, ResourceTag
from services import DataScope


async def _unique_modes(project_id: int, scope: DataScope, services: AutoTestServices) -> dict[str, str]:
    """查询当前应用中唯一对应可见环境和配置的服务地址。

    :param project_id: 目标应用标识
    :param scope: 当前请求的数据权限
    :param services: 自动化测试服务
    :return: 规范化服务地址与配置逻辑标识的映射
    """
    environments = await services.env_curd.get_envs(
        [project_id], scope=await scope.for_tag(ResourceTag.ENV.value)
    )
    app = AutoTestConfigNodeType.APP.value
    bindings = environments[project_id].get(app, [])
    if not bindings:
        return {}
    configs = await services.env_config_curd.query_classified_by_project_ids(
        [project_id], scope=await scope.for_tag(ResourceTag.ENV_CONFIG.value)
    )
    # 不同环境可能共享配置标识，同一地址出现多条记录时不能代选环境。
    candidates: dict[str, list[str]] = defaultdict(list)
    for binding in bindings:
        group = configs[project_id].get(str(binding["env_id"]), {})
        for mode, config in group.get(app, {}).items():
            if address := tcp_target(config["config_host"], config["config_port"]):
                candidates[address].append(mode)
            try:
                origin = canonical_origin(config["config_host"], config["config_port"])
            except ToolError:
                # 非固定主机或端口无法参与静态匹配。
                continue
            candidates[origin].append(mode)
    return {origin: modes[0] for origin, modes in candidates.items() if len(modes) == 1}


def _match_request(step: dict, modes: dict[str, str]) -> None:
    """为唯一命中已有配置的静态请求设置标识和相对路径。

    :param step: 预览中的HTTP步骤
    :param modes: 可唯一匹配的服务地址及配置标识
    :return: 无
    """
    url = step["request_url"]
    try:
        target = request_origin({"url": url})
    except ToolError:
        # 非法地址已在采样器转换时提示，保留原请求供用户修订。
        return
    if mode := modes.get(target):
        step.update(request_config_mode=mode, request_url=urlsplit(url).path or "/")


async def match_jmeter_environments(
    preview: dict, project_id: int, scope: DataScope, services: AutoTestServices
) -> None:
    """按应用批量匹配预览中的请求并缩小待补配置的提示范围。

    :param preview: JMeter脚本预览
    :param project_id: 目标应用标识
    :param scope: 当前请求的数据权限
    :param services: 自动化测试服务
    :return: 无
    """
    modes = await _unique_modes(project_id, scope, services)
    unmatched = set()
    for script in preview["scripts"]:
        # 每个脚本从头编号，转换提示使用文件内唯一的来源节点标识。
        refs = {node["step_no"]: node["node_ref"] for node in script["node_refs"]}
        for step in _Preview.walk_steps(script["steps"]):
            if step["step_type"] == AutoTestStepType.TCP.value:
                target = tcp_target(step.pop("request_url", None), step.pop("request_port", None))
                step["request_config_mode"] = modes.get(target)
            elif step["step_type"] == AutoTestStepType.HTTP.value:
                _match_request(step, modes)
            else:
                continue
            if not step["request_config_mode"]:
                unmatched.add(refs[step["step_no"]])
    issues = []
    for issue in preview["issues"]:
        if issue["code"] == "SAVE_CONFIG_REQUIRED":
            issue["affected_step_refs"] = [ref for ref in issue["affected_step_refs"] if ref in unmatched]
            if not issue["affected_step_refs"]:
                continue
        issues.append(issue)
    preview["issues"] = issues
