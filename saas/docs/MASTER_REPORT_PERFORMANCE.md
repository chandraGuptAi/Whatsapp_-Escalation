# Master report performance changes

29 October 2026. User-reported baseline: 226 groups, 4:42 PM–5:51 PM (69 minutes).
That exact run was not identified in the local database; the measurements below are from a
different local completed run and must not be presented as its production trace.

## Observed local bottleneck

Local run 465 selected 349 eligible groups: 114 analysed, 235 skipped as empty, none reused/failed.
Its recorded duration was 1,953 seconds, with group processing taking 1,722.609 seconds,
master narrative 230.047 seconds, aggregation 0.047 seconds and validation 0.031 seconds.

Provider records for these 114 group calls reported average latency 115.042 seconds, maximum
357.016 seconds, 691,374 output tokens and 571,091 reasoning tokens (about 82.6% of output).
There were no recorded group retries. The configured worker/provider limits were already eight.
These observations point primarily to model generation/reasoning, rather than Python aggregation.
They do not prove the precise cause or settings of the reported 226-group run.

## Implemented changes

- **Optional Fast analysis profile.** The master form offers Standard and Fast. Fast disables
  model thinking on the currently supported official DeepSeek v4 path for both group and final
  master calls. The same report rules, source messages and validation remain. Lower reasoning
  is a speed/quality tradeoff, so the UI makes that explicit; Standard remains the default.
  Other providers and hybrid routing reject this profile rather than silently ignoring it.
- **Compact final input by default.** Repeated AWB journey prose is omitted from master input;
  metrics, escalation tables and qualitative flags remain. Full child reports remain saved and
  exports still use their source evidence. `MASTER_COMPACT_INPUT=false` restores full input packing.
- **Heavy groups start first.** The existing preflight message counts guide scheduling so long
  groups do not wait until the final wave. Aggregation and report presentation retain the original
  group order. Provider concurrency limits remain unchanged.
- **Reasoning-aware reuse.** A Fast request can reuse a compatible higher-effort child result.
  Standard does not silently reuse a lower-effort Fast result. Force and content/version checks
  continue to apply.
- **Durable run measurements.** Completed, stopped and failed master runs save a `performance`
  object alongside their existing progress snapshot. This includes duration, phase times, AI
  latency summaries, retry/token counters where available and master input character counts.
  Timing persistence cannot overwrite the saved business result or mask its original failure.

An offline packing comparison over the 114 saved child reports reduced final-master input
from 422,237 to 313,679 characters: **25.7% less input**, without an AI call. This is a measured
input reduction, not a claim of 25.7% lower runtime or a verified report-quality benchmark.

## Using it

On the updated Master Report screen, choose **Analysis mode → Fast**, keep **Re-analyse from
scratch** off to allow compatible reuse, and choose the intended groups/window. Existing clients
that do not send `analysisProfile` retain Standard behavior. A failed/stopped run's Retry keeps
its original profile and frozen time window.

Example additive request field: `"analysisProfile": "fast"` on `POST /api/escalation/master/analyse`.
Inspect `GET /api/escalation/master/progress?runId=...` for `run.execution`, `run.phase_seconds`
and the final `run.performance`. Production needs the updated backend and frontend deployment.

## Validation and remaining benchmark

Fake-AI regressions verify bounded workers, priority ordering with stable output, reuse in both
directions, run-scoped reasoning, original dashboard behavior, preserved full child evidence,
compact-input contents, durable measurements, cancellation and rejection of unsupported providers.
The frontend test checks that Fast is sent with the selected group ids and reuse enabled.

No new paid analysis or 400-group production benchmark was run. Compare Standard and Fast on
the same frozen sample with labelled cases before choosing a quality/speed policy. Record cold
and warm cache separately, actual non-empty groups/messages, reasoning/output tokens, retries,
phase times, and disputed closure/priority cases. Group count alone is insufficient to predict
wall-clock time, so no completion-time guarantee is made for 400+ groups.

Changed backend: ERP schemas/settings, master route, analysis orchestration, progress persistence,
the ERP environment example and `test_master_speed.py`. Changed frontend: master component/form,
its profile request test and the focused test configuration.
