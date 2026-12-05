# Offline analytical continuation — 5 December 2026

Starting branch `feature/external-first-market-researcher`, commit
`1940263ecf42abb361124c431bb89034f01d8018`. This is a partial development
increment, not programme acceptance. The original blueprint governs market
semantics; the AI decision and Design 1+ govern the two reasoning stages; the
December 1 file decision governs file-mode exchange. The November shadow
amendment governs M32/M33. The independent consultation is an assessment, not
an overriding specification. No market-data or model calls were made.

The existing [requirements register](MARKET_RESEARCH_REQUIREMENTS_2026-12-04.md)
retains individual M01–M33 and F1–F9 statuses, previous historical evidence,
source dependencies and remaining requirements. Its December 5 rows record
this increment; its earlier rows are historical dispositions, not a claim of
complete methodology or family qualification. All methods remain empirically
unverified. M32 and M33 remain shadow-only.

## Implementation and evidence

| Requirement and previous limit | Current implementation | Controlled evidence and remaining scope |
| --- | --- | --- |
| R41/R42: only the first same-reference reclaim question had typed resolution. | `ai_core._opposing_response_test`, `investigate_opportunities` and file policy `M05_SEQUENCE_V2` resolve a later opposing response versus subsequent acceptance, while retaining events after the first answer. The old `M05_RECLAIM_V1` contract remains readable. | Market-bar fixtures, mirrored direction, accepted-rebreak counterexample, missing/incompatible evidence, citation and policy tests in `test_functional_closure.py` and `test_phase0_view.py`. This does not certify a complete F4 formation or other investigation objectives. |
| R09/R34: shared boundary observations could precede reference availability or include future/incomplete bars. | `family_engine.boundary_family` starts after reference availability, excludes unseen future observations, checks sequence continuity and treats a closed but unreceived bar as incomplete history for F2/F4/F5/F6. | Mirrored, fractional-time, future, delayed-receipt and gap checks in `test_session6a.py`. Historical reports remain unchanged; new replays may differ. |
| R10/R34: M12 accepted a supplied parent but had no reusable causal parent selector. | `method_engine.select_crt_parent` chooses the most recent completed and received 1H/4H parent at a declared time, freezes its selection and source-bar lineage, and makes it available through the supplied M12 input. The supplied M33 shadow path reuses it. | `test_session6a.py` and `test_shadow_methods.py` cover 1H/4H, source gaps, late receipt, wrong identity, zero range, child gaps, future history and equivalent UTC times. No automatic persistent routine parent selection or qualified live joins are claimed. |
| R35: latest missing same-edge volume could obscure an earlier comparison; a final response stopped later invalidation from being recorded. | `shadow_methods._range_effort` returns each successive same-edge comparison, including unknowns, with frozen-range availability; `wyckoff_shadow` retains later opposing acceptance. | Synthetic mirrored edge and lifecycle checks in `test_shadow_methods.py`. Its fixed-first-32-bar range trial, full lifecycle and empirical acceptance remain incomplete. |
| R36: M33 could select a parent before receipt and stop after a response. | `shadow_methods.crt_tbs_shadow` validates parent and follow-up receipt timing and records later rebreak and acceptance after reclaim. | Synthetic timing and directional chronology tests in `test_shadow_methods.py`. Authentic aligned parent/child sources, complete lifecycle and promotion remain unverified. |
| R24/R25: M25 represented current displayed depth but not a bounded comparison of timed snapshots. | `method_engine.depth_sequence` compares quantities at shared visible prices, reports unmatched levels and irregular sampling, and marks gaps as incomplete through `specialist_method`. | Synthetic arithmetic, identity, timing, envelope and gap tests in `test_functional_closure.py`. A snapshot difference is not proof of individual order additions/removals, executions, hidden orders or continuous depth. |

## Investigation capability

