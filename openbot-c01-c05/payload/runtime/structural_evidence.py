"""Shared causal structural market intelligence engine and bounded query layer (WP1/WP2).

Design principles:
- Pure Python, zero new dependencies, reuses comp01_core and c03_math.
- Computes 6 objective, strictly causal primitive families from closed OHLCV bars:
  1. Strict causal confirmed swings (reusing c03_math.strict_swings_causal)
  2. HH / HL / LH / LL progression vs prior comparable confirmed swing of same side & scale
  3. Closed-break geometry against already-confirmed, available prior swings (wick vs close separate)
  4. Three-closed-bar Fair Value Gaps (FVG) + strictly causal post-formation lifecycle
  5. Range & prior UTC-session excursions and reclaims (reusing c03_math.frozen_range_chronology)
  6. Displacement & retention geometry with explicit anchor & opposing reference
- On-demand derived views (no heuristic prediction engines):
  EQH/EQL, iFVG context, OB origin candle slice, breaker role-flip context, dealing-range position.
- Strict causality: formed_ms, confirmed_ms, available_ms kept separate from computed_at_ms.
- Namespaced event_id and origin_event_id: <market>:<symbol>:<lane>:... (no cross-symbol collisions).
- Three-valued query semantics: Match / Non-match / Unknown (missing data never evaluates to False).
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics as st
import time
from typing import Any

import comp01_core as core
import c03_math as m

SCHEMA_VERSION = "jackal-structural-evidence-v1"
INDEX_SCHEMA_VERSION = "jackal-structural-index-v1"
QUERY_SCHEMA_VERSION = "jackal-structural-query-v1"
DEFINITION_VERSION = "struct-v1.1"

LANE_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}

DEFAULT_SWING_K = 3
DEFAULT_RANGE_REF_BARS = 24
DEFAULT_RANGE_OBS_BARS = 8
DEFAULT_ATR_LENGTH = 14
DEFAULT_MAX_ACTIVE_FVGS = 12
DEFAULT_MAX_EVENTS_PER_KIND = 16
MAX_QUERY_LIMIT = 200
MAX_QUERY_SCAN_SYMBOLS = 2000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _finite(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _round_opt(val: Any, ndigits: int = 6) -> float | None:
    if not _finite(val):
        return None
    return round(float(val), ndigits)


def _stable_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def make_origin_event_id(market: str, symbol: str, lane: str, bar_close_ms: int) -> str:
    """Namespaced common-origin identifier scoped by market, symbol, lane, and bar close."""
    return f"{market}:{symbol}:{lane}:bar:{int(bar_close_ms)}"


def make_event_id(market: str, symbol: str, lane: str, kind: str, formed_ms: int, tag: str = "") -> str:
    suffix = f":{tag}" if tag else ""
    return f"{market}:{symbol}:{lane}:{kind}:{int(formed_ms)}{suffix}"


def _effective_available_ms(confirmed_ms: int, input_available_ms: int | None) -> int:
    if isinstance(input_available_ms, int) and input_available_ms > confirmed_ms:
        return input_available_ms
    return int(confirmed_ms)


def _bar_age(bar_index: int, last_index: int) -> int:
    return max(0, int(last_index) - int(bar_index))


def _compute_swing_progression(
    pivots: list[dict[str, Any]],
    *,
    market: str,
    symbol: str,
    lane: str,
    k: int,
    input_available_ms: int | None,
    last_close_ms: int,
    lane_ms: int | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Annotate strict causal swings with HH/HL/LH/LL/EQ_H/EQ_L progression."""
    enriched: list[dict[str, Any]] = []
    prev_by_type: dict[str, dict[str, Any] | None] = {"H": None, "L": None}

    for p in pivots:
        typ = p["type"]
        price = float(p["price"])
        prev = prev_by_type[typ]
        if prev is None:
            rel = "first_high" if typ == "H" else "first_low"
            delta_pct = None
        else:
            prev_p = float(prev["price"])
            if price > prev_p:
                rel = "HH" if typ == "H" else "HL"
            elif price < prev_p:
                rel = "LH" if typ == "H" else "LL"
            else:
                rel = "EQ_H" if typ == "H" else "EQ_L"
            delta_pct = _round_opt(100.0 * (price - prev_p) / prev_p, 4) if prev_p > 0 else None

        formed_ms = int(p["pivot_close_ms"])
        confirmed_ms = int(p["confirmed_close_ms"])
        avail_ms = _effective_available_ms(confirmed_ms, input_available_ms)
        age_ms = max(0, int(last_close_ms) - formed_ms)
        age_bars = int(round(age_ms / lane_ms)) if lane_ms and lane_ms > 0 else None

        rec = {
            "event_id": make_event_id(market, symbol, lane, f"swing_{typ.lower()}_k{k}", formed_ms),
            "origin_event_id": make_origin_event_id(market, symbol, lane, formed_ms),
            "kind": "swing_high" if typ == "H" else "swing_low",
            "side": typ,
            "scale_k": k,
            "price": price,
            "pivot_open_ms": int(p["pivot_open_ms"]),
            "formed_ms": formed_ms,
            "confirmed_ms": confirmed_ms,
            "available_ms": avail_ms,
            "age_ms": age_ms,
            "age_bars": age_bars,
            "relation": rel,
            "vs_prev_same_side_pct": delta_pct,
            "prev_event_id": prev["event_id"] if prev else None,
            "definition_version": f"{DEFINITION_VERSION}:swing-k{k}",
        }
        enriched.append(rec)
        prev_by_type[typ] = rec

    last_h = prev_by_type["H"]
    last_l = prev_by_type["L"]
    high_rel = last_h["relation"] if last_h else "unavailable"
    low_rel = last_l["relation"] if last_l else "unavailable"
    if high_rel == "HH" and low_rel == "HL":
        progression = "higher_highs_higher_lows"
    elif high_rel == "LH" and low_rel == "LL":
        progression = "lower_highs_lower_lows"
    elif high_rel in ("unavailable", "first_high") or low_rel in ("unavailable", "first_low"):
        progression = "insufficient_swings"
    else:
        progression = "mixed_or_transitional"

    summary = {
        "scale_k": k,
        "count": len(enriched),
        "high_relation": high_rel,
        "low_relation": low_rel,
        "progression": progression,
        "last_high": last_h,
        "last_low": last_l,
    }
    return enriched, summary


