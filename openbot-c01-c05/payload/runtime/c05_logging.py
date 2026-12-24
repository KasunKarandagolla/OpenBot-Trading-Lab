"""Structured, bounded, flushed, secret-redacting operational logging for C05 worker (RC5 §38).

Design goals:
- Uses stdlib `logging.handlers.RotatingFileHandler` with immediate flush so
  active worker log files are never 0 bytes.
- Bounded disk retention (`maxBytes`, `backupCount`).
- Redacts secret/token/signature/API-key/Authorization keys and known runtime
  secret literals before serialization.
- Low-overhead structured JSON lines for operational milestones (startup,
  shutdown, lock lifecycle, health heartbeats, recoverable errors, data gaps,
  material strategy transitions, consultation dispatch/apply/reject, unexpected
  failures). Never meant to log every market tick.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MiB per file
DEFAULT_BACKUP_COUNT = 3             # ~20 MiB max total
REDACTED = '[REDACTED]'

_SENSITIVE_KEY_RE = re.compile(
    r'(secret|token|signature|api[_-]?key|x[-_]?mbx[-_]?apikey|authorization|password|credential|hmac|private[_-]?key|webhook[_-]?secret|access[_-]?token|client[_-]?secret|signing[_-]?secret)',
    re.IGNORECASE,
)

_INLINE_PATTERNS: Sequence[re.Pattern[str]] = (
    # Authorization headers (preserve scheme label like Bearer/Basic for debuggability)
    re.compile(r'(?i)(?:(?<=^)|(?<=[^A-Za-z0-9_])|(?<=%26)|(?<=%3f))(authorization["\']?\s*[:=]\s*["\']?(?:bearer|basic|token)\s+)(?!\[REDACTED\])(?:(?!%26)[^\s"\',;&}#\])]+)'),
    re.compile(r'(?i)(?:(?<=^)|(?<=[^A-Za-z0-9_])|(?<=%26)|(?<=%3f))(authorization["\']?\s*[:=]\s*["\']?)(?!\[REDACTED\])(?:(?!%26)[^\s"\',;&}#\])]+)'),
    re.compile(r'(?i)(?:(?<=^)|(?<=[^A-Za-z0-9_]))(bearer\s+)(?!\[REDACTED\])[^\s"\',;&}#\])]+'),
    # Explicit sensitive HTTP / webhook / exchange headers
    re.compile(
        r'(?i)(?:(?<=^)|(?<=[^A-Za-z0-9_])|(?<=%26)|(?<=%3f))((?:x[-_]openbot[-_]signature|x[-_]hub[-_]signature(?:[-_]256)?|x[-_]webhook[-_]signature|'
        r'x[-_]signature|x[-_]mbx[-_]apikey|x[-_]api[-_]key)["\']?\s*(?:[:=]|%3d)\s*["\']?)'
        r'(?!\[REDACTED\])(?:(?!%26)[^\s"\',;&}#\])]+)'
    ),
    # Algorithm-prefixed HMAC / SHA256 digests
    re.compile(r'(?i)(?:(?<=^)|(?<=[^A-Za-z0-9_]))((?:hmac[-_]?sha256|sha256)(?:=|:|%3d))[0-9a-f]{16,}'),
    # Bare & query-parameter credentials (incl. bare signature=, mixed case, multi-param, %3D/%26)
    re.compile(
        r'(?i)(?:(?<=^)|(?<=[^A-Za-z0-9_])|(?<=%26)|(?<=%3f))((?:api[_-]?key|x[-_]mbx[-_]apikey|access[_-]?token|client[_-]?secret|webhook[_-]?secret|'
        r'signing[_-]?secret|private[_-]?key|signature|hmac|secret|token|password)["\']?\s*(?:[:=]|%3d)\s*["\']?)'
        r'(?!\[REDACTED\])(?:(?!%26)[^\s"\',;&}#\])]+)'
    ),
)


def _redact_string(text: str, literals: Sequence[str]) -> str:
    out = text
    for lit in literals:
        if lit and lit in out:
            out = out.replace(lit, REDACTED)
    for pat in _INLINE_PATTERNS:
        out = pat.sub(r'\1' + REDACTED, out)
    return out


def redact_value(value: Any, *, _literals: Sequence[str] = (), _depth: int = 0) -> Any:
    """Recursively redact sensitive dict keys and inline secret patterns."""
    if _depth > 8:
        return '<truncated>'
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_string(value, _literals)
    if isinstance(value, bytes):
        return _redact_string(value.decode('utf-8', errors='replace'), _literals)
    if isinstance(value, Path):
        return _redact_string(str(value), _literals)
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _SENSITIVE_KEY_RE.search(ks):
                out[ks] = REDACTED if v not in (None, '', False) else v
            else:
                out[ks] = redact_value(v, _literals=_literals, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [redact_value(item, _literals=_literals, _depth=_depth + 1) for item in list(value)[:64]]
    if isinstance(value, BaseException):
        return _redact_string(f'{type(value).__name__}: {value}', _literals)[:500]
    return _redact_string(repr(value), _literals)[:300]


class _FlushingRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that flushes on every emit so logs are immediately durable."""

    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        try:
            self.flush()
        except Exception:
            pass


