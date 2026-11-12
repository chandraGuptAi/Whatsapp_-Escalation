# Master Report architecture — extracted from current source

Reviewed: 29 October 2026. Scope: the Angular ERP master-report screen, the ERP-compatible
FastAPI implementation, evidence exports, and the separate tenant-platform implementation.
This describes implementation found in the checked-out source, not production deployment state.
The proposed consolidation at the end is a recommendation, not functionality already implemented.

Subsequent performance changes add an optional Fast profile, compact master input by default,
heavy-group-first scheduling and persisted run measurements. See [performance changes](MASTER_REPORT_PERFORMANCE.md)
for the measured baseline, compatibility rules and benchmark limits.

## 1. The important distinction

There are currently two master-report execution paths:

- **The existing ERP screen** calls `/api/escalation/master/...`. Its job executes inside the
  WhatsApp API process, using a thread pool and the `escalation_analyst` database schema.
- **The tenant platform** exposes `/v1/master_report/runs`. It uses tenant-scoped transactions,
  `app.jobs`, a separate report-worker process and the common AI gateway. Its current handler
  performs one generic multi-group report; it does not invoke the existing ERP master orchestrator.

Moving the source into `saas/` did not make these pipelines equivalent. Likewise, the new
ticket-based workspace SSE does not replace the older master-progress stream.

## 2. Current ERP architecture

```mermaid
flowchart TD
    UI[Angular MasterComponent] --> API[EscalationApiService]
    API --> GW[Main backend gateway /api/escalation]
    GW --> HOST[WhatsApp service build_app]
    HOST --> ROUTER[master_report/erp_api.py]
    ROUTER --> CLAIM[Runtime.start: durable master claim]
    CLAIM --> EXEC[API process ThreadPoolExecutor]
    EXEC --> ORCH[Analysis.master / _master]
    ORCH --> LOAD[Resolve window, cluster and eligible groups]
    LOAD --> GROUPS[Bounded parallel group workers]
    GROUPS --> LOCK[Per-group claim shared with dashboard analysis]
    LOCK --> CACHE{Compatible saved group result?}
    CACHE -->|unchanged| REUSE[Reuse child report]
    CACHE -->|new or changed| ENGINE{Configured engine}
    ENGINE --> LEGACY[Legacy transcript and AI report]
    ENGINE --> HYBRID[Python extraction, optional semantic AI]
    LEGACY --> CHILD[Save group report and checkpoint]
    HYBRID --> CHILD
    REUSE --> AGG[Python aggregation and coverage]
    CHILD --> AGG
    AGG --> NARR{Engine mode}
    NARR -->|legacy or shadow| AI[Optional batch digests then master AI narrative]
    NARR -->|hybrid| TEMPLATE[Deterministic master narrative]
    AI --> VALIDATE[Validate narrative; append computed sections]
    TEMPLATE --> VALIDATE
    VALIDATE --> SAVE[Save master and exact child-report links]
    SAVE --> VIEW[Viewer, PDF, evidence rows and Excel]
    ORCH --> PROGRESS[Persist progress snapshots in jobs.result]
    PROGRESS --> OLDSTREAM[Master-specific SSE: database read every 2 seconds]
    OLDSTREAM --> UI
```

Entry points:

- Backend assembly: `saas/app/erp/entrypoint.py` and `saas/app/erp/application.py`.
- ERP routes: `saas/app/modules/master_report/erp_api.py`.
- Main orchestration: `saas/app/core/analysis/reports.py`, `Analysis.master()` at line 213,
  `_master()` at line 252, `_run_groups()` at line 344.
- Frontend: `E:/Office/Bigship-ERP-Adminpanel/src/app/modules/escalation-analyst/master/master.component.ts`.

## 3. Frontend responsibilities and request contract

The master screen lets the operator choose a cluster, enabled groups, a last-24-hours/today/custom
window, whether to force fresh group analysis, and up to five historical master reports as context.
Group/activity filters affect the explicit `groupIds` sent to the backend. Form preferences live
in sessionStorage; they are convenience settings, not authorization.

Generate sends `POST /api/escalation/master/analyse`:

```json
{
  "clusterId": "all",
  "groupIds": ["example@g.us"],
  "hours": 24,
  "force": false,
  "contextReportIds": []
}
```

Custom windows use `fromDate` and `toDate` instead of `hours`. The backend resolves the window
into fixed epoch-second boundaries and a label. The response contains `runId` and
`status: started | in_progress`; it is not the report body.

