"""AI chat for the ERP workspace (/api/escalation/ai-chat), over the user's private escalation store.

Same answer as /v1: sensitive-data scan -> context from the database (exact counts, AWB and keyword
matches, latest messages, saved reports) -> masked text -> one DeepSeek call -> real values restored,
cited sources attached. The call runs on the runtime's worker pool, so the HTTP request returns at
once and the page polls the answer (AI answers can outlast gateway and browser timeouts).
Tokens and cost go to usage_log (scope 'ai_chat'), the table behind the Usage & Costs page: one row per
AI call, with its own model, so DeepSeek and Gemini (Google Search) usage can be totalled separately.
The message keeps the sum and, in meta.usage_by_model, the split per model.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone

from app.core.ai.erp_provider import request_options
from app.core.errors import EscalationError
from app.shared.awb import find_awbs
from app.shared.ist import IST

from . import direct, live, retrieval, sensitive
from .masking import Masker
from .service import PROMPT_VERSIONS, _meaningful, _stored_warning, _title, system_prompt

logger = logging.getLogger("escalation_analyst.ai_chat")
HISTORY_TURNS = 20
DEFAULT_TITLE = "New chat"
CHUNK = 500  # SQLite bound-parameter limit per IN (...)
URGENT_WORDS = ("urgent", "asap", "escalat", "critical", "jaldi")
SHIPMENT_WORDS = ("awb", "lr ", "tracking", "docket")


def _dt(ts: int | float | None) -> datetime | None:
    return datetime.fromtimestamp(ts, timezone.utc) if ts else None


def _chunks(values: list) -> list[list]:
    return [values[i:i + CHUNK] for i in range(0, len(values), CHUNK)] or [[]]


def _in(values: list) -> str:
    return "(" + ",".join("?" for _ in values) + ")"


# ------------------------------------------------------------------ scope and context

def resolve_groups(r, scope: dict, question: str) -> list[dict]:
    rows = r.groups.list()
    group_ids, cluster_ids = set(scope.get("groupIds") or []), set(scope.get("clusterIds") or [])
    if group_ids or cluster_ids:
        missing = group_ids - {g["group_id"] for g in rows}
        if missing:
            raise EscalationError(404, "One or more selected groups were not found")
        chosen = [g for g in rows if g["group_id"] in group_ids or g.get("cluster_id") in cluster_ids]
        if not chosen:
            raise EscalationError(404, "The selected clusters have no groups")
    else:
        active = [g for g in rows if g["is_active"]]
        chosen = retrieval.named_groups(active, question, lambda g: g["group_name"]) or active
    return [{"id": g["group_id"], "name": g["group_name"] or g["group_id"], "cluster_id": g.get("cluster_id")}
            for g in chosen]


def _stats(r, ids: list[str], start: int, end: int) -> dict[str, dict]:
    today = int(retrieval.ist_midnight(datetime.fromtimestamp(end, timezone.utc)).timestamp())
    like = [f"%{w}%" for w in URGENT_WORDS] + [f"%{w}%" for w in SHIPMENT_WORDS]
    urgent = " OR ".join("LOWER(body) LIKE ?" for _ in URGENT_WORDS)
    shipment = " OR ".join("LOWER(body) LIKE ?" for _ in SHIPMENT_WORDS)
    out: dict[str, dict] = {}
    for chunk in _chunks(ids):
        if not chunk:
            continue
        for row in r.db.read(
            f"""SELECT group_id, COUNT(*) AS messages, COUNT(DISTINCT author) AS senders,
                       SUM(CASE WHEN {urgent} THEN 1 ELSE 0 END) AS urgent,
                       SUM(CASE WHEN {shipment} THEN 1 ELSE 0 END) AS shipment_mentions,
                       SUM(CASE WHEN has_media=1 THEN 1 ELSE 0 END) AS media,
                       SUM(CASE WHEN timestamp>=? THEN 1 ELSE 0 END) AS today,
                       SUM(CASE WHEN created_at>=? THEN 1 ELSE 0 END) AS received_today,
                       MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts
                  FROM messages WHERE timestamp>=? AND timestamp<? AND group_id IN {_in(chunk)}
                 GROUP BY group_id""", (*like, today, today, start, end, *chunk)):
            out[row["group_id"]] = row
    return out


IST_OFFSET = 19800  # seconds; IST has no daylight saving


def _daily(r, ids: list[str], start: int, end: int) -> list[dict]:
    """Messages sent per IST day (and in how many groups), plus messages received per IST day.
    Integer day numbers keep the SQL identical on SQLite and PostgreSQL."""
    sent: dict[int, dict] = {}
    received: dict[int, int] = {}
    for chunk in _chunks(ids):
        if not chunk:
            continue
        for row in r.db.read(
            f"""SELECT (timestamp + {IST_OFFSET}) / 86400 AS d, COUNT(*) AS n, COUNT(DISTINCT group_id) AS g
                  FROM messages WHERE timestamp>=? AND timestamp<? AND group_id IN {_in(chunk)} GROUP BY 1""",
            (start, end, *chunk)):
            slot = sent.setdefault(int(row["d"]), {"messages": 0, "groups": 0})
            slot["messages"] += int(row["n"])
            slot["groups"] += int(row["g"])  # chunks hold different groups, so the sum is exact
        for row in r.db.read(
            f"""SELECT (created_at + {IST_OFFSET}) / 86400 AS d, COUNT(*) AS n
                  FROM messages WHERE created_at>=? AND created_at<? AND group_id IN {_in(chunk)} GROUP BY 1""",
            (start, end, *chunk)):
            received[int(row["d"])] = received.get(int(row["d"]), 0) + int(row["n"])
    first, last = (start + IST_OFFSET) // 86400, (end - 1 + IST_OFFSET) // 86400
    return [{"day": datetime.fromtimestamp(d * 86400, timezone.utc).strftime("%Y-%m-%d"),
             "messages": sent.get(d, {}).get("messages", 0), "groups": sent.get(d, {}).get("groups", 0),
             "received": received.get(d, 0)} for d in range(first, last + 1)]


def _awb_hits(r, ids, start, end, awbs: list[str], limit: int) -> list[dict]:
    if not awbs or not limit:
        return []
    rows = []
    for chunk in _chunks(ids):
        if chunk:
            rows += r.db.read(
                f"""SELECT id,group_id,author,author_name,body,timestamp FROM messages
                     WHERE timestamp>=? AND timestamp<? AND group_id IN {_in(chunk)}
                       AND ({" OR ".join("body LIKE ?" for _ in awbs)})
                     ORDER BY timestamp DESC LIMIT ?""",
                (start, end, *chunk, *[f"%{a}%" for a in awbs], limit))
    return sorted(rows, key=lambda m: -m["timestamp"])[:limit]


def _term_hits(r, ids, start, end, terms: list[str], limit: int) -> list[dict]:
    """Keyword matches ranked by how many of the question's words a message contains."""
    if not terms or not limit:
        return []
    rows = []
    for chunk in _chunks(ids):
        if chunk:
            rows += r.db.read(
                f"""SELECT id,group_id,author,author_name,body,timestamp FROM messages
                     WHERE timestamp>=? AND timestamp<? AND group_id IN {_in(chunk)}
                       AND ({" OR ".join("LOWER(body) LIKE ?" for _ in terms)})
                     ORDER BY timestamp DESC LIMIT ?""",
                (start, end, *chunk, *[f"%{t}%" for t in terms], max(400, limit * 4)))
    for row in rows:
        text = (row["body"] or "").casefold()
        row["_score"] = sum(term in text for term in terms)
    rows.sort(key=lambda m: (-m["_score"], -m["timestamp"]))
    return rows[:limit]


