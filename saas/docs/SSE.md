# ERP realtime events

## Temporary backend-approved users

When the ERP only supplies opaque tokens, an operator can explicitly approve users without
trusting browser-supplied profile/role fields. This optional mode creates a local RS256 signer
and a Redis allowlist; it is intended to bridge the period before verified ERP identity integration.
The signer configuration/private key live in git-ignored `saas/.events-access/`. Existing `.env`
files are not changed. Configuration is loaded automatically on the next service start.

From `saas/`:

```powershell
.venv\Scripts\python -m scripts.events_access init --tenant bigship --redis-url redis://127.0.0.1:6379/0
.venv\Scripts\python -m scripts.events_access grant --user-id 1 --name "ANKIT JAIN"
.venv\Scripts\python -m scripts.events_access list
.venv\Scripts\python -m scripts.events_access revoke --user-id 1
```

`grant` prints a one-use access code valid for 30 minutes. Give it only to the intended user.
In the escalation workspace's **Enable live updates** form, that user enters the code once.
`POST /events/access/token` atomically redeems it and binds the current opaque ERP session's
SHA-256 fingerprint to the server-approved user/tenant. The raw ERP credential is never stored.
The activation code is an explicit authorization credential, not proof that the ERP profile
was independently verified. Possession must therefore be restricted to the intended user.

Subsequent exchanges require the same bound ERP credential and an active grant. They issue
15-minute `events:read` JWTs, which stay in memory and are used only for ticket creation.
Re-login with a different ERP token requires a new code. `grant` again rotates that user's
authorization version; `revoke` invalidates existing JWTs/tickets and immediately notifies open
streams, with an additional grant check on heartbeat. Neither a claimed `Super Admin` role
nor another supplied `login_user_id` can grant access. Grant administration is a local backend
CLI operation; it is not an unauthenticated browser admin endpoint.

For an explicitly requested token file, add `--token-file .events-access/user-1.jwt` to `grant`.
It must be a new file inside the ignored signer directory and is never printed to logs.

This allowlist controls realtime access. Existing ERP endpoint authorization is unchanged.
Disabling temporary mode requires setting `manual_enabled` to false in the local configuration
and restarting the service; then use the verified ERP signer settings described below. Keep
the Redis allowlist persistent. For container deployments, mount the signer directory read-only
at `/service/.events-access` if you deliberately enable this temporary mode there.

The original `/api/escalation/...` API remains available. Two endpoints are added:

- `POST /api/escalation/events/ticket`: normally authenticated request, including a verified
  tenant-bearing bearer token. Returns an opaque single-use ticket with a 60-second Redis TTL.
  The optional JSON `last_event_id` carries the last delivered cursor when creating a fresh
  EventSource, which cannot set a custom Last-Event-ID header itself.
- `GET /api/escalation/events?ticket=...`: consumes the ticket atomically. The stream sends
  `id:` frames, a `: ping` heartbeat every 20 seconds, `Cache-Control: no-cache`, and
  `X-Accel-Buffering: no`. A Last-Event-ID header takes precedence over the ticket's cursor.

## Authentication and rollout

The old ERP gateway header contract is deliberately unchanged. It does **not** prove a tenant
identity. New ticket requests therefore require an RS256 JWT whose signature, issuer, audience,
expiry and required claims (`sub`, `tenant_id`, `iss`, `aud`, `iat`, `exp`) are verified. Neither
X-User-Id nor a URL/body tenant is trusted for the stream. The compatibility database belongs
to one deployment tenant: a different signed tenant receives 403. User connections are limited
to four per tenant using Redis leases; disconnect releases the lease, and dead processes lose
their leases after 60 seconds. Token expiry also ends the stream.

Configure these server-owned values in the API and native worker environment:

```dotenv
ESCALATION_EVENTS_REDIS_URL=redis://127.0.0.1:6379/0
ESCALATION_TENANT_ID=<this deployment's tenant id>
ESCALATION_EVENTS_PUBLIC_KEY=<ERP or gateway RS256 PEM public key>
ESCALATION_EVENTS_ISSUER=<trusted signer issuer>
ESCALATION_EVENTS_AUDIENCE=whatsapp-escalation
```