On screen load the UI reads master history, previous-context suggestions and the latest progress.
While a run is active, `EscalationApiService.progress()` first reads `/master/progress`, then
uses a fetch-based SSE reader on `/master/runs/{id}/events`. That reader can send the existing
identity headers. If it fails, progress falls back to HTTP polling every 2.5 seconds. The screen
also has a three-second retry delay for progress-request failures. Its one-second clock updates
elapsed time in the UI; that clock itself does not fetch the server.

`MasterProgress.accept()` rejects older snapshots for the same run, combines event ids, keeps
five display events and derives presentation/ETA state. A completed run is “ready” only when
`master_report_id` exists. A no-message completed run can legitimately have no master report id.

## 4. API surface

All paths here have the `/api/escalation` prefix:

- `POST /master/analyse`: validate cluster/groups/context, freeze the time window, claim/start run.
- `GET /master/progress?runId=...`: current persisted snapshot and global master lock; also recovers stale jobs.
- `GET /master/runs/{id}/events`: older progress SSE adapter around that database read.
- `POST /master/runs/{id}/stop`: persist a cooperative stop request.
- `POST /master/runs/{id}/retry`: rerun a failed/stopped window with `force=false`.
- `GET /master/reports`: saved master history for a cluster.
- `GET /master/context-suggestions`: previous saved master reports.
- `GET /master/saved-report`: build a view from saved group reports, with zero AI calls.
- `GET /reports/{id}`: read a saved report.
- `GET /reports/{id}/download?format=pdf|md|doc|csv`: existing document/PDF export path.
- `GET /master/reports/{id}/rows`: source-linked enquiry rows for the viewer.
- `GET /master/bulk-export?reportId=...` or `?runId=...`: final or partial Excel.
- `GET /master/directory` and `PUT /master/directory`: shared authoritative identity/shipment mappings.

`AnalysisInput` forbids extra fields and limits explicit groups to 10,000 and historical contexts
to five. The route rejects empty/foreign/disabled explicit selections. Historical context must
belong to the same cluster and begin earlier than the requested window. Backend defaults to
today-so-far when neither hours nor a date is supplied; the UI normally sends an explicit window.

## 5. Job ownership, execution and cancellation

`Runtime.start('master', 'master', ...)` inserts a job before submitting work to the API executor.
The partial unique index `jobs(lock_key) WHERE status='running'` permits one master run across
this compatibility database, including different clusters. This is a global deployment lock,
not a tenant-aware queue. ERP jobs have no separate queued state: a claimed job is already
marked running even if it is waiting for an executor thread.

Each master worker claims `group:<jid>` through `Runtime.run_inline()`. Dashboard group analysis
uses the same lock, preventing concurrent duplicate work on that group. If another caller owns
it, the master waits and reads its job state every 0.2 seconds, then claims the requested work.
Inline execution avoids deadlocking the master behind its own outer executor.

Every running job has a ten-second heartbeat thread. Stale jobs become errors after the
configured timeout. A stop persists `Stop requested by user`; cancellation checks propagate
through orchestration, group workers, provider semaphore waits and AI streaming. Completed
child reports are kept. In-flight work is stopped cooperatively, not through thread termination.

Retry freezes the previous request's time window, removes requestKey and sets force to false,
allowing compatible completed group work to be reused. It does not restart from a fresh rolling
window. This does not mean the underlying source data, group policy or directory are immutable.

## 6. Group processing and three engine modes

For every run, `_master()` reloads cluster membership, applies explicit group selection, excludes
paused groups and obtains per-group counts in one batched query. Empty groups are skipped before
AI work. Other groups run with bounded concurrency; results are returned in stable group order.

### Legacy — the locally configured mode at review time

1. Load the group's retained messages for the fixed window, including enriched message bodies.
2. Load `core/analysis/prompts/escalation-analyst.md` and hash prompt/model/options into a version.
3. Search for a compatible saved child report, unless force is true.
4. Reuse it when the relevant messages have not changed.
5. If incremental reuse is valid, send the previous report plus new messages; otherwise send the transcript.
6. Ask `core/ai/erp_provider.py` for a streaming AI response and parse its machine-counts JSON.
7. Save the child report, metrics, time window, prompt version, message hash, source-id cutoff
   and optional base-report id; checkpoint the child id into the master job.

The transcript helper clips input at 600,000 characters, keeping the tail. Character clipping is
not proof that all counted source messages were read by the model.

### Hybrid — feature flagged

