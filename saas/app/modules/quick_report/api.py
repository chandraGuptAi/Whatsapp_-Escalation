from __future__ import annotations

from fastapi import APIRouter, Depends
import asyncio
from datetime import datetime, timezone
from uuid import uuid4

from app.core.auth import require_scope, tenant_conn
from app.core.reports import RunAccepted
from app.core.reports.runs import require_groups
from app.core.queue import enqueue
from app.core.errors import EscalationError, NotFound
from app.core.tenancy import Principal
from app.shared.ist import resolve_window

from . import service
from .schemas import QuickRunRequest
from .erp_api import extract

router = APIRouter(tags=["quick_report"])


@router.post("/runs", response_model=RunAccepted, status_code=202)
async def start_run(body: QuickRunRequest, principal: Principal = Depends(require_scope("reports:write")),
                    conn=Depends(tenant_conn)):
    if not body.groupIds and not body.files:
        raise EscalationError(400, "Select at least one group or attach a file.")
    if (body.fromDate or body.toDate) and body.hours:
        raise EscalationError(400, "Choose either a rolling period or custom dates.")
    groups = sorted(set(body.groupIds))
    await require_groups(conn, groups)
    if body.contextReportIds:
        cur = await conn.execute("SELECT id FROM app.reports WHERE id = ANY(%s)", (body.contextReportIds,))
        if len(await cur.fetchall()) != len(set(body.contextReportIds)):
            raise NotFound("One or more context reports were not found")
    window = resolve_window(body.model_dump())
    options = {"prompt": body.prompt, "group_ids": [str(value) for value in groups],
               "window_start": datetime.fromtimestamp(window["from"], timezone.utc).isoformat(),
               "window_end": datetime.fromtimestamp(window["to"] + 1, timezone.utc).isoformat(),
               "window_label": window["label"], "outputFormat": body.outputFormat,
               "contextReportIds": [str(value) for value in body.contextReportIds],
               "files": [{"name": file.name, "text": await asyncio.to_thread(extract, file)} for file in body.files]}
    job, created = await enqueue(conn, tenant_id=principal.tenant_id, module_key=service.KEY,
                                 kind="generate", requested_by=principal.user_id, options=options,
                                 idempotency_key=f"quick_report:{principal.user_id or principal.api_key_id}:{body.requestKey or uuid4()}")
    return RunAccepted(job_id=job["id"], status=job["status"], created=created)
