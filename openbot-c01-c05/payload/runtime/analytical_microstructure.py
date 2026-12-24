"""Native Python analytical microstructure & anchored VWAP approximations (WP2 hardened).

Fixes Finding 06:
- Missing taker-buy data NEVER becomes artificial selling pressure: bars missing
  `tq`/`tb` are excluded from delta accumulation and tracked explicitly in
  `missing_bars`, `unknown_volume_quote`, `coverage_ratio`, and `coverage_status`.
- Stale anchored VWAP is NEVER labelled valid: when `cutoff_ms` is supplied, the
  session anchor is computed from `cutoff_ms` (not `seg[-1]['t']`). If no closed
  bars exist in the current UTC daily/weekly session, returns `status='unavailable'`
  with explicit `reason='no_closed_bars_in_current_session'`.
- Strict epistemic provenance (`status='bar_approximated'`, `tick_reconciled=False`)
  preserved on all bar-derived approximations.
"""
from __future__ import annotations

import math
import statistics as st

import comp01_core as core
import c03_math as cm


DAY_MS = 86_400_000
WEEK_MS = 7 * DAY_MS
MONDAY_EPOCH_OFFSET_MS = 4 * DAY_MS


def utc_session_anchor_ms(ts_ms: int, anchor_kind: str) -> int:
    core._integer(ts_ms, 'ts_ms', 0)
    if anchor_kind == 'daily_utc':
        return (ts_ms // DAY_MS) * DAY_MS
    if anchor_kind == 'weekly_utc':
        shifted = ts_ms - MONDAY_EPOCH_OFFSET_MS
        if shifted < 0:
            return 0
        return (shifted // WEEK_MS) * WEEK_MS + MONDAY_EPOCH_OFFSET_MS
    raise ValueError(f"unsupported anchor_kind: {anchor_kind} (expected 'daily_utc' or 'weekly_utc')")


def anchored_session_vwap(
    rows: list[dict],
    *,
    anchor_kind: str = 'daily_utc',
    cutoff_ms: int | None = None,
) -> dict:
    """Exact quote/base VWAP anchored to UTC daily (00:00) or weekly (Mon 00:00) open.

    Anchors to `cutoff_ms` when provided so stale prior-session candles can NEVER
    be falsely labelled `status='ok'` for the current session.
    """
    seg = core.closed_bars(rows, cutoff_ms)
    if not seg:
        return {
            'status': 'insufficient',
            'construct_type': 'anchored_session_vwap',
            'anchor_kind': anchor_kind,
            'vwap': None,
            'formula_bound': True,
            'limitations': ['No closed bars available at or before cutoff_ms.'],
        }

    ref_ts = cutoff_ms if cutoff_ms is not None else seg[-1]['t']
    anchor_start = utc_session_anchor_ms(ref_ts, anchor_kind)

    # Guard against stale candles ending before the current UTC session started
    if seg[-1]['t'] < anchor_start:
        return {
            'status': 'unavailable',
            'reason': 'no_closed_bars_in_current_session',
            'construct_type': 'anchored_session_vwap',
            'anchor_kind': anchor_kind,
            'anchor_start_ms': anchor_start,
            'last_available_open_ms': seg[-1]['t'],
            'last_available_close_ms': seg[-1]['ct'],
            'vwap': None,
            'formula_bound': True,
            'limitations': [
                f'Latest closed bar ({seg[-1]["ct"]}) precedes current {anchor_kind} anchor ({anchor_start}); stale prior-session VWAP not substituted.'
            ],
        }

    if seg[0]['t'] > anchor_start:
        return {
            'status': 'insufficient',
            'reason': 'window_starts_after_session_anchor',
            'construct_type': 'anchored_session_vwap',
            'anchor_kind': anchor_kind,
            'anchor_start_ms': anchor_start,
            'first_available_open_ms': seg[0]['t'],
            'vwap': None,
            'formula_bound': True,
            'limitations': [
                f'Window starts after {anchor_kind} boundary ({anchor_start}); partial-session VWAP not substituted.'
            ],
        }

    if cutoff_ms is not None and len(seg) >= 1:
        step_ms = (seg[-1]['t'] - seg[-2]['t']) if len(seg) >= 2 else (seg[-1]['ct'] - seg[-1]['t'] + 1)
        if step_ms > 0 and (int(cutoff_ms) - int(seg[-1]['ct'])) > 2 * step_ms:
            return {
                'status': 'stale_within_session',
                'reason': 'missing_recent_closed_bars_before_cutoff',
                'construct_type': 'anchored_session_vwap',
                'anchor_kind': anchor_kind,
                'anchor_start_ms': anchor_start,
                'last_available_open_ms': seg[-1]['t'],
                'last_available_close_ms': seg[-1]['ct'],
                'cutoff_ms': int(cutoff_ms),
                'staleness_ms': int(cutoff_ms) - int(seg[-1]['ct']),
                'vwap': None,
                'formula_bound': True,
                'limitations': [
                    f'Latest closed bar ({seg[-1]["ct"]}) lags cutoff ({cutoff_ms}) by more than 2 bar intervals; stale within-session VWAP not substituted.'
                ],
            }

    res = cm.anchored_vwap(seg, anchor_start, end_ms=seg[-1]['ct'] + 1, cutoff_ms=cutoff_ms)
    out = dict(res)
    out.update({
        'construct_type': 'anchored_session_vwap',
        'anchor_kind': anchor_kind,
        'anchor_start_ms': anchor_start,
        'formula_bound': True,
        'dynamic_reference': True,
        'limitations': [
            'Exact closed-bar quote/base VWAP from UTC session open; dynamic level evolves as new bars close.'
        ],
    })
    return out


def approximate_volume_profile(
    rows: list[dict],
    *,
    bins: int = 24,
    value_area_pct: float = 0.70,
    cutoff_ms: int | None = None,
    use_quote_volume: bool = True,
) -> dict:
    """Bar-derived Session/Range Volume Profile approximation (POC, VAH, VAL)."""
    core._integer(bins, 'bins', 4)
    if bins > 200:
        raise ValueError('bins exceeds safety limit (200)')
    if not (0.5 <= float(value_area_pct) <= 0.95):
        raise ValueError('value_area_pct must be in [0.5, 0.95]')

    seg = core.closed_bars(rows, cutoff_ms)
    if len(seg) < 2:
        return {
            'status': 'insufficient',
            'construct_type': 'bar_approximated_volume_profile',
            'tick_reconciled': False,
            'poc': None,
            'vah': None,
            'val': None,
            'limitations': ['At least 2 closed bars required for bar-approximated volume profile.'],
        }

    lo = min(float(r['l']) for r in seg)
    hi = max(float(r['h']) for r in seg)
    if not (math.isfinite(lo) and math.isfinite(hi)) or lo <= 0 or hi < lo:
        return {
            'status': 'invalid',
            'construct_type': 'bar_approximated_volume_profile',
            'tick_reconciled': False,
            'poc': None,
            'vah': None,
            'val': None,
            'limitations': ['Non-finite or invalid price bounds in closed bars.'],
        }

    vol_key = 'qv' if use_quote_volume else 'v'
    total_vol = sum(max(0.0, float(r.get(vol_key) or 0.0)) for r in seg)
    if total_vol <= 0:
        return {
            'status': 'unavailable',
            'construct_type': 'bar_approximated_volume_profile',
            'tick_reconciled': False,
            'poc': None,
            'vah': None,
            'val': None,
            'limitations': ['Zero total volume across closed window.'],
        }

    if hi == lo:
        return {
            'status': 'bar_approximated',
            'construct_type': 'bar_approximated_volume_profile',
            'tick_reconciled': False,
            'bar_count': len(seg),
            'from_open_ms': seg[0]['t'],
            'to_close_ms': seg[-1]['ct'],
            'price_low': lo,
            'price_high': hi,
            'bins': 1,
            'bin_width': 0.0,
            'volume_basis': 'quote_volume' if use_quote_volume else 'base_volume',
            'total_volume': total_vol,
            'poc': lo,
            'vah': hi,
            'val': lo,
            'value_area_pct_target': float(value_area_pct),
            'value_area_pct_actual': 1.0,
            'hvns': [lo],
            'lvns': [],
            'limitations': [
                'Bar-derived OHLCV uniform-range approximation; not a tick-reconciled volume profile or footprint.',
                'All bars shared an identical price level.',
            ],
        }

    width = (hi - lo) / bins
    bin_vols = [0.0] * bins
    for r in seg:
        v = max(0.0, float(r.get(vol_key) or 0.0))
        if v <= 0:
            continue
        bl = float(r['l'])
        bh = float(r['h'])
        if bh <= bl:
            idx = min(bins - 1, max(0, int((bl - lo) / width)))
            bin_vols[idx] += v
            continue
        span = bh - bl
        i0 = min(bins - 1, max(0, int((bl - lo) / width)))
        i1 = min(bins - 1, max(0, int((bh - lo) / width)))
        for idx in range(i0, i1 + 1):
            b_lo = lo + idx * width
            b_hi = lo + (idx + 1) * width
            overlap = max(0.0, min(bh, b_hi) - max(bl, b_lo))
            if overlap > 0:
                bin_vols[idx] += v * (overlap / span)

    poc_idx = max(range(bins), key=lambda i: bin_vols[i])
    poc_price = lo + (poc_idx + 0.5) * width

    target_va = total_vol * float(value_area_pct)
    va_vol = bin_vols[poc_idx]
    low_idx = poc_idx
    high_idx = poc_idx
    while va_vol < target_va and (low_idx > 0 or high_idx < bins - 1):
        left_v = bin_vols[low_idx - 1] if low_idx > 0 else -1.0
        right_v = bin_vols[high_idx + 1] if high_idx < bins - 1 else -1.0
        if right_v >= left_v:
            high_idx += 1
            va_vol += bin_vols[high_idx]
        else:
            low_idx -= 1
            va_vol += bin_vols[low_idx]

    val_price = lo + low_idx * width
    vah_price = lo + (high_idx + 1) * width

    mean_v = total_vol / bins
    hvns = [round(lo + (i + 0.5) * width, 10) for i, bv in enumerate(bin_vols) if bv >= 1.5 * mean_v]
    lvns = [round(lo + (i + 0.5) * width, 10) for i, bv in enumerate(bin_vols) if 0 < bv <= 0.4 * mean_v]

    return {
        'status': 'bar_approximated',
        'construct_type': 'bar_approximated_volume_profile',
        'tick_reconciled': False,
        'bar_count': len(seg),
        'from_open_ms': seg[0]['t'],
        'to_close_ms': seg[-1]['ct'],
        'price_low': lo,
        'price_high': hi,
        'bins': bins,
        'bin_width': width,
        'volume_basis': 'quote_volume' if use_quote_volume else 'base_volume',
        'total_volume': total_vol,
        'poc': poc_price,
        'vah': vah_price,
        'val': val_price,
        'value_area_pct_target': float(value_area_pct),
        'value_area_pct_actual': round(va_vol / total_vol, 6),
        'hvns': hvns[:6],
        'lvns': lvns[:6],
        'limitations': [
            'Bar-derived OHLCV uniform-range approximation; not a tick-reconciled volume profile or footprint.',
            'Assumes uniform volume distribution across each candle high-low range.',
        ],
    }


def candle_taker_delta_proxy(
    rows: list[dict],
    *,
    window_bars: int = 32,
    cutoff_ms: int | None = None,
) -> dict:
    """Candle-level taker-buy vs. implied taker-sell volume delta proxy.

    Bars with missing `tq`/`tb` fields are NEVER treated as zero buying; their
    volume is reported separately in `unknown_volume_quote` with explicit coverage.
    """
    core._integer(window_bars, 'window_bars', 1)
    seg = core.closed_bars(rows, cutoff_ms)
    if not seg:
        return {
            'status': 'insufficient',
            'construct_type': 'candle_taker_buy_delta_proxy',
            'tick_reconciled': False,
            'limitations': ['No closed bars available at or before cutoff_ms.'],
        }

    sub = seg[-window_bars:]
    measured_q = 0.0
    unknown_q = 0.0
    taker_buy_q = 0.0
    measured_b = 0.0
    taker_buy_b = 0.0
    measured_base_bars = 0
    missing_base_bars = 0
    measured_bars = 0
    missing_bars = 0
    pos_bars = 0
    neg_bars = 0
    cum_delta_q = 0.0

    for r in sub:
        qv = max(0.0, float(r.get('qv') or 0.0))
        v = max(0.0, float(r.get('v') or 0.0))
        tq_raw = r.get('tq')
        tb_raw = r.get('tb')
        if tq_raw is None and tb_raw is None:
            missing_bars += 1
            missing_base_bars += 1
            unknown_q += qv
            continue
        measured_bars += 1
        if tb_raw is not None:
            tb = max(0.0, min(v, float(tb_raw)))
            measured_base_bars += 1
            measured_b += v
            taker_buy_b += tb
        else:
            tb = None
            missing_base_bars += 1
        tq = max(0.0, min(qv, float(tq_raw))) if tq_raw is not None else max(0.0, min(qv, tb * float(r.get('c') or 0.0)))
        dq = 2.0 * tq - qv
        measured_q += qv
        taker_buy_q += tq
        cum_delta_q += dq
        if dq > 0:
            pos_bars += 1
        elif dq < 0:
            neg_bars += 1

    if measured_bars == 0 or measured_q <= 0:
        return {
            'status': 'unavailable',
            'construct_type': 'candle_taker_buy_delta_proxy',
            'tick_reconciled': False,
            'bar_count': len(sub),
            'measured_bars': measured_bars,
            'missing_bars': missing_bars,
            'coverage_ratio': 0.0,
            'coverage_status': 'unavailable',
            'unknown_volume_quote': unknown_q,
            'limitations': ['Kline taker-buy fields (tq/tb) are absent or zero volume in closed window.'],
        }

    total_q_all = measured_q + unknown_q
    coverage_ratio = round(measured_bars / len(sub), 6)
    volume_coverage_ratio = round(measured_q / total_q_all, 6) if total_q_all > 0 else 0.0
    coverage_status = 'complete' if missing_bars == 0 else 'partial'
    buy_ratio_q = taker_buy_q / measured_q
    net_delta_pct = (cum_delta_q / measured_q) * 100.0

    lims = [
        'Derived from Binance kline taker-buy fields; approximates aggressive flow without intrabar tick sequencing or passive resting-order absorption.'
    ]
    if missing_bars > 0:
        lims.insert(
            0,
            f'Partial taker-buy coverage ({measured_bars}/{len(sub)} bars); {unknown_q:.2f} quote volume has unknown buy/sell breakdown and is excluded from delta (not treated as selling).',
        )

    base_cov_status = 'complete' if missing_base_bars == 0 else ('partial' if measured_base_bars > 0 else 'unavailable')
    cum_delta_b = (2.0 * taker_buy_b - measured_b) if measured_base_bars > 0 else None
    if missing_base_bars > 0 and missing_bars == 0:
        lims.insert(0, f'Quote-only taker-buy coverage ({measured_base_bars}/{len(sub)} base bars); missing base taker-buy volume excluded from base delta.')
    return {
        'status': 'bar_approximated',
        'construct_type': 'candle_taker_buy_delta_proxy',
        'tick_reconciled': False,
        'bar_count': len(sub),
        'measured_bars': measured_bars,
        'missing_bars': missing_bars,
        'measured_base_bars': measured_base_bars,
        'missing_base_bars': missing_base_bars,
        'coverage_ratio': coverage_ratio,
        'volume_coverage_ratio': volume_coverage_ratio,
        'coverage_status': coverage_status,
        'base_coverage_status': base_cov_status,
        'from_open_ms': sub[0]['t'],
        'to_close_ms': sub[-1]['ct'],
        'total_quote_volume': total_q_all,
        'measured_quote_volume': measured_q,
        'unknown_volume_quote': unknown_q,
        'taker_buy_quote_volume': taker_buy_q,
        'cumulative_delta_quote': cum_delta_q,
        'cumulative_delta_base': cum_delta_b,
        'taker_buy_ratio': round(buy_ratio_q, 6),
        'net_delta_pct_of_measured_volume': round(net_delta_pct, 4),
        'net_delta_pct_of_volume': round(net_delta_pct, 4),
        'positive_delta_bars': pos_bars,
        'negative_delta_bars': neg_bars,
        'limitations': lims,
    }


# --- P02 reusable objective primitives (measurements only, no intent labels) ---

def participation_breadth(rows_by_symbol, *, cutoff_ms=None, window_bars=32):
    """Cross-sectional taker-delta breadth/dispersion over closed bars.

    Reuses candle_taker_delta_proxy per symbol. Symbols without measured
    taker-buy coverage are counted as unevaluated, never as zero flow.
    """
    per_symbol = {}
    evaluated = []
    for sym, rows in (rows_by_symbol or {}).items():
        res = candle_taker_delta_proxy(rows, window_bars=window_bars, cutoff_ms=cutoff_ms)
        per_symbol[sym] = res
        if res.get('status') == 'bar_approximated' and res.get('measured_quote_volume'):
            evaluated.append((sym, res))
    if not evaluated:
        return {'status': 'insufficient', 'construct_type': 'participation_breadth',
                'evaluated_symbols': 0, 'supplied_symbols': len(rows_by_symbol or {}),
                'limitations': ['No symbol had measured taker-buy coverage in the closed window.']}
    pcts = [r['net_delta_pct_of_measured_volume'] for _, r in evaluated]
    total_delta = sum(r['cumulative_delta_quote'] for _, r in evaluated)
    total_meas_q = sum(r['measured_quote_volume'] for _, r in evaluated)
    return {
        'status': 'ok', 'construct_type': 'participation_breadth',
        'evaluated_symbols': len(evaluated), 'supplied_symbols': len(rows_by_symbol or {}),
        'positive_delta_symbols': sum(1 for p in pcts if p > 0),
        'negative_delta_symbols': sum(1 for p in pcts if p < 0),
        'flat_delta_symbols': sum(1 for p in pcts if p == 0),
        'breadth_positive_share': round(sum(1 for p in pcts if p > 0) / len(pcts), 6),
        'mean_net_delta_pct': round(st.mean(pcts), 4),
        'median_net_delta_pct': round(st.median(pcts), 4),
        'dispersion_stdev_pct': round(st.pstdev(pcts), 4) if len(pcts) > 1 else 0.0,
        'quote_weighted_net_delta_pct': round(100.0 * total_delta / total_meas_q, 4) if total_meas_q else None,
        'per_symbol_net_delta_pct': {s: r['net_delta_pct_of_measured_volume'] for s, r in evaluated},
        'limitations': ['Bar taker-buy proxy breadth; missing taker-buy coverage is unevaluated, not zero flow.'],
    }


def effort_vs_result(rows, *, cutoff_ms=None):
    """Traded effort vs price result over closed bars (objective ratios).

    effort = measured taker delta and total quote volume; result =
    first-open to last-close displacement. Ratios are None when the
    displacement is zero (no division by a flat result).
    """
    seg = core.closed_bars(rows, cutoff_ms)
    if len(seg) < 2:
        return {'status': 'insufficient', 'construct_type': 'effort_vs_result',
                'limitations': ['At least 2 closed bars required.']}
    first_open = float(seg[0]['o'])
    last_close = float(seg[-1]['c'])
    if first_open <= 0 or not math.isfinite(first_open + last_close):
        return {'status': 'invalid', 'construct_type': 'effort_vs_result',
                'limitations': ['Invalid first/last prices.']}
    displacement_pct = round(100.0 * (last_close / first_open - 1.0), 6)
    path_pct = 0.0
    path_price = 0.0
    prev = first_open
    for r in seg:
        c = float(r['c'])
        if prev > 0:
            path_pct += abs(c / prev - 1.0) * 100.0
        path_price += abs(c - prev)
        prev = c
    delta = candle_taker_delta_proxy(seg, window_bars=len(seg), cutoff_ms=cutoff_ms)
    cum_delta_q = delta.get('cumulative_delta_quote') if delta.get('status') == 'bar_approximated' else None
    total_qv = sum(max(0.0, float(r.get('qv') or 0.0)) for r in seg)
    return {
        'status': 'ok', 'construct_type': 'effort_vs_result',
        'bar_count': len(seg), 'from_open_ms': seg[0]['t'], 'to_close_ms': seg[-1]['ct'],
        'displacement_pct': displacement_pct,
        'path_pct': round(path_pct, 6),
        'signed_efficiency': round((last_close - first_open) / path_price, 6) if path_price > 0 else None,
        'total_quote_volume': round(total_qv, 4),
        'cumulative_delta_quote': cum_delta_q,
        'delta_quote_per_pct_displacement': (
            round(cum_delta_q / displacement_pct, 4) if cum_delta_q is not None and displacement_pct != 0 else None),
        'quote_volume_per_pct_displacement': (
            round(total_qv / abs(displacement_pct), 4) if displacement_pct != 0 else None),
        'limitations': ['Ratios describe traded volume/delta relative to displacement; they do not identify intent or absorption.'],
    }


def _level_shift(current, prior):
    if current is None or prior is None:
        return None, None
    try:
        cur, pri = float(current), float(prior)
    except (TypeError, ValueError):
        return None, None
    if pri <= 0 or not (math.isfinite(cur) and math.isfinite(pri)):
        return None, None
    return round((cur - pri) / pri * 10000.0, 4), ('higher' if cur > pri else 'lower' if cur < pri else 'unchanged')


def value_migration(profile_current, profile_prior):
    """POC/VAH/VAL migration between two profiles (bps + direction)."""
    shifts, dirs = {}, {}
    for lvl in ('poc', 'vah', 'val'):
        shifts[lvl], dirs[lvl] = _level_shift(
            (profile_current or {}).get(lvl), (profile_prior or {}).get(lvl))
    if all(v is None for v in shifts.values()):
        return {'status': 'insufficient', 'construct_type': 'value_migration',
                'limitations': ['Both profiles must carry poc/vah/val numeric levels.']}
    return {'status': 'ok', 'construct_type': 'value_migration',
            'shift_bps': shifts, 'direction': dirs,
            'limitations': ['Level migration measurements only; no acceptance/rejection interpretation.']}


def profile_position(price, profile):
    """Factual position/distances of a price vs a profile's POC/VAH/VAL."""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return {'status': 'invalid', 'construct_type': 'profile_position', 'limitations': ['Invalid price.']}
    if p <= 0 or not math.isfinite(p):
        return {'status': 'invalid', 'construct_type': 'profile_position', 'limitations': ['Invalid price.']}
    dist = {}
    for lvl in ('poc', 'vah', 'val'):
        v = (profile or {}).get(lvl)
        try:
            fv = float(v)
        except (TypeError, ValueError):
            dist[lvl] = None
            continue
        dist[lvl] = round((p - fv) / fv * 10000.0, 4) if fv > 0 else None
    vah, val = (profile or {}).get('vah'), (profile or {}).get('val')
    try:
        fv, fl = float(vah), float(val)
        pos = 'inside_value_area' if fl <= p <= fv else ('above_value_area' if p > fv else 'below_value_area')
    except (TypeError, ValueError):
        pos = None
    return {'status': 'ok' if any(v is not None for v in dist.values()) else 'insufficient',
            'construct_type': 'profile_position', 'price': p,
            'distance_bps': dist, 'position_vs_value_area': pos,
            'limitations': ['Geometric position vs profile levels only.']}


def _series_time(r):
    for k in ('t', 'timestamp', 'start_ms', 'time'):
        v = r.get(k)
        if type(v) is int:
            return v
    return None


def flow_oi_co_movement(flow_rows, oi_rows, *, bucket_ms=None, price_rows=None):
    """Signed delta alongside base-OI change on aligned timestamps.

    Flow rows: {t|timestamp|start_ms, delta_quote|delta}. OI rows:
    {timestamp|t, sumOpenInterest|open_interest|oi}. Optional price rows
    {t|timestamp|start_ms, c|close} add first->last price change over the
    aligned window. Exact alignment unless bucket_ms floors all series
    to the same bucket.
    """
    def key(t):
        return (t // bucket_ms) * bucket_ms if bucket_ms else t
    deltas = {}
    for r in flow_rows or []:
        t = _series_time(r)
        d = r.get('delta_quote', r.get('delta'))
        if t is None or d is None:
            continue
        try:
            deltas[key(t)] = deltas.get(key(t), 0.0) + float(d)
        except (TypeError, ValueError):
            continue
    ois = {}
    for r in oi_rows or []:
        t = _series_time(r)
        v = r.get('sumOpenInterest', r.get('open_interest', r.get('oi')))
        if t is None or v is None:
            continue
        try:
            ois[key(t)] = float(v)
        except (TypeError, ValueError):
            continue
    common = sorted(set(deltas) & set(ois))
    if len(common) < 3:
        return {'status': 'insufficient', 'construct_type': 'flow_oi_co_movement',
                'aligned_points': len(common),
                'limitations': ['At least 3 aligned flow/OI points required.']}
    d_series = [deltas[t] for t in common]
    o_series = [ois[t] for t in common]
    corr = None
    if st.pstdev(d_series) > 0 and st.pstdev(o_series) > 0:
        corr = round(st.correlation(d_series, o_series), 6)
    oi_change_pct = None
    if o_series[0] > 0:
        oi_change_pct = round(100.0 * (o_series[-1] / o_series[0] - 1.0), 6)
    price_change_pct = None
    price_first = price_last = None
    if price_rows:
        prices = {}
        for r in price_rows:
            t = _series_time(r)
            v = r.get('c', r.get('close'))
            if t is None or v is None:
                continue
            try:
                prices[key(t)] = float(v)
            except (TypeError, ValueError):
                continue
        p_common = [t for t in common if t in prices]
        if len(p_common) >= 2 and prices[p_common[0]] > 0:
            price_first = prices[p_common[0]]
            price_last = prices[p_common[-1]]
            price_change_pct = round(100.0 * (price_last / price_first - 1.0), 6)
    return {
        'status': 'ok', 'construct_type': 'flow_oi_co_movement',
        'aligned_points': len(common),
        'from_ms': common[0], 'to_ms': common[-1],
        'sum_delta_quote': round(sum(d_series), 6),
        'oi_first': o_series[0], 'oi_last': o_series[-1],
        'oi_change_pct': oi_change_pct,
        'price_first': price_first, 'price_last': price_last,
        'price_change_pct': price_change_pct,
        'pearson_delta_oi': corr,
        'bucket_ms': bucket_ms,
        'limitations': ['Co-movement measurements only; correlation does not identify positioning intent or causality.'],
    }


# --- V4-specific primitives on CollectorV4Reader cards / exact 15m ladders ---

def _v4_quote_figures(card):
    """(estimated_delta_quote_usd, exact_quote_usd) from a V4 card's integer grid, or Nones.

    NOTE: `quote_usd` is exact from `quote_u / 10^(ps+qs)`.
    `delta_quote_usd` (`delta_base * vwap_price`) is an ESTIMATE, not exact
    executed quote-side delta, because buy/sell VWAPs can differ within a window.
    """
    try:
        ps, qs = int(card['grid'][0]), int(card['grid'][1])
        delta_u = card['delta_units']
        quote_u = card['vwap_fraction'][0]
        total_u = card['vwap_fraction'][1]
        if total_u <= 0:
            return None, None
        vwap_price = float(card.get('vwap_price_display') or (quote_u / total_u / (10 ** ps)))
        return delta_u / (10 ** qs) * vwap_price, quote_u / (10 ** (ps + qs))
    except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError):
        return None, None


def v4_flow_breadth(cards, cohorts=None):
    """Executed-flow breadth/dispersion across V4 cards (exact delta fractions).

    Cards with no retained records or zero total are unevaluated, never
    zero flow. Cohort quote weighting uses each card's own exact grid.
    """
    evaluated, unevaluated = [], []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        frac = card.get('delta_fraction')
        if card.get('quality') == 'unavailable' or not frac or not frac[1]:
            unevaluated.append(card.get('symbol'))
            continue
        pct = 100.0 * float(frac[0]) / float(frac[1])
        dq, q = _v4_quote_figures(card)
        evaluated.append({'symbol': card.get('symbol'), 'net_delta_pct': round(pct, 6),
                          'delta_quote_usd': dq, 'quote_usd': q})
    if not evaluated:
        return {'status': 'insufficient', 'construct_type': 'v4_flow_breadth',
                'evaluated_symbols': 0, 'unevaluated_symbols': unevaluated,
                'limitations': ['No V4 card had retained executed flow with nonzero total.']}
    pcts = [e['net_delta_pct'] for e in evaluated]
    dq_sum = sum(e['delta_quote_usd'] for e in evaluated if e['delta_quote_usd'] is not None)
    q_sum = sum(e['quote_usd'] for e in evaluated if e['quote_usd'] is not None)
    out = {
        'status': 'ok', 'construct_type': 'v4_flow_breadth',
        'evaluated_symbols': len(evaluated), 'unevaluated_symbols': unevaluated,
        'positive_delta_symbols': sum(1 for p in pcts if p > 0),
        'negative_delta_symbols': sum(1 for p in pcts if p < 0),
        'flat_delta_symbols': sum(1 for p in pcts if p == 0),
        'breadth_positive_share': round(sum(1 for p in pcts if p > 0) / len(pcts), 6),
        'mean_net_delta_pct': round(st.mean(pcts), 4),
        'median_net_delta_pct': round(st.median(pcts), 4),
        'dispersion_stdev_pct': round(st.pstdev(pcts), 4) if len(pcts) > 1 else 0.0,
        'quote_weighted_net_delta_pct': round(100.0 * dq_sum / q_sum, 4) if q_sum else None,
        'delta_quote_usd_basis': 'estimated_base_delta_times_vwap',
        'quote_usd_basis': 'exact_v4_quote_units',
        'per_symbol_net_delta_pct': {e['symbol']: e['net_delta_pct'] for e in evaluated},
        'limitations': [
            'Exact V4 executed base-unit delta fractions per symbol; unavailable cards are unevaluated, not zero flow.',
            'Quote-weighted delta_quote_usd is estimated via delta_base * window_vwap_price (not exact executed quote-side delta); total quote_usd is exact.',
        ],
    }
    if cohorts:
        by_sym = {e['symbol']: e for e in evaluated}
        cohort_out = {}
        for name, syms in cohorts.items():
            members = [by_sym[s] for s in syms if s in by_sym]
            if not members:
                cohort_out[name] = {'evaluated_symbols': 0}
                continue
            cp = [m['net_delta_pct'] for m in members]
            cdq = sum(m['delta_quote_usd'] for m in members if m['delta_quote_usd'] is not None)
            cq = sum(m['quote_usd'] for m in members if m['quote_usd'] is not None)
            cohort_out[name] = {
                'evaluated_symbols': len(members),
                'breadth_positive_share': round(sum(1 for p in cp if p > 0) / len(cp), 6),
                'mean_net_delta_pct': round(st.mean(cp), 4),
                'quote_weighted_net_delta_pct': round(100.0 * cdq / cq, 4) if cq else None,
            }
        out['cohorts'] = cohort_out
    return out


def v4_delta_displacement(card, first_open, last_close):
    """Net executed delta (USD) per unit of price displacement for one V4 card."""
    try:
        fo, lc = float(first_open), float(last_close)
    except (TypeError, ValueError):
        return {'status': 'invalid', 'construct_type': 'v4_delta_displacement',
                'limitations': ['Invalid first/last prices.']}
    if fo <= 0 or not math.isfinite(fo + lc):
        return {'status': 'invalid', 'construct_type': 'v4_delta_displacement',
                'limitations': ['Invalid first/last prices.']}
    displacement_pct = round(100.0 * (lc / fo - 1.0), 6)
    dq, q = _v4_quote_figures(card or {})
    return {
        'status': 'ok', 'construct_type': 'v4_delta_displacement',
        'symbol': (card or {}).get('symbol'),
        'displacement_pct': displacement_pct,
        'delta_quote_usd': round(dq, 4) if dq is not None else None,
        'delta_quote_usd_basis': 'estimated_base_delta_times_vwap',
        'quote_usd': round(q, 4) if q is not None else None,
        'quote_usd_basis': 'exact_v4_quote_units',
        'delta_quote_per_pct_displacement': (
            round(dq / displacement_pct, 4) if dq is not None and displacement_pct != 0 else None),
        'limitations': [
            'Executed delta per displacement is a measurement ratio; it does not identify intent or absorption.',
            'delta_quote_usd is estimated via delta_base * window_vwap_price (not exact executed quote-side delta); total quote_usd is exact.',
        ],
    }


def poc_migration_velocity(profiles):
    """POC migration in bps/hour between consecutive timestamped profiles."""
    pts = []
    for p in profiles or []:
        if not isinstance(p, dict):
            continue
        ts = next((p[k] for k in ('end_ms', 'ts_ms', 'to_close_ms', 'checked_ms') if type(p.get(k)) is int), None)
        poc = p.get('poc')
        disp = p.get('profile_prices_display') or {}
        if poc is None and isinstance(disp, dict):
            poc = disp.get('poc')
        try:
            poc_f = float(poc)
        except (TypeError, ValueError):
            continue
        if ts is not None and poc_f > 0 and math.isfinite(poc_f):
            pts.append((ts, poc_f))
    pts.sort()
    if len(pts) < 2:
        return {'status': 'insufficient', 'construct_type': 'poc_migration_velocity',
                'points': len(pts),
                'limitations': ['At least 2 timestamped positive-POC profiles required.']}
    rates = []
    for (t1, p1), (t2, p2) in zip(pts, pts[1:]):
        hours = (t2 - t1) / 3_600_000.0
        rates.append({
            'from_ms': t1, 'to_ms': t2,
            'shift_bps': round((p2 - p1) / p1 * 10000.0, 4),
            'bps_per_hour': round(((p2 - p1) / p1 * 10000.0) / hours, 4) if hours > 0 else None,
        })
    total_hours = (pts[-1][0] - pts[0][0]) / 3_600_000.0
    return {
        'status': 'ok', 'construct_type': 'poc_migration_velocity',
        'points': len(pts),
        'overall_shift_bps': round((pts[-1][1] - pts[0][1]) / pts[0][1] * 10000.0, 4),
        'overall_bps_per_hour': round(((pts[-1][1] - pts[0][1]) / pts[0][1] * 10000.0) / total_hours, 4) if total_hours > 0 else None,
        'intervals': rates,
        'limitations': ['POC migration velocity is a measurement; direction of travel is factual, intent is not inferred.'],
    }


def lvn_zones(levels, *, low_volume_fraction=0.4):
    """Low-volume-density zones from exact V4 profile ladder levels.

    Levels: dicts {price, buy_u, sell_u} (V4 detail cards) or
    {price, volume}, or (price, buy, sell[, count]) tuples. A level is
    low-volume when 0 < volume <= low_volume_fraction * mean(nonzero
    level volumes) — the same stated definition as the bar profile.
    """
    parsed = []
    for lv in levels or []:
        try:
            if isinstance(lv, dict):
                price = float(lv.get('price'))
                if 'buy_u' in lv or 'sell_u' in lv:
                    vol = float(lv.get('buy_u') or 0) + float(lv.get('sell_u') or 0)
                else:
                    vol = float(lv.get('volume'))
            else:
                price = float(lv[0])
                vol = float(lv[1]) + float(lv[2]) if len(lv) >= 3 else float(lv[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if price > 0 and math.isfinite(price) and math.isfinite(vol) and vol >= 0:
            parsed.append((price, vol))
    parsed.sort()
    nonzero = [v for _, v in parsed if v > 0]
    if len(parsed) < 3 or not nonzero:
        return {'status': 'insufficient', 'construct_type': 'lvn_zones',
                'limitations': ['At least 3 ladder levels with traded volume required.']}
    mean_v = sum(nonzero) / len(nonzero)
    threshold = float(low_volume_fraction) * mean_v
    total_v = sum(nonzero)
    zones = []
    run = []
    def _flush(run):
        if run:
            zones.append({
                'price_low': run[0][0], 'price_high': run[-1][0],
                'levels': len(run),
                'volume_share': round(sum(v for _, v in run) / total_v, 6) if total_v else None,
            })
    for price, vol in parsed:
        if 0 < vol <= threshold:
            run.append((price, vol))
        else:
            _flush(run); run = []
    _flush(run)
    return {
        'status': 'ok', 'construct_type': 'lvn_zones',
        'levels': len(parsed), 'mean_level_volume': round(mean_v, 6),
        'low_volume_threshold': round(threshold, 6),
        'low_volume_fraction': float(low_volume_fraction),
        'zones': zones,
        'limitations': ['LVN zones are historical low-traded-volume price areas from the exact ladder; they are not resting order-book liquidity.'],
    }


def developing_structure(rows, profile=None, *, cutoff_ms=None, recent_bars=None):
    """Compression + executed-delta change near value edges (measurements).

    Compares the most recent quarter of closed bars with the prior bars:
    traded range, taker-delta proxy in each segment, and the last close
    relative to the prior segment range and the supplied profile. All
    outputs are numbers/booleans describing the windows, not verdicts.
    """
    seg = core.closed_bars(rows, cutoff_ms)
    req_recent = int(recent_bars) if recent_bars is not None else None
    if req_recent is not None and req_recent < 2:
        return {'status': 'insufficient', 'construct_type': 'developing_structure',
                'requested_recent_bars': req_recent, 'available_bars': len(seg),
                'limitations': ['recent_bars must be >= 2.']}
    min_prior = max(4, req_recent) if req_recent is not None else 4
    min_required = max(8, (req_recent + min_prior) if req_recent is not None else 8)
    if len(seg) < min_required:
        return {
            'status': 'insufficient', 'construct_type': 'developing_structure',
            'requested_recent_bars': req_recent,
            'available_bars': len(seg),
            'required_min_bars': min_required,
            'limitations': [f'Insufficient closed bars for valid prior comparison baseline (available={len(seg)}, required>={min_required}).'],
        }
    n_recent = req_recent if req_recent is not None else max(2, len(seg) // 4)
    recent, prior = seg[-n_recent:], seg[:-n_recent]
    def _range_pct(part):
        lc = float(part[-1]['c'])
        if lc <= 0:
            return None
        return round(100.0 * (max(float(r['h']) for r in part) - min(float(r['l']) for r in part)) / lc, 6)
    rp, pp = _range_pct(recent), _range_pct(prior)
    d_recent = candle_taker_delta_proxy(recent, window_bars=len(recent))
    d_prior = candle_taker_delta_proxy(prior, window_bars=len(prior))
    prior_high = max(float(r['h']) for r in prior)
    prior_low = min(float(r['l']) for r in prior)
    last_close = float(seg[-1]['c'])
    out = {
        'status': 'ok', 'construct_type': 'developing_structure',
        'bar_count': len(seg), 'recent_bars': len(recent), 'prior_bars': len(prior),
        'requested_recent_bars': req_recent,
        'range_recent_pct': rp, 'range_prior_pct': pp,
        'compression_ratio_recent_prior': round(rp / pp, 6) if rp is not None and pp else None,
        'net_delta_pct_recent': d_recent.get('net_delta_pct_of_measured_volume') if d_recent.get('status') == 'bar_approximated' else None,
        'net_delta_pct_prior': d_prior.get('net_delta_pct_of_measured_volume') if d_prior.get('status') == 'bar_approximated' else None,
        'last_close': last_close,
        'above_prior_range_high': last_close > prior_high,
        'below_prior_range_low': last_close < prior_low,
        'inside_prior_range': prior_low <= last_close <= prior_high,
        'limitations': ['Window-relative compression/delta measurements only; no intent, absorption or breakout verdict is asserted.'],
    }
    if profile:
        out['profile_position'] = profile_position(last_close, profile)
    return out
