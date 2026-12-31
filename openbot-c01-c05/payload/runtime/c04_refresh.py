"""Read-only published-run attachment, scoped later-observation ingestion, and scenario reassessment.

Preserves original frozen anchor, never advances last_complete_cutoff_ms, never exposes the
full host registry, and never auto-promotes disposition or preparation without researcher review.
"""
import re
from pathlib import Path

import comp01_core as core
from c04_conditions import _closed_bar_coverage_ok, ms, text
from c04_context import HANDLE, _case_path, load_case, read_json, sha256
from c04_economics import number
from c04_frozen import FrozenSnapshot
from c04_scenario_state import scenario_status
from c04_state import C04_STATE_KEY
import intelligence_state as ist


def _safe_child_file(root, rel_or_path):
    r = Path(root).resolve()
    p = Path(rel_or_path)
    if p.is_absolute():
        res = p.resolve()
        if r not in res.parents and res != r:
            raise ValueError('observation file outside authorized root')
        rel = p.relative_to(r)
    else:
        rel = p
    cur = r
    for part in rel.parts:
        if part in ('', '.', '..'):
            raise ValueError('unsafe relative observation path')
        cur = cur / part
        if cur.is_symlink():
            raise ValueError('symlink refused in observation path')
    final = cur.resolve()
    if r not in final.parents or not final.is_file():
        raise ValueError('missing or unsafe observation file')
    return final


def frozen_bar_observations(snapshot, symbols, lanes):
    """Extract qualified closed_bar observations from frozen snapshot up to source cutoff."""
    out = []
    for sym in symbols:
        for lane in lanes:
            try:
                rows = snapshot.bars(sym, lane, 240)
            except ValueError as exc:
                if str(exc)=='closed history unavailable': continue
                raise
            for r in rows:
                out.append({
                    'symbol': sym,
                    'observation_type': 'closed_bar',
                    'lane': lane,
                    'observed_ms': r['ct'],
                    'available_ms': r['ct'],
                    'price': float(r['c']),
                    'eligible': True,
                    'source_sha256': snapshot.digest,
                })
    return out


