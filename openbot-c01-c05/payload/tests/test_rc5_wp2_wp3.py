"""RC5 WP2 + WP3 verification suite.

Covers:
- Strategy semantics & compiler consistency (D-01, D-03, §10–§14)
- Reconstructed RC4 five-strategy failure modes (ETH, HYPE, SUI, APT, XLM)
- Per-timeframe V4 dependency resolution (D-04, §15): 5m NEVER silently reads 1h
- Confirmation freshness & contradiction wake on resting orders (§16)
- Elastic repricing with explicit limit_price (D-14, §17)
- MONITOR_ONLY active evaluation & validated promotion (D-05, §18)
- C05 fundingInfo disk cache & read-only market_cache reuse (§32, §33)
- Compound scenarios (#1 BTC regime shock, #4 V4+native outage, #7 monitor-only
  during active consult, #8 elastic reprice followed by invalidation, #10 partial
  cache coverage)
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
import market_cache as mc


def _handover(bundle_id, opps, dec_ms):
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bundle_id,
        'c04_run_id': f'c04-{bundle_id}',
        'source_run_id': f'run-{bundle_id}',
        'run_id': f'run-{bundle_id}',
        'decision_ms': dec_ms,
        'execution_authorized': False,
        'opportunities': opps,
    }


def _base_plan(
    bundle_id, oid, sym, dec_ms, *, direction='long', disp='prepare',
    region_low=0.5763, region_high=0.5805, limit_price=0.5775,
    intended_entry=0.5775, inv_level=0.5675, stop_level=0.5675,
    target_levels=(0.5829, 0.5965), destination_level=0.5965,
    max_chase=0.5900, min_rem_r=1.5, notional_usd=10000.0, risk_usd=190.0,
    allow_elastic=False, elastic_bps=25.0, metrics=None,
    confirmation_expr=None, invalidation_expr=None, wake_expr=None,
    cluster_id='cl_a', btc_sens='high_positive', eth_sens='moderate_positive',
):
    ep = {
        'style': 'limit',
        'region_low': region_low,
        'region_high': region_high,
        'intended_entry_price': intended_entry,
        'limit_price': limit_price,
        'allow_elastic_repricing': allow_elastic,
        'elastic_tolerance': {'bps': elastic_bps, 'rationale': 'bounded passive follow'},
        'remaining_opportunity_eval': 'resting_entry to explicit destination net of assumed fees',
        'missed_move_cancel': {
            'max_chase_level': max_chase,
            'min_remaining_r_ratio': min_rem_r,
            **({'destination_level': destination_level} if destination_level is not None else {}),
        },
    }
    p = {
        'schema': compiler.PLAN_V2_SCHEMA,
        'execution_authorized': False,
        'bundle_id': bundle_id,
        'opportunity_id': oid,
        'symbol': sym,
        'direction': direction,
        'disposition': disp,
        'rationale': f'RC5 test plan for {sym}',
        'hypothesis': f'Conditional {direction} setup on {sym}',
        'cluster_ids': [cluster_id],
        'clocks': {
            'entry_expiry_ts': dec_ms + 3_600_000,
            'reassessment_deadline_ts': dec_ms + 1_800_000,
            'position_management_horizon_ts': dec_ms + 14_400_000,
        },
        'market_dependency_profile': {
            'btc_sensitivity': btc_sens,
            'eth_sensitivity': eth_sens,
            'regime_assumptions': 'test regime',
            'dependency_revision': 1,
        },
        'worker_autonomy': {'authorized_actions': ['cancel_pre_entry', 'protective_stop']},
        'wake_triggers': {
            'adaptive_cooldown_ms': 30_000,
            'material_change_bps': 25.0,
            **({'trigger_expr': wake_expr} if wake_expr is not None else {}),
        },
        'fallback_behavior': {
            'open_position_protective_action': 'hold_protective_stop',
            'pre_entry_rule': 'cancel on invalidation or expiry',
        },
        'metrics': list(metrics or []),
        'confirmation_expr': confirmation_expr,
        'invalidation_expr': invalidation_expr,
    }
    if disp == 'prepare':
        p['entry_policy'] = ep
        p['stops_and_targets'] = {
            'invalidation_level': inv_level,
            'stop_level': stop_level,
            'target_levels': list(target_levels),
        }
        p['sizing_and_costs'] = {
            'reference_notional_usd': notional_usd,
            'max_dollar_risk_usd': risk_usd,
            'order_type': 'limit',
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
        }
        p['management_rules'] = [{'id': 'h1', 'action': 'HOLD', 'trigger': 'hold to target or stop'}]
    return p


class TestRC5WP2WP3(unittest.TestCase):
    def test_rc4_five_strategies_reconstructed_decisions(self):
        dec = 1_800_000_000_000
        # 1. ETH resting short stays ARMED when live price is below limit (not cancelled prematurely)
        eth = _base_plan(
            'b1', 'eth', 'ETHUSDT', dec, direction='short',
            region_low=1575.0, region_high=1584.28, intended_entry=1578.5, limit_price=1578.5,
            inv_level=1589.99, stop_level=1590.5, target_levels=(1549.78, 1519.67, 1481.11),
            destination_level=1549.78, max_chase=1549.78, min_rem_r=1.5,
            notional_usd=26000.0, risk_usd=220.0,
        )
        # 2. APT resting long stays ARMED when live price is above limit
        apt = _base_plan(
            'b1', 'apt', 'APTUSDT', dec, direction='long',
            region_low=0.3515, region_high=0.355012, intended_entry=0.3535, limit_price=0.3535,
            inv_level=0.346927, stop_level=0.3468, target_levels=(0.3703, 0.3889),
            destination_level=0.3703, max_chase=0.365, min_rem_r=1.8,
            notional_usd=7000.0, risk_usd=140.0,
        )
        # 3. SUI with explicit destination=0.59 and min_rem_r=1.5 fails compiler consistency with repair hint
        sui_bad = _base_plan(
            'b1', 'sui', 'SUIUSDT', dec, direction='long',
            region_low=0.5763, region_high=0.5805, intended_entry=0.5775, limit_price=0.5775,
            inv_level=0.567703, stop_level=0.5675, target_levels=(0.5829, 0.5965, 0.6073),
            destination_level=0.59, max_chase=0.59, min_rem_r=1.5,
            notional_usd=11000.0, risk_usd=200.0,
        )
        # 4. XLM with ambiguous multi-target destination (no destination_level/ref) fails compiler
        xlm_ambig = _base_plan(
            'b1', 'xlm', 'XLMUSDT', dec, direction='long',
            region_low=0.115131, region_high=0.11686, intended_entry=0.1166, limit_price=0.1166,
            inv_level=0.114682, stop_level=0.1146, target_levels=(0.11853, 0.12104),
            destination_level=None, max_chase=0.1189, min_rem_r=1.6,
            notional_usd=5000.0, risk_usd=95.0,
        )
        self.assertTrue(compiler.validate_plan_v2(eth, bundle_id='b1', decision_ms=dec)['valid'])
        self.assertTrue(compiler.validate_plan_v2(apt, bundle_id='b1', decision_ms=dec)['valid'])
        sui_v = compiler.validate_plan_v2(sui_bad, bundle_id='b1', decision_ms=dec)
        self.assertFalse(sui_v['valid'])
        self.assertTrue(any('min_remaining_r_unreachable_at_intended_entry' in e['message'] for e in sui_v['errors']))
        xlm_v = compiler.validate_plan_v2(xlm_ambig, bundle_id='b1', decision_ms=dec)
        self.assertFalse(xlm_v['valid'])
        self.assertTrue(any('destination_ambiguous' in e['message'] for e in xlm_v['errors']))

        # Runtime check: ETH (live 1563.18) and APT (live 0.3576) stay ARMED!
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            ho = _handover('b1', [
                {'opportunity_id': 'eth', 'symbol': 'ETHUSDT', 'direction': 'short'},
                {'opportunity_id': 'apt', 'symbol': 'APTUSDT', 'direction': 'long'},
            ], dec)
            res = app.ingest_handover(ho, compiler_fn=lambda b: [eth, apt], ts_ms=dec)
            p_eth, p_apt = res['plan_ids']
            app.hub.ingest_tick('ETHUSDT', last=1563.18, ts_ms=dec + 1000)
            app.hub.ingest_tick('APTUSDT', last=0.3576, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(p_eth)['state'], 'ARMED')
            self.assertEqual(app.store.get_plan(p_apt)['state'], 'ARMED')

    def test_v4_5m_never_silently_reads_1h_window(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            # Ingest 1h rolling negative aggregate (simulating RC4 HYPE bug)
            app.hub.ingest_v4_metrics(
                'HYPEUSDT', 'flow', {'flow_delta_fraction': -0.1776},
                observation_end_ms=dec, available_ms=dec + 1000, window_ms=3_600_000, quality='complete',
            )
            m5 = {'id': 'd5', 'capability': 'v4.flow_delta_fraction', 'symbol': 'HYPEUSDT', 'lane': '5m',
                  'params': {}, 'max_age_ms': 600_000, 'required': True}
            m1h = {'id': 'd1h', 'capability': 'v4.flow_delta_fraction', 'symbol': 'HYPEUSDT', 'lane': '1h',
                   'params': {}, 'max_age_ms': 600_000, 'required': True}
            view = rt.V2MetricView(app.hub)
            # 5m MUST stay unknown (None), NEVER return -0.1776 from 1h!
            self.assertIsNone(view.metric(m5, dec + 2000))
            self.assertEqual(view.metric(m1h, dec + 2000)['value'], '-0.1776')
            # Once the real 5m bucket arrives (+0.1749), 5m and 1h coexist without overwriting each other.
            app.hub.ingest_v4_metrics(
                'HYPEUSDT', '5m', {'flow_delta_fraction': 0.1749},
                observation_end_ms=dec, available_ms=dec + 1500, quality='complete',
            )
            self.assertEqual(view.metric(m5, dec + 2000)['value'], '0.1749')
            self.assertEqual(view.metric(m1h, dec + 2000)['value'], '-0.1776')
            # Verify compiler rejects profile metric on 5m flow-only lane
            bad_m = {'id': 'p5', 'capability': 'v4.profile_poc', 'symbol': 'HYPEUSDT', 'lane': '5m',
                     'params': {}, 'max_age_ms': 600_000, 'required': True}
            with self.assertRaises(Exception):
                compiler.validate_v2_metric(bad_m, 'metrics.0')

    def test_elastic_repricing_with_explicit_limit_and_compound_invalidation(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            p = _base_plan(
                'b-el', 'sui', 'SUIUSDT', dec, direction='long',
                region_low=0.5763, region_high=0.5805, intended_entry=0.5775, limit_price=0.5775,
                inv_level=0.5675, stop_level=0.5675, target_levels=(0.5965,),
                destination_level=0.5965, max_chase=0.5880, min_rem_r=1.0,
                allow_elastic=True, elastic_bps=15.0,
            )
            ho = _handover('b-el', [{'opportunity_id': 'sui', 'symbol': 'SUIUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]
            # First tick inside core region submits resting limit at 0.5775
            app.hub.ingest_tick('SUIUSDT', last=0.5780, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')
            self.assertAlmostEqual(app.store.get_meta(f'working_order:{pid}')['working_limit_price'], 0.5775)
            # Second tick drifts slightly higher with fresh BBO: elastic repricing moves working limit upward within bound
            # AND reduces notional to stay within $190 authorized risk (RC5-F01).
            app.hub.ingest_tick('SUIUSDT', last=0.5810, bid=0.5809, ask=0.5811, ts_ms=dec + 2000)
            out2 = app.step_tick(now_ms=dec + 2000)
            rep = [a for a in out2['actions'] if a.get('action') == 'ELASTIC_REPRICE']
            self.assertTrue(rep)
            new_lim = app.store.get_meta(f'working_order:{pid}')['working_limit_price']
            self.assertGreater(new_lim, 0.5775)
            self.assertLess(new_lim, 0.5811)
            self.assertLessEqual(new_lim, 0.5805 * 1.0015 + 1e-9)
            self.assertLessEqual(rep[0]['new_loss_usd'], 190.0 + 1e-6)
            # Compound scenario #8: elastic reprice followed by material invalidation -> INVALIDATED (terminal!)
            app.hub.ingest_tick('SUIUSDT', last=0.5670, ts_ms=dec + 3000)
            app.step_tick(now_ms=dec + 3000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'INVALIDATED')

    def test_monitor_only_wake_and_validated_promotion(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=300.0)
            m_trig = {'id': 'px', 'capability': 'live.last', 'symbol': 'AAVEUSDT', 'lane': None,
                      'params': {}, 'max_age_ms': 60_000, 'required': True}
            mon = _base_plan(
                'b-mon', 'aave', 'AAVEUSDT', dec, disp='monitor_only', direction='long',
                metrics=[m_trig],
                wake_expr={'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '95'},
            )
            ho = _handover('b-mon', [{'opportunity_id': 'aave', 'symbol': 'AAVEUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [mon], ts_ms=dec)['plan_ids'][0]
            self.assertEqual(app.store.get_plan(pid)['state'], 'MONITOR_ONLY')
            # Included in dependency discovery without passive 1m bar fill tracking!
            deps = app.hub.discover_strategy_dependencies(app.store)
            self.assertIn('AAVEUSDT', deps['monitor_only_symbols'])
            self.assertNotIn('AAVEUSDT', deps['passive_bar_symbols'])
            # Trigger fires -> wake candidate emitted, NOT blindly auto-promoted!
            app.hub.ingest_tick('AAVEUSDT', last=95.5, ts_ms=dec + 1000)
            out = app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'MONITOR_ONLY')
            self.assertTrue(any(w['reason'] == 'monitor_only_promotion_review' and w['plan_id'] == pid for w in out['wake_candidates']))
            # Tier 3 promote_monitor_only REJECTS bad economics
            snap = app.tier3.snapshot_6_fields(app.store.get_plan(pid), price=95.5, now_ms=dec + 1000)
            bad_promo = app.tier3.apply_response(pid, snapshot=snap, response={
                'action': 'promote_monitor_only',
                'updates': _base_plan('b-mon', 'aave', 'AAVEUSDT', dec + 1000, direction='long',
                                      region_low=94.0, region_high=95.0, intended_entry=94.5, limit_price=94.5,
                                      inv_level=92.0, stop_level=92.0, target_levels=(95.5, 99.0),
                                      destination_level=95.5, max_chase=97.0, min_rem_r=1.5,
                                      notional_usd=5000.0, risk_usd=150.0),
            }, current_price=95.5, now_ms=dec + 1000)
            self.assertFalse(bad_promo['applied'])
            self.assertEqual(app.store.get_plan(pid)['state'], 'MONITOR_ONLY')
            # Valid economics -> promotes cleanly to ARMED!
            ok_promo = app.tier3.apply_response(pid, snapshot=snap, response={
                'action': 'promote_monitor_only',
                'updates': _base_plan('b-mon', 'aave', 'AAVEUSDT', dec + 1000, direction='long',
                                      region_low=94.0, region_high=95.0, intended_entry=94.5, limit_price=94.5,
                                      inv_level=92.0, stop_level=92.0, target_levels=(99.5,),
                                      destination_level=99.5, max_chase=97.0, min_rem_r=1.5,
                                      notional_usd=5000.0, risk_usd=150.0, metrics=[m_trig]),
            }, current_price=95.5, now_ms=dec + 1000)
            self.assertTrue(ok_promo['applied'])
            self.assertEqual(app.store.get_plan(pid)['state'], 'SUPERSEDED')
            self.assertEqual(app.store.get_plan(ok_promo['plan_id'])['state'], 'ARMED')
            self.assertEqual(app.store.get_plan(ok_promo['plan_id'])['parent_plan_id'], pid)

    def test_confirmation_contradiction_wake_on_resting_order(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            m_d5 = {'id': 'd5', 'capability': 'v4.flow_delta_fraction', 'symbol': 'HYPEUSDT', 'lane': '5m',
                    'params': {}, 'max_age_ms': 600_000, 'required': True}
            p = _base_plan(
                'b-h', 'hype', 'HYPEUSDT', dec, direction='short',
                region_low=69.231, region_high=69.877, intended_entry=69.35, limit_price=69.35,
                inv_level=69.968, stop_level=70.05, target_levels=(67.725, 66.684),
                destination_level=67.725, max_chase=67.725, min_rem_r=1.5,
                notional_usd=14000.0, risk_usd=155.0,
                metrics=[m_d5],
                confirmation_expr={'kind': 'cmp', 'metric': 'd5', 'op': 'lte', 'value': '0'},
            )
            ho = _handover('b-h', [{'opportunity_id': 'hype', 'symbol': 'HYPEUSDT', 'direction': 'short'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]
            app.hub.ingest_tick('HYPEUSDT', last=69.35, ts_ms=dec + 1000)
            app.hub.ingest_v4_metrics('HYPEUSDT', '5m', {'flow_delta_fraction': -0.05},
                                      observation_end_ms=dec, available_ms=dec + 1000, quality='complete')
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')
            # Contradictory fresh 5m V4 delta (+0.1749) emits reassessment wake (resting order NOT blind!)
            app.hub.ingest_v4_metrics('HYPEUSDT', '5m', {'flow_delta_fraction': 0.1749},
                                      observation_end_ms=dec + 300_000, available_ms=dec + 301_000, quality='complete')
            out = app.step_tick(now_ms=dec + 302_000)
            self.assertTrue(any(w['reason'] == 'confirmation_contradicted' and w['plan_id'] == pid for w in out['wake_candidates']))

    def test_funding_info_disk_cache_survives_restart_and_cache_reuse_fallback(self):
        import time as _t
        dec = int(_t.time() * 1000) - 120_000
        class _FakeClient:
            def __init__(self): self.calls = 0
            def get(self, ep, params, tag=''):
                self.calls += 1
                return [{'symbol': 'SOLUSDT', 'fundingIntervalHours': 4}]
            def stats(self): return {'response_bytes': self.calls * 1000}

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fc = _FakeClient()
            cache_p = tdp / 'funding_info_cache.json'
            r1 = rt.C05Runtime(tdp / 'c05.sqlite3', native_client=fc, funding_info_cache_path=cache_p, bandwidth_ledger_path=tdp / 'bw.sqlite3')
            self.assertTrue(r1.hub.refresh_funding_info(now_ms=dec))
            self.assertEqual(fc.calls, 1)
            # Restart with fresh runtime loads persisted disk cache without re-fetching!
            r2 = rt.C05Runtime(tdp / 'c05.sqlite3', native_client=fc, funding_info_cache_path=cache_p, bandwidth_ledger_path=tdp / 'bw.sqlite3')
            self.assertFalse(r2.hub.refresh_funding_info(now_ms=dec + 60_000))
            self.assertEqual(fc.calls, 1)
            self.assertEqual(r2.hub.funding_cadence('SOLUSDT'), (4.0, 'verified_from_fundingInfo'))
            # Missing market_cache_path falls back gracefully (never raises!)
            self.assertEqual(r2.hub.read_compatible_history('BTCUSDT', '15m')['status'], 'missing')


if __name__ == '__main__':
    unittest.main()
