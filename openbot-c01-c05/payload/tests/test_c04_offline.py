"""C04 portable contracts. Synthetic fixtures are not historical reasoning evidence."""
import copy
import json
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
from c04_economics import geometry,carry_sensitivity,reference_friction,adjusted_geometry
from c04_conditions import evaluate_lifecycle,validate_condition,evaluate
from c04_context import prepare,load_case,EvidenceReader,read_json
from c04_handover import validate_draft,SCHEMA
from c04_offline import write_bundle
from c04_diagnostics import count_claim,watermark_relation
import intelligence_state as ist

H='a'*32; H2='b'*32; H3='c'*32

def price(kind='closed_bar',op='lt',level=98):
    return dict(kind='price',symbol='EXAMPLEUSDT',observation_type=kind,lane='1h' if kind=='closed_bar' else None,op=op,level=level,max_age_ms=100,reference_handle=H)

def obs(kind,price,t=100):
    return dict(symbol='EXAMPLEUSDT',observation_type=kind,lane='1h' if kind=='closed_bar' else None,observed_ms=t,price=price,eligible=True)

def context():
    return dict(source_run_id='research-fixture',source_cutoff_ms=90,handover_sha256='d'*64,candidates=[dict(opportunity_id='upstream',symbol='EXAMPLEUSDT')],evidence_status={H:{'eligible':False}})

def draft():
    return dict(schema=SCHEMA,c04_run_id='c04-fixture',source_run_id='research-fixture',source_cutoff_ms=90,source_handover_sha256='d'*64,decision_ms=100,base_state_revision=0,comparison_summary='Synthetic contract exercise, not a recommendation.',opportunities=[dict(opportunity_id='example:1h:thesis',revision=1,source_opportunity_ids=['upstream'],symbol='EXAMPLEUSDT',horizon='1h',direction='long',thesis='Hypothetical developing structure',development='Synthetic case',comparison='Hypothetical contrast',timing='Unknown',negative_knowledge='None yet',rivals=['Alternative'],limitations=['Synthetic'],attention='high',preparation='suitable_conditional',market_readiness='conditional',disposition='developed',supporting_handles=[H],dependency_links=[dict(kind='other',ref='test')],conditions=dict(wake={'kind':'clock_at_or_after','at_ms':100},readiness=price(op='gt',level=101),invalidation=price(),expiry={'kind':'clock_at_or_after','at_ms':500}),scenarios=[dict(scenario_id='s1',direction='long',rationale='Synthetic',entry_region=dict(low=100,high=102,basis='Synthetic origin',condition='Conditional',origin_handles=[H]),invalidation=dict(level=98,basis='Synthetic boundary',condition='Hourly close below',observation_type='closed_bar',lane='1h',binding=None),references=[dict(id='near',level=103,role='obstacle',basis='Hypothetical',binding=None),dict(id='far',level=110,role='destination',basis='Hypothetical',condition='After near clears',binding=None)])],c05_obligations=['Check final feasibility'])])

