"""C03 public-only acquisition extension (V1.1.2). No network unless owner enables it.
Supports separate Binance USD-M FAPI, Funding 5m, Futures Data, and Spot rate domains,
plus optional disk-persisted SharedLedger for cross-process run budget/rate accounting.
"""
import atexit
import concurrent.futures
from collections import deque
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time
import uuid

import comp01_core as core
import comp01_acquire as acquire

BINANCE_SPOT_BASE = 'https://api.binance.com'
SQLITE_MAGIC = b'SQLite format 3\x00'
SQLITE_EXTENSIONS = frozenset({'.sqlite', '.sqlite3', '.db', '.db-wal', '.db-shm', '.sqlite-wal', '.sqlite-shm'})


def validate_ledger_path(path):
    """Validate that a path is a JSON acquisition ledger, not a SQLite bandwidth ledger.

    Raises an actionable ValueError if the extension or file header indicates SQLite/binary.
    """
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix in SQLITE_EXTENSIONS or any(p.name.lower().endswith(ext) for ext in SQLITE_EXTENSIONS):
        raise ValueError(
            f"invalid acquisition_ledger path '{p}': expected a 'c03-acquisition-ledger-v1' JSON file, "
            f"not a SQLite database (DailyBandwidthLedger uses SQLite separately; pass a run-specific .json path)"
        )
    if p.exists() and p.is_file():
        try:
            with p.open('rb') as fh:
                head = fh.read(len(SQLITE_MAGIC))
        except OSError as exc:
            raise ValueError(f"cannot inspect acquisition_ledger '{p}': {type(exc).__name__}: {exc}") from exc
        if head.startswith(SQLITE_MAGIC):
            raise ValueError(
                f"invalid acquisition_ledger '{p}': file is a binary SQLite database (magic header 'SQLite format 3'), "
                f"not a 'c03-acquisition-ledger-v1' JSON ledger"
            )
    return p

ENDPOINT_DOMAIN = {
    '/fapi/v1/time': 'binance_fapi_weight',
    '/fapi/v1/exchangeInfo': 'binance_fapi_weight',
    '/fapi/v1/klines': 'binance_fapi_weight',
    '/fapi/v1/ticker/24hr': 'binance_fapi_weight',
    '/fapi/v1/ticker/bookTicker': 'binance_fapi_weight',
    '/fapi/v1/premiumIndex': 'binance_fapi_weight',
    '/fapi/v1/openInterest': 'binance_fapi_weight',
    '/fapi/v1/depth': 'binance_fapi_weight',
    '/fapi/v1/fundingInfo': 'binance_fapi_funding_5m',
    '/fapi/v1/fundingRate': 'binance_fapi_funding_5m',
    '/futures/data/openInterestHist': 'binance_futures_data',
    '/futures/data/takerlongshortRatio': 'binance_futures_data',
    '/futures/data/globalLongShortAccountRatio': 'binance_futures_data',
    '/futures/data/topLongShortPositionRatio': 'binance_futures_data',
    '/api/v3/time': 'binance_spot_weight',
    '/api/v3/ticker/24hr': 'binance_spot_weight',
    '/api/v3/klines': 'binance_spot_weight',
}
PUBLIC_PATHS = set(ENDPOINT_DOMAIN)

DEFAULT_DOMAIN_WINDOWS = {
    'binance_fapi_weight': 60,
    'binance_fapi_funding_5m': 300,
    'binance_futures_data': 300,
    'binance_spot_weight': 60,
}
DEFAULT_DOMAIN_CAPS = {
    'binance_fapi_weight': 1200,  # conservative cap under official 2400 weight/1m IP limit
    'binance_fapi_funding_5m': 350,  # conservative cap under official 500/5m (limit<=200); limit>200 uses unit=5 (<=70/5m < 100/5m)
    'binance_futures_data': 600,  # conservative cap under official 1000 req/5m IP limit
    'binance_spot_weight': 2000,
    'basis_mcp': 15,
    'web_search': 15,
}

# Verified 2026-12-31 directly from official Binance USD-M Futures OpenAPI schema.yaml:
# https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/1.0.0/schema.yaml
BINANCE_VERIFIED_SPECS_2026_12_31 = {
    'retrieved_date': '2026-12-31',
    'source_url': 'https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/1.0.0/schema.yaml',
    'endpoints': {
        '/fapi/v1/openInterest': {
            'method': 'GET', 'ip_weight': 1, 'rate_limit_bucket': '2400_weight_per_1m_ip',
            'symbol_required': True, 'retention': 'live_snapshot_only',
            'timestamp_semantics': 'exchange_transaction_time_ms', 'requires_api_key': False,
        },
        '/futures/data/openInterestHist': {
            'method': 'GET', 'ip_weight': 0, 'rate_limit_bucket': '1000_req_per_5m_ip',
            'symbol_required': True, 'max_limit': 500, 'retention': 'latest_1_month_approx_30d',
            'periods': ('5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d'),
            'timestamp_semantics': 'period_end', 'omits_zero_trade_periods': True,
            'requires_api_key': False,
        },
        '/fapi/v1/fundingRate': {
            'method': 'GET', 'ip_weight': 0,
            'rate_limit_bucket': 'limit<=200: 500_per_5m_ip shared with fundingInfo; limit>200: 100_per_5m_ip',
            'max_limit': 1000, 'default_limit': 100, 'requires_api_key': False,
        },
        '/fapi/v1/fundingInfo': {
            'method': 'GET', 'ip_weight': 0,
            'rate_limit_bucket': '500_per_5m_ip shared with fundingRate (limit<=200)',
            'requires_api_key': False,
        },
        '/fapi/v1/premiumIndex': {
            'method': 'GET', 'ip_weight': '1_with_symbol_10_without_symbol',
            'rate_limit_bucket': '2400_weight_per_1m_ip', 'requires_api_key': False,
        },
        '/fapi/v1/exchangeInfo': {
            'method': 'GET', 'ip_weight': 1, 'rate_limit_bucket': '2400_weight_per_1m_ip',
            'requires_api_key': False,
        },
        '/futures/data/globalLongShortAccountRatio': {
            'method': 'GET', 'ip_weight': 0, 'rate_limit_bucket': '1000_req_per_5m_ip',
            'max_limit': 500, 'retention': 'latest_30_days',
            'timestamp_semantics': 'period_end', 'requires_api_key': False,
        },
        '/futures/data/topLongShortPositionRatio': {
            'method': 'GET', 'ip_weight': 0, 'rate_limit_bucket': '1000_req_per_5m_ip',
            'max_limit': 500, 'retention': 'latest_30_days',
            'timestamp_semantics': 'period_end', 'requires_api_key': True,
            'auth_note': 'X-MBX-APIKEY required per 2026-12-31 official schema.yaml; not configured in public-only acquisition',
        },
        '/futures/data/takerlongshortRatio': {
            'method': 'GET', 'ip_weight': 0, 'rate_limit_bucket': '1000_req_per_5m_ip',
            'max_limit': 500, 'retention': 'latest_30_days',
            'timestamp_semantics': 'period_start', 'requires_api_key': False,
        },
    },
}

FUTURES_DATA_TIMESTAMP_CONVENTION = {
    'oi': 'period_end',
    'global_account_ls': 'period_end',
    'top_pos_ls': 'period_end',
    'taker_ls': 'period_start',
    '/futures/data/openInterestHist': 'period_end',
    '/futures/data/globalLongShortAccountRatio': 'period_end',
    '/futures/data/topLongShortPositionRatio': 'period_end',
    '/futures/data/takerlongshortRatio': 'period_start',
}

_PERIOD_TO_MS = {
    '5m': 300_000, '15m': 900_000, '30m': 1_800_000, '1h': 3_600_000,
    '2h': 7_200_000, '4h': 14_400_000, '6h': 21_600_000, '12h': 43_200_000, '1d': 86_400_000,
}


def canonicalize_futures_data_row(row, kind_or_path, period):
    """Return a non-mutating copy annotated with explicit bar_start_ms / bar_end_ms.

    Verified 2026-12-31: openInterestHist, globalLongShortAccountRatio, and
    topLongShortPositionRatio stamp period END; takerlongshortRatio stamps period START.
    """
    conv = FUTURES_DATA_TIMESTAMP_CONVENTION.get(kind_or_path)
    step = _PERIOD_TO_MS.get(period)
    if conv is None or step is None:
        raise ValueError(f'unsupported futures/data kind or period: {kind_or_path!r}, {period!r}')
    ts = row.get('timestamp')
    if type(ts) is not int or ts <= 0:
        raise ValueError(f'invalid futures/data timestamp: {ts!r}')
    if conv == 'period_end':
        bar_end_ms = ts
        bar_start_ms = ts - step
    else:
        bar_start_ms = ts
        bar_end_ms = ts + step
    out = dict(row)
    out['raw_timestamp_ms'] = ts
    out['timestamp_convention'] = conv
    out['bar_start_ms'] = bar_start_ms
    out['bar_end_ms'] = bar_end_ms
    return out


def normalize_futures_data_timestamps(rows, kind_or_path, period):
    """Normalize a sequence of /futures/data/* rows to explicit bar_start_ms / bar_end_ms."""
    return [canonicalize_futures_data_row(r, kind_or_path, period) for r in (rows or ())]


def valid_symbol(s):
    return isinstance(s, str) and s.isalnum() and s.endswith('USDT') and len(s) <= 64


def request_weight(path, params):
    if path not in PUBLIC_PATHS:
        raise ValueError('public endpoint not allowed')
    if path == '/fapi/v1/klines':
        n = params.get('limit', 500)
        core._integer(n, 'limit')
        if n > 1500:
            raise ValueError('kline limit')
        return 1 if n < 100 else 2 if n < 500 else 5 if n <= 1000 else 10
    if path == '/fapi/v1/exchangeInfo':
        return 1
    if path in (
        '/fapi/v1/fundingInfo',
        '/fapi/v1/fundingRate',
        '/futures/data/openInterestHist',
        '/futures/data/takerlongshortRatio',
        '/futures/data/globalLongShortAccountRatio',
        '/futures/data/topLongShortPositionRatio',
    ):
        return 0
    if path == '/fapi/v1/ticker/24hr':
        return 1 if 'symbol' in params else 40
    if path == '/fapi/v1/ticker/bookTicker':
        return 2 if 'symbol' in params else 5
    if path == '/fapi/v1/premiumIndex':
        return 1 if 'symbol' in params else 10
    if path == '/fapi/v1/depth':
        n = params.get('limit', 500)
        core._integer(n, 'limit')
        if n not in (5, 10, 20, 50, 100, 500, 1000):
            raise ValueError('unsupported depth limit')
        return 2 if n <= 50 else 5 if n == 100 else 10 if n == 500 else 20
    if path == '/api/v3/ticker/24hr':
        return 2 if 'symbol' in params else 80
    if path == '/api/v3/klines':
        n = params.get('limit', 500)
        core._integer(n, 'limit')
        if n > 1000:
            raise ValueError('spot kline limit')
        return 2
    return 1


@contextmanager
def _file_lock(lock_path, timeout_s=15.0):
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    fh = open(lock_path, 'a+b')
    locked = False
    try:
        while True:
            try:
                if os.name == 'nt':
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'ledger lock timeout: {lock_path}')
                time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                if os.name == 'nt':
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


