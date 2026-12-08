# December 4 offline implementation and verification

The accepted branch started at `8037411129310bc888ff44e8c25dd09ac7740362`. This session implements targeted corrections to investigation relevance, query failure isolation, selected higher-timeframe CRT evaluation and Windows checkout integrity. The wider analytical release remains partial. The separate [requirements register](MARKET_RESEARCH_REQUIREMENTS_2026-12-04.md) maps all 33 methodologies, nine families, consultation entries, analytical domains and Basis capability groups to their evidence and remaining dependencies.

The original November 13 blueprint governs analytical and source semantics. The November 23 AI decision and Design 1+ amendment govern the two-stage reasoning and evidence authority. The November 23 method amendment governs shadow M32 and M33 and incorporates the November 14 proposal within that scope. The December 1 decision governs the operational file transfer. The December 4 consultation identifies implementation questions and does not promote any requirement or provider capability. Prior B1/B2, Stage A2, archive-preservation, functional-closure and December 2 findings are retained within their original scope.

| Work package | Implemented or reviewed here | Remaining acceptance |
|---|---|---|
| WP1 requirements | Reconciled consultation inventory and prior individual method and family dispositions; added domain, workflow and source coverage sections. | Full requirement-by-requirement historical and empirical acceptance remains outstanding. |
| WP2 Basis | Compared official terminal and MCP publications, documented fees and quota claims, active allowlist and known retained samples. | Per-operation schemas, contract coverage, historical maximums, rights and actual account eligibility remain open. |
| WP3 numerical and evidence correctness | M12 explicit parent calls carry the original reference identity through the existing chronological reducer. Hash-pinned qualification files retain exact bytes on Windows checkout. | Broader analytical component and source qualification remains limited to the scopes recorded in the register. |
| WP4 methods | Added a controlled M12 path accepting a supplied 1H or 4H reference and contiguous compatible lower-timeframe bars. Delayed or missing children cannot establish the sequence. The same-interval branch remains a declared trial. | Qualified operational selection and authentic joined history are still needed. M14/M15 definitions remain pending. M32/M33 retain shadow scope. |
| WP5 continuity | Query failures keep precise causes, preserve valid independent observations, reject conflicting contents under one observation identity, and respect the existing quota and byte accounting. M12 fixture preserves other methods when explicit child coverage fails. | Provider-specific completeness and programme-wide failure handling remain separately qualified. |
| WP6 AI evidence | New records identify question, reference correspondence and remaining uncertainty independently of observation validity. The Shortlist receives these records through the existing projection, and the report counts different-reference observations separately. | Controlled checks establish representation and validation behaviour. An independent factual reasoning evaluation of model responses remains open. |
| WP7 investigations | Preserves hypothesis, support and contradiction citations, exact observation identity and references. Missing or different-reference observations leave the question unresolved. Same-reference evidence still requires the actual sequence and interpretation. | No Shortlist verdict can currently provide a separately validated analytical answer for each investigation. This remains incomplete implementation. |
| WP8 simulated provider contract | Deterministic synthetic temperature and humidity test covers mixed batches, optional and unsupported sources, missing and invalid fields, incompatible units and timestamps, completeness, rate limits, timeout, provider failure, duplicate identity and byte budget. | Simulated adapter behaviour only. |
| WP9 architecture | Reuses one worker, both stages, existing file exchange, reducers, planner and archive. No new runtime module, dependency or source operation. | Owner-host and external service qualifications remain separate. |
| WP10 verification | Baseline 784/784 and revised 787/787 passed under network isolation. The new M12 and simulated provider checks reproduced the defects at the baseline. Windows checkout validation, retained and synthetic replay, and December transfer readback passed within their stated scopes. | GitHub delivery identity and workflow results are recorded in the independent verification package. |

The December 2 transfer still binds the 8 Discovery rows and 28 Shortlist rows to the supplied requests. Both draft contracts validated. Four original files, the rendered evidence and acceptance receipt for each stage, remain unavailable in that transfer. The eight historical returned investigations retain their archived pending interpretations. The run had no current trade authorization. A new representation can preserve more fields from new observations, but it cannot recover information absent from that transfer.

The existing source operations remain the only ones enabled. The current limitations include missing authoritative M14/M15 rules, authentic joined M33 history, complete executions and synchronized order-book history, dated sector memberships and missing original December source bodies. Those are definition and evidence dependencies. The remaining software, empirical and external availability requirements are tracked in the register without attributing them all to source blockers.

Verification commands from a byte-preserving checkout on Linux:

```sh
unshare --user --map-root-user --net env PYTHONPATH=tests python3 -m unittest -v \
  test_functional_closure test_offline_query_contract test_ai_core test_session6a
unshare --user --map-root-user --net python3 -m unittest discover -s tests -v
python3 -m researcher config validate
git diff --check
```

The focused run passed 88 tests. A fresh Windows checkout with automatic line-ending conversion enabled passed all 39 Session 1 tests in Python UTF-8 mode. Configuration reported `VALID`, nine families, 31 baseline methods, zero production detectors and zero full CORE packs. The separate shadow method registry contains the other two methods. GitHub reported baseline workflow success for the exact starting commit. [Baseline CI](https://github.com/KasunKarandagolla/OpenBot-Trading-Lab/actions/runs/47176582130)

Fresh-process retained Session 5 replay reproduced both price lanes for five supplied contracts out of 519 source-reported eligible contracts. It recomputed the card, fact and review graphs. The separate synthetic replay matched 18 independent arithmetic comparisons, verified eight series hashes and checked 1,600 bar records for identity, units and availability.
