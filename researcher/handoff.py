"""Versioned, one-way read-only export and disabled consultant extension."""
from dataclasses import asdict,fields
from .contracts import ContractError,digest,encode

ALLOWED_QUESTIONS=frozenset({'SAME_REFERENCE_RIVAL','FIRST_OBSTACLE','SOURCE_GAP','NEXT_CLOSED_RESPONSE'})


def validate_consultation(reply,known_ids):
    if (not isinstance(reply,dict) or set(reply)!={'evidence_ids','next_question'}
            or reply['next_question'] not in ALLOWED_QUESTIONS or not isinstance(reply['evidence_ids'],list)
            or not reply['evidence_ids'] or not set(reply['evidence_ids'])<=set(known_ids)):
        raise ContractError('HYPOTHESIS_UNKNOWN_EVIDENCE')
    return reply


def consult_changed_cards(cards,*,provider=None):
    # A paid runtime, owner-approved model or subagent does not follow from an
    # installed SKILL.md. Keep the extension disabled until separately qualified.
    if provider is not None:raise ContractError('RESEARCH_TOOL_NOT_ALLOWED')
    return {'status':'LLM_DISABLED_NO_APPROVED_PROVIDER','calls':0,'published_cards':len(cards),
        'changed_cards':len(cards),'changed_cards_semantics':'DEPRECATED_ALIAS_OF_PUBLISHED_CARDS; NOT_MODEL_EDITS',
        'model_changed_cards':0,
        'allowed_query_menu':sorted(ALLOWED_QUESTIONS),'deterministic_only_ablation':'IDENTICAL; ZERO_MODEL_CALLS'}


def make_export(report,cards,facts,references,*,shared_evidence=False):
    from copy import deepcopy
    packets=[];wanted={r['card_id'] for r in report['shortlist']}
    reviews={r['card_id']:r for r in report['shortlist']}
    reference_index={r.id:r for r in references}
    evidence_index={};obstacle_index={};graphs={}
    dependency_paths=[];path_groups={}
    def indexed_reference(ref):
        raw=asdict(ref)
        deps=tuple(raw.pop('dependency_ids'))
        if deps:
            group=path_groups.setdefault(deps[0],[])
            for index in group:
                existing=dependency_paths[index]
                length=min(len(existing),len(deps))
                if existing[:length]==deps[:length]:
                    if len(deps)>length:dependency_paths[index]=deps
                    break
            else:
                index=len(dependency_paths)
                group.append(index)
                dependency_paths.append(deps)
            raw['dependency_path']=(index,len(deps))
        return raw
    for c in cards:
        if c.id not in wanted:continue
        ids=set(c.evidence_ids)|set(c.reference.source_ids)|{i for e in c.events for i in e['source_ids']}
        deps={i for i in c.reference.dependency_ids if i in facts}
        review=reviews[c.id]
        ids.update(review['room'].get('evidence_ids',()))
        ids.update(review.get('research_room',{}).get('evidence_ids',()))
        if not all(i in facts for i in ids):raise ContractError('HYPOTHESIS_UNKNOWN_EVIDENCE')
        obstacle_ids=sorted({rid for rid in (review['room'].get('first_obstacle_id'),
            review.get('research_room',{}).get('first_obstacle_id')) if rid in reference_index})
        if shared_evidence:
            evidence_index.update({i:facts[i] for i in ids|deps})
            obstacle_index.update({i:reference_index[i] for i in obstacle_ids})
            # Sibling interpretations carry the same frozen reference, event
            # graph and family timeline. Canonicalize that graph once.
            families=c.formation['families'] if c.formation else None
            graph_id=digest(encode((c.reference.id,c.cutoff,tuple(e['id'] for e in c.events),bool(families))).encode())
            if graph_id not in graphs:
                graph_families=None
                if families:
                    graph_families={}
                    for family,node in families.items():
                        graph_families[family]={**node,
                            'reference':indexed_reference(type(c.reference)(**node['reference'])),
                            'timeline':[(event['id'],event['stage'],event['available_at'])
                                        for event in node['timeline']]}
                graphs[graph_id]={'reference':indexed_reference(c.reference),'events':c.events,
                    'families':graph_families}
            formation={k:v for k,v in c.formation.items() if k!='families'} if c.formation else None
            card={f.name:getattr(c,f.name) for f in fields(c) if f.name not in {'reference','events','formation','hypotheses'}}
            card.update(hypotheses=[asdict(h) for h in c.hypotheses],formation=formation)
            packet={'evidence_ids':sorted(ids),'obstacle_ids':obstacle_ids,'graph_id':graph_id}
        else:
            card=asdict(c)
            packet={'review':review,'evidence':{i:asdict(facts[i]) for i in sorted(ids|deps)},
                'obstacles':[asdict(reference_index[i]) for i in obstacle_ids]}
        packets.append({'card':card,'reference_id':c.reference.id,**packet,
            'analyst_may_decline':True,'decline_side_effects':[]})
    body={'schema_version':'openbot.research-handoff.v2' if shared_evidence else 'openbot.research-handoff.v1',
        'direction':'RESEARCHER_TO_ANALYST_EXPORT_ONLY',
        'mode':report['mode'],'created_at':report['completed_at_utc'],'research_handoffs':packets,
        'trade_authorization':False,'order_authority':False,'execution_connection':None,
        'capabilities':report.get('coverage',{}),'method_registry':report.get('method_coverage',{}),
        'decline_semantics':'Consumer may reject any hypothesis; no callback, state write or execution operation'}
    if shared_evidence:
        instruments={};instrument_keys={}
        evidence={}
        for key,fact in evidence_index.items():
            identity=id(fact.instrument)
            if identity not in instrument_keys:
                raw=asdict(fact.instrument)
                instrument_id=digest(encode(raw).encode())
                instrument_keys[identity]=instrument_id
                instruments[instrument_id]=raw
            evidence[key]={f.name:getattr(fact,f.name) for f in fields(fact) if f.name not in {'id','instrument'}}
            evidence[key]['instrument_id']=instrument_keys[identity]
        body['instruments']=instruments
        body['evidence_index']=evidence
        body['obstacle_index']={i:indexed_reference(r) for i,r in obstacle_index.items()}
        body['dependency_paths']=dependency_paths
        body['graphs']=graphs
    # Coverage/review dictionaries continue to acquire report fields. Freeze
    # their values before hashing; later report updates must not corrupt the
    # persisted export or make an ordinary warm restart fail hash validation.
    body=deepcopy(body)
    return {**body,'payload_sha256':digest(encode(body).encode())}