`HybridAnalysis.group()` hashes complete message content, context and relevant configuration.
It can reuse an exact validated result or cached per-message normalization units. Python extracts
evidence/cases and chooses deterministic, light or deep semantic handling. Ambiguous semantic
work requires AI routing to be enabled. A paid-call reservation prevents blindly repeating a
request whose earlier outcome is uncertain. AI JSON/evidence is validated; semantic results
remain review-required. Historical report context is explicitly rejected in this group path.

The hybrid master narrative is built from deterministic templates, without an additional master
AI call. This does not imply that every hybrid group avoided AI.

### Shadow

The published result follows the legacy path. A deterministic extraction/metric comparison is
recorded in observations, without replacing the report shown to users.

## 7. Reuse, historical context and final master assembly

Legacy base selection checks the source-content hash where available, compatible prompt version,
period boundaries and rolling-window compatibility. Earlier-period messages must not be silently
carried into a newer rolling window. Higher-effort results may satisfy compatible lower-effort
requests, while the reverse is not assumed. Incremental source inclusion considers both timestamp
and source id, so late history/backfill can be detected.

The master then:

1. Calls `aggregate.summarize()` over successful `(group, child_result)` pairs.
2. Sums parsed metrics, computes rankings, recurring categories, cross-group AWBs and coverage.
3. Reads selected earlier masters and their group windows for carry-over classification.
4. Packs compact child reports by default, retaining tables/counts/flags and keeping full child
   text saved separately; batches the packed input if it exceeds the character budget.
5. In legacy/shadow mode, requests partial batch digests where needed, then a final master narrative
   using `master-analyst.md`. Hybrid uses its deterministic narrative instead.
6. Checks narrative group references; strict mode removes AI-generated totals JSON.
7. Appends code-computed coverage/validation sections and the authoritative computed totals block.
8. Saves the master report and exact child-report links in one repository transaction.

Important accuracy boundary: legacy totals are summed in Python, but their inputs originate in
the group report's AI-produced metrics/table. Missing metrics exclude a group from totals;
table/metric mismatches produce validation notes. Arithmetic consistency is not independent
source-level proof that every escalation was detected correctly.

The final master is not generally cached as a whole. Reusing every child can still result in a
new paid final master call in legacy mode. A useful call-count approximation is:

`group AI calls + digest calls + one final master call`, before provider retries.

## 8. Provider controls and observability

The ERP provider has a process-wide bounded semaphore, request pacing, cancellation-aware waits,
stream timeouts and bounded retries. Transient failures/429 responses can back off; billable
responses followed by persistence errors are not deliberately retried as new paid calls.
Usage records include token counts, reasoning tokens where supplied, latency, retry count and
cost estimates calculated from configured rates. These estimates are not a live billing source.

Local configuration read for this review, without disclosing keys:

- Engine: legacy; hybrid/routing flags disabled.
- Master group workers: 8; shared provider concurrency: 8.
- Group reasoning override: low; normal/master reasoning: high.
- Provider retries: 2 additional attempts; overall AI timeout: 1,500 seconds.
- Incremental reuse and strict master validation: enabled.
- Master input character budget: 600,000.
- Job stale timeout: 300 seconds; message retention: 30 days; scheduler: disabled.

The low-effort group override is applied only when the provider URL/model match the supported
official DeepSeek path. Source defaults differ from this local configuration (for example,
default concurrency is four). Production values were not queried for this architecture review.

## 9. Persistence model

```mermaid
erDiagram
    whatsapp_groups ||--o{ messages : contains
    clusters ||--o{ group_clusters : assigns
    whatsapp_groups ||--o| group_clusters : belongs
    reports ||--o{ report_groups : master
    reports ||--o{ report_groups : child
    jobs ||--o{ reports : logical_run_results
    reports ||--o{ analysis_cache : reusable_result
```

This is a logical relationship diagram; not every edge has a database foreign-key constraint.

- `messages`: raw/enriched message content, timestamps, sender and quote keys.
- `whatsapp_groups`, `clusters`, `group_clusters`: group state, names and cluster scope.
- `jobs`: request JSON, running/complete/error/cancelled/empty state, heartbeat timestamp and
  result/progress JSON. `group_report_ids` checkpoints live in this JSON.
- `reports`: saved group/master text, metrics JSON, prompt/source hashes, period and source cutoff.
- `report_groups`: exact master-to-child report linkage used by final evidence exports.
- `master_report_directory`: shared directory/membership/shipment mapping JSON.
- `analysis_cache`, `analysis_units`, `analysis_ai_calls`, `analysis_observations`: hybrid reuse,
  paid-call reservations and comparison/validation records.
