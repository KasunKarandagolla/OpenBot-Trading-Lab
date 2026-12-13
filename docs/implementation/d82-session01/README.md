# D82 Session 01 review release

Approved operational baseline `f9d72f46fe210ce96be97f43a513212fa3fce80a`.
This release changes how the existing Researcher receives, cites and interprets
qualified evidence and how its report reads. The changes run through the same
owner-keyed file worker, evidence index, source transports and publication
verifier. The checkout and skill are for independent review.

- [Context and reuse decisions](context.md)
- [Acceptance register](acceptance.csv)
- [Retained replay outputs](retained.json) and [executed baseline](baseline.json)
- [Staging and rollback](deployment.md)
- [Integrity manifest](MANIFEST.sha256) and [original archive hashes](sources.sha256)

## Implementation and measured result

| Work | Prior behavior and source | Alternatives and selected change | Verification and remaining limit |
| --- | --- | --- | --- |
| A1. Answer presentation | `research_loop.py` baseline `EvidenceIndex.answer_view` and the response loop charged the first inquiry for duplicate FACT rows and room dependencies. `research_evidence.py::_card` already stored original candidate, room and fact identities. The ETH/BEAMX/CC packet showed 430 ETH entries with 196 duplicates and gave both siblings zero usable records. | A larger packet would leave the redundant payload and sibling starvation in place. Deduplicate by immutable ID, compact room projections, preserve method outcomes and give the remaining investigations and inspections fair shares of the existing budget. Keep exact records in `EvidenceIndex.inspect` and page a returned `question_id`. Only substantive presentation can expand the citable set. | The retained batch yielded 239 ETH entries and 212 usable IDs, plus 22 usable BEAMX and one CC. The selected ETH room and candidate were re-read exactly, including 270 room dependencies. A synthetic constrained packet exercised later investigation and inspection, hidden citations and retry. An oversized single record still requires a sufficiently large inspection page or separate access to the exact published evidence document. |
| A2. Numeric interaction | `numeric_claim`, `prose` and `validate_finding` verified optional exact values, units and time scope. Six archived unbound-prose rejections and two scope rejections showed friction with manual arrays, ordinals and scope copies. | Keep number verification and legacy submissions. The small grammar addition `{number:REF.field}` binds value and scope directly, with an inline display label and exact internal value. Keep the historical declaration, comparison identity, temporal checks and unsupported prose rejection. | Replayed the retained unbound AGT and cross-lane BEAMX rejections. Ref-and-field proposals bound the original qualified values. Synthetic cases cover other asset, other lane, dated use, unknown or unseen ref, wrong units or value, stale current values and invented numeric prose. |
| A3. Structural distance | `_card` records the room-to-candidate identity and existing `candidate_review.py` selects the first compatible opposing obstacle. Baseline `validate_finding` required the Researcher to repeat the candidate ID. The archived ETH draft omitted it. | Reuse the exact visible candidate from the selected room. `bind_room` validates both records, their scope, structural reference, direction, method family, price, obstacle link, availability and chronology. The existing freshness reconciliation still determines publication status. | The retained ETH draft bound room from 1492.31 to 1517.70 USDT per base unit, 25.39 or about 1.70%. Eight invalid variants were rejected. The scripted case remained dated by the original terminal time. |
| A4. Operations | `research_evidence.py::investigate`, `_point`, `_specialist`, `_answer`, `_formula` and `_formula_screen` already handle the distinct input scopes. The retained CC specialist request omitted its required method. | Keep the executable routes. Share the point / executed flow method constants with correction feedback and align the skill with the existing question contracts. State which source can supply each kind of observation and what it establishes. Add the candle-flow limitation on the answer projection. | The archived request reproduced `RESEARCH_METHOD_UNSUPPORTED`. The original BAR_FLOW request executed on the six retained closed bars, reproduced its original ID and returned +8,528,240 base units and +610,970.598 USDT. Executed footprint and absorption remain unestablished in those candles. Live specialist entitlement was outside this run. |
| A5. Investigative judgment | `run_research::unresolved_questions` understood cited interpretations and explicit alternate/withdrawn dispositions. A qualified BTC M01 MIXED answer remained a material gap on the archived report. | An automatic closure would confuse source return with analytical interpretation. Add `ANSWERED_INCONCLUSIVE`, with a reason and citable, qualified evidence from that answer. Keep the alternative evidence and withdrawal paths. Show material gaps and inspection routes before closure. Preserve direct reasoned partial finalization. | Retained BTC MIXED closed as directionally inconclusive in a scripted same-job submission. Synthetic tests preserve a different unanswered material gap, legitimate withdrawal and exploration. Existing same-job replay covers alternate evidence and COMPLETE_EMPTY. |
| A6. Prospective use | `scenario` already verified historical ranges and evidence-scaled scenarios. No scenario magnitude or horizon was bound in the archived operational report. | Keep existing calculations and use the skill and renderer to distinguish the trigger, measured scale, conditional range, reassessment and shelf life. The Researcher supplies the interpretation and assumptions. | A scripted ETH proposal used a 421.91 USDT per base unit historical range. Exact 0.10 and 0.25 multiples produced 42.1910 and 105.4775, with reassessment after three closed four-hour bars from confirmation. The first obstacle distance is separate. Predictive validity remains unmeasured. |
| A7. Report | `research_publication.py::render` repeated machine fields and numerical text. `openbot_runner.py::_verified_publication` validates the exact outcome and revision in the bounded Markdown header. | Keep the verifier's header contract and seal. Use readable precision, show the historical scenario basis and cite inline measurements once. Distinguish current, dated, rejected and unresolved findings and retain material uncertainty. | The retained scripted report sealed and rendered with the exact evidence labels. Local publication, recovery and corruption fixtures exercise the header and exact-byte checks. Owner-side delivery remains a separate live acceptance. |

