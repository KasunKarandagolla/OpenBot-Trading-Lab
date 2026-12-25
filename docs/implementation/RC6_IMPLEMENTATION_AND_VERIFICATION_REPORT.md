# OpenBot Jackal `1.4.0-rc6` — Integrated Implementation, Traceability & Verification Report

**Release:** `1.4.0-rc6`  
**Branch:** `dev/c01-c05-integrated-upgrade`  
**Verified RC5 Baseline / Rollback SHA:** `d9c189e94f6bc3a5e5d339464ce069246930e59d`  
**Execution Safety Lock:** `execution_authorized = false` (enforced structurally throughout implementation, configuration, installer, runtime, and tests; zero real-money execution).  
**Deployment Posture:** Code, skills, manifests, and offline/isolated verification completed on development branch; **operational Jackal installation NOT modified** (awaiting independent Gemini review and explicit owner authorization).

---

## 1. Executive Summary & Real Stage Status

- **Implementation (WP1–WP6 + Five Skills):** **Completed** on `dev/c01-c05-integrated-upgrade`.
- **Offline, Replay, Collector V4 Live-Read & Clean-Checkout Install Verification (WP7 offline + Pre-install Corrective Patch `RC6-V01`–`RC6-V10`):** **Completed** — see Section 6 for finding-by-finding corrective resolution, exact portable vs host-fixture test accounting, and fresh Git checkout installation verification (`INSTALLED_MANIFEST.json`: `164` payload entries, `SHA256SUMS.txt`: `170` package entries, `0` `.pytest_cache`/transient entries).
- **Live Shadow Qualification (WP7 live — multi-hour WS/REST soak + consecutive live C01–C05 runs + 12–15h extended shadow):** **Pending** independent Gemini review and explicit operational deployment authorization.

---

## 2. Complete 108-Item RC6 Traceability Register (`1.01`–`7.16`)

### WP1 — Core Correctness & Transactional Safety
| ID | Requirement | Implementation (Files & Symbols) | Verification & Status |
|---|---|---|---|
| `1.01` | Partial nested revision crash (`P0`) | `c05_state_store.py`: `NESTED_PLAN_SECTIONS`, `merge_plan_updates()`, `revise_plan_in_place()` | **Verified** (`test_partial_nested_revise_plan_all_8_sections_and_step_tick`, 0 `KeyError`s across all 8 sections + sub-sections) |
| `1.02` | Validation/persistence merge parity (`P0`) | `c05_runtime.py`: `apply_response('revise_plan', 'promote_monitor_only')` and `c05_state_store.py`: `revise_plan_in_place()` share `merge_plan_updates()` | **Verified** (validated == persisted strategy) |
| `1.03` | Monotonic dependency revisions (`P0`) | `c05_state_store.py`: `merge_plan_updates(..., bump_dependency_revision=True)` computes `existing + 1` | **Verified** (`[1, 2, 3]` monotonic even when update supplies `dependency_revision: 1`) |
| `1.04` | Working-order reservation retention (`P0`) | `c05_runtime.py`: removed premature `release_portfolio_risk` calls during `SIM_ORDER_SUBMITTED` non-fill ticks (`confirmation_contradicted`, `stop_limit_waiting_trigger`, `limit_waiting_bar_evidence`, `not_reached`) | **Verified** (`test_wld_replay_reservation_retention_classification_and_dedup`) |
| `1.05` | Transactional fill reservation assertion (`P0`) | `c05_shadow.py`: `open_or_fill_position(..., require_active_reservation=...)` asserts `ACTIVE` reservation, positive risk, and matching `cluster_id`/`conflict_group` inside SQLite tx | **Verified** (`test_shadow_fill_enforces_active_reservation_inside_transaction`) |
| `1.06` | Accurate committed/available capacity (`P0`) | `c05_state_store.py`: `get_portfolio_risk_summary()` distinguishes `committed_position_risk_usd`, `working_order_risk_usd`, `active_portfolio_risk_usd`, `available_portfolio_risk_usd` (aggregate + per-cluster) | **Verified** (WP1 & lifecycle tests) |
| `1.07` | Cluster/conflict metadata consistency (`P1`) | `c05_state_store.py`: `reserve_portfolio_risk()` refreshes `exposure_lineage_id`/`cluster_id`/`conflict_group` on `ON CONFLICT`; `revise_plan_in_place()` syncs reduced working-order risk; `fork_plan_with_position_continuity()` releases parent working-order reservation when `open_pos is None` | **Verified** (WP1 & reliability tests) |
| `1.08` | Blocked fills misclassified (`P0`) | `c05_decision_evidence.py`: explicit `ACTION_TO_DECISION_KIND` map (`FILL_BLOCKED_* -> 'fill_blocked'`, never `'sim_fill'`) | **Verified** (`0` bogus `sim_fill` rows in WLD replay) |
| `1.09` | Deferred reprices misclassified (`P1`) | `c05_decision_evidence.py`: `ELASTIC_REPRICE_DEFERRED -> 'reprice_deferred'` (never `'material_revision'`) | **Verified** (`0` bogus `material_revision` rows in WLD replay) |
| `1.10` | Unchanged event spam (`P1`) | `c05_runtime.py` + `c05_worker.py` + `c05_decision_evidence.py`: per-episode latching on `working_order:{pid}` (`episode_duplicate` flag) for `FILL_BLOCKED_*` & `ELASTIC_REPRICE_DEFERRED`, plus `CONFIRMATION_RECOVERED` transition | **Verified** (`<=1` evidence row per unchanged episode) |
| `1.11` | Verify existing partial-fill (`RC5-P01`) & BBO freshness (`RC5-P02`) (`P0`) | Preserved `d9c189e` fixes (`positions.notional_usd` & strict positive integer BBO timestamp checks) intact | **Verified** (`test_rc5_patch_w1.py` 100% passing) |
| `1.12` | Integrated transaction verification (`P0`) | `test_rc6_integrated_verification.py` + existing `test_rc5_patch_*.py` & `test_rc5_reliability.py` | **Verified** |

