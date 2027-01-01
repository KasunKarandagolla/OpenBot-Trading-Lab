"""Typed, bounded three-valued predicates. Pure evaluation; no polling or execution."""
from c04_economics import number
from decimal import Decimal
from math import gcd
import operator

OPS = {'gt':operator.gt,'gte':operator.ge,'lt':operator.lt,'lte':operator.le,'eq':operator.eq}
LANES = {'15m','1h','4h','1d'}
LANE_STEP_MS = {'15m': 900_000, '1h': 3_600_000, '4h': 14_400_000, '1d': 86_400_000}
MAX_ENTRY_SEQUENCE_MS = 4 * LANE_STEP_MS['1d']


def ms(v, name):
    if type(v) is not int or v < 0:
        raise ValueError(f'{name}: nonnegative epoch milliseconds required')
    return v


def text(v, name):
    if not isinstance(v,str) or not v.strip():
        raise ValueError(f'{name}: nonempty text required')
    return v


def validate_readiness_evidence(node, depth=0):
    """Validate the portable shape. C05 checks capability, scope and acquisition semantics."""
    if depth > 5 or not isinstance(node, dict):
        raise ValueError('invalid or overly nested readiness evidence')
    kind = node.get('kind')
    if kind in ('all', 'any'):
        children = node.get('conditions')
        if set(node) != {'kind', 'conditions'} or not isinstance(children, list) or not 1 <= len(children) <= 16:
            raise ValueError('readiness evidence requires 1?16 children')
        return sum(validate_readiness_evidence(child, depth + 1) for child in children)
    if kind == 'entry_sequence' and set(node) == {'kind'}:
        return 1
    required = {'kind', 'metric', 'unit'}
    if kind != 'metric' or not required <= set(node) <= required | {'op', 'value', 'recheck'}:
        raise ValueError('readiness metric requires metric, unit and optional comparison/recheck')
    if not isinstance(node['metric'], dict):
        raise ValueError('readiness evidence metric must be an object')
    text(node['unit'], 'readiness evidence unit')
    if ('op' in node) != ('value' in node) or ('op' in node and node['op'] not in OPS):
        raise ValueError('readiness evidence comparison requires supported op and value')
    if 'value' in node:
        number(node['value'], 'readiness evidence threshold')
    if 'recheck' in node and type(node['recheck']) is not bool:
        raise ValueError('readiness evidence recheck must be boolean')
    return 1


def validate_obligation_bindings(bindings, obligations, conditions, entry_sequence):
    """Classify source prose explicitly at C04, by original obligation index."""
    if bindings is None:
        return
    if (not isinstance(bindings, list) or not isinstance(obligations, list)
            or len(bindings) != len(obligations) or len(bindings) > 32):
        raise ValueError('c05_obligation_bindings must classify every c05_obligations item in order')

    def readiness_ids(node):
        kind = (node or {}).get('kind')
        if kind in ('all', 'any'):
            return {value for child in node['conditions'] for value in readiness_ids(child)}
        return {node['id']} if kind == 'qualitative' and 'evidence' in node else set()

    conditions = conditions or {}
    ids = readiness_ids(conditions.get('readiness'))
    for item in bindings:
        kind = item.get('kind') if isinstance(item, dict) else None
        if kind == 'readiness' and set(item) == {'kind', 'condition_id'} and item['condition_id'] in ids:
            continue
        if kind == 'entry_sequence' and set(item) == {'kind'} and entry_sequence is not None:
            continue
        if kind in ('invalidation', 'expiry') and set(item) == {'kind'} and conditions.get(kind) is not None:
            continue
        if kind == 'context' and set(item) == {'kind'}:
            continue
        raise ValueError('c05 obligation must reference a declared readiness, ordered sequence, invalidation, expiry or contextual item')


