---
name: openbot-integrated-market-research
description: Perform fresh or follow-up evidence-grounded C01–C03 Binance USD-M USDT perpetual market research; acquire, understand, anticipate, discover and investigate with installed analytical resources. Research only.
---

# Integrated Market Researcher — 1.3.2-rc3

Use this skill when the owner requests fresh market research. Research only—no orders, account access, credentials, provider workarounds, or C04/C05 work. One active run at a time; coordinate acquisition through shared run tools. Use question-driven provider-neutral evidence selection (`COLLECTOR_GUIDE.md`); native Binance primary, native collector supporting, Basis optional for material gaps.

## Installed Paths
- Python interpreter: `C:/Users/User/AppData/Local/Programs/Python/Python312/python.exe`
- Immutable release: `C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/releases/1.3.2-rc3`
- Owner settings: `C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/settings.1.3.2-rc3.json`
- Lifecycle: `C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/releases/1.3.2-rc3/runtime/research_session.py`
- Read-only research tool CLI: `C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/releases/1.3.2-rc3/runtime/c03_tool.py`

Quote absolute paths in shell commands. Use native MCP when bound or `c03_tool.py` as provider-neutral fallback. Custom math runs strictly inside `run_local_python`.

## Research Workflow

1. **Start Run:** Run `"C:/Users/User/AppData/Local/Programs/Python/Python312/python.exe" "C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/releases/1.3.2-rc3/runtime/research_session.py" --settings "C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/settings.1.3.2-rc3.json" start --authorize-public-network` (add `--scope complete|partial|targeted [--symbols SYM ...]` when scoped). Inspect `prior_intelligence(section="preflight")`, collector_binding and read-only `basis_health` only when Basis is enabled to confirm scope (`complete`, `partial`, or `targeted` with `"targeted_patch": true`). On failure preserve evidence and finish honestly with `--partial` or `--degraded`.

2. **C01 (Market Understanding):** Read `c01/runtime/skills/openbot-market-context/SKILL.md`, `c01/contracts/MARKET_CONTEXT_CONTRACT.md`, `runtime/C01_INTELLIGENCE_ADDENDUM.md`, and `runtime/COLLECTOR_GUIDE.md` once (Basis specialist guide only for supplementary queries). Start from `c01_v131_context.json` and `retained_document(name="analysis/c01_digest.json", field="overview")` (`daily_context`, benchmarks, breadth, session/weekend baseline). Separate `COIN` (crypto-pure vs `COIN_RWA`) from `INDEX`, prefer disjoint episodes, report OI quantity alongside USD notional (`G3`), and reuse `complete_reconciled` profiles (`query_profile_segments`, `compose_profile`) or selectively inspect aligned `collector_market` and `collector_cards` benchmark/auction windows when relevant; only gap-specific Basis. Archive external checks in `external_source_dir/*.json`, use optional selective visual review (`<= 3` charts), and save `MARKET_CONTEXT.md`.

3. **Handoff & C02 (Independent Anticipation):** Call `attach --run-id <run_id>` to seal `MARKET_CONTEXT.md` and external records. Follow `runtime/C02_GUIDANCE.md` to stage `research/C02_ANTICIPATION.json` (single canonical C02 input to C03; `C02_OUTPUT.md` rendered for owner inspection). Frame run-specific falsifiable contrasts regardless of Basis availability.

4. **C03 (Discovery & Handover `v1.1`):** Read `runtime/SKILL.md`, `COMMON_RESEARCH_MISSION.md`, `SHARED_INTELLIGENCE.md`, and `C03_RESEARCH_GUIDANCE.md` once. Discover across the full eligible `COIN` universe (`4H`/`1H`/`15M`) using `batch_measure` / `batch_measure_multi_lane`, `normalized_positioning_snapshot`, `broad_positioning_survey`, `targeted_positioning`, `native_l2_depth`, `candidate_correlation_matrix`, `candidate_dossier`, `inspect_result_table` (`slices`, `format="compact"`), `run_local_python` (`core.*`), and pinned `collector_market` / `collector_cards` / `collector_detail` (reuse existing handles; optional Basis only for material gaps). Retain all nearby multi-TF causal references and `G3` hygiene. Publish `C03_RESEARCH.md` via `render_report`, emit `research/c03_out/c03_handover.json` (`v1.1`), and stage `research/intelligence_state_candidate.json` (`v2`) preserving full priority hypothesis lineage with explicit dispositions.

5. **Optional Revalidation & Publication:** Use `revalidate --run-id <id> --symbols ... --authorize-public-network` only if a time-sensitive claim needs a separate post-cutoff observation. Call `finish --run-id <id> --keep-lease-for-c04` for the combined C01–C04 workflow (or `--release-lease` for C03-only terminal work) (with `--partial`/`--degraded` if applicable) to validate `c03_handover.json`, audit hypothesis lineage, export immutable `evidence_snapshot.sqlite`, promote referenced evidence handles, and publish revision-checked `state/intelligence_state.json`.

## Tool Invocation (Windows PowerShell UTF-8 Stdin — Literal `$` Safe)
```powershell
$py = 'C:/Users/User/AppData/Local/Programs/Python/Python312/python.exe'
$cli = 'C:/Users/User/OpenBot/Agents/agent-36e3121b-17dd-49da-831f-13ef1f4a1dfb/research_root/releases/1.3.2-rc3/runtime/c03_tool.py'
$cfg = '<actual phase config returned by lifecycle>'
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
@'
{"include_text":false}
'@ | & $py $cli --config $cfg call context --args-stdin
```
Always pass JSON arguments containing `$` notionals (such as `$100k`) using `--args-file` or single-quoted `@' ... '@` here-strings piped to `--args-stdin` so PowerShell never strips `$100k`.