### WP2 — Runtime Reliability & Intelligent Acquisition
| ID | Requirement | Implementation (Files & Symbols) | Verification & Status |
|---|---|---|---|
| `2.01` | Missing index redundant REST feedback (`RED-01`, `P0`) | `c05_runtime.py`: `ingest_tick()` preserves fresh `index`/`index_available_ms`, added `poll_native_premium_index()`; `c05_worker.py`: removed `missing_idx` from `bookTicker` loop, polls `/fapi/v1/premiumIndex` on independent 45s timer | **Verified** (`test_red01_decoupled_premium_index_and_red05_rolling_budget_renewal`) |
| `2.02` | Missing WS candle subscriptions (`RED-02`, `P0`) | `c05_runtime.py`: `discover_strategy_dependencies()` includes all `ARMED`/`ENTRY_ELIGIBLE`/`SIM_ORDER_SUBMITTED` passive limits in `passive_bar_symbols` (`@kline_1m`) | **Verified** (`test_tiered_ws_streams_dynamic_sub_diff_and_mark_price_frame`) |
| `2.03` | Unnecessary WS reconnects (`RED-03`, `P1`) | `c05_worker.py`: `BinanceBookTickerWS.build_stream_diff_commands()` sends Binance JSON `SUBSCRIBE`/`UNSUBSCRIBE` over active socket + handles control acks (`0` socket teardown) | **Verified** (offline unit); **Live soak pending** |
| `2.04` | Unnecessary L2 polling (`RED-04`, `P1`) | `c05_runtime.py`: `l2_marketable_symbols` restricts L2 polling to `OPEN` positions, explicit L2 metric dependencies (`l2.rt_slippage_bps`/`snapshot.depth_impact_bps`), and marketable active orders (excludes unfilled passive limits) | **Verified** |
| `2.05` | Lifetime REST cap (`RED-05`, `P0`) | `c03_acquisition.py`: rolling `SharedLedger` (`rolling_attempt_window_s=3600`, `max_attempts_per_window=300`, `daily_max_attempts=2400`) + non-permanent `BudgetExhausted` in `C03BoundedClient` + seamless upgrade from legacy `2000/2000` ledgers | **Verified** (`test_red01_decoupled_premium_index_and_red05_rolling_budget_renewal`) |
| `2.06` | Excessive `bookTicker` bandwidth (`RED-06`, `P0`) | `c05_runtime.py` + `c05_worker.py`: maturity-tiered WS (`@markPrice@1s` for `MONITOR_ONLY`, far-from-entry `ARMED`, and passive BTC/ETH benchmarks; `@bookTicker` ONLY for active/near-entry execution and `OPEN` positions) | **Verified** (offline tiering + frame ingest); **Multi-hour live RX measurement pending** |
| `2.07` | Default WS enablement (`P0`) | `c05_worker.py`: WS enabled by default whenever `--enable-public-network` is set (`--disable-ws` opt-out); `install_release.py` launcher updated | **Verified** |
| `2.08` | Abrupt worker termination (`P0`) | `c05_worker.py`: `SIGINT`/`SIGTERM`/`SIGBREAK` handlers + persisted `worker_lifecycle_heartbeat` unclean-exit detection | **Verified** (`test_wp6_latency_breakdown_and_unclean_exit_heartbeat_diagnostics`) |
| `2.09` | Investigate exact termination cause (`P0`) | **Root Cause Identified from Host Forensics:** Correlating `c05_worker.log` death timestamps (`PIDs 4032, 20708, 19216, 12096, 15748, 3748`) with `OpenBot\logs\trace.ndjson` turn completions (`17:54:55Z`, `18:11:23Z`, `18:44:56Z`, `19:02:26Z`) proved that launching `start_c05_worker.cmd` inside an OpenBot agent turn binds child processes to the turn/provider Job Object (`TerminateProcess` on turn/idle exit), whereas Collector V4 (`OpenBot-CollectorPlugin-V1`, `PPID 2460` `svchost.exe`) survived continuously via Windows Task Scheduler | **Diagnosed & Resolved** via `register_c05_windows_task.ps1` |
| `2.10` | Host-compatible independent supervision (`P0`) | `payload/runtime/register_c05_windows_task.ps1` (per-user Windows Scheduled Task, `-MultipleInstances IgnoreNew`, `-RestartCount 999`, `-AtLogOn`, dry-run default unless `-Apply`, mirrors Collector V4) | **Implemented**; host registration deferred pending authorization |
| `2.11` | Recovery watermarks & unresolved gaps (`P0`) | `c05_runtime.py` + `c05_worker.py`: preserves `last_seen_ms` / `unresolved_recovery_intervals` until verified resolved; retries periodically | **Verified** |
| `2.12` | Decision-aware cadence (`P1`) | Tiered WS (`@markPrice@1s` vs `@bookTicker`) + existing `TIER_INTERVAL_S` adaptive loop | **Verified** |
| `2.13` | Local benchmark shock fallback (`P1`) | `c05_runtime.py`: `local_benchmark_move_bps()` reads local Collector V4 `benchmark` (`1m`) / `flow` (`5m`) at `0 MB` network; wired into `recover_if_gap()` | **Verified** |
| `2.14` | Incomplete shock evidence not zero movement (`P1`) | `c05_worker.py`: `recover_if_gap()` & `enqueue_tier2_for_host()` emit `None` + `'unavailable (incomplete_coverage)'` instead of `+0.0 bps` | **Verified** (`test_incomplete_coverage_shock_never_reports_zero_bps`) |
| `2.15` | Coordinated source selection (`P1`) | V4 local WAL → native `market_cache_v2.sqlite` → tiered WS → rolling REST fallback | **Verified** |

### WP3 — Collector V4 Intelligence Utilization
| ID | Requirement | Implementation (Files & Symbols) | Verification & Status |
|---|---|---|---|
| `3.01` | Price-level buy/sell utilization (`P1`) | `analytical_microstructure.py`: `_parse_v4_levels()`, `v4_footprint_imbalance()`; `collector_v4.py`: `summarize_window()` attaches `footprint_imbalance_summary` & `hvns`/`lvns` | **Verified** (unit + live `collector_v4.sqlite3` `38.2 ms`) |
| `3.02` | Historical profile analysis (`P1`) | `collector_v4.py`: `summarize_window()` exposes `first_open_display`, `last_close_display`, `high_display`, `low_display`, `hvns`, `lvns`; `analytical_microstructure.py`: `v4_composite_auction()` | **Verified** |
| `3.03` | POC/value-area migration (`P1`) | `analytical_microstructure.py`: `poc_migration_velocity()` + `v4_composite_auction()` (`va_overlap_pct`, `poc_shift_bps`) | **Verified** |
| `3.04` | Composite auction structure (`P1`) | `analytical_microstructure.py`: `v4_composite_auction()` (composite POC/VAH/VAL/HVNs/LVNs + consecutive closes above VAH / below VAL vs test-and-reject) | **Verified** |
| `3.05` | Footprint imbalance (`P1`) | `analytical_microstructure.py`: `v4_footprint_imbalance()` (buy/sell ratio levels + stacked clusters, explicitly stamped `aggregate_window_footprint_not_tick_sequence`) | **Verified** |
| `3.06` | Extreme-price aggression & potential absorption evidence (`P1`) | `analytical_microstructure.py`: `v4_extreme_price_aggression()` (top/bottom band share & delta paired with close location; objective patterns only, never asserts proven absorption) | **Verified** (HYPE `68.10` test + live V4) |
| `3.07` | Delta displacement (`P1`) | `collector_v4.py` + `c05_runtime.py`: fixed dead `first_open_display`/`last_close_display` & `lvns` wiring in `summarize_window()` so `v4.delta_displacement` and `v4.lvn_proximity_bps` now populate live | **Verified** |
| `3.08` | Historical flow persistence (`P1`) | `analytical_microstructure.py`: `v4_flow_persistence()` (sign streak, positive/negative share, early-vs-recent shift, participation acceleration ratio) | **Verified** |
| `3.09` | One-minute benchmark (`P1`) | `collector_v4.py`: `query_benchmark_summary()` (`lane='benchmark'`, `1m` BTC/ETH, `ok`/`partial`/`unavailable` honest status) | **Verified** against live `collector_v4.sqlite3` (`332.9 ms`) |
| `3.10` | Daily lineage (`P1`) | `collector_v4.py`: `query_daily_continuity()` (`lane='daily'` + `daily_lineage` multi-day composite auction) | **Verified** against live `collector_v4.sqlite3` (`245.0 ms`) |
| `3.11` | Independent collector-driven discovery (`P1`) | `collector_v4.py`: `scan_flow_anomalies()` (single indexed read-only SQL scan across `flow_rows`, zero `levels_blob` decoding, ranks positive/negative delta, flow-price divergence, and participation) | **Verified** against live `collector_v4.sqlite3` (`315.1 ms`, 144 active symbols) |
| `3.12` | Metric semantics, quality, aggregation & freshness contracts (`P1`) | Explicit `epistemic_basis`, `quality`, `limitations`, short-lived `?mode=ro` WAL connections | **Verified** |
| `3.13` | Efficient reusable analytical interfaces (`P1`) | Exposed cleanly via existing `v4_primitives` in `c03_research.py` / `c03_mcp.py` and `refresh_v4_symbol()` in `c05_runtime.py` (`v4.imbalance_net`, `v4.low_extreme_delta_fraction`, `v4.high_extreme_delta_fraction`) | **Verified** |
| `3.14` | Selective visualizations (`P2`) | Updated `openbot-visual-structure-analyst/SKILL.md` & `VISUAL_ANALYST_SKILL.md` for selective footprint/profile chart usage only when visually warranted | **Verified** |
| `3.15` | Pending Collector V4 patch `95ddcc2` (`P2`) | **Explicitly Deferred** from RC6 code release per scope boundary (live Collector V4 daemon runs `collector-plugin 0.1.0` healthy at `0` quarantines; `95ddcc2` deployment scheduled separately in routine V4 maintenance window) | **Documented & Deferred** |

