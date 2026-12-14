"""31 named methodology implementations and strict source-dependent reducers.

Registry membership is distinct from algorithm execution and qualification.
Method results describe observable facts, never orders or future success.
"""
from dataclasses import dataclass, asdict
from datetime import datetime, time, timezone
from decimal import Decimal as D
from zoneinfo import ZoneInfo
from .contracts import ContractError, number, symbol, utc
from .numerics import (confirmed_swings, swing_ladder, wilder_atr, displacement,
    anchored_value, touch_episodes, efficiency, input_availability)
from .structures import (Reference, stable_id, event, swing_breaks, gap_lifecycle,
    equal_level_references, zone_lifecycle)
from .family_engine import (closed_prefix, boundary_family, balance_references,
    reference, evaluate_families)
from .measurements import (value_extension, flow_divergence, persistent_residual,
    sector_strength, oi_decomposition, funding_basis, catalyst)
from .specialists import (true_profile, profile_nodes, first_profile_revisit,
    footprint, aggression_attempts, liquidations, profile_analysis, SpecialistEnvelope,trade_delta)

VERSION='method-engine-d82.1'
TRANSITION_METHODS=frozenset({'M05','M16','M20','M29','M30'})
TRANSITION_VERSION='method-engine-d82.2'
COMPRESSION_TRANSITION_VERSION='method-engine-d82.3'
DEPENDENCIES={
    'M14':'PRIMARY_SOURCE_TIMING_DEFINITION_AND_CRYPTO_APPLICABILITY',
    'M15':'KEEPSY_PRIMARY_SOURCE_EXACT_OPERATIONAL_RULES',
    'M17':'COMPLETE_EXECUTED_TAPE_VENUE_WINDOW_BINS',
    'M18':'TRUE_PROFILE_AND_CONTIGUOUS_FIRST_REVISIT_HISTORY',
    'M22':'COMPLETE_AGGRESSOR_PRICE_BIN_EXECUTIONS',
    'M23':'COMPARABLE_EXECUTED_ATTEMPTS_AND_LATER_RESPONSE',
    'M24':'COMPARABLE_EXECUTED_ATTEMPTS_AND_LATER_RESPONSE',
    'M25':'CURRENT_ORDERED_NATIVE_DEPTH', 'M26':'SYNCHRONIZED_NATIVE_OI_MARK_AND_MULTIPLIER',
    'M27':'RATE_KIND_ACTUAL_INTERVAL_UNITS_AND_ALIGNED_MARK_INDEX',
    'M28':'OBSERVED_FORCED_EXECUTIONS_AND_SAMPLING',
    'M29':'MATCHED_BENCHMARK_AND_DATED_PERP_SECTOR_MEMBERSHIPS',
    'M31':'VERIFIED_ORIGINAL_PUBLISHER_AND_CONTRACT_MAPPING'}


def result(method, value=None, *, status=None, reason=None):
    if method not in {'M'+str(i).zfill(2) for i in range(1,32)}:
        raise ContractError('UNKNOWN_METHODOLOGY')
    pending=method in {'M14','M15'}
    return {'method_id':method,'status':status or ('COMPUTED' if value is not None else
        'DEFINITION_PENDING' if pending else 'SOURCE_CAPABILITY_REQUIRED'),
        'value':value,'reason':reason or (DEPENDENCIES.get(method) if value is None else None),
        'implemented_code':method!='M15','source_supported':False,
        'method_formation_verified':False,'whole_universe_coverage':False,
        'empirically_useful':False,'production_enabled':False,
        'version':(COMPRESSION_TRANSITION_VERSION if method == 'M30' else
                   TRANSITION_VERSION if method in TRANSITION_METHODS else VERSION)}


def order_blocks(bars,tick,*,as_of,breaks=None):
    """Full-candle base (1–4), displacement, later BOS; zone born at BOS."""
    breaks=breaks if breaks is not None else swing_breaks(bars,tick,as_of=as_of)
    out=[];atr=wilder_atr(bars) if len(bars)>=15 else []
    for e in breaks['events']:
        if e.kind!='BOS':continue
        i=next(j for j,b in enumerate(bars) if b.end==e.known_at);side=e.direction
        for j in range(i-1,max(14,i-5),-1):
            if not atr[j-1]:continue
            dp=displacement(bars[j-1],bars[j],atr[j-1],tick)
            if not (dp['tr_atr_previous']>=D('1.2') and dp['body_fraction']>=D('.5')
                    and side*(bars[j].close-bars[j].open)>0):continue
            opposite=[k for k in range(max(0,j-4),j) if side*(bars[k].close-bars[k].open)<0]
            if not opposite:continue
            k=opposite[-1];base=bars[k:j]
            if max(b.high for b in base)-min(b.low for b in base)>D('1.5')*atr[j-1]:continue
            b=bars[k]
            from datetime import timedelta
            dependencies=bars[:i+1]
            if utc(input_availability(dependencies))>utc(bars[i].end)+timedelta(days=7):continue
            ref=reference(bars,i,kind='ORDER_BLOCK_CANDIDATE',lo=b.low,hi=b.high,direction=side,
                tick=tick,origin=stable_id('OB_FULL_CANDLE_BASE4',b.id,e.id),defining=(b,bars[j],bars[i]),
                dependencies=dependencies)
            out.append({'reference':ref,'bos_event_id':e.id,'base_bars':len(base),
                'displacement_at':bars[j].end,'born_at':bars[i].end,
                'lifecycle':zone_lifecycle(ref,bars,as_of=as_of),'institutional_order':None})
            break
    return out


