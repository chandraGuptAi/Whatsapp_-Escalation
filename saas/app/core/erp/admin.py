"""Admin-only views across every user's private workspace. Read-only: nothing here starts a runtime."""

from __future__ import annotations

from contextlib import contextmanager
import sqlite3
import time

from fastapi import APIRouter, Depends, Query, Request

from app.core.auth.erp_headers import CurrentUser
from app.core.erp import users
from app.core.erp.dependencies import user
from app.core.errors import EscalationError
from app.shared.ist import day, midnight


def admin(request: Request, current: CurrentUser = Depends(user)) -> CurrentUser:
    if current.id not in request.app.state.settings.admin_user_ids:
        raise EscalationError(403, "Only admins can view the user list")
    return current


router = APIRouter(prefix="/admin", dependencies=[Depends(admin)], tags=["Escalation admin"])


@contextmanager
def _read(settings):
    """A read connection to one user's storage, without creating tables (unlike Database.initialize)."""
    if settings.database_url:
        import psycopg
        from psycopg import sql
        with psycopg.connect(settings.database_url, connect_timeout=10) as conn:
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(settings.db_schema)))
            yield conn, "%s"
    else:
        conn = sqlite3.connect(f"file:{settings.sqlite_path}?mode=ro", uri=True, timeout=10)
        try:
            yield conn, "?"
        finally:
            conn.close()


def _activity(settings, since: int) -> dict:
    try:
        with _read(settings) as (conn, p):
            groups = conn.execute("SELECT COUNT(*) FROM whatsapp_groups WHERE is_active = 1").fetchone()[0]
            total, today, last = conn.execute(
                f"SELECT COUNT(*), COUNT(*) FILTER (WHERE timestamp >= {p}), MAX(timestamp) FROM messages",
                (since,)).fetchone()
    except Exception:  # storage not created yet, or unreadable: report the user without numbers
        return dict(groups=None, messages=None, messagesToday=None, lastMessageAt=None)
    return dict(groups=int(groups), messages=int(total), messagesToday=int(today),
                lastMessageAt=int(last) if last is not None else None)


@router.get("/users")
def connected_users(request: Request,
                    include_unlinked: bool = Query(False, alias="includeUnlinked")) -> dict:
    """Users who scanned the QR code and linked a WhatsApp account, with that account and their activity.

    includeUnlinked=true also lists registered users who never completed pairing (whatsapp = null)."""
    settings = request.app.state.settings
    runtimes = request.app.state.runtimes
    since = midnight(day(time.time()))
    rows = []
    for user_id, created_at in runtimes.registry.entries():
        private = users.for_user(settings, user_id)
        device = users.linked_device(private)
        if device is None and not include_unlinked:
            continue
        status = runtimes.loaded_status(user_id)
        rows.append(dict(
            userId=user_id,
            addedAt=created_at,
            whatsapp=device,
            state=status["state"] if status else "disconnected",
            **_activity(private, since),
        ))
    rows.sort(key=lambda r: (r["whatsapp"] is None, -(r["messagesToday"] or 0), r["userId"]))
    return dict(
        total=len(rows),
        connected=sum(1 for r in rows if r["state"] == "ready"),
        linked=sum(1 for r in rows if r["whatsapp"]),
        users=rows,
    )
