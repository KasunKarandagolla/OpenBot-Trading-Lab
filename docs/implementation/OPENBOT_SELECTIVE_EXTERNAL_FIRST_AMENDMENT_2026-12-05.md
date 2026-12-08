# OpenBot Market Researcher — Selective External-First Information Acquisition Amendment

**Date:** 2026-12-05  
**Intended branch:** `feature/external-first-market-researcher`  
**Evidence assessment baseline:** `d205ceb587cfd7de842c255001461de5b0e9801c`  
**Status:** Owner-requested specification amendment; implementation and capability activation remain subject to explicit authorization and the qualification gates below.

## 1. Purpose and precedence

Improve analytical completeness, simplicity, free-access resource efficiency and AI grounding using the December 5 Track B findings. This amendment changes information-acquisition and measurement responsibilities only. It does not replace the original External-First Market Discovery Blueprint, remove its analytical requirements, redefine methodologies or expand into trading execution. Preserve the AI Core Decision, Design 1+ amendment, M32/M33 shadow specification and December 1 file-exchange decision in their respective domains. Where this amendment explicitly changes acquisition policy, apply that policy; otherwise the existing governing specifications remain in force. Reconcile any relevant unresolved requirement before implementing the affected change.

Track B evidence: `OpenBot-Track-B-consultation-evidence-2026-12-05-v2.zip`, particularly `FINAL-CONSULTATION.md`, registers E, G, H and I, and retained experiment records. Track B provides scoped numerical and interface evidence, not universal source qualification, complete historical specification review or empirical validation. No provider feature is deemed qualified merely by being documented or exposed.

## 2. Engineering principles

- Optimize analytical decision value, not the number of tools, indicators, requests or AI tokens. Prefer the smallest sufficient set of relevant, nonredundant observations.
- External-first is not external-only. Prefer a qualified external measurement when semantics, availability, cost, latency and maintainability justify it. Reuse existing local reducers where they are more appropriate, necessary, or useful as independent oracles.
- Preserve all approved M01–M33 and F1–F9 requirements, their evidential boundaries, the two mandatory AI reviews and deterministic research-only admission. M14/M15 definition dependencies remain unresolved; M32/M33 remain shadow-only until their existing promotion gates pass.
- Do not introduce additional agents, databases, all-universe local candle storage, or unnecessary dependencies. Reuse existing planning, transport, evidence and validation components.
- Design for existing free access. No purchases, plan upgrades, additional paid charges or unapproved connections. Use the established secure credential mechanism; do not expose credentials.

## 3. Acquisition policy and workflow

| Stage | Information and responsibility |
|---|---|
| Universe and broad discovery | Exact eligible native instrument identity; audited explicit remote partitions; qualified 1H and 15M structural, price/volume, volatility, compression and relative-performance precursors. Preserve quiet and independently moving instruments, all required nomination paths and coverage audits. |
| Evidence preparation | Python validates identities, units, cutoff and availability times, coverage, gaps, provenance and structural references; combines compatible observations without false independence. |
| Discovery AI | Cited competing hypotheses and bounded decision-changing investigation questions. No provider opportunity score replaces the original analytical families. |
| Targeted investigation | Selected historical/multi-timeframe observations, executed flow, footprint, value, derivatives, depth, comparative statistics or catalysts only when they can materially distinguish hypotheses. Reuse compatible existing observations first. |
| Investigation validation and Shortlist AI | Python verifies returned evidence and causal sequences; AI compares rivals and explicitly resolves or leaves questions unresolved using cited evidence. |
| Deterministic admission and reporting | Preserve original quality, formation, freshness, room, economics and source gates; report limitations, watches and zero to five research handoffs to separate Deep Analysis. |

Broad screening must distinguish eligible, requested, recognized, evaluated, matched, returned, qualified and AI-visible populations, with subsequent investigation and resolution counts where relevant. Audit partition membership, overlap, truncation, omissions, precision and time consistency. Never silently substitute provider-selected filler or treat a sampled partition as whole-market coverage. Approximately 400 instruments is a historical observation, not a fixed target. Preserve non-veto BTC/ETH context and the original coverage requirements.

## 4. Selected external capabilities and decision gates

Retain the existing operations `catalog_search`, `catalog_describe`, `market_candles`, `formula_evaluate` and `screener_run`. Catalogue discovery is primarily a qualification/configuration activity, not repeated routine work. The following additional read-only operations are proposed for individually qualified integration; they are not blanket activation authority.

| Capability / operation | Intended analytical use | Gate and limitation |
|---|---|---|
| `orderflow_read` | Targeted executed-flow, delta and price-bin evidence for breakout, sweep, auction, absorption and exhaustion questions | Preserve actual window, units, bin convention, truncation and coverage. Provider absorption labels are candidates, not completed M23/M24. Do not infer tick chronology. |
| `market_derivatives` | Targeted OI, funding and basis context for participation, crowding and shock hypotheses | Distinguish native/notional OI, rate kinds, source/time alignment and ratio population; distinguish observed liquidation events from modeled levels. |
| `market_relationships` | Selected relative-strength investigations and comparative statistics | Use aligned closed observations and qualified units/definitions. Preserve local prior-only residual logic and independent verification. Correlation is not causation or a veto. |
| `orderbook_read` | Conditional targeted spread and displayed-depth observations | Verify timestamp, scope and partial-book flags; no claim of hidden orders, executions or continuous history from snapshots. |
| `news_recent` | Conditional asset-specific catalyst investigation | Verify original publisher, relevance, event/publication/availability times and provenance; provider impact labels are not facts. |
| `calendar_upcoming` | Conditional shared scheduled-event context | Validate schedule and source; reuse shared observations while fresh; no invented economic values. |
| `news_detect_assets` | Conditional assistance when catalyst-to-asset relevance is uncertain | Treat provider associations as candidates requiring validation, not independent confirmation. |

