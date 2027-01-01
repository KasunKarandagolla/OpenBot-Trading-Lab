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
from c04_context import EvidenceReader, read_json, parse_json, _case_path
from c04_frozen import FrozenSnapshot
from c04_offline import write_bundle, dump
from c04_workspace import C04Workspace
from c04_tool_schema import schema_for,normalize,SCHEMAS,validate_artifact_view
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
    ('evaluate_scenarios_batch', 'Batch deterministic scenario economics (geometry, carry, friction, adjusted, multi-target partial exits, sizing, comparative entries) using c05_semantics parity.'),
    ('bps_to_pct', 'Convert basis points to percentage (12 bps = 0.12%).'),
    ('pct_to_bps', 'Convert percentage to basis points (0.12% = 12 bps).'),
    ('count_claim', 'Check matched-anchor above/below count claim against measurement.'),
    ('watermark', 'Compute later local close relation against a higher-TF boundary (diagnostic only).'),
    ('frozen_measures_batch', 'Batch selected frozen measurements (1–32 windows); same numerical semantics.'),
    ('frozen_measures', 'Compute Wilder ATR, signed efficiency, and causal swings from frozen snapshot.'),
    ('frozen_bars', 'Read contiguous closed bars from frozen snapshot up to source cutoff.'),
 ('frozen_structure','Read snapshot-bound causal structural evidence and optional on-demand derived views (eqh_eql, ifvg, ob_origin, breaker, dealing_range).'),
    ('frozen_chart', 'Render neutral closed-bar PNG outside the frozen run. Optional enhanced=true returns a verified exact JSON sidecar.'),
    ('frozen_microstructure', 'Compute native-Python anchored daily/weekly VWAP, bar-approximated VP, and candle taker-delta proxy from evidence_snapshot.sqlite.'),
    ('handoff_freshness', 'Compute advisory elapsed-time and bars-elapsed freshness telemetry between source_cutoff_ms and decision_ms.'),
    ('build_c1_packet', 'Build thesis-free C1 visual packet from charts in bound chart_dir.'),
    ('record_c2_adjudication', 'Record C2 numerical adjudication for material visual findings.'),
    ('validate_draft', 'Validate openbot-c04-handover-v1-draft and compute geometry/blockers.'),
    ('live_price_and_bars', 'Fetch current closed klines (up to as_of_ms/decision_ms) and optional live ticker through shared bounded client; registers handle separately from frozen snapshot.'),
    ('live_positioning', 'Fetch fresh OI/oi_live/funding/LS positioning evaluated relative to as_of_ms/decision_ms (plus optional fundingInfo/premiumIndex cadence snapshot).'),
    ('live_l2_depth', 'Fetch live public Binance Futures L2 depth slippage curve with live_observed_ms provenance through shared bounded client.'),
    ('live_v4_cards', 'Read current Collector V4 WAL cards (profile/flow/benchmark/daily) with coverage, gaps, shard health and provenance.'),
    ('live_v4_primitives', 'Reduce permitted V4/native handles without network access. Use detailed profile cards for horizontal imbalance or extreme-price aggression, and consecutive flow cards for persistence.'),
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


def _extract_prior_revisions_strict(reg_obj, source_label):
    """Strictly extract prior C04 opportunity revisions from intelligence_state.json (RC6-V09).

    Never silently swallows corrupted or malformed prior state: raises ValueError explicitly
    so both `validate_draft` and `write-bundle` share identical, deterministic revision enforcement.
    """
    import c04_state as _c04st
    if not isinstance(reg_obj, dict):
        raise ValueError(f'corrupted_prior_state ({source_label}): expected JSON object')
    c04_sec = reg_obj.get(_c04st.C04_STATE_KEY)
    if c04_sec is None:
        return {}
    if not isinstance(c04_sec, dict):
        raise ValueError(f'corrupted_prior_state ({source_label}): {_c04st.C04_STATE_KEY} must be JSON object')
    hist = c04_sec.get('history')
    if hist is None:
        return {}
    if not isinstance(hist, list):
        raise ValueError(f'corrupted_prior_state ({source_label}): {_c04st.C04_STATE_KEY}.history must be list')
    try:
        prior_latest = _c04st.latest_dossiers_by_id(c04_sec)
    except Exception as exc:
        raise ValueError(f'corrupted_prior_state ({source_label}): failed reading prior dossiers: {exc}') from exc
    out = {}
    for oid, d in prior_latest.items():
        if not isinstance(d, dict) or type(d.get('revision')) is not int or d['revision'] < 1:
            raise ValueError(f'corrupted_prior_state ({source_label}): invalid prior dossier revision for {oid!r}')
        out[str(oid)] = int(d['revision'])
    return out


