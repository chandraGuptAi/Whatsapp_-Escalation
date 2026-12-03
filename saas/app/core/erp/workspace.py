"""Overview, connection, usage, activity policy and schedule endpoints."""

from __future__ import annotations

import time
from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from app.core.errors import EscalationError
from app.core.erp.dependencies import runtime, user
from app.core.erp.schemas import Policy, Schedule
from app.shared.ist import day, midnight

router = APIRouter(dependencies=[Depends(user)], tags=["Escalation workspace"])


@router.get("/overview")
def overview(r=Depends(runtime)) -> dict:
    groups = r.groups.list()
    reports = r.reports.history()
    return dict(
        summary=dict(
            tracked_groups=len(groups),
            messages_today=sum(g["today_messages"] for g in groups),
            reports_generated=len(reports),
            last_analysis=reports[0]["created_at"] if reports else None,
        ),
        recentReports=reports[:5],
    )


@router.get("/whatsapp/status")
def connection(r=Depends(runtime)) -> dict:
    return r.whatsapp.status()


@router.post("/whatsapp/reconnect")
def reconnect(r=Depends(runtime)) -> dict:
    return r.whatsapp.reconnect()


@router.post("/whatsapp/unlink")
def unlink(request: Request, current=Depends(user)) -> dict:
    request.app.state.runtimes.unlink(current.id)
    return {"ok": True}


class DeleteData(BaseModel):
    confirm: str = ""


@router.delete("/me/data")
def delete_data(body: DeleteData, request: Request, current=Depends(user)) -> dict:
    if body.confirm != "DELETE":
        raise EscalationError(400, "Type DELETE to confirm permanent deletion")
    request.app.state.runtimes.delete_data(current.id)
    return {"ok": True}


@router.get("/usage")
def usage(limit: int = Query(200, ge=1, le=1000), r=Depends(runtime)) -> dict:
    # The Usage & Costs page shows only DeepSeek spend; other models (e.g. Gemini facts) stay logged but hidden here.
    only = r.settings.usage_model_prefix
    return dict(
        rate=r.settings.usd_inr,
        total=r.reports.usage_totals(model_prefix=only),
        today=r.reports.usage_totals(midnight(day(time.time())), model_prefix=only),
        last24h=r.reports.usage_totals(int(time.time()) - 86400, model_prefix=only),
        log=r.reports.usage_log(limit, model_prefix=only),
    )


@router.get("/settings/group-activity")
def policy(r=Depends(runtime)) -> dict:
    return {"policy": r.groups.policy()}


@router.put("/settings/group-activity")
def save_policy(body: Policy, r=Depends(runtime)) -> dict:
    return {"policy": r.groups.set_policy(body.days, body.enabled)}


@router.get("/schedules")
def schedules(r=Depends(runtime)) -> dict:
    return {"schedules": r.preferences.schedules()}


@router.post("/schedules")
def add_schedule(body: Schedule, r=Depends(runtime)) -> dict:
    r.preferences.save_schedule(body.model_dump())
    return {"ok": True}


@router.put("/schedules/{schedule_id}")
def update_schedule(schedule_id: int, body: Schedule, r=Depends(runtime)) -> dict:
    r.preferences.save_schedule(body.model_dump(), schedule_id)
    return {"ok": True}


@router.delete("/schedules/{schedule_id}")
def delete_schedule(schedule_id: int, r=Depends(runtime)) -> dict:
    r.preferences.delete_schedule(schedule_id)
    return {"ok": True}
