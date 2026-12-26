# Jackal RC7 Session 1 — Implementation and Verification Report

## 1. Identity

- Development identity: `1.4.0-rc7-dev1` (distinct from qualified `1.4.0-rc6`; nothing installed operationally).
- Code commit: `127c001fb556477d7c32b4a23a39be2c09f4249e` on `dev/c01-c05-integrated-upgrade`, based on `00aa9393bf57744b242a1aad2885d3e0ab9dad22`.
- Local HEAD equals remote branch HEAD after push (verified by `git rev-parse` on both). No merge to `main`, no force-push.
- Baseline: 39 files changed, +7,888 / −1,345 vs `00aa939`. New modules: `diagnostic_spans.py`, `diagnostic_export.py`; new tests: six `test_rc7_s1_*.py` modules (35 tests).
- `execution_authorized=false` throughout; installer hard-fails otherwise.

## 2. Requirements → fix → test traceability

| WP | Scope | Principal modules | Verification |
|---|---|---|---|
| WP1 Simulation fidelity | Partial TP exits in offline recovery, closed-bar invalidation, ambiguous intrabar ordering recorded not fabricated, liquidity/residual accounting, atomic MOVE_PROTECTION, open-position invalidation semantics | `c05_shadow.py`, `c05_semantics.py`, `c05_state_store.py`, `c05_runtime.py` | `test_rc7_s1_wp1_simulation.py` (§5A) |
| WP2 Worker reliability | Recovery watermark vs live cursor separation, effective reassessment deadlines, WS stream health, position protection health, supervision/shutdown | `c05_worker.py`, `c05_runtime.py`, `register_c05_windows_task.ps1` | `test_rc7_s1_wp2_worker_reliability.py` (§5B) |
| WP3 Consultations | Episode acknowledgement/materiality, freshness diagnostics at dispatch and apply, queue/fencing preservation, honest usage provenance | `c05_worker.py`, `c05_state_store.py`, `c05_decision_evidence.py` | `test_rc7_s1_wp3_consultations.py` (§5C) |
| WP4 Bandwidth | Strategy-aware subscriptions, REST reserves, unified payload/RX/TX accounting | `c05_worker.py`, `shared_evidence.py`, `c03_acquisition.py`, `collector_v4.py` (read-only summary helper in payload copy only) | `test_rc7_s1_wp4_bandwidth.py` (§5D) |
| WP5 Observability | Concurrency-safe spans, per-field honest token/cost totals, C03 MCP trace mirroring, research/C04 diagnostic summaries, read-only ≤50 MB diagnostic export | `diagnostic_spans.py`, `diagnostic_export.py`, `c03_mcp.py`, `research_session.py`, `c04_workspace.py` | `test_rc7_s1_wp5_observability.py` (§5D) |
| WP6 Skills/contracts | `1.4.0-rc7-dev1` bindings in installer, skills, templates | `install_release.py`, `payload/skills/*`, `ORCHESTRATION_SKILL.template.md` | `test_v13_wp1_foundation.py`, manifest checks |
| §5E Compound failure | All 9 conditions combined: REST exhausted, intermittent WS, actual+synthetic recovery, open position, LLM unavailable, persistent trigger, later legitimate consult, restart, genuine protective event | — | `test_rc7_s1_compound_failure.py::test_section_5e_all_nine_compound_failure_conditions` |

## 3. Confirmed root causes and this session's corrections

Inherited Session 1 implementation (verified here by full-suite execution, not re-audited line-by-line in this continuation) plus two defects found and fixed during continuation verification:

1. **Unified usage miscounted legacy estimates as measured.** `unified_resource_summary` counted any row with `estimated_usd` as a measured-host call and reported missing sub-fields (cached/completion tokens, measured USD) as `0`. Fixed in `shared_evidence.py`: measured rows are those with `usage_basis='measured_host'` (fallback: measured source or measured token fields on legacy rows); each token/cost total is `None` until a measured value exists; non-measured `estimated_usd` goes to `legacy_unverified_usd_total`.
2. **Diagnostic export mutated the ledger it read and overwrote outputs.** Export constructed `SharedLedger`, whose init rewrites `updated_ms`, takes lock files, and replays/deletes the transfers WAL. Fixed in `diagnostic_export.py`: a strict read-only parser applies sidecar WAL entries in memory only (dedup by transfer id), reports `native_ledger_read_only`, stamps `release_version`/`release_manifest_sha256`, and refuses to overwrite any existing output (`FileExistsError`, checked before any writes).

## 4. Deliberately not reimplemented