def _shadow_capacity(cfg):
    """Read current, worker-bound shadow capacity without a write or a market request."""
    import sqlite3
    from c05_state_store import C05StateStore

    path = cfg.get('shadow_capacity_db')
    now = time.time_ns() // 1_000_000
    if not path or cfg.get('clock_mode') != 'live_advancing':
        return {'status': 'unavailable', 'reason': 'no_owner_bound_live_capacity'}
    try:
        store = C05StateStore(path, read_only=True)
        policy = store.get_meta('shadow_capacity_policy') or {}
        heartbeat = store.get_meta('worker_lifecycle_heartbeat') or {}
        ts = heartbeat.get('ts_ms')
        if (heartbeat.get('status') != 'running' or type(ts) is not int
                or not 0 <= now - ts <= 180_000 or heartbeat.get('pid') != policy.get('pid')):
            return {'status': 'unavailable', 'reason': 'no_current_worker_policy'}
        capacity = store.get_portfolio_risk_summary(
            max_portfolio_risk_usd=policy['max_portfolio_risk_usd'],
            max_cluster_risk_usd=policy['max_cluster_risk_usd'],
        )
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return {'status': 'unavailable', 'reason': 'shadow_capacity_read_failed'}
    return {'status': 'available', 'as_of_ms': now, 'scope': 'local_shadow_portfolio', **capacity}


