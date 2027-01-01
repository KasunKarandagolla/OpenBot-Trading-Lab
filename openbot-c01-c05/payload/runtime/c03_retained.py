"""Read-only adapter for the accepted C01 archive layout. No acquisition or arbitrary model paths."""
import json
import math
from datetime import datetime
from pathlib import Path
from c03_evidence import prepare_manifest, digest, write_json, write_live_receipt, LANES

SNAPSHOTS=('ticker24h','premium_all','funding_info','spot_ticker24h')
POSITION_KINDS={'oi':'oihist','funding':'funding','global_account_ls':'global_account_ls',
                'top_pos_ls':'top_pos_ls','taker_ls':'taker_ls','oi_live':'oi_live'}
PERIODS=('5m','15m','30m','1h','2h','4h','6h','12h','1d')
TIMES={'oi':'timestamp','funding':'fundingTime','global_account_ls':'timestamp','top_pos_ls':'timestamp','taker_ls':'timestamp','oi_live':'time'}


def load_scope(path, metadata_file=None):
    obj=json.loads(Path(path).read_text(encoding='utf-8'))
    if isinstance(obj,list): syms,meta=obj,{}
    elif isinstance(obj,dict):
        present=[k for k in ('symbols','cohort','eligible') if k in obj]
        if len(present)!=1:raise ValueError('scope needs exactly one symbols, cohort or eligible field')
        syms,meta=obj[present[0]],obj.get('metadata',{})
    else:raise ValueError('invalid scope document')
    if not isinstance(syms,list) or not syms or not isinstance(meta,dict):raise ValueError('invalid scope/metadata')
    if metadata_file:
        ext=json.loads(Path(metadata_file).read_text(encoding='utf-8'))
        ext=ext.get('metadata',ext)
        if not isinstance(ext,dict):raise ValueError('invalid metadata file')
        if any(s in ext and s in meta and ext[s]!=meta[s] for s in syms):raise ValueError('conflicting metadata revisions')
        meta={**ext,**meta}
    return syms,{s:meta[s] for s in syms if s in meta}


def entry(p,available_ms=None,**extra):
    return dict(file=str(p.resolve()),sha256=digest(p),available_ms=available_ms,**extra)


def position_entries(root,symbols,available_ms=None):
    root=Path(root);out=[]
    for s in symbols:
        for kind,prefix in POSITION_KINDS.items():
            for period in ((None,) if kind in ('funding','oi_live') else PERIODS):
                p=root/(f'{prefix}_{s}'+(f'_{period}' if period else '')+'.json')
                if p.is_file():out.append(entry(p,available_ms,symbol=s,kind=kind,period=period))
    return out


