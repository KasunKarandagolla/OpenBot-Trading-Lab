"""Local Pillow + numpy chart renderer with Spec §4.1 corrections:
1. Underlying OI Quantity panel (`sumOpenInterest` with verified unit label, explicit y-axis ticks, % chg).
   USD notional is never plotted alone as leverage; if supplied, labeled and scaled separately.
2. Separately scaled, zoomed Auction Profile (VP) inset panel for `complete_reconciled` profiles only
   (never overlaid onto a wide multi-day price axis; withholds POC/VAH/VAL when not complete_reconciled).
3. Explicit neutral provenance header (symbol/masked label, venue/market, timeframe, bar_count, cutoff_utc,
   indicator definitions). No thesis-revealing annotations (no entry/stop/target lines, no directional titles).
4. Optional qualified footprint rendering (disabled unless explicitly qualified bins provided).
"""
import hashlib
import math
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import time

from PIL import Image, ImageDraw, ImageFont


BG = (16, 19, 24)
PANEL_BG = (22, 26, 33)
GRID = (38, 44, 54)
TEXT = (220, 226, 235)
MUTED = (145, 155, 170)
UP = (38, 166, 154)
DOWN = (239, 83, 80)
VWAP_COL = (255, 193, 7)
OI_COL = (100, 181, 246)
OI_NOTIONAL_COL = (186, 104, 200)
CVD_UP = (77, 208, 225)
CVD_DN = (255, 138, 101)
VP_BUY = (38, 166, 154)
VP_SELL = (239, 83, 80)
VP_POC = (255, 213, 79)
VP_VA = (129, 212, 250)
SHADE = (60, 80, 110)


