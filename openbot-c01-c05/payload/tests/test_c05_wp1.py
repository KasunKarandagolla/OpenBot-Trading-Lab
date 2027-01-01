import copy
from contextlib import closing
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from decimal import Decimal

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/"runtime"))
from c05_schema import *
from c05_engine import *
from c05_replay import fixture_plan
from c05_store import Store
import c03_math as cm

FIX=HERE/"fixtures"/"c05_real"
if not (FIX/"bundle_receipt.json").is_file():
    raise unittest.SkipTest("private local c05_real fixture absent in portable checkout")
B=FixtureBundle(FIX)
PACKETS={x["dossier"]["symbol"]:x for x in B.packets()}
T=B.draft["decision_ms"]
STEP=LANES["15m"]
CT=due(T,STEP)

def pkt(s):return copy.deepcopy(PACKETS[s])
def plan(s):
    packet=pkt(s);p=fixture_plan(packet);r=validate_plan(p,packet,T)
    assert r["valid_shape"],r["errors"]
    return p,packet,r
def bar(s,l,t,px,*,high=None,low=None,vol="10",q="1",tb="5",tq="0.5",quality="qualified",avail=None):
    return observation(s,"bar",l,t,dict(o=px,h=high or px,l=low or px,c=px,v=vol,q=q,tb=tb,tq=tq,n=1),
                       received_ms=t+1,available_ms=t+1 if avail is None else avail,quality=quality)
def quote(s,t,bid,ask):return observation(s,"live.quote",None,t,dict(bid=bid,ask=ask))
def metric(id,cap,s,l=None,params=None,age=86400000,required=True):
    return dict(id=id,capability=cap,symbol=s,lane=l,params=params or {},max_age_ms=age,required=required)
def cmp(mid,op,value):return dict(kind="cmp",metric=mid,op=op,value=value)
def fet_obs(t=T):return [bar("FETUSDT","15m",CT,"0.0846"),quote("FETUSDT",t,"0.0846","0.0847")]
def verdicts(req):return {k:("origin_replaced" not in k and "inactivity" not in k) for k in req["missing_ids"]}

class SchemaTests(unittest.TestCase):
    def test_real_all(self):
        results=[validate_plan(fixture_plan(x),x,T) for x in B.packets()]
        self.assertEqual(len(results),11);self.assertTrue(all(r["valid_shape"] and not r["handoff_possible"] and r["allowed_authority"]=="offline_diagnostic_only" for r in results))
        forms=[fixture_plan(x) for x in B.packets()]
        self.assertEqual(sum(p["disposition"]=="plan" for p in forms),5)
        self.assertEqual(sum(p["kind"]=="research_wake" for p in forms),4)
        self.assertTrue(all(p["source"]["bound_state_revision"] is None for p in forms))
    def test_strict_json(self):
        for text in ('{"a":1,"a":2}','{"a":NaN}','{"a":1e999}'):
            with self.subTest(text=text),self.assertRaises(ContractError):strict_loads(text)
    def test_decimal_canonical(self):
        for x in [True,1.2,"1e-3","NaN","0.010","-0","1.0000000000000000001"]:
            with self.subTest(x=x),self.assertRaises(ContractError):decimal(x)
    def bad(self,mutator,expected=None,sym="FETUSDT"):
        p,x,_=plan(sym);mutator(p);r=validate_plan(p,x,T);self.assertFalse(r["valid_shape"],r)
        if expected:self.assertEqual(r["errors"][0]["code"],expected)
    def test_extra_field(self):self.bad(lambda p:p.update(execution_authorized=True))
    def test_boolean_revision(self):self.bad(lambda p:p.update(plan_revision=True))
    def test_widen_region(self):self.bad(lambda p:p["trade"]["entry_policy"].update(region_high="0.09"))
    def test_misbound_source(self):self.bad(lambda p:p["source"].update(scenario_id="other"),"digest")
    def test_fabricated_publication(self):self.bad(lambda p:p["source"].update(publication_sha256="a"*64),"digest")
    def test_fabricated_fee(self):self.bad(lambda p:p["trade"]["economics"].update(fee_rt_bps="8",fee_source="owner_config"))
    def test_unknown_cap(self):self.bad(lambda p:p["metrics"][0].update(capability="math.future_indicator"))
    def test_proxy_invalid_bins(self):self.bad(lambda p:p["metrics"][0].update(capability="math.bar_vp_vah",params={"length":20,"bins":3,"value_area_fraction":"0.7"}))
    def test_wrong_metric_lane(self):self.bad(lambda p:p["metrics"][-1].update(lane="15m"))
    def test_wrong_direction(self):self.bad(lambda p:p["instrument"].update(direction="long"))
    def test_monitor_unchanged(self):self.bad(lambda p:p.update(disposition="plan"),"source_blocked",sym="AEROUSDT")
    def test_no_source_inversion(self):self.bad(lambda p:p["rules"].update(entry={"kind":"not","child":{"kind":"source_condition","group":"readiness"}}))
    def test_unknown_dep_not_pass(self):
        self.bad(lambda p:p["rules"]["dependencies"].append(dict(id="d",condition=cmp(p["metrics"][0]["id"],"gt","1"),role="required",on_false="pause",on_unknown="observe",reason="test")))
    def test_contradictory(self):
        self.bad(lambda p:p["rules"].update(entry={"kind":"all","children":[cmp("entry_side","gt","1"),cmp("entry_side","lte","1")]}))
    def test_final_circular(self):
        def mut(p):
            p["profile"].update(hot_enter=cmp("entry_side","gt","1"),hot_exit=cmp("entry_side","lt","1"))
            p["profile"]["fetches"]=[dict(metric_id="entry_side",profile="final",poll_ms=None,min_interval_ms=1,max_calls=2)]
        self.bad(mut,"unreachable")
    def test_graph_cap(self):
        self.bad(lambda p:p["rules"].update(entry={"kind":"all","children":[{"kind":"all","children":[cmp("entry_side","gt","0") for _ in range(32)]} for _ in range(5)]}),"unsupported_complexity")
    def test_clock_age(self):self.bad(lambda p:p["timing"].update(expiry_ms=T+100000000))
    def test_bad_observation(self):
        with self.assertRaises(ContractError):bar("FETUSDT","15m",CT+1,"0.084")
        with self.assertRaises(ContractError):quote("FETUSDT",T,"0.09","0.08")
    def test_missing_source_fields(self):
        p,x,_=plan("FETUSDT");x["scenario"]["entry_region"]["high"]=99
        self.assertFalse(validate_plan(p,x,T)["valid_shape"])
    def test_real_bundle_tamper(self):
        with tempfile.TemporaryDirectory() as td:
            shutil.copytree(FIX,Path(td)/"f");path=Path(td)/"f"/"c04_handover.draft.json"
            path.write_bytes(path.read_bytes()+b" ")
            with self.assertRaises(ContractError):FixtureBundle(Path(td)/"f")
    def test_deferred(self):
        p,x,_=plan("FETUSDT");p.update(disposition="deferred",instrument=None,trade=None,wake=None,timing=None,metrics=[],rules={},profile={},obligations=[dict(id="x",**{"class":"capability","detail":"not observable"})])
        r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"]);self.assertFalse(r["monitor_allowed"])