class Economics(unittest.TestCase):
    def test_link_intervals(self):
        g=geometry('long',7.36,7.4,7.29,[dict(id='near',level=7.461),dict(id='far',level=7.584)])
        self.assertAlmostEqual(g['references'][0]['gross_r']['min'],.061/.11)
        self.assertAlmostEqual(g['references'][0]['gross_r']['max'],.101/.07)
        self.assertAlmostEqual(g['references'][1]['gross_r']['min'],.184/.11)
        self.assertAlmostEqual(g['references'][1]['gross_r']['max'],.224/.07)
    def test_short_mirror(self):
        g=geometry('short',98,100,102,[dict(id='far',level=90),dict(id='near',level=97)])
        self.assertEqual([v['id'] for v in g['references']],['near','far'])
        self.assertEqual(g['references'][0]['gross_r'],{'min':.25,'max':1.5})
    def test_invalid_risk_and_negative_room(self):
        g=geometry('long',98,100,99,[dict(id='near',level=97)])
        self.assertFalse(g['risk_positive_entire_region']);self.assertIsNone(g['references'][0]['gross_r']);self.assertLess(g['references'][0]['room_price']['max'],0)
    def test_crossing_obstacle(self):
        g=geometry('long',100,102,98,[dict(id='x',level=101)])
        self.assertEqual(g['references'][0]['relation'],'intersects_entry_region')
    def test_numeric_rejections(self):
        for v in (True,float('nan'),float('inf'),0,-1):
            with self.subTest(v=v),self.assertRaises(ValueError):geometry('long',v,102,98,[])
        with self.assertRaises(ValueError):geometry('long',102,100,98,[])
    def test_carry_direction_and_cadence(self):
        self.assertAlmostEqual(carry_sensitivity('short',-.201,1,4)['cost_pct'],.804)
        self.assertAlmostEqual(carry_sensitivity('long',-.201,1,4)['cost_pct'],-.804)
        self.assertEqual(carry_sensitivity('long',.01,8,0)['cost_pct'],0)
        with self.assertRaises(ValueError):carry_sensitivity('long',.01,8,0.5)
    def test_missing_cost_not_zero(self):
        r=reference_friction('long',{'status':'unacquired'},fee_rt_bps=10,carry_cost_pct=0,slippage_includes_spread=True)
        self.assertIsNone(r['total_sensitivity_bps'])
    def test_one_side_missing(self):
        self.assertIsNone(reference_friction('short',{'status':'measured','notional_usd':50000,'buy_bps':5},fee_rt_bps=10,carry_cost_pct=0,slippage_includes_spread=True)['total_sensitivity_bps'])
    def test_spread_double_count(self):
        with self.assertRaises(ValueError):reference_friction('long',{'status':'measured','notional_usd':1000,'buy_bps':1,'sell_bps':2},extra_spread_bps=2,slippage_includes_spread=True)
    def test_friction_signed(self):
        r=reference_friction('short',{'status':'measured','notional_usd':1000,'buy_bps':1,'sell_bps':2},fee_rt_bps=10,carry_cost_pct=-.02,slippage_includes_spread=True)
        self.assertEqual(r['entry_slippage_bps'],2);self.assertEqual(r['total_sensitivity_bps'],11)
    def test_net_asymmetric(self):
        x=adjusted_geometry('long',100,100,98,104,.1,.2)
        self.assertAlmostEqual(x['net_r']['min'],3.9/2.2)
        self.assertIsNone(adjusted_geometry('long',100,100,98,104,None,.2)['net_r'])

class Conditions(unittest.TestCase):
    def test_intrabar_not_closed_invalidation(self):
        c=draft()['opportunities'][0]['conditions']
        x=evaluate_lifecycle(c,[obs('closed_bar',99),obs('live_snapshot',97)],100)
        self.assertFalse(x['invalidation']);self.assertFalse(x['structural_ready_supported'])
        x=evaluate_lifecycle(c,[obs('closed_bar',97)],100);self.assertTrue(x['invalidation'])
    def test_unknown_closed_bar(self):self.assertIsNone(evaluate(price(),[obs('live_snapshot',97)],100))
    def test_future_stale_conflicting(self):
        for observations in ([obs('closed_bar',97,101)],[obs('closed_bar',97,0)],[obs('closed_bar',97),obs('closed_bar',99)]):
            self.assertIsNone(evaluate(price(),observations,101 if observations[0]['observed_ms']==0 else 100))
    def test_three_value_all_any(self):
        p=price();q={'kind':'event_confirmed','id':'event','description':'confirmed'}
        self.assertFalse(evaluate({'kind':'all','conditions':[p,q]},[obs('closed_bar',99)],100))
        self.assertIsNone(evaluate({'kind':'all','conditions':[p,q]},[obs('closed_bar',97)],100))
        self.assertTrue(evaluate({'kind':'any','conditions':[p,q]},[obs('closed_bar',97)],100))
    def test_clock_not_readiness(self):
        c=draft()['opportunities'][0]['conditions'];c['readiness']={'kind':'clock_at_or_after','at_ms':100}
        with self.assertRaises(ValueError):evaluate_lifecycle(c,[],100)
    def test_expiry_and_unknown_block(self):
        c=draft()['opportunities'][0]['conditions'];c['expiry']={'kind':'clock_at_or_after','at_ms':100}
        x=evaluate_lifecycle(c,[obs('closed_bar',103)],100);self.assertFalse(x['structural_ready_supported']);self.assertTrue(x['expiry'])
        c['expiry']={'kind':'clock_at_or_after','at_ms':1000};c['invalidation']=None
        self.assertFalse(evaluate_lifecycle(c,[obs('closed_bar',103)],100)['structural_ready_supported'])
    def test_condition_expression_rejected(self):
        with self.assertRaises(ValueError):validate_condition({'kind':'python','code':'print(1)'})

