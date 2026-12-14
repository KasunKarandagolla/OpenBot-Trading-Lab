"""Executable F1–F9 formation reducers on bounded selected source evidence.

No economics/admission decision is made here. EARLY does not require a future
response; DEVELOPING verifies current formation, never its predictive outcome.
Historical reconstruction retains actual retrieval availability.
"""
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal as D
from statistics import median
from .contracts import ContractError, utc
from .numerics import (validate_bars, wilder_atr, true_ranges, confirmed_swings,
    swing_ladder, touch_episodes, efficiency, displacement, distance, input_availability)
from .structures import Reference, stable_id, event, is_opposing_initiative, outside_close
from .measurements import residual_series, residual_persistence, value_extension

VERSION = 'families-d82.2'
COMPRESSION_VERSION = 'families-d82.3'
DISCOVERY_VERSION = 'd82-discovery.2'
QUIET_WARMUP_BARS = 159
# Use the existing 16-bar comparison scale for the post-baseline chronology.
DISCOVERY_HISTORY_BARS = QUIET_WARMUP_BARS + 16
RIVALS = {'F1':('F7','F4','NULL'),'F2':('F4','F5','F6','NULL'),
    'F3':('F4','F9','NULL'),'F4':('F2','F5','F6','NULL'),
    'F5':('F4','F2','NULL'),'F6':('F2','F4','F7','NULL'),
    'F7':('F1','F3','NULL'),'F8':('COMMON_BETA','TEMPORARY_NOISE','NULL'),
    'F9':('RECOVERY','SECOND_LEG','FUNDAMENTAL_REPRICING','NULL')}


def closed_prefix(bars, *, cutoff, as_of):
    """Filter before validation so unseen future bars cannot affect an old run."""
    utc(cutoff); utc(as_of)
    if utc(cutoff)>utc(as_of):raise ContractError('CUTOFF_AFTER_EVALUATION')
    result=[b for b in bars if utc(b.end)<=utc(cutoff)]
    if not result:return []
    validate_bars(result,cutoff=cutoff,require_current=True)
    if any(utc(b.available_at or b.received_at)>utc(as_of) or utc(b.received_at)>utc(as_of) for b in result):
        raise ContractError('SOURCE_NOT_AVAILABLE_AT_EVALUATION')
    return result


def reference(bars, index, *, kind, lo, hi, direction, tick, origin, defining=(), dependencies=(), scale=None):
    b=bars[index]
    if scale is None:scale=wilder_atr(bars[:index+1])[-1]
    if scale is None or scale<=0:raise ContractError('ZERO_OR_UNDEFINED_REFERENCE_ATR')
    dependencies=dependencies or bars[:index+1]
    return Reference(b.native_symbol,b.timeframe,kind,lo,hi,scale,tick,direction,
        bars[0].end if not defining else defining[0].end,b.end,
        input_availability(dependencies),
        (utc(b.end)+timedelta(days=7)).isoformat(),tuple(x.id for x in defining) or (b.id,),origin,
        dependency_ids=tuple(x.id for x in dependencies),
        availability_basis=('ACTUAL' if all(x.available_at for x in dependencies) else 'CONSERVATIVE_KNOWN_BY')
            )


def family_formula_version(family):
    return COMPRESSION_VERSION if family == 'F3' else VERSION


def qualified_families(sources, symbol, tf, cutoff, *, as_of):
    query = (symbol, tf, cutoff)
    baseline = sources.qualified(*query, as_of=as_of, formula_version=VERSION) - {'F3'}
    compression = sources.qualified(*query, as_of=as_of, formula_version=COMPRESSION_VERSION) & {'F3'}
    return baseline | compression


def hypothesis(family, ref=None, *, state='INSUFFICIENT_HISTORY', direction=0, timeline=(), details=None):
    latest=timeline[-1] if timeline else None
    stage=latest['stage'] if latest else 'UNKNOWN'
    expired = latest is not None and latest['kind'] == 'EXPIRED'
    if expired:
        state = 'STALE'
    version = family_formula_version(family)
    return {'id':stable_id(version,family,ref.id if ref else None),
        'family':family,'reference_id':ref.id if ref else None,'direction':direction,
        'stage':stage,'status':state,'known_at':latest['known_at'] if latest else None,
        'available_at':latest['available_at'] if latest else None,
        'verdict':'UNKNOWN' if expired or not latest else 'CONTRADICTED' if stage=='INVALIDATED' else 'SUPPORTED',
        'timeline':list(timeline),'reference':asdict(ref) if ref else None,'rivals':RIVALS[family],
        'details':details or {},'evidence_cluster':'VALUE_LOCATION' if family=='F7' else 'PRICE_PATH',
        'unknowns':['FIRST_OPPOSING_ROOM','CURRENT_ECONOMICS','FUTURE_OUTCOME'],
        'production_enabled':False,'source_supported':False,'whole_universe_coverage':False,
        'scope':'SELECTED_RECONSTRUCTION_NOT_PROSPECTIVE_NOMINATION','formula_version':version}


def transition(timeline, ref, bar, kind, stage, *, available_by=None):
    if timeline and timeline[-1]['stage']==stage and timeline[-1]['kind']==kind:return
    if timeline:available_by=max((timeline[-1]['available_at'],available_by or ref.available_at),key=utc)
    e=event(ref,bar,kind)
    timeline.append({**asdict(e),'id':e.id,'stage':'UNKNOWN' if kind=='EXPIRED' else stage,
                     'available_at':max((e.available_at,available_by or e.available_at),key=utc)})


def _boundary_observations(ref,bars,as_of,observation_timeframe,reconstruct):
    """Once per frozen reference: closed geometry and cumulative input availability."""
    observed_by=utc(as_of)
    timeframe=observation_timeframe or ref.timeframe
    if any(b.native_symbol!=ref.native_symbol or b.timeframe!=timeframe for b in bars
           if utc(b.end)<=observed_by and utc(b.received_at)<=observed_by):
        raise ContractError('REFERENCE_BAR_IDENTITY')
    # A reference can be identified at a bar close but published later. Do
    # not use its final bounds to classify an event whose bar began before
    # those bounds were actually available, including fractional timestamps.
    reference_start=utc(ref.known_at if reconstruct else ref.available_at).timestamp()*1000
    expiry_ms=utc(ref.valid_until).timestamp()*1000
    observation_ms=observed_by.timestamp()*1000
    rows=[];available=ref.available_at
    side=ref.direction;level=ref.hi if side==1 else ref.lo
    for bar in bars:
        if bar.open_ms<reference_start:continue
        if bar.end_ms>observation_ms:break
        if utc(bar.received_at)>observed_by:return rows,True
        if rows and rows[-1][0].end_ms!=bar.open_ms:raise ContractError('MISSING_OR_MISALIGNED_BARS')
        available=max((available,input_availability((bar,))),key=utc)
        expired=bar.end_ms>expiry_ms
        close=side*(bar.close-level)
        excursion=side*((bar.high if side==1 else bar.low)-level)
        touch=bar.high>=ref.lo-ref.buffer and bar.low<=ref.hi+ref.buffer
        rows.append((bar,available,expired,outside_close(ref, bar),close<-ref.buffer,
            excursion,touch,distance(bar.close,ref.lo,ref.hi,ref.atr)))
        if expired:break
    return rows,False


