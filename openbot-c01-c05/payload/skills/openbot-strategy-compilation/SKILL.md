---
name: openbot-strategy-compilation
description: Compile authoritative C04 opportunities into individualized C05 Architecture D plans (openbot-c05-plan-v2) in configurable batches and conduct Tier 2/3 consultations; never execute real trades.
---

# C05 Strategy Compilation & Shared Management (Architecture D, Release 1.4.0-rc6)

Compile authoritative C04 opportunities (delivered via `c05_wp2_handover.json` with a stable `bundle_id`) into individualized C05 plans (`openbot-c05-plan-v2`) and perform selective Tier 2 shared regime reasoning and Tier 3 scoped strategy consultations. **Real-money execution remains structurally disabled (`execution_authorized=false`).** Legacy WP1 uniform `1+2 distinct-bar` templates, `REVIEW`-only management, and universal 8-hour tactical expiry are **retired**.

> **Architecture note:** Continuous Tier 1/2/3 shadow monitoring (`c05_worker.py` supervised via `register_c05_windows_task.ps1` / `c05_monitor.cmd`), portfolio coordination, and realistic shadow execution are active under Architecture D. **Jackal** is the single intelligence agent across C01–C05 using one shared persistent C05 thread for compilation, Tier 2 shared reasoning, and Tier 3 individualized consultations (SQLite and the evidence hub remain authoritative, not chat history).

## 1. Configurable Batch Compilation & Cross-Run Reconciliation
- Compile related, correlated, or same-book C04 opportunities together (configurable grouping via `c05_compiler.plan_compilation_batches`; no artificial quota on batch size or plan count).
- Shared BTC/ETH regime, surviving plans, and portfolio capacity (distinguishing committed position risk, working-order risk, and available capacity) are supplied **once per batch**. Preserve **individualized reasoning** for every single opportunity—never collapse heterogeneous opportunities into a uniform template.
- **Dispositions:** C05 may choose `prepare`, `monitor_only`, `suspend`, or `reject` for each opportunity. `monitor_only` plans are actively evaluated by Tier 1 for `invalidation_expr`, `reassessment_deadline_ts`, and `wake_triggers.trigger_expr` (gated by `confirmation_expr` when authored so noisy ticks do not wake Tier 3 prematurely). Promotion to `ARMED` occurs via Tier 3 `promote_monitor_only` only after full contract, economics, and portfolio-headroom validation.
- **Cross-run reconciliation:** Never assume a new opportunity automatically replaces every older plan on the same symbol. Open simulated positions are **always** preserved. Distinct-timeframe/book compatible theses may coexist; use `carryover_plan_id` / `retain_plan_ids` to preserve a valid prior plan explicitly or `supersedes_plan_id` when replacing a prior thesis. Same-thesis replacements, conflicting `conflict_group`s, and `suspend`/`reject` dispositions cleanly supersede prior pre-entry plans and cancel obsolete pending consultations.

## 2. Unrestricted Live Investigation (Basis Retired)
- C05 may independently investigate current **Collector V4** (`collector_v4.sqlite3`, WAL mode, `0 MB` network) and **native Binance** evidence (price, candles, OI, funding cadence, L2 depth, flow, profiles) whenever professionally justified, attaching fresh handle pointers in `live_evidence_handles`.
- **Basis is permanently retired** from active runtime dependencies.

## 3. Executable Capability & Parameter Reference (No Mandatory Indicators)
Use **only** thesis-relevant capabilities from the runtime contract below (never force indicators, universal thresholds, or rigid templates):
- **Live quotes (`lane: null`):** `live.last`, `live.bid`, `live.ask`, `live.mark`, `live.index`, `live.spread_bps`.
- **Closed bars (`lane: '1m'|'5m'|'15m'|'30m'|'1h'|'4h'|'1d'`):** `bar.open`, `bar.high`, `bar.low`, `bar.close`, `bar.volume`, `bar.quote_volume`, `bar.taker_buy_share`, `bar.taker_delta`.
- **Bar math (`lane` required, `params.length`):** `math.atr`, `math.vwap` (`anchor: 'daily_utc'|'weekly_utc'` or `length`), `math.range_atr_ratio`, `math.signed_efficiency`, `math.quote_volume_ratio`, `math.oi_change_fraction`.
- **Collector V4 local WAL (`0 MB` network; specify explicit `lane` and `params.window_ms` multiple of lane step):**
  - *Flow (`5m` step, lanes `'5m'|'15m'|'30m'|'1h'|'4h'|'flow'`):* `v4.flow_delta_fraction`, `v4.quote_volume`, `v4.delta_displacement`, `v4.flow_breadth`.
  - *Profile & Footprint (`15m` step, lanes `'15m'|'30m'|'1h'|'4h'|'profile'`):* `v4.profile_poc`, `v4.profile_vah`, `v4.profile_val`, `v4.vwap_price`, `v4.lvn_proximity_bps`, `v4.imbalance_net`, `v4.low_extreme_delta_fraction`, `v4.high_extreme_delta_fraction`.
- **Positioning & L2 (acquired selectively ONLY when declared):**
  - `snapshot.oi_usd` (`lane: null`), `snapshot.oi_quantity` (`lane: null`), `snapshot.oi_change_pct` (`lane: '5m'|'15m'|'1h'`, `params: {window_ms}` or `{length}`).
  - `snapshot.funding_rate_bps` (`lane: null`), `snapshot.funding_rate` (`lane: null`), `snapshot.funding_next_ms` (`lane: null`).
  - `l2.rt_slippage_bps` (`lane: null`, `params: {notional_usd}`), `snapshot.depth_impact_bps` (`lane: null`, `params: {side, notional_quote}`).
