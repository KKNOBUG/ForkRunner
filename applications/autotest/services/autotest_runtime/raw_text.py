from re import Match
from typing import Any, Callable, Sequence

import orjson

from applications.autotest.schemas.autotest_step_schema import StepAssertValidatorItem, StepExtractVariableItem

from applications.autotest.services.autotest_data_source_parser import DataSourceMatrixParser
from applications.autotest.services.autotest_runtime.datagram.value_adapter import expand_dataset_special_value
from applications.autotest.services.autotest_runtime.placeholders.arithmetic import PlaceholderArithmetic
from applications.autotest.services.autotest_runtime.placeholders.resolver import PlaceholderResolver
from applications.autotest.services.autotest_runtime.sandbox import UserCodeSandbox


def _scene_key(name: str) -> str:
    """生成RAW变量在场景矩阵中的字段名。

    :param name: 变量名
    :return: 分区保留名使用完整占位符以避免与表头冲突
    """
    return "${" + name + "}" if DataSourceMatrixParser.is_section_marker(name) else name


def raw_variable_fields(template: str) -> dict[str, str]:
    """按报文顺序采集RAW变量及其原始占位符。

    :param template: 正文模板
    :return: 变量名称到占位符的映射
    """
    fields = {}
    for match in UserCodeSandbox.RE_PLACEHOLDER.finditer(template):
        name = match.group(1).strip()
        if name and not ("(" in name and ")" in name):
            fields.setdefault(_scene_key(name), match.group())
    return fields


def render_raw_text(template: str, variables: Any, log: Callable[[str], None], *,
                    engine: bool = False, scene: dict[str, Any] | None = None) -> str:
    """按文本渲染RAW模板并保留占位符之间的原始字符。

    :param template: 正文模板
    :param variables: 调试变量列表或执行引擎上下文
    :param log: 步骤日志回调
    :param engine: 使用执行引擎变量池
    :param scene: 本步骤场景的正文分区
    :return: 最终发送文本
    """
    def resolve(match: Match[str]) -> str:
        """读取变量或执行内置函数。

        :param match: 占位符匹配结果
        :return: 变量文本或未解析的原占位符
        """
        name = match.group(1).strip()
        if not name:
            log("【RAW变量】变量名称为空，保留原文")
            return match.group()
        try:
            value = PlaceholderResolver._resolve_placeholder_inner(name, engine, variables)
        except (KeyError, AttributeError) as exc:
            log(f"【RAW变量】{exc}")
            return match.group()
        return PlaceholderArithmetic._formatter_resolved_placeholders(value)

    def substitute(match: Match[str]) -> str:
        """使用场景字段覆盖本次变量引用。

        :param match: 模板中的占位符
        :return: 场景值或运行时变量值
        """
        name = match.group(1).strip()
        key = _scene_key(name)
        if scene and key in scene:
            value = expand_dataset_special_value(scene[key])
            text = PlaceholderArithmetic._formatter_resolved_placeholders(value)
            return UserCodeSandbox.RE_PLACEHOLDER.sub(resolve, text)
        return resolve(match)

    return UserCodeSandbox.RE_PLACEHOLDER.sub(substitute, template)


def raw_request_json(text: str | None, extracts: Sequence[StepExtractVariableItem] | None,
                     assertions: Sequence[StepAssertValidatorItem] | None) -> Any:
    """为显式读取请求JSON的规则解析已发送的RAW文本。

    :param text: 渲染后的请求正文
    :param extracts: 提取规则
    :param assertions: 断言规则
    :return: 请求JSON或无有效JSON时的空值
    """
    rules = [*(extracts or ()), *(assertions or ())]
    if not text or not any(rule.source.strip().lower() == "request json" for rule in rules):
        return None
    try:
        return orjson.loads(text)
    except orjson.JSONDecodeError:
        return None
