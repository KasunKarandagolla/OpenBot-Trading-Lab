"""Native, evidence-bound C01/C02 metrics and thin handoff/discovery contracts.

Use the installed canonical helpers; no unqualified CSV parser, no fallback
formulas or alternate venue data. Measurements are descriptive, not trade filters.
"""
from __future__ import annotations

import copy
import math
import re
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import comp01_core as core
import c03_math as cm
import analytical_microstructure as am
from c03_evidence import Evidence, digest
import c03_retained as retained

LANES = ('4h','1h','15m')
BENCHMARKS = ('BTCUSDT','ETHUSDT','SOLUSDT')
REGIME_STATES = ('trend_up','trend_down','range_chop','transition','mixed','unknown')
CHOP_FLAG_STATES = ('yes','no','unknown')
CATALYST_FRESHNESS_STATES = ('fresh','carried_forward','not_checked','unavailable','unknown')
C02_ANTICIPATION_STATUSES = ('populated','limited','empty_unattractive')
C02_HORIZONS = LANES
C02_BOOK_ALIGNMENTS = ('swing','tactical','cross_horizon')
C02_DIRECTIONAL_SCOPES = ('long','short','two_sided','neutral_rotation')
C02_DISPOSITIONS = ('new','retained','revised','suspended','retired','unassessed')
C02_CARRYOVER_DISPOSITIONS = C02_DISPOSITIONS[1:]
C02_SCHEMA_ID = 'openbot-c02-anticipation-v1.0'
_DIGEST_PRIMING_KEYS = {
    'top_movers','top_gainers','top_losers','funding_extremes','funding_tails',
    'oi_outliers','oi_extremes','return_outliers','named_outliers',
    'cohort_top10_movers_up','cohort_top10_movers_down','top5','bottom5',
    'non_coin_symbols','rwa_symbols','missing_eligible','funding_info_errors',
}

def _finite(x):
    return type(x) in (int,float) and math.isfinite(x)

