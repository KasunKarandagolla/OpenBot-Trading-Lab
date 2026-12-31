"""WP5.5 — Single-command, secret-redacted, size-bounded diagnostic bundle exporter.

Produces a self-contained, verified ZIP archive (`openbot-diagnostic-export-v1`) covering:
- C05 strategy lifecycle, positions, events, decision evidence, protection health, thread state
- Full consultation chains with CAS-deduplicated large payloads & persisted freshness diagnostics
- Unified bandwidth & LLM telemetry summary across SQLite + JSON + Collector V4 ledgers
- Concurrency-merged task spans across C01/C03/C04/C05
- C01-C03 `research_diagnostics.json` & C04 `c04_diagnostics_summary.json` (when directories supplied)
- Redacted worker logs with bounded retention and explicit `omissions_manifest.json`
- Fail-closed post-staging secret scan + SHA-256 `MANIFEST.json` + `ZipFile.testzip()` CRC check

Zero hardcoded host paths; strictly read-only on all operational databases and logs.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union
import zipfile

import c03_acquisition as acq
import c05_logging as log_mod
import c05_state_store as store_mod
import diagnostic_spans as spans_mod
import shared_evidence as se
from sqlite_readonly import read_only, stable_snapshot

EXPORT_SCHEMA = 'openbot-diagnostic-export-v1'
DEFAULT_MAX_BYTES = 50_000_000  # 50 MB hard cap

_SENSITIVE_FILENAME_RE = re.compile(
    r'(\.secret$|\.key$|\.pem$|credentials|webhook_secret|api_keys|auth_token|\.env)',
    re.IGNORECASE,
)

# Fail-closed post-staging scanner for unredacted secret patterns
_POST_SCAN_RES: Sequence[Tuple[str, re.Pattern[str]]] = (
    ('authorization_header', re.compile(r'(?i)authorization["\']?\s*[:=]\s*["\']?(?:bearer|basic|token)\s+(?!\[REDACTED\])[^\s"\',;&}#\])]{8,}')),
    ('sensitive_header_or_key', re.compile(r'(?i)(?:x[-_]mbx[-_]apikey|x[-_]openbot[-_]signature|webhook[_-]?secret|private[_-]?key|api[_-]?key)["\']?\s*[:=]\s*["\']?(?!\[REDACTED\]|null|false|true)[^\s"\',;&}#\])]{8,}')),
)
_PRIVATE_LOCATION = re.compile(
    r'''(?ix)(?:https?://[^/\s"']+/v1/webhooks/|(?<![\w])(?:[a-z]:(?:\\+|/)|\\{2,}|/(?:home|Users|mnt|var|private|tmp|opt)/))[^\r\n"'<>|]*'''
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strip_export_locations(value):
    if isinstance(value, str):
        return _PRIVATE_LOCATION.sub('[PRIVATE_LOCATION]', value)
    if isinstance(value, dict):
        return {_strip_export_locations(key): _strip_export_locations(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_strip_export_locations(item) for item in value]
    return value


def _redact_json_bytes(obj: Any, literals: Sequence[str], *, indent: Optional[int] = None,
                       include_measured_token_counts: bool = False) -> bytes:
    cleaned = _strip_export_locations(log_mod.redact_value(obj, _literals=literals))
    if include_measured_token_counts:
        # Only the exporter-built accounting summary can restore these
        # numeric counters. Host packets and arbitrary token fields stay redacted.
        usage = obj.get('unified_resource_summary', obj).get('llm_telemetry', {})
        safe_usage = cleaned.get('unified_resource_summary', cleaned).get('llm_telemetry', {})
        for name in ('prompt_tokens_total', 'cached_tokens_total', 'completion_tokens_total', 'reasoning_tokens_total'):
            value = usage.get(name)
            if type(value) is int and value >= 0:
                safe_usage[name] = value
    if indent is not None:
        text = json.dumps(cleaned, indent=indent, ensure_ascii=False, sort_keys=True) + '\n'
    else:
        text = json.dumps(cleaned, separators=(',', ':'), ensure_ascii=False, sort_keys=True) + '\n'
    return text.encode('utf-8')


def _redact_text_bytes(raw_text: str, literals: Sequence[str]) -> bytes:
    cleaned = []
    for line in raw_text.splitlines(keepends=True):
        try:
            value = json.loads(line)
        except ValueError:
            cleaned.append(_strip_export_locations(log_mod._redact_string(line, literals)))
        else:
            cleaned.append(_redact_json_bytes(value, literals).decode('utf-8').rstrip('\n')
                           + ('\n' if line.endswith('\n') else ''))
    return ''.join(cleaned).encode('utf-8')


def _scan_bytes_for_leaks(data: bytes, literals: Sequence[str]) -> List[str]:
    text = data.decode('utf-8', errors='replace')
    hits: List[str] = []
    for lit in literals:
        if lit and len(lit) >= 4 and lit in text:
            hits.append('known_secret_literal')
            break
    for name, rx in _POST_SCAN_RES:
        if rx.search(text):
            hits.append(name)
    return hits


def _release_identity() -> Tuple[Optional[str], Optional[str]]:
    """Locate the release root upward from this module and read its version + manifest hash (read-only)."""
    here = Path(__file__).resolve().parent
    for cand in [here, *here.parents[:4]]:
        installer = cand / 'install_release.py'
        sums = cand / 'SHA256SUMS.txt'
        if installer.is_file() and sums.is_file():
            version = None
            try:
                m = re.search(r"(?m)^VERSION\s*=\s*['\"]([^'\"]+)['\"]", installer.read_text(encoding='utf-8', errors='replace'))
                version = m.group(1) if m else None
            except OSError:
                version = None
            try:
                return version, _sha256_bytes(sums.read_bytes())
            except OSError:
                return version, None
    return None, None


def _native_ledger_read_only(path: Path) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Summarise a SharedLedger JSON file strictly read-only.

    Never constructs SharedLedger (its init rewrites updated_ms, takes lock
    files, and replays/deletes the WAL). Parses the main JSON plus the
    `<ledger>.transfers.jsonl` sidecar in memory, applying not-yet-applied
    sidecar entries to the in-memory totals only.
    """
    wal_path = path.with_name(path.name + '.transfers.jsonl')
    info: Dict[str, Any] = {
        'ledger_present': False,
        'sidecar_present': wal_path.is_file(),
        'sidecar_transfers_included': 0,
        'sidecar_bytes_rx': 0,
        'modified_files': False,
    }
    try:
        data = json.loads(path.read_bytes().decode('utf-8'))
    except Exception:
        return None, info
    if not isinstance(data, dict) or data.get('schema') != 'c03-acquisition-ledger-v1':
        return None, info
    info['ledger_present'] = True
    applied = set(data.get('applied_transfer_ids') or [])
    included = 0
    if info['sidecar_present']:
        try:
            for line in wal_path.read_text(encoding='utf-8', errors='replace').splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                tid, dom = rec.get('id'), rec.get('d')
                if not (isinstance(tid, str) and tid and isinstance(dom, str) and dom) or tid in applied:
                    continue
                rb, tb, lat = rec.get('b'), rec.get('tx'), rec.get('l')
                if rb is not None and (type(rb) is not int or rb < 0):
                    continue
                if tb is not None and (type(tb) is not int or tb < 0):
                    continue
                if lat is not None and (isinstance(lat, bool) or not isinstance(lat, (int, float)) or lat < 0):
                    continue
                domains = data.setdefault('domains', {})
                d = domains.setdefault(dom, {'attempts': 0, 'denials': 0, 'transfers': 0, 'bytes_rx': 0, 'latency_ms_total': 0.0})
                d['transfers'] = int(d.get('transfers', 0)) + 1
                d['bytes_rx'] = int(d.get('bytes_rx', 0)) + (rb or 0)
                if tb is not None:
                    d['bytes_tx'] = int(d.get('bytes_tx', 0)) + tb
                d['latency_ms_total'] = float(d.get('latency_ms_total', 0.0)) + (float(lat) if lat is not None else 0.0)
                applied.add(tid)
                included += 1
                info['sidecar_bytes_rx'] += int(rb or 0)
        except OSError:
            pass
    info['sidecar_transfers_included'] = included
    ba = data.get('basis_accounting') or {}
    domains_all = data.get('domains') or {}
    domains = {
        k: {
            'cap': v.get('cap'),
            'window_s': v.get('window_s'),
            'attempts': int(v.get('attempts', 0)),
            'retries': int(v.get('retries', 0)),
            'denials': int(v.get('denials', 0)),
            'stopped': bool(v.get('stopped')),
            'stop_reason': v.get('stop_reason'),
            'total_weight': v.get('total_weight'),
            'last_observed_weight': v.get('last_observed_weight'),
            'by_path': v.get('by_path'),
            'transfers': int(v.get('transfers', 0)),
            'bytes_rx': int(v.get('bytes_rx', 0)),
            'bytes_tx': (int(v['bytes_tx']) if v.get('bytes_tx') is not None else None),
            'latency_ms_total': float(v.get('latency_ms_total', 0.0)),
        }
        for k, v in domains_all.items()
        if int(v.get('attempts', 0)) > 0 or int(v.get('denials', 0)) > 0 or v.get('transfers')
    }
    tx_vals = [v['bytes_tx'] for v in domains.values() if v.get('bytes_tx') is not None]
    summary = {
        'schema': data.get('schema'),
        'run_id': data.get('run_id'),
        'total_attempts': data.get('total_attempts'),
        'max_attempts': data.get('max_attempts'),
        'stopped': data.get('stopped'),
        'stop_reason': data.get('stop_reason'),
        'basis_accounting': {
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
        },
        'bytes_rx_total': sum(v['bytes_rx'] for v in domains.values()),
        'bytes_tx_total': (sum(tx_vals) if tx_vals else None),
        'latency_ms_total': sum(v['latency_ms_total'] for v in domains.values()),
        'transfers_total': sum(v['transfers'] for v in domains.values()),
        'pending_transfers_unflushed': included,
        'domains': domains,
    }
    return summary, info


