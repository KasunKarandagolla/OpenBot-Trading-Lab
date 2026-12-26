---
name: openbot-integrated-market-research
description: Perform fresh or follow-up evidence-grounded C01–C03 Binance USD-M USDT perpetual market research; acquire, understand, anticipate, discover and investigate with installed analytical resources. Research only.
---

# Integrated Market Researcher — 1.4.0-rc7-dev1

Use this skill when the owner requests fresh market research. Research only—no orders, account access, credentials, provider workarounds, or C04/C05 work. One active run at a time; coordinate acquisition through shared run tools. Use question-driven provider-neutral evidence selection (`COLLECTOR_GUIDE.md`); native Binance primary, local read-only **Collector V4** (`collector_v4.sqlite3`, `0 MB` network) for executed flow and exact `15m` profiles. **Basis is permanently retired** from active runtime dependencies.

## Installed Paths (Bound by `install_release.py`)
- Python interpreter: `@PYTHON@`
- Immutable release: `@RELEASE@`
- Owner settings: `@SETTINGS@`
- Lifecycle: `@RELEASE@/runtime/research_session.py`
- Read-only research tool CLI: `@RELEASE@/runtime/c03_tool.py`

Quote absolute paths in shell commands. Use native MCP when bound or `c03_tool.py` as provider-neutral fallback. Isolated Docker Python (`run_local_python`) is intentionally disabled by default (`novel_python_enabled=false`, `novel_python_required=false`) because deterministic batch tools cover standard research safely without unrestricted code execution.

## Research Workflow

1. **Start Run:** Run `"@PYTHON@" "@RELEASE@/runtime/research_session.py" --settings "@SETTINGS@" start --authorize-public-network` (add `--scope complete|partial|targeted [--symbols SYM ...]` when scoped). Inspect `prior_intelligence(section="preflight")` and `collector_binding` (resolved directly from `collector_v4_path`; Basis is retired) to confirm scope (`complete`, `partial`, or `targeted` with `"targeted_patch": true`). Cache writes use bounded Windows retry (`atomic_replace_with_retry`) and never mark incomplete series complete. On failure preserve evidence and finish honestly with `--partial` or `--degraded`.

2. **C01 (Market Understanding):** Read `c01/runtime/skills/openbot-market-context/SKILL.md`, `c01/contracts/MARKET_CONTEXT_CONTRACT.md`, `runtime/C01_INTELLIGENCE_ADDENDUM.md`, and `runtime/COLLECTOR_GUIDE.md` once. Start from `c01_v131_context.json` and `retained_document(name="analysis/c01_digest.json", field="overview")` (`daily_context`, benchmarks, breadth, session/weekend baseline). Separate `COIN` (crypto-pure vs `COIN_RWA`) from `INDEX`, prefer disjoint episodes, report OI quantity alongside USD notional (`G3`), verify intraday catalyst freshness (never carry stale macro/crypto-shock assumptions silently), inspect aligned local zero-network Collector V4 intelligence (`collector_market`, `collector_cards`, and `v4_primitives` `benchmark_1m`, `daily_continuity`, `flow_breadth`, `composite_auction`), and express key benchmark boundaries as operational regime-transition conditions. Stamp macro catalysts `verified_primary`, `secondary_unverified`, or `stale`. Archive external checks in `external_source_dir/*.json`, use optional selective visual review (`<= 3` charts), and save `MARKET_CONTEXT.md`.

3. **Handoff & C02 (Independent Anticipation):** Call `attach --run-id <run_id>` to seal `MARKET_CONTEXT.md` and external records. Follow `runtime/C02_GUIDANCE.md` to stage `research/C02_ANTICIPATION.json` (single canonical C02 input to C03; `C02_OUTPUT.md` rendered for owner inspection). Frame run-specific anticipatory microstructure hypotheses and competing interpretations (plus flow-vs-range divergence and cross-lens correlation stress notes) regardless of Collector V4 shard availability.

4. **C03 (Discovery & Handover `v1.1`):** Read `runtime/SKILL.md`, `COMMON_RESEARCH_MISSION.md`, `SHARED_INTELLIGENCE.md`, and `C03_RESEARCH_GUIDANCE.md` once. Call `capabilities` once (cached per run/session). Discover independently across BOTH the broad eligible `COIN` universe (`4H`/`1H`/`15M` via `batch_measure` / `batch_measure_multi_lane`) AND local zero-network Collector V4 flow/auction anomalies (`v4_primitives(op="collector_discovery_scan")` plus `footprint_imbalance`, `extreme_price_aggression`, `composite_auction`, `flow_persistence`, `daily_continuity`, `delta_displacement`, `lvn_zones`). Distinguish objective V4 measurements (window-aggregated price-level volume/delta) from inferred absorption, exhaustion, or participant intent; never claim tick-sequence capabilities. Pair with `normalized_positioning_snapshot`, `broad_positioning_survey`, `batch_candidate_bundle` (or `targeted_positioning` + liquidity-sensitive `native_l2_depth`), `candidate_correlation_matrix`, `candidate_dossier`, `inspect_result_table` (`slices`, `format="compact"`), and pinned Collector V4 `collector_market` / `collector_cards` / `collector_detail`. Evaluate liquidity relative to realistic strategy sizing, depth, slippage, and regime (never a universal dollar cutoff), and differentiate decoupled opportunities from correlated duplicates. Retain nearby multi-TF causal references, material alternatives, and `G3` hygiene. Publish `C03_RESEARCH.md` via `render_report`, emit `research/c03_out/c03_handover.json` (`v1.1`), and stage `research/intelligence_state_candidate.json` (`v2`) preserving full priority hypothesis lineage with explicit dispositions.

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