def _compute_swing_breaks(
    seg: list[dict[str, Any]],
    swings: list[dict[str, Any]],
    *,
    market: str,
    symbol: str,
    lane: str,
    atr_val: float | None,
    input_available_ms: int | None,
) -> list[dict[str, Any]]:
    """Detect closed breaks and wick excursions against already-confirmed, available swings.

    Each confirmed swing can produce at most one closed break event (first closed bar crossing it)
    so subsequent closes beyond the same level are never double-counted as fresh breaks.
    """
    if not seg or not swings:
        return []

    last_idx = len(seg) - 1
    last_close = float(seg[-1]["c"])
    last_close_ms = int(seg[-1]["ct"])
    events: list[dict[str, Any]] = []

    # Track confirmed highs/lows by confirmation timestamp
    swings_by_confirm: dict[int, list[dict[str, Any]]] = {}
    for sw in swings:
        swings_by_confirm.setdefault(int(sw["confirmed_ms"]), []).append(sw)

    active_high: dict[str, Any] | None = None
    active_low: dict[str, Any] | None = None
    broken_ids: set[str] = set()
    last_break_dir: str | None = None

    for idx, bar in enumerate(seg):
        ct = int(bar["ct"])
        close_p = float(bar["c"])
        high_p = float(bar["h"])
        low_p = float(bar["l"])

        # Only check breaks against swings confirmed STRICTLY BEFORE this bar closes
        if active_high is not None and active_high["event_id"] not in broken_ids:
            ref_p = float(active_high["price"])
            if close_p > ref_p:
                broken_ids.add(active_high["event_id"])
                rel_prior = (
                    "continuation" if last_break_dir == "up"
                    else ("opposing" if last_break_dir == "down" else "initial")
                )
                last_break_dir = "up"
                dist_now = last_close - ref_p
                events.append({
                    "event_id": make_event_id(market, symbol, lane, "swing_break_up", ct, active_high["event_id"][-8:]),
                    "origin_event_id": make_origin_event_id(market, symbol, lane, ct),
                    "kind": "swing_break",
                    "direction": "up",
                    "break_type": "closed_break",
                    "reference_event_id": active_high["event_id"],
                    "reference_kind": "swing_high",
                    "reference_price": ref_p,
                    "reference_confirmed_ms": int(active_high["confirmed_ms"]),
                    "crossing_close": close_p,
                    "formed_ms": ct,
                    "confirmed_ms": ct,
                    "available_ms": _effective_available_ms(ct, input_available_ms),
                    "age_bars": _bar_age(idx, last_idx),
                    "age_ms": max(0, last_close_ms - ct),
                    "relation_to_prior_break": rel_prior,
                    "current_distance_pct": _round_opt(100.0 * dist_now / ref_p, 4) if ref_p > 0 else None,
                    "current_distance_atr": _round_opt(dist_now / atr_val, 4) if _finite(atr_val) and atr_val > 0 else None,
                    "retained_beyond_level": last_close > ref_p,
                    "definition_version": f"{DEFINITION_VERSION}:closed-break-v1",
                })
            elif high_p > ref_p and close_p <= ref_p:
                # Record wick excursion without marking closed-break consumed
                events.append({
                    "event_id": make_event_id(market, symbol, lane, "swing_wick_up", ct, active_high["event_id"][-8:]),
                    "origin_event_id": make_origin_event_id(market, symbol, lane, ct),
                    "kind": "swing_wick_excursion",
                    "direction": "up",
                    "break_type": "wick_only",
                    "reference_event_id": active_high["event_id"],
                    "reference_kind": "swing_high",
                    "reference_price": ref_p,
                    "reference_confirmed_ms": int(active_high["confirmed_ms"]),
                    "excursion_extreme": high_p,
                    "crossing_close": close_p,
                    "formed_ms": ct,
                    "confirmed_ms": ct,
                    "available_ms": _effective_available_ms(ct, input_available_ms),
                    "age_bars": _bar_age(idx, last_idx),
                    "age_ms": max(0, last_close_ms - ct),
                    "reclaimed_same_bar": True,
                    "definition_version": f"{DEFINITION_VERSION}:wick-excursion-v1",
                })

        if active_low is not None and active_low["event_id"] not in broken_ids:
            ref_p = float(active_low["price"])
            if close_p < ref_p:
                broken_ids.add(active_low["event_id"])
                rel_prior = (
                    "continuation" if last_break_dir == "down"
                    else ("opposing" if last_break_dir == "up" else "initial")
                )
                last_break_dir = "down"
                dist_now = ref_p - last_close
                events.append({
                    "event_id": make_event_id(market, symbol, lane, "swing_break_down", ct, active_low["event_id"][-8:]),
                    "origin_event_id": make_origin_event_id(market, symbol, lane, ct),
                    "kind": "swing_break",
                    "direction": "down",
                    "break_type": "closed_break",
                    "reference_event_id": active_low["event_id"],
                    "reference_kind": "swing_low",
                    "reference_price": ref_p,
                    "reference_confirmed_ms": int(active_low["confirmed_ms"]),
                    "crossing_close": close_p,
                    "formed_ms": ct,
                    "confirmed_ms": ct,
                    "available_ms": _effective_available_ms(ct, input_available_ms),
                    "age_bars": _bar_age(idx, last_idx),
                    "age_ms": max(0, last_close_ms - ct),
                    "relation_to_prior_break": rel_prior,
                    "current_distance_pct": _round_opt(100.0 * dist_now / ref_p, 4) if ref_p > 0 else None,
                    "current_distance_atr": _round_opt(dist_now / atr_val, 4) if _finite(atr_val) and atr_val > 0 else None,
                    "retained_beyond_level": last_close < ref_p,
                    "definition_version": f"{DEFINITION_VERSION}:closed-break-v1",
                })
            elif low_p < ref_p and close_p >= ref_p:
                events.append({
                    "event_id": make_event_id(market, symbol, lane, "swing_wick_down", ct, active_low["event_id"][-8:]),
                    "origin_event_id": make_origin_event_id(market, symbol, lane, ct),
                    "kind": "swing_wick_excursion",
                    "direction": "down",
                    "break_type": "wick_only",
                    "reference_event_id": active_low["event_id"],
                    "reference_kind": "swing_low",
                    "reference_price": ref_p,
                    "reference_confirmed_ms": int(active_low["confirmed_ms"]),
                    "excursion_extreme": low_p,
                    "crossing_close": close_p,
                    "formed_ms": ct,
                    "confirmed_ms": ct,
                    "available_ms": _effective_available_ms(ct, input_available_ms),
                    "age_bars": _bar_age(idx, last_idx),
                    "age_ms": max(0, last_close_ms - ct),
                    "reclaimed_same_bar": True,
                    "definition_version": f"{DEFINITION_VERSION}:wick-excursion-v1",
                })

        # Now admit swings confirmed at this bar close for FUTURE bars only
        if ct in swings_by_confirm:
            for sw in swings_by_confirm[ct]:
                if sw["side"] == "H":
                    active_high = sw
                else:
                    active_low = sw

    return events


def _compute_fvgs(
    seg: list[dict[str, Any]],
    *,
    market: str,
    symbol: str,
    lane: str,
    atr_val: float | None,
    input_available_ms: int | None,
) -> list[dict[str, Any]]:
    """Three-closed-bar FVG detection with strictly causal post-formation lifecycle.

    Bullish FVG at bar index i (bars i-2, i-1, i): bar[i].l > bar[i-2].h.
    Bearish FVG at bar index i (bars i-2, i-1, i): bar[i].h < bar[i-2].l.
    Lifecycle transitions use ONLY bars strictly after index i (idx > i).
    """
    n = len(seg)
    if n < 3:
        return []

    last_idx = n - 1
    last_close = float(seg[-1]["c"])
    last_close_ms = int(seg[-1]["ct"])
    fvgs: list[dict[str, Any]] = []

    for i in range(2, n):
        b0 = seg[i - 2]
        b1 = seg[i - 1]
        b2 = seg[i]
        h0 = float(b0["h"])
        l0 = float(b0["l"])
        h2 = float(b2["h"])
        l2 = float(b2["l"])

        direction = None
        if l2 > h0:
            direction = "up"
            p_low, p_high = h0, l2
        elif h2 < l0:
            direction = "down"
            p_low, p_high = h2, l0
        else:
            continue

        width = p_high - p_low
        if width <= 0:
            continue

        # Causal post-formation mitigation scan (strictly bars > i)
        touched = False
        first_touch_ms = None
        max_penetration = 0.0
        closed_through = False
        closed_through_ms = None
        post_close_through_retained = 0

        for j in range(i + 1, n):
            bj = seg[j]
            bj_l = float(bj["l"])
            bj_h = float(bj["h"])
            bj_c = float(bj["c"])
            bj_ct = int(bj["ct"])
            if direction == "up":
                if bj_l <= p_high and bj_h >= p_low:
                    if not touched:
                        touched = True
                        first_touch_ms = bj_ct
                    pen = min(width, max(0.0, p_high - bj_l))
                    if pen > max_penetration:
                        max_penetration = pen
                if not closed_through and bj_c < p_low:
                    closed_through = True
                    closed_through_ms = bj_ct
                elif closed_through and bj_c < p_low:
                    post_close_through_retained += 1
            else:
                if bj_h >= p_low and bj_l <= p_high:
                    if not touched:
                        touched = True
                        first_touch_ms = bj_ct
                    pen = min(width, max(0.0, bj_h - p_low))
                    if pen > max_penetration:
                        max_penetration = pen
                if not closed_through and bj_c > p_high:
                    closed_through = True
                    closed_through_ms = bj_ct
                elif closed_through and bj_c > p_high:
                    post_close_through_retained += 1

        mitigation_frac = max_penetration / width if width > 0 else 0.0
        if closed_through:
            state = "closed_through"
        elif mitigation_frac >= 1.0 - 1e-12:
            state = "fully_traversed"
        elif mitigation_frac > 0.0:
            state = "partially_traversed"
        elif touched:
            state = "touched"
        else:
            state = "untouched"

        formed_ms = int(b2["ct"])
        origin_ms = int(b1["ct"])
        mid_price = 0.5 * (p_low + p_high)
        dist_pct = _round_opt(100.0 * (last_close - mid_price) / mid_price, 4) if mid_price > 0 else None

        fvgs.append({
            "event_id": make_event_id(market, symbol, lane, f"fvg_{direction}", formed_ms),
            "origin_event_id": make_origin_event_id(market, symbol, lane, origin_ms),
            "kind": "fvg",
            "direction": direction,
            "price_low": p_low,
            "price_high": p_high,
            "midpoint": mid_price,
            "width": width,
            "width_pct": _round_opt(100.0 * width / mid_price, 4) if mid_price > 0 else None,
            "width_atr": _round_opt(width / atr_val, 4) if _finite(atr_val) and atr_val > 0 else None,
            "impulse_bar_close_ms": origin_ms,
            "formed_ms": formed_ms,
            "confirmed_ms": formed_ms,
            "available_ms": _effective_available_ms(formed_ms, input_available_ms),
            "age_bars": _bar_age(i, last_idx),
            "age_ms": max(0, last_close_ms - formed_ms),
            "state": state,
            "mitigation_fraction": _round_opt(mitigation_frac, 4),
            "first_touch_ms": first_touch_ms,
            "closed_through_ms": closed_through_ms,
            "post_close_through_retained_bars": post_close_through_retained if closed_through else 0,
            "current_distance_to_mid_pct": dist_pct,
            "ohlc_disclosure": "OHLC wick traversal is not proof of executed fills or intrabar order.",
            "definition_version": f"{DEFINITION_VERSION}:fvg-wick-3bar-v1",
        })

    return fvgs


