"""Scenario-specific readiness diagnostics. No professional verdict or routing authority.
Legacy opportunity conditions are not copied into new two-sided scenarios.
"""
from c04_conditions import validate_condition, evaluate_lifecycle

GROUPS={'wake','readiness','invalidation','expiry'}


def leaves(node):
    if node is None:return []
    if node['kind'] in ('all','any'):
        return [x for c in node['conditions'] for x in leaves(c)]
    return [node]


def contract_blockers(s, *, symbol=None):
    conditions=s.get('conditions')
    if conditions is None:return ['scenario-specific conditions missing; legacy opportunity predicates are not sufficient for promotion']
    if not isinstance(conditions,dict) or set(conditions)!=GROUPS:raise ValueError('scenario conditions must contain wake/readiness/invalidation/expiry')
    for k,v in conditions.items():
        if v is not None:validate_condition(v,allow_clock=k in ('wake','expiry'))
    blockers=[]
    for k in ('readiness','invalidation','expiry'):
        if conditions[k] is None:blockers.append(f'scenario {k} unspecified')
    # A price predicate is a measured condition, not a professional conclusion.
    # Explicit qualitative confirmation must be independently evidenced before promotion.
    if conditions['readiness'] is not None and not _requires_qualitative(conditions['readiness']):
        blockers.append('scenario readiness must require evidence-backed professional confirmation on every alternative path; price/event alone is only a wake or supporting condition')
    inv=s.get('invalidation') or {}
    if symbol is None and isinstance(inv.get('binding'),dict): symbol=inv['binding'].get('symbol')
    if inv.get('level') is not None and inv.get('observation_type') in ('closed_bar','live_snapshot') and conditions['invalidation'] is not None:
        direction=s.get('direction')
        def effective(n):
            # A fixed boundary is unconditional: OR may include other invalidators,
            # AND cannot require an unrelated additional fact to trigger it.
            if n['kind']=='any': return any(effective(c) for c in n['conditions'])
            if n['kind']=='all': return all(effective(c) for c in n['conditions'])
            return (n['kind']=='price' and n['level']==inv['level']
                    and n['observation_type']==inv['observation_type'] and n['lane']==inv.get('lane')
                    and (symbol is None or n['symbol']==symbol)
                    and n['op'] in (('lt','lte') if direction=='long' else ('gt','gte')))
        if not effective(conditions['invalidation']):
            blockers.append('fixed analytical invalidation not represented by unconditional matching instrument, direction, level, observation type and lane; reconcile before promotion')
    return blockers


def _requires_qualitative(n):
    if n['kind']=='qualitative':return True
    if n['kind']=='all':return any(_requires_qualitative(c) for c in n['conditions'])
    if n['kind']=='any':return all(_requires_qualitative(c) for c in n['conditions'])
    return False


def scenario_status(s,observations,now_ms,*,confirmed=None,since_ms=None,prior_invalidated=False,historical_coverage_complete=False,symbol=None,cutoff_ms=None,publication_ms=None,prior_wake_state=None):
    blockers=contract_blockers(s,symbol=symbol)
    if blockers:return {'scenario_id':s['scenario_id'],'structural_ready_supported':False,'contract_blockers':blockers,'production_routable':False}
    # Scenario promotion must use dated host-qualified records, not legacy bare booleans.
    dated={k:v for k,v in (confirmed or {}).items() if isinstance(v,list)}
    status=evaluate_lifecycle(s['conditions'],observations,now_ms,dated,since_ms=since_ms,prior_invalidated=prior_invalidated,historical_coverage_complete=historical_coverage_complete and since_ms is not None,strict_temporal=True,cutoff_ms=cutoff_ms,publication_ms=publication_ms,prior_wake_state=prior_wake_state)
    return {'scenario_id':s['scenario_id'],**status,'contract_blockers':[],'production_routable':False}
