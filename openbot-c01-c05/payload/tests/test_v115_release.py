"""Portable tests of final T02 corrections; synthetic fixture, no network or external paths."""
import json, hashlib, subprocess, tempfile, sys, unittest
from pathlib import Path
from unittest.mock import patch, Mock
RUNTIME=Path(__file__).resolve().parents[1]/'runtime'
sys.path.insert(0,str(RUNTIME))
import c01_routine as routine
import c03_acquisition as acq
import comp01_acquire as acquire
import comp01_core as core
import c03_research as research
from c03_evidence import write_json,digest
from test_v11 import bars
import test_v11 as v11
from c03_retained import prepare_c01_archive,prepare_c01_live

class RoutineRegression(unittest.TestCase):
    def test_full_routine_movers_digest_and_manifest(self):
        syms=['BTCUSDT','ETHUSDT','ZZZUSDT','AAAUSDT','BADUSDT'];cut=200*core.IV_MS['4h']-1
        raw={ 'server_time':{'serverTime':cut}, 'exchange_info':{'symbols':[dict(symbol=s,status='TRADING',contractType='PERPETUAL',quoteAsset='USDT',marginAsset='USDT',underlyingType='COIN',onboardDate=0) for s in syms]}, 'ticker24h':[dict(symbol=s,quoteVolume=str(100-i),priceChangePercent=v,lastPrice='10') for i,(s,v) in enumerate(zip(syms,['-2','3','3','0','NaN']))], 'premium_all':[dict(symbol=s,markPrice='10',indexPrice='10',lastFundingRate='0.0001',time=cut+100,nextFundingTime=cut+1000) for s in syms], 'funding_info':[dict(symbol=s,fundingIntervalHours=4) for s in syms] }
        def snaps(client,out):
            for k,v in raw.items():write_json(out/(k+'.json'),v)
            return dict(**raw,cutoff_ms=cut,watermarks_utc={'server_time':'1970-02-03T07:59:59Z','premium_all':'1970-02-03T08:00:00Z'})
        def histories(client,symbols,lanes,cutoff,out,spot=False,**kwargs):
            results={}
            for i,s in enumerate(symbols):
                for l in lanes:
                    step=core.IV_MS[l];n=60;end=((cutoff+1)//step)*step;rr=bars([10+i+j*.01+(j%3)*.04 for j in range(n)],step,end-n*step)
                    core.save_klines_csv(str(out/(('spot_' if spot else '')+f'klines_{s}_{l}.csv')),rr,cutoff)
                    results[s,l]={'published':True,'bars':n}
            return dict(status='ok',errors=[],unpublished=[],stopped=False,attempts=0,results=results)
        client=Mock();client.ledger=None;client.get.side_effect=lambda path,params,tag=None: {'serverTime':cut} if path.endswith('/time') else dict(symbol=params['symbol'],lastPrice='10',quoteVolume='100',priceChangePercent='1')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);ev=root/'evidence'
            with patch.object(acq,'public_client',return_value=client),patch.object(acquire,'fetch_binance_snapshots',side_effect=snaps),patch.object(acq,'acquire_histories',side_effect=histories),patch.object(acq,'acquire_spot_histories',side_effect=lambda *a,**kw:histories(*a,spot=True,**kw)),patch.object(acq,'positioning',side_effect=RuntimeError('synthetic unavailable')):
                rep=routine.run_c01_routine(ev,'regression',root/'ledger',top_n=5)
            u=json.loads((ev/'analysis/universe_analysis.json').read_text());self.assertEqual(u['cohort_top10_movers_down'],[['BTCUSDT',-2.0],['AAAUSDT',0.0],['ETHUSDT',3.0],['ZZZUSDT',3.0]])
            self.assertEqual(u['cohort_top10_movers_up'],list(reversed(u['cohort_top10_movers_down'])))
            rel='analysis/c01_digest.json'; self.assertEqual(rep['file_sha256'][rel],digest(ev/rel)); d=json.loads((ev/rel).read_text());self.assertEqual(len(d['overview']['benchmarks']['rows']),6);self.assertEqual(len(d['overview']['broad']['rows']),6);self.assertEqual(d['overview']['universe']['coverage_summary']['n_ok'],15)
            man=root/'manifest.json';rec=root/'receipt.json';prepare_c01_live(ev,man,'universe','regression',ev/'acquisition_report.json',rec)
            self.assertIn(rel,json.loads(man.read_text())['document_entries']);r=research.Research(dict(manifest=str(man),acquisition_receipt=str(rec),output_dir=str(root/'out')));self.addCleanup(r.close)
            x=r.retained_document(rel,'overview');self.assertEqual(x['status'],'evaluated');self.assertIn('value',x)

