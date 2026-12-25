---
name: openbot-c01-c04-orchestration
description: Autonomous same-agent C01–C04 research with automatic authoritative C04 publication, C05 WP2 handover, and Architecture D host consultation bridge (`execution_authorized=false`).
---
# OpenBot Autonomous C01–C05 Research & Shadow Monitoring Orchestration (Architecture D, @VERSION@)

Preserve the same Market Researcher identity across Session 1 (C01–C03) and fresh-context Session 2 (C04) via native OpenBot `start_task`. Real-money execution remains structurally disabled (`execution_authorized=false`). Legacy Basis tools and V3 `collector_admin.py sync` are permanently retired; Collector V4 is managed by the local Rust plugin (`collector_v4.sqlite3`, WAL mode).

- Python: `@PYTHON@`
- Release: `@RELEASE@`
- Settings: `@SETTINGS@`
- Research Bridge: `@RELEASE@/runtime/c04_orchestrator.py`
- C05 Worker & Host Bridge: `@RELEASE@/runtime/c05_worker.py`

## 1. Autonomous C01–C03 → C04 → C05 Handover Flow
1. **Lease check:** Run `research_session.py --settings "@SETTINGS@" lease-status`. Never steal an active research lease. Persistent C05 monitoring (`c05_armed` / open shadow positions) is independent and never blocks a new research session.
2. **Session 1 (C01–C03 via native `start_task`):** Launch a fresh same-agent task using the bound integrated market research skill. Use live Collector V4 WAL reads (`0 MB` network) and warm incremental native acquisition. Finish with `finish --run-id <actual> --keep-lease-for-c04` (or `--release-lease` for C03-only). Do not proceed if publication failed.
3. **Prepare C04 handoff:** Run `"@PYTHON@" "@RELEASE@/runtime/c04_orchestrator.py" prepare-c04 --settings "@SETTINGS@" --run-id <actual> --c04-skill-id <actual enabled C04 skill ID>`. This populates `candidate_dossiers`, enables live V4/native access where configured, and emits `c04_invocation.json`.
4. **Session 2 (Fresh-context C04 via native `start_task`):** Render `render-c04-brief --handoff <actual handoff>` and launch a second fresh same-agent task with **no inherited upstream transcript**. C04 starts from populated `candidate_dossiers`, uses live V4/native checks when professionally justified (`native_max_attempts=120`), validates via `validate_draft`, and stages the immutable bundle via `write-bundle` (which deterministically reconciles prior-run opportunity revisions against `intelligence_state.json`).
5. **Automatic authoritative C04 publication → C05 WP2 handover:** Upon clean C04 draft validation, run:
   `"@PYTHON@" "@RELEASE@/runtime/c04_orchestrator.py" auto-publish --c04-config <actual> --c05-inbox-dir <c05_inbox_dir> [--usage-file <usage.json>]`
   This atomically publishes authoritative intelligence state (`execution_authorized=false`), releases the research lease cleanly, and writes the idempotent `c05_wp2_handover.json` into `<c05_inbox_dir>`. Incoming handovers reconcile intelligently against prior-run plans: open simulated positions and distinct-timeframe compatible theses are preserved, while same-thesis replacements, conflicting plans, and superseded pre-entry plans are cleanly transitioned to `SUPERSEDED` with obsolete requests cancelled. If interrupted mid-publication, run `reconcile-receipt --c04-config <actual> --c05-inbox-dir <c05_inbox_dir>` to recover idempotently.