class Handover(unittest.TestCase):
    def test_draft_and_geometry(self):
        r=validate_draft(draft(),context());self.assertEqual(r['requested_preparation_count'],1);self.assertFalse(r['production_routable']);self.assertTrue(r['opportunities'][0]['blocking_evidence_and_geometry'])
    def test_zero_allowed(self):
        d=draft();d['opportunities']=[];d['zero_preparation_rationale']='No sufficiently developed hypothesis';self.assertEqual(validate_draft(d,context())['requested_preparation_count'],0)
    def test_no_fake_execution(self):
        d=draft();d['opportunities'][0]['leverage']=10
        with self.assertRaises(ValueError):validate_draft(d,context())
    def test_wrong_source(self):
        d=draft();d['source_cutoff_ms']=91
        with self.assertRaises(ValueError):validate_draft(d,context())
    def test_unknown_handle(self):
        d=draft();d['opportunities'][0]['supporting_handles'].append(H2)
        with self.assertRaises(ValueError):validate_draft(d,context())
    def test_preparation_not_readiness(self):
        d=draft();d['opportunities'][0]['preparation']='suitable_now'
        with self.assertRaises(ValueError):validate_draft(d,context())
    def test_retained_no_geometry(self):
        d=draft();o=d['opportunities'][0];o.update(preparation='unresolved',scenarios=[],disposition='retained');d['zero_preparation_rationale']='not sufficiently developed'
        self.assertEqual(validate_draft(d,context())['requested_preparation_count'],0)
    def test_lineage_cycle(self):
        d=draft();o=d['opportunities'][0];o.update(predecessor_id='another',evolution_reason='change');p=copy.deepcopy(o);p.update(opportunity_id='another',predecessor_id=o['opportunity_id']);d['opportunities'].append(p)
        with self.assertRaises(ValueError):validate_draft(d,context())
    def test_bundle_immutable(self):
        d=draft();r=validate_draft(d,context())
        with tempfile.TemporaryDirectory() as td:
            out=Path(td)/'result';m=write_bundle(out,d,r)
            self.assertFalse(m['production_routable']);self.assertEqual(len(m['files']),3)
            for n,h in m['files'].items():self.assertEqual(hashlib.sha256((out/n).read_bytes()).hexdigest(),h)
            with self.assertRaises(FileExistsError):write_bundle(out,d,r)