### WP4 — Professional Research & Strategy Construction
| ID | Requirement | Implementation (Files & Symbols) | Verification & Status |
|---|---|---|---|
| `4.01`–`4.04` | C01–C03 freshness, competing hypotheses, independent V4 discovery, material alternatives (`P1`) | `SKILL.template.md`, `openbot-integrated-market-research/SKILL.md`, `c03_research.py`, `c03_mcp.py` (`v4_primitives` extensions) | **Verified** (contract & tool tests); live run qualification pending |
| `4.05` | C04 acquisition accounting (`P1`) | `c04_tool.py`: raised `native_max_attempts` default `50 -> 120` | **Verified** |
| `4.06` | C04 automatic revision publication (`P0`) | `c04_handover.py`: `normalize_prior_revisions()` + optional `prior_revisions_by_id` validation; `c04_tool.py`: auto-bumps revisions against `intelligence_state.json` before `validate_draft` & `write_bundle` | **Verified** (`test_c04_auto_revision_bump_and_zero_extra_spread_equivalence`) |
| `4.07` | Numeric validation precision (`P1`) | `c04_handover.py`: `_binding()` bounded display-rounding tolerance `max(rel, 1e-5)` (`0.1 bps`) | **Verified** |
| `4.08` | Null/zero semantics (`P1`) | `c04_economics.py`: `reference_friction()` treats `extra_spread_bps == 0.0` as null/no-double-count while still rejecting `> 0.0` when `slippage_includes_spread=True` | **Verified** |
| `4.09` | Conditional two-sided opportunities (`P1`) | Preserved/aligned `two_sided` dual-scenario validation in `c04_handover.py` and documented in `C04_SKILL.template.md` & `openbot-opportunity-research/SKILL.md` | **Verified** |
| `4.10`–`4.19` | C05 semantic fidelity, capability discoverability, closed-bar discipline, windows, entry vs confirmation separation, clocks, elastic R-guard, `consecutive_bars` AST (`P1`) | `c05_compiler.py` (`render_capability_reference_card()`, `check_c04_semantic_fidelity()`, `compile_batch()` batch warnings), `c05_semantics.py` (compile-time elastic R-guard check), `c05_schema.py` + `c05_engine.py` + `c05_runtime.py` (`consecutive_bars` + closed-bar invalidation protection against intrabar wicks) | **Verified** (`test_link_closed_bar_invalidation_fidelity_and_wick_survival`, `test_compiler_catches_entry_band_conflation_and_elastic_r_guard_conflict`) |
| `4.20` | Skills/prompts/tools/runtime alignment (`P1`) | All 5 skills + root templates + `render_host_prompt()` aligned to `1.4.0-rc6` | **Verified** |

### WP5 — Worker Autonomy, Consultation & Portfolio Intelligence
| ID | Requirement | Implementation (Files & Symbols) | Verification & Status |
|---|---|---|---|
| `5.01`–`5.02` | Routine failed-reprice auto-hold & unchanged defer dedup (`P1`) | `c05_runtime.py`: routine R-guard/stale-BBO/risk-cap deferrals hold resting limit (`wake_on_reprice_defer=False`) and deduplicate unchanged episodes via `last_reprice_defer_sig` | **Verified** (WLD replay) |
| `5.03` | Temporary confirmation contradiction handling (`P1`) | `c05_runtime.py`: `contradiction_reassess_ms` persistence gate + deterministic recovery (`CONFIRMATION_RECOVERED`) | **Verified** |
| `5.04` | Strategy-specific consultation persistence/materiality (`P1`) | `worker_autonomy` (`contradiction_reassess_ms`, `wake_on_reprice_defer`) + `wake_triggers.adaptive_cooldown_ms` | **Verified** |
| `5.05` | Obsolete in-flight consultations (`P1`) | `c05_state_store.py`: `_cancel_obsolete_host_requests_unlocked()` called atomically on every terminal `transition_plan()` and handover supersession (`status='cancelled_obsolete'`, unbilled budget released) | **Verified** (`test_intelligent_cross_run_reconciliation_and_obsolete_hreq_cancel`) |
| `5.06` | Duplicate budget reservations (`P1`) | `c05_worker.py`: `enqueue_tier3_for_host()` & `tier2_shock` routing check active request BEFORE reserving budget | **Verified** |
| `5.07` | Expired/interrupted request reconciliation (`P0`) | `c05_worker.py`: reconciles stale claims and expires past-deadline requests immediately on `worker_start` and every tick | **Verified** |
| `5.08` | Sufficient consultation evidence (`P1`) | `c05_runtime.py`: `prepare_async_consultation()` includes `original_thesis`, `evaluated_metrics`, `benchmark_context`, `portfolio_risk_capacity` (committed/working/available), `decision_authority` | **Verified** |
| `5.09` | Dependency-aware shock routing (`P1`) | `c05_runtime.py` + `c05_worker.py`: preserves `low_idiosyncratic` filtering + V4-backed honest coverage status | **Verified** |
| `5.10` | `MONITOR_ONLY` promotion/reassessment gates (`P1`) | `c05_runtime.py`: gates `MONITOR_ONLY` wakes against authored `confirmation_expr` (`mconf_val is not False` / `require_confirmation_true`) | **Verified** |
| `5.11`–`5.13` | `snapshot.oi_change_pct`, `snapshot.funding_rate_bps`, `l2.rt_slippage_bps` (`P1`) | `c05_compiler.py` + `c05_runtime.py` (`discover_strategy_dependencies()` + `V2MetricView.metric()`) | **Verified** (`test_new_primitives_oi_funding_l2_and_consecutive_bars`) |
| `5.14` | Competing-entry priority (`P1`) | `c05_compiler.py` batch warning for missing/duplicate `priority_rank` + `PortfolioCoordinator.resolve_competing_entries()` | **Verified** |
| `5.15`–`5.16` | Intelligent cross-run reconciliation & position preservation (`P0`/`P1`) | `c05_state_store.py`: `commit_handover_plans()` reconciles by open-position continuity (unconditional retain), explicit carryover, thesis identity, timeframe/book distinction (retains compatible distinct-timeframe thesis), direction/conflict, and suspend/reject disposition | **Verified** (`test_intelligent_cross_run_reconciliation_and_obsolete_hreq_cancel`) |
| `5.17` | Adaptive authority & fallback (`P1`) | Preserved deterministic fallbacks + routine Tier 1 authority | **Verified** |
| `5.18` | Full simulated lifecycle qualification (`P0`) | `test_complete_end_to_end_simulated_trade_lifecycle` (`ARMED -> SIM_ORDER_SUBMITTED -> SIM_PARTIAL_FILL -> SIM_POSITION_OPEN -> funding -> PARTIAL_EXIT + MOVE_PROTECTION -> SIM_CLOSED`) | **Verified offline**; live shadow fills pending market triggers |

