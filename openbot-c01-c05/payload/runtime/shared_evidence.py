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
import math
import os
import sqlite3
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

import comp01_core as core
from sqlite_readonly import read_only, stable_snapshot

# Original mobile-data requirement is decimal 150 MB/day (150,000,000 B = 143.05 MiB/day),
# matching Collector V4's runbook (`<= 150 MB OS-measured`, `120 MB` soft / `135 MB` hard app).
DEFAULT_DAILY_TARGET_BYTES = 150_000_000
DEFAULT_SOFT_BUDGET_BYTES = 120_000_000
DEFAULT_HARD_BUDGET_BYTES = 135_000_000
DEFAULT_CORE_RESERVE_BYTES = 15_000_000
MAX_RETENTION_DAYS = 30
DEFAULT_RESERVATION_TTL_MS = 120_000
DEFAULT_COLLECTOR_STALE_MS = 180_000
COLLECTOR_SNAPSHOT_MAX_ADVANCE_MS = 1_000

# Conservative adaptive per-(producer, endpoint) application-byte estimation bounds.
# Only reduces caller's static upper bound when sufficient measured rolling-24h samples
# exist; never exceeds caller requested_bytes and expands immediately on overrun.
ADAPTIVE_ESTIMATE_MIN_SAMPLES = 5
ADAPTIVE_ESTIMATE_MAX_SAMPLES = 100
ADAPTIVE_ESTIMATE_MIN_FLOOR_BYTES = 2_048
ADAPTIVE_ESTIMATE_SAFETY_MULTIPLIER = 1.5
ADAPTIVE_ESTIMATE_SPIKE_MULTIPLIER = 2.0
ADAPTIVE_ESTIMATE_HEADER_HEADROOM_BYTES = 512

_BUDGET_PRODUCERS = frozenset(('research_rest', 'c05_rest', 'c05_ws', 'collector', 'other'))
_BUDGET_PRIORITIES = frozenset(('normal', 'critical', 'emergency'))


class BudgetRestrictedError(RuntimeError):
    """Typed admission refusal when the shared 24h application budget denies a request."""

    def __init__(self, message, *, checkpoint_state='unknown', reason='budget_restricted',
                 producer=None, priority='normal', projected_bytes=None, limit_bytes=None):
        super().__init__(message)
        self.checkpoint_state = checkpoint_state
        self.reason = reason
        self.producer = producer
        self.priority = priority
        self.projected_bytes = projected_bytes
        self.limit_bytes = limit_bytes


def _is_loopback_iface(name):
    n = str(name or '').strip().lower()
    return (
        n == 'lo'
        or n.startswith('lo:')
        or 'loopback' in n
        or n.startswith('vethernet (wsl')
    )


def sample_os_wire_bytes(*, now_ms=None, include_virtual=False):
    """Sample host OS network interface wire counters (RX+TX bytes) without subprocesses.

    Explicitly returns `status='unavailable'` if OS counters cannot be read; never
    infers or claims OS wire-cap compliance from application payload estimates.
    """
    ts = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
    base = {
        'status': 'unavailable',
        'scope': 'os_host_interface_aggregate_non_loopback',
        'ts_ms': ts,
        'rx_bytes': None,
        'tx_bytes': None,
        'total_bytes': None,
        'interfaces': [],
        'source': None,
        'reason': None,
        'wire_compliance_established_by_app_payload': False,
        'note': (
            'Whole-host OS NIC counters include non-Jackal background traffic; '
            'application payload totals never establish OS wire cap compliance.'
        ),
    }
    try:
        import psutil
        counters = psutil.net_io_counters(pernic=True)
        if isinstance(counters, dict) and counters:
            rx_tot = 0
            tx_tot = 0
            ifaces = []
            for name, st in sorted(counters.items()):
                if not include_virtual and _is_loopback_iface(name):
                    continue
                rx_i = int(getattr(st, 'bytes_recv', 0) or 0)
                tx_i = int(getattr(st, 'bytes_sent', 0) or 0)
                if rx_i < 0 or tx_i < 0:
                    continue
                rx_tot += rx_i
                tx_tot += tx_i
                ifaces.append({'name': str(name), 'rx_bytes': rx_i, 'tx_bytes': tx_i})
            if ifaces:
                base.update({
                    'status': 'measured',
                    'rx_bytes': rx_tot,
                    'tx_bytes': tx_tot,
                    'total_bytes': rx_tot + tx_tot,
                    'interfaces': ifaces,
                    'source': 'psutil_net_io_counters',
                    'reason': None,
                })
                return base
    except Exception:
        pass
    proc_dev = Path('/proc/net/dev')
    if proc_dev.is_file():
        try:
            rx_tot = 0
            tx_tot = 0
            ifaces = []
            for line in proc_dev.read_text(encoding='utf-8', errors='replace').splitlines()[2:]:
                if ':' not in line:
                    continue
                name, rest = line.split(':', 1)
                name = name.strip()
                if not include_virtual and _is_loopback_iface(name):
                    continue
                parts = rest.split()
                if len(parts) < 9:
                    continue
                rx_i = int(parts[0])
                tx_i = int(parts[8])
                if rx_i < 0 or tx_i < 0:
                    continue
                rx_tot += rx_i
                tx_tot += tx_i
                ifaces.append({'name': name, 'rx_bytes': rx_i, 'tx_bytes': tx_i})
            if ifaces:
                base.update({
                    'status': 'measured',
                    'rx_bytes': rx_tot,
                    'tx_bytes': tx_tot,
                    'total_bytes': rx_tot + tx_tot,
                    'interfaces': ifaces,
                    'source': 'linux_proc_net_dev',
                    'reason': None,
                })
                return base
        except Exception as exc:
            base['reason'] = f'proc_net_dev_error:{type(exc).__name__}'
            return base
    base['reason'] = 'os_interface_counters_unavailable'
    return base


