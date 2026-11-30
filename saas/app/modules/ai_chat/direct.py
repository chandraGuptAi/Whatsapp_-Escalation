"""Questions the database answers by itself, with no AI call (0 tokens), and the downloads a
question asks for.

A simple count about one day ("aaj kitne groups me message aaya", "26 nov ko kitne message aye
the aur group count", "how many messages yesterday") is parsed here, counted by SQL in the caller,
and written from a template. Anything else (why, which issue, status, summaries) goes to the AI.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.shared.ist import IST

from .retrieval import COUNT_QUESTION

MONTHS = {m: i for i, names in enumerate(
    [("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",), ("jun", "june"),
     ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
     ("dec", "december")], 1) for m in names}
MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?[\s\-/.]*({MONTH})\b[\s,\-/.]*(\d{{4}})?", re.I)
MONTH_DAY = re.compile(rf"\b({MONTH})[\s\-/.]*(\d{{1,2}})(?:st|nd|rd|th)?\b[\s,\-/.]*(\d{{4}})?", re.I)
NUMERIC = re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})(?:[/\-.](\d{2,4}))?\b")
ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
TODAY = re.compile(r"\b(aaj|ajj|aj|today|abhi tak)\b", re.I)
YESTERDAY = re.compile(r"\b(kal|yesterday)\b", re.I)
DAY_BEFORE = re.compile(r"\b(parso|parson|day before yesterday)\b", re.I)
ABOUT_MESSAGES = re.compile(r"\b(msg|msgs|message|messages|massage|group|groups|grp)\b", re.I)
# Anything that needs reading the messages, not counting them.
NEEDS_AI = re.compile(
    r"\b(why|kyu|kyun|kyon|issue|issues|problem|status|awb|urgent|pending|escalat\w*|reply|replies|slow\w*|"
    r"seller|customer|ndr|rto|cod|delay\w*|summar\w*|report|analy\w*|complain\w*|team|resolve\w*|kya hua|"
    r"detail|details|explain|batao kya|sender|person)\b", re.I)
HINGLISH = re.compile(r"\b(kitne|kitna|kitni|aaj|ajj|kal|ko|me|mein|hai|the|tha|aye|aaye|aya|aaya|batao|parso)\b", re.I)

FORMATS = {"pdf": re.compile(r"\bpdf\b", re.I),
           "xlsx": re.compile(r"\b(excel|xlsx|xls|spreadsheet|sheet)\b", re.I),
           "docx": re.compile(r"\b(word|docx|doc)\b", re.I)}


def requested_exports(question: str, mode: str) -> list[str]:
    """Downloads to offer under an answer: the formats the user named, or all three for a report."""
    named = [fmt for fmt, pattern in FORMATS.items() if pattern.search(question)]
    if named:
        return named
    if mode == "report" or re.search(r"\breport\b", question, re.I):
        return ["xlsx", "pdf", "docx"]
    return []


REPORT_WORDS = re.compile(r"\breport\b", re.I)


def asks_for_report(question: str) -> bool:
    """"is group ki report banao" / "create a today report": use the report layout and offer downloads."""
    return bool(REPORT_WORDS.search(question))


def report_tables(ctx, top: int = 40) -> str:
    """The report's data sections, written from the database statistics (no AI tokens)."""
    when = lambda value: value.astimezone(IST).strftime("%d %b %I:%M %p") if value else "-"
    active = sorted((row for row in ctx.stats if row["messages"]), key=lambda r: -r["messages"])
    lines = ["## Groups overview (from database)",
             "| Group | Messages | Today | Urgent mentions | Shipment mentions | Last message |", "|---|---|---|---|---|---|"]
    for row in active[:top]:
        lines.append(f"| {row['group_name']} | {row['messages']:,} | {int(row.get('today') or 0):,} | "
                     f"{int(row.get('urgent') or 0):,} | {int(row.get('shipment_mentions') or 0):,} | "
                     f"{when(row.get('last_at'))} |")
    rest = active[top:]
    if rest:
        lines.append(f"| Other {len(rest)} groups | {sum(r['messages'] for r in rest):,} | "
                     f"{sum(int(r.get('today') or 0) for r in rest):,} | {sum(int(r.get('urgent') or 0) for r in rest):,} | "
                     f"{sum(int(r.get('shipment_mentions') or 0) for r in rest):,} | - |")
    if not active:
        lines.append("| No messages in the selected window | 0 | 0 | 0 | 0 | - |")
    if ctx.daily:
        lines += ["", "## Messages per day (from database)", "| Date | Messages | Groups |", "|---|---|---|"]
        for row in ctx.daily:
            day = datetime.strptime(str(row["day"]), "%Y-%m-%d").strftime("%a %d %b %Y")
            lines.append(f"| {day} | {int(row['messages']):,} | {int(row['groups']):,} |")
    return "\n".join(lines)