The source changes are in `researcher/research_loop.py`, `researcher/research_evidence.py`,
`researcher/research_publication.py` and `integration/openbot-market-research/SKILL.md`.
`tests/test_d82_session01.py` contains synthetic controls. The retained inputs
and outputs are classified separately below.

## Matched presentation measurement

| Investigated case | Baseline entries / distinct / usable | Revised entries / distinct / usable |
| --- | ---: | ---: |
| ETH comprehensive METHODS | 430 / 234 / 207 | 239 / 239 / 212 |
| BEAMX F2 | 0 / 0 / 0 | 22 / 22 / 22 |
| CC BAR_FLOW | 0 / 0 / 0 | 1 / 1 / 1 |

The live baseline packet stored 1,117,543 bytes including newline. The exact
baseline production serializer and scripted loop reproduced its 1,117,542
wire bytes in the archived envelope. The revised loop in the matched envelope
produced 342,331 wire bytes, a 69.37% reduction. The separately executed
requests with the replay harness's smaller outer metadata used 1,115,969 and
340,758 bytes respectively. ETH observation JSON used 1,057,953 and 278,006 bytes.
The original returned ETH list had 449 entries. Unshown or non-substantive
evidence remains inspectable through the original identifier, question or
dependencies. Full-scan CPU, network latency, model latency and model token
counts were outside this measurement.

One local Python trace measured 1.469 seconds and 8,306,029 peak traced Python
bytes on the baseline and 0.937 seconds and 6,551,081 bytes on the revision.
These measurements include the scripted exchange and presentation and exclude
archive reading and live acquisition. Wall time varies by host and load.

## Evidence and comparison design

`replay.py` checks the original ZIP hash and its 91 listed entries, then runs
the real loop with retained answers and the archived question order.
`verify_retained.py` also uses original drafts and retained venue bars to
exercise room and number validation, BAR_FLOW recomputation, an inconclusive
BTC result and a drafted ETH scenario. The retry proposals and scenario are
scripted. The original archive includes the rejected and uninvestigated
observations, the original full eligible universe and archived outcomes.
No original fixtures or archives were edited.

The simple comparator uses ETH and BTC closed data through the same 4H cutoff
at 08:00 UTC on December 13, 2026. ETH gained about 2.45% across sixteen bars
versus about 2.96% for BTC, a lag of about 0.51 percentage points. Both ended
near 0.92 times prior median quote volume. This comparator supplies direction,
relative performance and participation only. The same retained cutoff allowed
the revised interface to surface the qualified but mixed BTC ladder, competing
ETH structure, the compatible first-obstacle distance and the sibling flow
observation. The historical data for both methods used only closed observations
through the selected cutoff. This comparison establishes which information was
available to a scripted consumer. It does not quantify discovery quality.

No matched, authentic 20Ã¢â‚¬â€œ30 cutoff set with full eligible snapshots,
uninvestigated leads, reproducible publication times and complete subsequent
outcomes was available. The retained selected bar windows support local prices
and scenarios. They cannot establish earlier market-wide discovery, missed or
false-positive formations, future excursion, prediction accuracy, confirmation
timing, opportunity at delivery across a sample, or profitability. A production
model comparison also requires matched model identity, inputs and investigation
resources with outcomes concealed.

Reproduce from repository root on Python 3.12 using the original file.

```bash
PYTHONPATH=. python3 docs/implementation/d82-session01/verify_retained.py /local/path/D82-f9d72f4-20261213-evidence.zip
python3 -m unittest discover -s tests -v
python3 -m researcher config validate
```

For the exact baseline, use the same `replay.py` with `PYTHONPATH` pointed at
a checkout of `f9d72f46fe210ce96be97f43a513212fa3fce80a`. The GitHub Actions
workflow runs the full offline suite and configuration validation on the
published branch. The fixture-backed historical case
`RetainedCases.test_comparison_and_substantive_answer` remains a known
baseline reproducible failure under private fixture paths. Both runs report the same four gaps, including an unexpected continuation
requested by the fixture and two dated historical findings. CI runs without those owner
archives. Other evidence and skip statuses are listed in the acceptance register.

## Session 02 compatibility

The overview, comparison rows, frozen cutoffs and source/evaluation identities
still provide the natural place for causal transition measures. Future qualified
fields can use the same ref/field text binding when exposed. The independent
lanes, retained optional nominations and question-driven Formula Lab remain
available for comparative views. Faster acquisition can continue to use the
same serialized feedback, same deadline and deterministic index, provided the
future implementation preserves scope, chronology and source receipts.
The presentation changes introduce no dependency on broad local raw history or
a new acquisition capability. Evidence retrieval still distinguishes index
availability from substantive Researcher exposure.
