"""Host-enforced CLI wrapper around c03_mcp.dispatch for non-MCP subagent execution."""
import argparse
import json
from pathlib import Path
import sys
import time

from c03_evidence import write_json
from c03_mcp import advertised_tools, dispatch, sanitize_error_message
from c03_research import Research

# Only deterministic, immutable handle-backed or frozen context reads are eligible.
# Live/network tools, collector WAL reads, chart renders, and errors are never cached.
_C03_CACHEABLE_READ_TOOLS = frozenset(('inspect_result_table', 'context', 'context_text'))


def _c03_read_cache_lookup(out_dir, r, cfg, tool, args):
    import hashlib
    if tool not in _C03_CACHEABLE_READ_TOOLS:
        return None, None
    deps = {}
    if tool == 'inspect_result_table':
        h = args.get('handle')
        if not isinstance(h, str) or not h.strip():
            return None, None
        store = getattr(r, 'store', None)
        sroot = getattr(store, 'root', None)
        if sroot is None:
            return None, None
        hp = Path(sroot) / f'{h}.json'
        if not hp.is_file():
            return None, None
        try:
            st = hp.stat()
        except OSError:
            return None, None
        deps['handle_file'] = (str(hp.resolve()), st.st_size, st.st_mtime_ns)
    key_obj = {
        'cache_contract': 1,
        'run_id': getattr(r, 'run_id', cfg.get('run_id')),
        'cutoff_ms': getattr(r, 'cutoff', cfg.get('cutoff_ms')),
        'manifest_sha256': getattr(getattr(r, 'evidence', None), 'manifest_sha', None),
        'scope': sorted(getattr(getattr(r, 'evidence', None), 'symbols', []) or []),
        'tool': tool,
        'args': args,
        'deps': deps,
    }
    cache_key = hashlib.sha256(json.dumps(key_obj, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
    cpath = Path(out_dir).resolve() / 'c03_read_cache' / f'{cache_key}.json'
    if not cpath.is_file():
        return cache_key, None
    try:
        rec = json.loads(cpath.read_text(encoding='utf-8'))
        if rec.get('cache_key') == cache_key and isinstance(rec.get('output_text'), str):
            return cache_key, rec['output_text']
    except (OSError, ValueError, TypeError):
        return cache_key, None
    return cache_key, None


def _c03_read_cache_store(out_dir, cache_key, tool, out_text):
    import os, uuid
    if not cache_key or tool not in _C03_CACHEABLE_READ_TOOLS:
        return
    if len(out_text.encode('utf-8')) > 2 * 1024 * 1024:
        return
    cdir = Path(out_dir).resolve() / 'c03_read_cache'
    tmp = None
    try:
        cdir.mkdir(parents=True, exist_ok=True)
        cpath = cdir / f'{cache_key}.json'
        payload = json.dumps({'cache_key': cache_key, 'tool': tool, 'ts_ms': int(time.time() * 1000), 'output_text': out_text}, ensure_ascii=False)
        tmp = cdir / f'.{cache_key[:12]}.{uuid.uuid4().hex[:8]}.tmp'
        with tmp.open('x', encoding='utf-8', newline='\n') as fh:
            fh.write(payload)
            fh.flush()
        os.replace(tmp, cpath)
        tmp = None
        stamped = []
        for p in cdir.glob('*.json'):
            try:
                stamped.append((p.stat().st_mtime_ns, p))
            except (FileNotFoundError, OSError):
                continue
        stamped.sort(key=lambda item: item[0])
        if len(stamped) > 256:
            for _, old in stamped[:len(stamped) - 256]:
                try:
                    old.unlink()
                except OSError:
                    pass
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def main():
    p = argparse.ArgumentParser(description='Host-enforced C03 tool runner')
    p.add_argument('--config', required=True)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list-tools')
    sub.add_parser('schema-summary')
    call_p = sub.add_parser('call')
    call_p.add_argument('tool')
    group=call_p.add_mutually_exclusive_group()
    group.add_argument('--args-json')
    group.add_argument('--args-file')
    group.add_argument('--args-stdin',action='store_true',help='Read one UTF-8 JSON object from stdin; PowerShell here-string compatible')
    a = p.parse_args()
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')

    if a.cmd == 'list-tools':
        from c03_sandbox import IsolatedRunner

        try:
            cfg = json.loads(Path(a.config).read_text(encoding='utf-8-sig'))
        except FileNotFoundError:
            cfg = {}  # Static catalogue queries have no bound optional worker.
        enabled = IsolatedRunner(cfg.get('isolated_image_id'), cfg.get('isolated_worker_qualified', False)).available
        print(json.dumps(advertised_tools(novel_python_enabled=enabled), indent=2))
        return

    if a.cmd == 'schema-summary':
        tools = advertised_tools(novel_python_enabled=False)
        parts = []
        for t in tools:
            sc = t.get('input_schema') or {}
            req = list(sc.get('required') or [])
            opt = [k for k in (sc.get('properties') or {}) if k not in req]
            sig = ','.join(req + [f'{k}?' for k in opt[:3]])
            parts.append(f"{t['name']}({sig})")
        print('C03 CLI: ' + '; '.join(parts))
        return

    if a.args_stdin:
        raw=sys.stdin.buffer.read(2*1024*1024+1)
        if len(raw)>2*1024*1024:p.error('stdin JSON exceeds 2 MiB')
        args=json.loads(raw.decode('utf-8-sig'))
    else:
        args=json.loads(Path(a.args_file).read_text(encoding='utf-8-sig')) if a.args_file else json.loads(a.args_json or '{}')
    if not isinstance(args,dict):p.error('tool arguments must be a JSON object')
    if a.tool=='inspect_result_table' and 'format' not in args:args['format']='compact'
    cfg = json.loads(Path(a.config).read_text(encoding='utf-8-sig'))
    r = Research(cfg)
    t0 = time.monotonic()
    cap_cache_hit = False
    read_cache_hit = False
    read_cache_key = None
    try:
        out_dir = Path(cfg['output_dir']).resolve()
        cap_cache_path = out_dir / 'capabilities_cache.json'
        res = None
        if a.tool == 'capabilities' and not args:
            cap_key = {
                'run_id': r.run_id,
                'cutoff_ms': r.cutoff,
                'manifest_sha256': getattr(getattr(r, 'evidence', None), 'manifest_sha', None),
                'native_enabled': bool(r.native),
                'collector_enabled': bool(cfg.get('collector_enabled')),
                'novel_python_enabled': bool(r.runner.available),
                'position_manifest_sha': r.position_manifest_sha,
                'positioning_keys': len(r.position_entries),
                'document_keys': len(r.document_entries),
            }
            if cap_cache_path.is_file():
                try:
                    cached = json.loads(cap_cache_path.read_text(encoding='utf-8'))
                    if cached.get('cache_key') == cap_key and isinstance(cached.get('payload'), dict):
                        payload = dict(cached['payload'], capabilities_cached=True)
                        res = {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':'))}]}
                        cap_cache_hit = True
                except (OSError, ValueError, TypeError):
                    res = None
            if res is None:
                res = dispatch(r, {'method': 'tools/call', 'params': {'name': a.tool, 'arguments': args}}, from_cli=True)
                if not res.get('isError'):
                    try:
                        payload = json.loads(res['content'][0]['text'])
                        write_json(cap_cache_path, {'cache_key': cap_key, 'payload': payload})
                    except (OSError, ValueError, TypeError):
                        pass
        else:
            if cfg.get('enable_read_cache', True) is not False and a.tool in _C03_CACHEABLE_READ_TOOLS:
                read_cache_key, cached_text = _c03_read_cache_lookup(out_dir, r, cfg, a.tool, args)
                if cached_text is not None:
                    res = {'isError': False, 'content': [{'type': 'text', 'text': cached_text}]}
                    read_cache_hit = True
            if res is None:
                res = dispatch(r, {'method': 'tools/call', 'params': {'name': a.tool, 'arguments': args}}, from_cli=True)
                if read_cache_key is not None and not res.get('isError'):
                    _c03_read_cache_store(out_dir, read_cache_key, a.tool, res['content'][0]['text'])
        any_cache_hit = bool(cap_cache_hit or read_cache_hit)
        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
        ended_ms = int(time.time() * 1000)
        started_ms = max(0, ended_ms - int(round(elapsed_ms)))
        is_err = bool(res.get('isError'))
        text = res['content'][0]['text']
        err_cat = res.get('errorCategory') if is_err else None
        err_msg = sanitize_error_message(text, max_len=200) if is_err else None
        trace_path = Path(cfg['output_dir']).resolve() / 'c03_tool_trace.jsonl'
        query_ctx = {
            'run_id': cfg.get('run_id'),
            'manifest_sha256': getattr(getattr(r, 'evidence', None), 'manifest_sha', None),
            'scope': sorted(getattr(getattr(r, 'evidence', None), 'symbols', []) or []),
        }
        args_sig = json.dumps({'ctx': query_ctx, 'tool': a.tool, 'args': args}, sort_keys=True, ensure_ascii=False)
        dup_of_ts_ms = None
        if trace_path.is_file():
            try:
                with open(trace_path, 'r', encoding='utf-8') as rtf:
                    for prev_line in rtf:
                        prev_line = prev_line.strip()
                        if not prev_line:
                            continue
                        try:
                            prev = json.loads(prev_line)
                        except ValueError:
                            continue
                        prev_ctx = prev.get('query_context') or {}
                        if json.dumps({'ctx': prev_ctx, 'tool': prev.get('tool'), 'args': prev.get('args')}, sort_keys=True, ensure_ascii=False) == args_sig:
                            dup_of_ts_ms = prev.get('ts_ms')
            except OSError:
                dup_of_ts_ms = None
        with open(trace_path, 'a', encoding='utf-8') as tf:
            tf.write(json.dumps({
                'ts_ms': ended_ms,
                'tool': a.tool,
                'stage': classify_c03_stage(a.tool),
                'via': 'cli',
                'args': args,
                'query_context': query_ctx,
                'is_error': is_err,
                'error_category': err_cat,
                'error_msg': err_msg,
                'elapsed_ms': elapsed_ms,
                'output_bytes': len(text.encode('utf-8')),
                'cache_hit': any_cache_hit,
                'cap_cache_hit': cap_cache_hit,
                'read_cache_hit': read_cache_hit,
                'is_duplicate_query': dup_of_ts_ms is not None,
                'duplicate_of_ts_ms': dup_of_ts_ms,
            }, ensure_ascii=False) + '\n')
        try:
            import diagnostic_spans as _ds
            _ds.SpanRecorder(Path(cfg['output_dir']).resolve() / 'c03_task_spans.jsonl', run_id=cfg.get('run_id'), component='c03_cli').record(
                a.tool, started_ms=started_ms, ended_ms=ended_ms, elapsed_ms=elapsed_ms,
                stage=classify_c03_stage(a.tool), outcome=('error' if is_err else 'ok'), error=err_msg,
                meta={'cache_hit': any_cache_hit, 'cap_cache_hit': cap_cache_hit, 'read_cache_hit': read_cache_hit, 'output_bytes': len(text.encode('utf-8'))},
            )
        except Exception:
            pass
        print(text)
        if is_err:
            sys.exit(2)
    finally:
        r.close()


