"""RC7 Session 1 — Section 5E Compound Failure Integration Test.

Combines ALL 9 mandatory stress conditions in a single end-to-end scenario:
1. Exhausted normal REST budget (while critical reserve stays protected)
2. Flaky WS (per-symbol silent stream + short reconnect + real >60s outage)
3. Both synthetic reconnect suppression (ZERO false recovery) AND genuine offline recovery
4. Open simulated position with PARTIAL_EXIT, MOVE_PROTECTION, persistent REASSESS, and stop_level
5. LLM unavailable (request expires -> deterministic protective fallback runs cleanly)
6. Persistent management trigger (latched after applied continue, zero loop)
7. Concurrent fresh WS tick arriving during legitimate consultation apply (ZERO false clock rejection)
8. Worker restart (new worker drains valid response_queued on startup and preserves state)
9. Genuine protective stop exit closing position to SIM_CLOSED with honest provenance & execution_authorized=False
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c03_acquisition as acq
import c05_runtime as rt_mod
import c05_state_store as store_mod
import c05_worker as worker_mod
import diagnostic_export as diag_exp


def _compound_plan(plan_id: str, t0: int) -> dict:
    return {
        'schema': 'openbot-c05-plan-v2',
        'plan_id': plan_id,
        'bundle_id': f'b:{plan_id}',
        'opportunity_id': f'opp:{plan_id}',
        'symbol': 'WLDUSDT',
        'direction': 'long',
        'disposition': 'prepare',
        'execution_authorized': False,
        'cluster_id': 'ai',
        'conflict_group': f'cg:{plan_id}',
        'metrics': [
            {'id': 'wld_last', 'capability': 'live.last', 'symbol': 'WLDUSDT', 'lane': None, 'max_age_ms': 300_000, 'required': True},
            {'id': 'btc_last', 'capability': 'live.last', 'symbol': 'BTCUSDT', 'lane': None, 'max_age_ms': 300_000, 'required': True},
        ],
        'entry_policy': {
            'region_low': 0.99, 'region_high': 1.01,
            'intended_entry_price': 1.00, 'limit_price': 1.00,
            'confirmation_mode': 'advisory', 'allow_elastic_repricing': False,
        },
        'stops_and_targets': {
            'stop_level': 0.94,
            'invalidation_level': 0.94,
            'target_levels': [1.06, 1.15],
            'target_allocations': [0.40, 0.60],
            'primary_destination': 1.15,
        },
        'sizing_and_costs': {
            'order_type': 'limit', 'reference_notional_usd': 5_000.0, 'max_dollar_risk_usd': 350.0,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0, 'assumed_slippage_bps': 5.0,
        },
        'clocks': {
            'entry_expiry_ts': t0 + 4 * 3_600_000,
            'reassessment_deadline_ts': t0 + 6 * 3_600_000,
            'position_management_horizon_ts': t0 + 24 * 3_600_000,
        },
        'management_rules': [
            {
                'id': 'wld_tp1_partial_40',
                'action': 'PARTIAL_EXIT',
                'fraction': 0.40,
                'when': {'kind': 'cmp', 'metric': 'wld_last', 'op': 'gte', 'value': '1.06'},
            },
            {
                'id': 'wld_move_be_after_tp1',
                'action': 'MOVE_PROTECTION',
                'new_stop_level': 1.00,
                'when': {'kind': 'cmp', 'metric': 'wld_last', 'op': 'gte', 'value': '1.06'},
            },
            {
                'id': 'wld_reassess_btc_weak',
                'action': 'REASSESS',
                'when': {'kind': 'cmp', 'metric': 'btc_last', 'op': 'lt', 'value': '50000'},
            },
        ],
        'hypothesis': 'WLD compound failure integration test plan.',
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop'},
        'market_dependency_profile': {'btc_sensitivity': 'high', 'eth_sensitivity': 'medium'},
    }


class TestCompoundFailureSection5E(unittest.TestCase):
    def test_section_5e_all_nine_compound_failure_conditions(self):
        with tempfile.TemporaryDirectory() as td_str:
            td = Path(td_str)
            db_p = td / 'c05.sqlite3'
            bw_p = td / 'bandwidth_ledger.sqlite3'
            led_p = td / 'c05_native_ledger.json'
            t_now = (store_mod._now_ms() // 60_000) * 60_000 - 180_000

            # 1. Exhaust normal REST budget (cap=10, critical_reserve=2 -> normal cap=8 exhausted; critical reserve=2 protected!)
            shared_led = acq.SharedLedger(
                led_p, run_id='c05-compound',
                rolling_attempt_window_s=3600.0,
                max_attempts_per_window=10,
                daily_max_attempts=100,
                critical_reserve_per_window=2,
                critical_reserve_daily=20,
                emergency_max_per_window=5,
                emergency_min_interval_s=30.0,
                persist_transfers_immediately=True,
            )
            for _ in range(8):
                shared_led.reserve_attempt(priority='normal')
            bstat = shared_led.budget_status()
            self.assertTrue(bstat['normal_exhausted'])
            self.assertFalse(bstat['critical_exhausted'])
            self.assertEqual(bstat['critical_remaining_in_window'], 2)

            class _CompoundTransport:
                weight_metadata_request_local = True

                def __init__(self):
                    self._meta = None
                    self.calls = []

                def __call__(self, path, params):
                    self.calls.append((path, params))
                    self._meta = {
                        'bytes': 256, 'bytes_tx': 120, 'latency_ms': 8.0,
                        'status': 200, 'path': path, 'symbol': (params or {}).get('symbol'),
                    }
                    if path == '/fapi/v1/depth':
                        return {
                            'E': store_mod._now_ms(),
                            'bids': [['0.999', '100000']],
                            'asks': [['1.001', '100000']],
                        }
                    if path == '/fapi/v1/klines':
                        # Return 1m gap bars that touch TP1 (1.065) so offline recovery fires PARTIAL_EXIT + MOVE_PROTECTION!
                        sym = (params or {}).get('symbol', 'WLDUSDT')
                        st_m = int((params or {}).get('startTime') or (t_now - 180_000))
                        return [
                            [st_m, '1.02', '1.065', '1.015', '1.062', '5000', st_m + 59_999, '5200', 50, '2600', '2700'],
                            [st_m + 60_000, '1.062', '1.064', '1.03', '1.035', '4000', st_m + 119_999, '4200', 40, '2000', '2100'],
                        ]
                    return {'bidPrice': '1.034', 'askPrice': '1.036', 'time': store_mod._now_ms()}

                def pop_response_meta(self):
                    m = self._meta
                    self._meta = None
                    return m

            transport = _CompoundTransport()
            cli = acq.C03BoundedClient(transport, max_attempts=100, ledger=shared_led)
            rt = rt_mod.C05Runtime(db_p, native_client=cli, bandwidth_ledger_path=bw_p)

            # 4. Open simulated position (WLDUSDT long @ 1.00, stop=0.94, TP1=1.06)
            plan = _compound_plan('c05p-wld-compound', t_now - 300_000)
            rt.store.commit_handover_plans(bundle_id='b:comp', c04_run_id='c04-comp', state_revision=1, plans=[plan], ts_ms=t_now - 240_000)
            resv = rt.portfolio.try_reserve_for_entry(rt.store.get_plan('c05p-wld-compound'), ts_ms=t_now - 220_000)
            self.assertTrue(resv['reserved'])
            rt.store.transition_plan('c05p-wld-compound', 'CONDITION_SATISFIED', expected_revision=1, reason='seed', ts_ms=t_now - 210_000)
            rt.store.transition_plan('c05p-wld-compound', 'ENTRY_ELIGIBLE', expected_revision=2, reason='seed', ts_ms=t_now - 200_000)
            pos0 = rt.shadow.open_or_fill_position(
                plan_id='c05p-wld-compound', event_id='fill:comp',
                fill_price=1.00, fill_notional_usd=5_000.0, target_notional_usd=5_000.0,
                stop_level=0.94, is_maker=True, ts_ms=t_now - 180_000,
            )['position']
            self.assertAlmostEqual(pos0['qty_remaining'], 5_000.0, places=4)

            w = worker_mod.C05WorkerLoop(rt, enable_public_network=True, enable_ws=False)

            # 2 & 3a. Flaky WS: short reconnect while ticks stay continuous -> ZERO synthetic offline recovery!
            rt.hub.ingest_tick('WLDUSDT', last=1.02, bid=1.019, ask=1.021, mark=1.02, observation_ms=t_now - 2_000, available_ms=t_now - 2_000)
            rt.hub.ingest_tick('BTCUSDT', last=51_000.0, mark=51_000.0, observation_ms=t_now - 2_000, available_ms=t_now - 2_000)
            rt.hub.ingest_tick('ETHUSDT', last=3_100.0, mark=3_100.0, observation_ms=t_now - 2_000, available_ms=t_now - 2_000)
            rt.store.set_meta('worker_continuity_cursor_ms', t_now - 2_000, ts_ms=t_now - 2_000)

            ws_mock = worker_mod.BinanceBookTickerWS(rt.hub, lambda: ['WLDUSDT'], mark_price_symbols_fn=lambda: ['BTCUSDT'])
            ws_mock.reconnect_count = 1
            w._ws_client = ws_mock
            w._startup_recovery_checked = True
            w._last_tick_now_ms = t_now - 2_000
            step_short = w.run_once(now_ms=t_now)
            self.assertIsNone(step_short['offline_recovery'], 'Short WS reconnect with continuous ticks must NOT trigger synthetic recovery')

            # 3b. Genuine 3-minute downtime offline recovery -> replays TP1 40% PARTIAL_EXIT + atomic MOVE_PROTECTION to 1.00!
            # Critical reserve (2 remaining) allows recovery kline fetch even though normal REST budget is exhausted!
            t_after_gap = t_now + 180_000
            rec_real = w.recover_if_gap(now_ms=t_after_gap)
            self.assertIsNotNone(rec_real)
            pos_after_rec = rt.store.get_open_position('c05p-wld-compound')
            self.assertIsNotNone(pos_after_rec)
            self.assertAlmostEqual(pos_after_rec['qty_remaining'], 3_000.0, places=2, msg=f'Offline recovery must execute 40% TP1 partial exit (rec={rec_real})')
            self.assertAlmostEqual(pos_after_rec['stop_level'], 1.00, places=4, msg='Offline recovery must atomically move protection stop to 1.00')

            # 5. LLM unavailable: BTC drops < 50000 -> fires REASSESS wake -> request expires -> deterministic fallback runs cleanly!
            t_wake = store_mod._now_ms()
            rt.hub.ingest_tick('WLDUSDT', last=1.035, bid=1.034, ask=1.036, mark=1.035, observation_ms=t_wake, available_ms=t_wake)
            rt.hub.ingest_tick('BTCUSDT', last=49_500.0, mark=49_500.0, observation_ms=t_wake, available_ms=t_wake)
            w._ws_client = None
            w._last_tick_now_ms = t_wake
            w.run_once(now_ms=t_wake)
            reqs_exp = rt.store.list_host_requests(statuses=('pending',), kind='tier3_consult')
            self.assertEqual(len(reqs_exp), 1)
            exp_rid = reqs_exp[0]['request_id']
            # Force expiry (simulating LLM unavailable beyond deadline)
            with rt.store._tx() as conn:
                conn.execute('UPDATE host_requests SET deadline_ms=? WHERE request_id=?', (t_wake - 1_000, exp_rid))
            step_exp = w.run_once(now_ms=t_wake + 1_000)
            self.assertEqual(rt.store.get_host_request(exp_rid)['status'], 'expired')
            self.assertTrue(len(step_exp['expired_fallbacks']) >= 1, 'Expired request must execute deterministic fallback')
            # Position still protected at stop=1.00!
            self.assertAlmostEqual(rt.store.get_open_position('c05p-wld-compound')['stop_level'], 1.00, places=4)

            # 6 & 7. Subsequent legitimate consultation with CONCURRENT fresh WS tick during apply -> MUST SUCCEED
            #        AND persistent BTC < 50000 REASSESS expression stays LATCHED after applied continue!
            t_legit = store_mod._now_ms()
            rt.hub.ingest_tick('WLDUSDT', last=1.035, bid=1.034, ask=1.036, mark=1.035, observation_ms=t_legit, available_ms=t_legit)
            rt.hub.ingest_tick('BTCUSDT', last=49_500.0, mark=49_500.0, observation_ms=t_legit, available_ms=t_legit)
            enq_l = w.enqueue_tier3_for_host('c05p-wld-compound', reason='mgmt_reassess:wld_reassess_btc_weak', episode_key='mgmt:wld_reassess_btc_weak:retry')
            rid_l = enq_l['request_id']
            cl_l = rt.store.claim_host_request(rid_l, claimant='jackal')

            # 8. Queue response, then simulate WORKER RESTART (fresh C05WorkerLoop) draining response_queued
            #    while a concurrent WS tick arrives during apply!
            w.queue_host_response(
                rid_l,
                {'action': 'continue', 'reason': 'BTC dip tolerated; hold BE stop 1.00', 'next_reassessment_in_ms': 3_600_000},
                expected_claim_epoch=cl_l['claim_epoch'],
                expected_claimant='jackal',
            )
            rt2 = rt_mod.C05Runtime(db_p, bandwidth_ledger_path=bw_p)
            t_r2 = store_mod._now_ms()
            rt2.hub.ingest_tick('WLDUSDT', last=1.035, bid=1.034, ask=1.036, mark=1.035, observation_ms=t_r2, available_ms=t_r2)
            rt2.hub.ingest_tick('BTCUSDT', last=49_500.0, mark=49_500.0, observation_ms=t_r2, available_ms=t_r2)
            rt2.hub.ingest_tick('ETHUSDT', last=3_100.0, mark=3_100.0, observation_ms=t_r2, available_ms=t_r2)
            w2 = worker_mod.C05WorkerLoop(rt2, enable_public_network=False, enable_ws=False)

            orig_ver = rt2.store.verify_active_claim
            raced = {'done': False}

            def _ver_race(*args, **kwargs):
                out_v = orig_ver(*args, **kwargs)
                if not raced['done']:
                    raced['done'] = True
                    time.sleep(0.025)
                    tn = store_mod._now_ms()
                    rt2.hub.ingest_tick(
                        'WLDUSDT', last=1.036, bid=1.035, ask=1.037, mark=1.036,
                        observation_ms=tn - 3, available_ms=tn,
                        source_lineage={'source': 'binance_fapi_ws', 'stream': 'wldusdt@bookTicker'},
                    )
                return out_v

            with mock.patch.object(rt2.store, 'verify_active_claim', side_effect=_ver_race):
                w2.run_continuous(max_ticks=1)
            self.assertEqual(rt2.store.get_host_request(rid_l)['status'], 'completed', 'Restarted worker must drain valid queued response even with concurrent WS tick')

            # Persistent BTC < 50000 trigger on next tick -> ZERO new spam wake!
            t_post = store_mod._now_ms() + 5_000
            rt2.hub.ingest_tick('WLDUSDT', last=1.036, bid=1.035, ask=1.037, mark=1.036, observation_ms=t_post, available_ms=t_post)
            rt2.hub.ingest_tick('BTCUSDT', last=49_500.0, mark=49_500.0, observation_ms=t_post, available_ms=t_post)
            w2.run_once(now_ms=t_post)
            self.assertEqual(rt2.store.list_host_requests(statuses=('pending',), kind='tier3_consult'), [], 'Acknowledged persistent REASSESS must stay latched after restart')

            # 9. Genuine protective stop exit: WLD drops to 0.995 (<= BE stop 1.00) -> closes cleanly to SIM_CLOSED!
            t_stop = t_post + 2_000
            rt2.hub.ingest_tick('WLDUSDT', last=0.995, bid=0.994, ask=0.996, mark=0.995, observation_ms=t_stop, available_ms=t_stop)
            step_stop = w2.run_once(now_ms=t_stop)
            self.assertEqual(rt2.store.get_plan('c05p-wld-compound')['state'], 'SIM_CLOSED')
            self.assertIsNone(rt2.store.get_open_position('c05p-wld-compound'))
            self.assertFalse(step_stop['execution_authorized'])

            # Bonus: verify single-command redacted diagnostic export works cleanly over the entire compound run!
            exp_zip = td / 'compound_diag.zip'
            exp_res = diag_exp.export_diagnostic_bundle(exp_zip, c05_db=db_p, c05_ledger_path=led_p)
            self.assertTrue(exp_res['exported'])
            self.assertTrue(exp_res['crc_verified'])
            self.assertTrue(exp_res['secret_scan_passed'])


if __name__ == '__main__':
    unittest.main()