class _FlushingStreamHandler(logging.StreamHandler):
    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        try:
            self.flush()
        except Exception:
            pass


class C05Logger:
    """Thread-safe bounded structured JSONL logger for C05 worker lifecycle and events."""

    def __init__(
        self,
        log_path: Optional[Any] = None,
        *,
        stream: bool = False,
        level: int = logging.INFO,
        max_bytes: int = DEFAULT_MAX_BYTES,
        backup_count: int = DEFAULT_BACKUP_COUNT,
        redact_literals: Optional[Iterable[Optional[str]]] = None,
    ):
        self._lock = threading.Lock()
        self.log_path: Optional[Path] = Path(log_path).resolve() if log_path else None
        self._redact_literals: List[str] = sorted(
            {str(s) for s in (redact_literals or ()) if s and len(str(s)) >= 4},
            key=len,
            reverse=True,
        )
        self._logger = logging.getLogger(f'openbot.c05.worker.{id(self)}')
        self._logger.setLevel(level)
        self._logger.propagate = False
        self._handlers: List[logging.Handler] = []
        fmt = logging.Formatter('%(message)s')

        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            fh = _FlushingRotatingFileHandler(
                str(self.log_path),
                maxBytes=max(4096, int(max_bytes)),
                backupCount=max(1, int(backup_count)),
                encoding='utf-8',
            )
            fh.setFormatter(fmt)
            fh.setLevel(level)
            self._logger.addHandler(fh)
            self._handlers.append(fh)

        if stream:
            sh = _FlushingStreamHandler(sys.stderr)
            sh.setFormatter(fmt)
            sh.setLevel(level)
            self._logger.addHandler(sh)
            self._handlers.append(sh)

        self.events_written: int = 0
        self._closed: bool = False

    def add_redact_literal(self, secret: Optional[str]) -> None:
        if not secret or len(str(secret)) < 4:
            return
        with self._lock:
            s = str(secret)
            if s not in self._redact_literals:
                self._redact_literals.append(s)
                self._redact_literals.sort(key=len, reverse=True)

    def log_event(
        self,
        event: str,
        *,
        level: int = logging.INFO,
        ts_ms: Optional[int] = None,
        **fields: Any,
    ) -> Optional[str]:
        if self._closed or not self._logger.isEnabledFor(level):
            return None
        now_ms = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
        ts_utc = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        with self._lock:
            literals = tuple(self._redact_literals)
        payload: Dict[str, Any] = {
            'ts_utc': ts_utc,
            'ts_ms': now_ms,
            'level': logging.getLevelName(level),
            'event': str(event),
            'execution_authorized': False,
        }
        for k, v in fields.items():
            ks = str(k)
            if ks in ('ts_utc', 'ts_ms', 'level', 'event', 'execution_authorized'):
                continue
            if _SENSITIVE_KEY_RE.search(ks):
                payload[ks] = REDACTED if v not in (None, '', False) else v
            else:
                payload[ks] = redact_value(v, _literals=literals)
        line = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=str)
        with self._lock:
            if not self._closed:
                self._logger.log(level, line)
                self.events_written += 1
        return line

    def info(self, event: str, **fields: Any) -> Optional[str]:
        return self.log_event(event, level=logging.INFO, **fields)

    def warning(self, event: str, **fields: Any) -> Optional[str]:
        return self.log_event(event, level=logging.WARNING, **fields)

    def error(self, event: str, **fields: Any) -> Optional[str]:
        return self.log_event(event, level=logging.ERROR, **fields)

    def debug(self, event: str, **fields: Any) -> Optional[str]:
        return self.log_event(event, level=logging.DEBUG, **fields)

    def flush(self) -> None:
        with self._lock:
            for h in self._handlers:
                try:
                    h.flush()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for h in self._handlers:
                try:
                    h.flush()
                except Exception:
                    pass
                try:
                    h.close()
                except Exception:
                    pass
                self._logger.removeHandler(h)
            self._handlers.clear()


def default_worker_log_path(db_path: Any) -> Path:
    """Place bounded rotating worker log next to the C05 DB in `logs/c05_worker.log`."""
    p = Path(db_path).resolve()
    return p.parent / 'logs' / 'c05_worker.log'
