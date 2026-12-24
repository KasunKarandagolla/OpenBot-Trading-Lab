"""P02 shared evidence timing, bandwidth accounting and tool telemetry.

One consistent provenance vocabulary across C01-C05 for evidence from the
V4 collector and from native acquisition:

- observation_end_ms: end of the observed window/bar (exchange clock).
- available_ms: when the evidence was actually available locally.
- decision_ms: reference decision/cutoff time; evidence is eligible only
  when available_ms <= decision_ms. Newly received old data is never
  treated as fresh at an earlier decision time.

All byte counts here are measured values only. Unknown sizes stay None
and are excluded from totals rather than estimated or zero-filled.

Integration status (P03): active wiring covers positioning() timing in
c03_acquisition, BoundedClient/SharedLedger transfer accounting, V4 card
coverage/provenance in collector_v4, and DailyBandwidthLedger recording in
research_session.finish(). LLM telemetry (llm_bytes / token costs) stays
explicitly unavailable (None) until actual host usage data can be obtained -
no host source exists in this repository today. C05 Tier 1/2/3 consumers
remain deferred to P05.
"""
from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import comp01_core as core

# Original mobile-data requirement is decimal 150 MB/day (150,000,000 B = 143.05 MiB/day),
# matching Collector V4's runbook (`<= 150 MB OS-measured`, `120 MB` soft / `135 MB` hard app).
DEFAULT_DAILY_TARGET_BYTES = 150_000_000


def _ms(value, name):
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f'invalid {name}')
    return value


DAY_MS = 86_400_000


def timing(observation_end_ms, available_ms, decision_ms=None, now_ms=None):
    """Ages/latency/decision-time eligibility for one evidence item.

    Clock-inconsistent timestamps (availability before observation end,
    or observation/availability in the future relative to now_ms) are
    flagged and never eligible: a future observation cannot support a
    decision, whatever the nominal availability comparison says.
    """
    obs = _ms(observation_end_ms, 'observation_end_ms')
    avail = _ms(available_ms, 'available_ms')
    dec = _ms(decision_ms, 'decision_ms')
    now = _ms(now_ms, 'now_ms')
    inconsistent = None
    if obs is not None and avail is not None:
        inconsistent = avail < obs
    if now is not None and obs is not None:
        inconsistent = bool(inconsistent) or obs > now
    if now is not None and avail is not None:
        inconsistent = bool(inconsistent) or avail > now
    if avail is None or dec is None:
        eligible = None
    elif inconsistent:
        eligible = False
    else:
        eligible = avail <= dec
    return {
        'observation_end_ms': obs,
        'available_ms': avail,
        'decision_ms': dec,
        'delivery_latency_ms': (avail - obs) if obs is not None and avail is not None else None,
        'market_age_ms': (now - obs) if obs is not None and now is not None else None,
        'receipt_age_ms': (now - avail) if avail is not None and now is not None else None,
        'age_at_decision_ms': (dec - obs) if obs is not None and dec is not None else None,
        'eligible_at_decision': eligible,
        'received_after_decision': (avail > dec) if avail is not None and dec is not None else None,
        'clock_inconsistent': inconsistent,
    }


def native_closed_timing(rows, retrieved_ms, cutoff_ms=None, decision_ms=None, now_ms=None):
    """Timing/coverage for native closed bars (comp01 row format)."""
    seg = core.closed_bars(rows, cutoff_ms)
    if not seg:
        return {'status': 'insufficient', 'bar_count': 0,
                **timing(None, retrieved_ms, decision_ms, now_ms)}
    out = timing(seg[-1]['ct'], retrieved_ms, decision_ms, now_ms)
    out.update({
        'status': 'ok',
        'bar_count': len(seg),
        'first_open_ms': seg[0]['t'],
        'last_close_ms': seg[-1]['ct'],
    })
    return out


