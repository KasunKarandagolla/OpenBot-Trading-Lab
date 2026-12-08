# Owner decision: functional file exchange

The owner authorized a simpler operational path: one existing Researcher,
one worker, and two sequential exchanges in a dedicated run workspace. This
decision supersedes the independent provider-receipt and attachment-attestation
prerequisites for this mode. The original blueprint and earlier architecture
records remain unchanged. Historical native jobs keep their existing replay
and verification rules.

The owner asks the Researcher in its main chat to run research. The agent uses
the file runner, reads each complete generated analytical view, writes its own
structured reply to the fixed draft path, and submits it. The worker validates
the reply against the frozen canonical request before running the existing
bounded question planner or final admission gates. A valid empty result remains
valid. Timeouts, invalid submissions, missing evidence, and source gaps must
remain visible; no native receipt is created.

The stage files use atomic publication, per-stage locks, bounded waits,
content hashes and schema/citation validation. These are application-level
checks. They do not authenticate the owner or independently prove that a model
read evidence or authored a reply, and they do not confine a process with broad
host access. Provider and model values are reported configuration supplied by
the agent, not independently verified execution identity. The owner remains
responsible for choosing suitable host permissions. No trading authorization,
order API, paid service, provider switch, or permission change is implied.

| Component | Treatment |
| --- | --- |
| Broad scanner, source adapters, observations, F1–F9 and methods | Reuse with existing qualification and gaps. |
| M32/M33 | Existing selected-history SHADOW trials; no source promotion. |
| AI v2 views, validation, query planner and admission gates | Reuse; add explicit file provenance and fail-closed submission. |
| Native child dispatch, provider records and delivery observation | Not used in file mode; historical replay preserved. |
| Runner and report | Add a single file-mode worker and status path. |

The file mode does not qualify sources, prove empirical usefulness, establish
model identity or change the existing Full access risk. The first genuine
owner-host run is a separate acceptance action; offline scripted replies are
software tests only.

## Functional coverage and limits

| Requirement | Existing path and present limit |
| --- | --- |
| External-first broad discovery, observations, coverage | `discovery.py`, screening and source adapters; partial remote price-precursor qualification, not full-market structural certification. |
| Higher/lower timeframes and non-veto BTC/ETH context | Existing source-backed context and causal engines; depth depends on available qualified history. |
| F1–F9 and complete method registry | Nine families and M01–M31 retained; source- or definition-blocked methods stay explicitly unavailable. M32/M33 are additional shadow trials. |
| SMC/ICT, value, VWAP, order flow and derivatives | Existing method and specialist engines; true profile, footprint and absorption require the correct qualified observations, not OHLC substitutes. |
| Model-led Discovery and targeted questions | V2 Discovery precedes the existing allowlisted planner; file replies are validated but model authorship is not independently attested. |
| Model-led Shortlisting and gates | V2 comparison receives investigated facts; existing formation, freshness, room, friction and reconciliation gates remain authoritative. |
| Watches, invalidations, gaps and zero to five handoffs | Existing scanner and report paths retained; empty qualified shortlists are possible and no trading action is authorized. |
| Provider/model flexibility | File mode does not branch on a provider. Supplied configuration is recorded as unverified; host capability and actual model behavior require live acceptance. |

No row above asserts full-universe method qualification, current source access,
actual live model reasoning, or profitable outcomes.

The v2 planner maps closed-history hypotheses to the registered method-sequence
query; its different narrative objectives do not create distinct arbitrary
queries. Specialist source and current-point questions use the existing
allowlisted source checks. Free-text falsifiers are not executed as code.

## Timing amendment (2026-12-08)

Execution timing and market chronology are separate. `ready.json` now publishes
same-boot monotonic publication, deadline and acceptance-grace values alongside
the existing UTC fields. The worker ends its wait on the monotonic deadline.
UTC values remain the communication, diagnostic and market-chronology record;
a wall-clock adjustment neither resets nor terminates a valid execution window.
The worker records the SHA-256 of each complete draft it observes before that
deadline and accepts only that exact digest. A delayed submit defers to that
observation; it cannot use a filesystem timestamp to prove timely completion.
Legacy stage files without monotonic fields keep the prior wall/mtime fallback
for historical replay. Validation, atomic single acceptance, duplicate
conflict protection, request/evidence binding and `trade_authorization=false`
are unchanged.