def _closed(rows, lane, cutoff):
    if lane not in LANES: raise ValueError('invalid lane')
    seg=core.closed_bars(rows,cutoff)
    if not seg: return [],'no_closed_bars'
    err=core._window_error(seg,core.IV_MS[lane])
    if err: return [],err
    if cutoff is not None and seg[-1]['ct'] != ((cutoff+1)//core.IV_MS[lane])*core.IV_MS[lane]-1:
        return [],'stale_latest_closed_bar'
    return seg,None

def _dist(vals):
    vals=sorted(v for v in vals if _finite(v))
    def q(p):
        if not vals: return None
        i=p*(len(vals)-1); j=int(i); k=min(j+1,len(vals)-1)
        return vals[j]+(vals[k]-vals[j])*(i-j)
    return {'median':q(.5),'p25':q(.25),'p75':q(.75),'n':len(vals)}

def compute_regime_metrics(rows, *, lane, cutoff_ms=None, window_bars=8, atr_period=14):
    seg,err=_closed(rows,lane,cutoff_ms)
    eff=cm.signed_efficiency(seg,n=window_bars)
    atr=cm.wilder_atr(seg,length=atr_period)
    if err or eff.get('status')!='ok' or atr.get('status')!='ok':
        return {'lane':lane,'status':'insufficient_history' if not err else 'unavailable','reason':err or 'insufficient_contiguous_window','state':'unknown','signed_efficiency':None}
    sub=seg[-window_bars:]
    close0=seg[-window_bars-1]['c']; close1=sub[-1]['c']
    hi=max(b['h'] for b in sub); lo=min(b['l'] for b in sub)
    rng=(hi/lo-1)*100
    # Disjoint prior windows immediately preceding the measured window.
    hist=[]
    for end in range(len(seg)-window_bars,window_bars-1,-window_bars):
        prior=seg[end-window_bars:end]
        hist.append((max(b['h'] for b in prior)/min(b['l'] for b in prior)-1)*100)
    e=eff['signed_efficiency']; av=atr['atr']
    return {'lane':lane,'status':'ok','state':'unknown',
            'state_note':'Not mechanically classified. C01 agent adjudicates directional state and majors agreement from measures.',
            'window_bars':window_bars,'atr_period':atr_period,'atr_method':atr['method'],
            'from_open_ms':sub[0]['t'],'to_close_ms':sub[-1]['ct'],
            'signed_efficiency':e,'abs_efficiency':abs(e) if e is not None else None,
            'net_displacement_pct':(close1/close0-1)*100,'range_pct':rng,
            'range_to_atr':(hi-lo)/av if av>0 else None,
            'range_history_pct':100*(sum(v<rng for v in hist)+.5*sum(v==rng for v in hist))/len(hist) if hist else None,
            'history_window_count':len(hist),'range_low':lo,'range_high':hi}

def compute_candle_flow_proxies(rows, *, window_bars=8, cutoff_ms=None, lane=None):
    seg=core.closed_bars(rows,cutoff_ms)[-window_bars:]
    step=core.IV_MS[lane] if lane is not None else (seg[-1]['ct']-seg[-1]['t']+1 if seg else None)
    # Canonical validation refuses malformed/missing total quote volume; never impute it.
    if not seg or core._window_error(seg,step) or (cutoff_ms is not None and seg[-1]['ct'] != ((cutoff_ms+1)//step)*step-1):
        return {'status':'unavailable','tick_reconciled':False,'taker_buy_share':None,'signed_delta_proxy_quote':None}
    # Quote-only measurement. Never reconstruct quote taker volume from base * close.
    measured=[r for r in seg if _finite(r.get('qv')) and _finite(r.get('tq')) and 0<=r['tq']<=r['qv']]
    q=sum(r['qv'] for r in measured); buy=sum(r['tq'] for r in measured)
    allq=sum(r['qv'] for r in seg if _finite(r.get('qv')) and r['qv']>=0)
    delta=2*buy-q
    return {'status':'bar_approximated' if q>0 else 'unavailable','tick_reconciled':False,
            'window_bars':window_bars,'actual_bars':len(seg),'measured_bars':len(measured),
            'missing_bars':len(seg)-len(measured),'coverage_ratio':len(measured)/len(seg),
            'volume_coverage_ratio':q/allq if allq>0 else None,
            'from_open_ms':seg[0]['t'],'to_close_ms':seg[-1]['ct'],
            'taker_buy_share':buy/q if q>0 else None,'signed_delta_proxy_quote':delta if q>0 else None,
            'signed_delta_proxy_pct':100*delta/q if q>0 else None,
            'coverage_status':'complete' if len(measured)==window_bars and q>0 else ('partial' if q>0 else 'unavailable'),
            'limitations':['Measured quote taker-buy only; missing quote fields are excluded, not inferred from base volume. No tick sequencing or passive absorption proof.']}

def build_benchmark_auction_state(rows, *, symbol, cutoff_ms=None, lane='15m', developing_bars=16, frozen_ref_bars=32):
    seg,err=_closed(rows,lane,cutoff_ms)
    if err:return {'symbol':symbol,'lane':lane,'status':'unavailable','reason':err}
    def vwap(kind):
        out=am.anchored_session_vwap(seg,anchor_kind=kind,cutoff_ms=cutoff_ms)
        return {**out,'fixed_start_evolving_level':True}
    def profile(part,kind,required):
        if len(part)!=required:
            return {'status':'insufficient','profile_kind':kind,'tick_reconciled':False,'poc':None,'vah':None,'val':None}
        return {**am.approximate_volume_profile(part,cutoff_ms=cutoff_ms),'profile_kind':kind,'lane':lane}
    dev=profile(seg[-developing_bars:],'developing_trailing_window',developing_bars)
    frozen=profile(seg[-(developing_bars+frozen_ref_bars):-developing_bars],'frozen_prior_reference',frozen_ref_bars)
    px=seg[-1]['c']
    def loc(pr):
        if pr.get('status')!='bar_approximated':return 'unknown'
        return 'above_vah' if px>pr['vah'] else 'below_val' if px<pr['val'] else 'inside_value_area'
    return {'symbol':symbol,'lane':lane,'status':'ok','last_close':px,'last_close_ms':seg[-1]['ct'],
            'anchored_daily_vwap':vwap('daily_utc'),'anchored_weekly_vwap':vwap('weekly_utc'),
            'developing_value_profile':dev,'frozen_reference_profile':frozen,
            'location_vs_developing_value':loc(dev),'location_vs_frozen_value':loc(frozen),
            'candle_flow_proxy':compute_candle_flow_proxies(seg,cutoff_ms=cutoff_ms,lane=lane),
            'epistemic_note':'Closed-bar facts/proxies; location is not auction acceptance. Trailing profile is not a session profile.'}

def build_reference_population_shape(bars_by_symbol, *, benchmark_bars, turnover_24h, cutoff_ms, lane,
                                     min_turnover_usdt=20_000_000.0, prior_cohort_symbols=None,ref_bars=24,obs_bars=8,
                                     eligible_symbols=None):
    if not _finite(min_turnover_usdt) or min_turnover_usdt<0:raise ValueError('invalid reference turnover')
    if type(ref_bars) is not int or type(obs_bars) is not int or ref_bars<obs_bars or obs_bars<1:raise ValueError('invalid population windows')
    eligible=sorted(set(eligible_symbols if eligible_symbols is not None else bars_by_symbol))
    known=[s for s in eligible if _finite(turnover_24h.get(s)) and turnover_24h[s]>=0]
    cohort=[s for s in known if turnover_24h[s]>=min_turnover_usdt]
    btc,_=_closed(benchmark_bars,lane,cutoff_ms)
    top=set(sorted(known,key=lambda s:(-turnover_24h[s],s))[:50])
    groups={'reference':cohort,'top50':[s for s in cohort if s in top],'midcaps':[s for s in cohort if s not in top]}
    if prior_cohort_symbols is not None:groups['matched_prior']=[s for s in cohort if s in prior_cohort_symbols]
    keys=('held_break_hi','held_break_lo','boundary_prox_hi','boundary_prox_lo','compressed_coils_abv_vwap','compressed_coils_blw_vwap','failed_or_reversing_hi','failed_or_reversing_lo')
    metrics={}
    def rng(rs):return max(b['h'] for b in rs)/min(b['l'] for b in rs)-1
    for symbol in cohort:
        seg,err=_closed(bars_by_symbol.get(symbol,[]),lane,cutoff_ms)
        if err or len(seg)<max(ref_bars+obs_bars,2*obs_bars):continue
        chron=cm.frozen_range_chronology(seg,ref_bars=ref_bars,obs_bars=obs_bars,cutoff_ms=cutoff_ms)
        if chron.get('status')!='ok':continue
        obs=seg[-obs_bars:]; px=obs[-1]['c']; ret=(px/seg[-obs_bars-1]['c']-1)*100
        m={'ret':ret,'qv':chron.get('obs_vs_ref_qv_ratio'),'relative':None,'corr':None,'beta':None,
           'range_to_atr':None,'range_history_pct':None,'range_ratio_to_ref_median':None,'coil':False,'counts':dict.fromkeys(keys,False)}
        if symbol not in ('BTCUSDT','BTC_USDT','BTC') and len(btc)>obs_bars and [b['t'] for b in btc[-obs_bars-1:]]==[b['t'] for b in seg[-obs_bars-1:]]:
            m['relative']=ret-(btc[-1]['c']/btc[-obs_bars-1]['c']-1)*100
            cb=cm.pearson_aligned(seg,btc,32,cutoff_ms=cutoff_ms)
            if cb.get('status')=='ok':m['corr']=cb.get('corr');m['beta']=cb.get('beta')
        hi,lo=chron['ref_high'],chron['ref_low']
        trailing_hi=next((i for i,b in enumerate(reversed(obs)) if b['c']<=hi),len(obs))
        trailing_lo=next((i for i,b in enumerate(reversed(obs)) if b['c']>=lo),len(obs))
        c=m['counts'];c['held_break_hi']=trailing_hi>=3;c['held_break_lo']=trailing_lo>=3
        c['failed_or_reversing_hi']=any(b['h']>hi for b in obs) and px<=hi
        c['failed_or_reversing_lo']=any(b['l']<lo for b in obs) and px>=lo
        atr=cm.wilder_atr(seg,cutoff_ms=cutoff_ms).get('atr')
        if _finite(atr) and atr>0:
            c['boundary_prox_hi']=0<=hi-px<=1.5*atr
            c['boundary_prox_lo']=0<=px-lo<=1.5*atr
            m['range_to_atr']=(max(b['h'] for b in obs)-min(b['l'] for b in obs))/atr
        # Prior-only disjoint windows: robust to a single spike. A uniformly quiet
        # market need not meet the compression ratio; history/ATR remain visible.
        observed=rng(obs)
        baseline=[rng(seg[end-obs_bars:end]) for end in range(len(seg)-obs_bars, len(seg)-obs_bars-ref_bars+obs_bars-1,-obs_bars)]
        hist=[rng(seg[end-obs_bars:end]) for end in range(len(seg)-obs_bars,obs_bars-1,-obs_bars)]
        median=_dist(baseline)['median']
        if median is not None and median>0:m['range_ratio_to_ref_median']=observed/median
        if hist:m['range_history_pct']=100*(sum(v<observed for v in hist)+.5*sum(v==observed for v in hist))/len(hist)
        vv=core.vwap(seg,method='quote_base',last_n=32,cutoff_ms=cutoff_ms).get('vwap')
        if _finite(m['range_ratio_to_ref_median']) and m['range_ratio_to_ref_median']<=.75 and _finite(vv):
            c['compressed_coils_abv_vwap' if px>=vv else 'compressed_coils_blw_vwap']=True
            m['coil']=True
        metrics[symbol]=m
    def stats(syms):
        ms=[metrics[s] for s in syms if s in metrics]
        relative=[m['relative'] for m in ms if _finite(m['relative'])]
        def dist(k):return _dist([m[k] for m in ms])
        return {'requested_count':len(syms),'evaluated_count':len(ms),'unevaluable_count':len(syms)-len(ms),
                'advancing_count':sum(m['ret']>0 for m in ms),'non_exclusive_observations':{k:sum(m['counts'][k] for m in ms) for k in keys},
                'qv_ratio_all':dist('qv'),'qv_ratio_coils':_dist([m['qv'] for m in ms if m['coil']]),
                'obs_range_to_atr':dist('range_to_atr'),'obs_range_history_pct':dist('range_history_pct'),
                'obs_range_ratio_to_ref_median':dist('range_ratio_to_ref_median'),
                'dependency_summary':{'btc_relative_return_pct':_dist(relative),'return_dispersion_pct':dist('ret'),
                'btc_correlation':dist('corr'),'btc_beta':dist('beta'),
                'pct_outperforming_btc':100*sum(r>0 for r in relative)/len(relative) if relative else None}}
    by={k:stats(v) for k,v in groups.items()}
    return {'lane':lane,'status':'ok' if by['reference']['evaluated_count'] else 'insufficient',
            'cohort_name':'High-Turnover Reference Cohort','cohort_is_eligibility_gate':False,
            'min_turnover_usdt_config':min_turnover_usdt,'full_eligible_count':len(eligible),
            'turnover_unknown_count':len(eligible)-len(known),'reference_cohort_count':len(cohort),
            'matched_prior_cohort_count':len(groups['matched_prior']) if 'matched_prior' in groups else None,
            'windows':{'ref_bars':ref_bars,'obs_bars':obs_bars,'correlation_intervals':32,'qv_ratio':'mean observation / mean frozen reference'},
            'bucket_conventions':'Descriptive only; trailing >=3 outside closes; near-edge <=1.5 Wilder ATR; compression obs/median disjoint frozen-reference range <=0.75; range/ATR and prior-only range percentile also shown, including sustained quiet; overlapping groups, not classifications of tradability.',
            **by['reference'],'segments':{k:v for k,v in by.items() if k!='reference'}}

def sanitize_digest_for_c02(
    digest: dict[str, Any],
    *,
    systemic_event_symbols: set[str] | None = None,
) -> dict[str, Any]:
    """Strip unnecessary altcoin candidate priming from C02-facing digest view (C01-R7).

    Full named source records remain untouched in authorized C03 artifacts.
    Permits named instruments only when explicitly tagged in `systemic_event_symbols`.
    """
    allowed = {'BTCUSDT','ETHUSDT','SOLUSDT','BTC_USDT','ETH_USDT','SOL_USDT'} | {s.upper() for s in (systemic_event_symbols or set())}
    clean = copy.deepcopy(digest)

    def _scrub(obj: Any) -> Any:
        if isinstance(obj, dict):
            out = {}
            # Actual C01 digest uses positional tables, including positioning rows.
            cols = obj.get('columns')
            if isinstance(cols, list) and 'symbol' in cols and isinstance(obj.get('rows'), list):
                i = cols.index('symbol')
                def row_symbol(row):
                    return row.get('symbol') if isinstance(row,dict) else row[i] if isinstance(row,list) and len(row)>i else None
                kept=[row for row in obj['rows'] if str(row_symbol(row)).upper() in allowed]
                obj = dict(obj, rows=kept, omitted_nonbenchmark_rows_count=len(obj['rows'])-len(kept))
            for k, v in obj.items():
                if k in _DIGEST_PRIMING_KEYS:
                    if isinstance(v, list):
                        kept = [
                            item for item in v
                            if (isinstance(item, dict) and str(item.get('symbol', '')).upper() in allowed)
                            or (isinstance(item, str) and item.upper() in allowed)
                        ]
                        out[f'{k}_count'] = len(v)
                        if kept:
                            out[f'{k}_systemic_exceptions'] = kept
                    elif isinstance(v, dict):
                        kept = {sym: val for sym, val in v.items() if str(sym).upper() in allowed}
                        out[f'{k}_count'] = len(v)
                        if kept:
                            out[f'{k}_systemic_exceptions'] = kept
                    else:
                        out[f'{k}_omitted_for_c02'] = True
                else:
                    out[k] = _scrub(v)
            return out
        if isinstance(obj, list):
            return [_scrub(x) for x in obj]
        return obj

    scrubbed = _scrub(clean)
    scrubbed['_c02_digest_sanitized'] = True
    scrubbed['_c02_priming_policy'] = 'Named altcoin candidate lists omitted from C02-facing view; full records retained for C03.'
    return scrubbed



def format_catalyst_freshness(status,*,verified_utc=None,cutoff_ms=None,upcoming_event=None,event_time_ms=None):
    if status not in CATALYST_FRESHNESS_STATES:raise ValueError('invalid catalyst freshness status')
    age=None
    if verified_utc is not None:
        dt=datetime.fromisoformat(verified_utc.replace('Z','+00:00'))
        if dt.tzinfo is None:raise ValueError('verification time requires timezone')
        tm=int(dt.timestamp()*1000)
        if cutoff_ms is not None:
            if tm>cutoff_ms:raise ValueError('verification time after assessment clock')
            age=(cutoff_ms-tm)/3600000
    if status in ('fresh','carried_forward') and verified_utc is None:status='unknown'
    passed=event_time_ms is not None and cutoff_ms is not None and event_time_ms<=cutoff_ms
    return {'status':status,'verified_utc':verified_utc,'age_hours':age,'as_of_ms':cutoff_ms,
            'upcoming_event':None if passed else upcoming_event,'event_time_ms':event_time_ms,
            'past_event_unverified':upcoming_event if passed else None}

def _text(v):return isinstance(v,str) and bool(v.strip())
def _sha(v):return isinstance(v,str) and re.fullmatch('[a-f0-9]{64}',v) is not None

def validate_c02_anticipation(payload,*,source_run_id=None,cutoff_ms=None,context_sha256=None,context=None,prior=None):
    errors=[]
    if not isinstance(payload,dict):return {'valid':False,'errors':['payload must be object']}
    if payload.get('schema')!=C02_SCHEMA_ID:errors.append('invalid schema')
    if not _text(payload.get('source_run_id')) or type(payload.get('cutoff_ms')) is not int or not _sha(payload.get('context_digest_sha256')):errors.append('invalid source run/cutoff/context digest')
    for k,v in [('source_run_id',source_run_id),('cutoff_ms',cutoff_ms),('context_digest_sha256',context_sha256)]:
        if v is not None and payload.get(k)!=v:errors.append(k+' does not match owner binding')
    st=payload.get('anticipation_status'); lenses=payload.get('lenses')
    if not isinstance(lenses,list):errors.append('lenses must be list');lenses=[]
    if st not in C02_ANTICIPATION_STATUSES:errors.append('invalid anticipation_status')
    if st=='populated' and not any(isinstance(l,dict) and l.get('lifecycle_disposition') in ('new','retained','revised') for l in lenses):errors.append('populated requires active lenses')
    if st=='empty_unattractive' and lenses:errors.append('empty result cannot carry lenses')
    if st in ('limited','empty_unattractive') and not _text(payload.get('status_rationale')):errors.append('limited/empty requires rationale')
    seen=set(); prior_ids={r['lens_id'] for r in (prior or {}).get('lenses',[]) if isinstance(r,dict) and _text(r.get('lens_id')) and r.get('lifecycle_disposition')!='retired'} | {r['lens_id'] for r in (prior or {}).get('carryover_revalidations',[]) if isinstance(r,dict) and _text(r.get('lens_id')) and r.get('disposition')!='retired'}
    for i,l in enumerate(lenses):
        if not isinstance(l,dict):errors.append(f'lens {i} must be object');continue
        lid=l.get('lens_id')
        if not _text(lid) or lid in seen:errors.append(f'lens {i}: missing/duplicate ID')
        else:seen.add(lid)
        for field,allowed in [('structural_horizon',C02_HORIZONS),('book_alignment',C02_BOOK_ALIGNMENTS),('directional_scope',C02_DIRECTIONAL_SCOPES),('lifecycle_disposition',C02_DISPOSITIONS)]:
            if l.get(field) not in allowed:errors.append(f'lens {i}: invalid {field}')
        if prior is not None and l.get('lifecycle_disposition') in ('retained','revised') and l.get('predecessor_id',lid) not in prior_ids:errors.append(f'lens {i}: unknown predecessor')
        for f in ('thesis','target_behavior','closest_look_alike','falsifier'):
            if not _text(l.get(f)):errors.append(f'lens {i}: invalid {f}')
        for field in ('discovery_method','contradictory_evidence','uncertainty'):
            if field in l and not _text(l[field]):errors.append(f'lens {i}: invalid {field}')
        hypotheses = l.get('anticipatory_hypotheses', [])
        if not isinstance(hypotheses, list):
            errors.append(f'lens {i}: anticipatory_hypotheses must be a list')
        else:
            for hypothesis in hypotheses:
                result = validate_anticipatory_hypothesis(hypothesis, cutoff_ms=payload.get('cutoff_ms'))
                errors.extend(f'lens {i}: {error}' for error in result['errors'])
        refs=l.get('c01_evidence_refs')
        if not isinstance(refs,list) or not refs or not all(_text(r) for r in refs):errors.append(f'lens {i}: evidence references required')
        elif context is not None:
            for r in refs:
                # JSON pointer within the exact owner-bound C01 context, not arbitrary path.
                try:
                    if not r.startswith(('/benchmark_auction/','/benchmark_regimes/','/population_shape/','/full_crypto_breadth/','/benchmark_collector/')):raise ValueError()
                    value=context
                    for k in r[1:].split('/'):
                        k=k.replace('~1','/').replace('~0','~')
                        value=value[int(k)] if isinstance(value,list) and k.isdigit() else value[k]
                    if value is None:raise ValueError()
                except (KeyError,IndexError,ValueError,TypeError):errors.append(f'lens {i}: unresolved C01 pointer {r}')
    carry=payload.get('carryover_revalidations',[])
    if not isinstance(carry,list):errors.append('carryovers must be list')
    else:
        ids=set()
        for item in carry:
            if not isinstance(item,dict) or not _text(item.get('lens_id')) or not _text(item.get('reason')) or item.get('disposition') not in C02_CARRYOVER_DISPOSITIONS:errors.append('invalid carryover');continue
            lid=item['lens_id']
            if lid in ids or lid in seen or lid in {l.get('predecessor_id') for l in lenses if isinstance(l,dict)} or (prior is not None and lid not in prior_ids):errors.append('duplicate or unknown carryover lens')
            ids.add(lid)
        if prior is not None and prior_ids-(ids|{l.get('predecessor_id',l.get('lens_id')) for l in lenses if isinstance(l,dict)}):errors.append('prior lenses require explicit disposition, including unassessed')
    return {'valid':not errors,'errors':errors,'lens_count':len(lenses),'anticipation_status':st}

def render_c02_output_md(payload):
    result=validate_c02_anticipation(payload)
    if not result['valid']:raise ValueError('; '.join(result['errors']))
    lines=[f"# C02 Independent Structural Anticipation (`{payload['source_run_id']}`)",
           f"- Cutoff: {payload['cutoff_ms']} | Status: {payload['anticipation_status']}"]
    if payload.get('status_rationale'):lines.append('- Rationale: '+payload['status_rationale'])
    for l in payload['lenses']:
        lines.extend(['',f"## {l['structural_horizon']} | {l['book_alignment']} | {l['directional_scope']} | {l['lens_id']} ({l['lifecycle_disposition']})"]+
                     [f"- {k}: {l[k]}" for k in ('thesis','target_behavior','closest_look_alike','falsifier','discovery_method','contradictory_evidence','uncertainty') if k in l]+['- C01: '+', '.join(l['c01_evidence_refs'])])
    if payload.get('carryover_revalidations'):
        lines.extend(['','## Carryover revalidations']+[f"- {i['lens_id']}: {i['disposition']} — {i['reason']}" for i in payload['carryover_revalidations']])
    return '\n'.join(lines)+'\n'

def discovery_scope(evidence):
    # Preserve authorized crypto and separately typed crypto RWA per existing C03 scope.
    return [s for s in evidence.symbols if evidence.metadata.get(s,{}).get('contract_type') != 'INDEX'
            and evidence.metadata.get(s,{}).get('underlyingType') != 'INDEX'] or list(evidence.symbols)

def comparative_discovery_policy(config, mode):
    """Resolve the owner setting against the actual acquisition scope."""
    if config.get('sync_scope') == 'targeted':
        return {'required': False, 'reason': 'targeted_scope'}
    requested = config.get('comparative_discovery_required')
    reason = config.get('comparative_discovery_bypass_reason')
    if mode != 'live_closed' and requested is not True:
        return {'required': False, 'reason': 'historical_compatibility'}
    if requested is False and _text(reason):
        return {'required': False, 'reason': 'owner_exception', 'owner_reason': reason.strip()}
    return {'required': True, 'reason': ('explicit_enabled' if requested is True else
                                        'missing_bypass_reason' if requested is False else 'full_universe_default')}


def validate_c03_independent_discovery(record, *, evidence=None, store=None, comparative_required=False):
    errors=[]; checked={}; comparative=None
    if not isinstance(record,dict):return {'valid':False,'errors':['independent discovery record required']}
    st=record.get('status')
    if st=='exception':
        if not _text(record.get('exception_reason')):errors.append('exception reason required')
        if record.get('evidence_handles') not in (None,[]):errors.append('exception must not claim verified coverage handles; include partial findings in ordinary report evidence')
        return {'valid':not errors,'errors':errors,'status':st,'coverage_verified':False}
    if st!='completed':errors.append('invalid discovery status')
    handles=record.get('evidence_handles')
    if not isinstance(handles,list) or not handles or not all(isinstance(h,str) and re.fullmatch('[a-f0-9]{32}',h) for h in handles):errors.append('native result handles required');handles=[]
    if not _text(record.get('method_or_query')) or not isinstance(record.get('material_findings'),list):errors.append('method and material_findings required')
    if record.get('requires_docker_or_basis') is True:errors.append('native coverage cannot depend on Docker/Basis')
    if evidence is not None and store is not None:
        expected=set(discovery_scope(evidence))
        for h in handles:
            try:
                ob=store.load(h); pv=ob['provenance']
                if pv.get('tool') not in ('batch_measure','opportunity_discovery') or pv.get('market')!='futures' or pv.get('run_id')!=evidence.run_id or pv.get('cutoff_ms')!=evidence.cutoff or pv.get('manifest_sha256')!=evidence.manifest_sha:raise ValueError('not a current native futures discovery result')
                rows=ob['rows']
                if not rows or any(r.get('lane') not in LANES or r.get('market')!='futures' for r in rows):raise ValueError('invalid lane/market')
                lanes = LANES if pv['tool']=='opportunity_discovery' else (rows[0]['lane'],)
                if any(r['lane'] not in lanes for r in rows):raise ValueError('invalid lane/market')
                for lane in lanes:
                    lane_rows=[r for r in rows if r['lane']==lane]
                    syms=[r['symbol'] for r in lane_rows]
                    if len(set(syms))!=len(syms) or not expected<=set(syms) or not set(syms)<=set(evidence.symbols):raise ValueError('incomplete authorized population')
                    evaluated={r['symbol'] for r in lane_rows if r['symbol'] in expected and r['status']=='evaluated'}
                    if lane not in checked:checked[lane]={'requested':len(expected),'evaluated_symbols':set(),'handles':[]}
                    checked[lane]['evaluated_symbols'].update(evaluated);checked[lane]['handles'].append(h)
                if pv['tool']=='opportunity_discovery':
                    if comparative is not None:raise ValueError('only one comparative population result is allowed')
                    if evidence.mode=='strict_asof' and pv.get('mode')!='strict_asof':raise ValueError('ranking is not strict historical evidence')
                    comparative={'handle':h, **pv['discovery']}
            except (OSError,ValueError,KeyError,IndexError,TypeError) as exc:errors.append(f'{h}: {exc}')
        for lane in LANES:
            if lane not in checked or not checked[lane]['evaluated_symbols']:errors.append(f'{lane}: no verified native full-scope result with evaluated rows')
    if comparative_required and comparative is None:
        errors.append('completed discovery requires the current opportunity_discovery handle')
    coverage={l:{'requested':v['requested'],'evaluated':len(v['evaluated_symbols']),'unevaluable':v['requested']-len(v['evaluated_symbols']),'handles':v['handles']} for l,v in checked.items()}
    audit={'valid':not errors,'errors':errors,'status':st,'coverage_verified':evidence is not None and store is not None and not errors,'coverage':coverage,'scope_note':'Authorized futures scope only; INDEX-only scope, if present, is not crypto breadth.','findings_count':len(record.get('material_findings') or []),'comparative_population':comparative}
    decisions=record.get('comparative_decisions')
    if audit['valid'] and evidence is not None and store is not None and (decisions is not None or comparative is not None):
        from opportunity_discovery import validate_comparison
        try:
            audit['comparative_decisions']=validate_comparison(
                decisions,symbols=set(discovery_scope(evidence)),load=store.load,
                run_id=evidence.run_id,cutoff_ms=evidence.cutoff,manifest_sha256=evidence.manifest_sha,
                mode=evidence.mode,
            )
            if not audit['comparative_decisions'] and not _text(record.get('no_investigation_reason')):
                raise ValueError('empty comparison requires no_investigation_reason')
            shortlist = record.get('shortlisted_symbols')
            if shortlist is not None:
                compared = {item['symbol'] for item in audit['comparative_decisions']}
                if (not isinstance(shortlist, list) or len(shortlist) > 48 or
                        any(not isinstance(symbol, str) for symbol in shortlist) or len(set(shortlist)) != len(shortlist)):
                    raise ValueError('shortlisted_symbols must list up to 48 distinct material leads')
                missing = set(shortlist) - compared
                if missing:
                    raise ValueError(f"shortlisted leads missing comparative disposition: {', '.join(sorted(missing))}")
                audit['shortlisted_symbols'] = sorted(shortlist)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(str(exc))
            audit.update(valid=False, coverage_verified=False)
    return audit

def build_c01_v131_context_bundle(evidence_dir,manifest,*,cutoff_ms,receipt=None,expected_run_id=None,prior_cohort_symbols=None,min_turnover_usdt=20_000_000.0,benchmarks=BENCHMARKS,sync_scope=None,structural_index_enabled=True):
    # Manifest must be the real receipt-bound path; use Evidence's canonical root, hashes, timestamp and scope checks.
    ev=manifest if isinstance(manifest,Evidence) else Evidence(manifest,receipt=receipt,expected_run_id=expected_run_id)
    if ev.cutoff!=cutoff_ms:raise ValueError('context cutoff mismatch')
    pure=[s for s in ev.symbols if ev.metadata.get(s,{}).get('contract_type')=='COIN' or
          (ev.metadata.get(s,{}).get('contract_type') is None and ev.metadata.get(s,{}).get('underlyingType')=='COIN')]
    all_bars={l:{} for l in LANES}
    for l in LANES:
        for s in set(pure)| (set(benchmarks)&set(ev.symbols)):
            rec=ev.get(s,l)
            if rec['status']=='evaluated':all_bars[l][s]=rec['rows']
    # Use a single consistent closed-bar turnover basis, finest available exact 24h window.
    # Scope/coverage explicitly include symbols with no usable turnover.
    turnover={}; basis_counts={}
    for s in pure:
        for l,n in [('15m',96),('1h',24),('4h',6)]:
            rows=all_bars[l].get(s,[])
            if len(rows)>=n and all(_finite(r.get('qv')) and r['qv']>=0 for r in rows[-n:]):
                turnover[s]=sum(r['qv'] for r in rows[-n:]);basis_counts[l]=basis_counts.get(l,0)+1;break
    auction={}; regimes={}
    for s in benchmarks:
        auction[s]={};regimes[s]={}
        for l in LANES:
            rows=all_bars[l].get(s,[])
            auction[s][l]=build_benchmark_auction_state(rows,symbol=s,lane=l,cutoff_ms=cutoff_ms)
            regimes[s][l]=compute_regime_metrics(rows,lane=l,cutoff_ms=cutoff_ms)
    if sync_scope=='targeted':prior_cohort_symbols=None
    population={l:build_reference_population_shape(all_bars[l],benchmark_bars=all_bars[l].get('BTCUSDT',[]),turnover_24h=turnover,
                cutoff_ms=cutoff_ms,lane=l,min_turnover_usdt=min_turnover_usdt,prior_cohort_symbols=prior_cohort_symbols,eligible_symbols=pure) for l in LANES}
    broad={}
    for l in LANES:
        returns={s:100*(rs[-1]['c']/rs[-9]['c']-1) for s,rs in all_bars[l].items() if s in pure and len(rs)>=9}
        leaders=set(sorted(turnover,key=lambda s:(-turnover[s],s))[:50])
        high_turnover=[v for s,v in returns.items() if s in leaders]
        other=[v for s,v in returns.items() if s in turnover and s not in leaders]
        eight_bar_qv={s:sum(r['qv'] for r in rs[-8:]) for s,rs in all_bars[l].items() if s in returns}
        total=sum(eight_bar_qv.values())
        broad[l]={'requested':len(pure),'evaluated':len(returns),'advancing':sum(v>0 for v in returns.values()),
                  'declining':sum(v<0 for v in returns.values()),'flat':sum(v==0 for v in returns.values()),'intervals':8,
                  'return_distribution_pct':_dist(list(returns.values())),
                  'turnover_leaders_return_pct':_dist(high_turnover),'other_known_turnover_return_pct':_dist(other),
                  'top_ten_observed_quote_volume_share':sum(sorted(eight_bar_qv.values(), reverse=True)[:10])/total if total>0 else None}
    raw,st,_=retained.read_entry(ev.obj.get('document_entries',{}).get('analysis/c01_digest.json'),cutoff_ms,ev.mode)
    san=sanitize_digest_for_c02(raw) if st=='evaluated' and isinstance(raw,dict) else None
    scope_breakdown=dict(coin_pure=len(pure),coin_rwa=0,index=0,other=0)
    for symbol in set(ev.symbols)-set(pure):
        typ=ev.metadata.get(symbol,{}).get('contract_type') or ev.metadata.get(symbol,{}).get('underlyingType')
        scope_breakdown[{'COIN_RWA':'coin_rwa','INDEX':'index'}.get(typ,'other')]+=1
    result={'schema':'openbot-c01-v131-context-v1.0','source_run_id':ev.run_id,'manifest_sha256':ev.manifest_sha,'cutoff_ms':cutoff_ms,
            'evidence_mode':ev.mode,'sync_scope':sync_scope,'status':'measured' if any(p['evaluated_count'] for p in population.values()) else 'limited',
            'benchmark_auction':auction,'benchmark_regimes':regimes,'population_shape':population,
            'full_crypto_breadth':broad,'breadth_scope_note':'Only the manifest-authorized crypto-pure population; targeted scopes are not whole-market breadth.','authorized_scope_count':len(ev.symbols),'crypto_pure_count':len(pure),
            'turnover_basis':'sum quote volume of latest contiguous closed 24h lane window; lane endpoint varies; not depth/tradability',
            'turnover_endpoint_ms_by_lane':{l:((cutoff_ms+1)//core.IV_MS[l])*core.IV_MS[l]-1 for l in LANES},'turnover_lane_counts':basis_counts,'turnover_unknown_count':len(pure)-len(turnover),
            'scope_breakdown':scope_breakdown,'catalyst_freshness_note':'Separate owner seal-time stamp; not part of frozen price/auction context.',
            'has_sanitized_c02_digest':san is not None}
    structural_index = None
    if structural_index_enabled:
        import structural_evidence as _se
        bars_by_sym = {s: {} for s in ev.symbols}
        availability = {}
        for l in LANES:
            for s in ev.symbols:
                rec = ev.get(s, l)
                if rec['status'] == 'evaluated':
                    bars_by_sym[s][l] = rec['rows']
                    availability[(s, l)] = rec.get('available_ms')
        top_set = set(sorted(turnover, key=lambda s: (-turnover[s], s))[:50])
        structural_index = _se.build_structural_index(
            bars_by_sym,
            cutoff_ms=cutoff_ms,
            lanes=tuple(LANES),
            market='futures',
            source_sha256=ev.manifest_sha,
            availability_by_symbol_lane=availability,
            top_symbols=top_set,
        )
        result['structural_breadth'] = structural_index['breadth']
        result['structural_index_meta'] = {
            'schema': structural_index['schema'],
            'definition_version': structural_index['definition_version'],
            'cache_identity': structural_index['cache_identity'],
            'symbol_count': structural_index['symbol_count'],
            'compute_elapsed_ms': structural_index['compute_elapsed_ms'],
        }
    return {'context_bundle':result,'sanitized_digest':san,'reference_cohort_symbols':sorted(s for s,v in turnover.items() if v>=min_turnover_usdt),'structural_index':structural_index}

def render_c01_context_md(bundle):
    # Keep the Markdown concise; exact per-lane measurements are in the pinned JSON.
    lines=['<!-- c01-v131-context:start -->','## Regime, auction and reference population measurements (advisory)',
           f"- Source cutoff: {bundle['cutoff_ms']}; scope: {bundle.get('sync_scope')}; status: {bundle['status']}; population: {bundle.get('scope_breakdown')}; exact evidence: owner/c01_v131_context.json."]
    def val(x):
        return format(x,'.5g') if _finite(x) else 'unknown'
    for symbol,lanes in bundle.get('benchmark_regimes',{}).items():
        for lane,reg in lanes.items():
            a=bundle['benchmark_auction'][symbol][lane]
            profile=a.get('frozen_reference_profile',{})
            flow=a.get('candle_flow_proxy',{})
            lines.append(f"- {symbol} {lane}: signed efficiency {val(reg.get('signed_efficiency'))}; range/ATR {val(reg.get('range_to_atr'))}; last close {val(a.get('last_close'))}; daily/weekly anchored VWAP {val(a.get('anchored_daily_vwap',{}).get('vwap'))}/{val(a.get('anchored_weekly_vwap',{}).get('vwap'))}; frozen bar-profile VAL/POC/VAH {val(profile.get('val'))}/{val(profile.get('poc'))}/{val(profile.get('vah'))}; value location developing/frozen {a.get('location_vs_developing_value','unknown')}/{a.get('location_vs_frozen_value','unknown')}; quote taker-buy share {val(flow.get('taker_buy_share'))} ({flow.get('coverage_status','unknown')}).")
    for l,v in bundle.get('population_shape',{}).items():
        q=v['qv_ratio_all']; c=v['qv_ratio_coils']
        lines.append(f"- {l}: reference {v['evaluated_count']}/{v['reference_cohort_count']} evaluated; full crypto {bundle['full_crypto_breadth'][l]}; quote ratios median/IQR/n all {q}, coils {c}; range/ATR {v['obs_range_to_atr']}; historical range pct {v['obs_range_history_pct']}; non-exclusive shape {v['non_exclusive_observations']}.")
    lines.extend(['- Auction/regime measurements by benchmark and lane are in the pinned JSON; no automated directional permission.','<!-- c01-v131-context:end -->'])
    return '\n'.join(lines)+'\n'


C02_LENS_DISPOSITIONS = frozenset((
    'investigated_supported',
    'investigated_challenged',
    'not_relevant',
    'subsumed',
    'deferred_evidence_unavailable',
))


def compute_session_contextual_baseline(rows, *, cutoff_ms=None, lane='1h', min_samples=6):
    """Compute UTC-hour and weekend contextual volume/range baselines (Blueprint §4.1).
    Strictly contextual: applies NO mechanical weekend discount.
    """
    from datetime import datetime, timezone
    closed, err = _closed(rows, lane, cutoff_ms)
    if err or not closed:
        return {'status': 'unavailable', 'reason': err or 'no_closed_bars', 'mechanical_discount_applied': False}
    last = closed[-1]
    last_ts = int(last.get('ct') or last.get('close_ms') or last.get('t') or last.get('open_ms') or 0)
    dt_last = datetime.fromtimestamp(last_ts / 1000.0, tz=timezone.utc)
    is_weekend = dt_last.weekday() >= 5
    utc_hour = dt_last.hour

    def _bar_qv(b):
        v = b.get('qv') if b.get('qv') is not None else b.get('quote_volume')
        if v is None and b.get('v') is not None and b.get('c') is not None:
            v = float(b['v']) * float(b['c'])
        return float(v) if v is not None and _finite(v) else None

    def _bar_rng(b):
        lo = b.get('l')
        hi = b.get('h')
        if lo is not None and hi is not None and _finite(lo) and _finite(hi) and float(lo) > 0:
            return (float(hi) - float(lo)) / float(lo)
        return None

    hist = closed[:-1]
    all_qv, wk_qv, hr_qv = [], [], []
    all_rng, wk_rng, hr_rng = [], [], []
    for b in hist:
        ts = int(b.get('ct') or b.get('close_ms') or b.get('t') or b.get('open_ms') or 0)
        dt = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
        qv = _bar_qv(b)
        rg = _bar_rng(b)
        if qv is not None:
            all_qv.append(qv)
            if (dt.weekday() >= 5) == is_weekend:
                wk_qv.append(qv)
            if dt.hour == utc_hour:
                hr_qv.append(qv)
        if rg is not None:
            all_rng.append(rg)
            if (dt.weekday() >= 5) == is_weekend:
                wk_rng.append(rg)
            if dt.hour == utc_hour:
                hr_rng.append(rg)

    cur_qv = _bar_qv(last)
    cur_rng = _bar_rng(last)

    def _cohort(vals, cur):
        if len(vals) < min_samples:
            return {'status': 'insufficient_samples', 'sample_count': len(vals), 'median': None, 'ratio_to_median': None}
        d = _dist(vals)
        med = d.get('median') or d.get('p50')
        ratio = round(cur / med, 4) if (cur is not None and med and med > 0) else None
        return {'status': 'evaluated', 'sample_count': len(vals), 'distribution': d, 'ratio_to_median': ratio}

    return {
        'status': 'evaluated' if all_qv else 'insufficient_samples',
        'lane': lane,
        'utc_hour': utc_hour,
        'is_weekend': is_weekend,
        'session_context': 'weekend_utc' if is_weekend else 'weekday_utc',
        'mechanical_discount_applied': False,
        'volume_baselines': {
            'all_history': _cohort(all_qv, cur_qv),
            'day_type_matched': _cohort(wk_qv, cur_qv),
            'utc_hour_matched': _cohort(hr_qv, cur_qv),
        },
        'range_baselines': {
            'all_history': _cohort(all_rng, cur_rng),
            'day_type_matched': _cohort(wk_rng, cur_rng),
            'utc_hour_matched': _cohort(hr_rng, cur_rng),
        },
        'note': 'Contextual baseline only; weekend/hour context informs interpretation without mechanical discounting.',
    }


def enrich_benchmark_with_basis(native_benchmark, *, fetcher=None, question=None, symbols=('BTCUSDT', 'ETHUSDT')):
    """Affirmative selective C01 benchmark enrichment hook (Blueprint §3.3 & §4.1).
    Fail-open: native_benchmark is always preserved even when Basis is unavailable.
    """
    out = dict(native_benchmark) if isinstance(native_benchmark, dict) else {'native': native_benchmark}
    if fetcher is None or not question:
        out['specialist_enrichment'] = {
            'status': 'not_requested',
            'native_intact': True,
            'question': question,
        }
        return out
    try:
        res = fetcher(list(symbols), question)
        out['specialist_enrichment'] = {
            'status': 'enriched' if isinstance(res, dict) and res.get('status') in ('evaluated', 'qualified', 'ok', 'complete_reconciled') else 'partial_or_unavailable',
            'native_intact': True,
            'question': question,
            'symbols': list(symbols),
            'result': res,
        }
    except Exception as exc:
        out['specialist_enrichment'] = {
            'status': 'unavailable_fail_open',
            'native_intact': True,
            'question': question,
            'symbols': list(symbols),
            'safe_reason': f'{type(exc).__name__}: {str(exc)[:180]}',
        }
    return out


def validate_c02_lens_dispositions(lenses, dispositions):
    """Validate lightweight C03 dispositions for material C02 lenses (Blueprint §4.2).
    Basis outage never censors a C02 lens; subsumed lenses must reference the covering investigation.
    """
    lens_ids = [l.get('lens_id') or l.get('id') for l in (lenses or []) if isinstance(l, dict) and (l.get('lens_id') or l.get('id'))]
    disp_map = {}
    for d in (dispositions or []):
        if not isinstance(d, dict):
            raise ValueError('lens disposition must be object')
        lid = d.get('lens_id')
        disp = d.get('disposition')
        if not _text(lid) or lid not in lens_ids or lid in disp_map:
            raise ValueError('lens disposition requires a unique known lens_id')
        if disp not in C02_LENS_DISPOSITIONS:
            raise ValueError(f'invalid C02 lens disposition: {disp!r}')
        if disp == 'subsumed' and not _text(d.get('referenced_investigation')):
            raise ValueError(f'subsumed lens {lid} must cite referenced_investigation')
        disp_map[lid] = d
    missing = [lid for lid in lens_ids if lid not in disp_map]
    return {
        'valid': not missing,
        'total_lenses': len(lens_ids),
        'accounted': len(lens_ids) - len(missing),
        'missing_lens_ids': missing,
        'basis_outage_censors_lenses': False,
    }


def compact_c02_context(anticipation, source_sha256):
    """A contextual reference to the sealed C02 artifact, with no executable semantics."""
    return {
        'source_sha256': source_sha256,
        'regime_summary': anticipation.get('status_rationale'),
        'regime_condition': anticipation.get('cross_lens_correlation_stress'),
        'lenses': {
            lens['lens_id']: {
                key: lens.get(key) for key in ('falsifier', 'uncertainty', 'c01_evidence_refs', 'anticipatory_hypotheses')
                if key != 'anticipatory_hypotheses' or key in lens
            }
            for lens in anticipation.get('lenses', [])
        },
    }


def validate_c03_lens_lineage(handover, *, anticipation, source_sha256, evidence, store, comparative_handle=None):
    """Prove claimed discovery lineage against the sealed lens and an exact nominated row."""
    context = handover.get('c02_context')
    attributed = [item for tier in ('priority', 'reserve') for item in handover[tier]
                  if item.get('source_lens_ids')]
    if context is None and not attributed:
        return None  # Legacy handovers did not claim structured C02 lineage.
    if context != compact_c02_context(anticipation, source_sha256):
        raise ValueError('handover C02 context differs from the sealed anticipation')
    dispositions = handover.get('c02_lens_dispositions')
    if not isinstance(dispositions, list):
        raise ValueError('structured C02 lineage requires c02_lens_dispositions')
    audit = validate_c02_lens_dispositions(anticipation.get('lenses'), dispositions)
    if not audit['valid']:
        raise ValueError('missing C02 lens dispositions: ' + ', '.join(audit['missing_lens_ids']))
    artifacts = {}
    supported = {}
    for disposition in dispositions:
        if disposition['disposition'] != 'investigated_supported':
            continue
        lens_id, witness = disposition['lens_id'], disposition.get('witness')
        if not isinstance(witness, dict) or not all(_text(witness.get(key)) for key in (
                'symbol', 'lane', 'family', 'evidence_handle')):
            raise ValueError(f'supported lens {lens_id} requires a discovery row witness')
        handle, lane, family = (witness[key] for key in ('evidence_handle', 'lane', 'family'))
        if comparative_handle is not None and handle != comparative_handle:
            raise ValueError(f'supported lens {lens_id} must cite the reported discovery population')
        if handle not in artifacts:
            artifact = store.load(handle)
            provenance = artifact['provenance']
            if (provenance.get('tool'), provenance.get('market'), provenance.get('run_id'),
                    provenance.get('cutoff_ms'), provenance.get('manifest_sha256'), provenance.get('mode')) != (
                    'opportunity_discovery', 'futures', evidence.run_id, evidence.cutoff, evidence.manifest_sha, evidence.mode):
                raise ValueError(f'supported lens {lens_id} cites discovery outside the current run')
            artifacts[handle] = artifact['rows']
        nominated = {row['symbol'] for row in artifacts[handle] if row.get('lane') == lane and
                     row.get('status') == 'evaluated' and family in row.get('nominations', {})}
        if witness['symbol'] not in nominated:
            raise ValueError(f'supported lens {lens_id} has no matching symbol/lane/family nomination')
        supported[lens_id] = nominated
    for item in attributed:
        for lens_id in item['source_lens_ids']:
            if item['symbol'] not in supported.get(lens_id, ()):
                raise ValueError(f'{item["symbol"]} has no matching discovery nomination for source lens {lens_id}')
    return {**audit, 'supported': len(supported), 'attributed_items': len(attributed)}


def render_c01_inline_brief(bundle, *, full_json_ref=None, soft_target_bytes=3072):
    """Lean institutional C01 inline desk brief (~2-3 KB soft target, expandable for complex regimes)
    traversing the actual build_c01_v131_context_bundle() schema with exact JSON lookup pointers (Blueprint §4.1).
    """
    import hashlib as _hl
    # Accept either outer dict {'context_bundle': {...}} or inner context_bundle dict
    b = bundle.get('context_bundle') if isinstance(bundle.get('context_bundle'), dict) else bundle
    raw_full = json.dumps(b, sort_keys=True, ensure_ascii=False).encode('utf-8')
    full_sha = _hl.sha256(raw_full).hexdigest()
    run_id = b.get('source_run_id') or b.get('run_id') or 'unknown'
    cutoff = b.get('cutoff_ms')
    sync_scope = b.get('sync_scope') or 'universe'
    ref_name = full_json_ref or 'c01_v131_context.json'
    lines = [
        '# C01 Morning Desk Brief',
        f"- Run: `{run_id}` | Cutoff: `{cutoff}` | Scope: `{sync_scope}`",
        f"- Full JSON: `{ref_name}` | SHA-256: `{full_sha[:16]}...` (full: `{full_sha}`)",
    ]

    # Benchmarks: traverse nested benchmark_auction[sym][lane] and benchmark_regimes[sym][lane]
    b_auct = b.get('benchmark_auction') if isinstance(b.get('benchmark_auction'), dict) else {}
    b_reg = b.get('benchmark_regimes') if isinstance(b.get('benchmark_regimes'), dict) else {}
    b_flat = b.get('benchmarks') if isinstance(b.get('benchmarks'), dict) else {}
    syms = sorted(set(b_auct.keys()) | set(b_reg.keys()) | set(b_flat.keys()))
    if syms:
        lines.append('## Benchmarks (`benchmark_auction.<SYM>.<LANE>`, `benchmark_regimes.<SYM>.<LANE>`)')
        for sym in syms:
            if sym in b_auct or sym in b_reg:
                parts = []
                for ln in ('4h', '1h', '15m'):
                    au = (b_auct.get(sym) or {}).get(ln) or {}
                    rg = (b_reg.get(sym) or {}).get(ln) or {}
                    if au.get('status') != 'ok' and rg.get('status') != 'ok':
                        continue
                    px = au.get('last_close')
                    eff = rg.get('signed_efficiency')
                    ratr = rg.get('range_to_atr')
                    loc_d = au.get('location_vs_developing_value')
                    d_vwap = (au.get('anchored_daily_vwap') or {}).get('vwap')
                    w_vwap = (au.get('anchored_weekly_vwap') or {}).get('vwap')
                    vwap_tag = ''
                    if _finite(px) and _finite(d_vwap) and _finite(w_vwap):
                        vwap_tag = f" vs dVWAP={'above' if px>=d_vwap else 'below'}/wVWAP={'above' if px>=w_vwap else 'below'}"
                    seg_txt = f"{ln}: eff={eff:+.2f}" if _finite(eff) else f"{ln}: eff=n/a"
                    if _finite(ratr):
                        seg_txt += f" rng/ATR={ratr:.2f}"
                    if loc_d and loc_d != 'unknown':
                        seg_txt += f" val={loc_d}"
                    seg_txt += vwap_tag
                    parts.append(seg_txt)
                px_latest = next((((b_auct.get(sym) or {}).get(ln) or {}).get('last_close') for ln in ('15m', '1h', '4h') if _finite(((b_auct.get(sym) or {}).get(ln) or {}).get('last_close'))), None)
                px_s = f"close={px_latest:g}" if _finite(px_latest) else "close=n/a"
                lines.append(f"- **{sym}** ({px_s}): " + ('; '.join(parts) if parts else 'insufficient history'))
            else:
                fb = b_flat.get(sym) or {}
                lines.append(f"- **{sym}**: regime={fb.get('regime') or fb.get('state') or 'observed'}, close={fb.get('close') or fb.get('last_close')}")

    # Breadth & Reference Population Shape
    breadth = b.get('full_crypto_breadth') if isinstance(b.get('full_crypto_breadth'), dict) else {}
    pop = b.get('population_shape') if isinstance(b.get('population_shape'), dict) else {}
    if breadth or pop:
        lines.append('## Breadth & Universe Shape (`full_crypto_breadth.<LANE>`, `population_shape.<LANE>`)')
        for ln in ('4h', '1h', '15m'):
            br = breadth.get(ln) if isinstance(breadth.get(ln), dict) else {}
            ps = pop.get(ln) if isinstance(pop.get(ln), dict) else {}
            bits = []
            ev_n = br.get('evaluated')
            adv_n = br.get('advancing')
            if isinstance(ev_n, int) and ev_n > 0 and isinstance(adv_n, int):
                bits.append(f"advancing={adv_n}/{ev_n} ({round(100.0*adv_n/ev_n,1)}%)")
            ref_grp = (ps.get('groups') or {}).get('reference') if isinstance(ps.get('groups'), dict) else ps
            if isinstance(ref_grp, dict):
                ret_m = ((ref_grp.get('return_pct') or {}) if 'return_pct' in ref_grp else
                         (ref_grp.get('dependency_summary') or {}).get('return_dispersion_pct', {})).get('median')
                n_ref = ref_grp.get('count', ref_grp.get('evaluated_count'))
                if _finite(ret_m):
                    bits.append(f"ref_n={n_ref} med_ret={ret_m:+.2f}%")
                cts = ref_grp.get('counts') or ref_grp.get('non_exclusive_observations') or {}
                if cts:
                    bits.append(f"held_hi={cts.get('held_break_hi',0)} held_lo={cts.get('held_break_lo',0)} fail_hi={cts.get('failed_or_reversing_hi',0)} fail_lo={cts.get('failed_or_reversing_lo',0)}")
            if bits:
                concentration = br.get('top_ten_observed_quote_volume_share')
                if _finite(concentration):
                    bits.append(f"top 10 quote share={concentration:.0%}")
                lines.append(f"- **{ln}**: " + ' | '.join(bits))

    for symbol, windows in sorted((b.get('benchmark_collector') or {}).items()):
        for lane, facts in sorted(windows.items()):
            def stamp(key):
                value = facts.get(key)
                return value if type(value) is int else 'unknown'
            mode = facts.get('evidence_mode') or b.get('evidence_mode') or 'unknown'
            retrieved = facts.get('retrieved_ms')
            after = retrieved > cutoff if type(retrieved) is int and type(cutoff) is int else 'unknown'
            reported_after = facts.get('retrieved_after_cutoff')
            reported_after = reported_after if type(reported_after) is bool else 'unknown'
            line = (f"- {symbol} V4 {lane} {facts.get('status','unknown')} ({mode}) "
                    f"window_ms=[{stamp('start_ms')},{stamp('end_ms')}) avail_ms={stamp('availability_ms')} "
                    f"receipt_ms={stamp('receipt_ms')} retrieved_ms={stamp('retrieved_ms')} "
                    f"retrieved_after_cutoff={after} collector_after_cutoff={reported_after}")
            if type(facts.get('source_publication_ms')) is int:
                line += f" source_publication_ms={stamp('source_publication_ms')}"
            if facts.get('status') == 'evaluated':
                delta, value = facts.get('delta_fraction'), facts.get('value') or {}
                if _finite(delta):
                    line += f" delta_fraction={delta:.4g}"
                if value:
                    line += f" POC={value.get('poc')} VAL={value.get('val')} VAH={value.get('vah')}"
            elif facts.get('reason'):
                line += f" ({str(facts['reason'])[:100]})"
            lines.append(line)

    # Session / Weekend Contextual Baseline if attached
    sess = b.get('session_baseline')
    if isinstance(sess, dict) and sess.get('status') == 'evaluated':
        lines.append(f"## Session Context (`session_baseline`)")
        lines.append(f"- UTC hour `{sess.get('utc_hour')}` | weekend=`{sess.get('is_weekend')}` | qv_ratio_vs_hour_median={sess.get('qv_ratio_vs_hour_median')} | mechanical_discount=False")

    health = b.get('basis_health')
    if isinstance(health, dict):
        lines.append('## Operational Health (`basis_health`)')
        lines.append(f"- basis_state=`{health.get('state')}` | remaining_research=`{health.get('remaining_research')}` | note={health.get('safe_reason')}")

    cat = b.get('catalyst_freshness')
    if isinstance(cat, dict):
        lines.append('## Catalysts (`catalyst_freshness`)')
        lines.append(f"- status=`{cat.get('status')}` | upcoming={cat.get('upcoming_event') or 'none'}")

    text = '\n'.join(lines) + '\n'
    return {
        'brief_markdown': text,
        'bytes': len(text.encode('utf-8')),
        'soft_target_bytes': soft_target_bytes,
        'within_soft_target': len(text.encode('utf-8')) <= soft_target_bytes,
        'full_json_ref': ref_name,
        'full_json_sha256': full_sha,
    }


def stage_single_c02_artifact(anticipation_payload, *, artifact_path='research/C02_ANTICIPATION.json', render_owner_md=False):
    """Stage a single canonical C02 JSON artifact into C03, eliminating duplicate JSON+MD prompt injection."""
    import hashlib as _hl
    canon = json.dumps(anticipation_payload, sort_keys=True, ensure_ascii=False).encode('utf-8')
    out = {
        'canonical_artifact': artifact_path,
        'canonical_format': 'json',
        'duplicate_md_injected': False,
        'sha256': _hl.sha256(canon).hexdigest(),
        'payload': anticipation_payload,
    }
    if render_owner_md:
        out['owner_inspection_md'] = render_c02_output_md(anticipation_payload)
    return out


def assemble_static_prefix_prompt(static_sections, dynamic_payload):
    """Static-prefix KV cache hygiene: keep static skill/schema prefixes byte-deterministic
    ahead of dynamic per-run data.
    """
    import hashlib as _hl
    static_block = '\n\n'.join(str(s).replace('\r\n', '\n').strip() for s in (static_sections or ()) if str(s).strip())
    dynamic_block = json.dumps(dynamic_payload, sort_keys=True, ensure_ascii=False, indent=2)
    prefix_sha = _hl.sha256(static_block.encode('utf-8')).hexdigest()
    return {
        'static_prefix': static_block,
        'static_prefix_sha256': prefix_sha,
        'static_prefix_bytes': len(static_block.encode('utf-8')),
        'dynamic_suffix': dynamic_block,
        'combined_prompt': static_block + '\n\n--- DYNAMIC RUN CONTEXT ---\n' + dynamic_block + '\n',
    }


def compute_oi_flow_temporal_decomposition(oi_slices, flow_slices, *, cutoff_ms=None, flat_eps=1e-9):
    """Align OI change slices with executed-flow/delta slices descriptively (RC5 §22).

    Distinguishes contemporaneous OI build vs lagged/opposing flow tension and flags
    OI quantity-vs-USD notional divergence without imposing mandatory indicators,
    hardcoded symbols, or directional verdicts.
    """
    def _eligible_slice(s):
        if not isinstance(s, dict):
            return False
        fm = s.get('from_ms')
        tm = s.get('to_ms')
        if type(fm) is not int or type(tm) is not int or tm <= fm:
            return False
        if cutoff_ms is not None and tm > cutoff_ms:
            return False
        return True

    oi_ok = [s for s in (oi_slices or ()) if _eligible_slice(s)]
    fl_ok = [s for s in (flow_slices or ()) if _eligible_slice(s)]
    fl_by_window = {(s['from_ms'], s['to_ms']): s for s in fl_ok}
    aligned = []
    qty_usd_divergent_count = 0
    tension_count = 0

    for oi in sorted(oi_ok, key=lambda x: (x['from_ms'], x['to_ms'])):
        key = (oi['from_ms'], oi['to_ms'])
        fl = fl_by_window.get(key)
        qty_pct = oi.get('oi_qty_pct')
        usd_pct = oi.get('oi_usd_pct')
        qty_f = float(qty_pct) if _finite(qty_pct) else None
        usd_f = float(usd_pct) if _finite(usd_pct) else None
        qty_usd_div = bool(
            qty_f is not None and usd_f is not None
            and abs(qty_f) > flat_eps and abs(usd_f) > flat_eps
            and (qty_f > 0) != (usd_f > 0)
        )
        if qty_usd_div:
            qty_usd_divergent_count += 1
        delta_pct = fl.get('delta_pct') if isinstance(fl, dict) else None
        delta_f = float(delta_pct) if _finite(delta_pct) else None

        if fl is None or delta_f is None or qty_f is None:
            relation = 'unaligned'
        elif abs(qty_f) <= flat_eps or abs(delta_f) <= flat_eps:
            relation = 'flat_or_mixed'
        elif qty_f > 0 and delta_f > 0:
            relation = 'oi_up_delta_positive'
        elif qty_f > 0 and delta_f < 0:
            relation = 'oi_up_delta_negative'
            tension_count += 1
        elif qty_f < 0 and delta_f > 0:
            relation = 'oi_down_delta_positive'
            tension_count += 1
        else:
            relation = 'oi_down_delta_negative'

        aligned.append({
            'from_ms': oi['from_ms'],
            'to_ms': oi['to_ms'],
            'oi_qty_pct': qty_f,
            'oi_usd_pct': usd_f,
            'delta_pct': delta_f,
            'relation': relation,
            'oi_qty_vs_usd_divergent': qty_usd_div,
        })

    return {
        'schema': 'openbot-oi-flow-temporal-decomposition-v1',
        'cutoff_ms': cutoff_ms,
        'slice_count': len(aligned),
        'aligned_count': sum(1 for r in aligned if r['relation'] != 'unaligned'),
        'unaligned_count': sum(1 for r in aligned if r['relation'] == 'unaligned'),
        'tension_slice_count': tension_count,
        'oi_qty_vs_usd_divergent_count': qty_usd_divergent_count,
        'temporal_tension_detected': tension_count > 0,
        'slices': aligned,
        'note': 'Descriptive slice alignment only; distinguishes contemporaneous OI build from opposing delta without implying trade direction.',
    }


# --- Session 2 WP10: C01/C02 Anticipatory Lifecycle & Epistemic Primitives ---

LIFECYCLE_STAGES = (
    'early_compression',
    'developing_migration',
    'pre_expansion',
    'active_expansion',
    'mature_extended',
    'exhausted_or_failed',
    'unknown',
)
ANTICIPATORY_HYPOTHESIS_SCHEMA = 'openbot-anticipatory-hypothesis-v1'
ANTICIPATORY_DIRECTIONS = ('long', 'short', 'two_sided', 'undetermined')
EPISTEMIC_LIMITS_EXECUTED_DELTA = (
    'Executed delta observes aggressive trade executions only and cannot prove '
    'participant intent, passive absorption, or historical resting L2 liquidity.'
)
_DELTA_OVERCLAIM_RE = re.compile(
    r'\b(delta|cvd|taker[- ]?buy|executed flow)\b.{0,40}\b(proves?|confirms?|shows?)\b.{0,40}'
    r'\b(intent|absorption|resting\s+l2|hidden\s+(?:bid|ask|liquidity)|iceberg|passive\s+wall)\b',
    re.IGNORECASE,
)


def classify_lifecycle_stage(
    *,
    family: str | None = None,
    features: dict[str, Any] | None = None,
    direction: str | None = None,
    existing_stage: str | None = None,
) -> str:
    """Deterministically classify a candidate into one canonical WP10 lifecycle stage.

    Uses only point-in-time closed-bar features; never forces direction or infers intent.
    """
    if isinstance(existing_stage, str) and existing_stage in LIFECYCLE_STAGES:
        return existing_stage
    f = features if isinstance(features, dict) else {}
    if family == 'failed_breakout' or f.get('failed_high') or f.get('failed_low'):
        return 'exhausted_or_failed'
    if existing_stage == 'pre_expansion' or family == 'pre_expansion_pressure':
        return 'pre_expansion'
    rr = f.get('range_ratio')
    prr = f.get('prior_range_ratio')
    if _finite(rr) and _finite(prr):
        if float(rr) <= 0.75 and float(prr) <= 0.85:
            return 'early_compression'
        if float(rr) <= 0.90 and float(prr) <= 0.85:
            return 'pre_expansion'
        if float(prr) <= 0.75 and float(rr) >= 1.25:
            return 'active_expansion'
    closes = None
    if direction == 'long' and _finite(f.get('closes_above')):
        closes = int(f['closes_above'])
    elif direction == 'short' and _finite(f.get('closes_below')):
        closes = int(f['closes_below'])
    if closes is not None:
        if closes == 0:
            return 'pre_expansion'
        if closes <= 2:
            return 'active_expansion'
        if closes <= 5:
            return 'developing_migration'
        return 'mature_extended'
    if existing_stage == 'early' or family == 'early_breakout':
        return 'active_expansion'
    if existing_stage == 'developing' or family in ('value_interaction', 'vwap_reclaim'):
        return 'developing_migration'
    if existing_stage == 'mature':
        return 'mature_extended'
    eff = f.get('efficiency')
    if family == 'trend_continuation' and _finite(eff):
        return 'mature_extended' if abs(float(eff)) >= 0.85 else 'developing_migration'
    if family == 'compression_release':
        return 'active_expansion'
    return 'unknown'


def qualify_4h_flow_status(flow_4h: dict[str, Any] | None, *, lower_tf_available: bool = False) -> dict[str, Any]:
    """Preserve missing/unqualified 4H flow as explicitly unqualified.

    Never silently substitutes 15m or 1h flow into the 4H lane.
    """
    if not isinstance(flow_4h, dict) or flow_4h.get('status') != 'evaluated':
        reason = (flow_4h.get('reason') if isinstance(flow_4h, dict) else None) or 'missing_or_unqualified_4h_flow'
        return {
            'lane': '4h',
            'status': 'unqualified',
            'qualified': False,
            'reason': reason,
            'substituted_with_lower_tf': False,
            'lower_tf_opportunities_preserved': bool(lower_tf_available),
        }
    return {
        'lane': '4h',
        'status': 'qualified',
        'qualified': True,
        'reason': None,
        'substituted_with_lower_tf': False,
        'lower_tf_opportunities_preserved': bool(lower_tf_available),
    }


def _epistemic_delta_warnings(items: list[str]) -> list[str]:
    warnings = []
    for text in items:
        if isinstance(text, str) and _DELTA_OVERCLAIM_RE.search(text):
            warnings.append(f'executed_delta_overclaim: {text[:160]}')
    return warnings


def build_anticipatory_hypothesis(
    *,
    symbol: str,
    horizon: str,
    lifecycle_stage: str,
    direction_hypothesis: str = 'undetermined',
    cutoff_ms: int,
    observed_ms: int | None = None,
    observations: list[str] | tuple[str, ...] = (),
    inferences: list[str] | tuple[str, ...] = (),
    competing_explanations: list[str] | tuple[str, ...] = (),
    invalidating_evidence: list[str] | tuple[str, ...] = (),
    unresolved_uncertainty: list[str] | tuple[str, ...] = (),
    flow_4h_status: dict[str, Any] | None = None,
    lower_tf_preserved: bool = True,
    freshness_budget_ms: int | None = None,
) -> dict[str, Any]:
    """Construct a structured, point-in-time anticipatory hypothesis (WP10).

    Enforces explicit separation between `observations` and `inferences`,
    records competing explanations and invalidating evidence, preserves
    unqualified 4H flow without substitution, and prevents execution authorization.
    """
    if not _text(symbol):
        raise ValueError('symbol must be a non-empty string')
    if horizon not in LANES:
        raise ValueError(f'horizon must be one of {LANES}')
    if lifecycle_stage not in LIFECYCLE_STAGES:
        raise ValueError(f'lifecycle_stage must be one of {LIFECYCLE_STAGES}')
    if direction_hypothesis not in ANTICIPATORY_DIRECTIONS:
        raise ValueError(f'direction_hypothesis must be one of {ANTICIPATORY_DIRECTIONS}')
    if type(cutoff_ms) is not int:
        raise ValueError('cutoff_ms must be an integer')
    if observed_ms is not None:
        if type(observed_ms) is not int:
            raise ValueError('observed_ms must be an integer or None')
        if observed_ms > cutoff_ms:
            raise ValueError('point-in-time violation: observed_ms exceeds cutoff_ms')
    age_ms = (cutoff_ms - observed_ms) if observed_ms is not None else None
    default_budgets = {'15m': 10 * 60_000, '1h': 20 * 60_000, '4h': 45 * 60_000}
    budget = int(freshness_budget_ms) if freshness_budget_ms is not None else default_budgets[horizon]
    if age_ms is None:
        fresh_status = 'unknown'
    elif age_ms <= budget:
        fresh_status = 'fresh'
    elif age_ms <= 2 * budget:
        fresh_status = 'aging'
    else:
        fresh_status = 'stale'

    obs_list = [str(x).strip() for x in (observations or ()) if _text(str(x))]
    inf_list = [str(x).strip() for x in (inferences or ()) if _text(str(x))]
    comp_list = [str(x).strip() for x in (competing_explanations or ()) if _text(str(x))]
    inv_list = [str(x).strip() for x in (invalidating_evidence or ()) if _text(str(x))]
    unc_list = [str(x).strip() for x in (unresolved_uncertainty or ()) if _text(str(x))]
    epistemic_warnings = _epistemic_delta_warnings(inf_list)
    if epistemic_warnings and 'executed_delta_cannot_prove_intent_or_absorption' not in unc_list:
        unc_list.append('executed_delta_cannot_prove_intent_or_absorption')

    flow_qual = qualify_4h_flow_status(flow_4h_status, lower_tf_available=lower_tf_preserved)
    if not flow_qual['qualified'] and '4h_flow_unqualified' not in unc_list:
        unc_list.append('4h_flow_unqualified')

    return {
        'schema': ANTICIPATORY_HYPOTHESIS_SCHEMA,
        'symbol': symbol.strip().upper(),
        'horizon': horizon,
        'lifecycle_stage': lifecycle_stage,
        'direction_hypothesis': direction_hypothesis,
        'observations': obs_list,
        'inferences': inf_list,
        'competing_explanations': comp_list,
        'invalidating_evidence': inv_list,
        'unresolved_uncertainty': unc_list,
        'freshness': {
            'cutoff_ms': cutoff_ms,
            'observed_ms': observed_ms,
            'age_ms': age_ms,
            'budget_ms': budget,
            'status': fresh_status,
        },
        'flow_qualification': flow_qual,
        'epistemic_separation': {
            'observations_are_facts_only': True,
            'inferences_are_hypotheses': True,
            'executed_delta_proves_intent_absorption_or_l2': False,
            'limit_statement': EPISTEMIC_LIMITS_EXECUTED_DELTA,
            'warnings': epistemic_warnings,
        },
        'execution_authorized': False,
    }


def validate_anticipatory_hypothesis(obj: Any, *, cutoff_ms: int | None = None) -> dict[str, Any]:
    """Validate an anticipatory hypothesis contract deterministically."""
    errors = []
    if not isinstance(obj, dict):
        return {'valid': False, 'errors': ['hypothesis must be an object']}
    if obj.get('schema') != ANTICIPATORY_HYPOTHESIS_SCHEMA:
        errors.append('invalid schema')
    if obj.get('lifecycle_stage') not in LIFECYCLE_STAGES:
        errors.append('invalid lifecycle_stage')
    if obj.get('horizon') not in LANES:
        errors.append('invalid horizon')
    if obj.get('direction_hypothesis') not in ANTICIPATORY_DIRECTIONS:
        errors.append('invalid direction_hypothesis')
    if obj.get('execution_authorized') is not False:
        errors.append('execution_authorized must remain False')
    for key in ('observations', 'inferences', 'competing_explanations', 'invalidating_evidence', 'unresolved_uncertainty'):
        val = obj.get(key)
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            errors.append(f'{key} must be a list of strings')
    fresh = obj.get('freshness')
    if not isinstance(fresh, dict):
        errors.append('freshness must be an object')
    else:
        obs_ms = fresh.get('observed_ms')
        cut_ms = cutoff_ms if cutoff_ms is not None else fresh.get('cutoff_ms')
        if obs_ms is not None and cut_ms is not None and type(obs_ms) is int and type(cut_ms) is int and obs_ms > cut_ms:
            errors.append('point-in-time violation: observed_ms exceeds cutoff_ms')
    fq = obj.get('flow_qualification')
    if isinstance(fq, dict) and fq.get('substituted_with_lower_tf') is True:
        errors.append('unqualified 4H flow must never be silently substituted with lower timeframe flow')
    epi = obj.get('epistemic_separation')
    if not isinstance(epi, dict) or epi.get('executed_delta_proves_intent_absorption_or_l2') is not False:
        errors.append('epistemic_separation must assert executed_delta_proves_intent_absorption_or_l2=False')
    return {'valid': not errors, 'errors': errors}
