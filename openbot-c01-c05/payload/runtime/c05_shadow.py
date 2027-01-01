"""Realistic Shadow Execution Lifecycle & Offline Recovery for C05 Architecture D (P05).

Hard structural lock: `execution_authorized=False` (live public-data shadow
simulation only; zero real exchange orders or credentials).

Key correctness guarantees:
- Explicit epistemic separation on every record:
  `observed_live_shadow_decision` | `hypothetical_simulated_execution` |
  `retrospective_offline_reconstruction`.
- Passive limit fills require trade-through OR traded-volume threshold at level;
  touch-only logs `touched_unfilled` and NEVER pretends fill certainty
  (`queue_position_certainty: False` always disclosed).
- Market/stop fills compute L2 VWAP slippage via `c04_economics.compute_native_l2_slippage`
  or stamp explicit `slippage_model: "synthetic_fallback"` when L2 is absent.
- Adverse simulated execution can exceed planned risk: actual outcome is recorded
  without clipping (`involuntary_risk_breach=1`) and NEVER blocks protective exit.
- Intrabar sequencing ambiguity (coarse bar touches both entry/stop or stop/target
  without 1m disambiguation): stamps `sequencing_status: "ambiguous_intrabar"`,
  applies conservative adverse-first state, and records `dual_bounds`.
- Idempotent event application by unique `event_id` so crashes/retries never double-apply.
- Offline/laptop-shutdown recovery replays ONLY supported deterministic decisions,
  never fabricates offline LLM consultations, preserves terminal non-resurrection,
  and marks all offline-gap outcomes as retrospective reconstruction.
"""
from __future__ import annotations

from decimal import Decimal

import json
import math
import uuid
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple

import c04_economics as econ
import c05_engine as engine
import c05_schema as ws1
import c05_semantics as sem
import c05_state_store as store_mod
from c05_state_store import (
    C05StateError,
    C05StateStore,
    TERMINAL_STATES,
    compute_cumulative_lineage_risk,
    compute_remaining_downside_usd,
)


def _signed_pnl(direction: str, entry: float, exit_px: float, qty: float) -> float:
    return round((exit_px - entry) * qty if direction == 'long' else (entry - exit_px) * qty, 6)


