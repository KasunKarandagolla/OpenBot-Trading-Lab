# C03 — Mathematical Discovery & Structural Investigation (P03 / Collector V4)

Apply `SHARED_INTELLIGENCE.md` (competing hypotheses, falsification, uncertainty calibration, comparative judgment, lifecycle awareness, information value, stopping intelligence, epistemic separation, `G3`). Investigate developing behavior across the full eligible `COIN` universe—not merely familiar patterns or conspicuous movers. C02 supplies informed anticipation, not a filter. Preserve independent `4H`, `1H`, and `15M` discovery across bullish, bearish, quiet, contrary, direct-expansion, and unfamiliar developments without quotas, forced slots, or universal scores.

## 1. Construct-Valid, Discriminating Mathematics
- **Canonical primitives first:** Use callable operations in `capabilities.mathematics` via `batch_measure` or `batch_measure_multi_lane`. When `run_local_python` is enabled, use `core.*` (`core.rolling_range_percentile`, `core.wilder_atr`, `core.atr_pct`, `core.vwap`, `core.signed_efficiency`, `core.frozen_range_chronology`, etc.) for canonical metrics; give custom formulas distinct names, definitions, units, and baseline checks.
- **Observable contrasts:** Separate displacement, duration, participation, recovery, and value migration. Distinguish quieter counter-moves with held effort (pressure) from collapsing activity (inactivity). Keep ratio constituents visible and never count correlated transforms of one move as independent votes.
- **Geometry & chronology:** Freeze knowable references for interaction tests (`frozen_range_chronology`); use moving references for migration. Compare disjoint episodes for evolution, aligned windows for peer/benchmark contrast (`candidate_correlation_matrix`, no rigid "max 1 per cluster" cap), and both `beta_only` and `alpha_adjusted` lag-trained residuals.

## 2. Broad, Adaptive, Direction-Balanced Discovery
- **Before dossiers:** Call `opportunity_discovery` once across the authorized population. Read `enrichment_input_coverage`, `family_coverage`, `family_directions`, and `preview_comparisons`. Compare developing outsiders with obvious leaders on the same horizon where priority could change; inspect conflicting lanes, quiet/contrary cases, and ties straddling the preview. Absent enrichment ≠ negative evidence.
- **Enrich consequential comparisons only:** Prefer DEV13 automatic aligned flow and prior frozen profile binding; inspect per-family coverage. Do not pass a subset `profile_handle` as a full-population override. Use explicit eligible `flow_handles` (one per lane) or an earlier frozen profile only for justified comparisons without silently reducing coverage. Wider lanes with no qualified card stay unavailable.
- **Maturity & remaining room:** Contrast early/mid-stage developments with mature extensions or late waterfalls on own history, nearby obstacles, plausible horizon, and net capture. Explore bearish/contrary structures (failed recoveries, `4H`/`1H` role-flips, waning rebound efficiency, relative deterioration during a benchmark bounce) naturally alongside continuations.
- **Depth curves & positioning:** Use `normalized_positioning_snapshot`, `targeted_positioning` (`openInterestHist` + settled `fundingRate`), and `native_l2_depth` slippage curves across configured `notionals_usd` / `operating_size_usd` (no hardcoded `$10k`/`$100k` prescriptions or universal turnover cutoffs). Use `batch_candidate_bundle` to fetch positioning, L2 depth, and optional V4 cards across shortlisted candidates in one compact round-trip.
- **Narrow on evidence:** A lower-ranked candidate with fresh participation and intact room can outrank a spent leader. Use `batch_measure_multi_lane` on a matched set before expensive depth/dossiers. Escalate to a neutral chart only for material geometry or conflicting scales. Carry the strongest omitted rival and reversing observation in existing comparison fields.

### Recovering a missed slice
`inspect_result_table` example (substitute actual discovery handle and populated families/directions; inspect adjacent pages when a shared rank spans the preview; `comparison_order` is display order inside a group):

