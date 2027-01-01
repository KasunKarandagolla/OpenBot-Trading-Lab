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

from decimal import Decimal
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
    if _overlapping_bars(seg):
        return {
            'status': 'invalid',
            'reason': 'invalid_timestamp',
            'construct_type': 'anchored_session_vwap',
            'anchor_kind': anchor_kind,
            'vwap': None,
            'formula_bound': True,
            'limitations': ['Duplicate, overlapping, inverted or out-of-order bars.'],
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
    vwap_points = []
    if out.get('status') == 'ok':
        cum_qv = 0.0
        cum_v = 0.0
        for row in seg:
            if row['t'] < anchor_start or row['ct'] > cutoff_ms:
                continue
            qv_r = float(row.get('qv') or 0.0)
            v_r = float(row.get('v') or 0.0)
            if qv_r >= 0.0 and v_r > 0.0:
                cum_qv += qv_r
                cum_v += v_r
                vwap_points.append({'t': int(row['t']), 'ct': int(row['ct']), 'vwap': round(cum_qv / cum_v, 10)})
    out.update({
        'construct_type': 'anchored_session_vwap',
        'anchor_kind': anchor_kind,
        'anchor_start_ms': anchor_start,
        'points': vwap_points,
        'formula_bound': True,
        'dynamic_reference': True,
        'limitations': [
            'Exact closed-bar quote/base VWAP from UTC session open; dynamic level evolves as new bars close.'
        ],
    })
    return out


def _nonnegative_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _bar_price_range(row):
    low, high = (_nonnegative_number(row.get(key)) for key in ('l', 'h'))
    if low is None or high is None or not 0 < low <= high:
        return None
    for key in ('o', 'c'):
        if key in row:
            value = _nonnegative_number(row[key])
            if value is None or not low <= value <= high:
                return None
    return low, high


def _invalid_bar_clock(row):
    if not isinstance(row, dict):
        return True
    t = row.get('t')
    if type(t) is not int or t < 0:
        return True
    ct = row.get('ct')
    if ct is not None and (type(ct) is not int or ct < t):
        return True
    return False


def _bar_close_ms(row):
    ct = row.get('ct')
    return row['t'] if ct is None else ct


def _overlapping_bars(rows):
    if any(_invalid_bar_clock(row) for row in rows):
        return True
    return any(right['t'] <= _bar_close_ms(left) for left, right in zip(rows, rows[1:]))


def _quantity_units_fit(base, quote, low, high):
    if base == 0 or quote == 0:
        return base == quote
    unit_price = quote / base
    # Allow one price ULP at the bounds for binary representation of decimal inputs.
    return math.nextafter(low, -math.inf) <= unit_price <= math.nextafter(high, math.inf)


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

    closed = core.closed_bars(rows, cutoff_ms)
    vol_key = 'qv' if use_quote_volume else 'v'
    seg = []
    for row in closed:
        price_range = _bar_price_range(row)
        volume = _nonnegative_number(row.get(vol_key))
        other_key = 'v' if use_quote_volume else 'qv'
        other = _nonnegative_number(row.get(other_key))
        if price_range is None or volume is None:
            continue
        if row.get(other_key) is not None and (other is None or (other == 0) != (volume == 0)):
            continue
        seg.append(dict(row, l=price_range[0], h=price_range[1], **{vol_key: volume}))
    excluded = len(closed) - len(seg)
    coverage = {
        'closed_bar_count': len(closed), 'bar_count': len(seg), 'excluded_bars': excluded,
        'coverage_ratio': len(seg) / len(closed) if closed else 0.0,
        'coverage_status': 'partial' if excluded and seg else ('complete' if seg else 'unavailable'),
    }
    empty = dict(coverage, construct_type='bar_approximated_volume_profile',
                 tick_reconciled=False, poc=None, vah=None, val=None)
    if _overlapping_bars(closed):
        return dict(empty, status='invalid', coverage_status='unavailable',
                    limitations=['Duplicate, overlapping, inverted or out-of-order bars.'])
    if len(seg) < 2:
        return dict(empty, status='invalid' if excluded else 'insufficient',
                    limitations=['At least 2 valid closed bars required for a bar-derived profile.'])

    lo = min(r['l'] for r in seg)
    hi = max(r['h'] for r in seg)
    total_vol = sum(r[vol_key] for r in seg)
    if not math.isfinite(total_vol) or total_vol <= 0:
        return dict(empty, status='unavailable', limitations=['No finite positive volume in valid closed bars.'])
    partial_note = ['Invalid or missing bars were excluded from the profile.'] if excluded else []

    if hi == lo:
        return {
            'status': 'bar_approximated',
            'construct_type': 'bar_approximated_volume_profile',
            'tick_reconciled': False,
            **coverage,
            'from_open_ms': seg[0]['t'],
            'to_close_ms': _bar_close_ms(seg[-1]),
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
            'limitations': partial_note + [
                'Bar-derived OHLCV uniform-range approximation; not a tick-reconciled volume profile or footprint.',
                'All bars shared an identical price level.',
            ],
        }

    width = (hi - lo) / bins
    if width <= 0:
        return dict(empty, status='unavailable', limitations=['Price range cannot support the requested bins.'])
    bin_vols = [0.0] * bins
    for r in seg:
        v = r[vol_key]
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
        **coverage,
        'from_open_ms': seg[0]['t'],
        'to_close_ms': _bar_close_ms(seg[-1]),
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
        'limitations': partial_note + [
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
    if _overlapping_bars(sub):
        return {'status': 'unavailable', 'construct_type': 'candle_taker_buy_delta_proxy',
                'tick_reconciled': False, 'coverage_status': 'unavailable',
                'limitations': ['Duplicate, overlapping, inverted or out-of-order bars.']}
    measured_q = measured_b = taker_buy_q = taker_buy_b = unknown_q = 0.0
    estimated_q = estimated_taker_q = 0.0
    measured_bars = measured_base_bars = estimated_bars = unknown_total_bars = 0
    pos_bars = neg_bars = 0
    for row in sub:
        qv, v, tq, tb = (_nonnegative_number(row.get(key)) for key in ('qv', 'v', 'tq', 'tb'))
        quote_ok = qv is not None and tq is not None and tq <= qv
        base_ok = v is not None and tb is not None and tb <= v
        price_range = _bar_price_range(row)
        if price_range and quote_ok and base_ok and not (
            _quantity_units_fit(tb, tq, *price_range)
            and _quantity_units_fit(v - tb, qv - tq, *price_range)
        ):
            quote_ok = base_ok = False
        if base_ok:
            measured_base_bars += 1
            measured_b += v
            taker_buy_b += tb
        if quote_ok:
            measured_bars += 1
            measured_q += qv
            taker_buy_q += tq
            pos_bars += tq > qv - tq
            neg_bars += tq < qv - tq
            continue
        if qv is None:
            unknown_total_bars += 1
            continue
        unknown_q += qv
        close = _nonnegative_number(row.get('c'))
        if row.get('tq') is None and base_ok and price_range and close and _quantity_units_fit(v, qv, *price_range):
            estimate = tb * close
            if estimate <= qv:
                estimated_bars += 1
                estimated_q += qv
                estimated_taker_q += estimate

    missing_bars = len(sub) - measured_bars
    missing_base_bars = len(sub) - measured_base_bars
    total_q_all = measured_q + unknown_q
    coverage_ratio = round(measured_bars / len(sub), 6)
    coverage = {
        'bar_count': len(sub), 'measured_bars': measured_bars, 'missing_bars': missing_bars,
        'measured_base_bars': measured_base_bars, 'missing_base_bars': missing_base_bars,
        'coverage_ratio': coverage_ratio, 'unknown_volume_quote': unknown_q,
        'unknown_total_quote_bars': unknown_total_bars, 'estimated_quote_bars': estimated_bars,
        'estimated_quote_basis': 'base_taker_times_close' if estimated_bars else None,
        'estimated_quote_volume': estimated_q if estimated_bars else None,
        'estimated_taker_buy_quote_volume': estimated_taker_q if estimated_bars else None,
        'estimated_delta_quote': estimated_taker_q - (estimated_q - estimated_taker_q) if estimated_bars else None,
    }
    base_cov_status = 'complete' if missing_base_bars == 0 else ('partial' if measured_base_bars else 'unavailable')
    cum_delta_b = taker_buy_b - (measured_b - taker_buy_b) if measured_base_bars and math.isfinite(measured_b) else None
    if measured_q <= 0 or not math.isfinite(total_q_all):
        return dict(coverage, status='unavailable', construct_type='candle_taker_buy_delta_proxy',
                    tick_reconciled=False, coverage_status='unavailable', base_coverage_status=base_cov_status,
                    cumulative_delta_base=cum_delta_b,
                    limitations=['No positive measured quote volume with valid taker-buy fields.'])

    cum_delta_q = taker_buy_q - (measured_q - taker_buy_q)
    volume_coverage_ratio = round(measured_q / total_q_all, 6) if not unknown_total_bars else None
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

    if missing_base_bars > 0 and missing_bars == 0:
        lims.insert(0, f'Quote-only taker-buy coverage ({measured_base_bars}/{len(sub)} base bars); missing base taker-buy volume excluded from base delta.')
    return {
        'status': 'bar_approximated',
        'construct_type': 'candle_taker_buy_delta_proxy',
        'tick_reconciled': False,
        **coverage,
        'volume_coverage_ratio': volume_coverage_ratio,
        'coverage_status': coverage_status,
        'base_coverage_status': base_cov_status,
        'from_open_ms': sub[0]['t'],
        'to_close_ms': _bar_close_ms(sub[-1]),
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
    if seg and _overlapping_bars(seg):
        return {'status': 'invalid', 'construct_type': 'effort_vs_result',
                'limitations': ['Duplicate, overlapping, inverted or out-of-order bars.']}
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
        'bar_count': len(seg), 'from_open_ms': seg[0]['t'], 'to_close_ms': _bar_close_ms(seg[-1]),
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
        dist[lvl] = round((p - fv) / fv * 10000.0, 4) if math.isfinite(fv) and fv > 0 else None
    vah, val = (profile or {}).get('vah'), (profile or {}).get('val')
    try:
        fv, fl = float(vah), float(val)
        pos = None
        if math.isfinite(fv) and math.isfinite(fl) and 0 < fl <= fv:
            pos = 'inside_value_area' if fl <= p <= fv else ('above_value_area' if p > fv else 'below_value_area')
    except (TypeError, ValueError):
        pos = None
    return {'status': 'ok' if any(v is not None for v in dist.values()) else 'insufficient',
            'construct_type': 'profile_position', 'price': p,
            'distance_bps': dist, 'position_vs_value_area': pos,
            'limitations': ['Geometric position vs profile levels only.']}


def _series_time(r):
    for k in ('t', 'ts', 'ts_ms', 'timestamp', 'start_ms', 'time'):
        v = r.get(k)
        if type(v) is int:
            return v
    return None


def positioning_rows(artifact, symbol):
    """Unwrap retained and live positioning envelopes without inventing row clocks."""
    provenance = artifact.get('provenance') or {}
    for row in artifact.get('rows') or ():
        if not isinstance(row, dict) or (symbol is not None and row.get('symbol') != symbol):
            continue
        if row.get('kind', provenance.get('kind', 'oi')) not in ('oi', 'open_interest', 'oi_history'):
            continue
        envelope_clock = row.get('retrieved_ms', provenance.get('retrieved_ms'))
        for child in row.get('rows') or [row.get('observation', row)]:
            if isinstance(child, dict) and child.get('symbol', row.get('symbol')) == row.get('symbol'):
                yield dict(child, retrieved_ms=child.get('retrieved_ms', envelope_clock))


def flow_oi_co_movement(flow_rows, oi_rows, *, bucket_ms=None, price_rows=None,
                        mode=None, observation_cutoff_ms=None, decision_ms=None):
    """Signed delta alongside base-OI change on aligned timestamps.

    Flow rows: {t|timestamp|start_ms, delta_quote|delta}. OI rows:
    {timestamp|t, sumOpenInterest|open_interest|oi}. Optional price rows
    {t|timestamp|start_ms, c|close} add first->last price change over the
    aligned window. Exact alignment unless bucket_ms floors all series
    to the same bucket.
    """
    def key(t):
        return (t // bucket_ms) * bucket_ms if bucket_ms else t

    def number(value):
        try:
            val = float(value)
            return val if math.isfinite(val) and not isinstance(value, bool) else None
        except (TypeError, ValueError, OverflowError):
            return None

    if bucket_ms is not None and (type(bucket_ms) is not int or bucket_ms <= 0):
        return {'status': 'invalid', 'reason': 'bucket_ms must be a positive integer'}
    deltas, ois = {}, {}
    bound = mode is not None or observation_cutoff_ms is not None or decision_ms is not None
    for row in flow_rows or ():
        if not isinstance(row, dict):
            continue
        if bound:
            if row.get('lane') != 'flow' or _card_evidence_disqualification(
                row, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms
            ) is not None or not row.get('proof_sha256'):
                continue
            t = row.get('end_ms')
            value, _ = _v4_quote_figures(row)
        else:
            t = _series_time(row)
            value = row.get('delta_quote', row.get('delta'))
        value = number(value)
        if type(t) is int and value is not None:
            if key(t) in deltas:
                return {'status': 'insufficient', 'reason': 'overlapping_flow_bucket'}
            deltas[key(t)] = value
    for row in oi_rows or ():
        if not isinstance(row, dict):
            continue
        t = _series_time(row)
        v = number(row.get('sumOpenInterest', row.get('open_interest', row.get('oi'))))
        if type(t) is not int or v is None or v <= 0:
            continue
        if bound:
            available = row.get('available_ms', row.get('retrieved_ms'))
            if observation_cutoff_ms is not None and t > observation_cutoff_ms:
                continue
            if decision_ms is not None and (type(available) is not int or not t <= available <= decision_ms):
                continue
        if key(t) in ois:
            return {'status': 'insufficient', 'reason': 'ambiguous_oi_bucket'}
        ois[key(t)] = v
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
            if not isinstance(r, dict):
                continue
            t = r.get('ct', _series_time(r)) if bound else _series_time(r)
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
        'delta_quote_basis': 'estimated_base_delta_times_vwap' if bound else 'caller_supplied',
        'open_interest_units': 'base_asset_quantity',
        'oi_first': o_series[0], 'oi_last': o_series[-1],
        'oi_change_pct': oi_change_pct,
        'price_first': price_first, 'price_last': price_last,
        'price_change_pct': price_change_pct,
        'pearson_delta_oi': corr,
        'bucket_ms': bucket_ms,
        'limitations': ['Co-movement measurements only; correlation does not identify positioning intent or causality.'],
    }


# --- V4-specific primitives on CollectorV4Reader cards / exact 15m ladders ---

# --- Collector V4 evidence qualification (FND-01) ---
# Cards carrying V4 provenance fields are judged in full by the existing
# opportunity_discovery.collector_window_facts (source/proof/minutes/
# partial/gaps/temporal). Bare measurement inputs without provenance have
# nothing to judge, so only positive contrary signals actually present on
# the card disqualify them -- the same treatment v4_flow_persistence
# already applies to legacy fixtures.
_CARD_DISQUALIFYING_QUALITIES = frozenset({
    'partial', 'missing', 'unavailable', 'unknown', 'stale', 'evicted', 'quarantined',
})
_CARD_PROVENANCE_FIELDS = ('source_class', 'proof_sha256', 'expected_minutes', 'observed_minutes')


def _card_evidence_disqualification(card, *, mode=None, observation_cutoff_ms=None, decision_ms=None):
    """None if the card qualifies as measurement evidence, else a short reason."""
    if not isinstance(card, dict):
        return 'evidence is not a card'
    if any(k in card for k in _CARD_PROVENANCE_FIELDS):
        from opportunity_discovery import collector_window_facts
        facts = collector_window_facts(
            card, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms)
        return None if facts.get('status') == 'evaluated' else (
            facts.get('reason') or 'window is incomplete or unqualified')
    quality = card.get('quality')
    if quality in _CARD_DISQUALIFYING_QUALITIES:
        return f"quality '{quality}' is not qualified evidence"
    status = card.get('status')
    if status is not None and status not in ('evaluated', 'ok'):
        return f"status '{status}' is not qualified evidence"
    if card.get('partial_reasons'):
        return 'window has partial reasons'
    if card.get('cross_boot_overlap'):
        return 'cross-boot overlap is unresolved'
    if card.get('gaps_in_window'):
        return 'window contains gaps'
    if card.get('multipart_complete') is False:
        return 'multipart window is incomplete'
    if card.get('availability_known') is False:
        return 'window availability is unknown'
    end = next((card[k] for k in ('end_ms', 'ts_ms', 'to_close_ms', 'checked_ms')
                if type(card.get(k)) is int), None)
    if observation_cutoff_ms is not None and type(end) is int and end > observation_cutoff_ms + 1:
        return 'window contains observations after cutoff'
    if mode == 'strict_asof':
        boundary = observation_cutoff_ms if decision_ms is None else decision_ms
        if type(boundary) is int:
            for k in ('receipt_ms', 'availability_ms', 'source_publication_ms'):
                v = card.get(k)
                if type(v) is int and v > boundary:
                    return 'evidence became available after historical decision'
    elif mode != 'archive_reconstruction' and decision_ms is not None:
        for k in ('availability_ms', 'source_publication_ms', 'receipt_ms', 'retrieved_ms'):
            v = card.get(k)
            if type(v) is int and v > decision_ms:
                return 'evidence became available after live decision'
    return None


def _excluded_card_detail(card, reason):
    return {
        'symbol': card.get('symbol'),
        'reason': reason,
        'quality': card.get('quality'),
        'status': card.get('status'),
        'observed_minutes': card.get('observed_minutes'),
        'expected_minutes': card.get('expected_minutes'),
        'partial_reasons': card.get('partial_reasons') or None,
    }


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
        delta_quote = delta_u / (10 ** qs) * vwap_price
        quote = quote_u / (10 ** (ps + qs))
        if math.isfinite(delta_quote) and math.isfinite(quote) and quote > 0:
            return delta_quote, quote
        return None, None
    except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError, OverflowError):
        return None, None


def _v4_breadth_quote_totals(rows):
    paired = [row for row in rows if row['delta_quote_usd'] is not None and row['quote_usd'] is not None]
    return sum(row['delta_quote_usd'] for row in paired), sum(row['quote_usd'] for row in paired), len(paired)


def v4_flow_breadth(cards, cohorts=None, *, mode=None, observation_cutoff_ms=None, decision_ms=None):
    """Executed-flow breadth/dispersion across qualified V4 cards (exact delta fractions).

    Only qualified evidence is evaluated: partial, unavailable or otherwise
    ineligible cards are excluded and listed -- never treated as zero flow.
    A card with a genuine zero net delta (zero numerator, nonzero total)
    counts as flat; a missing fraction or zero total is excluded, not zero.
    Breadth denominators cover evaluated symbols only, with supplied /
    excluded coverage reported alongside. Cohort quote weighting uses each
    card's own exact grid.
    """
    evaluated, excluded_details = [], []
    supplied = 0
    seen_symbols = set()
    windows = set()
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        supplied += 1
        symbol = card.get('symbol')
        reason = _card_evidence_disqualification(
            card, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms)
        frac = card.get('delta_fraction')
        num = den = None
        if reason is None:
            if not isinstance(frac, (list, tuple)) or len(frac) != 2:
                reason = 'missing delta_fraction (no retained executed flow)'
            else:
                try:
                    num, den = float(frac[0]), float(frac[1])
                except (TypeError, ValueError, OverflowError):
                    reason = 'invalid delta_fraction'
                else:
                    if not (math.isfinite(num) and math.isfinite(den)):
                        reason = 'invalid delta_fraction'
                    elif den == 0:
                        reason = 'zero total executed volume; nothing to evaluate (not zero delta)'
                    elif den < 0 or abs(num) > den:
                        reason = 'invalid delta_fraction'
        if reason is None and not isinstance(symbol, str):
            reason = 'missing symbol identity'
        if reason is None and symbol is not None and symbol in seen_symbols:
            reason = 'duplicate symbol card; only the first qualified card per symbol is evaluated'
        if reason is not None:
            excluded_details.append(_excluded_card_detail(card, reason))
            continue
        seen_symbols.add(symbol)
        window = (card.get('start_ms'), card.get('end_ms'), card.get('lane'))
        if type(window[0]) is int and type(window[1]) is int:
            windows.add(window)
        pct = 100.0 * (num / den)
        dq, q = _v4_quote_figures(card)
        evaluated.append({'symbol': symbol, 'net_delta_pct': round(pct, 6),
                          'delta_quote_usd': dq, 'quote_usd': q})
    if len(windows) > 1:
        reason = 'qualified cards cover different windows or lanes'
        excluded_details.extend({'symbol': e['symbol'], 'reason': reason} for e in evaluated)
        evaluated.clear()
    unevaluated = [d['symbol'] for d in excluded_details]
    if not evaluated:
        return {'status': 'insufficient', 'construct_type': 'v4_flow_breadth',
                'evaluated_symbols': 0, 'supplied_symbols': supplied,
                'unevaluated_symbols': unevaluated, 'excluded_details': excluded_details,
                'coverage_fraction': 0.0,
                'limitations': ['No qualified V4 card had retained executed flow with nonzero total. '
                                'Excluded cards are listed in excluded_details, never treated as zero flow.']}
    pcts = [e['net_delta_pct'] for e in evaluated]
    dq_sum, q_sum, quote_count = _v4_breadth_quote_totals(evaluated)
    out = {
        'status': 'ok', 'construct_type': 'v4_flow_breadth',
        'evaluated_symbols': len(evaluated), 'supplied_symbols': supplied,
        'coverage_fraction': round(len(evaluated) / supplied, 6) if supplied else 0.0,
        'unevaluated_symbols': unevaluated, 'excluded_details': excluded_details,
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
        'quote_weighted_symbols': quote_count,
        'per_symbol_net_delta_pct': {e['symbol']: e['net_delta_pct'] for e in evaluated},
        'limitations': [
            'Exact V4 executed base-unit delta fractions per qualified symbol only; partial, unavailable or otherwise ineligible cards are excluded and listed in excluded_details, never treated as zero flow. Breadth denominators cover evaluated symbols; coverage_fraction states the evaluated share of supplied cards, so a qualified subset is not presented as the full supplied population.',
            'Quote-weighted delta_quote_usd is estimated via delta_base * window_vwap_price (not exact executed quote-side delta); total quote_usd is exact.',
        ],
    }
    if cohorts:
        by_sym = {e['symbol']: e for e in evaluated}
        excluded_by_sym = {d['symbol']: d for d in excluded_details if d['symbol'] is not None}
        supplied_syms = {d['symbol'] for d in excluded_details if d['symbol'] is not None} | set(by_sym)
        cohort_out = {}
        for name, syms in cohorts.items():
            syms = tuple(dict.fromkeys(syms))
            members = [by_sym[s] for s in syms if s in by_sym]
            cohort_supplied = [s for s in syms if s in supplied_syms]
            cohort_excluded = [
                {'symbol': s, 'reason': (excluded_by_sym[s]['reason'] if s in excluded_by_sym else 'not_supplied')}
                for s in syms if s not in by_sym
            ]
            base = {
                'evaluated_symbols': len(members),
                'supplied_symbols': len(cohort_supplied),
                'requested_symbols': len(syms),
                'coverage_fraction': round(len(members) / len(syms), 6) if syms else 0.0,
                'excluded_symbols': [d['symbol'] for d in cohort_excluded],
                'excluded_details': cohort_excluded,
            }
            if not members:
                cohort_out[name] = base
                continue
            cp = [m['net_delta_pct'] for m in members]
            cdq, cq, quote_count = _v4_breadth_quote_totals(members)
            cohort_out[name] = dict(base,
                quote_weighted_symbols=quote_count,
                breadth_positive_share=round(sum(1 for p in cp if p > 0) / len(cp), 6),
                mean_net_delta_pct=round(st.mean(cp), 4),
                quote_weighted_net_delta_pct=round(100.0 * cdq / cq, 4) if cq else None,
            )
        out['cohorts'] = cohort_out
    return out


def v4_delta_displacement(card, first_open, last_close, *, mode=None, observation_cutoff_ms=None, decision_ms=None):
    """Net executed delta (USD) per unit of price displacement for one qualified V4 card.

    The card must be qualified evidence with retained executed-flow figures;
    missing or partial delta never becomes a successful measurement. When
    the card carries its own window display prices, the supplied
    first_open/last_close must correspond to that window. A genuine zero
    displacement is a valid measurement (ratio None); a genuine zero net
    delta (zero numerator over nonzero total) is likewise valid.
    """
    card = card if isinstance(card, dict) else {}
    try:
        fo, lc = float(first_open), float(last_close)
    except (TypeError, ValueError):
        return {'status': 'invalid', 'construct_type': 'v4_delta_displacement',
                'limitations': ['Invalid first/last prices.']}
    if fo <= 0 or lc <= 0 or not (math.isfinite(fo) and math.isfinite(lc)):
        return {'status': 'invalid', 'construct_type': 'v4_delta_displacement',
                'limitations': ['Invalid first/last prices.']}
    reason = _card_evidence_disqualification(
        card, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms)
    if reason is not None:
        return {'status': 'insufficient', 'construct_type': 'v4_delta_displacement',
                'symbol': card.get('symbol'), 'reason': reason,
                'displacement_pct': None, 'delta_quote_usd': None,
                'delta_quote_per_pct_displacement': None,
                'limitations': ['Card evidence is incomplete or ineligible for a delta-displacement '
                                'measurement; missing delta is not zero and is not substituted.']}
    dq, q = _v4_quote_figures(card)
    if dq is None or q is None:
        return {'status': 'insufficient', 'construct_type': 'v4_delta_displacement',
                'symbol': card.get('symbol'),
                'reason': 'card lacks retained executed-flow figures (grid/vwap fractions with nonzero total)',
                'displacement_pct': None, 'delta_quote_usd': None,
                'delta_quote_per_pct_displacement': None,
                'limitations': ['Missing executed-flow evidence is not zero delta and produces no measurement.']}
    price_basis = 'caller_supplied'
    disp_fo, disp_lc = card.get('first_open_display'), card.get('last_close_display')
    has_card_prices = all(isinstance(p, (int, float)) and math.isfinite(p) and p > 0
                         for p in (disp_fo, disp_lc))
    if not has_card_prices and card.get('source_class') == 'collector_v4_binance_usdm_aggtrade':
        return {'status': 'insufficient', 'construct_type': 'v4_delta_displacement',
                'symbol': card.get('symbol'), 'reason': 'card lacks verified window open/close prices'}
    if has_card_prices:
        if (fo, lc) != (disp_fo, disp_lc):
            return {'status': 'insufficient', 'construct_type': 'v4_delta_displacement',
                    'symbol': card.get('symbol'),
                    'reason': 'supplied first_open/last_close do not correspond to the card window',
                    'card_first_open_display': float(disp_fo),
                    'card_last_close_display': float(disp_lc),
                    'displacement_pct': None, 'delta_quote_usd': None,
                    'delta_quote_per_pct_displacement': None,
                    'limitations': ['Whole-window executed delta may only be paired with displacement '
                                    'over the same window; use the card window display prices.']}
        price_basis = 'card_window_displays'
    displacement_pct = 100.0 * ((lc - fo) / fo)
    return {
        'status': 'ok', 'construct_type': 'v4_delta_displacement',
        'symbol': card.get('symbol'),
        'first_open': fo, 'last_close': lc, 'price_basis': price_basis,
        'displacement_pct': displacement_pct,
        'delta_quote_usd': round(dq, 4),
        'delta_quote_usd_basis': 'estimated_base_delta_times_vwap',
        'quote_usd': round(q, 4),
        'quote_usd_basis': 'exact_v4_quote_units',
        'delta_quote_per_pct_displacement': (
            round(dq / displacement_pct, 4) if displacement_pct != 0 else None),
        'limitations': [
            'Executed delta per displacement is a measurement ratio; it does not identify intent or absorption.',
            'delta_quote_usd is estimated via delta_base * window_vwap_price (not exact executed quote-side delta); total quote_usd is exact.',
        ],
    }


def poc_migration_velocity(profiles, *, mode=None, observation_cutoff_ms=None, decision_ms=None):
    """POC migration between consecutive qualified timestamped profiles.

    Only qualified profiles contribute POC observations; unqualified ones
    are excluded and listed. All contributing profiles must share one
    symbol (when symbols are carried). Duplicate timestamps collapse only
    when they agree; conflicting duplicates are insufficient. Intervals
    whose windows are contiguous are continuous migration; intervals
    spanning gaps/overlaps, or profiles without window bounds, are
    reported as endpoint comparisons -- never silently as continuous
    migration. Rates over an endpoint interval are endpoint rates.
    """
    raw_pts = []  # (ts, poc, window_start_or_None, window_end_or_None, symbol)
    excluded = []
    for p in profiles or []:
        if not isinstance(p, dict):
            continue
        reason = _card_evidence_disqualification(
            p, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms)
        ts = next((p[k] for k in ('end_ms', 'ts_ms', 'to_close_ms', 'checked_ms') if type(p.get(k)) is int), None)
        poc = p.get('poc')
        disp = p.get('profile_prices_display') or {}
        if poc is None and isinstance(disp, dict):
            poc = disp.get('poc')
        try:
            poc_f = float(poc)
        except (TypeError, ValueError):
            poc_f = None
        if reason is None and (ts is None or poc_f is None or poc_f <= 0 or not math.isfinite(poc_f)):
            reason = 'profile lacks a timestamped positive POC'
        start = p.get('start_ms') if type(p.get('start_ms')) is int else None
        w_end = p.get('end_ms') if type(p.get('end_ms')) is int else ts
        if reason is None and start is not None and w_end is not None and w_end <= start:
            reason = 'profile window is invalid (end_ms <= start_ms)'
        if reason is not None:
            excluded.append({'symbol': p.get('symbol'), 'reason': reason,
                             'end_ms': p.get('end_ms'), 'quality': p.get('quality')})
            continue
        raw_pts.append((ts, poc_f, start, w_end, p.get('symbol')))
    symbols = sorted({s for *_, s in raw_pts if s is not None})
    if len(symbols) > 1:
        return {'status': 'insufficient', 'construct_type': 'poc_migration_velocity',
                'points': len(raw_pts), 'symbols': symbols,
                'excluded_profiles': excluded,
                'limitations': ['POC migration requires profiles for one compatible symbol; '
                                'mixed-symbol profiles are not a migration sequence.']}
    raw_pts.sort(key=lambda x: x[0])
    pts = []
    for pt in raw_pts:
        if pts and pts[-1][0] == pt[0]:
            if pts[-1][1:] != pt[1:]:
                return {'status': 'insufficient', 'construct_type': 'poc_migration_velocity',
                        'points': len(raw_pts), 'symbols': symbols,
                        'excluded_profiles': excluded,
                        'limitations': ['Conflicting POC values or window bounds at duplicate timestamps; '
                                        'observation ordering is ambiguous.']}
            continue  # agreeing duplicate timestamp collapses to one point
        pts.append(pt)
    if len(pts) < 2:
        return {'status': 'insufficient', 'construct_type': 'poc_migration_velocity',
                'points': len(pts), 'symbols': symbols,
                'excluded_profiles': excluded,
                'limitations': ['At least 2 qualified timestamped positive-POC profiles required.']}
    rates = []
    gaps = overlaps = 0
    for (t1, p1, _s1, e1, _), (t2, p2, s2, _e2, _) in zip(pts, pts[1:]):
        hours = (t2 - t1) / 3_600_000.0
        gap_ms = (s2 - e1) if (s2 is not None and e1 is not None) else None
        if gap_ms is None:
            contiguous, basis = None, 'timestamped_endpoints'
        elif gap_ms == 0:
            contiguous, basis = True, 'contiguous_windows'
        elif gap_ms > 0:
            contiguous, basis = False, 'endpoint_comparison'
            gaps += 1
        else:
            contiguous, basis = False, 'endpoint_comparison'
            overlaps += 1
        rates.append({
            'from_ms': t1, 'to_ms': t2,
            'shift_bps': round((p2 - p1) / p1 * 10000.0, 4),
            'bps_per_hour': round(((p2 - p1) / p1 * 10000.0) / hours, 4) if hours > 0 else None,
            'contiguous': contiguous, 'basis': basis, 'gap_ms': gap_ms,
        })
    if gaps or overlaps:
        continuity = 'discontinuous_endpoint_comparison'
    elif any(r['contiguous'] is None for r in rates):
        continuity = 'endpoint_comparison'
    else:
        continuity = 'contiguous'
    total_hours = (pts[-1][0] - pts[0][0]) / 3_600_000.0
    limitations = ['POC migration velocity is a measurement; direction of travel is factual, intent is not inferred.']
    if continuity != 'contiguous':
        limitations.append('Intervals spanning missing, partial, overlapping or unbounded windows are '
                           'endpoint comparisons between separated observations, not continuous value migration.')
    if excluded:
        limitations.append(f'{len(excluded)} profile(s) excluded as unqualified or unusable; see excluded_profiles.')
    return {
        'status': 'ok', 'construct_type': 'poc_migration_velocity',
        'points': len(pts), 'symbols': symbols, 'symbol': symbols[0] if len(symbols) == 1 else None,
        'overall_shift_bps': round((pts[-1][1] - pts[0][1]) / pts[0][1] * 10000.0, 4),
        'overall_bps_per_hour': round(((pts[-1][1] - pts[0][1]) / pts[0][1] * 10000.0) / total_hours, 4) if total_hours > 0 else None,
        'continuity': continuity, 'window_gaps': gaps, 'overlapping_windows': overlaps,
        'excluded_profiles': excluded,
        'intervals': rates,
        'limitations': limitations,
    }


def lvn_zones(levels, *, low_volume_fraction=0.4, card=None, mode=None, observation_cutoff_ms=None, decision_ms=None):
    """Low-volume-density zones from exact V4 profile ladder levels.

    Levels: dicts {price, buy_u, sell_u} (V4 detail cards) or
    {price, volume}, or (price, buy, sell[, count]) tuples. A level is
    low-volume when 0 < volume <= low_volume_fraction * mean(nonzero
    level volumes) — the same stated definition as the bar profile.
    When the source card is supplied it must qualify as evidence;
    levels from a partial/unqualified window produce no zones.
    """
    if card is not None:
        reason = _card_evidence_disqualification(
            card, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms)
        if reason is not None:
            return {'status': 'insufficient', 'construct_type': 'lvn_zones', 'reason': reason,
                    'symbol': card.get('symbol') if isinstance(card, dict) else None,
                    'limitations': ['Source profile window is incomplete or unqualified; '
                                    'its ladder cannot masquerade as a complete-window profile.']}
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


def developing_structure(rows, profile=None, *, cutoff_ms=None, recent_bars=None,
                         mode=None, decision_ms=None):
    """Compression + executed-delta change near value edges (measurements).

    Compares the most recent quarter of closed bars with the prior bars:
    traded range, taker-delta proxy in each segment, and the last close
    relative to the prior segment range and the supplied profile. All
    outputs are numbers/booleans describing the windows, not verdicts.
    """
    seg = core.closed_bars(rows, cutoff_ms)
    if seg and _overlapping_bars(seg):
        return {'status': 'invalid', 'construct_type': 'developing_structure',
                'available_bars': len(seg),
                'limitations': ['Duplicate, overlapping, inverted or out-of-order bars.']}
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
    if profile is not None:
        reason = _developing_profile_disqualification(profile, cutoff_ms, mode, decision_ms)
        levels = profile.get('profile_prices_display', profile) if reason is None else None
        out['profile_position'] = profile_position(last_close, levels if isinstance(levels, dict) else None)
        if reason:
            out['profile_position']['reason'] = reason
    return out


def _developing_profile_disqualification(profile, cutoff_ms, mode, decision_ms):
    if not isinstance(profile, dict):
        return 'expected a qualified profile card'
    proof = profile.get('proof_sha256')
    if (not isinstance(proof, str) or len(proof) != 64
            or any(ch not in '0123456789abcdef' for ch in proof)):
        return 'missing or invalid Collector lineage identity'
    end = profile.get('end_ms')
    if type(end) is not int:
        return 'missing profile observation end'
    for key in ('receipt_ms', 'availability_ms', 'source_publication_ms', 'retrieved_ms'):
        value = profile.get(key)
        if value is not None and (type(value) is not int or value < end):
            return f'invalid profile {key}'
    if mode != 'archive_reconstruction':
        if type(profile.get('receipt_ms')) is not int or type(profile.get('availability_ms')) is not int:
            return 'decision-time receipt and availability are required'
        if decision_ms is None and mode is None:
            return 'decision clock and evidence mode are unqualified'
    return _card_evidence_disqualification(
        profile, mode=mode, observation_cutoff_ms=cutoff_ms, decision_ms=decision_ms)


# --- WP3 Derived Collector V4 Footprint, Extreme-Aggression, Composite Auction & Flow Persistence ---

def _parse_v4_levels(levels):
    """Parse V4 level tuples `(price_u, buy_u, sell_u, count)` or dicts into sorted `(price, buy, sell, count)`."""
    parsed = []
    for lv in levels or ():
        try:
            if isinstance(lv, dict):
                price = float(lv.get('price'))
                buy = float(lv.get('buy_u') if 'buy_u' in lv else lv.get('buy', 0.0))
                sell = float(lv.get('sell_u') if 'sell_u' in lv else lv.get('sell', 0.0))
                cnt = int(lv.get('count') or 0)
            else:
                price = float(lv[0])
                buy = float(lv[1])
                sell = float(lv[2])
                cnt = int(lv[3]) if len(lv) >= 4 else 0
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if price > 0 and math.isfinite(price) and math.isfinite(buy) and math.isfinite(sell) and buy >= 0 and sell >= 0:
            parsed.append((price, buy, sell, cnt))
    parsed.sort(key=lambda x: x[0])
    return parsed


def v4_footprint_imbalance(levels, *, imbalance_ratio: float = 3.0, min_level_volume_share: float = 0.005,
                           card=None, mode=None, observation_cutoff_ms=None, decision_ms=None) -> dict:
    """Objective horizontal price-level buy/sell imbalance metrics from retained V4 `levels_blob` (WP3 3.01/3.05 / RC6-V10).

    Strictly computes horizontal same-price-level buy-vs-sell ratios across an aggregated window profile
    (NOT diagonal bid/ask imbalance, NOT tick-by-tick chronological footprint, and NOT resting limit-order absorption).
    When the source card is supplied it must qualify as evidence; levels
    from a partial/unqualified window produce no imbalance measurement.
    """
    if card is not None:
        reason = _card_evidence_disqualification(
            card, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms)
        if reason is not None:
            return {
                'status': 'insufficient',
                'construct_type': 'v4_price_level_imbalance',
                'epistemic_basis': 'aggregate_window_price_level_profile_not_tick_footprint',
                'comparison_geometry': 'horizontal_same_price_level',
                'reason': reason,
                'symbol': card.get('symbol') if isinstance(card, dict) else None,
                'limitations': ['Source profile window is incomplete or unqualified; '
                                'its ladder cannot masquerade as a complete-window footprint.'],
            }
    ratio_thresh = max(1.05, float(imbalance_ratio))
    parsed = _parse_v4_levels(levels)
    total_vol = sum(b + s for _, b, s, _ in parsed)
    if len(parsed) < 2 or total_vol <= 0:
        return {
            'status': 'insufficient',
            'construct_type': 'v4_price_level_imbalance',
            'epistemic_basis': 'aggregate_window_price_level_profile_not_tick_footprint',
            'comparison_geometry': 'horizontal_same_price_level',
            'limitations': ['At least 2 traded price levels with positive volume required.'],
        }
    min_lv_vol = total_vol * max(0.0, float(min_level_volume_share))
    buy_imb_levels = []
    sell_imb_levels = []
    # Horizontal same-price-level buy-vs-sell comparison on retained aggregated window price levels
    tags = []  # 'B', 'S', or None per parsed index
    for price, buy, sell, cnt in parsed:
        lv_vol = buy + sell
        if lv_vol < min_lv_vol:
            tags.append(None)
            continue
        if sell <= 0 and buy > 0:
            buy_imb_levels.append({'price': price, 'buy': buy, 'sell': sell, 'ratio': None, 'one_sided': True})
            tags.append('B')
        elif buy <= 0 and sell > 0:
            sell_imb_levels.append({'price': price, 'buy': buy, 'sell': sell, 'ratio': None, 'one_sided': True})
            tags.append('S')
        elif sell > 0 and (buy / sell) >= ratio_thresh:
            buy_imb_levels.append({'price': price, 'buy': buy, 'sell': sell, 'ratio': round(buy / sell, 4), 'one_sided': False})
            tags.append('B')
        elif buy > 0 and (sell / buy) >= ratio_thresh:
            sell_imb_levels.append({'price': price, 'buy': buy, 'sell': sell, 'ratio': round(sell / buy, 4), 'one_sided': False})
            tags.append('S')
        else:
            tags.append(None)

    def _stacked_runs(target_tag):
        runs = []
        cur = []
        for idx, tag in enumerate(tags):
            if tag == target_tag:
                cur.append(parsed[idx])
            else:
                if len(cur) >= 2:
                    runs.append({'price_low': cur[0][0], 'price_high': cur[-1][0], 'levels': len(cur),
                                 'volume_share': round(sum(b + s for _, b, s, _ in cur) / total_vol, 6)})
                cur = []
        if len(cur) >= 2:
            runs.append({'price_low': cur[0][0], 'price_high': cur[-1][0], 'levels': len(cur),
                         'volume_share': round(sum(b + s for _, b, s, _ in cur) / total_vol, 6)})
        return runs

    stacked_buy = _stacked_runs('B')
    stacked_sell = _stacked_runs('S')
    net_delta = sum(b - s for _, b, s, _ in parsed)
    return {
        'status': 'ok',
        'construct_type': 'v4_price_level_imbalance',
        'epistemic_basis': 'aggregate_window_price_level_profile_not_tick_footprint',
        'comparison_geometry': 'horizontal_same_price_level',
        'imbalance_ratio_threshold': ratio_thresh,
        'levels_analyzed': len(parsed),
        'buy_imbalance_count': len(buy_imb_levels),
        'sell_imbalance_count': len(sell_imb_levels),
        'net_imbalance_count': len(buy_imb_levels) - len(sell_imb_levels),
        'stacked_buy_clusters': stacked_buy[:6],
        'stacked_sell_clusters': stacked_sell[:6],
        'window_net_delta_fraction': round(net_delta / total_vol, 6),
        'top_buy_imbalances': sorted(buy_imb_levels, key=lambda x: x['buy'], reverse=True)[:5],
        'top_sell_imbalances': sorted(sell_imb_levels, key=lambda x: x['sell'], reverse=True)[:5],
        'limitations': [
            'Derived from window-aggregated per-price buy/sell totals (`levels_blob`) using horizontal same-level buy/sell ratios, not diagonal bid/ask or tick-by-tick orderflow footprints.',
            'Imbalance counts measure executed aggressor skew only; participant intent or resting-order absorption is not proven.',
        ],
    }


def v4_extreme_price_aggression(
    levels,
    *,
    extreme_band_pct: float = 0.15,
    open_price: float | None = None,
    close_price: float | None = None,
    card=None, mode=None, observation_cutoff_ms=None, decision_ms=None,
) -> dict:
    """Measure executed buy/sell concentration at the top & bottom price extremes of a V4 window (WP3 3.06).

    Reports objective volume/delta concentration and price-close location without claiming
    definitive absorption or exhaustion. When the source card is supplied
    it must qualify as evidence; levels from a partial/unqualified window
    produce no aggression measurement.
    """
    if card is not None:
        reason = _card_evidence_disqualification(
            card, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms)
        if reason is not None:
            return {
                'status': 'insufficient',
                'construct_type': 'v4_extreme_price_aggression',
                'epistemic_basis': 'aggregate_window_price_level_profile_not_tick_footprint',
                'reason': reason,
                'symbol': card.get('symbol') if isinstance(card, dict) else None,
                'limitations': ['Source profile window is incomplete or unqualified; '
                                'its ladder cannot masquerade as a complete-window profile.'],
            }
    band = min(0.45, max(0.05, float(extreme_band_pct)))
    parsed = _parse_v4_levels(levels)
    total_vol = sum(b + s for _, b, s, _ in parsed)
    if len(parsed) < 2 or total_vol <= 0:
        return {
            'status': 'insufficient',
            'construct_type': 'v4_extreme_price_aggression',
            'epistemic_basis': 'aggregate_window_price_level_profile_not_tick_footprint',
            'limitations': ['At least 2 traded price levels with positive volume required.'],
        }
    p_lo = parsed[0][0]
    p_hi = parsed[-1][0]
    span = p_hi - p_lo
    if span <= 0:
        return {
            'status': 'insufficient',
            'construct_type': 'v4_extreme_price_aggression',
            'epistemic_basis': 'aggregate_window_price_level_profile_not_tick_footprint',
            'limitations': ['Zero price range across traded levels.'],
        }
    low_cut = p_lo + span * band
    high_cut = p_hi - span * band

    def _agg(sub):
        b = sum(x[1] for x in sub)
        s = sum(x[2] for x in sub)
        tot = b + s
        return {
            'levels': len(sub),
            'buy_units': round(b, 6),
            'sell_units': round(s, 6),
            'volume_share': round(tot / total_vol, 6) if total_vol > 0 else 0.0,
            'net_delta_fraction': round((b - s) / tot, 6) if tot > 0 else None,
        }

    low_sub = [x for x in parsed if x[0] <= low_cut]
    high_sub = [x for x in parsed if x[0] >= high_cut]
    mid_sub = [x for x in parsed if low_cut < x[0] < high_cut]
    low_stats = _agg(low_sub)
    high_stats = _agg(high_sub)
    mid_stats = _agg(mid_sub)

    close_loc = None
    if close_price is not None and math.isfinite(float(close_price)):
        close_loc = round(max(0.0, min(1.0, (float(close_price) - p_lo) / span)), 6)

    # Objective pattern descriptors (explicitly NOT participant-intent verdicts!)
    observations = []
    if low_stats['volume_share'] >= 0.20 and low_stats['net_delta_fraction'] is not None:
        if low_stats['net_delta_fraction'] <= -0.25 and close_loc is not None and close_loc >= 0.55:
            observations.append('heavy_low_extreme_sell_aggression_with_upper_half_close')
        elif low_stats['net_delta_fraction'] >= 0.25 and close_loc is not None and close_loc >= 0.55:
            observations.append('strong_low_extreme_buy_aggression_with_upper_half_close')
    if high_stats['volume_share'] >= 0.20 and high_stats['net_delta_fraction'] is not None:
        if high_stats['net_delta_fraction'] >= 0.25 and close_loc is not None and close_loc <= 0.45:
            observations.append('heavy_high_extreme_buy_aggression_with_lower_half_close')
        elif high_stats['net_delta_fraction'] <= -0.25 and close_loc is not None and close_loc <= 0.45:
            observations.append('strong_high_extreme_sell_aggression_with_lower_half_close')

    return {
        'status': 'ok',
        'construct_type': 'v4_extreme_price_aggression',
        'epistemic_basis': 'aggregate_window_price_level_profile_not_tick_footprint',
        'price_low': p_lo,
        'price_high': p_hi,
        'extreme_band_pct': band,
        'low_extreme_cutoff': round(low_cut, 10),
        'high_extreme_cutoff': round(high_cut, 10),
        'low_extreme': low_stats,
        'high_extreme': high_stats,
        'interior': mid_stats,
        'open_price': float(open_price) if open_price is not None else None,
        'close_price': float(close_price) if close_price is not None else None,
        'close_position_in_range': close_loc,
        'objective_patterns': observations,
        'limitations': [
            'Window-aggregated price-level concentration paired with window close location.',
            'Candidate absorption or exhaustion requires LLM contextual interpretation; this measurement does not assert intent.',
        ],
    }


def v4_composite_auction(profiles, *, value_area_pct: float = 0.70, mode=None,
                          observation_cutoff_ms=None, decision_ms=None) -> dict:
    """Build multi-window composite auction structure, VA migration, and objective acceptance/rejection (WP3 3.02-3.04).

    Only qualified profile cards contribute; unqualified windows are
    excluded and listed so a composite cannot silently merge ladders
    from incomplete windows.
    """
    valid_cards = []
    excluded_profiles = []
    for p in profiles or ():
        if not isinstance(p, dict):
            continue
        reason = _card_evidence_disqualification(
            p, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms)
        if reason is not None:
            excluded_profiles.append({'symbol': p.get('symbol'), 'reason': reason,
                                      'end_ms': p.get('end_ms'), 'quality': p.get('quality')})
            continue
        valid_cards.append(p)
    if not valid_cards:
        return {
            'status': 'insufficient',
            'construct_type': 'v4_composite_auction',
            'excluded_profiles': excluded_profiles,
            'limitations': ['No qualified profile cards provided.'],
        }
    valid_cards.sort(key=lambda c: int(c.get('start_ms') or c.get('end_ms') or 0))
    # Merge price levels across cards if present
    merged: dict[float, list[float]] = {}
    for c in valid_cards:
        for price, buy, sell, cnt in _parse_v4_levels(c.get('levels') or ()):
            acc = merged.get(price)
            if acc is None:
                merged[price] = [buy, sell, float(cnt)]
            else:
                acc[0] += buy
                acc[1] += sell
                acc[2] += float(cnt)
    comp_levels = [(p, v[0], v[1], int(v[2])) for p, v in sorted(merged.items())]
    comp_profile = None
    comp_lvns = None
    if comp_levels:
        totals = [(p, Decimal(str(b)) + Decimal(str(s))) for p, b, s, _ in comp_levels]
        grand = sum((v for _, v in totals), Decimal(0))
        if grand > 0:
            pct_dec = Decimal(str(value_area_pct))
            if not pct_dec.is_finite() or pct_dec <= 0 or pct_dec > 1:
                raise ValueError(f'invalid value_area_pct: {value_area_pct!r}')
            poc_i = max(range(len(totals)), key=lambda i: (totals[i][1], -totals[i][0]))
            # Match canonical Rust collector-v4/src/lib.rs:971-1015:
            # exact integer ceiling when volumes are integral (zero float64 loss)
            # and lower-tie expansion (left_v >= right_v picks lower price).
            if all(v == int(v) for _, v in totals):
                grand_i = int(grand)
                if pct_dec == Decimal('0.7') or pct_dec == Decimal('0.70'):
                    target = Decimal((grand_i * 70 + 99) // 100)
                else:
                    num, den = pct_dec.as_integer_ratio()
                    target = Decimal((grand_i * num + den - 1) // den)
            else:
                target = grand * pct_dec
            acc_v = totals[poc_i][1]
            lo_i = hi_i = poc_i
            while acc_v < target and (lo_i > 0 or hi_i + 1 < len(totals)):
                lv = totals[lo_i - 1][1] if lo_i > 0 else None
                rv = totals[hi_i + 1][1] if hi_i + 1 < len(totals) else None
                if lv is not None and (rv is None or lv >= rv):
                    lo_i -= 1
                    acc_v += lv
                elif rv is not None:
                    hi_i += 1
                    acc_v += rv
                else:
                    break
            mean_v = grand / Decimal(len(totals))
            hvns = [round(p, 10) for p, v in totals if v >= Decimal('1.5') * mean_v][:8]
            comp_profile = {
                'poc': totals[poc_i][0],
                'vah': totals[hi_i][0],
                'val': totals[lo_i][0],
                'value_area_pct_actual': round(float(acc_v / grand), 6),
                'level_count': len(totals),
                'hvns': hvns,
            }
            comp_lvns = lvn_zones(comp_levels)

    # Period-by-period value-area overlap & objective acceptance/rejection against prior period VA
    transitions = []
    consec_above_prior_vah = 0
    consec_below_prior_val = 0
    for prev_c, cur_c in zip(valid_cards, valid_cards[1:]):
        p_disp = prev_c.get('profile_prices_display') or prev_c
        c_disp = cur_c.get('profile_prices_display') or cur_c
        try:
            p_val, p_vah, p_poc = float(p_disp['val']), float(p_disp['vah']), float(p_disp['poc'])
            c_val, c_vah, c_poc = float(c_disp['val']), float(c_disp['vah']), float(c_disp['poc'])
        except (KeyError, TypeError, ValueError):
            continue
        ov_lo = max(p_val, c_val)
        ov_hi = min(p_vah, c_vah)
        union_span = max(p_vah, c_vah) - min(p_val, c_val)
        overlap_pct = round(max(0.0, ov_hi - ov_lo) / union_span, 6) if union_span > 0 else 1.0
        c_close = cur_c.get('last_close_display') or cur_c.get('close')
        c_hi = cur_c.get('high_display') or cur_c.get('high')
        c_lo = cur_c.get('low_display') or cur_c.get('low')
        acc_state = 'inside_prior_va'
        if c_close is not None:
            cc = float(c_close)
            if cc > p_vah:
                acc_state = 'accepted_above_prior_vah'
                consec_above_prior_vah += 1
                consec_below_prior_val = 0
            elif cc < p_val:
                acc_state = 'accepted_below_prior_val'
                consec_below_prior_val += 1
                consec_above_prior_vah = 0
            else:
                if c_hi is not None and float(c_hi) > p_vah:
                    acc_state = 'tested_above_vah_closed_inside'
                elif c_lo is not None and float(c_lo) < p_val:
                    acc_state = 'tested_below_val_closed_inside'
                consec_above_prior_vah = 0
                consec_below_prior_val = 0
        transitions.append({
            'from_end_ms': prev_c.get('end_ms'),
            'to_end_ms': cur_c.get('end_ms'),
            'poc_shift_bps': round((c_poc - p_poc) / p_poc * 10_000.0, 4) if p_poc > 0 else None,
            'va_overlap_pct': overlap_pct,
            'auction_state': acc_state,
        })

    mig = poc_migration_velocity(valid_cards, mode=mode, observation_cutoff_ms=observation_cutoff_ms,
                                 decision_ms=decision_ms)
    limitations = [
        'Composite auction metrics summarize retained V4 period profiles objectively; acceptance/rejection labels reflect closed-period price vs prior VA only.',
    ]
    if excluded_profiles:
        limitations.append(f'{len(excluded_profiles)} profile(s) excluded as unqualified; see excluded_profiles. '
                           'Transitions spanning excluded windows are endpoint comparisons, not continuous periods.')
    return {
        'status': 'ok',
        'construct_type': 'v4_composite_auction',
        'periods': len(valid_cards),
        'excluded_profiles': excluded_profiles,
        'composite_profile': comp_profile,
        'composite_lvn_zones': (comp_lvns.get('zones')[:8] if isinstance(comp_lvns, dict) and comp_lvns.get('status') == 'ok' else []),
        'poc_migration': mig,
        'transitions': transitions[-12:],
        'consecutive_closes_above_prior_vah': consec_above_prior_vah,
        'consecutive_closes_below_prior_val': consec_below_prior_val,
        'limitations': limitations,
    }


def v4_flow_persistence(rows, *, split_ratio: float = 0.5, mode=None,
                        observation_cutoff_ms=None, decision_ms=None, symbol=None) -> dict:
    """Measure executed flow persistence, sign streaks, and participation shift across V4 rows (WP3 3.08)."""
    pts = []
    windows = []
    symbols = set()
    excluded = 0
    bound_evidence = observation_cutoff_ms is not None or decision_ms is not None or mode is not None
    from collector_v4 import CollectorV4Reader, V4_LANES
    boot_ids = set()
    for r in rows or ():
        if not isinstance(r, dict):
            excluded += 1
            continue
        row_symbol = r.get('symbol')
        if isinstance(row_symbol, str):
            symbols.add(row_symbol)
        start, end = r.get('start_ms'), r.get('end_ms')
        if bound_evidence:
            cutoff = observation_cutoff_ms if observation_cutoff_ms is not None else decision_ms
            decision = decision_ms if decision_ms is not None else cutoff
            step = V4_LANES['flow']
            if (not row_symbol or (symbol is not None and row_symbol != symbol) or r.get('lane') != 'flow'
                    or type(start) is not int or type(end) is not int or start % step
                    or end <= start or end % step or end > cutoff + 1):
                excluded += 1
                continue
            if r.get('source_schema') == 'collector_v4':
                qualified = CollectorV4Reader.qualified_flow_row(r, cutoff_ms=cutoff, decision_ms=decision)
            else:
                qualified = _card_evidence_disqualification(
                    r, mode=mode, observation_cutoff_ms=cutoff, decision_ms=decision_ms,
                ) is None and bool(r.get('proof_sha256'))
            if not qualified:
                excluded += 1
                continue
            boot_ids.update(r.get('boot_ids') or ([r['boot_id']] if r.get('boot_id') else []))
        if type(start) is int and type(end) is int and end > start:
            windows.append((start, end))
        if r.get('quality') in ('missing', 'unavailable', 'quarantined', 'partial', 'stale', 'evicted', 'unknown'):
            excluded += 1
            continue
        if 'buy_units' in r or 'sell_units' in r:
            if (r.get('status') != 'evaluated' or r.get('availability_known') is not True
                    or not r.get('grid') or r.get('expected_minutes') != r.get('observed_minutes')
                    or r.get('partial_reasons') or r.get('gaps_in_window') or r.get('cross_boot_overlap')):
                excluded += 1
                continue
            buy, sell = r.get('buy_units'), r.get('sell_units')
            _, quote = _v4_quote_figures(r)
            scale = r['grid'][1]
        else:
            # Actual raw rows expose display quote/base decimals, while older
            # caller fixtures may supply only integer units on one grid.
            buy, sell = r.get('buy', r.get('buy_u')), r.get('sell', r.get('sell_u'))
            quote = r.get('quote', r.get('quote_u'))
            scale = 0
        ts = start if type(start) is int else end
        try:
            b_f, s_f = float(buy) / (10 ** scale), float(sell) / (10 ** scale)
        except (TypeError, ValueError, OverflowError):
            excluded += 1
            continue
        tot = b_f + s_f
        if type(ts) is not int or not math.isfinite(tot) or min(b_f, s_f) < 0 or tot <= 0:
            excluded += 1
            continue
        try:
            q_f = float(quote)
        except (TypeError, ValueError, OverflowError):
            q_f = None
        if q_f is not None and (not math.isfinite(q_f) or q_f < 0):
            q_f = None
        pts.append((ts, (b_f - s_f) / tot, q_f, b_f - s_f, tot))
    pts.sort(key=lambda x: x[0])
    windows.sort()
    discontinuous = bool(windows) and (
        len(windows) != len(pts)
        or any(beg != end for (_, end), (beg, _) in zip(windows, windows[1:]))
        or len({end - beg for beg, end in windows}) != 1
    )
    duplicate_start = any(left[0] == right[0] for left, right in zip(pts, pts[1:]))
    if len(pts) < 4 or excluded or discontinuous or duplicate_start or len(symbols) > 1 or len(boot_ids) > 1:
        return {
            'status': 'insufficient',
            'construct_type': 'v4_flow_persistence',
            'rows_evaluated': len(pts),
            'rows_excluded': excluded,
            'limitations': ['At least 4 consecutive valid nonzero, equal-duration V4 flow windows for one instrument required.'],
        }
    deltas = [p[1] for p in pts]
    pos_share = sum(1 for d in deltas if d > 0) / len(deltas)
    neg_share = sum(1 for d in deltas if d < 0) / len(deltas)
    # Current signed streak from most recent bar backward
    last_sign = 1 if deltas[-1] > 0 else (-1 if deltas[-1] < 0 else 0)
    streak = 0
    if last_sign != 0:
        for d in reversed(deltas):
            if (d > 0 and last_sign > 0) or (d < 0 and last_sign < 0):
                streak += 1
            else:
                break
    split_idx = max(1, min(len(pts) - 1, int(round(len(pts) * float(split_ratio)))))
    early, recent = pts[:split_idx], pts[split_idx:]
    early_tot = sum(p[4] for p in early)
    recent_tot = sum(p[4] for p in recent)
    early_df = sum(p[3] for p in early) / early_tot if early_tot > 0 else None
    recent_df = sum(p[3] for p in recent) / recent_tot if recent_tot > 0 else None
    part_ratio = None
    if all(p[2] is not None for p in pts):
        early_q_avg = sum(p[2] for p in early) / len(early)
        recent_q_avg = sum(p[2] for p in recent) / len(recent)
        part_ratio = round(recent_q_avg / early_q_avg, 4) if early_q_avg > 0 else None
    return {
        'status': 'ok',
        'construct_type': 'v4_flow_persistence',
        'rows_evaluated': len(pts),
        'positive_bar_share': round(pos_share, 6),
        'negative_bar_share': round(neg_share, 6),
        'latest_sign': ('positive' if last_sign > 0 else ('negative' if last_sign < 0 else 'flat')),
        'latest_sign_streak': streak,
        'early_delta_fraction': round(early_df, 6) if early_df is not None else None,
        'recent_delta_fraction': round(recent_df, 6) if recent_df is not None else None,
        'delta_shift': round(recent_df - early_df, 6) if (early_df is not None and recent_df is not None) else None,
        'participation_acceleration_ratio': part_ratio,
        'limitations': ['Measures historical executed flow consistency and participation change only; not a directional forecast.'],
    }


CHART_EVIDENCE_SCHEMA = 'openbot-chart-evidence-v1'


def _normalize_chart_grid(grid):
    """Normalize a V4 integer grid `[price_scale, qty_scale, tick_units]`."""
    if isinstance(grid, (list, tuple)) and len(grid) == 3 and all(type(v) is int for v in grid):
        ps, qs, tu = grid
        if ps >= 0 and qs >= 0 and tu > 0:
            return {
                'price_scale': ps,
                'qty_scale': qs,
                'tick_units': tu,
                'consistent': True,
            }
    return None


def _normalize_chart_levels(raw_levels, grid_info):
    """Normalize retained aggressive buy/sell price-level aggregates without fabrication."""
    if not raw_levels or grid_info is None:
        return []
    ps = grid_info['price_scale']
    scale = float(10 ** ps)
    out = []
    for entry in raw_levels:
        if isinstance(entry, dict):
            pu = entry.get('price_units')
            bu = entry.get('buy_units')
            su = entry.get('sell_units')
            cnt = entry.get('trade_count', entry.get('count'))
        elif isinstance(entry, (list, tuple)) and len(entry) >= 4:
            pu, bu, su, cnt = entry[0], entry[1], entry[2], entry[3]
        else:
            continue
        if not all(type(v) is int for v in (pu, bu, su, cnt)) or bu < 0 or su < 0 or cnt < 0:
            continue
        out.append({
            'price_units': pu,
            'price_display': pu / scale,
            'buy_units': bu,
            'sell_units': su,
            'delta_units': bu - su,
            'total_units': bu + su,
            'trade_count': cnt,
        })
    out.sort(key=lambda x: x['price_units'])
    return out


def build_chart_evidence_contract(
    symbol: str,
    *,
    flow_card: dict | None = None,
    profile_card: dict | None = None,
    vwap_series: dict | list | None = None,
    cvd_series: list | None = None,
    oi_rows: list | None = None,
    mode: str | None = None,
    observation_cutoff_ms: int | None = None,
    decision_ms: int | None = None,
) -> dict:
    """Build a versioned, read-only Session 2 chart-evidence contract.

    Scope guardrails:
    - Exposes retained evidence interfaces only; no rendering engine.
    - Preserves all qualification disqualifications; never upgrades `insufficient` to `evaluated`.
    - Executed trade aggregates (`aggTrade`) CANNOT reconstruct historical resting L2 liquidity.
    - Missing inputs remain explicitly `available=False` / `None`; never fabricated.
    """
    sym = str(symbol or '').strip().upper()
    if not sym:
        raise ValueError('symbol is required')

    missing_inputs: list[str] = []

    flow_disq = None
    if flow_card is None:
        missing_inputs.append('flow_card_missing')
    else:
        flow_disq = _card_evidence_disqualification(
            flow_card, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms
        )

    prof_disq = None
    if profile_card is None:
        missing_inputs.append('profile_card_missing')
    else:
        prof_disq = _card_evidence_disqualification(
            profile_card, mode=mode, observation_cutoff_ms=observation_cutoff_ms, decision_ms=decision_ms
        )

    flow_grid = _normalize_chart_grid(flow_card.get('grid')) if isinstance(flow_card, dict) else None
    prof_grid = _normalize_chart_grid(profile_card.get('grid')) if isinstance(profile_card, dict) else None
    if flow_grid is not None and prof_grid is not None:
        if (
            flow_grid['price_scale'], flow_grid['qty_scale'], flow_grid['tick_units']
        ) != (
            prof_grid['price_scale'], prof_grid['qty_scale'], prof_grid['tick_units']
        ):
            grid_info = None
            missing_inputs.append('grid_mismatch_between_flow_and_profile')
        else:
            grid_info = prof_grid
    else:
        grid_info = prof_grid or flow_grid
        if grid_info is None:
            if (isinstance(flow_card, dict) and 'mixed_grids' in (flow_card.get('partial_reasons') or ())) or (
                isinstance(profile_card, dict) and 'mixed_grids' in (profile_card.get('partial_reasons') or ())
            ):
                missing_inputs.append('mixed_grids')
            else:
                missing_inputs.append('grid_unavailable')

    # Footprint levels (strictly from retained profile levels, never fabricated from flow-only cards)
    raw_levels = None
    if isinstance(profile_card, dict):
        if profile_card.get('profile_available') and isinstance(profile_card.get('profile'), dict):
            raw_levels = profile_card['profile'].get('levels') or profile_card['profile'].get('levels_raw')
        elif profile_card.get('levels_raw'):
            raw_levels = profile_card.get('levels_raw')
    levels = _normalize_chart_levels(raw_levels, grid_info)
    footprint_available = bool(levels and grid_info is not None)
    if not footprint_available:
        missing_inputs.append('profile_levels_unavailable')

    imbalance_summary = None
    if footprint_available:
        imb_input = [(lv['price_units'], lv['buy_units'], lv['sell_units'], lv['trade_count']) for lv in levels]
        try:
            imbalance_summary = v4_footprint_imbalance(imb_input)
        except Exception:
            imbalance_summary = None

    # Volume profile summary
    prof_obj = profile_card.get('profile') if isinstance(profile_card, dict) and isinstance(profile_card.get('profile'), dict) else None
    vp_available = bool(prof_obj is not None and grid_info is not None and prof_obj.get('poc') is not None)
    if vp_available:
        scale = float(10 ** grid_info['price_scale'])
        poc_u = prof_obj.get('poc')
        vah_u = prof_obj.get('vah')
        val_u = prof_obj.get('val')
        volume_profile = {
            'available': True,
            'poc_price_units': poc_u,
            'vah_price_units': vah_u,
            'val_price_units': val_u,
            'poc_display': (poc_u / scale) if isinstance(poc_u, (int, float)) else None,
            'vah_display': (vah_u / scale) if isinstance(vah_u, (int, float)) else None,
            'val_display': (val_u / scale) if isinstance(val_u, (int, float)) else None,
            'value_area_pct': prof_obj.get('value_area_pct', 0.70),
            'level_count': len(levels),
        }
    else:
        volume_profile = {
            'available': False,
            'poc_price_units': None,
            'vah_price_units': None,
            'val_price_units': None,
            'poc_display': None,
            'vah_display': None,
            'val_display': None,
            'value_area_pct': None,
            'level_count': 0,
        }

    # VWAP anchor & weighting
    if isinstance(vwap_series, dict) and vwap_series.get('status') == 'ok':
        vwap_info = {
            'available': True,
            'source': 'anchored_session_vwap',
            'anchor_kind': vwap_series.get('anchor_kind'),
            'weighting': vwap_series.get('weighting') or 'quote_volume_weighted',
            'vwap_price': vwap_series.get('vwap'),
            'series_count': len(vwap_series.get('points') or ()),
        }
    elif isinstance(vwap_series, list) and vwap_series:
        vwap_info = {
            'available': True,
            'source': 'vwap_series_list',
            'anchor_kind': None,
            'weighting': 'unspecified',
            'vwap_price': vwap_series[-1].get('vwap') if isinstance(vwap_series[-1], dict) else None,
            'series_count': len(vwap_series),
        }
    elif isinstance(flow_card, dict) and grid_info is not None and isinstance(flow_card.get('vwap_fraction'), list) and len(flow_card['vwap_fraction']) == 2 and flow_card['vwap_fraction'][1]:
        num, den = flow_card['vwap_fraction']
        vwap_info = {
            'available': True,
            'source': 'collector_v4_exact_integer_fraction',
            'anchor_kind': 'window_start',
            'weighting': 'exact_quote_units_over_base_units',
            'vwap_price': (num / den) / float(10 ** grid_info['price_scale']),
            'series_count': 1,
        }
    else:
        vwap_info = {
            'available': False,
            'source': None,
            'anchor_kind': None,
            'weighting': None,
            'vwap_price': None,
            'series_count': 0,
        }
        missing_inputs.append('vwap_unavailable')

    # CVD / OI freshness
    cvd_pts = list(cvd_series) if isinstance(cvd_series, list) else []
    cvd_last_ms = None
    if cvd_pts:
        last_c = cvd_pts[-1]
        if isinstance(last_c, (list, tuple)) and last_c and type(last_c[0]) is int:
            cvd_last_ms = last_c[0]
        elif isinstance(last_c, dict) and type(last_c.get('ts_ms')) is int:
            cvd_last_ms = last_c['ts_ms']

    oi_list = list(oi_rows) if isinstance(oi_rows, list) else []
    oi_last_ms = None
    if oi_list:
        oi_times = [
            (_series_time(r) if _series_time(r) is not None else r.get('ts_ms'))
            for r in oi_list if isinstance(r, dict)
        ]
        oi_times = [t for t in oi_times if type(t) is int]
        oi_last_ms = max(oi_times) if oi_times else None

    ref_ms = decision_ms if type(decision_ms) is int else (observation_cutoff_ms if type(observation_cutoff_ms) is int else None)
    cvd_fresh_ms = (ref_ms - cvd_last_ms) if (ref_ms is not None and cvd_last_ms is not None) else None
    oi_fresh_ms = (ref_ms - oi_last_ms) if (ref_ms is not None and oi_last_ms is not None) else None
    aligned_fresh_ms = abs(cvd_last_ms - oi_last_ms) if (cvd_last_ms is not None and oi_last_ms is not None) else None

    return {
        'schema': CHART_EVIDENCE_SCHEMA,
        'symbol': sym,
        'read_only': True,
        'execution_authorized': False,
        'historical_resting_l2_reconstructed': False,
        'source_note': (
            'Executed aggregate-trade evidence only; historical resting L2 order-book liquidity '
            'CANNOT be reconstructed from executed trade aggregates.'
        ),
        'qualification': {
            'flow_qualified': bool(flow_card is not None and flow_disq is None),
            'flow_disqualification': flow_disq,
            'flow_qualification_detail': (flow_card.get('qualification_detail') if isinstance(flow_card, dict) else None),
            'profile_qualified': bool(profile_card is not None and prof_disq is None),
            'profile_disqualification': prof_disq,
            'profile_qualification_detail': (profile_card.get('qualification_detail') if isinstance(profile_card, dict) else None),
        },
        'grid': grid_info,
        'footprint': {
            'available': footprint_available,
            'level_count': len(levels),
            'levels': levels,
            'imbalance_summary': imbalance_summary,
        },
        'volume_profile': volume_profile,
        'vwap': vwap_info,
        'cvd_oi_freshness': {
            'cvd_points': len(cvd_pts),
            'cvd_last_ms': cvd_last_ms,
            'cvd_freshness_ms': cvd_fresh_ms,
            'oi_points': len(oi_list),
            'oi_last_ms': oi_last_ms,
            'oi_freshness_ms': oi_fresh_ms,
            'cvd_oi_alignment_skew_ms': aligned_fresh_ms,
        },
        'missing_inputs': sorted(set(missing_inputs)),
        'session2_capabilities': {
            'can_render_footprint': footprint_available,
            'can_render_volume_profile': vp_available,
            'can_render_vwap': bool(vwap_info['available']),
            'can_render_cvd': bool(cvd_pts),
            'can_render_oi': bool(oi_list),
            'can_reconstruct_resting_l2': False,
        },
    }


def sample_chart_evidence_fixture(symbol: str = 'BTCUSDT') -> dict:
    """Deterministic, non-routable Session 2 chart-evidence fixture for renderer/contract tests."""
    sym = str(symbol or 'BTCUSDT').strip().upper()
    start_ms = 1798704000000
    end_ms = 1798718400000
    levels_raw = [
        (950000, 12000, 4000, 32),
        (950100, 18000, 15000, 45),
        (950200, 26000, 24000, 68),
        (950300, 9000, 28000, 51),
    ]
    flow_card = {
        'symbol': sym,
        'lane': 'flow',
        'status': 'evaluated',
        'quality': 'observed_contiguous_not_reconciled',
        'source_class': 'collector_v4_binance_usdm_aggtrade',
        'proof_sha256': '0' * 64,
        'start_ms': start_ms,
        'end_ms': end_ms,
        'expected_minutes': 240,
        'observed_minutes': 240,
        'grid': [1, 3, 1],
        'vwap_fraction': [sum(p * (b + s) for p, b, s, _ in levels_raw), sum(b + s for _, b, s, _ in levels_raw)],
        'partial_reasons': [],
        'cross_boot_overlap': False,
        'gaps_in_window': 0,
        'multipart_complete': True,
        'availability_known': True,
        'receipt_ms': end_ms + 5000,
        'availability_ms': end_ms + 5000,
        'source_publication_ms': end_ms + 5000,
    }
    profile_card = {
        'symbol': sym,
        'lane': 'profile',
        'status': 'evaluated',
        'quality': 'observed_contiguous_not_reconciled',
        'source_class': 'collector_v4_binance_usdm_aggtrade',
        'proof_sha256': '1' * 64,
        'start_ms': start_ms,
        'end_ms': end_ms,
        'expected_minutes': 240,
        'observed_minutes': 240,
        'grid': [1, 3, 1],
        'profile_available': True,
        'profile': {
            'poc': 950200,
            'vah': 950300,
            'val': 950100,
            'value_area_pct': 0.70,
            'levels_raw': levels_raw,
        },
        'partial_reasons': [],
        'cross_boot_overlap': False,
        'gaps_in_window': 0,
        'multipart_complete': True,
        'availability_known': True,
        'receipt_ms': end_ms + 5000,
        'availability_ms': end_ms + 5000,
        'source_publication_ms': end_ms + 5000,
    }
    contract = build_chart_evidence_contract(
        sym,
        flow_card=flow_card,
        profile_card=profile_card,
        cvd_series=[[start_ms, 8000, 8000], [end_ms - 300000, -19000, -11000]],
        oi_rows=[{'ts_ms': end_ms - 300000, 'open_interest': 123456.0}],
        mode='archive_reconstruction',
        observation_cutoff_ms=end_ms,
    )
    contract['fixture'] = True
    contract['production_routable'] = False
    return contract
