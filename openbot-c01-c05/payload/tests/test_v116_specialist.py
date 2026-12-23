"""Authenticated specialist extension: offline mocked transport + retained qualification replay."""
import copy, json, os, sys, tempfile, unittest, urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
import basis_specialist as b
from c03_evidence import ResultStore
from c03_research import Research
from c03_acquisition import SharedLedger

F=json.loads((Path(__file__).parent/'fixtures'/'basis_replay.json').read_text())
K=F['btc_profile']['binance_kline'];START=K['open_ms'];END=K['close_ms']+1
SLICES=F['btc_profile']['five_3m']

class Profile(unittest.TestCase):
    def test_retained_btc_reconciles(self):
        chunks=[]
        for i,v in enumerate(SLICES):
            rows,status=b.window_check(v,'BTCUSDT','futures',START+i*180000,START+(i+1)*180000,10)
            self.assertEqual(status,'provider_complete');chunks.append(rows)
        m=b.merge_profile(chunks,10)
        self.assertEqual((m['total'],m['buy'],m['sell'],m['poc'],m['val'],m['vah'],len(m['rows'])),(5252.189,2432.305,2819.884,42490,42490,42650,28))
    def test_truncation_and_cap(self):
        x=F['truncated_eth'];self.assertEqual(b.window_check(x,'ETHUSDT','futures',START,END,x['items'][0]['bucketSize'])[1],'price_levels_truncated')
        self.assertEqual(b.window_check(F['capped_btc'],'BTCUSDT','futures',START,END,10)[1],'trade_cap_or_incomplete')
    def test_corrupted_buckets_and_wrong_source(self):
        for field,value in [('symbol','ETHUSDT'),('exchange','bybit'),('from','2020-01-01T00:00:00Z'),('bucketSize',20),('levelsShown',0),('buyVolume',-1)]:
            x=copy.deepcopy(SLICES[0]);x['items'][0][field]=value;self.assertIsNone(b.window_check(x,'BTCUSDT','futures',START,START+180000,10)[0])
    def test_adaptive_split_does_not_merge_parent(self):
        calls=[]
        def fake(a,z):
            calls.append((a,z));i=(a-START)//180000
            if z-a>180000:return F['capped_btc'],'parent'
            x=copy.deepcopy(SLICES[i]);v=x['items'][0];v['requestedMinutes']=(z-a)//60000;v['from']=b.datetime.fromtimestamp(a/1000,b.timezone.utc).isoformat();v['to']=b.datetime.fromtimestamp(z/1000,b.timezone.utc).isoformat();return x,str(a)
        chunks,failed,handles,ok=b.acquire_profile(fake,START,START+360000,10,'BTCUSDT','futures',initial_minutes=6,workers=1)
        self.assertTrue(ok);self.assertEqual(len(chunks),2);self.assertEqual(len(handles),3);self.assertFalse(failed)
        self.assertEqual(calls[0],(START,START+360000));self.assertEqual(chunks[0][1],chunks[1][0])
    def test_one_minute_cap_is_partial(self):
        c,f,h,ok=b.acquire_profile(lambda a,z:(F['capped_btc'],'partial'),START,START+60000,10,'BTCUSDT','futures',workers=1)
        self.assertFalse(ok);self.assertFalse(c);self.assertEqual(f[0]['reason'],'trade_cap_or_incomplete')
    def test_stop_preserves_unattempted_scope(self):
        c,f,h,ok=b.acquire_profile(lambda a,z:({'isError':True,'reason':'BASIS_ROUTE_STOPPED','items':[]},'blocked'),START,END,10,'BTCUSDT','futures',initial_minutes=3,workers=1)
        self.assertFalse(ok);self.assertEqual(len(f),5);self.assertEqual(len(h),1)

