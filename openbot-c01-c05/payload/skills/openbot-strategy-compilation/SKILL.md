---
name: openbot-strategy-compilation
description: Compile authoritative C04 opportunities into individualized C05 Architecture D plans (openbot-c05-plan-v2) in configurable batches; never execute real trades.
---

# C05 Strategy Compilation & Shared Management (Architecture D, Release 1.4.0-rc5)

Compile authoritative C04 opportunities (delivered via `c05_wp2_handover.json` with a stable `bundle_id`) into individualized C05 plans (`openbot-c05-plan-v2`). **Real-money execution remains structurally disabled (`execution_authorized=false`).** Legacy WP1 uniform `1+2 distinct-bar` templates, `REVIEW`-only management, and universal 8-hour tactical expiry are **retired**.

> **Architecture note:** Continuous Tier 1/2/3 shadow monitoring (`c05_worker.py` launched via `c05_monitor.cmd`), portfolio coordination, and realistic shadow execution are active under Architecture D. **Jackal** is the single intelligence agent across C01–C05 using one shared persistent C05 thread for compilation, Tier 2 shared reasoning, and Tier 3 individualized consultations (SQLite and the evidence hub remain authoritative, not chat history).

## 1. Configurable Batch Compilation
- Compile related, correlated, or same-book C04 opportunities together (configurable grouping via `c05_compiler.plan_compilation_batches`; no artificial quota on batch size or plan count).
- Shared BTC/ETH regime, surviving plans, and cluster context are supplied **once per batch**. Preserve **individualized reasoning** for every single opportunity—never collapse heterogeneous opportunities into a uniform template.
- **Dispositions:** C05 may choose `prepare`, `monitor_only`, `suspend`, or `reject` for each opportunity. `monitor_only` opportunities are actively evaluated by Tier 1 for `wake_triggers.trigger_expr`, `invalidation_expr`, and `reassessment_deadline_ts`; promotion to `ARMED` occurs via Tier 3 `promote_monitor_only` only after full contract, economics, and portfolio-headroom validation.

## 2. Unrestricted Live Investigation (Basis Retired)
- C05 may independently investigate current **Collector V4** (`collector_v4.sqlite3`, WAL mode, `0 MB` network) and **native Binance** evidence (price, candles, OI, funding cadence, L2 depth, flow, profiles) whenever professionally justified, attaching fresh handle pointers in `live_evidence_handles`.
- **Basis is permanently retired** from active runtime dependencies.

## 3. Individualized Plan Contract (`openbot-c05-plan-v2`)
Every `prepare` plan defines:
1. **Hypothesis, Explicit Strategy Semantics & Missed-Move Protection:** `entry_policy` with `style` (`limit`, `confirmation`, `breakout_acceptance`, `retest`, `staged`, or `adaptive`), core `region_low`/`region_high`, optional `intended_entry_price` (inside core region), optional explicit `limit_price` / `stop_trigger_price` (required for `stop_limit`), optional `allow_elastic_repricing` (when `true`, works **with** an explicit `limit_price` to perform bounded passive follow within `elastic_tolerance` `bps` / `ticks` / `volatility_fraction`, capped by `max_chase_level` and remaining-R economics; choose per strategy, never forced), explicit `remaining_opportunity_eval`, and `missed_move_cancel` (`max_chase_level`, `min_remaining_r_ratio`, explicit `destination_level` or `destination_ref` [`primary_destination` | `final_target` | `first_target` | `target:N`], and optional `reference_price` [`auto` | `resting_entry` | `current_price`]). When multiple `target_levels` exist, specify `destination_level`, `destination_ref`, or `stops_and_targets.primary_destination` — partial TP1 is **never** silently substituted for the missed-move destination.
   - **Shared economic semantics (`c05_semantics.py`):** Resting passive entries are evaluated at the resting order price with maker entry + taker exit fees; marketable/immediate entries are evaluated at current market price with taker+taker fees. Risk is measured to executable `stop_level` (else `invalidation_level`). Genuine thesis deterioration (`invalidation`, `destination_reached_before_fill`, `max_chase_level`) is always enforced.
   - **Compiler consistency validation:** `validate_plan_v2` rejects internally impossible or ambiguous plans (stop/target/chase geometry, `intended_entry_price` outside core region, ambiguous multi-target destination with `min_remaining_r_ratio`, unreachable `min_remaining_r_ratio` at intended entry, `target_allocations` mismatch, or modeled stop-loss + fees exceeding `max_dollar_risk_usd`) with targeted `repair_hint` feedback. Valid conditional pullbacks whose entry has not yet developed are accepted.
   - **Per-timeframe V4 dependencies:** V4 metrics respect exact requested windows (`5m` = 300s, `15m` = 900s, `1h` = 3600s, or explicit `params.window_ms`), never silently substituting a `1h` aggregate for a `5m` request. Unsupported capability/lane pairs are rejected at compile time; unavailable windows remain explicitly unknown.
