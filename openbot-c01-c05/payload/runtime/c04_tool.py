"""Host-enforced CLI wrapper around C04Workspace for bound offline C04 execution.
Agent supplies only tool name and JSON arguments; host config fixes roots, clock,
registry, snapshot, chart destination, and bundle output directory.
"""
import argparse
import hashlib
import re
import json
import sys
import time
from pathlib import Path

from c03_mcp import sanitize_error_message
from c04_context import EvidenceReader, read_json, parse_json
from c04_frozen import FrozenSnapshot
from c04_offline import write_bundle, dump
from c04_workspace import C04Workspace
from c04_tool_schema import schema_for,normalize,SCHEMAS
from c04_handover import compact_receipt

TOOL_SPECS = [
    ('capabilities', 'Inspect bound capabilities, decision clock, and available offline sources.'),
    ('context', 'Read prepared symmetric C04 context (candidates, controls, clusters, evidence_status, reports).'),
    ('candidate', 'Retrieve full inherited C03 record by opportunity_id.'),
    ('report', 'Read allowlisted inherited report (MARKET_CONTEXT.md, C02_OUTPUT.md, C03_RESEARCH.md).'),
    ('evidence_status', 'Inspect authoritative eligibility and clock status of a permitted handle.'),
    ('artifact', 'Read an eligible authoritative JSON artifact by permitted handle.'),
    ('artifact_unqualified', 'Read a non-authoritative/partial/unreconciled JSON artifact with quarantine warning.'),
    ('geometry', 'Compute signed long/short entry-region sensitivity, risk, room, and gross R intervals.'),
    ('carry', 'Compute signed funding carry sensitivity in pct and bps for explicit settlement count.'),
    ('settlements', 'Compute cadence-matched funding settlement count bounds (min/max/expected) for a holding horizon.'),
    ('friction', 'Compute reference-notional slippage/fee/spread/carry sensitivity in bps and pct.'),
    ('adjusted', 'Compute separate favorable/adverse path cost-adjusted net R geometry.'),
    ('bps_to_pct', 'Convert basis points to percentage (12 bps = 0.12%).'),
    ('pct_to_bps', 'Convert percentage to basis points (0.12% = 12 bps).'),
    ('count_claim', 'Check matched-anchor above/below count claim against measurement.'),
    ('watermark', 'Compute later local close relation against a higher-TF boundary (diagnostic only).'),
    ('frozen_measures_batch', 'Batch selected frozen measurements (1–32 windows); same numerical semantics.'),
    ('frozen_measures', 'Compute Wilder ATR, signed efficiency, and causal swings from frozen snapshot.'),
    ('frozen_bars', 'Read contiguous closed bars from frozen snapshot up to source cutoff.'),
    ('frozen_chart', 'Render neutral closed-bar PNG chart (with optional include_oi) outside frozen run.'),
    ('frozen_microstructure', 'Compute native-Python anchored daily/weekly VWAP, bar-approximated VP, and candle taker-delta proxy from evidence_snapshot.sqlite.'),
    ('handoff_freshness', 'Compute advisory elapsed-time and bars-elapsed freshness telemetry between source_cutoff_ms and decision_ms.'),
    ('build_c1_packet', 'Build thesis-free C1 visual packet from charts in bound chart_dir.'),
    ('record_c2_adjudication', 'Record C2 numerical adjudication for material visual findings.'),
    ('validate_draft', 'Validate openbot-c04-handover-v1-draft and compute geometry/blockers.'),
    ('live_price_and_bars', 'Fetch current closed klines (up to as_of_ms/decision_ms) and optional live ticker through shared bounded client; registers handle separately from frozen snapshot.'),
    ('live_positioning', 'Fetch fresh OI/oi_live/funding/LS positioning evaluated relative to as_of_ms/decision_ms (plus optional fundingInfo/premiumIndex cadence snapshot).'),
    ('live_l2_depth', 'Fetch live public Binance Futures L2 depth slippage curve with live_observed_ms provenance through shared bounded client.'),
    ('live_v4_cards', 'Read current Collector V4 WAL cards (profile/flow/benchmark/daily) with coverage, gaps, shard health and provenance.'),
    ('live_v4_primitives', 'Run objective V4/native analytical primitives over permitted or live handles (zero network, no intent labels).'),
]


