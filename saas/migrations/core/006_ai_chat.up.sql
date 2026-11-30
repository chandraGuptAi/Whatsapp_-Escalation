-- AI chat over the WhatsApp escalation data, and a billable token ledger for every AI call.
--
-- * chat_conversations / chat_messages: one chat thread per user; sensitive values are removed or
--   masked by the service before a row is written, so these tables never hold secrets.
-- * ai_calls gains who asked (user_id), which chat it belongs to (conversation_id) and the price of
--   the call at the time it was made (cost_usd / cost_inr), so a bill never changes when prices do.
-- * A full-text index on message text for chat retrieval. On a large messages table, build it in a
--   quiet window: an index on a partitioned table is created on every partition inside this transaction.

BEGIN;
SET LOCAL search_path TO app, public;

CREATE TABLE chat_conversations (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id     uuid REFERENCES users(id) ON DELETE SET NULL,
    api_key_id  uuid REFERENCES api_keys(id) ON DELETE SET NULL,
    title       text NOT NULL DEFAULT 'New chat' CHECK (length(title) BETWEEN 1 AND 200),
    -- {"group_ids": [...], "cluster_ids": [...], "days": 7}; empty lists mean every active group.
    scope       jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id)
);
CREATE INDEX chat_conversations_owner_idx ON chat_conversations (tenant_id, user_id, updated_at DESC);

CREATE TABLE chat_messages (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id        uuid NOT NULL,
    conversation_id  uuid NOT NULL,
    role             text NOT NULL CHECK (role IN ('user', 'assistant')),
    mode             text NOT NULL DEFAULT 'answer' CHECK (mode IN ('answer', 'report')),
    content          text NOT NULL,
    sources          jsonb NOT NULL DEFAULT '[]',
    -- Sensitive-data findings for a user message: kind, severity, action. Never the value itself.
    warnings         jsonb NOT NULL DEFAULT '[]',
    meta             jsonb NOT NULL DEFAULT '{}',
    ai_call_id       uuid,
    model            text,
    tokens_in        int NOT NULL DEFAULT 0,
    tokens_out       int NOT NULL DEFAULT 0,
    cost_usd         numeric(14, 8) NOT NULL DEFAULT 0,
    cost_inr         numeric(14, 6) NOT NULL DEFAULT 0,
    feedback         smallint CHECK (feedback IN (-1, 1)),
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, id),
    FOREIGN KEY (tenant_id, conversation_id) REFERENCES chat_conversations (tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX chat_messages_conversation_idx ON chat_messages (conversation_id, created_at);

-- Billing columns. Rows written before this migration keep cost 0.
ALTER TABLE ai_calls
    ADD COLUMN user_id          uuid REFERENCES users(id) ON DELETE SET NULL,
    ADD COLUMN conversation_id  uuid,
    ADD COLUMN cost_usd         numeric(14, 8) NOT NULL DEFAULT 0,
    ADD COLUMN cost_inr         numeric(14, 6) NOT NULL DEFAULT 0,
    -- Deleting a chat keeps its billed calls.
    ADD FOREIGN KEY (tenant_id, conversation_id) REFERENCES chat_conversations (tenant_id, id)
        ON DELETE SET NULL (conversation_id);
CREATE INDEX ai_calls_user_time_idx ON ai_calls (tenant_id, user_id, created_at DESC);
CREATE INDEX ai_calls_conversation_idx ON ai_calls (conversation_id) WHERE conversation_id IS NOT NULL;

-- Chat retrieval: 'simple' keeps Hinglish words and numbers as they are (no English stemming).
CREATE INDEX messages_text_search_idx ON messages
    USING gin (to_tsvector('simple'::regconfig, body || ' ' || coalesce(media_text, '')));

CREATE TRIGGER chat_conversations_touch BEFORE UPDATE ON chat_conversations
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['chat_conversations', 'chat_messages']
    LOOP
        EXECUTE format('ALTER TABLE app.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY tenant_isolation ON app.%I
                        USING (tenant_id = app.current_tenant_id())
                        WITH CHECK (tenant_id = app.current_tenant_id())', t);
    END LOOP;
END $$;

GRANT SELECT, INSERT, UPDATE, DELETE ON chat_conversations, chat_messages TO app_user;
-- New message partitions stay closed to app_user (see 001); the index is reached through app.messages.

INSERT INTO modules (key, name, description, is_core) VALUES
    ('ai_chat', 'AI chat', 'Questions, reports and exports over WhatsApp escalation data', false);

INSERT INTO schema_migrations (version, name) VALUES (6, 'ai_chat');

COMMIT;
