"""RC1 targeted offline regressions. Network/model calls are never performed."""
import json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch, Mock
import test_v112_integration as b
import test_v11 as v11
import c03_acquisition as acq
import comp01_core as core
import c03_math as cm
from c03_evidence import digest,write_json,render_markdown
from c03_research import Research
from c03_retained import prepare_c01_live,prepare_c01_archive
from basis_accounted import AccountedBasis
import research_session as session

class Overlay(unittest.TestCase):
    def setUp(self):
        self.f=b.LiveReceiptTests();self.f.setUp();self.addCleanup(self.f.tearDown);f=self.f
        man=f.root/'manifest.json';rec=f.root/'receipt.json';prepare_c01_live(f.ev,man,'universe','run-test-001',f.acq_report,rec)
        self.cfg=dict(manifest=str(man),acquisition_receipt=str(rec),run_id='run-test-001',output_dir=str(f.out),native_enabled=True,native_max_attempts=10,native_weight_cap=100)
    def test_equal_length_persists_and_refreshes_even_same_mtime(self):
        r1=Research(self.cfg);r2=Research(self.cfg);self.addCleanup(r1.close);self.addCleanup(r2.close)
        rows=b.bars([10,11,12,13,14,15]*4,step=900000)
        def fake(client,syms,lanes,cutoff,dest,**kw):
            for s in syms:core.save_klines_csv(str(dest/f'klines_{s}_15m.csv'),rows,cutoff)
            return dict(results={(s,'15m'):dict(published=True,status='partial_valid') for s in syms},errors=[],unpublished=[],attempts=0,stopped=False)
        with patch.object(acq,'acquire_histories',fake):r1.acquire_more('15m',24,['ETHUSDT'])
        r2.refresh_overlay();self.assertEqual(r2.attempted_depth[('ETHUSDT','15m')],24)
        stamp=r1._index_path.stat().st_mtime_ns
        with patch.object(acq,'acquire_histories',fake):r1.acquire_more('15m',48,['ETHUSDT'])
        os.utime(r1._index_path,ns=(stamp,stamp));r2.refresh_overlay();self.assertEqual(r2.attempted_depth[('ETHUSDT','15m')],48)
        r3=Research(self.cfg);self.addCleanup(r3.close)
        with patch.object(acq,'acquire_histories',side_effect=AssertionError('duplicate fetch')):
            self.assertEqual(r3.acquire_more('15m',48,['ETHUSDT'])['acquisition_attempted_symbols'],[])
        self.assertEqual(len(r3.get('ETHUSDT','15m')['rows']),24)
    def test_empty_overlay_fails_closed(self):
        (self.f.out/'overlay_index.json').write_bytes(b'')
        with self.assertRaises(ValueError):Research(self.cfg)
    def test_base_short_listing_equal_length(self):
        r=Research(self.cfg);self.addCleanup(r.close);rows=r.get('BTCUSDT','1h')['rows']
        def fake(client,syms,lanes,cutoff,dest,**kw):
            core.save_klines_csv(str(dest/'klines_BTCUSDT_1h.csv'),rows,cutoff)
            return dict(results={('BTCUSDT','1h'):dict(published=True,status='partial_valid')},errors=[],unpublished=[],attempts=0,stopped=False)
        with patch.object(acq,'acquire_histories',fake):r.acquire_more('1h',12,['BTCUSDT'])
        q=Research(self.cfg);self.addCleanup(q.close);self.assertEqual(q.attempted_depth[('BTCUSDT','1h')],12)
    def test_cooperating_process_reader_waits_for_writer(self):
        r=Research(self.cfg);self.addCleanup(r.close);cfg=self.f.root/'cfg.json';write_json(cfg,self.cfg)
        cmd=[sys.executable,str(b.RUNTIME/'c03_tool.py'),'--config',str(cfg),'call','history','--args-json','{"symbol":"BTCUSDT","lane":"1h"}']
        # Hold the same writer lock, start reader, then release. Read must not fail during publication.
        with acq._file_lock(r._index_lock):
            p=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
            try:
                with self.assertRaises(subprocess.TimeoutExpired):p.communicate(timeout=.15)
            except BaseException:p.kill();p.communicate();raise
        try:o,err=p.communicate(timeout=15);self.assertEqual(p.returncode,0,err);self.assertEqual(json.loads(o)['total_bars'],6)
        finally:
            if p.poll() is None:p.kill();p.communicate()