def attach_published_run(
    runs_root,
    run_id,
    *,
    decision_ms,
    state_path=None,
    observation_files=(),
    allowed_observation_root=None,
    snapshot_symbols=(),
    snapshot_lanes=(),
):
    """Attach a published C01-C03 run read-only for C04 development or scoped reassessment."""
    ms(decision_ms, 'decision_ms')
    ist._validate_lineage_ids(run_id, 'owner/state.json')
    root = Path(runs_root).resolve()
    run_dir = (root / run_id)
    if run_dir.is_symlink():
        raise ValueError('symlinked run directory refused')
    run_dir = run_dir.resolve()
    if run_dir.parent != root or not run_dir.is_dir():
        raise ValueError(f'published run not found under runs_root: {run_id}')

    st = read_json(run_dir / 'owner' / 'state.json')
    if st.get('status') not in ('published', 'published_partial', 'published_degraded'):
        raise ValueError('published run required for C04 attachment')
    if decision_ms < int(st['cutoff_ms']):
        raise ValueError('decision_ms precedes published run cutoff_ms')

    man_path = run_dir / 'run_manifest.json'
    if not man_path.is_file() or man_path.is_symlink():
        raise ValueError('published run missing run_manifest.json')
    man = read_json(man_path)
    if man.get('run_id') != run_id or man.get('cutoff_ms') != st.get('cutoff_ms'):
        raise ValueError('published run manifest identity mismatch')

    _, _, handover_sha = load_case(
        run_dir,
        expected_run_id=run_id,
        expected_cutoff_ms=st['cutoff_ms'],
    )

    state_rev = 0
    last_complete = None
    c04_section = None
    if state_path is not None:
        state_obj = ist.load_intelligence_state(state_path)
        if state_obj is not None:
            ist.validate_intelligence_state(state_obj, runs_root=root, require_disk_verification=True)
            state_rev = state_obj['revision']
            last_complete = (state_obj.get('timestamps') or {}).get('last_complete_cutoff_ms')
            c04_section = state_obj.get(C04_STATE_KEY)

    observations = []
    snapshot_sha = (man.get('evidence_snapshot') or {}).get('sha256')
    if snapshot_symbols and snapshot_lanes and snapshot_sha and not (run_dir / 'evidence_snapshot.sqlite').is_file():
        raise ValueError('manifest-pinned frozen snapshot missing')
    if snapshot_symbols and snapshot_lanes and (run_dir / 'evidence_snapshot.sqlite').is_file():
        if not isinstance(snapshot_sha,str) or not re.fullmatch(r'[a-f0-9]{64}',snapshot_sha):
            raise ValueError('frozen snapshot requires manifest digest')
        with FrozenSnapshot(
            run_dir,
            expected_run_id=run_id,
            expected_cutoff_ms=st['cutoff_ms'],
            expected_sha256=snapshot_sha,
        ) as snap:
            observations.extend(frozen_bar_observations(snap, snapshot_symbols, snapshot_lanes))

    obs_root = Path(allowed_observation_root).resolve() if allowed_observation_root else (run_dir / 'research' / 'later_observations').resolve()
    obs_digests = {}
    for obs_file in observation_files or ():
        obs_p = _safe_child_file(obs_root, obs_file)
        ob = read_json(obs_p)
        if ob.get('run_id') != run_id or ob.get('original_cutoff_ms') != st['cutoff_ms']:
            raise ValueError('later observation identity mismatch')
        obs_cutoff = ob.get('observation_cutoff_ms')
        if type(obs_cutoff) is not int or obs_cutoff < st['cutoff_ms'] or obs_cutoff > decision_ms:
            raise ValueError('later observation clock invalid or exceeds decision_ms')
        obs_digests[str(obs_p)] = sha256(obs_p)
        obs_dir = obs_p.parent

        for sr in ob.get('snapshot_rows') or ():
            fp = _safe_child_file(obs_dir, sr['file'])
            if fp.parent != obs_dir or sha256(fp) != sr['sha256']:
                raise ValueError('later snapshot artifact digest mismatch')
            raw = read_json(fp)
            if raw.get('symbol') != sr['symbol']:
                raise ValueError('later ticker symbol mismatch')
            obs_t = sr.get('provider_closeTime') if type(sr.get('provider_closeTime')) is int else obs_cutoff
            avail_t = sr.get('retrieved_ms') if type(sr.get('retrieved_ms')) is int else obs_cutoff
            avail_t = max(obs_t, avail_t)
            if not (0 <= obs_t <= avail_t <= decision_ms):
                raise ValueError('later snapshot observation clock exceeds decision_ms')
            price_val = number(raw.get('lastPrice', sr.get('lastPrice')), 'later snapshot lastPrice', positive=True)
            observations.append({
                'symbol': sr['symbol'],
                'observation_type': 'live_snapshot',
                'lane': None,
                'observed_ms': obs_t,
                'available_ms': avail_t,
                'price': price_val,
                'eligible': True,
                'source_sha256': sr['sha256'],
            })

        for ch in ob.get('closed_histories') or ():
            fp = _safe_child_file(obs_dir, ch['file'])
            if fp.parent != obs_dir or sha256(fp) != ch['sha256']:
                raise ValueError('later closed history digest mismatch')
            m_lane = re.fullmatch(r'klines_([A-Z0-9]{2,30})_(15m|1h|4h|1d)\.csv', fp.name)
            if not m_lane or m_lane.group(1) != ch.get('symbol') or m_lane.group(2) != ch.get('lane'):
                raise ValueError('later closed history filename/symbol/lane mismatch')
            rows = core.load_klines_csv(str(fp))
            if not rows or core._window_error(rows, expected_step=core.IV_MS[ch['lane']]):
                raise ValueError('later closed history noncontiguous or invalid')
            avail_base = ob.get('finished_ms') if type(ob.get('finished_ms')) is int else obs_cutoff
            for r in rows:
                if r['ct'] > obs_cutoff:
                    raise ValueError('closed history extends beyond observation cutoff')
                avail_t = max(r['ct'], avail_base)
                if avail_t <= decision_ms:
                    observations.append({
                        'symbol': ch['symbol'],
                        'observation_type': 'closed_bar',
                        'lane': ch['lane'],
                        'observed_ms': r['ct'],
                        'available_ms': avail_t,
                        'price': float(r['c']),
                        'eligible': True,
                        'source_sha256': ch['sha256'],
                    })

    return {
        'run_id': run_id,
        'run_dir': str(run_dir),
        'cutoff_ms': st['cutoff_ms'],
        'decision_ms': decision_ms,
        'handover_sha256': handover_sha,
        'snapshot_sha256': snapshot_sha,
        'state_revision': state_rev,
        'last_complete_cutoff_ms': last_complete,
        'c04_intelligence_present': c04_section is not None,
        'observations': observations,
        'observation_digests': obs_digests,
        'last_complete_cutoff_ms_unchanged': True,
    }