- `usage_log`: provider usage and configured cost estimates.

The ERP store is deployment scoped in `escalation_analyst`, with SQLite used by isolated tests.
The tenant platform's separate `app.*` tables and RLS are not silently applied to these tables.

## 10. Master narrative versus source-linked enquiry rows

The saved PDF/narrative and the enquiry sheet are different products of the run:

- The narrative is generated from child reports and aggregate facts.
- The enquiry rows are reconstructed from retained messages in each saved child's window, capped
  by its saved `max_message_id`, plus the current authoritative directory/shipment mappings.

`master_rows.py` checks composite identity ids/names or configured sender memberships. A label
ending in Seller/BIGSHIP is insufficient on its own. Unknown/mismatched identities remain visible
but do not receive a verified seller count. Seller entries count once per unique message/AWB;
staff replies do not increase that count. Reply matching requires explicit AWB evidence or a
quote; ambiguous multi-seller replies remain unassigned. Bare acknowledgements do not prove closure.
ERP shipment observations have precedence where applicable; staff-observed statuses are marked
unverified. Times and TAT are based on actual source timestamps in IST.

The 14 enquiry columns are Company, Time, Seller, No. of Escalation Entries, AWB, Mile,
Category/Subcategory, Order Status, Priority, Staff response, Esc. Raised, Revert TAT,
Revert Date and Resolution Date.

Final Excel includes Escalations, Evidence and Report rules sheets. Partial export prefers the
run's saved `group_report_ids`; final export prefers `report_groups`. Older reports without exact
links fall back to scope/window lookup. The shared report viewer shows enquiry rows and PDF;
it can also replace the authoritative directory via the directory endpoint.

Saved narrative text is a snapshot. Reconstructed evidence rows are not fully frozen snapshots:
message retention, enriched/corrected message content and later directory edits can affect them.

## 11. Progress and event architecture: current gap

```mermaid
sequenceDiagram
    participant UI as Master UI
    participant API as ERP API
    participant JOB as API-thread master job
    participant DB as Compatibility database
    UI->>API: POST /master/analyse
    API->>DB: Insert running master job
    API-->>UI: runId
    API->>JOB: Submit to executor
    UI->>API: GET /master/progress
    UI->>API: GET /master/runs/id/events
    loop While run is active
        JOB->>DB: Persist phase/count/checkpoint snapshot
        API->>DB: Read progress every 2 seconds
        API-->>UI: progress frame or heartbeat
    end
    JOB->>DB: Save master and child links, finish job
    API-->>UI: terminal progress frame
```

`Progress` tracks preparing → groups → aggregating → master → validation → complete,
active/failed groups, analysed/reused/skipped/failed counts, checkpoints, phase timings and ETA.
`completed_groups = analysed + reused + skipped + failed`. Group progress can reach 100% before
master narrative/validation has finished. ETA uses measured samples and prior tail durations;
unknown estimates remain unknown rather than showing fabricated zero time.

The new workspace Redis stream currently publishes group-analysis transitions, connection state,
messages and metadata. `Jobs._notify()` intentionally filters to kind=group; `save_progress()`
does not publish master snapshots. Therefore master progress still incurs database polling even
though it arrives in the browser as SSE. This is a confirmed implementation boundary.

## 12. Separate SaaS implementation

```mermaid
flowchart LR
    A[POST /v1/master_report/runs] --> B[Bearer principal, reports scope, module enablement]
    B --> C[Validate UUID groups and explicit timezone window]
    C --> D[Idempotent enqueue into app.jobs]
    D --> E[Separate report_worker: PostgreSQL claim / SKIP LOCKED]
    E --> F[master_report.jobs.generate]
    F --> G[Shared generate_group_report]
    G --> H[Load messages and deterministic facts]
    H --> I[AI gateway: redaction, budget, cache, audit]
    I --> J[Validate findings, one corrective retry]
    J --> K[Save app.reports and tenant group links]
    E --> L[Redis per-job progress]
```

This request uses UUID `group_ids`, `window_start`, `window_end`, `idempotency_key` and optional
title. The current request limit is 200 groups and a 31-day timezone-aware window. The common
pipeline reads at most 5,000 messages in ascending time order across the selected groups.
That hard LIMIT is not a complete large-window batching/coverage solution.

