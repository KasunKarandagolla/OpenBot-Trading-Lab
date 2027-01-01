"""Small C03 math extensions. C01 arithmetic/legacy definitions stay unchanged.
All timestamps are UTC epoch ms; input bars must be contiguous and closed.
"""
import math
import statistics as st
import comp01_core as core


def window(rows, cutoff_ms, need=1, offset=0):
    """Validated tail; offset in bars, cutoff inclusive of candle close."""
    core._integer(need, 'need'); core._integer(offset, 'offset', 0)
    closed = core.closed_bars(rows, cutoff_ms)
    end = len(closed) - offset
    if end < need:
        return [], core._insufficient(len(closed), need + offset)
    seg = closed[:end]
    err = core._window_error(seg[-need:])
    return seg, core._invalid(err) if err else None


def wilder_atr(rows, length=14, cutoff_ms=None, offset=0):
    """Wilder RMA, initial TR high-low, seed mean first length TRs; price units and %."""
    core._integer(length, "length")
    seg, err = window(rows, cutoff_ms, length + 1, offset)
    if err: return err
    err = core._window_error(seg)
    if err: return core._invalid(err)
    tr = [seg[0]['h'] - seg[0]['l']]
    for a, b in zip(seg, seg[1:]):
        tr.append(max(b['h']-b['l'], abs(b['h']-a['c']), abs(b['l']-a['c'])))
    value = st.mean(tr[:length])
    for x in tr[length:]: value += (x - value) / length
    return dict(status='ok', atr=value, atr_pct=100*value/seg[-1]['c'], length=length,
                seed_open_ms=seg[0]['t'], end_close_ms=seg[-1]['ct'], bars=len(seg), method='wilder_rma')


def signed_efficiency(rows, n=16, cutoff_ms=None, offset=0):
    """Net signed close displacement / absolute close path, n intervals; flat path null."""
    core._integer(n, "n")
    seg, err = window(rows, cutoff_ms, n+1, offset)
    if err: return err
    c = [x['c'] for x in seg[-n-1:]]
    path = sum(abs(b-a) for a,b in zip(c,c[1:]))
    return dict(status='ok', signed_efficiency=(c[-1]-c[0])/path if path else None,
                path=path, intervals=n, end_close_ms=seg[-1]['ct'])


def strict_swings_causal(rows, k=3, cutoff_ms=None, offset=0):
    """Strict k-left/k-right extrema; ties excluded, dual extrema retained, no alternation."""
    core._integer(k,'k')
    seg, err = window(rows, cutoff_ms, 2*k+1, offset)
    if err: return err
    err = core._window_error(seg)
    if err: return core._invalid(err)
    pivots=[]
    for i in range(k,len(seg)-k):
        r=seg[i]; near=seg[i-k:i]+seg[i+1:i+k+1]
        for typ,key,cmp in [('H','h',max),('L','l',min)]:
            levels=[v[key] for v in near]
            if (r[key]>cmp(levels) if typ=='H' else r[key]<cmp(levels)):
                pivots.append(dict(type=typ,price=r[key],pivot_open_ms=r['t'],pivot_close_ms=r['ct'],confirmed_close_ms=seg[i+k]['ct']))
    return dict(status='ok', k=k, causal_lag_bars=k, unconfirmable_tail_bars=k,
                causal_disclosure=f'Strict k={k} swings require {k} subsequent closed bars to confirm; last {k} bars are unconfirmable.',
                pivots=pivots, last_high=next((p for p in reversed(pivots) if p['type']=='H'),None),
                last_low=next((p for p in reversed(pivots) if p['type']=='L'),None), end_close_ms=seg[-1]['ct'])


