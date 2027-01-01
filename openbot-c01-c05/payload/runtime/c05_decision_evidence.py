"""Compact material-decision evidence snapshot builder for C05 (RC5 §39).

Persists bounded, diagnostic-grade snapshots ONLY for material strategy
events (confirmation, entry eligibility, order submission, simulated fill,
cancellation, material revision, consultation trigger/apply/reject, protective
actions). Never dumps raw order books, full bar histories, or per-tick noise.
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

MAX_EVIDENCE_JSON_BYTES = 4096
MAX_METRIC_KEYS = 24
MAX_SOURCE_REFS = 8
MAX_EXTRA_KEYS = 16

MATERIAL_DECISION_EVENTS = frozenset((
    'plan_armed',
    'plan_monitor_only',
    'confirmation',
    'confirmation_contradicted',
    'confirmation_recovered',
    'entry_eligibility',
    'order_submitted',
    'sim_fill',
    'fill_blocked',
    'reprice_deferred',
    'elastic_reprice',
    'cancelled',
    'invalidated',
    'expired_entry',
    'suspended',
    'material_revision',
    'monitor_only_promoted',
    'plan_forked',
    'consultation_triggered',
    'consultation_applied',
    'consultation_rejected',
    'protective_action',
    'protection_degraded',
    'protection_unobservable',
    'protection_recovered',
    'open_position_invalidation_triggered',
    'thread_rotation_prepared',
    'thread_rotation_completed',
    'shock_detected',
    'state_transition',
))

# Explicit action semantics map (WP1 1.08/1.09: no substring guessing!).
ACTION_TO_DECISION_KIND: Dict[str, Optional[str]] = {
    'SIM_FILL': 'sim_fill',
    'PARTIAL_FILL': 'sim_fill',
    'FILL_BLOCKED_CONFIRMATION_CONTRADICTED': 'fill_blocked',
    'FILL_BLOCKED_AWAITING_REASSESSMENT': 'fill_blocked',
    'CONFIRMATION_RECOVERED': 'confirmation_recovered',
    'ELASTIC_REPRICE': 'elastic_reprice',
    'ELASTIC_REPRICE_DEFERRED': 'reprice_deferred',
    'INVALIDATED': 'invalidated',
    'CANCELLED': 'cancelled',
    'CANCELLED_MISSED_MOVE': 'cancelled',
    'EXPIRED_ENTRY': 'expired_entry',
    'SUSPENDED': 'suspended',
    'PLAN_ARMED': 'plan_armed',
    'PLAN_MONITOR_ONLY': 'plan_monitor_only',
    'PLAN_SUSPENDED': 'suspended',
    'CONDITION_SATISFIED': 'confirmation',
    'ENTRY_ELIGIBLE': 'entry_eligibility',
    'SIM_ORDER_SUBMITTED': 'order_submitted',
    'STOP_LIMIT_TRIGGERED': 'order_submitted',
    'STOP_EXIT': 'protective_action',
    'TARGET_EXIT': 'protective_action',
    'PARTIAL_EXIT': 'protective_action',
    'REDUCE': 'protective_action',
    'EXIT': 'protective_action',
    'TIME_STOP': 'protective_action',
    'MOVE_PROTECTION': 'protective_action',
    'BREAKEVEN': 'protective_action',
    'OPEN_POSITION_INVALIDATION_EXIT': 'protective_action',
    'OPEN_POSITION_INVALIDATION_REASSESS': 'open_position_invalidation_triggered',
    'PROTECTION_DEGRADED': 'protection_degraded',
    'PROTECTION_UNOBSERVABLE': 'protection_unobservable',
    'PROTECTION_RECOVERED': 'protection_recovered',
    'FUNDING_ACCRUED': None,
    'NOT_REACHED': None,
    'TOUCHED_UNFILLED': None,
    'LIMIT_WAITING_BAR_EVIDENCE': None,
    'STOP_LIMIT_WAITING_TRIGGER': None,
    'ALREADY_FILLED_TARGET': None,
    'ENTRY_BLOCKED_CAPACITY': None,
}

STATE_TO_DECISION_KIND: Dict[str, str] = {
    'ARMED': 'plan_armed',
    'MONITOR_ONLY': 'plan_monitor_only',
    'CONDITION_SATISFIED': 'confirmation',
    'ENTRY_ELIGIBLE': 'entry_eligibility',
    'SIM_ORDER_SUBMITTED': 'order_submitted',
    'SIM_PARTIAL_FILL': 'sim_fill',
    'SIM_POSITION_OPEN': 'sim_fill',
    'SIM_PARTIAL_EXIT': 'protective_action',
    'SIM_CLOSED': 'protective_action',
    'CANCELLED': 'cancelled',
    'INVALIDATED': 'invalidated',
    'EXPIRED_ENTRY': 'expired_entry',
    'SUSPENDED': 'suspended',
}


def _compact_scalar(val: Any) -> Any:
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return round(val, 10) if math.isfinite(val) else None
    if isinstance(val, str):
        return val[:200]
    return None


def _compact_dict(data: Optional[Dict[str, Any]], max_keys: int) -> Dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    out: Dict[str, Any] = {}
    for k, v in data.items():
        if len(out) >= max_keys:
            break
        ks = str(k)[:64]
        sc = _compact_scalar(v)
        if sc is not None or v is None:
            out[ks] = sc
    return out


def _compact_source_refs(refs: Optional[Any]) -> List[Dict[str, Any]]:
    if not refs:
        return []
    items = refs if isinstance(refs, (list, tuple)) else [refs]
    out: List[Dict[str, Any]] = []
    for item in items:
        if len(out) >= MAX_SOURCE_REFS:
            break
        if isinstance(item, dict):
            compact = _compact_dict(item, 8)
            if compact:
                out.append(compact)
        elif isinstance(item, str) and item:
            out.append({'ref': item[:160]})
    return out


def extract_tick_evidence(tick: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]:
    """Extract compact `(price_snapshot, timestamps, source_refs)` from a hub tick dict."""
    if not isinstance(tick, dict):
        return {}, {}, []
    prices: Dict[str, Any] = {}
    for k in ('last', 'bid', 'ask', 'mark', 'index'):
        v = _compact_scalar(tick.get(k))
        if v is not None:
            prices[k] = v
    ts: Dict[str, Any] = {}
    obs = tick.get('observation_end_ms') or tick.get('ts_ms')
    if isinstance(obs, int):
        ts['observation_end_ms'] = obs
    avail = tick.get('available_ms')
    if isinstance(avail, int):
        ts['available_ms'] = avail
    refs: List[Dict[str, Any]] = []
    lin = tick.get('source_lineage')
    if isinstance(lin, dict):
        refs.append(_compact_dict(lin, 6))
    return prices, ts, refs


def build_decision_evidence(
    decision_kind: str,
    *,
    plan_id: Optional[str] = None,
    plan_revision: Optional[int] = None,
    symbol: Optional[str] = None,
    state_from: Optional[str] = None,
    state_to: Optional[str] = None,
    reason: Optional[str] = None,
    price: Optional[float] = None,
    price_snapshot: Optional[Dict[str, Any]] = None,
    metrics: Optional[Dict[str, Any]] = None,
    observation_end_ms: Optional[int] = None,
    available_ms: Optional[int] = None,
    evaluation_ms: Optional[int] = None,
    transition_ms: Optional[int] = None,
    dispatch_ms: Optional[int] = None,
    response_ms: Optional[int] = None,
    source_refs: Optional[Any] = None,
    extra: Optional[Dict[str, Any]] = None,
    max_bytes: int = MAX_EVIDENCE_JSON_BYTES,
) -> Dict[str, Any]:
    """Build a bounded, JSON-serializable material-decision evidence snapshot."""
    kind = str(decision_kind or 'state_transition')
    px_snap = _compact_dict(price_snapshot, 8)
    primary_px = _compact_scalar(price)
    if primary_px is None:
        primary_px = px_snap.get('last') if px_snap.get('last') is not None else px_snap.get('mark')
    if primary_px is not None and 'last' not in px_snap and price is not None:
        px_snap['ref'] = primary_px

    timestamps: Dict[str, int] = {}
    for k, v in (
        ('observation_end_ms', observation_end_ms),
        ('available_ms', available_ms),
        ('evaluation_ms', evaluation_ms),
        ('transition_ms', transition_ms),
        ('dispatch_ms', dispatch_ms),
        ('response_ms', response_ms),
    ):
        if isinstance(v, int) and not isinstance(v, bool):
            timestamps[k] = v

    ev: Dict[str, Any] = {
        'decision_kind': kind[:64],
        'plan_id': str(plan_id)[:128] if plan_id is not None else None,
        'plan_revision': int(plan_revision) if isinstance(plan_revision, int) and not isinstance(plan_revision, bool) else None,
        'symbol': str(symbol)[:32] if symbol is not None else None,
        'state_from': str(state_from)[:48] if state_from is not None else None,
        'state_to': str(state_to)[:48] if state_to is not None else None,
        'reason': str(reason)[:280] if reason is not None else '',
        'price_ref': primary_px,
        'price_snapshot': px_snap,
        'metrics': _compact_dict(metrics, MAX_METRIC_KEYS),
        'evidence_timestamps': timestamps,
        'source_refs': _compact_source_refs(source_refs),
        'extra': _compact_dict(extra, MAX_EXTRA_KEYS),
        'execution_authorized': False,
    }

    # Soft size ceiling: trim optional detail fields without failing the decision
    def _size(obj: Dict[str, Any]) -> int:
        return len(json.dumps(obj, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))

    if _size(ev) > max_bytes:
        ev['extra'] = {}
    if _size(ev) > max_bytes:
        ev['metrics'] = {}
    if _size(ev) > max_bytes:
        ev['source_refs'] = ev['source_refs'][:2]
    return ev


def classify_tier1_action(action: Dict[str, Any]) -> Optional[str]:
    """Map a `step_tick()` action dict to a material `decision_kind` (or None if non-material).

    Uses explicit action/state enum semantics (never substring matching) so
    `FILL_BLOCKED_*` is never misclassified as `sim_fill` and
    `ELASTIC_REPRICE_DEFERRED` is never misclassified as `material_revision`.
    """
    if not isinstance(action, dict):
        return None
    if action.get('episode_duplicate') is True:
        return None
    raw_act = str(action.get('action') or action.get('type') or '').strip()
    act_upper = raw_act.upper()
    if act_upper in ACTION_TO_DECISION_KIND:
        return ACTION_TO_DECISION_KIND[act_upper]
    to_state = str(action.get('to') or action.get('new_state') or action.get('state') or '').strip().upper()
    if to_state in STATE_TO_DECISION_KIND:
        return STATE_TO_DECISION_KIND[to_state]
    return None
