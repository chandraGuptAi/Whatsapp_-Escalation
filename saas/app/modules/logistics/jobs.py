from __future__ import annotations

import asyncio
from datetime import datetime

from app.core.queue import JobContext, JobEmpty
from app.core.reports.ported import messages_for_run, save_result
from app.shared.logistics.engine import build_report



async def generate(ctx: JobContext) -> None:
    messages = await messages_for_run(ctx)
    if not messages:
        raise JobEmpty("No messages in this window")
    await ctx.progress(40, "Building logistics report")
    request = {**ctx.options,
               "from": int(datetime.fromisoformat(ctx.options["window_start"]).timestamp()),
               "to": int(datetime.fromisoformat(ctx.options["window_end"]).timestamp())}
    result = await asyncio.to_thread(build_report, messages, request)
    for index, record in enumerate(result["records"], 1):
        record["recordId"] = str(index)
    await ctx.progress(90, "Saving")
    await save_result(ctx, result, title="Logistics report")
