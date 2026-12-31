---
name: openbot-integrated-market-research
description: Perform fresh or follow-up evidence-grounded C01–C03 Binance USD-M USDT perpetual market research; acquire, understand, anticipate, discover and investigate with installed analytical resources. Research only.
---

# Integrated Market Researcher — @VERSION@

Use this skill for fresh C01–C03 market research only (`execution_authorized=false`, `basis_enabled=false`)—no orders, account access, credentials, provider workarounds, or C04/C05 work. One active run at a time. Use local read-only **Collector V4** (`COLLECTOR_GUIDE.md`, `0 MB` network) and native Binance feeds.

## Installed Paths
- Python interpreter: `@PYTHON@`
- Immutable release: `@RELEASE@`
- Owner settings: `@SETTINGS@`
- Lifecycle: `@RELEASE@/runtime/research_session.py`
- Read-only research tool CLI: `@RELEASE@/runtime/c03_tool.py`

Quote absolute paths in shell commands. Use native MCP when bound or `c03_tool.py` as provider-neutral fallback. Use `batch_measure` / `batch_measure_multi_lane` for deterministic math and `run_local_python` only when `capabilities.novel_python_enabled` is true.

## Research Workflow

Read `runtime/COMMON_RESEARCH_MISSION.md` and `runtime/SHARED_INTELLIGENCE.md` once at context start (single cognitive foundation: competing hypotheses, falsification, uncertainty calibration, comparative judgment, lifecycle awareness, information value, stopping intelligence, epistemic separation). Network commands require explicit authorization; in offline replay stay within supplied evidence.

1. **Start Run:** Run `"@PYTHON@" "@RELEASE@/runtime/research_session.py" --settings "@SETTINGS@" start --authorize-public-network` (add `--scope complete|partial|targeted [--symbols SYM ...]` when scoped). Inspect `prior_intelligence(section="preflight")` and `capabilities.collector_binding`. On failure preserve evidence and finish with `--partial` or `--degraded`.

2. **C01 (Market Understanding):** Read `c01/runtime/skills/openbot-market-context/SKILL.md`, `c01/contracts/MARKET_CONTEXT_CONTRACT.md`, `runtime/C01_INTELLIGENCE_ADDENDUM.md`, and `runtime/COLLECTOR_GUIDE.md` once. Start from `c01_v131_context.json` and `retained_document(name="analysis/c01_digest.json", field="overview")`. Separate `COIN` (`COIN_RWA` vs crypto-pure) from `INDEX`, prefer disjoint episodes, report OI quantity alongside USD notional (`G3`), verify catalyst freshness, use Collector V4 (`v4_primitives` `benchmark_1m`, `daily_continuity`, `flow_breadth`, `composite_auction`) when regime-decisive, and express benchmark boundaries as operational regime-transition conditions. Cite observation and receipt clocks separately. Use optional visual review (`<= 3` charts) and save `MARKET_CONTEXT.md`.
   For separately authorized dynamic focus, inspect `dynamic-status` and start one eligible lead via `start --authorize-public-network --dynamic-candidate <id>`.

3. **C02 and seal:** Stage `research/C02_ANTICIPATION.json` per `runtime/C02_GUIDANCE.md` with discriminating observation, competing explanation, falsifier, and uncertainty. Keep independent C03 discovery open. Call `attach --run-id <run_id>` to validate and seal C02 (host renders `C02_OUTPUT.md`).

4. **C03 discovery and handover:** Call `opportunity_discovery` once for full-universe research (keep targeted work within scope). Read `enrichment_input_coverage`, `family_coverage`, `family_directions`, and `preview_comparisons`. Test a consequential challenger across authorized `15m`/`1h`/`4h` slices before dossiers; use the `inspect_result_table` example in `C03_RESEARCH_GUIDANCE.md` for ties/omissions (repair failed queries before narrowing). Use `batch_candidate_bundle` for consequential cost/positioning checks and `v4_primitives`/charts only when they could change priority. Emit `render_report`, `research/c03_out/c03_handover.json` (v1.1), and the v2 intelligence-state candidate.

5. **Optional Revalidation & Publication:** Use `revalidate --run-id <id> --symbols ... --authorize-public-network` only for time-sensitive post-cutoff claims. Call `finish --run-id <id> --keep-lease-for-c04` (or `--release-lease` for C03-only) with `--partial`/`--degraded` if applicable.

## Tool Invocation (Windows PowerShell UTF-8 Stdin — Literal `$` Safe)
Read advertised schemas once; reuse retained handles.
- Composite auction: `v4_primitives({"op":"composite_auction","handles":["<profile-handle-1>","<profile-handle-2>"],"symbol":"AAVEUSDT"})`.
- `preview_per_group` accepts `0–5`. Put `slices` filters/sort/offset/limit inside each named object; omit `vp_handle` for V4 cards.
- Correlation: `candidate_correlation_matrix` takes `symbols`, common `lane`, integer `lookback`, and `min_overlap`.
- `render_report` takes `markdown` and `independent_discovery` (`status:"completed"`, `method_or_query`, `material_findings`, population `evidence_handles`, `shortlisted_symbols`, `comparative_decisions` with 1–8 handles each; empty needs `no_investigation_reason`; exceptions use `status:"exception"` and `exception_reason`).

```powershell
$py = '@PYTHON@'
$cli = '@RELEASE@/runtime/c03_tool.py'
$cfg = '<actual phase config returned by lifecycle>'
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
@'
{"include_text":false}
'@ | & $py $cli --config $cfg call context --args-stdin
```
Always pass JSON arguments containing `$` notionals via `--args-file` or single-quoted `@' ... '@` here-strings to `--args-stdin`.

## C2.2 Operational Intelligence Upgrade
- Evaluate `early_breakout`, `pre_expansion_pressure` (pure compression ≠ confirmed pressure), continuations, and reversals symmetrically on remaining room and contextual liquidity (no fixed 24h qV cutoff). Single-pass default; run `c03_tool.py schema-summary` when exact CLI args are needed.