def os_wire_delta(before, after):
    """Compute elapsed OS interface wire-byte delta between two `sample_os_wire_bytes()` samples."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {
            'status': 'unavailable', 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
            'window_ms': None, 'reason': 'missing_wire_sample',
            'wire_compliance_established_by_app_payload': False,
        }
    if before.get('status') != 'measured' or after.get('status') != 'measured':
        return {
            'status': 'unavailable', 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
            'window_ms': None, 'reason': 'input_wire_sample_unavailable',
            'wire_compliance_established_by_app_payload': False,
        }
    t0, t1 = before.get('ts_ms'), after.get('ts_ms')
    rx0, rx1 = before.get('rx_bytes'), after.get('rx_bytes')
    tx0, tx1 = before.get('tx_bytes'), after.get('tx_bytes')
    if any(type(v) is not int for v in (t0, t1, rx0, rx1, tx0, tx1)):
        return {
            'status': 'unavailable', 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
            'window_ms': None, 'reason': 'invalid_wire_sample_fields',
            'wire_compliance_established_by_app_payload': False,
        }
    if t1 < t0 or rx1 < rx0 or tx1 < tx0:
        return {
            'status': 'unavailable', 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
            'window_ms': (t1 - t0 if t1 >= t0 else None),
            'reason': 'counter_reset_or_clock_regression',
            'wire_compliance_established_by_app_payload': False,
        }
    drx = rx1 - rx0
    dtx = tx1 - tx0
    return {
        'status': 'measured',
        'scope': after.get('scope', 'os_host_interface_aggregate_non_loopback'),
        'source': after.get('source'),
        'start_ms': t0,
        'end_ms': t1,
        'window_ms': t1 - t0,
        'rx_bytes': drx,
        'tx_bytes': dtx,
        'total_bytes': drx + dtx,
        'wire_compliance_established_by_app_payload': False,
    }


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


def _sum_optional(*values):
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def combined_bandwidth(v4_summary=None, native_summary=None, llm_bytes=None,
                       daily_target_bytes=DEFAULT_DAILY_TARGET_BYTES,
                       native_window_ms=None, llm_window_ms=None,
                       estimated_overhead_bytes=None,
                       failed_bytes=None, protocol_overhead_bytes=None,
                       active_reserved_bytes=None, os_wire_sample=None):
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
    v4_total = _sum_optional(v4_rx, v4_tx)
    native_rx = None
    native_tx = None
    if native_summary:
        native_rx = _measured_bytes(
            native_summary.get('bytes_rx_total'), 'native bytes_rx_total')
        if native_rx is None and isinstance(native_summary.get('domains'), dict):
            native_rx = sum(int(v.get('bytes_rx', 0)) for v in native_summary['domains'].values())
        native_tx = _measured_bytes(native_summary.get('bytes_tx_total'), 'native bytes_tx_total')
    llm = _measured_bytes(llm_bytes, 'llm_bytes')
    est_overhead = _measured_bytes(estimated_overhead_bytes, 'estimated_overhead_bytes')
    failed_b = _measured_bytes(failed_bytes, 'failed_bytes')
    proto_oh = _measured_bytes(protocol_overhead_bytes, 'protocol_overhead_bytes')
    active_res = _measured_bytes(active_reserved_bytes, 'active_reserved_bytes')
    wire_obj = (
        dict(os_wire_sample)
        if isinstance(os_wire_sample, dict) and os_wire_sample.get('status') in ('measured', 'unavailable')
        else {
            'status': 'unavailable',
            'rx_bytes': None,
            'tx_bytes': None,
            'total_bytes': None,
            'reason': 'no_os_wire_sample_supplied',
            'wire_compliance_established_by_app_payload': False,
        }
    )
    native_total = _sum_optional(native_rx, native_tx)
    parts = {'collector_v4_rx_bytes': v4_total, 'native_rx_bytes': native_total, 'llm_bytes': llm}
    windows = {
        'collector_v4_rx_bytes': (v4_summary or {}).get('window_ms'),
        'native_rx_bytes': native_window_ms,
        'llm_bytes': llm_window_ms,
    }
    measured = {k: v for k, v in parts.items() if v is not None}
    comparable = bool(measured) and all(windows[k] == DAY_MS for k in measured)
    total = sum(measured.values())
    local_complete = comparable and None not in (v4_rx, v4_tx, native_rx, native_tx)
    headroom = (daily_target_bytes - total) if local_complete else None
    return {
        **parts,
        'collector_v4_rx_bytes': v4_rx,
        'collector_v4_rx_only_bytes': v4_rx,
        'collector_v4_tx_bytes': v4_tx,
        'collector_v4_total_bytes': v4_total,
        'native_rx_bytes': native_rx,
        'native_tx_bytes': native_tx,
        'native_total_bytes': native_total,
        'bytes_basis': 'measured_only_unknown_sizes_excluded',
        'accounting_scope': 'application_payload_and_collector_http_bodies_excluding_tls_tcp_overhead',
        'wire_overhead_status': 'unmeasured_protocol_tls_tcp_overhead_excluded',
        'measured_payload_bytes': total,
        'estimated_overhead_bytes': est_overhead,
        'failed_bytes': failed_b,
        'protocol_overhead_bytes': proto_oh,
        'active_reserved_bytes': active_res,
        'os_wire_bytes': wire_obj,
        'wire_cap_compliance_proven_by_app_payload': False,
        'llm_usage_status': 'measured' if llm is not None else 'unavailable_from_host',
        'total_measured_bytes': total,
        'total_measured_mb': round(total / 1_000_000, 6),
        'total_measured_mib': round(total / 1_048_576, 6),
        'sources_measured': sorted(measured),
        'unmeasured_sources': sorted(set(parts) - set(measured)),
        'unmeasured_directions': sorted(k for k, v in {
            'collector_v4_rx_bytes': v4_rx, 'collector_v4_tx_bytes': v4_tx,
            'native_rx_bytes': native_rx, 'native_tx_bytes': native_tx,
        }.items() if v is None),
        'coverage_complete': len(measured) == len(parts) and None not in (v4_rx, v4_tx, native_rx, native_tx),
        'window_ms_by_source': windows,
        'measured_payload_by_source': {
            'collector': v4_total, 'native': native_total, 'model_provider': llm,
        },
        'application_soft_checkpoint_bytes': DEFAULT_SOFT_BUDGET_BYTES,
        'application_hard_checkpoint_bytes': DEFAULT_HARD_BUDGET_BYTES,
        'application_checkpoint_state': (
            'hard_exceeded' if comparable and total >= DEFAULT_HARD_BUDGET_BYTES else
            'soft_exceeded' if comparable and total >= DEFAULT_SOFT_BUDGET_BYTES else
            'below_soft_checkpoint' if local_complete else 'unknown'
        ),
        'comparable_windows': comparable,
        'daily_target_bytes': daily_target_bytes,
        'daily_target_mb': round(daily_target_bytes / 1_000_000, 6),
        'daily_target_mib': round(daily_target_bytes / 1_048_576, 6),
        'fraction_of_target': round(total / daily_target_bytes, 6) if comparable else None,
        'fraction_of_target_basis': 'measured_total' if local_complete and llm is not None else 'measured_lower_bound',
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


def reconcile_native_ledgers(json_summary=None, sqlite_summary=None, *, scopes_match=True):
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

    delta = (sqlite_rx - json_rx) if (scopes_match and sqlite_rx is not None and json_rx is not None) else None
    lost_attempts = (
        (json_attempts - json_transfers)
        if (type(json_attempts) is int and type(json_transfers) is int and json_attempts >= json_transfers)
        else None
    )
    if sqlite_rx is None or json_rx is None:
        status = 'incomplete_measurement'
    elif not scopes_match:
        status = 'not_comparable_scope'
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
        'scopes_match': scopes_match,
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

    def __init__(self, path, *, flush_interval_s=15.0, flush_bytes_threshold=65_536, flush_events_threshold=250,
                 soft_bytes=DEFAULT_SOFT_BUDGET_BYTES, hard_bytes=DEFAULT_HARD_BUDGET_BYTES,
                 core_reserve_bytes=DEFAULT_CORE_RESERVE_BYTES, collector_v4_path=None,
                 peer_ledger_paths=(), max_inflight=64, max_inflight_per_producer=32,
                 max_failed_bytes_24h=None, retention_days=MAX_RETENTION_DAYS):
        if type(soft_bytes) is not int or type(hard_bytes) is not int or not (0 < soft_bytes <= hard_bytes):
            raise ValueError('invalid soft_bytes/hard_bytes bounds')
        if type(core_reserve_bytes) is not int or not (0 <= core_reserve_bytes <= hard_bytes):
            raise ValueError('invalid core_reserve_bytes')
        if type(retention_days) is not int or not (1 <= retention_days <= MAX_RETENTION_DAYS):
            raise ValueError(f'retention_days must be within 1..={MAX_RETENTION_DAYS}')
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.soft_bytes = soft_bytes
        self.hard_bytes = hard_bytes
        self.core_reserve_bytes = core_reserve_bytes
        self.collector_v4_path = Path(collector_v4_path) if collector_v4_path else None
        self.peer_ledger_paths = tuple(Path(p) for p in (peer_ledger_paths or ()) if p)
        self.max_inflight = max(1, int(max_inflight))
        self.max_inflight_per_producer = max(1, int(max_inflight_per_producer))
        self.max_failed_bytes_24h = _measured_bytes(max_failed_bytes_24h, 'max_failed_bytes_24h')
        self.retention_days = retention_days
        self._last_retention_prune_ms = 0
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
                    note TEXT,
                    component TEXT,
                    symbol TEXT,
                    endpoint TEXT,
                    attempts INTEGER,
                    responses INTEGER,
                    wire_bytes_rx INTEGER,
                    wire_bytes_tx INTEGER,
                    http_status INTEGER,
                    request_weight INTEGER,
                    error_kind TEXT,
                    failed_bytes INTEGER,
                    protocol_overhead_bytes INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_bw_ts_source ON bandwidth_events(ts_ms, source);
                CREATE INDEX IF NOT EXISTS idx_bw_day_source ON bandwidth_events(day_utc, source);
                CREATE TABLE IF NOT EXISTS budget_reservations (
                    reservation_id TEXT PRIMARY KEY,
                    producer TEXT NOT NULL,
                    priority TEXT NOT NULL,
                    reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes >= 0),
                    actual_bytes INTEGER CHECK(actual_bytes IS NULL OR actual_bytes >= 0),
                    actual_rx_bytes INTEGER CHECK(actual_rx_bytes IS NULL OR actual_rx_bytes >= 0),
                    actual_tx_bytes INTEGER CHECK(actual_tx_bytes IS NULL OR actual_tx_bytes >= 0),
                    failed_bytes INTEGER NOT NULL DEFAULT 0 CHECK(failed_bytes >= 0),
                    protocol_overhead_bytes INTEGER NOT NULL DEFAULT 0 CHECK(protocol_overhead_bytes >= 0),
                    created_ms INTEGER NOT NULL,
                    expires_ms INTEGER NOT NULL,
                    reconciled_ms INTEGER,
                    status TEXT NOT NULL,
                    recorded_in_events INTEGER NOT NULL DEFAULT 0,
                    endpoint TEXT,
                    pid INTEGER,
                    note TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_budget_res_status_exp ON budget_reservations(status, expires_ms);
                CREATE INDEX IF NOT EXISTS idx_budget_res_created ON budget_reservations(created_ms);
                CREATE INDEX IF NOT EXISTS idx_budget_res_producer_status ON budget_reservations(producer, status);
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
                    error TEXT,
                    request_id TEXT,
                    episode_key TEXT,
                    thread_id TEXT,
                    thread_generation INTEGER,
                    component TEXT,
                    cached_tokens INTEGER,
                    reasoning_tokens INTEGER,
                    input_bytes INTEGER,
                    usage_basis TEXT,
                    usage_source TEXT,
                    budget_est_tokens INTEGER,
                    budget_est_usd REAL,
                    outcome TEXT,
                    dedup_key TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_llm_ts_stage ON llm_telemetry(ts_ms, stage);
                """
                # NOTE: idx_llm_dedup is intentionally NOT created here: on a
                # pre-existing RC6 ledger dedup_key does not exist until the
                # additive migrations below add it. It is created after those
                # migrations (see CREATE UNIQUE INDEX after the ALTER loop).
            )
            # Safe additive migrations for pre-RC7 SQLite bandwidth ledgers.
            existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(bandwidth_events)")}
            for col_name, col_type in (
                ('bytes_tx', 'INTEGER'),
                ('transport', 'TEXT'),
                ('direction_scope', 'TEXT'),
                ('component', 'TEXT'),
                ('symbol', 'TEXT'),
                ('endpoint', 'TEXT'),
                ('attempts', 'INTEGER'),
                ('responses', 'INTEGER'),
                ('wire_bytes_rx', 'INTEGER'),
                ('wire_bytes_tx', 'INTEGER'),
                ('http_status', 'INTEGER'),
                ('request_weight', 'INTEGER'),
                ('error_kind', 'TEXT'),
                ('failed_bytes', 'INTEGER'),
                ('protocol_overhead_bytes', 'INTEGER'),
            ):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE bandwidth_events ADD COLUMN {col_name} {col_type}")
            llm_cols = {r[1] for r in conn.execute("PRAGMA table_info(llm_telemetry)")}
            for col_name, col_type in (
                ('request_id', 'TEXT'),
                ('episode_key', 'TEXT'),
                ('thread_id', 'TEXT'),
                ('thread_generation', 'INTEGER'),
                ('component', 'TEXT'),
                ('cached_tokens', 'INTEGER'),
                ('reasoning_tokens', 'INTEGER'),
                ('input_bytes', 'INTEGER'),
                ('usage_basis', 'TEXT'),
                ('usage_source', 'TEXT'),
                ('budget_est_tokens', 'INTEGER'),
                ('budget_est_usd', 'REAL'),
                ('outcome', 'TEXT'),
                ('dedup_key', 'TEXT'),
            ):
                if col_name not in llm_cols:
                    conn.execute(f"ALTER TABLE llm_telemetry ADD COLUMN {col_name} {col_type}")
            conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_llm_dedup ON llm_telemetry(dedup_key) WHERE dedup_key IS NOT NULL')
            conn.commit()
        finally:
            conn.close()

    def _open(self):
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.execute('PRAGMA busy_timeout=5000;')
        return conn

    @contextmanager
    def _conn(self):
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    def record_bytes(self, source, bytes_rx, *, bytes_tx=None, run_id=None, ts_ms=None,
                     bytes_basis='measured', transport=None, direction_scope=None,
                     window_ms=None, dedup_key=None, note=None,
                     component=None, symbol=None, endpoint=None,
                     attempts=None, responses=None, wire_bytes_rx=None, wire_bytes_tx=None,
                     http_status=None, request_weight=None, error_kind=None,
                     failed_bytes=None, protocol_overhead_bytes=None):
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
        wire_bytes_rx = _measured_bytes(wire_bytes_rx, 'wire_bytes_rx')
        wire_bytes_tx = _measured_bytes(wire_bytes_tx, 'wire_bytes_tx')
        failed_b = _measured_bytes(failed_bytes, 'failed_bytes')
        proto_oh = _measured_bytes(protocol_overhead_bytes, 'protocol_overhead_bytes')
        http_status_i = int(http_status) if (type(http_status) is int and not isinstance(http_status, bool)) else None
        req_weight_i = int(request_weight) if (type(request_weight) is int and not isinstance(request_weight, bool) and request_weight >= 0) else None
        err_kind_s = str(error_kind)[:120] if error_kind else None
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
                    bytes_basis, transport, direction_scope, window_ms, note,
                    component, symbol, endpoint, attempts, responses, wire_bytes_rx, wire_bytes_tx,
                    http_status, request_weight, error_kind, failed_bytes, protocol_overhead_bytes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    note=COALESCE(excluded.note, bandwidth_events.note),
                    component=COALESCE(excluded.component, bandwidth_events.component),
                    symbol=COALESCE(excluded.symbol, bandwidth_events.symbol),
                    endpoint=COALESCE(excluded.endpoint, bandwidth_events.endpoint),
                    attempts=COALESCE(excluded.attempts, bandwidth_events.attempts),
                    responses=COALESCE(excluded.responses, bandwidth_events.responses),
                    wire_bytes_rx=COALESCE(excluded.wire_bytes_rx, bandwidth_events.wire_bytes_rx),
                    wire_bytes_tx=COALESCE(excluded.wire_bytes_tx, bandwidth_events.wire_bytes_tx),
                    http_status=COALESCE(excluded.http_status, bandwidth_events.http_status),
                    request_weight=COALESCE(excluded.request_weight, bandwidth_events.request_weight),
                    error_kind=COALESCE(excluded.error_kind, bandwidth_events.error_kind),
                    failed_bytes=COALESCE(excluded.failed_bytes, bandwidth_events.failed_bytes),
                    protocol_overhead_bytes=COALESCE(excluded.protocol_overhead_bytes, bandwidth_events.protocol_overhead_bytes)
                """,
                (
                    ts, _utc_day(ts), source, run_id, dedup_key, bytes_rx, bytes_tx,
                    bytes_basis, transport, direction_scope, win, note,
                    component, symbol, endpoint, attempts, responses, wire_bytes_rx, wire_bytes_tx,
                    http_status_i, req_weight_i, err_kind_s, failed_b, proto_oh,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def record_bytes_buffered(self, source, bytes_rx, *, bytes_tx=None, run_id=None,
                              bytes_basis='measured', transport='ws', note='ws_buffered',
                              component=None, symbol=None, endpoint=None,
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
        key = (source, bytes_basis, str(note or 'buffered'), transport or 'unknown', run_id, component, symbol, endpoint)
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
                    comp = key[5] if len(key) > 5 else None
                    sym = key[6] if len(key) > 6 else None
                    ep = key[7] if len(key) > 7 else None
                    tot_b, ev_cnt, max_ts = slot[0], slot[1], slot[2]
                    tot_tx = slot[3] if len(slot) > 3 else 0
                    eff_ts = max_ts if ts_ms is None else _ms(ts_ms, 'ts_ms')
                    dkey = f'buf:{self._instance_id}:{seq}:{idx}:{src}:{transport}'
                    dir_scope = 'rx_tx' if (tot_b > 0 and tot_tx > 0) else ('rx' if tot_b > 0 else 'tx')
                    conn.execute(
                        """
                        INSERT INTO bandwidth_events (
                            ts_ms, day_utc, source, run_id, dedup_key, bytes_rx, bytes_tx,
                            bytes_basis, transport, direction_scope, window_ms, note,
                            component, symbol, endpoint, responses
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)
                        ON CONFLICT(dedup_key) DO NOTHING
                        """,
                        (
                            eff_ts, _utc_day(eff_ts), src, run_id, dkey,
                            int(tot_b) if tot_b > 0 else None,
                            int(tot_tx) if tot_tx > 0 else None,
                            basis, transport, dir_scope, f'{note} (events={ev_cnt})',
                            comp, sym, ep, int(ev_cnt),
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

    def record_run_native(self, run_id, ledger_summary, *, ts_ms=None, note=None,
                          transport='rest', component='c01_c03'):
        """Idempotently record a run's measured native transfer total (never double-counted)."""
        if not run_id or not isinstance(run_id, str):
            raise ValueError('run_id required')
        rx = (ledger_summary or {}).get('bytes_rx_total')
        tx = (ledger_summary or {}).get('bytes_tx_total')
        basis = 'measured' if (rx is not None or tx is not None) else 'unmeasured'
        self.record_bytes(
            'native', rx, bytes_tx=tx, run_id=run_id, ts_ms=ts_ms, bytes_basis=basis,
            transport=transport, component=component,
            attempts=(ledger_summary or {}).get('total_attempts'),
            responses=(ledger_summary or {}).get('transfers_total'),
            dedup_key=f'native_run:{run_id}',
            note=note or 'research_run_ledger_summary',
        )

    def record_llm_call(self, stage, call_purpose, *, model=None, prompt_tokens=None,
                        completion_tokens=None, latency_ms=None, estimated_usd=None,
                        run_id=None, output_bytes=None, cache_hit=False, error=None, ts_ms=None,
                        request_id=None, episode_key=None, thread_id=None, thread_generation=None,
                        component=None, cached_tokens=None, reasoning_tokens=None, input_bytes=None,
                        usage_basis=None, usage_source=None, budget_est_tokens=None,
                        budget_est_usd=None, outcome=None, dedup_key=None):
        for name, val in (
            ('prompt_tokens', prompt_tokens), ('completion_tokens', completion_tokens),
            ('output_bytes', output_bytes), ('cached_tokens', cached_tokens),
            ('reasoning_tokens', reasoning_tokens), ('input_bytes', input_bytes),
            ('budget_est_tokens', budget_est_tokens),
        ):
            if val is not None and (type(val) is not int or val < 0):
                raise ValueError(f'invalid {name}')
        for name, val in (
            ('latency_ms', latency_ms), ('estimated_usd', estimated_usd),
            ('budget_est_usd', budget_est_usd),
        ):
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0):
                raise ValueError(f'invalid {name}')
        ts = int(time.time() * 1000) if ts_ms is None else _ms(ts_ms, 'ts_ms')
        conn = self._open()
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO llm_telemetry (
                    ts_ms, stage, model, prompt_tokens, completion_tokens,
                    latency_ms, estimated_usd, call_purpose, run_id, output_bytes, cache_hit, error,
                    request_id, episode_key, thread_id, thread_generation, component,
                    cached_tokens, reasoning_tokens, input_bytes, usage_basis, usage_source,
                    budget_est_tokens, budget_est_usd, outcome, dedup_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts, str(stage), model, prompt_tokens, completion_tokens,
                    float(latency_ms) if latency_ms is not None else None,
                    float(estimated_usd) if estimated_usd is not None else None,
                    str(call_purpose), run_id, output_bytes, 1 if cache_hit else 0,
                    str(error) if error else None,
                    request_id, episode_key, thread_id,
                    (int(thread_generation) if thread_generation is not None else None),
                    component or str(stage),
                    cached_tokens, reasoning_tokens, input_bytes,
                    usage_basis, usage_source, budget_est_tokens,
                    (float(budget_est_usd) if budget_est_usd is not None else None),
                    outcome, dedup_key,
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
        elif 'collector_v4' in measured_by_src or 'collector_v4' in measured_tx_by_src:
            v4_obj = {'rx_bytes': measured_by_src.get('collector_v4'), 'window_ms': window_ms}
            if 'collector_v4' in measured_tx_by_src:
                v4_obj['tx_bytes'] = measured_tx_by_src['collector_v4']
        native_obj = None
        if 'native' in measured_by_src or 'native' in measured_tx_by_src:
            native_obj = {'bytes_rx_total': measured_by_src.get('native'), 'bytes_tx_total': measured_tx_by_src.get('native')}
        llm_bytes = _sum_optional(measured_by_src.get('llm'), measured_tx_by_src.get('llm'))
        combined = combined_bandwidth(
            v4_summary=v4_obj,
            native_summary=native_obj,
            llm_bytes=llm_bytes,
            daily_target_bytes=daily_target_bytes,
            native_window_ms=(window_ms if native_obj is not None else None),
            llm_window_ms=(window_ms if llm_bytes is not None else None),
        )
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

    @staticmethod
    def _read_collector_24h(collector_v4_path, *, now_ms, window_ms=DAY_MS,
                            stale_ms=DEFAULT_COLLECTOR_STALE_MS, v4_summary=None):
        """Read Collector V4 rolling 24h bytes & freshness without mutating Collector DB.

        Returns dict: {'ok': bool, 'rx_bytes': int|None, 'tx_bytes': int|None,
        'total_bytes': int|None, 'failed_bytes': int|None, 'reason': str|None,
        'latest_activity_ms': int|None}.
        """
        if v4_summary is not None:
            checked = v4_summary.get('checked_ms')
            win = v4_summary.get('window_ms')
            rx = v4_summary.get('rx_bytes')
            tx = v4_summary.get('tx_bytes')
            failed = v4_summary.get('failed_bytes')
            if (
                win == window_ms
                and type(rx) is int and rx >= 0
                and type(tx) is int and tx >= 0
                and type(checked) is int
                and 0 <= now_ms - checked < stale_ms
            ):
                return {
                    'ok': True,
                    'rx_bytes': rx,
                    'tx_bytes': tx,
                    'total_bytes': rx + tx,
                    'failed_bytes': int(failed) if type(failed) is int and failed >= 0 else 0,
                    'reason': None,
                    'latest_activity_ms': checked,
                }
            return {
                'ok': False,
                'rx_bytes': rx if type(rx) is int and rx >= 0 else None,
                'tx_bytes': tx if type(tx) is int and tx >= 0 else None,
                'total_bytes': (rx + tx) if (type(rx) is int and rx >= 0 and type(tx) is int and tx >= 0) else None,
                'failed_bytes': None,
                'reason': 'collector_summary_missing_or_stale',
                'latest_activity_ms': checked if type(checked) is int else None,
            }
        if collector_v4_path is None:
            return {
                'ok': False, 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
                'failed_bytes': None, 'reason': 'collector_path_unconfigured', 'latest_activity_ms': None,
            }
        p = Path(collector_v4_path)
        if not p.is_file() or p.is_symlink():
            return {
                'ok': False, 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
                'failed_bytes': None, 'reason': 'collector_db_missing', 'latest_activity_ms': None,
            }
        since = now_ms - window_ms
        try:
            with read_only(p) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                # The schema read pins the same SQLite view used below. The Collector
                # can commit after the caller sampled its budget clock. Count those
                # bytes when the local clock confirms them in this bounded read.
                # Keep the original lower bound so admission never gains extra headroom.
                observed_ms = time.time_ns() // 1_000_000
                snapshot_ms = (
                    observed_ms
                    if 0 < observed_ms - now_ms <= COLLECTOR_SNAPSHOT_MAX_ADVANCE_MS
                    else now_ms
                )
                if 'bandwidth_journal' not in tables:
                    return {
                        'ok': False, 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
                        'failed_bytes': None, 'reason': 'collector_bandwidth_journal_missing', 'latest_activity_ms': None,
                    }
                row = conn.execute(
                    'SELECT COALESCE(SUM(tx_bytes),0), COALESCE(SUM(rx_bytes),0), '
                    'COALESCE(SUM(CASE WHEN succeeded=0 THEN tx_bytes+rx_bytes ELSE 0 END),0), '
                    '(SELECT MAX(ts_ms) FROM bandwidth_journal) '
                    'FROM bandwidth_journal WHERE ts_ms BETWEEN ? AND ?',
                    (since, snapshot_ms),
                ).fetchone()
                tx_b = max(0, int(row[0] or 0))
                rx_b = max(0, int(row[1] or 0))
                fail_b = max(0, int(row[2] or 0))
                latest_candidates = [int(row[3])] if row[3] is not None else []
                if 'manifests' in tables:
                    m_max = conn.execute('SELECT MAX(updated_ms) FROM manifests').fetchone()[0]
                    if m_max is not None:
                        latest_candidates.append(int(m_max))
                if 'receipts' in tables:
                    r_max = conn.execute('SELECT MAX(ingest_ms) FROM receipts').fetchone()[0]
                    if r_max is not None:
                        latest_candidates.append(int(r_max))
                latest_ms = max(latest_candidates) if latest_candidates else None
                if latest_ms is not None and latest_ms > snapshot_ms:
                    return {
                        'ok': False, 'rx_bytes': rx_b, 'tx_bytes': tx_b,
                        'total_bytes': rx_b + tx_b, 'failed_bytes': fail_b,
                        'reason': 'collector_future_ingestion_clock',
                        'latest_activity_ms': latest_ms,
                    }
                if latest_ms is None or snapshot_ms - latest_ms > stale_ms:
                    return {
                        'ok': False,
                        'rx_bytes': rx_b,
                        'tx_bytes': tx_b,
                        'total_bytes': rx_b + tx_b,
                        'failed_bytes': fail_b,
                        'reason': 'collector_db_stale_or_empty',
                        'latest_activity_ms': latest_ms,
                    }
                return {
                    'ok': True,
                    'rx_bytes': rx_b,
                    'tx_bytes': tx_b,
                    'total_bytes': rx_b + tx_b,
                    'failed_bytes': fail_b,
                    'reason': None,
                    'latest_activity_ms': latest_ms,
                }
        except sqlite3.Error as exc:
            return {
                'ok': False, 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
                'failed_bytes': None, 'reason': f'collector_sqlite_error:{type(exc).__name__}',
                'latest_activity_ms': None,
            }

    def _read_peer_ledgers_24h(self, peer_paths, *, since_ms, now_ms):
        """Read-only sum of peer DailyBandwidthLedger native bytes + active reservations."""
        self_resolved = self.path.resolve()
        total_events = 0
        total_failed = 0
        total_overhead = 0
        total_active_res = 0
        total_active_prot = 0
        seen_paths = {self_resolved}
        seen_dkeys = set()
        for raw_p in (peer_paths or ()):
            if not raw_p:
                continue
            p = Path(raw_p)
            try:
                res_p = p.resolve()
            except OSError:
                continue
            if res_p in seen_paths or not p.is_file():
                continue
            seen_paths.add(res_p)
            try:
                conn = sqlite3.connect(res_p.as_uri() + '?mode=ro', uri=True, timeout=5.0)
                try:
                    conn.execute('PRAGMA query_only=ON')
                    conn.execute('PRAGMA busy_timeout=5000')
                    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    if 'bandwidth_events' in tables:
                        cols = {r[1] for r in conn.execute('PRAGMA table_info(bandwidth_events)').fetchall()}
                        has_fail = 'failed_bytes' in cols
                        has_oh = 'protocol_overhead_bytes' in cols
                        sel = 'id, dedup_key, bytes_rx, bytes_tx'
                        sel += ', failed_bytes' if has_fail else ', 0'
                        sel += ', protocol_overhead_bytes' if has_oh else ', 0'
                        for rid, dk, rx, tx, fb, oh in conn.execute(
                            f"SELECT {sel} FROM bandwidth_events "
                            "WHERE source='native' AND bytes_basis='measured' AND ts_ms >= ? AND ts_ms <= ?",
                            (since_ms, now_ms),
                        ).fetchall():
                            if dk:
                                if dk in seen_dkeys:
                                    continue
                                seen_dkeys.add(dk)
                            total_events += int(rx or 0) + int(tx or 0)
                            total_failed += int(fb or 0)
                            total_overhead += int(oh or 0)
                    if 'budget_reservations' in tables:
                        r_row = conn.execute(
                            "SELECT COALESCE(SUM(CASE WHEN status='active' AND expires_ms > ? THEN reserved_bytes ELSE 0 END),0), "
                            "COALESCE(SUM(CASE WHEN status='active' AND expires_ms > ? AND priority IN ('critical','emergency') THEN reserved_bytes ELSE 0 END),0), "
                            "COALESCE(SUM(CASE WHEN status='reconciled' AND recorded_in_events=0 AND producer != 'collector' AND COALESCE(reconciled_ms, created_ms) BETWEEN ? AND ? THEN COALESCE(actual_bytes,0) ELSE 0 END),0) "
                            "FROM budget_reservations",
                            (now_ms, now_ms, since_ms, now_ms),
                        ).fetchone()
                        total_active_res += int(r_row[0] or 0)
                        total_active_prot += int(r_row[1] or 0)
                        total_events += int(r_row[2] or 0)
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
        return {
            'events_bytes': total_events,
            'failed_bytes': total_failed,
            'protocol_overhead_bytes': total_overhead,
            'active_reserved_bytes': total_active_res,
            'active_protective_bytes': total_active_prot,
            'seen_dedup_keys': seen_dkeys,
        }

    def expire_stale_reservations(self, *, now_ms=None, conn=None):
        """Reclaim leaked/crashed reservations whose TTL has elapsed."""
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        if conn is not None:
            cur = conn.execute(
                "UPDATE budget_reservations SET status='expired', reconciled_ms=? "
                "WHERE status='active' AND expires_ms <= ?",
                (now, now),
            )
            return int(cur.rowcount or 0)
        c = self._open()
        try:
            c.execute('BEGIN IMMEDIATE')
            cur = c.execute(
                "UPDATE budget_reservations SET status='expired', reconciled_ms=? "
                "WHERE status='active' AND expires_ms <= ?",
                (now, now),
            )
            reclaimed = int(cur.rowcount or 0)
            c.commit()
            return reclaimed
        finally:
            c.close()

    def prune_retention(self, *, now_ms=None, retention_days=None, conn=None):
        """Enforce <=30-day retention across bandwidth_events, budget_reservations, and llm_telemetry."""
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        days = self.retention_days if retention_days is None else int(retention_days)
        if not (1 <= days <= MAX_RETENTION_DAYS):
            raise ValueError(f'retention_days must be within 1..={MAX_RETENTION_DAYS}')
        cutoff = max(0, now - days * DAY_MS)

        def _do(c):
            d_bw = int(c.execute('DELETE FROM bandwidth_events WHERE ts_ms < ?', (cutoff,)).rowcount or 0)
            d_res = int(c.execute(
                "DELETE FROM budget_reservations WHERE created_ms < ? AND (status != 'active' OR expires_ms <= ?)",
                (cutoff, now),
            ).rowcount or 0)
            d_llm = int(c.execute('DELETE FROM llm_telemetry WHERE ts_ms < ?', (cutoff,)).rowcount or 0)
            return {
                'cutoff_ms': cutoff,
                'retention_days': days,
                'bandwidth_events_deleted': d_bw,
                'budget_reservations_deleted': d_res,
                'llm_telemetry_deleted': d_llm,
            }

        if conn is not None:
            return _do(conn)
        c = self._open()
        try:
            c.execute('BEGIN IMMEDIATE')
            out = _do(c)
            c.commit()
            self._last_retention_prune_ms = now
            return out
        finally:
            c.close()

    def estimate_reservation_bytes(
        self,
        producer,
        endpoint,
        requested_bytes,
        *,
        now_ms=None,
        min_samples=ADAPTIVE_ESTIMATE_MIN_SAMPLES,
        max_samples=ADAPTIVE_ESTIMATE_MAX_SAMPLES,
        min_floor_bytes=ADAPTIVE_ESTIMATE_MIN_FLOOR_BYTES,
        safety_multiplier=ADAPTIVE_ESTIMATE_SAFETY_MULTIPLIER,
        spike_multiplier=ADAPTIVE_ESTIMATE_SPIKE_MULTIPLIER,
        header_headroom_bytes=ADAPTIVE_ESTIMATE_HEADER_HEADROOM_BYTES,
        conn=None,
    ):
        """Compute a conservative adaptive application-byte reservation for (producer, endpoint).

        Uses only measured reconciled reservations within the rolling 24h window.
        Falls back to ``requested_bytes`` on cold start (< ``min_samples``) or missing endpoint.
        Never exceeds ``requested_bytes`` and expands immediately if any recent sample overran
        its reserved estimate. Wire bytes (TLS/TCP/retransmits) remain strictly unmeasured.
        """
        req = _measured_bytes(requested_bytes, 'requested_bytes')
        if not req:
            raise ValueError('requested_bytes must be positive')
        if not endpoint:
            return {
                'estimated_bytes': req,
                'requested_bytes': req,
                'basis': 'caller_requested_no_endpoint',
                'sample_count': 0,
                'p95_actual_bytes': None,
                'max_actual_bytes': None,
                'overrun_seen': False,
            }
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        since = now - DAY_MS
        prod = str(producer or 'other').lower()
        ep = str(endpoint)
        lim = max(int(min_samples), int(max_samples))

        def _query(c):
            return c.execute(
                "SELECT reserved_bytes, actual_bytes FROM budget_reservations "
                "WHERE producer=? AND endpoint=? AND status='reconciled' "
                "AND failed_bytes = 0 AND actual_bytes IS NOT NULL AND actual_bytes > 0 "
                "AND COALESCE(reconciled_ms, created_ms) BETWEEN ? AND ? "
                "ORDER BY COALESCE(reconciled_ms, created_ms) DESC LIMIT ?",
                (prod, ep, since, now, lim),
            ).fetchall()

        if conn is not None:
            rows = _query(conn)
        else:
            c = self._open()
            try:
                rows = _query(c)
            finally:
                c.close()

        n = len(rows)
        if n < int(min_samples):
            return {
                'estimated_bytes': req,
                'requested_bytes': req,
                'basis': 'caller_requested_insufficient_samples',
                'sample_count': n,
                'p95_actual_bytes': None,
                'max_actual_bytes': max((int(a) for _, a in rows), default=None),
                'overrun_seen': any(int(a) > int(r) for r, a in rows),
            }
        actuals = sorted(int(a) for _, a in rows)
        p95 = actuals[min(n - 1, math.ceil(0.95 * n) - 1)]
        mx = actuals[-1]
        overrun_seen = any(int(a) > int(r) for r, a in rows)
        mult = float(spike_multiplier) if overrun_seen else float(safety_multiplier)
        raw_est = int(math.ceil(max(p95, mx) * mult)) + max(0, int(header_headroom_bytes))
        floor_b = min(req, max(1, int(min_floor_bytes)))
        est = max(floor_b, min(req, raw_est))
        return {
            'estimated_bytes': est,
            'requested_bytes': req,
            'basis': 'adaptive_endpoint_measured_spike' if overrun_seen else 'adaptive_endpoint_measured',
            'sample_count': n,
            'p95_actual_bytes': p95,
            'max_actual_bytes': mx,
            'overrun_seen': overrun_seen,
        }

    def reserve_budget(
        self,
        producer,
        bytes_est,
        *,
        priority='normal',
        now_ms=None,
        ttl_ms=DEFAULT_RESERVATION_TTL_MS,
        endpoint=None,
        note=None,
        collector_v4_path=None,
        v4_summary=None,
        require_collector=None,
        collector_stale_ms=DEFAULT_COLLECTOR_STALE_MS,
        peer_ledger_paths=None,
        max_inflight=None,
        max_inflight_per_producer=None,
        max_failed_bytes_24h=None,
        adaptive_estimate=True,
    ):
        """Atomically reserve rolling 24h application budget across all local producers.

        Uses SQLite `BEGIN IMMEDIATE` + WAL + `busy_timeout` on `bandwidth_ledger.sqlite3`
        (`budget_reservations` table shared directly with Rust `collector-plugin`).
        Enforces configured soft/hard/reserve bounds, reclaims leaked/crashed reservations
        on TTL expiry, enforces <=30-day retention, and fails closed for ordinary traffic
        when Collector accounting is missing/stale while preserving the dedicated critical
        protection reserve. When ``adaptive_estimate=True`` and ``endpoint`` has sufficient
        measured rolling-24h history, caps static over-reservations conservatively without
        exceeding the caller's ``bytes_est``.
        """
        prod = str(producer or 'other').lower()
        if prod not in _BUDGET_PRODUCERS:
            raise ValueError(f'invalid budget producer: {producer!r}')
        prio = str(priority or 'normal').lower()
        if prio not in _BUDGET_PRIORITIES:
            raise ValueError(f'invalid budget priority: {priority!r}')
        requested_est = _measured_bytes(bytes_est, 'bytes_est')
        if not requested_est:
            raise ValueError('bytes_est must be positive')
        est = requested_est
        est_basis = 'caller_requested_disabled' if not adaptive_estimate else 'caller_requested_no_endpoint'
        ttl = _measured_bytes(ttl_ms, 'ttl_ms')
        if not ttl:
            raise ValueError('ttl_ms must be positive')
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        since = now - DAY_MS
        try:
            self.flush_buffered(ts_ms=now)
        except Exception:
            pass

        eff_v4_path = collector_v4_path if collector_v4_path is not None else self.collector_v4_path
        eff_req_v4 = bool(require_collector) if require_collector is not None else (
            eff_v4_path is not None or v4_summary is not None
        )
        eff_peers = peer_ledger_paths if peer_ledger_paths is not None else self.peer_ledger_paths
        peer_info = self._read_peer_ledgers_24h(eff_peers, since_ms=since, now_ms=now) if eff_peers else {
            'events_bytes': 0, 'failed_bytes': 0, 'protocol_overhead_bytes': 0,
            'active_reserved_bytes': 0, 'active_protective_bytes': 0, 'seen_dedup_keys': set(),
        }
        eff_max_inf = self.max_inflight if max_inflight is None else max(1, int(max_inflight))
        eff_max_inf_prod = (
            self.max_inflight_per_producer
            if max_inflight_per_producer is None
            else max(1, int(max_inflight_per_producer))
        )
        eff_max_fail = self.max_failed_bytes_24h if max_failed_bytes_24h is None else _measured_bytes(
            max_failed_bytes_24h, 'max_failed_bytes_24h'
        )
        protective = prio in ('critical', 'emergency')

        conn = self._open()
        try:
            conn.execute('BEGIN IMMEDIATE')
            # The Collector journals bytes before reconciling its shared reservation.
            # Read after taking the shared writer lock so dispatch sees the charge,
            # the reservation, or both, instead of missing a just-reconciled transfer.
            v4_info = self._read_collector_24h(
                eff_v4_path, now_ms=now, window_ms=DAY_MS, stale_ms=collector_stale_ms, v4_summary=v4_summary,
            ) if (eff_req_v4 or eff_v4_path is not None or v4_summary is not None) else {
                'ok': True, 'rx_bytes': 0, 'tx_bytes': 0, 'total_bytes': 0, 'failed_bytes': 0,
                'reason': 'collector_not_required', 'latest_activity_ms': now,
            }
            reclaimed = self.expire_stale_reservations(now_ms=now, conn=conn)
            if self._last_retention_prune_ms == 0 or (now - self._last_retention_prune_ms) >= 3_600_000:
                self.prune_retention(now_ms=now, conn=conn)
                self._last_retention_prune_ms = now
            if adaptive_estimate and endpoint:
                est_info = self.estimate_reservation_bytes(
                    prod, endpoint, requested_est, now_ms=now, conn=conn
                )
                est = int(est_info['estimated_bytes'])
                est_basis = str(est_info['basis'])

            inf_row = conn.execute(
                "SELECT COUNT(*), SUM(CASE WHEN producer=? THEN 1 ELSE 0 END), "
                "COALESCE(SUM(reserved_bytes),0), "
                "COALESCE(SUM(CASE WHEN priority IN ('critical','emergency') THEN reserved_bytes ELSE 0 END),0) "
                "FROM budget_reservations WHERE status='active' AND expires_ms > ?",
                (prod, now),
            ).fetchone()
            active_cnt = int(inf_row[0] or 0)
            active_prod_cnt = int(inf_row[1] or 0)
            active_res_b = int(inf_row[2] or 0) + peer_info['active_reserved_bytes']
            active_prot_b = int(inf_row[3] or 0) + peer_info['active_protective_bytes']

            if active_cnt >= eff_max_inf:
                conn.rollback()
                raise BudgetRestrictedError(
                    f'application_budget_restricted:inflight_limit:{active_cnt}>={eff_max_inf}',
                    checkpoint_state='inflight_limited',
                    reason='inflight_limit',
                    producer=prod,
                    priority=prio,
                )
            if active_prod_cnt >= eff_max_inf_prod:
                conn.rollback()
                raise BudgetRestrictedError(
                    f'application_budget_restricted:producer_inflight_limit:{prod}:{active_prod_cnt}>={eff_max_inf_prod}',
                    checkpoint_state='inflight_limited',
                    reason='producer_inflight_limit',
                    producer=prod,
                    priority=prio,
                )

            ev_row = conn.execute(
                "SELECT COALESCE(SUM(COALESCE(bytes_rx,0)+COALESCE(bytes_tx,0)),0), "
                "COALESCE(SUM(COALESCE(failed_bytes,0)),0) "
                "FROM bandwidth_events WHERE source='native' AND bytes_basis='measured' AND ts_ms BETWEEN ? AND ?",
                (since, now),
            ).fetchone()
            local_ev_b = int(ev_row[0] or 0)
            local_ev_fail_b = int(ev_row[1] or 0)

            rec_row = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN recorded_in_events=0 AND producer!='collector' THEN COALESCE(actual_bytes,0) ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN recorded_in_events=0 THEN failed_bytes ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN priority IN ('critical','emergency') AND producer!='collector' THEN COALESCE(actual_bytes,0) ELSE 0 END),0) "
                "FROM budget_reservations WHERE status='reconciled' AND COALESCE(reconciled_ms, created_ms) BETWEEN ? AND ?",
                (since, now),
            ).fetchone()
            reconciled_unlogged_b = int(rec_row[0] or 0)
            reconciled_fail_b = int(rec_row[1] or 0)
            local_prot_completed_b = int(rec_row[2] or 0)

            total_failed_24h = (
                local_ev_fail_b
                + reconciled_fail_b
                + peer_info['failed_bytes']
                + int(v4_info['failed_bytes'] or 0)
            )
            if not protective and eff_max_fail is not None and total_failed_24h >= eff_max_fail:
                conn.rollback()
                raise BudgetRestrictedError(
                    f'application_budget_restricted:failure_budget_exhausted:{total_failed_24h}>={eff_max_fail}',
                    checkpoint_state='failure_restricted',
                    reason='failure_budget_exhausted',
                    producer=prod,
                    priority=prio,
                    projected_bytes=total_failed_24h,
                    limit_bytes=eff_max_fail,
                )

            non_collector_24h = local_ev_b + reconciled_unlogged_b + peer_info['events_bytes']

            if eff_req_v4 and not v4_info['ok']:
                # Fail closed for normal traffic when Collector accounting is missing or stale;
                # preserve dedicated critical protection reserve for open-position protection.
                if not protective:
                    conn.rollback()
                    raise BudgetRestrictedError(
                        f"application_budget_restricted:unknown:{v4_info['reason']}",
                        checkpoint_state='unknown',
                        reason=str(v4_info['reason'] or 'collector_missing_or_stale'),
                        producer=prod,
                        priority=prio,
                        projected_bytes=non_collector_24h + active_res_b + est,
                        limit_bytes=self.soft_bytes,
                    )
                prot_projected = local_prot_completed_b + active_prot_b + est
                prot_limit = self.core_reserve_bytes
                local_projected = non_collector_24h + active_res_b + est
                if prot_projected > prot_limit or local_projected > self.hard_bytes:
                    conn.rollback()
                    raise BudgetRestrictedError(
                        f'application_budget_restricted:unknown_protective_reserve_exhausted:{prot_projected}>{prot_limit}',
                        checkpoint_state='hard_exceeded',
                        reason='protective_reserve_exhausted_under_unknown_collector',
                        producer=prod,
                        priority=prio,
                        projected_bytes=prot_projected,
                        limit_bytes=prot_limit,
                    )
                used_before = non_collector_24h + active_res_b
                projected = local_projected
                cp_state = 'unknown'
                collector_status = str(v4_info['reason'] or 'unavailable')
            else:
                v4_bytes = int(v4_info['total_bytes'] or 0)
                used_before = non_collector_24h + v4_bytes + active_res_b
                projected = used_before + est
                cp_state = (
                    'hard_exceeded' if used_before >= self.hard_bytes else
                    'soft_exceeded' if used_before >= self.soft_bytes else
                    'below_soft_checkpoint'
                )
                collector_status = 'fresh' if eff_req_v4 else 'standalone'
                if not protective:
                    normal_limit = min(self.soft_bytes, self.hard_bytes - self.core_reserve_bytes)
                    if used_before >= normal_limit or projected > normal_limit:
                        conn.rollback()
                        raise BudgetRestrictedError(
                            f'application_budget_restricted:{cp_state if cp_state != "below_soft_checkpoint" else "soft_exceeded"}:projected={projected}>soft={normal_limit}',
                            checkpoint_state=('hard_exceeded' if used_before >= self.hard_bytes else 'soft_exceeded'),
                            reason='soft_budget_exceeded',
                            producer=prod,
                            priority=prio,
                            projected_bytes=projected,
                            limit_bytes=normal_limit,
                        )
                else:
                    if used_before >= self.hard_bytes or projected > self.hard_bytes:
                        conn.rollback()
                        raise BudgetRestrictedError(
                            f'application_budget_restricted:hard_exceeded:projected={projected}>hard={self.hard_bytes}',
                            checkpoint_state='hard_exceeded',
                            reason='hard_budget_exceeded',
                            producer=prod,
                            priority=prio,
                            projected_bytes=projected,
                            limit_bytes=self.hard_bytes,
                        )

            res_id = f'res-{prod}-{uuid.uuid4().hex[:16]}'
            expires_ms = now + ttl
            conn.execute(
                """
                INSERT INTO budget_reservations (
                    reservation_id, producer, priority, reserved_bytes, actual_bytes,
                    actual_rx_bytes, actual_tx_bytes, failed_bytes, protocol_overhead_bytes,
                    created_ms, expires_ms, reconciled_ms, status, recorded_in_events,
                    endpoint, pid, note
                ) VALUES (?, ?, ?, ?, NULL, NULL, NULL, 0, 0, ?, ?, NULL, 'active', 0, ?, ?, ?)
                """,
                (res_id, prod, prio, est, now, expires_ms, endpoint, os.getpid(), note),
            )
            conn.commit()
            return {
                'reservation_id': res_id,
                'producer': prod,
                'priority': prio,
                'reserved_bytes': est,
                'requested_bytes': requested_est,
                'estimate_basis': est_basis,
                'created_ms': now,
                'expires_ms': expires_ms,
                'reclaimed_expired_count': reclaimed,
                'used_before_bytes': used_before,
                'projected_bytes': projected,
                'soft_bytes': self.soft_bytes,
                'hard_bytes': self.hard_bytes,
                'core_reserve_bytes': self.core_reserve_bytes,
                'checkpoint_state': cp_state,
                'collector_status': collector_status,
            }
        finally:
            conn.close()

    def reconcile_reservation(
        self,
        reservation_id,
        *,
        bytes_rx=None,
        bytes_tx=None,
        actual_bytes=None,
        failed=False,
        protocol_overhead_bytes=0,
        now_ms=None,
        record_event=True,
        already_recorded_in_events=False,
        transport='rest',
        component=None,
        symbol=None,
        endpoint=None,
        http_status=None,
        request_weight=None,
        error_kind=None,
        note=None,
        release_only=False,
        run_id=None,
    ):
        """Atomically reconcile an active (or recently expired) reservation with actual measured bytes."""
        if not reservation_id:
            raise ValueError('reservation_id required')
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        rx_b = _measured_bytes(bytes_rx, 'bytes_rx')
        tx_b = _measured_bytes(bytes_tx, 'bytes_tx')
        act_b = _measured_bytes(actual_bytes, 'actual_bytes')
        proto_oh = _measured_bytes(protocol_overhead_bytes, 'protocol_overhead_bytes') or 0
        if release_only:
            eff_actual = 0
            eff_rx = None
            eff_tx = None
        else:
            if act_b is not None:
                eff_actual = act_b
                eff_rx = rx_b if rx_b is not None else (act_b - (tx_b or 0) if act_b >= (tx_b or 0) else act_b)
                eff_tx = tx_b
            else:
                eff_rx = rx_b
                eff_tx = tx_b
                eff_actual = (rx_b or 0) + (tx_b or 0)
        eff_failed = eff_actual if (failed and not release_only) else 0
        eff_tr = transport if transport in _TRANSPORT_SCOPES else 'unknown'

        conn = self._open()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT producer, priority, reserved_bytes, status, endpoint, note '
                'FROM budget_reservations WHERE reservation_id=?',
                (str(reservation_id),),
            ).fetchone()
            if row is None:
                conn.rollback()
                return {'status': 'unknown_reservation', 'reservation_id': str(reservation_id)}
            prod, prio, res_b, prev_status, orig_ep, orig_note = row
            if prev_status in ('reconciled', 'released'):
                conn.commit()
                return {
                    'status': 'already_reconciled',
                    'reservation_id': str(reservation_id),
                    'prior_status': prev_status,
                }
            new_status = 'released' if release_only else 'reconciled'
            should_insert_event = bool(
                not release_only
                and record_event
                and not already_recorded_in_events
                and prod != 'collector'
                and (eff_rx is not None or eff_tx is not None or eff_actual > 0)
            )
            recorded_flag = 1 if (should_insert_event or already_recorded_in_events or prod == 'collector') else 0
            conn.execute(
                """
                UPDATE budget_reservations
                SET status=?, actual_bytes=?, actual_rx_bytes=?, actual_tx_bytes=?,
                    failed_bytes=?, protocol_overhead_bytes=?, reconciled_ms=?,
                    recorded_in_events=?, note=COALESCE(?, note)
                WHERE reservation_id=?
                """,
                (
                    new_status, eff_actual, eff_rx, eff_tx, eff_failed, proto_oh,
                    now, recorded_flag, note, str(reservation_id),
                ),
            )
            if should_insert_event:
                dkey = f'res:{reservation_id}'
                dir_scope = (
                    'rx_tx' if (eff_rx is not None and eff_tx is not None) else
                    ('rx' if eff_rx is not None else ('tx' if eff_tx is not None else 'unknown'))
                )
                http_i = int(http_status) if (type(http_status) is int and not isinstance(http_status, bool)) else None
                req_w = int(request_weight) if (type(request_weight) is int and not isinstance(request_weight, bool) and request_weight >= 0) else None
                err_s = str(error_kind)[:120] if error_kind else ('failed_transfer' if failed else None)
                conn.execute(
                    """
                    INSERT INTO bandwidth_events (
                        ts_ms, day_utc, source, run_id, dedup_key, bytes_rx, bytes_tx,
                        bytes_basis, transport, direction_scope, window_ms, note,
                        component, symbol, endpoint, attempts, responses,
                        http_status, request_weight, error_kind, failed_bytes, protocol_overhead_bytes
                    ) VALUES (?, ?, 'native', ?, ?, ?, ?, 'measured', ?, ?, NULL, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dedup_key) DO UPDATE SET
                        bytes_rx=COALESCE(excluded.bytes_rx, bandwidth_events.bytes_rx),
                        bytes_tx=COALESCE(excluded.bytes_tx, bandwidth_events.bytes_tx),
                        failed_bytes=COALESCE(excluded.failed_bytes, bandwidth_events.failed_bytes),
                        protocol_overhead_bytes=COALESCE(excluded.protocol_overhead_bytes, bandwidth_events.protocol_overhead_bytes),
                        http_status=COALESCE(excluded.http_status, bandwidth_events.http_status),
                        error_kind=COALESCE(excluded.error_kind, bandwidth_events.error_kind)
                    """,
                    (
                        now, _utc_day(now), run_id, dkey, eff_rx, eff_tx, eff_tr, dir_scope,
                        note or orig_note or f'{prod}_reconciled',
                        component or prod, symbol, endpoint or orig_ep,
                        (1 if http_i is not None else 0),
                        http_i, req_w, err_s, eff_failed, proto_oh,
                    ),
                )
            conn.commit()
            return {
                'status': new_status,
                'reservation_id': str(reservation_id),
                'producer': prod,
                'priority': prio,
                'reserved_bytes': int(res_b),
                'actual_bytes': eff_actual,
                'over_reserved_bytes': max(0, int(res_b) - eff_actual),
                'overrun_bytes': max(0, eff_actual - int(res_b)),
                'estimate_ratio': (round(int(res_b) / eff_actual, 3) if eff_actual > 0 else None),
                'failed_bytes': eff_failed,
                'protocol_overhead_bytes': proto_oh,
                'recorded_in_events': bool(recorded_flag),
                'reconciled_ms': now,
            }
        finally:
            conn.close()

    def budget_snapshot(
        self,
        *,
        now_ms=None,
        collector_v4_path=None,
        v4_summary=None,
        require_collector=None,
        collector_stale_ms=DEFAULT_COLLECTOR_STALE_MS,
        peer_ledger_paths=None,
        os_wire_sample=None,
    ):
        """Return a non-mutating cross-producer rolling 24h budget & resource snapshot."""
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        since = now - DAY_MS
        try:
            self.flush_buffered(ts_ms=now)
        except Exception:
            pass
        eff_v4_path = collector_v4_path if collector_v4_path is not None else self.collector_v4_path
        eff_req_v4 = bool(require_collector) if require_collector is not None else (
            eff_v4_path is not None or v4_summary is not None
        )
        v4_info = self._read_collector_24h(
            eff_v4_path, now_ms=now, window_ms=DAY_MS, stale_ms=collector_stale_ms, v4_summary=v4_summary,
        ) if (eff_req_v4 or eff_v4_path is not None or v4_summary is not None) else {
            'ok': True, 'rx_bytes': 0, 'tx_bytes': 0, 'total_bytes': 0, 'failed_bytes': 0,
            'reason': 'collector_not_required', 'latest_activity_ms': now,
        }
        eff_peers = peer_ledger_paths if peer_ledger_paths is not None else self.peer_ledger_paths
        peer_info = self._read_peer_ledgers_24h(eff_peers, since_ms=since, now_ms=now) if eff_peers else {
            'events_bytes': 0, 'failed_bytes': 0, 'protocol_overhead_bytes': 0,
            'active_reserved_bytes': 0, 'active_protective_bytes': 0, 'seen_dedup_keys': set(),
        }
        conn = self._open()
        try:
            ev_row = conn.execute(
                "SELECT COALESCE(SUM(COALESCE(bytes_rx,0)),0), COALESCE(SUM(COALESCE(bytes_tx,0)),0), "
                "COALESCE(SUM(COALESCE(failed_bytes,0)),0), COALESCE(SUM(COALESCE(protocol_overhead_bytes,0)),0) "
                "FROM bandwidth_events WHERE source='native' AND bytes_basis='measured' AND ts_ms BETWEEN ? AND ?",
                (since, now),
            ).fetchone()
            rec_row = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN status='active' AND expires_ms > ? THEN reserved_bytes ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN status='active' AND expires_ms > ? THEN 1 ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN status='reconciled' AND recorded_in_events=0 AND producer!='collector' AND COALESCE(reconciled_ms, created_ms) BETWEEN ? AND ? THEN COALESCE(actual_bytes,0) ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN status='reconciled' AND recorded_in_events=0 AND COALESCE(reconciled_ms, created_ms) BETWEEN ? AND ? THEN failed_bytes ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN status='reconciled' AND recorded_in_events=0 AND COALESCE(reconciled_ms, created_ms) BETWEEN ? AND ? THEN protocol_overhead_bytes ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN status='expired' AND COALESCE(reconciled_ms, expires_ms) BETWEEN ? AND ? THEN 1 ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN status='reconciled' AND COALESCE(reconciled_ms, created_ms) BETWEEN ? AND ? THEN reserved_bytes ELSE 0 END),0), "
                "COALESCE(SUM(CASE WHEN status='reconciled' AND COALESCE(reconciled_ms, created_ms) BETWEEN ? AND ? THEN COALESCE(actual_bytes,0) ELSE 0 END),0) "
                "FROM budget_reservations",
                (now, now, since, now, since, now, since, now, since, now, since, now, since, now),
            ).fetchone()
            by_prod_active = {}
            for p_name, cnt_p, b_p in conn.execute(
                "SELECT producer, COUNT(*), COALESCE(SUM(reserved_bytes),0) "
                "FROM budget_reservations WHERE status='active' AND expires_ms > ? GROUP BY producer",
                (now,),
            ).fetchall():
                by_prod_active[str(p_name)] = {'count': int(cnt_p), 'reserved_bytes': int(b_p)}
            llm_row = conn.execute(
                "SELECT COUNT(*), SUM(COALESCE(prompt_tokens,0)), SUM(COALESCE(completion_tokens,0)), "
                "SUM(COALESCE(estimated_usd,0.0)), SUM(CASE WHEN prompt_tokens IS NOT NULL THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN estimated_usd IS NOT NULL THEN 1 ELSE 0 END) "
                "FROM llm_telemetry WHERE ts_ms BETWEEN ? AND ?",
                (since, now),
            ).fetchone()
        finally:
            conn.close()

        native_rx = int(ev_row[0] or 0)
        native_tx = int(ev_row[1] or 0)
        local_ev_b = native_rx + native_tx
        reconciled_unlogged_b = int(rec_row[2] or 0)
        active_res_b = int(rec_row[0] or 0) + peer_info['active_reserved_bytes']
        active_cnt = int(rec_row[1] or 0)
        expired_24h = int(rec_row[5] or 0)
        reconciled_res_24h = int(rec_row[6] or 0)
        reconciled_act_24h = int(rec_row[7] or 0)
        over_res_ratio = (
            round(reconciled_res_24h / reconciled_act_24h, 3) if reconciled_act_24h > 0 else None
        )
        failed_24h = int(ev_row[2] or 0) + int(rec_row[3] or 0) + peer_info['failed_bytes'] + int(v4_info['failed_bytes'] or 0)
        proto_oh_24h = int(ev_row[3] or 0) + int(rec_row[4] or 0) + peer_info['protocol_overhead_bytes']
        v4_b = int(v4_info['total_bytes'] or 0) if v4_info['ok'] else None
        non_collector_24h = local_ev_b + reconciled_unlogged_b + peer_info['events_bytes']
        measured_total = non_collector_24h + (v4_b or 0)
        projected_total = measured_total + active_res_b
        normal_limit = min(self.soft_bytes, self.hard_bytes - self.core_reserve_bytes)

        if eff_req_v4 and not v4_info['ok']:
            cp_state = 'unknown'
            rem_normal = 0
            rem_critical = max(0, self.core_reserve_bytes - peer_info['active_protective_bytes'])
        else:
            cp_state = (
                'hard_exceeded' if projected_total >= self.hard_bytes else
                'soft_exceeded' if projected_total >= normal_limit else
                'below_soft_checkpoint'
            )
            rem_normal = max(0, normal_limit - projected_total)
            rem_critical = max(0, self.hard_bytes - projected_total)

        wire_obj = (
            dict(os_wire_sample)
            if isinstance(os_wire_sample, dict) and os_wire_sample.get('status') in ('measured', 'unavailable')
            else {
                'status': 'unavailable', 'rx_bytes': None, 'tx_bytes': None, 'total_bytes': None,
                'reason': 'no_os_wire_sample_supplied', 'wire_compliance_established_by_app_payload': False,
            }
        )
        return {
            'now_ms': now,
            'window_ms': DAY_MS,
            'application_checkpoint_state': cp_state,
            'soft_bytes': self.soft_bytes,
            'hard_bytes': self.hard_bytes,
            'core_reserve_bytes': self.core_reserve_bytes,
            'daily_target_bytes': DEFAULT_DAILY_TARGET_BYTES,
            'collector_accounting_ok': bool(v4_info['ok']),
            'collector_accounting_reason': v4_info['reason'],
            'collector_bytes_24h': v4_b,
            'native_local_bytes_24h': local_ev_b + reconciled_unlogged_b,
            'peer_ledger_bytes_24h': peer_info['events_bytes'],
            'measured_app_payload_bytes_24h': measured_total,
            'active_reserved_bytes': active_res_b,
            'projected_app_bytes_24h': projected_total,
            'remaining_normal_bytes': rem_normal,
            'remaining_critical_bytes': rem_critical,
            'active_inflight_count': active_cnt,
            'active_inflight_by_producer': by_prod_active,
            'expired_reservations_24h': expired_24h,
            'reconciled_reserved_bytes_24h': reconciled_res_24h,
            'reconciled_actual_bytes_24h': reconciled_act_24h,
            'over_reservation_ratio_24h': over_res_ratio,
            'failed_bytes_24h': failed_24h,
            'protocol_overhead_bytes_24h': proto_oh_24h,
            'provider_llm_telemetry': {
                'calls': int(llm_row[0] or 0),
                'prompt_tokens_total': int(llm_row[1]) if llm_row[4] else None,
                'completion_tokens_total': int(llm_row[2]) if llm_row[4] else None,
                'measured_usd_total': round(float(llm_row[3]), 8) if llm_row[5] else None,
                'separate_from_app_payload': True,
            },
            'os_wire_bytes': wire_obj,
            'wire_cap_compliance_proven_by_app_payload': False,
            'retention_days': self.retention_days,
        }


