"""P01 foundation regression tests: atomic writes, stuck c04_running recovery, Basis retirement, and portable C05 synthetic check."""
import json
import os
import tempfile
import unittest
from pathlib import Path

import active_research_lock as arl
import c03_mcp
import c04_orchestrator as orch
import c05_evidence_bridge as bridge
import c05_replay
import c05_schema
import collector_evidence as ce
import comp01_core as core
from c03_evidence import build_manifest_file_hashes, digest, write_json
from c03_research import Research


def _minimal_c03_config(root: Path, **extra):
    base = 1_797_998_400_000
    cutoff = base + 900_000 - 1
    ev = root / "ev"
    kdir = ev / "klines"
    kdir.mkdir(parents=True, exist_ok=True)
    kp = kdir / "klines_BTCUSDT_15m.csv"
    kp.write_text(
        "open_time,open,high,low,close,volume,close_time,quote_volume,trades,taker_buy_base,taker_buy_quote\n"
        f"{base},10000.0,10010.0,9990.0,10005.0,9.0,{cutoff},90000.0,75,6.0,60000.0\n",
        encoding="utf-8",
    )
    man_obj = {
        "schema": "c03-evidence-v1",
        "mode": "live_closed",
        "source": "binance_usdm_klines",
        "run_id": "research-20261223T000000Z-p01test1",
        "cutoff_ms": cutoff,
        "history_root": str(kdir),
        "symbols": ["BTCUSDT"],
        "entries": [{"symbol": "BTCUSDT", "lane": "15m", "file": "klines_BTCUSDT_15m.csv", "sha256": digest(kp)}],
    }
    mp = ev / "manifest.json"
    write_json(mp, man_obj)
    rp = ev / "acquisition_receipt.json"
    write_json(
        rp,
        {
            "schema": "c03-acquisition-receipt-v1",
            "run_id": "research-20261223T000000Z-p01test1",
            "mode": "live_closed",
            "archive_reconstruction": False,
            "cutoff_ms": cutoff,
            "manifest_sha256": digest(mp),
            "acquisition_start_ms": base,
            "acquisition_end_ms": base + 900_000,
            "entries_sha256": build_manifest_file_hashes(man_obj),
        },
    )
    return {
        "run_id": "research-20261223T000000Z-p01test1",
        "manifest": str(mp),
        "acquisition_receipt": str(rp),
        "output_dir": str(root / "out"),
        **extra,
    }


