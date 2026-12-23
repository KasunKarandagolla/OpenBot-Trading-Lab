"""RC2 acceptance corrections. Synthetic archive fixtures, no network/model calls."""
import copy
import tempfile
import unittest
from pathlib import Path

from test_c04_session02_host import _make_authoritative_env, _write_json, H, H2, price, obs
import comp01_core as core
import intelligence_state as ist
from c04_context import sha256
from c04_frozen import FrozenSnapshot
from c04_consumer import consume_authoritative
from c04_scenario_state import contract_blockers
from c04_state import C04_STATE_KEY
from c04_refresh import reassess_opportunity_scenarios
from c04_handover import validate_draft

START=36_000_000
STEP=3_600_000

def write_observation(env,name,bars,now):
    dest=env['run_dir']/'research'/'later_observations'/name
    dest.mkdir(parents=True,exist_ok=False)
    csv=dest/'klines_EXAMPLEUSDT_1h.csv'
    rows=[{'t':t,'ct':t+STEP-1,'o':p,'h':p+0.5,'l':p-0.5,'c':p,'v':1000.0,'qv':p*1000,'tb':500.0,'tq':p*500,'tc':50} for t,p in bars]
    core.save_klines_csv(str(csv),rows)
    manifest=dest/'observation.json'
    _write_json(manifest,{'run_id':env['run_id'],'original_cutoff_ms':env['cutoff_ms'],'observation_cutoff_ms':now,
        'finished_ms':now,'post_publication':True,'snapshot_rows':[],'closed_histories':[{'symbol':'EXAMPLEUSDT','lane':'1h','bars':len(rows),
        'last_close_ms':rows[-1]['ct'],'close':rows[-1]['c'],'file':csv.name,'sha256':sha256(csv)}]})
    return {f'{name}/observation.json':sha256(manifest)}


def confirmation_request(sid,qid,now,handles=None):
    return dict(scenario_id=sid,qualitative_id=qid,value=True,observed_ms=now,available_ms=now,
                source_handles=handles or [H],rationale='Synthetic researcher confirmation for contract test.',valid_until_ms=now)


def publish(env,d=None,rev=1):
    d=env['draft'] if d is None else d
    with FrozenSnapshot(env['run_dir'],expected_run_id=env['run_id'],expected_cutoff_ms=env['cutoff_ms']) as snap:
        return ist.publish_c04_intelligence(env['state_path'],d,env['context'],runs_root=env['runs_root'],expected_revision=rev,
                                            chart_dir=env['chart_dir'],snapshot=snap,at_ms=START+100)


def reassess(env,rev,now,files,requests=(),d=None,opp_rev=1):
    d=env['draft'] if d is None else d
    return ist.publish_c04_reassessment(env['state_path'],d['opportunities'][0]['opportunity_id'],runs_root=env['runs_root'],
           expected_revision=rev,expected_opportunity_revision=opp_rev,now_ms=now,observation_receipts=files,
           confirmation_requests=requests,at_ms=now)


def consume(env,d,receipt,rev,now,**kwargs):
    return consume_authoritative(env['state_path'],d,receipt,runs_root=env['runs_root'],expected_state_revision=rev,
                                 now_ms=now,max_decision_age_ms=86_400_000,**kwargs)['plans'][0]