def build_confirmation_record(
    *,
    qualitative_id,
    value,
    observed_ms,
    available_ms,
    decision_ms,
    state_revision,
    source_handles,
    reader,
    valid_until_ms=None,
    rationale,
):
    """Build a dated, evidence-bound qualitative confirmation record verified against host reader."""
    text(qualitative_id, 'qualitative_id')
    text(rationale, 'rationale')
    if type(value) is not bool:
        raise ValueError('confirmation value must be bool')
    ms(observed_ms, 'observed_ms')
    ms(available_ms, 'available_ms')
    ms(decision_ms, 'decision_ms')
    if available_ms < observed_ms or available_ms > decision_ms:
        raise ValueError('confirmation clocks violate 0 <= observed_ms <= available_ms <= decision_ms')
    if valid_until_ms is not None and (type(valid_until_ms) is not int or valid_until_ms < observed_ms):
        raise ValueError('invalid valid_until_ms')
    if type(state_revision) is not int or state_revision < 1:
        raise ValueError('authoritative state_revision >= 1 required')
    if reader is None:
        raise ValueError('host EvidenceReader required to bind confirmation record')
    if not isinstance(source_handles, (list, tuple)) or not source_handles:
        raise ValueError('non-empty source_handles required')
    unique_handles = list(dict.fromkeys(source_handles))
    for h in unique_handles:
        if not isinstance(h, str) or not HANDLE.fullmatch(h):
            raise ValueError(f'invalid confirmation source handle: {h!r}')
        meta = reader.inspect(h)
        if not meta.get('eligible'):
            raise ValueError(f'ineligible confirmation source handle: {h}')
        if int(meta['observed_ms']) > available_ms:
            raise ValueError(f'confirmation source handle {h} observed after confirmation available_ms')
    return {
        'qualitative_id': qualitative_id,
        'value': value,
        'eligible': True,
        'observed_ms': observed_ms,
        'available_ms': available_ms,
        'valid_until_ms': valid_until_ms,
        'state_revision': state_revision,
        'decision_ms': decision_ms,
        'source_handles': unique_handles,
        'rationale': rationale,
    }