def evaluate_passive_limit_fill(
    *,
    direction: str,
    limit_price: float,
    bar: Dict[str, Any],
    min_volume_at_level: Optional[float] = None,
    volume_unit: Optional[str] = None,
    order_activated_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate passive limit fill realism against an executed bar (high/low + optional level volume).

    - Rejects quote-only updates or missing OHLC bar evidence.
    - Enforces post-activation chronology when `order_activated_ms` is supplied:
      historical bars ending at/before activation or straddling activation cannot
      create retrospective false fills!
    - Buy limit: trade-through requires `low < limit_price`; touch-only is `low == limit_price`.
    - Sell limit: trade-through requires `high > limit_price`; touch-only is `high == limit_price`.
    - NEVER treats aggregate candle volume (`v` or `qv`) as executed volume at the limit price,
      and NEVER mixes base-asset and quote-notional units. Level-volume touch fills require
      explicit `bar['level_executed_volume']` with compatible `bar['level_volume_unit']`.
    - Touch-only WITHOUT suitable level-specific executed-volume evidence logs `touched_unfilled`.
    - Always discloses `queue_position_certainty: False`.
    """
    if not isinstance(bar, dict) or bar.get('evidence_kind') == 'quote_only' or bar.get('h') is None or bar.get('l') is None:
        return {
            'filled': False,
            'fill_status': 'waiting_bar_evidence',
            'fill_price': None,
            'fill_confidence': 'unverified_quote_only',
            'queue_position_certainty': False,
            'queue_disclosure': 'Quote-only update or missing executed bar evidence; passive limit order left unfilled conservatively.',
        }
    if order_activated_ms is not None:
        bar_open = bar.get('t')
        bar_close = bar.get('ct', bar.get('observation_end_ms'))
        if bar_close is not None and int(bar_close) <= int(order_activated_ms):
            return {
                'filled': False,
                'fill_status': 'pre_activation_bar_ignored',
                'fill_price': None,
                'fill_confidence': 'pre_activation_ineligible',
                'queue_position_certainty': False,
                'queue_disclosure': 'Bar closed at or before working order activation; retrospective fill prohibited.',
            }
        if bar_open is not None and int(bar_open) < int(order_activated_ms):
            return {
                'filled': False,
                'fill_status': 'straddling_activation_bar_deferred',
                'fill_price': None,
                'fill_confidence': 'ambiguous_activation_overlap',
                'queue_position_certainty': False,
                'queue_disclosure': 'Bar opened before working order activation; cannot prove touch/trade-through occurred post-activation.',
            }
    is_closed = bar.get('closed', True) is not False
    hi = float(bar['h'])
    lo = float(bar['l'])
    if direction == 'long':
        traded_through = lo < limit_price
        touched = lo <= limit_price <= hi
    else:
        traded_through = hi > limit_price
        touched = lo <= limit_price <= hi
    if traded_through:
        return {
            'filled': True,
            'fill_status': 'filled_trade_through',
            'fill_price': limit_price,
            'fill_confidence': 'simulated_trade_through' if is_closed else 'simulated_trade_through_developing',
            'bar_closed': is_closed,
            'queue_position_certainty': False,
            'queue_disclosure': 'Trade-through supports simulated fill assumption but does not establish actual queue-position certainty.',
        }
    # S2-02: Level-specific volume threshold ONLY when explicit level_executed_volume
    # with compatible units is provided (never whole-candle v/qv fallback).
    lvl_vol_raw = bar.get('level_executed_volume')
    lvl_unit = bar.get('level_volume_unit')
    units_compatible = (
        volume_unit is None
        or (lvl_unit is not None and str(lvl_unit).lower() == str(volume_unit).lower())
    )
    if (
        touched
        and min_volume_at_level is not None
        and lvl_vol_raw is not None
        and not isinstance(lvl_vol_raw, bool)
        and float(lvl_vol_raw) >= float(min_volume_at_level)
        and units_compatible
    ):
        return {
            'filled': True,
            'fill_status': 'filled_volume_evidence',
            'fill_price': limit_price,
            'fill_confidence': 'simulated_level_volume_threshold' if is_closed else 'simulated_level_volume_threshold_developing',
            'bar_closed': is_closed,
            'level_volume_unit': lvl_unit,
            'queue_position_certainty': False,
            'queue_disclosure': 'Explicit level-specific executed volume supports simulated fill assumption but does not establish actual queue-position certainty.',
        }
    if touched:
        reason_note = (
            'Touch-only without level-specific executed-volume evidence (aggregate candle volume is not used); left unfilled conservatively.'
            if min_volume_at_level is not None
            else 'Touch-only without trade-through or level-specific volume evidence; left unfilled conservatively.'
        )
        return {
            'filled': False,
            'fill_status': 'touched_unfilled',
            'fill_price': None,
            'fill_confidence': 'touch_only_unfilled',
            'queue_position_certainty': False,
            'queue_disclosure': reason_note,
        }
    return {
        'filled': False,
        'fill_status': 'not_reached',
        'fill_price': None,
        'fill_confidence': 'not_reached',
        'queue_position_certainty': False,
    }


def _measured_exit_depth(book, symbol, requested_qty, is_buy):
    """Walk the executable side in base units, preserving the actual quantity cap."""
    if not isinstance(book, dict) or book.get('symbol') not in (None, symbol):
        return None
    bids, _ = econ._validate_book_side(book.get('bids'), 'bids', descending=True)
    asks, _ = econ._validate_book_side(book.get('asks'), 'asks', descending=False)
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        return None
    requested = Decimal(str(requested_qty))
    remaining = requested
    quote = Decimal(0)
    for price, quantity in asks if is_buy else bids:
        take = min(remaining, Decimal(str(quantity)))
        quote += take * Decimal(str(price))
        remaining -= take
        if not remaining:
            break
    filled = requested - remaining
    if filled <= 0:
        return None
    fill_price = float(quote / filled)
    mid = (bids[0][0] + asks[0][0]) / 2
    adverse = (fill_price - mid) if is_buy else (mid - fill_price)
    full = remaining == 0
    return {
        'fill_price': fill_price, 'slippage_bps': round(max(0.0, adverse / mid * 10_000), 4),
        'slippage_model': 'l2_depth_vwap' if full else 'l2_depth_partial',
        'fully_covered': full, 'filled_fraction': float(filled) / requested_qty, 'liquidity_measured': True,
        'filled_quantity': float(filled), 'achieved_notional_usd': round(float(quote), 6),
        'residual_notional_usd': round(float(remaining) * mid, 6),
        'reference_price_basis': 'l2_vwap' if full else 'l2_vwap_partial',
        'fill_confidence': 'l2_measured' if full else 'l2_partial',
    }


def compute_market_fill_price(
    *,
    direction: str,
    is_entry: bool,
    reference_price: float,
    notional_usd: float,
    l2_book: Optional[Dict[str, Any]] = None,
    symbol: str = 'UNKNOWN',
    synthetic_slippage_bps: float = 5.0,
    best_bid: Optional[float] = None,
    best_ask: Optional[float] = None,
    plan_assumed_slippage_bps: Optional[float] = None,
    requested_base_qty: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute realistic market/stop fill price via L2 depth VWAP or explicit synthetic fallback.

    Never reports synthetic fallback as measured liquidity (`liquidity_measured=False`,
    `fully_covered=False`). When L2 is absent and fresh genuine BBO is supplied, anchors
    adverse synthetic execution on the executable side (`ask` for buy, `bid` for sell).
    """
    is_buy = (direction == 'long') if is_entry else (direction == 'short')
    if requested_base_qty is not None:
        if is_entry or not math.isfinite(requested_base_qty) or requested_base_qty <= 0:
            raise C05StateError('base quantity must be positive for a measured exit')
        measured = _measured_exit_depth(l2_book, symbol, requested_base_qty, is_buy)
        if measured is not None:
            return measured
    elif l2_book is not None:
        sl = econ.compute_native_l2_slippage(
            l2_book, symbol, notionals_usd=(notional_usd,), operating_size_usd=notional_usd
        )
        if sl.get('status') in ('measured', 'insufficient_depth') and sl.get('tiers'):
            tier = sl['tiers'][0]
            side = tier['buy'] if is_buy else tier['sell']
            bps = side.get('adverseSlippageBpsFromMid')
            covered = side.get('fullyCoveredByObservedDepth')
            mid = float(sl.get('reference_mid') or side.get('referenceMid') or reference_price)
            vwap = side.get('vwap')
            if bps is not None and covered:
                fill_px = float(vwap) if vwap is not None else (
                    mid * (1.0 + bps / 10_000.0) if is_buy else mid * (1.0 - bps / 10_000.0)
                )
                return {
                    'fill_price': round(fill_px, 8),
                    'slippage_bps': float(bps),
                    'slippage_model': 'l2_depth_vwap',
                    'fully_covered': True,
                    'filled_fraction': 1.0,
                    'liquidity_measured': True,
                    'achieved_notional_usd': round(float(notional_usd), 6),
                    'residual_notional_usd': 0.0,
                    'reference_price_basis': 'l2_vwap',
                    'fill_confidence': 'l2_measured',
                }
            # Partial L2 depth coverage -> compute partial fraction honestly from observed depth
            filled_notional = float(side.get('achievedNotionalQuote') or 0.0)
            if filled_notional > 0 and vwap is not None and mid > 0:
                fill_px = float(vwap)
                part_bps = ((fill_px - mid) / mid * 10_000.0) if is_buy else ((mid - fill_px) / mid * 10_000.0)
                filled_frac = min(math.nextafter(1.0, 0.0), filled_notional / notional_usd)
                return {
                    'fill_price': round(fill_px, 8),
                    'slippage_bps': round(max(0.0, part_bps), 4),
                    'slippage_model': 'l2_depth_partial',
                    'fully_covered': False,
                    'filled_fraction': filled_frac,
                    'liquidity_measured': True,
                    'achieved_notional_usd': round(filled_notional, 6),
                    'residual_notional_usd': round(max(0.0, float(notional_usd) - filled_notional), 6),
                    'reference_price_basis': 'l2_vwap_partial',
                    'fill_confidence': 'l2_partial',
                }
    # Explicit synthetic fallback when L2 depth is unavailable (never claimed as measured liquidity!)
    exec_side = best_ask if is_buy else best_bid
    if (
        exec_side is not None
        and not isinstance(exec_side, bool)
        and math.isfinite(float(exec_side))
        and float(exec_side) > 0.0
    ):
        base_px = float(exec_side)
        ref_basis = 'bbo_executable_side'
    else:
        base_px = float(reference_price)
        ref_basis = 'reference_price_fallback'
    if (
        plan_assumed_slippage_bps is not None
        and not isinstance(plan_assumed_slippage_bps, bool)
        and float(plan_assumed_slippage_bps) > 0.0
    ):
        bps = float(plan_assumed_slippage_bps)
    else:
        bps = max(0.0, float(synthetic_slippage_bps))
    fill_px = base_px * (1.0 + bps / 10_000.0) if is_buy else base_px * (1.0 - bps / 10_000.0)
    return {
        'fill_price': round(fill_px, 8),
        'slippage_bps': bps,
        'slippage_model': 'synthetic_fallback',
        'fully_covered': False,
        'filled_fraction': 1.0,
        'liquidity_measured': False,
        'achieved_notional_usd': round(float(notional_usd), 6),
        'residual_notional_usd': 0.0,
        'reference_price_basis': ref_basis,
        'fill_confidence': 'synthetic_fallback_no_l2',
    }


def check_intrabar_ambiguity(
    *,
    direction: str,
    bar: Dict[str, Any],
    stop_level: float,
    target_level: float,
    qty: float,
    entry_price: float,
    has_1m_disambiguation: bool = False,
    sub_bar_disambiguated: bool = False,
    target_requires_trade_through: bool = False,
) -> Dict[str, Any]:
    """Detect intrabar stop/target ambiguity on historical/recovery bars.

    Whenever BOTH stop and target are touched inside the SAME bar (including a single
    1m OHLC bar!) without finer sub-bar tick/trade sequence disambiguation, NEVER
    fabricate intrabar execution ordering: stamp `ambiguous_intrabar`, apply conservative
    adverse-first stop state, and record `dual_bounds`.
    """
    hi, lo = float(bar['h']), float(bar['l'])
    bs, be = _bar_bounds(bar)
    bar_span_ms = max(1, be - bs)
    if direction == 'long':
        hit_stop = lo <= stop_level
        hit_target = (hi > target_level) if target_requires_trade_through else (hi >= target_level)
    else:
        hit_stop = hi >= stop_level
        hit_target = (lo < target_level) if target_requires_trade_through else (lo <= target_level)
    if hit_stop and hit_target and not sub_bar_disambiguated:
        cons_pnl = _signed_pnl(direction, entry_price, stop_level, qty)
        opt_pnl = _signed_pnl(direction, entry_price, target_level, qty)
        return {
            'sequencing_status': 'ambiguous_intrabar',
            'hit_stop': True,
            'hit_target': True,
            'conservative_exit_price': stop_level,
            'within_single_bar_unresolved': True,
            'finest_available_bar_ms': bar_span_ms,
            'has_1m_bar': bool(has_1m_disambiguation),
            'dual_bounds': {
                'conservative_pnl_usd': cons_pnl,
                'optimistic_pnl_usd': opt_pnl,
            },
        }
    if hit_stop:
        return {
            'sequencing_status': 'unambiguous_stop',
            'hit_stop': True,
            'hit_target': False,
            'conservative_exit_price': stop_level,
            'finest_available_bar_ms': bar_span_ms,
        }
    if hit_target:
        return {
            'sequencing_status': 'unambiguous_target',
            'hit_stop': False,
            'hit_target': True,
            'conservative_exit_price': target_level,
            'finest_available_bar_ms': bar_span_ms,
        }
    return {
        'sequencing_status': 'none_touched',
        'hit_stop': False,
        'hit_target': False,
        'conservative_exit_price': None,
        'finest_available_bar_ms': bar_span_ms,
    }


class ShadowExecutionEngine:
    """Transactional, idempotent shadow execution simulator (`execution_authorized=False`)."""

    def __init__(self, store: C05StateStore):
        self.store = store

    def open_or_fill_position(
        self,
        *,
        plan_id: str,
        event_id: str,
        fill_price: float,
        fill_notional_usd: float,
        target_notional_usd: float,
        stop_level: Optional[float],
        is_maker: bool,
        maker_bps: float = 2.0,
        taker_bps: float = 5.0,
        slippage_model: str = 'l2_depth_vwap',
        slippage_bps: float = 0.0,
        fill_confidence: str = 'l2_measured',
        queue_position_certainty: bool = False,
        epistemic_class: str = 'hypothetical_simulated_execution',
        require_active_reservation: Optional[bool] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Idempotently open or add a partial fill to a simulated position."""
        now = store_mod._now_ms() if ts_ms is None else int(ts_ms)
        fee_bps = maker_bps if is_maker else taker_bps
        fee_usd = round(fill_notional_usd * (fee_bps / 10_000.0), 6)
        fill_qty = round(fill_notional_usd / fill_price, 10)
        assumptions = {
            'execution_authorized': False,
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
            'maker_bps': maker_bps,
            'taker_bps': taker_bps,
            'applied_fee_bps': fee_bps,
            'reference_notional_usd': target_notional_usd,
            'slippage_model': slippage_model,
            'slippage_bps': slippage_bps,
            'fill_confidence': fill_confidence,
            'queue_position_certainty': bool(queue_position_certainty),
        }
        with self.store._tx() as conn:
            dup = conn.execute('SELECT event_id FROM events WHERE event_id=?', (event_id,)).fetchone()
            if dup is not None:
                pos = conn.execute("SELECT * FROM positions WHERE plan_id=? ORDER BY opened_ms DESC LIMIT 1", (plan_id,)).fetchone()
                return {'status': 'duplicate_ignored', 'event_id': event_id, 'position': dict(pos) if pos else None, 'execution_authorized': False}
            plan = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            if plan is None:
                raise C05StateError(f'unknown plan_id: {plan_id}')
            plan_obj = json.loads(plan['plan_json'])
            if plan_obj.get('execution_authorized') is not False:
                raise C05StateError('hard lock violation: execution_authorized must be strictly false')
            if plan['state'] in TERMINAL_STATES:
                raise store_mod.TerminalStateError(f'cannot fill terminal plan {plan_id} ({plan["state"]})')
            # WP1 1.05: Enforce active portfolio reservation invariant inside the atomic fill transaction.
            enforce_res = (
                bool(require_active_reservation)
                if require_active_reservation is not None
                else (plan['state'] in ('ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED', 'SIM_PARTIAL_FILL'))
            )
            if enforce_res:
                active_res = conn.execute(
                    "SELECT reserved_risk_usd, cluster_id, conflict_group FROM portfolio_reservations WHERE plan_id=? AND status='ACTIVE'",
                    (plan_id,),
                ).fetchone()
                if active_res is None:
                    raise store_mod.RiskInvariantError(
                        f'cannot fill plan {plan_id} ({plan["state"]}): no ACTIVE portfolio reservation'
                    )
                if float(active_res['reserved_risk_usd']) <= 0.0:
                    raise store_mod.RiskInvariantError(
                        f'cannot fill plan {plan_id}: active reservation has non-positive risk ({active_res["reserved_risk_usd"]})'
                    )
                if active_res['cluster_id'] != plan['cluster_id'] or active_res['conflict_group'] != plan['conflict_group']:
                    raise store_mod.RiskInvariantError(
                        f'cannot fill plan {plan_id}: active reservation metadata mismatch '
                        f'(res cluster={active_res["cluster_id"]!r}/cg={active_res["conflict_group"]!r} vs '
                        f'plan cluster={plan["cluster_id"]!r}/cg={plan["conflict_group"]!r})'
                    )
            pos = conn.execute("SELECT * FROM positions WHERE plan_id=? AND status='OPEN'", (plan_id,)).fetchone()
            if pos is None:
                pos_id = f'simpos-{uuid.uuid4().hex[:16]}'
                is_partial = fill_notional_usd + 1e-6 < target_notional_usd
                new_plan_state = 'SIM_PARTIAL_FILL' if is_partial else 'SIM_POSITION_OPEN'
                conn.execute(
                    """
                    INSERT INTO positions (
                        position_id, plan_id, exposure_lineage_id, symbol, direction, status,
                        entry_avg_price, qty_initial, qty_remaining, notional_usd, stop_level,
                        owner_authorized_risk_usd, realized_pnl_usd, realized_loss_usd,
                        incurred_fees_usd, incurred_funding_usd, last_funding_ms,
                        involuntary_risk_breach, opened_ms, closed_ms, epistemic_class, assumptions_json
                    ) VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, 0.0, 0.0, ?, 0.0, ?, 0, ?, NULL, ?, ?)
                    """,
                    (
                        pos_id, plan_id, plan['exposure_lineage_id'], plan['symbol'],
                        plan['direction'] or 'long', fill_price, fill_qty, fill_qty,
                        fill_notional_usd, stop_level, plan['owner_authorized_risk_usd'],
                        fee_usd, now, now, epistemic_class, store_mod._dumps(assumptions),
                    ),
                )
            else:
                pos_id = pos['position_id']
                new_qty = round(pos['qty_remaining'] + fill_qty, 10)
                new_init = round(pos['qty_initial'] + fill_qty, 10)
                new_notional = round(pos['notional_usd'] + fill_notional_usd, 6)
                new_avg = round((pos['entry_avg_price'] * pos['qty_remaining'] + fill_price * fill_qty) / new_qty, 8)
                new_fees = round(pos['incurred_fees_usd'] + fee_usd, 6)
                is_partial = new_notional + 1e-6 < target_notional_usd
                new_plan_state = 'SIM_PARTIAL_FILL' if is_partial else 'SIM_POSITION_OPEN'
                conn.execute(
                    """
                    UPDATE positions SET entry_avg_price=?, qty_initial=?, qty_remaining=?,
                        notional_usd=?, incurred_fees_usd=?, assumptions_json=?
                    WHERE position_id=?
                    """,
                    (new_avg, new_init, new_qty, new_notional, new_fees, store_mod._dumps(assumptions), pos_id),
                )
            conn.execute(
                'UPDATE plans SET state=?, plan_revision=plan_revision+1, profile_tier=?, updated_ms=? WHERE plan_id=?',
                (new_plan_state, 'active', now, plan_id),
            )
            conn.execute(
                'INSERT INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (event_id, plan_id, pos_id, now, 'SIM_FILL', epistemic_class,
                 store_mod._dumps({'fill_price': fill_price, 'fill_qty': fill_qty, 'fee_usd': fee_usd, 'assumptions': assumptions})),
            )
            pos_out = dict(conn.execute('SELECT * FROM positions WHERE position_id=?', (pos_id,)).fetchone())
            return {'status': 'filled', 'plan_state': new_plan_state, 'position': pos_out, 'execution_authorized': False}

    def accrue_funding(
        self,
        *,
        position_id: str,
        settlement_ts_ms: int,
        rate_pct: float,
        mark_price: float,
        cadence_hours: Optional[float] = None,
        cadence_source: Optional[str] = None,
        available_ms: Optional[int] = None,
        source: Optional[str] = None,
        epistemic_class: str = 'hypothetical_simulated_execution',
    ) -> Dict[str, Any]:
        """Book a supplied, qualified settlement once using boundary-time quantity."""
        rate_pct = sem._num(rate_pct)
        mark_price = sem._num(mark_price)
        if (type(settlement_ts_ms) is not int or settlement_ts_ms <= 0 or rate_pct is None
                or mark_price is None or mark_price <= 0
                or (available_ms is not None and
                    (type(available_ms) is not int or available_ms < settlement_ts_ms))):
            return {'status': 'settlement_unqualified', 'execution_authorized': False}
        event_id = f'fund:{position_id}:{settlement_ts_ms}'
        with self.store._tx() as conn:
            if conn.execute('SELECT 1 FROM events WHERE event_id=?', (event_id,)).fetchone():
                return {'status': 'duplicate_ignored', 'event_id': event_id, 'execution_authorized': False}
            pos = conn.execute('SELECT * FROM positions WHERE position_id=?', (position_id,)).fetchone()
            if (pos is None or settlement_ts_ms <= pos['opened_ms']
                    or (pos['closed_ms'] is not None and settlement_ts_ms > pos['closed_ms'])):
                return {'status': 'position_not_held_at_boundary', 'position_id': position_id, 'execution_authorized': False}
            qty = self._quantity_at_funding_boundary(conn, pos, settlement_ts_ms)
            if qty is None or qty <= 0:
                return {'status': 'boundary_quantity_unresolved', 'position_id': position_id, 'execution_authorized': False}
            sign = 1.0 if pos['direction'] == 'long' else -1.0
            funding_cost_usd = round(sign * qty * mark_price * (rate_pct / 100.0), 6)
            if not math.isfinite(funding_cost_usd):
                return {'status': 'settlement_unqualified', 'execution_authorized': False}
            new_funding = round(pos['incurred_funding_usd'] + funding_cost_usd, 6)
            breached = bool(pos['involuntary_risk_breach'] or
                            pos['realized_loss_usd'] + pos['incurred_fees_usd'] + max(0, new_funding)
                            > pos['owner_authorized_risk_usd'] + 1e-6)
            conn.execute(
                'UPDATE positions SET incurred_funding_usd=?, last_funding_ms=?, involuntary_risk_breach=? WHERE position_id=?',
                (new_funding, max(settlement_ts_ms, pos['last_funding_ms'] or 0), int(breached), position_id),
            )
            payload = {
                'rate_pct': rate_pct, 'cadence_hours': cadence_hours,
                'cadence_source': cadence_source or ('supplied' if cadence_hours is not None else 'unknown'),
                'mark_price': mark_price, 'funding_cost_usd': funding_cost_usd, 'boundary_qty': qty,
                'settlement_status': 'verified_zero_booked' if rate_pct == 0 else 'verified_booked',
                'available_ms': available_ms,
                'settlement_source': source or 'caller_qualified_settlement',
            }
            conn.execute(
                'INSERT INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (event_id, pos['plan_id'], position_id, settlement_ts_ms, 'SIM_FUNDING_ACCRUAL',
                 epistemic_class, store_mod._dumps(payload)),
            )
            return {'status': 'accrued', **payload, 'incurred_funding_usd': new_funding, 'execution_authorized': False}

    @staticmethod
    def _quantity_at_funding_boundary(conn, position, settlement_ms):
        rows = conn.execute(
            "SELECT ts_ms,event_type,payload_json FROM events WHERE position_id=? AND event_type IN "
            "('SIM_FILL','SIM_EXIT','SIM_PARTIAL_EXIT') ORDER BY ts_ms,rowid",
            (position['position_id'],),
        )
        qty = None
        last_recorded_qty = None
        for row in rows:
            event = json.loads(row['payload_json'])
            if row['ts_ms'] == settlement_ms:
                return None
            if row['event_type'] == 'SIM_FILL':
                filled = sem._num(event.get('fill_qty'))
                if filled is None or filled <= 0:
                    return None
                last_recorded_qty = filled if last_recorded_qty is None else round(last_recorded_qty + filled, 10)
            else:
                last_recorded_qty = sem._num(event.get('qty_remaining_after'))
                if last_recorded_qty is None or last_recorded_qty < 0:
                    return None
            if row['ts_ms'] < settlement_ms:
                qty = last_recorded_qty
        if last_recorded_qty is not None and last_recorded_qty == position['qty_remaining']:
            return qty
        return None

    def exit_position(
        self,
        *,
        position_id: str,
        event_id: str,
        exit_price: float,
        fraction: float = 1.0,
        reason: str = 'exit',
        is_maker: bool = False,
        maker_bps: float = 2.0,
        taker_bps: float = 5.0,
        slippage_model: str = 'unmeasured_unspecified',
        slippage_bps: float = 0.0,
        sequencing_status: str = 'unambiguous',
        dual_bounds: Optional[Dict[str, float]] = None,
        liquidity_measured: Optional[bool] = None,
        fully_covered: Optional[bool] = None,
        filled_fraction: Optional[float] = None,
        requested_fraction: Optional[float] = None,
        filled_quantity: Optional[float] = None,
        residual_unfilled_notional_usd: Optional[float] = None,
        reference_price_basis: Optional[str] = None,
        ohlc_inferred_only: bool = False,
        legacy_event_ids: Iterable[str] = (),
        epistemic_class: str = 'hypothetical_simulated_execution',
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Idempotently apply partial or full simulated exit.

        Records actual outcome WITHOUT clipping even if adverse execution exceeds
        owner_authorized_risk_usd; involuntary breach NEVER blocks protective exit!
        Enforces exact quantity conservation and explicit liquidity provenance.
        """
        if not (0.0 < fraction <= 1.0):
            raise C05StateError('exit fraction must be in (0, 1]')
        now = store_mod._now_ms() if ts_ms is None else int(ts_ms)
        depth_model = slippage_model in ('l2_depth_vwap', 'l2_depth_partial')
        eff_liq_measured = depth_model if liquidity_measured is None else liquidity_measured is True
        requested = requested_fraction if requested_fraction is not None else fraction
        if not 0 < requested <= 1 or type(fraction) is bool or type(requested) is bool:
            raise C05StateError('invalid requested exit fraction')
        if (liquidity_measured is not None and type(liquidity_measured) is not bool
                or fully_covered is not None and type(fully_covered) is not bool
                or eff_liq_measured != depth_model or depth_model and ohlc_inferred_only):
            raise C05StateError('inconsistent exit liquidity provenance')
        is_partial_depth = slippage_model == 'l2_depth_partial'
        if depth_model:
            if is_partial_depth:
                if (fully_covered is not False or requested_fraction is None or filled_fraction is None
                        or not 0 < filled_fraction < 1 or not fraction < requested
                        or fraction != requested * filled_fraction):
                    raise C05StateError('partial depth requires a supported positive quantity below the request')
            elif fully_covered is not True or fraction != requested or filled_fraction not in (None, 1.0):
                raise C05StateError('full depth requires consistent coverage of the requested quantity')
        elif (fully_covered is True or filled_quantity is not None or fraction != requested
              or fully_covered is False and slippage_model != 'synthetic_fallback'
              or filled_fraction not in (None, 1.0)):
            raise C05StateError('unresolved or contradictory simulated exit provenance')
        execution_coverage = ('measured_partial' if is_partial_depth else 'measured_full' if depth_model
                              else 'estimated_unverified_liquidity')
        check_ids = [str(event_id)] + [str(eid) for eid in (legacy_event_ids or ()) if eid]
        with self.store._tx() as conn:
            for cid in check_ids:
                if conn.execute('SELECT event_id FROM events WHERE event_id=?', (cid,)).fetchone():
                    pos = conn.execute('SELECT * FROM positions WHERE position_id=?', (position_id,)).fetchone()
                    return {'status': 'duplicate_ignored', 'event_id': cid, 'position': dict(pos) if pos else None, 'execution_authorized': False}
            pos = conn.execute("SELECT * FROM positions WHERE position_id=? AND status='OPEN'", (position_id,)).fetchone()
            if pos is None:
                raise C05StateError(f'open position not found: {position_id}')
            q_rem_before = float(pos['qty_remaining'])
            requested_qty = q_rem_before * requested
            if filled_quantity is not None:
                if (type(filled_quantity) is bool or not 0 < filled_quantity <= requested_qty
                        or is_partial_depth != (filled_quantity < requested_qty)
                        or filled_fraction != filled_quantity / requested_qty):
                    raise C05StateError('depth quantity conflicts with exit coverage')
                exit_qty = filled_quantity
            else:
                exit_qty = q_rem_before * fraction
            if fraction < 1.0 and exit_qty >= q_rem_before:
                raise C05StateError('partial exit residual cannot be represented without rounding')
            rem_qty = q_rem_before - exit_qty
            if exit_qty <= 0.0:
                raise C05StateError(f'computed exit_qty must be positive (qty_remaining={q_rem_before}, fraction={fraction})')
            gross_pnl = _signed_pnl(pos['direction'], pos['entry_avg_price'], exit_price, exit_qty)
            fee_bps = maker_bps if is_maker else taker_bps
            exit_fee = round(exit_qty * exit_price * (fee_bps / 10_000.0), 6)
            new_fees = round(pos['incurred_fees_usd'] + exit_fee, 6)
            new_realized_pnl = round(pos['realized_pnl_usd'] + gross_pnl, 6)
            new_realized_loss = round(pos['realized_loss_usd'] + max(0.0, -gross_pnl), 6)
            # Check involuntary risk breach WITHOUT clipping!
            net_realized_outflow = new_realized_loss + new_fees + max(0.0, pos['incurred_funding_usd'])
            breached = 1 if (pos['involuntary_risk_breach'] or net_realized_outflow > pos['owner_authorized_risk_usd'] + 1e-6) else 0
            fully_closed = rem_qty == 0.0
            new_pos_status = 'CLOSED' if fully_closed else 'OPEN'
            new_plan_state = 'SIM_CLOSED' if fully_closed else 'SIM_PARTIAL_EXIT'
            conn.execute(
                """
                UPDATE positions SET qty_remaining=?, status=?, realized_pnl_usd=?, realized_loss_usd=?,
                    incurred_fees_usd=?, involuntary_risk_breach=?, closed_ms=?
                WHERE position_id=?
                """,
                (rem_qty, new_pos_status, new_realized_pnl, new_realized_loss, new_fees, breached, (now if fully_closed else None), position_id),
            )
            conn.execute(
                'UPDATE plans SET state=?, plan_revision=plan_revision+1, updated_ms=? WHERE plan_id=?',
                (new_plan_state, now, pos['plan_id']),
            )
            if fully_closed:
                conn.execute("UPDATE portfolio_reservations SET status='RELEASED', updated_ms=? WHERE plan_id=? AND status='ACTIVE'", (now, pos['plan_id']))
            net_pnl = round(new_realized_pnl - new_fees - pos['incurred_funding_usd'], 6)
            conn.execute(
                'INSERT INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (event_id, pos['plan_id'], position_id, now, 'SIM_EXIT' if fully_closed else 'SIM_PARTIAL_EXIT', epistemic_class,
                 store_mod._dumps({
                     'exit_price': exit_price, 'exit_qty': exit_qty, 'qty_remaining_after': rem_qty,
                     'gross_pnl_usd': gross_pnl,
                     'exit_fee_usd': exit_fee, 'applied_fee_bps': fee_bps, 'net_pnl_usd': net_pnl, 'economic_outcome_status': 'incomplete_funding_or_cost_coverage', 'reason': reason,
                     'slippage_model': slippage_model, 'slippage_bps': slippage_bps,
                     'liquidity_measured': eff_liq_measured,
                     'execution_coverage': execution_coverage,
                     'fully_covered': fully_covered,
                     'filled_fraction': filled_fraction,
                     'requested_exit_fraction_of_position': requested_fraction,
                     'executed_exit_fraction_of_position': exit_qty / q_rem_before,
                     'residual_unfilled_notional_usd': residual_unfilled_notional_usd,
                     'reference_price_basis': reference_price_basis,
                     'ohlc_inferred_only': bool(ohlc_inferred_only),
                     'queue_position_certainty': False,
                     'sequencing_status': sequencing_status, 'dual_bounds': dual_bounds,
                     'involuntary_risk_breach': bool(breached),
                     'fee_source': 'assumed_config', 'verified_account_fees': None,
                 })),
            )
            pos_out = dict(conn.execute('SELECT * FROM positions WHERE position_id=?', (position_id,)).fetchone())
            return {
                'status': 'closed' if fully_closed else 'partial_exit',
                'plan_state': new_plan_state,
                'exit_qty': exit_qty,
                'qty_remaining': rem_qty,
                'net_pnl_usd': net_pnl,
                'economic_outcome_status': 'incomplete_funding_or_cost_coverage',
                'involuntary_risk_breach': bool(breached),
                'sequencing_status': sequencing_status,
                'dual_bounds': dual_bounds,
                'liquidity_measured': eff_liq_measured,
                'execution_coverage': execution_coverage,
                'filled_fraction': filled_fraction,
                'fully_covered': fully_covered,
                'requested_exit_fraction_of_position': requested_fraction,
                'executed_exit_fraction_of_position': exit_qty / q_rem_before,
                'residual_unfilled_notional_usd': residual_unfilled_notional_usd,
                'position': pos_out,
                'execution_authorized': False,
            }