def frozen_range_chronology(rows, ref_bars=24, obs_bars=8, cutoff_ms=None, offset=0):
    """Frozen prior high/low. Report ALL observation bars, edge/inside and first-event responses.
    Close geometry is not intrabar order. Retention means back toward the range (below high / above low), NOT acceptance beyond the breached edge. Retention excludes response bar; both count and consecutive prefix.
    """
    core._integer(ref_bars,'ref_bars'); core._integer(obs_bars,'obs_bars')
    seg,err=window(rows,cutoff_ms,ref_bars+obs_bars,offset)
    if err: return err
    seg=seg[-ref_bars-obs_bars:]; ref,obs=seg[:ref_bars],seg[ref_bars:]
    lo,hi=min(r['l'] for r in ref),max(r['h'] for r in ref)
    bars=[dict(open_ms=r['t'],close_ms=r['ct'],low_breach=r['l']<lo,high_breach=r['h']>hi,
               above_low=r['c']>lo,below_high=r['c']<hi,inside=lo<r['c']<hi,close=r['c']) for r in obs]
    def response(side,condition,later):
        idx=next((i for i,b in enumerate(bars) if b[side+'_breach']),None)
        if idx is None: return dict(breach_close_ms=None,response_close_ms=None,retention=None)
        found=next((i for i in range(idx+int(later),len(bars)) if bars[i][condition]),None)
        tail=[] if found is None else [b[condition] for b in bars[found+1:]]
        run=next((i for i,v in enumerate(tail) if not v),len(tail))
        return dict(breach_close_ms=bars[idx]['close_ms'],response_close_ms=None if found is None else bars[found]['close_ms'],
                    retention=None if found is None else dict(qualifying_count=sum(tail),later_bars=len(tail),uninterrupted_prefix=run))
    result={}
    for side,edge in [('low','above_low'),('high','below_high')]:
        result[side]={f'{label}_{timing}':response(side,condition,later)
                      for label,condition in [('edge',edge),('inside','inside')]
                      for timing,later in [('same_or_later',False),('strictly_later',True)]}
    # Explicit directional counts alongside legacy fields; distinguish all observation closes
    # from post-response retention counts (which exclude the response bar).
    for side,edge in [('low','above_low'),('high','below_high')]:
        for label,event in result[side].items():
            ret=event['retention']
            event['retained_close_condition']=edge if label.startswith('edge_') else 'inside'
            event['post_response_retained_count']=None if ret is None else ret['qualifying_count']
        for timing in ('same_or_later','strictly_later'):
            event=result[side]['edge_'+timing]
            event['post_response_closed_back_'+edge+'_count']=event['post_response_retained_count']
    qref=st.mean(r['qv'] for r in ref)
    return dict(status='ok',ref_low=lo,ref_high=hi,ref_start_open_ms=ref[0]['t'],ref_available_close_ms=ref[-1]['ct'],
                observations=bars, first_event=result, close_counts=dict(closed_above_high_count=sum(b["close"]>hi for b in bars),closed_below_low_count=sum(b["close"]<lo for b in bars),closed_inside_count=sum(b["inside"] for b in bars),closed_at_high_count=sum(b["close"]==hi for b in bars),closed_at_low_count=sum(b["close"]==lo for b in bars)), obs_ret_pct=100*(obs[-1]['c']/ref[-1]['c']-1),
                signed_efficiency=signed_efficiency(ref[-1:]+obs,obs_bars)['signed_efficiency'],
                obs_vs_ref_qv_ratio=st.mean(r['qv'] for r in obs)/qref if qref else None)


