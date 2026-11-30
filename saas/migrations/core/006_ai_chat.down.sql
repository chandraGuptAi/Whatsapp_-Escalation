-- MANUAL ONLY. Deletes every chat and the per-call user and cost columns of ai_calls.
BEGIN;
SET LOCAL search_path TO app, public;
DROP INDEX IF EXISTS messages_text_search_idx;
DROP INDEX IF EXISTS ai_calls_conversation_idx;
DROP INDEX IF EXISTS ai_calls_user_time_idx;
ALTER TABLE ai_calls
    DROP COLUMN cost_inr, DROP COLUMN cost_usd, DROP COLUMN conversation_id, DROP COLUMN user_id;
DROP TABLE chat_messages;
DROP TABLE chat_conversations;
DELETE FROM tenant_modules WHERE module_key = 'ai_chat';
DELETE FROM modules WHERE key = 'ai_chat';
DELETE FROM schema_migrations WHERE version = 6;
COMMIT;
