---
name: openbot-strategy-compilation
description: Compile authoritative C04 opportunities into individualized C05 Architecture D plans (openbot-c05-plan-v2) in configurable batches; never execute real trades.
---

# C05 Strategy Compilation & Shared Management (Architecture D, Release 1.4.0-rc2)

Compile authoritative C04 opportunities (delivered via `c05_wp2_handover.json` with a stable `bundle_id`) into individualized C05 plans (`openbot-c05-plan-v2`). **Real-money execution remains structurally disabled (`execution_authorized=false`).** Legacy WP1 uniform `1+2 distinct-bar` templates, `REVIEW`-only management, and universal 8-hour tactical expiry are **retired**.

> **Architecture note:** Continuous Tier 1/2/3 shadow monitoring (`c05_worker.py` launched via `c05_monitor.cmd`), portfolio coordination, and realistic shadow execution are active under Architecture D. **Jackal** is the single intelligence agent across C01–C05 using one shared persistent C05 thread for compilation, Tier 2 shared reasoning, and Tier 3 individualized consultations (SQLite and the evidence hub remain authoritative, not chat history).

## 1. Configurable Batch Compilation
- Compile related, correlated, or same-book C04 opportunities together (initial configurable default: **2–4 related plans per call**, grouped by cluster/book via `c05_compiler.plan_compilation_batches`).
- Shared BTC/ETH regime, surviving plans, and cluster context are supplied **once per batch**. Preserve **individualized reasoning** for every single opportunity—never collapse heterogeneous opportunities into a uniform template.
- **Dispositions:** C05 may choose `prepare`, `monitor_only`, `suspend`, or `reject` for each opportunity rather than forcing a trade plan for every item.

## 2. Unrestricted Live Investigation (Basis Retired)
- C05 may independently investigate current **Collector V4** (`collector_v4.sqlite3`, WAL mode, `0 MB` network) and **native Binance** evidence (price, candles, OI, funding cadence, L2 depth, flow, profiles) whenever professionally justified, attaching fresh handle pointers in `live_evidence_handles`.
- **Basis is permanently retired** from active runtime dependencies.

## 3. Individualized Plan Contract (`openbot-c05-plan-v2`)
Every `prepare` plan defines:
1. **Hypothesis, Flexible Entry & Missed-Move Protection:** `entry_policy` with `style` (`limit`, `confirmation`, `breakout_acceptance`, `retest`, `staged`, or `adaptive`), `region_low`/`region_high`, optional explicit `limit_price` / `stop_trigger_price` (required for `stop_limit`), optional `allow_elastic_repricing` (default `false` so elastic tolerance widens eligibility without worsening working limit price), justified `elastic_tolerance` (with rationale), explicit `remaining_opportunity_eval`, and `missed_move_cancel` guard (`max_chase_level` or `min_remaining_r_ratio`—never hardcoded universal R:R bans).
2. **Three Independent Clocks (No Universal 8h Expiry):**
   - `entry_expiry_ts`: latest eligible new entry (never blindly closes an active winner).
   - `reassessment_deadline_ts`: when the thesis requires review.
   - `position_management_horizon_ts`: expected holding horizon triggering reassessment or authored time-stop (may legitimately exceed `entry_expiry_ts`).
3. **Liquidity-Sensitive Sizing & Honest Costs:** LLM-selected `reference_notional_usd` within owner-configured `[min_notional_usd, max_notional_usd]` bounds (zero forced `$10k`/`$25k`/`$100k` buckets), `max_dollar_risk_usd`, `order_type`, assumed maker/taker bps (`fee_source: "assumed_config"`, `verified_account_fees: null`), and cadence-matched expected funding accrual.
4. **Revisable `market_dependency_profile`:** `btc_sensitivity`, `eth_sensitivity` (`high_positive | moderate_positive | inverse | low_idiosyncratic`), `regime_assumptions`, `shock_routing_hints`, and `dependency_revision` (revisable as correlations shift).
5. **Structured Worker Instructions (Zero Arbitrary Code):** Reuse `c05_schema` Kleene 3-valued structured AST expressions (`confirmation_expr`, `invalidation_expr`). Never emit Python, shell, SQL, or eval strings.
6. **Management Rules:** Concrete individualized `management_rules` (`HOLD`, `PARTIAL_EXIT`, `MOVE_PROTECTION`, `REDUCE`, `EXIT`, `REASSESS`, `TIME_STOP`)—never `REVIEW`-only. Automated executable rules (`PARTIAL_EXIT`, `MOVE_PROTECTION`, `REDUCE`, `EXIT`, `TIME_STOP`) **must** supply a structured Kleene 3-valued `when` AST expression; free-text `trigger` strings alone are rejected for executable actions. `MOVE_PROTECTION` accepts either an explicit `new_stop_level` or a structured `stop_policy` (`breakeven`, `breakeven_plus_fees`, or `entry_mid`, with optional `offset_bps`).
7. **Worker Autonomy, Wake Triggers & Deterministic Fallback:** Specify `worker_autonomy.authorized_actions`, `wake_triggers` with `adaptive_cooldown_ms` (**no fixed per-plan consultation caps**), and `fallback_behavior` (explicit `open_position_protective_action` + `pre_entry_rule`) for LLM outages or budget exhaustion.

## 4. Idempotency & Continuity
- Handover intake is keyed by `bundle_id` (`consume_c05_handover`) and compiled plans are keyed by `sha256(bundle_id, opportunity_id, scenario_id)`. Replaying after a crash skips duplicates and **never** terminates, overwrites, or blocks surviving armed plans or open simulated positions.
- Legacy WP1 `openbot-c05-plan-v1` fixtures remain readable and validated by `c05_schema.py` / `c05_replay.py` without modification.
