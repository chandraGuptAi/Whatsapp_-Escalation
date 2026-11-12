"""AWB cases for one group, built in code from saved message facts and sender roles (ledger v2).

One case per (seller-side sender, AWB). Per message, in time order:
- Speaker side: the sender's role (verified or likely); else the message's AI speaker label; else the
  message counts as seller-side (every non-staff sender's escalations are counted).
- Seller-side message naming an AWB (directly, or by quoting a message that does): the first one raises
  the case, later ones are follow-ups (No. of Escalation Entries). Acknowledgements are not entries; a
  receipt confirmation resolves the sender's own case.
- Staff message naming an AWB: the first one after a raise is the case's staff response (Revert TAT /
  Revert Date); its stated shipment status becomes the Order Status; a terminal status (Delivered,
  Picked, RTO) or a resolution claim resolves the case. Staff updates with no seller escalation behind
  them only update the AWB's order status: they are not escalations.
- Staff often reply without repeating the AWB ("arranging, will update"). A staff message with no AWB and
  no quote answers the seller cases raised since the previous staff message (within REPLY_WINDOW); if it
  @mentions a seller, only that seller's cases.
- A seller follow-up after a resolution reopens the case.
"""

from __future__ import annotations

import re

from app.shared.logistics import taxonomy

TERMINAL = {"Delivered", "Picked", "RTO"}
PRIORITY_RANK = {"normal": 0, "high": 1, "critical": 2}
NOT_ENTRIES = {"acknowledgement", "receipt_confirmation"}
REPLY_WINDOW = 12 * 3600
MENTION = re.compile(r"@(\d{8,20})")


def side(message: dict) -> str:
    role = message.get("effective_role")
    if role == "employee" or (role is None and message.get("voice") == "staff"):
        return "staff"
    return "seller"


def build(messages: list[dict], awbs: dict[int, list[dict]]) -> list[dict]:
    """messages: chronological rows (id, timestamp, author, wa_id, quoted_wa_id, body, intent, voice, category,
    subcategory, mile, priority, ack, effective_role, identity_status, label, author_name).
    awbs: message id -> [{awb, status, line}]. Returns ledger rows (see Ledger._insert)."""
    by_wa = {m["wa_id"]: m for m in messages if m.get("wa_id")}
    cases: dict[tuple[str, str], dict] = {}
    order_status: dict[str, tuple[str, int]] = {}  # awb -> (latest staff-stated status, message id)
    awaiting: list[dict] = []  # Seller cases raised or chased since the last staff message.
    for m in messages:
        items = {i["awb"]: i for i in awbs.get(m["id"], [])}
        quoted = by_wa.get(m.get("quoted_wa_id"))
        if not items and quoted and (quoted["timestamp"], quoted["id"]) < (m["timestamp"], m["id"]):
            items = {i["awb"]: dict(i, status=None) for i in awbs.get(quoted["id"], [])}  # reply in a thread
        if side(m) == "staff":
            if items:
                staff_message(m, items, quoted, cases, order_status)
                answered = {c["awb"] for c in awaiting if c["responseAt"] is not None}
                awaiting = [c for c in awaiting if c["awb"] not in items and c["awb"] not in answered]
            elif not quoted:
                awaiting = conversational_reply(m, awaiting)
        elif items:
            for case in seller_message(m, items, cases):
                if case not in awaiting:
                    awaiting.append(case)
    rows = []
    for (author, awb), case in cases.items():
        status = order_status.get(awb)
        if status:
            case["orderStatus"], case["orderStatusSource"] = status[0], "Staff message (unverified)"
        rows.append(case)
    return rows


def conversational_reply(m: dict, awaiting: list[dict]) -> list[dict]:
    """A staff message without an AWB answers the open questions since the previous staff message."""
    recent = [c for c in awaiting if m["timestamp"] - c["lastRaisedAt"] <= REPLY_WINDOW]
    mentioned = set(MENTION.findall(m.get("body") or ""))
    tagged = [c for c in recent if c["authorKey"].split("@")[0] in mentioned]
    if tagged:  # "@seller ..." answers that seller only; the others are still waiting.
        for case in tagged:
            answer(case, m, (m.get("body") or "")[:300])
        return [c for c in awaiting if c not in tagged]
    # Untagged, or tagging a colleague ("@ops please arrange"): staff acting on the open questions.
    for case in recent:
        answer(case, m, (m.get("body") or "")[:300])
    return []


