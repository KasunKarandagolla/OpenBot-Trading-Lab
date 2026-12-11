# D82 Phase B verification

Implementation SHA `9ee95c20535166c44d588bce192371c18983cab0`. Run in Ubuntu WSL with Python 3.12. The verification ran retained evidence and synthetic fixtures. No actual market acquisition, provider call, model call, paid operation or trading was performed. The tests only read historical job directories and use temporary writes confined to the verification tree.

```bash
export PYTHONPATH=tests:.
export D82_RETAINED_ORIGINAL=/absolute/path/to/20261211T134109Z-7f39f4d36a5e45f6ba14142b39b30a44
export D82_RETAINED_REPLAY=/absolute/path/to/20261211T161008Z-e6b7f1076b474885bd4b58e2ca057253
export D82_RETAINED_ADAPTER=/absolute/path/to/bb113eb-checkout/diagnostics/d82-isolated/replay.py
python3 -B -m researcher config validate
python3 -B -m unittest -v test_d82_simplification test_d82_research_loop \
  test_d82_external_context test_d82_evidence_acquisition test_d82_runtime_foundation \
  test_file_transport test_runner_startup_recovery
```

The retained check loads the existing diagnostic adapter's class without launching its worker or network namespace. In the scripted interaction, a first bound request asks the three retained historical questions. A second bound reply uses BTC's summary to support a qualified historical price scale and leaves room unknown, submits scope assessments and shows the two shorter cases as dated after reconcile. The raw 159 input bars remain accessible but unexposed and unexamined. The PHAROS and AT windows stay unavailable. PHAROS is an unresolved essential question.

| Observed retained case | Verified deterministic result |
| --- | --- |
| BTCUSDT 4H | Prior requested 159 bars resolve to a citable window summary, with exact close, extrema timestamps and a historical conditional scale. Structural room is unknown. |
| PHAROSUSDT | 4H close is above its prior range. 15M close is inside its own prior range. The positive 15M return ratio is independent of that check. |
| ATUSDT 4H | Maximum qualified relative quote volume. ZETAUSDT has the largest measured width. |
| 1000SHIBUSDT 1H and YBUSDT 15M | The quiet percentile and historical breakout reproduce. The frozen cutoff labels are dated and unavailable refresh leaves both interpretations dated. |
| Existing replay publication | Genuine evidence JSON exceeding 128 MiB is discoverable. Cross-boot terminal path verification, interrupted completion recovery, mismatched revision and corrupted Markdown/evidence checks pass. Local status does not claim owner delivery. |
| File exchange and ordinary worker | Stale/unauthorized payloads are rejected, byte changes invalidate the overview, explicit and timely-draft acceptance work, and the report retains exact request/response hashes. |

The exact implementation archive ran **104 focused tests in 70.663 seconds: 103 passed and one baseline failure reproduced**. The three dedicated checks passed. Configuration validation returned VALID. The retained script emitted request sizes of 767 and 5,022 bytes, a 26,430-byte overview and a 511,939-byte comparison. The packet and comparison measurements include serialized UTF-8 bytes. The historical large-report check used the exact copied evidence document and the existing publication marker.

The focused baseline regression is `test_file_transport.FileTransport.test_scanner_investigates_file_selected_rivals_and_reports_zero_handoffs`. Reproduction on the unchanged diagnostic checkout uses the same runtime code as the approved baseline and returned zero dossiers where the legacy fixture expects at least three. It is outside the changed ordinary contract. Prior release notes describe the historical suite's larger failure set. New comprehensive live qualification, current specialist access, provider entitlement, actual model behaviour, OpenBot UI rendering and owner readback remain unverified.
