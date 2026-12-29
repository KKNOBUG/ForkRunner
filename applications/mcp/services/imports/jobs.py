"""为较大的导入清单保存派发状态并恢复中断的解析任务。"""

import asyncio
from datetime import datetime, timedelta, timezone
import time
from typing import Any

from kombu.exceptions import OperationalError

from applications.mcp.errors import ToolError
from applications.mcp.storage.store import user_store
from applications.mcp.tasks import IMPORT_TASK_NAME as TASK_NAME

ASYNC_BYTES = 64 * 1024
_DISPATCH_RETRY_SECONDS = 30
_CLAIM_SECONDS = 120


def dispatch_task(owner: int, key: str) -> None:
    """向平台现有默认队列投递仅包含账号和任务键的消息。

    :param owner: 已鉴权的账号标识
    :param key: 已落库的任务键
    :return: 无
    """
    from celery_scheduler.celery_worker import celery

    celery.send_task(TASK_NAME, args=[owner, key], ignore_result=True, retry=False)


async def enqueue(ctx: Any, key: str, fingerprint: str, source: dict) -> dict:
    """先固定限时来源附件再原子登记待派发任务。

    :param ctx: 已鉴权上下文
    :param key: 任务键
    :param fingerprint: 请求指纹
    :param source: 已校验的不可变文件内容与目标
    :return: 派发后可轮询的任务回执
    """
    version = getattr(ctx, "token_version", None)
    if type(version) is not int:
        raise ToolError("UNAUTHENTICATED", "导入失败, 当前账号缺少可核验的身份版本")
    project_id = source["request"]["project_id"]
    payload = {
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
        "fingerprint": fingerprint,
        "source": source,
    }
    payload_key = "import_" + key
    existing_payload = await ctx.store.get("file", payload_key)
    if not existing_payload:
        await ctx.store.cas("file", payload_key, 0, payload)
        existing_payload = await ctx.store.get("file", payload_key)
    if existing_payload["fingerprint"] != fingerprint:
        raise ToolError("REQUEST_KEY_REUSED", "导入失败, 同一请求键对应其他文件清单")
    grant = ctx.delegated
    actor = {"owner": ctx.user_id, "token_version": version, "kind": grant["kind"]}
    if grant["kind"] in {"oauth", "whitelist"}:
        actor["grant_key"] = grant["key"]
    job = {
        "phase": "queued",
        "revision": 1,
        "actor": actor,
        "fingerprint": fingerprint,
        "project_id": project_id,
        "items": [],
        "result": {
            "import_id": key, "project_id": project_id, "status": "queued", "progress": 0,
            "issues": [], "uploader": source["main"].get("uploader"),
        },
    }
    if not await ctx.store.cas("import", key, 0, job):
        job = await ctx.store.get("import", key)
        if job["fingerprint"] != fingerprint:
            raise ToolError("REQUEST_KEY_REUSED", "导入失败, 同一请求键对应其他文件清单")
    return await resume(ctx, key, job)


async def resume(ctx: Any, key: str, job: dict) -> dict:
    """在显式重试时重新派发未送达或长期未被领取的任务。

    :param ctx: 前台请求上下文
    :param key: 已登记任务键
    :param job: 当前任务快照
    :return: 当前进度及派发状态
    """
    phase = job.get("phase")
    if phase not in {"queued", "parsing"}:
        return job["result"]
    now = time.time()
    if (
        phase == "parsing"
        and job["lease_until"] > now
        or job.get("last_attempt", 0) + _DISPATCH_RETRY_SECONDS > now
        and job.get("delivery") != "unavailable"
    ):
        return job["result"]
    revision = job["revision"]
    result = {**job["result"], "status": "queued", "progress": 0, "issues": [], "dispatch_status": "sending"}
    sending = {
        **job,
        "phase": "queued",
        "revision": revision + 1,
        "last_attempt": now,
        "delivery": "sending",
        "result": result,
    }
    if await ctx.store.cas("import", key, revision, sending):
        try:
            await asyncio.to_thread(dispatch_task, ctx.user_id, key)
            delivery = "sent"
        except (OperationalError, OSError, TimeoutError):
            delivery = "unavailable"
            result["issues"] = [
                {
                    "code": "QUEUE_UNAVAILABLE",
                    "severity": "warning",
                    "message": "导入已登记，队列暂不可用，请用原请求键重试",
                }
            ]
        result["dispatch_status"] = delivery
        await ctx.store.cas(
            "import",
            key,
            revision + 1,
            {**sending, "revision": revision + 2, "delivery": delivery, "result": result},
        )
    return (await ctx.store.get("import", key))["result"]


async def execute_job(owner: int, key: str) -> dict:
    """由后台消息原子领取任务并仅向原账号提交解析结果。

    :param owner: 消息记录的任务归属账号
    :param key: 任务键
    :return: 完成状态或重投应等待的秒数
    """
    from .actor import worker_context
    from .conversion import complete_source

    store = user_store(owner)
    job = await store.get("import", key)
    if not job or job.get("phase") not in {"queued", "parsing"}:
        return {"status": "finished" if job else "missing"}
    now = time.time()
    if job["phase"] == "parsing" and job["lease_until"] > now:
        return {"retry_after": max(1, int(job["lease_until"] - now) + 1)}
    revision = job["revision"]
    result = {**job["result"], "status": "parsing", "progress": 20, "issues": [], "dispatch_status": "received"}
    claimed = {
        **job,
        "phase": "parsing",
        "revision": revision + 1,
        "lease_until": now + _CLAIM_SECONDS,
        "result": result,
    }
    if not await store.cas("import", key, revision, claimed):
        return {"retry_after": 1}
    try:
        ctx = await worker_context(owner, job["actor"], store, job["project_id"])
        payload = await store.get("file", "import_" + key)
        if not payload or payload["fingerprint"] != job["fingerprint"]:
            raise ToolError("ATTACHMENTS_EXPIRED", "导入失败, 原件保留时间已过，请重新上传")
        final = await complete_source(ctx, key, job["fingerprint"], payload["source"])
    except ToolError as err:
        final = {
            "project_id": job["project_id"],
            "fingerprint": job["fingerprint"],
            "items": [],
            "result": {
                **result,
                "status": "failed",
                "progress": 100,
                "issues": [{"code": err.code, "message": err.message, "severity": "blocking"}],
            },
        }
    if await store.cas("import", key, revision + 1, {**final, "revision": revision + 2, "phase": "finished"}):
        await store.take("file", "import_" + key)
    return {"status": final["result"]["status"]}