def _bar_bounds(bar: Dict[str, Any], default_step_ms: int = 60_000) -> Tuple[int, int]:
    """Return `(start_ms, end_ms)` for a historical bar, normalizing Binance close_ms (`ct = t + span - 1`)."""
    t_raw = bar.get('t')
    ct_raw = bar.get('ct', bar.get('T'))
    if t_raw is not None and ct_raw is not None:
        s = int(t_raw)
        e = int(ct_raw)
        if e >= s and (e - s + 1) in (60_000, 300_000, 900_000, 3_600_000, 14_400_000, 86_400_000):
            e += 1
        return (s, max(s, e))
    if ct_raw is not None:
        e = int(ct_raw)
        return (max(0, e - default_step_ms), e)
    s = int(t_raw or 0)
    return (s, s + default_step_ms)


def _is_valid_closed_recovery_bar(bar: Dict[str, Any], *, v4_integrity_ok: bool = True) -> bool:
    """Exclude developing/incomplete/quarantined bars (and V4 bars when V4 integrity failed) from definitive replay."""
    if not isinstance(bar, dict):
        return False
    if bar.get('closed') is False:
        return False
    if bar.get('evidence_kind') == 'quote_only':
        return False
    if bar.get('quality') in ('missing', 'unavailable', 'quarantined', 'incomplete', 'partial'):
        return False
    src = str(bar.get('source') or '')
    if not v4_integrity_ok and src.startswith('collector_v4'):
        return False
    return bar.get('h') is not None and bar.get('l') is not None