def v4_row_timing(row, decision_ms=None, now_ms=None):
    """Timing for one decoded CollectorV4 row (end_ms / available_ms).

    Availability basis matters: receipt seal/publish/ingest timestamps
    (segment rows) and daily-lineage built_ms are real availability;
    the decoder's window-end fallback (no receipt, no lineage) is not,
    so eligibility stays unknown (None) instead of optimistically true.
    """
    out = timing(row.get('end_ms'), row.get('available_ms'), decision_ms, now_ms)
    if row.get('segment_id') is not None or row.get('receipt_sha256') is not None:
        basis, known = 'receipt_timestamps', True
    elif row.get('daily_lineage') is not None:
        basis, known = 'daily_lineage_built_ms', True
    else:
        basis, known = 'window_end_fallback_unverified', False
    if not known:
        out['eligible_at_decision'] = None
        out['received_after_decision'] = None
    out.update({
        'status': 'ok' if row.get('end_ms') is not None else 'insufficient',
        'source_schema': row.get('source_schema', 'collector_v4'),
        'quality': row.get('quality'),
        'segment_id': row.get('segment_id'),
        'receipt_sha256': row.get('receipt_sha256'),
        'availability_basis': basis,
        'availability_known': known,
    })
    return out


def _measured_bytes(value, name):
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError(f'invalid {name}')
    return value


def combined_bandwidth(v4_summary=None, native_summary=None, llm_bytes=None,
                       daily_target_bytes=DEFAULT_DAILY_TARGET_BYTES,
                       native_window_ms=None, llm_window_ms=None,
                       estimated_overhead_bytes=None):
    """Measured-only bandwidth across V4 plugin, native REST and LLM.

    Sources must be disjoint for the caller (e.g. do not pass both a ledger
    summary and a client stats dict describing the same transfers).
    Windows must be comparable before any fraction-of-target is reported:
    every measured source must declare the same rolling 24h window
    (DAY_MS); a run-cumulative native total with no declared window is
    reported in the total but keeps fraction_of_target=None. Coverage is
    explicit: unmeasured_sources lists what is missing (llm_bytes stays
    None/unavailable until actual host usage data exists). Units are
    reported in both MB (10^6) and MiB (2^20), always labelled.
    Limits are NOT tuned here.
    """
    if type(daily_target_bytes) is not int or daily_target_bytes <= 0:
        raise ValueError('invalid daily_target_bytes')
    v4_rx = _measured_bytes((v4_summary or {}).get('rx_bytes'), 'v4 rx_bytes')
    v4_tx = _measured_bytes((v4_summary or {}).get('tx_bytes'), 'v4 tx_bytes')
    v4_total = (v4_rx + v4_tx) if (v4_rx is not None and v4_tx is not None) else (v4_rx if v4_rx is not None else v4_tx)
    native_rx = None
    if native_summary:
        native_rx = _measured_bytes(
            native_summary.get('bytes_rx_total'), 'native bytes_rx_total')
        if native_rx is None and isinstance(native_summary.get('domains'), dict):
            native_rx = sum(int(v.get('bytes_rx', 0)) for v in native_summary['domains'].values())
    llm = _measured_bytes(llm_bytes, 'llm_bytes')
    est_overhead = _measured_bytes(estimated_overhead_bytes, 'estimated_overhead_bytes')
    parts = {'collector_v4_rx_bytes': v4_total, 'native_rx_bytes': native_rx, 'llm_bytes': llm}
    windows = {
        'collector_v4_rx_bytes': (v4_summary or {}).get('window_ms'),
        'native_rx_bytes': native_window_ms,
        'llm_bytes': llm_window_ms,
    }
    measured = {k: v for k, v in parts.items() if v is not None}
    comparable = bool(measured) and all(windows[k] == DAY_MS for k in measured)
    total = sum(measured.values())
    headroom = (daily_target_bytes - total) if comparable else None
    return {
        **parts,
        'collector_v4_rx_only_bytes': v4_rx,
        'collector_v4_tx_bytes': v4_tx,
        'collector_v4_total_bytes': v4_total,
        'bytes_basis': 'measured_only_unknown_sizes_excluded',
        'accounting_scope': 'application_payload_and_collector_http_bodies_excluding_tls_tcp_overhead',
        'wire_overhead_status': 'unmeasured_protocol_tls_tcp_overhead_excluded',
        'measured_payload_bytes': total,
        'estimated_overhead_bytes': est_overhead,
        'llm_usage_status': 'measured' if llm is not None else 'unavailable_from_host',
        'total_measured_bytes': total,
        'total_measured_mb': round(total / 1_000_000, 6),
        'total_measured_mib': round(total / 1_048_576, 6),
        'sources_measured': sorted(measured),
        'unmeasured_sources': sorted(k for k, v in parts.items() if v is None),
        'coverage_complete': len(measured) == len(parts),
        'window_ms_by_source': windows,
        'comparable_windows': comparable,
        'daily_target_bytes': daily_target_bytes,
        'daily_target_mb': round(daily_target_bytes / 1_000_000, 6),
        'daily_target_mib': round(daily_target_bytes / 1_048_576, 6),
        'fraction_of_target': round(total / daily_target_bytes, 6) if comparable else None,
        'remaining_headroom_bytes': headroom,
        'remaining_headroom_mb': round(headroom / 1_000_000, 6) if headroom is not None else None,
        'remaining_headroom_mib': round(headroom / 1_048_576, 6) if headroom is not None else None,
        'v4_window_ms': (v4_summary or {}).get('window_ms'),
        'native_transfers': (native_summary or {}).get('transfers_total'),
        'native_latency_ms_total': (native_summary or {}).get('latency_ms_total'),
        'native_pending_transfers_unflushed': (native_summary or {}).get('pending_transfers_unflushed'),
    }