def _font(size=12):
    for name in ('arial.ttf', 'DejaVuSans.ttf', 'consola.ttf'):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _utc_str(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%MZ')


def _fmt(v):
    av = abs(v)
    if av >= 1e9:
        return f'{v/1e9:.2f}B'
    if av >= 1e6:
        return f'{v/1e6:.2f}M'
    if av >= 1e3:
        return f'{v/1e3:.2f}K'
    if av >= 1:
        return f'{v:.2f}'
    return f'{v:.4f}'


def _rolling_qb_vwap(bars, window=32):
    out = []
    for i in range(len(bars)):
        lo = max(0, i - window + 1)
        seg = bars[lo:i + 1]
        vol = sum(b['v'] for b in seg)
        qv = sum(b['qv'] for b in seg)
        out.append(qv / vol if vol > 0 else None)
    return out


def _fmt_price(v):
    av = abs(v)
    if av >= 100:
        return f'{v:,.1f}' if abs(v - round(v)) >= 0.05 else f'{v:,.0f}'
    if av >= 1:
        return f'{v:.3f}'
    return f'{v:.5f}'


def _draw_y_ticks(draw, x_right, y0, y1, v_min, v_max, font, n_ticks=4, suffix=''):
    if v_max <= v_min:
        v_max = v_min + 1.0
    for i in range(n_ticks + 1):
        frac = i / n_ticks
        y = y1 - frac * (y1 - y0)
        val = v_min + frac * (v_max - v_min)
        draw.line([(x_right, y), (x_right + 4, y)], fill=MUTED, width=1)
        draw.text((x_right + 6, y - 6), f'{_fmt(val)}{suffix}', fill=MUTED, font=font)


def _check_non_overlapping(positions, min_gap=11):
    if len(positions) < 2:
        return True
    s = sorted(positions)
    return all(s[i + 1] - s[i] >= min_gap for i in range(len(s) - 1))


def render_market_chart(
    bars,
    output_path,
    *,
    symbol,
    timeframe,
    cutoff_ms,
    venue_market='Binance USD-M Perpetual',
    mask_ticker=None,
    vwap_window=None,
    include_cvd=None,
    oi_series=None,
    oi_unit=None,
    oi_notional_series=None,
    vp_profile=None,
    approx_overlays=None,
    footprint_bins=None,
    qualified_footprint=False,
    width=1400,
):
    """Render neutral closed-bar chart with verified OI quantity and separate zoomed VP inset.

    oi_series: list of {'ts': int, 'qty': float} aligned to plotted window (underlying quantity!).
    oi_unit: required explicit label when oi_series provided (e.g., 'BTC', 'ETH', 'contracts').
    vp_profile: profile dict; POC/VAH/VAL rendered ONLY when vp_profile['status'] == 'complete_reconciled'.
    """
    t0 = time.perf_counter()
    if not bars:
        raise ValueError('bars cannot be empty')
    if oi_series and not oi_unit:
        raise ValueError('oi_unit label is required when plotting underlying OI quantity')

    tf = timeframe.lower()
    # Apply Spec §4.2 recommended defaults (caller may override explicitly)
    if vwap_window is None:
        vwap_window = None if tf == '1d' else 32
    if include_cvd is None:
        has_taker = any(
            isinstance(b, dict) and (b.get('tq') is not None or (b.get('tb') is not None and b.get('v') is not None))
            for b in bars
        )
        include_cvd = tf in ('1h', '15m') or (tf == '4h' and has_taker)

    # G1 guard on VP rendering
    vp_render = False
    vp_status = vp_profile.get('status') if isinstance(vp_profile, dict) else None
    if vp_status == 'complete_reconciled' and vp_profile.get('rows'):
        vp_render = True
    elif vp_profile is not None and vp_status != 'complete_reconciled':
        # Never render POC/VAH/VAL from unreconciled/discrepant/partial profiles
        vp_render = False

    # Footprint rendering stays gated on explicit qualification
    fp_render = bool(qualified_footprint and footprint_bins)

    display_sym = mask_ticker or symbol
    cutoff_utc = _utc_str(cutoff_ms)

    # Dynamic panel layout
    has_oi = bool(oi_series and len(oi_series) >= 2)
    has_oi_notional = bool(oi_notional_series and len(oi_notional_series) >= 2)
    header_h = 56
    price_h = 390
    vol_h = 110
    cvd_h = 110 if include_cvd else 0
    oi_h = 130 if has_oi else 0
    oin_h = 90 if has_oi_notional else 0
    pad = 12
    footer_h = 26
    total_h = header_h + price_h + pad + vol_h + (pad + cvd_h if cvd_h else 0) + (pad + oi_h if oi_h else 0) + (pad + oin_h if oin_h else 0) + footer_h

    margin_l = 18
    margin_r = 104
    vp_inset_w = 270 if vp_render else 0
    fp_inset_w = 230 if fp_render else 0
    gap_inset = 18 if (vp_inset_w or fp_inset_w) else 0
    chart_w = width - margin_l - margin_r - vp_inset_w - fp_inset_w - gap_inset
    x0 = margin_l
    x1 = x0 + chart_w

    img = Image.new('RGB', (width, total_h), BG)
    draw = ImageDraw.Draw(img)
    f_title = _font(15)
    f_sub = _font(11)
    f_tick = _font(11)

    # Header (neutral, provenance-complete, zero thesis/directional words)
    defs = []
    if vwap_window:
        defs.append(f'{vwap_window}b QB VWAP')
    else:
        defs.append('No session VWAP (1D strategic default)')
    if include_cvd:
        defs.append('Candle Aggregate CVD (window-anchored, NOT L2 orderflow)')
    if has_oi:
        defs.append(f'Underlying OI Qty ({oi_unit})')
    if has_oi_notional:
        defs.append('USD OI Notional (separate scale)')
    if vp_render:
        defs.append(f'Reconciled VP Inset [{_utc_str(vp_profile["start_ms"])} - {_utc_str(vp_profile["end_ms"])}]')
    elif vp_profile is not None:
        defs.append(f'VP WITHHELD ({vp_status})')

    title = f'{display_sym} | {venue_market} | {timeframe.upper()} | {len(bars)} closed bars | cutoff {cutoff_utc}'
    draw.text((margin_l, 10), title, fill=TEXT, font=f_title)
    draw.text((margin_l, 32), ' | '.join(defs), fill=MUTED, font=f_sub)

    panels = []

    # --- Panel 1: Price + optional QB VWAP ---
    py0 = header_h
    py1 = py0 + price_h
    draw.rectangle([x0, py0, x1, py1], fill=PANEL_BG, outline=GRID)
    lows = [b['l'] for b in bars]
    highs = [b['h'] for b in bars]
    pmin, pmax = min(lows), max(highs)
    pad_p = max((pmax - pmin) * 0.06, pmin * 0.001, 1e-9)
    pmin -= pad_p
    pmax += pad_p

    def py(val):
        return py1 - (val - pmin) / (pmax - pmin) * (py1 - py0)

    n = len(bars)
    bar_w = max(1.0, chart_w / max(n, 1))
    body_w = max(1, int(bar_w * 0.65))

    # Window shading on main price chart when VP profile is present
    if vp_render:
        xs = [x0 + (i + 0.5) * bar_w for i, b in enumerate(bars) if b['ct'] >= vp_profile['start_ms'] and b['t'] < vp_profile['end_ms']]
        if xs:
            sx0, sx1 = max(x0, int(min(xs) - bar_w * 0.5)), min(x1, int(max(xs) + bar_w * 0.5))
            draw.rectangle([sx0, py0 + 1, sx1, py1 - 1], fill=(28, 38, 52))
            draw.line([(sx0, py0), (sx0, py1)], fill=SHADE, width=1)
            draw.line([(sx1, py0), (sx1, py1)], fill=SHADE, width=1)

    for g in range(1, 4):
        gy = py0 + g * (py1 - py0) / 4
        draw.line([(x0, gy), (x1, gy)], fill=GRID, width=1)

    for i, b in enumerate(bars):
        cx = x0 + (i + 0.5) * bar_w
        col = UP if b['c'] >= b['o'] else DOWN
        draw.line([(cx, py(b['h'])), (cx, py(b['l']))], fill=col, width=1)
        yo, yc = py(b['o']), py(b['c'])
        top, bot = min(yo, yc), max(yo, yc)
        if bot - top < 1:
            bot = top + 1
        draw.rectangle([cx - body_w / 2, top, cx + body_w / 2, bot], fill=col)

    if vwap_window:
        vw = _rolling_qb_vwap(bars, vwap_window)
        pts = [(x0 + (i + 0.5) * bar_w, py(v)) for i, v in enumerate(vw) if v is not None]
        if len(pts) >= 2:
            draw.line(pts, fill=VWAP_COL, width=2)

    rendered_approx_overlays = []
    if isinstance(approx_overlays, dict):
        overlay_specs = [
            ('d_vwap', 'Anchored D-VWAP', (245, 194, 17)),
            ('w_vwap', 'Anchored W-VWAP', (192, 132, 252)),
            ('approx_poc', 'Approx POC (bar)', (251, 146, 60)),
            ('approx_vah', 'Approx VAH (bar)', (148, 163, 184)),
            ('approx_val', 'Approx VAL (bar)', (148, 163, 184)),
        ]
        used_y = []
        for key, lbl, col in overlay_specs:
            val = approx_overlays.get(key)
            if val is None or not isinstance(val, (int, float)) or not (pmin <= val <= pmax):
                continue
            yy = py(float(val))
            step = 10
            for sx in range(int(x0), int(x1), step * 2):
                draw.line([(sx, yy), (min(int(x1), sx + step), yy)], fill=col, width=1)
            ly = max(py0 + 2, min(py1 - 14, yy - 12))
            if all(abs(ly - uy) >= 12 for uy in used_y):
                draw.text((x0 + 8, ly), f'{lbl}: {_fmt_price(float(val))}', fill=col, font=f_tick)
                used_y.append(ly)
            rendered_approx_overlays.append({'key': key, 'label': lbl, 'price': float(val)})

    _draw_y_ticks(draw, x1, py0, py1, pmin, pmax, f_tick, n_ticks=5)
    panels.append({'name': 'price', 'bounds': [x0, py0, x1, py1], 'y_min': pmin, 'y_max': pmax, 'approx_overlays': rendered_approx_overlays})

    cur_y = py1 + pad

    # --- Panel 2: Quote Volume ---
    vy0, vy1 = cur_y, cur_y + vol_h
    draw.rectangle([x0, vy0, x1, vy1], fill=PANEL_BG, outline=GRID)
    qvs = [b['qv'] for b in bars]
    vmax = max(qvs) * 1.1 if qvs else 1.0
    for i, b in enumerate(bars):
        cx = x0 + (i + 0.5) * bar_w
        col = UP if b['c'] >= b['o'] else DOWN
        h = (b['qv'] / vmax) * (vy1 - vy0 - 4) if vmax > 0 else 0
        draw.rectangle([cx - body_w / 2, vy1 - h, cx + body_w / 2, vy1], fill=col)
    draw.text((x0 + 6, vy0 + 4), 'Quote Volume (USDT)', fill=MUTED, font=f_tick)
    _draw_y_ticks(draw, x1, vy0, vy1, 0, vmax, f_tick, n_ticks=3)
    panels.append({'name': 'quote_volume', 'bounds': [x0, vy0, x1, vy1]})
    cur_y = vy1 + pad

    # --- Panel 3: Window-Anchored Candle Aggregate CVD ---
    if include_cvd:
        cy0, cy1 = cur_y, cur_y + cvd_h
        draw.rectangle([x0, cy0, x1, cy1], fill=PANEL_BG, outline=GRID)
        c_plot_y0 = cy0 + 20
        c_plot_y1 = cy1 - 6
        cvd = []
        acc = 0.0
        for b in bars:
            tq = b.get('tq')
            delta_q = (2.0 * tq - b['qv']) if tq is not None else (2.0 * b['tb'] - b['v']) * b['c']
            acc += delta_q
            cvd.append(acc)
        cmin, cmax = min(cvd), max(cvd)
        if cmax == cmin:
            cmax = cmin + 1.0
        zero_y = c_plot_y1 - (0 - cmin) / (cmax - cmin) * (c_plot_y1 - c_plot_y0)
        if c_plot_y0 <= zero_y <= c_plot_y1:
            draw.line([(x0, zero_y), (x1, zero_y)], fill=GRID, width=1)
        pts = [(x0 + (i + 0.5) * bar_w, c_plot_y1 - (v - cmin) / (cmax - cmin) * (c_plot_y1 - c_plot_y0)) for i, v in enumerate(cvd)]
        if len(pts) >= 2:
            draw.line(pts, fill=CVD_UP if cvd[-1] >= cvd[0] else CVD_DN, width=2)
        draw.text((x0 + 6, cy0 + 4), f'Window-Anchored Candle Aggregate CVD (quote delta; NOT L2) | end {_fmt(cvd[-1])}', fill=MUTED, font=f_tick)
        _draw_y_ticks(draw, x1, c_plot_y0, c_plot_y1, cmin, cmax, f_tick, n_ticks=3)
        panels.append({'name': 'candle_aggregate_cvd', 'bounds': [x0, cy0, x1, cy1]})
        cur_y = cy1 + pad

    def _align_ts_points(series, value_key):
        t_start = bars[0]['t']
        t_end = bars[-1]['ct']
        span = max(t_end - t_start, 1)
        aligned = []
        for p in series:
            ts = p.get('ts')
            if ts is not None:
                if ts < t_start or ts > t_end + (bars[-1]['ct'] - bars[-1]['t'] + 1):
                    continue
                frac = max(0.0, min(1.0, (ts - t_start) / span))
                aligned.append((x0 + frac * chart_w, float(p[value_key]), ts))
        return aligned

    # --- Panel 4: Underlying OI Quantity (verified unit, timestamp-aligned, explicit % chg) ---
    oi_pct_chg = None
    if has_oi:
        oy0, oy1 = cur_y, cur_y + oi_h
        draw.rectangle([x0, oy0, x1, oy1], fill=PANEL_BG, outline=GRID)
        o_plot_y0 = oy0 + 20
        o_plot_y1 = oy1 - 6
        aligned_oi = _align_ts_points(oi_series, 'qty')
        if len(aligned_oi) >= 2:
            vals = [p[1] for p in aligned_oi]
            xs_oi = [p[0] for p in aligned_oi]
            oi_span_lbl = f' | {len(aligned_oi)} pts [{_utc_str(aligned_oi[0][2])} - {_utc_str(aligned_oi[-1][2])}]'
        else:
            vals = [float(p['qty']) for p in oi_series]
            xs_oi = [x0 + (i / max(len(vals) - 1, 1)) * chart_w for i in range(len(vals))]
            oi_span_lbl = f' | {len(vals)} pts (unaligned fallback)'
        omin, omax = min(vals), max(vals)
        pad_o = max((omax - omin) * 0.1, abs(omin) * 0.001, 1e-9)
        omin -= pad_o
        omax += pad_o
        oi_pct_chg = ((vals[-1] - vals[0]) / vals[0] * 100.0) if vals[0] != 0 else None
        pts = [(xp, o_plot_y1 - (v - omin) / (omax - omin) * (o_plot_y1 - o_plot_y0)) for xp, v in zip(xs_oi, vals)]
        draw.line(pts, fill=OI_COL, width=2)
        pct_txt = f'{oi_pct_chg:+.2f}%' if oi_pct_chg is not None else 'n/a'
        draw.text((x0 + 6, oy0 + 4), f'Underlying OI Quantity ({oi_unit}) | chg {pct_txt} | {_fmt(vals[0])} -> {_fmt(vals[-1])}{oi_span_lbl}', fill=TEXT, font=f_tick)
        _draw_y_ticks(draw, x1, o_plot_y0, o_plot_y1, omin, omax, f_tick, n_ticks=4, suffix='')
        panels.append({'name': 'underlying_oi_quantity', 'bounds': [x0, oy0, x1, oy1], 'unit': oi_unit, 'pct_chg': oi_pct_chg, 'points': len(vals), 'timestamp_aligned': len(aligned_oi) >= 2, 'y_min': omin, 'y_max': omax})
        cur_y = oy1 + pad

    # --- Optional Panel 5: USD OI Notional (separately scaled and timestamp-aligned) ---
    if has_oi_notional:
        ny0, ny1 = cur_y, cur_y + oin_h
        draw.rectangle([x0, ny0, x1, ny1], fill=PANEL_BG, outline=GRID)
        n_plot_y0 = ny0 + 20
        n_plot_y1 = ny1 - 6
        aligned_on = _align_ts_points(oi_notional_series, 'notional')
        if len(aligned_on) >= 2:
            nvals = [p[1] for p in aligned_on]
            xs_on = [p[0] for p in aligned_on]
        else:
            nvals = [float(p['notional']) for p in oi_notional_series]
            xs_on = [x0 + (i / max(len(nvals) - 1, 1)) * chart_w for i in range(len(nvals))]
        nmin, nmax = min(nvals), max(nvals)
        pad_n = max((nmax - nmin) * 0.1, abs(nmin) * 0.001, 1e-9)
        nmin -= pad_n
        nmax += pad_n
        n_pct = ((nvals[-1] - nvals[0]) / nvals[0] * 100.0) if nvals[0] != 0 else None
        pts = [(xp, n_plot_y1 - (v - nmin) / (nmax - nmin) * (n_plot_y1 - n_plot_y0)) for xp, v in zip(xs_on, nvals)]
        draw.line(pts, fill=OI_NOTIONAL_COL, width=2)
        draw.text((x0 + 6, ny0 + 4), f'OI USD Notional (SEPARATE SCALE — price-confounded) | chg {n_pct:+.2f}%' if n_pct is not None else 'OI USD Notional', fill=MUTED, font=f_tick)
        _draw_y_ticks(draw, x1, n_plot_y0, n_plot_y1, nmin, nmax, f_tick, n_ticks=2)
        panels.append({'name': 'oi_usd_notional', 'bounds': [x0, ny0, x1, ny1], 'unit': 'USD', 'pct_chg': n_pct, 'timestamp_aligned': len(aligned_on) >= 2})
        cur_y = ny1 + pad

    # --- Separately Scaled Zoomed Reconciled VP Inset Panel ---
    vp_meta = None
    if vp_render:
        ix0 = x1 + margin_r - 12 + gap_inset
        ix1 = ix0 + vp_inset_w - 8
        iy0 = py0
        iy1 = py1
        draw.rectangle([ix0, iy0, ix1, iy1], fill=PANEL_BG, outline=VP_VA)
        vrows = sorted(vp_profile['rows'], key=lambda r: r['price'])
        vp_pmin = min(r['price'] for r in vrows)
        vp_pmax = max(r['price'] for r in vrows)
        span = max(vp_pmax - vp_pmin, float(vp_profile.get('bucket_size', 1.0)), 1e-9)
        vp_lo = vp_pmin - span * 0.10
        vp_hi = vp_pmax + span * 0.10
        top_pad = 44
        bot_pad = 16
        plot_y0 = iy0 + top_pad
        plot_y1 = iy1 - bot_pad
        max_vol = max((r['volume'] for r in vrows), default=1.0) or 1.0

        def vpy(price):
            return plot_y1 - (price - vp_lo) / (vp_hi - vp_lo) * (plot_y1 - plot_y0)

        # Header, verified status badge, and explicit buy/sell side legend
        draw.text((ix0 + 8, iy0 + 6), 'Zoomed Auction Profile (Separate Scale)', fill=TEXT, font=f_tick)
        draw.text((ix0 + 8, iy0 + 21), f'[{_utc_str(vp_profile["start_ms"])} - {_utc_str(vp_profile["end_ms"])}]', fill=MUTED, font=f_tick)
        badge_y = iy0 + 35
        draw.text((ix0 + 8, badge_y - 2), 'complete_reconciled', fill=UP, font=f_tick)
        draw.text((ix0 + 132, badge_y - 2), 'G:buy R:sell', fill=MUTED, font=f_tick)

        bar_h = max(2, int((plot_y1 - plot_y0) / max(len(vrows), 1) * 0.78))
        bar_area_w = (ix1 - ix0) - 86
        for r in vrows:
            yc = vpy(r['price'])
            bw = (r['buy'] / max_vol) * bar_area_w
            sw = (r['sell'] / max_vol) * bar_area_w
            draw.rectangle([ix0 + 6, yc - bar_h / 2, ix0 + 6 + bw, yc + bar_h / 2], fill=VP_BUY)
            draw.rectangle([ix0 + 6 + bw, yc - bar_h / 2, ix0 + 6 + bw + sw, yc + bar_h / 2], fill=VP_SELL)

        # Non-overlapping axis labels for VAH / POC / VAL + explicit price axis ticks
        for frac in (0.0, 0.5, 1.0):
            ty = plot_y1 - frac * (plot_y1 - plot_y0)
            tval = vp_lo + frac * (vp_hi - vp_lo)
            draw.line([(ix0, ty), (ix0 + 4, ty)], fill=MUTED, width=1)
        ref_labels = [
            ('VAH', vp_profile['vah'], VP_VA),
            ('POC', vp_profile['poc'], VP_POC),
            ('VAL', vp_profile['val'], VP_VA),
        ]
        placed_y = []
        raw_ys = [(lbl, pr, col, vpy(pr)) for lbl, pr, col in ref_labels]
        raw_ys.sort(key=lambda item: item[3])
        adjusted = []
        for lbl, pr, col, yy in raw_ys:
            draw.line([(ix0 + 4, yy), (ix1 - 80, yy)], fill=col, width=1)
            ly = yy
            if placed_y and ly - placed_y[-1] < 13:
                ly = placed_y[-1] + 13
            ly = min(plot_y1 - 8, max(plot_y0, ly))
            placed_y.append(ly)
            draw.text((ix1 - 80, ly - 6), f'{lbl} {_fmt_price(pr)}', fill=col, font=f_tick)
            adjusted.append({'label': lbl, 'price': pr, 'y': ly})
        draw.text((ix0 + 6, iy1 - 14), f'Axis: {_fmt_price(vp_pmin)} - {_fmt_price(vp_pmax)} (bin {vp_profile.get("bucket_size", "?")})', fill=MUTED, font=f_tick)

        vp_meta = {
            'status': 'complete_reconciled',
            'bounds': [ix0, iy0, ix1, iy1],
            'price_range': [vp_pmin, vp_pmax],
            'separate_scale': True,
            'labels_non_overlapping': _check_non_overlapping([a['y'] for a in adjusted], min_gap=11),
            'labels': adjusted,
        }
        panels.append({'name': 'volume_profile_inset', **vp_meta})

    # Footer timestamps
    draw.text((x0, total_h - footer_h + 6), _utc_str(bars[0]['t']), fill=MUTED, font=f_tick)
    draw.text((x1 - 110, total_h - footer_h + 6), _utc_str(bars[-1]['ct']), fill=MUTED, font=f_tick)

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_path), format='PNG')
    sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    render_ms = round((time.perf_counter() - t0) * 1000, 2)

    return {
        'path': str(out_path),
        'sha256': sha,
        'width': width,
        'height': total_h,
        'symbol': symbol,
        'display_symbol': display_sym,
        'masked': bool(mask_ticker),
        'timeframe': timeframe,
        'bar_count': len(bars),
        'cutoff_ms': cutoff_ms,
        'cutoff_utc': cutoff_utc,
        'render_ms': render_ms,
        'panels': panels,
        'oi_unit': oi_unit,
        'oi_pct_chg': oi_pct_chg,
        'vp_rendered': vp_render,
        'vp_status': vp_status,
        'vp_meta': vp_meta,
        'footprint_rendered': fp_render,
        'thesis_free': True,
    }