def ote(*,start,end,price,known_at,at,zones,zone_states=None):
    """Versioned retracement trial with compatible, independently born active zones."""
    if (start['kind']==end['kind'] or start['index']>=end['index']
            or utc(start['known_at'])>utc(known_at) or utc(end['known_at'])>utc(known_at)
            or utc(known_at)>utc(at) or not start['id'] or not end['id']):
        raise ContractError('INDEPENDENT_CONFIRMED_IMPULSE_REQUIRED')
    a,b=number(start['price']),number(end['price']);amp=abs(b-a)
    if not amp:raise ContractError('ZERO_IMPULSE')
    side=1 if b>a else -1;price=number(price);rho=side*(b-price)/amp
    dates=(start.get('available_at'),end.get('available_at'))
    available=max((known_at,*dates),key=utc) if all(dates) else None
    scope=(start.get('native_symbol'),start.get('timeframe'))
    same_scope=all(scope) and scope==(end.get('native_symbol'),end.get('timeframe'))
    impulse_sources={s.get('pivot_bar_id') for s in (start,end)}
    impulse_ids=(start['id'],end['id'])
    confluence=[]
    for r in zones:
        if (not same_scope or (r.native_symbol,r.timeframe)!=scope
                or r.kind not in {'FVG_CANDIDATE','ORDER_BLOCK_CANDIDATE','SUPPLY_DEMAND_CANDIDATE'}
                or r.direction!=side or r.origin in impulse_ids or impulse_sources.intersection(r.source_ids)
                or r.availability_basis=='ARCHIVED_SCALE_UNVERIFIED'
                or not utc(r.available_at)<=utc(at)<=utc(r.valid_until)
                or not (zone_states or {}).get(r.id,{}).get('active')
                or not r.lo-r.buffer<=price<=r.hi+r.buffer
                or amp<D('1.2')*r.atr):continue
        confluence.append(r.id)
    visible=available is not None and utc(available)<=utc(at)
    in_band=visible and D('.62')<=rho<=D('.79')
    return {'definition':'OTE_62_79_PERCENT_TRIAL_V1',
        'retracement':rho if visible else None,'in_ote_band':in_band,
        'contextual_candidate':in_band and bool(confluence),
        'impulse_available_at':available,'zone_ids':confluence if visible else [],
        'impulse_ids':impulse_ids,'independent_confirmation':False}


def crt(ref,bars,*,as_of):
    if ref.kind!='CRT_CANDLE':raise ContractError('PRESELECTED_COMPLETED_CRT_REFERENCE_REQUIRED')
    if not bars or bars[0].timeframe == ref.timeframe:
        trial=boundary_family('F4',ref,bars,as_of=as_of)
        trial['details'].update(selection='SAME_INTERVAL_CANDLE_RANGE_TRIAL',canonical_cross_timeframe=False)
        return trial
    from .observations import WIDTHS

    timeframe = bars[0].timeframe
    if ref.timeframe not in {'1h', '4h'} or WIDTHS[timeframe] >= WIDTHS[ref.timeframe]:
        raise ContractError('INVALID_CRT_TIMEFRAME_PAIR')
    visible = [bar for bar in bars if utc(bar.end) <= utc(as_of) and utc(bar.received_at) <= utc(as_of)]
    if any(bar.native_symbol != ref.native_symbol or bar.timeframe != timeframe for bar in visible):
        raise ContractError('REFERENCE_BAR_IDENTITY')
    if utc(ref.known_at).timestamp() % WIDTHS[ref.timeframe]:
        raise ContractError('MISALIGNED_CRT_PARENT_CLOSE')
    available = utc(ref.available_at)
    children = [bar for bar in visible if bar.open_ms >= available.timestamp() * 1000]
    if (not children or children[0].open_ms - available.timestamp() * 1000 >= WIDTHS[timeframe] * 1000
            or any(left.end_ms != right.open_ms for left, right in zip(children, children[1:]))):
        raise ContractError('INCOMPLETE_CRT_CHILD_WINDOW')
    formation = boundary_family('F4', ref, children, as_of=as_of, observation_timeframe=timeframe)
    formation['details'].update(selection='SUPPLIED_PRESELECTED_HTF_CANDLE', observation_timeframe=timeframe)
    return formation


