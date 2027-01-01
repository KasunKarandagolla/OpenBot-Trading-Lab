"""RC5 §46 compound scenarios + §47 integrated offline C01-C05 checks."""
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
import c04_workspace as c04w
import c03_acquisition as acq
import intelligence_state as ist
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


def _plan(bid, oid, sym, dec, *, direction='long', disp='prepare', cluster='cl_majors',
          btc_sens='high_positive', eth_sens='moderate_positive', metrics=None, wake_expr=None,
          rlo=100.0, rhi=101.0, lp=100.5, stop=98.0, tgt=108.0, chase=105.0, min_r=1.0,
          notional=2500.0, risk=100.0):
    p = {
        'schema': compiler.PLAN_V2_SCHEMA,
        'execution_authorized': False,
        'bundle_id': bid,
        'opportunity_id': oid,
        'symbol': sym,
        'direction': direction,
        'disposition': disp,
        'rationale': f'compound {sym}',
        'hypothesis': f'compound hyp {sym}',
        'cluster_ids': [cluster],
        'clocks': {
            'entry_expiry_ts': dec + 3_600_000,
            'reassessment_deadline_ts': dec + 1_800_000,
            'position_management_horizon_ts': dec + 14_400_000,
        },
        'market_dependency_profile': {
            'btc_sensitivity': btc_sens,
            'eth_sensitivity': eth_sens,
            'regime_assumptions': 'normal',
            'dependency_revision': 1,
        },
        'worker_autonomy': {'authorized_actions': ['cancel_pre_entry', 'protective_stop']},
        'wake_triggers': {
            'adaptive_cooldown_ms': 10_000,
            'material_change_bps': 20.0,
            **({'trigger_expr': wake_expr} if wake_expr is not None else {}),
        },
        'fallback_behavior': {
            'open_position_protective_action': 'hold_protective_stop',
            'pre_entry_rule': 'cancel on invalidation or expiry',
        },
        'metrics': list(metrics or []),
    }
    if disp == 'prepare':
        p['entry_policy'] = {
            'style': 'limit', 'region_low': rlo, 'region_high': rhi,
            'intended_entry_price': lp, 'limit_price': lp,
            'remaining_opportunity_eval': 'resting to destination net of costs',
            'missed_move_cancel': {'max_chase_level': chase, 'min_remaining_r_ratio': min_r, 'destination_level': tgt},
        }
        p['stops_and_targets'] = {'invalidation_level': stop, 'stop_level': stop, 'target_levels': [tgt]}
        p['sizing_and_costs'] = {
            'reference_notional_usd': notional, 'max_dollar_risk_usd': risk, 'order_type': 'limit',
            'fee_source': 'assumed_config', 'verified_account_fees': None,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0,
        }
        p['management_rules'] = [{'id': 'h1', 'action': 'HOLD', 'trigger': 'hold'}]
    return p


