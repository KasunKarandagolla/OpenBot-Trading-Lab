# D82 Session 05 offline regression

## Tested revision

- Reviewed control `2ad8e946584638d03173ca6222cb4689e29cf76f`.
- Tested implementation `786c79653b4a914dd2f3781858c46825a04e15fb`.
- Proposed installation `9dc7817dd8f1f87c99d96a352773e46701dd5341` preserves the tested runtime, tests, CI and repository integration skill byte for byte. It adds the exact target skill and clarifies instruction precedence. The handoff commit adds documentation only.
- Runtime tree `6ffbe21a6e6decbe4c6000688bc32e2a9ecb190d` and test tree `e8cbf8d6705a579eaba10d2cc151aa24a5aab018`. The consultation tree is `622951e7678412e80147b81c52a617f93a9efa42` at both the reviewed control and installation revision.

## Complete suite

Run from a clean Linux or Ubuntu WSL checkout, with networking disabled:

```bash
unshare -Urn python3 -m unittest discover -s tests -v
unshare -Urn python3 -m researcher config validate
git diff --check 2ad8e946584638d03173ca6222cb4689e29cf76f..HEAD
```

`config validate` returned `VALID`. The complete local run distributed the
`unittest` discovery set across four separate Linux checkouts at the tested
revision. The check against `unittest` discovery found all 967 test IDs
exactly once. The log tallies below count failed subtests separately from
failed test methods.

| Shard | Test methods | Passed | Failed methods | Errored methods | Seconds |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0 | 251 | 249 | 2 | 0 | 413.769 |
| 1 | 249 | 248 | 1 | 0 | 522.344 |
| 2 | 211 | 207 | 4 | 0 | 827.496 |
| 3 | 256 | 255 | 0 | 1 | 285.032 |
| Total | 967 | 959 | 7 | 1 | |

The seven failed methods produced eight failed assertions because one contains
two failed subtests. The full suite is red. The CI job on the tested
implementation also failed its full regression step. The failure dispositions
below come from the local runs. The CI remains configured to run the full
suite with networking isolated and has no skips for inherited failures.

A separate network-isolated run of the eight affected test methods on the
reviewed control reproduced all eight failed assertions and the one error
in 155.689 seconds. The complete ordinary D82 test module passed 12 of 12 on
the installation revision with networking disabled.

```bash
# In the installation checkout
unshare -Urn env PYTHONPATH=tests python3 -m unittest -v test_d82_research_loop
```

| Failing test or subtest | Tested result | Classification and scope |
| --- | --- | --- |
| `test_file_transport.FileTransport.test_scanner_investigates_file_selected_rivals_and_reports_zero_handoffs` | Old Shortlist has zero dossiers where the fixture expects at least three. | Inherited historical compatibility issue. The fixture passes `ai_research` and drives the historical staged file packets. Ordinary D82 uses `research_exchange` and its own investigation loop. |
| `test_offline_archive.OfflineArchiveTests.test_source_round_trip_and_recomputed_outputs` | Outputs reproduce with `REPRODUCED_OFFLINE_PARTIAL_OUTPUTS`; the fixture requires complete status. | Superseded historical expectation. The synthetic archive reproduces its outputs while preserving partial coverage. The retained authentic archive reproduced independently within its supplied scope. |
| `test_recovery_coverage.RecoveryCoverage.test_519_inventory_selective_adaptive_history_exceeds_old_twenty_and_warm_reuses` | Three non-context alt investigations versus a minimum greater than 20. | Superseded legacy expectation. This direct diagnostic fixes an investigation count and later checks the old 80-request cap. The ordinary scanner uses reviewed lane coverage, material inquiries and weighted transport. |
| `test_consolidated_coverage.OfflineCoverage.test_broad_price_coverage_is_protected_before_retained_causal_fault_scenarios` (`successful=4` and `successful=6`) | The assertion expects all 15M partitions before 1H; the scheduler interleaves them. | Superseded legacy expectation. The direct compatibility test asserts sequential partition order. The ordinary scanner verifies each of the three lanes independently. |
| `test_consolidated_coverage.OfflineCoverage.test_sampled_history_dispatch_validation_completion_and_warm_readback` | The old deterministic lottery yields `QUIETUSDT` where the fixture expects `AUDITUSDT`. | Inherited historical compatibility issue. The direct diagnostic asserts a particular symbol under the legacy limited sample path. The exact choice is outside ordinary D82 completion. |
| `test_workflow_lifecycle_recovery.WorkflowLifecycleRecovery.test_archived_ai_core_smoke_runs_both_stages_on_shipped_source` | Native Shortlist is `AI_INPUT_INVALID`; output is `PARTIAL`. | Inherited historical compatibility issue. The archived native smoke drives a separate stage protocol, which remains isolated from the keyed D82 file worker. |
| `test_workflow_lifecycle_recovery.WorkflowLifecycleRecovery.test_zero_candidate_market_can_complete_with_a_cited_null` | Native shortlist is empty, but two conditional candidates remain. | Inherited historical compatibility issue. The fixture drives the legacy native interpretation. The actual ordinary D82 scanner verifies a cited `COMPLETE_EMPTY` with its own scope and decision contract. |
| `test_compact_native.CompactNative.test_concurrent_polls_issue_only_one_permission` | A concurrent legacy native status poll returns `RUNNER_ALREADY_ACTIVE` at the one-second guard. | Inherited historical compatibility issue. The test drives the old compact dispatch `status` and lease, separate from the ordinary `file-status` and keyed restart. |

The common scan entry point rejects requests that mix `research_exchange`
with `ai_research` or `native_review_dir`. `run_file_job` selects the keyed
D82 protocol. The targeted ordinary suite passed all 12 tests on the
installation revision. It covers all five scanner outcomes, independent
15M/1H/4H coverage, filed AI exchanges and report revisions, dependency
refresh, exact delivery readback checks, same-token recovery, and 90 weighted
Binance requests with correct weight exhaustion. Scanner and coordinator
fixtures use synthetic or scripted data and replies.

A separate retained Session 5 archive replay returned
`REPRODUCED_OFFLINE_OUTPUTS` with five evaluated records in each supplied price
lane (15M and 1H), 514 records outside the supplied scope, two explicit
`OFFLINE_SOURCE_UNAVAILABLE` faults in the capture and zero market requests.
Archive payload SHA-256
`22fd1004c6b6232dc7c9a7692f18203dd29925693cc3fad3469a2375643d065b`.
Recomputed outputs SHA-256
`ed943a18c68f8015dd3903fb564b1a57b0d92ba886199de5ae5f2704fb9efa8e`.

The raw logs remain in the local ignored `work/session05/` directory. Their
SHA-256 digests are recorded for verification.

| Log | SHA-256 |
| --- | --- |
| `verified-0.log` | `cdaa9bc460e609c56725b1fc39e464980f819639cc88ed621651aced6496b1e3` |
| `verified-1.log` | `f38938f43f6508b692cde519acddebc214f5b09e0cbbdc59781603d8058bacb0` |
| `verified-2.log` | `e42d1a7af93ed50be1d6729b3ff33c56bfe888a7ea239e1cccf42b477716056f` |
| `verified-3.log` | `2175ce0e8d80fc87aff69f67ed19e551fa68e1bc3390f239614b2d02e837027a` |
| `baseline-targeted.log` | `7f87fdbfc526170cb2232504ac472c1f1b0b6f52d9f15256e79b786fc20ddccd` |
| `ordinary-d82.log` | `165b85d99179d1b7e4b897c03ca9ec3812e4c4ba35943c7265f5058473ebc17c` |