def validate_condition(node, depth=0, *, allow_clock=True, allow_evidence=True):
    if depth>8 or not isinstance(node,dict):
        raise ValueError('invalid or overly nested condition')
    kind=node.get('kind')
    if kind in ('all','any'):
        children=node.get('conditions')
        if set(node)!={'kind','conditions'} or not isinstance(children,list) or not 1<=len(children)<=32:
            raise ValueError('boolean condition requires 1–32 children')
        for c in children: validate_condition(c, depth+1,allow_clock=allow_clock,allow_evidence=allow_evidence)
    elif kind=='clock_at_or_after':
        if not allow_clock or set(node)!={'kind','at_ms'}:
            raise ValueError('calendar clock allowed only for wake/expiry, not readiness/invalidation')
        ms(node['at_ms'],'at_ms')
    elif kind=='price':
        req_keys={'kind','symbol','observation_type','lane','op','level','max_age_ms','reference_handle'}
        opt_keys=req_keys|{'binding'}
        if not req_keys<=set(node) or not set(node)<=opt_keys: raise ValueError('price predicate fields mismatch')
        text(node['symbol'],'symbol'); text(node['reference_handle'],'reference_handle')
        if node['op'] not in OPS: raise ValueError('unsupported comparison')
        if (node['observation_type']=='closed_bar' and node['lane'] not in LANES) or (node['observation_type']=='live_snapshot' and node['lane'] is not None) or node['observation_type'] not in ('closed_bar','live_snapshot'):
            raise ValueError('observation type/lane mismatch')
        number(node['level'],'level',positive=True); ms(node['max_age_ms'],'max_age_ms')
        if node.get('binding') is not None:
            b=node['binding']
            if not isinstance(b,dict) or set(b)!={'handle_id','field','symbol','lane'}:
                raise ValueError('price predicate binding fields mismatch')
            text(b.get('handle_id'),'binding.handle_id'); text(b.get('field'),'binding.field'); text(b.get('symbol'),'binding.symbol')
            if b.get('lane') is not None and b.get('lane') not in LANES:
                raise ValueError('price predicate binding lane invalid')
    elif kind in ('event_confirmed','qualitative'):
        required = {'kind', 'id', 'description'}
        optional = {'evidence'} if kind == 'qualitative' and allow_evidence else set()
        if not required <= set(node) <= required | optional:
            raise ValueError('condition requires id and description')
        text(node['id'],'id'); text(node['description'],'description')
        if 'evidence' in node and validate_readiness_evidence(node['evidence']) > 16:
            raise ValueError('at most 16 observations may support a readiness condition')
    else: raise ValueError(f'unsupported condition kind: {kind}')


def evaluate(node, observations, now_ms, confirmed=None, *, as_of_ms=None):
    """observations are already evidence-qualified host observations; absent/stale/future => unknown.
    confirmed maps event/qualitative ids to evidence-backed bools supplied by caller, not clock inference.
    """
    validate_condition(node); ms(now_ms,'now_ms')
    as_of_ms=now_ms if as_of_ms is None else ms(as_of_ms,'as_of_ms')
    if as_of_ms<now_ms:raise ValueError('as_of clock precedes evaluation clock')
    confirmed=confirmed or {}
    def ev(n):
        kind=n['kind']
        if kind in ('all','any'):
            v=[ev(c) for c in n['conditions']]
            if kind=='all': return False if False in v else None if None in v else True
            return True if True in v else None if None in v else False
        if kind=='clock_at_or_after': return now_ms>=n['at_ms']
        if kind in ('event_confirmed','qualitative'):
            value=confirmed.get(n['id'])
            if type(value) is bool:return value
            if isinstance(value,list):
                matched=[r for r in value if isinstance(r,dict) and r.get('eligible') is True and type(r.get('value')) is bool and type(r.get('observed_ms')) is int and 0<=r['observed_ms']<=now_ms and type(r.get('available_ms')) is int and r['observed_ms']<=r['available_ms']<=as_of_ms and (r.get('valid_until_ms') is None or type(r['valid_until_ms']) is int and now_ms<=r['valid_until_ms'])]
                if matched:
                    last=max(r['observed_ms'] for r in matched); vals={r['value'] for r in matched if r['observed_ms']==last}
                    return next(iter(vals)) if len(vals)==1 else None
            return None
        matched=[]
        for o in observations:
            if any(o.get(k)!=n[k] for k in ('symbol','observation_type','lane')): continue
            t=o.get('observed_ms')
            if type(t) is not int or t<0 or t>now_ms or now_ms-t>n['max_age_ms']: continue
            available=o.get('available_ms',t)
            if type(available) is not int or not t<=available<=as_of_ms:continue
            if o.get('eligible') is not True: continue
            # observation timestamp is close time for closed bars, provider observation time for snapshot
            matched.append(o)
        if not matched: return None
        latest=max(o['observed_ms'] for o in matched)
        vals=[number(o.get('price'),'observed price',positive=True) for o in matched if o['observed_ms']==latest]
        if len(set(vals))!=1: return None
        return OPS[n['op']](vals[0],n['level'])
    return ev(node)