_C03_STAGE_BY_TOOL = {
    'native_l2_depth': 'native_acquisition',
    'targeted_positioning': 'native_acquisition',
    'broad_positioning_survey': 'native_acquisition',
    'batch_candidate_bundle': 'native_acquisition',
    'position_record': 'native_acquisition',
    'collector_market': 'evidence_retrieval',
    'collector_cards': 'evidence_retrieval',
    'collector_detail': 'evidence_retrieval',
    'collector_reconcile': 'evidence_retrieval',
    'inspect_result_table': 'evidence_retrieval',
    'history': 'evidence_retrieval',
    'context': 'evidence_retrieval',
    'context_text': 'evidence_retrieval',
    'batch_measure': 'local_compute',
    'batch_measure_multi_lane': 'local_compute',
    'opportunity_discovery': 'local_compute',
    'population': 'local_compute',
    'join_results': 'local_compute',
    'cross_lane_distance': 'local_compute',
    'directional_references': 'local_compute',
    'candidate_correlation_matrix': 'local_compute',
    'v4_primitives': 'local_compute',
    'candidate_dossier': 'artifact_generation',
    'render_chart': 'artifact_generation',
    'visual_adjudication': 'artifact_generation',
    'render_report': 'publication',
}


def classify_c03_stage(tool):
    """Map a C03 tool name to its performance instrumentation stage."""
    return _C03_STAGE_BY_TOOL.get(tool, 'tool_execution')