def boundary_family(family, ref, bars, *, as_of, balance=False, observation_timeframe=None, reconstruct=False, observations=None):
    if family not in {'F2','F4','F5','F6'}:raise ContractError('BOUNDARY_FAMILY_REQUIRED')
    if utc(ref.available_at)>utc(as_of) or ref.availability_basis=='ARCHIVED_SCALE_UNVERIFIED':
        return hypothesis(family,ref,state='SOURCE_UNKNOWN',details={'reason':'REFERENCE_DEPENDENCIES_UNPROVED_OR_UNAVAILABLE'})
    direction=ref.direction if family in {'F2','F5'} else -ref.direction
    tl=[];touches=0;armed=True;excursion=None;reclaim=None;opposing=None;initiative=None;broken=None;holds=0;pressure_seen=False
    previous=None;first_distance=None;last_touch=None;retreats=[]
    visits=[];reaction=D(0);break_types=[];break_extreme=None;max_advance=None
    last_close_distance=None;first_close_distance=None;outside_attempt_seen=False
    if observations is None:
        observations=_boundary_observations(ref,bars,as_of,observation_timeframe,reconstruct)
    rows,unavailable=observations
    for b,available,expired,outside,inside,ext,touched,dist in rows:
        if expired:
            transition(tl,ref,b,'EXPIRED','UNKNOWN',available_by=available);break
        side=ref.direction
        level=ref.hi if side==1 else ref.lo
        last_close_distance=side*(b.close-level)/ref.atr
        if first_distance is None:
            first_distance=dist
            first_close_distance=last_close_distance
        if first_distance>dist and dist<=D('2.5') and not tl and family in {'F2','F4'}:
            transition(tl,ref,b,'APPROACH','EARLY',available_by=available)
        if family=='F6' and balance and dist<=D('1') and not tl:
            transition(tl,ref,b,'BALANCE_EDGE_APPROACH','EARLY',available_by=available)
        if touched and armed:
            touches+=1;armed=False
            if last_touch is not None:retreats.append(reaction)
            visits.append(b.end)
            last_touch=b
            reaction=D(0)
        elif not touched and max(ref.lo-b.high,b.low-ref.hi,D(0))>=D('.5')*ref.atr:
            armed=True
        if last_touch is not None:
            away = level-b.low if side==1 else b.high-level
            reaction=max(reaction, away/ref.atr)
        if family=='F2' and touches>=2 and broken is None and not excursion and not outside:
            pressure_seen=True
            transition(tl,ref,b,'SEPARATED_PRESSURE','APPROACHING_DECISION',available_by=available)
        if ext>ref.buffer and excursion is None:
            excursion=b
            if family in {'F4','F5'}:transition(tl,ref,b,'WICK_EXCURSION','EARLY',available_by=available)
        if excursion is not None and inside and reclaim is None:
            reclaim=b
            if family=='F2':
                if outside_attempt_seen:
                    kind='ACCEPTANCE_FAILED' if holds>=2 else 'RECLAIM_DISCONFIRMS_STRAIGHT_BREAK'
                    transition(tl,ref,b,kind,'INVALIDATED',available_by=available)
                    pressure_seen=False;touches=0
                excursion=None;reclaim=None;broken=None;holds=0;outside_attempt_seen=False
                previous=b
                continue
            holds=0;broken=None
            if family in {'F4','F5'}:transition(tl,ref,b,'RECLAIM','DEVELOPING',available_by=available)
            if family=='F6' and balance:transition(tl,ref,b,'EDGE_REJECTION','DEVELOPING',available_by=available)
        elif reclaim is not None and b.open_ms>reclaim.open_ms and inside:
            progress=side*(reclaim.close-b.close)
            if progress>=D('.25')*ref.atr:
                if opposing is None:
                    opposing=b
                    if family=='F5':transition(tl,ref,b,'OPPOSING_REVERSAL_ATTEMPT','DEVELOPING',available_by=available)
                    if family=='F6' and balance:transition(tl,ref,b,'ROTATION','DEVELOPING',available_by=available)
                if family=='F4' and initiative is None and previous and is_opposing_initiative(ref,previous,b):
                    initiative=b
                    transition(tl,ref,b,'OPPOSING_INITIATIVE','CONFIRMED',available_by=available)
        # F6 can reject an ordinary edge visit without requiring a sweep.
        if family=='F6' and balance and touches and inside and previous and side*(previous.close-b.close)>D('.25')*ref.atr:
            transition(tl,ref,b,'ROTATION','DEVELOPING',available_by=available)
        eligible=(opposing is not None and b.open_ms>opposing.open_ms) if family=='F5' else True
        if outside and broken is None and eligible:
            broken=b;holds=0
            if family=='F2':
                break_types.append('PRESSURED' if pressure_seen else 'DIRECT')
                outside_attempt_seen=True
                break_extreme=b.close
                max_advance=D(0)
                transition(tl,ref,b,'BUFFERED_OUTSIDE_CLOSE','DEVELOPING',available_by=available)
            if family=='F5':transition(tl,ref,b,'REVERSAL_FAILED_REBREAK_SAME_REFERENCE','DEVELOPING',available_by=available)
        elif broken is not None and b.open_ms>broken.open_ms:
            if outside:
                holds+=1
                if family=='F2':
                    if touched:
                        transition(tl,ref,b,'OUTSIDE_RETEST','CONFIRMED' if holds>2 else 'DEVELOPING',
                                   available_by=available)
                    if side*(b.close-break_extreme)>0:
                        break_extreme=b.close
                        max_advance=side*(b.close-broken.close)/ref.atr
                        transition(tl,ref,b,'OUTSIDE_ADVANCEMENT','CONFIRMED' if holds>2 else 'DEVELOPING',
                                   available_by=available)
                if holds==2:
                    transition(tl,ref,b,'LATER_OUTSIDE_ACCEPTANCE',
                        'CONFIRMED' if family in {'F2','F5'} else 'INVALIDATED',available_by=available)
                    if family in {'F4','F6'}:break
            else:
                if holds>=2 and family in {'F2','F5'}:
                    transition(tl,ref,b,'ACCEPTANCE_FAILED','INVALIDATED',available_by=available)
                    if family=='F5':break
                broken=None;holds=0;pressure_seen=False
        previous=b
    unobserved_start=not rows
    result=hypothesis(family,ref,state='INCOMPLETE_HISTORY' if unavailable or unobserved_start else
        'COMPUTED' if tl else 'NO_EVENT_IN_COMPLETE_WINDOW',
        direction=direction,timeline=tl,details={'touch_episodes':len(visits),'retreat_changes':retreats,
        'visit_known_at':visits,'latest_retreat_atr':reaction if visits else None,
        'distance_outside_atr':last_close_distance,
        'approach_change_atr':last_close_distance-first_close_distance if rows and first_close_distance is not None else None,
        'break_types':break_types,'consecutive_later_outside_closes':holds,
        'maximum_close_advance_atr':max_advance,
        'same_original_reference':True,'balance_established':balance,'observed_stops':False,
        'chronology_scope':'RETROSPECTIVE_RECONSTRUCTION' if reconstruct else 'POST_REFERENCE_AVAILABILITY',
        'acceptance_verified':(holds>=2 and tl[-1]['kind']!='EXPIRED') if family=='F2'
            else any(e['kind']=='LATER_OUTSIDE_ACCEPTANCE' for e in tl),
        'opposing_initiative_verified':initiative is not None})
    if unavailable:
        result['stage']='UNKNOWN';result['verdict']='UNKNOWN'
        result['unknowns'].append('CLOSED_BAR_NOT_RECEIVED_AT_EVALUATION')
    elif unobserved_start:
        # No closed bar began at or after actual availability. Treating the
        # empty post-availability window as a completed no-event trial would
        # misreport unavailable prospective history; keep the reason distinct.
        result['stage']='UNKNOWN';result['verdict']='UNKNOWN'
        result['details']['reason']='NO_CLOSED_BAR_AFTER_REFERENCE_AVAILABILITY'
        result['details']['observation_start']=ref.available_at
        result['unknowns'].append('REFERENCE_AVAILABLE_AFTER_OBSERVED_EVENT_BARS')
    return result


