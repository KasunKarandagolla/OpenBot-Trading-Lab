"""Independent review reproductions: no provider/network/owner access."""
import tempfile, unittest, pathlib, io, urllib.error, json, time
from unittest.mock import patch
import basis_specialist as bs
import c05_evidence_bridge as bridge
import c05_schema
import c04_conditions as cond
import c04_economics as econ
import c04_handover as h
from c03_acquisition import _file_lock as lock

NOW=1797738900000
METRIC={"id":"ena_impact","capability":"basis.book_impact_bps","symbol":"ENAUSDT","lane":None,"params":{"side":"buy","notional_quote":"100000"},"max_age_ms":5000,"required":True}
BOOK={"symbol":"ENAUSDT","E":NOW,"bids":[["0.1299","1000000"]],"asks":[["0.1301","1000000"]]}
class Deny:
    def open(self,*a,**k):raise AssertionError("network forbidden")

class ReviewClosure(unittest.TestCase):
    def test_p1_p4_offline_bridge(self):
        with tempfile.TemporaryDirectory() as td:
            b=bridge.C05EvidenceBridge(td,"probe",opener=Deny())
            self.assertFalse(b.fulfill_demand(METRIC,NOW,need_class="specialist_required",specialist_executor=lambda *a:{"isError":True,"items":[]})["accepted"])
            self.assertFalse(b.fulfill_demand(METRIC,NOW,need_class="specialist_required")["accepted"])
            self.assertFalse(b.fulfill_demand(METRIC,NOW,need_class="native_sufficient",native_orderbook=dict(BOOK,symbol="WRONGUSDT"))["accepted"])
            self.assertFalse(b.fulfill_demand(METRIC,NOW,need_class="native_sufficient",native_orderbook=dict(BOOK,E=NOW-3600000))["accepted"])
            self.assertTrue(b.fulfill_demand(METRIC,NOW,need_class="native_sufficient",native_orderbook=BOOK)["accepted"])
            self.assertFalse(bridge.check_non_resurrection(None,expected_plan_id="p",expected_revision=7,expected_episode=3)["accepted"])
            self.assertFalse(bridge.check_non_resurrection({},expected_plan_id="p")["accepted"])
            self.assertTrue(set(bridge.CAPABILITY_TO_BASIS_TOOL.values())<=bs.TOOLS)
            self.assertFalse((pathlib.Path(td)/"daily.json").exists())

    def test_p5_p6_reservation_owner_and_cancellation(self):
        with tempfile.TemporaryDirectory() as td:
            p=pathlib.Path(td)/"BASIS_API_KEY2";p.write_text("offline-fixture-token")
            pol={"key_alias":"BASIS_API_KEY2","vault_files":{"BASIS_API_KEY2":str(p)}}
            a=bs.BasisRoute(td,"a",pol,opener=Deny());b=bs.BasisRoute(td,"b",pol,opener=Deny())
            i=a.reserve("analytical",op_key="same")
            with self.assertRaisesRegex(RuntimeError,"IN_FLIGHT"):b.reserve("analytical",op_key="same")
            self.assertFalse(b.recover_pre_dispatch(i))
            with self.assertRaisesRegex(RuntimeError,"NOT_OWNED"):b.mark_dispatched(i)
            self.assertTrue(a.recover_pre_dispatch(i))
            with self.assertRaisesRegex(RuntimeError,"NOT_OWNED"):a.mark_dispatched(i)
            j=b.reserve("analytical",op_key="same");b.mark_dispatched(j)
            self.assertFalse(b.recover_pre_dispatch(j));b.finalize_attempt(j)

    def test_p7_401_connection_no_deadlock(self):
        class Unauthorized:
            def open(self,req,**kw):raise urllib.error.HTTPError(req.full_url,401,"Unauthorized",{},io.BytesIO(b""))
        with tempfile.TemporaryDirectory() as td:
            files={}
            for k in ("BASIS_API_KEY","BASIS_API_KEY2"):
                p=pathlib.Path(td)/k;p.write_text("test-"+k);files[k]=str(p)
            a=bs.BasisRoute(td,"a",{"key_alias":"BASIS_API_KEY","secondary_key_alias":"BASIS_API_KEY2","allow_auth_failover":True,"vault_files":files},opener=Unauthorized())
            with patch.object(bs,"_file_lock",lambda path,timeout_s=15:lock(path,timeout_s=min(timeout_s,.1))):
                with self.assertRaisesRegex(RuntimeError,"HTTP_401"):a.connect()
            self.assertTrue(a.failover_used)
            self.assertEqual(a.auth_summary()["stopped_reason"],"HTTP_401")

    def test_p8_exact_size_and_event_clock(self):
        l2=econ.compute_native_l2_slippage({"symbol":"ENAUSDT","E":NOW-100,"bids":[["99","2000"]],"asks":[["101","2000"]]},"ENAUSDT",notionals_usd=[10000,100000],observed_ms=NOW)
        ee,_=h._extract_execution_estimate({"rows":[l2]},"ENAUSDT",10000)
        self.assertEqual(ee["buy"]["requestedNotionalQuote"],10000)
        self.assertEqual(l2["live_observed_ms"],NOW-100)
        self.assertEqual(l2["received_ms"],NOW)
        self.assertEqual(h._extract_execution_estimate({"rows":[l2]},"ENAUSDT",20000),(None,None))

    def test_p9_recross_once(self):
        n={"kind":"price","symbol":"ENAUSDT","observation_type":"live_snapshot","lane":None,"op":"gte","level":100,"max_age_ms":100000,"reference_handle":"1"*32}
        def o(t,x):return {"symbol":"ENAUSDT","observation_type":"live_snapshot","lane":None,"price":x,"observed_ms":t,"eligible":True}
        obs=[o(1000,101),o(2000,99),o(3000,101)]
        prev=cond.evaluate_wake_state(n,obs[:2],2000,cutoff_ms=1000,publication_ms=1500)
        new=cond.evaluate_wake_state(n,obs,3000,cutoff_ms=1000,publication_ms=1500,prior_wake_state=prev)
        self.assertTrue(new["emit_new_episode"])
        again=cond.evaluate_wake_state(n,obs,3500,cutoff_ms=1000,publication_ms=1500,prior_wake_state=new)
        self.assertFalse(again["emit_new_episode"])
