"""Offline technical compatibility check using the retained V-NATIVE-01 ZIP.
No model, provider request or reference-output matching. This is not practical C03 acceptance.
"""
import argparse
import json
import math
from pathlib import Path
import sys
import tempfile
import time
import zipfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
from c03_evidence import prepare_manifest
from c03_research import Research


def main():
    p=argparse.ArgumentParser();p.add_argument('--archive',required=True);p.add_argument('--cutoff-ms',required=True,type=int);a=p.parse_args()
    start=time.perf_counter()
    with tempfile.TemporaryDirectory() as td:
        root=Path(td);hist=root/'history';hist.mkdir();symbols=set()
        with zipfile.ZipFile(a.archive) as z:
            for n in z.namelist():
                if '/histories/cold_csv/' not in n or not n.endswith('.csv'):continue
                name=Path(n).name
                if not name.startswith('klines_'):continue
                s,l=name[len('klines_'):-4].rsplit('_',1);symbols.add(s);(hist/name).write_bytes(z.read(n))
        if not symbols:raise ValueError('No V-NATIVE-01 cold histories found')
        manifest=root/'manifest.json';prepare_manifest(hist,sorted(symbols),a.cutoff_ms,manifest)
        r=Research({'manifest':str(manifest),'output_dir':str(root/'results')})
        results={};checks=0;total_bars=0
        try:
            for lane in ('4h','1h','15m'):
                obj=r.batch_measure(lane,[{'op':'returns_at','as':'move','args':{'n':16}},{'op':'vwap','as':'value','args':{'method':'quote_base','last_n':16}},{'op':'wilder_atr','as':'atr','args':{'length':14}}]);rows=r.store.load(obj['handle'])['rows'];results[lane]=obj['coverage']
                for row in rows:
                    raw=r.get(row['symbol'],lane)['rows'];assert row['status']=='evaluated';total_bars+=len(raw)
                    vals=row['measurements'];expected=(raw[-1]['c']/raw[-17]['c']-1)*100
                    assert math.isclose(vals['move']['ret_pct'],expected,abs_tol=5.1e-5,rel_tol=1e-10);checks+=1
                    last=raw[-16:];expected=sum(v['qv'] for v in last)/sum(v['v'] for v in last)
                    assert math.isclose(vals['value']['vwap'],expected,rel_tol=1e-12);checks+=1
                    tr=[raw[0]['h']-raw[0]['l']]+[max(b['h']-b['l'],abs(b['h']-a['c']),abs(b['l']-a['c'])) for a,b in zip(raw,raw[1:])]
                    expected=sum(tr[:14])/14
                    for x in tr[14:]:expected=(expected*13+x)/14
                    assert math.isclose(vals['atr']['atr'],expected,rel_tol=1e-12,abs_tol=1e-14);checks+=1
        finally:r.close()
    print(json.dumps({'mode':'offline retained-data technical compatibility only','symbols':len(symbols),'series':sum(x['requested'] for x in results.values()),'bars':total_bars,'arithmetic_checks':checks,'coverage':results,'elapsed_s':round(time.perf_counter()-start,3),'network_calls':0,'model_runs':0},indent=2))

if __name__=='__main__':main()
