# Market Researcher Session 4 offline acceptance

**Scope.** This session verifies sampled historical research, corrects demonstrated defects, and records the remaining blueprint gaps. The December 2 archive has a **PARTIAL** release. The starting feature branch and remote matched at `19ef8377ac954321df53e59f697c431e5cc250a1`. This document uses the Session 2 capability matrix and the Session 3 findings as baselines and records Session 4 checks separately.

## Changes with reproduced failures

| Defect and reproduction | Root cause | Correction and regression |
| --- | --- | --- |
| C01/E17, C04/E54 and C06/E90 selected F4 against F2. C17/E251 selected F5 against F4. All four placed the reclaim disconfirmation in the unqualified contradiction field. | Reply validation resolved the citation and its card. The single reply field left the target ambiguous, even though the supplied hypothesis records explicitly assigned all four citations to F2. | `ai_core._validate_view` derives a separate attribution from the supplied card and preserves the recorded role, exact citation and card reference. Unmapped citations retain an empty target list. `AIResearch._run` saves the attributions outside the original reply, and `research_summary` reports them. The regression covers an explicit rival target, an unmapped citation and unchanged reply bytes. |
| The operator summary reported supplied rows and completed investigations without packet omission totals or analytical resolution counts. Coverage listed separate timeframe denominators and left the operator to infer the unique-contract total. | The renderer used stage counts and per-pack totals while the archived reports already held the exact omitted counts, investigation states and evaluated native symbols. | `discovery.research_summary` reports omitted rows and cards, source verification and pending interpretation separately, and labels the accepted material as reviewer interpretation. `coverage_summary` counts unique native contracts and exact symbol-timeframe pairs where symbol sets are retained. The regression uses overlapping sets and a verified source observation with pending interpretation. |
| A controlled 1h M32 candle crossing both frozen edges and closing inside selected a spring by branch order. Its price mirror did the same. | The spring condition was evaluated first, even when both directional predicates held. Candle data did not provide intrabar order. | `shadow_methods.wyckoff_shadow` retains one two-sided price event rooted in the exact closed bar and both frozen references. The verified balance and directional uncertainty remain visible. The mirrored regression exercises both source paths. |
| Changing the open of the first bar in a two-bar M32 episode changed its effort/result progress ratio while both close endpoints were fixed. | `shadow_methods._effort` used open-to-close movement for a close-to-close definition. Both episodes use the same frozen ATR, so the scale cancels in the relative progress ratio. | Use close-to-close endpoints. The regression varies only the open. The baseline incorrectly moves from 1 to 2, and the new result stays 1. Comparable volume and nonzero baseline checks still apply. |
| A preselected completed M33 parent chosen one microsecond after a 5m boundary incorrectly required the bar already open at selection. Subsequent complete children produced a reclaim only when that earlier bar was supplied. | Integer seconds truncated the fractional timestamp before the first eligible 5m open was computed. | `shadow_methods.crt_tbs_shadow` computes the ceiling before truncating and processes the eligible sequence. The regression verifies both input shapes and verifies that a missing child still makes an exact-boundary selection incomplete. |
| A parent with a claimed early availability but receipt after evaluation could certify an M33 reclaim. | The parent availability check omitted the receipt bound applied to the children. | Reject a parent received after evaluation with an explicit source gap before using it. The regression reproduces the late receipt with all other fields and child bars valid. |

The changes use the existing file request, reply validation, investigation planner, stage report, price engine and shadow registry. Archived bytes, reply shapes, evidence packet sizes and production admission gates were preserved. The existing analyzer hash invalidates incompatible closed-source cache entries.

## Evidence sufficiency and reference continuity