def reassess_opportunity_scenarios(
    dossier,
    *,
    observations,
    now_ms,
    confirmations_by_id=None,
    checkpoints=None,
    publication_ms=None,
    cutoff_ms=None,
    since_ms=None,
):
    """Evaluate owned scenarios against host observations & dated confirmations without auto-promotion."""
    ms(now_ms, 'now_ms')
    cps = checkpoints or {}
    confs = confirmations_by_id or {}
    statuses = []
    updated_checkpoints = {}
    any_wake = False
    any_inv = False
    any_exp = False

    for sc in dossier.get('scenarios') or ():
        sid = sc['scenario_id']
        prev_cp = cps.get(sid) or {}
        origin = since_ms if since_ms is not None else dossier.get('decision_ms')
        sc_since = prev_cp.get('last_verified_ms', origin)
        if prev_cp and now_ms < prev_cp.get('last_checked_ms', 0):
            raise ValueError('reassessment cannot move backwards')
        prior_inv = bool(prev_cp.get('prior_invalidated', False) or dossier.get('market_readiness') == 'invalidated')
        inv_node = (sc.get('conditions') or {}).get('invalidation') if isinstance(sc.get('conditions'), dict) else None
        cov_ok = bool(
            sc_since is not None
            and inv_node is not None
            and _closed_bar_coverage_ok(inv_node, observations, sc_since, now_ms)
        )
        # Sparse live ticks cannot establish continuous absence of a live breach.
        from c04_scenario_state import leaves
        if sc_since is not None and now_ms > sc_since and any(n['kind']=='price' and n['observation_type']=='live_snapshot' for n in leaves(inv_node)):
            cov_ok = False
        st = scenario_status(
            sc,
            observations,
            now_ms,
            confirmed=confs,
            symbol=dossier['symbol'],
            since_ms=sc_since,
            prior_invalidated=prior_inv,
            historical_coverage_complete=cov_ok,
            cutoff_ms=cutoff_ms,publication_ms=publication_ms,prior_wake_state=prev_cp.get('wake_detail'),
        )
        statuses.append(st)
        updated_checkpoints[sid] = {
            'last_checked_ms': now_ms,
            'last_verified_ms': now_ms if cov_ok and st.get('invalidation') is False else sc_since,
            'continuity_origin_ms': prev_cp.get('continuity_origin_ms', prev_cp.get('source_decision_ms',origin)),
            'prior_invalidated': bool(prior_inv or st.get('invalidation') is True),
            'historical_coverage_complete': bool(cov_ok and st.get('invalidation') is not None),
            'source_decision_ms': dossier.get('decision_ms'),
        }
        if st.get('wake_detail') is not None:updated_checkpoints[sid]['wake_detail']=st['wake_detail']
        if st.get('wake') is True:
            any_wake = True
        if st.get('invalidation') is True:
            any_inv = True
        if st.get('expiry') is True:
            any_exp = True

    return {
        'opportunity_id': dossier['opportunity_id'],
        'symbol': dossier['symbol'],
        'now_ms': now_ms,
        'scenario_statuses': statuses,
        'checkpoints': updated_checkpoints,
        'requires_researcher_review': bool(any_wake or any_inv or any_exp),
        'disposition_unchanged': True,
        'production_routable': False,
        'execution_authorized': False,
    }


def _observation_identity(run_dir, files, now_ms=None):
    """Host-selected, digest-pinned observation manifests under this run only."""
    root = Path(run_dir) / 'research' / 'later_observations'
    if not isinstance(files, dict):
        raise ValueError('observation_receipts must map relative manifest paths to SHA-256')
    result = {}
    for rel, digest in files.items():
        if not isinstance(rel, str) or Path(rel).is_absolute() or not re.fullmatch(r'[a-f0-9]{64}', str(digest)):
            raise ValueError('invalid observation receipt')
        p = _safe_child_file(run_dir, Path('research')/'later_observations'/rel)
        if p.name != 'observation.json' or sha256(p) != digest:
            raise ValueError('observation receipt digest mismatch')
        if now_ms is not None:
            manifest=read_json(p)
            if (manifest.get('post_publication') is not True or type(manifest.get('finished_ms')) is not int
                or not 0<=manifest['finished_ms']<=now_ms):
                raise ValueError('post-publication observation manifest unavailable at evaluation clock')
        result[Path(rel).as_posix()] = digest
    return result


