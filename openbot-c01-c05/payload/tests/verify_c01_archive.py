"""Offline end-to-end C01 archive staging/measurement/handoff. No LLM or live HTTP.
Run against the retained R01 archive; exact expected counts below are fixture-specific, not runtime rules.
"""
import argparse, json, math, tempfile, sys, time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
from c03_retained import prepare_c01_archive
from c03_research import Research


def main():
    p=argparse.ArgumentParser();p.add_argument('--evidence-dir',required=True);p.add_argument('--market-context',required=True);p.add_argument('--c02-output',required=True);a=p.parse_args();start=time.perf_counter()
    with tempfile.TemporaryDirectory() as td:
        root=Path(td);m=root/'archive.json';obj=prepare_c01_archive(a.evidence_dir,m,'universe')
        r=Research(dict(manifest=str(m),output_dir=str(root/'run'),market_context=a.market_context,c02_output=a.c02_output))
        try:
            header=r.context()['evidence_summary'];assert header['authorized_symbols']==520 and header['cohort_count']==50
            assert header['histories']['futures']['usable_series']==150 and header['histories']['futures']['unique_usable_symbols']==50
            assert header['histories']['spot']['usable_series']==6 and header['histories']['spot']['unique_usable_symbols']==2
            assert len(obj['positioning_entries'])==59
            snapshots={};handles=[]
            for kind,n in [('ticker24h',520),('premium_all',520),('funding_info',520),('spot_ticker24h',2)]:
                v=r.snapshot_table(kind);assert v['coverage']['evaluated']==n
                rr=r.store.load(v['handle'])['rows'];assert sum(x.get('after_anchor',False) for x in rr)==n
                snapshots[kind]=v['coverage'];handles.append(v['handle'])
            funding=r.snapshot_table('funding_info');frows=r.store.load(funding['handle'])['rows'];cadence={}
            for x in frows:
                rate=x['values']['fundingIntervalHours'];cadence[str(int(rate))]=cadence.get(str(int(rate)),0)+1
            assert cadence=={'1':7,'4':410,'8':103},cadence
            pos={}
            for kind,period,n in [('oi','1h',8),('oi','15m',8),('oi','4h',8),('funding',None,15),('global_account_ls','1h',2),('top_pos_ls','1h',2),('taker_ls','1h',2),('oi_live',None,8)]:
                v=r.batch_positioning(kind,period);assert v['coverage']['evaluated']==n,(kind,v['coverage']);pos[kind+(':'+period if period else '')]=v['coverage'];handles.append(v['handle'])
                if kind=='oi_live':assert all(x['source_metadata']['after_anchor'] for x in r.store.load(v['handle'])['rows'] if x['status']=='evaluated')
            oi=r.batch_positioning('oi','1h',symbols=obj['c01_archive']['cohort_symbols']);assert oi['coverage']['evaluated']==8
            universe_px=r.batch_measure('1h',[{'op':'returns_at','as':'move','args':{'n':16}}]);assert universe_px['coverage']['evaluated']==50 and universe_px['coverage']['unavailable']==470
            j=r.join_results([oi['handle'],universe_px['handle']],symbols=obj['c01_archive']['cohort_symbols']);assert len(r.store.load(j['handle'])['rows'])==50
            handles.append(j['handle']);spot_checks=0;spot_values=[]
            for lane in ('4h','1h','15m'):
                measurements=[{'op':'vol_split','as':'flow','args':{'n':16}},{'op':'range_at','as':'box','args':{'n':16}}]
                syms=['BTCUSDT','ETHUSDT'];p1=r.batch_measure(lane,measurements,symbols=syms);p2=r.batch_measure(lane,measurements,symbols=syms,market='spot');jj=r.join_results([p1['handle'],p2['handle']],symbols=syms)
                for row in r.store.load(jj['handle'])['rows']:
                    sym=row['symbol'];v={}
                    for key,market in [('table1','futures'),('table2','spot')]:
                        rr=r.get(sym,lane,market)['rows'][-16:];expected=round(100*sum(x['tq'] for x in rr)/sum(x['qv'] for x in rr),4);actual=row[key]['measurements']['flow']['recent']['taker_buy_quote_pct'];assert math.isclose(expected,actual,abs_tol=1e-9)
                        assert row[key]['measurements']['box']['available_close_ms']==rr[-1]['ct'];spot_checks+=2;v[market+'_taker_quote_pct']=actual
                    spot_values.append(dict(symbol=sym,lane=lane,**v))
                handles.append(jj['handle'])
            refs=r.directional_references('15m',['1h','4h'],atr_length=14,symbols=obj['c01_archive']['cohort_symbols']);assert refs['coverage']['evaluated']==50
            for row in r.store.load(refs['handle'])['rows']:
                for l,v in row['measurements'].items():
                    for side in ('above','below'):
                        if v[side]['nearest']:assert v[side]['nearest']['confirmed_close_ms']<=v['observation_close_ms']
            syms=['SUIUSDT','ZECUSDT','NEARUSDT'];sw=r.batch_measure('1h',[{'op':'strict_swings_causal','as':'sw','args':{'k':3}}],symbols=syms)
            low=r.cross_lane_distance(sw['handle'],'15m','measurements.sw.last_low.price','measurements.sw.last_low.confirmed_close_ms',symbols=syms)
            rawlow=r.store.load(low['handle'])['rows'];assert low['coverage']['evaluated']==3
            for row in r.store.load(sw['handle'])['rows']:assert row['measurements']['sw']['last_low']['type']=='L'
            # Regression: 15m ATR known 30 minutes after the 4h observation is inadmissible.
            causal_syms=['BTCUSDT','SUIUSDT']
            csw=r.batch_measure('4h',[{'op':'strict_swings_causal','as':'sw','args':{'k':3}}],symbols=causal_syms)
            causal_checks=[]
            for lane,expected in [('15m','invalid'),('4h','evaluated')]:
                scale=r.directional_references(lane,['4h'],atr_length=14,symbols=causal_syms)
                joined=r.join_results([csw['handle'],scale['handle']],symbols=causal_syms)
                result=r.cross_lane_distance(joined['handle'],'4h','table1.measurements.sw.last_low.price','table1.measurements.sw.last_low.confirmed_close_ms','table2.atr_scale.atr',symbols=causal_syms)
                for row in r.store.load(result['handle'])['rows']:
                    assert row['status']==expected,(lane,row)
                    if expected=='invalid':assert 'ATR source missing timestamp or later' in row['measurement']['reason']
                    causal_checks.append(dict(symbol=row['symbol'],atr_lane=lane,status=row['status']))
            doc=r.retained_document('basis/basis_summary.json');assert doc['status']=='evaluated'
            r.render_report('Technical fixture only.\n\n{{table:refs}}',{'refs':{'handle':low['handle'],'columns':['symbol','reference_lane','measurement.reference_price']}},evidence_handles=handles+[refs['handle'],doc['handle']]);prov=json.loads((r.root/'report_evidence.json').read_text());assert prov['context_inputs']['market_context']['status']=='provided' and prov['context_inputs']['c02_output']['status']=='provided' and sw['handle'] in prov['evidence_handles'] and doc['handle'] in prov['evidence_handles']
            result=dict(status='pass',mode='archive reconstruction; not strict replay or autonomous research acceptance',cutoff_ms=obj['cutoff_ms'],eligible=520,cohort=50,futures_series=150,spot_series=6,positioning_entries=59,snapshot_coverage=snapshots,funding_cadence=cadence,positioning_coverage=pos,futures_measurement_coverage=universe_px['coverage'],spot_perp_independent_checks=spot_checks,spot_perp_values=spot_values,directional_reference_symbols=50,directional_low_references=[{'symbol':x['symbol'],'reference_price':x['measurement']['reference_price']} for x in rawlow],causal_atr_checks=causal_checks,provenance_handles=len(prov['evidence_handles']),novel_python_enabled=r.runner.available,network_calls=0,model_runs=0,elapsed_s=round(time.perf_counter()-start,3))
        finally:r.close()
    print(json.dumps(result,indent=2,ensure_ascii=False))

if __name__=='__main__':main()
