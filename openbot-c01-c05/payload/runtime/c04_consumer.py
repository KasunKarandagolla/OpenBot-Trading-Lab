"""C05 consumer contract: diagnostic preview plus authoritative fail-closed handoff evaluation.

The authoritative consumer verifies state revision, draft/receipt digests, freshness,
both blocker classes, scenario ownership & readiness semantics, and pending execution
economics obligations. It never authorizes trading or constructs orders in C04.
"""
from copy import deepcopy

from c04_conditions import evaluate, ms
from c04_context import EvidenceReader
from c04_handover import _walk
from c04_scenario_state import contract_blockers, leaves
from c04_state import (
    C04_STATE_KEY,
    C04_STATE_SCHEMA,
    canonical_digest,
    collect_dossier_handles,
    latest_dossiers_by_id,
)
import intelligence_state as ist


def preview(draft, receipt):
    if (receipt.get('schema')!='openbot-c04-offline-validation-v1' or receipt.get('production_routable') is not False
        or receipt.get('c04_run_id')!=draft.get('c04_run_id') or receipt.get('source_run_id')!=draft.get('source_run_id')
        or receipt.get('decision_ms')!=draft.get('decision_ms')):raise ValueError('draft/receipt identity mismatch')
    rows=receipt.get('opportunities',[]); items=draft.get('opportunities',[])
    by_id={r['opportunity_id']:r for r in rows}
    if len(rows)!=len(by_id) or set(by_id)!={o['opportunity_id'] for o in items} or len(items)!=len(by_id):raise ValueError('dossier receipt coverage mismatch')
    plans=[]
    for o in items:
        if o['preparation'] not in ('suitable_now','suitable_conditional'):continue
        r=by_id[o['opportunity_id']]
        if not all(k in r for k in ('routing_contract_blockers','blocking_evidence_and_geometry','scenario_contracts','execution_economics_unknown')):
            raise ValueError('legacy receipt must be revalidated')
        blockers=list(r['blocking_evidence_and_geometry'])+list(r['routing_contract_blockers'])
        plans.append({'opportunity_id':o['opportunity_id'],'symbol':o['symbol'],'preparation':o['preparation'],
                      'status':'blocked' if blockers else 'offline_preparation_preview_only','blockers':blockers,
                      'actual_execution_economics_unknown':r['execution_economics_unknown'],
                      'scenarios':deepcopy(o['scenarios']),'thesis':o['thesis'],'rivals':deepcopy(o['rivals']),
                      'dependency_links':deepcopy(o['dependency_links']),'remaining_obligations':deepcopy(o['c05_obligations']),
                      'production_routable':False,'market_readiness_verified':False})
    return {'schema':'openbot-c04-c05-preview-v1','c04_run_id':draft['c04_run_id'],'plans':plans,'production_routable':False,
            'note':'Preview only; not a C05 production consumer, state publication, fresh market readiness or trade authorization.'}


