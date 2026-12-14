"""Causal selected-symbol reconstruction; no broad local detector engine.

Trial predicates implement blueprint §§7–9 formation facts. No readiness,
profitability, hidden liquidity, institution or order-execution claims.
"""
from dataclasses import dataclass, asdict, fields, replace
from decimal import Decimal as D
import json
import sqlite3
from pathlib import Path
from functools import cached_property
from .contracts import ContractError, digest, encode, symbol, utc
from .numerics import (validate_bars, confirmed_swings, swing_ladder, wilder_atr,
                       displacement, efficiency, compression, distance, input_availability)

VERSION="causal-trial-3.0.0"
REFERENCE_KINDS={"SWING_HIGH","SWING_LOW","RANGE_TOP","RANGE_BOTTOM","DAILY_HIGH","DAILY_LOW",
                 "WEEKLY_HIGH","WEEKLY_LOW","FVG_CANDIDATE","IFVG_CANDIDATE","CRT_CANDLE",
                 "SUPPLY_DEMAND_CANDIDATE","ORDER_BLOCK_CANDIDATE","BREAKER_CANDIDATE",
                 "SESSION_VWAP_ANCHOR","EVENT_VWAP_ANCHOR","SHOCK_BOUNDARY",
                 "EQH_POOL_INFERRED","EQL_POOL_INFERRED","TRUE_VA_EDGE","TRUE_POC",
                 "TRUE_HVN_LVN","PROFILE_PROXY_LEVEL"}


def stable_id(*parts):
    return digest(encode(parts).encode())


@dataclass(frozen=True)
class Reference:
    native_symbol: str
    timeframe: str
    kind: str
    lo: D
    hi: D
    atr: D
    tick: D
    direction: int
    created_at: str
    known_at: str
    available_at: str
    valid_until: str
    source_ids: tuple[str,...]
    origin: str
    fidelity: str="OBSERVABLE_PRICE_GEOMETRY"
    dependency_ids: tuple[str,...]=()
    availability_basis: str | None=None

    def __post_init__(self):
        from .contracts import number
        from .observations import WIDTHS
        symbol(self.native_symbol)
        if (self.timeframe not in WIDTHS or self.kind not in REFERENCE_KINDS or self.direction not in {-1,1}
                or self.lo>self.hi or not self.source_ids or not self.origin):
            raise ContractError("REFERENCE_IDENTITY_OR_BOUNDS")
        for x in (self.lo,self.hi,self.atr,self.tick):number(x,positive=True)
        if not utc(self.created_at)<=utc(self.known_at)<=utc(self.available_at)<=utc(self.valid_until):
            raise ContractError("REFERENCE_CAUSAL_TIME")

    @cached_property
    def id(self):
        # Reuse original frozen identity across scale and availability revisions.
        excluded={'available_at','atr','tick','dependency_ids','availability_basis'}
        identity={field.name:getattr(self,field.name) for field in fields(self) if field.name not in excluded}
        return stable_id(VERSION,identity)

    @cached_property
    def buffer(self):
        return max(2*self.tick,D("0.15")*self.atr)


def reference_summary(ref):
    fields={k:v for k,v in ref.items() if k!='dependency_ids'}
    if 'dependency_ids' in ref:fields['calculation_dependency_count']=len(ref['dependency_ids'])
    return fields


@dataclass(frozen=True)
class StructuralEvent:
    reference_id: str
    kind: str
    occurred_from: str
    occurred_to: str
    known_at: str
    available_at: str
    source_ids: tuple[str,...]
    direction: int
    evidence: str
    formula_version: str=VERSION

    def __post_init__(self):
        if not (utc(self.occurred_from)<utc(self.occurred_to)<=utc(self.known_at)<=utc(self.available_at)):
            raise ContractError("EVENT_CAUSAL_TIME")
        if not self.reference_id or not self.source_ids:raise ContractError("EVENT_SOURCE_REQUIRED")

    @cached_property
    def id(self):
        identity=asdict(self)
        identity.pop('available_at')
        return stable_id(identity)


