"""Selected source-backed admission facts. No invented missing market data."""
from decimal import Decimal as D
import time
from .contracts import utc,number,digest,encode
from .research import Fact,fact_id,register_fact
from .observations import WIDTHS
from .economic_sources import book_cost


def attach(card,facts,references,bars,instrument,source,depth,assumptions,*,as_of):
    ids=list(card.evidence_ids);ref=card.reference;received=source['receipt']['received_at_utc']
    def add(measurement,value,units,*,end=None,available=None,provider='OFFICIAL_BINANCE_SELECTED',source_hash=None,age=None):
        end=end or card.cutoff;available=available or received
        source_hash=source_hash or source['source_response_sha256']
        age=age or 300*WIDTHS[card.timeframe]
        received_at=max((available,received),key=utc)
        fid=fact_id(instrument.native_symbol,card.mode,measurement,value,units,card.timeframe,
            end,available,received_at,provider,source_hash,age)
        register_fact(facts,Fact(fid,instrument,measurement,value,units,card.timeframe,end,available,available,
            received_at,provider,source_hash,'EXACT_REPORTED',True,'QUALIFIED',card.mode,age),
            producer='admission_facts.attach')
        ids.append(fid)
    add('DECISION_PRICE',(ref.lo+ref.hi)/2,'USDT_PER_BASE',end=ref.known_at,available=ref.available_at,
        provider='FROZEN_REFERENCE_LEDGER:'+ref.id,source_hash=digest(encode(ref).encode()))
    from .structures import obstacle_state, swing_significance
    from .candidate_review import first_opposing_obstacle
    # Preserve the supported cutoff price independently of any quote.
    cutoff_price=bars[-1]
    add('STRUCTURAL_CUTOFF_PRICE',cutoff_price.close,'USDT_PER_BASE',
        end=cutoff_price.end,available=cutoff_price.available_at or received)
    for i,bar in enumerate(bars):
        if bar.open_ms==utc(ref.created_at).timestamp()*1000:
            prominence=swing_significance(bars,i,ref.kind,ref.atr)
            if prominence is not None and prominence>=1:
                add('REFERENCE_SIGNIFICANCE','HIGH' if prominence>=2 else 'MED','ORDINAL',
                    end=ref.known_at,available=ref.available_at)
            break
    add('DECISION_PROXIMITY',abs(cutoff_price.close-(ref.lo+ref.hi)/2)<=ref.atr,'BOOLEAN')
    side=next(h.direction for h in card.hypotheses if h.family==card.primary_family)
    direction=1 if side=='BULLISH' else -1 if side=='BEARISH' else 0
    origin=(ref.lo+ref.hi)/2
    choice=first_opposing_obstacle(card,references,origin,direction) if direction else None
    if choice and utc(ref.available_at)<=utc(card.window_start):
        _, rid, _, obstacle = choice
        if (obstacle.timeframe == card.timeframe
                and set((*obstacle.source_ids, *obstacle.dependency_ids)) <= {b.id for b in bars}):
            state = obstacle_state(obstacle, bars, direction, as_of=as_of)
            add('OBSTACLE_LIFECYCLE', {'reference_id': rid, 'after': card.window_start,
                'lifecycle_state': state, 'consumed': state in ('CONSUMED', 'INVALIDATED')},
                'REFERENCE_STATE')
    # Horizon and declared scenarios are independently sourceable. A depth gap
    # must not erase unrelated answers or become an undifferentiated UNKNOWN.
    for measurement,value,units in (
        ('ROUND_TRIP_FEE_BPS',D(assumptions['round_trip_fee_assumption_bps']),'BPS'),
        ('FUNDING_BOUND_BPS',D(assumptions['funding_assumption_bound_bps']),'BPS'),
        ('HORIZON_SECONDS',D(assumptions['max_horizon_seconds']),'SECONDS'),
        ('HORIZON_RELEVANT',bool(card.events) and utc(as_of)<=utc(ref.valid_until),'BOOLEAN')):
        add(measurement,value,units,provider='DECLARED_RESEARCH_SCENARIO:'+assumptions['fee_source'],
            source_hash=digest(encode(assumptions).encode()),end=card.cutoff)
    if not depth or not direction:return tuple(ids),{'status':'SOURCE_GAP','reason':'NO_CURRENT_TARGETED_DEPTH',
        'source_gaps':['DEPTH_USDT_WITHIN_ROOM','SLIPPAGE_BOUND_BPS'],
        'answered_independently':['ROUND_TRIP_FEE_BPS_SCENARIO','FUNDING_BOUND_BPS_SCENARIO','HORIZON_RELEVANT']}
    from dataclasses import replace
    from .candidate_review import remaining_room
    room=remaining_room(replace(card,evidence_ids=tuple(ids)),facts,references,as_of=as_of)
    obstacle=next((r for r in references if r.id==room.get('first_obstacle_id')),None)
    cost=book_cost(depth,instrument,notional=assumptions['probe_notional_usdt'],
        obstacle=(obstacle.lo if direction==1 else obstacle.hi) if obstacle else None,direction=direction)
    if cost['status']!='OBSERVED':return tuple(ids),cost
    # These are fresh source observations; future book persistence is conditional.
    common={'end':depth['time'],'available':depth['received'],'source_hash':depth['source_hash'],
        'provider':'OFFICIAL_BINANCE_DISPLAYED_DEPTH','age':30}
    if cost['depth_usdt_within_room'] is not None:
        add('DEPTH_USDT_WITHIN_ROOM',cost['depth_usdt_within_room'],'USDT',**common)
    # Bounds below are explicitly declared scenarios, not account facts or a
    # guarantee of future funding/fills. They can produce only CONDITIONAL.
    for measurement,value,units in (
        ('SLIPPAGE_BOUND_BPS',cost['slippage_excluding_spread_bps']+D(assumptions['additional_slippage_assumption_bps']),'BPS'),
        ):
        add(measurement,value,units,provider='DECLARED_RESEARCH_SCENARIO:'+assumptions['fee_source'],
            source_hash=digest(encode(assumptions).encode()),end=card.cutoff)
    return tuple(ids),{**cost,'assumptions':assumptions,'room':room,
        'horizon_scope':'DECLARED_COST_SCENARIO_INTERVAL; PRICE_ARRIVAL_UNKNOWN'}