class LifecycleCorrections(unittest.TestCase):
    def test_gap_cannot_advance_verified_checkpoint_then_recover(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START)
            pub,rec=publish(env);oid=env['draft']['opportunities'][0]['opportunity_id']
            now=START+2*STEP-1
            files=write_observation(env,'gap',[(START+STEP,103.0)],now)
            a,r=reassess(env,2,now,files,[confirmation_request('s1','long-retest',now)])
            cp=a[C04_STATE_KEY]['checkpoints'][oid]['s1']
            self.assertEqual(cp['last_checked_ms'],now);self.assertEqual(cp['last_verified_ms'],START)
            self.assertIsNone(r['scenario_statuses'][0]['invalidation'])
            later=START+3*STEP-1
            b,r=reassess(env,3,later,write_observation(env,'later',[(START+2*STEP,104)],later),[confirmation_request('s1','long-retest',later)])
            self.assertIsNone(r['scenario_statuses'][0]['invalidation'])
            self.assertEqual(b[C04_STATE_KEY]['checkpoints'][oid]['s1']['last_verified_ms'],START)
            self.assertEqual(consume(env,env['draft'],rec,4,later)['status'],'blocked')
            c,r=reassess(env,4,later,write_observation(env,'repair',[(START,97)],later))
            self.assertTrue(r['scenario_statuses'][0]['invalidation'])
            self.assertTrue(c[C04_STATE_KEY]['checkpoints'][oid]['s1']['prior_invalidated'])
            # New process/read from disk: recovery does not clear persisted invalidation.
            latest=START+4*STEP-1
            d,r=reassess(env,5,latest,write_observation(env,'recover',[(START+3*STEP,105)],latest),[confirmation_request('s1','long-retest',latest)])
            self.assertTrue(ist.load_intelligence_state(env['state_path'])[C04_STATE_KEY]['checkpoints'][oid]['s1']['prior_invalidated'])
            self.assertEqual(consume(env,env['draft'],rec,6,latest)['status'],'blocked')
            self.assertEqual(d['timestamps']['last_complete_cutoff_ms'],START)

    def test_gap_backfill_without_breach_allows_readiness(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START);_,rec=publish(env)
            now=START+2*STEP-1
            reassess(env,2,now,write_observation(env,'gap',[(START+STEP,103)],now))
            st,r=reassess(env,3,now,write_observation(env,'repair',[(START,100)],now),[confirmation_request('s1','long-retest',now)])
            self.assertFalse(r['scenario_statuses'][0]['invalidation']);self.assertTrue(r['scenario_statuses'][0]['structural_ready_supported'])
            self.assertEqual(consume(env,env['draft'],rec,4,now)['status'],'qualified_for_c05_evaluation')

    def test_raw_confirmation_and_raw_price_rejected_and_clock_required(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START);_,rec=publish(env)
            with self.assertRaises(ValueError):consume(env,env['draft'],rec,2,START,observations=[obs('closed_bar',103,START)])
            with self.assertRaises(ValueError):consume(env,env['draft'],rec,2,START,confirmations={'long-retest':[{'eligible':True,'value':True,'observed_ms':START,'available_ms':START}]})
            with self.assertRaises(ValueError):consume_authoritative(env['state_path'],env['draft'],rec,runs_root=env['runs_root'],expected_state_revision=2)
            self.assertEqual(consume(env,env['draft'],rec,2,START)['status'],'conditional_preparation_only')
            self.assertEqual(consume(env,env['draft'],rec,2,START+1)['status'],'blocked')

    def test_old_opportunity_consumable_after_independent_publication(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START);_,a=publish(env)
            b=copy.deepcopy(env['draft']);b['base_state_revision']=2;b['c04_run_id']='c04-second';b['opportunities'][0]['opportunity_id']='second:1h:thesis'
            _,br=publish(env,b,2)
            self.assertEqual(consume(env,env['draft'],a,3,START)['status'],'conditional_preparation_only')
            self.assertEqual(consume(env,b,br,3,START)['status'],'conditional_preparation_only')
            tampered=copy.deepcopy(a);tampered['opportunities'][0]['execution_economics_unknown']=False
            self.assertEqual(consume(env,env['draft'],tampered,3,START)['status'],'blocked')
            # Revision of A invalidates only A's old publication, not B's.
            a2=copy.deepcopy(env['draft']);a2['base_state_revision']=3;a2['opportunities'][0]['revision']=2;a2['c04_run_id']='c04-a2'
            _,ar2=publish(env,a2,3)
            self.assertEqual(consume(env,env['draft'],a,4,START)['status'],'blocked')
            self.assertEqual(consume(env,a2,ar2,4,START)['status'],'conditional_preparation_only')
            self.assertEqual(consume(env,b,br,4,START)['status'],'conditional_preparation_only')

    def test_fixed_invalidation_symbol_and_boolean_strength(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START)
            d=copy.deepcopy(env['draft']);s=d['opportunities'][0]['scenarios'][0];inv=s['conditions']['invalidation']
            inv['symbol']='UNRELATEDUSDT'
            self.assertTrue(contract_blockers(s,symbol='EXAMPLEUSDT'))
            self.assertRaises(ist.StateValidationError,publish,env,d)
            inv['symbol']='EXAMPLEUSDT';s['conditions']['invalidation']={'kind':'all','conditions':[inv,{'kind':'qualitative','id':'unrelated','description':'Extra gate'}]}
            self.assertTrue(contract_blockers(s,symbol='EXAMPLEUSDT'))
            s['conditions']['invalidation']['kind']='any';self.assertFalse(contract_blockers(s,symbol='EXAMPLEUSDT'))

    def test_consumer_scenario_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START)
            d=copy.deepcopy(env['draft']);o=d['opportunities'][0];o['direction']='two_sided';long=o['scenarios'][0];short=copy.deepcopy(long)
            short.update(scenario_id='short',direction='short')
            short['entry_region'].update(low=100,high=102)
            short['invalidation'].update(level=103.0,binding={'handle_id':H,'field':'rows.0.values.obstacle','symbol':'EXAMPLEUSDT','lane':'1h'})
            short['references']=[dict(id='near',level=98.0,role='obstacle',basis='Short obstacle',binding={'handle_id':H,'field':'rows.0.values.invalidation','symbol':'EXAMPLEUSDT','lane':'1h'})]
            p=price(op='lt',level=101);p['max_age_ms']=2*STEP
            q=price(op='gt',level=103);q['max_age_ms']=2*STEP
            short['conditions']['readiness']={'kind':'all','conditions':[p,{'kind':'qualitative','id':'short-reject','description':'Rejection'}]}
            short['conditions']['invalidation']=q;o['scenarios'].append(short)
            _,rec=publish(env,d)
            now=START+STEP-1
            _,r=reassess(env,2,now,write_observation(env,'short',[(START,97)],now),[confirmation_request('short','short-reject',now)],d=d)
            plan=consume(env,d,rec,3,now)
            self.assertEqual(plan['status'],'qualified_for_c05_evaluation')
            self.assertEqual([s['scenario_id'] for s in plan['scenarios']],['short'])
            self.assertTrue(plan['scenario_evaluations'][0]['invalidation'])
            self.assertFalse(plan['participation_authorized'])

    def test_bad_receipt_tamper_and_conflicting_revision_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START);_,rec=publish(env)
            now=START+STEP-1;files=write_observation(env,'ready',[(START,103)],now)
            old=env['state_path'].read_bytes()
            with self.assertRaises(ValueError):reassess(env,2,now,{next(iter(files)):'0'*64})
            with self.assertRaises(ist.RevisionConflictError):reassess(env,1,now,files)
            with self.assertRaises(ValueError):reassess(env,2,now,files,[confirmation_request('bogus','long-retest',now)])
            self.assertEqual(env['state_path'].read_bytes(),old)
            reassess(env,2,now,files,[confirmation_request('s1','long-retest',now)])
            p=env['run_dir']/'research/later_observations/ready/klines_EXAMPLEUSDT_1h.csv';p.write_text('tampered')
            self.assertEqual(consume(env,env['draft'],rec,3,now)['status'],'blocked')

    def test_retry_cannot_reset_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START);_,rec=publish(env);oid=env['draft']['opportunities'][0]['opportunity_id']
            now=START+STEP-1;st,_=reassess(env,2,now,write_observation(env,'breach',[(START,97)],now))
            retry=copy.deepcopy(env['draft']);retry['base_state_revision']=3
            after,_=publish(env,retry,3)
            self.assertEqual(st[C04_STATE_KEY]['checkpoints'][oid],after[C04_STATE_KEY]['checkpoints'][oid])
            self.assertEqual(st[C04_STATE_KEY]['opportunity_publications'][oid],after[C04_STATE_KEY]['opportunity_publications'][oid])
            self.assertEqual(consume(env,env['draft'],rec,4,now)['status'],'blocked')

    def test_upstream_cannot_introduce_fake_c04_state(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START)
            state=ist.load_intelligence_state(env['state_path']);state['revision']=2
            from c04_state import empty_c04_section
            state[C04_STATE_KEY]=empty_c04_section()
            with self.assertRaises(ist.StateValidationError):ist.publish_intelligence_state(env['state_path'],state,expected_revision=1,runs_root=env['runs_root'])

    def test_grid_boundary_and_intra_bar_reuse(self):
        from c04_conditions import _closed_bar_coverage_ok
        p=price();start=START;ct=START+STEP-1
        rows=[obs('closed_bar',100,ct)]
        self.assertTrue(_closed_bar_coverage_ok(p,rows,start,ct))
        self.assertTrue(_closed_bar_coverage_ok(p,rows,ct+1,ct+10_000))
        self.assertFalse(_closed_bar_coverage_ok(p,rows,ct+1,ct+STEP))

    def test_valid_reassessment_survives_upstream_revision_and_consumer_rechecks_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START);_,rec=publish(env)
            now=START+STEP-1;files=write_observation(env,'ready',[(START,103)],now)
            state,_=reassess(env,2,now,files,[confirmation_request('s1','long-retest',now)])
            # Full upstream publication that doesn't alter dependencies preserves the committed proof.
            cand=copy.deepcopy(state);cand['revision']=4
            ist.publish_intelligence_state(env['state_path'],cand,expected_revision=3,runs_root=env['runs_root'],require_disk_verification=True)
            self.assertEqual(consume(env,env['draft'],rec,4,now)['status'],'qualified_for_c05_evaluation')
            # An unverified raw confirmation cannot replace stored scenario evidence.
            tampered=copy.deepcopy(ist.load_intelligence_state(env['state_path']));tampered['revision']=5
            oid=env['draft']['opportunities'][0]['opportunity_id'];tampered[C04_STATE_KEY]['confirmations'][oid]['s1']['long-retest'][0]['scenario_id']='wrong'
            with self.assertRaises(ist.StateValidationError):ist.publish_intelligence_state(env['state_path'],tampered,expected_revision=4,runs_root=env['runs_root'])

    def test_future_manifest_and_unscoped_confirmation_rejected(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            env=_make_authoritative_env(Path(td),cutoff_ms=START,decision_ms=START);_,rec=publish(env)
            now=START+STEP-1;files=write_observation(env,'ready',[(START,103)],now)
            rel=next(iter(files));p=env['run_dir']/'research/later_observations'/rel
            original=p.read_bytes();manifest=json.loads(original);manifest['finished_ms']=now+1
            _write_json(p,manifest)
            with self.assertRaises(ValueError):reassess(env,2,now,{rel:sha256(p)})
            p.write_bytes(original)
            with self.assertRaises(ValueError):reassess(env,2,now,files,[confirmation_request('s1','long-retest',now,handles=['c'*32])])
            self.assertEqual(ist.load_intelligence_state(env['state_path'])['revision'],2)

if __name__=='__main__':unittest.main()
