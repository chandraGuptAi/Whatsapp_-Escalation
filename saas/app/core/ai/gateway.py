"""The only code allowed to send tenant data to an AI provider.

Order for every request: keep allowed fields -> mask personal data -> size budget ->
cache lookup -> provider call -> audit row -> cache store. A rerun over unchanged data
is answered from app.analysis_cache without calling the provider at all.

Two answer shapes share that path:
  complete_json(): structured records in, JSON out (caller restores masked values if needed).
  complete_text(): a prepared text (e.g. a chat transcript) in, Markdown/text out, with masked
                   values put back before it is returned.
  complete_text_with_usage(): the same, plus the billed usage of that one call (chat answers).

Every call row in app.ai_calls carries its token counts and its price at the time of the call
(cost_usd / cost_inr), and the user and chat it was made for, so usage can be billed later.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

from ..db import Database, tenant_transaction
from ..errors import AppError
from ..security import Cipher
from .pricing import Pricing
from .redact import Redactor, restore

CACHE_TTL_SECONDS = 7 * 24 * 3600


@dataclass(frozen=True)
class AIRequest:
    purpose: str
    prompt_version: str
    system_prompt: str
    # Structured input (complete_json): only allowed_fields of each record are sent.
    records: list[dict] = field(default_factory=list)
    allowed_fields: tuple[str, ...] = ()
    # field -> pii kind, for fields that are personal as a whole (e.g. sender_name -> "name")
    personal_fields: dict[str, str] = field(default_factory=dict)
    # Prepared text input (complete_text), e.g. a transcript built from messages.
    text: str | None = None
    # exact strings inside `text` to mask, value -> pii kind (e.g. {"Ramesh FE": "name"})
    personal_values: dict[str, str] = field(default_factory=dict)
    keep_values: frozenset[str] = frozenset()
    job_id: UUID | None = None
    # Who the call is billed to, recorded on its app.ai_calls row.
    user_id: UUID | None = None
    conversation_id: UUID | None = None


@dataclass(frozen=True)
class AIUsage:
    """What one gateway call cost. A cache hit costs nothing: no provider call was made."""
    ai_call_id: UUID | None
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = Decimal(0)
    cost_inr: Decimal = Decimal(0)
    cache_hit: bool = False
    latency_ms: int | None = None


class AIGateway:
    def __init__(self, provider, cipher: Cipher | None, pepper: str, max_input_tokens: int, *,
                 pricing: Pricing | None = None):
        self.provider, self.cipher, self.pepper, self.max_input_tokens = provider, cipher, pepper, max_input_tokens
        self.pricing = pricing or Pricing()

    async def complete_json(self, db: Database, tenant_id: UUID, request: AIRequest) -> dict:
        """Uses its own short transactions: no connection is held while the provider runs,
        and audit rows are committed even when the call fails."""
        return (await self._complete(db, tenant_id, request, "json"))[0]

    async def complete_text(self, db: Database, tenant_id: UUID, request: AIRequest) -> str:
        """Text/Markdown answer with masked values restored for the tenant's own report."""
        return (await self.complete_text_with_usage(db, tenant_id, request))[0]

    async def complete_text_with_usage(self, db: Database, tenant_id: UUID,
                                       request: AIRequest) -> tuple[str, AIUsage]:
        result, usage = await self._complete(db, tenant_id, request, "text")
        async with tenant_transaction(db, tenant_id) as conn:
            return await restore(conn, self.cipher, tenant_id, result["text"]), usage

    async def _complete(self, db: Database, tenant_id: UUID, request: AIRequest,
                        shape: str) -> tuple[dict, AIUsage]:
        if self.cipher is None:
            raise RuntimeError("DATA_ENCRYPTION_KEY must be configured before AI calls")
        async with tenant_transaction(db, tenant_id) as conn:
            redactor = Redactor(conn, self.cipher, tenant_id, self.pepper)
            body = await self._body(redactor, request, shape)
            digest = hashlib.sha256(f"{shape}\n{request.prompt_version}\n{request.system_prompt}\n{body}"
                                    .encode()).hexdigest()
            audit = {"tenant_id": tenant_id, "job_id": request.job_id, "purpose": request.purpose,
                     "prompt_version": request.prompt_version, "payload_hash": digest,
                     "fields_sent": list(request.allowed_fields) or ["text"], "redaction_count": redactor.count,
                     "user_id": request.user_id, "conversation_id": request.conversation_id}
            if len(body) // 3 > self.max_input_tokens:
                await self._audit(conn, audit, status="rejected", error="input over token budget")
                hit, rejected = None, True
            else:
                cur = await conn.execute(
                    """UPDATE app.analysis_cache SET hit_count = hit_count + 1
                        WHERE content_hash = %s AND prompt_version = %s AND expires_at > now() RETURNING result""",
                    (digest, request.prompt_version),
                )
                hit, rejected = await cur.fetchone(), False
                if hit is not None:
                    call_id = await self._audit(conn, audit, status="ok", cache_hit=True)
        if rejected:
            raise AppError("Too much data for one report; narrow the groups or time window", code="too_large")
        if hit is not None:
            return hit["result"], AIUsage(ai_call_id=call_id, model=self.provider.model, cache_hit=True)

        started = time.monotonic()
        try:
            if shape == "json":
                result, usage = await self.provider.complete_json(request.system_prompt, body)
            else:
                text, usage = await self.provider.complete_text(request.system_prompt, body)
                result = {"text": text}
        except Exception as exc:
            async with tenant_transaction(db, tenant_id) as conn:
                await self._audit(conn, audit, status="error", error=f"{type(exc).__name__}: {exc}"[:500],
                                  latency_ms=int((time.monotonic() - started) * 1000))
            raise
        latency_ms = int((time.monotonic() - started) * 1000)

        from psycopg.types.json import Jsonb

        tokens_in, tokens_out = int(usage.get("tokens_in") or 0), int(usage.get("tokens_out") or 0)
        cost_usd, cost_inr = self.pricing.cost(tokens_in, tokens_out)

        async with tenant_transaction(db, tenant_id) as conn:
            call_id = await self._audit(conn, audit, status="ok", latency_ms=latency_ms, tokens_in=tokens_in,
                                        tokens_out=tokens_out, cost_usd=cost_usd, cost_inr=cost_inr)
            await conn.execute(
                """INSERT INTO app.analysis_cache (tenant_id, content_hash, prompt_version, result, expires_at)
                   VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s))
                   ON CONFLICT (tenant_id, content_hash, prompt_version)
                   DO UPDATE SET result = EXCLUDED.result, expires_at = EXCLUDED.expires_at""",
                (tenant_id, digest, request.prompt_version, Jsonb(result), CACHE_TTL_SECONDS),
            )
        return result, AIUsage(ai_call_id=call_id, model=self.provider.model, tokens_in=tokens_in,
                               tokens_out=tokens_out, cost_usd=cost_usd, cost_inr=cost_inr, latency_ms=latency_ms)

    async def _body(self, redactor: Redactor, request: AIRequest, shape: str) -> str:
        if shape == "text":
            if request.text is None:
                raise ValueError("complete_text needs AIRequest.text")
            text = request.text
            for value in sorted(request.personal_values, key=len, reverse=True):  # longest first
                if value and value in text:
                    text = text.replace(value, await redactor.token_for(request.personal_values[value], value))
            return await redactor.redact_text(text, request.keep_values)
        payload = [await self._prepare(redactor, record, request) for record in request.records]
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    async def _prepare(self, redactor: Redactor, record: dict, request: AIRequest) -> dict:
        row = {}
        for name in request.allowed_fields:
            value = record.get(name)
            if value is None or value == "":
                continue
            if name in request.personal_fields:
                value = await redactor.token_for(request.personal_fields[name], str(value))
            elif isinstance(value, str):
                value = await redactor.redact_text(value, request.keep_values)
            row[name] = value
        return row

    async def _audit(self, conn, audit: dict, *, status: str, error: str | None = None, cache_hit: bool = False,
                     latency_ms: int | None = None, tokens_in: int = 0, tokens_out: int = 0,
                     cost_usd: Decimal = Decimal(0), cost_inr: Decimal = Decimal(0)) -> UUID:
        cur = await conn.execute(
            """INSERT INTO app.ai_calls (tenant_id, job_id, provider, model, purpose, prompt_version, payload_hash,
                                         fields_sent, redaction_count, tokens_in, tokens_out, latency_ms,
                                         cache_hit, status, error, user_id, conversation_id, cost_usd, cost_inr)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               RETURNING id""",
            (audit["tenant_id"], audit["job_id"], self.provider.name, self.provider.model, audit["purpose"],
             audit["prompt_version"], audit["payload_hash"], audit["fields_sent"], audit["redaction_count"],
             tokens_in, tokens_out, latency_ms, cache_hit, status, error, audit["user_id"],
             audit["conversation_id"], cost_usd, cost_inr),
        )
        return (await cur.fetchone())["id"]
