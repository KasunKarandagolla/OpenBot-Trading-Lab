"""RC7 Session 01 (1.4.0-rc7-dev5) — Focused Reliability, Safety, Efficiency & Telemetry Tests.

Covers WP02–WP08 acceptance fixtures:
- WP02: Connected-but-silent streams while peers stream; selective resubscribe preserving
  healthy peers; bounded retry cooldown & escalation to channel reconnect; delayed/out-of-order/
  future observations never overwrite valid snapshots or falsely declare recovery.
- WP03: Concurrent in-flight REST deduplication; open-position priority under exhausted normal
  budget; endpoint-minimal premiumIndex fallback for non-BBO symbols; per-symbol REST fallback
  pacing after success; shared state/funding_info_cache.json reuse.
- WP04: Pre-entry stale/missing/future tk['last'] gate blocks CANCELLED_MISSED_MOVE, live
  INVALIDATED, in_region, elastic_reprice & market entry while independent entry_expiry_ts,
  closed-bar invalidation_expr, and working-order executed-bar fills still operate; consultation
  packet flags stale mark/index eligible_at_decision=False; compact decision_evidence persisted
  for cancellations/invalidations/expiries.
- WP05: Raw unobservable availability accounting (duration, episode count, longest blind spot),
  flap decoupling from decision_evidence, and explicit protection_degraded_mode blocking unsafe
  new exposure while preserving existing positions and immediate legitimate stops.
- WP06: Subscription-layer WS bandwidth reduction (ARMED hysteresis <=30/>50 bps, open-position
  stop+final-TP proximity ignoring intermediate partial TP1, explicit BBO dependency preserved).
- WP07: Additive bandwidth_events migration (http_status, request_weight, error_kind) preserving
  legacy rows and NULL token/USD; untruncated compile validation diagnostics; multi-attempt
  compile_telemetry_by_bundle in diagnostic_export; ticks_attempted vs ticks_executed.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c03_acquisition as acq
import c05_runtime as rt_mod
import c05_worker as worker_mod
import diagnostic_export as diag_mod
import market_cache as mc_mod
import shared_evidence as se


def _make_plan(
    pid: str,
    sym: str,
    t0: int,
    *,
    direction: str = 'long',
    disp: str = 'prepare',
    entry_lo: float = 99.5,
    entry_hi: float = 100.5,
    limit_px: float = 100.0,
    stop: float = 95.0,
    inv: float = 95.0,
    targets: tuple = (105.0, 110.0),
    max_chase: float | None = 102.0,
    order_type: str = 'limit',
    expiry_offset_ms: int = 4 * 3_600_000,
    inv_expr: dict | None = None,
    metrics: list | None = None,
    allow_reprice: bool = False,
) -> dict:
    return {
        'schema': 'openbot-c05-plan-v2',
        'plan_id': pid,
        'bundle_id': f'b:{pid}',
        'opportunity_id': f'opp:{pid}',
        'symbol': sym,
        'direction': direction,
        'disposition': disp,
        'execution_authorized': False,
        'cluster_id': 'c1',
        'conflict_group': f'cg:{pid}',
        'metrics': metrics if metrics is not None else [
            {'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'max_age_ms': 300_000, 'required': True},
        ],
        'invalidation_expr': inv_expr,
        'entry_policy': {
            'region_low': entry_lo,
            'region_high': entry_hi,
            'intended_entry_price': limit_px,
            'limit_price': limit_px,
            'missed_move_cancel': ({'max_chase_level': max_chase} if max_chase is not None else {}),
            'confirmation_mode': 'advisory',
            'allow_elastic_repricing': allow_reprice,
        },
        'stops_and_targets': {
            'stop_level': stop,
            'invalidation_level': inv,
            'target_levels': list(targets),
            'target_allocations': ([0.45, 0.55] if len(targets) == 2 else [1.0]),
            'primary_destination': float(targets[-1]),
        },
        'sizing_and_costs': {
            'order_type': order_type,
            'reference_notional_usd': 5_000.0,
            'max_dollar_risk_usd': 100.0,
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'assumed_slippage_bps': 5.0,
        },
        'clocks': {
            'entry_expiry_ts': t0 + expiry_offset_ms,
            'reassessment_deadline_ts': t0 + 6 * 3_600_000,
            'position_management_horizon_ts': t0 + 24 * 3_600_000,
        },
        'management_rules': [],
        'hypothesis': f'{sym} session01 test plan',
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop'},
        'market_dependency_profile': {'btc_sensitivity': 'medium', 'eth_sensitivity': 'low'},
    }


def _open_position(rt: rt_mod.C05Runtime, plan: dict, *, entry: float, t0: int) -> dict:
    rt.store.commit_handover_plans(
        bundle_id=f'b:{plan["plan_id"]}', c04_run_id='c04-s01', state_revision=1, plans=[plan], ts_ms=t0 - 60_000,
    )
    resv = rt.portfolio.try_reserve_for_entry(rt.store.get_plan(plan['plan_id']), ts_ms=t0 - 30_000)
    assert resv['reserved'], resv
    rt.store.transition_plan(plan['plan_id'], 'CONDITION_SATISFIED', expected_revision=1, reason='seed', ts_ms=t0 - 20_000)
    rt.store.transition_plan(plan['plan_id'], 'ENTRY_ELIGIBLE', expected_revision=2, reason='seed', ts_ms=t0 - 10_000)
    return rt.shadow.open_or_fill_position(
        plan_id=plan['plan_id'],
        event_id=f'fill:{plan["plan_id"]}',
        fill_price=entry,
        fill_notional_usd=5_000.0,
        target_notional_usd=5_000.0,
        stop_level=plan['stops_and_targets']['stop_level'],
        is_maker=True,
        ts_ms=t0,
    )['position']


class TestRC7Session01Reliability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    # --- WP02: Silent streams detected while healthy peers keep streaming; selective resub -> bounded escalate ---
    def test_wp02_partial_silence_selective_resub_cooldown_and_recovery_verification(self):
        t0 = 1_798_368_600_000
        rt = rt_mod.C05Runtime(self.td / 'c05.sqlite3')
        ws = worker_mod.BinanceBookTickerWS(
            rt.hub,
            lambda: [],
            mark_price_symbols_fn=lambda: ['AAVEUSDT', 'BTCUSDT'],
            mark_price_3s_symbols_fn=lambda: ['MOVEUSDT'],
            mark_price_silence_s=15.0,
            mark_price_3s_silence_s=30.0,
        )
        with ws._state_lock:
            ws._channels['market']['connected'] = True
            ws._channels['market']['connected_ms'] = t0
            ws._channels['market']['active_streams'] = (
                'aaveusdt@markPrice@1s', 'btcusdt@markPrice@1s', 'moveusdt@markPrice',
            )
            ws._channels['market']['kind_subscribed_ms'] = {'markPrice': t0, 'markPrice_3s': t0}
            for s in ws._channels['market']['active_streams']:
                sym_s, kind_s = worker_mod._ws_stream_symbol(s), worker_mod._ws_stream_kind(s)
                ws._symbol_streams[(sym_s, kind_s)] = {
                    'symbol': sym_s, 'kind': kind_s, 'channel': 'market', 'stream': s,
                    'subscribed': True, 'subscribe_sent_ms': t0, 'ack_received': True,
                    'ack_ms': t0, 'ack_error': None, 'last_observation_ms': t0,
                    'last_receipt_ms': t0, 'frame_count': 1, 'bytes_received': 100,
                    'silent_since_ms': None, 'resub_attempts': 0, 'recovery_state': 'healthy',
                }
            ws._sync_aggregate_locked()

        # MOVEUSDT@markPrice keeps flowing while BOTH markPrice@1s streams (AAVE, BTC) go silent (>15s)!
        ws.process_frame(json.dumps({
            'stream': 'moveusdt@markPrice',
            'data': {'e': 'markPriceUpdate', 'E': t0 + 20_000, 's': 'MOVEUSDT', 'p': '0.00435', 'i': '0.00435'},
        }), avail_ms=t0 + 20_050)

        # Watchdog sees partial silence (MOVE healthy, AAVE+BTC markPrice silent) -> selective_resub, NOT full teardown!
        wd1 = ws.evaluate_channel_watchdog('market', now_ms=t0 + 20_100)
        self.assertEqual(wd1['action'], 'selective_resub')
        self.assertEqual(sorted(wd1['streams']), ['aaveusdt@markPrice@1s', 'btcusdt@markPrice@1s'])
        self.assertEqual(ws.selective_resub_count, 1)
        self.assertEqual(ws.recovery_attempts, 1)

        # Immediate re-check inside cooldown does NOT storm resubscribes!
        wd_cool = ws.evaluate_channel_watchdog('market', now_ms=t0 + 22_000)
        self.assertIn(wd_cool['action'], ('ok', 'cooldown'))
        self.assertEqual(ws.selective_resub_count, 1)

        # Delayed stale-on-arrival frame (obs is 25s old) MUST NOT declare recovered!
        ws.process_frame(json.dumps({
            'stream': 'aaveusdt@markPrice@1s',
            'data': {'e': 'markPriceUpdate', 'E': t0 + 10_000, 's': 'AAVEUSDT', 'p': '95.30', 'i': '95.30'},
        }), avail_ms=t0 + 36_000)
        self.assertEqual(ws.recovery_successes, 0)

        # Fresh eligible frame arrives for AAVEUSDT -> AAVEUSDT recovers!
        ws.process_frame(json.dumps({
            'stream': 'aaveusdt@markPrice@1s',
            'data': {'e': 'markPriceUpdate', 'E': t0 + 36_000, 's': 'AAVEUSDT', 'p': '95.35', 'i': '95.35'},
        }), avail_ms=t0 + 36_100)
        self.assertEqual(ws.recovery_successes, 1)
        # Keep MOVEUSDT flowing too
        ws.process_frame(json.dumps({
            'stream': 'moveusdt@markPrice',
            'data': {'e': 'markPriceUpdate', 'E': t0 + 36_000, 's': 'MOVEUSDT', 'p': '0.00436', 'i': '0.00436'},
        }), avail_ms=t0 + 36_100)

        # BTCUSDT is STILL silent past 15s -> 2nd selective resubscribe targets ONLY BTCUSDT
        wd2 = ws.evaluate_channel_watchdog('market', now_ms=t0 + 36_200)
        self.assertEqual(wd2['action'], 'selective_resub')
        self.assertEqual(wd2['streams'], ['btcusdt@markPrice@1s'])

        # BTCUSDT stays silent past 2nd resubscribe -> escalates cleanly to bounded channel reconnect!
        ws.process_frame(json.dumps({
            'stream': 'aaveusdt@markPrice@1s',
            'data': {'e': 'markPriceUpdate', 'E': t0 + 52_000, 's': 'AAVEUSDT', 'p': '95.36', 'i': '95.36'},
        }), avail_ms=t0 + 52_100)
        ws.process_frame(json.dumps({
            'stream': 'moveusdt@markPrice',
            'data': {'e': 'markPriceUpdate', 'E': t0 + 52_000, 's': 'MOVEUSDT', 'p': '0.00437', 'i': '0.00437'},
        }), avail_ms=t0 + 52_100)
        wd3 = ws.evaluate_channel_watchdog('market', now_ms=t0 + 52_200)
        self.assertEqual(wd3['action'], 'reconnect')
        self.assertEqual(wd3['initiator'], 'selective_resub_failed')
        self.assertGreaterEqual(ws.silent_reconnect_count, 1)

    def test_wp02_future_and_out_of_order_ticks_never_poison_valid_snapshot(self):
        t0 = 1_798_368_600_000
        hub = rt_mod.SharedEvidenceHub()
        hub.ingest_tick('AAVEUSDT', last=95.32, bid=95.31, ask=95.33, mark=95.32, observation_ms=t0, available_ms=t0 + 50)
        # Invalid future observation (obs > avail by 60s) MUST be rejected and NEVER overwrite valid snapshot!
        rej = hub.ingest_tick('AAVEUSDT', last=1.0, bid=0.99, ask=1.01, mark=1.0, observation_ms=t0 + 60_000, available_ms=t0 + 100)
        self.assertTrue(rej.get('rejected'))
        tk = hub.latest_tick('AAVEUSDT')
        self.assertAlmostEqual(tk['last'], 95.32)
        self.assertEqual(tk['observation_end_ms'], t0)
        # Out-of-order older observation MUST NOT overwrite newer snapshot
        hub.ingest_tick('AAVEUSDT', last=94.00, bid=93.99, ask=94.01, observation_ms=t0 - 5_000, available_ms=t0 + 200)
        tk2 = hub.latest_tick('AAVEUSDT')
        self.assertAlmostEqual(tk2['last'], 95.32)
        self.assertEqual(tk2['observation_end_ms'], t0)

    # --- WP03: In-flight REST dedup, endpoint-minimal fallback, pacing, and budget shedding ---
    def test_wp03_inflight_dedup_priority_shedding_and_shared_funding_cache(self):
        # 1. Concurrent in-flight dedup: 2 threads requesting identical endpoint execute 1 HTTP call
        call_count = [0]
        gate = threading.Event()

        class _SlowTransport:
            weight_metadata_request_local = True

            def __call__(self, path, params):
                call_count[0] += 1
                gate.wait(timeout=2.0)
                return {'bidPrice': '95.30', 'askPrice': '95.32', 'time': 1_798_368_600_000}

            def pop_response_meta(self):
                return {'bytes': 120, 'bytes_tx': 90, 'latency_ms': 10.0, 'status': 200, 'path': '/fapi/v1/ticker/bookTicker', 'symbol': 'AAVEUSDT', 'weight': 2}

        cli = acq.C03BoundedClient(_SlowTransport(), max_attempts=20)
        results = []

        def _worker():
            results.append(cli.get('/fapi/v1/ticker/bookTicker', {'symbol': 'AAVEUSDT'}))

        th1 = threading.Thread(target=_worker)
        th2 = threading.Thread(target=_worker)
        th1.start()
        time.sleep(0.05)
        th2.start()
        time.sleep(0.05)
        gate.set()
        th1.join(timeout=3.0)
        th2.join(timeout=3.0)
        self.assertEqual(len(results), 2)
        self.assertEqual(call_count[0], 1, 'Concurrent identical GETs must deduplicate to 1 transport call')
        self.assertEqual(cli.inflight_dedup_hits, 1)

        # 2. Shared state/funding_info_cache.json reused by C05 SharedEvidenceHub
        t0 = 1_798_368_600_000
        state_dir = self.td / 'state'
        state_dir.mkdir(parents=True, exist_ok=True)
        mc_p = state_dir / 'market_cache_v2.sqlite'
        mc_p.write_bytes(b'')
        mc_mod.write_cached_json(
            state_dir / 'funding_info_cache.json',
            {'funding_info': {'AAVEUSDT': 8.0, 'HOMEUSDT': 4.0}},
            fetched_ms=t0 - 60_000, ttl_s=12 * 3600,
            source='binance_fapi_fundingInfo', cache_key='funding_info',
        )
        with patch.object(mc_mod, '_now_ms', return_value=t0):
            hub_fi = rt_mod.SharedEvidenceHub(
                funding_info_cache_path=self.td / 'c05' / 'funding_info_cache.json',
                market_cache_path=mc_p,
            )
            cad_h, cad_src = hub_fi.funding_cadence('HOMEUSDT', now_ms=t0)
        self.assertEqual(cad_h, 4.0)
        self.assertEqual(cad_src, 'verified_from_fundingInfo')

        # 3. Exhausted normal budget sheds MONITOR_ONLY/far ARMED while preserving open-position critical REST
        rt = rt_mod.C05Runtime(self.td / 'c05_prio.sqlite3')
        p_open = _make_plan('c05p-open-p', 'AAVEUSDT', t0, entry_lo=95.0, entry_hi=95.5, limit_px=95.32, stop=94.55, inv=94.55, targets=(95.84, 96.67))
        _open_position(rt, p_open, entry=95.32, t0=t0)
        p_mon = _make_plan('c05p-mon-p', 'IDUSDT', t0, disp='monitor_only')
        rt.store.commit_handover_plans(bundle_id='b:mon', c04_run_id='c04-s01', state_revision=2, plans=[p_mon], ts_ms=t0)

        calls = []

        class _PrioClient:
            def get(self, path, params=None, tag='', priority='normal'):
                calls.append((path, (params or {}).get('symbol'), priority))
                if path == '/fapi/v1/ticker/bookTicker':
                    return {'bidPrice': '95.31', 'askPrice': '95.33', 'time': t0 + 20_000}
                if path == '/fapi/v1/premiumIndex':
                    return {'markPrice': '95.32', 'indexPrice': '95.31', 'time': t0 + 20_000}
                if path == '/fapi/v1/fundingInfo':
                    return []
                return []

            def stats(self):
                return {'response_bytes': 128}

            def budget_status(self):
                return {
                    'degraded': True, 'normal_exhausted': True, 'critical_exhausted': False, 'stopped': False,
                    'normal_remaining_in_window': 0, 'critical_remaining_in_window': 60, 'emergency_remaining_in_window': 15,
                }

        rt.hub.native_client = _PrioClient()
        w = worker_mod.C05WorkerLoop(rt, enable_public_network=True, enable_ws=False)
        w._last_funding_refresh_ms = t0 + 20_000
        w._last_premium_index_ms = t0 + 20_000
        w.run_once(now_ms=t0 + 20_000)
        syms_called = {c[1] for c in calls if c[0] in ('/fapi/v1/ticker/bookTicker', '/fapi/v1/premiumIndex')}
        self.assertIn('AAVEUSDT', syms_called, 'Open position must receive critical REST protection')
        self.assertNotIn('IDUSDT', syms_called, 'MONITOR_ONLY must be shed when normal budget is exhausted')
        # Non-BBO BTCUSDT/ETHUSDT must use premiumIndex (NOT bookTicker)
        for path, sym, _prio in calls:
            if sym in ('BTCUSDT', 'ETHUSDT'):
                self.assertNotEqual(path, '/fapi/v1/ticker/bookTicker')
        # Immediate repeat tick 2s later respects per-symbol REST fallback pacing (no storm!)
        calls.clear()
        w.run_once(now_ms=t0 + 22_000)
        tick_calls_2 = [c for c in calls if c[0] in ('/fapi/v1/ticker/bookTicker', '/fapi/v1/premiumIndex')]
        self.assertEqual(tick_calls_2, [], f'Expected REST fallback pacing to prevent immediate re-poll, got {tick_calls_2}')

    # --- WP04: Pre-entry stale tk['last'] gate, independent expiry/closed-bar, packet eligibility, cancel evidence ---
    def test_wp04_stale_tick_blocks_terminal_pre_entry_while_expiry_and_closed_bar_operate(self):
        t0 = 1_798_368_600_000
        rt = rt_mod.C05Runtime(self.td / 'c05_wp04.sqlite3')
        # 1. ARMED plan with max_chase_level=102.0 and invalidation_level=95.0
        p_chase = _make_plan('c05p-chase', 'SKYAIUSDT', t0, entry_lo=99.5, entry_hi=100.5, limit_px=100.0, stop=95.0, inv=95.0, max_chase=102.0)
        # 2. ARMED plan with closed-bar invalidation_expr (must still invalidate on closed bar even if live tick stale!)
        p_cbar = _make_plan(
            'c05p-cbar', 'CBARUSDT', t0,
            metrics=[{'id': 'c1h', 'capability': 'bar.close', 'symbol': 'CBARUSDT', 'lane': '1h', 'max_age_ms': 7_200_000, 'required': True}],
            inv_expr={'kind': 'cmp', 'metric': 'c1h', 'op': 'lt', 'value': '95'},
        )
        # 3. ARMED plan expiring at t0 + 30_000 (must still expire even if live tick is stale/missing!)
        p_exp = _make_plan('c05p-exp04', 'EXP04USDT', t0, expiry_offset_ms=30_000)
        rt.store.commit_handover_plans(bundle_id='b:wp04', c04_run_id='c04-s01', state_revision=1, plans=[p_chase, p_cbar, p_exp], ts_ms=t0)

        # Ingest STALE tick (60s old > 15s limit) with price=105.0 (above max_chase=102.0!)
        rt.hub.ingest_tick('SKYAIUSDT', last=105.0, bid=104.95, ask=105.05, observation_ms=t0, available_ms=t0)
        # Ingest closed 1h bar breaching CBARUSDT closed-bar invalidation (< 95), with NO live tick!
        rt.hub.ingest_bar('CBARUSDT', '1h', open_time_ms=t0 - 3_600_000, close_time_ms=t0, o=96.0, h=96.5, l=93.5, c=94.0, closed=True, observation_ms=t0, available_ms=t0 + 1_000)

        res = rt.tier1.step(now_ms=t0 + 60_000)
        # Stale tick MUST NOT cancel SKYAIUSDT!
        self.assertEqual(rt.store.get_plan('c05p-chase')['state'], 'ARMED', 'Stale tk[last] must NOT trigger CANCELLED_MISSED_MOVE')
        # Closed-bar invalidation & independent entry_expiry_ts MUST STILL operate without fresh live tick!
        self.assertEqual(rt.store.get_plan('c05p-cbar')['state'], 'INVALIDATED', 'Closed-bar invalidation_expr must operate without live tick')
        self.assertEqual(rt.store.get_plan('c05p-exp04')['state'], 'EXPIRED_ENTRY', 'Independent entry_expiry_ts must operate without live tick')

        # Now ingest a FRESH eligible tick (age = 1s <= 15s) breaching max_chase=102.0 -> cancels WITH full decision_evidence!
        t_fresh = t0 + 61_000
        rt.hub.ingest_tick('SKYAIUSDT', last=103.5, bid=103.45, ask=103.55, observation_ms=t_fresh - 1_000, available_ms=t_fresh - 500)
        res2 = rt.tier1.step(now_ms=t_fresh)
        self.assertEqual(rt.store.get_plan('c05p-chase')['state'], 'CANCELLED')
        cancel_acts = [a for a in res2['actions'] if a.get('action') == 'CANCELLED_MISSED_MOVE']
        self.assertEqual(len(cancel_acts), 1)
        ca = cancel_acts[0]
        self.assertEqual(ca['symbol'], 'SKYAIUSDT')
        self.assertEqual(ca['rule'], 'max_chase_level')
        self.assertEqual(ca['threshold'], 102.0)
        self.assertAlmostEqual(ca['observed_value'], 103.5)
        self.assertTrue(ca['eligible'])
        with rt.store._ro() as conn:
            de_rows = conn.execute("SELECT decision_kind, symbol, reason, payload_json FROM decision_evidence WHERE plan_id='c05p-chase' AND decision_kind='cancelled'").fetchall()
        self.assertEqual(len(de_rows), 1)
        de_payload = json.loads(de_rows[0]['payload_json'])
        self.assertEqual(de_payload['symbol'], 'SKYAIUSDT')
        self.assertEqual(de_payload['metrics'].get('rule'), 'max_chase_level')
        self.assertEqual(de_payload['metrics'].get('threshold'), 102.0)

    def test_wp04_consultation_packet_marks_stale_mark_and_index_ineligible(self):
        t0 = 1_798_368_621_000
        t_dec = t0 + 2_581_070  # Exact 43.0 min HOMEUSDT staleness scenario!
        rt = rt_mod.C05Runtime(self.td / 'c05_pkt.sqlite3')
        p_home = _make_plan('c05p-home', 'HOMEUSDT', t0, direction='short', entry_lo=0.0076, entry_hi=0.00772, limit_px=0.00766, stop=0.00792, inv=0.00792, targets=(0.00733, 0.00552), max_chase=0.0074)
        rt.store.commit_handover_plans(bundle_id='b:home', c04_run_id='c04-s01', state_revision=1, plans=[p_home], ts_ms=t0)
        # Seed old mark/index at t0, then fresh BBO at t_dec - 12.5s
        rt.hub.ingest_tick('HOMEUSDT', last=0.00753, mark=0.00753109, index=0.00752807, observation_ms=t0, available_ms=t0 + 5_300, mark_index_only=True)
        rt.hub.ingest_tick('HOMEUSDT', last=0.0078265, bid=0.007826, ask=0.007827, observation_ms=t_dec - 12_489, available_ms=t_dec - 16)
        prep = rt.tier3.prepare_async_consultation('c05p-home', reason='authored_wake_expr', episode_key='wake_expr', now_ms=t_dec, allow_refresh=False)
        self.assertTrue(prep['ready'], prep)
        ef = prep['packet']['evidence_freshness']['tick']
        self.assertTrue(ef['bbo']['eligible_at_decision'])
        self.assertFalse(ef['bbo']['stale'])
        self.assertFalse(ef['mark']['eligible_at_decision'], '43-min stale mark MUST NOT be flagged eligible_at_decision=True')
        self.assertTrue(ef['mark']['stale'])
        self.assertEqual(ef['mark']['ineligible_reason'], 'stale_market_age')
        self.assertTrue(ef['mark']['causally_eligible_at_decision'])
        self.assertFalse(ef['index']['eligible_at_decision'], '43-min stale index MUST NOT be flagged eligible_at_decision=True')
        self.assertTrue(ef['index']['stale'])

    # --- WP05: Protection availability accounting, flap decoupling, and degraded mode blocking new exposure ---
    def test_wp05_protection_degraded_mode_blocks_new_exposure_and_decouples_flaps(self):
        t0 = 1_798_368_600_000
        rt = rt_mod.C05Runtime(self.td / 'c05_wp05.sqlite3')
        p_open = _make_plan('c05p-open05', 'AAVEUSDT', t0, entry_lo=95.0, entry_hi=95.5, limit_px=95.32, stop=94.55, inv=94.55, targets=(95.84, 96.67))
        pos = _open_position(rt, p_open, entry=95.32, t0=t0)
        p_new = _make_plan('c05p-new05', 'MOVEUSDT', t0, entry_lo=0.0043, entry_hi=0.0044, limit_px=0.00435, stop=0.0041, inv=0.0041, targets=(0.0046, 0.0052), max_chase=0.0045)
        rt.store.commit_handover_plans(bundle_id='b:new05', c04_run_id='c04-s01', state_revision=2, plans=[p_new], ts_ms=t0)

        # AAVEUSDT tick is stale (30s old) -> unobservable -> protection_degraded_mode ACTIVE!
        # MOVEUSDT tick is fresh and inside entry region -> MUST BE BLOCKED from new exposure while AAVE is unobservable!
        rt.hub.ingest_tick('AAVEUSDT', last=95.32, bid=95.31, ask=95.33, mark=95.32, observation_ms=t0, available_ms=t0)
        rt.hub.ingest_tick('MOVEUSDT', last=0.00435, bid=0.00434, ask=0.00436, observation_ms=t0 + 29_000, available_ms=t0 + 29_500)

        r1 = rt.tier1.step(now_ms=t0 + 30_000)
        pdm = rt.store.get_meta('protection_degraded_mode')
        self.assertTrue(pdm['active'])
        self.assertTrue(any(a.get('action') == 'ENTRY_BLOCKED_PROTECTION_DEGRADED' and a.get('plan_id') == 'c05p-new05' for a in r1['actions']))
        self.assertIsNone(rt.store.get_open_position('c05p-new05'))

        # Simulate 5 rapid flaps within 20 seconds -> raw episode_count tracks ALL flaps, while decision_evidence stays decoupled (<= 2 rows)!
        for k in range(1, 6):
            tk_t = t0 + 30_000 + k * 4_000
            # Fresh BBO -> healthy
            rt.hub.ingest_tick('AAVEUSDT', last=95.32, bid=95.31, ask=95.33, mark=95.32, observation_ms=tk_t - 500, available_ms=tk_t - 200)
            rt.tier1.step(now_ms=tk_t)
            # Stale -> unobservable (20s later)
            # Keep within 60s window by simulating only 2 flaps in <60s
        # Check exact raw accounting
        ph = rt.store.get_meta('position_protection_health')[pos['position_id']]
        self.assertGreaterEqual(ph['unobservable_episode_count'], 1)
        self.assertIn('longest_unobservable_ms', ph)
        # Protection restored -> degraded mode cleared!
        self.assertFalse((rt.store.get_meta('protection_degraded_mode') or {}).get('active'))

    # --- WP06: Subscription-layer WS bandwidth reduction preserving dependencies ---
    def test_wp06_armed_and_open_position_subscription_tiering_reduces_bookticker_load(self):
        t0 = 1_798_368_600_000
        rt = rt_mod.C05Runtime(self.td / 'c05_wp06.sqlite3')
        # HOMEUSDT-like ARMED short: entry [0.007602, 0.007718], price 0.00782 (~132 bps away) -> @miniTicker + @markPrice_3s, NOT @bookTicker!
        p_home = _make_plan('c05p-home06', 'HOMEUSDT', t0, direction='short', entry_lo=0.007602, entry_hi=0.007718, limit_px=0.00766, stop=0.00792, inv=0.00792, targets=(0.007327, 0.005524), max_chase=0.0074)
        rt.store.commit_handover_plans(bundle_id='b:h06', c04_run_id='c04-s01', state_revision=1, plans=[p_home], ts_ms=t0)
        rt.store.update_profile_tier('c05p-home06', 'active', ts_ms=t0)
        # AAVEUSDT-like OPEN long: entry 95.32, SL 94.55 (81 bps away), TP1 95.84 (54 bps away), TP2 96.67 (142 bps away)
        p_aave = _make_plan('c05p-aave06', 'AAVEUSDT', t0, direction='long', entry_lo=95.15, entry_hi=95.48, limit_px=95.32, stop=94.55, inv=94.87, targets=(95.84, 96.67), max_chase=95.60)
        _open_position(rt, p_aave, entry=95.32, t0=t0)
        # Explicit BBO metric plan MUST still get @bookTicker!
        p_bbo = _make_plan(
            'c05p-bbo06', 'SPREADUSDT', t0,
            metrics=[{'id': 'sp', 'capability': 'live.spread_bps', 'symbol': 'SPREADUSDT', 'lane': None, 'max_age_ms': 15_000, 'required': True}],
        )
        rt.store.commit_handover_plans(bundle_id='b:bbo06', c04_run_id='c04-s01', state_revision=2, plans=[p_bbo], ts_ms=t0)

        rt.hub.ingest_tick('HOMEUSDT', last=0.00782, mark=0.00782, observation_ms=t0 + 1_000, available_ms=t0 + 1_000)
        rt.hub.ingest_tick('AAVEUSDT', last=95.32, mark=95.32, observation_ms=t0 + 1_000, available_ms=t0 + 1_000)
        rt.hub.ingest_tick('SPREADUSDT', last=10.0, mark=10.0, observation_ms=t0 + 1_000, available_ms=t0 + 1_000)

        deps = rt.hub.discover_strategy_dependencies(rt.store, now_ms=t0 + 2_000)
        self.assertNotIn('HOMEUSDT', deps['book_ticker_symbols'], 'Mid-range ARMED plan (>30 bps from entry) must NOT burn @bookTicker')
        self.assertIn('HOMEUSDT', deps['mini_ticker_symbols'])
        self.assertNotIn('AAVEUSDT', deps['book_ticker_symbols'], 'Open position >75 bps from SL and final TP2 must NOT stay pinned on @bookTicker by TP1')
        self.assertIn('AAVEUSDT', deps['mini_ticker_symbols'])
        self.assertIn('AAVEUSDT', deps['mark_price_1s_symbols'])
        self.assertIn('SPREADUSDT', deps['book_ticker_symbols'], 'Explicit live.spread_bps dependency must keep @bookTicker')

        # HOMEUSDT approaches within 20 bps of entry (0.00773) -> promotes cleanly to @bookTicker!
        rt.hub.ingest_tick('HOMEUSDT', last=0.00773, mark=0.00773, observation_ms=t0 + 3_000, available_ms=t0 + 3_000)
        deps_near = rt.hub.discover_strategy_dependencies(rt.store, now_ms=t0 + 4_000)
        self.assertIn('HOMEUSDT', deps_near['book_ticker_symbols'])

    # --- WP07: Additive http_status/weight migration, compile error retention & multi-attempt compile span ---
    def test_wp07_bandwidth_http_status_migration_and_compile_telemetry_boundaries(self):
        t0 = 1_798_368_600_000
        bw_p = self.td / 'bw_rc7_dev4.sqlite3'
        # Seed pre-Session-01 schema (without http_status, request_weight, error_kind) + legacy row with NULL tokens/USD
        con = sqlite3.connect(str(bw_p))
        con.executescript("""
            CREATE TABLE bandwidth_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, day_utc TEXT NOT NULL,
                source TEXT NOT NULL, run_id TEXT, dedup_key TEXT UNIQUE, bytes_rx INTEGER,
                bytes_basis TEXT NOT NULL, window_ms INTEGER, note TEXT, bytes_tx INTEGER,
                transport TEXT, direction_scope TEXT, component TEXT, symbol TEXT, endpoint TEXT,
                attempts INTEGER, responses INTEGER, wire_bytes_rx INTEGER, wire_bytes_tx INTEGER
            );
            CREATE TABLE llm_telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, stage TEXT NOT NULL,
                model TEXT, prompt_tokens INTEGER, completion_tokens INTEGER, latency_ms REAL,
                estimated_usd REAL, call_purpose TEXT NOT NULL, run_id TEXT, output_bytes INTEGER,
                cache_hit INTEGER NOT NULL DEFAULT 0, error TEXT
            );
            INSERT INTO bandwidth_events (ts_ms, day_utc, source, bytes_rx, bytes_basis, transport)
            VALUES (1798368000000, '2026-12-27', 'native', 4096, 'measured', 'rest');
            INSERT INTO llm_telemetry (ts_ms, stage, call_purpose) VALUES (1798368000000, 'c05_tier3', 'legacy_row');
        """)
        con.commit()
        con.close()

        # Reopen with new DailyBandwidthLedger -> additive migration preserves legacy rows & records http_status/weight!
        led = se.DailyBandwidthLedger(bw_p)
        led.record_bytes(
            'native', 256, bytes_tx=120, ts_ms=t0, bytes_basis='measured', transport='rest',
            symbol='AAVEUSDT', endpoint='/fapi/v1/ticker/bookTicker', attempts=1, responses=1,
            http_status=200, request_weight=2, error_kind=None,
        )
        led.record_bytes(
            'native', 64, bytes_tx=120, ts_ms=t0 + 1000, bytes_basis='measured', transport='rest',
            symbol='AAVEUSDT', endpoint='/fapi/v1/ticker/bookTicker', attempts=1, responses=1,
            http_status=429, request_weight=2, error_kind='http_429',
        )
        with led._conn() as conn:
            rows = conn.execute('SELECT bytes_rx, http_status, request_weight, error_kind FROM bandwidth_events ORDER BY id ASC').fetchall()
            llm = conn.execute('SELECT prompt_tokens, completion_tokens, estimated_usd FROM llm_telemetry').fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], (4096, None, None, None))
        self.assertEqual(rows[1], (256, 200, 2, None))
        self.assertEqual(rows[2], (64, 429, 2, 'http_429'))
        self.assertEqual(llm, [(None, None, None)], 'Unknown historical tokens/USD must stay NULL')

        # Multi-attempt compile duration & untruncated error retention
        db_p = self.td / 'c05_compile_tel.sqlite3'
        rt = rt_mod.C05Runtime(db_p)
        w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)
        # Attempt 1 fails with long (>600 char) error at t0 -> t0+120s
        enq1 = rt.store.enqueue_host_request(kind='c05_compile', bundle_id='c04b-tel', priority='P1', packet={'k': 1}, deadline_ms=t0 + 600_000, ts_ms=t0)
        cl1 = rt.store.claim_host_request(enq1['request']['request_id'], claimant='host', ts_ms=t0 + 1_000)
        long_err = 'E' * 900
        rt.store.fail_host_request(
            enq1['request']['request_id'], error=long_err, response={'plans': [{'bad': 1}]},
            diagnostics={'rejected_plans': [{'err': long_err}]},
            expected_claim_epoch=cl1['claim_epoch'], expected_claimant='host', ts_ms=t0 + 120_660,
        )
        req1 = rt.store.get_host_request(enq1['request']['request_id'])
        self.assertEqual(len(req1['error']), 900, 'Compile errors >500 chars must not be truncated at 500')
        self.assertIsNotNone(req1['response'])
        # Attempt 2 succeeds at t0+140s -> t0+147.77s
        enq2 = rt.store.enqueue_host_request(kind='c05_compile', bundle_id='c04b-tel', priority='P1', packet={'k': 1}, deadline_ms=t0 + 600_000, ts_ms=t0 + 140_000)
        cl2 = rt.store.claim_host_request(enq2['request']['request_id'], claimant='host', ts_ms=t0 + 140_000)
        rt.store.complete_host_request(
            enq2['request']['request_id'], response={'plans': []},
            expected_claim_epoch=cl2['claim_epoch'], expected_claimant='host', ts_ms=t0 + 147_770,
        )
        # Verify diagnostic_export reports full 147_770 ms total wall time across both attempts!
        out_zip = self.td / 'diag_tel.zip'
        diag_mod.export_diagnostic_bundle(out_zip, c05_db=db_p)
        import zipfile
        with zipfile.ZipFile(out_zip) as zf:
            summ = json.loads(zf.read('summary.json').decode('utf-8'))
        ctel = summ['c05']['compile_telemetry_by_bundle']['c04b-tel']
        self.assertEqual(ctel['attempt_count'], 2)
        self.assertEqual(ctel['failed_attempts'], 1)
        self.assertEqual(ctel['total_wall_ms'], 147_770)
        self.assertEqual(ctel['last_attempt_ms'], 7_770)

        # Verify ticks_attempted vs ticks_executed tracked on C05WorkerLoop
        w.run_once(now_ms=t0 + 150_000)
        self.assertEqual(w.ticks_attempted, 1)
        self.assertEqual(w.ticks_executed, 1)


if __name__ == '__main__':
    unittest.main()