| Objective | Evidence and supported scope | Remaining status |
| --- | --- | --- |
| Same-reference reclaim before outside acceptance | One original frozen M05/F4 reference, complete selected observation window and decisive event; `SUPPORTED`, `CONTRADICTED` or `UNRESOLVED`. | Existing `M05_RECLAIM_V1`; question-level only. |
| Later opposing initiative after reclaim before accepted rebreak | Same reference and complete ordered M05/F4 timeline, distinct reclaim and later response or acceptance, and the investigation observation citation. Later events are retained. | `M05_SEQUENCE_V2`; controlled tests only, not actual model reasoning or full formation certification. |
| Other requested analytical questions | Existing source and measurement components can inform questions. | Explicit question-level deterministic closure is not generally implemented; leave interpretation unresolved where unsupported. |

## Methodology and family disposition

The prior dispositions below are inherited from the linked December 4 register,
not independently rerun historical qualifications. `H` means a historical
component was demonstrated within its stated narrow scope; `C` means a
controlled component was verified; `D` means a definition is pending; `S`
means a shadow trial. None means a complete or empirically effective method.
Source-dependent historical demonstrations remain unavailable where noted in
the register. This increment adds controlled evidence only; all 33 methods
remain empirically unverified.

| Method | Previous → current disposition | Remaining principal work |
| --- | --- | --- |
| M01 swings | H → H | Comparable multi-timeframe ladders and protected references. |
| M02 BOS/CHoCH/MSS | H → H | Complete transitions, displacement and response. |
| M03 support/resistance | H → H | Full reference and zone lifecycle. |
| M04 equal levels | H → H | Causal clustering and broader historical validation. |
| M05 sweep/reclaim | H → H + C question scope | Full response/formation qualification and general questions. |
| M06 order block | H → H | Full causal birth, consumption and scope validation. |
| M07 breaker | H → H | Accepted failure and later opposite-side retest. |
| M08 FVG | H → H | Geometry versus displacement-qualified lifecycle. |
| M09 inverse FVG | H → H | Accepted breach and later inverse retest. |
| M10 mitigation | H → H | Independent visits, response and invalidation. |
| M11 OTE | H → H | Causal impulse selection and independent context. |
| M12 CRT | C incomplete → C selected-parent component | Routine persisted parent policy and authentic aligned sources. |
| M13 AMD | H experimental → unchanged | Session definition and full stage interpretation. |
| M14 Silver Bullet | D + C timing → unchanged | Authoritative variant and independent sequence. |
| M15 Keepssy | D → unchanged | Authoritative operational rules. |
| M16 auction | H price component → unchanged | Qualified value migration and complete auction history. |
| M17 volume profile | C → unchanged | Complete authentic executed-price observations. |
| M18 profile nodes | C → unchanged | Qualified profiles and continuous later visits. |
| M19 anchored VWAP | H component → unchanged | Anchor policies, continuity and qualified variance. |
| M20 statistical reversion | C → unchanged | Complete authentic formations and independent evaluation. |
| M21 delta/CVD | H bar component → unchanged | Complete trade tape, anchor continuity and divergence. |
| M22 footprint | C → unchanged | Qualified price-bin executions and convention matching. |
| M23 absorption | C → unchanged | Comparable authentic executed attempts and response. |
| M24 exhaustion | C → unchanged | Authentic repeated aggression and progress histories. |
| M25 depth | H point component → H + C sampled sequence | Continuous qualified depth and source-specific semantics. |
| M26 open interest | H point component → unchanged | Aligned native history, multiplier and marks. |
| M27 funding/basis | H point component → unchanged | Aligned settled/predicted rates and intervals. |
| M28 liquidations | C → unchanged | Qualified observed forced executions and sampling. |
| M29 relative strength | H component → unchanged | ETH/sector alignment and dated memberships. |
| M30 breadth/volatility | H component → unchanged | Complete aligned denominators and regime evaluation. |
| M31 catalysts | C → unchanged | Qualified original publisher and contract mapping. |
| M32 Wyckoff | S + C → S + expanded C | Causal range management, full lifecycle and qualification. |
| M33 CRT+TBS | S + C → S + expanded C | Complete chronology, authentic joined data and promotion gates. |

