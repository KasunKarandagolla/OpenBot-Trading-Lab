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
        raise ValueError('would double count spread')
    if extra_spread_bps is not None and slippage_includes_spread is not False:
        raise ValueError('spread semantics unknown')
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
