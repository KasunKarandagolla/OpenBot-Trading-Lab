"""Tests against real installed helper, manifest, owner lifecycle and report paths.

Synthetic evidence; no live network, model, or provider fixtures.
"""
import json
import sys
import tempfile
import unittest
import time
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'runtime'))
import comp01_core as core
import c03_math as cm
import c01_c02_context as ctx
import research_session as session
from c03_evidence import prepare_manifest, write_json, digest, Evidence
from c03_research import Research
import test_v114_release as fixtures

def bars(lane='15m',n=120,cutoff=7*86400000-1,start_price=100,drift=.2,qv=1000000):
    step=core.IV_MS[lane]; end=((cutoff+1)//step)*step
    out=[]
    for i in range(n):
        t=end-(n-i)*step;p=start_price+i*drift
        out.append(dict(t=t,ct=t+step-1,o=p,c=p+.1,h=p+.2,l=p-.1,v=qv/p,qv=qv,tb=qv/p*.6,tq=qv*.6))
    return out

def lens(ref='/population_shape/1h'):
    return dict(lens_id='test_lens',structural_horizon='1h',book_alignment='tactical',directional_scope='two_sided',lifecycle_disposition='new',thesis='Boundary pressure or failed reclaim',target_behavior='Retained closes versus failed approach',closest_look_alike='Inactive range',falsifier='Failed retention at reference',c01_evidence_refs=[ref])

def payload(run,cutoff,sha,lenses=None):
    return dict(schema=ctx.C02_SCHEMA_ID,source_run_id=run,cutoff_ms=cutoff,context_digest_sha256=sha,anticipation_status='populated',lenses=[lens()] if lenses is None else lenses)

class Metrics(unittest.TestCase):
    def test_efficiency_canonical_and_bounded(self):
        r=bars()
        self.assertEqual(ctx.compute_regime_metrics(r,lane='15m')['signed_efficiency'],cm.signed_efficiency(r,8)['signed_efficiency'])
        # Overnight/gap-like opens must not inflate close-path efficiency > 1.
        for i,b in enumerate(r):
            b.update(o=b['c'],h=b['c']+.2,l=b['c']-.2)
        self.assertLessEqual(abs(ctx.compute_regime_metrics(r,lane='15m')['signed_efficiency']),1)
    def test_stale_gap_missing(self):
        r=bars(); cut=r[-1]['ct']
        self.assertEqual(ctx.compute_regime_metrics(r[:-1],lane='15m',cutoff_ms=cut)['state'],'unknown')
        self.assertEqual(ctx.compute_regime_metrics(r[:40]+r[41:],lane='15m')['status'],'unavailable')
        self.assertEqual(ctx.build_benchmark_auction_state([],symbol='BTCUSDT')['status'],'unavailable')
    def test_auction_exact_and_missing_anchor(self):
        r=bars(n=120); cut=r[-1]['ct']
        a=ctx.build_benchmark_auction_state(r,symbol='BTCUSDT',cutoff_ms=cut)
        self.assertEqual(a['anchored_daily_vwap']['status'],'ok')
        self.assertIsNone(a['anchored_weekly_vwap']['vwap'])
        self.assertEqual(a['developing_value_profile']['profile_kind'],'developing_trailing_window')
        self.assertLess(a['frozen_reference_profile']['to_close_ms'],a['developing_value_profile']['from_open_ms'])
    def test_quote_flow_no_base_fabrication(self):
        r=bars(n=9)
        self.assertAlmostEqual(ctx.compute_candle_flow_proxies(r)['taker_buy_share'],.6)
        r[-1]['tq']=None
        d=ctx.compute_candle_flow_proxies(r)
        self.assertEqual(d['measured_bars'],7);self.assertEqual(d['coverage_status'],'partial')
        self.assertAlmostEqual(d['signed_delta_proxy_quote'],1_400_000)
        for b in r:b['tq']=None
        self.assertIsNone(ctx.compute_candle_flow_proxies(r)['taker_buy_share'])
    def test_invalid_quote_and_stale_flow(self):
        for bad in (None,float('nan')):
            r=bars(n=9);r[-1]['qv']=bad
            d=ctx.compute_candle_flow_proxies(r,lane='15m',cutoff_ms=r[-1]['ct'])
            self.assertIsNone(d['taker_buy_share']);json.dumps(d,allow_nan=False)
        r=bars(n=9)
        self.assertEqual(ctx.compute_candle_flow_proxies(r[:-1],lane='15m',cutoff_ms=r[-1]['ct'])['status'],'unavailable')
    def test_population_reapproach_and_sustained_quiet(self):
        r=bars(n=80,drift=0);cut=r[-1]['ct']
        # A volatile episode outside the reference then a sustained quiet range.
        for b in r[:-32]:b.update(h=108,l=92)
        # Three prior closes above reference high, then re-approach below it.
        z=[dict(b) for b in r]
        for b in z[-8:-5]:b.update(c=100.6,h=100.7)
        z[-1].update(c=100.19,h=100.2)
        data={'QUIET':r,'LID':z}
        with patch.object(ctx.cm,'frozen_range_chronology',wraps=ctx.cm.frozen_range_chronology) as measure:
            out=ctx.build_reference_population_shape(data,benchmark_bars=[],turnover_24h={s:30e6 for s in data},cutoff_ms=cut,lane='15m',prior_cohort_symbols=set(data))
        self.assertEqual(measure.call_count,2)
        self.assertGreaterEqual(out['non_exclusive_observations']['boundary_prox_hi'],1)
        self.assertEqual(out['obs_range_history_pct']['n'],2)
        self.assertEqual(out['obs_range_ratio_to_ref_median']['n'],2)
        self.assertLessEqual(out['obs_range_history_pct']['median'],50)
    def test_one_spike_does_not_create_compression(self):
        r=bars(n=80,drift=0)
        r[-12].update(h=108,l=92)
        out=ctx.build_reference_population_shape({'TEST':r},benchmark_bars=[],turnover_24h={'TEST':30e6},cutoff_ms=r[-1]['ct'],lane='15m')
        self.assertAlmostEqual(out['obs_range_ratio_to_ref_median']['median'],1.0)
        self.assertEqual(out['non_exclusive_observations']['compressed_coils_abv_vwap']+out['non_exclusive_observations']['compressed_coils_blw_vwap'],0)
    def test_population_canonical_keys_coverage_and_dependency(self):
        r=bars(); p=ctx.build_reference_population_shape({'BTCUSDT':r,'ETHUSDT':r,'SMALLUSDT':r},
            benchmark_bars=r,turnover_24h={'BTCUSDT':40e6,'ETHUSDT':30e6,'SMALLUSDT':5e6,'MISSINGUSDT':25e6},
            cutoff_ms=r[-1]['ct'],lane='15m',eligible_symbols=['BTCUSDT','ETHUSDT','SMALLUSDT','MISSINGUSDT','UNKNOWNUSDT'])
        self.assertEqual(p['full_eligible_count'],5);self.assertEqual(p['reference_cohort_count'],3)
        self.assertEqual(p['evaluated_count'],2);self.assertEqual(p['unevaluable_count'],1)
        self.assertEqual(p['turnover_unknown_count'],1);self.assertEqual(p['dependency_summary']['btc_relative_return_pct']['n'],1)
        self.assertAlmostEqual(p['dependency_summary']['btc_beta']['median'],1)
        self.assertEqual(p['qv_ratio_all']['median'],1.0)
        self.assertFalse(p['cohort_is_eligibility_gate'])
    def test_no_btc_no_fake_independence(self):
        r=bars();p=ctx.build_reference_population_shape({'ETHUSDT':r},benchmark_bars=[],turnover_24h={'ETHUSDT':30e6},cutoff_ms=r[-1]['ct'],lane='15m')
        self.assertEqual(p['evaluated_count'],1);self.assertIsNone(p['dependency_summary']['btc_beta']['median'])
    def test_actual_digest_keys(self):
        raw={'overview':{'universe':{'cohort_top10_movers_up':[{'symbol':'PEPEUSDT'}],'premium_summary':{'funding_by_interval':{'8':{'top5':[{'symbol':'PEPEUSDT'}]}}}}},'positioning':{'oi':{'columns':['symbol','lane'],'rows':[['PEPEUSDT','4h'],['BTCUSDT','4h']]}}}
        clean=ctx.sanitize_digest_for_c02(raw)
        self.assertNotIn('PEPEUSDT',json.dumps(clean));self.assertIn('PEPEUSDT',json.dumps(raw));self.assertIn('BTCUSDT',json.dumps(clean))
    def test_dict_table_sanitizer(self):
        raw={'positioning':{'columns':['symbol','lane'],'rows':[{'symbol':'ALT','lane':'4h'},{'symbol':'BTCUSDT','lane':'1h'}]}}
        out=ctx.sanitize_digest_for_c02(raw)['positioning']
        self.assertEqual(out['rows'],[{'symbol':'BTCUSDT','lane':'1h'}])
        self.assertEqual(out['omitted_nonbenchmark_rows_count'],1)
    def test_catalyst_clocks(self):
        self.assertEqual(ctx.format_catalyst_freshness('fresh',cutoff_ms=1000)['status'],'unknown')
        with self.assertRaises(ValueError):ctx.format_catalyst_freshness('fresh',verified_utc='2026-12-18T00:00:00Z',cutoff_ms=1000)
        out=ctx.format_catalyst_freshness('carried_forward',verified_utc='1970-01-01T00:00:00Z',cutoff_ms=1000,event_time_ms=999,upcoming_event='test')
        self.assertIsNone(out['upcoming_event']);self.assertEqual(out['past_event_unverified'],'test')

class Contracts(unittest.TestCase):
    def setUp(self):self.c={'population_shape':{'1h':{'status':'ok'}}};self.p=payload('run',123,'a'*64)
    def valid(self,p):return ctx.validate_c02_anticipation(p,source_run_id='run',cutoff_ms=123,context_sha256='a'*64,context=self.c)['valid']
    def test_payload_identity_and_refs(self):
        self.assertTrue(self.valid(self.p))
        for k,v in [('cutoff_ms',124),('context_digest_sha256','b'*64),('source_run_id','other')]:
            self.assertFalse(self.valid(dict(self.p,**{k:v})))
        self.assertFalse(self.valid(payload('run',123,'a'*64,[lens('/fake')])))
    def test_conflicting_lifecycle(self):
        p=dict(self.p,carryover_revalidations=[dict(lens_id='test_lens',disposition='retired',reason='contradiction')])
        self.assertFalse(self.valid(p))
        self.assertFalse(self.valid(dict(self.p,lenses=[dict(lens(),lifecycle_disposition='suspended')])))
    def test_mcp_schemas(self):
        import c03_mcp as m
        for name,args in [
            ('batch_measure',{'lane':'4h','measurements':[{'op':'signed_efficiency'}]}),
            ('render_report',{'markdown':'test','independent_discovery':{'status':'exception','exception_reason':'test'}}),
            ('candidate_dossier',{'symbol':'BTCUSDT','outstanding_questions':['test']})]:
            m.validate_args(m.TOOLS[name][1],args,tool_name=name)
        with self.assertRaises(m.ValidationError):
            m.validate_args(m.TOOLS['batch_measure'][1],{'lane':'4h','measurements':[],'symbols':'ALL_AUTHORIZED'},tool_name='batch_measure')
    def test_index_only_scope(self):
        from types import SimpleNamespace
        e=SimpleNamespace(symbols=['INDEX1'],metadata={'INDEX1':{'contract_type':'INDEX'}})
        self.assertEqual(ctx.discovery_scope(e),['INDEX1'])
    def test_empty_and_limits(self):
        self.assertFalse(self.valid(dict(self.p,anticipation_status='empty_unattractive',status_rationale='none')))
        self.assertTrue(self.valid(dict(self.p,anticipation_status='empty_unattractive',lenses=[],status_rationale='none')))
        self.assertTrue(self.valid(dict(self.p,anticipation_status='limited',lenses=[],status_rationale='missing')))
    def test_lineage_requires_disposition(self):
        prior=dict(lenses=[dict(lens(),lens_id='earlier')])
        self.assertFalse(ctx.validate_c02_anticipation(self.p,prior=prior)['valid'])
        p=dict(self.p,carryover_revalidations=[dict(lens_id='earlier',disposition='unassessed',reason='not refreshed')])
        self.assertTrue(ctx.validate_c02_anticipation(p,prior=prior)['valid'])

class RealManifest(unittest.TestCase):
    def test_manifest_root_and_hashes(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);h=root/'klines';h.mkdir(); r=bars()
            for s in ('BTCUSDT','ETHUSDT'):core.save_klines_csv(h/f'klines_{s}_15m.csv',r)
            mp=root/'manifest.json';prepare_manifest(h,['BTCUSDT','ETHUSDT','NODATAUSDT'],r[-1]['ct'],mp,metadata={s:{'contract_type':'COIN'} for s in ('BTCUSDT','ETHUSDT','NODATAUSDT')},run_id='test')
            c=ctx.build_c01_v131_context_bundle(root,mp,cutoff_ms=r[-1]['ct'])['context_bundle']
            self.assertEqual(c['population_shape']['15m']['evaluated_count'],2)
            self.assertEqual(c['population_shape']['15m']['turnover_unknown_count'],1)
            (h/'klines_ETHUSDT_15m.csv').write_text('tampered')
            c=ctx.build_c01_v131_context_bundle(root,mp,cutoff_ms=r[-1]['ct'])['context_bundle']
            self.assertEqual(c['population_shape']['15m']['evaluated_count'],1)
    def test_synthetic_population_speed(self):
        r=bars(n=288)
        data={f'TEST{i}USDT':r for i in range(110)}
        t=time.perf_counter()
        p=ctx.build_reference_population_shape(data,benchmark_bars=r,turnover_24h={s:30e6 for s in data},cutoff_ms=r[-1]['ct'],lane='15m')
        print(f'Native synthetic reference population (110 x 288, one lane): {time.perf_counter()-t:.3f}s')
        self.assertEqual(p['evaluated_count'],110)

class HostLifecycle(unittest.TestCase):
    def setUp(self):
        self.f=fixtures.Lifecycle()
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.s=self.f.s;self.s['c01_c02_v131_enabled']=True
        ev=self.f.f.ev;cut=35*86400000-1
        self.f.f.cut=cut
        ss=session.read(ev/'raw'/'snapshot_summary.json');ss['cutoff_ms']=cut;write_json(ev/'raw'/'snapshot_summary.json',ss)
        ar=session.read(ev/'acquisition_report.json');ar.update(cutoff_ms=cut,acquisition_start_ms=cut+10,acquisition_end_ms=cut+1000);write_json(ev/'acquisition_report.json',ar)
        for sym in self.f.f.syms:
            for lane in ctx.LANES:core.save_klines_csv(ev/'klines'/f'klines_{sym}_{lane}.csv',bars(lane,cutoff=cut))
        with patch.object(session.c01_routine,'run_c01_routine',self.f.fake_routine):
            self.start=session.start(self.s,True)
        self.run=Path(self.start['run_dir']);self.research=self.run/'research'
        Path(self.start['market_context_output']).write_text('Frozen test narrative',encoding='utf-8')
        self.p=payload(self.start['run_id'],self.start['cutoff_ms'],self.start['c01_v131_context_sha256'])
    def attach(self):
        write_json(self.research/'C02_ANTICIPATION.json',self.p)
        return session.attach(self.s,self.start['run_id'])
    def test_attach_real_identity_renderer_and_missing(self):
        with self.assertRaisesRegex(ValueError,'requires C02'):session.attach(self.s,self.start['run_id'])
        self.p['source_run_id']='unrelated'
        with self.assertRaisesRegex(ValueError,'source_run_id'):self.attach()
        self.p['source_run_id']=self.start['run_id']
        (self.research/'C02_OUTPUT.md').write_text('inconsistent stale prose')
        h=self.attach();cfg=session.read(h['config'])
        self.assertNotIn('inconsistent stale prose',Path(cfg['c02_output']).read_text())
        self.assertIn('Regime, auction',Path(cfg['market_context']).read_text())
    def test_real_native_scan_receipt_and_finish(self):
        h=self.attach();cfg=session.read(h['config']);r=Research(cfg);self.addCleanup(r.close)
        with self.assertRaisesRegex(ValueError,'independent discovery'):r.render_report('Missing receipt')
        ref=r.batch_measure('1h',[{'op':'signed_efficiency','args':{'n':8}}],symbols=['BTCUSDT'])['handle']
        rec=dict(status='completed',method_or_query='independent structural contrast',evidence_handles=[ref],material_findings=[],requires_docker_or_basis=False)
        with self.assertRaisesRegex(ValueError,'incomplete authorized population'):r.render_report('Narrow scan',independent_discovery=rec)
        rec['evidence_handles']=[r.batch_measure(l,[{'op':'signed_efficiency','args':{'n':8}}],symbols='ALL_AUTHORIZED')['handle'] for l in ctx.LANES]
        with self.assertRaisesRegex(ValueError,'requires the current opportunity_discovery'):
            r.render_report('Legacy batch handles alone',independent_discovery=rec)
        rec['evidence_handles'].append(r.opportunity_discovery()['handle'])
        rec.update(comparative_decisions=[],no_investigation_reason='Fixture verifies the retained population and publication receipt.')
        r.render_report('Native independent exploration',independent_discovery=rec)
        audit=session.read(Path(cfg['output_dir'])/'report_evidence.json')['independent_discovery']['audit']
        self.assertTrue(audit['coverage_verified']); self.assertEqual(audit['coverage']['15m']['evaluated'],2)
        result=session.finish(self.s,self.start['run_id'])
        self.assertEqual(result['status'],'published')
    def test_exception_requires_degraded(self):
        h=self.attach();r=Research(session.read(h['config']));self.addCleanup(r.close)
        r.render_report('Unavailable independent scan',independent_discovery={'status':'exception','exception_reason':'test reason','evidence_handles':None})
        with self.assertRaisesRegex(ValueError,'partial/degraded'):session.finish(self.s,self.start['run_id'])
        self.assertEqual(session.finish(self.s,self.start['run_id'],degraded=True)['status'],'published_degraded')
    def test_context_hash_tamper(self):
        h=self.attach();cfg=session.read(h['config']);Path(cfg['c02_anticipation']).write_text('{}')
        r=Research(cfg);self.addCleanup(r.close)
        with self.assertRaisesRegex(ValueError,'context hash mismatch'):r.context()
    def test_catalyst_same_second_and_failed_attach_no_writes(self):
        from datetime import datetime,timezone
        src=self.research/'MARKET_CONTEXT.md';original=src.read_bytes()
        old_c02=self.research/'C02_OUTPUT.md';old_c02.write_text('old')
        write_json(self.research/'C01_CATALYST.json',{'status':'fresh','source':'external/missing.json'})
        with self.assertRaisesRegex(ValueError,'current verified external source'):self.attach()
        self.assertEqual(src.read_bytes(),original);self.assertEqual(old_c02.read_text(),'old')
        self.assertFalse((self.run/'owner'/'C02_ANTICIPATION.json').exists())
        tm=(session.now_ms()//1000-1)*1000
        session.update(self.run,started_ms=tm+750)
        write_json(self.research/'external'/'source.json',{'status':'verified','url':'https://example.com/source','retrieved_utc':datetime.fromtimestamp(tm/1000,timezone.utc).isoformat(),'claim':'Synthetic test source'})
        write_json(self.research/'C01_CATALYST.json',{'status':'fresh','source':'external/source.json','upcoming_event':'test','event_time_ms':tm})
        cfg=session.read(self.attach()['config']);stamp=session.read(Path(cfg['c01_catalyst_freshness']))
        self.assertEqual(stamp['status'],'fresh');self.assertIsNone(stamp['upcoming_event'])
        self.assertEqual(stamp['past_event_unverified'],'test')
    def test_missing_required_finish_binding(self):
        h=self.attach();cfg=session.read(h['config']);r=Research(cfg);self.addCleanup(r.close)
        r.render_report('Unavailable independent scan',independent_discovery={'status':'exception','exception_reason':'test reason'})
        cfg.pop('c02_anticipation');write_json(h['config'],cfg)
        with self.assertRaisesRegex(ValueError,'missing v1.3.1 context binding'):session.finish(self.s,self.start['run_id'],degraded=True)
    def test_prior_published_cohort_independent_of_targeted(self):
        cfg=session.read(self.attach()['config']);cut=self.start['cutoff_ms']
        root=Path(self.s['runs_dir'])
        for suffix,offset,status,scope in [('11111111',300,'published','complete'),('22222222',200,'published','targeted'),('33333333',100,'c03_ready','complete')]:
            runid='research-20260101T000000Z-'+suffix;d=root/runid/'owner';d.mkdir(parents=True)
            c=cut-offset;write_json(d/'state.json',{'run_id':runid,'cutoff_ms':c,'status':status})
            obj={'population_shape':{'1h':{'status':'ok'}}};write_json(d/'c01_v131_context.json',obj)
            p=payload(runid,c,digest(d/'c01_v131_context.json'));write_json(d/'C02_ANTICIPATION.json',p)
            write_json(d/'c01_reference_membership.json',{'source_run_id':runid,'cutoff_ms':c,'symbols':[suffix]})
            write_json(d/'c03_config.json',{'sync_scope':scope,'c02_anticipation':str(d/'C02_ANTICIPATION.json'),'c02_anticipation_sha256':digest(d/'C02_ANTICIPATION.json'),'c01_v131_context_sha256':digest(d/'c01_v131_context.json'),'c01_reference_membership_sha256':digest(d/'c01_reference_membership.json')})
        self.assertEqual(session.prior_reference_membership(self.s,before_cutoff_ms=cut),{'11111111'})
        self.assertTrue(session.prior_c02_carryover(self.s,before_cutoff_ms=cut)['run_id'].endswith('22222222'))
    def test_forged_fresh_catalyst_rejected(self):
        write_json(self.research/'C01_CATALYST.json',{'status':'fresh','source':'external/nonexistent.json'})
        with self.assertRaisesRegex(ValueError,'current verified external source'):self.attach()

if __name__=='__main__':unittest.main()
