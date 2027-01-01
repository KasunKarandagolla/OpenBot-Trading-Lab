"""Comprehensive portable & operational integration test suite for Jackal P02 (F01-F07, WP01-WP06, C2.2)."""
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

RUNTIME_DIR = Path(__file__).resolve().parents[1] / "runtime"
PACKAGE_ROOT = Path(__file__).resolve().parents[2]
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import c04_economics
import c04_frozen
import c04_refresh
import c04_tool
import c05_compiler
import c05_runtime
import c05_semantics
import c05_state_store
import c05_worker
import chart_renderer
import collector_v4
import diagnostic_export
import intelligence_state
import opportunity_discovery
import shared_evidence


class TestF03StrictEventTimeCausality(unittest.TestCase):
    def test_part_availability_strict_causality_and_cross_host_ntp_skew(self):
        boot = "a" * 32
        sha = "b" * 64
        decision_ms = 1_767_174_000_000
        receipts = {}
        # Observed Shard 1 NTP skews (-3960ms, -285ms, +1698ms) with valid end <= decision_ms & ingest <= decision_ms
        for idx, skew in enumerate((-3960, -285, 1698)):
            start = decision_ms - (idx + 3) * 300_000
            end = start + 300_000
            seal = end + 1_000
            publish = seal + 500
            ingest = publish - skew
            if ingest > decision_ms:
                shift = ingest - decision_ms
                start -= shift; end -= shift; seal -= shift; publish -= shift; ingest -= shift
            receipts[(1, boot, start, 0, 1)] = {
                "end_ms": end, "expected_parts": 1, "seal_ms": seal, "publish_ms": publish,
                "ingest_ms": ingest, "segment_id": f"seg-{idx}", "receipt_sha256": sha,
                "receipt_quality": "complete",
            }
        # Future event window (end > decision_ms) even with valid local ingest <= decision_ms -> MUST REJECT!
        receipts[(1, boot, decision_ms - 299_000, 0, 2)] = {
            "end_ms": decision_ms + 1_000, "expected_parts": 1,
            "seal_ms": decision_ms + 1_500, "publish_ms": decision_ms + 2_000,
            "ingest_ms": decision_ms - 100, "segment_id": "seg-future-end", "receipt_sha256": sha,
            "receipt_quality": "complete",
        }
        # Post-decision local arrival (ingest > decision_ms) -> MUST REJECT!
        receipts[(1, boot, decision_ms - 600_000, 0, 3)] = {
            "end_ms": decision_ms - 300_000, "expected_parts": 1,
            "seal_ms": decision_ms - 299_000, "publish_ms": decision_ms - 298_000,
            "ingest_ms": decision_ms + 5_000, "segment_id": "seg-future-ingest", "receipt_sha256": sha,
            "receipt_quality": "complete",
        }
        # Malformed producer monotonicity (seal < end) -> MUST REJECT!
        receipts[(1, boot, decision_ms - 900_000, 0, 4)] = {
            "end_ms": decision_ms - 600_000, "expected_parts": 1,
            "seal_ms": decision_ms - 605_000, "publish_ms": decision_ms - 599_000,
            "ingest_ms": decision_ms - 598_000, "segment_id": "seg-bad-mono", "receipt_sha256": sha,
            "receipt_quality": "complete",
        }
        avail = collector_v4.CollectorV4Reader._part_availability(receipts, decision_ms)
        self.assertEqual(len(avail), 3)
        revs = {k[3] for k in avail}
        self.assertEqual(revs, {1})


