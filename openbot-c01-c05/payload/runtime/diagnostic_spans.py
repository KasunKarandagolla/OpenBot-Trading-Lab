"""WP5.1 — Concurrency-safe end-to-end task timing & wall-clock span instrumentation.

Records structured JSONL spans (`openbot-diagnostic-span-v1`) across C01, C03, C04, and C05
without double-counting overlapping concurrent work and without falsely attributing
uninstrumented host/LLM wait time to local Python execution.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

SPAN_SCHEMA = 'openbot-diagnostic-span-v1'
SUMMARY_SCHEMA = 'openbot-diagnostic-span-summary-v1'


def _now_ms() -> int:
    return int(time.time() * 1000)


class SpanRecorder:
    """Append-only thread-safe JSONL span recorder."""

    def __init__(
        self,
        path: Optional[Union[str, Path]] = None,
        *,
        run_id: Optional[str] = None,
        component: str = 'runtime',
    ):
        self.path: Optional[Path] = Path(path).resolve() if path else None
        self.run_id = run_id
        self.component = str(component or 'runtime')
        self._lock = threading.Lock()
        self.records: List[Dict[str, Any]] = []

    def record(
        self,
        phase: str,
        *,
        started_ms: int,
        ended_ms: int,
        elapsed_ms: Optional[float] = None,
        stage: Optional[str] = None,
        component: Optional[str] = None,
        symbol: Optional[str] = None,
        plan_id: Optional[str] = None,
        request_id: Optional[str] = None,
        parent_span_id: Optional[str] = None,
        span_id: Optional[str] = None,
        outcome: str = 'ok',
        error: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        s_ms = int(started_ms)
        e_ms = max(s_ms, int(ended_ms))
        el = round(float(elapsed_ms), 3) if elapsed_ms is not None else float(e_ms - s_ms)
        rec: Dict[str, Any] = {
            'schema': SPAN_SCHEMA,
            'span_id': span_id or f'sp-{uuid.uuid4().hex[:12]}',
            'parent_span_id': parent_span_id,
            'run_id': self.run_id,
            'component': str(component or self.component),
            'stage': str(stage or phase),
            'phase': str(phase),
            'symbol': symbol,
            'plan_id': plan_id,
            'request_id': request_id,
            'started_ms': s_ms,
            'ended_ms': e_ms,
            'elapsed_ms': el,
            'outcome': str(outcome or 'ok'),
            'error': (str(error)[:240] if error else None),
            'meta': (dict(meta) if isinstance(meta, dict) else None),
        }
        with self._lock:
            self.records.append(rec)
            if self.path is not None:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with self.path.open('a', encoding='utf-8', newline='\n') as fh:
                        fh.write(json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(',', ':')) + '\n')
                except OSError:
                    pass
        return rec

    @contextmanager
    def span(
        self,
        phase: str,
        *,
        stage: Optional[str] = None,
        component: Optional[str] = None,
        symbol: Optional[str] = None,
        plan_id: Optional[str] = None,
        request_id: Optional[str] = None,
        parent_span_id: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
    ):
        sid = f'sp-{uuid.uuid4().hex[:12]}'
        s_ms = _now_ms()
        t0 = time.monotonic()
        info: Dict[str, Any] = {'span_id': sid, 'outcome': 'ok', 'error': None, 'meta': dict(meta) if isinstance(meta, dict) else {}}
        try:
            yield info
        except BaseException as exc:
            info['outcome'] = 'error'
            info['error'] = f'{type(exc).__name__}: {exc}'[:240]
            raise
        finally:
            el_ms = round((time.monotonic() - t0) * 1000.0, 3)
            e_ms = max(s_ms, _now_ms())
            self.record(
                phase,
                started_ms=s_ms,
                ended_ms=e_ms,
                elapsed_ms=el_ms,
                stage=stage,
                component=component,
                symbol=symbol,
                plan_id=plan_id,
                request_id=request_id,
                parent_span_id=parent_span_id,
                span_id=sid,
                outcome=info.get('outcome') or 'ok',
                error=info.get('error'),
                meta=(info['meta'] or None),
            )


def load_spans_jsonl(path: Union[str, Path]) -> List[Dict[str, Any]]:
    p = Path(path)
    if not p.is_file():
        return []
    out: List[Dict[str, Any]] = []
    try:
        with p.open('r', encoding='utf-8', errors='replace') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and isinstance(obj.get('started_ms'), int) and isinstance(obj.get('ended_ms'), int):
                        out.append(obj)
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def merge_intervals(intervals: Iterable[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Merge overlapping or contiguous `[start_ms, end_ms]` wall-clock intervals."""
    pts = sorted((int(a), max(int(a), int(b))) for a, b in intervals)
    if not pts:
        return []
    merged: List[Tuple[int, int]] = [pts[0]]
    for a, b in pts[1:]:
        la, lb = merged[-1]
        if a <= lb:
            merged[-1] = (la, max(lb, b))
        else:
            merged.append((a, b))
    return merged


def merged_duration_ms(intervals: Iterable[Tuple[int, int]]) -> int:
    return sum(b - a for a, b in merge_intervals(intervals))


