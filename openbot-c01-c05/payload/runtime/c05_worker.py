"""Continuous Adaptive C05 Worker Loop & OpenBot Host Bridge (P06-A, Architecture D).

Runs a lightweight single-process event loop reusing `C05Runtime`,
`SharedEvidenceHub`, `C03BoundedClient`, `CollectorV4Reader`, and
`DailyBandwidthLedger`:

- Adaptive monitoring cadence driven by highest active `profile_tier`
  (`decision_critical` -> `active` -> `developing` -> `sentinel`).
- Targeted live native acquisition (optional Binance public `@bookTicker`
  WebSocket with measured wire-byte accounting + REST fallback via
  `C03BoundedClient`, plus on-demand L2 depth only when active/decision-critical).
- Scheduled short-lived WAL Collector V4 flow/profile refreshes (0 MB network).
- Automatic BTC/ETH rolling shock detection bumping `regime_revision` at
  detection time before any shared LLM reasoning completes.
- Strict non-blocking operation: Tier 1 deterministic stops, invalidations,
  management rules, and tick ingestion NEVER stall waiting on Tier 2/3 LLM
  consultations or overlapping handover compilations.
- Durable OpenBot host bridge (`host_requests` queue in SQLite + CLI
  `poll-requests` / `claim-request` / `host-prompt` / `submit-response` +
  optional signed webhook nudge) connecting real OpenBot host agents
  (`start_task` / `send_message`) without fabricating host invocation or
  unmeasured provider billing.

Hard structural lock: `execution_authorized=False` everywhere.
"""
from __future__ import annotations

import argparse
from collections import deque
import concurrent.futures
from contextlib import ExitStack, contextmanager
import copy
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
import urllib.parse
import urllib.request
import uuid

import c03_acquisition as acq
import c05_compiler as compiler
import c05_decision_evidence as dec_ev_mod
import c05_logging as log_mod
import c05_runtime as rt_mod
import c05_state_store as store_mod
import diagnostic_spans as spans_mod
import shared_evidence as se
from sqlite_readonly import stable_snapshot
from c05_state_store import (
    ACTIVE_PRE_ENTRY_STATES,
    C05StateError,
    OPEN_POSITION_STATES,
    TERMINAL_STATES,
)

EXIT_DUPLICATE_WORKER = 10
_STILL_ACTIVE_WIN32 = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STALE_CORRUPT_LOCK_GRACE_MS = 5_000


