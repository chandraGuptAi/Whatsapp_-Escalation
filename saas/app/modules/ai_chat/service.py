"""AI chat over the tenant's WhatsApp escalation data.

One question = scan for sensitive data -> save the cleaned question -> build context from the
database (retrieval.py) -> one call through the AI gateway (mask, budget, cache, audit, cost) ->
save the answer with its sources and its tokens/cost. No transaction is held during the AI call,
and the question is saved even when the AI call fails.
"""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from psycopg.types.json import Jsonb

from app.core.ai import AIRequest, AIUsage
from app.core.db import tenant_transaction
from app.core.errors import AppError, Forbidden, NotFound, RateLimited
from app.core.tenancy import Principal
from app.shared.awb import find_awbs
from app.shared.ist import IST

from . import direct, retrieval, sensitive
from .schemas import ConversationCreate, ConversationUpdate, Scope, SendMessage, UsageQuery

KEY = "ai_chat"
PROMPT_VERSIONS = {"answer": "chat-v3", "report": "chat-report-v3"}   # bump when a prompt file changes
PURPOSES = {"answer": "ai_chat_answer", "report": "ai_chat_report"}
HISTORY_TURNS = 20
DEFAULT_TITLE = "New chat"
logger = logging.getLogger("app.ai_chat")


@lru_cache
def system_prompt(mode: str) -> str:
    name = "chat-report.md" if mode == "report" else "chat.md"
    return (Path(__file__).parent / "prompts" / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------ ownership

def _owner(principal: Principal) -> tuple[str, UUID]:
    """Chats belong to the signed-in user, or to the API key that created them."""
    if principal.user_id is not None:
        return "user_id = %s", principal.user_id
    if principal.api_key_id is not None:
        return "user_id IS NULL AND api_key_id = %s", principal.api_key_id
    raise Forbidden("A user or API key is required")


def _conversation_row(row: dict) -> dict:
    return {"id": row["id"], "title": row["title"], "scope": row["scope"], "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            **({"usage": {"tokens_in": row["tokens_in"], "tokens_out": row["tokens_out"],
                          "cost_usd": row["cost_usd"], "cost_inr": row["cost_inr"]}} if "tokens_in" in row else {})}


def _message_row(row: dict) -> dict:
    return {"id": row["id"], "role": row["role"], "mode": row["mode"], "content": row["content"],
            "sources": row["sources"], "warnings": row["warnings"], "meta": row["meta"],
            "feedback": row["feedback"], "created_at": row["created_at"],
            "usage": ({"model": row["model"], "tokens_in": row["tokens_in"], "tokens_out": row["tokens_out"],
                       "cost_usd": row["cost_usd"], "cost_inr": row["cost_inr"]} if row["role"] == "assistant" else None)}


CONVERSATION_TOTALS = """SELECT c.*,
       coalesce(sum(m.tokens_in), 0)::bigint AS tokens_in, coalesce(sum(m.tokens_out), 0)::bigint AS tokens_out,
       coalesce(sum(m.cost_usd), 0) AS cost_usd, coalesce(sum(m.cost_inr), 0) AS cost_inr
  FROM app.chat_conversations c LEFT JOIN app.chat_messages m ON m.conversation_id = c.id"""


async def list_conversations(conn, principal: Principal, *, q: str | None, limit: int, before: datetime | None):
    clause, owner = _owner(principal)
    params: list = [owner]
    sql = CONVERSATION_TOTALS + " WHERE " + " AND ".join(f"c.{part.strip()}" for part in clause.split(" AND "))
    if q:
        sql += " AND (c.title ILIKE %s OR EXISTS (SELECT 1 FROM app.chat_messages s WHERE s.conversation_id = c.id" \
               " AND s.role = 'user' AND s.content ILIKE %s))"
        pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params += [pattern, pattern]
    if before:
        sql += " AND c.updated_at < %s"
        params.append(before)
    sql += " GROUP BY c.id ORDER BY c.updated_at DESC LIMIT %s"
    params.append(limit)
    cur = await conn.execute(sql, params)
    return [_conversation_row(r) for r in await cur.fetchall()]


async def get_conversation(conn, principal: Principal, conversation_id: UUID) -> dict:
    clause, owner = _owner(principal)
    cur = await conn.execute(f"SELECT * FROM app.chat_conversations WHERE id = %s AND {clause}",
                             (conversation_id, owner))
    row = await cur.fetchone()
    if row is None:
        raise NotFound("Chat not found")
    return row