### WP6 — Efficiency & Observability
| ID | Requirement | Implementation (Files & Symbols) | Verification & Status |
|---|---|---|---|
| `6.01`–`6.02` | Compact capability visibility & selective evidence context (`P1`) | `c05_compiler.py`: `render_capability_reference_card()` (~20 compact lines) + `compact_compilation_opportunity()`; `c05_worker.py`: compact JSON serialization (`separators=(',', ':')`) in `c05_compile` prompt | **Verified** |
| `6.03` | C04 validation/tool latency (`P1`) | Reduced friction via `rel_tol=1e-5`, `0.0` extra spread equivalence, auto-revision bump, `native_max_attempts=120` | **Verified** |
| `6.04` | Investigate actual host token/USD availability (`P1`) | **Investigated on Host:** OpenBot's Electron IPC `agent:get-usage` is internal to the host UI and is NOT exposed to agents via environment variables, webhook payloads, or CLI hooks. System honestly records `usage_source='unavailable_from_openbot_host'` and `null` tokens/USD unless `--usage-file` is explicitly supplied — **zero fabricated numbers** | **Investigated & Documented** |
| `6.05` | Consistent consultation latency definitions (`P1`) | `c05_worker.py`: `latency_breakdown_ms` (`queue_latency_ms`, `processing_latency_ms`, `application_latency_ms`, `total_latency_ms`) | **Verified** |
| `6.06`–`6.08` | Integrated bandwidth, cache/network/retry distinction, outcomes telemetry (`P1`) | `c05_worker.py`: per-stream WS counters (`frames`, `kline`, `markPrice`, `dynamic_sub_updates`, `reconnect_count`, `bytes`) + `bandwidth_24h` + accurate `decision_evidence` enum classification | **Verified** |
| `6.09` | Termination diagnostics (`P1`) | `c05_worker.py`: `worker_lifecycle_heartbeat` & `previous_worker_unclean_exit` log event | **Verified** |
| `6.10` | Thread identity & request provenance (`P2`) | `c05_worker.py`: `request_provenance` (`request_id`, `kind`, `claimant`, `thread_id`) | **Verified** |
| `6.11` | Release/skill/schema/config consistency (`P1`) | `1.4.0-rc6` across `install_release.py`, all 5 skills + templates, `INSTALLED_MANIFEST.json`, `SHA256SUMS.txt` | **Verified** |
| `6.12` | Explicit fee assumptions (`P2`) | `fee_assumptions: {'fee_source': 'assumed_config', 'verified_account_fees': None}` (unverified fee tier explicitly disclosed) | **Verified** |

### WP7 — Verification (`7.01`–`7.16`)
- **Completed Offline / Replay / Live-Read / Isolated-Install:** `7.01`, `7.02`, `7.03`, `7.04` (offline multi-run auto-bump), `7.05`, `7.06`–`7.08` (RC5 case replays + live V4 discovery scan), `7.12` (offline gaps & stale responses), `7.14` (complete portable + Windows pytest suite & isolated `install_release.py` verification).
- **Pending Live Qualification (Post-Review):** `7.09` (live consultation value/timing), `7.10` (sustained multi-hour `--enable-ws` soak), `7.11` (live OpenBot reload survival under Windows Scheduled Task), `7.13` (multi-hour integrated live bandwidth/latency measurement), `7.15` (12–15h extended shadow run), `7.16` (independent Gemini review before operational acceptance).

---

## 3. Before-and-After Case Comparisons (RC5 Baseline vs. RC6)

| RC5 Case | RC5 Baseline Observed Behavior | RC6 Corrected & Enhanced Behavior (Verified) |
|---|---|---|
| **`WLDUSDT`** | Shallow `revise_plan` crashed PID `10376` (`KeyError: 'region_low'`); `allow_elastic_repricing=true` looped `21×` `ELASTIC_REPRICE_DEFERRED` (misclassified as `material_revision`); mixing entry band into `confirmation_expr` caused `139×` false `FILL_BLOCKED` (misclassified as `sim_fill`) + redundant `hreq-20704af2`; `$220` reservation stuck `RELEASED` while live. | Shared `merge_plan_updates` preserves all sibling keys (0 crashes); compiler rejects impossible elastic R-guard & entry-band conflation at compile time; routine defer auto-holds resting limit (`0` LLM wakes); `$220` working-order reservation stays `ACTIVE` continuously; `0` bogus `sim_fill`/`material_revision` rows; `<=1` evidence row per unchanged episode. |
| **`LINKUSDT`** | C04 specified **closed `1H` bar** (`7.8388`), but C05 compiled `live.last`; killed permanently on a **1.66-bp** (`7.8375`) intrabar wick. | Compiler flags `closed_bar -> live.last` without `semantic_override_reason`; closed-bar `bar.close('1h') < 7.8388` survives the `7.8375` intrabar wick (Tier 1 honors closed-bar semantics without spot-wick bypass) and invalidates only on an actual closed `1H` bar `< 7.8388`. |
| **`HYPEUSDT`** | Missed `68.10` buyer absorption structurally (`v4.delta_displacement` & `v4.lvn_proximity_bps` dead due to missing `summarize_window` display fields); RC4 `hreq-fdb6e0e5` ran `105.7s` after cancellation; `priority_rank=None`. | `summarize_window` now populates `first_open_display`, `last_close_display`, `hvns`/`lvns`, `footprint_imbalance_summary`, and `extreme_aggression_summary` (detecting low-extreme buy aggression + upper-half close objectively); terminal transition cancels pending `hreq` atomically (`cancelled_obsolete`); compiler warns on missing `priority_rank`. |
| **`1000PEPEUSDT` & `MONUSDT`** | Core OI (`+14.64%`), funding (`-0.0436%/8h`), and `$50k RT < 25 bps` L2 gates impossible to encode in AST. | Evaluable directly via `snapshot.oi_change_pct`, `snapshot.funding_rate_bps`, and `l2.rt_slippage_bps` (fail-closed `None` when L2 depth is uncovered; `$50k` L2 polled ONLY for plans declaring L2). |
| **`TRUMPUSDT` & `AAVEUSDT`** | RC4 zombie `TRUMPUSDT` (`MONITOR_ONLY`) stayed live alongside RC5 `SUSPENDED`, firing `hreq-778e29fc` and consuming `shock-rev-2` routing; duplicate RC4+RC5 `AAVEUSDT` across conflicting clusters. | Intelligent cross-run reconciliation supersedes RC4 `TRUMPUSDT` (cancelling pending `hreq`s atomically) and duplicate `AAVEUSDT`, while preserving existing `OPEN` simulated positions and distinct-timeframe compatible theses (`4h` swing + `15m` tactical). |
| **`ETHUSDT` & `shock-rev-2`** | `ETHUSDT` missed-move cancel worked cleanly; `shock-rev-2` emitted blind `+0.0 bps` during REST lockout (`2,000/2,000` lifetime cap). | Renewable rolling REST budget replaces permanent `2,000` lockout; local Collector V4 `benchmark` (`1m`) / `flow` (`5m`) provides `0 MB` shock fallback; incomplete coverage emits `None` / `unavailable (incomplete_coverage)` rather than `+0.0 bps`. |

---

## 4. Measured Performance & Explicit Evidence Limitations

### Measured Local Collector V4 Read-Only Timings (`C:\OpenBotCollectorV4\data\collector_v4.sqlite3`, 283,570 flow rows / 101,671 profile rows)
- `scan_flow_anomalies` (4h window, full 517-symbol SQLite scan, 144 active `>=$1M` symbols): **`315.1 ms`**, `0 MB` network.
- `summarize_window(lane='profile', detail=True, ETHUSDT)`: **`38.2 ms`**, `0 MB` network (returns POC/VAH/VAL, 8 LVNs, footprint imbalance, extreme aggression).
- `query_daily_continuity(BTCUSDT, days=7)`: **`245.0 ms`**, `0 MB` network.
- `query_benchmark_summary(BTCUSDT/ETHUSDT, 1h 1m lane)`: **`332.9 ms`**, `0 MB` network.

### Explicit Evidence Limitations (Honest Disclosure)
1. **Host LLM Token/USD Billing:** OpenBot host does not expose provider token counts or USD billing to agents (`usage_source: "unavailable_from_openbot_host"` unless `--usage-file` is passed). Never fabricated.
2. **Binance Account Fee Tier:** `verified_account_fees` remains `null`; all economics use `fee_source: "assumed_config"` (`2 bps` maker / `5 bps` taker).
3. **Sustained Multi-Hour WS Bandwidth:** Short-window RC5 observations (`6.58 min`, `55.6 MB/hr` -> `~667 MB/12h` projection) are not a sustained forecast guarantee; actual RC6 `<5 MB/hr` and `<50 REST attempts/hr` optimization targets must be measured during the pending multi-hour live shadow soak.
4. **Live Simulated Fills:** End-to-end fill/funding/TP1/BE/close lifecycle is now thoroughly verified in offline replay (`test_complete_end_to_end_simulated_trade_lifecycle`), but `0` live shadow fills have occurred yet in live market operation.
5. **Collector V4 Commit `95ddcc2`:** Explicitly deferred from RC6 code release; schedule separately in routine V4 maintenance window.

