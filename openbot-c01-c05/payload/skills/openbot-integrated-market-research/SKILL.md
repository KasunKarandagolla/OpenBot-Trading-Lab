---
name: openbot-integrated-market-research
description: Perform fresh or follow-up evidence-grounded C01–C03 Binance USD-M USDT perpetual market research; acquire, understand, anticipate, discover and investigate with installed analytical resources. Research only.
---

# Integrated Market Researcher — 1.4.0-rc7-dev8

Use this skill when the owner requests fresh market research. Research only—no orders, account access, credentials, provider workarounds, or C04/C05 work. One active run at a time; coordinate acquisition through shared run tools. Use question-driven provider-neutral evidence selection (`COLLECTOR_GUIDE.md`); native Binance primary, local read-only **Collector V4** (`collector_v4.sqlite3`, `0 MB` network) for executed flow and exact `15m` profiles. **Basis is permanently retired** from active runtime dependencies.

## Installed Paths (Bound by `install_release.py`)
- Python interpreter: `@PYTHON@`
- Immutable release: `@RELEASE@`
- Owner settings: `@SETTINGS@`
- Lifecycle: `@RELEASE@/runtime/research_session.py`
- Read-only research tool CLI: `@RELEASE@/runtime/c03_tool.py`

Quote absolute paths in shell commands. Use native MCP when bound or `c03_tool.py` as provider-neutral fallback. Isolated Docker Python (`run_local_python`) is intentionally disabled by default (`novel_python_enabled=false`, `novel_python_required=false`) because deterministic batch tools cover standard research safely without unrestricted code execution.

## Research Workflow

1. **Start Run:** Run `"@PYTHON@" "@RELEASE@/runtime/research_session.py" --settings "@SETTINGS@" start --authorize-public-network` (add `--scope complete|partial|targeted [--symbols SYM ...]` when scoped). Inspect `prior_intelligence(section="preflight")` for scope (`complete`, `partial`, or `targeted` with `"targeted_patch": true`) and `capabilities.collector_binding` for Collector V4 status. Cache writes use bounded Windows retry (`atomic_replace_with_retry`) and never mark incomplete series complete. On failure preserve evidence and finish honestly with `--partial` or `--degraded`.

2. **C01 (Market Understanding):** Read `c01/runtime/skills/openbot-market-context/SKILL.md`, `c01/contracts/MARKET_CONTEXT_CONTRACT.md`, `runtime/C01_INTELLIGENCE_ADDENDUM.md`, and `runtime/COLLECTOR_GUIDE.md` once. Start from `c01_v131_context.json` and `retained_document(name="analysis/c01_digest.json", field="overview")` (`daily_context`, benchmarks, breadth, session/weekend baseline). Separate `COIN` (crypto-pure vs `COIN_RWA`) from `INDEX`, prefer disjoint episodes, report OI quantity alongside USD notional (`G3`), verify intraday catalyst freshness (never carry stale macro/crypto-shock assumptions silently), inspect aligned local zero-network Collector V4 intelligence (`collector_market`, `collector_cards`, and `v4_primitives` `benchmark_1m`, `daily_continuity` (requires a symbol), `flow_breadth`, `composite_auction`), and express key benchmark boundaries as operational regime-transition conditions. Stamp macro catalysts `verified_primary`, `secondary_unverified`, or `stale`. Archive external checks in `external_source_dir/*.json`, use optional selective visual review (`<= 3` charts), and save `MARKET_CONTEXT.md`.

For C01, reuse the inline briefing's native breadth, relative returns and quote-volume concentration with the benchmark Collector V4 window facts. Cite the observed window and receipt timing separately. Frame distinct discovery questions for leadership, weakness, and rotation.

For separately authorized dynamic focus, inspect `dynamic-status` and start one eligible investigation with `start --authorize-public-network --dynamic-candidate <id>`. The command supplies its own symbol under the normal lease. Read `context.discovery_origin` as a lead; use ordinary C04/C05 validation and publication.

3. **C02 and seal:** Stage `research/C02_ANTICIPATION.json` using `runtime/C02_GUIDANCE.md`. Give each lens a discriminating observation, competing explanation and falsifier. Call `attach --run-id <run_id>` to validate C02 and seal the context and external records. The host renders `C02_OUTPUT.md`.

4. **C03 discovery and handover:** Follow the effective comparative policy in the capability header. For full-universe research call `opportunity_discovery` once. For targeted runs keep the receipt within the focused scope. Compare distinct closed-evidence families across the authorized 15m, 1h and 4h population. Use `family_coverage`, `family_directions` and `preview_comparisons` to identify material questions and untested groups. Inspect consequential rows outside the preview with `inspect_result_table`. Use `C03_RESEARCH_GUIDANCE.md` for selective comparisons, `batch_candidate_bundle` for liquidity and positioning, and `v4_primitives` or charts for specific auction and flow questions. Report data gaps, tests of rival explanations and sourced dispositions via `render_report`. Bind the population handle and material `comparative_decisions`, emit `research/c03_out/c03_handover.json` (v1.1), and stage the v2 intelligence-state candidate.

5. **Optional Revalidation & Publication:** Use `revalidate --run-id <id> --symbols ... --authorize-public-network` only if a time-sensitive claim needs a separate post-cutoff observation. Call `finish --run-id <id> --keep-lease-for-c04` for the combined C01–C05 workflow (or `--release-lease` for C03-only terminal work; add `--partial`/`--degraded` if applicable) to validate `c03_handover.json`, audit hypothesis lineage, export immutable `evidence_snapshot.sqlite`, promote referenced evidence handles, and publish revision-checked `state/intelligence_state.json`.

## Tool Invocation (Windows PowerShell UTF-8 Stdin — Literal `$` Safe)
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