def lag_trained_residual_split(rows, benchmark_rows, train_intervals=84, eval_half=21, cutoff_ms=None, offset=0):
    """OLS of log returns with intercept on disjoint prior interval; two later equal halves.
    Both beta-only excess and alpha-adjusted residual in log percentage points.
    """
    core._integer(train_intervals,'train_intervals',2); core._integer(eval_half,'eval_half')
    need=train_intervals+2*eval_half+1
    s,err=window(rows,cutoff_ms,need,offset)
    if err: return err
    b,err=window(benchmark_rows,cutoff_ms,need,offset)
    if err: return {**err,'series':'benchmark'}
    s,b=s[-need:],b[-need:]
    if [(r['t'],r['ct']) for r in s]!=[(r['t'],r['ct']) for r in b]: return core._invalid('misaligned_timestamps')
    def logrets(z):return [math.log(v['c'])-math.log(u['c']) for u,v in zip(z,z[1:])]
    x,y=logrets(b),logrets(s); n=train_intervals
    mx,my=st.mean(x[:n]),st.mean(y[:n]); vx=sum((v-mx)**2 for v in x[:n]); vy=sum((v-my)**2 for v in y[:n])
    if vx<=0:return core._invalid('zero_benchmark_variance')
    cov=sum((a-mx)*(v-my) for a,v in zip(x[:n],y[:n])); beta=cov/vx; alpha=my-beta*mx
    def half(start,end):
        excess=sum(v-beta*a for a,v in zip(x[start:end],y[start:end]))*100
        return dict(from_close_ms=s[start]['ct'],to_close_ms=s[end]['ct'],raw_log_pp=100*sum(y[start:end]),
                    benchmark_log_pp=100*sum(x[start:end]),beta_only_log_pp=excess,alpha_adjusted_log_pp=excess-100*alpha*(end-start))
    return dict(status='ok',beta=beta,alpha_log_per_interval=alpha,fit_r2=min(1,cov**2/(vx*vy)) if vy else None,
                fit_from_close_ms=s[0]['ct'],fit_to_close_ms=s[n]['ct'],train_intervals=n,eval_half=eval_half,
                half1=half(n,n+eval_half),half2=half(n+eval_half,n+2*eval_half),raw_eval_pct=100*(s[-1]['c']/s[n]['c']-1))


def reference_distance(rows, reference_price, reference_available_ms, atr_price=None, cutoff_ms=None):
    """Distance from latest close to a separately identified known reference; not unobstructed room."""
    seg,err=window(rows,cutoff_ms)
    if err:return err
    if not core._finite(reference_price) or reference_price<=0 or type(reference_available_ms)!=int or reference_available_ms>seg[-1]['ct']:
        return core._invalid('reference_not_known_at_observation_or_invalid')
    if atr_price is not None and (not core._finite(atr_price) or atr_price<=0):return core._invalid('invalid_atr_scale')
    price=seg[-1]['c']; delta=price-reference_price
    return dict(status='ok',reference_price=reference_price,reference_available_ms=reference_available_ms,close=price,
                close_ms=seg[-1]['ct'],distance_pct=100*delta/reference_price,distance_price=delta,atr_scale_price=atr_price,
                distance_atr=delta/atr_price if atr_price else None)


def population_transitions(data, interval, cutoff_ms, window_intervals, from_offset, to_offset=0, benchmark=None):
    """C01 wrapper: empty metrics dict requests actual per-symbol offset measurements."""
    broad=core.broad_summary(data,window=window_intervals,offsets=tuple(dict.fromkeys([from_offset,to_offset])),
                             interval=interval,cutoff_ms=cutoff_ms,benchmark=benchmark,metrics={})
    return dict(status='ok',broad=broad,transitions=core.population_transitions(broad,from_offset,to_offset))


def range_with_time(rows,n,offset=0,cutoff_ms=None):
    """Unchanged C01 range definition plus exact reference availability at final close."""
    value=core.range_at(rows,n,offset=offset,cutoff_ms=cutoff_ms)
    if value['status']=='ok':
        seg=core.closed_bars(rows,cutoff_ms)
        value['available_close_ms']=seg[len(seg)-1-offset]['ct']
    return value


def episode_with_time(rows,start_ms,end_ms,interval,cutoff_ms=None):
    """Unchanged C01 episode calculation plus exact epoch bounds."""
    value=core.episode_metrics(rows,start_ms,end_ms,interval,cutoff_ms=cutoff_ms)
    if value['status']=='ok':
        value.update(start_open_ms=start_ms,available_close_ms=end_ms-1)
    return value


def pearson_aligned(rows,benchmark_rows,n,offset=0,cutoff_ms=None):
    """Same-window Pearson and OLS beta of simple one-bar returns; exact aligned contiguous timestamps, n intervals."""
    core._integer(n,'n',2)
    a,err=window(rows,cutoff_ms,n+1,offset)
    if err:return err
    b,err=window(benchmark_rows,cutoff_ms,n+1,offset)
    if err:return {**err,'series':'benchmark'}
    a,b=a[-n-1:],b[-n-1:]
    if [(r['t'],r['ct']) for r in a]!=[(r['t'],r['ct']) for r in b]:return core._invalid('misaligned_timestamps')
    v=core.pearson_corr_beta(a,b)
    if v['beta'] is None:return core._invalid('undefined_benchmark_beta')
    return dict(status='ok',**v,from_close_ms=a[0]['ct'],to_close_ms=a[-1]['ct'])