def refresh_cached(export,api,pulse,members,assumptions,*,clock,sources,refresh=True):
    """Reassess frozen admissions with current point sources, without history.

    The existing export is the single typed cache contract. New point evidence
    cannot manufacture new closed events or move their original availability.
    """
    from dataclasses import replace,asdict
    from .handoff import decode_export
    from .family_engine import family_formula_version
    from .economic_sources import depth_snapshot
    from .candidate_review import remaining_room
    from .contracts import ContractError
    from .screening import safe_error
    cards=[];facts={};references={};faults=[];depths={};consumed=[]
    for card,own,refs in decode_export(export):
        n=card.native_symbol;inst=members[n]
        if card.formation and card.primary_family not in sources.qualified(n,card.timeframe,card.cutoff,as_of=clock(),formula_version=family_formula_version(card.primary_family)):
            card=replace(card,qualification='TRIAL')
        ids=list(card.evidence_ids)
        def add(measurement,value,units,end,received,provider,source_hash,age=30):
            fid=fact_id(card.id,measurement,value,source_hash)
            own[fid]=Fact(fid,inst,measurement,value,units,'CURRENT',end,end,received,received,
                provider,source_hash,'EXACT_REPORTED',True,'QUALIFIED',card.mode,age,cluster='EXECUTION_FRICTION')
            ids.append(fid);return own[fid]
        if refresh:
            changed={'RESEARCH_PRICE','SPREAD_BPS','DEPTH_USDT_WITHIN_ROOM','SLIPPAGE_BOUND_BPS','HORIZON_RELEVANT'}
            ids=[i for i in ids if own[i].measurement not in changed]
            books=[o for p in pulse if p['kind']=='book' for o in p['observations'] if o['native_symbol']==n]
            if len(books)==1:
                b=books[0];end=b['source_time_utc'];received=b['received_at_utc'];sha=b['source_response_sha256']
                add('RESEARCH_PRICE',(b['values']['bid']+b['values']['ask'])/2,'USDT_PER_BASE',end,received,'OFFICIAL_BINANCE_TOP_OF_BOOK',sha)
                add('SPREAD_BPS',b['values']['spread_bps'],'BPS',end,received,'OFFICIAL_BINANCE_TOP_OF_BOOK',sha)
            else:faults.append({'phase':'cached_quote','symbol':n,'code':'FRESH_BOOK_UNAVAILABLE_OR_AMBIGUOUS'})
            at=clock()
            add('HORIZON_RELEVANT',utc(at)<=utc(card.reference.valid_until),'BOOLEAN',at,at,
                'DECLARED_RESEARCH_SCENARIO:CURRENT_REFERENCE_VALIDITY',digest(encode([card.id,at]).encode()))
            card=replace(card,evidence_ids=tuple(ids))
            room=remaining_room(card,own,refs,as_of=clock())
            if room['status']=='ROOM_EXHAUSTED' and books:
                b=books[0]
                witness=add('OBSTACLE_LIFECYCLE',{'reference_id':room['first_obstacle_id'],
                    'after':card.window_start,'consumed':True,'witnessed_at':b['source_time_utc']},
                    'REFERENCE_STATE',b['source_time_utc'],b['received_at_utc'],'OFFICIAL_BINANCE_TOP_OF_BOOK',
                    b['source_response_sha256'],age=7*86400)
                consumed.append({'native_symbol':n,'candidate_reference_id':card.reference.id,
                    'event_window_start':card.window_start,'obstacle_id':room['first_obstacle_id'],
                    'valid_until':card.reference.valid_until,'fact':asdict(witness)})
            if room['status']=='ROOM_OBSERVED':
                if n not in depths:
                    try:depths[n]=depth_snapshot(api,inst)
                    except (ContractError,OSError,KeyError,ValueError,TypeError) as e:
                        depths[n]=None;faults.append({'phase':'cached_native_depth','symbol':n,'code':safe_error(e)})
                depth=depths[n]
                if depth:
                    side=next(h.direction for h in card.hypotheses if h.family==card.primary_family)
                    direction=1 if side=='BULLISH' else -1
                    obstacle=next(r for r in refs if r.id==room['first_obstacle_id'])
                    cost=book_cost(depth,inst,notional=assumptions['probe_notional_usdt'],
                        obstacle=obstacle.lo if direction==1 else obstacle.hi,direction=direction)
                    if cost['status']=='OBSERVED':
                        add('DEPTH_USDT_WITHIN_ROOM',cost['depth_usdt_within_room'],'USDT',depth['time'],
                            depth['received'],'OFFICIAL_BINANCE_DISPLAYED_DEPTH',depth['source_hash'])
                        add('SLIPPAGE_BOUND_BPS',cost['slippage_excluding_spread_bps']+
                            D(assumptions['additional_slippage_assumption_bps']),'BPS',depth['time'],depth['received'],
                            'DECLARED_RESEARCH_SCENARIO:'+assumptions['fee_source'],
                            digest(encode([depth['source_hash'],assumptions]).encode()))
                    else:faults.append({'phase':'cached_native_depth','symbol':n,'code':cost.get('reason','DEPTH_UNASSESSABLE')})
            card=replace(card,evidence_ids=tuple(dict.fromkeys(ids)))
        cards.append(card);facts.update(own);references.update({r.id:r for r in refs})
    return cards,facts,list(references.values()),faults,consumed


