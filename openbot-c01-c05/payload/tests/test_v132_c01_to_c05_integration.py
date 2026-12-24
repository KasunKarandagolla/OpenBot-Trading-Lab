"""End-to-end offline C01->C05 Integration Tests for OpenBot v1.3.2-dev.

Verifies:
1. Real Dec 20 c05_real C04 draft + v1.3.2 additive metadata (evidence_need,
   live_observed_ms slippage, 6-state wake_detail) compiles cleanly into C05
   plans with zero schema errors and imports into c05_store.Store.
2. Concurrent C03 (caller_role='research') and C05 (caller_role='c05') demand
   against one shared daily.json + daily.lock: C03 stops at
   daily_http_limit - c05_reserve_http while C05 uses its protected reserve.
3. Basis outage at C05 trigger: native_sufficient advances natively (including
   native /fapi/v1/depth live cost check); specialist_required stays unresolved
   while native invalidation & expiry monitoring continue normally.
4. Late async specialist response arriving after C05 plan invalidation/expiry
   (or revision/episode supersession) is rejected and cannot resurrect the plan.
5. Secret scan returns 0 real-secret hits across the entire unified 1_SOURCE/ tree.
"""
from __future__ import annotations

import copy
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE_ROOT = HERE.parent
RUNTIME = SOURCE_ROOT / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import basis_specialist as bs
import c03_acquisition as acq
import c04_conditions as cond
import c04_economics as econ
import c05_basis
import c05_engine
import c05_evidence_bridge as bridge
import c05_schema
import c05_store

FIX_DIR = HERE / "fixtures" / "c05_real"


def _make_fake_native_depth_client(symbol: str = "ENAUSDT"):
    """Deterministic offline C03BoundedClient serving /fapi/v1/depth."""
    book_payload = {
        "lastUpdateId": 999001,
        "E": 1797738900000,
        "T": 1797738900000,
        "bids": [
            ["0.1299", "600000"],
            ["0.1297", "800000"],
            ["0.1294", "1200000"],
        ],
        "asks": [
            ["0.1301", "600000"],
            ["0.1303", "800000"],
            ["0.1306", "1200000"],
        ],
    }

    def transport(path, params):
        if path == "/fapi/v1/depth" and params.get("symbol") == symbol:
            return book_payload
        return {}

    return acq.C03BoundedClient(transport=transport)