def _verify_confirmation(rec, dossier, scenario, qid, registry, runs_root, now_ms, current_revision):
    """Recheck a stored confirmation at its original availability clock, not today's clock."""
    from c04_context import EvidenceReader
    from c04_scenario_state import leaves
    valid_ids = {n['id'] for group in (scenario.get('conditions') or {}).values()
                 for n in leaves(group) if n['kind'] in ('qualitative', 'event_confirmed')}
    if (qid not in valid_ids or rec.get('qualitative_id') != qid
        or rec.get('opportunity_id') != dossier['opportunity_id']
        or rec.get('opportunity_revision') != dossier['revision']
        or rec.get('scenario_id') != scenario['scenario_id']
        or rec.get('eligible') is not True or type(rec.get('value')) is not bool):
        raise ValueError('confirmation identity mismatch')
    if type(rec.get('state_revision')) is not int or not dossier['base_state_revision'] < rec['state_revision'] <= current_revision:
        raise ValueError('confirmation state revision invalid')
    if not (dossier['decision_ms'] <= ms(rec.get('observed_ms'),'observed_ms')
            <= ms(rec.get('available_ms'),'available_ms')
            <= ms(rec.get('decision_ms'),'decision_ms') <= now_ms):
        raise ValueError('confirmation clock outside dossier evaluation')
    ms(rec.get('valid_until_ms'), 'valid_until_ms')
    if rec['valid_until_ms'] < rec['observed_ms']:
        raise ValueError('confirmation expires before observation')
    text(rec.get('rationale'),'rationale')
    handles=rec.get('source_handles') or []
    digests=rec.get('source_sha256') or {}
    if not handles or set(handles)!=set(digests):
        raise ValueError('confirmation evidence digest coverage mismatch')
    reader=EvidenceReader(registry,runs_root,rec['available_ms'])
    for h in handles:
        meta=reader.inspect(h)
        if not meta.get('eligible') or meta.get('sha256')!=digests[h]:
            raise ValueError('confirmation source no longer eligible or digest changed')
    return True


