"""Host-enforced CLI wrapper around c03_mcp.dispatch for non-MCP subagent execution."""
import argparse
import json
from pathlib import Path
import sys
import time

from c03_evidence import write_json
from c03_mcp import RETIRED_TOOLS, TOOLS, dispatch, sanitize_error_message
from c03_research import Research


def main():
    p = argparse.ArgumentParser(description='Host-enforced C03 tool runner')
    p.add_argument('--config', required=True)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list-tools')
    call_p = sub.add_parser('call')
    call_p.add_argument('tool')
    group=call_p.add_mutually_exclusive_group()
    group.add_argument('--args-json')
    group.add_argument('--args-file')
    group.add_argument('--args-stdin',action='store_true',help='Read one UTF-8 JSON object from stdin; PowerShell here-string compatible')
    a = p.parse_args()
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')

    if a.cmd == 'list-tools':
        print(json.dumps([{'name': n, 'description': d, 'inputSchema': s, 'input_schema': s} for n, (d, s) in TOOLS.items() if n not in RETIRED_TOOLS], indent=2))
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
                res = dispatch(r, {'method': 'tools/call', 'params': {'name': a.tool, 'arguments': args}})
                if not res.get('isError'):
                    try:
                        payload = json.loads(res['content'][0]['text'])
                        write_json(cap_cache_path, {'cache_key': cap_key, 'payload': payload})
                    except (OSError, ValueError, TypeError):
                        pass
        else:
            res = dispatch(r, {'method': 'tools/call', 'params': {'name': a.tool, 'arguments': args}})
        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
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
                'ts_ms': int(time.time() * 1000),
                'tool': a.tool,
                'args': args,
                'query_context': query_ctx,
                'is_error': is_err,
                'error_category': err_cat,
                'error_msg': err_msg,
                'elapsed_ms': elapsed_ms,
                'output_bytes': len(text.encode('utf-8')),
                'cache_hit': cap_cache_hit,
                'is_duplicate_query': dup_of_ts_ms is not None,
                'duplicate_of_ts_ms': dup_of_ts_ms,
            }, ensure_ascii=False) + '\n')
        print(text)
        if is_err:
            sys.exit(2)
    finally:
        r.close()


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