BandwidthLedger = DailyBandwidthLedger


class ApplicationTransferBudget:
    """Persist capped application transfers before dispatch across local processes.

    Every reservation charges its upper bound until a measured completion. A
    process crash leaves the upper bound charged for the rolling window plus a
    conservative in-flight margin. This ledger is a partition, never a wire meter.
    """

    def __init__(self, path, *, soft_bytes, hard_bytes):
        if not 0 < soft_bytes < hard_bytes:
            raise ValueError('invalid application transfer partition')
        self.path = Path(path)
        self.soft_bytes = soft_bytes
        self.hard_bytes = hard_bytes
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS app_transfers ('
                         'id INTEGER PRIMARY KEY, charged_ms INTEGER NOT NULL, '
                         'bytes INTEGER NOT NULL CHECK(bytes >= 0), complete INTEGER NOT NULL)')
            conn.execute('CREATE INDEX IF NOT EXISTS app_transfers_clock ON app_transfers(charged_ms)')

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as conn, conn:
            yield conn

    def reserve(self, amount, *, priority='normal', now_ms=None, remaining_normal=None, sampled_ms=None):
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        amount = _measured_bytes(amount, 'request reservation')
        if not amount:
            raise ValueError('request reservation must be positive')
        protective = priority in ('critical', 'emergency')
        limit = self.hard_bytes if protective else self.soft_bytes
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM app_transfers WHERE charged_ms < ?', (now - DAY_MS - 3_600_000,))
            used, since_sample = conn.execute(
                'SELECT COALESCE(SUM(bytes),0), COALESCE(SUM(CASE WHEN complete=0 OR charged_ms >= ? THEN bytes END),0) '
                'FROM app_transfers WHERE charged_ms >= ? OR (complete=0 AND charged_ms >= ?)',
                (sampled_ms if sampled_ms is not None else now, now - DAY_MS, now - DAY_MS - 3_600_000),
            ).fetchone()
            if used + amount > limit or (not protective and remaining_normal is not None
                                         and since_sample + amount > remaining_normal):
                raise RuntimeError('application_budget_restricted:transfer_reservation')
            return conn.execute('INSERT INTO app_transfers(charged_ms,bytes,complete) VALUES(?,?,0)',
                                (now, amount)).lastrowid

    def finish(self, reservation, charged, *, now_ms=None):
        now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
        charged = _measured_bytes(charged, 'completed transfer size')
        if charged is None:
            return
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT bytes, complete FROM app_transfers WHERE id=?', (reservation,)).fetchone()
            if row is None or row[1] or charged > row[0]:
                raise ValueError('invalid transfer completion')
            conn.execute('UPDATE app_transfers SET charged_ms=max(charged_ms,?),bytes=?,complete=1 WHERE id=?',
                         (now, charged, reservation))