class ToolTelemetry:
    """Compact per-call telemetry: stage/model/tokens/latency/cost/output.

    Optionally appends one JSON line per record to `path` (JSONL) so a run
    keeps measured acquisition/model-cost evidence without a database.
    """

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.records = []

    def record(self, stage, purpose, *, model=None, prompt_tokens=None,
               completion_tokens=None, latency_ms=None, estimated_usd=None,
               output_bytes=None, cache_hit=False, error=None):
        for name, val in (('prompt_tokens', prompt_tokens), ('completion_tokens', completion_tokens),
                          ('output_bytes', output_bytes)):
            if val is not None and (type(val) is not int or val < 0):
                raise ValueError(f'invalid {name}')
        for name, val in (('latency_ms', latency_ms), ('estimated_usd', estimated_usd)):
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0):
                raise ValueError(f'invalid {name}')
        rec = {
            'ts_ms': int(time.time() * 1000),
            'stage': str(stage), 'purpose': str(purpose), 'model': model,
            'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens,
            'latency_ms': float(latency_ms) if latency_ms is not None else None,
            'estimated_usd': float(estimated_usd) if estimated_usd is not None else None,
            'output_bytes': output_bytes, 'cache_hit': bool(cache_hit),
            'error': str(error) if error else None,
        }
        self.records.append(rec)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open('a', encoding='utf-8', newline='\n') as fh:
                fh.write(json.dumps(rec, sort_keys=True) + '\n')
        return rec

    def summary(self):
        recs = self.records
        lat = [r['latency_ms'] for r in recs if r['latency_ms'] is not None]
        usd = [r['estimated_usd'] for r in recs if r['estimated_usd'] is not None]
        out = [r['output_bytes'] for r in recs if r['output_bytes'] is not None]
        by_stage = {}
        for r in recs:
            by_stage[r['stage']] = by_stage.get(r['stage'], 0) + 1
        return {
            'calls': len(recs),
            'errors': sum(1 for r in recs if r['error']),
            'cache_hits': sum(1 for r in recs if r['cache_hit']),
            'cache_hit_rate': round(sum(1 for r in recs if r['cache_hit']) / len(recs), 6) if recs else None,
            'output_bytes_measured_total': sum(out) if out else None,
            'output_bytes_measured_calls': len(out),
            'prompt_tokens_total': sum(r['prompt_tokens'] for r in recs if r['prompt_tokens'] is not None) or None,
            'completion_tokens_total': sum(r['completion_tokens'] for r in recs if r['completion_tokens'] is not None) or None,
            'estimated_usd_total': round(sum(usd), 8) if usd else None,
            'latency_ms_mean': round(sum(lat) / len(lat), 3) if lat else None,
            'latency_ms_max': max(lat) if lat else None,
            'by_stage': by_stage,
        }


_LEDGER_SOURCES = frozenset(('collector_v4', 'native', 'llm'))
_BYTES_BASIS = frozenset(('measured', 'estimated', 'unmeasured'))
_TRANSPORT_SCOPES = frozenset(('rest', 'ws', 'unknown'))
_DIRECTION_SCOPES = frozenset(('rx', 'tx', 'rx_tx', 'unknown'))


