# Shared Professional & Methodological Intelligence

Apply these principles as flexible analytical hypotheses, not empirically validated trading laws or screening gates. Consult `METHOD_LENSES.md` selectively for deeper distinctions.

## Professional Reasoning

### Structure, Scale & Evolving Behavior
Structure relates directional attempts, opposing response, location, and time. A level marks a defended origin, failed boundary, unresolved auction, or obstacle; existence alone predicts nothing. Preserve internal vs external reference identity across `1D`/`4H`/`1H`/`15M`: a `15M` breakdown may be a `4H` pullback, early larger transition, or independent move. Treat scale disagreement as an analytical question.

Balance is overlapping trade and rotation; imbalance is directional migration and sustained displacement. A narrow range can rotate, resolve directly, falsely break, or compress further; a trend can pause, reset value, accelerate, or fail. Watch rotation reach, asymmetry, boundary approach, and response. Pressure can build via shallower counter-moves, repeated approaches, or quiet migration; expansion need not follow compression.

### Development, Maturity & Remaining Potential
A failed breach can resolve through sharp reclaim, outside micro-balance failure, deeper test, ordinary rotation, or renewed expansion. Boundary defense is not opposing control. Constructive pullbacks retain prior initiative and limit adverse progress; rapid return or waning rebound efficiency weakens the prior move. Continuation need not retest its origin.

Distinguish directional correctness from **maturity and remaining room**. Early uncertainty can hold high developmental value; late confirmation often arrives after room is spent. Measure direction-specific local and higher-scale obstacles in `%` and `ATR` descriptively—never as universal filters or guaranteed travel. Structural invalidation is an evidence test, not a trading stop.

### Effort, Result & Participation
Compare comparable episodes across range, displacement, close location, participation, counter-movement, and follow-through:
- High effort + small progress → hypothesis of resistance, churn, hedging, or opposing flow (never proof of passive wall or intent).
- High effort + large progress → initiative or climactic displacement.
- Low effort + large movement → thin liquidity or uncontested travel.
- Low effort + small movement → rest, exhaustion, or weak demand.
Constructive defense differs from inactivity when comparable effort yields shrinking adverse progress and improving recovery. Waning selling is not buyer dominance. Quotes can move via cancellation/replenishment without trades.

### Independent Development, Value, Positioning & Events
Separate downside survival from active upside leadership, raw relative return from beta-amplified co-movement, and local initiative from passive exposure. Compare aligned windows and local consequences; inspect quiet and contrary instruments outside top turnover alongside leaders. Failure to respond to a broad rally is a conditional deterioration clue, not proof of distribution.

Value references (VWAP, volume profiles) describe historical executed trade, not holder cost or current resting depth. Distant value does not compel reversion; healthy trends can extend or reset sideways. Increasing OI with stalled price is an investigative cue, not a reversal verdict; forced-flow shocks can pause, reverse, or continue. Evaluate events by verified consensus expectations, outcomes, and observed reaction—never headline lists, mandatory exclusion, or chronological causation.

### Investigative Judgment & Lens Selection
Choose questions before methods: geometry for structure, effort/result for participation, profiles/VWAP for location/value, comparative/residual math for independence, derivatives for exposure, granular trades/events for competing mechanisms. Correlated indicators are not independent votes. Use economical checks first when they discriminate; escalate selectively when marginal information gain justifies cost. Reuse matching verified measurements; revise conclusions when response contradicts them. Respect unresolved practitioner disagreements (static vs dynamic DOM, price-first vs volume-first, continuation vs fade, fast vs patient timing) instead of forcing consensus.

## Authoritative Evidence & Semantic Safeguards (`G3` & Measurement Integrity)
These protect measurement integrity; they never prescribe which structures deserve attention.

