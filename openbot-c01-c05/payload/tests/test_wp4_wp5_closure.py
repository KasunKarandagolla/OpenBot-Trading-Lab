"""Focused regression and deterministic sealed-fixture tests for WP4 (OI) & WP5 (Python integrity)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / "runtime"
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import analytical_microstructure as am
import c03_acquisition as acq
import c03_research
import c04_workspace
import c05_runtime
import collector_v4 as v4
import comp01_core as core
import oi_cache as oic
import opportunity_discovery as discovery
import shared_evidence as se
from test_collector_v4_adapter import _create_v4_db
from test_p01_foundation import _minimal_c03_config
from test_p03_c04_live_evidence import CUTOFF, DECISION, _make_case


def _rust_canonical_va(levels: list[tuple[int, int, int, int]], percent: int = 70) -> dict[str, int]:
    """Exact mirror of collector-v4/src/lib.rs:971-1015."""
    bins = [(p, b + s) for p, b, s, _ in levels if b + s > 0]
    total = sum(vol for _, vol in bins)
    poc = 0
    for i in range(1, len(bins)):
        if bins[i][1] > bins[poc][1]:
            poc = i
    goal = (total * percent + 99) // 100
    lo = hi = poc
    captured = bins[poc][1]
    while captured < goal:
        left = bins[lo - 1][1] if lo > 0 else None
        right = bins[hi + 1][1] if hi + 1 < len(bins) else None
        if left is not None and (right is None or left >= right):
            lo -= 1
            captured += left
        elif right is not None:
            hi += 1
            captured += right
        else:
            break
    return {"poc": bins[poc][0], "val": bins[lo][0], "vah": bins[hi][0], "captured": captured, "total": total}


class TestWP5IntegrityFixes(unittest.TestCase):
    def test_f08_4h_profile_availability_after_bar_start_and_explicit_reasons(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _minimal_c03_config(root)
            r = c03_research.Research(cfg)
            try:
                step_4h = core.IV_MS["4h"]
                end_4h = ((r.cutoff + 1) // step_4h) * step_4h
                bar_start_4h = end_4h - step_4h
                prof_end = bar_start_4h - 900_000
                prof_start = prof_end - 900_000
                # Simulate realistic live delayed ingest: sealed/ingested 25m AFTER bar_start,
                # still strictly BEFORE decision_ms (r.cutoff + 60_000)!
                delayed_avail = bar_start_4h + 25 * 60_000
                self.assertLess(delayed_avail, int(time.time() * 1000) + 10_000_000)

                def make_card(sym, *, avail_ms=delayed_avail, pub_ms=None, val=99.0, vah=101.0, poc=100.0):
                    return {
                        "symbol": sym,
                        "status": "evaluated",
                        "source_class": "collector_v4_binance_usdm_aggtrade",
                        "quality": "observed_contiguous_not_reconciled",
                        "start_ms": prof_start,
                        "end_ms": prof_end,
                        "observed_minutes": 15,
                        "expected_minutes": 15,
                        "availability_known": True,
                        "availability_ms": avail_ms,
                        "source_publication_ms": pub_ms if pub_ms is not None else prof_end + 30_000,
                        "receipt_ms": avail_ms,
                        "retrieved_ms": avail_ms,
                        "proof_sha256": hashlib.sha256(sym.encode()).hexdigest(),
                        "profile_prices_display": {"poc": poc, "val": val, "vah": vah},
                    }

                r.collector_db = "fixture"
                # Pick 4 distinct symbols in scope
                syms = list(r.evidence.symbols)
                # Ensure we test valid delayed, degenerate VA, future publication, missing bounds
                now_ms = int(time.time() * 1000)
                future_pub = now_ms + 3_600_000
                card_ok = make_card("BTCUSDT", avail_ms=min(delayed_avail, now_ms - 1000), pub_ms=prof_end + 30_000)
                card_degen = make_card("ETHUSDT", avail_ms=min(delayed_avail, now_ms - 1000), val=100.0, vah=100.0)
                # Set cutoff-based live_closed replay using controlled time.time
                fixed_decision = bar_start_4h + 60 * 60_000
                card_ok["availability_ms"] = bar_start_4h + 25 * 60_000
                card_ok["receipt_ms"] = card_ok["availability_ms"]
                card_ok["retrieved_ms"] = card_ok["availability_ms"]
                card_degen["availability_ms"] = bar_start_4h + 25 * 60_000
                card_degen["receipt_ms"] = card_degen["availability_ms"]
                card_degen["retrieved_ms"] = card_degen["availability_ms"]
                card_future = make_card("FUTUSDT", avail_ms=bar_start_4h + 25 * 60_000, pub_ms=fixed_decision + 60_000)
                card_missing = make_card("MISUSDT", avail_ms=bar_start_4h + 25 * 60_000, val=None, vah=None)

                # Test helper through opportunity_discovery with mocked collector_cards / collector_market
                r.evidence.symbols = ["BTCUSDT", "ETHUSDT"]
                def fake_market(s, e, scope):
                    return r.store.put([], r.provenance("collector_market", arguments={"lane": "flow", "start_ms": s, "end_ms": e}))
                def fake_cards(scope, lane, s, e):
                    rows = [card_ok, card_degen] if (e - s == 900_000 and e == prof_end) else []
                    return r.store.put(rows, r.provenance("collector_cards", arguments={"lane": lane, "start_ms": s, "end_ms": e}))

                with mock.patch.object(r, "collector_market", side_effect=fake_market), \
                     mock.patch.object(r, "collector_cards", side_effect=fake_cards), \
                     mock.patch("c03_research.time.time", return_value=fixed_decision / 1000.0):
                    # Give price rows for BTCUSDT & ETHUSDT aligned to 4h close
                    base_4h = end_4h - 40 * step_4h
                    p_bars = [
                        {"t": base_4h + i * step_4h, "o": 100.0, "h": 102.0, "l": 98.0, "c": 101.0,
                         "v": 10.0, "ct": base_4h + (i + 1) * step_4h - 1, "qv": 1000.0, "n": 10, "tb": 5.0, "tq": 500.0}
                        for i in range(40)
                    ]
                    def fake_get(sym, lane):
                        if lane == "4h":
                            return {"status": "evaluated", "last_close_ms": p_bars[-1]["ct"], "available_ms": fixed_decision - 100, "sha256": "0" * 64, "rows": p_bars}
                        return {"status": "unavailable", "reason": "no_lane"}
                    with mock.patch.object(r, "get", side_effect=fake_get):
                        out = r.opportunity_discovery(preview_per_group=1)
                        rows = {(x["symbol"], x["lane"]): x for x in r.store.load(out["handle"])["rows"]}
                        # Delayed-but-causal 4H profile MUST qualify (F-08 fix!)
                        self.assertEqual(rows[("BTCUSDT", "4h")]["profile_evidence"]["input_status"], "qualified")
                        # Degenerate VA MUST preserve explicit non-None reason!
                        eth_pe = rows[("ETHUSDT", "4h")]["profile_evidence"]
                        self.assertEqual(eth_pe["input_status"], "unavailable")
                        self.assertEqual(eth_pe["reason"], "degenerate_va_bounds")
                # Negative control: publication_ms > eff_as_of_ms MUST be rejected with explicit non-None reason!
                r._opportunity_scan = None
                r._opportunity_advanced_inputs = None
                card_future_btc = dict(card_future, symbol="BTCUSDT")
                card_missing_eth = dict(card_missing, symbol="ETHUSDT")
                def fake_cards_neg(scope, lane, s, e):
                    rows = [card_future_btc, card_missing_eth] if (e - s == 900_000 and e == prof_end) else []
                    return r.store.put(rows, r.provenance("collector_cards", arguments={"lane": lane, "start_ms": s, "end_ms": e}))
                with mock.patch.object(r, "collector_market", side_effect=fake_market), \
                     mock.patch.object(r, "collector_cards", side_effect=fake_cards_neg), \
                     mock.patch("c03_research.time.time", return_value=fixed_decision / 1000.0):
                    with mock.patch.object(r, "get", side_effect=fake_get):
                        out2 = r.opportunity_discovery(preview_per_group=1)
                        rows2 = {(x["symbol"], x["lane"]): x for x in r.store.load(out2["handle"])["rows"]}
                        self.assertNotEqual(rows2[("BTCUSDT", "4h")]["profile_evidence"]["input_status"], "qualified")
                        self.assertIsNotNone(rows2[("BTCUSDT", "4h")]["profile_evidence"]["reason"])
                        self.assertEqual(rows2[("ETHUSDT", "4h")]["profile_evidence"]["reason"], "missing_va_bounds")
            finally:
                r.close()

    def test_f11_evicted_host_allows_verified_symbol_and_blocks_missing_or_safety_gaps(self):
        self.assertIn("evicted_host", v4._TRANSPORT_GAP_REASONS)
        for safety_gap in ("expired_local", "corrupt_rejected", "boot_seam"):
            self.assertNotIn(safety_gap, v4._TRANSPORT_GAP_REASONS)
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "collector_v4.sqlite3"
            base = 1_797_998_400_000
            end = base + 900_000
            _create_v4_db(db, now_ms=end + 1_000)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(
                    "INSERT INTO gaps VALUES (0,'flow',?,?,'evicted_host','host_trim',?,0)",
                    (base, end, end + 500),
                )
            reader = v4.open_v4(db)
            btc, eth = reader.summarize_window(
                scope=["BTCUSDT", "ETHUSDT"], lane="flow", start_ms=base, end_ms=end,
                cutoff_ms=end - 1, now_ms=end + 1_000,
            )
            # BTCUSDT has 3/3 verified receipted bars -> qualifies despite shard evicted_host gap!
            self.assertEqual(btc["status"], "evaluated")
            self.assertEqual(btc["gaps_in_window"], 0)
            self.assertEqual(btc["verified_transport_gaps_in_window"], 1)
            # ETHUSDT only has 1/3 bars -> STILL rejected!
            self.assertEqual(eth["status"], "insufficient")
            self.assertIn("unresolved_shard_gaps", eth["partial_reasons"])
            self.assertIn("non_contiguous_windows", eth["partial_reasons"])
            # Negative control: safety gap (expired_local / corrupt_rejected / boot_seam) MUST fail BTCUSDT!
            for sg in ("expired_local", "corrupt_rejected", "boot_seam"):
                with closing(sqlite3.connect(db)) as conn, conn:
                    conn.execute("DELETE FROM gaps")
                    conn.execute("INSERT INTO gaps VALUES (0,'flow',?,?,?,NULL,?,0)", (base, end, sg, end + 500))
                btc_sg = reader.summarize_window(
                    scope=["BTCUSDT"], lane="flow", start_ms=base, end_ms=end,
                    cutoff_ms=end - 1, now_ms=end + 1_000,
                )[0]
                self.assertEqual(btc_sg["status"], "insufficient", sg)
                self.assertIn("unresolved_shard_gaps", btc_sg["partial_reasons"], sg)

    def test_f12_collector_window_facts_preserves_diagnostic_fields(self):
        base_card = {
            "symbol": "BTCUSDT", "status": "evaluated",
            "source_class": "collector_v4_binance_usdm_aggtrade",
            "observed_minutes": 15, "expected_minutes": 15,
            "availability_known": True, "availability_ms": 901_000,
            "start_ms": 0, "end_ms": 900_000, "proof_sha256": "a" * 64,
            "quality": "observed_contiguous_not_reconciled",
            "shard": 1, "partial_reasons": [], "gaps_in_window": 0, "degraded_row_count": 0,
        }
        ok = discovery.collector_window_facts(base_card)
        for k in ("shard", "partial_reasons", "gaps_in_window", "degraded_row_count"):
            self.assertIn(k, ok)
        self.assertEqual(ok["shard"], 1)
        part = discovery.collector_window_facts(dict(
            base_card, quality="partial", partial_reasons=["incomplete_minute_coverage"],
            gaps_in_window=2, degraded_row_count=1,
        ))
        self.assertEqual(part["input_status"], "partial")
        self.assertEqual(part["shard"], 1)
        self.assertEqual(part["partial_reasons"], ["incomplete_minute_coverage"])
        self.assertEqual(part["gaps_in_window"], 2)
        self.assertEqual(part["degraded_row_count"], 1)

    def test_f13_and_f24_c04_now_ms_uniform_and_per_symbol_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            case, _ho, ho_sha = _make_case(root)
            db = root / "collector_v4.sqlite3"
            db.touch()
            past_as_of = DECISION - 3_600_000
            ws = c04_workspace.C04Workspace(
                case, run_id="research-p03-live", cutoff_ms=CUTOFF,
                handover_sha256=ho_sha, decision_ms=DECISION,
                collector_v4_path=db, live_output_dir=root / "c04",
                live_clock=lambda: DECISION - 100,
            )
            seen_now = {}
            def fake_summarize(**kw):
                seen_now[kw["lane"]] = kw.get("now_ms")
                return [
                    {
                        "symbol": "BTCUSDT", "status": "evaluated", "quality": "observed_contiguous_not_reconciled",
                        "lane": kw["lane"], "observation_end_ms": past_as_of - 1000,
                        "availability_ms": past_as_of - 500, "retrieved_ms": past_as_of - 200,
                        "availability_known": True, "source_class": "collector_v4_binance_usdm_aggtrade",
                        "proof_sha256": "1" * 64, "start_ms": kw["start_ms"], "end_ms": kw["end_ms"],
                        "expected_minutes": 15, "observed_minutes": 15,
                    },
                    {
                        "symbol": "ETHUSDT", "status": "insufficient", "quality": "partial",
                        "lane": kw["lane"], "observation_end_ms": past_as_of - 1000,
                        "availability_ms": past_as_of - 500, "retrieved_ms": past_as_of - 200,
                        "availability_known": True, "source_class": "collector_v4_binance_usdm_aggtrade",
                        "proof_sha256": "2" * 64, "start_ms": kw["start_ms"], "end_ms": kw["end_ms"],
                        "expected_minutes": 15, "observed_minutes": 10,
                    },
                ]
            with mock.patch("collector_v4.CollectorV4Reader.summarize_window", side_effect=fake_summarize):
                for lane in ("flow", "profile", "benchmark", "focus"):
                    res = ws.dispatch("live_v4_cards", {
                        "symbols": ["BTCUSDT", "ETHUSDT"], "lane": lane,
                        "start_ms": past_as_of - 900_000, "end_ms": past_as_of,
                        "as_of_ms": past_as_of,
                    })
                    self.assertEqual(seen_now[lane], past_as_of, lane)
                    # Batch remains fail-closed when ETHUSDT is partial,
                    # while per-symbol eligibility isolates BTCUSDT cleanly!
                    self.assertEqual(res["eligibility"], "collector_supporting_only")
                    if lane == "profile":
                        self.assertEqual(res["symbol_eligibility"]["BTCUSDT"], "eligible_authoritative")
                        self.assertEqual(res["symbol_eligibility"]["ETHUSDT"], "collector_supporting_only")
                        self.assertEqual(res["qualified_symbols"], ["BTCUSDT"])
                        self.assertEqual(res["tainted_symbols"], ["ETHUSDT"])
                # Quarantined card MUST NOT pass is_auth!
                with mock.patch("collector_v4.CollectorV4Reader.summarize_window", return_value=[{
                    "symbol": "BTCUSDT", "status": "evaluated", "quality": "quarantined",
                    "lane": "profile", "observation_end_ms": past_as_of - 1000,
                    "availability_ms": past_as_of - 500, "retrieved_ms": past_as_of - 200,
                    "availability_known": True, "start_ms": past_as_of - 900_000, "end_ms": past_as_of,
                }]):
                    qres = ws.dispatch("live_v4_cards", {
                        "symbols": ["BTCUSDT"], "lane": "profile",
                        "start_ms": past_as_of - 900_000, "end_ms": past_as_of, "as_of_ms": past_as_of,
                    })
                    self.assertEqual(qres["eligibility"], "collector_supporting_only")
                    self.assertEqual(qres["symbol_eligibility"]["BTCUSDT"], "collector_supporting_only")

    def test_f14_c05_v4_bar_filter_uses_explicit_allowlist(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "collector_v4.sqlite3"
            db.touch()
            hub = c05_runtime.SharedEvidenceHub(collector_v4_path=db)
            t0 = 1_798_000_000_000
            rows = []
            for idx, (q, ak, mp) in enumerate([
                ("observed_contiguous", True, True),
                ("complete", True, True),
                ("correction", True, True),
                ("verified_zero_trade", True, True),
                ("unknown", True, True),
                ("stale", True, True),
                ("evicted", True, True),
                ("partial", True, True),
                ("missing", True, True),
                ("quarantined", True, True),
                ("complete", False, True),
                ("complete", True, False),
            ]):
                s = t0 + idx * 300_000
                rows.append({
                    "start_ms": s, "end_ms": s + 300_000,
                    "open": "100", "high": "101", "low": "99", "close": "100.5",
                    "buy": "1", "sell": "1", "quote": "200",
                    "quality": q, "availability_known": ak, "multipart_complete": mp,
                })
            with mock.patch("collector_v4.CollectorV4Reader.query_flow", return_value={"rows": rows}):
                out = hub.fetch_gap_bars(["SOLUSDT"], last_seen_ms=t0, now_ms=t0 + 15 * 300_000, lane="5m")
            accepted = [b["quality"] for b in out["SOLUSDT"]]
            self.assertEqual(accepted, ["observed_contiguous", "complete", "correction", "verified_zero_trade"])

    def test_f15_va_exact_rust_parity_and_f24_proof_binds_symbol(self):
        tie = [(99, 20, 0, 1), (100, 40, 0, 1), (101, 20, 0, 1)]
        big = [(99, 1_500_000_000_000_000, 0, 1), (100, 7_000_000_000_000_000, 0, 1), (101, 1_500_000_000_000_001, 0, 1)]
        poc_tie = [(99, 50, 0, 1), (100, 50, 0, 1), (101, 10, 0, 1)]
        for case in (tie, big, poc_tie):
            rust = _rust_canonical_va(case, 70)
            py = v4._compute_profile_summary(case, 0.70)
            self.assertEqual({k: py[k] for k in ("poc", "val", "vah")}, {k: rust[k] for k in ("poc", "val", "vah")})
            self.assertEqual(py["value_area_units"], rust["captured"])
        # Non-70% exact rational check
        rust_80 = _rust_canonical_va(big, 80)
        py_80 = v4._compute_profile_summary(big, 0.80)
        self.assertEqual((py_80["poc"], py_80["val"], py_80["vah"]), (rust_80["poc"], rust_80["val"], rust_80["vah"]))
        # Composite auction parity on symmetric tie & >2^53 volumes
        for case in (tie, big):
            rust = _rust_canonical_va(case, 70)
            lvls = [{"price": float(p), "buy_u": b, "sell_u": s, "count": c} for p, b, s, c in case]
            comp = am.v4_composite_auction([{"start_ms": 0, "end_ms": 900_000, "levels": lvls}])
            cp = comp["composite_profile"]
            self.assertEqual((cp["poc"], cp["val"], cp["vah"]), (float(rust["poc"]), float(rust["val"]), float(rust["vah"])))

        # F-24: proof_sha256 MUST bind symbol so identical lineage across two symbols differs!
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "collector_v4.sqlite3"
            base = 1_797_998_400_000
            end = base + 900_000
            _create_v4_db(db, now_ms=end + 1_000)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("DELETE FROM flow_rows WHERE symbol='ETHUSDT'")
                conn.execute(
                    "INSERT INTO flow_rows SELECT shard, boot_id, 'ETHUSDT', start_ms, part, revision, "
                    "interval_ms, observed_minutes, price_scale, qty_scale, tick_units, order_tick_units, "
                    "open_u, high_u, low_u, close_u, open_ms, close_ms, buy_u, sell_u, quote_u, "
                    "agg_count, first_id, last_id, off_tick_count, metadata_epoch, quality_code, "
                    "verified_zero, first_recv_ms, last_recv_ms FROM flow_rows WHERE symbol='BTCUSDT'"
                )
            btc, eth = v4.open_v4(db).summarize_window(
                scope=["BTCUSDT", "ETHUSDT"], lane="flow", start_ms=base, end_ms=end,
                cutoff_ms=end - 1, now_ms=end + 1_000,
            )
            self.assertEqual(btc["proof_version"], "v2_symbol_bound")
            self.assertEqual(btc["proof_legacy_sha256"], eth["proof_legacy_sha256"])
            self.assertNotEqual(btc["proof_sha256"], eth["proof_sha256"])

    def test_f21_binance_2026_specs_weights_and_timestamp_alignment(self):
        self.assertEqual(acq.BINANCE_VERIFIED_SPECS_2026_12_31["retrieved_date"], "2026-12-31")
        self.assertTrue(acq.BINANCE_VERIFIED_SPECS_2026_12_31["endpoints"]["/futures/data/topLongShortPositionRatio"]["requires_api_key"])
        self.assertTrue(acq.BINANCE_VERIFIED_SPECS_2026_12_31["endpoints"]["/futures/data/openInterestHist"]["omits_zero_trade_periods"])
        self.assertEqual(acq.request_weight("/fapi/v1/exchangeInfo", {}), 1)
        self.assertEqual(acq.request_weight("/futures/data/openInterestHist", {"symbol": "BTCUSDT", "period": "5m"}), 0)
        self.assertEqual(acq.request_weight("/fapi/v1/fundingInfo", {}), 0)
        self.assertEqual(acq.request_weight("/fapi/v1/fundingRate", {"limit": 500}), 0)
        self.assertEqual(acq.request_weight("/fapi/v1/premiumIndex", {}), 10)
        self.assertEqual(acq.request_weight("/fapi/v1/premiumIndex", {"symbol": "BTCUSDT"}), 1)

        # Verify fundingRate limit>200 reserves unit=5 in binance_fapi_funding_5m (100/5m cap)
        reserved_units = []
        tr = acq.PooledPublicTransport(1200)
        orig_reserve = tr.pacers["binance_fapi_funding_5m"].reserve
        def spy_reserve(unit, path=""):
            reserved_units.append((path, unit))
            raise core.BudgetExhausted("spy_stop")
        tr.pacers["binance_fapi_funding_5m"].reserve = spy_reserve
        for lim in (200, 201):
            with self.assertRaises(core.BudgetExhausted):
                tr("/fapi/v1/fundingRate", {"symbol": "BTCUSDT", "limit": lim})
        self.assertEqual(reserved_units, [("/fapi/v1/fundingRate", 1), ("/fapi/v1/fundingRate", 5)])

        # Verify openInterestHist (period-end) vs takerlongshortRatio (period-start) align cleanly
        bar_start = 1_798_687_800_000
        bar_end = bar_start + 300_000
        oi_raw = [{"symbol": "BTCUSDT", "sumOpenInterest": "100", "sumOpenInterestValue": "5000", "timestamp": bar_end}]
        taker_raw = [{"buySellRatio": "1.2", "buyVol": "12", "sellVol": "10", "timestamp": bar_start}]
        oi_n = acq.normalize_futures_data_timestamps(oi_raw, "oi", "5m")
        tk_n = acq.normalize_futures_data_timestamps(taker_raw, "taker_ls", "5m")
        self.assertEqual(oi_n[0]["bar_start_ms"], tk_n[0]["bar_start_ms"])
        self.assertEqual(oi_n[0]["bar_end_ms"], tk_n[0]["bar_end_ms"])
        self.assertNotIn("bar_start_ms", oi_raw[0])  # raw dict untouched


class TestWP4OiCacheAndIntegration(unittest.TestCase):
    def _mk_row(self, sym: str, end_ms: int, oi: str, val: str | None = "100000.00") -> dict:
        row = {"symbol": sym, "sumOpenInterest": oi, "timestamp": end_ms}
        if val is not None:
            row["sumOpenInterestValue"] = val
        return row

    def test_pagination_retention_clamp_outage_recovery_and_empty(self):
        with tempfile.TemporaryDirectory() as td:
            step = oic.PERIOD_MS["15m"]
            now = 1_798_688_000_000
            now = (now // step) * step
            calls = []

            def fake_tx(path, params):
                calls.append(dict(params))
                st = params.get("startTime")
                lim = params["limit"]
                if params["symbol"] == "EMPTYUSDT":
                    return {"status": 200, "headers": {}, "data": [], "req_header_bytes": 170, "resp_header_bytes": 900, "wire_body_bytes": 20, "decoded_body_bytes": 2}
                # Serve 3 synthetic bars starting after st
                first_end = ((st // step) + 1) * step if st else now - 3 * step
                data = []
                for i in range(lim):
                    e = first_end + i * step
                    if e > now:
                        break
                    data.append(self._mk_row(params["symbol"], e, f"{100 + i}.12345678", f"{50000 + i}.00"))
                return {"status": 200, "headers": {}, "data": data, "req_header_bytes": 176, "resp_header_bytes": 905, "wire_body_bytes": 160, "decoded_body_bytes": 320}

            cache = oic.OiCache(Path(td) / "oi.sqlite3", transport=fake_tx, min_interval_s=0.0, clock_ms=lambda: now)
            # 1. Start older than 30d -> MUST clamp to 30d retention boundary!
            res = cache.sync_symbol_history("BTCUSDT", "15m", start_ms=now - 45 * oic.DAY_MS, limit=2, max_pages=2, now_ms=now)
            self.assertTrue(res["clamped_to_30d_retention"])
            self.assertGreaterEqual(calls[0]["startTime"], now - oic.RETENTION_MS)
            self.assertEqual(res["requests"], 2)
            self.assertEqual(res["inserted"], 4)

            # 2. Resume/catch-up starts from last_bar_end_ms + 1
            prev_end = res["last_bar_end_ms"]
            res2 = cache.sync_symbol_history("BTCUSDT", "15m", limit=2, max_pages=1, now_ms=now)
            self.assertEqual(calls[-1]["startTime"], prev_end + 1)
            self.assertEqual(res2["inserted"], 2)

            # 3. Empty/no-new-bar response must NOT fabricate zero OI
            emp = cache.sync_symbol_history("EMPTYUSDT", "15m", now_ms=now)
            self.assertEqual(emp["status"], "empty")
            self.assertEqual(cache.query_history("EMPTYUSDT", "15m", now_ms=now)["status"], "unavailable")

    def test_revision_delisted_429_418_future_stale_and_dedup(self):
        with tempfile.TemporaryDirectory() as td:
            step = oic.PERIOD_MS["5m"]
            now = (1_798_688_100_000 // step) * step
            mode = {"kind": "ok"}
            calls = []
            gate = threading.Event()
            entered = threading.Event()

            def fake_tx(path, params):
                calls.append((path, dict(params)))
                sym = params["symbol"]
                if mode["kind"] == "delisted":
                    return {"status": 400, "headers": {}, "data": {"code": -1121, "msg": "Invalid symbol."}, "req_header_bytes": 170, "resp_header_bytes": 500, "wire_body_bytes": 40, "decoded_body_bytes": 40}
                if mode["kind"] == "429":
                    return {"status": 429, "headers": {"Retry-After": "120"}, "data": {"msg": "Too many"}, "req_header_bytes": 170, "resp_header_bytes": 500, "wire_body_bytes": 30, "decoded_body_bytes": 30}
                if mode["kind"] == "dedup":
                    entered.set()
                    gate.wait(timeout=5)
                return {
                    "status": 200, "headers": {},
                    "data": [self._mk_row(sym, now, "120740.80200001", "6148121637.84000001")],
                    "req_header_bytes": 176, "resp_header_bytes": 905, "wire_body_bytes": 156, "decoded_body_bytes": 172,
                }

            cache = oic.OiCache(Path(td) / "oi.sqlite3", transport=fake_tx, min_interval_s=0.0, clock_ms=lambda: now)
            # Duplicate unchanged vs revised decimal provenance
            s1 = cache.store_hist_rows("BTCUSDT", "5m", [self._mk_row("BTCUSDT", now, "100.00000001", "5000.01")], fetched_ms=now)
            self.assertEqual(s1["inserted"], 1)
            s2 = cache.store_hist_rows("BTCUSDT", "5m", [self._mk_row("BTCUSDT", now, "100.000000010", "5000.010")], fetched_ms=now + 1000)
            self.assertEqual(s2["unchanged"], 1)
            s3 = cache.store_hist_rows("BTCUSDT", "5m", [self._mk_row("BTCUSDT", now, "100.00000002", "5000.02")], fetched_ms=now + 2000)
            self.assertEqual(s3["revised"], 1)
            q = cache.query_history("BTCUSDT", "5m", now_ms=now + 2000)
            self.assertEqual(q["rows"][0]["revision"], 1)
            self.assertEqual(q["rows"][0]["quality"], "revised")
            self.assertEqual(q["rows"][0]["sum_open_interest_dec"], "100.00000002")

            # Future observation rejected!
            fut = cache.store_hist_rows("BTCUSDT", "5m", [self._mk_row("BTCUSDT", now + oic.DEFAULT_FUTURE_SKEW_MS + 1000, "999", "999")], fetched_ms=now)
            self.assertEqual(fut["rejected_future"], 1)

            # Stale detection
            stale_q = cache.query_history("BTCUSDT", "5m", now_ms=now + 10 * step)
            self.assertEqual(stale_q["status"], "stale")
            self.assertTrue(stale_q["is_stale"])

            # Delisted symbol enters backoff (no retry storm)
            mode["kind"] = "delisted"
            d1 = cache.sync_symbol_history("DEADUSDT", "5m", now_ms=now)
            self.assertEqual(d1["status"], "delisted")
            c_before = len(calls)
            d2 = cache.sync_symbol_history("DEADUSDT", "5m", now_ms=now + 60_000)
            self.assertTrue(d2["skipped"])
            self.assertEqual(len(calls), c_before)

            # HTTP 429 honors Retry-After global cooldown (no hot spin)
            mode["kind"] = "429"
            r429 = cache.sync_symbol_history("SOLUSDT", "5m", now_ms=now)
            self.assertEqual(r429["status"], "rate_limited")
            self.assertEqual(r429["retry_after_ms"], 120_000)
            c_before = len(calls)
            r_spin = cache.sync_symbol_history("XRPUSDT", "5m", now_ms=now + 10_000)
            self.assertEqual(r_spin["status"], "rate_limited")
            self.assertEqual(len(calls), c_before)

            # In-flight deduplication across concurrent threads
            cache2 = oic.OiCache(Path(td) / "oi2.sqlite3", transport=fake_tx, min_interval_s=0.0, clock_ms=lambda: now)
            mode["kind"] = "dedup"
            calls.clear()
            out_threads = []
            def worker():
                out_threads.append(cache2.sync_symbol_history("ETHUSDT", "5m", now_ms=now))
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            self.assertTrue(entered.wait(timeout=3))
            t2.start()
            time.sleep(0.05)
            gate.set()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(len(calls), 1)
            self.assertEqual(cache2.inflight_dedup_hits, 1)
            self.assertEqual(len(out_threads), 2)
            self.assertTrue(all(r["status"] == "ok" for r in out_threads))

    def test_budget_exhaustion_point_in_time_and_change_semantics(self):
        with tempfile.TemporaryDirectory() as td:
            step = oic.PERIOD_MS["5m"]
            now = (1_798_688_100_000 // step) * step
            bw = se.DailyBandwidthLedger(Path(td) / "bw.sqlite3", soft_bytes=10_000, hard_bytes=12_000, core_reserve_bytes=2_000)
            # Consume soft budget almost completely so OI reservation fails closed
            bw.record_bytes("native", 9_900, ts_ms=now)

            tx_calls = []
            def fake_tx(path, params):
                tx_calls.append(path)
                return {"status": 200, "headers": {}, "data": [], "req_header_bytes": 170, "resp_header_bytes": 900, "wire_body_bytes": 20, "decoded_body_bytes": 2}

            cache = oic.OiCache(Path(td) / "oi.sqlite3", transport=fake_tx, shared_bandwidth_ledger=bw, min_interval_s=0.0, clock_ms=lambda: now)
            res = cache.sync_symbol_history("BTCUSDT", "5m", now_ms=now)
            self.assertEqual(res["status"], "budget_exhausted")
            self.assertEqual(tx_calls, [])

            # Seed exact bars: base contracts RISE (+10%) while price falls so quote notional DROPS (-20%)!
            base_rows = [
                self._mk_row("BTCUSDT", now - 16 * step, "100", "10000"),
                self._mk_row("BTCUSDT", now - 3 * step, "105", "9500"),
                self._mk_row("BTCUSDT", now - step, "108", "8500"),
                self._mk_row("BTCUSDT", now, "110", "8000"),
            ]
            cache.store_hist_rows("BTCUSDT", "5m", base_rows, fetched_ms=now)
            # Future bar fetched later must NOT leak into earlier as_of_ms!
            cache.store_hist_rows("BTCUSDT", "5m", [self._mk_row("BTCUSDT", now + step, "500", "50000")], fetched_ms=now + step)
            q_pit = cache.query_history("BTCUSDT", "5m", as_of_ms=now, now_ms=now + step)
            self.assertEqual(q_pit["last_bar_end_ms"], now)
            # strict_realtime excludes backfilled rows (older than 2 * period_ms)!
            q_rt = cache.query_history("BTCUSDT", "5m", as_of_ms=now, strict_realtime=True, now_ms=now)
            self.assertEqual(q_rt["row_count"], 2)  # only now-step and now are live_recorded

            chg = oic.compute_oi_changes(q_pit["rows"], period="5m", windows=("5m", "15m", "1h", "4h"))
            self.assertAlmostEqual(chg["windows"]["5m"]["base_units"]["delta_pct"], (110 - 108) / 108 * 100, places=6)
            self.assertLess(chg["windows"]["5m"]["quote_notional"]["delta_pct"], 0.0)
            self.assertAlmostEqual(chg["windows"]["15m"]["base_units"]["delta_pct"], (110 - 105) / 105 * 100, places=6)
            # 1h aligned bar (now - 12*step) is MISSING -> MUST be unavailable, never synthesized!
            self.assertEqual(chg["windows"]["1h"]["status"], "unavailable")
            self.assertEqual(chg["windows"]["1h"]["reason"], "missing_aligned_bar")
            # 4h bar missing too
            self.assertEqual(chg["windows"]["4h"]["status"], "unavailable")

            # Universe coverage distinguishes coverage vs freshness
            cov = cache.universe_coverage(["BTCUSDT", "ETHUSDT"], "5m", now_ms=now)
            self.assertEqual(cov["covered_count"], 1)
            self.assertEqual(cov["fresh_count"], 1)
            self.assertEqual(cov["unavailable_count"], 1)
            cov_stale = cache.universe_coverage(["BTCUSDT", "ETHUSDT"], "5m", now_ms=now + 10 * step)
            self.assertEqual(cov_stale["covered_count"], 1)
            self.assertEqual(cov_stale["fresh_count"], 0)
            self.assertEqual(cov_stale["stale_count"], 1)

    def test_sync_oi_batch_and_c03_c04_c05_readback_with_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            step = oic.PERIOD_MS["15m"]
            now = (1_798_688_000_000 // step) * step
            tx_calls = []

            def fake_tx(path, params):
                tx_calls.append((path, params["symbol"]))
                if path == oic.OI_LIVE_PATH:
                    return {
                        "status": 200, "headers": {},
                        "data": {"symbol": params["symbol"], "openInterest": "123.45", "time": now - 1000},
                        "req_header_bytes": 149, "resp_header_bytes": 990, "wire_body_bytes": 86, "decoded_body_bytes": 69,
                    }
                return {
                    "status": 200, "headers": {},
                    "data": [self._mk_row(params["symbol"], now - step, "100", "50000"), self._mk_row(params["symbol"], now, "102", "51000")],
                    "req_header_bytes": 177, "resp_header_bytes": 905, "wire_body_bytes": 185, "decoded_body_bytes": 343,
                }

            cache = oic.OiCache(root / "oi.sqlite3", transport=fake_tx, min_interval_s=0.0, clock_ms=lambda: now)
            batch = cache.sync_oi_batch(["BTCUSDT", "ETHUSDT", "SOLUSDT"], "15m", max_requests=2, now_ms=now)
            self.assertEqual(batch["attempted_symbols"], 2)
            self.assertEqual(batch["remaining_stale_or_unsynced"], 1)
            self.assertEqual(batch["stopped_reason"], "max_requests_reached")

            # Live snapshot TTL hit vs miss
            l1 = cache.sync_live_snapshot("BTCUSDT", ttl_ms=30_000, now_ms=now)
            l2 = cache.sync_live_snapshot("BTCUSDT", ttl_ms=30_000, now_ms=now + 5_000)
            self.assertFalse(l1["from_cache"])
            self.assertTrue(l2["from_cache"])

            # C03 positioning() reads cache first (0 network!) and falls back + persists on miss
            net_calls = []
            def fake_native(path, params):
                net_calls.append((path, params.get("symbol")))
                if path == "/fapi/v1/openInterest":
                    return {"symbol": params["symbol"], "openInterest": "999.0", "time": now - 500}
                return [self._mk_row(params["symbol"], now - step, "50", "2500"), self._mk_row(params["symbol"], now, "55", "2750")]
            client = core.BoundedClient(fake_native, max_attempts=20)
            hit = acq.positioning(client, "BTCUSDT", "oi", now, limit=2, period="15m", clock_ms=lambda: now, oi_cache=cache)
            self.assertTrue(hit["retrieved_from_cache"])
            self.assertEqual(net_calls, [])
            miss = acq.positioning(client, "XRPUSDT", "oi", now, limit=2, period="15m", clock_ms=lambda: now, oi_cache=cache)
            self.assertFalse(miss["retrieved_from_cache"])
            self.assertEqual(len(net_calls), 1)
            # Persisted into cache -> second call hits cache!
            hit2 = acq.positioning(client, "XRPUSDT", "oi", now, limit=2, period="15m", clock_ms=lambda: now, oi_cache=cache)
            self.assertTrue(hit2["retrieved_from_cache"])
            self.assertEqual(len(net_calls), 1)

            # C04 workspace live_positioning uses oi_cache cleanly
            case, _ho, ho_sha = _make_case(root)
            ws = c04_workspace.C04Workspace(
                case, run_id="research-p03-live", cutoff_ms=CUTOFF, handover_sha256=ho_sha,
                decision_ms=now, native_client=client, live_output_dir=root / "c04_oi",
                live_clock=lambda: now, oi_cache=cache,
            )
            c04_oi = ws.dispatch("live_positioning", {"symbol": "BTCUSDT", "kind": "oi", "period": "15m", "limit": 2, "as_of_ms": now})
            self.assertTrue(c04_oi["row"]["retrieved_from_cache"])

            # C05 SharedEvidenceHub poll_native_oi & poll_native_oi_hist read cache cleanly
            hub = c05_runtime.SharedEvidenceHub(native_client=client, oi_cache=cache)
            net_calls.clear()
            p_live = hub.poll_native_oi(["BTCUSDT"], now_ms=now)
            self.assertEqual(p_live["updated"], ["BTCUSDT"])
            self.assertEqual(net_calls, [])
            p_hist = hub.poll_native_oi_hist("BTCUSDT", "15m", limit=2, now_ms=now)
            self.assertTrue(p_hist["from_cache"])
            self.assertEqual(p_hist["count"], 2)
            self.assertEqual(net_calls, [])


if __name__ == "__main__":
    unittest.main()