async def conversation_detail(conn, principal: Principal, conversation_id: UUID) -> dict:
    await get_conversation(conn, principal, conversation_id)
    cur = await conn.execute(CONVERSATION_TOTALS + " WHERE c.id = %s GROUP BY c.id", (conversation_id,))
    detail = _conversation_row(await cur.fetchone())
    cur = await conn.execute("SELECT * FROM app.chat_messages WHERE conversation_id = %s ORDER BY created_at, role DESC",
                             (conversation_id,))
    detail["messages"] = [_message_row(r) for r in await cur.fetchall()]
    return detail


async def _check_groups(conn, scope: Scope) -> None:
    if scope.group_ids:
        cur = await conn.execute("SELECT count(*) AS n FROM app.wa_groups WHERE id = ANY(%s)", (scope.group_ids,))
        if (await cur.fetchone())["n"] != len(set(scope.group_ids)):
            raise NotFound("One or more selected groups were not found")
    if scope.cluster_ids:
        cur = await conn.execute("SELECT count(*) AS n FROM app.clusters WHERE id = ANY(%s)", (scope.cluster_ids,))
        if (await cur.fetchone())["n"] != len(set(scope.cluster_ids)):
            raise NotFound("One or more selected clusters were not found")


def _scope_json(scope: Scope) -> Jsonb:
    return Jsonb(scope.model_dump(mode="json"))


async def create_conversation(conn, principal: Principal, body: ConversationCreate) -> dict:
    await _check_groups(conn, body.scope)
    cur = await conn.execute(
        """INSERT INTO app.chat_conversations (tenant_id, user_id, api_key_id, title, scope)
           VALUES (%s, %s, %s, %s, %s) RETURNING *""",
        (principal.tenant_id, principal.user_id, None if principal.user_id else principal.api_key_id,
         (body.title or "").strip() or DEFAULT_TITLE, _scope_json(body.scope)),
    )
    return _conversation_row(await cur.fetchone())


async def update_conversation(conn, principal: Principal, conversation_id: UUID, body: ConversationUpdate) -> dict:
    row = await get_conversation(conn, principal, conversation_id)
    title = body.title.strip() if body.title else row["title"]
    if body.scope is not None:
        await _check_groups(conn, body.scope)
    cur = await conn.execute("UPDATE app.chat_conversations SET title = %s, scope = %s WHERE id = %s RETURNING *",
                             (title, _scope_json(body.scope) if body.scope else Jsonb(row["scope"]), conversation_id))
    return _conversation_row(await cur.fetchone())


async def delete_conversation(conn, principal: Principal, conversation_id: UUID) -> None:
    await get_conversation(conn, principal, conversation_id)
    await conn.execute("DELETE FROM app.chat_conversations WHERE id = %s", (conversation_id,))


async def set_feedback(conn, principal: Principal, message_id: UUID, rating: int) -> None:
    message = await _owned_message(conn, principal, message_id)
    if message["role"] != "assistant":
        raise AppError("Only answers can be rated")
    await conn.execute("UPDATE app.chat_messages SET feedback = %s WHERE id = %s", (rating or None, message_id))


async def _owned_message(conn, principal: Principal, message_id: UUID) -> dict:
    clause, owner = _owner(principal)
    clause = " AND ".join(f"c.{part.strip()}" for part in clause.split(" AND "))
    cur = await conn.execute(
        f"""SELECT m.*, c.title AS conversation_title FROM app.chat_messages m
              JOIN app.chat_conversations c ON c.id = m.conversation_id
             WHERE m.id = %s AND {clause}""", (message_id, owner))
    row = await cur.fetchone()
    if row is None:
        raise NotFound("Message not found")
    return row


# ------------------------------------------------------------------ token budget

def _month_start_utc(now: datetime | None = None) -> datetime:
    today = (now or datetime.now(timezone.utc)).astimezone(IST).date()
    return datetime.combine(today.replace(day=1), time.min, IST).astimezone(timezone.utc)


