"""Reuse host identity; optional internal ingestion requires an independent shared secret."""

from __future__ import annotations

import hmac
from fastapi import Depends, Header, Request, HTTPException
from app.core.auth.erp_headers import CurrentUser, get_current_user
from app.core.errors import EscalationError


def user(request: Request, authorization: str = Header(default=""),
         x_user_id: str | None = Header(default=None), x_user_name: str | None = Header(default=None)) -> CurrentUser:
    if request.app.state.settings.identity_mode == "signed":
        from app.core.events.identity import verify_identity
        identity = verify_identity(request.app.state.settings, authorization)
        return CurrentUser(identity['user_id'], identity['user_id'])
    return get_current_user(x_user_id, x_user_name)


def runtime(request: Request, current: CurrentUser = Depends(user)):
    return request.app.state.runtimes.get(current.id)


def internal(request: Request, x_ingest_secret: str | None = Header(default=None)) -> None:
    secret = request.app.state.settings.ingest_secret
    if not secret or not hmac.compare_digest(secret, x_ingest_secret or ""):
        raise EscalationError(401, "Invalid ingestion credentials")


def internal_runtime(request: Request, _: None = Depends(internal), x_user_id: str | None = Header(default=None)):
    owner = (x_user_id or request.app.state.settings.legacy_owner_id).strip()
    if not owner:
        raise HTTPException(400, "Ingestion requires an owner X-User-Id")
    return request.app.state.runtimes.get(owner)
