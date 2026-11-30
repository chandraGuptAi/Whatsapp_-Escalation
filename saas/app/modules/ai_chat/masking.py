"""Reversible masking for one AI request, kept in memory (the ERP store has no encrypted vault).

Phones, emails and known sender names become tokens like <PHONE_a1b2c3> before the text leaves,
and the answer gets the real values back. AWB numbers named by the rules engine stay as they are:
the model needs them, and they are not personal data.
"""
from __future__ import annotations

import re
import secrets

from app.core.ai.redact import PATTERNS, TOKEN


class Masker:
    def __init__(self, keep: set[str] | frozenset[str] = frozenset()):
        self.keep = {re.sub(r"\D", "", value) for value in keep}
        self.values: dict[str, str] = {}      # token -> real value
        self._tokens: dict[tuple[str, str], str] = {}

    def _token(self, kind: str, value: str) -> str:
        key = (kind, re.sub(r"\D", "", value)[-10:] if kind == "phone" else value.strip().casefold())
        if key not in self._tokens:
            token = f"<{kind.upper()}_{secrets.token_hex(3)}>"
            while token in self.values:
                token = f"<{kind.upper()}_{secrets.token_hex(3)}>"
            self._tokens[key] = token
            self.values[token] = value.strip()
        return self._tokens[key]

    def mask(self, text: str, names: set[str] | frozenset[str] = frozenset()) -> str:
        for name in sorted((n for n in names if n and len(n.strip()) >= 3), key=len, reverse=True):
            pattern = re.compile(r"(?<!\w)" + re.escape(name.strip()) + r"(?!\w)")
            if pattern.search(text):
                text = pattern.sub(lambda _: self._token("name", name), text)
        for kind, pattern in PATTERNS.items():
            for value in set(pattern.findall(text)):
                if re.sub(r"\D", "", value) in self.keep:
                    continue
                text = text.replace(value, self._token(kind, value))
        return text

    def restore(self, text: str) -> str:
        return TOKEN.sub(lambda m: self.values.get(m.group(0), m.group(0)), text)

    @property
    def count(self) -> int:
        return len(self.values)