def reconcile_native_ledgers(json_summary=None, sqlite_summary=None):
    """Compare JSON SharedLedger totals vs SQLite DailyBandwidthLedger native totals.

    Explicitly separates measured vs unavailable values and highlights unflushed
    or restart-lost transfer gaps without double-counting.
    """
    json_rx = None
    json_transfers = None
    json_attempts = None
    json_unflushed = None
    if isinstance(json_summary, dict):
        if json_summary.get('bytes_rx_total') is not None:
            json_rx = _measured_bytes(json_summary.get('bytes_rx_total'), 'json bytes_rx_total')
        json_transfers = json_summary.get('transfers_total')
        json_attempts = json_summary.get('total_attempts')
        json_unflushed = json_summary.get('pending_transfers_unflushed')

    sqlite_rx = None
    sqlite_tx = None
    if isinstance(sqlite_summary, dict):
        if sqlite_summary.get('native_rx_bytes') is not None:
            sqlite_rx = _measured_bytes(sqlite_summary.get('native_rx_bytes'), 'sqlite native_rx_bytes')
        if sqlite_summary.get('native_tx_bytes') is not None:
            sqlite_tx = _measured_bytes(sqlite_summary.get('native_tx_bytes'), 'sqlite native_tx_bytes')

    delta = (sqlite_rx - json_rx) if (sqlite_rx is not None and json_rx is not None) else None
    lost_attempts = (
        (json_attempts - json_transfers)
        if (type(json_attempts) is int and type(json_transfers) is int and json_attempts >= json_transfers)
        else None
    )
    if sqlite_rx is None or json_rx is None:
        status = 'incomplete_measurement'
    elif delta == 0:
        status = 'reconciled'
    else:
        status = 'discrepancy_detected'
    return {
        'status': status,
        'json_rx_bytes': json_rx,
        'sqlite_rx_bytes': sqlite_rx,
        'sqlite_tx_bytes': sqlite_tx,
        'delta_sqlite_minus_json_bytes': delta,
        'json_attempts': json_attempts,
        'json_transfers': json_transfers,
        'json_unflushed_transfers': json_unflushed,
        'json_unrecorded_attempt_gap': lost_attempts,
        'basis': 'measured_only_unknown_excluded',
    }


def _utc_day(ts_ms):
    return _dt.datetime.fromtimestamp(ts_ms / 1000.0, tz=_dt.timezone.utc).strftime('%Y-%m-%d')