---

## 5. Installation, Supervision, Rollback & Pending Live Qualification Plan

### Clean Installation / Upgrade (Only After Independent Review & Authorization)
```powershell
python openbot-c01-c05\install_release.py `
  --root "<JACKAL_RESEARCH_ROOT>" `
  --previous-settings "<JACKAL_RESEARCH_ROOT>\settings.1.4.0-rc5.json" `
  --collector-v4-path "C:\OpenBotCollectorV4\data\collector_v4.sqlite3"
```
- Verify output confirms `"version": "1.4.0-rc6"` and `"execution_authorized": false`.
- Register the 5 generated skills in OpenBot for Jackal.
- Preview Windows Task Scheduler supervision (dry-run first, then `-Apply`):
```powershell
powershell -ExecutionPolicy Bypass -File "<JACKAL_RESEARCH_ROOT>\releases\1.4.0-rc6\runtime\register_c05_windows_task.ps1" `
  -LauncherPath "<JACKAL_RESEARCH_ROOT>\c05\start_c05_worker.cmd" -Apply
```

### Safe Rollback to `1.4.0-rc5` (`d9c189e94f6bc3a5e5d339464ce069246930e59d`)
1. Stop the scheduled task (`Stop-ScheduledTask -TaskName "OpenBot-Jackal-C05-Worker"`).
2. Backup `c05.sqlite3` (including `-wal`/`-shm`) using SQLite online backup before switching.
3. Point `start_c05_worker.cmd` and Jackal's OpenBot skill bindings back to `releases/1.4.0-rc5/` and `settings.1.4.0-rc5.json`. (SQLite schema is strictly additive/backward-compatible; no destructive table drops were introduced.)

### Pending Live Qualification Plan (Post-Review)
1. **Gate 1 — Consecutive Automatic C01–C05 Runs:** Execute 2 consecutive runs verifying `rev 1 -> rev 2` auto-publication (`0` manual edits, `0` C04 `BudgetExhausted` misses), semantic fidelity (`bar.*` on `closed_bar` theses, `v4.*`/`snapshot.*`/`l2.*` usage where thesis-relevant), and intelligent cross-run reconciliation.
2. **Gate 2 — Initial 2–3 Hour `--enable-ws` Soak:** Measure actual total WS+REST RX (target `<5 MB/hr`), REST attempts (target `<50/hr`), `@kline_1m` + `@markPrice@1s` frame flow, `0` self-induced WS reconnects, `0` unhandled exceptions, and worker survival across an OpenBot reload under Windows Task Scheduler.
3. **Gate 3 — Extended 12–15 Hour Shadow Monitoring:** After Gate 2 passes, run 12–15h continuous shadow monitoring auditing bandwidth, latency breakdown, consultation value/timing, recovery continuity across a controlled sleep/disconnect, and simulated execution telemetry. Maintain `execution_authorized = false` throughout.

---

## 6. Independent Gemini Verification — Pre-Install Corrective Patch (`RC6-V01`–`RC6-V10` & Windows Safeguards)

Following independent Gemini verification (CONDITIONAL GO on `1e92dda0ac2fbbd7734e799f6b7c58cd3bbd3802`), every confirmed finding `RC6-V01`–`RC6-V10` and the Windows supervision safeguards were resolved in a single focused corrective patch while preserving release version `1.4.0-rc6` and `execution_authorized = false`:

| Finding | Confirmed Defect | Corrective Implementation | Verification Evidence |
|---|---|---|---|
| **`RC6-V01`** | `.pytest_cache` leaked into `INSTALLED_MANIFEST.json` & `SHA256SUMS.txt`, breaking clean-checkout `verify_bundle()` | Added `_TRANSIENT_DIR_PARTS` / `_is_package_release_file()` filter in `install_release.py` (`verify_bundle()`); rebuilt `INSTALLED_MANIFEST.json` (`164` entries) and `SHA256SUMS.txt` (`170` entries) excluding `.pytest_cache`, `__pycache__`, `*.pyc`, `.DS_Store`, and host-local `c05_real/` | `test_v01_transient_caches_excluded_from_release_filter_and_manifests` + **fresh `git clone` clean-checkout** `install_release.py` fresh & RC5→RC6 upgrade installs passed |
| **`RC6-V02`** | Single rolling REST budget allowed normal polling to exhaust capacity needed by open-position protection/recovery | Added priority-aware rolling budgets (`normal` / `critical` / bounded `emergency` with 5s backoff) + `budget_status()` degraded reporting in `c03_acquisition.py` (`SharedLedger`, `C03BoundedClient`, `public_client`); wired priority routing & emergency protective fallback into `c05_runtime.py` & `c05_worker.py` (normal capped at 80%, 20% critical reserve protected, bounded emergency tier still obeys exchange 429/418 denials & never fabricates evidence) | `test_v02_priority_rolling_budget_protects_open_position_and_emergency_tier` (exhausts normal budget, proves open-position `SOLUSDT` acquires while pre-entry `LINKUSDT` blocks, verifies emergency backoff/cap & `degraded=True`) |
| **`RC6-V03`** | Failed `premiumIndex`, `funding`, `klines`, `OI`, `OI hist`, `L2`, and `rest_tick` polls did not record failure timestamps, causing tight retry loops during outages | Added `_acq_can_attempt` / `_acq_record_attempt` bounded exponential backoff in `c05_worker.py` distinguishing `last_attempt_ms` from `last_success_ms` across all 7 REST pathways, plus exponential failure backoff in `SharedEvidenceHub.refresh_funding_info()` | `test_v03_acquisition_failure_backoff_across_rest_pathways` (proves `0` immediate retries during outage, distinct attempt vs success timestamps, clean recovery after backoff) |
| **`RC6-V04`** | `render_capability_reference_card()` & C05 skill advertised unsupported `bar.volume` (and `30m` closed bars) | Replaced `bar.volume` with supported `bar.base_volume`, `bar.quote_volume`, `bar.trade_count`, `bar.taker_buy_share`, `bar.taker_delta`; aligned closed-bar lanes to `1m|5m|15m|1h|4h|1d` across `c05_compiler.py` and `openbot-strategy-compilation/SKILL.md` | `test_v04_advertised_capabilities_match_schema_and_runtime_and_no_basis_health` (automated regex audit of every advertised capability token against `CATALOG \| V2_EXTRA_CAPABILITIES`) |
| **`RC6-V05`** | `consecutive_bars` schema/docs vs runtime mismatch (accepted metrics runtime silently returned `None` on) | Added canonical `supports_consecutive_bars()` in `c05_schema.py` rejecting unsupported point-in-time/OI metrics (`live.*`, `snapshot.*`, `l2.*`, `plan.*`, `math.oi_change_fraction`) with `structurally_unsupported` repair guidance; extended `V2MetricView.consecutive_bars()` & `discover_strategy_dependencies()` to support ALL `bar.*`, closed-bar `math.*`, and windowed `v4.*` (fixing `ingest_v4_metrics` `'15m'` flow vs profile lane routing too) | `test_v05_consecutive_bars_supported_and_unsupported_temporal_consistency` |
| **`RC6-V06`** | `@bookTicker` overwrote `mark=mid` and refreshed mark timestamps; mark-only ticks synthesized `bid`/`ask` | Removed `mark=mid` in `BinanceBookTickerWS.process_frame()`; tracked independent `bbo_genuine`/`bbo_observation_ms`/`bbo_available_ms`/`bbo_source`, `mark_genuine`/`mark_observation_ms`/`mark_available_ms`/`mark_source`, and `index_observation_ms`/`index_available_ms`/`index_source` in `ingest_tick()`, `V2MetricView.metric()`, `evidence_freshness()`, and elastic reprice BBO freshness checks | `test_v06_market_data_source_integrity_mark_index_and_bbo` |
| **`RC6-V07`** | OI % change sliced raw array index `ois[-(n_len+1)]` ignoring actual observation timestamps and internal gaps | Unified `SharedEvidenceHub.resolve_oi_lookback()` across dependency discovery and `V2MetricView`; matched `base_oi` by actual timestamp (`obs - target_window_ms`) and rejected materially gapped/irregular/stale OI series (`None`) | `test_v07_oi_temporal_window_alignment_and_gap_rejection` |
| **`RC6-V08`** | `snapshot.depth_impact_bps` and `l2.rt_slippage_bps` stamped decision time `t` instead of actual L2 timestamps; static `limit=50` | Added `latest_l2_record()` returning actual `observation_end_ms`/`available_ms`/`delivery_latency_ms`/`source_lineage`; added bounded selective deeper L2 escalation (`50 -> 100 -> 500`) ONLY when declared strategy notional is uncovered or explicit `depth_limit` is declared | `test_v08_l2_actual_timestamps_and_selective_deeper_acquisition` |
| **`RC6-V09`** | `c04_tool.py call validate_draft` omitted prior-revision check and `write-bundle` silently caught corrupted `intelligence_state.json` | Added `_extract_prior_revisions_strict()` in `c04_tool.py` wired into `C04Workspace(prior_revisions_by_id=...)` so BOTH `validate_draft` and `write-bundle` enforce identical prior-revision rules and surface corrupted/unreadable prior state explicitly | `test_v09_c04_prior_revision_validation_and_corrupted_state_surfacing` |
| **`RC6-V10`** | Needed worker-driven `step_tick()` lifecycle test with protective stop; `c03_tool.py` still exposed `basis_health`; stale `1.4.0-rc5` strings; misleading footprint wording; portable vs host-fixture test reporting | Added `test_v10_full_worker_step_tick_simulated_lifecycle_with_protective_stop` (driven strictly via `step_tick()` through `SIM_ORDER_SUBMITTED -> SIM_POSITION_OPEN -> PARTIAL_EXIT + MOVE_PROTECTION -> stop_exit -> SIM_CLOSED`); hid `HIDDEN_COMPAT_TOOLS` (`basis_health`) in `c03_tool.py`; updated remaining `1.4.0-rc5 -> 1.4.0-rc6` version constants (`c03_mcp.py`, `c03_research.py`, `c04_orchestrator.py`, `research_session.py`, `payload/runtime/SKILL.template.md`); clarified horizontal same-level aggregated window profile wording (`aggregate_window_price_level_profile_not_tick_footprint`, `comparison_geometry='horizontal_same_price_level'`) | `test_v04_...`, `test_v10_...`, full suite run |
| **Windows Supervision** | `cmd.exe /c` quoting failed when BOTH launcher path and `--db` arg contained quotes/spaces; interactive console close risk | Updated `register_c05_windows_task.ps1` to use `cmd.exe /d /s /c "\"$resolvedLauncher\" $ExtraArgs"` + `-Hidden` + strict parameter validation + singleton (`-MultipleInstances IgnoreNew` + OS PID lock exit code 10) | `test_windows_scheduled_task_quoting_with_spaces_and_isolated_launcher` (dry-run + actual `cmd.exe /d /s /c` execution on paths with spaces & quoted `--db` args) |