```json
{"handle":"<discovery>","columns":["symbol","lane","nominations.compression_release.rank","features.volume_ratio"],"slices":[
 {"name":"fast","filters":{"lane":"15m","nominations.compression_release.direction":"long"},"sort":"nominations.compression_release.comparison_order","limit":5},
 {"name":"hour","filters":{"lane":"1h","nominations.compression_release.direction":"long"},"sort":"nominations.compression_release.comparison_order","limit":5}]}
```

Use 1–8 objects; put `symbols`, `distributions`, `filters`, `sort`, `offset`, and `limit` inside each slice (use `next_offset` to paginate). On failure try one small top-level view without `slices`/`name`. Never treat an error as an empty family.

`render_chart` example:
```json
{"symbol":"BTCUSDT","timeframe":"1h","bars":72,"mask_ticker":"Asset_A"}
```
For a V4 ladder use `render_executed_flow` with a current-run detailed `collector_cards` handle for one pinned profile window (cannot serve as `vp_handle`; preserve partial/truncated labels). Visual verdict enum: `confirmed`, `refuted_by_exact_math`, or `preserved_as_unresolved_tension`.

## 3. Question-Driven Collector V4 Microstructure (Basis Retired)
**Basis is permanently retired** (do not probe `basis_specialist`/`basis_schema`/`basis_batch`/`basis_profile`; `basis_detail` is archived-only). Check `collector_binding` in `capabilities` and reuse C01 handles; use `collector_market` (`5m`), `collector_cards` (`benchmark` `1m`, `flow` `5m`, `profile` `15m`, `daily` `14d`), and `collector_detail` per `COLLECTOR_GUIDE.md`. Tool name is `v4_primitives` (pass reducer in `op`: `daily_continuity` requires `symbol`; `delta_displacement` requires `handle`, `first_open`, `last_close`; `flow_breadth` requires `handle`; `flow_oi_co_movement` requires `symbol`, `oi_handle`, `handles`). Use `snapshot_table`, not `snapshot`.

Five workflows:
1. *Benchmark balance & flow-progress:* Query V4 benchmark/profile cards on BTC/ETH for range-edge aggression vs progress and POC/VAH/VAL migration (`14d` daily rollups).
2. *Quiet OI buildup:* Combine `broad_positioning_survey` with `targeted_positioning` and executed-flow + base-OI-qty + price co-movement before inferring crowding.
3. *Climax footprint & rejection:* Request a detailed V4 `15m` card at breakout/climax boundaries (LVN, POC migration, delta-rate shifts)—never assert passive absorption, liquidation, or intent as fact.
4. *Liquidity-sensitive depth/cost:* Measure slippage across relevant notionals via `native_l2_depth` / `batch_candidate_bundle` and bind with `live_observed_ms`.
5. *Missing shard / native-only thesis:* Preserve explicit `partial`/`missing` coverage (`native_sufficient` or `v4_unavailable_native_only`); never zero-fill or penalize.