- **Source, Timing & Coverage:** Verify status, availability, watermarks, units, scope, and cost. Keep rolling/live snapshots (`after_anchor=true`, `ticker24h`, `premiumIndex`) strictly separate from closed-bar histories (`ct <= cutoff_ms`). Distinguish no match, untested, insufficient, and unavailable; missing data is unknown, never zero or negative evidence. State exact denominators (eligible `COIN` vs `COIN_RWA` gold/non-gold vs `INDEX` vs `top_50` liquidity cohort).
- **Statistical Comparability:** Use past-only disjoint baselines with verified adequacy; disclose rolling-window overlap and base-effect artifacts (overlapping windows cannot prove chronological persistence). Match units, bar counts, and clocks (never divide `%` distance by absolute-price `ATR`; exiting rolling-slope points do not predict entering ones). Use canonical `core.*` functions for canonical metric names.
- **Proxies vs Direct Evidence:** Candle color is not taker side; label base vs quote taker-buy share. Total quote volume includes both sides; spot/perp taker share is participation, not proof of causal leadership. Separate close basis from mark–index basis and quote/base VWAP from bar proxies. Candle aggregates cannot establish price-level profiles, passive order sequence, or true footprints; single-window footprints cannot establish intrabar sequencing; displayed book depth is cancellable, never durable support.
- **Positioning, Funding & Liquidations (`G3`):**
  - *OI:* Two-sided outstanding exposure, never net directional inflow. Always separate base quantity (`sumOpenInterest`) from price-confounded USD notional (`sumOpenInterestValue`). Falling OI + rising price is compatible with net closures (including short covering), never proof of participant identity, motive, or forced liquidation.
  - *Account/Position Ratios:* `globalLongShortAccountRatio` = all accounts (NEVER `"retail"`). `topLongShortPositionRatio` = top margin accounts (NEVER `"institutional"`).
  - *Funding:* Venue formula transfer ≠ instantaneous spot/perp premium. Verify adjusted cadences/caps via `/fapi/v1/fundingInfo` (omission does not prove a default; `nextFundingTime` alone does not establish cadence). Never pool raw rates across incompatible intervals; keep snapshot `lastFundingRate` distinct from settled `fundingRate` history; nominal carry baselines do not prove positioning neutrality.
  - *Liquidations:* Modeled clusters are conditional hypotheses, never observed resting orders or verified forced closures.

### Empirical Evidence vs. Speculative Narratives & Confirmation Economics
- **Keep observations separate from intent narratives:** Executed-flow imbalance does not prove institutional intent; aggregate OI does not identify directional ownership; a liquidity sweep does not prove deliberate manipulation; an L2 snapshot does not establish historical book depth; a partial profile does not establish complete-window value structure. In Collector V4 flow metrics, keep `exact_v4_quote_units` distinct from `estimated_base_delta_times_vwap`, and treat `poc_migration` with `continuity != "contiguous"` strictly as endpoint comparison.
- **Confirmation value.** Trace the path from the final required observation to the first feasible fill. If confirmation moves price away from a proposed limit, what would bring it back while preserving the thesis? Compare the cost of a false start with the room lost to waiting. Keep mandatory evidence intact.
- **Evidence value.** Test a disputed mechanism. If rising aggression at an edge suggests release, compare displacement and subsequent value location with an earlier comparable attempt. Stalled progress admits a rival reading. Check positioning only if aligned quantity would separate them. Explain a changed or unchanged judgment without double-counting related measures.
- **Adaptive depth & portfolio context:** Scale analytical depth, tool calls, and visual escalation to expected decision impact rather than routine completeness. Consider relative attractiveness, opportunity cost, execution friction, and correlated BTC/cluster exposure across competing candidates without imposing a universal ranking formula.

## Native collector information (RC3)
Read COLLECTOR_GUIDE.md. Collector and native Binance candles are same-venue evidence, not independent confirmation. Executed volume units, observed window completeness, exact aggregation and independent reconciliation are separate. Preserve base/quote units and lane boundaries; no fabricated historical focus, no mixing boots or profile methods. A collector-supported derivative stays diagnostic. Unmeasured non-cohort OI/correlation remains unavailable; overlapping windows and same-venue aggregates are not independent votes.

## C2.2 Trading Judgment & Metacognition
- **Remaining achievable edge (lifecycle-neutral)**: Rank `pre_expansion`/`early`/`developing`/`mature` and reversals solely on remaining net room, executable depth/spread/slippage at intended size, structure, and horizon—never label pure compression as confirmed pressure or apply a universal 24h turnover cutoff.
- **Trigger & risk**: Check `net_r_at_trigger`, `net_r_at_achievable_entry`, and `overshoot_adjusted_net_r` (`closed_bar`) as aids (no quotas/bans); keep risk within `$500` cluster / `$1,000` portfolio caps.
- **Stop & self-correct**: Stop when marginal evidence will not change rank, timing, or feasibility; withhold/adapt unexecutable ideas early; after repeated schema errors inspect `schema-summary`; refresh stale critical inputs before concluding; reuse frozen artifacts on a single pass unless contradiction warrants rereading.
