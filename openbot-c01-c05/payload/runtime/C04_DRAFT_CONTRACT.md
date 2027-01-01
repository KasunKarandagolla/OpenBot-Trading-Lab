# C04 offline draft contract (provisional; host binding remains)

`c04_handover.py` is the executable validator. `c04_offline.py validate` returns computed geometry and evidence blockers. `bundle` writes a separate immutable offline draft directory; it is **not** an active C05 handover, state commit or production publication. Never route these drafts to C05 as production-ready. The developer must complete exact provider-field/condition binding, visual adjudication and state publication before enabling routing. The agent's claimed preparation and market readiness are distinct from validated production status.

## Envelope

`schema`: `openbot-c04-handover-v1-draft`; `c04_run_id`: unique ID; `source_run_id`, `source_cutoff_ms`, `source_handover_sha256`: exact prepared context values; `decision_ms`: distinct clock (historical decision must not use later observations unless explicitly separated); `base_state_revision`: host revision (0 offline); `comparison_summary`: professional comparative conclusion; `opportunities`: array; `zero_preparation_rationale`: required if no preparation requested. No account assumptions, exact order fields, probability/expectancy fields or authorization.

## Opportunity

`opportunity_id` stable identifier; `revision` positive integer; `predecessor_id` optional; `evolution_reason` required with predecessor. `source_opportunity_ids`: inherited IDs for same symbol (empty for new hypothesis with `new_hypothesis_basis`); `symbol`, `horizon`, `direction` (`long`, `short`, `two_sided`, `uncertain`). `thesis`, `development`, `comparison`, `timing`, `negative_knowledge`: nonempty texts (explicit unknown/not previously assessed allowed). `rivals`, `limitations`: text arrays. `attention`: high/conditional/low/declined. `preparation`: suitable_now/suitable_conditional/not_suitable/unresolved. `market_readiness`: ready/conditional/unresolved/invalidated/expired. `disposition`: developed/retained/unattractive/invalidated/superseded/expired/unresolved. `supporting_handles`: unique handle strings; `dependency_links`: `{kind,ref}` list (benchmark_regime/sector/cluster/independent/evidence/other). `conditions`: object with `wake`, `readiness`, `invalidation`, `expiry` (typed condition or null). `scenarios`: array (may be empty for unresolved retained thesis); `c05_obligations`: nonempty texts when preparation is requested. No quotas or mandatory candidate coverage.

## Scenario

`scenario_id`, `direction` (long/short), `rationale`; `entry_region`: `{low,high,basis,condition,origin_handles}`; `invalidation`: `{level,basis,condition,observation_type,lane,binding}` where level may be null for qualitative/zone-only invalidation (no point-R; blocker). `observation_type`: closed_bar/live_snapshot/qualitative; `lane`: 15m/1h/4h/1d for closed bar, null for live. `references`: list of `{id,level,role,basis,condition,binding}`, role obstacle/destination/other, destination requires conditional path text. Binding: `{handle_id,field,symbol,lane}` points to an exact structured numeric source, not free text. Qualified Collector V4 structural lane aliases are accepted (`profile` maps to `15m`; `daily` maps to `1d`); `benchmark` (`1m` resolution sealed in `15m` segments) and `flow`/`focus` (`5m`) must not bind as structural `15m` boundaries. Missing binding => explicit blocker. A scenario's price region and invalidation are analytical, not orders. Host computes gross R ranges, signed distances and ordered references; no agent-supplied result needed. Optional `friction`: `{slippage,fee_rt_bps_assumed,extra_spread_bps_assumed,slippage_includes_spread,funding}`. Slippage has status, measured reference `notional_usd`, buy/sell bps and evidence_handle where measured. Fees report `fee_source: "assumed_config"` when supplied and always `verified_account_fees: null`. Funding has rate_pct, cadence_hours, settlements (use cadence-matched `settlements_for_horizon` bounds when phase is unknown), rate_kind, evidence_handle. Values are sensitivity inputs, not forecasts. Unknown costs remain null. Optional `cost_sensitivity`: `{reference_id,assumption,favorable_cost_pct,adverse_cost_pct}` separately stated illustrative path assumptions. Align prose disposition with structured `preparation` status (`watch_only` / reserve ideas are never presented as identical executable trade plans).

> **Authoritative Publication:** Offline drafts written by `c04_offline.py write-bundle` remain `production_routable: false`. Host-controlled `c04_orchestrator.py auto-publish` atomically publishes authoritative intelligence state (`execution_authorized: false`), releases the research lease, and writes the idempotent `c05_wp2_handover.json` consumed by the Architecture D C05 worker.

## Typed conditions

