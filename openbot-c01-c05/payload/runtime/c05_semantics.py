"""RC5 shared strategy-economics semantics (single source of truth).

One place defines how the *authored* strategy concepts differ and how they are
turned into deterministic numbers, so that C04 hand-over, the C05 compiler, the
worker (Tier 1), shadow execution, Tier 2/3 response validation, strategy
revisions and C04 batched scenario economics all agree.

Concepts that must never be treated as interchangeable
------------------------------------------------------
current price .............. last observed market price (runtime input)
intended entry ............. ``entry_policy.intended_entry_price`` (author's target fill)
core entry region .......... ``entry_policy.region_low/region_high``
elastic entry region ....... core region widened by ``elastic_tolerance`` (eligibility, not a price)
resting order price ........ ``entry_policy.limit_price`` else intended entry else core edge
structural invalidation .... ``stops_and_targets.invalidation_level`` (thesis is wrong)
executable stop ............ ``stops_and_targets.stop_level`` (where loss is actually taken)
partial / near targets ..... ``stops_and_targets.target_levels`` (+ optional ``target_allocations``)
primary destination ........ ``stops_and_targets.primary_destination``
missed-move destination .... ``missed_move_cancel.destination_level`` / ``destination_ref``
max chase boundary ......... ``missed_move_cancel.max_chase_level``

Rules
-----
* The remaining-opportunity destination is explicit.  It is never silently
  replaced by ``target_levels[0]`` (a partial) nor by the furthest target.  When
  more than one target exists and no destination is designated the result is
  ``ambiguous`` and callers must surface precise repair feedback / unknown.
* Risk is measured to the *executable* stop when present, else to invalidation.
* Resting passive entries are evaluated at the resting price with maker fee;
  entries that would fill now (market, or a limit that crosses the book) are
  evaluated at the current price with taker fee.  ``reference_price`` can force
  either.  Open positions are evaluated from the current price with exit cost only.
* Resting economics never hide genuine deterioration: invalidation, destination
  reached before fill, and the maximum chase boundary are always checked.
* All values are floats in quote price units; costs are in bps and labelled as
  assumptions (never verified account fees).
"""
from __future__ import annotations

import math
from bisect import bisect_left
from typing import Any, Dict, List, Optional, Tuple

from c04_conditions import LANE_STEP_MS, OPS, entry_sequence_lookback, sequence_stage_lane

EPS = 1e-9
DEFAULT_MAKER_BPS = 2.0
DEFAULT_TAKER_BPS = 5.0


# ------------------------------------------------------------------ helpers
def _num(x: Any) -> Optional[float]:
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def evaluate_entry_sequence(sequence, bars_by_lane, *, start_ms, now_ms):
    """Find a causal sequence of distinct qualified exchange closes known by now.

    Every stage evaluates one bar. Later arrivals can supply missing history at
    this decision, but cannot activate a plan in the past. An earlier path that
    timed out cannot hide a later valid path. Missing evidence never passes.
    """
    def stage_matches(node, price, age_ms):
        kind = node['kind']
        if kind == 'all':
            return all(stage_matches(child, price, age_ms) for child in node['conditions'])
        if kind == 'any':
            return any(stage_matches(child, price, age_ms) for child in node['conditions'])
        return age_ms <= node['max_age_ms'] and OPS[node['op']](price, node['level'])

    lower = max(start_ms, now_ms - entry_sequence_lookback(sequence))
    eligible_rows = {}
    for lane, bars in bars_by_lane.items():
        step = LANE_STEP_MS[lane]
        rows = {}
        conflicting = set()
        for bar in bars:
            close = bar.get('ct')
            available = bar.get('available_ms')
            price = _num(bar.get('c'))
            if (
                bar.get('closed') is not True or bar.get('clock_inconsistent')
                or bar.get('quality') in ('partial', 'missing', 'unknown', 'stale', 'evicted', 'unavailable', 'synthetic')
                or type(close) is not int or type(available) is not int
                or type(bar.get('t')) is not int or bar['t'] % step or close != bar['t'] + step - 1
                or bar.get('observation_end_ms') != close or not lower <= close <= available <= now_ms or close <= start_ms
                or price is None or price <= 0
            ):
                continue
            if close in rows and rows[close][0] != price:
                conflicting.add(close)
            elif close not in rows or available < rows[close][1]:
                rows[close] = (price, available)
        eligible_rows[lane] = [(close, *rows[close]) for close in sorted(rows.keys() - conflicting)]

    paths = {}
    stages = sequence['stages']
    for index, stage in enumerate(stages):
        lane = sequence_stage_lane(stage['when'])
        previous = sorted(paths)
        matches = {}
        final = index == len(stages) - 1
        for close, price, available in eligible_rows.get(lane, ()):
            # Past events remain historical witnesses. The final event must
            # additionally still be valid now for the decision it authorizes.
            age = now_ms - close if final else 0
            if not stage_matches(stage['when'], price, age):
                continue
            if final and now_ms - close > sequence['completion_ttl_ms']:
                continue
            if index == 0:
                if close - start_ms > stage['max_wait_ms']:
                    continue
                prefix = ()
            else:
                predecessor = bisect_left(previous, close) - 1
                if predecessor < 0 or close - previous[predecessor] > stage['max_wait_ms']:
                    continue
                prefix = paths[previous[predecessor]]
            matches[close] = (*prefix, {
                'stage_id': stage['id'], 'lane': lane, 'close_ms': close, 'available_ms': available,
                'close_price': price,
            })
        if not matches:
            return {'satisfied': False, 'awaiting_stage': stage['id']}
        paths = matches
    return {'satisfied': True, 'witnesses': list(paths[max(paths)])}


def normalize_direction(direction: Optional[str]) -> str:
    """Strictly validate strategy direction; never silently default missing/invalid values to 'long'."""
    if direction in ('long', 'short'):
        return str(direction)
    raise ValueError(f"explicit valid direction ('long' or 'short') required, got {direction!r}")


def is_long(direction: Optional[str]) -> bool:
    return normalize_direction(direction) == 'long'


def _ep(plan: Dict[str, Any]) -> Dict[str, Any]:
    return plan.get('entry_policy') or {}


def _sat(plan: Dict[str, Any]) -> Dict[str, Any]:
    return plan.get('stops_and_targets') or {}


def _sz(plan: Dict[str, Any]) -> Dict[str, Any]:
    return plan.get('sizing_and_costs') or {}


def _mmc(plan: Dict[str, Any]) -> Dict[str, Any]:
    return _ep(plan).get('missed_move_cancel') or {}


def targets(plan: Dict[str, Any]) -> List[float]:
    return [v for v in (_num(t) for t in (_sat(plan).get('target_levels') or [])) if v is not None]


# --------------------------------------------------------- level resolution
def resolve_stop(plan: Dict[str, Any], position_stop: Optional[float] = None) -> Dict[str, Any]:
    """Executable stop (position/plan ``stop_level``) else structural invalidation."""
    sat = _sat(plan)
    for key, val, src in (
        ('position', position_stop, 'position.stop_level'),
        ('stop_level', sat.get('stop_level'), 'stop_level'),
        ('invalidation_level', sat.get('invalidation_level'), 'invalidation_level'),
    ):
        v = _num(val)
        if v is not None and v > 0:
            return {'price': v, 'source': src}
    return {'price': None, 'source': None}


