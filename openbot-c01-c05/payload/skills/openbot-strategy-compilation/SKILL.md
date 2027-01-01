---
name: openbot-strategy-compilation
description: Compile authoritative C04 opportunities into individualized C05 Architecture D plans (openbot-c05-plan-v2) in configurable batches and conduct Tier 2/3 consultations; never execute real trades.
---

# C05 Strategy Compilation & Shared Management (Architecture D, Release @VERSION@)

Compile authoritative C04 opportunities (`c05_wp2_handover.json`, stable `bundle_id`) into individualized C05 plans (`openbot-c05-plan-v2`) and conduct selective Tier 2 shared regime reasoning and Tier 3 scoped consultations. **Real-money execution remains structurally disabled (`execution_authorized=false`).** Legacy WP1 uniform `1+2 distinct-bar` templates, `REVIEW`-only management, and universal 8-hour tactical expiry are **retired**. Apply `SHARED_INTELLIGENCE.md` epistemic discipline, falsification, uncertainty calibration, information-value, and stopping intelligence—always favoring the current request packet over chat history.

> One persistent C05 thread handles compilation and Tier 2/3 review. The supervised `c05_worker.py` owns continuous monitoring, protection, and shadow accounting; SQLite and the evidence hub govern state.

## 1. Configurable Batch Compilation & Cross-Run Reconciliation
- Group related/same-book opportunities via `c05_compiler.plan_compilation_batches` (no artificial quota on batch size or plan count).
- Read shared regime, surviving plans, and `portfolio_risk_capacity` once per batch. Check clock, latest valid evidence, expiry, and invalidation first. If the original path has passed, require a defensible remaining route; never count a pre-activation touch as a fill.
- **Dispositions:** `prepare`, `monitor_only`, `suspend`, or `reject`. Tier 1 watches monitor-only invalidation, deadlines, authored wakes, and ordered sequence completion (a completed sequence can trigger review after an earlier wake predicate turned false). Promote to `ARMED` via Tier 3 `promote_monitor_only` after contract, evidence, economics, and headroom validation.
- **Capacity & Risk Caps:** Check each proposal against `remaining_portfolio_risk_usd`, `cluster_risk`, conflict groups, and competing exposures without double-counting. If modeled loss exceeds `$1,000` portfolio / `$500` cluster caps, withhold preparation; consider a smaller supported size only with matching depth and recomputed costs (never edit a fixed source book amount downstream). Keep a watch only for a plausible, revisitable change.
- **Cross-run reconciliation:** Open simulated positions are **always** preserved. Distinct-timeframe compatible theses may coexist (`carryover_plan_id` / `retain_plan_ids` to preserve; `supersedes_plan_id` to replace). Same-thesis replacements, conflicting `conflict_group`s, and `suspend`/`reject` dispositions supersede prior pre-entry plans and cancel obsolete consultations.

## 2. Authorized Live Investigation
Basis is permanently retired; preserve the existing disabled lock.
- C05 may inspect current **Collector V4** (`collector_v4.sqlite3`, WAL, `0 MB` network) and **native Binance** evidence when authorized and justified, attaching handle pointers in `live_evidence_handles`. In JSON-only Tier 3, use the bound packet and request missing declared metric IDs via `request_evidence` (no independent network calls).

## 3. Executable Capability & Parameter Reference (No Mandatory Indicators)
Use **only** thesis-relevant capabilities (no forced indicators or universal thresholds):
- **Live quotes (`lane: null`):** `live.last`, `live.bid`, `live.ask`, `live.mark`, `live.index`, `live.spread_bps`.
- **Closed bars (`lane: '1m'|'5m'|'15m'|'1h'|'4h'|'1d'`):** `bar.open`, `bar.high`, `bar.low`, `bar.close`, `bar.base_volume`, `bar.quote_volume`, `bar.trade_count`, `bar.taker_buy_share` (`params.basis`), `bar.taker_delta` (`params.basis`).
- **Bar math (`lane` required, `params.length`):** `math.atr`, `math.vwap` (`anchor: 'daily_utc'|'weekly_utc'|'rolling'`), `math.range_atr_ratio`, `math.signed_efficiency`, `math.quote_volume_ratio`, `math.bar_vp_poc`, `math.bar_vp_vah`, `math.bar_vp_val`, `math.oi_change_fraction` (`lane >= '5m'`).
- **Collector V4 WAL (`0 MB` network; explicit `lane` and `params.window_ms` multiple of lane step):**
  - *Flow (`5m` step, `'5m'|'15m'|'30m'|'1h'|'4h'|'flow'`):* `v4.flow_delta_fraction`, `v4.quote_volume`, `v4.delta_displacement`, `v4.flow_breadth`.
  - *Profile (`15m` step, `'15m'|'30m'|'1h'|'4h'|'profile'`):* `v4.profile_poc`, `v4.profile_vah`, `v4.profile_val`, `v4.vwap_price`, `v4.lvn_proximity_bps`, `v4.imbalance_net`, `v4.low_extreme_delta_fraction`, `v4.high_extreme_delta_fraction`.