The frontend sends its bearer token only on the ticket POST. Its existing stored `token` must
be a token signed by that configured issuer and contain the authenticated tenant claim. If
the ERP currently issues an opaque token or a JWT without a tenant claim, the trusted ERP
gateway must first provide a suitable signed token; do not derive a tenant from browser
localStorage identity or unverified headers. Missing configuration fails closed and the UI
uses its slower fallback. Existing `.env` files are not rewritten by this change.

Both root Docker Compose files provide a private Redis 7 service, with AOF persistence and
no published Redis port. This adds a service on the next deployment; no containers are
restarted automatically. For direct Python startup, supply an accessible Redis URL. The
host gateway must forward the new paths, query string, Authorization and Last-Event-ID
headers and streaming response headers. The existing `integration/escalation_gateway.py`
already does this. Disable response buffering/compression and use an idle timeout above
20 seconds on any additional reverse proxy; never cache ticket or stream responses.

## Event flow and recovery

The shared bus is Redis pub/sub channel `tenant:{tenant_id}:events`. A Lua transaction records
each event in a bounded Redis Stream, maintains the last connection/analysis states and
publishes the notification atomically. Producers run inside both the API and native worker
processes; there is no in-memory bus or per-client database polling.

- A successfully committed message emits group id, last message id and count, plus timestamp
  and today-count metadata for the directory. Duplicate and paused messages emit nothing.
- Producers coalesce busy groups for 1.2 seconds using Redis counters and a distributed
  timer-ownership key. Only scheduling handles live in worker memory; message metadata and
  raw replay history are in Redis. The elected producer publishes the combined event once.
  Streams acknowledge a complete batch with one cursor. A state notification that overtakes
  a delayed batch reads the intervening Redis history before advancing that cursor, so an
  out-of-order publish cannot hide committed messages. No business database is read.
- Connection callbacks, QR expiry timers, child-process exit and analysis state transitions
  publish actual changes. Redis suppresses identical connection/analysis states across processes.
- Group, cluster and mapping writes publish `groups_changed`. Asynchronous media updates emit
  `message_updated` metadata so a loaded row can be refreshed without rereading its conversation.
- Subscription is established before reading replay history. Pub/sub duplicates already covered
  by the replay cursor are ignored. A missing/trimmed/future cursor produces a reset summary.

Reconnect summaries contain the coalesced changes after the previous cursor. The client also
reconciles its selected conversation through `messages?after=<last_message_id>`, draining every
page, including messages imported with old timestamps. The `(group_id,id)` index supports this
query. Inserts serialize per group before allocating ids, so a late PostgreSQL commit cannot
hide behind a cursor already delivered for that group. Existing messages requests without
`after` keep their ordering, offsets and summary, with an additive `last_message_id` field.

The frontend has one workspace EventSource. Message events fetch only the selected affected
group's deltas; directory/unread counters update from event metadata. Connection and analysis
events update UI state directly. Metadata events refresh groups/clusters/mapping. Reconnection
uses a new ticket with delays 1, 2, 5, 10 and at most 30 seconds. A 45-second fallback runs only
while SSE is unavailable. Hidden tabs close the stream and stop retry/fallback timers; returning
tabs establish a fresh stream and reconcile once. On a healthy idle page, the pending stream
receives heartbeats without repeated metadata/message/status fetches.

A Redis publishing outage never rolls back a committed message. A disconnect/reconnect delta
sync recovers messages; this is not a transactional database outbox. Keep Redis reachable and
use the fallback for periods when the stream is unavailable.

## Validation

Backend unit/ERP regressions: `python -m pytest -q`. Real Redis tests are opt-in:

```powershell
$env:ESCALATION_SSE_TEST_REDIS_URL='redis://127.0.0.1:16379/15'
.venv\Scripts\python -m pytest -q tests/erp/test_realtime.py
```

Use an isolated disposable Redis instance. Tests cover tenant isolation, signed-token rejection,
single-use/expired tickets, connection caps, replay, trimmed history, coalescing, post-commit
publishing, duplicate ingestion, out-of-order history, heartbeats and subscription cleanup.

Frontend checks (from the admin-panel repository):

```powershell
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.app.json
node node_modules/@angular/cli/bin/ng test --configuration=escalation --watch=false --browsers=ChromeHeadless
```

The focused test configuration avoids unrelated existing spec errors and the default test
configuration's external font path. It verifies idle request counts, status updates without
fetches, fresh-ticket reconnect/cursor propagation, hidden-tab suspension, slow fallback and
multi-page delta merges.
