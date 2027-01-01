"""Authoritative C04 intelligence-state governance helpers.

Called exclusively under intelligence_state.py's authoritative file lock and
single-revision owner. Handles dossier preservation across upstream scopes,
transitive dependency review propagation, per-scenario invalidation/checkpoint
tracking, and fail-closed C04 publication validation.
"""
import copy
import hashlib
import json

from c04_conditions import ms
from c04_context import HANDLE, EvidenceReader, candidate_lineage, permitted_evidence_scope
from c04_handover import _walk, validate_draft
from c04_retention import merge_revisions
from c04_scenario_state import contract_blockers

C04_STATE_KEY = 'c04_intelligence'
C04_STATE_SCHEMA = 'openbot-c04-intelligence-v1'


def canonical_digest(obj):
    """Return deterministic SHA-256 hex digest of a canonical JSON value."""
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def empty_c04_section():
    """Return a clean empty C04 state section."""
    return {
        'schema': C04_STATE_SCHEMA,
        'history': [],
        'requires_review': {},
        'checkpoints': {},
        'confirmations': {},
        'handle_dependencies': {},
        'last_c04_publication': None,
        'opportunity_publications': {},
    }


def _collect_condition_handles(node, out):
    if not isinstance(node, dict):
        return
    if node.get('kind') in ('all', 'any'):
        for child in node.get('conditions') or ():
            _collect_condition_handles(child, out)
    elif set(node)=={'wake','readiness','invalidation','expiry'}:
        for child in node.values(): _collect_condition_handles(child,out)
    elif node.get('kind') == 'price':
        rh = node.get('reference_handle')
        if isinstance(rh, str) and HANDLE.fullmatch(rh):
            out.add(rh)
        b = node.get('binding')
        if isinstance(b, dict) and isinstance(b.get('handle_id'), str) and HANDLE.fullmatch(b['handle_id']):
            out.add(b['handle_id'])


def collect_dossier_handles(dossier):
    """Collect every structured 32-hex evidence handle referenced by a C04 dossier."""
    out = set()
    for h in dossier.get('supporting_handles') or ():
        if isinstance(h, str) and HANDLE.fullmatch(h):
            out.add(h)
    _collect_condition_handles(dossier.get('conditions'), out)
    for sc in dossier.get('scenarios') or ():
        if not isinstance(sc, dict):
            continue
        _collect_condition_handles(sc.get('conditions'), out)
        entry = sc.get('entry_region') or {}
        for h in entry.get('origin_handles') or ():
            if isinstance(h, str) and HANDLE.fullmatch(h):
                out.add(h)
        inv = sc.get('invalidation') or {}
        if isinstance(inv.get('binding'), dict) and isinstance(inv['binding'].get('handle_id'), str):
            out.add(inv['binding']['handle_id'])
        for ref in sc.get('references') or ():
            if isinstance(ref, dict) and isinstance(ref.get('binding'), dict) and isinstance(ref['binding'].get('handle_id'), str):
                out.add(ref['binding']['handle_id'])
        fr = sc.get('friction') or {}
        for sub_k in ('slippage', 'funding'):
            eh = (fr.get(sub_k) or {}).get('evidence_handle') if isinstance(fr.get(sub_k), dict) else None
            if isinstance(eh, str) and HANDLE.fullmatch(eh):
                out.add(eh)
    for vr in dossier.get('visual_records') or ():
        if not isinstance(vr, dict):
            continue
        adj = vr.get('adjudication') or {}
        for h in adj.get('supporting_handles') or ():
            if isinstance(h, str) and HANDLE.fullmatch(h):
                out.add(h)
        for chk in adj.get('exact_checks') or ():
            b = chk.get('binding') if isinstance(chk, dict) else None
            if isinstance(b, dict) and isinstance(b.get('handle_id'), str) and HANDLE.fullmatch(b['handle_id']):
                out.add(b['handle_id'])
    return out