def prepare_c01_archive(evidence_dir,output,scope_kind,cutoff_ms=None):
    """Stage actual C01 evidence as reconstruction, never strict historical proof.
    Operator chooses cohort vs eligible universe; no inference of absent histories.
    """
    root=Path(evidence_dir).resolve();raw=root/'raw'
    universe,metadata=load_scope(raw/'universe_parsed.json')
    cohort,_=load_scope(raw/'cohort_top50.json')
    if not set(cohort)<=set(universe):raise ValueError('cohort outside eligible universe')
    if scope_kind not in ('cohort','universe'):raise ValueError('explicit cohort or universe required')
    syms=cohort if scope_kind=='cohort' else universe
    snapshot_meta=json.loads((raw/'snapshot_summary.json').read_text(encoding='utf-8'))
    recorded=snapshot_meta['cutoff_ms']
    if cutoff_ms is not None and cutoff_ms!=recorded:raise ValueError('archive cutoff mismatch; use recorded anchor')
    cutoff_ms=recorded
    obj=prepare_manifest(root/'klines',syms,cutoff_ms,output,metadata={s:metadata[s] for s in syms if s in metadata})
    def watermark(name):
        v=snapshot_meta.get('watermarks_utc',{}).get(name)
        if not v:return None
        dt=datetime.fromisoformat(v.replace('Z','+00:00'))
        if dt.tzinfo is None:raise ValueError('watermark lacks timezone')
        return int(dt.timestamp()*1000)
    spots=[]
    for s in syms:
        for lane in LANES:
            p=root/'spot'/f'spot_klines_{s}_{lane}.csv'
            if p.is_file():spots.append(entry(p,symbol=s,lane=lane))
    snapshots={n:entry(raw/(n+'.json'),watermark(n),kind=n) for n in SNAPSHOTS if n!='spot_ticker24h' and (raw/(n+'.json')).is_file()}
    for s in syms:
        p=root/'spot'/f'spot_ticker24h_{s}.json'
        if p.is_file():snapshots[f'spot_ticker24h:{s}']=entry(p,kind='spot_ticker24h',symbol=s)
    documents={}
    for sub in ('analysis','basis','external'):
        for p in sorted((root/sub).glob('*.json')):
            documents[f'{sub}/{p.name}']=entry(p,kind=sub)
    for rel in ('raw/snapshot_summary.json','raw/premium_summary_raw.json','raw/cohort_onboard_report.json','spot/spot_summary.json','positioning/oi_summary.json','positioning/funding_history_summary.json','positioning/ratios_latest.json'):
        p=root/rel
        if p.is_file():documents[rel]=entry(p,kind='derived_summary')
    obj.update(c01_archive=dict(scope_kind=scope_kind,cohort_symbols=[s for s in cohort if s in syms],
                               eligible_count=len(universe),universe_sha256=digest(raw/'universe_parsed.json'),
                               cohort_sha256=digest(raw/'cohort_top50.json'),snapshot_summary_sha256=digest(raw/'snapshot_summary.json'),
                               note='archive reconstruction; cohort selection and snapshots can postdate primary cutoff; no historical availability proof'),
               spot_entries=spots,snapshot_entries=snapshots,positioning_entries=position_entries(root/'positioning',syms),document_entries=documents)
    write_json(output,obj);return obj