def continuation(bars,tick,*,latest=False,swings=None,atr=None):
    if len(bars)<20:return hypothesis('F1')
    swings=confirmed_swings(bars) if swings is None else swings
    expired=0
    atr=wilder_atr(bars) if atr is None else atr
    for s in reversed(swings) if latest else swings:
        k=s['known_index']
        if k<14:continue
        dependencies=bars[:k+1]
        known=[p for p in swings if p['known_index']<=s['known_index']]
        ladder=swing_ladder(known)
        side=1 if ladder=='HH_HL' else -1 if ladder=='LH_LL' else 0
        if not side or s['kind']!=('SWING_HIGH' if side==1 else 'SWING_LOW'):continue
        starts=[p for p in known if p['index']<s['index'] and p['kind']!=s['kind']]
        if not starts:continue
        start=starts[-1];amplitude=side*(s['price']-start['price'])
        if amplitude<=2*tick:continue
        scale=atr[k]
        if not scale:continue
        if utc(input_availability(dependencies))>utc(bars[k].end)+timedelta(days=7):
            expired+=1;continue
        r=reference(bars,k,kind=start['kind'],lo=start['price'],hi=start['price'],direction=-side,
            tick=tick,origin=stable_id('F1',s['id'],start['id']),defining=(bars[start['index']],bars[s['index']]),
            dependencies=dependencies,scale=scale)
        if amplitude<D('1.2')*r.atr:continue
        impulse=bars[start['index']:s['index']+1];tl=[];pullback=[];prior=None;approached=False
        available=r.available_at
        time_local=False
        for b in bars[k+1:]:
            if b.open_ms>=utc(r.available_at).timestamp()*1000:time_local=True
            available=max((available,input_availability((b,))),key=utc)
            if utc(b.end)>utc(r.valid_until):transition(tl,r,b,'EXPIRED','INVALIDATED',available_by=available);break
            if side*(b.close-start['price'])<-r.buffer:
                transition(tl,r,b,'DEFENDED_SWING_FAILURE','INVALIDATED',available_by=available);break
            pullback.append(b);rho=side*(s['price']-b.close)/amplitude
            controlled=D('.15')<=rho<=D('.70') and median(x.high-x.low for x in pullback)<=median(x.high-x.low for x in impulse)
            if controlled and not any(e['kind']=='CONTROLLED_COUNTERLEG' for e in tl):
                transition(tl,r,b,'CONTROLLED_COUNTERLEG','EARLY',available_by=available)
            elif latest and rho>0 and not tl:
                transition(tl,r,b,'COUNTERLEG_OBSERVED','EARLY',available_by=available)
            if latest and rho>0 and prior and side*(b.close-prior.close)>0 and tl and not controlled:
                transition(tl,r,b,'DIRECTIONAL_RESPONSE','DEVELOPING',available_by=available)
            if controlled and distance(b.close,r.lo,r.hi,r.atr)<=D('2.5'):approached=True
            if controlled and approached and tl:
                if prior and side*(b.close-prior.close)>0:
                    transition(tl,r,b,'DEFENDED_RESPONSE','DEVELOPING',available_by=available)
            prior=b
        if tl:return hypothesis('F1',r,state='COMPUTED',direction=side,timeline=tl,
            details={'ladder':ladder,'has_post_availability_bar':time_local,'impulse_start':start['price'],'impulse_end':s['price'],
            'impulse_known_at':s['known_at'],'retracement':rho if pullback else None,
            'pullback_impulse_duration_ratio':D(len(pullback))/len(impulse),
            'pullback_impulse_range_ratio':median(b.high-b.low for b in pullback)/median(b.high-b.low for b in impulse)
                if pullback and median(b.high-b.low for b in impulse)>0 else None,
            'pullback_impulse_quote_volume_ratio':median(b.quote_volume for b in pullback)/median(b.quote_volume for b in impulse)
                if pullback and median(b.quote_volume for b in impulse)>0 else None,
            'pullback_efficiency':efficiency(pullback,n=len(pullback)-1) if len(pullback)>1 else None,
            'signed_impulse_progress_atr_per_bar':side*amplitude/r.atr/len(impulse),
            'signed_counterleg_progress_atr_per_bar':(pullback[-1].close-bars[k].close)/r.atr/len(pullback)
                if pullback else None})
    return hypothesis('F1',state='STALE' if expired else 'NO_EVENT_IN_COMPLETE_WINDOW',
        details={'expired_before_first_available':expired})


