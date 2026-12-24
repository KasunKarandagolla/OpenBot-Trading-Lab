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
from typing import Any, Dict, List, Optional, Tuple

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


def is_long(direction: Optional[str]) -> bool:
    return (direction or 'long') != 'short'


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
    fee = lambda role: None if role is None else (maker if role == 'maker' else taker)  # noqa: E731
    return {
        'entry_fee_bps': fee(entry_role) or 0.0,
        'exit_fee_bps': fee(exit_role) or 0.0,
        'slippage_bps': slip,
        'entry_role': entry_role,
        'exit_role': exit_role,
        'fee_source': 'assumed_config',  # never claims verified account fees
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
) -> Dict[str, Any]:
    """Deterministic gross/net R and USD for one entry/stop/target scenario (no thresholds)."""
    sign = 1.0 if direction == 'long' else -1.0
    risk_gross = sign * (entry - stop)
    fee = lambda r: maker_bps if r == 'maker' else taker_bps  # noqa: E731
    entry_cost = entry * (fee(entry_role) + slippage_bps) / 10_000.0
    exit_fee = fee(exit_role)
    alloc = allocations or ([1.0 / len(targets_)] * len(targets_) if targets_ else [])
    legs, w_reward_gross, w_cost = [], 0.0, 0.0
    for tp, a in zip(targets_, alloc):
        g = sign * (tp - entry)
        c = tp * (exit_fee + slippage_bps) / 10_000.0
        w_reward_gross += a * g
        w_cost += a * c
        legs.append({'target': tp, 'allocation': a, 'gross_r': (g / risk_gross) if risk_gross > 0 else None,
                     'net_r': ((g - entry_cost - c) / (risk_gross + entry_cost + stop * (exit_fee + slippage_bps) / 10_000.0))
                     if risk_gross > 0 else None})
    stop_cost = stop * (taker_bps + slippage_bps) / 10_000.0  # stop executes as taker
    net_risk = risk_gross + entry_cost + stop_cost
    net_reward = w_reward_gross - entry_cost - w_cost
    out = {
        'direction': direction, 'entry': entry, 'stop': stop,
        'risk_per_unit_gross': risk_gross, 'risk_per_unit_net': net_risk,
        'weighted_reward_gross': w_reward_gross, 'weighted_reward_net': net_reward,
        'gross_r': (w_reward_gross / risk_gross) if risk_gross > 0 else None,
        'net_r': (net_reward / net_risk) if net_risk > 0 else None,
        'stop_distance_bps': (risk_gross / entry * 10_000.0) if entry > 0 else None,
        'legs': legs, 'fee_source': 'assumed_config', 'funding_bps': funding_bps,
    }
    if notional_usd and entry > 0:
        qty = notional_usd / entry
        out.update(quantity=qty, loss_at_stop_usd=qty * net_risk + notional_usd * funding_bps / 10_000.0,
                   expected_reward_usd=qty * net_reward)
    return out