| Evidence layer | December 2 record | Meaning |
| --- | --- | --- |
| Source records | Closed price observations and original receipts are retained at their individual scopes. The ZIP holds the report and requests, with no full December raw candle series. | A receipt establishes the recorded source scope. Calculated measurements and event labels are derived from those records. |
| Discovery selection | 199 of 800 observed symbol-timeframes, 150 unique contracts, 601 rows omitted. Rendered file **179,885 of 180,000 bytes**. | The selected scalar and frozen-reference citations can support a question. A rolling boundary or quietness reading alone cannot establish a complete formation. |
| Shortlist selection | 28 of 155 cards, in 28 dossiers across 25 contracts. 127 omitted. Rendered file **178,330 of 180,000 bytes**. | All 28 were trial cards. The reply recorded 16 WATCH, 10 DECLINE, and two UNKNOWN. Omitted cards were outside the reviewer comparison. |
| Card projections | All 28 reported omitted facts and fuller method values. There were 1,625 card-level omitted fact occurrences and two cards with omitted events. | Counts may include repeated facts. Frequently omitted rows included decision price, proximity, horizon and obstacle lifecycle. Dossiers still supply compact room, reference, event and source-gap fields. A method excerpt or compact projection can omit details needed to settle a claim. |
| Cited evidence | Discovery 14 supporting and five contradictory. Shortlist 44 supporting and four contradictory. All 67 card or hypothesis citations resolved. Both aggregate assessment citations resolved separately. | The validator checked transmitted identity and card scope. Explicit family targets now accompany the four contradiction citations. Citation count carries no claim of independent corroboration. |
| Source qualification | The archive has selected closed-bar price histories, native point observations and bar-side volume. All supplied Shortlist cards record unknown economics and missing qualified current sequences. | True footprint, true profile, complete aligned position and funding histories, and qualifying liquidation histories require their own evidence. |

R34 cited quiet percentile **0**, body fraction **0.89655** and displacement **1.03289× prior ATR**, below the trial **1.2×** expansion threshold. D67 supports attention to price compression and movement. The ordered expansion sequence and retention were unestablished. The later C02 Watch is an F8 comparison at its own reference.

R06’s D15 rolling high was approximately **0.0145%** from the close. D12 was an older frozen swing high with a different level, and D13 a separate prior low. C12 cites an approach at a third frozen reference. The reviewer’s test conflated rolling and frozen levels, so the original reference-specific hypothesis remains provisional.

R87’s C03 events match the exact frozen ID of D168, the cited equal-high rival and proposed falsifier reference. They record an older positive outside sequence on December 1. D166 was the distinct December 2 lower-boundary measurement. C03 supplies historical context for the rival. The reply provides no causal conclusion about the newer lower-boundary observation or the proposed higher-low follow-up.

C01, C04 and C06 cited a reclaim and the corresponding straight-break disconfirmation on their own reference. These event labels describe dependent price evidence. The F2 disconfirmation leaves later F4 initiative and room open. C17 cited an F2 disconfirmation while comparing F5 with F4, so the target is a third family in that decision. The original language, decisions and packet bytes remain available for audit.

## Investigation outcomes

Each of the eight requested a bounded method sequence. Each source observation passed its checks and carried `INTERPRETATION_PENDING`. A same-symbol card, or even a shared frozen reference, establishes traceability. An explicit conclusion addressing the original uncertainty is still required for analytical resolution.

