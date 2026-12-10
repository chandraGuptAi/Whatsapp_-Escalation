"""Admin workspace API.

Every employee keeps a private runtime/database. This module only adds a registry-level hierarchy
(managers and manager->employee assignments, one manager per employee) plus an audit trail, and reads
employee data through the existing per-user storage. Access: admins (ESCALATION_ADMIN_USER_IDS) see
everyone; a manager sees only the employees assigned to them.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import Field

from app.core.analysis.reports import prompt, transcript
from app.core.erp import users as storage
from app.core.erp.dependencies import user
from app.core.erp.schemas import Input
from app.core.erp.storage.database import Database
from app.core.errors import EscalationError
from app.shared.documents import export
from app.shared.ist import day, midnight, resolve_window

router = APIRouter(prefix="/admin", dependencies=[Depends(user)], tags=["Escalation admin"])

SNAPSHOT_TTL = 30
MAX_TRANSCRIPT_CHARS = 400_000
_snapshot = {"at": 0.0, "data": {}}
_snapshot_lock = threading.Lock()
_ready = set()
_dbs = {}


# ---------------------------------------------------------------- registry (hierarchy + audit)

class Org:
    """Hierarchy tables live next to the registry's users table, so no per-user schema changes."""

    def __init__(self, request: Request):
        self.registry = request.app.state.runtimes.registry
        self.postgres = bool(self.registry.settings.database_url)

    def t(self, name: str) -> str:
        return ("escalation_registry." if self.postgres else "") + name

    def q(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.postgres else sql

    def run(self, work):
        with self.registry._connection() as conn:
            self.registry._table(conn)
            key = (self.registry.settings.database_url or self.registry.settings.sqlite_path)
            if key not in _ready:
                auto = "BIGSERIAL PRIMARY KEY" if self.postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
                conn.execute(f"CREATE TABLE IF NOT EXISTS {self.t('admin_managers')} "
                             "(user_id TEXT PRIMARY KEY, promoted_by TEXT, promoted_at BIGINT NOT NULL)")
                conn.execute(f"CREATE TABLE IF NOT EXISTS {self.t('admin_assignments')} "
                             "(employee_id TEXT PRIMARY KEY, manager_id TEXT NOT NULL, assigned_by TEXT, assigned_at BIGINT NOT NULL)")
                conn.execute(f"CREATE INDEX IF NOT EXISTS idx_admin_assign_manager ON {self.t('admin_assignments')}(manager_id)")
                conn.execute(f"CREATE TABLE IF NOT EXISTS {self.t('admin_audit')} "
                             f"(id {auto}, ts BIGINT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT, detail TEXT)")
                _ready.add(key)
            return work(conn)

    def rows(self, sql: str, args: tuple = ()):
        return self.run(lambda c: c.execute(self.q(sql), args).fetchall())

    def user_ids(self) -> list[str]:
        return self.registry.users()

    def managers(self) -> set[str]:
        return {r[0] for r in self.rows(f"SELECT user_id FROM {self.t('admin_managers')}")}

    def assignments(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self.rows(f"SELECT employee_id, manager_id FROM {self.t('admin_assignments')}")}

    def audit(self, conn, actor: str, action: str, target: str, detail: str = "") -> None:
        conn.execute(self.q(f"INSERT INTO {self.t('admin_audit')}(ts,actor,action,target,detail) VALUES(?,?,?,?,?)"),
                     (int(time.time()), actor, action, target, detail[:500]))

    def log(self, actor: str, action: str, target: str, detail: str = "") -> None:
        self.run(lambda c: self.audit(c, actor, action, target, detail))


def admin_ids(request: Request) -> set[str]:
    return set(request.app.state.settings.admin_user_ids)


class Viewer:
    def __init__(self, request: Request, current):
        self.id = current.id
        self.org = Org(request)
        self.is_admin = current.id in admin_ids(request)
        self.team = {e for e, m in self.org.assignments().items() if m == current.id}
        self.is_manager = current.id in self.org.managers()

    @property
    def role(self) -> str:
        return "admin" if self.is_admin else "manager" if self.is_manager else "none"

    def can_see(self, uid: str) -> bool:
        return self.is_admin or uid in self.team


def viewer(request: Request, current=Depends(user)) -> Viewer:
    value = Viewer(request, current)
    if value.role == "none":
        raise EscalationError(403, "Only admins and managers can open the Admin workspace.")
    return value


def admin_only(v: Viewer = Depends(viewer)) -> Viewer:
    if not v.is_admin:
        raise EscalationError(403, "Only admins can change roles and assignments.")
    return v


# ---------------------------------------------------------------- employee data (read-only, per-user storage)

def handle(request: Request, uid: str):
    """The employee's running database if there is one, else a cached lightweight handle."""
    runtimes = request.app.state.runtimes
    live = runtimes.loaded(uid)
    if live:
        return live.db
    if uid not in _dbs:
        _dbs[uid] = Database(storage.for_user(request.app.state.settings, uid))
    return _dbs[uid]


def connection(request: Request, uid: str) -> dict:
    runtimes = request.app.state.runtimes
    live = runtimes.loaded(uid)
    if live:
        status = live.whatsapp.status()
        return dict(state=status.get("state", "unknown"), transport=status.get("transport"), message=status.get("message"),
                    hasSession=status.get("hasSession"), loaded=True)
    linked = Path(storage.for_user(request.app.state.settings, uid).whatsapp_session_path).exists()
    return dict(state="offline" if linked else "not_linked", transport=None, hasSession=linked, loaded=False,
                message="Workspace idle; WhatsApp reconnects when the employee opens it." if linked else "WhatsApp is not linked.")


def stats(request: Request, uid: str) -> dict:
    start = midnight(day(time.time()))
    try:
        db = handle(request, uid)
        total = db.read("SELECT COUNT(*) AS n, MAX(timestamp) AS last FROM messages")[0]
        groups = {r["group_id"] for r in db.read("SELECT group_id FROM whatsapp_groups WHERE is_active=1")}
        today = {(r["group_id"], r["wa_id"] or f"{r['timestamp']}:{r['author']}:{(r['body'] or '')[:40]}")
                 for r in db.read("SELECT group_id, wa_id, timestamp, author, body FROM messages WHERE timestamp>=?", (start,))}
        return dict(groups=groups, today=today, messages=total["n"], last=total["last"], error=None)
    except Exception:
        return dict(groups=set(), today=set(), messages=0, last=None, error="Workspace data is unavailable")


def snapshot(request: Request, force: bool = False) -> dict:
    with _snapshot_lock:
        if not force and time.time() - _snapshot["at"] < SNAPSHOT_TTL and _snapshot["data"]:
            return _snapshot["data"]
        _snapshot["data"] = {uid: stats(request, uid) for uid in Org(request).user_ids()}
        _snapshot["at"] = time.time()
        return _snapshot["data"]


def employee_row(request: Request, uid: str, data: dict, managers: set, assigned: dict) -> dict:
    link = connection(request, uid)
    return dict(userId=uid, role="manager" if uid in managers else "employee", managerId=assigned.get(uid),
                state=link["state"], transport=link["transport"], groups=len(data["groups"]), messages=data["messages"],
                messagesToday=len(data["today"]), lastMessageAt=data["last"], error=data["error"])


def team_summary(manager_id: str, rows: dict, data: dict, assigned: dict) -> dict:
    members = sorted(e for e, m in assigned.items() if m == manager_id and e in rows)
    groups, today = set(), set()
    for e in members:
        groups |= data[e]["groups"]
        today |= data[e]["today"]
    last = max((data[e]["last"] or 0 for e in members), default=0) or None
    return dict(userId=manager_id, staff=len(members), connected=sum(rows[e]["state"] == "ready" for e in members),
                uniqueGroups=len(groups), messagesToday=len(today), lastMessageAt=last, employeeIds=members)


@router.get("/me")
def me(v: Viewer = Depends(viewer)) -> dict:
    return dict(userId=v.id, role=v.role, canManage=v.is_admin)


@router.get("/users")
def users(request: Request, refresh: bool = False, v: Viewer = Depends(viewer)) -> dict:
    """Every linked WhatsApp user the viewer may see (admin: all, manager: their team), for the staff table."""
    data = snapshot(request, refresh)
    added = dict(v.org.rows(f"SELECT user_id, created_at FROM {v.org.t('users')}"))
    rows = []
    for uid in (u for u in data if v.can_see(u)):
        link, live = connection(request, uid), request.app.state.runtimes.loaded(uid)
        info = (live.whatsapp.status() if live else {}) or {}
        number = info.get("number") or info.get("phone")
        rows.append(dict(
            userId=uid, addedAt=added.get(uid),
            whatsapp=dict(number=number, name=info.get("name"), businessName=info.get("businessName"),
                          platform=info.get("platform") or link["transport"]) if number or link["state"] != "not_linked" else None,
            state=link["state"], groups=len(data[uid]["groups"]), messages=data[uid]["messages"],
            messagesToday=len(data[uid]["today"]), lastMessageAt=data[uid]["last"]))
    return dict(total=len(rows), connected=sum(r["state"] == "ready" for r in rows),
                linked=sum(r["state"] != "not_linked" for r in rows), users=rows)


@router.get("/overview")
def overview(request: Request, refresh: bool = False, v: Viewer = Depends(viewer)) -> dict:
    data = snapshot(request, refresh)
    managers, assigned = v.org.managers(), v.org.assignments()
    visible = [uid for uid in data if v.can_see(uid)]
    rows = {uid: employee_row(request, uid, data[uid], managers, assigned) for uid in visible}
    staff = [r for r in rows.values() if r["role"] == "employee"]
    today = set().union(*(data[uid]["today"] for uid in rows)) if rows else set()
    return dict(
        role=v.role, canManage=v.is_admin,
        kpis=dict(totalEmployees=len(rows), connected=sum(r["state"] == "ready" for r in rows.values()),
                  managers=sum(r["role"] == "manager" for r in rows.values()),
                  unassigned=sum(r["managerId"] is None for r in staff),
                  messagesToday=len(today), pendingQr=sum(r["state"] == "qr_required" for r in rows.values())),
        employees=list(rows.values()),
        managers=[team_summary(m, rows, data, assigned) for m in sorted(managers) if m in rows],
        cachedAt=int(_snapshot["at"]),
    )


# ---------------------------------------------------------------- roles and assignments (admin only, audited)

class Promote(Input):
    userIds: list[str] = Field(min_length=1, max_length=200)


class Assign(Input):
    employeeIds: list[str] = Field(min_length=1, max_length=500)
    managerId: str | None = Field(default=None, max_length=100)


def known(v: Viewer, ids: list[str]) -> list[str]:
    ids = list(dict.fromkeys(i.strip() for i in ids))
    missing = set(ids) - set(v.org.user_ids())
    if missing:
        raise EscalationError(404, "Unknown employee: " + ", ".join(sorted(missing)[:5]))
    return ids


@router.get("/managers")
def list_managers(request: Request, v: Viewer = Depends(viewer)) -> dict:
    """Everyone currently promoted to manager (as saved in admin_managers), for the assign/transfer picker."""
    known_ids, assigned = set(v.org.user_ids()), v.org.assignments()
    rows = v.org.rows(f"SELECT user_id, promoted_by, promoted_at FROM {v.org.t('admin_managers')} ORDER BY promoted_at")
    out = []
    for uid, by, at in rows:
        if uid not in known_ids or not (v.is_admin or uid == v.id):
            continue
        info, link = whatsapp_info(request, uid), connection(request, uid)
        out.append(dict(userId=uid, name=info["name"], number=info["number"], state=link["state"],
                        staff=sum(1 for m in assigned.values() if m == uid), promotedBy=by, promotedAt=at))
    return {"managers": out, "total": len(out)}


@router.post("/managers")
def promote(body: Promote, request: Request, v: Viewer = Depends(admin_only)) -> dict:
    ids = known(v, body.userIds)
    assigned = v.org.assignments()

    def work(conn):
        for uid in ids:
            # A manager cannot also be someone's report: that would create a chain/cycle.
            if uid in assigned:
                conn.execute(v.org.q(f"DELETE FROM {v.org.t('admin_assignments')} WHERE employee_id=?"), (uid,))
                v.org.audit(conn, v.id, "unassign", uid, f"from {assigned[uid]} (promoted)")
            conn.execute(v.org.q(f"INSERT INTO {v.org.t('admin_managers')}(user_id,promoted_by,promoted_at) VALUES(?,?,?) "
                                 "ON CONFLICT(user_id) DO NOTHING"), (uid, v.id, int(time.time())))
            v.org.audit(conn, v.id, "promote_manager", uid)

    v.org.run(work)
    return {"ok": True, "promoted": len(ids)}


@router.post("/managers/{manager_id}/demote")
def demote(manager_id: str, request: Request, v: Viewer = Depends(admin_only)) -> dict:
    if any(m == manager_id for m in v.org.assignments().values()):
        raise EscalationError(409, "Reassign or unassign this manager's employees before removing the manager role.")

    def work(conn):
        conn.execute(v.org.q(f"DELETE FROM {v.org.t('admin_managers')} WHERE user_id=?"), (manager_id,))
        v.org.audit(conn, v.id, "demote_manager", manager_id)

    v.org.run(work)
    return {"ok": True}


@router.post("/assignments")
def assign(body: Assign, request: Request, v: Viewer = Depends(admin_only)) -> dict:
    ids = known(v, body.employeeIds)
    managers, current = v.org.managers(), v.org.assignments()
    target = body.managerId
    if target is not None:
        if target not in managers:
            raise EscalationError(400, "Choose a manager. Promote the person to manager first.")
        if target in ids:
            raise EscalationError(400, "A manager cannot report to themselves.")
    bad = [i for i in ids if i in managers]
    if bad:
        raise EscalationError(400, f"{bad[0]} is a manager; managers cannot be assigned to another manager.")

    def work(conn):
        changed = 0
        for uid in ids:
            before = current.get(uid)
            if before == target:
                continue
            if target is None:
                conn.execute(v.org.q(f"DELETE FROM {v.org.t('admin_assignments')} WHERE employee_id=?"), (uid,))
                v.org.audit(conn, v.id, "unassign", uid, f"from {before}")
            else:
                conn.execute(v.org.q(f"INSERT INTO {v.org.t('admin_assignments')}(employee_id,manager_id,assigned_by,assigned_at) "
                                     "VALUES(?,?,?,?) ON CONFLICT(employee_id) DO UPDATE SET manager_id=excluded.manager_id, "
                                     "assigned_by=excluded.assigned_by, assigned_at=excluded.assigned_at"),
                             (uid, target, v.id, int(time.time())))
                v.org.audit(conn, v.id, "transfer" if before else "assign", uid, f"{before or '-'} -> {target}")
            changed += 1
        return changed

    return {"ok": True, "changed": v.org.run(work)}


@router.get("/audit")
def audit(limit: int = Query(50, ge=1, le=200), v: Viewer = Depends(admin_only)) -> dict:
    rows = v.org.rows(f"SELECT ts,actor,action,target,detail FROM {v.org.t('admin_audit')} ORDER BY id DESC LIMIT ?", (limit,))
    return {"entries": [dict(ts=r[0], actor=r[1], action=r[2], target=r[3], detail=r[4]) for r in rows]}


# ---------------------------------------------------------------- employee drawer

def allowed(v: Viewer, uid: str) -> None:
    if uid not in v.org.user_ids():
        raise EscalationError(404, "Employee not found")
    if not v.can_see(uid):
        raise EscalationError(403, "You are not authorised to view this employee.")


def group_rows(request: Request, uid: str) -> list[dict]:
    db = handle(request, uid)
    start = midnight(day(time.time()))
    return db.read(
        "SELECT g.group_id, COALESCE(o.name,l.name,g.group_name,g.group_id) AS group_name, g.is_active, COUNT(m.id) AS total_messages, "
        "COALESCE(SUM(CASE WHEN m.timestamp>=? THEN 1 ELSE 0 END),0) AS today_messages, MAX(m.timestamp) AS last_message_ts "
        "FROM whatsapp_groups g LEFT JOIN messages m ON m.group_id=g.group_id "
        "LEFT JOIN group_name_overrides o ON o.group_id=g.group_id LEFT JOIN group_names_learned l ON l.group_id=g.group_id "
        "GROUP BY g.group_id,g.group_name,g.is_active,o.name,l.name ORDER BY last_message_ts DESC", (start,))


# ---------------------------------------------------------------- WhatsApp reconnect and export (audited)

def whatsapp_info(request: Request, uid: str) -> dict:
    live = request.app.state.runtimes.loaded(uid)
    info = (live.whatsapp.status() if live else {}) or {}
    return dict(number=info.get("number") or info.get("phone"), name=info.get("name"), businessName=info.get("businessName"))


def reconnect_one(request: Request, v: Viewer, uid: str) -> dict:
    """Restart the employee's WhatsApp from its saved session. A number that was never linked needs the
    employee to scan a QR themselves, so it is reported, not started."""
    link = connection(request, uid)
    if link["state"] == "ready":
        return dict(userId=uid, state="ready", result="already_connected")
    if not link["hasSession"]:
        return dict(userId=uid, state=link["state"], result="not_linked")
    status = request.app.state.runtimes.get(uid).whatsapp.reconnect() or {}
    v.org.log(v.id, "reconnect_whatsapp", uid, f"from {link['state']}")
    return dict(userId=uid, state=status.get("state", "initializing"), result="started")


@router.post("/employees/{uid}/reconnect")
def reconnect(uid: str, request: Request, v: Viewer = Depends(viewer)) -> dict:
    allowed(v, uid)
    out = reconnect_one(request, v, uid)
    if out["result"] == "not_linked":
        raise EscalationError(409, "This employee has not linked WhatsApp yet. They need to scan the QR from their own workspace.")
    return out


@router.post("/reconnect")
def reconnect_all(request: Request, v: Viewer = Depends(viewer)) -> dict:
    """Reconnect every disconnected number the viewer may see (admin: everyone, manager: their team)."""
    results = []
    for uid in v.org.user_ids():
        if not v.can_see(uid):
            continue
        try:
            results.append(reconnect_one(request, v, uid))
        except Exception as error:  # one broken workspace must not stop the rest
            results.append(dict(userId=uid, state="error", result="failed", error=str(error)[:200]))
    count = lambda kind: sum(r["result"] == kind for r in results)
    return dict(started=count("started"), alreadyConnected=count("already_connected"), notLinked=count("not_linked"),
                failed=count("failed"), results=results)


@router.get("/export")
def export_members(request: Request, v: Viewer = Depends(viewer)) -> Response:
    import csv
    import io
    from datetime import datetime, timedelta, timezone
    ist = timezone(timedelta(hours=5, minutes=30))
    data, managers, assigned = snapshot(request), v.org.managers(), v.org.assignments()
    out = io.StringIO()
    out.write("﻿")  # Excel opens UTF-8 names correctly with a BOM
    w = csv.writer(out)
    w.writerow(["User ID", "Name", "WhatsApp number", "Business", "Role", "Reports to", "WhatsApp status",
                "Groups", "Messages", "Messages today", "Last message (IST)"])
    for uid in sorted(u for u in data if v.can_see(u)):
        row, info = employee_row(request, uid, data[uid], managers, assigned), whatsapp_info(request, uid)
        last = datetime.fromtimestamp(row["lastMessageAt"], ist).strftime("%d %b %Y %I:%M %p") if row["lastMessageAt"] else ""
        w.writerow([uid, info["name"] or "", info["number"] or "", info["businessName"] or "", row["role"].title(),
                    "" if row["role"] == "manager" else row["managerId"] or "", row["state"], row["groups"],
                    row["messages"], row["messagesToday"], last])
    v.org.log(v.id, "export_members", v.role)
    stamp = datetime.now(ist).strftime("%Y%m%d-%H%M")
    return Response(out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="team-members-{stamp}.csv"'})


@router.get("/employees/{uid}")
def employee(uid: str, request: Request, v: Viewer = Depends(viewer)) -> dict:
    allowed(v, uid)
    managers, assigned = v.org.managers(), v.org.assignments()
    data = snapshot(request).get(uid) or stats(request, uid)
    return dict(employee=employee_row(request, uid, data, managers, assigned), connection=connection(request, uid),
                groups=group_rows(request, uid))


@router.get("/employees/{uid}/groups/{group_id:path}/messages")
def chat(uid: str, group_id: str, request: Request, limit: int = Query(100, ge=1, le=500),
         before: int | None = Query(None, ge=0), v: Viewer = Depends(viewer)) -> dict:
    allowed(v, uid)
    db = handle(request, uid)
    # Only groups the employee has capture enabled for are business chats; anything else is not shown.
    if not db.read("SELECT 1 AS ok FROM whatsapp_groups WHERE group_id=? AND is_active=1", (group_id,)):
        raise EscalationError(403, "This chat is not an authorised business group.")
    args = (group_id,) + ((before,) if before else ()) + (limit + 1,)
    rows = db.read("SELECT id, author, author_name, body, msg_type, timestamp FROM messages WHERE group_id=? "
                   + ("AND id<? " if before else "") + "ORDER BY id DESC LIMIT ?", args)
    page = rows[:limit]
    v.org.log(v.id, "view_chat", uid, group_id)
    return dict(messages=list(reversed(page)), hasMore=len(rows) > limit, next_before=page[-1]["id"] if page else None)


# ---------------------------------------------------------------- reports (deduplicated across employees)

@router.get("/groups")
def groups(request: Request, v: Viewer = Depends(viewer)) -> dict:
    """Every business group the viewer may report on, once, however many employees share it."""
    found = {}
    for uid in v.org.user_ids():
        if not v.can_see(uid):
            continue
        try:
            rows = group_rows(request, uid)
        except Exception:
            continue
        for g in rows:
            if not g["is_active"]:
                continue
            item = found.setdefault(g["group_id"], dict(groupId=g["group_id"], name=g["group_name"], employees=0))
            item["employees"] += 1
    return {"groups": sorted(found.values(), key=lambda g: (g["name"] or "").lower())}


class AdminReport(Input):
    subject: Literal["group", "employee", "manager", "organization"]
    subjectId: str = Field(default="", max_length=250)
    hours: float | None = Field(default=None, gt=0, le=8760)
    fromDate: str | None = None
    toDate: str | None = None
    ai: bool = True
    prompt: str = Field(default="", max_length=4000)


def scope_users(v: Viewer, body: AdminReport) -> list[str]:
    everyone = v.org.user_ids()
    if body.subject in ("group", "organization"):
        # Group reports cover every employee the viewer may see, so the same group is analysed once.
        users = [u for u in everyone if v.can_see(u)]
        if body.subject == "organization" and not v.is_admin:
            raise EscalationError(403, "Only admins can generate organization reports.")
        return users
    if body.subject == "employee":
        allowed(v, body.subjectId)
        return [body.subjectId]
    if not v.is_admin and body.subjectId != v.id:
        raise EscalationError(403, "You can only report on your own team.")
    if body.subjectId not in v.org.managers():
        raise EscalationError(404, "Manager not found")
    return [e for e, m in v.org.assignments().items() if m == body.subjectId]


def collect(request: Request, uids: list[str], window: dict, group_id: str | None = None) -> tuple[dict, list[dict]]:
    """Messages without duplicates: the same group seen by several employees counts once (group id + WhatsApp id)."""
    names, seen, messages = {}, set(), []
    for uid in uids:
        try:
            db = handle(request, uid)
            for g in db.read("SELECT group_id, COALESCE(o.name,l.name,g.group_name,g.group_id) AS name FROM whatsapp_groups g "
                             "LEFT JOIN group_name_overrides o USING(group_id) LEFT JOIN group_names_learned l USING(group_id) "
                             "WHERE g.is_active=1" + (" AND g.group_id=?" if group_id else ""), (group_id,) if group_id else ()):
                names.setdefault(g["group_id"], g["name"])
            rows = db.read("SELECT wa_id, group_id, author, author_name, body, timestamp FROM messages WHERE timestamp>=? AND timestamp<=? "
                           + ("AND group_id=? " if group_id else "") + "ORDER BY timestamp,id",
                           (window["from"], window["to"]) + ((group_id,) if group_id else ()))
        except Exception:
            continue
        for m in rows:
            if m["group_id"] not in names:
                continue
            key = (m["group_id"], m["wa_id"] or hashlib.sha1(f"{m['timestamp']}{m['author']}{m['body']}".encode()).hexdigest())
            if key not in seen:
                seen.add(key)
                messages.append(m)
    messages.sort(key=lambda m: m["timestamp"])
    return names, messages


def summary_table(names: dict, messages: list[dict]) -> str:
    counts = {}
    for m in messages:
        counts[m["group_id"]] = counts.get(m["group_id"], 0) + 1
    lines = ["| Group | Messages |", "|---|---|"]
    lines += [f"| {names[g]} | {n} |" for g, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    return "\n".join(lines)


def generate(r, request_scope: dict, names: dict, messages: list[dict], window: dict, body: dict) -> dict | None:
    if not messages:
        return None
    header = f"# {request_scope['title']}\n\nPeriod: {window['label']}  \nGroups: {len(names)} · Messages: {len(messages)} (duplicates removed)\n\n"
    if not body["ai"]:
        return dict(report=header + summary_table(names, messages), messageCount=len(messages), groupCount=len(names),
                    windowLabel=window["label"])
    sections = []
    for gid, name in names.items():
        rows = [m for m in messages if m["group_id"] == gid]
        if rows:
            sections.append(f"### Group: {name} ({len(rows)} messages)\n{transcript(rows)}")
    chats = "\n\n".join(sections)
    if len(chats) > MAX_TRANSCRIPT_CHARS:
        chats = "...(earlier messages trimmed)...\n" + chats[-MAX_TRANSCRIPT_CHARS:]
    ask = body["prompt"] or "Summarise escalations, pending items, resolved items and risks per group, then overall."
    text = (f"Operator request:\n\"\"\"\n{ask}\n\"\"\"\n\nScope: {request_scope['title']}\nPeriod: {window['label']}\n"
            f"Each group below appears once; messages were de-duplicated across employees.\n\nGroup transcripts:\n\"\"\"\n{chats}\n\"\"\"")
    system, _ = prompt("quick-report.md")
    out = r.provider.generate(system, text, dict(scope="quick", group_id="__admin__", group_name=request_scope["title"]))
    return dict(report=out, messageCount=len(messages), groupCount=len(names), windowLabel=window["label"])


@router.post("/reports", status_code=202)
def create_report(body: AdminReport, request: Request, v: Viewer = Depends(viewer)) -> dict:
    if (body.fromDate or body.toDate) and body.hours:
        raise EscalationError(400, "Choose either a rolling period or custom dates.")
    if body.subject in ("group", "employee", "manager") and not body.subjectId:
        raise EscalationError(400, "Choose what to report on.")
    window = resolve_window(body.model_dump(include={"hours", "fromDate", "toDate"}))
    uids = scope_users(v, body)
    names, messages = collect(request, uids, window, body.subjectId if body.subject == "group" else None)
    label = dict(group=lambda: next(iter(names.values()), body.subjectId), employee=lambda: f"Employee {body.subjectId}",
                 manager=lambda: f"Team of {body.subjectId}", organization=lambda: "Organization")[body.subject]()
    scope = dict(title=f"{body.subject.title()} report: {label}")
    config = dict(owner=v.id, subject=body.subject, subjectId=body.subjectId, label=label, ai=body.ai, prompt=body.prompt,
                  window=window, employees=len(uids))
    r = request.app.state.runtimes.get(v.id)
    v.org.log(v.id, "generate_report", body.subjectId or body.subject, f"{body.subject} {window['label']} ai={body.ai}")
    job, _ = r.start("admin-report", "admin-report:" + uuid.uuid4().hex, config,
                     lambda _: generate(r, scope, names, messages, window, config))
    return dict(id=job["id"], status=job["status"])


def public(job: dict, full: bool = False) -> dict:
    q, res = job["request"], job["result"] or {}
    row = dict(id=job["id"], status=job["status"], createdAt=job["created_at"], subject=q.get("subject"), subjectId=q.get("subjectId"),
               label=q.get("label"), ai=q.get("ai"), employees=q.get("employees"), windowLabel=res.get("windowLabel") or q.get("window", {}).get("label"),
               messageCount=res.get("messageCount"), groupCount=res.get("groupCount"), error=job["error"])
    if full:
        row["report"] = res.get("report")
    return row


def mine(request: Request, v: Viewer, report_id: int) -> dict:
    job = request.app.state.runtimes.get(v.id).jobs.get(report_id, "admin-report")
    if job["request"].get("owner") != v.id:
        raise EscalationError(404, "Report not found")
    return job


@router.get("/reports")
def reports(request: Request, limit: int = Query(20, ge=1, le=100), v: Viewer = Depends(viewer)) -> dict:
    jobs = [j for j in request.app.state.runtimes.get(v.id).jobs.list("admin-report") if j["request"].get("owner") == v.id]
    return dict(reports=[public(j) for j in jobs[:limit]], total=len(jobs))


@router.get("/reports/{report_id}")
def report(report_id: int, request: Request, v: Viewer = Depends(viewer)) -> dict:
    return {"report": public(mine(request, v, report_id), full=True)}


@router.get("/reports/{report_id}/download")
def download(report_id: int, request: Request, format: Literal["doc", "md", "csv"] = "doc", v: Viewer = Depends(viewer)) -> Response:
    text = (mine(request, v, report_id)["result"] or {}).get("report")
    if not text:
        raise EscalationError(404, "This report has no content to download.")
    content, media = export(re.sub(r"^\s*```json\s*\{[^`]*\}\s*```\s*", "", text, count=1), format)
    return Response(content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="admin-report-{report_id}.{format}"'})