Use market dominance, historical news and historical calendar information only if independently justified as optional context; not mandatory cycle calls. Provider analogues and backtests belong to separate evaluation with bias safeguards. Defer options/gamma, cross-venue whale positioning and continuous book recording infrastructure. Exclude provider strategies/opportunity scores as replacements for approved methods. Do not activate unrelated operations.

## 5. Measurement and representation contracts

1. Add a minimal, distinct aggregate-bin evidence representation where needed, preserving native instrument, venue, source, observation and availability times, window boundaries, executed buy/sell quantities, units, bin origin/width/center-or-edge convention, returned versus total bins, tape versus bin completeness, and shared evidence roots. Do not populate the genuine ordered `TapeWindow` contract with fabricated trades, IDs or timestamps.
2. Retain existing genuine-tape reducers for calculations requiring exact ordered executions, tick CVD or detailed aggression chronology. Aggregate bins may support only the calculations for which complete compatible inputs are established.
3. Preserve local profile and value-area conventions. Basis documents paired-row expansion while the existing local profile expands one adjacent row at a time; the sampled binning conventions also differ. Do not substitute provider VAH/VAL or estimated candle profiles for authoritative executed-price profiles without equivalence evidence. Incomplete bins cannot establish a complete session profile.
4. Keep exact executed Q/V distinct from close-weighted and typical-price-weighted VWAP. Remote rolling or cumulative Q/V is preferred only within a verified anchor, continuity, reset, warm-up, timestamp and missing/zero-volume contract and where it saves resources. Preserve the local anchored-value oracle. Do not infer trade-weighted variance from first-moment data.
5. Preserve separate candle and aggregate-trade source semantics. The retained BTC sample matched 14,836 Binance aggregate records and all 15 bins, but its candle volume differed by 6.977 base units. Root cause is unknown; neither endpoint is universally authoritative. Recent time-based flow access succeeded, whereas tested seven- and thirty-day windows were rejected. Qualify official alternative historical archives only when required; do not promise unrestricted history.
6. Historical field tails and offsets are promising bounded sources, not proof of complete series. Preserve native identity, closed interval alignment, missing children, receipt and cutoff checks, causal parent selection and frozen structural references. Choose the already-authorized compatible acquisition path that minimizes total justified cost/latency, rather than forcing multiple remote calls when one compatible bounded retrieval is more efficient.
7. Python retains deterministic chronology, structural lifecycle, causal reference and parent selection, required calculations, source/evidence validation, shared roots, watches/recovery and admission. AI interprets qualified evidence and competing explanations; it does not fabricate numerical observations or waive hard gates.

## 6. Resource and AI-grounding policy

Extend existing query planning and transport with configurable resource limits, bounded retries, compatible batching, request deduplication, freshness-aware reuse, investigation prioritization and a reserve for important unresolved questions. The exact account-specific quota remains unverified; do not hardcode advertised limits as confirmed entitlement. Measure request/tool counts, available quota data and latency; do not knowingly incur additional charges.

Acquire specialist evidence only when a question could affect interpretation, shortlist comparison or research admission. Stop when evidence is sufficient, the question is no longer decision-changing, the source is unsuitable, or the authorized budget is exhausted. Preserve broad discovery requirements; reduced coverage must be disclosed rather than silently hidden.

Keep AI evidence concise but sufficient to audit the claim. Preserve source and measurement identifiers, units, window and availability times, exact reference, limitations and shared roots. Distinguish actual executions, displayed orders, estimates, provider labels and missing data. Multiple measurements from the same trades are not independent confirmations. Unknown is not zero. Require cited evidence, explicit contradictions and unresolved alternatives. Do not force a shortlist or invent observations when resources or source data are insufficient.

## 7. Owner decision dispositions proposed for implementation review

| Track B ID | Disposition |
|---|---|
| D01 | Adopt audited external partition design, subject to broad coverage qualification. |
| D02 | Selective operation-by-operation integration; no blanket tool activation. |
| D03 | Adopt separate aggregate-bin representation after source/contract checks. |
| D04 | Retain authoritative local profile convention and verification oracle. |
| D05 | Conditional remote exact Q/V with retained local oracle. |
| D06 | Qualify official historical execution alternatives only when needed. |
| D07 | Conditional selected derivatives integration. |
| D08 | Qualified external multi-timeframe observations with local causal processing. |
| D09 | Conditional bounded displayed-depth snapshots. |
| D10 | Hybrid comparative statistics; preserve causal local residual logic. |
| D11 | Improve evidence envelopes, retaining the existing two-stage AI architecture. |
| D12 | Defer optional options/whale functionality. |

## 8. Acceptance and development scope

Keep separate acceptance claims for software correctness, source qualification, complete methodology functionality, operational readiness and empirical usefulness. Reuse retained authentic evidence, perform targeted tests during implementation and full regression at appropriate integration checkpoints. Verify positive, negative, incomplete-data and boundary cases for affected contracts. Report source restrictions and unresolved requirements explicitly. Existing verified local functionality must not be deleted until replacement equivalence and actual simplification are established.

Subsequent development should prioritize broad external discovery, qualified specialist acquisition and resource controls, then complete causal methodologies, investigation closure and AI analytical functionality, followed by end-to-end operational and empirical verification. These are implementation planning priorities, not permission to omit original requirements. Do not restart broad exploratory Track B research; resolve specific blockers at the affected capability's acceptance gate. No production code change, live experiment, new operation activation, paid access or trading execution is authorized by publication of this specification amendment alone.