def prepare_authoritative_reassessment(current, opportunity_id, *, runs_root, expected_revision,
                                       expected_opportunity_revision, now_ms, observation_receipts,
                                       confirmation_requests=(), authorized_handles=()):
    """Host-only preparation. No model-facing raw observation/confirmation trust.

    The owner supplies digest-pinned acquisition manifests and explicitly authorizes any
    additional existing registry handles. Qualitative meaning remains a researcher judgment.
    This function is invoked under the existing state lock by publish_c04_reassessment.
    """
    import copy
    from c04_context import EvidenceReader, permitted_evidence_scope
    from c04_state import collect_dossier_handles, latest_dossiers_by_id, canonical_digest
    from c04_scenario_state import leaves
    ms(now_ms,'now_ms')
    if type(expected_revision) is not int or current['revision']!=expected_revision:
        raise ist.RevisionConflictError('reassessment base state revision conflict')
    section=current.get(C04_STATE_KEY) or {}
    dossier=latest_dossiers_by_id(section).get(opportunity_id)
    if dossier is None or type(expected_opportunity_revision) is not int or dossier['revision']!=expected_opportunity_revision:
        raise ist.RevisionConflictError('reassessment dossier revision conflict')
    if now_ms < dossier['decision_ms']:
        raise ValueError('reassessment clock precedes dossier decision')
    reg=current['evidence_registry']
    reader=EvidenceReader(reg,runs_root,now_ms)
    allowed=permitted_evidence_scope({},reader=reader,authorized_handles=tuple(collect_dossier_handles(dossier))+tuple(authorized_handles))
    if any(not reader.inspect(h).get('eligible') for h in collect_dossier_handles(dossier)):
        raise ValueError('dossier evidence ineligible; new professional revision required')
    # Review markers remain sticky; allow a qualified historical invalidation to be recorded
    # even if a benchmark/dependency change requires a new professional revision.
    # Consumer still blocks routing for the marked dossier.
    scenarios={s['scenario_id']:s for s in dossier.get('scenarios',[])}
    cps=section.get('checkpoints',{}).get(opportunity_id,{})
    ist._validate_lineage_ids(dossier['source_run_id'],'owner/state.json')
    run_dir=Path(runs_root).resolve()/dossier['source_run_id']
    if run_dir.is_symlink(): raise ValueError('symlinked source run refused')
    # Preserve all previously pinned local files for this dossier revision. This is
    # local scoped reuse, not repeated market acquisition.
    receipts={}
    for cp in cps.values():
        if cp.get('opportunity_revision')==dossier['revision']:
            for rel,digest in (cp.get('observation_receipts') or {}).items():
                if rel in receipts and receipts[rel]!=digest: raise ValueError('conflicting stored observation digests')
                receipts[rel]=digest
    for rel,digest in _observation_identity(run_dir,observation_receipts,now_ms).items():
        if rel in receipts and receipts[rel]!=digest: raise ValueError('immutable observation receipt changed')
        receipts[rel]=digest
    receipts=_observation_identity(run_dir,receipts,now_ms)
    nodes=[n for sc in scenarios.values() for g in (sc.get('conditions') or {}).values() for n in leaves(g)]
    symbols=sorted({n['symbol'] for n in nodes if n['kind']=='price'}|{dossier['symbol']})
    lanes=sorted({n['lane'] for n in nodes if n['kind']=='price' and n['observation_type']=='closed_bar'})
    attachment=attach_published_run(runs_root,dossier['source_run_id'],decision_ms=now_ms,
                                   observation_files=tuple(receipts),snapshot_symbols=symbols,snapshot_lanes=lanes)
    if attachment['handover_sha256']!=dossier['source_handover_sha256'] or attachment['cutoff_ms']!=dossier['source_cutoff_ms']:
        raise ValueError('reassessment source run identity differs from committed dossier')
    for cp in cps.values():
        if cp.get('opportunity_revision')==dossier['revision'] and cp.get('assessment') is not None and cp.get('snapshot_sha256')!=attachment['snapshot_sha256']:
            raise ValueError('previously verified frozen snapshot identity changed')
    # Use only observations of scenario/dependency symbols and actual condition lanes.
    observations=[o for o in attachment['observations'] if o['symbol'] in symbols and (o['lane'] is None or o['lane'] in lanes)]
    confs=copy.deepcopy(section.get('confirmations',{}).get(opportunity_id,{}))
    for sid,qmap in confs.items():
        if sid not in scenarios: raise ValueError('stored confirmation scenario no longer exists')
        for qid,recs in qmap.items():
            for rec in recs: _verify_confirmation(rec,dossier,scenarios[sid],qid,reg,runs_root,now_ms,expected_revision)
    for request in confirmation_requests:
        if not isinstance(request,dict) or not {'scenario_id','qualitative_id','value','observed_ms','available_ms','source_handles','rationale'}<=set(request) or set(request)-{'scenario_id','qualitative_id','value','observed_ms','available_ms','source_handles','rationale','valid_until_ms'}:
            raise ValueError('invalid host qualitative confirmation request')
        sid=request['scenario_id'];qid=request['qualitative_id']
        if sid not in scenarios or not set(request['source_handles'])<=allowed:
            raise ValueError('confirmation outside authorized scenario/evidence scope')
        # Availability, including transitive dependencies, is checked as-of the actual confirmation.
        bound_reader=EvidenceReader(reg,runs_root,request['available_ms'])
        rec=build_confirmation_record(qualitative_id=qid,value=request['value'],observed_ms=request['observed_ms'],
             available_ms=request['available_ms'],decision_ms=now_ms,state_revision=expected_revision,
             source_handles=request['source_handles'],reader=bound_reader,valid_until_ms=request.get('valid_until_ms',now_ms),rationale=request['rationale'])
        rec.update(opportunity_id=opportunity_id,opportunity_revision=dossier['revision'],scenario_id=sid,
                   source_sha256={h:bound_reader.inspect(h)['sha256'] for h in rec['source_handles']})
        _verify_confirmation(rec,dossier,scenarios[sid],qid,reg,runs_root,now_ms,expected_revision)
        records=confs.setdefault(sid,{}).setdefault(qid,[])
        if rec not in records: records.append(rec)
    out=copy.deepcopy(current);sec=out[C04_STATE_KEY];next_cps=sec['checkpoints'].setdefault(opportunity_id,{})
    statuses=[]
    for sid,sc in scenarios.items():
        one=dict(dossier,scenarios=[sc])
        result=reassess_opportunity_scenarios(one,observations=observations,now_ms=now_ms,
                    confirmations_by_id=confs.get(sid,{}),checkpoints={sid:cps.get(sid,{})},publication_ms=(section.get('opportunity_publications',{}).get(opportunity_id) or {}).get('published_ms'),cutoff_ms=dossier.get('source_cutoff_ms'))
        status=result['scenario_statuses'][0];cp=result['checkpoints'][sid]
        cp.update(opportunity_revision=dossier['revision'],evaluation_ms=now_ms,assessment=status,
                  observation_receipts=receipts,snapshot_sha256=attachment['snapshot_sha256'],
                  dossier_sha256=canonical_digest(dossier),source_run_id=dossier['source_run_id'])
        next_cps[sid]=cp;statuses.append(status)
    sec['confirmations'][opportunity_id]=confs
    # Preserve transitive confirmation evidence in the same registry ownership model.
    for qmap in confs.values():
        for recs in qmap.values():
            for rec in recs:
                for h in rec['source_handles']:
                    deps=reader.inspect(h).get('dependencies') or []
                    if deps: sec['handle_dependencies'][h]=deps
    out['revision']=current['revision']+1
    out['timestamps']['decision_ms']=max(current['timestamps']['decision_ms'],now_ms)
    return out,{'opportunity_id':opportunity_id,'opportunity_revision':dossier['revision'],
                'evaluation_ms':now_ms,'state_revision':out['revision'],'scenario_statuses':statuses,
                'disposition_unchanged':True,'production_routable':False,'execution_authorized':False}


