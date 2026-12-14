"""MCP功能测试的请求与目标限制。"""

import hashlib
import json
import re
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

from .errors import ToolError
from .draft_rules import safe_template
from .draft_rules import VARIABLE
from .operation_json import TYPED

HTTP = "HTTP请求"
CONTROL = {"条件分支", "等待控制", "循环结构", "用户变量", "提取", "断言"}
MAX_CASES = 20
MAX_REQUESTS = 100
MAX_WAIT_SECONDS = 120
METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
STATIC_PATH = re.compile(r"/[A-Za-z0-9_./~!$&'()*+,;=:@-]*\Z")
HEADER_NAME = re.compile(r"[A-Za-z0-9-]+\Z")
SENSITIVE = re.compile(r"password|passwd|secret|api.?key|authorization|cookie|token|credential", re.I)
FROZEN_LOOPS: ContextVar[dict | None] = ContextVar("scriptrunner_mcp_loop_sources", default=None)


def digest(value: Any) -> str:
    """计算结构化定义的稳定摘要。

    :param value: 可序列化的定义
    :return: SHA256摘要
    """
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def reject(message: str) -> None:
    """拒绝不能由平台登记目标安全执行的定义。

    :param message: 可展示的原因
    :raises ToolError: 当前能力不支持
    :return: 无
    """
    raise ToolError("UNSUPPORTED_CAPABILITY", message)


def check_slots(value: Any) -> None:
    """校验可执行字段中的变量和受限生成函数。

    :param value: 平台字段值
    :return: 无
    """
    if isinstance(value, str) and not (TYPED.fullmatch(value) or safe_template(value)):
        reject("执行失败, 当前只支持已登记的变量与生成函数")
    if isinstance(value, dict):
        for key, item in value.items():
            check_slots(key)
            check_slots(item)
    if isinstance(value, list):
        for item in value:
            check_slots(item)


def origin(host: str, port: str | None) -> str:
    """从已授权应用配置解析固定目标主机。

    :param host: 应用配置主机
    :param port: 应用配置端口
    :return: 规范化HTTP源
    """
    if not isinstance(host, str) or not host or any(c in host for c in "@\\?#${}"):
        reject("执行失败, 环境配置缺少固定的 HTTP 主机")
    try:
        url = urlsplit(host if "://" in host else "http://" + host)
        host_port = url.port
        if url.scheme not in {"http", "https"} or not url.hostname or url.path not in {"", "/"}:
            reject("执行失败, 环境主机格式无效")
        if not re.fullmatch(r"[A-Za-z0-9.:-]+", url.hostname):
            reject("执行失败, 环境主机格式无效")
        if port and (not str(port).isdigit() or not 1 <= int(port) <= 65535 or host_port is not None):
            reject("执行失败, 环境端口配置无效")
    except ValueError as exc:
        raise ToolError("INVALID_ARGUMENT", "执行失败, 环境端口配置无效") from exc
    return url.scheme + "://" + url.netloc + (":" + str(port) if port else "")


def loop_bound(step: dict, inputs: dict, frozen: dict) -> int:
    """确定原生循环的实际请求轮数上界。

    :param step: 原生循环节点
    :param inputs: 已解析的用例会话初值
    :param frozen: 本次执行时须复核的迭代值
    :return: 循环最多可进入的轮数
    """
    mode = step.get("loop_mode")
    if mode == "次数循环":
        count = str(step.get("loop_maximums") or "")
        if count.isdigit() and 1 <= int(count) <= MAX_REQUESTS:
            return int(count)
    if (
        mode == "条件循环"
        and step.get("loop_conditions")
        and 0 < float(step.get("loop_timeout") or 0) <= MAX_WAIT_SECONDS
    ):
        from applications.autotest.services.autotest_step_engine import LoopStepExecutor

        return LoopStepExecutor.LOOP_GUARD_LIMIT
    if mode in {"列表循环", "字典循环"}:
        src = step.get("loop_iterable") or ""
        slot = VARIABLE.fullmatch(src)
        try:
            value = inputs.get(slot[1]) if slot else json.loads(src)
            if isinstance(value, str):
                value = json.loads(value)
        except (TypeError, ValueError):
            value = None
        if (
            isinstance(value, list if mode == "列表循环" else dict)
            and len(value) <= MAX_REQUESTS
            and not any(x in json.dumps(value, ensure_ascii=False) for x in ("${", "{{"))
        ):
            frozen[step["step_code"]] = (slot[1] if slot else None, digest(value), value)
            return len(value)
    reject("执行失败, 循环需要有界的次数、静态列表或字典，条件循环须有明确超时")