class MetricTests(unittest.TestCase):
    def test_kleene(self):
        self.assertIs(tri_all([True,None]),None);self.assertFalse(tri_all([False,None]))
        self.assertTrue(tri_any([True,None]));self.assertIs(tri_any([False,None]),None);self.assertIsNone(tri_not(None))
    def test_due_bar(self):
        v=View([bar("FETUSDT","15m",CT,"0.084")],T)
        self.assertIsNotNone(v.metric(metric("c","bar.close","FETUSDT","15m"),T))
        self.assertIsNone(v.metric(metric("c","bar.close","FETUSDT","15m"),CT+STEP))
    def test_future_availability(self):
        o=bar("FETUSDT","15m",CT,"0.084",avail=T+1)
        self.assertIsNone(View([o],T).metric(metric("c","bar.close","FETUSDT","15m"),T))
    def test_conflict(self):
        o=[bar("FETUSDT","15m",CT,"0.084"),bar("FETUSDT","15m",CT,"0.083")]
        self.assertIsNone(View(o,T).metric(metric("c","bar.close","FETUSDT","15m"),T))
    def test_quote_spread(self):
        v=View([quote("FETUSDT",T,"99","101")],T)
        self.assertEqual(v.metric(metric("m","live.spread_bps","FETUSDT"),T)["value"],"200")
        self.assertEqual(v.metric(metric("m","live.bid","FETUSDT"),T)["value"],"99")
        self.assertIsNone(v.metric(metric("m","live.mark","FETUSDT"),T))
    def test_delta_missing_base(self):
        v=View([bar("FETUSDT","15m",CT,"100",tb=None)],T)
        self.assertIsNone(v.metric(metric("m","bar.taker_delta","FETUSDT","15m",{"basis":"base"}),T))
        self.assertEqual(v.metric(metric("m","bar.taker_delta","FETUSDT","15m",{"basis":"quote"}),T)["value"],"0")
    def test_volume_ratio_and_gap(self):
        rows=[bar("FETUSDT","15m",CT-i*STEP,"100",q=q,tq="0.5") for i,q in [(2,"2"),(1,"4"),(0,"9")]]
        m=metric("v","math.quote_volume_ratio","FETUSDT","15m",{"length":2,"baseline":"median"})
        self.assertEqual(View(rows,T).metric(m,T)["value"],"3")
        self.assertIsNone(View(rows[::2],T).metric(m,T))
    def test_atr_parity(self):
        rows=[bar("FETUSDT","15m",CT-i*STEP,str(c),high=str(c+2),low=str(c-2)) for i,c in [(2,100),(1,104),(0,102)]]
        rr=[dict(t=o["event_ms"]-STEP+1,ct=o["event_ms"],o=float(o["values"]["o"]),h=float(o["values"]["h"]),l=float(o["values"]["l"]),c=float(o["values"]["c"]),v=10.,qv=1.,tb=5.) for o in rows]
        expect=cm.wilder_atr(rr,2,cutoff_ms=CT)["atr"]
        m=metric("a","math.atr","FETUSDT","15m",{"length":2})
        self.assertAlmostEqual(float(View(rows,T).metric(m,T)["value"]),expect)
    def test_range_atr_and_efficiency(self):
        rows=[bar("FETUSDT","15m",CT-i*STEP,str(c),high=str(c+2),low=str(c-2)) for i,c in [(3,100),(2,102),(1,104),(0,106)]]
        v=View(rows,T);self.assertEqual(v.metric(metric("e","math.signed_efficiency","FETUSDT","15m",{"length":2}),T)["value"],"1")
        self.assertEqual(v.metric(metric("r","math.range_atr_ratio","FETUSDT","15m",{"length":2}),T)["value"],"1")
    def test_anchored_vwap_requires_anchor(self):
        day=T//86400000*86400000;t=day+2*STEP
        rows=[bar("FETUSDT","15m",day+STEP-1,"100",vol="2",q="200",tb="1"),bar("FETUSDT","15m",day+2*STEP-1,"120",vol="1",q="120",tb="1")]
        m=metric("a","math.vwap","FETUSDT","15m",{"anchor":"daily_utc","length":None})
        self.assertAlmostEqual(float(View(rows,t).metric(m,t)["value"]),320/3)
        self.assertIsNone(View(rows[1:],t).metric(m,t))
    def test_depth_insufficient_then_valid(self):
        o=observation("FETUSDT","snapshot.depth",None,T,{"bids":[["99","1"]],"asks":[["101","1"]]})
        m=metric("d","snapshot.depth_impact_bps","FETUSDT",params={"side":"buy","notional_quote":"200","depth_limit":10})
        self.assertIsNone(View([o],T).metric(m,T))
        m["params"]["notional_quote"]="101";self.assertEqual(View([o],T).metric(m,T)["value"],"100")
    def test_oi_fraction_and_gap(self):
        rows=[observation("FETUSDT","oi_period","15m",CT-STEP,{"value":"100"}),observation("FETUSDT","oi_period","15m",CT,{"value":"110"})]
        m=metric("o","math.oi_change_fraction","FETUSDT","15m",{"length":1,"basis":"quantity"})
        self.assertEqual(View(rows,T).metric(m,T)["value"],"0.1");self.assertIsNone(View(rows[1:],T).metric(m,T))
    def test_cross_consecutive(self):
        m=metric("x","bar.close","FETUSDT","15m")
        rows=[bar("FETUSDT","15m",CT-STEP,"100"),bar("FETUSDT","15m",CT,"101")]
        self.assertTrue(View(rows,T).cross(m,T,"above","100"))
        self.assertIsNone(View(rows[1:],T).cross(m,T,"above","100"))

