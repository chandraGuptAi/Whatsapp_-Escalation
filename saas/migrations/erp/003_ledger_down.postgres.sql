-- MANUAL ONLY. Stop writers and back up the private schema first.
-- Removes the AWB case ledger. Messages and reports are untouched; the ledger is rebuilt from
-- messages automatically if the service starts again with ESCALATION_LEDGER_ENABLED=true.
-- Run once per user schema: replace esc_u_<hash> below (list them with \dn esc_u_*).
BEGIN;
SET LOCAL search_path TO esc_u_REPLACE_ME;
DROP TABLE IF EXISTS ledger_events;
DROP TABLE IF EXISTS ledger_cases;
DROP TABLE IF EXISTS ledger_groups;
ALTER TABLE messages DROP COLUMN IF EXISTS author_phone;
DELETE FROM schema_version WHERE version=3;
COMMIT;
