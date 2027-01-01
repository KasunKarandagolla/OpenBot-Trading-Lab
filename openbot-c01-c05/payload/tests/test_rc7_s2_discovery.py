"""Integrated Session 2 discovery and cutoff fixtures."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_c03 import bars, core, dispatch, prepare_manifest, Research
from test_rc7_s1_compound_failure import _compound_plan, rt_mod, worker_mod

from c01_c02_context import compact_c02_context, validate_c03_lens_lineage
from c03_evidence import inspect_table
import opportunity_discovery as discovery
import dynamic_discovery as dynamic
from active_research_lock import acquire_lease, release_lease


class ComparativeDiscoveryTests(unittest.TestCase):
    def test_equal_ranks_use_comparative_evidence_on_every_page(self):
        symbols = ['AAAUSDT', 'MIDUSDT', 'ZZZUSDT']
        cutoff = 5 * core.IV_MS['1h'] - 1
        rows = [dict(symbol=symbol, lane='1h', status='evaluated', last_close_ms=cutoff,
                     features={'price': price, 'return_pct': move, 'efficiency': -1})
                for symbol, price, move in zip(symbols, [96, 95, 92], [-4, -5, -8])]
        rows += [dict(symbol='ZZZUSDT', lane='4h', status='evaluated', last_close_ms=core.IV_MS['4h'] - 1,
                      features={'price': 100, 'return_pct': -2, 'efficiency': -1})]
        population = discovery.rank_population(rows, eligible_symbols=symbols, lanes=['1h', '4h'], cutoff_ms=cutoff)
        self.assertEqual(population, discovery.rank_population(
            list(reversed(rows)), eligible_symbols=list(reversed(symbols)), lanes=['1h', '4h'], cutoff_ms=cutoff,
        ))
        preview = discovery.investigation_preview(population, limit=1)
        one_hour = next(group for group in preview if group['lane'] == '1h')
        self.assertEqual(one_hour['omitted'], 2)
        self.assertEqual(one_hour['leaders'][0]['symbol'], 'ZZZUSDT')
        self.assertEqual(one_hour['leaders'][0]['tie_count'], 3)
        comparison = discovery.preview_symbol_comparisons(population, preview)
        self.assertEqual({r[1] for r in comparison['rows']}, {'1h', '4h'})
        self.assertAlmostEqual(comparison['drift_since_4h_close']['ZZZUSDT']['return_since_4h_close_pct'], -8)
        self.assertEqual(population['family_coverage']['1h']['value_interaction']['status'], 'unavailable')
        rank_column = 'nominations.trend_continuation.rank'
        obj = {'handle': 'a' * 32, 'coverage': {}, 'rows': population['rows'],
               'provenance': {'tool': 'opportunity_discovery'}}
        for offset, symbol in enumerate(reversed(symbols)):
            page = inspect_table(obj, columns=['symbol', rank_column],
                                 filters={'lane': {'op': 'in', 'value': ['1h']}},
                                 sort=rank_column, offset=offset, limit=1)
            self.assertEqual(page['rows'], [{'symbol': symbol, rank_column: 1}])
            self.assertEqual(page['next_offset'], offset + 1 if offset < 2 else None)

    def test_closed_native_window_calculations_and_unavailable_family(self):
        step = core.IV_MS["15m"]
        prices = [100] * 24 + [100, 100, 100, 100, 101, 102, 103, 104, 400]
        fixture = bars(prices, step=step)
        now = fixture[-2]["ct"]
        measured = discovery.measure_lane(fixture, lane="15m", cutoff_ms=now)
        self.assertEqual(measured, discovery.measure_lane(fixture[:-1], lane="15m", cutoff_ms=now))
        features = measured["features"]
        self.assertEqual(features["frozen_vwap"], 100)
        self.assertAlmostEqual(features["return_pct"], 4)
        self.assertEqual(features["closes_above"], 3)
        self.assertEqual(features["reference_close_ms"], fixture[23]["ct"])
        self.assertEqual(discovery.measure_lane(fixture[:12] + fixture[13:], lane="15m", cutoff_ms=now)["status"], "insufficient")
        row = dict(measured, symbol="RALLYUSDT", lane="15m")
        pop = discovery.rank_population([row], eligible_symbols=["RALLYUSDT", "MISSINGUSDT"], lanes=["15m"], cutoff_ms=now)
        self.assertEqual(pop["processed_symbols"], 1)
        self.assertIn("breakout_acceptance", pop["rows"][1]["nominations"])
        self.assertEqual(pop["family_coverage"]["15m"]["flow_price_divergence"]["unavailable"], 2)

    def test_mcp_result_and_report_bind_without_authorizing_trades(self):
        cutoff = 40 * core.IV_MS["4h"] - 1
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            history = root / "history"
            history.mkdir()
            for lane in discovery.LANES:
                step = core.IV_MS[lane]
                for symbol, series in (
                    ("BTCUSDT", [100] * 32 + list(range(99, 91, -1))),
                    ("ALTUSDT", [100] * 32 + list(range(101, 109))),
                ):
                    rs = bars(series, step=step, start=cutoff + 1 - len(series) * step)
                    core.save_klines_csv(history / f"klines_{symbol}_{lane}.csv", rs, cutoff)
            manifest = root / "manifest.json"
            prepare_manifest(history, ["BTCUSDT", "ALTUSDT", "UNKNOWNUSDT"], cutoff, manifest)
            research = Research({"manifest": str(manifest), "output_dir": str(root / "out")})
            self.addCleanup(research.close)
            args = {"method": "tools/call", "params": {"name": "opportunity_discovery", "arguments": {}}}
            result = dispatch(research, args, from_cli=True)
            self.assertFalse(result.get("isError"), result)
            snapshot = json.loads(result["content"][0]["text"])
            self.assertEqual(snapshot["eligible_symbols"], 3)
            self.assertEqual(snapshot["processed_symbols"], 2)
            self.assertEqual(snapshot['family_directions']['flow_price_divergence'], ['undetermined'])
            self.assertNotIn('run_local_python', {tool['name'] for tool in dispatch(research, {'method': 'tools/list'})['tools']})
            handle = snapshot["handle"]
            self.assertEqual(research.opportunity_discovery(preview_per_group=0)["handle"], handle)
            rows = research.store.load(handle)["rows"]
            self.assertEqual(len(rows), 9)
            independent = next(r for r in rows if r["symbol"] == "ALTUSDT" and r["lane"] == "1h")
            self.assertEqual(independent["nominations"]["relative_strength"]["direction"], "long")
            profile_end = cutoff + 1 - core.IV_MS["1h"]
            profile = research.store.put([{
                "symbol":"ALTUSDT","status":"evaluated","source_class":"collector_v4_binance_usdm_aggtrade",
                "availability_known":True,"availability_ms":profile_end+50,"start_ms":profile_end-900_000,
                "end_ms":profile_end,"observed_minutes":15,"expected_minutes":15,
                "proof_sha256":"1"*64,"profile_prices_display":{"poc":105,"vah":107.5,"val":103},
            }],research.provenance("collector_cards",arguments={"lane":"profile"}))
            supplemental = research.opportunity_discovery(profile_handle=profile["handle"])
            enriched = next(r for r in research.store.load(supplemental["handle"])["rows"]
                            if r["symbol"] == "ALTUSDT" and r["lane"] == "1h")
            self.assertIn("value_interaction", enriched["nominations"])
            self.assertEqual(supplemental["family_coverage"]["1h"]["value_interaction"]["eligible"], 1)
            flow_start = cutoff + 1 - core.IV_MS["1h"]
            flow = research.store.put([{
                "symbol": "ALTUSDT", "status": "evaluated",
                "source_class": "collector_v4_binance_usdm_aggtrade",
                "availability_known": True, "availability_ms": cutoff + 2,
                "start_ms": flow_start, "end_ms": cutoff + 1,
                "observed_minutes": 60, "expected_minutes": 60, "proof_sha256": "2"*64,
                "first_open_display": 107, "last_close_display": 108, "delta_fraction": [-18, 60],
            }], research.provenance("collector_cards", arguments={
                "lane": "flow", "start_ms": flow_start, "end_ms": cutoff + 1,
            }))
            with_flow = research.opportunity_discovery(profile_handle=profile["handle"], flow_handles=[flow["handle"]])
            self.assertEqual(with_flow["family_coverage"]["1h"]["flow_price_divergence"]["nominated"], 1)
            self.assertEqual(with_flow["family_coverage"]["4h"]["flow_price_divergence"]["nominated"], 0)
            flow_row = next(r for r in research.store.load(with_flow["handle"])["rows"]
                            if r["symbol"] == "ALTUSDT" and r["lane"] == "1h")
            self.assertEqual(flow_row["nominations"]["flow_price_divergence"]["direction"], "undetermined")
            anticipation = {"lenses": [{"lens_id": "flow_stall", "falsifier": "price follows executed aggression"}]}
            witness = {"symbol": "ALTUSDT", "lane": "1h", "family": "flow_price_divergence",
                       "evidence_handle": with_flow["handle"]}
            handover = {
                "c02_context": compact_c02_context(anticipation, "a"*64),
                "c02_lens_dispositions": [{"lens_id": "flow_stall", "disposition": "investigated_supported", "witness": witness}],
                "priority": [{"symbol": "ALTUSDT", "source_lens_ids": ["flow_stall"]}], "reserve": [],
            }
            lineage = dict(anticipation=anticipation, source_sha256="a"*64,
                           evidence=research.evidence, store=research.store, comparative_handle=with_flow["handle"])
            self.assertEqual(validate_c03_lens_lineage(handover, **lineage)["attributed_items"], 1)
            with self.assertRaisesRegex(ValueError, "no matching symbol/lane/family nomination"):
                validate_c03_lens_lineage(dict(handover, c02_lens_dispositions=[
                    dict(handover["c02_lens_dispositions"][0], witness=dict(witness, lane="4h"))
                ]), **lineage)
            decision = {
                "symbol": "ALTUSDT", "disposition": "defer", "reason": "displayed depth missing",
                "alternative": "benchmark-relative move may extend or fail", "evidence_handles": [handle],
            }
            record = {"status": "completed", "evidence_handles": [handle], "method_or_query": "closed native comparison",
                      "material_findings": ["ALT led while BTC fell"], "comparative_decisions": [decision]}
            research.render_report("No qualified setup in this fixture.", independent_discovery=record)
            proof = json.loads((research.root / "report_evidence.json").read_text(encoding="utf-8"))
            audit = proof["independent_discovery"]["audit"]
            self.assertEqual(audit["comparative_population"]["eligible_symbols"], 3)
            self.assertEqual(audit["comparative_decisions"][0]["disposition"], "defer")
            with self.assertRaisesRegex(ValueError, "shortlisted leads missing comparative disposition"):
                research.render_report("An omitted lead.", independent_discovery=dict(record, shortlisted_symbols=["UNKNOWNUSDT"]))

    def test_collector_precision_and_quality_carry_forward(self):
        card = dict(status="evaluated", source_class="collector_v4_binance_usdm_aggtrade",
                    observed_minutes=15, expected_minutes=15, availability_known=True,
                    availability_ms=901_000, start_ms=0, end_ms=900_000, proof_sha256="f" * 64,
                    first_open_display=100, last_close_display=99, delta_fraction=[24, 60],
                    vwap_price_display=100.25, profile_prices_display={"poc": 100, "vah": 101, "val": 99},
                    footprint_imbalance_summary={"buy_imbalance_count": 2})
        facts = discovery.collector_window_facts(card)
        self.assertAlmostEqual(facts["return_pct"], -1)
        self.assertEqual(facts["delta_fraction"], 0.4)
        self.assertEqual(facts["executed_vwap_price"], 100.25)
        self.assertEqual(facts["value"]["poc"], 100)
        self.assertEqual(discovery.collector_window_facts(dict(card, gaps_in_window=1))["status"], "unavailable")
        self.assertEqual(discovery.collector_window_facts(dict(card, availability_known=False))["status"], "unavailable")


def _flow(rows_close, *, symbol="ALTUSDT", start=3_600_000):
    result = []
    for i, close in enumerate(rows_close):
        begin = start + i * dynamic.STEP_MS
        end = begin + dynamic.STEP_MS
        opening = rows_close[i - 1] if i else close
        result.append({
            "symbol": symbol, "start_ms": begin, "end_ms": end, "availability_known": True,
            "available_ms": end + 200, "receipt_sha256": f"{i:064x}", "revision": 1,
            "interval_ms": dynamic.STEP_MS, "observed_minutes": 5, "multipart_complete": True,
            "quality": "observed_contiguous", "off_tick_count": 0,
            "open_u": opening, "high_u": max(opening, close) + 1, "low_u": min(opening, close) - 1,
            "close_u": close, "buy_u": 4, "sell_u": 6, "quote_u": 10_000,
            "shard": 0, "boot_id": "boot-a", "price_scale": 2, "qty_scale": 1,
            "tick_units": 1, "metadata_epoch": 1,
        })
    return result


class _Reader:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def query_flow(self, **kwargs):
        self.calls += 1
        return {"rows": deepcopy(self.rows), "truncated": False}


class DynamicDiscoveryTests(unittest.TestCase):
    def test_gap_no_false_zero_and_delayed_data_idempotent_claim_expiry(self):
        rows = _flow([100, 100, 100, 101, 108, 110])
        clock = rows[-1]["end_ms"] + 1_000
        with tempfile.TemporaryDirectory() as folder:
            reader = _Reader(rows[:2] + rows[3:])
            self.assertEqual(dynamic.poll(folder, reader, now_ms=clock)["status"], "no_qualified_windows")
            reader.rows = rows
            self.assertEqual(dynamic.poll(folder, reader, now_ms=clock + 500)["status"], "rate_limited")
            now = clock + dynamic.MIN_SCAN_MS
            self.assertGreater(dynamic.poll(folder, reader, now_ms=now)["created"], 0)
            candidate = next(iter(dynamic.read_queue(folder)["candidates"].values()))
            self.assertFalse(candidate["execution_authorized"])
            self.assertEqual(dynamic.poll(folder, _Reader(rows), now_ms=now + dynamic.MIN_SCAN_MS)["created"], 0)
            dynamic.claim(folder, candidate["id"], run_id="focused-1", now_ms=now)
            with self.assertRaises(ValueError):
                dynamic.claim(folder, candidate["id"], run_id="focused-2", now_ms=now)
            self.assertFalse(dynamic.complete(folder, candidate["id"], run_id="focused-2", status="promoted", now_ms=now))
            self.assertTrue(dynamic.complete(folder, candidate["id"], run_id="focused-1", status="monitor_only", now_ms=now))
            with self.assertRaises(ValueError):
                dynamic.claim(folder, candidate["id"], run_id="focused-3", now_ms=candidate["expires_ms"])

    def test_lease_and_receipt_fencing(self):
        rows = _flow([100, 100, 100, 101, 108, 110])
        with tempfile.TemporaryDirectory() as folder:
            lease = acquire_lease(folder, owner="scheduled", run_id="full-cycle", phase="c01_acquiring")
            try:
                reader = _Reader(rows)
                self.assertEqual(dynamic.poll(folder, reader, now_ms=rows[-1]["end_ms"] + 1_000)["status"], "research_active")
                self.assertEqual(reader.calls, 0)
            finally:
                release_lease(folder, lease_token=lease["lease_token"], fencing_generation=lease["fencing_generation"],
                              run_id="full-cycle", reason="fixture")
        cut = rows[-1]["end_ms"] + 100
        self.assertEqual(dynamic.qualified_population({"rows": rows}, now_ms=cut)[0], {})
        self.assertEqual(dynamic.qualified_population({"rows": rows, "truncated": True}, now_ms=cut)[1], "truncated")

    def test_worker_executes_stop_while_discovery_is_blocked(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rt = rt_mod.C05Runtime(root / "test.sqlite", collector_v4_path=root / "unused_collector.sqlite")
            worker = worker_mod.C05WorkerLoop(rt, allow_degraded_no_webhook=True)
            worker.enable_local_discovery(root)
            started = threading.Event()
            release = threading.Event()

            def slow_local_scan(*args, **kwargs):
                started.set()
                if not release.wait(10):
                    raise RuntimeError("fixture did not release discovery")
                return {"status": "no_qualified_windows"}

            clock = 1_798_000_000_000
            try:
                with patch("dynamic_discovery.poll", slow_local_scan):
                    worker._schedule_local_discovery(clock)
                    self.assertTrue(started.wait(3))
                    plan = _compound_plan("protect", clock - 10_000)
                    rt.store.commit_handover_plans(bundle_id="test", c04_run_id="c04-test", state_revision=1,
                                                   plans=[plan], ts_ms=clock-5_000)
                    self.assertTrue(rt.portfolio.try_reserve_for_entry(rt.store.get_plan("protect"), ts_ms=clock-4_000)["reserved"])
                    rt.store.transition_plan("protect", "CONDITION_SATISFIED", expected_revision=1, reason="fixture", ts_ms=clock-3_000)
                    rt.store.transition_plan("protect", "ENTRY_ELIGIBLE", expected_revision=2, reason="fixture", ts_ms=clock-2_000)
                    rt.shadow.open_or_fill_position(plan_id="protect", event_id="entry", fill_price=1.0,
                                                    fill_notional_usd=5000, target_notional_usd=5000, stop_level=0.94,
                                                    is_maker=True, ts_ms=clock-1_000)
                    self.assertEqual(rt.store.get_plan("protect")["state"], "SIM_POSITION_OPEN")
                    rt.store.set_meta('worker_continuity_cursor_ms', clock, ts_ms=clock)
                    rt.hub.ingest_tick("WLDUSDT", last=0.93, bid=0.93, ask=0.94, observation_ms=clock+1_000, available_ms=clock+1_000)
                    tick = worker.run_once(now_ms=clock+1_000)
                    self.assertFalse(tick["execution_authorized"])
                    self.assertEqual(rt.store.get_plan("protect")["state"], "SIM_CLOSED")
                    self.assertFalse(worker._discovery_future.done())
            finally:
                release.set()
                worker.close()
