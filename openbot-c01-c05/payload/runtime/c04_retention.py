"""Pure C04 retention helpers; no disk, state authority, acquisition or automatic selection.
Integrate under the existing revision owner only after full/partial/targeted preservation tests.
"""
import copy
from c04_conditions import evaluate_lifecycle
from c04_scenario_state import scenario_status


def merge_revisions(prior,updates):
    """Add explicitly revised dossiers, preserving unrelated items and historical revisions.
    prior/updates are validated dossier dictionaries. Optimistic STATE revision lock belongs
    to the existing host publisher. This function only protects per-opportunity revisions.
    """
    if not isinstance(prior,list) or not isinstance(updates,list):raise ValueError('revision lists required')
    history=copy.deepcopy(prior);latest={}
    for item in history:
        oid=item['opportunity_id'];rev=item['revision']
        if type(rev) is not int or rev<1 or rev!=latest.get(oid,{}).get('revision',0)+1:raise ValueError('invalid retained revision sequence')
        latest[oid]=item
    for upd in updates:
        item=copy.deepcopy(upd);oid=item['opportunity_id'];rev=item['revision'];old=latest.get(oid)
        if old and rev==old['revision'] and item==old:continue # identical retry
        if type(rev) is not int or rev!=(old['revision']+1 if old else 1):raise ValueError('stale or skipped opportunity revision')
        if old and any(item.get(k)!=old.get(k) for k in ('symbol','horizon','direction','predecessor_id')):raise ValueError('identity changed; create successor instead')
        pred=item.get('predecessor_id')
        if pred is not None:
            if pred==oid or pred not in latest:raise ValueError('unknown or self predecessor')
            if old is None and not item.get('evolution_reason'):raise ValueError('successor reason missing')
        history.append(item);latest[oid]=item
    return history


def reassessment_plan(dossiers, *, changed_handles, changed_dependency_refs, observations, now_ms, confirmed=None, since_ms_by_id=None, prior_invalidated_ids=(), coverage_complete_by_id=None, prior_invalidated_scenarios=(), scenario_since_ms=None, scenario_coverage=None):
    """Return diagnostic wake/refresh reasons, not a scheduler or final disposition.
    Do not retire solely because a dependency changed; request reassessment. Scope
    suggested symbols is only affected dossiers, not a full market refresh.
    """
    changed_handles=set(changed_handles);changed_dependency_refs=set(changed_dependency_refs)
    since_ms_by_id=since_ms_by_id or {}; prior_inv=set(prior_invalidated_ids); cov_by_id=coverage_complete_by_id or {}
    results=[]
    prior_scenarios=set(prior_invalidated_scenarios);scenario_since_ms=scenario_since_ms or {};scenario_coverage=scenario_coverage or {}
    for d in dossiers:
        oid=d['opportunity_id']
        eh=sorted(set(d.get('supporting_handles',[]))&changed_handles)
        dep=sorted({x['ref'] for x in d.get('dependency_links',[])}&changed_dependency_refs)
        since_ms=since_ms_by_id.get(oid,d.get('decision_ms'))
        prior_bad=oid in prior_inv or d.get('market_readiness')=='invalidated'
        cov_ok=cov_by_id.get(oid,True)
        status=evaluate_lifecycle(d['conditions'],observations,now_ms,confirmed,since_ms=since_ms,prior_invalidated=prior_bad,historical_coverage_complete=cov_ok)
        reasons=[]
        if eh:reasons.append('supporting_evidence_changed')
        if dep:reasons.append('dependency_changed')
        if status['invalidation'] is True:reasons.append('defined_invalidation_observed')
        if status['expiry'] is True:reasons.append('defined_expiry_reached')
        if status['wake'] is True:reasons.append('wake_condition_satisfied')
        scenarios=[]
        for s in d.get('scenarios',[]):
            key=(oid,s['scenario_id'])
            st=scenario_status(s,observations,now_ms,confirmed=confirmed,since_ms=scenario_since_ms.get(key,since_ms),prior_invalidated=prior_bad or key in prior_scenarios,historical_coverage_complete=scenario_coverage.get(key,False),symbol=d['symbol'])
            scenarios.append(st)
            if st.get('wake') is True:reasons.append('scenario_wake:'+s['scenario_id'])
            if st.get('invalidation') is True:reasons.append('scenario_invalidation:'+s['scenario_id'])
            if st.get('expiry') is True:reasons.append('scenario_expiry:'+s['scenario_id'])
        # Opportunity-level readiness is a legacy diagnostic only. The scenario status is separate;
        # no automatic promotion even if all deterministic conditions are supported.
        status['structural_ready_supported']=False
        results.append({'opportunity_id':oid,'symbol':d['symbol'],'changed_handles':eh,'changed_dependencies':dep,'conditions':status,'scenario_statuses':scenarios,'reassessment_reasons':reasons,'requires_researcher_review':bool(reasons),'production_routable':False})
    return {'affected_symbols':sorted({r['symbol'] for r in results if r['requires_researcher_review']}),'dossiers':results,'note':'Pure scoped diagnostic. Unknown conditions remain unknown; no monitoring or acquisition performed.'}


def prune_diagnostic_artifacts(runs_dir, *, keep_latest=10, max_age_days=None, dry_run=True, now_ms=None, active_run_ids=()):
    """Opt-in diagnostic artifact pruning (never deletes active or authoritative published bundles).

    Targets heavy per-run diagnostic subdirectories (`native_histories`,
    `native_positioning`, `feature_cache`) only in older non-active runs while
    preserving reports, handovers, receipts, state JSONs, and authoritative
    published bundles. Defaults to `dry_run=True`.
    """
    import shutil
    import time
    from pathlib import Path
    root = Path(runs_dir).resolve()
    if type(keep_latest) is not int or keep_latest < 0:
        raise ValueError('keep_latest must be nonnegative int')
    if max_age_days is not None and (isinstance(max_age_days, bool) or not isinstance(max_age_days, (int, float)) or max_age_days < 0):
        raise ValueError('max_age_days must be nonnegative number or None')
    now_s = (time.time() if now_ms is None else now_ms / 1000.0)
    active = set(active_run_ids or ())
    if not root.is_dir():
        return {'status': 'missing_root', 'dry_run': bool(dry_run), 'candidates': [], 'reclaimed_bytes': 0}
    runs = sorted(
        (p for p in root.iterdir() if p.is_dir() and p.name not in active),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    diag_names = ('native_histories', 'native_positioning', 'feature_cache')
    candidates = []
    reclaimed = 0
    for idx, rdir in enumerate(runs):
        if idx < keep_latest:
            continue
        if (rdir / 'authoritative_bundle.json').exists() or (rdir / 'c04_authoritative_bundle').is_dir():
            continue
        if max_age_days is not None and (now_s - rdir.stat().st_mtime) < float(max_age_days) * 86400.0:
            continue
        for sub_name in diag_names:
            for target in (rdir / sub_name, rdir / 'research' / sub_name, rdir / 'research' / 'c03_out' / sub_name):
                if not target.is_dir():
                    continue
                size = sum(f.stat().st_size for f in target.rglob('*') if f.is_file())
                candidates.append({'run_id': rdir.name, 'path': str(target), 'bytes': size})
                reclaimed += size
                if not dry_run:
                    shutil.rmtree(target)
    return {
        'status': 'dry_run' if dry_run else 'pruned',
        'dry_run': bool(dry_run),
        'keep_latest': keep_latest,
        'max_age_days': max_age_days,
        'candidates': candidates,
        'reclaimed_bytes': reclaimed,
    }
