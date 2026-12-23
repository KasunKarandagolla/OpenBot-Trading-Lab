"""Trusted operator CLI. No API requests unless the explicit acquire command is used."""
import argparse
import json
from pathlib import Path
import time
import c03_acquisition as acq
from c03_evidence import prepare_manifest,write_json,write_live_receipt,digest,LANES
from c03_research import Research


from c03_retained import load_scope, prepare_c01_archive, prepare_c01_live, position_entries


def main():
    p=argparse.ArgumentParser();sub=p.add_subparsers(dest='cmd',required=True)
    prep=sub.add_parser('prepare',help='build evidence manifest from explicit retained history scope');
    for name in ('history-dir','scope','output'):prep.add_argument('--'+name,required=True)
    prep.add_argument('--metadata-file');prep.add_argument('--cutoff-ms',type=int,required=True);prep.add_argument('--mode',choices=['archive_reconstruction','live_closed','strict_asof'],default='archive_reconstruction');prep.add_argument('--available-ms',type=int)
    archive=sub.add_parser('prepare-c01',help='stage actual C01 archive (reconstruction only)');archive.add_argument('--evidence-dir',required=True);archive.add_argument('--output',required=True);archive.add_argument('--scope',choices=['cohort','universe'],required=True)
    stage=sub.add_parser('stage-c01-live',help='stage owner-verified live C01 evidence with trusted acquisition receipt')
    for name in ('evidence-dir','output','run-id','acquisition-report','receipt-output'):stage.add_argument('--'+name,required=True)
    stage.add_argument('--scope',choices=['cohort','universe'],required=True);stage.add_argument('--market-context');stage.add_argument('--forbid-parent')
    pos=sub.add_parser('prepare-positioning',help='index approved retained OI/funding files, no network')
    for name in ('position-dir','scope','output'):pos.add_argument('--'+name,required=True)
    pos.add_argument('--available-ms',type=int)
    live=sub.add_parser('acquire',help='EXPLICIT owner-authorized public Binance acquisition')
    for name in ('scope','history-dir','output'):live.add_argument('--'+name,required=True)
    live.add_argument('--max-attempts',type=int,required=True);live.add_argument('--weight-cap',type=int,required=True);live.add_argument('--workers',type=int,default=4)
    live.add_argument('--depths',required=True,help='JSON object mapping lanes to requested bars');live.add_argument('--lanes',nargs='+',choices=LANES,required=True)
    live.add_argument('--prior-history-dir');live.add_argument('--prior-cutoff-ms',type=int);live.add_argument('--run-id');live.add_argument('--receipt-output');live.add_argument('--ledger');live.add_argument('--authorize-public-network',action='store_true',required=True)
    status=sub.add_parser('status');status.add_argument('--config',required=True)
    header=sub.add_parser('evidence-summary',help='objective evidence/capability header for C02/C03');header.add_argument('--config',required=True);header.add_argument('--output')
    a=p.parse_args()
    if a.cmd=='prepare':
        syms,meta=load_scope(a.scope,a.metadata_file);o=prepare_manifest(a.history_dir,syms,a.cutoff_ms,a.output,a.mode,a.available_ms,meta);print(json.dumps({'manifest':a.output,'symbols':len(syms),'entries':len(o['entries'])}));return
    if a.cmd=='prepare-c01':
        o=prepare_c01_archive(a.evidence_dir,a.output,a.scope);print(json.dumps({'manifest':a.output,'symbols':len(o['symbols']),'futures_series':len(o['entries']),'spot_series':len(o['spot_entries']),'positioning_series':len(o['positioning_entries'])}));return
    if a.cmd=='stage-c01-live':
        forbidden=(a.forbid_parent,) if a.forbid_parent else ()
        o,rec=prepare_c01_live(a.evidence_dir,a.output,a.scope,a.run_id,a.acquisition_report,a.receipt_output,market_context_path=a.market_context,forbidden_parents=forbidden)
        print(json.dumps({'manifest':a.output,'receipt':a.receipt_output,'run_id':rec['run_id'],'cutoff_ms':rec['cutoff_ms'],'symbols':len(o['symbols']),'futures_series':len(o['entries']),'spot_series':len(o['spot_entries']),'positioning_series':len(o['positioning_entries'])}));return
    if a.cmd=='prepare-positioning':
        syms,_=load_scope(a.scope);entries=position_entries(a.position_dir,syms,a.available_ms)
        write_json(a.output,{'entries':entries});print(json.dumps({'entries':len(entries),'manifest':a.output}));return
    if a.cmd in ('status','evidence-summary'):
        config=json.loads(Path(a.config).read_text(encoding='utf-8-sig'))
        # Header generation never enables transport or performs provider requests. Capability flags reflect configured authorization; no qualification claims.
        r=Research(config)
        try:
            result=r.capabilities() if a.cmd=='status' else r.evidence_summary()
            if a.cmd=='evidence-summary' and a.output:write_json(a.output,result)
            print(json.dumps(result,indent=2,ensure_ascii=False))
        finally:r.close()
        return
    if not a.authorize_public_network:raise ValueError('owner authorization required')
    syms,meta=load_scope(a.scope);dest=Path(a.history_dir)
    if dest.exists() and any(dest.iterdir()):raise ValueError('use new empty run history directory')
    dest.mkdir(parents=True,exist_ok=True)
    run_id=a.run_id or f'live-{int(time.time())}'
    client=acq.public_client(a.max_attempts,a.weight_cap,ledger_path=a.ledger,run_id=run_id)
    try:
        acq_start=int(time.time()*1000)
        cutoff=int(client.get('/fapi/v1/time',{},tag='primary_server_cutoff')['serverTime'])
        # Exchange eligibility independently verified at retrieval; include only requested valid symbols.
        universe=acq.acquire.parse_exchange_universe(client.get('/fapi/v1/exchangeInfo',{},tag='eligible_universe'))
        if not set(syms)<=set(universe['eligible']):raise ValueError('scope contains ineligible instrument')
        meta={s:universe['metadata'][s] for s in syms}
        rep=acq.acquire_histories(client,syms,a.lanes,cutoff,dest,a.prior_history_dir,a.prior_cutoff_ms,json.loads(a.depths),a.workers)
        acq_end=int(time.time()*1000)
        write_json(dest/'acquisition.json',{'cutoff_ms':cutoff,'results':[dict(symbol=s,lane=l,**r) for (s,l),r in rep['results'].items() if r],'errors':rep['errors'],'unpublished':rep['unpublished'],'attempts':rep['attempts'],'stopped':rep['stopped'],'receipts':client.calls,'retrieved_ms':acq_end})
        man=prepare_manifest(dest,syms,cutoff,a.output,'live_closed',acq_end,meta,run_id=run_id)
        rec_out=a.receipt_output or str(Path(a.output).with_name('acquisition_receipt.json'))
        write_live_receipt(rec_out,run_id,cutoff,acq_start,acq_end,a.output,man)
        print(json.dumps({'manifest':a.output,'receipt':rec_out,'run_id':run_id,'cutoff_ms':cutoff,'status':rep['status'],'attempts':client.attempts,'unpublished':rep['unpublished']},ensure_ascii=False))
    finally:client.transport.close()

if __name__=='__main__':main()
