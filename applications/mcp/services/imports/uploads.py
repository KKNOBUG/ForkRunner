"""校验上传文件、会话归属和附件清单。"""

from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timezone
from pathlib import PurePath
from typing import Any

from applications.mcp.errors import ToolError
from applications.mcp.route_policy import IMPORT_PERMISSION
from applications.mcp.schemas.import_schema import MAX_ATTACHMENT, MAX_FILE, MAX_FILES, MAX_TOTAL
from applications.mcp.services.jmeter.limits import JMX_MAX_BYTES


SCRIPT_FORMATS = {".py": "python", ".jmx": "jmeter"}


def upload_summary(session: dict, key: str, ctx: Any) -> dict:
    """展示上传进度与可用的文件句柄。

    :param session: 已核对归属的上传会话
    :param key: 会话标识
    :param ctx: 当前账号上下文
    :return: 不含文件字节的回执
    """
    main = next((f for f in session["files"] if f["role"] == "main"), None)
    python = session["format"] == "python" or (main and main["name"].lower().endswith(".py"))
    return {
        "upload_session_id": key,
        **({"operator": session["operator"]} if "operator" in session else {}),
        "project_id": session["project_id"],
        "upload_page_url": ctx.upload_url(key),
        "expires_at": session["expires_at"],
        "status": "ready" if main else ("uploading" if session["files"] else "waiting"),
        "uploader": main.get("uploader") if main else None,
        "main_file_id": main["file_id"] if main else None,
        "files": [
            {key: item[key] for key in ("name", "file_id", "role", "bytes", "digest", "uploader") if key in item}
            for item in session["files"]
        ],
        "dependencies": [
            {"name": f["name"], "file_id": f["file_id"]} for f in session["files"] if f["role"] == "dependency"
        ],
        "limits": {"file_bytes": MAX_ATTACHMENT if python else MAX_FILE,
                   "total_bytes": MAX_TOTAL if python else JMX_MAX_BYTES, "file_count": MAX_FILES},
        "issues": [],
    }


async def owned_record(ctx: Any, kind: str, key: str) -> dict:
    """读取账号可访问的会话、附件或任务。

    :param ctx: 账号上下文
    :param kind: 资源类别
    :param key: 资源标识
    :return: 当前资源记录
    :raises ToolError: 记录不存在或无权读取
    """
    row = await ctx.store.get(kind, key)
    if row is None and kind == "upload":
        raise ToolError(
            "NOT_FOUND", "查询失败, 上传会话不存在或已过期，请使用新的request_id重新打开会话并上传文件",
            {"next_action": "prepare_script_upload", "action": "open", "new_request_id": True},
        )
    if row is None:
        raise ToolError("NOT_FOUND", "查询失败, 记录不存在或已过期")
    await ctx.check_project(row["project_id"])
    return row


def _validate_name(name: str) -> str:
    """验证文件名和受支持的传输格式。

    :param name: 客户端提供的逻辑文件名
    :return: 小写扩展名
    :raises ToolError: 文件名或扩展名无效
    """
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[\w\u4e00-\u9fff][\w .()\-\u4e00-\u9fff]{0,158}\w", name)
        or name != name.strip()
    ):
        raise ToolError("INVALID_ARGUMENT", "上传失败, 请提供无目录的有效文件名")
    suffix = PurePath(name).suffix.lower()
    if suffix not in {*SCRIPT_FORMATS, ".csv"}:
        raise ToolError("INVALID_ARGUMENT", "上传失败, 仅支持 .py、.jmx 与 .csv 文件")
    return suffix


async def receive_upload(ctx: Any, session_id: str, files: list[tuple[str, bytes]]) -> dict:
    """将当前账号上传的字节关联到限时会话。

    :param ctx: 经授权的账号上下文
    :param session_id: 上传会话标识
    :param files: 客户端提供的逻辑名和文件字节
    :return: 上传结果和文件句柄
    :raises ToolError: 文件不合规、会话过期或并发上传冲突
    """
    await ctx.require_route("POST", IMPORT_PERMISSION)
    session = await owned_record(ctx, "upload", session_id)
    if not 1 <= len(files) <= MAX_FILES:
        raise ToolError("INVALID_ARGUMENT", "上传失败, 文件数量超出限制")
    manifest = {row["name"]: row for row in session["files"]}
    original_count = len(manifest)
    uploader = {
        "user_id": ctx.user_id,
        "username": ctx.username,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
        **({"operator": session["operator"]} if "operator" in session else {}),
    }
    for name, content in files:
        suffix = _validate_name(name)
        role = "dependency" if suffix == ".csv" else "main"
        limit = MAX_FILE if suffix == ".jmx" else MAX_ATTACHMENT
        if not isinstance(content, bytes) or not 0 < len(content) <= limit:
            raise ToolError("INVALID_ARGUMENT", "上传失败, 文件为空或超过大小限制")
        if role == "main" and session["format"] not in {"auto", SCRIPT_FORMATS[suffix]}:
            raise ToolError("INVALID_ARGUMENT", "上传失败, 主文件格式与会话不符")
        digest = hashlib.sha256(content).hexdigest()
        if name in manifest:
            if digest != manifest[name]["digest"]:
                raise ToolError("NAME_CONFLICT", "上传失败, 同名附件内容已发生变化，请建立新会话")
            continue
        file_id = session_id + "." + hashlib.sha256((name + "\x00" + digest).encode()).hexdigest()
        item = {
            "name": name, "file_id": file_id, "role": role, "digest": digest,
            "bytes": len(content), "uploader": uploader,
        }
        manifest[name] = {**item, "content_base64": base64.b64encode(content).decode("ascii")}
    main_count = sum(row["role"] == "main" for row in manifest.values())
    jmeter = session["format"] == "jmeter" or any(name.lower().endswith(".jmx") for name in manifest)
    total_limit = JMX_MAX_BYTES if jmeter else MAX_TOTAL
    if (
        len(manifest) - main_count > MAX_FILES - 1
        or main_count > 1
        or sum(row["bytes"] for row in manifest.values()) > total_limit
    ):
        raise ToolError("INVALID_ARGUMENT", f"上传失败, 会话限一份主文件、七份依赖和 {total_limit // MAX_ATTACHMENT} MiB 总大小")
    if len(manifest) == original_count:
        return upload_summary(session, session_id, ctx)
    # 一次条件更新提交整个清单和字节，避免并发上传只写入部分附件。
    revision = session["revision"]
    session = {**session, "revision": revision + 1, "files": list(manifest.values())}
    if not await ctx.store.cas("upload", session_id, revision, session):
        raise ToolError("REVISION_CONFLICT", "上传失败, 会话已变化，请查询后重试")
    return upload_summary(session, session_id, ctx)