class Evidence(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);(self.root/'run').mkdir();self.reg={}
    def tearDown(self):self.tmp.cleanup()
    def put(self,h,data,source='native_closed_kline_math'):
        p=self.root/'run'/f'{h}.json';p.write_text(json.dumps(data));self.reg[h]=ist.make_registry_entry(self.root,'run',p.name,source,90,95)
    def test_partial_profile_cannot_be_promoted(self):
        self.put(H,{'handle':H,'provenance':{'tool':'basis_profile','specialist_status':'partial'},'poc':100},'basis_profile')
        self.reg[H]['eligibility']='complete_reconciled';self.reg[H]['status']='complete_reconciled'
        r=EvidenceReader(self.reg,self.root,100).inspect(H);self.assertFalse(r['eligible']);self.assertEqual(r['status'],'partial')
    def test_reconciled_profile(self):
        self.put(H,{'handle':H,'provenance':{'tool':'basis_profile','specialist_status':'complete_reconciled'},'poc':100},'basis_profile')
        self.assertTrue(EvidenceReader(self.reg,self.root,100).inspect(H)['eligible'])
    def test_missing_dependency(self):
        self.put(H,{'handle':H,'provenance':{'handles':[H2]}})
        self.assertFalse(EvidenceReader(self.reg,self.root,100).inspect(H)['eligible'])
    def test_dependency_cycle(self):
        self.put(H,{'handle':H,'provenance':{'handles':[H2]}});self.put(H2,{'handle':H2,'provenance':{'handles':[H]}})
        self.assertFalse(EvidenceReader(self.reg,self.root,100).inspect(H)['eligible'])
    def test_digest_and_future(self):
        self.put(H,{'handle':H,'value':1});self.assertFalse(EvidenceReader(self.reg,self.root,94).inspect(H)['eligible'])
        (self.root/'run'/f'{H}.json').write_text('{}');self.assertFalse(EvidenceReader(self.reg,self.root,100).inspect(H)['eligible'])
    def test_path_traversal(self):
        self.put(H,{'handle':H});self.reg[H]['source_path']='../bad.json';self.assertFalse(EvidenceReader(self.reg,self.root,100).inspect(H)['eligible'])
    def test_duplicate_json_key(self):
        p=self.root/'dup.json';p.write_text('{"a":1,"a":2}')
        with self.assertRaises(ValueError):read_json(p)
    def test_exact_binding(self):
        self.put(H,{'handle':H,'rows':[{'symbol':'EXAMPLEUSDT','lane':'1h','measurements':{'low':98,'near':103,'far':110}}]})
        d=draft();s=d['opportunities'][0]['scenarios'][0]
        for row,field in [(s['invalidation'],'low'),(s['references'][0],'near'),(s['references'][1],'far')]:row['binding']={'handle_id':H,'field':f'rows.0.measurements.{field}','symbol':'EXAMPLEUSDT','lane':'1h'}
        r=validate_draft(d,context(),reader=EvidenceReader(self.reg,self.root,100));self.assertFalse(r['opportunities'][0]['blocking_evidence_and_geometry'])
        s['references'][0]['level']=104
        r=validate_draft(d,context(),reader=EvidenceReader(self.reg,self.root,100));self.assertTrue(any('numeric mismatch' in b for b in r['opportunities'][0]['blocking_evidence_and_geometry']))

class Diagnostics(unittest.TestCase):
    def test_direction_inversion(self):
        a=dict(symbol='EXAMPLEUSDT',lane='1h',reference_handle=H,reference_type='swing_high',construct='closed_count',level=100,window_start_ms=0,window_end_ms=90)
        c={'anchor':a,'side':'above','count':7};m={'anchor':a,'above_count':1,'below_count':7,'total':8}
        self.assertEqual(count_claim(c,m)['status'],'measured_claim_conflict');self.assertFalse(count_claim(c,m)['automatic_invalidation'])
        m['anchor']=dict(a,level=101);self.assertEqual(count_claim(c,m)['status'],'not_comparable')
    def test_watermark_not_invalidation(self):
        r=watermark_relation(symbol='X',boundary_symbol='X',boundary_level=100,boundary_lane='4h',boundary_observed_ms=90,local_price=99,local_lane='15m',local_close_ms=95,decision_ms=100)
        self.assertEqual(r['relation'],'below');self.assertFalse(r['automatic_invalidation'])

class FrozenSnapshotTests(unittest.TestCase):
    def test_native_snapshot_reader_and_renderer(self):
        from c04_frozen import FrozenSnapshot
        from market_cache import _write_snapshot_sqlite
        from c04_context import sha256
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)/'research-fixture'; rows=[]; step=3600000
            for i in range(32):
                price=100+i*.1
                rows.append(dict(t=i*step,ct=(i+1)*step-1,o=price,h=price+1,l=price-1,c=price+.05,v=10,qv=1000,tb=5,tq=500,tc=2))
            cutoff=32*step-1
            _write_snapshot_sqlite(root,'research-fixture',['EXAMPLEUSDT'],['1h'],cutoff,{'1h':{'EXAMPLEUSDT':rows}},{})
            before=sha256(root/'evidence_snapshot.sqlite')
            with FrozenSnapshot(root,expected_run_id='research-fixture',expected_cutoff_ms=cutoff,expected_sha256=before) as snap:
                self.assertEqual(snap.bars('EXAMPLEUSDT','1h',20)[-1]['ct'],cutoff)
                self.assertEqual(snap.measures('EXAMPLEUSDT','1h',32)['bars'],32)
                output=Path(td)/'chart.png';res=snap.chart('EXAMPLEUSDT','1h',output,32)
                self.assertEqual(res['sha256'],sha256(output));self.assertFalse(res['vp_rendered'])
                with Image.open(output) as im:self.assertGreater(im.width,100)
                with self.assertRaises(ValueError):snap.chart('EXAMPLEUSDT','1h',root/'new.png',32)
            self.assertEqual(sha256(root/'evidence_snapshot.sqlite'),before)
            with self.assertRaises(ValueError):FrozenSnapshot(root,expected_run_id='wrong',expected_cutoff_ms=cutoff)
            with self.assertRaises(ValueError):FrozenSnapshot(root,expected_run_id='research-fixture',expected_cutoff_ms=cutoff,expected_sha256='0'*64)

