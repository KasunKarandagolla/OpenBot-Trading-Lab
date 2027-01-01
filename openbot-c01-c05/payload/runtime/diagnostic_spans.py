"""WP5.1 — Concurrency-safe end-to-end task timing & wall-clock span instrumentation.

Records structured JSONL spans (`openbot-diagnostic-span-v1`) across C01, C03, C04, and C05
without double-counting overlapping concurrent work and without falsely attributing
uninstrumented host/LLM wait time to local Python execution.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

try:
    import resource as _resource
except ImportError:  # pragma: no cover - Windows fallback
    _resource = None

SPAN_SCHEMA = 'openbot-diagnostic-span-v1'
SUMMARY_SCHEMA = 'openbot-diagnostic-span-summary-v1'
VALID_CATEGORIES = frozenset(('host', 'queue', 'tool', 'workspace', 'cache', 'network', 'provider', 'runtime'))
_SENSITIVE_META_FRAGMENTS = (
    'api_key', 'apikey', 'secret', 'password', 'passwd', 'authorization',
    'bearer', 'cookie', 'credential', 'private_key', 'access_token', 'auth_token',
)
DEFAULT_MAX_RECORDS = 10_000
DEFAULT_MAX_FILE_BYTES = 16 * 1024 * 1024


def _now_ms() -> int:
    return int(time.time() * 1000)


def _utc_iso(ms: int) -> str:
    return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).isoformat()


def _sanitize_meta(meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(meta, dict):
        return None
    out: Dict[str, Any] = {}
    for k, v in meta.items():
        ks = str(k)
        kl = ks.lower()
        if any(frag in kl for frag in _SENSITIVE_META_FRAGMENTS):
            out[ks] = '[REDACTED]'
        elif isinstance(v, dict):
            out[ks] = _sanitize_meta(v)
        else:
            out[ks] = v
    return out


def _opt_nonneg_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _opt_nonneg_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return round(float(value), 3)
    return None


def sample_resource_snapshot() -> Dict[str, Optional[float]]:
    """Lightweight stdlib-only CPU/RSS snapshot; returns nulls where unsupported."""
    if _resource is None:
        return {'rss_bytes': None, 'cpu_user_s': None, 'cpu_sys_s': None}
    try:
        ru = _resource.getrusage(_resource.RUSAGE_SELF)
        rss = getattr(ru, 'ru_maxrss', None)
        rss_bytes = float(rss * 1024) if isinstance(rss, (int, float)) and rss >= 0 else None
        return {
            'rss_bytes': rss_bytes,
            'cpu_user_s': round(float(ru.ru_utime), 6),
            'cpu_sys_s': round(float(ru.ru_stime), 6),
        }
    except Exception:
        return {'rss_bytes': None, 'cpu_user_s': None, 'cpu_sys_s': None}



_JSONL_THREAD_LOCK = threading.Lock()


def append_jsonl_locked(path, record, *, sort_keys=False):
    """Concurrency-safe (thread + cross-process) single-buffer JSONL append."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    line_bytes = (
        json.dumps(record, sort_keys=sort_keys, ensure_ascii=False, separators=(',', ':') if sort_keys else None)
        + '\n'
    ).encode('utf-8')
    lock_path = p.with_suffix(p.suffix + '.lock')
    with _JSONL_THREAD_LOCK:
        try:
            from c03_acquisition import _file_lock
            with _file_lock(lock_path):
                with open(p, 'ab') as fh:
                    fh.write(line_bytes)
                    fh.flush()
        except ImportError:
            with open(p, 'ab') as fh:
                fh.write(line_bytes)
                fh.flush()


