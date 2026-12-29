"""在限定资源的专用进程中解析已经授权的附件字节。"""

import base64
from dataclasses import asdict
import json
import sys

from applications.mcp.services.jmeter.limits import JMX_MESSAGE_BYTES
from applications.mcp.errors import ToolError
from .result import Conversion

MAX_MESSAGE = JMX_MESSAGE_BYTES
MAX_OUTPUT = 12 * 1024 * 1024


def limit_resources() -> None:
    """为解析进程设置当前操作系统支持的CPU和地址空间限制。

    :return: 无
    """
    if sys.platform == "win32":
        return
    import resource

    limits = [(resource.RLIMIT_CPU, 10), (resource.RLIMIT_CORE, 0)]
    if sys.platform.startswith("linux"):
        limits.append((resource.RLIMIT_AS, 768 * 1024 * 1024))
    for index, limit in limits:
        _, hard = resource.getrlimit(index)
        maximum = limit if hard == resource.RLIM_INFINITY else min(limit, hard)
        resource.setrlimit(index, (maximum, maximum))


def main() -> None:
    """通过标准输入接收平台约定的JSON并输出转换结果。

    :return: 无
    """
    limit_resources()
    blob = sys.stdin.buffer.read(MAX_MESSAGE + 1)
    try:
        if len(blob) > MAX_MESSAGE:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 文件清单超过解析上限")
        payload = json.loads(blob)
        source = payload["main"]
        data = base64.b64decode(source["content_base64"], validate=True)
        result = Conversion(source["file_id"], source["digest"][:12] + "_")
        if payload["format"] == "python":
            from .python_script import convert_python

            convert_python(data, source["name"], source["project_id"], result)
        else:
            from .jmx_to_draft import convert_jmeter

            deps = {
                name: (item["file_id"], base64.b64decode(item["content_base64"], validate=True))
                for name, item in payload["dependencies"].items()
            }
            convert_jmeter(data, source["project_id"], deps, result,
                           csv_special_values=source.get("csv_special_values", False),
                           enabled_only=source.get("enabled_only", False), assistance=source.get("assistance"))
        reply = json.dumps({"result": asdict(result)}, ensure_ascii=False).encode()
        if len(reply) > MAX_OUTPUT:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 展开的脚本或来源清单过大")
    except ToolError as error:
        reply = json.dumps(
            {"error": {"code": error.code, "message": error.message, "details": error.details}}
        ).encode()
    sys.stdout.buffer.write(reply)


if __name__ == "__main__":
    main()