async def check_budget(conn, principal: Principal) -> None:
    """Optional monthly limits in app.tenant_modules.config for ai_chat:
    {"monthly_token_limit": 2000000, "user_monthly_token_limit": 200000} (tokens in + out, IST month)."""
    cur = await conn.execute("SELECT config FROM app.tenant_modules WHERE module_key = %s", (KEY,))
    row = await cur.fetchone()
    config = (row or {}).get("config") or {}
    tenant_limit, user_limit = config.get("monthly_token_limit"), config.get("user_monthly_token_limit")
    if not tenant_limit and not user_limit:
        return
    cur = await conn.execute(
        """SELECT coalesce(sum(tokens_in + tokens_out), 0) AS total,
                  coalesce(sum(tokens_in + tokens_out) FILTER (WHERE user_id = %s), 0) AS mine
             FROM app.ai_calls WHERE purpose = ANY(%s) AND created_at >= %s""",
        (principal.user_id, list(PURPOSES.values()), _month_start_utc()))
    used = await cur.fetchone()
    if tenant_limit and used["total"] >= int(tenant_limit):
        raise RateLimited("This account has used its AI chat tokens for this month", code="token_budget_exceeded")
    if user_limit and principal.user_id and used["mine"] >= int(user_limit):
        raise RateLimited("You have used your AI chat tokens for this month", code="token_budget_exceeded")


# ------------------------------------------------------------------ asking

def _meaningful(text: str) -> bool:
    return bool(re.search(r"\w{2,}", re.sub(r"\[[A-Z ]+(?:REMOVED|[•@][^\]]*)\]", " ", text)))


def _title(question: str) -> str:
    title = re.sub(r"\s+", " ", question).strip()
    return title if len(title) <= 80 else title[:79].rstrip() + "…"


async def day_count(conn, question: str, scope: Scope, day) -> direct.DayCount:
    """Messages sent on one IST day in the groups in scope, counted by SQL (no AI)."""
    groups = await retrieval.resolve_groups(conn, scope.group_ids, scope.cluster_ids, question)
    ids, names = [g["id"] for g in groups], {g["id"]: g["name"] for g in groups}
    start = datetime.combine(day, time.min, IST)
    end = start + timedelta(days=1)
    cur = await conn.execute("""SELECT group_id, count(*) AS n FROM app.messages
                                 WHERE group_id = ANY(%s) AND sent_at >= %s AND sent_at < %s GROUP BY 1""",
                             (ids, start, end))
    per_group = {row["group_id"]: row["n"] for row in await cur.fetchall()}
    cur = await conn.execute("""SELECT count(*) FILTER (WHERE ingested_at >= %s AND ingested_at < %s) AS received,
                                       max(sent_at) AS last FROM app.messages WHERE group_id = ANY(%s)""",
                             (start, end, ids))
    extra = await cur.fetchone()
    top = sorted(((names[g], n) for g, n in per_group.items()), key=lambda item: -item[1])[:10]
    return direct.DayCount(day=day, messages=sum(per_group.values()), groups=len(per_group),
                           received=extra["received"] or 0, scope_groups=len(groups), top=top,
                           last_message_at=extra["last"])


def check(content: str) -> dict:
    result = sensitive.scan(content)
    return {"findings": [f.public() for f in result.findings], "needs_confirmation": result.needs_confirmation,
            "blocked_kinds": result.blocked_kinds, "clean_text": result.clean_text}


def _stored_warning(f: sensitive.Finding) -> dict:
    return {"kind": f.kind, "label": f.label, "severity": f.severity, "action": f.action, "preview": f.preview,
            "message": f.message}