def compression_family(bars,tick,refs,*,latest=False,atr=None):
    if len(bars)<QUIET_WARMUP_BARS:
        return hypothesis('F3', details={'reason':'QUIET_BASELINE_INCOMPLETE'})
    atr_series=wilder_atr(bars) if atr is None else atr
    widths = [None]*15 + [
        (max(b.high for b in bars[i-16:i])-min(b.low for b in bars[i-16:i]))/max(bars[i-1].close,tick)
        for i in range(16,len(bars)+1)]
    quiet_at = [False]*len(bars)
    percentiles = [None]*len(bars)
    for end in range(QUIET_WARMUP_BARS,len(bars)+1):
        prior=widths[end-144:end-16]
        value=widths[end-1]
        rank=(sum(x<value for x in prior)+D('.5')*sum(x==value for x in prior))/128
        percentiles[end-1]=rank
        quiet_at[end-1]=rank<=D('.2')
    live_quiet=0
    for flag in reversed(quiet_at):
        if not flag:break
        live_quiet+=1
    warmup_only=len(bars)==QUIET_WARMUP_BARS
    quiet_runs=[]
    for i in range(QUIET_WARMUP_BARS,len(bars)+1):
        if not quiet_at[i-1]:
            continue
        if not quiet_runs or quiet_runs[-1][-1]+1!=i:
            quiet_runs.append([])
        quiet_runs[-1].append(i)
    # Prefer the newest quiet episode, keeping the first eligible anchor
    # within each run. A wide directional bar can still rank quiet against
    # the old baseline and must not relabel the following retrace as expansion.
    runs=reversed(quiet_runs) if latest else quiet_runs
    early=None
    for i in (endpoint for run in runs for endpoint in run):
        b=bars[i-1]
        candidates=[r for r in refs if r.availability_basis!='ARCHIVED_SCALE_UNVERIFIED'
                    and utc(r.known_at).timestamp()*1000<=b.open_ms and utc(b.end)<=utc(r.valid_until)
                    and distance(b.close,r.lo,r.hi,r.atr)<=D('2.5')]
        if not candidates:continue
        r=min(candidates,key=lambda r:(utc(r.available_at).timestamp()*1000>b.open_ms,
            distance(b.close,r.lo,r.hi,r.atr),r.id));tl=[]
        available=max((r.available_at,input_availability(bars[:i])),key=utc)
        transition(tl,r,b,'QUIET_AT_KNOWN_DECISION','EARLY',available_by=available)
        expanded=None;side=0;expansion_scale=None;retention=None;follow_through=None;advance=None
        favorable=None;adverse=None
        for j in range(i,len(bars)):
            later=bars[j]
            available=max((available,input_availability((later,))),key=utc)
            if utc(later.end)>utc(r.valid_until):transition(tl,r,later,'EXPIRED','INVALIDATED',available_by=available);break
            if expanded is None:
                atr=atr_series[j-1]
                if not atr:continue
                dp=displacement(bars[j-1],later,atr,tick)
                direction=1 if later.close>later.open else -1
                aligned=direction*(dp['close_location']-D('.5'))>=D('.25')
                if dp['tr_atr_previous']>=D('1.2') and dp['body_fraction']>=D('.5') and aligned:
                    side=direction;expanded=later;expansion_scale=atr;advance=later.close
                    favorable=D(0);adverse=D(0)
                    transition(tl,r,later,'FIRST_DISPLACEMENT','DEVELOPING',available_by=available)
                continue
            retention=side*(later.close-expanded.open)/abs(expanded.close-expanded.open)
            follow_through=side*(later.close-expanded.close)/expansion_scale
            favorable=max(favorable,side*((later.high if side==1 else later.low)-expanded.close)/expansion_scale)
            adverse=max(adverse,side*(expanded.close-(later.low if side==1 else later.high))/expansion_scale)
            if retention<=0:
                transition(tl,r,later,'EXPANSION_FAILED','INVALIDATED',available_by=available);break
            if side*(later.close-advance)>0:
                advance=later.close
                transition(tl,r,later,'DIRECTIONAL_ADVANCEMENT','CONFIRMED',available_by=available)
            else:
                transition(tl,r,later,'RETAINED_EXPANSION' if follow_through<=0 else 'ADVANCE_RETAINED',
                           'DEVELOPING' if follow_through<=0 else 'CONFIRMED',available_by=available)
        outcome=hypothesis('F3',r,state='INSUFFICIENT_HISTORY' if warmup_only else 'COMPUTED',
            direction=side,timeline=tl,details={
            'past_only_quiet_percentile':percentiles[i-1], 'quiet_duration_bars':live_quiet,
            'post_quiet_bars':len(bars)-i,
            'expansion_retention_fraction':retention,'expansion_follow_through_atr':follow_through,
            'favorable_excursion_atr':favorable,'adverse_excursion_atr':adverse,
            'reference_available_at_formation':utc(r.available_at).timestamp()*1000<=b.open_ms,
            **({'reason':'NO_POST_QUIET_OBSERVATION_WINDOW'} if warmup_only else {})})
        if expanded is not None or not latest:return outcome
        if early is None:early=outcome
    return early or hypothesis('F3',state='INSUFFICIENT_HISTORY' if warmup_only else 'NO_EVENT_IN_COMPLETE_WINDOW',
        details={'quiet_duration_bars':live_quiet,'past_only_quiet_percentile':percentiles[-1],
                 **({'reason':'NO_POST_QUIET_OBSERVATION_WINDOW'} if warmup_only else {})})


def balance_geometry(bars,tick,*,window=32,baseline_end=None,atr=None):
    if len(bars)<window or window<17:return None
    end=baseline_end if baseline_end is not None else max(window,len(bars)-16)
    if not window<=end<=len(bars):raise ContractError('BALANCE_BASELINE_WINDOW')
    base=bars[end-window:end]
    atr=wilder_atr(bars[:end])[-1] if atr is None else atr[end-1]
    if not atr:return None
    lo=min(b.low for b in base);hi=max(b.high for b in base);buffer=max(2*tick,D('.15')*atr)
    lower,upper=(touch_episodes(base,lo=p,hi=p,atr=atr,buffer=buffer) for p in (lo,hi))
    er=efficiency(base,n=window-1)
    return {'baseline_end':base[-1].end,'baseline_bars':window,'lower':lo,'upper':hi,
            'lower_touch_episodes':len(lower),'upper_touch_episodes':len(upper),
            'efficiency':er,'span_atr':(hi-lo)/atr,
            'established':er is not None and er<=D('.35') and hi-lo>=2*atr and min(len(lower),len(upper))>=2}