class LifecycleTests(unittest.TestCase):
    def run_p(self,s,obs,now=T,p=None,x=None,state=None):
        if p is None:p,x,r=plan(s)
        else:r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"],r["errors"])
        return reduce(p,x,r,state or initial_state(p,r,T),obs,now)
    def test_fet_missing(self):
        s,e,r=self.run_p("FETUSDT",[])
        self.assertIsNone(s["last_results"]["invalidation"]);self.assertFalse(e)
    def test_fet_no_wake_in_region(self):
        s,e,r=self.run_p("FETUSDT",[bar("FETUSDT","15m",CT,"0.0844"),quote("FETUSDT",T,"0.0844","0.0845")])
        self.assertFalse(s["last_results"]["wake"]);self.assertIsNone(s["last_results"]["readiness"])
        self.assertEqual(s["phase"],"awaiting_judgment") # wake is not extra entry gate
        self.assertFalse(r)
    def test_late_invalidation_recovery(self):
        late=bar("FETUSDT","15m",CT,"0.088",avail=CT+STEP+1)
        bounce=bar("FETUSDT","15m",CT+STEP,"0.0846")
        s,e,r=self.run_p("FETUSDT",[late,bounce],CT+STEP+1)
        self.assertEqual(s["terminal_reason"],"invalidated");self.assertEqual(s["first_invalidation"]["occurred_ms"],CT)
        self.assertEqual(s["first_invalidation"]["detected_ms"],CT+STEP+1)
        self.assertTrue(s["last_results"]["wake"])
    def test_intrabar_wick_not_closed_invalidation(self):
        s,e,r=self.run_p("FETUSDT",[bar("FETUSDT","15m",CT,"0.0846",high="0.09")])
        self.assertFalse(s["last_results"]["invalidation"])
    def test_exact_strict_equality(self):
        s,e,r=self.run_p("FETUSDT",[bar("FETUSDT","15m",CT,"0.0874")])
        self.assertFalse(s["last_results"]["invalidation"])
    def test_xmr_numeric_not_readiness(self):
        h=due(T,LANES["4h"])+LANES["4h"];s,e,r=self.run_p("XMRUSDT",[bar("XMRUSDT","4h",h,"380")],h+1)
        self.assertTrue(s["last_results"]["wake"]);self.assertIsNone(s["last_results"]["readiness"])
    def test_xmr_parent_earlier_wake(self):
        h=due(T,LANES["1h"])+LANES["1h"]
        s,e,r=self.run_p("XMRUSDT",[bar("XMRUSDT","1h",h,"380")],h+1)
        self.assertTrue(s["last_results"]["wake"]);self.assertEqual(len(r),1);self.assertIsNone(s["last_results"]["readiness"])
    def test_icnt_both_or_arms(self):
        h=due(T,LANES["4h"])+LANES["4h"]
        for px in ("0.52","0.49"):
            s,e,r=self.run_p("ICNTUSDT",[bar("ICNTUSDT","4h",h,px)],h+1)
            self.assertTrue(s["last_results"]["wake"]);self.assertEqual(len(r),1);self.assertFalse(e)
    def test_skyai_same_wake_cancel(self):
        h=due(T,LANES["1h"])+LANES["1h"]
        s,e,r=self.run_p("SKYAIUSDT",[bar("SKYAIUSDT","1h",h,"0.064")],h+1)
        self.assertEqual(s["terminal_reason"],"invalidated");self.assertEqual(len(r),1)
    def test_outside_region(self):
        s,e,r=self.run_p("FETUSDT",[bar("FETUSDT","15m",CT,"0.0846"),quote("FETUSDT",T,"0.0852","0.0853")])
        self.assertFalse(s["last_results"]["side_region"]);self.assertFalse(any(e["kind"]=="judgment_requested" for e in e))
    def test_unknown_cost_never_qualified(self):
        s,e,r=self.run_p("FETUSDT",fet_obs());req=s["judgment_request"];s=mock_confirmation(s,req,verdicts(req),T+1)
        s,e,r=self.run_p("FETUSDT",fet_obs(),T+1,state=s)
        self.assertEqual(e[0]["kind"],"diagnostic_gate_met");self.assertFalse(e[0]["execution_authorized"]);self.assertEqual(e[0]["economics"]["status"],"unknown_unqualified")
    def test_monitor_only_no_judge(self):
        h=due(T,LANES["4h"])+LANES["4h"];s,e,r=self.run_p("AEROUSDT",[bar("AEROUSDT","4h",h,"0.421"),quote("AEROUSDT",h+1,"0.415","0.416")],h+1)
        self.assertTrue(s["last_results"]["wake"]);self.assertEqual(len(r),1);self.assertEqual(s["phase"],"waiting");self.assertNotIn("judgment_requested",[x["kind"] for x in e])
    def test_hot_reachable(self):
        p,x,_=plan("XMRUSDT")
        p["instrument"]["monitoring_lanes"].append("15m");p["metrics"].append(metric("shock","math.quote_volume_ratio","XMRUSDT","15m",{"length":2,"baseline":"median"},age=STEP+1000))
        p["profile"].update(hot_enter=cmp("shock","gte","2"),hot_exit=cmp("shock","lt","1"))
        r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"],r["errors"])
        self.assertEqual(next(q for q in r["effective_data_requirements"] if q["metric_id"]=="shock")["profile"],"sentinel")
        obs=[bar("XMRUSDT","15m",CT-i*STEP,"380",q=q,tq="0.5") for i,q in [(2,"1"),(1,"1"),(0,"4")]]
        s,e,q=self.run_p("XMRUSDT",obs,p=p,x=x)
        self.assertEqual(s["profile"],"hot");self.assertIsNone(s["last_results"]["readiness"])
    def test_sequence_distinct_bar(self):
        p,x,_=plan("FETUSDT");mid="close_FETUSDT_15m"
        stages=[dict(id="s1",when=cmp(mid,"gt","0.084"),min_distinct_bars=1,lane="15m",max_wait_ms=2*STEP),
                dict(id="s2",when=cmp(mid,"gt","0.084"),min_distinct_bars=1,lane="15m",max_wait_ms=2*STEP)]
        p["rules"]["sequence"]=dict(stages=stages,reset_if=None,max_resets=0,completion_ttl_ms=300000)
        a=bar("FETUSDT","15m",CT+STEP,"0.0846");s,e,r=self.run_p("FETUSDT",[a,a],CT+STEP+1,p,x)
        self.assertEqual(s["sequence"]["stage_index"],1)
        b=bar("FETUSDT","15m",CT+2*STEP,"0.0846")
        s,e,r=self.run_p("FETUSDT",[a,a,b],CT+2*STEP+1,p,x,state=s)
        self.assertEqual(s["sequence"]["stage_index"],2)
    def test_management_collision(self):
        p,_,_=plan("FETUSDT");a,b=p["trade"]["management"];a.update(action="REDUCE_REQUEST",quantity_fraction="0.5",quantity_basis="remaining_filled",priority=1);b.update(action="EXIT_REQUEST",quantity_fraction="1",quantity_basis="remaining_filled",priority=1)
        self.assertEqual(resolve_management([a,b],[a["id"],b["id"]])["status"],"review_conflict")
    def test_shared_benchmark(self):
        req=[]
        for s in ("ENAUSDT","XMRUSDT","BARDUSDT"):
            p,x,_=plan(s)
            p["metrics"].append(metric("btc","bar.close","BTCUSDT","4h",required=False))
            if "4h" not in p["instrument"]["monitoring_lanes"]:p["instrument"]["monitoring_lanes"].append("4h")
            r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"],r["errors"]);req.extend(r["effective_data_requirements"])
        self.assertEqual(sum(v["symbol"]=="BTCUSDT" and v["lane"]=="4h" for v in shared_requirements(req)),1)

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.td=tempfile.TemporaryDirectory();self.path=Path(self.td.name)/"c05_replay.sqlite";self.store=Store(self.path)
    def tearDown(self):self.store.close();self.td.cleanup()
    def imp(self,s="FETUSDT"):
        p,x,r=plan(s);self.assertTrue(self.store.import_plan(p,x,r,T));return p,x,r
    def state(self,p):return next(s["state"] for s in self.store.status()["plans"] if s["plan_id"]==p["plan_id"])
    def test_import_idempotent(self):
        p,x,r=self.imp();self.assertFalse(self.store.import_plan(p,x,r,T))
    def test_tampered_receipt(self):
        p,x,r=plan("FETUSDT");r["handoff_possible"]=True
        with self.assertRaises(ValueError):self.store.import_plan(p,x,r,T)
    def test_not_research_db(self):
        with self.assertRaises(ValueError):Store(Path(self.td.name)/"market_cache.sqlite")
    def test_rollback_bad_batch(self):
        self.imp();o=fet_obs()[0];bad=copy.deepcopy(o);bad["values"]["c"]="0.01"
        with self.assertRaises(ContractError):self.store.batch([o,bad],T)
        self.assertEqual(self.store.status()["observations"],0)
    def test_future_batch_rollback(self):
        self.imp()
        with self.assertRaises(ValueError):self.store.batch([quote("FETUSDT",T+1,"0.0846","0.0847")],T)
        self.assertEqual(self.store.status()["observations"],0)
    def test_restart_latch_recompile(self):
        p,x,r=self.imp();self.store.batch([bar("FETUSDT","15m",CT,"0.088")],T)
        self.store.close();self.store=Store(self.path)
        self.store.batch([bar("FETUSDT","15m",CT+STEP,"0.0846")],CT+STEP+1)
        self.assertEqual(self.state(p)["terminal_reason"],"invalidated")
        p["plan_revision"]=2;r=validate_plan(p,x,CT+STEP+1);self.store.import_plan(p,x,r,CT+STEP+1)
        self.assertEqual(self.state(p)["terminal_reason"],"invalidated")
    def test_late_backfill_after_expiry(self):
        p,x,r=self.imp();p["plan_revision"]=2;p["timing"]["expiry_ms"]=T+60000
        r=validate_plan(p,x,T);self.store.import_plan(p,x,r,T)
        self.store.batch([],T+60000);self.assertEqual(self.state(p)["terminal_reason"],"expired")
        self.store.batch([bar("FETUSDT","15m",CT,"0.088",avail=T+60001)],T+60001)
        s=self.state(p);self.assertEqual(s["terminal_reason"],"invalidated");self.assertIsNotNone(s["expired_at_ms"])
    def test_source_digest_change_refused(self):
        p,x,r=self.imp();p["plan_revision"]=2;x["raw_hashes"]["extra"]="x";r=validate_plan(p,x,T)
        with self.assertRaises(ValueError):self.store.import_plan(p,x,r,T)
    def test_conflict_and_duplicate(self):
        p,x,r=self.imp();o=bar("FETUSDT","15m",CT,"0.0846");self.store.batch([o,o],T)
        self.assertEqual(self.store.status()["observations"],1)
        self.store.batch([bar("FETUSDT","15m",CT,"0.0845")],T)
        self.assertEqual(self.store.status()["conflicts"],1);self.assertIsNone(self.state(p)["last_results"]["invalidation"])
    def test_no_duplicate_wake_or_judge_after_restart(self):
        p,x,r=self.imp();result=self.store.batch(fet_obs(),T);self.assertEqual(len(result["research_requests"]),1);self.assertEqual(len(result["events"]),1)
        self.store.close();self.store=Store(self.path);a=self.store.batch(fet_obs(),T)
        self.assertFalse(a["events"]);self.assertFalse(a["research_requests"])
    def test_mock_diagnostic_dedup_ack(self):
        p,x,r=self.imp();self.store.batch(fet_obs(),T);req=self.state(p)["judgment_request"]
        self.store.complete_mock_judgment(p["plan_id"],req,verdicts(req),T+1)
        e=self.store.batch([],T+1)["events"][0];self.assertEqual(e["kind"],"diagnostic_gate_met")
        self.store.close();self.store=Store(self.path)
        self.assertFalse(self.store.batch([],T+2)["events"])
        eid=e["event_id"];self.assertEqual(self.store.deliver_mock(eid,T+2)["event_id"],eid)
        self.assertEqual(self.store.deliver_mock(eid,T+2)["event_id"],eid)
        self.assertTrue(self.store.ack_mock(eid,"offline_mock",dict(event_id=eid,accepted_diagnostic=True),T+3))
        self.assertFalse(self.store.ack_mock(eid,"offline_mock",dict(event_id=eid,accepted_diagnostic=True),T+4))
        self.assertFalse(self.store.batch([],T+4)["events"])
    def test_late_judgment_refused(self):
        p,x,r=self.imp();self.store.batch(fet_obs(),T);req=self.state(p)["judgment_request"]
        with self.assertRaises(ValueError):self.store.complete_mock_judgment(p["plan_id"],req,verdicts(req),req["deadline_ms"]+1)
    def test_quote_drift_revokes(self):
        p,x,r=self.imp();self.store.batch(fet_obs(),T);req=self.state(p)["judgment_request"]
        self.store.complete_mock_judgment(p["plan_id"],req,verdicts(req),T+1)
        e=self.store.batch([],T+1)["events"][0]
        self.store.batch([quote("FETUSDT",T+2,"0.0852","0.0853")],T+2)
        self.assertEqual(self.store.status()["outbox"][0]["state"],"revoked")
        with self.assertRaises(ValueError):self.store.deliver_mock(e["event_id"],T+3)
    def test_pause_keeps_invalidation(self):
        p,x,r=self.imp();self.store.control(p["plan_id"],"pause",T)
        self.store.batch([bar("FETUSDT","15m",CT,"0.088")],T)
        self.assertEqual(self.state(p)["terminal_reason"],"invalidated")
        with self.assertRaises(ValueError):self.store.control(p["plan_id"],"resume",T)
    def test_clock_backwards(self):
        self.imp()
        with self.assertRaises(ValueError):self.store.batch([],T-1)
    def test_budget_rollback(self):
        self.store.max_observations=1;self.imp()
        with self.assertRaises(ValueError):self.store.batch(fet_obs(),T)
        self.assertEqual(self.store.status()["observations"],0)
    def test_backup(self):
        p,x,r=self.imp();self.store.batch(fet_obs(),T);dest=Path(self.td.name)/"backup.sqlite";self.store.backup(dest)
        import sqlite3
        with closing(sqlite3.connect(dest)) as db:self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0],2)
    def test_deferred_record(self):
        p,x,r=plan("FETUSDT");p.update(disposition="deferred",instrument=None,trade=None,wake=None,timing=None,metrics=[],rules={},profile={},obligations=[dict(id="x",**{"class":"capability","detail":"refused"})])
        r=validate_plan(p,x,T);self.store.import_plan(p,x,r,T);self.store.batch([],T);self.assertEqual(self.state(p)["terminal_reason"],"deferred")
    def test_fetch_cap(self):
        p,x,r=plan("FETUSDT");p["metrics"].append(metric("impact","snapshot.depth_impact_bps","FETUSDT",params={"side":"sell","notional_quote":"100","depth_limit":10},age=5000))
        p["profile"]["fetches"]=[dict(metric_id="impact",profile="final",poll_ms=None,min_interval_ms=100,max_calls=1)]
        r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"],r["errors"]);self.store.import_plan(p,x,r,T)
        self.store.batch(fet_obs(),T);self.assertEqual(self.state(p)["phase"],"evaluating")
        self.assertTrue(self.store.reserve_mock_fetch(p["plan_id"],"impact",T)["reserved"])
        self.assertEqual(self.store.reserve_mock_fetch(p["plan_id"],"impact",T+100)["reason"],"budget_exhausted")
    def test_single_request_survives_invalidation(self):
        p,x,r=self.imp("SKYAIUSDT");h=due(T,LANES["1h"])+LANES["1h"];self.store.batch([bar("SKYAIUSDT","1h",h,"0.064")],h+1)
        self.assertEqual(self.state(p)["terminal_reason"],"invalidated");self.assertEqual(len(self.store.status()["research_requests"]),1)
        self.store.batch([],h+2);self.assertEqual(len(self.store.status()["research_requests"]),1)
    def test_ack_conflicting(self):
        p,x,r=self.imp();self.store.batch(fet_obs(),T);req=self.state(p)["judgment_request"];self.store.complete_mock_judgment(p["plan_id"],req,verdicts(req),T+1)
        e=self.store.batch([],T+1)["events"][0];eid=e["event_id"];self.store.deliver_mock(eid,T+2);self.store.ack_mock(eid,"offline_mock",dict(event_id=eid,accepted_diagnostic=True),T+3)
        with self.assertRaises(ValueError):self.store.ack_mock(eid,"offline_mock",dict(event_id=eid,accepted_diagnostic=False),T+4)