def _compute_prior_utc_session_reclaim(
    seg: list[dict[str, Any]],
    *,
    market: str,
    symbol: str,
    lane: str,
    input_available_ms: int | None,
) -> dict[str, Any]:
    """Compute prior UTC daily session high/low and current-session excursions/reclaims."""
    if not seg:
        return {"status": "unavailable", "reason": "no_closed_bars"}
    day_ms = 86_400_000
    last_bar = seg[-1]
    curr_day_start = (int(last_bar["t"]) // day_ms) * day_ms
    prev_day_start = curr_day_start - day_ms

    prev_bars = [b for b in seg if prev_day_start <= int(b["t"]) < curr_day_start]
    curr_bars = [b for b in seg if int(b["t"]) >= curr_day_start]
    if not prev_bars or not curr_bars:
        return {"status": "unavailable", "reason": "prior_utc_session_not_covered"}

    # Check if prior day start is reasonably covered
    lane_ms = LANE_MS.get(lane)
    if lane_ms and (len(prev_bars) != day_ms // lane_ms or int(prev_bars[0]["t"]) != prev_day_start or int(prev_bars[-1]["ct"]) != curr_day_start - 1 or int(curr_bars[0]["t"]) != curr_day_start):
        return {"status": "unavailable", "reason": "prior_utc_session_incomplete"}

    prev_high = max(float(b["h"]) for b in prev_bars)
    prev_low = min(float(b["l"]) for b in prev_bars)
    ref_avail_ms = _effective_available_ms(int(prev_bars[-1]["ct"]), input_available_ms)
    last_idx = len(curr_bars) - 1

    def _side_excursion(side: str) -> dict[str, Any]:
        ex_idx = None
        for idx, b in enumerate(curr_bars):
            if (side == "low" and float(b["l"]) < prev_low) or (side == "high" and float(b["h"]) > prev_high):
                ex_idx = idx
                break
        if ex_idx is None:
            return {"excursion": False}
        ex_bar = curr_bars[ex_idx]
        same_bar = (
            (side == "low" and float(ex_bar["c"]) > prev_low)
            or (side == "high" and float(ex_bar["c"]) < prev_high)
        )
        later_idx = None
        for j in range(ex_idx + 1, len(curr_bars)):
            bj = curr_bars[j]
            if (side == "low" and float(bj["c"]) > prev_low) or (side == "high" and float(bj["c"]) < prev_high):
                later_idx = j
                break
        reclaim_idx = ex_idx if same_bar else later_idx
        reclaim_bar = curr_bars[reclaim_idx] if reclaim_idx is not None else None
        retained = 0
        if reclaim_idx is not None:
            for j in range(reclaim_idx + 1, len(curr_bars)):
                bj = curr_bars[j]
                if (side == "low" and float(bj["c"]) > prev_low) or (side == "high" and float(bj["c"]) < prev_high):
                    retained += 1
        return {
            "excursion": True,
            "excursion_close_ms": int(ex_bar["ct"]),
            "excursion_age_bars": _bar_age(ex_idx, last_idx),
            "same_bar_reclaim": same_bar,
            "strictly_later_reclaim": later_idx is not None,
            "reclaim_close_ms": int(reclaim_bar["ct"]) if reclaim_bar else None,
            "reclaim_age_bars": _bar_age(reclaim_idx, last_idx) if reclaim_idx is not None else None,
            "post_reclaim_retained_bars": retained if reclaim_idx is not None else None,
            "origin_event_id": make_origin_event_id(market, symbol, lane, int(reclaim_bar["ct"])) if reclaim_bar else make_origin_event_id(market, symbol, lane, int(ex_bar["ct"])),
        }

    return {
        "status": "ok",
        "prior_utc_day_start_ms": prev_day_start,
        "prior_session_high": prev_high,
        "prior_session_low": prev_low,
        "reference_available_ms": ref_avail_ms,
        "low_excursion": _side_excursion("low"),
        "high_excursion": _side_excursion("high"),
        "definition_version": f"{DEFINITION_VERSION}:utc-session-v1",
    }


def _compute_displacement(
    seg: list[dict[str, Any]],
    *,
    market: str,
    symbol: str,
    lane: str,
    atr_val: float | None,
    input_available_ms: int | None,
) -> dict[str, Any]:
    """Objective displacement and retention geometry for the latest closed bar & 4-bar impulse."""
    if len(seg) < 2:
        return {"status": "unavailable", "reason": "insufficient_bars"}
    last = seg[-1]
    o, h, l, c = float(last["o"]), float(last["h"]), float(last["l"]), float(last["c"])
    rng = h - l
    body = c - o
    close_loc = (c - l) / rng if rng > 0 else None
    body_ratio = abs(body) / rng if rng > 0 else None
    ret_pct = 100.0 * (c / float(seg[-2]["c"]) - 1.0) if float(seg[-2]["c"]) > 0 else None
    qv_tail = [float(b.get("qv") or 0.0) for b in seg[max(0, len(seg) - 21):-1]]
    qv_mean = st.mean(qv_tail) if qv_tail else 0.0
    qv_ratio = (float(last.get("qv") or 0.0) / qv_mean) if qv_mean > 0 else None
    move_atr = (body / atr_val) if (_finite(atr_val) and atr_val > 0) else None
    range_atr = (rng / atr_val) if (_finite(atr_val) and atr_val > 0) else None

    # 4-bar impulse retention
    win = seg[-4:] if len(seg) >= 4 else seg
    win_start = float(win[0]["o"])
    win_high = max(float(b["h"]) for b in win)
    win_low = min(float(b["l"]) for b in win)
    win_net = c - win_start
    if win_net > 0 and (win_high - win_start) > 0:
        win_retention = win_net / (win_high - win_start)
    elif win_net < 0 and (win_start - win_low) > 0:
        win_retention = abs(win_net) / (win_start - win_low)
    else:
        win_retention = None

    ct = int(last["ct"])
    return {
        "status": "ok",
        "origin_event_id": make_origin_event_id(market, symbol, lane, ct),
        "formed_ms": ct,
        "confirmed_ms": ct,
        "available_ms": _effective_available_ms(ct, input_available_ms),
        "signed_body": _round_opt(body, 8),
        "bar_range": _round_opt(rng, 8),
        "body_to_range_ratio": _round_opt(body_ratio, 4),
        "close_location_in_range": _round_opt(close_loc, 4),
        "bar_return_pct": _round_opt(ret_pct, 4),
        "body_atr": _round_opt(move_atr, 4),
        "range_atr": _round_opt(range_atr, 4),
        "qv_vs_20bar_mean": _round_opt(qv_ratio, 4),
        "window4_net_atr": _round_opt(win_net / atr_val, 4) if (_finite(atr_val) and atr_val > 0) else None,
        "window4_retention_ratio": _round_opt(win_retention, 4),
        "definition_version": f"{DEFINITION_VERSION}:displacement-v1",
    }


def compute_symbol_lane_structure(
    rows: list[dict[str, Any]],
    *,
    symbol: str,
    lane: str,
    cutoff_ms: int,
    market: str = "futures",
    input_available_ms: int | None = None,
    swing_k: int = DEFAULT_SWING_K,
    range_ref_bars: int = DEFAULT_RANGE_REF_BARS,
    range_obs_bars: int = DEFAULT_RANGE_OBS_BARS,
    atr_length: int = DEFAULT_ATR_LENGTH,
) -> dict[str, Any]:
    """Compute all 6 strictly causal structural primitive families for one (symbol, lane)."""
    computed_at_ms = _now_ms()
    seg = core.closed_bars(rows, cutoff_ms)
    if not seg:
        return {
            "schema": SCHEMA_VERSION,
            "symbol": symbol,
            "lane": lane,
            "market": market,
            "cutoff_ms": cutoff_ms,
            "quality": "unavailable",
            "reason": "no_closed_bars_before_cutoff",
            "bars_evaluated": 0,
            "computed_at_ms": computed_at_ms,
            "definition_version": DEFINITION_VERSION,
        }

    win_err = core._window_error(seg, LANE_MS.get(lane))
    if win_err:
        return {
            "schema": SCHEMA_VERSION,
            "symbol": symbol,
            "lane": lane,
            "market": market,
            "cutoff_ms": cutoff_ms,
            "quality": "unavailable",
            "reason": f"invalid_window:{win_err}",
            "bars_evaluated": len(seg),
            "computed_at_ms": computed_at_ms,
            "definition_version": DEFINITION_VERSION,
        }

    last_bar = seg[-1]
    last_close = float(last_bar["c"])
    last_close_ms = int(last_bar["ct"])
    lane_ms = LANE_MS.get(lane)

    atr_res = m.wilder_atr(seg, length=atr_length, cutoff_ms=cutoff_ms)
    atr_val = float(atr_res["atr"]) if atr_res.get("status") == "ok" else None
    atr_pct = float(atr_res["atr_pct"]) if atr_res.get("status") == "ok" else None

    # 1 & 2. Strict causal swings + HH/HL/LH/LL progression
    sw_res = m.strict_swings_causal(seg, k=swing_k, cutoff_ms=cutoff_ms)
    if sw_res.get("status") == "ok":
        swings, swing_summary = _compute_swing_progression(
            sw_res["pivots"],
            market=market,
            symbol=symbol,
            lane=lane,
            k=swing_k,
            input_available_ms=input_available_ms,
            last_close_ms=last_close_ms,
            lane_ms=lane_ms,
        )
    else:
        swings = []
        swing_summary = {"scale_k": swing_k, "count": 0, "progression": "unavailable", "last_high": None, "last_low": None}

    # Nearest opposing confirmed references above & below current close
    above_swings = [p for p in swings if p["price"] > last_close]
    below_swings = [p for p in swings if p["price"] < last_close]
    nearest_above = min(above_swings, key=lambda p: (p["price"] - last_close, -p["confirmed_ms"])) if above_swings else None
    nearest_below = min(below_swings, key=lambda p: (last_close - p["price"], -p["confirmed_ms"])) if below_swings else None

    def _ref_dist(ref: dict[str, Any] | None) -> dict[str, Any] | None:
        if ref is None:
            return None
        d = abs(ref["price"] - last_close)
        return {
            "event_id": ref["event_id"],
            "kind": ref["kind"],
            "price": ref["price"],
            "confirmed_ms": ref["confirmed_ms"],
            "distance_pct": _round_opt(100.0 * d / last_close, 4) if last_close > 0 else None,
            "distance_atr": _round_opt(d / atr_val, 4) if _finite(atr_val) and atr_val > 0 else None,
        }

    # 3. Closed breaks & wick excursions against confirmed swings
    break_events = _compute_swing_breaks(
        seg,
        swings,
        market=market,
        symbol=symbol,
        lane=lane,
        atr_val=atr_val,
        input_available_ms=input_available_ms,
    )
    closed_breaks = [e for e in break_events if e["kind"] == "swing_break"]
    wick_excursions = [e for e in break_events if e["kind"] == "swing_wick_excursion"]
    latest_closed_break = closed_breaks[-1] if closed_breaks else None

    # 4. Three-closed-bar FVGs + strictly causal mitigation
    fvgs = _compute_fvgs(
        seg,
        market=market,
        symbol=symbol,
        lane=lane,
        atr_val=atr_val,
        input_available_ms=input_available_ms,
    )
    active_fvgs = [g for g in fvgs if g["state"] in ("untouched", "touched", "partially_traversed")]
    closed_through_fvgs = [g for g in fvgs if g["state"] == "closed_through"]
    active_fvg_above = [g for g in active_fvgs if g["price_low"] > last_close]
    active_fvg_below = [g for g in active_fvgs if g["price_high"] < last_close]
    active_fvg_containing = [g for g in active_fvgs if g["price_low"] <= last_close <= g["price_high"]]

    # 5. Range & UTC-session excursions/reclaims
    frc = m.frozen_range_chronology(seg, ref_bars=range_ref_bars, obs_bars=range_obs_bars, cutoff_ms=cutoff_ms)
    range_events: list[dict[str, Any]] = []
    range_summary: dict[str, Any] = {"status": frc.get("status", "unavailable")}
    if frc.get("status") == "ok":
        fe = frc["first_event"]
        obs_list = frc["observations"]
        close_ms_to_idx = {int(b["close_ms"]): idx for idx, b in enumerate(obs_list)}
        last_obs_idx = len(obs_list) - 1
        range_summary = {
            "status": "ok",
            "ref_bars": range_ref_bars,
            "obs_bars": range_obs_bars,
            "ref_low": frc["ref_low"],
            "ref_high": frc["ref_high"],
            "ref_available_close_ms": frc["ref_available_close_ms"],
            "obs_ret_pct": _round_opt(frc.get("obs_ret_pct"), 4),
            "signed_efficiency": _round_opt(frc.get("signed_efficiency"), 4),
            "obs_vs_ref_qv_ratio": _round_opt(frc.get("obs_vs_ref_qv_ratio"), 4),
        }
        for side, direction in (("low", "down"), ("high", "up")):
            ev_same = fe[side]["edge_same_or_later"]
            ev_later = fe[side]["edge_strictly_later"]
            b_ms = ev_same.get("breach_close_ms")
            if b_ms is not None:
                b_idx = close_ms_to_idx.get(int(b_ms), last_obs_idx)
                range_events.append({
                    "event_id": make_event_id(market, symbol, lane, f"range_excursion_{direction}", int(b_ms)),
                    "origin_event_id": make_origin_event_id(market, symbol, lane, int(b_ms)),
                    "kind": "range_excursion",
                    "direction": direction,
                    "reference_id": f"range_{range_ref_bars}_{frc['ref_available_close_ms']}_{side}",
                    "reference_price": frc["ref_low"] if side == "low" else frc["ref_high"],
                    "formed_ms": int(b_ms),
                    "confirmed_ms": int(b_ms),
                    "available_ms": _effective_available_ms(int(b_ms), input_available_ms),
                    "age_bars": _bar_age(b_idx, last_obs_idx),
                    "age_ms": max(0, last_close_ms - int(b_ms)),
                    "definition_version": f"{DEFINITION_VERSION}:range-{range_ref_bars}-{range_obs_bars}",
                })
            responses = [(ev_same, ev_same.get("response_close_ms"))]
            later_ms = ev_later.get("response_close_ms")
            if later_ms is not None and later_ms != responses[0][1]:
                responses.append((ev_later, later_ms))
            for response, r_ms in responses:
                if r_ms is None:
                    continue
                r_idx = close_ms_to_idx.get(int(r_ms), last_obs_idx)
                reclaim_dir = "up" if side == "low" else "down"
                range_events.append({
                    "event_id": make_event_id(market, symbol, lane, f"reference_reclaim_{reclaim_dir}", int(r_ms)),
                    "origin_event_id": make_origin_event_id(market, symbol, lane, int(r_ms)),
                    "kind": "reference_reclaim",
                    "direction": reclaim_dir,
                    "reference_id": f"range_{range_ref_bars}_{frc['ref_available_close_ms']}_{side}",
                    "reference_price": frc["ref_low"] if side == "low" else frc["ref_high"],
                    "same_bar_reclaim": (r_ms == b_ms),
                    "strictly_later_reclaim": b_ms is not None and r_ms > b_ms,
                    "post_response_retained_count": response.get("post_response_retained_count"),
                    "formed_ms": int(r_ms),
                    "confirmed_ms": int(r_ms),
                    "available_ms": _effective_available_ms(int(r_ms), input_available_ms),
                    "age_bars": _bar_age(r_idx, last_obs_idx),
                    "age_ms": max(0, last_close_ms - int(r_ms)),
                    "definition_version": f"{DEFINITION_VERSION}:range-{range_ref_bars}-{range_obs_bars}",
                })

    utc_session = _compute_prior_utc_session_reclaim(
        seg, market=market, symbol=symbol, lane=lane, input_available_ms=input_available_ms
    )

    # 6. Displacement & retention
    displacement = _compute_displacement(
        seg, market=market, symbol=symbol, lane=lane, atr_val=atr_val, input_available_ms=input_available_ms
    )

    # Build chronological event timeline for ordered-sequence queries (bounded recent tail)
    timeline = sorted(
        closed_breaks[-DEFAULT_MAX_EVENTS_PER_KIND:]
        + wick_excursions[-DEFAULT_MAX_EVENTS_PER_KIND:]
        + fvgs[-DEFAULT_MAX_EVENTS_PER_KIND:]
        + range_events,
        key=lambda e: (int(e["confirmed_ms"]), 0 if e["kind"] == "range_excursion" else 1, e["event_id"]),
    )

    # Group common-origin events so consumers can detect shared-impulse non-independence
    origin_groups: dict[str, list[str]] = {}
    for ev in timeline:
        oid = ev.get("origin_event_id")
        if oid:
            origin_groups.setdefault(oid, []).append(ev["kind"])
    shared_origins = {k: v for k, v in origin_groups.items() if len(v) > 1}

    # Compact flat fields for fast structured querying & pre-dossier triage
    latest_reclaim = max((e for e in range_events if e["kind"] == "reference_reclaim"),
                         key=lambda e: e["confirmed_ms"], default=None)
    latest_excursion = max((e for e in range_events if e["kind"] == "range_excursion"), key=lambda e: e["confirmed_ms"], default=None)
    ref_above = _ref_dist(nearest_above)
    ref_below = _ref_dist(nearest_below)

    flat = {
        "symbol": symbol,
        "lane": lane,
        "market": market,
        "close": last_close,
        "close_ms": last_close_ms,
        "closed_24h_quote_turnover": (sum(float(b["qv"]) for b in seg[-(86_400_000 // lane_ms):])
                                     if lane_ms and len(seg) >= 86_400_000 // lane_ms else None),
        "atr": _round_opt(atr_val, 8),
        "atr_pct": _round_opt(atr_pct, 4),
        "swing_progression": swing_summary["progression"],
        "swing_high_relation": swing_summary.get("high_relation"),
        "swing_low_relation": swing_summary.get("low_relation"),
        "latest_break_dir": latest_closed_break["direction"] if latest_closed_break else None,
        "latest_break_age_bars": latest_closed_break["age_bars"] if latest_closed_break else None,
        "latest_break_age_ms": latest_closed_break["age_ms"] if latest_closed_break else None,
        "latest_break_relation": latest_closed_break["relation_to_prior_break"] if latest_closed_break else None,
        "latest_break_retained": latest_closed_break["retained_beyond_level"] if latest_closed_break else None,
        "latest_break_origin_id": latest_closed_break["origin_event_id"] if latest_closed_break else None,
        "active_fvg_count": len(active_fvgs),
        "active_fvg_above_count": len(active_fvg_above),
        "active_fvg_below_count": len(active_fvg_below),
        "inside_active_fvg": len(active_fvg_containing) > 0,
        "closed_through_fvg_count": len(closed_through_fvgs),
        "range_excursion_dir": latest_excursion["direction"] if latest_excursion else None,
        "range_reclaim_dir": latest_reclaim["direction"] if latest_reclaim else None,
        "range_reclaim_age_bars": latest_reclaim["age_bars"] if latest_reclaim else None,
        "range_reclaim_retained_bars": latest_reclaim["post_response_retained_count"] if latest_reclaim else None,
        "nearest_above_price": ref_above["price"] if ref_above else None,
        "nearest_above_dist_pct": ref_above["distance_pct"] if ref_above else None,
        "nearest_above_dist_atr": ref_above["distance_atr"] if ref_above else None,
        "nearest_below_price": ref_below["price"] if ref_below else None,
        "nearest_below_dist_pct": ref_below["distance_pct"] if ref_below else None,
        "nearest_below_dist_atr": ref_below["distance_atr"] if ref_below else None,
        "displacement_body_atr": displacement.get("body_atr") if displacement.get("status") == "ok" else None,
        "displacement_qv_ratio": displacement.get("qv_vs_20bar_mean") if displacement.get("status") == "ok" else None,
        "window4_retention_ratio": displacement.get("window4_retention_ratio") if displacement.get("status") == "ok" else None,
        "shared_origin_group_count": len(shared_origins),
        "quality": "qualified" if atr_val is not None and swing_summary["count"] > 0 else "partial",
    }

    return {
        "schema": SCHEMA_VERSION,
        "symbol": symbol,
        "lane": lane,
        "market": market,
        "cutoff_ms": cutoff_ms,
        "last_close_ms": last_close_ms,
        "available_ms": _effective_available_ms(last_close_ms, input_available_ms),
        "computed_at_ms": computed_at_ms,
        "bars_evaluated": len(seg),
        "quality": flat["quality"],
        "definition_version": DEFINITION_VERSION,
        "flat": flat,
        "swings": {
            "summary": swing_summary,
            "recent": swings[-DEFAULT_MAX_EVENTS_PER_KIND:],
            "nearest_above": ref_above,
            "nearest_below": ref_below,
        },
        "breaks": {
            "latest_closed_break": latest_closed_break,
            "recent_closed_breaks": closed_breaks[-DEFAULT_MAX_EVENTS_PER_KIND:],
            "recent_wick_excursions": wick_excursions[-DEFAULT_MAX_EVENTS_PER_KIND:],
        },
        "fvgs": {
            "active_count": len(active_fvgs),
            "active_above": sorted(active_fvg_above, key=lambda g: min(abs(g["price_low"]-last_close), abs(g["price_high"]-last_close)))[:DEFAULT_MAX_ACTIVE_FVGS],
            "active_below": sorted(active_fvg_below, key=lambda g: min(abs(g["price_low"]-last_close), abs(g["price_high"]-last_close)))[:DEFAULT_MAX_ACTIVE_FVGS],
            "active_containing": sorted(active_fvg_containing, key=lambda g: min(abs(g["price_low"]-last_close), abs(g["price_high"]-last_close)))[:DEFAULT_MAX_ACTIVE_FVGS],
            "recent_closed_through": closed_through_fvgs[-DEFAULT_MAX_ACTIVE_FVGS:],
        },
        "range_reclaim": {
            "summary": range_summary,
            "events": range_events,
            "utc_session": utc_session,
        },
        "displacement": displacement,
        "shared_origin_groups": shared_origins,
        "timeline": timeline,
        "timeline_truncated": any(len(events) > DEFAULT_MAX_EVENTS_PER_KIND
                                  for events in (closed_breaks, wick_excursions, fvgs)),
        "timeline_truncated_kinds": [kind for kind, events in
                                     (("swing_break", closed_breaks), ("swing_wick_excursion", wick_excursions), ("fvg", fvgs))
                                     if len(events) > DEFAULT_MAX_EVENTS_PER_KIND],
        "sequence_scope": "retained structural events, fixed reference/observation windows; not complete historical event search",
    }


# ---------------------------------------------------------------------------
# On-demand derived views (zero heuristic detector engines)
# ---------------------------------------------------------------------------

def derive_eqh_eql(swings: list[dict[str, Any]], *, tolerance_bps: float = 15.0) -> dict[str, Any]:
    """Group comparable confirmed swings within an explicit basis-point tolerance."""
    if not _finite(tolerance_bps) or tolerance_bps <= 0:
        raise ValueError("tolerance_bps must be positive finite")
    tol_frac = float(tolerance_bps) / 10_000.0
    out: dict[str, list[dict[str, Any]]] = {"equal_highs": [], "equal_lows": []}
    for side, key in (("H", "equal_highs"), ("L", "equal_lows")):
        pts = [p for p in swings if p.get("side") == side]
        used: set[int] = set()
        for i in range(len(pts)):
            if i in used:
                continue
            p0 = float(pts[i]["price"])
            cluster = [pts[i]]
            for j in range(i + 1, len(pts)):
                if j in used:
                    continue
                pj = float(pts[j]["price"])
                if p0 > 0 and abs(pj - p0) / p0 <= tol_frac:
                    cluster.append(pts[j])
                    used.add(j)
            if len(cluster) >= 2:
                used.add(i)
                prices = [float(c["price"]) for c in cluster]
                out[key].append({
                    "count": len(cluster),
                    "price_low": min(prices),
                    "price_high": max(prices),
                    "mean_price": _round_opt(st.mean(prices), 8),
                    "spread_bps": _round_opt(10_000.0 * (max(prices) - min(prices)) / min(prices), 2) if min(prices) > 0 else None,
                    "event_ids": [c["event_id"] for c in cluster],
                    "latest_confirmed_ms": max(int(c["confirmed_ms"]) for c in cluster),
                })
    return {"status": "ok", "tolerance_bps": float(tolerance_bps), **out}


def derive_ifvg_context(fvg_block: dict[str, Any]) -> dict[str, Any]:
    """Derive inverse-FVG role-flip context strictly from closed-through FVGs."""
    ct = list(fvg_block.get("recent_closed_through") or [])
    items = [
        {
            "event_id": g["event_id"],
            "origin_event_id": g["origin_event_id"],
            "original_direction": g["direction"],
            "inverse_side": "down" if g["direction"] == "up" else "up",
            "price_low": g["price_low"],
            "price_high": g["price_high"],
            "closed_through_ms": g["closed_through_ms"],
            "post_close_through_retained_bars": g.get("post_close_through_retained_bars", 0),
        }
        for g in ct
    ]
    return {"status": "ok", "count": len(items), "candidates": items}


def derive_ob_origin_geometry(
    rows: list[dict[str, Any]],
    *,
    origin_bar_close_ms: int,
    cutoff_ms: int,
    lookback_bars: int = 3,
) -> dict[str, Any]:
    """Return exact preceding candle OHLC slice before a selected impulse/origin bar.

    Exposes neutral candle geometry only — makes zero claims about institutional orders.
    """
    seg = core.closed_bars(rows, cutoff_ms)
    idx = next((i for i, b in enumerate(seg) if int(b["ct"]) == int(origin_bar_close_ms)), None)
    if idx is None:
        return {"status": "unavailable", "reason": "origin_bar_not_found_before_cutoff"}
    start = max(0, idx - max(1, min(int(lookback_bars), 10)))
    preceding = [
        {
            "open_ms": int(b["t"]),
            "close_ms": int(b["ct"]),
            "o": float(b["o"]),
            "h": float(b["h"]),
            "l": float(b["l"]),
            "c": float(b["c"]),
            "qv": float(b.get("qv") or 0.0),
            "bar_direction": "up" if float(b["c"]) >= float(b["o"]) else "down",
        }
        for b in seg[start:idx]
    ]
    return {
        "status": "ok",
        "origin_bar_close_ms": int(origin_bar_close_ms),
        "preceding_candles": preceding,
        "disclosure": "Neutral preceding OHLC candle slice; not evidence of institutional order placement.",
    }


def derive_breaker_context(breaks_block: dict[str, Any]) -> dict[str, Any]:
    """Derive broken swing reference role-flip geometry from closed swing breaks."""
    recent = list(breaks_block.get("recent_closed_breaks") or [])
    items = [
        {
            "break_event_id": b["event_id"],
            "origin_event_id": b["origin_event_id"],
            "broken_reference_id": b["reference_event_id"],
            "broken_reference_kind": b["reference_kind"],
            "level": b["reference_price"],
            "break_direction": b["direction"],
            "relation_to_prior_break": b["relation_to_prior_break"],
            "retained_beyond_level": b["retained_beyond_level"],
            "age_bars": b["age_bars"],
        }
        for b in recent
    ]
    return {"status": "ok", "count": len(items), "references": items}


def derive_dealing_range_position(price: float, anchor_low: float, anchor_high: float) -> dict[str, Any]:
    """Compute neutral relative position (0=low, 0.5=equilibrium, 1=high) within an explicit anchor pair."""
    if not (_finite(price) and _finite(anchor_low) and _finite(anchor_high)) or anchor_high <= anchor_low:
        return {"status": "unavailable", "reason": "invalid_anchor_pair"}
    pos = (float(price) - float(anchor_low)) / (float(anchor_high) - float(anchor_low))
    if pos > 0.5:
        zone = "upper_half"
    elif pos < 0.5:
        zone = "lower_half"
    else:
        zone = "equilibrium"
    return {
        "status": "ok",
        "price": float(price),
        "anchor_low": float(anchor_low),
        "anchor_high": float(anchor_high),
        "equilibrium": _round_opt(0.5 * (float(anchor_low) + float(anchor_high)), 8),
        "relative_position": _round_opt(pos, 4),
        "zone": zone,
    }


# ---------------------------------------------------------------------------
# Universe Index Builder & Structural Breadth (C01 -> C02 -> C03 -> C04)
# ---------------------------------------------------------------------------

def build_structural_index(
    bars_by_symbol_lane: dict[str, dict[str, list[dict[str, Any]]]],
    *,
    cutoff_ms: int,
    lanes: tuple[str, ...] = ("4h", "1h", "15m"),
    market: str = "futures",
    source_sha256: str | None = None,
    input_available_ms: int | None = None,
    availability_by_symbol_lane: dict[tuple[str, str], int | None] | None = None,
    swing_k: int = DEFAULT_SWING_K,
    top_symbols: set[str] | None = None,
) -> dict[str, Any]:
    """Build a complete, snapshot-bound structural index across all authorized symbols and lanes."""
    t0 = time.monotonic()
    symbols = sorted(bars_by_symbol_lane.keys())
    entries: dict[str, dict[str, dict[str, Any]]] = {}

    for sym in symbols:
        lane_map = bars_by_symbol_lane.get(sym) or {}
        sym_out: dict[str, dict[str, Any]] = {}
        for lane in lanes:
            rows = lane_map.get(lane) or []
            lane_available = (availability_by_symbol_lane.get((sym, lane))
                              if availability_by_symbol_lane is not None else input_available_ms)
            sym_out[lane] = compute_symbol_lane_structure(
                rows,
                symbol=sym,
                lane=lane,
                cutoff_ms=cutoff_ms,
                market=market,
                input_available_ms=lane_available,
                swing_k=swing_k,
            )
            if availability_by_symbol_lane is not None and lane_available is None:
                # Archived data can describe historical geometry but cannot establish availability.
                def clear_availability(obj):
                    if isinstance(obj, dict):
                        for k, v in obj.items():
                            if k == 'available_ms' or k == 'reference_available_ms':
                                obj[k] = None
                            else:
                                clear_availability(v)
                    elif isinstance(obj, list):
                        for v in obj: clear_availability(v)
                clear_availability(sym_out[lane])
                sym_out[lane]['availability_status'] = 'unknown'
            else:
                sym_out[lane]['availability_status'] = 'recorded' if lane_available is not None else 'synthetic_or_unspecified'
        entries[sym] = sym_out

    if availability_by_symbol_lane is not None:
        known = [v for v in availability_by_symbol_lane.values() if type(v) is int]
        input_available_ms = max(known, default=None)
    breadth = summarize_structural_breadth(entries, lanes=lanes, top_symbols=top_symbols)
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    cache_identity = _stable_hash({
        "source_sha256": source_sha256,
        "cutoff_ms": cutoff_ms,
        "input_available_ms": input_available_ms,
        "lanes": list(lanes),
        "symbols": symbols,
        "market": market,
        "swing_k": swing_k,
        "definition_version": DEFINITION_VERSION,
        "symbol_count": len(symbols),
        "availability_by_lane": sorted((sym, ln, stamp) for (sym, ln), stamp in availability_by_symbol_lane.items()) if availability_by_symbol_lane is not None else None,
    })

    return {
        "schema": INDEX_SCHEMA_VERSION,
        "definition_version": DEFINITION_VERSION,
        "market": market,
        "cutoff_ms": cutoff_ms,
        "available_ms": (_effective_available_ms(cutoff_ms, input_available_ms)
                         if input_available_ms is not None else None),
        "availability_complete": (availability_by_symbol_lane is not None and
                                  all(type(availability_by_symbol_lane.get((sym, ln))) is int
                                      for sym in symbols for ln in lanes if bars_by_symbol_lane[sym].get(ln))),
        "computed_at_ms": _now_ms(),
        "compute_elapsed_ms": elapsed_ms,
        "source_sha256": source_sha256,
        "cache_identity": cache_identity,
        "lanes": list(lanes),
        "symbol_count": len(symbols),
        "breadth": breadth,
        "symbols": entries,
    }


def summarize_structural_breadth(
    entries: dict[str, dict[str, dict[str, Any]]],
    *,
    lanes: tuple[str, ...] | list[str] = ("4h", "1h", "15m"),
    top_symbols: set[str] | None = None,
) -> dict[str, Any]:
    """Neutral universe-wide structural breadth with explicit evaluated/unknown denominators."""
    def _cohort_summary(sym_subset: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        total = len(sym_subset)
        for lane in lanes:
            evaluated = 0
            unknown = 0
            fresh_break_up = 0
            fresh_break_down = 0
            reclaim_up = 0
            reclaim_down = 0
            inside_fvg = 0
            hh_hl = 0
            lh_ll = 0
            for sym in sym_subset:
                rec = (entries.get(sym) or {}).get(lane) or {}
                if rec.get("quality") == "unavailable" or "flat" not in rec:
                    unknown += 1
                    continue
                evaluated += 1
                fl = rec["flat"]
                b_age = fl.get("latest_break_age_bars")
                if b_age is not None and b_age <= 6:
                    if fl.get("latest_break_dir") == "up":
                        fresh_break_up += 1
                    elif fl.get("latest_break_dir") == "down":
                        fresh_break_down += 1
                r_age = fl.get("range_reclaim_age_bars")
                if r_age is not None and r_age <= 6:
                    if fl.get("range_reclaim_dir") == "up":
                        reclaim_up += 1
                    elif fl.get("range_reclaim_dir") == "down":
                        reclaim_down += 1
                if fl.get("inside_active_fvg"):
                    inside_fvg += 1
                prog = fl.get("swing_progression")
                if prog == "higher_highs_higher_lows":
                    hh_hl += 1
                elif prog == "lower_highs_lower_lows":
                    lh_ll += 1
            out[lane] = {
                "total": total,
                "evaluated": evaluated,
                "unknown": unknown,
                "fresh_break_up_le6": fresh_break_up,
                "fresh_break_down_le6": fresh_break_down,
                "range_reclaim_up_le6": reclaim_up,
                "range_reclaim_down_le6": reclaim_down,
                "inside_active_fvg": inside_fvg,
                "hh_hl_progression": hh_hl,
                "lh_ll_progression": lh_ll,
            }
        return out

    all_syms = sorted(entries.keys())
    res: dict[str, Any] = {"all_eligible": _cohort_summary(all_syms)}
    if top_symbols:
        top_list = [s for s in all_syms if s in top_symbols]
        rest_list = [s for s in all_syms if s not in top_symbols]
        res["top_turnover"] = _cohort_summary(top_list)
        res["remaining_universe"] = _cohort_summary(rest_list)
    return res


def compact_symbol_structural_packet(
    index_obj: dict[str, Any],
    symbol: str,
    *,
    lanes: tuple[str, ...] | list[str] = ("4h", "1h", "15m"),
) -> dict[str, Any]:
    """Build a compact, neutral structural card for automatic C03/C04 candidate delivery."""
    sym_data = (index_obj.get("symbols") or {}).get(symbol)
    if not sym_data:
        return {
            "symbol": symbol,
            "quality": "unavailable",
            "reason": "symbol_not_in_structural_index",
        }
    by_lane: dict[str, Any] = {}
    for lane in lanes:
        rec = sym_data.get(lane)
        if not rec or rec.get("quality") == "unavailable":
            by_lane[lane] = {"quality": "unavailable", "reason": (rec or {}).get("reason", "missing_lane")}
            continue
        fl = rec["flat"]
        by_lane[lane] = {
            "quality": rec["quality"],
            "close": fl["close"],
            "close_ms": fl["close_ms"],
            "atr_pct": fl["atr_pct"],
            "closed_24h_quote_turnover": fl.get("closed_24h_quote_turnover"),
            "swing_progression": fl["swing_progression"],
            "latest_break": (rec.get("breaks") or {}).get("latest_closed_break"),
            "available_ms": rec.get("available_ms"),
            "availability_status": rec.get("availability_status", "unknown"),
            "nearby_fvg_geometry": {
                key: sorted((rec.get("fvgs") or {}).get(key, []),
                            key=lambda g: min(abs(g["price_low"]-fl["close"]), abs(g["price_high"]-fl["close"])))[:2]
                for key in ("active_above", "active_below", "active_containing")
            },
            "active_fvg_counts": {
                "above": fl["active_fvg_above_count"],
                "below": fl["active_fvg_below_count"],
                "containing": int(bool(fl["inside_active_fvg"])),
                "closed_through": fl["closed_through_fvg_count"],
            },
            "range_reclaim": {
                "excursion_dir": fl["range_excursion_dir"],
                "reclaim_dir": fl["range_reclaim_dir"],
                "reclaim_age_bars": fl["range_reclaim_age_bars"],
                "retained_bars": fl["range_reclaim_retained_bars"],
            },
            "nearest_references": {
                "above": (rec.get("swings") or {}).get("nearest_above"),
                "below": (rec.get("swings") or {}).get("nearest_below"),
            },
            "displacement": {
                "body_atr": fl["displacement_body_atr"],
                "qv_ratio": fl["displacement_qv_ratio"],
                "window4_retention_ratio": fl["window4_retention_ratio"],
            },
            "shared_origin_groups": rec.get("shared_origin_groups") or {},
        }
    return {
        "schema": SCHEMA_VERSION,
        "symbol": symbol,
        "cutoff_ms": index_obj.get("cutoff_ms"),
        "available_ms": index_obj.get("available_ms"),
        "definition_version": index_obj.get("definition_version", DEFINITION_VERSION),
        "lanes": by_lane,
    }


# ---------------------------------------------------------------------------
# WP2: Three-Valued Structured Query Engine (query_market_structure)
# ---------------------------------------------------------------------------

_VALID_OPS = frozenset(("eq", "ne", "gt", "gte", "lt", "lte", "in", "is_null", "not_null"))


def _eval_predicate_3val(val: Any, op: str, target: Any) -> bool | None:
    """Strict three-valued evaluation: True (Match), False (Non-match), None (Unknown)."""
    if op == "is_null":
        return val is None
    if op == "not_null":
        return val is not None
    if val is None:
        return None  # Missing evidence is UNKNOWN, never False
    if op == "eq":
        return val == target
    if op == "ne":
        return val != target
    if op == "in":
        if not isinstance(target, (list, tuple, set)):
            raise ValueError("in operator requires a list")
        return val in target
    if not (_finite(val) and _finite(target)):
        return None
    if op == "gt":
        return float(val) > float(target)
    if op == "gte":
        return float(val) >= float(target)
    if op == "lt":
        return float(val) < float(target)
    if op == "lte":
        return float(val) <= float(target)
    raise ValueError(f"unsupported filter op: {op}")


def _combine_and_3val(results: list[bool | None]) -> bool | None:
    """Kleene 3-valued AND: False dominates, else None if any None, else True."""
    if any(r is False for r in results):
        return False
    if any(r is None for r in results):
        return None
    return True


def _match_event_sequence(
    timeline: list[dict[str, Any]],
    *,
    events_spec: list[dict[str, Any]],
    same_reference: bool = False,
    max_span_bars: int | None = None,
    lane_ms: int | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Match an ordered sequence of structural events on a single symbol-lane timeline."""
    if not events_spec:
        return True, []
    if not timeline:
        return False, []

    def _matches_step(ev: dict[str, Any], spec: dict[str, Any]) -> bool:
        for k, v in spec.items():
            if ev.get(k) != v:
                return False
        return True

    # Find latest matching ordered subsequence
    first_spec = events_spec[0]
    best_match: list[dict[str, Any]] | None = None

    for start_idx, ev0 in enumerate(timeline):
        if not _matches_step(ev0, first_spec):
            continue
        chain = [ev0]
        ref_id = ev0.get("reference_id") or ev0.get("reference_event_id")
        cur_idx = start_idx
        ok = True
        for step_spec in events_spec[1:]:
            found = None
            for nxt_idx in range(cur_idx + 1, len(timeline)):
                ev_n = timeline[nxt_idx]
                if (int(ev_n["confirmed_ms"]) <= int(chain[-1]["confirmed_ms"])
                        and not (int(ev_n["confirmed_ms"]) == int(chain[-1]["confirmed_ms"])
                                 and ev_n.get("same_bar_reclaim") is True
                                 and step_spec.get("same_bar_reclaim") is True
                                 and chain[-1].get("kind") == "range_excursion")):
                    continue
                if not _matches_step(ev_n, step_spec):
                    continue
                if same_reference:
                    n_ref = ev_n.get("reference_id") or ev_n.get("reference_event_id")
                    if not ref_id or n_ref != ref_id:
                        continue
                found = (nxt_idx, ev_n)
                break
            if found is None:
                ok = False
                break
            cur_idx, ev_n = found
            chain.append(ev_n)
        if not ok:
            continue
        if max_span_bars is not None and lane_ms and lane_ms > 0:
            span_ms = int(chain[-1]["confirmed_ms"]) - int(chain[0]["confirmed_ms"])
            if span_ms > int(max_span_bars) * lane_ms:
                continue
        best_match = chain

    return (best_match is not None), (best_match or [])


def query_market_structure(
    index_obj: dict[str, Any],
    *,
    lanes: list[str] | None = None,
    symbols: list[str] | None = None,
    filters: list[dict[str, Any]] | None = None,
    sequence: dict[str, Any] | None = None,
    enrichment_by_symbol: dict[str, dict[str, Any]] | None = None,
    return_fields: list[str] | None = None,
    sort: list[dict[str, Any]] | None = None,
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    """Bounded, read-only, three-valued structured query across a snapshot-bound structural index.

    - Supports cross-lane field references like '1h.latest_break_dir' or '4h.swing_progression',
      as well as bare field names when a single lane is queried.
    - Supports ordered event sequences via sequence={'lane': '1h', 'events': [...], 'same_reference': True, 'max_span_bars': 6}.
    - Returns explicit denominators: total == evaluated + unknown, evaluated == matched + non_matched.
    """
    if not isinstance(index_obj, dict) or index_obj.get("schema") != INDEX_SCHEMA_VERSION:
        raise ValueError("invalid structural index object")
    if limit < 1 or limit > MAX_QUERY_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_QUERY_LIMIT}")
    if offset < 0:
        raise ValueError("offset must be >= 0")

    avail_lanes = list(index_obj.get("lanes") or ("4h", "1h", "15m"))
    req_lanes = list(lanes) if lanes else avail_lanes
    for ln in req_lanes:
        if ln not in avail_lanes:
            raise ValueError(f"unsupported lane {ln!r}; available={avail_lanes}")

    all_symbols = sorted((index_obj.get("symbols") or {}).keys())
    if symbols is not None:
        allowed = set(all_symbols)
        bad_syms = [s for s in symbols if s not in allowed]
        if bad_syms:
            raise ValueError(f"unauthorized or unknown symbols: {bad_syms[:5]}")
        scope_symbols = list(dict.fromkeys(symbols))
    else:
        scope_symbols = all_symbols[:MAX_QUERY_SCAN_SYMBOLS]

    norm_filters = list(filters or [])
    for flt in norm_filters:
        if not isinstance(flt, dict) or "field" not in flt or "op" not in flt:
            raise ValueError("each filter must be an object with 'field' and 'op'")
        if flt["op"] not in _VALID_OPS:
            raise ValueError(f"invalid filter op: {flt['op']!r}")

    seq_lane = None
    seq_events = None
    seq_same_ref = False
    seq_max_span = None
    if sequence is not None:
        if not isinstance(sequence, dict) or "lane" not in sequence or "events" not in sequence:
            raise ValueError("sequence requires 'lane' and 'events'")
        seq_lane = str(sequence["lane"])
        if seq_lane not in avail_lanes:
            raise ValueError(f"sequence lane {seq_lane!r} not in available lanes {avail_lanes}")
        seq_events = list(sequence["events"])
        if not seq_events or len(seq_events) > 5:
            raise ValueError("sequence events must have 1 to 5 steps")
        if any(not isinstance(step, dict) or step.get("kind") not in
               ("range_excursion", "reference_reclaim", "swing_break", "swing_wick_excursion", "fvg")
               for step in seq_events):
            raise ValueError("sequence step requires a supported event kind")
        seq_same_ref = bool(sequence.get("same_reference", False))
        seq_max_span = sequence.get("max_span_bars")
        if seq_max_span is not None and (type(seq_max_span) is not int or seq_max_span < 0):
            raise ValueError("max_span_bars must be a nonnegative integer")

    matched_rows: list[dict[str, Any]] = []
    non_matched_count = 0
    unknown_count = 0
    unknown_reasons: dict[str, int] = {}

    default_lane = req_lanes[0]

    for sym in scope_symbols:
        sym_lanes = (index_obj.get("symbols") or {}).get(sym) or {}
        # Build flat cross-lane namespace for this symbol
        row_ns: dict[str, Any] = {"symbol": sym}
        any_lane_unavailable = False
        for ln in req_lanes:
            rec = sym_lanes.get(ln)
            if not rec or rec.get("quality") == "unavailable" or "flat" not in rec:
                any_lane_unavailable = True
                row_ns[f"{ln}.quality"] = "unavailable"
                continue
            for k, v in rec["flat"].items():
                row_ns[f"{ln}.{k}"] = v
                if len(req_lanes) == 1:
                    row_ns[k] = v
            row_ns[f"{ln}.quality"] = rec["quality"]

        if enrichment_by_symbol and sym in enrichment_by_symbol:
            for k, v in enrichment_by_symbol[sym].items():
                row_ns[k] = v

        # Evaluate predicates with strict 3-valued logic
        pred_vals: list[bool | None] = []
        for flt in norm_filters:
            fld = str(flt["field"])
            if fld in row_ns:
                val = row_ns[fld]
            elif len(req_lanes) == 1 and f"{default_lane}.{fld}" in row_ns:
                val = row_ns[f"{default_lane}.{fld}"]
            else:
                pred_vals.append(None)
                continue
            pred_vals.append(_eval_predicate_3val(val, flt["op"], flt.get("value")))

        # Evaluate ordered event sequence if requested
        seq_chain: list[dict[str, Any]] = []
        if seq_lane is not None:
            srec = sym_lanes.get(seq_lane)
            if not srec or srec.get("quality") == "unavailable":
                pred_vals.append(None)
            else:
                ok, seq_chain = _match_event_sequence(
                    srec.get("timeline") or [],
                    events_spec=seq_events or [],
                    same_reference=seq_same_ref,
                    max_span_bars=seq_max_span,
                    lane_ms=LANE_MS.get(seq_lane),
                )
                kinds = {step.get("kind") for step in seq_events}
                truncated = set(srec.get("timeline_truncated_kinds", ()))
                range_kinds = {"range_excursion", "reference_reclaim"}
                if kinds <= range_kinds:
                    complete = (srec.get("range_reclaim", {}).get("summary", {}).get("status") == "ok")
                else:
                    complete = (srec.get("quality") in ("complete", "qualified", "evaluated")
                                and None not in kinds and not kinds.intersection(truncated)
                                and (not kinds.intersection(range_kinds)
                                     or srec.get("range_reclaim", {}).get("summary", {}).get("status") == "ok"))
                pred_vals.append(ok if ok or complete else None)
                if ok and seq_chain:
                    row_ns["sequence_last_event_age_bars"] = seq_chain[-1].get("age_bars")
                    row_ns["sequence_last_event_ms"] = seq_chain[-1].get("confirmed_ms")
                    row_ns["sequence_origin_event_id"] = seq_chain[-1].get("origin_event_id")
                    row_ns["sequence_event_ids"] = [e["event_id"] for e in seq_chain]

        if not pred_vals:
            verdict: bool | None = None if any_lane_unavailable else True
        else:
            verdict = _combine_and_3val(pred_vals)

        if verdict is True:
            matched_rows.append(row_ns)
        elif verdict is False:
            non_matched_count += 1
        else:
            unknown_count += 1
            reason = "lane_unavailable" if any_lane_unavailable else "missing_predicate_field"
            unknown_reasons[reason] = unknown_reasons.get(reason, 0) + 1

    # Deterministic sorting (None values always sort last)
    if sort:
        for spec in reversed(sort):
            fld = str(spec["field"])
            desc = str(spec.get("direction", "asc")).lower() == "desc"

            present = [r for r in matched_rows if r.get(fld) is not None]
            missing = [r for r in matched_rows if r.get(fld) is None]
            present.sort(key=lambda r: (0, float(r[fld])) if _finite(r[fld])
                         else (1, str(r[fld])), reverse=desc)
            matched_rows = present + missing
    else:
        matched_rows.sort(key=lambda r: r["symbol"])

    total_matched = len(matched_rows)
    page = matched_rows[offset: offset + limit]

    if return_fields:
        projected = []
        for r in page:
            item = {"symbol": r["symbol"]}
            for f in return_fields:
                if f in r:
                    item[f] = r[f]
                elif f"{default_lane}.{f}" in r:
                    item[f] = r[f"{default_lane}.{f}"]
                else:
                    item[f] = None
            projected.append(item)
    else:
        # Compact default projection
        default_keys = [
            "symbol",
            f"{default_lane}.close",
            f"{default_lane}.atr_pct",
            f"{default_lane}.swing_progression",
            f"{default_lane}.latest_break_dir",
            f"{default_lane}.latest_break_age_bars",
            f"{default_lane}.active_fvg_count",
            f"{default_lane}.range_reclaim_dir",
            f"{default_lane}.range_reclaim_age_bars",
            f"{default_lane}.nearest_above_dist_atr",
            f"{default_lane}.nearest_below_dist_atr",
            f"{default_lane}.quality",
            "sequence_last_event_age_bars",
            "sequence_origin_event_id",
        ]
        projected = [
            {k: r[k] for k in default_keys if k in r}
            for r in page
        ]

    evaluated_count = total_matched + non_matched_count
    return {
        "schema": QUERY_SCHEMA_VERSION,
        "status": "ok",
        "cutoff_ms": index_obj.get("cutoff_ms"),
        "available_ms": index_obj.get("available_ms"),
        "definition_version": index_obj.get("definition_version", DEFINITION_VERSION),
        "lanes": req_lanes,
        "denominators": {
            "total": len(scope_symbols),
            "evaluated": evaluated_count,
            "matched": total_matched,
            "non_matched": non_matched_count,
            "unknown": unknown_count,
            "unknown_reasons": unknown_reasons,
        },
        "pagination": {
            "offset": offset,
            "limit": limit,
            "returned": len(projected),
            "total_matched": total_matched,
            "has_more": (offset + len(projected)) < total_matched,
        },
        "rows": projected,
    }


# ---------------------------------------------------------------------------
# Deterministic Temporal Feasibility & Descriptive Maturity (C03 / C04)
# ---------------------------------------------------------------------------

def evaluate_temporal_feasibility(
    *,
    decision_ms: int,
    expiry_ms: int | None,
    pending_closed_bars: int | None,
    lane: str | None,
    already_completed_stages: int = 0,
    total_required_stages: int | None = None,
) -> dict[str, Any]:
    """Deterministic temporal feasibility check for authored C04 scenarios.

    Rejects ONLY mathematically impossible sequences where the earliest possible completion
    timestamp (aligned to actual UTC lane boundaries) exceeds the authored expiry_ms.
    Never rejects commercially uncertain or distant-but-viable setups.
    """
    if expiry_ms is None or pending_closed_bars is None or lane is None:
        return {
            "status": "not_applicable",
            "feasible": None,
            "reason": "expiry_or_sequence_not_authored",
            "earliest_completion_ms": None,
        }
    lane_ms = LANE_MS.get(str(lane))
    if not lane_ms:
        return {
            "status": "unknown",
            "feasible": None,
            "reason": f"unknown_lane:{lane}",
            "earliest_completion_ms": None,
        }
    rem_bars = max(0, int(pending_closed_bars))
    if total_required_stages is not None:
        rem_stages = max(0, int(total_required_stages) - max(0, int(already_completed_stages)))
        rem_bars = max(rem_bars, rem_stages)

    if rem_bars == 0:
        earliest_ms = int(decision_ms)
    else:
        # Next strict UTC closed-bar boundary after decision_ms
        next_close_ms = (((int(decision_ms) + 1) // lane_ms) + 1) * lane_ms - 1
        earliest_ms = next_close_ms + (rem_bars - 1) * lane_ms

    feasible = earliest_ms < int(expiry_ms)
    margin_ms = int(expiry_ms) - earliest_ms
    return {
        "status": "ok",
        "feasible": feasible,
        "decision_ms": int(decision_ms),
        "expiry_ms": int(expiry_ms),
        "lane": str(lane),
        "pending_closed_bars": rem_bars,
        "earliest_completion_ms": earliest_ms,
        "margin_ms": margin_ms,
        "reason": "feasible" if feasible else "mathematically_impossible_before_expiry",
    }
