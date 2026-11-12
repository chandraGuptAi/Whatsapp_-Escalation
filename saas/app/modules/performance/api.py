from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import Field

from app.core.auth import require_scope, tenant_conn
from app.core.reports import GroupRunRequest, RunAccepted, start_group_run
from app.core.tenancy import Principal
from app.core.analysis.directory import validate_mappings

from . import service

router = APIRouter(tags=["performance"])


class PerformanceRunRequest(GroupRunRequest):
    mappings: dict = Field(default_factory=dict)


@router.post("/runs", response_model=RunAccepted, status_code=202)
async def start_run(body: PerformanceRunRequest, principal: Principal = Depends(require_scope("reports:write")),
                    conn=Depends(tenant_conn)):
    return await start_group_run(conn, principal, module_key=service.KEY, kind="generate", body=body,
                                 extra={"mappings": validate_mappings(body.mappings)})
