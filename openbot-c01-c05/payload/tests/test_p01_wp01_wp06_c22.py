"""Comprehensive portable verification suite for Jackal P01 (WP01-WP06) and C2.2 skill upgrade."""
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
import chart_renderer
import collector_v4
import diagnostic_export
import intelligence_state
import opportunity_discovery
import shared_evidence


class TestWP01ClockSkew(unittest.TestCase):
    def test_part_availability_allows_cross_host_ntp_skew_without_lookahead(self):
        boot = "a" * 32
        sha = "b" * 64
        decision_ms = 1_767_174_000_000
        # Real Shard 1 observed skews: -3960ms (publish > ingest), -285ms, +1698ms
        receipts = {}
        for idx, skew in enumerate((-3960, -285, 1698)):
            start = decision_ms - (idx + 2) * 300_000
            end = start + 300_000
            seal = end + 1_000
            publish = seal + 500
            ingest = publish - skew  # when skew < 0, publish > ingest; when skew > 0, ingest > publish
            # Ensure ingest <= decision_ms
            if ingest > decision_ms:
                shift = ingest - decision_ms
                start -= shift; end -= shift; seal -= shift; publish -= shift; ingest -= shift
            receipts[(1, boot, start, 0, 1)] = {
                "end_ms": end,
                "expected_parts": 1,
                "seal_ms": seal,
                "publish_ms": publish,
                "ingest_ms": ingest,
                "segment_id": f"seg-{idx}",
                "receipt_sha256": sha,
                "receipt_quality": "complete",
            }
        # Also include a true look-ahead receipt (ingest > decision_ms) -> MUST be rejected
        receipts[(1, boot, decision_ms - 600_000, 0, 2)] = {
            "end_ms": decision_ms - 300_000,
            "expected_parts": 1,
            "seal_ms": decision_ms - 299_000,
            "publish_ms": decision_ms - 298_000,
            "ingest_ms": decision_ms + 5_000,
            "segment_id": "seg-future",
            "receipt_sha256": sha,
            "receipt_quality": "complete",
        }
        avail = collector_v4.CollectorV4Reader._part_availability(receipts, decision_ms)
        self.assertEqual(len(avail), 3)
        for key in avail:
            self.assertNotEqual(key[3], 2)


class TestWP02DiscoveryAndLineage(unittest.TestCase):
    def test_early_breakout_and_pre_expansion_pressure_and_lifecycle_stage(self):
        # Early breakout (1 close above resistance)
        f_early = {
            "price": 102.0, "reference_high": 100.0, "reference_low": 90.0,
            "atr": 2.0, "closes_above": 1, "closes_below": 0,
        }
        res = opportunity_discovery._nomination("early_breakout", f_early)
        self.assertIsNotNone(res)
        self.assertEqual(res[1], "long")

        # Pre-expansion pressure (liquid coil near resistance)
        f_coil = {
            "price": 99.4, "reference_high": 100.0, "reference_low": 92.0,
            "atr": 2.0, "range_ratio": 0.65, "prior_range_ratio": 0.50, "volume_ratio": 1.2,
        }
        res_coil = opportunity_discovery._nomination("pre_expansion_pressure", f_coil)
        self.assertIsNotNone(res_coil)
        self.assertEqual(res_coil[1], "long")
        self.assertIn("liquidity", res_coil[2])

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
        self.assertEqual(audit["missing_prior"], [])