class ExtraAdversarialTests(unittest.TestCase):
    def test_vp_existing_method_parity_and_provenance(self):
        import analytical_microstructure as am
        rows=[bar("FETUSDT","15m",CT-STEP,"100",high="102",low="98",q="100"),bar("FETUSDT","15m",CT,"102",high="104",low="100",q="200")]
        rr=[dict(t=o["event_ms"]-STEP+1,ct=o["event_ms"],h=float(o["values"]["h"]),l=float(o["values"]["l"]),qv=float(o["values"]["q"])) for o in rows]
        expect=am.approximate_volume_profile(rr,bins=8,value_area_pct=.7,cutoff_ms=T)
        v=View(rows,T).metric(metric("vp","math.bar_vp_vah","FETUSDT","15m",{"length":2,"bins":8,"value_area_fraction":"0.7"}),T)
        self.assertEqual(float(v["value"]),expect["vah"]);self.assertFalse(v["tick_reconciled"])
        self.assertIsNone(View(rows[1:],T).metric(metric("vp","math.bar_vp_vah","FETUSDT","15m",{"length":2,"bins":8,"value_area_fraction":"0.7"}),T))
    def test_funding_kind_explicit(self):
        with self.assertRaises(ContractError):observation("FETUSDT","snapshot.funding_rate",None,T,{"value":"0.001"})
        o=observation("FETUSDT","snapshot.funding_rate",None,T,{"value":"-0.001","rate_kind":"indicated"})
        self.assertEqual(View([o],T).metric(metric("f","snapshot.funding_rate","FETUSDT"),T)["rate_kind"],"indicated")
    def test_gap_unknown_then_late_evidence(self):
        p,x,r=plan("FETUSDT");bounce=bar("FETUSDT","15m",CT+STEP,"0.0846")
        s,e,q=reduce(p,x,r,initial_state(p,r,T),[bounce],CT+STEP+1)
        self.assertIsNone(s["last_results"]["invalidation"])
        late=bar("FETUSDT","15m",CT,"0.088",avail=CT+STEP+2)
        s,e,q=reduce(p,x,r,s,[bounce,late],CT+STEP+2)
        self.assertEqual(s["first_invalidation"]["occurred_ms"],CT);self.assertEqual(s["terminal_reason"],"invalidated")
    def test_live_invalidation_unknown_not_wick(self):
        p,x,r=plan("FETUSDT")
        for c in [x["dossier"]["conditions"],x["scenario"]["conditions"]]:
            c["invalidation"].update(observation_type="live_snapshot",lane=None)
        x["scenario"]["invalidation"].update(observation_type="live_snapshot",lane=None)
        x["dossier"]["scenarios"]=[copy.deepcopy(x["scenario"])]
        x["source"]["dossier_sha256"]=c04_digest(x["dossier"]);x["source"]["conditions_sha256"]=c04_digest({"opportunity":x["dossier"]["conditions"],"scenario":x["scenario"]["conditions"]})
        p=fixture_plan(x);self.assertFalse(validate_plan(p,x,T)["valid_shape"])
        p["disposition"]="monitor_only";r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"],r["errors"])
        s,e,q=reduce(p,x,r,initial_state(p,r,T),[bar("FETUSDT","15m",CT,"0.0846",high="0.09")],T)
        self.assertIsNone(s["last_results"]["invalidation"])
    def test_composite_invalidation_not_independent_history(self):
        def price(sym,op,level):
            return dict(kind="price",symbol=sym,observation_type="closed_bar",lane="15m",op=op,level=level,max_age_ms=2*STEP,reference_handle="1"*32)
        cond=dict(wake=None,readiness=None,invalidation=dict(kind="all",conditions=[price("BTCUSDT","lt",90),price("ETHUSDT","lt",90)]),expiry=None)
        x=synthetic_context_packet(boundary_id="synthetic-composite",symbol_name="BTCUSDT",lane="15m",cutoff_ms=CT-STEP+1,decision_ms=T,conditions=cond,scope="partial",affected_symbols=["BTCUSDT","ETHUSDT"],question="Synthetic composite")
        p=fixture_plan(x);r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"],r["errors"])
        rows=[bar("BTCUSDT","15m",CT,"80"),bar("ETHUSDT","15m",CT,"100"),bar("BTCUSDT","15m",CT+STEP,"100"),bar("ETHUSDT","15m",CT+STEP,"80")]
        s,e,q=reduce(p,x,r,initial_state(p,r,T),rows,CT+STEP+1)
        self.assertIsNone(s["first_invalidation"]);self.assertFalse(s["last_results"]["invalidation"])
        rows.extend([bar("BTCUSDT","15m",CT+2*STEP,"80"),bar("ETHUSDT","15m",CT+2*STEP,"80")])
        s,e,q=reduce(p,x,r,s,rows,CT+2*STEP+1)
        self.assertEqual(s["first_invalidation"]["occurred_ms"],CT+2*STEP)
    def test_scope_pinned_and_staged(self):
        cond=dict(wake=dict(kind="clock_at_or_after",at_ms=T+1),readiness=None,invalidation=None,expiry=None)
        for scope in ("partial","complete"):
            x=synthetic_context_packet(boundary_id="fixture-"+scope,symbol_name="BTCUSDT",lane="4h",cutoff_ms=T-1,decision_ms=T,conditions=cond,scope=scope,affected_symbols=["BTCUSDT","ETHUSDT"],question="Synthetic shared premise change")
            p=fixture_plan(x);r=validate_plan(p,x,T);self.assertTrue(r["valid_shape"],r["errors"])
            s,e,q=reduce(p,x,r,initial_state(p,r,T),[],T+1)
            self.assertEqual(q[0]["scope"],scope);self.assertEqual(q[0]["mode"],MODE);self.assertFalse(e)
            p["wake"]["scope"]="targeted";self.assertFalse(validate_plan(p,x,T)["valid_shape"])
    def test_latch_ignores_after_expiry_but_late_before_kept(self):
        p,x,r=plan("FETUSDT");p["timing"]["expiry_ms"]=T+1000;r=validate_plan(p,x,T)
        s,e,q=reduce(p,x,r,initial_state(p,r,T),[],T+1000)
        later=bar("FETUSDT","15m",CT+STEP,"0.088")
        s,e,q=reduce(p,x,r,s,[later],CT+STEP+1)
        self.assertEqual(s["terminal_reason"],"expired");self.assertIsNone(s["first_invalidation"])
    def test_mock_queue_uncertain_restart_quota(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"c05_replay.sqlite"
            with Store(path) as st:
                for sy in ("ICNTUSDT","SKYAIUSDT"):
                    p,x,r=plan(sy);st.import_plan(p,x,r,T)
                h=due(T,LANES["4h"])+LANES["4h"]
                result=st.batch([bar("ICNTUSDT","4h",h,"0.52"),bar("SKYAIUSDT","1h",h,"0.064")],h+1)
                ids=[q["request_id"] for q in result["research_requests"]];self.assertEqual(len(ids),2)
                self.assertTrue(st.claim_mock_research(ids[0],h+1)["claimed"])
                st.resolve_mock_research(ids[0],"uncertain",h+2)
            with Store(path) as st:
                self.assertEqual(st.claim_mock_research(ids[1],h+3)["reason"],"mock_claim_unresolved")
                st.resolve_mock_research(ids[0],"accepted",h+3,"mock-run-a")
                st.finish_mock_research(ids[0],"mock-run-a",False,h+3)
                self.assertTrue(st.claim_mock_research(ids[1],h+4)["claimed"])
                st.resolve_mock_research(ids[1],"quota",h+5)
                self.assertEqual(st.claim_mock_research(ids[1],h+6)["reason"],"backoff")
                states={r["request_id"]:r["status"] for r in st.status()["research_requests"]}
                self.assertEqual(states[ids[0]],"mock_unanswered");self.assertEqual(states[ids[1]],"quota_blocked")
    def test_queue_merge_compatible_only(self):
        p,x,r=plan("FETUSDT")
        s,e,qs=reduce(p,x,r,initial_state(p,r,T),fet_obs(),T)
        q=qs[0];a=copy.deepcopy(q);a["request_id"]=digest(["fixture-child",1]);a["questions"]=["first"]
        b=copy.deepcopy(q);b["request_id"]=digest(["fixture-child",2]);b["questions"]=["second"]
        c=copy.deepcopy(q);c["request_id"]=digest(["fixture-child",3]);c["scope"]="partial"
        with tempfile.TemporaryDirectory() as td,Store(Path(td)/"c05_replay.sqlite") as st:
            with st.tx():
                for x in (a,b,c):st._request(x)
            parents=st.coalesce(T+10)
            self.assertEqual(len(parents),1);self.assertEqual(set(parents[0]["questions"]),{"first","second"})
            self.assertEqual(parents[0]["scope"],"targeted");self.assertEqual(len(st.coalesce(T+20)),0)
    def test_checkpoint_tamper_detected_on_restart(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"c05_replay.sqlite"
            with Store(path) as st:
                p,x,r=plan("FETUSDT");st.import_plan(p,x,r,T)
            with closing(sqlite3.connect(path)) as c, c:
                state=json.loads(c.execute("SELECT checkpoint_json FROM active_state").fetchone()[0]);state["episode"]=900
                c.execute("UPDATE active_state SET checkpoint_json=?",(json.dumps(state),))
            with self.assertRaises(ValueError):Store(path)

if __name__=="__main__":unittest.main()