def _collect_price_nodes(node):
    if node is None: return []
    if node.get('kind')=='price': return [node]
    if node.get('kind') in ('all','any'):
        out=[]
        for c in node.get('conditions',[]): out.extend(_collect_price_nodes(c))
        return out
    return []


def sequence_stage_lane(node):
    """Return the single validated closed lane of a stage's predicates."""
    while node['kind'] in ('all', 'any'):
        node = node['conditions'][0]
    return node['lane']


def entry_sequence_lookback(sequence):
    """Only the path from the first witnessed stage through completion can matter now."""
    return sum(stage['max_wait_ms'] for stage in sequence['stages'][1:]) + sequence['completion_ttl_ms']


def validate_entry_sequence(sequence, symbol):
    """Validate the ordered, same-instrument entry gate inherited by C05."""
    if not isinstance(sequence, dict) or set(sequence) != {'stages', 'completion_ttl_ms'}:
        raise ValueError('entry_sequence requires stages and completion_ttl_ms')
    stages = sequence['stages']
    if not isinstance(stages, list) or not 2 <= len(stages) <= 8:
        raise ValueError('entry_sequence requires 2–8 ordered stages')
    if not 1 <= ms(sequence['completion_ttl_ms'], 'completion_ttl_ms') <= MAX_ENTRY_SEQUENCE_MS:
        raise ValueError('entry_sequence completion TTL is out of bounds')

    def price_terms(node):
        if node['kind'] == 'price':
            yield node
        elif node['kind'] in ('all', 'any'):
            for child in node['conditions']:
                yield from price_terms(child)
        else:
            raise ValueError('entry_sequence supports closed price conditions only')

    def price_matches(node, price):
        if node['kind'] == 'price':
            return OPS[node['op']](price, Decimal(str(node['level'])))
        combine = all if node['kind'] == 'all' else any
        return combine(price_matches(child, price) for child in node['conditions'])

    stage_ids = set()
    previous_step = None
    for stage in stages:
        if not isinstance(stage, dict) or set(stage) != {'id', 'when', 'max_wait_ms'}:
            raise ValueError('entry_sequence stage requires id, when and max_wait_ms')
        stage_id = text(stage['id'], 'entry_sequence stage id')
        if len(stage_id) > 120 or stage_id in stage_ids:
            raise ValueError('entry_sequence stage ids must be unique and at most 120 characters')
        stage_ids.add(stage_id)
        if not 1 <= ms(stage['max_wait_ms'], 'max_wait_ms') <= MAX_ENTRY_SEQUENCE_MS:
            raise ValueError('entry_sequence stage wait is out of bounds')
        condition = stage['when']
        validate_condition(condition, allow_clock=False)
        terms = list(price_terms(condition))
        lane = terms[0]['lane']
        if len(terms) > 16 or any(
            term['symbol'] != symbol or term['lane'] != lane or term['observation_type'] != 'closed_bar'
            or term['max_age_ms'] <= 0 or term.get('binding') is None
            for term in terms
        ):
            raise ValueError('entry_sequence stage requires 1–16 fresh, evidence-bound predicates on its own symbol and one closed lane')
        # All terms inside a stage apply to the same close. Distinct stages
        # may occupy different ranges because each uses a later bar.
        levels = sorted({Decimal(str(term['level'])) for term in terms})
        candidates = [levels[0] / 2, *levels, levels[-1] * 2]
        candidates.extend((a + b) / 2 for a, b in zip(levels, levels[1:]))
        if not any(price_matches(condition, value) for value in candidates):
            raise ValueError(f'entry_sequence stage {stage_id}: no price satisfies the simultaneous predicates')
        step = LANE_STEP_MS[lane]
        if previous_step is not None and stage['max_wait_ms'] < gcd(previous_step, step):
            raise ValueError(f'entry_sequence stage {stage_id}: wait cannot reach a strictly later close on its lane')
        previous_step = step
    if entry_sequence_lookback(sequence) > MAX_ENTRY_SEQUENCE_MS:
        raise ValueError('entry_sequence replay horizon exceeds four days of retained closed bars')