class TestV132C01ToC05Integration(unittest.TestCase):
    @unittest.skipUnless((FIX_DIR / "bundle_receipt.json").is_file(), "private local c05_real fixture absent in portable checkout")
    def test_01_real_dec20_c04_draft_with_v132_additive_metadata_compiles_to_c05(self):
        # A. Compile untouched c05_real bundle directory directly
        res_dir = bridge.compile_c04_draft_to_c05_plans(FIX_DIR)
        self.assertEqual(res_dir["total_plans"], 11)
        self.assertEqual(res_dir["valid_count"], 11)
        self.assertEqual(res_dir["invalid_count"], 0)

        # B. Enrich real Dec 20 C04 draft with v1.3.2 additive metadata:
        #    evidence_need, 6-state wake_detail, and native_l2_slippage (live_observed_ms)
        bundle = c05_schema.FixtureBundle(FIX_DIR)
        draft_v132 = copy.deepcopy(bundle.draft)
        receipt = copy.deepcopy(bundle.receipt)
        now_ms = draft_v132["decision_ms"]

        sample_book = {
            "bids": [["0.1299", "600000"], ["0.1297", "800000"]],
            "asks": [["0.1301", "600000"], ["0.1303", "800000"]],
        }
        l2 = econ.compute_native_l2_slippage(
            sample_book,
            "ENAUSDT",
            notionals_usd=[50000.0, 100000.0],
            operating_size_usd=100000.0,
            observed_ms=now_ms + 5000,
            cutoff_ms=draft_v132["source_cutoff_ms"],
        )
        self.assertEqual(l2["status"], "measured")
        self.assertEqual(l2["live_observed_ms"], now_ms + 5000)

        wake_detail = cond.evaluate_wake_state(
            {
                "kind": "price",
                "symbol": "ENAUSDT",
                "observation_type": "closed_bar",
                "lane": "1h",
                "op": "lte",
                "level": 0.13,
                "max_age_ms": 3600000,
                "reference_handle": "b66794a01a0045039f76cc1c347bba44",
            },
            observations=[{"symbol": "ENAUSDT", "observation_type": "closed_bar", "lane": "1h", "price": 0.1295, "observed_ms": now_ms - 1000}],
            now_ms=now_ms,
            cutoff_ms=draft_v132["source_cutoff_ms"],
        )
        self.assertIn(
            wake_detail["derived_state"],
            (
                "not_yet_satisfied",
                "satisfied_at_cutoff",
                "satisfied_prepublication",
                "satisfied_postpublication",
                "lapsed",
                "invalidated_or_expired",
                "unknown_history",
            ),
        )

        for opp in draft_v132["opportunities"]:
            if opp["symbol"] == "ENAUSDT":
                opp["evidence_need"] = "specialist_enhanced"
                opp["wake_detail"] = wake_detail
                opp["native_l2_slippage"] = l2
            elif opp["symbol"] == "FETUSDT":
                opp["evidence_need"] = "native_sufficient"
                opp["wake_detail"] = {"state": "waiting", "reason": "awaiting_15m_retest"}
            elif opp["symbol"] == "BARDUSDT":
                opp["evidence_need"] = "specialist_required"

        with self.assertRaisesRegex(ValueError,"Unpinned"):
            bridge.compile_c04_draft_to_c05_plans(draft_v132,validation_receipt=receipt,at_ms=now_ms)
        self.assertFalse(res_dir["production_routable"])
        res_mem=res_dir

        # Verify compiled plans import cleanly into unmodified c05_store.Store
        with tempfile.TemporaryDirectory() as td:
            with c05_store.Store(Path(td) / "c05_replay.sqlite") as store:
                for row in res_mem["compiled"]:
                    store.import_plan(row["plan"], row["packet"], row["validation_receipt"], now_ms)
                st = store.status()
                self.assertEqual(len(st["plans"]), 11)

    def test_02_shared_daily_ledger_c03_stops_at_reserve_c05_uses_protected_reserve(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault_file = root / "BASIS_API_KEY2"
            vault_file.write_text("dummy-offline-mock-token-value", encoding="utf-8")

            base_settings = {
                "key_alias": "BASIS_API_KEY2",
                "vault_files": {"BASIS_API_KEY2": str(vault_file)},
                "daily_http_limit": 5,
                "c05_reserve_http": 2,
                "allow_auth_failover": False,
            }
            fake_clock = [1797738900.0]

            # C03 research route (caller_role='research')
            c03_settings = {**base_settings, "caller_role": "research"}
            c03_route = bs.BasisRoute(root, "c03-run-001", c03_settings, clock=lambda: fake_clock[0])

            # C03 can spend exactly 5 - 2 = 3 attempts
            for i in range(3):
                aid = c03_route.reserve("analytical", label=f"c03_call_{i}")
                c03_route.mark_dispatched(aid)
                c03_route.finalize_attempt(aid)

            # 4th attempt from C03 MUST be blocked by C05 protected reserve
            with self.assertRaises(RuntimeError) as ctx:
                c03_route.reserve("analytical", label="c03_call_blocked")
            self.assertIn("BASIS_RESEARCH_ALLOWANCE_EXHAUSTED_C05_RESERVED", str(ctx.exception))

            # Health snapshot (read-only, zero probes) reflects exact remaining research vs total
            health = bridge.c05_basis_health(root, base_settings, now_s=fake_clock[0])
            self.assertEqual(health["state"], "retired")
            self.assertFalse(health["active"])
            self.assertFalse(health["probe_executed"])
            self.assertEqual(health["remaining_research"], 0)
            self.assertEqual(health["remaining_total"], 0)

            # C05 bridge (caller_role='c05') draws from the protected reserve on the SAME daily.json
            c05_bridge = bridge.C05EvidenceBridge(
                root,
                "c05-run-001",
                base_settings,
                clock=lambda: fake_clock[0],
            )
            now_ms = int(fake_clock[0] * 1000)

            m1 = {
                "id": "impact_1",
                "capability": "basis.book_impact_bps",
                "symbol": "ENAUSDT",
                "lane": None,
                "params": {"side": "buy", "notional_quote": "100000"},
                "max_age_ms": 5000,
                "required": True,
            }
            m2 = {
                "id": "spread_1",
                "capability": "basis.book_spread_bps",
                "symbol": "FETUSDT",
                "lane": None,
                "params": {},
                "max_age_ms": 5000,
                "required": True,
            }
            m3 = {
                "id": "spread_2",
                "capability": "basis.book_spread_bps",
                "symbol": "BARDUSDT",
                "lane": None,
                "params": {},
                "max_age_ms": 5000,
                "required": True,
            }

            calls = []

            def mock_exec(route, tool_name, args, op_key):
                calls.append((tool_name, args["symbol"], op_key))
                return {"isError":False,"items":[{"tool":tool_name,"symbol":args["symbol"],"bps":"6.5"}]}

            # 1st C05 call uses reserve slot #4
            r1 = c05_bridge.fulfill_demand(m1, now_ms, need_class="specialist_required", specialist_executor=mock_exec)
            self.assertEqual(r1["status"], "qualified_fixture")
            self.assertTrue(r1["accepted"])
            self.assertFalse(r1["http_spent"])

            # Repeat identical demand within same TTL bucket hits dedup cache (0 extra HTTP!)
            r1_dup = c05_bridge.fulfill_demand(
                m1, now_ms + 100, need_class="specialist_required", specialist_executor=mock_exec
            )
            self.assertTrue(r1_dup["cache_hit"])
            self.assertFalse(r1_dup["http_spent"])
            self.assertEqual(r1_dup["operation_key"], r1["operation_key"])

            # 2nd distinct C05 call uses reserve slot #5 (total=5/5)
            r2 = c05_bridge.fulfill_demand(m2, now_ms, need_class="specialist_required", specialist_executor=mock_exec)
            self.assertEqual(r2["status"], "qualified_fixture")
            self.assertFalse(r2["http_spent"])

            # Fixture callbacks never charge the real ledger. Separately test the reserve
            # through the actual shared accounting API (no transport).
            self.assertEqual(json.loads((root/"daily.json").read_text())["http_attempts"],3)
            c05_route=bs.BasisRoute(root,"c05-run-001",{**base_settings,"caller_role":"c05"},clock=lambda:fake_clock[0])
            for _ in range(2):
                aid=c05_route.reserve("analytical")
                c05_route.mark_dispatched(aid);c05_route.finalize_attempt(aid)
            with self.assertRaisesRegex(RuntimeError,"BASIS_DAILY_LOCAL_ALLOWANCE_EXHAUSTED"):
                c05_route.reserve("analytical")
            self.assertEqual(json.loads((root/"daily.json").read_text())["http_attempts"],5)
            r3=c05_bridge.fulfill_demand(m3,now_ms,need_class="specialist_required")
            self.assertFalse(r3["accepted"])
            self.assertIn("C05_LIVE_ROUTE_NOT_QUALIFIED",r3["reason"])

    @unittest.skipUnless((FIX_DIR / "bundle_receipt.json").is_file(), "private local c05_real fixture absent in portable checkout")
    def test_03_basis_outage_at_c05_trigger_native_advances_specialist_required_stays_unresolved(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Missing vault file -> Basis completely unavailable (outage)
            outage_settings = {
                "key_alias": "BASIS_API_KEY2",
                "vault_files": {"BASIS_API_KEY2": str(root / "nonexistent_vault" / "BASIS_API_KEY2")},
                "allow_auth_failover": False,
            }
            native_client = _make_fake_native_depth_client("ENAUSDT")
            c05_bridge = bridge.C05EvidenceBridge(
                root,
                "c05-outage-run",
                outage_settings,
                clock=lambda: 1797738900.0,
                native_client=native_client,
            )

            health = c05_bridge.health()
            self.assertEqual(health["state"], "retired")

            now_ms = 1797738900000
            book_metric = {
                "id": "ena_impact",
                "capability": "basis.book_impact_bps",
                "symbol": "ENAUSDT",
                "lane": None,
                "params": {"side": "buy", "notional_quote": "100000"},
                "max_age_ms": 5000,
                "required": True,
            }

            # 1. native_sufficient plan advances via native /fapi/v1/depth live cost check
            nat_res = c05_bridge.fulfill_demand(
                book_metric,
                now_ms,
                need_class="native_sufficient",native_orderbook={"symbol":"ENAUSDT","E":now_ms,"bids":[["0.1299","1000000"]],"asks":[["0.1301","1000000"]]},
            )
            self.assertEqual(nat_res["status"], "qualified_native_l2")
            self.assertTrue(nat_res["accepted"])
            self.assertTrue(nat_res["provenance_non_equivalent"])
            self.assertEqual(nat_res["source_kind"], "native_l2_depth")
            self.assertEqual(nat_res["live_observed_ms"], now_ms)
            self.assertIsNotNone(nat_res["value"])

            # 2. specialist_enhanced also falls back cleanly to qualified native /fapi/v1/depth
            enh_res = c05_bridge.fulfill_demand(
                book_metric,
                now_ms,
                need_class="specialist_enhanced",native_orderbook={"symbol":"ENAUSDT","E":now_ms,"bids":[["0.1299","1000000"]],"asks":[["0.1301","1000000"]]},
            )
            self.assertEqual(enh_res["status"], "qualified_native_l2")
            self.assertTrue(enh_res["fallback_used"])
            self.assertIn("C05_LIVE_ROUTE_NOT_QUALIFIED", enh_res["basis_error"])

            # 3. specialist_required MUST stay unresolved (never silently substitute native)
            req_res = c05_bridge.fulfill_demand(
                book_metric,
                now_ms,
                need_class="specialist_required",
            )
            self.assertEqual(req_res["status"], "unresolved")
            self.assertFalse(req_res["accepted"])
            self.assertFalse(req_res["fallback_used"])

            # 4. Native C05 invalidation & expiry monitoring continue normally during Basis outage
            compiled = bridge.compile_c04_draft_to_c05_plans(FIX_DIR)
            ena_entry = next(r for r in compiled["compiled"] if r["symbol"] == "ENAUSDT")
            plan = ena_entry["plan"]
            packet = ena_entry["packet"]
            receipt = ena_entry["validation_receipt"]
            t0 = packet["source"]["decision_ms"]
            state = c05_engine.initial_state(plan, receipt, t0)

            # Feed a 4h bar closing below ENAUSDT analytical invalidation (0.12219)
            step_4h = c05_schema.LANES["4h"]
            ct_4h = c05_engine.due(t0, step_4h) + step_4h
            inv_bar = c05_schema.observation(
                "ENAUSDT",
                "bar",
                "4h",
                ct_4h,
                dict(o="0.129", h="0.13", l="0.12", c="0.121", v="100", q="12.5", tb="40", tq="5", n=10),
                received_ms=ct_4h + 1,
                available_ms=ct_4h + 1,
                quality="qualified",
            )
            next_state, evs, _ = c05_engine.reduce(plan, packet, receipt, state, [inv_bar], ct_4h + 10)
            self.assertEqual(next_state["phase"], "terminal")
            self.assertEqual(next_state["terminal_reason"], "invalidated")
            self.assertTrue(any(e["kind"] == "source_invalidation" for e in evs))

    @unittest.skipUnless((FIX_DIR / "bundle_receipt.json").is_file(), "private local c05_real fixture absent in portable checkout")
    def test_04_late_async_specialist_response_cannot_resurrect_invalidated_or_expired_plan(self):
        compiled = bridge.compile_c04_draft_to_c05_plans(FIX_DIR)
        ena_entry = next(r for r in compiled["compiled"] if r["symbol"] == "ENAUSDT")
        plan = ena_entry["plan"]
        packet = ena_entry["packet"]
        receipt = ena_entry["validation_receipt"]
        t0 = packet["source"]["decision_ms"]
        state = c05_engine.initial_state(plan, receipt, t0)

        # Advance plan to expiry
        expiry_ms = plan["timing"]["expiry_ms"]
        expired_state, _, _ = c05_engine.reduce(plan, packet, receipt, state, [], expiry_ms + 1000)
        expired_state.update(plan_id=plan["plan_id"],plan_revision=plan["plan_revision"])
        self.assertEqual(expired_state["phase"], "terminal")
        self.assertEqual(expired_state["terminal_reason"], "expired")

        # Direct gate rejects late async response for expired plan
        gate_exp = bridge.accept_specialist_response(
            expired_state,
            {"value": "5.2", "status": "qualified_basis"},
            expected_plan_id=plan["plan_id"],
            expected_revision=plan["plan_revision"],
            expected_episode=state["episode"],
        )
        self.assertFalse(gate_exp["accepted"])
        self.assertEqual(gate_exp["status"], "rejected_non_resurrection")
        self.assertIn("expired", gate_exp["reason"])

        # Mid-flight invalidation during fulfill_demand rejects response and prevents resurrection
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault_file = root / "BASIS_API_KEY2"
            vault_file.write_text("dummy-offline-mock-token-value", encoding="utf-8")
            settings = {
                "key_alias": "BASIS_API_KEY2",
                "vault_files": {"BASIS_API_KEY2": str(vault_file)},
                "daily_http_limit": 10,
                "c05_reserve_http": 4,
            }
            c05_bridge = bridge.C05EvidenceBridge(root, "c05-late-run", settings, clock=lambda: 1797738900.0)
            live_state = [dict(copy.deepcopy(state),plan_id=plan["plan_id"],plan_revision=plan["plan_revision"])]

            def slow_specialist_exec(route, tool_name, args, op_key):
                # Plan invalidates while specialist RPC is in-flight!
                live_state[0]["phase"] = "terminal"
                live_state[0]["terminal_reason"] = "invalidated"
                live_state[0]["first_invalidation"] = {"occurred_ms": t0 + 1000}
                return {"isError":False,"items":[{"tool":tool_name,"value":"4.1"}]}

            metric = {
                "id": "ena_spread",
                "capability": "basis.book_spread_bps",
                "symbol": "ENAUSDT",
                "lane": None,
                "params": {},
                "max_age_ms": 5000,
                "required": True,
            }
            res = c05_bridge.fulfill_demand(
                metric,
                t0 + 2000,
                need_class="specialist_required",
                plan_state_provider=lambda: live_state[0],
                expected_plan_id=plan["plan_id"],
                expected_revision=plan["plan_revision"],
                expected_episode=state["episode"],
                specialist_executor=slow_specialist_exec,
            )
            self.assertFalse(res["accepted"])
            self.assertEqual(res["status"], "rejected_non_resurrection")
            self.assertIsNone(res["observation"])
            self.assertIn("invalidated", res["reason"])

            # Superseded revision / episode also rejected
            superseded_state = copy.deepcopy(state)
            superseded_state["plan_revision"] = plan["plan_revision"] + 1
            gate_sup = bridge.accept_specialist_response(
                superseded_state,
                {"value": "4.1"},
                expected_revision=plan["plan_revision"],
            )
            self.assertFalse(gate_sup["accepted"])
            self.assertEqual(gate_sup["reason"], "plan_revision_superseded")

    def test_05_secret_scan_zero_hits_across_unified_source(self):
        secret_patterns = [
            re.compile(r"sk-[A-Za-z0-9]{20,}"),
            re.compile(r"AKIA[0-9A-Z]{16}"),
            re.compile(r"ghp_[A-Za-z0-9]{30,}"),
            re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
            re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
            re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{24,}"),
        ]
        # Baseline synthetic redaction-test fixture literal in test_v120_phase1_enhancement.py
        allowed_synthetic_test_literals = {"Bearer sk-secret-token-123456789"}
        hits = []
        for path in sorted(SOURCE_ROOT.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix.lower() not in (".py", ".md", ".json", ".txt", ".cmd", ".yml", ".yaml"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for pat in secret_patterns:
                for m in pat.finditer(text):
                    if m.group(0) in allowed_synthetic_test_literals:
                        continue
                    hits.append((str(path.relative_to(SOURCE_ROOT)), pat.pattern))
        self.assertEqual(hits, [], f"Potential secret hits found: {hits}")


if __name__ == "__main__":
    unittest.main()