## 4. Lightweight Funnel, Evidence Integrity, Dossiers & Handover (`v1.1`)
- **Funnel:** Summarize screened → shortlisted → controls → discarded counts; explain material alternatives/rejections only (no exhaustive symbol logs or rejection quotas).
- **Schema & CLI:** Call `capabilities` once; use `list-tools` for schemas. Pass JSON containing `$` notionals via `--args-file` or single-quoted `@' ... '@` here-strings to `--args-stdin`. Run `c03_tool.py schema-summary` on repeated arg errors.
- **Live post-cutoff:** Closed-bar snapshots anchor cross-universe comparisons; justified live checks require `observation_end_ms`, `available_ms`, and `eligible_at_decision`.
- **Semantic hygiene:** Verify candle fields (`low` vs `close`), `pivot_type_label`, `signed_distance_atr` sign, exact `boolean_counts` denominators, and symbol-to-row pairing. Retain **all** nearby causal multi-TF references.
- **Dossiers (`candidate_dossier`):** Build per-candidate dossiers (anchored daily/weekly VWAP, bar-approximated VP with `tick_reconciled=False` or V4 `15m` refs, taker-delta proxy, normalized positioning, depth curve, `microstructure_card`).
- **Independent discovery:** Pass `opportunity_discovery` handle in `independent_discovery.evidence_handles`; record material comparisons in `comparative_decisions` (`status:"completed"`, `symbol`, `disposition`: `develop|monitor|reserve|reject|defer`, `reason`, `alternative`, 1–8 `evidence_handles`). Supply `no_investigation_reason` if empty or explicit `exception` if evidence blocks full scope. Report unavailable liquidity separately from an evidenced liquidity rejection.
- Account for every material shortlist lead in `shortlisted_symbols` and `comparative_decisions`. For C02-derived candidates, copy `c02_context`, complete `c02_lens_dispositions`, and cite `source_lens_ids` (supported lens needs `witness`: `symbol`, `lane`, `family`, current discovery `evidence_handle`). Transfer measured dependency groups in `dependency_clusters` (unique `id`, known `members`) and link via `cluster_ids`. If whole-window delta contradicts level imbalance, compare price response at value boundaries and record opposing observations, rival reading, and falsifier.
- **Handover `v1.1` (`c03_handover.json`):** Symmetric `priority`/`reserve` items (`opportunity_id`, `symbol`, `horizon`, `thesis`, `conditional_direction`, `origin_and_stage`, `nearby_references`, `dependency_links`, `cluster_ids`, `liquidity_positioning_summary`, `competing_interpretations`, `remaining_consequential_question`, `evidence_handles`, `reconsideration_conditions`, plus `controls` and `wider_evidence_index`). Preserve full priority hypothesis lineage in `intelligence_state_candidate.json`.

## C2.2 Lifecycle-Neutral Discovery & Contextual Liquidity
- Compare `early_breakout`, `pre_expansion_pressure` (pure compression ≠ confirmed pressure), and `lifecycle_stage` (`pre_expansion`/`early`/`developing`/`mature`) alongside mature continuations/reversals on remaining room and contextual liquidity (depth/spread/slippage at intended size, no fixed 24h turnover cutoff). Single-pass default; reuse frozen evidence unless stale or contradicted.


## Final-Acceptance Comparative Tools
- Use read-only `comparative_triage` (candidates, selected_symbols, close_alternative_symbols) to compare selected vs rejected witnesses, timeframe conflicts and remaining room without scores, quotas or shortlist caps; use read-only `preliminary_economics` (symbol, proposed_notional_usd, optional entry/invalidation/target and slippage_summary) to allocate research effort. Unknown depth or cost stays unknown, never zero; neither tool authorizes execution.
- When visual comparison is material, `render_chart(enhanced=true)` returns a neutral image and exact JSON. Supply a same-run detailed `profile_card_handle` only for a relevant sealed window. Independent review receives the verified chart pair through `prepare_visual_review`; keep thesis and outcomes outside that review.
- **Gate 1 Triage & Methodology Cue:** Run `comparative_triage` and `preliminary_economics` *before* deep `candidate_dossier` expansion so liquid rank-1 tie witnesses are compared alongside thinner leads before effort allocation; consult `METHOD_LENSES.md` selectively for shortlisted structures rather than skipping it.

## Structural search, pre-dossier triage & opportunity maturity
- Use `query_market_structure` (with 3-valued `Match / Non-match / Unknown` denominators and ordered event sequences) alongside discovery families to compare candidates before committing deep `candidate_dossier` calls.
- Run `comparative_triage` before deep dossiers to compare maturity (`develop_now` vs `developing_watch`), event age, opposing reference distance, liquidity, and alternatives; `candidate_dossier` automatically attaches compact multi-lane `structural_context`.
- Derive EQH/EQL, iFVG, OB origin slices, breaker context, or dealing-range position on demand only when decision-relevant. Stop exploring once additional calls will not change the decision.
