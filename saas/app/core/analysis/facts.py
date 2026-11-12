"""Per-message facts by rules: which AWBs a message names, each AWB's own status, and acknowledgements.

AWBs come only from these rules, never from AI, so a report can never contain an invented shipment.
Handles one AWB per line ("39488811896996 - Out for Pickup"), pasted tab tables and attached
spreadsheets (one item per row, status from the remarks column). WhatsApp @mentions, phone numbers
and hidden sender ids are not shipments.
"""

from __future__ import annotations

import csv
import io
import re

from app.shared.logistics.awb import extract_awbs
from app.shared.logistics.classifier import classify
from app.shared.logistics.taxonomy import UNCATEGORIZED

VERSION = "facts-2"  # Bump when the rules change: every message is re-run (AI labels are kept).
MENTION = re.compile(r"@\d{5,20}")
EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
SHEET = re.compile(r"\[spreadsheet ([^\]\n]*)\]\s*\n", re.I)
AWB_HEADER = re.compile(r"\b(?:awb|lr|tracking|waybill|docket)\b", re.I)
REMARK_HEADER = re.compile(r"remark|status|issue|comment|reason|problem|query", re.I)
ACK_WORDS = {
    "ok", "okay", "okk", "okkk", "k", "kk", "thanks", "thank", "you", "thankyou", "thx", "ty", "noted", "sure",
    "done", "ji", "haan", "ha", "han", "hn", "yes", "ya", "yeah", "fine", "great", "good", "welcome", "alright",
    "sir", "mam", "maam", "madam", "bhai", "dear", "shukriya", "dhanyavad", "dhanyawad", "accha", "acha", "theek",
    "thik", "hai", "h", "noted.", "got", "it",
}
# Rules-only fallback when AI classification is unavailable (classifier label -> taxonomy).
RULE_CATEGORY = {
    "Pickup Pending": ("Issues with Pickup", "Delay Picked"),
    "Urgent Pickup Request": ("Issues with Pickup", "Delay Picked"),
    "Shipping Related – Urgent Delivery (Delay & Misroute)": ("Shipping Related Queries", "Urgent delivery"),
    "RTO Escalation": ("Shipping Related Queries", "Cancel Delivery / Mark RTO"),
    "Cancellation Request": ("Shipping Related Queries", "Cancel Delivery / Mark RTO"),
    "POD / Delivery Proof Request": ("Shipping Related Queries", "Shipment not Delivered (Need POD)"),
    "Customer Contact / NDR Issue": ("Shipping Related Queries", "Correct Address / Contact Number Update"),
    "RTO Revoke / Fake Remark / Self Collect": ("Shipping Related Queries", "Reattempt / Fake Remarks"),
    "High Value Shipment Delay": ("Shipping Related Queries", "Urgent delivery"),
}
URGENT = re.compile(r"\b(?:urgent|asap|immediately|escalat\w*|critical)\b|jaldi", re.I)
CRITICAL = re.compile(r"\b(?:legal|consumer court|police|fir|fraud|lawyer|notice)\b", re.I)


def clean(text: str) -> str:
    return EMAIL.sub(" ", MENTION.sub(" ", str(text or "")))


def is_ack(text: str) -> bool:
    text = clean(text)
    words = re.findall(r"[a-z]+", text.casefold())
    return bool(words) and len(words) <= 6 and all(w in ACK_WORDS for w in words) and not re.search(r"\d{6,}", text)


# Shipment states for the Order Status column. Pickup-side states first: the shared classifier only
# knows delivery-side states. Requests and issues ("cancel it", "call not connecting") are not states.
PICKUP_STATES = [
    # Negative pickup first: "not ready for pickup" / "picked nahi hua" must not read as picked.
    (re.compile(r"\bnot (?:yet )?picked\b|\bpicked(?: up)?\s*(?:nahi|nhi|ni)\b|\bnot ready for pick ?up\b"
                r"|\bpick ?up (?:pending|nahi|nhi|ni)\b|\bpending (?:for )?pick ?up\b", re.I), "Pickup Pending"),
    (re.compile(r"\bout for pick ?up\b|\bofp\b", re.I), "Out for Pickup"),
    (re.compile(r"\bpick ?up\s*(?:is\s*)?(?:done|completed?|ho gaya|hogaya|ho gya)\b|\bpicked(?: up)?\b", re.I), "Picked"),
    (re.compile(r"\breschedul", re.I), "Rescheduled"),
]
ORDER_STATES = {"Delivered": "Delivered", "Out For Delivery": "Out for Delivery", "In Transit": "In-Transit",
                "Undelivered (Generic)": "Undelivered", "Re-dispatch Required": "Reattempt / On Hold",
                "Shipment Missing": "Missing / Lost"}


