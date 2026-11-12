"""Ledger v2 case rules (pure code): entries, staff linking, order status, resolution, reopen."""
from app.core.analysis.cases import build, finish

SELLER = dict(effective_role="seller", identity_status="unknown", label="❓ Ravi (likely seller)")
OTHER = dict(effective_role=None, identity_status="unknown", label="❓ +919999999999")
STAFF = dict(effective_role="employee", identity_status="employee", label="👤 ARAFAT KHAN")
n = 0


def msg(who, author, ts, awbs=(), status=None, intent="new_issue", quoted=None, **extra):
    global n
    n += 1
    m = dict(id=n, timestamp=ts, author=author, author_name=author, wa_id=f"w{n}", quoted_wa_id=quoted, body=f"msg {n}",
             intent=intent, voice=None, category="Shipping Related Queries", subcategory="Urgent delivery",
             mile="Last Mile", priority="normal", **{"ack": False, **who, **extra})
    return m, [dict(awb=a, status=status, line=f"{a} {status or ''}".strip()) for a in awbs]


def run(*pairs):
    messages = [m for m, _ in pairs]
    return {(c["sellerKey"], c["awb"]): finish(c) for c in build(messages, {m["id"]: items for m, items in pairs})}


def test_follow_ups_response_status_and_resolution():
    cases = run(
        msg(SELLER, "ravi", 100, ["AWB1"]),
        msg(SELLER, "ravi", 200, ["AWB1"], intent="follow_up"),
        msg(STAFF, "arafat", 400, ["AWB1"], status="Out for Delivery", intent="status_update"),
        msg(STAFF, "arafat", 900, ["AWB1"], status="Delivered", intent="resolution_claim"),
    )
    c = cases[("ravi", "AWB1")]
    assert (c["raiseCount"], c["responseAt"], c["orderStatus"], c["resolutionAt"]) == (2, 400, "Delivered", 900)
    assert c["sellerLabel"] == "❓ Ravi (likely seller)" and c["categoryLabel"] == "Shipping Related Queries / Urgent delivery"
    assert c["resolutionSource"] == "staff_reported" and c["staffResponse"] == "AWB1 Out for Delivery"


def test_staff_bulk_update_is_not_an_escalation_but_sets_order_status():
    cases = run(
        msg(STAFF, "prabhat", 50, ["AWB1", "AWB2", "AWB3"], status="Picked", intent="status_update"),
        msg(OTHER, "unknown-seller", 100, ["AWB2"]),  # Unknown sender: counted seller-side.
    )
    assert list(cases) == [("unknown-seller", "AWB2")]
    assert cases[("unknown-seller", "AWB2")]["orderStatus"] == "Picked"  # Status known from the earlier staff sheet.
    assert cases[("unknown-seller", "AWB2")]["responseAt"] is None       # ...but that was not a reply to the case.


def test_quote_links_reply_to_one_seller_and_reopen_after_resolution():
    a, a_items = msg(SELLER, "ravi", 100, ["AWB9"])
    b, b_items = msg(OTHER, "meena", 110, ["AWB9"])
    cases = run(
        (a, a_items), (b, b_items),
        msg(STAFF, "arafat", 200, [], status=None, intent="action_taken", quoted=a["wa_id"]),  # quote: reply to Ravi only
        msg(SELLER, "ravi", 300, ["AWB9"], intent="receipt_confirmation"),
        msg(SELLER, "ravi", 500, ["AWB9"], intent="follow_up"),  # chases again: reopened
        msg(SELLER, "ravi", 600, [], intent="acknowledgement", ack=True),
    )
    ravi, meena = cases[("ravi", "AWB9")], cases[("meena", "AWB9")]
    assert ravi["responseAt"] == 200 and meena["responseAt"] is None
    assert ravi["resolutionAt"] is None and ravi["raiseCount"] == 2


def test_conversational_staff_reply_without_awb():
    cases = run(
        msg(SELLER, "ravi", 100, ["AWB5"]),
        msg(OTHER, "meena", 120, ["AWB6"]),
        msg(STAFF, "arafat", 200, [], intent="action_taken"),           # "ARRANGING URGENT DELIVERY ASAP"
        msg(SELLER, "ravi", 300, ["AWB7"]),
        msg(STAFF, "arafat", 400, [], intent="action_taken"),
    )
    assert cases[("ravi", "AWB5")]["responseAt"] == 200 and cases[("meena", "AWB6")]["responseAt"] == 200
    assert cases[("ravi", "AWB7")]["responseAt"] == 400  # Only questions since the previous staff message.


def test_staff_tagging_one_seller_answers_only_that_seller():
    a, a_items = msg(SELLER, "111111111111@lid", 100, ["AWB1"])
    b, b_items = msg(OTHER, "222222222222@lid", 110, ["AWB2"])
    tag, _ = msg(STAFF, "arafat", 200, [], intent="action_taken")
    tag["body"] = "@111111111111 sir aaj deliver ho jayega"
    cases = run((a, a_items), (b, b_items), (tag, []), msg(STAFF, "arafat", 50000 + 200, [], intent="action_taken"))
    assert cases[("111111111111@lid", "AWB1")]["responseAt"] == 200
    assert cases[("222222222222@lid", "AWB2")]["responseAt"] is None  # Next staff message is > 12 h later.


def test_mentions_decide_role_when_nothing_else_does():
    from app.core.analysis.identity import decide_all
    rows = {p["author"]: p for p in decide_all([
        dict(author="x@lid", name="Kamal", phone=None, staff_votes=0, seller_votes=0, tagged_by_seller=6, tagged_by_staff=1),
        dict(author="y@lid", name="Plant Bazar", phone=None, staff_votes=1, seller_votes=0, tagged_by_seller=0, tagged_by_staff=4),
    ])}
    assert rows["x@lid"]["label"] == "❓ Kamal (likely staff)" and rows["y@lid"]["label"] == "❓ Plant Bazar (likely seller)"
