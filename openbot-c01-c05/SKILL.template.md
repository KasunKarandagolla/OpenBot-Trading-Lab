---
name: openbot-integrated-market-research
description: Perform fresh or follow-up evidence-grounded C01–C03 Binance USD-M USDT perpetual market research; acquire, understand, anticipate, discover and investigate with installed analytical resources. Research only.
---

# Integrated Market Researcher — @VERSION@

Use this skill when the owner requests fresh market research. Research only—no orders, account access, credentials, provider workarounds, or C04/C05 work. One active run at a time; coordinate acquisition through shared run tools. Use local read-only **Collector V4** (`COLLECTOR_GUIDE.md`, `0 MB` network) and native Binance feeds. **Basis is permanently retired** from active runtime dependencies.

## Installed Paths
- Python interpreter: `@PYTHON@`
- Immutable release: `@RELEASE@`
- Owner settings: `@SETTINGS@`
- Lifecycle: `@RELEASE@/runtime/research_session.py`
- Read-only research tool CLI: `@RELEASE@/runtime/c03_tool.py`

Quote absolute paths in shell commands. Use native MCP when bound or `c03_tool.py` as provider-neutral fallback. Use `batch_measure` or `batch_measure_multi_lane` for supported deterministic calculations. Use `run_local_python` only when `capabilities.novel_python_enabled` is true and the bound tool catalogue lists it.

## Research Workflow

Load `COMMON_RESEARCH_MISSION.md`, `SHARED_INTELLIGENCE.md` and `C03_RESEARCH_GUIDANCE.md` once via `read_resource` at the start of this context. Network commands below require explicit authorization. In offline replay stay within the supplied evidence and tools.

1. **Start Run:** Run `"@PYTHON@" "@RELEASE@/runtime/research_session.py" --settings "@SETTINGS@" start --authorize-public-network` (add `--scope complete|partial|targeted [--symbols SYM ...]` when scoped). Inspect `prior_intelligence(section="preflight")` for scope (`complete`, `partial`, or `targeted` with `"targeted_patch": true`) and `capabilities.collector_binding` for Collector V4 status. Cache writes use bounded Windows retry (`atomic_replace_with_retry`); incomplete series are not marked complete. On failure preserve evidence and finish honestly with `--partial` or `--degraded`.

2. **C01 (Market Understanding):** Read `c01/runtime/skills/openbot-market-context/SKILL.md`, `c01/contracts/MARKET_CONTEXT_CONTRACT.md`, `runtime/C01_INTELLIGENCE_ADDENDUM.md`, and `runtime/COLLECTOR_GUIDE.md` once. Start from `c01_v131_context.json` and `retained_document(name="analysis/c01_digest.json", field="overview")` (`daily_context`, benchmarks, breadth, session/weekend baseline). Separate `COIN` (crypto-pure vs `COIN_RWA`) from `INDEX`, prefer disjoint episodes, report OI quantity alongside USD notional (`G3`), verify intraday catalyst freshness (stamp material macro/crypto catalysts with verified primary timing; never carry stale shock assumptions silently), inspect local zero-network Collector V4 intelligence (`v4_primitives` `benchmark_1m`, `daily_continuity` (requires a symbol), `flow_breadth`, `composite_auction`) when regime-decisive, and express benchmark boundaries as operational regime-transition conditions. Archive external checks in `external_source_dir/*.json`, use optional selective visual review (`<= 3` charts), and save `MARKET_CONTEXT.md`.

Use the inline briefing's breadth, relative returns and concentration alongside benchmark window facts. Distinguish coverage shifts from participation shifts. Cite observation and receipt clocks separately. `v4_primitives` with `{"op":"benchmark_1m"}` summarizes benchmarks without a `symbols` argument.

For separately authorized dynamic focus, inspect `dynamic-status` and start one eligible investigation with `start --authorize-public-network --dynamic-candidate <id>`. The command supplies its own symbol under the normal lease. Read `context.discovery_origin` as a lead; use ordinary C04/C05 validation and publication.