class TestWP02DiscoveryAndLineage(unittest.TestCase):
    def test_early_breakout_and_honest_pre_expansion_pressure(self):
        f_early = {
            "price": 102.0, "reference_high": 100.0, "reference_low": 90.0,
            "atr": 2.0, "closes_above": 1, "closes_below": 0,
        }
        res = opportunity_discovery._nomination("early_breakout", f_early)
        self.assertIsNotNone(res)
        self.assertEqual(res[1], "long")

        f_coil = {
            "price": 99.4, "reference_high": 100.0, "reference_low": 92.0,
            "atr": 2.0, "range_ratio": 0.65, "prior_range_ratio": 0.50, "volume_ratio": 1.2,
        }
        res_coil = opportunity_discovery._nomination("pre_expansion_pressure", f_coil)
        self.assertIsNotNone(res_coil)
        self.assertEqual(res_coil[1], "long")
        self.assertIn("unconfirmed", res_coil[2])

    def test_terminal_prior_statuses_and_dispositions(self):
        self.assertIn("cancelled", intelligence_state.VALID_HYPOTHESIS_DISPOSITIONS)
        self.assertIn("expired_entry", intelligence_state.VALID_HYPOTHESIS_DISPOSITIONS)
        prior_state = {
            "hypotheses": [
                {"symbol": "RIVERUSDT", "status": "CANCELLED_MISSED_MOVE"},
                {"symbol": "FETUSDT", "status": "expired_entry"},
                {"symbol": "SIMUSDT", "status": "sim_closed"},
            ]
        }
        audit = intelligence_state.reconcile_hypothesis_lineage({"hypotheses": []}, prior_state=prior_state, strict=True)
        self.assertTrue(audit["parity_ok"])


class TestWP03EconomicsAndCharts(unittest.TestCase):
    def test_closed_bar_overshoot_achievable_entry_and_combined_adverse_net_r(self):
        sc = {
            "id": "sc_1", "symbol": "NEARUSDT", "direction": "long",
            "entry_low": 5.00, "entry_high": 5.04, "intended_entry": 5.02,
            "invalidation": 4.80, "invalidation_mechanism": "closed_bar",
            "invalidation_atr": 0.10, "overshoot_atr_multiplier": 0.5,
            "trigger_price": 5.10, "post_trigger_adverse_bps": 10.0,
            "targets": [{"id": "t1", "level": 5.60, "allocation": 1.0}],
            "notional_usd": 1000.0, "entry_role": "taker", "exit_role": "maker",
            "maker_bps": 2.0, "taker_bps": 5.0, "slippage_bps": 3.0, "funding_bps": 1.0,
        }
        res = c04_economics.evaluate_scenarios_batch([sc])["results"][0]
        self.assertEqual(res["invalidation_mechanism"], "closed_bar")
        self.assertAlmostEqual(res["expected_exit"], 4.75, places=6)
        self.assertAlmostEqual(res["expected_achievable_entry"], 5.10 * 1.001, places=6)
        self.assertIsNotNone(res["overshoot_adjusted_net_r"])
        self.assertIsNotNone(res["net_r_at_trigger"])
        self.assertIsNotNone(res["net_r_at_achievable_entry"])
        self.assertIsNotNone(res["combined_adverse_net_r"])
        self.assertLess(res["net_r_at_achievable_entry"], res["net_r_at_trigger"])
        self.assertLess(res["combined_adverse_net_r"], res["net_r_at_achievable_entry"])

    def test_4h_cvd_and_raw_list_oi_series(self):
        bars = [
            {"t": 1_700_000_000_000 + i * 14_400_000, "ct": 1_700_000_000_000 + (i + 1) * 14_400_000 - 1,
             "o": 10.0 + i * 0.1, "h": 10.5 + i * 0.1, "l": 9.8 + i * 0.1, "c": 10.2 + i * 0.1,
             "v": 1000.0, "qv": 10200.0, "tb": 600.0, "tq": 6120.0}
            for i in range(20)
        ]
        with tempfile.TemporaryDirectory() as td:
            out_png = Path(td) / "hype_4h.png"
            meta = chart_renderer.render_market_chart(
                bars=bars, symbol="HYPEUSDT", timeframe="4h",
                cutoff_ms=bars[-1]["ct"], output_path=str(out_png),
                approx_overlays={"approx_poc": 10.5, "approx_vah": 10.52, "approx_val": 10.48},
            )
            self.assertTrue(out_png.is_file())
            self.assertIn("candle_aggregate_cvd", [p["name"] for p in meta["panels"]])

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE kv_evidence (kind TEXT, key TEXT, payload_json TEXT)")
        oi_list = [
            {"timestamp": 1_700_000_000_000, "sumOpenInterest": "12345.6"},
            {"timestamp": 1_700_014_400_000, "sumOpenInterest": "12900.2"},
        ]
        conn.execute("INSERT INTO kv_evidence VALUES ('positioning', 'oihist_HYPEUSDT_4h', ?)", (json.dumps(oi_list),))
        dummy = object.__new__(c04_frozen.FrozenSnapshot)
        dummy.db = conn
        dummy.cutoff = 1_700_020_000_000
        series, unit = dummy._oi_series("HYPEUSDT", "4h")
        self.assertEqual(len(series), 2)
        self.assertEqual(unit, "HYPE")