class Response:
    def __init__(self,result,rid,sid=None):self.headers={'Mcp-Session-Id':sid} if sid else {};self.payload=json.dumps({'jsonrpc':'2.0','id':rid,'result':result}).encode()
    def read(self,n):return self.payload[:n]
    def __enter__(self):return self
    def __exit__(self,*a):pass
class Opener:
    def __init__(self,auth=True):self.calls=[];self.auth=auth;self.fail=None
    def open(self,req,timeout):
        v=json.loads(req.data);self.calls.append((v,dict(req.header_items())))
        method=v['method'];name=v['params'].get('name')
        if self.fail and method=='tools/call' and name!='live_connect':raise urllib.error.HTTPError(b.ENDPOINT,self.fail,'test',{},None)
        if method=='initialize':return Response({'protocolVersion':b.PROTOCOL},v.get('id'),'private-session')
        if method=='notifications/initialized':return Response({},None)
        if method=='tools/list':return Response({'tools':[{'name':'market_dominance','annotations':{'readOnlyHint':True},'inputSchema':{'properties':{}}}]},v['id'])
        if name=='live_connect':return Response({'isError':True,'content':[{'type':'text','text':'Live MCP is not on in Basis. Ask the person to open Live MCP in the Basis terminal and press Start.' if self.auth else 'Pass the code shown in Live MCP in Basis.'}]},v['id'])
        return Response({'content':[{'type':'text','text':'{"value":1,"secret":"test-key-A","session":"private-session"}'}]},v['id'])

class Transport(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name);self.env=patch.dict(os.environ,{'BASIS_API_KEY':'test-key-A','BASIS_API_KEY2':'test-key-B'});self.env.start();self.addCleanup(self.env.stop)
    def test_session_reuse_auth_each_request_and_scrub(self):
        o=Opener();r=b.BasisRoute(self.root,'run',{},o);x=r.call('market_dominance',{});self.assertEqual(len(o.calls),5);self.assertNotIn('test-key-A',json.dumps(x));self.assertNotIn('private-session',json.dumps(x))
        b.BasisRoute(self.root,'run',{},o).call('market_dominance',{});self.assertEqual(len(o.calls),6)
        self.assertTrue(all(h.get('Authorization')=='Bearer test-key-A' for _,h in o.calls));self.assertEqual(b.read(r.daily)['http_attempts'],6);self.assertEqual(b.read(r.daily)['analytical_attempts'],2)
    def test_invalid_key_no_anonymous_fallback(self):
        o=Opener(False);r=b.BasisRoute(self.root,'run',{},o)
        with self.assertRaisesRegex(RuntimeError,'AUTHENTICATION_NOT_ESTABLISHED'):r.call('market_dominance',{})
        self.assertEqual(len(o.calls),3)
        with self.assertRaisesRegex(RuntimeError,'ROUTE_STOPPED'):b.BasisRoute(self.root,'run',{},o).call('market_dominance',{})
        self.assertEqual(len(o.calls),3)
    def test_both_aliases_share_budget_atomic(self):
        a=b.BasisRoute(self.root,'a',{'daily_http_limit':7});c=b.BasisRoute(self.root,'b',{'key_alias':'BASIS_API_KEY2','daily_http_limit':7})
        def reserve(i):
            try:(a if i%2 else c).reserve('analytical');return True
            except RuntimeError:return False
        with ThreadPoolExecutor(max_workers=8) as ex:result=list(ex.map(reserve,range(20)))
        self.assertEqual(sum(result),7);self.assertEqual(b.read(a.daily)['http_attempts'],7)
    def test_429_route_stop_does_not_affect_native(self):
        o=Opener();r=b.BasisRoute(self.root,'run',{},o);r.connect();o.fail=429
        n=SharedLedger(self.root/'native.json',run_id='n',max_attempts=2)
        with self.assertRaisesRegex(RuntimeError,'HTTP_429'):r.call('market_dominance',{})
        with self.assertRaisesRegex(RuntimeError,'ROUTE_STOPPED'):r.call('market_dominance',{})
        n.reserve_attempt();self.assertEqual(n.summary()['total_attempts'],1)
        with self.assertRaisesRegex(RuntimeError,'COOLDOWN'):b.BasisRoute(self.root,'other',{'key_alias':'BASIS_API_KEY2'}).reserve('analytical')
    def test_prior_usage_seed_and_day_reset(self):
        r=b.BasisRoute(self.root,'r',{'daily_http_limit':5,'prior_usage_today':4,'prior_usage_utc_day':b.utc_day()});r.reserve('analytical')
        with self.assertRaisesRegex(RuntimeError,'DAILY_LOCAL'):r.reserve('analytical')
        with patch.object(b,'utc_day',return_value='2099-01-01'):r.reserve('analytical');self.assertEqual(b.read(r.daily)['http_attempts'],1)
    def test_read_only_allowlist(self):
        r=b.BasisRoute(self.root,'r',{},Opener())
        with self.assertRaises(ValueError):r.call('drawing_add',{})
        self.assertFalse(r.daily.exists())