- **Positioning & L2 (selective only when declared):** `snapshot.oi_usd`, `snapshot.oi_quantity`, `snapshot.oi_change_pct` (`'5m'|'15m'|'30m'|'1h'|'4h'`, one of `{window_ms}` or `{length}`), `snapshot.funding_rate_bps`, `snapshot.funding_rate`, `snapshot.funding_next_ms`, `l2.rt_slippage_bps` (`{notional_usd}`), `snapshot.depth_impact_bps` (`{side, notional_quote, depth_limit}`).
- **Plan state (`lane: null`):** `plan.remaining_r_ratio`, `plan.distance_to_entry_bps`.
- **Kleene 3-valued AST (decimal strings without trailing `.0`; zero arbitrary code):** `all`, `any`, `not`, `cmp` (`gt|gte|lt|lte|eq`), `between` (`{"kind":"between","metric":"price","low":"98","high":"102","inclusive_low":true,"inclusive_high":true}`), `cross` (closed lane), `consecutive_bars` (`metric`, `op`, `value`, `count` in `2..16`; closed `bar.*`, closed-bar `math.*`, windowed `v4.*` only), `after` (`at_ms`).
- `entry_policy.style`: `limit | confirmation | breakout_acceptance | retest | staged | adaptive` (order type is separate).

## 4. C04 → C05 Semantic Fidelity (`openbot-c05-plan-v2`)
Preserve C04 semantics—or document justified adaptation via `semantic_override_reason`:
1. **Typed source fidelity:** Copy exact `opportunity_id` and `scenario_id`. Preserve every invalidation alternative (including cross-symbol) in `any` with exact symbol, `bar.close` lane, age, level, and op. Put justified hard wick guards in `stops_and_targets.hard_wick_invalidation_level`. Inherit `entry_sequence` unchanged.
2. **Confirmation:** `entry_policy` governs resting location; preserve closed-bar readiness in `confirmation_expr`. An inverse invalidation or repeated live band ≠ confirmation. Keep unresolved essential qualitative conditions in `monitor_only`.
3. **Windows & Mandatory vs. Advisory Evidence:** Preserve `c05_obligation_bindings` and named readiness conditions. Required evidence uses exact symbol, capability, unit, params, age, and `required:true` (scenario/BTC/ETH only). V4 readiness uses closed mode + explicit `window_ms`; OI uses exact lane + one lookback; book readiness uses same-symbol, `lt|lte` nonnegative bps, age `<=15000ms`, exact `reference_notional_usd`, and `recheck:true` only for deterministic native book checks. No prose-only essential evidence or candle substitute for depth.
4. **Elastic Repricing & Economics:** Enable `allow_elastic_repricing: true` only when bounded follow within `elastic_tolerance` clears `min_remaining_r_ratio`. Passive orders evaluate remaining R with maker+taker fees; marketable orders with taker+taker. With multiple `target_levels`, specify `destination_level`, `destination_ref`, or `stops_and_targets.primary_destination`. Compare full target vs partial-then-stop including taker stop fees, slippage, and funding (`breakeven_plus_fees` pads entry+taker fees+offset only—it does not model partials, carry, or slippage).
5. **Three Individualized Clocks:** Tailor `entry_expiry_ts`, `reassessment_deadline_ts`, and `position_management_horizon_ts` per thesis—no uniform offsets.
6. **Sizing & Priority:** Choose `reference_notional_usd` in `[min_notional_usd, max_notional_usd]` consistent with `max_dollar_risk_usd`, `fee_source: "assumed_config"`, `verified_account_fees: null`, and distinct integer `priority_rank` (`1` = highest).
7. **Revisable `market_dependency_profile`:** `btc_sensitivity`, `eth_sensitivity` (`high_positive | moderate_positive | inverse | low_idiosyncratic`), `regime_assumptions`, `shock_routing_hints`, `dependency_revision`.
8. **Management Rules & Worker Autonomy:** Author `management_rules` (`PARTIAL_EXIT`, `MOVE_PROTECTION`, `REDUCE`, `EXIT`, `TIME_STOP`, `REASSESS`) with a structured Kleene 3-valued `when` AST, `open_position_invalidation_policy` (`reassess` default | `deterministic_exit` | `pre_entry_only`), `worker_autonomy` (`authorized_actions`, `contradiction_reassess_ms`, `wake_on_reprice_defer: false`), `wake_triggers` (`adaptive_cooldown_ms`), and `fallback_behavior`.
9. **Protection Health & Liquidity Fidelity:** Per-position health: `healthy` (fresh BBO), `degraded` (mark-only), or `unobservable` (stale stops never fire). Exits respect observed L2 `filled_fraction`. Persistent `REASSESS` latches after applied `continue` and re-arms on reset, scheduled time, material move, or urgent stop proximity. `MONITOR_ONLY` expires deterministically on `entry_expiry_ts`.

