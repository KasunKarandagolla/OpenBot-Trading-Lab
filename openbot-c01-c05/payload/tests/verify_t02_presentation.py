"""Matched retained T02 evidence replay: exact values and compact transport, not live LLM acceptance."""
import argparse, json, hashlib, sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
from c01_digest import build_digest
from c03_evidence import inspect_table, ResultStore
from c03_research import Research

def wire(v):return len(json.dumps(v,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode('utf-8'))
def main():
    ap=argparse.ArgumentParser();ap.add_argument('--t02-dir',required=True);a=ap.parse_args();root=Path(a.t02_dir);m=json.loads((root/'ZIP_MANIFEST.json').read_text(encoding='utf-8'));assert all(hashlib.sha256((root/e['path']).read_bytes()).hexdigest()==e['sha256'] for e in m['files'])
    ev=root/'t02_run/c01_evidence';out=root/'t02_run/research/c03_out'
    f=lambda n:json.loads((ev/n).read_text(encoding='utf-8'))
    source_names=['analysis/universe_analysis.json','analysis/primary_btc_eth.json','analysis/broad_cohort_analysis.json']
    u,p,b=[f(n) for n in source_names];d=build_digest(u,p,b,f('spot/spot_summary.json'),f('positioning/oi_summary.json'),f('positioning/funding_history_summary.json'),f('raw/snapshot_summary.json')['watermarks_utc'])
    assert len(d['overview']['benchmarks']['rows'])==6 and len(d['overview']['broad']['rows'])==6
    # Compare display values with source rounded at the explicitly stated display precision.
    for row in d['overview']['benchmarks']['rows']:
        s,l=row[:2];assert row[4]==p[s][l]['last_close_ms'];assert row[5]==float(format(p[s][l]['last_close'],'.7g'));assert row[7]==float(format(p[s][l]['ret_16']['ret_pct'],'.7g'))
    syms=f('raw/cohort_top50.json')['cohort'];ticker={x['symbol']:x for x in f('raw/ticker24h.json')};moves=sorted([[s,float(ticker[s]['priceChangePercent'])] for s in syms],key=lambda x:(x[1],x[0]));assert moves[:10]==u['cohort_top10_movers_down'] and moves[-10:][::-1]==u['cohort_top10_movers_up']
    # Read-only view replay on actual saved handles. No Research live constructor or network.
    r=Research.__new__(Research);r.store=ResultStore(out/'results');checks=[]
    for line in (out/'c03_tool_trace.jsonl').read_text(encoding='utf-8').splitlines():
        call=json.loads(line)
        if call['tool']!='inspect_result_table' or call['is_error']:continue
        args=call['args'].copy();handle=args.pop('handle');args.pop('format',None);obj=r.store.load(handle);base=inspect_table(obj,format='json',**args);cols=list(base['rows'][0]) if base['rows'] else args.get('columns',[])
        expected=[[row.get(c) for c in cols] for row in base['rows']];rows=[];sizes=[];offset=args.pop('offset',0);remaining=args.pop('limit',20)
        while remaining>0:
            v=r.inspect_result_table(handle,format='compact',offset=offset,limit=remaining,**args);assert wire(v)<=12000;assert v['matching_rows']==base['matching_rows'] and v['coverage']==base['coverage'];assert v['columns']==cols or not expected
            rows.extend(v['rows']);sizes.append(wire(v));remaining-=v['returned_rows'];offset=v['next_offset'];
            if offset is None or not v['returned_rows']:break
        assert rows==expected,(handle,len(rows),len(expected));checks.append(dict(handle=handle,rows=len(rows),old_recorded_bytes=call['output_bytes'],new_total_wire_bytes=sum(sizes),new_pages=len(sizes),new_max_page_bytes=max(sizes)))
    large=[x for x in checks if x['old_recorded_bytes']>=40000]
    result=dict(status='pass',scope='offline presentation replay; no model or network, not token/time measurements',archive_files_verified=len(m['files']),movers_exact=True,original_three_analysis_files_bytes=sum((ev/n).stat().st_size for n in source_names),original_three_analysis_wire_bytes=sum(wire(f(n)) for n in source_names),digest_wire_bytes=wire(d),overview_wire_bytes=wire(d['overview']),episodes_wire_bytes=wire(d['episodes']),positioning_wire_bytes=wire(d['positioning']),successful_inspections_replayed=len(checks),large_inspections=len(large),large_old_recorded_bytes=sum(x['old_recorded_bytes'] for x in large),large_new_total_wire_bytes=sum(x['new_total_wire_bytes'] for x in large),max_new_page_bytes=max(x['new_max_page_bytes'] for x in checks),all_selected_rows_exact=True,checks=checks)
    print(json.dumps(result,indent=2))
if __name__=='__main__':main()