def _dec_val(x):
    if isinstance(x, bool):
        raise ValueError('boolean value not allowed')
    d = Decimal(str(x))
    if not d.is_finite():
        raise ValueError('non-finite numeric value')
    return d


def extract_executed_flow_ladder(result_obj, *, multi_candle=False):
    """Extract and qualify a single-window executed-flow ladder strictly from an orderflow_read handle.

    Multi-candle chronological footprints are NOT supported by provider `orderflow_read`
    (established limitation: provider returns one aggregated window price ladder, no per-candle bins).
    """
    if multi_candle:
        raise ValueError(
            'MULTI_CANDLE_FOOTPRINT_UNSUPPORTED: provider orderflow_read returns a single-window '
            'aggregate executed-flow price ladder only; per-candle chronological price bins do not exist.'
        )
    if not isinstance(result_obj, dict):
        raise ValueError('orderflow result object required')
    pv = result_obj.get('provenance') if isinstance(result_obj.get('provenance'), dict) else {}
    if pv.get('tool') != 'basis_specialist' or pv.get('name') != 'orderflow_read':
        raise ValueError('executed-flow ladder requires a basis_specialist orderflow_read handle')
    rows = result_obj.get('rows') or []
    if not rows or not isinstance(rows[0], dict):
        raise ValueError('orderflow_read handle contains no payload row')
    val = rows[0].get('value')
    if not isinstance(val, dict) or val.get('isError'):
        raise ValueError('orderflow_read handle recorded provider error/unavailable')
    items = val.get('items') or []
    if not items or not isinstance(items[0], dict):
        raise ValueError('orderflow_read handle has no structured item')
    item = items[0]
    if item.get('evidenceType') != 'executed_trades' or item.get('dataAvailable') is not True:
        raise ValueError('orderflow_read payload lacks available executed_trades evidence')
    fp = item.get('footprint')
    if not isinstance(fp, list) or not fp:
        raise ValueError('orderflow_read payload has empty footprint price ladder')
    bucket_raw = item.get('bucketSize')
    if bucket_raw is None:
        raise ValueError('orderflow_read payload missing bucketSize')
    b_dec = _dec_val(bucket_raw)
    if b_dec <= 0:
        raise ValueError('bucketSize must be positive')

    observed = {}
    for entry in fp:
        if not isinstance(entry, dict) or not all(k in entry for k in ('price', 'buy', 'sell')):
            raise ValueError('invalid footprint bin row')
        p_dec = _dec_val(entry['price'])
        buy_v = float(_dec_val(entry['buy']))
        sell_v = float(_dec_val(entry['sell']))
        if p_dec <= 0 or buy_v < 0 or sell_v < 0:
            raise ValueError('invalid negative or nonpositive footprint bin')
        delta_v = float(_dec_val(entry['delta'])) if 'delta' in entry else (buy_v - sell_v)
        trades_v = int(entry['trades']) if isinstance(entry.get('trades'), int) else None
        idx_dec = p_dec / b_dec
        if abs(idx_dec - idx_dec.to_integral_value()) > Decimal('1e-6'):
            raise ValueError(f'footprint bin price {p_dec} not aligned to bucketSize {b_dec}')
        k = int(idx_dec.to_integral_value())
        observed[k] = {
            'price': float(p_dec),
            'buy': buy_v,
            'sell': sell_v,
            'volume': buy_v + sell_v,
            'delta': delta_v,
            'trades': trades_v,
            'observed': True,
        }

    lo_k, hi_k = min(observed), max(observed)
    span_bins = hi_k - lo_k + 1
    if span_bins > 200:
        # Preserve only observed levels when span is very wide, explicitly flagging sparse gaps
        grid_rows = [observed[k] for k in sorted(observed, reverse=True)]
        missing_grid_bins = span_bins - len(observed)
        grid_contiguous = (missing_grid_bins == 0)
    else:
        grid_rows = []
        missing_grid_bins = 0
        for k in range(hi_k, lo_k - 1, -1):
            if k in observed:
                grid_rows.append(observed[k])
            else:
                missing_grid_bins += 1
                grid_rows.append({
                    'price': float(k * b_dec),
                    'buy': None,
                    'sell': None,
                    'volume': None,
                    'delta': None,
                    'trades': None,
                    'observed': False,
                })
        grid_contiguous = (missing_grid_bins == 0)

    levels_shown = int(item.get('levelsShown', len(observed)))
    levels_total = int(item.get('levelsTotal', len(observed)))
    truncated = levels_shown < levels_total
    capped = bool(item.get('capped'))
    coverage_complete = bool(item.get('coverageComplete'))
    rec_status = str(pv.get('specialist_status') or ('partial' if (truncated or capped or not coverage_complete) else 'provider_complete_unreconciled'))
    units = item.get('units') if isinstance(item.get('units'), dict) else {'volume': 'base asset', 'trades': 'aggregate records'}
    poc_raw = item.get('pointOfControl') if isinstance(item.get('pointOfControl'), dict) else None

    return {
        'handle': result_obj.get('handle'),
        'symbol': item.get('symbol') or (pv.get('arguments') or {}).get('symbol'),
        'exchange': item.get('exchange', 'binance'),
        'market': item.get('market', 'futures'),
        'window_from': item.get('from'),
        'window_to': item.get('to'),
        'requested_minutes': item.get('requestedMinutes'),
        'covered_minutes': item.get('coveredMinutes'),
        'covered_seconds': item.get('coveredSeconds'),
        'coverage_complete': coverage_complete,
        'capped': capped,
        'truncated': truncated,
        'levels_shown': levels_shown,
        'levels_total': levels_total,
        'truncated_levels': max(0, levels_total - levels_shown),
        'missing_grid_bins': missing_grid_bins,
        'grid_contiguous': grid_contiguous,
        'reconciliation_status': rec_status,
        'bucket_size': float(b_dec),
        'price_range': item.get('priceRange'),
        'units': units,
        'buy_volume_total': item.get('buyVolume'),
        'sell_volume_total': item.get('sellVolume'),
        'delta_total': item.get('delta'),
        'aggregate_rows': item.get('aggregateRows'),
        'point_of_control': poc_raw,
        'bins': grid_rows,
        'observed_bins_count': len(observed),
        'multi_candle_supported': False,
        'sequence_limitation': 'Single-window executed-trade price ladder only; intrabar sequencing, L2 resting depth, and multi-candle chronological footprints are NOT supported.',
    }