class WorkspaceTests(unittest.TestCase):
    def test_bound_workspace_denies_unavailable_and_path_actions(self):
        from c04_workspace import C04Workspace
        from c04_context import sha256
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);h=root/'c03_handover.json'
            h.write_text(json.dumps(dict(schema='openbot-c03-handover-v1.1',run_id='research-fixture',cutoff_ms=90,scope='complete',universe_denominators={'eligible_coin':0,'evaluated_native':0},dependency_clusters=[],priority=[],reserve=[],controls=[],wider_evidence_index={'fixture':H}))) 
            w=C04Workspace(root,run_id='research-fixture',cutoff_ms=90,handover_sha256=sha256(h),decision_ms=100)
            self.assertFalse(w.dispatch('capabilities')['production_routable'])
            self.assertEqual(w.dispatch('context')['source_cutoff_ms'],90)
            with self.assertRaises(ValueError):w.dispatch('report',{'name':'../secret'})
            with self.assertRaises(ValueError):w.dispatch('frozen_chart',{'symbol':'X','lane':'1h','bars':96})
            with self.assertRaises(ValueError):w.dispatch('network',{})
            with self.assertRaises(ValueError):w.dispatch('artifact',{'handle':H})

class RetentionTests(unittest.TestCase):
    def test_revision_merge_preserves_and_idempotent(self):
        from c04_retention import merge_revisions
        a=draft()['opportunities'][0]; b=copy.deepcopy(a);b['opportunity_id']='second';b['symbol']='OTHERUSDT'
        new=copy.deepcopy(a);new['revision']=2;new['thesis']='Revised interpretation'
        hist=merge_revisions([a,b],[new]);self.assertEqual(len(hist),3);self.assertEqual(hist[0],a);self.assertEqual(hist[1],b)
        self.assertEqual(merge_revisions(hist,[new]),hist)
        wrong=copy.deepcopy(new);wrong['revision']=3;wrong['symbol']='OTHERUSDT'
        with self.assertRaises(ValueError):merge_revisions(hist,[wrong])
    def test_successor_and_scoped_reassessment(self):
        from c04_retention import merge_revisions,reassessment_plan
        a=draft()['opportunities'][0];b=copy.deepcopy(a);b.update(opportunity_id='successor',predecessor_id=a['opportunity_id'],evolution_reason='New origin',supporting_handles=[H2],symbol='OTHERUSDT');b['conditions']={'wake':None,'readiness':None,'invalidation':None,'expiry':None}
        hist=merge_revisions([a],[b]);self.assertEqual(len(hist),2)
        out=reassessment_plan(hist,changed_handles=[H],changed_dependency_refs=[],observations=[],now_ms=95)
        self.assertEqual(out['affected_symbols'],['EXAMPLEUSDT']);self.assertFalse(out['dossiers'][1]['requires_researcher_review'])

    def test_path_dependent_invalidation_and_composite_temporal_consistency(self):
        from c04_retention import reassessment_plan
        c=draft()['opportunities'][0]['conditions']
        c['readiness']=price(op='gt',level=101)
        # Historical breach at t=200 followed by price recovery at t=300 must remain invalidated.
        hist_obs=[
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=100,price=100,eligible=True),
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=200+3_600_000-3_600_000,price=97,eligible=True),
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=3_600_200,price=102,eligible=True),
        ]
        # Contiguous 1h bars from since_ms=100
        bars=[
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=100,price=100,eligible=True),
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=3_600_100,price=97,eligible=True),
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=7_200_100,price=102,eligible=True),
        ]
        res=evaluate_lifecycle(c,bars,7_200_100,since_ms=100)
        self.assertTrue(res['invalidation']);self.assertFalse(res['structural_ready_supported'])
        # Confirmed prior invalidation cannot disappear even with later recovery bar only.
        res_prior=evaluate_lifecycle(c,[bars[2]],7_200_100,since_ms=100,prior_invalidated=True)
        self.assertTrue(res_prior['invalidation'])
        # Missing closed-bar coverage blocks claiming invalidation=False -> returns None (unknown).
        gapped=[bars[0],bars[2]]
        res_gap=evaluate_lifecycle(c,gapped,7_200_100,since_ms=100)
        self.assertIsNone(res_gap['invalidation']);self.assertFalse(res_gap['structural_ready_supported'])
        # Composite ALL invalidation requires both clauses to hold at the SAME timestamp t.
        comp=copy.deepcopy(c)
        comp['invalidation']={'kind':'all','conditions':[price(op='lt',level=98),{'kind':'event_confirmed','id':'ev1','description':'confirmed'}]}
        bars_clean=[
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=100,price=100,eligible=True),
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=3_600_100,price=97,eligible=True),
            dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1h',observed_ms=7_200_100,price=102,eligible=True),
        ]
        # At t=3_600_100 price<98 is True while ev1 is unknown -> None, not True; at t=7_200_100 ev1=True while price=102 -> False.
        res_comp=evaluate_lifecycle(comp,bars_clean,7_200_100,confirmed={'ev1':False},since_ms=100)
        self.assertFalse(res_comp['invalidation'])
        # Reassessment plan preserves historical invalidation from decision_ms.
        d=copy.deepcopy(draft()['opportunities'][0]);d['decision_ms']=100
        rp=reassessment_plan([d],changed_handles=[],changed_dependency_refs=[],observations=bars,now_ms=7_200_100)
        self.assertIn('defined_invalidation_observed',rp['dossiers'][0]['reassessment_reasons'])

    def test_daily_timeframe_compatibility_and_economic_units(self):
        from c04_economics import bps_to_pct,pct_to_bps
        self.assertAlmostEqual(bps_to_pct(12),0.12)
        self.assertAlmostEqual(pct_to_bps(0.12),12.0)
        c=carry_sensitivity('long',0.12,8,1)
        self.assertAlmostEqual(c['cost_pct'],0.12);self.assertAlmostEqual(c['cost_bps'],12.0)
        rf=reference_friction('long',{'status':'measured','notional_usd':1000,'buy_bps':5,'sell_bps':7},fee_rt_bps=10,carry_cost_pct=0.12,slippage_includes_spread=True)
        self.assertAlmostEqual(rf['total_sensitivity_bps'],34.0);self.assertAlmostEqual(rf['total_sensitivity_pct'],0.34)
        # 1d condition + 1d watermark + 1d closed_bar invalidation
        p1d=dict(kind='price',symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1d',op='lt',level=95,max_age_ms=86_400_000,reference_handle=H)
        validate_condition(p1d)
        self.assertTrue(evaluate(p1d,[dict(symbol='EXAMPLEUSDT',observation_type='closed_bar',lane='1d',observed_ms=86_400_000,price=94,eligible=True)],86_400_000))
        wm=watermark_relation(symbol='X',boundary_symbol='X',boundary_level=100,boundary_lane='1d',boundary_observed_ms=90,local_price=102,local_lane='4h',local_close_ms=95,decision_ms=100)
        self.assertEqual(wm['relation'],'above')
        # Ambiguous unit keys rejected in draft
        d=draft();d['opportunities'][0]['scenarios'][0]['friction']={'slippage':{'status':'unknown'},'fee_bps':10}
        with self.assertRaises(ValueError):validate_draft(d,context())

    def test_evidence_scope_consistency_and_real_specialist_reconciliation(self):
        from c04_workspace import C04Workspace
        from c04_context import sha256
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); case=root/'case'; case.mkdir(); runs=root/'runs'; run=runs/'research-fixture'; run.mkdir(parents=True)
            H_DEP='d'*32; H_EXTRA='e'*32; H_AUTH='f'*32
            reg={}
            def put(h,data,source='native_closed_kline_math'):
                p=run/f'{h}.json';p.write_text(json.dumps(data));reg[h]=ist.make_registry_entry(runs,'research-fixture',p.name,source,90,95)
            # H references H_DEP transitively; H_EXTRA is unreferenced in registry; H_AUTH is explicitly authorized.
            put(H_DEP,{'handle':H_DEP,'rows':[{'symbol':'EXAMPLEUSDT','lane':'1h','measurements':{'4h':{'above':{'nearest':{'price':103.0}}}}}]},'directional_references')
            put(H,{'handle':H,'provenance':{'handles':[H_DEP]},'rows':[{'symbol':'EXAMPLEUSDT','lane':'1h','measurements':{'low':98.0,'4h':{'above':{'nearest':{'price':103.0}}},'1d':{'above':{'nearest':{'price':110.0}}}}}]})
            put(H_EXTRA,{'handle':H_EXTRA,'rows':[{'symbol':'EXAMPLEUSDT','lane':'1h','val':1}]})
            put(H_AUTH,{'handle':H_AUTH,'provenance':{'tool':'basis_specialist','name':'orderbook_read','specialist_status':'evaluated','retrieved_ms':95},'coverage':{'requested':1,'evaluated':1},'rows':[{'symbol':'EXAMPLEUSDT','status':'evaluated','value':{'isError':False,'items':[{'symbol':'EXAMPLEUSDT','executionEstimate':{'buy':{'requestedNotionalQuote':50000,'fullyCoveredByObservedDepth':True,'adverseSlippageBpsFromMid':5.0},'sell':{'requestedNotionalQuote':50000,'fullyCoveredByObservedDepth':True,'adverseSlippageBpsFromMid':6.0}}}]}}]},'basis_orderbook_read')
            ho=case/'c03_handover.json'
            ho.write_text(json.dumps(dict(schema='openbot-c03-handover-v1.1',run_id='research-fixture',cutoff_ms=90,scope='complete',universe_denominators={'eligible_coin':0,'evaluated_native':0},dependency_clusters=[],priority=[],reserve=[],controls=[],wider_evidence_index={'fixture':H})))
            reader=EvidenceReader(reg,runs,100)
            # Incidentally inspect H_EXTRA into reader.cache; workspace & validate_draft must STILL reject H_EXTRA!
            self.assertTrue(reader.inspect(H_EXTRA)['eligible'])
            w=C04Workspace(case,run_id='research-fixture',cutoff_ms=90,handover_sha256=sha256(ho),decision_ms=100,reader=reader,authorized_handles=[H_AUTH])
            # Transitive dep H_DEP and authorized H_AUTH work in both workspace and validate_draft
            self.assertEqual(w.dispatch('artifact',{'handle':H_DEP})['handle'],H_DEP)
            self.assertTrue(w.dispatch('evidence_status',{'handle':H_AUTH})['eligible'])
            with self.assertRaises(ValueError):w.dispatch('artifact',{'handle':H_EXTRA})
            d=draft();d['source_handover_sha256']=sha256(ho);o=d['opportunities'][0];o['source_opportunity_ids']=[];o['new_hypothesis_basis']='Fresh test'
            o['supporting_handles']=[H,H_EXTRA]
            with self.assertRaises(ValueError):w.dispatch('validate_draft',{'draft':d})
            # Now use H, H_DEP, H_AUTH with real directional_references 4h/1d binding + orderbook reconciliation
            o['supporting_handles']=[H,H_DEP,H_AUTH]
            s=o['scenarios'][0]
            s['invalidation']['binding']={'handle_id':H,'field':'rows.0.measurements.low','symbol':'EXAMPLEUSDT','lane':'1h'}
            s['references'][0]['binding']={'handle_id':H_DEP,'field':'rows.0.measurements.4h.above.nearest.price','symbol':'EXAMPLEUSDT','lane':'4h'}
            s['references'][1]['binding']={'handle_id':H,'field':'rows.0.measurements.1d.above.nearest.price','symbol':'EXAMPLEUSDT','lane':'1d'}
            s['friction']={'slippage':{'status':'measured','notional_usd':50000,'buy_bps':5.0,'sell_bps':6.0,'evidence_handle':H_AUTH},'fee_rt_bps_assumed':10,'slippage_includes_spread':True}
            o['visual_records']=[{'symbol':'EXAMPLEUSDT','lane':'1h','chart_sha256':'1'*64,'observation':'Verified against closed bars','material_change':True,'adjudication':{'verdict':'confirmed','numerical_checks':['low=98.0'],'supporting_handles':[H]}}]
            rec=w.dispatch('validate_draft',{'draft':d})
            self.assertEqual(rec['opportunities'][0]['blocking_evidence_and_geometry'],[])

    def test_c04_tool_cli_bound_config_and_bundle(self):
        import subprocess
        from c04_context import sha256
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); case=root/'case'; case.mkdir(); out_dir=root/'out'; chart_dir=root/'charts'
            ho=case/'c03_handover.json'
            ho.write_text(json.dumps(dict(schema='openbot-c03-handover-v1.1',run_id='research-fixture',cutoff_ms=90,scope='complete',universe_denominators={'eligible_coin':0,'evaluated_native':0},dependency_clusters=[],priority=[],reserve=[],controls=[],wider_evidence_index={'fixture':H})))
            cfg=root/'c04_config.json'
            cfg.write_text(json.dumps(dict(case_root=str(case),run_id='research-fixture',cutoff_ms=90,handover_sha256=sha256(ho),decision_ms=100,chart_dir=str(chart_dir),output_dir=str(out_dir))))
            cli=str(Path(__file__).resolve().parents[1]/'runtime'/'c04_tool.py')
            res=subprocess.run([sys.executable,cli,'--config',str(cfg),'call','bps_to_pct','--args-json','{"bps":12}'],capture_output=True,text=True,check=True)
            self.assertAlmostEqual(float(res.stdout.strip()),0.12)
            d=draft();d['source_handover_sha256']=sha256(ho);d['opportunities']=[];d['zero_preparation_rationale']='None'
            res_b=subprocess.run([sys.executable,cli,'--config',str(cfg),'write-bundle','--bundle-name','b1','--args-stdin'],input=json.dumps(d),capture_output=True,text=True,check=True)
            parsed=json.loads(res_b.stdout)
            self.assertFalse(parsed['manifest']['production_routable'])
            self.assertTrue((out_dir/'c04_tool_trace.jsonl').is_file())