async def ask(db, gateway, principal: Principal, conversation_id: UUID, body: SendMessage, *,
              ip: str | None = None) -> dict:
    scan = sensitive.scan(body.content)
    if scan.needs_confirmation and not body.confirm_sensitive:
        raise AppError("This message contains sensitive data. Review the warnings and confirm to send it "
                       "with those values removed or masked.", code="sensitive_data", status=409,
                       details={"findings": [f.public() for f in scan.findings],
                                "blocked_kinds": scan.blocked_kinds, "clean_text": scan.clean_text})
    question = scan.clean_text.strip()
    if not _meaningful(question):
        raise AppError("Nothing is left to ask once the sensitive values are removed", code="empty_question",
                       status=422)
    warnings = [_stored_warning(f) for f in scan.findings]
    mode = "report" if body.mode == "answer" and direct.asks_for_report(question) else body.mode

    async with tenant_transaction(db, principal.tenant_id) as conn:
        conversation = await get_conversation(conn, principal, conversation_id)
        await check_budget(conn, principal)
        scope = body.scope or Scope(**(conversation["scope"] or {}))
        if body.scope is not None:
            await _check_groups(conn, scope)
        cur = await conn.execute(
            """SELECT role, content FROM app.chat_messages WHERE conversation_id = %s
                ORDER BY created_at DESC, role LIMIT %s""", (conversation_id, HISTORY_TURNS * 2))
        history = list(reversed(await cur.fetchall()))
        now = datetime.now(timezone.utc)
        day = direct.day_count_question(question, now) if mode == "answer" else None
        counted = await day_count(conn, question, scope, day) if day is not None else None
        context = None if counted else await retrieval.build_context(
            conn, question=question, group_ids=scope.group_ids, cluster_ids=scope.cluster_ids, days=scope.days,
            mode=mode)
        cur = await conn.execute(
            """INSERT INTO app.chat_messages (tenant_id, conversation_id, role, mode, content, warnings, meta)
               VALUES (%s, %s, 'user', %s, %s, %s, %s) RETURNING *""",
            (principal.tenant_id, conversation_id, mode, question, Jsonb(warnings),
             Jsonb({"scope": scope.model_dump(mode="json")})))
        user_message = await cur.fetchone()
        if conversation["title"] == DEFAULT_TITLE:
            await conn.execute("UPDATE app.chat_conversations SET title = %s WHERE id = %s",
                               (_title(question), conversation_id))
        if scan.findings:
            await conn.execute(
                """INSERT INTO app.audit_log (tenant_id, actor_user_id, actor_api_key_id, action, entity, entity_id,
                                              ip, meta)
                   VALUES (%s, %s, %s, 'ai_chat.sensitive_data', 'chat_message', %s, %s, %s)""",
                (principal.tenant_id, principal.user_id, principal.api_key_id, str(user_message["id"]), ip,
                 Jsonb({"kinds": scan.summary(), "confirmed": body.confirm_sensitive})))

    exports = direct.requested_exports(question, mode)
    if counted is not None:  # answered from the database: no AI call, no tokens
        answer = direct.render_day_count(question, counted, now)
        usage = AIUsage(ai_call_id=None, model="database")
        sources = [{"type": "db", "ref": "DB", "title": "Escalation records", "live": True,
                    "detail": f"Messages per group on {counted.day:%d %b %Y} (IST), counted from the database"}]
        meta = {"message_count": counted.messages, "evidence_count": 0, "group_count": counted.scope_groups,
                "group_names": [name for name, _ in counted.top], "window_label": f"{counted.day:%d %b %Y}",
                "answered_by": "database", "exports": exports}
        return await _save_answer(db, principal, conversation_id, mode, answer, sources, meta, usage, user_message,
                                  warnings)

    text = retrieval.render(context, question=question, history=history, mode=mode)
    request = AIRequest(purpose=PURPOSES[mode], prompt_version=PROMPT_VERSIONS[mode], system_prompt=system_prompt(mode),
                        text=text, personal_values={name: "name" for name in context.sender_names},
                        keep_values=frozenset(find_awbs(text)), user_id=principal.user_id,
                        conversation_id=conversation_id)
    try:
        answer, usage = await gateway.complete_text_with_usage(db, principal.tenant_id, request)
    except AppError:
        raise
    except Exception as exc:  # provider down, timeout: the failed call is already in ai_calls
        logger.warning("AI chat call failed: %s", type(exc).__name__)
        raise AppError("The AI service did not answer. Your question is saved; try again.",
                       code="ai_unavailable", status=503) from exc

    sources = retrieval.cited_sources(answer, context)
    if mode == "report":
        answer = answer.rstrip() + "\n\n" + direct.report_tables(context)
    meta = {"message_count": context.message_count, "evidence_count": len(context.evidence),
            "group_count": len(context.groups), "group_names": [g["name"] for g in context.groups][:50],
            "window_label": context.window_label(), "window_start": context.window_start.isoformat(),
            "window_end": context.window_end.isoformat(), "cache_hit": usage.cache_hit,
            "latency_ms": usage.latency_ms, "answered_by": "ai", "budget": context.budget.kind, "exports": exports}
    return await _save_answer(db, principal, conversation_id, mode, answer, sources, meta, usage, user_message, warnings)


