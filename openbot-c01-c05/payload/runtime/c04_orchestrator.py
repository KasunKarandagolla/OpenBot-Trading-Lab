"""Owner-controlled C01-C03 -> C04 session handoff & publication bridge.

Reuses the immutable 1.2.0-rc3 runtime without modifying release files or exposing
state-write capabilities inside the model-facing C04 CLI (`c04_tool.py`).
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

ORCHESTRATOR_VERSION = '1.4.0-rc7-dev14-c2.2-g2-r1'
DEFAULT_RELEASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_C04_SKILL_NAME = 'openbot-opportunity-research'
DEFAULT_C04_SKILL_ID = 'resolve-enabled-skill-by-name-on-current-agent'
HANDOFF_SCHEMA = 'openbot-c04-session-handoff-v1'
SAFE_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$')


def _bind_release(release_dir=None):
    rel = Path(release_dir or DEFAULT_RELEASE_DIR).resolve()
    rt = rel / 'runtime'
    if not rt.is_dir():
        raise ValueError(f'missing release runtime directory: {rt}')
    if str(rt) not in sys.path:
        sys.path.insert(0, str(rt))
    return rel


def verify_release_manifest(release_dir=None):
    """Verify every file listed in INSTALLED_MANIFEST.json against its SHA-256."""
    rel = _bind_release(release_dir)
    man_p = rel / 'INSTALLED_MANIFEST.json'
    if not man_p.is_file() or man_p.is_symlink():
        raise ValueError(f'missing or unsafe INSTALLED_MANIFEST.json in {rel}')
    man = json.loads(man_p.read_text(encoding='utf-8'))
    files = man.get('files') or {}
    if not files:
        raise ValueError('empty release manifest')
    for rel_path, expected_sha in files.items():
        fp = (rel / rel_path).resolve()
        if rel not in fp.parents or fp.is_symlink() or not fp.is_file():
            raise ValueError(f'missing or unsafe release file: {rel_path}')
        actual = hashlib.sha256(fp.read_bytes()).hexdigest()
        exp = expected_sha['sha256'] if isinstance(expected_sha, dict) else expected_sha
        if actual != exp:
            raise ValueError(f'release file digest mismatch: {rel_path}')
    return {
        'version': man.get('version'),
        'release_dir': str(rel),
        'verified_files': len(files),
        'c04_tool_cli': str(rel / 'runtime' / 'c04_tool.py'),
        'c03_tool_cli': str(rel / 'runtime' / 'c03_tool.py'),
        'research_session_cli': str(rel / 'runtime' / 'research_session.py'),
    }


def _read_json_nosym(path):
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        raise ValueError(f'missing or symlinked file: {p}')
    return json.loads(p.read_bytes().decode('utf-8-sig'))


def _write_json_atomic(path, obj):
    import comp01_core as _core
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + '\n'
    tmp = p.with_name(f'.{uuid.uuid4().hex[:12]}.tmp')
    try:
        with tmp.open('x', encoding='utf-8', newline='\n') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        _core.atomic_replace_with_retry(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def advance_live_decision_clock(c04_config_path, *, new_decision_ms=None):
    """Monotonically advance decision_ms on a live C04 session (refuses historical_fixed runs)."""
    from c03_acquisition import _file_lock
    cfg_p = Path(c04_config_path).resolve()
    with _file_lock(cfg_p.with_suffix('.clock.lock')):
        cfg = _read_json_nosym(cfg_p)
        if cfg.get('clock_mode') == 'historical_fixed':
            raise ValueError('cannot advance decision_ms on a historical_fixed replay run')
        cur = int(cfg['decision_ms'])
        nxt = int(time.time() * 1000) if new_decision_ms is None else int(new_decision_ms)
        if nxt < cur:
            raise ValueError(f'new_decision_ms ({nxt}) precedes current decision_ms ({cur})')
        cfg.setdefault('initial_decision_ms', cur)
        cfg['decision_ms'] = cfg['effective_decision_ms'] = nxt
        cfg['clock_mode'] = 'live_advancing'
        _write_json_atomic(cfg_p, cfg)
    return {'c04_config_path': str(cfg_p), 'previous_decision_ms': cur, 'decision_ms': nxt, 'clock_mode': 'live_advancing'}


def prepare_c04_session(
    *,
    runs_dir,
    state_dir,
    run_id,
    c04_root=None,
    c04_run_id=None,
    decision_ms=None,
    clock_mode=None,
    direct_image_transport_verified=True,
    authorized_handles=(),
    handoff_notes=None,
    release_dir=None,
    c04_skill_name=DEFAULT_C04_SKILL_NAME,
    c04_skill_id=DEFAULT_C04_SKILL_ID,
    live_native_enabled=False,
    collector_v4_path=None,
    acquisition_ledger=None,
    market_researcher_identity='market_researcher',
    shadow_capacity_db=None,
    structural_index_enabled=True,
):
    """Prepare isolated owner-bound c04_config.json and compact C03->C04 handoff.

    Strictly read-only on runs_dir/<run_id> and state_dir/intelligence_state.json.
    """
    rel_info = verify_release_manifest(release_dir)
    import research_session as rs
    import intelligence_state as ist
    from c04_context import HANDLE, REPORTS, load_case, sha256
    from c04_frozen import FrozenSnapshot

    ist._validate_lineage_ids(run_id, 'owner/state.json')
    if not SAFE_ID_RE.fullmatch(run_id):
        raise ValueError(f'invalid C03 run_id: {run_id}')
    runs_root = Path(runs_dir).resolve()
    run_dir = (runs_root / run_id)
    if run_dir.is_symlink() or run_dir.resolve().parent != runs_root or not run_dir.is_dir():
        raise ValueError(f'unknown or unsafe run directory: {run_dir}')
    run_dir = run_dir.resolve()

    st = _read_json_nosym(run_dir / 'owner' / 'state.json')
    if st.get('run_id') != run_id:
        raise ValueError('run state identity mismatch')
    if st.get('status') not in ('published', 'published_partial', 'published_degraded'):
        raise ValueError(f"C03 run must be published before C04 handoff (status={st.get('status')!r})")

    cutoff_ms = st.get('cutoff_ms')
    if type(cutoff_ms) is not int or cutoff_ms < 0:
        raise ValueError('invalid published cutoff_ms')

    man_p = run_dir / 'run_manifest.json'
    man = _read_json_nosym(man_p)
    if man.get('run_id') != run_id or man.get('cutoff_ms') != cutoff_ms:
        raise ValueError('run_manifest identity mismatch')
    snap_info = man.get('evidence_snapshot') or {}
    snap_sha = snap_info.get('sha256')
    if not isinstance(snap_sha, str) or not re.fullmatch(r'[a-f0-9]{64}', snap_sha):
        raise ValueError('run_manifest missing evidence_snapshot sha256')

    with FrozenSnapshot(
        run_dir,
        expected_run_id=run_id,
        expected_cutoff_ms=cutoff_ms,
        expected_sha256=snap_sha,
    ):
        pass

    norm_handover, handover_validation, handover_sha = load_case(
        run_dir,
        expected_run_id=run_id,
        expected_cutoff_ms=cutoff_ms,
    )

    state_root = Path(state_dir).resolve()
    state_path = state_root / 'intelligence_state.json'
    state_obj = ist.load_intelligence_state(state_path)
    if state_obj is None:
        raise ValueError(f'missing authoritative intelligence_state.json at {state_path}')
    ist.validate_intelligence_state(state_obj, runs_root=runs_root, require_disk_verification=True)
    base_rev = state_obj['revision']

    eff_clock_mode = clock_mode or ('live_advancing' if decision_ms is None else 'historical_fixed')
    if eff_clock_mode not in ('live_advancing', 'historical_fixed'):
        raise ValueError(f'invalid clock_mode: {eff_clock_mode!r}')
    dec_ms = max(rs.now_ms(), cutoff_ms) if decision_ms is None else decision_ms
    if type(dec_ms) is not int or dec_ms < cutoff_ms:
        raise ValueError('decision_ms must be int >= cutoff_ms')

    auth_list = list(dict.fromkeys(authorized_handles or ()))
    for h in auth_list:
        if not isinstance(h, str) or not HANDLE.fullmatch(h):
            raise ValueError(f'invalid authorized handle: {h!r}')

    if c04_run_id is None:
        c04_run_id = 'c04-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    elif not SAFE_ID_RE.fullmatch(c04_run_id):
        raise ValueError(f'invalid c04_run_id: {c04_run_id!r}')

    c04_base = Path(c04_root).resolve() if c04_root else (runs_root.parent / 'c04_runs').resolve()
    c04_dir = (c04_base / c04_run_id).resolve()
    if c04_dir.parent != c04_base:
        raise ValueError('c04_dir escaped c04_root')
    if c04_dir == run_dir or run_dir in c04_dir.parents or c04_dir in run_dir.parents:
        raise ValueError('c04_dir must be strictly outside C03 case_root')
    if c04_dir.exists():
        raise FileExistsError(f'C04 run directory already exists: {c04_dir}')

    chart_dir = c04_dir / 'charts'
    output_dir = c04_dir / 'output'
    chart_dir.mkdir(parents=True, exist_ok=False)
    output_dir.mkdir(parents=True, exist_ok=False)

    # Pin an immutable read-only copy of the analytical registry at base_state_revision
    pinned_registry_path = c04_dir / 'pinned_registry.json'
    _write_json_atomic(pinned_registry_path, state_obj)
    pinned_registry_sha256 = sha256(pinned_registry_path)
    session_start_ms = int(time.time() * 1000)
    run_state_p = run_dir / 'owner' / 'state.json'
    run_state_obj = _read_json_nosym(run_state_p) if run_state_p.is_file() else {}
    lease_token = run_state_obj.get('lease_token')
    fencing_gen = run_state_obj.get('fencing_generation')
    if lease_token is not None and type(fencing_gen) is int:
        from active_research_lock import renew_lease
        renew_lease(
            state_path.parent,
            lease_token=lease_token,
            fencing_generation=fencing_gen,
            run_id=run_id,
            phase='c04_running',
        )

    live_out_dir = c04_dir / 'live'
    import c03_acquisition as _acq
    if acquisition_ledger is not None:
        eff_acq_ledger = str(_acq.validate_ledger_path(acquisition_ledger).resolve())
    elif live_native_enabled:
        # Always bind fresh C04 live sessions to a run-owned JSON acquisition ledger.
        eff_acq_ledger = str((c04_dir / 'c04_acquisition_ledger.json').resolve())
    else:
        eff_acq_ledger = None
    c04_config = {
        'case_root': str(run_dir),
        'run_id': run_id,
        'cutoff_ms': cutoff_ms,
        'anchor_cutoff_ms': cutoff_ms,
        'handover_sha256': handover_sha,
        'decision_ms': dec_ms,
        'initial_decision_ms': dec_ms,
        'clock_mode': eff_clock_mode,
        'c04_session_start_ms': session_start_ms,
        'base_state_revision': base_rev,
        'registry_path': str(state_path),
        'require_pinned_registry': True,
        'pinned_registry_path': str(pinned_registry_path),
        'pinned_registry_sha256': pinned_registry_sha256,
        'runs_root': str(runs_root),
        'snapshot_dir': str(run_dir),
        'snapshot_sha256': snap_sha,
        'chart_dir': str(chart_dir),
        'output_dir': str(output_dir),
        'live_output_dir': str(live_out_dir),
        'structural_index_enabled': bool(structural_index_enabled),
        'live_native_enabled': bool(live_native_enabled),
        'collector_v4_path': (str(Path(collector_v4_path).resolve()) if collector_v4_path else None),
        'acquisition_ledger': eff_acq_ledger,
        'market_researcher_identity': str(market_researcher_identity),
        'authorized_handles': auth_list,
        'direct_image_transport_verified': bool(direct_image_transport_verified),
        'lease_token': lease_token,
        'fencing_generation': fencing_gen,
    }
    if shadow_capacity_db and eff_clock_mode == 'live_advancing':
        c04_config['shadow_capacity_db'] = str(Path(shadow_capacity_db).resolve())
    config_path = c04_dir / 'c04_config.json'
    _write_json_atomic(config_path, c04_config)

    # Compact inherited intelligence summary (never copies upstream chat transcript).
    candidates = []
    unresolved = []
    for tier in ('priority', 'reserve'):
        for item in norm_handover.get(tier) or ():
            q = item.get('remaining_consequential_question')
            if isinstance(q, str) and q.strip() and q not in unresolved:
                unresolved.append(q.strip())
            candidates.append({
                'opportunity_id': item.get('opportunity_id'),
                'symbol': item.get('symbol'),
                'horizon': item.get('horizon'),
                'inherited_tier': tier,
                'conditional_direction': item.get('conditional_direction'),
                'thesis': item.get('thesis'),
                'remaining_consequential_question': q,
                'evidence_handles': list(item.get('evidence_handles') or ()),
            })

    bstate = state_obj.get('benchmark_state') or {}
    hyps = [
        {
            'id': h.get('id'),
            'symbol': h.get('symbol'),
            'horizon': h.get('horizon'),
            'state': h.get('state'),
            'thesis': h.get('thesis'),
        }
        for h in (state_obj.get('hypotheses') or ())
        if isinstance(h, dict)
    ]
    for h in hyps:
        if h.get('state') in ('requires_revalidation', 'open', 'developing') and h.get('id'):
            note = f"hypothesis {h['id']} ({h.get('symbol')} {h.get('horizon')}): {h.get('state')}"
            if note not in unresolved:
                unresolved.append(note)

    reports_available = {}
    rel_map = {
        'MARKET_CONTEXT.md': run_dir / 'owner' / 'MARKET_CONTEXT.md',
        'C02_OUTPUT.md': run_dir / 'owner' / 'C02_OUTPUT.md',
        'C03_RESEARCH.md': run_dir / 'research' / 'c03_out' / 'C03_RESEARCH.md',
    }
    for rname in REPORTS:
        rp = rel_map[rname]
        reports_available[rname] = {'available': rp.is_file(), 'sha256': sha256(rp) if rp.is_file() else None}

    if handoff_notes:
        txt = str(handoff_notes).strip()
        if len(txt) > 4000:
            raise ValueError('handoff_notes exceeds 4000 chars')
    else:
        txt = None

    # Transfer explicitly declared, pinned and qualified candidate dossiers;
    # candidates without one still get a compact synthesized packet (never
    # an empty candidate_dossiers list while candidates exist).
    from c04_context import EvidenceReader
    from c03_dossier import qualify_candidate_dossiers, handover_candidate_packet
    reader=EvidenceReader(state_obj.get('evidence_registry',{}),runs_root,dec_ms)
    candidate_dossiers=[]
    for tier in ('priority','reserve'):
        for item in norm_handover.get(tier) or []:
            for h in item.get('dossier_handles') or []:
                if not reader.inspect(h).get('eligible'):continue
                single={'run_id': run_id, tier:[dict(item,dossier_handles=[h])]}
                candidate_dossiers.extend(qualify_candidate_dossiers(
                    single, reader.artifact, expected_cutoff_ms=cutoff_ms, reader=reader,
                ))
    _qualified_oids={d.get('opportunity_id') for d in candidate_dossiers}
    _packet_oids=[]
    _ev_backed=0
    _narrative_only=0
    for tier in ('priority','reserve'):
        for item in norm_handover.get(tier) or []:
            if item.get('opportunity_id') not in _qualified_oids:
                pkt=handover_candidate_packet(item,tier,cutoff_ms,reader=reader)
                candidate_dossiers.append(pkt)
                _packet_oids.append(item.get('opportunity_id'))
                if pkt.get('packet_kind')=='evidence_backed_handover_packet':_ev_backed+=1
                else:_narrative_only+=1
    dossier_synthesis={'qualified_dossiers':len(_qualified_oids),'handover_packets':len(_packet_oids),
                       'evidence_backed_packets':_ev_backed,'narrative_only_packets':_narrative_only,
                       'packet_opportunity_ids':_packet_oids}

    handoff_obj = {
        'schema': HANDOFF_SCHEMA,
        'c04_run_id': c04_run_id,
        'candidate_dossiers': candidate_dossiers,
        'candidate_dossier_synthesis': dossier_synthesis,
        'c04_config_path': str(config_path),
        'c04_dir': str(c04_dir),
        'chart_dir': str(chart_dir),
        'output_dir': str(output_dir),
        'source_run_id': run_id,
        'source_status': st['status'],
        'source_scope': norm_handover.get('scope'),
        'source_cutoff_ms': cutoff_ms,
        'decision_ms': dec_ms,
        'base_state_revision': base_rev,
        'handover_sha256': handover_sha,
        'snapshot_sha256': snap_sha,
        'release_version': rel_info['version'],
        'release_dir': rel_info['release_dir'],
        'c04_tool_cli': rel_info['c04_tool_cli'],
        'python_executable': str(Path(sys.executable).resolve()),
        'c04_skill_name': c04_skill_name,
        'c04_skill_id': c04_skill_id,
        'inherited_intelligence': {
            'universe_denominators': norm_handover.get('universe_denominators'),
            'upstream_validation': handover_validation,
            'candidate_count': len(candidates),
            'candidates': candidates,
            'controls_count': len(norm_handover.get('controls') or ()),
            'dependency_clusters_count': len(norm_handover.get('dependency_clusters') or ()),
            'benchmark_claims': list(bstate.get('claims') or ())[:16],
            'decision_boundaries': list(bstate.get('decision_boundaries') or ())[:16],
            'active_hypotheses': hyps,
            'unresolved_questions': unresolved,
            'handoff_notes': txt,
            'reports_available': reports_available,
        },
        'boundaries': {
            'transcript_inherited': False,
            'state_publication_enabled': False,
            'production_routable': False,
            'public_network_enabled': bool(live_native_enabled),
            'collector_v4_enabled': bool(collector_v4_path),
            'execution_authorized': False,
        },
        'clock_mode': eff_clock_mode,
        'market_researcher_identity': str(market_researcher_identity),
    }
    handoff_path = c04_dir / 'c04_handoff.json'
    _write_json_atomic(handoff_path, handoff_obj)
    from c04_tool_schema import SCHEMAS
    release_root = Path(rel_info['release_dir'])
    local_skill = release_root / 'skills' / DEFAULT_C04_SKILL_NAME / 'SKILL.md'
    release_hash = hashlib.sha256((release_root / 'INSTALLED_MANIFEST.json').read_bytes()).hexdigest()
    context_delivery = {
        'release_manifest_sha256': release_hash,
        'local_skill_sha256': hashlib.sha256(local_skill.read_bytes()).hexdigest() if local_skill.is_file() else None,
        'tool_contract_sha256': hashlib.sha256(json.dumps(SCHEMAS, sort_keys=True).encode('utf-8')).hexdigest(),
        'handoff_sha256': hashlib.sha256(handoff_path.read_bytes()).hexdigest(),
        'local_resolution': 'available' if local_skill.is_file() else 'missing',
        'provider_delivery': 'unverified', 'provider_truncation': None,
        'provider_session_identity': None, 'provider_resource_limits': None,
    }
    invocation_obj = {
        'schema': 'openbot-c04-invocation-v1',
        'c04_run_id': c04_run_id,
        'source_run_id': run_id,
        'market_researcher_identity': str(market_researcher_identity),
        'fresh_context': True,
        'transcript_inherited': False,
        'clock_mode': eff_clock_mode,
        'decision_ms': dec_ms,
        'c04_config_path': str(config_path),
        'c04_handoff_path': str(handoff_path),
        'c04_skill_name': c04_skill_name,
        'c04_skill_id': c04_skill_id,
        'candidate_dossier_count': len(candidate_dossiers),
        'candidate_dossier_synthesis': dossier_synthesis,
        'task_brief': render_c04_task_brief(handoff_path),
        'context_delivery': context_delivery,
        'execution_authorized': False,
    }
    invocation_path = c04_dir / 'c04_invocation.json'
    _write_json_atomic(invocation_path, invocation_obj)
    return {
        'schema': HANDOFF_SCHEMA,
        'c04_run_id': c04_run_id,
        'c04_dir': str(c04_dir),
        'c04_config_path': str(config_path),
        'c04_handoff_path': str(handoff_path),
        'c04_invocation_path': str(invocation_path),
        'market_researcher_identity': str(market_researcher_identity),
        'clock_mode': eff_clock_mode,
        'source_run_id': run_id,
        'source_cutoff_ms': cutoff_ms,
        'decision_ms': dec_ms,
        'base_state_revision': base_rev,
        'handover_sha256': handover_sha,
        'snapshot_sha256': snap_sha,
        'c04_tool_cli': rel_info['c04_tool_cli'],
        'c04_skill_name': c04_skill_name,
        'c04_skill_id': c04_skill_id,
        'candidate_count': len(candidates),
        'candidate_dossier_count': len(candidate_dossiers),
        'candidate_dossier_synthesis': dossier_synthesis,
        'unresolved_question_count': len(unresolved),
    }


def render_c04_task_brief(handoff_path):
    """Build a compact, transcript-free start_task brief for the fresh C04 session."""
    h = _read_json_nosym(handoff_path)
    if h.get('schema') != HANDOFF_SCHEMA:
        raise ValueError(f"unsupported handoff schema: {h.get('schema')!r}")
    ii = h['inherited_intelligence']
    cand_lines = [
        f"- {c['opportunity_id']} ({c['symbol']} {c['horizon']}, {c['inherited_tier']}, {c['conditional_direction']}): {c['remaining_consequential_question']}"
        for c in (ii.get('candidates') or ())[:24]
    ]
    unres_lines = [f'- {q}' for q in (ii.get('unresolved_questions') or ())[:16]]
    notes_block = f"\nHandoff notes: {ii['handoff_notes']}\n" if ii.get('handoff_notes') else ''
    bnds = h.get('boundaries') or {}
    live_mode_line = (
        '- Live Collector V4 and/or native public evidence checks are enabled for professionally justified post-cutoff investigation via `c04_tool.py` while keeping frozen comparative snapshots immutable.'
        if (bnds.get('public_network_enabled') or bnds.get('collector_v4_enabled'))
        else '- Historical/offline boundary active: work strictly from pinned frozen snapshots and compact candidate dossiers without live network calls.'
    )
    return (
        f"Execute Component 04 (Opportunity Research) in this fresh analytical session using your installed "
        f"`{h['c04_skill_name']}` skill (`{h['c04_skill_id']}`).\n"
        f"Do NOT inherit or search the upstream C01-C03 conversation transcript; work strictly from the bound config, "
        f"populated `candidate_dossiers` ({len(h.get('candidate_dossiers') or ())} prepared), compact inherited intelligence below, and `c04_tool.py`.\n\n"
        f"## Owner-Bound Configuration & Identifiers\n"
        f"- Python: `{h['python_executable']}`\n"
        f"- Bound CLI: `{h['c04_tool_cli']}`\n"
        f"- Config (`--config`): `{h['c04_config_path']}`\n"
        f"- Handoff JSON: `{h['c04_dir']}/c04_handoff.json`\n"
        f"- c04_run_id: `{h['c04_run_id']}`\n"
        f"- source_run_id: `{h['source_run_id']}` (cutoff_ms={h['source_cutoff_ms']})\n"
        f"- decision_ms: `{h['decision_ms']}` (clock_mode={h.get('clock_mode', 'live_advancing')})\n"
        f"- base_state_revision: `{h['base_state_revision']}`\n"
        f"- output_dir: `{h['output_dir']}`\n"
        f"- chart_dir: `{h['chart_dir']}`\n\n"
        f"## Inherited Candidates ({ii['candidate_count']} priority+reserve; controls={ii['controls_count']}; clusters={ii['dependency_clusters_count']})\n"
        + '\n'.join(cand_lines)
        + '\n\n## Unresolved Questions\n'
        + ('\n'.join(unres_lines) if unres_lines else '- None recorded')
        + notes_block
        + '\n## Boundaries & Deliverable\n'
        + '- Read `c04_tool.py` `capabilities` and `context` first, leverage populated `candidate_dossiers` (drill into raw artifacts only for anomalies), inspect rendered charts directly when warranted, validate with `validate_draft`, and stage immutable output via `write-bundle`.\n'
        + live_mode_line + '\n'
        + '- Real-money execution remains structurally disabled (`execution_authorized: false`). Upon clean validation, the orchestrator automatically publishes the authoritative C04 bundle (`auto-publish`), releases research ownership, and delivers the idempotent C05 WP2 handover without interrupting surviving C05 monitoring.\n'
        + '- Return compact paths (`bundle_dir`, `bundle_receipt.json`, `validation_receipt.json`), preparation summary, and any unresolved material risks.'
    )


def publish_c04_bundle(
    c04_config_path,
    *,
    bundle_dir=None,
    expected_revision=None,
    at_ms=None,
    release_dir=None,
    reassessment_bars_by_symbol=None,
    reassessment_observations=None,
    allow_invalidated_publication=False,
):
    """Owner-only atomic C04 publication from a validated immutable write-bundle output."""
    verify_release_manifest(release_dir)
    import intelligence_state as ist
    from c04_context import sha256
    from c04_frozen import FrozenSnapshot
    from c04_workspace import C04Workspace

    cfg_p = Path(c04_config_path).resolve()
    cfg = _read_json_nosym(cfg_p)
    if not cfg.get('registry_path') or not cfg.get('runs_root'):
        raise ValueError('c04_config missing registry_path or runs_root')

    bdir = Path(bundle_dir).resolve() if bundle_dir else (Path(cfg['output_dir']).resolve() / 'c04_offline_bundle')
    if bdir.is_symlink() or not bdir.is_dir():
        raise ValueError(f'missing or unsafe C04 bundle dir: {bdir}')
    brec = _read_json_nosym(bdir / 'bundle_receipt.json')
    if brec.get('status') != 'offline_draft_only' or brec.get('production_routable') is not False:
        raise ValueError('unexpected bundle_receipt status')
    files = brec.get('files') or {}
    for req_name in ('c04_handover.draft.json', 'validation_receipt.json', 'C04_OPPORTUNITIES.draft.md'):
        fp = (bdir / req_name).resolve()
        if fp.parent != bdir or fp.is_symlink() or not fp.is_file() or sha256(fp) != files.get(req_name):
            raise ValueError(f'bundle file missing or digest mismatch: {req_name}')

    draft = _read_json_nosym(bdir / 'c04_handover.draft.json')
    if draft.get('decision_ms') != int(cfg['decision_ms']):
        raise ValueError('draft decision_ms differs from owner-bound c04_config')
    exp_rev = draft.get('base_state_revision') if expected_revision is None else expected_revision
    if expected_revision is not None and expected_revision > 0 and draft.get('base_state_revision') != expected_revision:
        raise ValueError(f"draft base_state_revision ({draft.get('base_state_revision')}) != authoritative state revision ({expected_revision})")

    reg = _read_json_nosym(cfg['registry_path'])
    from c04_context import EvidenceReader
    reader = EvidenceReader(reg.get('evidence_registry', reg), cfg['runs_root'], int(cfg['decision_ms']))
    live_out = Path(cfg['live_output_dir']).resolve() if cfg.get('live_output_dir') else None
    live_auth = list(cfg.get('authorized_handles') or ())
    live_reg = {}
    if live_out is not None and (live_out / 'live_evidence_registry.json').is_file():
        import comp01_core as _core
        raw_live_reg = _read_json_nosym(live_out / 'live_evidence_registry.json')
        for _lh, _le in (raw_live_reg or {}).items():
            # Mirror SHA-verified immutable live artifact into runs_root so
            # publish_c04_intelligence & validate_intelligence_state find it on disk.
            src_art = (live_out / _le['archive_run_id'] / _le['source_path']).resolve()
            if src_art.is_file() and sha256(src_art) == _le['sha256']:
                dst_art = (Path(cfg['runs_root']).resolve() / _le['archive_run_id'] / _le['source_path']).resolve()
                if Path(cfg['runs_root']).resolve() not in dst_art.parents:
                    raise ValueError(f'live artifact mirror escaped runs_root: {_lh}')
                if not dst_art.is_file() or sha256(dst_art) != _le['sha256']:
                    dst_art.parent.mkdir(parents=True, exist_ok=True)
                    tmp_art = dst_art.with_name(f'.{uuid.uuid4().hex[:12]}.tmp')
                    try:
                        tmp_art.write_bytes(src_art.read_bytes())
                        _core.atomic_replace_with_retry(tmp_art, dst_art)
                    finally:
                        tmp_art.unlink(missing_ok=True)
                norm_le = dict(_le)
                if not norm_le.get('source_type'):
                    # Derive strictly from real recorded origin (entry.tool or artifact provenance.tool).
                    # Never fabricate a placeholder; leave missing if origin is absent so validation still rejects.
                    derived_st = norm_le.get('tool')
                    if not isinstance(derived_st, str) or not derived_st.strip() or derived_st == 'unknown':
                        try:
                            art_obj = json.loads(src_art.read_text(encoding='utf-8-sig'))
                            prov_tool = (art_obj.get('provenance') or {}).get('tool') if isinstance(art_obj, dict) else None
                            if isinstance(prov_tool, str) and prov_tool.strip() and prov_tool != 'unknown':
                                derived_st = prov_tool.strip()
                        except (OSError, ValueError, TypeError):
                            derived_st = None
                    if isinstance(derived_st, str) and derived_st.strip() and derived_st != 'unknown':
                        norm_le['source_type'] = derived_st.strip()
                reader.register_live(_lh, norm_le, live_out)
                live_reg[_lh] = norm_le
                if _lh not in live_auth:
                    live_auth.append(_lh)
    snap = None
    if cfg.get('snapshot_dir'):
        snap = FrozenSnapshot(
            cfg['snapshot_dir'],
            expected_run_id=cfg['run_id'],
            expected_cutoff_ms=int(cfg['cutoff_ms']),
            expected_sha256=cfg.get('snapshot_sha256'),
        )
    published_ms = int(at_ms) if isinstance(at_ms, int) else int(time.time() * 1000)
    reassessment_summary = None
    if reassessment_bars_by_symbol or reassessment_observations:
        from c03_dossier import evaluate_pre_publication_reassessment
        reassessment_summary = []
        bars_map = reassessment_bars_by_symbol or {}
        obs_map = reassessment_observations or {}
        breached = []
        for opp in (draft.get('opportunities') or ()):
            sym = opp.get('symbol')
            for sc in (opp.get('scenarios') or ()):
                inv = sc.get('invalidation') or {}
                if not isinstance(inv, dict) or inv.get('level') is None:
                    continue
                ev = evaluate_pre_publication_reassessment(
                    cutoff_ms=int(cfg['cutoff_ms']),
                    decision_ms=int(cfg['decision_ms']),
                    reassessment_ms=published_ms,
                    lane=inv.get('lane') or '1h',
                    direction=sc.get('direction'),
                    invalidation_level=inv.get('level'),
                    observation_type=inv.get('observation_type') or 'closed_bar',
                    latest_observation=obs_map.get(sym),
                    post_cutoff_bars=bars_map.get(sym),
                )
                rec_ev = {
                    'opportunity_id': opp.get('opportunity_id'),
                    'scenario_id': sc.get('scenario_id'),
                    'symbol': sym,
                    'reassessment_verdict': ev['reassessment_verdict'],
                    'invalidation_breached': ev['invalidation_breached'],
                    'breach_ms': ev['breach_ms'],
                    'breach_price': ev['breach_price'],
                    'bars_checked': ev['bars_checked'],
                }
                reassessment_summary.append(rec_ev)
                if ev['invalidation_breached']:
                    breached.append(f"{opp.get('opportunity_id')}/{sc.get('scenario_id')}({sym})")
        if breached and not allow_invalidated_publication:
            if snap is not None:
                snap.close()
            raise ValueError(
                'pre-publication reassessment blocked commit: invalidation breached for '
                + ', '.join(breached)
            )

    try:
        ws = C04Workspace(
            cfg['case_root'],
            run_id=cfg['run_id'],
            cutoff_ms=int(cfg['cutoff_ms']),
            handover_sha256=cfg['handover_sha256'],
            decision_ms=int(cfg['decision_ms']),
            reader=reader,
            snapshot=snap,
            chart_dir=cfg.get('chart_dir'),
            authorized_handles=live_auth,
            direct_image_transport_verified=bool(cfg.get('direct_image_transport_verified', False)),
            live_output_dir=live_out,
        )
        pub_state, pub_receipt = ist.publish_c04_intelligence(
            cfg['registry_path'],
            draft,
            ws.context,
            runs_root=cfg['runs_root'],
            expected_revision=exp_rev,
            chart_dir=cfg.get('chart_dir'),
            snapshot=snap,
            authorized_handles=live_auth,
            authorized_registry_entries=(live_reg or None),
            at_ms=published_ms,
            lease_token=cfg.get('lease_token'),
            fencing_generation=cfg.get('fencing_generation'),
            run_id=cfg.get('run_id'),
        )
    finally:
        if snap is not None:
            snap.close()

    draft_completed_ms = brec.get('created_ms') or int((bdir / 'bundle_receipt.json').stat().st_mtime * 1000)
    timing = {
        'evidence_cutoff_ms': int(cfg['cutoff_ms']),
        'c04_session_start_ms': cfg.get('c04_session_start_ms') or int(cfg['decision_ms']),
        'draft_completed_ms': int(draft_completed_ms),
        'published_ms': published_ms,
        'operator_delivery_ms': None,
    }

    result = {
        'published': True,
        'published_ms': published_ms,
        'pre_publication_reassessment': reassessment_summary,
        'timing': timing,
        'state_path': str(Path(cfg['registry_path']).resolve()),
        'state_revision': pub_state['revision'],
        'last_complete_cutoff_ms': (pub_state.get('timestamps') or {}).get('last_complete_cutoff_ms'),
        'c04_run_id': draft['c04_run_id'],
        'source_run_id': draft['source_run_id'],
        'requested_preparation_count': pub_receipt['requested_preparation_count'],
        'execution_authorized': False,
        'production_routable': False,
    }
    bundle_id, c05_handover = _build_c05_handover_payload(
        cfg=cfg, bdir=bdir, draft=draft, files=files, state_revision=pub_state['revision'],
        published_ms=published_ms, live_out=live_out, live_auth=live_auth, lineage_context=ws.context,
    )
    c05_ho_path = bdir / 'c05_wp2_handover.json'
    _write_json_atomic(c05_ho_path, c05_handover)
    result['bundle_id'] = bundle_id
    result['c05_wp2_handover_path'] = str(c05_ho_path)
    # WP4.3: Best-effort record C04 run native acquisition bytes into shared daily SQLite ledger
    try:
        acq_led_p = Path(cfg['acquisition_ledger']) if cfg.get('acquisition_ledger') else None
        if acq_led_p is not None and acq_led_p.is_file():
            import c03_acquisition as _acq
            import shared_evidence as _se
            led_sum = _acq.SharedLedger(acq_led_p).summary()
            bw_p = Path(cfg.get('bandwidth_ledger_path') or (Path(cfg['registry_path']).resolve().parent / 'bandwidth_ledger.sqlite3'))
            _se.DailyBandwidthLedger(bw_p).record_run_native(
                draft['c04_run_id'], led_sum, transport='rest', component='c04', note='c04_run_ledger_summary',
            )
    except Exception:
        pass
    # WP5.4: Emit compact c04_diagnostics_summary.json (funnel, trace summary, timing milestones, spans)
    try:
        out_root_d = Path(cfg['output_dir']).resolve() if cfg.get('output_dir') else bdir.parent
        import c04_tool as _c4t
        import diagnostic_spans as _ds
        trace_p = out_root_d / 'c04_tool_trace.jsonl'
        trace_sum = _c4t.summarize_tool_trace(trace_p) if trace_p.is_file() else {'status': 'missing', 'total_calls': 0}
        opps_list = draft.get('opportunities') or []
        disp_counts = {}
        for op in opps_list:
            if isinstance(op, dict):
                d_lbl = str(op.get('disposition') or op.get('status') or 'unspecified')
                disp_counts[d_lbl] = disp_counts.get(d_lbl, 0) + 1
        sp_p = out_root_d / 'c04_task_spans.jsonl'
        sp_rec = _ds.SpanRecorder(sp_p, run_id=draft.get('c04_run_id'), component='c04_orchestrator')
        s_start = cfg.get('c04_session_start_ms')
        sp_rec.record('publish_c04_bundle', started_ms=int(published_ms), ended_ms=int(time.time() * 1000), stage='publication')
        wall_ms = max(0, int(published_ms) - int(s_start)) if isinstance(s_start, int) else None
        c04_diag = {
            'schema': 'openbot-c04-diagnostics-v1',
            'c04_run_id': draft.get('c04_run_id'),
            'source_run_id': draft.get('source_run_id'),
            'bundle_id': bundle_id,
            'stage_funnel': {
                'opportunity_count': len(opps_list),
                'requested_preparation_count': pub_receipt.get('requested_preparation_count'),
                'by_disposition': disp_counts,
                'live_handle_count': len(live_auth or ()),
            },
            'c04_trace_summary': trace_sum,
            'timing_milestones_ms': {
                'source_cutoff_ms': int(cfg['cutoff_ms']),
                'session_start_ms': s_start,
                'decision_ms': int(cfg['decision_ms']),
                'published_ms': int(published_ms),
            },
            'task_spans_summary': _ds.summarize_spans(sp_p, total_wall_ms=wall_ms),
            'execution_authorized': False,
        }
        diag_out_p = out_root_d / 'c04_diagnostics_summary.json'
        _write_json_atomic(diag_out_p, c04_diag)
        result['c04_diagnostics_summary_path'] = str(diag_out_p)
    except Exception:
        pass
    _write_json_atomic(bdir / 'publication_receipt.json', result)
    if cfg.get('lease_token') is not None and type(cfg.get('fencing_generation')) is int:
        from active_research_lock import release_lease
        _last_exc = None
        for _attempt in range(3):
            try:
                release_lease(
                    Path(cfg['registry_path']).resolve().parent,
                    lease_token=cfg['lease_token'],
                    fencing_generation=cfg['fencing_generation'],
                    run_id=cfg.get('run_id'),
                    reason='c04_published',
                    terminal_state='released_c04_published',
                )
                _last_exc = None
                break
            except OSError as exc:
                _last_exc = exc
                if _attempt < 2:
                    time.sleep(0.05 * (_attempt + 1))
        if _last_exc is not None:
            raise _last_exc
    return result


def consume_c05_handover(handover_path, *, ledger_path, c05_consumer=None):
    """Idempotent crash-recoverable C05 WP2 handover consumer keyed by bundle_id.

    Never creates duplicate plans on retry and never terminates/overwrites
    surviving C05 monitoring state or open simulated positions.
    """
    import c03_acquisition as _acq
    ho = _read_json_nosym(handover_path)
    if ho.get('schema') != 'openbot-c05-wp2-handover-v1':
        raise ValueError(f"unexpected C05 handover schema: {ho.get('schema')!r}")
    if ho.get('execution_authorized') is not False:
        raise ValueError('hard lock violation: execution_authorized must be false')
    bid = ho.get('bundle_id')
    if not isinstance(bid, str) or not SAFE_ID_RE.fullmatch(bid):
        raise ValueError('invalid bundle_id')
    lp = Path(ledger_path).resolve()
    lp.parent.mkdir(parents=True, exist_ok=True)
    lock_p = lp.with_suffix(lp.suffix + '.lock')
    with _acq._file_lock(lock_p, timeout_s=30):
        state = _read_json_nosym(lp) if lp.is_file() else {'schema': 'openbot-c05-intake-v1', 'consumed': {}}
        if bid in state.get('consumed', {}):
            return {'status': 'duplicate_ignored', 'bundle_id': bid, 'previous': state['consumed'][bid], 'execution_authorized': False}
        consumer_result = c05_consumer(ho) if callable(c05_consumer) else None
        if isinstance(consumer_result, dict) and (
            consumer_result.get('ok') is False
            or consumer_result.get('status') in ('failed', 'error')
        ):
            raise RuntimeError(f"c05_consumer failed; handover left unconsumed: {consumer_result!r}")
        rec = {
            'bundle_id': bid,
            'c04_run_id': ho.get('c04_run_id'),
            'state_revision': ho.get('state_revision'),
            'consumed_ms': int(time.time() * 1000),
            'opportunity_count': len(ho.get('opportunities') or ()),
            'consumer_result': consumer_result,
            'execution_authorized': False,
        }
        state.setdefault('consumed', {})[bid] = rec
        _write_json_atomic(lp, state)
        return {'status': 'consumed', 'bundle_id': bid, 'record': rec, 'execution_authorized': False}


def auto_publish_and_handoff(
    c04_config_path,
    *,
    bundle_dir=None,
    expected_revision=None,
    at_ms=None,
    release_dir=None,
    c05_inbox_dir=None,
    c05_ledger_path=None,
    c05_consumer=None,
    reassessment_bars_by_symbol=None,
    reassessment_observations=None,
    allow_invalidated_publication=False,
):
    """Automatic authoritative C04 publication -> research lease release -> idempotent C05 WP2 handover."""
    pub = publish_c04_bundle(
        c04_config_path,
        bundle_dir=bundle_dir,
        expected_revision=expected_revision,
        at_ms=at_ms,
        release_dir=release_dir,
        reassessment_bars_by_symbol=reassessment_bars_by_symbol,
        reassessment_observations=reassessment_observations,
        allow_invalidated_publication=allow_invalidated_publication,
    )
    ho_src = Path(pub['c05_wp2_handover_path'])
    ho_delivered = ho_src
    if c05_inbox_dir is not None:
        inbox = Path(c05_inbox_dir).resolve()
        inbox.mkdir(parents=True, exist_ok=True)
        dest = inbox / f"{pub['bundle_id']}.json"
        if not dest.exists():
            _write_json_atomic(dest, _read_json_nosym(ho_src))
        ho_delivered = dest
    intake = None
    if c05_ledger_path is not None:
        intake = consume_c05_handover(ho_delivered, ledger_path=c05_ledger_path, c05_consumer=c05_consumer)
    elif callable(c05_consumer):
        intake = {'status': 'invoked_without_ledger', 'consumer_result': c05_consumer(_read_json_nosym(ho_delivered)), 'execution_authorized': False}
    return {
        **pub,
        'c05_handover_delivered_path': str(ho_delivered),
        'c05_intake': intake,
        'execution_authorized': False,
    }


def stamp_operator_delivery(bundle_dir, *, delivered_ms=None, force=False):
    """Record operator_delivery_ms on an existing publication_receipt.json without silent overwrite."""
    bdir = Path(bundle_dir).resolve()
    rp = bdir / 'publication_receipt.json'
    rec = _read_json_nosym(rp)
    timing = dict(rec.get('timing') or {})
    if timing.get('operator_delivery_ms') is not None and not force:
        raise ValueError(f"operator_delivery_ms already recorded ({timing['operator_delivery_ms']}); pass force=True to overwrite")
    ts = int(time.time() * 1000) if delivered_ms is None else int(delivered_ms)
    timing['operator_delivery_ms'] = ts
    rec['timing'] = timing
    _write_json_atomic(rp, rec)
    return rec


def _build_c05_handover_payload(
    *,
    cfg,
    bdir,
    draft,
    files,
    state_revision,
    published_ms,
    live_out=None,
    live_auth=None,
    lineage_context=None,
):
    """Deterministically construct the idempotent C05 WP2 handover payload & bundle_id."""
    from c04_context import candidate_lineage, load_case

    if lineage_context is None and cfg.get('case_root') and draft.get('source_handover_sha256'):
        pin = draft['source_handover_sha256']
        original, _, digest = load_case(
            cfg['case_root'], expected_run_id=draft['source_run_id'],
            expected_cutoff_ms=cfg['cutoff_ms'], expected_handover_sha256=pin,
        )
        lineage_context = {
            'c02_context': original.get('c02_context'), 'candidates': original['priority'] + original['reserve'],
            'handover_digest_pinned': True, 'handover_sha256': digest,
        }
    context = lineage_context or {}
    opportunities = []
    for item in draft.get('opportunities') or ():
        opportunity = dict(item)
        opportunity.pop('research_lineage', None)
        lineage = candidate_lineage(context, item)
        if lineage is not None:
            opportunity['research_lineage'] = lineage
        opportunities.append(opportunity)
    bundle_identity = {
        'c04_run_id': draft.get('c04_run_id') or cfg.get('c04_run_id') or cfg.get('run_id'),
        'source_run_id': draft['source_run_id'],
        'draft_sha256': files['c04_handover.draft.json'],
        'receipt_sha256': files.get('validation_receipt.json'),
        'state_revision': state_revision,
    }
    bundle_id = 'c04b-' + hashlib.sha256(
        json.dumps(bundle_identity, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()[:24]
    c05_handover = {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bundle_id,
        'bundle_identity': bundle_identity,
        'published_ms': int(published_ms),
        'state_path': str(Path(cfg['registry_path']).resolve()),
        'state_revision': state_revision,
        'c04_run_id': draft['c04_run_id'],
        'source_run_id': draft['source_run_id'],
        'source_cutoff_ms': int(cfg['cutoff_ms']),
        'decision_ms': int(cfg['decision_ms']),
        'clock_mode': cfg.get('clock_mode', 'historical_fixed'),
        'live_output_dir': (str(live_out) if live_out is not None else None),
        'live_handles': list(live_auth or ()),
        'opportunities': opportunities,
        'book_views': draft.get('book_views'),
        'bundle_dir': str(Path(bdir).resolve()),
        'execution_authorized': False,
        'preserves_surviving_c05_state': True,
    }
    c02 = context.get('c02_context')
    if context.get('handover_digest_pinned') and isinstance(c02, dict):
        c05_handover['research_regime_context'] = {
            key: c02.get(key) for key in ('source_sha256', 'regime_summary', 'regime_condition')
        }
    return bundle_id, c05_handover


def _deliver_handover_to_inbox(ho_src, bundle_id, c05_inbox_dir):
    if c05_inbox_dir is None:
        return Path(ho_src)
    inbox = Path(c05_inbox_dir).resolve()
    inbox.mkdir(parents=True, exist_ok=True)
    dest = inbox / f'{bundle_id}.json'
    if not dest.exists():
        _write_json_atomic(dest, _read_json_nosym(ho_src))
    return dest


def _collect_live_handles_from_dir(cfg):
    live_out = Path(cfg['live_output_dir']).resolve() if cfg.get('live_output_dir') else None
    live_auth = []
    if live_out is not None and live_out.is_dir():
        idx_p = live_out / 'live_evidence_index.json'
        if idx_p.is_file():
            try:
                idx_obj = _read_json_nosym(idx_p)
                if isinstance(idx_obj, dict):
                    live_auth = sorted(k for k, v in idx_obj.items() if isinstance(v, dict) and v.get('eligible') is True)
            except Exception:
                live_auth = []
    return live_out, live_auth


def _record_c04_usage_telemetry(cfg, usage_obj, *, stage='c04_research', run_id=None, bandwidth_ledger_path=None):
    """Optionally persist validated host-provided LLM usage telemetry (never fabricates absent values)."""
    if not isinstance(usage_obj, dict):
        return None
    led_p = Path(bandwidth_ledger_path).resolve() if bandwidth_ledger_path else (
        Path(cfg['registry_path']).resolve().parent / 'bandwidth_ledger.sqlite3'
    )
    import shared_evidence as _se
    led = _se.DailyBandwidthLedger(led_p)
    try:
        led.record_llm_call(
            stage,
            f'c04_publish:{run_id or cfg.get("run_id")}',
            model=usage_obj.get('model'),
            prompt_tokens=usage_obj.get('prompt_tokens'),
            completion_tokens=usage_obj.get('completion_tokens'),
            latency_ms=usage_obj.get('latency_ms'),
            estimated_usd=usage_obj.get('actual_usd', usage_obj.get('estimated_usd')),
            run_id=run_id or cfg.get('run_id'),
            output_bytes=usage_obj.get('output_bytes'),
        )
        return {'recorded': True, 'ledger_path': str(led_p)}
    finally:
        led.close()


def reconcile_publication_receipt(
    c04_config_path,
    *,
    bundle_dir=None,
    release_dir=None,
    c05_inbox_dir=None,
):
    """Recover publication_receipt.json AND idempotent c05_wp2_handover.json + inbox delivery after interrupted publish."""
    _bind_release(release_dir)
    import intelligence_state as ist
    from c04_context import sha256
    from c04_state import canonical_digest
    cfg = _read_json_nosym(c04_config_path)
    bdir = Path(bundle_dir).resolve() if bundle_dir else (Path(cfg['output_dir']).resolve() / 'c04_offline_bundle')
    rp = bdir / 'publication_receipt.json'
    has_bundle_receipt = (bdir / 'bundle_receipt.json').is_file()

    def _load_and_verify_bundle():
        brec_local = _read_json_nosym(bdir / 'bundle_receipt.json')
        if brec_local.get('status') != 'offline_draft_only' or brec_local.get('production_routable') is not False:
            raise ValueError('unexpected bundle_receipt status')
        files_local = brec_local.get('files')
        if not isinstance(files_local, dict) or not isinstance(files_local.get('c04_handover.draft.json'), str) or not files_local['c04_handover.draft.json'].strip():
            raise ValueError('bundle_receipt.json missing required c04_handover.draft.json digest')
        for rel_name, expected_digest in files_local.items():
            if not isinstance(rel_name, str) or not isinstance(expected_digest, str) or not expected_digest.strip():
                raise ValueError(f'invalid bundle_receipt.json files entry: {rel_name!r}')
            fp = (bdir / rel_name).resolve()
            if bdir not in fp.parents or fp.is_symlink() or not fp.is_file():
                raise ValueError(f'missing or unsafe bundle file in {bdir}: {rel_name}')
            if sha256(fp) != expected_digest:
                raise ValueError(f'bundle {rel_name} digest mismatch against bundle_receipt.json')
        draft_local = _read_json_nosym((bdir / 'c04_handover.draft.json').resolve())
        if cfg.get('run_id') and draft_local.get('source_run_id') != cfg.get('run_id'):
            raise ValueError(f"source_run_id mismatch: draft={draft_local.get('source_run_id')!r} vs config={cfg.get('run_id')!r}")
        return brec_local, files_local, draft_local

    def _ensure_handover_and_inbox(state_rev, pub_ms, files_local, draft_local):
        live_out, live_auth = _collect_live_handles_from_dir(cfg)
        ho_path = bdir / 'c05_wp2_handover.json'
        already_written = ho_path.is_file()
        bid, c05_ho = _build_c05_handover_payload(
            cfg=cfg, bdir=bdir, draft=draft_local, files=files_local,
            state_revision=state_rev, published_ms=pub_ms,
            live_out=live_out, live_auth=live_auth,
            lineage_context={} if already_written else None,
        )
        reconstructed_ho = False
        if not already_written:
            _write_json_atomic(ho_path, c05_ho)
            reconstructed_ho = True
        delivered_path = _deliver_handover_to_inbox(ho_path, bid, c05_inbox_dir)
        return {
            'bundle_id': bid,
            'c05_wp2_handover_path': str(ho_path),
            'c05_handover_reconstructed': reconstructed_ho,
            'c05_handover_delivered_path': str(delivered_path),
        }

    if rp.is_file():
        existing_rec = _read_json_nosym(rp)
        ho_info = None
        lease_reconciled = None
        if existing_rec.get('published') is True and (not cfg.get('run_id') or existing_rec.get('source_run_id') == cfg.get('run_id')):
            if has_bundle_receipt:
                _, files_l, draft_l = _load_and_verify_bundle()
                ho_info = _ensure_handover_and_inbox(
                    existing_rec.get('state_revision'),
                    int(existing_rec.get('published_ms') or int(time.time() * 1000)),
                    files_l, draft_l,
                )
                if not existing_rec.get('bundle_id') or not existing_rec.get('c05_wp2_handover_path'):
                    existing_rec['bundle_id'] = ho_info['bundle_id']
                    existing_rec['c05_wp2_handover_path'] = ho_info['c05_wp2_handover_path']
                    existing_rec['execution_authorized'] = False
                    _write_json_atomic(rp, existing_rec)
            elif c05_inbox_dir is not None and (bdir / 'c05_wp2_handover.json').is_file() and existing_rec.get('bundle_id'):
                delivered_path = _deliver_handover_to_inbox(bdir / 'c05_wp2_handover.json', existing_rec['bundle_id'], c05_inbox_dir)
                ho_info = {'bundle_id': existing_rec['bundle_id'], 'c05_wp2_handover_path': str(bdir / 'c05_wp2_handover.json'), 'c05_handover_reconstructed': False, 'c05_handover_delivered_path': str(delivered_path)}
            if cfg.get('lease_token') is not None and type(cfg.get('fencing_generation')) is int:
                from active_research_lock import release_lease
                try:
                    lease_reconciled = release_lease(
                        Path(cfg['registry_path']).resolve().parent,
                        lease_token=cfg['lease_token'],
                        fencing_generation=cfg['fencing_generation'],
                        run_id=cfg.get('run_id'),
                        reason='c04_published_existing_receipt_reconciled',
                        terminal_state='released_c04_published',
                    )
                except Exception as exc:
                    lease_reconciled = {'released': False, 'reason': str(exc)}
        return {
            'status': 'already_present',
            'receipt': existing_rec,
            'handover_recovery': ho_info,
            'lease_reconciliation': lease_reconciled,
            'execution_authorized': False,
        }

    brec, files, draft = _load_and_verify_bundle()

    state_obj = ist.load_intelligence_state(cfg['registry_path'])
    if not isinstance(state_obj, dict):
        return {'status': 'not_committed', 'reason': 'authoritative state missing'}
    last_pub = ((state_obj.get('c04_intelligence') or {}).get('last_c04_publication') or {})
    if last_pub.get('c04_run_id') != draft.get('c04_run_id'):
        return {'status': 'not_committed', 'reason': 'c04_run_id not found as latest publication'}
    if last_pub.get('source_run_id') is not None and last_pub.get('source_run_id') != draft.get('source_run_id'):
        raise ValueError('committed source_run_id does not match draft source_run_id')
    expected_draft_digest = canonical_digest(draft)
    if last_pub.get('draft_sha256') != expected_draft_digest:
        raise ValueError('committed draft_sha256 does not match sealed bundle draft')
    if last_pub.get('state_revision') is not None and last_pub.get('state_revision') != state_obj.get('revision'):
        raise ValueError('committed state_revision mismatch')
    pub_ms = int(last_pub.get('published_ms') or (state_obj.get('timestamps') or {}).get('published_ms') or int(time.time() * 1000))
    draft_completed_ms = brec.get('created_ms') or int((bdir / 'bundle_receipt.json').stat().st_mtime * 1000)
    ho_info = _ensure_handover_and_inbox(state_obj['revision'], pub_ms, files, draft)
    reconstructed = {
        'published': True,
        'recovered_receipt': True,
        'published_ms': pub_ms,
        'draft_sha256': expected_draft_digest,
        'timing': {
            'evidence_cutoff_ms': int(cfg['cutoff_ms']),
            'c04_session_start_ms': cfg.get('c04_session_start_ms') or int(cfg['decision_ms']),
            'draft_completed_ms': int(draft_completed_ms),
            'published_ms': pub_ms,
            'operator_delivery_ms': None,
        },
        'state_path': str(Path(cfg['registry_path']).resolve()),
        'state_revision': state_obj['revision'],
        'last_complete_cutoff_ms': (state_obj.get('timestamps') or {}).get('last_complete_cutoff_ms'),
        'c04_run_id': draft['c04_run_id'],
        'source_run_id': draft['source_run_id'],
        'bundle_id': ho_info['bundle_id'],
        'c05_wp2_handover_path': ho_info['c05_wp2_handover_path'],
        'execution_authorized': False,
        'production_routable': False,
    }
    _write_json_atomic(rp, reconstructed)
    lease_reconciled = None
    if cfg.get('lease_token') is not None and type(cfg.get('fencing_generation')) is int:
        from active_research_lock import release_lease
        try:
            lease_reconciled = release_lease(
                Path(cfg['registry_path']).resolve().parent,
                lease_token=cfg['lease_token'],
                fencing_generation=cfg['fencing_generation'],
                run_id=cfg.get('run_id'),
                reason='c04_published_recovered_receipt',
                terminal_state='released_c04_published',
            )
        except Exception as exc:
            lease_reconciled = {'released': False, 'reason': str(exc)}
    return {
        'status': 'recovered',
        'receipt': reconstructed,
        'handover_recovery': ho_info,
        'lease_reconciliation': lease_reconciled,
        'execution_authorized': False,
    }



def recover_interrupted_c04(
    c04_config_path,
    *,
    bundle_dir=None,
    release_dir=None,
    c05_inbox_dir=None,
    allow_abort_uncommitted=False,
):
    """Idempotently recover an interrupted C04 session, handover, inbox delivery, and lease (S1-01)."""
    cfg = _read_json_nosym(c04_config_path)
    bdir = Path(bundle_dir).resolve() if bundle_dir else (Path(cfg['output_dir']).resolve() / 'c04_offline_bundle')
    rp = bdir / 'publication_receipt.json'
    state_dir = Path(cfg['registry_path']).resolve().parent

    # Path A: Receipt exists or sealed bundle was already committed -> reconcile receipt + handover + inbox + lease
    if rp.is_file() or (bdir / 'bundle_receipt.json').is_file():
        rec = reconcile_publication_receipt(
            c04_config_path,
            bundle_dir=bdir,
            release_dir=release_dir,
            c05_inbox_dir=c05_inbox_dir,
        )
        if rec.get('status') in ('already_present', 'recovered'):
            return rec

    # Path B: Authoritative state committed even if bundle_dir wasn't present -> reconcile published lease
    from active_research_lock import inspect_lease, reconcile_published_lease, release_lease
    pub_rec = reconcile_published_lease(
        state_dir,
        registry_path=cfg['registry_path'],
        run_id=cfg.get('run_id'),
    )
    if pub_rec.get('reconciled'):
        return {'status': 'reconciled_from_state', 'lease_reconciliation': pub_rec}

    # Path C: Uncommitted interrupted c04_running lease
    info = inspect_lease(state_dir)
    holder = info.get('holder') or {}
    if not info.get('locked'):
        return {'status': 'already_unlocked', 'lease': info}
    if (
        holder.get('run_id') != cfg.get('run_id')
        or holder.get('lease_token') != cfg.get('lease_token')
        or holder.get('fencing_generation') != cfg.get('fencing_generation')
    ):
        return {'status': 'fenced_other_holder', 'lease': info}
    if not allow_abort_uncommitted:
        return {'status': 'uncommitted_c04_running', 'lease': info}

    rel = release_lease(
        state_dir,
        lease_token=cfg['lease_token'],
        fencing_generation=cfg['fencing_generation'],
        run_id=cfg.get('run_id'),
        reason='interrupted_c04_not_committed',
        terminal_state='failed_confirmed',
    )
    return {'status': 'aborted_uncommitted', 'lease_reconciliation': rel}

def close_offline_lease(c04_config_path, *, owner_authorized=False, release_dir=None):
    if owner_authorized is not True:raise ValueError('explicit owner authorization required')
    verify_release_manifest(release_dir)
    cfg=_read_json_nosym(c04_config_path)
    from c05_schema import FixtureBundle
    bundle=FixtureBundle(Path(cfg['output_dir'])/'c04_offline_bundle')
    if bundle.draft['source_run_id']!=cfg['run_id'] or bundle.draft['decision_ms']!=cfg['decision_ms']:
        raise ValueError('offline bundle identity mismatch')
    from active_research_lock import release_lease
    if not cfg.get('lease_token') or type(cfg.get('fencing_generation')) is not int:
        raise ValueError('missing fenced lease binding')
    return release_lease(Path(cfg['registry_path']).parent,lease_token=cfg['lease_token'],
        fencing_generation=cfg['fencing_generation'],run_id=cfg['run_id'],
        reason='owner_closed_offline_c04_without_publication',terminal_state='released_c03_only')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--release-dir', default=str(DEFAULT_RELEASE_DIR))
    sub = p.add_subparsers(dest='cmd', required=True)

    sp_ver = sub.add_parser('verify-release')
    sp_close=sub.add_parser('close-offline-lease');sp_close.add_argument('--c04-config',required=True);sp_close.add_argument('--owner-authorized',action='store_true',required=True)

    sp_prep = sub.add_parser('prepare-c04')
    sp_prep.add_argument('--settings')
    sp_prep.add_argument('--runs-dir')
    sp_prep.add_argument('--state-dir')
    sp_prep.add_argument('--run-id', required=True)
    sp_prep.add_argument('--c04-root')
    sp_prep.add_argument('--c04-run-id')
    sp_prep.add_argument('--decision-ms', type=int)
    sp_prep.add_argument('--clock-mode', choices=['live_advancing', 'historical_fixed'])
    sp_prep.add_argument('--collector-v4', help='Explicit read-only Collector V4 SQLite path')
    sp_prep.add_argument('--acquisition-ledger', help='Bounded acquisition ledger path for live C04 native checks')
    sp_prep.add_argument('--offline', action='store_true', help='Explicitly force offline frozen-only C04 session')
    sp_prep.add_argument('--handoff-notes')
    sp_prep.add_argument('--c04-skill-id', default=DEFAULT_C04_SKILL_ID)
    sp_prep.add_argument('--no-direct-image-transport', action='store_true')

    sp_brief = sub.add_parser('render-c04-brief')
    sp_brief.add_argument('--handoff', required=True)

    sp_pub = sub.add_parser('publish-c04')
    sp_pub.add_argument('--c04-config', required=True)
    sp_pub.add_argument('--bundle-dir')
    sp_pub.add_argument('--expected-revision', type=int)
    sp_pub.add_argument('--at-ms', type=int)

    sp_del = sub.add_parser('stamp-delivery')
    sp_del.add_argument('--bundle-dir', required=True)
    sp_del.add_argument('--delivered-ms', type=int)

    sp_rec = sub.add_parser('reconcile-receipt')
    sp_rec.add_argument('--c04-config', required=True)
    sp_rec.add_argument('--bundle-dir')
    sp_rec.add_argument('--c05-inbox-dir')

    sp_adv = sub.add_parser('advance-clock')
    sp_adv.add_argument('--c04-config', required=True)
    sp_adv.add_argument('--new-decision-ms', type=int)

    sp_auto = sub.add_parser('auto-publish')
    sp_auto.add_argument('--c04-config', required=True)
    sp_auto.add_argument('--bundle-dir')
    sp_auto.add_argument('--expected-revision', type=int)
    sp_auto.add_argument('--at-ms', type=int)
    sp_auto.add_argument('--c05-inbox-dir')
    sp_auto.add_argument('--c05-ledger')
    sp_auto.add_argument('--usage-file', help='Optional host-provided LLM usage JSON')

    sp_c5 = sub.add_parser('consume-c05')
    sp_c5.add_argument('--handover', required=True)
    sp_c5.add_argument('--ledger', required=True)

    a = p.parse_args(argv)
    if a.cmd == 'verify-release':
        out = verify_release_manifest(a.release_dir)
    elif a.cmd == 'prepare-c04':
        _bind_release(a.release_dir)
        import research_session as rs
        import collector_evidence as _ce
        s = None
        if a.settings:
            s = rs.settings(a.settings)
            runs_dir = a.runs_dir or s['runs_dir']
            state_dir = a.state_dir or str(rs._state_dir(s))
        else:
            if not a.runs_dir or not a.state_dir:
                p.error('--settings or both --runs-dir and --state-dir required')
            runs_dir, state_dir = a.runs_dir, a.state_dir
        if a.offline:
            live_native = False
            v4_path = None
            acq_ledger = None
            eff_clock_mode = a.clock_mode or 'historical_fixed'
        else:
            live_native = bool(s.get('public_network_authorized', False)) if s is not None else False
            v4_path = a.collector_v4 or (s.get('collector_v4_path') if s is not None else None)
            if not v4_path and (s is None or s.get('collector_enabled', True) is not False):
                cand_v4 = _ce.v4_cache_path(state_dir)
                if cand_v4.is_file() and _ce.detect_schema(cand_v4) == 'v4':
                    v4_path = str(cand_v4)
            acq_ledger = a.acquisition_ledger  # None -> prepare_c04_session assigns run-owned c04_acquisition_ledger.json
            eff_clock_mode = a.clock_mode
        out = prepare_c04_session(
            runs_dir=runs_dir,
            state_dir=state_dir,
            run_id=a.run_id,
            c04_root=a.c04_root,
            c04_run_id=a.c04_run_id,
            c04_skill_id=a.c04_skill_id,
            decision_ms=a.decision_ms,
            clock_mode=eff_clock_mode,
            direct_image_transport_verified=not a.no_direct_image_transport,
            handoff_notes=a.handoff_notes,
            release_dir=a.release_dir,
            live_native_enabled=live_native,
            collector_v4_path=v4_path,
            acquisition_ledger=acq_ledger,
            structural_index_enabled=s.get('structural_index_enabled', True) if s else True,
            shadow_capacity_db=(Path(runs_dir).resolve().parent / 'c05' / 'c05.sqlite3'
                                if s and s.get('c05_shadow_enabled') is True and not a.offline else None),
        )
    elif a.cmd == 'render-c04-brief':
        print(render_c04_task_brief(a.handoff))
        return
    elif a.cmd == 'publish-c04':
        out = publish_c04_bundle(
            a.c04_config,
            bundle_dir=a.bundle_dir,
            expected_revision=a.expected_revision,
            at_ms=a.at_ms,
            release_dir=a.release_dir,
        )
    elif a.cmd=='close-offline-lease':
        out=close_offline_lease(a.c04_config,owner_authorized=a.owner_authorized,release_dir=a.release_dir)
    elif a.cmd == 'stamp-delivery':
        out = stamp_operator_delivery(a.bundle_dir, delivered_ms=a.delivered_ms)
    elif a.cmd == 'reconcile-receipt':
        out = reconcile_publication_receipt(
            a.c04_config, bundle_dir=a.bundle_dir, release_dir=a.release_dir, c05_inbox_dir=a.c05_inbox_dir,
        )
    elif a.cmd == 'advance-clock':
        out = advance_live_decision_clock(a.c04_config, new_decision_ms=a.new_decision_ms)
    elif a.cmd == 'auto-publish':
        out = auto_publish_and_handoff(
            a.c04_config,
            bundle_dir=a.bundle_dir,
            expected_revision=a.expected_revision,
            at_ms=a.at_ms,
            release_dir=a.release_dir,
            c05_inbox_dir=a.c05_inbox_dir,
            c05_ledger_path=a.c05_ledger,
        )
        if getattr(a, 'usage_file', None):
            uobj = _read_json_nosym(a.usage_file)
            out['usage_telemetry'] = _record_c04_usage_telemetry(_read_json_nosym(a.c04_config), uobj, run_id=out.get('c04_run_id'))
    elif a.cmd == 'consume-c05':
        out = consume_c05_handover(a.handover, ledger_path=a.ledger)
    else:
        raise ValueError(f'unknown command: {a.cmd}')
    print(json.dumps(out, indent=2, ensure_ascii=False, allow_nan=False))


def publish_progressive_candidate_from_orchestrator(
    store,
    *,
    run_id: str,
    bundle_id: str,
    candidate_id: str,
    plan: dict,
    plan_revision: int | None = None,
    c04_run_id: str | None = None,
    expected_plan_revision: int | None = None,
    reserve_risk: bool = True,
    max_portfolio_risk_usd: float = 1000.0,
    max_cluster_risk_usd: float = 500.0,
    now_ms: int | None = None,
    ts_ms: int | None = None,
) -> dict:
    """Opt-in progressive candidate publisher; batch publish_c04_bundle remains default."""
    return store.publish_progressive_candidate(
        run_id=run_id,
        bundle_id=bundle_id,
        candidate_id=candidate_id,
        plan=plan,
        plan_revision=plan_revision,
        c04_run_id=c04_run_id,
        expected_plan_revision=expected_plan_revision,
        reserve_risk=reserve_risk,
        max_portfolio_risk_usd=max_portfolio_risk_usd,
        max_cluster_risk_usd=max_cluster_risk_usd,
        now_ms=now_ms,
        ts_ms=ts_ms,
    )


if __name__ == '__main__':
    main()