class Geometry(unittest.TestCase):
    def test_distinct_references_preserve_nearest_and_causality(self):
        rows=v11.bars([10,14,9,12,8,14,9,11,10]);cut=8*v11.STEP-1
        legacy=cm.nearest_pivot_references(rows,10,cut,k=1)
        expanded=cm.nearest_pivot_references(rows,10,cut,k=1,reference_count=4)
        for side in ('above','below'):
            self.assertEqual(legacy[side]['nearest'],expanded[side]['nearest']);items=expanded[side]['distinct_references'];self.assertEqual(len({x['price'] for x in items}),len(items));self.assertEqual([x['distance_price'] for x in items],sorted(x['distance_price'] for x in items));self.assertTrue(all(x['confirmed_close_ms']<=cut for x in items))
    def test_explicit_atr_lane_and_past_only_scale(self):
        f=v11.ArchiveTests();f.setUp();self.addCleanup(f.tearDown)
        f.put('raw/snapshot_summary.json',dict(cutoff_ms=f.cutoff+1800000))
        core.save_klines_csv(str(f.ev/'klines'/'klines_BTCUSDT_15m.csv'),v11.bars([10+i*.1 for i in range(26)],900000))
        m=f.root/'later.json';prepare_c01_archive(f.ev,m,'universe');r=Research(dict(manifest=str(m),output_dir=str(f.root/'later')));self.addCleanup(r.close)
        x=r.store.load(r.directional_references('15m',['1h'],k=1,atr_length=2,atr_lane='1h',reference_count=3,symbols=['BTCUSDT'])['handle'])['rows'][0]
        self.assertEqual(x['atr_scale']['lane'],'1h');self.assertEqual(x['atr_evidence_sha256'],r.get('BTCUSDT','1h')['sha256']);self.assertEqual(x['observation_price'],r.get('BTCUSDT','15m')['rows'][-1]['c'])
        y=r.store.load(r.directional_references('1h',['1h'],k=1,atr_length=2,atr_lane='15m',symbols=['BTCUSDT'])['handle'])['rows'][0]
        self.assertEqual(y['atr_scale']['end_close_ms'],f.cutoff);self.assertLess(y['atr_scale']['end_close_ms'],r.get('BTCUSDT','15m')['last_close_ms'])
        self.assertAlmostEqual(y['atr_scale']['atr'],cm.wilder_atr(r.get('BTCUSDT','15m')['rows'],2,cutoff_ms=f.cutoff)['atr'])
    def test_readable_large_display(self):
        self.assertIn('15,020,800,000',render_markdown([{'v':15020812345.0}],['v']))

class Budget(unittest.TestCase):
    def test_retry_count_reserved_before_dispatch(self):
        with tempfile.TemporaryDirectory() as d:
            lp=Path(d)/'ledger';l=acq.SharedLedger(lp,run_id='retry',max_attempts=2);calls=[]
            def transport(path,params):
                calls.append(l.summary()['total_attempts'])
                if len(calls)==1:raise OSError('simulated')
                return {'ok':True}
            c=acq.C03BoundedClient(transport,max_attempts=10,ledger=l);self.assertEqual(c.get('/fapi/v1/time'),{'ok':True});self.assertEqual(calls,[1,2])
            c2=acq.C03BoundedClient(transport,max_attempts=10,ledger=acq.SharedLedger(lp,run_id='retry',max_attempts=2))
            with self.assertRaises(core.BudgetExhausted):c2.get('/fapi/v1/time')
            self.assertEqual(calls,[1,2])
    def test_basis_reservation_and_route_stop_do_not_block_native(self):
        with tempfile.TemporaryDirectory() as d:
            lp=Path(d)/'ledger';l=acq.SharedLedger(lp,run_id='basis',max_attempts=5,caps={'basis_mcp':2});x=AccountedBasis(l)
            x.opener=Mock();x.opener.open.side_effect=OSError('simulated TLS failure')
            with self.assertRaisesRegex(RuntimeError,'NETWORK_OR_TLS_FAILURE'):x.connect()
            self.assertEqual(l.summary()['total_attempts'],1);self.assertTrue(l.summary()['domains']['basis_mcp']['stopped']);self.assertFalse(l.summary()['stopped'])
            y=AccountedBasis(acq.SharedLedger(lp,run_id='basis',max_attempts=5));y.opener=Mock()
            with self.assertRaises(core.ProviderDenied):y.connect()
            y.opener.open.assert_not_called();l.reserve_attempt();self.assertEqual(l.summary()['total_attempts'],2)
    def test_basis_cap_prevents_second_handshake_dispatch(self):
        with tempfile.TemporaryDirectory() as d:
            l=acq.SharedLedger(Path(d)/'ledger',run_id='basis',max_attempts=5,caps={'basis_mcp':1});l.record_external('basis_mcp','initialize',count=1);x=AccountedBasis(l);x.opener=Mock()
            with self.assertRaises(core.BudgetExhausted):x.connect()
            x.opener.open.assert_not_called();self.assertEqual(l.summary()['total_attempts'],1)

