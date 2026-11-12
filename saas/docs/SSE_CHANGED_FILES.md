# SSE change list

These are the files changed for the SSE request, separate from the preceding source restructure.
The existing frontend `src/environments/environment.ts` edits were left untouched.

## WhatsApp backend repository

- `saas/app/core/events/tenant_bus.py` — tenant Redis pub/sub, bounded replay history,
  distributed producer debounce and state deduplication.
- `saas/app/core/events/erp_routes.py` — signed-token verification, one-use tickets, SSE replay,
  heartbeat, connection leases and cancellation-safe Redis cleanup.
- `saas/app/core/erp/settings.py` — Redis URL and trusted tenant/signer configuration.
- `saas/app/core/erp/runtime.py` — initial connection event and publisher lifecycle.
- `saas/app/core/erp/storage/database.py` — cross-process publisher wiring.
- `saas/app/core/erp/storage/schema.py` — `(group_id,id)` delta index.
- `saas/app/core/erp/storage/groups.py` — post-commit events, duplicate-safe capture,
  per-group commit ordering, delta paging, directory/media changes.
- `saas/app/core/erp/storage/clusters.py` — cluster and mapping change events.
- `saas/app/core/erp/storage/jobs.py` — analysis state transition events.
- `saas/app/core/erp/whatsapp/native.py` — native connection callbacks and QR expiry events.
- `saas/app/core/erp/whatsapp/client.py` — connection startup/exit/shutdown events.
- `saas/app/modules/groups/erp_api.py` — additive `after` paging and initial message cursor.
- `saas/app/erp/application.py` — new route registration.
- `saas/app/erp/entrypoint.py` — ticket-authenticated stream entry through the private-service boundary.
- `saas/tests/erp/test_realtime.py` — Redis, database, cross-process and real HTTP stream tests.
- `compose.yaml`, `compose.server.yaml` — private persistent Redis service.
- `saas/.env.erp.example` — configuration examples; existing `.env` files are unchanged.
- `saas/README.md`, `saas/docs/SSE.md`, `saas/docs/SSE_CHANGED_FILES.md` — setup, recovery rules,
  limitations, verification commands and this list.

## ERP admin-panel repository

- `src/app/modules/escalation-analyst/realtime.service.ts` — one shared EventSource, fresh-ticket
  reconnect, cursor propagation, backoff, visibility suspension and 45-second fallback.
- `src/app/modules/escalation-analyst/escalation-api.service.ts` — authenticated ticket requests.
- `src/app/modules/escalation-analyst/escalation-analyst.module.ts` — shared service registration.
- `src/app/modules/escalation-analyst/escalation-shell.component.ts` — initial metadata snapshot
  after stream subscription, event-driven metadata refresh and workspace stream lifecycle.
- `src/app/modules/escalation-analyst/connection.service.ts` — direct connection state updates,
  one initial snapshot and fallback reads; removes 3-second status polling.
- `src/app/modules/escalation-analyst/workspace.service.ts` — directory/unread counter updates.
- `src/app/modules/escalation-analyst/models.ts` — additive directory message cursors.
- `src/app/modules/escalation-analyst/groups/groups.component.ts` — affected-group delta paging,
  direct analysis state updates, unread/scroll preservation and fallback synchronization.
- `src/app/modules/escalation-analyst/groups/groups.component.html` — unread counts/live status.
- `src/app/modules/escalation-analyst/realtime.service.spec.ts` — focused browser regressions.
- `tsconfig.escalation.spec.json`, `angular.json` — isolated test configuration.

No production database migration/cutover, frontend environment rewrite, signing-key generation,
service restart, commit or push was performed. The new delta index is created by the existing
idempotent ERP schema initializer on first database use.
