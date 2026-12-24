"""Owner-only collector synchronization/qualification. No automatic LLM or scheduler."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from active_research_lock import inspect_lease
from c03_acquisition import _file_lock
from collector_evidence import bind,cache_path,detect_schema
from research_session import settings,_state_dir

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--settings',required=True)
    sp=p.add_subparsers(dest='cmd',required=True);sp.add_parser('status')
    s=sp.add_parser('sync');s.add_argument('--authorize-public-network',action='store_true');s.add_argument('--limit',type=int,default=8)
    f=sp.add_parser('focus-qualification');f.add_argument('--authorize-public-network',action='store_true');f.add_argument('shard',type=int,choices=(0,1));f.add_argument('symbols',nargs='*');f.add_argument('--ttl',type=int,default=900)
    a=p.parse_args();cfg=settings(a.settings);state=_state_dir(cfg);db=cache_path(state)
    if a.cmd=='status':
        print(json.dumps(dict(enabled=cfg.get('collector_enabled',False),**bind(db))));return
    if detect_schema(db)=='v4':
        # The V4 Rust plugin owns sync/replication itself; the legacy V3 client
        # must never be pointed at a V4 database. Focus lane stays disabled.
        print(json.dumps({'status':'not_applicable_v4_plugin_managed','reason':'collector_v4_database_present; sync is owned by collector-plugin.exe and focus lane is disabled','production_routable':False}));return 2
    if cfg.get('collector_enabled') is not True or cfg.get('public_network_authorized') is not True or not a.authorize_public_network:
        raise PermissionError('explicit owner collector and public-network authorization required')
    if a.cmd=='sync' and not 1<=a.limit<=16:raise ValueError('sync limit 1..16')
    if a.cmd=='focus-qualification' and (len(a.symbols)>8 or len(set(a.symbols))!=len(a.symbols) or not 60<=a.ttl<=7200):
        raise ValueError('focus qualification bounds')
    state.mkdir(parents=True,exist_ok=True)
    with _file_lock(state/'collector_sync.lock',timeout_s=2):
        if inspect_lease(state)['locked']:raise PermissionError('active/uncertain research lease; no sync or focus changes')
        args=['sync','--limit',str(a.limit)] if a.cmd=='sync' else ['focus',str(a.shard),*a.symbols,'--ttl',str(a.ttl)]
        cmd=[sys.executable,str(Path(__file__).with_name('collector_client.py')),'--db',str(db),*args]
        # Never leak subprocess error output or credentials. Use the fixed
        # client path and environment-only secrets; timeout kills child safely.
        env=os.environ.copy();env['JACKAL_CACHE_MAX_MIB']=str(cfg.get('collector_cache_max_mib',2048))
        try:r=subprocess.run(cmd,env=env,capture_output=True,text=True,encoding='utf-8',timeout=120)
        except subprocess.TimeoutExpired:
            print(json.dumps({'status':'incomplete','reason':'collector_deadline_exceeded','production_routable':False}));return 2
        if r.returncode!=0:
            print(json.dumps({'status':'incomplete','reason':'collector_client_failed; check private configuration, server phase and cache health','production_routable':False}));return 2
        out=json.loads(r.stdout)
        if not isinstance(out,dict):raise ValueError('unexpected collector receipt')
        # Successful wire output contains only bounded result metadata, not raw data.
        if a.cmd=='sync':
            binding=bind(db)
            incomplete=binding.get('status')!='pinned' or any(v.get('limited') or v.get('evicted_before_fetch') for v in out.get('results',[]))
            print(json.dumps({'status':'sync_incomplete' if incomplete else 'sync_returned','sync':out,'binding':binding,'production_routable':False}))
            if binding.get('status')!='pinned':return 2
        else:
            print(json.dumps({'status':'focus_qualification_returned','focus':out,'production_routable':False}))
if __name__=='__main__':
    try:sys.exit(main())
    except (OSError,ValueError,PermissionError,TimeoutError,KeyError,TypeError):
        print(json.dumps({'status':'rejected','reason':'collector_admin_gate_or_configuration','production_routable':False}));sys.exit(2)
