"""Module settings; imports never connect or change AI Box settings."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from app.core.events.manual_access import access_dir, config_value


# Preserve the original repository-level data directory after relocating this module.
# Containers and explicit environment settings continue to select their own data paths.
DATA_DIR = Path(__file__).resolve().parents[4] / "data"

def env(name: str, default: str = "") -> str:
    return os.getenv(name, "").strip() or default


@dataclass(frozen=True)
class Settings:
    owner_user_id: str = ""
    db_schema: str = "escalation_analyst"
    events_scope: str = ""
    legacy_owner_id: str = field(default_factory=lambda: env("ESCALATION_LEGACY_OWNER_ID"))
    # ERP user IDs allowed to call the admin endpoints (comma-separated). Empty = nobody.
    admin_user_ids: frozenset = field(default_factory=lambda: frozenset(
        part.strip() for part in env("ESCALATION_ADMIN_USER_IDS").split(",") if part.strip()))
    identity_mode: str = field(default_factory=lambda: env("ESCALATION_IDENTITY_MODE", "header"))
    # Every private user workspace belongs to this deployment tenant.
    events_redis_url: str = field(default_factory=lambda: env("ESCALATION_EVENTS_REDIS_URL", env("REDIS_URL", config_value('redis_url'))), repr=False)
    events_tenant_id: str = field(default_factory=lambda: env("ESCALATION_TENANT_ID", config_value('tenant_id')))
    events_public_key: str = field(default_factory=lambda: env("ESCALATION_EVENTS_PUBLIC_KEY", config_value('public_key')).replace("\\n", "\n"), repr=False)
    events_issuer: str = field(default_factory=lambda: env("ESCALATION_EVENTS_ISSUER", config_value('issuer')))
    events_audience: str = field(default_factory=lambda: env("ESCALATION_EVENTS_AUDIENCE", "whatsapp-escalation"))
    events_access_dir: str = field(default_factory=lambda: str(access_dir()))
    events_manual_enabled: bool = field(default_factory=lambda: bool(config_value('manual_enabled', False)))
    # TEMPORARY: issue live-update access without a one-time code, trusting the ERP X-User-Id header
    # exactly as the REST API does in header identity mode. Revoked grants stay revoked.
    events_auto_grant: bool = field(default_factory=lambda: env(
        "ESCALATION_EVENTS_AUTO_GRANT", str(config_value('auto_grant', False))).lower() == "true")
    engine_mode: str = field(default_factory=lambda: env("ESCALATION_ENGINE_MODE", "legacy"))
    hybrid_enabled: bool = field(default_factory=lambda: env("ESCALATION_HYBRID_ENABLED", "false").lower() == "true")
    hybrid_incremental_enabled: bool = field(default_factory=lambda: env("ESCALATION_INCREMENTAL_ENABLED", "false").lower() == "true")
    ai_routing_enabled: bool = field(default_factory=lambda: env("ESCALATION_AI_ROUTING_ENABLED", "false").lower() == "true")
    hybrid_light_reasoning: str = field(default_factory=lambda: env("ESCALATION_LIGHT_REASONING", ""))
    hybrid_deep_reasoning: str = field(default_factory=lambda: env("ESCALATION_COMPLEX_REASONING", ""))
    hybrid_max_tokens: int = field(default_factory=lambda: max(256, int(env("ESCALATION_HYBRID_MAX_TOKENS", "8192"))))
    hybrid_deep_awbs: int = field(default_factory=lambda: max(2, int(env("ESCALATION_DEEP_AWB_THRESHOLD", "4"))))
    ai_min_interval: float = field(default_factory=lambda: max(0, float(env("ESCALATION_AI_MIN_INTERVAL_SECONDS", "0"))))
    shadow_enabled: bool = field(default_factory=lambda: env("ESCALATION_SHADOW_ENABLED", "false").lower() == "true")

    def __post_init__(self):
        if self.identity_mode not in {"header", "signed"}:
            raise ValueError("ESCALATION_IDENTITY_MODE must be header or signed")
        if self.master_group_reasoning not in {"", "low", "high", "max"}:
            raise ValueError("MASTER_GROUP_REASONING must be blank, low, high or max")
        if self.engine_mode not in {"legacy", "shadow", "hybrid"}:
            raise ValueError("ESCALATION_ENGINE_MODE must be legacy, shadow or hybrid")
        if self.engine_mode == "hybrid" and not self.hybrid_enabled:
            raise ValueError("Hybrid mode requires ESCALATION_HYBRID_ENABLED=true")
    whatsapp_autostart: bool = field(default_factory=lambda: env("WHATSAPP_AUTOSTART", "false").lower() == "true")
    whatsapp_session_path: str = field(default_factory=lambda: env("WHATSAPP_SESSION_PATH", str(DATA_DIR / "whatsapp-session.sqlite3")))
    whatsapp_history_limit: int = field(default_factory=lambda: int(env("WHATSAPP_HISTORY_LIMIT", "50")))
    database_url: str = field(default_factory=lambda: env("ESCALATION_DATABASE_URL", ""))
    sqlite_path: str = field(
        default_factory=lambda: env(
            "ESCALATION_SQLITE_PATH", str(DATA_DIR / "escalation.sqlite3")
        )
    )
    ingest_secret: str = field(default_factory=lambda: env("ESCALATION_INGEST_SECRET", ""), repr=False)
    api_key: str = field(
        default_factory=lambda: env(
            "ESCALATION_DEEPSEEK_API_KEY", env("DEEPSEEK_API_KEY", env("Ai_box_key", ""))
        ),
        repr=False,
    )
    model: str = field(default_factory=lambda: env("ESCALATION_DEEPSEEK_MODEL", "deepseek-v4-pro"))
    base_url: str = field(
        default_factory=lambda: env("ESCALATION_DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    )
    max_tokens: int = field(default_factory=lambda: int(env("ESCALATION_DEEPSEEK_MAX_TOKENS", "80000")))
    reasoning: str = field(default_factory=lambda: env("ESCALATION_DEEPSEEK_REASONING", "max"))
    recipient: str = field(default_factory=lambda: env("RECIPIENT_NUMBER", ""))
    gemini_key: str = field(default_factory=lambda: env("GEMINI_API_KEY", ""), repr=False)
    gemini_model: str = field(default_factory=lambda: env("GEMINI_MEDIA_MODEL", "gemini-3.1-flash-lite"))
    concurrency: int = 4
    # Master runs: groups analysed at once, provider calls in flight (all escalation callers) and retries.
    master_concurrency: int = field(default_factory=lambda: max(1, int(env("MASTER_ANALYSIS_CONCURRENCY", "4"))))
    ai_max_concurrency: int = field(default_factory=lambda: max(1, int(env("MASTER_AI_MAX_CONCURRENCY", "4"))))
    # Blank inherits the normal provider effort. Only master group calls use this override.
    master_group_reasoning: str = field(default_factory=lambda: env("MASTER_GROUP_REASONING", ""))
    ai_max_retries: int = field(default_factory=lambda: max(0, int(env("MASTER_AI_MAX_RETRIES", "2"))))
    ai_retry_backoff: float = field(default_factory=lambda: float(env("MASTER_AI_RETRY_BACKOFF_SECONDS", "2")))
    ai_timeout: float = field(default_factory=lambda: float(env("ESCALATION_AI_TIMEOUT_SECONDS", "1500")))
    progress_poll_hint: float = field(default_factory=lambda: float(env("MASTER_PROGRESS_POLL_INTERVAL_HINT", "2")))
    incremental_enabled: bool = field(
        default_factory=lambda: env("MASTER_ANALYSIS_INCREMENTAL_ENABLED", "true").lower() == "true"
    )
    strict_validation: bool = field(
        default_factory=lambda: env("MASTER_ANALYSIS_STRICT_VALIDATION", "true").lower() == "true"
    )
    master_prompt_max_chars: int = field(default_factory=lambda: int(env("MASTER_PROMPT_MAX_CHARS", "600000")))
    master_compact_input: bool = field(default_factory=lambda: env("MASTER_COMPACT_INPUT", "true").lower() == "true")
    # A running job whose heartbeat (every 10s) is older than this belongs to a dead worker.
    job_stale_seconds: int = field(default_factory=lambda: max(60, int(env("ESCALATION_JOB_STALE_SECONDS", "300"))))
    retention_days: int = field(default_factory=lambda: int(env("ESCALATION_RETENTION_DAYS", "30")))
    # AWB case ledger (PostgreSQL only): rebuilt per group in the background once the group is quiet.
    # "ledger": master reports read the AWB ledger and make one AI call; "legacy": one AI call per group.
    master_engine: str = field(default_factory=lambda: env("MASTER_ENGINE", "ledger"))
    master_ledger_case_limit: int = field(default_factory=lambda: max(20, int(env("MASTER_LEDGER_CASE_LIMIT", "150"))))
    ledger_enabled: bool = field(default_factory=lambda: env("ESCALATION_LEDGER_ENABLED", "true").lower() == "true")
    ledger_quiet_seconds: int = field(default_factory=lambda: max(0, int(env("ESCALATION_LEDGER_QUIET_SECONDS", "120"))))
    ledger_max_pending: int = field(default_factory=lambda: max(1, int(env("ESCALATION_LEDGER_MAX_PENDING", "50"))))
    ledger_poll_seconds: float = field(default_factory=lambda: max(1.0, float(env("ESCALATION_LEDGER_POLL_SECONDS", "15"))))
    ledger_batch_groups: int = field(default_factory=lambda: max(1, int(env("ESCALATION_LEDGER_BATCH_GROUPS", "25"))))
    # Per-message facts (PostgreSQL only): rules for every message, a cheap AI model for the labels.
    facts_ai_enabled: bool = field(default_factory=lambda: env("ESCALATION_FACTS_AI_ENABLED", "true").lower() == "true")
    facts_ai_model: str = field(default_factory=lambda: env("ESCALATION_FACTS_AI_MODEL", env("GEMINI_MEDIA_MODEL", "gemini-3.1-flash-lite")))
    # USD per 1M tokens for the facts model (Gemini 3.1 Flash-Lite list price); override via env if it changes.
    facts_ai_price_input: float = field(default_factory=lambda: float(env("ESCALATION_FACTS_AI_PRICE_INPUT", "0.25")))
    facts_ai_price_output: float = field(default_factory=lambda: float(env("ESCALATION_FACTS_AI_PRICE_OUTPUT", "1.50")))
    facts_ai_batch: int = field(default_factory=lambda: min(100, max(1, int(env("ESCALATION_FACTS_AI_BATCH", "40")))))
    facts_ai_concurrency: int = field(default_factory=lambda: max(1, int(env("ESCALATION_FACTS_AI_CONCURRENCY", "4"))))
    scheduler_enabled: bool = field(
        default_factory=lambda: env("ESCALATION_SCHEDULER_ENABLED", "false").lower() == "true"
    )
    # AI chat is a full assistant: answers and reports think ("high") and get a large output allowance.
    # Reasoning tokens count toward max_tokens, so keep it large; lower these env values to cut cost.
    chat_reasoning: str = field(default_factory=lambda: env("ESCALATION_CHAT_REASONING", "high"))
    chat_report_reasoning: str = field(default_factory=lambda: env("ESCALATION_CHAT_REPORT_REASONING", "high"))
    chat_max_tokens: int = field(default_factory=lambda: int(env("ESCALATION_CHAT_MAX_TOKENS", "32000")))
    chat_report_max_tokens: int = field(default_factory=lambda: int(env("ESCALATION_CHAT_REPORT_MAX_TOKENS", "64000")))
    chat_monthly_token_limit: int = field(default_factory=lambda: int(env("ESCALATION_CHAT_MONTHLY_TOKEN_LIMIT", "0")))
    # Live weather in AI chat (Open-Meteo). The key is optional (paid customer API); blank uses the free API.
    chat_weather_enabled: bool = field(default_factory=lambda: env("ESCALATION_CHAT_WEATHER", "true").lower() == "true")
    open_meteo_api_key: str = field(default_factory=lambda: env("OPEN_METEO_API_KEY", ""))
    chat_weather_default_place: str = field(default_factory=lambda: env("ESCALATION_CHAT_WEATHER_PLACE", "New Delhi"))
    # Live news (NewsAPI.ai, Google News RSS fallback), Google search and Google Trends (SerpApi) in AI chat.
    chat_web_enabled: bool = field(default_factory=lambda: env("ESCALATION_CHAT_WEB", "true").lower() == "true")
    newsapi_key: str = field(default_factory=lambda: env("NEWSAPI_AI_KEY", ""))
    serpapi_key: str = field(default_factory=lambda: env("SERPAPI_API_KEY", ""))
    # Gemini + Google Search grounding is tried first for news / search / trends questions (needs GEMINI_API_KEY);
    # NewsAPI / SerpApi / Google News are the fallback.
    chat_gemini_search: bool = field(default_factory=lambda: env("ESCALATION_CHAT_GEMINI_SEARCH", "true").lower() == "true")
    # Gemini search price per 1M tokens (USD) for the usage log; defaults = gemini-3.1-flash-lite list price.
    # Thinking tokens are billed as output. The Google Search grounding fee itself is not included.
    chat_gemini_price_input: float = field(default_factory=lambda: float(env("ESCALATION_CHAT_GEMINI_PRICE_INPUT", "0.25")))
    chat_gemini_price_output: float = field(default_factory=lambda: float(env("ESCALATION_CHAT_GEMINI_PRICE_OUTPUT", "1.50")))
    # Questions answered from live data only (no WhatsApp context): a small, quick AI call.
    chat_live_reasoning: str = field(default_factory=lambda: env("ESCALATION_CHAT_LIVE_REASONING", "low"))
    chat_live_max_tokens: int = field(default_factory=lambda: int(env("ESCALATION_CHAT_LIVE_MAX_TOKENS", "8000")))
    price_input: float = 0.435
    price_output: float = 0.87
    usd_inr: float = 94
    # Usage & Costs page filter: only models whose name starts with this ("" = all models).
    usage_model_prefix: str = field(default_factory=lambda: env("ESCALATION_USAGE_MODEL_PREFIX", "deepseek"))
