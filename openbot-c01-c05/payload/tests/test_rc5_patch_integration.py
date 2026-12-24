"""RC5 corrective patch §18 (unmocked production-path cache reuse & concurrency),
§19 (integrated offline C01->C04->C05 flow), and §20 (targeted compound safety scenarios).
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'runtime'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import c05_compiler as compiler
import c05_runtime as rt
import c05_semantics as sem
import c05_worker as wk
import market_cache as mc


def _ho(bid, opps, dec):
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bid,
        'c04_run_id': f'c04-{bid}',
        'source_run_id': f'run-{bid}',
        'run_id': f'run-{bid}',
        'decision_ms': dec,
        'execution_authorized': False,
        'opportunities': opps,
    }


def _plan_with_bar_metric(bid, oid, sym, dec, *, lane='15m', length=4):
    m = {
        'id': 'atr_c', 'capability': 'math.atr', 'symbol': sym, 'lane': lane,
        'params': {'length': length}, 'max_age_ms': 3_600_000, 'required': True,
    }
    return {
        'schema': compiler.PLAN_V2_SCHEMA,
        'execution_authorized': False,
        'bundle_id': bid,
        'opportunity_id': oid,
        'symbol': sym,
        'direction': 'long',
        'disposition': 'prepare',
        'rationale': f'cache warmup test {sym}',
        'hypothesis': 'pullback above ema',
        'cluster_ids': ['cl_cache'],
        'clocks': {
            'entry_expiry_ts': dec + 3_600_000,
            'reassessment_deadline_ts': dec + 1_800_000,
            'position_management_horizon_ts': dec + 14_400_000,
        },
        'market_dependency_profile': {
            'btc_sensitivity': 'moderate_positive', 'eth_sensitivity': 'moderate_positive',
            'regime_assumptions': 'normal', 'dependency_revision': 1,
        },
        'worker_autonomy': {'authorized_actions': ['cancel_pre_entry', 'protective_stop']},
        'wake_triggers': {'adaptive_cooldown_ms': 10_000, 'material_change_bps': 20.0},
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop', 'pre_entry_rule': 'cancel on invalidation'},
        'metrics': [m],
        'entry_policy': {
            'style': 'limit', 'region_low': 99.0, 'region_high': 101.0,
            'intended_entry_price': 100.0, 'limit_price': 100.0,
            'allow_elastic_repricing': True, 'elastic_tolerance': {'bps': 50.0, 'rationale': 'spread'},
            'remaining_opportunity_eval': 'resting to destination',
            'missed_move_cancel': {'max_chase_level': 105.0, 'min_remaining_r_ratio': 1.0, 'destination_level': 108.0},
        },
        'stops_and_targets': {'invalidation_level': 98.0, 'stop_level': 98.0, 'target_levels': [108.0]},
        'sizing_and_costs': {
            'reference_notional_usd': 2500.0, 'max_dollar_risk_usd': 100.0, 'order_type': 'limit',
            'fee_source': 'assumed_config', 'verified_account_fees': None,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0,
        },
        'management_rules': [{'id': 'h1', 'action': 'HOLD', 'trigger': 'hold'}],
    }


class TestRC5PatchIntegration(unittest.TestCase):
    def test_s18_unmocked_production_cache_warmup_avoids_rest_and_handles_new_bars(self):
        """Real MarketCache write -> real C05WorkerLoop.run_once() -> real SharedEvidenceHub ingestion."""
        dec = 1_800_000_000_000
        step = 900_000
        aligned = (dec // step) * step
        kline_calls = []

        class _CountingNative:
            def get(self, ep, params=None, tag=''):
                if ep == '/fapi/v1/klines':
                    kline_calls.append((ep, dict(params or {})))
                    return []
                if ep == '/fapi/v1/ticker/bookTicker':
                    return {'symbol': params['symbol'], 'bidPrice': '100.0', 'askPrice': '100.1', 'time': dec}
                if ep == '/fapi/v1/fundingInfo':
                    return []
                return {}

            def stats(self):
                return {'response_bytes': 0}

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            cache_p = tdp / 'market_cache_v2.sqlite'
            # Populate 8 closed 15m bars (enough to satisfy length=4 + 2 = 6 warmup!)
            mc_w = mc.MarketCache(cache_p)
            bars = [
                {'t': aligned - (8 - i) * step, 'ct': aligned - (7 - i) * step - 1,
                 'o': 100.0 + i * 0.1, 'h': 101.0 + i * 0.1, 'l': 99.5 + i * 0.1, 'c': 100.5 + i * 0.1,
                 'v': 10.0, 'qv': 1005.0, 'tc': 5, 'tb': 5.0, 'tq': 502.5}
                for i in range(8)
            ]
            mc_w.upsert_klines('SOLUSDT', '15m', bars)

            app = rt.C05Runtime(
                tdp / 'c05.sqlite3',
                native_client=_CountingNative(),
                market_cache_path=cache_p,
                funding_info_cache_path=tdp / 'fi.json',
                bandwidth_ledger_path=tdp / 'bw.sqlite3',
            )
            pid = app.ingest_handover(
                _ho('int-cache', [{'opportunity_id': 's1', 'symbol': 'SOLUSDT', 'direction': 'long'}], aligned),
                compiler_fn=lambda b: [_plan_with_bar_metric(b['bundle_id'], 's1', 'SOLUSDT', aligned, lane='15m', length=4)],
                ts_ms=aligned,
            )['plan_ids'][0]

            worker = wk.C05WorkerLoop(app)
            out = worker.run_once(now_ms=aligned + 1000)
            # Exact required warmup depth (length=4 + 2 = 6) genuinely entered SharedEvidenceHub
            # WITHOUT calling /fapi/v1/klines for SOLUSDT 15m!
            sol_15m = app.hub.bar_history('SOLUSDT', '15m', closed_only=True)
            self.assertEqual(len(sol_15m), 6)
            sol_kline_calls = [c for c in kline_calls if c[1].get('symbol') == 'SOLUSDT' and c[1].get('interval') == '15m']
            self.assertEqual(sol_kline_calls, [])
            self.assertEqual(app.store.get_plan(pid)['state'], 'ARMED')
            self.assertGreaterEqual(out['acquisition']['cache_warmup']['ingested'], 6)

            # Simulate concurrent research writing 1 newly closed bar while C05 keeps monitoring
            mc_w.upsert_klines('SOLUSDT', '15m', [{
                't': aligned, 'ct': aligned + step - 1,
                'o': 101.0, 'h': 101.5, 'l': 100.8, 'c': 101.2,
                'v': 12.0, 'qv': 1212.0, 'tc': 6, 'tb': 6.0, 'tq': 606.0,
            }])
            # Missing symbol still falls back cleanly without raising or corrupting SOLUSDT
            miss = app.hub.read_compatible_history('NOPEUSDT', '15m', max_end_ms=aligned + step, limit=10)
            self.assertEqual(miss['status'], 'empty')
            # Re-reading SOLUSDT picks up the newly closed bar + remaining 2 older bars (3 ingested, 6 duplicates -> 9 total)
            r_new = app.hub.read_compatible_history('SOLUSDT', '15m', max_end_ms=aligned + step, limit=20)
            self.assertEqual((r_new['ingested'], r_new['duplicates']), (3, 6))
            self.assertEqual(len(app.hub.bar_history('SOLUSDT', '15m', closed_only=True)), 9)

    def test_s20_partial_fill_repricing_respects_existing_exposure(self):
        dec = 1_800_000_000_000
        p = {
            'entry_policy': {
                'style': 'limit', 'region_low': 99.0, 'region_high': 100.0,
                'intended_entry_price': 100.0, 'limit_price': 100.0,
                'allow_elastic_repricing': True, 'allow_risk_preserving_qty_reduction': True,
                'elastic_tolerance': {'bps': 100.0, 'rationale': 'spread'},
                'missed_move_cancel': {'max_chase_level': 105.0, 'min_remaining_r_ratio': 1.0, 'destination_level': 112.0},
            },
            'stops_and_targets': {'invalidation_level': 98.0, 'stop_level': 98.0, 'target_levels': [112.0]},
            'sizing_and_costs': {
                'reference_notional_usd': 10000.0, 'max_dollar_risk_usd': 210.0, 'order_type': 'limit',
                'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0, 'qty_step': 0.1, 'min_notional_usd': 100.0,
            },
        }
        r = sem.propose_reprice(
            p, direction='long', current_price=100.5, working_limit=100.0,
            tick_size=0.01, best_bid=100.49, best_ask=100.51, bbo_fresh=True,
            filled_notional_usd=4000.0,
        )
        self.assertEqual(r['action'], 'reprice')
        self.assertEqual(r['filled_notional_usd'], 4000.0)
        self.assertTrue(r['quantity_reduced'])
        self.assertLessEqual(r['new_loss_usd'], 210.0 + 1e-6)
        self.assertGreaterEqual(r['adjusted_notional_usd'], 4000.0)

    def test_s20_revision_while_earlier_llm_response_in_flight_rejected(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            pid = app.ingest_handover(
                _ho('rev-race', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec),
                compiler_fn=lambda b: [_plan_with_bar_metric(b['bundle_id'], 'o1', 'BTCUSDT', dec)],
                ts_ms=dec,
            )['plan_ids'][0]
            app.hub.ingest_tick('BTCUSDT', last=100.0, bid=99.99, ask=100.01, ts_ms=dec + 1000)
            snap = app.tier3.snapshot_6_fields(app.store.get_plan(pid), price=100.0, now_ms=dec + 1000)
            # Concurrent strategy revision bumps plan_revision
            app.store.revise_plan_in_place(
                pid, expected_revision=snap['plan_revision'],
                updates={'stops_and_targets': {'invalidation_level': 98.5, 'stop_level': 98.5, 'target_levels': [108.0]}},
                reason='tighten_stop', is_protective=True, ts_ms=dec + 2000,
            )
            # Late response referencing old snapshot MUST be rejected as hard_incompatible
            late = app.tier3.apply_response(pid, snapshot=snap, response={'action': 'cancel', 'reason': 'stale'},
                                            current_price=100.0, now_ms=dec + 3000)
            self.assertFalse(late['applied'])
            self.assertEqual(late['validation']['status'], 'hard_incompatible')
            self.assertEqual(app.store.get_plan(pid)['state'], 'ARMED')

    def test_s20_missing_v4_evidence_with_native_fallback_keeps_unknown_safe(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            app.hub.set_v4_outage(True)
            m5 = {'id': 'd5', 'capability': 'v4.flow_delta_fraction', 'symbol': 'BTCUSDT', 'lane': '5m',
                  'params': {}, 'max_age_ms': 600_000, 'required': True}
            p = _plan_with_bar_metric('v4miss', 'o1', 'BTCUSDT', dec)
            p['metrics'] = [m5]
            p['confirmation_expr'] = {'kind': 'cmp', 'metric': 'd5', 'op': 'gte', 'value': '0'}
            pid = app.ingest_handover(_ho('v4miss', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec),
                                      compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]
            app.hub.ingest_tick('BTCUSDT', last=100.0, bid=99.99, ask=100.01, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            # Missing V4 confirmation stays UNKNOWN -> does NOT enter or falsely cancel
            self.assertEqual(app.store.get_plan(pid)['state'], 'ARMED')
            self.assertIsNone(app.store.get_open_position(pid))


if __name__ == '__main__':
    unittest.main()
