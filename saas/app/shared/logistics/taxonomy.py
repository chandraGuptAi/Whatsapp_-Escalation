"""Bigship escalation taxonomy: the only categories a report may use.

Kept identical to the taxonomy in prompts/escalation-analyst.md. The mile follows from the category
(First Mile = pickup side, Last Mile = delivery side); other categories carry no mile.
"""

from __future__ import annotations

TAXONOMY: dict[str, list[str]] = {
    "Shipping Related Queries": [
        "Correct Address / Contact Number Update", "Urgent delivery", "Reattempt / Fake Remarks",
        "Shipment not Delivered (Need POD)", "Self-Collect Request", "Cancel Delivery / Mark RTO",
        "Delay in RTO Delivery", "Payment Mode to be Changed",
    ],
    "Issues with Pickup": [
        "Status Not Updated After Physical Pickup", "Picked up but Physical Shipment Not Collected",
        "Update E-Waybill", "Delay Picked", "Fake Remarks / Pickup Reattempt", "Cancel Shipment - Not Picked",
        "First Connection Required",
    ],
    "Weight Related Queries": [
        "Weight mismatch", "Reaudit Escalations", "Image Verification Pending", "Weight Updation Escalations",
        "Charged Weight Proof & Images", "Shipment Forfeit Queries", "Negative Wallet Queries",
        "Shipping Related Non-Compliance Penalties", "Others",
    ],
    "Finance": [
        "Billing Pending", "Overweight Charges Dispute", "RTO Charges Inquiry", "Additional Billing Concerns",
        "Remittance Processing Delay", "Early COD Charges Discrepancy", "Recharge Not Credited",
        "Recharge Applied to Incorrect Account", "KYC Verification Pending", "LTL Activation Request",
        "Cancelled Shipment Refund", "Update Company Email id", "Others",
    ],
    "Insurance / Claims": [
        "Claim Pending", "Damaged Product delivered", "Lost", "Missing / Partial Product Received / Empty Package",
        "Physically Delivered but not Updated", "Wrong Product delivered",
    ],
}
MILE = {"Shipping Related Queries": "Last Mile", "Issues with Pickup": "First Mile"}
UNCATEGORIZED = "Uncategorized"


def _key(value: str) -> str:
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


_CATEGORIES = {_key(c): c for c in TAXONOMY}
_SUBCATEGORIES = {c: {_key(s): s for s in subs} for c, subs in TAXONOMY.items()}


def normalize(category: str | None, subcategory: str | None) -> tuple[str, str | None]:
    """Snap an AI answer onto the taxonomy (tolerating case/punctuation); anything else is Uncategorized."""
    found = _CATEGORIES.get(_key(category))
    if not found:
        return UNCATEGORIZED, None
    return found, _SUBCATEGORIES[found].get(_key(subcategory))


def label(category: str | None, subcategory: str | None) -> str:
    """'Category / Subcategory' as shown in the Excel column."""
    if not category or category == UNCATEGORIZED:
        return UNCATEGORIZED
    return f"{category} / {subcategory}" if subcategory else category


def mile_of(category: str | None) -> str | None:
    return MILE.get(category or "")


def prompt_list() -> str:
    return "\n".join(f"- {c}: " + " | ".join(subs) for c, subs in TAXONOMY.items())
