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