def _date(year: int | None, month: int, day: int, today: date) -> date | None:
    try:
        value = date(year or today.year, month, day)
    except ValueError:
        return None
    if year is None and value > today:  # "26 dec" asked in January means last December
        value = date(today.year - 1, month, day)
    return value


def asked_day(question: str, now: datetime) -> date | None:
    today = now.astimezone(IST).date()
    if m := ISO.search(question):
        return _date(int(m.group(1)), int(m.group(2)), int(m.group(3)), today)
    if m := DAY_MONTH.search(question):
        return _date(int(m.group(3)) if m.group(3) else None, MONTHS[m.group(2).lower()], int(m.group(1)), today)
    if m := MONTH_DAY.search(question):
        return _date(int(m.group(3)) if m.group(3) else None, MONTHS[m.group(1).lower()], int(m.group(2)), today)
    if m := NUMERIC.search(question):
        year = m.group(3)
        year = (2000 + int(year) if len(year) == 2 else int(year)) if year else None
        return _date(year, int(m.group(2)), int(m.group(1)), today)  # Indian order: day/month
    if DAY_BEFORE.search(question):
        return today - timedelta(days=2)
    if YESTERDAY.search(question):
        return today - timedelta(days=1)
    if TODAY.search(question):
        return today
    return None


def day_count_question(question: str, now: datetime) -> date | None:
    """The day asked about, when the question is only "how many messages / groups on <day>"."""
    if len(question.split()) > 16 or not COUNT_QUESTION.search(question) or not ABOUT_MESSAGES.search(question):
        return None
    if NEEDS_AI.search(question):
        return None
    return asked_day(question, now)


@dataclass
class DayCount:
    day: date
    messages: int
    groups: int
    received: int            # stored that day, whenever they were sent (history sync arrives late)
    scope_groups: int
    top: list[tuple[str, int]]   # (group name, messages) busiest first
    last_message_at: datetime | None = None


def render_day_count(question: str, c: DayCount, now: datetime) -> str:
    hinglish = bool(HINGLISH.search(question))
    today = now.astimezone(IST).date()
    label = c.day.strftime("%a %d %b %Y")
    when = ("aaj" if hinglish else "today") if c.day == today else label
    if hinglish:
        lines = [f"**{label}** ko **{c.messages:,} messages** aaye, **{c.groups} groups** me "
                 f"(kul {c.scope_groups} groups me se)." if c.messages else
                 f"**{label}** ko {c.scope_groups} groups me se **kisi bhi group me message nahi aaya** (0 messages)."]
    else:
        lines = [f"On **{label}**, **{c.messages:,} messages** were sent in **{c.groups} groups** "
                 f"(out of {c.scope_groups})." if c.messages else
                 f"On **{label}**, **no messages** were sent in any of the {c.scope_groups} groups."]
    if c.top:
        lines += ["", "| Group | Messages |", "|---|---|"]
        lines += [f"| {name} | {count:,} |" for name, count in c.top]
        if c.groups > len(c.top):
            lines.append(f"| {'Baaki' if hinglish else 'Other'} {c.groups - len(c.top)} groups | "
                         f"{c.messages - sum(n for _, n in c.top):,} |")
    if c.received > c.messages:
        late = c.received - c.messages
        lines += ["", (f"Note: {when} service ne {c.received:,} messages receive kiye, jinme se {late:,} pehle ke din "
                       f"ke hain (WhatsApp history sync se der se aaye). Upar ki ginti message bhejne ke time se hai."
                       if hinglish else
                       f"Note: the service received {c.received:,} messages {when}; {late:,} of them were sent on "
                       f"earlier days and arrived late (WhatsApp history sync). Counts above use the time a message "
                       f"was sent.")]
    if c.day == today and not c.messages and c.last_message_at:
        last = c.last_message_at.astimezone(IST).strftime("%d %b %I:%M %p")
        lines += ["", f"{'Aakhri message' if hinglish else 'The latest message'}: {last}."]
    return "\n".join(lines)
