# Session 02 — Shared evidence and three-timeframe acquisition

Status **implemented and checked offline for independent supervisory review**.

- Reviewed baseline `b3e23475ae37cbe38d88fdafbc9bc943b613fd86`.
- Final implementation commit `7a5950e30c705a7c5495283ec62d6c36dd711d31` on `codex/d82-market-researcher`. The publication commit adds this report.
- Authority [D82 blueprint](../consultation/FINAL_BLUEPRINT.md), [I2–I3 roadmap](../consultation/IMPLEMENTATION_ROADMAP.md), and the Session 02 authorization. The consultation tree and [Session 01 report](SESSION_01.md) are unchanged.

## Implemented

- **I2, causal evidence.** Swing formation, confirmation and availability are separate. A pivot uses all its defining candles. An ATR-scaled reference also uses every candle needed by the Wilder seed and recursion. Availability is the latest dependency availability, using receipt as a conservative known-by time where publication is unknown. Reference identity and archived bytes remain stable. Recovered legacy references without dependency proof do not establish prospective timing. Swing breaks, continuation, OTE, and dependent structure calculations use the corrected timing. F3 remains explicitly retrospective where the reference was unavailable at formation.
- **I2, measurement integrity.** The existing evidence and batch receipts now retain individual columns, scoped formula and units, requested lookback, returned history where known, cutoff, lineage, field validity and missing reasons. The pack retains separate sets for valid fields, complete output rows and complete analytical inputs. None of those sets denotes complete instrument or methodology evaluation. Aggregate provider counters do not fill absent identities. Duplicates, fillers, explicit nonmatches, truncated results, failures and unassessed symbols remain distinguishable.
- **I3, acquisition.** Ordinary discovery interleaves explicit eligible partitions across qualified 15M, 1H and 4H lanes before optional work. The 4H Basis contract requires its own exact symbol, timeframe, interval of validity, schema and formula proof. In its absence, the existing official closed-candle path supplies a protected local sample, including non-benchmark instruments. It reuses the same histories for deeper analysis. Nomination and selected analysis retain independent timeframe branches. Historical retained replay keeps its original source scope.
- **I3, resources.** The original monotonic deadline is shared by acquisition, I/O admission and retry decisions. The old broad, pack, causal and investigation wall slices were removed from ordinary acquisition. The existing physical request envelope, bounded I/O and retries, stop-on-denial behavior and final point request reserve remain. Measured point latency, where available, informs the time reserve. The 50-symbol partition is a starting configuration within the retained client contract.

The existing 33 methodology concepts, nine families and 27 measurements remain. M14/M15 are unresolved and M32/M33 remain shadow methods. No new data store, additional workflow, provider activation, live research, model invocation, deployment, trading or expenditure occurred.

## Offline verification

The expected outcomes were fixed in the fixtures before verification. A delayed left candle moves pivot availability on all three intervals, an earlier ATR input can delay the reference further, and neither changes formation, confirmation or identity. Incomplete field output preserves the valid columns while leaving pack completeness false. A three-request allowance gives each timeframe one turn, and denial or deadline expiry prevents further dispatch.

| WSL command | Result |
| --- | --- |
| `PYTHONPATH=tests python3 -m unittest test_d82_evidence_acquisition test_retry_policy test_session55.DeferredRecovery test_session6a.NamedMethodOracles.test_m11_contextual_ote_is_not_a_standalone_fibonacci_signal` | 15 passed. Includes 15M/1H/4H availability, retained legacy identity, short history, wrong market/timeframe/cutoff/units, missing rows and fields, fillers, duplicates, truncation, qualification binding, and denial/deadline handling. |
| `PYTHONPATH=tests python3 -m unittest test_session3 test_session2 test_session6b.ResourcePlans` | 103 passed. The six resource-plan checks and the constrained-timeframe case also passed after the final plan accounting adjustment. |
| `PYTHONPATH=tests python3 -m unittest test_workflow_e2e.CompleteWorkflow.test_owner_command_real_scanner_both_passes_and_verified_zip` | Passed using synthetic API, model and host fixtures through the ordinary scanner, both review passes and ZIP verification. |
| `PYTHONPATH=tests python3 -m unittest test_recovery.RecoveryContracts.test_ordinary_recovery_call_graph_investigates_more_than_two_and_is_portable test_acceptance_final.OperatingAcceptance.test_changed_analyzer_revision_invalidates_a_same_cutoff_cache` | 2 passed. Separate focused checks for cache reuse, checkpoint coverage, a young listing and optional-field failure also passed. |
| `python3 -m researcher config validate` and `git diff --check` | Passed. No production detector or full CORE pack was enabled. |

## Gate coverage and open qualifications

| Gate | Session 02 evidence and boundary |
| --- | --- |
| G04–G05 | Offline verification covers the changed field contracts, independent mathematical values and P1 timing. Archived reconstruction provides no proof of earlier prospective knowledge. Other methodology-specific causal verification remains open. |
| G06–G07 | Exact partition and returned-field accounting, separate timeframe qualification and a real selected fallback route are implemented and checked offline. Current complete three-timeframe Basis coverage, current free rights, schema and formula equivalence still require authorization and source evidence. A 200-instrument call returning 60 rows does not yield observations for the remaining 140. Provider omission of an entire row still leaves its fields unobserved unless another qualified source returns them. |
| G08 | Offline checks cover fair turns, bounded start/retry and deadline admission. Current charged quota, throughput, finalization timing, and representative run-time performance are unqualified. |
| G09 | Independent nominations and selected analysis are wired for all three intervals. Full methodology redesign, completeness and empirical effectiveness remain outside this approval. |
| G10–G11 | Existing read-only and denial policies are preserved. Partial footprint does not establish complete CVD or volume profile. Advanced external chronological operators remain unverified. The historical composite 31/31 result is internal agreement. No new specialist or owner/model authority was inferred. |

The ordinary 4H complement is a bounded sample, so it cannot close current whole-universe coverage. Session 04 / I5–I6 still owns trusted owner-turn integration, the installed skill and actual owner delivery verification. Delivery remains `NOT_VERIFIED` where Session 01 specifies it. Session 05 owns operational qualification. Stop for independent review before Session 03.