class SharedLedger:
    """Atomic, cross-process persistent ledger for run-level request/weight/denial accounting.

    Does not observe unrelated external IP traffic; accounts only for this run's owned calls.
    """

    # Transfer telemetry is durably appended per completed transfer to a compact
    # sidecar WAL (`<ledger>.transfers.jsonl`, flushed to OS cache without a
    # full-ledger fsync per small transfer) and folded atomically into the main
    # JSON ledger every _TRANSFER_FLUSH_EVERY transfers / _TRANSFER_FLUSH_BYTES,
    # on large transfers (>= _LARGE_TRANSFER_FLUSH_BYTES), on reopen, on
    # summary(), and at process exit (atexit). Replay is idempotent via unique
    # `transfer_id` tracking in `applied_transfer_ids` so abrupt crashes after
    # transfer measurement neither lose completed small transfers nor double-count
    # them. Unavoidable measurement boundary: a termination occurring *before*
    # `record_transfer()` writes its WAL line cannot be recovered.
    _TRANSFER_FLUSH_EVERY = 32
    _TRANSFER_FLUSH_BYTES = 1024 * 1024
    _LARGE_TRANSFER_FLUSH_BYTES = 65_536
    _MAX_APPLIED_TRANSFER_IDS = 2048

    def __init__(self, path, run_id=None, max_attempts=None, caps=None, clock=time.time,
                 *, transfer_flush_every=None, transfer_flush_bytes=None, large_transfer_flush_bytes=None,
                 persist_transfers_immediately=False,
                 rolling_attempt_window_s=None, max_attempts_per_window=None, daily_max_attempts=None,
                 critical_reserve_per_window=None, critical_reserve_daily=None,
                 emergency_max_per_window=None, emergency_min_interval_s=5.0):
        self.path = validate_ledger_path(path).resolve()
        self.lock_path = self.path.with_name(self.path.name + '.lock')
        self.transfers_wal_path = self.path.with_name(self.path.name + '.transfers.jsonl')
        self.clock = clock
        self._persist_transfers_immediately = bool(persist_transfers_immediately)
        self._flush_every = int(transfer_flush_every) if transfer_flush_every is not None else self._TRANSFER_FLUSH_EVERY
        self._flush_bytes = int(transfer_flush_bytes) if transfer_flush_bytes is not None else self._TRANSFER_FLUSH_BYTES
        self._large_flush_bytes = int(large_transfer_flush_bytes) if large_transfer_flush_bytes is not None else self._LARGE_TRANSFER_FLUSH_BYTES
        self.rolling_attempt_window_s = float(rolling_attempt_window_s) if rolling_attempt_window_s is not None else None
        self.max_attempts_per_window = int(max_attempts_per_window) if max_attempts_per_window is not None else None
        self.daily_max_attempts = int(daily_max_attempts) if daily_max_attempts is not None else None
        self.is_rolling_budget = bool(
            self.rolling_attempt_window_s and (self.max_attempts_per_window is not None or self.daily_max_attempts is not None)
        )
        if critical_reserve_per_window is not None:
            self.critical_reserve_per_window = max(0, int(critical_reserve_per_window))
        elif self.is_rolling_budget and self.max_attempts_per_window is not None and self.max_attempts_per_window >= 5:
            self.critical_reserve_per_window = max(1, min(self.max_attempts_per_window // 5, self.max_attempts_per_window - 1))
        else:
            self.critical_reserve_per_window = 0
        if critical_reserve_daily is not None:
            self.critical_reserve_daily = max(0, int(critical_reserve_daily))
        elif self.is_rolling_budget and self.daily_max_attempts is not None and self.daily_max_attempts >= 5:
            self.critical_reserve_daily = max(1, min(self.daily_max_attempts // 5, self.daily_max_attempts - 1))
        else:
            self.critical_reserve_daily = 0
        if emergency_max_per_window is not None:
            self.emergency_max_per_window = max(0, int(emergency_max_per_window))
        elif self.is_rolling_budget and self.max_attempts_per_window is not None and self.max_attempts_per_window >= 5:
            self.emergency_max_per_window = max(1, min(15, self.max_attempts_per_window // 10 or 1))
        else:
            self.emergency_max_per_window = 0
        self.emergency_min_interval_s = max(0.0, float(emergency_min_interval_s))
        self._thread_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_transfers = {}  # fallback in-memory map: domain -> [count, bytes, latency_ms]
        self._pending_count = 0
        self._pending_bytes = 0
        self._init_or_load(run_id, max_attempts, caps)

        def _flush_at_exit():
            try:
                self.flush_transfers()
            except Exception:
                pass

        atexit.register(_flush_at_exit)

    def _empty_state(self, run_id, max_attempts, caps):
        now_ms = int(self.clock() * 1000)
        eff_caps = {**DEFAULT_DOMAIN_CAPS, **(caps or {})}
        domains = {}
        for dom, cap in eff_caps.items():
            domains[dom] = {
                'window_s': DEFAULT_DOMAIN_WINDOWS.get(dom, 0),
                'cap': cap,
                'events': [],
                'inflight': {},
                'last_observed_weight': None,
                'last_observed_minute': None,
                'attempts': 0,
                'retries': 0,
                'denials': 0,
                'total_weight': 0,
                'by_path': {},
            }
        return {
            'schema': 'c03-acquisition-ledger-v1',
            'run_id': run_id or 'unspecified',
            'created_ms': now_ms,
            'updated_ms': now_ms,
            'max_attempts': (None if self.is_rolling_budget else max_attempts),
            'rolling_attempt_window_s': self.rolling_attempt_window_s,
            'max_attempts_per_window': self.max_attempts_per_window,
            'daily_max_attempts': self.daily_max_attempts,
            'critical_reserve_per_window': self.critical_reserve_per_window,
            'critical_reserve_daily': self.critical_reserve_daily,
            'emergency_max_per_window': self.emergency_max_per_window,
            'emergency_min_interval_s': self.emergency_min_interval_s,
            'attempt_timestamps': [],
            'emergency_timestamps': [],
            'total_attempts': 0,
            'stopped': False,
            'stop_reason': None,
            'cooldown_until_s': 0.0,
            'cooldown_reason': None,
            'note': 'run-owned accounting across processes; does not observe unrelated IP traffic',
            'domains': domains,
            'basis_accounting': {
                'http_attempts': 0,
                'analytical_attempts': 0,
                'overhead_attempts': 0,
                'unclassified_attempts': 0,
                'retries': 0,
                'failures': 0,
                'cancelled_after_dispatch': 0,
                'cache_hits': 0,
                'alias': None,
                'by_label': {},
                'attempts_by_id': {},
            },
        }

    def _read_unlocked(self):
        raw = self.path.read_bytes()
        if raw.startswith(SQLITE_MAGIC):
            raise ValueError(
                f"invalid acquisition_ledger '{self.path}': file is a binary SQLite database "
                f"(magic header 'SQLite format 3'), expected 'c03-acquisition-ledger-v1' JSON ledger"
            )
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"invalid acquisition_ledger '{self.path}': file is not valid UTF-8 JSON "
                f"(expected 'c03-acquisition-ledger-v1' JSON ledger, not binary/SQLite): {exc}"
            ) from exc
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"invalid acquisition_ledger '{self.path}': malformed JSON "
                f"(expected 'c03-acquisition-ledger-v1'): {exc}"
            ) from exc
        if not isinstance(obj, dict):
            raise ValueError(
                f"invalid acquisition_ledger '{self.path}': expected JSON object with schema 'c03-acquisition-ledger-v1'"
            )
        return obj

    def _write_unlocked(self, data):
        data['updated_ms'] = int(self.clock() * 1000)
        tmp = self.path.with_name(f'.{uuid.uuid4().hex[:12]}.tmp')
        try:
            with tmp.open('x', encoding='utf-8', newline='\n') as fh:
                fh.write(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=1) + '\n')
                fh.flush()
                os.fsync(fh.fileno())
            core.atomic_replace_with_retry(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def _init_or_load(self, run_id, max_attempts, caps):
        with self._thread_lock, _file_lock(self.lock_path):
            if not self.path.exists():
                self._write_unlocked(self._empty_state(run_id, max_attempts, caps))
                return
            data = self._read_unlocked()
            if data.get('schema') != 'c03-acquisition-ledger-v1':
                raise ValueError('invalid acquisition ledger schema')
            if run_id and data.get('run_id') not in ('unspecified', run_id):
                raise ValueError('acquisition ledger run_id mismatch')
            if run_id and data.get('run_id') == 'unspecified':
                data['run_id'] = run_id
            if self.is_rolling_budget:
                # Seamless upgrade from legacy lifetime cap to renewable rolling budget (WP2 2.05 / RC6-V02).
                data['max_attempts'] = None
                data['rolling_attempt_window_s'] = self.rolling_attempt_window_s
                data['max_attempts_per_window'] = self.max_attempts_per_window
                data['daily_max_attempts'] = self.daily_max_attempts
                data['critical_reserve_per_window'] = self.critical_reserve_per_window
                data['critical_reserve_daily'] = self.critical_reserve_daily
                data['emergency_max_per_window'] = self.emergency_max_per_window
                data['emergency_min_interval_s'] = self.emergency_min_interval_s
                data.setdefault('attempt_timestamps', [])
                data.setdefault('emergency_timestamps', [])
            elif max_attempts is not None:
                data['max_attempts'] = min(data['max_attempts'], max_attempts) if data.get('max_attempts') is not None else max_attempts
            for dom, cap in (caps or {}).items():
                d = data['domains'].setdefault(dom, {
                    'window_s': DEFAULT_DOMAIN_WINDOWS.get(dom, 0), 'cap': cap, 'events': [], 'inflight': {},
                    'last_observed_weight': None, 'last_observed_minute': None,
                    'attempts': 0, 'retries': 0, 'denials': 0, 'total_weight': 0, 'by_path': {},
                })
                if cap is not None:
                    d['cap'] = min(d['cap'], cap) if d.get('cap') is not None else cap
            self._write_unlocked(data)
            self._replay_transfers_wal_unlocked(data)

    def _prune_domain(self, d, now_s):
        win = d.get('window_s') or 0
        if win > 0:
            d['events'] = [ev for ev in d['events'] if ev[0] > now_s - win]
        # Expire orphaned inflight reservations older than 120s (e.g. crashed process).
        d['inflight'] = {k: v for k, v in d['inflight'].items() if now_s - v['started_s'] <= 120}

    def _prune_rolling_attempts(self, data, now_s):
        win = float(data.get('rolling_attempt_window_s') or self.rolling_attempt_window_s or 0.0)
        keep_span = max(win, 86400.0 if (data.get('daily_max_attempts') or self.daily_max_attempts) else 0.0)
        if keep_span <= 0.0:
            return []
        raw_ts = data.get('attempt_timestamps')
        if not isinstance(raw_ts, list):
            raw_ts = []
        pruned = [float(t) for t in raw_ts if isinstance(t, (int, float)) and float(t) > (now_s - keep_span)]
        data['attempt_timestamps'] = pruned
        raw_em = data.get('emergency_timestamps')
        if not isinstance(raw_em, list):
            raw_em = []
        em_win = max(win, 60.0)
        data['emergency_timestamps'] = [float(t) for t in raw_em if isinstance(t, (int, float)) and float(t) > (now_s - em_win)]
        return pruned

    def _check_attempt_budget_unlocked(self, data, now_s, count=1, priority='normal'):
        prio = str(priority or 'normal').lower()
        if prio not in ('normal', 'critical', 'emergency'):
            prio = 'normal'
        if self.is_rolling_budget or data.get('rolling_attempt_window_s'):
            pruned = self._prune_rolling_attempts(data, now_s)
            win = float(data.get('rolling_attempt_window_s') or self.rolling_attempt_window_s or 3600.0)
            max_win = data.get('max_attempts_per_window')
            if max_win is None:
                max_win = self.max_attempts_per_window
            max_day = data.get('daily_max_attempts')
            if max_day is None:
                max_day = self.daily_max_attempts
            crit_win = int(data.get('critical_reserve_per_window') if data.get('critical_reserve_per_window') is not None else self.critical_reserve_per_window)
            crit_day = int(data.get('critical_reserve_daily') if data.get('critical_reserve_daily') is not None else self.critical_reserve_daily)
            em_max = int(data.get('emergency_max_per_window') if data.get('emergency_max_per_window') is not None else self.emergency_max_per_window)
            em_min_gap = float(data.get('emergency_min_interval_s') if data.get('emergency_min_interval_s') is not None else self.emergency_min_interval_s)

            in_win = sum(1 for t in pruned if t > (now_s - win))
            in_day = sum(1 for t in pruned if t > (now_s - 86400.0))

            if prio == 'normal':
                if max_win is not None:
                    norm_win_cap = max(0, int(max_win) - min(crit_win, max(0, int(max_win) - 1))) if int(max_win) > 1 and crit_win > 0 else int(max_win)
                    if in_win + count > norm_win_cap:
                        raise core.BudgetExhausted(
                            f'rolling normal attempt budget exhausted ({in_win}/{norm_win_cap} in {int(win)}s window; critical reserve {crit_win} protected)'
                        )
                if max_day is not None:
                    norm_day_cap = max(0, int(max_day) - min(crit_day, max(0, int(max_day) - 1))) if int(max_day) > 1 and crit_day > 0 else int(max_day)
                    if in_day + count > norm_day_cap:
                        raise core.BudgetExhausted(
                            f'rolling 24h normal attempt budget exhausted ({in_day}/{norm_day_cap}; critical reserve {crit_day} protected)'
                        )
                return 'normal'

            # Critical and emergency share the full window+daily pool first (including protected critical reserve).
            win_exceeded = (max_win is not None and in_win + count > int(max_win))
            day_exceeded = (max_day is not None and in_day + count > int(max_day))
            if not win_exceeded and not day_exceeded:
                return 'critical'
            if prio == 'critical':
                if win_exceeded:
                    raise core.BudgetExhausted(
                        f'rolling critical attempt budget exhausted ({in_win}/{int(max_win)} in {int(win)}s window; renews automatically)'
                    )
                raise core.BudgetExhausted(
                    f'rolling 24h critical attempt budget exhausted ({in_day}/{int(max_day)}; renews automatically)'
                )
            # prio == 'emergency': bounded emergency protective tier (still subject to exchange rate limits & backoff!)
            em_ts = data.get('emergency_timestamps') or []
            if em_max <= 0:
                raise core.BudgetExhausted('rolling emergency attempt budget disabled (0 cap)')
            if em_ts and em_min_gap > 0.0 and (now_s - float(em_ts[-1])) < em_min_gap:
                rem = round(em_min_gap - (now_s - float(em_ts[-1])), 2)
                raise core.BudgetExhausted(
                    f'rolling emergency protective acquisition cooling down ({rem}s backoff remaining)'
                )
            if len(em_ts) + count > em_max:
                raise core.BudgetExhausted(
                    f'rolling emergency attempt budget exhausted ({len(em_ts)}/{em_max} in {int(win)}s window)'
                )
            return 'emergency'
        if data.get('max_attempts') is not None and data['total_attempts'] + count > data['max_attempts']:
            raise core.BudgetExhausted('run-level attempt budget exhausted')
        return 'normal'

    def budget_status(self, now_s=None):
        """Return non-mutating snapshot of rolling priority budget headroom & degraded status (RC6-V02)."""
        now_v = float(self.clock()) if now_s is None else float(now_s)
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            is_roll = bool(self.is_rolling_budget or data.get('rolling_attempt_window_s'))
            win = float(data.get('rolling_attempt_window_s') or self.rolling_attempt_window_s or 0.0)
            raw_ts = [float(t) for t in (data.get('attempt_timestamps') or ()) if isinstance(t, (int, float))]
            in_win = sum(1 for t in raw_ts if win > 0 and t > (now_v - win))
            in_day = sum(1 for t in raw_ts if t > (now_v - 86400.0))
            max_win = data.get('max_attempts_per_window') if data.get('max_attempts_per_window') is not None else self.max_attempts_per_window
            max_day = data.get('daily_max_attempts') if data.get('daily_max_attempts') is not None else self.daily_max_attempts
            crit_win = int(data.get('critical_reserve_per_window') if data.get('critical_reserve_per_window') is not None else self.critical_reserve_per_window)
            crit_day = int(data.get('critical_reserve_daily') if data.get('critical_reserve_daily') is not None else self.critical_reserve_daily)
            em_max = int(data.get('emergency_max_per_window') if data.get('emergency_max_per_window') is not None else self.emergency_max_per_window)
            em_min_gap = float(data.get('emergency_min_interval_s') if data.get('emergency_min_interval_s') is not None else self.emergency_min_interval_s)
            em_ts = [float(t) for t in (data.get('emergency_timestamps') or ()) if isinstance(t, (int, float)) and t > (now_v - max(win, 60.0))]
            norm_win_cap = (max(0, int(max_win) - min(crit_win, max(0, int(max_win) - 1))) if (max_win is not None and int(max_win) > 1 and crit_win > 0) else max_win)
            norm_day_cap = (max(0, int(max_day) - min(crit_day, max(0, int(max_day) - 1))) if (max_day is not None and int(max_day) > 1 and crit_day > 0) else max_day)
            norm_rem_win = (max(0, int(norm_win_cap) - in_win) if norm_win_cap is not None else None)
            crit_rem_win = (max(0, int(max_win) - in_win) if max_win is not None else None)
            norm_rem_day = (max(0, int(norm_day_cap) - in_day) if norm_day_cap is not None else None)
            crit_rem_day = (max(0, int(max_day) - in_day) if max_day is not None else None)
            em_rem = max(0, em_max - len(em_ts)) if is_roll else 0
            em_backoff_rem = max(0.0, round(em_min_gap - (now_v - em_ts[-1]), 3)) if (em_ts and em_min_gap > 0.0) else 0.0
            normal_exhausted = bool((norm_rem_win is not None and norm_rem_win <= 0) or (norm_rem_day is not None and norm_rem_day <= 0))
            critical_exhausted = bool((crit_rem_win is not None and crit_rem_win <= 0) or (crit_rem_day is not None and crit_rem_day <= 0))
            cd_until = float(data.get('cooldown_until_s') or 0.0)
            cd_rem = max(0.0, round(cd_until - now_v, 3))
            degraded_reason = None
            if data.get('stopped'):
                degraded_reason = data.get('stop_reason') or 'provider_denied_stopped'
            elif cd_rem > 0.0:
                degraded_reason = data.get('cooldown_reason') or 'rate_limit_cooldown'
            elif critical_exhausted:
                degraded_reason = 'critical_budget_exhausted_emergency_only' if em_rem > 0 else 'all_attempt_budgets_exhausted'
            elif normal_exhausted:
                degraded_reason = 'normal_budget_exhausted_critical_protected'
            return {
                'is_rolling': is_roll,
                'stopped': bool(data.get('stopped')),
                'stop_reason': data.get('stop_reason'),
                'cooldown_remaining_s': cd_rem,
                'cooldown_reason': (data.get('cooldown_reason') if cd_rem > 0.0 else None),
                'window_s': win if is_roll else None,
                'used_in_window': in_win if is_roll else data.get('total_attempts', 0),
                'max_attempts_per_window': max_win,
                'normal_cap_per_window': norm_win_cap,
                'normal_remaining_in_window': norm_rem_win,
                'critical_reserve_per_window': crit_win if is_roll else 0,
                'critical_remaining_in_window': crit_rem_win,
                'used_24h': in_day if is_roll else data.get('total_attempts', 0),
                'daily_max_attempts': max_day,
                'normal_remaining_24h': norm_rem_day,
                'critical_remaining_24h': crit_rem_day,
                'emergency_used_in_window': len(em_ts),
                'emergency_max_per_window': em_max if is_roll else 0,
                'emergency_remaining_in_window': em_rem,
                'emergency_backoff_remaining_s': em_backoff_rem,
                'normal_exhausted': normal_exhausted,
                'critical_exhausted': critical_exhausted,
                'degraded': bool(data.get('stopped') or cd_rem > 0.0 or normal_exhausted or critical_exhausted or len(em_ts) > 0),
                'degraded_reason': degraded_reason,
            }

    def check_stopped(self, *, priority='normal'):
        now_s = float(self.clock())
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            if data.get('stopped'):
                raise core.ProviderDenied(data.get('stop_reason') or 'ledger stopped after denial')
            cd_until = float(data.get('cooldown_until_s') or 0.0)
            if cd_until > now_s:
                raise core.BudgetExhausted(
                    f'transient rate-limit cooldown active ({round(cd_until - now_s, 1)}s remaining)'
                )
            self._check_attempt_budget_unlocked(data, now_s, count=1, priority=priority)

    def reserve_attempt(self, *, priority='normal'):
        now_s = float(self.clock())
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            if data.get('stopped'):
                raise core.ProviderDenied(data.get('stop_reason') or 'ledger stopped after denial')
            cd_until = float(data.get('cooldown_until_s') or 0.0)
            if cd_until > now_s:
                raise core.BudgetExhausted(
                    f'transient rate-limit cooldown active ({round(cd_until - now_s, 1)}s remaining)'
                )
            tier = self._check_attempt_budget_unlocked(data, now_s, count=1, priority=priority)
            data['total_attempts'] += 1
            if self.is_rolling_budget or data.get('rolling_attempt_window_s'):
                if tier == 'emergency':
                    data.setdefault('emergency_timestamps', []).append(now_s)
                else:
                    data.setdefault('attempt_timestamps', []).append(now_s)
            self._write_unlocked(data)
            return tier

    def try_reserve_domain(self, domain, weight, path, track_attempt=True):
        now_s = float(self.clock())
        minute = int(now_s // 60)
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            if data.get('stopped'):
                raise core.ProviderDenied(data.get('stop_reason') or 'ledger stopped after denial')
            cd_until = float(data.get('cooldown_until_s') or 0.0)
            if cd_until > now_s:
                raise core.BudgetExhausted(
                    f'transient rate-limit cooldown active ({round(cd_until - now_s, 1)}s remaining)'
                )
            d = data['domains'][domain]
            self._prune_domain(d, now_s)
            cap = d['cap']
            if cap is not None and weight > cap:
                raise core.BudgetExhausted(f'single request exceeds {domain} cap ({weight} > {cap})')
            inflight_w = sum(v['weight'] for v in d['inflight'].values())
            rolling_w = sum(ev[1] for ev in d['events'])
            # Minute-header observation applies only within the same UTC minute.
            observed = d['last_observed_weight'] if (d.get('window_s') == 60 and d.get('last_observed_minute') == minute and d['last_observed_weight'] is not None) else 0
            used = max(rolling_w + inflight_w, observed + inflight_w)
            if cap is None or used + weight <= cap:
                rid = uuid.uuid4().hex
                d['inflight'][rid] = {'weight': weight, 'started_s': now_s, 'pid': os.getpid()}
                d['events'].append([now_s, weight])
                if track_attempt:
                    d['attempts'] += 1
                    d['by_path'][path] = d['by_path'].get(path, 0) + 1
                d['total_weight'] += weight
                self._write_unlocked(data)
                return rid, None
            win = d.get('window_s') or 60
            if win == 60:
                delay = max(0.05, min(1.0, 60.0 - (now_s % 60.0) + 0.1))
            else:
                delay = max(0.1, min(2.0, (d['events'][0][0] + win - now_s + 0.05) if d['events'] else 1.0))
            self._write_unlocked(data)
            return None, delay

    def finish_domain(self, domain, rid, observed_weight=None, retried=False, denied=False, stop_reason=None,
                      *, retry_after_s=None, hard_stop=None):
        now_s = float(self.clock())
        minute = int(now_s // 60)
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            d = data['domains'][domain]
            self._prune_domain(d, now_s)
            if rid:
                d['inflight'].pop(rid, None)
            if observed_weight is not None:
                if d.get('last_observed_minute') == minute and d.get('last_observed_weight') is not None:
                    d['last_observed_weight'] = max(d['last_observed_weight'], observed_weight)
                else:
                    d['last_observed_minute'] = minute
                    d['last_observed_weight'] = observed_weight
            if retried:
                d['retries'] += 1
            if denied:
                d['denials'] += 1
                is_roll = bool(self.is_rolling_budget or data.get('rolling_attempt_window_s'))
                is_transient_429 = (
                    hard_stop is False
                    or (hard_stop is None and retry_after_s is not None)
                    or (hard_stop is None and is_roll and 'HTTP 429' in str(stop_reason or ''))
                )
                if is_transient_429:
                    wait_s = max(5.0, min(300.0, float(retry_after_s if retry_after_s is not None else 60.0)))
                    data['cooldown_until_s'] = max(float(data.get('cooldown_until_s') or 0.0), now_s + wait_s)
                    data['cooldown_reason'] = stop_reason or f'{domain} HTTP 429 cooldown'
                else:
                    data['stopped'] = True
                    data['stop_reason'] = stop_reason or f'{domain} denied'
            self._write_unlocked(data)

    def record_external(self, domain, tool_name, count=1, retried=False, denied=False, stop_reason=None):
        """Reserve external attempt(s) BEFORE dispatch; record a route stop with count=0.
        External failures stop that route across processes, not unrelated native evidence.
        No new provider requests after a denial on that route in this run.
        """
        if type(count) is not int or count<0:raise ValueError('invalid external count')
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            d = data['domains'][domain]
            if count:
                if data.get('stopped') or d.get('stopped'):
                    raise core.ProviderDenied(d.get('stop_reason') or data.get('stop_reason') or 'route stopped')
                if d.get('cap') is not None and d['attempts'] + count > d['cap']:
                    raise core.BudgetExhausted(f'{domain} attempt cap exhausted')
                if data.get('max_attempts') is not None and data['total_attempts'] + count > data['max_attempts']:
                    raise core.BudgetExhausted('run-level attempt budget exhausted')
                d['attempts'] += count
                d['total_weight'] += count
                d['by_path'][tool_name] = d['by_path'].get(tool_name, 0) + count
                data['total_attempts'] += count
            if retried:d['retries'] += 1
            if denied:d['denials'] += 1
            if stop_reason:
                d['stopped']=True
                d['stop_reason']=stop_reason
            elif denied:
                d['stopped']=True
                d['stop_reason']=f'{domain} denied'
            self._write_unlocked(data)

    def _ensure_basis_accounting(self, data):
        ba = data.get('basis_accounting')
        if not isinstance(ba, dict):
            ba = {
                'http_attempts': 0,
                'analytical_attempts': 0,
                'overhead_attempts': 0,
                'unclassified_attempts': 0,
                'retries': 0,
                'failures': 0,
                'cancelled_after_dispatch': 0,
                'cache_hits': 0,
                'alias': None,
                'by_label': {},
                'attempts_by_id': {},
            }
            data['basis_accounting'] = ba
        return ba

    def record_basis_http(self, attempt_id, category, label, *, alias=None, is_retry=False, status='dispatched'):
        """Idempotently attribute one actual authenticated Basis HTTP attempt to this run.

        Does NOT couple authenticated Basis to native run_max_attempts or anonymous basis_mcp caps;
        authoritative daily quota/cooldown remain enforced by BasisRoute's shared daily ledger.
        """
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            raise ValueError('attempt_id required')
        cat = category if category in ('analytical', 'overhead') else 'unclassified'
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            ba = self._ensure_basis_accounting(data)
            seen = ba.setdefault('attempts_by_id', {})
            if attempt_id in seen:
                return False
            seen[attempt_id] = {
                'category': cat,
                'label': str(label or 'unknown'),
                'alias': alias,
                'is_retry': bool(is_retry),
                'status': str(status),
                'ts_ms': int(self.clock() * 1000),
            }
            ba['http_attempts'] += 1
            if cat == 'analytical':
                ba['analytical_attempts'] += 1
            elif cat == 'overhead':
                ba['overhead_attempts'] += 1
            else:
                ba['unclassified_attempts'] += 1
            if is_retry:
                ba['retries'] += 1
            if alias and not ba.get('alias'):
                ba['alias'] = alias
            lbl = str(label or 'unknown')
            ba.setdefault('by_label', {})[lbl] = ba['by_label'].get(lbl, 0) + 1
            self._write_unlocked(data)
            return True

    def finish_basis_http(self, attempt_id, outcome, *, error_label=None):
        """Record final outcome for an already-attributed Basis HTTP attempt without double counting."""
        if not attempt_id:
            return
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            ba = self._ensure_basis_accounting(data)
            rec = (ba.get('attempts_by_id') or {}).get(attempt_id)
            if rec is None:
                return
            prev_status = rec.get('status')
            rec['status'] = str(outcome)
            if error_label:
                rec['error_label'] = str(error_label)[:120]
            if prev_status == 'dispatched':
                if outcome == 'cancelled_after_dispatch':
                    ba['cancelled_after_dispatch'] = ba.get('cancelled_after_dispatch', 0) + 1
                    ba['failures'] += 1
                elif outcome != 'ok':
                    ba['failures'] += 1
            self._write_unlocked(data)

    def _append_transfer_wal_unlocked(self, rec):
        self.transfers_wal_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n'
        with self.transfers_wal_path.open('a', encoding='utf-8', newline='\n') as fh:
            fh.write(line)
            fh.flush()

    def _read_transfer_wal_unlocked(self):
        if not self.transfers_wal_path.exists():
            return []
        entries = []
        try:
            with self.transfers_wal_path.open('r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        # Skip partial trailing line from abrupt termination mid-write.
                        continue
                    if isinstance(obj, dict) and isinstance(obj.get('id'), str) and isinstance(obj.get('d'), str):
                        entries.append(obj)
        except OSError:
            return []
        return entries

    def _apply_transfer_entries_to_data(self, data, entries):
        applied_list = list(data.get('applied_transfer_ids') or [])
        applied_set = set(applied_list)
        applied_count = 0
        for rec in entries:
            tid = rec.get('id')
            if not tid or tid in applied_set:
                continue
            dom = rec.get('d')
            if not isinstance(dom, str) or not dom:
                continue
            rb = rec.get('b')
            tb = rec.get('tx')
            lat = rec.get('l')
            if rb is not None and (type(rb) is not int or rb < 0):
                continue
            if tb is not None and (type(tb) is not int or tb < 0):
                continue
            if lat is not None and (isinstance(lat, bool) or not isinstance(lat, (int, float)) or lat < 0):
                continue
            d = data['domains'].setdefault(dom, {'window_s': 0, 'cap': None, 'events': [], 'inflight': {},
                'last_observed_weight': None, 'last_observed_minute': None, 'attempts': 0, 'retries': 0,
                'denials': 0, 'total_weight': 0, 'by_path': {}})
            d['transfers'] = int(d.get('transfers', 0)) + 1
            d['bytes_rx'] = int(d.get('bytes_rx', 0)) + (rb or 0)
            if tb is not None:
                d['bytes_tx'] = int(d.get('bytes_tx', 0)) + tb
            d['latency_ms_total'] = float(d.get('latency_ms_total', 0.0)) + (float(lat) if lat is not None else 0.0)
            applied_set.add(tid)
            applied_list.append(tid)
            applied_count += 1
        if len(applied_list) > self._MAX_APPLIED_TRANSFER_IDS:
            applied_list = applied_list[-self._MAX_APPLIED_TRANSFER_IDS:]
        data['applied_transfer_ids'] = applied_list
        return applied_count

    def _replay_transfers_wal_unlocked(self, data):
        wal_entries = self._read_transfer_wal_unlocked()
        if not wal_entries:
            return 0
        applied = self._apply_transfer_entries_to_data(data, wal_entries)
        if applied > 0:
            self._write_unlocked(data)
        try:
            self.transfers_wal_path.unlink(missing_ok=True)
        except OSError:
            try:
                self.transfers_wal_path.write_text('', encoding='utf-8')
            except OSError:
                pass
        return applied

    def _queue_pending_locked(self, pending):
        for domain, (n, b, lat) in pending.items():
            cur = self._pending_transfers.setdefault(domain, [0, 0, 0.0])
            cur[0] += n; cur[1] += b; cur[2] += lat
            self._pending_count += n
            self._pending_bytes += b

    def flush_transfers(self, *, _extra_entry=None):
        """Merge pending WAL and in-memory transfer telemetry into the ledger file
        atomically under the file lock (idempotent by `transfer_id`).

        Truncates/removes the sidecar WAL ONLY AFTER the main ledger atomic
        replace succeeds. Returns the number of newly applied transfers; on
        failure any in-memory batch is re-queued untouched and the exception
        propagates.
        """
        with self._pending_lock:
            pending = self._pending_transfers
            self._pending_transfers = {}
            n_pending, b_pending = self._pending_count, self._pending_bytes
            self._pending_count = 0
            self._pending_bytes = 0
        wal_exists = self.transfers_wal_path.exists()
        if not pending and not wal_exists and _extra_entry is None:
            return 0
        try:
            with self._thread_lock, _file_lock(self.lock_path):
                data = self._read_unlocked()
                wal_entries = self._read_transfer_wal_unlocked()
                entries = list(wal_entries)
                if _extra_entry is not None:
                    entries.append(_extra_entry)
                wal_applied = self._apply_transfer_entries_to_data(data, entries) if entries else 0
                mem_applied = 0
                for domain, (n, b, lat) in pending.items():
                    d = data['domains'].setdefault(domain, {'window_s': 0, 'cap': None, 'events': [], 'inflight': {},
                        'last_observed_weight': None, 'last_observed_minute': None, 'attempts': 0, 'retries': 0,
                        'denials': 0, 'total_weight': 0, 'by_path': {}})
                    d['transfers'] = int(d.get('transfers', 0)) + n
                    d['bytes_rx'] = int(d.get('bytes_rx', 0)) + b
                    d['latency_ms_total'] = float(d.get('latency_ms_total', 0.0)) + lat
                    mem_applied += n
                if wal_applied > 0 or mem_applied > 0:
                    self._write_unlocked(data)
                if wal_exists or self.transfers_wal_path.exists():
                    try:
                        self.transfers_wal_path.unlink(missing_ok=True)
                    except OSError:
                        try:
                            self.transfers_wal_path.write_text('', encoding='utf-8')
                        except OSError:
                            pass
        except Exception:
            with self._pending_lock:
                self._queue_pending_locked(pending)
                if _extra_entry is None and n_pending > len(pending):
                    self._pending_count = max(self._pending_count, n_pending)
                    self._pending_bytes = max(self._pending_bytes, b_pending)
            raise
        return max(wal_applied + mem_applied, 0)

    def pending_transfers(self):
        with self._pending_lock:
            return self._pending_count

    def record_transfer(self, domain, response_bytes=None, latency_ms=None, *, bytes_tx=None, flush_immediate=False, transfer_id=None):
        """Record measured response bytes/latency for one completed dispatch.

        Bytes are measured at the transport (actual received payload), never
        estimated from weights. Unknown sizes stay uncounted (not zero-filled
        into a fabricated total): transfers with response_bytes=None increment
        only the transfer count and latency when provided.

        Crash durability: small transfers (< _large_flush_bytes) are appended
        immediately to `<ledger>.transfers.jsonl` with a unique `transfer_id`
        (flushed without full-ledger fsync) so abrupt process termination
        preserves completed measurements; replay into the main JSON ledger is
        idempotent and happens on reopen, threshold flush, `summary()`, and
        normal exit. Large transfers or `flush_immediate=True` commit directly
        to the main ledger in a single atomic replace.
        """
        if response_bytes is not None and (type(response_bytes) is not int or response_bytes < 0):
            raise ValueError('invalid response_bytes')
        if bytes_tx is not None and (type(bytes_tx) is not int or bytes_tx < 0):
            raise ValueError('invalid bytes_tx')
        if latency_ms is not None and (isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float)) or latency_ms < 0):
            raise ValueError('invalid latency_ms')
        tid = str(transfer_id) if transfer_id else uuid.uuid4().hex
        rec = {
            'id': tid,
            'd': str(domain),
            'b': response_bytes,
            'tx': bytes_tx,
            'l': float(latency_ms) if latency_ms is not None else None,
            't': int(self.clock() * 1000),
        }
        with self._pending_lock:
            new_count = self._pending_count + 1
            new_bytes = self._pending_bytes + (response_bytes or 0)
            should_flush = (
                flush_immediate
                or self._persist_transfers_immediately
                or (response_bytes is not None and response_bytes >= self._large_flush_bytes)
                or new_count >= self._flush_every
                or new_bytes >= self._flush_bytes
            )
        if should_flush:
            self.flush_transfers(_extra_entry=rec)
            return
        wal_ok = False
        try:
            with self._thread_lock, _file_lock(self.lock_path):
                self._append_transfer_wal_unlocked(rec)
                wal_ok = True
        except Exception:
            wal_ok = False
        with self._pending_lock:
            if not wal_ok:
                cur = self._pending_transfers.setdefault(domain, [0, 0, 0.0])
                cur[0] += 1
                cur[1] += response_bytes or 0
                cur[2] += float(latency_ms) if latency_ms is not None else 0.0
            self._pending_count += 1
            self._pending_bytes += response_bytes or 0

    def record_basis_cache_hit(self, label='orderflow_read'):
        """Track cache reuse separately; cache hits are NEVER HTTP attempts."""
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            ba = self._ensure_basis_accounting(data)
            ba['cache_hits'] = ba.get('cache_hits', 0) + 1
            self._write_unlocked(data)

    def summary(self):
        try:
            self.flush_transfers()
        except Exception:
            pass  # persisted totals still returned; pending count reported below
        with self._thread_lock, _file_lock(self.lock_path):
            data = self._read_unlocked()
            ba = data.get('basis_accounting') or {}
            basis_summary = {
                'http_attempts': int(ba.get('http_attempts', 0)),
                'analytical_attempts': int(ba.get('analytical_attempts', 0)),
                'overhead_attempts': int(ba.get('overhead_attempts', 0)),
                'unclassified_attempts': int(ba.get('unclassified_attempts', 0)),
                'retries': int(ba.get('retries', 0)),
                'failures': int(ba.get('failures', 0)),
                'cancelled_after_dispatch': int(ba.get('cancelled_after_dispatch', 0)),
                'cache_hits': int(ba.get('cache_hits', 0)),
                'alias': ba.get('alias'),
                'by_label': dict(ba.get('by_label') or {}),
            }
            domains = {
                k: {
                    'cap': v['cap'],
                    'window_s': v['window_s'],
                    'attempts': v['attempts'],
                    'retries': v['retries'],
                    'denials': v['denials'],
                    'stopped': bool(v.get('stopped')),
                    'stop_reason': v.get('stop_reason'),
                    'total_weight': v['total_weight'],
                    'last_observed_weight': v['last_observed_weight'],
                    'by_path': v['by_path'],
                    'transfers': int(v.get('transfers', 0)),
                    'bytes_rx': int(v.get('bytes_rx', 0)),
                    'bytes_tx': (int(v['bytes_tx']) if v.get('bytes_tx') is not None else None),
                    'latency_ms_total': float(v.get('latency_ms_total', 0.0)),
                }
                for k, v in data['domains'].items()
                if v['attempts'] > 0 or v['denials'] > 0 or v.get('transfers')
            }
            tx_vals = [v['bytes_tx'] for v in domains.values() if v.get('bytes_tx') is not None]
            return {
                'schema': data['schema'],
                'run_id': data['run_id'],
                'total_attempts': data['total_attempts'],
                'max_attempts': data['max_attempts'],
                'stopped': data['stopped'],
                'stop_reason': data['stop_reason'],
                'basis_accounting': basis_summary,
                'bytes_rx_total': sum(v['bytes_rx'] for v in domains.values()),
                'bytes_tx_total': (sum(tx_vals) if tx_vals else None),
                'latency_ms_total': sum(v['latency_ms_total'] for v in domains.values()),
                'transfers_total': sum(v['transfers'] for v in domains.values()),
                'pending_transfers_unflushed': self.pending_transfers(),
                'domains': domains,
            }


class MinutePacer:
    """Local UTC minute accounting plus rolling dispatched weight; optionally ledger-backed."""

    def __init__(self, cap, wait_limit=65, clock=time.time, sleep=time.sleep, ledger=None, domain='binance_fapi_weight'):
        core._integer(cap, 'cap')
        self.cap = cap
        self.wait_limit = wait_limit
        self.clock = clock
        self.sleep = sleep
        self.ledger = ledger
        self.domain = domain
        self.lock = threading.Lock()
        self.bucket = None
        self.projected = 0
        self.inflight = 0
        self.sent = deque()

    def _roll(self, now):
        minute = int(now // 60)
        if minute != self.bucket:
            self.bucket = minute
            self.projected = self.inflight
        while self.sent and self.sent[0][0] <= now - 60:
            self.sent.popleft()

    def reserve(self, weight, path='', track_attempt=True):
        if self.ledger is not None:
            started = self.clock()
            while True:
                rid, delay = self.ledger.try_reserve_domain(self.domain, weight, path, track_attempt=track_attempt)
                if rid is not None:
                    return rid
                if self.clock() - started + delay > self.wait_limit:
                    raise core.BudgetExhausted('weight headroom wait exhausted')
                self.sleep(delay)
        if weight > self.cap:
            raise core.BudgetExhausted('single request exceeds owner weight cap')
        started = self.clock()
        while True:
            with self.lock:
                now = self.clock()
                self._roll(now)
                if max(self.projected, sum(v for _, v in self.sent) + self.inflight) + weight <= self.cap:
                    self.projected += weight
                    self.inflight += weight
                    self.sent.append((now, weight))
                    return None
                delay = max(0.05, min(1, 60 - now % 60 + 0.1))
                if now - started + delay > self.wait_limit:
                    raise core.BudgetExhausted('weight headroom wait exhausted')
            self.sleep(delay)

    def finish(self, weight, observed=None, rid=None, retried=False, denied=False, stop_reason=None, *, retry_after_s=None, hard_stop=None):
        if self.ledger is not None:
            self.ledger.finish_domain(
                self.domain, rid, observed_weight=observed, retried=retried, denied=denied,
                stop_reason=stop_reason, retry_after_s=retry_after_s, hard_stop=hard_stop,
            )
            return
        with self.lock:
            self._roll(self.clock())
            self.inflight -= weight
            if observed is not None:
                self.projected = max(self.projected, observed + self.inflight)


class SlidingWindowPacer:
    """Rolling-window pacer for 5-minute domains (fundingInfo/fundingRate, /futures/data/*)."""

    def __init__(self, cap, window_s=300, wait_limit=65, clock=time.time, sleep=time.sleep, ledger=None, domain='binance_futures_data'):
        core._integer(cap, 'cap')
        self.cap = cap
        self.window_s = window_s
        self.wait_limit = wait_limit
        self.clock = clock
        self.sleep = sleep
        self.ledger = ledger
        self.domain = domain
        self.lock = threading.Lock()
        self.inflight = 0
        self.sent = deque()

    def reserve(self, count=1, path=''):
        if self.ledger is not None:
            started = self.clock()
            while True:
                rid, delay = self.ledger.try_reserve_domain(self.domain, count, path)
                if rid is not None:
                    return rid
                if self.clock() - started + delay > self.wait_limit:
                    raise core.BudgetExhausted(f'{self.domain} window headroom exhausted')
                self.sleep(delay)
        if count > self.cap:
            raise core.BudgetExhausted(f'single request exceeds {self.domain} cap')
        started = self.clock()
        while True:
            with self.lock:
                now = self.clock()
                while self.sent and self.sent[0][0] <= now - self.window_s:
                    self.sent.popleft()
                if sum(v for _, v in self.sent) + self.inflight + count <= self.cap:
                    self.inflight += count
                    self.sent.append((now, count))
                    return None
                delay = max(0.1, min(2.0, (self.sent[0][0] + self.window_s - now + 0.05) if self.sent else 1.0))
                if now - started + delay > self.wait_limit:
                    raise core.BudgetExhausted(f'{self.domain} window headroom exhausted')
            self.sleep(delay)

    def finish(self, count=1, observed=None, rid=None, retried=False, denied=False, stop_reason=None, *, retry_after_s=None, hard_stop=None):
        if self.ledger is not None:
            self.ledger.finish_domain(
                self.domain, rid, observed_weight=None, retried=retried, denied=denied,
                stop_reason=stop_reason, retry_after_s=retry_after_s, hard_stop=hard_stop,
            )
            return
        with self.lock:
            self.inflight -= count


class PooledPublicTransport:
    """Per-thread requests.Session; domain-aware pacing; no credentials, proxies, redirects or raw URLs."""
    weight_metadata_request_local = True

    def __init__(self, weight_cap, timeout=20, wait_limit=65, ledger=None, domain_caps=None):
        import requests
        self.requests = requests
        self.local = threading.local()
        self.ledger = ledger
        caps = {**DEFAULT_DOMAIN_CAPS, **(domain_caps or {}), 'binance_fapi_weight': weight_cap}
        self.pacers = {
            'binance_fapi_weight': MinutePacer(caps['binance_fapi_weight'], wait_limit, ledger=ledger, domain='binance_fapi_weight'),
            'binance_fapi_funding_5m': SlidingWindowPacer(caps['binance_fapi_funding_5m'], 300, wait_limit, ledger=ledger, domain='binance_fapi_funding_5m'),
            'binance_futures_data': SlidingWindowPacer(caps['binance_futures_data'], 300, wait_limit, ledger=ledger, domain='binance_futures_data'),
            'binance_spot_weight': MinutePacer(caps['binance_spot_weight'], wait_limit, ledger=ledger, domain='binance_spot_weight'),
        }
        self.timeout = timeout
        self.application_transfer_budget = None
        self.application_headroom = None
        self.transfer_priority = None
        self.shared_bandwidth_ledger = None
        self.shared_budget_producer = 'research_rest'
        self.shared_collector_v4_path = None
        self.shared_peer_ledger_paths = ()
        self.shared_require_collector = None
        self.shared_collector_stale_ms = 180_000
        self.shared_v4_summary_fn = None
        self.shared_record_event_on_reconcile = True
        self.shared_clock_ms = None
        self.sessions = []
        self.lock = threading.Lock()

    @property
    def last_used_weight_1m(self):
        return getattr(self.local, 'weight', None)

    def pop_response_meta(self):
        """Request-local measured transfer metadata for BoundedClient (P02).

        Returns {'bytes': int|None, 'latency_ms': float, 'status': int|None}
        once, then clears. Bytes are the actual received payload length,
        including bounded (<= 64 KiB) non-2xx HTTP error response bodies
        (stamped with `error_response: True`).
        """
        meta = getattr(self.local, 'meta', None)
        self.local.meta = None
        return meta

    def __call__(self, path, params):
        self.local.weight = None
        w = request_weight(path, params)
        self.local.meta = {
            'bytes': None, 'bytes_tx': None, 'latency_ms': None, 'status': None,
            'path': path, 'symbol': (params or {}).get('symbol'),
            'weight': w, 'error_kind': None,
        }
        _t0 = time.perf_counter()
        domain = ENDPOINT_DOMAIN[path]
        if 'symbol' in params and not valid_symbol(params['symbol']):
            raise ValueError('invalid symbol')
        base = BINANCE_SPOT_BASE if domain == 'binance_spot_weight' else acquire.BINANCE_FAPI_BASE
        pacer = self.pacers[domain]
        if path == '/fapi/v1/fundingRate':
            lim = int((params or {}).get('limit', 100) or 100)
            unit = 5 if lim > 200 else 1  # official rule: >200 -> 100/5m vs <=200 -> 500/5m
        elif domain in ('binance_fapi_funding_5m', 'binance_futures_data'):
            unit = 1
        else:
            unit = w
        rid = pacer.reserve(unit, path)
        fapi_rid = None
        denied = False
        stop_reason = None
        retry_after_s = None
        hard_stop = None
        fapi_reserved = False
        reservation = None
        charged = None
        shared_res = None
        shared_dispatched = False
        shared_failed = False
        shared_resp_hdr_bytes = 0
        shared_tx = None
        shared_rx = None
        try:
            if domain == 'binance_fapi_funding_5m' and w > 0:
                fapi_rid = self.pacers['binance_fapi_weight'].reserve(w, path, track_attempt=False)
                fapi_reserved = True
            if not hasattr(self.local, 'session'):
                s = self.requests.Session()
                s.trust_env = False
                self.local.session = s
                with self.lock:
                    self.sessions.append(s)
            session = self.local.session
            response_cap = 12 * 1024 * 1024
            chunk_size = 65536
            shared_ledger = getattr(self, 'shared_bandwidth_ledger', None)
            legacy_budget = getattr(self, 'application_transfer_budget', None)
            if shared_ledger is None and legacy_budget is None:
                response = session.get(base + path, params=params, timeout=(5, self.timeout), allow_redirects=False, stream=True)
            else:
                priority = self.transfer_priority() if callable(getattr(self, 'transfer_priority', None)) else 'normal'
                request = session.prepare_request(self.requests.Request(
                    'GET', base + path, params=params, headers={'Accept-Encoding': 'identity'}))
                tx = self._request_wire_proxy(request, path)
                shared_tx = tx
                self.local.meta['bytes_tx'] = tx
                if shared_ledger is not None:
                    # Endpoint-aware bounded response reservation cap (Research bulk endpoints may need up to 2 MiB;
                    # selective C05/protective endpoints stay tightly bounded).
                    is_bulk_ep = (
                        path == '/fapi/v1/exchangeInfo'
                        or (path in ('/fapi/v1/ticker/24hr', '/api/v3/ticker/24hr') and 'symbol' not in (params or {}))
                        or (path in ('/fapi/v1/klines', '/api/v3/klines') and int((params or {}).get('limit', 500) or 500) >= 500)
                    )
                    if priority in ('critical', 'emergency'):
                        response_cap = 256 * 1024 if is_bulk_ep else 128 * 1024
                    elif self.shared_budget_producer == 'research_rest' and is_bulk_ep:
                        response_cap = 2 * 1024 * 1024
                    else:
                        response_cap = 512 * 1024
                    now_res_ms = int(self.shared_clock_ms()) if callable(getattr(self, 'shared_clock_ms', None)) else None
                    v4_sum = self.shared_v4_summary_fn() if callable(getattr(self, 'shared_v4_summary_fn', None)) else None
                    shared_res = shared_ledger.reserve_budget(
                        self.shared_budget_producer,
                        tx + response_cap,
                        priority=priority,
                        now_ms=now_res_ms,
                        endpoint=path,
                        collector_v4_path=self.shared_collector_v4_path,
                        v4_summary=v4_sum,
                        require_collector=self.shared_require_collector,
                        collector_stale_ms=self.shared_collector_stale_ms,
                        peer_ledger_paths=self.shared_peer_ledger_paths,
                    )
                if legacy_budget is not None:
                    # C05 responses are small selective quote, depth or history calls. Reserve the
                    # full body cap plus TX before dispatch, including connection/error paths.
                    if shared_ledger is None:
                        response_cap = 512 * 1024 if priority == 'normal' else 128 * 1024
                    remaining_normal, sampled_ms = self.application_headroom() if self.application_headroom else (None, None)
                    reservation = legacy_budget.reserve(
                        tx + response_cap, priority=priority, remaining_normal=remaining_normal, sampled_ms=sampled_ms)
                shared_dispatched = True
                response = session.send(request, timeout=(5, self.timeout), allow_redirects=False, stream=True)
                chunk_size = 4096
            with response as r:
                bounded = (reservation is not None) or (shared_res is not None)
                if bounded and r.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                    shared_failed = True
                    raise ValueError('bounded response requires identity encoding')
                try:
                    shared_resp_hdr_bytes = 32 + sum(
                        len(str(k).encode('utf-8')) + len(str(v).encode('utf-8')) + 4
                        for k, v in (r.headers or {}).items()
                    )
                except Exception:
                    shared_resp_hdr_bytes = 0
                # Measure application-layer HTTP request TX size (request line + headers; TLS/TCP wire overhead remains unmeasured).
                try:
                    preq = r.request
                    if preq is not None:
                        tx_m = self._request_wire_proxy(preq, path)
                        self.local.meta['bytes_tx'] = tx_m
                        shared_tx = tx_m
                except Exception:
                    pass
                header = r.headers.get('X-MBX-USED-WEIGHT-1M', '')
                if header.isdigit():
                    self.local.weight = int(header)
                self.local.meta['status'] = r.status_code
                if not 200 <= r.status_code < 300:
                    shared_failed = True
                    # Measure bounded error response body bytes so failed HTTP traffic is accounted honestly (S4-04).
                    err_bytes = 0
                    try:
                        for chunk in r.iter_content(16384):
                            err_bytes += len(chunk)
                            if err_bytes >= 65536:
                                break
                    except Exception:
                        err_bytes = None
                    if err_bytes is not None:
                        self.local.meta['bytes'] = err_bytes
                        self.local.meta['error_response'] = True
                        shared_rx = err_bytes
                        # Stopping at the error-body cap may leave additional bytes unread.
                        if bounded and err_bytes < 65536:
                            charged = (shared_tx or 0) + err_bytes
                    self.local.meta['error_kind'] = f'http_{r.status_code}'
                    if r.status_code == 429:
                        denied = True
                        hard_stop = False
                        ra_hdr = str(r.headers.get('Retry-After') or '').strip()
                        try:
                            retry_after_s = max(5.0, min(300.0, float(ra_hdr))) if ra_hdr else 60.0
                        except ValueError:
                            retry_after_s = 60.0
                        stop_reason = f'HTTP 429 on {path} (retry_after_s={retry_after_s})'
                    elif r.status_code in (401, 403, 418, 451):
                        denied = True
                        hard_stop = True
                        stop_reason = f'HTTP {r.status_code} on {path}'
                    raise core.HttpStatusError(r.status_code, 'public endpoint HTTP failure', headers=dict(r.headers))
                if path == '/fapi/v1/klines' and self.local.weight is None:
                    shared_failed = True
                    denied = True
                    hard_stop = True
                    stop_reason = 'weight metadata unavailable on /fapi/v1/klines'
                    raise core.ProviderDenied('weight metadata unavailable; stop and qualify transport')
                raw = bytearray()
                def body_chunks():
                    if not bounded:
                        yield from r.iter_content(chunk_size)
                        return
                    remaining = response_cap
                    while remaining:
                        chunk = r.raw.read(min(chunk_size, remaining), decode_content=False)
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk
                for chunk in body_chunks():
                    raw.extend(chunk)
                    if len(raw) > response_cap or (bounded and len(raw) == response_cap):
                        self.local.meta['bytes'] = len(raw)
                        shared_rx = len(raw)
                        shared_failed = True
                        raise ValueError('response size limit')
                self.local.meta['bytes'] = len(raw)
                shared_rx = len(raw)
                if bounded:
                    charged = (shared_tx or 0) + len(raw)
                return json.loads(raw)
        except self.requests.exceptions.RequestException as e:
            shared_failed = True
            if getattr(self.local, 'meta', None) is not None:
                self.local.meta['error_kind'] = f'transport_{type(e).__name__}'
            raise OSError('public HTTPS transport failed') from e
        finally:
            if getattr(self.local, 'meta', None) is not None:
                self.local.meta['latency_ms'] = round((time.perf_counter() - _t0) * 1000.0, 3)
            obs = self.local.weight if domain in ('binance_fapi_weight', 'binance_spot_weight') else None
            pacer.finish(unit, obs, rid=rid, denied=denied, stop_reason=stop_reason, retry_after_s=retry_after_s, hard_stop=hard_stop)
            if fapi_reserved:
                self.pacers['binance_fapi_weight'].finish(1, self.local.weight, rid=fapi_rid, denied=denied, stop_reason=stop_reason, retry_after_s=retry_after_s, hard_stop=hard_stop)
            if reservation is not None and charged is not None:
                self.application_transfer_budget.finish(reservation, charged)
            if shared_res is not None and getattr(self, 'shared_bandwidth_ledger', None) is not None:
                try:
                    meta_now = getattr(self.local, 'meta', None) or {}
                    now_rec_ms = int(self.shared_clock_ms()) if callable(getattr(self, 'shared_clock_ms', None)) else None
                    if not shared_dispatched:
                        self.shared_bandwidth_ledger.reconcile_reservation(
                            shared_res['reservation_id'], release_only=True, now_ms=now_rec_ms,
                        )
                    else:
                        has_measured = (shared_rx is not None) or (shared_tx is not None)
                        rec_ev = bool(getattr(self, 'shared_record_event_on_reconcile', True))
                        self.shared_bandwidth_ledger.reconcile_reservation(
                            shared_res['reservation_id'],
                            bytes_rx=shared_rx,
                            bytes_tx=shared_tx,
                            failed=shared_failed,
                            protocol_overhead_bytes=shared_resp_hdr_bytes,
                            now_ms=now_rec_ms,
                            record_event=rec_ev,
                            already_recorded_in_events=(not rec_ev and has_measured),
                            transport='rest',
                            component=self.shared_budget_producer,
                            symbol=(params or {}).get('symbol'),
                            endpoint=path,
                            http_status=meta_now.get('status'),
                            request_weight=meta_now.get('weight'),
                            error_kind=meta_now.get('error_kind'),
                        )
                except Exception:
                    pass

    @staticmethod
    def _request_wire_proxy(request, path):
        line = f"{request.method or 'GET'} {request.path_url or path} HTTP/1.1\r\n"
        headers = ''.join(f"{name}: {value}\r\n" for name, value in (request.headers or {}).items())
        body = request.body
        body_size = len(body) if isinstance(body, (bytes, bytearray)) else len(body.encode('utf-8')) if isinstance(body, str) else 0
        return len((line + headers + '\r\n').encode('utf-8')) + body_size

    def close(self):
        for s in self.sessions:
            s.close()


class C03BoundedClient(core.BoundedClient):
    def __init__(self, transport, max_attempts=200, retry_backoff_s=0.0, max_used_weight_1m=None, ledger=None, on_transfer_recorded=None):
        super().__init__(transport, max_attempts=max_attempts, retry_backoff_s=retry_backoff_s, max_used_weight_1m=max_used_weight_1m)
        self.ledger = ledger
        self.on_transfer_recorded = on_transfer_recorded
        self._req_priority = threading.local()
        self._inflight_lock = threading.Lock()
        self._inflight_gets = {}
        self.inflight_dedup_hits = 0

    @staticmethod
    def _inflight_key(path, params):
        items = tuple(sorted((str(k), str(v)) for k, v in (params or {}).items()))
        return (str(path), items)

    def get(self, path, params=None, tag='', *, priority='normal'):
        import copy as _copy
        eff_params = params or {}
        priority = str(priority or 'normal').lower()
        # Different budget classes must be able to admit their own request.
        # In particular, normal exhaustion must not consume a protective
        # caller's opportunity to use critical or emergency capacity.
        key = (*self._inflight_key(path, eff_params), priority)
        self._meta_local.cache_meta = None
        self._meta_local.last_retrieved_ms = None
        slot = None
        is_leader = False
        with self._inflight_lock:
            existing = self._inflight_gets.get(key)
            if existing is not None:
                slot = existing
                slot['shared'] = True
                self.inflight_dedup_hits += 1
            else:
                slot = {'ev': threading.Event(), 'res': None, 'err': None, 'retrieved_ms': None, 'shared': False}
                self._inflight_gets[key] = slot
                is_leader = True
        if not is_leader:
            if not slot['ev'].wait(timeout=30.0):
                raise TimeoutError(f'in-flight request timed out: {path}')
            if slot['err'] is not None:
                raise slot['err']
            retrieved_ms = slot['retrieved_ms']
            self._meta_local.last_retrieved_ms = retrieved_ms
            self._meta_local.cache_meta = {
                'path': path, 'retrieved_ms': retrieved_ms, 'cache_hit': True,
                'inflight_shared': True, 'hit_ms': int(time.time() * 1000),
            }
            return _copy.deepcopy(slot['res'])
        prev = getattr(self._req_priority, 'value', 'normal')
        self._req_priority.value = priority
        try:
            res = super().get(path, eff_params, tag=tag)
            retrieved_ms = self.last_retrieved_ms() or int(time.time() * 1000)
            self._meta_local.last_retrieved_ms = retrieved_ms
            slot['retrieved_ms'] = retrieved_ms
            slot['res'] = res
            return res
        except BaseException as exc:
            slot['err'] = exc
            raise
        finally:
            self._req_priority.value = prev
            with self._inflight_lock:
                self._inflight_gets.pop(key, None)
            try:
                if slot['shared'] and slot['err'] is None:
                    slot['res'] = _copy.deepcopy(slot['res'])
            except BaseException as exc:
                slot['err'] = exc
                raise
            finally:
                slot['ev'].set()

    def budget_status(self, now_s=None):
        if self.ledger is not None:
            return self.ledger.budget_status(now_s=now_s)
        return {
            'is_rolling': False,
            'stopped': bool(self.stopped),
            'stop_reason': None,
            'used_in_window': int(self.attempts),
            'max_attempts_per_window': self.max_attempts,
            'degraded': bool(self.stopped),
            'degraded_reason': 'client_stopped' if self.stopped else None,
        }

    def _record_meta(self, rec, meta):
        # P02 + RC7 WP4.3: persist exact measured native-transfer RX/TX bytes, symbol & endpoint per transfer!
        super()._record_meta(rec, meta)
        if not meta:
            return
        path = meta.get('path') or rec.get('path')
        domain = ENDPOINT_DOMAIN.get(path)
        rx_b = meta.get('bytes') if type(meta.get('bytes')) is int else None
        tx_b = meta.get('bytes_tx') if type(meta.get('bytes_tx')) is int else None
        lat_ms = meta.get('latency_ms')
        sym = meta.get('symbol') or ((rec.get('params') or {}).get('symbol') if isinstance(rec.get('params'), dict) else None)
        tid = uuid.uuid4().hex
        if self.ledger is not None and domain is not None:
            try:
                self.ledger.record_transfer(
                    domain,
                    response_bytes=rx_b,
                    bytes_tx=tx_b,
                    latency_ms=lat_ms,
                    transfer_id=tid,
                )
            except Exception:
                pass
        cb = self.on_transfer_recorded
        if callable(cb):
            try:
                req_w = meta.get('weight')
                if req_w is None and path in PUBLIC_PATHS:
                    try:
                        req_w = request_weight(path, rec.get('params') or {})
                    except Exception:
                        req_w = None
                cb({
                    'transfer_id': tid,
                    'domain': domain,
                    'path': path,
                    'symbol': sym,
                    'bytes_rx': rx_b,
                    'bytes_tx': tx_b,
                    'latency_ms': lat_ms,
                    'status': meta.get('status'),
                    'request_weight': req_w,
                    'error_kind': meta.get('error_kind'),
                    'error_response': bool(meta.get('error_response')),
                    'tag': rec.get('tag'),
                })
            except Exception:
                pass

    def _reserve_attempt(self, rec):
        is_rolling = bool(self.ledger is not None and getattr(self.ledger, 'is_rolling_budget', False))
        prio = getattr(self._req_priority, 'value', 'normal')
        if not super()._reserve_attempt(rec):
            return False
        if self.ledger is not None:
            try:
                self.ledger.reserve_attempt(priority=prio)
            except core.BudgetExhausted:
                # Local admission was counted but no transport was dispatched.
                # For renewable rolling budgets, do NOT permanently stop the client!
                with self._lock:
                    self.attempts -= 1
                    rec['attempts'] -= 1
                    if not is_rolling:
                        self.stopped = True
                raise
            except core.ProviderDenied:
                with self._lock:
                    self.attempts -= 1
                    rec['attempts'] -= 1
                    self.stopped = True
                raise
        return True


def _discover_shared_bandwidth_ledger(ledger_path):
    """Discover an existing operational bandwidth_ledger.sqlite3 for Research REST without breaking isolated tests."""
    env_p = str(os.environ.get('JACKAL_SHARED_BANDWIDTH_LEDGER') or '').strip()
    if env_p:
        return Path(env_p)
    if not ledger_path:
        return None
    base = Path(ledger_path).resolve().parent
    for cand in (
        base / 'bandwidth_ledger.sqlite3',
        base.parent / 'state' / 'bandwidth_ledger.sqlite3',
        base.parent.parent / 'state' / 'bandwidth_ledger.sqlite3',
    ):
        if cand.is_file():
            return cand
    return None


def public_client(
    max_attempts,
    weight_cap,
    ledger_path=None,
    run_id=None,
    run_max_attempts=None,
    domain_caps=None,
    rolling_attempt_window_s=None,
    max_attempts_per_window=None,
    daily_max_attempts=None,
    critical_reserve_per_window=None,
    critical_reserve_daily=None,
    emergency_max_per_window=None,
    emergency_min_interval_s=5.0,
    shared_bandwidth_ledger=None,
    collector_v4_path=None,
    budget_producer='research_rest',
    peer_ledger_paths=None,
    require_collector=None,
    auto_discover_shared_ledger=True,
    **kw,
):
    is_rolling = bool(rolling_attempt_window_s and (max_attempts_per_window is not None or daily_max_attempts is not None))
    ledger = (
        SharedLedger(
            ledger_path,
            run_id=run_id,
            max_attempts=(None if is_rolling else (run_max_attempts or max_attempts)),
            caps={**(domain_caps or {}), 'binance_fapi_weight': weight_cap},
            rolling_attempt_window_s=rolling_attempt_window_s,
            max_attempts_per_window=max_attempts_per_window,
            daily_max_attempts=daily_max_attempts,
            critical_reserve_per_window=critical_reserve_per_window,
            critical_reserve_daily=critical_reserve_daily,
            emergency_max_per_window=emergency_max_per_window,
            emergency_min_interval_s=emergency_min_interval_s,
        )
        if ledger_path
        else None
    )
    transport = PooledPublicTransport(weight_cap, ledger=ledger, domain_caps=domain_caps, **kw)
    eff_local_max = 10_000_000 if (is_rolling or max_attempts is None) else max_attempts
    client = C03BoundedClient(transport, max_attempts=eff_local_max, retry_backoff_s=0.5, ledger=ledger)

    # Wire Research REST (or caller-specified producer) into the shared DailyBandwidthLedger reservation path!
    bw_ledger_obj = None
    if shared_bandwidth_ledger is not None:
        if hasattr(shared_bandwidth_ledger, 'reserve_budget'):
            bw_ledger_obj = shared_bandwidth_ledger
        else:
            from shared_evidence import DailyBandwidthLedger
            bw_ledger_obj = DailyBandwidthLedger(shared_bandwidth_ledger, collector_v4_path=collector_v4_path)
    elif auto_discover_shared_ledger:
        disc = _discover_shared_bandwidth_ledger(ledger_path)
        if disc is not None:
            from shared_evidence import DailyBandwidthLedger
            env_v4 = str(os.environ.get('JACKAL_COLLECTOR_V4_DB') or '').strip()
            eff_v4 = collector_v4_path or (env_v4 if env_v4 else None)
            bw_ledger_obj = DailyBandwidthLedger(disc, collector_v4_path=eff_v4)

    if bw_ledger_obj is not None:
        transport.shared_bandwidth_ledger = bw_ledger_obj
        transport.shared_budget_producer = str(budget_producer or 'research_rest')
        transport.shared_collector_v4_path = collector_v4_path if collector_v4_path is not None else bw_ledger_obj.collector_v4_path
        transport.shared_peer_ledger_paths = tuple(peer_ledger_paths or ())
        transport.shared_require_collector = require_collector
        transport.transfer_priority = lambda: getattr(client._req_priority, 'value', 'normal')
    return client


def acquire_histories(client, symbols, lanes, cutoff_ms, history_dir, prior_history_dir=None, prior_cutoff_ms=None, depths=None, workers=4):
    if not symbols or not all(valid_symbol(s) for s in symbols):
        raise ValueError('explicit eligible USDT symbols required')
    if any(l not in acquire.LANES for l in lanes):
        raise ValueError('invalid lane')
    return acquire.fetch_cohort_klines(
        client, symbols, lanes, cutoff_ms, history_dir,
        prior_history_dir=prior_history_dir, prior_cutoff_ms=prior_cutoff_ms,
        cold_start_by_lane=depths, max_workers=workers, publish_partial_valid=True, reuse_unchanged=True,
    )


def acquire_spot_histories(client, symbols, lanes, cutoff_ms, spot_dir, depths=None, workers=2):
    """Acquire closed-only Spot klines via /api/v3/klines using C01 closed-bar parsing/validation."""
    if not symbols or not all(valid_symbol(s) for s in symbols):
        raise ValueError('explicit USDT symbols required')
    if any(l not in acquire.LANES for l in lanes):
        raise ValueError('invalid lane')
    core._integer(cutoff_ms, 'cutoff_ms', 0)
    out = Path(spot_dir)
    out.mkdir(parents=True, exist_ok=True)
    cold_defaults = depths or {'4h': 210, '1h': 240, '15m': 288}
    tasks = [(s, l) for s in symbols for l in lanes]
    results = {}
    errors = []

    def _run_one(sym, lane):
        if client.stopped:
            return None
        step = acquire.LANES[lane]
        req_bars = cold_defaults.get(lane, 168)
        last = ((cutoff_ms + 1) // step - 1) * step
        start = max(0, last - (req_bars - 1) * step)
        raw_new = []
        while start <= last:
            count = min(500, (last - start) // step + 1)
            end = start + count * step - 1
            payload = client.get('/api/v3/klines', {'symbol': sym, 'interval': lane, 'startTime': start, 'endTime': end, 'limit': count}, tag=f'spot_klines_{sym}_{lane}')
            if not isinstance(payload, list):
                raise ValueError('spot kline response must be array')
            parsed = core.parse_api_klines(payload)
            if any(r['t'] < start or r['t'] > end or r['t'] % step or r['ct'] != r['t'] + step - 1 or core._row_error(r) for r in parsed):
                raise ValueError('invalid spot kline response')
            raw_new.extend(parsed)
            start += count * step
        merged, rep = core.merge_klines_closed([], raw_new, cutoff_ms=cutoff_ms)
        cont = core.continuity_report(merged, lane)
        expected_open = ((cutoff_ms + 1) // step - 1) * step
        fresh = bool(merged) and merged[-1]['t'] == expected_open
        if rep['status'] == 'ok':
            if not merged or not fresh:
                rep['status'] = 'incomplete'
                rep['reason'] = 'missing expected latest closed spot bar'
            elif not cont['present']:
                rep['status'] = 'invalid'
                rep['reason'] = 'discontinuous closed spot history'
            elif len(merged) < req_bars:
                rep['status'] = 'partial_valid'
                rep['reason'] = 'fewer closed spot bars than requested'
        if rep['status'] not in ('ok', 'partial_valid'):
            return {**rep, 'continuity': cont, 'fresh_at_cutoff': fresh, 'published': False, 'written': 0}
        save_rep = core.save_klines_csv(str(out / f'spot_klines_{sym}_{lane}.csv'), merged, cutoff_ms=cutoff_ms)
        return {**rep, **save_rep, 'continuity': cont, 'fresh_at_cutoff': fresh, 'published': True}

    w = max(1, min(int(workers), 4))
    with concurrent.futures.ThreadPoolExecutor(max_workers=w) as pool:
        futs = {pool.submit(_run_one, s, l): (s, l) for s, l in tasks}
        for fut in concurrent.futures.as_completed(futs):
            s, l = futs[fut]
            try:
                res = fut.result()
                if res is not None:
                    results[(s, l)] = res
            except (core.ProviderDenied, core.BudgetExhausted, core.HttpStatusError, OSError, ValueError) as exc:
                errors.append({'symbol': s, 'lane': l, 'error': str(exc)})
    unpublished = [{'symbol': s, 'lane': l, 'reason': (results.get((s, l)) or {}).get('status', 'not_completed')}
                   for s, l in tasks if not (results.get((s, l)) or {}).get('published')]
    return {'status': 'ok' if not unpublished and not errors else 'incomplete', 'results': results, 'errors': errors, 'unpublished': unpublished}


POSITIONING_ENDPOINTS = {
    'oi': ('/futures/data/openInterestHist', 'timestamp', 500, True),
    'funding': ('/fapi/v1/fundingRate', 'fundingTime', 1000, False),
    'global_account_ls': ('/futures/data/globalLongShortAccountRatio', 'timestamp', 500, True),
    'top_pos_ls': ('/futures/data/topLongShortPositionRatio', 'timestamp', 500, True),
    'taker_ls': ('/futures/data/takerlongshortRatio', 'timestamp', 500, True),
    'oi_live': ('/fapi/v1/openInterest', 'time', None, False),
}


def positioning_watermark(rows, kind):
    """Last observation timestamp in retained positioning rows, or None.

    Used as the delta-fetch start (inclusive, so the overlap row is
    re-fetched and merge conflict detection still applies).
    """
    if kind not in POSITIONING_ENDPOINTS or not rows:
        return None
    key = POSITIONING_ENDPOINTS[kind][1]
    stamps = [int(r[key]) for r in rows if isinstance(r, dict) and type(r.get(key)) is int]
    return max(stamps) if stamps else None


def positioning(client, symbol, kind, cutoff_ms, limit=100, period=None, start_ms=None, *, clock_ms=None, oi_cache=None):
    """Explicit read-only positioning histories or live OI snapshot at cutoff."""
    bound_clock = clock_ms is not None
    if clock_ms is None:
        clock_ms = lambda: int(time.time() * 1000)
    if not valid_symbol(symbol):
        raise ValueError('invalid symbol')
    core._integer(cutoff_ms, 'cutoff_ms', 0)
    if kind not in POSITIONING_ENDPOINTS:
        raise ValueError('unknown kind')
    path, key, max_lim, needs_period = POSITIONING_ENDPOINTS[kind]
    spec = BINANCE_VERIFIED_SPECS_2026_12_31['endpoints'].get(path, {})
    auth_req = bool(spec.get('requires_api_key'))
    ts_conv = FUTURES_DATA_TIMESTAMP_CONVENTION.get(kind)
    if kind == 'oi_live':
        if oi_cache is not None:
            try:
                with oi_cache._conn() as _conn:
                    _lr = _conn.execute(
                        "SELECT open_interest_dec, exchange_time_ms, fetched_ms FROM oi_live_snapshots WHERE symbol=?",
                        (symbol,),
                    ).fetchone()
                _now_c = clock_ms()
                if _lr is not None and 0 <= _now_c - int(_lr[2]) <= 30_000 and int(_lr[1]) <= cutoff_ms:
                    from shared_evidence import timing as _timing
                    _raw_c = {'symbol': symbol, 'openInterest': _lr[0], 'time': int(_lr[1])}
                    return {
                        'kind': kind, 'symbol': symbol, 'source': 'local_oi_cache_wal', 'path': path,
                        'params': {'symbol': symbol}, 'retrieved_ms': int(_lr[2]), 'retrieved_from_cache': True,
                        'cutoff_ms': cutoff_ms, 'auth_requirement': auth_req,
                        'timing': _timing(int(_lr[1]), int(_lr[2]), decision_ms=cutoff_ms, now_ms=_now_c),
                        'rows': [_raw_c], 'received': 1,
                        'availability': 'instantaneous live OI snapshot from local cache; separate from closed anchor',
                    }
            except Exception:
                pass
        raw = client.get(path, {'symbol': symbol}, tag=f'{kind}_{symbol}')
        if not isinstance(raw, dict) or raw.get('symbol', symbol) != symbol or type(raw.get('time')) is not int:
            raise ValueError('invalid oi_live response')
        from shared_evidence import timing as _timing
        if callable(getattr(client, 'pop_cache_meta', None)):
            client.pop_cache_meta()  # oi_live is never deduped; drain for hygiene
        _retrieved = clock_ms()
        if oi_cache is not None:
            try:
                oi_cache.store_live_snapshot(symbol, raw, fetched_ms=_retrieved)
            except Exception:
                pass
        return {
            'kind': kind, 'symbol': symbol, 'source': 'Binance USD-M public REST', 'path': path,
            'params': {'symbol': symbol}, 'retrieved_ms': _retrieved, 'retrieved_from_cache': False, 'cutoff_ms': cutoff_ms,
            'auth_requirement': auth_req,
            'timing': _timing(raw['time'], _retrieved, decision_ms=cutoff_ms, now_ms=_retrieved),
            'rows': [raw], 'received': 1, 'availability': 'instantaneous live OI snapshot; separate from closed anchor',
        }
    core._integer(limit, 'limit')
    if limit > max_lim:
        raise ValueError(f'{kind} limit > {max_lim}')
    if needs_period:
        if period not in ('5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d'):
            raise ValueError(f'{kind} requires valid period')
    elif period is not None:
        raise ValueError(f'{kind} does not take period')
    if kind == 'oi' and oi_cache is not None:
        try:
            _step_c = _PERIOD_TO_MS[period]
            _q = oi_cache.query_history(
                symbol, period, as_of_ms=cutoff_ms, start_ms=start_ms, limit=limit,
                stale_after_ms=_step_c, now_ms=cutoff_ms,
            )
            if _q.get('status') == 'ok' and len(_q.get('rows') or ()) >= min(limit, 1):
                _crows = [
                    {
                        'symbol': r['symbol'],
                        'sumOpenInterest': r['sumOpenInterest'],
                        'sumOpenInterestValue': r['sumOpenInterestValue'],
                        'timestamp': r['timestamp'],
                        **({'CMCCirculatingSupply': r['CMCCirculatingSupply']} if r.get('CMCCirculatingSupply') is not None else {}),
                    }
                    for r in _q['rows']
                ]
                _avail_c = max(int(r['available_ms']) for r in _q['rows'])
                _obs_c = max(int(r['timestamp']) for r in _q['rows'])
                _now_c = clock_ms()
                from shared_evidence import timing as _timing
                return {
                    'kind': kind, 'symbol': symbol, 'source': 'local_oi_cache_wal', 'path': path,
                    'params': {'symbol': symbol, 'period': period, 'limit': limit, 'endTime': cutoff_ms, **({'startTime': start_ms} if start_ms is not None else {})},
                    'retrieved_ms': _avail_c, 'retrieved_from_cache': True, 'cutoff_ms': cutoff_ms,
                    'timestamp_convention': ts_conv, 'auth_requirement': auth_req,
                    'canonical_rows': normalize_futures_data_timestamps(_crows, kind, period),
                    'timing': _timing(_obs_c, _avail_c, decision_ms=cutoff_ms, now_ms=_now_c),
                    'rows': _crows, 'received': len(_crows),
                    'availability': 'point-in-time read from local OI SQLite WAL cache',
                }
        except Exception:
            pass
    params = {'symbol': symbol, 'limit': limit, 'endTime': cutoff_ms}
    if needs_period:
        params['period'] = period
    if start_ms is not None:
        core._integer(start_ms, 'start_ms', 0)
        if start_ms > cutoff_ms:
            raise ValueError('start after cutoff')
        params['startTime'] = start_ms
    raw = client.get(path, params, tag=f'{kind}_{symbol}')
    if not isinstance(raw, list) or any(not isinstance(r, dict) or r.get('symbol', symbol) != symbol for r in raw):
        raise ValueError('invalid history response')
    rows = sorted([r for r in raw if int(r[key]) <= cutoff_ms and (start_ms is None or int(r[key]) >= start_ms)], key=lambda r: int(r[key]))
    if len({int(r[key]) for r in rows}) != len(rows):
        raise ValueError('duplicate observation times')
    from shared_evidence import timing as _timing
    _now = clock_ms()
    # A dedup hit must carry the ORIGINAL fetch time as availability, not
    # the hit time; eligibility is judged at the original availability.
    _cache_meta = client.pop_cache_meta() if callable(getattr(client, 'pop_cache_meta', None)) else None
    _last_ret = client.last_retrieved_ms() if callable(getattr(client, 'last_retrieved_ms', None)) else None
    if _cache_meta:
        _retrieved = int(_cache_meta['retrieved_ms'])
    else:
        _retrieved = _now if bound_clock or _last_ret is None else int(_last_ret)
    if kind == 'oi' and oi_cache is not None and rows and not _cache_meta:
        try:
            oi_cache.store_hist_rows(symbol, period, rows, fetched_ms=_retrieved)
        except Exception:
            pass
    _obs_end = max((int(r[key]) for r in rows), default=None)
    out = {
        'kind': kind, 'symbol': symbol, 'source': 'Binance USD-M public REST', 'path': path, 'params': params,
        'retrieved_ms': _retrieved, 'retrieved_from_cache': bool(_cache_meta), 'cutoff_ms': cutoff_ms,
        'timestamp_convention': ts_conv, 'auth_requirement': auth_req,
        'timing': _timing(_obs_end, _retrieved, decision_ms=cutoff_ms, now_ms=_now),
        'rows': rows, 'received': len(raw),
        'availability': 'retrieved after/before cutoff as recorded; not proven historical as-of',
    }
    if ts_conv is not None and period is not None:
        out['canonical_rows'] = normalize_futures_data_timestamps(rows, kind, period)
    return out


def native_l2_depth_snapshot(client, symbol, *, limit=100, notionals_usd=(10000.0, 100000.0), operating_size_usd=None, cutoff_ms=None, clock=time.time):
    """Fetch public Binance Futures L2 depth through existing bounded client/pacing and compute
    qualified multi-tier slippage via c04_economics.compute_native_l2_slippage.
    """
    if not valid_symbol(symbol):
        raise ValueError(f'invalid symbol: {symbol}')
    if limit not in (5, 10, 20, 50, 100, 500, 1000):
        raise ValueError(f'unsupported Binance depth limit: {limit}')
    from c04_economics import compute_native_l2_slippage
    book = client.get('/fapi/v1/depth', {'symbol': symbol, 'limit': limit}, tag='native_l2_depth')
    obs_ms = int(clock() * 1000)
    return compute_native_l2_slippage(
        book,
        symbol,
        notionals_usd=notionals_usd,
        operating_size_usd=operating_size_usd,
        observed_ms=obs_ms,
        cutoff_ms=cutoff_ms,
    )