# ---------------------------------------------------------- compile consistency
def check_plan_consistency(plan: Dict[str, Any], *, direction: Optional[str]) -> List[Dict[str, str]]:
    """Mathematical / semantic consistency of a ``prepare`` plan.

    Severity ``error`` = internally impossible or ambiguous (reject with repair
    hint).  ``warn`` = valid but worth surfacing.  A pullback whose entry has not
    yet developed is *not* an issue; only self-contradiction is.
    """
    d = 'long' if is_long(direction) else 'short'
    sign = 1.0 if d == 'long' else -1.0
    ep, sat, sz, mmc = _ep(plan), _sat(plan), _sz(plan), _mmc(plan)
    issues: List[Dict[str, str]] = []

    def add(sev: str, path: str, code: str, msg: str, hint: str = ''):
        issues.append({'severity': sev, 'path': path, 'code': code, 'message': msg, 'repair_hint': hint})

    lo, hi = _num(ep.get('region_low')), _num(ep.get('region_high'))
    ie = _num(ep.get('intended_entry_price'))
    if ie is not None and lo is not None and hi is not None and not (lo - EPS <= ie <= hi + EPS):
        add('error', 'entry_policy.intended_entry_price', 'intended_entry_outside_core_region',
            f'intended_entry_price {ie} lies outside core region [{lo}, {hi}]',
            'move intended_entry_price inside the core region or widen the core region')
    rp = resting_price(plan, d)
    stop = resolve_stop(plan)
    inval, stp = _num(sat.get('invalidation_level')), _num(sat.get('stop_level'))
    ref_entry = ie if ie is not None else rp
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
                # Is the authored requirement reachable at the author's own intended entry (resting economics)?
                ro = remaining_opportunity(plan, direction=d, current_price=ref_entry,
                                           entry_price_override=ref_entry)
                best = lo if d == 'long' else hi
                best_ro = remaining_opportunity(plan, direction=d, current_price=best, entry_price_override=best) \
                    if best is not None else ro
                if ro['status'] == 'ok' and ro['r'] < min_r:
                    reachable_somewhere = best_ro['status'] == 'ok' and best_ro['r'] >= min_r
                    add('error', 'entry_policy.missed_move_cancel.min_remaining_r_ratio', 'min_remaining_r_unreachable_at_intended_entry',
                        f"net remaining R at the intended/resting entry {ref_entry} to destination {dp} (stop {stop['price']}) is "
                        f"{ro['r']:.3f} < required {min_r}"
                        + ('; only reachable at the best core-region edge' if reachable_somewhere else ''),
                        'lower min_remaining_r_ratio, move the destination further (if the thesis supports it), tighten the executable '
                        'stop, or move the intended entry - do not silently change the destination')
    # modeled loss at stop vs authorized dollar risk
    notional, max_risk = _num(sz.get('reference_notional_usd')), _num(sz.get('max_dollar_risk_usd'))
    if notional and max_risk and ref_entry and stop['price'] is not None and sign * (ref_entry - stop['price']) > 0:
        costs = cost_assumptions(plan, entry_role='maker' if entry_mode(plan, d, None) == 'resting' else 'taker')
        loss = notional * (sign * (ref_entry - stop['price']) / ref_entry
                           + (costs['entry_fee_bps'] + costs['exit_fee_bps'] + 2 * costs['slippage_bps']) / 10_000.0)
        if loss > max_risk * 1.0 + 1e-6:
            add('error', 'sizing_and_costs', 'modeled_stop_loss_exceeds_max_dollar_risk',
                f'modeled loss at the executable stop ${loss:.2f} exceeds max_dollar_risk_usd ${max_risk:.2f} '
                f'(notional ${notional:.2f})', 'reduce reference_notional_usd, tighten the stop, or raise the authorized risk')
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
) -> Dict[str, Any]:
    """Bounded passive follow of the market.  Result ``action``: hold | reprice | reassess.

    reprice  -> new passive limit within authorized elastic bound and still economically valid
    reassess -> market has moved beyond the authorized bound: material change for LLM judgment
    (invalidation / destination-reached / chase breach are handled by the missed-move guard,
    never by repricing).
    """
    d = 'long' if is_long(direction) else 'short'
    bound = elastic_bound(plan, d, tick_size=tick_size, volatility_bps=volatility_bps)
    if bound is None:
        return {'action': 'hold', 'reason': 'elastic_repricing_not_authorized'}
    sign = 1.0 if d == 'long' else -1.0
    min_step = tick_size or 0.0
    # market has not moved away: nothing to do
    if sign * (current_price - working_limit) <= 0:
        return {'action': 'hold', 'reason': 'market_at_or_through_working_limit'}
    target = min(current_price, bound) if d == 'long' else max(current_price, bound)
    if tick_size:
        steps = math.floor(target / tick_size + EPS) if d == 'long' else math.ceil(target / tick_size - EPS)
        target = steps * tick_size
    if sign * (target - working_limit) <= min_step - EPS or sign * (target - working_limit) <= 0:
        reason = 'at_elastic_bound' if sign * (current_price - bound) > 0 else 'below_min_step'
        return {'action': 'reassess' if reason == 'at_elastic_bound' else 'hold', 'reason': reason, 'bound': bound}
    ro = remaining_opportunity(plan, direction=d, current_price=current_price, entry_price_override=target)
    min_r = _num(_mmc(plan).get('min_remaining_r_ratio'))
    if min_r is not None and ro['status'] == 'ok' and ro['r'] < min_r:
        return {'action': 'reassess', 'reason': 'repriced_economics_below_guard', 'bound': bound, 'remaining_r': ro['r']}
    return {'action': 'reprice', 'new_limit': target, 'bound': bound, 'remaining_r': ro.get('r'), 'reason': 'bounded_passive_follow'}
