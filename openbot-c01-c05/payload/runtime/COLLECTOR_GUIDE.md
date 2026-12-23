# Native executed-market intelligence — operational selection policy (RC3)

This is the active, provider-neutral evidence acquisition policy. Supersedes older
provider-first language. Preserve C01–C05 methodology and native independence.
No data provider is a hard dependency for a complete native research attempt.
An unresolvable specialist-required inference stays unresolved.

## Actual tools and ownership
- Native Binance remains primary for closed candles, live quote/depth/slippage,
  indicative and settled funding, OI and contract metadata. Native exact
  quote/base anchored VWAP can be sufficient without requesting trade data.
- Collector is a preferred **supporting** source of executed Binance USD-M
  aggregate-trade flow and auction information when its window fits. It is NOT
  independent of Binance, does not measure L2, OI, liquidations, funding, actor
  identity or spot/cross-venue flow. Basis remains an optional gap-specific
  specialist (historical, missing high resolution, multi-venue, confirmation).
  No automatic provider fallback or second copy of the same data. Prefer proven
  qualified facts over newly acquired incomplete facts; never lower G1.
- Owner-only `collector_admin.py --settings <bound-settings> status` is read-only;
  `sync --authorize-public-network --limit 8` imports one bounded batch from
  both HTTPS endpoints into state/jackal_market_v3.sqlite3. Requires explicit
  collector_enabled=true, public_network_authorized=true and network flag.
  Env-only four JACKAL_COLLECTOR_* values in vault; no tokens in configs.
  Sync before research, or while lease idle on an owner-approved deterministic
  schedule, not during an active research lease. No scheduler auto-installed.
  If limited, repeat bounded sync on owner-approved budget or retain gaps;
  no continuous LLM polling. Full catch-up may need multiple invocations.
- Run start pins local file generation, manifest and receipt digest. C01/C03
  use the same run config binding; if file changes or is busy, queries fail
  unavailable, existing run handles remain frozen. No multi-GB per-run copy.
  Only live_closed verified receipt contexts enable new cache queries. Offline
  C04 consumes frozen result handles, not a later cache lookup.
- `collector_market(start_ms,end_ms,symbols?)` broad 5m summaries (max one day),
  full authorized native universe by default, unassigned/missing remain explicit.
  `collector_cards(symbols,lane,start_ms,end_ms,detail=false)` up to 16 symbols,
  single lane/window. Lanes: flow 5m; profile 15m (can contain pressure fragments);
  benchmark 1m BTC/ETH; focus 1m prospectively leased; daily closed UTC day.
  `detail=true` one symbol, full observed ladder/CVD/receipt proof retained;
  `collector_detail(handle,field,offset,limit)` pages levels, cvd or proof.
  `render_executed_flow` supports detailed card, observed price ladder only
  (highest 80 observed levels displayed if truncated, full raw handle retained).
  Numerical display conversion is not new precision. Reuse current-run handles
  across C01/C03; no raw arrays in ordinary LLM context. For broad queries use
  inspect_result_table selected columns, slices, distributions, join_results
  on compatible same-window observations. Broad summaries do not replace C03
  independent 4h/1h/15m native discovery.
- Owner-only `focus-qualification --authorize-public-network SHARD SYMBOL ... --ttl 900`
  is explicit prospective qualification with idle lease, max 8/shard, max 7200s,
  replacement of current list; starts next minute. C05 WP1 cannot invoke live
  focus, sync, Basis, orders, or watch loops; describe possible WP2 needs only.
  Never run standalone client mutation directly during a research run.

## Interpret and qualify
UTC aligned half-open [start,end) with end <= cutoff+1. Use explicit session,
swing or event anchor; don't combine lanes, overlapping intervals, boots or
grids. A collector summary has raw integer units (grid=[price_scale,qty_scale,
tick_units]); price/10^price_scale, base volume/10^qty_scale, quote by both.
delta_fraction is a numerator/denominator, not percent. VWAP fraction in scaled
price units; display price is divided by price scale. CVD is window-relative;
without complete coverage it is partial, not a zero-filled measure. Volume
profile uses base volume, 70% occupied-bin expansion with deterministic lower
tie; not interchangeable with different quote-volume/bucketing conventions.
Single-window footprint does not show intrabar sequence or resting liquidity.
Chronological CVD comes from records/fragments (not individual trade timing).
Absorption/exhaustion are hypotheses based on effort vs price progress and
structure, never proof of passive/hidden orders. Keep OI quantity/notional and
funding cadence semantics separate. BTC/ETH deserve richer investigation when
regime-relevant, not fixed quotas; altcoin windows depend on question.

Every collector artifact and collector-dependent derivative is explicitly
quarantined as collector_supporting_only; observed_contiguous_not_reconciled
is NOT complete_reconciled. Partial/missing remain distinct per row; compare
against native closed-klines independently in qualification. Use collector_reconcile(handle,lane) for aligned retained 15m/1h/4h native-window total base/quote and taker-buy base diagnostics. No automatic
promotion even if selected totals happen to agree; no taker-buy quote or independent per-price proof. No synthetic native/Basis
alias or override to bypass the existing strict C04/G1 validator. Keep native
authoritative evidence separate from collector diagnostics when publishing
boundaries or scenario conditions. If a joined table/dossier contains collector
dependencies it is supporting only in this release. Use native handles for
authoritative exact_checks; C04 artifact_unqualified for diagnostic handles.
No direct collector C05 rule/metric binding, live C05, or new route.

C01: read 5m market distribution and benchmark minute/profile cards when useful.
C02: prioritize full market hypotheses regardless of provider failure.
C03: reuse C01 handles; broad independent discovery, then targeted cards on
decisive episodes, including quiet/contrary controls. Pass only pertinent
collector handles to candidate_dossier; cite them in report and specialist_review.
Record gap, reason and whether Basis adds genuinely different qualified evidence.
C04: inspect frozen diagnostic cards, use native slippage/funding and G1
qualified boundaries; never call remote collectors or move cutoff.
C05: offline proposal/replay only. Preserve original predicates and explicit
unknowns; no readiness based on a collector diagnostic.

Storage maxima and limitations are in COLLECTOR_V3_CONTRACT.md; availability
depends on actual observed coverage, age/cap evictions, clock and boot. Cached
read proofs are hashes and matching segment receipt candidates; not proof of
exchange completeness. Daily rows derived locally; underlying source segments
may age out. If Jackal offline beyond collector retention, history can be lost.
If one endpoint goes down, sync may stop; no unsupported single-shard failover
claim. Native C01–C04 continues; never hide missing shard. Production-routable
false. Full host test and 24h actual Northflank retrieval acceptance required.
