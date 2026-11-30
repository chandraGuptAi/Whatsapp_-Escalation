"""AI chat on real PostgreSQL (migration 006 applied) with a fake DeepSeek: sensitive-data hold,
masking, saved answer with sources, billed tokens, monthly budget and per-user privacy.
Skipped unless both URLs are set (see test_rls.py)."""
from __future__ import annotations

import asyncio
import base64
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

OWNER_URL, APP_URL = os.getenv("SAAS_TEST_OWNER_URL"), os.getenv("SAAS_TEST_APP_URL")
pytestmark = pytest.mark.skipif(not (OWNER_URL and APP_URL), reason="needs SAAS_TEST_OWNER_URL and SAAS_TEST_APP_URL")


class FakeDeepSeek:
    name, model = "deepseek", "fake-model"

    def __init__(self):
        self.calls = []

    async def complete_text(self, system_prompt, user_content):
        self.calls.append(user_content)
        name = next(token for token in user_content.split() if token.startswith("<NAME_"))
        return (f"AWB 9123456789 is stuck at Gurgaon hub [1]. Raised by {name.rstrip(':')}.",
                {"tokens_in": 2_000, "tokens_out": 500})


@pytest.fixture
def seeded():
    import psycopg

    tenant, session, group, user, other = (uuid.uuid4() for _ in range(5))
    now = datetime.now(timezone.utc)
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("INSERT INTO app.tenants (id, slug, name) VALUES (%s, %s, 'Chat tenant')",
                     (tenant, f"chat-{tenant.hex[:8]}"))
        for uid in (user, other):
            conn.execute("INSERT INTO app.users (id, email, full_name) VALUES (%s, %s, 'Ops user')",
                         (uid, f"{uid.hex[:10]}@example.test"))
        conn.execute("INSERT INTO app.tenant_modules (tenant_id, module_key) VALUES (%s, 'ai_chat')", (tenant,))
        conn.execute("INSERT INTO app.wa_sessions (id, tenant_id) VALUES (%s, %s)", (session, tenant))
        conn.execute("""INSERT INTO app.wa_groups (id, tenant_id, session_id, jid, name)
                        VALUES (%s, %s, %s, 'g@g.us', 'Delhivery Escalations')""", (group, tenant, session))
        for i, body in enumerate(["AWB 9123456789 stuck at Gurgaon hub, call 9876543210",
                                  "urgent: seller calling daily", "ok"]):
            conn.execute("""INSERT INTO app.messages (tenant_id, group_id, wa_msg_id, sender_hash, sender_name,
                            body, sent_at) VALUES (%s, %s, %s, %s, 'Rohit Seller', %s, %s)""",
                         (tenant, group, f"m{i}", f"s{i}", body, now - timedelta(hours=3 - i)))
    yield tenant, group, user, other
    with psycopg.connect(OWNER_URL, autocommit=True) as conn:
        conn.execute("DELETE FROM app.tenants WHERE id = %s", (tenant,))
        conn.execute("DELETE FROM app.users WHERE id = ANY(%s)", ([user, other],))


