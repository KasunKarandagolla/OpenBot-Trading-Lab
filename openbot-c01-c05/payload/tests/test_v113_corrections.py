"""Offline cross-process regressions for T01 corrections; no real network."""
import json, subprocess, sys, unittest
from unittest.mock import patch
from pathlib import Path
import test_v112_integration as baseline
from c03_research import Research
from c03_retained import prepare_c01_live
from c03_evidence import write_json
import comp01_core as core
import c03_acquisition as acq
from c01_routine import select_positioning_baseline

class Corrections(unittest.TestCase):
    def setUp(self):
        self.f=baseline.LiveReceiptTests(); self.f.setUp(); self.addCleanup(self.f.tearDown)
        f=self.f; man=f.root/'manifest.json'; rec=f.root/'receipt.json'
        prepare_c01_live(f.ev,man,'universe','run-test-001',f.acq_report,rec,market_context_path=f.mc)
        self.cfg=dict(manifest=str(man),acquisition_receipt=str(rec),run_id='run-test-001',output_dir=str(f.out),market_context=str(f.mc),native_enabled=True,native_max_attempts=10,native_weight_cap=100)
        self.config=f.root/'config.json';self.config.write_text(json.dumps(self.cfg),encoding='utf-8-sig')
    def cli(self,name,arguments):
        p=subprocess.run([sys.executable,str(baseline.RUNTIME/'c03_tool.py'),'--config',str(self.config),'call',name,'--args-json',json.dumps(arguments)],capture_output=True,text=True,timeout=15)
        self.assertEqual(p.returncode,0,p.stderr+p.stdout);return json.loads(p.stdout)
    def test_overlay_cross_process_and_tamper(self):
        f=self.f;r=Research(self.cfg)
        # Remove one base entry by selecting a previously absent lane; valid synthetic bars at exact cutoff.
        rows=baseline.bars([10,11,12,13,14,15]*4,step=900000)
        def fake(client,syms,lanes,cutoff,dest,**kw):
            for s in syms:core.save_klines_csv(str(dest/f'klines_{s}_15m.csv'),rows,cutoff)
            return dict(results={(s,'15m'):dict(published=True,status='ok') for s in syms},errors=[],unpublished=[],attempts=0,stopped=False)
        try:
            with patch.object(acq,'acquire_histories',fake):r.acquire_more('15m',24,['ETHUSDT'])
        finally:r.close()
        self.assertEqual(self.cli('history',dict(symbol='ETHUSDT',lane='15m'))['total_bars'],24)
        o=self.cli('batch_measure',dict(lane='15m',symbols=['ETHUSDT'],measurements=[dict(op='returns_at',args=dict(n=3))]));self.assertEqual(o['coverage']['evaluated'],1)
        r=Research(self.cfg)
        try:
            with patch.object(acq,'acquire_histories',side_effect=AssertionError('duplicate acquisition')):self.assertEqual(r.acquire_more('15m',24,['ETHUSDT'])['acquisition_attempted_symbols'],[])
        finally:r.close()
        idx=json.loads((f.out/'overlay_index.json').read_text());p=f.out/idx['histories'][0]['file'];p.write_text('corrupt')
        with self.assertRaises(ValueError):Research(self.cfg)
    def test_positioning_cross_process(self):
        f=self.f;r=Research(self.cfg)
        rows=[dict(symbol='ETHUSDT',timestamp=i*baseline.STEP,sumOpenInterest=str(100+i),sumOpenInterestValue=str(1500+i)) for i in range(1,6)]
        fake=dict(rows=rows,retrieved_ms=f.cut+1000,cutoff_ms=f.cut,symbol='ETHUSDT',kind='oi')
        try:
            with patch.object(acq,'positioning',return_value=fake):self.assertEqual(r.position_record('ETHUSDT','oi','1h',limit=5,fetch=True)['status'],'evaluated')
        finally:r.close()
        p=self.cli('batch_positioning',dict(kind='oi',period='1h',symbols=['ETHUSDT'],limit=5));self.assertEqual(p['coverage']['evaluated'],1)
        r=Research(self.cfg)
        try:
            with patch.object(acq,'positioning',side_effect=AssertionError('duplicate positioning acquisition')):self.assertEqual(r.position_record('ETHUSDT','oi','1h',limit=5,fetch=True)['rows'],rows)
        finally:r.close()
    def test_context_pages_and_bom(self):
        o=self.cli('context',{});self.assertNotIn('text',o['inputs']['market_context'])
        r=Research(self.cfg)
        try:
            p=r.context_text('market_context',0,5);q=r.context_text('market_context',p['next_offset'],100);self.assertEqual(p['text']+q['text'],self.f.mc.read_text());self.assertEqual(r.context(True)['inputs']['market_context']['text'],self.f.mc.read_text())
        finally:r.close()
    def test_missing_acquisition_not_marked_attempted(self):
        r=Research(self.cfg)
        try:
            fake=dict(results={},errors=[],unpublished=[],attempts=0,stopped=False)
            with patch.object(acq,'acquire_histories',return_value=fake):r.acquire_more('15m',24,['ETHUSDT'])
            self.assertNotIn(('ETHUSDT','15m'),r.attempted_depth)
        finally:r.close()
    def test_positioning_selection_balances_lenses(self):
        cohort=['BTCUSDT','ETHUSDT']+['S%dUSDT'%i for i in range(20)]
        t=[dict(symbol=s,priceChangePercent=i) for i,s in enumerate(cohort)]
        p=[dict(symbol=s,lastFundingRate=('-0.02' if s=='S10USDT' else '0.0001'),markPrice=100,indexPrice=100) for s in cohort]
        f=[dict(symbol=s,fundingIntervalHours=1) for s in cohort]
        chosen=select_positioning_baseline(cohort,t,p,f,budget=12);self.assertIn('S10USDT',chosen);self.assertEqual(len(chosen),len(set(chosen)));self.assertEqual(len(chosen),12)

if __name__=='__main__':unittest.main()
