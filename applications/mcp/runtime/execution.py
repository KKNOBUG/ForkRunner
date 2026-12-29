"""为每次委托运行隔离已确认的快照和变量绑定。"""

import hashlib
import json
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import orjson

from . import SOURCE_PREFIX, is_published_case

if TYPE_CHECKING:
    from applications.autotest.models.autotest_case_model import AutoTestCaseModel
    from applications.autotest.schemas.autotest_step_schema import AutoTestStepTreeUpdateItem


@dataclass(frozen=True)
class FrozenReference:
    """在授权时固定被引用用例和本次可执行的根步骤。"""

    case: "AutoTestCaseModel"
    root_steps: list["AutoTestStepTreeUpdateItem"]


# 受托运行按已确认快照读取本轮矩阵，默认值沿用原生数据源加载。
FROZEN_SCENES: ContextVar[dict | None] = ContextVar("autotest_frozen_scenes", default=None)
FROZEN_LOOPS: ContextVar[dict | None] = ContextVar("scriptrunner_mcp_loop_sources", default=None)
# 键使用宿主引用步骤ID，同一个公共接口的两次引用可以绑定不同环境。
FROZEN_REFERENCES: ContextVar[dict[int, FrozenReference] | None] = ContextVar("scriptrunner_mcp_frozen_references", default=None)
# 每次原生用例、数据场景与轮次独享一份实际输出，其他入口保持原始行为。
ACTIVE_BINDINGS: ContextVar[Any] = ContextVar("mcp_active_bindings", default=None)


CLEANUP_NAME = "[清理] 会话变量"
CLEANUP_DESC = SOURCE_PREFIX + "会话变量清理"
# 仅此固定程序的返回键用于移除会话项。普通Python返回空值仍按原契约写入。
CLEANUP_CODE = """def run() -> dict:
    keep = session_variables['过程不清除的变量名称'].split(',')
    return {k: None for k in session_variables if not k.startswith('可用') and k not in keep}"""


def digest(value: Any) -> str:
    """计算结构化定义的稳定摘要。

    :param value: 可序列化的定义
    :return: SHA256摘要
    """
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def loop_source(fixed: dict, step_code: str, context: Any) -> Any:
    """核对运行时循环数据与预览签名。

    :param fixed: 已确认的循环来源
    :param step_code: 当前步骤编码
    :param context: 步骤运行上下文
    :return: 已核验的本轮循环数据
    :raises StepExecutionError: 循环未经确认或数据已改变
    """
    from applications.autotest.services.autotest_step_engine import StepExecutionError

    entry = fixed.get(step_code)
    if entry is None:
        raise StepExecutionError("执行失败, 此循环未在预览中核定")
    name, signature, expected = entry
    actual = context.get_variable(name) if name else expected
    if isinstance(actual, str):
        actual = orjson.loads(actual)
    if digest(actual) != signature:
        raise StepExecutionError("执行失败, 本轮循环数据已偏离预览")
    return actual


def frozen_reference(step_id: int, quote_case_id: int) -> FrozenReference | None:
    """按宿主步骤获取已授权的引用快照。

    :param step_id: 引用步骤主键
    :param quote_case_id: 被引用用例主键
    :return: 已确认的用例与根步骤，普通运行返回空值
    :raises StepExecutionError: 引用与授权快照不匹配
    """
    references = FROZEN_REFERENCES.get()
    if references is None:
        return None
    reference = references.get(step_id)
    if not reference or reference.case.id != quote_case_id:
        from applications.autotest.services.autotest_step_engine import StepExecutionError

        raise StepExecutionError("引用接口与此次已授权的执行快照不匹配")
    return reference


def apply_cleanup(step: "AutoTestStepTreeUpdateItem", keys: dict | list, context: Any, result: Any) -> bool:
    """只为已核对的清理程序移除变量。

    :param step: 当前Python步骤
    :param keys: 本次执行的返回值
    :param context: 步骤运行上下文
    :param result: 步骤执行结果
    :return: 已完成清理时为真
    """
    if step.code != CLEANUP_CODE:
        return False
    # 旧预览保留来源路径，旧发布物只保留固定步骤名和发布编码。
    desc = step.step_desc or ""
    legacy = step.step_name == CLEANUP_NAME and (desc.startswith(SOURCE_PREFIX) or is_published_case(context.case_code))
    if not desc.startswith(CLEANUP_DESC) and not legacy:
        return False
    pool = context.session_variables
    pool[:] = [item for item in pool if item.key not in keys]
    result.response = {"response_body": {"removed": len(keys)}}
    return True
