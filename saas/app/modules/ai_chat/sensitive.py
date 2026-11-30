"""Finds keys, passwords and personal data in what a user types into the chat, before it is saved
or sent to an AI provider.

Three levels, each with a fixed action:
  high    secrets (API keys, passwords, OTPs, private keys, CVV). Always removed: never saved, never
          sent. The question is held until the user confirms sending the rest.
  medium  identity and money (Aadhaar, PAN, card, bank account, UPI id). Masked in the saved message
          and in the AI request. The question is held until the user confirms.
  low     phone numbers and emails. Allowed (people track shipments by phone); the AI gateway
          replaces them with tokens before the provider sees them. Shown as a notice only.

A finding never contains the value itself, only a masked preview such as "•••• •••• 1234".
AWB numbers look like card or Aadhaar numbers, so those two also need a checksum plus either the
usual grouped format or a keyword nearby ("aadhaar", "card").
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from app.shared.awb import find_awbs

SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2}


@dataclass(frozen=True)
class Finding:
    kind: str
    label: str
    severity: str           # low | medium | high
    action: str             # removed | masked | masked_for_ai
    preview: str
    start: int
    end: int
    message: str

    def public(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Scan:
    findings: list[Finding]
    clean_text: str          # secrets removed, identity/money masked; phones/emails left for the gateway

    @property
    def needs_confirmation(self) -> bool:
        return any(f.severity in ("medium", "high") for f in self.findings)

    @property
    def blocked_kinds(self) -> list[str]:
        return sorted({f.kind for f in self.findings if f.severity == "high"})

    def summary(self) -> dict:
        """Counts only, for the audit log."""
        counts: dict[str, int] = {}
        for f in self.findings:
            counts[f.kind] = counts.get(f.kind, 0) + 1
        return counts


# ------------------------------------------------------------------ checksums

def luhn_ok(digits: str) -> bool:
    total, double = 0, False
    for ch in reversed(digits):
        n = int(ch)
        if double:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
        double = not double
    return total % 10 == 0


_VERHOEFF_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_VERHOEFF_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def verhoeff_ok(digits: str) -> bool:
    check = 0
    for i, ch in enumerate(reversed(digits)):
        check = _VERHOEFF_D[check][_VERHOEFF_P[i % 8][int(ch)]]
    return check == 0


# ------------------------------------------------------------------ rules

def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def _tail(value: str, keep: int = 4) -> str:
    digits = _digits(value) or value
    return "•" * max(0, min(8, len(digits) - keep)) + digits[-keep:]


SECRET_RULES: list[tuple[str, str, re.Pattern]] = [
    ("private_key", "Private key", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S)),
    ("api_key", "API key", re.compile(
        r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}"
        r"|gh[pousr]_[A-Za-z0-9]{30,}|xox[abprs]-[A-Za-z0-9-]{10,}|rzp_(?:live|test)_[A-Za-z0-9]{10,})")),
    ("access_token", "Access token", re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|\bBearer\s+[A-Za-z0-9._~+/-]{20,}=*", re.I)),
    ("api_key", "API key or secret", re.compile(
        r"(?i)\b(?:api[_ -]?key|secret(?:[_ -]?key)?|client[_ -]?secret|access[_ -]?key|auth[_ -]?token|token)"
        r"\s*(?:is|hai|:|=|-)\s*['\"]?([A-Za-z0-9_\-./+=]{12,})")),
    # "password: x" / "pwd = x" / "password is x"; without a separator only a value with a digit
    # ("mera password abc123 hai"), so "please pass this to the hub" is not a password.
    ("password", "Password", re.compile(
        r"(?i)(?:\b(?:password|passwd|pwd|passcode|login\s+pass)|पासवर्ड)\s*(?:\bis\b|\bhai\b|:|=|-)\s*['\"]?(\S{4,})")),
    ("password", "Password", re.compile(r"(?i)(?:\b(?:password|passwd|passcode)|पासवर्ड)\s+['\"]?((?=\S*\d)\S{6,})")),
    ("otp", "OTP", re.compile(r"(?i)\b(?:otp|one[- ]time[- ]password|verification code)\b\D{0,12}(\d{4,8})\b")),
    ("cvv", "Card CVV", re.compile(r"(?i)\b(?:cvv|cvc|cvv2)\b\D{0,6}(\d{3,4})\b")),
    ("database_url", "Database password", re.compile(
        r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^\s:/@]+:([^\s@]+)@", re.I)),
]

PAN = re.compile(r"\b[A-Z]{3}[ABCFGHLJPTK][A-Z]\d{4}[A-Z]\b")
AADHAAR = re.compile(r"(?<!\d)([2-9]\d{3})([ -]?)(\d{4})\2(\d{4})(?!\d)")
AADHAAR_WORD = re.compile(r"(?i)\b(?:aadhaa?r|adhaar|aadhar|uidai|uid)\b|आधार")
CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
CARD_WORD = re.compile(r"(?i)\b(?:card|credit|debit|visa|master\s?card|rupay|amex)\b")
BANK = re.compile(r"(?i)\b(?:a/?c|account|acct|acc)\s*(?:no\.?|number|num|#)?\s*(?:is|hai|:|-)?\s*(\d{9,18})\b")
UPI = re.compile(r"\b[\w.\-]{2,}@(?:ok(?:axis|sbi|hdfcbank|icici)|ybl|ibl|axl|paytm|upi|apl|ptyes|ptsbi|ptaxis|"
                 r"pthdfc|jio|freecharge|airtel|kotak|icici|hdfcbank|sbi|axisbank|yesbank|idfcbank)\b", re.I)
EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")

MESSAGES = {
    "high": "{label} detected. It was removed: it is never saved or sent to the AI. "
            "Never share keys, passwords or OTPs in chat; change it if it was real.",
    "medium": "{label} detected. It is masked in the saved chat and in the AI request.",
    "low": "{label} detected. It is replaced with a private token before the AI sees it.",
}


def scan(text: str) -> Scan:
    """Never raises on odd input; overlapping matches keep the most severe one."""
    text = text or ""
    candidates: list[Finding] = []
    awbs = set(find_awbs(text))

    def add(kind, label, severity, start, end, preview):
        action = {"high": "removed", "medium": "masked", "low": "masked_for_ai"}[severity]
        candidates.append(Finding(kind, label, severity, action, preview, start, end,
                                  MESSAGES[severity].format(label=label)))

    for kind, label, pattern in SECRET_RULES:
        for m in pattern.finditer(text):
            span = m.span(1) if m.groups() and m.group(1) else m.span()
            add(kind, label, "high", *span, "••••••")

    for m in PAN.finditer(text):
        add("pan", "PAN number", "medium", *m.span(), "•••••" + m.group()[5:9] + "•")
    near_aadhaar = bool(AADHAAR_WORD.search(text))
    for m in AADHAAR.finditer(text):
        digits = _digits(m.group())
        grouped = bool(m.group(2))
        # A valid checksum needs the 4-4-4 format or the word nearby; the word plus the format is
        # enough on its own (a mistyped Aadhaar is still somebody's Aadhaar).
        if digits not in awbs and ((verhoeff_ok(digits) and (grouped or near_aadhaar)) or (grouped and near_aadhaar)):
            add("aadhaar", "Aadhaar number", "medium", *m.span(), "•••• •••• " + digits[-4:])
    near_card = bool(CARD_WORD.search(text))
    for m in CARD.finditer(text):
        digits = _digits(m.group())
        grouped = bool(re.fullmatch(r"\d{4}([ -])\d{4}\1\d{4}\1\d{1,7}", m.group().strip()))
        if 13 <= len(digits) <= 19 and digits not in awbs and luhn_ok(digits) and (grouped or near_card):
            add("card", "Card number", "medium", *m.span(), _tail(digits))
    for m in BANK.finditer(text):  # "account no" is explicit, even when the number is AWB-shaped
        add("bank_account", "Bank account number", "medium", *m.span(1), _tail(m.group(1)))
    for m in UPI.finditer(text):
        add("upi", "UPI id", "medium", *m.span(), "••••@" + m.group().split("@", 1)[1])
    for m in EMAIL.finditer(text):
        add("email", "Email address", "low", *m.span(), m.group()[0] + "•••@" + m.group().split("@", 1)[1])
    for m in PHONE.finditer(text):
        if _digits(m.group())[-10:] not in awbs:
            add("phone", "Phone number", "low", *m.span(), _tail(m.group()))

    # Keep the most severe finding where spans overlap (a card number is not also a phone number).
    findings: list[Finding] = []
    for f in sorted(candidates, key=lambda f: (-SEVERITY_ORDER[f.severity], f.start, -(f.end - f.start))):
        if all(f.end <= kept.start or f.start >= kept.end for kept in findings):
            findings.append(f)
    findings.sort(key=lambda f: f.start)

    clean = text
    for f in sorted(findings, key=lambda f: f.start, reverse=True):
        if f.severity == "high":
            clean = clean[:f.start] + f"[{f.label.upper()} REMOVED]" + clean[f.end:]
        elif f.severity == "medium":
            clean = clean[:f.start] + f"[{f.label.upper()} {f.preview}]" + clean[f.end:]
    return Scan(findings=findings, clean_text=clean)