def status_of(text: str) -> str | None:
    """Shipment state a line reports, or None (not every line states one)."""
    for pattern, state in PICKUP_STATES:
        if pattern.search(text):
            return state
    if re.search(r"\brto\b.{0,20}\b(?:delivered|done|initiated|marked)\b", text, re.I):
        return "RTO"
    return ORDER_STATES.get(classify(text)["status"])


# Payment references (bank transfer screenshots) are not shipments: "IMPS/P2A/630211438393/HDFC", "UTR: 4512...".
PAYMENT = re.compile(r"(?:imps|neft|rtgs|utr|upi|rrn|txn|transaction)[\s/:#-]*(?:[a-z0-9]{1,6}[\s/:#-]+)?$", re.I)


def awbs_in(text: str, hidden_ids: set[str]) -> list[dict]:
    text = clean(text)
    found = []
    for ref in extract_awbs(text):
        if ref["awb"] in hidden_ids:
            continue
        at = text.upper().find(ref["awb"])
        if at >= 0 and PAYMENT.search(text[max(0, at - 30):at]):
            continue
        found.append(ref)
    return found


def table_items(rows: list[list[str]], hidden_ids: set[str]) -> list[dict] | None:
    """Rows of a pasted table or spreadsheet, if one header row names an AWB column."""
    for index, header in enumerate(rows[:10]):
        cells = [str(c or "") for c in header]
        awb_col = next((i for i, c in enumerate(cells) if AWB_HEADER.search(c)), None)
        if awb_col is None:
            continue
        remark_col = next((i for i, c in enumerate(cells) if i != awb_col and REMARK_HEADER.search(c)), None)
        items = []
        for row in rows[index + 1:]:
            cells = [str(c or "").strip() for c in row]
            if awb_col >= len(cells):
                continue
            remark = cells[remark_col] if remark_col is not None and remark_col < len(cells) else ""
            for ref in awbs_in(cells[awb_col], hidden_ids):
                items.append(dict(awb=ref["awb"], status=status_of(remark) if remark else None,
                                  line=(remark or " ".join(c for c in cells if c))[:300], confidence="table"))
        return items
    return None


def extract(body: str, hidden_ids: set[str] = frozenset()) -> dict:
    """Rules facts for one message body."""
    body = str(body or "")
    caption, kind, items = body, "text", None
    sheet = SHEET.search(body)
    if sheet:
        kind, caption = "spreadsheet", body[:sheet.start()].strip()
        rows = list(csv.reader(io.StringIO(body[sheet.end():])))
        items = table_items(rows, hidden_ids)
        if items is None:  # No AWB header: fall back to every AWB in the sheet text.
            items = [dict(awb=r["awb"], status=None, line=caption[:300], confidence=r["confidence"])
                     for r in awbs_in(body[sheet.end():], hidden_ids)]
    elif "\t" in body:
        items = table_items([line.split("\t") for line in body.splitlines()], hidden_ids)
        if items is not None:
            kind = "table"
    if items is None:
        found: dict[str, dict] = {}
        for line in body.splitlines() or [body]:
            status = status_of(line)
            for ref in awbs_in(line, hidden_ids):
                item = found.setdefault(ref["awb"], dict(awb=ref["awb"], status=None, line=line.strip()[:300],
                                                         confidence=ref["confidence"]))
                item["status"] = status or item["status"]
        items = list(found.values())
        # One status sentence for a whole message ("these are delayed") applies to AWBs on other lines.
        whole = status_of(body)
        for item in items:
            item["status"] = item["status"] or whole
    deduped = {}
    for item in items:
        deduped.setdefault(item["awb"], item)
    items = list(deduped.values())
    ack = not items and is_ack(body)
    text = clean(caption)
    letters = len(re.findall(r"[^\W\d_]", text))
    observed = classify(text)
    category, subcategory = RULE_CATEGORY.get(observed["category"], (UNCATEGORIZED, None))
    priority = "critical" if CRITICAL.search(text) else "high" if URGENT.search(text) else "normal"
    return dict(
        kind=kind, ack=ack, items=items, caption=caption[:600],
        needs_ai=not ack and (letters >= 3 or bool(items)),
        rule_category=category, rule_subcategory=subcategory, rule_priority=priority,
    )
