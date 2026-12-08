# Session 2 evidence — partial external discovery implementation

Observed in Codex Cloud on 13 November 2026. Machine-readable timestamps are
UTC. Branch began at `1c47940657339aa7fa058966ccca9528f3609a1c`;
the remote matched before edits. No Binance request, alternate network route,
Local exception, external API key, historical download or trading operation
was performed. The owner explicitly authorized partial Session 2 implementation
while carrying the earlier source dependencies.

## Actual final on-demand run

Command: `python -m researcher scan now --output work/session2-release-run.json`.
The recorded run began `2026-11-13T06:57:27.785971+00:00` and completed with
`operation_status=PARTIAL`, `mode=TARGETED_RESEARCH`, `PARTIAL_INVENTORY`.

| Dimension | 1H | 15M |
|---|---:|---:|
| Provisional names in scope | 5 | 5 |
| Requested | 5 | 5 |
| Recognized by returned identity | 5 | 5 |
| Validated provider-reported scalar execution | 5 | 5 |
| Returned requested names | 5 | 5 |
| Matched finite pass-through | 5 | 5 |
| Missing / failed requested names | 0 / 0 | 0 / 0 |
| Excluded provider filler rows | 15 | 15 |
| Truncated attempts | 0 | 0 |
| Qualified full CORE evaluations | 0 | 0 |
| Qualified family/method predicates | 0 | 0 |
| Closed output cutoff UTC | 06:00 | 06:45 |

The exact five spellings were `BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `FILUSDT`,
`1000PEPEUSDT`. Their independent exchange eligibility and multiplier metadata
remain unverified. Every calculation was the versioned finite width3 probe,
not full CORE or a historical compression/SMC/ICT detector. Provider-reported
scalar execution is distinct from source accuracy and complete input history.
All true-specialist and strategy coverage remains zero; shortlist is empty.

Final run: **5 HTTP requests** including the three-step MCP startup, **2 logical
screens**, **90,208 response bytes** (18,096 screen bytes), **6,212 ms** summed
HTTP durations, **6,239 ms** wall time; request p50 **713 ms**, nearest-rank p95
**2,272 ms**. No HTTP/tool failures or recovery requests. Actual charged quota
units were not returned. No sustainable free cadence is established.

Two earlier implementation runs also succeeded: together ten HTTP requests,
four screens and 180,413 bytes. A final bounded run verified the added evidence-hash
capability gate. All three runs consumed **15 recorded HTTP requests / 6 screens /
270,621 response bytes**. These are bounded observations, not cold/warm cache
or endurance qualification.

## Remaining qualification

- Official inventory and aggregate cheap observations remain blocked by the
  previously recorded Binance 451. The denied route was not retried. No
  independently qualified alternative exists. Eligible universe denominator
  remains **null**, not five or zero.
- Genuine independent quiet-tail partitions: **zero sent**. Synthetic 50+7
  partition and selection tests are code verification only. No actual lower,
  medium, young or multiplier cohort qualification is claimed.
- Independent numerical oracle: **unverified**. Existing **167/167** same-Basis
  input arithmetic checks remain intact. No new independent historic sample was
  available; ATR seed/warm-up, general percentile, volume definitions and event
  semantics remain gated.
- Quotas: keyless public use as documented in Session 1; actual charged units
  absent; no 429 observed live; no continuous/scheduled mode enabled. Offline
  tests cover 429/Retry-After and denial handling.

## Artifacts and reproducibility

- `live-run-final.json`: normalized scalar observations, exact pack/calculation
  membership, failed/missing/filler accounting, source cutoffs, formula/schema
  hashes, transport receipts, disabled requirements and safety fields.
  Redundant `provider_status` is omitted; its source is the versioned manifest.
  The original report's byte hash is retained. Raw MCP bodies and private
  response headers are not retained; source-body hashes are in receipts.
- `initial-run-receipts.json`, `validation-run-receipts.json`: earlier run resources, coverage and public
  transport receipts, so session costs are not silently discarded.
- `runtime-performance.json`: combined measurements for these three runs only.
- `test-results.txt`: **80 tests passed**, including existing 167 arithmetic
  comparisons, exact and provisional identity, 50+footer membership, fillers,
  hidden truncation, missing/failed IDs, frozen clocks, error isolation, 200
  tool errors, 403/451/429, budgets, no credentials, non-veto entry routing and
  read-only boundaries. Synthetic cases are labeled in the test source.
- `config-validation.json`: 9 families / 31 methods, zero enabled full CORE or
  strategy detectors, fixed on-demand/read-only policy and immutable design hashes.
- `SHA256SUMS.json`: curated evidence and implementation/reference hashes;
  excludes itself.

See [the runbook](../../../docs/implementation/SESSION_02_RUNBOOK.md) for the exact
owner snapshot and bounded independent-sample requirements. No API key or secret
value is requested. Session 3 implementation has not begun.

## 2026-12-08 S2 analytical-intelligence controlled demonstration

This continuation adds one controlled artifact. It does not replace or
reinterpret the historical Session 2 run above.

- `s2-controlled-integrated-report.json` (14,663 bytes, SHA-256
  `f0ab07aa9ea66bde446b6895e92606a1dec3b7dc02a84eedb54714edfbe9b1d8`) is a
  compact projection of the ordinary two-stage workflow exercised by
  `tests/test_workflow_e2e.py::CompleteWorkflow`. It is
  `SCRIPTED_SYNTHETIC_END_TO_END_WORKFLOW`: source adapters and AI replies are
  local fixtures (`SimulatedApp`; no model was called), and there were zero
  external market or Basis requests. The report's owner-shaped `mode` is
  retained as `underlying_report_mode: LIVE` only to show the shape under test;
  `run.mode` is `LIVE_SHAPED_SYNTHETIC_SIMULATION`, `synthetic` is true, and
  `trade_authorization` is false.
- Workflow and research states were `COMPLETED` and `AI_RESEARCH_COMPLETE`;
  two native stages were dispatched. The report contains 34 reviewed cards,
  34 developing watches, 34 market findings, two conditional-research
  candidates, zero strict handoffs, one investigation with one `orderflow_read`
  specialist observation, and a cited Discovery market view. One recoverable
  source fault (`PROVIDER_OR_CONTRACT_FAILURE`) was retained while valid work
  continued. One conditional candidate has `ROOM_OBSERVED`; the other is
  `ROOM_UNKNOWN` because its nearest obstacle expired. Both carry
  `ECONOMICS_UNKNOWN`; no strict candidate is claimed.
- The investigation answer is `UNRESOLVED` with an explicit reason: the
  acquired participation observation is not linked to the original reference.
  This is a justified unresolved outcome, not a resolved live-model result.
- Reproduce the underlying workflow offline with
  `python -m unittest discover -s tests -p "test_workflow_e2e.py" -v`.
  The JSON is a small curation of the generated report, not another live run.
  See `docs/implementation/PROGRESS.md` for gate-by-gate acceptance.
- `SHA256SUMS.json` binds this artifact and the delivered implementation files.
  Synthetic evidence does not establish authentic production qualification.
