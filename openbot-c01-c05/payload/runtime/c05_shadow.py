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

import json
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

import c04_economics as econ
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


def compute_market_fill_price(
    *,
    direction: str,
    is_entry: bool,
    reference_price: float,
    notional_usd: float,
    l2_book: Optional[Dict[str, Any]] = None,
    symbol: str = 'UNKNOWN',
    synthetic_slippage_bps: float = 5.0,
) -> Dict[str, Any]:
    """Compute realistic market/stop fill price via L2 depth VWAP or explicit synthetic fallback."""
    is_buy = (direction == 'long') if is_entry else (direction == 'short')
    if l2_book is not None:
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
                    'fill_confidence': 'l2_measured',
                }
            # Partial L2 depth coverage -> compute partial fraction honestly from observed depth
            filled_notional = float(side.get('achievedNotionalQuote') or 0.0)
            if filled_notional > 0 and vwap is not None and mid > 0:
                fill_px = float(vwap)
                part_bps = ((fill_px - mid) / mid * 10_000.0) if is_buy else ((mid - fill_px) / mid * 10_000.0)
                return {
                    'fill_price': round(fill_px, 8),
                    'slippage_bps': round(max(0.0, part_bps), 4),
                    'slippage_model': 'l2_depth_partial',
                    'fully_covered': False,
                    'filled_fraction': round(min(1.0, float(side.get('coverageRatio') or (filled_notional / notional_usd))), 6),
                    'fill_confidence': 'l2_partial',
                }
    # Explicit synthetic fallback when L2 depth is unavailable
    bps = max(0.0, float(synthetic_slippage_bps))
    fill_px = reference_price * (1.0 + bps / 10_000.0) if is_buy else reference_price * (1.0 - bps / 10_000.0)
    return {
        'fill_price': round(fill_px, 8),
        'slippage_bps': bps,
        'slippage_model': 'synthetic_fallback',
        'fully_covered': True,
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
) -> Dict[str, Any]:
    """Detect intrabar stop/target ambiguity on coarse/recovery bars.

    Never assumes the profitable sequence when both levels are touched without
    1m disambiguation: stamps `ambiguous_intrabar`, applies conservative stop-first
    state, and records dual bounds for evaluation.
    """
    hi, lo = float(bar['h']), float(bar['l'])
    if direction == 'long':
        hit_stop = lo <= stop_level
        hit_target = hi >= target_level
    else:
        hit_stop = hi >= stop_level
        hit_target = lo <= target_level
    if hit_stop and hit_target and not has_1m_disambiguation:
        cons_pnl = _signed_pnl(direction, entry_price, stop_level, qty)
        opt_pnl = _signed_pnl(direction, entry_price, target_level, qty)
        return {
            'sequencing_status': 'ambiguous_intrabar',
            'hit_stop': True,
            'hit_target': True,
            'conservative_exit_price': stop_level,
            'dual_bounds': {
                'conservative_pnl_usd': cons_pnl,
                'optimistic_pnl_usd': opt_pnl,
            },
        }
    if hit_stop:
        return {'sequencing_status': 'unambiguous_stop', 'hit_stop': True, 'hit_target': False, 'conservative_exit_price': stop_level}
    if hit_target:
        return {'sequencing_status': 'unambiguous_target', 'hit_stop': False, 'hit_target': True, 'conservative_exit_price': target_level}
    return {'sequencing_status': 'none_touched', 'hit_stop': False, 'hit_target': False, 'conservative_exit_price': None}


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
                else (plan['state'] in ('ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED'))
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
        epistemic_class: str = 'hypothetical_simulated_execution',
    ) -> Dict[str, Any]:
        """Idempotently accrue cadence-matched funding while position is open.

        Positive funding_usd = paid cost; negative = credit received.
        Never fabricates an assumed 8h cadence when cadence is unavailable.
        """
        event_id = f'fund:{position_id}:{settlement_ts_ms}'
        with self.store._tx() as conn:
            if conn.execute('SELECT event_id FROM events WHERE event_id=?', (event_id,)).fetchone():
                return {'status': 'duplicate_ignored', 'event_id': event_id, 'execution_authorized': False}
            pos = conn.execute("SELECT * FROM positions WHERE position_id=? AND status='OPEN'", (position_id,)).fetchone()
            if pos is None:
                return {'status': 'position_not_open', 'position_id': position_id, 'execution_authorized': False}
            notional = pos['qty_remaining'] * mark_price
            sign = 1.0 if pos['direction'] == 'long' else -1.0
            funding_cost_usd = round(sign * notional * (rate_pct / 100.0), 6)
            new_funding = round(pos['incurred_funding_usd'] + funding_cost_usd, 6)
            conn.execute(
                'UPDATE positions SET incurred_funding_usd=?, last_funding_ms=? WHERE position_id=?',
                (new_funding, settlement_ts_ms, position_id),
            )
            conn.execute(
                'INSERT INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (event_id, pos['plan_id'], position_id, settlement_ts_ms, 'SIM_FUNDING_ACCRUAL', epistemic_class,
                 store_mod._dumps({
                     'rate_pct': rate_pct,
                     'cadence_hours': cadence_hours,
                     'cadence_source': cadence_source or ('supplied' if cadence_hours is not None else 'unknown'),
                     'mark_price': mark_price,
                     'funding_cost_usd': funding_cost_usd,
                 })),
            )
            return {
                'status': 'accrued',
                'funding_cost_usd': funding_cost_usd,
                'incurred_funding_usd': new_funding,
                'cadence_hours': cadence_hours,
                'cadence_source': cadence_source or ('supplied' if cadence_hours is not None else 'unknown'),
                'execution_authorized': False,
            }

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
        slippage_model: str = 'l2_depth_vwap',
        slippage_bps: float = 0.0,
        sequencing_status: str = 'unambiguous',
        dual_bounds: Optional[Dict[str, float]] = None,
        epistemic_class: str = 'hypothetical_simulated_execution',
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Idempotently apply partial or full simulated exit.

        Records actual outcome WITHOUT clipping even if adverse execution exceeds
        owner_authorized_risk_usd; involuntary breach NEVER blocks protective exit!
        """
        if not (0.0 < fraction <= 1.0):
            raise C05StateError('exit fraction must be in (0, 1]')
        now = store_mod._now_ms() if ts_ms is None else int(ts_ms)
        with self.store._tx() as conn:
            if conn.execute('SELECT event_id FROM events WHERE event_id=?', (event_id,)).fetchone():
                pos = conn.execute('SELECT * FROM positions WHERE position_id=?', (position_id,)).fetchone()
                return {'status': 'duplicate_ignored', 'event_id': event_id, 'position': dict(pos) if pos else None, 'execution_authorized': False}
            pos = conn.execute("SELECT * FROM positions WHERE position_id=? AND status='OPEN'", (position_id,)).fetchone()
            if pos is None:
                raise C05StateError(f'open position not found: {position_id}')
            exit_qty = pos['qty_remaining'] if fraction >= 0.999999 else round(pos['qty_remaining'] * fraction, 10)
            rem_qty = round(max(0.0, pos['qty_remaining'] - exit_qty), 10)
            gross_pnl = _signed_pnl(pos['direction'], pos['entry_avg_price'], exit_price, exit_qty)
            fee_bps = maker_bps if is_maker else taker_bps
            exit_fee = round(exit_qty * exit_price * (fee_bps / 10_000.0), 6)
            new_fees = round(pos['incurred_fees_usd'] + exit_fee, 6)
            new_realized_pnl = round(pos['realized_pnl_usd'] + gross_pnl, 6)
            new_realized_loss = round(pos['realized_loss_usd'] + max(0.0, -gross_pnl), 6)
            # Check involuntary risk breach WITHOUT clipping!
            net_realized_outflow = new_realized_loss + new_fees + max(0.0, pos['incurred_funding_usd'])
            breached = 1 if (pos['involuntary_risk_breach'] or net_realized_outflow > pos['owner_authorized_risk_usd'] + 1e-6) else 0
            fully_closed = rem_qty <= 1e-9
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
                     'exit_price': exit_price, 'exit_qty': exit_qty, 'gross_pnl_usd': gross_pnl,
                     'exit_fee_usd': exit_fee, 'net_pnl_usd': net_pnl, 'reason': reason,
                     'slippage_model': slippage_model, 'slippage_bps': slippage_bps,
                     'sequencing_status': sequencing_status, 'dual_bounds': dual_bounds,
                     'involuntary_risk_breach': bool(breached),
                     'fee_source': 'assumed_config', 'verified_account_fees': None,
                 })),
            )
            pos_out = dict(conn.execute('SELECT * FROM positions WHERE position_id=?', (position_id,)).fetchone())
            return {
                'status': 'closed' if fully_closed else 'partial_exit',
                'plan_state': new_plan_state,
                'net_pnl_usd': net_pnl,
                'involuntary_risk_breach': bool(breached),
                'sequencing_status': sequencing_status,
                'dual_bounds': dual_bounds,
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
) -> Dict[str, Any]:
    """Laptop shutdown & disconnect recovery with interval-level coverage & watermark integrity.

    1. Assesses leading, internal, and terminal coverage per affected symbol using closed valid bars only.
    2. Replays ONLY supported deterministic decisions chronologically over `[last_seen_ms, now_ms]`.
    3. Applies per-symbol, per-bar mixed-resolution disambiguation (1m vs 5m/15m coarse bars).
    4. NEVER silently advances `last_seen_ms` / `recovery_watermark_ms` past unresolved gaps;
       persists unresolved intervals durably and separates `live_observation_cursor_ms`.
    5. Idempotent across repeated restarts via deterministic event IDs.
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

    # 1. Restore & replay OPEN positions first (decision-critical priority!)
    for pos in open_positions:
        pid = pos['plan_id']
        prec = store.get_plan(pid)
        if prec is None:
            continue
        sym = pos['symbol']
        sat = (prec['plan'].get('stops_and_targets') or {})
        stop_lv = pos.get('stop_level') or sat.get('stop_level') or sat.get('invalidation_level')
        targets = sat.get('target_levels') or []
        target_lv = float(targets[0]) if targets else None
        bars = valid_bars_by_symbol.get(sym) or []
        closed_in_gap = False
        for bar in bars:
            bts = int(bar.get('ct', bar.get('T', bar.get('t'))))
            bar_1m = _bar_has_1m_disambiguation(bar, has_1m_disambiguation)
            if stop_lv is not None and target_lv is not None:
                amb = check_intrabar_ambiguity(
                    direction=pos['direction'], bar=bar, stop_level=float(stop_lv),
                    target_level=target_lv, qty=pos['qty_remaining'],
                    entry_price=pos['entry_avg_price'],
                    has_1m_disambiguation=bar_1m,
                )
                if amb['hit_stop'] or amb['hit_target']:
                    res = shadow.exit_position(
                        position_id=pos['position_id'],
                        event_id=f'offline_exit:{pos["position_id"]}:{bts}',
                        exit_price=float(amb['conservative_exit_price']),
                        fraction=1.0,
                        reason=f'offline_recovery:{amb["sequencing_status"]}',
                        slippage_model='synthetic_fallback',
                        sequencing_status=amb['sequencing_status'],
                        dual_bounds=amb.get('dual_bounds'),
                        epistemic_class=epistemic,
                        ts_ms=bts,
                    )
                    outcomes.append({
                        'plan_id': pid, 'position_id': pos['position_id'], 'outcome': res['status'],
                        'sequencing_status': amb['sequencing_status'], 'dual_bounds': amb.get('dual_bounds'),
                        'bar_has_1m_disambiguation': bar_1m, 'epistemic_class': epistemic,
                    })
                    closed_in_gap = True
                    break
            elif stop_lv is not None:
                hit = (float(bar['l']) <= float(stop_lv)) if pos['direction'] == 'long' else (float(bar['h']) >= float(stop_lv))
                if hit:
                    res = shadow.exit_position(
                        position_id=pos['position_id'],
                        event_id=f'offline_stop:{pos["position_id"]}:{bts}',
                        exit_price=float(stop_lv),
                        fraction=1.0,
                        reason='offline_recovery:stop_hit',
                        slippage_model='synthetic_fallback',
                        sequencing_status='unambiguous_stop',
                        epistemic_class=epistemic,
                        ts_ms=bts,
                    )
                    outcomes.append({'plan_id': pid, 'position_id': pos['position_id'], 'outcome': 'closed_stop', 'epistemic_class': epistemic})
                    closed_in_gap = True
                    break
        if not closed_in_gap:
            clocks = prec['plan'].get('clocks') or {}
            if clocks.get('position_management_horizon_ts') and now_ms >= clocks['position_management_horizon_ts']:
                tier3_wake_plan_ids.append(pid)
                missed_discretionary.append({'plan_id': pid, 'reason': 'position_management_horizon_passed_offline'})
            elif clocks.get('reassessment_deadline_ts') and now_ms >= clocks['reassessment_deadline_ts']:
                tier3_wake_plan_ids.append(pid)
                missed_discretionary.append({'plan_id': pid, 'reason': 'reassessment_deadline_passed_offline'})
            if sym in unresolved_by_symbol:
                tier3_wake_plan_ids.append(pid)
                missed_discretionary.append({'plan_id': pid, 'reason': 'incomplete_offline_history_reassess_open_position'})

    # 2. Replay surviving pre-entry armed plans (non-resurrectable invalidations & passed entry_expiry_ts)
    for prec in pre_entry_plans:
        pid = prec['plan_id']
        sym = prec['symbol']
        plan = prec['plan']
        clocks = plan.get('clocks') or {}
        inv_lv = (plan.get('stops_and_targets') or {}).get('invalidation_level')
        bars = valid_bars_by_symbol.get(sym) or []
        invalidated = False
        if inv_lv is not None:
            for bar in bars:
                bts = int(bar.get('ct', bar.get('T', bar.get('t'))))
                breached = (float(bar['l']) <= float(inv_lv)) if prec['direction'] == 'long' else (float(bar['h']) >= float(inv_lv))
                if breached:
                    store.transition_plan(
                        pid, 'INVALIDATED', expected_revision=prec['plan_revision'],
                        reason=f'offline_recovery:invalidation_breached_at_{bts}',
                        epistemic_class=epistemic, event_id=f'offline_inv:{pid}:{bts}', ts_ms=bts,
                    )
                    outcomes.append({'plan_id': pid, 'outcome': 'INVALIDATED', 'at_ms': bts, 'epistemic_class': epistemic})
                    invalidated = True
                    break
        if invalidated:
            continue
        exp_ts = clocks.get('entry_expiry_ts')
        if type(exp_ts) is int and now_ms >= exp_ts:
            store.transition_plan(
                pid, 'EXPIRED_ENTRY', expected_revision=prec['plan_revision'],
                reason='offline_recovery:entry_expiry_passed',
                epistemic_class=epistemic, event_id=f'offline_exp:{pid}:{exp_ts}', ts_ms=exp_ts,
            )
            outcomes.append({'plan_id': pid, 'outcome': 'EXPIRED_ENTRY', 'at_ms': exp_ts, 'epistemic_class': epistemic})
            continue
        if clocks.get('reassessment_deadline_ts') and now_ms >= clocks['reassessment_deadline_ts']:
            tier3_wake_plan_ids.append(pid)
            missed_discretionary.append({'plan_id': pid, 'reason': 'reassessment_deadline_passed_offline'})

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

    store.set_meta('live_observation_cursor_ms', now_ms, ts_ms=now_ms)
    store.set_meta('recovery_watermark_ms', recovery_wm, ts_ms=now_ms)
    store.set_meta('unresolved_recovery_intervals', unresolved_by_symbol, ts_ms=now_ms)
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
        'coverage_by_symbol': coverage_by_symbol,
        'benchmark_coverage': benchmark_coverage or {},
        'evidence_uncertainty': evidence_uncertainty,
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
