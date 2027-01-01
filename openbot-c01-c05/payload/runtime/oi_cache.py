"""Lean local SQLite WAL Open Interest cache & budgeted incremental syncer (WP4).

Design grounded in official Binance USD-M Futures OpenAPI schema.yaml and a
4-request read-only public probe recorded 2026-12-31:
- `GET /futures/data/openInterestHist`: single-symbol, IP weight 0, 1000 req/5min
  IP rate limit, periods 5m/15m/30m/1h/2h/4h/6h/12h/1d, max limit 500, latest
  ~30 days (1 month) retention, `timestamp` = PERIOD END (ms), omits zero-trade
  periods (gaps are expected, never backfilled as zero), public (no API key).
- `GET /fapi/v1/openInterest`: single-symbol, IP weight 1 (2400 wt/min bucket),
  instantaneous base-asset contract snapshot only (no history, no quote notional).
- Measured HTTP app-layer cost (2026-12-31, gzip + keep-alive):
    * /fapi/v1/openInterest (BTCUSDT): req 149 B + resp headers 990 B + gzip body 86 B (raw 69 B) = 1,225 B
    * /futures/data/openInterestHist limit=1 (BTCUSDT 5m): req 176 B + resp headers 905 B + gzip body 156 B (raw 172 B) = 1,237 B
    * /futures/data/openInterestHist limit=2 (BTCUSDT 15m): req 177 B + resp headers 905 B + gzip body 185 B (raw 343 B) = 1,267 B
  Because HTTP headers alone exceed 1.0 KB/request, 517-symbol 15m polling
  (49,632 req/day) costs ~61.4 MB/day app-layer (excl. TLS/TCP), and 5m polling
  (148,896 req/day) costs ~184.2 MB/day. Always prefer batched incremental
  catch-up, longer sweep cadence (1h/4h), caching, and on-demand shortlist sync.

No always-on daemon, no new pip dependencies, no authenticated credentials.
"""
from __future__ import annotations

import copy
import gzip
import json
import os
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import c03_acquisition as acq
import shared_evidence as se

BINANCE_FAPI_BASE = "https://fapi.binance.com"
OI_HIST_PATH = "/futures/data/openInterestHist"
OI_LIVE_PATH = "/fapi/v1/openInterest"

PERIOD_MS: dict[str, int] = {
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
}
SUPPORTED_PERIODS = tuple(PERIOD_MS.keys())
DEFAULT_CHANGE_WINDOWS = ("5m", "15m", "1h", "4h")

DAY_MS = 86_400_000
RETENTION_DAYS = 30
RETENTION_MS = RETENTION_DAYS * DAY_MS
MAX_LIMIT = 500
DEFAULT_MIN_INTERVAL_S = 1.0  # <= 1.0 req/s (conservative vs 1000 req/5m = 3.33 req/s)
DEFAULT_FUTURES_DATA_CAP_5M = 600  # matches c03_acquisition DEFAULT_DOMAIN_CAPS
DEFAULT_FUTURE_SKEW_MS = 60_000
DEFAULT_LIVE_TTL_MS = 30_000
DEFAULT_DELISTED_BACKOFF_MS = DAY_MS
DEFAULT_ERROR_BACKOFF_MS = 60_000
DEFAULT_RESPONSE_CAP_BYTES = 512 * 1024
DEFAULT_REQUEST_RESERVE_BYTES = 4096

UNIT_NOTE_HIST = "sum_open_interest=base_units;sum_open_interest_value=quote_usdt_notional;price_change_is_not_oi_change"
UNIT_NOTE_LIVE = "open_interest=base_units_snapshot_only;no_quote_notional"

MEASURED_BENCHMARK_2026_12_31: dict[str, Any] = {
    "date": "2026-12-31",
    "probes": {
        "oi_live_BTC": {
            "req_app_bytes": 149,
            "resp_header_bytes": 990,
            "resp_wire_body_bytes": 86,
            "resp_decoded_body_bytes": 69,
            "total_http_app_bytes": 1225,
            "elapsed_ms_cold_tls": 1126.01,
            "x_mbx_used_weight_1m": 1,
        },
        "oi_hist_5m_1_BTC": {
            "req_app_bytes": 176,
            "resp_header_bytes": 905,
            "resp_wire_body_bytes": 156,
            "resp_decoded_body_bytes": 172,
            "total_http_app_bytes": 1237,
            "elapsed_ms_keepalive": 661.95,
            "x_mbx_used_weight_1m": None,
        },
        "oi_hist_15m_2_BTC": {
            "req_app_bytes": 177,
            "resp_header_bytes": 905,
            "resp_wire_body_bytes": 185,
            "resp_decoded_body_bytes": 343,
            "total_http_app_bytes": 1267,
            "elapsed_ms_keepalive": 552.76,
            "x_mbx_used_weight_1m": None,
        },
        "oi_hist_5m_1_ETH": {
            "req_app_bytes": 176,
            "resp_header_bytes": 905,
            "resp_wire_body_bytes": 157,
            "resp_decoded_body_bytes": 174,
            "total_http_app_bytes": 1238,
            "elapsed_ms_keepalive": 749.65,
            "x_mbx_used_weight_1m": None,
        },
    },
    "note": "Measured HTTP app-layer bytes only (excludes TLS record/TCP/IP wire framing). Header overhead dominates single-row requests.",
}


class OiCacheError(ValueError):
    """Raised on invalid OI cache arguments or unsafe configuration."""


def _parse_nonneg_decimal_str(raw: Any, field: str, *, allow_none: bool = False) -> str | None:
    if raw is None or raw == "":
        if allow_none:
            return None
        raise OiCacheError(f"missing decimal field: {field}")
    if isinstance(raw, bool):
        raise OiCacheError(f"invalid bool for {field}")
    s = str(raw).strip()
    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError) as exc:
        raise OiCacheError(f"invalid decimal for {field}: {raw!r}") from exc
    if not d.is_finite() or d < 0:
        raise OiCacheError(f"non-finite or negative decimal for {field}: {raw!r}")
    return s


def _decimals_equal(a: str | None, b: str | None) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return Decimal(a) == Decimal(b)


def _parse_retry_after_s(headers: dict[str, Any] | None, default_s: float = 60.0) -> float:
    if not headers:
        return default_s
    val = None
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            val = str(v).strip()
            break
    if not val:
        return default_s
    try:
        return max(5.0, min(3600.0, float(val)))
    except ValueError:
        return default_s


def _request_app_bytes(method: str, path_url: str, headers: dict[str, Any] | None) -> int:
    line = f"{method} {path_url} HTTP/1.1\r\n"
    hdrs = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    return len((line + hdrs + "\r\n").encode("utf-8"))


def _response_header_bytes(headers: dict[str, Any] | None) -> int:
    if not headers:
        return 0
    return 32 + sum(
        len(str(k).encode("utf-8")) + len(str(v).encode("utf-8")) + 4
        for k, v in headers.items()
    )


def _validate_period(period: str) -> int:
    if period not in PERIOD_MS:
        raise OiCacheError(f"unsupported OI period: {period!r}; expected one of {SUPPORTED_PERIODS}")
    return PERIOD_MS[period]


def _validate_symbol(symbol: str) -> str:
    sym = str(symbol or "")
    if not acq.valid_symbol(sym):
        raise OiCacheError(f"invalid USDT symbol: {symbol!r}")
    return sym


