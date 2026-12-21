"""按平台账号接收附件并将外部脚本静态转换成可恢复的草稿。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError
from .services.autotest_jmeter_limits import JMX_MAX_BYTES
from .errors import ToolError
from .import_merge import merge_target, source_record
from .import_jobs import ASYNC_BYTES, enqueue, resume
from .import_result import Conversion
from .operator_identity import OperatorInput
from .project_selection import ProjectSelection, select_project
from .draft_rules import step_entries
from .draft_schema import EXPECTED_REVISION_DESCRIPTION, REQUEST_ID_DESCRIPTION, EnvironmentName


MAX_ATTACHMENT = 1024 * 1024
MAX_FILE = JMX_MAX_BYTES
MAX_TOTAL = 2 * MAX_ATTACHMENT
MAX_FILES = 8
_FORMATS = {".py": "python", ".jmx": "jmeter"}
_MAX_B64 = 4 * ((MAX_FILE + 2) // 3)
_IMPORT_PERMISSION = "/yk/autotest/case/import_jmeter_preview"
_PARSER_SLOTS = asyncio.Semaphore(2)


UPLOAD_SESSION_DESCRIPTION = "open 返回的上传会话ID，在会话有效期内使用。"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=False)


class Open(Input, OperatorInput, ProjectSelection):
    action: Literal["open"] = Field(description="为已有应用创建上传会话，返回 upload_session_id。")
    request_id: str = Field(min_length=1, max_length=128, description=REQUEST_ID_DESCRIPTION)
    format: Literal["auto", "python", "jmeter"] = Field(
        "auto",
        description="主文件格式。auto 按扩展名识别，python 对应 .py，jmeter 对应 .jmx。",
    )


class GetUpload(Input):
    action: Literal["get"] = Field(description="查询上传会话的文件清单和状态。")
    upload_session_id: str = Field(min_length=1, max_length=128, description=UPLOAD_SESSION_DESCRIPTION)


class Attachment(Input):
    name: str = Field(min_length=1, max_length=160, description="原始文件名，保留扩展名，不含目录。CSV 名称须与脚本引用一致。")
    content_base64: str = Field(min_length=1, max_length=_MAX_B64, description="原始文件字节的标准 Base64 编码，不含数据 URL 前缀。")


class Upload(Input):
    action: Literal["upload"] = Field(description="把主文件及其依赖提交到已打开的上传会话。")
    request_id: str = Field(min_length=1, max_length=128, description=REQUEST_ID_DESCRIPTION)
    upload_session_id: str = Field(min_length=1, max_length=128, description=UPLOAD_SESSION_DESCRIPTION)
    files: list[Attachment] = Field(
        min_length=1, max_length=MAX_FILES,
        description="提交一份 .py 或 .jmx 主文件及可选的 CSV 依赖。JMX 会话合计最多 8 MiB，Python 会话合计最多 2 MiB。Python 和 CSV 单文件最多 1 MiB。",
    )


class Dependency(Input):
    name: str = Field(min_length=1, max_length=160, description="会话清单中被脚本引用的 CSV 文件名，含扩展名且不可重复。")
    file_id: str = Field(min_length=1, max_length=128, description="同一会话清单中与 name 对应的依赖文件ID。")


class DraftTarget(Input):
    draft_id: str = Field(min_length=1, max_length=128, description="尝试合并本次导入结果的目标草稿ID。")
    expected_revision: PositiveInt = Field(description=EXPECTED_REVISION_DESCRIPTION)


class ScriptCandidate(Input):
    node_ref: str = Field(pattern=r"^n[1-9][0-9]{0,5}$", description="JMX_AI_REQUIRED 条目的 source_ref.node_ref，指向待转换的原组件。")
    expression: str = Field(min_length=2, max_length=4096, description=(
        "Agent依据原脚本编写的Python字典表达式。通过session_variables.get读取，键为写回变量名。"
        "内联JDBC改用jdbc:前缀加JSON对象，queries为原查询声明名数组，columns为原输出列名数组，"
        "pools为逐条对应的JDBCDataSource节点编号数组。须核对原路由，禁止传SQL正文或凭据。"
        "断言只返回布尔字段passed。仅允许简单条件、字符串处理、JSON和数值转换，禁止导入、外部访问和原始凭证。"
    ))


class Start(Input):
    request_id: str = Field(min_length=1, max_length=128, description=REQUEST_ID_DESCRIPTION)
    project_id: PositiveInt = Field(description="上传会话返回的所属应用ID。")
    file_id: str = Field(min_length=1, max_length=128, description="上传清单中主脚本的文件ID，CSV 文件另列在 dependencies。")
    format: Literal["auto", "python", "jmeter"] = Field("auto", description="主脚本解析格式。auto 按文件扩展名识别，显式指定时须与主文件一致。")
    dependencies: list[Dependency] = Field(
        default_factory=list, max_length=MAX_FILES - 1,
        description="本次导入需要的 CSV 文件清单，均须来自主文件所在会话。JMX 前置查询可按清单提供同名脱敏测试快照，将替代该查询并随步骤保存。",
    )
    target: DraftTarget | None = Field(None, description="指定要合并的已有草稿及修订号，省略时新建草稿。")
    enabled_only: bool = Field(False, description="仅新建 JMX 草稿时可传 true 以忽略停用项。默认保留停用项并跳过执行，不能与 target 同用。")
    env_name: EnvironmentName | None = Field(None, description="仅JMX，用户指定的整份脚本执行环境，优先于变量推断")
    candidates: list[ScriptCandidate] = Field(default_factory=list, max_length=64, description=(
        "仅JMX。针对未识别脚本提交Agent候选，使用新的request_id。未确认时生成默认跳过且阻止发布的预览。"))
    approved_import_id: str | None = Field(None, pattern=r"^[0-9a-f]{64}$", description=(
        "仅在向用户展示全部候选并获得明确确认后填写上次待审预览的import_id。须原样重传候选、文件和启用选项，换新request_id。"))


class GetImport(Input):
    import_id: str = Field(min_length=1, max_length=128, description="start_script_import 返回的导入记录ID，可用于轮询进度和查询转换结果。")
    category: Literal["mapped", "config_needed", "changed", "unsupported"] | None = Field(
        None,
        description="按已映射、待配置、行为变化或不支持筛选转换条目，省略时查询全部类别。",
    )
    cursor: str = Field(default="0", pattern=r"^\d{1,8}$", description="筛选后的起始偏移，翻页时原样传入上次返回的 next_cursor。")
    limit: int = Field(default=50, ge=1, le=200, description="每页最多返回的转换条目数。")


def _view(session: dict, key: str, ctx: Any) -> dict:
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


async def _owned(ctx: Any, kind: str, key: str) -> dict:
    """读取账号可访问的会话、附件或任务。

    :param ctx: 账号上下文
    :param kind: 资源类别
    :param key: 资源标识
    :return: 当前资源记录
    :raises ToolError: 记录不存在或无权读取
    """
    row = await ctx.store.get(kind, key)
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
    if suffix not in {*_FORMATS, ".csv"}:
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
    await ctx.require_route("POST", _IMPORT_PERMISSION)
    session = await _owned(ctx, "upload", session_id)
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
        if role == "main" and session["format"] not in {"auto", _FORMATS[suffix]}:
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
        return _view(session, session_id, ctx)
    # 一次条件更新提交整个清单和字节，避免并发上传只写入部分附件。
    revision = session["revision"]
    session = {**session, "revision": revision + 1, "files": list(manifest.values())}
    if not await ctx.store.cas("upload", session_id, revision, session):
        raise ToolError("REVISION_CONFLICT", "上传失败, 会话已变化，请查询后重试")
    return _view(session, session_id, ctx)


async def _convert(main: dict, attachments: dict, fmt: str) -> Conversion:
    """在独立受限进程中静态解析具名附件。

    :param main: 已校验的主文件记录
    :param attachments: 明确授权的依赖
    :param fmt: 解析格式
    :return: 可持久化的脚本和清单
    """
    message = json.dumps({"main": main, "dependencies": attachments, "format": fmt}).encode()
    async with _PARSER_SLOTS:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-m",
            "applications.mcp.import_worker",
            cwd=Path(__file__).resolve().parents[2],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(message), timeout=15)
        except TimeoutError:
            raise ToolError("PARSE_LIMIT", "导入失败, 静态解析超时，请拆分源文件") from None
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    if process.returncode:
        raise ToolError("PARSE_LIMIT", "导入失败, 静态解析进程未完成，请拆分并核对源文件")
    reply = json.loads(output)
    if "error" in reply:
        raise ToolError(**reply["error"])
    return Conversion(**reply["result"])


async def _assistance(ctx: Any, req: Start, fmt: str) -> dict:
    """核验复审候选与当前文件及用户私有预览一致。

    :param ctx: 账号私有上下文
    :param req: 导入参数
    :param fmt: 已识别的格式
    :return: 组件编号对应的候选和审核状态
    :raises ToolError: 候选重复、来源不符或未经过预览
    """
    proposals = {c.node_ref: c.expression for c in req.candidates}
    if fmt != "jmeter" or not proposals or len(proposals) != len(req.candidates):
        raise ToolError("INVALID_ARGUMENT", "导入失败, 仅JMX支持非空且不重复的候选")
    if req.approved_import_id:
        previous = await _owned(ctx, "import", req.approved_import_id)
        review = previous.get("candidate_review")
        if not review or review != [req.file_id, req.enabled_only, proposals]:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 候选或来源已改变，请重新预览")
    return {ref: {"expression": expr, "approved": bool(req.approved_import_id)} for ref, expr in proposals.items()}


async def _start(ctx: Any, req: Start) -> dict:
    """检查清单并幂等生成一个持久草稿。

    :param ctx: 账号上下文
    :param req: 导入请求
    :return: 转换任务回执
    :raises ToolError: 资源归属或清单不符合约定
    """
    await ctx.check_project(req.project_id)
    key = hashlib.sha256(req.request_id.encode()).hexdigest()
    # 沿用旧任务的指纹，显式限定启用组时才加入新选项。
    excluded = set() if req.enabled_only else {"enabled_only"}
    if not req.candidates:
        excluded.add("candidates")
    if not req.approved_import_id:
        excluded.add("approved_import_id")
    if req.env_name is None:
        excluded.add("env_name")
    fingerprint = hashlib.sha256(req.model_dump_json(exclude=excluded).encode()).hexdigest()
    existing = await ctx.store.get("import", key)
    if existing:
        if existing["fingerprint"] != fingerprint:
            raise ToolError("REQUEST_KEY_REUSED", "导入失败, 同一请求键对应其他文件清单")
        return await resume(ctx, key, existing)
    session_key, _, file_digest = req.file_id.partition(".")
    if not re.fullmatch(r"[0-9a-f]{64}", file_digest):
        raise ToolError("NOT_FOUND", "导入失败, 文件句柄无效或已过期")
    session = await ctx.store.get("upload", session_key)
    if not session or session["project_id"] != req.project_id:
        raise ToolError("NOT_FOUND", "导入失败, 所选主文件不可见")
    manifest = {f["file_id"]: f for f in session["files"]}
    item = manifest.get(req.file_id)
    if not item or item["role"] != "main":
        raise ToolError("NOT_FOUND", "导入失败, 主文件上传未完成")
    main = {**item, "project_id": req.project_id}
    fmt = _FORMATS[PurePath(main["name"]).suffix.lower()]
    if req.candidates or req.approved_import_id:
        main["assistance"] = await _assistance(ctx, req, fmt)
    if req.env_name and fmt != "jmeter":
        raise ToolError("INVALID_ARGUMENT", "导入失败, 仅JMX文件支持指定执行环境")
    if req.enabled_only:
        if fmt != "jmeter" or req.target:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 仅支持新建JMX草稿时选择启用组")
        main["enabled_only"] = True
    if req.format not in {fmt, "auto"}:
        raise ToolError("INVALID_ARGUMENT", "导入失败, 所选格式与主文件不符")
    attachments = {}
    for dep in req.dependencies:
        item = manifest.get(dep.file_id)
        if not item or item["name"] != dep.name or item["role"] != "dependency" or dep.name in attachments:
            raise ToolError("INVALID_ARGUMENT", "导入失败, 依赖清单重复或不属于当前会话")
        attachments[dep.name] = {"file_id": dep.file_id, "content_base64": item["content_base64"]}
    source = {"main": main, "attachments": attachments, "format": fmt, "request": req.model_dump(mode="json")}
    total_bytes = main["bytes"] + sum(manifest[d.file_id]["bytes"] for d in req.dependencies)
    if total_bytes > ASYNC_BYTES:
        return await enqueue(ctx, key, fingerprint, source)
    record = await complete_source(ctx, key, fingerprint, source)
    await ctx.store.cas("import", key, 0, record)
    return (await ctx.store.get("import", key))["result"]


async def complete_source(ctx: Any, key: str, fingerprint: str, source: dict) -> dict:
    """解析已登记的来源并复用同一草稿键生成最终回执。

    :param ctx: 当前身份与私有存储
    :param key: 导入任务键
    :param fingerprint: 幂等请求指纹
    :param source: 由收件会话核对并冻结的上传输入
    :return: 准备以条件更新保存的最终记录
    """
    req = Start.model_validate(source["request"])
    main, attachments, fmt = source["main"], source["attachments"], source["format"]
    try:
        result = await _convert(main, attachments, fmt)
    except ToolError as error:
        result = Conversion(main["file_id"])
        result.record(error.details or {}, "unsupported", error.code, str(error), [])
    data = {
        "import_id": key,
        "project_id": req.project_id,
        "status": "failed",
        "progress": 100,
        "issues": result.issues,
        "summary": {
            "script_count": len(result.scripts),
            "step_count": sum(1 for _ in step_entries(result.scripts)),
            "by_category": {
                group: sum(i["category"] == group for i in result.items)
                for group in ("mapped", "changed", "unsupported", "config_needed")
            },
        },
        "source_digest": main["digest"],
        "uploader": main.get("uploader"),
        "adapter_version": "1",
    }
    if result.scripts:
        from .drafts import create_import_draft

        try:
            basis = source_record(result, main["digest"], key, fmt)
            metadata = {
                "uploader": main.get("uploader"), "enabled_only": req.enabled_only,
            }
            if fmt == "jmeter":
                from .jmeter_environment import environment_sources

                metadata.update(await environment_sources(ctx, req.project_id, req.env_name, result))
            basis.update(metadata)
            draft = None
            if req.target:
                draft, reason = await merge_target(ctx, req.target, req.project_id, basis)
                if reason:
                    result.record(
                        {}, "changed", "SEPARATE_IMPORT_DRAFT", reason + "，转换结果已另存为独立草稿", []
                    )
                    data["summary"]["by_category"]["changed"] += 1
                    basis = source_record(result, main["digest"], key, fmt)
                    basis.update(metadata)
                data["target_outcome"] = "merged" if draft else "separate"
            if draft is None:
                draft = await create_import_draft(
                    ctx,
                    project_id=req.project_id,
                    scripts=result.scripts,
                    issues=basis["import_issues"],
                    bindings=result.bindings,
                    import_id=key,
                    source_record=basis,
                )
        except ValidationError:
            result.record(
                {}, "unsupported", "DRAFT_LIMIT", "转换后的字段超出草稿支持范围，请缩小脚本后重试", []
            )
            data["summary"]["by_category"]["unsupported"] += 1
        else:
            questions = [q for q in draft["questions"] if q["kind"].startswith("ENV_")]
            if fmt == "jmeter":
                # 合并草稿可能已有其他来源的请求，回执只标记本次导入且仍未绑定的步骤。
                imported = {step["step_key"] for _, step, _ in step_entries(result.scripts)}
                planned = set()
                if "jmeter_environments" in draft:
                    data["jmeter_environments"] = draft["jmeter_environments"]
                    planned = {k for group in draft["jmeter_environments"] for k in group["affected_keys"]}
                unbound = [
                    step["step_key"] for _, step, _ in step_entries(draft["scripts"])
                    if step["step_key"] in imported and step["step_key"] not in planned
                    and step["kind"] in {"http", "tcp"} and not step.get("env_ref")
                ]
                if unbound:
                    result.record(
                        {}, "changed", "JMX_ENV_SKIPPED",
                        "已保留请求，发布前请选择可用配置或确认新增配置", unbound,
                    )
                    data["summary"]["by_category"]["changed"] += 1
            for question in questions:
                result.record(
                    {}, "config_needed", question["kind"], question["prompt"],
                    question["affected_keys"], question=question,
                )
            data["summary"]["by_category"]["config_needed"] += len(questions)
            data.update(
                questions=questions,
                environment_matches=draft["environment_matches"],
                publication_defaults=draft["publication_defaults"],
                draft_id=draft["draft_id"],
                revision=draft["revision"],
                status="partial" if result.issues else "converted",
            )
    elif not result.issues:
        result.record({}, "unsupported", "EMPTY_IMPORT", "文件中未找到可转换的 HTTP 或 TCP 步骤", [])
        data["summary"]["by_category"]["unsupported"] += 1
    data["issue_count"] = len(result.issues)
    data["issues"] = result.issues[:50]
    record = {"result": data, "items": result.items, "fingerprint": fingerprint, "project_id": req.project_id}
    if req.candidates and not req.approved_import_id and data["status"] == "partial":
        proposals = {c.node_ref: c.expression for c in req.candidates}
        reviewed = {i["source_ref"]["node_ref"] for i in result.items if i["code"] == "JMX_AI_REVIEW"}
        if proposals.keys() == reviewed:
            record["candidate_review"] = [req.file_id, req.enabled_only, proposals]
            data["pending_candidates"] = proposals
    return record


async def handle(tool: str, args: dict, ctx: Any) -> dict:
    """执行上传交接、开始导入或分页查询。

    :param tool: MCP工具名
    :param args: 请求参数
    :param ctx: 当前用户的平台上下文
    :return: 工具业务结果
    :raises ToolError: 请求无效或当前用户无权操作
    """
    await ctx.require_route("POST", _IMPORT_PERMISSION)
    try:
        if tool == "prepare_script_upload":
            action = args.get("action")
            if action == "open":
                req = Open.model_validate(args)
                req.project_id = await select_project(req, ctx)
                await ctx.check_project(req.project_id)
                expires = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
                session = {
                    "project_id": req.project_id,
                    "format": req.format,
                    **req.attribution(),
                    "revision": 1,
                    "expires_at": expires,
                    "files": [],
                }
                key = await ctx.store.create("upload", session)
                return _view(session, key, ctx)
            if action == "get":
                get = GetUpload.model_validate(args)
                session = await _owned(ctx, "upload", get.upload_session_id)
                return _view(session, get.upload_session_id, ctx)
            upload = Upload.model_validate(args)
            try:
                files = [
                    (item.name, base64.b64decode(item.content_base64, validate=True)) for item in upload.files
                ]
            except (ValueError, binascii.Error):
                raise ToolError("INVALID_ARGUMENT", "上传失败, 附件编码无效") from None
            return await receive_upload(ctx, upload.upload_session_id, files)
        if tool == "start_script_import":
            return await _start(ctx, Start.model_validate(args))
        if tool == "get_script_import":
            query = GetImport.model_validate(args)
            row = await _owned(ctx, "import", query.import_id)
            items = [item for item in row["items"] if not query.category or item["category"] == query.category]
            start = int(query.cursor)
            end = start + query.limit
            page = items[start:end]
            # 后台导入可能有数百条来源记录，首次查询即展示环境选择，不依赖清单翻页。
            questions = page
            if query.category is None:
                selections = [item for item in items if item.get("question")] if start == 0 else []
                questions = selections + [item for item in page if not item.get("question")]
            return {
                **row["result"],
                "items": page,
                "next_cursor": str(end) if end < len(items) else None,
                "questions": [
                    {
                        "question_id": item["item_id"],
                        "code": item["code"],
                        "prompt": item["description"],
                        "affected_keys": item["affected_keys"],
                        "source_ref": item["source_ref"],
                        **item.get("question", {}),
                    }
                    for item in questions
                    if item["category"] in {"config_needed", "unsupported"}
                ],
            }
    except ValidationError as exc:
        raise ToolError(
            "INVALID_ARGUMENT",
            "请求失败, 导入参数无效",
            {"fields": [e["loc"] for e in exc.errors(include_input=False)]},
        ) from None
    raise ToolError("INVALID_ARGUMENT", "查询失败, 未知的导入工具")
