## Current amended architecture — mandatory reading (23 November 2026)

**OpenBot Market Researcher sessions and reviews MUST read the following in full before coding:**

1. [Original immutable external-first blueprint](OpenBot_Final_External_First_Market_Discovery_Blueprint.md) — unchanged source/method/safety contract.
2. [Approved AI-core decision](AI_CORE_DECISION.md) — mandatory AI discovery before investigation and AI final comparison.
3. [Design 1+ amended blueprint](OPENBOT_DESIGN1_PLUS_AMENDED_BLUEPRINT_2026-11-23.md) — owner-selected AI-led parent-turn architecture, minimal deterministic control, source and receipt boundaries, no speculative native claims.
4. [Wyckoff and CRT+TBS method companion](M32_M33_WYCKOFF_CRT_TBS_SPEC_2026-11-23.md) and [full analytical consultation](references/ANALYTICAL_METHOD_EXPANSION_PROPOSAL_2026-11-14.md) — deep SHADOW methodology definitions and qualification oracles.
5. [One Codex Cloud implementation session](CODEX_CLOUD_SINGLE_SESSION_DESIGN1_PLUS.md) — ordered implementation and strict stop/acceptance gates.
6. [Latest progress and failure record](PROGRESS.md), relevant current source, regression tests and skills.

7. [December 5 selective external-first acquisition amendment](OPENBOT_SELECTIVE_EXTERNAL_FIRST_AMENDMENT_2026-12-05.md) — scoped Basis integration, information responsibilities, free-access limits and evidence safeguards. Read with the prior governing documents; no automatic capability activation.

**Clarification:** Design 1+ is an **in-place refactor**, not a replacement Market Researcher. Each session must produce a Reuse/Change Matrix before edits. The Researcher's model/provider are **runtime-configured through OpenBot** and may change between runs; never hardcode a provider or model. Independent provider/model evidence requires a qualified recorder adapter for each supported backend; current Codex-only implementation limitations are not architecture mandates. Unsupported selected backends must fail transparently rather than silently fall back or be claimed verified. See Design 1+ §D4–D5 and the one-session brief.

Produce a **Context Acceptance Receipt** before changing code. Do not mistake document publication for installed OpenBot support, completed AI-core native verification, or source-qualified new methods. Original blueprint SHA must remain unchanged. The preceding historical reference lists below are preserved for provenance.

---

Session 5.5: narrow source-qualified causal nominations, public depth/OI and repair work; **PARTIAL**, integration gates still open. See [acceptance matrix](SESSION_05_5_RUNBOOK.md).

# OpenBot Market Researcher — Implementation References

These are the **approved design and implementation references** for the *external-first, read-only* market-discovery workstream. They are design/plan inputs, **not claims that the system has been coded, all providers qualified, or trading performance established**.

1. [`OpenBot_Final_External_First_Market_Discovery_Blueprint.md`](./OpenBot_Final_External_First_Market_Discovery_Blueprint.md) — primary architecture, formulas, nine families, specialist methodologies, source qualification, non-veto BTC/ETH context, on-demand operation, data contracts, validation and safety boundaries.
2. [`OpenBot_Cloud_First_GitHub_Synced_Implementation_Plan.md`](./OpenBot_Cloud_First_GitHub_Synced_Implementation_Plan.md) — six-session Cloud-first plan, GitHub synchronization and acceptance gates. Five substantive Sol sessions and an optional narrow Luna polish session are the target, not a shortcut around tests.
3. [`CODEX_SESSION_01_PROMPT.md`](./CODEX_SESSION_01_PROMPT.md) — ready-to-use first-session instruction; it requires full reading of both references and first verifies actual repository code and remote provider capability.
4. [`SESSION_02_RUNBOOK.md`](./SESSION_02_RUNBOOK.md) — historical R0 partial observation and optional import contract.
5. [`SESSION_05_RUNBOOK.md`](./SESSION_05_RUNBOOK.md) — current on-demand Local command, qualified price precursors, durable watches/gaps and explicit PARTIAL release limits.

## Source integrity

The first two files are published **verbatim** from the owner-provided attachments dated 13 Nov 2026, without altering their content. Initial attachment SHA-256 values:

```text
cf7a58fd9ed5f5d1010673406c26a405c8112b907216a47f88a9ebee1bd3d45c  OpenBot_Final_External_First_Market_Discovery_Blueprint.md
245591eea0f92cd185c51db3420043031c11c1d941f91ecdb31fd64a34e0c232  OpenBot_Cloud_First_GitHub_Synced_Implementation_Plan.md
```

## Operating rule for every future Codex session

- Verify actual repository/branch/upstream SHA; read `AGENTS.md`, these reference files and the latest `docs/implementation/PROGRESS.md` (created/updated during implementation).
- Read all applicable source/skill instructions. Do not presume older PR branches are merged.
- Start from the latest **verified GitHub push** on the approved integration branch; preserve unrelated work; never force-push or silently change `main`.
- Test, commit, push and verify remote SHA every completed increment. Document actual source coverage, missing methods, errors and next tasks.
- Keep the researcher **read-only**, external-first, scope- and timestamp-aware. BTC/ETH context informs questions, **never vetoes independently valid altcoin opportunities**.

If the actual implementation base differs from the branch carrying these docs, reconcile that explicitly and safely before writing application code.