def compute_oi_changes(
    rows: Iterable[dict[str, Any]],
    *,
    period: str,
    windows: Iterable[str] = DEFAULT_CHANGE_WINDOWS,
) -> dict[str, Any]:
    """Compute exact Decimal OI deltas across aligned observed bars.

    Keeps base-asset contracts (`sum_open_interest`) strictly separate from
    quote USDT notional (`sum_open_interest_value`). Never synthesizes missing
    bars (e.g., omitted Binance zero-trade periods) or treats price changes as
    OI changes.
    """
    period_ms = _validate_period(period)
    by_end: dict[int, dict[str, Any]] = {}
    for r in rows or ():
        if not isinstance(r, dict):
            continue
        end_ms = r.get("bar_end_ms") if type(r.get("bar_end_ms")) is int else r.get("timestamp")
        if type(end_ms) is not int:
            continue
        raw_base = r.get("sum_open_interest_dec")
        if raw_base is None:
            raw_base = r.get("sumOpenInterest")
        if raw_base is None:
            continue
        base_s = _parse_nonneg_decimal_str(raw_base, "sumOpenInterest")
        raw_val = r.get("sum_open_interest_value_dec")
        if raw_val is None and "sumOpenInterestValue" in r:
            raw_val = r.get("sumOpenInterestValue")
        val_s = _parse_nonneg_decimal_str(raw_val, "sumOpenInterestValue", allow_none=True)
        by_end[int(end_ms)] = {
            "bar_end_ms": int(end_ms),
            "bar_start_ms": int(r.get("bar_start_ms") if type(r.get("bar_start_ms")) is int else int(end_ms) - period_ms),
            "base": Decimal(base_s),
            "base_dec": base_s,
            "quote": Decimal(val_s) if val_s is not None else None,
            "quote_dec": val_s,
            "provenance": r.get("provenance"),
            "quality": r.get("quality"),
        }
    if not by_end:
        return {
            "status": "unavailable",
            "reason": "no_observed_oi_bars",
            "period": period,
            "unit_note": UNIT_NOTE_HIST,
            "windows": {},
        }
    latest_end = max(by_end.keys())
    cur = by_end[latest_end]
    win_out: dict[str, Any] = {}
    for label in windows:
        if label not in PERIOD_MS:
            win_out[label] = {"status": "unavailable", "reason": "unsupported_window"}
            continue
        w_ms = PERIOD_MS[label]
        if w_ms < period_ms or w_ms % period_ms != 0:
            win_out[label] = {
                "status": "unavailable",
                "reason": "window_finer_than_or_misaligned_with_period",
                "period": period,
            }
            continue
        target_end = latest_end - w_ms
        prev = by_end.get(target_end)
        if prev is None:
            win_out[label] = {
                "status": "unavailable",
                "reason": "missing_aligned_bar",
                "expected_prior_bar_end_ms": target_end,
                "latest_bar_end_ms": latest_end,
            }
            continue
        base_abs = cur["base"] - prev["base"]
        base_pct = (base_abs / prev["base"] * Decimal(100)) if prev["base"] > 0 else None
        if cur["quote"] is not None and prev["quote"] is not None:
            quote_abs = cur["quote"] - prev["quote"]
            quote_pct = (quote_abs / prev["quote"] * Decimal(100)) if prev["quote"] > 0 else None
            quote_status = "measured"
        else:
            quote_abs = None
            quote_pct = None
            quote_status = "unavailable"
        # Check whether every intermediate bar in the window was observed (disclose gaps explicitly!)
        steps = w_ms // period_ms
        expected_ends = [latest_end - i * period_ms for i in range(steps + 1)]
        missing_intermediate = [t for t in expected_ends if t not in by_end]
        win_out[label] = {
            "status": "ok",
            "period": period,
            "steps": steps,
            "prior_bar_end_ms": target_end,
            "latest_bar_end_ms": latest_end,
            "missing_intermediate_bars": len(missing_intermediate),
            "base_units": {
                "unit": "base_asset_contracts",
                "prior_dec": prev["base_dec"],
                "latest_dec": cur["base_dec"],
                "delta_abs_dec": str(base_abs),
                "delta_pct_dec": str(base_pct) if base_pct is not None else None,
                "delta_pct": float(base_pct) if base_pct is not None else None,
            },
            "quote_notional": {
                "status": quote_status,
                "unit": "quote_usdt_notional",
                "prior_dec": prev["quote_dec"],
                "latest_dec": cur["quote_dec"],
                "delta_abs_dec": str(quote_abs) if quote_abs is not None else None,
                "delta_pct_dec": str(quote_pct) if quote_pct is not None else None,
                "delta_pct": float(quote_pct) if quote_pct is not None else None,
            },
            "unit_note": UNIT_NOTE_HIST,
        }
    return {
        "status": "ok",
        "period": period,
        "latest_bar_start_ms": cur["bar_start_ms"],
        "latest_bar_end_ms": cur["bar_end_ms"],
        "latest_sum_open_interest_dec": cur["base_dec"],
        "latest_sum_open_interest_value_dec": cur["quote_dec"],
        "rows_considered": len(by_end),
        "unit_note": UNIT_NOTE_HIST,
        "windows": win_out,
    }


def _percentile(sorted_vals: list[int], q: float) -> int | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return int(round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac))