def _load_args(a, p):
    if a.args_stdin:
        raw = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            p.error('stdin JSON exceeds 4 MiB')
        args = parse_json(raw.decode('utf-8-sig'))
    elif a.args_file:
        args = read_json(a.args_file)
    else:
        args = parse_json(a.args_json or '{}')
    if not isinstance(args, dict):
        p.error('tool arguments must be a JSON object')
    return args


def _build_workspace(cfg):
    decision_ms = int(cfg['decision_ms'])
    reader = None
    pinned_src = cfg.get('pinned_registry_path')
    req_pin = bool(cfg.get('require_pinned_registry', False))
    if req_pin and (not pinned_src or not cfg.get('pinned_registry_sha256')):
        raise ValueError('production C04 config requires both pinned_registry_path and pinned_registry_sha256')
    if pinned_src:
        pp = Path(pinned_src)
        if not pp.is_file():
            raise ValueError(f'pinned registry missing: {pinned_src}')
        exp_sha = cfg.get('pinned_registry_sha256')
        if not exp_sha:
            raise ValueError('pinned_registry_sha256 required whenever pinned_registry_path is configured')
        if hashlib.sha256(pp.read_bytes()).hexdigest() != exp_sha:
            raise ValueError(f'pinned registry digest mismatch: expected {exp_sha}')
        reg_src = pinned_src
    else:
        reg_src = cfg.get('registry_path')
    if reg_src:
        if not cfg.get('runs_root'):
            raise ValueError('runs_root required with registry_path')
        reg = read_json(reg_src)
        exp_rev = cfg.get('base_state_revision')
        if exp_rev is not None and isinstance(reg, dict) and 'revision' in reg and reg.get('revision') != exp_rev:
            raise ValueError(f"C04 registry revision drift: expected {exp_rev}, observed {reg.get('revision')}")
        reader = EvidenceReader(reg.get('evidence_registry', reg), cfg['runs_root'], decision_ms)
    snapshot = None
    if cfg.get('snapshot_dir'):
        _out = cfg.get('output_dir')
        snapshot = FrozenSnapshot(
            cfg['snapshot_dir'],
            expected_run_id=cfg['run_id'],
            expected_cutoff_ms=int(cfg['cutoff_ms']),
            expected_sha256=cfg.get('snapshot_sha256'),
            cache_dir=(str(Path(_out) / 'feature_cache') if _out else None),
        )
    _rv = cfg.get('release_version')
    _rtb = cfg.get('require_two_book', False)
    if type(_rtb) is not bool:raise ValueError('require_two_book in owner config must be boolean')
    _m = re.match(r'^(\d+)\.(\d+)\.(\d+)', _rv) if isinstance(_rv,str) else None
    if _m and (int(_m.group(1)),int(_m.group(2)),int(_m.group(3)))>=(1,3,0) and _rtb is not True:raise ValueError('owner-enforced Two-Book: v1.3 config must bind require_two_book=true')
    native_client = None
    if cfg.get('live_native_enabled') is True:
        import c03_acquisition as _acq
        native_client = _acq.public_client(
            int(cfg.get('native_max_attempts', 50)),
            int(cfg.get('native_weight_cap', 600)),
            ledger_path=cfg.get('acquisition_ledger'),
            run_id=cfg.get('c04_run_id') or cfg['run_id'],
            run_max_attempts=cfg.get('run_max_attempts'),
            domain_caps=cfg.get('domain_caps'),
        )
    v4_path = cfg.get('collector_v4_path')
    live_out = cfg.get('live_output_dir') or (str(Path(cfg['output_dir']) / 'live') if (cfg.get('output_dir') and (native_client is not None or v4_path)) else None)
    ws = C04Workspace(
        cfg['case_root'],
        run_id=cfg['run_id'],
        cutoff_ms=int(cfg['cutoff_ms']),
        handover_sha256=cfg['handover_sha256'],
        decision_ms=decision_ms,
        reader=reader,
        snapshot=snapshot,
        chart_dir=cfg.get('chart_dir'),
        authorized_handles=cfg.get('authorized_handles') or (),
        direct_image_transport_verified=bool(cfg.get('direct_image_transport_verified', False)),
        require_two_book=_rtb,release_version=_rv,
        native_client=native_client,
        collector_v4_path=v4_path,
        live_output_dir=live_out,
    )
    return ws, snapshot