def resolve_destination(plan: Dict[str, Any]) -> Dict[str, Any]:
    """Explicit missed-move / remaining-opportunity destination.

    Precedence: ``destination_level`` > ``destination_ref`` > ``primary_destination``
    > the only target (unambiguous).  Several targets and no designation => ambiguous.
    """
    mmc, sat, tl = _mmc(plan), _sat(plan), targets(plan)
    lvl = _num(mmc.get('destination_level'))
    if lvl is not None and lvl > 0:
        return {'status': 'ok', 'price': lvl, 'source': 'missed_move_cancel.destination_level'}
    ref = mmc.get('destination_ref')
    if isinstance(ref, str) and ref:
        r = ref.strip().lower()
        if r == 'primary_destination':
            v = _num(sat.get('primary_destination'))
            if v is not None and v > 0:
                return {'status': 'ok', 'price': v, 'source': 'destination_ref:primary_destination'}
            return {'status': 'ambiguous', 'price': None, 'source': 'destination_ref:primary_destination',
                    'reason': 'destination_ref names primary_destination but stops_and_targets.primary_destination is missing'}
        if r in ('final_target', 'last_target') and tl:
            return {'status': 'ok', 'price': tl[-1], 'source': 'destination_ref:final_target'}
        if r in ('first_target', 'tp1') and tl:
            return {'status': 'ok', 'price': tl[0], 'source': 'destination_ref:first_target'}
        if r.startswith('target:'):
            try:
                idx = int(r.split(':', 1)[1])
                if 0 <= idx < len(tl):
                    return {'status': 'ok', 'price': tl[idx], 'source': f'destination_ref:target:{idx}'}
            except ValueError:
                pass
        return {'status': 'ambiguous', 'price': None, 'source': f'destination_ref:{ref}',
                'reason': 'destination_ref cannot be resolved against target_levels / primary_destination'}
    pd = _num(sat.get('primary_destination'))
    if pd is not None and pd > 0:
        return {'status': 'ok', 'price': pd, 'source': 'stops_and_targets.primary_destination'}
    if len(tl) == 1:
        return {'status': 'ok', 'price': tl[0], 'source': 'only_target'}
    if len(tl) > 1:
        return {'status': 'ambiguous', 'price': None, 'source': None,
                'reason': 'several target_levels and no explicit missed_move_cancel.destination_level / '
                          'destination_ref / stops_and_targets.primary_destination'}
    return {'status': 'none', 'price': None, 'source': None, 'reason': 'no destination or target available'}


def resting_price(plan: Dict[str, Any], direction: Optional[str]) -> Optional[float]:
    """Price a passive working order would rest at (before elastic repricing)."""
    ep = _ep(plan)
    for k in ('limit_price', 'intended_entry_price'):
        v = _num(ep.get(k))
        if v is not None and v > 0:
            return v
    lo, hi = _num(ep.get('region_low')), _num(ep.get('region_high'))
    if lo is None or hi is None:
        return None
    return hi if is_long(direction) else lo  # legacy: most aggressive core edge


def intended_entry(plan: Dict[str, Any], direction: Optional[str]) -> Optional[float]:
    v = _num(_ep(plan).get('intended_entry_price'))
    if v is not None and v > 0:
        return v
    return resting_price(plan, direction)


# ------------------------------------------------------------------- costs
def cost_assumptions(plan: Dict[str, Any], *, entry_role: Optional[str], exit_role: str = 'taker') -> Dict[str, Any]:
    sz = _sz(plan)
    maker = _num(sz.get('assumed_maker_bps'))
    taker = _num(sz.get('assumed_taker_bps'))
    maker = DEFAULT_MAKER_BPS if maker is None else maker
    taker = DEFAULT_TAKER_BPS if taker is None else taker
    slip = _num(sz.get('assumed_slippage_bps')) or 0.0
    # Signed expected carry: positive = paid cost, negative = earned carry (distinct from stop-loss fees).
    funding_raw = sz.get('expected_funding_bps')
    if funding_raw is None:
        funding_raw = sz.get('funding_bps')
    funding_bps = _num(funding_raw) or 0.0
    fee = lambda role: None if role is None else (maker if role == 'maker' else taker)  # noqa: E731
    return {
        'entry_fee_bps': fee(entry_role) or 0.0,
        'exit_fee_bps': fee(exit_role) or 0.0,
        'slippage_bps': slip,
        'expected_funding_bps': funding_bps,
        'adverse_funding_bps': max(0.0, funding_bps),
        'entry_role': entry_role,
        'exit_role': exit_role,
        'fee_source': 'assumed_config',  # never claims verified account fees
    }