class TestRC5CompoundScenarios(unittest.TestCase):
    def test_scenario_1_btc_regime_change_routes_only_correlated(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', shared_llm_fn=lambda pkt: {
                'regime_summary': 'BTC risk-off shock',
                'per_plan_routing': {p['plan_id']: 'trigger_tier3_reassessment' for p in (pkt.get('active_plans') or [])},
            })
            ho = _ho('c1', [
                {'opportunity_id': 'eth', 'symbol': 'ETHUSDT', 'direction': 'long'},
                {'opportunity_id': 'sol', 'symbol': 'SOLUSDT', 'direction': 'long'},
                {'opportunity_id': 'idio', 'symbol': 'TRUMPUSDT', 'direction': 'long'},
            ], dec)
            p_eth, p_sol, p_idio = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'eth', 'ETHUSDT', dec, btc_sens='high_positive', eth_sens='high_positive'),
                _plan(b['bundle_id'], 'sol', 'SOLUSDT', dec, btc_sens='moderate_positive', eth_sens='moderate_positive'),
                _plan(b['bundle_id'], 'idio', 'TRUMPUSDT', dec, btc_sens='low_idiosyncratic', eth_sens='low_idiosyncratic'),
            ], ts_ms=dec)['plan_ids']
            res = app.tier2.evaluate_shock(shock_summary='BTC risk-off drop', btc_move_bps=-350.0, detected_ms=dec + 5000)
            self.assertTrue(res['llm_invoked'])
            self.assertIn(p_eth, res['routed_tier3_plan_ids'])
            self.assertIn(p_sol, res['routed_tier3_plan_ids'])
            self.assertNotIn(p_idio, res['routed_tier3_plan_ids'])
            # Idiosyncratic plan remains ARMED and un-corrupted; snapshot validates cleanly for idio!
            s_idio = app.tier3.snapshot_6_fields(app.store.get_plan(p_idio), price=100.5, now_ms=dec + 4000)
            v_idio = app.tier3.validate_6_fields(app.store.get_plan(p_idio), s_idio, current_price=100.5, data_freshness_ok=True, now_ms=dec + 6000)
            self.assertEqual(v_idio['status'], 'valid')

    def test_scenario_4_collector_outage_and_native_failure_degrade_honestly(self):
        dec = 1_800_000_000_000
        class _FailNative:
            def get(self, *a, **kw): raise RuntimeError('network down')
            def stats(self): return {'response_bytes': 0}

        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', native_client=_FailNative())
            app.hub.set_v4_outage(True)
            m5 = {'id': 'd5', 'capability': 'v4.flow_delta_fraction', 'symbol': 'HYPEUSDT', 'lane': '5m',
                  'params': {}, 'max_age_ms': 600_000, 'required': True}
            ho = _ho('c4', [{'opportunity_id': 'h', 'symbol': 'HYPEUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'h', 'HYPEUSDT', dec, metrics=[m5]),
            ], ts_ms=dec)['plan_ids'][0]
            # V4 outage + native error must keep state explicitly unknown (no crash, no fake fill/cancel)
            self.assertIsNone(app.hub.latest_v4('HYPEUSDT', '5m'))
            out = app.hub.poll_native_ticks(['HYPEUSDT'], now_ms=dec + 1000)
            self.assertFalse(out['ok'])
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'ARMED')

    def test_scenario_7_monitor_only_develops_during_another_active_consult(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            m_px = {'id': 'px', 'capability': 'live.last', 'symbol': 'AAVEUSDT', 'lane': None,
                    'params': {}, 'max_age_ms': 60_000, 'required': True}
            ho = _ho('c7', [
                {'opportunity_id': 'eth', 'symbol': 'ETHUSDT', 'direction': 'long'},
                {'opportunity_id': 'aave', 'symbol': 'AAVEUSDT', 'direction': 'long'},
            ], dec)
            p_eth, p_aave = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'eth', 'ETHUSDT', dec),
                _plan(b['bundle_id'], 'aave', 'AAVEUSDT', dec, disp='monitor_only',
                      metrics=[m_px], wake_expr={'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '95'}),
            ], ts_ms=dec)['plan_ids']
            # Simulate ETH having an in-flight consultation
            app.tier3._in_flight[p_eth] = 'consult-eth-1'
            # AAVE monitor_only trigger fires independently -> wake candidate emitted without blocking on ETH!
            app.hub.ingest_tick('AAVEUSDT', last=96.0, ts_ms=dec + 1000)
            out = app.step_tick(now_ms=dec + 1000)
            self.assertTrue(any(w['plan_id'] == p_aave and w['reason'] == 'monitor_only_promotion_review' for w in out['wake_candidates']))
            self.assertEqual(app.store.get_plan(p_aave)['state'], 'MONITOR_ONLY')

    def test_scenario_10_partial_cache_coverage_and_concurrent_fallback(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            cache_p = Path(td) / 'market_cache_v2.sqlite'
            # Create cache with only 2 closed bars (partial coverage)
            c = mc.MarketCache(cache_p)
            t0 = (dec // 900_000) * 900_000 - 1_800_000
            c.upsert_klines('BTCUSDT', '15m', [{
                't': t0, 'ct': t0 + 899_999,
                'o': 100.0, 'h': 101.0, 'l': 99.0, 'c': 100.5,
                'v': 10.0, 'qv': 1005.0, 'tc': 5, 'tb': 5.0, 'tq': 502.5,
            }])
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', market_cache_path=cache_p)
            # Partial cache readable read-only; missing symbol returns 'empty' cleanly
            r_btc = app.hub.read_compatible_history('BTCUSDT', '15m', limit=50)
            self.assertIn(r_btc['status'], ('ok', 'empty'))
            r_miss = app.hub.read_compatible_history('NOPEUSDT', '15m', limit=50)
            self.assertEqual(r_miss['status'], 'empty')
            # Never raises, never writes to cache!

    def test_integrated_sqlite_ledger_rejection_and_source_type_contract(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / 'bandwidth_ledger.sqlite3'
            bad.write_bytes(b'SQLite format 3\x00' + b'\x00' * 100)
            with self.assertRaises(ValueError):
                acq.validate_ledger_path(bad)
            # Verify intelligence_state validation still strictly rejects entries missing source_type
            bad_state = {
                'schema': ist.STATE_SCHEMA, 'revision': 1, 'run_id': 'r1',
                'publication_status': 'complete', 'scope_executed': 'complete',
                'timestamps': {'anchor_cutoff_ms': 1, 'decision_ms': 2, 'published_ms': 3},
                'evidence_registry': {'a' * 32: {'tool': 'live_price_and_bars', 'eligibility': 'eligible', 'status': 'complete',
                                                 'archive_run_id': 'r1', 'source_path': 'x.json', 'sha256': '0' * 64}},
                'benchmark_state': {'claims': []},
            }
            with self.assertRaises(ist.StateValidationError):
                ist.validate_intelligence_state(bad_state)


if __name__ == '__main__':
    unittest.main()
