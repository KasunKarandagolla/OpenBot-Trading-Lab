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

Integration status (P02 closure): these are shared utilities. Active
runtime wiring is limited to positioning() timing in c03_acquisition and
the BoundedClient/SharedLedger transfer accounting; per-stage consumers
(C01-C05 intelligence) are deferred to P03/P05. LLM telemetry stays
explicitly unavailable (llm_bytes=None) until actual host usage data can
be obtained - no host source exists in this repository today.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import comp01_core as core

DEFAULT_DAILY_TARGET_BYTES = 150 * 1024 * 1024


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
                       native_window_ms=None, llm_window_ms=None):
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
    native_rx = None
    if native_summary:
        native_rx = _measured_bytes(
            native_summary.get('bytes_rx_total'), 'native bytes_rx_total')
        if native_rx is None and isinstance(native_summary.get('domains'), dict):
            native_rx = sum(int(v.get('bytes_rx', 0)) for v in native_summary['domains'].values())
    llm = _measured_bytes(llm_bytes, 'llm_bytes')
    parts = {'collector_v4_rx_bytes': v4_rx, 'native_rx_bytes': native_rx, 'llm_bytes': llm}
    windows = {
        'collector_v4_rx_bytes': (v4_summary or {}).get('window_ms'),
        'native_rx_bytes': native_window_ms,
        'llm_bytes': llm_window_ms,
    }
    measured = {k: v for k, v in parts.items() if v is not None}
    comparable = bool(measured) and all(windows[k] == DAY_MS for k in measured)
    total = sum(measured.values())
    return {
        **parts,
        'bytes_basis': 'measured_only_unknown_sizes_excluded',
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