class Lifecycle(unittest.TestCase):
    def setUp(self):
        f=b.LiveReceiptTests();f.setUp();self.addCleanup(f.tearDown);self.f=f
        self.s=dict(schema='openbot-research-settings-v1',runs_dir=str(f.root/'runs'),public_network_authorized=True,run_max_attempts=450,routine_max_attempts=350,weight_cap=1200,top_n=50,workers=4,basis_max_requests=15,basis_enabled=False,basis_routine_breadth=False,basis_qualified_tools=[],depths={'4h':210,'1h':240,'15m':288},reuse_prior_histories=False,worker_qualification_file=None)
    def fake_routine(self,ev,run_id,ledger,**kw):
        shutil.copytree(self.f.ev,ev);rep=session.read(ev/'acquisition_report.json');rep.update(run_id=run_id,cutoff_utc='1970-01-01T05:59:59.999Z',klines_status='ok',file_sha256={p.relative_to(ev).as_posix():digest(p) for p in ev.rglob('*') if p.is_file() and p.name!='acquisition_report.json'});write_json(ev/'acquisition_report.json',rep);acq.SharedLedger(ledger,run_id=run_id,max_attempts=kw['run_max_attempts'],caps={'basis_mcp':15});return rep
    def test_authorization_and_full_reusable_lifecycle(self):
        self.s.update(comparative_discovery_required=False,comparative_discovery_bypass_reason='offline legacy lifecycle fixture; comparative policy covered separately')
        with self.assertRaises(PermissionError):session.start(self.s,False)
        with patch.object(session.c01_routine,'run_c01_routine',self.fake_routine):start=session.start(self.s,True)
        run=Path(start['run_dir']);cfg=session.read(start['config']);manifest_sha=digest(Path(cfg['manifest']));receipt_sha=digest(Path(cfg['acquisition_receipt']))
        Path(start['market_context_output']).write_text('C01 fixture market context',encoding='utf-8')
        write_json(Path(start['external_source_dir'])/'source.json',dict(url='https://example.invalid/source',retrieved_utc='1970-01-01T06:00:03Z',claim='fixture only',status='reported'))
        h=session.attach(self.s,start['run_id']);c3=session.read(h['config']);self.assertEqual(digest(Path(c3['manifest'])),manifest_sha);self.assertEqual(digest(Path(c3['acquisition_receipt'])),receipt_sha);self.assertEqual(h['external_records'],1)
        r=Research(c3)
        try:
            self.assertEqual(r.context(True)['inputs']['market_context']['text'],'C01 fixture market context');d=r.retained_document('external/source.json');self.assertEqual(d['status'],'evaluated');r.render_report('Offline lifecycle fixture',evidence_handles=[d['handle']])
        finally:r.close()
        st=session.finish(self.s,start['run_id']);self.assertEqual(st['status'],'published');self.assertEqual(st['report_sha256'],digest(Path(st['report'])))
        with patch.object(session.c01_routine,'run_c01_routine',self.fake_routine):second=session.start(self.s,True)
        self.assertNotEqual(second['run_id'],start['run_id']);self.assertEqual(second['previous_context']['run_id'],start['run_id']);self.assertNotIn('history_dir',second['previous_context'])
        self.assertEqual(session.read(session.state_path(run))['status'],'published')
    def test_context_tamper_rejected(self):
        with patch.object(session.c01_routine,'run_c01_routine',self.fake_routine):x=session.start(self.s,True)
        Path(x['market_context_output']).write_text('sealed',encoding='utf-8');h=session.attach(self.s,x['run_id']);cfg=session.read(h['config']);Path(cfg['market_context']).write_text('changed',encoding='utf-8')
        r=Research(cfg)
        try:
            with self.assertRaisesRegex(ValueError,'staged context hash mismatch'):r.context()
        finally:r.close()
    def test_selective_later_observation_keeps_initial_anchor(self):
        with patch.object(session.c01_routine,'run_c01_routine',self.fake_routine):x=session.start(self.s,True)
        Path(x['market_context_output']).write_text('fixture',encoding='utf-8');h=session.attach(self.s,x['run_id']);cfg=session.read(h['config']);sha=digest(Path(cfg['manifest']));c=Mock();c.get.side_effect=[{'serverTime':x['cutoff_ms']+900000},{'symbol':'BTCUSDT','lastPrice':'15.3','closeTime':x['cutoff_ms']+900100}];c.calls=[];c.ledger.summary.return_value={};c.stopped=False
        with patch.object(acq,'public_client',return_value=c):ob=session.revalidate(self.s,x['run_id'],['BTCUSDT'],authorized=True)
        self.assertEqual(ob['original_cutoff_ms'],x['cutoff_ms']);self.assertEqual(ob['observation_cutoff_ms'],x['cutoff_ms']+900000);self.assertEqual(ob['status'],'observed');self.assertEqual(digest(Path(cfg['manifest'])),sha);self.assertTrue(Path(ob['observation_file']).is_file())

if __name__=='__main__':unittest.main()
