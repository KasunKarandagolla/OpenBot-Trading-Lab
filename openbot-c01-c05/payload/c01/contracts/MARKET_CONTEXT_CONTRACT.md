# Component 01 — `MARKET_CONTEXT.md` Intellectual Output Contract (V1.4)

## Purpose & Design Philosophy
`MARKET_CONTEXT.md` is the evolving market-understanding handoff produced by C01 and consumed by C02 (structural anticipation and discriminator design) and C03 (mathematical discovery). It is a living synthesis (< 1 month rolling horizon)—never a raw data dump, fixed indicator checklist, directional permission rule, or setup list.

- **Adaptive depth, no rigid template or word ceiling:** Match organization and depth to the live regime.
- **Optional analytical lenses:** Compression, cross-horizon relative strength, beta/correlation, population transitions, derivatives positioning, auction profiles, and ATR-scaled reference distances are selectable lenses—use what illuminates the current market and omit what adds noise.

## Six Non-Negotiable Standards

1. **Explicit Provenance, Cutoffs & Universe Denominators**
   - Exact server cutoff (`YYYY-MM-DD HH:MM:SS.mmm UTC`), prior update watermark, and per-scope watermarks (never advance a watermark for unverified scope).
   - Strict separation between **closed-bar measurements** (`close_time_ms <= cutoff_ms`) and **live/post-anchor snapshots** (`ticker/24hr`, `premiumIndex`, live Basis, external feeds).
   - Exact denominators separating eligible `COIN` (crypto-pure vs `COIN_RWA` gold/non-gold) from excluded `INDEX` contracts (`ALLUSDT`, `BTCDOMUSDT`) and `top_50` turnover cohorts (flagging turnover-vs-breadth skew and delisting/listing anomalies).

2. **Strategic Daily/Weekly Location + Independent 4H / 1H / 15M Perspectives**
   - Anchor the nine independent cells (`BTC`, `ETH`, `Broad Market` × `4H`, `1H`, `15M`) inside already-available closed `1D` benchmark location (origin, multi-week structure, prior response) and derived closed-UTC-week levels only when 7 contiguous aligned closed daily bars exist—explicitly marking any in-progress week incomplete (`incomplete_week_in_progress`). Do not dump daily indicators; integrate what changes strategic meaning.
   - Preserve cross-horizon disagreement without collapsing into one bias. Measure each lane once in compact tables and reference in prose. Express reference distances in `%` and/or `ATR` as descriptive measurements, not filters or guaranteed room.

3. **Evolution, Disjoint Episodes & Rival Paths**
   - Separate *origin*, *chronological evolution* (preferring **disjoint** episodes—e.g. selloff leg vs recovery leg, last 4h vs prior 4h—whenever rolling overlap obscures local change), *plausible mechanisms* (distinct from observation), and *what changed* since the prior update.
   - State the strongest supported interpretation alongside **material rivals and concrete falsifiers** (verified closed-bar or `complete_reconciled` decision boundaries that downstream C02/C03 can reuse without re-deriving).

4. **Statistical Honesty & Contract Semantics**
   - Report insufficient baselines explicitly rather than manufacturing confidence.
   - Disclose material rolling-window overlap (e.g., 75% shared bars) and rolling base-effect artifacts (such as advancing breadth jumping as an old selloff bar rolls off while local relative participation fades); do not treat cross-horizon agreement as independent persistence.
   - Respect venue semantics: separate `sumOpenInterest` (base quantity) from `sumOpenInterestValue` (USD notional), `lastFundingRate` snapshot from settled `fundingRate` history, `/fapi/v1/fundingInfo` verified cadences (never pooling intervals or inferring cadence from `nextFundingTime`), and base vs quote taker-buy share.

5. **External Context & Market Response**
   - Connect occurred catalysts to contemporaneous consensus (where verified), actual outcomes, and observed market reaction—not headline lists. Separate scheduled catalysts and qualify secondary reporting (`reported`/`unverified`). Chronology is not causation.

6. **Selective Downstream Revision & Evidence Index**
   - Provide compact evidence pointers (handles, keys, cutoffs, scope limits) for material claims. Support targeted C01 re-invocation only when downstream discovery uncovers a material market-level contradiction or missing reference.