def _closed_bar_coverage_ok(node, observations, since_ms, now_ms):
    """Verify contiguous closed-bar coverage across [since_ms, now_ms] when historical tracking is active."""
    for pn in _collect_price_nodes(node):
        if pn['observation_type']!='closed_bar': continue
        step=LANE_STEP_MS[pn['lane']]
        all_ts=sorted({
            o['observed_ms'] for o in observations
            if o.get('symbol')==pn['symbol'] and o.get('observation_type')=='closed_bar'
            and o.get('lane')==pn['lane'] and o.get('eligible') is True
            and type(o.get('observed_ms')) is int and 0<=o['observed_ms']<=now_ms
            and type(o.get('available_ms',o['observed_ms'])) is int and o['observed_ms']<=o.get('available_ms',o['observed_ms'])<=now_ms
        })
        if not all_ts: return False
        if all(t%step==step-1 for t in all_ts):
            # Exchange closed bars are grid-aligned (t = close inclusive). A bar
            # due exactly at now_ms must be present, not tolerated as a gap.
            first=(since_ms//step)*step+step-1
            last=((now_ms+1)//step)*step-1
            required=max(0,(last-first)//step+1)
            if required:
                present=sum(first<=t<=last for t in all_ts)
                if present!=required: return False
            elif not any(t<=since_ms and since_ms-t<=step for t in all_ts):
                return False
            continue
        # Compatibility for pure diagnostic fixtures with arbitrary time origin.
        # Host archive ingestion separately enforces actual exchange bar grid.
        ts=[t for t in all_ts if since_ms<=t<=now_ms]
        if not ts: return False
        if ts[0]-since_ms > step+1: return False
        for a,b in zip(ts,ts[1:]):
            if b-a > step+1: return False
        if now_ms-ts[-1] > step+1: return False
    return True


def evaluate_lifecycle(conditions, observations, now_ms, confirmed=None, *, since_ms=None, prior_invalidated=False, historical_coverage_complete=True, strict_temporal=False, cutoff_ms=None, publication_ms=None, prior_wake_state=None):
    """Distinct wake/readiness/invalidation/expiry. Unknown invalidation blocks promotion.
    Preserves path-dependent invalidation across [since_ms, now_ms] with composite temporal consistency.
    Never grants execution authorization or automatically changes professional disposition.
    """
    if set(conditions)!={'wake','readiness','invalidation','expiry'}: raise ValueError('condition groups mismatch')
    ms(now_ms,'now_ms')
    if since_ms is not None:
        ms(since_ms,'since_ms')
        if since_ms>now_ms: raise ValueError('since_ms exceeds now_ms')
    out={}
    for k,v in conditions.items():
        if k=='invalidation' and prior_invalidated:out[k]=True;continue
        if v is None: out[k]=None; continue
        validate_condition(v,allow_clock=k in ('wake','expiry'))
        if k!='invalidation':
            out[k]=evaluate(v,observations,now_ms,confirmed)
            continue
        if prior_invalidated:
            out['invalidation']=True
            continue
        start_ms=0 if since_ms is None else since_ms
        checkpoints=sorted({
            o['observed_ms'] for o in observations
            if type(o.get('observed_ms')) is int and start_ms<=o['observed_ms']<=now_ms
        } | {now_ms} | {r['observed_ms'] for vals in (confirmed or {}).values() if isinstance(vals,list) for r in vals if isinstance(r,dict) and type(r.get('observed_ms')) is int and start_ms<=r['observed_ms']<=now_ms})
        tripped=False; uncertain_history=False
        for t in checkpoints:
            # Evaluate the full composite invalidation predicate at each single timestamp t
            # so all([...]) requires all clauses to hold simultaneously at t.
            # Legacy bool False is a current negative, not evidence of historical absence.
            # For historical checkpoints, no positive timeless confirmation can be backdated.
            historical_confirmed={key:val for key,val in (confirmed or {}).items() if isinstance(val,list)} if t<now_ms else confirmed
            verdict=evaluate(v,observations,t,historical_confirmed,as_of_ms=now_ms)
            if verdict is True:
                tripped=True
                break
            if verdict is None:uncertain_history=True
        if tripped:
            out['invalidation']=True
        elif not historical_coverage_complete or (strict_temporal and uncertain_history):
            out['invalidation']=None
        elif since_ms is not None and not _closed_bar_coverage_ok(v,observations,since_ms,now_ms):
            out['invalidation']=None
        else:
            out['invalidation']=evaluate(v,observations,now_ms,confirmed)
    out['structural_ready_supported']=(out['readiness'] is True and out['invalidation'] is False and out['expiry'] is False)
    out['execution_authorized']=False
    if cutoff_ms is not None or publication_ms is not None or prior_wake_state is not None:
        out['wake_detail'] = evaluate_wake_state(
            conditions.get('wake'),
            observations,
            now_ms,
            cutoff_ms=cutoff_ms,
            publication_ms=publication_ms,
            prior_wake_state=prior_wake_state,
            invalidated=(out['invalidation'] is True),
            expired=(out['expiry'] is True),
            confirmed=confirmed,
        )
    return out


WAKE_DERIVED_STATES = (
    'not_yet_satisfied',
    'already_satisfied_at_cutoff',
    'newly_satisfied_prepublication',
    'newly_satisfied_postpublication',
    'previously_satisfied_then_false',
    'unknown_history',
)


def evaluate_wake_state(
    wake_cond,
    observations,
    now_ms,
    *,
    cutoff_ms=None,
    publication_ms=None,
    prior_wake_state=None,
    invalidated=False,
    expired=False,
    confirmed=None,
):
    """Refined temporal wake evaluation reusing the 3-valued AND/OR engine (Blueprint §4.4).
    Tracks origin (cutoff, prepublication, postpublication, unknown), current truth,
    last verified watermark, and prior satisfaction history across all 6 derived states.
    Terminal invalidation/expiry always takes precedence and latches.
    """
    ms(now_ms, 'now_ms')
    if cutoff_ms is not None:
        ms(cutoff_ms, 'cutoff_ms')
        if cutoff_ms > now_ms:
            raise ValueError('cutoff_ms exceeds now_ms')
    if publication_ms is not None:
        ms(publication_ms, 'publication_ms')
        if cutoff_ms is not None and publication_ms < cutoff_ms:
            raise ValueError('publication_ms before cutoff_ms')

    if wake_cond is None:
        return {
            'derived_state': 'not_yet_satisfied',
            'current_truth': None,
            'origin': None,
            'watermark_ms': now_ms,
            'terminal_precedence': bool(invalidated or expired),
            'terminal_reason': 'invalidated' if invalidated else ('expired' if expired else None),
            'emit_new_episode': False,
            'reassessment_recommended': False,
        }

    validate_condition(wake_cond, allow_clock=True)
    current = evaluate(wake_cond, observations, now_ms, confirmed, as_of_ms=now_ms)

    at_cutoff = None
    if cutoff_ms is not None:
        hist_conf = {k: v for k, v in (confirmed or {}).items() if isinstance(v, list)} if cutoff_ms < now_ms else confirmed
        at_cutoff = evaluate(wake_cond, observations, cutoff_ms, hist_conf, as_of_ms=now_ms)

    prepub_satisfied = False
    if publication_ms is not None and cutoff_ms is not None:
        upper_prepub = min(publication_ms, now_ms)
        prepub_pts = sorted({
            o['observed_ms'] for o in observations
            if type(o.get('observed_ms')) is int and cutoff_ms < o['observed_ms'] <= upper_prepub
        } | ({upper_prepub} if upper_prepub > cutoff_ms else set()))
        for t in prepub_pts:
            hc = {k: v for k, v in (confirmed or {}).items() if isinstance(v, list)} if t < now_ms else confirmed
            if evaluate(wake_cond, observations, t, hc, as_of_ms=now_ms) is True:
                prepub_satisfied = True
                break

    prior_ever_true = bool(isinstance(prior_wake_state, dict) and (
        prior_wake_state.get('ever_satisfied')
        or prior_wake_state.get('current_truth') is True
        or prior_wake_state.get('derived_state') in (
            'already_satisfied_at_cutoff',
            'newly_satisfied_prepublication',
            'newly_satisfied_postpublication',
        )
    ))
    # Recross must be supported by an observation after the previous watermark
    # and publication, not merely evaluated later by the wall clock.
    prior_watermark=prior_wake_state.get('watermark_ms',0) if isinstance(prior_wake_state,dict) else 0
    edge_start=max(publication_ms or 0,prior_watermark or 0)
    price_nodes=_collect_price_nodes(wake_cond)
    def nodes(n):
        if n.get('kind') in ('all','any'):
            return [v for c in n.get('conditions',[]) for v in nodes(c)]
        return [n]
    leaves=nodes(wake_cond)
    post_edge=any(o.get('eligible') is True and type(o.get('observed_ms')) is int and edge_start<o['observed_ms']<=now_ms and any(all(o.get(k)==n.get(k) for k in ('symbol','observation_type','lane')) for n in price_nodes) for o in observations)
    post_edge=post_edge or any(n.get('kind')=='clock_at_or_after' and edge_start<n['at_ms']<=now_ms for n in leaves)
    post_edge=post_edge or any(isinstance(r,dict) and r.get('eligible') is True and type(r.get('observed_ms')) is int and edge_start<r['observed_ms']<=now_ms for n in leaves if n.get('kind') in ('event_confirmed','qualitative') for r in ((confirmed or {}).get(n['id'],[]) if isinstance((confirmed or {}).get(n['id']),list) else []))
    prior_origin = prior_wake_state.get('origin') if isinstance(prior_wake_state, dict) else None
    ever_true = bool(prior_ever_true or at_cutoff is True or prepub_satisfied or current is True)

    if current is None:
        derived = 'unknown_history'
        origin = prior_origin or 'unknown'
        emit_episode = False
        reassess = False
    elif current is False:
        if prior_ever_true or at_cutoff is True or prepub_satisfied:
            derived = 'previously_satisfied_then_false'
            origin = prior_origin or ('cutoff' if at_cutoff is True else ('prepublication' if prepub_satisfied else 'postpublication'))
            emit_episode = False
            reassess = True
        elif cutoff_ms is not None and at_cutoff is None and not prior_wake_state:
            derived = 'unknown_history'
            origin = 'unknown'
            emit_episode = False
            reassess = False
        else:
            derived = 'not_yet_satisfied'
            origin = None
            emit_episode = False
            reassess = False
    else:
        if publication_ms is not None and now_ms>publication_ms and isinstance(prior_wake_state,dict) and prior_wake_state.get('current_truth') is False and post_edge:
            derived='newly_satisfied_postpublication';origin='postpublication';emit_episode=True;reassess=False
        elif isinstance(prior_wake_state,dict) and prior_origin=='postpublication' and prior_wake_state.get('current_truth') is True:
            derived='newly_satisfied_postpublication';origin='postpublication';emit_episode=False;reassess=False
        elif at_cutoff is True:
            derived = 'already_satisfied_at_cutoff'
            origin = 'cutoff'
            emit_episode = False
            reassess = True
        elif prepub_satisfied or (publication_ms is not None and now_ms <= publication_ms and at_cutoff is False):
            derived = 'newly_satisfied_prepublication'
            origin = 'prepublication'
            emit_episode = False
            reassess = True
        elif publication_ms is not None and now_ms > publication_ms and post_edge and (at_cutoff is False or (isinstance(prior_wake_state, dict) and prior_wake_state.get('current_truth') is False)):
            derived = 'newly_satisfied_postpublication'
            origin = 'postpublication'
            emit_episode = not (prior_origin == 'postpublication' and isinstance(prior_wake_state, dict) and prior_wake_state.get('current_truth') is True)
            reassess = False
        elif cutoff_ms is None and publication_ms is None:
            if isinstance(prior_wake_state, dict) and prior_wake_state.get('current_truth') is False:
                derived = 'newly_satisfied_postpublication'
                origin = 'postpublication'
                emit_episode = True
                reassess = False
            else:
                derived = 'unknown_history'
                origin = 'unknown'
                emit_episode = False
                reassess = False
        else:
            derived = 'unknown_history'
            origin = 'unknown'
            emit_episode = False
            reassess = False

    terminal = bool(invalidated or expired)
    if terminal:
        emit_episode = False
        reassess = False

    return {
        'derived_state': derived,
        'current_truth': current,
        'at_cutoff': at_cutoff,
        'origin': origin,
        'ever_satisfied': ever_true,
        'watermark_ms': now_ms,
        'terminal_precedence': terminal,
        'terminal_reason': 'invalidated' if invalidated else ('expired' if expired else None),
        'emit_new_episode': emit_episode,
        'reassessment_recommended': reassess,
    }
