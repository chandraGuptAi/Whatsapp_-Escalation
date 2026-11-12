"""Who is a sender: verified from the WhatsApp name pattern, otherwise inferred from behaviour.

Excel signs (Seller column): 🛒 seller, 👤 employee, ⚠️ ID/name mismatch, ❓ unknown.
Only the "Name-ID-Role" pattern (or the master directory, when present) verifies a person. Everyone
else stays ❓, but gets a likely role so staff replies can still be linked to seller escalations:
"Bigship" in the name means likely staff; otherwise the AI speaker labels decide (at least
MIN_VOTES labelled messages, SHARE of them one way); otherwise @mentions: someone mostly tagged in
seller-voice messages is likely staff, someone mostly tagged in staff-voice messages is likely seller.
"""

from __future__ import annotations

import re

VERSION = "identity-1"
SIGNS = {"seller": "🛒", "employee": "👤", "mismatch": "⚠️", "unknown": "❓"}
PATTERN = re.compile(r"\s*(.*?)\s*-\s*(\d+)\s*-\s*(Seller|BIGSHIP|Employee)\s*", re.I)
STAFF_NAME = re.compile(r"big\s*ship", re.I)
MIN_VOTES, SHARE = 3, 0.7


def parse(label: str | None) -> dict | None:
    found = PATTERN.fullmatch(str(label or ""))
    if not found:
        return None
    return dict(name=found[1], id=found[2], role="seller" if found[3].lower() == "seller" else "employee")


def normalized(name: str | None) -> str:
    return " ".join(str(name or "").casefold().split())


def decide(person: dict, id_names: dict[str, set[str]], directory_check=None) -> dict:
    """person: author, name, phone, staff_votes, seller_votes. id_names: pattern ID -> names seen with it."""
    parsed = parse(person["name"])
    status, verified_role, person_id = "unknown", None, None
    if directory_check:
        # Authoritative master directory, when uploaded: seller / employee / mismatch / unknown.
        status = directory_check(person)
        verified_role = status if status in ("seller", "employee") else None
    if status == "unknown" and parsed:
        person_id = parsed["id"]
        if len(id_names.get(parsed["id"], ())) > 1:
            status = "mismatch"  # One ID claimed under different names.
        else:
            status, verified_role = parsed["role"], parsed["role"]
    votes = person["staff_votes"] + person["seller_votes"]
    inferred = None
    if STAFF_NAME.search(person["name"] or ""):
        inferred = "employee"
    elif votes >= MIN_VOTES and person["staff_votes"] / votes >= SHARE:
        inferred = "employee"
    elif votes >= MIN_VOTES and person["seller_votes"] / votes >= SHARE:
        inferred = "seller"
    else:
        by_seller, by_staff = person.get("tagged_by_seller", 0), person.get("tagged_by_staff", 0)
        if by_seller >= MIN_VOTES and by_seller >= 2 * by_staff:
            inferred = "employee"
        elif by_staff >= MIN_VOTES and by_staff >= 2 * by_seller:
            inferred = "seller"
    effective = verified_role or inferred
    display = (parsed["name"] if parsed else person["name"]) or person["phone"] or person["author"]
    hint = {"employee": " (likely staff)", "seller": " (likely seller)"}.get(inferred, "") if not verified_role else ""
    return dict(author=person["author"], status=status, verified_role=verified_role, inferred_role=inferred,
                effective_role=effective, person_id=person_id, sign=SIGNS[status],
                label=f"{SIGNS[status]} {display}{hint}", staff_votes=person["staff_votes"],
                seller_votes=person["seller_votes"])


def decide_all(people: list[dict], directory_check=None) -> list[dict]:
    id_names: dict[str, set[str]] = {}
    for person in people:
        parsed = parse(person["name"])
        if parsed:
            id_names.setdefault(parsed["id"], set()).add(normalized(parsed["name"]))
    return [decide(p, id_names, directory_check) for p in people]
