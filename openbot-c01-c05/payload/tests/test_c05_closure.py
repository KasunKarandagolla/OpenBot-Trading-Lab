import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from test_c05_wp1 import plan, pkt, bar, quote, metric, cmp, fet_obs, verdicts, T, CT, STEP, LANES, due, View, Store, validate_plan, observation, ContractError, leaves, model_proposal, stamp_proposal
import c05_basis as basis
import c05_store

# Independent targeted probes, separate from inherited fixtures.
class ClosureTests(unittest.TestCase):
    def setUp(self):
        self.td=tempfile.TemporaryDirectory();self.path=Path(self.td.name)/"c05_replay.sqlite";self.st=Store(self.path)
    def tearDown(self):self.st.close();self.td.cleanup()
    def install(self,p=None,x=None):
        if p is None:p,x,_=plan("FETUSDT")
        r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"],r["errors"])
        self.st.import_plan(p,x,r,T);return p,x,r
    def state(self):return self.st.status()["plans"][0]["state"]
    def judge(self,p,now=T+1):
        req=self.state()["judgment_request"]
        self.assertIsNotNone(req);self.st.complete_mock_judgment(p["plan_id"],req,verdicts(req),now)
    def test_exact_scenario_authority(self):
        p,x,r=self.install();self.st.batch(fet_obs(),T)
        req=self.state()["judgment_request"]
        ids={n["id"] for root in x["scenario"]["conditions"].values() for n in leaves(root) if n["kind"] in ("qualitative","event_confirmed")}
        self.assertTrue(set(req["missing_ids"])<=ids)
        self.assertEqual(set(req["missing_ids"]),{"fet_scenario_failed_retest","fet_scenario_origin_replaced"})
    def test_flicker_inflight_and_reissue(self):
        p,x,r=self.install();self.st.batch(fet_obs(),T);req=self.state()["judgment_request"]
        self.st.batch([quote("FETUSDT",T+1,"0.0852","0.0853")],T+1)
        self.assertEqual(self.state()["judgment_request"],req)
        self.st.complete_mock_judgment(p["plan_id"],req,verdicts(req),T+2)
        self.assertFalse(self.st.batch([],T+2)["events"])
        e=self.st.batch([quote("FETUSDT",T+3,"0.0846","0.0847")],T+3)["events"][0]
        self.st.batch([quote("FETUSDT",T+4,"0.0852","0.0853")],T+4)
        self.assertIsNone(self.state()["active_diagnostic_event_id"])
        self.assertNotEqual(self.state()["phase"],"handoff_pending")
        e2=self.st.batch([quote("FETUSDT",T+5,"0.0846","0.0847")],T+5)["events"][0]
        self.assertNotEqual(e["event_id"],e2["event_id"]);self.assertEqual(e["episode_id"],e2["episode_id"])
        self.assertEqual(self.state()["judgment_attempts"],1)
        self.st.deliver_mock(e2["event_id"],T+6);self.st.ack_mock(e2["event_id"],"offline_mock",{"event_id":e2["event_id"],"accepted_diagnostic":True},T+7)
        self.st.batch([quote("FETUSDT",T+8,"0.0852","0.0853")],T+8)
        self.assertFalse(self.st.batch([quote("FETUSDT",T+9,"0.0846","0.0847")],T+9)["events"])
    def test_structural_invalidation_obsoletes_judgment(self):
        p,x,r=self.install();self.st.batch(fet_obs(),T);req=self.state()["judgment_request"]
        self.st.batch([bar("FETUSDT","15m",CT+STEP,"0.088")],CT+STEP+1)
        with self.assertRaises(ValueError):self.st.complete_mock_judgment(p["plan_id"],req,verdicts(req),CT+STEP+1)
        self.assertEqual(self.state()["terminal_reason"],"invalidated")
    def test_final_basis_threshold(self):
        p,x,r=plan("FETUSDT")
        m=metric("impact","basis.book_impact_bps","FETUSDT",params={"side":"sell","notional_quote":"100"},age=5000)
        p["metrics"].append(m);p["profile"]["fetches"]=[dict(metric_id="impact",profile="final",poll_ms=None,min_interval_ms=100,max_calls=4)]
        p["rules"]["final_gate"]=cmp("impact","lte","15")
        self.install(p,x);self.assertFalse(self.st.reserve_mock_fetch(p["plan_id"],"impact",T)["reserved"])
        self.st.batch(fet_obs(),T);self.assertEqual(self.state()["phase"],"evaluating")
        self.assertTrue(self.st.reserve_mock_fetch(p["plan_id"],"impact",T)["reserved"])
        self.st.batch([basis.mock_fact(m,T+1,status="partial")],T+1)
        self.assertIn("provider_blocked",self.state()["health"])
        self.st.batch([basis.mock_fact(m,T+2,"16")],T+2);self.assertIs(self.state()["last_results"]["final_gate"],False)
        self.assertIsNone(self.state()["judgment_request"])
        self.st.batch([basis.mock_fact(m,T+3,"14")],T+3);self.assertIsNotNone(self.state()["judgment_request"])
        self.judge(p,T+4)
        self.st.batch([basis.mock_fact(m,T+5,"18")],T+5);self.assertFalse(self.st.batch([],T+6)["events"])
        self.st.batch([basis.mock_fact(m,T+7,"13")],T+7)
        self.assertEqual(self.state()["phase"],"handoff_pending");self.assertEqual(self.state()["judgment_attempts"],1)
    def test_specialist_provenance_and_scope(self):
        q=metric("vp","basis.profile_poc","FETUSDT",params={"window":{"mode":"completed_bar","start_ms":None,"end_ms":None,"lane":"15m","minutes":60},"bucket_size":"0.0001","basis":"quote","value_area_fraction":"0.7"},age=STEP)
        o=basis.mock_fact(q,T,"0.0846")
        v=View([o],T).metric(q,T);self.assertEqual(v["provenance"],"basis_synthetic_fixture")
        other=copy.deepcopy(q);other["params"]["bucket_size"]="0.0002";self.assertIsNone(View([o],T).metric(other,T))
        late=basis.mock_fact(q,T,"0.0846",available_ms=T+30);self.assertIsNone(View([late],T).metric(q,T))
        bad=copy.deepcopy(o["values"]);bad["levels_shown"]=1
        with self.assertRaises(ContractError):observation("FETUSDT","specialist.fact",None,o["event_ms"],bad)
    def test_profile_stage_deferral(self):
        p,x,r=plan("FETUSDT")
        p["instrument"]["monitoring_lanes"].append("5m")
        p["metrics"].extend([metric("accel","bar.close","FETUSDT","15m",required=False),metric("fast","bar.close","FETUSDT","5m",required=True)])
        p["profile"].update(normal_when=cmp("accel","gt","0.09"),hot_enter=cmp("accel","gt","0.084"),hot_exit=cmp("accel","lt","0.083"),lead_ms=None,fetches=[dict(metric_id="fast",profile="hot",poll_ms=None,min_interval_ms=None,max_calls=None)])
        p["rules"]["entry"]=cmp("fast","gt","0.08")
        p,x,r=self.install(p,x);rr=next(q for q in r["effective_data_requirements"] if q["metric_id"]=="fast")
        self.assertEqual(rr["profile"],"hot")
        self.assertFalse(any(q["lane"]=="5m" for q in self.st.requirements()))
        self.st.batch(fet_obs(),T);self.assertEqual(self.state()["profile"],"hot")
        self.assertTrue(any(q["lane"]=="5m" for q in self.st.requirements()))
        self.assertIsNone(self.state()["judgment_request"])
        self.st.batch([bar("FETUSDT","5m",due(T,LANES["5m"]),"0.0846")],T)
        self.assertIsNotNone(self.state()["judgment_request"])
    def test_quote_storage_and_static_cache(self):
        p,x,r=self.install();self.st.max_observations=8
        self.st.batch(fet_obs(),T)
        with patch.object(c05_store,"validate_plan",side_effect=AssertionError("revalidated unchanged plan")):
            for i in range(1,301):self.st.batch([quote("FETUSDT",T+i,"0.0852","0.0853")],T+i)
        self.assertLessEqual(self.st.status()["observations"],3)
        self.assertEqual(self.state()["judgment_attempts"],1)
        self.st.close();self.st=Store(self.path)
        self.assertIsNotNone(self.state()["judgment_request"])
    def test_host_compilation(self):
        p,x,r=plan("FETUSDT");proposal=model_proposal(p,x)
        proposal["trade"]["entry_policy"]["region_low"]+="0"
        stamped=stamp_proposal(proposal,x)
        self.assertEqual(stamped,p)
        proposal["plan_id"]="fabricated"
        with self.assertRaises(ContractError):stamp_proposal(proposal,x)
    def test_final_quote_cycle_caught(self):
        p,x,r=plan("FETUSDT");p["profile"]["fetches"]=[dict(metric_id="entry_side",profile="final",poll_ms=None,min_interval_ms=None,max_calls=None)]
        self.assertFalse(validate_plan(p,x,T)["valid_shape"])
    def test_wrong_basis_failure_does_not_poison_optional(self):
        p,x,r=plan("FETUSDT");m=metric("flow","basis.oi_quantity","FETUSDT",required=False)
        p["metrics"].append(m);p["profile"]["fetches"]=[dict(metric_id="flow",profile="normal",poll_ms=None,min_interval_ms=100,max_calls=1)]
        self.install(p,x);self.st.batch(fet_obs()+[basis.mock_fact(m,T,status="unavailable")],T)
        self.assertIsNotNone(self.state()["judgment_request"])
    def test_specialist_retry_recovery_and_conflict(self):
        q=metric("vp","basis.profile_poc","FETUSDT",params={"window":{"mode":"completed_bar","start_ms":None,"end_ms":None,"lane":"15m","minutes":60},"bucket_size":"0.0001","basis":"quote","value_area_fraction":"0.7"},age=STEP)
        partial=basis.mock_fact(q,T,status="partial")
        ok=basis.mock_fact(q,T+1,"0.0846")
        bad=basis.mock_fact(q,T+2,"0.0847")
        self.assertEqual(View([partial,ok],T+1).metric(q,T+1)["value"],"0.0846")
        self.assertIsNone(View([partial,ok,bad],T+2).metric(q,T+2))
    def test_economics_ceiling_not_bypassed(self):
        p,x,r=plan("FETUSDT");m=metric("impact","basis.book_impact_bps","FETUSDT",params={"side":"sell","notional_quote":"100"},age=5000)
        p["metrics"].append(m);p["profile"]["fetches"]=[dict(metric_id="impact",profile="final",poll_ms=None,min_interval_ms=100,max_calls=2)]
        p["trade"]["economics"].update(reference_notional_quote="100",max_impact_bps="15")
        self.install(p,x);self.st.batch(fet_obs()+[basis.mock_fact(m,T,"16")],T)
        self.assertEqual(self.state()["last_results"]["final_gate"],False)
        self.st.batch([basis.mock_fact(m,T+1,"14")],T+1)
        self.assertIsNotNone(self.state()["judgment_request"])
    def test_basis_mock_daily_cap(self):
        p,x,r=plan("FETUSDT");m=metric("oi","basis.oi_quantity","FETUSDT",required=False)
        p["metrics"].append(m);p["profile"]["fetches"]=[dict(metric_id="oi",profile="normal",poll_ms=None,min_interval_ms=1,max_calls=5)]
        self.install(p,x);self.st.batch(fet_obs(),T)
        with patch.object(basis,"MOCK_DAILY_LIMIT",1):
            self.assertTrue(self.st.reserve_mock_fetch(p["plan_id"],"oi",T)["reserved"])
            self.assertEqual(self.st.reserve_mock_fetch(p["plan_id"],"oi",T+1)["reason"],"basis_mock_daily_budget")
    def test_armed_window_recovers_after_final_block_and_region_exit(self):
        # Real swing geometry, no manufactured source predicate. 04:00 UTC
        # post-cutoff 1h and 4h closes satisfy objective structure.
        p,x,r=plan("ENAUSDT")
        m=metric("impact","basis.book_impact_bps","ENAUSDT",params={"side":"buy","notional_quote":"100"},age=5000)
        p["metrics"].append(m);p["profile"]["fetches"]=[dict(metric_id="impact",profile="final",poll_ms=None,min_interval_ms=100,max_calls=4)]
        p["rules"]["final_gate"]=cmp("impact","lte","15")
        self.install(p,x)
        t=due(T,LANES["4h"])+LANES["4h"]+1;age=p["timing"]["max_gate_age_ms"]
        def q(t,ask="0.1295"):return quote("ENAUSDT",t,"0.129",ask)
        self.st.batch([bar("ENAUSDT","4h",t-1,"0.1295"),bar("ENAUSDT","1h",t-1,"0.1295"),q(t),basis.mock_fact(m,t,"16")],t)
        self.assertIs(self.state()["last_results"]["structural_gate"],True)
        self.assertIsNone(self.state()["gate_started_ms"])
        self.st.batch([q(t+age+1),basis.mock_fact(m,t+age+1,"16")],t+age+1)
        self.assertIsNone(self.state()["gate_started_ms"])
        # Final recovery after >5m within the SAME closed 1h bar must arm.
        u=t+age+2
        self.st.batch([q(u),basis.mock_fact(m,u,"14")],u)
        req=self.state()["judgment_request"];self.assertIsNotNone(req)
        self.assertEqual(self.state()["gate_started_ms"],u)
        self.assertEqual(req["deadline_ms"],u+age)
        self.judge(p,u+1);self.st.batch([],u+1)
        self.assertEqual(self.state()["phase"],"handoff_pending")
        # Out-of-region after completed judgment, then return past its TTL:
        # no obsolete intent, no same-bar second call, and not a sticky timer.
        self.st.batch([q(u+2,"0.131")],u+2)
        self.assertIsNone(self.state()["gate_started_ms"])
        v=u+age+3
        self.st.batch([q(v),basis.mock_fact(m,v,"14")],v)
        self.assertEqual(self.state()["gate_started_ms"],v)
        self.assertIsNone(self.state()["judgment_request"])
        self.assertEqual(self.state()["judgment_attempts"],1)
        self.assertIsNone(self.state()["active_diagnostic_event_id"])
        self.assertNotIn("gate_expired",self.state()["health"])

    def test_negative_judgment_retry_requires_new_relevant_close_and_caps_attempts(self):
        p,x,r=plan("ENAUSDT")
        # A monitored but unrelated faster bar cannot advance the judgment epoch.
        p["instrument"]["monitoring_lanes"].append("5m")
        p["metrics"].append(metric("unrelated_fast","bar.close","ENAUSDT","5m",required=False))
        self.install(p,x)
        t=due(T,LANES["4h"])+LANES["4h"]+1;age=p["timing"]["max_gate_age_ms"]
        def q(t):return quote("ENAUSDT",t,"0.129","0.1295")
        self.st.batch([bar("ENAUSDT","4h",t-1,"0.1295"),bar("ENAUSDT","1h",t-1,"0.1295"),q(t)],t)
        req=self.state()["judgment_request"];self.assertIsNotNone(req)
        self.st.complete_mock_judgment(p["plan_id"],req,{k:False for k in req["missing_ids"]},t+1)
        # Tick/5m close/elapsed deadline alone must not spend attempt #2.
        tfast=t+LANES["5m"]
        self.st.batch([bar("ENAUSDT","5m",tfast-1,"0.1295"),q(tfast+1)],tfast+1)
        self.assertIs(self.state()["last_results"]["structural_gate"],True)
        self.assertEqual(self.state()["judgment_attempts"],1)
        self.assertIsNone(self.state()["judgment_request"])
        # Recovery survives process restart, without losing the dispatch anchor.
        self.st.close();self.st=Store(self.path)
        nxt=t+LANES["1h"]
        self.st.batch([bar("ENAUSDT","1h",nxt-1,"0.1292"),q(nxt)],nxt)
        self.assertIs(self.state()["last_results"]["structural_gate"],True)
        req2=self.state()["judgment_request"];self.assertIsNotNone(req2)
        self.assertEqual(req2["episode"],req["episode"]+1)
        self.assertNotEqual(req2["event_id"],req["event_id"])
        self.assertEqual(self.state()["judgment_attempts"],2)
        self.assertEqual(req2["deadline_ms"],nxt+age)
        with self.assertRaises(ValueError):self.st.complete_mock_judgment(p["plan_id"],req,verdicts(req),nxt)
        self.judge(p,nxt+1);self.st.batch([],nxt+1)
        self.assertEqual(self.state()["phase"],"handoff_pending")
        # Replayed/new ticks and a third valid 1h close do not replenish budget.
        then=nxt+LANES["1h"]
        self.st.batch([bar("ENAUSDT","1h",then-1,"0.1292"),q(then)],then)
        self.assertEqual(self.state()["judgment_attempts"],2)
        self.assertIsNone(self.state()["judgment_request"])
        self.assertIsNone(self.state()["active_diagnostic_event_id"])
        self.assertEqual(self.state()["terminal_reason"],None)