class TestWP03EconomicsAndCharts(unittest.TestCase):
    def test_closed_bar_overshoot_and_trigger_net_r(self):
        sc = {
            "id": "sc_1",
            "symbol": "NEARUSDT",
            "direction": "long",
            "entry_low": 5.00,
            "entry_high": 5.04,
            "intended_entry": 5.02,
            "invalidation": 4.80,
            "invalidation_mechanism": "closed_bar",
            "invalidation_atr": 0.10,
            "overshoot_atr_multiplier": 0.5,
            "trigger_price": 5.10,
            "targets": [{"id": "t1", "level": 5.60, "allocation": 1.0}],
            "notional_usd": 1000.0,
            "entry_role": "taker",
            "exit_role": "maker",
            "maker_bps": 2.0,
            "taker_bps": 5.0,
            "slippage_bps": 3.0,
            "funding_bps": 1.0,
        }
        out = c04_economics.evaluate_scenarios_batch([sc])
        res = out["results"][0]
        self.assertEqual(res["invalidation_mechanism"], "closed_bar")
        self.assertAlmostEqual(res["expected_exit"], 4.75, places=6)
        self.assertIsNotNone(res["overshoot_adjusted_net_r"])
        self.assertIsNotNone(res["net_r_at_trigger"])
        base_net_r = res["c05_semantics_economics"]["net_r"]
        self.assertLess(res["overshoot_adjusted_net_r"], base_net_r)
        self.assertLess(res["net_r_at_trigger"], base_net_r)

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
                bars=bars,
                symbol="HYPEUSDT",
                timeframe="4h",
                cutoff_ms=bars[-1]["ct"],
                output_path=str(out_png),
                approx_overlays={"approx_poc": 10.5, "approx_vah": 10.52, "approx_val": 10.48},
            )
            self.assertTrue(out_png.is_file())
            panel_names = [p["name"] for p in meta["panels"]]
            self.assertIn("candle_aggregate_cvd", panel_names)

        # Raw list OI JSON payload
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


class TestWP04ExecutionAndRisk(unittest.TestCase):
    def test_numeric_tier1_readiness_signature_and_cluster_clamp(self):
        metrics = {
            "pepe_flow": {
                "required": True,
                "capability": "v4.flow_delta_fraction",
                "symbol": "1000PEPEUSDT",
                "lane": "1h",
                "max_age_ms": 300_000,
            }
        }
        node = {"kind": "cmp", "metric": "pepe_flow", "op": "gte", "value": 0.05}
        sig = c05_compiler._condition_signature(node, metrics=metrics)
        self.assertIsNotNone(sig)
        self.assertEqual(sig[0], "numeric")
        self.assertEqual(sig[1], "v4.flow_delta_fraction")
        self.assertEqual(sig[6], Decimal("0.05"))

        plan = {"sizing_and_costs": {"max_loss_usd": 750.0}}
        c05_compiler.clamp_plan_cluster_risk(plan)
        self.assertEqual(plan["sizing_and_costs"]["max_loss_usd"], 500.0)
        self.assertTrue(plan["sizing_and_costs"]["cluster_risk_clamped"])

    def test_bounded_targeted_c04_refresh(self):
        now = 1_767_174_000_000
        ok = c04_refresh.request_targeted_c04_refresh(
            plan_id="p-hype", symbol="HYPEUSDT", plan_state="MONITOR_ONLY",
            has_executable_scenario=False, reason="flow_turn_positive", now_ms=now,
        )
        self.assertTrue(ok["accepted"])
        self.assertFalse(ok["execution_authorized"])
        self.assertFalse(ok["allow_recursive"])

        cd = c04_refresh.request_targeted_c04_refresh(
            plan_id="p-hype", symbol="HYPEUSDT", plan_state="MONITOR_ONLY",
            has_executable_scenario=False, reason="flow_turn_positive", now_ms=now + 60_000,
            prior_refresh_count=1, last_refresh_ms=now,
        )
        self.assertFalse(cd["accepted"])
        self.assertEqual(cd["reason"], "refresh_cooldown_active")

        with self.assertRaises(ValueError):
            c04_refresh.request_targeted_c04_refresh(
                plan_id="p-hype", symbol="HYPEUSDT", plan_state="MONITOR_ONLY",
                has_executable_scenario=False, reason="x", now_ms=now, allow_recursive=True,
            )


class TestWP05WP06AndC22Skills(unittest.TestCase):
    def test_schema_summary_and_skill_footprint_and_mirrors(self):
        s04 = c04_tool.build_c04_schema_summary()
        self.assertTrue(s04.startswith("C04 CLI:"))
        self.assertIn("context(compact?)", s04)

        # CLI schema-summary check for c03_tool.py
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
        # Orphan basis_qualified_catalogue.json removed
        self.assertFalse((RUNTIME_DIR / "basis_qualified_catalogue.json").exists())


if __name__ == "__main__":
    unittest.main()
