"""Price of one AI call, fixed when the call is recorded so later price changes never rewrite a bill."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal


@dataclass(frozen=True)
class Pricing:
    # US dollars per one million tokens; usd_inr converts the bill for Indian invoices.
    input_per_mtok: float = 0.0
    output_per_mtok: float = 0.0
    usd_inr: float = 0.0

    def cost(self, tokens_in: int, tokens_out: int) -> tuple[Decimal, Decimal]:
        usd = (Decimal(tokens_in) * Decimal(str(self.input_per_mtok))
               + Decimal(tokens_out) * Decimal(str(self.output_per_mtok))) / Decimal(1_000_000)
        inr = usd * Decimal(str(self.usd_inr))
        return (usd.quantize(Decimal("0.00000001"), ROUND_HALF_UP), inr.quantize(Decimal("0.000001"), ROUND_HALF_UP))

    def describe(self) -> dict:
        return {"currency": "USD", "input_per_million_tokens": self.input_per_mtok,
                "output_per_million_tokens": self.output_per_mtok, "usd_inr": self.usd_inr}