class TestF01F02F04F05OperationalIntegration(unittest.TestCase):
    def test_f02_actual_risk_derived_sizing(self):
        plan = {
            "symbol": "ZECUSDT",
            "cluster_id": "privacy",
            "entry_and_triggers": {"limit_price": 100.0},
            "stops_and_targets": {"stop_level": 95.0, "invalidation_level": 94.0},
            "sizing_and_costs": {
                "reference_notional_usd": 50_000.0,
                "max_dollar_risk_usd": 2_600.0,
                "fee_bps": {"maker": 2.0, "taker": 5.0},
                "expected_slippage_bps": 5.0,
                "funding_cost_bps": 2.0,
            },
        }
        # Existing $350 committed in cluster -> only $150 remaining cluster risk!
        cap = {
            "remaining_portfolio_risk_usd": 650.0,
            "clusters": {"privacy": {"remaining_cluster_risk_usd": 150.0}},
        }
        res = c05_compiler.derive_risk_bounded_size(
            plan, direction="long", portfolio_risk_capacity=cap, expected_book_notional_usd=50_000.0,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["resized"])
        self.assertLess(plan["sizing_and_costs"]["reference_notional_usd"], 50_000.0)
        self.assertLessEqual(res["modeled_loss_usd"], 150.0 + 1e-6)
        # Re-verify directly via c05_semantics.compute_modeled_loss_usd
        check_ml = c05_semantics.compute_modeled_loss_usd(
            plan, direction="long", entry_price=100.0,
            notional_usd=plan["sizing_and_costs"]["reference_notional_usd"], entry_role="taker",
        )
        self.assertLessEqual(check_ml["loss_usd"], 150.0 + 1e-6)

        # Reject when below min_viable_notional_usd (anti micro-sizing)
        rej = c05_compiler.derive_risk_bounded_size(
            plan, direction="long", portfolio_risk_capacity={"remaining_portfolio_risk_usd": 5.0, "remaining_cluster_risk_usd": 5.0},
            min_viable_notional_usd=500.0,
        )
        self.assertFalse(rej["ok"])
        self.assertEqual(rej["reason"], "below_min_viable_notional")

    def test_f05_deterministic_readiness_params_identity(self):
        m_small = {
            "slip_10k": {"required": True, "capability": "l2.rt_slippage_bps", "symbol": "1000PEPEUSDT", "lane": "1h", "max_age_ms": 300_000, "params": {"notional_usd": 10000}},
            "slip_200k": {"required": True, "capability": "l2.rt_slippage_bps", "symbol": "1000PEPEUSDT", "lane": "1h", "max_age_ms": 300_000, "params": {"notional_usd": 200000}},
        }
        sig1 = c05_compiler._condition_signature({"kind": "cmp", "metric": "slip_10k", "op": "lte", "value": 25.0}, metrics=m_small)
        sig2 = c05_compiler._condition_signature({"kind": "cmp", "metric": "slip_200k", "op": "lte", "value": 25.0}, metrics=m_small)
        self.assertIsNotNone(sig1)
        self.assertIsNotNone(sig2)
        self.assertNotEqual(sig1, sig2)

    def test_f04_event_equivalent_wake_coalescing_and_claimant_recovery(self):
        now = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            store = c05_state_store.C05StateStore(Path(td) / "c05.sqlite3")
            with store._tx() as conn:
                conn.execute(
                    """
                    INSERT INTO plans (
                        plan_id, bundle_id, exposure_lineage_id, plan_revision, symbol, direction, cluster_id, state,
                        profile_tier, owner_authorized_risk_usd, regime_revision_seen, cluster_revision_seen,
                        plan_json, dependency_json, decision_ledger_json, created_ms, updated_ms
                    ) VALUES ('p-1', 'b-1', 'lin-1', 1, 'BTCUSDT', 'long', 'majors', 'MONITOR_ONLY',
                              'T1', 0.0, 0, 0, '{}', '{}', '[]', ?, ?)
                    """,
                    (now, now),
                )
            # Enqueue routine wake -> expire it
            r1 = store.enqueue_host_request(
                kind="tier3_consult", plan_id="p-1", priority="P2",
                packet={"plan_revision": 1, "reason": "periodic_check", "_coalesce_key": "1|periodic_check"},
                deadline_ms=now + 1000, ts_ms=now, coalesce_expired_window_ms=1_800_000, coalesce_key="1|periodic_check",
            )
            self.assertTrue(r1["enqueued"])
            store.expire_stale_host_requests(now_ms=now + 5000)

            # Equivalent retry within 30m -> coalesced!
            r2 = store.enqueue_host_request(
                kind="tier3_consult", plan_id="p-1", priority="P2",
                packet={"plan_revision": 1, "reason": "periodic_check", "_coalesce_key": "1|periodic_check"},
                deadline_ms=now + 60_000, ts_ms=now + 10_000, coalesce_expired_window_ms=1_800_000, coalesce_key="1|periodic_check",
            )
            self.assertFalse(r2["enqueued"])
            self.assertTrue(r2["coalesced_recent_expiry"])

            # Materially DIFFERENT event (structural breakout) within 30m -> MUST ENQUEUE!
            r3 = store.enqueue_host_request(
                kind="tier3_consult", plan_id="p-1", priority="P2",
                packet={"plan_revision": 1, "reason": "breakout_trigger", "_coalesce_key": "1|breakout_trigger"},
                deadline_ms=now + 600_000, ts_ms=now + 12_000, coalesce_expired_window_ms=1_800_000, coalesce_key="1|breakout_trigger",
            )
            self.assertTrue(r3["enqueued"])

            # Claimant stall & recovery (fencing epoch increments)
            cl = store.claim_host_request(r3["request"]["request_id"], claimant="worker-a", ts_ms=now + 13_000)
            self.assertIsNotNone(cl)
            self.assertEqual(cl["status"], "claimed")
            requeued = store.requeue_stale_claims(now_ms=now + 400_000, lease_timeout_ms=300_000)
            self.assertEqual(len(requeued), 1)
            cl2 = store.claim_host_request(r3["request"]["request_id"], claimant="worker-b", ts_ms=now + 401_000)
            self.assertGreater(cl2["claim_epoch"], cl["claim_epoch"])

    def test_f01_durable_targeted_c04_refresh_end_to_end(self):
        now = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "c05.sqlite3"
            app = c05_runtime.C05Runtime(db)
            w = c05_worker.C05WorkerLoop(app, agent_id="worker-f01")
            try:
                # Seed a MONITOR_ONLY plan without executable scenario directly in SQLite
                with app.store._tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO plans (
                            plan_id, bundle_id, exposure_lineage_id, plan_revision, symbol, direction, cluster_id, state,
                            profile_tier, owner_authorized_risk_usd, regime_revision_seen, cluster_revision_seen,
                            plan_json, dependency_json, decision_ledger_json, created_ms, updated_ms
                        ) VALUES ('p-hype', 'b-1', 'lin-hype', 1, 'HYPEUSDT', 'long', 'alts', 'MONITOR_ONLY',
                                  'T1', 0.0, 0, 0, ?, '{}', '[]', ?, ?)
                        """,
                        (json.dumps({"symbol": "HYPEUSDT", "entry_and_triggers": {}}), now, now),
                    )
                # 1. Enqueue durable targeted refresh
                enq1 = app.tier3.request_targeted_c04_refresh_for_plan("p-hype", reason="structural_breakout", now_ms=now)
                self.assertTrue(enq1["accepted"])
                self.assertFalse(enq1["execution_authorized"])
                self.assertEqual(enq1["refresh_attempt"], 1)

                # 2. Duplicate while in-flight rejected idempotently
                dup = app.tier3.request_targeted_c04_refresh_for_plan("p-hype", reason="structural_breakout", now_ms=now + 1000)
                self.assertFalse(dup["accepted"])
                self.assertEqual(dup["reason"], "refresh_already_in_flight")

                # 3. Worker processes refresh -> justified rejection on unavailable evidence
                out = w.process_targeted_c04_refreshes(
                    lambda pkt: {"status": "unavailable_evidence", "reason": "l2_depth_unavailable"},
                    now_ms=now + 2000,
                )
                self.assertEqual(len(out), 1)
                self.assertEqual(out[0]["status"], "rejected")
                self.assertEqual(out[0]["reason"], "l2_depth_unavailable")

                # 4. Persistent cooldown enforced even across fresh C05Runtime instance (restart-safe!)
                app2 = c05_runtime.C05Runtime(db)
                cd = app2.tier3.request_targeted_c04_refresh_for_plan("p-hype", reason="retry_early", now_ms=now + 60_000)
                self.assertFalse(cd["accepted"])
                self.assertEqual(cd["reason"], "refresh_cooldown_active")

                # 5. Recursive refresh prohibited
                with self.assertRaises(ValueError):
                    app2.tier3.request_targeted_c04_refresh_for_plan("p-hype", reason="x", now_ms=now + 1_000_000, allow_recursive=True)
            finally:
                pass


class TestWP05WP06AndC22Skills(unittest.TestCase):
    def test_schema_summary_batch_skill_footprint_and_mirrors(self):
        s04 = c04_tool.build_c04_schema_summary()
        self.assertTrue(s04.startswith("C04 CLI:"))
        self.assertIn("context(compact?,full?,fields?)", s04)
        self.assertIn("capabilities", c04_tool._BATCH_ALLOWED_READ_TOOLS)

        out = subprocess.check_output(
            [sys.executable, str(RUNTIME_DIR / "c03_tool.py"), "--config", "nonexistent.json", "schema-summary"],
            text=True,
        )
        self.assertTrue(out.startswith("C03 CLI:"))

        fp = diagnostic_export.collect_skill_footprint(PACKAGE_ROOT / "payload/skills")
        self.assertEqual(fp["status"], "measured")
        self.assertGreaterEqual(fp["file_count"], 5)

        # Mirror lockstep parity
        self.assertEqual(
            (PACKAGE_ROOT / "SKILL.template.md").read_bytes(),
            (PACKAGE_ROOT / "payload/skills/openbot-integrated-market-research/SKILL.md").read_bytes(),
        )
        self.assertEqual(
            (PACKAGE_ROOT / "C04_SKILL.template.md").read_bytes(),
            (PACKAGE_ROOT / "payload/skills/openbot-opportunity-research/SKILL.md").read_bytes(),
        )
        self.assertEqual(
            (PACKAGE_ROOT / "ORCHESTRATION_SKILL.template.md").read_bytes(),
            (PACKAGE_ROOT / "payload/skills/openbot-c01-c04-orchestration/SKILL.md").read_bytes(),
        )
        self.assertEqual(
            (PACKAGE_ROOT / "payload/runtime/VISUAL_ANALYST_SKILL.md").read_bytes(),
            (PACKAGE_ROOT / "payload/skills/openbot-visual-structure-analyst/SKILL.md").read_bytes(),
        )
        self.assertFalse((RUNTIME_DIR / "basis_qualified_catalogue.json").exists())


if __name__ == "__main__":
    unittest.main()