def anchored_vwap(rows,start_ms,end_ms=None,cutoff_ms=None):
    """Exact quote/base VWAP of contiguous closed bars in [start_ms,end_ms); no inferred intrabar anchor."""
    core._integer(start_ms,'start_ms',0)
    seg=core.closed_bars(rows,cutoff_ms)
    if not seg:return core._insufficient(0,1)
    end_ms=seg[-1]['ct']+1 if end_ms is None else end_ms
    core._integer(end_ms,'end_ms',1)
    part=[r for r in seg if start_ms<=r['t']<end_ms and r['ct']<end_ms]
    if end_ms<=start_ms or not part or part[0]['t']!=start_ms or part[-1]['ct']!=end_ms-1:return core._invalid('anchor_bounds_not_fully_covered')
    err=core._window_error(part)
    if err:return core._invalid(err)
    value=core.vwap(part,method='quote_base')
    if value['status']=='ok':
        value.update(start_open_ms=start_ms,available_close_ms=end_ms-1)
        if value.get('vwap') is None:value['status']='unavailable'
    return value


def nearest_pivot_references(rows,price,observation_close_ms,k=3,lookback_bars=None,cutoff_ms=None,reference_count=1):
    """Nearest causally confirmed swing references above/below price, including potential role flips.
    Geometric candidates, not proven actionable obstacles or unobstructed room. No fixed distance gate.
    """
    if not core._finite(price) or price<=0 or type(observation_close_ms)!=int:return core._invalid('invalid target observation')
    core._integer(reference_count,'reference_count')
    if reference_count>100:raise ValueError('reference_count exceeds output safety limit')
    c=min(cutoff_ms,observation_close_ms) if cutoff_ms is not None else observation_close_ms
    # Keep k left bars so the beginning of a requested reference window is not silently changed.
    seg=core.closed_bars(rows,c)
    if lookback_bars is not None:
        core._integer(lookback_bars,'lookback_bars');seg=seg[-lookback_bars-k:]
    v=strict_swings_causal(seg,k,cutoff_ms=c)
    if v['status']!='ok':return v
    pivots=v['pivots']
    if lookback_bars is not None:
        first=seg[max(0,len(seg)-lookback_bars)]['t'];pivots=[p for p in pivots if p['pivot_open_ms']>=first]
    def pick(above):
        subset=[p for p in pivots if (p['price']>price if above else p['price']<price)]
        def geometry(p):
            typ_lbl='swing_high' if p['type']=='H' else 'swing_low'
            role=('overhead_swing_high' if p['type']=='H' else 'overhead_prior_low_role_flip') if above else ('support_swing_low' if p['type']=='L' else 'support_prior_high_role_flip')
            signed=price-p['price']
            return {**p,'pivot_type_label':typ_lbl,'relation':'above_observation' if above else 'below_observation','role_context':role,'signed_price_vs_ref':signed,'signed_pct_vs_ref':100*signed/p['price'],'distance_price':abs(signed),'distance_pct_of_observation':100*abs(signed)/price}
        ordered=sorted(subset,key=lambda p:(abs(p['price']-price),-p['confirmed_close_ms']))
        out=dict(count=len(subset),nearest=geometry(ordered[0]) if ordered else None)
        if reference_count>1:
            unique={}
            for p in ordered:
                unique.setdefault(p['price'],p)
                if len(unique)>=reference_count:break
            out['distinct_references']=[geometry(p) for p in unique.values()]
        return out
    return dict(status='ok',above=pick(True),below=pick(False),at_price_count=sum(p['price']==price for p in pivots),
                observation_close_ms=observation_close_ms,lookback_bars=lookback_bars,k=k,reference_end_close_ms=v['end_close_ms'])