- Historical RC6 defects already fixed at baseline `00aa939` (offline-recovery episode lifecycle, WS routing split, cancel fencing) were preserved, not reworked.
- Gemini/ChatGPT recommendations that conflicted with source evidence or exceeded Session 1 (Session 2 research intelligence) were deferred to §7, not implemented. Where the two reviews disagreed, source code and retained evidence governed.
- No prompt-only patches for deterministic runtime defects.

## 5. Test results (measured this session, Windows host)

- **Payload regression (authoritative for this change): `791 passed, 1 skipped, 27 subtests passed in 266.63s`** (`python -m pytest openbot-c01-c05/payload/tests -q`). The single skip is the known host-only RC3 baseline check that requires private host fixtures absent from the portable repo.
- Targeted WP5/WP4/p06a/rc6-live modules after the two fixes above: `24 passed`.
- **Repo-root suite: 682 passed, 337 failed, 18 errors, 14 skipped.** Root cause is host incompatibility, verified on a sampled failure: `RESEARCH_WRITER_LOCK_UNSUPPORTED` — the Researcher writer lock requires Linux `fcntl`, unavailable on Windows. This change modifies zero files under `tests/` or `researcher/` (`git diff 00aa939..127c001` touches only `openbot-c01-c05/`). A valid root-suite verdict requires a Linux run; it is **not** claimed here.

## 6. Manifest and isolated-install verification (measured)

- `INSTALLED_MANIFEST.json`: 175 payload entries, 0 hash mismatches. `SHA256SUMS.txt`: 181 package entries, 0 mismatches. Transients (`__pycache__`, `.pytest_cache`, `*.pyc`) and private `c05_real/` excluded.
- Clean `git archive` of `127c001` extracted to a fresh directory: `install_release.verify_bundle()` passes.
- Fresh isolated install into an empty root: passes; installed manifest `1.4.0-rc7-dev1`, 106 files, `execution_authorized=false`.
- Idempotent re-install into the same root: passes (existing-release identity check).
- Upgrade-settings install with `--previous-settings` from `settings.example.json`: passes; merged settings keep schema `openbot-research-settings-v1` and `execution_authorized=false`.

## 7. Efficiency: measured vs expected vs live-required

- Measured offline: per-transfer accounting, WS TX capture, unified summaries, span merging (concurrent spans merged, not double-counted) — covered by WP4/WP5 tests.
- Expected, not measured here: sustained C05 bandwidth <5 MB/h, REST <50 attempts/h, ~150 MB/day mobile total. No live run was authorized or performed, so no live saving is claimed.
- Provider token/cost honesty is now explicit: measured sub-fields are `None` when the host exposes nothing; legacy estimates are labelled unverified, never merged into measured totals.

## 8. New telemetry and observability limits

- Spans: parent/child, wall + monotonic elapsed, merged instrumented wall time, unattributed host-wait bucket.
- LLM telemetry: per-field measured totals with presence semantics, `usage_basis`/`usage_source`, legacy unverified USD separate.
- Export: `native_ledger_read_only` block, release identity + manifest SHA, omissions manifest, ≤50 MB hard budget, secret scan, CRC verification.
- Limits: TX wire bytes only where the transport measures them; provider tokens unavailable from the OpenBot host remain `None`; root Researcher suite unverified on Windows (Linux-only lock).

## 9. Remaining risks requiring live qualification

Bandwidth/REST targets under live soak; WS silence behaviour on the real network; Windows Scheduled Task orphan-worker behaviour under real supervision; thread-rotation procedure under live P0 load; freshness rejection rate at apply time. None of these were live-qualified in Session 1, and none is claimed as qualified.

## 10. Session 2 handover register (preserved, not implemented)

C01 market-intelligence enhancement; C02 hypothesis quality/bias; C03 full-universe ranking/discovery; volume-profile/orderflow/footprint/VWAP utilization; C04 professional opportunity development; C04–C05 scenario-semantic fidelity; dynamic post-research discovery; professional skill enhancements. Session 1 instrumentation (spans, diagnostics, resource accounting) is the measurement substrate for those items.

## 11. Untouched operational resources

Operational databases, plans, positions, budgets, worker processes, webhook routines, Collector V4 operational source (only the payload copy gained a read-only summary helper), Basis (retired), and untracked private fixtures `payload/tests/fixtures/c05_real/` (preserved on disk, excluded from Git and both manifests). No budgets were reset; no live research run; no installation into operational Jackal.

## 12. Readiness verdict

**Session 1 development-verification: PASS for independent review and Session 2 proceed.** Payload regression green, manifests and isolated installs verified from a clean archive, branch pushed and confirmed. This verdict does **not** claim RC7 operational readiness: live qualification (§9) and a Linux repo-root run (§5) remain outstanding gates.