def unified_resource_summary(
    *,
    ledger_paths,
    native_json_summary=None,
    v4_summary=None,
    window_ms=DAY_MS,
    now_ms=None,
    daily_target_bytes=DEFAULT_DAILY_TARGET_BYTES,
    snapshot_sources=False,
    os_wire_sample=None,
):
    """Deduplicated unified bandwidth & LLM telemetry summary across SQLite ledgers (WP4.3/WP5.2).

    Merges rows across multiple DailyBandwidthLedger files (e.g. `c05/bandwidth_ledger.sqlite3`
    and `state/bandwidth_ledger.sqlite3`) without double-counting shared `dedup_key`s, breaks down
    by transport/component/symbol/endpoint, reconciles native JSON vs SQLite totals, and keeps
    unmeasured wire/TLS/TCP overhead and unavailable host provider tokens strictly explicit.
    """
    now = int(time.time() * 1000) if now_ms is None else _ms(now_ms, 'now_ms')
    if type(window_ms) is not int or window_ms < 0:
        raise ValueError('invalid window_ms')
    since = now - window_ms

    seen_bw_keys = set()
    seen_llm_keys = set()
    native_rest_rx = 0
    native_rest_tx = 0
    native_rest_tx_measured = False
    native_ws_rx = 0
    native_ws_tx = 0
    native_ws_tx_measured = False
    native_unknown_rx = 0
    native_unknown_tx = None
    native_rx_present = False
    native_direction_gaps = set()
    v4_stored_rx = None
    v4_stored_tx = None
    llm_bytes_total = None
    failed_bytes_total = 0
    protocol_overhead_total = 0
    active_reserved_total = 0
    active_reservations_count = 0
    seen_res_ids = set()

    by_component = {}
    by_symbol = {}
    by_endpoint = {}
    by_source_transport = {}
    ledgers_read = []

    llm_calls = 0
    llm_errors = 0
    llm_prompt_tok = 0
    llm_comp_tok = 0
    llm_cached_tok = 0
    llm_reasoning_tok = 0
    llm_usd = 0.0
    llm_measured_calls = 0
    llm_prompt_present = False
    llm_comp_present = False
    llm_cached_present = False
    llm_reasoning_present = False
    llm_measured_usd_present = False
    llm_legacy_usd = 0.0
    llm_legacy_present = False
    llm_input_bytes = 0
    llm_output_bytes = 0
    llm_usage_sources = {}

    seen_ledgers = set()
    for raw_p in (ledger_paths or ()):
        if not raw_p:
            continue
        p = Path(raw_p)
        resolved = p.resolve()
        if resolved in seen_ledgers or not p.is_file():
            continue
        seen_ledgers.add(resolved)
        ledgers_read.append(str(p))
        with ExitStack() as stack:
            read_path = stack.enter_context(stable_snapshot(p)) if snapshot_sources else p
            conn = stack.enter_context(read_only(read_path))
            cols = {r[1] for r in conn.execute('PRAGMA table_info(bandwidth_events)').fetchall()}
            sel_cols = ['id', 'ts_ms', 'source', 'run_id', 'dedup_key', 'bytes_rx', 'bytes_tx', 'bytes_basis', 'transport', 'note']
            for opt in ('component', 'symbol', 'endpoint', 'attempts', 'responses', 'direction_scope', 'failed_bytes', 'protocol_overhead_bytes'):
                if opt in cols:
                    sel_cols.append(opt)
            for row in conn.execute(
                f"SELECT {', '.join(sel_cols)} FROM bandwidth_events WHERE ts_ms >= ? AND ts_ms <= ?",
                (since, now),
            ).fetchall():
                d = dict(row)
                if d.get('bytes_basis') != 'measured':
                    continue
                dk = d.get('dedup_key')
                uniq = ('dk', d['source'], dk) if dk else ('row', str(resolved), d['id'])
                if uniq in seen_bw_keys:
                    continue
                seen_bw_keys.add(uniq)
                src = str(d['source'])
                tr = str(d.get('transport') or 'unknown')
                rx = int(d['bytes_rx']) if d.get('bytes_rx') is not None else 0
                tx = int(d['bytes_tx']) if d.get('bytes_tx') is not None else None
                oh = int(d['protocol_overhead_bytes']) if d.get('protocol_overhead_bytes') is not None else 0
                est_transport_rx = rx + oh
                measured_wire_rx = int(d['wire_bytes_rx']) if d.get('wire_bytes_rx') is not None else None
                comp = str(d.get('component') or ('c05_ws' if tr == 'ws' else (d.get('run_id') or src)))
                sym = d.get('symbol')
                ep = d.get('endpoint')

                st_slot = by_source_transport.setdefault(f'{src}:{tr}', {
                    'events': 0, 'rx_bytes': 0, 'estimated_transport_bytes_rx': 0, 'measured_wire_bytes_rx': None,
                    'tx_bytes': None, 'estimated_transport_bytes_tx': None,
                })
                st_slot['events'] += 1
                st_slot['rx_bytes'] += rx
                st_slot['estimated_transport_bytes_rx'] += est_transport_rx
                if measured_wire_rx is not None:
                    st_slot['measured_wire_bytes_rx'] = (st_slot['measured_wire_bytes_rx'] or 0) + measured_wire_rx
                if tx is not None:
                    st_slot['tx_bytes'] = (st_slot['tx_bytes'] or 0) + tx
                    st_slot['estimated_transport_bytes_tx'] = (st_slot['estimated_transport_bytes_tx'] or 0) + tx

                c_slot = by_component.setdefault(comp, {'events': 0, 'rx_bytes': 0, 'tx_bytes': None})
                c_slot['events'] += 1
                c_slot['rx_bytes'] += rx
                if tx is not None:
                    c_slot['tx_bytes'] = (c_slot['tx_bytes'] or 0) + tx

                if sym:
                    s_slot = by_symbol.setdefault(str(sym), {'events': 0, 'rx_bytes': 0, 'tx_bytes': None})
                    s_slot['events'] += 1
                    s_slot['rx_bytes'] += rx
                    if tx is not None:
                        s_slot['tx_bytes'] = (s_slot['tx_bytes'] or 0) + tx
                if ep:
                    e_slot = by_endpoint.setdefault(str(ep), {'events': 0, 'rx_bytes': 0, 'tx_bytes': None})
                    e_slot['events'] += 1
                    e_slot['rx_bytes'] += rx
                    if tx is not None:
                        e_slot['tx_bytes'] = (e_slot['tx_bytes'] or 0) + tx

                if src == 'native':
                    native_rx_present |= d.get('bytes_rx') is not None
                    if d.get('bytes_rx') is None and d.get('direction_scope') != 'tx':
                        native_direction_gaps.add(f'{tr}:rx')
                    if tx is None and d.get('direction_scope') != 'rx':
                        native_direction_gaps.add(f'{tr}:tx')
                    if tr == 'rest':
                        native_rest_rx += rx
                        if tx is not None:
                            native_rest_tx += tx
                            native_rest_tx_measured = True
                    elif tr == 'ws':
                        native_ws_rx += rx
                        if tx is not None:
                            native_ws_tx += tx
                            native_ws_tx_measured = True
                    else:
                        native_unknown_rx += rx
                        native_unknown_tx = _sum_optional(native_unknown_tx, tx)
                elif src == 'collector_v4':
                    v4_stored_rx = _sum_optional(v4_stored_rx, d.get('bytes_rx'))
                    v4_stored_tx = _sum_optional(v4_stored_tx, tx)
                elif src == 'llm':
                    llm_bytes_total = (llm_bytes_total or 0) + rx + (tx or 0)
                if d.get('failed_bytes') is not None:
                    failed_bytes_total += int(d['failed_bytes'])
                if d.get('protocol_overhead_bytes') is not None:
                    protocol_overhead_total += int(d['protocol_overhead_bytes'])

            tables_r = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if 'budget_reservations' in tables_r:
                for res_id, prod_r, st_r, res_b, act_b, fb_r, oh_r, rec_ev, exp_ms, rec_ms, cr_ms in conn.execute(
                    'SELECT reservation_id, producer, status, reserved_bytes, actual_bytes, '
                    'failed_bytes, protocol_overhead_bytes, recorded_in_events, expires_ms, reconciled_ms, created_ms '
                    'FROM budget_reservations'
                ).fetchall():
                    if res_id in seen_res_ids:
                        continue
                    seen_res_ids.add(res_id)
                    if st_r == 'active' and int(exp_ms or 0) > now:
                        active_reserved_total += int(res_b or 0)
                        active_reservations_count += 1
                    elif st_r == 'reconciled' and not rec_ev:
                        eff_ts = int(rec_ms if rec_ms is not None else cr_ms)
                        if since <= eff_ts <= now:
                            failed_bytes_total += int(fb_r or 0)
                            protocol_overhead_total += int(oh_r or 0)

            lcols = {r[1] for r in conn.execute('PRAGMA table_info(llm_telemetry)').fetchall()}
            lsel = ['ts_ms', 'stage', 'prompt_tokens', 'completion_tokens', 'estimated_usd', 'output_bytes', 'error']
            for opt in ('dedup_key', 'request_id', 'cached_tokens', 'reasoning_tokens', 'input_bytes', 'usage_source', 'usage_basis'):
                if opt in lcols:
                    lsel.append(opt)
            for row in conn.execute(
                f"SELECT {', '.join(lsel)} FROM llm_telemetry WHERE ts_ms >= ? AND ts_ms <= ?",
                (since, now),
            ).fetchall():
                d = dict(row)
                ldk = d.get('dedup_key') or (f"req:{d.get('request_id')}" if d.get('request_id') else None)
                luniq = ('ldk', ldk) if ldk else ('lrow', str(p), d['ts_ms'], d['stage'], d.get('output_bytes'))
                if luniq in seen_llm_keys:
                    continue
                seen_llm_keys.add(luniq)
                llm_calls += 1
                if d.get('error'):
                    llm_errors += 1
                _basis = d.get('usage_basis')
                _has_token_measure = any(
                    d.get(k) is not None
                    for k in ('prompt_tokens', 'completion_tokens', 'cached_tokens', 'reasoning_tokens')
                )
                _is_measured = (
                    _basis == 'measured_host'
                    or (_basis is None and (str(d.get('usage_source') or '').startswith('measured_host') or _has_token_measure))
                )
                if _is_measured:
                    llm_measured_calls += 1
                    if d.get('prompt_tokens') is not None:
                        llm_prompt_tok += int(d['prompt_tokens'])
                        llm_prompt_present = True
                    if d.get('completion_tokens') is not None:
                        llm_comp_tok += int(d['completion_tokens'])
                        llm_comp_present = True
                    if d.get('cached_tokens') is not None:
                        llm_cached_tok += int(d['cached_tokens'])
                        llm_cached_present = True
                    if d.get('reasoning_tokens') is not None:
                        llm_reasoning_tok += int(d['reasoning_tokens'])
                        llm_reasoning_present = True
                    if d.get('estimated_usd') is not None:
                        llm_usd += float(d['estimated_usd'])
                        llm_measured_usd_present = True
                elif d.get('estimated_usd') is not None:
                    # Legacy unverified estimate: never reported as measured cost.
                    llm_legacy_usd += float(d['estimated_usd'])
                    llm_legacy_present = True
                if d.get('input_bytes') is not None:
                    llm_input_bytes += int(d['input_bytes'])
                if d.get('output_bytes') is not None:
                    llm_output_bytes += int(d['output_bytes'])
                usrc = str(d.get('usage_source') or ('measured_host' if d.get('prompt_tokens') is not None else 'unavailable_from_openbot_host'))
                llm_usage_sources[usrc] = llm_usage_sources.get(usrc, 0) + 1

    total_native_rx = native_rest_rx + native_ws_rx + native_unknown_rx if native_rx_present else None
    total_native_tx = _sum_optional(
        native_rest_tx if native_rest_tx_measured else None,
        native_ws_tx if native_ws_tx_measured else None,
        native_unknown_tx,
    )
    v4_obj = dict(v4_summary) if v4_summary is not None else (
        {'rx_bytes': v4_stored_rx, 'tx_bytes': v4_stored_tx, 'window_ms': window_ms}
        if v4_stored_rx is not None or v4_stored_tx is not None else None
    )
    native_obj = {'bytes_rx_total': total_native_rx, 'bytes_tx_total': total_native_tx} if (
        total_native_rx is not None or total_native_tx is not None
    ) else None
    v4_failed_b = (v4_summary or {}).get('failed_bytes')
    if type(v4_failed_b) is int and v4_failed_b >= 0:
        failed_bytes_total += v4_failed_b
    combined = combined_bandwidth(
        v4_summary=v4_obj,
        native_summary=native_obj,
        llm_bytes=llm_bytes_total,
        daily_target_bytes=daily_target_bytes,
        native_window_ms=(window_ms if native_obj is not None else None),
        llm_window_ms=(window_ms if llm_bytes_total is not None else None),
        failed_bytes=failed_bytes_total,
        protocol_overhead_bytes=protocol_overhead_total,
        active_reserved_bytes=active_reserved_total,
        os_wire_sample=os_wire_sample,
    )
    reconciliation = reconcile_native_ledgers(
        native_json_summary,
        {'native_rx_bytes': native_rest_rx if 'native:rest' in by_source_transport else None,
         'native_tx_bytes': native_rest_tx if native_rest_tx_measured else None},
        scopes_match=False,
    )
    reconciliation['json_scope'] = 'single_native_client_lifetime'
    reconciliation['sqlite_scope'] = 'combined_rest_within_window'
    v4_checked = (v4_summary or {}).get('checked_ms')
    local_issues = []
    if type(v4_checked) is not int or not 0 <= now - v4_checked < 30_000:
        local_issues.append('collector_rolling_sample_missing_or_stale')
    if any(not Path(path).is_file() for path in (ledger_paths or ()) if path):
        local_issues.append('expected_local_ledger_missing')
    if native_direction_gaps:
        local_issues.append('native_transfer_directions_incomplete')
    if combined['unmeasured_directions']:
        local_issues.append('source_direction_unknown')
    if local_issues and combined['application_checkpoint_state'] == 'below_soft_checkpoint':
        combined['application_checkpoint_state'] = 'unknown'
    if local_issues:
        for key in ('remaining_headroom_bytes', 'remaining_headroom_mb', 'remaining_headroom_mib'):
            combined[key] = None
    combined.update({
        'application_coverage_issues': local_issues,
        'window_ms': window_ms,
        'since_ms': since,
        'now_ms': now,
        'ledgers_read': ledgers_read,
        'native_rest_rx_bytes': native_rest_rx,
        'native_rest_tx_bytes': (native_rest_tx if native_rest_tx_measured else None),
        'native_ws_rx_bytes': native_ws_rx,
        'native_ws_tx_bytes': (native_ws_tx if native_ws_tx_measured else None),
        'native_unknown_transport_rx_bytes': native_unknown_rx,
        'native_unknown_transport_tx_bytes': native_unknown_tx,
        'native_direction_gaps': sorted(native_direction_gaps),
        'coverage_complete': combined['coverage_complete'] and not local_issues,
        'native_tx_bytes_total': total_native_tx,
        'active_reserved_bytes': active_reserved_total,
        'active_reservations_count': active_reservations_count,
        'projected_with_reservations_bytes': combined['measured_payload_bytes'] + active_reserved_total,
        'failed_bytes_24h': failed_bytes_total,
        'protocol_overhead_bytes_24h': protocol_overhead_total,
        'by_source_transport': by_source_transport,
        'by_component': by_component,
        'by_symbol': by_symbol,
        'by_endpoint': by_endpoint,
        'collector_v4_by_endpoint': (v4_summary.get('by_endpoint') if isinstance(v4_summary, dict) else None),
        'native_reconciliation': reconciliation,
        'llm_telemetry': {
            'calls': llm_calls,
            'measured_host_calls': llm_measured_calls,
            'errors': llm_errors,
            'prompt_tokens_total': (llm_prompt_tok if llm_prompt_present else None),
            'completion_tokens_total': (llm_comp_tok if llm_comp_present else None),
            'cached_tokens_total': (llm_cached_tok if llm_cached_present else None),
            'reasoning_tokens_total': (llm_reasoning_tok if llm_reasoning_present else None),
            'measured_usd_total': (round(llm_usd, 8) if llm_measured_usd_present else None),
            'legacy_unverified_usd_total': (round(llm_legacy_usd, 8) if llm_legacy_present else None),
            'serialized_input_bytes_proxy': llm_input_bytes,
            'serialized_output_bytes_proxy': llm_output_bytes,
            'usage_sources': llm_usage_sources,
        },
    })
    return combined
