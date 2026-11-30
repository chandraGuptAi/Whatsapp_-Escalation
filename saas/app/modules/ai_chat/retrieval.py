"""What the chat model is allowed to see for one question, read from the tenant's own database.

Three sources, each labelled so the answer can cite it and the UI can show it:
  * Database statistics: exact per-group counts computed by SQL (the model never counts by itself).
  * Evidence messages [n]: messages that name an AWB from the question, full-text matches for the
    question's words (index messages_text_search_idx), and the latest messages of every group in scope.
  * Saved reports [Rn]: the newest reports in the window that cover the same groups.

Everything here runs inside one tenant transaction, so row-level security limits it to the tenant.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID

from app.core.analysis.facts import is_ack
from app.core.errors import NotFound
from app.shared.awb import find_awbs
from app.shared.ist import IST

MAX_DAYS = 90
REPORT_CHARS = 20_000
COUNT_QUESTION = re.compile(
    r"\b(kitne|kitna|kitni|kitno|how many|how much|count|counts|total|number of|sankhya|ginti)\b", re.I)


@dataclass(frozen=True)
class Budget:
    """How much of the database one question sends to the AI. Sized generously on purpose: the chat is a
    full assistant and answer quality matters more than token cost. The kind still decides what to fetch
    first (AWB matches, keyword matches or the latest messages)."""
    kind: str
    awb_hits: int        # messages naming an AWB from the question
    search_hits: int     # keyword matches
    recent_total: int    # latest messages across the groups in scope
    chars: int           # cap on all evidence text (~3 chars per token)
    message_chars: int   # cap per message
    stats_rows: int      # groups listed one by one; the rest are one summary line (totals stay exact)
    reports: int         # saved reports to include
    history_turns: int
    history_chars: int


BUDGETS = {
    # Counts come from the statistics computed by SQL; the evidence lets the AI explain them.
    "count": Budget("count", awb_hits=50, search_hits=150, recent_total=150, chars=120_000, message_chars=1_500,
                    stats_rows=300, reports=3, history_turns=20, history_chars=8_000),
    "awb": Budget("awb", awb_hits=300, search_hits=100, recent_total=100, chars=150_000, message_chars=2_000,
                  stats_rows=300, reports=3, history_turns=20, history_chars=8_000),
    "answer": Budget("answer", awb_hits=100, search_hits=300, recent_total=300, chars=150_000, message_chars=1_500,
                     stats_rows=300, reports=5, history_turns=20, history_chars=8_000),
    # The report's data tables are built by code (direct.report_tables); the AI gets the widest evidence.
    "report": Budget("report", awb_hits=200, search_hits=400, recent_total=500, chars=250_000, message_chars=1_500,
                     stats_rows=500, reports=5, history_turns=20, history_chars=8_000),
}


def budget_for(question: str, mode: str, awbs: list[str]) -> Budget:
    if mode == "report":
        return BUDGETS["report"]
    if awbs:
        return BUDGETS["awb"]
    if COUNT_QUESTION.search(question):
        return BUDGETS["count"]
    return BUDGETS["answer"]

SEARCH_STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "what", "which", "who", "whom", "how", "why", "when", "where",
    "are", "was", "were", "has", "have", "had", "from", "all", "any", "about", "across", "into", "there", "their",
    "them", "they", "you", "your", "our", "can", "could", "would", "should", "please", "show", "tell", "give",
    "list", "find", "summarise", "summarize", "summary", "report", "today", "yesterday", "week", "weekly", "month",
    "last", "days", "day", "group", "groups", "message", "messages", "chat", "kya", "hai", "hain", "kaun", "kitne",
    "kitna", "kab", "kaise", "batao", "bata", "mujhe", "aur", "par", "pe", "me", "mein", "ka", "ki", "ke", "ko",
    "se", "tha", "thi", "the", "abhi", "wala", "wali", "sab", "sabhi", "karo", "kar", "do", "de", "dena",
}


@dataclass
class Evidence:
    n: int
    message_id: UUID
    group_id: UUID
    group_name: str
    sender_name: str
    sent_at: datetime
    text: str

    def source(self) -> dict:
        return {"type": "message", "ref": str(self.n), "message_id": str(self.message_id),
                "group_id": str(self.group_id), "group_name": self.group_name, "sender_name": self.sender_name,
                "sent_at": self.sent_at.isoformat(), "snippet": self.text[:300]}


@dataclass
class Context:
    groups: list[dict]
    window_start: datetime
    window_end: datetime
    stats: list[dict]
    evidence: list[Evidence]
    reports: list[dict]
    awbs: list[str]
    sender_names: set[str] = field(default_factory=set)
    # One row per IST day in the window: {"day": "2026-11-26", "messages", "groups", "received"}.
    daily: list[dict] = field(default_factory=list)
    budget: Budget = BUDGETS["answer"]

    @property
    def message_count(self) -> int:
        return sum(row["messages"] for row in self.stats)

    def window_label(self) -> str:
        fmt = "%d %b %Y"
        return f"{self.window_start.astimezone(IST).strftime(fmt)} – {self.window_end.astimezone(IST).strftime(fmt)}"


def search_terms(question: str) -> list[str]:
    words = re.findall(r"[a-z0-9]{3,}", question.casefold())
    seen, terms = set(), []
    for word in words:
        if word in SEARCH_STOPWORDS or word.isdigit() or word in seen:
            continue
        seen.add(word)
        terms.append(word)
    return terms[:12]


def ts_query(terms: list[str]) -> str:
    """OR of prefix matches; terms are [a-z0-9] only, so nothing can break to_tsquery syntax."""
    return " | ".join(f"{term}:*" for term in terms)


def ist_midnight(moment: datetime) -> datetime:
    """Start of the IST calendar day containing `moment` ("aaj" / "today" in questions)."""
    local = moment.astimezone(IST)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Words almost every group name shares; they say nothing about which group is meant.
NAME_NOISE = {"bigship", "big", "ship", "bship", "kam", "group", "grp", "x", "and", "with", "the", "team", "ops",
              "account", "logistics", "escalation", "escalations", "official", "new", "pvt", "ltd", "private",
              "limited", "llp", "co", "india", "enterprises", "enterprise"}


def name_words(name: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", name.casefold()) if w not in NAME_NOISE and len(w) >= 3]


def named_groups(groups: list, question: str, name_of) -> list:
    """Groups the question names: the whole name, or every distinctive word of it ("Healthbridge
    Lifescience" finds "Healthbridge Lifescience 🤝🤝 Bigship 🚚"). Emojis and words like Bigship/KAM are ignored."""
    lowered = question.casefold()
    asked = set(re.findall(r"[a-z0-9]+", lowered))
    found = []
    for group in groups:
        name = name_of(group) or ""
        words = name_words(name)
        if (len(name) >= 4 and name.casefold() in lowered) or (words and sum(map(len, words)) >= 5
                                                                and all(w in asked for w in words)):
            found.append(group)
    return found


async def resolve_groups(conn, group_ids: list[UUID], cluster_ids: list[UUID], question: str) -> list[dict]:
    """Selected groups and clusters, or every active group. With no explicit selection, groups named in
    the question ("Delhivery Escalations me kya pending hai") narrow the scope to those groups."""
    cur = await conn.execute(
        """SELECT id, cluster_id, coalesce(nullif(name_override, ''), nullif(name, ''), jid) AS name
             FROM app.wa_groups
            WHERE is_active OR id = ANY(%s)
            ORDER BY name""",
        (list(group_ids),),
    )
    groups = await cur.fetchall()
    if group_ids or cluster_ids:
        wanted, clusters = set(group_ids), set(cluster_ids)
        missing = wanted - {g["id"] for g in groups}
        if missing:
            raise NotFound("One or more selected groups were not found")
        chosen = [g for g in groups if g["id"] in wanted or (g["cluster_id"] in clusters)]
        if not chosen:
            raise NotFound("The selected clusters have no active groups")
        return chosen
    named = named_groups(groups, question, lambda g: g["name"])
    return named or groups


async def group_stats(conn, group_ids: list[UUID], start: datetime, end: datetime) -> list[dict]:
    cur = await conn.execute(
        r"""SELECT m.group_id,
                  count(*) AS messages,
                  count(DISTINCT m.sender_hash) AS senders,
                  count(*) FILTER (WHERE m.body ~* '\m(urgent|asap|escalat\w*|critical|jaldi)') AS urgent,
                  count(*) FILTER (WHERE m.body ~ '\d{10,16}' OR m.body ~* '\m(awb|lr|tracking|docket)\M')
                      AS shipment_mentions,
                  count(*) FILTER (WHERE m.kind <> 'text') AS media,
                  count(*) FILTER (WHERE m.sent_at >= %s) AS today,
                  count(*) FILTER (WHERE m.ingested_at >= %s) AS received_today,
                  min(m.sent_at) AS first_at, max(m.sent_at) AS last_at
             FROM app.messages m
            WHERE m.group_id = ANY(%s) AND m.sent_at >= %s AND m.sent_at < %s
            GROUP BY m.group_id""",
        (ist_midnight(end), ist_midnight(end), group_ids, start, end),
    )
    return await cur.fetchall()


async def daily_counts(conn, group_ids: list[UUID], start: datetime, end: datetime) -> list[dict]:
    """Messages sent per IST day (and in how many groups), plus messages received per IST day."""
    cur = await conn.execute(
        """SELECT d.day::date::text AS day, coalesce(s.messages, 0) AS messages, coalesce(s.groups, 0) AS groups,
                  coalesce(r.received, 0) AS received
             FROM generate_series((%s AT TIME ZONE 'Asia/Kolkata')::date, ((%s - interval '1 second')
                                  AT TIME ZONE 'Asia/Kolkata')::date, interval '1 day') AS d(day)
             LEFT JOIN (SELECT (m.sent_at AT TIME ZONE 'Asia/Kolkata')::date AS day, count(*) AS messages,
                               count(DISTINCT m.group_id) AS groups
                          FROM app.messages m WHERE m.group_id = ANY(%s) AND m.sent_at >= %s AND m.sent_at < %s
                         GROUP BY 1) s ON s.day = d.day::date
             LEFT JOIN (SELECT (m.ingested_at AT TIME ZONE 'Asia/Kolkata')::date AS day, count(*) AS received
                          FROM app.messages m WHERE m.group_id = ANY(%s) AND m.ingested_at >= %s
                           AND m.ingested_at < %s
                         GROUP BY 1) r ON r.day = d.day::date
            ORDER BY 1""",
        (start, end, group_ids, start, end, group_ids, start, end))
    return await cur.fetchall()


async def _messages(conn, sql: str, params: tuple) -> list[dict]:
    cur = await conn.execute(sql, params)
    return await cur.fetchall()


SELECT_MESSAGE = """SELECT m.id, m.group_id, m.sender_name, m.body, m.media_text, m.sent_at FROM app.messages m"""


async def awb_messages(conn, group_ids, start, end, awbs: list[str], limit: int) -> list[dict]:
    if not awbs or not limit:
        return []
    return await _messages(conn, SELECT_MESSAGE + """
            WHERE m.group_id = ANY(%s) AND m.sent_at >= %s AND m.sent_at < %s
              AND (m.body || ' ' || coalesce(m.media_text, '')) LIKE ANY(%s)
            ORDER BY m.sent_at DESC LIMIT %s""",
                           (group_ids, start, end, [f"%{awb}%" for awb in awbs], limit))


async def matching_messages(conn, group_ids, start, end, terms: list[str], limit: int) -> list[dict]:
    if not terms or not limit:
        return []
    return await _messages(conn, SELECT_MESSAGE + """, to_tsquery('simple', %s) q
            WHERE m.group_id = ANY(%s) AND m.sent_at >= %s AND m.sent_at < %s
              AND to_tsvector('simple'::regconfig, m.body || ' ' || coalesce(m.media_text, '')) @@ q
            ORDER BY ts_rank(to_tsvector('simple'::regconfig, m.body || ' ' || coalesce(m.media_text, '')), q) DESC,
                     m.sent_at DESC
            LIMIT %s""", (ts_query(terms), group_ids, start, end, limit))


async def recent_messages(conn, group_ids, start, end, total: int) -> list[dict]:
    if not total:
        return []
    per_group = max(2, total // max(1, len(group_ids)))
    rows = await _messages(conn, """SELECT r.* FROM unnest(%s::uuid[]) AS g(id)
            CROSS JOIN LATERAL (
                SELECT m.id, m.group_id, m.sender_name, m.body, m.media_text, m.sent_at FROM app.messages m
                 WHERE m.group_id = g.id AND m.sent_at >= %s AND m.sent_at < %s
                 ORDER BY m.sent_at DESC LIMIT %s) r""", (group_ids, start, end, per_group * 2))
    rows = [r for r in rows if not is_ack(r["body"] or "")]
    rows.sort(key=lambda r: r["sent_at"], reverse=True)
    kept, counts = [], {}
    for row in rows:  # newest first, fair share per group, then the overall cap
        if counts.get(row["group_id"], 0) < per_group:
            counts[row["group_id"]] = counts.get(row["group_id"], 0) + 1
            kept.append(row)
    return kept[:total]


async def saved_reports(conn, group_ids, start, limit: int) -> list[dict]:
    if not limit:
        return []
    cur = await conn.execute(
        """SELECT r.id, r.title, r.module_key, r.created_at, left(r.summary_md, %s) AS summary
             FROM app.reports r
            WHERE r.created_at >= %s AND r.summary_md <> ''
              AND EXISTS (SELECT 1 FROM app.report_groups rg WHERE rg.report_id = r.id AND rg.group_id = ANY(%s))
            ORDER BY r.created_at DESC LIMIT %s""",
        (REPORT_CHARS, start, group_ids, limit),
    )
    return await cur.fetchall()


async def build_context(conn, *, question: str, group_ids: list[UUID], cluster_ids: list[UUID], days: int,
                        mode: str = "answer", now: datetime | None = None) -> Context:
    end = (now or datetime.now(timezone.utc)) + timedelta(seconds=1)
    start = end - timedelta(days=max(1, min(MAX_DAYS, days)))
    groups = await resolve_groups(conn, group_ids, cluster_ids, question)
    ids = [g["id"] for g in groups]
    names = {g["id"]: g["name"] for g in groups}
    awbs = find_awbs(question)
    plan = budget_for(question, mode, awbs)
    stats = await group_stats(conn, ids, start, end)

    picked: dict[UUID, dict] = {}
    budget = plan.chars
    for batch in (await awb_messages(conn, ids, start, end, awbs, plan.awb_hits),
                  await matching_messages(conn, ids, start, end, search_terms(question), plan.search_hits),
                  await recent_messages(conn, ids, start, end, plan.recent_total)):
        for row in batch:
            if row["id"] in picked:
                continue
            text = clip(((row["body"] or "") + (" " + row["media_text"] if row["media_text"] else "")),
                        plan.message_chars)
            if not text or budget - len(text) < 0:
                continue
            budget -= len(text) + 60
            picked[row["id"]] = {**row, "text": text}

    ordered = sorted(picked.values(), key=lambda r: (names.get(r["group_id"], ""), r["sent_at"]))
    evidence = [Evidence(n=i, message_id=r["id"], group_id=r["group_id"], group_name=names.get(r["group_id"], ""),
                         sender_name=r["sender_name"] or "Unknown", sent_at=r["sent_at"], text=r["text"])
                for i, r in enumerate(ordered, 1)]
    by_group = {row["group_id"]: row for row in stats}
    stats_rows = [{"group_id": g["id"], "group_name": g["name"], **{k: v for k, v in by_group.get(g["id"], {}).items()
                                                                   if k != "group_id"}}
                  for g in groups]
    for row in stats_rows:
        row.setdefault("messages", 0)
    reports = await saved_reports(conn, ids, start, plan.reports)
    return Context(groups=groups, window_start=start, window_end=end, stats=stats_rows, evidence=evidence,
                   reports=reports, awbs=awbs, sender_names={e.sender_name for e in evidence if e.sender_name != "Unknown"},
                   daily=await daily_counts(conn, ids, start, end), budget=plan)


def _when(value: datetime | None) -> str:
    return value.astimezone(IST).strftime("%d %b %I:%M %p") if value else "—"


def render(ctx: Context, *, question: str, history: list[dict], mode: str, now: datetime | None = None) -> str:
    """The user-content text sent through the AI gateway (which masks phones, emails and names)."""
    now = now or datetime.now(timezone.utc)
    active = [row for row in ctx.stats if row["messages"]]
    quiet = [row["group_name"] for row in ctx.stats if not row["messages"]]
    today_groups = sum(1 for row in active if row.get("today"))
    today_messages = sum(int(row.get("today") or 0) for row in active)
    received_today = sum(int(row.get("received_today") or 0) for row in active)
    lines = [f"Current time: {now.astimezone(IST).strftime('%A %d %b %Y, %I:%M %p')} IST",
             f"Scope: {len(ctx.groups)} group(s); window {ctx.window_label()}",
             f"Answer type: {'full report' if mode == 'report' else 'chat answer'}", "",
             "## Database statistics (exact; use these numbers, never count evidence lines yourself)",
             f"Totals: {ctx.message_count} messages in the window from {len(active)} of {len(ctx.groups)} groups; "
             f"today (IST, since {ist_midnight(now).strftime('%d %b %I:%M %p')}): {today_messages} messages "
             f"in {today_groups} groups.",
             *([f"Received by the service today: {received_today} messages in the window; those sent before today "
                f"arrived late (WhatsApp history sync after a reconnect). 'Today' above counts by the time a "
                f"message was sent, not when it was received."] if received_today > today_messages else []),
             f"Busiest {min(len(active), ctx.budget.stats_rows)} groups:",
             "| Group | Messages | Today | Senders | Urgent | Shipment mentions | Last message |",
             "|---|---|---|---|---|---|---|"]
    ranked = sorted(active, key=lambda r: -r["messages"])
    for row in ranked[:ctx.budget.stats_rows]:
        lines.append(f"| {row['group_name']} | {row['messages']} | {row.get('today', 0)} | {row.get('senders', 0)} | "
                     f"{row.get('urgent', 0)} | {row.get('shipment_mentions', 0)} | {_when(row.get('last_at'))} |")
    rest = ranked[ctx.budget.stats_rows:]
    if rest:
        lines.append(f"Other {len(rest)} groups with messages: {sum(r['messages'] for r in rest)} messages, "
                     f"{sum(int(r.get('today') or 0) for r in rest)} today, "
                     f"{sum(int(r.get('urgent') or 0) for r in rest)} urgent (not listed one by one).")
    if quiet:
        shown = 15
        names = ", ".join(quiet[:shown]) + (f" and {len(quiet) - shown} more" if len(quiet) > shown else "")
        lines.append(f"No messages in the window ({len(quiet)} groups): {names}")
    if ctx.daily:
        lines += ["", "### Per day (IST; exact; use for questions about a date)",
                  "| Date | Messages sent | Groups with messages | Messages received by the service |",
                  "|---|---|---|---|"]
        for row in ctx.daily:
            day = datetime.strptime(str(row["day"]), "%Y-%m-%d").strftime("%a %d %b %Y")
            lines.append(f"| {day} | {row['messages']} | {row['groups']} | {row['received']} |")
    if ctx.awbs:
        lines += ["", "AWBs named in the question: " + ", ".join(ctx.awbs)]
    if ctx.reports:
        lines += ["", "## Saved reports (cite as [R1], [R2] ...)"]
        for i, report in enumerate(ctx.reports, 1):
            lines += [f"### [R{i}] {report['title'] or report['module_key']} — {_when(report['created_at'])}",
                      report["summary"]]
    lines += ["", f"## Evidence messages ({len(ctx.evidence)} of {ctx.message_count} in the window; cite as [n])"]
    group = None
    for e in ctx.evidence:
        if e.group_name != group:
            group = e.group_name
            lines.append(f"### Group: {group}")
        lines.append(f"[{e.n}] {_when(e.sent_at)} · {e.sender_name}: {e.text}")
    if not ctx.evidence:
        lines.append("(no messages in this window)")
    history = history[-ctx.budget.history_turns * 2:] if ctx.budget.history_turns else []
    if history:
        lines += ["", "## Conversation so far"]
        for turn in history:
            lines.append(f"{'User' if turn['role'] == 'user' else 'Assistant'}: "
                         f"{clip(turn['content'], ctx.budget.history_chars)}")
    lines += ["", "## Question", question]
    return "\n".join(lines)


CITATION = re.compile(r"\[(R?\d+)\]")


def cited_sources(answer: str, ctx: Context) -> list[dict]:
    """Sources in the order the answer cites them; the statistics table is always a source."""
    by_ref = {str(e.n): e.source() for e in ctx.evidence}
    by_ref.update({f"R{i}": {"type": "report", "ref": f"R{i}", "report_id": str(r["id"]),
                              "title": r["title"] or r["module_key"], "created_at": r["created_at"].isoformat()}
                   for i, r in enumerate(ctx.reports, 1)})
    sources, seen = [], set()
    for ref in CITATION.findall(answer):
        if ref in by_ref and ref not in seen:
            seen.add(ref)
            sources.append(by_ref[ref])
    sources.append({"type": "db", "ref": "DB", "title": "Escalation records",
                    "detail": f"Message counts and activity for {len(ctx.groups)} group(s), {ctx.window_label()}",
                    "live": True})
    return sources
