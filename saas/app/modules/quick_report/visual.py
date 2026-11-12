"""Structured data for the visual Shipment Escalation Report, built from a finished quick report.

The AI's JSON is never trusted as-is: `normalize` coerces every field to the page's data model,
drops entries it cannot read, and derives the status chart from the escalation rows so the
doughnut always matches the table.
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from app.shared.ist import IST

STATUSES = ("OPEN", "ESCALATED", "RESOLVED")
STATUS_SLICES = (("OPEN", "Open, no update", "#C00000"), ("ESCALATED", "Escalated", "#C55A11"), ("RESOLVED", "Resolved", "#70AD47"))
KPI_COLORS = ("navy", "accent", "amber", "red")
PALETTE = ("#2E75B6", "#1F3864", "#C55A11", "#70AD47", "#C00000", "#7F7F7F")


def parse(text: str) -> dict:
    """The first {...} object in the reply, tolerating code fences or stray text around it."""
    start, end = (text or "").find("{"), (text or "").rfind("}")
    if start < 0 or end <= start:
        raise ValueError("The AI reply contained no JSON object.")
    value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("The AI reply was not a JSON object.")
    return value


def _text(value, limit: int = 300) -> str:
    return re.sub(r"\s+", " ", str(value)).strip()[:limit] if value is not None else ""


def _count(value) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def _items(value, limit: int) -> list[dict]:
    return [v for v in value if isinstance(v, dict)][:limit] if isinstance(value, list) else []


def _awb(value) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits or None


def clock(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, IST).strftime("%d %b, %I:%M %p").replace("AM", "am").replace("PM", "pm")


def normalize(raw: dict, meta: dict) -> dict:
    escalations = []
    for row in _items(raw.get("escalations"), 60):
        status = _text(row.get("status")).upper()
        escalations.append(
            dict(
                awb=_awb(row.get("awb")) or "-",
                issue=_text(row.get("issue"), 160),
                lastUpdate=_text(row.get("lastUpdate"), 40),
                status=status if status in STATUSES else "OPEN",
                statusNote=_text(row.get("statusNote"), 120),
            )
        )

    kpis = []
    for i, tile in enumerate(_items(raw.get("kpis"), 4)):
        label = _text(tile.get("label"), 40)
        if label:
            color = _text(tile.get("color")).lower()
            kpis.append(dict(value=_count(tile.get("value")), label=label, color=color if color in KPI_COLORS else KPI_COLORS[i % 4]))
    if not kpis:  # Fall back to counts the table itself supports.
        counts = {s: sum(e["status"] == s for e in escalations) for s in STATUSES}
        kpis = [
            dict(value=len(escalations), label="AWBs flagged", color="navy"),
            dict(value=counts["OPEN"], label="Open", color="red"),
            dict(value=counts["ESCALATED"], label="Escalated", color="amber"),
            dict(value=counts["RESOLVED"], label="Resolved", color="accent"),
        ]

    requests = [
        dict(type=_text(r.get("type"), 40), count=_count(r.get("count")), color=PALETTE[i % len(PALETTE)])
        for i, r in enumerate(_items(raw.get("requestsByType"), 6))
        if _text(r.get("type"))
    ]
    requests.sort(key=lambda r: -r["count"])
    for i, r in enumerate(requests):
        r["color"] = PALETTE[i % len(PALETTE)]

    timeline = []
    for event in _items(raw.get("timeline"), 30):
        date, time = _text(event.get("date")), _text(event.get("time"))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            continue
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", time)
        if not match or int(match.group(1)) > 23:
            continue
        item = {
            "date": date,
            "time": f"{int(match.group(1)):02d}:{match.group(2)}",
            "from": _text(event.get("from"), 40) or "Unknown",
            "message": _text(event.get("message"), 300),
        }
        if _awb(event.get("awb")):
            item["awb"] = _awb(event.get("awb"))
        if event.get("isQuote") is True:
            item["isQuote"] = True
        if event.get("isHighlight") is True:
            item["isHighlight"] = True
        timeline.append(item)
    timeline.sort(key=lambda e: (e["date"], e["time"]))

    return dict(
        title="Shipment Escalation Report",
        group=meta["group"],
        periodLabel=meta["periodLabel"],
        source=meta["source"],
        attachments=meta["attachments"],
        kpis=kpis,
        summary=_text(raw.get("summary"), 1500),
        requestsByType=requests,
        statusBreakdown=[
            dict(label=label, count=sum(e["status"] == status for e in escalations), color=color)
            for status, label, color in STATUS_SLICES
        ],
        escalations=escalations,
        observations=[
            dict(headline=_text(o.get("headline"), 160), detail=_text(o.get("detail"), 500))
            for o in _items(raw.get("observations"), 6)
            if _text(o.get("headline"))
        ],
        timeline=timeline,
    )
