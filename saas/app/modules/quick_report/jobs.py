from __future__ import annotations

from uuid import UUID

from app.core.queue import JobContext, JobEmpty
from app.core.ai import AIRequest
from app.core.analysis.reports import transcript
from app.core.reports.ported import messages_for_run, save_result
from app.shared.awb import find_awbs

from . import service


async def generate(ctx: JobContext) -> None:
    # Accept queued jobs from the earlier SaaS scaffold as well as the full ERP-style input.
    options = ctx.options
    question = options.get("prompt") or options.get("question", "")
    messages = await messages_for_run(ctx)
    files = options.get("files", [])
    if not messages and not files:
        raise JobEmpty("No messages or files in this window")
    text = f"Operator request:\n{question}\nPeriod: {options.get('window_label', '')}\n"
    if options.get("outputFormat") == "detailed":
        text += "Depth: detailed analysis. Cover every distinct issue with evidence.\n"
    previous_ids = [UUID(value) for value in options.get("contextReportIds", [])]
    if previous_ids:
        async with ctx.tenant() as conn:
            cur = await conn.execute("SELECT id, summary_md FROM app.reports WHERE id = ANY(%s)", (previous_ids,))
            for previous in await cur.fetchall():
                text += f"\nPrevious report {previous['id']}:\n{previous['summary_md'][:20000]}\n"
    for file in files:
        text += f"\nAttached file: {file['name']}\n{file['text']}\n"
    groups = sorted({m["group_id"] for m in messages})
    for group in groups:
        rows = [m for m in messages if m["group_id"] == group]
        text += f"\nGroup: {rows[0]['group_name']}\n{transcript(rows)}\n"
    await ctx.progress(40, "Analysing")
    gateway = ctx.services["ai"]
    request = AIRequest(purpose="quick_report", prompt_version=service.PROMPT_VERSION,
                        system_prompt=service.system_prompt(), text=text,
                        personal_values={m["author_name"]: "name" for m in messages if m["author_name"]},
                        keep_values=frozenset(find_awbs(text)), job_id=ctx.job_id)
    report = await gateway.complete_text(ctx.db, ctx.tenant_id, request)
    await ctx.progress(90, "Saving")
    await save_result(ctx, {"report": report, "messageCount": len(messages),
                            "windowLabel": options.get("window_label")}, title=question[:120], summary=report,
                      prompt_version=service.PROMPT_VERSION, model=gateway.provider.model)