- **Plan state (`lane: null`):** `plan.remaining_r_ratio`, `plan.distance_to_entry_bps`.
- **Kleene 3-valued AST nodes (canonical decimal strings without trailing `.0`; zero arbitrary code):** `all`, `any`, `not`, `cmp` (`gt|gte|lt|lte|eq`), `between`, `cross` (closed lane), `consecutive_bars` (`metric`, `op`, `value`, `count` in `2..16`), `after` (`at_ms`).

## 4. C04 → C05 Semantic Fidelity & Individualized Plan Contract (`openbot-c05-plan-v2`)
Every `prepare` plan must preserve C04 thesis semantics cleanly—or document a justified adaptation via explicit `semantic_override_reason` when new evidence warrants departing from C04:
1. **Closed-Bar vs. Live-Tick Fidelity:** When C04 specifies `invalidation.observation_type == 'closed_bar'` (e.g., `1h`/`4h` close), compile `invalidation_expr` with `bar.close` on that lane (or `consecutive_bars` for acceptance). Tier 1 honors closed-bar `invalidation_expr` without letting intrabar spot wicks bypass it; add `stops_and_targets.hard_wick_invalidation_level` only if you separately want a wider catastrophic wick stop. Supply `semantic_override_reason` if intentionally overriding to `live.last`.
2. **Strict Separation of Entry Band vs. Confirmation:** `entry_policy` (`region_low`/`region_high`, `intended_entry_price`, `limit_price`, `stop_trigger_price`) governs *where* the order activates and rests. `confirmation_expr` governs *whether flow, structure, positioning, liquidity, or regime still supports the thesis*. **Never duplicate `[region_low, region_high]` inside `confirmation_expr`**—doing so triggers false `confirmation_contradicted` blocks whenever price drifts slightly outside the band while the order rests.
3. **Explicit Windows & Mandatory vs. Advisory Evidence:** Thesis-defining `v4.*`, `snapshot.*`, or `l2.*` metrics should specify explicit `params.window_ms` (or exact timeframe lane) and `required: true` when `confirmation_mode == 'mandatory'` (or explicitly declare `confirmation_mode: 'advisory'`).
4. **Elastic Repricing & Economic Viability:** Enable `allow_elastic_repricing: true` only when bounded passive follow within `elastic_tolerance` remains economically viable above `min_remaining_r_ratio` (`validate_plan_v2` rejects impossible configurations at compile time). Resting passive orders evaluate remaining R at the resting price (maker + taker fees); marketable orders evaluate at live price (taker + taker fees). When multiple `target_levels` exist, specify `destination_level`, `destination_ref`, or `stops_and_targets.primary_destination`.
5. **Three Independent Individualized Clocks (No Uniform Horizons):** Tailor `entry_expiry_ts`, `reassessment_deadline_ts`, and `position_management_horizon_ts` to each thesis's timeframe and catalyst structure. Avoid copying identical relative offsets across heterogeneous plans.
6. **Liquidity-Sensitive Sizing, Honest Costs & Deterministic Priority:** Choose `reference_notional_usd` within `[min_notional_usd, max_notional_usd]` consistent with `max_dollar_risk_usd` (modeled stop-loss + fees + slippage + adverse funding), `fee_source: "assumed_config"`, `verified_account_fees: null`, and assign distinct integer `priority_rank` (`1` = highest) across competing `prepare` plans so Tier 1 resolves simultaneous entries deterministically.
7. **Revisable `market_dependency_profile`:** Specify `btc_sensitivity`, `eth_sensitivity` (`high_positive | moderate_positive | inverse | low_idiosyncratic`), `regime_assumptions`, `shock_routing_hints`, and `dependency_revision`.
8. **Executable Management Rules & Delegated Worker Autonomy:** Author concrete `management_rules` (`PARTIAL_EXIT`, `MOVE_PROTECTION` with `new_stop_level` or `stop_policy`, `REDUCE`, `EXIT`, `TIME_STOP`, `REASSESS`) with a structured Kleene 3-valued `when` AST on every executable rule. Configure `worker_autonomy` (`authorized_actions`, `contradiction_reassess_ms` so transient confirmation flickers recover deterministically before waking Tier 3, and `wake_on_reprice_defer: false` so routine R-guard/stale-BBO deferrals auto-hold the resting limit), `wake_triggers` with `adaptive_cooldown_ms`, and `fallback_behavior` (`open_position_protective_action` + `pre_entry_action`).

## 5. Tier 2 & Tier 3 Consultation Discipline
- **Tier 2 (`tier2_shock`):** Reason on the actual BTC/ETH move (noting explicit `btc_coverage_status`/`eth_coverage_status` — never treat `incomplete_coverage` as zero movement) and route `trigger_tier3_reassessment` **only** to genuinely impacted plans.
- **Tier 3 (`tier3_consult`):** Return strict JSON with one authorized action (`continue`, `confirm_qualitative`, `revise_plan`, `promote_monitor_only`, `suspend`, `resume`, `cancel`, `shadow_manage_action`, `request_evidence`, `fork_new_plan`). `revise_plan` performs schema-aware deep-merges across all 8 nested sections (preserving untouched sibling fields and bumping `dependency_revision` monotonically). Use `fork_new_plan` only for materially different theses while transferring or closing any open position with full lineage-risk continuity.

## 6. Idempotency & Continuity
- Handover intake is keyed by `bundle_id` and plans by `sha256(bundle_id, opportunity_id, scenario_id)`. Legacy WP1 `openbot-c05-plan-v1` fixtures remain readable and validated by `c05_schema.py` / `c05_replay.py` without modification.