def prepare_c01_live(evidence_dir,output,scope_kind,run_id,acquisition_report_path,receipt_output,market_context_path=None,forbidden_parents=()):
    """Owner-trusted live staging preserving full C01 layout, watermarks, availability times, and live receipt."""
    if not isinstance(run_id,str) or not run_id.strip():raise ValueError('non-empty run_id required')
    rp_check=Path(receipt_output).resolve()
    for par in forbidden_parents:
        par_r=Path(par).resolve()
        if rp_check==par_r or par_r in rp_check.parents:raise ValueError('receipt_output cannot reside inside researcher-writable directory')
    acq_rep=json.loads(Path(acquisition_report_path).resolve().read_text(encoding='utf-8'))
    if acq_rep.get('schema')!='c01-acquisition-report-v1' or acq_rep.get('run_id')!=run_id:
        raise ValueError('invalid or mismatched c01 acquisition report')
    root=Path(evidence_dir).resolve();raw=root/'raw'
    universe,metadata=load_scope(raw/'universe_parsed.json')
    cohort,_=load_scope(raw/'cohort_top50.json')
    if not set(cohort)<=set(universe):raise ValueError('cohort outside eligible universe')
    if scope_kind not in ('cohort','universe'):raise ValueError('explicit cohort or universe required')
    syms=cohort if scope_kind=='cohort' else universe
    snapshot_meta=json.loads((raw/'snapshot_summary.json').read_text(encoding='utf-8'))
    cutoff_ms=snapshot_meta['cutoff_ms']
    if acq_rep.get('cutoff_ms')!=cutoff_ms:raise ValueError('acquisition report cutoff mismatch')
    acq_start_ms=acq_rep['acquisition_start_ms'];acq_end_ms=acq_rep['acquisition_end_ms']
    file_avail=acq_rep.get('file_available_ms',{})
    def watermark(name):
        v=snapshot_meta.get('watermarks_utc',{}).get(name)
        if not v:return None
        dt=datetime.fromisoformat(v.replace('Z','+00:00'))
        if dt.tzinfo is None:raise ValueError('watermark lacks timezone')
        return int(dt.timestamp()*1000)
    def rel_avail(path,fallback=None):
        rel=path.resolve().relative_to(root).as_posix()
        return file_avail.get(rel,fallback if fallback is not None else acq_end_ms)
    obj=prepare_manifest(root/'klines',syms,cutoff_ms,output,mode='live_closed',available_ms=acq_end_ms,metadata={s:metadata[s] for s in syms if s in metadata},run_id=run_id)
    for e in obj['entries']:
        e['available_ms']=file_avail.get(f"klines/{e['file']}",acq_end_ms)
    obj['source']='Binance USD-M live C01 acquisition'
    obj['availability_note']='live closed histories anchored at server cutoff_ms; snapshots/positioning carry actual retrieval watermarks'
    spots=[]
    for s in syms:
        for lane in LANES:
            p=root/'spot'/f'spot_klines_{s}_{lane}.csv'
            if p.is_file():spots.append(entry(p,available_ms=rel_avail(p),symbol=s,lane=lane))
    snapshots={n:entry(raw/(n+'.json'),watermark(n),kind=n) for n in SNAPSHOTS if n!='spot_ticker24h' and (raw/(n+'.json')).is_file()}
    for s in syms:
        p=root/'spot'/f'spot_ticker24h_{s}.json'
        if p.is_file():snapshots[f'spot_ticker24h:{s}']=entry(p,available_ms=rel_avail(p,watermark('spot_ticker24h')),kind='spot_ticker24h',symbol=s)
    pos=[]
    for e in position_entries(root/'positioning',syms):
        e['available_ms']=rel_avail(Path(e['file']))
        pos.append(e)
    documents={}
    for sub in ('analysis','basis','external'):
        for p in sorted((root/sub).glob('*.json')):
            documents[f'{sub}/{p.name}']=entry(p,available_ms=rel_avail(p),kind=sub)
    for rel in ('raw/snapshot_summary.json','raw/premium_summary_raw.json','raw/cohort_onboard_report.json','spot/spot_summary.json','positioning/oi_summary.json','positioning/funding_history_summary.json','positioning/ratios_latest.json'):
        p=root/rel
        if p.is_file():documents[rel]=entry(p,available_ms=rel_avail(p),kind='derived_summary')
    obj.update(c01_archive=dict(scope_kind=scope_kind,cohort_symbols=[s for s in cohort if s in syms],
                               eligible_count=len(universe),universe_sha256=digest(raw/'universe_parsed.json'),
                               cohort_sha256=digest(raw/'cohort_top50.json'),snapshot_summary_sha256=digest(raw/'snapshot_summary.json'),
                               live_acquisition_report_sha256=digest(Path(acquisition_report_path).resolve()),
                               note='live_closed C01 handoff; closed klines anchored at cutoff_ms; snapshots carry separate retrieval watermarks'),
               spot_entries=spots,snapshot_entries=snapshots,positioning_entries=pos,document_entries=documents)
    write_json(output,obj)
    receipt=write_live_receipt(receipt_output,run_id,cutoff_ms,acq_start_ms,acq_end_ms,output,obj,market_context_path=market_context_path,source='live_binance_public_rest')
    return obj,receipt


def read_entry(e,cutoff,mode):
    if not e:return None,'unavailable','no authorized retained source'
    if mode=='strict_asof' and (type(e.get('available_ms'))!=int or e['available_ms']>cutoff):
        return None,'unavailable','availability not established by cutoff'
    try:
        p=Path(e['file']).resolve()
        if not p.is_file() or digest(p)!=e['sha256']:raise ValueError('source revision mismatch')
        return json.loads(p.read_text(encoding='utf-8')),'evaluated',None
    except (OSError,ValueError,TypeError,KeyError) as exc:return None,'invalid',str(exc)[:300]


def numeric(raw,fields):
    out={}
    for k in fields:
        if k not in raw:continue
        try:
            x=float(raw[k]);out[k]=x if math.isfinite(x) else None
        except (ValueError,TypeError,OverflowError):out[k]=None
    return out


