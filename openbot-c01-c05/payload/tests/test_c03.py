import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RUNTIME=Path(__file__).resolve().parents[1]/'runtime'
sys.path.insert(0,str(RUNTIME))
import comp01_core as core
import comp01_acquire as oldacq
import c03_math as cm
import c03_acquisition as acq
from c03_evidence import prepare_manifest, Evidence, ResultStore, inspect_table, digest, write_json
from c03_research import Research
from c03_mcp import dispatch
from c03_worker import validate
from c03_sandbox import IsolatedRunner

STEP=3600000

def bars(closes,step=STEP,start=0):
    return [dict(t=start+i*step,ct=start+(i+1)*step-1,o=c,h=c+1,l=max(c-.5,.001),c=c,v=10.,qv=c*10,tb=4.,tq=c*4) for i,c in enumerate(closes)]

def raw(rows):
    return [[r['t'],r['o'],r['h'],r['l'],r['c'],r['v'],r['ct'],r['qv'],10,r['tb'],r['tq'],0] for r in rows]


class MathTests(unittest.TestCase):
    def test_wilder_seed_and_recurrence(self):
        r=bars([10,12,11,14,15]);tr=[1.5,3,1.5,4,2]; expected=(sum(tr[:2])/2)
        for v in tr[2:]:expected=(expected+v)/2
        # 11 after 12: max(1.5,0,1.5)=1.5
        out=cm.wilder_atr(r,2)
        self.assertAlmostEqual(out['atr'],expected);self.assertAlmostEqual(out['atr_pct'],100*expected/15)
    def test_wilder_cutoff_and_offset(self):
        r=bars([10,12,11,14,15]);self.assertEqual(cm.wilder_atr(r,2,cutoff_ms=r[-2]['ct'])['atr'],cm.wilder_atr(r[:-1],2)['atr']);self.assertEqual(cm.wilder_atr(r,2,offset=1)['atr'],cm.wilder_atr(r[:-1],2)['atr'])
    def test_wilder_distinct_arithmetic(self):
        r=bars([10,12,11,14,15]);self.assertNotAlmostEqual(cm.wilder_atr(r,2)['atr_pct'],core.atr_pct(r,2)['atr_pct'])
    def test_signed_efficiency(self):
        self.assertAlmostEqual(cm.signed_efficiency(bars([10,12,9]),2)['signed_efficiency'],-.2)
    def test_flat_efficiency(self):self.assertIsNone(cm.signed_efficiency(bars([10,10,10]),2)['signed_efficiency'])
    def test_short_window(self):self.assertEqual(cm.wilder_atr(bars([10,11]),14)['status'],'insufficient')
    def test_gap_rejected(self):self.assertEqual(cm.signed_efficiency(bars([10,11,12,13])[::2],1)['status'],'invalid')
    def test_swing_confirmation(self):
        r=bars([10,14,11,12]);out=cm.strict_swings_causal(r,1)
        p=next(x for x in out['pivots'] if x['type']=='H');self.assertEqual(p['confirmed_close_ms'],r[2]['ct']);self.assertEqual(p['pivot_open_ms'],r[1]['t'])
        self.assertEqual(cm.strict_swings_causal(r,1,cutoff_ms=r[1]['ct'])['status'],'insufficient')
    def test_swing_ties(self):self.assertFalse(any(p['type']=='H' for p in cm.strict_swings_causal(bars([10,12,12,10]),1)['pivots']))
    def test_frozen_reclaim_and_retention(self):
        r=bars([10,10,12,10,9,10]);r[2]['l']=8
        o=cm.frozen_range_chronology(r,2,4);f=o['first_event']['low'];self.assertEqual(o['ref_low'],9.5);self.assertEqual(o['ref_high'],11)
        self.assertEqual(f['edge_same_or_later']['response_close_ms'],r[2]['ct']);self.assertEqual(f['inside_same_or_later']['response_close_ms'],r[3]['ct'])
        self.assertEqual(f['edge_same_or_later']['retention'],{'qualifying_count':2,'later_bars':3,'uninterrupted_prefix':1})
        self.assertEqual(f['inside_strictly_later']['retention'],{'qualifying_count':1,'later_bars':2,'uninterrupted_prefix':0})
    def test_frozen_same_bar_vs_later(self):
        r=bars([10,10,10,10]);r[2]['l']=8
        o=cm.frozen_range_chronology(r,2,2)['first_event']['low']
        self.assertEqual(o['inside_same_or_later']['response_close_ms'],r[2]['ct']);self.assertEqual(o['inside_strictly_later']['response_close_ms'],r[3]['ct'])
    def test_residual_both_variants(self):
        x=[.02,-.01,.03,-.02,.01,.04,-.01,.02];y=[.005+1.5*v for v in x];b=[100.];s=[100.]
        for a,z in zip(x,y):b.append(b[-1]*math.exp(a));s.append(s[-1]*math.exp(z))
        o=cm.lag_trained_residual_split(bars(s),bars(b),4,2);self.assertAlmostEqual(o['beta'],1.5);self.assertAlmostEqual(o['alpha_log_per_interval'],.005);self.assertAlmostEqual(o['half1']['beta_only_log_pp'],1.0);self.assertAlmostEqual(o['half2']['alpha_adjusted_log_pp'],0.)
        self.assertEqual(o['fit_to_close_ms'],o['half1']['from_close_ms']);self.assertEqual(o['half1']['to_close_ms'],o['half2']['from_close_ms'])
    def test_residual_zero_variance(self):self.assertEqual(cm.lag_trained_residual_split(bars([10]*9),bars([10]*9),4,2)['reason'],'zero_benchmark_variance')
    def test_residual_misaligned(self):self.assertEqual(cm.lag_trained_residual_split(bars([10+i for i in range(9)]),bars([10+i for i in range(9)],start=STEP),4,2)['reason'],'misaligned_timestamps')
    def test_distance_future_reference(self):self.assertEqual(cm.reference_distance(bars([10,11]),10,2*STEP)['status'],'invalid')
    def test_distance_known_reference(self):self.assertEqual(cm.reference_distance(bars([10,11]),10,STEP-1,2)['distance_atr'],.5)
    def test_population_transition_wrapper(self):
        data={'BTCUSDT':bars([10,11,12,13]),'ETHUSDT':bars([13,12,11,10])};o=cm.population_transitions(data,'1h',4*STEP-1,2,1,0)
        self.assertEqual(o['transitions']['status'],'ok');self.assertEqual(o['transitions']['n_paired'],2)
    def test_c01_exact_vwap(self):self.assertAlmostEqual(core.vwap(bars([10,12]),method='quote_base')['vwap'],11.)
    def test_c01_base_quote_oi(self):
        o=core.oi_changes([{'timestamp':0,'sumOpenInterest':'10','sumOpenInterestValue':'100'},{'timestamp':STEP,'sumOpenInterest':'12','sumOpenInterestValue':'90'}],{'x':1},STEP)['changes']['x'];self.assertAlmostEqual(o['quantity_pct'],20);self.assertAlmostEqual(o['usd_pct'],-10)