class DailyBandwidthLedger:
    """Short-lived WAL SQLite ledger for daily bandwidth & LLM telemetry.

    Tracks Collector V4, native REST/WS, and LLM traffic without double-counting
    overlapping runs/snapshots. Keeps measured, estimated, and unmeasured bytes
    strictly distinct; never coerces unknown sizes to zero or tunes collector
    caps before integrated 24h usage is measured.
    """

    def __init__(self, path, *, flush_interval_s=15.0, flush_bytes_threshold=65_536, flush_events_threshold=250):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._flush_interval_s = max(1.0, float(flush_interval_s))
        self._flush_bytes_threshold = max(1024, int(flush_bytes_threshold))
        self._flush_events_threshold = max(1, int(flush_events_threshold))
        self._buf_lock = threading.Lock()
        self._buf = {}  # (source, bytes_basis, note) -> [total_bytes, event_count, max_ts_ms]
        self._buf_bytes = 0
        self._buf_events = 0
        self._last_flush_mono = time.monotonic()
        self._instance_id = uuid.uuid4().hex[:10]
        self._flush_seq = 0
        self.sqlite_flush_commits = 0
        conn = self._open()
        try:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS bandwidth_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms INTEGER NOT NULL,
                    day_utc TEXT NOT NULL,
                    source TEXT NOT NULL,
                    run_id TEXT,
                    dedup_key TEXT UNIQUE,
                    bytes_rx INTEGER,
                    bytes_tx INTEGER,
                    bytes_basis TEXT NOT NULL,
                    transport TEXT,
                    direction_scope TEXT,
                    window_ms INTEGER,
                    note TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_bw_ts_source ON bandwidth_events(ts_ms, source);
                CREATE INDEX IF NOT EXISTS idx_bw_day_source ON bandwidth_events(day_utc, source);
                CREATE TABLE IF NOT EXISTS llm_telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms INTEGER NOT NULL,
                    stage TEXT NOT NULL,
                    model TEXT,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    latency_ms REAL,
                    estimated_usd REAL,
                    call_purpose TEXT NOT NULL,
                    run_id TEXT,
                    output_bytes INTEGER,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_llm_ts_stage ON llm_telemetry(ts_ms, stage);
                """
            )
            # Safe additive migration for pre-RC5 RC4 SQLite bandwidth ledgers.
            existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(bandwidth_events)")}
            for col_name, col_type in (('bytes_tx', 'INTEGER'), ('transport', 'TEXT'), ('direction_scope', 'TEXT')):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE bandwidth_events ADD COLUMN {col_name} {col_type}")
            conn.commit()
        finally:
            conn.close()

    def _open(self):
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.execute('PRAGMA busy_timeout=5000;')
        return conn

    def record_bytes(self, source, bytes_rx, *, bytes_tx=None, run_id=None, ts_ms=None,
                     bytes_basis='measured', transport=None, direction_scope=None,
                     window_ms=None, dedup_key=None, note=None):
        if source not in _LEDGER_SOURCES:
            raise ValueError(f'unknown bandwidth source: {source!r}')
        if bytes_basis not in _BYTES_BASIS:
            raise ValueError(f'invalid bytes_basis: {bytes_basis!r}')
        if transport is not None and transport not in _TRANSPORT_SCOPES:
            raise ValueError(f'invalid transport scope: {transport!r}')
        if direction_scope is not None and direction_scope not in _DIRECTION_SCOPES:
            raise ValueError(f'invalid direction_scope: {direction_scope!r}')
        if bytes_rx is None and bytes_tx is None:
            if bytes_basis != 'unmeasured':
                raise ValueError('bytes_rx=None requires bytes_basis="unmeasured"')
        else:
            bytes_rx = _measured_bytes(bytes_rx, 'bytes_rx')
            bytes_tx = _measured_bytes(bytes_tx, 'bytes_tx')
        if direction_scope is None:
            if bytes_rx is not None and bytes_tx is not None:
                direction_scope = 'rx_tx'
            elif bytes_rx is not None:
                direction_scope = 'rx'
            elif bytes_tx is not None:
                direction_scope = 'tx'
            else:
                direction_scope = 'unknown'
        ts = int(time.time() * 1000) if ts_ms is None else _ms(ts_ms, 'ts_ms')
        win = _ms(window_ms, 'window_ms')
        conn = self._open()
        try:
            conn.execute(
                """
                INSERT INTO bandwidth_events (
                    ts_ms, day_utc, source, run_id, dedup_key, bytes_rx, bytes_tx,
                    bytes_basis, transport, direction_scope, window_ms, note
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET
                    ts_ms=excluded.ts_ms,
                    day_utc=excluded.day_utc,
                    run_id=COALESCE(excluded.run_id, bandwidth_events.run_id),
                    bytes_rx=COALESCE(excluded.bytes_rx, bandwidth_events.bytes_rx),
                    bytes_tx=COALESCE(excluded.bytes_tx, bandwidth_events.bytes_tx),
                    bytes_basis=CASE
                        WHEN excluded.bytes_rx IS NULL AND bandwidth_events.bytes_rx IS NOT NULL
                        THEN bandwidth_events.bytes_basis
                        ELSE excluded.bytes_basis
                    END,
                    transport=COALESCE(excluded.transport, bandwidth_events.transport),
                    direction_scope=COALESCE(excluded.direction_scope, bandwidth_events.direction_scope),
                    window_ms=COALESCE(excluded.window_ms, bandwidth_events.window_ms),
                    note=COALESCE(excluded.note, bandwidth_events.note)
                """,
                (ts, _utc_day(ts), source, run_id, dedup_key, bytes_rx, bytes_tx, bytes_basis, transport, direction_scope, win, note),
            )
            conn.commit()
        finally:
            conn.close()

    def record_bytes_buffered(self, source, bytes_rx, *, bytes_tx=None, run_id=None,
                              bytes_basis='measured', transport='ws', note='ws_buffered',
                              ts_ms=None, non_blocking=False):
        """Accumulate high-frequency payload bytes (e.g. WebSocket frames) in memory without per-frame SQLite writes.

        Flushes in one batched WAL transaction when byte, event, or time threshold is reached.
        When `non_blocking=True`, threshold flushes run on a lightweight background daemon thread
        so hot WebSocket callbacks never block on SQLite I/O.
        Call `flush_buffered()` on shutdown or before reading summaries.
        """
        if source not in _LEDGER_SOURCES:
            raise ValueError(f'unknown bandwidth source: {source!r}')
        if bytes_basis not in _BYTES_BASIS:
            raise ValueError(f'invalid bytes_basis: {bytes_basis!r}')
        if transport is not None and transport not in _TRANSPORT_SCOPES:
            raise ValueError(f'invalid transport scope: {transport!r}')
        b = _measured_bytes(bytes_rx, 'bytes_rx')
        b_tx = _measured_bytes(bytes_tx, 'bytes_tx')
        if (b is None or b == 0) and (b_tx is None or b_tx == 0):
            return False
        ts = int(time.time() * 1000) if ts_ms is None else _ms(ts_ms, 'ts_ms')
        key = (source, bytes_basis, str(note or 'buffered'), transport or 'unknown', run_id)
        should_flush = False
        with self._buf_lock:
            slot = self._buf.get(key)
            if slot is None:
                self._buf[key] = [b or 0, 1, ts, b_tx or 0]
            else:
                slot[0] += b or 0
                slot[1] += 1
                if ts > slot[2]:
                    slot[2] = ts
                slot[3] += b_tx or 0
            self._buf_bytes += (b or 0) + (b_tx or 0)
            self._buf_events += 1
            now_m = time.monotonic()
            if (
                self._buf_bytes >= self._flush_bytes_threshold
                or self._buf_events >= self._flush_events_threshold
                or (now_m - self._last_flush_mono) >= self._flush_interval_s
            ):
                should_flush = True
        if should_flush:
            if non_blocking:
                self._trigger_bg_flush()
            else:
                self.flush_buffered()
            return True
        return False

    def _trigger_bg_flush(self):
        with self._buf_lock:
            if getattr(self, '_bg_flushing', False):
                return
            self._bg_flushing = True

            def _bg():
                try:
                    self.flush_buffered(_from_bg=True)
                except Exception:
                    pass
                finally:
                    with self._buf_lock:
                        self._bg_flushing = False

            t = threading.Thread(target=_bg, name='bw-ledger-flush', daemon=True)
            self._bg_thread = t
            t.start()

    def _join_bg_flush(self):
        with self._buf_lock:
            t = getattr(self, '_bg_thread', None)
        if t is not None and t is not threading.current_thread() and t.is_alive():
            t.join(timeout=5.0)

    def unflushed_summary(self):
        with self._buf_lock:
            return {
                'unflushed_bytes': int(self._buf_bytes),
                'unflushed_events': int(self._buf_events),
                'buffered_buckets': len(self._buf),
            }

    def flush_buffered(self, *, ts_ms=None, _from_bg=False):
        """Persist all buffered byte totals in a single short-lived WAL transaction."""
        if not _from_bg:
            self._join_bg_flush()
        with self._buf_lock:
            if not self._buf:
                self._last_flush_mono = time.monotonic()
                return 0
            batch = self._buf
            self._buf = {}
            flushed_bytes = self._buf_bytes
            flushed_events = self._buf_events
            self._buf_bytes = 0
            self._buf_events = 0
            self._last_flush_mono = time.monotonic()
            self._flush_seq += 1
            seq = self._flush_seq
        try:
            conn = self._open()
            try:
                for idx, (key, slot) in enumerate(batch.items()):
                    src, basis, note = key[0], key[1], key[2]
                    transport = key[3] if len(key) > 3 else 'ws'
                    run_id = key[4] if len(key) > 4 else None
                    tot_b, ev_cnt, max_ts = slot[0], slot[1], slot[2]
                    tot_tx = slot[3] if len(slot) > 3 else 0
                    eff_ts = max_ts if ts_ms is None else _ms(ts_ms, 'ts_ms')
                    dkey = f'buf:{self._instance_id}:{seq}:{idx}:{src}:{transport}'
                    dir_scope = 'rx_tx' if (tot_b > 0 and tot_tx > 0) else ('rx' if tot_b > 0 else 'tx')
                    conn.execute(
                        """
                        INSERT INTO bandwidth_events (
                            ts_ms, day_utc, source, run_id, dedup_key, bytes_rx, bytes_tx,
                            bytes_basis, transport, direction_scope, window_ms, note
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                        ON CONFLICT(dedup_key) DO NOTHING
                        """,
                        (
                            eff_ts, _utc_day(eff_ts), src, run_id, dkey,
                            int(tot_b) if tot_b > 0 else None,
                            int(tot_tx) if tot_tx > 0 else None,
                            basis, transport, dir_scope, f'{note} (events={ev_cnt})',
                        ),
                    )
                conn.commit()
                self.sqlite_flush_commits += 1
            finally:
                conn.close()
        except Exception:
            # Re-queue cleanly on transient DB failure so bytes are never silently dropped
            with self._buf_lock:
                for key, slot in batch.items():
                    tot_b, ev_cnt, max_ts = slot[0], slot[1], slot[2]
                    tot_tx = slot[3] if len(slot) > 3 else 0
                    cur = self._buf.get(key)
                    if cur is None:
                        self._buf[key] = [tot_b, ev_cnt, max_ts, tot_tx]
                    else:
                        cur[0] += tot_b
                        cur[1] += ev_cnt
                        cur[2] = max(cur[2], max_ts)
                        if len(cur) > 3:
                            cur[3] += tot_tx
                        else:
                            cur.append(tot_tx)
                self._buf_bytes += flushed_bytes
                self._buf_events += flushed_events
            raise
        return flushed_events

    def close(self):
        """Graceful shutdown flush for buffered bandwidth counters."""
        try:
            self.flush_buffered()
        except Exception:
            pass

    def record_run_native(self, run_id, ledger_summary, *, ts_ms=None, note=None):
        """Idempotently record a run's measured native transfer total (never double-counted)."""
        if not run_id or not isinstance(run_id, str):
            raise ValueError('run_id required')
        rx = (ledger_summary or {}).get('bytes_rx_total')
        basis = 'measured' if rx is not None else 'unmeasured'
        self.record_bytes(
            'native', rx, run_id=run_id, ts_ms=ts_ms, bytes_basis=basis,
            dedup_key=f'native_run:{run_id}',
            note=note or 'research_run_ledger_summary',
        )

    def record_llm_call(self, stage, call_purpose, *, model=None, prompt_tokens=None,
                        completion_tokens=None, latency_ms=None, estimated_usd=None,
                        run_id=None, output_bytes=None, cache_hit=False, error=None, ts_ms=None):
        for name, val in (('prompt_tokens', prompt_tokens), ('completion_tokens', completion_tokens),
                          ('output_bytes', output_bytes)):
            if val is not None and (type(val) is not int or val < 0):
                raise ValueError(f'invalid {name}')
        for name, val in (('latency_ms', latency_ms), ('estimated_usd', estimated_usd)):
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0):
                raise ValueError(f'invalid {name}')
        ts = int(time.time() * 1000) if ts_ms is None else _ms(ts_ms, 'ts_ms')
        conn = self._open()
        try:
            conn.execute(
                """
                INSERT INTO llm_telemetry (
                    ts_ms, stage, model, prompt_tokens, completion_tokens,
                    latency_ms, estimated_usd, call_purpose, run_id, output_bytes, cache_hit, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts, str(stage), model, prompt_tokens, completion_tokens,
                    float(latency_ms) if latency_ms is not None else None,
                    float(estimated_usd) if estimated_usd is not None else None,
                    str(call_purpose), run_id, output_bytes, 1 if cache_hit else 0,
                    str(error) if error else None,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def rolling_summary(self, *, window_ms=DAY_MS, now_ms=None, v4_summary=None,
                        daily_target_bytes=DEFAULT_DAILY_TARGET_BYTES):
        """Rolling window summary combining SQLite rows and optional live V4 summary.

        If `v4_summary` is provided, it supersedes stored `collector_v4` rows so
        overlapping traffic is never double-counted. Units are always labelled
        in both MB (10^6) and MiB (2^20).
        """
        if type(window_ms) is not int or window_ms <= 0:
            raise ValueError('invalid window_ms')
        try:
            self.flush_buffered(ts_ms=now_ms)
        except Exception:
            pass
        unflushed = self.unflushed_summary()
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        since = now - window_ms
        conn = self._open()
        try:
            rows = conn.execute(
                """
                SELECT source, bytes_basis, COUNT(*),
                       SUM(CASE WHEN bytes_rx IS NOT NULL THEN bytes_rx ELSE 0 END),
                       SUM(CASE WHEN bytes_rx IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN bytes_tx IS NOT NULL THEN bytes_tx ELSE 0 END),
                       SUM(CASE WHEN bytes_tx IS NOT NULL THEN 1 ELSE 0 END),
                       COALESCE(transport, 'unknown')
                FROM bandwidth_events
                WHERE ts_ms >= ? AND ts_ms <= ?
                GROUP BY source, bytes_basis, COALESCE(transport, 'unknown')
                """,
                (since, now),
            ).fetchall()
            llm_row = conn.execute(
                """
                SELECT COUNT(*), SUM(COALESCE(prompt_tokens, 0)), SUM(COALESCE(completion_tokens, 0)),
                       SUM(COALESCE(estimated_usd, 0.0)), SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN estimated_usd IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN prompt_tokens IS NOT NULL THEN 1 ELSE 0 END),
                       SUM(CASE WHEN completion_tokens IS NOT NULL THEN 1 ELSE 0 END)
                FROM llm_telemetry
                WHERE ts_ms >= ? AND ts_ms <= ?
                """,
                (since, now),
            ).fetchone()
        finally:
            conn.close()

        measured_by_src = {}
        measured_tx_by_src = {}
        by_transport = {}
        basis_by_src = {}
        for src, basis, cnt, total_b, non_null_cnt, total_tx, non_null_tx, tr in rows:
            if basis == 'measured' and non_null_cnt > 0:
                measured_by_src[src] = measured_by_src.get(src, 0) + int(total_b)
                basis_by_src[src] = 'measured'
            elif src not in basis_by_src:
                basis_by_src[src] = basis
            if basis == 'measured' and non_null_tx > 0:
                measured_tx_by_src[src] = measured_tx_by_src.get(src, 0) + int(total_tx)
            t_slot = by_transport.setdefault(f'{src}:{tr}', {'events': 0, 'rx_bytes': 0, 'tx_bytes': 0, 'tx_measured': False})
            t_slot['events'] += int(cnt or 0)
            if basis == 'measured':
                t_slot['rx_bytes'] += int(total_b or 0)
                if non_null_tx > 0:
                    t_slot['tx_bytes'] += int(total_tx or 0)
                    t_slot['tx_measured'] = True

        # Live v4_summary supersedes stored collector_v4 rows (no double-count).
        v4_obj = None
        if v4_summary is not None:
            v4_obj = dict(v4_summary)
        elif 'collector_v4' in measured_by_src:
            v4_obj = {'rx_bytes': measured_by_src['collector_v4'], 'window_ms': window_ms}
            if 'collector_v4' in measured_tx_by_src:
                v4_obj['tx_bytes'] = measured_tx_by_src['collector_v4']
        native_obj = {'bytes_rx_total': measured_by_src['native']} if 'native' in measured_by_src else None
        llm_bytes = measured_by_src.get('llm')
        combined = combined_bandwidth(
            v4_summary=v4_obj,
            native_summary=native_obj,
            llm_bytes=llm_bytes,
            daily_target_bytes=daily_target_bytes,
            native_window_ms=(window_ms if native_obj is not None else None),
            llm_window_ms=(window_ms if llm_bytes is not None else None),
        )
        combined['native_tx_bytes'] = measured_tx_by_src.get('native')
        combined['by_source_transport'] = by_transport
        if v4_summary is not None and v4_summary.get('rx_bytes') is not None:
            basis_by_src['collector_v4'] = 'measured'
        for src in _LEDGER_SOURCES:
            basis_by_src.setdefault(src, 'unmeasured')
        combined['window_ms'] = window_ms
        combined['since_ms'] = since
        combined['now_ms'] = now
        combined['unflushed_bytes'] = unflushed['unflushed_bytes']
        combined['unflushed_events'] = unflushed['unflushed_events']
        combined['sqlite_flush_commits'] = self.sqlite_flush_commits
        combined['bytes_basis_by_source'] = basis_by_src
        combined['llm_telemetry'] = {
            'calls': int(llm_row[0] or 0),
            'prompt_tokens_total': int(llm_row[1]) if llm_row[6] else None,
            'completion_tokens_total': int(llm_row[2]) if llm_row[7] else None,
            'estimated_usd_total': round(float(llm_row[3]), 8) if llm_row[5] else None,
            'errors': int(llm_row[4] or 0),
        }
        if llm_row[6] or llm_row[7]:
            combined['llm_usage_status'] = 'recorded_measured'
            combined['llm_tokens_total'] = int(llm_row[1] or 0) + int(llm_row[2] or 0)
        return combined