SNAP_FIELDS={
 'ticker24h':('priceChangePercent','lastPrice','openPrice','highPrice','lowPrice','volume','quoteVolume','weightedAvgPrice','count'),
 'spot_ticker24h':('priceChangePercent','lastPrice','openPrice','highPrice','lowPrice','volume','quoteVolume','weightedAvgPrice','count'),
 'premium_all':('markPrice','indexPrice','lastFundingRate','interestRate','estimatedSettlePrice'),
 'funding_info':('fundingIntervalHours','adjustedFundingRateCap','adjustedFundingRateFloor'),
}
SNAP_MARKET={
 'ticker24h':'futures',
 'spot_ticker24h':'spot',
 'premium_all':'futures',
 'funding_info':'futures',
}
SNAP_UNITS={
 'ticker24h':{'priceChangePercent':'pct','lastPrice':'USDT','openPrice':'USDT','highPrice':'USDT','lowPrice':'USDT','volume':'base_asset','quoteVolume':'USDT','weightedAvgPrice':'USDT','count':'trades'},
 'spot_ticker24h':{'priceChangePercent':'pct','lastPrice':'USDT','openPrice':'USDT','highPrice':'USDT','lowPrice':'USDT','volume':'base_asset','quoteVolume':'USDT','weightedAvgPrice':'USDT','count':'trades'},
 'premium_all':{'markPrice':'USDT','indexPrice':'USDT','lastFundingRate':'decimal_per_interval','interestRate':'decimal_per_interval','estimatedSettlePrice':'USDT','mark_index_basis_pct':'pct'},
 'funding_info':{'fundingIntervalHours':'hours','adjustedFundingRateCap':'decimal_per_interval','adjustedFundingRateFloor':'decimal_per_interval'},
}


def snapshot_observations(entries,kind,scope,cutoff,mode):
    """One row per approved instrument. Snapshots remain snapshots (even if later than candle anchor)."""
    if kind not in SNAPSHOTS:raise ValueError('unknown snapshot kind')
    keyed={};duplicates=set();source={};failures={}
    for key,e in entries.items():
        if e['kind']!=kind:continue
        raw,status,reason=read_entry(e,cutoff,mode)
        if status!='evaluated':failures[e.get('symbol','*')]=(status,reason);continue
        items=raw if isinstance(raw,list) else [raw]
        for r in items:
            if not isinstance(r,dict):continue
            s=r.get('symbol',e.get('symbol'))
            if s not in scope:continue
            if s in keyed:duplicates.add(s)
            keyed[s]=r;source[s]=e
    rows=[]
    for s in scope:
        raw=keyed.get(s);e=source.get(s)
        if s in duplicates:rows.append(dict(symbol=s,status='invalid',reason='duplicate source symbol'));continue
        if raw is None:
            st,reason=failures.get(s,failures.get('*',('unavailable','symbol absent from retained snapshot; no default inferred')))
            rows.append(dict(symbol=s,status=st,reason=reason));continue
        times={k:raw[k] for k in ('openTime','closeTime','time','updateTime','nextFundingTime') if k in raw}
        event=raw.get('closeTime',raw.get('time',raw.get('updateTime')))
        late=(type(event)==int and event>cutoff) or (type(e.get('available_ms'))==int and e['available_ms']>cutoff)
        if mode=='strict_asof' and (late or type(event)!=int):rows.append(dict(symbol=s,status='unavailable',reason='snapshot event timing inadmissible'));continue
        v=numeric(raw,SNAP_FIELDS[kind]);note='snapshot, not closed-bar measurement; lastFundingRate is not settled funding history'
        if kind=='premium_all' and (v.get('indexPrice') or 0)>0 and v.get('markPrice') is not None:
            v['mark_index_basis_pct']=100*(v['markPrice']/v['indexPrice']-1)
        rows.append(dict(symbol=s,status='evaluated',source_kind=kind,market=SNAP_MARKET[kind],units=dict(SNAP_UNITS[kind]),values=v,timestamps=times,raw=raw,source_sha256=e['sha256'],
                         available_ms=e.get('available_ms'),after_anchor=bool(late),availability_known=type(e.get('available_ms'))==int,
                         timing_relation='after_anchor' if late else 'not_proven_asof' if type(e.get('available_ms'))!=int else 'observed_at_or_before_anchor',semantic_note=note))
    return rows