| Family | Previous → current disposition | Remaining principal work |
| --- | --- | --- |
| F1 trend continuation | H → unchanged | Complete defended structure, participation and room. |
| F2 breakout | H → H + C boundary clock | General acceptance/retest, room and qualification. |
| F3 compression | H → unchanged | Broader formation and prospective usefulness. |
| F4 sweep/reversal | H → H + C boundary clock and question | Complete opposing response and source qualification. |
| F5 failed reversal | H → H + C boundary clock | Complete failed-reversal sequence and qualification. |
| F6 range/auction | H → H + C boundary clock | Qualified true value, migration and rotation. |
| F7 value reversion | C → unchanged | Authentic full formation and anchor context. |
| F8 relative strength | H → unchanged | Multiple benchmarks, dated peers and local consequence. |
| F9 post-shock | H → unchanged | Complete recovery/continuation and covered forced flow. |

## Open work and dependencies

- **Ordinary software:** broader investigation objectives, persistent causal parent selection in routine research, full M01–M13 structural lifecycles, expanded M32/M33 range and response lifecycles, complete specialist integrations, AI evaluation fixtures and capability-specific coverage reconciliation.
- **Definitions:** M14 Silver Bullet variant and M15 Keepssy exact rules remain unresolved; do not invent them.
- **Sources and history:** exact compatible 1H/4H/15M/5M parent-child histories, complete execution/footprint and profile windows, historical synchronized depth, dated sector mapping and original publisher evidence need qualification. The missing original December stage material cannot be recreated by replay.
- **Empirical and operational:** independent actual model evaluation, prospective usefulness, provider rights and sustainable cost, owner-host permissions and downstream Deep Analysis acceptance remain separately unverified. These are not established by synthetic tests or the retained five-contract replay.
- **Authorization:** no live screening campaign, additional Basis operations, model requests, paid services, credential access, promotion, orders or permission changes were authorized by this work.

## Verification

The clean full-suite baseline exited successfully under network isolation; its temporary Linux log was lost at environment shutdown, so its test count cannot be independently reported. A subsequent earlier implementation snapshot passed 799 tests in 798.465 seconds. Before the last delayed-bar correction, focused Linux tests passed 96 tests; configuration validation returned `VALID`. The complete current-code suite is tracked separately in the final evidence package. Windows native-runner tests cannot use `fcntl`; their Windows failure is a host limitation, not a passing regression.

A newly generated, network-isolated replay before the last delayed-bar correction processed five supplied contracts in each price lane. The retained source identified 519 records overall, leaving 514 outside the supplied slice. Two source checks were unavailable; no handoff was produced. Replaying the newly generated archive reproduced its output, including with `PYTHONHASHSEED=11`. This is a new replay, not a reconstruction of the missing December original report or proof of present-market effectiveness.

A separate `synthetic-6b` replay before the last delayed-bar correction processed three fictional contracts per price lane and produced two simulated handoffs. Its archive reproduced with `PYTHONHASHSEED=37`. No network or model requests were made; these synthetic outcomes do not demonstrate authentic market coverage or empirical usefulness.

After the delayed-bar correction, focused Linux verification passed 97 tests. Both replays were repeated and their new archives reproduced independently with the same seed choices. The retained and synthetic payload hashes are `483b539bcc57f5fabfd0691cca484a0f43a8694d1da8ecb2e7b505878c189c3e` and `a33fd0d32060094090b5c8cade9fba76c351d0bd716ff6cfd5bf160ff451aac9`. Their stated coverage and synthetic/authentic distinctions remain.

After the parent known-at field was added, the same 97 focused tests passed again. The retained and synthetic archives were regenerated and reproduced using seeds 11 and 37. Their final payload hashes are `305df246e8fd943c451b99bf515c1b3dd467bc633e415c6655e7fce6b41553d0` and `4c285ea422f97483683ac69198c87806be9839ae71fa24141249c01906c54e45` respectively; their output hashes and coverage scope are unchanged.

The complete current-code regression passed **803 tests in 808.224 seconds** in a separate Linux checkout with networking disabled. The changed source and test files were copied byte for byte from the development worktree. Configuration validation returned `VALID` and `git diff --check` passed. This does not establish production qualification or empirical research effectiveness.