def latest_dossiers_by_id(section):
    """Return mapping of opportunity_id -> latest dossier entry in section history."""
    out = {}
    for item in section.get('history') or ():
        out[item['opportunity_id']] = item
    return out


def collect_c04_preserved_handles(state):
    """Collect all handles referenced by surviving C04 dossiers and confirmations."""
    if not isinstance(state, dict):
        return []
    section = state.get(C04_STATE_KEY)
    if not isinstance(section, dict):
        return []
    out = []
    seen = set()

    def _add(h):
        if isinstance(h, str) and HANDLE.fullmatch(h) and h not in seen:
            seen.add(h)
            out.append(h)

    for dossier in latest_dossiers_by_id(section).values():
        for h in sorted(collect_dossier_handles(dossier)):
            _add(h)
    for oid_map in (section.get('confirmations') or {}).values():
        if not isinstance(oid_map, dict):
            continue
        for sid_map in oid_map.values():
            if not isinstance(sid_map, dict):
                continue
            for recs in sid_map.values():
                if not isinstance(recs, list):
                    continue
                for rec in recs:
                    if isinstance(rec, dict):
                        for h in rec.get('source_handles') or ():
                            _add(h)
    return out


def _transitive_handle_deps(handle_id, reg_a, reg_b=None, *, handle_deps_map=None, runs_root=None, extract_deps=None):
    """Walk known registry/stored/on-disk dependencies for a handle without exposing unrelated entries."""
    visited = set()
    queue = [handle_id]
    ordered = []
    deps_map = handle_deps_map or {}
    while queue:
        h = queue.pop(0)
        if h in visited:
            continue
        visited.add(h)
        ordered.append(h)
        for d in deps_map.get(h) or ():
            if d not in visited:
                queue.append(d)
        for reg in (reg_a, reg_b):
            if not isinstance(reg, dict) or h not in reg:
                continue
            ent = reg[h]
            for d in ent.get('dependencies') or ():
                if d not in visited:
                    queue.append(d)
            if runs_root is not None and extract_deps is not None:
                try:
                    deps = extract_deps(ent, runs_root)
                except Exception:
                    deps = ()
                for d in deps:
                    if d not in visited:
                        queue.append(d)
    return ordered