def balance_references(bars,tick,*,window=32,baseline_end=None,atr=None):
    """Fixed completed baseline; both edges need separated visits before birth."""
    if len(bars)<window or window<17:return ()
    end=baseline_end if baseline_end is not None else max(window,len(bars)-16)
    if not window<=end<=len(bars):raise ContractError('BALANCE_BASELINE_WINDOW')
    base=bars[end-window:end]
    atr=wilder_atr(bars) if atr is None else atr
    geometry=balance_geometry(bars,tick,window=window,baseline_end=end,atr=atr)
    if not geometry or not geometry['established']:return ()
    lo,hi=geometry['lower'],geometry['upper']
    if utc(input_availability(bars[:end]))>utc(base[-1].end)+timedelta(days=7):return ()
    return tuple(reference(bars,end-1,kind=kind,lo=p,hi=p,direction=side,tick=tick,
        origin=stable_id('BALANCE',tuple(b.id for b in base),side),defining=tuple(base),scale=atr[end-1])
        for p,kind,side in [(lo,'RANGE_BOTTOM',-1),(hi,'RANGE_TOP',1)])


def profile_rotation(profile,bars,tick,*,as_of):
    """F6 value-edge branch only from a complete true executed profile."""
    if (not profile.get('true_profile') or profile.get('coverage')!='COMPLETE'
            or profile.get('venue')!='BINANCE_USDM' or profile.get('native_symbol')!=bars[0].native_symbol
            or profile.get('units') not in {'BASE_ASSET','USDT_QUOTE'}
            or utc(profile['available_at'])>utc(as_of)):
        raise ContractError('TRUE_COMPLETE_PROFILE_REQUIRED')
    known=[i for i,b in enumerate(bars) if utc(b.end)<=utc(profile['window_end'])]
    if not known or known[-1]<14:return [hypothesis('F6',state='INSUFFICIENT_HISTORY')]
    if utc(profile['available_at'])>utc(profile['window_end'])+timedelta(days=7):
        return [hypothesis('F6',state='STALE',details={'profile_id':profile['id']})]
    k=known[-1];scale=wilder_atr(bars[:k+1])[-1]
    if not scale:return [hypothesis('F6',state='SOURCE_UNKNOWN')]
    result=[]
    for edge,side in [(profile['val'],-1),(profile['vah'],1)]:
        dependencies=bars[:k+1]
        available=max((profile['available_at'],input_availability(dependencies)),key=utc)
        expiry=utc(profile['window_end'])+timedelta(days=7)
        if utc(available)>expiry:return [hypothesis('F6',state='STALE',details={'profile_id':profile['id']})]
        r=Reference(bars[0].native_symbol,bars[0].timeframe,'TRUE_VA_EDGE',edge,edge,scale,tick,side,
            profile['window_start'],profile['window_end'],available,expiry.isoformat(),(profile['id'],),
            stable_id('TRUE_PROFILE_EDGE',profile['id'],side),fidelity='TRUE_EXECUTED_PRICE_BIN_PROFILE',
            dependency_ids=tuple(x.id for x in dependencies),availability_basis='CONSERVATIVE_KNOWN_BY')
        h=boundary_family('F6',r,bars,as_of=as_of,balance=True)
        h['details'].update({'true_profile':True,'profile_id':profile['id'],
            'profile_window':(profile['window_start'],profile['window_end']),
            'bin_width':profile['bin_width'],'volume_units':profile['units']})
        result.append(h)
    return result