def assess_interval_coverage(
    bars: Iterable[Dict[str, Any]],
    *,
    start_ms: int,
    end_ms: int,
    v4_integrity_ok: bool = True,
    boundary_tolerance_ms: int = 60_000,
) -> Dict[str, Any]:
    """Assess actual interval-level coverage over `[start_ms, end_ms]` (leading, internal, terminal gaps)."""
    s0, e0 = int(start_ms), int(end_ms)
    if e0 <= s0:
        return {
            'complete': True,
            'coverage_fraction': 1.0,
            'verified_intervals': [[s0, e0]],
            'unresolved_intervals': [],
            'verified_watermark_ms': e0,
            'bar_count': 0,
            'resolutions_ms': [],
            'has_1m_only': False,
        }
    spans: List[Tuple[int, int]] = []
    resolutions = set()
    valid_count = 0
    for b in bars or ():
        if not _is_valid_closed_recovery_bar(b, v4_integrity_ok=v4_integrity_ok):
            continue
        bs, be = _bar_bounds(b)
        if be <= s0 or bs >= e0:
            continue
        valid_count += 1
        resolutions.add(max(1, be - bs))
        spans.append((max(s0, bs), min(e0, be)))
    if not spans:
        return {
            'complete': False,
            'coverage_fraction': 0.0,
            'verified_intervals': [],
            'unresolved_intervals': [[s0, e0]],
            'verified_watermark_ms': s0,
            'bar_count': 0,
            'resolutions_ms': [],
            'has_1m_only': False,
        }
    spans.sort()
    merged: List[List[int]] = [[spans[0][0], spans[0][1]]]
    for bs, be in spans[1:]:
        if bs <= merged[-1][1] + 1000:
            if be > merged[-1][1]:
                merged[-1][1] = be
        else:
            merged.append([bs, be])
    unresolved: List[List[int]] = []
    cursor = s0
    for ms, me in merged:
        if ms > cursor:
            unresolved.append([cursor, ms])
        cursor = max(cursor, me)
    if cursor < e0:
        unresolved.append([cursor, e0])
    material_unresolved: List[List[int]] = [
        [us, ue] for us, ue in unresolved if (ue - us) >= int(boundary_tolerance_ms)
    ]
    covered_ms = sum(me - ms for ms, me in merged)
    total_ms = max(1, e0 - s0)
    cov_frac = round(min(1.0, covered_ms / float(total_ms)), 6)
    if material_unresolved:
        verified_wm = max(s0, min(e0, material_unresolved[0][0]))
    else:
        verified_wm = e0
    return {
        'complete': not material_unresolved,
        'coverage_fraction': cov_frac,
        'verified_intervals': merged,
        'unresolved_intervals': material_unresolved,
        'verified_watermark_ms': verified_wm,
        'bar_count': valid_count,
        'resolutions_ms': sorted(resolutions),
        'has_1m_only': bool(resolutions) and max(resolutions) <= 90_000,
    }


def _bar_has_1m_disambiguation(bar: Dict[str, Any], global_override: Optional[bool]) -> bool:
    """Per-bar mixed-resolution disambiguation check (S4-03 / P3)."""
    if global_override is False:
        return False
    src = str(bar.get('source') or '')
    if src == 'collector_v4_flow':
        return False
    bs, be = _bar_bounds(bar)
    span_ms = be - bs
    if span_ms > 0:
        return span_ms <= 90_000
    return bool(global_override)


def merge_verified_coverage(
    cov: Dict[str, Any],
    prior_spans: Optional[List[List[int]]],
    *,
    start_ms: int,
    end_ms: int,
    boundary_tolerance_ms: int = 60_000,
) -> Dict[str, Any]:
    """Combine newly assessed coverage with previously verified closed spans from the same recovery episode.

    Prevents selective retries from losing already-verified intervals (and re-fetching them) while keeping
    truly uncovered sub-intervals strictly unresolved.
    """
    if not prior_spans:
        return cov
    s0, e0 = int(start_ms), int(end_ms)
    if e0 <= s0:
        return cov
    spans: List[Tuple[int, int]] = []
    for raw in list(prior_spans) + list(cov.get('verified_intervals') or ()):
        if len(raw) < 2:
            continue
        ps, pe = max(s0, int(raw[0])), min(e0, int(raw[1]))
        if pe > ps:
            spans.append((ps, pe))
    if not spans:
        return cov
    spans.sort()
    merged: List[List[int]] = [[spans[0][0], spans[0][1]]]
    for ps, pe in spans[1:]:
        if ps <= merged[-1][1] + 1000:
            merged[-1][1] = max(merged[-1][1], pe)
        else:
            merged.append([ps, pe])
    unresolved: List[List[int]] = []
    cursor = s0
    for ms, me in merged:
        if ms > cursor:
            unresolved.append([cursor, ms])
        cursor = max(cursor, me)
    if cursor < e0:
        unresolved.append([cursor, e0])
    material_unresolved = [[us, ue] for us, ue in unresolved if (ue - us) >= int(boundary_tolerance_ms)]
    covered_ms = sum(me - ms for ms, me in merged)
    cov_frac = round(min(1.0, covered_ms / float(max(1, e0 - s0))), 6)
    verified_wm = max(s0, min(e0, material_unresolved[0][0])) if material_unresolved else e0
    return {
        **cov,
        'complete': not material_unresolved,
        'coverage_fraction': cov_frac,
        'verified_intervals': merged,
        'unresolved_intervals': material_unresolved,
        'verified_watermark_ms': verified_wm,
    }


def _expr_uses_prefix(expr: Any, metrics_map: Dict[str, Dict[str, Any]], prefixes: Tuple[str, ...]) -> bool:
    for mid in ws1.expr_refs(expr):
        m = metrics_map.get(mid)
        if isinstance(m, dict) and str(m.get('capability') or '').startswith(prefixes):
            return True
    return False


def _expr_lanes(expr: Any, metrics_map: Dict[str, Dict[str, Any]]) -> List[str]:
    lanes: List[str] = []
    for mid in ws1.expr_refs(expr):
        m = metrics_map.get(mid)
        if isinstance(m, dict) and m.get('lane') in ws1.LANES:
            ln = str(m['lane'])
            if ln not in lanes:
                lanes.append(ln)
    return lanes


def _extract_live_cmp_threshold(expr: Any, metrics_map: Dict[str, Dict[str, Any]], symbol: str) -> Optional[float]:
    """Extract numeric price threshold from a live-price comparison AST when unambiguous."""
    if not isinstance(expr, dict):
        return None
    if expr.get('kind') == 'cmp':
        m = metrics_map.get(str(expr.get('metric') or ''))
        if isinstance(m, dict) and str(m.get('capability') or '').startswith('live.') and (m.get('symbol') or symbol) == symbol:
            try:
                v = float(expr['value'])
                return v if math.isfinite(v) and v > 0 else None
            except (KeyError, TypeError, ValueError):
                return None
    if expr.get('kind') in ('all', 'any'):
        for ch in expr.get('children') or ():
            val = _extract_live_cmp_threshold(ch, metrics_map, symbol)
            if val is not None:
                return val
    return None