if __name__=='__main__':unittest.main()


def test_scenario_readiness_advertised_and_compile_incompatible_units_blocked():
    from c04_tool_schema import schema_for

    point = draft()
    opportunity = point['opportunities'][0]
    scenario = opportunity['scenarios'][0]
    node = {'kind': 'metric', 'unit': 'bps', 'op': 'lte', 'value': 20,
            'metric': {'id': 'book_cost', 'capability': 'l2.rt_slippage_bps', 'required': True,
                       'symbol': 'EXAMPLEUSDT', 'lane': None, 'max_age_ms': 15000,
                       'params': {'notional_usd': 350}}}
    scenario['conditions'] = dict(opportunity['conditions'], readiness={
        'kind': 'qualitative', 'id': 'depth_review', 'description': 'Qualified depth', 'evidence': node,
    })
    scenario['c05_obligation_bindings'] = [{'kind': 'readiness', 'condition_id': 'depth_review'}]
    assert 'c05_obligation_bindings' in schema_for('validate_draft')['properties']['draft']['description']
    contract = validate_draft(point, context())['opportunities'][0]['scenario_contracts'][0]
    assert not any('uncallable readiness' in message for message in contract['contract_blockers'])
    node['unit'] = 'price'
    contract = validate_draft(point, context())['opportunities'][0]['scenario_contracts'][0]
    assert any('expected a required observation in bps units' in message for message in contract['contract_blockers'])
