"""Component 01 reusable computational core — V1.2.1 (stdlib only, offline by default).

The core computes; the Researcher reasons. Question choice, analytical lenses,
windows, cohorts, escalation and all professional judgement remain with the
Researcher. No fixed cohort sizes, windows, refresh intervals, regime classifiers
or strategy rules are imposed.

Core semantics:
- A "return over n" spans n intervals between endpoint closes:
  closes[-1-offset] vs closes[-1-offset-n]. Interval counts vs bar counts are
  explicitly named (`intervals` vs `bars`).
- `*_pct` is a percentage change; differences of percentages are `*_pp`.
- Open interest: `quantity_pct` (and backward-compatible alias `contracts_pct`)
  holds venue-reported base-asset quantity (`sumOpenInterest` on Binance USD-M),
  always separate from `usd_pct` (`sumOpenInterestValue`).
- Missing is not zero: insufficient data returns
  {"status": "insufficient", "have": h, "need": m}; undefined ratios return None.
  Exact 0.0 return classifies as "flat", distinct from missing.
- Cutoffs are explicit (`cutoff_ms`, epoch ms). Closed bars satisfy
  `close_time <= cutoff_ms`. Forming bars are excluded from closed persistence.
- Taker-buy share: base-volume (`taker_buy_base_pct`, legacy `taker_buy_share_pct`)
  and quote-volume (`taker_buy_quote_pct`) are both exposed when `tq` is present.
"""
import copy
import csv
import inspect
import json
import math
import os
from pathlib import Path
import uuid
import statistics as st
import threading
import time
from collections import Counter
from datetime import datetime, timezone

CORE_VERSION = "1.2.1"
IV_MS = {"15m": 15 * 60 * 1000, "1h": 3600 * 1000, "4h": 4 * 3600 * 1000, "1d": 24 * 3600 * 1000}
BASIS_LOOKBACK_ENUM = (300, 500, 1000, 1500)
BASIS_UNIVERSE_ENUM = (20, 50, 100, 200)
TRANSIENT_WINERRORS = frozenset({5, 32, 33})


def atomic_replace_with_retry(src, dst, *, max_attempts=6, base_delay_s=0.05, max_delay_s=1.0, sleep=time.sleep):
    """Atomically replace `dst` with `src`, retrying only transient Windows lock errors.

    Retries on PermissionError or OSError with winerror in {5, 32, 33} (ACCESS_DENIED,
    SHARING_VIOLATION, LOCK_VIOLATION) using bounded exponential backoff. Never copies
    over or truncates `dst`, and re-raises the final error if contention persists.
    """
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError("max_attempts must be integer >= 1")
    src_p = Path(src)
    dst_p = Path(dst)
    last_exc = None
    for attempt in range(max_attempts):
        try:
            os.replace(src_p, dst_p)
            return
        except OSError as exc:
            winerr = getattr(exc, "winerror", None)
            is_transient = isinstance(exc, PermissionError) or winerr in TRANSIENT_WINERRORS
            if not is_transient:
                raise
            last_exc = exc
            if attempt + 1 < max_attempts:
                delay = min(max_delay_s, float(base_delay_s) * (2 ** attempt))
                if delay > 0:
                    sleep(delay)
    if last_exc is not None:
        raise last_exc