def test_chat_round_trip_with_warning_masking_sources_and_billing(seeded):
    import psycopg

    from app.core.ai import AIGateway
    from app.core.ai.pricing import Pricing
    from app.core.db import Database, tenant_transaction, use_selector_loop_on_windows
    from app.core.errors import AppError, NotFound, RateLimited
    from app.core.security import Cipher
    from app.core.tenancy import Principal
    from app.modules.ai_chat import service
    from app.modules.ai_chat.schemas import ConversationCreate, SendMessage, UsageQuery

    tenant, group, user, other = seeded
    fake = FakeDeepSeek()
    gateway = AIGateway(fake, Cipher(base64.b64encode(os.urandom(32)).decode()), "pepper", 60000,
                        pricing=Pricing(0.435, 0.87, 94))
    me = Principal(tenant_id=tenant, role="analyst", scopes=frozenset({"reports:read", "reports:write"}), user_id=user)
    them = Principal(tenant_id=tenant, role="analyst", scopes=me.scopes, user_id=other)
    use_selector_loop_on_windows()

    async def scenario():
        db = Database(APP_URL, min_size=1, max_size=4)
        await db.open()
        try:
            async with tenant_transaction(db, tenant) as conn:
                chat = await service.create_conversation(conn, me, ConversationCreate())
            question = "AWB 9123456789 ka status? my password: Hunter22!"
            with pytest.raises(AppError) as held:
                await service.ask(db, gateway, me, chat["id"], SendMessage(content=question))
            assert held.value.code == "sensitive_data" and held.value.status == 409
            assert held.value.details["blocked_kinds"] == ["password"]
            assert fake.calls == []                                        # nothing sent while held

            result = await service.ask(db, gateway, me, chat["id"],
                                       SendMessage(content=question, confirm_sensitive=True))
            again = await service.ask(db, gateway, me, chat["id"], SendMessage(content="Any other urgent issue?"))

            async with tenant_transaction(db, tenant) as conn:
                with pytest.raises(NotFound):                             # another user's chat is invisible
                    await service.conversation_detail(conn, them, chat["id"])
                detail = await service.conversation_detail(conn, me, chat["id"])
                report = await service.usage_report(conn, me, UsageQuery(group_by="conversation"), gateway.pricing)
                exported, media_type, filename = await service.export_message(
                    conn, me, result["assistant_message"]["id"], "docx")
                await conn.execute("""UPDATE app.tenant_modules SET config = '{"user_monthly_token_limit": 1000}'
                                       WHERE module_key = 'ai_chat'""")
            with pytest.raises(RateLimited):
                await service.ask(db, gateway, me, chat["id"], SendMessage(content="One more question"))
            return result, again, detail, report, exported, filename
        finally:
            await db.close()

    result, again, detail, report, exported, filename = asyncio.run(scenario())

    sent = fake.calls[0]
    assert "Hunter22!" not in sent and "[PASSWORD REMOVED]" in sent           # secret never left
    assert "9876543210" not in sent and "Rohit Seller" not in sent            # phone and sender masked
    assert "9123456789" in sent                                               # AWB kept for the model
    assert "| Delhivery Escalations | 3 |" in sent                            # exact DB counts

    answer = result["assistant_message"]
    assert "Rohit Seller" in answer["content"]                                # restored for the tenant
    assert [s["ref"] for s in answer["sources"]] == ["1", "DB"]
    assert answer["usage"]["tokens_in"] == 2000 and float(answer["usage"]["cost_usd"]) == pytest.approx(0.001305)
    assert result["user_message"]["content"].endswith("[PASSWORD REMOVED]")
    assert [w["kind"] for w in result["warnings"]] == ["password"]
    assert detail["title"].startswith("AWB 9123456789 ka status?")
    assert len(detail["messages"]) == 4 and detail["usage"]["tokens_out"] == 1000
    assert report["totals"]["calls"] == 2 and report["totals"]["tokens_total"] == 5000
    assert report["rows"][0]["label"] == detail["title"]
    assert exported[:2] == b"PK" and filename.endswith(".docx")

    with psycopg.connect(OWNER_URL) as conn:
        stored = conn.execute("SELECT string_agg(content, ' ') FROM app.chat_messages WHERE tenant_id = %s",
                              (tenant,)).fetchone()[0]
        calls = conn.execute("""SELECT user_id, conversation_id IS NOT NULL, cost_inr > 0, purpose FROM app.ai_calls
                                 WHERE tenant_id = %s ORDER BY created_at""", (tenant,)).fetchall()
        audit = conn.execute("SELECT meta FROM app.audit_log WHERE tenant_id = %s AND action = 'ai_chat.sensitive_data'",
                             (tenant,)).fetchall()
    assert "Hunter22!" not in stored
    assert calls == [(user, True, True, "ai_chat_answer")] * 2
    assert audit == [({"kinds": {"password": 1}, "confirmed": True},)]