class SpanRecorder:
    """Append-only thread-safe JSONL span recorder with bounded retention."""

    def __init__(
        self,
        path: Optional[Union[str, Path]] = None,
        *,
        run_id: Optional[str] = None,
        component: str = 'runtime',
        correlation_id: Optional[str] = None,
        max_records: Optional[int] = DEFAULT_MAX_RECORDS,
        max_file_bytes: Optional[int] = DEFAULT_MAX_FILE_BYTES,
    ):
        self.path: Optional[Path] = Path(path).resolve() if path else None
        self.run_id = run_id
        self.component = str(component or 'runtime')
        self.correlation_id = correlation_id
        self.max_records = int(max_records) if max_records is not None and max_records > 0 else None
        self.max_file_bytes = int(max_file_bytes) if max_file_bytes is not None and max_file_bytes > 0 else None
        self._lock = threading.Lock()
        self.records: List[Dict[str, Any]] = []
        self.dropped_records_count: int = 0
        self.file_bytes_cap_hits: int = 0

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                'retained_records': len(self.records),
                'dropped_records_count': self.dropped_records_count,
                'max_records': self.max_records,
                'max_file_bytes': self.max_file_bytes,
                'file_bytes_cap_hits': self.file_bytes_cap_hits,
            }

    def record(
        self,
        phase: str,
        *,
        started_ms: int,
        ended_ms: int,
        elapsed_ms: Optional[float] = None,
        stage: Optional[str] = None,
        component: Optional[str] = None,
        category: Optional[str] = None,
        symbol: Optional[str] = None,
        plan_id: Optional[str] = None,
        request_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        parent_span_id: Optional[str] = None,
        span_id: Optional[str] = None,
        outcome: str = 'ok',
        error: Optional[str] = None,
        estimated_bytes: Optional[int] = None,
        measured_bytes: Optional[int] = None,
        provider_model: Optional[str] = None,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
        cached_tokens: Optional[int] = None,
        reasoning_tokens: Optional[int] = None,
        provider_latency_ms: Optional[float] = None,
        resources: Optional[Dict[str, Optional[float]]] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        s_ms = int(started_ms)
        e_ms = max(s_ms, int(ended_ms))
        el = round(float(elapsed_ms), 3) if elapsed_ms is not None else float(e_ms - s_ms)
        cat = str(category).lower() if category and str(category).lower() in VALID_CATEGORIES else None
        clean_meta = _sanitize_meta(meta)
        rec: Dict[str, Any] = {
            'schema': SPAN_SCHEMA,
            'span_id': span_id or f'sp-{uuid.uuid4().hex[:12]}',
            'parent_span_id': parent_span_id,
            'run_id': self.run_id,
            'correlation_id': (correlation_id if correlation_id is not None else self.correlation_id),
            'trace_id': trace_id,
            'component': str(component or self.component),
            'category': cat,
            'stage': str(stage or phase),
            'phase': str(phase),
            'symbol': symbol,
            'plan_id': plan_id,
            'request_id': request_id,
            'started_ms': s_ms,
            'ended_ms': e_ms,
            'started_utc': _utc_iso(s_ms),
            'ended_utc': _utc_iso(e_ms),
            'elapsed_ms': el,
            'estimated_bytes': _opt_nonneg_int(estimated_bytes),
            'measured_bytes': _opt_nonneg_int(measured_bytes),
            'provider_model': (str(provider_model) if provider_model is not None else None),
            'prompt_tokens': _opt_nonneg_int(prompt_tokens),
            'completion_tokens': _opt_nonneg_int(completion_tokens),
            'cached_tokens': _opt_nonneg_int(cached_tokens),
            'reasoning_tokens': _opt_nonneg_int(reasoning_tokens),
            'provider_latency_ms': _opt_nonneg_float(provider_latency_ms),
            'resources': (dict(resources) if isinstance(resources, dict) else None),
            'outcome': str(outcome or 'ok'),
            'error': (str(error)[:240] if error else None),
            'meta': clean_meta,
        }
        with self._lock:
            self.records.append(rec)
            if self.max_records is not None and len(self.records) > self.max_records:
                overflow = len(self.records) - self.max_records
                del self.records[:overflow]
                self.dropped_records_count += overflow
            if self.path is not None:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    if self.max_file_bytes is not None and self.path.exists() and self.path.stat().st_size >= self.max_file_bytes:
                        self.file_bytes_cap_hits += 1
                    else:
                        append_jsonl_locked(self.path, rec, sort_keys=True)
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
        category: Optional[str] = None,
        symbol: Optional[str] = None,
        plan_id: Optional[str] = None,
        request_id: Optional[str] = None,
        correlation_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        parent_span_id: Optional[str] = None,
        capture_resources: bool = False,
        meta: Optional[Dict[str, Any]] = None,
    ):
        sid = f'sp-{uuid.uuid4().hex[:12]}'
        s_ms = _now_ms()
        t0 = time.monotonic()
        info: Dict[str, Any] = {
            'span_id': sid,
            'outcome': 'ok',
            'error': None,
            'estimated_bytes': None,
            'measured_bytes': None,
            'provider_model': None,
            'prompt_tokens': None,
            'completion_tokens': None,
            'cached_tokens': None,
            'reasoning_tokens': None,
            'provider_latency_ms': None,
            'meta': dict(meta) if isinstance(meta, dict) else {},
        }
        try:
            yield info
        except BaseException as exc:
            info['outcome'] = 'error'
            info['error'] = f'{type(exc).__name__}: {exc}'[:240]
            raise
        finally:
            el_ms = round((time.monotonic() - t0) * 1000.0, 3)
            e_ms = max(s_ms, _now_ms())
            res_snap = sample_resource_snapshot() if capture_resources else None
            self.record(
                phase,
                started_ms=s_ms,
                ended_ms=e_ms,
                elapsed_ms=el_ms,
                stage=stage,
                component=component,
                category=category,
                symbol=symbol,
                plan_id=plan_id,
                request_id=request_id,
                correlation_id=correlation_id,
                trace_id=trace_id,
                parent_span_id=parent_span_id,
                span_id=sid,
                outcome=info.get('outcome') or 'ok',
                error=info.get('error'),
                estimated_bytes=info.get('estimated_bytes'),
                measured_bytes=info.get('measured_bytes'),
                provider_model=info.get('provider_model'),
                prompt_tokens=info.get('prompt_tokens'),
                completion_tokens=info.get('completion_tokens'),
                cached_tokens=info.get('cached_tokens'),
                reasoning_tokens=info.get('reasoning_tokens'),
                provider_latency_ms=info.get('provider_latency_ms'),
                resources=res_snap,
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
    by_cat_intervals: Dict[str, List[Tuple[int, int]]] = {}
    by_cat_sum: Dict[str, float] = {}
    by_cat_count: Dict[str, int] = {}
    by_cat_errors: Dict[str, int] = {}

    min_s: Optional[int] = None
    max_e: Optional[int] = None
    sum_elapsed = 0.0
    errors = 0
    est_bytes_vals: List[int] = []
    meas_bytes_vals: List[int] = []
    models_seen: List[str] = []
    prompt_toks: List[int] = []
    comp_toks: List[int] = []
    cached_toks: List[int] = []
    reason_toks: List[int] = []
    prov_lats: List[float] = []
    first_plan_ms: Optional[int] = None

    for sp in spans:
        s_ms = int(sp['started_ms'])
        e_ms = max(s_ms, int(sp['ended_ms']))
        el = float(sp.get('elapsed_ms')) if sp.get('elapsed_ms') is not None else float(e_ms - s_ms)
        min_s = s_ms if min_s is None else min(min_s, s_ms)
        max_e = e_ms if max_e is None else max(max_e, e_ms)
        all_intervals.append((s_ms, e_ms))
        sum_elapsed += el
        is_err = (sp.get('outcome') != 'ok' or bool(sp.get('error')))
        if is_err:
            errors += 1
        cp_key = f"{sp.get('component') or 'runtime'}:{sp.get('phase') or 'unknown'}"
        by_cp_intervals.setdefault(cp_key, []).append((s_ms, e_ms))
        by_cp_sum[cp_key] = round(by_cp_sum.get(cp_key, 0.0) + el, 3)
        by_cp_count[cp_key] = by_cp_count.get(cp_key, 0) + 1
        if is_err:
            by_cp_errors[cp_key] = by_cp_errors.get(cp_key, 0) + 1

        st_key = str(sp.get('stage') or sp.get('phase') or 'unknown')
        by_stage_intervals.setdefault(st_key, []).append((s_ms, e_ms))
        by_stage_sum[st_key] = round(by_stage_sum.get(st_key, 0.0) + el, 3)
        by_stage_count[st_key] = by_stage_count.get(st_key, 0) + 1

        cat_key = str(sp.get('category') or 'uncategorized')
        by_cat_intervals.setdefault(cat_key, []).append((s_ms, e_ms))
        by_cat_sum[cat_key] = round(by_cat_sum.get(cat_key, 0.0) + el, 3)
        by_cat_count[cat_key] = by_cat_count.get(cat_key, 0) + 1
        if is_err:
            by_cat_errors[cat_key] = by_cat_errors.get(cat_key, 0) + 1

        eb = _opt_nonneg_int(sp.get('estimated_bytes'))
        if eb is not None:
            est_bytes_vals.append(eb)
        mb = _opt_nonneg_int(sp.get('measured_bytes'))
        if mb is not None:
            meas_bytes_vals.append(mb)

        pm = sp.get('provider_model')
        if pm is not None and str(pm) not in models_seen:
            models_seen.append(str(pm))
        pt = _opt_nonneg_int(sp.get('prompt_tokens'))
        if pt is not None:
            prompt_toks.append(pt)
        ct = _opt_nonneg_int(sp.get('completion_tokens'))
        if ct is not None:
            comp_toks.append(ct)
        ccht = _opt_nonneg_int(sp.get('cached_tokens'))
        if ccht is not None:
            cached_toks.append(ccht)
        rt = _opt_nonneg_int(sp.get('reasoning_tokens'))
        if rt is not None:
            reason_toks.append(rt)
        pl = _opt_nonneg_float(sp.get('provider_latency_ms'))
        if pl is not None:
            prov_lats.append(pl)

        meta = sp.get('meta') if isinstance(sp.get('meta'), dict) else {}
        if sp.get('phase') in ('first_actionable_plan', 'plan_ready', 'actionable_plan') or meta.get('first_actionable_plan') is True:
            first_plan_ms = e_ms if first_plan_ms is None else min(first_plan_ms, e_ms)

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

    by_cat_out: Dict[str, Any] = {}
    for k in sorted(by_cat_intervals):
        mw = merged_duration_ms(by_cat_intervals[k])
        sm = by_cat_sum[k]
        by_cat_out[k] = {
            'count': by_cat_count[k],
            'errors': by_cat_errors.get(k, 0),
            'sum_task_elapsed_ms': sm,
            'merged_wall_ms': mw,
        }

    return {
        'schema': SUMMARY_SCHEMA,
        'span_count': len(spans),
        'error_count': errors,
        'first_started_ms': min_s,
        'last_ended_ms': max_e,
        'first_started_utc': (_utc_iso(min_s) if min_s is not None else None),
        'last_ended_utc': (_utc_iso(max_e) if max_e is not None else None),
        'sum_task_elapsed_ms': round(sum_elapsed, 3),
        'merged_instrumented_wall_ms': merged_all,
        'total_wall_ms': eff_total_wall,
        'unattributed_external_wait_or_host_turn_ms': unattributed,
        'overall_concurrency_factor': (round(sum_elapsed / merged_all, 3) if merged_all > 0 else 1.0),
        'first_actionable_plan_ms': first_plan_ms,
        'first_actionable_plan_offset_ms': (
            max(0, first_plan_ms - eff_start) if (first_plan_ms is not None and eff_start is not None) else None
        ),
        'network_bytes': {
            'estimated_total': sum(est_bytes_vals) if est_bytes_vals else None,
            'measured_total': sum(meas_bytes_vals) if meas_bytes_vals else None,
            'estimated_span_count': len(est_bytes_vals),
            'measured_span_count': len(meas_bytes_vals),
        },
        'provider_telemetry': {
            'models_seen': models_seen if models_seen else None,
            'prompt_tokens_total': sum(prompt_toks) if prompt_toks else None,
            'completion_tokens_total': sum(comp_toks) if comp_toks else None,
            'cached_tokens_total': sum(cached_toks) if cached_toks else None,
            'reasoning_tokens_total': sum(reason_toks) if reason_toks else None,
            'provider_latency_ms_total': round(sum(prov_lats), 3) if prov_lats else None,
        },
        'by_component_phase': by_cp_out,
        'by_stage': by_stage_out,
        'by_category': by_cat_out,
        'note': (
            'merged_instrumented_wall_ms merges overlapping concurrent spans without double-counting; '
            'unattributed_external_wait_or_host_turn_ms captures gaps outside instrumented local code '
            '(e.g., OpenBot host scheduling, queue wait, external turns, or idle intervals — NOT labeled as inference).'
        ),
    }