def plan_scoped_book_refresh(current_state, *, target_book, c01_regime_changed=False, cutoff_ms=None):
    """Plan an independent swing or tactical book refresh sharing authoritative state revision
    and fencing without overwriting the opposing book or reusing stale parent regime context (Blueprint §4.4).
    """
    if target_book not in ('swing', 'tactical'):
        raise ValueError(f'invalid target_book: {target_book!r}')
    if not isinstance(current_state, dict) or type(current_state.get('revision')) is not int:
        raise ValueError('authoritative current_state with integer revision required')
    opposing = 'tactical' if target_book == 'swing' else 'swing'
    lanes = ['4h', '1d'] if target_book == 'swing' else ['15m', '1h']
    broaden = bool(c01_regime_changed)
    return {
        'schema': 'openbot-scoped-book-refresh-v1',
        'target_book': target_book,
        'preserved_opposing_book': opposing,
        'base_state_revision': current_state['revision'],
        'target_lanes': ['4h', '1h', '15m'] if broaden else lanes,
        'broaden_to_full_c01_context': broaden,
        'require_fresh_session': True,
        'require_fenced_lease': True,
        'cutoff_ms': cutoff_ms,
        'overwrite_opposing_book': False,
        'conceal_published_decision_age': False,
    }


TERMINAL_REFRESH_OUTCOME_TOKENS = (
    'reassessment_deadline_expired',
    'plan_expired',
    'plan_invalidated',
    'plan_not_monitor_only',
    'plan_state_changed',
    'max_refresh_count_reached',
    'obsolete_plan_changed',
    'terminal_refresh_suppressed',
    'deadline_infeasible',
    'execution_authorized_violation',
)