def summarize_c03_trace(trace_path):
    """Aggregate stage-level performance telemetry from c03_tool_trace.jsonl.

    Never invents unavailable LLM token or USD cost telemetry.
    """
    p = Path(trace_path)
    if not p.is_file():
        return {'status': 'missing', 'total_calls': 0}
    rows = []
    with open(p, 'r', encoding='utf-8') as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    by_stage = {}
    by_tool = {}
    total_ms = 0.0
    total_bytes = 0
    errors = 0
    dupes = 0
    cache_hits = 0
    cap_cache_hits = 0
    read_cache_hits = 0
    for r in rows:
        t = r.get('tool') or 'unknown'
        st = r.get('stage') or classify_c03_stage(t)
        ms = float(r.get('elapsed_ms') or 0.0)
        ob = int(r.get('output_bytes') or 0)
        total_ms += ms
        total_bytes += ob
        by_tool[t] = by_tool.get(t, 0) + 1
        rec = by_stage.setdefault(st, {'calls': 0, 'elapsed_ms': 0.0, 'output_bytes': 0, 'errors': 0, 'cache_hits': 0, 'cap_cache_hits': 0, 'read_cache_hits': 0})
        rec['calls'] += 1
        rec['elapsed_ms'] = round(rec['elapsed_ms'] + ms, 2)
        rec['output_bytes'] += ob
        if r.get('is_error'):
            errors += 1
            rec['errors'] += 1
        if r.get('is_duplicate_query'):
            dupes += 1
        is_cap = bool(r.get('cap_cache_hit'))
        is_read = bool(r.get('read_cache_hit'))
        if r.get('cache_hit') or is_cap or is_read:
            cache_hits += 1
            rec['cache_hits'] += 1
        if is_cap:
            cap_cache_hits += 1
            rec['cap_cache_hits'] += 1
        if is_read:
            read_cache_hits += 1
            rec['read_cache_hits'] += 1
    span_ms = (rows[-1]['ts_ms'] - rows[0]['ts_ms']) if len(rows) >= 2 and isinstance(rows[0].get('ts_ms'), int) and isinstance(rows[-1].get('ts_ms'), int) else None
    return {
        'schema': 'openbot-tool-trace-summary-v1',
        'status': 'measured',
        'total_calls': len(rows),
        'error_count': errors,
        'duplicate_calls': dupes,
        'cache_hits': cache_hits,
        'cap_cache_hits': cap_cache_hits,
        'read_cache_hits': read_cache_hits,
        'total_elapsed_ms': round(total_ms, 2),
        'wall_span_ms': span_ms,
        'total_output_bytes': total_bytes,
        'by_stage': by_stage,
        'by_tool': by_tool,
        'llm_usage': {
            'prompt_tokens': None,
            'completion_tokens': None,
            'estimated_usd': None,
            'usage_source': 'unavailable_from_openbot_host',
        },
    }


if __name__ == '__main__':
    main()


def format_powershell_literal_here_string(payload_obj):
    """Format a JSON payload inside a single-quoted PowerShell here-string (@' ... '@)
    so literal currency strings like '$100k' are never variable-expanded by PowerShell.
    """
    body = json.dumps(payload_obj, ensure_ascii=False, indent=2)
    if "\n'@" in body or body.startswith("'@"):
        raise ValueError("payload contains PowerShell here-string terminator")
    return "@'\n" + body + "\n'@"
