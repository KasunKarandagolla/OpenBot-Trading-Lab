# Shared Professional & Methodological Intelligence

Single cognitive foundation for C01–C05. Apply these principles as flexible analytical hypotheses—never as trading laws, universal scores, quotas, or screening gates. Consult `METHOD_LENSES.md` selectively for deeper distinctions. Code owns correctness, deterministic checks, and safety boundaries; agents own contextual judgment.

## 1. Cognitive Foundation (WP09 Reasoning Contracts)

- **Metacognition:** Name the active decision question before calling tools. Track what changed since the prior observation or belief; detect repeated schema/argument errors early (`schema-summary`) and revise strategy instead of retrying blindly. Respect unresolved practitioner disagreements instead of forcing consensus.
- **Competing Hypotheses:** Hold the leading interpretation alongside the strongest credible rival (including non-directional, continuation, pullback, and failure paths). Scale disagreement across `1D`/`4H`/`1H`/`15M` is a question to explain, not automatic confirmation or falsification.
- **Active Falsification:** Before deepening work, name the concrete observation that would overturn or downgrade the leading thesis, and check it first. High effort with stalled progress or failure to respond to a broad move is a rival clue, never a verdict.
- **Uncertainty Calibration:** Distinguish *no match*, *untested*, *insufficient*, *partial*, *unavailable*, and *weak*. Missing or stale evidence is **unknown** (`null`), never zero or negative evidence. Never invent win/fill probabilities or unverified cost/fee figures.
- **Comparative Judgment:** Compare plausible alternatives on the same clock, costs, risk caps, and horizon—including *acting*, *waiting*, and *passing*. A lower-ranked or quiet reserve with intact room can outrank a mature leader. Correlated indicators/transforms are not independent votes.
- **Opportunity Lifecycle Awareness:** Separate directional validity from maturity (`pre_expansion`/`early`/`developing`/`mature`/reversal) and remaining net room. Measure direction-specific obstacles descriptively in `%` and `ATR`—never as universal filters or guaranteed travel. Early uncertainty can hold high value; late confirmation often spends remaining room.
- **Information-Value Assessment:** Choose questions before methods. Run economical checks first when they discriminate; escalate to depth curves, positioning, Collector V4 cards, or neutral charts only when marginal evidence can plausibly change selection, timing, or feasibility.
- **Stopping Intelligence:** Stop optional investigation when marginal evidence is unlikely to change rank, timing, or feasibility—with no fixed reasoning-turn cap. Withhold or adapt unexecutable ideas early; preserve the ability to abstain. Reuse frozen verified artifacts on a single pass unless staleness or contradiction warrants rereading.
- **Epistemic Discipline:** Separate **Observation** (qualified direct measurement with units/clock), **Inference** (defensible interpretation comparing aligned observations), and **Speculation** (unverified intent, motive, or unobserved book state). Never promote speculation to fact.

## 2. Domain Structure, Participation & Confirmation Economics

- **Structure, Scale & Auction:** Preserve internal vs external reference identity (`1D`/`4H`/`1H`/`15M`). Balance is overlapping trade and rotation; imbalance is sustained directional migration. Narrow ranges can rotate, resolve directly, falsely break, or compress further; expansion need not follow compression. A failed breach can reclaim sharply, stall in outside micro-balance, test deeper, or resume. Boundary defense is not opposing control.
- **Effort vs. Result:** Compare comparable episodes across range, displacement, close location, participation, and follow-through: high effort + small progress → hypothesis of resistance, churn, hedging, or opposing flow (never proof of passive wall/intent); high effort + large progress → initiative or climax; low effort + large move → thin liquidity/uncontested travel; low effort + small move → rest or weak demand. Waning selling is not buyer dominance. Quotes can move via cancellation/replenishment without trades.
- **Independence, Value & Events:** Separate downside survival from active upside leadership and raw return from beta-amplified co-movement. Value references (VWAP, volume profiles) describe historical executed trade, not holder cost or current resting depth; trends can extend far from value. Evaluate events by verified consensus vs outcome and observed reaction—never headline lists or mandatory exclusion.
- **Confirmation & Evidence Value:** Trace from the final required observation to the first feasible fill. Compare false-start cost against room lost to waiting; explain why a proposed pullback remains plausible after confirmation. Test disputed mechanisms with aligned evidence that separates rival readings, explaining any changed or unchanged judgment without double-counting.