- `{"kind":"all","conditions":[...]}` / `any`: three-valued boolean (true/false/unknown); bounded nesting. No free-code execution.
- `{"kind":"price","symbol":"EXAMPLEUSDT","observation_type":"closed_bar","lane":"1h","op":"lt","level":98,"max_age_ms":7200000,"reference_handle":"<32-hex handle>"}`. For live snapshot use lane null. Observation is host-qualified `symbol,observation_type,lane,observed_ms,price,eligible`. Only matching, fresh, nonfuture, eligible observations count. Conflicting latest measurements => unknown. Operators gt/gte/lt/lte/eq.
- `{"kind":"clock_at_or_after","at_ms":123}` only for wake/expiry; not readiness or invalidation. Clock is not catalyst confirmation.
- `{"kind":"event_confirmed","id":"event_key","description":"..."}` or `qualitative`: unknown unless qualified adjudication supplied. Current pure evaluator accepts explicit booleans from trusted caller; host must bind to real eligible evidence and time.

Invalidation and expiry must be false and readiness true for structural readiness supported; unknown blocks it. No automatic professional disposition or execution authorization. Conditions are not scheduled tasks and no polling exists. Missing exact level/condition bindings, provider semantics or historical archive remain host-integration blockers.

### C05 readiness declarations

A scenario readiness `qualitative` node can include `evidence`. Use
`{"kind":"all","conditions":[...]}` or `any` to describe required observations
or alternatives. A leaf can be `{"kind":"entry_sequence"}` when the scenario
declares that sequence. A metric leaf has `kind:"metric"`, `metric`, and
`unit`. The metric supplies the C05 capability, a unique `id`, exact
`symbol`, `lane` (null for a book), `params`, `max_age_ms`, and
`required:true`. For a deterministic condition supply `op` and numeric
`value`. For example, a round-trip book cost leaf uses
`l2.rt_slippage_bps`, `unit:"bps"`, an exact `params.notional_usd`,
and an authored `lt` or `lte` ceiling in bps. Set `recheck:true` only
for deterministic native book comparisons that can be rerun at application
and fill. Closed flow and profile metrics need a matching lane and
`params.window_ms`. OI change needs the exact period and lookback.
The validator reports unsupported capability, unit and scope before routing.

The scenario's `c05_obligation_bindings` classifies each original
`c05_obligations` item in order. Each entry supplies `kind` of
`readiness` (with the declared `condition_id`), `entry_sequence`,
`invalidation`, `expiry`, or `context`. Context is background only.
An undeclared material obligation remains unresolved; preserve it as a
watch until its source can supply a usable declaration.

### Prospective ordered entry confirmation

For a scenario with a fixed analytical invalidation and an evidence-bound first obstacle, supply scenario-level `multipath` when evaluating partial exits, expiry and friction. Use measured fee/spread/slippage inputs and instrument tick/lot data when available. Preserve unknown costs and compare full stop, partial exit then reversal, continuation and expiry without invented probabilities. A rejected calculation blocks preparation.

When one closed event must follow another, add `entry_sequence` to the specific scenario. It contains `stages` and `completion_ttl_ms`. Each of the 2–8 ordered stages has a unique `id`, a typed `when` condition, and an integer `max_wait_ms`. Within a stage, use evidence-bound `price` conditions or `all`/`any` combinations of those conditions on the scenario symbol and one closed lane. Different stages may use different lanes. For a breakout and retest, a 1h close above qualified resistance may precede a 15m close inside the authored retest band, then another 15m close demonstrating renewed acceptance. Each stage needs a distinct, strictly later close. A direct breakout and a retest entry may be separate scenarios when the economics or confirmation differ.

The first stage must occur after C04 publication and within its own wait. Each later wait starts at the preceding witnessed close. Conditions apply only to eligible bars with known receipt times. Earlier witnesses are historical facts once qualified. The final witness must still meet its age and completion TTL at the decision. The combined lookback for later waits and TTL is at most four days. Missing, forming or clock-inconsistent bars cannot satisfy a stage. Use monitor-only for an ordered condition that needs unsupported observations or professional judgment.

## Session 02 portable refinements (legacy drafts remain readable, never promoted)

Tool discovery (`list-tools`) returns actual top-level `input_schema` for each method. Use `handle_id` consistently; the legacy `handle` alias is accepted, but conflicting aliases are rejected. `artifact` / `artifact_unqualified`: optional `symbol`, `fields` (exact absolute paths without symbol, relative to original matched object with symbol), or explicit `full:true` for the entire original. Large unfiltered results default to a summary; large symbol matches default to an index if no fields are selected. Returned `path` preserves original indices; never bind to a reindexed projection. Unqualified views remain quarantined. `frozen_measures_batch`: `{requests:[{symbol,lane,bars},...]}`. `validate_draft` defaults to compact blockers; `full_receipt:true` includes computed scenario trees. `write-bundle` still stores the complete receipt. `1d` is supported where qualified, not mandatory.