def refresh_selected(cards,facts,references,api,inventory,assumptions,*,clock,max_depth=8,preferred_symbols=(),existing_depths=()):
    """Refresh point evidence after computation, for selected coins only.

    A displayed book at today's quote cannot certify future liquidity at a
    distant decision price. Persist its observed probe and that exact limitation.
    """
    from dataclasses import replace
    from .economic_sources import depth_snapshot
    from .candidate_review import remaining_room
    from .contracts import ContractError
    from .screening import safe_error
    from .transport import ProviderError
    faults=[]

    def book_pulse(phase):
        try:
            pulse=api.pulse(inventory,partial=True,kinds=('book',))
        except (ProviderError,OSError) as error:
            faults.append({'phase':phase,'source':'OFFICIAL_BINANCE_BOOK',
                'code':'CURRENT_BOOK_REFRESH_FAILED','exception_type':type(error).__name__})
            return []
        if not isinstance(pulse,(list,tuple)) or any(not isinstance(p,dict) for p in pulse):
            raise TypeError('CURRENT_BOOK_PULSE_CONTRACT')
        packs=[p for p in pulse if p.get('kind')=='book']
        if len(packs)!=1 or not isinstance(packs[0].get('observations'),list):
            raise ContractError('CURRENT_BOOK_PULSE_CONTRACT')
        selected={c.native_symbol for c in cards}
        books=[]
        for pack in packs:
            observations=pack['observations']
            books.extend(observations)
            if pack.get('status')=='SOURCE_FAILURE':
                faults.append({'phase':phase,'source':'OFFICIAL_BINANCE_BOOK',
                    'code':'CURRENT_BOOK_SOURCE_FAILURE'})
            unavailable=(set(pack.get('missing_symbols',()))|set(pack.get('failed_symbols',{})))&selected
            if unavailable:
                faults.append({'phase':phase,'source':'OFFICIAL_BINANCE_BOOK',
                    'code':'CURRENT_BOOK_SYMBOL_UNAVAILABLE','symbols':sorted(unavailable)})
        return books

    books={o['native_symbol']:o for o in book_pulse('current_candidate_book')}
    members={i.native_symbol:i for i in inventory.instruments};depths={}
    ranking={}
    for c in cards:
        if c.native_symbol not in books:continue
        primary=next(h for h in c.hypotheses if h.family==c.primary_family)
        if primary.contradicting_ids or not primary.supporting_ids:continue
        b=books[c.native_symbol];mid=(b['values']['bid']+b['values']['ask'])/2
        d=max(c.reference.lo-mid,mid-c.reference.hi,D(0))/c.reference.atr
        ranking[c.native_symbol]=min(ranking.get(c.native_symbol,D('Infinity')),d)
    depth_started=time.monotonic()
    preferred=set(preferred_symbols)
    for n in sorted(ranking,key=lambda n:(n not in preferred,ranking[n],n))[:max_depth]:
        at=utc(clock())
        reusable=[d for d in existing_depths if d.get('native_symbol')==n
                  and 0 <= (at-utc(d['time'])).total_seconds() <= 30
                  and utc(d['time']) <= utc(d['received']) <= at]
        if reusable:
            depths[n]=max(reusable,key=lambda d:utc(d['received']))
            continue
        if time.monotonic()-depth_started>=30:
            faults.append({'phase':'current_candidate_depth','symbol':n,'code':'CURRENT_DEPTH_DEFERRED_SOURCE_BUDGET'})
            continue
        try:depths[n]=depth_snapshot(api,members[n])
        except (ContractError,OSError,ValueError,KeyError,TypeError) as e:
            faults.append({'phase':'current_candidate_depth','symbol':n,'code':safe_error(e)})
    # Independent depth requests can take longer than quote freshness. Reprice
    # AFTER them; never let optional book latency erase every valid structure.
    checked_at=clock()
    if books and any((utc(checked_at)-utc(b['source_time_utc'])).total_seconds()>15 for b in books.values()):
        fresh=book_pulse('current_candidate_book_reprice')
        books.update({o['native_symbol']:o for o in fresh})
    # Books can age during depth retrieval. The consumer rechecks every point's
    # own timestamp against the actual completion time; no freshness stamping.
    at=clock();updated=[]
    for c in cards:
        ids=[i for i in c.evidence_ids if facts[i].measurement not in {
            'RESEARCH_PRICE','SPREAD_BPS','DEPTH_USDT_WITHIN_ROOM','SLIPPAGE_BOUND_BPS','DISPLAYED_BOOK_PROBE'}]
        def add(measurement,value,units,end,received,provider,sha):
            fid=fact_id(c.native_symbol,c.mode,measurement,value,units,'CURRENT',end,received,provider,sha)
            if fid not in facts:
                facts[fid]=Fact(fid,members[c.native_symbol],measurement,value,units,'CURRENT',end,end,
                    received,received,provider,sha,'EXACT_REPORTED',True,'QUALIFIED',c.mode,30,
                    cluster='EXECUTION_FRICTION')
            ids.append(fid)
        b=books.get(c.native_symbol)
        if b:
            add('RESEARCH_PRICE',(b['values']['bid']+b['values']['ask'])/2,'USDT_PER_BASE',
                b['source_time_utc'],b['received_at_utc'],'OFFICIAL_BINANCE_TOP_OF_BOOK',b['source_response_sha256'])
            add('SPREAD_BPS',b['values']['spread_bps'],'BPS',b['source_time_utc'],b['received_at_utc'],
                'OFFICIAL_BINANCE_TOP_OF_BOOK',b['source_response_sha256'])
        d=depths.get(c.native_symbol)
        if d and not 0<=(utc(at)-utc(d['time'])).total_seconds()<=30:
            faults.append({'phase':'current_candidate_depth','symbol':c.native_symbol,
                'code':'CURRENT_DEPTH_EXPIRED_DURING_COLLECTION'})
            d=None
        if d:
            own_references=[r for r in references if r.native_symbol==c.native_symbol]
            room=remaining_room(replace(c,evidence_ids=tuple(ids)),facts,own_references,as_of=at)
            obstacle=next((r for r in own_references if r.id==room.get('first_obstacle_id')),None)
            side=next(h.direction for h in c.hypotheses if h.family==c.primary_family)
            cost=book_cost(d,members[c.native_symbol],notional=assumptions['probe_notional_usdt'],
                obstacle=(obstacle.lo if side=='BULLISH' else obstacle.hi) if obstacle else None,
                direction=1 if side=='BULLISH' else -1)
            add('DISPLAYED_BOOK_PROBE',cost,'SNAPSHOT_PROBE',d['time'],d['received'],
                'OFFICIAL_BINANCE_DISPLAYED_DEPTH',d['source_hash'])
            if cost['status']=='OBSERVED':
                if cost['depth_usdt_within_room'] is not None:
                    add('DEPTH_USDT_WITHIN_ROOM',cost['depth_usdt_within_room'],'USDT',d['time'],d['received'],
                        'OFFICIAL_BINANCE_DISPLAYED_DEPTH',d['source_hash'])
                add('SLIPPAGE_BOUND_BPS',cost['slippage_excluding_spread_bps']+
                    D(assumptions['additional_slippage_assumption_bps']),'BPS',d['time'],d['received'],
                    'DECLARED_RESEARCH_SCENARIO:'+assumptions['fee_source'],d['source_hash'])
        updated.append(replace(c,evidence_ids=tuple(ids)))
    return updated,list(depths.values()),faults,at
