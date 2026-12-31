"""Pure scenario arithmetic. No trading decisions, market acquisition or order construction."""
import math


def number(value, name, *, positive=False, nonnegative=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{name}: finite number required')
    if (positive and value <= 0) or (nonnegative and value < 0):
        raise ValueError(f'{name}: invalid sign')
    return float(value)


def direction_sign(direction):
    if direction not in ('long', 'short'):
        raise ValueError('scenario requires explicit long or short direction')
    return 1 if direction == 'long' else -1


def interval(values):
    return {'min': min(values), 'max': max(values)} if values else None


def bps_to_pct(bps):
    """Convert basis points to percentage (12 bps = 0.12%)."""
    return number(bps, 'bps') / 100.0


def pct_to_bps(pct):
    """Convert percentage to basis points (0.12% = 12 bps)."""
    return number(pct, 'pct') * 100.0


def geometry(direction, entry_low, entry_high, invalidation, references):
    """Fixed analytical levels, not executable stops. Endpoint extrema are exact
    for these linear/fractional functions where risk is positive throughout.
    Different invalidation/cost regimes require separate scenarios.
    References are researcher-selected, not inferred here.
    """
    s = direction_sign(direction)
    lo, hi, inv = (number(v, n, positive=True) for v, n in
                   [(entry_low, 'entry_low'), (entry_high, 'entry_high'), (invalidation, 'invalidation')])
    if lo > hi:
        raise ValueError('entry region reversed')
    if not isinstance(references, list):
        raise ValueError('references must be a list')
    points = sorted(set([lo, hi]))
    risks = [s * (e-inv) for e in points]
    valid = min(risks) > 0
    out = {'direction': direction, 'entry_region': {'low': lo, 'high': hi},
           'analytical_invalidation': inv, 'denominator': 'entry_price',
           'risk_price': interval(risks), 'risk_pct': interval([100*r/e for r,e in zip(risks,points)]),
           'risk_positive_entire_region': valid, 'references': [], 'expectancy_estimate': False}
    seen = set()
    for ref in references:
        if not isinstance(ref, dict) or not isinstance(ref.get('id'), str) or not ref['id'].strip() or ref['id'] in seen:
            raise ValueError('unique nonempty reference id required')
        seen.add(ref['id'])
        p = number(ref.get('level'), 'reference level', positive=True)
        rooms = [s*(p-e) for e in points]
        out['references'].append({'id': ref['id'], 'level': p, 'room_price': interval(rooms),
            'room_pct': interval([100*r/e for r,e in zip(rooms,points)]),
            'gross_r': interval([r/k for r,k in zip(rooms, risks)]) if valid else None,
            'relation': 'ahead_entire_region' if min(rooms)>0 else 'behind_entire_region' if max(rooms)<0 else 'intersects_entry_region'})
    out['references'].sort(key=lambda x:s*x['level'])
    return out


def settlements_for_horizon(horizon_ms, cadence_hours):
    """Funding settlement count bounds for a holding horizon (cadence-matched).

    Phase within the cadence interval is generally unknown, so the count
    is a range: floor(horizon/cadence) full intervals always elapse, and
    at most one extra settlement can fall inside the horizon.
    """
    if type(horizon_ms) is not int or horizon_ms < 0:
        raise ValueError('nonnegative integer horizon_ms required')
    cadence = number(cadence_hours, 'cadence_hours', positive=True)
    cadence_ms = cadence * 3600_000.0
    full = int(horizon_ms // cadence_ms)
    return {'horizon_ms': horizon_ms, 'cadence_hours': cadence,
            'settlements_min': full, 'settlements_max': full + (1 if horizon_ms % cadence_ms else 0),
            'settlements_expected': round(horizon_ms / cadence_ms, 6),
            'basis': 'cadence_bounds_phase_unknown_not_forecast'}


def carry_sensitivity(direction, rate_pct, cadence_hours, settlements):
    """Positive cost = paid; negative cost = received. No rate forecast.
    Settlement count must be explicitly supplied; duration alone does not determine it.
    """
    s = direction_sign(direction)
    rate = number(rate_pct, 'rate_pct')
    cadence = number(cadence_hours, 'cadence_hours', positive=True)
    if type(settlements) is not int or settlements < 0:
        raise ValueError('nonnegative integer settlements required')
    return {'cost_pct': s*rate*settlements, 'cost_bps': s*rate*settlements*100.0, 'rate_pct': rate, 'cadence_hours': cadence,
            'settlements': settlements, 'assumption': 'unchanged_rate_sensitivity_not_forecast'}


def reference_friction(direction, slippage, *, fee_rt_bps=None, carry_cost_pct=None,
                       extra_spread_bps=None, slippage_includes_spread=None):
    """Snapshot sensitivity at supplied reference size; no extrapolation.
    Unknown cost components stay unknown. Separate fees/carry/spread assumptions.
    """
    direction_sign(direction)
    if not isinstance(slippage, dict):
        raise ValueError('slippage must be object')
    status = slippage.get('status')
    if status not in ('measured','unknown','unacquired','unavailable','incomplete','not_applicable','partial','discrepant','timed_out','not_attempted'):
        raise ValueError('unknown slippage status')
    size = buy = sell = None
    if status == 'measured':
        size = number(slippage.get('notional_usd'), 'notional_usd', positive=True)
        buy = None if slippage.get('buy_bps') is None else number(slippage['buy_bps'], 'buy_bps', nonnegative=True)
        sell = None if slippage.get('sell_bps') is None else number(slippage['sell_bps'], 'sell_bps', nonnegative=True)
        if buy is None and sell is None:
            raise ValueError('measured slippage requires at least one side')
    elif any(slippage.get(k) is not None for k in ('buy_bps','sell_bps')):
        raise ValueError('unmeasured slippage cannot supply values')
    if slippage_includes_spread is not None and type(slippage_includes_spread) is not bool:
        raise ValueError('spread inclusion must be boolean or null')
    if slippage_includes_spread is True and extra_spread_bps is not None:
        # WP4 4.08: Treat explicit 0 / 0.0 extra_spread_bps as semantically equivalent to null (no double counting);
        # reject only strictly positive extra_spread_bps when spread is already included in mid-referenced slippage.
        es_val = number(extra_spread_bps, 'extra_spread_bps', nonnegative=True)
        if es_val > 0.0:
            raise ValueError(
                'would double count spread: slippage_includes_spread=true already includes half-spread from mid; '
                'set extra_spread_bps=null (or 0.0) when passing measured mid-referenced slippage (e.g. native_l2_depth)'
            )
        extra_spread_bps = None
    if extra_spread_bps is not None and slippage_includes_spread is not False:
        es_val = number(extra_spread_bps, 'extra_spread_bps', nonnegative=True)
        if es_val == 0.0 and slippage_includes_spread is None:
            extra_spread_bps = None
        else:
            raise ValueError(
                'spread semantics unknown: set slippage_includes_spread=false before supplying extra_spread_bps, '
                'or omit extra_spread_bps when spread is already included or unverified'
            )
    spread = (0.0 if slippage_includes_spread is True else None if extra_spread_bps is None else number(extra_spread_bps,'extra_spread_bps',nonnegative=True))
    fee = None if fee_rt_bps is None else number(fee_rt_bps,'fee_rt_bps',nonnegative=True)
    carry = None if carry_cost_pct is None else 100*number(carry_cost_pct,'carry_cost_pct')
    costs = [buy,sell,spread,fee,carry]
    total_bps = sum(costs) if all(x is not None for x in costs) else None
    entry_sl = buy if direction == 'long' else sell
    exit_sl = sell if direction == 'long' else buy
    if status == 'measured' and entry_sl is not None and exit_sl is not None:
        rt_sl_bps = entry_sl + exit_sl
        sl_only = {
            'status': 'measured',
            'notional_usd': size,
            'entry_slippage_bps': entry_sl,
            'exit_slippage_bps': exit_sl,
            'round_trip_slippage_bps': rt_sl_bps,
            'round_trip_slippage_pct': rt_sl_bps / 100.0,
            'excludes_fees_and_carry': True,
            'basis': 'measured_orderbook_slippage_only_excludes_fees_and_carry',
        }
    elif status == 'measured' and (entry_sl is not None or exit_sl is not None):
        sl_only = {
            'status': 'partial',
            'notional_usd': size,
            'entry_slippage_bps': entry_sl,
            'exit_slippage_bps': exit_sl,
            'round_trip_slippage_bps': None,
            'round_trip_slippage_pct': None,
            'excludes_fees_and_carry': True,
            'basis': 'partial_orderbook_slippage_one_side_missing',
        }
    else:
        sl_only = {
            'status': 'unavailable',
            'notional_usd': None,
            'entry_slippage_bps': None,
            'exit_slippage_bps': None,
            'round_trip_slippage_bps': None,
            'round_trip_slippage_pct': None,
            'excludes_fees_and_carry': True,
            'basis': f'slippage_{status}',
        }
    component_statuses = {
        'entry_slippage': 'measured' if entry_sl is not None else 'unavailable',
        'exit_slippage': 'measured' if exit_sl is not None else 'unavailable',
        'fee': 'estimated' if fee is not None else 'unavailable',
        'spread': ('included_in_slippage' if slippage_includes_spread is True else 'estimated' if extra_spread_bps is not None else 'unavailable'),
        'carry': 'estimated' if carry is not None else 'unavailable',
    }
    return {'status': status, 'notional_usd':size, 'entry_slippage_bps':entry_sl,
            'exit_slippage_bps':exit_sl,'fee_assumption_bps_rt':fee,
            'fee_source':('assumed_config' if fee is not None else None),
            'verified_account_fees':None,
            'additional_spread_assumption_bps':spread,'carry_sensitivity_bps':carry,
            'total_sensitivity_bps':total_bps,
            'total_sensitivity_pct':(total_bps/100.0 if total_bps is not None else None),
            'slippage_only_sensitivity': sl_only,
            'component_statuses': component_statuses,
            'unknown_components':[k for k,v in zip(('buy','sell','spread','fee','carry'),costs) if v is None],
            'scope':'reference_snapshot_not_fill_or_size_recommendation'}


def adjusted_geometry(direction, entry_low, entry_high, invalidation, destination,
                      favorable_cost_pct, adverse_cost_pct):
    """Fixed percentage-of-entry path costs; distinct favorable/adverse assumptions.
    Unknown costs => no net R. Signed carry allowed; invalid net risk => no ratio.
    """
    g = geometry(direction,entry_low,entry_high,invalidation,[{'id':'destination','level':destination}])
    if favorable_cost_pct is None or adverse_cost_pct is None:
        return {'net_r':None,'reason':'unknown_cost'}
    f = number(favorable_cost_pct,'favorable_cost_pct')/100
    a = number(adverse_cost_pct,'adverse_cost_pct')/100
    s = direction_sign(direction)
    pts = sorted(set([float(entry_low),float(entry_high)]))
    risks = [s*(e-invalidation)+a*e for e in pts]
    rewards = [s*(destination-e)-f*e for e in pts]
    return {'net_r': interval([v/r for v,r in zip(rewards,risks)]) if g['risk_positive_entire_region'] and min(risks)>0 else None,
            'net_risk_price':interval(risks),'net_reward_price':interval(rewards),
            'scope':'fixed_path_cost_sensitivity_not_expectancy'}


def slippage_only_adjusted_geometry(direction, entry_low, entry_high, invalidation, destination, friction_obj):
    """Compute slippage-only net R from measured orderbook slippage without fabricating fees/carry."""
    sl_only = (friction_obj or {}).get('slippage_only_sensitivity') if isinstance(friction_obj, dict) else None
    if not isinstance(sl_only, dict) or sl_only.get('status') != 'measured':
        return {'status': 'unavailable', 'slippage_only_net_r': None, 'excludes_fees_and_carry': True,
                'reason': (sl_only or {}).get('basis', 'measured_slippage_unavailable')}
    rt_pct = sl_only['round_trip_slippage_pct']
    adj = adjusted_geometry(direction, entry_low, entry_high, invalidation, destination, rt_pct, rt_pct)
    return {
        'status': 'measured',
        'slippage_only_net_r': adj.get('net_r'),
        'round_trip_slippage_bps': sl_only['round_trip_slippage_bps'],
        'excludes_fees_and_carry': True,
        'scope': 'measured_slippage_only_net_r_not_actual_net_expectancy',
    }


def _validate_book_side(levels, side_name, *, descending):
    if not isinstance(levels, list) or not levels:
        return None, f'empty_{side_name}'
    parsed = []
    seen_prices = set()
    prev_px = None
    for row in levels:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            return None, f'malformed_{side_name}_level'
        try:
            px = float(row[0])
            qty = float(row[1])
        except (TypeError, ValueError):
            return None, f'non_numeric_{side_name}_level'
        if not (math.isfinite(px) and math.isfinite(qty)) or px <= 0 or qty <= 0:
            return None, f'nonpositive_or_nonfinite_{side_name}_level'
        if px in seen_prices:
            return None, f'duplicate_{side_name}_price'
        seen_prices.add(px)
        if prev_px is not None:
            if descending and px >= prev_px:
                return None, f'unsorted_{side_name}_levels'
            if (not descending) and px <= prev_px:
                return None, f'unsorted_{side_name}_levels'
        prev_px = px
        parsed.append((px, qty))
    return parsed, None


def _walk_book_for_notional(levels, notional_usd, mid_price, is_buy):
    rem_quote = float(notional_usd)
    filled_quote = 0.0
    filled_base = 0.0
    levels_consumed = 0
    for px, qty in levels:
        lvl_quote = px * qty
        levels_consumed += 1
        if lvl_quote >= rem_quote:
            take_base = rem_quote / px
            filled_base += take_base
            filled_quote += rem_quote
            rem_quote = 0.0
            break
        filled_base += qty
        filled_quote += lvl_quote
        rem_quote -= lvl_quote
    fully_covered = (rem_quote <= 1e-9)
    vwap = (filled_quote / filled_base) if filled_base > 0 else None
    if fully_covered and vwap is not None and mid_price > 0:
        # Adverse slippage measured directly from mid ALREADY includes half-spread.
        adverse_bps = ((vwap - mid_price) / mid_price * 10000.0) if is_buy else ((mid_price - vwap) / mid_price * 10000.0)
        adverse_bps = round(max(0.0, adverse_bps), 4)
    else:
        adverse_bps = None
    return {
        'requestedNotionalQuote': float(notional_usd),
        'achievedNotionalQuote': round(filled_quote, 6),
        'achievedQtyBase': round(filled_base, 8),
        'coverageRatio': round(min(1.0, filled_quote / float(notional_usd)), 6) if notional_usd > 0 else 0.0,
        'fullyCoveredByObservedDepth': fully_covered,
        'vwap': round(vwap, 8) if vwap is not None else None,
        'referenceMid': round(mid_price, 8),
        'adverseSlippageBpsFromMid': adverse_bps,
        'slippageIncludesHalfSpread': True,
        'levelsConsumed': levels_consumed,
        'status': 'measured' if fully_covered else 'insufficient_depth',
    }


def compute_native_l2_slippage(
    orderbook,
    symbol,
    *,
    notionals_usd=(10000.0, 100000.0),
    operating_size_usd=None,
    observed_ms=None,
    cutoff_ms=None,
):
    """Qualified native L2 orderbook depth impact calculator (Blueprint §3.5).
    Rejects empty, crossed, unsorted, duplicate, or non-finite books.
    Reports insufficient depth honestly without extrapolation or double-counting half-spread.
    Keeps unknown fees null.
    """
    if not isinstance(orderbook, dict):
        return {'symbol': symbol, 'status': 'invalid_book', 'reason': 'orderbook_must_be_dict', 'method': 'native_l2_depth', 'fee_assumption_bps_rt': None}
    if orderbook.get('symbol') not in (None,symbol):
        return {'symbol':symbol,'status':'invalid_book','reason':'symbol_mismatch','method':'native_l2_depth','fee_assumption_bps_rt':None}
    event=orderbook.get('E',orderbook.get('T'))
    if event is not None:
        if type(event) is not int or event<=0 or (observed_ms is not None and event>observed_ms):
            return {'symbol':symbol,'status':'invalid_book','reason':'invalid_exchange_clock','method':'native_l2_depth','fee_assumption_bps_rt':None}
        received_ms=observed_ms
        observed_ms=event
    else:received_ms=observed_ms
    bids, b_err = _validate_book_side(orderbook.get('bids'), 'bids', descending=True)
    if b_err:
        return {'symbol': symbol, 'status': 'invalid_book', 'reason': b_err, 'method': 'native_l2_depth', 'fee_assumption_bps_rt': None}
    asks, a_err = _validate_book_side(orderbook.get('asks'), 'asks', descending=False)
    if a_err:
        return {'symbol': symbol, 'status': 'invalid_book', 'reason': a_err, 'method': 'native_l2_depth', 'fee_assumption_bps_rt': None}
    best_bid = bids[0][0]
    best_ask = asks[0][0]
    if best_bid >= best_ask:
        return {'symbol': symbol, 'status': 'invalid_book', 'reason': 'crossed_or_locked_book', 'best_bid': best_bid, 'best_ask': best_ask, 'method': 'native_l2_depth', 'fee_assumption_bps_rt': None}
    mid = (best_bid + best_ask) / 2.0
    spread_bps = round(((best_ask - best_bid) / mid) * 10000.0, 4)

    sizes = []
    if operating_size_usd is not None:
        sizes.append(number(operating_size_usd, 'operating_size_usd', positive=True))
    for n in (notionals_usd or ()):
        sizes.append(number(n, 'notional_usd', positive=True))
    unique_sizes = sorted(set(sizes))
    if not unique_sizes:
        raise ValueError('at least one positive notional size required')

    tiers = []
    for sz in unique_sizes:
        buy_est = _walk_book_for_notional(asks, sz, mid, is_buy=True)
        sell_est = _walk_book_for_notional(bids, sz, mid, is_buy=False)
        tiers.append({
            'notional_usd': sz,
            'is_operating_size': bool(operating_size_usd is not None and math.isclose(sz, float(operating_size_usd), rel_tol=1e-9)),
            'buy': buy_est,
            'sell': sell_est,
            'round_trip_slippage_bps_illustration': (
                round(buy_est['adverseSlippageBpsFromMid'] + sell_est['adverseSlippageBpsFromMid'], 4)
                if (buy_est['fullyCoveredByObservedDepth'] and sell_est['fullyCoveredByObservedDepth'])
                else None
            ),
            'slippage_includes_spread': True,
            'fully_covered_both_sides': bool(buy_est['fullyCoveredByObservedDepth'] and sell_est['fullyCoveredByObservedDepth']),
        })

    primary_tier = next((t for t in tiers if t['is_operating_size']), tiers[-1])
    return {
        'symbol': symbol,
        'status': 'measured' if any(t['fully_covered_both_sides'] for t in tiers) else 'insufficient_depth',
        'method': 'native_l2_depth',
        'best_bid': best_bid,
        'best_ask': best_ask,
        'reference_mid': round(mid, 8),
        'spread_bps': spread_bps,
        'slippage_includes_spread': True,
        'fee_assumption_bps_rt': None,
        'executionEstimate': {'buy': primary_tier['buy'], 'sell': primary_tier['sell']},
        'tiers': tiers,
        'observed_ms': observed_ms if observed_ms is not None else orderbook.get('E') or orderbook.get('T'),
        'live_observed_ms': observed_ms if observed_ms is not None else orderbook.get('E') or orderbook.get('T'),
        'cutoff_ms': cutoff_ms,
        'received_ms': received_ms,
        'clock_source': 'exchange_event' if event is not None else 'retrieval_clock',
        'provenance': {
            'method': 'native_l2_depth',
            'source_type': 'native_public_orderbook',
            'non_equivalent_to': ['basis_orderbook_read', 'realized_execution_fill'],
            'note': 'Displayed snapshot liquidity only; adverse slippage from mid already includes half-spread; fees unknown remain null.',
        },
    }


def _normalize_batch_targets(sc):
    """Extract ordered (target_price, target_id, role) list from targets or references."""
    raw_targets = sc.get('targets')
    out = []
    if isinstance(raw_targets, list) and raw_targets:
        for i, item in enumerate(raw_targets):
            if isinstance(item, dict):
                lvl = number(item.get('level'), f'targets[{i}].level', positive=True)
                tid = str(item.get('id') or f't{i + 1}')
                role = item.get('role')
            else:
                lvl = number(item, f'targets[{i}]', positive=True)
                tid = f't{i + 1}'
                role = None
            out.append({'id': tid, 'level': lvl, 'role': role})
        return out
    refs = sc.get('references')
    if isinstance(refs, list) and refs:
        for i, ref in enumerate(refs):
            if isinstance(ref, dict) and 'level' in ref:
                lvl = number(ref.get('level'), f'references[{i}].level', positive=True)
                out.append({'id': str(ref.get('id') or f'ref{i + 1}'), 'level': lvl, 'role': ref.get('role')})
    if not out and sc.get('destination') is not None:
        out.append({'id': 'destination', 'level': number(sc['destination'], 'destination', positive=True), 'role': 'destination'})
    return out


def _evaluate_single_scenario(sc):
    """Evaluate one candidate scenario deterministically using c05_semantics (read-only)."""
    import c05_semantics as sem

    if not isinstance(sc, dict):
        raise ValueError('scenario must be an object')
    sid = sc.get('id') or sc.get('symbol') or 'scenario'
    symbol = sc.get('symbol')
    direction = sc.get('direction')
    direction_sign(direction)

    lo = number(sc.get('entry_low'), 'entry_low', positive=True)
    hi = number(sc.get('entry_high'), 'entry_high', positive=True)
    if lo > hi:
        raise ValueError('entry region reversed')
    invalidation = number(sc.get('invalidation'), 'invalidation', positive=True)
    stop_raw = sc.get('stop_level')
    if stop_raw is not None:
        stop_level = number(stop_raw, 'stop_level', positive=True)
        stop_source = 'stop_level'
    else:
        stop_level = invalidation
        stop_source = 'invalidation_level'

    intended_raw = sc.get('intended_entry')
    if intended_raw is None:
        intended_raw = sc.get('limit_price')
    intended_entry = number(intended_raw, 'intended_entry', positive=True) if intended_raw is not None else (lo + hi) / 2.0
    intended_source = 'authored' if intended_raw is not None else 'region_midpoint'

    # 1. Geometry over full entry region [entry_low, entry_high]
    refs_in = sc.get('references')
    target_items = _normalize_batch_targets(sc)
    geom_refs = []
    if isinstance(refs_in, list) and refs_in:
        seen_ids = set()
        for r in refs_in:
            rid = r.get('id')
            if rid not in seen_ids:
                seen_ids.add(rid)
                geom_refs.append({'id': rid, 'level': r['level']})
    else:
        geom_refs = [{'id': t['id'], 'level': t['level']} for t in target_items]
    geom = geometry(direction, lo, hi, invalidation, geom_refs)

    # 2. Funding settlements & carry sensitivity (optional; never forecasts rates)
    settlements_info = None
    carry_info = None
    funding_in = sc.get('funding')
    if isinstance(funding_in, dict):
        cadence_h = funding_in.get('cadence_hours')
        settle_count = funding_in.get('settlements')
        if funding_in.get('horizon_ms') is not None and cadence_h is not None:
            settlements_info = settlements_for_horizon(funding_in['horizon_ms'], cadence_h)
            if settle_count is None:
                settle_count = settlements_info['settlements_max']
        if funding_in.get('rate_pct') is not None and cadence_h is not None and settle_count is not None:
            carry_info = carry_sensitivity(direction, funding_in['rate_pct'], cadence_h, int(settle_count))

    # 3. Role-aware fees & slippage (consistent with c05_semantics; assumed_config only)
    entry_role = str(sc.get('entry_role') or 'maker').lower()
    exit_role = str(sc.get('exit_role') or 'taker').lower()
    if entry_role not in ('maker', 'taker'):
        raise ValueError(f'invalid entry_role: {entry_role!r}')
    if exit_role not in ('maker', 'taker'):
        raise ValueError(f'invalid exit_role: {exit_role!r}')
    maker_bps = number(sc['maker_bps'], 'maker_bps', nonnegative=True) if sc.get('maker_bps') is not None else sem.DEFAULT_MAKER_BPS
    taker_bps = number(sc['taker_bps'], 'taker_bps', nonnegative=True) if sc.get('taker_bps') is not None else sem.DEFAULT_TAKER_BPS
    fee_rt_bps = sc.get('fee_rt_bps')
    if fee_rt_bps is None:
        fee_rt_bps = (maker_bps if entry_role == 'maker' else taker_bps) + (maker_bps if exit_role == 'maker' else taker_bps)
    else:
        fee_rt_bps = number(fee_rt_bps, 'fee_rt_bps', nonnegative=True)

    friction_info = None
    slippage_in = sc.get('slippage')
    if isinstance(slippage_in, dict):
        friction_info = reference_friction(
            direction,
            slippage_in,
            fee_rt_bps=fee_rt_bps,
            carry_cost_pct=(carry_info['cost_pct'] if carry_info is not None else sc.get('carry_cost_pct')),
            extra_spread_bps=sc.get('extra_spread_bps'),
            slippage_includes_spread=sc.get('slippage_includes_spread'),
        )

    # Effective one-way slippage for c05_semantics.scenario_economics
    if sc.get('slippage_bps') is not None:
        slip_one_way_bps = number(sc['slippage_bps'], 'slippage_bps', nonnegative=True)
        slip_basis = 'explicit_slippage_bps'
    elif friction_info and friction_info.get('slippage_only_sensitivity', {}).get('status') == 'measured':
        slip_one_way_bps = friction_info['slippage_only_sensitivity']['round_trip_slippage_bps'] / 2.0
        slip_basis = 'measured_l2_half_round_trip'
    else:
        slip_one_way_bps = 0.0
        slip_basis = 'none_supplied'

    # 4. Adjusted region geometry & slippage-only net R
    dest_raw = sc.get('destination')
    destination = number(dest_raw, 'destination', positive=True) if dest_raw is not None else (target_items[-1]['level'] if target_items else None)
    adjusted_info = None
    slippage_only_info = None
    if destination is not None:
        if friction_info is not None:
            slippage_only_info = slippage_only_adjusted_geometry(direction, lo, hi, invalidation, destination, friction_info)
        fav_pct = sc.get('favorable_cost_pct')
        adv_pct = sc.get('adverse_cost_pct')
        if fav_pct is None and adv_pct is None:
            total_bps = (friction_info or {}).get('total_sensitivity_bps')
            if total_bps is not None:
                fav_pct = total_bps / 100.0
                adv_pct = total_bps / 100.0
            else:
                carry_bps = carry_info['cost_bps'] if carry_info is not None else 0.0
                est_bps = fee_rt_bps + 2.0 * slip_one_way_bps + carry_bps
                fav_pct = est_bps / 100.0
                adv_pct = est_bps / 100.0
        adjusted_info = adjusted_geometry(direction, lo, hi, invalidation, destination, fav_pct, adv_pct)

    # 5. c05_semantics multi-target + partial allocation + sizing economics
    target_prices = [t['level'] for t in target_items]
    n_targets = len(target_prices)
    allocs = None
    if n_targets:
        raw_alloc = sc.get('target_allocations')
        if raw_alloc is not None:
            if not isinstance(raw_alloc, list) or len(raw_alloc) != n_targets:
                raise ValueError('target_allocations length must match target count')
            parsed_alloc = [number(a, f'target_allocations[{i}]', positive=True) for i, a in enumerate(raw_alloc)]
            if sum(parsed_alloc) > 1.0 + 1e-6:
                raise ValueError('target_allocations total cannot exceed 1.0')
            allocs = sem.target_allocations({'target_allocations': parsed_alloc}, n_targets)
        else:
            allocs = sem.target_allocations({}, n_targets)

    notional_usd = number(sc['notional_usd'], 'notional_usd', positive=True) if sc.get('notional_usd') is not None else None
    max_risk_usd = number(sc['max_dollar_risk_usd'], 'max_dollar_risk_usd', positive=True) if sc.get('max_dollar_risk_usd') is not None else None
    funding_bps = carry_info['cost_bps'] if carry_info is not None else (number(sc['funding_bps'], 'funding_bps') if sc.get('funding_bps') is not None else None)
    after_partial_stop = number(sc['after_partial_stop'], 'after_partial_stop', positive=True) if sc.get('after_partial_stop') is not None else None

    sem_econ = None
    if target_prices:
        sem_econ = sem.scenario_economics(
            direction=direction,
            entry=intended_entry,
            stop=stop_level,
            targets_=target_prices,
            allocations=allocs,
            notional_usd=notional_usd,
            entry_role=entry_role,
            exit_role=exit_role,
            maker_bps=maker_bps,
            taker_bps=taker_bps,
            slippage_bps=slip_one_way_bps,
            funding_bps=funding_bps if funding_bps is not None else 0.0,
            after_partial_stop=after_partial_stop,
        )
        sem_econ['stop_source'] = stop_source
        sem_econ['entry_source'] = intended_source
        sem_econ['slippage_basis'] = slip_basis
        sem_econ['funding_basis'] = 'assumed_sensitivity' if funding_bps is not None else 'excluded_unknown'
        sem_econ['assumed_funding_bps'] = funding_bps
        sem_econ['verified_account_fees'] = None
        if max_risk_usd is not None and sem_econ.get('risk_per_unit_net') and sem_econ['risk_per_unit_net'] > 0:
            max_qty = max_risk_usd / sem_econ['risk_per_unit_net']
            sem_econ['sizing_at_max_risk'] = {
                'max_dollar_risk_usd': max_risk_usd,
                'implied_quantity': max_qty,
                'implied_notional_usd': max_qty * intended_entry,
            }

    # 6. Comparative entry scenarios (resting vs aggressive / user-supplied entries)
    comparative = []
    comp_in = sc.get('comparative_entries')
    if target_prices:
        if isinstance(comp_in, list) and comp_in:
            for ce in comp_in:
                if not isinstance(ce, dict):
                    continue
                ce_px = number(ce.get('price'), 'comparative_entries.price', positive=True)
                ce_role = str(ce.get('entry_role') or entry_role).lower()
                if ce_role not in ('maker', 'taker'):
                    raise ValueError(f'invalid comparative entry_role: {ce_role!r}')
                ce_econ = sem.scenario_economics(
                    direction=direction,
                    entry=ce_px,
                    stop=stop_level,
                    targets_=target_prices,
                    allocations=allocs,
                    notional_usd=notional_usd,
                    entry_role=ce_role,
                    exit_role=exit_role,
                    maker_bps=maker_bps,
                    taker_bps=taker_bps,
                    slippage_bps=slip_one_way_bps,
                    funding_bps=funding_bps if funding_bps is not None else 0.0,
                    after_partial_stop=after_partial_stop,
                )
                comparative.append({'label': str(ce.get('label') or f'{ce_role}@{ce_px}'), 'entry_role': ce_role, 'economics': ce_econ})
        else:
            auto_pts = [
                ('region_low', lo, entry_role),
                (intended_source, intended_entry, entry_role),
                ('region_high', hi, entry_role),
            ]
            seen_pts = set()
            for lbl, px, role in auto_pts:
                key = (round(px, 12), role)
                if key in seen_pts:
                    continue
                seen_pts.add(key)
                ce_econ = sem.scenario_economics(
                    direction=direction,
                    entry=px,
                    stop=stop_level,
                    targets_=target_prices,
                    allocations=allocs,
                    notional_usd=notional_usd,
                    entry_role=role,
                    exit_role=exit_role,
                    maker_bps=maker_bps,
                    taker_bps=taker_bps,
                    slippage_bps=slip_one_way_bps,
                    funding_bps=funding_bps if funding_bps is not None else 0.0,
                    after_partial_stop=after_partial_stop,
                )
                comparative.append({'label': lbl, 'entry_role': role, 'economics': ce_econ})

    # Per-target leg summary mapped to caller IDs
    target_scenarios = []
    if sem_econ and sem_econ.get('legs'):
        for tmeta, leg in zip(target_items, sem_econ['legs']):
            target_scenarios.append({**tmeta, **leg})

    # WP03: Analytical overshoot-adjusted net_r for closed_bar invalidations and trigger-consistent net_r
    invalidation_mechanism = str(sc.get('invalidation_mechanism') or 'stop_order').strip().lower()
    expected_exit = stop_level
    overshoot_adjusted_net_r = None
    if invalidation_mechanism == 'closed_bar' and sc.get('invalidation_atr') is not None:
        inv_atr = number(sc['invalidation_atr'], 'invalidation_atr', positive=True)
        overshoot_mult = float(sc.get('overshoot_atr_multiplier', 0.5))
        if direction == 'long':
            expected_exit = max(1e-12, stop_level - overshoot_mult * inv_atr)
        else:
            expected_exit = stop_level + overshoot_mult * inv_atr
        if sem_econ and target_prices:
            ov_econ = sem.scenario_economics(
                direction=direction,
                entry=intended_entry,
                stop=expected_exit,
                targets_=target_prices,
                allocations=allocs,
                notional_usd=notional_usd,
                entry_role=entry_role,
                exit_role=exit_role,
                maker_bps=maker_bps,
                taker_bps=taker_bps,
                slippage_bps=slip_one_way_bps,
                funding_bps=funding_bps if funding_bps is not None else 0.0,
                after_partial_stop=after_partial_stop,
            )
            overshoot_adjusted_net_r = ov_econ.get('net_r')

    net_r_at_trigger = None
    expected_achievable_entry = None
    net_r_at_achievable_entry = None
    combined_adverse_net_r = None
    if sc.get('trigger_price') is not None and sem_econ and target_prices:
        trig_px = number(sc['trigger_price'], 'trigger_price', positive=True)
        tr_econ = sem.scenario_economics(
            direction=direction,
            entry=trig_px,
            stop=stop_level,
            targets_=target_prices,
            allocations=allocs,
            notional_usd=notional_usd,
            entry_role=entry_role,
            exit_role=exit_role,
            maker_bps=maker_bps,
            taker_bps=taker_bps,
            slippage_bps=slip_one_way_bps,
            funding_bps=funding_bps if funding_bps is not None else 0.0,
            after_partial_stop=after_partial_stop,
        )
        net_r_at_trigger = tr_econ.get('net_r')
        adverse_entry_bps = float(sc.get('post_trigger_adverse_bps', slip_one_way_bps or 0.0))
        if sc.get('expected_achievable_entry') is not None:
            expected_achievable_entry = number(sc['expected_achievable_entry'], 'expected_achievable_entry', positive=True)
        else:
            mult = (1.0 + adverse_entry_bps / 10_000.0) if direction == 'long' else max(1e-9, 1.0 - adverse_entry_bps / 10_000.0)
            expected_achievable_entry = trig_px * mult
        ach_econ = sem.scenario_economics(
            direction=direction,
            entry=expected_achievable_entry,
            stop=stop_level,
            targets_=target_prices,
            allocations=allocs,
            notional_usd=notional_usd,
            entry_role=entry_role,
            exit_role=exit_role,
            maker_bps=maker_bps,
            taker_bps=taker_bps,
            slippage_bps=slip_one_way_bps,
            funding_bps=funding_bps if funding_bps is not None else 0.0,
            after_partial_stop=after_partial_stop,
        )
        net_r_at_achievable_entry = ach_econ.get('net_r')
        if expected_exit != stop_level:
            comb_econ = sem.scenario_economics(
                direction=direction,
                entry=expected_achievable_entry,
                stop=expected_exit,
                targets_=target_prices,
                allocations=allocs,
                notional_usd=notional_usd,
                entry_role=entry_role,
                exit_role=exit_role,
                maker_bps=maker_bps,
                taker_bps=taker_bps,
                slippage_bps=slip_one_way_bps,
                funding_bps=funding_bps if funding_bps is not None else 0.0,
                after_partial_stop=after_partial_stop,
            )
            combined_adverse_net_r = comb_econ.get('net_r')

    result = {
        'id': sid,
        'symbol': symbol,
        'status': 'ok',
        'direction': direction,
        'entry_region': {'low': lo, 'high': hi},
        'intended_entry': intended_entry,
        'intended_entry_source': intended_source,
        'analytical_invalidation': invalidation,
        'executable_stop': stop_level,
        'stop_source': stop_source,
        'invalidation_mechanism': invalidation_mechanism,
        'expected_exit': expected_exit,
        'overshoot_adjusted_net_r': overshoot_adjusted_net_r,
        'net_r_at_trigger': net_r_at_trigger,
        'expected_achievable_entry': expected_achievable_entry,
        'net_r_at_achievable_entry': net_r_at_achievable_entry,
        'combined_adverse_net_r': combined_adverse_net_r,
        'destination': destination,
        'geometry': geom,
        'settlements': settlements_info,
        'carry': carry_info,
        'friction': friction_info,
        'adjusted': adjusted_info,
        'slippage_only_adjusted': slippage_only_info,
        'c05_semantics_economics': sem_econ,
        'target_scenarios': target_scenarios,
        'comparative_entries': comparative,
        'fee_source': 'assumed_config',
        'verified_account_fees': None,
        'scoring_applied': False,
    }
    if sc.get('max_chase_level') is not None and sc.get('reference_price') is not None:
        chase = number(sc['max_chase_level'], 'max_chase_level', positive=True)
        price = number(sc['reference_price'], 'reference_price', positive=True)
        result['reachability_sensitivity'] = {
            'reference_price': price, 'max_chase_level': chase,
            'beyond_chase_at_reference': direction_sign(direction) * (price - chase) > 0,
            'scope': 'supplied_reference_only_recheck_eligible_evidence_at_activation',
        }
    return result


def evaluate_scenarios_batch(scenarios):
    """Batched deterministic scenario economics across multiple candidates (RC5 §26 / D-10).

    Reuses ``c05_semantics.scenario_economics`` for C04/C05 parity.  No universal R
    thresholds, no scoring, no trading recommendations, and isolated per-item errors.
    """
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError('scenarios must be a non-empty list')
    if len(scenarios) > 64:
        raise ValueError('scenarios batch limited to 64 items per call')
    results = []
    errors = 0
    for idx, sc in enumerate(scenarios):
        sid = sc.get('id') or sc.get('symbol') or f'scenario_{idx}' if isinstance(sc, dict) else f'scenario_{idx}'
        try:
            results.append(_evaluate_single_scenario(sc))
        except (ValueError, TypeError, KeyError) as exc:
            errors += 1
            results.append({
                'id': sid,
                'symbol': sc.get('symbol') if isinstance(sc, dict) else None,
                'status': 'error',
                'error': f'{type(exc).__name__}: {exc}',
            })
    return {
        'schema': 'openbot-c04-scenario-batch-v1',
        'semantics_source': 'c05_semantics',
        'scenario_count': len(scenarios),
        'ok_count': len(scenarios) - errors,
        'error_count': errors,
        'scoring_applied': False,
        'fee_source': 'assumed_config',
        'verified_account_fees': None,
        'results': results,
        'note': 'Deterministic arithmetic only; no universal R thresholds, scoring, or trade selection.',
    }
