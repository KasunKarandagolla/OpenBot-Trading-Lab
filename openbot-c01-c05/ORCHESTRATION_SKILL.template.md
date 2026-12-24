---
name: openbot-c01-c04-orchestration
description: Autonomous same-agent C01–C04 research with automatic authoritative C04 publication, C05 WP2 handover, and Architecture D host consultation bridge (`execution_authorized=false`).
---
# OpenBot Autonomous C01–C05 Research & Shadow Monitoring Orchestration (Architecture D)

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
4. **Session 2 (Fresh-context C04 via native `start_task`):** Render `render-c04-brief --handoff <actual handoff>` and launch a second fresh same-agent task with **no inherited upstream transcript**. C04 starts from populated `candidate_dossiers`, uses live V4/native checks when professionally justified, validates via `validate_draft`, and stages the immutable bundle via `write-bundle`.
5. **Automatic authoritative C04 publication → C05 WP2 handover:** Upon clean C04 draft validation, run:
   `"@PYTHON@" "@RELEASE@/runtime/c04_orchestrator.py" auto-publish --c04-config <actual> --c05-inbox-dir <c05_inbox_dir>`
   This atomically publishes authoritative intelligence state (`execution_authorized=false`), releases the research lease cleanly, and writes the idempotent `c05_wp2_handover.json` into `<c05_inbox_dir>` without disturbing surviving C05 plans or open simulated positions.

## 2. C05 Strategy Compilation & Tier 2 / Tier 3 Host Consultation Bridge
When the continuous C05 worker (`c05_worker.py run --db <c05_db> ...`) enqueues pending `host_requests` (`c05_compile`, `tier2_shock`, `tier3_consult`):
1. Recover interrupted claims: `c05_worker.py requeue-stale-claims --db <c05_db> --lease-timeout-s 300`.
2. Poll pending requests: `c05_worker.py poll-requests --db <c05_db> --status pending`.
3. Claim a request atomically: `c05_worker.py claim-request --db <c05_db> --request-id <id> --claimant <agent_id>` (record returned `claim_epoch`).
4. Render the compact JSON-only prompt: `c05_worker.py host-prompt --db <c05_db> --request-id <id>`.
5. Invoke a fresh OpenBot host reasoning session (`start_task`, `send_message`, or signed webhook routine) with that prompt. While waiting, Tier 1 continues continuous deterministic monitoring and protective management without blocking.
6. Persist the returned JSON response and commit it through `c05_worker.py submit-response --db <c05_db> --request-id <id> --response-file <path> --claimant <agent_id> --claim-epoch <epoch> [--model <model>]`. Code validates contracts, 6-field staleness, `claim_epoch` fencing, cumulative exposure-lineage risk, and CAS revisions before committing, and records `usage_source="unavailable_from_openbot_host"` whenever host billing metadata is unavailable.
7. If a `tier2_shock` commit returns `enqueued_tier3` items, claim and process those follow-up `tier3_consult` requests immediately.