def _safe_read_json(path: Path) -> Optional[Any]:
    if not path.is_file() or path.is_symlink() or _SENSITIVE_FILENAME_RE.search(path.name):
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except Exception:
        return None


def export_diagnostic_bundle(
    output_zip: Union[str, Path],
    *,
    c05_db: Optional[Union[str, Path]] = None,
    c05_log_dir: Optional[Union[str, Path]] = None,
    c05_ledger_path: Optional[Union[str, Path]] = None,
    bandwidth_ledger_paths: Optional[Iterable[Union[str, Path]]] = None,
    state_dir: Optional[Union[str, Path]] = None,
    runs_dir: Optional[Union[str, Path]] = None,
    c04_runs_dir: Optional[Union[str, Path]] = None,
    collector_v4_path: Optional[Union[str, Path]] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    redact_literals: Optional[Iterable[Optional[str]]] = None,
    recent_runs_limit: int = 5,
    max_log_bytes_per_file: int = 4_000_000,
) -> Dict[str, Any]:
    """Build a verified, secret-redacted, size-bounded diagnostic ZIP archive."""
    now_ms = int(time.time() * 1000)
    out_path = Path(output_zip).resolve()
    if out_path.exists():
        raise FileExistsError(f'diagnostic export output already exists, refusing to overwrite: {out_path}')
    out_path.parent.mkdir(parents=True, exist_ok=True)
    budget = max(65_536, int(max_bytes))
    literals = tuple(sorted({str(s) for s in (redact_literals or ()) if s and len(str(s)) >= 4}, key=len, reverse=True))

    omissions: List[Dict[str, Any]] = []
    # Tiered priority buckets so hard size cap NEVER drops failures, diagnostics, or summaries!
    # Priority 1 = critical (summaries, failures, diagnostics, omissions, manifest)
    # Priority 2 = high (CAS consultation blobs, events, decision evidence, research/C04 summaries)
    # Priority 3 = trimmable (bulk worker logs)
    staged: Dict[str, Tuple[int, bytes]] = {}
    cas_blobs: Dict[str, bytes] = {}
    all_spans: List[Dict[str, Any]] = []

    def _stage(rel: str, data: bytes, *, priority: int = 2) -> None:
        staged[rel.replace('\\', '/')] = (priority, data)

    def _cas_put(obj: Any) -> Dict[str, Any]:
        raw = _redact_json_bytes(obj, literals)
        digest = _sha256_bytes(raw)
        rel = f'consultations/blobs/{digest[:16]}.json'
        if rel not in cas_blobs:
            cas_blobs[rel] = raw
        return {'blob_ref': rel, 'sha256': digest, 'bytes': len(raw)}

    _rel_version, _rel_manifest_sha = _release_identity()
    summary: Dict[str, Any] = {
        'schema': EXPORT_SCHEMA,
        'exported_ms': now_ms,
        'execution_authorized': False,
        'max_bytes_budget': budget,
        'inputs_present': {},
        'release_version': _rel_version,
        'release_manifest_sha256': _rel_manifest_sha,
    }

    # --- 1. C05 SQLite State Store (strictly read-only!) ---
    db_parent: Optional[Path] = None
    if c05_db is not None and Path(c05_db).is_file():
        db_p = Path(c05_db).resolve()
        db_parent = db_p.parent
        summary['inputs_present']['c05_db'] = True
        with stable_snapshot(db_p) as snapshot, read_only(snapshot) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            plans = [dict(r) for r in conn.execute('SELECT * FROM plans ORDER BY created_ms ASC').fetchall()] if 'plans' in tables else []
            positions = [dict(r) for r in conn.execute('SELECT * FROM positions ORDER BY opened_ms ASC').fetchall()] if 'positions' in tables else []
            events = [dict(r) for r in conn.execute('SELECT * FROM events ORDER BY ts_ms ASC, rowid ASC').fetchall()] if 'events' in tables else []
            meta_rows = {r['key']: json.loads(r['value_json']) for r in conn.execute('SELECT key, value_json FROM runtime_meta').fetchall()} if 'runtime_meta' in tables else {}
            budget_rows = [dict(r) for r in conn.execute('SELECT * FROM consultation_budget ORDER BY ts_ms ASC').fetchall()] if 'consultation_budget' in tables else []
            dec_ev = [dict(r) for r in conn.execute('SELECT * FROM decision_evidence ORDER BY ts_ms ASC, rowid ASC').fetchall()] if 'decision_evidence' in tables else []
            c_diags = [dict(r) for r in conn.execute('SELECT * FROM consultation_diagnostics ORDER BY ts_ms ASC, rowid ASC').fetchall()] if 'consultation_diagnostics' in tables else []
            hreqs_raw = [dict(r) for r in conn.execute('SELECT * FROM host_requests ORDER BY created_ms ASC').fetchall()] if 'host_requests' in tables else []

        # CAS-deduplicate large packet/response payloads while keeping all metadata & failure diagnostics inline!
        hreqs_compact: List[Dict[str, Any]] = []
        failed_consults: List[Dict[str, Any]] = []
        for hr in hreqs_raw:
            row_out = {k: v for k, v in hr.items() if k not in ('packet_json', 'response_json')}
            for jf, dst_k in (('staleness_snapshot_json', 'staleness_snapshot'), ('usage_json', 'usage'), ('host_meta_json', 'host_meta'), ('freshness_diagnostics_json', 'freshness_diagnostics'), ('diagnostics_json', 'diagnostics')):
                if jf in row_out:
                    raw_v = row_out.pop(jf)
                    row_out[dst_k] = json.loads(raw_v) if raw_v else None
            if hr.get('packet_json'):
                try:
                    row_out['packet_ref'] = _cas_put(json.loads(hr['packet_json']))
                except Exception:
                    row_out['packet_ref'] = None
            if hr.get('response_json'):
                try:
                    row_out['response_ref'] = _cas_put(json.loads(hr['response_json']))
                except Exception:
                    row_out['response_ref'] = None
            hreqs_compact.append(row_out)
            if hr.get('status') in ('rejected', 'failed', 'expired') or hr.get('error'):
                failed_consults.append(row_out)

        # WP07: Aggregate total C05 compilation duration across ALL attempts per bundle_id (including failures/retries!)
        compile_by_bundle: Dict[str, List[Dict[str, Any]]] = {}
        for hr in hreqs_compact:
            if hr.get('kind') == 'c05_compile' and hr.get('bundle_id'):
                compile_by_bundle.setdefault(str(hr['bundle_id']), []).append(hr)
        compile_telemetry: Dict[str, Dict[str, Any]] = {}
        for bid, rows_b in sorted(compile_by_bundle.items()):
            rows_sorted = sorted(rows_b, key=lambda r: int(r.get('created_ms') or 0))
            first_c = min((int(r['created_ms']) for r in rows_sorted if r.get('created_ms') is not None), default=None)
            last_done = max((int(r['completed_ms']) for r in rows_sorted if r.get('completed_ms') is not None), default=None)
            per_att = [
                {
                    'request_id': r.get('request_id'),
                    'status': r.get('status'),
                    'duration_ms': (
                        max(0, int(r['completed_ms']) - int(r['created_ms']))
                        if r.get('completed_ms') is not None and r.get('created_ms') is not None
                        else None
                    ),
                }
                for r in rows_sorted
            ]
            compile_telemetry[bid] = {
                'attempt_count': len(rows_sorted),
                'failed_attempts': sum(1 for r in rows_sorted if r.get('status') in ('failed', 'rejected', 'expired')),
                'total_wall_ms': (max(0, last_done - first_c) if first_c is not None and last_done is not None else None),
                'last_attempt_ms': (per_att[-1]['duration_ms'] if per_att else None),
                'per_attempt': per_att,
            }

        summary['c05'] = {
            'plan_count': len(plans),
            'plans_by_state': {st: sum(1 for p in plans if p['state'] == st) for st in sorted({p['state'] for p in plans})},
            'position_count': len(positions),
            'open_positions': [p for p in positions if p.get('status') == 'OPEN'],
            'host_request_count': len(hreqs_compact),
            'host_requests_by_status': {st: sum(1 for h in hreqs_compact if h['status'] == st) for st in sorted({h['status'] for h in hreqs_compact})},
            'failed_or_rejected_consult_count': len(failed_consults),
            'consultation_diagnostic_count': len(c_diags),
            'decision_evidence_count': len(dec_ev),
            'compile_telemetry_by_bundle': compile_telemetry,
            'c05_shared_thread': meta_rows.get('c05_shared_thread'),
            'worker_lifecycle_heartbeat': meta_rows.get('worker_lifecycle_heartbeat'),
            'position_protection_health': meta_rows.get('position_protection_health'),
            'protection_degraded_mode': meta_rows.get('protection_degraded_mode'),
            'offline_recovery_episode_state': meta_rows.get('offline_recovery_episode_state'),
            'unresolved_recovery_intervals': meta_rows.get('unresolved_recovery_intervals'),
            'webhook_notification_state': meta_rows.get('webhook_notification_state'),
        }
        _stage('c05/plans.json', _redact_json_bytes(plans, literals), priority=1)
        _stage('c05/positions.json', _redact_json_bytes(positions, literals), priority=1)
        _stage('c05/runtime_meta.json', _redact_json_bytes(meta_rows, literals), priority=1)
        _stage('c05/consultation_budget.json', _redact_json_bytes(budget_rows, literals), priority=2)
        _stage('consultations/requests.json', _redact_json_bytes(hreqs_compact, literals), priority=1)
        _stage('consultations/failures.json', _redact_json_bytes(failed_consults, literals), priority=1)
        _stage('consultations/diagnostics.json', _redact_json_bytes(c_diags, literals), priority=1)
        _stage('c05/events.json', _redact_json_bytes(events, literals), priority=2)
        _stage('c05/decision_evidence.json', _redact_json_bytes(dec_ev, literals), priority=2)
        for rel_b, bbytes in sorted(cas_blobs.items()):
            _stage(rel_b, bbytes, priority=2)

    # --- 2. Unified Bandwidth & LLM Telemetry ---
    bw_paths: List[Path] = []
    for p in (bandwidth_ledger_paths or ()):
        if p and Path(p).is_file():
            bw_paths.append(Path(p).resolve())
    if db_parent is not None and (db_parent / 'bandwidth_ledger.sqlite3').is_file():
        bw_paths.append((db_parent / 'bandwidth_ledger.sqlite3').resolve())
    if state_dir is not None and (Path(state_dir) / 'bandwidth_ledger.sqlite3').is_file():
        bw_paths.append((Path(state_dir) / 'bandwidth_ledger.sqlite3').resolve())
    uniq_bw = list(dict.fromkeys(bw_paths))

    native_json_p = Path(c05_ledger_path).resolve() if (c05_ledger_path and Path(c05_ledger_path).is_file()) else (
        (db_parent / 'c05_native_ledger.json').resolve() if (db_parent and (db_parent / 'c05_native_ledger.json').is_file()) else None
    )
    native_json_sum = None
    if native_json_p is not None:
        try:
            native_json_sum, _ro_info = _native_ledger_read_only(native_json_p)
            summary['native_ledger_read_only'] = _ro_info
            if native_json_sum is not None:
                summary['inputs_present']['c05_native_ledger'] = True
        except Exception:
            native_json_sum = None

    v4_sum = None
    if collector_v4_path is not None and Path(collector_v4_path).exists():
        try:
            from collector_v4 import CollectorV4Reader
            with stable_snapshot(collector_v4_path) as snapshot:
                v4_sum = CollectorV4Reader(snapshot).bandwidth_summary(window_ms=se.DAY_MS, now_ms=now_ms)
            summary['inputs_present']['collector_v4'] = True
        except (OSError, sqlite3.Error, ValueError) as exc:
            omissions.append({'input': 'collector_v4', 'reason': f'snapshot_unavailable:{type(exc).__name__}'})
            v4_sum = None

    if uniq_bw or native_json_sum is not None or v4_sum is not None:
        unified = se.unified_resource_summary(
            ledger_paths=uniq_bw,
            native_json_summary=native_json_sum,
            v4_summary=v4_sum,
            window_ms=se.DAY_MS,
            now_ms=now_ms,
            snapshot_sources=True,
        )
        summary['unified_resource_summary'] = unified
        _stage('resources/unified_bandwidth.json', _redact_json_bytes(
            unified, literals, indent=2, include_measured_token_counts=True,
        ), priority=1)
        _stage('resources/bandwidth_telemetry_summary.json', _redact_json_bytes(
            {
                'schema': 'openbot-bandwidth-telemetry-summary-v1',
                'read_only': True,
                'ledger_reset': False,
                'unified_resource_summary': unified,
            },
            literals, indent=2, include_measured_token_counts=True,
        ), priority=1)

    # --- 3. Research (C01-C03) & C04 Diagnostic Summaries + Spans ---
    if runs_dir is not None and Path(runs_dir).is_dir():
        r_dirs = sorted((p for p in Path(runs_dir).iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)[:recent_runs_limit]
        for rd in r_dirs:
            rdiag = _safe_read_json(rd / 'owner' / 'research_diagnostics.json')
            if rdiag is not None:
                _stage(f'research_diagnostics/{rd.name}_diagnostics.json', _redact_json_bytes(rdiag, literals, indent=2), priority=1)
            for sp_p in (rd / 'c01_evidence' / 'raw' / 'c01_task_spans.jsonl', rd / 'owner' / 'research_task_spans.jsonl', rd / 'research' / 'c03_out' / 'c03_task_spans.jsonl'):
                if sp_p.is_file():
                    all_spans.extend(spans_mod.load_spans_jsonl(sp_p))

    if c04_runs_dir is not None and Path(c04_runs_dir).is_dir():
        c_dirs = sorted((p for p in Path(c04_runs_dir).iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)[:recent_runs_limit]
        for cd in c_dirs:
            cdiag = _safe_read_json(cd / 'output' / 'c04_diagnostics_summary.json')
            if cdiag is not None:
                _stage(f'c04_diagnostics/{cd.name}_diagnostics.json', _redact_json_bytes(cdiag, literals, indent=2), priority=1)
            for sp_p in (cd / 'output' / 'c04_task_spans.jsonl', cd / 'c04_task_spans.jsonl'):
                if sp_p.is_file():
                    all_spans.extend(spans_mod.load_spans_jsonl(sp_p))

    if db_parent is not None and (db_parent / 'c05_task_spans.jsonl').is_file():
        all_spans.extend(spans_mod.load_spans_jsonl(db_parent / 'c05_task_spans.jsonl'))

    spans_summary = spans_mod.summarize_spans(all_spans)
    summary['task_spans_summary'] = spans_summary
    _stage('task_spans_summary.json', _redact_json_bytes(spans_summary, literals, indent=2), priority=1)

    # --- 4. Redacted Worker Logs (Priority 3, tail-bounded if oversized) ---
    log_dir = Path(c05_log_dir).resolve() if (c05_log_dir and Path(c05_log_dir).is_dir()) else (
        (db_parent / 'logs').resolve() if (db_parent and (db_parent / 'logs').is_dir()) else None
    )
    if log_dir is not None:
        summary['inputs_present']['c05_logs'] = True
        for lf in sorted(log_dir.iterdir()):
            if not lf.is_file() or lf.is_symlink() or _SENSITIVE_FILENAME_RE.search(lf.name):
                if lf.is_file() and _SENSITIVE_FILENAME_RE.search(lf.name):
                    omissions.append({'file': lf.name, 'reason': 'sensitive_filename_excluded'})
                continue
            if not (lf.name.endswith('.log') or lf.name.endswith('.jsonl') or '.log.' in lf.name):
                continue
            raw_b = lf.read_bytes()
            orig_sz = len(raw_b)
            if orig_sz > max_log_bytes_per_file:
                # Preserve ALL error/warning lines + tail of file (never silently drop failures!)
                text_full = raw_b.decode('utf-8', errors='replace')
                lines = text_full.splitlines()
                err_lines = [ln for ln in lines if '"level":"ERROR"' in ln or '"level":"WARNING"' in ln or 'ERROR' in ln]
                tail_budget = max(4096, max_log_bytes_per_file - sum(len(x) + 1 for x in err_lines))
                tail_text = text_full[-tail_budget:]
                combined_txt = '\n'.join(err_lines) + '\n---[TRUNCATED_NON_ERROR_MIDDLE]---\n' + tail_text
                redacted_b = _redact_text_bytes(combined_txt, literals)
                omissions.append({
                    'file': f'logs/{lf.name}',
                    'reason': 'truncated_to_per_file_cap_errors_preserved',
                    'original_bytes': orig_sz,
                    'retained_bytes': len(redacted_b),
                })
            else:
                redacted_b = _redact_text_bytes(raw_b.decode('utf-8', errors='replace'), literals)
            _stage(f'logs/{lf.name}', redacted_b, priority=3)

    _stage('summary.json', _redact_json_bytes(
        summary, literals, indent=2, include_measured_token_counts=True,
    ), priority=1)

    # --- 5. Enforce Hard Size Budget (<= max_bytes) preserving ALL Priority 1 failure/diagnostic items ---
    def _total_staged_bytes() -> int:
        return sum(len(v[1]) for v in staged.values())

    reserve_for_meta = 16_384
    if _total_staged_bytes() + reserve_for_meta > budget:
        # First trim/drop Priority 3 (logs) largest-first, then Priority 2 (non-failure CAS blobs/events)
        for drop_prio in (3, 2):
            if _total_staged_bytes() + reserve_for_meta <= budget:
                break
            cands = sorted(
                [(rel, len(b)) for rel, (pr, b) in staged.items() if pr == drop_prio],
                key=lambda x: x[1],
                reverse=True,
            )
            for rel, sz in cands:
                if _total_staged_bytes() + reserve_for_meta <= budget:
                    break
                staged.pop(rel, None)
                omissions.append({
                    'file': rel,
                    'reason': f'omitted_for_max_bytes_budget({budget})',
                    'original_bytes': sz,
                })

    _stage('omissions_manifest.json', _redact_json_bytes({'schema': 'openbot-diagnostic-omissions-v1', 'omissions': omissions}, literals, indent=2), priority=1)

    # --- 6. Fail-Closed Post-Staging Secret Scan ---
    leaks_found: List[Dict[str, Any]] = []
    for rel, (_pr, data) in sorted(staged.items()):
        hits = _scan_bytes_for_leaks(data, literals)
        if hits:
            leaks_found.append({'file': rel, 'patterns': hits})
    if leaks_found:
        raise ValueError(f'fail-closed secret scan aborted diagnostic export: {leaks_found}')

    # --- 7. Build SHA-256 MANIFEST.json, write ZIP atomically, and verify CRC with testzip() ---
    manifest_files = {
        rel: {'sha256': _sha256_bytes(data), 'bytes': len(data)}
        for rel, (_pr, data) in sorted(staged.items())
    }
    manifest_bytes = json.dumps(
        {
            'schema': 'openbot-diagnostic-manifest-v1',
            'export_schema': EXPORT_SCHEMA,
            'exported_ms': now_ms,
            'file_count': len(manifest_files),
            'files': manifest_files,
            'execution_authorized': False,
        },
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
    ).encode('utf-8') + b'\n'

    with tempfile.NamedTemporaryFile(dir=str(out_path.parent), prefix='.diag_export_', suffix='.zip', delete=False) as tf:
        tmp_zip = Path(tf.name)
    try:
        with zipfile.ZipFile(tmp_zip, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, (_pr, data) in sorted(staged.items()):
                zf.writestr(rel, data)
            zf.writestr('MANIFEST.json', manifest_bytes)
        with zipfile.ZipFile(tmp_zip, mode='r') as zf:
            bad_member = zf.testzip()
            if bad_member is not None:
                raise RuntimeError(f'diagnostic export zip CRC check failed on member: {bad_member}')
        zip_size = tmp_zip.stat().st_size
        if zip_size > budget:
            raise ValueError(f'diagnostic export zip ({zip_size} bytes) exceeded hard budget ({budget} bytes)')
        tmp_zip.replace(out_path)
    finally:
        tmp_zip.unlink(missing_ok=True)

    return {
        'exported': True,
        'schema': EXPORT_SCHEMA,
        'output_zip': str(out_path),
        'zip_bytes': out_path.stat().st_size,
        'max_bytes_budget': budget,
        'file_count': len(manifest_files) + 1,
        'omission_count': len(omissions),
        'secret_scan_passed': True,
        'crc_verified': True,
        'execution_authorized': False,
    }


def collect_skill_footprint(skills_root) -> dict:
    """Measure byte sizes and rough token estimates of installed skills and runtime guidance files."""
    root = Path(skills_root)
    if not root.exists():
        return {'schema': 'openbot-skill-footprint-v1', 'status': 'missing', 'files': {}, 'total_bytes': 0}
    files = {}
    total = 0
    for p in sorted(root.rglob('*.md')):
        rel = str(p.relative_to(root)).replace('\\', '/')
        sz = p.stat().st_size
        files[rel] = {'bytes': sz, 'approx_tokens': max(1, sz // 4)}
        total += sz
    return {
        'schema': 'openbot-skill-footprint-v1',
        'status': 'measured',
        'file_count': len(files),
        'total_bytes': total,
        'approx_total_tokens': max(1, total // 4) if total else 0,
        'files': files,
    }