def event(ref,bar,kind,*,evidence="CLOSED_BAR_GEOMETRY; INTRABAR_PATH_UNKNOWN"):
    from .observations import iso_seconds
    return StructuralEvent(ref.id,kind,iso_seconds(bar.open_ms//1000),bar.end,bar.end,
        max((ref.available_at,bar.available_at or bar.received_at),key=utc),
        (bar.id,*ref.source_ids),ref.direction,evidence)


def visible_bars(bars,as_of):
    validate_bars(bars)
    evaluation = utc(as_of)
    # Validation guarantees close and any publication time precede receipt.
    selected = [b for b in bars if utc(b.received_at) <= evaluation]
    if selected:validate_bars(selected)  # Delayed publication cannot hide a middle gap.
    return selected


def is_opposing_initiative(ref, previous, bar):
    """Qualify a later displacement directed away from the swept boundary."""
    if ref.direction*(bar.close-bar.open)>=0 or ref.direction*(bar.close-previous.close)>=0:
        return False
    result=displacement(previous,bar,ref.atr,ref.tick)
    return result['tr_atr_previous']>=D('1.2') and result['body_fraction']>=D('.5')


def boundary_events(ref,bars,*,as_of):
    """Mirror upper/lower reference state machines. References never roll.

    Two independent touch episodes establish trial pressure. F2 requires this
    pressure, a close outside and two *later* outside bars. F5 requires a true
    reclaim, a later opposing attempt, a later rebreak, then two later holds.
    """
    bars=visible_bars(bars,as_of)
    if utc(ref.available_at)>utc(as_of):return {"reference_id":ref.id,"events":[],"hypotheses":[],"status":"NOT_AVAILABLE"}
    if any(b.native_symbol!=ref.native_symbol or b.timeframe!=ref.timeframe for b in bars):
        raise ContractError("REFERENCE_BAR_IDENTITY")
    events=[];active=True;armed=True;touches=0;pressure=False;excursion=None
    reclaim=None;opposing=None;initiative=None;break_bar=None;branch=None;holds=0;last=None
    support={"F2":[],"F4":[],"F5":[],"F6":[],"NULL":[]}
    contradiction={k:[] for k in support}
    available=ref.available_at
    def emit(b,kind):
        e=replace(event(ref,b,kind),available_at=available)
        events.append(e);return e.id
    for b in bars:
        # No event may use a reference that was confirmed during this candle.
        if utc(ref.known_at).timestamp()*1000>b.open_ms:continue
        # Retrospective state depends on intervening bars even when they
        # produced no event marker of their own.
        available=max((available,input_availability((b,))),key=utc)
        if utc(b.end)>utc(ref.valid_until):
            emit(b,"EXPIRED");active=False;break
        upper=ref.direction==1
        outside=b.close>ref.hi+ref.buffer if upper else b.close<ref.lo-ref.buffer
        inside=b.close<ref.lo-ref.buffer if upper else b.close>ref.hi+ref.buffer
        pierced=b.high>ref.hi+ref.buffer if upper else b.low<ref.lo-ref.buffer
        touched=b.high>=ref.lo-ref.buffer and b.low<=ref.hi+ref.buffer
        if touched and armed:
            touches+=1;armed=False;emit(b,"TOUCH_EPISODE")
            if touches>=2 and not pressure and not pierced:
                support["F2"].append(emit(b,"PRESSURE"));pressure=True
        elif not touched and max(ref.lo-b.high,b.low-ref.hi,D(0))>=D("0.5")*ref.atr:
            armed=True
        if pierced and excursion is None:
            excursion=b;emit(b,"WICK_EXCURSION")
        if excursion is not None and inside and reclaim is None:
            reclaim=b;holds=0;break_bar=None;branch=None
            rid=emit(b,"RECLAIM");support["F4"].append(rid);support["F6"].append(rid)
            contradiction["F2"].append(rid)
        elif reclaim is not None and b.open_ms>reclaim.open_ms and inside:
            progress=ref.direction*(reclaim.close-b.close)
            if progress>=D("0.25")*ref.atr:
                if opposing is None:
                    opposing=b;support["F5"].append(emit(b,"OPPOSING_ATTEMPT"))
                if initiative is None and not contradiction["F4"] and last and is_opposing_initiative(ref,last,b):
                    initiative=emit(b,"OPPOSING_INITIATIVE")
                    support["F4"].append(initiative)
        if outside and break_bar is None:
            if reclaim is None:
                break_bar=b;branch="F2";holds=0
                support["F2"].append(emit(b,"CLOSE_OUTSIDE"))
            elif opposing is not None and b.open_ms>opposing.open_ms:
                break_bar=b;branch="F5";holds=0
                fid=emit(b,"FAILED_RECLAIM");contradiction["F4"].append(fid)
                support["F5"].append(emit(b,"REBREAK_SAME_REFERENCE"))
        elif break_bar is not None and b.open_ms>break_bar.open_ms:
            if outside:
                holds+=1
                if holds==2:
                    eid=emit(b,"OUTSIDE_HOLD");support[branch].append(eid)
                    contradiction["F4"].append(eid);contradiction["F6"].append(eid)
            else:
                if holds>=2:
                    eid=emit(b,"ACCEPTANCE_FAILED");contradiction[branch].append(eid)
                holds=0;break_bar=None;branch=None
        last=b
    kinds={e.id:e.kind for e in events}
    hypotheses=[]
    for family in support:
        ids=support[family]
        supported=(family=="F2" and pressure and any(kinds[i]=="OUTSIDE_HOLD" for i in ids)
                   or family=="F4" and any(kinds[i]=="OPPOSING_INITIATIVE" for i in ids)
                   or family=="F5" and any(kinds[i]=="OUTSIDE_HOLD" for i in ids))
        verdict="CONTRADICTED" if contradiction[family] else "SUPPORTED" if supported else "UNKNOWN"
        hypotheses.append({"id":stable_id(ref.id,family),"family":family,"reference_id":ref.id,
            "current_formation_verdict":verdict,"supporting_ids":ids,"contradicting_ids":contradiction[family],
            "rivals":[stable_id(ref.id,f) for f in support if f!=family],
            "stage":"INVALIDATED" if not active else "DEVELOPING" if ids else "UNKNOWN",
            "unknowns":["ROOM_AND_ECONOMICS_NOT_EVALUATED","FUTURE_OUTCOME_UNKNOWN"]+
                       (["PRICE_ONLY_BALANCE_NOT_ESTABLISHED"] if family=="F6" else []),
            "next_discriminator":"Later closed response to the same valid frozen reference",
            "evidence_cluster":"PRICE_PATH","production_enabled":False})
    return {"reference_id":ref.id,"status":"ACTIVE" if active else "EXPIRED",
            "events":[{**asdict(e),"id":e.id} for e in events],"hypotheses":hypotheses,
            "as_of":as_of,"reconstruction":"RETROSPECTIVE_SELECTED_SAMPLE; NOT_PROSPECTIVE_NOMINATION"}


def swing_references(bars,tick,*,as_of,ttl_seconds=7*86400, recent_from=None, swings=None, atr=None):
    from datetime import timedelta
    from .observations import iso_seconds
    bars=visible_bars(bars,as_of)
    if len(bars)<15:return []
    atr=wilder_atr(bars) if atr is None else atr
    swings=confirmed_swings(bars) if swings is None else swings
    if recent_from is not None:
        prior={}
        recent=[]
        for swing in swings:
            if bars[swing['known_index']].end_ms<=recent_from:
                prior[swing['kind']]=swing
            else:
                recent.append(swing)
        swings=sorted((*prior.values(),*recent),key=lambda s:s['known_index'])
    refs=[]
    for s in swings:
        k=s["known_index"]
        if atr[k] is None or atr[k]<=0:continue
        b=bars[k];p=bars[s["index"]]
        # Wilder ATR at k uses the seed and every TR since the start.
        dependencies=bars[:k+1]
        available=input_availability(dependencies)
        expires=(utc(b.end)+timedelta(seconds=ttl_seconds)).isoformat()
        if utc(available)>utc(expires):continue
        refs.append(Reference(b.native_symbol,b.timeframe,s["kind"],s["price"],s["price"],atr[k],tick,
            1 if s["kind"]=="SWING_HIGH" else -1,iso_seconds(p.open_ms//1000),b.end,
            available,expires,(s["pivot_bar_id"],b.id),s["id"],
            dependency_ids=tuple(x.id for x in dependencies),
            availability_basis="ACTUAL" if all(x.available_at for x in dependencies) else "CONSERVATIVE_KNOWN_BY"))
    return refs


def equal_level_references(bars,tick,*,as_of):
    """Selected EQH/EQL trial: two confirmed pivots plus an actual retreat.

    Freeze the first pivot's known ATR; cluster birth is the second pivot's
    confirmation. These are inferred price-sensitive levels, never stop prints.
    """
    from datetime import timedelta
    from .observations import iso_seconds
    bars=visible_bars(bars,as_of)
    if len(bars)<15:return []
    atr=wilder_atr(bars);swings=confirmed_swings(bars);result=[]
    for j,second in enumerate(swings):
        prior=[s for s in swings[:j] if s['kind']==second['kind']]
        for first in reversed(prior):
            scale=atr[first['known_index']]
            if scale is None or scale<=0:continue
            if abs(first['price']-second['price'])>max(2*tick,D('.15')*scale):continue
            between=bars[first['index']+1:second['index']]
            if not between:continue
            high=second['kind']=='SWING_HIGH'
            retreat=(min(first['price'],second['price'])-min(b.low for b in between) if high
                else max(b.high for b in between)-max(first['price'],second['price']))
            if retreat<D('.5')*scale:continue
            confirmation=bars[second['known_index']];until=(utc(confirmation.end)+timedelta(days=7)).isoformat()
            # Earlier ATR seed, both pivot windows and the intervening
            # retreat are all necessary to the cluster.
            dependencies=bars[:second['known_index']+1]
            available=input_availability(dependencies)
            if utc(available)>utc(until):continue
            result.append(Reference(confirmation.native_symbol,confirmation.timeframe,second['kind'],
                min(first['price'],second['price']),max(first['price'],second['price']),scale,tick,
                1 if high else -1,iso_seconds(bars[first['index']].open_ms//1000),confirmation.end,
                available,until,(first['pivot_bar_id'],bars[first['known_index']].id,second['pivot_bar_id'],confirmation.id),
                'EQH_EQL:'+stable_id(first['id'],second['id']),fidelity='INFERRED_LIQUIDITY_PRICE_GEOMETRY',
                dependency_ids=tuple(b.id for b in dependencies),
                availability_basis="ACTUAL" if all(b.available_at for b in dependencies) else "CONSERVATIVE_KNOWN_BY"))
            break
    return result


def swing_significance(bars,index,kind,atr):
    """Comparable two-sided pivot prominence on its own frozen scale."""
    if index<2 or index+2>=len(bars) or not atr:return None
    left,right=bars[index-2:index],bars[index+1:index+3]
    pivot=bars[index]
    if kind=='SWING_HIGH':
        leg=pivot.high-max(min(b.low for b in left),min(b.low for b in right))
    elif kind=='SWING_LOW':
        leg=min(max(b.high for b in left),max(b.high for b in right))-pivot.low
    else:return None
    return leg/atr


def outside_close(ref, bar):
    level = ref.hi if ref.direction == 1 else ref.lo
    return ref.direction * (bar.close - level) > ref.buffer


ROOM_ZONES = frozenset({'FVG_CANDIDATE', 'IFVG_CANDIDATE', 'ORDER_BLOCK_CANDIDATE',
                         'SUPPLY_DEMAND_CANDIDATE', 'BREAKER_CANDIDATE'})


def obstacle_state(ref, bars, direction, *, as_of):
    if utc(ref.valid_until) < utc(as_of):
        return 'EXPIRED'
    if utc(ref.available_at) > utc(as_of):
        return 'UNAVAILABLE'
    if ref.kind in ROOM_ZONES:
        # Zone direction describes the defending side. A visit alone consumes nothing.
        lifecycle = zone_lifecycle(ref, bars, as_of=as_of)
        if lifecycle['accepted_breach']:
            return 'INVALIDATED'
        return 'CONSUMED' if lifecycle['cumulative_range_overlap'] == 1 else 'ACTIVE'
    if ref.kind in {'TRUE_POC', 'TRUE_HVN_LVN', 'TRUE_VA_EDGE'}:
        return 'ACTIVE'
    far_edge = ref.hi if direction == 1 else ref.lo
    known = int(utc(ref.known_at).timestamp() * 1000)
    if any(bar.open_ms >= known and direction * (bar.close - far_edge) > ref.buffer
           for bar in bars if utc(bar.end) <= utc(as_of) and utc(bar.received_at) <= utc(as_of)):
        return 'CONSUMED'
    return 'ACTIVE'


def swing_breaks(bars,tick,*,as_of,swings=None,atr=None):
    bars=visible_bars(bars,as_of)
    scale=(wilder_atr(bars) if len(bars)>=15 else ()) if atr is None else atr
    swings=(confirmed_swings(bars) if bars else []) if swings is None else swings
    refs=swing_references(bars,tick,as_of=as_of,swings=swings,atr=scale)
    events=[];broken={}
    by_pivot={r.origin:r for r in refs}
    comparable=[];ladder='UNKNOWN'
    if scale:
        for swing in swings:
            k=max(14,swing['known_index'])
            prominence=swing_significance(bars,swing['index'],swing['kind'],scale[k])
            if prominence is not None and prominence>=1:
                comparable.append((swing,input_availability(bars[:k+1])))
    for b in bars:
        preknown=[s for s,available in comparable if utc(available).timestamp()*1000<=b.open_ms]
        ladder=swing_ladder(preknown)
        # Freeze the most recent comparable upper and lower structural swings.
        active={s['kind']:by_pivot[s['id']] for s in preknown if s['id'] in by_pivot
            and utc(by_pivot[s['id']].valid_until)>=utc(b.end)}
        for r in active.values():
            if r.id in broken:continue
            if outside_close(r, b):
                opposing=(ladder=='HH_HL' and r.direction==-1 or ladder=='LH_LL' and r.direction==1)
                kind='CHOCH_CANDIDATE' if opposing else 'BOS' if ladder in {'HH_HL','LH_LL'} else 'SWING_BREAK_UNCLASSIFIED'
                e=event(r,b,kind,evidence='PREKNOWN_COMPARABLE_SWING; CLOSE_BREAK_BEFORE_ACCEPTANCE')
                events.append(e);broken[r.id]=e
    lifecycles={r.id:boundary_events(r,bars,as_of=as_of)['events']
        for r in refs if r.id in broken}
    return {'references':refs,'events':events,'lifecycles':lifecycles,'comparable_ladder':ladder,
        'comparable_pivot_ids':[s['id'] for s,_ in comparable]}


def zone_lifecycle(ref,bars,*,as_of):
    """Walk one frozen zone. Separate active geometry from retrospective visits."""
    if any(b.native_symbol!=ref.native_symbol or b.timeframe!=ref.timeframe for b in bars):
        raise ContractError('REFERENCE_BAR_IDENTITY')
    if utc(ref.available_at)>utc(as_of):
        return {'status':'SOURCE_UNKNOWN','events':[],'reference_id':ref.id,'active':False}
    events=[];count=0;breach=None;flipped=False;fraction=D(0);visits=0;armed=True
    state='ACTIVE';touch_bar=None;response=False;inputs_available=ref.available_at
    covered=[];cumulative=D(0)
    gap=ref.kind=='FVG_CANDIDATE'
    def emit(bar,kind):
        events.append(replace(event(ref,bar,kind),available_at=inputs_available))
    for b in bars:
        if b.open_ms<utc(ref.known_at).timestamp()*1000:continue
        if utc(b.end)>utc(as_of) or utc(b.received_at)>utc(as_of):break
        inputs_available=max((inputs_available,input_availability((b,))),key=utc)
        if utc(b.end)>utc(ref.valid_until):
            emit(b,'EXPIRED');state='EXPIRED';break
        touched=b.high>=ref.lo and b.low<=ref.hi
        through=b.close<ref.lo-ref.buffer if ref.direction==1 else b.close>ref.hi+ref.buffer
        if breach is None and touched:
            if armed:
                visits+=1;armed=False;touch_bar=b;response=False
                kind='ZONE_MITIGATED' if gap else 'FIRST_ZONE_REVISIT' if visits==1 else 'SUBSEQUENT_ZONE_REVISIT'
                emit(b,kind)
            span=ref.hi-ref.lo
            lo,hi=max(b.low,ref.lo),min(b.high,ref.hi)
            fraction=max(fraction,(hi-lo)/span if span else D(1))
            if cumulative<1:
                merged=[]
                for start,end in sorted([*covered,(lo,hi)]):
                    if merged and start<=merged[-1][1]:
                        merged[-1]=(merged[-1][0],max(end,merged[-1][1]))
                    else:
                        merged.append((start,end))
                covered=merged
                cumulative=sum((end-start for start,end in covered),D(0))/span if span else D(1)
                if cumulative==1:
                    state='CONSUMED';emit(b,'ZONE_GEOMETRY_CONSUMED')
        elif breach is None and not touched and max(ref.lo-b.high,b.low-ref.hi,D(0))>=D('.5')*ref.atr:
            armed=True
        if breach is None:
            if touch_bar and not response and b.open_ms>touch_bar.open_ms and (
                    b.close>ref.hi+ref.buffer if ref.direction==1 else b.close<ref.lo-ref.buffer):
                response=True;emit(b,'LATER_ZONE_RESPONSE')
            count=count+1 if through else 0
            if count==2:
                breach=b;emit(b,'ZONE_ACCEPTED_THROUGH');state='INVALIDATED'
        elif touched and through and not flipped:
            flipped=True;emit(b,'IFVG_OPPOSITE_SIDE_RETEST' if gap else 'BREAKER_OPPOSITE_SIDE_RETEST')
            state='IFVG_CANDIDATE' if gap else 'BREAKER_CANDIDATE'
        elif flipped and (b.close>ref.hi+ref.buffer if ref.direction==1 else b.close<ref.lo-ref.buffer):
            emit(b,'IFVG_INVALIDATED' if gap else 'BREAKER_INVALIDATED')
            state='IFVG_INVALIDATED' if gap else 'BREAKER_INVALIDATED';break
    if utc(as_of)>utc(ref.valid_until) and state in {'ACTIVE','CONSUMED','IFVG_CANDIDATE','BREAKER_CANDIDATE'}:
        state='EXPIRED'
    return {'reference_id':ref.id,'status':state,'active':state=='ACTIVE',
        'role_flip_active':state in {'IFVG_CANDIDATE','BREAKER_CANDIDATE'},
        'events':[{**asdict(e),'id':e.id,'scope':'POST_AVAILABILITY' if utc(e.occurred_from)>=utc(ref.available_at)
            else 'HISTORICAL_RECONSTRUCTION'} for e in events],
        'visits':visits,'mitigation_fraction_bar_overlap':fraction,'cumulative_range_overlap':cumulative,
        'accepted_breach':breach is not None,
        'breaker_candidate':flipped,'intrabar_execution':None}


def flipped_zone_reference(ref, lifecycle, bars):
    """Freeze a distinct reference only once the opposite retest is observed."""
    if not lifecycle['role_flip_active']:
        return None
    flip = next(e for e in lifecycle['events'] if e['kind'] in
                ('IFVG_OPPOSITE_SIDE_RETEST', 'BREAKER_OPPOSITE_SIDE_RETEST'))
    known = flip['known_at']
    history = tuple(bar.id for bar in bars if utc(bar.end) <= utc(known))
    return replace(ref, kind=lifecycle['status'], direction=-ref.direction, known_at=known,
        available_at=flip['available_at'], source_ids=tuple(dict.fromkeys((*ref.source_ids, flip['source_ids'][0]))),
        dependency_ids=history, origin=stable_id(ref.id, flip['id']))


def gap_lifecycle(bars,tick,*,as_of):
    from datetime import timedelta
    from .observations import iso_seconds
    bars=visible_bars(bars,as_of)
    scales=wilder_atr(bars) if len(bars)>=15 else ()
    gaps=[]
    for i in range(2,len(bars)):
        a,m,b=bars[i-2:i+1]
        direction=1 if b.low>a.high else -1 if b.high<a.low else 0
        if not direction:continue
        lo,hi=(a.high,b.low) if direction==1 else (b.high,a.low)
        atr=scales[i] if scales else None
        dependencies=bars[:i+1] if atr else bars[i-2:i+1]
        available=input_availability(dependencies)
        expires=(utc(b.end)+timedelta(days=7)).isoformat()
        if utc(available)>utc(expires):continue
        ref=Reference(b.native_symbol,b.timeframe,"FVG_CANDIDATE",lo,hi,atr or tick,tick,direction,
            iso_seconds(a.open_ms//1000),b.end,available,expires,(a.id,m.id,b.id),stable_id(a.id,b.id,"FVG"),
            dependency_ids=tuple(x.id for x in dependencies),
            availability_basis='ACTUAL' if all(x.available_at for x in dependencies) else 'CONSERVATIVE_KNOWN_BY')
        birth=event(ref,b,"ZONE_BIRTH")
        life=zone_lifecycle(ref,bars[i+1:],as_of=as_of)
        prior_atr=scales[i-2] if scales else None
        meaningful=False
        if atr and prior_atr:
            dp=displacement(a,m,prior_atr,tick)
            meaningful=hi-lo>max(2*tick,D("0.1")*atr) and dp["tr_atr_previous"]>=D("1.2") and dp["body_fraction"]>=D("0.5")
        gaps.append({**life,"reference":ref,
            "events":[{**asdict(birth),"id":birth.id},*life['events']],
            "mitigation_fraction_max_bar_overlap":life['mitigation_fraction_bar_overlap'],
            "meaningful_displacement_subclass":meaningful,"institutional_intent":None,"production_enabled":False})
    return gaps


def formation_candidates(bars,tick,*,as_of):
    """F1/F3/F6 partial formation facts; never full readiness detectors."""
    bars=visible_bars(bars,as_of)
    if not bars:return []
    swings=confirmed_swings(bars);ladder=swing_ladder(swings)
    result=[]
    if ladder in {"HH_HL","LH_LL"}:
        direction=1 if ladder=="HH_HL" else -1
        ends=[s for s in swings if s["kind"]==("SWING_HIGH" if direction==1 else "SWING_LOW")]
        if ends:
            end=ends[-1];starts=[s for s in swings if s["index"]<end["index"] and s["kind"]!=end["kind"]]
            if starts and bars[-1].open_ms>bars[end["known_index"]].open_ms:
                start=starts[-1];amplitude=direction*(end["price"]-start["price"])
                rho=direction*(end["price"]-bars[-1].close)/amplitude if amplitude>0 else None
                impulse=bars[start["index"]:end["index"]+1];pullback=bars[end["known_index"]+1:]
                from statistics import median
                controlled=bool(pullback and D("0.15")<=rho<=D("0.70")
                    and median(b.high-b.low for b in pullback)<=median(b.high-b.low for b in impulse)
                    and all(direction*(b.close-start["price"])>0 for b in pullback)) if rho is not None else False
                result.append({"family":"F1","status":"PARTIAL_FORMATION","ladder":ladder,
                    "retracement":rho,"controlled_range_predicate":controlled,"impulse_known_at":end["known_at"],
                    "impulse_available_at":max((start['available_at'],end['available_at']),key=utc),
                    "available_at":input_availability(bars),
                    "unknowns":["DEFENDED_ZONE_RESPONSE","FIRST_OPPOSING_OBSTACLE","ECONOMICS"],"production_enabled":False})
    try:
        before=compression(bars[:-1],tick=tick)
        atr=wilder_atr(bars)[-2]
        dp=displacement(bars[-2],bars[-1],atr,tick)
        result.append({"family":"F3","status":"PARTIAL_FORMATION","quiet_known_at":bars[-2].end,
            "quiet_percentile":before["past_percentile"],"displacement":dp,
            "quiet_then_expansion":before["past_percentile"]<=D("0.20") and dp["tr_atr_previous"]>=D("1.2"),
            "unknowns":["DECISION_REFERENCE","RETENTION","ROOM"],"production_enabled":False})
    except (ContractError,IndexError):
        result.append({"family":"F3","status":"INSUFFICIENT_HISTORY","production_enabled":False})
    result.append({"family":"F6","status":"PRICE_ONLY_PRIMITIVES","efficiency16":efficiency(bars) if len(bars)>16 else None,
        "unknowns":["PREDECLARED_BALANCE_BOUNDS","SEPARATED_EDGE_VISITS","ROTATION_RESPONSE"],
        "true_profile":False,"production_enabled":False})
    return result


def selected_family_facts(bars,tick,*,as_of,benchmark=None):
    """Source-backed, bounded F1/F3/F6/F7/F8/F9 watch evidence.

    Current historical reconstruction does not establish prospective discovery,
    first opposing room, profile/footprint or research admission economics.
    """
    from .numerics import anchored_value, lag_trained_beta, relative_return, overlap
    from statistics import median
    bars=visible_bars(bars,as_of)
    result=formation_candidates(bars,tick,as_of=as_of)
    if len(bars)<34:return result
    atr=wilder_atr(bars);last=bars[-1]
    # Actual quiet prefixes precede the displacement, with separate subsequent
    # retention observations. No current low-width flag used as a past state.
    expansions=[]
    for i in range(max(160,len(bars)-8),len(bars)):
        if atr[i-1] is None or atr[i-1]<=0:continue
        quiet=compression(bars[:i],tick=tick)
        dp=displacement(bars[i-1],bars[i],atr[i-1],tick)
        if quiet['past_percentile']<=D('.20') and dp['tr_atr_previous']>=D('1.2') and dp['body_fraction']>=D('.5'):
            direction=1 if bars[i].close>bars[i].open else -1
            retained=bool(bars[i+1:]) and all(direction*(b.close-bars[i].open)>0 for b in bars[i+1:])
            expansions.append({'quiet_known_at':bars[i-1].end,'displacement_known_at':bars[i].end,
                'retention_known_at':last.end if retained else None,'direction':direction,
                'quiet_available_at':input_availability(bars[max(0,i-159):i]),
                'displacement_available_at':input_availability(bars[:i+1]),
                'retention_available_at':input_availability(bars) if retained else None,
                'quiet_percentile':quiet['past_percentile'],'displacement':dp,
                'retained':retained,'source_ids':[b.id for b in bars[i-1:]]})
    result.append({'family':'F3','status':'TARGETED_CHRONOLOGICAL_WATCH','expansions':expansions,
        'unknowns':['SIGNIFICANT_DECISION_REFERENCE','ROOM','ECONOMICS'],'production_enabled':False})
    prior=bars[-48:-16];hi=max(b.high for b in prior);lo=min(b.low for b in prior)
    scale=atr[-17];buffer=max(2*tick,D('.15')*scale)
    def episodes(edge):
        count=0;armed=True
        for b in prior:
            touch=b.high>=edge-buffer and b.low<=edge+buffer
            if touch and armed:count+=1;armed=False
            elif not touch and max(edge-b.high,b.low-edge,D(0))>=D('.5')*scale:armed=True
        return count
    er=efficiency(prior);visits=(episodes(lo),episodes(hi));balance=len(prior)==32 and er is not None and er<=D('.35') and min(visits)>=2
    result.append({'family':'F6','status':'PRICE_ONLY_BALANCE_WATCH','bounds':[lo,hi],
        'reference_known_at':prior[-1].end,'efficiency':er,'separated_visits':visits,'balance_supported':balance,
        'current_inside':lo<=last.close<=hi,'history_bars':len(prior),'true_profile':False,'production_enabled':False,
        'unknowns':['QUALIFIED_ROTATION_RESPONSE','FIRST_OBSTACLE','ECONOMICS']})
    day=utc(last.end).replace(hour=0,minute=0,second=0,microsecond=0)
    # If last close is midnight, its bar belongs to the prior UTC session.
    if int(day.timestamp()*1000)==last.end_ms:
        from datetime import timedelta
        day-=timedelta(days=1)
    session=[b for b in bars if b.open_ms>=int(day.timestamp()*1000)]
    if session and session[0].open_ms==int(day.timestamp()*1000):
        value=anchored_value(session,anchor_ms=session[0].open_ms,anchor_known_at=day.isoformat())
        result.append({'family':'F7','status':'TARGETED_WHOLE_BAR_SESSION_VALUE','anchor':day.isoformat(),
            'value':value,'extension_atr':(last.close-value['vwap_whole_bars'])/atr[-1] if value['vwap_whole_bars'] is not None and atr[-1]>0 else None,
            'true_profile':False,'true_weighted_variance':False,'production_enabled':False,
            'unknowns':['FAILED_DIRECTIONAL_ACCEPTANCE','CONDITIONAL_REVERSION','ROOM','ECONOMICS']})
    if benchmark is not None and len(benchmark)>=34:
        result.append({'family':'F8','status':'TARGETED_LAG_TRAINED_RELATIVE','benchmark':'BTCUSDT',
            'relative_log_return16':relative_return(bars,benchmark),
            'lag_trained':lag_trained_beta(bars,benchmark),'sector':'UNKNOWN_NO_DATED_MAPPING',
            'production_enabled':False,'unknowns':['PERSISTENCE','LOCAL_STRUCTURAL_CONSEQUENCE','ROOM','ECONOMICS']})
    shocks=[]
    for i in range(max(15,len(bars)-8),len(bars)):
        if atr[i-1] is None or atr[i-1]<=0:continue
        dp=displacement(bars[i-1],bars[i],atr[i-1],tick)
        if dp['tr_atr_previous']<3:continue
        later=bars[i+1:];stable=len(later)>=2 and all(b.high<=bars[i].high and b.low>=bars[i].low for b in later)
        shocks.append({'kind':'POST_SHOCK','known_at':bars[i].end,'source_id':bars[i].id,
            'tr_atr_previous':dp['tr_atr_previous'],'stabilization_supported':stable,
            'later_closed_bars':len(later),'confirmed_liquidation':False})
    result.append({'family':'F9','status':'TARGETED_POST_SHOCK_WATCH','shocks':shocks,'production_enabled':False,
        'unknowns':['COVERED_LIQUIDATIONS','CURRENT_DEPTH','ROOM','ECONOMICS']})
    return result


class ResearchLedger:
    """Append-only metadata/events; immutable snapshots and explicit lifecycle.

    No bar table. Identical writes are idempotent, conflicting IDs fail. SQLite
    transaction rolls back the entire batch on any causal/identity violation.
    """
    def __init__(self,path=":memory:"):
        self.path=str(path)
        if str(path)!=":memory:":
            from .settings import ROOT
            p=Path(path).absolute()
            if (not p.is_relative_to(ROOT/"work") or ".." in p.parts
                    or any(x.is_symlink() for x in [p,*p.parents])):
                raise ContractError("LEDGER_MUST_BE_UNDER_WORK")
            p.parent.mkdir(parents=True,exist_ok=True)
        self.db=sqlite3.connect(str(path),timeout=5)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS reference(id TEXT PRIMARY KEY, symbol TEXT NOT NULL, known_at TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS event(id TEXT PRIMARY KEY, reference_id TEXT NOT NULL REFERENCES reference(id), known_at TEXT NOT NULL, body TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS event_reference_time ON event(reference_id,known_at);
            CREATE TABLE IF NOT EXISTS hypothesis(id TEXT PRIMARY KEY, reference_id TEXT NOT NULL REFERENCES reference(id), cutoff TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS lifecycle(id TEXT PRIMARY KEY, reference_id TEXT NOT NULL REFERENCES reference(id), at TEXT NOT NULL, state TEXT NOT NULL);
        ''')
        self.db.commit()

    def close(self):self.db.close()

    def writer_guard(self):
        """Coordinate ledger writers without holding a SQLite write transaction."""
        from contextlib import contextmanager
        @contextmanager
        def guard():
            if str(self.path)==':memory:':
                yield
                return
            import os
            try:import fcntl
            except ImportError:raise ContractError('RESEARCH_WRITER_LOCK_UNSUPPORTED') from None
            lock_path=Path(str(self.path)+'.writer.lock')
            flags=os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0)
            fd=os.open(lock_path,flags,0o600)
            try:
                try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:raise ContractError('RESEARCH_WRITER_BUSY') from None
                try:yield
                finally:fcntl.flock(fd,fcntl.LOCK_UN)
            finally:os.close(fd)
        return guard()

    def transaction(self):
        """Savepoints compose with an outer atomic run transaction."""
        from contextlib import contextmanager
        @contextmanager
        def savepoint():
            self.db.execute('SAVEPOINT research_metadata')
            try:
                yield
                self.db.execute('RELEASE SAVEPOINT research_metadata')
            except BaseException:
                self.db.execute('ROLLBACK TO SAVEPOINT research_metadata')
                self.db.execute('RELEASE SAVEPOINT research_metadata')
                raise
        return savepoint()

    def freeze_reference(self,ref):
        """Reuse the first recorded scale/availability for the same origin."""
        row=self.db.execute('SELECT body FROM reference WHERE id=?',(ref.id,)).fetchone()
        if not row:return ref
        raw=json.loads(row[0])
        for key in ('lo','hi','atr','tick'):raw[key]=D(raw[key])
        raw['source_ids']=tuple(raw['source_ids'])
        frozen=Reference(**raw)
        if frozen.id!=ref.id:raise ContractError('IMMUTABLE_LEDGER_CONFLICT')
        frozen=replace(frozen,dependency_ids=tuple(frozen.dependency_ids))
        if ref.dependency_ids and not frozen.dependency_ids:
            later=max((frozen.available_at,ref.available_at),key=utc)
            compatible=(frozen.atr,frozen.tick)==(ref.atr,ref.tick)
            return replace(frozen,available_at=later,dependency_ids=ref.dependency_ids if compatible else (),
                availability_basis=('RECONSTRUCTED_EQUIVALENT_SCALE' if compatible else 'ARCHIVED_SCALE_UNVERIFIED'))
        return frozen

    def _immutable(self,table,key,columns,values,body):
        row=self.db.execute(f"SELECT body FROM {table} WHERE id=?",(key,)).fetchone()
        if row:
            if row[0]!=body:
                old,new=json.loads(row[0]),json.loads(body)
                if table in {'reference','event'}:
                    earlier,later=old.pop('available_at'),new.pop('available_at')
                    if table=='reference':
                        old_deps=old.pop('dependency_ids',[])
                        new_deps=new.pop('dependency_ids',[])
                        old.pop('availability_basis',None)
                        new.pop('availability_basis',None)
                        if old_deps and old_deps!=new_deps:
                            raise ContractError("IMMUTABLE_LEDGER_CONFLICT")
                    if old==new and utc(later)>=utc(earlier):
                        return  # Preserve first recorded availability, never rewrite it.
                raise ContractError("IMMUTABLE_LEDGER_CONFLICT")
            return
        self.db.execute(f"INSERT INTO {table} (id,{columns},body) VALUES ({','.join('?' for _ in range(len(values)+2))})",
                        (key,*values,body))

    def record(self,ref,events,*,hypotheses=(),cutoff,snapshot_cutoff=None,allow_historical_insert=False):
        utc(cutoff)
        if utc(ref.available_at)>utc(cutoff):raise ContractError("REFERENCE_NOT_AVAILABLE")
        with self.transaction():
            self._immutable("reference",ref.id,"symbol,known_at",(ref.native_symbol,ref.known_at),encode(asdict(ref)))
            last=self.db.execute("SELECT max(known_at) FROM event WHERE reference_id=?",(ref.id,)).fetchone()[0]
            prior=utc(last) if last else utc(ref.known_at)
            for raw in events:
                e=raw if isinstance(raw,StructuralEvent) else StructuralEvent(**{k:v for k,v in raw.items() if k!="id"})
                existing=self.db.execute("SELECT 1 FROM event WHERE id=?",(e.id,)).fetchone()
                historical=(allow_historical_insert and utc(e.available_at)>prior)
                if (e.reference_id!=ref.id or utc(e.known_at)<utc(ref.known_at)
                        or utc(e.available_at)>utc(cutoff) or (not existing and utc(e.known_at)<prior and not historical)):
                    raise ContractError("LEDGER_NONCHRONOLOGICAL_EVENT")
                self._immutable("event",e.id,"reference_id,known_at",(ref.id,e.known_at),encode(asdict(e)))
                prior=max(prior,utc(e.known_at))
            for h in hypotheses:
                if h.get("reference_id")!=ref.id:raise ContractError("HYPOTHESIS_REFERENCE")
                claimed=set(h.get("supporting_ids",[])+h.get("contradicting_ids",[]))
                known={x[0] for x in self.db.execute("SELECT id FROM event WHERE reference_id=?",(ref.id,))}
                if not claimed<=known:raise ContractError("HYPOTHESIS_UNKNOWN_EVIDENCE")
                effective=snapshot_cutoff or cutoff
                utc(effective)
                key=stable_id(h["id"],effective)
                self._immutable("hypothesis",key,"reference_id,cutoff",(ref.id,effective),encode(h))

    def transition(self,ref,*,state,at):
        if state not in {"CONSUMED","INVALIDATED","EXPIRED"}:raise ContractError("REFERENCE_LIFECYCLE_STATE")
        if utc(at)<utc(ref.available_at):raise ContractError("REFERENCE_CAUSAL_TIME")
        if state=='EXPIRED' and utc(at)<utc(ref.valid_until):raise ContractError("REFERENCE_CAUSAL_TIME")
        previous=self.db.execute("SELECT max(at) FROM lifecycle WHERE reference_id=?",(ref.id,)).fetchone()[0]
        if previous and utc(at)<utc(previous):raise ContractError("LIFECYCLE_TIME_REGRESSION")
        with self.transaction():self.db.execute("INSERT OR IGNORE INTO lifecycle VALUES(?,?,?,?)",(stable_id(ref.id,state,at),ref.id,at,state))

    def active_references(self,at):
        utc(at)
        rows=self.db.execute("SELECT id,body FROM reference ORDER BY id").fetchall()
        result=[]
        for key,body in rows:
            r=json.loads(body)
            if utc(r["available_at"])<=utc(at)<=utc(r["valid_until"]):
                terminal=self.db.execute("SELECT at FROM lifecycle WHERE reference_id=?",(key,)).fetchall()
                if not any(utc(x[0])<=utc(at) for x in terminal):result.append(r)
        return result

    def counts(self):
        return {t:self.db.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in ("reference","event","hypothesis","lifecycle")}