| Discovery / assessment | Hypothesis and test | Source excerpt and reference continuity | Recorded final disposition |
| --- | --- | --- | --- |
| R199 / A05, M01 | F1 defended pullback vs F2. Test acceptance below the pre-known low followed by a lower high. | The 1h ladder excerpt returned HH/HL and recent swing pivots. Its excerpt does not bind the outcome to the cited older lows. | A05 is cited by the aggregate Watch assessment. No card or explicit answer closes the original test. |
| R139 / A08, M05 | F4 reclaim vs F2 continuation through equal lows. Test outside acceptance without a reclaim. | Returned selected reclaim/boundary results. The excerpt’s explicit reference IDs do not match C01 or C27. C01 shares D269’s confirmation time, with a distinct frozen ID. | C01 F4 Watch cites reclaim. C27 F2 Decline is at a different low. Closure remains pending. |
| R87 / A01, M02 | F2 lower-boundary break vs F4; test an equal-high hold followed by a higher low. | Returned prior positive structure breaks. C03’s reference exactly matches the D168 rival citation. The visible M02 break excerpt carries other reference IDs. | C03 F2 Watch concerns the older upside sequence. No resolution of the original D166 observation was stated. |
| R06 / A09, M04 | F2 acceptance vs F4 rejection; test a sweep and close back below the proposed pivot. | Returned separate equal-level observations. No link establishes that D15, D12 or C12 describe the same level. | C12 F4 Decline cites approach at its own reference. Closure remains pending. |
| R37 / A02, M02 | F1 continuation vs F4 rejection; test a close back inside after reaching the rolling high. | Returned prior structure breaks, including a break at C04’s exact frozen reference. The Discovery citation was a rolling-boundary scalar. | C04 F4 Watch cites the reclaim and F2 disconfirmation. No explicit match to the original rolling high or analytical closure. |
| R02 / A04, M03 | F1 controlled base vs F6 rotation; test loss of the cited support without reclaim. | Returned horizontal/zone observations with separate reference IDs. C13’s ID is distinct from the cited Discovery levels and the excerpt’s reference list. | C13 F1 Decline cites a controlled counterleg. No resolution of the specified test was recorded. |
| R34 / A03, M30 | F3 expansion vs F4 rejection; test a close back inside the compressed range. | Computed selected volatility scope. The visible excerpt reports a synchronized breadth source gap and supplies no ordered expansion against a frozen range. | C02 F8 Watch asks a separate source question. The F3/F4 test remains open. |
| R189 / A06, M03 | F6 balance rotation vs F2 breakdown; test failure to reclaim a known low. | Returned horizontal episodes and supply/demand observations for other explicit reference IDs. Separate roles of the cited older upper and lower references remain open. | C10 F3 UNKNOWN and C28 F2 UNKNOWN use different frozen references. No recorded analytical closure. |

Exact citation IDs, timestamps and archived responses carry the audit trail. Cases without deterministic reference continuity are documented at their original uncertainty level. Evidence omitted from the reviewer view is distinguished from a source gap. The full pre-trim dossier graph and raw inputs for the December run are unavailable in the ZIP, so it cannot establish the importance of every projection choice. The retained packets were near their byte ceilings. Neither those limits nor the review stages changed.

## Screening and timeframe scope

| Lane | Eligible | Requested | Observed | Requested but absent | Not requested |
| --- | ---: | ---: | ---: | ---: | ---: |
| 15m price | 519 | 400 | 400 | 0 | 119 |
| 1h price | 519 | 450 | 400 | 50 | 69 |
| 1h causal masks | 519 | 250 | 200 | 50 | 269 |

The actual union of price requests was **450 distinct contracts**. The two price lanes observed the same **400 contracts** in this archive, yielding **800 symbol-timeframes**. Causal masks are a separate evaluation layer. Nominations covered **662 symbol-timeframes across 401 contracts**, with 45 nominations lacking a citable row. Pack time slices and the screening wall budget constrained the run. A fixed provider cap of 400 remains unestablished.

There were 21 selected 15m reconstructions and 23 selected 1h reconstructions. The exact frozen cutoffs were **01:00 UTC** for 15m and 1h and **00:00 UTC** for 4h. The archived 4h context contains BTC and ETH claims. Separate interval clocks, aligned benchmark checks, and M33’s controlled same-contract 4h/5m fixture were exercised. No joined historical individual-altcoin 4h/1h/15m sequence or cross-interval conflict resolution was demonstrated. Missing higher-timeframe evidence remains a source limitation.

## Calculation and specialist assessment

**New independent arithmetic.** Recomputed **130** values from raw, retained Session 5 candles, using five exact contracts over 15m and 1h. Each calculation used the recorded history start, exact close cutoff and contiguous bars. The 13 fields were close, true range relative to prior close, Wilder ATR, displacement relative to prior ATR, candle-body fraction, 16-bar width, past-only quiet percentile, 16-bar efficiency and progress, both prior boundaries and both boundary distances. All agreed with the local oracle and the archived Basis values within the recorded tolerance. The largest error used 0.488% of its allowance. The source file SHA-256 was `ce3bebb8f247978d0611fba1f8d962c2ad11714a3e07cc9faa19843f7aea6638`.

