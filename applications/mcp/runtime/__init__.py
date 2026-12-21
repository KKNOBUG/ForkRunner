"""ScriptRunner MCP runtime。"""

import re

SOURCE_PREFIX = "JMeter来源 "


def is_published_case(case_code: str | None) -> bool:
    """识别草稿发布器生成的完整用例编码。

    :param case_code: 平台用例编码
    :return: 编码是否符合发布器的四十位摘要格式
    """
    return bool(case_code and re.fullmatch(r"MCP[0-9A-F]{40}", case_code))