def decode_export(export):
    """Validate and hydrate existing export evidence; no I/O or consumer call."""
    from decimal import Decimal as D
    from .contracts import Instrument
    from .research import Fact
    from .structures import Reference
    from .candidate_review import StructureCard,Hypothesis
    body={k:v for k,v in export.items() if k!='payload_sha256'}
    shared=export.get('schema_version')=='openbot.research-handoff.v2'
    if (export.get('schema_version') not in {'openbot.research-handoff.v1','openbot.research-handoff.v2'} or export.get('order_authority') is not False
            or export.get('trade_authorization') is not False or export.get('execution_connection') is not None
            or digest(encode(body).encode())!=export.get('payload_sha256')
            or not isinstance(export.get('research_handoffs'),list)):
        raise ContractError('STRUCTURE_CARD_CONTRACT')
    def reference(raw):
        raw={**raw}
        for k in ('lo','hi','atr','tick'):raw[k]=D(str(raw[k]))
        raw['source_ids']=tuple(raw['source_ids'])
        if 'dependency_path' in raw:
            index,length=raw.pop('dependency_path')
            paths=export['dependency_paths']
            if not (type(index) is int and type(length) is int and 0<=index<len(paths)
                    and 0<length<=len(paths[index])):raise ContractError('HYPOTHESIS_UNKNOWN_EVIDENCE')
            raw['dependency_ids']=tuple(paths[index][:length])
        return Reference(**raw)
    result=[];indexed_facts={};indexed_refs={};graphs={}
    if shared:
        instruments={i:Instrument(**raw) for i,raw in export['instruments'].items()}
        for i,raw in export['evidence_index'].items():
            fact={**raw}
            indexed_facts[i]=Fact(id=i,instrument=instruments[fact.pop('instrument_id')],**fact)
        indexed_refs={i:reference(raw) for i,raw in export['obstacle_index'].items()}
        for i,raw in export['graphs'].items():
            ref=reference(raw['reference'])
            families=raw['families']
            if families is not None:
                by_id={event['id']:event for event in raw['events']}
                families={f:{**h,'reference':asdict(reference(h['reference'])),
                    'timeline':[{**by_id[event_id],'stage':stage,'available_at':available_at}
                        for event_id,stage,available_at in h['timeline']]} for f,h in families.items()}
            graphs[i]=(ref,raw['events'],families)
        if any(i!=r.id for i,r in indexed_refs.items()):
            raise ContractError('HYPOTHESIS_UNKNOWN_EVIDENCE')
    for packet in export['research_handoffs']:
        raw={**packet['card']}
        if shared:
            graph_id=packet['graph_id']
            if graph_id not in graphs or graphs[graph_id][0].id!=packet['reference_id']:
                raise ContractError('HYPOTHESIS_UNKNOWN_EVIDENCE')
            raw['reference'],raw['events'],family_nodes=graphs[graph_id]
            if raw['formation'] is not None:raw['formation']={**raw['formation'],'families':family_nodes}
        else:
            raw['reference']=reference(raw['reference'])
        raw['hypotheses']=tuple(Hypothesis(**h) for h in raw['hypotheses'])
        card=StructureCard(**raw);facts={}
        if shared:
            if not set(packet['evidence_ids'])<=indexed_facts.keys() or not set(packet['obstacle_ids'])<=indexed_refs.keys():
                raise ContractError('HYPOTHESIS_UNKNOWN_EVIDENCE')
            ids=set(packet['evidence_ids'])|set(card.reference.dependency_ids).intersection(indexed_facts)
            result.append((card,{i:indexed_facts[i] for i in sorted(ids)},
                [indexed_refs[i] for i in packet['obstacle_ids']]))
            continue
        for key,f in packet['evidence'].items():
            facts[key]=Fact(**{**f,'instrument':Instrument(**f['instrument'])})
            if facts[key].id!=key:raise ContractError('HYPOTHESIS_UNKNOWN_EVIDENCE')
        result.append((card,facts,[reference(r) for r in packet['obstacles']]))
    return result


def replay_export(export,*,as_of):
    """Pure local review replay, with no provider/database/consumer callback."""
    from .candidate_review import review_card
    return [review_card(c,f,refs,as_of=as_of) for c,f,refs in decode_export(export)]