Each developed scenario should contain its own `conditions` (same four groups and typed grammar). Opportunity-level conditions remain a high-level retention summary, not sufficient for scenario promotion. A readiness path may use deterministic evidence-backed predicates alone when they capture the professionally authored condition. Include `qualitative` only where professional review is essential, and preserve it as a required predicate on that path. A calendar clock never substitutes for confirmation. Qualitative confirmation ids must distinguish opposing scenarios. Host confirmation records for later evaluation require `{value:bool, observed_ms:int, available_ms:int, eligible:true, valid_until_ms:int|null}` in a list per id, authorized and source-bound by the host; never back-project a later confirmation into earlier checkpoints. Legacy boolean support is diagnostic only. Unresolved required conditions may remain unknown. A C05 consultation may resolve named qualitative readiness conditions against its host-qualified evidence, subject to its freshness and promotion contract. Unavailable or unsupported event predicates remain unresolved. Old drafts without scenario conditions receive routing-contract blockers; never automatically translate weak historical thresholds into readiness.

Direct vision uses opportunity-level `visual_records` (no compulsory isolated worker). Material records retain `observation`, `material_change`, `symbol`, `lane`, `chart_sha256`, and `adjudication:{verdict,numerical_checks,supporting_handles,exact_checks}`. `numerical_checks` contains descriptive text; `exact_checks` contains at least one `{kind:"frozen_bar",close_ms,field,expected}` (field o/h/l/c/v/qv/tb/tq/tc) within the rendered window, or `{kind:"artifact_field",binding:{handle_id,field,symbol,lane},expected}`. Host verifies chart bytes against its render receipt, snapshot identity and exact values. Verification is not proof of correct interpretation. Missing receipt/check => routing blocker, not invented adjudication. The host must protect its chart/receipt directory from arbitrary agent writes.

The receipt has separate `blocking_evidence_and_geometry`, `routing_contract_blockers`, `scenario_contracts`, and `execution_economics_unknown`. Zero original evidence/geometry blockers does not imply routable. Degraded reports lacking a trusted registry have unverified decision-clock eligibility. All portable outputs remain `production_routable:false`; the final host gate must enforce both blocker collections and host-qualified scenario status, and distinguish conditional preparation from market/ execution readiness. Do not require known actual fees to retain or conditionally prepare an opportunity; do require them for any claim of actual net execution economics.

## v1.3 WP1 canonical examples (non-normative schema illustrations)

### Minimal valid `visual_records[0]` entry

```json
{
  "symbol": "EXAMPLEUSDT",
  "lane": "4h",
  "chart_sha256": "<64-hex-sha256-of-rendered-png>",
  "observation": "Price rejected prior range high with upper wick and declining volume.",
  "material_change": true,
  "adjudication": {
    "verdict": "confirmed",
    "numerical_checks": ["4h close sits below prior resistance zone"],
    "supporting_handles": ["<32-hex-handle>"],
    "exact_checks": [
      {
        "kind": "frozen_bar",
        "close_ms": 1797508799999,
        "field": "c",
        "expected": 100.25
      }
    ]
  }
}
```

Valid `adjudication.verdict` enum values are strictly `confirmed`, `refuted_by_exact_math`, or `preserved_as_unresolved_tension`. `material_change` must be a strict JSON boolean (`true` or `false`).

### Optional cross-symbol `BTCUSDT` invalidation predicate (only when thesis depends on BTC)

```json
{
  "kind": "price",
  "symbol": "BTCUSDT",
  "observation_type": "closed_bar",
  "lane": "4h",
  "op": "gt",
  "level": 46500.0,
  "max_age_ms": 14400000,
  "reference_handle": "<32-hex-btc-handle>"
}
```

Cross-symbol `BTCUSDT` predicates are **optional** and should only be attached when the hypothesis genuinely depends on BTC regime behavior; instrument-specific theses may omit them.

## Two-Book Architecture (`horizon_profile` and `book_views`)

- **Opportunity-level `horizon_profile`** (optional object on each opportunity):
  - `book`: `"swing"` or `"tactical"`
  - `structural_lane`: one of `"1d"`, `"4h"`, `"1h"`, `"15m"` (used as the authoritative structural timeframe for lane-migration lineage; never inferred from `invalidation.lane` or free-text `horizon`)
  - `execution_lane` (optional): one of `"1d"`, `"4h"`, `"1h"`, `"15m"`
- **Draft-level `book_views`** (when included, MUST declare both `"swing"` and `"tactical"` keys explicitly):
  - `status`: `"populated"`, `"empty"`, or `"unassessed"`
  - `opportunity_ids`: unique draft opportunity IDs belonging to that book (must be empty when `status` is `"empty"` or `"unassessed"`)
  - `scenario_refs` (recommended for populated books): list of `{"opportunity_id", "revision", "scenario_id", "structural_lane"}` entries matching actual draft scenarios and opportunity revisions
  - `empty_reason` (required ONLY when `status == "empty"`; must be `null`/omitted otherwise): one of `"no_structural_edge"`, `"regime_hostile"`, `"benchmark_blocked"`, `"data_or_coverage_gap"`, `"correlated_exposure_only"`, `"awaiting_confirmation"`
  - `rationale`: non-empty explanation when `status == "empty"`
- A single symbol may legitimately appear in both `swing` and `tactical` books as separate opportunities with explicit lineage and exposure; do not mechanically force one-book-per-symbol exclusion.