def consume_authoritative(
    state_path,
    draft,
    receipt,
    *,
    runs_root,
    expected_state_revision,
    observations=(),
    confirmations=None,
    now_ms=None,
    max_decision_age_ms=None,
):
    """Fail-closed authoritative C05 consumer contract bound to published state & disk artifacts."""
    if runs_root is None:
        raise ValueError('runs_root required for authoritative C05 consumption')
    if (
        receipt.get('schema') != 'openbot-c04-offline-validation-v1'
        or receipt.get('production_routable') is not False
        or receipt.get('c04_run_id') != draft.get('c04_run_id')
        or receipt.get('source_run_id') != draft.get('source_run_id')
        or receipt.get('decision_ms') != draft.get('decision_ms')
    ):
        raise ValueError('draft/receipt identity mismatch')
    _walk(draft)
    if observations or confirmations:
        raise ValueError("raw observations/confirmations prohibited; use host publish_c04_reassessment first")
    if now_ms is None or max_decision_age_ms is None:
        raise ValueError("explicit host evaluation clock and decision freshness policy required")

    state = ist.load_intelligence_state(state_path)
    if state is None:
        raise ValueError('authoritative intelligence_state.json missing')
    ist.validate_intelligence_state(state, runs_root=runs_root, require_disk_verification=True)
    if type(expected_state_revision) is not int or state.get('revision') != expected_state_revision:
        raise ist.RevisionConflictError(f"expected state revision {expected_state_revision}, actual {state.get('revision')}")

    c04_sec = state.get(C04_STATE_KEY)
    if not isinstance(c04_sec, dict) or c04_sec.get('schema') != C04_STATE_SCHEMA:
        raise ValueError('authoritative c04_intelligence section missing or unsupported')
    pubs=c04_sec.get('opportunity_publications') or {}
    draft_digest=canonical_digest(draft);receipt_digest=canonical_digest(receipt)
    eval_now = ms(now_ms,'now_ms')
    if eval_now < draft['decision_ms']:
        raise ValueError('evaluation clock precedes draft decision_ms')
    ms(max_decision_age_ms,'max_decision_age_ms')
    stale_blockers=[]
    if eval_now - draft['decision_ms'] > max_decision_age_ms:
        stale_blockers.append(f'decision_stale_for_c05: age_ms={eval_now - draft["decision_ms"]} > {max_decision_age_ms}')

    rows = receipt.get('opportunities', [])
    items = draft.get('opportunities', [])
    by_id = {r['opportunity_id']: r for r in rows}
    if len(rows) != len(by_id) or set(by_id) != {o['opportunity_id'] for o in items} or len(items) != len(by_id):
        raise ValueError('dossier receipt coverage mismatch')

    reg = state.get('evidence_registry') or {}
    reader = EvidenceReader(reg, runs_root, draft['decision_ms'])
    latest_committed = latest_dossiers_by_id(c04_sec)
    review_map = c04_sec.get('requires_review') or {}
    cps_map = c04_sec.get('checkpoints') or {}
    state_confs = c04_sec.get('confirmations') or {}

    plans = []
    for o in items:
        if o['preparation'] not in ('suitable_now', 'suitable_conditional'):
            continue
        oid = o['opportunity_id']
        r = by_id[oid]
        if not all(k in r for k in ('routing_contract_blockers', 'blocking_evidence_and_geometry', 'scenario_contracts', 'execution_economics_unknown')):
            raise ValueError('legacy receipt missing required routing/economics fields; must be revalidated')

        blockers = list(stale_blockers)
        blockers.extend(r['blocking_evidence_and_geometry'])
        blockers.extend(r['routing_contract_blockers'])
        for sc_c in r['scenario_contracts']:
            for b in sc_c.get('contract_blockers') or ():
                blockers.append(f"{sc_c['scenario_id']}: {b}")

        committed = latest_committed.get(oid)
        if committed is None or committed.get('revision') != o.get('revision'):
            blockers.append(f'committed_state_dossier_mismatch:{oid}')
        pub=pubs.get(oid) or {}
        if (pub.get('opportunity_revision')!=o['revision'] or pub.get('c04_run_id')!=draft['c04_run_id']
            or pub.get('draft_sha256')!=draft_digest or pub.get('receipt_sha256')!=receipt_digest):
            blockers.append('opportunity_publication_provenance_mismatch_or_legacy_republication_required')
        if committed is not None and any(committed.get(k)!=v for k,v in o.items()):
            blockers.append('committed_opportunity_payload_mismatch')
        for reason in review_map.get(oid, ()):
            blockers.append(f'state_requires_review:{reason}')

        for h in sorted(collect_dossier_handles(o)):
            ent = reg.get(h)
            if ent is None or ist._is_registry_entry_invalidated(ent) or not reader.inspect(h).get('eligible'):
                blockers.append(f'evidence_ineligible_or_invalidated:{h}')

        sc_evals=[];eligible_scenarios=[];pending_econ=[]
        from c04_refresh import _observation_identity, _verify_confirmation, attach_published_run
        # Revalidate the pinned files of a committed assessment, once per matching receipt set.
        verified_attachments={}
        for sc in o.get('scenarios') or ():
            sid=sc['scenario_id'];cp=(cps_map.get(oid) or {}).get(sid) or {}
            sb=contract_blockers(sc,symbol=o['symbol'])
            sc_blockers=list(sb)
            st={'scenario_id':sid,'structural_ready_supported':False,'invalidation':None,'expiry':None}
            if cp.get('prior_invalidated') is True or o.get('market_readiness')=='invalidated':
                st['invalidation']=True
            elif cp.get('assessment') is not None and committed is not None:
                if (cp.get('opportunity_revision')!=o['revision'] or cp.get('dossier_sha256')!=canonical_digest(committed)
                    or cp.get('source_run_id')!=draft['source_run_id'] or cp.get('evaluation_ms')!=eval_now):
                    sc_blockers.append('fresh_committed_reassessment_required')
                else:
                    try:
                        files=cp.get('observation_receipts') or {}
                        key=canonical_digest(files)
                        if key not in verified_attachments:
                            from pathlib import Path
                            run_dir=Path(runs_root)/draft['source_run_id']
                            pinned=_observation_identity(run_dir,files,eval_now)
                            nodes=[n for s in o['scenarios'] for g in (s.get('conditions') or {}).values() for n in leaves(g)]
                            syms=sorted({n['symbol'] for n in nodes if n['kind']=='price'}|{o['symbol']})
                            lanes=sorted({n['lane'] for n in nodes if n['kind']=='price' and n['observation_type']=='closed_bar'})
                            attached=attach_published_run(runs_root,draft['source_run_id'],decision_ms=eval_now,
                                       observation_files=tuple(pinned),snapshot_symbols=syms,snapshot_lanes=lanes)
                            if attached['handover_sha256']!=draft['source_handover_sha256'] or attached['snapshot_sha256']!=cp.get('snapshot_sha256'):
                                raise ValueError('committed reassessment source digest changed')
                            verified_attachments[key]=True
                        for qid,recs in ((state_confs.get(oid) or {}).get(sid) or {}).items():
                            for rec in recs: _verify_confirmation(rec,committed,sc,qid,reg,runs_root,eval_now,state['revision'])
                        st=deepcopy(cp['assessment'])
                        if cp.get('historical_coverage_complete') is not True and st.get('invalidation') is not True:
                            st['invalidation']=None;st['structural_ready_supported']=False
                    except (ValueError,OSError,KeyError,TypeError) as exc:
                        sc_blockers.append('committed_reassessment_evidence_unverified:'+str(exc)[:180])
            elif eval_now==draft['decision_ms'] and cp.get('last_checked_ms')==eval_now and cp.get('last_verified_ms')==eval_now:
                # Initial preparation only, before any elapsed reassessment interval.
                # No market readiness claim can be made without a committed assessment.
                expiry=(sc.get('conditions') or {}).get('expiry')
                st['expiry']=evaluate(expiry,[],eval_now) if expiry is not None else None
                st['initial_conditional_only']=True
            else:
                sc_blockers.append('fresh_committed_reassessment_required')
            if st.get('invalidation') is True: sc_blockers.append('scenario_invalidated')
            if st.get('expiry') is True: sc_blockers.append('scenario_expired')
            if st.get('expiry') is None: sc_blockers.append('scenario_expiry_unknown')
            if st.get('invalidation') is None and not st.get('initial_conditional_only'):
                sc_blockers.append('scenario_invalidation_history_unknown')
            ok=not blockers and not sc_blockers
            st['blockers']=list(dict.fromkeys(sc_blockers))
            st['conditional_preparation_allowed']=ok
            st['market_readiness_verified']=bool(ok and st.get('structural_ready_supported') is True)
            st['status']='qualified_for_c05_evaluation' if st['market_readiness_verified'] else 'conditional_preparation_only' if ok else 'blocked'
            sc_evals.append(st)
            if ok:
                eligible_scenarios.append(deepcopy(sc))
                fr=sc.get('friction')
                if fr is None or fr.get('fee_rt_bps_assumed') is None:
                    pending_econ.append(f'{sid}: fee_rt_bps_assumed is null; C05 must supply actual account fee tier')
        ready_part=any(st['market_readiness_verified'] for st in sc_evals)
        cond_prep_ok=bool(eligible_scenarios)
        if cond_prep_ok and r['execution_economics_unknown']:
            pending_econ.append('actual_execution_economics_unknown: confirm account fee tier and live fill depth in C05 (never assume 0)')
        status='qualified_for_c05_evaluation' if ready_part else 'conditional_preparation_only' if cond_prep_ok else 'blocked'
        if not cond_prep_ok:
            blockers.extend(f"{st['scenario_id']}: {b}" for st in sc_evals for b in st['blockers'])
        blockers=list(dict.fromkeys(blockers));pending_econ=list(dict.fromkeys(pending_econ))

        plans.append({
            'opportunity_id': oid,
            'revision': o['revision'],
            'symbol': o['symbol'],
            'preparation': o['preparation'],
            'status': status,
            'conditional_preparation_allowed': cond_prep_ok,
            'market_readiness_verified': ready_part,
            'participation_authorized': False,
            'orders_constructed': False,
            'blockers': blockers,
            'scenario_evaluations': sc_evals,
            'actual_execution_economics_unknown': bool(r['execution_economics_unknown']),
            'pending_execution_economics_obligations': pending_econ,
            'remaining_obligations': deepcopy(o['c05_obligations']),
            'scenarios': eligible_scenarios,
            'dependency_links': deepcopy(o['dependency_links']),
            'production_routable': False,
        })

    # Do not return a plan if another publisher replaced the pinned revision while we read evidence.
    if (ist.load_intelligence_state(state_path) or {}).get('revision')!=expected_state_revision:
        raise ist.RevisionConflictError('state revision changed during C05 consumption')
    return {
        'schema': 'openbot-c04-c05-handoff-v1',
        'c04_run_id': draft['c04_run_id'],
        'source_run_id': draft['source_run_id'],
        'state_revision': state['revision'],
        'decision_ms': draft['decision_ms'],
        'evaluated_ms': eval_now,
        'plans': plans,
        'production_routable': False,
        'execution_authorized': False,
        'c05_contract_only': True,
    }
