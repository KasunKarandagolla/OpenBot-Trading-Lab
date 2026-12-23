"""Focused regression checks for the pre-deployment review corrections. No network or LLM."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
import c03_math as cm
import comp01_core as core
from c03_retained import load_scope,prepare_c01_archive
from c03_evidence import prepare_manifest,digest,write_json
from c03_research import Research
from c03_mcp import dispatch

STEP=3600000

def bars(closes,step=STEP,start=0):
    return [dict(t=start+i*step,ct=start+(i+1)*step-1,o=c,h=c+.1,l=c-.1,c=c,v=10,qv=c*10,tb=5,tq=c*5) for i,c in enumerate(closes)]

class AuditMathTests(unittest.TestCase):
    def test_direction_specific_swings(self):
        x=cm.strict_swings_causal(bars([10,14,9,12,8,11,10]),1)
        self.assertEqual(x['last_high']['price'],11.1);self.assertEqual(x['last_low']['price'],7.9)
        self.assertEqual(x['last_high']['confirmed_close_ms'],7*STEP-1)
    def test_empty_pivots(self):
        x=cm.strict_swings_causal(bars([10,11,12,13]),1);self.assertIsNone(x['last_high']);self.assertIsNone(x['last_low'])
    def test_reference_time(self):
        x=cm.range_with_time(bars([10,11,12,13]),2,offset=1);self.assertEqual(x['available_close_ms'],3*STEP-1)
        x=cm.episode_with_time(bars([10,11,12,13]),STEP,3*STEP,'1h');self.assertEqual(x['available_close_ms'],3*STEP-1)
    def test_aligned_corr(self):
        a=bars([10,11,10,12,11]);b=bars([20,22,20,24,22]);v=cm.pearson_aligned(a,b,4)
        self.assertAlmostEqual(v['beta'],1);self.assertAlmostEqual(v['corr'],1)
        self.assertEqual(cm.pearson_aligned(a,bars([20,22,20,24,22],start=STEP),4)['reason'],'misaligned_timestamps')
    def test_anchored_vwap(self):
        self.assertEqual(cm.anchored_vwap(bars([10,11,12,13]),STEP,3*STEP)['vwap'],11.5)
        self.assertEqual(cm.anchored_vwap(bars([10,11,12,13]),STEP+1,3*STEP)['status'],'invalid')
    def test_zero_volume_anchored_vwap_unavailable(self):
        rows=bars([10,11,12]);rows=[dict(r,v=0,qv=0,tb=0,tq=0) for r in rows]
        v=cm.anchored_vwap(rows,0);self.assertEqual(v['status'],'unavailable');self.assertIsNone(v['vwap']);self.assertEqual(v['reason'],'zero_volume')
    def test_nearest_reference_causality(self):
        x=cm.nearest_pivot_references(bars([10,14,9,12,8,11,10]),10,5*STEP-1,k=1)
        self.assertEqual(x['above']['nearest']['price'],12.1)
        self.assertEqual(x['below']['nearest']['price'],8.9)
        self.assertLessEqual(x['above']['nearest']['confirmed_close_ms'],5*STEP-1)

class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.ev=self.root/'evidence';self.cutoff=6*STEP-1
        for d in ('raw','klines','spot','positioning','basis','analysis','external'):(self.ev/d).mkdir(parents=True)
        self.symbols=['BTCUSDT','ETHUSDT','PAXGUSDT']
        self.meta={s:{'underlyingType':'COIN','underlyingSubType':['RWA'] if s=='PAXGUSDT' else ['Crypto']} for s in self.symbols}
        self.put('raw/universe_parsed.json',dict(eligible=self.symbols,metadata=self.meta));self.put('raw/cohort_top50.json',dict(cohort=self.symbols[:2]))
        self.put('raw/snapshot_summary.json',dict(cutoff_ms=self.cutoff,watermarks_utc={'premium_all':'1970-01-01T06:00:01+00:00','ticker24h':'1970-01-01T06:00:01+00:00','funding_info':'1970-01-01T06:00:01+00:00'}))
        for s,cs in [('BTCUSDT',[10,13,9,12,8,11]),('ETHUSDT',[10,11,12,13,14,15])]:
            core.save_klines_csv(str(self.ev/'klines'/f'klines_{s}_1h.csv'),bars(cs))
        core.save_klines_csv(str(self.ev/'spot'/'spot_klines_BTCUSDT_1h.csv'),bars([20,22,19,24,18,21]))
        core.save_klines_csv(str(self.ev/'klines'/'klines_BTCUSDT_15m.csv'),bars([10+i*.1 for i in range(24)],900000))
        self.put('raw/premium_all.json',[dict(symbol=s,markPrice='10',indexPrice='11',lastFundingRate='0.0001',time=self.cutoff+1) for s in self.symbols]+[dict(symbol='OUTUSDT',markPrice='1',indexPrice='2',time=self.cutoff+1)])
        self.put('raw/ticker24h.json',[dict(symbol=s,lastPrice='10',priceChangePercent='1.2',closeTime=self.cutoff-1) for s in self.symbols]);self.put('raw/funding_info.json',[dict(symbol='BTCUSDT',fundingIntervalHours=4)])
        self.put('positioning/oihist_BTCUSDT_1h.json',[dict(symbol='BTCUSDT',timestamp=i*STEP,sumOpenInterest=str(i+100),sumOpenInterestValue=str((i+100)*10)) for i in range(1,6)])
        self.put('positioning/funding_BTCUSDT.json',[dict(symbol='BTCUSDT',fundingTime=i*STEP,fundingRate='0.0001') for i in range(1,6)])
        self.put('positioning/taker_ls_BTCUSDT_1h.json',[dict(timestamp=STEP,buySellRatio='1.1',sellVol='100',buyVol='110')]);self.put('positioning/oi_live_BTCUSDT.json',dict(symbol='BTCUSDT',time=self.cutoff+20,openInterest='110'))
        self.put('basis/basis_summary.json',{'scope':'partial','value':1})
        self.manifest=self.root/'manifest.json';prepare_c01_archive(self.ev,self.manifest,'universe')
        self.context=self.root/'MARKET_CONTEXT.md';self.context.write_text('Original context')
        self.c02=self.root/'C02_OUTPUT.md';self.c02.write_text('Original C02')
        self.r=Research(dict(manifest=str(self.manifest),output_dir=str(self.root/'out'),market_context=str(self.context),c02_output=str(self.c02)))
    def put(self,rel,o):write_json(self.ev/rel,o)
    def tearDown(self):self.r.close();self.tmp.cleanup()
    def rows(self,v):return self.r.store.load(v['handle'])['rows']
    def test_scope_ingest_and_metadata(self):
        s,m=load_scope(self.ev/'raw/cohort_top50.json',self.ev/'raw/universe_parsed.json');self.assertEqual(s,self.symbols[:2]);self.assertEqual(m['BTCUSDT'],self.meta['BTCUSDT'])
        s,m=load_scope(self.ev/'raw/universe_parsed.json');self.assertEqual(s,self.symbols)
    def test_scope_cohort_explicit(self):
        m=self.root/'cohort.json';o=prepare_c01_archive(self.ev,m,'cohort');self.assertEqual(o['symbols'],self.symbols[:2]);self.assertEqual(o['c01_archive']['eligible_count'],3)
    def test_real_header_count(self):
        h=self.r.evidence_summary();self.assertEqual(h['histories']['futures']['unique_usable_symbols'],2);self.assertEqual(h['histories']['futures']['usable_series'],3);self.assertEqual(h['histories']['spot']['usable_series'],1);self.assertEqual(h['snapshots']['premium_all']['after_anchor'],3)
        self.assertEqual(h['histories']['futures']['per_lane']['1h']['missing_series'],1)
    def test_spot_futures_join(self):
        p=[{'op':'returns_at','args':{'n':2}}];a=self.r.batch_measure('1h',p,symbols=['BTCUSDT']);b=self.r.batch_measure('1h',p,symbols=['BTCUSDT'],market='spot')
        rows=self.rows(self.r.join_results([a['handle'],b['handle']],symbols=['BTCUSDT']));self.assertEqual(rows[0]['table2']['market'],'spot');self.assertNotEqual(rows[0]['table1']['evidence_sha256'],rows[0]['table2']['evidence_sha256'])
    def test_snapshot_scope_cadence_and_timing(self):
        x=self.rows(self.r.snapshot_table('premium_all'));self.assertEqual(len(x),3);self.assertTrue(all(v['after_anchor'] for v in x));self.assertTrue(all(v['values']['mark_index_basis_pct']<0 for v in x));self.assertEqual(x[-1]['asset']['underlyingSubType'],['RWA'])
        x=self.rows(self.r.snapshot_table('funding_info'));self.assertEqual(x[1]['status'],'unavailable');self.assertNotIn('values',x[1])
    def test_positioning_batch_and_snapshot(self):
        self.assertEqual(self.r.positioning_inventory()['oi:1h']['symbols'],['BTCUSDT'])
        a=self.r.batch_positioning('oi','1h');self.assertEqual(a['coverage']['evaluated'],1)
        b=self.r.batch_measure('1h',[{'op':'returns_at','args':{'n':2}}]);j=self.rows(self.r.join_results([a['handle'],b['handle']]))
        self.assertEqual(j[0]['table1']['summary']['status'],'ok');self.assertEqual(j[1]['table1']['status'],'unavailable')
        self.assertTrue(self.r.positioning('BTCUSDT','oi_live')['source_metadata']['after_anchor'])
        self.assertEqual(self.r.positioning('BTCUSDT','taker_ls','1h')['summary']['last']['buySellRatio'],1.1)
    def test_nested_reference_owner_and_missing(self):
        a=self.r.batch_measure('1h',[{'op':'strict_swings_causal','as':'sw','args':{'k':1}}]);b=self.r.batch_measure('1h',[{'op':'wilder_atr','as':'at','args':{'length':2}}]);j=self.r.join_results([a['handle'],b['handle']]);x=self.rows(self.r.cross_lane_distance(j['handle'],'1h','table1.measurements.sw.last_low.price','table1.measurements.sw.last_low.confirmed_close_ms','table2.measurements.at.atr'))
        self.assertEqual(x[0]['reference_lane'],'1h');self.assertEqual(x[1]['status'],'unavailable')
        self.assertEqual(x[0]['measurement']['reference_price'],7.9)
    def test_directional_reference_batch(self):
        v=self.r.directional_references('15m',['1h'],k=1,atr_length=2,symbols=['BTCUSDT']);x=self.rows(v)[0];self.assertEqual(x['status'],'evaluated');self.assertGreater(x['atr_scale']['atr'],0);self.assertIsNotNone(x['measurements']['1h']['below']['nearest']['distance_atr'])
    def test_directional_atr_causal_and_missing_timestamp(self):
        # 1h observation closes at 06:00; 15m data extends to 06:30.
        self.put('raw/snapshot_summary.json',dict(cutoff_ms=self.cutoff+1800000))
        core.save_klines_csv(str(self.ev/'klines'/'klines_BTCUSDT_15m.csv'),bars([10+i*.1 for i in range(26)],900000))
        m=self.root/'later.json';prepare_c01_archive(self.ev,m,'universe')
        r=Research(dict(manifest=str(m),output_dir=str(self.root/'later')))
        try:
            syms=['BTCUSDT'];a=r.batch_measure('1h',[{'op':'strict_swings_causal','as':'sw','args':{'k':1}}],symbols=syms)
            d=r.directional_references('15m',['1h'],k=1,atr_length=2,symbols=syms)
            rr=r.store.load(d['handle'])['rows'];self.assertEqual(rr[0]['last_close_ms'],self.cutoff+1800000)
            for scale,expected in [(d,'invalid'),(r.directional_references('1h',['1h'],k=1,atr_length=2,symbols=syms),'evaluated')]:
                j=r.join_results([a['handle'],scale['handle']],symbols=syms)
                v=r.cross_lane_distance(j['handle'],'1h','table1.measurements.sw.last_low.price','table1.measurements.sw.last_low.confirmed_close_ms','table2.atr_scale.atr',symbols=syms)
                x=r.store.load(v['handle'])['rows'][0];self.assertEqual(x['status'],expected)
                if expected=='invalid':self.assertIn('ATR source missing timestamp or later',x['measurement']['reason'])
            # Emulate legacy result with missing scale timestamp; do not default to epoch zero.
            rr[0].pop('last_close_ms');d=r.retain(rr,'legacy_test_only');j=r.join_results([a['handle'],d['handle']],symbols=syms)
            v=r.cross_lane_distance(j['handle'],'1h','table1.measurements.sw.last_low.price','table1.measurements.sw.last_low.confirmed_close_ms','table2.atr_scale.atr',symbols=syms)
            self.assertEqual(r.store.load(v['handle'])['rows'][0]['status'],'invalid')
        finally:r.close()
    def test_cross_market_distance_label(self):
        a=self.r.batch_measure('1h',[{'op':'strict_swings_causal','as':'sw','args':{'k':1}}],market='spot',symbols=['BTCUSDT']);v=self.r.cross_lane_distance(a['handle'],'1h','measurements.sw.last_low.price','measurements.sw.last_low.confirmed_close_ms',symbols=['BTCUSDT']);x=self.rows(v)[0]
        self.assertEqual(x['status'],'evaluated');self.assertEqual(x['reference_market'],'spot');self.assertIn('basis',x['measurement']['semantic_note'])
    def test_column_comparison(self):
        a=self.r.snapshot_table('premium_all');x=self.r.inspect_result_table(a['handle'],columns=['symbol'],filters=[{'column':'values.markPrice','op':'lt','other_column':'values.indexPrice'}]);self.assertEqual(x['matching_rows'],3)
    def test_worker_payload(self):
        self.r.runner=Mock(available=True);self.r.runner.run.return_value={'BTCUSDT':{'status':'evaluated','value':1}}
        v=self.r.run_local_python('result={}',symbols=['BTCUSDT'],lanes=['1h'],markets=['futures','spot'],positioning=[{'kind':'oi','period':'1h'}],snapshot_kinds=['premium_all'])
        ex=self.r.runner.run.call_args.kwargs['extra'];self.assertEqual(ex['metadata']['BTCUSDT'],self.meta['BTCUSDT']);self.assertEqual(len(ex['spot_data']['BTCUSDT']['1h']),6);self.assertEqual(len(ex['positioning_data']['BTCUSDT']['oi:1h']),5);self.assertTrue(ex['snapshots']['premium_all']['BTCUSDT']['after_anchor']);self.assertEqual(v['coverage']['evaluated'],1)
    def test_document_and_report_provenance(self):
        doc=self.r.retained_document('basis/basis_summary.json','value');self.assertEqual(doc['value'],1)
        ctx=self.r.context();sha=ctx['inputs']['market_context']['sha256'];self.context.write_text('Changed context')
        a=self.r.batch_positioning('oi','1h');raw=self.rows(a)[0]['raw_handle'];self.r.render_report('{{table:o}}',tables={'o':{'handle':a['handle'],'columns':['symbol','status']}},evidence_handles=[doc['handle']]);out=json.loads((self.r.root/'report_evidence.json').read_text());self.assertEqual(out['context_inputs']['market_context']['sha256'],sha);self.assertIn(raw,out['evidence_handles']);self.assertIn(doc['handle'],out['evidence_handles'])
    def test_tamper_and_strict_rejection(self):
        self.put('raw/premium_all.json',[]);self.assertEqual(self.r.snapshot_table('premium_all')['coverage']['invalid'],3)
        o=json.loads(self.manifest.read_text());o['mode']='strict_asof';m=self.root/'strict.json';write_json(m,o)
        with self.assertRaises(ValueError):Research(dict(manifest=str(m),output_dir=str(self.root/'strict')))
    def test_mcp_schema(self):
        msg={'method':'tools/call','params':{'name':'snapshot_table','arguments':{'kind':'premium_all'}}};self.assertNotIn('isError',dispatch(self.r,msg))
        msg={'method':'tools/call','params':{'name':'batch_measure','arguments':{'lane':'1h','market':'spot','symbols':['BTCUSDT'],'measurements':[{'op':'returns_at','args':{'n':2}}]}}};self.assertNotIn('isError',dispatch(self.r,msg))

if __name__=='__main__':unittest.main()