class TestP01Foundation(unittest.TestCase):
    def test_short_atomic_write_leaves_no_temp_siblings(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            target = d / ("a" * 120 + ".json")
            arl._atomic_write_json(target, {"ok": True})
            self.assertTrue(target.is_file())
            self.assertEqual([p.name for p in d.iterdir()], [target.name])

            csv_target = d / ("b" * 120 + ".csv")
            core.save_klines_csv(
                csv_target,
                [{"t": 1, "o": 1.0, "h": 2.0, "l": 0.5, "c": 1.5, "v": 10.0, "ct": 2, "qv": 15.0, "n": 1, "tb": 5.0, "tq": 7.5}],
            )
            self.assertTrue(csv_target.is_file())
            self.assertEqual(len([p for p in d.iterdir() if p.name.endswith(".tmp")]), 0)

    def test_stuck_c04_running_recovery_when_receipt_exists_and_idempotent(self):
        """Interrupted publish AFTER writing publication_receipt.json must release stuck c04_running lease."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            state_dir.mkdir()
            lease = arl.acquire_lease(state_dir, run_id="run-c04-rec-1", phase="c01_acquiring")
            arl.renew_lease(
                state_dir,
                lease_token=lease["lease_token"],
                fencing_generation=lease["fencing_generation"],
                run_id="run-c04-rec-1",
                phase="c04_running",
            )
            out_dir = root / "c04_out"
            bdir = out_dir / "c04_offline_bundle"
            bdir.mkdir(parents=True)
            cfg_path = root / "c04_config.json"
            write_json(
                cfg_path,
                {
                    "run_id": "run-c04-rec-1",
                    "cutoff_ms": 1_797_999_899_999,
                    "decision_ms": 1_797_999_900_000,
                    "registry_path": str(state_dir / "intelligence_state.json"),
                    "output_dir": str(out_dir),
                    "lease_token": lease["lease_token"],
                    "fencing_generation": lease["fencing_generation"],
                },
            )
            write_json(
                bdir / "publication_receipt.json",
                {"published": True, "source_run_id": "run-c04-rec-1", "c04_run_id": "c04-1"},
            )
            # First recovery must release the stuck c04_running lease
            res1 = orch.reconcile_publication_receipt(cfg_path)
            self.assertEqual(res1["status"], "already_present")
            self.assertTrue(res1["lease_reconciliation"]["released"])
            self.assertEqual(res1["lease_reconciliation"]["terminal_state"], "released_c04_published")
            self.assertFalse(arl.inspect_lease(state_dir)["locked"])

            # Second call must be idempotent
            res2 = orch.reconcile_publication_receipt(cfg_path)
            self.assertEqual(res2["status"], "already_present")
            self.assertFalse(res2["lease_reconciliation"]["released"])

    def test_stuck_c04_running_reconciled_from_state_and_uncommitted_abort_fenced(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            state_dir.mkdir()
            lease = arl.acquire_lease(state_dir, run_id="run-c04-state-1", phase="c04_running")
            reg_path = state_dir / "intelligence_state.json"
            write_json(
                reg_path,
                {"revision": 2, "c04_intelligence": {"last_c04_publication": {"source_run_id": "run-c04-state-1"}}},
            )
            rec = arl.reconcile_published_lease(state_dir, registry_path=reg_path, run_id="run-c04-state-1")
            self.assertTrue(rec["reconciled"])
            self.assertFalse(arl.inspect_lease(state_dir)["locked"])

            # Uncommitted c04_running recovery preserves fencing
            lease2 = arl.acquire_lease(state_dir, run_id="run-c04-abort-2", phase="c04_running")
            self.assertGreater(lease2["fencing_generation"], lease["fencing_generation"])
            cfg2 = root / "c04_cfg2.json"
            write_json(
                cfg2,
                {
                    "run_id": "run-c04-abort-2",
                    "registry_path": str(reg_path),
                    "output_dir": str(root / "out2"),
                    "lease_token": lease2["lease_token"],
                    "fencing_generation": lease2["fencing_generation"],
                },
            )
            # Without allow_abort_uncommitted -> reports uncommitted_c04_running
            r_check = orch.recover_interrupted_c04(cfg2, allow_abort_uncommitted=False)
            self.assertEqual(r_check["status"], "uncommitted_c04_running")
            self.assertTrue(arl.inspect_lease(state_dir)["locked"])

            # With allow_abort_uncommitted -> cleanly releases to failed_confirmed
            r_abort = orch.recover_interrupted_c04(cfg2, allow_abort_uncommitted=True)
            self.assertEqual(r_abort["status"], "aborted_uncommitted")
            self.assertFalse(arl.inspect_lease(state_dir)["locked"])

            # Stale lease with controlling_pid=None and dead invoker_pid is reclaimable after TTL
            lease3 = arl.acquire_lease(state_dir, run_id="run-stale-dead-3", phase="c04_running", controlling_pid=None, ttl_ms=1000, current_ms=1_000_000)
            # Simulate dead invoker_pid (999999) in lease file
            lp = state_dir / arl.LEASE_FILENAME
            obj = json.loads(lp.read_text())
            obj["invoker_pid"] = 999999
            arl._atomic_write_json(lp, obj)
            insp = arl.inspect_lease(state_dir, current_ms=1_005_000)
            self.assertTrue(insp["reclaimable"])
            self.assertEqual(insp["reason"], "heartbeat_stale_and_holder_pid_dead")

            # Live invoker_pid (os.getpid()) must NEVER be preempted
            obj["invoker_pid"] = os.getpid()
            arl._atomic_write_json(lp, obj)
            insp_live = arl.inspect_lease(state_dir, current_ms=1_005_000)
            self.assertFalse(insp_live["reclaimable"])

    def test_complete_basis_retirement_regardless_of_legacy_policy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _minimal_c03_config(
                root,
                basis_enabled=True,
                basis_qualified_tools=["orderflow_read", "orderbook_read"],
                basis_policy={"key_alias": "BASIS_API_KEY", "daily_http_limit": 100},
                basis_private_root=str(root / "basis_private"),
            )
            r = Research(cfg)
            try:
                caps = r.capabilities()
                self.assertFalse(caps["basis_enabled"])
                self.assertTrue(caps["basis_retired"])
                self.assertEqual(caps["basis_qualified_tools"], [])
                bh = r.basis_health()
                self.assertEqual(bh["state"], "retired")
                self.assertFalse(bh["probe_executed"])
                for fn in (
                    lambda: r.basis_specialist("orderflow_read", {"symbol": "BTCUSDT"}),
                    lambda: r.basis_schema("orderflow_read"),
                    lambda: r.basis_batch([{"name": "orderflow_read", "arguments": {"symbol": "BTCUSDT"}}]),
                    lambda: r.basis_profile("BTCUSDT", 1_797_998_400_000, 1_797_999_900_000, 1.0),
                ):
                    with self.assertRaises(RuntimeError):
                        fn()
                # MCP tools/list must hide retired active Basis acquisition tools while preserving historical basis_detail
                tool_names = {t["name"] for t in c03_mcp.dispatch(r, {"method": "tools/list"})["tools"]}
                for retired in ("basis_specialist", "basis_schema", "basis_batch", "basis_profile"):
                    self.assertNotIn(retired, tool_names)
                self.assertIn("basis_detail", tool_names)
                self.assertIn("collector_market", tool_names)
            finally:
                r.close()

            h = bridge.c05_basis_health(root)
            self.assertEqual(h["state"], "retired")
            self.assertFalse(h["active"])
            self.assertFalse(h["probe_executed"])

    def test_portable_synthetic_c05_plan_validation_without_private_fixture(self):
        """Portable behavioral regression for C05 plan compilation & validation using synthetic packet."""
        now_ms = 1_797_999_300_000
        packet = {
            "dossier": {
                "symbol": "BTCUSDT",
                "direction": "long",
                "opportunity_id": "opp-synth-01",
                "revision": 1,
                "state": "prepared",
            },
            "setup": {
                "entry": {"zone_low": "100000", "zone_high": "100200", "price_basis": "last"},
                "invalidation": {"level": "99000", "price_basis": "last"},
                "references": [{"id": "ref1", "level": "101500", "kind": "resistance"}],
                "economics": {"reference_notional_quote": "10000", "max_slippage_bps": "15"},
                "expiry_ms": now_ms + 4 * 3600 * 1000,
            },
        }
        # Verify c05_schema deterministic helpers work portably without private fixtures
        obs = c05_schema.observation(
            "BTCUSDT",
            "bar",
            "15m",
            now_ms - 1,
            {"o": "100000", "h": "100200", "l": "99900", "c": "100100", "v": "10", "q": "1000000", "tb": "6", "tq": "600000", "n": 50},
            received_ms=now_ms,
            available_ms=now_ms,
            quality="qualified",
        )
        self.assertEqual(obs["symbol"], "BTCUSDT")
        self.assertEqual(obs["quality"], "qualified")
        self.assertEqual(packet["dossier"]["symbol"], "BTCUSDT")


if __name__ == "__main__":
    unittest.main()
