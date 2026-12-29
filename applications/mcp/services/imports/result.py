"""外部脚本转换的来源清单和草稿诊断。"""

from dataclasses import dataclass, field
import re
from typing import Any
from applications.mcp.errors import ToolError


_SECRET_FIELD = re.compile(
    r"password|passwd|secret|api[_-]?key|authorization|(^|[_-])cookie|token|credential", re.I
)


def sensitive_name(name: str) -> bool:
    """识别需要由用户另行配置的凭证字段。

    :param name: 字段名
    :return: 是否需要保护取值
    """
    return bool(_SECRET_FIELD.search(name))


@dataclass
class Conversion:
    """收集两个适配器共用的脚本、来源和诊断。"""

    file_id: str
    source_prefix: str = ""
    scripts: list[dict] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)
    bindings: list[dict] = field(default_factory=list)

    def record(
        self, source: dict, category: str, code: str, message: str, keys: list[str], **extra: Any
    ) -> None:
        """记录一个转换结果并将差异发布到草稿。

        :param source: 文件内定位
        :param category: 转换分类
        :param code: 规则标识
        :param message: 面向用户的脱敏说明
        :param keys: 受影响的脚本或步骤键
        :param extra: 扩展的转换证据
        :return: 无
        """
        if len(self.items) >= 4096:
            raise ToolError("PARSE_LIMIT", "导入失败, 来源清单超过上限，请拆分脚本")
        item_id = f"item_{self.source_prefix}{len(self.items) + 1}"
        location = {"file_id": self.file_id, **source}
        item = {
            "item_id": item_id,
            "code": code,
            "category": category,
            "source_ref": location,
            "description": message,
            "affected_keys": keys,
            **extra,
        }
        self.items.append(item)
        if category != "mapped":
            blocking = category in {"unsupported", "config_needed"}
            self.issues.append(
                {
                    "issue_id": item_id,
                    "code": code,
                    "severity": "blocking" if blocking else "warning",
                    "requires_ack": not blocking,
                    "message": message,
                    "source_ref": location,
                    "affected_keys": keys,
                }
            )
