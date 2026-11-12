# Multi-user ERP implementation — changed files

29 October 2026. Only files changed for this request are listed here. Existing unrelated
uncommitted work was preserved. No branch, commit or push was made.

## Verification

- Full backend suite: **199 passed, 32 skipped, 0 failed** in 83.64 seconds.
  Redis tests used localhost DB 15 and random test tenant keys.
- Skipped suites require disposable PostgreSQL owner/application URLs or the opt-in
  hybrid PostgreSQL database. They were not run against the existing application database.
- Escalation ChromeHeadless: **15 passed, 0 failed**. TypeScript and Angular development
  AOT build passed. AOT output is in the ignored frontend `.angular/multi-user-verify`.
  Existing dependency/CSS build warnings remain.
- QR isolation and native logout use simulated callbacks/transport. Two real WhatsApp
  accounts were not paired. No paid AI calls were made.
- An initial full run found two lifecycle tests mocking the old singleton factory. They
  were updated to use the manager; the final full run passed.

## Rollout

Actual environment files, existing WhatsApp sessions/data and the running service were
left unchanged. Before restart/deployment, configure `ESCALATION_IDENTITY_MODE=signed`,
the RS256 key/issuer/audience/tenant and `ESCALATION_LEGACY_OWNER_ID`. If the existing
data belongs to ERP user 1, select `1`; unset makes legacy storage inaccessible to all users.
Run one ERP worker and deploy the updated frontend as well.

Unlink keeps history. Confirmed deletion removes the private workspace and is refused for
the legacy owner. Every user uploads their own master directory. No admin/manager view exists.

## Backend — 25 files

Paths below are relative to `E:/Office/Ai_backend/python-whatsapp-service/saas/`.

- `app/core/erp/settings.py` — owner, schema, event scope, legacy owner and identity mode settings.
- `app/core/erp/users.py` (new) — deterministic private locations, registry, guarded deletion/session removal.
- `app/core/erp/runtimes.py` (new) — lazy private runtimes, restart restoration, unlink/delete and private Redis cleanup.
- `app/core/erp/storage/database.py` — quoted user schema, private event bus, draining/retirement of old handles.
- `app/core/erp/runtime.py` — existing-session-only autostart and safe scheduler/storage shutdown.
- `app/erp/application.py` — manager lifespan, settings state, legacy alias and development auth warning.
- `app/core/erp/dependencies.py` — signed-subject routing and secret-protected ingestion owner resolution.
- `app/modules/groups/erp_ingest.py` — private owner runtime on every internal ingest route.
- `app/core/erp/workspace.py` — unlink and confirmed delete-my-data endpoints.
- `app/core/events/identity.py` (new) — shared RS256 identity and manual-grant verification.
- `app/core/events/erp_routes.py` — private stream/history/state plus tenant-only revocation subscription.
- `app/core/erp/whatsapp/client.py` — logout RPC/unlink, safe lock ordering and session-presence status.
- `app/core/erp/whatsapp/worker.py` — native logout command and acknowledged shutdown.
- `app/core/erp/whatsapp/native.py` — session-presence state in native connection updates.
- `app/core/ai/erp_provider.py` — shared API-process provider semaphore across users.
- `tests/erp/escalation_analyst/test_core.py` — explicit legacy owner in existing fixture; manager cleanup.
- `tests/erp/escalation_analyst/test_lifespan.py` — host/module lifecycle through runtime manager.
- `tests/erp/test_route_contract.py` — preserves 76-route check with manager cleanup.
- `tests/erp/test_realtime.py` — private stream scopes and application settings in test requests.
- `tests/erp/test_manual_access.py` — keeps grants/revocations tenant scoped while streams become private.
- `tests/erp/test_multi_user.py` (new) — storage/data/cache/directory/export isolation, signed spoof rejection,
  unlink/delete, stale handles, session restoration, separate QR callbacks and native logout.
- `.env.erp.example` — production identity mode and explicit legacy owner configuration.
- `docs/ERP_MODULE.md` — replaces shared-workspace guidance and documents multi-user operation.
- `README.md` — multi-user setup, security and lifecycle guidance.
- `docs/MULTI_USER_CHANGES.md` (new) — this file manifest and verification record.

## Frontend — 13 files

Paths below are relative to `E:/Office/Bigship-ERP-Adminpanel/src/app/modules/escalation-analyst/`.

- `escalation-api.service.ts` — bearer caching/refresh and 401 retry on APIs/exports/progress;
  identity invalidation, stale-response rejection and per-user preference keys.
- `workspace.service.ts` — clears groups, clusters, unread counts and workspace state.
- `connection.service.ts` — unlink confirmation, reset and first-time link state.
- `escalation-shell.component.ts` — stops streams/clears component state on user switch/logout/live deletion.
- `escalation-shell.component.html` — hides invalidated workspace and labels private linking.
- `settings/settings.component.ts` — typed deletion, preference cleanup and return to overview/linking.
- `settings/settings.component.html` — private account controls, unlink and permanent-delete dialog.
- `groups/groups.component.ts` — user-scoped saved chat-author preference.
- `master/master.component.ts` — user-scoped saved master-report form.
- `realtime.service.ts` — live deletion invalidation with replay reload-loop protection.
- `realtime.service.spec.ts` — bearer/cache/expiry/401/export, stale user response and unlink/delete tests.
- `models.ts` — optional session-presence connection field.
- `overview/overview-widgets.ts` — first-time Link your WhatsApp prompt.
