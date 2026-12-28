"""Focused regression probes; synthetic unless real archive replay is run separately."""
import copy
import json
import tempfile
import unittest
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'runtime'))
from test_c04_offline import draft,context,price,obs,H,H2
from c04_context import EvidenceReader,sha256
from c04_projection import project,exact,size
from c04_tool_schema import normalize,SCHEMAS,schema_for
from c04_tool import _safe_args,TOOL_SPECS
from c04_handover import validate_draft,compact_receipt
from c04_scenario_state import scenario_status,contract_blockers
from c04_conditions import evaluate_lifecycle
from c04_visual_receipts import store_chart_receipt,verify_record
from c04_consumer import preview
from c04_state_preview import preview_revision,preserve_across_upstream,KEY
import intelligence_state as ist


def qualitative(id='long-retest'):
    return {'kind':'qualitative','id':id,'description':'Evidence of constructive retest of the specific structure.'}

def scenario():
    o=draft()['opportunities'][0]; s=o['scenarios'][0]; s['conditions']=copy.deepcopy(o['conditions']);s['conditions']['readiness']={'kind':'all','conditions':[price(op='gt',level=101),qualitative()]};return s


class Projection(unittest.TestCase):
    def test_compact_large_original_indices_and_fields(self):
        data={'handle':H,'coverage':{'requested':517},'rows':[{'symbol':f'COIN{i}USDT','values':{'x':i},'inputs':{'blob':'a'*1000}} for i in range(517)]};meta={'eligible':True,'sha256':'f'*64}
        self.assertEqual(project(data,handle=H,meta=meta)['view'],'summary')
        out=project(data,handle=H,meta=meta,symbol='COIN213USDT',fields=['values.x','values.missing']);self.assertEqual(out['values'],[{'path':'rows.213.values.x','value':213}]);self.assertEqual(out['missing_paths'],['rows.213.values.missing']);self.assertEqual(exact(data,out['values'][0]['path']),213);self.assertLess(size(out),2000)
        self.assertEqual(project(data,handle=H,meta=meta,full=True),data)
    def test_nested_specialist_symbol(self):
        d={'rows':[{'symbol':'MULTI','value':{'items':[{'symbol':'AAAUSDT','price':1},{'symbol':'BBBUSDT','price':2}]}}]}
        out=project(d,handle=H,meta={},symbol='BBBUSDT',fields=['price']);self.assertEqual(out['values'][0],{'path':'rows.0.value.items.1.price','value':2})
    def test_no_silent_truncation_large_row_and_bad_selectors(self):
        d={'rows':[{'symbol':'AAAUSDT','x':'x'*20000}]};self.assertEqual(project(d,handle=H,meta={},symbol='AAAUSDT')['view'],'symbol_index')
        for opts in ({'full':True,'symbol':'AAAUSDT'},{'fields':['rows.-1.x']},{'fields':['rows..x']}):
            with self.subTest(opts=opts):
                if opts.get('fields')==['rows.-1.x']:
                    self.assertEqual(project(d,handle=H,meta={},**opts)['values'],[])
                else:
                    with self.assertRaises(ValueError):project(d,handle=H,meta={},**opts)
    def test_schema_names_alias_conflict_and_trace_privacy(self):
        self.assertEqual(set(SCHEMAS),{n for n,_ in TOOL_SPECS});self.assertEqual(normalize('artifact',{'handle':H}),{'handle_id':H});self.assertEqual(schema_for('artifact')['required'],['handle_id'])
        with self.assertRaises(ValueError):normalize('artifact',{'handle':H,'handle_id':H2})
        t=_safe_args('validate_draft',{'draft':{'secret':'do-not-log'}});self.assertNotIn('do-not-log',json.dumps(t));self.assertIn('argument_sha256',t)
        self.assertEqual(_safe_args('artifact',{'handle':H,'handle_id':H2})['handle_id'],H2)

class Chronology(unittest.TestCase):
    def test_nested_future_availability_and_unqualified_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);run=root/'r';run.mkdir();p=run/'a.json';p.write_text(json.dumps({'handle':H,'rows':[{'symbol':'EXAMPLEUSDT','available_ms':101,'value':1}]}));reg={H:ist.make_registry_entry(root,'r','a.json','native_closed_kline_math',90,95)};r=EvidenceReader(reg,root,100)
            self.assertFalse(r.inspect(H)['eligible']);self.assertIn('future',r.inspect(H)['limitation']);self.assertRaises(ValueError,r.artifact_unqualified,H)
    def test_degraded_and_context_clock(self):
        d=draft();r=validate_draft(d,context());self.assertTrue(any('chronology unverified' in b for b in r['opportunities'][0]['routing_contract_blockers']))
        c=context();c['decision_ms']=101;self.assertRaises(ValueError,validate_draft,d,c)
    def test_late_available_closed_breach_and_no_future_lookahead(self):
        c=draft()['opportunities'][0]['conditions'];bars=[obs('closed_bar',100,100),obs('closed_bar',97,3600100),obs('closed_bar',103,7200100)];bars[1]['available_ms']=3600200
        self.assertTrue(evaluate_lifecycle(c,bars,7200100,since_ms=100)['invalidation'])
        bars[1]['available_ms']=7200200
        self.assertIsNone(evaluate_lifecycle(c,bars,7200100,since_ms=100)['invalidation'])
    def test_future_confirmation_not_back_projected(self):
        c=draft()['opportunities'][0]['conditions'];c['invalidation']={'kind':'all','conditions':[price(),qualitative('bad')]}; bars=[obs('closed_bar',100,100),obs('closed_bar',97,3600100),obs('closed_bar',103,7200100)]
        record={'value':True,'eligible':True,'observed_ms':7200100,'available_ms':7200100}
        self.assertIsNot(evaluate_lifecycle(c,bars,7200100,{'bad':[record]},since_ms=100,strict_temporal=True)['invalidation'],True)