def _build_workspace(cfg, *, config_path=None):
    decision_ms = int(cfg['decision_ms'])
    reader = None
    prior_revs = None
    pinned_src = cfg.get('pinned_registry_path')
    req_pin = bool(cfg.get('require_pinned_registry', False))
    if req_pin and (not pinned_src or not cfg.get('pinned_registry_sha256')):
        raise ValueError('production C04 config requires both pinned_registry_path and pinned_registry_sha256')
    pinned_bytes = None
    if pinned_src:
        pp = Path(pinned_src)
        if not pp.is_file():
            raise ValueError(f'pinned registry missing: {pinned_src}')
        exp_sha = cfg.get('pinned_registry_sha256')
        if not exp_sha:
            raise ValueError('pinned_registry_sha256 required whenever pinned_registry_path is configured')
        pinned_bytes = pp.read_bytes()
        if hashlib.sha256(pinned_bytes).hexdigest() != exp_sha:
            raise ValueError(f'pinned registry digest mismatch: expected {exp_sha}')
        reg_src = pinned_src
    else:
        reg_src = cfg.get('registry_path')
    if reg_src:
        if not cfg.get('runs_root'):
            raise ValueError('runs_root required with registry_path')
        reg_p = Path(reg_src)
        if not reg_p.is_file():
            raise ValueError(f'unreadable_prior_state: registry_path not found: {reg_src}')
        try:
            reg = parse_json(pinned_bytes.decode('utf-8-sig')) if pinned_bytes is not None else read_json(reg_src)
        except Exception as exc:
            raise ValueError(f'corrupted_or_unreadable_prior_state ({reg_src}): {exc}') from exc
        exp_rev = cfg.get('base_state_revision')
        if exp_rev is not None and isinstance(reg, dict) and 'revision' in reg and reg.get('revision') != exp_rev:
            raise ValueError(f"C04 registry revision drift: expected {exp_rev}, observed {reg.get('revision')}")
        prior_revs = _extract_prior_revisions_strict(reg, reg_src)
        reader = EvidenceReader(reg.get('evidence_registry', reg), cfg['runs_root'], decision_ms)
    elif cfg.get('prior_state_path'):
        ps_path = Path(cfg['prior_state_path'])
        if not ps_path.is_file():
            raise ValueError(f'unreadable_prior_state: prior_state_path not found: {ps_path}')
        try:
            ps_obj = read_json(ps_path)
        except Exception as exc:
            raise ValueError(f'corrupted_or_unreadable_prior_state ({ps_path}): {exc}') from exc
        prior_revs = _extract_prior_revisions_strict(ps_obj, ps_path)
    snapshot = None
    if cfg.get('snapshot_dir'):
        _out = cfg.get('output_dir')
        snapshot = FrozenSnapshot(
            cfg['snapshot_dir'],
            expected_run_id=cfg['run_id'],
            expected_cutoff_ms=int(cfg['cutoff_ms']),
            expected_sha256=cfg.get('snapshot_sha256'),
            cache_dir=(str(Path(_out) / 'feature_cache') if _out else None),
            enable_stamp_cache=(cfg.get('enable_read_cache', True) is not False),
        )
    _rv = cfg.get('release_version')
    _rtb = cfg.get('require_two_book', False)
    if type(_rtb) is not bool:raise ValueError('require_two_book in owner config must be boolean')
    _m = re.match(r'^(\d+)\.(\d+)\.(\d+)', _rv) if isinstance(_rv,str) else None
    if _m and (int(_m.group(1)),int(_m.group(2)),int(_m.group(3)))>=(1,3,0) and _rtb is not True:raise ValueError('owner-enforced Two-Book: v1.3 config must bind require_two_book=true')
    native_client = None
    if cfg.get('live_native_enabled') is True:
        import c03_acquisition as _acq
        # WP4 4.05: Raise C04 native attempt cap default from 50 -> 120 so multi-candidate
        # live verification (9-12 symbols) never exhausts prematurely while weight cap (600/m) still binds.
        native_client = _acq.public_client(
            int(cfg.get('native_max_attempts', 120)),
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
        clock_mode=cfg.get('clock_mode'),
        config_path=config_path or cfg.get('_config_path'),
        prior_revisions_by_id=prior_revs,
    )
    ws.structural_index_enabled = cfg.get('structural_index_enabled', True) is True
    if type(cfg.get('initial_decision_ms')) is int and cfg['initial_decision_ms'] <= ws.effective_decision_ms:
        ws.initial_decision_ms = cfg['initial_decision_ms']
    ws.funding_info_cache_path = (
        cfg.get('funding_info_cache_path')
        or (str(Path(cfg['registry_path']).resolve().parent / 'funding_info_cache.json') if cfg.get('registry_path') else None)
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


_STAGE_BY_TOOL = {
    'live_price_and_bars': 'native_acquisition',
    'live_positioning': 'native_acquisition',
    'live_l2_depth': 'native_acquisition',
    'context': 'evidence_retrieval',
    'candidate': 'evidence_retrieval',
    'report': 'evidence_retrieval',
    'evidence_status': 'evidence_retrieval',
    'artifact': 'evidence_retrieval',
    'artifact_unqualified': 'evidence_retrieval',
    'live_v4_cards': 'evidence_retrieval',
    'frozen_bars': 'evidence_retrieval',
    'geometry': 'local_compute',
    'carry': 'local_compute',
    'settlements': 'local_compute',
    'friction': 'local_compute',
    'adjusted': 'local_compute',
    'evaluate_scenarios_batch': 'local_compute',
    'bps_to_pct': 'local_compute',
    'pct_to_bps': 'local_compute',
    'count_claim': 'local_compute',
    'watermark': 'local_compute',
    'handoff_freshness': 'local_compute',
    'frozen_measures': 'local_compute',
    'frozen_measures_batch': 'local_compute',
    'frozen_microstructure': 'local_compute',
    'live_v4_primitives': 'local_compute',
    'frozen_chart': 'artifact_generation',
    'build_c1_packet': 'artifact_generation',
    'record_c2_adjudication': 'artifact_generation',
    'validate_draft': 'publication',
    'write-bundle': 'handover',
}

# Only immutable, hash-bound read calls are eligible for safe session memoization.
# Live network calls, chart renders, validation, and bundle writes are never cached.
_CACHEABLE_READ_TOOLS = frozenset((
    'artifact',
    'evidence_status',
    'candidate',
    'context',
    'report',
    'frozen_measures',
    'frozen_measures_batch',
    'frozen_microstructure',
    'frozen_bars',
    'handoff_freshness',
))
_FROZEN_READ_TOOLS = frozenset(('frozen_measures', 'frozen_measures_batch', 'frozen_microstructure', 'frozen_bars'))
_INHERITED_READ_TOOLS = frozenset(('candidate', 'report'))


def classify_tool_stage(tool):
    """Map a tool name to its performance instrumentation stage."""
    return _STAGE_BY_TOOL.get(tool, 'tool_execution')


def _file_sha256_safe(path, *, max_bytes=4 * 1024 * 1024):
    """Return hex SHA-256 of a small file, or ('missing', None) / ('error', None)."""
    p = Path(path)
    try:
        if not p.is_file():
            return 'missing', None
        if p.stat().st_size > max_bytes:
            return 'oversized', None
        return 'ok', hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return 'error', None


def _live_registry_fingerprint(cfg):
    live_dir = cfg.get('live_output_dir')
    if not live_dir and cfg.get('output_dir'):
        cand = Path(cfg['output_dir']) / 'live'
        if cand.is_dir():
            live_dir = str(cand)
    if not live_dir:
        return 'none', None
    return _file_sha256_safe(Path(live_dir) / 'live_evidence_registry.json')


def _read_cache_scope_key(cfg, *, live_reg_sha=None):
    return {
        'cache_contract': 2,
        'release_version': cfg.get('release_version'),
        'run_id': cfg.get('run_id'),
        'c04_run_id': cfg.get('c04_run_id'),
        'cutoff_ms': cfg.get('cutoff_ms'),
        'decision_ms': cfg.get('decision_ms'),
        'effective_decision_ms': cfg.get('effective_decision_ms', cfg.get('decision_ms')),
        'clock_mode': cfg.get('clock_mode'),
        'handover_sha256': cfg.get('handover_sha256'),
        'snapshot_sha256': cfg.get('snapshot_sha256'),
        'pinned_registry_sha256': cfg.get('pinned_registry_sha256'),
        'base_state_revision': cfg.get('base_state_revision'),
        'authorized_handles': sorted(str(h) for h in (cfg.get('authorized_handles') or ())),
        'live_registry_sha256': live_reg_sha,
    }


_REGISTRY_DEPENDENT_TOOLS = frozenset((
    'artifact',
    'evidence_status',
    'context',
    'candidate',
    'report',
))


def _read_cache_lookup(cfg, tool, args):
    """Return (cache_key, cached_text) for a fresh compatible read hit, else (cache_key, None)."""
    if tool not in _CACHEABLE_READ_TOOLS or cfg.get('enable_read_cache', True) is False:
        return None, None
    # Require pinned registry digest for any tool embedding mutable registry, dossier, or evidence state.
    if tool in _REGISTRY_DEPENDENT_TOOLS and not cfg.get('pinned_registry_sha256'):
        return None, None
    if cfg.get('pinned_registry_path'):
        pin_status, pin_sha = _file_sha256_safe(cfg['pinned_registry_path'])
        if pin_status != 'ok' or pin_sha != cfg.get('pinned_registry_sha256'):
            return None, None
        if tool in ('artifact', 'evidence_status', 'context'):
            # These responses can assert current authoritative eligibility.
            # Resolve and verify the artifact and its dependency closure live.
            return None, None
    if tool == 'candidate' and cfg.get('snapshot_dir') and cfg.get('structural_index_enabled', True):
        return None, None  # now contains clock-qualified structural evidence
    if tool in ('candidate', 'context') and not cfg.get('handover_sha256'):
        return None, None
    dep_digests = {}
    if tool in _FROZEN_READ_TOOLS:
        if not cfg.get('snapshot_sha256'):
            return None, None
        # Only the sealed snapshot, not the live decision clock or registry,
        # determines these rows. A changed/replaced snapshot forces full validation.
        scope = {key: cfg.get(key) for key in ('release_version', 'run_id', 'c04_run_id', 'cutoff_ms', 'snapshot_sha256')}
        scope['cache_contract'] = 3
        if not cfg.get('snapshot_dir'):
            return None, None
        from c04_context import sha256 as snapshot_digest
        snapshot = Path(cfg['snapshot_dir']).resolve() / 'evidence_snapshot.sqlite'
        try:
            if snapshot.is_symlink() or any(Path(str(snapshot) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
                return None, None
            digest = snapshot_digest(snapshot)
            manifest_status, manifest_sha = _file_sha256_safe(snapshot.parent / 'run_manifest.json')
        except OSError:
            return None, None
        if digest != cfg['snapshot_sha256'] or manifest_status != 'ok':
            return None, None
        dep_digests['snapshot_file'] = (str(snapshot), digest)
        dep_digests['snapshot_manifest'] = manifest_sha
    elif tool in _INHERITED_READ_TOOLS:
        scope = {key: cfg.get(key) for key in ('release_version', 'run_id', 'c04_run_id', 'cutoff_ms', 'handover_sha256', 'pinned_registry_sha256')}
        scope['cache_contract'] = 2
    else:
        live_st, live_sha = _live_registry_fingerprint(cfg)
        if live_st in ('error', 'oversized'):
            return None, None
        scope = _read_cache_scope_key(cfg, live_reg_sha=live_sha)
    case_root = cfg.get('case_root')
    if case_root and tool in ('candidate', 'context', 'report'):
        cr_path = Path(case_root).resolve()
        dep_digests['case_root'] = str(cr_path)
        if not (cr_path / 'c03_handover.json').is_file():
            for relative in ('owner/state.json', 'run_manifest.json'):
                dep_status, dep_hash = _file_sha256_safe(cr_path / relative)
                if dep_status in ('error', 'oversized'):
                    return None, None
                dep_digests[relative] = dep_hash
        if tool in ('candidate', 'context'):
            hpath = cr_path / 'c03_handover.json'
            if not hpath.is_file():
                hpath = cr_path / 'research' / 'c03_out' / 'c03_handover.json'
            hst, hsha = _file_sha256_safe(hpath)
            if hst in ('error', 'oversized'):
                return None, None
            dep_digests['handover_live_sha256'] = hsha if hst == 'ok' else None
        elif tool == 'report' and isinstance(args.get('name'), str):
            rname = args['name']
            if not rname or '/' in rname or '\\' in rname or '..' in rname:
                return None, None
            try:
                rp = _case_path(cr_path, rname)
            except (OSError, KeyError, ValueError):
                if cfg.get('pinned_registry_path'):
                    return None, None
                # Portable fixture layout can be used before handover exists.
                rp = (cr_path / rname).resolve()
            if cr_path not in rp.parents:
                return None, None
            rst, rsha = _file_sha256_safe(rp)
            if rst in ('error', 'oversized'):
                return None, None
            dep_digests['report_live_sha256'] = rsha if rst == 'ok' else None
    norm = _safe_args(tool, args)
    key_obj = {
        'scope': scope,
        'deps': dep_digests,
        'tool': tool,
        'arg_sha256': norm['argument_sha256'],
    }
    cache_key = hashlib.sha256(json.dumps(key_obj, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
    out_dir = cfg.get('output_dir')
    if not out_dir:
        return cache_key, None
    cpath = Path(out_dir).resolve() / 'c04_read_cache' / f'{cache_key}.json'
    if not cpath.is_file():
        return cache_key, None
    try:
        rec = json.loads(cpath.read_text(encoding='utf-8'))
        if rec.get('cache_key') == cache_key and isinstance(rec.get('output_text'), str):
            return cache_key, rec['output_text']
    except (OSError, ValueError, TypeError):
        return cache_key, None
    return cache_key, None


def _read_cache_store(cfg, cache_key, tool, out_text):
    if not cache_key or tool not in _CACHEABLE_READ_TOOLS or cfg.get('enable_read_cache', True) is False:
        return
    out_dir = cfg.get('output_dir')
    if not out_dir:
        return
    # Avoid caching oversized blobs redundantly on disk.
    if len(out_text.encode('utf-8')) > 2 * 1024 * 1024:
        return
    cdir = Path(out_dir).resolve() / 'c04_read_cache'
    tmp = None
    try:
        import os as _os, uuid as _uuid
        cdir.mkdir(parents=True, exist_ok=True)
        cpath = cdir / f'{cache_key}.json'
        payload = json.dumps({'cache_key': cache_key, 'tool': tool, 'ts_ms': int(time.time() * 1000), 'output_text': out_text}, ensure_ascii=False)
        tmp = cdir / f'.{cache_key[:12]}.{_uuid.uuid4().hex[:8]}.tmp'
        with tmp.open('x', encoding='utf-8', newline='\n') as fh:
            fh.write(payload)
            fh.flush()
        _os.replace(tmp, cpath)
        tmp = None
        sized = []
        for p in cdir.glob('*.json'):
            try:
                sized.append((p.stat().st_mtime_ns, p))
            except FileNotFoundError:
                continue
        if len(sized) > 256:
            sized.sort(key=lambda item: item[0])
            for _mtime, old in sized[:len(sized) - 256]:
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


def _find_duplicate_ts(trace_path, tool, arg_sha256):
    if not trace_path.is_file():
        return None
    try:
        with open(trace_path, 'r', encoding='utf-8') as rtf:
            for line in rtf:
                line = line.strip()
                if not line:
                    continue
                try:
                    prev = json.loads(line)
                except ValueError:
                    continue
                if prev.get('tool') == tool and (prev.get('arguments') or {}).get('argument_sha256') == arg_sha256:
                    return prev.get('ts_ms')
    except OSError:
        return None
    return None


def _append_trace(cfg, tool, is_err, err_msg, elapsed_ms, out_bytes, args, *, cache_hit=False, workspace_setup_ms=None):
    out_dir = Path(cfg['output_dir']).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    trace_path = out_dir / 'c04_tool_trace.jsonl'
    safe = _safe_args(tool, args)
    dup_of_ts = _find_duplicate_ts(trace_path, tool, safe['argument_sha256'])
    from diagnostic_spans import append_jsonl_locked
    append_jsonl_locked(trace_path, {
        'ts_ms': int(time.time() * 1000),
        'tool': tool,
        'stage': classify_tool_stage(tool),
        'is_error': is_err,
        'error_msg': err_msg,
        'workspace_setup_ms': workspace_setup_ms,
        'elapsed_ms': elapsed_ms,
        'output_bytes': out_bytes,
        'cache_hit': bool(cache_hit),
        'is_duplicate_query': dup_of_ts is not None,
        'duplicate_of_ts_ms': dup_of_ts,
        'arguments': safe,
    })


def summarize_tool_trace(trace_path):
    """Aggregate stage-level performance telemetry from c04_tool_trace.jsonl.

    Never invents unavailable LLM token or USD cost telemetry.
    """
    p = Path(trace_path)
    if not p.is_file():
        return {'status': 'missing', 'total_calls': 0}
    rows = []
    malformed_line_numbers = []
    with open(p, 'r', encoding='utf-8') as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
                else:
                    malformed_line_numbers.append(lineno)
            except ValueError:
                malformed_line_numbers.append(lineno)
    by_stage = {}
    by_tool = {}
    bytes_by_tool = {}
    seen_sigs = set()
    dupes = 0
    cache_hits = 0
    errors = 0
    total_ms = 0.0
    total_bytes = 0
    for r in rows:
        t = r.get('tool') or 'unknown'
        st = r.get('stage') or classify_tool_stage(t)
        ms = float(r.get('elapsed_ms') or 0.0)
        ob = int(r.get('output_bytes') or 0)
        total_ms += ms
        total_bytes += ob
        by_tool[t] = by_tool.get(t, 0) + 1
        bytes_by_tool[t] = bytes_by_tool.get(t, 0) + ob
        st_rec = by_stage.setdefault(st, {'calls': 0, 'elapsed_ms': 0.0, 'output_bytes': 0, 'errors': 0, 'cache_hits': 0})
        st_rec['calls'] += 1
        st_rec['elapsed_ms'] = round(st_rec['elapsed_ms'] + ms, 2)
        st_rec['output_bytes'] += ob
        if r.get('is_error'):
            errors += 1
            st_rec['errors'] += 1
        if r.get('cache_hit'):
            cache_hits += 1
            st_rec['cache_hits'] += 1
        sig = (t, (r.get('arguments') or {}).get('argument_sha256'))
        if sig[1] is not None:
            if sig in seen_sigs:
                dupes += 1
            else:
                seen_sigs.add(sig)
    from diagnostic_spans import merge_intervals
    intervals = []
    for r in rows:
        ts = r.get('ts_ms')
        el = r.get('elapsed_ms')
        if isinstance(ts, int) and isinstance(el, (int, float)) and el >= 0:
            intervals.append((int(ts - el), int(ts)))
    merged = merge_intervals(intervals)
    merged_elapsed_ms = round(sum(e - s for s, e in merged), 2) if merged else 0.0
    span_ms = (rows[-1]['ts_ms'] - rows[0]['ts_ms']) if len(rows) >= 2 and isinstance(rows[0].get('ts_ms'), int) and isinstance(rows[-1].get('ts_ms'), int) else None
    return {
        'schema': 'openbot-tool-trace-summary-v1',
        'status': 'measured',
        'trace_integrity': 'ok' if not malformed_line_numbers else 'degraded_malformed_lines',
        'malformed_line_count': len(malformed_line_numbers),
        'malformed_line_numbers': malformed_line_numbers,
        'total_calls': len(rows),
        'error_count': errors,
        'duplicate_calls': dupes,
        'cache_hits': cache_hits,
        'total_elapsed_ms': round(total_ms, 2),
        'merged_elapsed_ms': merged_elapsed_ms,
        'wall_span_ms': span_ms,
        'total_output_bytes': total_bytes,
        'by_stage': by_stage,
        'by_tool': by_tool,
        'bytes_by_tool': bytes_by_tool,
        'phase_boundaries': {
            'c03_shortlist_ms': None,
            'c04_first_validated_ms': next((r.get('ts_ms') for r in rows if r.get('tool') == 'validate_draft' and not r.get('is_error')), None),
            'cutoff_to_publish_ms': None,
            'first_actionable_plan_ms': None,
            'c05_lifecycle_ms': None,
            'bandwidth_reserved_bytes': None,
            'bandwidth_actual_bytes': None,
        },
        'llm_usage': {
            'provider': None,
            'model': None,
            'effort': None,
            'ttft_ms': None,
            'duration_ms': None,
            'retry_count': None,
            'quota_status': None,
            'network_bytes_rx': None,
            'network_bytes_tx': None,
            'prompt_tokens': None,
            'completion_tokens': None,
            'estimated_usd': None,
            'usage_source': 'unavailable_from_openbot_host',
        },
    }



def build_c04_schema_summary() -> str:
    """Generate a compact, version-aligned C04 CLI argument summary from live TOOL_SPECS/SCHEMAS."""
    parts = []
    for name, _desc in TOOL_SPECS:
        sc = schema_for(name) or {}
        req = list(sc.get('required') or [])
        opt = [k for k in (sc.get('properties') or {}) if k not in req]
        sig = ','.join(req + [f'{k}?' for k in opt[:3]])
        parts.append(f'{name}({sig})')
    parts.append('batch(calls)')
    parts.append('write-bundle(draft,bundle-name?)')
    return 'C04 CLI: ' + '; '.join(parts)


_BATCH_ALLOWED_READ_TOOLS = frozenset((
    'capabilities', 'context', 'candidate', 'report', 'evidence_status',
    'artifact', 'artifact_unqualified', 'geometry', 'carry', 'settlements',
    'friction', 'adjusted', 'evaluate_scenarios_batch', 'bps_to_pct', 'pct_to_bps',
    'count_claim', 'watermark', 'frozen_measures', 'frozen_microstructure',
    'frozen_bars', 'frozen_measures_batch', 'frozen_chart', 'handoff_freshness',
    'live_v4_primitives',
))

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', required=True)
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list-tools')
    sub.add_parser('schema-summary')
    bp = sub.add_parser('batch')
    bgrp = bp.add_mutually_exclusive_group()
    bgrp.add_argument('--args-json')
    bgrp.add_argument('--args-file')
    bgrp.add_argument('--args-stdin', action='store_true')
    for subcmd in ('call', 'write-bundle'):
        cp = sub.add_parser(subcmd)
        if subcmd == 'call':
            cp.add_argument('tool')
            cp.add_argument('--force-full', action='store_true')
            cp.add_argument('--dedup-receipt', action='store_true')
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

    if a.cmd == 'schema-summary':
        print(build_c04_schema_summary())
        return

    cfg_path = str(Path(a.config).resolve())
    cfg = read_json(cfg_path)
    if isinstance(cfg, dict):
        cfg['_config_path'] = cfg_path
    args = _load_args(a, p)
    t0 = time.monotonic()
    tool_label = a.tool if a.cmd == 'call' else 'write-bundle'
    cache_key = None
    if a.cmd == 'batch':
        calls = args.get('calls') if isinstance(args, dict) else None
        if not isinstance(calls, list) or not (1 <= len(calls) <= 64):
            p.error('batch requires {"calls": [...]} with 1 to 64 call objects')
        ws = None
        snap = None
        setup_ms = None
        try:
            results = []
            for item in calls:
                t_call = time.monotonic()
                tname = item.get('tool') if isinstance(item, dict) else None
                targs = (item.get('args') if isinstance(item, dict) and isinstance(item.get('args'), dict) else ({} if not isinstance(item, dict) or item.get('args') is None else None))
                if not isinstance(item, dict) or tname is None:
                    err_msg = 'batch item missing required "tool" key; expected {"calls":[{"tool":"<tool_name>","args":{...}}]}'
                    _append_trace(cfg, 'unknown', True, err_msg, round((time.monotonic() - t_call) * 1000, 2), 0, targs if isinstance(targs, dict) else {})
                    results.append({'tool': None, 'ok': False, 'error': err_msg})
                    continue
                if not isinstance(tname, str) or tname not in _BATCH_ALLOWED_READ_TOOLS:
                    err_msg = f'batch only permits read-only C04 tools (plus frozen_chart and non-persisting live_v4_primitives); rejected {tname!r}'
                    _append_trace(cfg, str(tname or 'unknown'), True, err_msg, round((time.monotonic() - t_call) * 1000, 2), 0, targs if isinstance(targs, dict) else {})
                    results.append({'tool': tname, 'ok': False, 'error': err_msg})
                    continue
                if targs is None:
                    err_msg = f"batch call for '{tname}' requires args to be a JSON object"
                    _append_trace(cfg, tname, True, err_msg, round((time.monotonic() - t_call) * 1000, 2), 0, {})
                    results.append({'tool': tname, 'ok': False, 'error': err_msg})
                    continue
                if tname == 'live_v4_primitives' and 'persist' in targs:
                    persist_val = targs.get('persist')
                    if persist_val is not None and (type(persist_val) is not bool or persist_val):
                        err_msg = (
                            'batch only permits non-persisting live_v4_primitives; '
                            f'persist must be omitted or false, got {persist_val!r}'
                        )
                        _append_trace(cfg, tname, True, err_msg, round((time.monotonic() - t_call) * 1000, 2), 0, targs)
                        results.append({'tool': tname, 'ok': False, 'error': err_msg})
                        continue
                ckey = None
                if not (tname == 'capabilities' and cfg.get('shadow_capacity_db')):
                    ckey, ctext = _read_cache_lookup(cfg, tname, targs)
                    if ctext is not None:
                        try:
                            cres = json.loads(ctext)
                        except ValueError:
                            cres = ctext
                        _append_trace(cfg, tname, False, None, round((time.monotonic() - t_call) * 1000, 2), len(ctext.encode('utf-8')), targs, cache_hit=True)
                        results.append({'tool': tname, 'ok': True, 'result': cres, 'cache_hit': True})
                        continue
                try:
                    if tname in ('artifact', 'artifact_unqualified'):
                        validate_artifact_view(targs)
                    if ws is None:
                        ws_t0 = time.monotonic()
                        ws, snap = _build_workspace(cfg)
                        setup_ms = round((time.monotonic() - ws_t0) * 1000, 2)
                        call_ws_ms = setup_ms
                    else:
                        call_ws_ms = 0.0
                    res = ws.dispatch(tname, targs)
                    if tname == 'capabilities':
                        res['portfolio_risk_capacity'] = _shadow_capacity(cfg)
                    res_text = res if isinstance(res, str) else dump(res)
                    if ckey is not None:
                        _read_cache_store(cfg, ckey, tname, res_text)
                    res_bytes = len(res_text.encode('utf-8'))
                    _append_trace(cfg, tname, False, None, round((time.monotonic() - t_call) * 1000, 2), res_bytes, targs, workspace_setup_ms=call_ws_ms)
                    results.append({'tool': tname, 'ok': True, 'result': res})
                except Exception as exc:
                    _append_trace(cfg, tname, True, str(exc), round((time.monotonic() - t_call) * 1000, 2), 0, targs)
                    results.append({'tool': tname, 'ok': False, 'error': str(exc)})
            out_text = dump({'schema': 'openbot-c04-batch-v1', 'count': len(results), 'results': results})
            print(out_text, end='' if out_text.endswith('\n') else '\n')
            return
        finally:
            if snap is not None:
                snap.close()

    if a.cmd == 'call' and not getattr(a, 'force_full', False) and not (a.tool == 'capabilities' and cfg.get('shadow_capacity_db')):
        cache_key, cached_text = _read_cache_lookup(cfg, a.tool, args)
        if cached_text is not None:
            elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
            if getattr(a, 'dedup_receipt', False):
                receipt = dump({
                    'unchanged': True,
                    'tool': a.tool,
                    'cached_bytes': len(cached_text.encode('utf-8')),
                    'sha256': hashlib.sha256(cached_text.encode('utf-8')).hexdigest(),
                    'note': 'Identical read already cached; pass --force-full to re-emit full payload.',
                })
                _append_trace(cfg, tool_label, False, None, elapsed_ms, len(receipt.encode('utf-8')), args, cache_hit=True)
                print(receipt, end='' if receipt.endswith('\n') else '\n')
                return
            _append_trace(cfg, tool_label, False, None, elapsed_ms, len(cached_text.encode('utf-8')), args, cache_hit=True)
            print(cached_text, end='' if cached_text.endswith('\n') else '\n')
            return
    ws = snap = None
    setup_started = time.monotonic()
    setup_ms = None
    try:
        if tool_label in ('artifact', 'artifact_unqualified'):
            validate_artifact_view(args)
        ws, snap = _build_workspace(cfg)
        setup_ms = round((time.monotonic() - setup_started) * 1000, 2)
        if a.cmd == 'call':
            res = ws.dispatch(a.tool, args)
            if a.tool == 'capabilities':
                res['portfolio_risk_capacity'] = _shadow_capacity(cfg)
            out_text = res if isinstance(res, str) else dump(res)
            if cache_key is not None:
                _read_cache_store(cfg, cache_key, a.tool, out_text)
        else:
            draft = args.get('draft', args)
            # WP4 4.06 + RC6-V09: Deterministically reconcile opportunity revisions against strictly-loaded
            # prior intelligence_state.json before validation & hashing (never swallows corrupted prior state!).
            auto_bumped = {}
            if ws.prior_revisions_by_id:
                from c04_handover import normalize_prior_revisions
                auto_bumped = normalize_prior_revisions(draft, ws.prior_revisions_by_id)
            receipt = ws.dispatch('validate_draft', {'draft': draft,'full_receipt':True})
            if auto_bumped:
                receipt['auto_bumped_revisions'] = auto_bumped
            out_root = Path(cfg['output_dir']).resolve()
            bname = a.bundle_name
            if not bname or '/' in bname or '\\' in bname or '..' in bname:
                raise ValueError('bundle-name must be a single safe directory name')
            dest = (out_root / bname).resolve()
            if dest.parent != out_root:
                raise ValueError('bundle destination escaped bound output_dir')
            manifest = write_bundle(dest, draft, receipt)
            out_text = dump({'bundle_dir': str(dest), 'manifest': manifest, 'validation': compact_receipt(receipt), 'auto_bumped_revisions': auto_bumped})
        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
        _append_trace(cfg, tool_label, False, None, elapsed_ms, len(out_text.encode('utf-8')), args, workspace_setup_ms=setup_ms)
        try:
            if cfg.get('output_dir'):
                import diagnostic_spans as _ds
                e_ms = int(time.time() * 1000)
                _ds.SpanRecorder(Path(cfg['output_dir']).resolve() / 'c04_task_spans.jsonl', run_id=cfg.get('c04_run_id') or cfg.get('run_id'), component='c04_cli').record(
                    tool_label, started_ms=max(0, e_ms - int(round(elapsed_ms))), ended_ms=e_ms, elapsed_ms=elapsed_ms,
                    stage=classify_tool_stage(tool_label), outcome='ok', meta={'output_bytes': len(out_text.encode('utf-8'))},
                )
        except Exception:
            pass
        print(out_text, end='' if out_text.endswith('\n') else '\n')
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000, 2)
        msg = sanitize_error_message(f'{type(exc).__name__}: {exc}', max_len=240)
        _append_trace(cfg, tool_label, True, msg, elapsed_ms, len(msg.encode('utf-8')), args,
                      workspace_setup_ms=setup_ms if setup_ms is not None else round((time.monotonic() - setup_started) * 1000, 2))
        try:
            if cfg.get('output_dir'):
                import diagnostic_spans as _ds
                e_ms = int(time.time() * 1000)
                _ds.SpanRecorder(Path(cfg['output_dir']).resolve() / 'c04_task_spans.jsonl', run_id=cfg.get('c04_run_id') or cfg.get('run_id'), component='c04_cli').record(
                    tool_label, started_ms=max(0, e_ms - int(round(elapsed_ms))), ended_ms=e_ms, elapsed_ms=elapsed_ms,
                    stage=classify_tool_stage(tool_label), outcome='error', error=msg,
                )
        except Exception:
            pass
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
