"""Sensitive-data warnings for chat input: what is caught, what is left alone, what is saved."""
from __future__ import annotations

import pytest

from app.modules.ai_chat.sensitive import luhn_ok, scan, verhoeff_ok


def kinds(text: str) -> dict[str, str]:
    return {f.kind: f.severity for f in scan(text).findings}


@pytest.mark.parametrize("text", [
    "Summarise today's escalations across all groups",
    "please pass this to the hub team",
    "AWB 39488811896996 - Out for Pickup",
    "BGSC0078363792 pending since Friday",
    "Delhivery ka token number 45 hai",
    "Which team replies slowest?",
])
def test_ordinary_operations_questions_raise_nothing(text):
    assert scan(text).findings == []


@pytest.mark.parametrize("text, kind", [
    ("my key is sk-abcdefghijklmnopqrstuvwxyz123456", "api_key"),
    ("AKIAABCDEFGHIJKLMNOP", "api_key"),
    ("api_key = 9f8e7d6c5b4a39281706", "api_key"),
    ("password: Hunter22!", "password"),
    ("mera password abc123 hai", "password"),
    ("OTP 482913 shared by seller", "otp"),
    ("cvv 123", "cvv"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz.0123456789", "access_token"),
    ("postgresql://app:Sup3rS3cret@db:5432/x", "database_url"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----", "private_key"),
])
def test_secrets_are_high_and_removed(text, kind):
    result = scan(text)
    assert kinds(text).get(kind) == "high"
    assert result.needs_confirmation and kind in result.blocked_kinds
    assert "REMOVED" in result.clean_text


def test_secret_value_never_survives_in_clean_text_or_findings():
    secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
    result = scan(f"use {secret} for deepseek")
    assert secret not in result.clean_text
    assert all(secret not in str(f.public()) for f in result.findings)


@pytest.mark.parametrize("text, kind", [
    ("aadhaar 2345 6789 0124", "aadhaar"),
    ("PAN ABCPE1234F", "pan"),
    ("card 4111 1111 1111 1111", "card"),
    ("account no 123456789012", "bank_account"),
    ("pay to rohit@okaxis", "upi"),
])
def test_identity_and_money_are_masked_and_need_confirmation(text, kind):
    result = scan(text)
    assert kinds(text)[kind] == "medium"
    assert result.needs_confirmation and not result.blocked_kinds
    finding = next(f for f in result.findings if f.kind == kind)
    assert text[finding.start:finding.end] not in result.clean_text


def test_phone_and_email_are_notices_left_for_the_gateway_to_mask():
    text = "AWB 9123456789 stuck, call 9876543210 or mail rohit@gmail.com"
    result = scan(text)
    assert kinds(text) == {"phone": "low", "email": "low"}
    assert not result.needs_confirmation
    assert result.clean_text == text


def test_awb_shaped_numbers_are_not_cards_or_aadhaar():
    # Luhn-valid 16 digits, but no card word and no 4-4-4-4 grouping: a shipment, not a card.
    assert luhn_ok("4111111111111111")
    assert kinds("AWB 4111111111111111 delayed") == {}
    # Verhoeff-valid 12 digits without the word or grouping.
    assert verhoeff_ok("234567890124")
    assert kinds("shipment 234567890124 RTO") == {}


def test_overlapping_matches_keep_the_most_severe():
    result = scan("card 4111 1111 1111 1111")
    assert [f.kind for f in result.findings] == ["card"]