This path uses `tenant_conn`/RLS and the common AI gateway. Its generic JSON finding validation
and source references differ from the ERP Markdown metrics/child-report pipeline. It currently
lacks equivalence for ERP cluster orchestration, child-level reuse, historical carry-over,
source-linked master Excel, the full master progress object and saved-only master behavior.
`/v1/jobs/{id}/events` uses Redis job events after an initial scoped read; it is another stream
with a different contract from the ERP master-specific stream and workspace event stream.

## 13. Boundaries to resolve before developing the master further

1. **Choose one canonical business pipeline.** Maintain ERP route compatibility while sharing
   typed selection, extraction, aggregation, evidence and export logic with tenant workers.
2. **Replace master progress database polling.** Publish committed progress/state transitions,
   expose a versioned run event, keep durable snapshots for reconnect, and preserve old readers.
3. **Freeze a run manifest.** Record tenant/requester, group selection, source cutoffs, configuration,
   prompt/model versions, directory version and exact child links. A frozen window alone is insufficient.
4. **Separate arithmetic from evidence validation.** Legacy group AI counts can disagree with
   table rows and still feed totals. Prefer typed evidence-linked cases and explicit review states.
5. **Make enquiry rows reproducible.** Persist final rows/evidence references or version the
   underlying messages/directory; define behavior after retention removes old source messages.
6. **Align saved-only and selected-run scope.** `saved_report(runId)` currently takes its time
   window from the run but then selects active cluster groups and latest overlapping saved reports.
   It does not use the run's explicit groupIds/checkpoint as its primary scope.
7. **Unify privacy and authorization.** The ERP provider does not run the SaaS gateway redaction
   pipeline. ERP master APIs still use the original private-service/forwarded-user boundary;
   the manual SSE allowlist does not authorize or restrict master API operations.
8. **Make large-input coverage explicit.** Replace silent character/message limits with bounded
   source batches and visible analysed/truncated/failed coverage, including digest budget checks.
9. **Move execution ownership deliberately.** An in-API executor and a separate durable worker
   have different failure/restart semantics. Add idempotent persistence and lease/heartbeat
   checks before routing long ERP runs into the tenant queue.

These are development priorities inferred from the code paths above, not fixes performed by this review.

## 14. Existing verification coverage

Source regression suites cover master concurrency/provider limits, partial group failures,
all-group failure, no-message runs, reuse/incremental compatibility, prompt/context invalidation,
deterministic totals, digest ordering, cancellation/checkpoint preservation, frozen-window retry,
saved-only aggregation, seller identity/evidence/TAT, Excel and PDF behavior. Main files:

- `saas/tests/erp/escalation_analyst/test_master_concurrency.py`
- `saas/tests/erp/escalation_analyst/test_cancellation.py`
- `saas/tests/erp/escalation_analyst/test_master_rows.py`
- `saas/tests/erp/escalation_analyst/test_master_export.py`
- `saas/tests/erp/escalation_analyst/test_saved_report.py`
- `saas/tests/erp/escalation_analyst/test_hybrid.py`
- `saas/tests/isolation/test_report_pipeline.py`

This architecture extraction did not run a paid provider call or generate a production report.

## 15. Source map for the next implementation step

- API contract: `app/modules/master_report/erp_api.py`; request DTOs: `app/core/erp/schemas.py`.
- Orchestration/cache/merge: `app/core/analysis/reports.py`.
- Metrics and narrative validation: `app/core/analysis/metrics.py`, `aggregate.py`.
- Evidence rows/directory: `app/core/analysis/master_rows.py`, `directory.py`.
- Progress model: `app/core/analysis/progress.py`; persistence: `app/core/erp/storage/jobs.py`.
- Execution/heartbeat/cancellation: `app/core/erp/runtime.py`, `app/core/analysis/cancellation.py`.
- AI calls/limits/usage: `app/core/ai/erp_provider.py`.
- Group/report queries and child links: `app/core/erp/storage/groups.py`, `reports.py`, `schema.py`.
- Saved-only master: `app/modules/master_report/erp_saved.py`.
- PDF/Excel: `app/shared/exports/report_pdf.py`, `bulk.py`.
- Optional scheduled master: `app/core/erp/scheduler.py`.
- Tenant path: `app/modules/master_report/api.py`, `jobs.py`, `app/core/reports/pipeline.py`,
  `app/core/queue/worker.py`, `workers/report_worker.py`.
- Frontend directory: `E:/Office/Bigship-ERP-Adminpanel/src/app/modules/escalation-analyst/`;
  key files: `master/master.component.ts`, `master/master-progress.ts`,
  `escalation-api.service.ts`, `report-viewer/report-viewer.component.ts`.

All backend paths in this source map are relative to `saas/`.
