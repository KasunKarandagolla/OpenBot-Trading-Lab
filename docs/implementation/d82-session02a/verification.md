# Offline verification and performance

## Reproduce

From the implementation root on Linux or WSL:

```bash
mkdir -p work
PYTHONPATH=tests python3 -m unittest test_d82_session02a test_consolidated_f4 -v
sudo unshare --net -- setpriv --reuid "$(id -u)" --regid "$(id -g)" --init-groups --reset-env \
  python3 -m unittest discover -s tests -v
python3 -m researcher config validate
git diff --check
```

The focused run executed 12 tests and passed all 12. The synthetic fixtures verify direct and pressured breaks in both directions, same-reference reclaim/rebreak, failure versus expiry, expansion retention and advancement, volatility trajectory and pace, 4H warm-up, closed-prefix and late-receipt enforcement, small relative residuals, aligned benchmark shocks, native OI units and window, exact-compatible history reuse, independent lanes, trial-only status, non-nominated access, and deferred/unknown coverage. Existing regressions cover the full failed-reversal sequence, established balance, new listings, provider qualification, exact numeric binding and failure semantics. The participation-route regression verifies that the qualified remote close is preserved and that missing quote RVOL can be recovered natively.

Configuration validation returned `VALID`, with 9 families, 31 configured non-shadow methods, 2 separately registered shadows, and no enabled production detectors or full CORE packs. The byte-attested contracts and source qualification rules remained compatible with the accepted review baseline.

### Private replay

Set `D82_ARCHIVE` to the original retained D82 evidence ZIP. The replay verifies its pinned SHA-256. Published comparisons use counts and resource measurements only.

```bash
PYTHONPATH=. python3 docs/implementation/d82-session01/verify_retained.py "$D82_ARCHIVE"
PYTHONPATH=. python3 docs/implementation/d82-session02a/verify.py --archive "$D82_ARCHIVE" --variant basic
PYTHONPATH=. python3 docs/implementation/d82-session02a/verify.py --archive "$D82_ARCHIVE" --variant corrected-selected
PYTHONPATH=. python3 docs/implementation/d82-session02a/verify.py --archive "$D82_ARCHIVE" --variant transition
```

For B1, run the new verifier by absolute path from a separate checkout at `ce7919fca713b78d61301609264958cce346d957`, with `PYTHONPATH=.` and `--variant baseline`. The current repo's Session 01 verifier passed against the same private archive. The matched research packet remained 342,331 bytes and exact inspection and qualification controls replayed successfully.

### Equal-input retained comparison

The retained report belongs to the earlier operational commit. B1 here executes the accepted Session 01 **code** on the same retained input scopes as B0 and B2. The selected benchmark uses the largest retained, exactly contiguous window for each distinct instrument/lane. Eleven windows and 2,013 bars were available. The source archive contains broad scalar readings across 1,560 combinations. Most corresponding broad histories were unavailable for replay.

| Path | Elapsed reducer time | Observations |
| --- | ---: | --- |
| B0 transparent price/range/volume/relative comparison | 0.029 s | Price for 11 windows. Return and width for 10 windows. Participation and aligned benchmark return for 9 windows. |
| B1 accepted comprehensive reducers | 5.079 s | 341 method rows. Ten windows had family transitions, including one outside archived nominations. Seven buffered F2 close observations and two `RETAINED_PROGRESS` observations, across all evaluated roots. |
| B2 corrected comprehensive reducers | 5.378 s | 341 method rows. Ten windows had family transitions, including one outside archived nominations. F2 admitted direct breaks and subsequent attempts across existing roots. F3 identified retention and directional advancement separately. Two F7 witnesses appeared using compatible event anchors. |
| B2 compact current witnesses | 0.349 s | Ten windows supplied transition witnesses, including one outside archived nominations. The output included four F7 and four F8 witnesses in the historical reconstruction scope. It serialized 127,658 bytes of analytical payload. |

Rows and transitions count observations across reference scopes. A higher event count in the comprehensive path has no implication for opportunity count. B3 as an independent episode engine was not built. The compact view reuses existing roots and reducers, adds no data requests, and exposes enough chronology for a follow-up. No result establishes recall equivalence with a richer episode engine.

### Resource scale and actual request evidence

```bash
PYTHONPATH=. /usr/bin/time -v python3 docs/implementation/d82-session02a/verify.py --variant basic
PYTHONPATH=. /usr/bin/time -v python3 docs/implementation/d82-session02a/verify.py --variant transition
```

The synthetic population used 520 instruments, 1,560 windows and 248,040 bars with an aligned benchmark. The measured runs were network-isolated under WSL. B0 reducer time was 3.449 s, process wall time 5.90 s, and peak process memory 497,832 KiB. The transition pass used 23.273 s, process wall time 23.46 s, and peak process memory 530,728 KiB. The peak includes construction and retention of the synthetic inputs, so the measured difference between the two processes is 32,896 KiB. Compact family payloads totaled 19,952,685 serialized bytes. This measurement excludes the rest of the ordinary broker, index, file exchange and publication. The isolated complete offline file-worker fixture processed 1,560 comparison rows, 1,567 simulated history reads and a 47,254,795-byte evidence document in 30.117 s.

The broker fixture made three acquisition calls for three lanes. Three later exact-window requests used those same histories with original receipts and issued zero additional calls. Native M26 exposed both change values and latest points from a single mocked history request. The retained operational reference recorded 1,569 Binance requests, 14 Basis requests, 831.149 seconds of broad acquisition and 1,639.741 seconds overall. Those historical numbers do not measure production savings from the new branch. The existing deadline, publication reservation and cancellation continue to apply.

## Regression evidence and CI

The network-isolated integration round ran all 1,021 discovered tests in six disjoint groups. It recorded 1,011 passes, three private-fixture skips and seven failures. Four retained-evidence checks traced to newline conversion in the local staging TAR. They passed after extracting byte-preserving inputs and rechecking the manifest hashes. Two deadline-sensitive file-worker checks passed independently after shared ATR/swing work and canonical candle serialization were optimized. The end-to-end nine-family interpreter check passed after its positive F3 fixture was given an actual advancing close. The new candle-ID byte parity test also passed. All listed test repairs retain their analytical and publication assertions.

The review branch runs the full suite and configuration check in the existing GitHub workflow against the published commit. See [branch CI](https://github.com/KasunKarandagolla/OpenBot-Trading-Lab/actions?query=branch%3Acodex%2Fd82-session02a).

The private-fixture skips are the earlier incident's original accepted replies and failed report, and two related retained replay tests requiring the original directory, replay directory and exact legacy adapter. Their environment variables are \`D82_RETAINED_LATEST\`, and the trio \`D82_RETAINED_ORIGINAL\`, \`D82_RETAINED_REPLAY\`, \`D82_RETAINED_ADAPTER\`. The supplied Session 01 match archive was separately verified and is a different corpus.

## Evidence limitations

The retained ZIP and private replay paths stay outside GitHub. No model, market endpoint, paid route or deployment was exercised during verification. The tests and one retained snapshot quantify rule behavior and source/freshness integrity. They leave source entitlement, live latency, representative discovery performance, calibration and financial outcomes open for separate qualification.
