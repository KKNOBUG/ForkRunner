"""隔离解析附件并将转换结果合并到草稿。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from applications.mcp.errors import ToolError
from applications.mcp.schemas.import_schema import Start
from applications.mcp.services.drafts.rules import step_entries
from .merge import merge_target, source_record
from .result import Conversion


_PARSER_SLOTS = asyncio.Semaphore(2)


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
            "applications.mcp.services.imports.worker",
            cwd=Path(__file__).resolve().parents[4],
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
        from applications.mcp.services.drafts.state import create_import_draft

        try:
            basis = source_record(result, main["digest"], key, fmt)
            metadata = {
                "uploader": main.get("uploader"), "enabled_only": req.enabled_only,
            }
            if fmt == "jmeter":
                from applications.mcp.services.jmeter.environment.planning import environment_sources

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
            record["candidate_review"] = req.candidate_review(proposals)
            data["pending_candidates"] = proposals
    return record