class AcquisitionTests(unittest.TestCase):
    def test_minute_rollover(self):
        t=[0.];p=acq.MinutePacer(10,wait_limit=65,clock=lambda:t[0],sleep=lambda n:t.__setitem__(0,t[0]+n))
        p.reserve(2);p.finish(2,10);p.reserve(2);self.assertGreaterEqual(t[0],60);p.finish(2,2)
    def test_weight_wait_bounded(self):
        t=[0.];p=acq.MinutePacer(10,wait_limit=1,clock=lambda:t[0],sleep=lambda n:t.__setitem__(0,t[0]+n));p.reserve(2);p.finish(2,10)
        with self.assertRaises(core.BudgetExhausted):p.reserve(2)
    def test_weight_tiers(self):self.assertEqual([acq.request_weight('/fapi/v1/klines',{'limit':x}) for x in (99,100,499,500,1000,1001)],[1,2,2,5,5,10])
    def test_private_endpoint_rejected(self):
        with self.assertRaises(ValueError):acq.request_weight('/fapi/v1/order',{})
    def test_short_history_opt_in(self):
        rs=bars([10,11],start=3*STEP);cut=5*STEP-1
        with tempfile.TemporaryDirectory() as td:
            c=core.BoundedClient(lambda path,params:raw(rs),max_attempts=2)
            legacy=oldacq.fetch_cohort_klines(c,['BTCUSDT'],['1h'],cut,Path(td)/'legacy',cold_start_by_lane={'1h':5})
            self.assertFalse(legacy['results'][('BTCUSDT','1h')]['published'])
            c=core.BoundedClient(lambda path,params:raw(rs),max_attempts=2)
            modern=acq.acquire_histories(c,['BTCUSDT'],['1h'],cut,Path(td)/'modern',depths={'1h':5},workers=1)
            self.assertEqual(modern['results'][('BTCUSDT','1h')]['status'],'partial_valid');self.assertTrue(modern['results'][('BTCUSDT','1h')]['published'])
    def test_unchanged_reuse(self):
        rs=bars([10,11,12]);cut=rs[-1]['ct']
        with tempfile.TemporaryDirectory() as td:
            d=Path(td)/'prior';d.mkdir();core.save_klines_csv(d/'klines_BTCUSDT_1h.csv',rs,cut)
            def forbidden(*args):raise AssertionError('unexpected request')
            c=core.BoundedClient(forbidden,max_attempts=2)
            rep=acq.acquire_histories(c,['BTCUSDT'],['1h'],cut+1000,Path(td)/'next',d,cut,{'1h':3},1)
            self.assertTrue(rep['results'][('BTCUSDT','1h')]['reused_unchanged']);self.assertEqual(c.attempts,0)
    def test_provider_denial(self):
        def deny(*a):raise core.HttpStatusError(429,'denied')
        c=acq.C03BoundedClient(deny,max_attempts=3)
        with self.assertRaises(core.ProviderDenied):c.get('/fapi/v1/time')
        self.assertTrue(c.stopped);self.assertEqual(c.attempts,1)


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.hist=self.root/'history';self.hist.mkdir();self.cut=8*STEP-1
        self.syms=['BTCUSDT','ETHUSDT','SHORTUSDT','MISSINGUSDT']
        for s,cl in [('BTCUSDT',[10,11,12,10,11,12,11,12]),('ETHUSDT',[12,11,10,12,11,10,11,10]),('SHORTUSDT',[10,11])]:
            r=bars(cl,start=(8-len(cl))*STEP);core.save_klines_csv(self.hist/f'klines_{s}_1h.csv',r,self.cut)
        r=bars([10+(i%4) for i in range(32)],step=900000);core.save_klines_csv(self.hist/'klines_BTCUSDT_15m.csv',r,self.cut)
        self.man=self.root/'manifest.json';prepare_manifest(self.hist,self.syms,self.cut,self.man)
        self.config={'manifest':str(self.man),'output_dir':str(self.root/'out')};self.r=Research(self.config)
    def tearDown(self):self.r.close();self.tmp.cleanup()
    def test_batch_coverage(self):
        o=self.r.batch_measure('1h',[{'op':'returns_at','as':'move','args':{'n':3}}]);self.assertEqual(o['coverage'],{'requested':4,'evaluated':2,'insufficient':1,'invalid':0,'unavailable':1,'not_evaluated':0});self.assertEqual(o['provenance']['per_measure_coverage']['move']['evaluated'],2)
    def test_mixed_measurement_status(self):
        o=self.r.batch_measure('1h',[{'op':'returns_at','as':'a','args':{'n':1}},{'op':'returns_at','as':'b','args':{'n':4}}]);self.assertEqual(o['coverage']['evaluated'],3);self.assertEqual(o['provenance']['per_measure_coverage']['b']['insufficient'],1)
    def test_inspect_joint_pagination(self):
        h=self.r.batch_measure('1h',[{'op':'returns_at','as':'move','args':{'n':1}}])['handle'];v=self.r.inspect_result_table(h,columns=['symbol','measurements.move.ret_pct'],filters=[{'column':'status','op':'eq','value':'evaluated'},{'column':'measurements.move.ret_pct','op':'gt','value':0}],limit=1,distributions=['measurements.move.ret_pct']);self.assertEqual(v['matching_rows'],2);self.assertEqual(v['next_offset'],1);self.assertEqual(v['distributions']['measurements.move.ret_pct']['numeric_count'],2)
    def test_population_missingness(self):
        o=self.r.population('1h',2,offsets=[1,0],benchmark='BTCUSDT');self.assertEqual(o['transitions'][0]['n_paired'],2);self.assertEqual(o['coverage']['requested'],8);self.assertEqual(o['coverage']['unavailable'],2)
    def test_join_cross_lane(self):
        a=self.r.batch_measure('1h',[{'op':'returns_at','args':{'n':1}}])['handle'];b=self.r.batch_measure('15m',[{'op':'returns_at','args':{'n':1}}])['handle'];o=self.r.join_results([a,b]);self.assertEqual(o['coverage']['requested'],4);self.assertIn('table2.status',o['available_columns'])
    def test_reference_binding(self):
        a=self.r.batch_measure('1h',[{'op':'frozen_range_chronology','as':'f','args':{'ref_bars':3,'obs_bars':2}}],['BTCUSDT'])['handle'];b=self.r.cross_lane_distance(a,'15m','measurements.f.ref_high','measurements.f.ref_available_close_ms',symbols=['BTCUSDT']);self.assertEqual(b['coverage']['evaluated'],1);row=self.r.store.load(b['handle'])['rows'][0]['measurement'];self.assertEqual(row['reference_price'],13)
    def test_render_report(self):
        h=self.r.batch_measure('1h',[{'op':'returns_at','as':'move','args':{'n':1}}],['BTCUSDT'])['handle'];v=self.r.render_report('Report\n{{table:a}}',{'a':{'handle':h,'columns':['symbol','measurements.move.ret_pct']}});text=Path(v['path']).read_text();value=self.r.store.load(h)['rows'][0]['measurements']['move']['ret_pct'];self.assertIn(format(value,'.6g'),text);self.assertEqual(self.r.inspect_result_table(h,columns=['measurements.move.ret_pct'])['rows'][0]['measurements.move.ret_pct'],value);self.assertIn(h,text);self.assertEqual(digest(Path(v['path'])),v['sha256'])
    def test_scope_rejected(self):
        with self.assertRaises(ValueError):self.r.inventory(['OTHERUSDT'])
    def test_cutoff_override_rejected(self):
        with self.assertRaises(ValueError):self.r.batch_measure('1h',[{'op':'returns_at','args':{'n':1,'cutoff_ms':0}}])
    def test_revision_mismatch(self):
        p=self.hist/'klines_BTCUSDT_1h.csv';p.write_text(p.read_text()+'\n');self.assertEqual(Evidence(self.man).get('BTCUSDT','1h')['status'],'invalid')
    def test_strict_availability(self):
        with self.assertRaises(ValueError):prepare_manifest(self.hist,self.syms,self.cut,self.root/'strict.json','strict_asof',self.cut+1)
    def test_stale_series(self):
        p=self.hist/'klines_SHORTUSDT_1h.csv';core.save_klines_csv(p,bars([10,11]),self.cut);prepare_manifest(self.hist,self.syms,self.cut,self.man);self.assertEqual(Evidence(self.man).get('SHORTUSDT','1h')['reason'],'stale latest closed bar')
    def test_optional_code_denied(self):
        self.assertFalse(self.r.capabilities()['novel_python_enabled'])
        with self.assertRaises(RuntimeError):self.r.run_local_python('result={}',symbols=['BTCUSDT'],lanes=['1h'])
    def test_optional_native_denied(self):
        with self.assertRaises(RuntimeError):self.r.acquire_more('1h',20)
    def test_optional_basis_denied(self):
        with self.assertRaises(RuntimeError):self.r.basis_specialist('screener_run',{})
    def test_arm_isolation(self):
        other=Research({**self.config,'intellectual_arm':'baseline','output_dir':str(self.root/'baseline')})
        try:
            with self.assertRaises(ValueError):other.read_resource('C03_RESEARCH_GUIDANCE.md')
            with self.assertRaises(ValueError):other.read_resource('C03_TRANSLATION_EXAMPLES.md')
            self.assertIn('Shared research mission',other.read_resource('COMMON_RESEARCH_MISSION.md')['text'])
        finally:other.close()
    def test_mcp_stdio(self):
        config=self.root/'config.json';write_json(config,self.config);msgs=[{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-03-26'}},{'jsonrpc':'2.0','id':2,'method':'tools/list'},{'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'capabilities','arguments':{}}}];p=subprocess.run([sys.executable,str(RUNTIME/'c03_mcp.py'),'--config',str(config)],input='\n'.join(json.dumps(m) for m in msgs)+'\n',text=True,capture_output=True,timeout=20,check=True);responses=[json.loads(l) for l in p.stdout.splitlines()];self.assertEqual(len(responses),3);self.assertIn('tools',responses[1]['result']);self.assertFalse(json.loads(responses[2]['result']['content'][0]['text'])['novel_python_enabled'])
    def test_mcp_bad_arguments(self):self.assertTrue(dispatch(self.r,{'method':'tools/call','params':{'name':'history','arguments':{'symbol':'BTCUSDT','lane':'1h','limit':'x'}}})['isError'])
    def test_retained_positioning(self):
        f=self.root/'oi.json';write_json(f,[{'symbol':'BTCUSDT','timestamp':self.cut-STEP,'sumOpenInterest':'10','sumOpenInterestValue':'100'},{'symbol':'BTCUSDT','timestamp':self.cut,'sumOpenInterest':'12','sumOpenInterestValue':'90'},{'symbol':'BTCUSDT','timestamp':self.cut+STEP,'sumOpenInterest':'100','sumOpenInterestValue':'1000'}]);mf=self.root/'pos.json';write_json(mf,{'entries':[{'symbol':'BTCUSDT','kind':'oi','period':'1h','file':str(f),'sha256':digest(f)}]});other=Research({**self.config,'positioning_manifest':str(mf),'output_dir':str(self.root/'position_out')})
        try:o=other.positioning('BTCUSDT','oi','1h');self.assertEqual(o['summary']['rows'],2);self.assertAlmostEqual(o['summary']['changes']['last_interval']['quantity_pct'],20)
        finally:other.close()


class SandboxStaticTests(unittest.TestCase):
    def test_allow_normal_syntax(self):validate('result={}\nfor s, lanes in data.items():\n    result[s]={"status":"evaluated","n":len(lanes["1h"])}')
    def test_block_import(self):
        with self.assertRaises(ValueError):validate('import os')
    def test_block_dunder(self):
        with self.assertRaises(ValueError):validate('x=(1).__class__')
    def test_block_private_names(self):
        with self.assertRaises(ValueError):validate('x=__builtins__')
    def test_unqualified_image_disabled(self):self.assertFalse(IsolatedRunner('sha256:'+'0'*64,False).available)

if __name__=='__main__':unittest.main()