The independent calculation seeded ATR from the first 14 valid true ranges, ranked 128 widths excluding the measured 16-bar window, and excluded the current candle from the prior boundaries. Efficiency with zero close-path movement is undefined, the remote body uses zero for a zero span, and missing or zero baselines do not authorize stronger claims. Inherited fixtures cover exact-start seeds, warm-up, zero values, future-prefix invariance and selected formation chronology. Earlier ATR seed and provider precision findings remain limited to their tested starts and scopes. The 1,592 December consistency checks are the retained Session 3 result. The December measurements were not recomputed from that run’s raw candles.

Verified arithmetic and tested rule order establish implementation behavior. The local ATR/tick buffers, pivot widths, fixed candidate ages, revisit counts, trial lookbacks, horizon and thresholds, including F3 displacement and M32/M33 variants, lack empirical calibration across assets and regimes. The archive cannot establish recall, false-positive rates, lead-time improvement or reviewer added value.

| Specialist scope | Demonstrated evidence | Required for the stronger scope |
| --- | --- | --- |
| Executed side and footprint | Native kline taker totals support bar-level delta and anchored bar CVD. | Exact aggressor-tagged trades or qualified per-bin executions are needed for price-level footprint, diagonal imbalance and comparable attempts for absorption/exhaustion. |
| Value and volume profile | Whole-bar quote/base sums support anchored VWAP. Price balance uses closed candle geometry. | A complete traded price distribution is required for POC/VAH/VAL, nodes and exact revisits. |
| Displayed depth | Selected timestamped native book snapshots. | Repeated comparable snapshots or execution evidence for depth changes, fills and replenishment. |
| Positioning and carry | Native reported OI and funding points. | Aligned OI, mark and multiplier history and properly classified funding rates, intervals and settlement history. |
| Liquidations and shocks | Price-shock behavior with later closed-bar responses. | Qualified observed forced executions with known history coverage, venue and units. |
| Sectors and catalysts | BTC/ETH benchmark relationships, selected relative residuals and fixture calculations. | Dated exact-contract peer membership and original publisher evidence with first-known timestamp and exact instrument linkage. |

Basis retained registered formulas, bounded screener execution and historical candle access. Historical operation is documented for the supported production allowlist, with sampled source and numeric qualification. Its platform features supply no additional qualified source data to these archived workflows.

## M32 and M33 decisions

| Requirement | M32 Wyckoff | M33 CRT + TBS |
| --- | --- | --- |
| Authoritative definition reviewed | November 23 specification §3 and November 14 consultation §D. | November 23 specification §4 and November 14 consultation §E. |
| Existing implementation assessed | The first 32 closed bars can establish two separated price boundaries. Later spring/UTAD, response, retest and opposing acceptance are directional trial geometry with explicit provenance and clocks. | A preselected completed 4h parent is joined to contiguous exact-contract 5m bars. The reducer checks an outside close, a distinct later inside close and competing outside holds. |
| Confirmed defects corrected | Ambiguous two-sided candle and incorrect effort progress endpoint. | Fractional-second child alignment and late parent receipt. |
| Offline verification performed | Mirrored direction, two-sided ambiguity, invalidating outside holds, missing/zero volume, close-to-close ratio and future-prefix invariance. | Mirrored body-break/reclaim, aligned child window, exact/fractional selection, missing 5m, preselection, late receipt, wick-only, expiry, outside acceptance and later response. |
| Authentic historical evidence available | December recorded 43 range candidates and one established price balance. On separately retained authentic inputs, 10 Session 5 and 14 Session 5.5 series all returned RANGE_CANDIDATE using their fixed first 32 bars. The December established balance could not be recomputed from raw candles in the ZIP. | All 44 December selected scopes returned SOURCE_GAP. No adequate retained predeclared 4h / 5m pair was found in the assessed material. |
| Previous classification | Defined and implemented as a shadow trial. | Defined and implemented as a shadow trial. |
| Final justified research classification | **OFFLINE VERIFIED COMPONENT** for frozen price-balance and trial event logic. The archived trial shows historical range/balance output. | **OFFLINE VERIFIED COMPONENT** for parent selection timing and exact body/reclaim geometry on controlled fixtures. Authentic historical demonstration remains **SOURCE UNSUPPORTED**. |
| Remaining unsupported components | Broader accumulation/distribution lifecycle, early stopping/climax/AR/ST and alternative range adoption as a full methodology, regime-comparable episode evidence, exact flow and after-cost usefulness. | Authentic aligned parent/child sourcing and independent parent-selection provenance, complete cross-timeframe decision region and stronger structural response/admission. |

