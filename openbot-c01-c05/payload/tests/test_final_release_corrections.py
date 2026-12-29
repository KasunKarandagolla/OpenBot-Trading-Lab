"""Final release (1.4.0-rc1) targeted regression tests for installer, C05 runtime & webhook recovery."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

HERE = Path(__file__).resolve().parent
PKG = HERE.parents[1]
RUNTIME = HERE.parent / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c04_offline as off
import c05_compiler as comp
import c05_runtime as rt
import c05_shadow as sh
import c05_state_store as st_mod
import c05_worker as wk_mod


def _plan(bundle_id, oid, sym, dec, *, direction='long', order_type='limit',
          region_low=100.0, region_high=101.0, inv_level=98.0, stop_level=98.0,
          target_level=110.0, risk_usd=100.0, notional_usd=2500.0, mgmt=None,
          metrics=None, conf=None, cluster_id='CL_A'):
    mets = metrics or [
        {'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True}
    ]
    return {
        'schema': comp.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': oid,
        'scenario_id': f'{oid}_s1',
        'symbol': sym,
        'direction': direction,
        'disposition': 'prepare',
        'cluster_id': cluster_id,
        'rationale': f'Release test plan for {sym}',
        'hypothesis': f'{sym} {direction} hypothesis',
        'clocks': {
            'entry_expiry_ts': dec + 4 * 3600_000,
            'reassessment_deadline_ts': dec + 2 * 3600_000,
            'position_management_horizon_ts': dec + 24 * 3600_000,
        },
        'entry_policy': {
            'style': 'retest',
            'region_low': region_low,
            'region_high': region_high,
            'elastic_tolerance': {'bps': 0.0, 'rationale': 'exact level'},
            'remaining_opportunity_eval': 'positive asymmetry',
            'missed_move_cancel': {'max_chase_level': 106.0, 'min_remaining_r_ratio': 0.5},
        },
        'stops_and_targets': {'invalidation_level': inv_level, 'stop_level': stop_level, 'target_levels': [target_level]},
        'sizing_and_costs': {
            'reference_notional_usd': notional_usd, 'max_dollar_risk_usd': risk_usd, 'order_type': order_type,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0, 'fee_source': 'assumed_config', 'verified_account_fees': None,
        },
        'market_dependency_profile': {
            'btc_sensitivity': 'high_positive', 'eth_sensitivity': 'moderate_positive',
            'regime_assumptions': 'BTC intact', 'shock_routing_hints': ['reassess'], 'dependency_revision': 1,
        },
        'metrics': mets,
        'confirmation_expr': conf or {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': str(int(region_low))},
        'invalidation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'lt', 'value': str(int(inv_level))},
        'management_rules': mgmt or [
            {'id': 'tp1', 'action': 'PARTIAL_EXIT', 'fraction': 0.5,
             'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '108'}},
        ],
        'worker_autonomy': {'authorized_actions': ['enter_in_region', 'exit_stop', 'exit_target']},
        'wake_triggers': {'conditions': ['shock'], 'adaptive_cooldown_ms': 30_000, 'material_change_bps': 40.0},
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop', 'pre_entry_action': 'hold_tier1_only', 'pre_entry_rule': 'Tier 1 only'},
        'execution_authorized': False,
    }


def _handover(bid, opps, dec):
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bid,
        'c04_run_id': f'c04-{bid}',
        'source_run_id': f'src-{bid}',
        'state_revision': 1,
        'decision_ms': dec,
        'opportunities': opps,
        'execution_authorized': False,
    }


class FinalReleaseCorrectionsTests(unittest.TestCase):
    def test_packaging_launcher_and_short_temp_names(self):
        reqs = (HERE.parent / 'requirements.txt').read_text(encoding='utf-8')
        self.assertIn('websockets', reqs)
        launcher = (RUNTIME / 'c05_monitor.cmd').read_text(encoding='utf-8')
        self.assertIn('c05_worker.py', launcher)
        self.assertNotIn('c05_monitor.py', launcher)
        skill = (HERE.parent / 'skills' / 'openbot-strategy-compilation' / 'SKILL.md').read_text(encoding='utf-8')
        self.assertNotIn('land in **P05**', skill)
        self.assertIn('structured Kleene 3-valued `when` AST', skill)
        # Verify c04_offline.write_bundle works with very long bundle directory names on Windows
        with tempfile.TemporaryDirectory() as td:
            long_dest = Path(td) / ('c04-bundle-' + 'x' * 70)
            dummy_obj = {'schema': 'openbot-c04-handover-v1-draft', 'source_run_id': 'src-1',
                         'source_cutoff_ms': 1_800_000_000_000, 'decision_ms': 1_800_000_060_000,
                         'comparison_summary': 'test', 'zero_preparation_rationale': 'none needed', 'opportunities': []}
            dummy_rec = {'status': 'offline_draft_only', 'production_routable': False,
                         'requested_preparation_count': 0,
                         'blocking_evidence_and_geometry': [], 'routing_contract_blockers': [],
                         'opportunities': []}
            man = off.write_bundle(long_dest, dummy_obj, dummy_rec)
            self.assertEqual(man['status'], 'offline_draft_only')
            self.assertTrue((long_dest / 'bundle_receipt.json').is_file())

    def test_passive_limit_never_silently_becomes_taker_market_order(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            ho = _handover('c04b-lim', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'o1', 'BTCUSDT', dec, order_type='limit', region_low=100.0, region_high=101.0)
            ], ts_ms=dec)['plan_ids'][0]

            # 1. Quote-only tick (no bar) -> MUST NOT fill as market taker!
            # Enters SIM_ORDER_SUBMITTED and awaits post-activation executed bar evidence.
            app.hub.ingest_tick('BTCUSDT', last=100.5, bid=100.4, ask=100.6, observation_ms=dec + 1000, available_ms=dec + 1000)
            r1 = app.step_tick(now_ms=dec + 1000)
            self.assertIsNone(app.store.get_open_position(pid))
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')
            self.assertTrue(any(a['action'] == 'limit_waiting_bar_evidence' for a in r1['actions']))

            # 2. Quote-only pseudo-bar rejected conservatively
            qbar = sh.evaluate_passive_limit_fill(direction='long', limit_price=101.0, bar={'h': 102.0, 'l': 99.0, 'evidence_kind': 'quote_only'})
            self.assertFalse(qbar['filled'])
            self.assertEqual(qbar['fill_status'], 'waiting_bar_evidence')

            # 3. Genuine post-activation executed bar trading through limit_price (101.0) fills passively as maker
            app.hub.ingest_tick('BTCUSDT', last=100.5, observation_ms=dec + 2000, available_ms=dec + 2000,
                                bar={'t': dec + 1200, 'ct': dec + 2000, 'o': 101.2, 'h': 101.5, 'l': 100.2, 'c': 100.5, 'v': 100.0})
            app.step_tick(now_ms=dec + 2000)
            pos = app.store.get_open_position(pid)
            self.assertIsNotNone(pos)
            assump = json.loads(pos['assumptions_json'])
            self.assertEqual(assump['slippage_model'], 'passive_limit')
            self.assertEqual(assump['applied_fee_bps'], 2.0)

    def test_v2_metric_view_aliases_temporal_cross_and_open_mgmt_plan_metrics(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            # RC5 D-04/§15: Window-scoped V4 lookup — a 1h/generic 'flow' record MUST NOT silently answer a '5m' request!
            app.hub.ingest_v4_metrics('BTCUSDT', 'flow', {'flow_delta_fraction': -0.99},
                                      observation_end_ms=dec, available_ms=dec + 1000, window_ms=3_600_000, quality='complete')
            app.hub.ingest_v4_metrics('BTCUSDT', '5m', {'flow_delta_fraction': -0.05},
                                      observation_end_ms=dec - 300_000, available_ms=dec - 299_000, quality='complete')
            app.hub.ingest_v4_metrics('BTCUSDT', '5m', {'flow_delta_fraction': 0.08},
                                      observation_end_ms=dec, available_ms=dec + 1000, quality='complete')
            app.hub.ingest_funding_info([{'symbol': 'SOLUSDT', 'fundingIntervalHours': 4}], fetched_ms=dec)
            app.hub.ingest_funding_snapshot('SOLUSDT', last_funding_rate=0.0002, mark_price=100.0,
                                            next_funding_time_ms=dec + 3600_000, observation_ms=dec, available_ms=dec + 500)
            app.hub.ingest_funding_snapshot('ETHUSDT', last_funding_rate=0.0001, mark_price=2000.0,
                                            next_funding_time_ms=dec + 3600_000, observation_ms=dec, available_ms=dec + 500)
            self.assertEqual(app.hub.funding_cadence('SOLUSDT', now_ms=dec), (4.0, 'verified_from_fundingInfo'))
            self.assertEqual(app.hub.funding_cadence('ETHUSDT', now_ms=dec), (None, 'unverified_omitted_from_fundingInfo'))
            self.assertEqual(
                app.hub.funding_cadence('ETHUSDT', allow_documented_exchange_default=True, now_ms=dec),
                (8.0, 'documented_exchange_default_unverified'),
            )

            view = rt.V2MetricView(app.hub, plan_metrics={'remaining_r_ratio': 0.4})
            m_flow = {'id': 'f', 'capability': 'v4.flow_delta_fraction', 'symbol': 'BTCUSDT', 'lane': '5m', 'params': {}, 'max_age_ms': 600_000, 'required': True}
            self.assertEqual(view.metric(m_flow, dec + 2000)['value'], '0.08')
            self.assertTrue(view.cross(m_flow, dec + 2000, 'above', '0'))
            self.assertFalse(view.cross(m_flow, dec + 2000, 'below', '0'))

            m_fund = {'id': 'fr', 'capability': 'snapshot.funding_rate', 'symbol': 'SOLUSDT', 'lane': None, 'params': {}, 'max_age_ms': 600_000, 'required': True}
            self.assertAlmostEqual(float(view.metric(m_fund, dec + 2000)['value']), 0.0002, places=8)

            # Open-position management rule using `plan.remaining_r_ratio` triggers EXIT automatically
            ho = _handover('c04b-pm', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'o1', 'BTCUSDT', dec, order_type='market', stop_level=98.0, target_level=106.0,
                      metrics=[
                          {'id': 'px', 'capability': 'live.last', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True},
                          {'id': 'rr', 'capability': 'plan.remaining_r_ratio', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True},
                      ],
                      mgmt=[{'id': 'exit_low_r', 'action': 'EXIT', 'when': {'kind': 'cmp', 'metric': 'rr', 'op': 'lt', 'value': '0.5'}}])
            ], ts_ms=dec)['plan_ids'][0]
            app.hub.ingest_tick('BTCUSDT', last=100.5, observation_ms=dec + 1000, available_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_POSITION_OPEN')
            # Move price near target (105.0 -> room ~1.0, risk ~7.0 -> R < 0.5)
            app.hub.ingest_tick('BTCUSDT', last=105.0, observation_ms=dec + 2000, available_ms=dec + 2000)
            app.step_tick(now_ms=dec + 2000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_CLOSED')

    def test_executable_mgmt_rejects_free_text_and_fork_validates_contract_and_lineage(self):
        dec = 1_800_000_000_000
        # 1. Free-text trigger rejected for executable management action, accepted for HOLD/REASSESS
        bad = _plan('c04b-x', 'o1', 'BTCUSDT', dec, mgmt=[{'id': 't1', 'action': 'PARTIAL_EXIT', 'fraction': 0.5, 'trigger': 'px >= 108'}])
        vr = comp.validate_plan_v2(bad, bundle_id='c04b-x', decision_ms=dec)
        self.assertFalse(vr['valid'])
        self.assertTrue(any('management_rules.0.when' in e['path'] for e in vr['errors']))

        ok_hold = _plan('c04b-x', 'o1', 'BTCUSDT', dec, mgmt=[{'id': 'h1', 'action': 'HOLD', 'trigger': 'await structure'}])
        self.assertTrue(comp.validate_plan_v2(ok_hold, bundle_id='c04b-x', decision_ms=dec)['valid'])

        # 2. Lineage cumulative risk across parent closed loss + fork + child revision + consultation context
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=400.0, max_cluster_risk_usd=200.0)
            ho = _handover('c04b-ln', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'o1', 'BTCUSDT', dec, order_type='market', risk_usd=160.0, notional_usd=5000.0, stop_level=98.0)
            ], ts_ms=dec)['plan_ids'][0]

            # Consultation packet MUST include portfolio_risk_capacity + exposure_lineage_risk (with fresh evidence!)
            app.hub.ingest_tick('BTCUSDT', last=100.0, observation_ms=dec + 500, available_ms=dec + 500)
            prep = app.tier3.prepare_async_consultation(pid, reason='imminent_entry', episode_key='ep1', now_ms=dec + 500)
            self.assertTrue(prep['ready'])
            self.assertIn('portfolio_risk_capacity', prep['packet'])
            self.assertEqual(prep['packet']['portfolio_risk_capacity']['max_portfolio_risk_usd'], 400.0)
            self.assertEqual(prep['packet']['portfolio_risk_capacity']['max_cluster_risk_usd'], 200.0)
            self.assertIn('exposure_lineage_risk', prep['packet'])

            # Open position and close partial loss ($60 loss) -> cumulative loss stays in lineage after fork!
            app.hub.ingest_tick('BTCUSDT', last=100.0, observation_ms=dec + 1000, available_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            pos = app.store.get_open_position(pid)
            app.shadow.exit_position(position_id=pos['position_id'], event_id='part_loss', exit_price=97.6, fraction=0.5, reason='partial_stop', ts_ms=dec + 2000)
            lin = app.store.get_lineage_risk_summary(app.store.get_plan(pid)['exposure_lineage_id'])
            self.assertGreater(lin['realized_loss_usd'], 50.0)

            # Invalid fork rejected by full V2 validation BEFORE touching state store (price above invalidation)
            snap = app.tier3.snapshot_6_fields(app.store.get_plan(pid), price=98.5, now_ms=dec + 2500)
            bad_fork = _plan('c04b-ln', 'o1_bad', 'BTCUSDT', dec, mgmt=[{'id': 'tp', 'action': 'EXIT', 'trigger': 'free text'}])
            res_bad = app.tier3.apply_response(pid, snapshot=snap, response={'action': 'fork_new_plan', 'new_plan': bad_fork}, current_price=98.5, now_ms=dec + 2500)
            self.assertFalse(res_bad['applied'])
            self.assertEqual(res_bad['validation']['status'], 'invalid_fork_contract')

            # Fork widening stop so cumulative lineage risk > $100 MUST raise RiskInvariantError!
            wide_fork = _plan('c04b-ln', 'o1_wide', 'BTCUSDT', dec, risk_usd=100.0, notional_usd=800.0, stop_level=90.0)
            with self.assertRaises(st_mod.RiskInvariantError):
                app.store.fork_plan_with_position_continuity(
                    pid, expected_revision=app.store.get_plan(pid)['plan_revision'],
                    new_plan=wide_fork, thesis_change_reason='widen_attempt', ts_ms=dec + 2600,
                )

    def test_failed_webhook_is_recorded_and_retried_without_stranding_request(self):
        attempts = []

        class FlakyHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                self.rfile.read(length)
                attempts.append(1)
                self.send_response(503 if len(attempts) == 1 else 202)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        srv = HTTPServer(('127.0.0.1', 0), FlakyHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            dec = 1_800_000_000_000
            with tempfile.TemporaryDirectory() as td:
                app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
                worker = wk_mod.C05WorkerLoop(app, webhook_url=f'http://127.0.0.1:{port}/hook', webhook_secret='sec')
                try:
                    enq = worker.enqueue_tier2_for_host(shock_summary='BTC -250 bps', btc_move_bps=-250.0, eth_move_bps=-200.0, now_ms=dec)
                    # Wait briefly for first background delivery (returns 503)
                    deadline = time.time() + 5.0
                    while time.time() < deadline:
                        r = app.store.get_host_request(enq['request_id'])
                        if r['webhook_attempts'] >= 1:
                            break
                        time.sleep(0.05)
                    r1 = app.store.get_host_request(enq['request_id'])
                    self.assertEqual(r1['status'], 'pending')
                    self.assertIsNone(r1['webhook_delivered_ms'])
                    self.assertGreaterEqual(r1['webhook_attempts'], 1)
                    self.assertTrue(r1['webhook_last_error'])

                    # Retry after 61s succeeds (returns 202) and marks webhook_delivered_ms!
                    step = worker.run_once(now_ms=dec + 61_000)
                    self.assertIn(enq['request_id'], step['retried_webhooks'])
                    deadline = time.time() + 5.0
                    while time.time() < deadline:
                        r2 = app.store.get_host_request(enq['request_id'])
                        if r2['webhook_delivered_ms'] is not None:
                            break
                        time.sleep(0.05)
                    r2 = app.store.get_host_request(enq['request_id'])
                    self.assertIsNotNone(r2['webhook_delivered_ms'])
                    self.assertIsNone(r2['webhook_last_error'])
                    self.assertGreaterEqual(len(attempts), 2)
                finally:
                    worker.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_funding_cadence_unknown_when_funding_info_not_fetched(self):
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            app.hub.ingest_funding_snapshot('BTCUSDT', last_funding_rate=0.0001, mark_price=50000.0,
                                            next_funding_time_ms=1_800_000_000_000)
            f = app.hub.latest_funding('BTCUSDT')
            self.assertIsNone(f['cadence_hours'])
            self.assertEqual(f['cadence_source'], 'unknown_fundingInfo_not_fetched')


if __name__ == '__main__':
    unittest.main()