### Portable vs. Host-Fixture Test Accounting (Final RC6 Candidate)
- **Complete `openbot-c01-c05/payload/tests` suite:** **`738 passed, 1 skipped, 27 subtests passed`** (`164.45s`), including **`25/25 passed`** in `test_rc6_integrated_verification.py` (14 WP1–WP6 tests + 11 `RC6-V01`–`RC6-V10` & Windows Scheduled Task corrective-patch regression tests).
- **Portable vs. host-fixture distinction:** All `738` passing tests run cleanly without private host operational data. The sole skipped test (`test_v13_wp1_foundation.py::test_15_rc3_baseline_files_remain_untouched`) skips cleanly (`1 skipped`) when the private host-only RC3 baseline `PACKAGE_SHA256SUMS.txt` is absent from the portable repository. Untracked local host fixture directory `openbot-c01-c05/payload/tests/fixtures/c05_real/` is preserved untouched and excluded from Git commits, manifests, and release verification.
- **Actual live qualification (still pending explicit deployment authorization):** OpenBot reload survival under Windows Task Scheduler, consecutive live C01–C05 runs, initial 2–3h `--enable-ws` soak, and extended 12–15h shadow monitoring.

---

## 7. Live Operational Corrective Patch (`WP1`–`WP8`, Post-`b7fc922`)

Initial live operation of `1.4.0-rc6` (`b7fc9228d88f15f10fefac0cf8a95018bc622f28`, `execution_authorized=false`) on Jackal exposed consultation lifecycle, webhook fan-out, reassessment scheduling, acquisition efficiency, and log-volume defects. All confirmed defect classes have been resolved in one coordinated corrective patch while preserving release version `1.4.0-rc6`, `execution_authorized=false`, and all previously verified `RC6-V01`–`RC6-V10` guarantees.

### 7.1 Confirmed Root Causes & Affected Source Pathways

1. **Guaranteed Post-LLM `data_freshness_failed` Rejections & Live Clock Skew (`WP1` / `WP5`):**
   - `c05_runtime.py`: `prepare_async_consultation()` snapshotted `data_freshness_ok=False` and still reserved consultation budget and enqueued `host_requests` even though `validate_6_fields()` unconditionally rejects `snap['data_freshness_ok'] is False` (8 of 9 live `data_freshness_failed` rejections had `snap_fresh=False` at dispatch; all 10 rejected requests billed `estimated_unmeasured_host`).
   - `c05_worker.py` (`run_once`, `recover_if_gap`) & `c05_runtime.py` (`poll_native_ticks`, `evidence_freshness`): `run_once()` passed the tick-start timestamp `now_start` (captured *before* a 7–11s offline gap recovery) into `poll_native_ticks(..., now_ms=now)` and `recover_if_gap(..., now_ms=now)`. Binance REST ticks returned current exchange `observation_end_ms` 4–12s ahead of stale `now_start`, producing negative `delivery_latency_ms` (`-4021` to `-12886 ms`, `clock_inconsistent=True`) on all 6 `MONITOR_ONLY` plans (`hreq-5c6cd604`..`hreq-cd4c6ca6`). Meanwhile, concurrent WebSocket frames ingested while recovery ran had `available_ms > now_start`, triggering `received_after_decision=True` on `WLDUSDT` (`hreq-4546f3f5`, `hreq-0cd8189c`, `hreq-711eaf96`).
2. **Open-Position `reassessment_deadline_reached` Re-Firing Loop (`WP2`):**
   - `c05_runtime.py` (`should_throttle_wake`): `prec['state'] not in OPEN_POSITION_STATES` bypassed ALL cooldown and episode deduplication for open positions. Overdue `WLDUSDT` (`simpos-52afd06617ec4b88`) re-fired 4 times in 2.5 minutes (`17:23:43`–`17:26:11 IST`) across rejected and `continue` responses until the 4th call returned `revise_plan`.
3. **One-Request-to-One-Webhook Fan-Out & Queued Empty Invocations (`WP3`):**
   - `c05_worker.py` (`enqueue_tier3_for_host`, `enqueue_tier2_for_host`, `enqueue_handover_for_host`): Dispatched one HTTP POST per enqueued row without tick-level or queue-level coalescing. Six simultaneously overdue `MONITOR_ONLY` plans at `17:24:08.640 IST` generated 6 simultaneous webhooks and queued redundant Thread 3 routine invocations that woke into an already-drained SQLite queue.
4. **Unadvanced Reassessment Schedules After `continue` (`WP4`):**
   - `c05_runtime.py` (`apply_response('continue')`, `Tier1Worker.step`): `continue` returned without recording a reassessment schedule, leaving `now >= clocks['reassessment_deadline_ts']` permanently true on every subsequent ~1.5s tick.
