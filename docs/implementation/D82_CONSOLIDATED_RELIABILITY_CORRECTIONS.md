# D82 consolidated reliability corrections

## Scope and starting identity

The isolated clean checkout started at publication commit
`d50416e944cf5b4719eb65ed286fafde0069e90b`. The published parent runtime
`9ee95c20535166c44d588bce192371c18983cab0` has the same runtime and test
tree. The live installation was read for identity and retained evidence.
The ordinary owner-keyed file runner and the accepted D82 consultation
govern this change. The original Blueprint, Design 1+, AI Core Decision,
M32/M33 specification, selective external-first amendment and D82 session
records govern their applicable evidence and compatibility boundaries.

The scanner, registered sources, model selection, native file transport,
evidence index, checkpoint and publication paths remain in use. This
release changes their failure, presentation and freshness handling. It
adds no engine, agent, provider, database, schedule, or model switching.
The detached release was staged in a separate worktree with one writer.
Production source availability, model authorship and owner readback
are pending independent qualification.

## Runtime corrections

| Correction | Baseline location and established issue | Implementation and consequences |
| --- | --- | --- |
| C01 | `candidate_review.py:37–60,193–223`, `research_evidence.py:475–492`, and `research_loop.py:119–199`. The compact answer uses dictionary membership on typed `Hypothesis` records. The same call accepts serialised dictionaries. | `EvidenceIndex.answer_view` converts dataclasses only at the compact projection. It retains the canonical IDs, underlying objects, dependencies and qualification. The same view handles initial method and refreshed answers. The production scanner fixture constructs real typed cards. |
| C02 | `openbot_runner.py:91–193,1238–1242` and `research_publication.render`. The worker maps FAILED to FAILED while the receipt and finder required PARTIAL. | `research_publication.OUTCOMES` binds each report outcome to its title and runner state. The renderer, worker, seal check and recovery agree. A valid failure report can be verified and discovered. Existing compatible receipts and report, Markdown, revision, job and commit bindings are preserved. |
| C03 | `discovery.py:1785–1791,2109–2114,2209–2254` and `screening.py:749–847`. A catch converted the first cause to a generic source fault. | The existing diagnostics keep category, safe symbolic contract reason, exception type, relative source location and function, operation, request, relevant investigation, and last completed operation where available. Runner publication and research checkpoint errors use separate fields when a primary cause exists. The payload excludes exception messages and frame locals. Expected unavailable investigations retain source diagnostics. |
| C04 | `discovery.py:1734–1764,2109–2114` and `research_loop.run_research`. Assigning the result after the whole conversation let a late exception discard verified scope and accepted content. | The scanner preserves scope before exchange. The loop retains validated assessments and findings, completed investigations, visible evidence, bound response hashes and processing state. A partially processed request receives a best-effort checkpoint through the existing writer. Transport acceptance remains distinct from validation. A failed publication retains the primary cause and available evidence in the existing report/state paths. Independently verified overview artifacts remain discoverable at terminal status. |
| C05 | `research_evidence.py:66–148`, `revalidation.py:301–340`, and `research_loop.run_research`. A broad distribution traversed several hundred dated member observations as current contract obligations. | The aggregate has its own cutoff. Constituents attest to that snapshot. A separately cited contract still has its own current obligation. Traversal detects missing, invalidated and future inputs even for snapshots. Current assertions with a rolled aggregate are dated unless a qualified refreshed scope can resolve them. The existing refresh dispatch still receives the aggregate scope and decision-relevant contract scopes. |
| C06 | `discovery.py:492–500,693–704,917–975`, `openbot_runner.py:820–907,1111–1142`. Completed stage names masked the active acquisition, and terminal elapsed time could be the time of the last stage update. | Status includes the active operation, most recent completed operation, processed/total contract-timeframe counts, accepted transport receipt, durable research checkpoint, research-ready state, reconciliation, and publication. Boot-bound monotonic time governs active status. Terminal transitions record elapsed time and unused allowance when available. |
| C07 | `research_loop.py:275–385,486–620`, `research_evidence.investigate`, and `external_context._source`. A list supplied as a scenario method or a dictionary as a basis ID could cause a Python type error. | Existing per-item gates reject bad values and unknown/scoped-out IDs. Scenario and provenance fields receive explicit type checks. Malformed public context URLs become controlled contract errors. Optional context rejection remains independent of accepted quantitative research. Internal processing exceptions surface as research failures. |

See [the verification report](D82_CONSOLIDATED_VERIFICATION.md) for results,
limits and exact test methods. The retained incident reproduced the incorrect
terminal mapping against actual report and Markdown bytes. The typed-object
defect was independently reproduced. The original incident traceback is absent,
so the typed defect remains a supported explanation for the original exception.

## Related active-path findings

- The general Basis transport can load a saved account key, while an HTTP
  allowance alone conveys no account-tier authority. The ordinary runner
  explicitly chooses anonymous Basis. Historical qualification tools retain
  their existing configured-key path. The owner still controls the physical
  allowance. The qualification manifest, pack/schema bindings, official
  fallback and provider limits remain in use.
- Optional external context now has optional fields for scope, units, estimate
  status and asset relevance. Earlier rows keep their canonical shape and
  reuse IDs when those fields are absent. Evidence stays contextual.
- The original failed report's publication defect can be repaired in an
  isolated copy. The retained live job and its missing historical analytical
  work are preserved as recorded.

The [source readiness report](D82_FULL_CAPABILITY_SOURCE_READINESS.md) and
[deployment notes](D82_NEXT_RELEASE_DEPLOYMENT.md) describe the owner gates.
No live run, live provider call, trade, expenditure, skill installation, or
production checkout change was made.