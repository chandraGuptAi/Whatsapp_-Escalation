# WhatsApp Escalation (SaaS)

Multi-tenant rebuild of the escalation service. Database: `whatsapp_escalation`, schema `app`.

## Existing ERP deployment

All application source now lives in this directory. The original ERP endpoints, request bodies,
responses, job cancellation, saved reports, exports, scheduler, and native WhatsApp lifecycle
are preserved under `/api/escalation/...`.

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev,whatsapp]"
# For a new ERP installation only; existing repository .env is also supported:
Copy-Item .env.erp.example .env
.venv\Scripts\python -m app.serve 8201
```

The ERP service factory is `app.main:build_app`. It keeps the existing
`ESCALATION_SERVICE_TOKEN`, `X-User-Id`, and optional ingestion-secret checks. Run one API worker:
it owns the ERP scheduler and WhatsApp child process. Root `compose.yaml` and
`compose.server.yaml` build `deploy/erp.Dockerfile` from this directory.

The tenant platform uses `app.main:create_app` and `/v1/...`, with its own bearer authentication,
database configuration and separate workers. Start it locally using `python -m app.serve --saas 8000`.
The two factories share engines and helpers, but **the ERP compatibility store remains in the
existing `escalation_analyst` schema**. Moving files does not convert existing data to tenant tables.
Do not expose the ERP compatibility service as a multi-tenant API or run both ingestion systems
against the same WhatsApp account.

Source ownership:

- `app/modules/*/erp_*.py`: existing ERP routes, grouped by feature.
- `app/erp/`: composition and private-service authentication boundary.
- `app/core/erp/`: existing storage, runtime, configuration, scheduler and WhatsApp lifecycle.
- `app/core/analysis/`: shared report analysis, metrics, evidence and authoritative directory validation.
- `app/core/ai/`: AI providers, including ERP report/media adapters.
- `app/modules/performance/engine/` and `app/shared/logistics/`: canonical deterministic engines.
- `app/shared/exports/`: document, spreadsheet and PDF exports.
- `tests/erp/`: original regression suite and the original ERP route snapshot.
- `scripts/`, `integration/`, `migrations/erp/`: relocated tools, host gateway and ERP schema migrations.

For the ERP operational details see [ERP deployment](docs/ERP_DEPLOYMENT.md).
For Redis-backed realtime updates, ticket authentication, rollout and tests see [SSE setup](docs/SSE.md).

## Layout

```text
app/
  main.py              API process (stateless, scale horizontally)
  core/                platform; modules depend on it, never the reverse
    auth/              JWT + refresh tokens, API keys, scopes, tenant-scoped connection
    db/                pool + tenant_transaction (sets app.tenant_id -> RLS)
    ai/                the ONLY path to DeepSeek/Gemini: mask -> budget -> cache -> call -> audit
    queue/             Postgres job queue (SKIP LOCKED), idempotent enqueue
    reports/           shared report pipeline, runs, presets/schedules, report read API
    jobs/              job status, cancel, live progress (SSE)
    modules/           Module contract + registry (discover / mount / job handlers)
    cache/ security/ events/ observability/ tenancy/
  modules/<key>/       one folder per feature: __init__ (MODULE), api, schemas, service, jobs, tests
  shared/              pure helpers (IST, hashing, exports)
workers/               report_worker, scheduler, ingest_worker (each scales on its own)
migrations/core/       platform schema (001, 002); migrations/modules/<key>/ for module tables
deploy/                Dockerfile + compose.yaml
tests/                 contract tests + tenant isolation tests (real PostgreSQL)
```

## Rules

- Tenant platform routes get a database connection only through `tenant_conn`. ERP compatibility
  routes use the existing private single-deployment store in `core/erp`; they do not query tenant tables.
- A module never imports another module. Shared needs go into `app/core`.
- Only `app/core/ai` calls an AI provider. Bump a module's `PROMPT_VERSION` whenever its prompt changes.
- Add a module: create `app/modules/<key>/` with `MODULE = Module(key="<key>", ...)` and insert a row into
  `app.modules`. Remove one: delete the folder, or list it in `DISABLED_MODULES`.

## Sign-in from a customer ERP (module-only tokens)

The ERP keeps its own login. When the user opens WhatsApp Escalation, the frontend sends the ERP
token once; the module confirms it by calling the ERP's own "current user" API and returns a
module token that works only here (`aud = whatsapp-escalation`). Nothing from the browser's
localStorage (role, mobile, user id) is trusted, and the ERP token is never stored.

```text
POST /v1/auth/exchange/<provider-slug>   {"erp_token": "<ERP bearer token>"}  -> access + refresh token
POST /v1/auth/refresh                    {"refresh_token": "..."}             -> new pair (old one revoked)
POST /v1/auth/logout                     {"refresh_token": "..."}
```

Register each customer's ERP once (as the admin role), pointing `verify_url` at an ERP API that
returns the signed-in user for a Bearer token, and `config` at the fields in its reply:

```sql
INSERT INTO app.tenants (slug, name) VALUES ('bigship', 'Bigship') RETURNING id;
INSERT INTO app.identity_providers (tenant_id, slug, name, verify_url, config) VALUES (
  '<tenant id>', 'bigship-erp', 'Bigship ERP', 'https://<erp host>/<current-user API>',
  '{"user_id_path": "data.login_user_id", "name_path": "data.user_name", "phone_path": "data.MobileNo",
    "role_path": "data.role", "active_path": "data.is_active_user", "active_value": "1",
    "role_map": {"Super Admin": "owner"}}');
INSERT INTO app.tenant_modules (tenant_id, module_key)
  SELECT '<tenant id>', key FROM app.modules WHERE NOT is_core;
```

### ERP-signed tokens (ERP in front of the module) — the target setup for Bigship

The ERP checks its own login, then calls this service on the user's behalf with
`Authorization: Bearer <JWT signed by the ERP>` on every request. The service verifies it locally
with the ERP's public key (RS256): issuer, `aud = whatsapp-escalation`, expiry, lifetime <= 300 s.

Claims: `iss`, `aud`, `sub` (login_user_id), `name`, `mobile`, `role` (optional), `iat`, `exp`.

Until the ERP delivers its key, a static stand-in signs test tokens (development only):

```bash
python -m scripts.dev_erp keys        # .dev-erp/ key pair (git-ignored) + setup SQL to run once
python -m scripts.dev_erp token --sub 1 --name "ANKIT JAIN" --mobile 8800674795 --role "Super Admin"
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8000/v1/me
```

When the ERP delivers: replace `config.public_key` (and `config.issuer` if different) on the
`bigship-erp-jwt` provider row. No code change.

### Simple mode (ERP without a current-user API) — fallback

The ERP call only proves the token belongs to a signed-in ERP user; the user details come from the
ERP's stored login data. Roles are never taken from that data. Known gap: a signed-in ERP user can
claim another user's id; remove `trust_request_identity` once the ERP offers a current-user API.

```sql
INSERT INTO app.identity_providers (tenant_id, slug, name, verify_url, config) VALUES (
  '<tenant id>', 'bigship-erp', 'Bigship ERP', 'https://cmsbstapi.bigship.in/api/escalation-category/list',
  '{"trust_request_identity": true, "user_id_path": "login_user_id", "name_path": "user_name",
    "phone_path": "MobileNo", "active_path": "is_active_user", "active_value": "1"}');
-- after the first sign-in, make the first owner (later done from the module's settings):
UPDATE app.tenant_users SET role = 'owner'
 WHERE user_id = (SELECT id FROM app.users WHERE external_id = '1');
```

Frontend, when the module opens:

```js
const res = await fetch("/v1/auth/exchange/bigship-erp", {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ erp_token: localStorage.getItem("token"),
                         user: JSON.parse(localStorage.getItem("userId")) }),
});
const { access_token, refresh_token } = await res.json();
// every module API:
fetch("/v1/groups", { headers: { Authorization: `Bearer ${access_token}` } });
```

## Database setup (once, as an admin role)

```bash
createdb -U postgres whatsapp_escalation
psql -U postgres -d whatsapp_escalation -v ON_ERROR_STOP=1 -f migrations/core/001_core_schema.up.sql
psql -U postgres -d whatsapp_escalation -v ON_ERROR_STOP=1 -f migrations/core/002_worker_functions.up.sql
psql -U postgres -d whatsapp_escalation -v ON_ERROR_STOP=1 -f migrations/core/003_erp_identity.up.sql
psql -U postgres -d whatsapp_escalation -v ON_ERROR_STOP=1 -f migrations/core/004_erp_signed_tokens.up.sql
psql -U postgres -d whatsapp_escalation -v ON_ERROR_STOP=1 -f migrations/core/005_wa_session_runtime.up.sql
psql -U postgres -d whatsapp_escalation -v ON_ERROR_STOP=1 -f migrations/core/006_ai_chat.up.sql
psql -U postgres -d whatsapp_escalation -c "ALTER ROLE app_user LOGIN PASSWORD '<strong password>'"
```

006 builds a full-text index on `app.messages`; on a large table run it in a quiet window.
The AI gateway writes the new `ai_calls` columns, so apply 006 before deploying this code.

Monthly (or on deploy): `SELECT app.ensure_message_partitions(now()::date, 3);` as the admin role.

## Run

```bash
pip install -e ".[dev]"   # or install the dependencies listed in pyproject.toml
cp .env.example .env      # fill DATABASE_URL (app_user), JWT_SECRET, API_KEY_PEPPER, DATA_ENCRYPTION_KEY
python -m app.serve --saas 8000   # tenant platform; omit --saas for existing ERP endpoints
python -m workers.report_worker
python -m workers.scheduler
```

Windows note: psycopg's async driver needs the selector event loop. `app.serve`, the workers and
the tests set it via `use_selector_loop_on_windows()`. Plain `uvicorn ...` in one process on
Windows uses the Proactor loop and fails to connect; Linux containers are unaffected.

## Tests

```bash
python -m pytest -q
# tenant isolation against a disposable migrated database:
SAAS_TEST_OWNER_URL=postgresql://postgres:...@127.0.0.1/whatsapp_escalation_test \
SAAS_TEST_APP_URL=postgresql://app_user:...@127.0.0.1/whatsapp_escalation_test python -m pytest -q tests/isolation
```

## WhatsApp ingest

`workers/ingest_worker.py` keeps each tenant's WhatsApp number connected (one `SessionRunner` per
session, `app/modules/groups/whatsapp/`) and stores group messages. One owner per session is
guaranteed by a PostgreSQL advisory lock. WhatsApp login keys live in neonize's own store:

```text
WA_STORE_DATABASE=postgres://wa_store_user:...@127.0.0.1:5433/whatsapp_sessions   # production
WA_STORE_DATABASE=data/wa-store.sqlite3                                           # local default
```

Keep that store separate from `whatsapp_escalation` and restrict who can read it: it holds the
keys of every connected number.

API (scope `whatsapp:manage`, owners/admins): `POST /v1/groups/sessions` adds a number,
`GET /v1/groups/sessions/{id}` shows status and the QR while pairing, `POST .../reconnect`
restarts it. The worker notices changes within 5 seconds.

## AI chat in the ERP workspace (`/api/escalation/ai-chat`)

The ERP admin panel reaches this through the AI Box API gateway (`/api/escalation/*` →
`ESCALATION_SERVICE_URL`), so the chat reads each ERP user's own groups and messages
(`app/modules/ai_chat/erp_api.py`, `erp_service.py`, storage `app/core/erp/storage/chat.py`).
Same detector, prompts and Excel/PDF/Word exports as `/v1`, with these differences:

- `POST /ai-chat/conversations/{id}/messages` → `202` with a pending answer; poll
  `GET /ai-chat/messages/{id}` until `status` is `complete` or `error` (answers can take minutes).
- Masking is in memory per request (phones, emails, sender names → tokens, restored in the answer).
- Every call is a `usage_log` row with `scope = 'ai_chat'`, so it appears on the Usage & Costs page;
  `GET /ai-chat/usage` gives today / month / total. Deleting a chat keeps those rows.
- Cost controls. Reasoning ("thinking") tokens are billed as output at twice the input price:
  `ESCALATION_CHAT_REASONING` (default `high`), `ESCALATION_CHAT_REPORT_REASONING` (`high`),
  `ESCALATION_CHAT_MAX_TOKENS` (`32000`), `ESCALATION_CHAT_REPORT_MAX_TOKENS` (`64000`),
  `ESCALATION_CHAT_MONTHLY_TOKEN_LIMIT` per user (`0` = no limit → `429` when reached).
- Code before AI (`direct.py`): day counts ("26 nov ko kitne message") are answered by SQL with no AI
  call; reports get their "Groups overview" and "Messages per day" tables from the database, so the AI
  writes only the summary, open issues, observations and actions. A question containing "report"
  uses the report layout; download buttons appear only for reports or a named format (pdf/excel/word).

Other routes: `GET /ai-chat/suggestions`, `POST /ai-chat/check`, `GET|POST /ai-chat/conversations`,
`GET|PATCH|DELETE /ai-chat/conversations/{id}`, `POST /ai-chat/messages/{id}/feedback`,
`GET /ai-chat/messages/{id}/download?format=xlsx|pdf|docx`. JSON keys are camelCase like the other ERP routes.

## AI chat (`/v1/ai_chat`)

Questions and reports over the tenant's WhatsApp escalation data. Enable per tenant:
`INSERT INTO app.tenant_modules (tenant_id, module_key) VALUES ('<tenant id>', 'ai_chat');`

How an answer is built (`app/modules/ai_chat/`): the question is scanned for sensitive data
(`sensitive.py`), then `retrieval.py` reads exact per-group counts by SQL, evidence messages (AWBs
named in the question, full-text matches, latest messages per group) and recent saved reports, and
one call goes through the AI gateway (names, phones and emails masked; AWBs kept). The answer cites
evidence as `[n]` and reports as `[R1]`; only cited items come back as `sources`, plus the database.

| Method | Path | Notes |
|---|---|---|
| GET | `/suggestions` | Prompt chips |
| POST | `/check` | `{content}` → findings while the user types; nothing saved |
| GET/POST | `/conversations` | List (`q`, `limit`, `before`) with token totals / create `{title?, scope}` |
| GET/PATCH/DELETE | `/conversations/{id}` | Messages with sources, warnings and usage / rename or rescope |
| POST | `/conversations/{id}/messages` | `{content, mode: answer\|report, confirm_sensitive?, scope?}` |
| POST | `/messages/{id}/feedback` | `{rating: 1\|-1\|0}` |
| GET | `/messages/{id}/export?format=xlsx\|pdf\|docx` | Answer + its sources as a download |
| GET | `/usage` | `start`, `end` (IST dates), `scope=me\|tenant`, `group_by=day\|month\|user\|purpose\|model\|conversation` |
| GET | `/usage/calls` | Every billed call, newest first |

`scope` is `{"group_ids": [], "cluster_ids": [], "days": 7}`; empty lists mean every active group.
Reading needs `reports:read`, asking `reports:write`, `scope=tenant` usage `billing:read` (owner/admin).

**Sensitive data.** Secrets (API keys, passwords, OTPs, CVV, tokens, private keys) are removed and
never saved or sent. Aadhaar, PAN, card, bank account and UPI ids are masked. Either one returns
`409 sensitive_data` with `findings` (kind, severity, masked preview, position; never the value);
resend with `confirm_sensitive: true` to send the cleaned text. Phones and emails are allowed and
masked by the gateway; they come back as low-severity `warnings`. Each detection writes an
`audit_log` row (`ai_chat.sensitive_data`) with the kinds only.

**Billing.** Every AI call of every module is one `app.ai_calls` row with tokens, the price at that
moment (`cost_usd`, `cost_inr` from `AI_PRICE_*` and `USD_INR`), `user_id` and `conversation_id`.
Cache hits cost 0. Deleting a chat keeps its billed calls. Optional monthly limits (tokens in + out,
IST month) in `app.tenant_modules.config` for `ai_chat`:
`{"monthly_token_limit": 2000000, "user_monthly_token_limit": 200000}` → `429 token_budget_exceeded`.
Gemini media extraction rows record tokens but cost 0 until a Gemini price is configured.

## Tenant-platform rollout remaining

- WhatsApp: sending reports to WhatsApp, the `!analyse` group command, renaming senders saved
  before their contact was known (`rename_authors`), logging a number out from the module.
- Existing ERP exports are ported into `app/shared/exports`; tenant-platform download routes
  and a persistent storage adapter for media files still need integration.

Performance and logistics tenant jobs now use the ported engines and save report snapshots.
Quick tenant jobs accept the full prompt, file, group and previous-report inputs. Existing ERP
routes keep their original behavior and use the same canonical engines and exports.


## Multi-user ERP WhatsApp workspaces

Every ERP user links their own WhatsApp and receives a private PostgreSQL schema
`esc_u_<sha256(user_id)[:24]>`, session file and Redis event scope. Messages, reports,
exports, presets, schedules, AI cache and uploaded master directory are private. No admin
view is provided; each user uploads their own master directory. SQLite tests use private files.

- **Production:** set `ESCALATION_IDENTITY_MODE=signed` and configure the realtime RS256
  verification key/issuer/audience/tenant. All ERP business routes use the signed `sub` and
  ignore `X-User-Id`. The default `header` mode is for development/tests and allows spoofing.
- **Existing data:** set `ESCALATION_LEGACY_OWNER_ID` to its intended ERP owner. This keeps
  that user's original schema/session without migration. Unset hides legacy data from everyone.
- **Unlink WhatsApp:** logs out/removes the session, keeps messages/reports.
- **Delete my data:** typed DELETE confirmation permanently removes the private workspace;
  legacy owner deletion is refused.
- Run one ERP worker. Registered sessions reconnect on restart with `WHATSAPP_AUTOSTART=true`;
  first-time users explicitly click Link your WhatsApp. Provider concurrency is shared across
  the API's user runtimes. No other ERP module or `/v1` platform routing changes.

See [ERP module multi-user configuration](docs/ERP_MODULE.md#multi-user) and
[changed files and verification](docs/MULTI_USER_CHANGES.md). Configure the environment
before restarting the updated backend; no existing `.env` or production deployment was changed.