def select_crt_parent(parent_bars, *, selection_known_at, cutoff, as_of, tick, native_symbol, source_complete):
    """Freeze the latest completed, received parent at a predeclared time.

    This selected-history policy does not establish the venue or qualify a
    provider. The caller must supply complete, compatible source evidence.
    """
    from .numerics import Bar, validate_bars
    from .observations import WIDTHS
    if source_complete is not True:
        raise ContractError('COMPLETE_CRT_PARENT_HISTORY_REQUIRED')
    if (not isinstance(parent_bars,(list,tuple)) or not parent_bars or
            not all(isinstance(bar,Bar) for bar in parent_bars)):
        raise ContractError('CRT_PARENT_HISTORY_REQUIRED')
    if not utc(selection_known_at)<=utc(cutoff)<=utc(as_of):
        raise ContractError('CRT_SELECTION_TIME')
    selection_known_at=utc(selection_known_at).isoformat()
    tf=parent_bars[0].timeframe
    if tf not in {'1h','4h'}:
        raise ContractError('REFERENCE_BAR_IDENTITY')
    # Exclude future bars before validation: their content must not influence
    # which reference was selected at the original research time.
    eligible=[bar for bar in parent_bars if utc(bar.end)<=utc(selection_known_at)
              and utc(bar.received_at)<=utc(selection_known_at)]
    if len(eligible)<15:raise ContractError('INCOMPLETE_CRT_PARENT_HISTORY')
    if any(bar.timeframe!=tf or bar.native_symbol!=native_symbol for bar in eligible):
        raise ContractError('REFERENCE_BAR_IDENTITY')
    validate_bars(eligible)
    last=eligible[-1]
    expected_end=int(utc(selection_known_at).timestamp()//WIDTHS[tf])*WIDTHS[tf]
    if last.end_ms != expected_end*1000:
        raise ContractError('LATEST_CRT_PARENT_NOT_AVAILABLE')
    if last.high<=last.low:
        raise ContractError('CRT_PARENT_ZERO_RANGE')
    selected=reference(eligible,len(eligible)-1,kind='CRT_CANDLE',lo=last.low,hi=last.high,
        direction=1,tick=number(tick,positive=True),origin=stable_id('CRT_LATEST_COMPLETED_PARENT_V1',last.id,selection_known_at),
        defining=tuple(eligible))
    if utc(selection_known_at)>utc(selected.valid_until):raise ContractError('CRT_PARENT_EXPIRED')
    selected=Reference(**{**asdict(selected),'available_at':selection_known_at})
    return {'reference':selected,'selection':'LATEST_COMPLETED_RECEIVED_PARENT_V1',
            'selection_known_at':selection_known_at,'parent_bar_id':last.id,
            'parent_observed_at':last.end,'parent_known_at':last.end,
            'parent_available_at':last.available_at or last.received_at,
            'parent_received_at':last.received_at,'parent_source_id':last.source_hash,
            'source_qualification':'CALLER_MUST_PROVE_EXACT_VENUE_CONTRACT_AND_COMPLETENESS'}


def amd(bars,tick,*,session_start,balance_end,as_of):
    """Experimental crypto UTC session; definition declared before outcome."""
    if utc(session_start)>=utc(balance_end):raise ContractError('PREDECLARED_SESSION_REQUIRED')
    base=[b for b in bars if utc(session_start).timestamp()*1000<=b.open_ms and utc(b.end)<=utc(balance_end)]
    if not base or base[0].open_ms!=int(utc(session_start).timestamp()*1000) or base[-1].end_ms!=int(utc(balance_end).timestamp()*1000):
        raise ContractError('INCOMPLETE_SESSION_BALANCE')
    refs=balance_references(base,tick,window=len(base),baseline_end=len(base))
    return {'definition':'PREDECLARED_CRYPTO_SESSION_AMD_VARIANT_V1','session_start':session_start,
        'balance_end':balance_end,'session_clock':'UTC','canonical_qualified':False,'institutional_manipulation':None,
        'branches':[boundary_family('F4',r,bars,as_of=as_of) for r in refs],
        'status':'COMPUTED' if refs else 'NO_EVENT_IN_COMPLETE_WINDOW'}


@dataclass(frozen=True)
class TimingDefinition:
    source_url: str
    primary_source_quote: str
    timezone_name: str
    start_hour: int
    end_hour: int
    canonical_qualified: bool = False


def timed_subclass(at,definition):
    if not definition.source_url.startswith('https://') or not definition.primary_source_quote:
        raise ContractError('PRIMARY_TIMING_SOURCE_REQUIRED')
    if not 0<=definition.start_hour<definition.end_hour<=24:raise ContractError('TIMING_WINDOW')
    local=utc(at).astimezone(ZoneInfo(definition.timezone_name))
    return {'inside_declared_window':definition.start_hour<=local.hour<definition.end_hour,
        'utc_offset_seconds':int(local.utcoffset().total_seconds()),'local_time':local.isoformat(),
        'source_url':definition.source_url,'canonical_qualified':definition.canonical_qualified,
        'method_enabled':False,'reason':'TIMING_ALONE_CANNOT_ESTABLISH_FVG_LIQUIDITY_SEQUENCE'}


def auction(refs,bars,*,as_of,profiles=()):
    branches=[boundary_family('F6',r,bars,as_of=as_of,balance=True) for r in refs]
    migration=None
    if len(profiles)==2:
        a,b=profiles
        if (any(a[k]!=b[k] for k in ('venue','native_symbol','bin_width','bin_origin','units','va_algorithm'))
                or any(not p.get('true_profile') or p.get('coverage')!='COMPLETE'
                       or utc(p['received_at'])>utc(as_of) for p in (a,b))
                or a['mode']!=b['mode'] or utc(a['window_end'])!=utc(b['window_start'])):
            raise ContractError('PROFILE_MIGRATION_SCOPE_MISMATCH')
        migration=b['poc_interval'][0]-a['poc_interval'][0]
    return {'price_only_branches':branches,'true_value_migration':migration,
        'profile_fidelity':'TRUE_EXECUTED_PROFILE' if migration is not None else 'PRICE_ONLY_AUCTION'}


def depth_walls(snapshot,*,bps=D(10),minimum_notional=D(1000)):
    if snapshot['venue']!='BINANCE_USDM' or snapshot['units']!='PRICE_USDT_PER_BASE; QUANTITY_NATIVE_BASE':
        raise ContractError('DEPTH_IDENTITY_UNITS')
    if not 0<=(utc(snapshot['received'])-utc(snapshot['time'])).total_seconds()<=30:
        raise ContractError('STALE_DEPTH')
    levels = snapshot.get('levels')
    if not isinstance(levels, dict) or set(levels) != {'bids', 'asks'} or not all(levels.values()):
        raise ContractError('TWO_SIDED_DEPTH_REQUIRED')
    s = {side: [(number(p, positive=True), number(q, positive=True)) for p, q in rows]
         for side, rows in levels.items()}
    bid, ask = s['bids'][0][0], s['asks'][0][0]
    if bid>=ask:raise ContractError('CROSSED_BOOK')
    mid=(bid+ask)/2;totals={};walls={}
    for side,rows in s.items():
        if rows!=sorted(rows,reverse=side=='bids') or len({p for p,q in rows})!=len(rows):
            raise ContractError('ORDERED_DEPTH_REQUIRED')
        inside=[(p,q) for p,q in rows if abs(p-mid)/mid*10000<=bps]
        totals[side]=sum((p*q for p,q in inside),D(0))
        walls[side]=[(p,q) for p,q in inside if p*q>=minimum_notional]
    denominator=sum(totals.values(),D(0))
    return {'displayed_usdt':totals,'walls':walls,'spread_bps':10000*(ask-bid)/mid,
        'displayed_imbalance':(totals['bids']-totals['asks'])/denominator if denominator else None,
        'snapshot_only':True,'spoofing':None,'iceberg':None}


def depth_sequence(snapshots, *, expected_interval_seconds, as_of):
    """Compare displayed quantities at common prices in bounded snapshots.

    A missing level can be outside the sampled depth, so it is never counted
    as a removal. Gaps and between-snapshot activity remain unobserved.
    """
    if (not isinstance(snapshots, (list, tuple)) or not 2 <= len(snapshots) <= 900
            or type(expected_interval_seconds) is not int or expected_interval_seconds <= 0):
        raise ContractError('DEPTH_SEQUENCE_INPUT')
    required = {'native_symbol','venue','units','coverage','source','source_hash','time','received','levels'}
    if not all(isinstance(row,dict) and required <= row.keys() for row in snapshots):
        raise ContractError('DEPTH_SEQUENCE_INPUT')
    first = snapshots[0]
    symbol(first['native_symbol'])
    scope = ('native_symbol', 'venue', 'units', 'coverage', 'source')
    if not all(first.get(key) for key in scope):
        raise ContractError('DEPTH_SEQUENCE_SCOPE')
    pairs = []; gaps = []
    for i, row in enumerate(snapshots):
        if (any(row.get(key) != first[key] for key in scope) or not row.get('source_hash')
                or utc(row['received']) > utc(as_of)):
            raise ContractError('DEPTH_SEQUENCE_SCOPE')
        depth_walls(row)
        if not i:continue
        prev = snapshots[i-1]
        elapsed = (utc(row['time']) - utc(prev['time'])).total_seconds()
        if elapsed <= 0 or utc(row['received']) < utc(prev['received']):
            raise ContractError('DEPTH_SEQUENCE_CHRONOLOGY')
        complete = elapsed == expected_interval_seconds
        if not complete:gaps.append({'from':prev['time'], 'to':row['time'], 'seconds':elapsed})
        changes = {}
        for side in ('bids', 'asks'):
            a = {number(p,positive=True):number(q,positive=True) for p,q in prev['levels'][side]}
            b = {number(p,positive=True):number(q,positive=True) for p,q in row['levels'][side]}
            common = sorted(a.keys() & b.keys())
            changes[side] = {'common_levels': [{'price':p,'before':a[p],'after':b[p],
                                                'net_displayed_change':b[p]-a[p]} for p in common],
                             'only_before':sorted(a.keys()-b.keys()), 'only_after':sorted(b.keys()-a.keys())}
        pairs.append({'from':prev['time'], 'to':row['time'], 'sample_interval_complete':complete,
                      'source_hashes':[prev['source_hash'],row['source_hash']], 'changes':changes})
    return {'status':'SAMPLED_CONTIGUOUS' if not gaps else 'GAP_UNOBSERVED',
            'native_symbol':first['native_symbol'], 'venue':first['venue'], 'units':first['units'],
            'coverage':first['coverage'], 'expected_interval_seconds':expected_interval_seconds,
            'gaps':gaps, 'comparisons':pairs,
            'limitations':['DISPLAYED_SNAPSHOTS_ONLY','INTERVENING_ACTIVITY_UNKNOWN',
                           'MISSING_LEVEL_IS_NOT_PROVEN_REMOVAL','NO_EXECUTION_OR_HIDDEN_ORDER_INFERENCE']}


def specialist_method(method,**inputs):
    """Typed adapters are callable now; absent external inputs remain explicit."""
    if not inputs:return result(method)
    reducers={'M17':true_profile,'M18':profile_analysis,'M21':trade_delta,'M22':footprint,
        'M23':aggression_attempts,'M24':aggression_attempts,'M25':depth_walls,
        'M26':oi_decomposition,'M27':funding_basis,'M28':liquidations,'M31':catalyst}
    if method not in reducers:raise ContractError('SPECIALIST_METHOD_ADAPTER_REQUIRED')
    value = depth_sequence(**inputs) if method == 'M25' and 'snapshots' in inputs else reducers[method](**inputs)
    if method == 'M25' and 'snapshots' in inputs and value['status'] == 'GAP_UNOBSERVED':
        return result(method, value, status='INCOMPLETE_HISTORY', reason='DEPTH_SEQUENCE_GAP_UNOBSERVED')
    if method == 'M31' and value['status'] == 'SOURCE_UNKNOWN':
        return result(method, value, status='SOURCE_UNKNOWN', reason='DATED_EXACT_CONTRACT_CATALYST_REQUIRED')
    return result(method,value)


def analyze_specialist_envelope(method,envelope,*,as_of):
    """Provider integration boundary; qualified source status stays external."""
    expected={'M17':'EXECUTED_BASE','M18':'EXECUTED_BASE','M21':'EXECUTED_BASE','M22':'EXECUTED_BASE',
        'M23':'EXECUTED_BASE','M24':'EXECUTED_BASE','M25':'DISPLAYED_NATIVE_BASE',
        'M26':'CONTRACTS_BASE_USDT_MARK','M27':'FUNDING_RATE_AND_BASIS',
        'M28':'OBSERVED_FORCED_BASE','M31':'DATED_ORIGINAL_SOURCE'}
    if not isinstance(envelope,SpecialistEnvelope) or method not in expected:
        raise ContractError('STRICT_SPECIALIST_ENVELOPE_SCHEMA')
    if envelope.units!=expected[method] or utc(envelope.received_at)>utc(as_of):
        raise ContractError('SPECIALIST_ENVELOPE_SCOPE_OR_TIME')
    if envelope.coverage!='COMPLETE' and method not in {'M28','M31'}:
        return result(method,reason='COMPLETE_REQUIRED_SOURCE_WINDOW_NOT_AVAILABLE')
    payload=envelope.payload
    if method == 'M25' and 'snapshots' in payload:
        rows = payload['snapshots']
        if (not isinstance(rows,(list,tuple)) or any(
                not isinstance(row,dict) or not {'time','received'} <= row.keys()
                or row.get('native_symbol') != envelope.native_symbol or row.get('venue') != envelope.venue
                or utc(row['time']) < utc(envelope.start) or utc(row['time']) > utc(envelope.end)
                or utc(row['received']) > utc(envelope.received_at) for row in rows)):
            raise ContractError('SPECIALIST_ENVELOPE_SCOPE_OR_TIME')
    for key in ('profile','snapshot','before','after','row'):
        row=payload.get(key)
        if isinstance(row,dict) and (row.get('native_symbol',envelope.native_symbol)!=envelope.native_symbol
                or row.get('venue',envelope.venue)!=envelope.venue):
            raise ContractError('SPECIALIST_ENVELOPE_SCOPE_OR_TIME')
    tapes=[]
    for key in ('tape','later','response'):
        if key in payload:tapes.append(payload[key])
    tapes.extend(payload.get('attempts',()))
    if any(t.native_symbol!=envelope.native_symbol or t.venue!=envelope.venue or t.mode!=envelope.mode
            or utc(t.start)<utc(envelope.start) or utc(t.end)>utc(envelope.end)
            or utc(t.received_at)>utc(envelope.received_at) for t in tapes):
        raise ContractError('SPECIALIST_ENVELOPE_SCOPE_OR_TIME')
    return {**specialist_method(method,**payload),'source_envelope':{
        k:v for k,v in asdict(envelope).items() if k!='payload'}}


def swing_ladder_method(bars, tick, *, as_of, swings=None, breaks=None):
    if len(bars) < 5:
        return result('M01', status='INSUFFICIENT_HISTORY', reason='FIVE_CLOSED_BARS_REQUIRED')
    if swings is None:
        swings = confirmed_swings(bars)
    if breaks is None:
        breaks = swing_breaks(bars, tick, as_of=as_of)
    return result('M01', {'swings': swings, 'ladder': swing_ladder(swings),
        'comparable_ladder': breaks['comparable_ladder'], 'comparable_pivot_ids': breaks['comparable_pivot_ids']})


def evaluate_methods(bars,tick,*,cutoff,as_of,benchmark=None,references=(),families=None,inputs=None):
    bars=closed_prefix(bars,cutoff=cutoff,as_of=as_of);inputs=inputs or {}
    results={f'M{i:02d}':result(f'M{i:02d}') for i in range(1,32)}
    if not bars:return list(results.values())
    tick=number(tick,positive=True)
    refs=tuple(r for r in references if utc(r.known_at)<=utc(cutoff) and utc(r.available_at)<=utc(as_of))
    if any(r.native_symbol!=bars[0].native_symbol or r.timeframe!=bars[0].timeframe for r in refs):
        raise ContractError('REFERENCE_BAR_IDENTITY')
    swings=confirmed_swings(bars)
    atr=wilder_atr(bars) if len(bars)>=15 else ()
    breaks=swing_breaks(bars,tick,as_of=as_of,swings=swings,atr=atr)
    gaps=gap_lifecycle(bars,tick,as_of=as_of)
    ob=order_blocks(bars,tick,as_of=as_of,breaks=breaks) if len(bars)>=15 else []
    zones=[*refs,*(g['reference'] for g in gaps),*(o['reference'] for o in ob)]
    results['M01']=swing_ladder_method(bars,tick,as_of=as_of,swings=swings,breaks=breaks)
    # MSS requires an opposing significant break + same-side prior sweep + displacement.
    mss=[]
    for e in breaks['events']:
        if e.kind!='CHOCH_CANDIDATE':continue
        i=next(j for j,b in enumerate(bars) if b.end==e.known_at)
        if i<15:continue
        scale=atr[i-1]
        if not scale:continue
        dp=displacement(bars[i-1],bars[i],scale,tick)
        sweeps=[x['available_at'] for r in refs if r.direction==-e.direction
            for x in boundary_family('F4',r,bars[:i],as_of=as_of)['timeline']
            if x['kind']=='RECLAIM' and utc(x['available_at']).timestamp()*1000<=bars[i].open_ms]
        if sweeps and dp['tr_atr_previous']>=D('1.2') and dp['body_fraction']>=D('.5'):
            available=max((e.available_at,input_availability(bars[:i+1]),min(sweeps,key=utc)),key=utc)
            mss.append(dict(asdict(e),kind='MSS_CANDIDATE',id=stable_id(e.id,'MSS'),available_at=available))
    if len(bars)>=15:results['M02']=result('M02',{'breaks':[dict(asdict(e),id=e.id) for e in breaks['events']],'mss':mss,'same_reference_lifecycles':breaks['lifecycles']})
    results['M03']=result('M03',{'horizontal':[{'reference_id':r.id,'episodes':touch_episodes(
        [b for b in bars if b.open_ms>=utc(r.available_at).timestamp()*1000],lo=r.lo,hi=r.hi,atr=r.atr,buffer=r.buffer)}
        for r in refs if any(b.open_ms>=utc(r.available_at).timestamp()*1000 for b in bars)],
        'supply_demand_full_candle_displacement_bos_candidates':ob})
    results['M04']=result('M04',equal_level_references(bars,tick,as_of=as_of))
    shared_sweeps=[h for h in (families or []) if h['family']=='F4' and h['reference_id']]
    results['M05']=result('M05',shared_sweeps or [boundary_family('F4',r,bars,as_of=as_of) for r in refs])
    results['M06']=result('M06',ob)
    zone_results=[*(zone_lifecycle(r,bars,as_of=as_of) for r in refs),
        *(o['lifecycle'] for o in ob),*({k:v for k,v in g.items() if k!='reference'} for g in gaps)]
    zone_states={z['reference_id']:z for z in zone_results}
    results['M07']=result('M07',zone_results)
    results['M08']=result('M08',gaps)
    results['M09']=result('M09',[g for g in gaps if any(e['kind']=='IFVG_OPPOSITE_SIDE_RETEST' for e in g['events'])])
    results['M10']=result('M10',zone_results)
    if 'M11' in inputs:
        params=dict(inputs['M11'])
        # Recompute current status from compatible selected history.
        if utc(params['at'])>utc(as_of):raise ContractError('OTE_AS_OF_OUTSIDE_EVIDENCE')
        params['zone_states']={r.id:zone_lifecycle(r,bars,as_of=params['at']) for r in params['zones']
            if r.native_symbol==bars[0].native_symbol and r.timeframe==bars[0].timeframe
            and bars[0].open_ms<=utc(r.known_at).timestamp()*1000<=bars[-1].end_ms}
        results['M11']=result('M11',ote(**params))
    elif len(swings)>=2:
        end=swings[-1];starts=[s for s in swings[:-1] if s['kind']!=end['kind'] and s['index']<end['index']]
        if starts:
            results['M11']=result('M11',ote(start=starts[-1],end=end,price=bars[-1].close,
                known_at=end['known_at'],at=as_of,zones=zones,zone_states=zone_states))
            results['M11']['evaluation_clock_scope'] = [
                r.id for r in zones if utc(r.available_at)<=utc(as_of)<=utc(r.valid_until)]
    if 'M12' in inputs:
        try:
            supplied = inputs['M12']
            if isinstance(supplied,dict):
                if set(supplied)!={'parent_bars','selection_known_at','source_complete'}:
                    raise ContractError('CRT_PARENT_INPUT_SCHEMA')
                selected = select_crt_parent(**supplied,cutoff=cutoff,as_of=as_of,tick=tick,
                                             native_symbol=bars[0].native_symbol)
                parent = selected.pop('reference')
                from .observations import WIDTHS
                if bars[0].timeframe not in WIDTHS or WIDTHS[bars[0].timeframe]>=WIDTHS[parent.timeframe]:
                    raise ContractError('INVALID_CRT_TIMEFRAME_PAIR')
                selected.update(reference_id=parent.id,
                    upper=crt(parent,bars,as_of=as_of),
                    lower=crt(Reference(**{**asdict(parent),'direction':-1}),bars,as_of=as_of))
                results['M12'] = result('M12',selected)
            else:
                results['M12'] = result('M12', crt(supplied, bars, as_of=as_of))
        except ContractError as error:
            reason = error.args[0]
            status = 'INCOMPLETE_HISTORY' if reason in {'INCOMPLETE_CRT_CHILD_WINDOW','INCOMPLETE_CRT_PARENT_HISTORY',
                'LATEST_CRT_PARENT_NOT_AVAILABLE','COMPLETE_CRT_PARENT_HISTORY_REQUIRED'} else 'INVALID_SOURCE_INPUT'
            results['M12'] = result('M12', status=status, reason=reason)
    else:
        # Fixed UTC first completed source candle. Selection rule is declared
        # here, before observing any subsequent excursion, and never optimized.
        selected=next((j for j in range(len(bars)-1,13,-1) if bars[j].open_ms%86400000==0),None)
        if selected is not None:
            b=bars[selected]
            scale=wilder_atr(bars[:selected+1])[-1]
            if scale:
                r=reference(bars,selected,kind='CRT_CANDLE',lo=b.low,hi=b.high,direction=1,
                    tick=tick,origin=stable_id('CRT_UTC_FIRST_CANDLE',b.id),defining=(b,))
                results['M12']=result('M12',{'selection':'PREDECLARED_UTC_FIRST_COMPLETED_CANDLE_VARIANT','canonical_cross_timeframe':False,
                    'upper':crt(r,bars,as_of=as_of),'lower':crt(Reference(**{**asdict(r),'direction':-1}),bars,as_of=as_of)})
    if 'M13' in inputs:results['M13']=result('M13',amd(bars,tick,as_of=as_of,**inputs['M13']))
    elif bars[0].timeframe=='15m':
        # Versioned experimental crypto session: 00:00–08:00 UTC balance.
        # No canonical ICT timing or intent is asserted by this variant.
        from .observations import iso_seconds
        day=bars[-1].open_ms//86400000*86400000
        if bars[-1].end_ms<day+8*3600000:day-=86400000
        base=[b for b in bars if day<=b.open_ms and b.end_ms<=day+8*3600000]
        if len(base)==32 and base[0].open_ms==day:
            results['M13']=result('M13',amd(bars,tick,session_start=iso_seconds(day//1000),
                balance_end=iso_seconds(day//1000+8*3600),as_of=as_of))
    if 'M14' in inputs:results['M14']=result('M14',timed_subclass(cutoff,inputs['M14']),status='DEFINITION_PENDING')
    # Use the actual measured balance selected by the current F6 graph. A
    # second default-window search must not leave M16/M20 inert when the family
    # already has a causally known, sourceable balance on another valid prefix.
    measured={h['reference_id']:Reference(**h['reference']) for h in (families or [])
        if h['family']=='F6' and h.get('reference') and h['reference']['kind'] in {'RANGE_TOP','RANGE_BOTTOM'}
        and h.get('details',{}).get('balance_established')}
    balance=tuple(measured.values()) or balance_references(bars,tick)
    profiles=tuple(p for p in inputs.get('true_profiles',())
        if p.get('native_symbol')==bars[0].native_symbol and p.get('venue')=='BINANCE_USDM'
        and p.get('true_profile') and p.get('coverage')=='COMPLETE'
        and utc(p['available_at'])<=utc(as_of) and utc(p['window_end'])<=utc(cutoff))
    auction_result=auction(balance,bars,as_of=as_of)
    auction_result['executed_profile_branches']=[h for h in (families or [])
        if h['family']=='F6' and h.get('details',{}).get('true_profile')]
    if len(profiles)==2:
        try:auction_result.update(auction((),bars,as_of=as_of,profiles=profiles),price_only_branches=auction_result['price_only_branches'])
        except ContractError as error:auction_result['profile_migration_unavailable']=str(error)
    results['M16']=result('M16',auction_result)
    # Only a complete UTC session earns the exact first-moment name.
    day=bars[-1].open_ms//86400000*86400000
    session=[b for b in bars if b.open_ms>=day]
    if session and session[0].open_ms==day:
        from .observations import iso_seconds
        anchor=iso_seconds(day//1000)
        results['M19']=result('M19',anchored_value(session,anchor_ms=day,anchor_known_at=anchor))
    reversion=[h for h in (families or []) if h['family']=='F7']
    values=[h['details'] for h in reversion if 'vwap_whole_bars' in h['details']]
    if values:
        results['M20']=result('M20',{'measured_balance':bool(balance),'value':values[-1],
            'reversion_formation':reversion})
    elif len(session)>=17 and session[0].open_ms==day:
        atr=wilder_atr(session)[-1]
        if atr:
            v=value_extension(session,anchor_ms=day,anchor_known_at=anchor,atr_ref=atr)
            results['M20']=result('M20',{'measured_balance':bool(balance),'value':v,
                'reversion_formation':reversion})
    elif bars[0].timeframe=='4h':
        results['M20']=result('M20',status='INCOMPLETE_HISTORY',reason='COMPATIBLE_PREDECLARED_4H_ANCHOR_REQUIRED')
    anchor=bars[0].open_ms
    from .observations import iso_seconds
    results['M21']=result('M21',{'anchor_ms':anchor,'fidelity':'BAR_AGGRESSOR_NOT_FOOTPRINT',
        'divergences':flow_divergence(bars,anchor_ms=anchor,anchor_known_at=iso_seconds(anchor//1000))})
    if 'M19' in inputs:
        params=inputs['M19'];anchored=[b for b in bars if b.open_ms>=params['anchor_ms']]
        results['M19']=result('M19',anchored_value(anchored,**params))
    if 'M21' in inputs:results['M21']=specialist_method('M21',**inputs['M21'])
    if benchmark is not None and len(bars)>=36:
        bench=closed_prefix(benchmark,cutoff=cutoff,as_of=as_of)
        if len(bench)==len(bars) and bench[0].native_symbol!=bars[0].native_symbol:
            try:
                relative=persistent_residual(bars,bench)
                results['M29']=result('M29',{'relative':relative,
                    'sector':specialist_sector(inputs.get('M29'),cutoff,bars[-1].native_symbol)})
            except ContractError as error:
                results['M29']=result('M29',status='INVALID_SOURCE_INPUT',reason=str(error))
    results['M30']=result('M30',{'families':[h for h in (families or []) if h['family'] in {'F3','F9'}],
        'breadth':inputs.get('breadth',{'status':'SOURCE_CAPABILITY_REQUIRED','reason':'SYNCHRONIZED_FULL_INVENTORY_RETURNS'})})
    if profiles:
        results['M17']=result('M17',profiles[-1])
        results['M18']=result('M18',profile_analysis(profiles[-1]))
    for method in ('M17','M18','M22','M23','M24','M25','M26','M27','M28','M31'):
        if method in inputs:
            try:
                if method=='M24' and inputs.get('M23')==inputs[method] and results['M23']['status']=='COMPUTED':
                    results[method]=result(method,results['M23']['value'])
                else:results[method]=specialist_method(method,**inputs[method])
            except ContractError as error:results[method]=result(method,status='INVALID_SOURCE_INPUT',reason=str(error))
    return list(results.values())


def specialist_sector(inputs,at,native_symbol):
    return sector_strength(native_symbol,at=at,**inputs) if inputs else [
        {'status':'SOURCE_CAPABILITY_REQUIRED','reason':'DATED_EXACT_CONTRACT_MEMBERSHIPS'}]