5. **Acquisition Budget Exhaustion (`normal`, `critical`, and `emergency`) (`WP5`):**
   - **`@markPrice@1s` vs. REST `bookTicker` feedback loop:** `c05_worker.py` (`run_once`) applied the global `decision_critical` interval (`1.5s * 1.5 = 2.25s`) to *all* 9 symbols, while `c05_runtime.py` (`ingest_tick(..., mark_index_only=True)`) skipped updating top-level `available_ms` when `bbo_genuine=True` and `avail - bbo_available_ms <= 5s`. This caused all 8 `@markPrice@1s` symbols to fail the 2.25s check and hammer REST `/fapi/v1/ticker/bookTicker` every ~2.3s (~208 calls/min), exhausting the 240/hr normal budget in **106 seconds** (`10:27:31` → `10:29:17 IST`).
   - **Open-position L2 polling storm:** `c05_worker.py` (`run_once`) polled `/fapi/v1/depth?symbol=WLDUSDT&limit=50` (~2,336 B/call) every 10 seconds at `priority='critical'` with `priority='emergency'` fallback even when `WLDUSDT` had no explicit L2 metric and was far from stop/target—burning all 60 critical attempts and 14 of 15 emergency attempts between `17:30:05` and `17:32:42 IST`.
   - **Misleading `status` bandwidth output:** `c05_worker.py status` omitted auto-discovery of `<db_dir>/bandwidth_ledger.sqlite3` and did not distinguish unavailable accounting from genuine zero consumption.
6. **Excessive Tick-by-Tick Log Volume & Missing Freshness Provenance (`WP6`):**
   - `c05_worker.log` accumulated 8,200 lines dominated by 7,007 `tier1_transition` lines (`5,843` × `MONITOR_ONLY_WAKE:reassessment_deadline_reached`, `604` × `MONITOR_ONLY_WAKE:trigger_expr_true`, `384` × `not_reached`) and 1,026 repeated `acquisition_budget_degraded` warnings every ~2s tick, with no per-component provenance on `data_freshness_failed` rejections.
7. **Operational Continuity (`WP7`):**
   - Verified from diagnostics that the 23,438-second offline gap (`10:48:38`–`17:18:41 IST`) was a user-initiated Windows shutdown/Fast Startup hibernation, not a supervisor defect; Windows Task Scheduler restarted PID `7540` 8 seconds after logon. Existing Windows Scheduled Task supervision, hidden execution, singleton PID lock (exit code 10), and additive SQLite persistence are preserved unchanged.

### 7.2 Implemented Corrections

| WP | Files Modified | Implemented Changes |
|---|---|---|
| **WP1** | `c05_runtime.py`, `c05_state_store.py`, `c05_worker.py` | Added `SharedEvidenceHub.evaluate_freshness_eligibility()` with component-level provenance; added pre-dispatch eligibility gate in `prepare_async_consultation()` *before* budget reservation (terminal/missing, pre-entry expiry, in-flight dedup, episode throttling, freshness check + selective single-symbol refresh + bounded exponential deferral with zero budget charge); added pre-claim & housekeeping obsolete cancellation (`reconcile_obsolete_pending_requests()`, `claim_host_request()`) releasing unbilled budget while preserving deadline expiration fallbacks and all apply-time `validate_6_fields()` guards. |
| **WP2** | `c05_runtime.py`, `c05_worker.py` | Persisted per-episode outcome/backoff state (`tier3_episode_state` in `runtime_meta`) covering BOTH pre-entry and `OPEN_POSITION_STATES`; added `record_episode_outcome()` with bounded exponential backoff on `deferred_evidence`, `rejected`, and `expired` (recorded post-fallback so `tighten_to_breakeven` revision bumps never bypass expiration backoff); preserved immediate override on genuinely new urgent triggers, material price moves, regime shocks, or critical stop proximity; deterministic Tier 1 stops/management continue uninterrupted. |
| **WP3** | `c05_state_store.py`, `c05_worker.py` | Decoupled SQLite request enqueueing from webhook delivery via tick-batched `reconcile_webhook_notifications()` and persisted `webhook_notification_state` in `runtime_meta`; coalesces simultaneous pending requests into **one** signed webhook carrying `queue_summary` (`pending_count`, `highest_priority`, `request_ids`, `kinds`, `coalesced`); suppresses redundant nudges while Thread 3 has an active `claimed` request (while escalating `P0` immediately); detects post-completion boundary arrivals (`max(submitted_ms, completed_ms) > last_delivered_ms`) to prevent stranded work; applies distinct backoff for HTTP `503`/transient (`15s..300s`) vs `401`/`403` auth errors (`60s..600s`); `poll-requests` reconciles obsolete pending rows and returns `queue_empty` + `action_hint` for cheap host no-op exits. |
| **WP4** | `c05_state_store.py`, `c05_runtime.py` | Separated internal reassessment schedules (`runtime_meta['reassessment_schedule']`) from strategy-authored clocks and retry backoff; `apply_response('continue')` honors explicit LLM-authored `next_reassessment_ts`, `next_reassessment_in_ms`, or `reassess_on_material_change_only: true`, or applies a context-sensitive bounded fallback (`15m–60m` open, `30m–120m` `MONITOR_ONLY`, `15m–90m` pre-entry), strictly capped by `entry_expiry_ts`/`position_management_horizon_ts` without ever extending expiry/horizon or altering trading rules; `revise_plan` clears prior snooze when `clocks.reassessment_deadline_ts` changes; `Tier1Worker._is_reassessment_due()` suppresses overdue loops until scheduled time or material change. |
| **WP5** | `c05_runtime.py`, `c05_worker.py` | Refreshed live wall clocks after offline recovery and passed `now_ms=None` to live REST polls; sampled `now_ms` inside `SharedEvidenceHub._lock` in `evidence_freshness()` to eliminate WS-thread `received_after_decision` races; updated `ingest_tick(..., mark_index_only=True)` to advance top-level liveness timestamps without touching `bbo_*` fields (preserving `RC6-V06`); applied per-symbol tier-appropriate REST staleness thresholds (`5s` bookTicker/open, `15s` benchmarks/armed, `30s` `MONITOR_ONLY`); decoupled idle open-position L2 polling (`180s`, `priority='normal'`, zero `emergency` consumption) with proximity-aware escalation (`<=150 bps` from stop/target) and single on-demand `critical` L2 fetch on actual Tier 1 exits; restricted mid-bar 1m kline polling to active `SIM_ORDER_SUBMITTED` passive limits; reused `market_cache_v2.sqlite` in `fetch_gap_bars()`; extended `fundingInfo` TTL from `6h` to `12h`; auto-discovered `<db_dir>/bandwidth_ledger.sqlite3` and added `accounting_available`/`accounting_status` + read-only `native_rest_budget` (`by_path`) in `c05_worker.py status`. |
| **WP6** | `c05_runtime.py`, `c05_state_store.py`, `c05_worker.py` | Edge-latched `MONITOR_ONLY_WAKE` (`trigger_expr_true` and `reassessment_deadline_reached`) and suppressed unchanged non-material wait states (`not_reached`, `stop_limit_waiting_trigger`, `limit_waiting_bar_evidence`) in `tier1_transition`; logged `acquisition_budget_degraded` on state transitions and periodic summaries (plus `acquisition_budget_recovered`); added structured `consultation_deferred`, `consultation_obsolete`, `webhook_coalesced`, `webhook_dispatched`, `webhook_delivery_failed`, `webhook_auth_error`, and `lifecycle_counters` in `health_heartbeat`; included component-level `freshness_diagnostics` (`stage`, component, source, timestamps, threshold) on deferrals and rejections; added `host_telemetry_available` to `budget_summary_24h()` keeping measured (`None` when unavailable) strictly separate from estimated budget counters. |
| **WP7** | Unchanged (verified) | Preserved Windows Scheduled Task supervision (`register_c05_windows_task.ps1`), hidden execution, singleton PID lock, `c05_monitor.cmd`, and strictly additive SQLite schema compatibility with existing operational databases and positions. |
| **WP8** | `openbot-strategy-compilation/SKILL.md`, `openbot-c01-c04-orchestration/SKILL.md`, `ORCHESTRATION_SKILL.template.md`, `c05_worker.py` (`render_host_prompt`) | Updated consultation, reassessment scheduling (`continue` fields + bounded fallback), pre-dispatch eligibility deferral, routine-vs-urgent distinction, coalesced queue-aware webhook draining, and cheap empty-queue exit instructions. |