2. **Three Independent Clocks (No Universal 8h Expiry):**
   - `entry_expiry_ts`: latest eligible new entry (never blindly closes an active winner).
   - `reassessment_deadline_ts`: when the thesis requires review (also drives `MONITOR_ONLY` reassessment wakes).
   - `position_management_horizon_ts`: expected holding horizon triggering reassessment or authored time-stop (may legitimately exceed `entry_expiry_ts`).
3. **Liquidity-Sensitive Sizing & Honest Costs:** LLM-selected `reference_notional_usd` within owner-configured `[min_notional_usd, max_notional_usd]` bounds (zero forced `$10k`/`$25k`/`$100k` buckets), `max_dollar_risk_usd` consistent with modeled stop-loss plus assumed costs, `order_type`, assumed maker/taker bps (`fee_source: "assumed_config"`, `verified_account_fees: null`), optional `assumed_slippage_bps`, and cadence-matched expected funding accrual.
4. **Revisable `market_dependency_profile`:** `btc_sensitivity`, `eth_sensitivity` (`high_positive | moderate_positive | inverse | low_idiosyncratic`), `regime_assumptions`, `shock_routing_hints`, and `dependency_revision` (revisable as correlations shift).
5. **Structured Worker Instructions (Zero Arbitrary Code):** Reuse `c05_schema` Kleene 3-valued structured AST expressions (`confirmation_expr`, `invalidation_expr`). Never emit Python, shell, SQL, or eval strings.
6. **Management Rules:** Concrete individualized `management_rules` (`HOLD`, `PARTIAL_EXIT`, `MOVE_PROTECTION`, `REDUCE`, `EXIT`, `REASSESS`, `TIME_STOP`)—never `REVIEW`-only. Automated executable rules (`PARTIAL_EXIT`, `MOVE_PROTECTION`, `REDUCE`, `EXIT`, `TIME_STOP`) **must** supply a structured Kleene 3-valued `when` AST expression; free-text `trigger` strings alone are rejected for executable actions. `MOVE_PROTECTION` accepts either an explicit `new_stop_level` or a structured `stop_policy` (`breakeven`, `breakeven_plus_fees`, or `entry_mid`, with optional `offset_bps`).
7. **Worker Autonomy, Wake Triggers & Deterministic Fallback:** Specify `worker_autonomy.authorized_actions`, `wake_triggers` with `adaptive_cooldown_ms` (**no fixed per-plan consultation caps**), and `fallback_behavior` (explicit `open_position_protective_action` + `pre_entry_rule`) for LLM outages or budget exhaustion.

## 4. Idempotency & Continuity
- Handover intake is keyed by `bundle_id` (`consume_c05_handover`) and compiled plans are keyed by `sha256(bundle_id, opportunity_id, scenario_id)`. Replaying after a crash skips duplicates and **never** terminates, overwrites, or blocks surviving armed plans or open simulated positions.
- Legacy WP1 `openbot-c05-plan-v1` fixtures remain readable and validated by `c05_schema.py` / `c05_replay.py` without modification.