def _recent(r, ids, start, end, total: int) -> list[dict]:
    if not total:
        return []
    per_group = max(2, total // max(1, len(ids)))
    rows = []
    for chunk in _chunks(ids):
        if chunk:
            rows += r.db.read(
                f"""SELECT id,group_id,author,author_name,body,timestamp FROM (
                        SELECT id,group_id,author,author_name,body,timestamp,
                               ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY timestamp DESC, id DESC) AS rn
                          FROM messages WHERE timestamp>=? AND timestamp<? AND group_id IN {_in(chunk)}) ranked
                     WHERE rn<=?""", (start, end, *chunk, per_group * 2))
    from app.core.analysis.facts import is_ack

    rows = [m for m in rows if not is_ack(m["body"] or "")]
    rows.sort(key=lambda m: -m["timestamp"])
    kept, counts = [], {}
    for row in rows:
        if counts.get(row["group_id"], 0) < per_group:
            counts[row["group_id"]] = counts.get(row["group_id"], 0) + 1
            kept.append(row)
    return kept[:total]


def _reports(r, ids, start, limit: int) -> list[dict]:
    if not limit:
        return []
    rows = []
    for chunk in _chunks(ids):
        if chunk:
            rows += r.db.read(
                f"""SELECT id,group_id,group_name,scope,window_label,report,created_at FROM reports
                     WHERE created_at>=? AND group_id IN {_in(chunk)} ORDER BY created_at DESC LIMIT ?""",
                (start, *chunk, limit))
    rows.sort(key=lambda row: -row["created_at"])
    return [{"id": row["id"], "module_key": row["scope"] or "group",
             "title": f"{(row['scope'] or 'group').title()} report – {row['group_name'] or row['group_id']}"
                      + (f" ({row['window_label']})" if row["window_label"] else ""),
             "created_at": _dt(row["created_at"]), "summary": (row["report"] or "")[:retrieval.REPORT_CHARS]}
            for row in rows[:limit]]


def build_context(r, question: str, scope: dict, now: float | None = None, mode: str = "answer") -> retrieval.Context:
    end = int(now or time.time()) + 1
    days = max(1, min(retrieval.MAX_DAYS, int(scope.get("days") or 7)))
    start = end - days * 86400
    groups = resolve_groups(r, scope, question)
    ids = [g["id"] for g in groups]
    names = {g["id"]: g["name"] for g in groups}
    awbs = find_awbs(question)
    plan = retrieval.budget_for(question, mode, awbs)
    stats = _stats(r, ids, start, end)

    picked: dict[int, dict] = {}
    budget = plan.chars
    for batch in (_awb_hits(r, ids, start, end, awbs, plan.awb_hits),
                  _term_hits(r, ids, start, end, retrieval.search_terms(question), plan.search_hits),
                  _recent(r, ids, start, end, plan.recent_total)):
        for row in batch:
            if row["id"] in picked:
                continue
            text = retrieval.clip(row["body"] or "", plan.message_chars)
            if not text or budget < len(text):
                continue
            budget -= len(text) + 60
            picked[row["id"]] = {**row, "text": text}
    ordered = sorted(picked.values(), key=lambda m: (names.get(m["group_id"], ""), m["timestamp"], m["id"]))
    evidence = [retrieval.Evidence(n=i, message_id=m["id"], group_id=m["group_id"],
                                   group_name=names.get(m["group_id"], m["group_id"]),
                                   sender_name=m["author_name"] or "Unknown", sent_at=_dt(m["timestamp"]), text=m["text"])
                for i, m in enumerate(ordered, 1)]
    stats_rows = []
    for g in groups:
        row = stats.get(g["id"], {})
        stats_rows.append({"group_id": g["id"], "group_name": g["name"], "messages": int(row.get("messages") or 0),
                           "senders": int(row.get("senders") or 0), "urgent": int(row.get("urgent") or 0),
                           "shipment_mentions": int(row.get("shipment_mentions") or 0),
                           "media": int(row.get("media") or 0), "today": int(row.get("today") or 0),
                           "received_today": int(row.get("received_today") or 0),
                           "first_at": _dt(row.get("first_ts")),
                           "last_at": _dt(row.get("last_ts"))})
    return retrieval.Context(groups=groups, window_start=_dt(start), window_end=_dt(end), stats=stats_rows,
                             evidence=evidence, reports=_reports(r, ids, start, plan.reports), awbs=awbs,
                             sender_names={e.sender_name for e in evidence if e.sender_name != "Unknown"},
                             daily=_daily(r, ids, start, end), budget=plan)


# ------------------------------------------------------------------ asking

def _month_start() -> int:
    today = datetime.now(IST)
    return int(today.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())


def check_budget(r) -> None:
    limit = r.settings.chat_monthly_token_limit
    if limit and r.chat.tokens_since(_month_start()) >= limit:
        raise EscalationError(429, "You have used your AI chat tokens for this month.")


class SensitiveData(EscalationError):
    def __init__(self, scan: sensitive.Scan):
        super().__init__(409, "This message contains sensitive data. Review the warnings and confirm to send it "
                              "with those values removed or masked.")
        self.scan = scan


def ask(r, conversation_id: int, content: str, mode: str, confirm: bool, scope: dict | None) -> tuple[dict, dict, list]:
    """Saves the question and a pending answer, then answers on the worker pool."""
    scan = sensitive.scan(content)
    if scan.needs_confirmation and not confirm:
        raise SensitiveData(scan)
    question = scan.clean_text.strip()
    if not _meaningful(question):
        raise EscalationError(422, "Nothing is left to ask once the sensitive values are removed")
    conversation = r.chat.get(conversation_id)
    if r.chat.pending(conversation_id):
        raise EscalationError(409, "Wait for the current answer before asking again.")
    check_budget(r)
    scope = scope or conversation["scope"] or {}
    resolve_groups(r, scope, question)  # unknown groups fail now, not in the background
    warnings = [_stored_warning(f) for f in scan.findings]
    if mode == "answer" and direct.asks_for_report(question):
        mode = "report"  # "is group ki report banao" gets the report layout and downloads
    if scan.findings:
        logger.info("AI chat sensitive data %s confirmed=%s", scan.summary(), confirm)  # kinds only, never values
    asked = r.chat.add(conversation_id, "user", mode, question, warnings=warnings, meta={"scope": scope})
    pending = r.chat.add(conversation_id, "assistant", mode, "", status="pending")
    title = conversation["title"]
    if title == DEFAULT_TITLE:
        title = _title(question)
    r.chat.update(conversation_id, title=title)
    try:
        r.executor.submit(answer, r, conversation_id, title, asked["id"], pending["id"], question, scope, mode)
    except RuntimeError:
        r.chat.fail(pending["id"], "The answer worker is unavailable. Ask again.")
    return asked, r.chat.message(pending["id"]), warnings


def day_count(r, question: str, scope: dict, day) -> direct.DayCount:
    """Messages sent on one IST day in the groups in scope, counted by SQL (no AI)."""
    groups = resolve_groups(r, scope, question)
    names = {g["id"]: g["name"] for g in groups}
    start = int(datetime(day.year, day.month, day.day, tzinfo=IST).timestamp())
    end = start + 86400
    per_group: dict[str, int] = {}
    received, last = 0, 0
    for chunk in _chunks(list(names)):
        if not chunk:
            continue
        for row in r.db.read(f"""SELECT group_id, COUNT(*) AS n FROM messages
                                  WHERE timestamp>=? AND timestamp<? AND group_id IN {_in(chunk)} GROUP BY group_id""",
                             (start, end, *chunk)):
            per_group[row["group_id"]] = int(row["n"])
        row = r.db.read(f"""SELECT COUNT(*) AS n FROM messages
                             WHERE created_at>=? AND created_at<? AND group_id IN {_in(chunk)}""", (start, end, *chunk))[0]
        received += int(row["n"] or 0)
        row = r.db.read(f"SELECT MAX(timestamp) AS t FROM messages WHERE group_id IN {_in(chunk)}", tuple(chunk))[0]
        last = max(last, int(row["t"] or 0))
    top = sorted(((names[g], n) for g, n in per_group.items()), key=lambda item: -item[1])[:10]
    return direct.DayCount(day=day, messages=sum(per_group.values()), groups=len(per_group), received=received,
                           scope_groups=len(groups), top=top, last_message_at=_dt(last))


_weather_clients: dict[str, live.Client] = {}
_webs: dict[tuple[str, str], live.Web] = {}
LIVE_HISTORY_TURNS = 6


def live_data(r, question: str, mode: str) -> live.Live:
    """Weather / news / Google search / trends the question asks for (empty when off or not asked)."""
    if mode != "answer":
        return live.Live()
    s = r.settings
    wanted = live.intents(question, live.needs_data(question))
    weather_client = web = None
    if getattr(s, "chat_weather_enabled", False):
        weather_client = _weather_clients.setdefault(s.open_meteo_api_key, live.Client(s.open_meteo_api_key))
    if getattr(s, "chat_web_enabled", False):
        gemini_key = s.gemini_key if getattr(s, "chat_gemini_search", False) else ""
        web = _webs.setdefault((s.newsapi_key, s.serpapi_key),
                               live.Web(s.newsapi_key, s.serpapi_key, gemini_key=gemini_key,
                                        gemini_model=s.gemini_model))
    try:
        return live.gather(question, wanted, weather_client, web, s.chat_weather_default_place)
    except Exception as exc:  # live data is extra: never fail the chat answer because of it
        logger.warning("Live data failed: %s", type(exc).__name__)
        return live.Live()


def _generate(r, conversation_id: int, title: str, masked: str, mode: str, reasoning: str, max_tokens: int
              ) -> tuple[str, dict]:
    token = request_options.set({"reasoning": reasoning, "max_tokens": max_tokens, "max_retries": 1})
    try:
        raw = r.provider.generate(system_prompt(mode), masked,
                                  dict(scope="ai_chat", group_id=f"chat:{conversation_id}", group_name=title[:120]))
        return raw, dict(request_options.get().get("usage") or {})
    finally:
        request_options.reset(token)


def _usage(r, usage: dict) -> dict:
    usd = float(usage.get("estimated_cost_usd") or 0)
    return {"model": usage.get("model_name") or r.settings.model,
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "cost_usd": usd, "cost_inr": usd * r.settings.usd_inr}


def log_live_usage(r, conversation_id: int, title: str, data: live.Live) -> list[dict]:
    """Write the Gemini search calls made while gathering live data to usage_log; returns them priced."""
    out = []
    for u in data.usage:
        try:
            s = r.settings
            usd = (u.get("input_tokens", 0) / 1e6 * s.chat_gemini_price_input
                   + u.get("output_tokens", 0) / 1e6 * s.chat_gemini_price_output)
            row = {"model": u.get("model") or s.gemini_model, "input_tokens": int(u.get("input_tokens") or 0),
                   "output_tokens": int(u.get("output_tokens") or 0), "cost_usd": usd, "cost_inr": usd * s.usd_inr}
            r.reports.usage(dict(row, scope="ai_chat", group_id=f"chat:{conversation_id}", group_name=title[:120],
                                 reasoning_tokens=u.get("reasoning_tokens"), latency_ms=u.get("latency_ms"),
                                 retry_count=0))
            out.append(row)
        except Exception as exc:  # billing log is extra: never fail the answer because of it
            logger.warning("Gemini usage log failed: %s", type(exc).__name__)
    return out


def _merged(parts: list[dict], model: str) -> dict:
    """One message's usage: the sum of its AI calls; model names joined with '+' when more than one."""
    if not parts:
        return {"model": model}
    models = list(dict.fromkeys(p["model"] for p in parts))
    return {"model": "+".join(models),
            **{k: sum(p.get(k) or 0 for p in parts) for k in ("input_tokens", "output_tokens", "cost_usd", "cost_inr")}}


def _complete(r, message_id: int, reply: str, sources: list, meta: dict, parts: list[dict], model: str) -> None:
    if parts:
        meta["usage_by_model"] = parts
    r.chat.complete(message_id, reply, sources, meta, _merged(parts, model))


def answer_live(r, conversation_id: int, title: str, question_id: int, message_id: int, question: str,
                data: live.Live, exports: list, now: datetime, spent: list[dict] | None = None) -> None:
    """A question about the outside world (news, search, trends, weather): one small AI call over the
    live data only, without loading the WhatsApp escalation data."""
    history = r.chat.history(conversation_id, question_id, LIVE_HISTORY_TURNS)
    lines = [f"Current time: {now.astimezone(IST).strftime('%A %d %b %Y, %I:%M %p')} IST",
             "Answer type: chat answer from live web data (the WhatsApp escalation data is not loaded for this "
             "question)"]
    if history:
        lines += ["", "## Conversation so far"]
        lines += [f"{'User' if t['role'] == 'user' else 'Assistant'}: {retrieval.clip(t['content'], 1500)}"
                  for t in history]
    lines += ["", "## Question", question]
    text = "\n".join(lines)
    masker = Masker(keep=set(find_awbs(text)))
    masked = data.prompt() + "\n\n" + masker.mask(text)  # public live data is not masked
    raw, usage = _generate(r, conversation_id, title, masked, "answer", r.settings.chat_live_reasoning,
                           r.settings.chat_live_max_tokens)
    reply = masker.restore(raw).strip()
    meta = {"message_count": 0, "evidence_count": 0, "group_count": 0, "group_names": [],
            "masked_values": masker.count, "prompt_version": PROMPT_VERSIONS["answer"], "answered_by": "ai-live",
            "exports": exports}
    _complete(r, message_id, data.clean(reply), [], meta, [_usage(r, usage), *(spent or [])], r.settings.model)


def answer(r, conversation_id: int, title: str, question_id: int, message_id: int, question: str, scope: dict,
           mode: str) -> None:
    exports = direct.requested_exports(question, mode)
    try:
        now = datetime.now(timezone.utc)
        data = live_data(r, question, mode)
        spent = log_live_usage(r, conversation_id, title, data)  # Gemini search tokens, logged on their own
        if data and not live.needs_data(question):
            if data.weather is not None and not data.sections and not live.needs_ai(question):
                # weather only: answered from a template, no AI call, no tokens
                meta = {"message_count": 0, "evidence_count": 0, "group_count": 0, "group_names": [],
                        "answered_by": "open-meteo", "exports": exports}
                _complete(r, message_id, live.render_answer(question, data.weather), [], meta, spent, "open-meteo")
                return
            if data.weather is None and len(data.sections) == 1 and data.sections[0].answer:
                # Gemini already answered from Google Search: show it as is, no second (slow) AI call
                meta = {"message_count": 0, "evidence_count": 0, "group_count": 0, "group_names": [],
                        "answered_by": "gemini-search", "exports": exports}
                _complete(r, message_id, data.clean(data.sections[0].answer), [], meta, spent,
                          r.settings.gemini_model)
                return
            answer_live(r, conversation_id, title, question_id, message_id, question, data, exports, now, spent)
            return
        day = direct.day_count_question(question, now) if mode == "answer" else None
        if day is not None:  # answered from the database: no AI call, no tokens
            counted = day_count(r, question, scope, day)
            reply = direct.render_day_count(question, counted, now)
            source = {"type": "db", "ref": "DB", "title": "Escalation records",
                      "detail": f"Messages per group on {day:%d %b %Y} (IST), counted from the database", "live": True}
            meta = {"message_count": counted.messages, "evidence_count": 0, "group_count": counted.scope_groups,
                    "group_names": [name for name, _ in counted.top], "window_label": f"{day:%d %b %Y}",
                    "answered_by": "database", "exports": exports}
            _complete(r, message_id, reply, [source], meta, spent, "database")
            return
        context = build_context(r, question, scope, mode=mode)
        history = r.chat.history(conversation_id, question_id, HISTORY_TURNS)
        text = retrieval.render(context, question=question, history=history, mode=mode)
        masker = Masker(keep=set(find_awbs(text)))
        masked = masker.mask(text, context.sender_names)
        if data:  # public live data, added after masking so place and source names are not replaced
            masked += "\n\n" + data.prompt()
        report = mode == "report"
        raw, usage = _generate(r, conversation_id, title, masked, mode,
                               r.settings.chat_report_reasoning if report else r.settings.chat_reasoning,
                               r.settings.chat_report_max_tokens if report else r.settings.chat_max_tokens)
        reply = masker.restore(raw).strip()
        sources = retrieval.cited_sources(reply, context)
        if data:  # live (weather / web) sources are not shown: only WhatsApp messages, reports and the DB
            reply = data.clean(reply)
        if report:  # the data tables come from the database, not from the AI
            reply += "\n\n" + direct.report_tables(context)
        meta = {"message_count": context.message_count, "evidence_count": len(context.evidence),
                "group_count": len(context.groups), "group_names": [g["name"] for g in context.groups][:50],
                "window_label": context.window_label(), "window_start": int(context.window_start.timestamp()),
                "window_end": int(context.window_end.timestamp()), "masked_values": masker.count,
                "prompt_version": PROMPT_VERSIONS[mode], "answered_by": "ai", "budget": context.budget.kind,
                "exports": exports}
        _complete(r, message_id, reply, sources, meta, [_usage(r, usage), *spent], r.settings.model)
    except EscalationError as exc:
        r.chat.fail(message_id, exc.message)
    except Exception as exc:  # never leave the answer spinning
        logger.warning("AI chat answer failed: %s", type(exc).__name__, exc_info=exc)
        r.chat.fail(message_id, "The AI service did not answer. Ask again.")