### 7.3 Consultation & Notification Lifecycle Design

```
Wake detected (Tier 1 / recovery / shock)
  -> Pre-dispatch eligibility gate (BEFORE budget reservation):
     - terminal/missing or expired pre-entry? -> skip (0 budget, 0 hreq)
     - active in-flight hreq exists?          -> duplicate_in_flight (0 budget)
     - episode throttled/backed off?          -> throttled (0 budget; material change overrides)
     - evidence fresh? if not, selective refresh -> still bad -> deferred_ineligible_evidence
       (bounded exponential backoff, component diagnostics, 0 budget, Tier 1 stops continue)
  -> Reserve budget + snapshot 6 fields (data_freshness_ok=True) + enqueue SQLite `host_requests`
  -> End-of-tick `reconcile_webhook_notifications()`:
     - purge non-expiration obsolete pending rows -> release unbilled budget
     - 0 pending -> no webhook
     - host actively processing (`claimed`) -> coalesce (unless urgent P0 escalation)
     - recent nudge already queued -> coalesce (unless priority escalation or post-turn boundary arrival)
     - HTTP 503/401 failure -> bounded backoff (15s..300s transient / 60s..600s auth), auto-recovers
     - otherwise -> ONE signed webhook carrying `queue_summary` covering all pending IDs
  -> Host Thread 3 wakes -> `poll-requests --status pending` (cancels obsolete/expired)
     - `queue_empty: true` -> exit immediately (cheap no-op)
     - else drain P0 -> P1 -> P2 via `claim-request` (pre-claim eligibility check) -> `submit-response`
  -> Running worker `_process_submitted_responses()` applies via warm hub + full `validate_6_fields()`
     - applied `continue` -> persist bounded/LLM reassessment schedule + episode state
     - rejected/expired   -> persist episode failure backoff + freshness diagnostics (+ fallback on expire)
```

### 7.4 Reassessment Outcome Semantics

- **Successful `continue`:** Honors explicit `next_reassessment_ts`, `next_reassessment_in_ms`, or `reassess_on_material_change_only: true`, else applies context-sensitive bounded fallback (`15m–60m` open position, `30m–120m` `MONITOR_ONLY`, `15m–90m` pre-entry). Always capped by `entry_expiry_ts` (pre-entry) or `position_management_horizon_ts` (open position); never extends strategy expiry, revives terminal plans, or mutates trading rules.
- **Strategy `revise_plan`:** Preserves schema-aware deep-merge and clears any prior `continue` schedule when `clocks.reassessment_deadline_ts` is explicitly updated.
- **Temporary evidence insufficiency (`deferred_ineligible_evidence`):** Does NOT advance strategy deadlines and does NOT reserve consultation budget; applies internal bounded retry backoff (`15s..120s` open / `15s..300s` non-open) while Tier 1 deterministic protection continues uninterrupted.
- **Rejected or expired consultation:** Does NOT advance strategy deadlines; records internal per-episode failure backoff (`30s..300s` open / `60s..600s` non-open); expired requests still execute strategy-authored deterministic fallback (`tighten_to_breakeven`, `hold_protective_stop`, etc.).
- **Material new evidence:** Regime revision change (for non-`low_idiosyncratic` plans), plan revision change, price move `>= material_change_bps`, or open-position proximity `<= 35 bps` to stop immediately overrides routine reassessment schedules and cooldowns.

### 7.5 Acquisition Investigation Findings & Improvements

- **Live Ledger Evidence (`acquisition_breakdown.json` + `c05_worker.log`):**
  - On `2026-12-25`, C05 native REST recorded 164 events (`1.01 MB`: `c05_offline_gap_recovery` 490 KB / 3 calls, `c05_funding_info` 292 KB / 2 calls, `c05_l2_*` 152 KB / 65 calls = ~2,336 B/call, `c05_rest_tick_poll` 60 KB / 50 calls, `c05_rest_klines_1m` 19 KB / 44 calls), while WS recorded `9.57 MB` across 196 buffered flushes.
  - `c05_native_transfers.jsonl` proved `/fapi/v1/depth` (~2,336 B) fired every ~11s against open `WLDUSDT`, exhausting both the 60/hr critical reserve and 14/15 emergency attempts within minutes (`17:30:05`–`17:32:42 IST`).
  - `c05_worker.log` proved the normal 240/hr REST budget exhausted in 106s after PID 11008 startup due to `@markPrice@1s` ticks not advancing `available_ms` within the 2.25s `decision_critical` check window.
- **Improvements Applied:** Eliminated the `@markPrice@1s` → REST `bookTicker` feedback loop, slowed idle open-position L2 polling to 180s `normal` (zero `emergency` L2 calls, on-demand `critical` L2 on actual exit), stopped mid-bar 1m kline REST polling for non-working plans, added `market_cache_v2` reuse in `fetch_gap_bars()`, raised `fundingInfo` TTL to 12h, and fixed `status` ledger auto-discovery and honest unavailable-accounting disclosure. No REST budget caps were inflated to hide inefficiency.

### 7.6 Regression Evidence, Actual Test Results & Verification Limitations

- **Complete `openbot-c01-c05/payload/tests` suite (Windows, Python 3.12.10, pytest 9.2.0):**
  - **Collected:** `744` tests (`743 passed, 1 skipped, 0 failed, 0 errors, 27 subtests passed` in `232.51s`).
  - **New live corrective patch suite (`test_rc6_live_corrective_patch.py`):** **`5/5 passed`** (`12.42s`) reproducing all confirmed live scenarios (`WP1`–`WP6` + `WP8` contracts).
  - **Prior RC6 integrated verification (`test_rc6_integrated_verification.py`, `RC6-V01`–`RC6-V10` + Windows Scheduled Task):** **`25/25 passed`**.
  - **Portable vs. host-fixture distinction:** All `743` passing tests run cleanly without private host data or live network credentials. The sole skip (`test_v13_wp1_foundation.py::test_15_rc3_baseline_files_remain_untouched`) skips cleanly when the private host-only RC3 baseline `PACKAGE_SHA256SUMS.txt` is absent. Untracked local host fixture `openbot-c01-c05/payload/tests/fixtures/c05_real/` remains untouched and excluded from Git, manifests, and release verification.
- **Release Manifests & Clean-Checkout Installation:**
  - `openbot-c01-c05/payload/INSTALLED_MANIFEST.json`: `165` payload entries (`0` transient/private entries).
  - `openbot-c01-c05/SHA256SUMS.txt`: `171` package entries (`verify_bundle()` passes cleanly).
  - Verified from a fresh clean Git checkout of the final committed candidate (fresh install + RC5→RC6 upgrade, `execution_authorized=false`, `0` manifest mismatches).
- **Explicit Limitations & Remaining Live Qualification Requirements:**
  - OpenBot host-side webhook routine scheduling, actual Thread 3 LLM queue depth, and provider token/USD billing cannot be exercised directly in isolated development tests (verified via faithful HTTP/CLI/SQLite contract simulations; never claimed as live host verification).
  - **Remaining live qualification gates (pending operational deployment authorization):**
    1. Upgrade Jackal's operational release to this committed `1.4.0-rc6` candidate (preserving live `c05.sqlite3`, existing open positions/reservations, `market_cache_v2.sqlite`, and `collector_v4.sqlite3`) and re-register updated `openbot-strategy-compilation` and `openbot-c01-c04-orchestration` skills.
    2. Verify live OpenBot gateway reload survival under `\OpenBot-Jackal-C05-Worker`.
    3. Run controlled multi-hour live `--enable-ws` soak verifying sustained `<5 MB/hr` native RX, `<50/hr` REST attempts, `0` normal/critical/emergency budget exhaustion, `0` guaranteed-reject dispatches, coalesced Thread 3 webhook behavior, and clean `continue` reassessment behavior on live overdue plans.
    4. Execute consecutive live C01–C05 research runs and extended 12–15h shadow monitoring with `execution_authorized=false`.