def aggregate_contiguous_closed_bars(
    bars_1m: Iterable[Dict[str, Any]],
    target_lane: str,
    *,
    prior_bars: Optional[Iterable[Dict[str, Any]]] = None,
    v4_integrity_ok: bool = True,
) -> List[Dict[str, Any]]:
    """Aggregate strictly contiguous closed 1m bars into closed higher-TF UTC buckets.

    Never fabricates partial/gapped higher-TF buckets: a bucket is emitted ONLY when
    every constituent 1m bar is present and valid. Merges with optional `prior_bars`.
    """
    span_ms = int(ws1.LANES.get(str(target_lane), 60_000))
    by_open: Dict[int, Dict[str, Any]] = {}
    for pb in prior_bars or ():
        if not _is_valid_closed_recovery_bar(pb, v4_integrity_ok=v4_integrity_ok):
            continue
        bs, be = _bar_bounds(pb, default_step_ms=span_ms)
        by_open[bs] = {**pb, 't': bs, 'ct': be - 1, 'observation_end_ms': be, 'available_ms': be, 'closed': True}
    if span_ms <= 60_000:
        for b in bars_1m or ():
            if not _is_valid_closed_recovery_bar(b, v4_integrity_ok=v4_integrity_ok):
                continue
            bs, be = _bar_bounds(b, default_step_ms=60_000)
            if (be - bs) <= 90_000:
                by_open[bs] = {**b, 't': bs, 'ct': be - 1, 'observation_end_ms': be, 'available_ms': be, 'closed': True}
        return [by_open[k] for k in sorted(by_open.keys())]

    need_mins = max(1, span_ms // 60_000)
    buckets: Dict[int, Dict[int, Dict[str, Any]]] = {}
    for b in bars_1m or ():
        if not _is_valid_closed_recovery_bar(b, v4_integrity_ok=v4_integrity_ok):
            continue
        bs, be = _bar_bounds(b, default_step_ms=60_000)
        if (be - bs) > 90_000:
            # Already a higher-TF bar matching target_lane
            if abs((be - bs) - span_ms) <= 2_000:
                by_open[bs] = {**b, 't': bs, 'ct': be - 1, 'observation_end_ms': be, 'available_ms': be, 'closed': True}
            continue
        b0 = (bs // span_ms) * span_ms
        idx = (bs - b0) // 60_000
        if 0 <= idx < need_mins:
            buckets.setdefault(b0, {})[idx] = b
    for b0, parts in sorted(buckets.items()):
        if len(parts) != need_mins:
            continue  # Incomplete bucket -> never fabricate closed bar!
        ordered = [parts[i] for i in range(need_mins)]
        agg = {
            't': b0,
            'ct': b0 + span_ms - 1,
            'observation_end_ms': b0 + span_ms,
            'available_ms': b0 + span_ms,
            'o': float(ordered[0].get('o', ordered[0].get('c'))),
            'h': max(float(x['h']) for x in ordered),
            'l': min(float(x['l']) for x in ordered),
            'c': float(ordered[-1].get('c', ordered[-1].get('o'))),
            'v': sum(float(x.get('v') or 0.0) for x in ordered),
            'qv': sum(float(x.get('qv') or 0.0) for x in ordered),
            'closed': True,
            'source': 'offline_aggregated_1m',
        }
        if b0 not in by_open:
            by_open[b0] = agg
    return [by_open[k] for k in sorted(by_open.keys())]


class _HistoricalReplayView:
    """Deterministic read-only AST evaluation view for offline recovery replay.

    Enforces closed-bar causality (`observation_end_ms <= t`) and strict step
    contiguity for `consecutive_bars` and `cross`.
    """

    def __init__(
        self,
        *,
        bars_by_sym_lane: Dict[Tuple[str, str], List[Dict[str, Any]]],
        live_price_by_sym: Dict[str, float],
    ):
        self.bars_by_sym_lane = bars_by_sym_lane
        self.live_price_by_sym = live_price_by_sym

    def _closed_bars_at(self, sym: str, lane: str, t: int) -> List[Dict[str, Any]]:
        bars = self.bars_by_sym_lane.get((sym, lane)) or ()
        out: List[Dict[str, Any]] = []
        for b in bars:
            _bs, be = _bar_bounds(b, default_step_ms=int(ws1.LANES.get(lane, 60_000)))
            if be <= t:
                out.append(b)
        return out

    def _bar_field(self, bar: Dict[str, Any], key: str, params: Dict[str, Any]) -> Optional[float]:
        bmap = {'open': 'o', 'high': 'h', 'low': 'l', 'close': 'c', 'quote_volume': 'qv', 'base_volume': 'v', 'trade_count': 'tc'}
        bk = bmap.get(key)
        if bk and bar.get(bk) is not None:
            return float(bar[bk])
        if key in ('taker_buy_share', 'taker_delta'):
            basis = params.get('basis', 'quote')
            tot_k, buy_k = ('qv', 'tq') if basis == 'quote' else ('v', 'tb')
            if bar.get(tot_k) is None or bar.get(buy_k) is None:
                return None
            av, bv = float(bar[tot_k]), float(bar[buy_k])
            return (bv / av if av > 0 else None) if key == 'taker_buy_share' else (2.0 * bv - av)
        return None

    def metric(self, m: Dict[str, Any], t: int) -> Optional[Dict[str, Any]]:
        cap = str(m.get('capability') or '')
        sym = str(m.get('symbol') or '')
        if cap.startswith('live.'):
            px = self.live_price_by_sym.get(sym)
            return {'value': str(px), 'event_ms': t} if px is not None else None
        if cap.startswith('bar.'):
            lane = str(m.get('lane') or '1m')
            key = cap.split('.', 1)[1]
            hist = self._closed_bars_at(sym, lane, t)
            if not hist:
                return None
            val = self._bar_field(hist[-1], key, m.get('params') or {})
            if val is None:
                return None
            _bs, be = _bar_bounds(hist[-1], default_step_ms=int(ws1.LANES.get(lane, 60_000)))
            return {'value': str(val), 'event_ms': be}
        return None

    value = metric

    def consecutive_bars(self, m: Dict[str, Any], t: int, op: str, val: str, count: int) -> Optional[bool]:
        cap = str(m.get('capability') or '')
        if not cap.startswith('bar.'):
            return None
        sym = str(m.get('symbol') or '')
        lane = str(m.get('lane') or '1m')
        step = int(ws1.LANES.get(lane, 60_000))
        key = cap.split('.', 1)[1]
        hist = self._closed_bars_at(sym, lane, t)
        if len(hist) < count:
            return None
        tail = hist[-count:]
        for prev_b, cur_b in zip(tail, tail[1:]):
            if int(cur_b['t']) - int(prev_b['t']) != step:
                return None
        target = Decimal(val)
        fn = engine.OPS[op]
        for b in tail:
            fv = self._bar_field(b, key, m.get('params') or {})
            if fv is None:
                return None
            if not fn(Decimal(str(fv)), target):
                return False
        return True

    def cross(self, m: Dict[str, Any], t: int, direction: str, level: str) -> Optional[bool]:
        cap = str(m.get('capability') or '')
        if not cap.startswith('bar.'):
            return None
        sym = str(m.get('symbol') or '')
        lane = str(m.get('lane') or '1m')
        step = int(ws1.LANES.get(lane, 60_000))
        key = cap.split('.', 1)[1]
        hist = self._closed_bars_at(sym, lane, t)
        if len(hist) < 2:
            return None
        prev_b, cur_b = hist[-2], hist[-1]
        if int(cur_b['t']) - int(prev_b['t']) != step:
            return None
        va = self._bar_field(prev_b, key, m.get('params') or {})
        vb = self._bar_field(cur_b, key, m.get('params') or {})
        if va is None or vb is None:
            return None
        a, b, x = Decimal(str(va)), Decimal(str(vb)), Decimal(level)
        return (a <= x < b) if direction == 'above' else (a >= x > b)


def _adverse_offline_stop_price(direction: str, stop_lv: float, bar: Dict[str, Any], slippage_bps: float) -> Tuple[float, bool]:
    """Compute conservative gap-through + adverse slippage stop fill price on a historical bar."""
    open_raw = bar.get('o')
    open_px = float(open_raw) if (open_raw is not None and not isinstance(open_raw, bool)) else None
    gapped = False
    if direction == 'long':
        if open_px is not None and open_px < stop_lv:
            base_px = open_px
            gapped = True
        else:
            base_px = stop_lv
        fill_px = base_px * (1.0 - max(0.0, slippage_bps) / 10_000.0)
    else:
        if open_px is not None and open_px > stop_lv:
            base_px = open_px
            gapped = True
        else:
            base_px = stop_lv
        fill_px = base_px * (1.0 + max(0.0, slippage_bps) / 10_000.0)
    return round(fill_px, 8), gapped


def _adverse_offline_exit_price(direction: str, ref_price: float, slippage_bps: float) -> float:
    bps = max(0.0, float(slippage_bps))
    px = ref_price * (1.0 - bps / 10_000.0) if direction == 'long' else ref_price * (1.0 + bps / 10_000.0)
    return round(px, 8)


def _funding_boundaries(schedule, start_ms, end_ms):
    """Report announced or projected settlements while the gap position could be open."""
    if not schedule or end_ms <= start_ms:
        return [], None, 0
    anchor = schedule.get('next_funding_time_ms')
    observed = schedule.get('observation_end_ms')
    available = schedule.get('available_ms')
    if not all(type(v) is int for v in (anchor, observed, available)):
        return [], None, 0
    if not 0 < observed <= available <= start_ms or anchor <= observed:
        return [], None, 0
    cadence = sem._num(schedule.get('cadence_hours'))
    basis = schedule.get('cadence_source')
    step = round(cadence * 3_600_000) if cadence is not None and 0 < cadence <= 24 else 0
    if step <= 0 or anchor - observed > step or basis not in ('verified_from_fundingInfo', 'inferred_from_fundingRate_history'):
        if start_ms < anchor <= end_ms:
            return [anchor], 'announced_boundary_only', 1
        return [], ('announced_next_after_gap' if anchor > end_ms else None), 0
    first = anchor if anchor > start_ms else anchor + (1 + (start_ms - anchor) // step) * step
    count = max(0, 1 + (end_ms - first) // step)
    # Retain a bounded diagnostic list while reporting the full denominator.
    return [first + i * step for i in range(min(count, 512))], basis, count


def _qualified_funding_events(rows, start_ms, end_ms):
    """Reduce caller-qualified settlements, excluding future, incomplete and conflicting rows."""
    events = {}
    conflicted = set()
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        ts = row.get('settlement_ts_ms')
        available = row.get('available_ms', ts)
        rate = sem._num(row.get('rate_pct'))
        mark = sem._num(row.get('mark_price'))
        if not (type(ts) is int and type(available) is int and start_ms < ts <= available <= end_ms):
            continue
        if rate is None or mark is None or mark <= 0.0:
            continue
        if ts in events and (events[ts]['rate_pct'], events[ts]['mark_price']) != (rate, mark):
            conflicted.add(ts)
        events[ts] = {**row, 'rate_pct': rate, 'mark_price': mark}
    return {ts: row for ts, row in events.items() if ts not in conflicted}


def record_retired_recovery_intervals(store, intervals, *, gap_start_ms, now_ms):
    """Record unresolved evidence when exposure no longer requires active recovery."""
    if not intervals:
        return
    archive = dict(store.get_meta('historical_recovery_gaps') or {})
    key = f'gap:{gap_start_ms}'
    prior = archive.get(key) or {}
    by_symbol = dict(prior.get('unresolved_by_symbol') or {})
    for symbol, ranges in intervals.items():
        bounds = sorted({tuple(iv) for iv in (*by_symbol.get(symbol, []), *ranges)})
        merged = []
        for start, end in bounds:
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        by_symbol[symbol] = merged
    archive[key] = {
        'status': 'closed_unverified',
        'gap_start_ms': gap_start_ms,
        'recorded_ms': prior.get('recorded_ms', now_ms),
        'unresolved_by_symbol': by_symbol,
        'epistemic_class': 'retrospective_offline_reconstruction',
    }
    store.set_meta('historical_recovery_gaps', archive, ts_ms=now_ms)


def recover_offline_gap(
    store: C05StateStore,
    *,
    last_seen_ms: int,
    now_ms: int,
    bars_by_symbol: Dict[str, List[Dict[str, Any]]],
    v4_integrity_ok: bool = True,
    btc_eth_move_bps: Optional[float] = None,
    btc_eth_shock_threshold_bps: float = 200.0,
    has_1m_disambiguation: Optional[bool] = None,
    benchmark_coverage: Optional[Dict[str, Dict[str, Any]]] = None,
    prior_verified_intervals: Optional[Dict[str, List[List[int]]]] = None,
    bars_by_symbol_lane: Optional[Dict[Tuple[str, str], List[Dict[str, Any]]]] = None,
    funding_events_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    funding_schedule_by_symbol: Optional[Dict[str, Dict[str, Any]]] = None,
    funding_schedule_by_position: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Laptop shutdown & disconnect recovery with strategy-faithful replay & watermark integrity.

    1. Assesses leading, internal, and terminal coverage per affected symbol using closed valid bars only.
    2. Replays authored strategy rules chronologically via shared semantics (`PARTIAL_EXIT`, `REDUCE`,
       `MOVE_PROTECTION` atomically, `EXIT`, `TIME_STOP`, final destination, gap-through stops,
       closed-bar invalidation, open-position invalidation policy, and effective reassessment schedules).
    3. Preserves intrabar stop/target ambiguity even inside a single 1m bar (`ambiguous_intrabar` + `dual_bounds`).
    4. NEVER silently advances `last_seen_ms` / `recovery_watermark_ms` past unresolved gaps;
       persists unresolved intervals durably and separates `live_observation_cursor_ms`.
    5. Idempotent across repeated restarts via shared deterministic rule event IDs.
    """
    if now_ms < last_seen_ms:
        raise C05StateError('now_ms precedes last_seen_ms')
    shadow = ShadowExecutionEngine(store)
    epistemic = 'retrospective_offline_reconstruction'
    outcomes: List[Dict[str, Any]] = []
    tier3_wake_plan_ids: List[str] = []
    missed_discretionary: List[Dict[str, Any]] = []
    coverage_by_symbol: Dict[str, Dict[str, Any]] = {}
    unresolved_by_symbol: Dict[str, List[List[int]]] = {}
    evidence_uncertainty: List[str] = []
    funding_coverage: Dict[str, Dict[str, Any]] = {}
    if not v4_integrity_ok:
        evidence_uncertainty.append('collector_v4_integrity_failed_v4_bars_excluded')

    open_positions = store.list_positions(status='OPEN')
    pre_entry_plans = store.list_plans(states=('ARMED', 'CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED'))
    affected_syms = sorted({p['symbol'] for p in open_positions} | {p['symbol'] for p in pre_entry_plans})

    valid_bars_by_symbol: Dict[str, List[Dict[str, Any]]] = {}
    for sym in affected_syms:
        raw_bars = [
            b for b in (bars_by_symbol.get(sym) or ())
            if _is_valid_closed_recovery_bar(b, v4_integrity_ok=v4_integrity_ok)
        ]
        seen_keys = {}
        for b in raw_bars:
            bs, be = _bar_bounds(b)
            if be <= last_seen_ms or bs > now_ms:
                continue
            k = (bs, be)
            prev = seen_keys.get(k)
            if prev is None or (str(prev.get('source', '')).startswith('collector_v4') and not str(b.get('source', '')).startswith('collector_v4')):
                seen_keys[k] = b
        ordered_bars = [seen_keys[k] for k in sorted(seen_keys.keys())]
        valid_bars_by_symbol[sym] = ordered_bars
        cov = assess_interval_coverage(ordered_bars, start_ms=last_seen_ms, end_ms=now_ms, v4_integrity_ok=v4_integrity_ok)
        if prior_verified_intervals and prior_verified_intervals.get(sym):
            cov = merge_verified_coverage(
                cov, prior_verified_intervals[sym], start_ms=last_seen_ms, end_ms=now_ms,
            )
        coverage_by_symbol[sym] = cov
        if cov['unresolved_intervals']:
            unresolved_by_symbol[sym] = cov['unresolved_intervals']

    # Build contiguous closed higher-TF bars per (symbol, lane) needed by active plans
    replay_bars_by_sym_lane: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    needed_sym_lanes: set = set()
    for pos in open_positions:
        pr = store.get_plan(pos['plan_id'])
        if pr:
            for m in (pr['plan'].get('metrics') or ()):
                if isinstance(m, dict) and m.get('lane') in ws1.LANES:
                    needed_sym_lanes.add((str(m.get('symbol') or pos['symbol']), str(m['lane'])))
    for pr in pre_entry_plans:
        for m in (pr['plan'].get('metrics') or ()):
            if isinstance(m, dict) and m.get('lane') in ws1.LANES:
                needed_sym_lanes.add((str(m.get('symbol') or pr['symbol']), str(m['lane'])))
    if bars_by_symbol_lane:
        for k in bars_by_symbol_lane.keys():
            needed_sym_lanes.add((str(k[0]), str(k[1])))
    for sym, lane in sorted(needed_sym_lanes):
        prior = (bars_by_symbol_lane or {}).get((sym, lane))
        replay_bars_by_sym_lane[(sym, lane)] = aggregate_contiguous_closed_bars(
            valid_bars_by_symbol.get(sym) or bars_by_symbol.get(sym) or (),
            lane,
            prior_bars=prior,
            v4_integrity_ok=v4_integrity_ok,
        )

    def _event_already_applied(ev_ids: Iterable[str]) -> bool:
        with store._ro() as conn:
            for eid in ev_ids:
                if conn.execute('SELECT 1 FROM events WHERE event_id=?', (eid,)).fetchone() is not None:
                    return True
        return False

    # 1. Restore & replay OPEN positions first (decision-critical priority!)
    for pos_init in open_positions:
        pid = pos_init['plan_id']
        prec = store.get_plan(pid)
        if prec is None:
            continue
        pos: Optional[Dict[str, Any]] = store.get_open_position(pid) or pos_init
        sym = pos['symbol']
        plan = prec['plan']
        sat = plan.get('stops_and_targets') or {}
        fees = sem.resolve_plan_fee_and_slippage(plan)
        synth_bps = fees['synthetic_slippage_bps']
        metrics_map = {m['id']: m for m in (plan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
        mgmt_rules = list(plan.get('management_rules') or ())
        has_explicit_exit_rules = any(
            isinstance(mr, dict) and mr.get('action') in ('PARTIAL_EXIT', 'REDUCE', 'EXIT')
            for mr in mgmt_rules
        )
        targets = [float(t) for t in (sat.get('target_levels') or ()) if sem._num(t) is not None]
        final_tgt_lv = targets[-1] if targets else None

        funding_start = max(last_seen_ms, int(pos['opened_ms']))
        funding_seen = max(funding_start, int(pos.get('last_funding_ms') or 0))
        funding_covered_until = funding_start
        funding_end = now_ms
        fund_events = _qualified_funding_events(
            (funding_events_by_symbol or {}).get(sym), funding_seen, now_ms,
        )
        accrued_funding = set()

        bars = valid_bars_by_symbol.get(sym) or []
        closed_in_gap = False
        last_bar_close: Optional[float] = None
        for bar in bars:
            if pos is None or pos.get('status') != 'OPEN':
                closed_in_gap = True
                break
            bs, be = _bar_bounds(bar)
            bts = int(bar.get('ct', bar.get('T', bar.get('t'))))
            if be <= int(pos['opened_ms']):
                continue
            if bs < int(pos['opened_ms']) < be:
                evidence_uncertainty.append(f'bar_straddles_position_open:{sym}:{bs}')
                continue
            last_bar_close = float(bar.get('c', bar.get('o', pos['entry_avg_price'])))
            funding_end = min(be, now_ms)
            if be <= now_ms and bs <= funding_covered_until:
                funding_covered_until = max(funding_covered_until, be)

            prec = store.get_plan(pid) or prec
            plan = prec['plan']
            sat = plan.get('stops_and_targets') or {}
            stop_lv = pos.get('stop_level') or sat.get('stop_level') or sat.get('invalidation_level')
            direction = pos['direction']
            bar_1m = _bar_has_1m_disambiguation(bar, has_1m_disambiguation)
            hi, lo = float(bar['h']), float(bar['l'])
            fav_px = hi if direction == 'long' else lo
            hit_stop = (
                stop_lv is not None
                and ((lo <= float(stop_lv)) if direction == 'long' else (hi >= float(stop_lv)))
            )

            # Determine which authored management rules trigger on this bar
            view_fav = _HistoricalReplayView(bars_by_sym_lane=replay_bars_by_sym_lane, live_price_by_sym={sym: fav_px})
            triggered_rules: List[Tuple[Dict[str, Any], Optional[float]]] = []
            for mr in mgmt_rules:
                if not isinstance(mr, dict) or mr.get('when') is None:
                    continue
                act = mr.get('action')
                rid = str(mr.get('id') or '')
                if act in ('PARTIAL_EXIT', 'REDUCE', 'EXIT', 'TIME_STOP'):
                    if _event_already_applied((f'mgmt_exit:{pos["position_id"]}:{rid}', f't1mgmt:{pos["position_id"]}:{rid}')):
                        continue
                elif act == 'MOVE_PROTECTION':
                    if _event_already_applied((f'mgmt_move:{pos["position_id"]}:{rid}', f't1move:{pos["position_id"]}:{rid}')):
                        continue
                when_expr = mr['when']
                if _expr_uses_prefix(when_expr, metrics_map, ('live.',)):
                    if engine.eval_expr(when_expr, metrics_map, view_fav, be) is True:
                        thr = _extract_live_cmp_threshold(when_expr, metrics_map, sym)
                        # Strict trade-through check for target-style live rule if price barely equaled level?
                        # Note: management_rules use market/synthetic exits on threshold touch/cross matching Tier1Worker.
                        triggered_rules.append((mr, thr))
                else:
                    if engine.eval_expr(when_expr, metrics_map, view_fav, be) is True:
                        triggered_rules.append((mr, last_bar_close))

            # Fallback final target check (applies when no explicit EXIT rule covers it, or legacy single-target plans)
            hit_fallback_target = (
                final_tgt_lv is not None
                and ((hi >= final_tgt_lv) if direction == 'long' else (lo <= final_tgt_lv))
                and not any(mr.get('action') == 'EXIT' for mr, _ in triggered_rules)
                and (not has_explicit_exit_rules or final_tgt_lv is not None)
            )
            # If explicit management_rules exist and a PARTIAL_EXIT is still pending below final_tgt, only treat
            # final_tgt as hit when price actually reached final_tgt_lv!
            profitable_exit_triggered = any(
                mr.get('action') in ('PARTIAL_EXIT', 'REDUCE', 'EXIT') for mr, _ in triggered_rules
            ) or hit_fallback_target

            # A. Stop + Target/Exit touched inside the SAME bar -> conservative ambiguous_intrabar!
            if hit_stop and profitable_exit_triggered and stop_lv is not None:
                comp_tgt = (
                    next((thr for mr, thr in triggered_rules if mr.get('action') in ('PARTIAL_EXIT', 'REDUCE', 'EXIT') and thr is not None), None)
                    or final_tgt_lv
                    or last_bar_close
                )
                amb = check_intrabar_ambiguity(
                    direction=direction,
                    bar=bar,
                    stop_level=float(stop_lv),
                    target_level=float(comp_tgt),
                    qty=pos['qty_remaining'],
                    entry_price=pos['entry_avg_price'],
                    has_1m_disambiguation=bar_1m,
                    sub_bar_disambiguated=False,
                )
                stop_fill_px, gapped = _adverse_offline_stop_price(direction, float(stop_lv), bar, synth_bps)
                res = shadow.exit_position(
                    position_id=pos['position_id'],
                    event_id=f'offline_exit:{pos["position_id"]}:{bts}',
                    exit_price=stop_fill_px,
                    fraction=1.0,
                    reason=f'offline_recovery:{amb["sequencing_status"]}',
                    maker_bps=fees['maker_bps'],
                    taker_bps=fees['taker_bps'],
                    slippage_model='synthetic_fallback',
                    slippage_bps=synth_bps,
                    liquidity_measured=False,
                    fully_covered=False,
                    reference_price_basis='ohlc_gap_open_adverse' if gapped else 'ohlc_stop_adverse',
                    ohlc_inferred_only=True,
                    sequencing_status=amb['sequencing_status'],
                    dual_bounds=amb.get('dual_bounds'),
                    epistemic_class=epistemic,
                    ts_ms=bts,
                )
                outcomes.append({
                    'plan_id': pid, 'position_id': pos['position_id'], 'outcome': res['status'],
                    'sequencing_status': amb['sequencing_status'], 'dual_bounds': amb.get('dual_bounds'),
                    'bar_has_1m_disambiguation': bar_1m, 'gap_through_stop': gapped,
                    'epistemic_class': epistemic,
                })
                pos = None
                closed_in_gap = True
                break

            # B. Unambiguous stop hit (no target hit on this bar)
            if hit_stop and stop_lv is not None:
                stop_fill_px, gapped = _adverse_offline_stop_price(direction, float(stop_lv), bar, synth_bps)
                res = shadow.exit_position(
                    position_id=pos['position_id'],
                    event_id=f'offline_stop:{pos["position_id"]}:{bts}',
                    exit_price=stop_fill_px,
                    fraction=1.0,
                    reason='offline_recovery:stop_hit',
                    maker_bps=fees['maker_bps'],
                    taker_bps=fees['taker_bps'],
                    slippage_model='synthetic_fallback',
                    slippage_bps=synth_bps,
                    liquidity_measured=False,
                    fully_covered=False,
                    reference_price_basis='ohlc_gap_open_adverse' if gapped else 'ohlc_stop_adverse',
                    ohlc_inferred_only=True,
                    sequencing_status='unambiguous_stop',
                    epistemic_class=epistemic,
                    ts_ms=bts,
                )
                outcomes.append({
                    'plan_id': pid, 'position_id': pos['position_id'], 'outcome': 'closed_stop',
                    'sequencing_status': 'unambiguous_stop', 'bar_has_1m_disambiguation': bar_1m,
                    'gap_through_stop': gapped, 'epistemic_class': epistemic,
                })
                pos = None
                closed_in_gap = True
                break

            # C. Execute triggered authored management_rules atomically in authored order
            if triggered_rules:
                with store.atomic():
                    for mr, thr_px in triggered_rules:
                        if pos is None or pos.get('status') != 'OPEN':
                            break
                        act = mr['action']
                        rid = str(mr.get('id') or '')
                        if act in ('PARTIAL_EXIT', 'REDUCE', 'EXIT', 'TIME_STOP'):
                            if act in ('EXIT', 'TIME_STOP'):
                                frac = 1.0
                            else:
                                raw_frac = float(mr.get('fraction', 0.5))
                                if str(mr.get('quantity_basis') or 'remaining').lower() == 'initial':
                                    target_qty = float(pos['qty_initial']) * raw_frac
                                    frac = min(1.0, target_qty / max(1e-12, float(pos['qty_remaining'])))
                                else:
                                    frac = raw_frac
                            ref_px = float(thr_px) if (thr_px is not None and act != 'TIME_STOP') else last_bar_close
                            exit_px = _adverse_offline_exit_price(direction, ref_px, synth_bps)
                            res = shadow.exit_position(
                                position_id=pos['position_id'],
                                event_id=f'mgmt_exit:{pos["position_id"]}:{rid}',
                                legacy_event_ids=(f't1mgmt:{pos["position_id"]}:{rid}',),
                                exit_price=exit_px,
                                fraction=frac,
                                reason=f'offline_recovery:mgmt:{rid}',
                                maker_bps=fees['maker_bps'],
                                taker_bps=fees['taker_bps'],
                                slippage_model='synthetic_fallback',
                                slippage_bps=synth_bps,
                                liquidity_measured=False,
                                fully_covered=False,
                                reference_price_basis='ohlc_rule_trigger_adverse',
                                ohlc_inferred_only=True,
                                sequencing_status='unambiguous_target' if act != 'TIME_STOP' else 'unambiguous_time_stop',
                                epistemic_class=epistemic,
                                ts_ms=bts,
                            )
                            if res.get('status') != 'duplicate_ignored':
                                outcomes.append({
                                    'plan_id': pid, 'position_id': pos['position_id'], 'rule_id': rid,
                                    'action': act, 'outcome': res['status'], 'exit_qty': res.get('exit_qty'),
                                    'qty_remaining': res.get('qty_remaining'),
                                    'sequencing_status': 'unambiguous_target' if act != 'TIME_STOP' else 'unambiguous_time_stop',
                                    'bar_has_1m_disambiguation': bar_1m, 'epistemic_class': epistemic,
                                })
                            if res.get('status') == 'closed':
                                pos = None
                                closed_in_gap = True
                                break
                            prec = store.get_plan(pid) or prec
                            pos = store.get_open_position(pid)
                        elif act == 'MOVE_PROTECTION':
                            new_stop = sem.compute_move_protection_stop(plan, pos, mr)
                            if new_stop is not None:
                                mres = store.apply_move_protection_atomic(
                                    pid,
                                    position_id=pos['position_id'],
                                    event_id=f'mgmt_move:{pos["position_id"]}:{rid}',
                                    legacy_event_ids=(f't1move:{pos["position_id"]}:{rid}',),
                                    new_stop_level=new_stop,
                                    reason=f'offline_recovery:mgmt:{rid}',
                                    expected_revision=prec['plan_revision'],
                                    epistemic_class=epistemic,
                                    rule_id=rid,
                                    ts_ms=bts,
                                )
                                if mres.get('applied'):
                                    prec = mres['plan'] or prec
                                    pos = mres['position'] or pos
                                    plan = prec['plan']
                                    sat = plan.get('stops_and_targets') or {}
                                    outcomes.append({
                                        'plan_id': pid, 'position_id': pos['position_id'], 'rule_id': rid,
                                        'action': 'MOVE_PROTECTION', 'outcome': 'stop_moved',
                                        'new_stop_level': new_stop, 'epistemic_class': epistemic,
                                    })
                                    # Check if the SAME bar ALSO touched the newly moved stop (within-bar order unknown)
                                    touched_new_stop = (lo <= new_stop) if direction == 'long' else (hi >= new_stop)
                                    if touched_new_stop:
                                        evidence_uncertainty.append(f'ambiguous_intrabar_post_partial:{pos["position_id"]}:{bts}')
                        elif act == 'REASSESS':
                            tier3_wake_plan_ids.append(pid)
                            missed_discretionary.append({'plan_id': pid, 'reason': f'mgmt_reassess_triggered_offline:{rid}'})
                if closed_in_gap:
                    break

            # D. Fallback final destination target (when not already exited by management rules)
            if pos is not None and hit_fallback_target and final_tgt_lv is not None:
                exit_px = _adverse_offline_exit_price(direction, float(final_tgt_lv), synth_bps)
                res = shadow.exit_position(
                    position_id=pos['position_id'],
                    event_id=f'offline_exit:{pos["position_id"]}:{bts}',
                    exit_price=exit_px,
                    fraction=1.0,
                    reason='offline_recovery:unambiguous_target',
                    maker_bps=fees['maker_bps'],
                    taker_bps=fees['taker_bps'],
                    slippage_model='synthetic_fallback',
                    slippage_bps=synth_bps,
                    liquidity_measured=False,
                    fully_covered=False,
                    reference_price_basis='ohlc_target_adverse',
                    ohlc_inferred_only=True,
                    sequencing_status='unambiguous_target',
                    epistemic_class=epistemic,
                    ts_ms=bts,
                )
                outcomes.append({
                    'plan_id': pid, 'position_id': pos['position_id'], 'outcome': res['status'],
                    'sequencing_status': 'unambiguous_target', 'bar_has_1m_disambiguation': bar_1m,
                    'epistemic_class': epistemic,
                })
                pos = None
                closed_in_gap = True
                break

            # E. Open-position invalidation_expr policy (WP1.5: explicit reassess | deterministic_exit | pre_entry_only)
            if pos is not None and plan.get('invalidation_expr') is not None:
                wa = plan.get('worker_autonomy') or {}
                inv_policy = str(
                    wa.get('open_position_invalidation_policy')
                    or sat.get('open_position_invalidation_policy')
                    or 'reassess'
                ).lower()
                if inv_policy != 'pre_entry_only':
                    inv_expr = plan['invalidation_expr']
                    inv_view = _HistoricalReplayView(bars_by_sym_lane=replay_bars_by_sym_lane, live_price_by_sym={sym: last_bar_close})
                    if engine.eval_expr(inv_expr, metrics_map, inv_view, be) is True:
                        if inv_policy == 'deterministic_exit':
                            exit_px = _adverse_offline_exit_price(direction, last_bar_close, synth_bps)
                            res = shadow.exit_position(
                                position_id=pos['position_id'],
                                event_id=f'offline_openinv:{pos["position_id"]}:{bts}',
                                exit_price=exit_px,
                                fraction=1.0,
                                reason='offline_recovery:open_position_invalidation_exit',
                                maker_bps=fees['maker_bps'],
                                taker_bps=fees['taker_bps'],
                                slippage_model='synthetic_fallback',
                                slippage_bps=synth_bps,
                                liquidity_measured=False,
                                fully_covered=False,
                                reference_price_basis='ohlc_close_adverse',
                                ohlc_inferred_only=True,
                                sequencing_status='unambiguous_invalidation',
                                epistemic_class=epistemic,
                                ts_ms=bts,
                            )
                            outcomes.append({
                                'plan_id': pid, 'position_id': pos['position_id'],
                                'outcome': 'closed_open_invalidation', 'epistemic_class': epistemic,
                            })
                            pos = None
                            closed_in_gap = True
                            break
                        else:
                            tier3_wake_plan_ids.append(pid)
                            missed_discretionary.append({'plan_id': pid, 'reason': 'open_position_invalidation_expr_triggered_offline'})

            # Book only at a known boundary after processing the preceding
            # half-open bar. We cannot infer quantity between OHLC observations.
            event = fund_events.get(be)
            if event is not None and be <= funding_covered_until and pos is not None:
                result = shadow.accrue_funding(
                    position_id=pos_init['position_id'], settlement_ts_ms=be,
                    rate_pct=event['rate_pct'], mark_price=event['mark_price'],
                    cadence_hours=event.get('cadence_hours'), cadence_source=event.get('cadence_source'),
                    available_ms=event.get('available_ms'), epistemic_class=epistemic,
                )
                if result['status'] in ('accrued', 'duplicate_ignored'):
                    accrued_funding.add(be)
                    pos = store.get_open_position(pid) or pos

        if not closed_in_gap and pos is not None:
            funding_end = now_ms
            prec_cur = store.get_plan(pid) or prec
            eff_sched = sem.evaluate_effective_reassessment_schedule(
                store, prec_cur, now_ms=now_ms, current_price=last_bar_close,
                include_horizon=True, open_position=pos,
            )
            if eff_sched['due']:
                tier3_wake_plan_ids.append(pid)
                missed_discretionary.append({
                    'plan_id': pid,
                    'reason': (
                        'position_management_horizon_passed_offline'
                        if eff_sched['reason'] == 'position_management_horizon_reached'
                        else 'reassessment_deadline_passed_offline'
                    ),
                    'episode_key': eff_sched['episode_key'],
                    'effective_deadline_ts': eff_sched['effective_deadline_ts'],
                })
            if sym in unresolved_by_symbol:
                tier3_wake_plan_ids.append(pid)
                missed_discretionary.append({'plan_id': pid, 'reason': 'incomplete_offline_history_reassess_open_position'})

        schedule = (funding_schedule_by_position or {}).get(pos_init['position_id'])
        if schedule is None:
            schedule = (funding_schedule_by_symbol or {}).get(sym)
        boundaries, funding_basis, boundary_count = _funding_boundaries(schedule, funding_seen, funding_end)
        observed_boundaries = {ts for ts in fund_events if ts <= funding_end}
        missing_funding = sorted((set(boundaries) | observed_boundaries) - accrued_funding)
        if missing_funding or boundary_count > len(boundaries):
            evidence_uncertainty.append(f'funding_settlement_unverified_offline:{sym}')
        if funding_basis in (None, 'announced_boundary_only') and funding_end > funding_seen:
            evidence_uncertainty.append(f'funding_cadence_or_anchor_unavailable_offline:{sym}')
        funding_coverage[pos_init['position_id']] = {
            'symbol': sym,
            'basis': funding_basis,
            'expected_boundary_count': boundary_count,
            'unverified_boundaries_ms': missing_funding,
            'accrued_settlements_ms': sorted(accrued_funding),
            'boundary_list_truncated': boundary_count > len(boundaries),
        }

    # 2. Replay surviving pre-entry armed plans (closed-bar faithful invalidations & passed entry_expiry_ts)
    for prec in pre_entry_plans:
        pid = prec['plan_id']
        sym = prec['symbol']
        plan = prec['plan']
        clocks = plan.get('clocks') or {}
        sat = plan.get('stops_and_targets') or {}
        inv_lv = sat.get('invalidation_level')
        hard_wick_lv = sat.get('hard_wick_invalidation_level')
        inv_expr = plan.get('invalidation_expr')
        metrics_map = {m['id']: m for m in (plan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
        inv_uses_closed_only = bool(
            inv_expr is not None
            and _expr_uses_prefix(inv_expr, metrics_map, ('bar.', 'math.', 'v4.'))
            and not _expr_uses_prefix(inv_expr, metrics_map, ('live.',))
        )
        inv_lanes = _expr_lanes(inv_expr, metrics_map) if inv_expr is not None else []
        bars = valid_bars_by_symbol.get(sym) or []
        invalidated = False
        last_pre_close: Optional[float] = None
        plan_created_ms = int(prec.get('created_ms') or 0)

        for bar in bars:
            bs, be = _bar_bounds(bar)
            bts = int(bar.get('ct', bar.get('T', bar.get('t'))))
            if be <= plan_created_ms:
                continue
            last_pre_close = float(bar.get('c', bar.get('o', 0.0)))
            breached = False
            breach_reason = f'offline_recovery:invalidation_breached_at_{bts}'
            if inv_uses_closed_only:
                # NEVER let a 1m intrabar wick bypass closed-bar invalidation_expr semantics!
                # Check explicit hard_wick_invalidation_level intrabar only if explicitly authored.
                if hard_wick_lv is not None:
                    hw_hit = (float(bar['l']) <= float(hard_wick_lv)) if prec['direction'] == 'long' else (float(bar['h']) >= float(hard_wick_lv))
                    if hw_hit:
                        breached = True
                        breach_reason = f'offline_recovery:hard_wick_invalidation_breached_at_{bts}'
                if not breached:
                    # Evaluate closed-bar AST only at closed boundaries of the authored lane(s)
                    on_boundary = any((be % int(ws1.LANES[ln])) == 0 for ln in inv_lanes if ln in ws1.LANES) if inv_lanes else True
                    if on_boundary:
                        rview = _HistoricalReplayView(bars_by_sym_lane=replay_bars_by_sym_lane, live_price_by_sym={sym: last_pre_close})
                        if engine.eval_expr(inv_expr, metrics_map, rview, be) is True:
                            breached = True
                            breach_reason = f'offline_recovery:closed_bar_invalidation_at_{bts}'
            else:
                if inv_expr is not None:
                    adv_px = float(bar['l']) if prec['direction'] == 'long' else float(bar['h'])
                    rview = _HistoricalReplayView(bars_by_sym_lane=replay_bars_by_sym_lane, live_price_by_sym={sym: adv_px})
                    if engine.eval_expr(inv_expr, metrics_map, rview, be) is True:
                        breached = True
                        breach_reason = f'offline_recovery:invalidation_expr_at_{bts}'
                if not breached and inv_lv is not None and inv_expr is None:
                    breached = (float(bar['l']) <= float(inv_lv)) if prec['direction'] == 'long' else (float(bar['h']) >= float(inv_lv))
            if breached:
                store.transition_plan(
                    pid, 'INVALIDATED', expected_revision=prec['plan_revision'],
                    reason=breach_reason,
                    epistemic_class=epistemic, event_id=f'offline_inv:{pid}:{bts}', ts_ms=bts,
                )
                outcomes.append({'plan_id': pid, 'outcome': 'INVALIDATED', 'at_ms': bts, 'reason': breach_reason, 'epistemic_class': epistemic})
                invalidated = True
                break
        if invalidated:
            continue
        if inv_uses_closed_only and sym in unresolved_by_symbol:
            evidence_uncertainty.append(f'invalidation_closed_lane_incomplete:{sym}')
        exp_ts = clocks.get('entry_expiry_ts')
        if type(exp_ts) is int and now_ms >= exp_ts:
            store.transition_plan(
                pid, 'EXPIRED_ENTRY', expected_revision=prec['plan_revision'],
                reason='offline_recovery:entry_expiry_passed',
                epistemic_class=epistemic, event_id=f'offline_exp:{pid}:{exp_ts}', ts_ms=exp_ts,
            )
            outcomes.append({'plan_id': pid, 'outcome': 'EXPIRED_ENTRY', 'at_ms': exp_ts, 'epistemic_class': epistemic})
            continue
        eff_pre = sem.evaluate_effective_reassessment_schedule(
            store, prec, now_ms=now_ms, current_price=last_pre_close, include_horizon=False,
        )
        if eff_pre['due']:
            tier3_wake_plan_ids.append(pid)
            missed_discretionary.append({
                'plan_id': pid,
                'reason': 'reassessment_deadline_passed_offline',
                'episode_key': eff_pre['episode_key'],
                'effective_deadline_ts': eff_pre['effective_deadline_ts'],
            })

    # 3. Determine watermark integrity (NEVER advance recovery watermark or last_seen_ms past unresolved gaps!)
    still_active_syms = sorted(
        {p['symbol'] for p in store.list_positions(status='OPEN')}
        | {p['symbol'] for p in store.list_plans(states=('ARMED', 'CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED'))}
    )
    active_unresolved = {s: unresolved_by_symbol[s] for s in still_active_syms if s in unresolved_by_symbol}
    if not affected_syms:
        completeness = 'complete'
        recovery_wm = now_ms
        recovery_outcome = 'no_active_strategies'
        recovery_reason = 'no_active_positions_or_pre_entry_plans'
    elif not active_unresolved and not unresolved_by_symbol and v4_integrity_ok:
        completeness = 'complete'
        recovery_wm = now_ms
        recovery_outcome = 'complete'
        recovery_reason = 'all_affected_intervals_verified'
    elif not active_unresolved and not unresolved_by_symbol and not v4_integrity_ok:
        all_non_v4_complete = all(coverage_by_symbol[s]['complete'] for s in affected_syms)
        if all_non_v4_complete:
            completeness = 'complete_via_native_fallback'
            recovery_wm = now_ms
            recovery_outcome = 'complete_with_v4_outage'
            recovery_reason = 'native_fallback_verified_all_intervals_during_v4_outage'
        else:
            completeness = 'incomplete'
            recovery_wm = min(coverage_by_symbol[s]['verified_watermark_ms'] for s in affected_syms)
            recovery_outcome = 'partial_v4_integrity_failed'
            recovery_reason = 'v4_integrity_failed_without_complete_native_coverage'
    else:
        any_covered = any(
            (coverage_by_symbol[s]['bar_count'] > 0 or bool(coverage_by_symbol[s]['verified_intervals']))
            for s in affected_syms
        )
        completeness = 'partial' if any_covered else 'unavailable'
        recovery_wm = min(coverage_by_symbol[s]['verified_watermark_ms'] for s in affected_syms)
        if not v4_integrity_ok and not any_covered:
            recovery_wm = min(recovery_wm, last_seen_ms)
        recovery_outcome = 'partial_unresolved_gaps' if any_covered else 'unresolved_no_historical_bars'
        recovery_reason = (
            'unresolved_historical_intervals_persisted_for_retry'
            if any_covered
            else 'zero_valid_closed_bars_available_watermark_held'
        )
        evidence_uncertainty.append(f'unresolved_symbols:{",".join(sorted(unresolved_by_symbol.keys()))}')

    bench_cov_incomplete = False
    if isinstance(benchmark_coverage, dict) and benchmark_coverage:
        for bsym, bcov in benchmark_coverage.items():
            if not bcov.get('complete'):
                bench_cov_incomplete = True
                evidence_uncertainty.append(f'benchmark_coverage_incomplete:{bsym}')
    material_market_shock = bool(
        btc_eth_move_bps is not None and abs(btc_eth_move_bps) >= btc_eth_shock_threshold_bps
    )
    incomplete_bench_trigger = bool(
        bench_cov_incomplete and bool(still_active_syms) and (now_ms - last_seen_ms) >= 300_000
    )
    tier2_reason: Optional[str] = (
        'market_shock'
        if material_market_shock
        else ('incomplete_benchmark_coverage' if incomplete_bench_trigger else None)
    )
    tier2_needed = tier2_reason is not None

    with store.atomic():
        previous_unresolved = store.get_meta('unresolved_recovery_intervals') or {}
        retired_unresolved = {
            symbol: intervals for symbol, intervals in previous_unresolved.items()
            if symbol not in coverage_by_symbol and symbol not in still_active_syms
        }
        retired_unresolved.update({
            symbol: intervals for symbol, intervals in unresolved_by_symbol.items()
            if symbol not in still_active_syms
        })
        record_retired_recovery_intervals(
            store, retired_unresolved, gap_start_ms=last_seen_ms, now_ms=now_ms,
        )
        store.set_meta('live_observation_cursor_ms', now_ms, ts_ms=now_ms)
        store.set_meta('recovery_watermark_ms', recovery_wm, ts_ms=now_ms)
        store.set_meta('unresolved_recovery_intervals', active_unresolved, ts_ms=now_ms)
        store.set_meta('last_seen_ms', recovery_wm, ts_ms=now_ms)

    return {
        'schema': 'openbot-c05-offline-recovery-v2',
        'epistemic_class': epistemic,
        'last_seen_ms': last_seen_ms,
        'now_ms': now_ms,
        'gap_ms': now_ms - last_seen_ms,
        'recovery_watermark_ms': recovery_wm,
        'live_observation_cursor_ms': now_ms,
        'coverage_completeness': completeness,
        'verified_intervals': {s: coverage_by_symbol[s]['verified_intervals'] for s in affected_syms},
        'unresolved_intervals': unresolved_by_symbol,
        'active_unresolved_intervals': active_unresolved,
        'retired_unresolved_intervals': retired_unresolved,
        'coverage_by_symbol': coverage_by_symbol,
        'benchmark_coverage': benchmark_coverage or {},
        'evidence_uncertainty': evidence_uncertainty,
        'funding_coverage': funding_coverage,
        'outcome': recovery_outcome,
        'reason': recovery_reason,
        'v4_integrity_ok': bool(v4_integrity_ok),
        'outcomes': outcomes,
        'missed_discretionary_decisions': missed_discretionary,
        'material_market_shock': material_market_shock,
        'benchmark_coverage_incomplete': bench_cov_incomplete,
        'tier2_reason': tier2_reason,
        'tier2_sentinel_check_recommended': tier2_needed,
        'tier3_wake_plan_ids': sorted(set(tier3_wake_plan_ids)),
        'execution_authorized': False,
    }