def render_executed_flow_chart(
    ladder,
    output_path,
    *,
    cutoff_ms,
    mask_ticker=None,
    width=980,
):
    """Render a neutral, bounded single-window executed-flow (buy/sell + delta per price) ladder PNG.

    Explicitly marks units, bin width, coverage/reconciliation status, truncation/cap warnings,
    and distinguishes missing/unobserved grid levels from zero.
    """
    t0 = time.perf_counter()
    if not isinstance(ladder, dict) or not ladder.get('bins'):
        raise ValueError('valid extracted executed-flow ladder with bins required')

    bins = ladder['bins']
    sym = ladder.get('symbol') or 'UNKNOWN'
    display_sym = mask_ticker or sym
    exchange = str(ladder.get('exchange', 'binance')).capitalize()
    market = str(ladder.get('market', 'futures')).capitalize()
    cutoff_utc = _utc_str(cutoff_ms)
    rec_status = str(ladder.get('reconciliation_status', 'provider_complete_unreconciled'))
    truncated = bool(ladder.get('truncated'))
    capped = bool(ladder.get('capped'))
    cov_ok = bool(ladder.get('coverage_complete'))
    bucket = ladder.get('bucket_size')
    units = ladder.get('units') or {}
    vol_unit = units.get('volume', 'base asset')

    row_h = 20 if len(bins) <= 28 else 16
    header_h = 88
    footer_h = 34
    plot_h = max(140, len(bins) * row_h + 16)
    total_h = header_h + plot_h + footer_h

    img = Image.new('RGB', (width, total_h), BG)
    draw = ImageDraw.Draw(img)
    f_title = _font(15)
    f_sub = _font(11)
    f_tick = _font(11)

    # Neutral provenance header
    title = f'{display_sym} | {exchange} {market} | Single-Window Executed-Flow Ladder | cutoff {cutoff_utc}'
    win_lbl = f"Window [{ladder.get('window_from') or '?'} -> {ladder.get('window_to') or '?'}] ({ladder.get('covered_minutes')}/{ladder.get('requested_minutes')}m)"
    unit_lbl = f"bin={bucket} | vol unit={vol_unit} | rows={ladder.get('aggregate_rows')} | levels={ladder.get('levels_shown')}/{ladder.get('levels_total')}"
    draw.text((16, 10), title, fill=TEXT, font=f_title)
    draw.text((16, 30), f'{win_lbl} | {unit_lbl}', fill=MUTED, font=f_sub)

    # Status & explicit warning badges
    status_col = UP if rec_status == 'complete_reconciled' else (DOWN if rec_status in ('provider_complete_discrepant', 'partial', 'unavailable') else VWAP_COL)
    badge = f'Status: {rec_status}'
    if truncated:
        badge += f" | TRUNCATED ({ladder.get('levels_shown')}/{ladder.get('levels_total')} levels shown)"
    if capped:
        badge += ' | CAPPED (20k trade limit)'
    if not cov_ok:
        badge += ' | INCOMPLETE COVERAGE'
    draw.text((16, 48), badge, fill=status_col, font=f_sub)

    # Explicit color + text legend
    draw.rectangle([16, 68, 26, 78], fill=VP_BUY)
    draw.text((30, 66), 'G:buy (taker buy)', fill=TEXT, font=f_tick)
    draw.rectangle([148, 68, 158, 78], fill=VP_SELL)
    draw.text((162, 66), 'R:sell (taker sell)', fill=TEXT, font=f_tick)
    draw.text((285, 66), '| Delta = buy - sell | Dashed gap = unobserved/missing (NOT zero)', fill=MUTED, font=f_tick)

    # Plot panel geometry
    px0, py0, px1, py1 = 16, header_h, width - 16, header_h + plot_h
    draw.rectangle([px0, py0, px1, py1], fill=PANEL_BG, outline=GRID)

    axis_x = px0 + 96
    vol_x0 = axis_x + 8
    vol_w = 340
    vol_x1 = vol_x0 + vol_w
    delta_mid = vol_x1 + 115
    delta_half = 85
    txt_x = delta_mid + delta_half + 14

    draw.line([(axis_x, py0), (axis_x, py1)], fill=GRID, width=1)
    draw.line([(delta_mid, py0), (delta_mid, py1)], fill=GRID, width=1)
    draw.text((px0 + 8, py0 + 2), 'Price', fill=MUTED, font=f_tick)
    draw.text((vol_x0, py0 + 2), f'Executed Buy / Sell ({vol_unit})', fill=MUTED, font=f_tick)
    draw.text((delta_mid - 26, py0 + 2), 'Delta', fill=MUTED, font=f_tick)
    draw.text((txt_x, py0 + 2), 'Buy | Sell | Delta', fill=MUTED, font=f_tick)

    obs_bins = [b for b in bins if b.get('observed')]
    max_vol = max((b['volume'] for b in obs_bins), default=1.0) or 1.0
    max_abs_delta = max((abs(b['delta']) for b in obs_bins), default=1.0) or 1.0
    poc_price = (ladder.get('point_of_control') or {}).get('price') if (cov_ok and not capped and not truncated) else None

    for i, b in enumerate(bins):
        yc = py0 + 18 + i * row_h + row_h / 2
        bh = max(4, int(row_h * 0.68))
        p_lbl = _fmt_price(b['price'])
        is_poc = (poc_price is not None and math.isclose(b['price'], float(poc_price), rel_tol=1e-7, abs_tol=1e-9))
        p_col = VP_POC if (is_poc and rec_status == 'complete_reconciled') else (TEXT if b.get('observed') else MUTED)
        draw.text((px0 + 8, yc - 6), p_lbl, fill=p_col, font=f_tick)
        draw.line([(axis_x - 3, yc), (axis_x, yc)], fill=MUTED, width=1)

        if not b.get('observed'):
            # Explicitly distinguish missing/unobserved grid bin from zero
            for gx in range(vol_x0, vol_x1, 10):
                draw.line([(gx, yc), (min(gx + 5, vol_x1), yc)], fill=GRID, width=1)
            draw.text((txt_x, yc - 6), 'unobserved (not 0)', fill=MUTED, font=f_tick)
            continue

        bw = (b['buy'] / max_vol) * vol_w
        sw = (b['sell'] / max_vol) * vol_w
        draw.rectangle([vol_x0, yc - bh / 2, vol_x0 + bw, yc + bh / 2], fill=VP_BUY)
        draw.rectangle([vol_x0 + bw, yc - bh / 2, vol_x0 + bw + sw, yc + bh / 2], fill=VP_SELL)

        dw = (abs(b['delta']) / max_abs_delta) * delta_half
        if b['delta'] >= 0:
            draw.rectangle([delta_mid, yc - bh / 2, delta_mid + dw, yc + bh / 2], fill=CVD_UP)
        else:
            draw.rectangle([delta_mid - dw, yc - bh / 2, delta_mid, yc + bh / 2], fill=DOWN)

        poc_tag = ' [POC]' if (is_poc and rec_status == 'complete_reconciled') else (' [maxV]' if is_poc else '')
        row_txt = f"{_fmt(b['buy'])} | {_fmt(b['sell'])} | {b['delta']:+.2f}{poc_tag}"
        draw.text((txt_x, yc - 6), row_txt, fill=VP_POC if (is_poc and rec_status == 'complete_reconciled') else TEXT, font=f_tick)

    # Footer disclaimer
    footer_txt = 'Single-window executed trades only (NOT L2 depth, NO intrabar sequencing, NO multi-candle footprint). Missing/truncated bins are unobserved, not zero.'
    draw.text((16, total_h - footer_h + 10), footer_txt, fill=MUTED, font=f_tick)

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out_path), format='PNG')
    sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    render_ms = round((time.perf_counter() - t0) * 1000, 2)

    return {
        'path': str(out_path),
        'sha256': sha,
        'width': width,
        'height': total_h,
        'symbol': sym,
        'display_symbol': display_sym,
        'masked': bool(mask_ticker),
        'timeframe': f"single_window_{ladder.get('requested_minutes')}m",
        'bar_count': 1,
        'cutoff_ms': cutoff_ms,
        'cutoff_utc': cutoff_utc,
        'venue_market': f'{exchange} {market}',
        'render_ms': render_ms,
        'panels': [{'name': 'executed_flow_ladder', 'bounds': [px0, py0, px1, py1], 'bucket_size': bucket, 'observed_bins': ladder['observed_bins_count'], 'missing_grid_bins': ladder['missing_grid_bins']}],
        'vp_rendered': False,
        'vp_status': None,
        'footprint_rendered': True,
        'footprint_status': rec_status,
        'footprint_window': [ladder.get('window_from'), ladder.get('window_to')],
        'footprint_bin_width': bucket,
        'footprint_truncated': truncated,
        'footprint_capped': capped,
        'footprint_coverage_complete': cov_ok,
        'footprint_levels_shown': ladder.get('levels_shown'),
        'footprint_levels_total': ladder.get('levels_total'),
        'footprint_missing_grid_bins': ladder.get('missing_grid_bins'),
        'footprint_units': units,
        'multi_candle_supported': False,
        'thesis_free': True,
    }


# ---------------------------------------------------------------------------
# WP13: Matplotlib (Agg) Microstructure Visual Engine (openbot-chart-evidence-v1)
# ---------------------------------------------------------------------------

import json as _json
import os as _os
import shutil as _shutil

MICROSTRUCTURE_RENDERER_VERSION = 'wp13-microstructure-v1'
MICROSTRUCTURE_SIDECAR_SCHEMA = 'openbot-chart-sidecar-v1'
MICROSTRUCTURE_EVIDENCE_SCHEMA = 'openbot-chart-evidence-v1'

# Hex palette matched to chart_renderer dark quant aesthetic
_HEX_BG = '#0d1117'
_HEX_PANEL = '#151b23'
_HEX_GRID = '#262f3b'
_HEX_BORDER = '#303b4a'
_HEX_TEXT = '#e6edf3'
_HEX_MUTED = '#8b949e'
_HEX_UP = '#26a69a'
_HEX_DOWN = '#ef5350'
_HEX_VWAP = '#ffc107'
_HEX_OI = '#64b5f6'
_HEX_CVD_UP = '#4dd0e1'
_HEX_CVD_DN = '#ff8a65'
_HEX_FUND = '#ce93d8'
_HEX_POC = '#ffd54f'
_HEX_VA = '#81d4fa'
_HEX_HVN = '#2d4a46'
_HEX_LVN = '#4a3535'
_HEX_ENTRY = '#26a69a'
_HEX_INVAL = '#ef5350'
_HEX_OBST = '#ffb74d'
_HEX_DEST = '#4fc3f7'
_HEX_IMB_BUY = '#00e676'
_HEX_IMB_SELL = '#ff5252'
_HEX_OK_BG = '#163529'
_HEX_OK_FG = '#56d364'
_HEX_WARN_BG = '#3d2c0b'
_HEX_WARN_FG = '#f2cc60'
_HEX_BAD_BG = '#43191b'
_HEX_BAD_FG = '#ff7b72'


def _ensure_matplotlib():
    import matplotlib
    matplotlib.use('Agg', force=False)
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    from matplotlib.patches import Rectangle, FancyBboxPatch
    from matplotlib.gridspec import GridSpec
    return matplotlib, plt, mdates, Rectangle, FancyBboxPatch, GridSpec


def _effective_tick_size(grid_info, tick_size=None):
    if tick_size is not None:
        try:
            tv = float(tick_size)
            if tv > 0 and math.isfinite(tv):
                return tv
        except (TypeError, ValueError):
            pass
    if isinstance(grid_info, dict):
        ps = grid_info.get('price_scale')
        tu = grid_info.get('tick_units', 1)
        if type(ps) is int and ps >= 0 and type(tu) is int and tu > 0:
            return float(tu) / float(10 ** ps)
    return None


def _decimals_for_price(value, *, price_scale=None, tick_size=None):
    if type(price_scale) is int and price_scale >= 0:
        return min(max(price_scale, 0), 12)
    if tick_size is not None and tick_size > 0:
        try:
            d = Decimal(str(tick_size)).normalize()
            exp = d.as_tuple().exponent
            if exp < 0:
                return min(abs(exp), 12)
        except InvalidOperation:
            pass
    av = abs(float(value))
    if av == 0:
        return 2
    if av >= 1000:
        return 1
    if av >= 10:
        return 2
    if av >= 1:
        return 3
    if av >= 0.01:
        return 5
    # Sub-cent precision: keep at least 4 significant digits after leading zeros
    mag = int(math.floor(math.log10(av)))
    return min(12, max(6, -mag + 3))


def format_adaptive_price(value, *, price_scale=None, tick_size=None, currency='$'):
    """Format prices cleanly across BTC ($95,000.0) and sub-cent instruments ($0.00001234)."""
    if value is None or isinstance(value, bool):
        return 'N/A'
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return 'N/A'
    if not math.isfinite(fv):
        return 'N/A'
    dec = _decimals_for_price(fv, price_scale=price_scale, tick_size=tick_size)
    sign = '-' if fv < 0 else ''
    return f'{sign}{currency}{abs(fv):,.{dec}f}'


def _canonical_json_bytes(obj):
    return _json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False, default=str).encode('utf-8')


def compute_chart_cache_key(evidence, *, params=None, renderer_version=MICROSTRUCTURE_RENDERER_VERSION, cutoff_ms=None):
    """Compute deterministic cache key from (evidence_identity, params, renderer_version, cutoff_ms)."""
    ev_digest = hashlib.sha256(_canonical_json_bytes(evidence)).hexdigest()
    payload = {
        'evidence_sha256': ev_digest,
        'params': params or {},
        'renderer_version': str(renderer_version),
        'cutoff_ms': cutoff_ms,
    }
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _atomic_write_bytes(target_path, data: bytes):
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f'.{target.name}.{_os.getpid()}.{time.time_ns()}.tmp'
    try:
        with tmp.open('wb') as f:
            f.write(data)
            f.flush()
            _os.fsync(f.fileno())
        _os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(target_path, obj: dict):
    data = _json.dumps(obj, indent=2, sort_keys=True, allow_nan=False).encode('utf-8')
    _atomic_write_bytes(target_path, data)


def _prune_cache_dir(cache_root: Path, max_entries: int):
    if max_entries <= 0 or not cache_root.exists():
        return
    pngs = sorted(
        (p for p in cache_root.glob('*.png') if not p.name.startswith('.')),
        key=lambda p: p.stat().st_mtime_ns,
    )
    while len(pngs) > max_entries:
        victim = pngs.pop(0)
        try:
            victim.unlink(missing_ok=True)
        except OSError:
            pass
        sc = victim.with_suffix('.json')
        try:
            sc.unlink(missing_ok=True)
        except OSError:
            pass


def _derive_hvn_lvn_from_levels(levels, *, low_fraction=0.40, high_fraction=0.80):
    """Deterministically derive HVN/LVN zones from retained price-level totals."""
    if not levels:
        return [], []
    totals = [float(lv.get('total_units', 0)) for lv in levels]
    max_t = max(totals) if totals else 0.0
    if max_t <= 0:
        return [], []
    hvns = []
    lvns = []
    for lv in levels:
        tot = float(lv.get('total_units', 0))
        ratio = tot / max_t
        entry = {
            'price_units': lv.get('price_units'),
            'price_display': lv.get('price_display'),
            'total_units': lv.get('total_units'),
            'volume_share_of_poc': round(ratio, 4),
        }
        if ratio >= high_fraction:
            hvns.append(entry)
        elif ratio <= low_fraction:
            lvns.append(entry)
    return hvns, lvns


