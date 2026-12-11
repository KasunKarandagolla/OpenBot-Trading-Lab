# D82 Session 05 contextual intelligence handoff

**Ready for independent supervisory review.** Reviewed starting checkpoint
`b4338b5f455a78b6ea7c120e68f9024ee6096afb`. Tested installation
`f07e188fad8942b4147741f557a267f0e10bf9d0`.
The publishing commit on `codex/d82-market-researcher` adds this handoff,
fixture report and qualification documentation.

## Files and rationale

| Files | Change |
| --- | --- |
| `researcher/research_loop.py`, `researcher/discovery.py` | Add one optional field to the keyed reply and expose reusable contextual records in the next ordinary request. Keep them outside technical citations, calculations, assessments and completion logic. A rejected contextual contribution leaves accepted material and the ordinary reply intact. |
| `researcher/external_context.py`, `researcher/openbot_runner.py` | Validate source facts, chronology, public URLs and availability. Atomically replace one compact rolling file in the existing work storage after local report commitment. The file holds source facts with their original dates. It is a best-effort cache and the job's completion marker remains authoritative. |
| `researcher/research_publication.py` | Include a concise executive interpretation and the latest actual cited information and retrieval times. Resolve its evidence labels in the sealed JSON document. Record stale, unknown and expired schedule states. |
| [Repository skill](../../../integration/openbot-market-research/SKILL.md), [deployment skill](deployment/SKILL.md) | Specify the six contextual sections and approved free public research operations. Both skills are version 8.1.0. The prepared deployment copy supplies the target checkout path. |
| `tests/test_d82_external_context.py` | Exercise optional reply validation, source timestamps, provenance, stale and unavailable data, untrusted content, evidence separation and two keyed publications. |
| [Live qualification](LIVE_QUALIFICATION.md), [simulated report](SIMULATED_CONTEXT_REPORT.md), pre-live handoff and progress register | Pin the skills and source revision, show the executive contribution, and verify tool rights, costs, latency and interpretation during future qualification. |

The contextual brief is optional and the executive text is plain-text
Researcher interpretation. A primary-source confirmation label records the
Researcher's assessment. The coordinator checks source metadata and
chronology. Qualified market measurements still require the existing
evidence flow.

The 64 KiB rolling cache is a storage envelope, measured on compact JSON.
Records preserve original source URL, publisher, event/publication times
where known, actual retrieval, source statement, verification and uncertainty.
The cache records the latest contributing job and report revision. Each
published contribution carries its own accepted request identity. Older
information can be cited with its recorded freshness. Freshness uses event
time or original publication time as well as retrieval time.

## Verification

Ubuntu WSL with network disabled. All 154 focused and compatibility tests
passed on the installation commit, including 73 D82 tests, all 12 previous
ordinary workflow tests and five new contextual tests. Configuration
validation returned `VALID`. The historical full-suite
failure dispositions are recorded in [offline regression](OFFLINE_REGRESSION.md).

A separate network-disabled six-shard run covered 972 unique test methods.
964 passed. Seven methods failed and one errored, with the same eight
failed assertions and one error documented at the reviewed checkpoint.
Earlier parallel runs timed out in two legacy workflow fixtures. Both
passed on the reviewed checkpoint and in the completed run. The full run
used `1ab9cddea26e3d2948fd55e46266dfa3962580d0`, whose runtime and test
trees are byte-identical to the installation commit. The installation
commit adjusts skill punctuation and was verified by the focused run above.

| Shard | Test methods | Passed | Failed methods | Errored methods | Log SHA-256 |
| --- | ---: | ---: | ---: | ---: | --- |
| 0 | 162 | 161 | 1 | 0 | `1b30b49a74949ef310d8152384f1190311d8efaf7a42f9b9c4f4ae1eae13b2dd` |
| 1 | 165 | 164 | 1 | 0 | `eb699286dd212d809ea510c6f5a1f41c557f0a40f0ee19731a9c5b6415435ddf` |
| 2 | 160 | 159 | 1 | 0 | `1a2e5567ab6d7d7e8818577c149bd41e34f3967ae617ac58ab48efccbea11d77` |
| 3 | 157 | 154 | 2 | 1 | `4afc62c41d23081355ac70d14d52f684326a51c6b13abfa9ba2a87fcbe281f8a` |
| 4 | 159 | 158 | 1 | 0 | `5c43855ad525980c3dd4d9b636f3eb6993a970bbbe0e8a59bcc4522831407d44` |
| 5 | 169 | 168 | 1 | 0 | `a57bdcb738a8dbba05b240598855e9bf56583686472d6197a40d6ce858027a61` |

```bash
unshare -Urn env PYTHONPATH=tests python3 -m unittest -v \
  test_d82_external_context test_d82_research_loop test_d82_runtime_foundation \
  test_d82_evidence_acquisition test_d82_method_intelligence \
  test_native_acceptance_preflight test_native_opencode
unshare -Urn python3 -m researcher config validate
```

The [simulated report](SIMULATED_CONTEXT_REPORT.md) came from the keyed
file worker using a scripted reply. Its evidence label E5 represents
a fictional exchange statement at `https://exchange.example/updates/mock-listing`.
The fixture separately checked original publication at 03:13 UTC, event at
03:10 UTC and retrieval at 03:42 UTC on 14 November 2026. It checked the
Markdown hash, revision and job against the committed artifacts and reused
that source in a second keyed job. A simulated failure writing the rolling
file left the already committed report available. The example Markdown
SHA-256 is `d110c46198e50a08be8217c05eebcd1a235c8341ce04d1c70bb2b3710cac473d`.

## Release gate

Installation and the comprehensive live run require separate authorization.
Verify the Researcher's effective permissions, actual model, owner-visible
delivery and all retained ordinary D82 gates. Verify Parallel search and
extraction access and free entitlement for the actual Researcher, plus any
Basis contextual operations used. Measure overlap with quantitative
acquisition and initial contextual synthesis against the five-minute target.
Check source-linked interpretation and actual freshness within the original
owner deadline. Implementation verification used mocked source data.