def answer(case: dict, m: dict, text: str) -> None:
    if case["responseAt"] is None:
        case.update(responseAt=m["timestamp"], responseMessageId=m["id"], staffResponse=text)


def seller_message(m: dict, items: dict, cases: dict) -> list[dict]:
    intent = m.get("intent")
    touched = []
    if m.get("ack") or intent == "acknowledgement":
        return touched
    for awb in items:
        case = cases.get((m["author"], awb))
        if intent == "receipt_confirmation":
            if case and case["responseAt"] and not case["resolutionAt"]:
                case.update(resolutionAt=m["timestamp"], resolutionMessageId=m["id"], resolutionSource="seller_confirmation")
            continue
        if case is None:
            case = cases[(m["author"], awb)] = new_case(m, awb)
        else:
            case["raiseCount"] += 1
            case["sourceMessageIds"].append(m["id"])
            if case["resolutionAt"]:  # Chasing again after a resolution: the case is open again.
                case.update(resolutionAt=None, resolutionMessageId=None, resolutionSource=None)
        enrich(case, m)
        touched.append(case)
    return touched


def staff_message(m: dict, items: dict, quoted: dict | None, cases: dict, order_status: dict) -> None:
    for awb, item in items.items():
        if item.get("status"):
            order_status[awb] = (item["status"], m["id"])
        targets = [c for (author, a), c in cases.items() if a == awb and c["raisedAt"] <= m["timestamp"]]
        if quoted is not None and any(c["authorKey"] == quoted["author"] for c in targets):
            targets = [c for c in targets if c["authorKey"] == quoted["author"]]  # A quote answers one seller.
        for case in targets:
            if case["responseAt"] is None:
                case.update(responseAt=m["timestamp"], responseMessageId=m["id"],
                            staffResponse=(item.get("line") or m.get("body") or "")[:300])
            resolved = item.get("status") in TERMINAL or m.get("intent") == "resolution_claim"
            if resolved and case["resolutionAt"] is None and m["timestamp"] >= case["lastRaisedAt"]:
                case.update(resolutionAt=m["timestamp"], resolutionMessageId=m["id"], resolutionSource="staff_reported")


def new_case(m: dict, awb: str) -> dict:
    status = m.get("identity_status") or "unknown"
    label = m.get("label") or ("❓ " + (m.get("author_name") or m.get("author") or "Unknown"))
    return dict(awb=awb, authorKey=m["author"], sellerKey=m["author"], sellerLabel=label, identityStatus=status,
                raiseCount=1, raisedAt=m["timestamp"], lastRaisedAt=m["timestamp"], sourceMessageIds=[m["id"]],
                category=None, subcategory=None, mile=None, priority="normal", orderStatus="Unknown",
                orderStatusSource="Unknown", staffResponse="none", responseAt=None, responseMessageId=None,
                resolutionAt=None, resolutionMessageId=None, resolutionSource=None)


def enrich(case: dict, m: dict) -> None:
    case["lastRaisedAt"] = m["timestamp"]
    category = m.get("category")
    if category and category != taxonomy.UNCATEGORIZED and not case["category"]:
        case["category"], case["subcategory"] = category, m.get("subcategory")
    case["mile"] = case["mile"] or m.get("mile")
    if PRIORITY_RANK.get(m.get("priority") or "normal", 0) > PRIORITY_RANK.get(case["priority"], 0):
        case["priority"] = m["priority"]


def finish(case: dict) -> dict:
    """Display values for the ledger row."""
    case["mile"] = taxonomy.mile_of(case["category"]) or case["mile"]
    case["categoryLabel"] = taxonomy.label(case["category"], case["subcategory"])
    return case