# ---------------------------------------------------------------- utilities
def ms_iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def ms_iso_full(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "Z"


def pct_change(a, b):
    """Percent change a vs b. None if either is nonfinite/None or b == 0."""
    if not _finite(a) or not _finite(b) or b == 0:
        return None
    value = ((a - b) / b) * 100.0
    return value if _finite(value) else None


def sign_class(x):
    """'advancing' / 'declining' / 'flat' (exact 0.0) / None if nonfinite."""
    if not _finite(x):
        return None
    return "advancing" if x > 0 else "declining" if x < 0 else "flat"


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _integer(x, name, minimum=1):
    if type(x) is not int or x < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return x


def _invalid(reason, **details):
    return {"status": "invalid", "reason": reason, **details}


def _insufficient(have, need, **details):
    return {"status": "insufficient", "have": have, "need": need, **details}


def _step(row):
    return _integer(row["ct"] - row["t"] + 1, "bar duration")


def _row_error(row):
    try:
        t, ct = row["t"], row["ct"]
        if type(t) is not int or type(ct) is not int or t < 0 or ct < t:
            return "invalid_timestamp"
        for key in ("o", "h", "l", "c", "v", "qv", "tb"):
            if not _finite(row[key]):
                return "invalid_numeric_" + key
        if any(row[k] <= 0 for k in ("o", "h", "l", "c")):
            return "nonpositive_price"
        if row["l"] > min(row["o"], row["c"]) or row["h"] < max(row["o"], row["c"]):
            return "invalid_ohlc"
        if min(row["v"], row["qv"], row["tb"]) < 0 or row["tb"] > row["v"] + 1e-9:
            return "invalid_volume"
        if row.get("tq") is not None and (
            not _finite(row["tq"]) or row["tq"] < 0 or row["tq"] > row["qv"] + 1e-8
        ):
            return "invalid_taker_quote_volume"
        if row.get("tc") is not None and (
            type(row["tc"]) is not int or row["tc"] < 0
        ):
            return "invalid_trade_count"
    except (KeyError, TypeError, ValueError, OverflowError):
        return "malformed_row"
    return None


def _window_error(rows, expected_step=None):
    """Validate the consumed contiguous window; never interpolate gaps."""
    prev = None
    step = expected_step
    for r in rows:
        err = _row_error(r)
        if err:
            return err
        duration = _step(r)
        if step is None:
            step = duration
        if duration != step:
            return "mixed_bar_durations"
        if r["t"] % step:
            return "off_grid_timestamp"
        if prev is not None and r["t"] - prev != step:
            return "missing_duplicate_or_unordered_bars"
        prev = r["t"]
    return None


def _prepare(rows, need, offset, cutoff_ms):
    """Return closed rows plus structured failure, validating only consumed span."""
    _integer(need, "window")
    _integer(offset, "offset", 0)
    if cutoff_ms is not None:
        _integer(cutoff_ms, "cutoff_ms", 0)
    try:
        rows = closed_bars(rows, cutoff_ms)
    except (KeyError, TypeError, ValueError):
        return [], _invalid("malformed_timestamp")
    if len(rows) < need + offset:
        return rows, _insufficient(len(rows), need + offset)
    end = len(rows) - offset
    err = _window_error(rows[end - need:])
    return rows, _invalid(err) if err else None


def _quantile(sorted_vals, p, method="nearest_rank"):
    """Compute quantile p in [0, 1] on a non-empty sorted list."""
    n = len(sorted_vals)
    if method == "linear":
        idx = p * (n - 1)
        lo = int(idx)
        hi = min(lo + 1, n - 1)
        frac = idx - lo
        return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac
    if method == "nearest_rank":
        return sorted_vals[min(n - 1, max(0, int(round(p * (n - 1)))))]
    raise ValueError(f"unknown quantile method {method!r}")


def quantiles(values, method="linear"):
    """Summary quantiles (min, p10, p25, p50, p75, p90, max, n) over finite values."""
    vals = sorted(v for v in values if _finite(v))
    if not vals:
        return None
    return {
        "method": method,
        "n": len(vals),
        "min": vals[0],
        "p10": _quantile(vals, 0.10, method),
        "p25": _quantile(vals, 0.25, method),
        "p50": _quantile(vals, 0.50, method),
        "p75": _quantile(vals, 0.75, method),
        "p90": _quantile(vals, 0.90, method),
        "max": vals[-1],
    }


def _taker_shares(seg):
    """Return base-volume and quote-volume taker-buy shares (None if undefined)."""
    vol = sum(r["v"] for r in seg)
    qv = sum(r["qv"] for r in seg)
    base_pct = round(sum(r["tb"] for r in seg) / vol * 100.0, 4) if vol > 0 else None
    if qv > 0 and all(r.get("tq") is not None for r in seg):
        quote_pct = round(sum(r["tq"] for r in seg) / qv * 100.0, 4)
    else:
        quote_pct = None
    return base_pct, quote_pct


# ---------------------------------------------------------------- loading & persistence
KLINE_CSV_HEADER = [
    "open_time_ms", "open", "high", "low", "close", "volume",
    "close_time_ms", "quote_volume", "taker_base_volume", "taker_quote_volume",
    "trade_count",
]


def load_klines_csv(path):
    """Load retained klines CSV. Raises FileNotFoundError if absent."""
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            tq_raw = r.get("taker_quote_volume")
            tc_raw = r.get("trade_count")
            rows.append({
                "t": int(r["open_time_ms"]),
                "o": float(r["open"]),
                "h": float(r["high"]),
                "l": float(r["low"]),
                "c": float(r["close"]),
                "v": float(r["volume"]),
                "ct": int(r["close_time_ms"]),
                "qv": float(r["quote_volume"]),
                "tb": float(r["taker_base_volume"]),
                "tq": float(tq_raw) if tq_raw not in (None, "") else None,
                "tc": int(tc_raw) if tc_raw not in (None, "") else None,
            })
    return rows


def save_klines_csv(path, rows, cutoff_ms=None):
    """Write kline rows to CSV. When cutoff_ms is supplied, writes CLOSED bars only."""
    to_write = closed_bars(rows, cutoff_ms) if cutoff_ms is not None else list(rows)
    forming_excluded = len(rows) - len(to_write)
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.with_name(f".{uuid.uuid4().hex[:12]}.tmp")
    try:
        with open(tmp_path, "x", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(KLINE_CSV_HEADER)
            for r in to_write:
                w.writerow([
                    r["t"], r["o"], r["h"], r["l"], r["c"], r["v"],
                    r["ct"], r["qv"], r["tb"], "" if r.get("tq") is None else r["tq"],
                    "" if r.get("tc") is None else r["tc"],
                ])
            f.flush()
            os.fsync(f.fileno())
        atomic_replace_with_retry(tmp_path, dst)
    finally:
        tmp_path.unlink(missing_ok=True)
    return {"written": len(to_write), "forming_excluded": forming_excluded}


def parse_api_klines(raw):
    """Map Binance kline arrays onto row dicts, retaining trade_count (index 8) when present."""
    return [{
        "t": int(r[0]), "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
        "c": float(r[4]), "v": float(r[5]), "ct": int(r[6]), "qv": float(r[7]),
        "tc": int(r[8]) if len(r) > 8 and r[8] is not None and r[8] != "" else None,
        "tb": float(r[9]), "tq": float(r[10]),
    } for r in raw]


def sort_dedupe(rows, key="t"):
    """Sort by key; on duplicates keep the LAST occurrence. Returns (rows, report)."""
    was_unordered = any(rows[i][key] < rows[i - 1][key] for i in range(1, len(rows)))
    by = {}
    for r in rows:
        by[r[key]] = r
    out = [by[k] for k in sorted(by)]
    return out, {
        "duplicates_removed": len(rows) - len(out),
        "was_unordered": was_unordered,
        "n_in": len(rows),
        "n_out": len(out),
    }


def _rows_equal(a, b, rel_tol=1e-9, abs_tol=1e-12):
    if a.get("t") != b.get("t") or a.get("ct") != b.get("ct"):
        return False
    for k in ("o", "h", "l", "c", "v", "qv", "tb"):
        va, vb = a.get(k), b.get(k)
        if not (_finite(va) and _finite(vb) and math.isclose(va, vb, rel_tol=rel_tol, abs_tol=abs_tol)):
            return False
    tqa, tqb = a.get("tq"), b.get("tq")
    if (tqa is None) != (tqb is None):
        return False
    if tqa is not None and not math.isclose(tqa, tqb, rel_tol=rel_tol, abs_tol=abs_tol):
        return False
    tca, tcb = a.get("tc"), b.get("tc")
    if tca is not None and tcb is not None and tca != tcb:
        return False
    return True


def merge_klines_closed(old_rows, new_rows, cutoff_ms, prior_cutoff_ms=None, allow_revision=False):
    """Merge old and new klines keeping ONLY closed bars (ct <= cutoff_ms).

    Detects and reports any finalized-overlap disagreement where a previously
    closed bar (ct <= prior_cutoff_ms; old rows require their original cutoff) differs in new_rows. By default preserves the original finalized
    bar on conflict and records the discrepancy in `overlap_conflicts`; set
    `allow_revision=True` to accept the new bar while still logging the revision.
    """
    _integer(cutoff_ms, "cutoff_ms", 0)
    if prior_cutoff_ms is not None:
        _integer(prior_cutoff_ms, "prior_cutoff_ms", 0)

    if old_rows and prior_cutoff_ms is None:
        raise ValueError("prior_cutoff_ms required for retained rows; rebuild from source if unknown")
    if prior_cutoff_ms is not None and prior_cutoff_ms > cutoff_ms:
        raise ValueError("prior cutoff exceeds current cutoff")
    old_closed = closed_bars(old_rows, prior_cutoff_ms)
    if len({r["t"] for r in old_closed}) != len(old_closed):
        raise ValueError("duplicate retained closed candle")
    old_forming_dropped = len(old_rows) - len(old_closed)
    new_closed = closed_bars(new_rows, cutoff_ms)
    new_forming_dropped = len(new_rows) - len(new_closed)
    if len({r["t"] for r in new_closed}) != len(new_closed):
        raise ValueError("duplicate incoming closed candle")

    by = {r["t"]: r for r in old_closed}
    conflicts = []
    added = 0
    matched = 0
    for r in new_closed:
        t = r["t"]
        if t in by:
            if _rows_equal(by[t], r):
                matched += 1
            else:
                conflicts.append({
                    "open_time_ms": t,
                    "open_utc": ms_iso(t),
                    "old_close": by[t]["c"],
                    "new_close": r["c"],
                    "old_qv": by[t]["qv"],
                    "new_qv": r["qv"],
                    "action": "revised" if allow_revision else "kept_original",
                })
                if allow_revision:
                    by[t] = r
        else:
            by[t] = r
            added += 1

    merged = [by[k] for k in sorted(by)]
    return merged, {
        "status": "conflict" if conflicts and not allow_revision else "ok",
        "n_old_closed": len(old_closed),
        "n_new_closed": len(new_closed),
        "n_merged": len(merged),
        "bars_added": added,
        "overlap_matched": matched,
        "overlap_conflicts": conflicts,
        "old_forming_dropped": old_forming_dropped,
        "new_forming_dropped": new_forming_dropped,
    }


def continuity_report(rows, interval):
    """Missing-bar detection against the UTC interval grid."""
    if interval not in IV_MS:
        raise ValueError(f"unknown interval {interval!r}")
    step = IV_MS[interval]
    have = sorted({r["t"] for r in rows})
    grid = [t for t in have if t % step == 0]
    off_grid = len(have) - len(grid)
    missing = 0
    first = None
    for a, b in zip(grid, grid[1:]):
        gap = (b - a) // step - 1
        if gap > 0:
            missing += gap
            if first is None:
                first = a + step
    duplicates = len(rows) - len(have)
    invalid = sum(_row_error(r) is not None or (r["ct"] - r["t"] + 1 != step) for r in rows)
    unordered = any(a["t"] > b["t"] for a, b in zip(rows, rows[1:]))
    return {
        "present": bool(have) and not (missing or off_grid or duplicates or invalid or unordered),
        "missing_count": missing,
        "first_missing_open": ms_iso(first) if first is not None else None,
        "off_grid_count": off_grid,
        "duplicates": duplicates,
        "invalid_rows": invalid,
        "was_unordered": unordered,
    }


def closed_bars(rows, cutoff_ms):
    """Bars with close_time <= cutoff_ms (forming bar excluded when cutoff is 'now')."""
    if cutoff_ms is None:
        return list(rows)
    _integer(cutoff_ms, "cutoff_ms", 0)
    if any(
        type(r["ct"]) is not int or type(r["t"]) is not int or r["ct"] < r["t"] or r["t"] < 0
        for r in rows
    ):
        raise ValueError("invalid candle timestamp")
    return [r for r in rows if r["ct"] <= cutoff_ms]


def _endpoint(rows, offset):
    idx = len(rows) - 1 - offset
    return idx if idx >= 0 else None


# ------------------------------------------------------- single-symbol measures
def returns_at(rows, n, offset=0, cutoff_ms=None):
    """Return over n intervals ending `offset` bars before the last closed bar."""
    _integer(n, "n")
    rows, err = _prepare(rows, n + 1, offset, cutoff_ms)
    if err:
        return {**err, "intervals": n, "offset": offset}
    e = _endpoint(rows, offset)
    s = e - n
    base, end = rows[s]["c"], rows[e]["c"]
    value = pct_change(end, base)
    if value is None:
        return _invalid("undefined_return")
    return {
        "status": "ok",
        "ret_pct": value,
        "intervals": n,
        "offset": offset,
        "from_open": ms_iso(rows[s]["t"]),
        "to_open": ms_iso(rows[e]["t"]),
        "base_close": base,
        "end_close": end,
        "from_open_ms": rows[s]["t"],
        "to_open_ms": rows[e]["t"],
        "interval_ms": _step(rows[e]),
    }


def efficiency_at(rows, n, offset=0, cutoff_ms=None):
    """|net| / sum|1-bar close moves| over n intervals. None if path is 0."""
    _integer(n, "n")
    rows, err = _prepare(rows, n + 1, offset, cutoff_ms)
    if err:
        return {**err, "intervals": n}
    e = _endpoint(rows, offset)
    seg = [r["c"] for r in rows[e - n:e + 1]]
    path = sum(abs(seg[i] - seg[i - 1]) for i in range(1, len(seg)))
    val = round(abs(seg[-1] - seg[0]) / path, 6) if path > 0 else None
    return {"status": "ok", "efficiency": val, "intervals": n, "path_zero": path == 0}


def block_table(rows, step=8, count=4, offset=0, cutoff_ms=None, with_effort=False):
    """Disjoint endpoint blocks of `step` intervals, chronological (oldest first)."""
    _integer(step, "step")
    _integer(count, "count")
    rows, err = _prepare(rows, step * count + 1, offset, cutoff_ms)
    if err:
        return {**err, "step": step, "count": count, "blocks": []}
    closes = [r["c"] for r in rows]
    blocks = []
    for j in range(count, 0, -1):
        e = len(rows) - 1 - offset - step * (j - 1)
        s = e - step
        b = {
            "ret_pct": pct_change(closes[e], closes[s]),
            "intervals": step,
            "from_open": ms_iso(rows[s]["t"]),
            "to_open": ms_iso(rows[e]["t"]),
        }
        if with_effort:
            seg = rows[s + 1:e + 1]
            cseg = closes[s:e + 1]
            path = sum(abs(cseg[i] - cseg[i - 1]) for i in range(1, len(cseg)))
            base_pct, quote_pct = _taker_shares(seg)
            b["quote_vol"] = sum(r["qv"] for r in seg)
            b["taker_buy_share_pct"] = base_pct  # legacy alias (base volume)
            b["taker_buy_base_pct"] = base_pct
            b["taker_buy_quote_pct"] = quote_pct
            b["efficiency"] = round(abs(cseg[-1] - cseg[0]) / path, 6) if path > 0 else None
        blocks.append(b)
    cum = pct_change(closes[-1 - offset], closes[-1 - offset - step * count])
    comp = 1.0
    ok = True
    for b in blocks:
        if b["ret_pct"] is None:
            ok = False
        else:
            comp *= 1.0 + b["ret_pct"] / 100.0
    compounded = round((comp - 1.0) * 100.0, 6) if ok else None
    diff = round(compounded - cum, 6) if (ok and cum is not None) else None
    return {
        "status": "ok" if diff is not None and abs(diff) <= 0.01 else "invalid",
        "step": step,
        "count": count,
        "offset": offset,
        "blocks": blocks,
        "compounded_pct": compounded,
        "cumulative_pct": cum,
        "invariant_diff_pp": diff,
    }


def episode_metrics(rows, start_ms, end_ms, interval, cutoff_ms=None):
    """Exact chronological episode metrics for bars with start_ms <= t < end_ms."""
    if interval not in IV_MS:
        raise ValueError(f"unknown interval {interval!r}")
    _integer(start_ms, "start_ms", 0)
    _integer(end_ms, "end_ms", 1)
    if end_ms <= start_ms:
        raise ValueError("end_ms must be > start_ms")
    step = IV_MS[interval]
    closed = closed_bars(rows, cutoff_ms)
    part = [r for r in closed if start_ms <= r["t"] < end_ms]
    prev = next((r for r in closed if r["t"] == start_ms - step), None)
    need_bars = (end_ms - start_ms) // step
    if (end_ms - start_ms) % step != 0 or not prev or len(part) != need_bars:
        return {
            "status": "insufficient",
            "start": ms_iso(start_ms),
            "end": ms_iso(end_ms),
            "have": len(part),
            "need": need_bars,
            "has_base_bar": prev is not None,
        }
    span = [prev, *part]
    err = _window_error(span, expected_step=step)
    if err:
        return _invalid(err, start=ms_iso(start_ms), end=ms_iso(end_ms))
    base_pct, quote_pct = _taker_shares(part)
    return {
        "status": "ok",
        "start": ms_iso(start_ms),
        "end": ms_iso(end_ms),
        "bars": len(part),
        "from_close": prev["c"],
        "to_close": part[-1]["c"],
        "low": min(r["l"] for r in part),
        "high": max(r["h"] for r in part),
        "ret_pct": returns_at(span, len(part))["ret_pct"],
        "efficiency": efficiency_at(span, len(part))["efficiency"],
        "quote_vol": sum(r["qv"] for r in part),
        "taker_buy_base_pct": base_pct,
        "taker_buy_quote_pct": quote_pct,
    }


def range_at(rows, n, offset=0, cutoff_ms=None):
    """High/low/position over the n bars ending at the endpoint."""
    _integer(n, "n")
    rows, err = _prepare(rows, n, offset, cutoff_ms)
    if err:
        return {**err, "bars": n}
    e = _endpoint(rows, offset)
    seg = rows[e - n + 1:e + 1]
    hi = max(r["h"] for r in seg)
    lo = min(r["l"] for r in seg)
    last = seg[-1]["c"]
    flat = hi == lo
    return {
        "status": "ok",
        "bars": n,
        "high": hi,
        "low": lo,
        "range_pct": pct_change(hi, lo),
        "pos_pct": None if flat else (last - lo) / (hi - lo) * 100.0,
        "range_flat": flat,
        "from_open": ms_iso(seg[0]["t"]),
        "to_open": ms_iso(seg[-1]["t"]),
    }


def rolling_range_percentile(
    rows,
    n=32,
    cutoff_ms=None,
    *,
    past_only=False,
    min_windows=None,
    tie_mode="le",
    max_history=None,
):
    """Percentile (0-100) of the current n-bar range among rolling n-bar ranges.

    Parameters:
    - past_only: if False (V1.1 default), ranks current window among all rolling
      n-bar windows including itself. If True, excludes windows overlapping the
      current n-bar span (baseline ends strictly before current window starts).
    - min_windows: minimum baseline window count required (default: n+1 when
      past_only=False [requires 2*n rows], or 20 when past_only=True [requires
      2*n + 19 rows]). Returns status='insufficient' if unmet.
    - tie_mode: 'le' (<=, V1.1 default), 'lt' (<), or 'midrank' ((lt + 0.5*eq)/N;
      a constant flat series returns 50.0 with all_equal=True instead of 100.0).
    - max_history: optional cap on trailing closed bars inspected so ancient
      historical gaps outside the relevant regime do not invalidate the call.
    """
    _integer(n, "n")
    if tie_mode not in ("le", "lt", "midrank"):
        raise ValueError(f"unknown tie_mode {tie_mode!r}")
    if min_windows is not None:
        _integer(min_windows, "min_windows")
    if max_history is not None:
        _integer(max_history, "max_history")

    rows = closed_bars(rows, cutoff_ms)
    if max_history is not None and len(rows) > max_history:
        rows = rows[-max_history:]

    if past_only:
        req_windows = min_windows if min_windows is not None else 20
        need_rows = 2 * n + req_windows - 1
    else:
        req_windows = min_windows if min_windows is not None else (n + 1)
        need_rows = n + req_windows - 1

    if len(rows) < need_rows:
        return {
            **_insufficient(len(rows), need_rows),
            "bars": n,
            "past_only": past_only,
            "min_windows_required": req_windows,
        }

    # Validate only the contiguous trailing segment actually used.
    err = _window_error(rows)
    if err:
        return _invalid(err, bars=n)

    def _span_pct(seg):
        lo = min(r["l"] for r in seg)
        hi = max(r["h"] for r in seg)
        return (hi / lo - 1.0) * 100.0 if lo > 0 else float("inf")

    cur = _span_pct(rows[-n:])
    if past_only:
        # Baseline windows end at index <= len(rows) - 1 - n (strictly disjoint from current n bars)
        baseline = [_span_pct(rows[i - n + 1:i + 1]) for i in range(n - 1, len(rows) - n)]
    else:
        baseline = [_span_pct(rows[i - n + 1:i + 1]) for i in range(n - 1, len(rows))]

    lt = sum(1 for x in baseline if x < cur)
    eq = sum(1 for x in baseline if x == cur)
    le = lt + eq
    total = len(baseline)
    if tie_mode == "le":
        pct = le / total * 100.0
    elif tie_mode == "lt":
        pct = lt / total * 100.0
    else:
        pct = (lt + 0.5 * eq) / total * 100.0

    all_equal = (eq == total)
    return {
        "status": "ok",
        "bars": n,
        "current_range_pct": round(cur, 4),
        "percentile": round(pct, 4),
        "n_windows": total,
        "past_only": past_only,
        "tie_mode": tie_mode,
        "all_equal": all_equal,
    }


def atr_pct(rows, n=14, cutoff_ms=None):
    _integer(n, "n")
    rows, err = _prepare(rows, n + 1, 0, cutoff_ms)
    if err:
        return {**err, "bars": n}
    trs = []
    for i in range(len(rows) - n, len(rows)):
        pc = rows[i - 1]["c"]
        trs.append(max(rows[i]["h"] - rows[i]["l"], abs(rows[i]["h"] - pc), abs(rows[i]["l"] - pc)))
    return {
        "status": "ok",
        "atr_pct": round(st.mean(trs) / rows[-1]["c"] * 100.0, 6) if rows[-1]["c"] else None,
        "bars": n,
    }


def vwap(rows, method="typical", cutoff_ms=None, last_n=None):
    """Typical-price proxy (default) or quote_base = reported quote/base volume.

    Optional `last_n` slices AFTER `closed_bars(rows, cutoff_ms)` to avoid the
    caller pre-slicing hazard when a forming bar is present.
    """
    if method not in ("typical", "quote_base"):
        raise ValueError("unknown VWAP method")
    if last_n is not None:
        _integer(last_n, "last_n")
    rows = closed_bars(rows, cutoff_ms)
    if last_n is not None:
        if len(rows) < last_n:
            return {**_insufficient(len(rows), last_n), "vwap": None, "method": method}
        rows = rows[-last_n:]
    err = _window_error(rows)
    if err:
        return {**_invalid(err), "vwap": None}
    if not rows:
        return {**_insufficient(0, 1), "vwap": None}
    den = sum(r["v"] for r in rows)
    if den <= 0:
        return {"status": "ok", "vwap": None, "reason": "zero_volume", "method": method}
    num = (
        sum(r["qv"] for r in rows)
        if method == "quote_base"
        else sum(((r["h"] + r["l"] + r["c"]) / 3.0) * r["v"] for r in rows)
    )
    if method == "quote_base" and (num <= 0 or any((r["v"] == 0) != (r["qv"] == 0) for r in rows)):
        return {**_invalid("inconsistent_base_quote_volume"), "vwap": None, "method": method}
    value = num / den
    if not _finite(value):
        return {**_invalid("nonfinite_vwap"), "vwap": None}
    return {"status": "ok", "vwap": value, "method": method, "bars": len(rows)}


def vol_split(rows, n=32, cutoff_ms=None):
    """Recent n bars vs prior n: quote volume and base/quote taker-buy shares."""
    _integer(n, "n")
    rows, err = _prepare(rows, 2 * n, 0, cutoff_ms)
    if err:
        return {**err, "bars": n}

    def agg(seg):
        base_pct, quote_pct = _taker_shares(seg)
        return {
            "quote_vol": sum(r["qv"] for r in seg),
            "taker_buy_share_pct": base_pct,  # legacy alias (base volume)
            "taker_buy_base_pct": base_pct,
            "taker_buy_quote_pct": quote_pct,
        }

    a, b = agg(rows[-n:]), agg(rows[-2 * n:-n])
    return {
        "status": "ok",
        "bars": n,
        "recent": a,
        "prior": b,
        "quote_vol_vs_prior_pct": pct_change(a["quote_vol"], b["quote_vol"]),
    }


def swings(rows, k=3, cutoff_ms=None, take=None):
    """Fractal pivots confirmed with k bars each side, merged to strictly alternating."""
    _integer(k, "k")
    if take is not None:
        _integer(take, "take")
    rows = closed_bars(rows, cutoff_ms)
    err = _window_error(rows)
    if err:
        raise ValueError(err)
    raw = []
    for i in range(k, len(rows) - k):
        h, l = rows[i]["h"], rows[i]["l"]
        is_h = h == max(x["h"] for x in rows[i - k:i + k + 1]) and h > rows[i - 1]["h"] and h >= rows[i + 1]["h"]
        is_l = l == min(x["l"] for x in rows[i - k:i + k + 1]) and l < rows[i - 1]["l"] and l <= rows[i + 1]["l"]
        conf_t = ms_iso(rows[i + k]["t"])
        if is_h:
            raw.append({"type": "H", "price": h, "t": ms_iso(rows[i]["t"]), "confirmed_at": conf_t, "ambiguous_both": is_l})
        elif is_l:
            raw.append({"type": "L", "price": l, "t": ms_iso(rows[i]["t"]), "confirmed_at": conf_t, "ambiguous_both": False})
    out = []
    for p in raw:
        if out and out[-1]["type"] == p["type"]:
            if (p["type"] == "H" and p["price"] > out[-1]["price"]) or (
                p["type"] == "L" and p["price"] < out[-1]["price"]
            ):
                out[-1] = p
        else:
            out.append(p)
    return out[-take:] if take else out


# ------------------------------------------------------------- broad market
def _accepts_two_args(fn):
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False
    pos = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    return has_varargs or len(pos) >= 2


def broad_summary(
    data,
    window=32,
    offsets=(0,),
    benchmark=None,
    cutoff_ms=None,
    pos_bands=(100 / 3, 200 / 3),
    interval=None,
    anchor_ms=None,
    metrics=None,
    group_by=None,
    quantile_method="nearest_rank",
):
    """Matched-window distribution over a caller-supplied cohort.

    Custom `metrics` callbacks may accept either `(subset,)` or
    `(subset, benchmark_subset)` where both are exact timestamp-aligned `window+1`
    row lists (`benchmark_subset` is None if benchmark is unavailable at that offset).
    """
    _integer(window, "window")
    offsets = tuple(offsets)
    for off in offsets:
        _integer(off, "offset", 0)
    if len(pos_bands) != 2 or not all(_finite(x) for x in pos_bands) or not 0 <= pos_bands[0] <= pos_bands[1] <= 100:
        raise ValueError("invalid position bands")
    if interval is not None and interval not in IV_MS:
        raise ValueError("unknown interval")
    if anchor_ms is not None:
        _integer(anchor_ms, "anchor_ms", 0)
    if cutoff_ms is not None:
        _integer(cutoff_ms, "cutoff_ms", 0)

    series, malformed = {}, {}
    for sym, rows in data.items():
        try:
            series[sym] = closed_bars(rows, cutoff_ms)
            if any(type(r["t"]) is not int for r in series[sym]):
                raise ValueError("invalid timestamp")
        except (KeyError, TypeError, ValueError):
            series[sym] = []
            malformed[sym] = "malformed_timestamp"

    durations = [_step(rows[-1]) for rows in series.values() if rows and not _row_error(rows[-1])]
    ref = series.get(benchmark, [])
    step = (
        IV_MS[interval]
        if interval
        else (
            _step(ref[-1])
            if ref and not _row_error(ref[-1])
            else (Counter(durations).most_common(1)[0][0] if durations else None)
        )
    )
    if anchor_ms is None and step:
        if cutoff_ms is not None:
            anchor_ms = ((cutoff_ms + 1) // step - 1) * step
        else:
            anchor_ms = max(
                (
                    rows[-1]["t"]
                    for rows in series.values()
                    if rows and not _row_error(rows[-1]) and _step(rows[-1]) == step and rows[-1]["t"] % step == 0
                ),
                default=None,
            )
    if step and anchor_ms is not None and anchor_ms % step:
        raise ValueError("off-grid anchor")
    if step and anchor_ms is not None and cutoff_ms is not None and anchor_ms + step - 1 > cutoff_ms:
        raise ValueError("anchor not closed at cutoff")

    metric_two_arg = {k: _accepts_two_args(fn) for k, fn in (metrics or {}).items()}
    out = {
        "window_intervals": window,
        "benchmark": benchmark,
        "anchor_open_ms": anchor_ms,
        "interval_ms": step,
        "quantile_method": quantile_method,
        "offsets": {},
    }

    for off in offsets:
        rets, poss, insufficient, joint, excluded, measured = {}, {}, [], Counter(), {}, {}
        expected = anchor_ms - off * step if anchor_ms is not None and step else None

        # Pre-extract valid benchmark subset for 2-arg custom callbacks.
        bench_subset = None
        if benchmark and benchmark in series and expected is not None and step:
            bs = [r for r in series[benchmark] if expected - window * step <= r["t"] <= expected]
            if len(bs) == window + 1 and bs[0]["t"] == expected - window * step and bs[-1]["t"] == expected:
                if _window_error(bs, step) is None:
                    bench_subset = bs

        for sym, rows in series.items():
            subset = [r for r in rows if expected is not None and expected - window * step <= r["t"] <= expected]
            if len(subset) != window + 1 or not subset or subset[-1]["t"] != expected or subset[0]["t"] != expected - window * step:
                insufficient.append(sym)
                excluded[sym] = malformed.get(sym, "missing_matched_window")
                continue
            err = _window_error(subset, step)
            if err:
                insufficient.append(sym)
                excluded[sym] = err
                continue
            r = returns_at(subset, window)
            if r["status"] != "ok" or r["ret_pct"] is None:
                insufficient.append(sym)
                excluded[sym] = "undefined_return"
                continue
            rets[sym] = r["ret_pct"]
            rg = range_at(subset, window)
            pos = rg["pos_pct"]
            poss[sym] = pos
            band = "pos_missing" if pos is None else "low" if pos < pos_bands[0] else "mid" if pos < pos_bands[1] else "high"
            joint[f"{sign_class(r['ret_pct'])}|{band}"] += 1
            if metrics is not None or group_by is not None:
                m = {"ret_pct": r["ret_pct"], "pos_pct": pos, "sign": sign_class(r["ret_pct"]), "pos_band": band}
                for key, fn in (metrics or {}).items():
                    if key in m:
                        raise ValueError("metric name conflicts with built-in")
                    val = fn(subset, bench_subset) if metric_two_arg[key] else fn(subset)
                    m[key] = val if _finite(val) else None
                measured[sym] = m

        vals = sorted(rets.values())
        snap = {
            "n_used": len(vals),
            "n_requested": len(data),
            "insufficient": insufficient,
            "excluded_reasons": excluded,
            "endpoint_open_ms": expected,
            "advancing": sum(1 for v in vals if v > 0),
            "declining": sum(1 for v in vals if v < 0),
            "flat": sum(1 for v in vals if v == 0),
        }
        if vals:
            snap.update({
                "median_ret_pct": st.median(vals),
                "p25_ret_pct": _quantile(vals, 0.25, quantile_method),
                "p75_ret_pct": _quantile(vals, 0.75, quantile_method),
                "ret_quantiles": quantiles(vals, method=quantile_method),
                "advance_pct": round(snap["advancing"] / len(vals) * 100.0, 4),
            })
            pvals = sorted(p for p in poss.values() if p is not None)
            snap["median_pos_pct"] = round(st.median(pvals), 4) if pvals else None
            snap["n_pos_missing"] = len(vals) - len(pvals)
        snap["joint_sign_x_posband"] = dict(sorted(joint.items()))
        if benchmark and benchmark in rets:
            rel = {s: v - rets[benchmark] for s, v in rets.items()}
            non_bench = {s: v for s, v in rel.items() if s != benchmark}
            srt = sorted(rel.items(), key=lambda kv: kv[1])
            snap["relative_to_benchmark_pp"] = {
                "benchmark_ret_pct": rets[benchmark],
                "n_non_benchmark": len(non_bench),
                "n_outperforming": sum(1 for v in non_bench.values() if v > 0),
                "n_underperforming": sum(1 for v in non_bench.values() if v < 0),
                "n_equal": sum(1 for v in non_bench.values() if v == 0),
                "median_spread_pp": st.median(non_bench.values()) if non_bench else None,
                "worst5": srt[:5],
                "best5": srt[-5:],
            }
        elif benchmark:
            snap["relative_to_benchmark_pp"] = None
            snap["relative_note"] = "benchmark insufficient at this offset"

        if metrics is not None or group_by is not None:
            snap["measurements"] = measured
            if group_by is not None:
                groups = Counter()
                for m in measured.values():
                    label = group_by(m)
                    groups["missing" if label is None else str(label)] += 1
                snap["custom_groups"] = dict(groups)
        out["offsets"][str(off)] = snap
    return out


def population_transitions(broad_result, from_offset, to_offset=0):
    """Compare paired symbol sign & position-band transitions between two offsets.

    Requires `broad_summary` to have been called with `metrics` or `group_by`
    (so per-symbol `measurements` exist at both offsets).
    """
    offs = broad_result.get("offsets", {})
    s_from = offs.get(str(from_offset), {})
    s_to = offs.get(str(to_offset), {})
    m_from = s_from.get("measurements")
    m_to = s_to.get("measurements")
    if m_from is None or m_to is None:
        return _invalid("measurements_required_at_both_offsets")
    paired = sorted(m_from.keys() & m_to.keys())
    sign_trans = Counter(f"{m_from[s]['sign']} -> {m_to[s]['sign']}" for s in paired)
    joint_trans = Counter(
        f"{m_from[s]['sign']}|{m_from[s].get('pos_band')} -> {m_to[s]['sign']}|{m_to[s].get('pos_band')}"
        for s in paired
    )
    win = broad_result.get("window_intervals") or broad_result.get("window")
    shared_bars = max(0, win - abs(from_offset - to_offset)) if isinstance(win, int) and win > 0 else None
    overlap_pct = round(shared_bars / win * 100.0, 2) if shared_bars is not None else None
    return {
        "status": "ok",
        "from_offset": from_offset,
        "to_offset": to_offset,
        "shared_bars": shared_bars,
        "overlap_pct": overlap_pct,
        "n_paired": len(paired),
        "only_in_from": sorted(m_from.keys() - m_to.keys()),
        "only_in_to": sorted(m_to.keys() - m_from.keys()),
        "sign_transitions": dict(sorted(sign_trans.items())),
        "joint_transitions": dict(sorted(joint_trans.items())),
    }


def pearson_corr_beta(sym_rows, bench_rows):
    """Compute Pearson correlation and OLS beta of 1-bar returns on aligned rows."""
    if not sym_rows or not bench_rows or len(sym_rows) != len(bench_rows) or len(sym_rows) < 3:
        return {"corr": None, "beta": None, "n_returns": 0}
    clocks = [[row.get('t', row.get('open_time_ms')) if isinstance(row, dict) else None
               for row in series] for series in (sym_rows, bench_rows)]
    if any(ts is not None for group in clocks for ts in group):
        if (clocks[0] != clocks[1] or any(type(ts) is not int for ts in clocks[0])
                or any(a >= b for a, b in zip(clocks[0], clocks[0][1:]))):
            return {"corr": None, "beta": None, "n_returns": 0}
    xs, ys = [], []
    for i in range(1, len(sym_rows)):
        try:
            bx = pct_change(bench_rows[i]["c"], bench_rows[i - 1]["c"])
            sy = pct_change(sym_rows[i]["c"], sym_rows[i - 1]["c"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return {"corr": None, "beta": None, "n_returns": 0}
        if not (_finite(bx) and _finite(sy)):
            return {"corr": None, "beta": None, "n_returns": 0}
        xs.append(bx)
        ys.append(sy)
    mx, my = st.mean(xs), st.mean(ys)
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 0:
        return {"corr": None, "beta": None, "n_returns": len(xs)}
    beta = cov / vx
    corr = cov / math.sqrt(vx * vy) if vy > 0 else None
    return {"corr": corr, "beta": beta, "n_returns": len(xs)}


# --------------------------------------------------------------- positioning & universe
def funding_summary(rows, last_n=9, expected_interval_hours=None):
    """Summarize realized funding history [{fundingTime, fundingRate}].

    Reports modal gap AND detects schedule changes (`schedule_changed`) so mixed
    8h/4h/1h histories are never silently collapsed into one modal interval.
    """
    _integer(last_n, "last_n")
    if not rows:
        return {**_insufficient(0, 1)}
    try:
        rows = sorted(rows, key=lambda x: int(x["fundingTime"]))
        rates = [float(x["fundingRate"]) for x in rows]
        times = [int(x["fundingTime"]) for x in rows]
    except (KeyError, TypeError, ValueError):
        return _invalid("malformed_funding_series")
    if not all(_finite(x) for x in rates) or len(set(times)) != len(times):
        return _invalid("invalid_funding_series")
    gaps = [round((times[i] - times[i - 1]) / 3600000.0, 4) for i in range(1, len(times))]
    unique_gaps = sorted(set(gaps))
    schedule_changed = len(unique_gaps) > 1
    modal_gap = st.mode(gaps) if gaps else None

    def chunk(vals):
        return {
            "n": len(vals),
            "mean_pct_per_interval": round(st.mean(vals) * 100.0, 6),
            "last_pct": round(vals[-1] * 100.0, 6),
        }

    out = {
        "status": "ok",
        "rows": len(rows),
        "modal_gap_hours": modal_gap,
        "unique_gap_hours": unique_gaps,
        "schedule_changed": schedule_changed,
        "last_time_open": ms_iso(times[-1]),
        "all": chunk(rates),
        "last_n": {**chunk(rates[-last_n:]), "n_requested": last_n},
    }
    if expected_interval_hours is not None:
        out["matches_expected_interval"] = all(
            math.isclose(g, expected_interval_hours, abs_tol=0.05) for g in unique_gaps
        ) if unique_gaps else None
    return out


def funding_interval_hours(value):
    """Return a finite integral funding interval supported by the venue schema."""
    if type(value) in (int, float) and 0 < value <= 24 and value == int(value):
        return int(value)
    return None


def funding_info_snapshot(rows):
    """Parse an entire adjusted-cadence response. Empty is a valid replacement."""
    if not isinstance(rows, list):
        return None
    intervals = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        symbol = row.get('symbol')
        interval = funding_interval_hours(row.get('fundingIntervalHours'))
        if not isinstance(symbol, str) or not symbol or symbol in intervals or interval is None:
            return None
        intervals[symbol] = interval
    return intervals


def premium_universe_summary(rows, eligible_symbols, funding_info_rows=None, *, verified_default_interval_hours=None):
    """Validate and summarize Binance /fapi/v1/premiumIndex across eligible symbols.

    Enforces distinct symbol IDs (never silently collapsing duplicates). Joins
    optional /fapi/v1/fundingInfo (which Binance returns ONLY for adjusted symbols;
    absent symbols are explicitly marked 'unadjusted_default_not_in_fundingInfo').
    Separates nextFundingTime buckets and interestRate baseline comparisons without
    unsupported interval multiplication. Missing eligible observations return
    incomplete; malformed or duplicate observations return invalid. The legacy
    omission label does not imply a known cadence. The caller may explicitly
    supply a verified default interval for omitted symbols. Raw cross-cadence
    funding is descriptive only; same-interval groups preserve membership.
    """
    eligible_symbols = list(eligible_symbols)
    elig = set(eligible_symbols)
    if len(elig) != len(eligible_symbols):
        raise ValueError("duplicate eligible symbol")
    if verified_default_interval_hours is not None:
        _integer(verified_default_interval_hours, "verified_default_interval_hours")
    seen = {}
    duplicates = []
    unexpected = []
    malformed = []

    for r in rows:
        sym = r.get("symbol") if isinstance(r, dict) else None
        if not isinstance(sym, str):
            malformed.append("missing_symbol")
            continue
        if sym not in elig:
            unexpected.append(sym)
            continue
        if sym in seen:
            duplicates.append(sym)
            continue
        seen[sym] = r

    missing_eligible = sorted(elig - set(seen.keys()))

    fi_map = {}
    funding_info_errors = []
    if funding_info_rows is not None:
        for info in funding_info_rows:
            if not isinstance(info, dict) or not isinstance(info.get("symbol"), str):
                funding_info_errors.append("malformed fundingInfo record")
                continue
            sym = info["symbol"]
            if sym not in elig:
                continue  # intentional subset of venue universe
            hours = funding_interval_hours(info.get("fundingIntervalHours"))
            if sym in fi_map or hours is None:
                funding_info_errors.append(sym)
                continue
            fi_map[sym] = hours

    bases, fundings = {}, {}
    next_buckets = Counter()
    ir_dist = Counter()
    eq_ir = above_ir = below_ir = 0
    interval_buckets = Counter()
    interval_values = {}
    interval_by_symbol = {}
    timestamps = []

    for sym, r in seen.items():
        try:
            mp = float(r["markPrice"])
            ip = float(r["indexPrice"])
            fr = float(r["lastFundingRate"]) * 100.0
            ir = float(r.get("interestRate", "nan")) * 100.0 if r.get("interestRate") is not None else None
            nft = int(r["nextFundingTime"])
            ts = int(r["time"]) if r.get("time") is not None else None
        except (KeyError, TypeError, ValueError):
            malformed.append(sym)
            continue
        if not (_finite(mp) and _finite(ip) and mp > 0 and ip > 0 and _finite(fr)):
            malformed.append(sym)
            continue
        bases[sym] = (mp - ip) / ip * 100.0
        fundings[sym] = fr
        next_buckets[ms_iso(nft)] += 1
        if ts is not None:
            timestamps.append(ts)
        if ir is not None and _finite(ir):
            ir_dist[round(ir, 6)] += 1
            if math.isclose(fr, ir, abs_tol=1e-9):
                eq_ir += 1
            elif fr > ir:
                above_ir += 1
            else:
                below_ir += 1
        fi = fi_map.get(sym)
        hours = None
        if funding_info_rows is not None:
            if fi and sym not in funding_info_errors:
                hours = fi
                interval_buckets[f"adjusted_{hours}h"] += 1
            elif sym in funding_info_errors:
                interval_buckets["invalid_adjustment_record"] += 1
            else:
                interval_buckets["unadjusted_default_not_in_fundingInfo"] += 1
                if not funding_info_errors:
                    hours = verified_default_interval_hours
        interval_by_symbol[sym] = hours
        key = f"{hours}h" if hours is not None else "unknown_interval"
        interval_values.setdefault(key, {})[sym] = fr

    ranked_fr = sorted(fundings.items(), key=lambda x: x[1])
    ranked_basis = sorted(bases.items(), key=lambda x: x[1])
    return {
        "status": "invalid" if duplicates or malformed or funding_info_errors else ("incomplete" if missing_eligible or not elig else "ok"),
        "n_valid": len(fundings),
        "funding_info_errors": funding_info_errors,
        "funding_interval_hours_by_symbol": interval_by_symbol,
        "funding_by_interval": {k: {"n": len(v), "comparable": k != "unknown_interval", "raw_pct_quantiles": quantiles(v.values(), method="linear"), "symbols": sorted(v), "bottom5": sorted(v.items(), key=lambda x: x[1])[:5], "top5": sorted(v.items(), key=lambda x: x[1])[-5:]} for k, v in sorted(interval_values.items())},
        "raw_funding_comparability": "descriptive_only_mixed_or_unknown_cadence" if len(interval_values) != 1 or "unknown_interval" in interval_values else "same_reported_interval",
        "n_eligible": len(elig),
        "n_observed_unique": len(seen),
        "duplicates": sorted(set(duplicates)),
        "missing_eligible": missing_eligible,
        "unexpected_count": len(unexpected),
        "malformed": malformed,
        "timestamp_min_ms": min(timestamps) if timestamps else None,
        "timestamp_max_ms": max(timestamps) if timestamps else None,
        "basis_pct_quantiles": quantiles(bases.values(), method="linear"),
        "raw_funding_pct_quantiles": quantiles(fundings.values(), method="linear"),
        "raw_funding_sign": {
            "positive": sum(v > 0 for v in fundings.values()),
            "negative": sum(v < 0 for v in fundings.values()),
            "zero": sum(v == 0 for v in fundings.values()),
        },
        "vs_reported_interest_rate": {
            "interest_rate_pct_counts": dict(ir_dist),
            "equal": eq_ir,
            "above": above_ir,
            "below": below_ir,
        },
        "next_funding_time_counts": dict(sorted(next_buckets.items())),
        "funding_info_intervals": dict(sorted(interval_buckets.items())) if funding_info_rows is not None else "not_acquired",
        "funding_top5": ranked_fr[-5:],
        "funding_bottom5": ranked_fr[:5],
        "basis_top5": ranked_basis[-5:],
        "basis_bottom5": ranked_basis[:5],
    }


def oi_changes(rows, steps, expected_interval_ms=None):
    """Open interest changes from [{timestamp, sumOpenInterest, sumOpenInterestValue?}].

    Exposes `quantity_pct` (and backward-compatible `contracts_pct`) for venue-reported
    base-asset open interest quantity, strictly separated from `usd_pct` notional, plus
    latest absolute values (`last_open_interest_qty`, `last_open_interest_value_usd`)
    without fabricating missing `sumOpenInterestValue` entries.
    """
    if not rows:
        return {**_insufficient(0, 1)}
    try:
        rows = sorted(rows, key=lambda x: int(x["timestamp"]))
        vals = [float(x["sumOpenInterest"]) for x in rows]
        times = [int(x["timestamp"]) for x in rows]
        usd = []
        for x in rows:
            raw_v = x.get("sumOpenInterestValue")
            if raw_v is None or raw_v == "":
                usd.append(None)
            else:
                fv = float(raw_v)
                if not (_finite(fv) and fv >= 0):
                    return _invalid("invalid_oi_series")
                usd.append(fv)
    except (KeyError, TypeError, ValueError):
        return _invalid("malformed_oi_series")
    if not all(_finite(x) and x >= 0 for x in vals) or len(set(times)) != len(rows):
        return _invalid("invalid_oi_series")

    missing_val_rows = sum(1 for v in usd if v is None)
    last_usd = usd[-1]
    out = {
        "status": "ok",
        "rows": len(rows),
        "last_open": ms_iso(times[-1]),
        "last_timestamp_ms": times[-1],
        "quantity_unit_note": "venue_reported_sumOpenInterest_base_units",
        "last_open_interest_qty": vals[-1],
        "last_open_interest_qty_unit": "base_units",
        "last_open_interest_value_usd": last_usd,
        "last_open_interest_value_status": "measured" if last_usd is not None else "unavailable",
        "missing_value_rows": missing_val_rows,
        "changes": {},
    }
    for label, s in steps.items():
        _integer(s, "steps")
        if len(vals) > s:
            step_diffs = {times[i] - times[i - 1] for i in range(len(times) - s, len(times))}
            uniform_step = next(iter(step_diffs)) if len(step_diffs) == 1 else None
            q_pct = pct_change(vals[-1], vals[-1 - s])
            u_now = usd[-1]
            u_prev = usd[-1 - s]
            u_pct = pct_change(u_now, u_prev) if (u_now is not None and u_prev is not None) else None
            rec = {
                "quantity_pct": q_pct,
                "contracts_pct": q_pct,  # backward-compatible alias
                "usd_pct": u_pct,
                "observed_steps": s,
                "elapsed_ms": times[-1] - times[-1 - s],
                "intervals": s if uniform_step is not None else None,
                "observed_step_ms": uniform_step,
            }
            if expected_interval_ms is not None:
                rec["cadence_matches_expected"] = uniform_step == expected_interval_ms
            out["changes"][label] = rec
        else:
            out["changes"][label] = {**_insufficient(len(vals), s + 1)}
    return out


def merge_series(old, new, key):
    """Dedupe-merge two row lists on `key` (new wins), sorted by key."""
    by = {r[key]: r for r in old}
    for r in new:
        by[r[key]] = r
    return [by[k] for k in sorted(by)]


# ----------------------------------------------------------------- coverage
def coverage_report(entries, cutoff_ms=None):
    """Inspect kline CSV entries [{symbol, interval, path}] without raising.

    Distinguishes history continuity, forming-bar contamination, and freshness
    against the expected closed anchor at `cutoff_ms`.
    """
    if cutoff_ms is not None:
        _integer(cutoff_ms, "cutoff_ms", 0)
    out = []
    for e in entries:
        base = {"symbol": e["symbol"], "interval": e["interval"], "path": e["path"]}
        if not os.path.exists(e["path"]):
            out.append({**base, "status": "missing"})
            continue
        try:
            rows = load_klines_csv(e["path"])
        except Exception as ex:
            out.append({**base, "status": "unreadable", "error": str(ex)})
            continue
        dup = len(rows) - len({r["t"] for r in rows})
        closed = closed_bars(rows, cutoff_ms)
        forming_present = len(rows) - len(closed)
        cont = continuity_report(closed, e["interval"])
        step = IV_MS[e["interval"]]
        expected_open = ((cutoff_ms + 1) // step - 1) * step if cutoff_ms is not None else None
        fresh_at_cutoff = (
            bool(closed) and closed[-1]["t"] == expected_open
            if expected_open is not None
            else None
        )
        out.append({
            **base,
            "status": "ok" if cont["present"] else "invalid",
            "continuity_ok": cont["present"],
            "fresh_at_cutoff": fresh_at_cutoff,
            "forming_rows_present": forming_present,
            "identity_check": "file_convention_only",
            "rows_total": len(rows),
            "closed_bars": len(closed),
            "duplicates": dup,
            "first_open": ms_iso(rows[0]["t"]) if rows else None,
            "last_closed_open": ms_iso(closed[-1]["t"]) if closed else None,
            "continuity": cont,
        })
    return {
        "cutoff_ms": cutoff_ms,
        "entries": out,
        "n_missing": sum(1 for x in out if x["status"] == "missing"),
        "n_ok": sum(1 for x in out if x["status"] == "ok"),
        "n_fresh": sum(1 for x in out if x.get("fresh_at_cutoff") is True),
        "n_with_forming": sum(1 for x in out if x.get("forming_rows_present", 0) > 0),
    }


# ---------------------------------------------------------------- acquisition
class HttpStatusError(RuntimeError):
    def __init__(self, status, message="", headers=None):
        super().__init__(f"HTTP {status} {message}")
        self.status = status
        self.headers = headers or {}


class ProviderDenied(RuntimeError):
    pass


class BudgetExhausted(RuntimeError):
    pass


class BoundedClient:
    """Thread-safe bounded provider client over an injected transport callable.

    - At most 2 attempts per call (1 retry on 5xx / OSError / TimeoutError).
    - Hard-stops ALL calls with ProviderDenied on 401/403/418/429/451 or explicit
      ProviderDenied.
    - Preserves original failure exception if attempt budget prevents a retry.
    - Optional `retry_backoff_s` and `max_used_weight_1m` safety guard.
    """

    def __init__(self, transport, max_attempts=200, retry_backoff_s=0.0, max_used_weight_1m=None):
        self.transport = transport
        self.max_attempts = _integer(max_attempts, "max_attempts")
        self.retry_backoff_s = float(retry_backoff_s)
        self.max_used_weight_1m = max_used_weight_1m
        if max_used_weight_1m is not None:
            _integer(max_used_weight_1m, "max_used_weight_1m")
        self.attempts = 0
        self.calls = []
        self.stopped = False
        self.last_used_weight_1m = None
        self._lock = threading.Lock()
        self._transport_lock = threading.Lock()
        # P02: in-process identical-request dedup (singleflight + success memo).
        # Keyed by (path, canonical params); only successful responses are cached
        # for this client's lifetime, so a deliberate later re-fetch after a
        # failure or a new client instance still hits the network.
        self._response_cache = {}  # key -> (deepcopied response, retrieved_ms)
        self._key_locks = {}
        self._cache_lock = threading.Lock()
        self._meta_local = threading.local()  # per-thread pending dedup-hit meta
        self._stats = {"requests_completed": 0, "dedup_hits": 0, "response_bytes": 0, "latency_ms_total": 0, "errors": 0}

    @staticmethod
    def _cache_key(path, params):
        try:
            return path + "\x00" + json.dumps(params or {}, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return None

    def pop_cache_meta(self):
        """Original-fetch provenance for a dedup hit on this thread, once.

        Returns {'path', 'retrieved_ms', 'cache_hit': True, 'hit_ms'} when
        the immediately preceding get() on this thread was served from the
        memo, else None. Callers must use retrieved_ms (when the data was
        actually fetched), never the hit time, as availability evidence.
        """
        meta = getattr(self._meta_local, 'cache_meta', None)
        self._meta_local.cache_meta = None
        return meta

    def last_retrieved_ms(self):
        """Exact ms timestamp stored for the last dedup-eligible fetch/hit on this thread."""
        return getattr(self._meta_local, 'last_retrieved_ms', None)

    _KLINE_STEP_MS = {'1m': 60000, '3m': 180000, '5m': 300000, '15m': 900000,
                      '30m': 1800000, '1h': 3600000, '2h': 7200000, '4h': 14400000,
                      '6h': 21600000, '12h': 43200000, '1d': 86400000}

    def _response_closed_cacheable(self, path, params, res, now_ms):
        """Verify actual returned kline bars are closed before memoizing.

        Request endTime alignment alone cannot guarantee closure under clock
        skew or lagging exchange closes. Empty/malformed/forming responses
        must never be pinned in _response_cache.
        """
        if path not in ('/fapi/v1/klines', '/api/v3/klines'):
            return True
        step = self._KLINE_STEP_MS.get((params or {}).get('interval'))
        if step is None or not isinstance(res, list) or not res:
            return False
        end_bound = None
        if params and 'endTime' in params and type(params['endTime']) is int:
            end_bound = params['endTime']
        for bar in res:
            if not isinstance(bar, (list, tuple)) or len(bar) < 7:
                return False
            ct = bar[6]
            if type(ct) is not int or ct < 0:
                return False
            if (ct + 1) % step != 0 or ct >= now_ms:
                return False
            if end_bound is not None and ct > end_bound:
                return False
        return True

    def _dedup_eligible(self, path, params):
        # Closed anchored windows only: endTime present AND already in the
        # past. A future endTime can still return the forming bar; memoizing
        # it would serve that stale forming snapshot for the client's whole
        # lifetime and hide the closed-bar/corrected version. For klines the
        # endTime must also align to a bar close boundary ((end+1) % step==0):
        # a mid-bar endTime fetched while that bar was forming would otherwise
        # memoize the forming values of the bar straddling endTime.
        if path not in self._DEDUP_PATHS or not params or 'endTime' not in params:
            return False
        v = params['endTime']
        if type(v) is int:
            end_ms = v
        elif isinstance(v, str) and v.isdigit():
            end_ms = int(v)
        else:
            return False
        if end_ms >= int(time.time() * 1000):
            return False
        if path in ('/fapi/v1/klines', '/api/v3/klines'):
            step = self._KLINE_STEP_MS.get(params.get('interval'))
            if step is None or (end_ms + 1) % step != 0:
                return False
        return True

    def stats(self):
        with self._cache_lock:
            out = dict(self._stats)
        out.update(attempts=self.attempts, recorded_calls=len(self.calls), stopped=self.stopped)
        return out

    def _pop_transport_meta(self):
        pop = getattr(self.transport, "pop_response_meta", None)
        if callable(pop):
            try:
                meta = pop()
            except Exception:
                return None
            return meta if isinstance(meta, dict) else None
        return None

    def _record_meta(self, rec, meta):
        if not meta:
            return
        b = meta.get("bytes")
        lat = meta.get("latency_ms")
        if type(b) is int and b >= 0:
            rec["response_bytes"] = b
        if isinstance(lat, (int, float)) and not isinstance(lat, bool) and lat >= 0:
            rec["latency_ms"] = float(lat)
        if meta.get("status") is not None:
            rec.setdefault("status", meta.get("status"))
        with self._cache_lock:
            if type(b) is int and b >= 0:
                self._stats["response_bytes"] += b
            if isinstance(lat, (int, float)) and not isinstance(lat, bool) and lat >= 0:
                self._stats["latency_ms_total"] += float(lat)

    def _reserve_attempt(self, rec):
        with self._lock:
            if self.stopped:
                raise ProviderDenied("client stopped after denial")
            if self.max_used_weight_1m is not None and self.last_used_weight_1m is not None:
                if self.last_used_weight_1m >= self.max_used_weight_1m:
                    self.stopped = True
                    raise ProviderDenied(
                        f"provider weight threshold reached ({self.last_used_weight_1m} >= {self.max_used_weight_1m})"
                    )
            if self.attempts >= self.max_attempts:
                return False
            self.attempts += 1
            rec["attempts"] += 1
            return True

    # Only closed historical windows are deduped; live snapshots (OI, tickers,
    # depth, premium) must always be fetched fresh.
    _DEDUP_PATHS = frozenset(('/fapi/v1/klines', '/api/v3/klines', '/fapi/v1/fundingRate',
                              '/futures/data/openInterestHist', '/futures/data/globalLongShortAccountRatio',
                              '/futures/data/topLongShortPositionRatio', '/futures/data/takerlongshortRatio'))

    def get(self, path, params=None, tag=""):
        # Dedup only past-closed anchored windows (see _dedup_eligible);
        # unanchored or future-anchored requests may include the forming
        # bar and must always be fetched fresh.
        self._meta_local.cache_meta = None
        self._meta_local.last_retrieved_ms = None
        key = self._cache_key(path, params) if self._dedup_eligible(path, params) else None
        if key is None:
            return self._fetch(path, params, tag)

        def _hit(entry):
            resp, retrieved_ms = entry
            self._meta_local.last_retrieved_ms = retrieved_ms
            self._meta_local.cache_meta = {
                'path': path, 'retrieved_ms': retrieved_ms,
                'cache_hit': True, 'hit_ms': int(time.time() * 1000),
            }
            return copy.deepcopy(resp)

        with self._cache_lock:
            cached = self._response_cache.get(key)
            if cached is not None:
                self._stats["dedup_hits"] += 1
                return _hit(cached)
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._cache_lock:
                cached = self._response_cache.get(key)
                if cached is not None:
                    self._stats["dedup_hits"] += 1
                    return _hit(cached)
            res = self._fetch(path, params, tag)
            _retrieved_ms = int(time.time() * 1000)
            self._meta_local.last_retrieved_ms = _retrieved_ms
            if self._response_closed_cacheable(path, params, res, _retrieved_ms):
                with self._cache_lock:
                    self._response_cache[key] = (copy.deepcopy(res), _retrieved_ms)
            return res

    def _fetch(self, path, params=None, tag=""):
        if self.max_used_weight_1m is not None and not getattr(self.transport, "weight_metadata_request_local", False):
            with self._transport_lock:
                return self._get(path, params, tag)
        return self._get(path, params, tag)

    def _get(self, path, params=None, tag=""):
        rec = {"tag": tag, "path": path, "params": params or {}, "attempts": 0}
        with self._lock:
            if self.stopped:
                raise ProviderDenied("client stopped after denial")
            if self.attempts >= self.max_attempts:
                raise BudgetExhausted("attempt budget exhausted")
            self.calls.append(rec)

        last = None
        for attempt_idx in range(2):
            if not self._reserve_attempt(rec):
                if last is not None:
                    raise last
                raise BudgetExhausted("attempt budget exhausted")
            try:
                res = self.transport(path, params or {})
                self._record_meta(rec, self._pop_transport_meta())
                with self._cache_lock:
                    self._stats["requests_completed"] += 1
                # Built-in transport metadata is request-local. Injected transports must
                # provide request-local metadata when used concurrently.
                w = getattr(self.transport, "last_used_weight_1m", None)
                if w is not None:
                    with self._lock:
                        rec["used_weight_1m"] = w
                        self.last_used_weight_1m = max(w, self.last_used_weight_1m or 0)
                        if self.max_used_weight_1m is not None and self.last_used_weight_1m >= self.max_used_weight_1m:
                            self.stopped = True
                return res
            except HttpStatusError as e:
                self._record_meta(rec, self._pop_transport_meta())
                with self._cache_lock:
                    self._stats["errors"] += 1
                last = e
                rec["status"] = e.status
                weight = next((v for k, v in e.headers.items() if k.lower() == "x-mbx-used-weight-1m"), None)
                if weight is not None and str(weight).isdigit():
                    with self._lock:
                        rec["used_weight_1m"] = int(weight)
                        self.last_used_weight_1m = max(int(weight), self.last_used_weight_1m or 0)
                        if self.max_used_weight_1m is not None and self.last_used_weight_1m >= self.max_used_weight_1m:
                            self.stopped = True
                if e.status in (401, 403, 418, 429, 451):
                    with self._lock:
                        self.stopped = True
                    raise ProviderDenied(f"provider denial HTTP {e.status}") from e
                if 400 <= e.status < 500 or self.stopped:
                    raise
                if attempt_idx == 0 and self.retry_backoff_s > 0:
                    time.sleep(self.retry_backoff_s)
            except ProviderDenied:
                self._record_meta(rec, self._pop_transport_meta())
                with self._lock:
                    self.stopped = True
                raise
            except (OSError, TimeoutError) as e:
                self._record_meta(rec, self._pop_transport_meta())
                with self._cache_lock:
                    self._stats["errors"] += 1
                last = e
                if attempt_idx == 0 and self.retry_backoff_s > 0:
                    time.sleep(self.retry_backoff_s)
        raise last if last is not None else RuntimeError("request failed")


def plan_incremental(last_open_ms, interval_ms, server_ms):
    """Plan a startTime-based incremental fetch with 1-bar overlap for dedupe safety."""
    _integer(interval_ms, "interval_ms")
    _integer(last_open_ms, "last_open_ms", 0)
    _integer(server_ms, "server_ms", 0)
    if last_open_ms > server_ms or last_open_ms % interval_ms:
        raise ValueError("invalid incremental anchor")
    bars = int((server_ms - last_open_ms) // interval_ms) + 2
    start = max(0, last_open_ms - interval_ms)
    return {
        "startTime": start,
        "estimated_bars": max(bars, 1),
        "limit": min(1500, max(bars, 2)),
        "overlap_bars": 1 if last_open_ms >= interval_ms else 0,
    }


def plan_incremental_pages(last_open_ms, interval_ms, server_ms, page_limit=99):
    """Plan multi-page incremental kline requests so long gaps never silently truncate."""
    _integer(page_limit, "page_limit", 2)
    if page_limit > 1500:
        raise ValueError("page_limit must be <= 1500")
    base = plan_incremental(last_open_ms, interval_ms, server_ms)
    pages = []
    cur_start = base["startTime"]
    latest_open = (server_ms // interval_ms) * interval_ms
    while cur_start <= latest_open:
        remaining = int((latest_open - cur_start) // interval_ms) + 1
        lim = min(page_limit, max(remaining, 2))
        page_end = min(server_ms, cur_start + lim * interval_ms - 1)
        pages.append({"startTime": cur_start, "endTime": page_end, "limit": lim})
        next_start = cur_start + lim * interval_ms
        if next_start <= cur_start:
            break
        cur_start = next_start
    return pages


def basis_breadth(
    client,
    timeframe,
    universe_size=100,
    manual_symbols=(),
    lookback=300,
    limit=60,
    rules=None,
):
    """One bounded Basis screener call -> labelled aggregate snapshot + optional matches.

    Accepts optional custom `rules` directly (no wrapper monkey-patching needed)
    and enforces schema-valid `universe_size` and `lookback` enums.
    """
    if universe_size not in BASIS_UNIVERSE_ENUM:
        raise ValueError(f"universe_size must be one of {BASIS_UNIVERSE_ENUM}")
    if lookback not in BASIS_LOOKBACK_ENUM:
        raise ValueError(f"lookback must be one of {BASIS_LOOKBACK_ENUM}")
    effective_rules = (
        list(rules)
        if rules is not None
        else [{
            "left": {"kind": "formula", "name": "relCandle", "expression": "(close - open) / open"},
            "operator": "above",
            "right": -0.5,
        }]
    )
    args = {
        "exchange": "binance",
        "market": "futures",
        "timeframe": timeframe,
        "logic": "all",
        "manualSymbols": list(manual_symbols),
        "universeSize": universe_size,
        "lookback": lookback,
        "quote": "USDT",
        "limit": limit,
        "rules": effective_rules,
    }
    res = client.call("screener_run", args)
    ub = res.get("universeBreadth") if isinstance(res, dict) else None
    if not ub:
        return {
            "status": "insufficient",
            "source": "basis_screener",
            "timeframe": timeframe,
            "reason": "no universeBreadth in response",
        }
    obs = ub.get("observationTime")
    return {
        "status": "ok",
        "source": "basis_screener",
        "comparison": "corroboration_only",
        "timeframe": timeframe,
        "universe_size_requested": universe_size,
        "lookback_requested": lookback,
        "evaluated": res.get("evaluated"),
        "screened": res.get("screened"),
        "matched": res.get("matched"),
        "returned": res.get("returned"),
        "truncated": res.get("truncated"),
        "could_not_evaluate": res.get("couldNotEvaluate"),
        "observation_open": ms_iso(obs * 1000) if obs else None,
        "one_bar": ub.get("oneBar"),
        "five_bar": ub.get("fiveBar"),
        "participation": ub.get("participation"),
        "liquidity": ub.get("liquidity"),
        "results": res.get("results"),
    }


# ------------------------------------------------------------------ validation & formatting
def blocks_invariant_ok(block_table_result, tol_pp=0.01):
    d = block_table_result.get("invariant_diff_pp")
    return block_table_result.get("status") == "ok" and _finite(d) and abs(d) <= tol_pp


def swings_alternate(swings_list):
    return all(swings_list[i]["type"] != swings_list[i - 1]["type"] for i in range(1, len(swings_list)))


def urllib_transport(base_url, timeout=30, user_agent="comp01-core/1.2.1"):
    """Public JSON HTTP transport for BoundedClient, capturing X-MBX-USED-WEIGHT-1M."""
    import urllib.error
    import urllib.parse
    import urllib.request

    class _Transport:
        weight_metadata_request_local = True

        def __init__(self):
            self._local = threading.local()

        @property
        def last_used_weight_1m(self):
            return getattr(self._local, "weight", None)

        def __call__(self, path, params):
            self._local.weight = None
            return self._request(path, params)

        def _request(self, path, params):
            url = base_url.rstrip("/") + path
            if params:
                url += "?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url, headers={"User-Agent": user_agent})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    hdrs = getattr(r, "headers", None)
                    if hdrs is not None:
                        w = hdrs.get("X-MBX-USED-WEIGHT-1M") or hdrs.get("x-mbx-used-weight-1m")
                        if w is not None and str(w).isdigit():
                            self._local.weight = int(w)
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                hdrs = dict(e.headers.items()) if getattr(e, "headers", None) else {}
                raise HttpStatusError(e.code, e.read().decode("utf-8", "replace")[:200], headers=hdrs) from e

    return _Transport()


def markdown_table(rows, columns):
    """Compact pipe table from list-of-dicts. None renders as missing (never 0)."""
    def cell(v):
        if v is None:
            return "missing"
        return (format(v, ".8g") if isinstance(v, float) else str(v)).replace("|", "/")

    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    for r in rows:
        lines.append("| " + " | ".join(cell(r.get(c)) for c in columns) + " |")
    return "\n".join(lines)