## 1b. Continuous Worker Supervision & Recovery Expectations
- **Supervision:** Run the C05 worker as a single per-user Windows Scheduled Task via `@RELEASE@/runtime/register_c05_windows_task.ps1 -LauncherPath <start_c05_worker.cmd> -Apply` (never rely on an ephemeral OpenBot turn shell, which kills child processes when the turn exits). Tiered Binance WebSocket streaming (`@markPrice@1s` + selective `@bookTicker` + `@kline_1m`) is enabled by default whenever `--enable-public-network` is set, with dynamic `SUBSCRIBE`/`UNSUBSCRIBE` and a renewable rolling REST budget.
- **Recovery & Evidence Gaps:** On startup or disconnect recovery, the worker preserves unresolved gap watermarks, falls back to local Collector V4 `benchmark` (`1m`) / `flow` (`5m`) for BTC/ETH shock context, and never reports incomplete coverage as `+0.0 bps`. Report material evidence gaps honestly rather than guessing.

## 2. Single-Agent (Jackal) Shared C05 Thread & Host Consultation Bridge
Jackal is the single intelligence agent across C01–C05 using three logical threads (never one thread per trade or consultation):
- **Thread 1:** C01–C03 market research.
- **Thread 2:** Fresh same-agent C04 opportunity research (no upstream transcript).
- **Thread 3:** **One shared persistent C05 thread** handling all initial strategy compilation (`c05_compile`), Tier 2 shared market reasoning (`tier2_shock`), and Tier 3 individualized consultation/management (`tier3_consult`). Track rotation via `c05_worker.py thread-status` / `set-thread --rotate-reason context_limit`; SQLite and the evidence hub remain authoritative, not chat history.

When the continuous C05 worker (`c05_worker.py run --db <c05_db> ...`) sends a coalesced queue-aware webhook nudge (SQLite `host_requests` is authoritative; one nudge may cover multiple pending requests):
1. Recover interrupted claims: `c05_worker.py requeue-stale-claims --db <c05_db> --lease-timeout-s 300`.
2. Poll eligible pending requests: `c05_worker.py poll-requests --db <c05_db> --status pending` (this automatically cancels obsolete/expired pending rows). **If `count == 0` (`queue_empty: true`), exit immediately without further tool calls or reasoning** (cheap no-op exit for already-drained host invocations). Otherwise check `c05_worker.py thread-status --db <c05_db>`.
3. Drain eligible pending requests in priority order (`P0 -> P1 -> P2`), claiming each atomically via `c05_worker.py claim-request --db <c05_db> --request-id <id> --claimant jackal-c05-shared` (record returned `claim_epoch`; if `claimed: false`, skip—the request became obsolete or was already claimed). Related requests may share regime context while preserving independent per-plan decisions, revisions, and risk—never force unrelated strategies into a single decision.
4. Render the compact JSON-only prompt: `c05_worker.py host-prompt --db <c05_db> --request-id <id>`.
5. Submit the JSON response via `c05_worker.py submit-response --db <c05_db> --request-id <id> --response-file <path> --claimant jackal-c05-shared --claim-epoch <epoch> [--model <model>] [--usage-file <usage.json>]`. For `tier2_shock` and `tier3_consult`, the CLI defaults to `--apply-mode auto` (durably queues into SQLite with `status: "queued"`, `applied: false` so the running C05 worker validates live freshness and applies it atomically via its warm Shared Evidence Hub — never rely on a cold-hub CLI call to snapshot freshness or mutate plans). Code enforces mandatory `claim_epoch` fencing, 6-field staleness, contract validation, cumulative exposure-lineage risk (including adverse exit costs), and CAS revisions, and only reports `applied: true` when the state transition actually succeeded (`applied`, `deferred`, `rejected`, or `expired`). Quarantined handover bundles can be explicitly retried via `c05_worker.py retry-handover --db <c05_db> --bundle-id <bundle_id>`. Non-loopback webhooks require a signing secret (`--webhook-secret-file` or `--webhook-secret-env`) and a configured/persisted operational `agent_id` (`--agent-id`, `C05_AGENT_ID`, or `set-thread --agent-id`).
6. If a `tier2_shock` commit returns `enqueued_tier3` items, or if newly eligible pending requests arrived while processing, poll once more and process them in the same shared thread before exiting.