def validate_c04_section(section, evidence_registry, *, err_cls=ValueError):
    """Validate C04 intelligence section structure, revision lineage, and registry coverage."""
    if not isinstance(section, dict) or section.get('schema') != C04_STATE_SCHEMA:
        raise err_cls(f"invalid {C04_STATE_KEY}.schema: expected {C04_STATE_SCHEMA}")
    history = section.get('history')
    if not isinstance(history, list):
        raise err_cls(f'{C04_STATE_KEY}.history must be a list')
    try:
        merge_revisions(history, [])
    except ValueError as exc:
        raise err_cls(f'{C04_STATE_KEY}.history invalid: {exc}') from exc

    reg = evidence_registry if isinstance(evidence_registry, dict) else {}
    for idx, d in enumerate(history):
        if not isinstance(d, dict):
            raise err_cls(f'{C04_STATE_KEY}.history[{idx}] must be an object')
        try:
            _walk(d)
        except ValueError as exc:
            raise err_cls(f'{C04_STATE_KEY}.history[{idx}] contains forbidden or nonfinite field: {exc}') from exc
        if not isinstance(d.get('c04_run_id'), str) or not d['c04_run_id'].strip():
            raise err_cls(f'{C04_STATE_KEY}.history[{idx}] missing c04_run_id')
        if not isinstance(d.get('source_run_id'), str) or not d['source_run_id'].strip():
            raise err_cls(f'{C04_STATE_KEY}.history[{idx}] missing source_run_id')
        if type(d.get('source_cutoff_ms')) is not int or d['source_cutoff_ms'] < 0:
            raise err_cls(f'{C04_STATE_KEY}.history[{idx}] invalid source_cutoff_ms')
        if type(d.get('decision_ms')) is not int or d['decision_ms'] < d['source_cutoff_ms']:
            raise err_cls(f'{C04_STATE_KEY}.history[{idx}] decision_ms precedes source_cutoff_ms')

    for oid, d in latest_dossiers_by_id(section).items():
        for h in sorted(collect_dossier_handles(d)):
            if h not in reg:
                raise err_cls(f"{C04_STATE_KEY} latest dossier '{oid}' references missing registry handle '{h}'")

    rr = section.get('requires_review')
    if not isinstance(rr, dict) or any(
        not isinstance(k, str) or not isinstance(v, list) or any(not isinstance(r, str) or not r.strip() for r in v)
        for k, v in rr.items()
    ):
        raise err_cls(f'{C04_STATE_KEY}.requires_review must map opportunity_id to reason strings')

    cps = section.get('checkpoints')
    if not isinstance(cps, dict):
        raise err_cls(f'{C04_STATE_KEY}.checkpoints must be an object')
    for oid, sc_map in cps.items():
        if not isinstance(oid, str) or not isinstance(sc_map, dict):
            raise err_cls(f'{C04_STATE_KEY}.checkpoints entry invalid for {oid!r}')
        for sid, cp in sc_map.items():
            if not isinstance(sid, str) or not isinstance(cp, dict):
                raise err_cls(f'{C04_STATE_KEY}.checkpoints[{oid}][{sid!r}] must be an object')
            if type(cp.get('last_checked_ms')) is not int or cp['last_checked_ms'] < 0:
                raise err_cls(f'{C04_STATE_KEY}.checkpoints[{oid}][{sid}] invalid last_checked_ms')
            if 'last_verified_ms' in cp and (type(cp['last_verified_ms']) is not int or not 0<=cp['last_verified_ms']<=cp['last_checked_ms']):
                raise err_cls('invalid continuous checkpoint clock')
            if type(cp.get('prior_invalidated')) is not bool:
                raise err_cls(f'{C04_STATE_KEY}.checkpoints[{oid}][{sid}] prior_invalidated must be bool')
            if type(cp.get('historical_coverage_complete')) is not bool:
                raise err_cls(f'{C04_STATE_KEY}.checkpoints[{oid}][{sid}] historical_coverage_complete must be bool')

    confs = section.get('confirmations')
    if not isinstance(confs, dict):
        raise err_cls(f'{C04_STATE_KEY}.confirmations must be an object')
    for oid, sid_map in confs.items():
        if not isinstance(sid_map, dict):
            raise err_cls(f'{C04_STATE_KEY}.confirmations[{oid!r}] must be an object')
        for sid, q_map in sid_map.items():
            if not isinstance(q_map, dict):
                raise err_cls(f'{C04_STATE_KEY}.confirmations[{oid}][{sid!r}] must be an object')
            for qid, recs in q_map.items():
                if not isinstance(recs, list):
                    raise err_cls(f'{C04_STATE_KEY}.confirmations[{oid}][{sid}][{qid!r}] must be a list')
                for rec in recs:
                    if not isinstance(rec, dict) or type(rec.get('value')) is not bool or rec.get('eligible') is not True:
                        raise err_cls(f'{C04_STATE_KEY} confirmation record requires bool value and eligible=True')
                    if type(rec.get('observed_ms')) is not int or type(rec.get('available_ms')) is not int or rec['available_ms'] < rec['observed_ms']:
                        raise err_cls(f'{C04_STATE_KEY} confirmation record has invalid clocks')
                    shs = rec.get('source_handles') or []
                    if not shs or any(h not in reg for h in shs):
                        raise err_cls(f'{C04_STATE_KEY} confirmation record source_handles missing from registry')

    pubs=section.get('opportunity_publications',{})
    if not isinstance(pubs,dict): raise err_cls('invalid opportunity publication map')
    latest=latest_dossiers_by_id(section)
    for oid,p in pubs.items():
        if not isinstance(p,dict) or oid not in latest or p.get('opportunity_revision')!=latest[oid]['revision'] or p.get('c04_run_id')!=latest[oid]['c04_run_id'] or any(not isinstance(p.get(k),str) or len(p[k])!=64 for k in ('draft_sha256','receipt_sha256')):
            raise err_cls('invalid opportunity publication provenance')
    last_pub = section.get('last_c04_publication')
    if last_pub is not None and not isinstance(last_pub, dict):
        raise err_cls(f'{C04_STATE_KEY}.last_c04_publication must be null or object')
    last_bv = section.get('last_book_views')
    if last_bv is not None and not isinstance(last_bv, dict):
        raise err_cls(f'{C04_STATE_KEY}.last_book_views must be null or object')
    hdeps = section.get('handle_dependencies')
    if hdeps is not None and (not isinstance(hdeps, dict) or any(not HANDLE.fullmatch(str(k)) or not isinstance(v, list) for k, v in hdeps.items())):
        raise err_cls(f'{C04_STATE_KEY}.handle_dependencies must map 32-hex handles to lists')


