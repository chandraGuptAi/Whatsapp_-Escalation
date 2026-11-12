from __future__ import annotations

from fastapi import APIRouter, Depends
from typing import Literal

from app.core.auth import require_scope, tenant_conn
from app.core.reports import GroupRunRequest, RunAccepted, start_group_run
from app.core.tenancy import Principal

from . import service

router = APIRouter(tags=["logistics"])


class LogisticsRunRequest(GroupRunRequest):
    mode: Literal["enhanced", "legacy"] = "enhanced"
    view: Literal["history", "daily"] = "history"


@router.post("/runs", response_model=RunAccepted, status_code=202)
async def start_run(body: LogisticsRunRequest, principal: Principal = Depends(require_scope("reports:write")),
                    conn=Depends(tenant_conn)):
    return await start_group_run(conn, principal, module_key=service.KEY, kind="generate", body=body,
                                 extra={"mode": body.mode, "view": body.view})