def inspect_tree(
    roots: list[dict], project_id: int, inputs: dict | None = None, frozen_loops: dict | None = None
) -> tuple[list[dict], int]:
    """检查功能步骤和控制流并推导最大请求数。

    :param roots: 保存态步骤树
    :param project_id: 所属应用
    :param inputs: 静态会话输入
    :param frozen_loops: 运行时校验的原生迭代源
    :return: HTTP节点与单轮请求上界
    """
    requests = []
    worst_requests = 0
    worst_wait = 0.0
    queue = [(step, 1) for step in roots]
    while queue:
        step, multiplier = queue.pop()
        kind = step.get("step_type")
        if (
            kind not in CONTROL | {HTTP}
            or step.get("quote_case_id")
            or step.get("quote_steps")
            or step.get("code")
        ):
            reject("执行失败, 当前运行范围仅包含登记的 HTTP 接口和原生控制步骤")
        if kind == "循环结构":
            multiplier *= loop_bound(step, inputs or {}, frozen_loops if frozen_loops is not None else {})
            if multiplier > MAX_REQUESTS:
                reject("执行失败, 嵌套循环轮数超出功能测试限制")
            worst_wait += multiplier * float(step.get("loop_interval") or 0)
        if kind == "等待控制":
            worst_wait += multiplier * float(step.get("wait") or 0)
        for field in (
            "defined_variables",
            "session_variables",
            "extract_variables",
            "assert_validators",
            "request_body",
            "request_text",
            "request_header",
            "request_params",
            "request_form_urlencoded",
            "loop_conditions",
        ):
            check_slots(step.get(field))
        if kind == HTTP:
            path = step.get("request_url") or ""
            if (
                not STATIC_PATH.fullmatch(path)
                or "//" in path
                or any(part in {".", ".."} for part in path.split("/"))
            ):
                reject("执行失败, URL 必须是登记的静态相对路径")
            if (
                step.get("request_method") not in METHODS
                or step.get("request_project_id") != project_id
                or not step.get("request_config_mode")
                or step.get("request_port")
                or step.get("request_args_type") not in {None, "none", "json", "xml", "raw", "x-www-form-urlencoded"}
                or any(step.get(key) for key in ("request_form_file", "request_form_data"))
            ):
                reject("执行失败, 请求超出本应用登记的 HTTP 配置或正文类型")
            for header in step.get("request_header") or []:
                name = header.get("key", "") if isinstance(header, dict) else ""
                if (
                    not HEADER_NAME.fullmatch(name)
                    or name.lower()
                    in {
                        "host",
                        "forwarded",
                        "proxy-authorization",
                        "connection",
                        "transfer-encoding",
                        "content-length",
                    }
                    or name.lower().startswith("x-forwarded-")
                ):
                    reject("执行失败, 请求头不可覆盖目标或传输配置")
            requests.append(step)
            worst_requests += multiplier
        queue.extend((child, multiplier) for child in step.get("children") or [])
        for branch in step.get("branch_items") or []:
            check_slots(branch.get("branch_conditions"))
            queue.extend((child, multiplier) for child in branch.get("branch_children") or [])
    if not requests or worst_requests > MAX_REQUESTS or worst_wait > MAX_WAIT_SECONDS:
        reject("执行失败, 请求数量或等待时长超出功能测试范围")
    return requests, worst_requests