def propagate_c04_review(
    prior_state,
    next_state,
    *,
    ineligible_statuses,
    hypothesis_matches_symbol,
    repaired_symbols=(),
    changed_dependency_refs=(),
    extra_invalidated_handles=(),
    runs_root=None,
    extract_deps=None,
):
    """Preserve prior C04 intelligence across upstream updates and flag affected dossiers."""
    prior_sec = prior_state.get(C04_STATE_KEY) if isinstance(prior_state, dict) else None
    if not isinstance(prior_sec, dict):
        return copy.deepcopy(next_state)

    out = copy.deepcopy(next_state)
    section = copy.deepcopy(prior_sec)
    old_reg = (prior_state.get('evidence_registry') or {}) if isinstance(prior_state, dict) else {}
    new_reg = out.get('evidence_registry') or {}
    repaired_set = {str(s).upper() for s in (repaired_symbols or ()) if s}
    changed_refs = set(changed_dependency_refs or ())
    extra_bad = set(extra_invalidated_handles or ())

    old_bs = (prior_state.get('benchmark_state') or {}) if isinstance(prior_state, dict) else {}
    new_bs = out.get('benchmark_state') or {}
    benchmark_changed = (old_bs != new_bs)

    old_hyps = {h['id']: h for h in ((prior_state.get('hypotheses') or ()) if isinstance(prior_state, dict) else ()) if isinstance(h, dict) and 'id' in h}
    new_hyps = {h['id']: h for h in (out.get('hypotheses') or ()) if isinstance(h, dict) and 'id' in h}
    changed_hyps = {
        hid for hid in (set(old_hyps) | set(new_hyps))
        if old_hyps.get(hid) != new_hyps.get(hid) or (new_hyps.get(hid) or {}).get('state') in ('requires_revalidation', 'invalidated', 'retired')
    }

    rr = section.setdefault('requires_review', {})
    hdeps_map = section.get('handle_dependencies') if isinstance(section.get('handle_dependencies'), dict) else {}
    for oid, dossier in latest_dossiers_by_id(section).items():
        reasons = set(rr.get(oid, []))
        direct_handles = collect_dossier_handles(dossier)
        for qmap in (section.get('confirmations',{}).get(oid) or {}).values():
            for records in qmap.values():
                for rec in records: direct_handles.update(rec.get('source_handles',()))
        for h in sorted(direct_handles):
            closure = _transitive_handle_deps(
                h, new_reg, old_reg,
                handle_deps_map=hdeps_map,
                runs_root=runs_root,
                extract_deps=extract_deps,
            )
            for dep in closure:
                old_ent = old_reg.get(dep)
                new_ent = new_reg.get(dep)
                changed_or_missing = (
                    new_ent is None
                    or (old_ent is not None and old_ent.get('sha256') != new_ent.get('sha256'))
                    or (old_ent is not None and old_ent.get('status') != new_ent.get('status'))
                    or (new_ent.get('status') in ineligible_statuses)
                    or (new_ent.get('eligibility') not in ('eligible_authoritative', 'complete_reconciled'))
                    or (dep in extra_bad)
                )
                if changed_or_missing:
                    prefix = 'evidence_changed_or_ineligible:' if dep == h else 'transitive_dependency_changed:'
                    reasons.add(prefix + dep)

        sym = str(dossier.get('symbol', '')).upper()
        if sym and sym in repaired_set:
            reasons.add('symbol_cache_repaired:' + sym)

        for dlink in dossier.get('dependency_links') or ():
            if not isinstance(dlink, dict):
                continue
            ref = dlink.get('ref')
            kind = dlink.get('kind')
            if ref in changed_refs:
                reasons.add('dependency_changed:' + ref)
            if kind == 'benchmark_regime' and benchmark_changed:
                reasons.add('benchmark_regime_changed:' + ref)
            if ref in changed_hyps:
                reasons.add('upstream_hypothesis_changed:' + ref)
            if sym and any(hypothesis_matches_symbol({'id': ref}, rs) for rs in repaired_set):
                reasons.add('dependency_symbol_repaired:' + ref)

        if reasons:
            rr[oid] = sorted(reasons)

    out[C04_STATE_KEY] = section
    return out