def summarize_spans(
    spans_or_paths: Union[Sequence[Dict[str, Any]], str, Path],
    *,
    total_wall_ms: Optional[int] = None,
    window_start_ms: Optional[int] = None,
    window_end_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Summarize task spans with concurrency-safe interval merging and explicit unattributed gap accounting."""
    if isinstance(spans_or_paths, (str, Path)):
        spans = load_spans_jsonl(spans_or_paths)
    else:
        spans = [dict(s) for s in (spans_or_paths or ()) if isinstance(s, dict) and s.get('started_ms') is not None and s.get('ended_ms') is not None]

    if not spans:
        eff_total = int(total_wall_ms) if total_wall_ms is not None else (
            max(0, int(window_end_ms) - int(window_start_ms))
            if (window_start_ms is not None and window_end_ms is not None) else 0
        )
        return {
            'schema': SUMMARY_SCHEMA,
            'span_count': 0,
            'error_count': 0,
            'sum_task_elapsed_ms': 0.0,
            'merged_instrumented_wall_ms': 0,
            'total_wall_ms': eff_total,
            'unattributed_external_wait_or_host_turn_ms': eff_total,
            'by_component_phase': {},
            'by_stage': {},
            'note': 'No instrumented spans recorded; unattributed time represents external wait or uninstrumented host turns.',
        }

    all_intervals: List[Tuple[int, int]] = []
    by_cp_intervals: Dict[str, List[Tuple[int, int]]] = {}
    by_cp_sum: Dict[str, float] = {}
    by_cp_count: Dict[str, int] = {}
    by_cp_errors: Dict[str, int] = {}
    by_stage_intervals: Dict[str, List[Tuple[int, int]]] = {}
    by_stage_sum: Dict[str, float] = {}
    by_stage_count: Dict[str, int] = {}

    min_s: Optional[int] = None
    max_e: Optional[int] = None
    sum_elapsed = 0.0
    errors = 0

    for sp in spans:
        s_ms = int(sp['started_ms'])
        e_ms = max(s_ms, int(sp['ended_ms']))
        el = float(sp.get('elapsed_ms')) if sp.get('elapsed_ms') is not None else float(e_ms - s_ms)
        min_s = s_ms if min_s is None else min(min_s, s_ms)
        max_e = e_ms if max_e is None else max(max_e, e_ms)
        all_intervals.append((s_ms, e_ms))
        sum_elapsed += el
        if sp.get('outcome') != 'ok' or sp.get('error'):
            errors += 1
        cp_key = f"{sp.get('component') or 'runtime'}:{sp.get('phase') or 'unknown'}"
        by_cp_intervals.setdefault(cp_key, []).append((s_ms, e_ms))
        by_cp_sum[cp_key] = round(by_cp_sum.get(cp_key, 0.0) + el, 3)
        by_cp_count[cp_key] = by_cp_count.get(cp_key, 0) + 1
        if sp.get('outcome') != 'ok' or sp.get('error'):
            by_cp_errors[cp_key] = by_cp_errors.get(cp_key, 0) + 1

        st_key = str(sp.get('stage') or sp.get('phase') or 'unknown')
        by_stage_intervals.setdefault(st_key, []).append((s_ms, e_ms))
        by_stage_sum[st_key] = round(by_stage_sum.get(st_key, 0.0) + el, 3)
        by_stage_count[st_key] = by_stage_count.get(st_key, 0) + 1

    merged_all = merged_duration_ms(all_intervals)
    eff_start = int(window_start_ms) if window_start_ms is not None else min_s
    eff_end = int(window_end_ms) if window_end_ms is not None else max_e
    eff_total_wall = int(total_wall_ms) if total_wall_ms is not None else max(merged_all, (eff_end - eff_start) if (eff_start is not None and eff_end is not None) else merged_all)
    unattributed = max(0, eff_total_wall - merged_all)

    by_cp_out: Dict[str, Any] = {}
    for k in sorted(by_cp_intervals):
        mw = merged_duration_ms(by_cp_intervals[k])
        sm = by_cp_sum[k]
        by_cp_out[k] = {
            'count': by_cp_count[k],
            'errors': by_cp_errors.get(k, 0),
            'sum_task_elapsed_ms': sm,
            'merged_wall_ms': mw,
            'concurrency_factor': (round(sm / mw, 3) if mw > 0 else 1.0),
        }

    by_stage_out: Dict[str, Any] = {}
    for k in sorted(by_stage_intervals):
        mw = merged_duration_ms(by_stage_intervals[k])
        sm = by_stage_sum[k]
        by_stage_out[k] = {
            'count': by_stage_count[k],
            'sum_task_elapsed_ms': sm,
            'merged_wall_ms': mw,
        }

    return {
        'schema': SUMMARY_SCHEMA,
        'span_count': len(spans),
        'error_count': errors,
        'first_started_ms': min_s,
        'last_ended_ms': max_e,
        'sum_task_elapsed_ms': round(sum_elapsed, 3),
        'merged_instrumented_wall_ms': merged_all,
        'total_wall_ms': eff_total_wall,
        'unattributed_external_wait_or_host_turn_ms': unattributed,
        'overall_concurrency_factor': (round(sum_elapsed / merged_all, 3) if merged_all > 0 else 1.0),
        'by_component_phase': by_cp_out,
        'by_stage': by_stage_out,
        'note': (
            'merged_instrumented_wall_ms merges overlapping concurrent spans without double-counting; '
            'unattributed_external_wait_or_host_turn_ms captures gaps outside instrumented local code '
            '(e.g., OpenBot host scheduling, external LLM turns, or idle intervals).'
        ),
    }