Both methods retain shadow runtime status. The evidence supports small components at the stated fidelity. Source and empirical progression for the complete methods remains open.

## Final capability matrix

The family and method definitions and baselines below reuse the Session 2 matrix. The governing definitions remain the immutable blueprint §§8–9 and the November 23 method amendment. Verification cites existing tests or recorded oracles when that is the available source. `C` denotes selected closed-candle/component projection and `S` denotes specialist evidence. Historical execution counts are from the December archive unless stated otherwise. Classification applies to the stated component. **Empirical validation is outstanding for every row.** Production configuration has zero enabled detectors and zero enabled full CORE packs. The sampled remote scalar and causal layers and selected analytical engines still execute.

Family counts span the recorded candidate/reference evaluations and may exceed the number of selected symbol-timeframes.

| Family | Definition and required evidence | Implemented sequence and rivals | Broad and reviewer scope | Verification, historical execution and final classification |
| --- | --- | --- | --- | --- |
| F1 Controlled trend continuation / pullback | Confirmed ladder and impulse, known defense and opposing obstacle, orderly correction then renewed initiative | continuation tracks range/amplitude, retracement, proximity, defense or failure. Opposing trend, drift and reversion remain plausible. | Relative/progression cues and conditional correction pack; reviewer sees selected events and rival context. | 6A ladder/response/failure. 44 computed, three Discovery hypotheses, 12 final F1 interpretations. Historically executed price trial; broad ladder, participation and HTF coverage incomplete. |
| F2 Breakout/breakdown, acceptance and retest | Prior range/HTF boundary, separated pressure, break then hold/retest, obstacle and room | boundary_family uses buffered break and two later holds for acceptance; reclaim refutes straight break. F4/F5/F6 rivals. | Pressure/quiet, fixed 1h masks, selected closed-event citations. | 6A and 6C positives/negatives. 1,422 computed, 107 no-event; two Discovery nominations. Historical narrow subclass; general recall, upper-bit and fuller retest/room scope open. |
| F3 Compression-to-expansion or momentum continuation with room | Own-history quiet, known decision area, displacement and retention with room | compression_family joins quiet to reference, requires body/range/close position and tracks later retention. Sweep and F9 rivals. | Quiet/displacement precursors; reviewer sees selected geometry, room and source gaps. | 6A window and retention. 40 computed, four no-event; one Discovery and one final interpretation. Historical price trial; early lead time unverified. |
| F4 Liquidity sweep / failed-break reversal | Pre-known price-sensitive level, excursion, return and later opposing initiative | boundary_family tracks reclaim and later opposing response; renewed acceptance refutes. F2/F5/F6 rivals. | Pressure/narrow masks, same-reference comparisons. | 6A/6C. 1,436 computed, 93 no-event. Historical price geometry; stop orders and exact flow unobserved. |
| F5 Failed reversal / sweep continuation | Same original excursion and reclaim, reversal attempt fails, re-break and acceptance | Requires opposing attempt then re-break and holds. F2 without reclaim and renewed F4 are distinct. | Pressure and narrow masks, selectable reviewer rival. | 6A/6C no-reclaim negatives. 1,124 computed, 405 no-event, one final F5. Historical narrow sequence, fuller failed-MSS variant unverified. |
| F6 Range rotation / auction and true-profile value interaction | Defensible balance or qualified value area, edge response vs migration, room | balance_references/boundary_family/profile_rotation separate price balance from exact executed profile. F2 acceptance rival. | Quiet/pressure cues only; selected cards can expose price edges. | 6A price versus profile fixtures. Five computed, three no-event, 40 source unknown. Historical price component; true profile unsupported in run. |
| F7 VWAP / value-based mean reversion | Pre-known complete anchor, compatible balance, failed extension then recovery with room | value_reversion models conditional extension and response vs repricing. F1/F3 and new value are alternatives. | No dedicated broad path; selected M19 projections can expose anchored location. | 6A UTC/event anchor and negative regimes. Four no-event and 40 source unknown; no computed sequence in December. Offline-tested trial, not historically demonstrated here. |
| F8 Relative strength / weakness with local structural consequence | Aligned BTC/ETH and peer baseline, persistent lag-trained residual, local decision and room | relative_family links residual to reference and later structural consequence. Opposing residual invalidates. Sector/market repricing rivals. | BTC relative scalar cue, selected residual/structure for reviewer. | 6A lag/variance. 42 computed, two no-event, three final watches. Historical benchmark trial; dated peer/multi-benchmark confirmation open. |
| F9 Post-shock / post-liquidation stabilization or second-leg opportunity | Unusual shock, stabilization or second leg, actual qualified forced flows if labeled | shock_family measures smaller ranges, midpoint and renewed extreme. Recovery vs continuation. | Shock scalar and selected native OI questions; reviewer sees selected prices. | 6A witnessed-vs-price scope. 41 computed, three no-event, one final watch. Historical post-shock price geometry; liquidation subclass source unsupported in archive. |