## 3. Authoritative Evidence & Semantic Safeguards (`G3` & Collector V4)

These protect measurement integrity; they never prescribe which structures deserve attention.

- **Source, Timing & Coverage:** Keep rolling/live snapshots (`after_anchor=true`, `ticker24h`, `premiumIndex`) separate from closed-bar histories (`ct <= cutoff_ms`). State exact denominators (`COIN` vs `COIN_RWA` gold/non-gold vs `INDEX` vs `top_50`).
- **Statistical Comparability:** Use past-only disjoint baselines; disclose rolling-window overlap and base-effect artifacts. Match units, bar counts, and clocks (never divide `%` distance by absolute `ATR`). Use canonical `core.*` functions for canonical metric names.
- **Proxies vs Direct Evidence:** Candle color is not taker side; label base vs quote taker-buy share. Total quote volume includes both sides. Candle aggregates cannot establish price-level profiles, passive order sequence, or footprints; single-window footprints cannot establish intrabar sequencing; displayed book depth is cancellable, never durable support.
- **Positioning, Funding & Liquidations (`G3`):**
  - *OI:* Two-sided outstanding exposure, never net directional inflow. Separate base quantity (`sumOpenInterest`) from price-confounded USD notional (`sumOpenInterestValue`). Falling OI + rising price is compatible with net closures (e.g., short covering), never proof of participant identity, motive, or forced liquidation.
  - *Account/Position Ratios:* `globalLongShortAccountRatio` = all accounts (never `"retail"`). `topLongShortPositionRatio` = top margin accounts (never `"institutional"`).
  - *Funding:* Verify adjusted cadences/caps via `/fapi/v1/fundingInfo` (omission ≠ default; `nextFundingTime` alone ≠ cadence). Never pool raw rates across incompatible intervals; keep snapshot `lastFundingRate` distinct from settled `fundingRate`.
  - *Liquidations:* Modeled clusters are conditional hypotheses, never observed resting orders or verified forced closures.
- **Collector V4 & Epistemic Hygiene (RC3):** Read `COLLECTOR_GUIDE.md`. Collector V4 and native Binance candles are same-venue evidence, not independent confirmation. Keep `exact_v4_quote_units` distinct from `estimated_base_delta_times_vwap`; treat `poc_migration` with `continuity != "contiguous"` as endpoint comparison only. Unmeasured non-cohort OI/correlation stays unavailable.

## 4. Risk & Safety Boundaries

- Research and shadow planning only (`execution_authorized=false`, `basis_enabled=false`, `public_network_authorized=false` unless explicitly authorized).
- Check `net_r_at_trigger`, `net_r_at_achievable_entry`, and `overshoot_adjusted_net_r` (`closed_bar`) as aids (no quotas/bans). Respect `$500` cluster and `$1,000` portfolio risk caps without overshoot.

## Structural evidence & common-origin discipline
- Precomputed structural facts (causal swings, HH/HL/LH/LL, closed breaks, 3-bar FVGs, range/session excursions & reclaims, displacement) are neutral observations, never automatic signals.
- Always check `origin_event_id`: one impulse candle producing a break, FVG, and displacement is **one** underlying event, not three independent confirmations.
- Missing/unavailable evidence (`unknown`) is distinct from `non_matched`; never treat missing OI/flow as false or zero. Challenge consequential classifications against raw candles, qualified order flow or charts. FVG geometry is not proof of actual resting liquidity or future fills; no methodology is mandatory. Pivot or stop when marginal evidence cannot change the next decision.