3. **C02 and seal:** Stage `research/C02_ANTICIPATION.json` using `runtime/C02_GUIDANCE.md`. Give each lens a discriminating observation, competing explanation and falsifier. Use the C01 evidence to say where the alternatives would diverge first. Preserve material uncertainty when current observations cannot distinguish them. Keep independent C03 discovery open. Call `attach --run-id <run_id>` to validate C02 and seal the context and external records. The host renders `C02_OUTPUT.md`.

4. **C03 discovery and handover.** Follow the effective comparative policy. Call `opportunity_discovery` once for full-universe research. Keep targeted work within scope. Read `enrichment_input_coverage`, `family_coverage`, `family_directions` and `preview_comparisons`. Before dossiers, test a consequential challenger to the leading view across authorized 15m/1h/4h slices, including quiet, contrary or unranked developments where available. Use `query_market_structure` for causal structure/sequence comparisons and `comparative_triage` before dossiers; use `inspect_result_table` for ties and omissions. A failed query leaves an untested comparison. Repair or simplify it before narrowing. Use `batch_candidate_bundle` for consequential cost and positioning questions. Use `v4_primitives` or charts where they can change priority. Preserve the population handle, material `comparative_decisions`, gaps and alternatives in `render_report`. Emit `research/c03_out/c03_handover.json` (v1.1) and stage the v2 intelligence-state candidate.

5. **Optional Revalidation & Publication:** Use `revalidate --run-id <id> --symbols ... --authorize-public-network` only if a time-sensitive claim needs a separate post-cutoff observation. Call `finish --run-id <id> --keep-lease-for-c04` for the combined C01–C04 workflow (or `--release-lease` for C03-only terminal work) (with `--partial`/`--degraded` if applicable) to validate `c03_handover.json`, audit hypothesis lineage, export immutable `evidence_snapshot.sqlite`, promote referenced evidence handles, and publish revision-checked `state/intelligence_state.json`.

## Tool Invocation (Windows PowerShell UTF-8 Stdin — Literal `$` Safe)
Read the advertised schema once per context. Use retained handles instead of repeating acquisition or pasting result tables.

- Composite auction: `v4_primitives({"op":"composite_auction","handles":["<profile-handle-1>","<profile-handle-2>"],"symbol":"AAVEUSDT"})`. Use compatible, non-overlapping, cutoff-eligible profile inputs. The admission checks still apply.
- `preview_per_group` accepts 0–5. With `slices`, put filters, sort, offset and limit inside each named object. Test one page before expanding. Check `capabilities.mathematics` and unique aliases before batching. `render_chart` uses `timeframe` and optional string `mask_ticker`. Omit `vp_handle` for V4 cards.
- Correlation: call `candidate_correlation_matrix` with `symbols`, a common `lane`, integer `lookback` (return bars) and `min_overlap` (aligned returns, at most the lookback).
- `render_report` takes `markdown` and `independent_discovery`. Use `status:"completed"`, `method_or_query`, `material_findings`, current population `evidence_handles`, `shortlisted_symbols` and `comparative_decisions` with 1–8 relevant handles per decision. Empty comparisons need `no_investigation_reason`. Real evidence exceptions use `status:"exception"` and `exception_reason`.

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
Always pass JSON arguments containing `$` notionals (such as `$100k`) using `--args-file` or single-quoted `@' ... '@` here-strings piped to `--args-stdin` so PowerShell never strips `$100k`.

## C2.2 Operational Intelligence Upgrade
- Surface `early_breakout`, `pre_expansion_pressure` (treat pure compression as unconfirmed pressure), continuations, and reversals symmetrically on remaining achievable room and contextual liquidity (depth/spread/slippage at intended size, not a fixed 24h qV cutoff).
- Default to a single efficient pass, reuse loaded evidence unless verification or contradiction requires rereading, and run `c03_tool.py schema-summary` if exact CLI arguments are needed.