def _evaluate_qualification_banner(evidence):
    """Return (banner_status, banner_label, reasons, bg_hex, fg_hex)."""
    qual = evidence.get('qualification') if isinstance(evidence.get('qualification'), dict) else {}
    missing = list(evidence.get('missing_inputs') or [])
    flow_ok = bool(qual.get('flow_qualified'))
    prof_ok = bool(qual.get('profile_qualified'))
    flow_disq = qual.get('flow_disqualification')
    prof_disq = qual.get('profile_disqualification')

    reasons = []
    if 'mixed_grids' in missing or 'grid_mismatch_between_flow_and_profile' in missing:
        reasons.append('mixed_grids' if 'mixed_grids' in missing else 'grid_mismatch_between_flow_and_profile')
        if flow_disq:
            reasons.append(f'flow:{flow_disq}')
        if prof_disq:
            reasons.append(f'profile:{prof_disq}')
        return (
            'mixed_grids',
            'DISQUALIFIED: MIXED GRIDS — grid/VWAP/footprint withheld',
            sorted(set(reasons)),
            _HEX_BAD_BG,
            _HEX_BAD_FG,
        )

    if not flow_ok or not prof_ok:
        if flow_disq:
            reasons.append(f'flow:{flow_disq}')
        elif not flow_ok:
            reasons.append('flow:unqualified')
        if prof_disq:
            reasons.append(f'profile:{prof_disq}')
        elif not prof_ok:
            reasons.append('profile:unqualified')
        return (
            'partial_unqualified',
            'UNQUALIFIED / PARTIAL — ' + '; '.join(reasons),
            sorted(set(reasons)),
            _HEX_WARN_BG,
            _HEX_WARN_FG,
        )

    if missing:
        return (
            'qualified_with_gaps',
            'QUALIFIED (with missing inputs: ' + ', '.join(missing) + ')',
            list(missing),
            _HEX_WARN_BG,
            _HEX_WARN_FG,
        )

    return (
        'qualified',
        'QUALIFIED (observed_contiguous_not_reconciled — executed trades only, NOT L2)',
        [],
        _HEX_OK_BG,
        _HEX_OK_FG,
    )


def _normalize_ts_val_series(series, ts_keys=('ts_ms', 'ts', 'time', 'timestamp'), val_keys=('value', 'oi', 'open_interest', 'qty', 'cvd', 'funding_rate', 'rate', 'bps')):
    out = []
    if not isinstance(series, list):
        return out
    for item in series:
        ts = None
        val = None
        if isinstance(item, dict):
            for k in ts_keys:
                if item.get(k) is not None:
                    ts = item[k]
                    break
            for k in val_keys:
                if item.get(k) is not None:
                    val = item[k]
                    break
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            ts = item[0]
            # For cvd_series [[ts_ms, delta, cum_cvd]] prefer cumulative last element when len >= 3
            val = item[2] if len(item) >= 3 else item[1]
        if ts is None or val is None or isinstance(val, bool):
            continue
        try:
            ts_i = int(ts)
            val_f = float(val)
            if not math.isfinite(val_f):
                continue
        except (TypeError, ValueError):
            continue
        out.append((ts_i, val_f))
    out.sort(key=lambda x: x[0])
    return out


def _detect_time_gaps(points, *, multiplier=2.5):
    """Return list of (t0_ms, t1_ms) intervals exceeding multiplier * median spacing."""
    if len(points) < 3:
        return []
    dts = sorted(points[i + 1][0] - points[i][0] for i in range(len(points) - 1) if points[i + 1][0] > points[i][0])
    if not dts:
        return []
    med = dts[len(dts) // 2]
    if med <= 0:
        return []
    gaps = []
    for i in range(len(points) - 1):
        t0, t1 = points[i][0], points[i + 1][0]
        if t1 - t0 > med * multiplier:
            gaps.append((t0, t1))
    return gaps


def _normalize_ohlcv_bars(bars, *, region=None):
    out = []
    if not isinstance(bars, list):
        return out
    t_min = None
    t_max = None
    bar_limit = None
    if isinstance(region, dict):
        t_min = region.get('start_ms')
        t_max = region.get('end_ms')
        bar_limit = region.get('bar_limit')
    elif isinstance(region, (list, tuple)) and len(region) == 2:
        t_min, t_max = region[0], region[1]
    for b in bars:
        if not isinstance(b, dict):
            continue
        t = b.get('t', b.get('open_time', b.get('ts_ms')))
        ct = b.get('ct', b.get('close_time', t))
        if t is None:
            continue
        try:
            t_i = int(t)
            ct_i = int(ct)
            o, h, l, c = float(b['o']), float(b['h']), float(b['l']), float(b['c'])
            v = float(b.get('qv', b.get('v', 0.0)))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (o, h, l, c, v)):
            continue
        if t_min is not None and ct_i < int(t_min):
            continue
        if t_max is not None and t_i > int(t_max):
            continue
        out.append({'t': t_i, 'ct': ct_i, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v})
    out.sort(key=lambda x: x['t'])
    if isinstance(bar_limit, int) and bar_limit > 0 and len(out) > bar_limit:
        out = out[-bar_limit:]
    return out


