# Offline verification and analytical comparisons

Run from the repository root in Linux or WSL. The GitHub workflow runs the
complete suite with the network namespace isolated. Configuration validation
reported VALID with nine families, 31 configured non-shadow methods, two
registered shadows, zero enabled production detectors and zero full CORE packs.

```bash
mkdir -p work
sudo unshare --net -- setpriv --reuid "$(id -u)" --regid "$(id -g)" --init-groups --reset-env \
  python3 -m unittest discover -s tests -v
python3 -m researcher config validate
git diff --check
```

## Focused changes and file-worker example

```bash
PYTHONPATH=tests:. python3 -m unittest -v test_d82_session02a \
  test_d82_evidence_acquisition test_d82_method_intelligence \
  test_d82_session01 test_d82_research_loop
PYTHONPATH=tests:. D82_SESSION02B_EXAMPLE="$PWD/work/synthetic-report.md" \
  python3 -m unittest -v \
  test_d82_consolidated_reliability.PublicationReliability.test_full_universe_ordinary_worker
```

The ordinary authoring and publication fixture exercised the real owner-keyed
file worker, scanner, evidence index, bound submissions, revision and artifact
seal. It used network-isolated synthetic sources and scripted answers. All 520
eligible fixture contracts appeared across three independently timed lanes.
The example applies a conditional range, gives an independently justified point
of reassessment and leaves structural room unknown for its submitted cases.
The separate higher-lane fixture binds a 4% intervening obstacle to the same
candidate and rejects it once invalidated. The ordinary 175-bar complement
fixture tests an actual quiet-to-expansion path through remote-close/native-RVOL
complement, including retention and new progress from the original response.

The [published example](synthetic-report.md) is the exact synthetic Markdown
artifact copied after the local worker verified publication. Its SHA-256 is
`d1a4ce6733c36d7b67340e12d16f325f6cfe061c763642416075207a5a34d9ca`.
The full synthetic evidence index can be regenerated with the fixture. The
public package carries the report only to keep the review lightweight.

## Equal-input comparisons

```bash
PYTHONPATH=. python3 docs/implementation/d82-session01/verify_retained.py "$D82_ARCHIVE"
PYTHONPATH=. python3 docs/implementation/d82-session02a/verify.py --archive "$D82_ARCHIVE" --variant basic
PYTHONPATH=. python3 docs/implementation/d82-session02a/verify.py --archive "$D82_ARCHIVE" --variant transition
PYTHONPATH=. /usr/bin/time -v python3 docs/implementation/d82-session02a/verify.py --variant transition
```

The retained verifier requires the original independently hash-pinned archive.
Run the same script from a detached Session 02A checkout for its transition
comparison, or run it by absolute path from the Session 01 root with
`--variant baseline` to check B1. B0 and B1 below use the previously recorded
equal-input Session 02A measurements. The direct 02A/02B comparison replayed the
same archive and exact compatible windows on this host.

| Comparator | Observed scope and outcome |
| --- | --- |
| B0 simple price, range, relative and volume | Eleven available prices, ten aligned return/range observations, nine participation and benchmark-relative observations. 0.029 s in the prior test. |
| B1 accepted Session 01 comprehensive | 341 method rows. Ten windows with transitions, one outside nominations, in 5.079 s in the prior test. |
| Session 02A compact, direct replay | 11 windows and 2,013 bars. Ten windows with transitions, one outside nominations. 0.262 s of reduction and 127,658 payload bytes. |
| B2 corrected compact, direct replay | Same ten/one windows. Additional competing/failed witnesses raised exposed buffered breaks from seven to nine and reclaims from ten to twenty. The revised F3 output reported one failure. The 02A output had reported one advancement and no failure. Reduction 0.321 s, 195,812 bytes. |
| B3 richer episode approach | Design alternative remains unpromoted. Neither the observed transition counts nor the limited archive measures recall equivalence, predictive benefit or economic value. |

Most of the eligible instruments lack retained exact candle windows in this
archive. Computational differences and witness counts apply to the matched
windows. The counts cannot establish missed market-wide opportunities or early
discovery superiority.

## Resource measurements

| Measurement | Recorded result and scope |
| --- | --- |
| Ordinary acquisition control | Six fixture native broad calls asked for 1,050 bars across two symbols and three timeframes. The 175 request preserves call count. The configured Binance request weight stays at two for a 159-to-175 extension. A 33-to-175 RVOL-only extension changes that configured weight from one to two and queries 142 extra bars for 16 post-warm-up observations. |
| Exact history reuse | Three lane-specific subsequent questions reused the existing compatible windows and original receipts. The broker made zero further calls in that control. A 300-bar or rolled scope still needs exact compatible input. |
| Full-size synthetic reducer stress | 1,560 windows and 248,040 bars, zero source requests, 26,643,271 compact payload bytes, 68.153 s reduction and 531,952 KiB process peak during concurrent verification. The earlier Session 02A run reported 23.273 s and 19,952,685 bytes in its own timing conditions. The new payload size is directly comparable. The timings differ in contention and should not be interpreted as a live latency ratio. |
| Integrated synthetic file worker | 1,560 comparison rows, 1,567 fixture history reads, 45.959 s to verified synthetic publication and 47,698,780 serialized evidence bytes. The timed invocation also ran focused tests. Its process peak was 876,124 KiB. |
| Exchange files | Two request files totaled 82,080 bytes. Their evidence-text projections totaled 82,078 bytes. The overview was 19,504 bytes and comparison 570,111 bytes. These are generated files available to the Researcher. Actual selective reads, model-facing tokens, model time and live acquisition cost were not observed. |

The earlier retained operational baseline recorded actual source requests and
elapsed time for a different code revision. The offline figures here are
fixture-processing measurements. The existing publication reserve protects
the deadline when acquisition or detailed evaluation cannot finish.

## Local regression results

The eight network-isolated shards discovered 1,027 tests. The initial run had
1,017 passes, three private skips, three workflow timeouts and four errors from
the bytes in the staged Session 03 evidence copy. All three timed-out workflow
tests passed in a serial rerun in 178.538 seconds. The 14 Session 04 source
controls passed after staging Session 03 evidence with LF endings. The final
focused checks passed 38 tests in 9.122 seconds. GitHub Actions runs the entire
suite serially from the exact review commit.

## Private and live verification obligations

The three private tests are opt-in and skipped in the public suite. Local
attempts used candidate retained materials without changing the tests or
publishing any of their contents.

- `RetainedCases.test_comparison_and_substantive_answer` and
  `RetainedCases.test_large_sealed_historical_report_discovery_and_corruption`
  need `D82_RETAINED_ORIGINAL`, `D82_RETAINED_REPLAY` and the pinned
  `D82_RETAINED_ADAPTER`. The candidate original/replay pair with the published
  legacy adapter failed identically on Session 02A and 02B. The interpreted
  question/assessment set and restored publication receipt did not meet the
  fixture expectations. Resolve the exact archive pairing and binding before
  giving either private check acceptance credit.
- `PublicationReliability.test_latest_incident_original_bindings_and_equivalent_methods`
  needs `D82_RETAINED_LATEST` with the original FAILED report and four accepted
  submissions. The candidate 8.6.0 package matched the Markdown hash but the
  worker rejected its saved report at the FAILED artifact contract. The original
  pre-recovery FAILED artifact and exact accepted request set remain required.
  Session 02A rejected the candidate package at the same check.
- No actual provider/model behavior, host deployment identity, acquisition
  entitlement, live timing or predictive outcomes were exercised. The controlled
  follow-on procedure is in the [owner handoff](handoff.md).