def prepare_c04_state_update(
    current_state,
    draft,
    context,
    *,
    runs_root,
    expected_revision,
    chart_dir=None,
    snapshot=None,
    authorized_handles=(),
    authorized_registry_entries=None,
    at_ms,
    err_cls=ValueError,
    rev_err_cls=RuntimeError,
):
    """Validate a C04 draft against authoritative state and build the next full state object."""
    if not isinstance(current_state, dict) or type(current_state.get('revision')) is not int:
        raise err_cls('published base intelligence_state.json required before C04 publication')
    cur_rev = current_state['revision']
    if type(expected_revision) is not int or cur_rev != expected_revision:
        raise rev_err_cls(f'expected revision {expected_revision}, actual {cur_rev}')
    if draft.get('base_state_revision') != cur_rev:
        raise rev_err_cls(f"draft base_state_revision {draft.get('base_state_revision')} != current revision {cur_rev}")

    candidate_state = copy.deepcopy(current_state)
    reg = candidate_state.setdefault('evidence_registry', {})
    extra_auth_handles = list(authorized_handles or ())
    if authorized_registry_entries:
        for h, ent in authorized_registry_entries.items():
            if not HANDLE.fullmatch(h):
                raise err_cls(f'invalid authorized registry handle: {h!r}')
            if h in reg and reg[h].get('sha256') != ent.get('sha256'):
                raise err_cls(f'authorized handle {h} conflicts with existing immutable registry entry')
            reg[h] = copy.deepcopy(ent)
            if h not in extra_auth_handles:
                extra_auth_handles.append(h)

    decision_ms = ms(draft.get('decision_ms'), 'decision_ms')
    reader = EvidenceReader(reg, runs_root, decision_ms)
    chart_verifier = None
    if chart_dir is not None and snapshot is not None:
        from c04_visual_receipts import verify_record
        chart_verifier = lambda vr, hs: verify_record(vr, hs, chart_dir=chart_dir, snapshot=snapshot, reader=reader)

    prior_section = copy.deepcopy(current_state.get(C04_STATE_KEY) or empty_c04_section())
    if prior_section.get('schema') != C04_STATE_SCHEMA:
        raise err_cls(f"unsupported existing {C04_STATE_KEY} schema: {prior_section.get('schema')!r}")
    prior_latest = latest_dossiers_by_id(prior_section)

    receipt = validate_draft(
        draft,
        context,
        reader=reader,
        known_prior_ids=tuple(prior_latest),
        authorized_handles=tuple(dict.fromkeys(extra_auth_handles)),
        chart_verifier=chart_verifier,
    )

    permitted = permitted_evidence_scope(context, reader=reader, authorized_handles=tuple(dict.fromkeys(extra_auth_handles)))
    receipt_by_id = {r['opportunity_id']: r for r in receipt['opportunities']}

    new_dossiers = []
    for o in draft['opportunities']:
        oid = o['opportunity_id']
        r = receipt_by_id[oid]
        cited = collect_dossier_handles(o)
        if not cited <= permitted:
            raise err_cls(f"opportunity '{oid}' cites handles outside permitted evidence scope")
        for h in sorted(cited):
            if h not in reg or not reader.inspect(h)['eligible']:
                raise err_cls(f"opportunity '{oid}' references unverified or ineligible handle '{h}'")
        if o['preparation'] in ('suitable_now', 'suitable_conditional'):
            if r['blocking_evidence_and_geometry']:
                raise err_cls(f"opportunity '{oid}' blocked by evidence/geometry: {r['blocking_evidence_and_geometry'][0]}")
            if r['routing_contract_blockers']:
                raise err_cls(f"opportunity '{oid}' blocked by routing contract: {r['routing_contract_blockers'][0]}")
            for sc_c in r['scenario_contracts']:
                if sc_c['contract_blockers']:
                    raise err_cls(f"opportunity '{oid}' scenario '{sc_c['scenario_id']}' blocked: {sc_c['contract_blockers'][0]}")

        entry = copy.deepcopy(o)
        entry.pop('research_lineage', None)
        lineage = candidate_lineage(context, o)
        if lineage is not None:
            entry['research_lineage'] = lineage
        entry['c04_run_id'] = draft['c04_run_id']
        entry['source_run_id'] = draft['source_run_id']
        entry['source_cutoff_ms'] = draft['source_cutoff_ms']
        entry['source_handover_sha256'] = draft['source_handover_sha256']
        entry['decision_ms'] = decision_ms
        entry['base_state_revision'] = cur_rev
        entry['published_ms'] = at_ms
        new_dossiers.append(entry)

    # Identify exact repeated retries BEFORE merging so review markers are never cleared by a retry.
    repeated_ids = set()
    for entry in new_dossiers:
        oid = entry['opportunity_id']
        old_d = prior_latest.get(oid)
        if old_d is not None and entry['revision'] == old_d['revision']:
            comparable_new = {k: v for k, v in entry.items() if k not in ('published_ms', 'base_state_revision')}
            comparable_old = {k: v for k, v in old_d.items() if k not in ('published_ms', 'base_state_revision')}
            if comparable_new != comparable_old:
                raise err_cls(f"stale or conflicting revision {entry['revision']} for '{oid}'")
            entry['published_ms'] = old_d['published_ms']
            entry['base_state_revision'] = old_d['base_state_revision']
            repeated_ids.add(oid)

    prior_section['history'] = merge_revisions(prior_section['history'], new_dossiers)
    rr = prior_section.setdefault('requires_review', {})
    cps = prior_section.setdefault('checkpoints', {})
    hdeps = prior_section.setdefault('handle_dependencies', {})
    for o in draft['opportunities']:
        for h in sorted(collect_dossier_handles(o)):
            meta = reader.inspect(h)
            if meta.get('dependencies'):
                hdeps[h] = list(dict.fromkeys(meta['dependencies']))

    for entry, o in zip(new_dossiers, draft['opportunities']):
        oid = entry['opportunity_id']
        r = receipt_by_id[oid]
        has_blockers = bool(r['blocking_evidence_and_geometry'] or r['routing_contract_blockers'])
        if oid in repeated_ids:
            # Never clear dependency-review markers from a mere repeated draft.
            pass
        elif not has_blockers:
            rr.pop(oid, None)
        else:
            reasons = set(rr.get(oid, []))
            for b in r['blocking_evidence_and_geometry'] + r['routing_contract_blockers']:
                reasons.add('draft_blocker:' + b)
            rr[oid] = sorted(reasons)

        if oid in repeated_ids:
            continue # retries must never reset continuity, confirmations or provenance
        sc_cps = cps.setdefault(oid, {})
        prior_d = prior_latest.get(oid) or {}
        if prior_d and decision_ms < prior_d['decision_ms']:
            raise err_cls('opportunity revision decision clock regressed')
        old_scs = {s['scenario_id']:s for s in prior_d.get('scenarios',())}
        prior_section.setdefault('confirmations',{}).pop(oid,None)
        for sc in o.get('scenarios') or ():
            sid = sc['scenario_id']
            prev_cp = sc_cps.get(sid) or {}
            old_sc=old_scs.get(sid)
            if old_sc and ((old_sc.get('conditions') or {}).get('invalidation') != (sc.get('conditions') or {}).get('invalidation') or old_sc.get('direction')!=sc.get('direction')):
                raise err_cls('changed invalidation/direction requires a new scenario identity')
            prior_inv = bool(prev_cp.get('prior_invalidated', False) or o.get('market_readiness') == 'invalidated')
            sc_cps[sid] = {
                'last_checked_ms': max(decision_ms,prev_cp.get('last_checked_ms',0)),
                # An explicitly revised dossier must re-establish continuity if
                # the prior assessment was invalidated by dependency review or source change.
                'continuity_origin_ms': prev_cp.get('continuity_origin_ms',prev_cp.get('source_decision_ms',decision_ms)),
                'last_verified_ms': (prev_cp.get('continuity_origin_ms',prev_cp.get('source_decision_ms',decision_ms))
                    if oid in (current_state.get(C04_STATE_KEY) or {}).get('requires_review',{}) or prior_d.get('source_run_id') not in (None,entry['source_run_id'])
                    else prev_cp.get('last_verified_ms', prev_cp.get('source_decision_ms',decision_ms))),
                'observation_receipts': copy.deepcopy(prev_cp.get('observation_receipts',{})) if prior_d.get('source_run_id')==entry['source_run_id'] else {},
                'prior_invalidated': prior_inv,
                'historical_coverage_complete': False,
                'opportunity_revision': entry['revision'],
                'source_decision_ms': decision_ms,
            }

    draft_sha = canonical_digest(draft)
    receipt_sha = canonical_digest(receipt)
    prior_section['last_c04_publication'] = {
        'c04_run_id': draft['c04_run_id'],
        'source_run_id': draft['source_run_id'],
        'source_cutoff_ms': draft['source_cutoff_ms'],
        'decision_ms': decision_ms,
        'published_ms': at_ms,
        'base_state_revision': cur_rev,
        'state_revision': cur_rev + 1,
        'draft_sha256': draft_sha,
        'receipt_sha256': receipt_sha,
        'requested_preparation_count': receipt['requested_preparation_count'],
    }

    pubs=prior_section.setdefault('opportunity_publications',{})
    for entry in new_dossiers:
        oid=entry['opportunity_id']
        if oid not in repeated_ids or oid not in pubs:
            pubs[oid]={**prior_section['last_c04_publication'],'opportunity_revision':entry['revision']}
    if receipt.get('book_views') is not None:
        prior_section['last_book_views'] = copy.deepcopy(receipt['book_views'])
    candidate_state[C04_STATE_KEY] = prior_section
    candidate_state['revision'] = cur_rev + 1
    ts = candidate_state.setdefault('timestamps', {})
    # Never advance last_complete_cutoff_ms from a C04 publication.
    ts['decision_ms'] = max(int(ts.get('decision_ms', 0)), decision_ms)
    ts['published_ms'] = at_ms
    return candidate_state, receipt