def is_terminal_refresh_outcome(outcome: str | None) -> bool:
    """Return True when a prior targeted refresh outcome indicates terminal suppression."""
    if not outcome or not isinstance(outcome, str):
        return False
    low = outcome.strip().lower()
    if low == 'expired':
        return True
    return any(tok in low for tok in TERMINAL_REFRESH_OUTCOME_TOKENS)


def request_targeted_c04_refresh(
    *,
    plan_id: str,
    symbol: str,
    plan_state: str,
    has_executable_scenario: bool,
    reason: str,
    now_ms: int,
    prior_refresh_count: int = 0,
    last_refresh_ms: int | None = None,
    cooldown_ms: int = 900_000,
    max_refresh_count: int = 3,
    ttl_ms: int = 3_600_000,
    allow_recursive: bool = False,
    reassessment_deadline_ms: int | None = None,
    entry_expiry_ms: int | None = None,
    estimated_latency_ms: int = 0,
    last_outcome: str | None = None,
) -> dict:
    """Build a bounded, idempotent, deadline-feasible targeted C04 refresh request for MONITOR_ONLY plans."""
    if allow_recursive:
        raise ValueError('recursive C04 refresh is prohibited')
    if plan_state != 'MONITOR_ONLY':
        return {'accepted': False, 'reason': 'plan_not_monitor_only', 'execution_authorized': False}
    if has_executable_scenario:
        return {'accepted': False, 'reason': 'executable_scenario_already_present', 'execution_authorized': False}
    if is_terminal_refresh_outcome(last_outcome):
        return {'accepted': False, 'reason': 'terminal_refresh_suppressed', 'prior_outcome': last_outcome, 'execution_authorized': False}
    deadlines = [
        (int(d), label)
        for d, label in (
            (reassessment_deadline_ms, 'reassessment_deadline_expired_before_enqueue'),
            (entry_expiry_ms, 'plan_expired_before_enqueue'),
        )
        if type(d) is int
    ]
    opp_deadline = min((d for d, _ in deadlines), default=None)
    if deadlines:
        for d, label in sorted(deadlines, key=lambda item: item[0]):
            if now_ms >= d:
                return {'accepted': False, 'reason': label, 'opportunity_deadline_ms': d, 'execution_authorized': False}
        if estimated_latency_ms and int(estimated_latency_ms) > 0 and (now_ms + int(estimated_latency_ms)) >= opp_deadline:
            return {
                'accepted': False,
                'reason': 'deadline_infeasible_for_latency',
                'opportunity_deadline_ms': opp_deadline,
                'estimated_latency_ms': int(estimated_latency_ms),
                'execution_authorized': False,
            }
    if prior_refresh_count >= max_refresh_count:
        return {'accepted': False, 'reason': 'max_refresh_count_reached', 'prior_refresh_count': prior_refresh_count, 'execution_authorized': False}
    if last_refresh_ms is not None and (now_ms - last_refresh_ms) < cooldown_ms:
        return {'accepted': False, 'reason': 'refresh_cooldown_active', 'retry_after_ms': last_refresh_ms + cooldown_ms, 'execution_authorized': False}
    expires_ms = int(now_ms + ttl_ms)
    if opp_deadline is not None:
        expires_ms = min(expires_ms, opp_deadline)
    return {
        'accepted': True,
        'schema': 'openbot-targeted-c04-refresh-v1',
        'plan_id': plan_id,
        'symbol': symbol,
        'reason': reason,
        'requested_ms': int(now_ms),
        'expires_ms': expires_ms,
        'opportunity_deadline_ms': opp_deadline,
        'refresh_attempt': int(prior_refresh_count + 1),
        'max_refresh_count': int(max_refresh_count),
        'cooldown_ms': int(cooldown_ms),
        'allow_recursive': False,
        'execution_authorized': False,
    }