def _draw_candlesticks(ax, bars, mdates, Rectangle, *, up_col=_HEX_UP, down_col=_HEX_DOWN):
    """Draw crisp matplotlib candlesticks on a UTC datetime axis."""
    if not bars:
        return [], 1.0
    xs = [mdates.date2num(datetime.fromtimestamp(b['t'] / 1000.0, tz=timezone.utc)) for b in bars]
    if len(xs) >= 2:
        diffs = sorted(xs[i + 1] - xs[i] for i in range(len(xs) - 1) if xs[i + 1] > xs[i])
        step = diffs[len(diffs) // 2] if diffs else (15.0 / 1440.0)
    else:
        step = 15.0 / 1440.0
    body_w = step * 0.62
    for x, b in zip(xs, bars):
        col = up_col if b['c'] >= b['o'] else down_col
        ax.plot([x, x], [b['l'], b['h']], color=col, linewidth=1.0, zorder=3)
        lo = min(b['o'], b['c'])
        hi = max(b['o'], b['c'])
        h_body = max(hi - lo, (b['h'] - b['l']) * 0.02, 1e-12)
        rect = Rectangle(
            (x - body_w / 2.0, lo), body_w, h_body,
            facecolor=col, edgecolor=col, linewidth=0.5, zorder=4,
        )
        ax.add_patch(rect)
    return xs, step


def render_microstructure_chart(
    evidence,
    output_path,
    *,
    ohlcv_bars=None,
    timeframe='15m',
    secondary_ohlcv_bars=None,
    secondary_timeframe=None,
    cvd_series=None,
    oi_series=None,
    oi_unit=None,
    funding_series=None,
    vwap_series=None,
    prior_profile=None,
    hvn_lvn_zones=None,
    scenario_geometry=None,
    observation_cutoff_ms=None,
    venue_market='Binance USD-M Perpetual',
    mask_ticker=None,
    tick_size=None,
    region=None,
    anchor_spec=None,
    cache_dir=None,
    max_cache_entries=128,
    write_sidecar=True,
    sidecar_path=None,
    width_px=1600,
    height_px=1060,
    dpi=120,
):
    """Render a deterministic matplotlib (Agg) microstructure PNG + exact-value JSON sidecar.

    Consumes `openbot-chart-evidence-v1` contracts produced by `analytical_microstructure.py`
    and supports all 6 WP13 capabilities:
      (1) Multi-timeframe price / volume / structure
      (2) Footprint (executed aggressive buy/sell per retained level, delta, qualified imbalance)
      (3) Horizontal Volume Profile (POC, VAH, VAL, HVN/LVN, developing value migration)
      (4) Anchored VWAP (explicit event anchor & volume weighting)
      (5) Aligned Price / CVD / OI / Funding (synchronized UTC axis, explicit gaps/unavailability)
      (6) Scenario Geometry (entry regions, invalidation, obstacles, destinations — HYPOTHETICAL)

    Preserves `historical_resting_l2_reconstructed=False` and `execution_authorized=False`.
    """
    t0 = time.perf_counter()
    if not isinstance(evidence, dict) or evidence.get('schema') != MICROSTRUCTURE_EVIDENCE_SCHEMA:
        raise ValueError(f'evidence must be a dict with schema={MICROSTRUCTURE_EVIDENCE_SCHEMA!r}')

    symbol = str(evidence.get('symbol') or 'UNKNOWN').strip().upper()
    display_sym = str(mask_ticker) if mask_ticker else symbol
    grid_info = evidence.get('grid') if isinstance(evidence.get('grid'), dict) else None
    price_scale = grid_info.get('price_scale') if grid_info else None
    eff_tick = _effective_tick_size(grid_info, tick_size=tick_size)

    # Determine observation cutoff
    if observation_cutoff_ms is None:
        fresh = evidence.get('cvd_oi_freshness') or {}
        observation_cutoff_ms = fresh.get('cvd_last_ms') or fresh.get('oi_last_ms')
        if observation_cutoff_ms is None and ohlcv_bars:
            try:
                observation_cutoff_ms = max(int(b.get('ct', b.get('t', 0))) for b in ohlcv_bars if isinstance(b, dict))
            except ValueError:
                observation_cutoff_ms = None
    cutoff_utc = _utc_str(observation_cutoff_ms) if isinstance(observation_cutoff_ms, (int, float)) else 'UNSPECIFIED'

    # Strip scenario geometry automatically when ticker is masked (blind analyst protection)
    effective_scenario = None if mask_ticker else scenario_geometry

    params_for_key = {
        'timeframe': str(timeframe),
        'secondary_timeframe': str(secondary_timeframe) if secondary_timeframe else None,
        'ohlcv_bars': ohlcv_bars,
        'secondary_timeframe': secondary_timeframe,
        'secondary_ohlcv_bars': secondary_ohlcv_bars,
        'cvd_series': cvd_series,
        'oi_series': oi_series,
        'oi_unit': oi_unit,
        'funding_series': funding_series,
        'vwap_series': vwap_series,
        'prior_profile': prior_profile,
        'hvn_lvn_zones': hvn_lvn_zones,
        'scenario_geometry': effective_scenario,
        'venue_market': venue_market,
        'mask_ticker': mask_ticker,
        'tick_size': eff_tick,
        'region': region,
        'anchor_spec': anchor_spec,
        'width_px': int(width_px),
        'height_px': int(height_px),
        'dpi': int(dpi),
    }
    cache_key = compute_chart_cache_key(
        evidence,
        params=params_for_key,
        renderer_version=MICROSTRUCTURE_RENDERER_VERSION,
        cutoff_ms=observation_cutoff_ms,
    )

    out_path = Path(output_path)
    sc_path = Path(sidecar_path) if sidecar_path else out_path.with_suffix('.json')

    # --- Bounded atomic disk cache lookup ---
    if cache_dir:
        c_root = Path(cache_dir)
        c_png = c_root / f'{cache_key}.png'
        c_json = c_root / f'{cache_key}.json'
        if c_png.is_file() and c_json.is_file() and not c_png.is_symlink() and not c_json.is_symlink():
            try:
                cached_sc = _json.loads(c_json.read_text(encoding='utf-8'))
                raw_png = c_png.read_bytes()
                png_sha = hashlib.sha256(raw_png).hexdigest()
                if cached_sc.get('sha256') == png_sha and cached_sc.get('cache_key') == cache_key:
                    _atomic_write_bytes(out_path, raw_png)
                    cached_sc = dict(cached_sc)
                    cached_sc['path'] = str(out_path)
                    cached_sc['sidecar_path'] = str(sc_path) if write_sidecar else None
                    cached_sc['cache_hit'] = True
                    cached_sc['render_ms'] = round((time.perf_counter() - t0) * 1000.0, 2)
                    if write_sidecar:
                        _atomic_write_json(sc_path, cached_sc)
                    return cached_sc
            except Exception:
                # Corrupt cache entry -> fall through and re-render cleanly
                pass

    matplotlib, plt, mdates, Rectangle, FancyBboxPatch, GridSpec = _ensure_matplotlib()

    bars = _normalize_ohlcv_bars(ohlcv_bars or [], region=region)
    sec_bars = _normalize_ohlcv_bars(secondary_ohlcv_bars or [])
    cvd_pts = _normalize_ts_val_series(cvd_series or [])
    oi_pts = _normalize_ts_val_series(oi_series or [], val_keys=('qty', 'open_interest', 'oi', 'value'))
    fund_pts = _normalize_ts_val_series(funding_series or [], val_keys=('bps', 'funding_rate', 'rate', 'value'))
    vwap_pts = _normalize_ts_val_series(vwap_series if isinstance(vwap_series, list) else (vwap_series.get('points', []) if isinstance(vwap_series, dict) else []), val_keys=('vwap', 'value', 'price'))

    banner_status, banner_label, banner_reasons, banner_bg, banner_fg = _evaluate_qualification_banner(evidence)

    fp = evidence.get('footprint') if isinstance(evidence.get('footprint'), dict) else {}
    fp_avail = bool(fp.get('available') and fp.get('levels'))
    levels = list(fp.get('levels') or []) if fp_avail else []
    imb_summary = fp.get('imbalance_summary') if fp_avail else None

    vp = evidence.get('volume_profile') if isinstance(evidence.get('volume_profile'), dict) else {}
    vp_avail = bool(vp.get('available') and vp.get('poc_display') is not None)

    vwap_ev = evidence.get('vwap') if isinstance(evidence.get('vwap'), dict) else {}
    vwap_avail = bool(vwap_ev.get('available') or vwap_pts)
    vwap_price = vwap_ev.get('vwap_price')
    if vwap_price is None and vwap_pts:
        vwap_price = vwap_pts[-1][1]

    # HVN / LVN zones
    if isinstance(hvn_lvn_zones, dict):
        hvn_zones = list(hvn_lvn_zones.get('hvn') or [])
        lvn_zones = list(hvn_lvn_zones.get('lvn') or [])
    else:
        hvn_zones, lvn_zones = _derive_hvn_lvn_from_levels(levels)

    # Value migration relative to optional prior profile
    val_migration = None
    if vp_avail and isinstance(prior_profile, dict) and prior_profile.get('poc_display') is not None:
        poc_cur = float(vp['poc_display'])
        poc_prev = float(prior_profile['poc_display'])
        val_migration = {
            'prior_poc_display': poc_prev,
            'current_poc_display': poc_cur,
            'poc_shift': poc_cur - poc_prev,
            'prior_vah_display': prior_profile.get('vah_display'),
            'prior_val_display': prior_profile.get('val_display'),
            'prior_label': prior_profile.get('label', 'Prior'),
        }

    # Build missing inputs disclosure
    missing_all = set(evidence.get('missing_inputs') or [])
    if not bars:
        missing_all.add('ohlcv_bars_unavailable')
    if not cvd_pts:
        missing_all.add('cvd_series_unavailable')
    if not oi_pts:
        missing_all.add('oi_series_unavailable')
    if not fund_pts:
        missing_all.add('funding_series_unavailable')

    def _pfmt(val):
        return format_adaptive_price(val, price_scale=price_scale, tick_size=eff_tick)

    # --- Figure & GridSpec Layout ---
    fig_w = max(8.0, float(width_px) / float(dpi))
    fig_h = max(6.0, float(height_px) / float(dpi))
    fig = plt.figure(figsize=(fig_w, fig_h), dpi=dpi, facecolor=_HEX_BG)
    plt.rcParams['font.family'] = 'DejaVu Sans'
    plt.rcParams['axes.unicode_minus'] = False

    has_sec = bool(sec_bars)
    gs = GridSpec(
        nrows=5,
        ncols=3,
        figure=fig,
        width_ratios=[3.2, 1.35, 1.25],
        height_ratios=[2.75, 0.72, 0.88, 0.88, 0.72],
        left=0.065,
        right=0.975,
        top=0.865,
        bottom=0.075,
        wspace=0.20,
        hspace=0.40,
    )

    ax_price = fig.add_subplot(gs[0, 0])
    ax_fp = fig.add_subplot(gs[0, 1])
    ax_vp = fig.add_subplot(gs[0, 2])
    ax_vol = fig.add_subplot(gs[1, 0], sharex=ax_price if bars else None)
    ax_cvd = fig.add_subplot(gs[2, 0], sharex=ax_price if bars else None)
    ax_oi = fig.add_subplot(gs[3, 0], sharex=ax_price if bars else None)
    ax_fund = fig.add_subplot(gs[4, 0], sharex=ax_price if bars else None)
    ax_htf = fig.add_subplot(gs[1:3, 1:3])
    ax_meta = fig.add_subplot(gs[3:5, 1:3])

    all_axes = (ax_price, ax_fp, ax_vp, ax_vol, ax_cvd, ax_oi, ax_fund, ax_htf, ax_meta)
    for ax in all_axes:
        ax.set_facecolor(_HEX_PANEL)
        for spine in ax.spines.values():
            spine.set_color(_HEX_BORDER)
            spine.set_linewidth(0.8)
        ax.tick_params(colors=_HEX_MUTED, labelsize=7.5)
        ax.grid(True, color=_HEX_GRID, linewidth=0.5, alpha=0.85)

    # --- Title & Qualification Banner ---
    grid_lbl = (
        f"[{grid_info['price_scale']}, {grid_info['qty_scale']}, {grid_info['tick_units']}]"
        if grid_info else 'UNAVAILABLE'
    )
    tick_lbl = _pfmt(eff_tick) if eff_tick is not None else 'N/A'
    title_line = (
        f"{display_sym}  |  {venue_market}  |  TF: {timeframe.upper()}"
        + (f" + {secondary_timeframe.upper()}" if has_sec and secondary_timeframe else "")
        + f"  |  Grid {grid_lbl}  |  Tick {tick_lbl}  |  Cutoff {cutoff_utc}"
    )
    fig.text(0.02, 0.962, title_line, color=_HEX_TEXT, fontsize=11.0, fontweight='bold', va='center')

    # Qualification banner strip (NEVER hidden!)
    banner_patch = FancyBboxPatch(
        (0.02, 0.905), 0.96, 0.036,
        boxstyle='round,pad=0.004,rounding_size=0.004',
        transform=fig.transFigure,
        facecolor=banner_bg, edgecolor=banner_fg, linewidth=1.0,
    )
    fig.patches.append(banner_patch)
    fig.text(0.03, 0.923, banner_label, color=banner_fg, fontsize=8.8, fontweight='bold', va='center')

    # --- Compute shared price bounds ---
    price_candidates = []
    for b in bars:
        price_candidates.extend([b['l'], b['h']])
    for lv in levels:
        price_candidates.append(float(lv['price_display']))
    if vp_avail:
        for k in ('poc_display', 'vah_display', 'val_display'):
            if vp.get(k) is not None:
                price_candidates.append(float(vp[k]))
    if vwap_price is not None and math.isfinite(float(vwap_price)):
        price_candidates.append(float(vwap_price))
    if isinstance(effective_scenario, dict):
        for reg in effective_scenario.get('entry_regions') or []:
            if isinstance(reg, dict):
                if reg.get('low') is not None:
                    price_candidates.append(float(reg['low']))
                if reg.get('high') is not None:
                    price_candidates.append(float(reg['high']))
        for k in ('invalidation',):
            val = effective_scenario.get(k)
            if isinstance(val, (int, float)):
                price_candidates.append(float(val))
        for lst_k in ('obstacles', 'destinations'):
            for item in effective_scenario.get(lst_k) or []:
                pv = item.get('price') if isinstance(item, dict) else item
                if isinstance(pv, (int, float)):
                    price_candidates.append(float(pv))

    if price_candidates:
        p_lo, p_hi = min(price_candidates), max(price_candidates)
        p_span = max(p_hi - p_lo, abs(p_lo) * 0.002, eff_tick or 1e-9)
        p_lo -= p_span * 0.09
        p_hi += p_span * 0.09
    else:
        p_lo, p_hi = 0.0, 1.0

    # --- Panel (1): Primary Price + (4) Anchored VWAP + (6) Scenario Geometry ---
    price_title = f'Price / Structure ({timeframe.upper()})'
    if effective_scenario:
        price_title += '  [HYPOTHETICAL SCENARIO OVERLAY]'
    ax_price.set_title(price_title, color=_HEX_TEXT, fontsize=8.8, fontweight='bold', loc='left', pad=5)
    ax_price.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda y, _pos: _pfmt(y)))

    if bars:
        xs_bar, bar_step = _draw_candlesticks(ax_price, bars, mdates, Rectangle)
        ax_price.set_xlim(xs_bar[0] - bar_step * 1.4, xs_bar[-1] + bar_step * 1.8)
    else:
        ax_price.text(
            0.5, 0.5, 'OHLCV bars unavailable\n(Reference lines from contract shown if available)',
            transform=ax_price.transAxes, color=_HEX_MUTED, fontsize=8.5, ha='center', va='center',
        )
    ax_price.set_ylim(p_lo, p_hi)

    # (4) Anchored VWAP overlay
    if vwap_avail:
        anchor_lbl = (anchor_spec or {}).get('label') if isinstance(anchor_spec, dict) else None
        if not anchor_lbl:
            anchor_lbl = vwap_ev.get('anchor_kind') or 'window_start'
        weight_lbl = vwap_ev.get('weighting') or 'volume_weighted'
        if vwap_pts:
            vx = [mdates.date2num(datetime.fromtimestamp(t / 1000.0, tz=timezone.utc)) for t, _ in vwap_pts]
            vy = [v for _, v in vwap_pts]
            ax_price.plot(vx, vy, color=_HEX_VWAP, linewidth=1.7, linestyle='-', zorder=5,
                          label=f'Anchored VWAP [{anchor_lbl}] {_pfmt(vy[-1])}')
            ax_price.axvline(vx[0], color=_HEX_VWAP, linewidth=0.9, linestyle=':', alpha=0.8, zorder=2)
            ax_price.text(vx[0], p_hi - (p_hi - p_lo) * 0.03, f' Anchor: {anchor_lbl}',
                          color=_HEX_VWAP, fontsize=6.8, va='top', ha='left')
        elif vwap_price is not None:
            a_ms = vwap_ev.get('anchor_start_ms')
            if type(a_ms) is int:
                xlim_l, xlim_r = ax_price.get_xlim()
                ax_start = max(xlim_l, mdates.date2num(datetime.fromtimestamp(a_ms / 1000.0, tz=timezone.utc)))
                ax_price.plot([ax_start, xlim_r], [float(vwap_price), float(vwap_price)], color=_HEX_VWAP, linewidth=1.5, linestyle='--', zorder=5,
                              label=f'VWAP ({anchor_lbl}, {weight_lbl}): {_pfmt(vwap_price)}')
                ax_price.axvline(ax_start, color=_HEX_VWAP, linewidth=0.9, linestyle=':', alpha=0.8, zorder=2)
            else:
                ax_price.axhline(float(vwap_price), color=_HEX_VWAP, linewidth=1.5, linestyle='--', zorder=5,
                                 label=f'VWAP ({anchor_lbl}, {weight_lbl}): {_pfmt(vwap_price)}')
    else:
        ax_price.text(0.015, 0.04, 'VWAP: UNAVAILABLE', transform=ax_price.transAxes,
                      color=_HEX_WARN_FG, fontsize=7.0, fontweight='bold')

    # Reference POC/VAH/VAL lines on price panel
    if vp_avail:
        ax_price.axhline(float(vp['poc_display']), color=_HEX_POC, linewidth=1.0, linestyle='-.', alpha=0.85,
                         label=f"POC {_pfmt(vp['poc_display'])}")
        if vp.get('vah_display') is not None:
            ax_price.axhline(float(vp['vah_display']), color=_HEX_VA, linewidth=0.8, linestyle=':', alpha=0.7)
        if vp.get('val_display') is not None:
            ax_price.axhline(float(vp['val_display']), color=_HEX_VA, linewidth=0.8, linestyle=':', alpha=0.7)

    # (6) Scenario Geometry (HYPOTHETICAL)
    scenario_rendered = False
    if isinstance(effective_scenario, dict):
        xlim_l, xlim_r = ax_price.get_xlim()
        x_span = xlim_r - xlim_l
        for i, reg in enumerate(effective_scenario.get('entry_regions') or []):
            if isinstance(reg, dict) and reg.get('low') is not None and reg.get('high') is not None:
                lo_r, hi_r = float(reg['low']), float(reg['high'])
                lbl_r = reg.get('label') or f'ENTRY {i + 1}'
                ax_price.axhspan(lo_r, hi_r, color=_HEX_ENTRY, alpha=0.18, zorder=1)
                ax_price.axhline(lo_r, color=_HEX_ENTRY, linewidth=0.8, linestyle='--')
                ax_price.axhline(hi_r, color=_HEX_ENTRY, linewidth=0.8, linestyle='--')
                ax_price.text(xlim_l + x_span * 0.01, (lo_r + hi_r) / 2.0,
                              f' {lbl_r} [HYP]: {_pfmt(lo_r)}-{_pfmt(hi_r)}',
                              color=_HEX_OK_FG, fontsize=6.5, fontweight='bold', va='center', ha='left')
                scenario_rendered = True
        inv = effective_scenario.get('invalidation')
        if isinstance(inv, (int, float)):
            inv_f = float(inv)
            ax_price.axhline(inv_f, color=_HEX_INVAL, linewidth=1.2, linestyle='--', zorder=6,
                             label=f'INVALIDATION [HYP]: {_pfmt(inv_f)}')
            scenario_rendered = True
        for i, obs in enumerate(effective_scenario.get('obstacles') or []):
            pv = obs.get('price') if isinstance(obs, dict) else obs
            lbl = obs.get('label') if isinstance(obs, dict) else f'OBSTACLE {i + 1}'
            if isinstance(pv, (int, float)):
                ax_price.axhline(float(pv), color=_HEX_OBST, linewidth=1.0, linestyle=':', zorder=5,
                                 label=f'{lbl} [HYP]: {_pfmt(pv)}')
                scenario_rendered = True
        for i, dst in enumerate(effective_scenario.get('destinations') or []):
            pv = dst.get('price') if isinstance(dst, dict) else dst
            lbl = dst.get('label') if isinstance(dst, dict) else f'DEST {i + 1}'
            if isinstance(pv, (int, float)):
                ax_price.axhline(float(pv), color=_HEX_DEST, linewidth=1.1, linestyle='-.', zorder=5,
                                 label=f'{lbl} [HYP]: {_pfmt(pv)}')
                scenario_rendered = True
        if scenario_rendered:
            ax_price.text(
                0.985, 0.04, 'HYPOTHETICAL SCENARIO — NOT EXECUTION INSTRUCTION',
                transform=ax_price.transAxes, color=_HEX_WARN_FG, fontsize=6.6,
                fontweight='bold', ha='right', va='bottom',
                bbox=dict(boxstyle='round,pad=0.22', facecolor=_HEX_WARN_BG, edgecolor=_HEX_WARN_FG, linewidth=0.7),
            )

    handles, labels = ax_price.get_legend_handles_labels()
    if handles:
        ax_price.legend(handles, labels, loc='upper left', fontsize=6.4,
                        facecolor=_HEX_BG, edgecolor=_HEX_BORDER, labelcolor=_HEX_TEXT, framealpha=0.9)

    # --- Panel (2): Footprint / Executed-Flow Ladder (Aggregate Only) ---
    ax_fp.set_title('Executed-Flow (Agg, NOT L2)', color=_HEX_TEXT, fontsize=8.0, fontweight='bold', loc='left', pad=5)
    ax_fp.set_ylim(p_lo, p_hi)
    ax_fp.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda y, _pos: _pfmt(y)))
    if fp_avail:
        p_vals = [float(lv['price_display']) for lv in levels]
        buys = [float(lv['buy_units']) for lv in levels]
        sells = [float(lv['sell_units']) for lv in levels]
        deltas = [float(lv['delta_units']) for lv in levels]
        if len(p_vals) >= 2:
            gaps = [abs(p_vals[i + 1] - p_vals[i]) for i in range(len(p_vals) - 1) if p_vals[i + 1] != p_vals[i]]
            bar_h = min(gaps) * 0.72 if gaps else (eff_tick or (p_hi - p_lo) * 0.05)
        else:
            bar_h = max(eff_tick or 0.0, (p_hi - p_lo) * 0.06)
        max_tot = max((b + s for b, s in zip(buys, sells)), default=1.0) or 1.0
        # Centered diverging executed buy (+right) vs sell (-left)
        ax_fp.barh(p_vals, [-s for s in sells], height=bar_h, color=_HEX_DOWN, alpha=0.82, label='Taker Sell')
        ax_fp.barh(p_vals, buys, height=bar_h, color=_HEX_UP, alpha=0.82, label='Taker Buy')
        ax_fp.axvline(0, color=_HEX_MUTED, linewidth=0.7)
        # Mark qualified imbalances if present
        imb_levels = set()
        if isinstance(imb_summary, dict):
            for lst_key in ('buy_imbalances', 'sell_imbalances'):
                for item in imb_summary.get(lst_key) or []:
                    if isinstance(item, dict) and item.get('price_units') is not None:
                        imb_levels.add((lst_key, item['price_units']))
        for lv, pv, b, s, d in zip(levels, p_vals, buys, sells, deltas):
            tag = ''
            col_t = _HEX_TEXT
            if ('buy_imbalances', lv['price_units']) in imb_levels:
                tag = ' [BI]'
                col_t = _HEX_IMB_BUY
            elif ('sell_imbalances', lv['price_units']) in imb_levels:
                tag = ' [SI]'
                col_t = _HEX_IMB_SELL
            ax_fp.text(
                max_tot * 0.04 if d >= 0 else -max_tot * 0.04,
                pv,
                f'd={_fmt(d)}{tag}',
                color=col_t, fontsize=6.0, va='center',
                ha='left' if d >= 0 else 'right',
            )
        ax_fp.set_xlim(-max_tot * 1.15, max_tot * 1.15)
        ax_fp.legend(loc='upper right', fontsize=6.2, facecolor=_HEX_BG, edgecolor=_HEX_BORDER, labelcolor=_HEX_TEXT)
    else:
        reason_txt = 'mixed_grids' if banner_status == 'mixed_grids' else 'profile_levels_unavailable'
        ax_fp.text(
            0.5, 0.5, f'FOOTPRINT UNAVAILABLE\n({reason_txt})\nNever fabricated from flow-only cards',
            transform=ax_fp.transAxes, color=_HEX_BAD_FG if banner_status == 'mixed_grids' else _HEX_MUTED,
            fontsize=7.6, fontweight='bold', ha='center', va='center',
        )

    # --- Panel (3): Horizontal Volume Profile (POC / VAH / VAL / HVN / LVN / Migration) ---
    ax_vp.set_title('Volume Profile (POC / VA)', color=_HEX_TEXT, fontsize=8.0, fontweight='bold', loc='left', pad=5)
    ax_vp.set_ylim(p_lo, p_hi)
    ax_vp.tick_params(axis='y', labelleft=False)
    if fp_avail and vp_avail:
        p_vals = [float(lv['price_display']) for lv in levels]
        tots = [float(lv['total_units']) for lv in levels]
        if len(p_vals) >= 2:
            gaps = [abs(p_vals[i + 1] - p_vals[i]) for i in range(len(p_vals) - 1) if p_vals[i + 1] != p_vals[i]]
            bar_h = min(gaps) * 0.72 if gaps else (eff_tick or (p_hi - p_lo) * 0.05)
        else:
            bar_h = max(eff_tick or 0.0, (p_hi - p_lo) * 0.06)
        max_t = max(tots, default=1.0) or 1.0
        hvn_pu = {z['price_units'] for z in hvn_zones}
        lvn_pu = {z['price_units'] for z in lvn_zones}
        bar_cols = []
        for lv in levels:
            if lv['price_units'] in hvn_pu:
                bar_cols.append(_HEX_VA)
            elif lv['price_units'] in lvn_pu:
                bar_cols.append('#6e5a44')
            else:
                bar_cols.append('#4b5d73')
        ax_vp.barh(p_vals, tots, height=bar_h, color=bar_cols, alpha=0.88, edgecolor=_HEX_BORDER, linewidth=0.4)
        poc_p = float(vp['poc_display'])
        ax_vp.axhline(poc_p, color=_HEX_POC, linewidth=1.4, linestyle='-', label=f'POC {_pfmt(poc_p)}')
        if vp.get('vah_display') is not None:
            ax_vp.axhline(float(vp['vah_display']), color=_HEX_VA, linewidth=1.0, linestyle='--',
                          label=f"VAH {_pfmt(vp['vah_display'])}")
        if vp.get('val_display') is not None:
            ax_vp.axhline(float(vp['val_display']), color=_HEX_VA, linewidth=1.0, linestyle='--',
                          label=f"VAL {_pfmt(vp['val_display'])}")
        if val_migration is not None:
            prev_p = val_migration['prior_poc_display']
            ax_vp.axhline(prev_p, color='#ce93d8', linewidth=0.9, linestyle=':',
                          label=f"Prior POC {_pfmt(prev_p)}")
            ax_vp.annotate(
                '', xy=(max_t * 0.92, poc_p), xytext=(max_t * 0.92, prev_p),
                arrowprops=dict(arrowstyle='->', color='#ce93d8', lw=1.2),
            )
        ax_vp.set_xlim(0, max_t * 1.18)
        ax_vp.legend(loc='upper right', fontsize=6.0, facecolor=_HEX_BG, edgecolor=_HEX_BORDER, labelcolor=_HEX_TEXT)
    else:
        ax_vp.text(
            0.5, 0.5, 'PROFILE UNAVAILABLE\n(POC/VAH/VAL withheld)',
            transform=ax_vp.transAxes, color=_HEX_BAD_FG if banner_status == 'mixed_grids' else _HEX_MUTED,
            fontsize=7.6, fontweight='bold', ha='center', va='center',
        )

    # --- Panel (1b): Quote / Base Volume ---
    ax_vol.set_title('Volume', color=_HEX_TEXT, fontsize=7.6, fontweight='bold', loc='left', pad=3)
    if bars:
        xs_bar = [mdates.date2num(datetime.fromtimestamp(b['t'] / 1000.0, tz=timezone.utc)) for b in bars]
        diffs = sorted(xs_bar[i + 1] - xs_bar[i] for i in range(len(xs_bar) - 1) if xs_bar[i + 1] > xs_bar[i])
        step = diffs[len(diffs) // 2] if diffs else (15.0 / 1440.0)
        cols = [_HEX_UP if b['c'] >= b['o'] else _HEX_DOWN for b in bars]
        ax_vol.bar(xs_bar, [b['v'] for b in bars], width=step * 0.65, color=cols, alpha=0.8)
        ax_vol.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda y, _pos: _fmt(y)))
    else:
        ax_vol.text(0.5, 0.5, 'Volume unavailable (no OHLCV bars)', transform=ax_vol.transAxes,
                    color=_HEX_MUTED, fontsize=7.4, ha='center', va='center')

    # --- Panel (5a): Aligned CVD ---
    ax_cvd.set_title('Aligned CVD (Executed Trade Delta — NOT L2)', color=_HEX_TEXT, fontsize=7.6, fontweight='bold', loc='left', pad=3)
    if cvd_pts:
        cx = [mdates.date2num(datetime.fromtimestamp(t / 1000.0, tz=timezone.utc)) for t, _ in cvd_pts]
        cy = [v for _, v in cvd_pts]
        col = _HEX_CVD_UP if cy[-1] >= cy[0] else _HEX_CVD_DN
        ax_cvd.plot(cx, cy, color=col, linewidth=1.4, label=f'CVD end {_fmt(cy[-1])}')
        ax_cvd.axhline(0, color=_HEX_MUTED, linewidth=0.6, linestyle=':')
        for g0, g1 in _detect_time_gaps(cvd_pts):
            gx0 = mdates.date2num(datetime.fromtimestamp(g0 / 1000.0, tz=timezone.utc))
            gx1 = mdates.date2num(datetime.fromtimestamp(g1 / 1000.0, tz=timezone.utc))
            ax_cvd.axvspan(gx0, gx1, color=_HEX_WARN_FG, alpha=0.14)
        ax_cvd.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda y, _pos: _fmt(y)))
        ax_cvd.legend(loc='upper left', fontsize=6.4, facecolor=_HEX_BG, edgecolor=_HEX_BORDER, labelcolor=_HEX_TEXT)
    else:
        ax_cvd.text(0.5, 0.5, 'CVD UNAVAILABLE', transform=ax_cvd.transAxes,
                    color=_HEX_MUTED, fontsize=7.4, fontweight='bold', ha='center', va='center')

    # --- Panel (5b): Aligned Open Interest ---
    oi_lbl = f' ({oi_unit})' if oi_unit else ' (unit unspecified)'
    ax_oi.set_title(f'Aligned Open Interest{oi_lbl}', color=_HEX_TEXT, fontsize=7.6, fontweight='bold', loc='left', pad=3)
    if oi_pts:
        ox = [mdates.date2num(datetime.fromtimestamp(t / 1000.0, tz=timezone.utc)) for t, _ in oi_pts]
        oy = [v for _, v in oi_pts]
        ax_oi.plot(ox, oy, color=_HEX_OI, linewidth=1.4, marker='o', markersize=2.5,
                   label=f'OI {_fmt(oy[0])} → {_fmt(oy[-1])}')
        for g0, g1 in _detect_time_gaps(oi_pts):
            gx0 = mdates.date2num(datetime.fromtimestamp(g0 / 1000.0, tz=timezone.utc))
            gx1 = mdates.date2num(datetime.fromtimestamp(g1 / 1000.0, tz=timezone.utc))
            ax_oi.axvspan(gx0, gx1, color=_HEX_WARN_FG, alpha=0.14)
        ax_oi.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda y, _pos: _fmt(y)))
        ax_oi.legend(loc='upper left', fontsize=6.4, facecolor=_HEX_BG, edgecolor=_HEX_BORDER, labelcolor=_HEX_TEXT)
    else:
        ax_oi.text(0.5, 0.5, 'OI UNAVAILABLE', transform=ax_oi.transAxes,
                   color=_HEX_MUTED, fontsize=7.4, fontweight='bold', ha='center', va='center')

    # --- Panel (5c): Aligned Funding ---
    ax_fund.set_title('Aligned Funding Rate (bps)', color=_HEX_TEXT, fontsize=7.6, fontweight='bold', loc='left', pad=3)
    if fund_pts:
        fx = [mdates.date2num(datetime.fromtimestamp(t / 1000.0, tz=timezone.utc)) for t, _ in fund_pts]
        fy = [v for _, v in fund_pts]
        ax_fund.axhline(0, color=_HEX_MUTED, linewidth=0.6, linestyle=':')
        ax_fund.plot(fx, fy, color=_HEX_FUND, linewidth=1.3, marker='s', markersize=2.5,
                     label=f'Funding last {fy[-1]:+.2f} bps')
        ax_fund.legend(loc='upper left', fontsize=6.4, facecolor=_HEX_BG, edgecolor=_HEX_BORDER, labelcolor=_HEX_TEXT)
    else:
        ax_fund.text(0.5, 0.5, 'FUNDING UNAVAILABLE (not supplied)', transform=ax_fund.transAxes,
                     color=_HEX_MUTED, fontsize=7.4, fontweight='bold', ha='center', va='center')

    # Format shared UTC time axis on bottom panel
    for ax in (ax_price, ax_vol, ax_cvd, ax_oi):
        ax.tick_params(axis='x', labelbottom=False)
    if bars or cvd_pts or oi_pts or fund_pts:
        ax_fund.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d %H:%M'))
        ax_fund.set_xlabel('UTC Time', color=_HEX_MUTED, fontsize=7.8)

    # --- Secondary Multi-Timeframe Structure Inset ---
    htf_title = f'HTF Context ({secondary_timeframe.upper()})' if has_sec and secondary_timeframe else 'HTF Context (Optional)'
    ax_htf.set_title(htf_title, color=_HEX_TEXT, fontsize=8.0, fontweight='bold', loc='left', pad=4)
    if has_sec:
        _draw_candlesticks(ax_htf, sec_bars, mdates, Rectangle)
        if vp_avail:
            ax_htf.axhline(float(vp['poc_display']), color=_HEX_POC, linewidth=0.9, linestyle='-.', alpha=0.8)
        ax_htf.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda y, _pos: _pfmt(y)))
        ax_htf.xaxis.set_major_formatter(mdates.DateFormatter('%m-%d %H:%M'))
        ax_htf.tick_params(axis='x', labelsize=6.5, rotation=20)
    else:
        ax_htf.text(
            0.5, 0.5, 'Secondary HTF bars not supplied\n(Pass secondary_ohlcv_bars for MTF overlay)',
            transform=ax_htf.transAxes, color=_HEX_MUTED, fontsize=7.4, ha='center', va='center',
        )

    # --- Right-Bottom Authoritative Provenance & Freshness Card ---
    import textwrap as _textwrap
    ax_meta.set_title('Contract Provenance / Exact Summary', color=_HEX_TEXT, fontsize=8.0, fontweight='bold', loc='left', pad=4)
    ax_meta.set_xticks([])
    ax_meta.set_yticks([])
    fresh = evidence.get('cvd_oi_freshness') or {}
    missing_str = ', '.join(sorted(missing_all)) if missing_all else 'none'
    missing_wrapped = _textwrap.fill(f'Missing inputs: {missing_str}', width=62, subsequent_indent='  ')
    meta_lines = [
        f"Schema: {MICROSTRUCTURE_EVIDENCE_SCHEMA}  |  Renderer: {MICROSTRUCTURE_RENDERER_VERSION}",
        f"Symbol: {display_sym}  |  Grid: {grid_lbl}  |  Tick: {tick_lbl}",
        f"Flow qualified: {evidence.get('qualification', {}).get('flow_qualified')}  "
        f"(disq: {evidence.get('qualification', {}).get('flow_disqualification') or 'none'})",
        f"Profile qualified: {evidence.get('qualification', {}).get('profile_qualified')}  "
        f"(disq: {evidence.get('qualification', {}).get('profile_disqualification') or 'none'})",
        f"Footprint levels: {len(levels)} (aggregate only)  |  HVN: {len(hvn_zones)}  LVN: {len(lvn_zones)}",
        f"POC: {_pfmt(vp.get('poc_display'))}  |  VAH: {_pfmt(vp.get('vah_display'))}  |  VAL: {_pfmt(vp.get('val_display'))}",
        f"VWAP: {_pfmt(vwap_price)}  ({vwap_ev.get('source') or 'unavailable'})",
        f"Freshness skew (CVD vs OI): {fresh.get('cvd_oi_alignment_skew_ms')} ms",
        missing_wrapped,
        f"resting_l2_reconstructed: False  |  execution_authorized: False",
    ]
    ax_meta.text(
        0.025, 0.94, '\n'.join(meta_lines),
        transform=ax_meta.transAxes, color=_HEX_TEXT, fontsize=6.7,
        va='top', ha='left', linespacing=1.42, family='DejaVu Sans Mono',
    )

    # Footer safety & authority disclaimer
    fig.text(
        0.02, 0.018,
        'Read-only analytical artifact  |  execution_authorized=False  |  historical_resting_l2_reconstructed=False  |  Exact JSON sidecar is authoritative',
        color=_HEX_MUTED, fontsize=7.4, va='center',
    )

    # --- Save PNG atomically ---
    import io as _io
    buf = _io.BytesIO()
    try:
        fig.savefig(buf, format='PNG', dpi=dpi, facecolor=_HEX_BG)
    finally:
        plt.close(fig)
    png_bytes = buf.getvalue()
    _atomic_write_bytes(out_path, png_bytes)
    png_sha = hashlib.sha256(png_bytes).hexdigest()
    render_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    capabilities_rendered = {
        'price_volume_structure': bool(bars),
        'multi_timeframe_context': bool(bars and sec_bars),
        'footprint_aggregate': bool(fp_avail),
        'footprint_per_bar': False,
        'volume_profile': bool(vp_avail and fp_avail),
        'anchored_vwap': bool(vwap_avail),
        'aligned_cvd': bool(cvd_pts),
        'aligned_oi': bool(oi_pts),
        'aligned_funding': bool(fund_pts),
        'scenario_geometry': bool(scenario_rendered),
    }

    sidecar = {
        'schema': MICROSTRUCTURE_SIDECAR_SCHEMA,
        'evidence_schema': MICROSTRUCTURE_EVIDENCE_SCHEMA,
        'renderer_version': MICROSTRUCTURE_RENDERER_VERSION,
        'cache_key': cache_key,
        'cache_hit': False,
        'path': str(out_path),
        'sidecar_path': str(sc_path) if write_sidecar else None,
        'sha256': png_sha,
        'bytes': len(png_bytes),
        'width': int(width_px),
        'height': int(height_px),
        'dpi': int(dpi),
        'render_ms': render_ms,
        'symbol': symbol,
        'display_symbol': display_sym,
        'masked': bool(mask_ticker),
        'venue_market': venue_market,
        'timeframe': timeframe,
        'secondary_timeframe': secondary_timeframe if has_sec else None,
        'bar_count': len(bars),
        'cutoff_ms': observation_cutoff_ms,
        'cutoff_utc': cutoff_utc,
        'read_only': True,
        'execution_authorized': False,
        'historical_resting_l2_reconstructed': False,
        'thesis_free': not bool(scenario_rendered),
        'qualification': {
            **(evidence.get('qualification') or {}),
            'banner_status': banner_status,
            'banner_label': banner_label,
            'banner_reasons': banner_reasons,
        },
        'grid': {
            **(grid_info or {}),
            'available': grid_info is not None,
            'effective_tick_size': eff_tick,
        },
        'price_format': {
            'price_scale': price_scale,
            'effective_tick_size': eff_tick,
            'sample_poc_formatted': _pfmt(vp.get('poc_display')),
            'sample_vwap_formatted': _pfmt(vwap_price),
        },
        'missing_inputs': sorted(missing_all),
        'capabilities_rendered': capabilities_rendered,
        'exact_values': {
            'footprint_levels': levels,
            'imbalance_summary': imb_summary,
            'volume_profile': vp,
            'hvn_zones': hvn_zones,
            'lvn_zones': lvn_zones,
            'value_migration': val_migration,
            'vwap': vwap_ev,
            'cvd_oi_freshness': fresh,
            'cvd_point_count': len(cvd_pts),
            'cvd_last': {'ts_ms': cvd_pts[-1][0], 'value': cvd_pts[-1][1]} if cvd_pts else None,
            'oi_point_count': len(oi_pts),
            'oi_unit': oi_unit,
            'oi_last': {'ts_ms': oi_pts[-1][0], 'value': oi_pts[-1][1]} if oi_pts else None,
            'funding_point_count': len(fund_pts),
            'funding_last': {'ts_ms': fund_pts[-1][0], 'bps': fund_pts[-1][1]} if fund_pts else None,
            'scenario_geometry': effective_scenario if scenario_rendered else None,
        },
        'source_note': evidence.get('source_note'),
    }

    if write_sidecar:
        _atomic_write_json(sc_path, sidecar)

    if cache_dir:
        c_root = Path(cache_dir)
        c_root.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(c_root / f'{cache_key}.png', png_bytes)
        _atomic_write_json(c_root / f'{cache_key}.json', sidecar)
        _prune_cache_dir(c_root, max_cache_entries)

    return sidecar