class OiCache:
    """SQLite WAL-backed local OI cache with shared pacing, budget, and in-flight dedup."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        transport: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        shared_bandwidth_ledger: se.DailyBandwidthLedger | None = None,
        shared_ledger: acq.SharedLedger | None = None,
        budget_producer: str = "research_rest",
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        futures_data_cap_5m: int = DEFAULT_FUTURES_DATA_CAP_5M,
        future_skew_ms: int = DEFAULT_FUTURE_SKEW_MS,
        timeout_s: float = 15.0,
        clock_ms: Callable[[], int] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        busy_timeout_ms: int = 5_000,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._transport = transport
        self.shared_bandwidth_ledger = shared_bandwidth_ledger
        self.shared_ledger = shared_ledger
        self.budget_producer = str(budget_producer or "research_rest")
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.futures_data_cap_5m = max(1, int(futures_data_cap_5m))
        self.future_skew_ms = max(0, int(future_skew_ms))
        self.timeout_s = max(1.0, float(timeout_s))
        self._clock_ms = clock_ms if callable(clock_ms) else (lambda: int(time.time() * 1000))
        self._sleep = sleep_fn if callable(sleep_fn) else time.sleep
        self._busy_timeout_ms = max(500, int(busy_timeout_ms))

        self._rate_lock = threading.Lock()
        self._last_req_ms = 0
        self._req_window_5m: deque[int] = deque()
        self._cooldown_until_ms = 0
        self._cooldown_reason: str | None = None

        self._inflight_lock = threading.Lock()
        self._inflight: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.inflight_dedup_hits = 0

        self._session_lock = threading.Lock()
        self._session = None

        self._init_schema()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=self._busy_timeout_ms / 1000.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms};")
        return conn

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS oi_hist_rows (
                    symbol TEXT NOT NULL,
                    period TEXT NOT NULL,
                    bar_start_ms INTEGER NOT NULL,
                    bar_end_ms INTEGER NOT NULL,
                    sum_open_interest_dec TEXT NOT NULL,
                    sum_open_interest_value_dec TEXT,
                    cmc_circulating_supply_dec TEXT,
                    unit_note TEXT NOT NULL,
                    raw_ts_ms INTEGER NOT NULL,
                    fetched_ms INTEGER NOT NULL,
                    available_ms INTEGER NOT NULL,
                    provenance TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    prior_value_json TEXT,
                    source TEXT NOT NULL,
                    quality TEXT NOT NULL,
                    PRIMARY KEY (symbol, period, bar_start_ms)
                );
                CREATE INDEX IF NOT EXISTS idx_oi_hist_sym_per_end
                    ON oi_hist_rows(symbol, period, bar_end_ms);
                CREATE INDEX IF NOT EXISTS idx_oi_hist_avail
                    ON oi_hist_rows(symbol, period, available_ms);
                CREATE TABLE IF NOT EXISTS oi_sync_state (
                    symbol TEXT NOT NULL,
                    period TEXT NOT NULL,
                    last_bar_end_ms INTEGER,
                    last_attempt_ms INTEGER,
                    last_success_ms INTEGER,
                    status TEXT NOT NULL,
                    last_error TEXT,
                    backoff_until_ms INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (symbol, period)
                );
                CREATE TABLE IF NOT EXISTS oi_live_snapshots (
                    symbol TEXT PRIMARY KEY,
                    open_interest_dec TEXT NOT NULL,
                    exchange_time_ms INTEGER NOT NULL,
                    fetched_ms INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    unit_note TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oi_sync_telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms INTEGER NOT NULL,
                    endpoint TEXT NOT NULL,
                    symbol TEXT,
                    period TEXT,
                    http_status INTEGER,
                    req_header_bytes INTEGER,
                    resp_header_bytes INTEGER,
                    wire_body_bytes INTEGER,
                    decoded_body_bytes INTEGER,
                    elapsed_ms REAL,
                    x_mbx_used_weight_1m INTEGER,
                    rows_received INTEGER,
                    error_kind TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_oi_tel_ts ON oi_sync_telemetry(ts_ms);
                """
            )
            conn.commit()

    def close(self) -> None:
        with self._session_lock:
            if self._session is not None:
                try:
                    self._session.close()
                except Exception:
                    pass
                self._session = None

    def _get_session(self):
        with self._session_lock:
            if self._session is None:
                import requests
                s = requests.Session()
                s.trust_env = False
                s.headers.update({"Accept-Encoding": "gzip", "Connection": "keep-alive"})
                self._session = s
            return self._session

    def _default_transport(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """Persistent keep-alive + gzip transport measuring real wire bytes & headers."""
        import requests
        session = self._get_session()
        req = session.prepare_request(
            requests.Request("GET", BINANCE_FAPI_BASE + path, params=params)
        )
        req_b = _request_app_bytes(req.method or "GET", req.path_url or path, dict(req.headers or {}))
        t0 = time.perf_counter()
        resp = session.send(req, timeout=(5, self.timeout_s), allow_redirects=False, stream=True)
        try:
            enc = str(resp.headers.get("Content-Encoding") or "identity").lower()
            hdr_b = _response_header_bytes(dict(resp.headers or {}))
            raw_chunks: list[bytes] = []
            wire_b = 0
            truncated = False
            for chunk in resp.raw.stream(16384, decode_content=False):
                if not chunk:
                    break
                wire_b += len(chunk)
                if wire_b > DEFAULT_RESPONSE_CAP_BYTES:
                    truncated = True
                    break
                raw_chunks.append(chunk)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            raw_wire = b"".join(raw_chunks)
            if truncated:
                return {
                    "status": resp.status_code,
                    "headers": dict(resp.headers or {}),
                    "data": None,
                    "req_header_bytes": req_b,
                    "resp_header_bytes": hdr_b,
                    "wire_body_bytes": wire_b,
                    "decoded_body_bytes": None,
                    "elapsed_ms": elapsed_ms,
                    "error_kind": "response_cap_exceeded",
                }
            if enc == "gzip" and raw_wire:
                decoded = gzip.decompress(raw_wire)
            elif enc == "identity":
                decoded = raw_wire
            else:
                decoded = raw_wire
            parsed = None
            err_kind = None
            if decoded:
                try:
                    parsed = json.loads(decoded.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    parsed = None
                    err_kind = "invalid_json"
            return {
                "status": int(resp.status_code),
                "headers": dict(resp.headers or {}),
                "data": parsed,
                "req_header_bytes": req_b,
                "resp_header_bytes": hdr_b,
                "wire_body_bytes": wire_b,
                "decoded_body_bytes": len(decoded),
                "elapsed_ms": elapsed_ms,
                "error_kind": err_kind,
            }
        finally:
            resp.close()

    def _record_telemetry(
        self,
        *,
        ts_ms: int,
        endpoint: str,
        symbol: str | None,
        period: str | None,
        http_status: int | None,
        req_header_bytes: int | None,
        resp_header_bytes: int | None,
        wire_body_bytes: int | None,
        decoded_body_bytes: int | None,
        elapsed_ms: float | None,
        used_weight_1m: int | None,
        rows_received: int | None,
        error_kind: str | None,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO oi_sync_telemetry (
                    ts_ms, endpoint, symbol, period, http_status,
                    req_header_bytes, resp_header_bytes, wire_body_bytes,
                    decoded_body_bytes, elapsed_ms, x_mbx_used_weight_1m,
                    rows_received, error_kind
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts_ms, endpoint, symbol, period, http_status,
                    req_header_bytes, resp_header_bytes, wire_body_bytes,
                    decoded_body_bytes, elapsed_ms, used_weight_1m,
                    rows_received, error_kind,
                ),
            )
            conn.commit()

    def _dispatch_with_guards(
        self,
        path: str,
        params: dict[str, Any],
        *,
        symbol: str,
        period: str | None,
        priority: str = "normal",
        now_ms: int | None = None,
        max_wait_s: float = 0.0,
    ) -> dict[str, Any]:
        """Single pacing, budget, cooldown, and in-flight deduplication gate."""
        dedup_key = (path, symbol, period or "live")
        is_leader = False
        with self._inflight_lock:
            slot = self._inflight.get(dedup_key)
            if slot is not None:
                self.inflight_dedup_hits += 1
            else:
                slot = {"ev": threading.Event(), "res": None, "err": None}
                self._inflight[dedup_key] = slot
                is_leader = True
        if not is_leader:
            if not slot["ev"].wait(timeout=max(5.0, self.timeout_s + 5.0)):
                return {"ok": False, "status": "timeout", "error": "inflight_wait_timeout"}
            if slot["err"] is not None:
                return {"ok": False, "status": "error", "error": str(slot["err"])}
            return copy.deepcopy(slot["res"])

        try:
            res = self._execute_guarded(
                path, params, symbol=symbol, period=period, priority=priority,
                now_ms=now_ms, max_wait_s=max_wait_s,
            )
            slot["res"] = res
            return copy.deepcopy(res)
        except BaseException as exc:
            slot["err"] = exc
            return {"ok": False, "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        finally:
            with self._inflight_lock:
                self._inflight.pop(dedup_key, None)
            slot["ev"].set()

    def _execute_guarded(
        self,
        path: str,
        params: dict[str, Any],
        *,
        symbol: str,
        period: str | None,
        priority: str,
        now_ms: int | None,
        max_wait_s: float,
    ) -> dict[str, Any]:
        eff_now = self._clock_ms() if now_ms is None else int(now_ms)
        # Reserve the next pacing slot atomically under _rate_lock so concurrent
        # threads for different symbols cannot burst past min_interval_s or cap.
        with self._rate_lock:
            if self._cooldown_until_ms > eff_now:
                return {
                    "ok": False,
                    "status": "rate_limited",
                    "retry_after_ms": self._cooldown_until_ms - eff_now,
                    "error": self._cooldown_reason or "cooldown_active",
                }
            cutoff_5m = eff_now - 300_000
            while self._req_window_5m and self._req_window_5m[0] <= cutoff_5m:
                self._req_window_5m.popleft()
            if path == OI_HIST_PATH and len(self._req_window_5m) >= self.futures_data_cap_5m:
                return {
                    "ok": False,
                    "status": "rate_limited",
                    "retry_after_ms": max(1000, self._req_window_5m[0] + 300_000 - eff_now),
                    "error": "local_futures_data_5m_cap_reached",
                }
            wait_ms = 0
            if self._last_req_ms > 0 and self.min_interval_s > 0:
                min_gap_ms = int(self.min_interval_s * 1000)
                rem = (self._last_req_ms + min_gap_ms) - eff_now
                if rem > 0:
                    if rem > int(max_wait_s * 1000):
                        return {
                            "ok": False,
                            "status": "paced",
                            "retry_after_ms": rem,
                            "error": f"min_interval_pacing:{rem}ms",
                        }
                    wait_ms = rem
            target_ms = eff_now + wait_ms
            self._last_req_ms = target_ms
            if path == OI_HIST_PATH:
                self._req_window_5m.append(target_ms)
        if wait_ms > 0:
            self._sleep(wait_ms / 1000.0)
            eff_now = self._clock_ms() if now_ms is None else int(now_ms) + wait_ms

        # 2. Optional SharedLedger reservation (domain rate/attempt authority)
        ledger_domain = acq.ENDPOINT_DOMAIN.get(path, "binance_futures_data")
        ledger_rid = None
        if self.shared_ledger is not None:
            try:
                self.shared_ledger.check_stopped(priority=priority)
                ledger_rid, delay = self.shared_ledger.try_reserve_domain(ledger_domain, 1, path)
                if ledger_rid is None:
                    return {
                        "ok": False,
                        "status": "rate_limited",
                        "retry_after_ms": int((delay or 1.0) * 1000),
                        "error": f"shared_ledger_headroom:{ledger_domain}",
                    }
            except Exception as exc:
                return {"ok": False, "status": "budget_exhausted", "error": str(exc)}

        # 3. Shared DailyBandwidthLedger atomic reservation (bytes authority)
        bw_res = None
        reserve_bytes = DEFAULT_REQUEST_RESERVE_BYTES + (65_536 if path == OI_HIST_PATH else 4096)
        if self.shared_bandwidth_ledger is not None:
            try:
                bw_res = self.shared_bandwidth_ledger.reserve_budget(
                    self.budget_producer,
                    reserve_bytes,
                    priority=priority,
                    now_ms=eff_now,
                    endpoint=path,
                )
            except se.BudgetRestrictedError as exc:
                if self.shared_ledger is not None and ledger_rid is not None:
                    self.shared_ledger.finish_domain(ledger_domain, ledger_rid)
                return {
                    "ok": False,
                    "status": "budget_exhausted",
                    "error": str(exc),
                }

        tx_fn = self._transport or self._default_transport
        dispatched = True
        failed = False
        req_b = None
        hdr_b = None
        wire_b = None
        dec_b = None
        http_status = None
        used_w = None
        elapsed_ms = None
        err_kind = None
        retry_after_s = None
        denied = False
        hard_stop = None
        stop_reason = None
        resp_obj = None
        try:
            resp_obj = tx_fn(path, dict(params))
            http_status = int(resp_obj.get("status") or 0)
            headers = resp_obj.get("headers") or {}
            req_b = resp_obj.get("req_header_bytes")
            hdr_b = resp_obj.get("resp_header_bytes")
            wire_b = resp_obj.get("wire_body_bytes")
            dec_b = resp_obj.get("decoded_body_bytes")
            elapsed_ms = resp_obj.get("elapsed_ms")
            err_kind = resp_obj.get("error_kind")
            uw_hdr = next((v for k, v in headers.items() if str(k).lower() == "x-mbx-used-weight-1m"), None)
            if uw_hdr is not None and str(uw_hdr).isdigit():
                used_w = int(uw_hdr)

            if http_status in (429, 418):
                failed = True
                denied = True
                retry_after_s = _parse_retry_after_s(headers, 60.0 if http_status == 429 else 300.0)
                hard_stop = (http_status == 418)
                stop_reason = f"HTTP {http_status} on {path} (retry_after_s={retry_after_s})"
                with self._rate_lock:
                    self._cooldown_until_ms = max(self._cooldown_until_ms, eff_now + int(retry_after_s * 1000))
                    self._cooldown_reason = stop_reason
                return {
                    "ok": False,
                    "status": "rate_limited",
                    "http_status": http_status,
                    "retry_after_ms": int(retry_after_s * 1000),
                    "req_header_bytes": req_b,
                    "resp_header_bytes": hdr_b,
                    "wire_body_bytes": wire_b,
                    "decoded_body_bytes": dec_b,
                    "error": stop_reason,
                }
            data = resp_obj.get("data")
            if not (200 <= http_status < 300):
                failed = True
                code = data.get("code") if isinstance(data, dict) else None
                msg = str(data.get("msg") or "") if isinstance(data, dict) else ""
                if http_status == 400 and (code == -1121 or "invalid symbol" in msg.lower()):
                    return {
                        "ok": False,
                        "status": "delisted",
                        "http_status": http_status,
                        "req_header_bytes": req_b,
                        "resp_header_bytes": hdr_b,
                        "wire_body_bytes": wire_b,
                        "decoded_body_bytes": dec_b,
                        "error": f"binance_code={code}:{msg[:120]}",
                    }
                return {
                    "ok": False,
                    "status": "error",
                    "http_status": http_status,
                    "req_header_bytes": req_b,
                    "resp_header_bytes": hdr_b,
                    "wire_body_bytes": wire_b,
                    "decoded_body_bytes": dec_b,
                    "error": f"http_{http_status}:{msg[:120]}",
                }
            if err_kind:
                failed = True
                return {
                    "ok": False,
                    "status": "error",
                    "http_status": http_status,
                    "req_header_bytes": req_b,
                    "resp_header_bytes": hdr_b,
                    "wire_body_bytes": wire_b,
                    "decoded_body_bytes": dec_b,
                    "error": err_kind,
                }
            rows_cnt = len(data) if isinstance(data, list) else (1 if isinstance(data, dict) else 0)
            return {
                "ok": True,
                "status": "ok",
                "http_status": http_status,
                "data": data,
                "rows_received": rows_cnt,
                "req_header_bytes": req_b,
                "resp_header_bytes": hdr_b,
                "wire_body_bytes": wire_b,
                "decoded_body_bytes": dec_b,
                "elapsed_ms": elapsed_ms,
                "x_mbx_used_weight_1m": used_w,
            }
        except Exception as exc:
            failed = True
            err_kind = f"transport_{type(exc).__name__}"
            return {"ok": False, "status": "error", "error": f"{err_kind}: {exc}"}
        finally:
            self._record_telemetry(
                ts_ms=eff_now,
                endpoint=path,
                symbol=symbol,
                period=period,
                http_status=http_status,
                req_header_bytes=req_b,
                resp_header_bytes=hdr_b,
                wire_body_bytes=wire_b,
                decoded_body_bytes=dec_b,
                elapsed_ms=elapsed_ms,
                used_weight_1m=used_w,
                rows_received=(
                    len(resp_obj.get("data"))
                    if isinstance(resp_obj, dict) and isinstance(resp_obj.get("data"), list)
                    else (1 if isinstance(resp_obj, dict) and isinstance(resp_obj.get("data"), dict) and http_status == 200 else None)
                ),
                error_kind=err_kind or ("http_error" if failed and http_status else None),
            )
            if self.shared_ledger is not None and ledger_rid is not None:
                try:
                    self.shared_ledger.finish_domain(
                        ledger_domain, ledger_rid,
                        observed_weight=used_w if path == OI_LIVE_PATH else None,
                        denied=denied, stop_reason=stop_reason,
                        retry_after_s=retry_after_s, hard_stop=hard_stop,
                    )
                except Exception:
                    pass
            if bw_res is not None and self.shared_bandwidth_ledger is not None:
                try:
                    self.shared_bandwidth_ledger.reconcile_reservation(
                        bw_res["reservation_id"],
                        bytes_rx=(wire_b if type(wire_b) is int else None),
                        bytes_tx=(req_b if type(req_b) is int else None),
                        failed=failed,
                        protocol_overhead_bytes=(hdr_b if type(hdr_b) is int else 0),
                        now_ms=eff_now,
                        release_only=not dispatched,
                        transport="rest",
                        component=self.budget_producer,
                        symbol=symbol,
                        endpoint=path,
                        http_status=http_status,
                        request_weight=(1 if path == OI_LIVE_PATH else 0),
                        error_kind=err_kind,
                    )
                except Exception:
                    pass

    def _get_sync_state(self, symbol: str, period: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT last_bar_end_ms, last_attempt_ms, last_success_ms, status, "
                "last_error, backoff_until_ms, consecutive_failures "
                "FROM oi_sync_state WHERE symbol=? AND period=?",
                (symbol, period),
            ).fetchone()
        if row is None:
            return None
        return {
            "symbol": symbol,
            "period": period,
            "last_bar_end_ms": row[0],
            "last_attempt_ms": row[1],
            "last_success_ms": row[2],
            "status": row[3],
            "last_error": row[4],
            "backoff_until_ms": int(row[5] or 0),
            "consecutive_failures": int(row[6] or 0),
        }

    def _update_sync_state(
        self,
        symbol: str,
        period: str,
        *,
        last_bar_end_ms: int | None = None,
        last_attempt_ms: int,
        last_success_ms: int | None = None,
        status: str,
        last_error: str | None = None,
        backoff_until_ms: int = 0,
        consecutive_failures: int = 0,
    ) -> None:
        with self._conn() as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                prev = conn.execute(
                    "SELECT last_bar_end_ms, last_success_ms FROM oi_sync_state WHERE symbol=? AND period=?",
                    (symbol, period),
                ).fetchone()
                prev_end = prev[0] if prev else None
                prev_ok = prev[1] if prev else None
                eff_end = prev_end if last_bar_end_ms is None else max(int(prev_end or 0), int(last_bar_end_ms))
                eff_ok = prev_ok if last_success_ms is None else max(int(prev_ok or 0), int(last_success_ms))
                conn.execute(
                    """
                    INSERT INTO oi_sync_state (
                        symbol, period, last_bar_end_ms, last_attempt_ms, last_success_ms,
                        status, last_error, backoff_until_ms, consecutive_failures
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, period) DO UPDATE SET
                        last_bar_end_ms=excluded.last_bar_end_ms,
                        last_attempt_ms=excluded.last_attempt_ms,
                        last_success_ms=excluded.last_success_ms,
                        status=excluded.status,
                        last_error=excluded.last_error,
                        backoff_until_ms=excluded.backoff_until_ms,
                        consecutive_failures=excluded.consecutive_failures
                    """,
                    (
                        symbol, period, eff_end, int(last_attempt_ms), eff_ok,
                        str(status), (str(last_error)[:200] if last_error else None),
                        int(backoff_until_ms), int(consecutive_failures),
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def store_hist_rows(
        self,
        symbol: str,
        period: str,
        raw_rows: Iterable[dict[str, Any]],
        *,
        fetched_ms: int | None = None,
        source: str = "binance_fapi_openInterestHist",
    ) -> dict[str, Any]:
        """Persist validated openInterestHist rows with exact decimals & revision provenance."""
        sym = _validate_symbol(symbol)
        period_ms = _validate_period(period)
        now = self._clock_ms() if fetched_ms is None else int(fetched_ms)
        inserted = 0
        unchanged = 0
        revised = 0
        rejected_future = 0
        rejected_invalid = 0
        max_end_seen: int | None = None

        with self._conn() as conn:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                for raw in raw_rows or ():
                    if not isinstance(raw, dict):
                        rejected_invalid += 1
                        continue
                    if raw.get("symbol", sym) != sym:
                        rejected_invalid += 1
                        continue
                    ts = raw.get("timestamp")
                    if type(ts) is not int or ts <= 0:
                        rejected_invalid += 1
                        continue
                    # Verified 2026-12-31 Binance schema.yaml: openInterestHist.timestamp is PERIOD END (ms).
                    bar_end_ms = int(ts)
                    bar_start_ms = bar_end_ms - period_ms
                    if bar_end_ms > now + self.future_skew_ms:
                        rejected_future += 1
                        continue
                    try:
                        base_dec = _parse_nonneg_decimal_str(raw.get("sumOpenInterest"), "sumOpenInterest")
                        val_dec = _parse_nonneg_decimal_str(raw.get("sumOpenInterestValue"), "sumOpenInterestValue", allow_none=True)
                        cmc_dec = _parse_nonneg_decimal_str(raw.get("CMCCirculatingSupply"), "CMCCirculatingSupply", allow_none=True)
                    except OiCacheError:
                        rejected_invalid += 1
                        continue

                    if max_end_seen is None or bar_end_ms > max_end_seen:
                        max_end_seen = bar_end_ms

                    # Distinguish near-real-time recorded rows from historical backfill!
                    provenance = "live_recorded" if (now - bar_end_ms) <= 2 * period_ms else "backfill"
                    existing = conn.execute(
                        "SELECT sum_open_interest_dec, sum_open_interest_value_dec, revision, prior_value_json "
                        "FROM oi_hist_rows WHERE symbol=? AND period=? AND bar_start_ms=?",
                        (sym, period, bar_start_ms),
                    ).fetchone()
                    if existing is None:
                        conn.execute(
                            """
                            INSERT INTO oi_hist_rows (
                                symbol, period, bar_start_ms, bar_end_ms,
                                sum_open_interest_dec, sum_open_interest_value_dec, cmc_circulating_supply_dec,
                                unit_note, raw_ts_ms, fetched_ms, available_ms, provenance,
                                revision, prior_value_json, source, quality
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, 'ok')
                            """,
                            (
                                sym, period, bar_start_ms, bar_end_ms,
                                base_dec, val_dec, cmc_dec, UNIT_NOTE_HIST,
                                bar_end_ms, now, now, provenance, source,
                            ),
                        )
                        inserted += 1
                    else:
                        old_base, old_val, old_rev, old_prior = existing
                        if _decimals_equal(old_base, base_dec) and _decimals_equal(old_val, val_dec):
                            unchanged += 1
                        else:
                            prior_list = []
                            if old_prior:
                                try:
                                    prior_list = json.loads(old_prior)
                                    if not isinstance(prior_list, list):
                                        prior_list = []
                                except ValueError:
                                    prior_list = []
                            prior_list.append({
                                "revision": int(old_rev),
                                "sum_open_interest_dec": old_base,
                                "sum_open_interest_value_dec": old_val,
                                "superseded_at_ms": now,
                            })
                            conn.execute(
                                """
                                UPDATE oi_hist_rows
                                SET sum_open_interest_dec=?, sum_open_interest_value_dec=?,
                                    cmc_circulating_supply_dec=COALESCE(?, cmc_circulating_supply_dec),
                                    fetched_ms=?, available_ms=?, provenance=?,
                                    revision=?, prior_value_json=?, quality='revised'
                                WHERE symbol=? AND period=? AND bar_start_ms=?
                                """,
                                (
                                    base_dec, val_dec, cmc_dec,
                                    now, now, provenance,
                                    int(old_rev) + 1, json.dumps(prior_list[-8:], separators=(",", ":")),
                                    sym, period, bar_start_ms,
                                ),
                            )
                            revised += 1
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        return {
            "inserted": inserted,
            "unchanged": unchanged,
            "revised": revised,
            "rejected_future": rejected_future,
            "rejected_invalid": rejected_invalid,
            "max_bar_end_ms": max_end_seen,
        }

    def store_live_snapshot(
        self,
        symbol: str,
        raw: dict[str, Any],
        *,
        fetched_ms: int | None = None,
        source: str = "binance_fapi_openInterest",
    ) -> dict[str, Any]:
        """Persist a single /fapi/v1/openInterest snapshot separately from historical bars."""
        sym = _validate_symbol(symbol)
        now = self._clock_ms() if fetched_ms is None else int(fetched_ms)
        if not isinstance(raw, dict) or raw.get("symbol", sym) != sym:
            raise OiCacheError("invalid live OI snapshot payload")
        ex_time = raw.get("time")
        if type(ex_time) is not int or ex_time <= 0:
            raise OiCacheError("missing live OI snapshot exchange time")
        if ex_time > now + self.future_skew_ms:
            raise OiCacheError("live OI snapshot timestamp is in the future")
        oi_dec = _parse_nonneg_decimal_str(raw.get("openInterest"), "openInterest")
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO oi_live_snapshots (
                    symbol, open_interest_dec, exchange_time_ms, fetched_ms, source, unit_note
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    open_interest_dec=excluded.open_interest_dec,
                    exchange_time_ms=excluded.exchange_time_ms,
                    fetched_ms=excluded.fetched_ms,
                    source=excluded.source,
                    unit_note=excluded.unit_note
                """,
                (sym, oi_dec, int(ex_time), now, source, UNIT_NOTE_LIVE),
            )
            conn.commit()
        return {
            "symbol": sym,
            "openInterest": oi_dec,
            "open_interest_dec": oi_dec,
            "time": int(ex_time),
            "exchange_time_ms": int(ex_time),
            "fetched_ms": now,
            "source": source,
            "unit_note": UNIT_NOTE_LIVE,
        }

    def sync_symbol_history(
        self,
        symbol: str,
        period: str = "15m",
        *,
        limit: int = MAX_LIMIT,
        start_ms: int | None = None,
        end_ms: int | None = None,
        max_pages: int = 10,
        priority: str = "normal",
        now_ms: int | None = None,
        max_wait_s: float = 0.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Incrementally catch up openInterestHist for one (symbol, period) across pages & 30d boundary."""
        sym = _validate_symbol(symbol)
        period_ms = _validate_period(period)
        now = self._clock_ms() if now_ms is None else int(now_ms)
        eff_end = now if end_ms is None else min(int(end_ms), now)
        page_lim = min(MAX_LIMIT, max(1, int(limit)))
        retention_floor = max(0, now - RETENTION_MS)

        state = self._get_sync_state(sym, period)
        if not force and state is not None and state["backoff_until_ms"] > now:
            return {
                "status": state["status"],
                "symbol": sym,
                "period": period,
                "skipped": True,
                "reason": "backoff_active",
                "backoff_until_ms": state["backoff_until_ms"],
                "requests": 0,
                "bytes_wire": 0,
            }

        clamped_to_retention = False
        if start_ms is not None:
            cursor = int(start_ms)
        elif state is not None and state["last_bar_end_ms"] is not None:
            cursor = int(state["last_bar_end_ms"]) + 1
        else:
            cursor = max(retention_floor, eff_end - page_lim * period_ms)

        if cursor < retention_floor:
            cursor = retention_floor
            clamped_to_retention = True

        pages = 0
        total_inserted = 0
        total_unchanged = 0
        total_revised = 0
        total_rejected_future = 0
        total_rejected_invalid = 0
        total_wire_bytes = 0
        total_hdr_bytes = 0
        max_end = state["last_bar_end_ms"] if state else None
        final_status = "empty"
        last_err = None
        retry_after_ms = None

        while cursor <= eff_end and pages < max(1, int(max_pages)):
            params = {
                "symbol": sym,
                "period": period,
                "limit": page_lim,
                "startTime": cursor,
                "endTime": eff_end,
            }
            resp = self._dispatch_with_guards(
                OI_HIST_PATH, params, symbol=sym, period=period,
                priority=priority, now_ms=now, max_wait_s=max_wait_s,
            )
            pages += 1
            total_wire_bytes += int(resp.get("wire_body_bytes") or 0) + int(resp.get("req_header_bytes") or 0)
            total_hdr_bytes += int(resp.get("resp_header_bytes") or 0)
            if not resp.get("ok"):
                st = str(resp.get("status") or "error")
                last_err = resp.get("error")
                final_status = st
                fails = (state["consecutive_failures"] if state else 0) + 1
                if st == "delisted":
                    backoff = now + DEFAULT_DELISTED_BACKOFF_MS
                elif st == "rate_limited":
                    retry_after_ms = int(resp.get("retry_after_ms") or 60_000)
                    backoff = now + retry_after_ms
                elif st == "paced":
                    backoff = 0
                else:
                    backoff = now + min(3_600_000, DEFAULT_ERROR_BACKOFF_MS * (2 ** min(fails - 1, 6)))
                if st != "paced":
                    self._update_sync_state(
                        sym, period,
                        last_bar_end_ms=max_end,
                        last_attempt_ms=now,
                        status=st,
                        last_error=last_err,
                        backoff_until_ms=backoff,
                        consecutive_failures=fails,
                    )
                break

            rows = resp.get("data")
            if not isinstance(rows, list):
                final_status = "error"
                last_err = "non_list_openInterestHist_response"
                fails = (state["consecutive_failures"] if state else 0) + 1
                self._update_sync_state(
                    sym, period,
                    last_bar_end_ms=max_end,
                    last_attempt_ms=now,
                    status=final_status,
                    last_error=last_err,
                    backoff_until_ms=now + DEFAULT_ERROR_BACKOFF_MS,
                    consecutive_failures=fails,
                )
                break

            if not rows:
                # Empty / no-new-bar response: never synthesize zero OI!
                if total_inserted == 0 and total_revised == 0 and total_unchanged == 0:
                    final_status = "empty"
                self._update_sync_state(
                    sym, period,
                    last_bar_end_ms=max_end,
                    last_attempt_ms=now,
                    last_success_ms=now,
                    status=final_status,
                    last_error=None,
                    backoff_until_ms=0,
                    consecutive_failures=0,
                )
                break

            stored = self.store_hist_rows(sym, period, rows, fetched_ms=now)
            total_inserted += stored["inserted"]
            total_unchanged += stored["unchanged"]
            total_revised += stored["revised"]
            total_rejected_future += stored["rejected_future"]
            total_rejected_invalid += stored["rejected_invalid"]
            final_status = "ok"
            if stored["max_bar_end_ms"] is not None:
                max_end = max(int(max_end or 0), stored["max_bar_end_ms"])
            self._update_sync_state(
                sym, period,
                last_bar_end_ms=max_end,
                last_attempt_ms=now,
                last_success_ms=now,
                status="ok",
                last_error=None,
                backoff_until_ms=0,
                consecutive_failures=0,
            )

            valid_ts = [int(r["timestamp"]) for r in rows if isinstance(r, dict) and type(r.get("timestamp")) is int]
            if not valid_ts:
                break
            next_cursor = max(valid_ts) + 1
            if next_cursor <= cursor or len(rows) < page_lim:
                break
            cursor = next_cursor

        return {
            "status": final_status,
            "symbol": sym,
            "period": period,
            "skipped": False,
            "clamped_to_30d_retention": clamped_to_retention,
            "requests": pages,
            "inserted": total_inserted,
            "unchanged": total_unchanged,
            "revised": total_revised,
            "rejected_future": total_rejected_future,
            "rejected_invalid": total_rejected_invalid,
            "last_bar_end_ms": max_end,
            "bytes_wire_plus_req": total_wire_bytes,
            "bytes_resp_headers": total_hdr_bytes,
            "retry_after_ms": retry_after_ms,
            "error": last_err,
        }

    def get_live_snapshot(
        self,
        symbol: str,
        *,
        max_age_ms: int = DEFAULT_LIVE_TTL_MS,
        as_of_ms: int | None = None,
    ) -> dict[str, Any] | None:
        """Read a cached live OI snapshot if present, non-future, and within max_age_ms."""
        sym = _validate_symbol(symbol)
        ref_ms = self._clock_ms() if as_of_ms is None else int(as_of_ms)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT open_interest_dec, exchange_time_ms, fetched_ms, source, unit_note "
                "FROM oi_live_snapshots WHERE symbol=?",
                (sym,),
            ).fetchone()
        if row is None:
            return None
        ex_ms = int(row[1])
        fetched = int(row[2])
        if ex_ms > ref_ms or fetched > ref_ms:
            return None
        age = ref_ms - fetched
        if age > max(0, int(max_age_ms)):
            return None
        return {
            "symbol": sym,
            "openInterest": row[0],
            "open_interest_dec": row[0],
            "time": ex_ms,
            "exchange_time_ms": ex_ms,
            "fetched_ms": fetched,
            "age_ms": age,
            "source": row[3],
            "unit_note": row[4],
        }

    def sync_live_snapshot(
        self,
        symbol: str,
        *,
        ttl_ms: int = DEFAULT_LIVE_TTL_MS,
        priority: str = "normal",
        now_ms: int | None = None,
        max_wait_s: float = 0.0,
    ) -> dict[str, Any]:
        """Short-TTL cached /fapi/v1/openInterest snapshot (never conflated with history)."""
        sym = _validate_symbol(symbol)
        now = self._clock_ms() if now_ms is None else int(now_ms)
        with self._conn() as conn:
            row = conn.execute(
                "SELECT open_interest_dec, exchange_time_ms, fetched_ms, source, unit_note "
                "FROM oi_live_snapshots WHERE symbol=?",
                (sym,),
            ).fetchone()
        if row is not None and 0 <= now - int(row[2]) <= max(0, int(ttl_ms)):
            return {
                "status": "ok",
                "from_cache": True,
                "symbol": sym,
                "openInterest": row[0],
                "open_interest_dec": row[0],
                "time": int(row[1]),
                "exchange_time_ms": int(row[1]),
                "fetched_ms": int(row[2]),
                "age_ms": now - int(row[2]),
                "source": row[3],
                "unit_note": row[4],
            }
        resp = self._dispatch_with_guards(
            OI_LIVE_PATH, {"symbol": sym}, symbol=sym, period="live",
            priority=priority, now_ms=now, max_wait_s=max_wait_s,
        )
        if not resp.get("ok"):
            return {
                "status": str(resp.get("status") or "error"),
                "from_cache": False,
                "symbol": sym,
                "error": resp.get("error"),
                "cached_fallback": (
                    {
                        "open_interest_dec": row[0],
                        "exchange_time_ms": int(row[1]),
                        "fetched_ms": int(row[2]),
                        "age_ms": max(0, now - int(row[2])),
                    }
                    if row is not None else None
                ),
            }
        try:
            stored = self.store_live_snapshot(sym, resp.get("data"), fetched_ms=now)
        except OiCacheError as exc:
            return {"status": "error", "from_cache": False, "symbol": sym, "error": str(exc)}
        return {"status": "ok", "from_cache": False, "age_ms": 0, **stored}

    def sync_oi_batch(
        self,
        symbols: Iterable[str],
        period: str = "15m",
        *,
        max_requests: int = 20,
        max_bytes: int | None = None,
        max_age_ms: int | None = None,
        priority: str = "normal",
        now_ms: int | None = None,
        max_wait_s: float = 0.0,
    ) -> dict[str, Any]:
        """Progressive budgeted batch updater — never blocks C01-C05 on full 517-symbol sweep."""
        period_ms = _validate_period(period)
        now = self._clock_ms() if now_ms is None else int(now_ms)
        fresh_threshold = int(max_age_ms) if max_age_ms is not None else period_ms
        uniq_syms = list(dict.fromkeys(_validate_symbol(s) for s in symbols))

        candidates: list[tuple[int, str]] = []
        skipped_fresh = 0
        skipped_backoff = 0
        for sym in uniq_syms:
            st = self._get_sync_state(sym, period)
            if st is not None and st["backoff_until_ms"] > now:
                skipped_backoff += 1
                continue
            if st is not None and st["last_bar_end_ms"] is not None and (now - st["last_bar_end_ms"]) <= fresh_threshold:
                skipped_fresh += 1
                continue
            sort_key = int(st["last_bar_end_ms"] or 0) if st is not None else -1
            candidates.append((sort_key, sym))
        candidates.sort(key=lambda pair: (pair[0], pair[1]))

        reqs_used = 0
        bytes_used = 0
        results: list[dict[str, Any]] = []
        stopped_reason: str | None = None
        for _, sym in candidates:
            if reqs_used >= max(0, int(max_requests)):
                stopped_reason = "max_requests_reached"
                break
            if max_bytes is not None and bytes_used >= int(max_bytes):
                stopped_reason = "max_bytes_reached"
                break
            res = self.sync_symbol_history(
                sym, period,
                max_pages=max(1, int(max_requests) - reqs_used),
                priority=priority, now_ms=now, max_wait_s=max_wait_s,
            )
            results.append(res)
            reqs_used += int(res.get("requests") or 0)
            bytes_used += int(res.get("bytes_wire_plus_req") or 0) + int(res.get("bytes_resp_headers") or 0)
            if res.get("status") in ("rate_limited", "budget_exhausted", "paced"):
                stopped_reason = str(res["status"])
                break

        return {
            "period": period,
            "requested_symbols": len(uniq_syms),
            "attempted_symbols": len(results),
            "skipped_fresh": skipped_fresh,
            "skipped_backoff": skipped_backoff,
            "remaining_stale_or_unsynced": max(0, len(candidates) - len(results)),
            "requests_used": reqs_used,
            "bytes_used_http_app": bytes_used,
            "stopped_reason": stopped_reason,
            "results": results,
        }

    def query_history(
        self,
        symbol: str,
        period: str,
        *,
        as_of_ms: int | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 100,
        strict_realtime: bool = False,
        stale_after_ms: int | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Point-in-time read from local OI WAL cache; fails closed when unavailable."""
        sym = _validate_symbol(symbol)
        period_ms = _validate_period(period)
        now = self._clock_ms() if now_ms is None else int(now_ms)
        ref_ms = now if as_of_ms is None else int(as_of_ms)
        lim = max(1, min(10_000, int(limit)))
        stale_thresh = int(stale_after_ms) if stale_after_ms is not None else 2 * period_ms

        clauses = ["symbol=?", "period=?"]
        args: list[Any] = [sym, period]
        if as_of_ms is not None:
            clauses.append("bar_end_ms <= ? AND available_ms <= ?")
            args.extend([int(as_of_ms), int(as_of_ms)])
        if start_ms is not None:
            clauses.append("bar_end_ms >= ?")
            args.append(int(start_ms))
        if end_ms is not None:
            clauses.append("bar_end_ms <= ?")
            args.append(int(end_ms))
        if strict_realtime:
            clauses.append("provenance = 'live_recorded'")

        sql = (
            "SELECT bar_start_ms, bar_end_ms, sum_open_interest_dec, sum_open_interest_value_dec, "
            "cmc_circulating_supply_dec, unit_note, raw_ts_ms, fetched_ms, available_ms, "
            "provenance, revision, source, quality "
            f"FROM oi_hist_rows WHERE {' AND '.join(clauses)} "
            "ORDER BY bar_end_ms DESC LIMIT ?"
        )
        args.append(lim)
        with self._conn() as conn:
            raw_rows = conn.execute(sql, args).fetchall()

        state = self._get_sync_state(sym, period)
        if not raw_rows:
            return {
                "status": "unavailable",
                "symbol": sym,
                "period": period,
                "as_of_ms": as_of_ms,
                "rows": [],
                "sync_state": state,
                "reason": "delisted" if (state and state["status"] == "delisted") else "no_point_in_time_rows",
                "unit_note": UNIT_NOTE_HIST,
            }

        raw_rows.reverse()
        rows: list[dict[str, Any]] = []
        has_backfill = False
        for r in raw_rows:
            prov = str(r[9])
            if prov != "live_recorded":
                has_backfill = True
            item = {
                "symbol": sym,
                "period": period,
                "bar_start_ms": int(r[0]),
                "bar_end_ms": int(r[1]),
                "timestamp": int(r[6]),
                "timestamp_convention": "period_end",
                "sumOpenInterest": r[2],
                "sum_open_interest_dec": r[2],
                "sumOpenInterestValue": r[3],
                "sum_open_interest_value_dec": r[3],
                "CMCCirculatingSupply": r[4],
                "unit_note": r[5],
                "fetched_ms": int(r[7]),
                "available_ms": int(r[8]),
                "provenance": prov,
                "as_of_safe": (prov == "live_recorded"),
                "revision": int(r[10]),
                "source": r[11],
                "quality": r[12],
            }
            rows.append(item)
        latest_end = rows[-1]["bar_end_ms"]
        age_ms = max(0, ref_ms - latest_end)
        is_stale = age_ms > stale_thresh
        return {
            "status": "stale" if is_stale else "ok",
            "symbol": sym,
            "period": period,
            "as_of_ms": as_of_ms,
            "row_count": len(rows),
            "first_bar_end_ms": rows[0]["bar_end_ms"],
            "last_bar_end_ms": latest_end,
            "age_ms": age_ms,
            "is_stale": is_stale,
            "contains_backfill_rows": has_backfill,
            "strict_realtime": bool(strict_realtime),
            "sync_state": state,
            "rows": rows,
            "unit_note": UNIT_NOTE_HIST,
        }

    def universe_coverage(
        self,
        symbols: Iterable[str],
        period: str = "15m",
        *,
        as_of_ms: int | None = None,
        fresh_after_ms: int | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Fast local cache screen separating universe coverage from freshness."""
        period_ms = _validate_period(period)
        now = self._clock_ms() if now_ms is None else int(now_ms)
        ref_ms = now if as_of_ms is None else int(as_of_ms)
        fresh_thresh = int(fresh_after_ms) if fresh_after_ms is not None else 2 * period_ms
        uniq_syms = list(dict.fromkeys(_validate_symbol(s) for s in symbols))

        latest_by_sym: dict[str, int] = {}
        states_by_sym: dict[str, str] = {}
        with self._conn() as conn:
            if as_of_ms is not None:
                for sym, max_end in conn.execute(
                    "SELECT symbol, MAX(bar_end_ms) "
                    "FROM oi_hist_rows WHERE period=? AND bar_end_ms<=? AND available_ms<=? "
                    "GROUP BY symbol",
                    (period, int(as_of_ms), int(as_of_ms)),
                ).fetchall():
                    latest_by_sym[str(sym)] = int(max_end)
            else:
                for sym, max_end in conn.execute(
                    "SELECT symbol, MAX(bar_end_ms) "
                    "FROM oi_hist_rows WHERE period=? GROUP BY symbol",
                    (period,),
                ).fetchall():
                    latest_by_sym[str(sym)] = int(max_end)
            for sym, st in conn.execute(
                "SELECT symbol, status FROM oi_sync_state WHERE period=?",
                (period,),
            ).fetchall():
                states_by_sym[str(sym)] = str(st)

        ages: list[int] = []
        fresh = 0
        stale = 0
        delisted = 0
        unavailable = 0
        for sym in uniq_syms:
            if sym in latest_by_sym:
                end_ms = latest_by_sym[sym]
                age = max(0, ref_ms - end_ms)
                ages.append(age)
                if age <= fresh_thresh:
                    fresh += 1
                else:
                    stale += 1
            elif states_by_sym.get(sym) == "delisted":
                delisted += 1
            else:
                unavailable += 1
        ages.sort()
        total = len(uniq_syms)
        covered = fresh + stale
        return {
            "period": period,
            "ref_ms": ref_ms,
            "fresh_threshold_ms": fresh_thresh,
            "universe_count": total,
            "covered_count": covered,
            "fresh_count": fresh,
            "stale_count": stale,
            "delisted_count": delisted,
            "unavailable_count": unavailable,
            "coverage_ratio": round(covered / total, 6) if total else 0.0,
            "fresh_ratio": round(fresh / total, 6) if total else 0.0,
            "age_ms_distribution": {
                "min": ages[0] if ages else None,
                "p50": _percentile(ages, 0.50),
                "p95": _percentile(ages, 0.95),
                "max": ages[-1] if ages else None,
            },
            "note": "Coverage (any retained row) and freshness (age <= threshold) are strictly separate.",
        }

    def telemetry_summary(self, *, since_ms: int | None = None) -> dict[str, Any]:
        with self._conn() as conn:
            if since_ms is not None:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(req_header_bytes),0), COALESCE(SUM(resp_header_bytes),0), "
                    "COALESCE(SUM(wire_body_bytes),0), COALESCE(SUM(decoded_body_bytes),0), "
                    "SUM(CASE WHEN error_kind IS NOT NULL THEN 1 ELSE 0 END) "
                    "FROM oi_sync_telemetry WHERE ts_ms >= ?",
                    (int(since_ms),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(req_header_bytes),0), COALESCE(SUM(resp_header_bytes),0), "
                    "COALESCE(SUM(wire_body_bytes),0), COALESCE(SUM(decoded_body_bytes),0), "
                    "SUM(CASE WHEN error_kind IS NOT NULL THEN 1 ELSE 0 END) "
                    "FROM oi_sync_telemetry"
                ).fetchone()
        reqs = int(row[0] or 0)
        return {
            "requests": reqs,
            "req_header_bytes": int(row[1] or 0),
            "resp_header_bytes": int(row[2] or 0),
            "wire_body_bytes": int(row[3] or 0),
            "decoded_body_bytes": int(row[4] or 0),
            "total_http_app_bytes": int(row[1] or 0) + int(row[2] or 0) + int(row[3] or 0),
            "errors": int(row[5] or 0),
            "inflight_dedup_hits": self.inflight_dedup_hits,
            "note": "Excludes TLS record/TCP/IP framing overhead.",
        }


def open_oi_cache(db_path: str | Path, **kwargs: Any) -> OiCache:
    return OiCache(db_path, **kwargs)