## 5. Tier 2 & Tier 3 Consultation Discipline
Identify what changed since the last valid decision. Missing/stale/denied data ≠ rejection or confirmation. Do not add new hurdles after an original requirement passes. Use only authorized JSON fields visible in the packet.
- **Tier 2 (`tier2_shock`):** Reason on actual BTC/ETH move (`btc_coverage_status`/`eth_coverage_status`; `incomplete_coverage` ≠ zero move); route `trigger_tier3_reassessment` only to genuinely impacted plans.
- **Evidence gaps:** Use `request_evidence` only for material missing declared IDs allowed by the packet; avoid repeated unchanged requests. A wake alone cannot complete an ordered sequence.
- **Routine vs. Urgent:** Separate routine deadlines (`reassessment_deadline_reached`, `monitor_only_reassessment_due`) from urgent events (`tier2_routed`, `mgmt_reassess:*`, `authored_wake_expr`, `confirmation_contradicted`, stop/target proximity). Deduplicate unchanged loops while material changes override routine cooldowns.
- **Tier 3 (`tier3_consult`) Actions:** Strict JSON with one action: `continue | confirm_qualitative | revise_plan | promote_monitor_only | suspend | resume | cancel | shadow_manage_action | request_evidence | fork_new_plan`.
  - `promote_monitor_only` / `confirm_qualitative`: supply `readiness_adjudications` (`condition_id`, `evidence_ids` from `staleness_snapshot.readiness_evidence`, concise `finding`).
  - **Readiness evidence (D8S2-01):** Copy actual IDs from `staleness_snapshot.readiness_evidence`; never cite `recheck:true` metrics in qualitative premises or `readiness_adjudications[].evidence_ids`. Empty IDs are valid only when all evidence is worker-checked. Prefer closed-bar/ordered-sequence/qualified closed-window evidence where permitted; keep live dependencies live; never extend expiry or weaken protection.
  - `continue`: schedule next decisive event via `next_reassessment_ts`, `next_reassessment_in_ms`, or `reassess_on_material_change_only: true` (bounded by strategy expiry/horizon; never revives terminal states). Cancel/expire dead pre-entry paths instead of looping.
  - `revise_plan`: schema-aware deep-merge across all 8 sections (bumping `dependency_revision`). `fork_new_plan`: materially different theses only, preserving lineage-risk continuity.
- **Coalesced Queue-Aware Wakeups:** One webhook may cover multiple pending requests; share regime reasoning in Thread 3 while keeping per-plan decisions, revisions, and risk independent.

## 6. Idempotency & Continuity
Handover intake is keyed by `bundle_id` and plans by `sha256(bundle_id, opportunity_id, scenario_id)`. Legacy WP1 `openbot-c05-plan-v1` remains readable by `c05_schema.py` / `c05_replay.py`.

## C2.2 Deterministic Tier 1 Gates & Event-Driven Monitoring
- Express numerical readiness checks as deterministic Tier 1 predicates when backed by fresh qualified evidence.
- Default `MONITOR_ONLY` plans to event-driven `reassess_on_material_change_only` while preserving catalyst, expiry, and safety reassessments; use bounded non-recursive targeted C04 refresh when watch-only conditions turn actionable (`execution_authorized=false`).
- Strictly preserve `$1,000` portfolio and `$500` cluster risk caps; never scale above verified book depth.
