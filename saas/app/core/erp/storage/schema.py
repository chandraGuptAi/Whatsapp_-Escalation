"""Private schema v1; never alters AI Box tables."""

from __future__ import annotations

DDL = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS master_report_directory (id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS whatsapp_groups (group_id TEXT PRIMARY KEY, group_name TEXT, is_active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS group_name_overrides (group_id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS group_names_learned (group_id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY AUTOINCREMENT, wa_id TEXT, group_id TEXT NOT NULL, group_name TEXT, author TEXT, author_name TEXT, body TEXT, msg_type TEXT, has_media INTEGER DEFAULT 0, timestamp BIGINT NOT NULL, created_at BIGINT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_msg_waid ON messages(wa_id) WHERE wa_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_group_ts ON messages(group_id,timestamp,id);
CREATE INDEX IF NOT EXISTS idx_group_id ON messages(group_id,id);
CREATE TABLE IF NOT EXISTS clusters (id TEXT PRIMARY KEY, name TEXT NOT NULL, is_active INTEGER DEFAULT 1, created_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS group_clusters (group_id TEXT PRIMARY KEY, cluster_id TEXT NOT NULL, group_name TEXT, updated_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS schedules (id INTEGER PRIMARY KEY AUTOINCREMENT, label TEXT, time_hhmm TEXT NOT NULL, window_mode TEXT DEFAULT 'previous-day', enabled INTEGER DEFAULT 1, created_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, group_name TEXT, report TEXT NOT NULL, message_count INTEGER, window_label TEXT, period_start BIGINT, period_end BIGINT, model TEXT, trigger TEXT, scope TEXT DEFAULT 'group', metrics_json TEXT, cluster_id TEXT, base_report_id INTEGER, max_message_id BIGINT, created_at BIGINT NOT NULL, prompt_version TEXT);
CREATE INDEX IF NOT EXISTS idx_rep_group ON reports(group_id,created_at);
CREATE INDEX IF NOT EXISTS idx_rep_scope ON reports(scope,period_start,period_end);
CREATE TABLE IF NOT EXISTS usage_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts BIGINT, scope TEXT, group_id TEXT, group_name TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, cost_inr REAL);
CREATE TABLE IF NOT EXISTS group_activity_policy (id INTEGER PRIMARY KEY, days INTEGER NOT NULL, enabled INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, lock_key TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, request_key TEXT, request TEXT NOT NULL, result TEXT, error TEXT, created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_active_job ON jobs(lock_key) WHERE status='running';
CREATE UNIQUE INDEX IF NOT EXISTS idx_request_job ON jobs(kind,request_key) WHERE request_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS report_presets (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id TEXT NOT NULL, name TEXT NOT NULL, config TEXT NOT NULL, created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS api_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, key_hash TEXT UNIQUE NOT NULL, created_at BIGINT, last_used_at BIGINT, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS legacy_records (table_name TEXT NOT NULL, record_id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(table_name,record_id));
CREATE TABLE IF NOT EXISTS legacy_imports (kind TEXT NOT NULL, legacy_id TEXT NOT NULL, target_id BIGINT NOT NULL, PRIMARY KEY(kind,legacy_id));
CREATE TABLE IF NOT EXISTS analysis_cache (cache_key TEXT PRIMARY KEY, group_id TEXT NOT NULL, message_hash TEXT NOT NULL, config_hash TEXT NOT NULL, payload TEXT NOT NULL, report_id BIGINT, created_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_analysis_cache_group ON analysis_cache(group_id);
CREATE TABLE IF NOT EXISTS analysis_observations (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL, ts BIGINT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS report_groups (master_report_id BIGINT NOT NULL, group_id TEXT NOT NULL, group_report_id BIGINT NOT NULL, PRIMARY KEY(master_report_id,group_id));
CREATE TABLE IF NOT EXISTS analysis_units (unit_key TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS analysis_ai_calls (call_key TEXT PRIMARY KEY, status TEXT NOT NULL, response TEXT, usage_json TEXT, created_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_conversations (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, scope TEXT NOT NULL, created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id BIGINT NOT NULL, role TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL, content TEXT NOT NULL, sources TEXT NOT NULL, warnings TEXT NOT NULL, meta TEXT NOT NULL, error TEXT, model TEXT, input_tokens BIGINT NOT NULL DEFAULT 0, output_tokens BIGINT NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0, cost_inr REAL NOT NULL DEFAULT 0, feedback INTEGER, created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_chat_messages_conversation ON chat_messages(conversation_id,id);
"""

# Additive, nullable columns for databases created before they existed (never drops or rewrites data).
ADDED_COLUMNS = [("messages", "quoted_wa_id", "TEXT"), ("reports", "prompt_version", "TEXT"), ("usage_log", "reasoning_tokens", "BIGINT"),
                 ("usage_log", "latency_ms", "REAL"), ("usage_log", "retry_count", "INTEGER"),
                 ("reports", "message_hash", "TEXT"),
                 ("messages", "author_phone", "TEXT"), ("reports", "scope_group_ids", "TEXT")]

# AWB case ledger, PostgreSQL only. Built from messages by the background ledger worker, so a master
# or quick report reads ready-made case rows instead of re-analysing every group's raw messages.
POSTGRES_DDL = """
CREATE TABLE IF NOT EXISTS ledger_groups (
    group_id TEXT PRIMARY KEY,
    latest_message_id BIGINT NOT NULL DEFAULT 0,
    latest_at BIGINT NOT NULL DEFAULT 0,
    pending_count INTEGER NOT NULL DEFAULT 0,
    processed_message_id BIGINT NOT NULL DEFAULT 0,
    dirty BOOLEAN NOT NULL DEFAULT FALSE,
    dirty_seq BIGINT NOT NULL DEFAULT 0,
    extractor_version TEXT,
    processed_at BIGINT,
    case_count INTEGER,
    duration_ms REAL,
    error TEXT,
    error_at BIGINT
);
CREATE TABLE IF NOT EXISTS ledger_cases (
    id BIGSERIAL PRIMARY KEY,
    group_id TEXT NOT NULL,
    case_key TEXT NOT NULL,
    awb TEXT NOT NULL,
    seller_key TEXT,
    seller_label TEXT,
    identity_status TEXT NOT NULL,
    raise_count INTEGER NOT NULL DEFAULT 1,
    mile TEXT,
    category TEXT,
    order_status TEXT,
    order_status_source TEXT,
    priority TEXT,
    staff_response TEXT,
    raised_at BIGINT NOT NULL,
    last_raised_at BIGINT NOT NULL,
    response_at BIGINT,
    response_message_id BIGINT,
    resolution_at BIGINT,
    resolution_message_id BIGINT,
    status TEXT NOT NULL CHECK (status IN ('open', 'responded', 'resolved')),
    source_message_ids BIGINT[] NOT NULL,
    extractor_version TEXT NOT NULL,
    updated_at BIGINT NOT NULL,
    UNIQUE (group_id, case_key, raised_at)
);
CREATE INDEX IF NOT EXISTS idx_ledger_cases_group_raised ON ledger_cases(group_id, raised_at);
CREATE INDEX IF NOT EXISTS idx_ledger_cases_raised ON ledger_cases(raised_at);
CREATE INDEX IF NOT EXISTS idx_ledger_cases_awb ON ledger_cases(awb);
CREATE TABLE IF NOT EXISTS ledger_events (
    case_id BIGINT NOT NULL REFERENCES ledger_cases(id) ON DELETE CASCADE,
    group_id TEXT NOT NULL,
    message_id BIGINT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('raise', 'response', 'resolution')),
    ts BIGINT NOT NULL,
    PRIMARY KEY (case_id, message_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_ledger_events_group_ts ON ledger_events(group_id, ts);
CREATE INDEX IF NOT EXISTS idx_ledger_events_ts ON ledger_events(ts);
CREATE TABLE IF NOT EXISTS message_facts (
    message_id BIGINT PRIMARY KEY,
    group_id TEXT NOT NULL,
    ts BIGINT NOT NULL,
    version TEXT NOT NULL,
    kind TEXT NOT NULL,
    ack BOOLEAN NOT NULL DEFAULT FALSE,
    awb_count INTEGER NOT NULL DEFAULT 0,
    voice TEXT,
    intent TEXT,
    category TEXT,
    subcategory TEXT,
    mile TEXT,
    priority TEXT,
    source TEXT NOT NULL,
    ai_status TEXT NOT NULL CHECK (ai_status IN ('pending', 'done', 'skipped', 'failed')),
    ai_attempts INTEGER NOT NULL DEFAULT 0,
    ai_next_at BIGINT,
    updated_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_message_facts_group_ts ON message_facts(group_id, ts);
CREATE INDEX IF NOT EXISTS idx_message_facts_ai ON message_facts(ai_status, message_id) WHERE ai_status = 'pending';
CREATE TABLE IF NOT EXISTS message_awbs (
    message_id BIGINT NOT NULL REFERENCES message_facts(message_id) ON DELETE CASCADE,
    group_id TEXT NOT NULL,
    ts BIGINT NOT NULL,
    awb TEXT NOT NULL,
    status TEXT,
    line TEXT,
    confidence TEXT,
    PRIMARY KEY (message_id, awb)
);
CREATE INDEX IF NOT EXISTS idx_message_awbs_awb ON message_awbs(awb);
CREATE INDEX IF NOT EXISTS idx_message_awbs_group_ts ON message_awbs(group_id, ts);
ALTER TABLE ledger_cases ADD COLUMN IF NOT EXISTS resolution_source TEXT;
CREATE TABLE IF NOT EXISTS people (
    author TEXT PRIMARY KEY,
    name TEXT,
    phone TEXT,
    status TEXT NOT NULL CHECK (status IN ('seller', 'employee', 'mismatch', 'unknown')),
    verified_role TEXT,
    inferred_role TEXT,
    effective_role TEXT,
    person_id TEXT,
    sign TEXT NOT NULL,
    label TEXT NOT NULL,
    messages INTEGER NOT NULL DEFAULT 0,
    staff_votes INTEGER NOT NULL DEFAULT 0,
    seller_votes INTEGER NOT NULL DEFAULT 0,
    version TEXT NOT NULL,
    updated_at BIGINT NOT NULL
)
"""