class TransportAndPresentation(unittest.TestCase):
    def setUp(self):
        f=v11.ArchiveTests();f.setUp();self.addCleanup(f.tearDown);self.f=f
        m=f.root/'rc2_manifest.json';prepare_c01_archive(f.ev,m,'universe');self.cfg={'manifest':str(m),'output_dir':str(f.root/'rc2_out')};self.cfp=f.root/'cfg.json';write_json(self.cfp,self.cfg);self.r=research.Research(self.cfg);self.addCleanup(self.r.close)
    def cli(self,tool,payload,flags=None):
        return subprocess.run([sys.executable,str(RUNTIME/'c03_tool.py'),'--config',str(self.cfp),'call',tool,*(flags or ['--args-stdin'])],input=payload,capture_output=True,timeout=30)
    def test_stdin_utf8_bom_and_exclusive_modes(self):
        p=self.cli('context',b'\xef\xbb\xbf{"include_text":false}\r\n');self.assertEqual(p.returncode,0,p.stderr);self.assertIn('inputs',json.loads(p.stdout))
        p=self.cli('context',b'{}',['--args-stdin','--args-json','{}']);self.assertNotEqual(p.returncode,0)
        p=self.cli('context',b'[]');self.assertNotEqual(p.returncode,0)
    def test_crlf_raw_sha_and_pagination(self):
        mc=self.f.root/'ctx.md';raw=b'\xef\xbb\xbf# Fresh\r\nContext\r\n';mc.write_bytes(raw);r=research.Research(dict(self.cfg,market_context=str(mc),market_context_sha256=hashlib.sha256(raw).hexdigest()));self.addCleanup(r.close)
        a=r.context_text('market_context',0,5);b=r.context_text('market_context',a['next_offset'],100);self.assertEqual(a['text']+b['text'],'# Fresh\nContext\n');self.assertEqual(a['sha256'],hashlib.sha256(raw).hexdigest());self.assertEqual(mc.read_bytes(),raw)
    def test_compact_exact_values_and_byte_paging_report_unaffected(self):
        rows=[dict(symbol=f'S{i}',status='evaluated',value=i/7,wide='x'*700) for i in range(30)]
        h=self.r.store.put(rows,self.r.provenance('test_fixture'))['handle'];off=0;allrows=[]
        while off is not None:
            v=self.r.inspect_result_table(h,columns=['symbol','value','wide'],format='compact',limit=30,offset=off,max_bytes=4500)
            self.assertEqual(v['matching_rows'],30);self.assertLessEqual(len(json.dumps(v,ensure_ascii=False,separators=(',',':')).encode()),4500);allrows.extend(v['rows']);off=v['next_offset']
        self.assertEqual(allrows,[[x['symbol'],x['value'],x['wide']] for x in rows]);self.assertEqual(v['available_column_count'],4);self.assertNotIn('available_columns',v);self.assertIn('wide',self.r.inspect_result_table(h,columns=['symbol'],format='compact',include_schema=True)['available_columns']);self.assertEqual(self.r.inspect_result_table(h,columns=['symbol','value'],format='json',limit=30)['rows'][17]['value'],rows[17]['value'])
        cli=self.cli('inspect_result_table',json.dumps(dict(handle=h,columns=['symbol','value'],limit=30)).encode());self.assertEqual(cli.returncode,0,cli.stderr);self.assertEqual(json.loads(cli.stdout)['columns'],['symbol','value'])
        result=self.r.render_report('Report\n{{table:all}}',{'all':dict(handle=h,columns=['symbol','wide'],limit=30)});text=Path(result['path']).read_text();self.assertIn('30 displayed / 30 matching',text);self.assertIn('S29',text)


class PriorReuseRegression(unittest.TestCase):
    def test_published_prior_passed_to_next_acquisition_and_tamper_rejected(self):
        import test_v114_release as old
        import research_session as session
        f=old.Lifecycle();f.setUp();self.addCleanup(f.doCleanups);f.s['reuse_prior_histories']=True;f.s.update(comparative_discovery_required=False,comparative_discovery_bypass_reason='offline legacy lifecycle fixture; comparative policy covered separately')
        with patch.object(session.c01_routine,'run_c01_routine',f.fake_routine): first=session.start(f.s,True)
        Path(first['market_context_output']).write_text('prior context, not current conclusions',encoding='utf-8'); phase=session.attach(f.s,first['run_id'])
        r=research.Research(session.read(phase['config']));r.render_report('offline prior');r.close();session.finish(f.s,first['run_id'])
        with patch.object(session.c01_routine,'run_c01_routine',side_effect=f.fake_routine) as mocked: second=session.start(f.s,True)
        self.assertEqual(second['previous_context']['run_id'],first['run_id']);self.assertEqual(mocked.call_args.kwargs['prior_cutoff_ms'],first['cutoff_ms']);self.assertTrue(Path(mocked.call_args.kwargs['prior_history_dir']).is_dir())
        prior_hist=Path(mocked.call_args.kwargs['prior_history_dir']);next(prior_hist.glob('*.csv')).write_text('tampered',encoding='utf-8');self.assertIsNone(session.prior_run(f.s))

if __name__=='__main__':unittest.main()