class Scenario(unittest.TestCase):
    def test_price_touch_cannot_promote(self):
        s=scenario();o=obs('closed_bar',103,100);r=scenario_status(s,[o],100,since_ms=100,historical_coverage_complete=True);self.assertFalse(r['structural_ready_supported'])
        r=scenario_status(s,[o],100,confirmed={'long-retest':True},since_ms=100,historical_coverage_complete=True);self.assertFalse(r['structural_ready_supported'])
        r=scenario_status(s,[o],100,confirmed={'long-retest':[dict(value=True,eligible=True,observed_ms=100,available_ms=100)]},since_ms=100,historical_coverage_complete=True);self.assertTrue(r['structural_ready_supported'])
    def test_deterministic_alternative_and_two_sided(self):
        s=scenario();s['conditions']['readiness']['kind']='any';self.assertFalse(contract_blockers(s))
        d=draft();o=d['opportunities'][0];o['direction']='two_sided';s=scenario();s2=copy.deepcopy(s);s2.update(direction='short',scenario_id='s2');s2['invalidation']['level']=104;s2['references'][0]['level']=97;s2['references'][1]['level']=95;o['scenarios']=[s,s2]
        r=validate_draft(d,context());self.assertTrue(any('reuse qualitative' in b for b in r['opportunities'][0]['routing_contract_blockers']))
    def test_legacy_blockers_and_compact_receipt(self):
        d=draft();r=validate_draft(d,context());self.assertTrue(any('scenario-specific' in b for b in r['opportunities'][0]['routing_contract_blockers']));self.assertNotIn('computed_scenarios',compact_receipt(r)['opportunities'][0]);self.assertIn('computed_scenarios',r['opportunities'][0]);self.assertFalse(preview(d,r)['production_routable'])
        old=copy.deepcopy(r);old['opportunities'][0].pop('routing_contract_blockers');self.assertRaises(ValueError,preview,d,old)
    def test_missing_fee_distinct_from_preparation(self):
        r=validate_draft(draft(),context());self.assertTrue(r['opportunities'][0]['execution_economics_unknown']);self.assertEqual(r['requested_preparation_count'],1)

class Visual(unittest.TestCase):
    def test_hash_window_numeric_reconciliation(self):
        class Snapshot:
            run_id='r';digest='d'*64;cutoff=100
            def bars(self,symbol,lane,limit):return [{'ct':100,'c':12.0}]
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'chart.png';p.write_bytes(b'synthetic byte identity only');sha=sha256(p);store_chart_receipt(td,dict(path=str(p),sha256=sha,symbol='EXAMPLEUSDT',timeframe='1h',bar_count=1,cutoff_ms=100,snapshot_sha256='d'*64,source_run_id='r',source_last_close_ms=100));vr=dict(chart_sha256=sha,symbol='EXAMPLEUSDT',lane='1h',material_change=True,adjudication={'exact_checks':[dict(kind='frozen_bar',close_ms=100,field='c',expected=12.0)]});self.assertEqual(verify_record(vr,{H},chart_dir=td,snapshot=Snapshot(),reader=None),[])
            vr['adjudication']['exact_checks'][0]['expected']=13;self.assertTrue(verify_record(vr,{H},chart_dir=td,snapshot=Snapshot(),reader=None));p.write_bytes(b'changed');self.assertTrue(verify_record(vr,{H},chart_dir=td,snapshot=Snapshot(),reader=None))

class StatePreview(unittest.TestCase):
    def test_preview_preserves_market_clocks_and_upstream_scopes(self):
        state={'revision':1,'timestamps':{'last_complete_cutoff_ms':90},'evidence_registry':{H:{'status':'valid'}}};o=draft()['opportunities'][0];new=preview_revision(state,[o],expected_revision=1);self.assertEqual(new['timestamps'],state['timestamps']);self.assertEqual(new['revision'],1);self.assertNotIn(KEY,state)
        for scope in ('complete','partial','targeted'):
            c={'revision':2,'scope_executed':scope,'timestamps':{'last_complete_cutoff_ms':90},'evidence_registry':{}}
            out=preserve_across_upstream(new,c);self.assertEqual(out[KEY]['history'],[o]);self.assertIn('evidence_changed_or_missing:'+H,out[KEY]['requires_review'][o['opportunity_id']]);self.assertEqual(out['timestamps'],c['timestamps']);self.assertNotIn(KEY,c)
        self.assertRaises(ValueError,preview_revision,state,[o],expected_revision=0)

if __name__=='__main__':unittest.main()
