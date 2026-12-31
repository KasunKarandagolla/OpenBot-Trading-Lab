"""C05 Architecture D individualized strategy compilation contract & batch planner (P04, Blueprint §3.1).

Preserves WP1 `c05_schema.py` (`openbot-c05-plan-v1`) untouched for backward
compatibility while introducing `openbot-c05-plan-v2`:
- Configurable batching of related/correlated/same-book opportunities (default 2-4 per call).
- Dispositions: prepare | monitor_only | suspend | reject (never forces a trade plan).
- Flexible entry styles + justified elastic tolerances + missed-move cancellation guard.
- Three independent clocks: entry_expiry_ts, reassessment_deadline_ts, position_management_horizon_ts.
- Liquidity-sensitive reference_notional_usd within configured [min, max] bounds (no forced buckets).
- Revisable market_dependency_profile (btc_sensitivity, eth_sensitivity, regime_assumptions, shock_routing_hints).
- Strategy-specific worker autonomy, wake triggers (adaptive cooldowns, no fixed per-plan cap),
  and deterministic fallback behavior (including open-position protective action).
- Structured Kleene 3-valued expressions reused from c05_schema (zero arbitrary executable code).
- Hard structural lock: execution_authorized=False.

Continuous Tier 1/2/3 runtime, portfolio coordinator, and shadow execution
lifecycle are deferred to P05.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from c04_conditions import OPS, validate_entry_sequence, validate_obligation_bindings, validate_readiness_evidence
import c05_schema as ws1
import c05_semantics as sem

PLAN_V2_SCHEMA = 'openbot-c05-plan-v2'
BATCH_SCHEMA = 'openbot-c05-compilation-batch-v1'
DISPOSITIONS_V2 = frozenset(('prepare', 'monitor_only', 'suspend', 'reject'))
ENTRY_STYLES = frozenset(('limit', 'confirmation', 'breakout_acceptance', 'retest', 'staged', 'adaptive'))
ORDER_TYPES = frozenset(('limit', 'market', 'stop_limit', 'staged'))
SENSITIVITIES = frozenset(('high_positive', 'moderate_positive', 'inverse', 'low_idiosyncratic'))
MANAGEMENT_ACTIONS = frozenset(('HOLD', 'PARTIAL_EXIT', 'MOVE_PROTECTION', 'REDUCE', 'EXIT', 'REASSESS', 'TIME_STOP'))
EXECUTABLE_MANAGEMENT_ACTIONS = frozenset(('PARTIAL_EXIT', 'MOVE_PROTECTION', 'REDUCE', 'EXIT', 'TIME_STOP'))
STOP_POLICY_MODES = frozenset(('breakeven', 'breakeven_plus_fees', 'entry_mid'))
FALLBACK_OPEN_ACTIONS = frozenset(('hold_protective_stop', 'tighten_to_breakeven', 'reduce_position', 'exit_position'))
FALLBACK_PRE_ENTRY_ACTIONS = frozenset(('cancel_on_invalidation_or_expiry', 'hold_tier1_only', 'cancel_pre_entry'))
V2_EXTRA_CAPABILITIES = {
    'v4.flow_delta_fraction': {'kind': 'v4', 'params': '', 'unit': 'fraction', 'enabled': True},
    'v4.profile_poc': {'kind': 'v4', 'params': '', 'unit': 'price', 'enabled': True},
    'v4.profile_vah': {'kind': 'v4', 'params': '', 'unit': 'price', 'enabled': True},
    'v4.profile_val': {'kind': 'v4', 'params': '', 'unit': 'price', 'enabled': True},
    'v4.vwap_price': {'kind': 'v4', 'params': '', 'unit': 'price', 'enabled': True},
    'v4.quote_volume': {'kind': 'v4', 'params': '', 'unit': 'quote', 'enabled': True},
    'v4.lvn_proximity_bps': {'kind': 'v4', 'params': '', 'unit': 'bps', 'enabled': True},
    'v4.delta_displacement': {'kind': 'v4', 'params': '', 'unit': 'ratio', 'enabled': True},
    'v4.flow_breadth': {'kind': 'v4', 'params': '', 'unit': 'fraction', 'enabled': True},
    'v4.imbalance_net': {'kind': 'v4', 'params': '', 'unit': 'count', 'enabled': True},
    'v4.low_extreme_delta_fraction': {'kind': 'v4', 'params': '', 'unit': 'fraction', 'enabled': True},
    'v4.high_extreme_delta_fraction': {'kind': 'v4', 'params': '', 'unit': 'fraction', 'enabled': True},
    'snapshot.oi_usd': {'kind': 'snapshot', 'params': '', 'unit': 'quote', 'enabled': True},
    'snapshot.oi_change_pct': {'kind': 'snapshot_oi', 'params': '', 'unit': 'pct', 'enabled': True},
    'snapshot.funding_rate_bps': {'kind': 'snapshot', 'params': '', 'unit': 'bps', 'enabled': True},
    'l2.rt_slippage_bps': {'kind': 'l2', 'params': '', 'unit': 'bps', 'enabled': True},
    'plan.remaining_r_ratio': {'kind': 'plan', 'params': '', 'unit': 'ratio', 'enabled': True},
    'plan.distance_to_entry_bps': {'kind': 'plan', 'params': '', 'unit': 'bps', 'enabled': True},
}


V4_LANE_SUPPORTED_ALIASES = {
    'flow': frozenset(('5m', '15m', '30m', '1h', '4h', 'flow')),
    'profile': frozenset(('15m', '30m', '1h', '4h', 'profile')),
    'benchmark': frozenset(('1m', 'benchmark')),
    'daily': frozenset(('1d', 'daily')),
}
V4_WINDOW_MS_BY_LANE = {
    '1m': 60_000, '5m': 300_000, '15m': 900_000, '30m': 1_800_000,
    '1h': 3_600_000, '4h': 14_400_000, '1d': 86_400_000,
}
V4_STEP_MS_BY_LANE = {'benchmark': 60_000, 'flow': 300_000, 'profile': 900_000, 'daily': 86_400_000}
V4_VALID_LANES = frozenset(('1m', '5m', '15m', '30m', '1h', '4h', '1d', 'flow', 'profile', 'benchmark', 'daily'))
READINESS_DEPTH_CAPABILITIES = frozenset(('l2.rt_slippage_bps', 'snapshot.depth_impact_bps'))
MAX_READINESS_BOOK_AGE_MS = 15_000


def validate_v2_metric(m: Dict[str, Any], path: str) -> None:
    """Validate a metric against executable Architecture D runtime capabilities.

    Explicitly rejects retired specialist/Basis capabilities and unknown capabilities
    as `structurally_unsupported` with actionable repair guidance so no permanently
    unevaluable condition is silently accepted.
    """
    if not isinstance(m, dict):
        raise ws1.ContractError(path, 'invalid', 'metric must be dict')
    cap = m.get('capability')
    if cap in V2_EXTRA_CAPABILITIES:
        ws1.obj(m, 'id capability symbol lane params max_age_ms required', path)
        ws1.ident(m['id'], path)
        ws1.symbol(m['symbol'], path)
        spec = V2_EXTRA_CAPABILITIES[cap]
        if spec['kind'] == 'v4':
            lane = m['lane']
            if lane is not None and lane not in V4_VALID_LANES:
                raise ws1.ContractError(path + '.lane', 'invalid', f"unsupported V4 lane: {lane!r}")
            # Reject incompatible capability/lane pairs (e.g. profile metric on 5m flow-only lane).
            if lane is not None:
                is_profile_cap = ('profile' in cap or 'lvn' in cap or 'imbalance' in cap or 'extreme' in cap)
                is_bench_cap = (cap == 'v4.flow_breadth')
                if is_profile_cap and lane not in V4_LANE_SUPPORTED_ALIASES['profile']:
                    raise ws1.ContractError(
                        path + '.lane', 'structurally_unsupported',
                        f"{cap} requires profile-compatible lane ({sorted(V4_LANE_SUPPORTED_ALIASES['profile'])}), got {lane!r}",
                    )
                if is_bench_cap and lane not in ('1d', 'daily', '15m', '30m', '1h', '4h', 'flow', '5m'):
                    raise ws1.ContractError(path + '.lane', 'invalid', f"unsupported lane {lane!r} for {cap}")
            params = m['params']
            ws1.need(isinstance(params, dict), path + '.params', 'params must be dict')
            win = params.get('window_ms') if params.get('window_ms') is not None else params.get('aggregation_window_ms')
            if win is not None:
                if type(win) is not int or win <= 0:
                    raise ws1.ContractError(path + '.params.window_ms', 'invalid', 'window_ms must be positive integer ms')
                norm = 'profile' if ('profile' in cap or 'lvn' in cap or 'imbalance' in cap or 'extreme' in cap) else (
                    'benchmark' if lane in ('1m', 'benchmark') else ('daily' if lane in ('1d', 'daily') else 'flow')
                )
                step = V4_STEP_MS_BY_LANE[norm]
                if win < step or (win % step) != 0:
                    raise ws1.ContractError(
                        path + '.params.window_ms', 'invalid',
                        f"window_ms {win} must be a positive multiple of {norm} lane step {step} ms",
                    )
            obs_mode = params.get('observation_mode')
            if obs_mode is not None and obs_mode not in ('closed', 'developing', 'latest_eligible'):
                raise ws1.ContractError(
                    path + '.params.observation_mode', 'invalid',
                    "observation_mode must be 'closed', 'developing', or 'latest_eligible'",
                )
        elif spec['kind'] == 'snapshot_oi':
            # snapshot.oi_change_pct: optional period lane ('5m'|'15m'|'30m'|'1h'|'4h') + window_ms or length
            if m['lane'] is not None and m['lane'] not in ('5m', '15m', '30m', '1h', '4h', '1d'):
                raise ws1.ContractError(path + '.lane', 'invalid', f"unsupported OI history lane: {m['lane']!r}")
            params = m['params']
            ws1.need(isinstance(params, dict), path + '.params', 'params must be dict')
            if params.get('window_ms') is not None:
                ws1.integer(params['window_ms'], path + '.params.window_ms', 300_000, 7 * 86_400_000)
            if params.get('length') is not None:
                ws1.integer(params['length'], path + '.params.length', 1, 200)
        elif spec['kind'] == 'l2':
            ws1.need(m['lane'] is None, path + '.lane', 'l2 metric lane must be null')
            params = m['params']
            ws1.need(isinstance(params, dict), path + '.params', 'params must be dict')
            not_usd = params.get('notional_usd')
            if not_usd is None or isinstance(not_usd, bool) or not isinstance(not_usd, (int, float)) or float(not_usd) <= 0:
                raise ws1.ContractError(path + '.params.notional_usd', 'invalid', 'l2.rt_slippage_bps requires positive params.notional_usd')
            if params.get('depth_limit') is not None:
                ws1.integer(params['depth_limit'], path + '.params.depth_limit', 5, 1000)
        else:
            ws1.need(m['lane'] is None, path + '.lane', f"{spec['kind']} metric lane must be null")
        ws1.integer(m['max_age_ms'], path + '.max_age_ms', 1, 30 * 86400000)
        ws1.boolean(m['required'], path + '.required')
        ws1.need(isinstance(m['params'], dict), path + '.params', 'params must be dict')
        return
    if isinstance(cap, str) and cap in ws1.CATALOG:
        spec = ws1.CATALOG[cap]
        if spec.get('kind') == 'specialist':
            raise ws1.ContractError(
                path + '.capability',
                'structurally_unsupported',
                f"retired specialist capability {cap!r} is structurally unsupported in Architecture D runtime; "
                "replace with native bar.*/math.*/live.*/snapshot.* or v4.* capability",
            )
    elif isinstance(cap, str):
        raise ws1.ContractError(
            path + '.capability',
            'structurally_unsupported',
            f"unknown capability {cap!r} is structurally unsupported; use an executable live.*, bar.*, math.*, snapshot.*, v4.*, or plan.* capability",
        )
    ws1.validate_metric(m, path)


def classify_capability_status(
    m: Dict[str, Any],
    *,
    hub: Optional[Any] = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Classify an executable metric into the 4 explicit runtime readiness states (S2-01)."""
    try:
        validate_v2_metric(m, 'metric')
    except ws1.ContractError as exc:
        return {
            'status': 'structurally_unsupported',
            'capability': m.get('capability') if isinstance(m, dict) else None,
            'code': exc.item['code'],
            'reason': exc.item['message'],
            'repair_hint': 'Replace with a supported live.*, bar.*, math.*, snapshot.*, v4.*, or plan.* metric.',
        }
    cap = m['capability']
    sym = m['symbol']
    lane = m.get('lane') or '1m'
    if hub is None:
        return {'status': 'supported_requires_warmup_or_acquisition', 'capability': cap, 'symbol': sym, 'lane': lane}
    if cap.startswith('v4.') and getattr(hub, '_v4_outage', False):
        return {
            'status': 'temporarily_unavailable_or_degraded',
            'capability': cap, 'symbol': sym, 'lane': lane,
            'reason': 'collector_v4_outage_active',
        }
    try:
        import c05_runtime as _rt
        t = int(now_ms) if now_ms is not None else int(__import__('time').time() * 1000)
        val = _rt.V2MetricView(hub).metric(m, t)
        if val is not None:
            return {'status': 'supported_immediately_available', 'capability': cap, 'symbol': sym, 'lane': lane}
    except Exception:
        pass
    return {
        'status': 'supported_requires_warmup_or_acquisition',
        'capability': cap, 'symbol': sym, 'lane': lane,
        'reason': 'awaiting_selective_acquisition_or_historical_warmup',
    }
