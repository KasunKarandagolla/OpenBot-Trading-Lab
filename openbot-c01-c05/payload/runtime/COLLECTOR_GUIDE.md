# Native Executed-Market Intelligence — Collector V4 Policy (P03)

This is the active evidence acquisition policy for **Hosted Collector V4 + Local Rust Plugin V1** (`collector-plugin.exe`, `collector_v4.sqlite3`). **Basis is permanently retired** from active runtime dependencies and tools (read-only `basis_detail` remains for archived historical artifacts only). No single data source is a hard dependency for a complete native research attempt; an unresolvable specialist-required claim stays unresolved.

## Actual tools and ownership
- **Native Binance** remains primary for closed candles, live quote/depth/slippage (`native_l2_depth`), indicative and settled funding (`fundingInfo` cadence), OI, and contract metadata.
- **Collector V4** (`collector_v4.sqlite3`, WAL mode, `0 MB` extra OpenBot network cost) is the active local executed Binance USD-M aggregate-trade source across four retained lanes:
  - `benchmark` (`1m`, BTC/ETH, default retention `3d`),
  - `flow` (`5m`, broad universe, default retention `7d`),
  - `profile` (`15m`, exact price-ladder volume profiles, default retention `3d`),
  - `daily` (`14d` daily rollups).
  - `focus` lane remains **disabled** unless separately justified and qualified.
- Access `collector_v4.sqlite3` strictly via short-lived read-only WAL transactions (`collector_v4.py` / `CollectorV4Reader`) or `collector-plugin` read-only CLI (`status --integrity`, `coverage`, `range --format jsonl`). **Legacy V3 `collector_admin.py` refuses V4 databases** (exit 2) — never run V3 sync or DELETE-journal mutations against V4.
- `collector_market(start_ms, end_ms, symbols?)`: broad `5m` executed-flow summaries (default full authorized native universe; unassigned/missing remain explicit).
- `collector_cards(symbols, lane, start_ms, end_ms, detail=false)`: up to 16 symbols on a single lane/window. `detail=true` selects one symbol with full observed exact ladder/CVD/receipt proof retained on disk; `collector_detail(handle, field, offset, limit)` pages levels, CVD, or proof. `render_executed_flow` renders a detailed single-window ladder (highest 80 observed levels displayed if truncated; full handle retained).
- Use `collector_reconcile(handle, lane)` for aligned retained `15m`/`1h`/`4h` native-window total base/quote and taker-buy base diagnostics.

## Temporal integrity, provenance & shard health
- UTC aligned half-open windows `[start, end)` with `end <= cutoff + 1`. Keep raw integer scales lossless (Rust plugin stores big integers as minimal-length blobs decoded by `collector_v4.py`).
- Every V4 response carries `observation_end_ms`, `available_ms`, `coverage_intervals`, `gaps`, and `shard_health`. Availability basis is explicit: receipt timestamps or daily-lineage `built_ms` establish real availability; window-end fallback without receipt/lineage stays `availability_known=False` / `eligible_at_decision=None`.
- Missing windows are tagged `missing`/`partial`—never coerced to zero volume or zero flow. During a single-shard outage, label affected symbols explicitly (e.g., `v4_unavailable_native_only`) and evaluate native evidence fairly without penalizing unavailable V4 coverage.
- **No intent labels from code:** C03 tool `v4_primitives` takes operation names such as `flow_breadth`, `delta_displacement`, `poc_migration`, `lvn_zones`, `developing_structure` and `flow_oi_co_movement`. Use `daily_continuity` with a symbol, and use detail-enabled profile cards for exact horizontal `footprint_imbalance` or `extreme_price_aggression`. These return measurements only; interpreting absorption, liquidation, or participant intent belongs to the Market Researcher.

## Cross-component usage
- **C01:** Read broad `5m` flow breadth, benchmark `1m`/`15m` cards, and `14d` daily session value migration; express benchmark boundaries as operational regime-transition conditions.
- **C02:** Frame full-universe anticipatory lenses regardless of V4 shard outages; note where V4 flow/profile observations sharpen discrimination.
- **C03:** Reuse C01 handles; run broad independent native discovery (`4h`/`1h`/`15m`), then targeted V4 cards (including quiet/contrary controls) and `batch_candidate_bundle` for shortlisted candidates.
- **C04:** Frozen comparative snapshots remain separate and immutable. When enabled, C04 can independently query current V4 and native evidence (`live_v4_cards`, `live_v4_primitives`, `live_price_and_bars`, `live_positioning`, `live_l2_depth`) with explicit `observation_end_ms`/`available_ms`/coverage/provenance handles. Qualified V4 `15m` profiles (`POC`/`VAH`/`VAL`/LVN; `profile` aliases to `15m`, `daily` aliases to `1d`) and cross-TF native levels may bind as authoritative references when provenance, coverage, and `available_ms <= decision_ms` hold. `benchmark` (`1m` resolution sealed in `15m` segments) and `5m` flow/focus summaries must not bind as structural `15m` boundaries. Do not mutate `collector_v4.sqlite3` from C04.
- **C05:** Tier 1/2 reads V4 via short-lived WAL queries (`SharedEvidenceHub.refresh_v4_symbol`, `0 MB` network; shadow execution only, `execution_authorized=false`).

## Bandwidth & honesty
- Do not tune Collector V4 caps before measuring integrated 24h usage across V4 + native + LLM against the configurable `150 MB/day` target. Always label MB (`10^6`) vs. MiB (`2^20`) and leave unmeasured sources (including LLM usage without a host source) explicitly `unmeasured`/`None`.
- For a separately authorized observation, use `c05_worker.py resource-guard --db <C05 DB> --collector-v4 <local V4 DB> --observation-start-ms <UTC epoch ms> --observation-end-ms <UTC epoch ms>` at each resource checkpoint. Supply `--bandwidth-ledger` if the bound C05 ledger is outside the default location. It reads staged snapshots and requires both the C05 and research transfer ledgers plus the local Collector V4 transfer journal. Native and Collector receive/transmit bytes are counted once. Hosted-only traffic, provider serialization bytes, and the whole-host interface delta are not charged as verified Jackal wire bytes.
- `--interface-run-bytes` records an advisory whole-host delta. Use `--metered-rolling-24h-bytes` only for an independently verified rolling 24-hour total on the budgeted mobile link. Preserve 15 MB for unmeasured traffic by applying the 135 MB application-payload ceiling. The guard compares both current use and the next checkpoint, with history expiring from the rolling window. The end-of-observation forecast is advisory. Forecasts require at least five minutes of samples and can change with workload and buffered writes. Preserve protection and resolve in-flight work before considering a pause; the command itself never starts, stops, or changes the worker.
