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
