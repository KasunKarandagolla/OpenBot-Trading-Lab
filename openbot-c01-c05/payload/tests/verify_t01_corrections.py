"""Replay retained T01 bytes through corrected publication/read path, no market or model calls.
The owner-staging interface is exercised in a temporary TEST namespace only.
This does not create a fresh acquisition or establish current market relevance.
"""
import argparse,json,sys,tempfile,shutil,subprocess
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
import c03_acquisition as acq
import comp01_core as core
from c03_research import Research
from c03_retained import prepare_c01_live
from c03_math import frozen_range_chronology
from c01_routine import select_positioning_baseline

def main():
    p=argparse.ArgumentParser();p.add_argument('--t01-dir',required=True);a=p.parse_args();t=Path(a.t01_dir).resolve()/'research';ev=t/'c01_evidence'; raw=ev/'raw';j=lambda n:json.loads((raw/n).read_text());report=json.loads((ev/'acquisition_report.json').read_text());cut=report['cutoff_ms'];cohort=j('cohort_top50.json')['cohort'];selection=select_positioning_baseline(cohort,j('ticker24h.json'),j('premium_all.json'),j('funding_info.json'));assert 'ARKUSDT' in selection and 'VTHOUSDT' in selection
    rows=core.load_klines_csv(ev/'klines'/'klines_TAOUSDT_1h.csv');fr=frozen_range_chronology(rows,24,6,cut);assert fr['ref_high']==152.20 and fr['close_counts']['closed_above_high_count']==0 and fr['first_event']['high']['edge_strictly_later']['post_response_closed_back_below_high_count']==4
    syms=['BARDUSDT','REDUSDT','TRUTHUSDT'];lanes=['4h','1h','15m'];results={}
    with tempfile.TemporaryDirectory() as td:
        root=Path(td);report['run_id']='offline-T01-test-only';rep=root/'test_report.json';rep.write_text(json.dumps(report));man=root/'manifest.json';rec=root/'receipt.json';out=root/'out';mc=t/'MARKET_CONTEXT.md'
        prepare_c01_live(ev,man,'universe',report['run_id'],rep,rec,market_context_path=mc)
        cfg=dict(manifest=str(man),acquisition_receipt=str(rec),run_id=report['run_id'],output_dir=str(out),market_context=str(mc),native_enabled=True,native_max_attempts=30,native_weight_cap=100)
        config=root/'config.json';config.write_text(json.dumps(cfg),encoding='utf-8-sig')
        def fake(client,symbols,lanes,cutoff,dest,**kwargs):
            found={}
            for s in symbols:
                for l in lanes:
                    matches=list((t/'c03_out'/'native_histories').glob(f'*/klines_{s}_{l}.csv'));assert len(matches)==1
                    shutil.copyfile(matches[0],dest/matches[0].name);found[(s,l)]=dict(published=True,status='ok')
            return dict(results=found,errors=[],unpublished=[],attempts=0,stopped=False)
        for lane in lanes:
            r=Research(cfg)
            try:
                with patch.object(acq,'acquire_histories',fake):r.acquire_more(lane,200,syms)
            finally:r.close()
            p=subprocess.run([sys.executable,str(Path(__file__).resolve().parents[1]/'runtime'/'c03_tool.py'),'--config',str(config),'call','batch_measure','--args-json',json.dumps(dict(lane=lane,symbols=syms,measurements=[dict(op='returns_at',args=dict(n=3))]))],capture_output=True,text=True,timeout=30,check=True)
            v=json.loads(p.stdout);assert v['coverage']['evaluated']==3;results[lane]=v['coverage']
        r=Research(cfg)
        try:
            header=r.evidence_summary();assert header['histories']['futures']['unique_usable_symbols']==53;assert header['histories']['futures']['usable_series']==159
            compact=r.context();assert 'text' not in compact['inputs']['market_context'];assert r.context(True)['inputs']['market_context']['text']==mc.read_text(encoding='utf-8-sig')
        finally:r.close()
    print(json.dumps(dict(status='pass',mode='offline fixture replay; simulated acquisition and temporary test receipt; no current market inference',cutoff_ms=cut,tao_ref_high=fr['ref_high'],tao_closes_above=fr['close_counts']['closed_above_high_count'],tao_strict_later_back_below=fr['first_event']['high']['edge_strictly_later']['post_response_closed_back_below_high_count'],routine_positioning_selection=selection,btw_selected='BTWUSDT' in selection,noncohort_cross_process=results,usable_futures_symbols=53,usable_futures_series=159,compact_context_bytes=len(json.dumps(compact).encode()),network_calls=0,model_calls=0),indent=2))
if __name__=='__main__':main()
