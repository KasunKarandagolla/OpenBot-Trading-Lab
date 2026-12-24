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
    order_activated_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate passive limit fill realism against an executed bar (high/low/volume).

    - Rejects quote-only updates or missing OHLC bar evidence.
    - Enforces post-activation chronology when `order_activated_ms` is supplied:
      historical bars ending at/before activation or straddling activation cannot
      create retrospective false fills!
    - Buy limit: trade-through requires `low < limit_price`; touch-only is `low == limit_price`.
    - Sell limit: trade-through requires `high > limit_price`; touch-only is `high == limit_price`.
    - Touch-only WITHOUT sufficient volume evidence logs `touched_unfilled`.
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
    vol = float(bar.get('v') or bar.get('qv') or 0.0)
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
    if touched and min_volume_at_level is not None and vol >= min_volume_at_level:
        return {
            'filled': True,
            'fill_status': 'filled_volume_evidence',
            'fill_price': limit_price,
            'fill_confidence': 'simulated_volume_threshold' if is_closed else 'simulated_volume_threshold_developing',
            'bar_closed': is_closed,
            'queue_position_certainty': False,
            'queue_disclosure': 'Traded volume at level supports simulated fill assumption but does not establish actual queue-position certainty.',
        }
    if touched:
        return {
            'filled': False,
            'fill_status': 'touched_unfilled',
            'fill_price': None,
            'fill_confidence': 'touch_only_unfilled',
            'queue_position_certainty': False,
            'queue_disclosure': 'Touch-only without trade-through or level-volume evidence; left unfilled conservatively.',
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


def recover_offline_gap(
    store: C05StateStore,
    *,
    last_seen_ms: int,
    now_ms: int,
    bars_by_symbol: Dict[str, List[Dict[str, Any]]],
    v4_integrity_ok: bool = True,
    btc_eth_move_bps: Optional[float] = None,
    btc_eth_shock_threshold_bps: float = 200.0,
    has_1m_disambiguation: bool = False,
) -> Dict[str, Any]:
    """Laptop shutdown & disconnect recovery (Blueprint §3.5).

    1. Replays ONLY supported deterministic decisions chronologically over `[last_seen_ms, now_ms]`.
    2. Never invents offline LLM consultations; records missed discretionary decisions honestly.
    3. Enforces non-resurrectable invalidations, passed `entry_expiry_ts`, and conservative
       `ambiguous_intrabar` handling with dual bounds.
    4. Stamps all offline-gap outcomes as `retrospective_offline_reconstruction`.
    5. Recommends Tier-2 Sentinel check ONLY if BTC/ETH moved materially beyond threshold,
       and wakes Tier 3 ONLY for surviving plans whose deadlines passed or dependencies shifted.
    """
    if now_ms < last_seen_ms:
        raise C05StateError('now_ms precedes last_seen_ms')
    shadow = ShadowExecutionEngine(store)
    epistemic = 'retrospective_offline_reconstruction'
    outcomes: List[Dict[str, Any]] = []
    tier3_wake_plan_ids: List[str] = []
    missed_discretionary: List[Dict[str, Any]] = []

    # 1. Restore & replay OPEN positions first (decision-critical priority!)
    for pos in store.list_positions(status='OPEN'):
        pid = pos['plan_id']
        prec = store.get_plan(pid)
        if prec is None:
            continue
        sym = pos['symbol']
        sat = (prec['plan'].get('stops_and_targets') or {})
        stop_lv = pos.get('stop_level') or sat.get('stop_level') or sat.get('invalidation_level')
        targets = sat.get('target_levels') or []
        target_lv = float(targets[0]) if targets else None
        bars = sorted(
            [b for b in (bars_by_symbol.get(sym) or ()) if last_seen_ms <= int(b.get('ct', b.get('t', 0))) <= now_ms],
            key=lambda b: int(b.get('ct', b.get('t', 0))),
        )
        closed_in_gap = False
        for bar in bars:
            bts = int(bar.get('ct', bar.get('t')))
            if stop_lv is not None and target_lv is not None:
                amb = check_intrabar_ambiguity(
                    direction=pos['direction'], bar=bar, stop_level=float(stop_lv),
                    target_level=target_lv, qty=pos['qty_remaining'],
                    entry_price=pos['entry_avg_price'],
                    has_1m_disambiguation=has_1m_disambiguation,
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
                    outcomes.append({'plan_id': pid, 'position_id': pos['position_id'], 'outcome': res['status'], 'sequencing_status': amb['sequencing_status'], 'dual_bounds': amb.get('dual_bounds'), 'epistemic_class': epistemic})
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

    # 2. Replay surviving pre-entry armed plans (non-resurrectable invalidations & passed entry_expiry_ts)
    for prec in store.list_plans(states=('ARMED', 'CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED')):
        pid = prec['plan_id']
        sym = prec['symbol']
        plan = prec['plan']
        clocks = plan.get('clocks') or {}
        inv_lv = (plan.get('stops_and_targets') or {}).get('invalidation_level')
        bars = sorted(
            [b for b in (bars_by_symbol.get(sym) or ()) if last_seen_ms <= int(b.get('ct', b.get('t', 0))) <= now_ms],
            key=lambda b: int(b.get('ct', b.get('t', 0))),
        )
        invalidated = False
        if inv_lv is not None:
            for bar in bars:
                bts = int(bar.get('ct', bar.get('t')))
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

    tier2_needed = bool(btc_eth_move_bps is not None and abs(btc_eth_move_bps) >= btc_eth_shock_threshold_bps)
    store.set_meta('last_seen_ms', now_ms, ts_ms=now_ms)
    return {
        'schema': 'openbot-c05-offline-recovery-v1',
        'epistemic_class': epistemic,
        'last_seen_ms': last_seen_ms,
        'now_ms': now_ms,
        'gap_ms': now_ms - last_seen_ms,
        'v4_integrity_ok': bool(v4_integrity_ok),
        'outcomes': outcomes,
        'missed_discretionary_decisions': missed_discretionary,
        'tier2_sentinel_check_recommended': tier2_needed,
        'tier3_wake_plan_ids': sorted(set(tier3_wake_plan_ids)),
        'execution_authorized': False,
    }