def value_reversion(bars,tick,balance,*,anchor_ms=None,anchor_known_at=None,anchor_reference_id=None,
                    latest=False, expose_extension=False):
    # The anchor is declared by UTC, never selected using the later extension.
    from .observations import iso_seconds
    event_anchor=anchor_ms is not None
    if event_anchor and type(anchor_ms) is not int:raise ContractError('ANCHOR_NOT_PREDECLARED_OR_INCOMPLETE')
    start=anchor_ms if event_anchor else bars[-1].open_ms//86400000*86400000
    anchor_known_at=anchor_known_at if event_anchor else iso_seconds(start//1000)
    if anchor_known_at is None:raise ContractError('ANCHOR_NOT_PREDECLARED_OR_INCOMPLETE')
    session=[b for b in bars if start<=b.open_ms and (event_anchor or b.open_ms<start+86400000)]
    if not session or session[0].open_ms!=start:
        return hypothesis('F7',state='INSUFFICIENT_HISTORY',details={'reason':'COMPLETE_UTC_SESSION_REQUIRED'})
    if len(session)<17:
        return hypothesis('F7',state='INSUFFICIENT_HISTORY',details={
            'reason':'ANCHOR_CANNOT_SUPPLY_17_CLOSED_BARS' if not event_anchor and bars[0].timeframe=='4h'
                else 'ANCHOR_BASELINE_INCOMPLETE','anchor_ms':start})
    if not balance and not expose_extension:
        return hypothesis('F7',state='SOURCE_UNKNOWN',details={'reason':'MEASURED_BALANCE_REQUIRED'})
    if utc(anchor_known_at).timestamp()*1000>start:
        raise ContractError('ANCHOR_NOT_PREDECLARED_OR_INCOMPLETE')
    atr_series=wilder_atr(session)
    early=None
    latest_value=value_extension(session,anchor_ms=start,anchor_known_at=anchor_known_at,atr_ref=atr_series[-1]) if atr_series[-1] else {}
    anchor_scope={'anchor_ms':start,'anchor_known_at':anchor_known_at,'anchor_reference_id':anchor_reference_id}
    for i in (range(len(session),16,-1) if latest else range(17,len(session)+1)):
        compatible_balance=tuple(r for r in balance
            if utc(r.available_at).timestamp()*1000<=session[i-1].open_ms
            and utc(r.valid_until)>=utc(session[i-1].end))
        if len(compatible_balance)!=len(balance) and not expose_extension:continue
        atr=atr_series[i-1]
        if not atr:continue
        value=value_extension(session[:i],anchor_ms=start,anchor_known_at=anchor_known_at,atr_ref=atr)
        ext=value['distance_atr']
        if ext is None or abs(ext)<1:continue
        side=-1 if ext>0 else 1;mean=value['vwap_whole_bars'];b=session[i-1]
        if utc(input_availability(session[:i]))>utc(b.end)+timedelta(days=7):continue
        r=reference(session,i-1,kind='EVENT_VWAP_ANCHOR' if event_anchor else 'SESSION_VWAP_ANCHOR',
            lo=mean,hi=mean,direction=side,tick=tick,
            origin=stable_id('EVENT_ANCHOR' if event_anchor else 'UTC_SESSION',start,anchor_known_at,b.id),
            defining=tuple(session[:i]),scale=atr);tl=[]
        available=max((r.available_at,*(x.available_at for x in compatible_balance)),key=utc)
        transition(tl,r,b,'CONDITIONAL_VALUE_EXTENSION','EARLY',available_by=available);prior=b
        for later in session[i:]:
            available=max((available,input_availability((later,))),key=utc)
            if side*(later.close-prior.close)>0 and side*(later.close-b.close)>0:
                transition(tl,r,later,'FAILED_FURTHER_PROGRESS_RETURN',
                           'CONFIRMED' if compatible_balance else 'DEVELOPING',available_by=available)
            if side*(later.close-b.close)<-r.atr:
                transition(tl,r,later,'ACCEPTED_EXTENSION_REPRICING','INVALIDATED',available_by=available);break
            if side*(later.close-mean)>=0:
                transition(tl,r,later,'PRIOR_VALUE_REACHED','LATE',available_by=available);break
            prior=later
        outcome=hypothesis('F7',r,state='COMPUTED',direction=side,timeline=tl,
            details={**value,**anchor_scope,'latest_value':latest_value,
                     'balance_reference_ids':[x.id for x in compatible_balance],
                     'regime_status':'MEASURED_BALANCE' if compatible_balance else 'BALANCE_UNESTABLISHED'})
        if not latest or len(tl)>1:return outcome
        if early is None:early=outcome
    return early or hypothesis('F7',state='NO_EVENT_IN_COMPLETE_WINDOW',
        details={**anchor_scope,**latest_value})


def relative_family(bars,benchmark,refs,*,latest=False,reconstruct=False,tick=None):
    if benchmark is None:return hypothesis('F8',state='SOURCE_CAPABILITY_REQUIRED')
    if len(bars)<36:return hypothesis('F8')
    try:rows=residual_series(bars,benchmark)
    except ContractError as error:
        if str(error) not in {'RELATIVE_ALIGNMENT','INCOHERENT_TEMPORAL_JOIN','MISSING_OR_MISALIGNED_BARS'}:raise
        return hypothesis('F8',state='SOURCE_UNKNOWN',details={'reason':str(error)})
    latest_reading=residual_persistence(rows[-3:])
    previous_reading=residual_persistence(rows[-6:-3])
    # Matched close returns remain observable when a flat benchmark defeats the fit.
    latest_reading.setdefault('raw_relative_sum_log',
        (bars[-1].close/bars[-4].close).ln()-(benchmark[-1].close/benchmark[-4].close).ln())
    if 'residual_sum_log' in latest_reading and 'residual_sum_log' in previous_reading:
        latest_reading['previous_block_residual_log']=previous_reading['residual_sum_log']
        latest_reading['residual_change_log']=latest_reading['residual_sum_log']-previous_reading['residual_sum_log']
    for i in (range(len(bars),35,-1) if latest else range(36,len(bars)+1)):
        rel=residual_persistence(rows[i-3:i])
        side=rel['direction']
        if not side or not rel.get('above_typical_prior_block'):continue
        b=bars[i-1]
        if tick is not None and abs(rel['residual_sum_log']) <= (1+tick/b.close).ln():
            continue
        known=[r for r in refs if r.availability_basis!='ARCHIVED_SCALE_UNVERIFIED'
               and utc(r.known_at if reconstruct else r.available_at).timestamp()*1000<=b.open_ms and utc(r.valid_until)>=utc(b.end)
               and distance(b.close,r.lo,r.hi,r.atr)<=D('2.5')]
        if not known:continue
        r=min(known,key=lambda r:distance(b.close,r.lo,r.hi,r.atr));tl=[]
        available=input_availability([*bars[:i],*benchmark[:i]])
        transition(tl,r,b,'PERSISTENT_RESIDUAL_AT_LOCAL_DECISION','EARLY',available_by=available)
        for j in range(i,len(bars)):
            later=bars[j]
            if utc(later.end)>utc(r.valid_until):transition(tl,r,later,'EXPIRED','INVALIDATED');break
            available=max((available,input_availability((bars[j],benchmark[j]))),key=utc)
            rj=residual_persistence(rows[j-2:j+1])
            if rj['direction']==-side and rj.get('above_typical_prior_block'):
                transition(tl,r,later,'OPPOSING_PERSISTENT_RESIDUAL','INVALIDATED',available_by=available);break
            level=r.hi if side==1 else r.lo
            if side*(later.close-level)>r.buffer:
                transition(tl,r,later,'LOCAL_STRUCTURAL_CONSEQUENCE','DEVELOPING',available_by=available)
        return hypothesis('F8',r,state='COMPUTED',direction=side,timeline=tl,
            details={**rel,'latest_relative':latest_reading,'benchmark':benchmark[0].native_symbol})
    return hypothesis('F8',state='SOURCE_UNKNOWN' if latest_reading['status']=='SOURCE_UNKNOWN'
                      else 'NO_EVENT_IN_COMPLETE_WINDOW',
        details={'latest_relative':latest_reading,'benchmark':benchmark[0].native_symbol})


def shock_family(bars,tick,*,liquidation=None,latest=False,as_of=None,benchmark=None,atr=None):
    if len(bars)<35:return hypothesis('F9')
    atr=wilder_atr(bars) if atr is None else atr
    trs=true_ranges(bars)
    expired=0
    for i in (range(len(bars)-1,32,-1) if latest else range(33,len(bars))):
        if not atr[i-1] or trs[i]<3*atr[i-1]:continue
        # Earlier normalized own-history ranges; current event excluded.
        past=[trs[j]/atr[j-1] for j in range(max(15,i-32),i) if atr[j-1]]
        if len(past)<16 or sum(x<trs[i]/atr[i-1] for x in past)/len(past)<D('.9'):continue
        b=bars[i];side=1 if b.close>=b.open else -1
        if utc(input_availability(bars[:i+1]))>utc(b.end)+timedelta(days=7):
            expired+=1;continue
        r=reference(bars,i,kind='SHOCK_BOUNDARY',lo=b.low,hi=b.high,direction=side,tick=tick,
            origin=stable_id('SHOCK',b.id),defining=(b,),scale=atr[i]);tl=[]
        transition(tl,r,b,'POST_SHOCK','EARLY');stable=0;prior=b
        extreme=b.high if side==1 else b.low
        phase='POST_SHOCK';available=r.available_at
        for later in bars[i+1:]:
            available=max((available,input_availability((later,))),key=utc)
            if utc(later.end)>utc(r.valid_until):
                transition(tl,r,later,'EXPIRED','UNKNOWN',available_by=available);break
            price=later.high if side==1 else later.low
            new_extreme=side*(price-extreme)>0
            midpoint=(b.open+b.close)/2
            recovered=side*(later.close-midpoint)<0
            was_recovered=side*(prior.close-midpoint)<0
            if new_extreme:
                was_stable=stable>=2 and not recovered and not was_recovered
                extreme=price;stable=0
                kind='RENEWED_EXTREME_SECOND_LEG' if was_stable else 'SHOCK_EXTENSION_BEFORE_STABILIZATION'
                phase='SECOND_LEG' if was_stable else 'EXTENDING'
                transition(tl,r,later,kind,'DEVELOPING',available_by=available)
            elif recovered!=was_recovered or later.high-later.low>=b.high-b.low:
                if stable:
                    transition(tl,r,later,'STABILIZATION_RESET','DEVELOPING',available_by=available)
                stable=0
                phase='RECOVERY_AGAINST_SHOCK' if recovered else 'POST_SHOCK'
            else:
                stable+=1
                if stable==2:
                    phase='STABILIZING_AFTER_RECOVERY' if recovered else 'STABILIZING'
                    transition(tl,r,later,'STABILIZATION_CANDIDATE','DEVELOPING',available_by=available)
            if recovered and not was_recovered:
                transition(tl,r,later,'SHOCK_MIDPOINT_RECLAIM','DEVELOPING',available_by=available)
            elif was_recovered and not recovered:
                transition(tl,r,later,'SHOCK_DIRECTION_REACCEPTED','DEVELOPING',available_by=available)
            prior=later
        observed=False
        if liquidation and liquidation.get('classification')=='OBSERVED_FORCED_EXECUTIONS':
            if liquidation.get('native_symbol')!=b.native_symbol or liquidation.get('venue')!='BINANCE_USDM':
                raise ContractError('FORCED_ORDER_IDENTITY_OR_WINDOW')
            observed=(liquidation['coverage'] in {'COMPLETE','SAMPLED'}
                and utc(liquidation['window_start']).timestamp()*1000<=b.open_ms
                and utc(b.end)<=utc(liquidation['known_at'])<=utc(bars[-1].end)
                and liquidation.get('available_at') is not None
                and utc(liquidation['available_at'])<=utc(as_of or bars[-1].received_at)
                and any(b.open_ms<=utc(at).timestamp()*1000<b.end_ms
                    for _,at in liquidation.get('observed_events',())))
        response_side=0 if side*(bars[-1].close-(b.open+b.close)/2)<0 else side
        benchmark_shock=None
        if benchmark and len(benchmark)>i and benchmark[i].end_ms==b.end_ms and benchmark[i].timeframe==b.timeframe:
            other_atr=wilder_atr(benchmark)
            other_ranges=true_ranges(benchmark)
            if other_atr[i-1]:
                benchmark_shock={'symbol':benchmark[i].native_symbol,
                    'same_bar_tr_atr_previous':other_ranges[i]/other_atr[i-1],
                    'same_bar_body_direction':(benchmark[i].close>benchmark[i].open)-
                                              (benchmark[i].close<benchmark[i].open)}
        return hypothesis('F9',r,state='COMPUTED',direction=response_side,timeline=tl,
            details={'classification':'POST_SHOCK_WITH_OBSERVED_LIQUIDATIONS' if observed else 'POST_SHOCK',
                'confirmed_liquidation':False,'observed_liquidation_coverage':liquidation['coverage'] if observed else None,
                'causal_liquidation_cascade':None,'tr_atr_previous':trs[i]/atr[i-1],
                'shock_candle_midpoint':(b.open+b.close)/2,
                'current_response':'RECOVERY_AGAINST_SHOCK' if side*(bars[-1].close-(b.open+b.close)/2)<0 else 'SHOCK_SIDE_RETAINED',
                'observed_shock_direction':side,'aligned_benchmark_response':benchmark_shock,
                'stabilization_phase':phase,'consecutive_stable_bars':stable,
                'repeated_unchanged_stabilization_is_not_a_new_event':True})
    return hypothesis('F9',state='STALE' if expired else 'NO_EVENT_IN_COMPLETE_WINDOW',
        details={'expired_before_first_available':expired})


def evaluate_families(bars,tick,*,cutoff,as_of,benchmark=None,references=(),profiles=(),event_anchor=None,liquidation=None,
                      current_episodes=False, selection=None, expose_context=False, atr=None, swings=None):
    bars=closed_prefix(bars,cutoff=cutoff,as_of=as_of)
    wanted = {selection} if selection else {'F'+str(i) for i in range(1,10)}
    if not bars:return [hypothesis(f) for f in sorted(wanted)]
    tick=D(tick)
    if benchmark is not None:
        benchmark=closed_prefix(benchmark,cutoff=cutoff,as_of=as_of)
        # Even a missing/short benchmark must not veto the independent families.
        if (len(benchmark)!=len(bars) or benchmark[0].native_symbol==bars[0].native_symbol
                or benchmark[0].timeframe!=bars[0].timeframe or benchmark[0].open_ms!=bars[0].open_ms):
            benchmark=None
    refs=tuple(r for r in references if utc(r.known_at)<=utc(cutoff) and utc(r.available_at)<=utc(as_of))
    if any(r.native_symbol!=bars[0].native_symbol or r.timeframe!=bars[0].timeframe for r in refs):
        raise ContractError('REFERENCE_BAR_IDENTITY')
    if atr is None and len(bars)>=15 and wanted & {'F1','F3','F6','F7','F9'}:
        atr=wilder_atr(bars)
    balance=balance_references(bars,tick,atr=atr) if wanted & {'F6','F7'} else ()
    if current_episodes and wanted & {'F6','F7'}:
        for end in range(len(bars)-4,max(31,len(bars)-33),-4):
            found=balance_references(bars,tick,baseline_end=end,atr=atr)
            if found:balance=found;break
    result=[]
    if 'F1' in wanted:
        result.append(continuation(bars,tick,latest=current_episodes,swings=swings,atr=atr))
    if 'F3' in wanted:
        result.append(compression_family(bars,tick,refs,latest=current_episodes,atr=atr))
    if 'F7' in wanted:
        anchor=event_anchor
        if not anchor and bars[0].timeframe=='4h' and len(bars)>=17:
            from .structures import swing_references
            earliest=bars[0].open_ms
            latest=bars[-17].open_ms
            known=[r for r in refs if r.kind in {'SWING_HIGH','SWING_LOW'}]
            if not known:
                known=swing_references(bars,tick,as_of=as_of,swings=swings,atr=atr)
            choices=[r for r in known if r.availability_basis!='ARCHIVED_SCALE_UNVERIFIED'
                and earliest<=utc(r.known_at).timestamp()*1000<=latest
                and utc(r.valid_until)>=utc(cutoff)]
            if choices:
                # Latest causal swing confirmation with a complete warm-up.
                # Commit the anchor before inspecting distance or response.
                root=max(choices,key=lambda r:(utc(r.known_at),r.id))
                anchor={'anchor_ms':int(utc(root.known_at).timestamp()*1000),
                        'anchor_known_at':root.known_at,'anchor_reference_id':root.id}
        result.append(value_reversion(bars,tick,balance,latest=current_episodes,
            expose_extension=expose_context or bool(anchor),**{k:v for k,v in (anchor or {}).items()
                if k in ('anchor_ms','anchor_known_at','anchor_reference_id')}))
    if 'F8' in wanted:
        # The compact view needs the current and preceding nonoverlapping
        # three-return blocks, plus the existing 32-return fit.
        relative_bars=bars[-39:] if expose_context else bars
        relative_benchmark=benchmark[-39:] if expose_context and benchmark else benchmark
        result.append(relative_family(relative_bars,relative_benchmark,refs,
                                      latest=current_episodes,reconstruct=expose_context,tick=tick))
    if 'F9' in wanted:
        result.append(shock_family(bars,tick,liquidation=liquidation,latest=current_episodes,
                                   as_of=as_of,benchmark=benchmark,atr=atr))
    for profile in profiles if 'F6' in wanted else ():
        try:
            if utc(profile['window_end'])>utc(cutoff):raise ContractError('PROFILE_WINDOW_AFTER_CUTOFF')
            result.extend(profile_rotation(profile,bars,tick,as_of=as_of))
        except ContractError as error:
            result.append(hypothesis('F6',state='SOURCE_UNKNOWN',details={'profile_reason':str(error)}))
    for candidates,group in ((refs,('F2','F4','F5')),(balance,('F6',))):
        group = tuple(f for f in group if f in wanted)
        if not group:
            continue
        if not candidates:
            result.extend(hypothesis(f,state='SOURCE_UNKNOWN',
                details={'reason':'PREKNOWN_MEANINGFUL_REFERENCE_REQUIRED'}) for f in group)
        for ref in candidates:
            observations=_boundary_observations(ref,bars,as_of,None,current_episodes)
            result.extend(boundary_family(f,ref,bars,as_of=as_of,balance=f=='F6',
                reconstruct=current_episodes,observations=observations) for f in group)
    return sorted(result,key=lambda h:(h['family'],h['id']))


def discovery_transitions(bars,tick,*,cutoff,as_of,benchmark=None,event_anchor=None):
    """Compact current views over the same reducers used by named inquiries."""
    from .measurements import chronological_measurements
    from .structures import swing_references

    bars=closed_prefix(bars,cutoff=cutoff,as_of=as_of)
    if not bars:
        return {'families':{},'measurements':{},'balance':None}
    recent_from=bars[max(0,len(bars)-17)].open_ms
    atr=wilder_atr(bars) if len(bars)>=15 else ()
    swings=confirmed_swings(bars)
    refs=swing_references(bars,tick,as_of=as_of,recent_from=recent_from,swings=swings,atr=atr)
    rows=evaluate_families(bars,tick,cutoff=cutoff,as_of=as_of,benchmark=benchmark,
                           references=refs,current_episodes=True,expose_context=True,event_anchor=event_anchor,
                           atr=atr,swings=swings)
    by_family={}
    for row in rows:
        by_family.setdefault(row['family'],[]).append(row)

    def compact_witness(witness):
        events=witness['timeline']
        # Keep both ends and the last observation of each transition kind.
        points={e['kind']:e for e in events}
        if events:
            points[events[0]['id']]=events[0]
        chosen={e['id']:e for e in points.values()}
        raw_ref=witness['reference']
        bounds={k:raw_ref[k] for k in ('kind','lo','hi','atr','known_at','available_at','valid_until','origin')} if raw_ref else {}
        details={k:v for k,v in witness['details'].items() if k!='rows'}
        if 'latest_relative' in details:
            reading=details['latest_relative']
            details['latest_relative']={k:v for k,v in reading.items() if k!='rows'}
            if reading.get('rows') and reading['rows'][-1] is not None:
                latest_fit=reading['rows'][-1]
                details['latest_relative'].update({k:latest_fit[k] for k in ('beta','fit_r_squared','training_end')})
        return {'status':witness['status'],'stage':witness['stage'],'direction':witness['direction'],
            'reference':{'id':witness['reference_id'],**bounds} if raw_ref else None,
            'structural_age_bars':(bars[-1].end_ms-int(utc(events[0]['known_at']).timestamp()*1000))
                //(bars[-1].end_ms-bars[-1].open_ms) if events else None,
            'events':[{k:e[k] for k in ('id','kind','occurred_from','known_at','available_at','stage')}
                      | {'bar_id':e['source_ids'][0]} for e in events if e['id'] in chosen],
            'details':details,'rivals':witness['rivals']}

    def witness_order(row):
        current = row['status']=='COMPUTED' and row['stage']!='INVALIDATED'
        substantive = current and row['stage'] in ('DEVELOPING','CONFIRMED')
        return (current, substantive, bool(row['timeline']), row['status']=='NO_EVENT_IN_COMPLETE_WINDOW',
                row['timeline'][-1]['known_at'] if row['timeline'] else '', row['id'])

    families={}
    for name, rows in by_family.items():
        primary=max(rows,key=witness_order)
        witness=compact_witness(primary)
        witness['reference_count']=sum(r['reference_id'] is not None for r in rows)
        if primary['status']=='COMPUTED' and primary['stage']!='INVALIDATED':
            # Preserve evidence that can change how the primary is interpreted.
            alternatives=[max(group,key=witness_order,default=None) for group in (
                (r for r in rows if r['status']=='COMPUTED' and r['stage']!='INVALIDATED'
                 and r['direction'] and r['direction']==-primary['direction']),
                (r for r in rows if r['status']=='COMPUTED' and r['stage']=='INVALIDATED'))]
            if any(alternatives):
                witness['alternatives']=[compact_witness(r) for r in alternatives if r is not None]
        families[name]=witness
    return {'families':families,'measurements':chronological_measurements(bars,tick,atr=atr),
            'balance':balance_geometry(bars,tick,baseline_end=len(bars),atr=atr) if len(bars)>=32 else None}