def _safe_args(tool,args):
    # Allowlisted identifiers/selectors only; no prose, payloads, paths or raw drafts.
    try:a=normalize(tool,args)
    except ValueError:a=dict(args)
    allowed=set(SCHEMAS.get(tool,{}).get('properties',{}))|({'draft'} if tool=='write-bundle' else set())
    out={'argument_keys':sorted(set(a)&allowed),'unrecognized_key_count':len(set(a)-allowed),'argument_sha256':hashlib.sha256(json.dumps(a,sort_keys=True,ensure_ascii=False,allow_nan=False).encode()).hexdigest()}
    for key in ('handle_id','symbol','lane','bars','full','full_receipt','include_oi','opportunity_id','name','direction'):
        v=a.get(key)
        if type(v) in (bool,int) or isinstance(v,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',v):out[key]=v
    if isinstance(a.get('fields'),list):
        out['field_count']=len(a['fields'])
        out['field_selectors']=[v for v in a['fields'][:64] if isinstance(v,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}',v)]
    if isinstance(a.get('requests'),list):out['request_count']=len(a['requests'])
    return out


def _append_trace(cfg, tool, is_err, err_msg, elapsed_ms, out_bytes, args):
    out_dir = Path(cfg['output_dir']).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / 'c04_tool_trace.jsonl'
    with open(trace_path, 'a', encoding='utf-8') as tf:
        tf.write(json.dumps({
            'ts_ms': int(time.time() * 1000),
            'tool': tool,
            'is_error': is_err,
            'error_msg': err_msg,
            'elapsed_ms': elapsed_ms,
            'output_bytes': out_bytes,
            'arguments': _safe_args(tool,args),
        }, ensure_ascii=False) + '\n')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', required=True)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list-tools')
    for subcmd in ('call', 'write-bundle'):
        cp = sub.add_parser(subcmd)
        if subcmd == 'call':
            cp.add_argument('tool')
        else:
            cp.add_argument('--bundle-name', default='c04_offline_bundle')
        grp = cp.add_mutually_exclusive_group()
        grp.add_argument('--args-json')
        grp.add_argument('--args-file')
        grp.add_argument('--args-stdin', action='store_true')

    a = p.parse_args(argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')

    if a.cmd == 'list-tools':
        print(dump([{'name': n, 'description': d, 'input_schema':schema_for(n)} for n, d in TOOL_SPECS]), end='')
        return

    cfg = read_json(a.config)
    args = _load_args(a, p)
    ws, snap = _build_workspace(cfg)
    t0 = time.monotonic()
    tool_label = a.tool if a.cmd == 'call' else 'write-bundle'
    try:
        if a.cmd == 'call':
            res = ws.dispatch(a.tool, args)
            out_text = res if isinstance(res, str) else dump(res)
        else:
            draft = args.get('draft', args)
            receipt = ws.dispatch('validate_draft', {'draft': draft,'full_receipt':True})
            out_root = Path(cfg['output_dir']).resolve()
            bname = a.bundle_name
            if not bname or '/' in bname or '\\' in bname or '..' in bname:
                raise ValueError('bundle-name must be a single safe directory name')
            dest = (out_root / bname).resolve()
            if dest.parent != out_root:
                raise ValueError('bundle destination escaped bound output_dir')
            manifest = write_bundle(dest, draft, receipt)
            out_text = dump({'bundle_dir': str(dest), 'manifest': manifest, 'validation': compact_receipt(receipt)})
        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
        _append_trace(cfg, tool_label, False, None, elapsed_ms, len(out_text.encode('utf-8')), args)
        print(out_text, end='' if out_text.endswith('\n') else '\n')
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
        msg = sanitize_error_message(f'{type(exc).__name__}: {exc}', max_len=240)
        _append_trace(cfg, tool_label, True, msg, elapsed_ms, len(msg.encode('utf-8')), args)
        print(json.dumps({'error': msg}), file=sys.stderr)
        sys.exit(2)
    finally:
        if snap is not None:
            snap.close()
        if getattr(ws, 'native_client', None) is not None:
            led = getattr(ws.native_client, 'ledger', None)
            if led is not None:
                try:
                    led.flush_transfers()
                except OSError:
                    pass
            tr = getattr(ws.native_client, 'transport', None)
            if tr is not None and callable(getattr(tr, 'close', None)):
                tr.close()


if __name__ == '__main__':
    main()