DEFAULT_CONFIG = {
    'batch_size_min': 2,
    'batch_size_max': 4,
    'min_notional_usd': 100.0,
    'max_notional_usd': 250_000.0,
    'assumed_maker_bps': 2.0,
    'assumed_taker_bps': 5.0,
    'execution_authorized': False,
}
_HANDLE32 = re.compile(r'^[a-f0-9]{32}$')


def _finite_pos(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not (val > 0) or val != val or val == float('inf'):
        raise ValueError(f'{name} must be positive finite number')
    return float(val)


def _finite_nonneg(val: Any, name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0 or val != val or val == float('inf'):
        raise ValueError(f'{name} must be nonnegative finite number')
    return float(val)


def _plan_key(bundle_id: str, opportunity_id: str, scenario_id: Optional[str]) -> str:
    raw = json.dumps({'b': bundle_id, 'o': opportunity_id, 's': scenario_id}, sort_keys=True, separators=(',', ':'))
    return 'c05p-' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]


def normalize_compiler_config(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out = dict(DEFAULT_CONFIG)
    if cfg:
        for k in ('batch_size_min', 'batch_size_max', 'min_notional_usd', 'max_notional_usd',
                  'assumed_maker_bps', 'assumed_taker_bps'):
            if k in cfg and cfg[k] is not None:
                out[k] = cfg[k]
    if cfg and 'execution_authorized' in cfg and cfg.get('execution_authorized') is not False:
        raise ValueError('hard lock violation: execution_authorized must be strictly false')
    out['execution_authorized'] = False
    bmin = int(out['batch_size_min'])
    bmax = int(out['batch_size_max'])
    if bmin < 1 or bmax < bmin:
        raise ValueError('invalid batch_size_min/batch_size_max')
    out['batch_size_min'], out['batch_size_max'] = bmin, bmax
    if _finite_pos(out['min_notional_usd'], 'min_notional_usd') > _finite_pos(out['max_notional_usd'], 'max_notional_usd'):
        raise ValueError('min_notional_usd cannot exceed max_notional_usd')
    _finite_nonneg(out['assumed_maker_bps'], 'assumed_maker_bps')
    _finite_nonneg(out['assumed_taker_bps'], 'assumed_taker_bps')
    return out


def plan_compilation_batches(
    handover: Dict[str, Any],
    *,
    config: Optional[Dict[str, Any]] = None,
    shared_regime_context: Optional[Dict[str, Any]] = None,
    surviving_plans_summary: Optional[List[Dict[str, Any]]] = None,
    portfolio_risk_capacity: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Group related C04 opportunities into configurable batches (default 2-4 per call).

    Groups by shared cluster_id/book first so correlated opportunities share
    BTC/ETH regime and portfolio context once per call while preserving
    individualized per-opportunity compilation.
    """
    if handover.get('schema') != 'openbot-c05-wp2-handover-v1':
        raise ValueError(f"unexpected handover schema: {handover.get('schema')!r}")
    if handover.get('execution_authorized') is not False:
        raise ValueError('hard lock violation: execution_authorized must be false')
    cfg = normalize_compiler_config(config)
    max_sz = cfg['batch_size_max']
    bundle_id = handover['bundle_id']

    # Group by primary cluster_id (or book/horizon fallback), deterministic ordering.
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for opp in handover.get('opportunities') or ():
        if not isinstance(opp, dict):
            continue
        clusters = opp.get('cluster_ids') or []
        hp = opp.get('horizon_profile') or {}
        if clusters:
            gkey = f'cluster:{clusters[0]}'
        elif hp.get('book'):
            gkey = f"book:{hp['book']}"
        else:
            gkey = f"horizon:{opp.get('horizon') or 'general'}"
        groups.setdefault(gkey, []).append(opp)

    batches: List[Dict[str, Any]] = []
    idx = 0
    for gkey in sorted(groups.keys()):
        items = sorted(groups[gkey], key=lambda o: (o.get('symbol') or '', o.get('opportunity_id') or ''))
        for i in range(0, len(items), max_sz):
            chunk = items[i:i + max_sz]
            idx += 1
            batches.append({
                'schema': BATCH_SCHEMA,
                'batch_id': f'{bundle_id}-b{idx:03d}',
                'bundle_id': bundle_id,
                'group_key': gkey,
                'opportunity_ids': [o.get('opportunity_id') for o in chunk],
                'opportunities': copy.deepcopy(chunk),
                'shared_context': {
                    'source_run_id': handover.get('source_run_id'),
                    'c04_run_id': handover.get('c04_run_id'),
                    'state_revision': handover.get('state_revision'),
                    'source_cutoff_ms': handover.get('source_cutoff_ms'),
                    'decision_ms': handover.get('decision_ms'),
                    'c04_published_ms': handover.get('published_ms'),
                    'live_output_dir': handover.get('live_output_dir'),
                    'live_handles': list(handover.get('live_handles') or ()),
                    'regime_context': copy.deepcopy(shared_regime_context or {}),
                    'research_regime_context': copy.deepcopy(handover.get('research_regime_context')),
                    'surviving_plans_summary': copy.deepcopy(surviving_plans_summary or []),
                    'portfolio_risk_capacity': copy.deepcopy(portfolio_risk_capacity),
                },
                'compiler_config': cfg,
                'execution_authorized': False,
            })
    return batches


def validate_plan_v2(
    plan: Dict[str, Any],
    *,
    bundle_id: str,
    decision_ms: int,
    config: Optional[Dict[str, Any]] = None,
    has_open_position: bool = False,
    now_ms: Optional[int] = None,
    direction: Optional[str] = None,
    confirmed_source_ids: Iterable[str] = (),
) -> Dict[str, Any]:
    """Validate an individualized Architecture D (`openbot-c05-plan-v2`) strategy plan.

    Enforces correctness invariants (no arbitrary executable code, hard
    execution_authorized=False, three independent clocks, notional bounds,
    explicit fallback, structured AST expressions, and semantic/economic
    self-consistency via `c05_semantics`) without imposing rigid R:R cutoffs,
    universal 8h expiry, uniform templates, or per-plan caps.
    """
    cfg = normalize_compiler_config(config)
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []

    def err(path: str, msg: str):
        errors.append({'path': path, 'message': msg})

    if not isinstance(plan, dict):
        return {'valid': False, 'errors': [{'path': 'plan', 'message': 'must be dict'}], 'execution_authorized': False}
    if plan.get('execution_authorized') is not False:
        err('execution_authorized', 'hard lock: must be strictly false')
    if plan.get('schema') != PLAN_V2_SCHEMA:
        err('schema', f'expected {PLAN_V2_SCHEMA}')
    disp = plan.get('disposition')
    if disp not in DISPOSITIONS_V2:
        err('disposition', f'must be one of {sorted(DISPOSITIONS_V2)}')
    if plan.get('bundle_id') != bundle_id:
        err('bundle_id', 'must match authoritative handover bundle_id')
    oid = plan.get('opportunity_id')
    sym = plan.get('symbol')
    if not isinstance(oid, str) or not oid.strip():
        err('opportunity_id', 'required nonempty string')
    if not isinstance(sym, str) or not ws1.SYMBOL.fullmatch(sym):
        err('symbol', 'canonical symbol required')
    if not isinstance(plan.get('rationale'), str) or not plan['rationale'].strip():
        err('rationale', 'nonempty rationale required')

    # Live evidence handles that C05 independently fetched (optional list of 32-hex handles).
    for i, h in enumerate(plan.get('live_evidence_handles') or ()):
        if not isinstance(h, str) or not _HANDLE32.fullmatch(h):
            err(f'live_evidence_handles.{i}', 'must be 32-hex handle')

    # Reject code-execution escape hatches outright.
    for forbidden_k in ('code', 'python_code', 'eval', 'exec', 'script', 'shell_cmd', 'sql'):
        if forbidden_k in plan:
            err(forbidden_k, 'arbitrary executable code is prohibited in V1/P04 plans')
    if 'entry_sequence' in plan or 'sequence' in plan:
        err('entry_sequence', 'ordered V2 confirmation must be inherited from the selected C04 scenario')

    # Non-prepare dispositions (monitor_only / suspend / reject) need rationale, not forced trade fields.
    if disp in ('suspend', 'reject'):
        return {
            'valid': not errors,
            'plan_id': _plan_key(bundle_id, oid or '', plan.get('scenario_id')),
            'disposition': disp,
            'errors': errors,
            'execution_authorized': False,
        }

    # --- Three independent clocks (NO universal 8h expiry!) ---
    eff_clock = max(int(decision_ms), int(now_ms)) if now_ms is not None else int(decision_ms)
    clocks = plan.get('clocks')
    if not isinstance(clocks, dict):
        err('clocks', 'required object with entry_expiry_ts, reassessment_deadline_ts, position_management_horizon_ts')
    else:
        for ck in ('entry_expiry_ts', 'reassessment_deadline_ts', 'position_management_horizon_ts'):
            cv = clocks.get(ck)
            if ck == 'entry_expiry_ts' and has_open_position:
                if type(cv) is not int or cv <= 0:
                    err(f'clocks.{ck}', 'must be positive integer ms')
            elif type(cv) is not int or cv <= eff_clock:
                err(f'clocks.{ck}', f'must be integer ms > current clock ({eff_clock})')
        # Independence invariant: position_management_horizon_ts is explicitly allowed
        # to exceed entry_expiry_ts (never blindly closing an active winner on entry expiry!).

    # --- Revisable market dependency profile ---
    dep = plan.get('market_dependency_profile')
    if not isinstance(dep, dict):
        err('market_dependency_profile', 'required object')
    else:
        if dep.get('btc_sensitivity') not in SENSITIVITIES:
            err('market_dependency_profile.btc_sensitivity', f'must be one of {sorted(SENSITIVITIES)}')
        if dep.get('eth_sensitivity') not in SENSITIVITIES:
            err('market_dependency_profile.eth_sensitivity', f'must be one of {sorted(SENSITIVITIES)}')
        if not isinstance(dep.get('regime_assumptions'), str) or not dep['regime_assumptions'].strip():
            err('market_dependency_profile.regime_assumptions', 'nonempty text required')
        if type(dep.get('dependency_revision', 1)) is not int or dep.get('dependency_revision', 1) < 1:
            err('market_dependency_profile.dependency_revision', 'positive integer required')

    # --- Strategy-specific worker autonomy, wake triggers & deterministic fallback ---
    auto = plan.get('worker_autonomy')
    if not isinstance(auto, dict) or not isinstance(auto.get('authorized_actions'), list):
        err('worker_autonomy', 'required object with authorized_actions list')
    wakes = plan.get('wake_triggers')
    if not isinstance(wakes, dict):
        err('wake_triggers', 'required object')
    else:
        if 'max_consultations_per_plan' in wakes:
            err('wake_triggers.max_consultations_per_plan', 'fixed per-plan consultation caps are prohibited; use adaptive_cooldown_ms')
        cd = wakes.get('adaptive_cooldown_ms')
        if cd is not None and (type(cd) is not int or cd < 0):
            err('wake_triggers.adaptive_cooldown_ms', 'nonnegative integer ms required')
        mcb = wakes.get('material_change_bps')
        if mcb is not None:
            try:
                _finite_nonneg(mcb, 'wake_triggers.material_change_bps')
            except ValueError as exc:
                err('wake_triggers.material_change_bps', str(exc))
    fb = plan.get('fallback_behavior')
    if not isinstance(fb, dict):
        err('fallback_behavior', 'required deterministic fallback object')
    else:
        if fb.get('open_position_protective_action') not in FALLBACK_OPEN_ACTIONS:
            err('fallback_behavior.open_position_protective_action', f'must be one of {sorted(FALLBACK_OPEN_ACTIONS)}')
        if fb.get('open_position_protective_action') == 'reduce_position':
            rf = fb.get('reduce_fraction', 0.5)
            if isinstance(rf, bool) or not isinstance(rf, (int, float)) or not (0 < rf <= 1):
                err('fallback_behavior.reduce_fraction', 'reduce_position requires reduce_fraction in (0, 1]')
        if fb.get('pre_entry_action') is not None and fb.get('pre_entry_action') not in FALLBACK_PRE_ENTRY_ACTIONS:
            err('fallback_behavior.pre_entry_action', f'must be one of {sorted(FALLBACK_PRE_ENTRY_ACTIONS)}')
        if not isinstance(fb.get('pre_entry_rule'), str) or not fb['pre_entry_rule'].strip():
            err('fallback_behavior.pre_entry_rule', 'nonempty deterministic rule text required')

    # --- Structured metrics & expressions (reuse c05_schema AST validator + V4 extensions!) ---
    metrics_map: Dict[str, Any] = {}
    for i, m in enumerate(plan.get('metrics') or ()):
        try:
            validate_v2_metric(m, f'metrics.{i}')
            if m['id'] in metrics_map:
                err(f'metrics.{i}.id', 'metric IDs must be unique')
            metrics_map[m['id']] = m
        except ws1.ContractError as exc:
            err(exc.item['path'], exc.item['message'])
    count = [0]
    for expr_field in ('confirmation_expr', 'invalidation_expr'):
        expr = plan.get(expr_field)
        if expr is not None:
            try:
                ws1.expression(expr, metrics_map, expr_field, count)
            except ws1.ContractError as exc:
                err(exc.item['path'], exc.item['message'])
    source = plan.get('strategy_source')
    if source is not None:
        if not isinstance(source, dict) or source.get('schema') != 'openbot-c05-strategy-source-v1':
            err('strategy_source', 'invalid inherited strategy source')
        else:
            if disp == 'prepare' and source.get('requires_scenario_selection'):
                err('scenario_id', 'multi-scenario watch needs a new compilation with an explicit source scenario')
            if plan.get('symbol') != source.get('symbol'):
                err('symbol', 'cannot substitute a different C04 source instrument')
            if disp == 'prepare' and source.get('direction') in ('long', 'short') and plan.get('direction') != source['direction']:
                err('direction', 'preserve the direction of the selected C04 source scenario')
            if source.get('scenario_id') is not None and plan.get('scenario_id') not in (None, source['scenario_id']):
                err('scenario_id', 'cannot substitute a different C04 source scenario')
            if source.get('entry_sequence') is not None:
                cutoff = source.get('source_cutoff_ms')
                start = source.get('sequence_start_ms')
                if type(cutoff) is not int or type(start) is not int or not 0 <= cutoff <= start <= decision_ms:
                    err('strategy_source', 'entry sequence requires an authoritative cutoff and publication clock no later than compilation')
                try:
                    validate_entry_sequence(source['entry_sequence'], sym)
                except ValueError as exc:
                    err('strategy_source.entry_sequence', str(exc))
            closed = source.get('closed_invalidation')
            if closed is not None and (not isinstance(closed, dict) or set(closed) != {'symbol', 'lane', 'level', 'direction'}):
                err('strategy_source.closed_invalidation', 'invalid inherited closed-bar boundary')
            else:
                errors.extend(_source_condition_errors(plan, metrics_map, source, confirmed_source_ids=confirmed_source_ids,
                                                       has_open_position=has_open_position))
                if not errors:
                    warnings.extend(readiness_diagnostics(plan))
    if isinstance(wakes, dict) and wakes.get('trigger_expr') is not None:
        try:
            ws1.expression(wakes['trigger_expr'], metrics_map, 'wake_triggers.trigger_expr', count)
        except ws1.ContractError as exc:
            err(exc.item['path'], exc.item['message'])

    if disp == 'monitor_only':
        has_wake_expr = isinstance(wakes, dict) and wakes.get('trigger_expr') is not None
        has_reassess = isinstance(clocks, dict) and clocks.get('reassessment_deadline_ts') is not None
        if not (has_wake_expr or has_reassess):
            warnings.append({
                'path': 'wake_triggers.trigger_expr',
                'message': 'monitor_only plan has neither wake_triggers.trigger_expr nor clocks.reassessment_deadline_ts; autonomous promotion wake may not trigger',
            })
        return {
            'valid': not errors,
            'plan_id': _plan_key(bundle_id, oid or '', plan.get('scenario_id')),
            'disposition': disp,
            'errors': errors,
            'warnings': warnings,
            'execution_authorized': False,
        }

    # --- Full `prepare` plan checks ---
    if not isinstance(plan.get('hypothesis'), str) or not plan['hypothesis'].strip():
        err('hypothesis', 'nonempty hypothesis required')
    ep = plan.get('entry_policy')
    if not isinstance(ep, dict):
        err('entry_policy', 'required object for prepare disposition')
    else:
        if ep.get('style') not in ENTRY_STYLES:
            err('entry_policy.style', f'must be one of {sorted(ENTRY_STYLES)}')
        if ep.get('confirmation_mode') not in (None, 'mandatory', 'advisory'):
            err('entry_policy.confirmation_mode', 'expected mandatory or advisory')
        if 'sequence' in ep or 'entry_sequence' in ep:
            err('entry_policy.entry_sequence', 'ordered V2 confirmation must be inherited from the selected C04 scenario')
        try:
            rlo = _finite_pos(ep.get('region_low'), 'entry_policy.region_low')
            rhi = _finite_pos(ep.get('region_high'), 'entry_policy.region_high')
            if rlo > rhi:
                err('entry_policy.region_low', 'region_low must be <= region_high')
        except ValueError as exc:
            err('entry_policy', str(exc))
        et = ep.get('elastic_tolerance')
        if et is not None:
            if not isinstance(et, dict) or not et.get('rationale'):
                err('entry_policy.elastic_tolerance', 'must include justification rationale')
            else:
                if et.get('bps') is not None:
                    try:
                        _finite_nonneg(et.get('bps'), 'entry_policy.elastic_tolerance.bps')
                    except ValueError as exc:
                        err('entry_policy.elastic_tolerance.bps', str(exc))
                if et.get('ticks') is not None:
                    try:
                        _finite_nonneg(et.get('ticks'), 'entry_policy.elastic_tolerance.ticks')
                    except ValueError as exc:
                        err('entry_policy.elastic_tolerance.ticks', str(exc))
                if et.get('volatility_fraction') is not None:
                    try:
                        _finite_nonneg(et.get('volatility_fraction'), 'entry_policy.elastic_tolerance.volatility_fraction')
                    except ValueError as exc:
                        err('entry_policy.elastic_tolerance.volatility_fraction', str(exc))
        if ep.get('intended_entry_price') is not None:
            try:
                _finite_pos(ep['intended_entry_price'], 'entry_policy.intended_entry_price')
            except ValueError as exc:
                err('entry_policy.intended_entry_price', str(exc))
        if 'allow_elastic_repricing' in ep and type(ep['allow_elastic_repricing']) is not bool:
            err('entry_policy.allow_elastic_repricing', 'must be strict boolean')
        if ep.get('limit_price') is not None:
            try:
                lp = _finite_pos(ep['limit_price'], 'entry_policy.limit_price')
                if isinstance(ep.get('region_low'), (int, float)) and isinstance(ep.get('region_high'), (int, float)):
                    ebps = float((et or {}).get('bps') or 0.0) if ep.get('allow_elastic_repricing') is True else 0.0
                    blo = float(ep['region_low']) * (1.0 - ebps / 10_000.0)
                    bhi = float(ep['region_high']) * (1.0 + ebps / 10_000.0)
                    if not (blo - 1e-9 <= lp <= bhi + 1e-9):
                        err('entry_policy.limit_price', 'limit_price outside authorized entry bounds')
            except ValueError as exc:
                err('entry_policy.limit_price', str(exc))
        if ep.get('stop_trigger_price') is not None:
            try:
                _finite_pos(ep['stop_trigger_price'], 'entry_policy.stop_trigger_price')
            except ValueError as exc:
                err('entry_policy.stop_trigger_price', str(exc))
        mmc = ep.get('missed_move_cancel')
        if not isinstance(mmc, dict) or not (mmc.get('max_chase_level') is not None or mmc.get('min_remaining_r_ratio') is not None):
            err('entry_policy.missed_move_cancel', 'explicit missed_move_cancel guard (max_chase_level or min_remaining_r_ratio) required')
        elif isinstance(mmc, dict):
            if mmc.get('destination_level') is not None:
                try:
                    _finite_pos(mmc['destination_level'], 'entry_policy.missed_move_cancel.destination_level')
                except ValueError as exc:
                    err('entry_policy.missed_move_cancel.destination_level', str(exc))
            if mmc.get('destination_ref') is not None and not isinstance(mmc['destination_ref'], str):
                err('entry_policy.missed_move_cancel.destination_ref', 'must be string reference (primary_destination | final_target | first_target | target:N)')
            if mmc.get('reference_price') is not None and str(mmc['reference_price']).lower() not in ('auto', 'resting_entry', 'resting', 'current_price'):
                err('entry_policy.missed_move_cancel.reference_price', "must be one of ['auto', 'current_price', 'resting', 'resting_entry']")
        if not isinstance(ep.get('remaining_opportunity_eval'), str) or not ep['remaining_opportunity_eval'].strip():
            err('entry_policy.remaining_opportunity_eval', 'explicit remaining-opportunity evaluation required')

    sz = plan.get('sizing_and_costs')
    if not isinstance(sz, dict):
        err('sizing_and_costs', 'required object for prepare disposition')
    else:
        try:
            notional = _finite_pos(sz.get('reference_notional_usd'), 'reference_notional_usd')
            if not (cfg['min_notional_usd'] <= notional <= cfg['max_notional_usd']):
                err('sizing_and_costs.reference_notional_usd',
                    f"outside configured bounds [{cfg['min_notional_usd']}, {cfg['max_notional_usd']}]")
        except ValueError as exc:
            err('sizing_and_costs.reference_notional_usd', str(exc))
        try:
            _finite_pos(sz.get('max_dollar_risk_usd'), 'max_dollar_risk_usd')
        except ValueError as exc:
            err('sizing_and_costs.max_dollar_risk_usd', str(exc))
        if sz.get('order_type') not in ORDER_TYPES:
            err('sizing_and_costs.order_type', f'must be one of {sorted(ORDER_TYPES)}')
        elif sz.get('order_type') == 'stop_limit' and isinstance(ep, dict):
            if ep.get('stop_trigger_price') is None:
                err('entry_policy.stop_trigger_price', 'stop_limit order_type requires positive entry_policy.stop_trigger_price')
        if sz.get('fee_source') != 'assumed_config':
            err('sizing_and_costs.fee_source', 'must be "assumed_config"')
        if sz.get('verified_account_fees') is not None:
            err('sizing_and_costs.verified_account_fees', 'must remain null until real account fees are verified')
        if sz.get('assumed_slippage_bps') is not None:
            try:
                _finite_nonneg(sz['assumed_slippage_bps'], 'sizing_and_costs.assumed_slippage_bps')
            except ValueError as exc:
                err('sizing_and_costs.assumed_slippage_bps', str(exc))
        if sz.get('expected_funding_bps') is not None:
            ef = sz['expected_funding_bps']
            if isinstance(ef, bool) or not isinstance(ef, (int, float)) or ef != ef or abs(ef) == float('inf'):
                err('sizing_and_costs.expected_funding_bps', 'must be finite number (positive = paid cost, negative = earned carry)')

    # Optional explicit stops_and_targets for deterministic remaining-R & shadow stop math.
    sat = plan.get('stops_and_targets')
    if sat is not None:
        if not isinstance(sat, dict):
            err('stops_and_targets', 'must be object')
        else:
            for lk in ('invalidation_level', 'stop_level', 'primary_destination'):
                if sat.get(lk) is not None:
                    try:
                        _finite_pos(sat[lk], f'stops_and_targets.{lk}')
                    except ValueError as exc:
                        err(f'stops_and_targets.{lk}', str(exc))
            if sat.get('target_levels') is not None:
                if not isinstance(sat['target_levels'], list) or not sat['target_levels']:
                    err('stops_and_targets.target_levels', 'must be non-empty list of positive prices')
                else:
                    for ti, tv in enumerate(sat['target_levels']):
                        try:
                            _finite_pos(tv, f'stops_and_targets.target_levels.{ti}')
                        except ValueError as exc:
                            err(f'stops_and_targets.target_levels.{ti}', str(exc))

    mgmt = plan.get('management_rules')
    if not isinstance(mgmt, list) or not mgmt:
        err('management_rules', 'nonempty list of individualized management rules required (REVIEW-only retired)')
    else:
        for i, mr in enumerate(mgmt):
            if not isinstance(mr, dict) or mr.get('action') not in MANAGEMENT_ACTIONS:
                err(f'management_rules.{i}', f'action must be one of {sorted(MANAGEMENT_ACTIONS)}')
            else:
                if not isinstance(mr.get('id'), str) or not mr['id'].strip():
                    err(f'management_rules.{i}.id', 'nonempty rule id required')
                has_when = mr.get('when') is not None
                has_trig = isinstance(mr.get('trigger'), str) and bool(mr['trigger'].strip())
                if mr['action'] in EXECUTABLE_MANAGEMENT_ACTIONS:
                    if not has_when:
                        err(f'management_rules.{i}.when',
                            f"executable action {mr['action']} requires structured Kleene 3-valued `when` AST expression (free-text `trigger` cannot be executed by worker)")
                elif not (has_when or has_trig):
                    err(f'management_rules.{i}', 'requires executable `when` AST expression or `trigger` specification')
                if has_when:
                    try:
                        ws1.expression(mr['when'], metrics_map, f'management_rules.{i}.when', count)
                    except ws1.ContractError as exc:
                        err(exc.item['path'], exc.item['message'])
                if mr['action'] in ('PARTIAL_EXIT', 'REDUCE'):
                    fr = mr.get('fraction')
                    if isinstance(fr, bool) or not isinstance(fr, (int, float)) or not (0 < fr <= 1):
                        err(f'management_rules.{i}.fraction', 'PARTIAL_EXIT/REDUCE requires fraction in (0, 1]')
                if mr['action'] == 'MOVE_PROTECTION':
                    has_stop_lv = mr.get('new_stop_level') is not None
                    sp = mr.get('stop_policy')
                    has_policy = isinstance(sp, dict) and sp.get('mode') in STOP_POLICY_MODES
                    has_target_mode = isinstance(mr.get('target'), str) and mr['target'] in STOP_POLICY_MODES
                    if not (has_stop_lv or has_policy or has_target_mode):
                        err(f'management_rules.{i}',
                            f'MOVE_PROTECTION requires positive new_stop_level or stop_policy.mode in {sorted(STOP_POLICY_MODES)}')
                    if has_stop_lv:
                        try:
                            _finite_pos(mr['new_stop_level'], f'management_rules.{i}.new_stop_level')
                        except ValueError as exc:
                            err(f'management_rules.{i}.new_stop_level', str(exc))
                    if sp is not None and not has_policy:
                        err(f'management_rules.{i}.stop_policy', f'stop_policy.mode must be one of {sorted(STOP_POLICY_MODES)}')
                    if has_policy and sp.get('offset_bps') is not None:
                        try:
                            _finite_nonneg(sp['offset_bps'], f'management_rules.{i}.stop_policy.offset_bps')
                        except ValueError as exc:
                            err(f'management_rules.{i}.stop_policy.offset_bps', str(exc))

    # --- Semantic & economic self-consistency (D-03 / RC5-F05 / RC5 §13) ---
    # Only run when basic shapes passed (no TypeError surprises) and never reject
    # a valid conditional pullback solely because its entry is not currently at market.
    if isinstance(ep, dict) and isinstance(sz, dict) and (sat is None or isinstance(sat, dict)):
        eff_dir = direction if direction is not None else plan.get('direction')
        for issue in sem.check_plan_consistency(plan, direction=eff_dir):
            msg = f"[{issue['code']}] {issue['message']}" + (f" -> {issue['repair_hint']}" if issue.get('repair_hint') else '')
            if issue['severity'] == 'error':
                if not any(e['path'] == issue['path'] and issue['code'] in e['message'] for e in errors):
                    err(issue['path'], msg)
            else:
                warnings.append({'path': issue['path'], 'message': msg})

    return {
        'valid': not errors,
        'plan_id': _plan_key(bundle_id, oid or '', plan.get('scenario_id')),
        'disposition': disp,
        'errors': errors,
        'warnings': warnings,
        'execution_authorized': False,
    }


def render_capability_reference_card() -> str:
    """Compact authoritative C05 compiler/runtime capability & translation card (WP4 4.11 / WP6 6.01 / RC6-V04/V05)."""
    return (
        "EXECUTABLE CAPABILITY & TRANSLATION REFERENCE (openbot-c05-plan-v2):\n"
        "- Live quotes (`lane: null`): `live.last`, `live.bid`, `live.ask`, `live.mark`, `live.index`, `live.spread_bps`.\n"
        "- Closed bars (`lane: '1m'|'5m'|'15m'|'1h'|'4h'|'1d'`): `bar.open`, `bar.high`, `bar.low`, `bar.close`, `bar.base_volume`, `bar.quote_volume`, `bar.trade_count`, `bar.taker_buy_share` (`params.basis`), `bar.taker_delta` (`params.basis`).\n"
        "- Bar math (`lane` required, `params.length`): `math.atr`, `math.vwap` (`anchor`: `'daily_utc'|'weekly_utc'|'rolling'`), `math.range_atr_ratio`, `math.signed_efficiency`, `math.quote_volume_ratio`, `math.bar_vp_poc`, `math.bar_vp_vah`, `math.bar_vp_val`, `math.oi_change_fraction` (`lane >= '5m'`).\n"
        "- Collector V4 local WAL (0 MB network; specify explicit `lane` & `params.window_ms` multiple of lane step):\n"
        "  * Flow (`5m` step, lanes `'5m'|'15m'|'30m'|'1h'|'4h'|'flow'`): `v4.flow_delta_fraction`, `v4.quote_volume`, `v4.delta_displacement`, `v4.flow_breadth`.\n"
        "  * Price-level Profile (`15m` step, lanes `'15m'|'30m'|'1h'|'4h'|'profile'`): `v4.profile_poc`, `v4.profile_vah`, `v4.profile_val`, `v4.vwap_price`, `v4.lvn_proximity_bps`, `v4.imbalance_net`, `v4.low_extreme_delta_fraction`, `v4.high_extreme_delta_fraction`.\n"
        "- Positioning & L2 (acquired selectively ONLY when declared):\n"
        "  * `snapshot.oi_usd` (`lane: null`), `snapshot.oi_quantity` (`lane: null`), `snapshot.oi_change_pct` (`lane: '5m'|'15m'|'1h'`, `params: {window_ms}` or `{length}`).\n"
        "  * `snapshot.funding_rate_bps` (`lane: null`), `snapshot.funding_rate` (`lane: null`), `snapshot.funding_next_ms` (`lane: null`).\n"
        "  * `l2.rt_slippage_bps` (`lane: null`, `params: {notional_usd}`), `snapshot.depth_impact_bps` (`lane: null`, `params: {side, notional_quote, depth_limit}`).\n"
        "- Plan state (`lane: null`): `plan.remaining_r_ratio`, `plan.distance_to_entry_bps`.\n"
        "- Expression AST nodes (Kleene 3-valued; canonical decimal strings without trailing `.0`): `all`, `any`, `not`, `cmp` (`gt|gte|lt|lte|eq`), `between`, `cross` (closed lane), `consecutive_bars` (`metric`, `op`, `value`, `count` in 2..16; supported on closed `bar.*`, closed-bar `math.*`, and windowed `v4.*`; rejected on `live.*`/`snapshot.*`/`l2.*`/`plan.*`/`math.oi_change_fraction`), `after` (`at_ms`).\n"
        "- `between` example: {\"kind\":\"between\",\"metric\":\"price\",\"low\":\"98\",\"high\":\"102\",\"inclusive_low\":true,\"inclusive_high\":true}. The metric ID must be declared.\n"
        "- `entry_policy.style`: `limit`, `confirmation`, `breakout_acceptance`, `retest`, `staged`, or `adaptive`. Order types are separate.\n"
        "- Semantic Fidelity Rules (no mandatory indicators; preserve professional discretion):\n"
        "  1. Preserve each authored typed invalidation alternative, instrument, source, timeframe, age, strictness, and level. For a closed bar use `bar.close`. Keep optional catastrophic wick protection separate.\n"
        "  2. Separate Entry Band vs Confirmation: `entry_policy.region_low/high` + `limit_price` govern price eligibility; NEVER duplicate `[region_low, region_high]` inside `confirmation_expr`.\n"
        "  3. Explicit windows & requirement: thesis-defining `v4.*`/`snapshot.*`/`l2.*` gates should specify `params.window_ms` and `required: true` (or declare `confirmation_mode: 'advisory'`).\n"
        "  4. Elastic repricing economics: enable `allow_elastic_repricing: true` only if repricing within `elastic_tolerance` remains above `min_remaining_r_ratio`.\n"
        "  5. Individualized clocks & priority: tailor `entry_expiry_ts`, `reassessment_deadline_ts`, and `position_management_horizon_ts` per thesis; assign distinct integer `priority_rank` (1 = highest) to competing `prepare` plans.\n"
        "  6. Adaptive authority: author `worker_autonomy` (`contradiction_reassess_ms`, `wake_on_reprice_defer: false`) and `fallback_behavior` cleanly.\n"
        "  7. Use exact source `opportunity_id` and `scenario_id`. Preserve mandatory C04 readiness, including closed-bar guards. A filled price band or inverse invalidation is not confirmation. Where an essential professional or event condition has no executable equivalent, select `monitor_only` and state what must be checked. The host inherits `strategy_source` and any ordered `entry_sequence`; do not echo or edit them. The host also binds source-declared readiness metrics and checks C04 obligation classifications. A missing declaration remains unresolved; never guess it from prose."
    )


def compact_compilation_opportunity(opp: Dict[str, Any]) -> Dict[str, Any]:
    """Selective evidence compaction for C05 compilation packets (WP6 6.02): keeps 100% of decision-critical structure while trimming verbose prose."""
    if not isinstance(opp, dict):
        return opp
    out = copy.deepcopy(opp)
    for prose_k, cap_len in (('thesis', 600), ('development', 500), ('comparison', 400), ('timing', 300), ('negative_knowledge', 350)):
        if isinstance(out.get(prose_k), str) and len(out[prose_k]) > cap_len:
            out[prose_k] = out[prose_k][:cap_len - 3] + '...'
    # Drop bulky raw visual base64/chart pixel blobs if any slipped into metadata; keep handles/summaries
    if isinstance(out.get('visual_records'), list):
        compact_vr = []
        for vr in out['visual_records']:
            if isinstance(vr, dict):
                compact_vr.append({k: v for k, v in vr.items() if k not in ('image_base64', 'raw_pixels', 'raw_bars')})
        out['visual_records'] = compact_vr
    return out


def _expr_uses_capability_prefix(expr: Any, metrics_map: Dict[str, Dict[str, Any]], prefixes: Tuple[str, ...]) -> bool:
    for mid in ws1.expr_refs(expr):
        m = metrics_map.get(mid)
        if isinstance(m, dict) and str(m.get('capability') or '').startswith(prefixes):
            return True
    return False


def _selected_scenario(plan, opportunity):
    scenarios = opportunity.get('scenarios') or []
    sid = plan.get('scenario_id')
    if sid is not None:
        return next((item for item in scenarios if isinstance(item, dict) and item.get('scenario_id') == sid), None)
    return scenarios[0] if len(scenarios) == 1 and isinstance(scenarios[0], dict) else None


def _source_invalidation(opportunity, scenario):
    source = (scenario or {}).get('invalidation') or {}
    if source.get('observation_type') != 'closed_bar':
        return None
    return {
        'symbol': opportunity.get('symbol'), 'lane': source.get('lane'), 'level': source.get('level'),
        'direction': (scenario or {}).get('direction') or opportunity.get('direction'),
    }


def _condition_signature(node, metrics=None, *, allow_stronger=False):
    """Compare C04 typed conditions to C05 predicates, independent of metric IDs."""
    if not isinstance(node, dict):
        return None
    kind = node.get('kind')
    if metrics is not None and kind == 'between':
        lo = _condition_signature({'kind': 'cmp', 'metric': node.get('metric'), 'value': node.get('low'),
                                   'op': 'gte' if node.get('inclusive_low') is True else 'gt'}, metrics)
        hi = _condition_signature({'kind': 'cmp', 'metric': node.get('metric'), 'value': node.get('high'),
                                   'op': 'lte' if node.get('inclusive_high') is True else 'lt'}, metrics)
        return ('all', frozenset((lo, hi))) if lo is not None and hi is not None else None
    if kind in ('all', 'any'):
        children = [_condition_signature(child, metrics, allow_stronger=allow_stronger)
                    for child in node.get('conditions' if metrics is None else 'children') or ()]
        if allow_stronger and kind == 'all':
            # Extra conjuncts can further restrict a source-qualified path.
            children = [child for child in children if child is not None]
        if not children or None in children:
            return None
        members = frozenset(member for child in children for member in (child[1] if child[0] == kind else (child,)))
        return next(iter(members)) if len(members) == 1 else (kind, members)
    params_raw = {}
    if metrics is None and kind == 'price':
        # C04 live_snapshot is not bound to a specific C05 quote basis.
        capability = 'bar.close' if node.get('observation_type') == 'closed_bar' else None
        symbol, lane, age, level = (node.get(k) for k in ('symbol', 'lane', 'max_age_ms', 'level'))
    elif metrics is None and kind in ('cmp', 'metric'):
        m_spec = node.get('metric') if isinstance(node.get('metric'), dict) else node
        capability = m_spec.get('capability')
        symbol = m_spec.get('symbol')
        lane = m_spec.get('lane')
        age = m_spec.get('max_age_ms') if m_spec.get('max_age_ms') is not None else node.get('max_age_ms')
        level = node.get('value') if node.get('value') is not None else node.get('level')
        if isinstance(m_spec.get('params'), dict):
            params_raw = m_spec['params']
    elif metrics is not None and kind == 'cmp':
        metric_id = node.get('metric')
        m = metrics.get(metric_id, {}) if isinstance(metric_id, str) else {}
        if m.get('required') is not True:
            return None
        capability, symbol, lane, age = (m.get(k) for k in ('capability', 'symbol', 'lane', 'max_age_ms'))
        level = node.get('value')
        if isinstance(m.get('params'), dict):
            params_raw = m['params']
    else:
        return None
    op = node.get('op')
    numeric_caps = {
        'bar.close', 'v4.flow_delta_fraction', 'l2.rt_slippage_bps', 'l2.spread_bps',
        'live.spread_bps', 'snapshot.oi_change_pct', 'snapshot.funding_rate',
        'bar.volume_ratio', 'bar.range_ratio',
    }
    if (capability not in numeric_caps or not isinstance(symbol, str)
            or (lane is not None and not isinstance(lane, str)) or type(age) is not int or age <= 0
            or op not in ('gt', 'gte', 'lt', 'lte', 'eq')):
        return None
    try:
        val = Decimal(str(level))
    except (InvalidOperation, ValueError):
        return None
    if not val.is_finite():
        return None
    sig_kind = 'price' if capability == 'bar.close' else 'numeric'

    def _norm_param_val(v):
        if isinstance(v, bool):
            return str(v).lower()
        if isinstance(v, (int, float)):
            try:
                return format(Decimal(str(v)).normalize(), 'f')
            except (InvalidOperation, ValueError):
                return str(v)
        return str(v)

    params_sig = (
        tuple(sorted((str(k), _norm_param_val(v)) for k, v in params_raw.items()))
        if params_raw
        else ()
    )
    return (sig_kind, capability, symbol, lane, age, op, val, params_sig)


def _signature_includes_closed_boundary(signature, closed):
    if signature[0] in ('all', 'any'):
        return any(_signature_includes_closed_boundary(child, closed) for child in signature[1])
    _, cap, symbol, lane, _, op, level, *_ = signature
    expected_ops = ('gt', 'gte') if closed.get('direction') == 'short' else ('lt', 'lte')
    return (cap == 'bar.close' and symbol == closed.get('symbol') and lane == closed.get('lane')
            and op in expected_ops and (closed.get('level') is None or level == Decimal(str(closed['level']))))


def readiness_requirements(plan):
    """Use only declarations issued in the authoritative selected C04 source."""
    source = plan.get('strategy_source') or {}

    def declared(node):
        if not isinstance(node, dict):
            return
        if node.get('kind') == 'qualitative' and isinstance(node.get('id'), str):
            yield node['id'], node.get('evidence')
        for child in node.get('conditions') or ():
            yield from declared(child)

    out = {}
    for condition, evidence in declared((source.get('typed_conditions') or {}).get('readiness')):
        if condition in out:
            raise ValueError(f'duplicate authored readiness condition: {condition}')
        out[condition] = evidence
    return out


def readiness_qualitative_ids(plan):
    return frozenset(readiness_requirements(plan))


def readiness_evidence_leaves(node):
    if node is None:
        return
    if node['kind'] in ('all', 'any'):
        for child in node['conditions']:
            yield from readiness_evidence_leaves(child)
    else:
        yield node


def readiness_metric_unit(metric):
    capability = metric['capability']
    return (V2_EXTRA_CAPABILITIES.get(capability) or ws1.CATALOG[capability])['unit']


def readiness_metric_specifications(plan):
    source = plan.get('strategy_source') or {}
    specifications = {}
    for condition, tree in readiness_requirements(plan).items():
        if tree is None:
            continue
        if validate_readiness_evidence(tree) > 16:
            raise ValueError(f'{condition}: exceeds readiness evidence limits')
        for leaf in readiness_evidence_leaves(tree):
            if leaf['kind'] == 'entry_sequence':
                if source.get('entry_sequence') is None:
                    raise ValueError(f'{condition}: requires an authored ordered entry sequence')
                continue
            metric = leaf['metric']
            path = f'readiness.{condition}.{metric.get("id")}'
            if not isinstance(metric.get('capability'), str) or not isinstance(metric.get('id'), str):
                raise ValueError(f'{path}: metric requires a named executable capability')
            validate_v2_metric(metric, path)
            capability = metric['capability']
            if capability.startswith('plan.') or not metric['required'] or leaf['unit'] != readiness_metric_unit(metric):
                raise ValueError(f'{path}: expected a required observation in {readiness_metric_unit(metric)} units')
            if metric['symbol'] not in {source.get('symbol'), 'BTCUSDT', 'ETHUSDT'}:
                raise ValueError(f'{path}: symbol is outside the selected instrument and benchmark scope')
            params = metric['params']
            if capability.startswith('v4.'):
                if (type(params.get('window_ms')) is not int or metric['lane'] is None
                        or params.get('observation_mode', 'closed') != 'closed'
                        or set(params) - {'window_ms', 'observation_mode'}):
                    raise ValueError(f'{path}: needs one explicit closed V4 lane and window_ms')
                lane = metric['lane']
                if capability in ('v4.flow_delta_fraction', 'v4.delta_displacement'):
                    if lane not in V4_LANE_SUPPORTED_ALIASES['flow']:
                        raise ValueError(f'{path}: flow readiness requires a flow-compatible lane')
                timeframe = V4_WINDOW_MS_BY_LANE.get(lane)
                if timeframe is not None and params['window_ms'] != timeframe:
                    raise ValueError(f'{path}: V4 window_ms must match the declared timeframe')
            if capability == 'snapshot.oi_change_pct':
                if (metric['lane'] not in ('5m', '15m', '30m', '1h', '4h')
                        or set(params) not in ({'window_ms'}, {'length'})):
                    raise ValueError(f'{path}: needs one explicit OI period and lookback')
            if capability in READINESS_DEPTH_CAPABILITIES:
                if metric['symbol'] != source.get('symbol'):
                    raise ValueError(f'{path}: book must belong to the selected instrument')
                if leaf.get('op') not in ('lt', 'lte') or leaf['value'] < 0:
                    raise ValueError(f'{path}: book cost requires an authored nonnegative upper bound in bps')
                if metric['max_age_ms'] > MAX_READINESS_BOOK_AGE_MS:
                    raise ValueError(f'{path}: book age exceeds the existing {MAX_READINESS_BOOK_AGE_MS}ms fill age')
                if capability == 'l2.rt_slippage_bps':
                    if not set(params) <= {'notional_usd', 'depth_limit'} or not sem._num(params.get('notional_usd')):
                        raise ValueError(f'{path}: round-trip cost needs an exact intended order size')
                elif params['side'] != {'long': 'buy', 'short': 'sell'}.get(source.get('direction')):
                    raise ValueError(f'{path}: book side contradicts the selected scenario direction')
            elif leaf.get('recheck'):
                raise ValueError(f'{path}: recheck is reserved for deterministic native book comparisons')
            if metric['id'] in specifications and specifications[metric['id']] != metric:
                raise ValueError(f'{path}: conflicting definitions share a readiness metric ID')
            specifications[metric['id']] = metric
    if len(specifications) > 64:
        raise ValueError('at most 64 readiness metrics are permitted per plan')
    return specifications


def readiness_obligations_unresolved(plan):
    source = plan.get('strategy_source') or {}
    obligations = source.get('c05_obligations')
    return bool(obligations and source.get('c05_obligation_bindings') is None)


def readiness_diagnostics(plan):
    warnings = [
        {'path': f'strategy_source.typed_conditions.readiness.{condition}',
         'message': '[c04_readiness_evidence_unresolved] Author the observable evidence in the selected C04 scenario'}
        for condition, requirement in readiness_requirements(plan).items()
        if requirement is None
    ]
    if readiness_obligations_unresolved(plan):
        warnings.append({
            'path': 'strategy_source.c05_obligations',
            'message': '[c04_prose_obligations_unresolved] Classify each C04 obligation as a typed gate or contextual guidance before activation',
        })
    return warnings


def _source_evidence_errors(plan, metrics, source, *, opening):
    try:
        definitions = readiness_metric_specifications(plan)
        validate_obligation_bindings(source.get('c05_obligation_bindings'), source.get('c05_obligations'),
                                     source.get('typed_conditions'), source.get('entry_sequence'))
    except (TypeError, ValueError, KeyError) as exc:
        return [{'path': 'strategy_source.typed_conditions.readiness', 'message': str(exc)}]
    errors = []
    if opening and readiness_obligations_unresolved(plan):
        errors.append(readiness_diagnostics(plan)[-1])
    for metric_id, definition in definitions.items():
        if metrics.get(metric_id) != definition:
            errors.append({'path': f'metrics.{metric_id}', 'message': 'preserve exact required C04 readiness metric'})
        if opening and definition['capability'] in READINESS_DEPTH_CAPABILITIES:
            params = definition['params']
            expected = sem._num(params.get('notional_usd', params.get('notional_quote')))
            actual = sem._num((plan.get('sizing_and_costs') or {}).get('reference_notional_usd'))
            if expected is None or actual is None or actual <= 0 or actual > expected:
                errors.append({'path': 'sizing_and_costs.reference_notional_usd',
                               'message': f'{metric_id}: intended size ({actual}) cannot exceed authoritative book evidence size ({expected})'})
    return errors


DEFAULT_MAX_PORTFOLIO_RISK_USD = 1000.0
DEFAULT_MAX_CLUSTER_RISK_USD = 500.0


def _has_authoritative_capacity(cap_info: Any) -> bool:
    if not isinstance(cap_info, dict) or not cap_info:
        return False
    return any(
        sem._num(cap_info.get(k)) is not None
        for k in ('remaining_portfolio_risk_usd', 'available_portfolio_risk_usd', 'active_portfolio_risk_usd', 'committed_portfolio_risk_usd')
    )


def derive_risk_bounded_size(
    plan: dict,
    *,
    direction: str,
    portfolio_risk_capacity: dict | None = None,
    cluster_id: str | None = None,
    entry_price: float | None = None,
    entry_role: str = 'taker',
    expected_book_notional_usd: float | None = None,
    min_viable_notional_usd: float | None = None,
    max_portfolio_risk_usd: float = DEFAULT_MAX_PORTFOLIO_RISK_USD,
    max_cluster_risk_usd: float = DEFAULT_MAX_CLUSTER_RISK_USD,
) -> dict:
    """Derive actual risk-bounded position notional and recompute modeled exposure.

    Enforces authoritative capacity (never assumes full capacity when capacity info
    is missing), uses defensible executable entry assumptions (adverse region boundary
    rather than optimistic midpoint), never mutates max_dollar_risk_usd metadata
    without resizing reference_notional_usd, and recalculates modeled loss via
    c05_semantics.compute_modeled_loss_usd.
    """
    if not isinstance(plan, dict):
        return {'ok': False, 'reason': 'invalid_plan'}
    sc = plan.get('sizing_and_costs')
    if not isinstance(sc, dict):
        return {'ok': False, 'reason': 'missing_sizing_and_costs'}

    if not _has_authoritative_capacity(portfolio_risk_capacity):
        return {'ok': False, 'reason': 'missing_authoritative_capacity'}

    cap_info = portfolio_risk_capacity
    eff_max_port = min(float(max_portfolio_risk_usd), float(sem._num(cap_info.get('max_portfolio_risk_usd')) or max_portfolio_risk_usd))
    eff_max_cl = min(float(max_cluster_risk_usd), float(sem._num(cap_info.get('max_cluster_risk_usd')) or max_cluster_risk_usd))

    rem_port = sem._num(cap_info.get('remaining_portfolio_risk_usd'))
    if rem_port is None:
        rem_port = sem._num(cap_info.get('available_portfolio_risk_usd'))
    if rem_port is None:
        active_port = sem._num(cap_info.get('active_portfolio_risk_usd'))
        if active_port is None:
            active_port = sem._num(cap_info.get('committed_portfolio_risk_usd')) or 0.0
        rem_port = max(0.0, eff_max_port - active_port)

    cl_key = cluster_id or (plan.get('cluster_ids')[0] if isinstance(plan.get('cluster_ids'), list) and plan.get('cluster_ids') else None) or plan.get('cluster_id') or ''
    rem_cl = sem._num(cap_info.get('remaining_cluster_risk_usd'))
    if rem_cl is None:
        cl_map = cap_info.get('cluster_risk') if isinstance(cap_info.get('cluster_risk'), dict) else (cap_info.get('clusters') if isinstance(cap_info.get('clusters'), dict) else {})
        cl_entry = cl_map.get(cl_key) if cl_key and isinstance(cl_map, dict) else None
        if isinstance(cl_entry, dict):
            rem_cl = sem._num(cl_entry.get('remaining_risk_usd'))
            if rem_cl is None:
                rem_cl = sem._num(cl_entry.get('available_risk_usd'))
            if rem_cl is None:
                rem_cl = sem._num(cl_entry.get('remaining_cluster_risk_usd'))
            if rem_cl is None:
                act_cl = sem._num(cl_entry.get('active_risk_usd'))
                if act_cl is None:
                    act_cl = sem._num(cl_entry.get('committed_risk_usd'))
                if act_cl is not None:
                    rem_cl = max(0.0, eff_max_cl - act_cl)
        if rem_cl is None:
            rem_cl = eff_max_cl

    requested_risk = sem._num(sc.get('max_dollar_risk_usd'))
    if requested_risk is None:
        requested_risk = sem._num(sc.get('max_loss_usd'))
    permissible_risk = min(eff_max_port, eff_max_cl, rem_port, rem_cl)
    if requested_risk is not None and requested_risk > 0:
        permissible_risk = min(permissible_risk, requested_risk)

    if permissible_risk <= 0:
        return {
            'ok': False,
            'reason': 'insufficient_risk_capacity',
            'remaining_portfolio_risk_usd': rem_port,
            'remaining_cluster_risk_usd': rem_cl,
        }

    # Resolve defensible executable reference entry price (prefer explicit limit/entry/trigger;
    # for entry_region use adverse executable edge: high for long, low for short, never optimistic midpoint)
    ref_entry = entry_price
    if ref_entry is None:
        ep = plan.get('entry_policy') if isinstance(plan.get('entry_policy'), dict) else {}
        et = plan.get('entry_and_triggers') if isinstance(plan.get('entry_and_triggers'), dict) else {}
        ref_entry = (
            sem._num(ep.get('limit_price'))
            or sem._num(et.get('limit_price'))
            or sem._num(et.get('reference_price'))
            or sem._num(et.get('entry_price'))
            or sem._num(ep.get('stop_trigger_price'))
        )
        if ref_entry is None:
            rlo, rhi = sem._num(ep.get('region_low')), sem._num(ep.get('region_high'))
            if rlo is not None and rhi is not None:
                ref_entry = max(rlo, rhi) if direction == 'long' else min(rlo, rhi)
        if ref_entry is None:
            reg = ep.get('entry_region') or et.get('entry_region') or {}
            if isinstance(reg, dict):
                lo, hi = sem._num(reg.get('low')), sem._num(reg.get('high'))
                if lo is not None and hi is not None:
                    ref_entry = hi if direction == 'long' else lo
            elif isinstance(reg, (list, tuple)) and len(reg) == 2:
                lo, hi = sem._num(reg[0]), sem._num(reg[1])
                if lo is not None and hi is not None:
                    ref_entry = max(lo, hi) if direction == 'long' else min(lo, hi)
    if ref_entry is None or ref_entry <= 0:
        return {'ok': False, 'reason': 'missing_reference_entry_price'}

    unit_ml = sem.compute_modeled_loss_usd(
        plan, direction=direction, entry_price=ref_entry, notional_usd=1.0, entry_role=entry_role,
    )
    loss_frac = sem._num(unit_ml.get('loss_frac'))
    if loss_frac is None or loss_frac <= 0:
        return {'ok': False, 'reason': 'invalid_modeled_loss_fraction', 'modeled_loss': unit_ml}

    orig_notional = sem._num(sc.get('reference_notional_usd'))
    if orig_notional is None or orig_notional <= 0:
        return {'ok': False, 'reason': 'missing_reference_notional_usd'}

    eff_min_notional = (
        float(min_viable_notional_usd)
        if min_viable_notional_usd is not None
        else float(sem._num(sc.get('min_viable_notional_usd')) or DEFAULT_CONFIG['min_notional_usd'])
    )

    max_notional_from_risk = permissible_risk / loss_frac
    bound_notional = min(orig_notional, max_notional_from_risk)
    bound_reason = 'unchanged'
    if max_notional_from_risk < orig_notional:
        bound_reason = 'risk_capacity_resized'

    # Never scale above observed book depth (no linear slippage extrapolation upward)
    book_cap = sem._num(expected_book_notional_usd)
    if book_cap is None:
        book_cap = sem._num(sc.get('observed_book_notional_usd'))
    if book_cap is not None and book_cap > 0 and bound_notional > book_cap:
        bound_notional = book_cap
        bound_reason = 'book_depth_capped'

    if bound_notional <= 0 or (eff_min_notional > 0 and bound_notional < eff_min_notional):
        return {
            'ok': False,
            'reason': 'below_min_viable_notional',
            'derived_notional_usd': round(bound_notional, 6),
            'min_viable_notional_usd': float(eff_min_notional),
        }

    final_ml = sem.compute_modeled_loss_usd(
        plan, direction=direction, entry_price=ref_entry, notional_usd=bound_notional, entry_role=entry_role,
    )
    final_loss_usd = sem._num(final_ml.get('loss_usd'))
    if final_loss_usd is None or final_loss_usd > permissible_risk + 1e-6:
        return {'ok': False, 'reason': 'modeled_exposure_exceeds_permissible_risk', 'modeled_loss': final_ml}

    # Final economic feasibility check at executable entry (ensure positive net R after fees/slippage/funding)
    sat = plan.get('stops_and_targets') if isinstance(plan.get('stops_and_targets'), dict) else {}
    dest = sem._num(sat.get('primary_destination'))
    if dest is None and isinstance(sat.get('target_levels'), list) and sat['target_levels']:
        dest = sem._num(sat['target_levels'][-1])
    if dest is not None and dest > 0:
        gross_reward_frac = ((dest - ref_entry) / ref_entry) if direction == 'long' else ((ref_entry - dest) / ref_entry)
        cost_frac = sem._num(final_ml.get('cost_frac')) or 0.0
        net_reward_frac = gross_reward_frac - cost_frac
        net_r = (net_reward_frac / loss_frac) if loss_frac > 0 else 0.0
        min_r = sem._num(sc.get('min_net_r'))
        if min_r is None:
            ep_d = plan.get('entry_policy') if isinstance(plan.get('entry_policy'), dict) else {}
            min_r = sem._num(ep_d.get('min_remaining_r_ratio'))
        if net_reward_frac <= 0 or (min_r is not None and net_r < float(min_r)):
            return {
                'ok': False,
                'reason': 'economically_unsuitable_after_resize',
                'derived_notional_usd': round(bound_notional, 6),
                'modeled_loss_usd': round(final_loss_usd, 6),
                'net_r': round(net_r, 4),
            }

    resized = (bound_notional < orig_notional - 1e-9)
    if resized:
        sc['unclamped_reference_notional_usd'] = orig_notional
        if requested_risk is not None:
            sc['unclamped_max_dollar_risk_usd'] = requested_risk
        sc['reference_notional_usd'] = round(bound_notional, 6)
        sc['max_dollar_risk_usd'] = round(final_loss_usd, 6)
    elif requested_risk is None or requested_risk > permissible_risk + 1e-6:
        sc['max_dollar_risk_usd'] = round(final_loss_usd, 6)
    sc['risk_sizing_bound_reason'] = bound_reason
    sc['max_portfolio_risk_usd'] = float(eff_max_port)
    sc['max_cluster_risk_usd'] = float(eff_max_cl)
    return {
        'ok': True,
        'resized': resized,
        'reason': bound_reason,
        'reference_notional_usd': sc['reference_notional_usd'],
        'modeled_loss_usd': round(final_loss_usd, 6),
        'permissible_risk_usd': round(permissible_risk, 6),
        'loss_frac': loss_frac,
        'reference_entry_price': ref_entry,
    }


def _readiness_signature(node, confirmed_source_ids):
    """Project only paths whose required review predicates can currently be satisfied.

    None is an unavailable path, True a host-confirmed path with no remaining price
    terms. This simplification never treats an unresolved predicate as satisfied.
    """
    if not isinstance(node, dict):
        return None
    kind = node.get('kind')
    if kind == 'qualitative':
        return True if node.get('evidence') is not None and node.get('id') in confirmed_source_ids else None
    if kind not in ('all', 'any'):
        return _condition_signature(node)
    children = [_readiness_signature(child, confirmed_source_ids) for child in node.get('conditions') or ()]
    if not children or (kind == 'all' and None in children):
        return None
    if kind == 'any' and True in children:
        return True
    terms = [term for term in children if term is not None and term is not True]
    if not terms:
        return True if kind == 'all' else None
    members = frozenset(member for term in terms for member in (term[1] if term[0] == kind else (term,)))
    return next(iter(members)) if len(members) == 1 else (kind, members)


def _signature_implies(actual, required):
    if required is True:
        return True
    if actual is None or required is None:
        return False
    if actual == required:
        return True
    if actual[0] == 'any':
        return all(_signature_implies(term, required) for term in actual[1])
    if required[0] == 'all':
        return all(_signature_implies(actual, term) for term in required[1])
    if required[0] == 'any':
        return any(_signature_implies(actual, term) for term in required[1])
    return actual[0] == 'all' and any(_signature_implies(term, required) for term in actual[1])


def readiness_path_available(plan, eligible_ids):
    if readiness_obligations_unresolved(plan):
        return False
    readiness = ((plan.get('strategy_source') or {}).get('typed_conditions') or {}).get('readiness')
    return readiness is None or _readiness_signature(readiness, frozenset(eligible_ids)) is not None


def readiness_preserved(plan, metrics, confirmed_source_ids=()):
    source = plan.get('strategy_source') or {}
    readiness = (source.get('typed_conditions') or {}).get('readiness')
    if _source_evidence_errors(plan, metrics, source, opening=True):
        return False
    if readiness is None:
        return True
    expected = _readiness_signature(readiness, frozenset(confirmed_source_ids))
    actual = _condition_signature(plan.get('confirmation_expr'), metrics, allow_stronger=True)
    policy = plan.get('entry_policy')
    return isinstance(policy, dict) and policy.get('confirmation_mode') != 'advisory' and _signature_implies(actual, expected)


def _source_condition_errors(plan, metrics, source, *, confirmed_source_ids=(), has_open_position=False):
    typed = source.get('typed_conditions') or {}
    closed = source.get('closed_invalidation')
    if not isinstance(typed, dict):
        return [{'path': 'strategy_source.typed_conditions', 'message': 'invalid inherited conditions'}]
    preparing = plan.get('disposition') == 'prepare'
    opening = preparing and not has_open_position
    errors = _source_evidence_errors(plan, metrics, source, opening=opening)
    if not typed:
        return errors + _closed_invalidation_errors(plan, metrics, closed)
    invalidation = typed.get('invalidation')
    expected = _condition_signature(invalidation)
    inv_expr = plan.get('invalidation_expr')
    if expected is not None:
        if (preparing or inv_expr is not None) and _condition_signature(inv_expr, metrics) != expected:
            errors.append({
                'path': 'invalidation_expr',
                'message': '[c04_invalidation_unmapped] preserve all C04 alternatives with exact source, operator, timeframe and maximum age',
            })
        if preparing and closed is not None and not _signature_includes_closed_boundary(expected, closed):
            errors.append({
                'path': 'disposition',
                'message': '[c04_invalidation_conflict] typed C04 invalidation omits the selected scenario closed boundary; clarify at C04 or monitor_only',
            })
    elif invalidation is not None and (preparing or inv_expr is not None):
        errors.append({
            'path': 'disposition' if preparing else 'invalidation_expr',
            'message': '[c04_invalidation_requires_review] use monitor_only and review the source condition without substituting a terminal predicate',
        })
    else:
        errors.extend(_closed_invalidation_errors(plan, metrics, closed))

    readiness = typed.get('readiness')
    if opening and readiness is not None:
        expected = _readiness_signature(readiness, frozenset(confirmed_source_ids))
        if not readiness_preserved(plan, metrics, confirmed_source_ids):
            errors.append({
                'path': 'confirmation_expr' if expected is not None else 'disposition',
                'message': ('[c04_readiness_unmapped] preserve the authored mandatory C04 readiness branch or use monitor_only'
                            if expected is not None else
                            '[c04_readiness_requires_review] unresolved professional/event confirmation cannot arm a plan; use monitor_only'),
            })
    expiry = typed.get('expiry')
    if isinstance(expiry, dict) and expiry.get('kind') == 'clock_at_or_after':
        deadline = expiry.get('at_ms')
        clocks = plan.get('clocks')
        expiry_ms = clocks.get('entry_expiry_ts') if isinstance(clocks, dict) else None
        if type(deadline) is int and type(expiry_ms) is int and expiry_ms > deadline:
            errors.append({'path': 'clocks.entry_expiry_ts', 'message': 'cannot outlive the authored C04 thesis expiry'})
    elif expiry is not None and preparing:
        errors.append({'path': 'disposition', 'message': '[c04_expiry_requires_review] use monitor_only for a non-clock expiry'})
    return errors


def _closed_invalidation_errors(plan, metrics, source):
    if not source:
        return []
    expression = plan.get('invalidation_expr')
    if expression is None and plan.get('disposition') != 'prepare':
        return []

    def every_true_path_uses_bound_close(node):
        if not isinstance(node, dict):
            return False
        kind = node.get('kind')
        if kind in ('all', 'any'):
            children = node.get('children') or ()
            checks = (every_true_path_uses_bound_close(child) for child in children)
            return bool(children) and (any(checks) if kind == 'all' else all(checks))
        metric = metrics.get(node.get('metric'), {}) if isinstance(node.get('metric'), str) else {}
        if (
            kind not in ('cmp', 'consecutive_bars') or metric.get('capability') != 'bar.close'
            or metric.get('symbol') != source['symbol'] or metric.get('lane') != source['lane']
            or metric.get('required') is not True
        ):
            return False
        if source.get('direction') == 'long' and node.get('op') not in ('lt', 'lte'):
            return False
        if source.get('direction') == 'short' and node.get('op') not in ('gt', 'gte'):
            return False
        if source.get('level') is None:
            return True
        try:
            return Decimal(str(node.get('value'))) == Decimal(str(source['level']))
        except (InvalidOperation, ValueError):
            return False

    # An ordinary live predicate would also reinstate Tier 1's numeric wick
    # fallback. Keep the distinct optional hard_wick_invalidation_level instead.
    if not _expr_uses_capability_prefix(expression, metrics, ('live.',)) and every_true_path_uses_bound_close(expression):
        return []
    return [{
        'path': 'invalidation_expr',
        'message': '[closed_bar_degraded_to_live_tick] preserve the required C04 bar.close predicate '
                   f"on {source['symbol']} {source['lane']} at {source['level']} in every invalidation path",
    }]


def _inherit_strategy_source(proposal, opportunity, context):
    if not isinstance(proposal, dict):
        return proposal
    proposal.pop('strategy_source', None)
    proposal.pop('readiness_adjudication', None)
    if opportunity is None or proposal.get('disposition') == 'reject':
        return proposal
    scenario = _selected_scenario(proposal, opportunity)
    thesis = opportunity.get('thesis')
    typed_conditions = (scenario or {}).get('conditions') or opportunity.get('conditions')
    if scenario or thesis or opportunity.get('scenarios') or typed_conditions:
        authored_ms = context.get('decision_ms')
        published_ms = context.get('c04_published_ms')
        start_ms = max(authored_ms, published_ms) if type(authored_ms) is int and type(published_ms) is int else authored_ms
        proposal['strategy_source'] = {
            'schema': 'openbot-c05-strategy-source-v1',
            'symbol': opportunity.get('symbol'),
            'direction': (scenario or {}).get('direction') or opportunity.get('direction'),
            'source_cutoff_ms': context.get('source_cutoff_ms'),
            'sequence_start_ms': start_ms,
            'scenario_id': (scenario or {}).get('scenario_id'),
            'requires_scenario_selection': scenario is None and bool(opportunity.get('scenarios')),
            'thesis': thesis[:600] if isinstance(thesis, str) else None,
            'closed_invalidation': _source_invalidation(opportunity, scenario),
            'entry_sequence': copy.deepcopy((scenario or {}).get('entry_sequence')),
        }
        if isinstance(typed_conditions, dict) and any(typed_conditions.get(key) is not None for key in ('readiness', 'invalidation', 'expiry')):
            proposal['strategy_source']['typed_conditions'] = copy.deepcopy(typed_conditions)
        if opportunity.get('research_lineage') is not None:
            proposal['strategy_source']['research_lineage'] = copy.deepcopy(opportunity['research_lineage'])
        if context.get('research_regime_context') is not None:
            proposal['strategy_source']['research_regime_context'] = copy.deepcopy(context['research_regime_context'])
        entry = (scenario or {}).get('entry_region') or {}
        if isinstance(entry.get('condition'), str):
            proposal['strategy_source']['entry_condition'] = entry['condition']
        references = (scenario or {}).get('references')
        if references:
            proposal['strategy_source']['references'] = copy.deepcopy(references)
        if opportunity.get('c05_obligations'):
            proposal['strategy_source']['c05_obligations'] = copy.deepcopy(opportunity['c05_obligations'])
            bindings = (scenario or {}).get('c05_obligation_bindings')
            if bindings is not None:
                proposal['strategy_source']['c05_obligation_bindings'] = copy.deepcopy(bindings)
        try:
            source_metrics = readiness_metric_specifications(proposal)
        except (TypeError, ValueError, KeyError):
            # Validation reports the malformed immutable declaration; no dependency is inferred.
            return proposal
        if source_metrics and isinstance(proposal.get('metrics'), list):
            declared = {metric.get('id') for metric in proposal['metrics'] if isinstance(metric, dict)}
            proposal['metrics'].extend(copy.deepcopy(definition) for metric_id, definition in source_metrics.items()
                                       if metric_id not in declared)
    return proposal


def _expr_duplicates_entry_band(expr: Any, metrics_map: Dict[str, Dict[str, Any]], rlo: float, rhi: float) -> bool:
    """Detect when confirmation_expr duplicates entry_policy [region_low, region_high] on live.last/live.mark (WP4 4.15)."""
    if not isinstance(expr, dict) or rlo <= 0 or rhi <= 0:
        return False
    tol = max(1e-9, rlo * 0.0025)  # 25 bps match tolerance
    live_bounds: Dict[str, List[Tuple[str, float]]] = {}

    def _walk(node: Any) -> bool:
        if not isinstance(node, dict):
            return False
        k = node.get('kind')
        if k in ('all', 'any'):
            return any(_walk(c) for c in (node.get('children') or ()))
        if k == 'not':
            return _walk(node.get('child'))
        mid = node.get('metric')
        m = metrics_map.get(mid) if isinstance(mid, str) else None
        if not isinstance(m, dict) or str(m.get('capability') or '') not in ('live.last', 'live.mark', 'live.bid', 'live.ask'):
            return False
        if k == 'between':
            try:
                lo_v, hi_v = float(node['low']), float(node['high'])
                if abs(lo_v - rlo) <= tol and abs(hi_v - rhi) <= tol:
                    return True
            except (KeyError, TypeError, ValueError):
                pass
        elif k == 'cmp' and node.get('op') in ('gte', 'gt', 'lte', 'lt'):
            try:
                live_bounds.setdefault(mid, []).append((str(node['op']), float(node['value'])))
            except (KeyError, TypeError, ValueError):
                pass
        return False

    if _walk(expr):
        return True
    for ops in live_bounds.values():
        has_lo = any(op in ('gte', 'gt') and abs(v - rlo) <= tol for op, v in ops)
        has_hi = any(op in ('lte', 'lt') and abs(v - rhi) <= tol for op, v in ops)
        if has_lo and has_hi:
            return True
    return False


def check_c04_semantic_fidelity(
    plan: Dict[str, Any],
    opportunity: Optional[Dict[str, Any]],
) -> Dict[str, List[Dict[str, str]]]:
    """Verify semantic fidelity between C04 opportunity intelligence and compiled C05 plan (WP4 4.10-4.19).

    Exact C04 closed invalidation remains a hard invariant. Diagnosed entry-band
    conflation may still be explained through the existing semantic override.
    """
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    if not isinstance(plan, dict) or plan.get('disposition') in ('reject', 'suspend'):
        return {'errors': errors, 'warnings': warnings}
    metrics = plan.get('metrics') or []
    metrics_map = {m['id']: m for m in metrics if isinstance(m, dict) and isinstance(m.get('id'), str)}
    ep = plan.get('entry_policy') if isinstance(plan.get('entry_policy'), dict) else {}
    override_reason = str(plan.get('semantic_override_reason') or plan.get('invalidation_override_reason') or '').strip()

    if isinstance(opportunity, dict) and 'strategy_source' not in plan:
        scenario = _selected_scenario(plan, opportunity)
        source = {
            'closed_invalidation': _source_invalidation(opportunity, scenario),
            'typed_conditions': (scenario or {}).get('conditions') or opportunity.get('conditions'),
        }
        errors.extend(_source_condition_errors(plan, metrics_map, source))

    # 2. Entry band conflated inside confirmation_expr (4.15): prevents WLDUSDT 139x false confirmation_contradicted blocks
    if plan.get('disposition') == 'prepare' and plan.get('confirmation_expr') is not None:
        rlo = ep.get('region_low')
        rhi = ep.get('region_high')
        if isinstance(rlo, (int, float)) and isinstance(rhi, (int, float)) and not isinstance(rlo, bool) and not isinstance(rhi, bool):
            if _expr_duplicates_entry_band(plan['confirmation_expr'], metrics_map, float(rlo), float(rhi)) and not override_reason:
                errors.append({
                    'path': 'confirmation_expr',
                    'message': (
                        f"[entry_band_conflated_in_confirmation] confirmation_expr duplicates entry_policy price band [{rlo}, {rhi}] -> "
                        "keep price bounds strictly in entry_policy and reserve confirmation_expr for flow/structure/regime conditions"
                    ),
                })

    # 3. Missing window_ms on generic V4 flow metrics (4.14) & mandatory gate with required=false (4.13)
    conf_refs = ws1.expr_refs(plan.get('confirmation_expr'))
    conf_mode = str(ep.get('confirmation_mode') or 'mandatory').lower()
    for m in metrics:
        if not isinstance(m, dict):
            continue
        cap = str(m.get('capability') or '')
        params = m.get('params') if isinstance(m.get('params'), dict) else {}
        if cap == 'v4.flow_delta_fraction' and m.get('lane') in (None, 'flow') and params.get('window_ms') is None and params.get('aggregation_window_ms') is None:
            warnings.append({
                'path': f"metrics.{m.get('id')}.params.window_ms",
                'message': "[v4_window_ambiguous] v4.flow_delta_fraction on generic 'flow' lane omits params.window_ms; specify explicit window_ms (e.g. 300000 or 3600000)",
            })
        if m.get('id') in conf_refs and conf_mode == 'mandatory' and m.get('required') is False and cap.startswith(('v4.', 'snapshot.', 'l2.')):
            warnings.append({
                'path': f"metrics.{m.get('id')}.required",
                'message': f"[thesis_evidence_optional] mandatory confirmation_expr uses {cap} with required=false; set required=true or confirmation_mode='advisory'",
            })

    return {'errors': errors, 'warnings': warnings}


def _binding_errors(prop: Dict[str, Any], opp_by_id: Dict[str, Dict[str, Any]], eligible_handles: Optional[set]) -> List[Dict[str, str]]:
    """Bind a V2 proposal to its authoritative C04 opportunity/scenario, symbol, direction & evidence."""
    errs: List[Dict[str, str]] = []
    if not isinstance(prop, dict):
        return [{'path': 'plan', 'message': 'must be dict'}]
    oid = prop.get('opportunity_id')
    opp = opp_by_id.get(oid)
    if opp is None:
        errs.append({'path': 'opportunity_id', 'message': f'unknown opportunity_id not in batch: {oid!r}'})
        return errs
    if prop.get('symbol') != opp.get('symbol'):
        errs.append({'path': 'symbol', 'message': f"symbol {prop.get('symbol')!r} != authoritative {opp.get('symbol')!r}"})
    sid = prop.get('scenario_id')
    scenarios = opp.get('scenarios') or []
    matched_sc = None
    if sid is not None and scenarios:
        matched_sc = next((s for s in scenarios if isinstance(s, dict) and s.get('scenario_id') == sid), None)
        if matched_sc is None:
            errs.append({'path': 'scenario_id', 'message': f'scenario_id {sid!r} not found under opportunity {oid!r}'})
    elif len(scenarios) == 1 and isinstance(scenarios[0], dict):
        matched_sc = scenarios[0]
    expected_dir = (matched_sc or {}).get('direction') or opp.get('direction')
    prop_dir = prop.get('direction')
    if prop_dir is not None and expected_dir in ('long', 'short') and prop_dir != expected_dir:
        errs.append({'path': 'direction', 'message': f'direction {prop_dir!r} contradicts authoritative {expected_dir!r}'})
    if prop.get('disposition') == 'prepare' and opp.get('market_readiness') in ('invalidated', 'expired'):
        errs.append({'path': 'disposition', 'message': 'invalidated or expired C04 thesis cannot prepare'})
    if eligible_handles is not None:
        for h in prop.get('live_evidence_handles') or ():
            if h not in eligible_handles:
                errs.append({'path': 'live_evidence_handles', 'message': f'handle {h!r} not in eligible handle allowlist'})
    return errs


def compile_batch(
    batch: Dict[str, Any],
    *,
    compiler_fn: Callable[[Dict[str, Any]], List[Dict[str, Any]]],
    repair_fn: Optional[Callable[[Dict[str, Any], List[Dict[str, str]], Dict[str, Any]], Dict[str, Any]]] = None,
    max_repairs: int = 2,
    eligible_handles: Optional[Iterable[str]] = None,
    existing_plan_ids: Optional[Iterable[str]] = None,
    c05_decision_ms: Optional[int] = None,
    require_authoritative_capacity: bool = False,
) -> Dict[str, Any]:
    """Run an LLM compiler callback on one batch and validate each plan individually.

    Uses actual C05 decision time (`c05_decision_ms`, must be >= inherited C04
    decision_ms when supplied) rather than inheriting a stale C04 clock blindly.
    Binds proposals to authoritative batch opportunity/scenario identities,
    checks exhaustive explicit dispositions across every opportunity, supports
    bounded focused repair via `repair_fn` (never downgrading to a uniform
    template), and prevents duplicate plan emission on handover recovery via
    `existing_plan_ids`.
    """
    if batch.get('schema') != BATCH_SCHEMA or batch.get('execution_authorized') is not False:
        raise ValueError('invalid or unauthorized compilation batch')
    cfg = normalize_compiler_config(batch.get('compiler_config'))
    bundle_id = batch['bundle_id']
    c04_dec_ms = int(batch['shared_context']['decision_ms'])
    if c05_decision_ms is not None:
        if type(c05_decision_ms) is not int or c05_decision_ms < c04_dec_ms:
            raise ValueError('c05_decision_ms must be integer >= inherited C04 decision_ms')
        decision_ms = c05_decision_ms
    else:
        decision_ms = c04_dec_ms
    opp_by_id = {o['opportunity_id']: o for o in (batch.get('opportunities') or ()) if isinstance(o, dict) and o.get('opportunity_id')}
    elig_set = set(eligible_handles) if eligible_handles is not None else None
    seen = set(existing_plan_ids or ())
    batch_for_llm = copy.deepcopy(batch)
    batch_for_llm['shared_context']['c05_decision_ms'] = decision_ms
    proposals = compiler_fn(batch_for_llm)
    if not isinstance(proposals, list):
        raise ValueError('compiler_fn must return a list of plan objects')
    accepted = []
    rejected = []
    skipped_duplicates = []
    repaired_count = 0
    covered_opps = set()
    def _expected_dir(prop: Dict[str, Any]) -> Optional[str]:
        if not isinstance(prop, dict):
            return None
        opp = opp_by_id.get(prop.get('opportunity_id'))
        if not isinstance(opp, dict):
            return prop.get('direction') if prop.get('direction') in ('long', 'short') else None
        sid = prop.get('scenario_id')
        sc = next((s for s in (opp.get('scenarios') or ()) if isinstance(s, dict) and s.get('scenario_id') == sid), None) if sid else None
        ed = (sc or {}).get('direction') or opp.get('direction') or prop.get('direction')
        return ed if ed in ('long', 'short') else None

    raw_cap = (batch.get('shared_context') or {}).get('portfolio_risk_capacity')
    running_cap = copy.deepcopy(raw_cap) if isinstance(raw_cap, dict) else None
    seen_conflict_groups: Dict[str, Dict[str, Any]] = {}

    def _apply_authoritative_sizing(plan_obj: Dict[str, Any], exp_dir: Optional[str]) -> List[Dict[str, str]]:
        if not isinstance(plan_obj, dict) or plan_obj.get('disposition') != 'prepare':
            return []
        sc_obj = plan_obj.get('sizing_and_costs')
        if not isinstance(sc_obj, dict):
            return []
        req_risk = sem._num(sc_obj.get('max_dollar_risk_usd')) or 0.0
        has_cap = _has_authoritative_capacity(running_cap)
        if not has_cap:
            if require_authoritative_capacity or isinstance(raw_cap, dict) or req_risk > DEFAULT_MAX_CLUSTER_RISK_USD:
                return [{'path': 'sizing_and_costs', 'message': 'missing_authoritative_capacity'}]
            return []
        sat_obj = plan_obj.get('stops_and_targets') or {}
        if sem._num(sat_obj.get('stop_level')) is None:
            return []
        cl_ids = plan_obj.get('cluster_ids')
        cl_id = (cl_ids[0] if isinstance(cl_ids, list) and cl_ids else None) or plan_obj.get('cluster_id')
        ot = str(sc_obj.get('order_type') or 'limit').lower()
        e_role = 'maker' if ot in ('limit', 'post_only') else 'taker'
        cap_for_plan = running_cap
        cg = plan_obj.get('conflict_group')
        if isinstance(cg, str) and cg.strip() and cg.strip() in seen_conflict_groups:
            cap_for_plan = seen_conflict_groups[cg.strip()]
        sz_res = derive_risk_bounded_size(
            plan_obj,
            direction=exp_dir or plan_obj.get('direction') or 'long',
            portfolio_risk_capacity=cap_for_plan,
            cluster_id=cl_id,
            entry_role=e_role,
            expected_book_notional_usd=sem._num(sc_obj.get('observed_book_notional_usd')),
            min_viable_notional_usd=float(cfg['min_notional_usd']),
        )
        if not sz_res.get('ok'):
            return [{'path': 'sizing_and_costs', 'message': str(sz_res.get('reason') or 'risk_sizing_rejected')}]
        return []

    def _deduct_running_capacity(plan_obj: Dict[str, Any]) -> None:
        if not _has_authoritative_capacity(running_cap) or plan_obj.get('disposition') != 'prepare':
            return
        cg = plan_obj.get('conflict_group')
        if isinstance(cg, str) and cg.strip():
            if cg.strip() in seen_conflict_groups:
                return
            seen_conflict_groups[cg.strip()] = copy.deepcopy(running_cap)
        used = sem._num((plan_obj.get('sizing_and_costs') or {}).get('max_dollar_risk_usd')) or 0.0
        if used <= 0:
            return
        # Pre-entry ARMED plans on distinct clusters compete at entry via try_reserve_for_entry;
        # within-batch running deduction tracks shared explicit cluster capacity (e.g., ZEC+DASH).
        cl_ids = plan_obj.get('cluster_ids')
        cl_id = (cl_ids[0] if isinstance(cl_ids, list) and cl_ids else None) or plan_obj.get('cluster_id')
        orig_cl_map = (raw_cap.get('cluster_risk') or {}) if isinstance(raw_cap, dict) else {}
        if cl_id and cl_id in orig_cl_map:
            cl_map = running_cap.setdefault('cluster_risk', {})
            max_cl = float(sem._num(running_cap.get('max_cluster_risk_usd')) or DEFAULT_MAX_CLUSTER_RISK_USD)
            ent = cl_map.setdefault(cl_id, {'active_risk_usd': 0.0, 'remaining_risk_usd': max_cl, 'available_risk_usd': max_cl})
            ent['active_risk_usd'] = round(float(ent.get('active_risk_usd') or 0.0) + used, 6)
            rem_c = sem._num(ent.get('remaining_risk_usd'))
            if rem_c is None:
                rem_c = max(0.0, max_cl - ent['active_risk_usd'])
            else:
                rem_c = max(0.0, rem_c - used)
            ent['remaining_risk_usd'] = round(rem_c, 6)
            ent['available_risk_usd'] = ent['remaining_risk_usd']

    for prop in proposals:
        cur = copy.deepcopy(prop)
        opp_match = opp_by_id.get(cur.get('opportunity_id')) if isinstance(cur, dict) else None
        cur = _inherit_strategy_source(cur, opp_match, batch['shared_context'])
        exp_dir = _expected_dir(cur)
        sz_errs = _apply_authoritative_sizing(cur, exp_dir)
        res = validate_plan_v2(cur, bundle_id=bundle_id, decision_ms=decision_ms, config=cfg, direction=exp_dir)
        b_errs = _binding_errors(cur, opp_by_id, elig_set)
        fid = check_c04_semantic_fidelity(cur, opp_match)
        all_errs = list(res['errors']) + sz_errs + b_errs + list(fid['errors'])
        attempt = 0
        while all_errs and callable(repair_fn) and attempt < max_repairs:
            attempt += 1
            cur = copy.deepcopy(repair_fn(cur, all_errs, copy.deepcopy(batch)))
            opp_match = opp_by_id.get(cur.get('opportunity_id')) if isinstance(cur, dict) else None
            cur = _inherit_strategy_source(cur, opp_match, batch['shared_context'])
            exp_dir = _expected_dir(cur)
            sz_errs = _apply_authoritative_sizing(cur, exp_dir)
            res = validate_plan_v2(cur, bundle_id=bundle_id, decision_ms=decision_ms, config=cfg, direction=exp_dir)
            b_errs = _binding_errors(cur, opp_by_id, elig_set)
            fid = check_c04_semantic_fidelity(cur, opp_match)
            all_errs = list(res['errors']) + sz_errs + b_errs + list(fid['errors'])
        pid = res.get('plan_id')
        if pid in seen:
            skipped_duplicates.append(pid)
            if isinstance(cur, dict) and cur.get('opportunity_id') in opp_by_id:
                covered_opps.add(cur['opportunity_id'])
            continue
        if not all_errs:
            if attempt > 0:
                repaired_count += 1
            seen.add(pid)
            if cur.get('opportunity_id') in opp_by_id:
                covered_opps.add(cur['opportunity_id'])
            plan_out = {**cur, 'plan_id': pid, 'repair_attempts': attempt, 'execution_authorized': False}
            all_warns = list(res.get('warnings') or ()) + list(fid.get('warnings') or ())
            if all_warns:
                plan_out['compiler_warnings'] = all_warns
            _deduct_running_capacity(plan_out)
            accepted.append(plan_out)
        else:
            rejected.append({'plan_id': pid, 'opportunity_id': (cur or {}).get('opportunity_id'), 'errors': all_errs, 'repair_attempts': attempt})
    # Batch-level advisory checks: uniform clocks (4.16) & competing priority_rank (5.14)
    batch_warnings: List[Dict[str, str]] = []
    prep_plans = [p for p in accepted if p.get('disposition') == 'prepare']
    if len(prep_plans) >= 3:
        clock_sigs = [
            (
                int((p.get('clocks') or {}).get('entry_expiry_ts') or 0) - decision_ms,
                int((p.get('clocks') or {}).get('reassessment_deadline_ts') or 0) - decision_ms,
                int((p.get('clocks') or {}).get('position_management_horizon_ts') or 0) - decision_ms,
            )
            for p in prep_plans
        ]
        if len(set(clock_sigs)) == 1:
            batch_warnings.append({
                'code': 'uniform_strategy_clocks',
                'message': f'All {len(prep_plans)} prepared plans share identical relative clocks; individualize horizons per thesis/timeframe.',
            })
    if len(prep_plans) >= 2:
        ranks = [p.get('priority_rank') for p in prep_plans]
        if any(type(r) is not int for r in ranks) or len(set(ranks)) != len(ranks):
            batch_warnings.append({
                'code': 'missing_or_duplicate_priority_rank',
                'message': 'Competing prepare plans lack unique integer priority_rank values; assign distinct priority_rank to enable deterministic entry prioritization.',
            })
    missing_dispositions = sorted(set(opp_by_id) - covered_opps)
    return {
        'batch_id': batch['batch_id'],
        'bundle_id': bundle_id,
        'accepted_plans': accepted,
        'rejected_plans': rejected,
        'skipped_duplicates': skipped_duplicates,
        'missing_dispositions': missing_dispositions,
        'dispositions_complete': not missing_dispositions,
        'repaired_count': repaired_count,
        'batch_warnings': batch_warnings,
        'execution_authorized': False,
    }
