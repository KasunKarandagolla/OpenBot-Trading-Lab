"""Pure state integration helpers for developer adoption; no authoritative write.
Preserve old dossiers and mark affected ones for review when upstream state changes.
Call under existing authoritative lock in later host integration; these functions
alone do not protect against concurrent upstream publication or route to C05.
"""
from copy import deepcopy
from c04_retention import merge_revisions

KEY='c04_intelligence'
SCHEMA='openbot-c04-retention-preview-v1'


def _section(state):
    section=state.get(KEY,{'schema':SCHEMA,'history':[],'requires_review':{}})
    if not isinstance(section,dict) or section.get('schema')!=SCHEMA or not isinstance(section.get('history'),list) or not isinstance(section.get('requires_review'),dict):raise ValueError('unsupported C04 retention section')
    merge_revisions(section['history'],[])
    return deepcopy(section)


def preserve_across_upstream(prior,candidate,*,changed_dependency_refs=()):
    """Preserve C04 under any upstream scope; flag changes, never mutate originals.
    Caller supplies the genuine upstream candidate and the actual dependency changes.
    This does not merge/repair the upstream registry or advance any upstream clock.
    """
    result=deepcopy(candidate); old=_section(prior)
    if KEY in candidate and candidate[KEY]!=prior.get(KEY):raise ValueError('upstream publication cannot replace C04 section')
    old_reg=prior.get('evidence_registry',{}); new_reg=candidate.get('evidence_registry',{})
    changed=set(changed_dependency_refs); latest={o['opportunity_id']:o for o in old['history']}
    for oid,o in latest.items():
        reasons=set(old['requires_review'].get(oid,[]))
        for h in o.get('supporting_handles',[]):
            if h not in new_reg or old_reg.get(h)!=new_reg.get(h):reasons.add('evidence_changed_or_missing:'+h)
        for d in o.get('dependency_links',[]):
            if d['ref'] in changed:reasons.add('dependency_changed:'+d['ref'])
        if reasons:old['requires_review'][oid]=sorted(reasons)
    result[KEY]=old
    return result


def preview_revision(state,updates,*,expected_revision):
    """Compute candidate extension only; do not advance market timestamps or write.
    Old analytical dossiers must not be passed as qualified live updates by caller.
    """
    if type(expected_revision) is not int or state.get('revision')!=expected_revision:raise ValueError('state revision conflict')
    result=deepcopy(state); section=_section(state)
    section['history']=merge_revisions(section['history'],updates)
    for o in updates:
        if any(h not in state.get('evidence_registry',{}) for h in o.get('supporting_handles',[])):
            raise ValueError('C04 update references evidence outside state registry')
        # Preview cannot certify readiness or clear a host review requirement.
        reasons=set(section['requires_review'].get(o['opportunity_id'],[])); reasons.add('host_validation_required')
        section['requires_review'][o['opportunity_id']]=sorted(reasons)
    result[KEY]=section
    return result