def compute_modeled_loss_usd(
    plan: Dict[str, Any],
    *,
    direction: str,
    entry_price: float,
    notional_usd: float,
    entry_role: str = 'maker',
    exit_role: str = 'taker',
    stop_price_override: Optional[float] = None,
    funding_bps_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Single shared modeled stop-loss + assumed fees + slippage + adverse funding calculation.

    Never lets speculative negative (earned) funding lower executable stop-loss exposure;
    reports ``estimated_carry_bps`` separately from ``adverse_funding_bps``.
    """
    d = normalize_direction(direction)
    sign = 1.0 if d == 'long' else -1.0
    stop = ({'price': _num(stop_price_override), 'source': 'override'}
            if stop_price_override is not None else resolve_stop(plan))
    sp = stop['price']
    if sp is None or entry_price <= 0 or notional_usd <= 0:
        return {'status': 'unknown', 'loss_usd': None, 'loss_frac': None, 'stop_price': sp, 'stop_source': stop.get('source')}
    gross_dist = sign * (entry_price - sp)
    if gross_dist <= 0:
        return {'status': 'invalid_stop', 'loss_usd': None, 'loss_frac': None, 'stop_price': sp, 'stop_source': stop.get('source')}
    costs = cost_assumptions(plan, entry_role=entry_role, exit_role=exit_role)
    fbps = costs['expected_funding_bps'] if funding_bps_override is None else (_num(funding_bps_override) or 0.0)
    adverse_fbps = max(0.0, fbps)
    # Match check_plan_consistency & scenario_economics (entry fee + stop taker fee + 2x slippage + adverse funding).
    cost_bps = costs['entry_fee_bps'] + costs['exit_fee_bps'] + 2.0 * costs['slippage_bps'] + adverse_fbps
    loss_frac = (gross_dist / entry_price) + (cost_bps / 10_000.0)
    return {
        'status': 'ok',
        'loss_usd': round(notional_usd * loss_frac, 6),
        'loss_frac': loss_frac,
        'gross_stop_usd': round(notional_usd * (gross_dist / entry_price), 6),
        'cost_usd': round(notional_usd * (cost_bps / 10_000.0), 6),
        'adverse_funding_bps': adverse_fbps,
        'estimated_carry_bps': fbps,
        'stop_price': sp,
        'stop_source': stop.get('source'),
        'costs': costs,
    }


def entry_mode(plan: Dict[str, Any], direction: Optional[str], current_price: Optional[float]) -> str:
    """'immediate' when an entry would fill now at the current price, else 'resting'."""
    ot = _sz(plan).get('order_type', 'limit')
    if ot == 'market' or current_price is None:
        return 'immediate' if ot == 'market' else 'resting'
    rp = resting_price(plan, direction)
    if rp is None:
        return 'immediate'
    if ot == 'stop_limit':
        return 'resting'
    # A limit at/through the market fills immediately (marketable limit).
    return 'immediate' if ((current_price <= rp) if is_long(direction) else (current_price >= rp)) else 'resting'


# ------------------------------------------------------- remaining opportunity
def remaining_opportunity(
    plan: Dict[str, Any],
    *,
    direction: Optional[str],
    current_price: Optional[float],
    open_position: Optional[Dict[str, Any]] = None,
    destination_override: Optional[float] = None,
    entry_price_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Net remaining reward:risk with an explicit, reportable basis.

    Returns ``status`` in ok | unknown.  ``unknown`` (r=None) never cancels anything.
    """
    d = 'long' if is_long(direction) else 'short'
    sign = 1.0 if d == 'long' else -1.0
    pos_stop = _num((open_position or {}).get('stop_level'))
    stop = resolve_stop(plan, pos_stop)
    dest = ({'status': 'ok', 'price': float(destination_override), 'source': 'override'}
            if destination_override is not None else resolve_destination(plan))
    ref_pref = str(_mmc(plan).get('reference_price') or 'auto').lower()
    out: Dict[str, Any] = {
        'status': 'unknown', 'r': None, 'basis': None, 'entry_price': None,
        'stop_price': stop['price'], 'stop_source': stop['source'],
        'destination': dest.get('price'), 'destination_source': dest.get('source'),
        'destination_status': dest.get('status'), 'reasons': [],
    }
    if dest.get('status') != 'ok':
        out['reasons'].append(f"destination_{dest.get('status')}")
        return out
    if stop['price'] is None:
        out['reasons'].append('stop_unavailable')
        return out
    if open_position is not None:
        basis = 'open_position'
        entry = current_price
        costs = cost_assumptions(plan, entry_role=None, exit_role='taker')
    else:
        mode = entry_mode(plan, d, current_price)
        if ref_pref == 'current_price':
            mode = 'immediate'
        elif ref_pref in ('resting_entry', 'resting'):
            mode = 'resting'
        if entry_price_override is not None:
            entry, basis = float(entry_price_override), 'override'
            costs = cost_assumptions(plan, entry_role='maker' if mode == 'resting' else 'taker')
        elif mode == 'resting':
            entry, basis = resting_price(plan, d), 'resting_entry'
            costs = cost_assumptions(plan, entry_role='maker')
        else:
            entry, basis = current_price, 'current_price'
            costs = cost_assumptions(plan, entry_role='taker')
    if entry is None or entry <= 0:
        out['reasons'].append('entry_price_unavailable')
        return out
    dp, sp = float(dest['price']), float(stop['price'])
    gross_reward = sign * (dp - entry)
    gross_risk = sign * (entry - sp)
    cost_px = entry * (costs['entry_fee_bps'] + costs['slippage_bps']) / 10_000.0 + \
        ((dp + sp) / 2.0) * (costs['exit_fee_bps'] + costs['slippage_bps']) / 10_000.0
    risk = gross_risk + cost_px
    reward = gross_reward - cost_px
    out.update(basis=basis, entry_price=entry, costs=costs,
               gross_reward=gross_reward, gross_risk=gross_risk, cost_price_units=cost_px)
    if risk <= 0:
        out['reasons'].append('non_positive_risk')  # entry beyond stop: invalidated / not evaluable
        return out
    out.update(status='ok', r=round(reward / risk, 6), reward=reward, risk=risk)
    return out


def evaluate_missed_move_guard(
    plan: Dict[str, Any],
    *,
    direction: Optional[str],
    current_price: Optional[float],
    working_order: Optional[Dict[str, Any]] = None,
    open_position: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Authoritative pre-entry missed-move decision (three-valued: breached True/False/None).

    ``working_order`` (dict with ``working_limit_price``) pins resting economics to the
    price actually working.  Genuine deterioration checks run regardless of basis.
    """
    d = 'long' if is_long(direction) else 'short'
    mmc = _mmc(plan)
    res: Dict[str, Any] = {'breached': False, 'reason': None, 'remaining_r': None, 'detail': None}
    if current_price is None:
        res['breached'] = None
        return res
    chase = _num(mmc.get('max_chase_level'))
    if chase is not None and ((current_price > chase) if d == 'long' else (current_price < chase)):
        res.update(breached=True, reason='max_chase_level_breached')
        return res
    dest = resolve_destination(plan)
    if dest.get('status') == 'ok' and open_position is None:
        dp = float(dest['price'])
        if (current_price >= dp) if d == 'long' else (current_price <= dp):
            res.update(breached=True, reason='destination_reached_before_fill', detail={'destination': dp})
            return res
    entry_override = _num((working_order or {}).get('working_limit_price'))
    ro = remaining_opportunity(plan, direction=d, current_price=current_price, open_position=open_position,
                               entry_price_override=entry_override)
    res['remaining_r'] = ro.get('r')
    res['detail'] = ro
    min_r = _num(mmc.get('min_remaining_r_ratio'))
    if min_r is not None and ro['status'] == 'ok' and ro['r'] < min_r:
        res.update(breached=True, reason=f"remaining_r_below_guard:{ro['basis']}")
    elif min_r is not None and ro['status'] != 'ok':
        res['breached'] = None if res['breached'] is False else res['breached']  # unknown, never cancels
    return res


# -------------------------------------------------- scenario economics (C04+C05)
def target_allocations(plan_or_sat: Dict[str, Any], n_targets: int) -> List[float]:
    sat = plan_or_sat.get('stops_and_targets', plan_or_sat)
    al = sat.get('target_allocations')
    if isinstance(al, list) and len(al) == n_targets and all(_num(a) is not None and _num(a) > 0 for a in al):
        vals = [float(a) for a in al]
        tot = sum(vals)
        if tot <= 1.0 + 1e-6:
            if tot < 1.0 - 1e-6:
                vals[-1] += 1.0 - tot  # remainder runs to the last target
            return vals
    return [1.0 / n_targets] * n_targets if n_targets else []


def scenario_economics(
    *, direction: str, entry: float, stop: float, targets_: List[float],
    allocations: Optional[List[float]] = None, notional_usd: Optional[float] = None,
    entry_role: str = 'maker', exit_role: str = 'taker',
    maker_bps: float = DEFAULT_MAKER_BPS, taker_bps: float = DEFAULT_TAKER_BPS,
    slippage_bps: float = 0.0, funding_bps: float = 0.0,
    after_partial_stop: Optional[float] = None,
) -> Dict[str, Any]:
    """Deterministic gross/net R and USD for one entry/stop/target scenario (no thresholds)."""
    sign = 1.0 if direction == 'long' else -1.0
    risk_gross = sign * (entry - stop)
    fee = lambda r: maker_bps if r == 'maker' else taker_bps  # noqa: E731
    entry_cost = entry * (fee(entry_role) + slippage_bps) / 10_000.0
    exit_fee = fee(exit_role)
    target_rate = (exit_fee + slippage_bps) / 10_000.0
    stop_rate = (taker_bps + slippage_bps) / 10_000.0
    carry_per_unit = entry * funding_bps / 10_000.0
    net_risk = risk_gross + entry_cost + stop * stop_rate + carry_per_unit
    valid_net_risk = risk_gross > 0 and net_risk > 0
    alloc = allocations or ([1.0 / len(targets_)] * len(targets_) if targets_ else [])
    legs, w_reward_gross, w_cost = [], 0.0, 0.0
    for tp, a in zip(targets_, alloc):
        g = sign * (tp - entry)
        c = tp * target_rate
        w_reward_gross += a * g
        w_cost += a * c
        legs.append({'target': tp, 'allocation': a, 'gross_r': (g / risk_gross) if risk_gross > 0 else None,
                     'net_r': ((g - entry_cost - c - carry_per_unit) / net_risk) if valid_net_risk else None})
    net_reward = w_reward_gross - entry_cost - w_cost - carry_per_unit
    # Use the same assumed cost scenario for all paths. Neither the path nor its
    # fee/slippage/funding assumptions establish an expected return.
    stop_break_even = (sign * entry + entry_cost + carry_per_unit) / (sign - stop_rate) if stop_rate < 1 else None
    partial_paths = []
    completed_payoff, completed_allocation = 0.0, 0.0
    for leg in legs[:-1]:
        completed_allocation += leg['allocation']
        remaining = max(0.0, 1.0 - completed_allocation)
        if remaining <= EPS:
            break
        completed_payoff += leg['allocation'] * (sign * leg['target'] - leg['target'] * target_rate)
        full_cost = sign * entry + entry_cost + carry_per_unit
        remainder_stop = stop if after_partial_stop is None else after_partial_stop
        net_payoff = completed_payoff + remaining * remainder_stop * (sign - stop_rate) - full_cost
        break_even = (full_cost - completed_payoff) / (remaining * (sign - stop_rate)) if stop_rate < 1 else None
        partial_paths.append({
            'through_target': leg['target'], 'closed_fraction': completed_allocation,
            'remainder_stop': remainder_stop,
            'whole_trade_net_r': net_payoff / net_risk if valid_net_risk else None,
            'remainder_stop_for_whole_trade_break_even': break_even if break_even is not None and break_even > 0 else None,
        })
    out = {
        'direction': direction, 'entry': entry, 'stop': stop,
        'risk_per_unit_gross': risk_gross, 'risk_per_unit_net': net_risk,
        'weighted_reward_gross': w_reward_gross, 'weighted_reward_net': net_reward,
        'gross_r': (w_reward_gross / risk_gross) if risk_gross > 0 else None,
        'net_r': (net_reward / net_risk) if valid_net_risk else None,
        'stop_distance_bps': (risk_gross / entry * 10_000.0) if entry > 0 else None,
        'legs': legs, 'fee_source': 'assumed_config', 'funding_bps': funding_bps,
        'payoff_scope': 'conditional_on_path_and_cost_assumptions',
        'stop_for_whole_trade_break_even': stop_break_even if stop_break_even is not None and stop_break_even > 0 else None,
        'partial_then_stop_paths': partial_paths,
    }
    if notional_usd and entry > 0:
        qty = notional_usd / entry
        out.update(quantity=qty, loss_at_stop_usd=qty * net_risk,
                   conditional_reward_usd=qty * net_reward,
                   expected_reward_usd=qty * net_reward)  # compatibility alias; no probability weighting
    return out


# ---------------------------------------------------------- compile consistency
def check_plan_consistency(plan: Dict[str, Any], *, direction: Optional[str]) -> List[Dict[str, str]]:
    """Mathematical / semantic consistency of a ``prepare`` plan.

    Severity ``error`` = internally impossible or ambiguous (reject with repair
    hint).  ``warn`` = valid but worth surfacing.  A pullback whose entry has not
    yet developed is *not* an issue; only self-contradiction is.
    """
    issues: List[Dict[str, str]] = []

    def add(sev: str, path: str, code: str, msg: str, hint: str = ''):
        issues.append({'severity': sev, 'path': path, 'code': code, 'message': msg, 'repair_hint': hint})

    # RC5-F05: Never silently default missing/invalid direction to 'long'!
    eff_dir = direction if direction is not None else plan.get('direction')
    if eff_dir not in ('long', 'short'):
        add('error', 'direction', 'direction_required_or_invalid',
            f"explicit valid direction ('long' or 'short') is required, got {eff_dir!r}",
            "set direction to 'long' or 'short' matching the authoritative opportunity")
        return issues
    d = str(eff_dir)
    sign = 1.0 if d == 'long' else -1.0
    ep, sat, sz, mmc = _ep(plan), _sat(plan), _sz(plan), _mmc(plan)

    lo, hi = _num(ep.get('region_low')), _num(ep.get('region_high'))
    ie = _num(ep.get('intended_entry_price'))
    lp = _num(ep.get('limit_price'))
    if ie is not None and lo is not None and hi is not None and not (lo - EPS <= ie <= hi + EPS):
        add('error', 'entry_policy.intended_entry_price', 'intended_entry_outside_core_region',
            f'intended_entry_price {ie} lies outside core region [{lo}, {hi}]',
            'move intended_entry_price inside the core region or widen the core region')
    rp = resting_price(plan, d)
    stop = resolve_stop(plan)
    inval, stp = _num(sat.get('invalidation_level')), _num(sat.get('stop_level'))
    # RC5-F05: Executable entry (limit_price when set, else intended_entry_price, else core edge)
    # MUST govern executable economics, risk, stop and target consistency!
    ref_entry = lp if lp is not None else (ie if ie is not None else rp)
    if lp is not None and ie is not None and abs(lp - ie) > EPS:
        add('warn', 'entry_policy.limit_price', 'limit_price_differs_from_intended_entry',
            f'executable limit_price {lp} differs from intended_entry_price {ie}; '
            f'economics and stop-loss risk are evaluated at executable limit_price {lp}')
        if stop['price'] is not None and sign * (ie - stop['price']) <= 0:
            add('error', 'entry_policy.intended_entry_price', 'intended_entry_stop_not_beyond_entry',
                f'{d} intended_entry_price {ie} is not on the profitable side of stop {stop["price"]}',
                'align intended_entry_price and limit_price on the profitable side of the stop')
    if stop['price'] is not None and ref_entry is not None and sign * (ref_entry - stop['price']) <= 0:
        add('error', 'stops_and_targets', 'stop_not_beyond_entry',
            f'{d} entry {ref_entry} is not on the profitable side of the stop {stop["price"]}',
            'place the executable stop beyond the entry on the losing side')
    if inval is not None and stp is not None and sign * (stp - inval) > EPS:
        add('warn', 'stops_and_targets.stop_level', 'stop_tighter_than_invalidation',
            'executable stop is tighter than structural invalidation (stop fires before the thesis is invalid)')
    tl = targets(plan)
    if tl:
        asc = all(sign * (b - a) > 0 for a, b in zip(tl, tl[1:]))
        if not asc:
            add('error', 'stops_and_targets.target_levels', 'targets_not_monotonic',
                f'{d} targets must be strictly {"ascending" if d == "long" else "descending"}: {tl}',
                'order targets from nearest to furthest in the profit direction')
        if ref_entry is not None and any(sign * (t - ref_entry) <= 0 for t in tl):
            add('error', 'stops_and_targets.target_levels', 'target_not_in_profit_direction',
                f'a target is not beyond the {d} entry {ref_entry}: {tl}', 'targets must lie beyond the entry in the profit direction')
        al = sat.get('target_allocations')
        if al is not None:
            if (not isinstance(al, list) or len(al) != len(tl) or any(_num(a) is None or _num(a) <= 0 or _num(a) > 1 for a in al)
                    or sum(float(a) for a in al) > 1.0 + 1e-6):
                add('error', 'stops_and_targets.target_allocations', 'bad_target_allocations',
                    'target_allocations must align with target_levels, each in (0,1], total <= 1',
                    'provide one fraction per target with total <= 1 (remainder runs to the last target)')
    pdv = _num(sat.get('primary_destination'))
    if pdv is not None and ref_entry is not None and sign * (pdv - ref_entry) <= 0:
        add('error', 'stops_and_targets.primary_destination', 'destination_not_in_profit_direction',
            'primary_destination is not beyond the entry in the profit direction')
    chase = _num(mmc.get('max_chase_level'))
    if chase is not None and ref_entry is not None and sign * (chase - ref_entry) <= 0:
        add('error', 'entry_policy.missed_move_cancel.max_chase_level', 'chase_level_not_beyond_entry',
            f'max_chase_level {chase} is not beyond the {d} entry {ref_entry} in the chase direction',
            'the chase boundary must lie beyond the entry (above for long, below for short)')
    min_r = _num(mmc.get('min_remaining_r_ratio'))
    dest = resolve_destination(plan)
    if min_r is not None:
        if dest['status'] == 'ambiguous':
            add('error', 'entry_policy.missed_move_cancel', 'destination_ambiguous',
                f"min_remaining_r_ratio set but destination is ambiguous: {dest.get('reason')}",
                'set missed_move_cancel.destination_level (price) or destination_ref (primary_destination | final_target | target:N)')
        elif dest['status'] == 'none':
            add('error', 'entry_policy.missed_move_cancel', 'destination_missing',
                'min_remaining_r_ratio requires a target or destination', 'provide target_levels or destination_level')
        elif stop['price'] is not None:
            dp = float(dest['price'])
            if ref_entry is not None and sign * (dp - ref_entry) <= 0:
                add('error', 'entry_policy.missed_move_cancel.destination_level', 'destination_not_in_profit_direction',
                    f'destination {dp} is not beyond the {d} entry {ref_entry}')
            else:
                # Evaluate at executable entry (limit_price when set, else intended_entry_price, else core edge).
                ro = remaining_opportunity(plan, direction=d, current_price=ref_entry,
                                           entry_price_override=ref_entry)
                best = lo if d == 'long' else hi
                best_ro = remaining_opportunity(plan, direction=d, current_price=best, entry_price_override=best) \
                    if best is not None else ro
                if ro['status'] == 'ok' and ro['r'] < min_r:
                    reachable_somewhere = best_ro['status'] == 'ok' and best_ro['r'] >= min_r
                    add('error', 'entry_policy.missed_move_cancel.min_remaining_r_ratio', 'min_remaining_r_unreachable_at_intended_entry',
                        f"net remaining R at executable entry {ref_entry} to destination {dp} (stop {stop['price']}) is "
                        f"{ro['r']:.3f} < required {min_r}"
                        + ('; only reachable at the best core-region edge' if reachable_somewhere else ''),
                        'lower min_remaining_r_ratio, move the destination further (if the thesis supports it), tighten the executable '
                        'stop, or move the executable entry - do not silently change the destination')
                # WP4 4.17: Compile-time elastic-repricing economic viability pre-check!
                # Catches WLDUSDT-style impossible configurations where allow_elastic_repricing=True
                # can NEVER step in the chase direction without violating min_remaining_r_ratio.
                if ep.get('allow_elastic_repricing') is True and ref_entry is not None and ro['status'] == 'ok' and ro['r'] >= min_r:
                    eb = elastic_bound(plan, d)
                    if eb is not None and sign * (eb - ref_entry) > EPS:
                        step_1bp = ref_entry * (1.0 + sign * 0.0001)
                        probe_px = min(eb, step_1bp) if d == 'long' else max(eb, step_1bp)
                        ro_probe = remaining_opportunity(plan, direction=d, current_price=probe_px, entry_price_override=probe_px)
                        ro_bound = remaining_opportunity(plan, direction=d, current_price=eb, entry_price_override=eb)
                        if ro_probe['status'] == 'ok' and ro_probe['r'] < min_r:
                            add('error', 'entry_policy.allow_elastic_repricing', 'elastic_reprice_violates_min_remaining_r',
                                f"allow_elastic_repricing=true cannot step even 1 bp from {ref_entry} toward bound {eb:.8g} "
                                f"without violating min_remaining_r_ratio {min_r} (R={ro_probe['r']:.3f})",
                                'set allow_elastic_repricing=false, widen remaining R headroom, or lower min_remaining_r_ratio')
                        elif ro_bound['status'] == 'ok' and ro_bound['r'] < min_r:
                            add('warn', 'entry_policy.elastic_tolerance', 'elastic_bound_exceeds_min_remaining_r',
                                f"full elastic bound {eb:.8g} has net remaining R={ro_bound['r']:.3f} < min_remaining_r_ratio {min_r}; "
                                'repricing will cap earlier at the R-guard boundary')
    # RC5-F05: Modeled loss at executable stop + assumed fees + slippage + adverse expected_funding_bps
    notional, max_risk = _num(sz.get('reference_notional_usd')), _num(sz.get('max_dollar_risk_usd'))
    if notional and max_risk and ref_entry and stop['price'] is not None and sign * (ref_entry - stop['price']) > 0:
        entry_role = 'maker' if entry_mode(plan, d, None) == 'resting' else 'taker'
        ml = compute_modeled_loss_usd(plan, direction=d, entry_price=ref_entry, notional_usd=notional, entry_role=entry_role)
        if ml['status'] == 'ok' and ml['loss_usd'] > max_risk + 1e-6:
            max_notional = max_risk / ml['loss_frac'] if ml['loss_frac'] > 0 else 0.0
            fb_note = (f" incl. adverse funding {ml['adverse_funding_bps']} bps" if ml['adverse_funding_bps'] > 0 else '')
            add('error', 'sizing_and_costs', 'modeled_stop_loss_exceeds_max_dollar_risk',
                f"modeled loss at executable entry {ref_entry} to stop {stop['price']} is ${ml['loss_usd']:.2f}{fb_note}, "
                f"exceeding max_dollar_risk_usd ${max_risk:.2f} (notional ${notional:.2f})",
                f"reduce reference_notional_usd to <= ${max_notional:.2f}, tighten the stop, lower the executable entry, or raise max_dollar_risk_usd")
    return issues


def consistency_errors(plan: Dict[str, Any], *, direction: Optional[str]) -> List[Dict[str, str]]:
    return [{'path': i['path'], 'message': f"[{i['code']}] {i['message']}" + (f" -> {i['repair_hint']}" if i.get('repair_hint') else '')}
            for i in check_plan_consistency(plan, direction=direction) if i['severity'] == 'error']


# -------------------------------------------------------------- elastic repricing
def elastic_bound(plan: Dict[str, Any], direction: Optional[str], *, tick_size: Optional[float] = None,
                  volatility_bps: Optional[float] = None) -> Optional[float]:
    """Furthest price the *working limit* may be moved to (never beyond chase/destination/invalidation)."""
    d = 'long' if is_long(direction) else 'short'
    ep = _ep(plan)
    if ep.get('allow_elastic_repricing') is not True:
        return None
    lo, hi = _num(ep.get('region_low')), _num(ep.get('region_high'))
    if lo is None or hi is None:
        return None
    et = ep.get('elastic_tolerance') or {}
    edge = hi if d == 'long' else lo
    pad = 0.0
    bps = _num(et.get('bps'))
    if bps:
        pad = max(pad, edge * bps / 10_000.0)
    ticks = _num(et.get('ticks'))
    if ticks and tick_size:
        pad = max(pad, ticks * tick_size)
    vf = _num(et.get('volatility_fraction'))
    if vf and volatility_bps:
        pad = max(pad, edge * (vf * volatility_bps) / 10_000.0)
    bound = edge + pad if d == 'long' else edge - pad
    chase = _num(_mmc(plan).get('max_chase_level'))
    if chase is not None:
        bound = min(bound, chase) if d == 'long' else max(bound, chase)
    return bound


def propose_reprice(
    plan: Dict[str, Any], *, direction: Optional[str], current_price: float, working_limit: float,
    tick_size: Optional[float] = None, volatility_bps: Optional[float] = None,
    best_bid: Optional[float] = None, best_ask: Optional[float] = None, bbo_fresh: Optional[bool] = None,
    enforce_bbo_for_passive: bool = True,
    notional_usd: Optional[float] = None, filled_notional_usd: float = 0.0,
    qty_step: Optional[float] = None, min_notional_usd: Optional[float] = None,
    allow_qty_reduction: Optional[bool] = None,
    portfolio_remaining_usd: Optional[float] = None, cluster_remaining_usd: Optional[float] = None,
) -> Dict[str, Any]:
    """Bounded, risk-checked, BBO-aware passive follow of the market (RC5-F01).

    Result ``action``: ``hold`` | ``reprice`` | ``reassess``.
    - Uses actual fresh BBO (never ``last - 1 tick``) to verify nonmarketable passive intent.
    - Recomputes complete modeled stop-loss + fees + slippage + adverse funding via
      ``compute_modeled_loss_usd`` (accounting for any already-filled exposure).
    - If repricing would exceed ``max_dollar_risk_usd``, attempts deterministic
      quantity reduction (respecting ``qty_step`` / ``min_notional_usd``) when permitted;
      otherwise requests LLM reassessment without ever raising authorized risk!
    """
    d = normalize_direction(direction)
    ep, sz = _ep(plan), _sz(plan)
    bound = elastic_bound(plan, d, tick_size=tick_size, volatility_bps=volatility_bps)
    if bound is None:
        return {'action': 'hold', 'reason': 'elastic_repricing_not_authorized'}
    sign = 1.0 if d == 'long' else -1.0
    min_step = float(tick_size) if (tick_size and tick_size > 0) else 0.0
    order_type = str(sz.get('order_type') or 'limit')
    require_passive = (order_type == 'limit') and bool(enforce_bbo_for_passive)

    # Market has not moved away from the working limit: nothing to reprice.
    if sign * (current_price - working_limit) <= 0:
        return {'action': 'hold', 'reason': 'market_at_or_through_working_limit'}

    # 1. Verify BBO freshness & nonmarketable passive execution boundary (RC5-F01).
    bb, ba = _num(best_bid), _num(best_ask)
    passive_cap = None
    passive_verified = False
    if require_passive:
        if bbo_fresh is False or bb is None or ba is None or bb <= 0 or ba <= 0 or bb > ba:
            return {
                'action': 'reassess',
                'reason': 'bbo_missing_or_stale_for_passive_reprice',
                'bound': bound,
                'passive_verified': False,
            }
        # Long passive limit must sit STRICTLY below best_ask; short STRICTLY above best_bid.
        if min_step > 0:
            passive_cap = (ba - min_step) if d == 'long' else (bb + min_step)
        else:
            passive_cap = (ba * (1.0 - 1e-6)) if d == 'long' else (bb * (1.0 + 1e-6))
        passive_verified = True

    target = min(current_price, bound) if d == 'long' else max(current_price, bound)
    if passive_cap is not None:
        target = min(target, passive_cap) if d == 'long' else max(target, passive_cap)
    if min_step > 0:
        steps = math.floor(target / min_step + EPS) if d == 'long' else math.ceil(target / min_step - EPS)
        target = round(steps * min_step, 12)
        if passive_cap is not None:
            # Final strict non-cross assertion after tick rounding
            if (d == 'long' and target >= ba - EPS) or (d == 'short' and target <= bb + EPS):
                return {'action': 'hold', 'reason': 'passive_tick_would_cross_bbo', 'bound': bound,
                        'best_bid': bb, 'best_ask': ba, 'passive_verified': True}
    if sign * (target - working_limit) <= (min_step - EPS if min_step > 0 else 0.0) or sign * (target - working_limit) <= 0:
        if sign * (current_price - bound) > 0:
            reason = 'at_elastic_bound'
        elif passive_cap is not None and sign * (current_price - passive_cap) > 0:
            reason = 'at_passive_bbo_boundary'
        else:
            reason = 'below_min_step'
        return {
            'action': 'reassess' if reason == 'at_elastic_bound' else 'hold',
            'reason': reason, 'bound': bound,
            'best_bid': bb, 'best_ask': ba, 'passive_verified': passive_verified,
        }

    # 2. Remaining-opportunity guard check at candidate target price.
    ro = remaining_opportunity(plan, direction=d, current_price=current_price, entry_price_override=target)
    min_r = _num(_mmc(plan).get('min_remaining_r_ratio'))
    if min_r is not None and ro['status'] == 'ok' and ro['r'] < min_r:
        return {
            'action': 'reassess', 'reason': 'repriced_economics_below_guard',
            'bound': bound, 'remaining_r': ro['r'], 'candidate_limit': target,
            'passive_verified': passive_verified,
        }

    # 3. Complete modeled risk & portfolio headroom validation (RC5-F01).
    orig_notional = _num(notional_usd) if notional_usd is not None else _num(sz.get('reference_notional_usd'))
    max_risk = _num(sz.get('max_dollar_risk_usd'))
    filled_not = max(0.0, _num(filled_notional_usd) or 0.0)
    rem_notional = max(0.0, (orig_notional or 0.0) - filled_not) if orig_notional is not None else None
    entry_role = 'maker' if order_type == 'limit' else 'taker'
    qty_red_allowed = bool(ep.get('allow_risk_preserving_qty_reduction', True)) if allow_qty_reduction is None else bool(allow_qty_reduction)

    orig_ml = compute_modeled_loss_usd(plan, direction=d, entry_price=working_limit, notional_usd=orig_notional, entry_role=entry_role) if orig_notional else None
    filled_ml = compute_modeled_loss_usd(plan, direction=d, entry_price=working_limit, notional_usd=filled_not, entry_role=entry_role) if filled_not > 0 else None
    new_rem_ml = compute_modeled_loss_usd(plan, direction=d, entry_price=target, notional_usd=rem_notional, entry_role=entry_role) if (rem_notional is not None and rem_notional > 0) else None

    if new_rem_ml is not None and new_rem_ml['status'] == 'invalid_stop':
        return {'action': 'reassess', 'reason': 'stop_not_beyond_repriced_entry', 'bound': bound, 'candidate_limit': target}

    existing_filled_loss = float(filled_ml['loss_usd']) if (filled_ml and filled_ml['status'] == 'ok') else 0.0
    new_rem_loss = float(new_rem_ml['loss_usd']) if (new_rem_ml and new_rem_ml['status'] == 'ok') else 0.0
    orig_loss = float(orig_ml['loss_usd']) if (orig_ml and orig_ml['status'] == 'ok') else None
    new_total_loss = round(existing_filled_loss + new_rem_loss, 6)
    adj_notional = orig_notional
    adj_rem_notional = rem_notional
    adj_qty = (rem_notional / target) if (rem_notional is not None and target > 0) else None
    qty_reduced = False

    if max_risk is not None and new_rem_ml is not None and new_rem_ml['status'] == 'ok' and new_total_loss > max_risk + 1e-6:
        if not qty_red_allowed or new_rem_ml['loss_frac'] <= 0:
            return {
                'action': 'reassess', 'reason': 'repriced_risk_exceeds_authorized_budget',
                'bound': bound, 'candidate_limit': target,
                'original_loss_usd': orig_loss, 'candidate_loss_usd': new_total_loss,
                'max_dollar_risk_usd': max_risk, 'remaining_r': ro.get('r'),
                'passive_verified': passive_verified,
            }
        allowed_rem_loss = max_risk - existing_filled_loss
        if allowed_rem_loss <= 0:
            return {
                'action': 'reassess', 'reason': 'filled_exposure_exhausts_risk_budget',
                'bound': bound, 'candidate_limit': target,
                'original_loss_usd': orig_loss, 'candidate_loss_usd': new_total_loss,
                'max_dollar_risk_usd': max_risk,
            }
        max_rem_not = allowed_rem_loss / float(new_rem_ml['loss_frac'])
        cand_qty = max_rem_not / target
        q_step = _num(qty_step) or _num(sz.get('qty_step'))
        if q_step and q_step > 0:
            cand_qty = math.floor(cand_qty / q_step + EPS) * q_step
        cand_rem_not = round(cand_qty * target, 6)
        min_not = _num(min_notional_usd) if min_notional_usd is not None else _num(sz.get('min_notional_usd'))
        if cand_rem_not <= 0 or (min_not is not None and cand_rem_not < min_not - EPS):
            return {
                'action': 'reassess', 'reason': 'qty_reduction_below_min_notional',
                'bound': bound, 'candidate_limit': target,
                'original_loss_usd': orig_loss, 'candidate_loss_usd': new_total_loss,
                'max_dollar_risk_usd': max_risk, 'reduced_rem_notional_usd': cand_rem_not,
                'min_notional_usd': min_not,
            }
        adj_rem_notional = cand_rem_not
        adj_notional = round(filled_not + cand_rem_not, 6)
        adj_qty = cand_qty
        new_rem_loss = round(cand_rem_not * float(new_rem_ml['loss_frac']), 6)
        new_total_loss = round(existing_filled_loss + new_rem_loss, 6)
        qty_reduced = True

    # 4. Portfolio & cluster headroom check (never expand reservation beyond remaining headroom).
    if orig_loss is not None:
        delta_risk = max(0.0, new_total_loss - orig_loss)
        if portfolio_remaining_usd is not None and delta_risk > float(portfolio_remaining_usd) + 1e-6:
            return {
                'action': 'reassess', 'reason': 'insufficient_portfolio_headroom',
                'bound': bound, 'candidate_limit': target, 'delta_risk_usd': round(delta_risk, 6),
                'portfolio_remaining_usd': float(portfolio_remaining_usd),
            }
        if cluster_remaining_usd is not None and delta_risk > float(cluster_remaining_usd) + 1e-6:
            return {
                'action': 'reassess', 'reason': 'insufficient_cluster_headroom',
                'bound': bound, 'candidate_limit': target, 'delta_risk_usd': round(delta_risk, 6),
                'cluster_remaining_usd': float(cluster_remaining_usd),
            }

    return {
        'action': 'reprice',
        'original_limit': working_limit,
        'new_limit': target,
        'bound': bound,
        'remaining_r': ro.get('r'),
        'original_loss_usd': orig_loss,
        'new_loss_usd': new_total_loss,
        'max_dollar_risk_usd': max_risk,
        'original_notional_usd': orig_notional,
        'adjusted_notional_usd': adj_notional,
        'adjusted_rem_notional_usd': adj_rem_notional,
        'adjusted_qty': round(adj_qty, 12) if adj_qty is not None else None,
        'quantity_reduced': qty_reduced,
        'filled_notional_usd': filled_not,
        'passive_verified': passive_verified,
        'best_bid': bb,
        'best_ask': ba,
        'reason': 'bounded_passive_follow_qty_reduced' if qty_reduced else 'bounded_passive_follow',
    }


# ----------------------------------------- RC7 S1 shared execution & schedule helpers
DEFAULT_SYNTHETIC_SLIPPAGE_BPS = 5.0
STOP_POLICY_MODES = frozenset(('breakeven', 'breakeven_plus_fees', 'entry_mid'))


def resolve_plan_fee_and_slippage(
    plan: Dict[str, Any],
    *,
    default_synthetic_slippage_bps: float = DEFAULT_SYNTHETIC_SLIPPAGE_BPS,
) -> Dict[str, float]:
    """Single shared fee and synthetic-slippage resolver for live and offline replay."""
    sz = _sz(plan)
    maker = _num(sz.get('assumed_maker_bps'))
    taker = _num(sz.get('assumed_taker_bps'))
    assumed_slip = _num(sz.get('assumed_slippage_bps'))
    maker_bps = DEFAULT_MAKER_BPS if maker is None else max(0.0, maker)
    taker_bps = DEFAULT_TAKER_BPS if taker is None else max(0.0, taker)
    # Never silently assume 0.0 bps slippage for market/stop synthetic fallback when L2 is absent.
    synth_bps = (
        float(assumed_slip)
        if (assumed_slip is not None and assumed_slip > 0.0)
        else max(0.0, float(default_synthetic_slippage_bps))
    )
    return {
        'maker_bps': maker_bps,
        'taker_bps': taker_bps,
        'assumed_slippage_bps': 0.0 if assumed_slip is None else max(0.0, assumed_slip),
        'synthetic_slippage_bps': synth_bps,
    }


def compute_move_protection_stop(
    plan: Dict[str, Any],
    pos: Dict[str, Any],
    mr: Dict[str, Any],
) -> Optional[float]:
    """Deterministic MOVE_PROTECTION target stop calculator shared by live monitoring & offline recovery.

    Supports explicit `new_stop_level` and `stop_policy.mode` in
    `breakeven` | `breakeven_plus_fees` | `entry_mid`.
    Enforces protective direction (never widens an already tighter stop unless `allow_widen=True`).
    """
    import json as _json

    target_stop = _num(mr.get('new_stop_level'))
    sp = mr.get('stop_policy')
    if target_stop is None and sp is None and isinstance(mr.get('target'), str) and mr['target'] in STOP_POLICY_MODES:
        sp = {'mode': mr['target'], 'offset_bps': float(mr.get('offset_bps') or 0.0)}
    direction = str(pos.get('direction') or plan.get('direction') or 'long')
    if target_stop is None and isinstance(sp, dict):
        mode = sp.get('mode')
        off_bps = float(_num(sp.get('offset_bps')) or 0.0)
        entry_px = _num(pos.get('entry_avg_price'))
        if entry_px is None or entry_px <= 0:
            return None
        sz = _sz(plan)
        ep = _ep(plan)
        if mode == 'breakeven':
            base_px = entry_px
        elif mode == 'breakeven_plus_fees':
            try:
                pos_assump = _json.loads(pos.get('assumptions_json') or '{}')
            except Exception:
                pos_assump = {}
            fees = resolve_plan_fee_and_slippage(plan)
            entry_fee_bps = (
                float(pos_assump['applied_fee_bps'])
                if _num(pos_assump.get('applied_fee_bps')) is not None
                else (
                    fees['maker_bps']
                    if pos_assump.get('slippage_model') == 'passive_limit'
                    else fees['taker_bps']
                )
            )
            exit_fee_bps = fees['taker_bps']
            fee_pad_bps = entry_fee_bps + exit_fee_bps + off_bps
            base_px = entry_px * (
                1.0 + fee_pad_bps / 10_000.0 if direction == 'long' else 1.0 - fee_pad_bps / 10_000.0
            )
            off_bps = 0.0
        elif mode == 'entry_mid':
            rlo = _num(ep.get('region_low'))
            rhi = _num(ep.get('region_high'))
            base_px = ((rlo + rhi) / 2.0) if (rlo is not None and rhi is not None) else entry_px
        else:
            base_px = None
        if base_px is not None:
            target_stop = round(
                base_px * (1.0 + off_bps / 10_000.0 if direction == 'long' else 1.0 - off_bps / 10_000.0),
                8,
            )
    if target_stop is None or target_stop <= 0:
        return None
    cur_stop = _num(pos.get('stop_level'))
    if cur_stop is not None and not bool(mr.get('allow_widen')):
        # Protective move must not loosen an already tighter stop.
        if direction == 'long' and target_stop < cur_stop - EPS:
            return None
        if direction == 'short' and target_stop > cur_stop + EPS:
            return None
    return round(float(target_stop), 8)


def evaluate_effective_reassessment_schedule(
    store: Any,
    prec: Dict[str, Any],
    *,
    now_ms: int,
    current_price: Optional[float] = None,
    include_horizon: bool = True,
    open_position: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Single canonical effective reassessment deadline evaluator shared by live, recovery & Tier 3.

    Honors persisted `continue` schedules (`next_reassessment_ts` / `material_change_only`)
    while ensuring genuine material overrides (regime revision change for non-idiosyncratic plans,
    price move >= `material_change_bps`, or newly entered urgent stop proximity <= 35 bps)
    remain immediately actionable.
    """
    plan = prec.get('plan') or {}
    clocks = plan.get('clocks') or {}
    pid = prec['plan_id']
    state = str(prec.get('state') or '')
    is_open = state in ('SIM_PARTIAL_FILL', 'SIM_POSITION_OPEN', 'SIM_PARTIAL_EXIT')
    sched = store.get_reassessment_schedule(pid) if hasattr(store, 'get_reassessment_schedule') else {}
    if not isinstance(sched, dict):
        sched = {}

    def _material_override() -> Tuple[Optional[str], Optional[str]]:
        dep = prec.get('dependency') or plan.get('market_dependency_profile') or {}
        is_idio = (
            dep.get('btc_sensitivity') == 'low_idiosyncratic'
            and dep.get('eth_sensitivity') == 'low_idiosyncratic'
        )
        cur_reg = store.current_regime_revision() if hasattr(store, 'current_regime_revision') else None
        if (
            cur_reg is not None
            and sched.get('regime_rev_at_ack') is not None
            and int(cur_reg) != int(sched['regime_rev_at_ack'])
            and not is_idio
        ):
            return f'reassess_material_regime:{cur_reg}', 'regime_revision_changed'
        wakes = plan.get('wake_triggers') or {}
        min_move_bps = float(_num(wakes.get('material_change_bps')) or (50.0 if is_open else 75.0))
        px_ack = _num(sched.get('price_at_ack'))
        px_now = _num(current_price)
        if min_move_bps > 0 and px_ack and px_ack > 0 and px_now and px_now > 0:
            move_bps = abs(px_now - px_ack) / px_ack * 10_000.0
            if move_bps >= min_move_bps:
                ack_ref = int(sched.get('acknowledged_at_ms') or clocks.get('reassessment_deadline_ts') or now_ms)
                return f'reassess_material_move:{ack_ref}', 'material_price_move'
        if is_open and px_now and px_now > 0:
            pos = open_position if open_position is not None else (
                store.get_open_position(pid) if hasattr(store, 'get_open_position') else None
            )
            stop_lv = _num((pos or {}).get('stop_level') or (plan.get('stops_and_targets') or {}).get('stop_level'))
            if stop_lv and stop_lv > 0:
                stop_dist_bps = abs(px_now - stop_lv) / px_now * 10_000.0
                prev_dist = _num(sched.get('stop_dist_bps_at_ack'))
                if stop_dist_bps <= 35.0 and (prev_dist is None or prev_dist > 35.0):
                    ack_ref = int(sched.get('acknowledged_at_ms') or clocks.get('reassessment_deadline_ts') or now_ms)
                    return f'reassess_stop_proximity:{ack_ref}', 'urgent_stop_proximity'
        return None, None

    # 1. Open-position management horizon check (honors acknowledged horizon continue schedule too)
    horizon_ts = clocks.get('position_management_horizon_ts')
    if include_horizon and is_open and horizon_ts and now_ms >= int(horizon_ts):
        h_int = int(horizon_ts)
        horizon_acked = bool(
            sched
            and (
                sched.get('acknowledged_horizon_ts') == h_int
                or (
                    sched.get('acknowledged_at_ms') is not None
                    and int(sched['acknowledged_at_ms']) >= h_int
                    and (sched.get('next_reassessment_ts') is not None or sched.get('material_change_only'))
                )
            )
        )
        if not horizon_acked:
            return {
                'due': True,
                'effective_deadline_ts': h_int,
                'episode_key': f'horizon_deadline:{h_int}',
                'reason': 'position_management_horizon_reached',
                'basis': 'position_management_horizon',
                'override_reason': None,
            }
        ov_ep, ov_reason = _material_override()
        if ov_ep is not None:
            return {
                'due': True,
                'effective_deadline_ts': h_int,
                'episode_key': ov_ep,
                'reason': 'position_management_horizon_reached',
                'basis': 'horizon_material_override',
                'override_reason': ov_reason,
            }
        if sched.get('material_change_only'):
            return {
                'due': False,
                'effective_deadline_ts': None,
                'episode_key': None,
                'reason': None,
                'basis': 'horizon_material_change_only_acknowledged',
                'override_reason': None,
            }
        next_ts = sched.get('next_reassessment_ts')
        if next_ts is not None and now_ms < int(next_ts):
            return {
                'due': False,
                'effective_deadline_ts': int(next_ts),
                'episode_key': None,
                'reason': None,
                'basis': 'horizon_continue_schedule_acknowledged',
                'override_reason': None,
            }
        eff_key_ts = int(next_ts) if next_ts is not None else h_int
        return {
            'due': True,
            'effective_deadline_ts': eff_key_ts,
            'episode_key': f'horizon_deadline:{eff_key_ts}',
            'reason': 'position_management_horizon_reached',
            'basis': 'horizon_continue_schedule_due',
            'override_reason': None,
        }

    # 2. Reassessment deadline check (base plan clock + persisted continue schedule)
    dl = clocks.get('reassessment_deadline_ts')
    if not dl or now_ms < int(dl):
        return {
            'due': False,
            'effective_deadline_ts': int(dl) if dl else None,
            'episode_key': None,
            'reason': None,
            'basis': 'not_yet_due',
            'override_reason': None,
        }
    dl_int = int(dl)
    dl_acked = bool(
        sched
        and (
            sched.get('acknowledged_deadline_ts') == dl_int
            or (
                sched.get('acknowledged_at_ms') is not None
                and int(sched['acknowledged_at_ms']) >= dl_int
                and (sched.get('next_reassessment_ts') is not None or sched.get('material_change_only'))
            )
        )
    )
    if not dl_acked:
        return {
            'due': True,
            'effective_deadline_ts': dl_int,
            'episode_key': f'reassess_deadline:{dl_int}',
            'reason': 'reassessment_deadline_reached',
            'basis': 'base_deadline',
            'override_reason': None,
        }
    ov_ep, ov_reason = _material_override()
    if ov_ep is not None:
        return {
            'due': True,
            'effective_deadline_ts': int(sched['next_reassessment_ts']) if sched.get('next_reassessment_ts') is not None else dl_int,
            'episode_key': ov_ep,
            'reason': 'reassessment_deadline_reached',
            'basis': 'material_override',
            'override_reason': ov_reason,
        }
    if sched.get('material_change_only'):
        return {
            'due': False,
            'effective_deadline_ts': None,
            'episode_key': None,
            'reason': None,
            'basis': 'material_change_only_acknowledged',
            'override_reason': None,
        }
    next_ts = sched.get('next_reassessment_ts')
    if next_ts is not None and now_ms < int(next_ts):
        return {
            'due': False,
            'effective_deadline_ts': int(next_ts),
            'episode_key': None,
            'reason': None,
            'basis': 'continue_schedule_acknowledged',
            'override_reason': None,
        }
    eff_key_ts = int(next_ts) if next_ts is not None else dl_int
    return {
        'due': True,
        'effective_deadline_ts': eff_key_ts,
        'episode_key': f'reassess_deadline:{eff_key_ts}',
        'reason': 'reassessment_deadline_reached',
        'basis': 'continue_schedule_due',
        'override_reason': None,
    }