| Method | Definition and required source | Implemented component and review scope | Verification, historical execution and final classification |
| --- | --- | --- | --- |
| M01 Confirmed swings, HH/HL/LH/LL | Causal, comparable OHLC pivots on selected interval | numerics.confirmed_swings/swing_ladder, C | Ladder/clock checks, 44 computed, R199 investigated. Historically executed. |
| M02 BOS / CHoCH / MSS | Pre-known closed swing break; opposing context, reclaim and displacement for MSS | structures.swing_breaks and method_engine.evaluate_methods, C | MSS negative/positive, 44 computed, two investigations. Historical trial. |
| M03 Horizontal S/R, supply/demand | Known zone, separated visits and meaningful response on selected OHLC | structures.swing_references, numerics.touch_episodes, method_engine.order_blocks, C | Levels/OB fixtures, 44 computed, two investigations. Historical price geometry. |
| M04 EQH/EQL / inferred liquidity pool | Same-side confirmed pivots, time-separated retreat and ATR/tick geometry | structures.equal_level_references, C | Cluster/causality checks, 44 computed, R06 investigated. Historical; stops inferred. |
| M05 Liquidity sweep / reclaim | Known level, excursion, reclaim and separate response on selected OHLC | family_engine.boundary_family, remote masks as cue, C | 6A/6C oracle, 44 computed, R139 investigated. Historical trial. |
| M06 Order Block candidate | Opposite candle in base, later closed displacement and BOS | method_engine.order_blocks, C | Birth at BOS, 44 computed. Historical price trial. |
| M07 Breaker / role-flip | Accepted failure of same prior zone, later opposite revisit | method_engine.zone_lifecycle, C | Same-zone retest fixture, 44 computed. Historical partial. |
| M08 Fair Value Gap | Three-bar non-overlap and meaningful displacement subclass | structures.gap_lifecycle, C | Birth/mitigation tests, 44 computed. Historical price trial. |
| M09 Inverse FVG | Prior gap, accepted distal break and later opposite retest | structures.gap_lifecycle, method_engine filtering, C | No instantaneous color flip, 44 computed. Historical partial. |
| M10 Mitigation / zone revisits | Known zone, first and subsequent visits, penetration and response | method_engine.zone_lifecycle, C | Revisit/breach tests, 44 computed. Historical partial, shares M07 machinery. |
| M11 OTE | Confirmed impulse, 62–79% pullback and independent zone | method_engine.ote, C | Confluence-negative, 44 computed. Historical contextual trial. |
| M12 Candle Range Theory variant | Preselected prior completed 1h/4h reference in blueprint, later reclaim/initiative | method_engine.crt, C. Automatic first UTC candle can use the analyzed interval including 15m. | Preselected-reference tests, 44 computed. Historical variant; full HTF alignment unshown. |
| M13 PO3 / AMD prototype | Predesignated balance, excursion/reclaim and subsequent move | method_engine.amd, C; default 00:00–08:00 UTC on 15m, 32 bars | Order/clock checks, 21 computed at 15m. Historical experimental variant. |
| M14 Silver Bullet | Primary-source timing with DST plus independent FVG/liquidity sequence | method_engine.timed_subclass, gap | Timing/DST only; 44 definition pending. Primitives implemented. |
| M15 Keepssy Reversal Model | Exact primary-source rules unresolved | Registry only, gap | Pending asserted in tests and archive. Defined only. |
| M16 Auction Market Theory | Balance/imbalance, edge interaction; complete comparable profiles for migration | method_engine.auction, family_engine.balance_references, C | Price vs profile check, 44 computed. Historical price component. |
| M17 Volume Profile POC/VAH/VAL | Complete price/size executions over qualified fixed session and bins | specialists.true_profile, S | Volume/tie/coverage checks, 0 computed. Offline tested; source unsupported in run. |
| M18 HVN/LVN / naked POC | True price bins, node policy and contiguous revisit history | specialists.profile_nodes/first_profile_revisit, S | Node/revisit fixtures, 0 computed. Offline tested; source unsupported. |
| M19 Session/anchored VWAP | Known anchor, contiguous whole bars with native quote/base volume | numerics.anchored_value, C and bounded card value | Q/V reset and variance distinction, 44 computed. Historical first moment. |
| M20 Statistical reversion | Past residual window, compatible balance and subsequent response | measurements.value_extension and family_engine.value_reversion, C | Past-only dispersion and negative regimes, 0 computed. Offline-tested, unshown in run. |
| M21 Real trade-side delta/CVD | Native bar taker totals for bar form, complete aggressor-tagged executions for exact flow | measurements.flow_divergence, specialists.trade_delta, C bar / S tape | Bar/tape scope check; 44 bar results, no exact tape. Historical bar component; tape unsupported. |
| M22 Footprint diagonal imbalance | Complete executed-side price rows with declared bins/ratio/minimum | specialists.footprint, S | Zero handling, min and diagonal stack tests; 0 computed. Offline tested; source unsupported. |
| M23 Absorption | Repeated actual aggression near level, little progress and later response | specialists.aggression_attempts, S | Actual-aggression and later-response tests; 0 computed. Offline tested; source unsupported. |
| M24 Aggression exhaustion | Several comparable attempts with declining executed aggression and progress | specialists.aggression_attempts, S | Volume-only negative; 0 computed. Offline tested; source unsupported. |
| M25 Order-book depth / walls | Timed native displayed price levels, repeated snapshots for changes | method_engine.depth_walls and economic_sources.py, S | Crossed/freshness and displayed scope; 10 computed, 16 economic observations overall. Historical point component. |
| M26 Open interest | Aligned native OI, mark, multiplier/units and price context | measurements.oi_decomposition and economic_sources.oi_observation, S | Unit/contribution tests; two native observations, 0 full results. Partial point execution. |
| M27 Funding / basis | Rate kind, actual interval and synchronized mark/index history | measurements.funding_basis, native premium-index route, S | Settlement vs forecast/interval tests; native reported points, 0 full results. Partial point execution. |
| M28 Reported liquidations | Scoped observed forced executions with sampling and exact units | specialists.liquidations, S | Modeled vs sampled negative tests; 0 computed. Offline tested; source unsupported. |
| M29 Relative strength and sectors | Matched closed benchmark returns plus dated exact peers and local structure | measurements.persistent_residual/sector_strength, C and bounded projection | Lag/variance and peer tests; 44 computed, full sector result unshown. Historical benchmark component. |
| M30 Volatility and market breadth | Own-history range regime and synchronized returns across known denominator | numerics.compression, context.build_context plus F3/F9 geometry, Basis scalar inputs, C | Quiet, shock and missingness tests; 44 computed and R34 investigated. Historical sampled component. |
| M31 News/events/catalysts | Original publisher and known time, exact contract relation | measurements.catalyst, S | Identity/first-known fixture, 0 computed. Offline tested, qualified operational source unshown. |
| M32 Wyckoff | Frozen established range, separated tests, later structural observations and comparable effort/result sources | `shadow_methods.wyckoff_shadow` freezes price balance and later candidate events. The comparable-volume trial is a separate excerpt. | **OFFLINE VERIFIED COMPONENT** for price geometry. December has 43 candidates and one recorded balance. Full lifecycle, broad qualification and volume interpretation remain partial. |
| M33 CRT + TBS | Exact preselected completed 4h parent and contiguous, eligible 5m children with a separate outside-close/inside-close sequence | `shadow_methods.crt_tbs_shadow` evaluates strict closed-bar chronology and supplied dates. Optional inputs are restricted to offline modes. | **OFFLINE VERIFIED COMPONENT** on controlled fixtures. **SOURCE UNSUPPORTED** for authentic historical 4h/5m execution. December has 44 source gaps. |