async def _save_answer(db, principal: Principal, conversation_id: UUID, mode: str, answer: str, sources: list,
                       meta: dict, usage: AIUsage, user_message: dict, warnings: list) -> dict:
    async with tenant_transaction(db, principal.tenant_id) as conn:
        cur = await conn.execute(
            """INSERT INTO app.chat_messages (tenant_id, conversation_id, role, mode, content, sources, meta,
                                              ai_call_id, model, tokens_in, tokens_out, cost_usd, cost_inr)
               VALUES (%s, %s, 'assistant', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
            (principal.tenant_id, conversation_id, mode, answer, Jsonb(sources), Jsonb(meta), usage.ai_call_id,
             usage.model, usage.tokens_in, usage.tokens_out, usage.cost_usd, usage.cost_inr))
        assistant_message = await cur.fetchone()
        await conn.execute("UPDATE app.chat_conversations SET updated_at = now() WHERE id = %s", (conversation_id,))
    return {"user_message": _message_row(user_message), "assistant_message": _message_row(assistant_message),
            "warnings": warnings}


# ------------------------------------------------------------------ exports

EXPORTS = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def _with_sources(markdown: str, sources: list[dict]) -> str:
    """Citations like [3] mean nothing in a downloaded file without the messages they point at."""
    rows = [s for s in sources if s.get("type") == "message"]
    reports = [s for s in sources if s.get("type") == "report"]
    if not rows and not reports:
        return markdown
    lines = [markdown.rstrip(), "", "## Sources"]
    if rows:
        lines += ["| Ref | Group | Sender | Time (IST) | Message |", "|---|---|---|---|---|"]
        for s in rows:
            when = datetime.fromisoformat(s["sent_at"]).astimezone(IST).strftime("%d %b %Y %I:%M %p")
            cells = [s["ref"], s["group_name"], s["sender_name"], when, s["snippet"]]
            lines.append("| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in cells) + " |")
    for s in reports:
        lines.append(f"- [{s['ref']}] Saved report: {s['title']}")
    return "\n".join(lines)


def _filename(title: str, fmt: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")[:60] or "chat-report"
    return f"{stem}-{datetime.now(IST).strftime('%Y%m%d-%H%M')}.{fmt}"


def build_export(fmt: str, *, answer: str, sources: list[dict], question: str, meta: dict,
                 created: float) -> tuple[bytes, str, str]:
    """One assistant answer as Excel, PDF or Word, with a Sources table. Shared by /v1 and the ERP routes."""
    if fmt not in EXPORTS:
        raise AppError("Choose xlsx, pdf or docx")
    markdown = _with_sources(answer, sources or [])
    heading = re.search(r"^#\s+(.+)$", answer, re.M)
    title = heading.group(1).strip() if heading else _title(question)
    groups = meta.get("group_names") or []
    subject = groups[0] if len(groups) == 1 else f"{meta.get('group_count', len(groups))} groups"
    if fmt == "xlsx":
        from app.shared.exports.quick import quick_workbook

        content = quick_workbook({"request": {"prompt": question, "groupNames": groups}, "created_at": created,
                                  "result": {"report": markdown, "windowLabel": meta.get("window_label"),
                                             "messageCount": meta.get("message_count")}},
                                 title="Bigship AI Chat Report")
    elif fmt == "pdf":
        from app.shared.exports.report_pdf import report_pdf

        content = report_pdf({"report": markdown, "created_at": created, "window_label": meta.get("window_label"),
                              "message_count": meta.get("message_count"), "group_name": subject},
                             title="AI Chat Report")
    else:
        from app.shared.exports.docx import markdown_docx

        subtitle = " · ".join(x for x in (subject, meta.get("window_label") or "",
                                          datetime.fromtimestamp(created, IST).strftime("%d %b %Y, %I:%M %p IST")) if x)
        content = markdown_docx(markdown, title=title, subtitle=subtitle)
    return content, EXPORTS[fmt], _filename(title, fmt)


async def export_message(conn, principal: Principal, message_id: UUID, fmt: str) -> tuple[bytes, str, str]:
    import asyncio

    message = await _owned_message(conn, principal, message_id)
    if message["role"] != "assistant":
        raise AppError("Only answers can be downloaded")
    cur = await conn.execute(
        """SELECT content FROM app.chat_messages WHERE conversation_id = %s AND role = 'user' AND created_at <= %s
            ORDER BY created_at DESC LIMIT 1""", (message["conversation_id"], message["created_at"]))
    question_row = await cur.fetchone()
    question = question_row["content"] if question_row else message["conversation_title"]
    return await asyncio.to_thread(build_export, fmt, answer=message["content"], sources=message["sources"] or [],
                                   question=question, meta=message["meta"] or {},
                                   created=message["created_at"].timestamp())


# ------------------------------------------------------------------ usage and billing

GROUPINGS = {
    "day": ("to_char(a.created_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD')", None),
    "month": ("to_char(a.created_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM')", None),
    "user": ("a.user_id::text", "(SELECT coalesce(nullif(u.full_name, ''), u.email::text) FROM app.users u "
                                "WHERE u.id = a.user_id)"),
    "purpose": ("a.purpose", None),
    "model": ("a.provider || ':' || a.model", None),
    "conversation": ("a.conversation_id::text", "(SELECT c.title FROM app.chat_conversations c "
                                                "WHERE c.id = a.conversation_id)"),
}


def _window(query: UsageQuery) -> tuple[datetime, datetime, date, date]:
    today = datetime.now(IST).date()
    end = query.end or today
    start = query.start or end.replace(day=1)
    if start > end:
        raise AppError("Choose a start date on or before the end date")
    if (end - start).days > 366:
        raise AppError("Choose at most one year")
    return (datetime.combine(start, time.min, IST), datetime.combine(end + timedelta(days=1), time.min, IST),
            start, end)


def _filters(principal: Principal, query: UsageQuery) -> tuple[str, list]:
    if query.scope == "tenant":
        if not principal.can("billing:read"):
            raise Forbidden("Missing permission: billing:read")
        return "", []
    if principal.user_id is None:
        raise AppError("API keys have no personal usage; use scope=tenant")
    return " AND a.user_id = %s", [principal.user_id]


def _money(row: dict) -> dict:
    return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in row.items()}


async def usage_report(conn, principal: Principal, query: UsageQuery, pricing) -> dict:
    start_at, end_at, start, end = _window(query)
    extra, params = _filters(principal, query)
    key, label = GROUPINGS[query.group_by]
    where = "WHERE a.created_at >= %s AND a.created_at < %s" + extra
    totals_sql = f"""SELECT count(*) AS calls, count(*) FILTER (WHERE a.cache_hit) AS cache_hits,
                            count(*) FILTER (WHERE a.status <> 'ok') AS failed,
                            coalesce(sum(a.tokens_in), 0)::bigint AS tokens_in,
                            coalesce(sum(a.tokens_out), 0)::bigint AS tokens_out,
                            coalesce(sum(a.cost_usd), 0) AS cost_usd, coalesce(sum(a.cost_inr), 0) AS cost_inr
                       FROM app.ai_calls a {where}"""
    cur = await conn.execute(totals_sql, [start_at, end_at, *params])
    totals = _money(await cur.fetchone())
    cur = await conn.execute(
        f"""SELECT {key} AS key, {label or 'NULL'} AS label, count(*) AS calls,
                   count(*) FILTER (WHERE a.cache_hit) AS cache_hits,
                   coalesce(sum(a.tokens_in), 0)::bigint AS tokens_in,
                   coalesce(sum(a.tokens_out), 0)::bigint AS tokens_out,
                   coalesce(sum(a.cost_usd), 0) AS cost_usd, coalesce(sum(a.cost_inr), 0) AS cost_inr
              FROM app.ai_calls a {where}
             GROUP BY 1, 2 ORDER BY {'1' if query.group_by in ('day', 'month') else 'cost_usd DESC, 1'} LIMIT 1000""",
        [start_at, end_at, *params])
    rows = [_money(r) for r in await cur.fetchall()]
    totals["tokens_total"] = totals["tokens_in"] + totals["tokens_out"]
    return {"start": start.isoformat(), "end": end.isoformat(), "scope": query.scope, "group_by": query.group_by,
            "totals": totals, "rows": rows, "pricing": pricing.describe()}


async def usage_calls(conn, principal: Principal, query: UsageQuery, *, limit: int, before: datetime | None) -> list:
    start_at, end_at, *_ = _window(query)
    extra, params = _filters(principal, query)
    sql = f"""SELECT a.id, a.created_at, a.user_id, a.conversation_id, a.job_id, a.provider, a.model, a.purpose,
                     a.prompt_version, a.tokens_in, a.tokens_out, a.cost_usd, a.cost_inr, a.cache_hit, a.status,
                     a.latency_ms, a.redaction_count
                FROM app.ai_calls a WHERE a.created_at >= %s AND a.created_at < %s{extra}"""
    values = [start_at, end_at, *params]
    if before:
        sql += " AND a.created_at < %s"
        values.append(before)
    sql += " ORDER BY a.created_at DESC LIMIT %s"
    values.append(limit)
    cur = await conn.execute(sql, values)
    return [_money(r) for r in await cur.fetchall()]
