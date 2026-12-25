"""RC6 Live Qualification Corrective Patch — Targeted Integrated Regression Suite.

Covers all confirmed findings and additional C05 checks against b3413671:
1. WS-ROUTING-01: Binance USD-M `/public/stream` vs `/market/stream` split routing,
   dynamic per-channel SUBSCRIBE/UNSUBSCRIBE with per-kind grace window, actual
   bookTicker/markPrice/kline frame reception & bandwidth accounting, independent
   reconnection, and connected-but-silent stream detection.
2. C05-CANCEL-FENCE-02: Worker/runtime self-finalization fix during `action='cancel'`
   preserving atomic outcome application, fencing, duplicate-response idempotency,
   concurrent state-change rejection, budget reconciliation, and cancellation of
   other obsolete requests.
3. C05-WORKING-ORDER-GUARD-07: Execution-context handling in `revise_plan`
   distinguishing non-execution revisions, retained resting orders, repricing,
   and pre-entry execution revisions (WLDUSDT short reproduction).
4. Stale benchmark context refresh & explicit provenance in consultation packets.
5. Redundant same-tick activation-trigger wake suppression (`ARMED -> SIM_ORDER_SUBMITTED`).
6. Canonical `distance_to_entry_bps()` consistency across open-position and pre-entry paths.
7. BOM-safe (`utf-8-sig`) CLI `submit-response` ingestion.
8. C03-V4PRIM-03: `Research.collector_db` propagation for direct V4 primitives
   (`benchmark_1m`, `daily_continuity`, `collector_discovery_scan`) via `c03_mcp.dispatch`.
9. C03-BTC-CARD-04: Honest `partial`/`insufficient` retention with explicit
   `quality_breakdown`, `partial_reasons`, `degraded_row_count`, and `degraded_window_starts`.
10. C03-OI-FINAL-05: Absolute `last_open_interest_qty` / `last_open_interest_value_usd`
    exposure and honest `None`/`unavailable` handling when `sumOpenInterestValue` is absent.
"""
import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RT = ROOT / 'runtime'
TS = Path(__file__).resolve().parent
for p in (str(RT), str(TS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import c03_mcp
import c05_logging as log_mod
import c05_runtime as rt
import c05_state_store as st_mod
import c05_worker as wk
import collector_evidence as ce
import collector_v4 as v4
import comp01_core as core
from c03_evidence import digest, write_json, write_live_receipt
from c03_research import Research
from test_collector_v4_adapter import _create_v4_db, _encode_levels_compact
from test_rc6_live_corrective_patch import _StubNativeClient, _commit_plans, _make_plan


def _seed_fresh_tick(hub: rt.SharedEvidenceHub, symbol: str, price: float, ts_ms: int, *, mark: float | None = None, source: str = 'binance_fapi_rest') -> None:
    hub.ingest_tick(
        symbol,
        last=price,
        bid=price - 0.0001,
        ask=price + 0.0001,
        mark=price if mark is None else mark,
        observation_ms=ts_ms - 50,
        available_ms=ts_ms,
        source_lineage={'source': source, 'symbol': symbol},
    )


def _create_live_closed_c03_research(td: Path, v4_db: Path | None, *, cutoff_ms: int, run_id: str = 'run-v4prim-test') -> Research:
    """Build a minimal verified live_closed Research instance matching `research_session.py` config."""
    ev_dir = td / 'c01_evidence'
    ev_dir.mkdir(parents=True, exist_ok=True)
    # Create a tiny valid 15m CSV for BTCUSDT so manifest validation passes cleanly
    step = 900_000
    anchor_ct = ((cutoff_ms + 1) // step) * step - 1
    csv_lines = ['timestamp,open,high,low,close,volume,close_time,quote_volume,trades,taker_buy_base,taker_buy_quote,ignore']
    for i in range(4):
        ct = anchor_ct - (3 - i) * step
        ot = ct - step + 1
        csv_lines.append(f'{ot},50000,50100,49900,50050,10,{ct},500500,20,5,250250,0')
    csv_p = ev_dir / 'klines_BTCUSDT_15m.csv'
    csv_p.write_text('\n'.join(csv_lines) + '\n', encoding='utf-8')
    manifest_p = td / 'manifest.json'
    man_obj = {
        'schema': 'c03-evidence-v1',
        'run_id': run_id,
        'mode': 'live_closed',
        'cutoff_ms': cutoff_ms,
        'history_root': str(ev_dir),
        'source': 'unit_test_binance',
        'symbols': ['BTCUSDT'],
        'entries': [{
            'symbol': 'BTCUSDT',
            'lane': '15m',
            'file': csv_p.name,
            'sha256': digest(csv_p),
            'available_ms': cutoff_ms,
        }],
    }
    write_json(manifest_p, man_obj)
    receipt_p = td / 'acquisition_receipt.json'
    write_live_receipt(receipt_p, run_id, cutoff_ms, cutoff_ms - 1000, cutoff_ms, manifest_p, man_obj)
    cfg = {
        'run_id': run_id,
        'manifest': str(manifest_p),
        'acquisition_receipt': str(receipt_p),
        'output_dir': str(td / 'c03_out'),
        'native_enabled': False,
    }
    if v4_db is not None:
        binding = ce.bind(v4_db)
        assert binding['status'] == 'v4_bound_readonly', binding
        cfg.update(
            collector_enabled=True,
            collector_v4_path=str(v4_db),
            collector_cache_path=str(v4_db),
            collector_binding=binding,
        )
    return Research(cfg)


class RC6LiveQualificationPatchTests(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. WS-ROUTING-01
    # ------------------------------------------------------------------
    def test_ws_routing_public_vs_market_dynamic_sub_frames_and_silent_detection(self):
        with tempfile.TemporaryDirectory() as td:
            hub = rt.SharedEvidenceHub()
            sub_q = ['BTCUSDT']
            sub_m = ['BTCUSDT', 'WLDUSDT']
            sub_k: list[str] = []
            ws = wk.BinanceBookTickerWS(
                hub,
                symbols_fn=lambda: list(sub_q),
                mark_price_symbols_fn=lambda: list(sub_m),
                kline_symbols_fn=lambda: list(sub_k),
                reconnect_delay_s=0.2,
                book_ticker_silence_s=1.0,
                mark_price_silence_s=1.0,
                kline_silence_s=1.0,
            )
            self.assertEqual(wk.ws_channel_for_stream('btcusdt@bookTicker'), 'public')
            self.assertEqual(wk.ws_channel_for_stream('btcusdt@markPrice@1s'), 'market')
            self.assertEqual(wk.ws_channel_for_stream('btcusdt@kline_1m'), 'market')
            self.assertEqual(ws.public_streams(), ('btcusdt@bookTicker',))
            self.assertEqual(ws.market_streams(), ('wldusdt@markPrice@1s',))

            # Frame reception & bandwidth accounting across all 3 stream types
            now = 1_800_000_000_000
            r_bt = ws.process_frame(json.dumps({
                'stream': 'btcusdt@bookTicker',
                'data': {'e': 'bookTicker', 's': 'BTCUSDT', 'b': '50000.0', 'a': '50001.0', 'E': now - 20},
            }), avail_ms=now)
            r_mp = ws.process_frame(json.dumps({
                'stream': 'wldusdt@markPrice@1s',
                'data': {'e': 'markPriceUpdate', 's': 'WLDUSDT', 'p': '0.2610', 'i': '0.2611', 'r': '0.0001', 'T': now + 3_600_000, 'E': now - 10},
            }), avail_ms=now)
            r_kl = ws.process_frame(json.dumps({
                'stream': 'wldusdt@kline_1m',
                'data': {'e': 'kline', 'E': now - 5, 's': 'WLDUSDT', 'k': {
                    't': (now // 60_000) * 60_000, 'T': (now // 60_000) * 60_000 + 59_999,
                    's': 'WLDUSDT', 'i': '1m', 'o': '0.260', 'h': '0.262', 'l': '0.259', 'c': '0.261',
                    'v': '1000', 'q': '261', 'V': '600', 'Q': '156', 'n': 10, 'x': False,
                }},
            }), avail_ms=now)
            self.assertEqual((r_bt['kind'], r_mp['kind'], r_kl['kind']), ('bookTicker', 'markPrice', 'kline'))
            self.assertEqual(ws.book_ticker_frames_received, 1)
            self.assertEqual(ws.mark_price_frames_received, 1)
            self.assertEqual(ws.kline_frames_received, 1)
            self.assertGreater(ws.bytes_received, 0)
            self.assertGreater(hub._ws_bytes_total, 0)

            # Connected-but-silent detection: public healthy, market silent -> overall unhealthy!
            ws._channels['public']['connected'] = True
            ws._channels['public']['connected_ms'] = now
            ws._channels['public']['active_streams'] = ('btcusdt@bookTicker',)
            ws._channels['public']['kind_subscribed_ms'] = {'bookTicker': now}
            ws._channels['market']['connected'] = True
            ws._channels['market']['connected_ms'] = now
            ws._channels['market']['active_streams'] = ('wldusdt@markPrice@1s',)
            ws._channels['market']['kind_subscribed_ms'] = {'markPrice': now}
            ws._last_stream_frame_ms['bookTicker'] = now + 900
            ws._last_stream_frame_ms['markPrice'] = now - 5_000
            h = ws.ws_health(now_ms=now + 1_200)
            self.assertTrue(h['socket_connected'])
            self.assertTrue(h['channels']['public']['healthy'])
            self.assertFalse(h['channels']['market']['healthy'])
            self.assertFalse(h['healthy'])
            self.assertIn('markPrice', h['silent_streams'])

            # Dynamically adding kline_1m gets its own fresh subscription grace window
            ws._last_stream_frame_ms['markPrice'] = now + 1_100
            ws._channels['market']['active_streams'] = ('wldusdt@kline_1m', 'wldusdt@markPrice@1s')
            ws._channels['market']['kind_subscribed_ms'] = {'markPrice': now, 'kline_1m': now + 1_100}
            h2 = ws.ws_health(now_ms=now + 1_200)
            self.assertTrue(h2['healthy'])
            self.assertEqual(h2['silent_streams'], [])

            # Live dual-channel loop connects to /public/stream and /market/stream separately,
            # sends dynamic SUBSCRIBE over /market/stream, and reconnects a silent market socket.
            connected_urls: list[str] = []
            sent_cmds: list[tuple[str, dict]] = []

            class _FakeWS:
                def __init__(self, url: str):
                    self.url = url
                    self._emitted = False

                async def __aenter__(self):
                    connected_urls.append(self.url)
                    return self

                async def __aexit__(self, *args):
                    return False

                async def send(self, payload: str):
                    sent_cmds.append((self.url, json.loads(payload)))

                async def recv(self):
                    if '/public/stream' in self.url:
                        await asyncio.sleep(0.05)
                        ts_n = st_mod._now_ms()
                        return json.dumps({
                            'stream': 'btcusdt@bookTicker',
                            'data': {'e': 'bookTicker', 's': 'BTCUSDT', 'b': '50000', 'a': '50001', 'E': ts_n},
                        })
                    # Market socket stays silent to trigger silent-stream reconnect while public keeps running!
                    await asyncio.sleep(2.0)
                    return '{}'

            fake_mod = types.SimpleNamespace(connect=lambda url, **kw: _FakeWS(url))
            sub_k.append('WLDUSDT')
            ws2 = wk.BinanceBookTickerWS(
                hub,
                symbols_fn=lambda: ['BTCUSDT'],
                mark_price_symbols_fn=lambda: ['WLDUSDT'],
                kline_symbols_fn=lambda: list(sub_k),
                reconnect_delay_s=0.2,
                book_ticker_silence_s=5.0,
                mark_price_silence_s=1.0,
                kline_silence_s=5.0,
            )

            async def _run_brief():
                task = asyncio.create_task(ws2._loop())
                await asyncio.sleep(2.4)
                ws2._stop.set()
                await asyncio.wait_for(task, timeout=3.0)

            with mock.patch.dict(sys.modules, {'websockets': fake_mod}):
                asyncio.run(_run_brief())

            self.assertTrue(any(u.startswith(wk.BINANCE_FAPI_WS_PUBLIC_BASE) for u in connected_urls), connected_urls)
            self.assertTrue(any(u.startswith(wk.BINANCE_FAPI_WS_MARKET_BASE) for u in connected_urls), connected_urls)
            self.assertFalse(any('wss://fstream.binance.com/stream?' in u for u in connected_urls), connected_urls)
            self.assertGreaterEqual(ws2.book_ticker_frames_received, 1)
            self.assertGreaterEqual(ws2.silent_reconnect_count, 1)

            # Heartbeat must NOT report ws_connected=True when WS is connected-but-silent
            db = Path(td) / 'c05.sqlite3'
            log_p = Path(td) / 'w.log'
            logger = log_mod.C05Logger(log_p, stream=False)
            app = rt.C05Runtime(db)
            w = wk.C05WorkerLoop(app, logger=logger, agent_id='agent-ws')
            try:
                w._ws_client = ws
                ws._last_stream_frame_ms['markPrice'] = st_mod._now_ms() - 60_000
                ws._channels['market']['connected'] = True
                ws._channels['market']['connected_ms'] = st_mod._now_ms() - 60_000
                ws._channels['market']['kind_subscribed_ms'] = {'markPrice': st_mod._now_ms() - 60_000}
                w._last_health_log_ms = 0
                w.run_once(now_ms=st_mod._now_ms())
                hb = app.store.get_meta('worker_lifecycle_heartbeat')
                self.assertFalse(hb['ws_connected'])
                self.assertFalse(hb['ws_healthy'])
                self.assertIn('markPrice', hb['ws_silent_streams'])
            finally:
                w.close()
                logger.close()

    # ------------------------------------------------------------------
    # 2. C05-CANCEL-FENCE-02
    # ------------------------------------------------------------------
    def test_cancel_action_self_finalization_duplicate_and_concurrent_state_change(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            app = rt.C05Runtime(db)
            w = wk.C05WorkerLoop(app, agent_id='agent-cancel')
            try:
                _seed_fresh_tick(app.hub, 'AAVEUSDT', 98.26, dec)
                p = _make_plan(
                    bundle_id='b-can', opp_id='aave1', symbol='AAVEUSDT', dec_ms=dec,
                    direction='long', rlo=93.3, rhi=96.0, limit_price=94.5,
                    stop_level=90.0, inv_level=90.0, target_levels=(105.0,), max_chase=100.0,
                    reassess_offset_ms=5_000,
                )
                pid = _commit_plans(app, [p], bundle_id='b-can', ts_ms=dec)['plan_ids'][0]

                # Enqueue primary request (req1) + another obsolete request (req2) for the same plan
                prep1 = app.tier3.prepare_async_consultation(pid, reason='overdue', episode_key='ep1', now_ms=dec + 10_000, allow_refresh=False)
                self.assertTrue(prep1['ready'])
                req1 = app.store.enqueue_host_request(
                    kind='tier3_consult', plan_id=pid, budget_id=prep1['budget_id'], priority=prep1['priority'],
                    staleness_snapshot=prep1['snapshot'], packet=prep1['packet'],
                    deadline_ms=prep1['snapshot']['deadline_ms'], ts_ms=dec + 10_000,
                )['request']
                b2 = app.store.reserve_consultation_budget(
                    priority='P2', plan_id=pid, est_tokens=1000, est_usd=0.01,
                    max_tokens_24h=100_000, max_usd_24h=10.0, p0_reserve_fraction=0.2,
                    stage='tier3', purpose='dup_obsolete', ts_ms=dec + 10_100,
                )['budget_id']
                with app.store._tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO host_requests (
                            request_id, kind, plan_id, bundle_id, budget_id, priority, status,
                            staleness_snapshot_json, packet_json, deadline_ms, created_ms
                        ) VALUES (?, 'tier3_consult', ?, NULL, ?, 'P2', 'pending', ?, ?, ?, ?)
                        """,
                        (
                            'hreq-obsolete-sibling', pid, b2,
                            json.dumps(prep1['snapshot']), json.dumps(prep1['packet']),
                            prep1['snapshot']['deadline_ms'], dec + 10_100,
                        ),
                    )
                req2 = app.store.get_host_request('hreq-obsolete-sibling')

                # Claim req1 and queue cancel response; run_once() applies it via warm hub!
                c1 = app.store.claim_host_request(req1['request_id'], claimant='jackal-test', ts_ms=dec + 11_000)
                self.assertIsNotNone(c1)
                _seed_fresh_tick(app.hub, 'AAVEUSDT', 98.26, dec + 12_000)
                q1 = w.queue_host_response(
                    req1['request_id'],
                    {'action': 'cancel', 'reason': 'thesis_retired_extended'},
                    expected_claim_epoch=c1['claim_epoch'],
                    now_ms=dec + 12_000,
                )
                self.assertEqual(q1['status'], 'queued')
                step = w.run_once(now_ms=dec + 12_100)
                self.assertEqual(step['submitted_responses'][0]['outcome'], 'applied')
                self.assertTrue(step['submitted_responses'][0]['applied'])

                # Verify plan CANCELLED, req1 completed/applied (NOT cancelled_obsolete!), req2 cancelled_obsolete + budget released
                self.assertEqual(app.store.get_plan(pid)['state'], 'CANCELLED')
                r1_after = app.store.get_host_request(req1['request_id'])
                r2_after = app.store.get_host_request(req2['request_id'])
                self.assertEqual((r1_after['status'], r1_after['apply_outcome']), ('completed', 'applied'))
                self.assertEqual((r2_after['status'], r2_after['apply_outcome']), ('cancelled_obsolete', 'cancelled_obsolete'))
                with app.store._ro() as conn:
                    b1_st = conn.execute('SELECT status FROM consultation_budget WHERE budget_id=?', (prep1['budget_id'],)).fetchone()[0]
                    b2_st = conn.execute('SELECT status FROM consultation_budget WHERE budget_id=?', (b2,)).fetchone()[0]
                self.assertEqual(b1_st, 'RECONCILED')
                self.assertEqual(b2_st, 'RELEASED')

                # Duplicate submission rejected cleanly as already_finalized (idempotent, zero mutation)
                dup = w.submit_host_response(
                    req1['request_id'],
                    {'action': 'cancel', 'reason': 'duplicate_cancel'},
                    expected_claim_epoch=c1['claim_epoch'],
                    now_ms=dec + 13_000,
                )
                self.assertEqual(dup['status'], 'already_finalized')
                self.assertFalse(dup.get('applied', False))

                # Concurrent state change: plan_revision bumped before cancel response arrives -> rejected cleanly!
                _seed_fresh_tick(app.hub, 'WLDUSDT', 0.264, dec + 20_000)
                p2 = _make_plan(bundle_id='b-can2', opp_id='wld_conc', symbol='WLDUSDT', dec_ms=dec + 20_000)
                pid2 = _commit_plans(app, [p2], bundle_id='b-can2', ts_ms=dec + 20_000)['plan_ids'][0]
                prep_c = app.tier3.prepare_async_consultation(pid2, reason='check', episode_key='conc', now_ms=dec + 21_000, allow_refresh=False)
                req_c = app.store.enqueue_host_request(
                    kind='tier3_consult', plan_id=pid2, budget_id=prep_c['budget_id'], priority=prep_c['priority'],
                    staleness_snapshot=prep_c['snapshot'], packet=prep_c['packet'],
                    deadline_ms=prep_c['snapshot']['deadline_ms'], ts_ms=dec + 21_000,
                )['request']
                cc = app.store.claim_host_request(req_c['request_id'], claimant='jackal-test', ts_ms=dec + 21_500)
                # Concurrent external revision bumps plan_revision
                app.store.revise_plan_in_place(
                    pid2, expected_revision=1,
                    updates={'wake_triggers': {'adaptive_cooldown_ms': 600_000, 'material_change_bps': 80}},
                    reason='concurrent_update', ts_ms=dec + 21_800,
                )
                _seed_fresh_tick(app.hub, 'WLDUSDT', 0.264, dec + 22_000)
                res_c = w.submit_host_response(
                    req_c['request_id'],
                    {'action': 'cancel', 'reason': 'stale_cancel'},
                    expected_claim_epoch=cc['claim_epoch'],
                    now_ms=dec + 22_000,
                )
                self.assertEqual(res_c['status'], 'rejected')
                self.assertEqual(app.store.get_plan(pid2)['state'], 'ARMED')
                self.assertEqual(app.store.get_host_request(req_c['request_id'])['status'], 'rejected')
            finally:
                w.close()

    # ------------------------------------------------------------------
    # 3. C05-WORKING-ORDER-GUARD-07
    # ------------------------------------------------------------------
    def test_working_order_guard_distinguishes_revision_contexts(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            try:
                p = _make_plan(
                    bundle_id='b-wld', opp_id='wld_wo', symbol='WLDUSDT', dec_ms=dec,
                    direction='short', order_type='limit',
                    rlo=0.259, rhi=0.2625, limit_price=0.2617,
                    stop_level=0.2688, inv_level=0.2682,
                    target_levels=(0.2545, 0.250834), max_chase=0.2545,
                    notional=5_000.0, risk_usd=250.0,
                    wake_expr={'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '0.259'},
                )
                p['rationale'] = 'WLDUSDT short VAL rejection targeting prior low.'
                p['market_dependency_profile']['regime_assumptions'] = 'Normal liquidity, orderly BTC/ETH correlation.'
                p['fallback_behavior']['pre_entry_rule'] = 'Cancel or hold Tier 1 invalidation without widening stop.'
                p['entry_policy']['style'] = 'retest'
                p['entry_policy']['remaining_opportunity_eval'] = 'From 0.2617 limit to 0.2688 stop targeting 0.250834 (1.53R gross).'
                p['entry_policy']['missed_move_cancel'] = {
                    'destination_ref': 'primary_destination',
                    'max_chase_level': 0.2545,
                    'min_remaining_r_ratio': 1.25,
                }
                p['management_rules'] = [{
                    'id': 'mr_tp1', 'action': 'PARTIAL_EXIT', 'fraction': 0.5,
                    'when': {'kind': 'cmp', 'metric': 'px', 'op': 'lte', 'value': '0.2545'},
                }]
                p['stops_and_targets']['min_remaining_r_ratio'] = 1.25
                pid = _commit_plans(app, [p], bundle_id='b-wld', ts_ms=dec)['plan_ids'][0]

                # Activate resting limit order at 0.2617 while live is 0.25925 (~0.88R at market, ~1.53R at 0.2617!)
                _seed_fresh_tick(app.hub, 'WLDUSDT', 0.25925, dec + 1_000)
                app.store.transition_plan(pid, 'CONDITION_SATISFIED', expected_revision=1, reason='r1', ts_ms=dec + 1_000)
                app.store.transition_plan(pid, 'ENTRY_ELIGIBLE', expected_revision=2, reason='r2', ts_ms=dec + 1_000)
                app.store.transition_plan(pid, 'SIM_ORDER_SUBMITTED', expected_revision=3, reason='limit_active', ts_ms=dec + 1_000)
                app.store.set_meta(f'working_order:{pid}', {
                    'activated_ms': dec + 1_000, 'order_type': 'limit',
                    'working_limit_price': 0.2617, 'initial_limit_price': 0.2617,
                }, ts_ms=dec + 1_000)

                def _snap():
                    pr = app.store.get_plan(pid)
                    return app.tier3.snapshot_6_fields(pr, price=0.25925, data_freshness_ok=True, now_ms=dec + 2_000)

                # (a) Non-execution revision (fixing noisy wake_expr) -> APPLIED
                res_ne = app.tier3.apply_response(
                    pid, snapshot=_snap(), current_price=0.25925, now_ms=dec + 2_000,
                    response={'action': 'revise_plan', 'reason': 'quiet_wake', 'updates': {
                        'wake_triggers': {'trigger_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '0.2615'}},
                    }},
                )
                self.assertTrue(res_ne['applied'], res_ne)
                self.assertEqual(res_ne['execution_context'], 'non_execution_revision')
                self.assertEqual(app.store.get_meta(f'working_order:{pid}')['working_limit_price'], 0.2617)

                # (b) Retained working order (target adjustment keeping resting 0.2617 >= 1.25R) -> APPLIED
                res_ret = app.tier3.apply_response(
                    pid, snapshot=_snap(), current_price=0.25925, now_ms=dec + 2_100,
                    response={'action': 'revise_plan', 'reason': 'target_tweak', 'updates': {
                        'stops_and_targets': {'target_levels': [0.2545, 0.2500], 'primary_destination': 0.2500},
                    }},
                )
                self.assertTrue(res_ret['applied'], res_ret)
                self.assertEqual(res_ret['execution_context'], 'retained_working_order')

                # (c) Repricing to market 0.25925 (~0.88R < 1.25R) -> REJECTED!
                res_bad_rp = app.tier3.apply_response(
                    pid, snapshot=_snap(), current_price=0.25925, now_ms=dec + 2_200,
                    response={'action': 'revise_plan', 'reason': 'chase_bad_reprice', 'updates': {
                        'entry_policy': {'limit_price': 0.25925, 'intended_entry_price': 0.25925},
                    }},
                )
                self.assertFalse(res_bad_rp['applied'])
                self.assertIn(
                    res_bad_rp['validation']['status'],
                    ('invalid_revision_contract', 'hard_incompatible'),
                )
                self.assertEqual(app.store.get_meta(f'working_order:{pid}')['working_limit_price'], 0.2617)

                # (d) Valid repricing to 0.2622 (> 1.25R) -> APPLIED & working_order synced!
                res_ok_rp = app.tier3.apply_response(
                    pid, snapshot=_snap(), current_price=0.25925, now_ms=dec + 2_300,
                    response={'action': 'revise_plan', 'reason': 'improve_limit', 'updates': {
                        'entry_policy': {'limit_price': 0.2622, 'intended_entry_price': 0.2622},
                    }},
                )
                self.assertTrue(res_ok_rp['applied'], res_ok_rp)
                self.assertEqual(res_ok_rp['execution_context'], 'repricing_working_order')
                self.assertAlmostEqual(app.store.get_meta(f'working_order:{pid}')['working_limit_price'], 0.2622)

                # (e) Pre-entry unsubmitted ARMED execution revision (< 1.25R at market) -> REJECTED
                p_arm = _make_plan(
                    bundle_id='b-arm', opp_id='wld_arm', symbol='WLDUSDT', dec_ms=dec,
                    direction='short', order_type='market',
                    rlo=0.259, rhi=0.2625, limit_price=0.2617,
                    stop_level=0.2688, inv_level=0.2682,
                    target_levels=(0.2545, 0.250834), max_chase=0.2545,
                    notional=6_000.0, risk_usd=250.0,
                )
                p_arm['rationale'] = 'WLDUSDT armed short plan.'
                p_arm['market_dependency_profile']['regime_assumptions'] = 'Normal liquidity.'
                p_arm['fallback_behavior']['pre_entry_rule'] = 'Hold Tier 1 invalidation.'
                p_arm['entry_policy']['style'] = 'retest'
                p_arm['entry_policy']['remaining_opportunity_eval'] = 'Short target 0.250834 vs 0.2688 stop.'
                p_arm['entry_policy']['missed_move_cancel'] = {
                    'destination_ref': 'primary_destination',
                    'max_chase_level': 0.2545,
                    'min_remaining_r_ratio': 1.25,
                }
                p_arm['management_rules'] = [{
                    'id': 'mr_arm_tp1', 'action': 'PARTIAL_EXIT', 'fraction': 0.5,
                    'when': {'kind': 'cmp', 'metric': 'px', 'op': 'lte', 'value': '0.2545'},
                }]
                pid_arm = _commit_plans(app, [p_arm], bundle_id='b-arm', ts_ms=dec)['plan_ids'][0]
                snap_arm = app.tier3.snapshot_6_fields(app.store.get_plan(pid_arm), price=0.25925, data_freshness_ok=True, now_ms=dec + 3_000)
                res_arm = app.tier3.apply_response(
                    pid_arm, snapshot=snap_arm, current_price=0.25925, now_ms=dec + 3_000,
                    response={'action': 'revise_plan', 'reason': 'tighten_target', 'updates': {
                        'stops_and_targets': {'primary_destination': 0.2515, 'target_levels': [0.2545, 0.2515]},
                    }},
                )
                self.assertFalse(res_arm['applied'])
                self.assertEqual(res_arm['execution_context'], 'pre_entry_execution_revision')
            finally:
                pass

    # ------------------------------------------------------------------
    # 4, 5, 6, 7. Benchmark freshness, activation wake suppression,
    #             distance_to_entry_bps consistency, and BOM-safe CLI submit
    # ------------------------------------------------------------------
    def test_benchmark_context_refresh_activation_wake_distance_and_bom_cli(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            stub = _StubNativeClient(
                prices={'BTCUSDT': 49535.0, 'ETHUSDT': 1580.0, 'WLDUSDT': 0.25905},
                clock_fn=lambda: dec + 10_000,
            )
            app = rt.C05Runtime(db, native_client=stub)
            try:
                # 4. Stale BTC benchmark (49 min old) vs fresh ETH -> prepare_async_consultation refreshes BTC!
                _seed_fresh_tick(app.hub, 'WLDUSDT', 0.25905, dec + 10_000)
                _seed_fresh_tick(app.hub, 'BTCUSDT', 49706.45, dec + 10_000 - 2_950_000)
                _seed_fresh_tick(app.hub, 'ETHUSDT', 1580.0, dec + 10_000)
                p = _make_plan(
                    bundle_id='b-bm', opp_id='wld_bm', symbol='WLDUSDT', dec_ms=dec,
                    direction='short', order_type='limit',
                    rlo=0.259, rhi=0.2625, limit_price=0.2617,
                    stop_level=0.2688, inv_level=0.2682,
                    target_levels=(0.2545, 0.250834), max_chase=0.2545,
                    wake_expr={'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '0.259'},
                )
                pid = _commit_plans(app, [p], bundle_id='b-bm', ts_ms=dec)['plan_ids'][0]

                # When allow_refresh=False, BTC is explicitly flagged stale=True with accurate age_ms
                prep_stale = app.tier3.prepare_async_consultation(
                    pid, reason='check_stale', episode_key='bm1', now_ms=dec + 10_000, allow_refresh=False,
                )
                self.assertTrue(prep_stale['ready'])
                self.assertTrue(prep_stale['packet']['benchmark_context']['BTCUSDT']['stale'])
                self.assertGreater(prep_stale['packet']['benchmark_context']['BTCUSDT']['age_ms'], 2_900_000)
                self.assertFalse(prep_stale['packet']['benchmark_context']['ETHUSDT']['stale'])
                app.store.reconcile_consultation_budget(prep_stale['budget_id'], billed=False)

                # When allow_refresh=True, stale BTC refreshes automatically to fresh 49535.0!
                prep_ref = app.tier3.prepare_async_consultation(
                    pid, reason='check_ref', episode_key='bm2', now_ms=dec + 10_000, allow_refresh=True,
                )
                self.assertTrue(prep_ref['ready'])
                btc_ctx = prep_ref['packet']['benchmark_context']['BTCUSDT']
                self.assertFalse(btc_ctx['stale'])
                self.assertAlmostEqual(btc_ctx['last'], 49535.0, places=2)
                self.assertIn('observation_end_ms', btc_ctx)
                self.assertIn('source', btc_ctx)

                # 5. Redundant same-tick activation-trigger wake suppression
                t1 = app.step_tick(now_ms=dec + 11_000, auto_consult_wakes=False)
                self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')
                self.assertFalse(any(wc.get('reason') == 'authored_wake_expr' for wc in t1['wake_candidates']))
                self.assertTrue(any(a.get('action') == 'WAKE_SUPPRESSED_ON_ACTIVATION' for a in t1['actions']))
                # On a subsequent tick once already SIM_ORDER_SUBMITTED, authored_wake_expr still fires normally
                t2 = app.step_tick(now_ms=dec + 12_000, auto_consult_wakes=False)
                self.assertTrue(any(wc.get('reason') == 'authored_wake_expr' for wc in t2['wake_candidates']))

                # 6. Canonical distance_to_entry_bps honors elastic_tolerance and handles missing bounds safely
                p_el = json.loads(json.dumps(p))
                p_el['entry_policy']['elastic_tolerance'] = {'bps': 50.0}
                rlo_e, rhi_e = rt.entry_region_with_elastic_bounds(p_el)
                mid_e = (rlo_e + rhi_e) / 2.0
                expected_bps = abs(0.265 - mid_e) / mid_e * 10_000.0
                self.assertAlmostEqual(rt.distance_to_entry_bps(p_el, 0.265), expected_bps, places=6)
                self.assertEqual(rt.distance_to_entry_bps({'entry_policy': {}}, 0.265), 0.0)
                self.assertEqual(rt.distance_to_entry_bps(p_el, None), 0.0)

                # 7. BOM-safe CLI submit-response (fresh request against current SIM_ORDER_SUBMITTED rev)
                _seed_fresh_tick(app.hub, 'WLDUSDT', 0.25905, dec + 12_500)
                prep_bom = app.tier3.prepare_async_consultation(
                    pid, reason='bom_check', episode_key='bom_ep', now_ms=dec + 12_500, allow_refresh=False,
                )
                self.assertTrue(prep_bom['ready'])
                req = app.store.enqueue_host_request(
                    kind='tier3_consult', plan_id=pid, budget_id=prep_bom['budget_id'], priority='P2',
                    staleness_snapshot=prep_bom['snapshot'], packet=prep_bom['packet'],
                    deadline_ms=dec + 600_000, ts_ms=dec + 12_500,
                )['request']
                cl = app.store.claim_host_request(req['request_id'], claimant='bom-test', ts_ms=dec + 12_600)
                self.assertIsNotNone(cl)
                resp_p = Path(td) / 'resp_bom.json'
                usage_p = Path(td) / 'usage_bom.json'
                resp_p.write_text(json.dumps({'action': 'continue', 'reason': 'bom_ok'}), encoding='utf-8-sig')
                usage_p.write_text(json.dumps({'prompt_tokens': 10, 'completion_tokens': 5, 'actual_tokens': 15}), encoding='utf-8-sig')
                self.assertTrue(resp_p.read_bytes().startswith(b'\xef\xbb\xbf'))
                proc = subprocess.run(
                    [
                        sys.executable, str(RT / 'c05_worker.py'), 'submit-response',
                        '--db', str(db), '--request-id', req['request_id'],
                        '--response-file', str(resp_p), '--usage-file', str(usage_p),
                        '--claimant', 'bom-test', '--claim-epoch', str(cl['claim_epoch']),
                    ],
                    capture_output=True, text=True, check=True,
                )
                out = json.loads(proc.stdout)
                self.assertEqual(out['status'], 'queued')
            finally:
                pass

    # ------------------------------------------------------------------
    # 8 & 9. C03-V4PRIM-03 & C03-BTC-CARD-04
    # ------------------------------------------------------------------
    def test_v4_primitives_config_propagation_and_partial_card_diagnostics(self):
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            v4_db = td / 'collector_v4.sqlite3'
            base = 1_797_998_400_000
            cutoff_ms = base + 3_600_000
            _create_v4_db(v4_db, now_ms=cutoff_ms)

            # Seed 60 x 1m benchmark rows for BTCUSDT (59 observed_contiguous + 1 collector-stamped partial row!)
            # plus 1 daily row with daily_lineage so daily_continuity returns real data.
            boot0 = bytes.fromhex('00' * 15 + '01')
            day_ms = (base // 86_400_000) * 86_400_000
            conn = sqlite3.connect(str(v4_db))
            for i in range(60):
                s_ms = base + i * 60_000
                e_ms = s_ms + 60_000
                qc = 4 if i == 17 else 1  # single partial minute, full observed_minutes=1, off_tick=0
                conn.execute(
                    "INSERT INTO receipts VALUES (0,?,'benchmark',?,?,0,0,1,?,?,64,1,1,?,?,?,?,0)",
                    (boot0, s_ms, e_ms, f'seg-bm-{i}', hashlib.sha256(f'bm{i}'.encode()).digest(), qc, e_ms + 50, e_ms + 100, e_ms + 150),
                )
                lv_blob = _encode_levels_compact([(50000, 100, 100, 2)])
                conn.execute(
                    "INSERT INTO profile_rows VALUES ('benchmark',0,?,'BTCUSDT',?,0,0,60000,1,1,3,1,1,50000,50010,49990,50005,?,?,100,100,10000000,2,1,2,0,1,?,0,?,?,1,?)",
                    (boot0, s_ms, s_ms, e_ms - 1, qc, s_ms + 10, e_ms - 10, lv_blob),
                )
            # Daily row (previous closed UTC day)
            d_start = day_ms - 86_400_000
            d_blob = _encode_levels_compact([(50000, 1000, 800, 20), (50100, 500, 700, 15)])
            conn.execute(
                "INSERT INTO profile_rows VALUES ('daily',0,?,'BTCUSDT',?,0,0,86400000,1440,1,3,1,1,49900,50200,49800,50050,?,?,1500,1500,150000000,35,1,35,0,1,1,0,?,?,1,?)",
                (boot0, d_start, d_start, d_start + 86_399_999, d_start + 10, d_start + 86_399_990, d_blob),
            )
            conn.execute(
                "INSERT INTO daily_lineage VALUES (0,?,'BTCUSDT',?,'profile',?,96,?)",
                (boot0, d_start, hashlib.sha256(b'day0').digest(), d_start + 86_400_500),
            )
            conn.commit()
            conn.close()

            # C03-BTC-CARD-04: Legitimate partial/insufficient preserved + explicit diagnostic reasons exposed!
            reader = v4.open_v4(v4_db)
            cards = reader.summarize_window(
                scope=['BTCUSDT'], lane='benchmark', start_ms=base, end_ms=base + 60 * 60_000, cutoff_ms=cutoff_ms,
            )
            card = cards[0]
            self.assertEqual(card['observed_minutes'], 60)
            self.assertEqual(card['expected_minutes'], 60)
            self.assertEqual(card['gaps_in_window'], 0)
            self.assertTrue(card['multipart_complete'])
            self.assertEqual(card['quality'], 'partial')
            self.assertEqual(card['status'], 'insufficient')
            self.assertEqual(card['quality_breakdown'], {'observed_contiguous': 59, 'partial': 1})
            self.assertEqual(card['degraded_row_count'], 1)
            self.assertEqual(card['partial_reasons'], ['degraded_row_quality'])
            self.assertEqual(len(card['degraded_window_starts']), 1)
            self.assertEqual(card['degraded_window_starts'][0]['start_ms'], base + 17 * 60_000)

            # C03-V4PRIM-03: All 3 direct DB ops work through c03_mcp.dispatch with configured V4 binding!
            r = _create_live_closed_c03_research(td, v4_db, cutoff_ms=cutoff_ms)
            try:
                self.assertEqual(r.collector_db, str(v4_db.resolve()))
                bm_res = c03_mcp.dispatch(r, {'method': 'tools/call', 'params': {
                    'name': 'v4_primitives', 'arguments': {'op': 'benchmark_1m', 'start_ms': base, 'end_ms': base + 60 * 60_000},
                }})
                self.assertFalse(bm_res.get('isError'), bm_res)
                bm = json.loads(bm_res['content'][0]['text'])
                self.assertEqual(bm['status'], 'partial')  # honest partial card from above
                self.assertEqual(bm['cards'][0]['degraded_row_count'], 1)

                dc_res = c03_mcp.dispatch(r, {'method': 'tools/call', 'params': {
                    'name': 'v4_primitives', 'arguments': {'op': 'daily_continuity', 'symbol': 'BTCUSDT', 'days': 5},
                }})
                self.assertFalse(dc_res.get('isError'), dc_res)
                dc = json.loads(dc_res['content'][0]['text'])
                self.assertEqual(dc['status'], 'ok')
                self.assertGreaterEqual(dc['days_retained'], 1)

                sc_res = c03_mcp.dispatch(r, {'method': 'tools/call', 'params': {
                    'name': 'v4_primitives', 'arguments': {
                        'op': 'collector_discovery_scan', 'start_ms': base, 'end_ms': base + 900_000, 'min_quote_usd': 0.0,
                    },
                }})
                self.assertFalse(sc_res.get('isError'), sc_res)
                sc = json.loads(sc_res['content'][0]['text'])
                self.assertEqual(sc['status'], 'ok')
                self.assertGreaterEqual(sc['evaluated_symbols'], 1)
            finally:
                r.close()

            # Unconfigured Research still fails closed with collector_v4_not_configured
            r_unconf = _create_live_closed_c03_research(td / 'unconf', None, cutoff_ms=cutoff_ms, run_id='run-unconf')
            try:
                out = r_unconf.v4_primitives('benchmark_1m', start_ms=base, end_ms=base + 60 * 60_000)
                self.assertEqual(out, {'status': 'unavailable', 'reason': 'collector_v4_not_configured'})
            finally:
                r_unconf.close()

    # ------------------------------------------------------------------
    # 10. C03-OI-FINAL-05
    # ------------------------------------------------------------------
    def test_oi_changes_exposes_absolute_values_and_preserves_missing_honesty(self):
        step = 14_400_000
        # Full rows with sumOpenInterestValue present
        full = core.oi_changes([
            {'timestamp': 0, 'sumOpenInterest': '100.0', 'sumOpenInterestValue': '1000.0'},
            {'timestamp': step, 'sumOpenInterest': '105.0', 'sumOpenInterestValue': '1100.0'},
        ], {'last_interval': 1}, expected_interval_ms=step)
        self.assertEqual(full['status'], 'ok')
        self.assertAlmostEqual(full['last_open_interest_qty'], 105.0)
        self.assertAlmostEqual(full['last_open_interest_value_usd'], 1100.0)
        self.assertEqual(full['last_open_interest_value_status'], 'measured')
        self.assertEqual(full['missing_value_rows'], 0)
        self.assertAlmostEqual(full['changes']['last_interval']['quantity_pct'], 5.0)
        self.assertAlmostEqual(full['changes']['last_interval']['usd_pct'], 10.0)

        # Missing sumOpenInterestValue on final row -> honest None/unavailable, NEVER fabricated!
        partial = core.oi_changes([
            {'timestamp': 0, 'sumOpenInterest': '100.0', 'sumOpenInterestValue': '1000.0'},
            {'timestamp': step, 'sumOpenInterest': '105.0'},
        ], {'last_interval': 1}, expected_interval_ms=step)
        self.assertEqual(partial['status'], 'ok')
        self.assertAlmostEqual(partial['last_open_interest_qty'], 105.0)
        self.assertIsNone(partial['last_open_interest_value_usd'])
        self.assertEqual(partial['last_open_interest_value_status'], 'unavailable')
        self.assertEqual(partial['missing_value_rows'], 1)
        self.assertAlmostEqual(partial['changes']['last_interval']['quantity_pct'], 5.0)
        self.assertIsNone(partial['changes']['last_interval']['usd_pct'])


if __name__ == '__main__':
    unittest.main()