class Integration(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);root=Path(self.tmp.name)
        r=Research.__new__(Research);r.root=root/'results_root';r.root.mkdir();r.store=ResultStore(r.root/'results');r.run_id='fixture';r.cutoff=END-1;r.position_manifest_sha=None;r.evidence=Mock();r.evidence.manifest_sha='fixture_sha';r.evidence.mode='live_closed';r.evidence.receipt_info=None;r.evidence.obj={'source':'fixture'};r.config={'basis_enabled':True,'basis_qualified_tools':['orderflow_read'],'basis_policy':{'workers':2},'basis_private_root':str(root/'private')};r.get=Mock(side_effect=lambda s,l,m:{'status':'evaluated','rows':[dict(t=START,ct=END-1,v=K['v'],tb=K['tb_base'])],'sha256':'reference'} if l=='15m' else {'status':'unavailable','rows':[]});self.r=r
        clock=patch('c03_research.time.time',return_value=(END+3600000)/1000);clock.start();self.addCleanup(clock.stop)
        route=Mock();route.secret='fixture';route.call.side_effect=lambda name,args:SLICES[(args['endTime']-START)//180000-1];r._basis_route=Mock(return_value=route);self.route=route
    def test_profile_reconstruction_and_cache_reuse(self):
        r=self.r
        with self.assertRaisesRegex(RuntimeError,'Basis is permanently excluded'):
            r.basis_profile('BTCUSDT',START,END,10,initial_minutes=3)
        self.assertEqual(self.route.call.call_count,0)
        # Historical stored Basis artifacts remain auditable and inspectable via basis_detail
        raw_h=r.store.put([{'symbol':'BTCUSDT','status':'evaluated','value':SLICES[0]}],{'tool':'basis_specialist','name':'orderflow_read','family':'footprint','run_id':r.run_id,'cutoff_ms':r.cutoff,'manifest_sha256':'fixture_sha','specialist_status':'evaluated','reused':False})['handle']
        prof_h=r.store.put([{'symbol':'BTCUSDT','price':i,'status':'evaluated'} for i in range(28)],{'tool':'basis_profile','name':'basis_profile','family':'volume_profile','run_id':r.run_id,'cutoff_ms':r.cutoff,'manifest_sha256':'fixture_sha','specialist_status':'complete_reconciled','reused':True,'handles':[raw_h],'summary':{'total':K['v']}})['handle']
        audit=b.audit(r.store,r.run_id,r.cutoff,'fixture_sha',[{'scope':'run','family':'volume_profile','handles':[prof_h]}],[prof_h])
        self.assertTrue(any(x['status']=='acquired_or_reused' for x in audit['responsibilities']))
        self.assertTrue(any(x['reused'] for x in audit['attempts']))
        detail=r.basis_detail(raw_h,'items.0.footprint',limit=2);self.assertEqual(len(detail['items']),2);self.assertEqual(detail['next_offset'],2)
    def test_partial_no_full_metrics(self):
        self.route.call.side_effect=RuntimeError('BASIS_ROUTE_STOPPED')
        with self.assertRaisesRegex(RuntimeError,'Basis is permanently excluded'):
            self.r.basis_profile('BTCUSDT',START,END,10,initial_minutes=3)
        self.assertEqual(self.route.call.call_count,0)
    def test_discrepancy_not_reconciled(self):
        self.r.get=Mock(return_value={'status':'evaluated','rows':[dict(t=START,ct=END-1,v=K['v']+10,tb=K['tb_base'])],'sha256':'different'})
        with self.assertRaisesRegex(RuntimeError,'Basis is permanently excluded'):
            self.r.basis_profile('BTCUSDT',START,END,10,initial_minutes=3)
        self.assertEqual(self.route.call.call_count,0)
    def test_unsubstantiated_report_review_flagged(self):
        a=b.audit(self.r.store,'fixture',END-1,'fixture_sha',[{'scope':'run','family':'footprint','handles':['bad']}],[])
        self.assertTrue(all(x['status']=='omitted_or_unsubstantiated' for x in a['responsibilities']))

    def test_unavailable_report_still_publishes(self):
        r=self.r; r.ledger=None;r.context=Mock(return_value={'inputs':{}})
        with self.assertRaisesRegex(RuntimeError,'Basis is permanently excluded'):
            r.basis_specialist('orderflow_read',{'symbol':'BTCUSDT'})
        self.assertEqual(self.route.call.call_count,0)
        # Historical unavailable specialist handle still audits and publishes cleanly
        h=r.store.put([{'symbol':'BTCUSDT','status':'unavailable','reason':'BASIS_RETIRED'}],{'tool':'basis_specialist','name':'orderflow_read','family':'footprint','run_id':r.run_id,'cutoff_ms':r.cutoff,'manifest_sha256':'fixture_sha','specialist_status':'unavailable','reused':False})['handle']
        report=r.render_report('Native evidence remains usable.',specialist_review=[{'scope':'run','family':'footprint','handles':[h,'invalid-handle']}])
        self.assertEqual(report['status'],'written');ev=json.loads((r.root/'report_evidence.json').read_text());self.assertIn(h,ev['evidence_handles']);self.assertTrue(any(x['family']=='footprint' and x['status']=='attempted_unavailable' for x in ev['specialist_audit']['responsibilities']))
        self.assertIn('Native evidence remains usable.',(r.root/'C03_RESEARCH.md').read_text())
    def test_worker_selected_profile_rows_only(self):
        r=self.r
        with self.assertRaisesRegex(RuntimeError,'Basis is permanently excluded'):
            r.basis_profile('BTCUSDT',START,END,10,initial_minutes=3)
        h=r.store.put([{'symbol':'BTCUSDT','price':i,'status':'evaluated'} for i in range(28)],{'tool':'basis_profile','name':'basis_profile','family':'volume_profile','run_id':r.run_id,'cutoff_ms':r.cutoff,'manifest_sha256':'fixture_sha','specialist_status':'complete_reconciled','reused':False,'summary':{'total':K['v']}})['handle']
        r.evidence.scope.return_value=['BTCUSDT'];r.evidence.metadata={};r.runner=Mock();r.runner.available=True;r.runner.run.return_value={'BTCUSDT':{'status':'evaluated','delta':-387.579}}
        result=r.run_local_python('result={}',symbols=['BTCUSDT'],lanes=['15m'],basis_handles=[h]);extra=r.runner.run.call_args.kwargs['extra'];self.assertEqual(len(extra['inputs']['BTCUSDT']['basis:'+h]['rows']),28)
        retained=r.store.load(result['handle']);self.assertNotIn('rows',retained['rows'][0]['inputs']['basis:'+h]);self.assertEqual(retained['provenance']['handles'],[h])

if __name__=='__main__':unittest.main()
