from __future__ import annotations

import asyncio
from datetime import datetime

from app.core.queue import JobContext, JobEmpty
from app.core.reports.ported import messages_for_run, save_result
from app.shared.ist import day
from .engine import service as engine



async def generate(ctx: JobContext) -> None:
    messages = await messages_for_run(ctx)
    if not messages:
        raise JobEmpty("No messages in this window")
    start = int(datetime.fromisoformat(ctx.options["window_start"]).timestamp())
    end = int(datetime.fromisoformat(ctx.options["window_end"]).timestamp())
    groups = {m["group_id"]: m["group_name"] for m in messages}
    options = {**ctx.options, "period": "custom", "fromDate": day(start), "toDate": day(end - 1),
               "groupIds": list(groups)}
    request = engine.prepare(options, [{"group_id": key, "group_name": name} for key, name in groups.items()])
    request.update({"from": start, "to": end})
    await ctx.progress(40, "Building performance report")
    result = await asyncio.to_thread(engine.build, request, options, messages)
    await ctx.progress(90, "Saving")
    await save_result(ctx, result, title="Performance report")