## Verification and blueprint disposition

New verification includes the actual versioned validators, exact archived request and rendered file hashes, accepted raw reply hashes, compatibility with the cutoff rollover correction, report rendering, 130 independent raw-candle calculations, two authentic M32 replay sample sets, and six focused regressions covering these changes. All six failed against the starting implementation and passed with the corrections. The full Ubuntu WSL suite passed all **765 tests in 957.688 seconds**, and configuration returned `VALID`. The 119-test focused WSL group covered the two-stage workflow, file transport, source-gated arithmetic and specialist behavior, and both shadow reducers.

The full archived replay retained **8 Discovery hypotheses, 8 verified source observations with interpretation pending and 28 historical Shortlist decisions**. The 15m cutoff advanced to 01:15 UTC in the recorded reconciliation. Subsequent applicability remains unknown. Archive SHA-256 `a1285d25d18a43f2226c56c39cf603d567357c592aa8548e6d1b3eeb02ba313e` matched before and after replay. The replay verified retained validators and rendering. Independent model authorship and a full December worker rerun remain unverified.

Representative operator output from applying the Session 4 validation and rendering to an in-memory copy of the archived records:

```text
Discovery packet omitted 601 observed symbol-timeframes.
Shortlist packet omitted 127 cards from reviewer comparison.
Investigations: 8/8 verified source observations; 8 interpretations pending, 0 unresolved.
Shortlist contradiction citations: 4 target another family; 0 have no explicit target in the supplied card.
Price coverage: 400 unique contracts across 800 observed symbol-timeframes.
```

