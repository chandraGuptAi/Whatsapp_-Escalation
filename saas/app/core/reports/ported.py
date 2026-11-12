"""Tenant-scoped loading and persistence for ported report engines."""
from datetime import datetime
import hashlib
import json
from uuid import UUID

from psycopg.types.json import Jsonb

from ..queue import PermanentJobError
from .source import load_messages, finalize


async def messages_for_run(ctx):
    group_ids = [UUID(value) for value in ctx.options["group_ids"]]
    start = datetime.fromisoformat(ctx.options["window_start"])
    end = datetime.fromisoformat(ctx.options["window_end"])
    await ctx.progress(5, "Loading messages")
    async with ctx.tenant() as conn:
        messages = finalize(await load_messages(conn, group_ids, int(start.timestamp()), int(end.timestamp())))
    if len(messages) > 100000:
        raise PermanentJobError("Source limits exceeded: select a smaller window")
    return messages


async def save_result(ctx, content, *, title, summary="", prompt_version="deterministic-v1", model="deterministic"):
    """One result per job, including retries after a worker interruption."""
    payload = json.dumps(content, sort_keys=True, ensure_ascii=False)
    async with ctx.tenant() as conn:
        # Lock the job to make the check/insert atomic and respect cancellation before saving.
        cur = await conn.execute("SELECT id FROM app.jobs WHERE id = %s AND status = 'running' FOR UPDATE", (ctx.job_id,))
        if await cur.fetchone() is None:
            from ..queue.worker import JobCancelled
            raise JobCancelled("Job was cancelled")
        cur = await conn.execute("SELECT id FROM app.reports WHERE job_id = %s", (ctx.job_id,))
        existing = await cur.fetchone()
        if existing:
            return existing["id"]
        cur = await conn.execute(
            """INSERT INTO app.reports
               (tenant_id, job_id, module_key, title, window_start, window_end, content,
                summary_md, content_hash, prompt_version, model, validation_status, created_by)
               SELECT %s, j.id, j.module_key, %s, %s, %s, %s, %s, %s, %s, %s, 'passed', j.requested_by
                 FROM app.jobs j WHERE j.id = %s RETURNING id""",
            (ctx.tenant_id, title, datetime.fromisoformat(ctx.options["window_start"]),
             datetime.fromisoformat(ctx.options["window_end"]), Jsonb(content), summary,
             hashlib.sha256(payload.encode()).hexdigest(), prompt_version, model, ctx.job_id),
        )
        report_id = (await cur.fetchone())["id"]
        await cur.executemany(
            "INSERT INTO app.report_groups (tenant_id, report_id, group_id) VALUES (%s, %s, %s)",
            [(ctx.tenant_id, report_id, UUID(value)) for value in ctx.options["group_ids"]],
        )
    return report_id