class WorkerAlreadyRunningError(C05StateError):
    """Raised when another live C05 worker already holds the single-instance lock."""

    def __init__(self, message: str, *, owner: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.owner = owner or {}


def _supervised_by_task_env() -> bool:
    """True when launched under the Windows Scheduled Task supervisor.

    RC7-S1-001: the legacy unquoted `set VAR=1 &&` launcher embedded a
    trailing space (`'1 '`), so normalize defensively before comparing.
    """
    return str(os.environ.get('C05_SUPERVISED_BY_TASK') or '').strip() == '1'


def _get_process_create_time(pid: int) -> Optional[float]:
    """Best-effort OS process start time (Unix seconds) to detect PID reuse safely."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == 'nt':
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return None
            try:
                ct = wintypes.FILETIME()
                et = wintypes.FILETIME()
                kt = wintypes.FILETIME()
                ut = wintypes.FILETIME()
                ok = kernel32.GetProcessTimes(
                    handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)
                )
                if not ok:
                    return None
                ticks = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
                # Windows FILETIME epoch is 1601-01-01 UTC in 100ns intervals
                return round((ticks - 116_444_736_000_000_000) / 10_000_000.0, 3)
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        stat_path = Path(f'/proc/{pid}/stat')
        if stat_path.is_file():
            raw = stat_path.read_text(encoding='utf-8', errors='replace')
            rp = raw.rfind(')')
            if rp > 0:
                fields = raw[rp + 2:].split()
                if len(fields) > 19:
                    return float(fields[19])
    except Exception:
        pass
    return None


def _is_pid_alive(pid: int) -> bool:
    """Cross-platform Windows-safe PID liveness check."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == 'nt':
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                err = ctypes.get_last_error()
                # ERROR_ACCESS_DENIED (5) means process exists under another token
                return err == 5
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return True
                return int(exit_code.value) == _STILL_ACTIVE_WIN32
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _normalize_db_path(db_path: Optional[Any]) -> Optional[str]:
    if db_path is None:
        return None
    return os.path.normcase(os.path.abspath(str(Path(db_path).resolve())))


def _try_os_lock_handle(fh) -> None:
    """Acquire non-blocking exclusive OS lock on byte 0 (Windows msvcrt / POSIX flock)."""
    if os.name == 'nt':
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_os_lock_handle(fh) -> None:
    """Release OS lock on byte 0."""
    if os.name == 'nt':
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class WorkerInstanceLock:
    """Lifetime OS-level single-instance file lock with sidecar metadata (RC5-F03).

    Uses mandatory byte-0 locking on Windows (`msvcrt.locking(..., LK_NBLCK, 1)`)
    and advisory exclusive locking on POSIX (`fcntl.flock(..., LOCK_EX | LOCK_NB)`)
    held on an open file handle for the entire worker lifetime. The OS kernel
    releases the lock automatically on abrupt termination/crash.

    The lockfile itself is NEVER unlinked or replaced, eliminating the stale-lock
    unlink race. Diagnostic owner metadata lives in `<lock>.meta.json` updated
    atomically while holding the OS lock so blocked readers never hit Windows
    mandatory byte-lock `PermissionError`.
    """

    def __init__(self, lock_path: Any, *, db_path: Optional[Any] = None, logger: Optional[log_mod.C05Logger] = None):
        self.lock_path = Path(lock_path).resolve()
        self.meta_path = self.lock_path.with_name(self.lock_path.name + '.meta.json')
        self.db_path = _normalize_db_path(db_path)
        self.logger = logger
        self._pid = os.getpid()
        self._token = uuid.uuid4().hex
        self._fh = None
        self._acquired = False
        self.recovered_stale_owner: Optional[Dict[str, Any]] = None

    @staticmethod
    def default_path_for_db(db_path: Any) -> Path:
        p = Path(db_path).resolve()
        return p.parent / f'{p.name}.worker.lock'

    def _read_meta_sidecar(self) -> Tuple[Optional[Dict[str, Any]], bool]:
        try:
            raw = self.meta_path.read_text(encoding='utf-8')
            data = json.loads(raw)
            return (data if isinstance(data, dict) else None), True
        except FileNotFoundError:
            return None, False
        except Exception:
            return None, True

    def _read_legacy_lock_owner(self, fh) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Read legacy owner JSON directly from our locked handle (safe; lock is already held)."""
        try:
            fh.seek(0)
            raw = fh.read(16_384)
            if not raw or not raw.strip():
                return None, False
            data = json.loads(raw.decode('utf-8', errors='replace'))
            return (data if isinstance(data, dict) else None), True
        except Exception:
            return None, True

    def _write_meta_sidecar(self, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        tmp = self.meta_path.with_name(f'.{self.meta_path.name}.{uuid.uuid4().hex[:10]}.tmp')
        try:
            with tmp.open('xb') as tf:
                tf.write(body)
                tf.flush()
                os.fsync(tf.fileno())
            import comp01_core as _core
            _core.atomic_replace_with_retry(tmp, self.meta_path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _remove_meta_sidecar_if_owned(self) -> None:
        owner, exists = self._read_meta_sidecar()
        if exists and isinstance(owner, dict) and owner.get('pid') == self._pid and owner.get('token') == self._token:
            try:
                self.meta_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _is_owner_stale(self, owner: Optional[Dict[str, Any]], *, file_exists: bool) -> Tuple[bool, str]:
        if not file_exists:
            return True, 'missing'
        if not owner:
            return True, 'corrupt_or_empty_stale'
        pid = owner.get('pid')
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return True, 'invalid_pid'
        if not _is_pid_alive(pid):
            return True, 'dead_pid'
        rec_ct = owner.get('create_time')
        cur_ct = _get_process_create_time(pid)
        if isinstance(rec_ct, (int, float)) and isinstance(cur_ct, (int, float)):
            # OS PID reuse check: materially different start times prove stale lock
            if abs(float(cur_ct) - float(rec_ct)) > 2.0:
                return True, 'pid_reused_create_time_mismatch'
        return False, 'alive'

    @staticmethod
    def stop_signal_path_for(lock_path: Any) -> Path:
        p = Path(lock_path).expanduser().resolve()
        return p.with_name(f'{p.name}.stop')

    def acquire(self) -> Dict[str, Any]:
        if self._acquired:
            raise WorkerAlreadyRunningError(f'Lock handle already acquired for {self.lock_path}')
        if self.lock_path.is_symlink() or self.meta_path.is_symlink():
            raise C05StateError(f'refusing symlink lock/meta path: {self.lock_path}')
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, 'O_BINARY'):
            flags |= os.O_BINARY
        fd = os.open(str(self.lock_path), flags, 0o600)
        fh = os.fdopen(fd, 'r+b', buffering=0)
        try:
            # Ensure at least 1 byte exists on Windows so byte-0 msvcrt lock operates on a concrete byte.
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b'\n')
                fh.flush()
            fh.seek(0)
            _try_os_lock_handle(fh)
        except OSError:
            try:
                fh.close()
            except OSError:
                pass
            owner, _ = self._read_meta_sidecar()
            if self.logger is not None:
                self.logger.warning(
                    'lock_duplicate_blocked',
                    lock_path=str(self.lock_path),
                    owner_pid=(owner or {}).get('pid'),
                    reason='os_lock_held',
                )
            raise WorkerAlreadyRunningError(
                f'C05 worker already running (lock={self.lock_path}, pid={(owner or {}).get("pid")}, reason=os_lock_held)',
                owner=owner,
            )

        # OS lock is held on `fh` from this point until release() or process exit.
        payload = {
            'pid': self._pid,
            'token': self._token,
            'started_ms': store_mod._now_ms(),
            'create_time': _get_process_create_time(self._pid),
            'hostname': socket.gethostname(),
            'db_path': self.db_path,
            'lock_mode': 'msvcrt_lk_nblck' if os.name == 'nt' else 'fcntl_flock',
        }
        try:
            prev_owner, meta_exists = self._read_meta_sidecar()
            legacy_owner, legacy_exists = self._read_legacy_lock_owner(fh)
            if not meta_exists and legacy_exists:
                prev_owner, meta_exists = legacy_owner, True
            if meta_exists:
                stale, reason = self._is_owner_stale(prev_owner, file_exists=True)
                if not stale:
                    reason = 'os_lock_released_prior_owner'
                self.recovered_stale_owner = {**(prev_owner or {}), 'stale_reason': reason}
                if self.logger is not None:
                    self.logger.warning(
                        'stale_lock_recovered',
                        lock_path=str(self.lock_path),
                        stale_pid=(prev_owner or {}).get('pid'),
                        stale_reason=reason,
                    )
            if legacy_exists:
                try:
                    fh.seek(0)
                    fh.truncate(0)
                except OSError:
                    pass
            self._write_meta_sidecar(payload)
            self._fh = fh
            self._acquired = True
            if self.logger is not None:
                self.logger.info(
                    'lock_acquired',
                    lock_path=str(self.lock_path),
                    pid=self._pid,
                    recovered_stale=bool(self.recovered_stale_owner),
                )
            return payload
        except Exception:
            try:
                _release_os_lock_handle(fh)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
            raise

    def release(self) -> None:
        if not self._acquired:
            return
        fh = self._fh
        self._fh = None
        self._acquired = False
        try:
            self._remove_meta_sidecar_if_owned()
            try:
                self.stop_signal_path_for(self.lock_path).unlink(missing_ok=True)
            except OSError:
                pass
            if fh is not None:
                try:
                    _release_os_lock_handle(fh)
                except OSError:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass
            if self.logger is not None:
                self.logger.info('lock_released', lock_path=str(self.lock_path), pid=self._pid)
        except OSError:
            pass

    def __enter__(self) -> 'WorkerInstanceLock':
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

TIER_INTERVAL_S = {
    'decision_critical': 1.5,
    'active': 5.0,
    'developing': 15.0,
    'sentinel': 30.0,
}

TIER_RANK = {'decision_critical': 0, 'active': 1, 'developing': 2, 'sentinel': 3}
# Binance USD-M Futures split combined-stream endpoints:
# - `/public/stream`: high-frequency public quote/orderbook streams (`@bookTicker`, `@depth`, etc.)
# - `/market/stream`: market data streams (`@markPrice@1s`, `@kline_1m`, etc.)
BINANCE_FAPI_WS_PUBLIC_BASE = 'wss://fstream.binance.com/public/stream?streams='
BINANCE_FAPI_WS_MARKET_BASE = 'wss://fstream.binance.com/market/stream?streams='
BINANCE_FAPI_WS_BASE = BINANCE_FAPI_WS_PUBLIC_BASE
_LOOPBACK_HOSTS = frozenset(('127.0.0.1', 'localhost', '::1'))


def ws_channel_for_stream(stream: str) -> str:
    """Route a Binance USD-M stream name to `'public'` or `'market'`."""
    s = str(stream or '').strip().lower()
    if '@markprice' in s or '@kline' in s or '@aggtrade' in s or '@trade' in s or '@ticker' in s or '@miniticker' in s or '@forceorder' in s:
        return 'market'
    return 'public'


def _ws_stream_kind(stream: str) -> str:
    s = str(stream or '').strip().lower()
    if '@markprice@1s' in s:
        return 'markPrice'
    if '@markprice' in s:
        return 'markPrice_3s'
    if '@miniticker' in s:
        return 'miniTicker'
    if '@kline' in s:
        return 'kline_1m'
    if '@bookticker' in s:
        return 'bookTicker'
    return 'other'


def _ws_stream_symbol(stream: str) -> str:
    s = str(stream or '').strip()
    if '@' in s:
        return s.split('@', 1)[0].upper()
    return s.upper()


RECOVERY_ACTIVE_STATES = frozenset((
    'ARMED', 'CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED',
    'SIM_PARTIAL_FILL', 'SIM_POSITION_OPEN', 'SIM_PARTIAL_EXIT',
))


def _is_loopback_webhook(url: Optional[str]) -> bool:
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(str(url))
        host = (parsed.hostname or '').strip().lower()
        return host in _LOOPBACK_HOSTS
    except Exception:
        return False


class BinanceBookTickerWS:
    """Optional background daemon thread streaming Binance USD-M public and market WebSockets.

    - Routes `<sym>@bookTicker` to `wss://fstream.binance.com/public/stream?streams=...`.
    - Routes `<sym>@markPrice@1s` and targeted `<sym>@kline_1m` to
      `wss://fstream.binance.com/market/stream?streams=...`.
    - Maintains dynamic per-channel SUBSCRIBE/UNSUBSCRIBE updates, independent reconnects,
      per-stream-kind freshness / silence detection (preventing connected-but-silent streams
      from appearing healthy), and buffered UTF-8 payload byte accounting (zero per-frame SQLite writes).
    """

    def __init__(
        self,
        hub: rt_mod.SharedEvidenceHub,
        symbols_fn: Callable[[], List[str]],
        *,
        kline_symbols_fn: Optional[Callable[[], List[str]]] = None,
        mark_price_symbols_fn: Optional[Callable[[], List[str]]] = None,
        mark_price_3s_symbols_fn: Optional[Callable[[], List[str]]] = None,
        mini_ticker_symbols_fn: Optional[Callable[[], List[str]]] = None,
        open_position_symbols_fn: Optional[Callable[[], Iterable[str]]] = None,
        budget_ledger: Optional[se.DailyBandwidthLedger] = None,
        collector_v4_path: Optional[Any] = None,
        peer_ledger_paths: Tuple[Any, ...] = (),
        require_collector: Optional[bool] = None,
        collector_stale_ms: int = se.DEFAULT_COLLECTOR_STALE_MS,
        ws_slice_bytes: int = 512 * 1024,
        ws_reconcile_bytes_threshold: int = 64 * 1024,
        ws_reconcile_interval_s: float = 15.0,
        ws_budget_retry_delay_s: float = 30.0,
        clock_ms_fn: Optional[Callable[[], int]] = None,
        reconnect_delay_s: float = 3.0,
        max_reconnect_delay_s: float = 60.0,
        book_ticker_silence_s: float = 20.0,
        mark_price_silence_s: float = 15.0,
        mark_price_3s_silence_s: float = 30.0,
        mini_ticker_silence_s: float = 20.0,
        kline_silence_s: float = 90.0,
    ):
        self.hub = hub
        self.symbols_fn = symbols_fn
        self.kline_symbols_fn = kline_symbols_fn
        self.mark_price_symbols_fn = mark_price_symbols_fn
        self.mark_price_3s_symbols_fn = mark_price_3s_symbols_fn
        self.mini_ticker_symbols_fn = mini_ticker_symbols_fn
        self.open_position_symbols_fn = open_position_symbols_fn
        self.budget_ledger = budget_ledger
        self.collector_v4_path = collector_v4_path
        self.peer_ledger_paths = tuple(peer_ledger_paths or ())
        self.require_collector = require_collector
        self.collector_stale_ms = int(collector_stale_ms)
        self.ws_slice_bytes = max(16 * 1024, int(ws_slice_bytes))
        self.ws_reconcile_bytes_threshold = max(4 * 1024, int(ws_reconcile_bytes_threshold))
        self.ws_reconcile_interval_s = max(1.0, float(ws_reconcile_interval_s))
        self.ws_budget_retry_delay_s = max(1.0, float(ws_budget_retry_delay_s))
        self._clock_ms_fn = clock_ms_fn
        self.reconnect_delay_s = float(reconnect_delay_s)
        self.max_reconnect_delay_s = max(float(reconnect_delay_s), float(max_reconnect_delay_s))
        self.silence_timeouts_ms = {
            'bookTicker': int(max(1.0, float(book_ticker_silence_s)) * 1000),
            'markPrice': int(max(1.0, float(mark_price_silence_s)) * 1000),
            'markPrice_3s': int(max(3.0, float(mark_price_3s_silence_s)) * 1000),
            'miniTicker': int(max(2.0, float(mini_ticker_silence_s)) * 1000),
            'kline_1m': int(max(1.0, float(kline_silence_s)) * 1000),
        }
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state_lock = threading.Lock()
        self.connected = False
        self.frames_received = 0
        self.book_ticker_frames_received = 0
        self.kline_frames_received = 0
        self.mark_price_frames_received = 0
        self.mini_ticker_frames_received = 0
        self.bytes_received = 0
        self.bytes_sent = 0
        self.reconnect_count = 0
        self.silent_reconnect_count = 0
        self.selective_resub_count = 0
        self.recovery_attempts = 0
        self.recovery_successes = 0
        self.recovery_failures = 0
        self.overload_events = 0
        self.rejected_invalid_frames = 0
        self.dynamic_sub_updates = 0
        self.ws_budget_denials = 0
        self.ws_reconciliations = 0
        self.ws_budget_degraded = False
        self.ws_budget_paused = False
        self.ws_last_budget_reason: Optional[str] = None
        self.ws_shed_normal_streams: Tuple[str, ...] = ()
        self.ws_protective_streams_preserved: Tuple[str, ...] = ()
        self._channel_reservations: Dict[str, Optional[Dict[str, Any]]] = {'public': None, 'market': None}
        self._channel_unreconciled: Dict[str, Dict[str, int]] = {
            'public': {'rx': 0, 'tx': 0, 'last_reconcile_ms': 0},
            'market': {'rx': 0, 'tx': 0, 'last_reconcile_ms': 0},
        }
        self._channel_budget_denials: Dict[str, int] = {'public': 0, 'market': 0}
        self._sub_msg_id = 0
        self._sub_check_interval_s = 2.0
        min_sil_s = min(v / 1000.0 for v in self.silence_timeouts_ms.values())
        self._watchdog_interval_s = max(0.25, min(2.0, min_sil_s / 2.0))
        self.last_error: Optional[str] = None
        self._active_streams: Tuple[str, ...] = ()
        self._last_stream_frame_ms: Dict[str, Optional[int]] = {
            'bookTicker': None,
            'markPrice': None,
            'markPrice_3s': None,
            'miniTicker': None,
            'kline_1m': None,
        }
        self._symbol_streams: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._pending_controls: Dict[int, Dict[str, Any]] = {}
        self._last_resub_ms: Dict[Tuple[str, str], int] = {}
        self._recent_reconnects: deque = deque(maxlen=32)
        self._unprocessed_outages: deque = deque(maxlen=32)
        self._channels: Dict[str, Dict[str, Any]] = {
            ch: {
                'connected': False,
                'connected_ms': None,
                'disconnected_ms': None,
                'active_streams': (),
                'frames_received': 0,
                'bytes_received': 0,
                'bytes_sent': 0,
                'last_frame_ms': None,
                'reconnect_count': 0,
                'silent_reconnect_count': 0,
                'selective_resub_count': 0,
                'consecutive_failures': 0,
                'dynamic_sub_updates': 0,
                'last_error': None,
                'last_close_code': None,
                'last_close_reason': None,
                'last_reconnect_initiator': None,
                'kind_subscribed_ms': {},
            }
            for ch in ('public', 'market')
        }

    def _now_ws_ms(self) -> int:
        return int(self._clock_ms_fn()) if callable(self._clock_ms_fn) else store_mod._now_ms()

    def next_reconnect_delay_s(self, channel: str, *, consecutive_failures: Optional[int] = None) -> float:
        """Bounded exponential reconnect backoff (WP2.3)."""
        with self._state_lock:
            fails = int(consecutive_failures) if consecutive_failures is not None else int(self._channels.get(channel, {}).get('consecutive_failures') or 1)
        fails = max(1, fails)
        return float(min(self.max_reconnect_delay_s, self.reconnect_delay_s * (2 ** min(fails - 1, 5))))

    def next_budget_backoff_s(self, channel: str) -> float:
        """Bounded backoff when WS admission is paused by shared budget exhaustion (no retry storms)."""
        with self._state_lock:
            denials = max(1, int(self._channel_budget_denials.get(channel, 1)))
        return float(min(max(self.max_reconnect_delay_s, self.ws_budget_retry_delay_s * 4.0),
                         self.ws_budget_retry_delay_s * (2 ** min(denials - 1, 3))))

    def _open_position_symbol_set(self) -> set:
        if not callable(self.open_position_symbols_fn):
            return set()
        try:
            return {str(s).upper() for s in (self.open_position_symbols_fn() or ()) if s}
        except Exception:
            return set()

    def admit_ws_streams(
        self,
        channel: str,
        desired: Iterable[str],
        *,
        now_ms: Optional[int] = None,
        v4_summary: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Bounded pre-connect/subscribe/reconnect WS admission against the shared ledger (WP3 D18).

        Streaming cannot reserve infinite unknown bytes; each admission reserves one bounded
        slice (`ws_slice_bytes`) and reconciles incrementally. When soft/unknown budget denies
        normal subscriptions, normal streams are shed cleanly while open-position protective
        subscriptions survive via the dedicated critical protection reserve. At hard 135 MB
        exhaustion, streaming pauses cleanly with bounded backoff (zero retry storms).
        """
        des = tuple(sorted(set(str(s) for s in desired if s)))
        now = self._now_ws_ms() if now_ms is None else int(now_ms)
        if not des:
            return {
                'admitted': False, 'streams': (), 'shed_streams': (), 'protective_streams': (),
                'priority': 'normal', 'degraded': False, 'paused': False, 'reason': 'empty_streams',
                'reservation': None, 'backoff_s': 0.5,
            }
        ledger = self.budget_ledger
        if ledger is None:
            return {
                'admitted': True, 'streams': des, 'shed_streams': (), 'protective_streams': (),
                'priority': 'normal', 'degraded': False, 'paused': False, 'reason': 'unconfigured_ledger',
                'reservation': None, 'backoff_s': 0.0,
            }

        open_syms = self._open_position_symbol_set()
        protective = tuple(s for s in des if _ws_stream_symbol(s) in open_syms)
        normal = tuple(s for s in des if _ws_stream_symbol(s) not in open_syms)

        # If a reservation is already active for this channel and matches or exceeds needed priority, reuse it
        with self._state_lock:
            existing_res = self._channel_reservations.get(channel)
            if existing_res is not None and int(existing_res.get('expires_ms') or 0) > now:
                ex_prio = str(existing_res.get('priority') or 'normal')
                if ex_prio == 'normal':
                    return {
                        'admitted': True, 'streams': des, 'shed_streams': (), 'protective_streams': protective,
                        'priority': 'normal', 'degraded': False, 'paused': False, 'reason': 'active_slice_reused',
                        'reservation': existing_res, 'backoff_s': 0.0,
                    }

        def _try_reserve(prio: str, slice_b: int):
            return ledger.reserve_budget(
                'c05_ws',
                slice_b,
                priority=prio,
                now_ms=now,
                ttl_ms=max(30_000, int(self.ws_reconcile_interval_s * 4000)),
                endpoint=f'ws:{channel}',
                collector_v4_path=self.collector_v4_path,
                v4_summary=v4_summary,
                require_collector=self.require_collector,
                collector_stale_ms=self.collector_stale_ms,
                peer_ledger_paths=self.peer_ledger_paths,
            )

        if normal:
            try:
                res = _try_reserve('normal', self.ws_slice_bytes)
                with self._state_lock:
                    self._channel_reservations[channel] = res
                    self._channel_unreconciled[channel]['last_reconcile_ms'] = now
                    self._channel_budget_denials[channel] = 0
                    self.ws_budget_degraded = False
                    self.ws_budget_paused = False
                    self.ws_last_budget_reason = None
                    self.ws_shed_normal_streams = ()
                    self.ws_protective_streams_preserved = protective
                return {
                    'admitted': True, 'streams': des, 'shed_streams': (), 'protective_streams': protective,
                    'priority': 'normal', 'degraded': False, 'paused': False, 'reason': 'admitted_normal',
                    'reservation': res, 'backoff_s': 0.0,
                }
            except se.BudgetRestrictedError as exc:
                reason = str(exc)
                with self._state_lock:
                    self.ws_budget_denials += 1
                    self._channel_budget_denials[channel] = int(self._channel_budget_denials.get(channel, 0)) + 1
                    self.ws_budget_degraded = True
                    self.ws_last_budget_reason = reason
                    self.ws_shed_normal_streams = normal
                if protective:
                    try:
                        res_c = _try_reserve('critical', min(self.ws_slice_bytes, 256 * 1024))
                        with self._state_lock:
                            self._channel_reservations[channel] = res_c
                            self._channel_unreconciled[channel]['last_reconcile_ms'] = now
                            self.ws_budget_paused = False
                            self.ws_protective_streams_preserved = protective
                        return {
                            'admitted': True, 'streams': protective, 'shed_streams': normal,
                            'protective_streams': protective, 'priority': 'critical',
                            'degraded': True, 'paused': False, 'reason': f'degraded_protective_only:{reason}',
                            'reservation': res_c, 'backoff_s': 0.0,
                        }
                    except se.BudgetRestrictedError as exc_c:
                        reason_c = str(exc_c)
                        with self._state_lock:
                            self.ws_budget_denials += 1
                            self._channel_budget_denials[channel] = int(self._channel_budget_denials.get(channel, 0)) + 1
                            self.ws_budget_paused = True
                            self.ws_last_budget_reason = reason_c
                            self.ws_protective_streams_preserved = ()
                        return {
                            'admitted': False, 'streams': (), 'shed_streams': des,
                            'protective_streams': (), 'priority': 'critical',
                            'degraded': True, 'paused': True, 'reason': reason_c,
                            'reservation': None, 'backoff_s': self.next_budget_backoff_s(channel),
                        }
                with self._state_lock:
                    self.ws_budget_paused = True
                    self.ws_protective_streams_preserved = ()
                return {
                    'admitted': False, 'streams': (), 'shed_streams': normal,
                    'protective_streams': (), 'priority': 'normal',
                    'degraded': True, 'paused': True, 'reason': reason,
                    'reservation': None, 'backoff_s': self.next_budget_backoff_s(channel),
                }

        # Only protective (open-position) streams requested: admit via critical protection reserve.
        try:
            res_c = _try_reserve('critical', min(self.ws_slice_bytes, 256 * 1024))
            with self._state_lock:
                self._channel_reservations[channel] = res_c
                self._channel_unreconciled[channel]['last_reconcile_ms'] = now
                self._channel_budget_denials[channel] = 0
                self.ws_budget_paused = False
                self.ws_protective_streams_preserved = protective
            return {
                'admitted': True, 'streams': protective, 'shed_streams': (),
                'protective_streams': protective, 'priority': 'critical',
                'degraded': False, 'paused': False, 'reason': 'admitted_critical_protective',
                'reservation': res_c, 'backoff_s': 0.0,
            }
        except se.BudgetRestrictedError as exc_c:
            reason_c = str(exc_c)
            with self._state_lock:
                self.ws_budget_denials += 1
                self._channel_budget_denials[channel] = int(self._channel_budget_denials.get(channel, 0)) + 1
                self.ws_budget_degraded = True
                self.ws_budget_paused = True
                self.ws_last_budget_reason = reason_c
                self.ws_protective_streams_preserved = ()
            return {
                'admitted': False, 'streams': (), 'shed_streams': protective,
                'protective_streams': (), 'priority': 'critical',
                'degraded': True, 'paused': True, 'reason': reason_c,
                'reservation': None, 'backoff_s': self.next_budget_backoff_s(channel),
            }

    def reconcile_ws_budget(
        self,
        channel: str,
        *,
        now_ms: Optional[int] = None,
        force: bool = False,
        release_if_idle: bool = False,
        desired_streams: Optional[Iterable[str]] = None,
        v4_summary: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Periodically flush & reconcile actual WS RX+TX bytes into bandwidth_ledger.sqlite3.

        Re-checks bounded admission for the next streaming slice when continuing so mid-stream
        exhaustion triggers controlled degrade (shedding normal subscriptions) or clean disconnect.
        """
        ledger = self.budget_ledger
        if ledger is None:
            return None
        now = self._now_ws_ms() if now_ms is None else int(now_ms)
        with self._state_lock:
            u = self._channel_unreconciled[channel]
            res = self._channel_reservations.get(channel)
            accum = int(u['rx']) + int(u['tx'])
            elapsed_ms = now - int(u['last_reconcile_ms'] or 0)
            needs = (
                force
                or release_if_idle
                or accum >= self.ws_reconcile_bytes_threshold
                or (res is not None and elapsed_ms >= int(self.ws_reconcile_interval_s * 1000))
                or (res is not None and now >= int(res.get('expires_ms') or 0) - 5_000)
            )
            if not needs:
                return None
            rx_snap, tx_snap = int(u['rx']), int(u['tx'])
            u['rx'] = 0
            u['tx'] = 0
            u['last_reconcile_ms'] = now
            self._channel_reservations[channel] = None

        # Flush buffered WS bytes durably before reconciling reservation (safe across restart).
        try:
            self.hub.flush_bandwidth(ts_ms=now)
        except Exception:
            pass
        hub_has_same_ledger = (
            self.hub.bandwidth_ledger is not None
            and Path(self.hub.bandwidth_ledger.path).resolve() == Path(ledger.path).resolve()
        )
        rec_out = None
        if res is not None:
            try:
                rec_out = ledger.reconcile_reservation(
                    res['reservation_id'],
                    bytes_rx=rx_snap if (rx_snap > 0 or tx_snap == 0) else 0,
                    bytes_tx=tx_snap,
                    now_ms=now,
                    record_event=not hub_has_same_ledger,
                    already_recorded_in_events=hub_has_same_ledger,
                    transport='ws',
                    component='c05_ws',
                    endpoint=f'ws:{channel}',
                    release_only=(release_if_idle and rx_snap == 0 and tx_snap == 0),
                )
                with self._state_lock:
                    self.ws_reconciliations += 1
            except Exception:
                pass
        if release_if_idle:
            return {'action': 'released', 'reconciled': rec_out, 'rx_bytes': rx_snap, 'tx_bytes': tx_snap}
        if desired_streams is None:
            with self._state_lock:
                desired_streams = self._channels[channel]['active_streams']
        adm = self.admit_ws_streams(channel, desired_streams, now_ms=now, v4_summary=v4_summary)
        if not adm['admitted']:
            return {'action': 'disconnect', 'admission': adm, 'reconciled': rec_out, 'rx_bytes': rx_snap, 'tx_bytes': tx_snap}
        if adm['degraded']:
            return {'action': 'degrade', 'admission': adm, 'reconciled': rec_out, 'rx_bytes': rx_snap, 'tx_bytes': tx_snap}
        return {'action': 'continue', 'admission': adm, 'reconciled': rec_out, 'rx_bytes': rx_snap, 'tx_bytes': tx_snap}

    def register_pending_control(self, cmd: Dict[str, Any], *, channel: str, sent_ms: Optional[int] = None) -> None:
        ts = store_mod._now_ms() if sent_ms is None else int(sent_ms)
        cid = cmd.get('id')
        raw_tx = len(json.dumps(cmd, separators=(',', ':')).encode('utf-8'))
        with self._state_lock:
            self.bytes_sent += raw_tx
            ch = self._channels.get(channel)
            if ch is not None:
                ch['bytes_sent'] += raw_tx
            if channel in self._channel_unreconciled:
                self._channel_unreconciled[channel]['tx'] += raw_tx
            if isinstance(cid, int):
                self._pending_controls[cid] = {
                    'id': cid,
                    'channel': channel,
                    'method': cmd.get('method'),
                    'params': list(cmd.get('params') or ()),
                    'sent_ms': ts,
                    'ack_received': False,
                    'ack_ms': None,
                    'ack_error': None,
                }
            if cmd.get('method') == 'SUBSCRIBE':
                for s in cmd.get('params') or ():
                    sym, kind = _ws_stream_symbol(s), _ws_stream_kind(s)
                    entry = self._symbol_streams.setdefault((sym, kind), {
                        'symbol': sym, 'kind': kind, 'channel': channel, 'stream': s,
                        'frame_count': 0, 'bytes_received': 0, 'resub_attempts': 0,
                        'last_observation_ms': None, 'last_receipt_ms': None,
                    })
                    entry.update({
                        'channel': channel, 'stream': s, 'subscribed': True,
                        'subscribe_sent_ms': ts, 'ack_received': False, 'ack_ms': None, 'ack_error': None,
                    })
            elif cmd.get('method') == 'UNSUBSCRIBE':
                for s in cmd.get('params') or ():
                    sym, kind = _ws_stream_symbol(s), _ws_stream_kind(s)
                    if (sym, kind) in self._symbol_streams:
                        self._symbol_streams[(sym, kind)]['subscribed'] = False
        try:
            self.hub.record_ws_bytes(0, bytes_tx=raw_tx, ts_ms=ts, note=f'binance_ws_ctrl_{str(cmd.get("method") or "cmd").lower()}', stream_kind='control')
        except Exception:
            pass

    def pop_unprocessed_outages(self) -> List[Dict[str, Any]]:
        """Consume recorded real WS transport outages since last check (for WP2.1)."""
        with self._state_lock:
            out = list(self._unprocessed_outages)
            self._unprocessed_outages.clear()
            return out

    def public_streams(self) -> Tuple[str, ...]:
        return tuple(s for s in self.desired_streams() if ws_channel_for_stream(s) == 'public')

    def market_streams(self) -> Tuple[str, ...]:
        return tuple(s for s in self.desired_streams() if ws_channel_for_stream(s) == 'market')

    def _sync_aggregate_locked(self) -> None:
        self._active_streams = tuple(sorted(
            set(self._channels['public']['active_streams']) | set(self._channels['market']['active_streams'])
        ))
        self.connected = any(bool(c['connected']) for c in self._channels.values())

    def ws_health(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Compute per-channel, per-stream-kind, and per-(symbol, stream) liveness (WP2.3)."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        with self._state_lock:
            pub_des = self.public_streams()
            mkt_des = self.market_streams()
            desired_by_ch = {'public': pub_des, 'market': mkt_des}
            silent_streams: List[str] = []
            silent_symbol_streams: List[str] = []
            channels_out: Dict[str, Dict[str, Any]] = {}
            all_required_ok = True
            any_required = False
            for ch in ('public', 'market'):
                st = self._channels[ch]
                des = desired_by_ch[ch]
                active = st['active_streams'] or ()
                is_req = bool(des)
                if is_req:
                    any_required = True
                ch_silent_kinds: List[str] = []
                ch_silent_syms: List[str] = []
                if is_req and st['connected'] and st['connected_ms'] is not None:
                    req_streams = active or des
                    req_kinds = sorted({_ws_stream_kind(s) for s in req_streams} - {'other'})
                    for kind in req_kinds:
                        lim_ms = self.silence_timeouts_ms.get(kind, 30_000)
                        last_k = self._last_stream_frame_ms.get(kind)
                        sub_k = (st.get('kind_subscribed_ms') or {}).get(kind) or st['connected_ms']
                        ref_ms = max(int(sub_k), int(last_k)) if last_k is not None else int(sub_k)
                        if (now - ref_ms) > lim_ms:
                            ch_silent_kinds.append(kind)
                    # Per-(symbol, stream_kind) silence detection so a single silent symbol is NEVER hidden!
                    kind_counts: Dict[str, int] = {}
                    for s in req_streams:
                        k_c = _ws_stream_kind(s)
                        kind_counts[k_c] = kind_counts.get(k_c, 0) + 1
                    for s in req_streams:
                        sym = _ws_stream_symbol(s)
                        kind = _ws_stream_kind(s)
                        if kind == 'other':
                            continue
                        lim_ms = self.silence_timeouts_ms.get(kind, 30_000)
                        ss = self._symbol_streams.get((sym, kind))
                        kind_sub = int((st.get('kind_subscribed_ms') or {}).get(kind) or st['connected_ms'])
                        sub_ref = max(int((ss or {}).get('subscribe_sent_ms') or 0), kind_sub)
                        last_r = (ss or {}).get('last_receipt_ms')
                        if kind_counts.get(kind, 0) == 1:
                            last_k = self._last_stream_frame_ms.get(kind)
                            cands = [sub_ref]
                            if last_r is not None:
                                cands.append(int(last_r))
                            if last_k is not None:
                                cands.append(int(last_k))
                            ref_ms = max(cands)
                        else:
                            ref_ms = max(sub_ref, int(last_r)) if last_r is not None else sub_ref
                        if (now - ref_ms) > lim_ms:
                            tag = f'{sym}:{kind}'
                            ch_silent_syms.append(tag)
                            if ss is not None and ss.get('silent_since_ms') is None:
                                ss['silent_since_ms'] = ref_ms + lim_ms
                silent_streams.extend(ch_silent_kinds)
                silent_symbol_streams.extend(ch_silent_syms)
                ch_healthy = (not is_req) or (bool(st['connected']) and not ch_silent_kinds and not ch_silent_syms)
                if not ch_healthy:
                    all_required_ok = False
                channels_out[ch] = {
                    'required': is_req,
                    'connected': bool(st['connected']),
                    'healthy': ch_healthy,
                    'subscribed_count': len(active),
                    'desired_count': len(des),
                    'frames_received': int(st['frames_received']),
                    'bytes_received': int(st['bytes_received']),
                    'bytes_sent': int(st['bytes_sent']),
                    'last_frame_ms': st['last_frame_ms'],
                    'silent_stream_kinds': ch_silent_kinds,
                    'silent_symbol_streams': ch_silent_syms,
                    'reconnect_count': int(st['reconnect_count']),
                    'silent_reconnect_count': int(st['silent_reconnect_count']),
                    'selective_resub_count': int(st['selective_resub_count']),
                    'consecutive_failures': int(st['consecutive_failures']),
                    'dynamic_sub_updates': int(st['dynamic_sub_updates']),
                    'last_error': st['last_error'],
                    'last_close_code': st['last_close_code'],
                    'last_close_reason': st['last_close_reason'],
                    'last_reconnect_initiator': st['last_reconnect_initiator'],
                }
            overall_healthy = bool(any_required and all_required_ok)
            sym_summary = {
                f'{sym}:{kind}': {
                    'channel': v.get('channel'),
                    'stream': v.get('stream'),
                    'subscribed': bool(v.get('subscribed')),
                    'ack_received': bool(v.get('ack_received')),
                    'ack_error': v.get('ack_error'),
                    'last_observation_ms': v.get('last_observation_ms'),
                    'last_receipt_ms': v.get('last_receipt_ms'),
                    'frame_count': int(v.get('frame_count') or 0),
                    'bytes_received': int(v.get('bytes_received') or 0),
                    'resub_attempts': int(v.get('resub_attempts') or 0),
                }
                for (sym, kind), v in sorted(self._symbol_streams.items())
            }
            return {
                'healthy': overall_healthy,
                'socket_connected': bool(self._channels['public']['connected'] or self._channels['market']['connected']),
                'public_connected': bool(self._channels['public']['connected']),
                'market_connected': bool(self._channels['market']['connected']),
                'public_state': (
                    'connected' if self._channels['public']['connected']
                    else ('idle_no_desired_streams' if not self._channels['public'].get('desired_streams') else 'disconnected')
                ),
                'market_state': (
                    'connected' if self._channels['market']['connected']
                    else ('idle_no_desired_streams' if not self._channels['market'].get('desired_streams') else 'disconnected')
                ),
                'silent_streams': sorted(set(silent_streams)),
                'silent_symbol_streams': sorted(set(silent_symbol_streams)),
                'last_stream_frame_ms': dict(self._last_stream_frame_ms),
                'frames_received': int(self.frames_received),
                'book_ticker_frames_received': int(self.book_ticker_frames_received),
                'mark_price_frames_received': int(self.mark_price_frames_received),
                'mini_ticker_frames_received': int(self.mini_ticker_frames_received),
                'kline_frames_received': int(self.kline_frames_received),
                'bytes_received': int(self.bytes_received),
                'bytes_sent': int(self.bytes_sent),
                'silent_reconnect_count': int(self.silent_reconnect_count),
                'selective_resub_count': int(self.selective_resub_count),
                'recovery_attempts': int(self.recovery_attempts),
                'recovery_successes': int(self.recovery_successes),
                'recovery_failures': int(self.recovery_failures),
                'overload_events': int(self.overload_events),
                'rejected_invalid_frames': int(self.rejected_invalid_frames),
                'budget_degraded': bool(self.ws_budget_degraded),
                'budget_paused': bool(self.ws_budget_paused),
                'budget_denials': int(self.ws_budget_denials),
                'budget_reconciliations': int(self.ws_reconciliations),
                'last_budget_reason': self.ws_last_budget_reason,
                'shed_normal_streams': list(self.ws_shed_normal_streams),
                'protective_streams_preserved': list(self.ws_protective_streams_preserved),
                'recent_reconnects': list(self._recent_reconnects),
                'symbol_streams': sym_summary,
                'channels': channels_out,
            }

    @property
    def healthy(self) -> bool:
        return bool(self.ws_health()['healthy'])

    def desired_streams(self) -> Tuple[str, ...]:
        quote_raw = self.symbols_fn() if callable(self.symbols_fn) else ()
        mark_1s_raw = self.mark_price_symbols_fn() if callable(self.mark_price_symbols_fn) else ()
        mark_3s_raw = self.mark_price_3s_symbols_fn() if callable(self.mark_price_3s_symbols_fn) else ()
        mini_raw = self.mini_ticker_symbols_fn() if callable(self.mini_ticker_symbols_fn) else ()
        quote_syms = sorted({s.lower() for s in (quote_raw or ()) if s})
        mark_1s_syms = sorted({s.lower() for s in (mark_1s_raw or ()) if s})
        mark_3s_syms = sorted({s.lower() for s in (mark_3s_raw or ()) if s and s.lower() not in mark_1s_syms})
        # Preserve legacy behavior when mark_price_3s_symbols_fn is not configured (don't duplicate quote_syms on markPrice@1s unless explicitly requested)
        if not callable(self.mark_price_3s_symbols_fn) and not callable(self.mini_ticker_symbols_fn):
            mark_1s_syms = [s for s in mark_1s_syms if s not in quote_syms]
        mini_syms = sorted({s.lower() for s in (mini_raw or ()) if s and s.lower() not in quote_syms})
        if not quote_syms and not mark_1s_syms and not mark_3s_syms and not mini_syms:
            if callable(self.mark_price_3s_symbols_fn):
                mark_3s_syms = ['btcusdt', 'ethusdt']
            elif callable(self.mark_price_symbols_fn):
                mark_1s_syms = ['btcusdt', 'ethusdt']
            else:
                quote_syms = ['btcusdt', 'ethusdt']
        kline_syms = sorted({s.lower() for s in (self.kline_symbols_fn() if callable(self.kline_symbols_fn) else ()) if s})
        return tuple([
            *(f'{s}@bookTicker' for s in quote_syms),
            *(f'{s}@markPrice@1s' for s in mark_1s_syms),
            *(f'{s}@markPrice' for s in mark_3s_syms),
            *(f'{s}@miniTicker' for s in mini_syms),
            *(f'{s}@kline_1m' for s in kline_syms),
        ])

    def build_stream_diff_commands(
        self,
        current_streams: Iterable[str],
        desired_streams: Iterable[str],
    ) -> List[Dict[str, Any]]:
        """Build Binance combined-stream JSON SUBSCRIBE/UNSUBSCRIBE frames without tearing down the socket (WP2 2.03)."""
        cur = set(current_streams)
        des = set(desired_streams)
        to_add = sorted(des - cur)
        to_rem = sorted(cur - des)
        cmds: List[Dict[str, Any]] = []
        if to_add:
            self._sub_msg_id += 1
            cmds.append({'method': 'SUBSCRIBE', 'params': to_add, 'id': self._sub_msg_id})
        if to_rem:
            self._sub_msg_id += 1
            cmds.append({'method': 'UNSUBSCRIBE', 'params': to_rem, 'id': self._sub_msg_id})
        return cmds

    def _record_stream_frame(
        self,
        channel: str,
        kind: str,
        nbytes: int,
        ts_avail: int,
        *,
        symbol: Optional[str] = None,
        obs_ms: Optional[int] = None,
        stream: Optional[str] = None,
    ) -> bool:
        """Record a received stream frame; reject future/out-of-order observations from declaring health/recovery."""
        eff_obs = int(obs_ms) if obs_ms is not None else int(ts_avail)
        lim_ms = int(self.silence_timeouts_ms.get(kind, 30_000))
        # Reject invalid future observations (obs > receipt) and stale-on-arrival frames from marking fresh/recovered
        is_future = eff_obs > int(ts_avail)
        is_stale_on_arrival = (int(ts_avail) - eff_obs) > lim_ms
        with self._state_lock:
            ch = self._channels.get(channel)
            if ch is not None:
                ch['frames_received'] += 1
                ch['bytes_received'] += nbytes
                if not is_future:
                    ch['last_frame_ms'] = ts_avail
            if channel in self._channel_unreconciled:
                self._channel_unreconciled[channel]['rx'] += nbytes
            if is_future:
                self.rejected_invalid_frames += 1
                return False
            if symbol:
                sym_u = str(symbol).upper()
                ss = self._symbol_streams.setdefault((sym_u, kind), {
                    'symbol': sym_u, 'kind': kind, 'channel': channel,
                    'stream': stream or f'{sym_u.lower()}@{kind}',
                    'subscribed': True, 'subscribe_sent_ms': ts_avail,
                    'ack_received': True, 'ack_ms': None, 'ack_error': None,
                    'frame_count': 0, 'bytes_received': 0, 'resub_attempts': 0,
                    'recovery_state': 'healthy',
                })
                prev_obs = ss.get('last_observation_ms')
                if prev_obs is not None and eff_obs < int(prev_obs):
                    # Out-of-order delayed frame: count bytes, do NOT advance freshness or clear recovery!
                    ss['frame_count'] = int(ss.get('frame_count') or 0) + 1
                    ss['bytes_received'] = int(ss.get('bytes_received') or 0) + nbytes
                    self.rejected_invalid_frames += 1
                    return False
                ss['frame_count'] = int(ss.get('frame_count') or 0) + 1
                ss['bytes_received'] = int(ss.get('bytes_received') or 0) + nbytes
                if is_stale_on_arrival:
                    # Delayed old observation received now: do NOT make old evidence appear fresh!
                    ss['last_observation_ms'] = max(int(prev_obs or 0), eff_obs)
                    return False
                was_recovering = (ss.get('recovery_state') in ('resubscribing', 'reconnecting') or int(ss.get('resub_attempts') or 0) > 0)
                ss['last_receipt_ms'] = ts_avail
                ss['last_observation_ms'] = eff_obs
                ss['silent_since_ms'] = None
                ss['resub_attempts'] = 0
                ss['recovery_state'] = 'healthy'
                if was_recovering:
                    self.recovery_successes += 1
            if not is_stale_on_arrival and kind in self._last_stream_frame_ms:
                prev_k = self._last_stream_frame_ms.get(kind)
                if prev_k is None or ts_avail >= int(prev_k):
                    self._last_stream_frame_ms[kind] = ts_avail
        return True

    def evaluate_channel_watchdog(
        self,
        channel: str,
        *,
        now_ms: Optional[int] = None,
        max_resub_attempts: int = 2,
    ) -> Dict[str, Any]:
        """Deterministic per-channel silence & bounded recovery decision (runs regardless of recv() traffic!).

        - Separates transport connectivity from per-stream data liveness.
        - When SOME streams on the channel are still healthy (partial silence, even if a full stream kind
          like `markPrice` went silent while `markPrice_3s`/`kline_1m` remain live), tries bounded selective
          UNSUBSCRIBE+SUBSCRIBE first so healthy streams on the same socket are not disrupted.
        - Escalates to channel reconnect ONLY when all streams on the channel are silent OR bounded
          selective resubscribe attempts failed to restore fresh eligible observations.
        - Applies per-stream cooldown so recovery never causes resubscribe/connection storms.
        """
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        h_now = self.ws_health(now_ms=now)
        ch_info = (h_now.get('channels') or {}).get(channel) or {}
        if not ch_info.get('connected'):
            return {'action': 'ok', 'channel': channel, 'reason': 'not_connected'}
        ch_silent_kinds = list(ch_info.get('silent_stream_kinds') or ())
        ch_silent_syms = list(ch_info.get('silent_symbol_streams') or ())
        if not ch_silent_kinds and not ch_silent_syms:
            return {'action': 'ok', 'channel': channel}

        with self._state_lock:
            st = self._channels[channel]
            active_streams = tuple(st.get('active_streams') or ())
            active_tags = {
                f'{_ws_stream_symbol(s)}:{_ws_stream_kind(s)}'
                for s in active_streams
                if _ws_stream_kind(s) != 'other'
            }
            silent_tag_set = set(ch_silent_syms)
            # If only kind-level silence fired without explicit per-symbol tags, expand to active streams of that kind
            if not silent_tag_set and ch_silent_kinds:
                for s in active_streams:
                    k_s = _ws_stream_kind(s)
                    if k_s in ch_silent_kinds:
                        silent_tag_set.add(f'{_ws_stream_symbol(s)}:{k_s}')
            healthy_live_tags = set()
            for tag_a in (active_tags - silent_tag_set):
                if ':' in tag_a:
                    sym_a, kind_a = tag_a.split(':', 1)
                    ss_a = self._symbol_streams.get((sym_a, kind_a))
                    if ss_a is not None and ss_a.get('last_receipt_ms') is not None and (
                        now - int(ss_a['last_receipt_ms']) <= self.silence_timeouts_ms.get(kind_a, 30_000)
                    ):
                        healthy_live_tags.add(tag_a)
            # Only treat the channel as partially healthy if at least one non-silent peer stream has ACTUALLY
            # delivered frames; a socket with 0 total frames after a silence timeout must reconnect directly!
            all_silent = bool(active_tags) and (int(st.get('frames_received') or 0) == 0 or not healthy_live_tags)

            if all_silent:
                err_txt = f'stream_silent:{channel}:{",".join(sorted(ch_silent_kinds or silent_tag_set))}'
                st['silent_reconnect_count'] += 1
                self.silent_reconnect_count += 1
                self.recovery_attempts += 1
                self.recovery_failures += 1
                st['consecutive_failures'] = int(st.get('consecutive_failures') or 0) + 1
                st['last_error'] = err_txt
                st['last_reconnect_initiator'] = 'silence_timeout'
                self.last_error = err_txt
                for s in active_streams:
                    ss = self._symbol_streams.get((_ws_stream_symbol(s), _ws_stream_kind(s)))
                    if ss is not None:
                        ss['recovery_state'] = 'reconnecting'
                return {
                    'action': 'reconnect',
                    'channel': channel,
                    'initiator': 'silence_timeout',
                    'error': err_txt,
                    'silent_kinds': ch_silent_kinds,
                    'silent_symbol_streams': sorted(silent_tag_set),
                }

            # Partial channel silence: try bounded selective resubscribe before full channel reconnect!
            resub_streams: List[str] = []
            waiting_streams: List[str] = []
            escalate_full = False
            for tag in sorted(silent_tag_set):
                if ':' not in tag:
                    continue
                sym_t, kind_t = tag.split(':', 1)
                ss = self._symbol_streams.get((sym_t, kind_t))
                if ss is None:
                    continue
                lim_ms = int(self.silence_timeouts_ms.get(kind_t, 30_000))
                last_rs = int(self._last_resub_ms.get((sym_t, kind_t), 0))
                att = int(ss.get('resub_attempts') or 0)
                if last_rs > 0 and (now - last_rs) < lim_ms:
                    waiting_streams.append(ss['stream'])
                    continue
                if att >= int(max_resub_attempts):
                    escalate_full = True
                    ss['recovery_state'] = 'failed'
                else:
                    ss['resub_attempts'] = att + 1
                    ss['subscribe_sent_ms'] = now
                    ss['recovery_state'] = 'resubscribing'
                    self._last_resub_ms[(sym_t, kind_t)] = now
                    resub_streams.append(ss['stream'])

            if escalate_full:
                err_txt = f'selective_resub_failed:{channel}:{",".join(sorted(silent_tag_set))}'
                st['silent_reconnect_count'] += 1
                self.silent_reconnect_count += 1
                self.recovery_attempts += 1
                self.recovery_failures += 1
                st['consecutive_failures'] = int(st.get('consecutive_failures') or 0) + 1
                st['last_error'] = err_txt
                st['last_reconnect_initiator'] = 'selective_resub_failed'
                self.last_error = err_txt
                for s in active_streams:
                    ss = self._symbol_streams.get((_ws_stream_symbol(s), _ws_stream_kind(s)))
                    if ss is not None and f'{_ws_stream_symbol(s)}:{_ws_stream_kind(s)}' in silent_tag_set:
                        ss['recovery_state'] = 'reconnecting'
                return {
                    'action': 'reconnect',
                    'channel': channel,
                    'initiator': 'selective_resub_failed',
                    'error': err_txt,
                    'silent_kinds': ch_silent_kinds,
                    'silent_symbol_streams': sorted(silent_tag_set),
                }
            if resub_streams:
                st['selective_resub_count'] += 1
                self.selective_resub_count += 1
                self.recovery_attempts += 1
                return {
                    'action': 'selective_resub',
                    'channel': channel,
                    'streams': resub_streams,
                    'silent_symbol_streams': sorted(silent_tag_set),
                }
            return {
                'action': 'cooldown',
                'channel': channel,
                'waiting_streams': waiting_streams,
                'silent_symbol_streams': sorted(silent_tag_set),
            }

    def process_frame(self, raw: Any, *, avail_ms: Optional[int] = None) -> Dict[str, Any]:
        """Process one raw Binance combined-stream WS frame (`bookTicker`, `markPrice`, `miniTicker`, `kline_1m`, or control ACK/error)."""
        ts_avail = store_mod._now_ms() if avail_ms is None else int(avail_ms)
        raw_bytes = raw.encode('utf-8') if isinstance(raw, str) else bytes(raw)
        with self._state_lock:
            self.frames_received += 1
            self.bytes_received += len(raw_bytes)
        msg = json.loads(raw_bytes)
        # Dynamic SUBSCRIBE/UNSUBSCRIBE control ACK: {"result": null, "id": N}
        if isinstance(msg, dict) and 'result' in msg and 'id' in msg and 'data' not in msg:
            cid = msg.get('id')
            matched = False
            with self._state_lock:
                pend = self._pending_controls.pop(cid, None) if isinstance(cid, int) else None
                if pend is not None:
                    matched = True
                    for s in pend.get('params') or ():
                        ss = self._symbol_streams.get((_ws_stream_symbol(s), _ws_stream_kind(s)))
                        if ss is not None:
                            ss['ack_received'] = True
                            ss['ack_ms'] = ts_avail
            return {'kind': 'control_ack', 'id': cid, 'matched': matched, 'bytes': len(raw_bytes)}
        # Control error frame: {"code": -1000, "msg": "...", "id": N} or {"error": {...}, "id": N}
        if isinstance(msg, dict) and ('code' in msg or 'error' in msg) and 'data' not in msg:
            cid = msg.get('id')
            err_txt = str(msg.get('msg') or msg.get('error') or msg.get('code'))
            with self._state_lock:
                pend = self._pending_controls.pop(cid, None) if isinstance(cid, int) else None
                self.last_error = f'ws_control_error:{err_txt[:120]}'
                if pend is not None:
                    for s in pend.get('params') or ():
                        ss = self._symbol_streams.get((_ws_stream_symbol(s), _ws_stream_kind(s)))
                        if ss is not None:
                            ss['ack_error'] = err_txt[:160]
            return {'kind': 'control_error', 'id': cid, 'error': err_txt, 'bytes': len(raw_bytes)}
        stream = str(msg.get('stream') or '') if isinstance(msg, dict) else ''
        data = msg.get('data') if isinstance(msg, dict) else None
        if not isinstance(data, dict):
            self.hub.record_ws_bytes(len(raw_bytes), ts_ms=ts_avail, note='binance_ws_payload_other')
            return {'kind': 'ignored', 'bytes': len(raw_bytes)}
        # Lightweight @markPrice / @markPrice@1s frame (updates mark, index, and funding at 0 REST cost!)
        if data.get('e') == 'markPriceUpdate' and data.get('s') and data.get('p'):
            sym = str(data['s'])
            mp_kind = 'markPrice_3s' if (stream and '@markprice' in stream.lower() and '@1s' not in stream.lower()) else 'markPrice'
            obs = int(data['E']) if type(data.get('E')) is int and data['E'] > 0 else ts_avail
            with self._state_lock:
                self.mark_price_frames_received += 1
            self._record_stream_frame('market', mp_kind, len(raw_bytes), ts_avail, symbol=sym, obs_ms=obs, stream=stream or f'{sym.lower()}@markPrice@1s')
            self.hub.record_ws_bytes(len(raw_bytes), ts_ms=ts_avail, note=f'binance_ws_{mp_kind}_payload', symbol=sym, stream_kind=mp_kind)
            mark_px = self.hub._rest_field_number(data.get('p'), positive=True)
            idx_px = self.hub._rest_field_number(data.get('i'), positive=True)
            if data.get('r') is not None and data.get('T'):
                try:
                    cad_h, cad_src = self.hub.funding_cadence(sym, now_ms=ts_avail)
                    self.hub.ingest_funding_snapshot(
                        sym,
                        last_funding_rate=float(data['r']),
                        mark_price=mark_px,
                        index_price=idx_px,
                        next_funding_time_ms=int(data['T']),
                        cadence_hours=cad_h,
                        cadence_source=cad_src,
                        observation_ms=obs,
                        available_ms=ts_avail,
                    )
                except Exception:
                    pass
            if mark_px is None and idx_px is None:
                return {'kind': 'invalid_mark_index_payload', 'symbol': sym, 'bytes': len(raw_bytes)}
            self.hub.ingest_tick(
                sym, last=mark_px if mark_px is not None else idx_px, mark=mark_px, index=idx_px,
                observation_ms=obs, available_ms=ts_avail,
                source_lineage={'source': 'binance_fapi_ws_markPrice', 'stream': stream or f'{sym.lower()}@markPrice@1s'},
                mark_index_only=True,
            )
            return {'kind': mp_kind, 'symbol': sym, 'mark': mark_px, 'index': idx_px, 'bytes': len(raw_bytes)}
        # Lightweight 1s @miniTicker frame (real executed trade `last` without unthrottled @bookTicker flood!)
        if data.get('e') == '24hrMiniTicker' and data.get('s') and data.get('c'):
            sym = str(data['s'])
            obs = int(data['E']) if type(data.get('E')) is int and data['E'] > 0 else ts_avail
            last_px = float(data['c'])
            with self._state_lock:
                self.mini_ticker_frames_received += 1
            self._record_stream_frame('market', 'miniTicker', len(raw_bytes), ts_avail, symbol=sym, obs_ms=obs, stream=stream or f'{sym.lower()}@miniTicker')
            self.hub.record_ws_bytes(len(raw_bytes), ts_ms=ts_avail, note='binance_ws_miniTicker_payload', symbol=sym, stream_kind='miniTicker')
            self.hub.ingest_tick(
                sym, last=last_px, bid=None, ask=None, mark=None,
                observation_ms=obs, available_ms=ts_avail,
                source_lineage={'source': 'binance_fapi_ws_miniTicker', 'stream': stream or f'{sym.lower()}@miniTicker'},
            )
            return {'kind': 'miniTicker', 'symbol': sym, 'last': last_px, 'bytes': len(raw_bytes)}
        # Targeted @kline_1m executed-bar frame (updates independent executed-bar history!)
        if data.get('e') == 'kline' and isinstance(data.get('k'), dict):
            k = data['k']
            sym = str(k.get('s') or data.get('s') or '')
            if sym and k.get('t') is not None and k.get('T') is not None:
                is_closed = bool(k.get('x'))
                ev_ms = int(data['E']) if type(data.get('E')) is int and data['E'] > 0 else ts_avail
                obs_ms = int(k['T']) if is_closed else min(ev_ms, int(k['T']))
                with self._state_lock:
                    self.kline_frames_received += 1
                self._record_stream_frame('market', 'kline_1m', len(raw_bytes), ts_avail, symbol=sym, obs_ms=obs_ms, stream=stream or f'{sym.lower()}@kline_1m')
                self.hub.record_ws_bytes(len(raw_bytes), ts_ms=ts_avail, note='binance_ws_kline_1m_payload', symbol=sym, stream_kind='kline_1m')
                bar = self.hub.ingest_bar(
                    sym, str(k.get('i') or '1m'),
                    open_time_ms=int(k['t']), close_time_ms=int(k['T']),
                    o=float(k['o']), h=float(k['h']), l=float(k['l']), c=float(k['c']),
                    v=float(k.get('v') or 0.0), qv=float(k.get('q') or 0.0),
                    tb=(float(k['V']) if k.get('V') is not None else None),
                    tq=(float(k['Q']) if k.get('Q') is not None else None),
                    trade_count=(int(k['n']) if k.get('n') is not None else None),
                    closed=is_closed, observation_ms=obs_ms, available_ms=ts_avail,
                    source_lineage={'source': 'binance_fapi_ws', 'stream': stream or f'{sym.lower()}@kline_1m'},
                )
                return {'kind': 'kline', 'symbol': sym, 'closed': is_closed, 'bar': bar, 'bytes': len(raw_bytes)}
        # @bookTicker quote-only frame (NEVER overwrites executed-bar history!)
        if data.get('s') and data.get('b') and data.get('a'):
            bid = float(data['b'])
            ask = float(data['a'])
            mid = (bid + ask) / 2.0
            obs = int(data['E']) if type(data.get('E')) is int and data['E'] > 0 else ts_avail
            sym = str(data['s'])
            with self._state_lock:
                self.book_ticker_frames_received += 1
            self._record_stream_frame('public', 'bookTicker', len(raw_bytes), ts_avail, symbol=sym, obs_ms=obs, stream=stream or f'{sym.lower()}@bookTicker')
            self.hub.record_ws_bytes(len(raw_bytes), ts_ms=ts_avail, note='binance_ws_bookTicker_payload', symbol=sym, stream_kind='bookTicker')
            self.hub.ingest_tick(
                sym, last=mid, bid=bid, ask=ask, mark=None,
                observation_ms=obs, available_ms=ts_avail,
                source_lineage={'source': 'binance_fapi_ws', 'stream': stream or f'{sym.lower()}@bookTicker'},
            )
            return {'kind': 'bookTicker', 'symbol': sym, 'bytes': len(raw_bytes)}
        self.hub.record_ws_bytes(len(raw_bytes), ts_ms=ts_avail, note='binance_ws_payload_other')
        return {'kind': 'ignored', 'bytes': len(raw_bytes)}

    def start(self) -> bool:
        try:
            import websockets  # noqa: F401
        except ImportError:
            self.last_error = 'websockets_package_not_installed'
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_thread, name='c05-binance-ws', daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
        for ch in ('public', 'market'):
            try:
                self.reconcile_ws_budget(ch, force=True, release_if_idle=True)
            except Exception:
                pass
        try:
            self.hub.flush_bandwidth()
        except Exception:
            pass

    def _run_thread(self) -> None:
        import asyncio
        asyncio.run(self._loop())

    async def _channel_loop(
        self,
        channel: str,
        base_url: str,
        streams_fn: Callable[[], Tuple[str, ...]],
    ) -> None:
        import asyncio
        import websockets

        first_connect = True
        while not self._stop.is_set():
            desired_streams = tuple(sorted(streams_fn()))
            if not desired_streams:
                self.reconcile_ws_budget(channel, force=True, release_if_idle=True)
                with self._state_lock:
                    st = self._channels[channel]
                    st['connected'] = False
                    st['connected_ms'] = None
                    st['active_streams'] = ()
                    st['kind_subscribed_ms'] = {}
                    self._sync_aggregate_locked()
                await asyncio.sleep(0.5)
                continue
            adm = self.admit_ws_streams(channel, desired_streams)
            if not adm['admitted'] or not adm['streams']:
                with self._state_lock:
                    st = self._channels[channel]
                    st['connected'] = False
                    st['connected_ms'] = None
                    st['active_streams'] = ()
                    st['last_error'] = f"ws_budget_paused:{adm.get('reason')}"
                    st['last_reconnect_initiator'] = 'budget_paused'
                    self.last_error = st['last_error']
                    self._sync_aggregate_locked()
                wait_s = max(0.5, float(adm.get('backoff_s') or self.ws_budget_retry_delay_s))
                for _ in range(int(max(1, wait_s * 5))):
                    if self._stop.is_set():
                        break
                    await asyncio.sleep(0.2)
                continue
            streams = tuple(adm['streams'])
            url = base_url + '/'.join(streams)
            reconnect_initiator = 'normal_close'
            close_code = None
            close_reason = None
            try:
                async with websockets.connect(url, open_timeout=10, ping_interval=20, ping_timeout=15) as ws:
                    conn_ms = store_mod._now_ms()
                    with self._state_lock:
                        st = self._channels[channel]
                        prev_disc = st.get('disconnected_ms')
                        if not first_connect:
                            st['reconnect_count'] += 1
                            self.reconnect_count += 1
                            out_dur = (conn_ms - int(prev_disc)) if prev_disc is not None else 0
                            rec_ev = {
                                'channel': channel,
                                'disconnected_ms': prev_disc,
                                'reconnected_ms': conn_ms,
                                'outage_duration_ms': max(0, out_dur),
                                'initiator': st.get('last_reconnect_initiator') or 'transport_reconnect',
                                'close_code': st.get('last_close_code'),
                                'close_reason': st.get('last_close_reason'),
                                'error': st.get('last_error'),
                                'affected_symbols': sorted({_ws_stream_symbol(s) for s in streams}),
                            }
                            self._recent_reconnects.append(rec_ev)
                            self._unprocessed_outages.append(rec_ev)
                        first_connect = False
                        st['connected'] = True
                        st['connected_ms'] = conn_ms
                        st['active_streams'] = streams
                        st['kind_subscribed_ms'] = {
                            k: conn_ms for k in ({_ws_stream_kind(s) for s in streams} - {'other'})
                        }
                        for s in streams:
                            sym_s, kind_s = _ws_stream_symbol(s), _ws_stream_kind(s)
                            self._symbol_streams[(sym_s, kind_s)] = {
                                'symbol': sym_s, 'kind': kind_s, 'channel': channel, 'stream': s,
                                'subscribed': True, 'subscribe_sent_ms': conn_ms,
                                'ack_received': True, 'ack_ms': conn_ms, 'ack_error': None,
                                'last_observation_ms': None, 'last_receipt_ms': None,
                                'frame_count': 0, 'bytes_received': 0, 'silent_since_ms': None, 'resub_attempts': 0,
                            }
                        st['last_error'] = None
                        self._sync_aggregate_locked()
                    healthy_frames_since_conn = 0
                    last_sub_check_mono = time.monotonic()
                    last_watchdog_mono = time.monotonic()
                    while not self._stop.is_set():
                        mono_now = time.monotonic()
                        # Throttle dynamic subscription diff checks to <= 0.5 Hz so high-frequency WS frames
                        # never execute synchronous SQLite queries per frame on the shared asyncio event loop!
                        if (mono_now - last_sub_check_mono) >= self._sub_check_interval_s:
                            last_sub_check_mono = mono_now
                            raw_want = tuple(sorted(streams_fn()))
                            if not raw_want:
                                reconnect_initiator = 'stream_set_empty'
                                break
                            # Periodic incremental WS budget reconciliation + degrade/disconnect check!
                            rec_step = self.reconcile_ws_budget(channel, desired_streams=raw_want)
                            if rec_step is not None:
                                if rec_step.get('action') == 'disconnect':
                                    reconnect_initiator = 'budget_exhausted'
                                    break
                                want = tuple((rec_step.get('admission') or {}).get('streams') or raw_want)
                            else:
                                adm_sub = self.admit_ws_streams(channel, raw_want)
                                if not adm_sub['admitted'] or not adm_sub['streams']:
                                    reconnect_initiator = 'budget_exhausted'
                                    break
                                want = tuple(adm_sub['streams'])
                            with self._state_lock:
                                cur = self._channels[channel]['active_streams']
                                # Prune stale unacked control entries (>120s) to keep memory strictly bounded
                                now_prune = store_mod._now_ms()
                                stale_cids = [cid for cid, pc in self._pending_controls.items() if (now_prune - int(pc.get('sent_ms') or 0)) > 120_000]
                                for cid in stale_cids:
                                    self._pending_controls.pop(cid, None)
                            if want != cur:
                                cmds = self.build_stream_diff_commands(cur, want)
                                upd_ms = store_mod._now_ms()
                                for cmd in cmds:
                                    raw_cmd = json.dumps(cmd, separators=(',', ':'))
                                    await ws.send(raw_cmd)
                                    self.register_pending_control(cmd, channel=channel, sent_ms=upd_ms)
                                with self._state_lock:
                                    st = self._channels[channel]
                                    new_kinds = {_ws_stream_kind(s) for s in want} - {'other'}
                                    prev_ksub = dict(st.get('kind_subscribed_ms') or {})
                                    st['kind_subscribed_ms'] = {
                                        k: prev_ksub.get(k, upd_ms) for k in new_kinds
                                    }
                                    st['active_streams'] = want
                                    st['dynamic_sub_updates'] += 1
                                    self.dynamic_sub_updates += 1
                                    self._sync_aggregate_locked()
                        # Periodic silence & bounded recovery watchdog: runs REGARDLESS of whether recv()
                        # timed out or other streams on the same combined socket kept delivering frames!
                        if (mono_now - last_watchdog_mono) >= self._watchdog_interval_s:
                            last_watchdog_mono = mono_now
                            wd = self.evaluate_channel_watchdog(channel)
                            if wd.get('action') == 'selective_resub' and wd.get('streams'):
                                resub_streams = list(wd['streams'])
                                t_rs = store_mod._now_ms()
                                self._sub_msg_id += 1
                                unsub_cmd = {'method': 'UNSUBSCRIBE', 'params': resub_streams, 'id': self._sub_msg_id}
                                self._sub_msg_id += 1
                                sub_cmd = {'method': 'SUBSCRIBE', 'params': resub_streams, 'id': self._sub_msg_id}
                                await ws.send(json.dumps(unsub_cmd, separators=(',', ':')))
                                self.register_pending_control(unsub_cmd, channel=channel, sent_ms=t_rs)
                                await ws.send(json.dumps(sub_cmd, separators=(',', ':')))
                                self.register_pending_control(sub_cmd, channel=channel, sent_ms=t_rs)
                            elif wd.get('action') == 'reconnect':
                                reconnect_initiator = str(wd.get('initiator') or 'silence_timeout')
                                break
                        recv_to = max(0.2, min(1.0, self._watchdog_interval_s))
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=recv_to)
                        except asyncio.TimeoutError:
                            continue
                        t_proc0 = time.monotonic()
                        self.process_frame(raw)
                        if (time.monotonic() - t_proc0) > 0.25:
                            with self._state_lock:
                                self.overload_events += 1
                        healthy_frames_since_conn += 1
                        if healthy_frames_since_conn >= 5 and (store_mod._now_ms() - conn_ms) >= 10_000:
                            with self._state_lock:
                                self._channels[channel]['consecutive_failures'] = 0
            except Exception as exc:
                close_code = getattr(exc, 'code', None)
                close_reason = getattr(exc, 'reason', None)
                reconnect_initiator = 'server_close' if close_code is not None else 'transport_error'
                err_txt = f'{channel}:{type(exc).__name__}:{str(exc)[:130]}'
                with self._state_lock:
                    st = self._channels[channel]
                    st['connected'] = False
                    st['disconnected_ms'] = store_mod._now_ms()
                    st['consecutive_failures'] = int(st.get('consecutive_failures') or 0) + 1
                    st['last_error'] = err_txt
                    st['last_close_code'] = close_code
                    st['last_close_reason'] = (str(close_reason)[:120] if close_reason else None)
                    st['last_reconnect_initiator'] = reconnect_initiator
                    self.last_error = err_txt
                    self._sync_aggregate_locked()
                delay_s = self.next_reconnect_delay_s(channel)
                for _ in range(int(max(1, delay_s * 5))):
                    if self._stop.is_set():
                        break
                    await asyncio.sleep(0.2)
            finally:
                try:
                    self.reconcile_ws_budget(channel, force=True, release_if_idle=True)
                except Exception:
                    pass
                with self._state_lock:
                    st = self._channels[channel]
                    if st['connected']:
                        st['disconnected_ms'] = store_mod._now_ms()
                        st['last_reconnect_initiator'] = reconnect_initiator
                    st['connected'] = False
                    st['connected_ms'] = None
                    st['active_streams'] = ()
                    st['kind_subscribed_ms'] = {}
                    self._sync_aggregate_locked()

    async def _loop(self) -> None:
        import asyncio
        await asyncio.gather(
            self._channel_loop('public', BINANCE_FAPI_WS_PUBLIC_BASE, self.public_streams),
            self._channel_loop('market', BINANCE_FAPI_WS_MARKET_BASE, self.market_streams),
        )


class C05WorkerLoop:
    """Non-blocking continuous Architecture D worker loop with durable OpenBot host bridge."""

    def __init__(
        self,
        runtime: rt_mod.C05Runtime,
        *,
        c05_inbox_dir: Optional[Any] = None,
        compiler_fn: Optional[Callable[[Dict[str, Any]], List[Dict[str, Any]]]] = None,
        targeted_c04_refresh_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        enable_public_network: bool = False,
        enable_ws: bool = False,
        v4_refresh_interval_s: float = 60.0,
        l2_refresh_interval_s: float = 10.0,
        funding_refresh_interval_s: float = 300.0,
        premium_index_refresh_interval_s: float = 45.0,
        shock_threshold_bps: float = 200.0,
        shock_window_ms: int = 900_000,
        shock_cooldown_ms: int = 300_000,
        webhook_url: Optional[str] = None,
        webhook_secret: Optional[str] = None,
        allow_degraded_no_webhook: bool = False,
        agent_id: Optional[str] = None,
        max_apply_attempts: int = 5,
        offline_gap_threshold_ms: int = 120_000,
        tier_intervals_s: Optional[Dict[str, float]] = None,
        max_bg_workers: int = 3,
        logger: Optional[log_mod.C05Logger] = None,
        health_log_interval_s: float = 60.0,
        watch_parent_pid: Optional[int] = None,
        stop_signal_path: Optional[Any] = None,
        task_spans_path: Optional[Any] = None,
    ):
        self.runtime = runtime
        self.c05_inbox_dir = Path(c05_inbox_dir).resolve() if c05_inbox_dir else None
        self.compiler_fn = compiler_fn
        self.targeted_c04_refresh_fn = targeted_c04_refresh_fn
        self.enable_public_network = bool(enable_public_network)
        self.enable_ws = bool(enable_ws and enable_public_network)
        self.v4_refresh_interval_s = float(v4_refresh_interval_s)
        self.l2_refresh_interval_s = float(l2_refresh_interval_s)
        self.funding_refresh_interval_s = float(funding_refresh_interval_s)
        self.premium_index_refresh_interval_s = float(premium_index_refresh_interval_s)
        self.shock_threshold_bps = float(shock_threshold_bps)
        self.shock_window_ms = int(shock_window_ms)
        self.shock_cooldown_ms = int(shock_cooldown_ms)
        self.max_apply_attempts = max(1, int(max_apply_attempts))
        self.offline_gap_threshold_ms = max(10_000, int(offline_gap_threshold_ms))
        persisted_aid = self.runtime.store.get_c05_thread_state().get('agent_id')
        if agent_id is not None:
            clean_aid = str(agent_id).strip()
            if not clean_aid:
                raise C05StateError('configured agent_id cannot be empty')
            if persisted_aid and str(persisted_aid).strip() != clean_aid:
                raise C05StateError(
                    f'configured agent_id {clean_aid!r} does not match persisted operational agent_id {persisted_aid!r}'
                )
            if not persisted_aid:
                self.runtime.store.update_c05_thread_state(agent_id=clean_aid)
            self.agent_id: Optional[str] = clean_aid
        else:
            self.agent_id = (str(persisted_aid).strip() if persisted_aid else None)
        self.webhook_mode = 'disabled'
        if webhook_url:
            if not webhook_secret and not _is_loopback_webhook(webhook_url):
                if allow_degraded_no_webhook:
                    self.webhook_url = None
                    self.webhook_secret = None
                    self.webhook_mode = 'degraded_disabled_missing_secret'
                else:
                    raise C05StateError(
                        'non-loopback webhook_url requires a signing secret '
                        '(set C05_WEBHOOK_SECRET or --webhook-secret-file; unsigned remote webhooks are prohibited)'
                    )
            else:
                if not _is_loopback_webhook(webhook_url):
                    self.agent_id = self.runtime.store.resolve_c05_agent_id(self.agent_id, required=True)
                self.webhook_url = webhook_url
                self.webhook_secret = webhook_secret
                self.webhook_mode = 'signed' if webhook_secret else 'loopback_test_unsigned'
        else:
            self.webhook_url = None
            self.webhook_secret = None
        self.tier_intervals_s = {**TIER_INTERVAL_S, **(tier_intervals_s or {})}

        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(max_bg_workers)), thread_name_prefix='c05-bg')
        self._bg_lock = threading.Lock()
        self._bg_futures: Dict[str, concurrent.futures.Future] = {}
        self._bg_results: deque = deque(maxlen=128)
        self._webhook_lock = threading.Lock()
        self._inflight_webhooks: set = set()
        self._stop_event = threading.Event()
        self._ws_client: Optional[BinanceBookTickerWS] = None
        self._discovery_pool = None
        self._discovery_future = None
        self._discovery_state_dir = None
        self._discovery_last_ms = None
        self._discovery_summary = None

        self.logger: Optional[log_mod.C05Logger] = logger
        self._owns_logger: bool = False
        self.watch_parent_pid: Optional[int] = int(watch_parent_pid) if watch_parent_pid else None
        self._watch_parent_create_time: Optional[float] = (
            _get_process_create_time(self.watch_parent_pid) if self.watch_parent_pid else None
        )
        self.stop_signal_path: Optional[Path] = (
            Path(stop_signal_path).expanduser().resolve() if stop_signal_path else None
        )
        self._stop_reason_override: Optional[str] = None
        if self.logger is not None and self.webhook_secret:
            self.logger.add_redact_literal(self.webhook_secret)
        self.health_log_interval_s = max(5.0, float(health_log_interval_s))
        self._last_health_log_ms: int = 0
        self._last_logged_tier: Optional[str] = None
        self._recent_tick_stats: deque = deque(maxlen=64)
        self._task_spans_path = Path(task_spans_path) if task_spans_path else None
        self._task_spans_lock = threading.Lock()
        self._next_cycle_span_mono = 0.0

        self._last_v4_refresh_ms: int = 0
        self._last_l2_refresh_ms: Dict[str, int] = {}
        self._last_kline_poll_ms: int = 0
        self._last_bar_poll_ms: Dict[Tuple[str, str], int] = {}
        self._cache_warmup_attempted: Dict[Tuple[str, str], int] = {}
        self._last_oi_poll_ms: int = 0
        self._last_oih_poll_ms: Dict[Tuple[str, str], int] = {}
        self._last_recovery_retry_ms: int = 0
        self._last_funding_refresh_ms: int = 0
        self._last_funding_attempt_ms: int = 0
        self._last_settlement_check_ms: Optional[int] = None
        self._application_sample_ms: Optional[int] = None
        self._application_checkpoint = 'unknown'
        self._application_known_bytes = None
        if self.enable_public_network:
            prior = self.runtime.store.get_meta('application_restrictive_checkpoint')
            if isinstance(prior, dict) and prior.get('state') in ('soft_exceeded', 'hard_exceeded'):
                self._application_checkpoint = prior['state']
                self._application_known_bytes = prior.get('known_bytes')
            client = self.runtime.hub.native_client
            transport = getattr(client, 'transport', None)
            ledger = self.runtime.hub.bandwidth_ledger
            if ledger is not None or isinstance(transport, acq.PooledPublicTransport):
                self.runtime.hub.application_budget_gate = self._application_budget_admission
            if ledger is not None and self.runtime.hub.collector_v4_path is not None and ledger.collector_v4_path is None:
                ledger.collector_v4_path = self.runtime.hub.collector_v4_path
            if isinstance(transport, acq.PooledPublicTransport) and ledger is not None:
                # Wire C05 REST into the exact same unified shared DailyBandwidthLedger reservation
                # mechanism as Research REST, C05 WS, and Collector (WP3 D18) — zero double counting.
                peer_state_ledger = Path(ledger.path).parent.parent / 'state' / 'bandwidth_ledger.sqlite3'
                transport.shared_bandwidth_ledger = ledger
                transport.shared_budget_producer = 'c05_rest'
                transport.shared_collector_v4_path = self.runtime.hub.collector_v4_path
                transport.shared_peer_ledger_paths = (peer_state_ledger,)
                transport.shared_require_collector = (self.runtime.hub.collector_v4_path is not None)
                transport.shared_record_event_on_reconcile = not bool(
                    getattr(self.runtime.hub, '_per_transfer_hook_attached', False)
                )
                transport.transfer_priority = lambda: getattr(client._req_priority, 'value', 'normal')
                transport.application_headroom = self._application_normal_headroom

        self._last_premium_index_ms: int = 0
        self._last_premium_index_attempt_ms: int = 0
        self._last_rest_fallback_ms: Dict[str, int] = {}
        self._last_l2_attempt_ms: Dict[str, int] = {}
        self._near_sequence_depth = set()
        self._last_wake_diagnostic = {}
        self._rest_since_health = {}
        self._last_rest_health_ms = 0
        self._acq_backoff: Dict[str, Dict[str, int]] = {}
        self._last_shock_ms: int = 0
        self._last_ws_reconnect_seen: int = 0
        self._startup_recovery_checked: bool = False
        self._last_tick_now_ms: Optional[int] = None
        self.last_recovery_summary: Optional[Dict[str, Any]] = None
        self._bench_history: Dict[str, deque] = {'BTCUSDT': deque(maxlen=600), 'ETHUSDT': deque(maxlen=600)}
        self.ticks_attempted: int = 0
        self.ticks_executed: int = 0
        self.last_tick_summary: Optional[Dict[str, Any]] = None
        # WP3/WP6: Coalesced tick-batching flag, log-dedup state, and lifecycle observability counters
        self._in_tick_batch: bool = False
        self._last_budget_degraded_reason: Optional[str] = None
        self._last_budget_degraded_log_ms: int = 0
        self._budget_degraded_ticks: int = 0
        self._last_t1_nonmaterial_log: Dict[str, Tuple[str, Optional[str]]] = {}
        self._last_deferred_log_ms: Dict[str, int] = {}
        self._lifecycle_counters: Dict[str, int] = {
            'wakes_detected': 0,
            'consults_enqueued': 0,
            'consults_deferred': 0,
            'consults_throttled': 0,
            'consults_obsolete': 0,
            'webhooks_coalesced': 0,
            'webhooks_dispatched': 0,
            'webhooks_delivered': 0,
            'webhooks_failed': 0,
        }

    def close(self) -> None:
        self._stop_event.set()
        discovery_pool, self._discovery_pool = self._discovery_pool, None
        if self._ws_client is not None:
            self._ws_client.stop()
        if discovery_pool is not None:
            # Cooperative checkpoints discard late reads. Joining prevents an
            # old worker from publishing after close, even if a read blocks.
            discovery_pool.shutdown(wait=True, cancel_futures=True)
        self._executor.shutdown(wait=True, cancel_futures=False)
        self.runtime.hub.flush_bandwidth()
        if self.logger is not None:
            self.logger.flush()
            if self._owns_logger:
                self.logger.close()

    def enable_local_discovery(self, state_dir: Any) -> None:
        """Qualification setting: use the same state directory as fenced research."""
        target = Path(state_dir).expanduser()
        if self.runtime.hub.collector_v4_path is None or not target.is_absolute() or not target.is_dir():
            raise ValueError("dynamic discovery requires Collector V4 and the absolute existing research state directory")
        self._discovery_state_dir = target.resolve()
        self._discovery_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='c05-discovery')

    def _schedule_local_discovery(self, now_ms: int) -> Optional[Dict[str, Any]]:
        if self._discovery_pool is None or self._stop_event.is_set():
            return None
        if self._discovery_future is not None:
            if not self._discovery_future.done():
                return self._discovery_summary
            try:
                self._discovery_summary = self._discovery_future.result()
            except Exception as exc:
                self._discovery_summary = {'status': 'unavailable', 'error_type': type(exc).__name__}
            self._discovery_future = None
        from dynamic_discovery import MIN_SCAN_MS, poll
        if self._discovery_last_ms is None or now_ms - self._discovery_last_ms >= MIN_SCAN_MS:
            from collector_v4 import CollectorV4Reader
            self._discovery_last_ms = now_ms
            reader = CollectorV4Reader(self.runtime.hub.collector_v4_path)
            self._discovery_future = self._discovery_pool.submit(
                poll, self._discovery_state_dir, reader, now_ms=now_ms, stop_event=self._stop_event)
        return self._discovery_summary

    def current_monitoring_tier(self) -> str:
        """Compute highest active monitoring tier across open positions and armed plans."""
        if self.runtime.store.list_positions(status='OPEN'):
            return 'decision_critical'
        plans = self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES)
        if not plans:
            return 'sentinel'
        best = min(plans, key=lambda p: TIER_RANK.get(p.get('profile_tier', 'sentinel'), 99))
        return best.get('profile_tier') or 'sentinel'

    def current_tick_interval_s(self) -> float:
        return float(self.tier_intervals_s.get(self.current_monitoring_tier(), 15.0))

    @contextmanager
    def _task_span(self, phase, *, stage, request_id=None, sampled=True):
        if self._task_spans_path is None or not sampled:
            yield {}
            return
        started_ms = store_mod._now_ms()
        started = time.monotonic()
        details = {}
        error = None
        try:
            yield details
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            # A short-lived recorder retains no in-memory history. Serialize
            # worker and transport appends within this process.
            elapsed_ms = (time.monotonic() - started) * 1000
            ended_ms = store_mod._now_ms()
            with self._task_spans_lock:
                spans_mod.SpanRecorder(self._task_spans_path, component='C05').record(
                    phase, stage=stage, request_id=request_id,
                    started_ms=started_ms, ended_ms=ended_ms, elapsed_ms=elapsed_ms,
                    outcome='error' if error else 'ok', error=error, meta=(details or None),
                )

    def _notify_webhook(
        self,
        req: Dict[str, Any],
        *,
        delivery_id: Optional[str] = None,
        now_s: Optional[int] = None,
        pending_requests: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Signed webhook nudge matching OpenBot's exact webhook-routine HMAC contract.

        WP3: Supports coalesced queue-aware nudges carrying a compact `queue_summary`
        of all pending requests while keeping top-level fields compatible with existing
        OpenBot webhook filters and routing.
        Never blocks Tier 1 execution and never logs the signing secret.
        """
        if not self.webhook_url:
            return None
        if not self.webhook_secret and not _is_loopback_webhook(self.webhook_url):
            return {'delivered': False, 'error': 'unsigned_non_loopback_webhook_prohibited', 'delivery_id': delivery_id, 'http_status': None}
        ts_s = int(time.time()) if now_s is None else int(now_s)
        occ_iso = datetime.fromtimestamp(ts_s, tz=timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        did = delivery_id or f"c05-{req['request_id']}-{uuid.uuid4().hex[:8]}"
        thread_state = self.runtime.store.get_c05_thread_state()
        resolved_aid = self.runtime.store.resolve_c05_agent_id(self.agent_id, required=not _is_loopback_webhook(self.webhook_url))
        all_reqs = list(pending_requests) if pending_requests else [req]
        all_ids = [str(r['request_id']) for r in all_reqs if r.get('request_id')]
        body_obj = {
            'type': f"c05.{req['kind']}",
            'occurredAt': occ_iso,
            'data': {
                'request_id': req['request_id'],
                'kind': req['kind'],
                'priority': req['priority'],
                'plan_id': req.get('plan_id'),
                'bundle_id': req.get('bundle_id'),
                'db_path': str(self.runtime.store.path),
                'deadline_ms': req.get('deadline_ms'),
                'attempt_count': int(req.get('attempt_count') or 0),
                'queue_summary': {
                    'pending_count': len(all_reqs),
                    'highest_priority': req['priority'],
                    'request_ids': all_ids,
                    'kinds': sorted({str(r.get('kind') or '') for r in all_reqs if r.get('kind')}),
                    'coalesced': len(all_reqs) > 1,
                },
                'shared_c05_thread': {
                    'agent_id': resolved_aid,
                    'agent_name': thread_state.get('agent_name'),
                    'thread_id': thread_state.get('thread_id'),
                    'thread_generation': thread_state.get('thread_generation'),
                    'turn_count': thread_state.get('turn_count'),
                    'needs_thread_rotation': bool(thread_state.get('needs_thread_rotation')),
                },
                'execution_authorized': False,
            },
        }
        payload = json.dumps(body_obj, separators=(',', ':')).encode('utf-8')
        headers = {
            'Content-Type': 'application/json',
            'x-openbot-timestamp': str(ts_s),
            'x-openbot-delivery-id': did,
        }
        if self.webhook_secret:
            msg = f'{ts_s}.{did}.'.encode('utf-8') + payload
            sig = hmac.new(self.webhook_secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()
            headers['x-openbot-signature'] = f'sha256={sig}'
        try:
            r = urllib.request.Request(self.webhook_url, data=payload, headers=headers, method='POST')
            with urllib.request.urlopen(r, timeout=5.0) as resp:
                return {'delivered': 200 <= resp.status < 300, 'status': resp.status, 'http_status': resp.status, 'delivery_id': did}
        except urllib.error.HTTPError as exc:
            return {'delivered': False, 'error': f'HTTPError:HTTP Error {exc.code}: {exc.reason}'[:120], 'http_status': int(exc.code), 'delivery_id': did}
        except Exception as exc:
            return {'delivered': False, 'error': f'{type(exc).__name__}:{str(exc)[:120]}', 'http_status': None, 'delivery_id': did}

    def _dispatch_webhook(
        self,
        req: Dict[str, Any],
        *,
        now_ms: Optional[int] = None,
        pending_requests: Optional[List[Dict[str, Any]]] = None,
        guard_key: Optional[str] = None,
    ) -> bool:
        """Send webhook nudge off the Tier 1 thread with in-flight overlap guard (P3/WP3)."""
        rid = str(req['request_id'])
        gkey = str(guard_key or rid)
        all_reqs = list(pending_requests) if pending_requests else [req]
        covered_ids = [str(r['request_id']) for r in all_reqs if r.get('request_id')]
        with self._webhook_lock:
            if gkey in self._inflight_webhooks or rid in self._inflight_webhooks:
                return False
            self._inflight_webhooks.add(gkey)

        self._lifecycle_counters['webhooks_dispatched'] += 1

        def _send():
            try:
                with self._task_span('webhook_transport', stage='host_transport', request_id=rid) as span:
                    if pending_requests is not None:
                        res = self._notify_webhook(req, pending_requests=all_reqs)
                    else:
                        res = self._notify_webhook(req)
                    if isinstance(res, dict):
                        span['delivered'] = bool(res.get('delivered'))
                eff_ts = store_mod._now_ms() if now_ms is None else int(now_ms)
                if isinstance(res, dict):
                    ok = bool(res.get('delivered'))
                    err = res.get('error')
                    http_st = res.get('http_status', res.get('status'))
                    self.runtime.store.record_webhook_result(
                        rid,
                        delivered=ok,
                        error=err,
                        ts_ms=eff_ts,
                        covered_request_ids=covered_ids,
                    )
                    nst = self.runtime.store.get_webhook_notification_state()
                    nst['last_attempt_ms'] = eff_ts
                    nst['last_http_status'] = http_st
                    if ok:
                        self._lifecycle_counters['webhooks_delivered'] += 1
                        nst['last_delivered_ms'] = eff_ts
                        nst['last_error'] = None
                        nst['consecutive_failures'] = 0
                        nst['next_retry_ms'] = 0
                        nst['notified_priority'] = req.get('priority')
                        nst['notified_request_ids'] = covered_ids
                        nst['notified_queue_watermark_ms'] = max(
                            [int(r.get('created_ms') or eff_ts) for r in all_reqs] or [eff_ts]
                        )
                        nst['delivered_count'] = int(nst.get('delivered_count') or 0) + 1
                        if self.logger is not None:
                            self.logger.info(
                                'webhook_dispatched',
                                primary_request_id=rid,
                                kind=req.get('kind'),
                                priority=req.get('priority'),
                                pending_count=len(covered_ids),
                                coalesced=(len(covered_ids) > 1),
                                http_status=http_st,
                            )
                    else:
                        self._lifecycle_counters['webhooks_failed'] += 1
                        fails = int(nst.get('consecutive_failures') or 0) + 1
                        nst['consecutive_failures'] = fails
                        nst['last_error'] = str(err or 'delivery_failed')[:240]
                        nst['failed_count'] = int(nst.get('failed_count') or 0) + 1
                        is_auth = (http_st in (401, 403)) or ('401' in str(err or '') or '403' in str(err or ''))
                        base_b = 60_000 if is_auth else 15_000
                        cap_b = 600_000 if is_auth else 300_000
                        backoff_ms = min(cap_b, base_b * (2 ** min(fails - 1, 5)))
                        nst['next_retry_ms'] = eff_ts + backoff_ms
                        if self.logger is not None:
                            self.logger.warning(
                                'webhook_auth_error' if is_auth else 'webhook_delivery_failed',
                                primary_request_id=rid,
                                priority=req.get('priority'),
                                pending_count=len(covered_ids),
                                http_status=http_st,
                                error=str(err or '')[:180],
                                consecutive_failures=fails,
                                next_retry_ms=nst['next_retry_ms'],
                            )
                    self.runtime.store.update_webhook_notification_state(nst, ts_ms=eff_ts)
            finally:
                with self._webhook_lock:
                    self._inflight_webhooks.discard(gkey)

        self._executor.submit(_send)
        return True

    _PRIO_RANK = {'P0': 0, 'P1': 1, 'P2': 2}
    _RENUDGE_MS = {'P0': 60_000, 'P1': 120_000, 'P2': 180_000}

    def reconcile_webhook_notifications(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Durable queue-aware coalesced webhook notification coordinator (WP3).

        Ensures:
        - Multiple pending requests in a tick/burst emit ONE single webhook nudge.
        - Requests arriving while Thread 3 is actively processing (`claimed`) do not spam webhooks
          (unless a higher-priority `P0` escalation requires immediate attention).
        - Requests arriving while an unclaimed notification is already queued are coalesced.
        - Requests arriving at the completion boundary of a host turn are never stranded.
        - HTTP 401/503 failures use bounded exponential backoff and recover automatically.
        - Worker restarts reconcile durable SQLite state cleanly without lost wakeups.
        """
        if not self.webhook_url:
            return {'action': 'disabled', 'dispatched': False}
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        pending = [
            r for r in self.runtime.store.list_host_requests(statuses=('pending',))
            if r.get('deadline_ms') is None or int(r['deadline_ms']) >= now
        ]
        nst = self.runtime.store.get_webhook_notification_state()
        if not pending:
            if nst.get('notified_request_ids'):
                nst['notified_request_ids'] = []
                nst['notified_priority'] = None
                self.runtime.store.update_webhook_notification_state(nst, ts_ms=now)
            return {'action': 'queue_empty', 'pending_count': 0, 'dispatched': False}

        with self._webhook_lock:
            if '__queue_nudge__' in self._inflight_webhooks:
                return {'action': 'inflight_coalesced', 'pending_count': len(pending), 'dispatched': False}

        primary = pending[0]
        highest_prio = str(primary.get('priority') or 'P2')
        pending_ids = [str(r['request_id']) for r in pending]
        next_retry_ms = int(nst.get('next_retry_ms') or 0)
        if next_retry_ms > now:
            return {
                'action': 'retry_backoff', 'pending_count': len(pending),
                'next_retry_ms': next_retry_ms, 'dispatched': False,
            }

        claimed = self.runtime.store.list_host_requests(statuses=('claimed',))
        last_deliv = nst.get('last_delivered_ms')
        prev_prio = nst.get('notified_priority')
        prev_ids = set(nst.get('notified_request_ids') or ())
        prio_escalated = (
            prev_prio is not None
            and self._PRIO_RANK.get(highest_prio, 2) < self._PRIO_RANK.get(str(prev_prio), 2)
        )

        # 1. If Thread 3 is actively processing a claimed request, suppress redundant nudges
        # unless a P0 escalation arrived and no P0 nudge has been sent for it yet.
        if claimed:
            claimed_best_prio = min((self._PRIO_RANK.get(str(c.get('priority') or 'P2'), 2) for c in claimed), default=2)
            urgent_p0_escalation = (highest_prio == 'P0' and claimed_best_prio > 0 and str(prev_prio) != 'P0')
            if not urgent_p0_escalation:
                new_ids = [rid for rid in pending_ids if rid not in prev_ids]
                if new_ids:
                    self._lifecycle_counters['webhooks_coalesced'] += len(new_ids)
                    nst['coalesced_count'] = int(nst.get('coalesced_count') or 0) + len(new_ids)
                    nst['notified_request_ids'] = sorted(prev_ids | set(new_ids))
                    self.runtime.store.update_webhook_notification_state(nst, ts_ms=now)
                    if self.logger is not None:
                        self.logger.info(
                            'webhook_coalesced',
                            reason='host_actively_processing',
                            pending_count=len(pending),
                            claimed_count=len(claimed),
                            coalesced_ids=new_ids,
                        )
                return {
                    'action': 'coalesced_host_active', 'pending_count': len(pending),
                    'claimed_count': len(claimed), 'dispatched': False,
                }

        # 2. Check if an earlier host turn completed/queued AFTER our last delivery while pending items remain
        # (boundary arrival -> MUST re-nudge so pending work is never stranded!).
        boundary_stranded = False
        if last_deliv is not None:
            latest_activity = self.runtime.store.get_latest_terminal_request_ms()
            if latest_activity > int(last_deliv):
                boundary_stranded = True

        # 3. If a recent notification is already queued and not expired/escalated/stranded, coalesce!
        renudge_ms = self._RENUDGE_MS.get(highest_prio, 180_000)
        if (
            last_deliv is not None
            and (now - int(last_deliv)) < renudge_ms
            and not prio_escalated
            and not boundary_stranded
        ):
            new_ids = [rid for rid in pending_ids if rid not in prev_ids]
            if new_ids:
                self._lifecycle_counters['webhooks_coalesced'] += len(new_ids)
                nst['coalesced_count'] = int(nst.get('coalesced_count') or 0) + len(new_ids)
                nst['notified_request_ids'] = sorted(prev_ids | set(new_ids))
                self.runtime.store.update_webhook_notification_state(nst, ts_ms=now)
                if self.logger is not None:
                    self.logger.info(
                        'webhook_coalesced',
                        reason='notification_already_queued',
                        pending_count=len(pending),
                        coalesced_ids=new_ids,
                    )
            return {
                'action': 'coalesced_pending_nudge', 'pending_count': len(pending),
                'coalesced_ids': new_ids, 'dispatched': False,
            }

        # 4. Dispatch ONE coalesced webhook nudge covering ALL currently eligible pending requests!
        if len(pending) > 1:
            self._lifecycle_counters['webhooks_coalesced'] += (len(pending) - 1)
            nst['coalesced_count'] = int(nst.get('coalesced_count') or 0) + (len(pending) - 1)
            self.runtime.store.update_webhook_notification_state(nst, ts_ms=now)
        dispatched = self._dispatch_webhook(
            primary, now_ms=now, pending_requests=pending, guard_key='__queue_nudge__',
        )
        return {
            'action': 'dispatched' if dispatched else 'inflight_coalesced',
            'dispatched': bool(dispatched),
            'primary_request_id': primary['request_id'],
            'highest_priority': highest_prio,
            'pending_count': len(pending),
            'request_ids': pending_ids,
            'priority_escalated': prio_escalated,
            'boundary_recovery': boundary_stranded,
        }

    # --- Host Request Queue Producers (Non-blocking!) ---
    def enqueue_handover_for_host(self, handover_path: Any, *, c05_decision_ms: Optional[int] = None, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Enqueue a C04->C05 handover for real OpenBot host compilation (never marks consumed prematurely!)."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        ho = json.loads(Path(handover_path).read_text(encoding='utf-8-sig'))
        if ho.get('schema') != 'openbot-c05-wp2-handover-v1' or ho.get('execution_authorized') is not False:
            raise C05StateError('invalid or unauthorized c05 handover file')
        bid = ho['bundle_id']
        # Skip if already durably consumed or quarantined/terminally failed in SQLite
        intake = self.runtime.store.get_handover_intake(bid)
        if intake is not None and intake['status'] == 'CONSUMED':
            return {'status': 'duplicate_ignored', 'bundle_id': bid, 'execution_authorized': False}
        if intake is not None and intake['status'] in ('QUARANTINED', 'FAILED_TERMINAL'):
            return {'status': 'quarantined_skipped', 'bundle_id': bid, 'intake_status': intake['status'], 'last_error': intake.get('last_error'), 'execution_authorized': False}
        surviving = [
            {'plan_id': p['plan_id'], 'symbol': p['symbol'], 'direction': p['direction'], 'state': p['state'], 'cluster_id': p['cluster_id']}
            for p in self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)
        ]
        risk_cap = self.runtime.portfolio.risk_capacity_summary()
        batches = compiler.plan_compilation_batches(
            ho, shared_regime_context=self.runtime.store.latest_bulletin() or {},
            surviving_plans_summary=surviving,
            portfolio_risk_capacity=risk_cap,
        )
        dec_ms = max(now, int(ho['decision_ms'])) if c05_decision_ms is None else int(c05_decision_ms)
        packet = {
            'handover': ho,
            'batches': batches,
            'c05_decision_ms': dec_ms,
            'surviving_plans_summary': surviving,
            'portfolio_risk_capacity': risk_cap,
            'shared_c05_thread': self.runtime.store.get_c05_thread_state(),
            'execution_authorized': False,
        }
        enq = self.runtime.store.enqueue_host_request(
            kind='c05_compile', bundle_id=bid, priority='P1', packet=packet, deadline_ms=now + 600_000, ts_ms=now,
        )
        if enq['enqueued'] and self.webhook_url and not self._in_tick_batch:
            self.reconcile_webhook_notifications(now_ms=now)
        return {'status': 'enqueued' if enq['enqueued'] else 'already_pending', 'request_id': enq['request']['request_id'], 'bundle_id': bid, 'batch_count': len(batches), 'execution_authorized': False}

    RECOVERY_BACKOFF_STEPS_MS = (30_000, 60_000, 120_000, 300_000, 600_000, 900_000)

    @staticmethod
    def _unresolved_episode_signature(unresolved_by_symbol: Dict[str, List[List[int]]]) -> str:
        """Stable fingerprint over unresolved symbol names and interval START anchors (ignores moving trailing edge)."""
        import hashlib
        canonical = [
            [str(sym), sorted(int(iv[0]) for iv in (ivs or ()) if len(iv) >= 1)]
            for sym, ivs in sorted((unresolved_by_symbol or {}).items())
            if ivs
        ]
        return hashlib.sha256(json.dumps(canonical, separators=(',', ':')).encode('utf-8')).hexdigest()[:12]

    def _recovery_episode_state(self) -> Optional[Dict[str, Any]]:
        st = self.runtime.store.get_meta('offline_recovery_episode_state')
        return dict(st) if isinstance(st, dict) else None

    def _read_rest_budget_state(self) -> Dict[str, Any]:
        cli = getattr(self.runtime.hub, 'native_client', None)
        fn = getattr(cli, 'budget_status', None) if cli is not None else None
        if not callable(fn):
            return {
                'available': False,
                'stopped': False,
                'normal_remaining': None,
                'critical_remaining': None,
                'emergency_remaining': None,
            }
        try:
            st = fn() or {}
            return {
                'available': True,
                'stopped': bool(st.get('stopped')),
                'normal_remaining': st.get('normal_remaining_in_window'),
                'critical_remaining': st.get('critical_remaining_in_window'),
                'emergency_remaining': st.get('emergency_remaining_in_window'),
            }
        except Exception:
            return {
                'available': False,
                'stopped': False,
                'normal_remaining': None,
                'critical_remaining': None,
                'emergency_remaining': None,
            }

    def enqueue_tier2_for_host(
        self,
        *,
        shock_summary: str,
        btc_move_bps: Optional[float],
        eth_move_bps: Optional[float],
        now_ms: Optional[int] = None,
        event_kind: str = 'market_shock',
        dedup_bundle_id: Optional[str] = None,
        bump_regime_revision: bool = True,
        extra_packet: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Enqueue a Tier 2 host review while separating genuine market shocks from coverage uncertainty.

        - Genuine `market_shock` events bump `regime_revision` immediately at detection time.
        - `coverage_uncertainty` events (`bump_regime_revision=False`) NEVER bump `regime_revision`,
          NEVER pollute `market_bulletins`, and deduplicate at origin by `dedup_bundle_id`
          across ticks, reconnects, and restarts (including already-completed reviews).
        """
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        btc_val = round(float(btc_move_bps), 3) if btc_move_bps is not None else None
        eth_val = round(float(eth_move_bps), 3) if eth_move_bps is not None else None
        eff_kind = str(event_kind or 'market_shock')
        eff_bump = bool(bump_regime_revision and eff_kind == 'market_shock')
        if dedup_bundle_id is not None:
            prior = self.runtime.store.get_host_request_by_bundle('tier2_shock', dedup_bundle_id)
            if prior is not None:
                if prior.get('status') in ('pending', 'claimed', 'response_queued'):
                    return {
                        'status': 'duplicate_in_flight',
                        'event_kind': eff_kind,
                        'regime_revision': self.runtime.store.current_regime_revision(),
                        'regime_revision_bumped': False,
                        'request_id': prior['request_id'],
                        'execution_authorized': False,
                    }
                if eff_kind == 'coverage_uncertainty':
                    return {
                        'status': 'duplicate_episode_suppressed',
                        'event_kind': eff_kind,
                        'regime_revision': self.runtime.store.current_regime_revision(),
                        'regime_revision_bumped': False,
                        'request_id': prior['request_id'],
                        'execution_authorized': False,
                    }
        if eff_bump:
            regime_rev = self.runtime.store.register_market_shock(shock_summary, detected_ms=now)
        else:
            regime_rev = self.runtime.store.current_regime_revision()
        active = self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)
        packet = {
            'regime_revision': regime_rev,
            'regime_revision_bumped': eff_bump,
            'event_kind': eff_kind,
            'detected_ms': now,
            'shock_summary': shock_summary,
            'btc_move_bps': btc_val,
            'eth_move_bps': eth_val,
            'btc_coverage_status': 'measured' if btc_val is not None else 'incomplete_coverage',
            'eth_coverage_status': 'measured' if eth_val is not None else 'incomplete_coverage',
            'active_plans': [
                {'plan_id': p['plan_id'], 'symbol': p['symbol'], 'direction': p['direction'], 'state': p['state'], 'dependency': p['dependency']}
                for p in active
            ],
            'portfolio_risk_capacity': self.runtime.portfolio.risk_capacity_summary(),
            'shared_c05_thread': self.runtime.store.get_c05_thread_state(),
            'execution_authorized': False,
        }
        if isinstance(extra_packet, dict):
            for k, v in extra_packet.items():
                if k not in ('regime_revision', 'regime_revision_bumped', 'event_kind', 'execution_authorized'):
                    packet[k] = v
        eff_bundle_id = dedup_bundle_id or f'shock-rev-{regime_rev}'
        enq = self.runtime.store.enqueue_host_request(
            kind='tier2_shock', bundle_id=eff_bundle_id, priority='P1',
            packet=packet, deadline_ms=now + 300_000, ts_ms=now,
        )
        ev_dec_kind = 'shock_detected' if eff_kind == 'market_shock' else 'coverage_uncertainty_detected'
        try:
            self.runtime.store.record_decision_evidence(
                dec_ev_mod.build_decision_evidence(
                    ev_dec_kind,
                    reason=shock_summary,
                    evaluation_ms=now,
                    dispatch_ms=now,
                    source_refs=[{'request_id': enq['request']['request_id'], 'kind': 'tier2_shock', 'event_kind': eff_kind}],
                    metrics={'btc_move_bps': btc_val, 'eth_move_bps': eth_val},
                    extra={'regime_revision': regime_rev, 'regime_revision_bumped': eff_bump, 'active_plan_count': len(active)},
                ),
                ts_ms=now,
            )
        except Exception:
            pass
        if self.logger is not None:
            self.logger.info(
                ev_dec_kind,
                regime_revision=regime_rev,
                regime_revision_bumped=eff_bump,
                event_kind=eff_kind,
                bundle_id=eff_bundle_id,
                request_id=enq['request']['request_id'],
                btc_move_bps=btc_val,
                eth_move_bps=eth_val,
                active_plan_count=len(active),
            )
        if enq['enqueued'] and self.webhook_url and not self._in_tick_batch:
            self.reconcile_webhook_notifications(now_ms=now)
        return {
            'status': 'enqueued' if enq['enqueued'] else 'duplicate_in_flight',
            'event_kind': eff_kind,
            'regime_revision': regime_rev,
            'regime_revision_bumped': eff_bump,
            'bundle_id': eff_bundle_id,
            'request_id': enq['request']['request_id'],
            'execution_authorized': False,
        }

    def _enqueue_authored_adaptive_wake(self, wake, *, now_ms):
        """Use the existing host queue and record the admitted market window atomically."""
        reason = wake['reason']
        if reason not in ('authored_wake_expr', 'monitor_only_promotion_review'):
            return None
        if callable(self.runtime.tier3.tier3_llm_fn) and reason == 'authored_wake_expr':
            return None

        plan_id = wake['plan_id']
        store = self.runtime.store
        key = f'authored_wake_market_time:{plan_id}'
        with store.atomic():
            now = store_mod._now_ms() if now_ms is None else now_ms
            plan_rec = store.get_plan(plan_id)
            expected_state = {'MONITOR_ONLY'} if reason == 'monitor_only_promotion_review' else ACTIVE_PRE_ENTRY_STATES
            if (not plan_rec or plan_rec['plan_revision'] != wake['plan_revision']
                    or plan_rec['state'] not in expected_state):
                return {'status': 'obsolete_authored_wake'}
            decision = rt_mod.authored_adaptive_wake(
                plan_rec, self.runtime.hub, now_ms=now, last_event_ms=store.get_meta(key),
            )
            if decision is None:
                return None
            if not decision['wake']:
                return {'status': decision['reason']}

            package = decision['wake_package']
            episode = decision['episode_key']
            if reason == 'monitor_only_promotion_review':
                result = self.runtime.tier3.request_targeted_c04_refresh_for_plan(
                    plan_id, reason=reason, now_ms=now,
                    extra_context={'episode_key': episode, 'trigger': reason, 'adaptive_wake_evidence': package},
                )
                if result.get('reason') == 'executable_scenario_already_present':
                    return None
                admitted = result['enqueued']
            else:
                result = self.enqueue_tier3_for_host(
                    plan_id, reason=reason, episode_key=episode, now_ms=now_ms, adaptive_wake_evidence=package,
                )
                admitted = result['status'] == 'enqueued'
            if admitted:
                store.set_meta(key, decision['event_ms'], ts_ms=now)
            return result

    def enqueue_tier3_for_host(
        self,
        plan_id: str,
        *,
        reason: str,
        episode_key: str,
        est_tokens: int = 2000,
        est_usd: float = 0.02,
        now_ms: Optional[int] = None,
        adaptive_wake_evidence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Check in-flight dedup BEFORE reserving budget, snapshot 6 staleness fields, and durably enqueue a Tier 3 host request.

        Fixes RC5 D-18 / A4 consultation_budget churn: never inserts a RESERVED->RELEASED
        row when an active (`pending`, `claimed`, `response_queued`) Tier 3 request
        already exists for `plan_id`.
        """
        span_start_ms = store_mod._now_ms() if self._task_spans_path is not None else None
        span_start_mono = time.monotonic() if span_start_ms is not None else None
        self._lifecycle_counters['wakes_detected'] += 1
        with self.runtime.store.atomic():
            active_req = self.runtime.store.get_active_host_request('tier3_consult', plan_id=plan_id)
            if active_req is not None:
                return {'status': 'duplicate_in_flight', 'request_id': active_req['request_id'], 'execution_authorized': False}
            prep = self.runtime.tier3.prepare_async_consultation(
                plan_id, reason=reason, episode_key=episode_key, est_tokens=est_tokens, est_usd=est_usd, now_ms=now_ms,
                allow_refresh=adaptive_wake_evidence is None,
            )
            if not prep.get('ready'):
                st_p = prep.get('status')
                if st_p == 'deferred_ineligible_evidence':
                    self._lifecycle_counters['consults_deferred'] += 1
                    d_key = f'{plan_id}:{episode_key}'
                    d_now = store_mod._now_ms() if now_ms is None else int(now_ms)
                    fd = prep.get('freshness_diagnostics') or {}
                    try:
                        self.runtime.store.record_consultation_diagnostic(
                            stage='preparation',
                            disposition='deferred_ineligible_evidence',
                            episode_key=episode_key,
                            plan_id=plan_id,
                            trigger_reason=reason,
                            priority=prep.get('priority'),
                            freshness_diagnostics=fd,
                            payload={
                                'symbol': prep.get('symbol'),
                                'reason': prep.get('reason'),
                                'next_retry_ms': prep.get('next_retry_ms'),
                                'consecutive_failures': prep.get('consecutive_failures'),
                            },
                            ts_ms=d_now,
                        )
                    except Exception:
                        pass
                    if self.logger is not None and (d_now - self._last_deferred_log_ms.get(d_key, 0)) >= 30_000:
                        self._last_deferred_log_ms[d_key] = d_now
                        self.logger.warning(
                            'consultation_deferred',
                            plan_id=plan_id,
                            symbol=prep.get('symbol'),
                            priority=prep.get('priority'),
                            stage='preparation',
                            reason=prep.get('reason'),
                            wake_reason=reason,
                            episode_key=episode_key,
                            failure_components=fd.get('failure_components'),
                            required_max_age_ms=fd.get('required_max_age_ms'),
                            next_retry_ms=prep.get('next_retry_ms'),
                            recovery_action=prep.get('recovery_action'),
                        )
                elif st_p == 'readiness_evidence_pending':
                    sequence = prep.get('entry_sequence_status') or {}
                    observations = {key: value['observations'] for key, value in prep['requirements'].items()
                                    if 'observations' in value}
                    fingerprint = (episode_key, sequence, observations)
                    if self._last_wake_diagnostic.get(plan_id) != fingerprint:
                        self._last_wake_diagnostic[plan_id] = fingerprint
                        if self.logger is not None:
                            record = self.runtime.store.get_plan(plan_id) or {}
                            self.logger.info('wake_evidence_pending', plan_id=plan_id,
                                             plan_revision=record.get('plan_revision'), episode_key=episode_key,
                                             sequence=sequence, observations=observations,
                                             capacity=self.runtime.portfolio.risk_capacity_summary())
                elif st_p == 'throttled':
                    self._lifecycle_counters['consults_throttled'] += 1
                elif st_p in ('skipped_terminal_or_missing', 'obsolete_entry_expired'):
                    self._lifecycle_counters['consults_obsolete'] += 1
                return prep
            pkt_enq = dict(prep['packet'] or {})
            if adaptive_wake_evidence is not None:
                dispatch_now = store_mod._now_ms() if now_ms is None else now_ms
                if dispatch_now > adaptive_wake_evidence['valid_until_ms'] or dispatch_now >= prep['snapshot']['deadline_ms']:
                    self.runtime.store.reconcile_consultation_budget(prep['budget_id'], billed=False)
                    return {'status': 'obsolete_authored_evidence', 'execution_authorized': False}
                pkt_enq['adaptive_wake_evidence'] = adaptive_wake_evidence
            ckey = f"{pkt_enq.get('plan_revision')}|{reason}"
            pkt_enq['_coalesce_key'] = ckey
            enq = self.runtime.store.enqueue_host_request(
                kind='tier3_consult', plan_id=plan_id, budget_id=prep['budget_id'], priority=prep['priority'],
                staleness_snapshot=prep['snapshot'], packet=pkt_enq,
                deadline_ms=prep['snapshot']['deadline_ms'], ts_ms=prep['dispatched_ms'],
                coalesce_expired_window_ms=(0 if prep['priority'] == 'P0' else 1_800_000),
                coalesce_key=ckey,
            )
            if not enq['enqueued']:
                # Belt-and-suspenders fallback if another writer raced outside this connection
                self.runtime.store.reconcile_consultation_budget(prep['budget_id'], billed=False)
                return {'status': 'duplicate_in_flight', 'request_id': enq['request']['request_id'], 'execution_authorized': False}
            pkt = prep.get('packet') or {}
            px_snap, tk_ts, tk_refs = dec_ev_mod.extract_tick_evidence(pkt.get('live_tick'))
            self.runtime.store.record_decision_evidence(
                dec_ev_mod.build_decision_evidence(
                    'consultation_triggered',
                    plan_id=plan_id,
                    plan_revision=pkt.get('plan_revision'),
                    symbol=(pkt.get('plan') or {}).get('symbol'),
                    state_from=pkt.get('state'),
                    state_to=pkt.get('state'),
                    reason=reason,
                    price=prep.get('price_at_dispatch'),
                    price_snapshot=px_snap,
                    observation_end_ms=tk_ts.get('observation_end_ms'),
                    available_ms=tk_ts.get('available_ms'),
                    evaluation_ms=prep['dispatched_ms'],
                    dispatch_ms=prep['dispatched_ms'],
                    source_refs=[
                        *tk_refs,
                        {'request_id': enq['request']['request_id'], 'budget_id': prep['budget_id'], 'priority': prep['priority']},
                    ],
                    extra={'episode_key': episode_key},
                ),
                ts_ms=prep['dispatched_ms'],
            )
        if span_start_ms is not None:
            elapsed_ms = (time.monotonic() - span_start_mono) * 1000
            with self._task_spans_lock:
                spans_mod.SpanRecorder(self._task_spans_path, component='C05').record(
                    'consultation_prepare_and_enqueue', stage='worker_request',
                    started_ms=span_start_ms, ended_ms=store_mod._now_ms(), elapsed_ms=elapsed_ms,
                    plan_id=plan_id, request_id=enq['request']['request_id'],
                )
        self._lifecycle_counters['consults_enqueued'] += 1
        if self.logger is not None:
            self.logger.info(
                'consultation_enqueued',
                request_id=enq['request']['request_id'],
                plan_id=plan_id,
                priority=prep['priority'],
                budget_id=prep['budget_id'],
                reason=reason,
                episode_key=episode_key,
            )
        if self.webhook_url and not self._in_tick_batch:
            self.reconcile_webhook_notifications(now_ms=prep['dispatched_ms'])
        return {
            'status': 'enqueued', 'request_id': enq['request']['request_id'],
            'priority': prep['priority'], 'budget_id': prep['budget_id'], 'execution_authorized': False,
        }

    # --- Durable Response Queue Submission (Standalone CLI -> Running Worker Warm Hub) ---
    def queue_host_response(
        self,
        request_id: str,
        response: Dict[str, Any],
        *,
        usage: Optional[Dict[str, Any]] = None,
        host_meta: Optional[Dict[str, Any]] = None,
        expected_claim_epoch: Optional[int] = None,
        expected_claimant: Optional[str] = None,
        trusted_internal_override: bool = False,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Durably queue a claimed host LLM response for application by the running C05 worker."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        claimant_arg = expected_claimant or ((host_meta or {}).get('claimant') if isinstance(host_meta, dict) else None)
        q = self.runtime.store.queue_host_response(
            request_id,
            response=response,
            usage=usage,
            host_meta=host_meta,
            expected_claim_epoch=expected_claim_epoch,
            expected_claimant=claimant_arg,
            trusted_internal_override=trusted_internal_override,
            ts_ms=now,
        )
        if not q.get('ok'):
            if q.get('status') == 'unknown_request':
                raise C05StateError(f'unknown host_request: {request_id}')
            out_rej = {k: v for k, v in q.items() if k not in ('ok', 'request')}
            out_rej['applied'] = False
            out_rej['execution_authorized'] = False
            return out_rej
        req = q['request']
        tid = store_mod.extract_thread_id_from_meta(host_meta, usage, response)
        if tid:
            self.runtime.store.update_c05_thread_state(thread_id=tid, ts_ms=now)
        return {
            'status': 'queued',
            'application_outcome': 'queued',
            'applied': False,
            'duplicate': bool(q.get('duplicate')),
            'already_queued': bool(q.get('already_queued')),
            'kind': req['kind'],
            'request_id': request_id,
            'claim_epoch': int(req['claim_epoch']),
            'deadline_ms': req.get('deadline_ms'),
            'shared_c05_thread': self.runtime.store.get_c05_thread_state(),
            'note': 'Response durably queued for running C05 worker validation and application via warm Shared Evidence Hub.',
            'execution_authorized': False,
        }

    # --- Host Response Submission (Real OpenBot Host -> Atomic Fenced C05 Commit!) ---
    def submit_host_response(
        self,
        request_id: str,
        response: Dict[str, Any],
        *,
        usage: Optional[Dict[str, Any]] = None,
        host_meta: Optional[Dict[str, Any]] = None,
        expected_claim_epoch: Optional[int] = None,
        expected_claimant: Optional[str] = None,
        trusted_internal_override: bool = False,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically validate claim fencing and commit a host response in ONE SQLite transaction.

        Expensive CPU validation/preparation happens outside the write transaction; then a single
        `BEGIN IMMEDIATE` transaction revalidates claim status/epoch/claimant/deadline and commits
        ALL authorized state mutations + request completion (or rolls back completely with zero
        stale side effects, zero budget consumption, and zero handover failure poisoning).
        """
        live_clock = (now_ms is None)
        now = store_mod._now_ms() if live_clock else int(now_ms)
        claimant_arg = expected_claimant or ((host_meta or {}).get('claimant') if isinstance(host_meta, dict) else None)
        # Fast pre-flight read outside transaction (authoritative re-check runs inside BEGIN IMMEDIATE!)
        pre = self.runtime.store.verify_active_claim(
            request_id,
            expected_claim_epoch=expected_claim_epoch,
            expected_claimant=claimant_arg,
            now_ms=now,
            trusted_internal_override=trusted_internal_override,
        )
        if not pre['ok']:
            if pre['status'] == 'unknown_request':
                raise C05StateError(f'unknown host_request: {request_id}')
            out_rej = {k: v for k, v in pre.items() if k not in ('ok', 'request')}
            out_rej['execution_authorized'] = False
            return out_rej

        req = pre['request']
        lat_ms = float(now - int(req['claimed_ms'] or req['created_ms']))
        kind = req['kind']
        pkt = req['packet']
        u = usage or {}
        model = (host_meta or {}).get('model') or u.get('model')
        sup_thread_id = store_mod.extract_thread_id_from_meta(host_meta, u, response)
        in_bytes = len(json.dumps(pkt, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))
        out_bytes = len(json.dumps(response, ensure_ascii=False).encode('utf-8'))
        prompt_tok = u.get('prompt_tokens') if u.get('prompt_tokens') is not None else u.get('input_tokens')
        comp_tok = u.get('completion_tokens') if u.get('completion_tokens') is not None else u.get('output_tokens')
        cached_tok = u.get('cached_tokens')
        reasoning_tok = u.get('reasoning_tokens')
        actual_usd_u = u.get('actual_usd')
        has_measured_usage = any(x is not None for x in (prompt_tok, comp_tok, u.get('actual_tokens'), actual_usd_u))
        usage_basis_eff = 'measured_host' if has_measured_usage else 'estimated_unmeasured_host'
        est_prompt_tok = max(1, in_bytes // 4) if not has_measured_usage else None
        est_comp_tok = max(1, out_bytes // 4) if not has_measured_usage else None
        usage_source_eff = (
            (host_meta or {}).get('usage_source')
            or ('measured_host_usage_file' if has_measured_usage else 'byte_estimate_fallback')
        )
        dedup_llm_key = f"llm:{request_id}:e{int(req.get('claim_epoch') or 0)}"
        usage_provenance = {
            'usage_basis': usage_basis_eff,
            'usage_source': usage_source_eff,
            'provider_tokens_measured': bool(prompt_tok is not None or comp_tok is not None or u.get('actual_tokens') is not None),
            'input_bytes': in_bytes,
            'output_bytes': out_bytes,
            'estimated_prompt_tokens': est_prompt_tok,
            'estimated_completion_tokens': est_comp_tok,
        }

        # WP6 6.05/6.10: Consistent consultation latency breakdown & request provenance
        created_ms = int(req.get('created_ms') or now)
        claimed_ms = int(req['claimed_ms']) if req.get('claimed_ms') is not None else None
        submitted_ms = int(req['submitted_ms']) if req.get('submitted_ms') is not None else None
        queue_latency_ms = max(0, claimed_ms - created_ms) if claimed_ms is not None else None
        processing_latency_ms = (
            max(0, (submitted_ms if submitted_ms is not None else now) - claimed_ms)
            if claimed_ms is not None
            else None
        )
        application_latency_ms = max(0, now - submitted_ms) if submitted_ms is not None else 0
        total_latency_ms = max(0, now - created_ms)
        latency_breakdown = {
            'queue_latency_ms': queue_latency_ms,
            'processing_latency_ms': processing_latency_ms,
            'application_latency_ms': application_latency_ms,
            'total_latency_ms': total_latency_ms,
        }
        request_provenance = {
            'request_id': request_id,
            'kind': kind,
            'claimant': claimant_arg or req.get('claimant'),
            'thread_id': sup_thread_id or (self.runtime.store.get_c05_thread_state() or {}).get('thread_id'),
        }

        # --- 1. c05_compile: validate pure CPU compilation outside tx, commit/fail atomically inside tx ---
        if kind == 'c05_compile':
            ho = pkt['handover']
            raw_plans = response.get('plans') if isinstance(response, dict) else response
            bad_shape = not isinstance(raw_plans, list)
            compiled_accepted: List[Dict[str, Any]] = []
            compiled_rejected: List[Dict[str, Any]] = []
            missing_disps: List[str] = []
            batch_count = 0
            surviving_count = 0

            if not bad_shape:
                by_oid: Dict[str, List[Dict[str, Any]]] = {}
                for p in raw_plans:
                    if isinstance(p, dict) and p.get('opportunity_id'):
                        by_oid.setdefault(p['opportunity_id'], []).append(p)
                surviving = [
                    {'plan_id': p['plan_id'], 'symbol': p['symbol'], 'direction': p['direction'], 'state': p['state'], 'cluster_id': p['cluster_id']}
                    for p in self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)
                ]
                surviving_count = len(surviving)
                batches = compiler.plan_compilation_batches(
                    ho,
                    shared_regime_context=self.runtime.store.latest_bulletin() or {},
                    surviving_plans_summary=surviving,
                    portfolio_risk_capacity=self.runtime.portfolio.risk_capacity_summary(),
                )
                batch_count = len(batches)
                existing_ids = {p['plan_id'] for p in self.runtime.store.list_plans()}
                for batch in batches:
                    res_b = compiler.compile_batch(
                        batch,
                        compiler_fn=lambda b: [item for o in b['opportunities'] for item in by_oid.get(o['opportunity_id'], [])],
                        existing_plan_ids=existing_ids,
                        c05_decision_ms=int(pkt['c05_decision_ms']),
                        require_authoritative_capacity=True,
                    )
                    compiled_accepted.extend(res_b['accepted_plans'])
                    compiled_rejected.extend(res_b['rejected_plans'])
                    missing_disps.extend(res_b['missing_dispositions'])
                    existing_ids.update(p['plan_id'] for p in res_b['accepted_plans'])

            with self.runtime.store.atomic():
                chk = self.runtime.store.verify_active_claim(
                    request_id,
                    expected_claim_epoch=expected_claim_epoch,
                    expected_claimant=claimant_arg,
                    now_ms=now,
                    trusted_internal_override=trusted_internal_override,
                )
                if not chk['ok']:
                    out_rej = {k: v for k, v in chk.items() if k not in ('ok', 'request')}
                    out_rej['execution_authorized'] = False
                    return out_rej
                if bad_shape:
                    failed = self.runtime.store.fail_host_request(
                        request_id, error='response must contain plans list',
                        expected_claim_epoch=expected_claim_epoch, expected_claimant=claimant_arg,
                        trusted_internal_override=trusted_internal_override, ts_ms=now,
                    )
                    if failed is None:
                        return {'status': 'stale_claim_rejected', 'request_id': request_id, 'execution_authorized': False}
                    self.runtime.store.record_handover_failure(
                        ho['bundle_id'], c04_run_id=ho.get('c04_run_id', 'unknown'),
                        error='response must contain plans list', max_attempts=2, ts_ms=now,
                    )
                    bad_shape_raise = True
                else:
                    bad_shape_raise = False
                    if missing_disps or compiled_rejected:
                        err_msg = f"compile_validation_failed:{compiled_rejected or sorted(set(missing_disps))}"
                        failed = self.runtime.store.fail_host_request(
                            request_id, error=err_msg,
                            response=response if isinstance(response, dict) else {'raw_plans': response},
                            diagnostics={
                                'bundle_id': ho.get('bundle_id'),
                                'accepted_count': len(compiled_accepted),
                                'rejected_plans': compiled_rejected,
                                'missing_dispositions': sorted(set(missing_disps)),
                                'latency_breakdown_ms': latency_breakdown,
                            },
                            expected_claim_epoch=expected_claim_epoch, expected_claimant=claimant_arg,
                            trusted_internal_override=trusted_internal_override, ts_ms=now,
                        )
                        if failed is None:
                            return {'status': 'stale_claim_rejected', 'request_id': request_id, 'execution_authorized': False}
                        intake_fail = self.runtime.store.record_handover_failure(
                            ho['bundle_id'], c04_run_id=ho.get('c04_run_id', 'unknown'),
                            error=err_msg, max_attempts=2, ts_ms=now,
                        )
                        out_fail = {
                            'status': 'validation_failed', 'request_id': request_id,
                            'compile_result': {
                                'status': 'failed', 'bundle_id': ho.get('bundle_id'),
                                'accepted_count': len(compiled_accepted),
                                'rejected_plans': compiled_rejected,
                                'missing_dispositions': sorted(set(missing_disps)),
                                'execution_authorized': False,
                            },
                            'handover_intake': intake_fail, 'execution_authorized': False,
                        }
                    else:
                        commit = self.runtime.store.commit_handover_plans(
                            bundle_id=ho['bundle_id'],
                            c04_run_id=ho['c04_run_id'],
                            state_revision=ho.get('state_revision'),
                            plans=compiled_accepted,
                            ts_ms=now,
                        )
                        self.runtime.store.complete_host_request(
                            request_id, response=response, usage=usage, host_meta=host_meta,
                            expected_claim_epoch=expected_claim_epoch, expected_claimant=claimant_arg,
                            trusted_internal_override=trusted_internal_override, ts_ms=now,
                        )
                        thread_st = self.runtime.store.update_c05_thread_state(thread_id=sup_thread_id, increment_turns=True, ts_ms=now)
                        out_fail = None
                        out_ok = {
                            'status': 'committed', 'kind': kind, 'request_id': request_id,
                            'compile_result': {**commit, 'surviving_plans_preserved': surviving_count, 'batch_count': batch_count},
                            'shared_c05_thread': thread_st,
                            'latency_breakdown_ms': latency_breakdown,
                            'request_provenance': request_provenance,
                            'execution_authorized': False,
                        }
            # Record LLM telemetry outside SQLite transaction (never poisons commit; deduplicated by request+epoch)
            if self.runtime.hub.bandwidth_ledger is not None:
                try:
                    t_cur = self.runtime.store.get_c05_thread_state()
                    self.runtime.hub.bandwidth_ledger.record_llm_call(
                        'c05_compile', f"compile:{ho['bundle_id']}", model=model,
                        prompt_tokens=prompt_tok, completion_tokens=comp_tok,
                        cached_tokens=cached_tok, reasoning_tokens=reasoning_tok,
                        latency_ms=lat_ms, estimated_usd=actual_usd_u, run_id=ho['bundle_id'],
                        input_bytes=in_bytes, output_bytes=out_bytes,
                        request_id=request_id, thread_id=t_cur.get('thread_id'),
                        thread_generation=t_cur.get('thread_generation'), component='c05_compile',
                        usage_basis=usage_basis_eff, usage_source=usage_source_eff,
                        outcome=('validation_failed' if (bad_shape_raise or out_fail is not None) else 'committed'),
                        dedup_key=dedup_llm_key, ts_ms=now,
                    )
                except Exception:
                    pass
            if bad_shape_raise:
                raise C05StateError('c05_compile response must contain a plans list')
            return out_fail if out_fail is not None else out_ok

        # --- 2. tier2_shock: atomic claim check + bulletin publish + routed Tier 3 enqueue + complete ---
        if kind == 'tier2_shock':
            regime_rev = int(pkt['regime_revision'])
            pending_webhooks: List[Dict[str, Any]] = []
            with self.runtime.store.atomic():
                chk = self.runtime.store.verify_active_claim(
                    request_id,
                    expected_claim_epoch=expected_claim_epoch,
                    expected_claimant=claimant_arg,
                    now_ms=now,
                    trusted_internal_override=trusted_internal_override,
                )
                if not chk['ok']:
                    out_rej = {k: v for k, v in chk.items() if k not in ('ok', 'request')}
                    out_rej['execution_authorized'] = False
                    return out_rej
                active = self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)
                dep_by_id = {p['plan_id']: p['dependency'] for p in active}
                routing = response.get('per_plan_routing') or {}
                routed_tier3: List[str] = []
                for pid, act in routing.items():
                    if pid not in dep_by_id:
                        continue
                    if act == 'trigger_tier3_reassessment':
                        dep = dep_by_id[pid]
                        is_idio = (dep.get('btc_sensitivity') == 'low_idiosyncratic' and dep.get('eth_sensitivity') == 'low_idiosyncratic')
                        if not is_idio or response.get('override_idiosyncratic_reason'):
                            routed_tier3.append(pid)
                is_coverage_review = (pkt.get('event_kind') == 'coverage_uncertainty')
                bulletin = {
                    'regime_revision': regime_rev,
                    'event_kind': pkt.get('event_kind') or 'market_shock',
                    'detected_ms': pkt['detected_ms'],
                    'what_changed': response.get('what_changed') or pkt['shock_summary'],
                    'why_it_matters': response.get('why_it_matters') or '',
                    'affected_dependencies': response.get('affected_dependencies') or [],
                    'per_plan_routing': routing,
                    'routed_tier3_plan_ids': sorted(routed_tier3),
                }
                if is_coverage_review:
                    # Never overwrite a genuine market regime bulletin with a coverage-uncertainty review.
                    self.runtime.store.set_meta('last_coverage_uncertainty_bulletin', bulletin, ts_ms=now)
                    t3_ep_key = f"cov:{pkt.get('recovery_episode_id') or regime_rev}"
                else:
                    self.runtime.store.publish_market_bulletin(regime_rev, bulletin, published_ms=now)
                    t3_ep_key = f'shock:{regime_rev}'
                enqueued_t3 = []
                for pid in sorted(routed_tier3):
                    # D-18 / A4: check active in-flight request BEFORE reserving consultation budget
                    existing_t3 = self.runtime.store.get_active_host_request('tier3_consult', plan_id=pid)
                    if existing_t3 is not None:
                        enqueued_t3.append({'status': 'duplicate_in_flight', 'request_id': existing_t3['request_id'], 'execution_authorized': False})
                        continue
                    prep = self.runtime.tier3.prepare_async_consultation(
                        pid, reason=('coverage_uncertainty_routed' if is_coverage_review else 'tier2_routed'),
                        episode_key=t3_ep_key, now_ms=now,
                    )
                    if not prep.get('ready'):
                        enqueued_t3.append(prep)
                        continue
                    enq_r = self.runtime.store.enqueue_host_request(
                        kind='tier3_consult', plan_id=pid, budget_id=prep['budget_id'], priority=prep['priority'],
                        staleness_snapshot=prep['snapshot'], packet=prep['packet'],
                        deadline_ms=prep['snapshot']['deadline_ms'], ts_ms=prep['dispatched_ms'],
                    )
                    if not enq_r['enqueued']:
                        self.runtime.store.reconcile_consultation_budget(prep['budget_id'], billed=False)
                        enqueued_t3.append({'status': 'duplicate_in_flight', 'request_id': enq_r['request']['request_id'], 'execution_authorized': False})
                    else:
                        pending_webhooks.append(enq_r['request'])
                        enqueued_t3.append({
                            'status': 'enqueued', 'request_id': enq_r['request']['request_id'],
                            'priority': prep['priority'], 'budget_id': prep['budget_id'], 'execution_authorized': False,
                        })
                self.runtime.store.complete_host_request(
                    request_id, response=response, usage=usage, host_meta=host_meta,
                    expected_claim_epoch=expected_claim_epoch, expected_claimant=claimant_arg,
                    trusted_internal_override=trusted_internal_override, ts_ms=now,
                )
                thread_st = self.runtime.store.update_c05_thread_state(thread_id=sup_thread_id, increment_turns=True, ts_ms=now)
            # Dispatch coalesced webhook nudge & telemetry ONLY AFTER SQLite commit succeeded!
            if self.webhook_url and pending_webhooks and not self._in_tick_batch:
                self.reconcile_webhook_notifications(now_ms=now)
            if self.runtime.hub.bandwidth_ledger is not None:
                try:
                    self.runtime.hub.bandwidth_ledger.record_llm_call(
                        'c05_tier2', f'shock:{regime_rev}', model=model,
                        prompt_tokens=prompt_tok, completion_tokens=comp_tok,
                        cached_tokens=cached_tok, reasoning_tokens=reasoning_tok,
                        latency_ms=lat_ms, estimated_usd=actual_usd_u, run_id=f'shock:{regime_rev}',
                        input_bytes=in_bytes, output_bytes=out_bytes,
                        request_id=request_id, thread_id=thread_st.get('thread_id'),
                        thread_generation=thread_st.get('thread_generation'), component='c05_tier2',
                        usage_basis=usage_basis_eff, usage_source=usage_source_eff,
                        outcome='applied', dedup_key=dedup_llm_key, ts_ms=now,
                    )
                except Exception:
                    pass
            return {
                'status': 'committed', 'applied': True, 'application_outcome': 'applied',
                'kind': kind, 'request_id': request_id,
                'bulletin': bulletin, 'enqueued_tier3': enqueued_t3,
                'shared_c05_thread': thread_st,
                'latency_breakdown_ms': latency_breakdown,
                'request_provenance': request_provenance,
                'execution_authorized': False,
            }

        # --- 3. tier3_consult: atomic claim check + consultation commit + budget + request completion ---
        if kind == 'tier3_consult':
            merged_resp = dict(response)
            if u.get('actual_tokens') is not None:
                merged_resp.setdefault('actual_tokens', u['actual_tokens'])
            if actual_usd_u is not None:
                merged_resp.setdefault('actual_usd', actual_usd_u)
            if prompt_tok is not None:
                merged_resp.setdefault('prompt_tokens', prompt_tok)
            if comp_tok is not None:
                merged_resp.setdefault('completion_tokens', comp_tok)
            with self.runtime.store.atomic():
                chk = self.runtime.store.verify_active_claim(
                    request_id,
                    expected_claim_epoch=expected_claim_epoch,
                    expected_claimant=claimant_arg,
                    now_ms=(store_mod._now_ms() if live_clock else now),
                    trusted_internal_override=trusted_internal_override,
                )
                if not chk['ok']:
                    out_rej = {k: v for k, v in chk.items() if k not in ('ok', 'request')}
                    out_rej['execution_authorized'] = False
                    return out_rej
                res = self.runtime.tier3.commit_async_consultation(
                    plan_id=req['plan_id'],
                    budget_id=req['budget_id'],
                    snapshot=req['staleness_snapshot'],
                    response=merged_resp,
                    episode_key=pkt.get('episode_key') or 'host_bridge',
                    reason=pkt.get('wake_reason') or 'tier3_host',
                    priority=req['priority'],
                    dispatched_ms=req['created_ms'],
                    price_at_dispatch=(pkt.get('live_tick') or {}).get('last'),
                    latency_ms=lat_ms,
                    model=model,
                    now_ms=(None if live_clock else now),
                    request_id=request_id,
                    defer_telemetry=True,
                )
                commit_ts = (
                    int((res.get('freshness_diagnostics') or {}).get('decision_ms') or store_mod._now_ms())
                    if live_clock else now
                )
                applied = bool((res.get('result') or {}).get('applied'))
                val_info = (res.get('result') or {}).get('validation') or {}
                rej_reasons = list(val_info.get('hard_reasons') or ()) + list(val_info.get('relevance_reasons') or ())
                if not applied and not rej_reasons:
                    rej_reasons = [str(val_info.get('status') or (res.get('result') or {}).get('reason') or 'not_applied')]
                final_status = 'completed' if applied else 'rejected'
                final_outcome = 'applied' if applied else 'rejected'
                final_err = None if applied else ','.join(str(r) for r in rej_reasons)[:480]
                persisted_fdiag = val_info.get('freshness_diagnostics') or res.get('freshness_diagnostics')
                thread_st = self.runtime.store.update_c05_thread_state(thread_id=sup_thread_id, increment_turns=True, ts_ms=commit_ts)
                request_provenance['thread_id'] = thread_st.get('thread_id')
                request_provenance['thread_generation'] = thread_st.get('thread_generation')
                diag_blob = {
                    'latency_breakdown_ms': latency_breakdown,
                    'request_provenance': request_provenance,
                    'usage_provenance': usage_provenance,
                    'action': response.get('action'),
                    'outcome': final_outcome,
                    'rejection_reasons': (rej_reasons or None),
                }
                self.runtime.store.complete_host_request(
                    request_id, response=response, usage=usage, host_meta=host_meta,
                    status=final_status, apply_outcome=final_outcome, error=final_err,
                    freshness_diagnostics=persisted_fdiag, diagnostics=diag_blob,
                    thread_generation=thread_st.get('thread_generation'),
                    expected_claim_epoch=expected_claim_epoch, expected_claimant=claimant_arg,
                    trusted_internal_override=trusted_internal_override, ts_ms=commit_ts,
                )
                prec_now = self.runtime.store.get_plan(req['plan_id']) if req.get('plan_id') else None
                try:
                    dep_rev = ((prec_now or {}).get('dependency') or {}).get('dependency_revision')
                    self.runtime.store.record_consultation_diagnostic(
                        diag_id=f'cdiag:{request_id}:e{int(req.get("claim_epoch") or 0)}:{final_outcome}',
                        request_id=request_id,
                        episode_key=pkt.get('episode_key') or 'host_bridge',
                        plan_id=req.get('plan_id'),
                        plan_revision=(prec_now or {}).get('plan_revision'),
                        dependency_revision=(int(dep_rev) if dep_rev is not None else None),
                        stage='application',
                        trigger_reason=pkt.get('wake_reason') or 'tier3_host',
                        priority=req.get('priority'),
                        disposition=final_outcome,
                        freshness_diagnostics=persisted_fdiag,
                        payload=diag_blob,
                        ts_ms=commit_ts,
                    )
                except Exception:
                    pass
                try:
                    sym_now = (prec_now or {}).get('symbol') or (pkt.get('plan') or {}).get('symbol')
                    tk_now = self.runtime.hub.latest_tick(sym_now) if sym_now else None
                    px_snap, tk_ts, tk_refs = dec_ev_mod.extract_tick_evidence(tk_now)
                    self.runtime.store.record_decision_evidence(
                        dec_ev_mod.build_decision_evidence(
                            'consultation_applied' if applied else 'consultation_rejected',
                            plan_id=req.get('plan_id'),
                            plan_revision=(prec_now or {}).get('plan_revision'),
                            symbol=sym_now,
                            state_from=pkt.get('state'),
                            state_to=(prec_now or {}).get('state'),
                            reason=(str(response.get('reason') or '') if applied else (final_err or 'rejected')),
                            price_snapshot=px_snap,
                            observation_end_ms=tk_ts.get('observation_end_ms'),
                            available_ms=tk_ts.get('available_ms'),
                            evaluation_ms=commit_ts,
                            transition_ms=commit_ts,
                            dispatch_ms=req.get('created_ms'),
                            response_ms=commit_ts,
                            source_refs=[
                                *tk_refs,
                                {'request_id': request_id, 'budget_id': req.get('budget_id'), 'action': response.get('action')},
                            ],
                            extra={'outcome': final_outcome, 'rejection_reasons': ','.join(str(r) for r in rej_reasons)[:160] if rej_reasons else None},
                        ),
                        evidence_id=f'ev:consult:{request_id}:{final_outcome}',
                        ts_ms=commit_ts,
                    )
                except Exception:
                    pass
            # WP3.2/3.3: Record deduplicated LLM telemetry OUTSIDE store.atomic() after commit!
            if self.runtime.hub.bandwidth_ledger is not None:
                try:
                    self.runtime.hub.bandwidth_ledger.record_llm_call(
                        'c05_tier3', pkt.get('wake_reason') or 'tier3_host',
                        model=model,
                        prompt_tokens=prompt_tok, completion_tokens=comp_tok,
                        cached_tokens=cached_tok, reasoning_tokens=reasoning_tok,
                        latency_ms=lat_ms, estimated_usd=actual_usd_u,
                        run_id=req.get('plan_id'), input_bytes=in_bytes, output_bytes=out_bytes,
                        request_id=request_id, episode_key=pkt.get('episode_key') or 'host_bridge',
                        thread_id=thread_st.get('thread_id'), thread_generation=thread_st.get('thread_generation'),
                        component='c05_tier3', usage_basis=usage_basis_eff, usage_source=usage_source_eff,
                        outcome=final_outcome, error=final_err, dedup_key=dedup_llm_key, ts_ms=commit_ts,
                    )
                except Exception:
                    pass
            if self.logger is not None:
                self.logger.info(
                    'consultation_applied' if applied else 'consultation_rejected',
                    request_id=request_id,
                    plan_id=req.get('plan_id'),
                    action=response.get('action'),
                    outcome=final_outcome,
                    rejection_reasons=(rej_reasons or None),
                    freshness_diagnostics=(persisted_fdiag if not applied else None),
                    latency_ms=round(lat_ms, 1),
                    thread_id=thread_st.get('thread_id'),
                    turn_count=thread_st.get('turn_count'),
                )
            out_t3: Dict[str, Any] = {
                'status': 'committed' if applied else 'rejected',
                'applied': applied,
                'application_outcome': final_outcome,
                'kind': kind, 'request_id': request_id,
                'consultation_result': res,
                'shared_c05_thread': thread_st,
                'latency_breakdown_ms': latency_breakdown,
                'request_provenance': request_provenance,
                'usage_provenance': usage_provenance,
                'execution_authorized': False,
            }
            if not applied:
                out_t3['rejection_reasons'] = rej_reasons
                if persisted_fdiag:
                    out_t3['freshness_diagnostics'] = persisted_fdiag
            return out_t3

        if kind == 'c04_targeted_refresh':
            eff_now = (
                max(now, int(response['completed_ms']))
                if isinstance(response, dict) and type(response.get('completed_ms')) is int
                else now
            )
            return self._apply_targeted_c04_refresh_result(
                req=req,
                out=response,
                claim_epoch=int(req.get('claim_epoch') or 0),
                claimant=claimant_arg or req.get('claimant'),
                now_ms=eff_now,
                trusted_internal_override=trusted_internal_override,
                live_clock=live_clock,
            )

        raise C05StateError(f'unhandled request kind: {kind}')

    def _process_submitted_responses(self, now_ms: int, *, live_clock: bool = False) -> List[Dict[str, Any]]:
        """Apply durably queued CLI responses using this worker's warm Shared Evidence Hub.

        Runs selective live tick refresh OUTSIDE SQLite transactions only when the
        required symbol's tick is missing or stale. Defers with bounded backoff when
        evidence is temporarily unavailable; never marks unapplied responses as applied,
        and never stalls protection-critical deterministic Tier 1 monitoring.
        """
        outcomes: List[Dict[str, Any]] = []
        queued = self.runtime.store.list_queued_responses(now_ms=now_ms)
        for req in queued:
            rid = req['request_id']
            kind = req['kind']
            eff_now = store_mod._now_ms() if live_clock else now_ms
            try:
                att = int(req.get('apply_attempts') or 0)
                last_ms = req.get('apply_last_ms')
                if att > 0 and last_ms is not None:
                    backoff_ms = min(10_000, 2_000 * (2 ** min(att - 1, 3)))
                    if (eff_now - int(last_ms)) < backoff_ms:
                        outcomes.append({'request_id': rid, 'kind': kind, 'outcome': 'deferred_backoff', 'apply_attempts': att})
                        continue
                if kind == 'tier3_consult':
                    pid = req.get('plan_id')
                    prec = self.runtime.store.get_plan(pid) if pid else None
                    if prec is None:
                        self.runtime.store.finalize_queued_host_response(
                            rid, status='rejected', apply_outcome='rejected',
                            error=f'unknown_plan:{pid}', expected_claim_epoch=req['claim_epoch'], ts_ms=eff_now,
                        )
                        if req.get('budget_id'):
                            self.runtime.store.reconcile_consultation_budget(req['budget_id'], billed=True, usage_basis='estimated_unmeasured_host')
                        outcomes.append({'request_id': rid, 'kind': kind, 'outcome': 'rejected', 'applied': False, 'reason': 'unknown_plan'})
                        continue
                    sym = prec['symbol']
                    eval_arg = None if live_clock else eff_now
                    fresh_eval = self.runtime.hub.evaluate_freshness_eligibility(sym, now_ms=eval_arg, decision_ms=eval_arg)
                    tk_ok = bool(fresh_eval['ok'])
                    if not tk_ok and self.enable_public_network and self.runtime.hub.native_client is not None:
                        # Selective single-symbol refresh outside any SQLite transaction (RC6-V02 priority aware)!
                        prio_q = 'critical' if prec['state'] in OPEN_POSITION_STATES else 'normal'
                        p_q = self.runtime.hub.poll_native_ticks([sym], include_funding=False, now_ms=eval_arg, priority=prio_q)
                        if not p_q.get('updated') and prio_q == 'critical':
                            self.runtime.hub.poll_native_ticks([sym], include_funding=False, now_ms=eval_arg, priority='emergency')
                        fresh_eval = self.runtime.hub.evaluate_freshness_eligibility(sym, now_ms=eval_arg, decision_ms=eval_arg)
                        tk_ok = bool(fresh_eval['ok'])
                    if live_clock and fresh_eval.get('decision_ms') is not None:
                        eff_now = int(fresh_eval['decision_ms'])
                    if not tk_ok:
                        reason_txt = fresh_eval.get('summary') or 'live_tick_ineligible_at_decision'
                        d_res = self.runtime.store.record_response_deferred(
                            rid, error=f'{sym}:{reason_txt}', expected_claim_epoch=req['claim_epoch'],
                            max_apply_attempts=self.max_apply_attempts,
                            freshness_diagnostics=fresh_eval,
                            ts_ms=eff_now,
                        )
                        try:
                            self.runtime.store.record_consultation_diagnostic(
                                request_id=rid,
                                episode_key=(req.get('packet') or {}).get('episode_key'),
                                plan_id=pid,
                                plan_revision=prec.get('plan_revision'),
                                stage='queued_apply_defer',
                                trigger_reason=(req.get('packet') or {}).get('wake_reason'),
                                priority=req.get('priority'),
                                disposition=d_res.get('outcome', 'deferred'),
                                freshness_diagnostics=fresh_eval,
                                payload={'symbol': sym, 'apply_attempts': d_res.get('apply_attempts'), 'reason': reason_txt},
                                ts_ms=eff_now,
                            )
                        except Exception:
                            pass
                        if d_res.get('exhausted') and req.get('budget_id'):
                            self.runtime.store.reconcile_consultation_budget(req['budget_id'], billed=True, usage_basis='estimated_unmeasured_host')
                        outcomes.append({
                            'request_id': rid, 'kind': kind,
                            'outcome': d_res.get('outcome', 'deferred'),
                            'applied': False, 'apply_attempts': d_res.get('apply_attempts'),
                            'reason': f'{sym}:{reason_txt}',
                            'freshness_diagnostics': fresh_eval,
                        })
                        continue
                elif kind == 'tier2_shock':
                    # Selectively warm any routed active plan symbols so follow-up Tier 3 snapshots use real fresh ticks!
                    eval_arg = None if live_clock else eff_now
                    routing = (req.get('response') or {}).get('per_plan_routing') or {}
                    stale_syms = []
                    for pid_r, act_r in routing.items():
                        if act_r != 'trigger_tier3_reassessment':
                            continue
                        pr = self.runtime.store.get_plan(pid_r)
                        if pr is None:
                            continue
                        rsym = pr['symbol']
                        rf = self.runtime.hub.evaluate_freshness_eligibility(rsym, now_ms=eval_arg, decision_ms=eval_arg)
                        if not rf['ok'] and rsym not in stale_syms:
                            stale_syms.append(rsym)
                    if stale_syms and self.enable_public_network and self.runtime.hub.native_client is not None:
                        self.runtime.hub.poll_native_ticks(stale_syms, include_funding=False, now_ms=eval_arg)
                    if live_clock:
                        eff_now = store_mod._now_ms()
                with self._task_span('consultation_apply', stage='worker_response', request_id=rid) as span:
                    sub = self.submit_host_response(
                        rid,
                        req.get('response') or {},
                        usage=req.get('usage'),
                        host_meta=req.get('host_meta'),
                        expected_claim_epoch=req['claim_epoch'],
                        expected_claimant=req.get('claimant'),
                        now_ms=(None if live_clock else eff_now),
                    )
                    span['kind'] = kind
                    span['application_outcome'] = sub.get('application_outcome') or sub.get('status')
                outcomes.append({
                    'request_id': rid, 'kind': kind,
                    'outcome': sub.get('application_outcome') or sub.get('status'),
                    'status': sub.get('status'),
                    'applied': bool(sub.get('applied', sub.get('status') in ('committed', 'updated_shadow_plan'))),
                    'rejection_reasons': sub.get('rejection_reasons'),
                    'freshness_diagnostics': sub.get('freshness_diagnostics'),
                })
            except Exception as exc:
                d_res = self.runtime.store.record_response_deferred(
                    rid, error=f'{type(exc).__name__}:{str(exc)[:180]}',
                    expected_claim_epoch=req.get('claim_epoch'),
                    max_apply_attempts=self.max_apply_attempts, ts_ms=eff_now,
                )
                if d_res.get('exhausted') and req.get('budget_id'):
                    self.runtime.store.reconcile_consultation_budget(req['budget_id'], billed=True, usage_basis='estimated_unmeasured_host')
                outcomes.append({
                    'request_id': rid, 'kind': kind,
                    'outcome': d_res.get('outcome', 'deferred'),
                    'applied': False, 'error': f'{type(exc).__name__}:{str(exc)[:180]}',
                })
        return outcomes

    # --- Non-blocking Async Dispatch Helpers ---
    def _prune_bg_futures_locked(self) -> None:
        done_keys = [k for k, f in self._bg_futures.items() if f.done()]
        for k in done_keys:
            self._bg_futures.pop(k, None)

    def _depth_poll_schedule(self, symbols, plans_by_symbol, *, open_symbols, now):
        """Pace speculative watches while an authored closed sequence is incomplete."""
        due = []
        dispositions = {}
        near = set()
        for symbol in symbols:
            plans = plans_by_symbol.get(symbol, {})
            last = self._last_l2_refresh_ms.get(symbol, 0)
            tier = 2
            for record in plans.values():
                plan = record['plan']
                sequence = self.runtime.hub.entry_sequence_status(plan, now)
                if sequence is None or sequence['satisfied'] or record['state'] != 'MONITOR_ONLY':
                    tier = 0
                    break
                stages = plan['strategy_source']['entry_sequence']['stages']
                stage = next(stage for stage in stages if stage['id'] == sequence['awaiting_stage'])
                lane = rt_mod.sequence_stage_lane(stage['when'])
                bar = self.runtime.hub.latest_bar(record['symbol'], lane, closed_only=True)
                if bar and last < max(bar['ct'], bar['available_ms']) <= now:
                    tier = 1
                tick = self.runtime.hub.latest_tick(record['symbol']) or {}
                target = stage['when'].get('level')
                if (type(target) in (int, float) and target > 0 and tick.get('last')
                        and abs(tick['last'] - target) / target <= 0.004):
                    key = (symbol, record['plan_id'], record.get('plan_revision'), stage['id'])
                    near.add(key)
                    if key not in self._near_sequence_depth:
                        tier = min(tier, 1)
            if symbol in open_symbols or not plans:
                tier = 0
            interval = self.l2_refresh_interval_s if tier < 2 else max(300.0, self.l2_refresh_interval_s)
            if last and now - last < interval * 1000:
                dispositions[symbol] = 'paced_waiting_for_sequence' if tier == 2 else 'recent_refresh'
                continue
            due.append((tier, self._last_l2_attempt_ms.get(symbol, 0), symbol))
        self._near_sequence_depth = near
        return sorted(due), dispositions

    def _dispatch_bg(self, key: str, fn: Callable[[], Dict[str, Any]]) -> bool:
        with self._bg_lock:
            self._prune_bg_futures_locked()
            existing = self._bg_futures.get(key)
            if existing is not None and not existing.done():
                return False
            fut = self._executor.submit(fn)
            self._bg_futures[key] = fut

        def _done(f: concurrent.futures.Future):
            try:
                res = f.result()
            except Exception as exc:
                res = {'bg_key': key, 'error': f'{type(exc).__name__}:{str(exc)[:180]}'}
            with self._bg_lock:
                self._bg_results.append({'bg_key': key, 'result': res, 'completed_ms': store_mod._now_ms()})
                self._bg_futures.pop(key, None)

        # Register callback OUTSIDE self._bg_lock to prevent inline self-deadlock if fut finishes immediately!
        fut.add_done_callback(_done)
        return True

    def drain_bg_results(self) -> List[Dict[str, Any]]:
        with self._bg_lock:
            self._prune_bg_futures_locked()
            out = list(self._bg_results)
            self._bg_results.clear()
            return out

    def pending_bg_keys(self) -> List[str]:
        with self._bg_lock:
            self._prune_bg_futures_locked()
            return sorted(k for k, f in self._bg_futures.items() if not f.done())

    def _validate_post_refresh_state(
        self,
        *,
        req: Dict[str, Any],
        out: Any,
        claim_epoch: int,
        claimant: Optional[str],
        now_ms: int,
        trusted_internal_override: bool = False,
    ) -> Dict[str, Any]:
        """FIX03: Re-validate claim ownership/epoch, plan revision/expiry/cancellation/invalidation,
        evidence freshness, economic relevance, portfolio capacity, and execution_authorized=False
        AFTER targeted C04 research completes and BEFORE handover ingestion."""
        rid = req['request_id']
        pid = req.get('plan_id')
        pkt = req.get('packet') or {}

        # 1. Request validity, claim ownership & claim epoch fencing
        chk = self.runtime.store.verify_active_claim(
            rid,
            expected_claim_epoch=claim_epoch,
            expected_claimant=claimant,
            now_ms=now_ms,
            trusted_internal_override=trusted_internal_override,
        )
        if not chk.get('ok'):
            chk_status = chk.get('status')
            if chk_status == 'claim_expired_rejected' and pid:
                prec_exp = self.runtime.store.get_plan(pid)
                if prec_exp is not None:
                    p_clocks = (prec_exp.get('plan') or {}).get('clocks') or {}
                    e_exp = p_clocks.get('entry_expiry_ts')
                    r_dl = p_clocks.get('reassessment_deadline_ts')
                    if type(e_exp) is int and now_ms >= e_exp:
                        return {'ok': False, 'status': 'rejected', 'reason': 'plan_expired_during_refresh', 'claim_valid': False}
                    if type(r_dl) is int and now_ms >= r_dl:
                        return {'ok': False, 'status': 'rejected', 'reason': 'reassessment_deadline_expired_during_refresh', 'claim_valid': False}
            return {'ok': False, 'status': 'rejected', 'reason': f"stale_claim:{chk_status}", 'claim_valid': False}

        # 2. Original plan still exists, has not expired, cancelled, or superseded, and revision matches
        prec = self.runtime.store.get_plan(pid) if pid else None
        if prec is None:
            return {'ok': False, 'status': 'rejected', 'reason': 'plan_missing_after_refresh', 'claim_valid': True}
        plan_obj = prec.get('plan') or {}
        if prec['state'] != 'MONITOR_ONLY':
            return {'ok': False, 'status': 'rejected', 'reason': f"plan_state_changed:{prec['state']}", 'claim_valid': True}
        if int(prec.get('plan_revision') or 0) != int(pkt.get('plan_revision') or 0):
            return {'ok': False, 'status': 'rejected', 'reason': 'plan_revision_changed_during_refresh', 'claim_valid': True}
        if req.get('deadline_ms') is not None and now_ms > int(req['deadline_ms']):
            return {'ok': False, 'status': 'rejected', 'reason': 'refresh_request_deadline_expired', 'claim_valid': True}
        clocks = plan_obj.get('clocks') or {}
        expiry_ms = clocks.get('entry_expiry_ts')
        if type(expiry_ms) is int and now_ms >= expiry_ms:
            return {'ok': False, 'status': 'rejected', 'reason': 'plan_expired_during_refresh', 'claim_valid': True}
        reassess_ms = clocks.get('reassessment_deadline_ts')
        if type(reassess_ms) is int and now_ms >= reassess_ms:
            return {'ok': False, 'status': 'rejected', 'reason': 'reassessment_deadline_expired_during_refresh', 'claim_valid': True}

        # 3. Structural invalidation re-check against current hub state
        sym = prec.get('symbol') or plan_obj.get('symbol') or ''
        tk = self.runtime.hub.latest_tick(sym) if sym else None
        sat = plan_obj.get('stops_and_targets') or {}
        inv_expr = plan_obj.get('invalidation_expr')
        metrics_map = {m['id']: m for m in (plan_obj.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
        mview = rt_mod.V2MetricView(self.runtime.hub)
        if inv_expr is not None and all(mid in metrics_map for mid in rt_mod.ws1.expr_refs(inv_expr)):
            if rt_mod.engine.eval_expr(
                inv_expr, metrics_map, mview, now_ms,
                temporal_mode='forward_transition',
                activation_ms=prec.get('created_ms'),
            ) is True:
                return {'ok': False, 'status': 'rejected', 'reason': 'plan_invalidated_during_refresh', 'claim_valid': True}
        inv_lv = sat.get('invalidation_level')
        if tk is not None and tk.get('last') is not None and inv_lv is not None and prec.get('direction') in ('long', 'short'):
            px = float(tk['last'])
            crossed = (px <= float(inv_lv)) if prec['direction'] == 'long' else (px >= float(inv_lv))
            if crossed:
                return {'ok': False, 'status': 'rejected', 'reason': 'plan_invalidated_during_refresh', 'claim_valid': True}

        # 4. Output shape, explicit rejection/unavailable evidence, and execution_authorized=False
        if not isinstance(out, dict):
            return {'ok': False, 'status': 'rejected', 'reason': 'invalid_refresh_output', 'claim_valid': True}
        if out.get('status') in ('rejected', 'unavailable_evidence'):
            return {'ok': False, 'status': 'rejected', 'reason': str(out.get('reason') or out.get('status')), 'claim_valid': True}
        if out.get('economically_viable') is False:
            return {'ok': False, 'status': 'rejected', 'reason': str(out.get('reason') or 'economically_unsuitable'), 'claim_valid': True}

        handover = out.get('handover')
        if not isinstance(handover, dict):
            return {'ok': False, 'status': 'rejected', 'reason': 'missing_valid_handover', 'claim_valid': True}
        if handover.get('execution_authorized') is not False:
            return {'ok': False, 'status': 'rejected', 'reason': 'execution_authorized_violation', 'claim_valid': True}

        # 5. Evidence freshness check
        max_ev_age_ms = int(pkt.get('max_evidence_age_ms') or 900_000)
        ho_dec_ms = handover.get('decision_ms')
        if type(ho_dec_ms) is int and (now_ms - ho_dec_ms) > max_ev_age_ms:
            return {'ok': False, 'status': 'rejected', 'reason': 'stale_refresh_evidence', 'claim_valid': True}
        ho_cut_ms = handover.get('source_cutoff_ms')
        if type(ho_cut_ms) is int and (now_ms - ho_cut_ms) > max_ev_age_ms:
            return {'ok': False, 'status': 'rejected', 'reason': 'stale_refresh_evidence', 'claim_valid': True}

        # 6. Current portfolio & cluster capacity check
        if self.runtime.portfolio is not None:
            cap_now = self.runtime.portfolio.risk_capacity_summary()
            rem_port = float(cap_now.get('remaining_portfolio_risk_usd') or 0.0)
            if rem_port <= 0.0:
                return {'ok': False, 'status': 'rejected', 'reason': 'portfolio_capacity_exhausted_during_refresh', 'claim_valid': True}
            cl_id = prec.get('cluster_id') or (plan_obj.get('cluster_ids') or [None])[0]
            if cl_id:
                cl_ent = (cap_now.get('cluster_risk') or {}).get(cl_id)
                if isinstance(cl_ent, dict) and float(cl_ent.get('remaining_risk_usd') or 0.0) <= 0.0:
                    return {'ok': False, 'status': 'rejected', 'reason': 'cluster_capacity_exhausted_during_refresh', 'claim_valid': True}

        return {'ok': True, 'handover': handover, 'claim_valid': True}

    def _apply_targeted_c04_refresh_result(
        self,
        *,
        req: Dict[str, Any],
        out: Any,
        claim_epoch: int,
        claimant: Optional[str],
        now_ms: int,
        trusted_internal_override: bool = False,
        live_clock: bool = False,
    ) -> Dict[str, Any]:
        started = time.monotonic()
        rid = req['request_id']
        pid = req.get('plan_id')
        post_chk = self._validate_post_refresh_state(
            req=req, out=out, claim_epoch=claim_epoch, claimant=claimant,
            now_ms=now_ms, trusted_internal_override=trusted_internal_override,
        )
        if not post_chk.get('ok'):
            reason_r = str(post_chk.get('reason') or 'rejected')
            if post_chk.get('claim_valid'):
                try:
                    self.runtime.store.complete_host_request(
                        rid, response={'status': 'rejected', 'reason': reason_r}, expected_claim_epoch=claim_epoch, ts_ms=now_ms,
                    )
                except Exception:
                    pass
                if pid:
                    self.runtime.store.record_targeted_c04_refresh_outcome(pid, f'rejected:{reason_r}')
            return {'request_id': rid, 'plan_id': pid, 'status': 'rejected', 'reason': reason_r, 'execution_authorized': False}

        handover = post_chk['handover']
        compiler_fn = self.compiler_fn
        if not callable(compiler_fn) and isinstance(out.get('plans'), list):
            proposals = out['plans']

            def compiler_fn(batch):
                opportunity_ids = {item['opportunity_id'] for item in batch['opportunities']}
                return [
                    plan for plan in proposals
                    if isinstance(plan, dict) and plan.get('opportunity_id') in opportunity_ids
                ]

        if not callable(compiler_fn):
            try:
                self.runtime.store.complete_host_request(
                    rid, response={'status': 'rejected', 'reason': 'missing_compiler_fn'}, expected_claim_epoch=claim_epoch, ts_ms=now_ms,
                )
            except Exception:
                pass
            if pid:
                self.runtime.store.record_targeted_c04_refresh_outcome(pid, 'rejected:missing_compiler_fn')
            return {'request_id': rid, 'plan_id': pid, 'status': 'rejected', 'reason': 'missing_compiler_fn', 'execution_authorized': False}

        pkt = req.get('packet') or {}
        persist_now_fn = getattr(self, 'persist_now_fn', None)

        def persistence_time() -> int:
            if callable(persist_now_fn):
                return int(persist_now_fn(now_ms))
            elapsed_ms = int((time.monotonic() - started) * 1000)
            advancing_ms = now_ms + elapsed_ms
            return max(advancing_ms, store_mod._now_ms()) if live_clock else advancing_ms

        cap_cfg = self.runtime.portfolio.risk_capacity_summary() if self.runtime.portfolio is not None else {}
        fence = {
            'request_id': rid,
            'expected_claim_epoch': claim_epoch,
            'expected_claimant': claimant,
            'trusted_internal_override': trusted_internal_override,
            'plan_id': pid,
            'expected_state': 'MONITOR_ONLY',
            'expected_plan_revision': int(pkt.get('plan_revision') or 0),
            'fence_now_ms': persistence_time(),
            'persistence_time': persistence_time,
            'max_portfolio_risk_usd': cap_cfg.get('max_portfolio_risk_usd'),
            'max_cluster_risk_usd': cap_cfg.get('max_cluster_risk_usd'),
        }
        ing = self.runtime.ingest_handover(
            handover,
            compiler_fn=compiler_fn,
            c05_decision_ms=max(now_ms, int(handover.get('decision_ms') or now_ms)),
            ts_ms=fence['fence_now_ms'],
            pre_commit_fence=fence,
        )
        if ing.get('status') == 'fenced_rejected':
            reason_f = str(ing.get('reason') or 'fenced_rejected')
            if ing.get('claim_valid'):
                try:
                    self.runtime.store.complete_host_request(
                        rid, response={'status': 'rejected', 'reason': reason_f}, expected_claim_epoch=claim_epoch, ts_ms=persistence_time(),
                    )
                except Exception:
                    pass
                if pid:
                    self.runtime.store.record_targeted_c04_refresh_outcome(pid, f'rejected:{reason_f}')
            return {'request_id': rid, 'plan_id': pid, 'status': 'rejected', 'reason': reason_f, 'ingest': ing, 'execution_authorized': False}
        st_out = 'updated_shadow_plan' if ing.get('status') == 'consumed' else f"compile_rejected:{ing.get('status')}"
        if not ing.get('host_request_completed'):
            self.runtime.store.complete_host_request(
                rid, response={'status': st_out, 'ingest': ing}, expected_claim_epoch=claim_epoch, ts_ms=persistence_time(),
            )
        if pid:
            self.runtime.store.record_targeted_c04_refresh_outcome(pid, st_out)
        return {'request_id': rid, 'plan_id': pid, 'status': st_out, 'ingest': ing, 'execution_authorized': False}

    def process_targeted_c04_refreshes(
        self,
        refresh_runner_fn,
        *,
        now_ms: Optional[int] = None,
        claimant: Optional[str] = None,
        estimated_latency_ms: int = 0,
    ) -> List[Dict[str, Any]]:
        """Claim and execute pending durable c04_targeted_refresh requests end-to-end.

        Re-verifies plan state, revision, opportunity deadlines, and latency feasibility
        at dispatch time (preventing wasted host inference on expired requests), executes
        fresh targeted C04 evaluation (allow_recursive=False, execution_authorized=False),
        re-validates claim/revision/expiry/invalidation/freshness/capacity post-research
        (FIX03), compiles and risk-validates the handover via runtime.ingest_handover, and
        records the durable outcome (updated shadow plan or justified rejection).
        """
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        cl_id = claimant or self.agent_id or 'c05-worker-refresh'
        results: List[Dict[str, Any]] = []
        pending = [
            r for r in self.runtime.store.list_host_requests(statuses=('pending',))
            if r.get('kind') == 'c04_targeted_refresh'
        ]
        for req in pending:
            rid = req['request_id']
            pid = req.get('plan_id')
            pkt = req.get('packet') or {}
            if req.get('deadline_ms') is not None and now > int(req['deadline_ms']):
                self.runtime.store.expire_stale_host_requests(now_ms=now)
                if pid:
                    self.runtime.store.record_targeted_c04_refresh_outcome(pid, 'expired')
                results.append({'request_id': rid, 'plan_id': pid, 'status': 'expired', 'execution_authorized': False})
                continue
            cl = self.runtime.store.claim_host_request(rid, claimant=cl_id, ts_ms=now)
            if cl is None:
                continue
            prec = self.runtime.store.get_plan(pid) if pid else None
            if prec is None or prec['state'] != 'MONITOR_ONLY' or int(prec.get('plan_revision') or 0) != int(pkt.get('plan_revision') or 0):
                self.runtime.store.complete_host_request(
                    rid, response={'status': 'obsolete_plan_changed'}, expected_claim_epoch=cl['claim_epoch'], ts_ms=now,
                )
                if pid:
                    self.runtime.store.record_targeted_c04_refresh_outcome(pid, 'obsolete_plan_changed')
                results.append({'request_id': rid, 'plan_id': pid, 'status': 'obsolete_plan_changed', 'execution_authorized': False})
                continue
            plan_clocks = (prec.get('plan') or {}).get('clocks') or {}
            reassess_ms = plan_clocks.get('reassessment_deadline_ts', pkt.get('reassessment_deadline_ts'))
            entry_exp_ms = plan_clocks.get('entry_expiry_ts', pkt.get('entry_expiry_ts'))
            opp_reason = None
            opp_dl = None
            if type(reassess_ms) is int and now >= reassess_ms:
                opp_reason = 'reassessment_deadline_expired_before_dispatch'
                opp_dl = int(reassess_ms)
            elif type(entry_exp_ms) is int and now >= entry_exp_ms:
                opp_reason = 'plan_expired_before_dispatch'
                opp_dl = int(entry_exp_ms)
            else:
                avail_dls = [int(d) for d in (reassess_ms, entry_exp_ms) if type(d) is int]
                if avail_dls and estimated_latency_ms and int(estimated_latency_ms) > 0:
                    nearest_dl = min(avail_dls)
                    if (now + int(estimated_latency_ms)) >= nearest_dl:
                        opp_reason = 'deadline_infeasible_before_dispatch'
                        opp_dl = nearest_dl
            if opp_reason is not None:
                self.runtime.store.complete_host_request(
                    rid,
                    response={'status': 'rejected', 'reason': opp_reason, 'opportunity_deadline_ms': opp_dl},
                    expected_claim_epoch=cl['claim_epoch'],
                    ts_ms=now,
                )
                if pid:
                    self.runtime.store.record_targeted_c04_refresh_outcome(pid, f'rejected:{opp_reason}')
                results.append({'request_id': rid, 'plan_id': pid, 'status': 'rejected', 'reason': opp_reason, 'execution_authorized': False})
                continue
            t_run0 = time.monotonic()
            try:
                out = refresh_runner_fn(dict(pkt, request_id=rid, claim_epoch=cl['claim_epoch'], allow_recursive=False, execution_authorized=False))
            except Exception as exc:
                err_now = store_mod._now_ms() if now_ms is None else now + max(0, int((time.monotonic() - t_run0) * 1000))
                self.runtime.store.complete_host_request(
                    rid, response={'status': 'refresh_error', 'error': str(exc)}, expected_claim_epoch=cl['claim_epoch'], ts_ms=err_now,
                )
                if pid:
                    self.runtime.store.record_targeted_c04_refresh_outcome(pid, f'refresh_error:{type(exc).__name__}')
                results.append({'request_id': rid, 'plan_id': pid, 'status': 'refresh_error', 'error': str(exc), 'execution_authorized': False})
                continue
            if now_ms is None:
                comp_now = store_mod._now_ms()
            elif isinstance(out, dict) and type(out.get('completed_ms')) is int:
                comp_now = max(now, int(out['completed_ms']))
            else:
                comp_now = now + max(0, int((time.monotonic() - t_run0) * 1000))
            res_item = self._apply_targeted_c04_refresh_result(
                req=req, out=out, claim_epoch=int(cl['claim_epoch']), claimant=cl_id, now_ms=comp_now,
                live_clock=now_ms is None,
            )
            results.append(res_item)
        return results

    def _scan_inbox(self, now_ms: int) -> List[Dict[str, Any]]:
        """Non-blocking scan of `c05_inbox_dir` for new authoritative C04->C05 handovers."""
        if self.c05_inbox_dir is None or not self.c05_inbox_dir.is_dir():
            return []
        events: List[Dict[str, Any]] = []
        for fp in sorted(self.c05_inbox_dir.glob('*.json')):
            try:
                ho = json.loads(fp.read_text(encoding='utf-8-sig'))
            except Exception:
                continue
            if not isinstance(ho, dict) or ho.get('schema') != 'openbot-c05-wp2-handover-v1':
                continue
            bid = ho.get('bundle_id')
            if not bid:
                continue
            intake = self.runtime.store.get_handover_intake(bid)
            if intake is not None and intake['status'] in ('CONSUMED', 'QUARANTINED', 'FAILED_TERMINAL'):
                continue
            if ho.get('execution_authorized') is not False:
                self.runtime.store.record_handover_failure(
                    bid, c04_run_id=ho.get('c04_run_id', 'unknown'),
                    error='hard lock violation: execution_authorized must be false', terminal=True, ts_ms=now_ms,
                )
                events.append({'action': 'handover_quarantined', 'bundle_id': bid, 'reason': 'execution_authorized_violation'})
                continue
            if callable(self.compiler_fn):
                def _run_bg_compile(_ho=ho, _now=now_ms, _bid=bid):
                    _t0 = time.monotonic()
                    res = self.runtime.ingest_handover(
                        _ho, compiler_fn=self.compiler_fn, c05_decision_ms=max(_now, int(_ho['decision_ms'])), ts_ms=_now,
                    )
                    try:
                        _in_b = len(json.dumps(_ho, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))
                        _out_b = len(json.dumps(res, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))
                        self.runtime.store.record_llm_telemetry(
                            kind='c05_compile',
                            dedup_key=f'compile:{_bid}:{_now}',
                            model='local_deterministic_compiler',
                            input_bytes=_in_b,
                            output_bytes=_out_b,
                            latency_ms=round((time.monotonic() - _t0) * 1000.0, 2),
                            status=str(res.get('status') or 'completed'),
                            usage_basis='estimated_unmeasured_host',
                            usage_provenance={
                                'usage_basis': 'local_deterministic_compiler',
                                'usage_source': 'byte_estimate_fallback',
                                'provider_tokens_measured': False,
                                'estimated_prompt_tokens': max(1, _in_b // 4),
                                'estimated_completion_tokens': max(1, _out_b // 4),
                                'bundle_id': _bid,
                            },
                            ts_ms=_now,
                        )
                    except Exception:
                        pass
                    if res.get('status') not in ('consumed', 'duplicate_ignored'):
                        self.runtime.store.record_handover_failure(
                            _bid, c04_run_id=_ho.get('c04_run_id', 'unknown'),
                            error=f"bg_compile_failed:{res.get('rejected_plans') or res.get('missing_dispositions')}",
                            max_attempts=2, ts_ms=_now,
                        )
                    return res
                dispatched = self._dispatch_bg(f'compile:{bid}', _run_bg_compile)
                if dispatched:
                    events.append({'action': 'bg_compile_dispatched', 'bundle_id': bid})
            else:
                enq = self.enqueue_handover_for_host(fp, c05_decision_ms=max(now_ms, int(ho['decision_ms'])), now_ms=now_ms)
                if enq.get('status') == 'enqueued':
                    events.append({'action': 'host_compile_enqueued', 'bundle_id': bid, 'request_id': enq['request_id']})
        return events

    def _check_benchmark_shock(self, now_ms: int) -> Optional[Dict[str, Any]]:
        """Track rolling BTC/ETH price history and detect material market shocks automatically."""
        moves: Dict[str, float] = {}
        for sym in ('BTCUSDT', 'ETHUSDT'):
            tk = self.runtime.hub.latest_tick(sym)
            if tk is None:
                continue
            hist = self._bench_history[sym]
            hist.append((int(tk['observation_end_ms']), float(tk['last'])))
            while hist and (now_ms - hist[0][0]) > self.shock_window_ms:
                hist.popleft()
            if len(hist) >= 2 and hist[0][1] > 0:
                moves[sym] = (hist[-1][1] - hist[0][1]) / hist[0][1] * 10_000.0
        btc_bps = moves.get('BTCUSDT', 0.0)
        eth_bps = moves.get('ETHUSDT', 0.0)
        if max(abs(btc_bps), abs(eth_bps)) < self.shock_threshold_bps:
            return None
        if (now_ms - self._last_shock_ms) < self.shock_cooldown_ms:
            return None
        self._last_shock_ms = now_ms
        summary = f'Benchmark move detected: BTC {btc_bps:+.1f} bps, ETH {eth_bps:+.1f} bps'
        if callable(self.runtime.tier2.shared_llm_fn):
            # Register shock immediately on main thread (detection time!), run shared LLM in background!
            self._dispatch_bg(
                f'tier2:{now_ms}',
                lambda: self.runtime.handle_market_shock(
                    shock_summary=summary, btc_move_bps=btc_bps, eth_move_bps=eth_bps,
                    deterministic_rules_suffice=False, auto_route_tier3=True, now_ms=now_ms,
                ),
            )
            return {'detected': True, 'mode': 'bg_callback', 'btc_move_bps': btc_bps, 'eth_move_bps': eth_bps}
        enq = self.enqueue_tier2_for_host(
            shock_summary=summary, btc_move_bps=btc_bps, eth_move_bps=eth_bps, now_ms=now_ms,
        )
        return {'detected': True, 'mode': 'host_queue', **enq, 'btc_move_bps': btc_bps, 'eth_move_bps': eth_bps}

    def recover_if_gap(
        self,
        *,
        now_ms: Optional[int] = None,
        gap_threshold_ms: Optional[int] = None,
        bars_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        respect_backoff: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Detect meaningful offline/disconnect observation gaps and reconcile persistent recovery episodes.

        - Persists `offline_recovery_episode_state` across ticks, WS reconnects, and restarts.
        - Uses selective sub-interval retries and budget-aware REST priorities (`critical` ONLY for
          open-position symbols; `normal` for pre-entry/benchmark symbols) with exponential backoff.
        - Separates incomplete data coverage (`coverage_uncertainty`, zero `regime_revision` bump)
          from genuine material market shocks (`market_shock`, immediate `regime_revision` bump).
        - Deduplicates escalations at origin and closes the episode cleanly once intervals verify complete.
        """
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        last_seen = self.runtime.store.get_meta('last_seen_ms')
        rec_wm = self.runtime.store.get_meta('recovery_watermark_ms')
        worker_cont = self.runtime.store.get_meta('worker_continuity_cursor_ms')
        unresolved_prev = self.runtime.store.get_meta('unresolved_recovery_intervals') or {}
        ep_prev = self._recovery_episode_state()
        if last_seen is None and rec_wm is None and worker_cont is None:
            return None
        thresh = int(gap_threshold_ms if gap_threshold_ms is not None else self.offline_gap_threshold_ms)
        # WP2.1: Separate live worker continuity from verified historical recovery watermark!
        # When no unresolved intervals exist AND worker continuity remained uninterrupted (< thresh),
        # a stale recovery_watermark_ms MUST NOT fabricate an artificial offline recovery episode!
        if not unresolved_prev and worker_cont is not None and (now - int(worker_cont)) < thresh:
            if ep_prev and ep_prev.get('status') == 'open':
                closed_ep = {**ep_prev, 'status': 'closed', 'closed_ms': now, 'unresolved_by_symbol': {}, 'next_retry_ms': None}
                self.runtime.store.set_meta('offline_recovery_episode_state', closed_ep, ts_ms=now)
            return None
        if unresolved_prev:
            last_seen_i = min(int(last_seen), int(rec_wm)) if (last_seen is not None and rec_wm is not None) else int(rec_wm if rec_wm is not None else last_seen)
        elif worker_cont is not None:
            last_seen_i = int(worker_cont)
        else:
            last_seen_i = min(int(last_seen), int(rec_wm)) if (last_seen is not None and rec_wm is not None) else int(last_seen if last_seen is not None else rec_wm)
        if not unresolved_prev and (now - last_seen_i) < thresh:
            if ep_prev and ep_prev.get('status') == 'open':
                closed_ep = {**ep_prev, 'status': 'closed', 'closed_ms': now, 'unresolved_by_symbol': {}, 'next_retry_ms': None}
                self.runtime.store.set_meta('offline_recovery_episode_state', closed_ep, ts_ms=now)
            return None
        # WP2.1: Exclude SUSPENDED and terminal plans from recovery!
        active_plans = self.runtime.store.list_plans(states=RECOVERY_ACTIVE_STATES)
        if not active_plans:
            from c05_shadow import record_retired_recovery_intervals
            with self.runtime.store.atomic():
                record_retired_recovery_intervals(
                    self.runtime.store, unresolved_prev,
                    gap_start_ms=int((ep_prev or {}).get('gap_start_ms') or last_seen_i),
                    now_ms=now,
                )
                self.runtime.store.set_meta('last_seen_ms', now, ts_ms=now)
                self.runtime.store.set_meta('recovery_watermark_ms', now, ts_ms=now)
                self.runtime.store.set_meta('unresolved_recovery_intervals', {}, ts_ms=now)
                if ep_prev and ep_prev.get('status') == 'open':
                    closed_ep = {
                        **ep_prev, 'status': 'closed_unverified' if unresolved_prev else 'closed',
                        'closed_ms': now, 'unresolved_by_symbol': unresolved_prev, 'next_retry_ms': None,
                    }
                    self.runtime.store.set_meta('offline_recovery_episode_state', closed_ep, ts_ms=now)
            return None

        # Preserve the open episode identity across partial recovery progress (when recovery_watermark_ms advances).
        is_same_open_ep = bool(
            ep_prev
            and ep_prev.get('status') == 'open'
            and unresolved_prev
            and last_seen_i >= int(ep_prev.get('gap_start_ms') or last_seen_i)
        )
        episode_id = str(ep_prev['episode_id']) if (is_same_open_ep and ep_prev.get('episode_id')) else f'gap:{last_seen_i}'
        if respect_backoff and is_same_open_ep:
            next_due = ep_prev.get('next_retry_ms')
            if next_due is not None and now < int(next_due):
                return None

        open_pos_syms = {p['symbol'] for p in self.runtime.store.list_positions(status='OPEN')}
        affected_syms = sorted({p['symbol'] for p in active_plans} | {'BTCUSDT', 'ETHUSDT'})
        # Snap live recovery bar endpoint to latest closed 1m bar so forming minutes never look missing.
        bar_end_ms = (now // 60_000) * 60_000 if (now_ms is None and (now - last_seen_i) >= 60_000) else now
        if bar_end_ms < last_seen_i:
            bar_end_ms = now

        bstat = self._read_rest_budget_state()
        allow_native_by_symbol: Dict[str, bool] = {}
        priority_by_symbol: Dict[str, str] = {}
        for sym in affected_syms:
            if sym in open_pos_syms:
                priority_by_symbol[sym] = 'critical'
                allow_native_by_symbol[sym] = (not bstat['stopped']) and (
                    bstat['critical_remaining'] is None or int(bstat['critical_remaining']) > 0
                )
            else:
                priority_by_symbol[sym] = 'normal'
                allow_native_by_symbol[sym] = (not bstat['stopped']) and (
                    bstat['normal_remaining'] is None or int(bstat['normal_remaining']) > 0
                )

        # Selective sub-interval fetch on retries (never re-fetch already verified symbols or intervals!)
        target_intervals_by_symbol: Optional[Dict[str, List[List[int]]]] = None
        if is_same_open_ep and isinstance(unresolved_prev, dict) and unresolved_prev:
            prev_target_end = int(ep_prev.get('target_end_ms') or last_seen_i)
            prev_known_syms = set(ep_prev.get('affected_symbols') or ())
            prev_bench_unres = dict(ep_prev.get('bench_unresolved_intervals') or {})
            target_intervals_by_symbol = {}
            for sym in affected_syms:
                if sym not in prev_known_syms:
                    target_intervals_by_symbol[sym] = [[last_seen_i, bar_end_ms]]
                else:
                    ivs = [list(iv) for iv in (unresolved_prev.get(sym) or prev_bench_unres.get(sym) or ())]
                    if bar_end_ms > prev_target_end + 60_000:
                        ivs.append([prev_target_end, bar_end_ms])
                    if ivs:
                        target_intervals_by_symbol[sym] = ivs

        gap_fetch_meta: Dict[str, Any] = {'native_attempts': 0, 'native_denied': 0, 'skipped_budget_symbols': [], 'skipped_covered_symbols': []}
        if bars_by_symbol is None:
            gap_bars = self.runtime.hub.fetch_gap_bars(
                affected_syms,
                last_seen_ms=last_seen_i,
                now_ms=bar_end_ms,
                lane='1m',
                target_intervals_by_symbol=target_intervals_by_symbol,
                priority_by_symbol=priority_by_symbol,
                allow_native_by_symbol=allow_native_by_symbol,
            )
            gap_fetch_meta = dict(getattr(self.runtime.hub, '_last_gap_fetch_meta', None) or gap_fetch_meta)
        else:
            gap_bars = dict(bars_by_symbol)
        v4_ok = not getattr(self.runtime.hub, '_v4_outage', False)
        # Reconstruct benchmark move across the gap WITH explicit interval coverage verification
        # and local Collector V4 benchmark (1m) / flow (5m) fallback (WP2 2.13/2.14: never fake +0.0 bps!).
        import c05_shadow as _sh
        prior_verified = dict((ep_prev or {}).get('verified_intervals') or {}) if is_same_open_ep else {}
        bench_moves: Dict[str, Optional[float]] = {}
        bench_coverage: Dict[str, Dict[str, Any]] = {}
        bench_sources: Dict[str, str] = {}
        for bsym in ('BTCUSDT', 'ETHUSDT'):
            bb = [b for b in (gap_bars.get(bsym) or ()) if _sh._is_valid_closed_recovery_bar(b, v4_integrity_ok=v4_ok)]
            bcov = _sh.assess_interval_coverage(bb, start_ms=last_seen_i, end_ms=bar_end_ms, v4_integrity_ok=v4_ok)
            if prior_verified.get(bsym):
                bcov = _sh.merge_verified_coverage(bcov, prior_verified[bsym], start_ms=last_seen_i, end_ms=bar_end_ms)
            bench_coverage[bsym] = bcov
            mv_found: Optional[float] = None
            if bb:
                bb_sorted = sorted(bb, key=lambda b: _sh._bar_bounds(b))
                first_o = float(bb_sorted[0].get('o', bb_sorted[0].get('c', 0.0)))
                last_c = float(bb_sorted[-1].get('c', 0.0))
                if first_o > 0 and last_c > 0:
                    mv_bps = (last_c - first_o) / first_o * 10_000.0
                    if bcov['complete'] or abs(mv_bps) >= self.shock_threshold_bps:
                        mv_found = mv_bps
                        bench_sources[bsym] = 'gap_bars'
            # Local V4 benchmark/flow fallback when native gap bars are missing or incomplete
            if mv_found is None or not bcov.get('complete'):
                v4_bm = self.runtime.hub.local_benchmark_move_bps(bsym, start_ms=last_seen_i, end_ms=bar_end_ms, now_ms=now)
                if v4_bm.get('available') and v4_bm.get('move_bps') is not None:
                    if mv_found is None or (v4_bm.get('coverage_complete') and not bcov.get('complete')):
                        mv_found = float(v4_bm['move_bps'])
                        bench_sources[bsym] = str(v4_bm['source'])
                        if v4_bm.get('coverage_complete'):
                            bcov = {**bcov, 'complete': True, 'v4_fallback_source': v4_bm['source']}
                            bench_coverage[bsym] = bcov
            bench_moves[bsym] = mv_found
        numeric_moves = [abs(v) for v in bench_moves.values() if v is not None]
        max_bench_bps = max(numeric_moves) if numeric_moves else None
        with self._task_span('offline_replay', stage='worker_recovery') as span:
            rec = self.runtime.recover_from_offline(
                now_ms=bar_end_ms,
                bars_by_symbol=gap_bars,
                v4_integrity_ok=v4_ok,
                btc_eth_move_bps=max_bench_bps,
                has_1m_disambiguation=None,
                benchmark_coverage=bench_coverage,
                prior_verified_intervals=(prior_verified or None),
            )
            span['recovery_outcome'] = rec.get('outcome')
        merged_verified: Dict[str, List[List[int]]] = {
            s: list(ivs) for s, ivs in (rec.get('verified_intervals') or {}).items() if ivs
        }
        for bsym in ('BTCUSDT', 'ETHUSDT'):
            b_ivs = (bench_coverage.get(bsym) or {}).get('verified_intervals') or []
            if b_ivs and bsym not in merged_verified:
                merged_verified[bsym] = [list(x) for x in b_ivs]
        bench_unresolved_map: Dict[str, List[List[int]]] = {
            bsym: [list(x) for x in (bench_coverage[bsym].get('unresolved_intervals') or ())]
            for bsym in ('BTCUSDT', 'ETHUSDT')
            if bench_coverage.get(bsym) and not bench_coverage[bsym].get('complete') and (bench_coverage[bsym].get('unresolved_intervals'))
        }

        # Reconcile persistent recovery episode state & backoff BEFORE any LLM escalation.
        enq_now = store_mod._now_ms() if now_ms is None else now
        active_unresolved = rec.get('active_unresolved_intervals', rec['unresolved_intervals'])
        retired_unresolved = rec.get('retired_unresolved_intervals') or {}
        is_closed = not active_unresolved and bool(
            retired_unresolved or rec['coverage_completeness'] in ('complete', 'complete_via_native_fallback')
        )
        cur_sig = self._unresolved_episode_signature(active_unresolved)
        prev_wm = int(ep_prev.get('recovery_watermark_ms') or last_seen_i) if is_same_open_ep else last_seen_i
        prev_unres = (ep_prev.get('unresolved_by_symbol') or {}) if is_same_open_ep else {}
        prev_iv_count = sum(len(v) for v in prev_unres.values())
        cur_iv_count = sum(len(v) for v in active_unresolved.values())
        made_progress = bool(
            is_same_open_ep and (
                int(rec['recovery_watermark_ms']) > prev_wm
                or len(active_unresolved) < len(prev_unres)
                or cur_iv_count < prev_iv_count
            )
        )
        budget_deferred = bool(
            gap_fetch_meta.get('skipped_budget_symbols')
            or gap_fetch_meta.get('native_denied', 0) > 0
            or (bstat['available'] and bstat['stopped'])
        )

        ep_gap_start = int(ep_prev.get('gap_start_ms') or last_seen_i) if is_same_open_ep else last_seen_i
        if is_closed:
            ep_state: Dict[str, Any] = {
                'episode_id': episode_id,
                'gap_start_ms': ep_gap_start,
                'target_end_ms': bar_end_ms,
                'opened_ms': int((ep_prev or {}).get('opened_ms') or enq_now) if is_same_open_ep else enq_now,
                'last_attempt_ms': enq_now,
                'next_retry_ms': None,
                'retry_count': int((ep_prev or {}).get('retry_count') or 0) + 1 if is_same_open_ep else 1,
                'consecutive_no_progress': 0,
                'budget_deferred_count': int((ep_prev or {}).get('budget_deferred_count') or 0) if is_same_open_ep else 0,
                'recovery_watermark_ms': int(rec['recovery_watermark_ms']),
                'unresolved_sig': cur_sig,
                'unresolved_by_symbol': retired_unresolved,
                'verified_intervals': merged_verified,
                'affected_symbols': affected_syms,
                'last_coverage_completeness': rec['coverage_completeness'],
                'uncertainty_escalated': bool((ep_prev or {}).get('uncertainty_escalated')) if is_same_open_ep else False,
                'uncertainty_escalated_sig': (ep_prev or {}).get('uncertainty_escalated_sig') if is_same_open_ep else None,
                'last_v4_ok': bool(v4_ok),
                'open_pos_unresolved': [],
                'last_shock_ms': (ep_prev or {}).get('last_shock_ms') if is_same_open_ep else None,
                'last_shock_bucket': (ep_prev or {}).get('last_shock_bucket') if is_same_open_ep else None,
                'last_max_bench_bps': (ep_prev or {}).get('last_max_bench_bps') if is_same_open_ep else None,
                'tier3_woken_plan_ids': list((ep_prev or {}).get('tier3_woken_plan_ids') or ()) if is_same_open_ep else [],
                'status': 'closed_unverified' if retired_unresolved else 'closed',
                'closed_ms': enq_now,
            }
        else:
            consec_np = 0 if (not is_same_open_ep or made_progress) else (int(ep_prev.get('consecutive_no_progress') or 0) + 1)
            step_idx = min(len(self.RECOVERY_BACKOFF_STEPS_MS) - 1, consec_np)
            backoff_ms = self.RECOVERY_BACKOFF_STEPS_MS[step_idx]
            if budget_deferred and not made_progress:
                backoff_ms = max(120_000, backoff_ms)
            ep_state = {
                'episode_id': episode_id,
                'gap_start_ms': ep_gap_start,
                'target_end_ms': bar_end_ms,
                'opened_ms': int((ep_prev or {}).get('opened_ms') or enq_now) if is_same_open_ep else enq_now,
                'last_attempt_ms': enq_now,
                'next_retry_ms': enq_now + backoff_ms,
                'retry_count': (int(ep_prev.get('retry_count') or 0) + 1) if is_same_open_ep else 1,
                'consecutive_no_progress': consec_np,
                'budget_deferred_count': (int(ep_prev.get('budget_deferred_count') or 0) + (1 if budget_deferred else 0)) if is_same_open_ep else (1 if budget_deferred else 0),
                'recovery_watermark_ms': int(rec['recovery_watermark_ms']),
                'unresolved_sig': cur_sig,
                'unresolved_by_symbol': active_unresolved,
                'bench_unresolved_intervals': bench_unresolved_map,
                'verified_intervals': merged_verified,
                'affected_symbols': affected_syms,
                'last_coverage_completeness': rec['coverage_completeness'],
                'uncertainty_escalated': bool(ep_prev.get('uncertainty_escalated')) if is_same_open_ep else False,
                'uncertainty_escalated_sig': ep_prev.get('uncertainty_escalated_sig') if is_same_open_ep else None,
                'last_v4_ok': bool(ep_prev.get('last_v4_ok', True)) if is_same_open_ep else bool(v4_ok),
                'open_pos_unresolved': list(ep_prev.get('open_pos_unresolved') or ()) if is_same_open_ep else [],
                'last_shock_ms': ep_prev.get('last_shock_ms') if is_same_open_ep else None,
                'last_shock_bucket': ep_prev.get('last_shock_bucket') if is_same_open_ep else None,
                'last_max_bench_bps': ep_prev.get('last_max_bench_bps') if is_same_open_ep else None,
                'tier3_woken_plan_ids': list(ep_prev.get('tier3_woken_plan_ids') or ()) if is_same_open_ep else [],
                'status': 'open',
                'closed_ms': None,
            }

        # Origin-gated Tier 2 escalation:
        # 1) Genuine material market shock -> bump regime_revision & enqueue P1 market_shock (deduped by episode+direction+severity).
        # 2) Incomplete coverage without shock -> NEVER bump regime_revision; escalate ONCE per episode
        #    (or on materially worsened uncertainty/open-position risk) as coverage_uncertainty.
        tier2_action: Optional[Dict[str, Any]] = None
        material_shock = bool(rec.get('material_market_shock'))
        tier2_reason = rec.get('tier2_reason')
        if material_shock and max_bench_bps is not None:
            btc_m = bench_moves.get('BTCUSDT')
            eth_m = bench_moves.get('ETHUSDT')
            dom_dir = (
                ('up' if (btc_m or 0.0) >= 0 else 'down')
                if (eth_m is None or (btc_m is not None and abs(btc_m) >= abs(eth_m)))
                else ('up' if (eth_m or 0.0) >= 0 else 'down')
            )
            sev_bucket = int(abs(max_bench_bps) // 100)
            shock_bucket = f'{dom_dir}:{sev_bucket}'
            prev_sb = ep_state.get('last_shock_bucket')
            prev_dir = prev_sb.split(':', 1)[0] if isinstance(prev_sb, str) and ':' in prev_sb else None
            prev_mag = float(ep_state.get('last_max_bench_bps') or 0.0)
            shock_is_material_new = (
                prev_sb is None
                or dom_dir != prev_dir
                or shock_bucket != prev_sb
                or abs(max_bench_bps) >= prev_mag + 100.0
            )
            if shock_is_material_new:
                cov_note = 'complete' if all(c.get('complete') for c in bench_coverage.values()) else 'incomplete_coverage'
                btc_disp = f'{btc_m:+.1f} bps' if btc_m is not None else 'unavailable (incomplete_coverage)'
                eth_disp = f'{eth_m:+.1f} bps' if eth_m is not None else 'unavailable (incomplete_coverage)'
                tier2_action = self.enqueue_tier2_for_host(
                    shock_summary=f'Offline gap benchmark check ({cov_note}): BTC {btc_disp}, ETH {eth_disp}',
                    btc_move_bps=btc_m,
                    eth_move_bps=eth_m,
                    now_ms=enq_now,
                    event_kind='market_shock',
                    bump_regime_revision=True,
                    dedup_bundle_id=f'gap-shock:{episode_id}:{shock_bucket}',
                    extra_packet={
                        'recovery_episode_id': episode_id,
                        'benchmark_coverage': bench_coverage,
                        'evidence_uncertainty': rec.get('evidence_uncertainty'),
                        'funding_coverage': rec.get('funding_coverage'),
                    },
                )
                ep_state['last_shock_ms'] = enq_now
                ep_state['last_shock_bucket'] = shock_bucket
                ep_state['last_max_bench_bps'] = round(float(abs(max_bench_bps)), 3)
        elif tier2_reason == 'incomplete_benchmark_coverage' and not is_closed:
            import hashlib
            open_pos_unres = sorted(s for s in open_pos_syms if s in rec['unresolved_intervals'])
            prev_open_unres = set(ep_state.get('open_pos_unresolved') or ())
            new_open_risk = bool(set(open_pos_unres) - prev_open_unres)
            v4_degraded = bool(ep_state.get('last_v4_ok', True) and not v4_ok)
            should_escalate_cov = (not ep_state.get('uncertainty_escalated')) or new_open_risk or v4_degraded
            if should_escalate_cov:
                fp_raw = json.dumps(
                    {'ep': episode_id, 'v4_ok': bool(v4_ok), 'open_pos_unresolved': open_pos_unres},
                    sort_keys=True, separators=(',', ':'),
                ).encode('utf-8')
                cov_fp = hashlib.sha256(fp_raw).hexdigest()[:12]
                btc_m = bench_moves.get('BTCUSDT')
                eth_m = bench_moves.get('ETHUSDT')
                btc_disp = f'{btc_m:+.1f} bps' if btc_m is not None else 'unavailable (incomplete_coverage)'
                eth_disp = f'{eth_m:+.1f} bps' if eth_m is not None else 'unavailable (incomplete_coverage)'
                tier2_action = self.enqueue_tier2_for_host(
                    shock_summary=f'Offline gap benchmark check (incomplete_coverage): BTC {btc_disp}, ETH {eth_disp}',
                    btc_move_bps=btc_m,
                    eth_move_bps=eth_m,
                    now_ms=enq_now,
                    event_kind='coverage_uncertainty',
                    bump_regime_revision=False,
                    dedup_bundle_id=f'gap-cov:{episode_id}:{cov_fp}',
                    extra_packet={
                        'recovery_episode_id': episode_id,
                        'benchmark_coverage': bench_coverage,
                        'evidence_uncertainty': rec.get('evidence_uncertainty'),
                        'funding_coverage': rec.get('funding_coverage'),
                    },
                )
                ep_state['uncertainty_escalated'] = True
                ep_state['uncertainty_escalated_sig'] = cov_fp
                ep_state['open_pos_unresolved'] = open_pos_unres
                ep_state['last_v4_ok'] = bool(v4_ok)
        elif not is_closed:
            ep_state['last_v4_ok'] = bool(v4_ok)

        # Origin-deduped Tier 3 wakes for surviving plans whose effective schedule is due or history stayed incomplete
        woken_set = set(ep_state.get('tier3_woken_plan_ids') or ())
        tier3_dispatched: List[str] = []
        open_pos_unres_now = {s for s in open_pos_syms if s in rec['unresolved_intervals']}
        disc_by_pid: Dict[str, List[Dict[str, Any]]] = {}
        for md in (rec.get('missed_discretionary_decisions') or ()):
            if isinstance(md, dict) and md.get('plan_id'):
                disc_by_pid.setdefault(str(md['plan_id']), []).append(md)
        for pid in rec.get('tier3_wake_plan_ids') or ():
            if is_same_open_ep and pid in woken_set and not made_progress:
                prec_w = self.runtime.store.get_plan(pid)
                if prec_w is None or prec_w['symbol'] not in open_pos_unres_now:
                    continue
                if prec_w['symbol'] in set((ep_prev or {}).get('open_pos_unresolved') or ()):
                    continue
            mds = disc_by_pid.get(pid) or []
            sched_ep = next((m.get('episode_key') for m in mds if m.get('episode_key')), None)
            has_unres_reason = any('incomplete_offline_history' in str(m.get('reason') or '') for m in mds)
            # Use canonical schedule episode key when deadline-driven (so acknowledged continue schedules
            # and tier3_episode_state dedup cleanly), and stable `offline_unres:{episode_id}` only for
            # genuine unresolved historical coverage!
            ep_key = f'offline_unres:{episode_id}' if has_unres_reason else (str(sched_ep) if sched_ep else f'offline:{episode_id}')
            if callable(self.runtime.tier3.tier3_llm_fn):
                self._dispatch_bg(
                    f'tier3:{pid}',
                    lambda _pid=pid, _ep=ep_key, _now=(None if now_ms is None else now): self.runtime.tier3.consult(
                        _pid, reason='offline_gap_deadline_or_uncertainty', episode_key=_ep, now_ms=_now,
                    ),
                )
            else:
                self.enqueue_tier3_for_host(
                    pid, reason='offline_gap_deadline_or_uncertainty', episode_key=ep_key,
                    now_ms=(None if now_ms is None else now),
                )
            woken_set.add(pid)
            tier3_dispatched.append(pid)
        ep_state['tier3_woken_plan_ids'] = sorted(woken_set)
        self.runtime.store.set_meta('offline_recovery_episode_state', ep_state, ts_ms=enq_now)

        rec['episode'] = ep_state
        rec['budget_deferred'] = budget_deferred
        rec['made_progress'] = made_progress
        rec['gap_fetch_meta'] = gap_fetch_meta
        rec['tier2_action'] = tier2_action
        rec['tier3_dispatched_plan_ids'] = tier3_dispatched

        self.runtime.store.set_meta('last_recovery_summary', {
            'episode_id': episode_id,
            'episode_status': ep_state['status'],
            'last_seen_ms': last_seen_i, 'now_ms': now, 'target_end_ms': bar_end_ms, 'gap_ms': rec['gap_ms'],
            'recovery_watermark_ms': rec['recovery_watermark_ms'],
            'coverage_completeness': rec['coverage_completeness'],
            'unresolved_intervals': rec['unresolved_intervals'],
            'outcome': rec['outcome'], 'reason': rec['reason'],
            'outcomes_count': len(rec['outcomes']),
            'tier2_recommended': rec['tier2_sentinel_check_recommended'],
            'tier2_reason': tier2_reason,
            'tier2_escalated': tier2_action is not None,
            'budget_deferred': budget_deferred,
            'made_progress': made_progress,
            'retry_count': ep_state['retry_count'],
            'next_retry_ms': ep_state['next_retry_ms'],
            'tier3_wakes': rec['tier3_wake_plan_ids'],
            'tier3_dispatched': tier3_dispatched,
        }, ts_ms=enq_now)
        self.last_recovery_summary = rec
        return rec

    def _prune_poll_caches(self, deps: Dict[str, Any]) -> None:
        """Keep per-symbol/per-lane poll timestamp caches bounded to active dependencies (RC5 §35)."""
        if len(self._last_l2_refresh_ms) > 64:
            active_syms = set(deps.get('all_symbols') or ()) | set(deps.get('l2_symbols') or ())
            self._last_l2_refresh_ms = {k: v for k, v in self._last_l2_refresh_ms.items() if k in active_syms}
        if len(self._last_bar_poll_ms) > 64:
            active_bars = set((deps.get('bar_requirements') or {}).keys())
            self._last_bar_poll_ms = {k: v for k, v in self._last_bar_poll_ms.items() if k in active_bars}
        if len(self._cache_warmup_attempted) > 64:
            active_bars = set((deps.get('bar_requirements') or {}).keys())
            self._cache_warmup_attempted = {k: v for k, v in self._cache_warmup_attempted.items() if k in active_bars}
        if len(self._last_oih_poll_ms) > 64:
            active_oih = set((deps.get('oi_period_requirements') or {}).keys())
            self._last_oih_poll_ms = {k: v for k, v in self._last_oih_poll_ms.items() if k in active_oih}
        if len(self._acq_backoff) > 256:
            # Prune expired backoff entries with zero consecutive failures or > 1h idle
            self._acq_backoff = {
                k: v for k, v in self._acq_backoff.items()
                if v.get('failures', 0) > 0
            }
        if len(self._last_rest_fallback_ms) > 128:
            active_syms = set(deps.get('all_symbols') or ())
            self._last_rest_fallback_ms = {k: v for k, v in self._last_rest_fallback_ms.items() if k in active_syms}

    def _acq_can_attempt(self, key: str, now_ms: int) -> bool:
        st = self._acq_backoff.get(key)
        if not st:
            return True
        return int(now_ms) >= int(st.get('next_retry_ms') or 0)

    def _acq_record_attempt(
        self,
        key: str,
        now_ms: int,
        *,
        ok: bool,
        base_backoff_ms: int = 10_000,
        max_backoff_ms: int = 300_000,
    ) -> Dict[str, int]:
        """Distinguish last attempt vs last successful observation with bounded exponential backoff (RC6-V03)."""
        cur = self._acq_backoff.get(key) or {'last_attempt_ms': 0, 'last_success_ms': 0, 'failures': 0, 'next_retry_ms': 0}
        cur['last_attempt_ms'] = int(now_ms)
        if ok:
            cur['last_success_ms'] = int(now_ms)
            cur['failures'] = 0
            cur['next_retry_ms'] = 0
        else:
            fails = int(cur.get('failures') or 0) + 1
            cur['failures'] = fails
            delay = min(int(max_backoff_ms), int(base_backoff_ms) * (2 ** min(fails - 1, 6)))
            cur['next_retry_ms'] = int(now_ms) + delay
        self._acq_backoff[key] = cur
        return cur

    def _application_normal_headroom(self):
        if self._application_checkpoint != 'below_soft_checkpoint' or self._application_known_bytes is None:
            return 0, self._application_sample_ms
        return max(0, 120_000_000 - self._application_known_bytes), self._application_sample_ms

    def _application_budget_admission(self, path, priority, *, now_ms=None):
        """Apply the latest common measured checkpoint while preserving protective REST capacity."""
        fresh = now_ms is None or (self._application_sample_ms is not None
                                  and 0 <= now_ms - self._application_sample_ms < 30_000)
        if self._application_checkpoint == 'below_soft_checkpoint' and fresh:
            return
        protective = priority in ('critical', 'emergency') and path in (
            '/fapi/v1/ticker/bookTicker', '/fapi/v1/premiumIndex', '/fapi/v1/depth',
            '/fapi/v1/klines',  # Priority is assigned to carried exposure for gap recovery.
        )
        if not protective:
            raise RuntimeError(f'application_budget_restricted:{self._application_checkpoint}')

    def _refresh_application_checkpoint(self, now):
        hub = self.runtime.hub
        ledger = hub.bandwidth_ledger
        if self._application_sample_ms is not None and 0 <= now - self._application_sample_ms < 30_000:
            return
        self._application_sample_ms = now
        previous = self._application_checkpoint
        state, known_bytes = 'unknown', None
        if ledger is not None:
            try:
                hub.flush_bandwidth(ts_ms=now)
                collector_summary = None
                if hub.collector_v4_path is not None and hub.collector_v4_path.is_file():
                    from collector_v4 import CollectorV4Reader
                    collector_summary = CollectorV4Reader(hub.collector_v4_path).bandwidth_summary(now_ms=now)
                paths = (ledger.path, Path(ledger.path).parent.parent / 'state' / 'bandwidth_ledger.sqlite3')
                observed = se.unified_resource_summary(ledger_paths=paths, v4_summary=collector_summary, now_ms=now)
                state = observed['application_checkpoint_state']
                known_bytes = observed['measured_payload_bytes']
            except (OSError, sqlite3.Error, ValueError, RuntimeError):
                pass
        restricted = ('soft_exceeded', 'hard_exceeded')
        if state == 'unknown' and previous in restricted:
            return
        if previous == 'hard_exceeded' and state == 'soft_exceeded' and observed['application_coverage_issues']:
            return
        self._application_checkpoint = state
        if known_bytes is not None and (state != 'unknown' or self._application_known_bytes is None):
            self._application_known_bytes = known_bytes
        if state in restricted and state != previous:
            self.runtime.store.set_meta('application_restrictive_checkpoint', {'state': state, 'known_bytes': known_bytes})
        if state == 'below_soft_checkpoint' and previous in restricted:
            self.runtime.store.set_meta('application_restrictive_checkpoint', None)

    def _poll_with_priority(self, fn, symbols: List[str], *, open_pos_syms: set, **kwargs) -> Dict[str, Any]:
        """Execute a native hub poll separating open-position critical protection from normal polling (RC6-V02).

        Normal symbols run at `priority='normal'` (cannot consume critical reserve).
        Open-position symbols run at `priority='critical'`, with bounded `priority='emergency'` fallback
        when the critical pool is exhausted (still obeying exchange rate limits & emergency backoff).
        """
        crit = [s for s in symbols if s in open_pos_syms]
        norm = [s for s in symbols if s not in open_pos_syms]
        updated: List[str] = []
        errors: List[Dict[str, str]] = []
        emergency_used: List[str] = []
        funding_updated: set = set()
        premium_attempted: set = set()
        premium_updated: set = set()

        def poll(batch, priority):
            result = fn(batch, priority=priority, **kwargs)
            funding_updated.update(result.get('funding_updated', ()))
            premium_attempted.update(result.get('premium_attempted', ()))
            premium_updated.update(result.get('premium_updated', ()))
            return result
        if crit:
            r_c = poll(crit, 'critical')
            upd_c = list(r_c.get('updated') or ())
            updated.extend(upd_c)
            err_c = list(r_c.get('errors') or ())
            # Bounded emergency protective fallback ONLY for open-position symbols blocked by budget exhaustion!
            missing_budget = [
                e['symbol'] for e in err_c
                if e.get('symbol') in crit and 'budget' in str(e.get('error') or '').lower()
            ]
            if missing_budget:
                r_em = poll(missing_budget, 'emergency')
                upd_em = list(r_em.get('updated') or ())
                updated.extend(upd_em)
                emergency_used.extend(upd_em)
                # Keep only still-failing errors
                rem_errs = [e for e in err_c if e.get('symbol') not in upd_em]
                rem_errs.extend(r_em.get('errors') or ())
                errors.extend(rem_errs)
            else:
                errors.extend(err_c)
        if norm:
            r_n = poll(norm, 'normal')
            updated.extend(r_n.get('updated') or ())
            errors.extend(r_n.get('errors') or ())
        return {'ok': bool(updated or funding_updated or premium_updated) or not symbols, 'updated': updated,
                'errors': errors, 'emergency_used': emergency_used, 'funding_updated': sorted(funding_updated),
                'premium_attempted': sorted(premium_attempted), 'premium_updated': sorted(premium_updated)}

    def run_once(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Execute one complete non-blocking operational cycle with fresh evaluation timestamps (RC5 D-11/§37)."""
        self.ticks_attempted += 1
        fixed_now = int(now_ms) if now_ms is not None else None
        now_start = store_mod._now_ms() if fixed_now is None else fixed_now
        prev_batch_flag = self._in_tick_batch
        self._in_tick_batch = True
        try:
            sample_cycle = self._task_spans_path is not None and time.monotonic() >= self._next_cycle_span_mono
            if sample_cycle:
                self._next_cycle_span_mono = time.monotonic() + self.health_log_interval_s
            with self._task_span('worker_cycle_sample', stage='worker_tick', sampled=sample_cycle) as span:
                result = self._run_once_body(fixed_now=fixed_now, now_start=now_start)
                span['sample_interval_s'] = self.health_log_interval_s
                return result
        finally:
            self._in_tick_batch = prev_batch_flag

    def _run_once_body(self, *, fixed_now: Optional[int], now_start: int) -> Dict[str, Any]:
        now = now_start
        # 0. Automatic offline-gap recovery ONLY on genuine discontinuity:
        #    (a) startup with real downtime/unresolved intervals, (b) wall-clock jump >= threshold,
        #    (c) real WS transport outage (>= 60s without continuous live coverage), or (d) unresolved retry.
        #    A routine short WS channel reconnect while healthy ticks stayed continuous NEVER creates an artificial outage!
        recovery_res = None
        ws_reconnected = (self._ws_client is not None and self._ws_client.reconnect_count > self._last_ws_reconnect_seen)
        ws_real_outage = False
        if ws_reconnected and self._ws_client is not None:
            self._last_ws_reconnect_seen = self._ws_client.reconnect_count
            pop_fn = getattr(self._ws_client, 'pop_unprocessed_outages', None)
            outages = pop_fn() if callable(pop_fn) else []
            for out_ev in outages:
                if int(out_ev.get('outage_duration_ms') or 0) >= 60_000:
                    # Check if any affected symbol actually missed live ticks during the outage
                    for s_aff in (out_ev.get('affected_symbols') or ()):
                        tk_s = self.runtime.hub.latest_tick(s_aff)
                        if tk_s is None or (now - int(tk_s.get('available_ms') or 0)) >= 60_000:
                            ws_real_outage = True
                            break
        clock_gap = (self._last_tick_now_ms is not None and (now - self._last_tick_now_ms) >= self.offline_gap_threshold_ms)
        has_unresolved = bool(self.runtime.store.get_meta('unresolved_recovery_intervals'))
        ep_cur = self._recovery_episode_state()
        ep_open = bool(ep_cur and ep_cur.get('status') == 'open')
        ep_due = (not ep_open) or (ep_cur.get('next_retry_ms') is None) or (now >= int(ep_cur['next_retry_ms']))
        retry_unresolved = has_unresolved and ep_due and (now - self._last_recovery_retry_ms) >= 30_000
        want_recovery = (
            (not self._startup_recovery_checked and ep_due)
            or (ws_real_outage and ep_due)
            or (clock_gap and ep_due)
            or retry_unresolved
        )
        if not self._startup_recovery_checked:
            self._startup_recovery_checked = True
        if want_recovery:
            self._last_recovery_retry_ms = now
            recovery_res = self.recover_if_gap(now_ms=fixed_now, respect_backoff=True)
            if recovery_res is not None and self.logger is not None:
                is_material_log = bool(
                    recovery_res.get('made_progress')
                    or recovery_res.get('tier2_action') is not None
                    or (recovery_res.get('episode') or {}).get('status') == 'closed'
                    or (recovery_res.get('episode') or {}).get('retry_count') == 1
                )
                log_fn = self.logger.warning if is_material_log else self.logger.info
                log_fn(
                    'offline_recovery',
                    episode_id=(recovery_res.get('episode') or {}).get('episode_id'),
                    episode_status=(recovery_res.get('episode') or {}).get('status'),
                    outcome=recovery_res.get('outcome'),
                    reason=recovery_res.get('reason'),
                    gap_ms=recovery_res.get('gap_ms'),
                    coverage_completeness=recovery_res.get('coverage_completeness'),
                    retry_count=(recovery_res.get('episode') or {}).get('retry_count'),
                    next_retry_ms=(recovery_res.get('episode') or {}).get('next_retry_ms'),
                    budget_deferred=recovery_res.get('budget_deferred'),
                    made_progress=recovery_res.get('made_progress'),
                    tier2_reason=recovery_res.get('tier2_reason'),
                    tier2_escalated=recovery_res.get('tier2_action') is not None,
                    ws_reconnected=ws_reconnected,
                )
        # WP5: Refresh wall clock AFTER potentially slow offline recovery so REST acquisition
        # never stamps a 7-11s stale `now_start` as `available_ms` (causing negative delivery_latency_ms)!
        if fixed_now is None:
            now = store_mod._now_ms()
        self._last_tick_now_ms = now
        poll_now_arg = None if fixed_now is None else now

        # Strategy-driven dependency discovery (cross-symbol, multi-TF, OI, mark/index, L2, V4 lanes)
        try:
            deps = self.runtime.hub.discover_strategy_dependencies(self.runtime.store, now_ms=now)
        except TypeError:
            deps = self.runtime.hub.discover_strategy_dependencies(self.runtime.store)
        syms = deps['all_symbols']
        self._prune_poll_caches(deps)

        # 1. Targeted live acquisition (native REST fallback + strategy-driven multi-TF warmup/refresh + OI + L2)
        acq_info: Dict[str, Any] = {
            'polled_symbols': [], 'premium_index_polled': [], 'klines_polled': [], 'bars_warmed': [],
            'cache_warmup': {'attempted': 0, 'ingested': 0, 'symbols': []},
            'oi_polled': [], 'oi_hist_polled': [], 'l2_refreshed': [], 'v4_refreshed': [],
            'backoff_skipped': [], 'emergency_protective_used': [], 'budget_state': None,
        }
        import c05_schema as _ws1
        # RC5-F04: Bounded read-only compatible market-cache warmup before any native REST bar fetch
        if self.runtime.hub.market_cache_path is not None and deps.get('bar_requirements'):
            for (bsym, blane), need_depth in sorted(deps['bar_requirements'].items()):
                if blane != '1m':
                    self.runtime.hub.aggregate_bars_from_1m(bsym, blane)
                closed_bars = self.runtime.hub.bar_history(bsym, blane, closed_only=True)
                if len(closed_bars) < need_depth:
                    last_cache_ms = self._cache_warmup_attempted.get((bsym, blane))
                    if last_cache_ms is None or (now - last_cache_ms) >= 30_000:
                        self._cache_warmup_attempted[(bsym, blane)] = now
                        acq_info['cache_warmup']['attempted'] += 1
                        before_cnt = len(closed_bars)
                        cw_res = self.runtime.hub.read_compatible_history(
                            bsym, blane, max_end_ms=now, limit=need_depth,
                        )
                        if blane != '1m':
                            self.runtime.hub.aggregate_bars_from_1m(bsym, blane)
                        after_cnt = len(self.runtime.hub.bar_history(bsym, blane, closed_only=True))
                        ing = max(0, after_cnt - before_cnt)
                        acq_info['cache_warmup']['ingested'] += ing
                        acq_info['cache_warmup']['symbols'].append(f'{bsym}:{blane}:{cw_res.get("status")}:{ing}')

        if self.enable_public_network and self.runtime.hub.native_client is not None:
            self._refresh_application_checkpoint(now)
            acq_info['application_checkpoint_state'] = self._application_checkpoint
            open_positions = self.runtime.store.list_positions(status='OPEN')
            open_pos_syms = {p['symbol'] for p in open_positions}
            working_order_syms = {
                p['symbol'] for p in self.runtime.store.list_plans(states=('SIM_ORDER_SUBMITTED',))
            }
            book_ticker_set = set(deps.get('book_ticker_symbols') or ())
            mon_only_set = set(deps.get('monitor_only_symbols') or ())
            mark_idx_set = set(deps['mark_index_symbols'])
            raw_bs = self.runtime.hub.native_budget_status()
            b_stat_pre = raw_bs if isinstance(raw_bs, dict) else {}
            norm_rem_pre = b_stat_pre.get('normal_remaining_in_window')
            normal_budget_low = bool(
                b_stat_pre.get('normal_exhausted') is True
                or b_stat_pre.get('stopped') is True
                or (getattr(self.runtime.hub, 'application_budget_gate', None) is not None
                    and self._application_checkpoint != 'below_soft_checkpoint')
                or (type(norm_rem_pre) is int and norm_rem_pre <= 45)
            )
            # WP03: Strictly prioritize open-position protection & working orders; use endpoint-minimal
            # /fapi/v1/premiumIndex for non-BBO symbols; enforce per-symbol minimum REST fallback pacing
            # even after successful fallback calls so silent WS streams never trigger a REST storm!
            ws_h_cur = self._ws_client.ws_health(now_ms=now) if self._ws_client is not None else None
            ws_sock_up = bool(ws_h_cur and ws_h_cur.get('socket_connected'))
            need_rest_bbo: List[str] = []
            need_rest_mark: List[str] = []
            # Priority ordering: open positions -> working orders -> imminent BBO -> benchmarks/far ARMED -> MONITOR_ONLY
            def _sym_prio_rank(sym_x: str) -> Tuple[int, str]:
                if sym_x in open_pos_syms:
                    return (0, sym_x)
                if sym_x in working_order_syms:
                    return (1, sym_x)
                if sym_x in book_ticker_set:
                    return (2, sym_x)
                if sym_x in ('BTCUSDT', 'ETHUSDT'):
                    return (3, sym_x)
                if sym_x not in mon_only_set:
                    return (4, sym_x)
                return (5, sym_x)

            for s in sorted(syms, key=_sym_prio_rank):
                tk = self.runtime.hub.latest_tick(s)
                is_open_s = s in open_pos_syms
                is_work_s = s in working_order_syms
                needs_bbo_s = is_open_s or is_work_s or (s in book_ticker_set)
                is_mon_s = (s in mon_only_set) and not needs_bbo_s
                if is_open_s:
                    base_stale = 15_000 if ws_sock_up else 10_000
                    sym_stale_ms = max(base_stale, int(self.current_tick_interval_s() * 2500))
                    min_fb_gap_ms = 15_000 if ws_sock_up else 10_000
                elif is_work_s:
                    sym_stale_ms = 15_000 if ws_sock_up else 10_000
                    min_fb_gap_ms = 20_000
                elif needs_bbo_s:
                    sym_stale_ms = 20_000 if ws_sock_up else 15_000
                    min_fb_gap_ms = 60_000 if normal_budget_low else 30_000
                elif is_mon_s:
                    if normal_budget_low:
                        acq_info['backoff_skipped'].append(f'budget_shed_monitor:{s}')
                        continue
                    sym_stale_ms = 60_000
                    min_fb_gap_ms = 120_000
                else:
                    if normal_budget_low and s not in ('BTCUSDT', 'ETHUSDT'):
                        acq_info['backoff_skipped'].append(f'budget_shed_far:{s}')
                        continue
                    sym_stale_ms = 30_000 if ws_sock_up else 20_000
                    min_fb_gap_ms = 180_000 if normal_budget_low else 60_000
                # Check both local availability age and exchange observation market age (delayed old data is not fresh!)
                tk_stale = True
                if tk is not None:
                    av_age = now - int(tk.get('available_ms') or 0)
                    obs_age = now - int(tk.get('observation_end_ms') or tk.get('available_ms') or 0)
                    if is_open_s and tk.get('bbo_genuine') and tk.get('bbo_observation_ms') is not None:
                        bbo_age_c = now - int(tk['bbo_observation_ms'])
                        bbo_av_age = now - int(tk.get('bbo_available_ms') or 0)
                        tk_stale = not (0 <= bbo_age_c <= sym_stale_ms and 0 <= bbo_av_age <= sym_stale_ms)
                    else:
                        tk_stale = (av_age > sym_stale_ms) or (obs_age > max(sym_stale_ms, 30_000))
                if not tk_stale:
                    continue
                last_fb_s = self._last_rest_fallback_ms.get(s, 0)
                if last_fb_s > 0 and (now - last_fb_s) < min_fb_gap_ms:
                    acq_info['backoff_skipped'].append(f'rest_pace:{s}')
                    continue
                acq_key = f'rest_tick:{s}' if needs_bbo_s else f'rest_mark:{s}'
                if not self._acq_can_attempt(acq_key, now):
                    acq_info['backoff_skipped'].append(acq_key)
                    continue
                if needs_bbo_s:
                    need_rest_bbo.append(s)
                else:
                    need_rest_mark.append(s)

            fund_due = (now - self._last_funding_refresh_ms) >= int(self.funding_refresh_interval_s * 1000)
            include_fund = fund_due and self._acq_can_attempt('funding_refresh', now)
            if fund_due and not include_fund:
                acq_info['backoff_skipped'].append('funding_refresh')
            funding_attempted_this_tick = False
            funding_succeeded_this_tick = False
            premium_attempted = set()
            if need_rest_bbo:
                if include_fund:
                    funding_attempted_this_tick = True
                    self._last_funding_attempt_ms = now
                for s in need_rest_bbo:
                    self._last_rest_fallback_ms[s] = now
                poll = self._poll_with_priority(
                    self.runtime.hub.poll_native_ticks,
                    need_rest_bbo,
                    open_pos_syms=open_pos_syms,
                    include_funding=include_fund,
                    mark_index_symbols=(mark_idx_set & set(need_rest_bbo)),
                    now_ms=poll_now_arg,
                )
                upd_ticks = set(poll.get('updated') or ())
                acq_info['polled_symbols'] = sorted(upd_ticks)
                premium_attempted.update(poll.get('premium_attempted') or ())
                acq_info['premium_index_polled'] = sorted(set(poll.get('premium_updated') or ()))
                if poll.get('emergency_used'):
                    acq_info['emergency_protective_used'].extend(f'tick:{s}' for s in poll['emergency_used'])
                for s in need_rest_bbo:
                    self._acq_record_attempt(f'rest_tick:{s}', now, ok=(s in upd_ticks), base_backoff_ms=5_000, max_backoff_ms=120_000)
                if include_fund and poll.get('funding_updated'):
                    funding_succeeded_this_tick = True
                    self._last_funding_refresh_ms = now
            # Non-BBO symbols fall back via lightweight 1-call /fapi/v1/premiumIndex (weight=1, half the REST cost!)
            if need_rest_mark:
                for s in need_rest_mark:
                    self._last_rest_fallback_ms[s] = now
                inc_f_mark = include_fund and not funding_succeeded_this_tick
                if inc_f_mark:
                    funding_attempted_this_tick = True
                    self._last_funding_attempt_ms = now
                pm_fb = self._poll_with_priority(
                    self.runtime.hub.poll_native_premium_index,
                    need_rest_mark,
                    open_pos_syms=open_pos_syms,
                    include_funding=inc_f_mark,
                    now_ms=poll_now_arg,
                )
                premium_attempted.update(need_rest_mark)
                upd_mark_fb = set(pm_fb.get('updated') or ())
                acq_info['polled_symbols'] = sorted(set(acq_info['polled_symbols']) | upd_mark_fb)
                acq_info['premium_index_polled'] = sorted(set(acq_info['premium_index_polled']) | upd_mark_fb)
                for s in need_rest_mark:
                    self._acq_record_attempt(f'rest_mark:{s}', now, ok=(s in upd_mark_fb), base_backoff_ms=15_000, max_backoff_ms=300_000)
                if inc_f_mark and pm_fb.get('funding_updated'):
                    funding_succeeded_this_tick = True
                    self._last_funding_refresh_ms = now
            # Independent /fapi/v1/premiumIndex refresh ONLY for symbols with stale/missing index/mark
            # on its own 45s timer with per-symbol failure backoff (RC6-V03)!
            pm_due = (now - self._last_premium_index_ms) >= int(self.premium_index_refresh_interval_s * 1000)
            if (mark_idx_set or (include_fund and not funding_succeeded_this_tick)) and (pm_due or (include_fund and not funding_succeeded_this_tick)):
                need_pm = []
                already_polled = premium_attempted
                for s in sorted(mark_idx_set | ({'BTCUSDT', 'ETHUSDT'} if (include_fund and not funding_succeeded_this_tick) else set())):
                    if s in already_polled:
                        continue
                    if normal_budget_low and s not in open_pos_syms and s not in working_order_syms:
                        acq_info['backoff_skipped'].append(f'budget_shed_pm:{s}')
                        continue
                    tk = self.runtime.hub.latest_tick(s)
                    fresh_limit = int(self.premium_index_refresh_interval_s * 1000)
                    funding_requested = include_fund and not funding_succeeded_this_tick
                    stale_premium = tk is None or any(
                        not 0 <= now - int(tk.get(f'{field}_{clock}_ms') or 0) < fresh_limit
                        for field in ('mark', 'index') for clock in ('observation', 'available')
                    )
                    if funding_requested or stale_premium:
                        if self._acq_can_attempt(f'premium_index:{s}', now):
                            need_pm.append(s)
                        else:
                            acq_info['backoff_skipped'].append(f'premium_index:{s}')
                if need_pm:
                    self._last_premium_index_attempt_ms = now
                    inc_f_pm = include_fund and not funding_succeeded_this_tick
                    if inc_f_pm:
                        funding_attempted_this_tick = True
                        self._last_funding_attempt_ms = now
                    pm_res = self._poll_with_priority(
                        self.runtime.hub.poll_native_premium_index,
                        need_pm,
                        open_pos_syms=open_pos_syms,
                        include_funding=inc_f_pm,
                        now_ms=poll_now_arg,
                    )
                    upd_pm = set(pm_res.get('updated') or ())
                    acq_info['premium_index_polled'] = sorted(set(acq_info['premium_index_polled']) | upd_pm)
                    if pm_res.get('emergency_used'):
                        acq_info['emergency_protective_used'].extend(f'pm:{s}' for s in pm_res['emergency_used'])
                    for s in need_pm:
                        self._acq_record_attempt(f'premium_index:{s}', now, ok=(s in upd_pm), base_backoff_ms=15_000, max_backoff_ms=300_000)
                    if upd_pm:
                        self._last_premium_index_ms = now
                    if inc_f_pm and pm_res.get('funding_updated'):
                        funding_succeeded_this_tick = True
                        self._last_funding_refresh_ms = now
            if funding_attempted_this_tick:
                self._acq_record_attempt('funding_refresh', now, ok=funding_succeeded_this_tick, base_backoff_ms=30_000, max_backoff_ms=600_000)

            # Strategy-driven multi-timeframe bar warmup & incremental refresh (1m, 5m, 15m, 1h, 4h, 1d)
            active_working_syms = {
                p['symbol'] for p in self.runtime.store.list_plans(states=('SIM_ORDER_SUBMITTED',))
            }
            for (bsym, blane), need_depth in sorted(deps['bar_requirements'].items()):
                lane_ms = int(_ws1.LANES.get(blane, 60_000))
                if blane != '1m':
                    self.runtime.hub.aggregate_bars_from_1m(bsym, blane)
                closed_bars = self.runtime.hub.bar_history(bsym, blane, closed_only=True)
                last_poll = self._last_bar_poll_ms.get((bsym, blane), 0)
                expected_last_closed = (now // lane_ms) * lane_ms - 1
                bk = f'klines:{bsym}:{blane}'
                if len(closed_bars) < need_depth:
                    if (now - last_poll) >= 5_000:
                        if not self._acq_can_attempt(bk, now):
                            acq_info['backoff_skipped'].append(bk)
                            continue
                        req_lim = min(500, max(need_depth + 2, 5))
                        kp = self._poll_with_priority(
                            self.runtime.hub.poll_native_klines, [bsym],
                            open_pos_syms=open_pos_syms, lane=blane, limit=req_lim, now_ms=poll_now_arg,
                        )
                        ok_k = bool(kp.get('updated'))
                        self._acq_record_attempt(bk, now, ok=ok_k, base_backoff_ms=10_000, max_backoff_ms=300_000)
                        if ok_k:
                            self._last_bar_poll_ms[(bsym, blane)] = now
                            acq_info['bars_warmed'].append(f'{bsym}:{blane}:{req_lim}')
                            if blane == '1m':
                                acq_info['klines_polled'].append(bsym)
                else:
                    lb = self.runtime.hub.latest_bar(bsym, blane, closed_only=False)
                    # WP5: Mid-bar 15s 1m REST polling ONLY for active SIM_ORDER_SUBMITTED passive limits
                    # when WS @kline_1m is silent; otherwise poll ONLY after a new bar bucket actually closed!
                    stale_1m = (
                        blane == '1m'
                        and bsym in active_working_syms
                        and (lb is None or (now - int(lb['available_ms'])) > 15_000)
                        and (now - last_poll) >= 15_000
                    )
                    new_bar_closed = (
                        (not closed_bars or int(closed_bars[-1]['ct']) < expected_last_closed)
                        and (now - last_poll) >= 15_000
                    )
                    if stale_1m or new_bar_closed:
                        if not self._acq_can_attempt(bk, now):
                            acq_info['backoff_skipped'].append(bk)
                            continue
                        gap_bars = int((expected_last_closed - int(closed_bars[-1]['ct'])) // lane_ms) if closed_bars else 0
                        inc_lim = min(500, max(3, gap_bars + 2))
                        kp = self._poll_with_priority(
                            self.runtime.hub.poll_native_klines, [bsym],
                            open_pos_syms=open_pos_syms, lane=blane, limit=inc_lim, now_ms=poll_now_arg,
                        )
                        ok_k = bool(kp.get('updated'))
                        self._acq_record_attempt(bk, now, ok=ok_k, base_backoff_ms=10_000, max_backoff_ms=300_000)
                        if ok_k:
                            self._last_bar_poll_ms[(bsym, blane)] = now
                            acq_info['klines_polled'].append(f'{bsym}:{blane}')

            # Selective OI snapshot polling ONLY when strategies request snapshot.oi_quantity / snapshot.oi_usd
            if deps['oi_snapshot_symbols'] and (now - self._last_oi_poll_ms) >= 30_000:
                if self._acq_can_attempt('oi_snapshot', now):
                    oip = self._poll_with_priority(
                        self.runtime.hub.poll_native_oi, list(deps['oi_snapshot_symbols']),
                        open_pos_syms=open_pos_syms, now_ms=poll_now_arg,
                    )
                    ok_oi = bool(oip.get('updated'))
                    self._acq_record_attempt('oi_snapshot', now, ok=ok_oi, base_backoff_ms=15_000, max_backoff_ms=300_000)
                    if ok_oi:
                        self._last_oi_poll_ms = now
                        acq_info['oi_polled'] = oip['updated']
                else:
                    acq_info['backoff_skipped'].append('oi_snapshot')

            # Selective OI history polling ONLY when strategies declare math.oi_change_fraction / snapshot.oi_change_pct
            for (osym, olane), o_need in sorted(deps['oi_period_requirements'].items()):
                o_hist = self.runtime.hub.oi_period_history(osym, olane)
                last_o = self._last_oih_poll_ms.get((osym, olane), 0)
                o_lane_ms = int(_ws1.LANES.get(olane, 300_000))
                if (len(o_hist) < o_need and (now - last_o) >= 15_000) or (now - last_o) >= max(60_000, o_lane_ms // 2):
                    ohk = f'oi_hist:{osym}:{olane}'
                    if not self._acq_can_attempt(ohk, now):
                        acq_info['backoff_skipped'].append(ohk)
                        continue
                    o_lim = min(500, max(o_need + 2, 10)) if len(o_hist) < o_need else 5
                    prio_o = 'critical' if osym in open_pos_syms else 'normal'
                    ohp = self.runtime.hub.poll_native_oi_hist(osym, olane, limit=o_lim, now_ms=poll_now_arg, priority=prio_o)
                    ok_oh = bool(ohp.get('ok'))
                    self._acq_record_attempt(ohk, now, ok=ok_oh, base_backoff_ms=15_000, max_backoff_ms=300_000)
                    if ok_oh:
                        self._last_oih_poll_ms[(osym, olane)] = now
                        acq_info['oi_hist_polled'].append(f'{osym}:{olane}')

            # WP2 2.04 + WP4.2: Speculative background L2 NEVER uses `critical` or `emergency` priority!
            # Reserve `critical` strictly for on-demand exit L2 (`Tier1Worker._get_exit_l2`).
            # Tighten proximity band to <= 40 bps (>= 30s interval) and >= 300s when distant.
            explicit_l2_syms = set(deps['l2_symbols'])
            crit_syms = set(deps.get('l2_marketable_symbols') or ()) | explicit_l2_syms
            l2_req_limits = deps.get('l2_depth_limits') or {}
            l2_req_notionals = deps.get('l2_required_notionals') or {}
            open_pos_near_exit: set = set()
            open_pos_stop_triggered: set = set()
            for opos in open_positions:
                osym_p = opos['symbol']
                otk = self.runtime.hub.latest_tick(osym_p)
                if not otk or not otk.get('last'):
                    continue
                opx = float(otk['last'])
                oprec = self.runtime.store.get_plan(opos['plan_id'])
                sat_o = ((oprec or {}).get('plan') or {}).get('stops_and_targets') or {}
                levels_check = []
                if opos.get('stop_level') is not None:
                    slv = float(opos['stop_level'])
                    levels_check.append(slv)
                    if (opos['direction'] == 'long' and opx <= slv) or (opos['direction'] == 'short' and opx >= slv):
                        open_pos_stop_triggered.add(osym_p)
                for tl in (sat_o.get('target_levels') or ()):
                    try:
                        levels_check.append(float(tl))
                    except (TypeError, ValueError):
                        pass
                if any(lv > 0 and abs(opx - lv) / lv * 10_000.0 <= 40.0 for lv in levels_check):
                    open_pos_near_exit.add(osym_p)

            depth_plans = deps.get('l2_plans') or {}
            due_depth, depth_dispositions = self._depth_poll_schedule(
                crit_syms, depth_plans, open_symbols=open_pos_syms | working_order_syms, now=now,
            )
            speculative_used = False
            for depth_tier, _, s in due_depth:
                if depth_tier == 2 and (speculative_used or normal_budget_low):
                    depth_dispositions[s] = 'normal_budget_preserved' if normal_budget_low else 'speculative_fair_queue'
                    continue
                if s in open_pos_stop_triggered and s not in explicit_l2_syms:
                    # Stop is already crossed: let Tier 1 fetch on-demand critical L2 for the exit directly!
                    continue
                is_explicit = s in explicit_l2_syms
                is_open_sym = s in open_pos_syms
                if is_open_sym and not is_explicit and s not in open_pos_near_exit:
                    eff_l2_interval_s = max(self.l2_refresh_interval_s, 300.0)
                elif is_open_sym and not is_explicit:
                    eff_l2_interval_s = max(self.l2_refresh_interval_s, 30.0)
                else:
                    eff_l2_interval_s = self.l2_refresh_interval_s
                prio_l2 = 'normal'
                if (now - self._last_l2_refresh_ms.get(s, 0)) >= int(eff_l2_interval_s * 1000):
                    l2k = f'l2:{s}'
                    if not self._acq_can_attempt(l2k, now):
                        acq_info['backoff_skipped'].append(l2k)
                        depth_dispositions[s] = 'bounded_retry_backoff'
                        continue
                    self._last_l2_attempt_ms[s] = now
                    speculative_used |= depth_tier == 2
                    req_lim = int(l2_req_limits.get(s) or 50)
                    book = self.runtime.hub.fetch_native_l2(s, limit=req_lim, now_ms=poll_now_arg, priority=prio_l2)
                    # RC6-V08: Bounded selective deeper escalation (50 -> 100 -> 500) ONLY for a symbol whose
                    # declared strategy notional is uncovered at the initial depth (never blanket high-depth polling!).
                    if book is not None and s in l2_req_notionals and req_lim < 500:
                        try:
                            import c04_economics as _econ
                            req_not = float(l2_req_notionals[s])
                            sl_chk = _econ.compute_native_l2_slippage(book, s, notionals_usd=(req_not,), operating_size_usd=req_not)
                            t0 = (sl_chk.get('tiers') or [{}])[0]
                            covered = bool((t0.get('buy') or {}).get('fullyCoveredByObservedDepth') and (t0.get('sell') or {}).get('fullyCoveredByObservedDepth'))
                            if not covered:
                                next_lim = 100 if req_lim < 100 else 500
                                deeper = self.runtime.hub.fetch_native_l2(s, limit=next_lim, now_ms=poll_now_arg, priority=prio_l2)
                                if deeper is not None:
                                    book = deeper
                        except Exception:
                            pass
                    ok_l2 = book is not None
                    depth_dispositions[s] = 'received' if ok_l2 else 'unavailable_or_denied'
                    self._acq_record_attempt(l2k, now, ok=ok_l2, base_backoff_ms=15_000, max_backoff_ms=300_000)
                    if ok_l2:
                        self._last_l2_refresh_ms[s] = now
                        acq_info['l2_refreshed'].append(s)

            acq_info['depth_dispositions'] = depth_dispositions

            # RC6-V02 + WP6: Log acquisition_budget_degraded on state transitions and periodic summary
            # (NEVER repeating unchanged warnings every 1.5s tick!).
            b_stat = self.runtime.hub.native_budget_status()
            if b_stat is not None:
                acq_info['budget_state'] = b_stat
                if b_stat.get('degraded'):
                    self._budget_degraded_ticks += 1
                    d_reason = str(b_stat.get('degraded_reason') or 'degraded')
                    reason_changed = (d_reason != self._last_budget_degraded_reason)
                    periodic_due = (now - self._last_budget_degraded_log_ms) >= int(self.health_log_interval_s * 1000)
                    if self.logger is not None and (reason_changed or periodic_due):
                        self._last_budget_degraded_reason = d_reason
                        self._last_budget_degraded_log_ms = now
                        self.logger.warning(
                            'acquisition_budget_degraded',
                            reason=d_reason,
                            transition=reason_changed,
                            degraded_ticks_total=self._budget_degraded_ticks,
                            normal_remaining_in_window=b_stat.get('normal_remaining_in_window'),
                            normal_remaining_24h=b_stat.get('normal_remaining_24h'),
                            critical_remaining_in_window=b_stat.get('critical_remaining_in_window'),
                            critical_remaining_24h=b_stat.get('critical_remaining_24h'),
                            emergency_remaining_in_window=b_stat.get('emergency_remaining_in_window'),
                            emergency_remaining_24h=b_stat.get('emergency_remaining_24h'),
                            stopped=b_stat.get('stopped'),
                        )
                elif self._last_budget_degraded_reason is not None:
                    if self.logger is not None:
                        self.logger.info(
                            'acquisition_budget_recovered',
                            previous_reason=self._last_budget_degraded_reason,
                            normal_remaining_in_window=b_stat.get('normal_remaining_in_window'),
                            critical_remaining_in_window=b_stat.get('critical_remaining_in_window'),
                        )
                    self._last_budget_degraded_reason = None

        # 2. Scheduled short-lived Collector V4 WAL refresh across required lanes (0 MB network)
        if self.runtime.hub.collector_v4_path is not None and (now - self._last_v4_refresh_ms) >= int(self.v4_refresh_interval_s * 1000):
            for s in syms:
                win_reqs = list((deps.get('v4_window_requirements') or {}).get(s) or ())
                if win_reqs:
                    # Ensure baseline profile/flow visibility when not explicitly requested, without
                    # ever collapsing a requested 5m flow window into a 1h rolling aggregate!
                    have_lanes = {ln for ln, _w in win_reqs}
                    for d_ln in ('flow', 'profile'):
                        if d_ln not in have_lanes:
                            win_reqs.append((d_ln, 3_600_000))
                    ref = self.runtime.hub.refresh_v4_symbol(s, requests=win_reqs, now_ms=now)
                else:
                    req_v4_lanes = set(deps['v4_requirements'].get(s) or ()) | {'flow', 'profile'}
                    ref = self.runtime.hub.refresh_v4_symbol(s, lanes=sorted(req_v4_lanes), now_ms=now)
                if any(ref.get(k) for k in ('flow', 'profile', 'benchmark', 'daily')):
                    acq_info['v4_refreshed'].append(s)
            self._last_v4_refresh_ms = now

        # 3. Recover interrupted stale claims, cancel non-expiration obsolete pending requests, then expire past-deadline requests
        # (leave deadline expiration to expire_stale_host_requests so open-position protective fallbacks always execute!)
        requeued_claims = self.runtime.store.requeue_stale_claims(lease_timeout_ms=300_000, now_ms=now)
        obsolete_pending = self.runtime.store.reconcile_obsolete_pending_requests(now_ms=now, include_expired=False)
        for obs_r in obsolete_pending:
            self._lifecycle_counters['consults_obsolete'] += 1
            if self.logger is not None:
                self.logger.info(
                    'consultation_obsolete',
                    request_id=obs_r.get('request_id'),
                    plan_id=obs_r.get('plan_id'),
                    status=obs_r.get('status'),
                    stage='housekeeping',
                    reason=obs_r.get('error'),
                )
        expired_reqs = self.runtime.store.expire_stale_host_requests(now_ms=now)
        expired_fallbacks = []
        for er in expired_reqs:
            if er.get('budget_id'):
                # If a response had already been submitted before expiring, LLM usage occurred (reconcile once as billed).
                self.runtime.store.reconcile_consultation_budget(er['budget_id'], billed=(er.get('submitted_ms') is not None))
            if er['kind'] == 'tier3_consult' and er.get('plan_id'):
                ep_pkt = er.get('packet') or {}
                prec = self.runtime.store.get_plan(er['plan_id'])
                exp_px = (ep_pkt.get('live_tick') or {}).get('last')
                if prec and prec['state'] not in TERMINAL_STATES:
                    tk = self.runtime.hub.latest_tick(prec['symbol'])
                    if tk and tk.get('last') is not None:
                        exp_px = tk['last']
                    fb = self.runtime.tier3._execute_fallback(prec, price=(tk['last'] if tk else None), reason='host_request_expired', now_ms=now)
                    expired_fallbacks.append({'request_id': er['request_id'], 'plan_id': er['plan_id'], 'fallback': fb})
                # Record expiration outcome AFTER fallback using current price at expiration so unchanged
                # post-expiration ticks properly respect backoff (while genuine new moves still override).
                self.runtime.tier3.record_episode_outcome(
                    er['plan_id'],
                    episode_key=str(ep_pkt.get('episode_key') or 'expired_consult'),
                    outcome='expired',
                    price=exp_px,
                    reason=str(ep_pkt.get('wake_reason') or 'expired'),
                    now_ms=now,
                )

        # 3b. Process durably queued CLI responses promptly via this worker's warm Shared Evidence Hub
        # D-11 / A2 / §37: refresh evaluation timestamp AFTER potentially slow acquisition I/O
        now_resp = store_mod._now_ms() if fixed_now is None else fixed_now
        submitted_outcomes = self._process_submitted_responses(now_resp, live_clock=(fixed_now is None))

        # 4. Run Tier 1 deterministic step with a FRESH evaluation timestamp (ALWAYS non-blocking!)
        # Prevents stale timestamps captured before blocking I/O from inverting PLAN_ARMED vs STATE_CANCELLED.
        now_eval = store_mod._now_ms() if fixed_now is None else fixed_now
        self._last_tick_now_ms = now_eval
        t1 = self.runtime.step_tick(now_ms=now_eval, auto_consult_wakes=False)
        if (self.enable_public_network and self.runtime.hub.native_client is not None
                and (self._last_settlement_check_ms is None or now_eval - self._last_settlement_check_ms >= 60_000)):
            self._last_settlement_check_ms = now_eval
            pending = self.runtime.store.pending_funding_boundaries(now_eval)
            eligible = [symbol for symbol in pending if self._acq_can_attempt(f'settlement:{symbol}', now_eval)]
            for symbol in eligible[:4]:
                try:
                    rows = self.runtime.hub.fetch_settled_funding(symbol, pending[symbol], now_ms=fixed_now)
                    settled_now = store_mod._now_ms() if fixed_now is None else fixed_now
                    outcomes = self.runtime.reconcile_funding_settlements({symbol: rows}, now_ms=settled_now)
                    settled = [item for item in outcomes if item['status'] == 'accrued']
                    if settled:
                        acq_info.setdefault('funding_settlements', []).extend(settled)
                except Exception as exc:
                    acq_info.setdefault('funding_settlement_errors', []).append(
                        {'symbol': symbol, 'category': type(exc).__name__})
                    settled = []
                self._acq_record_attempt(f'settlement:{symbol}', now_eval, ok=bool(settled),
                                         base_backoff_ms=60_000, max_backoff_ms=600_000)
        t1_actions = t1.get('actions') or []

        # §38 / §39 / WP6: log and persist compact material decision evidence (suppressing unchanged tick spam)
        _NON_MATERIAL_WAIT_ACTIONS = frozenset(('not_reached', 'stop_limit_waiting_trigger', 'limit_waiting_bar_evidence'))
        if t1_actions:
            for act in t1_actions:
                if act.get('episode_duplicate') is True:
                    continue
                act_name = str(act.get('action') or act.get('type') or '')
                pid_a = act.get('plan_id')
                dec_kind = dec_ev_mod.classify_tier1_action(act)
                if dec_kind is not None and act.get('evidence_recorded') is not True:
                    try:
                        prec_a = self.runtime.store.get_plan(pid_a) if pid_a else None
                        sym_a = act.get('symbol') or (prec_a or {}).get('symbol')
                        tk_a = self.runtime.hub.latest_tick(sym_a) if sym_a else None
                        px_snap, tk_ts, tk_refs = dec_ev_mod.extract_tick_evidence(tk_a)
                        self.runtime.store.record_decision_evidence(
                            dec_ev_mod.build_decision_evidence(
                                dec_kind,
                                plan_id=pid_a,
                                plan_revision=(prec_a or {}).get('plan_revision'),
                                symbol=sym_a,
                                state_from=act.get('from') or act.get('from_state'),
                                state_to=act.get('to') or act.get('new_state') or act.get('state') or (prec_a or {}).get('state'),
                                reason=act.get('reason') or act.get('action') or dec_kind,
                                price=act.get('price'),
                                price_snapshot=px_snap,
                                observation_end_ms=tk_ts.get('observation_end_ms'),
                                available_ms=tk_ts.get('available_ms'),
                                evaluation_ms=now_eval,
                                transition_ms=now_eval,
                                source_refs=tk_refs,
                                extra={'worker_tick': self.ticks_executed + 1, 'action': act_name[:64]},
                            ),
                            evidence_id=f'ev:t1:{pid_a or "na"}:{(prec_a or {}).get("plan_revision") or 0}:{dec_kind}:{now_eval}',
                            ts_ms=now_eval,
                        )
                    except Exception:
                        pass
                if self.logger is not None:
                    if act_name in _NON_MATERIAL_WAIT_ACTIONS:
                        sig = (act_name, act.get('reason'))
                        if pid_a and self._last_t1_nonmaterial_log.get(str(pid_a)) == sig:
                            continue
                        if pid_a:
                            self._last_t1_nonmaterial_log[str(pid_a)] = sig
                    elif pid_a:
                        self._last_t1_nonmaterial_log.pop(str(pid_a), None)
                    self.logger.info(
                        'tier1_transition',
                        plan_id=pid_a,
                        symbol=act.get('symbol') or (self.runtime.store.get_plan(pid_a) or {}).get('symbol') if pid_a else act.get('symbol'),
                        action=act_name,
                        reason=act.get('reason') or act.get('missed_move_reason'),
                        rule=act.get('rule'),
                        price=act.get('price'),
                        threshold=act.get('threshold'),
                        state=act.get('to') or act.get('state'),
                        evaluation_ms=now_eval,
                    )

        # 5. Dispatch any Tier 3 wakes non-blockingly (background thread OR durable host_requests queue)
        # FIX01: Material developments on watch-only MONITOR_ONLY plans (without executable scenario)
        # automatically enqueue a bounded, durable targeted C04 refresh rather than spamming Tier 3.
        now_post = store_mod._now_ms() if fixed_now is None else fixed_now
        dispatched_wakes = []
        for wk in t1.get('wake_candidates') or ():
            pid = wk['plan_id']
            adaptive = self._enqueue_authored_adaptive_wake(wk, now_ms=fixed_now)
            if adaptive is not None:
                dispatched_wakes.append({'plan_id': pid, 'mode': 'authored_adaptive', **adaptive})
                continue
            if wk.get('from_state') == 'MONITOR_ONLY' and wk.get('reason') in ('monitor_only_entry_sequence_completed', 'monitor_only_promotion_review'):
                enq_ref = self.runtime.tier3.request_targeted_c04_refresh_for_plan(
                    pid,
                    reason=str(wk['reason']),
                    now_ms=now_post,
                    extra_context={'episode_key': wk.get('episode_key'), 'trigger': wk.get('reason')},
                )
                if enq_ref.get('reason') != 'executable_scenario_already_present':
                    dispatched_wakes.append({'plan_id': pid, 'mode': 'targeted_c04_refresh', **enq_ref})
                    continue
            if callable(self.runtime.tier3.tier3_llm_fn):
                ok = self._dispatch_bg(
                    f'tier3:{pid}',
                    lambda _pid=pid, _wk=wk, _now=(None if fixed_now is None else now_post): self.runtime.tier3.consult(
                        _pid, reason=_wk['reason'], episode_key=_wk['episode_key'], now_ms=_now,
                    ),
                )
                dispatched_wakes.append({'plan_id': pid, 'mode': 'bg_callback', 'dispatched': ok})
            else:
                enq = self.enqueue_tier3_for_host(
                    pid, reason=wk['reason'], episode_key=wk['episode_key'],
                    now_ms=(None if fixed_now is None else now_post),
                )
                dispatched_wakes.append({'plan_id': pid, 'mode': 'host_queue', **enq})

        # 5b. FIX01: Automatically process pending targeted C04 refreshes when a runner callback is configured
        targeted_c04_refreshes: List[Dict[str, Any]] = []
        if callable(self.targeted_c04_refresh_fn):
            targeted_c04_refreshes = self.process_targeted_c04_refreshes(
                self.targeted_c04_refresh_fn,
                now_ms=(None if fixed_now is None else now_post),
            )

        # 6. Check automatic BTC/ETH shock detection
        shock = self._check_benchmark_shock(now_post)

        # 7. Scan inbox for overlapping C04->C05 handovers (never interrupts surviving plans/positions!)
        inbox_events = self._scan_inbox(now_post)

        # 8. WP3: Reconcile durable coalesced webhook notifications ONCE for the entire tick burst!
        webhook_reconcile = self.reconcile_webhook_notifications(now_ms=now_post)
        retried_webhooks = list(webhook_reconcile.get('request_ids') or ()) if webhook_reconcile.get('dispatched') else []
        # Run after Tier 1 on an isolated local-only executor. It cannot consume
        # protective worker slots or reserve REST/consultation budget.
        discovery = self._schedule_local_discovery(now_post)

        self.ticks_executed += 1
        cur_tier = self.current_monitoring_tier()
        cur_interval_s = self.current_tick_interval_s()
        self._recent_tick_stats.append({
            'tick': self.ticks_executed,
            'ts_ms': now_eval,
            'tier': cur_tier,
            'actions': len(t1_actions),
            'wakes': len(dispatched_wakes),
        })
        if self.logger is not None:
            tier_changed = (cur_tier != self._last_logged_tier)
            heartbeat_due = (now_post - self._last_health_log_ms) >= int(self.health_log_interval_s * 1000)
            if tier_changed or heartbeat_due:
                self._last_health_log_ms = now_post
                self._last_logged_tier = cur_tier
                ws_h = self._ws_client.ws_health(now_ms=now_post) if self._ws_client else None
                try:
                    self.runtime.store.set_meta('worker_lifecycle_heartbeat', {
                        'pid': os.getpid(), 'status': 'running', 'ts_ms': now_post,
                        'ticks_attempted': self.ticks_attempted,
                        'ticks_executed': self.ticks_executed,
                        'budget_degraded_ticks': self._budget_degraded_ticks,
                        'ws_connected': bool(ws_h['healthy']) if ws_h is not None else False,
                        'ws_socket_connected': bool(ws_h['socket_connected']) if ws_h is not None else False,
                        'ws_healthy': bool(ws_h['healthy']) if ws_h is not None else False,
                        'ws_public_connected': bool(ws_h['public_connected']) if ws_h is not None else False,
                        'ws_market_connected': bool(ws_h['market_connected']) if ws_h is not None else False,
                        'ws_silent_streams': list(ws_h['silent_streams']) if ws_h is not None else [],
                        'ws_silent_symbol_streams': list(ws_h.get('silent_symbol_streams') or ()) if ws_h is not None else [],
                        'ws_book_ticker_frames_received': int(ws_h['book_ticker_frames_received']) if ws_h is not None else 0,
                        'ws_mark_price_frames_received': int(ws_h['mark_price_frames_received']) if ws_h is not None else 0,
                        'ws_mini_ticker_frames_received': int(ws_h.get('mini_ticker_frames_received') or 0) if ws_h is not None else 0,
                        'ws_kline_frames_received': int(ws_h['kline_frames_received']) if ws_h is not None else 0,
                        'ws_recovery_attempts': int(ws_h.get('recovery_attempts') or 0) if ws_h is not None else 0,
                        'ws_recovery_successes': int(ws_h.get('recovery_successes') or 0) if ws_h is not None else 0,
                        'ws_recovery_failures': int(ws_h.get('recovery_failures') or 0) if ws_h is not None else 0,
                        'ws_overload_events': int(ws_h.get('overload_events') or 0) if ws_h is not None else 0,
                        'ws_rejected_invalid_frames': int(ws_h.get('rejected_invalid_frames') or 0) if ws_h is not None else 0,
                        'position_protection_health': self.runtime.store.get_meta('position_protection_health') or {},
                        'protection_degraded_mode': self.runtime.store.get_meta('protection_degraded_mode') or {'active': False},
                    }, ts_ms=now_post)
                except Exception:
                    pass
                self.logger.info(
                    'health_heartbeat',
                    tick_number=self.ticks_executed,
                    ticks_attempted=self.ticks_attempted,
                    ticks_executed=self.ticks_executed,
                    monitoring_tier=cur_tier,
                    next_interval_s=cur_interval_s,
                    active_symbols=len(syms),
                    tier1_actions=len(t1_actions),
                    pending_bg=len(self.pending_bg_keys()),
                    ws_connected=bool(ws_h['healthy']) if ws_h is not None else False,
                    ws_socket_connected=bool(ws_h['socket_connected']) if ws_h is not None else False,
                    ws_healthy=bool(ws_h['healthy']) if ws_h is not None else False,
                    ws_public_connected=bool(ws_h['public_connected']) if ws_h is not None else False,
                    ws_market_connected=bool(ws_h['market_connected']) if ws_h is not None else False,
                    ws_silent_streams=(list(ws_h['silent_streams']) if ws_h is not None else []),
                    ws_silent_symbol_streams=(list(ws_h.get('silent_symbol_streams') or ()) if ws_h is not None else []),
                    ws_book_ticker_frames=int(ws_h['book_ticker_frames_received']) if ws_h is not None else 0,
                    ws_mark_price_frames=int(ws_h['mark_price_frames_received']) if ws_h is not None else 0,
                    ws_mini_ticker_frames=int(ws_h.get('mini_ticker_frames_received') or 0) if ws_h is not None else 0,
                    ws_kline_frames=int(ws_h['kline_frames_received']) if ws_h is not None else 0,
                    ws_recovery_attempts=int(ws_h.get('recovery_attempts') or 0) if ws_h is not None else 0,
                    ws_recovery_successes=int(ws_h.get('recovery_successes') or 0) if ws_h is not None else 0,
                    ws_recovery_failures=int(ws_h.get('recovery_failures') or 0) if ws_h is not None else 0,
                    ws_overload_events=int(ws_h.get('overload_events') or 0) if ws_h is not None else 0,
                    position_protection_health=(self.runtime.store.get_meta('position_protection_health') or {}),
                    protection_degraded_mode=(self.runtime.store.get_meta('protection_degraded_mode') or {'active': False}),
                    queued_responses=len(submitted_outcomes),
                    lifecycle_counters=dict(self._lifecycle_counters),
                    budget_degraded_ticks=self._budget_degraded_ticks,
                    thread_turn_count=int((self.runtime.store.get_c05_thread_state() or {}).get('turn_count') or 0),
                    needs_thread_rotation=bool((self.runtime.store.get_c05_thread_state() or {}).get('needs_thread_rotation')),
                    rotation_overdue_turns=int((self.runtime.store.get_c05_thread_state() or {}).get('rotation_overdue_turns') or 0),
                )
        if self.logger is not None:
            for action in t1.get('sequence_diagnostics', ()):
                self.logger.info('monitor_sequence_observed', **action)
        rest_admissions = self.runtime.hub.drain_rest_admissions()
        depth_plans = deps.get('l2_plans') or {}
        active_by_symbol = {}
        if rest_admissions:
            for record in self.runtime.store.list_plans(states=rt_mod.ACTIVE_PRE_ENTRY_STATES | rt_mod.OPEN_POSITION_STATES):
                active_by_symbol.setdefault(record['symbol'], []).append(record['plan_id'])
        for item in rest_admissions:
            scope = depth_plans if item['endpoint'] == '/fapi/v1/depth' else active_by_symbol
            item['shared_plan_ids'] = sorted(scope.get(item['symbol']) or active_by_symbol.get(item['symbol'], ()))
        acq_info['rest_admissions'] = rest_admissions
        if self.logger is not None:
            for item in rest_admissions:
                key = (item['endpoint'], item['symbol'], item['priority'], item['outcome'], tuple(item['shared_plan_ids']))
                total = self._rest_since_health.setdefault(key, {**item, 'count': 0})
                total['count'] += item['count']
            if self._rest_since_health and now_eval - self._last_rest_health_ms >= self.health_log_interval_s * 1000:
                self.logger.info('rest_admissions', evaluation_ms=now_eval, endpoints=list(self._rest_since_health.values()))
                self._rest_since_health.clear()
                self._last_rest_health_ms = now_eval
        summary = {
            'now_ms': now_eval,
            'cycle_started_ms': now_start,
            'evaluation_ms': now_eval,
            'tick_number': self.ticks_executed,
            'monitoring_tier': cur_tier,
            'next_interval_s': cur_interval_s,
            'acquisition': acq_info,
            'tier1_actions': t1_actions,
            'dispatched_wakes': dispatched_wakes,
            'targeted_c04_refreshes': targeted_c04_refreshes,
            'shock_event': shock,
            'inbox_events': inbox_events,
            'offline_recovery': recovery_res,
            'requeued_claims': [r['request_id'] for r in requeued_claims],
            'obsolete_pending': [r['request_id'] for r in obsolete_pending],
            'retried_webhooks': retried_webhooks,
            'webhook_reconcile': webhook_reconcile,
            'dynamic_discovery': discovery,
            'expired_fallbacks': expired_fallbacks,
            'submitted_responses': submitted_outcomes,
            'pending_bg_keys': self.pending_bg_keys(),
            'webhook_mode': self.webhook_mode,
            'lifecycle_counters': dict(self._lifecycle_counters),
            'execution_authorized': False,
        }
        self.last_tick_summary = summary
        return summary

    def run_continuous(self, *, max_ticks: Optional[int] = None, duration_s: Optional[float] = None) -> Dict[str, Any]:
        """Run the adaptive continuous worker loop until stopped, `max_ticks`, or `duration_s` (bounded memory, RC5 D-13/§35)."""
        self._stop_event.clear()
        start_now_ms = store_mod._now_ms()
        # WP2 2.09 / WP6 6.09: Detect previous unclean worker termination from persisted heartbeat
        prev_hb = self.runtime.store.get_meta('worker_lifecycle_heartbeat')
        if isinstance(prev_hb, dict) and prev_hb.get('status') == 'running' and prev_hb.get('pid') != os.getpid():
            if self.logger is not None:
                self.logger.warning(
                    'previous_worker_unclean_exit',
                    previous_pid=prev_hb.get('pid'),
                    last_heartbeat_ms=prev_hb.get('ts_ms'),
                    unclean_gap_ms=max(0, start_now_ms - int(prev_hb.get('ts_ms') or start_now_ms)),
                )
        self.runtime.store.set_meta('worker_lifecycle_heartbeat', {
            'pid': os.getpid(), 'status': 'running', 'started_ms': start_now_ms,
            'ts_ms': start_now_ms, 'ws_enabled': self.enable_ws,
        }, ts_ms=start_now_ms)
        self.runtime.store.set_meta('shadow_capacity_policy', {
            'max_portfolio_risk_usd': self.runtime.portfolio.max_portfolio_risk_usd,
            'max_cluster_risk_usd': self.runtime.portfolio.max_cluster_risk_usd,
            'pid': os.getpid(),
        }, ts_ms=start_now_ms)
        # WP3.3 / WP5 5.07: Drain valid orphaned response_queued items BEFORE expiring stale host requests!
        try:
            self._process_submitted_responses(start_now_ms, live_clock=True)
        except Exception:
            pass
        try:
            self.runtime.store.requeue_stale_claims(lease_timeout_ms=300_000, now_ms=start_now_ms)
            for er in self.runtime.store.expire_stale_host_requests(now_ms=start_now_ms):
                if er.get('budget_id'):
                    self.runtime.store.reconcile_consultation_budget(er['budget_id'], billed=(er.get('submitted_ms') is not None))
        except Exception:
            pass
        # Register graceful shutdown signal handlers (including Windows SIGBREAK) when on main thread
        prev_handlers: Dict[int, Any] = {}
        if threading.current_thread() is threading.main_thread():
            def _handle_stop_sig(signum, _frame):
                if self.logger is not None:
                    self.logger.info('stop_signal_received', signal=signum)
                self._stop_reason_override = 'stop_signal'
                self._stop_event.set()
            for sig_name in ('SIGINT', 'SIGTERM', 'SIGBREAK'):
                sig_obj = getattr(signal, sig_name, None)
                if sig_obj is not None:
                    try:
                        prev_handlers[int(sig_obj)] = signal.getsignal(sig_obj)
                        signal.signal(sig_obj, _handle_stop_sig)
                    except Exception:
                        pass

        def _check_supervisor_and_stop_file() -> Optional[str]:
            if self.stop_signal_path is not None and self.stop_signal_path.is_file():
                try:
                    raw_s = json.loads(self.stop_signal_path.read_text(encoding='utf-8'))
                    t_pid = raw_s.get('pid') if isinstance(raw_s, dict) else None
                    if t_pid is None or int(t_pid) == os.getpid():
                        self.stop_signal_path.unlink(missing_ok=True)
                        return 'stop_requested'
                except Exception:
                    try:
                        self.stop_signal_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    return 'stop_requested'
            if self.watch_parent_pid is not None:
                if not _is_pid_alive(self.watch_parent_pid):
                    return 'parent_supervisor_exited'
                if self._watch_parent_create_time is not None:
                    cur_ct = _get_process_create_time(self.watch_parent_pid)
                    if cur_ct is not None and abs(float(cur_ct) - float(self._watch_parent_create_time)) > 2.0:
                        return 'parent_supervisor_exited'
            return None

        if self.enable_ws:
            bw_led = self.runtime.hub.bandwidth_ledger
            peer_ledgers = (
                (Path(bw_led.path).parent.parent / 'state' / 'bandwidth_ledger.sqlite3',)
                if bw_led is not None else ()
            )
            self._ws_client = BinanceBookTickerWS(
                self.runtime.hub,
                lambda: self.runtime.hub.book_ticker_symbols(self.runtime.store),
                kline_symbols_fn=lambda: self.runtime.hub.passive_bar_symbols(self.runtime.store),
                mark_price_symbols_fn=lambda: self.runtime.hub.mark_price_1s_symbols(self.runtime.store),
                mark_price_3s_symbols_fn=lambda: self.runtime.hub.mark_price_3s_symbols(self.runtime.store),
                mini_ticker_symbols_fn=lambda: self.runtime.hub.mini_ticker_symbols(self.runtime.store),
                open_position_symbols_fn=lambda: [p['symbol'] for p in self.runtime.store.list_positions(status='OPEN')],
                budget_ledger=bw_led,
                collector_v4_path=self.runtime.hub.collector_v4_path,
                peer_ledger_paths=peer_ledgers,
                require_collector=(self.runtime.hub.collector_v4_path is not None) if bw_led is not None else None,
            )
            self._ws_client.start()
        t0 = time.monotonic()
        last_wall_ms = store_mod._now_ms()
        last_mono_s = t0
        last_step: Optional[Dict[str, Any]] = None
        exit_reason = 'completed'
        if self.logger is not None:
            self.logger.info(
                'worker_start',
                pid=os.getpid(),
                parent_pid=os.getppid(),
                watch_parent_pid=self.watch_parent_pid,
                db_path=str(self.runtime.store.path),
                public_network=self.enable_public_network,
                ws_enabled=self.enable_ws,
                webhook_mode=self.webhook_mode,
                max_ticks=max_ticks,
                duration_s=duration_s,
            )
        try:
            while not self._stop_event.is_set():
                sup_stop = _check_supervisor_and_stop_file()
                if sup_stop is not None:
                    self._stop_reason_override = sup_stop
                    self._stop_event.set()
                    break
                cur_wall_ms = store_mod._now_ms()
                cur_mono_s = time.monotonic()
                sleep_skew_ms = (cur_wall_ms - last_wall_ms) - int((cur_mono_s - last_mono_s) * 1000.0)
                if sleep_skew_ms >= 60_000 and self.logger is not None:
                    self.logger.warning('system_sleep_resume_detected', wall_skew_ms=sleep_skew_ms)
                last_wall_ms, last_mono_s = cur_wall_ms, cur_mono_s
                step = self.run_once()
                last_step = step
                if max_ticks is not None and self.ticks_executed >= max_ticks:
                    exit_reason = 'max_ticks'
                    break
                if duration_s is not None and (time.monotonic() - t0) >= duration_s:
                    exit_reason = 'duration_s'
                    break
                sleep_s = self.current_tick_interval_s()
                if self.runtime.store.has_queued_responses():
                    sleep_s = min(sleep_s, 1.0)
                elif self.webhook_url and self.runtime.store.has_pending_undelivered_webhooks():
                    sleep_s = min(sleep_s, 2.0)
                if duration_s is not None:
                    rem = max(0.0, duration_s - (time.monotonic() - t0))
                    sleep_s = min(sleep_s, rem)
                if sleep_s > 0:
                    wait_end = time.monotonic() + sleep_s
                    while not self._stop_event.is_set():
                        sup_stop = _check_supervisor_and_stop_file()
                        if sup_stop is not None:
                            self._stop_reason_override = sup_stop
                            self._stop_event.set()
                            break
                        rem_w = wait_end - time.monotonic()
                        if rem_w <= 0:
                            break
                        self._stop_event.wait(timeout=min(0.5, rem_w))
            if self._stop_event.is_set():
                exit_reason = self._stop_reason_override or 'stop_signal'
        except KeyboardInterrupt:
            exit_reason = 'interrupted'
        except Exception as exc:
            exit_reason = f'error:{type(exc).__name__}'
            if self.logger is not None:
                self.logger.error(
                    'unexpected_error',
                    error_type=type(exc).__name__,
                    error=str(exc)[:400],
                    ticks_executed=self.ticks_executed,
                )
            raise
        finally:
            if self._ws_client is not None:
                self._ws_client.stop()
            for sig_num, old_h in prev_handlers.items():
                try:
                    signal.signal(sig_num, old_h)
                except Exception:
                    pass
            try:
                end_ms = store_mod._now_ms()
                self.runtime.store.set_meta('worker_lifecycle_heartbeat', {
                    'pid': os.getpid(), 'status': 'stopped', 'exit_reason': exit_reason,
                    'ts_ms': end_ms, 'ticks_attempted': self.ticks_attempted, 'ticks_executed': self.ticks_executed,
                    'budget_degraded_ticks': self._budget_degraded_ticks,
                }, ts_ms=end_ms)
            except Exception:
                pass
            if self.logger is not None:
                self.logger.info(
                    'worker_shutdown',
                    pid=os.getpid(),
                    reason=exit_reason,
                    ticks_attempted=self.ticks_attempted,
                    ticks_executed=self.ticks_executed,
                    budget_degraded_ticks=self._budget_degraded_ticks,
                    elapsed_s=round(time.monotonic() - t0, 3),
                )
        ws_h_final = self._ws_client.ws_health() if self._ws_client else None
        return {
            'ticks_attempted': self.ticks_attempted,
            'ticks_executed': self.ticks_executed,
            'budget_degraded_ticks': self._budget_degraded_ticks,
            'elapsed_s': round(time.monotonic() - t0, 3),
            'exit_reason': exit_reason,
            'ws_healthy': bool(ws_h_final['healthy']) if ws_h_final is not None else False,
            'ws_public_connected': bool(ws_h_final['public_connected']) if ws_h_final is not None else False,
            'ws_market_connected': bool(ws_h_final['market_connected']) if ws_h_final is not None else False,
            'ws_silent_streams': list(ws_h_final['silent_streams']) if ws_h_final is not None else [],
            'ws_silent_reconnect_count': int(ws_h_final['silent_reconnect_count']) if ws_h_final is not None else 0,
            'ws_frames_received': self._ws_client.frames_received if self._ws_client else 0,
            'ws_book_ticker_frames_received': self._ws_client.book_ticker_frames_received if self._ws_client else 0,
            'ws_kline_frames_received': self._ws_client.kline_frames_received if self._ws_client else 0,
            'ws_mark_price_frames_received': self._ws_client.mark_price_frames_received if self._ws_client else 0,
            'ws_dynamic_sub_updates': self._ws_client.dynamic_sub_updates if self._ws_client else 0,
            'ws_reconnect_count': self._ws_client.reconnect_count if self._ws_client else 0,
            'ws_bytes_received': self._ws_client.bytes_received if self._ws_client else 0,
            'ws_last_error': self._ws_client.last_error if self._ws_client else None,
            'last_tick': last_step,
            'recent_tick_stats_count': len(self._recent_tick_stats),
            'runtime_status': self.runtime.status(),
            'bandwidth_24h': self.runtime.hub.shared_bandwidth_summary(),
            'budget_24h': self.runtime.store.budget_summary_24h(),
            'fee_assumptions': {'fee_source': 'assumed_config', 'verified_account_fees': None},
            'pending_host_requests': len(self.runtime.store.list_host_requests(statuses=('pending', 'claimed', 'response_queued'))),
            'execution_authorized': False,
        }


def render_host_prompt(req: Dict[str, Any]) -> str:
    """Render a compact, strict-JSON prompt for a real OpenBot host agent without mutating stored packets (WP3.5)."""
    kind = req['kind']
    pkt = req['packet']
    if kind == 'c05_compile':
        cap_card = compiler.render_capability_reference_card()
        compact_pkt = copy.deepcopy(pkt)
        if isinstance(compact_pkt, dict):
            # WP3.5: Avoid duplicating full handover['opportunities'] verbatim when batches already carry them!
            ho_obj = compact_pkt.get('handover')
            batches_obj = compact_pkt.get('batches')
            if isinstance(ho_obj, dict) and isinstance(batches_obj, list) and batches_obj:
                orig_opps = ho_obj.get('opportunities')
                if isinstance(orig_opps, list):
                    ho_obj.pop('opportunities', None)
                    ho_obj['opportunity_count'] = len(orig_opps)
                    ho_obj['opportunities_omitted_see_batches'] = True
            if isinstance(batches_obj, list):
                # Hoist identical shared_context once at top-level instead of repeating per batch
                hoisted_sc = None
                all_same_sc = len(batches_obj) > 1
                for b in batches_obj:
                    if isinstance(b, dict) and isinstance(b.get('opportunities'), list):
                        b['opportunities'] = [compiler.compact_compilation_opportunity(o) for o in b['opportunities']]
                    sc = b.get('shared_context') if isinstance(b, dict) else None
                    if hoisted_sc is None and sc is not None:
                        hoisted_sc = sc
                    elif sc != hoisted_sc:
                        all_same_sc = False
                if all_same_sc and hoisted_sc is not None:
                    compact_pkt['shared_context'] = hoisted_sc
                    for b in batches_obj:
                        if isinstance(b, dict) and 'shared_context' in b:
                            b.pop('shared_context', None)
                            b['shared_context_ref'] = 'top_level'
            elif isinstance(compact_pkt.get('opportunities'), list):
                compact_pkt['opportunities'] = [compiler.compact_compilation_opportunity(o) for o in compact_pkt['opportunities']]
        return (
            "You are performing C05 Architecture D Strategy Compilation (`openbot-c05-plan-v2`, `execution_authorized=false`).\n"
            "Return ONLY a single valid JSON object: `{\"plans\": [ ... ]}` with one individualized `openbot-c05-plan-v2` object per opportunity "
            "(dispositions: `prepare`, `monitor_only`, `suspend`, or `reject`; three independent clocks > `c05_decision_ms`; "
            "explicit `entry_policy`, `stops_and_targets`, `sizing_and_costs` with `fee_source=\"assumed_config\"` & `verified_account_fees=null`, "
            "`market_dependency_profile`, Kleene 3-valued `metrics`/`confirmation_expr`/`invalidation_expr`/`management_rules` "
            "(every executable rule `PARTIAL_EXIT`, `MOVE_PROTECTION`, `REDUCE`, `EXIT`, `TIME_STOP` MUST include a structured `when` AST expression, never free-text `trigger` alone; use canonical decimal strings without trailing `.0`), "
            "`worker_autonomy`, `wake_triggers` with `adaptive_cooldown_ms`, `fallback_behavior`, and `execution_authorized=false`).\n\n"
            f"{cap_card}\n\n"
            f"REQUEST_ID: {req['request_id']}\n"
            f"INPUT_PACKET_JSON:\n{json.dumps(compact_pkt, separators=(',', ':'), ensure_ascii=False)}"
        )
    if kind == 'c04_targeted_refresh':
        return (
            "You are performing a targeted single-symbol C04 refresh (`execution_authorized=false`, `allow_recursive=false`).\n"
            "Do NOT trigger a full C01-C05 universe scan. Acquire fresh evidence for the target symbol only, evaluate remaining "
            "economic opportunity and execution costs honestly, and return ONLY a single valid JSON object: "
            '`{"status": "ok", "handover": <openbot-c05-wp2-handover-v1 with execution_authorized=false>, '
            '"plans": <C05 plan-v2 proposals with a disposition per handover opportunity>}` OR '
            '`{"status": "rejected"|"unavailable_evidence", "reason": str}`.\n\n'
            f"REQUEST_ID: {req['request_id']}\n"
            f"INPUT_PACKET_JSON:\n{json.dumps(pkt, separators=(',', ':'), ensure_ascii=False)}"
        )
    if kind == 'tier2_shock':
        return (
            "You are performing C05 Tier 2 Shared Market Sentinel reasoning (`execution_authorized=false`).\n"
            "Evaluate the detected benchmark shock and return ONLY a single valid JSON `MarketRegimeBulletin` object:\n"
            "`{\"what_changed\": str, \"why_it_matters\": str, \"affected_dependencies\": [str], "
            "\"per_plan_routing\": {\"<plan_id>\": \"no_action\"|\"context_update_only\"|\"trigger_tier3_reassessment\"|\"authorized_deterministic_action\"}}`.\n"
            "Route `trigger_tier3_reassessment` ONLY to plans whose dependency profile is genuinely impacted; never blanket-wake `low_idiosyncratic` plans without explicit justification.\n\n"
            f"REQUEST_ID: {req['request_id']}\n"
            f"INPUT_PACKET_JSON:\n{json.dumps(pkt, separators=(',', ':'), ensure_ascii=False)}"
        )
    compact_t3 = copy.deepcopy(pkt) if isinstance(pkt, dict) else pkt
    if isinstance(compact_t3, dict):
        plan_h = (compact_t3.get('plan') or {}).get('hypothesis') if isinstance(compact_t3.get('plan'), dict) else None
        if plan_h and compact_t3.get('original_thesis') == plan_h:
            compact_t3.pop('original_thesis', None)
    return (
        "You are performing C05 Tier 3 Scoped Strategy Consultation (`execution_authorized=false`).\n"
        "Reason strictly on the supplied plan, position, evidence freshness, live tick, and market bulletin. "
        "Return ONLY a single valid JSON object with one authorized `action` from: "
        "`continue`, `confirm_qualitative`, `revise_plan`, `promote_monitor_only`, `suspend`, `resume`, `cancel`, `shadow_manage_action`, `request_evidence`, `fork_new_plan`, "
        "plus a concise `reason` string (and required fields for that action, e.g. `verdict` for `confirm_qualitative`, `updates` for `revise_plan`, `manage_action` for `shadow_manage_action`).\n"
        "For an essential named readiness condition, use `readiness_adjudications` on `promote_monitor_only`, or on "
        "`confirm_qualitative` with `verdict: confirm` to renew an armed plan's evidence. Each entry contains the exact "
        "`condition_id`, cited `evidence_ids` from `staleness_snapshot.readiness_evidence`, and a concise `finding`. "
        "Use the declared requirements for each condition and cite its stable observations. A metric marked `recheck: true` is "
        "evaluated by the worker and must not appear in evidence_ids or form a qualitative premise. "
        "Use an empty evidence_ids list only for an entirely worker-checked condition. "
        "For a material revision that retains a required review, supply a fresh readiness_adjudications list. "
        "For request_evidence, metric_ids can name already declared source-readiness metrics; defer unsupported or unresolved requirements. "
        "The host keeps deterministic readiness, invalidation, separate sequence stages and risk gates in force.\n"
        "When choosing `continue`, you may explicitly schedule the next reassessment using `next_reassessment_ts` (epoch ms), `next_reassessment_in_ms` (positive ms), "
        "or `reassess_on_material_change_only: true` (bounded by strategy expiry/horizon; omitting them applies a bounded worker fallback without altering trading rules or expiry).\n"
        "Do NOT call external tools or emit prose outside the JSON object.\n\n"
        f"REQUEST_ID: {req['request_id']}\n"
        f"INPUT_PACKET_JSON:\n{json.dumps(compact_t3, separators=(',', ':'), ensure_ascii=False)}"
    )


def _load_webhook_secret(args: argparse.Namespace) -> Optional[str]:
    sf = getattr(args, 'webhook_secret_file', None)
    if sf:
        p = Path(sf)
        if p.is_file():
            return p.read_text(encoding='utf-8').strip() or None
    env_name = getattr(args, 'webhook_secret_env', None) or 'C05_WEBHOOK_SECRET'
    val = os.environ.get(env_name, '').strip()
    return val or None


def _build_worker_from_args(args: argparse.Namespace) -> C05WorkerLoop:
    native_client = None
    if getattr(args, 'enable_public_network', False):
        ledger_p = Path(args.db).resolve().parent / 'c05_native_ledger.json'
        # WP2 2.05 + RC6-V02: Priority-aware renewable rolling hourly/daily REST budget with protected
        # critical reserve for open-position protection & recovery + bounded emergency tier!
        hr_cap = int(getattr(args, 'rest_hourly_budget', 300) or 300)
        day_cap = int(getattr(args, 'rest_daily_budget', 2400) or 2400)
        native_client = acq.public_client(
            max_attempts=None,
            weight_cap=600,
            ledger_path=ledger_p,
            run_id='c05-worker-live',
            rolling_attempt_window_s=3600.0,
            max_attempts_per_window=hr_cap,
            daily_max_attempts=day_cap,
            critical_reserve_per_window=max(1, hr_cap // 5) if hr_cap >= 5 else 0,
            critical_reserve_daily=max(1, day_cap // 5) if day_cap >= 5 else 0,
            emergency_max_per_window=15,
            emergency_min_interval_s=30.0,
        )
    secret = _load_webhook_secret(args)
    logger: Optional[log_mod.C05Logger] = None
    if getattr(args, 'cmd', None) == 'run' or getattr(args, 'log_file', None):
        lp = getattr(args, 'log_file', None) or log_mod.default_worker_log_path(args.db)
        logger = log_mod.C05Logger(lp, stream=False, redact_literals=[secret])
    db_parent = Path(args.db).resolve().parent
    mc_arg = getattr(args, 'market_cache', None)
    if mc_arg is None:
        cand_mc = db_parent.parent / 'state' / 'market_cache_v2.sqlite'
        mc_arg = str(cand_mc) if cand_mc.is_file() else None
    bw_arg = getattr(args, 'bandwidth_ledger', None)
    if bw_arg is None:
        cand_bw = db_parent / 'bandwidth_ledger.sqlite3'
        bw_arg = str(cand_bw) if cand_bw.is_file() else None
    fi_arg = getattr(args, 'funding_info_cache', None) or str(db_parent / 'funding_info_cache.json')
    runtime = rt_mod.C05Runtime(
        args.db,
        collector_v4_path=getattr(args, 'collector_v4', None),
        native_client=native_client,
        bandwidth_ledger_path=bw_arg,
        funding_info_cache_path=fi_arg,
        market_cache_path=mc_arg,
    )
    pub_net = bool(getattr(args, 'enable_public_network', False))
    # WP2 2.07: Enable WebSocket by default whenever public network is authorized unless --disable-ws is passed!
    ws_enabled = pub_net and not bool(getattr(args, 'disable_ws', False))
    worker = C05WorkerLoop(
        runtime,
        c05_inbox_dir=getattr(args, 'c05_inbox', None),
        enable_public_network=pub_net,
        enable_ws=ws_enabled,
        v4_refresh_interval_s=float(getattr(args, 'v4_refresh_s', 60.0)),
        webhook_url=getattr(args, 'webhook_url', None),
        webhook_secret=secret,
        allow_degraded_no_webhook=bool(getattr(args, 'allow_degraded_no_webhook', False)),
        agent_id=getattr(args, 'agent_id', None),
        logger=logger,
        task_spans_path=(db_parent / 'c05_task_spans.jsonl' if getattr(args, 'cmd', None) == 'run' else None),
    )
    if logger is not None:
        worker._owns_logger = True
    if getattr(args, 'dynamic_discovery_state_dir', None):
        worker.enable_local_discovery(args.dynamic_discovery_state_dir)
    return worker



def _read_worker_status(args: argparse.Namespace) -> Dict[str, Any]:
    """Inspect a WAL-aware staged copy without starting or writing to the source worker."""
    from diagnostic_export import _native_ledger_read_only

    source_db = Path(args.db).resolve()
    db_parent = source_db.parent
    resource_snapshot_errors = {}
    sample_at_ms = store_mod._now_ms()
    with ExitStack() as stack:
        state_snapshot = stack.enter_context(stable_snapshot(source_db))

        def resource_snapshot(path):
            if path is None or not Path(path).is_file():
                return None
            try:
                return stack.enter_context(stable_snapshot(path))
            except (OSError, sqlite3.Error) as exc:
                resource_snapshot_errors[str(path)] = type(exc).__name__
                return None

        primary_ledger = Path(args.bandwidth_ledger).resolve() if args.bandwidth_ledger else db_parent / 'bandwidth_ledger.sqlite3'
        ledger_paths = dict.fromkeys((
            primary_ledger, db_parent / 'bandwidth_ledger.sqlite3',
            db_parent.parent / 'state' / 'bandwidth_ledger.sqlite3',
        ))
        staged_ledgers = {original: resource_snapshot(original) for original in ledger_paths}
        v4_snapshot = resource_snapshot(args.collector_v4)
        worker = C05WorkerLoop(rt_mod.C05Runtime(
            state_snapshot, collector_v4_path=v4_snapshot, bandwidth_ledger_path=staged_ledgers[primary_ledger],
        ))
        stack.callback(worker.close)
        native_ledger_p = source_db.parent / 'c05_native_ledger.json'
        native_budget_info: Dict[str, Any] = {
            'accounting_available': False,
            'accounting_status': 'unavailable_no_native_ledger',
        }
        if native_ledger_p.is_file():
            try:
                raw_nl = json.loads(native_ledger_p.read_text(encoding='utf-8-sig'))
                if isinstance(raw_nl, dict) and raw_nl.get('schema') == 'c03-acquisition-ledger-v1':
                    now_s = time.time()
                    win_s = float(raw_nl.get('rolling_attempt_window_s') or 3600.0)
                    raw_ts = [float(t) for t in (raw_nl.get('attempt_timestamps') or ()) if isinstance(t, (int, float))]
                    em_ts = [float(t) for t in (raw_nl.get('emergency_timestamps') or ()) if isinstance(t, (int, float)) and t > (now_s - max(win_s, 60.0))]
                    in_win = sum(1 for t in raw_ts if t > (now_s - win_s))
                    in_day = sum(1 for t in raw_ts if t > (now_s - 86400.0))
                    by_path: Dict[str, Any] = {}
                    for dname, dobj in (raw_nl.get('domains') or {}).items():
                        if isinstance(dobj, dict) and isinstance(dobj.get('by_path'), dict):
                            by_path[dname] = dobj['by_path']
                    native_budget_info = {
                        'accounting_available': True,
                        'accounting_status': 'measured_native_ledger',
                        'ledger_path': str(native_ledger_p),
                        'window_s': win_s,
                        'used_in_window': in_win,
                        'max_attempts_per_window': raw_nl.get('max_attempts_per_window'),
                        'used_24h': in_day,
                        'daily_max_attempts': raw_nl.get('daily_max_attempts'),
                        'emergency_used_in_window': len(em_ts),
                        'stopped': bool(raw_nl.get('stopped')),
                        'stop_reason': raw_nl.get('stop_reason'),
                        'by_path': by_path,
                    }
            except Exception as exc:
                native_budget_info = {
                    'accounting_available': False,
                    'accounting_status': f'unreadable_native_ledger:{type(exc).__name__}',
                }

        v4_sum = None
        if v4_snapshot is not None:
            from collector_v4 import CollectorV4Reader, CollectorV4Error
            try:
                v4_sum = CollectorV4Reader(v4_snapshot).bandwidth_summary(window_ms=se.DAY_MS, now_ms=sample_at_ms)
            except (CollectorV4Error, sqlite3.Error) as exc:
                resource_snapshot_errors[str(args.collector_v4)] = type(exc).__name__
        native_json_sum, _ = _native_ledger_read_only(native_ledger_p)
        ledger_by_stage = {str(stage): str(original) for original, stage in staged_ledgers.items() if stage is not None}
        unified_bw = None
        if ledger_by_stage or v4_sum is not None or native_json_sum is not None:
            unified_bw = se.unified_resource_summary(
                ledger_paths=ledger_by_stage, native_json_summary=native_json_sum, v4_summary=v4_sum,
                now_ms=sample_at_ms,
            )
            unified_bw['ledgers_read'] = [ledger_by_stage[p] for p in unified_bw['ledgers_read']]
        bandwidth = worker.runtime.hub.shared_bandwidth_summary()
        if bandwidth.get('ledger_path'):
            bandwidth['ledger_path'] = str(primary_ledger)
        out = {
            'runtime': worker.runtime.status(),
            'monitoring_tier': worker.current_monitoring_tier(),
            'budget_24h': worker.runtime.store.budget_summary_24h(),
            'bandwidth_24h': bandwidth,
            'resource_snapshot_errors': resource_snapshot_errors,
            'unified_resource_summary': unified_bw,
            'native_rest_budget': native_budget_info,
            'webhook_notification_state': worker.runtime.store.get_webhook_notification_state(),
            'worker_lifecycle_heartbeat': worker.runtime.store.get_meta('worker_lifecycle_heartbeat'),
            'historical_recovery_gaps': worker.runtime.store.get_meta('historical_recovery_gaps') or {},
            'pending_host_requests': worker.runtime.store.list_host_requests(statuses=('pending', 'claimed', 'response_queued')),
            'queued_response_count': len(worker.runtime.store.list_queued_responses()),
            'execution_authorized': False,
        }
        if getattr(args, 'cmd', None) == 'resource-guard':
            from qualification_resources import assess_observation

            def measure_payload(start_ms, end_ms):
                if end_ms < start_ms:
                    return 0
                window = end_ms - start_ms
                v4 = CollectorV4Reader(v4_snapshot).bandwidth_summary(window_ms=window, now_ms=end_ms)
                return se.unified_resource_summary(
                    ledger_paths=ledger_by_stage, v4_summary=v4, window_ms=window, now_ms=end_ms,
                )['measured_payload_bytes']

            required_ledgers = (primary_ledger, db_parent.parent / 'state' / 'bandwidth_ledger.sqlite3')
            unavailable_inputs = [str(path) for path in required_ledgers if staged_ledgers.get(path) is None]
            if v4_sum is None:
                unavailable_inputs.append(str(args.collector_v4))
            out['qualification_resource_guard'] = assess_observation(
                now_ms=sample_at_ms, start_ms=args.observation_start_ms, end_ms=args.observation_end_ms,
                rolling_summary=unified_bw, measure_payload=measure_payload, accounting_usable=not unavailable_inputs,
                open_positions=out['runtime']['open_positions'],
                work_in_flight=bool(out['pending_host_requests'] or out['queued_response_count']),
                interface_run_bytes=args.interface_run_bytes,
                metered_rolling_24h_bytes=args.metered_rolling_24h_bytes,
            )
            out['qualification_resource_guard']['unavailable_inputs'] = unavailable_inputs
        if getattr(args, 'plan_id', None) is not None:
            out['plan_lifecycle'] = worker.runtime.store.read_plan_lifecycle(args.plan_id)
        return out


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description='OpenBot C05 Architecture D Continuous Worker & Host Bridge')
    sub = p.add_subparsers(dest='cmd', required=True)

    sp_run = sub.add_parser('run', help='Run continuous C05 worker loop')
    sp_run.add_argument('--db', required=True)
    sp_run.add_argument('--collector-v4')
    sp_run.add_argument('--dynamic-discovery-state-dir', help='Enable bounded local discovery using the existing fenced research state directory')
    sp_run.add_argument('--bandwidth-ledger')
    sp_run.add_argument('--market-cache', help='Optional read-only market_cache_v2.sqlite path for historical bar warmup')
    sp_run.add_argument('--funding-info-cache', help='Optional funding_info_cache.json path (defaults to <db_dir>/funding_info_cache.json)')
    sp_run.add_argument('--c05-inbox')
    sp_run.add_argument('--enable-public-network', action='store_true')
    sp_run.add_argument('--enable-ws', action='store_true', help='Enable tiered Binance WebSocket streams (now ON by default when --enable-public-network is set)')
    sp_run.add_argument('--disable-ws', action='store_true', help='Explicitly disable WebSocket streaming and run REST-only')
    sp_run.add_argument('--rest-hourly-budget', type=int, default=300, help='Renewable rolling hourly REST attempt safety cap (default 300)')
    sp_run.add_argument('--rest-daily-budget', type=int, default=2400, help='Renewable rolling 24h REST attempt safety cap (default 2400)')
    sp_run.add_argument('--v4-refresh-s', type=float, default=60.0)
    sp_run.add_argument('--webhook-url')
    sp_run.add_argument('--webhook-secret-env', default='C05_WEBHOOK_SECRET')
    sp_run.add_argument('--webhook-secret-file')
    sp_run.add_argument('--allow-degraded-no-webhook', action='store_true', help='Explicitly allow degraded non-autonomous mode if non-loopback webhook secret is absent')
    sp_run.add_argument('--agent-id', help='Operational OpenBot agent ID (falls back to persisted state or C05_AGENT_ID; never a hardcoded legacy ID)')
    sp_run.add_argument('--lock-file', help='Optional single-instance PID lockfile path (defaults to <db>.worker.lock)')
    sp_run.add_argument('--log-file', help='Optional rotating structured JSONL log file path (defaults to <db_dir>/logs/c05_worker.log)')
    sp_run.add_argument('--watch-parent-pid', action='store_true', help='Gracefully exit if parent supervisor PID terminates (auto-enabled when C05_SUPERVISED_BY_TASK=1)')
    sp_run.add_argument('--max-ticks', type=int)
    sp_run.add_argument('--duration-s', type=float)

    sp_stop = sub.add_parser('stop', help='Gracefully stop a running C05 worker instance via cooperative stop sentinel')
    sp_stop.add_argument('--db', required=True)
    sp_stop.add_argument('--lock-file', help='Optional single-instance PID lockfile path (defaults to <db>.worker.lock)')
    sp_stop.add_argument('--timeout-s', type=float, default=15.0)
    sp_stop.add_argument('--force', action='store_true', help='Force-terminate verified worker PID if graceful stop times out')

    sp_st = sub.add_parser('status', help='Show runtime, bandwidth, budget, and pending host requests')
    sp_st.add_argument('--db', required=True)
    sp_st.add_argument('--collector-v4')
    sp_st.add_argument('--bandwidth-ledger')
    sp_st.add_argument('--plan-id', help='Include the recorded lifecycle of one simulated plan')

    sp_guard = sub.add_parser('resource-guard', help='Read-only mobile-data assessment for an authorized C05 observation')
    sp_guard.add_argument('--db', required=True)
    sp_guard.add_argument('--collector-v4', required=True)
    sp_guard.add_argument('--bandwidth-ledger')
    sp_guard.add_argument('--observation-start-ms', type=int, required=True)
    sp_guard.add_argument('--observation-end-ms', type=int, required=True)
    sp_guard.add_argument('--interface-run-bytes', type=int, help='Optional advisory whole-host interface delta')
    sp_guard.add_argument('--metered-rolling-24h-bytes', type=int, help='Optional verified 24-hour mobile-link total from an independent meter')

    sp_enq = sub.add_parser('enqueue-handover', help='Enqueue a C04->C05 handover for host compilation')
    sp_enq.add_argument('--db', required=True)
    sp_enq.add_argument('--handover', required=True)

    sp_poll = sub.add_parser('poll-requests', help='List pending/claimed OpenBot host LLM requests')
    sp_poll.add_argument('--db', required=True)
    sp_poll.add_argument('--status', default='pending')
    sp_poll.add_argument('--kind')

    sp_claim = sub.add_parser('claim-request', help='Claim a pending host request for an OpenBot agent')
    sp_claim.add_argument('--db', required=True)
    sp_claim.add_argument('--request-id', required=True)
    sp_claim.add_argument('--claimant', required=True)

    sp_pr = sub.add_parser('host-prompt', help='Render standalone JSON prompt for a host request')
    sp_pr.add_argument('--db', required=True)
    sp_pr.add_argument('--request-id', required=True)

    sp_rq = sub.add_parser('requeue-stale-claims', help='Recover interrupted claimed requests back to pending')
    sp_rq.add_argument('--db', required=True)
    sp_rq.add_argument('--lease-timeout-s', type=float, default=300.0)

    sp_ts = sub.add_parser('thread-status', help='Show single-agent (Jackal) shared C05 thread state')
    sp_ts.add_argument('--db', required=True)

    sp_st_th = sub.add_parser('set-thread', help='Bind or rotate the single shared Jackal C05 thread')
    sp_st_th.add_argument('--db', required=True)
    sp_st_th.add_argument('--thread-id')
    sp_st_th.add_argument('--agent-id')
    sp_st_th.add_argument('--agent-name')
    sp_st_th.add_argument('--rotate-reason')
    sp_st_th.add_argument('--compact-after-turns', type=int)

    sp_ptr = sub.add_parser('prepare-thread-rotation', help='Build compact versioned handoff checkpoint and verify safe rotation fence')
    sp_ptr.add_argument('--db', required=True)
    sp_ptr.add_argument('--reason', default='context_limit')

    sp_ctr = sub.add_parser('complete-thread-rotation', help='Complete fenced thread rotation after claims drain (preserving pending P0 requests)')
    sp_ctr.add_argument('--db', required=True)
    sp_ctr.add_argument('--handoff-id')
    sp_ctr.add_argument('--new-thread-id')
    sp_ctr.add_argument('--reason')
    sp_ctr.add_argument('--force-requeue-claims', action='store_true')

    sp_ir = sub.add_parser('inspect-request', help='Inspect a host request with persisted freshness and consultation diagnostics')
    sp_ir.add_argument('--db', required=True)
    sp_ir.add_argument('--request-id', required=True)
    sp_ir.add_argument('--full', action='store_true')

    sp_ed = sub.add_parser('export-diagnostics', help='Export a secret-redacted, size-bounded, CRC-verified diagnostic ZIP bundle')
    sp_ed.add_argument('--db', required=True)
    sp_ed.add_argument('--output-zip', required=True)
    sp_ed.add_argument('--log-dir')
    sp_ed.add_argument('--state-dir')
    sp_ed.add_argument('--runs-dir')
    sp_ed.add_argument('--c04-runs-dir')
    sp_ed.add_argument('--collector-v4')
    sp_ed.add_argument('--max-bytes', type=int, default=50_000_000)
    sp_ed.add_argument('--webhook-secret-env', default='C05_WEBHOOK_SECRET')
    sp_ed.add_argument('--webhook-secret-file')

    sp_rh = sub.add_parser('retry-handover', help='Explicitly authorize retry of a quarantined/failed handover bundle')
    sp_rh.add_argument('--db', required=True)
    sp_rh.add_argument('--bundle-id', required=True)

    sp_sub = sub.add_parser('submit-response', help='Submit a host LLM JSON response (queues tier2_shock and tier3_consult durably for the running worker by default)')
    sp_sub.add_argument('--db', required=True)
    sp_sub.add_argument('--request-id', required=True)
    sp_sub.add_argument('--response-file', required=True)
    sp_sub.add_argument('--usage-file', help='Optional host-provided measured usage JSON (prompt_tokens, completion_tokens, actual_tokens, actual_usd, model)')
    sp_sub.add_argument('--bandwidth-ledger')
    sp_sub.add_argument('--model')
    sp_sub.add_argument('--claimant')
    sp_sub.add_argument('--claim-epoch', type=int)
    sp_sub.add_argument('--thread-id', help='Optional real host thread/conversation ID to persist in c05_shared_thread')
    sp_sub.add_argument('--apply-mode', choices=('auto', 'queue', 'direct'), default='auto',
                        help='auto queues tier2_shock and tier3_consult durably for warm-hub worker application and commits c05_compile immediately')

    a = p.parse_args(argv)
    if a.cmd == 'export-diagnostics':
        import diagnostic_export as _de_exp
        sec = _load_webhook_secret(a)
        out = _de_exp.export_diagnostic_bundle(
            a.output_zip,
            c05_db=a.db,
            c05_log_dir=a.log_dir,
            state_dir=a.state_dir,
            runs_dir=a.runs_dir,
            c04_runs_dir=a.c04_runs_dir,
            collector_v4_path=a.collector_v4,
            max_bytes=int(a.max_bytes),
            redact_literals=([sec] if sec else ()),
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    if a.cmd == 'stop':
        lock_path = a.lock_file or WorkerInstanceLock.default_path_for_db(a.db)
        tmp_lock = WorkerInstanceLock(lock_path, db_path=a.db)
        owner, exists = tmp_lock._read_meta_sidecar()
        pid = owner.get('pid') if isinstance(owner, dict) else None
        rec_ct = owner.get('create_time') if isinstance(owner, dict) else None
        if not exists or not isinstance(pid, int) or not _is_pid_alive(pid):
            out = {'stopped': True, 'graceful': True, 'was_running': False, 'pid': pid, 'lock_path': str(lock_path), 'execution_authorized': False}
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        stop_p = WorkerInstanceLock.stop_signal_path_for(lock_path)
        stop_p.write_text(json.dumps({'pid': pid, 'requested_ms': store_mod._now_ms(), 'token': (owner or {}).get('token')}), encoding='utf-8')
        t_start = time.monotonic()
        deadline = t_start + max(1.0, float(a.timeout_s))
        graceful = False
        while time.monotonic() < deadline:
            if not _is_pid_alive(pid):
                graceful = True
                break
            cur_ct = _get_process_create_time(pid)
            if isinstance(rec_ct, (int, float)) and isinstance(cur_ct, (int, float)) and abs(float(cur_ct) - float(rec_ct)) > 2.0:
                graceful = True
                break
            time.sleep(0.2)
        forced = False
        if not graceful and getattr(a, 'force', False):
            try:
                if os.name == 'nt':
                    import subprocess as _sp
                    _sp.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True, timeout=5)
                else:
                    os.kill(pid, signal.SIGKILL)
                forced = True
            except Exception:
                pass
        stopped = graceful or (forced and not _is_pid_alive(pid))
        out = {
            'stopped': stopped,
            'graceful': graceful,
            'forced': forced,
            'was_running': True,
            'pid': pid,
            'elapsed_s': round(time.monotonic() - t_start, 3),
            'lock_path': str(lock_path),
            'execution_authorized': False,
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if stopped else 1

    if a.cmd in ('status', 'resource-guard'):
        try:
            out = _read_worker_status(a)
        except (OSError, sqlite3.Error) as exc:
            out = {'status': 'snapshot_unavailable', 'reason': type(exc).__name__, 'execution_authorized': False}
            if a.cmd == 'resource-guard':
                out['qualification_resource_guard'] = {
                    'action': 'preserve_protection_and_in_flight', 'reason': 'accounting_unavailable',
                }
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 1
        except ValueError as exc:
            if a.cmd != 'resource-guard':
                raise
            p.error(str(exc))
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    worker = _build_worker_from_args(a)
    try:
        if a.cmd == 'run':
            lock_path = a.lock_file or WorkerInstanceLock.default_path_for_db(a.db)
            lock = WorkerInstanceLock(lock_path, db_path=a.db, logger=worker.logger)
            try:
                lock.acquire()
            except WorkerAlreadyRunningError as exc:
                print(json.dumps({
                    'status': 'duplicate_worker_blocked',
                    'error': str(exc),
                    'owner_pid': exc.owner.get('pid'),
                    'lock_path': str(lock_path),
                    'execution_authorized': False,
                }, indent=2, ensure_ascii=False))
                return EXIT_DUPLICATE_WORKER
            worker.stop_signal_path = WorkerInstanceLock.stop_signal_path_for(lock_path)
            if getattr(a, 'watch_parent_pid', False) or _supervised_by_task_env():
                ppid = os.getppid()
                if ppid and ppid > 1:
                    worker.watch_parent_pid = ppid
                    worker._watch_parent_create_time = _get_process_create_time(ppid)
            try:
                out = worker.run_continuous(max_ticks=a.max_ticks, duration_s=a.duration_s)
            finally:
                lock.release()
        elif a.cmd == 'enqueue-handover':
            out = worker.enqueue_handover_for_host(a.handover)
        elif a.cmd == 'poll-requests':
            statuses = [s.strip() for s in a.status.split(',') if s.strip()]
            reconciled_obsolete = []
            poll_now_ms = store_mod._now_ms()
            if 'pending' in statuses:
                # D1: Reconcile only non-expiration obsolete rows; leave past-deadline rows pending
                # so the running worker owns expiration, protective fallbacks, and episode backoff.
                reconciled_obsolete = worker.runtime.store.reconcile_obsolete_pending_requests(
                    now_ms=poll_now_ms, include_expired=False,
                )
            raw_reqs = worker.runtime.store.list_host_requests(statuses=statuses, kind=a.kind)
            expired_awaiting_worker = 0
            reqs = []
            for rq in raw_reqs:
                if rq.get('status') == 'pending' and rq.get('deadline_ms') is not None and int(rq['deadline_ms']) < poll_now_ms:
                    expired_awaiting_worker += 1
                    continue
                reqs.append(rq)
            out = {
                'count': len(reqs),
                'queue_empty': (len(reqs) == 0),
                'action_hint': (
                    'no_pending_work_exit_immediately'
                    if len(reqs) == 0
                    else 'claim_and_process_eligible_requests_in_priority_order'
                ),
                'reconciled_obsolete_count': len(reconciled_obsolete),
                'expired_awaiting_worker_count': expired_awaiting_worker,
                'requests': reqs,
                'shared_c05_thread': worker.runtime.store.get_c05_thread_state(),
                'execution_authorized': False,
            }
        elif a.cmd == 'claim-request':
            claimed = worker.runtime.store.claim_host_request(a.request_id, claimant=a.claimant)
            out = {'claimed': claimed is not None, 'request': claimed, 'execution_authorized': False}
        elif a.cmd == 'host-prompt':
            req = worker.runtime.store.get_host_request(a.request_id)
            if req is None:
                raise C05StateError(f'unknown request_id: {a.request_id}')
            print(render_host_prompt(req))
            return 0
        elif a.cmd == 'requeue-stale-claims':
            rq = worker.runtime.store.requeue_stale_claims(lease_timeout_ms=int(a.lease_timeout_s * 1000))
            out = {'requeued_count': len(rq), 'request_ids': [r['request_id'] for r in rq], 'requests': rq, 'execution_authorized': False}
        elif a.cmd == 'thread-status':
            out = {'shared_c05_thread': worker.runtime.store.get_c05_thread_state(), 'execution_authorized': False}
        elif a.cmd == 'set-thread':
            out = {
                'shared_c05_thread': worker.runtime.store.update_c05_thread_state(
                    thread_id=a.thread_id, agent_id=a.agent_id, agent_name=a.agent_name,
                    rotate_reason=a.rotate_reason, context_compact_after_turns=a.compact_after_turns,
                ),
                'execution_authorized': False,
            }
        elif a.cmd == 'prepare-thread-rotation':
            out = worker.runtime.store.prepare_thread_rotation(reason=a.reason)
        elif a.cmd == 'complete-thread-rotation':
            out = worker.runtime.store.complete_thread_rotation(
                handoff_id=a.handoff_id,
                new_thread_id=a.new_thread_id,
                force_requeue_claims=bool(a.force_requeue_claims),
                reason=a.reason,
            )
        elif a.cmd == 'inspect-request':
            rq = worker.runtime.store.get_host_request(a.request_id)
            if rq is None:
                raise C05StateError(f'unknown request_id: {a.request_id}')
            diags = worker.runtime.store.list_consultation_diagnostics(request_id=a.request_id)
            if not a.full and isinstance(rq.get('packet'), dict):
                rq = dict(rq)
                rq['packet'] = {'omitted_use_full_flag': True, 'keys': sorted(rq['packet'].keys())}
            out = {'request': rq, 'consultation_diagnostics': diags, 'execution_authorized': False}
        elif a.cmd == 'retry-handover':
            out = {**worker.runtime.store.reset_handover_for_retry(a.bundle_id), 'execution_authorized': False}
        elif a.cmd == 'submit-response':
            resp = json.loads(Path(a.response_file).read_text(encoding='utf-8-sig'))
            usage_obj = json.loads(Path(a.usage_file).read_text(encoding='utf-8-sig')) if getattr(a, 'usage_file', None) else None
            host_meta = {
                'claimant': a.claimant,
                'model': a.model or (usage_obj or {}).get('model'),
                'usage_source': 'measured_host_usage_file' if usage_obj else 'unavailable_from_openbot_host',
            }
            if getattr(a, 'thread_id', None):
                host_meta['thread_id'] = a.thread_id
            existing = worker.runtime.store.get_host_request(a.request_id)
            if existing is None:
                raise C05StateError(f'unknown request_id: {a.request_id}')
            mode = getattr(a, 'apply_mode', 'auto')
            use_queue = (mode == 'queue') or (
                mode == 'auto' and existing['kind'] in ('tier2_shock', 'tier3_consult', 'c04_targeted_refresh')
            )
            if use_queue:
                out = worker.queue_host_response(
                    a.request_id, resp, usage=usage_obj, host_meta=host_meta, expected_claim_epoch=a.claim_epoch,
                )
            else:
                out = worker.submit_host_response(
                    a.request_id, resp, usage=usage_obj, host_meta=host_meta, expected_claim_epoch=a.claim_epoch,
                )
        else:
            raise ValueError(f'unknown command: {a.cmd}')
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    finally:
        worker.close()


if __name__ == '__main__':
    raise SystemExit(main())