The operator count of zero unresolved uses the stored `UNRESOLVED` state for investigations without a returned fact. All eight analytical interpretations remained pending.

| Blueprint disposition | Evidence-based status |
| --- | --- |
| Completed and demonstrated within the agreed scope | Sampled screening with exact observation sets, closed-bar price calculations, selected structure reconstruction, two archived review submissions, source-linked investigation, historical cutoff reconciliation, omission and contradiction attribution, and offline scope gates. |
| Implemented and empirically unverified | Local family/method trials, fixed causal masks, trial thresholds and ranking, question selection, reviewer usefulness, and reducer arithmetic. |
| Partially implemented | Full family coverage, full price/volume Wyckoff, joined timeframe analysis, position and carry histories, qualified room/obstacles, shortlisting across the omitted card population and investigation-to-interpretation closure. |
| Unsupported by the available evidence | Genuine footprint, profile nodes, exact executed-side attempts, observed forced-flow attribution, an authentic M33 parent/child sequence, representative labeled data for empirical rates, and complete source-defined M14/M15 methodologies. |
| Outside agreed offline scope | A new live market run, current recommendations, production admission, external model execution, trading connections and orders. |

Run the repository checks from the feature checkout in Ubuntu WSL:

```bash
unshare -Urn env PYTHONPATH=tests python3 -m unittest test_phase0_view test_shadow_methods test_ai_core test_file_transport test_session6a -v
unshare -Urn python3 -m unittest discover -s tests -v
unshare -Urn python3 -m researcher config validate
git diff --check
```

All research verification used a network-isolated WSL environment with archive or fixture inputs. The replay reported zero current handoffs and orders, with `trade_authorization=false`. No model/provider, configuration, dependency, worker, or review-stage changes were introduced. The new commit and its CI run are recorded in the delivery handoff.
