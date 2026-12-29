"""Integrated RC6 verification suite covering WP1–WP7 acceptance criteria.

Exercises real state transitions, SQLite transactions, schema-aware nested merges,
working-order risk reservations, WLD/LINK/HYPE/1000PEPE/MON/AAVE/TRUMP RC5 replay
cases, dynamic WS tiering & rolling REST budgets, Collector V4 derived analytics,
C04 auto-revision & tolerance hygiene, compiler semantic fidelity, intelligent
cross-run reconciliation, full simulated execution lifecycle, and isolated
1.4.0-rc6 installation. Maintains execution_authorized=False throughout.
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PAYLOAD_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = PAYLOAD_ROOT / 'runtime'
RT = RUNTIME_DIR
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import analytical_microstructure as am
import c03_acquisition as acq
import c04_economics as c04econ
import c04_handover as c04ho
import c05_compiler as comp
import c05_decision_evidence as dec_ev
import c05_engine as eng
import c05_runtime as rt
import c05_schema as ws1
import c05_semantics as sem
import c05_shadow as sh
import c05_state_store as st
import c05_worker as wk
import comp01_core as core


def _make_v2_plan(
    *,
    bundle_id: str,
    opp_id: str,
    symbol: str,
    dec_ms: int,
    direction: str = 'short',
    disposition: str = 'prepare',
    rlo: float = 0.2607,
    rhi: float = 0.2660,
    limit_price: float = 0.2640,
    stop_level: float = 0.2690,
    invalidation_level: float = 0.2690,
    targets: tuple = (0.25075,),
    max_chase: float = 0.2580,
    min_r: float = 1.5,
    notional: float = 8000.0,
    risk_usd: float = 220.0,
    allow_elastic: bool = False,
    elastic_bps: float = 15.0,
    cluster_id: str = 'cluster_high_beta_alts',
    conflict_group: str | None = None,
    priority_rank: int | None = 1,
    metrics: list | None = None,
    conf_expr: dict | None = None,
    inv_expr: dict | None = None,
    wake_expr: dict | None = None,
    book: str = 'tactical',
    structural_lane: str = '1h',
    contradiction_reassess_ms: int = 0,
) -> dict:
    return {
        'schema': comp.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': opp_id,
        'scenario_id': f'{opp_id}_s1',
        'symbol': symbol,
        'direction': direction,
        'disposition': disposition,
        'hypothesis': f'{symbol} {direction} structural test thesis',
        'rationale': f'{symbol} {direction} individualized RC6 test rationale',
        'expected_development': 'Retest into value then continuation toward structural destination',
        'cluster_ids': [cluster_id],
        'conflict_group': conflict_group,
        'priority_rank': priority_rank,
        'horizon_profile': {'book': book, 'structural_lane': structural_lane},
        'entry_policy': {
            'style': 'retest',
            'region_low': rlo,
            'region_high': rhi,
            'intended_entry_price': limit_price,
            'limit_price': limit_price,
            'allow_elastic_repricing': allow_elastic,
            'elastic_tolerance': {'bps': elastic_bps, 'ticks': 2, 'rationale': 'bounded passive follow within R guard'},
            'remaining_opportunity_eval': 'net_r_to_destination',
            'confirmation_mode': 'mandatory',
            'missed_move_cancel': {
                'max_chase_level': max_chase,
                'min_remaining_r_ratio': min_r,
                'destination_level': float(targets[-1]),
            },
        },
        'stops_and_targets': {
            'stop_level': stop_level,
            'invalidation_level': invalidation_level,
            'target_levels': list(targets),
            'primary_destination': float(targets[-1]),
        },
        'sizing_and_costs': {
            'reference_notional_usd': notional,
            'max_dollar_risk_usd': risk_usd,
            'order_type': 'limit',
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
        },
        'clocks': {
            'entry_expiry_ts': dec_ms + 6 * 3_600_000,
            'reassessment_deadline_ts': dec_ms + 4 * 3_600_000,
            'position_management_horizon_ts': dec_ms + 24 * 3_600_000,
        },
        'market_dependency_profile': {
            'btc_sensitivity': 'moderate_positive',
            'eth_sensitivity': 'moderate_positive',
            'regime_assumptions': 'BTC below 50k resistance with narrow altcoin breadth',
            'shock_routing_hints': ['reassess_on_btc_breakout'],
            'dependency_revision': 1,
        },
        'metrics': metrics or [],
        'confirmation_expr': conf_expr,
        'invalidation_expr': inv_expr,
        'management_rules': [
            {
                'id': 'tp1_move_be',
                'action': 'MOVE_PROTECTION',
                'stop_policy': {'mode': 'breakeven_plus_fees', 'offset_bps': 0.0},
                'when': {'kind': 'cmp', 'metric': 'p_last', 'op': 'lte' if direction == 'short' else 'gte',
                         'value': str(round((limit_price + targets[0]) / 2.0, 6))},
            }
        ] if metrics and any(m.get('id') == 'p_last' for m in metrics) else [
            {'id': 'hold_default', 'action': 'HOLD', 'trigger': 'until target or stop'}
        ],
        'worker_autonomy': {
            'authorized_actions': ['hold_resting_limit', 'cancel_missed_move', 'stop_exit'],
            'contradiction_reassess_ms': contradiction_reassess_ms,
            'wake_on_reprice_defer': False,
        },
        'wake_triggers': {
            'adaptive_cooldown_ms': 300_000,
            'trigger_expr': wake_expr,
        },
        'fallback_behavior': {
            'open_position_protective_action': 'hold_protective_stop',
            'pre_entry_rule': 'hold resting Tier-1 rules and cancel on invalidation or expiry',
            'pre_entry_action': 'hold_tier1_only',
        },
        'execution_authorized': False,
    }


def _handover(bundle_id: str, opps: list[dict], dec_ms: int) -> dict:
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bundle_id,
        'source_run_id': f'src-{bundle_id}',
        'c04_run_id': f'c04-{bundle_id}',
        'state_revision': 1,
        'decision_ms': dec_ms,
        'opportunities': opps,
        'execution_authorized': False,
    }


class TestWP1CorrectnessAndTransactions(unittest.TestCase):
    """7.01, 7.02: Partial nested revisions across all 8 sections, reservation conservation, WLD replay."""

    def test_partial_nested_revise_plan_all_8_sections_and_step_tick(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=1000.0, max_cluster_risk_usd=500.0)
            m_last = {'id': 'p_last', 'capability': 'live.last', 'symbol': 'WLDUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}
            p = _make_v2_plan(bundle_id='b-wp1', opp_id='wld', symbol='WLDUSDT', dec_ms=dec, metrics=[m_last])
            pid = app.ingest_handover(_handover('b-wp1', [{'opportunity_id': 'wld', 'symbol': 'WLDUSDT', 'direction': 'short'}], dec),
                                      compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]
            app.hub.ingest_tick('WLDUSDT', last=0.2640, bid=0.2639, ask=0.2641, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')

            # Fuzz single-key partial updates across ALL 8 nested sections + nested sub-dicts!
            partial_updates = [
                {'entry_policy': {'allow_elastic_repricing': False}},
                {'entry_policy': {'elastic_tolerance': {'bps': 8.0}}},
                {'entry_policy': {'missed_move_cancel': {'min_remaining_r_ratio': 1.4}}},
                {'stops_and_targets': {'stop_level': 0.2688}},
                {'sizing_and_costs': {'max_dollar_risk_usd': 210.0}},
                {'clocks': {'reassessment_deadline_ts': dec + 5 * 3_600_000}},
                {'market_dependency_profile': {'btc_sensitivity': 'high_positive'}},
                {'market_dependency_profile': {'dependency_revision': 1, 'eth_sensitivity': 'inverse'}},  # must STILL bump monotonically!
                {'worker_autonomy': {'contradiction_reassess_ms': 120_000}},
                {'wake_triggers': {'adaptive_cooldown_ms': 600_000}},
                {'fallback_behavior': {'pre_entry_action': 'cancel_pre_entry'}},
            ]
            t = dec + 2000
            dep_revs_seen = [1]
            for idx, upd in enumerate(partial_updates):
                t += 1000
                prec = app.store.get_plan(pid)
                snap = app.tier3.snapshot_6_fields(prec, price=0.2640, data_freshness_ok=True, now_ms=t)
                res = app.tier3.apply_response(
                    pid, snapshot=snap,
                    response={'action': 'revise_plan', 'updates': upd, 'reason': f'partial_{idx}'},
                    current_price=0.2640, data_freshness_ok=True, now_ms=t,
                )
                self.assertTrue(res['applied'], f'failed partial update {idx}: {res}')
                after = app.store.get_plan(pid)
                # Untouched sibling keys preserved!
                self.assertEqual(after['plan']['entry_policy']['region_low'], 0.2607)
                self.assertEqual(after['plan']['entry_policy']['region_high'], 0.2660)
                self.assertEqual(after['plan']['entry_policy']['elastic_tolerance']['ticks'], 2)
                self.assertEqual(after['plan']['stops_and_targets']['target_levels'], [0.25075])
                self.assertEqual(after['plan']['sizing_and_costs']['reference_notional_usd'], 8000.0)
                if 'market_dependency_profile' in upd:
                    dep_revs_seen.append(after['dependency']['dependency_revision'])
                # Real worker tick execution must NEVER KeyError!
                app.hub.ingest_tick('WLDUSDT', last=0.2640, bid=0.2639, ask=0.2641, ts_ms=t + 500)
                app.step_tick(now_ms=t + 500)

            self.assertEqual(dep_revs_seen, [1, 2, 3], 'dependency_revision must be strictly monotonic')
            # Reservation synced with reduced working-order risk ($210) and STILL ACTIVE!
            cap = app.portfolio.risk_capacity_summary()
            self.assertAlmostEqual(cap['working_order_risk_usd'], 210.0)
            self.assertAlmostEqual(cap['committed_position_risk_usd'], 0.0)
            self.assertAlmostEqual(cap['available_portfolio_risk_usd'], 790.0)

    def test_wld_replay_reservation_retention_classification_and_dedup(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=500.0, max_cluster_risk_usd=300.0)
            m_d5 = {'id': 'wld_d5', 'capability': 'v4.flow_delta_fraction', 'symbol': 'WLDUSDT', 'lane': '5m',
                    'params': {'window_ms': 300_000}, 'max_age_ms': 600_000, 'required': True}
            p = _make_v2_plan(
                bundle_id='b-wld', opp_id='wld', symbol='WLDUSDT', dec_ms=dec,
                metrics=[m_d5], conf_expr={'kind': 'cmp', 'metric': 'wld_d5', 'op': 'lte', 'value': '0'},
                allow_elastic=True, elastic_bps=15.0, min_r=1.5,
                rlo=0.2607, rhi=0.2660, limit_price=0.2640, stop_level=0.2690, targets=(0.25075,),
                contradiction_reassess_ms=60_000,
            )
            # Bypass compile-time elastic check by ingesting directly as stored plan to replay live RC5 WLD episode!
            pid = app.store.commit_handover_plans(
                bundle_id='b-wld', c04_run_id='c04-wld', state_revision=1,
                plans=[{**p, 'plan_id': comp._plan_key('b-wld', 'wld', 'wld_s1')}], ts_ms=dec,
            )['plan_ids'][0]

            w = wk.C05WorkerLoop(app, agent_id='agent-rc6-test')
            try:
                app.hub.ingest_tick('WLDUSDT', last=0.2640, bid=0.2639, ask=0.2641, ts_ms=dec + 1000)
                app.hub.ingest_v4_metrics('WLDUSDT', '5m', {'flow_delta_fraction': -0.25},
                                          observation_end_ms=dec, available_ms=dec + 1000, window_ms=300_000, quality='complete')
                w.run_once(now_ms=dec + 1000)
                self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')
                self.assertAlmostEqual(app.portfolio.risk_capacity_summary()['working_order_risk_usd'], 220.0)

                # 10 ticks where elastic reprice fails R-guard -> routine auto-hold (0 LLM wakes!), <=1 defer evidence row!
                for i in range(10):
                    ti = dec + 2000 + i * 2000
                    app.hub.ingest_tick('WLDUSDT', last=0.2615, bid=0.2614, ask=0.2616, ts_ms=ti)
                    out = w.run_once(now_ms=ti)
                    self.assertEqual(len(out['dispatched_wakes']), 0, 'routine R-guard defer must not wake LLM')

                # 5 ticks where confirmation contradicts briefly (< 60s persistence) -> blocked, reservation ACTIVE, 0 sim_fill!
                app.hub.ingest_v4_metrics('WLDUSDT', '5m', {'flow_delta_fraction': 0.30},
                                          observation_end_ms=dec + 25_000, available_ms=dec + 25_000, window_ms=300_000, quality='complete')
                for j in range(5):
                    tj = dec + 26_000 + j * 2000
                    app.hub.ingest_tick('WLDUSDT', last=0.2615, bid=0.2614, ask=0.2616, ts_ms=tj)
                    w.run_once(now_ms=tj)
                    # Reservation MUST stay ACTIVE continuously while SIM_ORDER_SUBMITTED!
                    self.assertAlmostEqual(app.portfolio.risk_capacity_summary()['working_order_risk_usd'], 220.0)

                evs = app.store.list_decision_evidence(plan_id=pid, limit=100)
                kinds = [e['decision_kind'] for e in evs]
                self.assertNotIn('sim_fill', kinds, 'FILL_BLOCKED must NEVER be misclassified as sim_fill')
                self.assertNotIn('material_revision', kinds, 'ELASTIC_REPRICE_DEFERRED must NEVER be misclassified as material_revision')
                self.assertLessEqual(kinds.count('reprice_deferred'), 1)
                self.assertLessEqual(kinds.count('fill_blocked'), 1)
                self.assertLessEqual(kinds.count('confirmation_contradicted'), 1)
            finally:
                w.close()

    def test_shadow_fill_enforces_active_reservation_inside_transaction(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            p = _make_v2_plan(bundle_id='b-res', opp_id='o1', symbol='ETHUSDT', dec_ms=dec,
                              rlo=1570.0, rhi=1580.0, limit_price=1574.0, stop_level=1604.0, invalidation_level=1604.0,
                              targets=(1522.0,), max_chase=1550.0, notional=10000.0, risk_usd=250.0)
            pid = app.ingest_handover(_handover('b-res', [{'opportunity_id': 'o1', 'symbol': 'ETHUSDT', 'direction': 'short'}], dec),
                                      compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]
            app.store.transition_plan(pid, 'SIM_ORDER_SUBMITTED', expected_revision=1, reason='test', ts_ms=dec + 100)
            # No active reservation -> transactional RiskInvariantError!
            with self.assertRaises(st.RiskInvariantError):
                app.shadow.open_or_fill_position(
                    plan_id=pid, event_id='bad-fill-1', fill_price=1574.0,
                    fill_notional_usd=5000.0, target_notional_usd=10000.0,
                    stop_level=1604.0, is_maker=True, require_active_reservation=True, ts_ms=dec + 200,
                )
            # Reserve properly -> fill succeeds!
            self.assertTrue(app.portfolio.try_reserve_for_entry(app.store.get_plan(pid), ts_ms=dec + 250)['reserved'])
            fres = app.shadow.open_or_fill_position(
                plan_id=pid, event_id='good-fill-1', fill_price=1574.0,
                fill_notional_usd=5000.0, target_notional_usd=10000.0,
                stop_level=1604.0, is_maker=True, require_active_reservation=True, ts_ms=dec + 300,
            )
            self.assertEqual(fres['status'], 'filled')
            self.assertEqual(fres['plan_state'], 'SIM_PARTIAL_FILL')
            cap = app.portfolio.risk_capacity_summary()
            self.assertAlmostEqual(cap['committed_position_risk_usd'], 250.0)
            self.assertAlmostEqual(cap['working_order_risk_usd'], 0.0)


class TestWP2AcquisitionWsAndSupervision(unittest.TestCase):
    """RED-01 through RED-06, rolling REST renewal, tiered WS, dynamic SUBSCRIBE/UNSUBSCRIBE, honest incomplete coverage."""

    def test_tiered_ws_streams_dynamic_sub_diff_and_mark_price_frame(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            p_mon = _make_v2_plan(bundle_id='b-ws', opp_id='mon', symbol='MONUSDT', dec_ms=dec,
                                  direction='long', disposition='monitor_only',
                                  rlo=0.50, rhi=0.55, limit_price=0.52, stop_level=0.45, invalidation_level=0.45,
                                  targets=(0.70,), max_chase=0.60, risk_usd=0.0)
            p_act = _make_v2_plan(bundle_id='b-ws', opp_id='hype', symbol='HYPEUSDT', dec_ms=dec,
                                  direction='short', disposition='prepare',
                                  rlo=68.8, rhi=69.3, limit_price=69.05, stop_level=70.05, invalidation_level=70.05,
                                  targets=(66.8,), max_chase=68.12, notional=10000.0, risk_usd=200.0)
            pids = app.ingest_handover(
                _handover('b-ws', [
                    {'opportunity_id': 'mon', 'symbol': 'MONUSDT', 'direction': 'long'},
                    {'opportunity_id': 'hype', 'symbol': 'HYPEUSDT', 'direction': 'short'},
                ], dec),
                compiler_fn=lambda b: [p_mon, p_act], ts_ms=dec,
            )['plan_ids']
            hype_pid = next(pid for pid in pids if app.store.get_plan(pid)['symbol'] == 'HYPEUSDT')
            app.store.transition_plan(hype_pid, 'SIM_ORDER_SUBMITTED', expected_revision=1, reason='active', ts_ms=dec + 100)

            deps = app.hub.discover_strategy_dependencies(app.store)
            # Active limit HYPE -> @bookTicker + @kline_1m; MONITOR_ONLY MON + passive BTC/ETH -> @markPrice@1s!
            self.assertIn('HYPEUSDT', deps['book_ticker_symbols'])
            self.assertIn('HYPEUSDT', deps['passive_bar_symbols'])
            self.assertNotIn('MONUSDT', deps['book_ticker_symbols'])
            self.assertIn('MONUSDT', deps['mark_price_symbols'])
            # RED-04: Passive limit HYPE does NOT poll L2 unless L2 metric declared!
            self.assertNotIn('HYPEUSDT', deps['l2_marketable_symbols'])

            ws = wk.BinanceBookTickerWS(
                app.hub,
                lambda: app.hub.book_ticker_symbols(app.store),
                kline_symbols_fn=lambda: app.hub.passive_bar_symbols(app.store),
                mark_price_symbols_fn=lambda: app.hub.mark_price_symbols(app.store),
            )
            streams = ws.desired_streams()
            self.assertIn('hypeusdt@bookTicker', streams)
            self.assertIn('hypeusdt@kline_1m', streams)
            self.assertIn('monusdt@markPrice@1s', streams)
            self.assertIn('btcusdt@markPrice@1s', streams)

            # Process @markPrice@1s frame -> updates mark, index, funding at 0 REST cost!
            mp_frame = json.dumps({
                'stream': 'btcusdt@markPrice@1s',
                'data': {'e': 'markPriceUpdate', 'E': dec + 5000, 's': 'BTCUSDT', 'p': '49100.5', 'i': '49102.0', 'r': '0.0001', 'T': dec + 3_600_000},
            })
            r_mp = ws.process_frame(mp_frame, avail_ms=dec + 5010)
            self.assertEqual(r_mp['kind'], 'markPrice')
            self.assertEqual(ws.mark_price_frames_received, 1)
            tk_btc = app.hub.latest_tick('BTCUSDT')
            self.assertAlmostEqual(tk_btc['index'], 49102.0)
            self.assertIsNotNone(app.hub.latest_funding('BTCUSDT'))

            # RED-03: Dynamic SUBSCRIBE/UNSUBSCRIBE diff commands without socket teardown
            cmds = ws.build_stream_diff_commands(streams, ('btcusdt@markPrice@1s', 'ethusdt@markPrice@1s', 'solusdt@bookTicker'))
            methods = {c['method']: c['params'] for c in cmds}
            self.assertEqual(methods['SUBSCRIBE'], ['solusdt@bookTicker'])
            self.assertIn('hypeusdt@bookTicker', methods['UNSUBSCRIBE'])
            ack = ws.process_frame(json.dumps({'result': None, 'id': 1}), avail_ms=dec + 6000)
            self.assertEqual(ack['kind'], 'control_ack')

    def test_red01_decoupled_premium_index_and_red05_rolling_budget_renewal(self):
        with tempfile.TemporaryDirectory() as td:
            t_clock = [1_000_000.0]
            lp = Path(td) / 'c05_native_ledger.json'
            # Simulate an exhausted legacy RC5 2000/2000 ledger on disk!
            old = acq.SharedLedger(lp, run_id='c05-worker-live', max_attempts=2, clock=lambda: t_clock[0])
            old.reserve_attempt()
            old.reserve_attempt()
            with self.assertRaises(core.BudgetExhausted):
                old.reserve_attempt()

            # Upgrade to RC6 renewable rolling budget -> recovers cleanly without manual archive!
            rolling = acq.SharedLedger(
                lp, run_id='c05-worker-live', max_attempts=None,
                rolling_attempt_window_s=3600.0, max_attempts_per_window=2, daily_max_attempts=10,
                clock=lambda: t_clock[0],
            )
            rolling.reserve_attempt()
            rolling.reserve_attempt()
            with self.assertRaises(core.BudgetExhausted):
                rolling.reserve_attempt()
            # Advance clock past 1h window -> renews automatically!
            t_clock[0] += 3601.0
            rolling.reserve_attempt()

            # RED-01: poll_native_premium_index calls ONLY /fapi/v1/premiumIndex (zero bookTicker!)
            calls = []
            mock_cli = mock.MagicMock()
            mock_cli.get.side_effect = lambda path, params=None, **kw: (
                calls.append(path) or {'markPrice': '49000.0', 'indexPrice': '49005.0', 'lastFundingRate': '0.0001', 'nextFundingTime': 1_800_003_600_000, 'time': 1_800_000_000_000}
            )
            hub = rt.SharedEvidenceHub(native_client=mock_cli)
            hub.ingest_tick('BTCUSDT', last=49001.0, bid=49000.5, ask=49001.5, ts_ms=1_800_000_000_000)
            pm_res = hub.poll_native_premium_index(['BTCUSDT'], include_funding=False, now_ms=1_800_000_001_000)
            self.assertEqual(pm_res['updated'], ['BTCUSDT'])
            self.assertEqual(calls, ['/fapi/v1/premiumIndex'])
            # Existing fresh BBO preserved while index updated!
            tk = hub.latest_tick('BTCUSDT')
            self.assertAlmostEqual(tk['bid'], 49000.5)
            self.assertAlmostEqual(tk['index'], 49005.0)

    def test_incomplete_coverage_shock_never_reports_zero_bps(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            p = _make_v2_plan(bundle_id='b-gap', opp_id='h1', symbol='HYPEUSDT', dec_ms=dec,
                              rlo=68.8, rhi=69.3, limit_price=69.05, stop_level=70.05, invalidation_level=70.05,
                              targets=(66.8,), max_chase=68.12, notional=10000.0, risk_usd=200.0)
            app.ingest_handover(_handover('b-gap', [{'opportunity_id': 'h1', 'symbol': 'HYPEUSDT', 'direction': 'short'}], dec),
                                compiler_fn=lambda b: [p], ts_ms=dec)
            app.store.set_meta('last_seen_ms', dec, ts_ms=dec)
            w = wk.C05WorkerLoop(app, agent_id='agent-rc6-test')
            try:
                rec = w.recover_if_gap(now_ms=dec + 600_000, bars_by_symbol={'BTCUSDT': [], 'ETHUSDT': [], 'HYPEUSDT': []})
                self.assertIsNotNone(rec)
                reqs = app.store.list_host_requests(statuses=('pending',))
                t2 = [r for r in reqs if r['kind'] == 'tier2_shock']
                self.assertEqual(len(t2), 1)
                pkt = t2[0]['packet']
                self.assertIsNone(pkt['btc_move_bps'])
                self.assertIsNone(pkt['eth_move_bps'])
                self.assertEqual(pkt['btc_coverage_status'], 'incomplete_coverage')
                self.assertIn('unavailable (incomplete_coverage)', pkt['shock_summary'])
                self.assertNotIn('+0.0 bps', pkt['shock_summary'])
            finally:
                w.close()


class TestWP3CollectorAnalytics(unittest.TestCase):
    """3.01–3.13: Derived levels_blob footprint imbalance, extreme aggression, composite auction, flow persistence."""

    def test_footprint_imbalance_extreme_aggression_composite_and_persistence(self):
        # HYPE-like 68.10 low-extreme buy aggression with upper-half close
        levels = [
            {'price': 68.10, 'buy_u': 4000, 'sell_u': 400, 'count': 90},
            {'price': 68.15, 'buy_u': 3200, 'sell_u': 300, 'count': 75},
            {'price': 68.50, 'buy_u': 900, 'sell_u': 850, 'count': 40},
            {'price': 68.80, 'buy_u': 700, 'sell_u': 750, 'count': 35},
            {'price': 69.10, 'buy_u': 300, 'sell_u': 1200, 'count': 30},
        ]
        fp = am.v4_footprint_imbalance(levels, imbalance_ratio=3.0)
        self.assertEqual(fp['status'], 'ok')
        self.assertEqual(fp['epistemic_basis'], 'aggregate_window_price_level_profile_not_tick_footprint')
        self.assertEqual(fp['comparison_geometry'], 'horizontal_same_price_level')
        self.assertGreaterEqual(fp['buy_imbalance_count'], 2)
        self.assertEqual(len(fp['stacked_buy_clusters']), 1)

        ext = am.v4_extreme_price_aggression(levels, extreme_band_pct=0.15, open_price=68.40, close_price=68.90)
        self.assertEqual(ext['status'], 'ok')
        self.assertIn('strong_low_extreme_buy_aggression_with_upper_half_close', ext['objective_patterns'])

        # Composite auction & VA acceptance over 3 periods
        p1 = {'start_ms': 1000, 'end_ms': 2000, 'profile_prices_display': {'poc': 100.0, 'vah': 102.0, 'val': 98.0}, 'last_close_display': 100.5, 'levels': [{'price': 100.0, 'buy_u': 500, 'sell_u': 500, 'count': 10}]}
        p2 = {'start_ms': 2000, 'end_ms': 3000, 'profile_prices_display': {'poc': 103.0, 'vah': 105.0, 'val': 101.0}, 'last_close_display': 103.5, 'levels': [{'price': 103.0, 'buy_u': 700, 'sell_u': 300, 'count': 12}]}
        p3 = {'start_ms': 3000, 'end_ms': 4000, 'profile_prices_display': {'poc': 106.0, 'vah': 108.0, 'val': 104.0}, 'last_close_display': 106.5, 'levels': [{'price': 106.0, 'buy_u': 900, 'sell_u': 200, 'count': 15}]}
        comp_a = am.v4_composite_auction([p1, p2, p3])
        self.assertEqual(comp_a['status'], 'ok')
        self.assertEqual(comp_a['consecutive_closes_above_prior_vah'], 2)

        # Flow persistence across 6 bars
        frows = [
            {'start_ms': i * 300_000, 'buy_u': 100 + i * 30, 'sell_u': 80, 'quote_u': 1000 * (i + 1), 'quality': 'complete'}
            for i in range(6)
        ]
        pers = am.v4_flow_persistence(frows)
        self.assertEqual(pers['status'], 'ok')
        self.assertEqual(pers['latest_sign'], 'positive')
        self.assertEqual(pers['latest_sign_streak'], 6)
        self.assertGreater(pers['participation_acceleration_ratio'], 1.5)


class TestWP4AndWP5IntelligenceAndReconciliation(unittest.TestCase):
    """4.06–4.19, 5.05, 5.10–5.18: C04 auto-rev, LINK closed-bar survival, MON L2/PEPE OI, cross-run reconciliation, full lifecycle."""

    def test_c04_auto_revision_bump_and_zero_extra_spread_equivalence(self):
        draft = {
            'opportunities': [
                {'opportunity_id': 'opp-eth', 'revision': 1},
                {'opportunity_id': 'opp-new', 'revision': 1},
            ],
            'book_views': {
                'tactical': {'scenario_refs': [{'opportunity_id': 'opp-eth', 'revision': 1, 'scenario_id': 's1', 'structural_lane': '1h'}]},
                'swing': {'scenario_refs': []},
            },
        }
        bumped = c04ho.normalize_prior_revisions(draft, {'opp-eth': 2})
        self.assertEqual(draft['opportunities'][0]['revision'], 3)
        self.assertEqual(draft['opportunities'][1]['revision'], 1)
        self.assertEqual(draft['book_views']['tactical']['scenario_refs'][0]['revision'], 3)
        self.assertIn('opp-eth', bumped)

        # WP4 4.08: extra_spread_bps=0.0 accepted cleanly when slippage_includes_spread=True; >0 still rejected!
        sl = {'status': 'measured', 'notional_usd': 10000.0, 'buy_bps': 2.0, 'sell_bps': 2.5}
        fr_ok = c04econ.reference_friction('long', sl, fee_rt_bps=7.0, extra_spread_bps=0.0, slippage_includes_spread=True)
        self.assertAlmostEqual(fr_ok['additional_spread_assumption_bps'], 0.0)
        with self.assertRaises(ValueError):
            c04econ.reference_friction('long', sl, fee_rt_bps=7.0, extra_spread_bps=1.5, slippage_includes_spread=True)

    def test_link_closed_bar_invalidation_fidelity_and_wick_survival(self):
        dec = 1_800_000_000_000
        opp_link = {
            'opportunity_id': 'link_long', 'symbol': 'LINKUSDT', 'direction': 'long',
            'scenarios': [{'scenario_id': 'link_long_s1', 'direction': 'long',
                           'invalidation': {'observation_type': 'closed_bar', 'lane': '1h', 'level': 7.8388}}],
        }
        # Bad RC5-style plan: live.last invalidation without override -> caught by check_c04_semantic_fidelity!
        m_live = {'id': 'link_last', 'capability': 'live.last', 'symbol': 'LINKUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}
        bad_plan = _make_v2_plan(
            bundle_id='b-link', opp_id='link_long', symbol='LINKUSDT', dec_ms=dec, direction='long', disposition='monitor_only',
            rlo=7.90, rhi=8.00, limit_price=7.95, stop_level=7.8388, invalidation_level=7.8388,
            targets=(8.40,), max_chase=8.10, metrics=[m_live],
            inv_expr={'kind': 'cmp', 'metric': 'link_last', 'op': 'lt', 'value': '7.8388'},
        )
        fid_bad = comp.check_c04_semantic_fidelity(bad_plan, opp_link)
        self.assertTrue(any('closed_bar_degraded_to_live_tick' in e['message'] for e in fid_bad['errors']))

        # Good RC6 plan: bar.close on 1h -> passes fidelity AND survives 1.66-bp intrabar wick (7.8375)!
        m_1h = {'id': 'link_1h_close', 'capability': 'bar.close', 'symbol': 'LINKUSDT', 'lane': '1h', 'params': {}, 'max_age_ms': 7_200_000, 'required': True}
        good_plan = _make_v2_plan(
            bundle_id='b-link', opp_id='link_long', symbol='LINKUSDT', dec_ms=dec, direction='long', disposition='monitor_only',
            rlo=7.90, rhi=8.00, limit_price=7.95, stop_level=7.8388, invalidation_level=7.8388,
            targets=(8.40,), max_chase=8.10, metrics=[m_1h],
            inv_expr={'kind': 'cmp', 'metric': 'link_1h_close', 'op': 'lt', 'value': '7.8388'},
        )
        fid_good = comp.check_c04_semantic_fidelity(good_plan, opp_link)
        self.assertEqual(fid_good['errors'], [])

        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            pid = app.ingest_handover(_handover('b-link', [opp_link], dec), compiler_fn=lambda b: [good_plan], ts_ms=dec)['plan_ids'][0]
            # Intrabar wick to 7.8375 (1.66 bps below 7.8388) with closed 1h bar still 7.86 -> MUST SURVIVE!
            app.hub.ingest_bar('LINKUSDT', '1h', open_time_ms=dec - 3_600_000, close_time_ms=dec - 1,
                               o=7.90, h=7.92, l=7.8375, c=7.86, v=1000.0, qv=7860.0, closed=True, available_ms=dec + 500)
            app.hub.ingest_tick('LINKUSDT', last=7.8375, bid=7.837, ask=7.838, ts_ms=dec + 2000)
            app.step_tick(now_ms=dec + 2000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'MONITOR_ONLY', 'closed-1h invalidation must survive intrabar wick')

            # Actual closed 1h bar closing at 7.8300 < 7.8388 -> cleanly INVALIDATED!
            app.hub.ingest_bar('LINKUSDT', '1h', open_time_ms=dec, close_time_ms=dec + 3_599_999,
                               o=7.86, h=7.87, l=7.82, c=7.8300, v=1000.0, qv=7830.0, closed=True, available_ms=dec + 3_600_500)
            app.hub.ingest_tick('LINKUSDT', last=7.8350, bid=7.834, ask=7.836, ts_ms=dec + 3_601_000)
            app.step_tick(now_ms=dec + 3_601_000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'INVALIDATED')

    def test_compiler_catches_entry_band_conflation_and_elastic_r_guard_conflict(self):
        dec = 1_800_000_000_000
        m_last = {'id': 'wld_last', 'capability': 'live.last', 'symbol': 'WLDUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}
        # 1. Mixing entry band [0.2607, 0.2660] into confirmation_expr -> caught!
        p_mix = _make_v2_plan(
            bundle_id='b-mix', opp_id='wld', symbol='WLDUSDT', dec_ms=dec, metrics=[m_last],
            conf_expr={'kind': 'between', 'metric': 'wld_last', 'low': '0.2607', 'high': '0.266', 'inclusive_low': True, 'inclusive_high': True},
        )
        fid = comp.check_c04_semantic_fidelity(p_mix, {'opportunity_id': 'wld', 'symbol': 'WLDUSDT'})
        self.assertTrue(any('entry_band_conflated_in_confirmation' in e['message'] for e in fid['errors']))

        # 2. Impossible elastic_reprice vs min_remaining_r_ratio -> caught at compile time!
        p_el = _make_v2_plan(
            bundle_id='b-el', opp_id='wld', symbol='WLDUSDT', dec_ms=dec,
            rlo=0.2607, rhi=0.2660, limit_price=0.2640, stop_level=0.2690, targets=(0.2562,), max_chase=0.2600,
            min_r=1.5, allow_elastic=True, elastic_bps=15.0,
        )
        # At 0.2640, R = (0.2640 - 0.2562)/0.005 ~ 1.56 (slightly above 1.5 after fees? adjust target to sit right on edge)
        p_el['stops_and_targets']['target_levels'] = [0.25605]
        p_el['stops_and_targets']['primary_destination'] = 0.25605
        p_el['entry_policy']['missed_move_cancel']['destination_level'] = 0.25605
        issues = sem.check_plan_consistency(p_el, direction='short')
        self.assertTrue(any(i['code'] in ('elastic_reprice_violates_min_remaining_r', 'min_remaining_r_unreachable_at_intended_entry') for i in issues))

        # 3. Capability reference card present in c05_compile prompt
        card = comp.render_capability_reference_card()
        for cap_name in ('v4.profile_poc', 'v4.delta_displacement', 'snapshot.oi_change_pct', 'snapshot.funding_rate_bps', 'l2.rt_slippage_bps', 'consecutive_bars'):
            self.assertIn(cap_name, card)

    def test_new_primitives_oi_funding_l2_and_consecutive_bars(self):
        dec = 1_800_000_000_000
        hub = rt.SharedEvidenceHub()
        # OI change +14.64% over 15m (3x 5m buckets)
        for ts_oi, oi_q in (
            (dec - 900_000, 1_000_000.0),
            (dec - 600_000, 1_050_000.0),
            (dec - 300_000, 1_100_000.0),
            (dec, 1_146_400.0),
        ):
            hub.ingest_oi_period('1000PEPEUSDT', '5m', timestamp_ms=ts_oi, sum_open_interest=oi_q,
                                 sum_open_interest_value=oi_q * 10.0, available_ms=dec + 500)
        # Funding -0.0436%/8h -> -4.36 bps
        hub.ingest_funding_snapshot(
            '1000PEPEUSDT', last_funding_rate=-0.000436, mark_price=0.01, index_price=0.01,
            next_funding_time_ms=dec + 3_600_000, cadence_hours=8.0, cadence_source='fundingInfo',
            observation_ms=dec, available_ms=dec + 500,
        )
        # MONUSDT L2 depth covering $50k at tight spread
        hub.ingest_l2_book('MONUSDT', {
            'bids': [['0.5000', '80000'], ['0.4998', '80000']],
            'asks': [['0.5002', '80000'], ['0.5004', '80000']],
        }, observation_ms=dec, available_ms=dec + 500)
        # Two consecutive closed 15m bars above 0.5000
        hub.ingest_bar('MONUSDT', '15m', open_time_ms=dec - 1_800_000, close_time_ms=dec - 900_001,
                       o=0.498, h=0.505, l=0.497, c=0.502, v=100, qv=50, closed=True, available_ms=dec - 899_500)
        hub.ingest_bar('MONUSDT', '15m', open_time_ms=dec - 900_000, close_time_ms=dec - 1,
                       o=0.502, h=0.508, l=0.501, c=0.506, v=120, qv=60, closed=True, available_ms=dec + 500)

        view = rt.V2MetricView(hub)
        t_eval = dec + 1000
        m_oi = {'id': 'oi_chg', 'capability': 'snapshot.oi_change_pct', 'symbol': '1000PEPEUSDT', 'lane': '5m', 'params': {'window_ms': 900_000}, 'max_age_ms': 600_000, 'required': True}
        m_fr = {'id': 'fr_bps', 'capability': 'snapshot.funding_rate_bps', 'symbol': '1000PEPEUSDT', 'lane': None, 'params': {}, 'max_age_ms': 600_000, 'required': True}
        m_l2 = {'id': 'l2_rt', 'capability': 'l2.rt_slippage_bps', 'symbol': 'MONUSDT', 'lane': None, 'params': {'notional_usd': 50_000}, 'max_age_ms': 60_000, 'required': True}
        m_bar = {'id': 'mon_15m', 'capability': 'bar.close', 'symbol': 'MONUSDT', 'lane': '15m', 'params': {}, 'max_age_ms': 1_800_000, 'required': True}
        metrics_map = {m['id']: m for m in (m_oi, m_fr, m_l2, m_bar)}

        self.assertAlmostEqual(float(view.metric(m_oi, t_eval)['value']), 14.64, places=2)
        self.assertAlmostEqual(float(view.metric(m_fr, t_eval)['value']), -4.36, places=2)
        rt_val = float(view.metric(m_l2, t_eval)['value'])
        self.assertGreater(rt_val, 0.0)
        self.assertLess(rt_val, 25.0)
        # Uncovered $500k notional -> returns None (fail-closed!)
        m_l2_huge = {**m_l2, 'params': {'notional_usd': 500_000}}
        self.assertIsNone(view.metric(m_l2_huge, t_eval))
        # consecutive_bars temporal AST
        cb_expr = {'kind': 'consecutive_bars', 'metric': 'mon_15m', 'op': 'gt', 'value': '0.5', 'count': 2}
        self.assertIs(eng.eval_expr(cb_expr, metrics_map, view, t_eval), True)

    def test_intelligent_cross_run_reconciliation_and_obsolete_hreq_cancel(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=1000.0, max_cluster_risk_usd=500.0)
            # Run 1 (RC4): TRUMP MONITOR_ONLY, AAVE MONITOR_ONLY, ETH OPEN position, BTC 4h swing ARMED
            p_trump_1 = _make_v2_plan(bundle_id='b-rc4', opp_id='trump_1', symbol='TRUMPUSDT', dec_ms=dec, direction='long', disposition='monitor_only',
                                      rlo=0.75, rhi=0.77, limit_price=0.76, stop_level=0.72, invalidation_level=0.72, targets=(0.85,), max_chase=0.80, risk_usd=0.0)
            p_aave_1 = _make_v2_plan(bundle_id='b-rc4', opp_id='aave_1', symbol='AAVEUSDT', dec_ms=dec, direction='long', disposition='monitor_only',
                                     rlo=95.0, rhi=96.0, limit_price=95.5, stop_level=93.0, invalidation_level=93.0, targets=(102.0,), max_chase=98.0, risk_usd=0.0)
            p_eth_1 = _make_v2_plan(bundle_id='b-rc4', opp_id='eth_1', symbol='ETHUSDT', dec_ms=dec, direction='short', disposition='prepare',
                                    rlo=1570.0, rhi=1580.0, limit_price=1574.0, stop_level=1604.0, invalidation_level=1604.0, targets=(1522.0,), max_chase=1550.0, notional=10000.0, risk_usd=200.0)
            p_btc_swing = _make_v2_plan(bundle_id='b-rc4', opp_id='btc_swing', symbol='BTCUSDT', dec_ms=dec, direction='long', disposition='prepare',
                                        rlo=48000.0, rhi=48500.0, limit_price=48200.0, stop_level=47000.0, invalidation_level=47000.0, targets=(52000.0,), max_chase=49500.0,
                                        notional=10000.0, risk_usd=200.0, book='swing', structural_lane='4h')
            c1 = app.store.commit_handover_plans(
                bundle_id='b-rc4', c04_run_id='c04-1', state_revision=1,
                plans=[
                    {**p_trump_1, 'plan_id': comp._plan_key('b-rc4', 'trump_1', 's1')},
                    {**p_aave_1, 'plan_id': comp._plan_key('b-rc4', 'aave_1', 's1')},
                    {**p_eth_1, 'plan_id': comp._plan_key('b-rc4', 'eth_1', 's1')},
                    {**p_btc_swing, 'plan_id': comp._plan_key('b-rc4', 'btc_swing', 's1')},
                ], ts_ms=dec,
            )
            trump1_id, aave1_id, eth1_id, btc_sw_id = c1['plan_ids']
            # Enqueue pending tier3_consult on TRUMP RC4 (simulating live pending wake!)
            w = wk.C05WorkerLoop(app, agent_id='agent-rc6-test')
            app.hub.ingest_tick('TRUMPUSDT', last=0.76, ts_ms=dec + 500)
            enq_tr = w.enqueue_tier3_for_host(trump1_id, reason='zombie_wake', episode_key='z1', now_ms=dec + 500)
            self.assertEqual(enq_tr['status'], 'enqueued')
            # Open simulated position on ETH RC4
            app.portfolio.try_reserve_for_entry(app.store.get_plan(eth1_id), ts_ms=dec + 600)
            app.shadow.open_or_fill_position(
                plan_id=eth1_id, event_id='eth-open-1', fill_price=1574.0,
                fill_notional_usd=10000.0, target_notional_usd=10000.0, stop_level=1604.0, is_maker=True, ts_ms=dec + 700,
            )

            # Run 2 (RC5): TRUMP SUSPENDED, AAVE MONITOR_ONLY, ETH new short prepare, BTC 15m tactical long prepare
            t2 = dec + 60_000
            p_trump_2 = _make_v2_plan(bundle_id='b-rc5', opp_id='trump_2', symbol='TRUMPUSDT', dec_ms=t2, direction='long', disposition='suspend',
                                      rlo=0.75, rhi=0.77, limit_price=0.76, stop_level=0.72, invalidation_level=0.72, targets=(0.85,), max_chase=0.80, risk_usd=0.0)
            p_aave_2 = _make_v2_plan(bundle_id='b-rc5', opp_id='aave_2', symbol='AAVEUSDT', dec_ms=t2, direction='long', disposition='monitor_only',
                                     rlo=95.5, rhi=96.5, limit_price=96.0, stop_level=93.3, invalidation_level=93.3, targets=(103.0,), max_chase=98.0, risk_usd=0.0)
            p_eth_2 = _make_v2_plan(bundle_id='b-rc5', opp_id='eth_2', symbol='ETHUSDT', dec_ms=t2, direction='short', disposition='prepare',
                                    rlo=1570.0, rhi=1580.0, limit_price=1575.0, stop_level=1605.0, invalidation_level=1605.0, targets=(1520.0,), max_chase=1550.0, notional=10000.0, risk_usd=200.0)
            p_btc_tac = _make_v2_plan(bundle_id='b-rc5', opp_id='btc_tac', symbol='BTCUSDT', dec_ms=t2, direction='long', disposition='prepare',
                                      rlo=48800.0, rhi=49000.0, limit_price=48900.0, stop_level=48500.0, invalidation_level=48500.0, targets=(50200.0,), max_chase=49400.0,
                                      notional=8000.0, risk_usd=120.0, book='tactical', structural_lane='15m')
            c2 = app.store.commit_handover_plans(
                bundle_id='b-rc5', c04_run_id='c04-2', state_revision=2,
                plans=[
                    {**p_trump_2, 'plan_id': comp._plan_key('b-rc5', 'trump_2', 's1')},
                    {**p_aave_2, 'plan_id': comp._plan_key('b-rc5', 'aave_2', 's1')},
                    {**p_eth_2, 'plan_id': comp._plan_key('b-rc5', 'eth_2', 's1')},
                    {**p_btc_tac, 'plan_id': comp._plan_key('b-rc5', 'btc_tac', 's1')},
                ], ts_ms=t2,
            )
            w.close()

            # Verify intelligent reconciliation outcomes!
            self.assertEqual(app.store.get_plan(trump1_id)['state'], 'SUPERSEDED', 'RC4 zombie TRUMP must be superseded by RC5 SUSPENDED')
            self.assertEqual(app.store.get_plan(aave1_id)['state'], 'SUPERSEDED', 'RC4 duplicate AAVE must be superseded by RC5 AAVE')
            self.assertEqual(app.store.get_plan(eth1_id)['state'], 'SIM_POSITION_OPEN', 'Existing OPEN position MUST be retained unconditionally!')
            self.assertEqual(app.store.get_plan(btc_sw_id)['state'], 'ARMED', 'Distinct 4h swing BTC thesis MUST be retained alongside 15m tactical BTC!')
            # Pending TRUMP host request cancelled atomically!
            hreq = app.store.get_host_request(enq_tr['request_id'])
            self.assertEqual(hreq['status'], 'cancelled_obsolete')
            self.assertTrue(any(d['decision'] == 'retain_open_position' for d in c2['reconciliation_decisions']))
            self.assertTrue(any(d['decision'] == 'retain_distinct_timeframe_thesis' for d in c2['reconciliation_decisions']))

    def test_complete_end_to_end_simulated_trade_lifecycle(self):
        """7.03: ARMED -> SIM_ORDER_SUBMITTED -> SIM_PARTIAL_FILL -> SIM_POSITION_OPEN -> funding -> TP1 partial exit + BE move -> SIM_CLOSED."""
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=1000.0, max_cluster_risk_usd=500.0)
            m_last = {'id': 'p_last', 'capability': 'live.last', 'symbol': 'ETHUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}
            p = _make_v2_plan(
                bundle_id='b-life', opp_id='eth_life', symbol='ETHUSDT', dec_ms=dec, direction='short',
                rlo=1570.0, rhi=1580.0, limit_price=1574.0, stop_level=1604.0, invalidation_level=1604.0,
                targets=(1550.0, 1522.0), max_chase=1555.0, notional=10000.0, risk_usd=250.0, metrics=[m_last],
            )
            p['management_rules'] = [
                {'id': 'tp1_partial', 'action': 'PARTIAL_EXIT', 'fraction': 0.5,
                 'when': {'kind': 'cmp', 'metric': 'p_last', 'op': 'lte', 'value': '1550'}},
                {'id': 'tp1_be', 'action': 'MOVE_PROTECTION', 'stop_policy': {'mode': 'breakeven_plus_fees', 'offset_bps': 0.0},
                 'when': {'kind': 'cmp', 'metric': 'p_last', 'op': 'lte', 'value': '1550'}},
            ]
            pid = app.ingest_handover(_handover('b-life', [{'opportunity_id': 'eth_life', 'symbol': 'ETHUSDT', 'direction': 'short'}], dec),
                                      compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]

            # 1. Activate resting limit order (ARMED -> SIM_ORDER_SUBMITTED, working reservation ACTIVE)
            app.hub.ingest_tick('ETHUSDT', last=1573.0, bid=1572.9, ask=1573.1, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')
            self.assertAlmostEqual(app.portfolio.risk_capacity_summary()['working_order_risk_usd'], 250.0)

            # 2. Partial fill ($4,000 of $10,000)
            f1 = app.shadow.open_or_fill_position(
                plan_id=pid, event_id='pf-1', fill_price=1574.0, fill_notional_usd=4000.0,
                target_notional_usd=10000.0, stop_level=1604.0, is_maker=True,
                require_active_reservation=True, ts_ms=dec + 2000,
            )
            self.assertEqual(f1['plan_state'], 'SIM_PARTIAL_FILL')
            # 3. Remaining fill via post-activation executed 1m bar trading through 1574.0 -> SIM_POSITION_OPEN!
            app.hub.ingest_bar('ETHUSDT', '1m', open_time_ms=dec + 60_000, close_time_ms=dec + 119_999,
                               o=1573.0, h=1576.0, l=1572.0, c=1573.5, v=50.0, qv=78700.0, closed=True, available_ms=dec + 120_500)
            app.hub.ingest_tick('ETHUSDT', last=1573.5, bid=1573.4, ask=1573.6, ts_ms=dec + 121_000)
            f2 = app.shadow.open_or_fill_position(
                plan_id=pid, event_id='pf-2', fill_price=1574.0, fill_notional_usd=6000.0,
                target_notional_usd=10000.0, stop_level=1604.0, is_maker=True,
                require_active_reservation=True, ts_ms=dec + 121_000,
            )
            self.assertEqual(f2['plan_state'], 'SIM_POSITION_OPEN')
            self.assertAlmostEqual(app.portfolio.risk_capacity_summary()['committed_position_risk_usd'], 250.0)

            # 4. Funding accrual at settlement time
            app.hub.ingest_funding_snapshot(
                'ETHUSDT', last_funding_rate=0.0001, mark_price=1565.0, index_price=1565.0,
                next_funding_time_ms=dec + 200_000, cadence_hours=8.0, cadence_source='fundingInfo',
                observation_ms=dec + 199_000, available_ms=dec + 199_500,
            )
            app.hub.ingest_tick('ETHUSDT', last=1565.0, bid=1564.9, ask=1565.1, ts_ms=dec + 201_000)
            s_fund = app.step_tick(now_ms=dec + 201_000)
            self.assertFalse(any(a['action'] == 'funding_accrued' for a in s_fund['actions']))
            self.assertEqual(app.store.pending_funding_boundaries(dec + 201_000), {'ETHUSDT': [dec + 200_000]})
            settled = app.reconcile_funding_settlements({'ETHUSDT': [{
                'settlement_ts_ms': dec + 200_000, 'available_ms': dec + 200_500,
                'rate_pct': 0.01, 'mark_price': 1565.0,
            }]}, now_ms=dec + 201_000)
            self.assertEqual(settled[0]['settlement_status'], 'verified_booked')
            self.assertLess(settled[0]['funding_cost_usd'], 0)

            # 5. Price hits TP1 (1549.0 <= 1550.0) -> 50% PARTIAL_EXIT + MOVE_PROTECTION to breakeven_plus_fees!
            app.hub.ingest_tick('ETHUSDT', last=1549.0, bid=1548.9, ask=1549.1, ts_ms=dec + 300_000)
            s_tp1 = app.step_tick(now_ms=dec + 300_000)
            act_names = [a['action'] for a in s_tp1['actions']]
            self.assertIn('PARTIAL_EXIT', act_names)
            self.assertIn('MOVE_PROTECTION', act_names)
            pos_mid = app.store.get_open_position(pid)
            self.assertIsNotNone(pos_mid)
            self.assertLess(float(pos_mid['stop_level']), 1574.0, 'short breakeven_plus_fees stop must sit below entry')

            # 6. Price hits final destination target (1521.0 <= 1522.0) -> SIM_CLOSED + reservation RELEASED!
            app.hub.ingest_tick('ETHUSDT', last=1521.0, bid=1520.9, ask=1521.1, ts_ms=dec + 400_000)
            s_close = app.step_tick(now_ms=dec + 400_000)
            self.assertTrue(any(a['action'] == 'target_exit' for a in s_close['actions']))
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_CLOSED')
            self.assertIsNone(app.store.get_open_position(pid))
            self.assertAlmostEqual(app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'], 0.0)

    def test_wp6_latency_breakdown_and_unclean_exit_heartbeat_diagnostics(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            app = rt.C05Runtime(db)
            # Seed a prior unclean worker heartbeat (simulating external Turn/Job kill)
            app.store.set_meta('worker_lifecycle_heartbeat', {
                'pid': 999999, 'status': 'running', 'ts_ms': dec - 120_000, 'ws_enabled': True,
            }, ts_ms=dec - 120_000)
            p = _make_v2_plan(bundle_id='b-obs', opp_id='obs1', symbol='ETHUSDT', dec_ms=dec,
                              rlo=1570.0, rhi=1580.0, limit_price=1574.0, stop_level=1604.0, invalidation_level=1604.0,
                              targets=(1522.0,), max_chase=1550.0, notional=10000.0, risk_usd=250.0)
            pid = app.ingest_handover(_handover('b-obs', [{'opportunity_id': 'obs1', 'symbol': 'ETHUSDT', 'direction': 'short'}], dec),
                                      compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]
            app.hub.ingest_tick('ETHUSDT', last=1575.0, ts_ms=dec + 1000)

            import c05_logging as log_mod
            lp = Path(td) / 'worker.log'
            logger = log_mod.C05Logger(lp, stream=False)
            w = wk.C05WorkerLoop(app, agent_id='agent-rc6-test', logger=logger)
            try:
                res_run = w.run_continuous(max_ticks=1)
                self.assertEqual(res_run['exit_reason'], 'max_ticks')
                self.assertEqual(res_run['fee_assumptions']['fee_source'], 'assumed_config')
                self.assertIsNone(res_run['fee_assumptions']['verified_account_fees'])
                # Heartbeat cleanly marked stopped on normal exit
                hb_after = app.store.get_meta('worker_lifecycle_heartbeat')
                self.assertEqual(hb_after['status'], 'stopped')
                # Unclean previous exit was logged!
                log_txt = lp.read_text(encoding='utf-8')
                self.assertIn('previous_worker_unclean_exit', log_txt)

                # Verify consultation latency breakdown on tier2_shock commit
                enq = w.enqueue_tier2_for_host(shock_summary='BTC -250 bps', btc_move_bps=-250.0, eth_move_bps=-300.0, now_ms=dec + 2000)
                cl = app.store.claim_host_request(enq['request_id'], claimant='jackal-c05-shared', ts_ms=dec + 5000)
                sub = w.submit_host_response(
                    enq['request_id'],
                    {'what_changed': 'BTC dump', 'why_it_matters': 'Beta risk', 'affected_dependencies': ['btc'], 'per_plan_routing': {}},
                    expected_claimant='jackal-c05-shared', expected_claim_epoch=cl['claim_epoch'], now_ms=dec + 12_000,
                )
                self.assertEqual(sub['status'], 'committed')
                lat = sub['latency_breakdown_ms']
                self.assertEqual(lat['queue_latency_ms'], 3000)
                self.assertEqual(lat['processing_latency_ms'], 7000)
                self.assertEqual(lat['total_latency_ms'], 10000)
                self.assertEqual(sub['request_provenance']['request_id'], enq['request_id'])
            finally:
                w.close()
                logger.close()


class TestRC6PreInstallCorrectivePatch(unittest.TestCase):
    """Focused regression suite for Gemini RC6 verification findings RC6-V01 through RC6-V10 + Windows task safeguards."""

    def test_v01_transient_caches_excluded_from_release_filter_and_manifests(self):
        import importlib.util
        pkg_root = PAYLOAD_ROOT.parent
        spec = importlib.util.spec_from_file_location('install_release_v01', str(pkg_root / 'install_release.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertFalse(mod._is_package_release_file(Path('payload/.pytest_cache/README.md')))
        self.assertFalse(mod._is_package_release_file(Path('payload/.pytest_cache/v/cache/nodeids')))
        self.assertFalse(mod._is_package_release_file(Path('payload/runtime/__pycache__/c05_runtime.cpython-312.pyc')))
        self.assertFalse(mod._is_package_release_file(Path('payload/.DS_Store')))
        self.assertTrue(mod._is_package_release_file(Path('payload/runtime/c05_runtime.py')))
        self.assertTrue(mod._is_package_release_file(Path('payload/runtime/register_c05_windows_task.ps1')))

    def test_v02_priority_rolling_budget_protects_open_position_and_emergency_tier(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            t_clock = [1_000_000.0]
            lp = Path(td) / 'ledger.json'
            # Window cap=10, critical_reserve=3 -> normal capped at 7; critical uses up to 10; emergency adds bounded +2 with 5s backoff
            led = acq.SharedLedger(
                lp, run_id='v02-test', max_attempts=None,
                rolling_attempt_window_s=3600.0, max_attempts_per_window=10, daily_max_attempts=50,
                critical_reserve_per_window=3, critical_reserve_daily=10,
                emergency_max_per_window=2, emergency_min_interval_s=5.0,
                clock=lambda: t_clock[0],
            )
            for _ in range(7):
                self.assertEqual(led.reserve_attempt(priority='normal'), 'normal')
            # 8th normal call MUST fail (critical reserve protected!)
            with self.assertRaises(core.BudgetExhausted):
                led.reserve_attempt(priority='normal')
            st_norm = led.budget_status()
            self.assertTrue(st_norm['normal_exhausted'])
            self.assertFalse(st_norm['critical_exhausted'])
            self.assertTrue(st_norm['degraded'])
            self.assertEqual(st_norm['critical_remaining_in_window'], 3)

            # Critical calls consume the 3 protected reserve slots cleanly
            for _ in range(3):
                self.assertEqual(led.reserve_attempt(priority='critical'), 'critical')
            with self.assertRaises(core.BudgetExhausted):
                led.reserve_attempt(priority='critical')

            # Emergency protective tier succeeds once, respects 5s backoff, succeeds second time, then stops at cap=2
            self.assertEqual(led.reserve_attempt(priority='emergency'), 'emergency')
            with self.assertRaises(core.BudgetExhausted):
                led.reserve_attempt(priority='emergency')  # 5s backoff active!
            t_clock[0] += 5.1
            self.assertEqual(led.reserve_attempt(priority='emergency'), 'emergency')
            t_clock[0] += 6.0
            with self.assertRaises(core.BudgetExhausted):
                led.reserve_attempt(priority='emergency')  # emergency cap=2 reached!

            # Worker end-to-end pathway: normal pre-entry symbol blocked while open-position symbol still acquires via critical/emergency!
            t_clock2 = [2_000_000.0]
            lp2 = Path(td) / 'worker_ledger.json'
            led2 = acq.SharedLedger(
                lp2, run_id='v02-w', max_attempts=None,
                rolling_attempt_window_s=3600.0, max_attempts_per_window=5, daily_max_attempts=50,
                critical_reserve_per_window=2, critical_reserve_daily=10,
                emergency_max_per_window=2, emergency_min_interval_s=5.0,
                clock=lambda: t_clock2[0],
            )
            # Exhaust all 3 normal slots up front
            for _ in range(3):
                led2.reserve_attempt(priority='normal')
            fetched = []
            def _fake_transport(path, params):
                fetched.append((path, params.get('symbol')))
                if path == '/fapi/v1/ticker/bookTicker':
                    return {'symbol': params['symbol'], 'bidPrice': '100.0', 'askPrice': '100.2', 'time': dec + 1000}
                return {'markPrice': '100.1', 'indexPrice': '100.1', 'lastFundingRate': '0.0001', 'nextFundingTime': dec + 3_600_000, 'time': dec + 1000}
            cli = acq.C03BoundedClient(_fake_transport, max_attempts=100, ledger=led2)
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', native_client=cli)
            p_open = _make_v2_plan(bundle_id='b-v02', opp_id='o-open', symbol='SOLUSDT', dec_ms=dec, direction='long',
                                   rlo=100.0, rhi=101.0, limit_price=100.5, stop_level=95.0, invalidation_level=95.0,
                                   targets=(115.0,), max_chase=104.0, notional=3000.0, risk_usd=250.0)
            p_pre = _make_v2_plan(bundle_id='b-v02', opp_id='o-pre', symbol='LINKUSDT', dec_ms=dec, direction='long',
                                  rlo=10.0, rhi=10.2, limit_price=10.1, stop_level=9.5, invalidation_level=9.5,
                                  targets=(12.0,), max_chase=10.6, notional=3000.0, risk_usd=250.0)
            res_ho = app.ingest_handover(
                _handover('b-v02', [
                    {'opportunity_id': 'o-open', 'symbol': 'SOLUSDT', 'direction': 'long'},
                    {'opportunity_id': 'o-pre', 'symbol': 'LINKUSDT', 'direction': 'long'},
                ], dec),
                compiler_fn=lambda b: [p_open, p_pre], ts_ms=dec,
            )
            pid_open = res_ho['plan_ids'][0]
            app.store.reserve_portfolio_risk(plan_id=pid_open, risk_usd=250.0, max_portfolio_risk_usd=1000.0, ts_ms=dec + 10)
            app.shadow.open_or_fill_position(plan_id=pid_open, event_id='ev-open-v02', fill_price=100.5, fill_notional_usd=3000.0, target_notional_usd=3000.0, stop_level=95.0, is_maker=True, ts_ms=dec + 20)
            self.assertEqual(app.store.get_plan(pid_open)['state'], 'SIM_POSITION_OPEN')
            # Keep BTC/ETH ticks fresh so only SOLUSDT (open) & LINKUSDT (pre-entry) need REST
            app.hub.ingest_tick('BTCUSDT', last=50000.0, bid=49999.0, ask=50001.0, index=50000.0, ts_ms=dec + 1000)
            app.hub.ingest_tick('ETHUSDT', last=2500.0, bid=2499.5, ask=2500.5, index=2500.0, ts_ms=dec + 1000)
            w = wk.C05WorkerLoop(app, enable_public_network=True, enable_ws=False, agent_id='agent-v02')
            w._last_funding_refresh_ms = dec + 1000  # skip fundingInfo
            try:
                out = w.run_once(now_ms=dec + 1000)
                # Open-position SOLUSDT MUST succeed from critical reserve while normal LINKUSDT is blocked!
                self.assertIn('SOLUSDT', out['acquisition']['polled_symbols'])
                self.assertNotIn('LINKUSDT', out['acquisition']['polled_symbols'])
                self.assertTrue(out['acquisition']['budget_state']['degraded'])
            finally:
                w.close()

    def test_v03_acquisition_failure_backoff_across_rest_pathways(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            calls = []
            fail_flag = [True]

            def _mock_get(path, params=None, **kw):
                calls.append((path, (params or {}).get('symbol')))
                if fail_flag[0]:
                    raise OSError('simulated_binance_outage')
                if path == '/fapi/v1/premiumIndex':
                    return {'markPrice': '49000.0', 'indexPrice': '49001.0', 'lastFundingRate': '0.0001', 'nextFundingTime': dec + 3_600_000, 'time': dec + 35_000}
                if path == '/fapi/v1/fundingInfo':
                    return [{'symbol': 'BTCUSDT', 'fundingIntervalHours': 8}]
                if path == '/fapi/v1/ticker/bookTicker':
                    return {'symbol': params['symbol'], 'bidPrice': '49000.0', 'askPrice': '49001.0', 'time': dec + 35_000}
                return []

            mock_cli = mock.MagicMock()
            mock_cli.get.side_effect = _mock_get
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', native_client=mock_cli)
            # Keep WS quotes fresh, omit index so premiumIndex & fundingInfo are due!
            app.hub.ingest_tick('BTCUSDT', last=49000.5, bid=49000.0, ask=49001.0, ts_ms=dec + 1000)
            app.hub.ingest_tick('ETHUSDT', last=2500.5, bid=2500.0, ask=2501.0, ts_ms=dec + 1000)
            w = wk.C05WorkerLoop(app, enable_public_network=True, enable_ws=False, agent_id='agent-v03')
            try:
                # Tick 1: fails -> records failure + schedules exponential backoff (last_success stays 0, last_attempt updated)
                w.run_once(now_ms=dec + 1000)
                first_call_count = len(calls)
                self.assertGreater(first_call_count, 0)
                self.assertEqual(w._last_premium_index_ms, 0)
                self.assertEqual(w._last_premium_index_attempt_ms, dec + 1000)
                self.assertEqual(w._last_funding_refresh_ms, 0)
                self.assertEqual(w._last_funding_attempt_ms, dec + 1000)

                # Tick 2 (+2s): MUST skip retries via backoff (ZERO new REST calls!)
                app.hub.ingest_tick('BTCUSDT', last=49000.5, bid=49000.0, ask=49001.0, ts_ms=dec + 3000)
                app.hub.ingest_tick('ETHUSDT', last=2500.5, bid=2500.0, ask=2501.0, ts_ms=dec + 3000)
                r2 = w.run_once(now_ms=dec + 3000)
                self.assertEqual(len(calls), first_call_count)
                self.assertIn('funding_refresh', r2['acquisition']['backoff_skipped'])

                # Outage clears & backoff expires (+35s): retries cleanly and updates last_success!
                fail_flag[0] = False
                app.hub.ingest_tick('BTCUSDT', last=49000.5, bid=49000.0, ask=49001.0, ts_ms=dec + 36_000)
                app.hub.ingest_tick('ETHUSDT', last=2500.5, bid=2500.0, ask=2501.0, ts_ms=dec + 36_000)
                r3 = w.run_once(now_ms=dec + 36_000)
                self.assertGreater(len(r3['acquisition']['premium_index_polled']), 0)
                self.assertEqual(w._last_premium_index_ms, dec + 36_000)
                self.assertEqual(w._last_funding_refresh_ms, dec + 36_000)
            finally:
                w.close()

    def test_v04_advertised_capabilities_match_schema_and_runtime_and_no_basis_health(self):
        import re
        import c03_mcp as mcp_mod
        supported = {
            k for k, v in ws1.CATALOG.items()
            if v.get('enabled') and v.get('kind') != 'specialist'
        } | set(comp.V2_EXTRA_CAPABILITIES.keys())

        card = comp.render_capability_reference_card()
        c05_skill = (PAYLOAD_ROOT / 'skills' / 'openbot-strategy-compilation' / 'SKILL.md').read_text(encoding='utf-8')
        cap_pat = re.compile(r'`((?:live|bar|math|v4|snapshot|l2|plan)\.[a-z0-9_]+)`')

        for label, text in (('capability_reference_card', card), ('c05_skill', c05_skill)):
            self.assertNotIn('bar.volume', text, f'Unsupported bar.volume found in {label}')
            found = set(cap_pat.findall(text))
            self.assertGreater(len(found), 20)
            unsupported = sorted(found - supported)
            self.assertEqual(unsupported, [], f'{label} advertised unsupported capabilities: {unsupported}')

        # Verify c03_tool list-tools hides both RETIRED_TOOLS and HIDDEN_COMPAT_TOOLS (no basis_health exposure!)
        out_cli = subprocess.run(
            [sys.executable, str(RT / 'c03_tool.py'), '--config', 'dummy.json', 'list-tools'],
            capture_output=True, text=True, check=True,
        )
        listed_names = {t['name'] for t in json.loads(out_cli.stdout)}
        self.assertNotIn('basis_health', listed_names)
        for hidden in mcp_mod.RETIRED_TOOLS | mcp_mod.HIDDEN_COMPAT_TOOLS:
            self.assertNotIn(hidden, listed_names)

    def test_v05_consecutive_bars_supported_and_unsupported_temporal_consistency(self):
        dec = 1_800_000_000_000
        # 1. Structurally unsupported combinations MUST be rejected explicitly with repair guidance!
        bad_metrics = [
            {'id': 'm_live', 'capability': 'live.last', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True},
            {'id': 'm_oi', 'capability': 'snapshot.oi_change_pct', 'symbol': 'BTCUSDT', 'lane': '5m', 'params': {'window_ms': 900_000}, 'max_age_ms': 600_000, 'required': True},
            {'id': 'm_oi_f', 'capability': 'math.oi_change_fraction', 'symbol': 'BTCUSDT', 'lane': '5m', 'params': {'length': 3, 'basis': 'quantity'}, 'max_age_ms': 600_000, 'required': True},
            {'id': 'm_l2', 'capability': 'l2.rt_slippage_bps', 'symbol': 'BTCUSDT', 'lane': None, 'params': {'notional_usd': 10000}, 'max_age_ms': 60_000, 'required': True},
        ]
        for bm in bad_metrics:
            with self.assertRaises(ws1.ContractError) as ctx:
                ws1.expression({'kind': 'consecutive_bars', 'metric': bm['id'], 'op': 'gt', 'value': '1', 'count': 2}, {bm['id']: bm}, 'expr', [0])
            self.assertEqual(ctx.exception.item['code'], 'structurally_unsupported')
            self.assertIn('consecutive_bars', ctx.exception.item['message'])

        # 2. Supported families (bar.*, bar.taker_buy_share, closed-bar math.atr, windowed v4.*) validate AND evaluate!
        hub = rt.SharedEvidenceHub()
        step_1h = 3_600_000
        for i in range(6):
            ot = dec - (6 - i) * step_1h
            ct = ot + step_1h - 1
            hub.ingest_bar('BTCUSDT', '1h', open_time_ms=ot, close_time_ms=ct,
                           o=100.0 + i, h=104.0 + i, l=98.0 + i, c=103.0 + i,
                           v=100.0, qv=10_000.0, tb=70.0, tq=7_000.0, closed=True, available_ms=ct)
        # Seed 3 contiguous 15m V4 flow snapshots
        for i in range(3):
            obs = dec - (3 - i) * 900_000
            hub.ingest_v4_metrics('BTCUSDT', '15m', {'flow_delta_fraction': 0.20 + i * 0.05}, available_ms=obs, observation_end_ms=obs, window_ms=900_000)

        view = rt.V2MetricView(hub)
        m_tbs = {'id': 'm_tbs', 'capability': 'bar.taker_buy_share', 'symbol': 'BTCUSDT', 'lane': '1h', 'params': {'basis': 'quote'}, 'max_age_ms': 7_200_000, 'required': True}
        m_atr = {'id': 'm_atr', 'capability': 'math.atr', 'symbol': 'BTCUSDT', 'lane': '1h', 'params': {'length': 3}, 'max_age_ms': 7_200_000, 'required': True}
        m_v4 = {'id': 'm_v4', 'capability': 'v4.flow_delta_fraction', 'symbol': 'BTCUSDT', 'lane': '15m', 'params': {'window_ms': 900_000}, 'max_age_ms': 3_600_000, 'required': True}
        mmap = {m['id']: m for m in (m_tbs, m_atr, m_v4)}
        for mid, val_s in (('m_tbs', '0.6'), ('m_atr', '1'), ('m_v4', '0.15')):
            expr = {'kind': 'consecutive_bars', 'metric': mid, 'op': 'gt', 'value': val_s, 'count': 2}
            ws1.expression(expr, mmap, 'expr', [0])
            self.assertIs(eng.eval_expr(expr, mmap, view, dec), True, f'Failed consecutive_bars eval for {mid}')

    def test_v06_market_data_source_integrity_mark_index_and_bbo(self):
        dec = 1_800_000_000_000
        hub = rt.SharedEvidenceHub()
        ws = wk.BinanceBookTickerWS(hub, lambda: ['BTCUSDT'], mark_price_symbols_fn=lambda: ['BTCUSDT'])
        # 1. Only @markPrice@1s arrives -> mark & index set, bbo_genuine=False, bid/ask=None!
        ws.process_frame(json.dumps({
            'stream': 'btcusdt@markPrice@1s',
            'data': {'e': 'markPriceUpdate', 'E': dec, 's': 'BTCUSDT', 'p': '50000.0', 'i': '50002.0', 'r': '0.0001', 'T': dec + 3_600_000},
        }), avail_ms=dec)
        tk1 = hub.latest_tick('BTCUSDT')
        self.assertFalse(tk1['bbo_genuine'])
        self.assertIsNone(tk1['bid'])
        self.assertIsNone(tk1['ask'])
        view = rt.V2MetricView(hub)
        # Synthetic mark-only tick MUST NOT answer live.bid / live.ask / live.spread_bps!
        self.assertIsNone(view.metric({'id': 'b', 'capability': 'live.bid', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}, dec + 1000))
        self.assertIsNone(view.metric({'id': 'sp', 'capability': 'live.spread_bps', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}, dec + 1000))
        m_res = view.metric({'id': 'mk', 'capability': 'live.mark', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}, dec + 1000)
        self.assertEqual(m_res['value'], '50000.0')
        self.assertEqual(m_res['event_ms'], dec)

        # 2. 70s later, @bookTicker arrives with midpoint 51000 -> MUST NOT overwrite mark (50000) or refresh mark_observation_ms!
        ws.process_frame(json.dumps({
            'stream': 'btcusdt@bookTicker',
            'data': {'e': 'bookTicker', 'E': dec + 70_000, 's': 'BTCUSDT', 'b': '50999.0', 'a': '51001.0'},
        }), avail_ms=dec + 70_000)
        tk2 = hub.latest_tick('BTCUSDT')
        self.assertTrue(tk2['bbo_genuine'])
        self.assertEqual(tk2['mark'], 50000.0)
        self.assertEqual(tk2['mark_observation_ms'], dec)
        # Fresh BBO works at dec + 70_000, while stale 70s-old mark (> 60s max_age) returns None!
        b_res = view.metric({'id': 'b', 'capability': 'live.bid', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}, dec + 70_000)
        self.assertEqual(b_res['value'], '50999.0')
        self.assertEqual(b_res['event_ms'], dec + 70_000)
        self.assertIsNone(view.metric({'id': 'mk', 'capability': 'live.mark', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}, dec + 70_000))

    def test_v07_oi_temporal_window_alignment_and_gap_rejection(self):
        dec = 1_800_000_000_000
        hub = rt.SharedEvidenceHub()
        # Contiguous 5m OI points over 15m (0, +5m, +10m, +15m): 1000 -> 1150 (+15%)
        for i, q in enumerate((1000.0, 1050.0, 1100.0, 1150.0)):
            hub.ingest_oi_period('PEPEUSDT', '5m', timestamp_ms=dec - (3 - i) * 300_000, sum_open_interest=q, available_ms=dec)
        view = rt.V2MetricView(hub)
        m_oi = {'id': 'oi15', 'capability': 'snapshot.oi_change_pct', 'symbol': 'PEPEUSDT', 'lane': '5m', 'params': {'window_ms': 900_000}, 'max_age_ms': 600_000, 'required': True}
        r_ok = view.metric(m_oi, dec)
        self.assertIsNotNone(r_ok)
        self.assertAlmostEqual(float(r_ok['value']), 15.0, places=4)
        self.assertEqual(r_ok['window_ms_actual'], 900_000)

        # Gapped series on another symbol (missing the -5m bucket: -20m, -15m, -10m, 0m) -> MUST return None!
        for ts_off, q in ((-1_200_000, 900.0), (-900_000, 1000.0), (-600_000, 1050.0), (0, 1200.0)):
            hub.ingest_oi_period('GAPUSDT', '5m', timestamp_ms=dec + ts_off, sum_open_interest=q, available_ms=dec)
        m_gap = {**m_oi, 'symbol': 'GAPUSDT'}
        self.assertIsNone(view.metric(m_gap, dec))

    def test_v08_l2_actual_timestamps_and_selective_deeper_acquisition(self):
        dec = 1_800_000_000_000
        l2_obs = dec - 4_000
        l2_avail = dec - 3_500
        hub = rt.SharedEvidenceHub()
        hub.ingest_l2_book(
            'MONUSDT',
            {'E': l2_obs, 'bids': [['1.000', '100000']], 'asks': [['1.001', '100000']]},
            observation_ms=l2_obs, available_ms=l2_avail,
        )
        view = rt.V2MetricView(hub)
        m_rt = {'id': 'l2rt', 'capability': 'l2.rt_slippage_bps', 'symbol': 'MONUSDT', 'lane': None, 'params': {'notional_usd': 50000}, 'max_age_ms': 10_000, 'required': True}
        m_di = {'id': 'l2di', 'capability': 'snapshot.depth_impact_bps', 'symbol': 'MONUSDT', 'lane': None, 'params': {'side': 'buy', 'notional_quote': '50000', 'depth_limit': 50}, 'max_age_ms': 10_000, 'required': True}
        r_rt = view.metric(m_rt, dec)
        r_di = view.metric(m_di, dec)
        # MUST return actual L2 observation_end_ms & available_ms (NEVER decision time dec!)
        self.assertEqual(r_rt['event_ms'], l2_obs)
        self.assertEqual(r_rt['available_ms'], l2_avail)
        self.assertEqual(r_di['event_ms'], l2_obs)
        self.assertEqual(r_di['available_ms'], l2_avail)
        # Stale L2 (> 10s old) -> None!
        self.assertIsNone(view.metric(m_rt, dec + 20_000))

        # Selective deeper depth escalation (50 -> 100) ONLY when declared notional is uncovered at limit=50!
        with tempfile.TemporaryDirectory() as td:
            depth_calls = []
            def _mock_depth(path, params=None, **kw):
                if path == '/fapi/v1/depth':
                    lim = int(params['limit'])
                    depth_calls.append((params['symbol'], lim))
                    if lim == 50:
                        # Only $5k depth at limit=50 -> uncovered for $50k notional!
                        return {'E': dec, 'bids': [['1.000', '5000']], 'asks': [['1.001', '5000']]}
                    return {'E': dec, 'bids': [['1.000', '80000']], 'asks': [['1.001', '80000']]}
                return {'markPrice': '1.0', 'indexPrice': '1.0', 'lastFundingRate': '0.0001', 'nextFundingTime': dec + 3_600_000, 'time': dec}
            mcli = mock.MagicMock()
            mcli.get.side_effect = _mock_depth
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', native_client=mcli)
            p = _make_v2_plan(
                bundle_id='b-l2', opp_id='l2-1', symbol='MONUSDT', dec_ms=dec, direction='long',
                rlo=0.99, rhi=1.01, limit_price=1.00, stop_level=0.985, invalidation_level=0.985,
                targets=(1.08,), max_chase=1.02, notional=10000.0, risk_usd=250.0,
                metrics=[m_rt], conf_expr={'kind': 'cmp', 'metric': 'l2rt', 'op': 'lt', 'value': '25'},
            )
            app.ingest_handover(_handover('b-l2', [{'opportunity_id': 'l2-1', 'symbol': 'MONUSDT', 'direction': 'long'}], dec),
                                compiler_fn=lambda b: [p], ts_ms=dec)
            for s_ok in ('BTCUSDT', 'ETHUSDT', 'MONUSDT'):
                app.hub.ingest_tick(s_ok, last=1.0, bid=0.999, ask=1.001, index=1.0, ts_ms=dec)
            w = wk.C05WorkerLoop(app, enable_public_network=True, enable_ws=False, agent_id='agent-v08')
            w._last_funding_refresh_ms = dec
            try:
                w.run_once(now_ms=dec)
                self.assertEqual(depth_calls, [('MONUSDT', 50), ('MONUSDT', 100)])
            finally:
                w.close()

    def test_v09_c04_prior_revision_validation_and_corrupted_state_surfacing(self):
        import c04_state as c04st
        import c04_tool as c04t
        # 1. Strict extractor surfaces corrupted/malformed prior state explicitly (never silently swallows!)
        with self.assertRaisesRegex(ValueError, 'corrupted_prior_state'):
            c04t._extract_prior_revisions_strict({c04st.C04_STATE_KEY: 'not_a_dict'}, 'test.json')
        with self.assertRaisesRegex(ValueError, 'corrupted_prior_state'):
            c04t._extract_prior_revisions_strict({c04st.C04_STATE_KEY: {'history': 'bad'}}, 'test.json')

        # 2. Corrupted JSON in registry_path raises explicit error in _build_workspace!
        with tempfile.TemporaryDirectory() as td:
            bad_reg = Path(td) / 'intelligence_state.json'
            bad_reg.write_text('{broken json!!!', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'corrupted_or_unreadable_prior_state'):
                c04t._build_workspace({
                    'case_root': td, 'run_id': 'r1', 'cutoff_ms': 1000, 'decision_ms': 2000,
                    'handover_sha256': '0' * 64, 'runs_root': td, 'registry_path': str(bad_reg),
                })

        # 3. Valid prior state enforces revision monotonicity in validate_draft AND auto-bumps via normalize_prior_revisions!
        prior_state = {
            c04st.C04_STATE_KEY: {
                'history': [
                    {'opportunity_id': 'opp-aave', 'revision': 2, 'symbol': 'AAVEUSDT'},
                ]
            }
        }
        revs = c04t._extract_prior_revisions_strict(prior_state, 'valid.json')
        self.assertEqual(revs, {'opp-aave': 2})
        draft = {'opportunities': [{'opportunity_id': 'opp-aave', 'revision': 1}]}
        bumped = c04ho.normalize_prior_revisions(draft, revs)
        self.assertEqual(bumped, {'opp-aave': {'from': 1, 'to': 3, 'prior_published': 2}})
        self.assertEqual(draft['opportunities'][0]['revision'], 3)

    def test_v10_full_worker_step_tick_simulated_lifecycle_with_protective_stop(self):
        """Full end-to-end simulated lifecycle driven strictly through runtime.step_tick() including protective stop exit."""
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            m_last = {'id': 'px', 'capability': 'live.last', 'symbol': 'SOLUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}
            plan = _make_v2_plan(
                bundle_id='b-life-step', opp_id='life-step-1', symbol='SOLUSDT', dec_ms=dec, direction='long',
                rlo=99.5, rhi=100.5, limit_price=100.0, stop_level=95.0, invalidation_level=95.0,
                targets=(110.0, 120.0), max_chase=104.0, notional=6000.0, risk_usd=350.0,
                metrics=[m_last],
            )
            plan['management_rules'] = [
                {
                    'id': 'tp1_partial', 'action': 'PARTIAL_EXIT', 'fraction': 0.5,
                    'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '106'},
                    'trigger': 'Take 50% partial at 106',
                },
                {
                    'id': 'move_be', 'action': 'MOVE_PROTECTION', 'new_stop_level': 100.5,
                    'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '106'},
                    'trigger': 'Move stop to 100.5 after partial',
                },
            ]
            pid = app.ingest_handover(
                _handover('b-life-step', [{'opportunity_id': 'life-step-1', 'symbol': 'SOLUSDT', 'direction': 'long'}], dec),
                compiler_fn=lambda b: [plan], ts_ms=dec,
            )['plan_ids'][0]

            # Step 1: Enter region -> SIM_ORDER_SUBMITTED with ACTIVE reservation
            app.hub.ingest_tick('SOLUSDT', last=100.2, bid=100.1, ask=100.3, ts_ms=dec + 5_000)
            r1 = app.step_tick(now_ms=dec + 5_000, auto_consult_wakes=False)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')
            self.assertEqual(app.portfolio.risk_capacity_summary()['working_order_risk_usd'], 350.0)

            # Step 2: Post-activation 1m bar touches limit exactly (l=100.0, not traded through) -> conservatively stays SIM_ORDER_SUBMITTED
            app.hub.ingest_bar('SOLUSDT', '1m', open_time_ms=dec + 60_000, close_time_ms=dec + 119_999,
                               o=100.4, h=100.5, l=100.0, c=100.1, v=50.0, qv=5_000.0, closed=True, available_ms=dec + 120_000)
            app.hub.ingest_tick('SOLUSDT', last=100.1, bid=100.0, ask=100.2, ts_ms=dec + 120_000)
            r2 = app.step_tick(now_ms=dec + 120_000, auto_consult_wakes=False)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')
            self.assertIsNone(app.store.get_open_position(pid))

            # Step 3: Next 1m bar trades through limit (l=99.8 < 100.0) -> step_tick fills into SIM_POSITION_OPEN!
            app.hub.ingest_bar('SOLUSDT', '1m', open_time_ms=dec + 120_000, close_time_ms=dec + 179_999,
                               o=100.2, h=100.4, l=99.8, c=100.3, v=1000.0, qv=100_000.0, closed=True, available_ms=dec + 180_000)
            app.hub.ingest_tick('SOLUSDT', last=100.3, bid=100.2, ask=100.4, ts_ms=dec + 180_000)
            r3 = app.step_tick(now_ms=dec + 180_000, auto_consult_wakes=False)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_POSITION_OPEN')
            pos_full = app.store.get_open_position(pid)
            self.assertAlmostEqual(pos_full['notional_usd'], 6_000.0, places=2)

            # Step 4: Price rallies to 106.5 -> step_tick fires PARTIAL_EXIT (50%) + MOVE_PROTECTION (stop -> 100.5)!
            app.hub.ingest_tick('SOLUSDT', last=106.5, bid=106.4, ask=106.6, ts_ms=dec + 240_000)
            r4 = app.step_tick(now_ms=dec + 240_000, auto_consult_wakes=False)
            pos_mgmt = app.store.get_open_position(pid)
            self.assertIsNotNone(pos_mgmt)
            self.assertAlmostEqual(pos_mgmt['qty_remaining'], pos_full['qty_remaining'] * 0.5, places=4)
            self.assertAlmostEqual(pos_mgmt['stop_level'], 100.5, places=4)

            # Step 5: Price reverses through raised protective stop (100.2 <= 100.5) -> step_tick closes position via stop_exit!
            app.hub.ingest_tick('SOLUSDT', last=100.2, bid=100.1, ask=100.3, ts_ms=dec + 300_000)
            r5 = app.step_tick(now_ms=dec + 300_000, auto_consult_wakes=False)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_CLOSED')
            self.assertIsNone(app.store.get_open_position(pid))
            self.assertTrue(any(a.get('action') == 'stop_exit' for a in r5['actions']))
            self.assertEqual(app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'], 0.0)

    def test_windows_scheduled_task_quoting_with_spaces_and_isolated_launcher(self):
        if os.name != 'nt':
            self.skipTest('Windows-only Scheduled Task quoting verification')
        ps1 = RT / 'register_c05_windows_task.ps1'
        self.assertTrue(ps1.is_file())
        with tempfile.TemporaryDirectory(prefix='rc6 space dir ') as td:
            spaced_dir = Path(td) / 'folder with spaces'
            spaced_dir.mkdir(parents=True)
            dummy_cmd = spaced_dir / 'start worker.cmd'
            dummy_cmd.write_text('@echo off\r\necho ARG1=%~1\r\necho ARG2=%~2\r\necho ARG3=%~3\r\n', encoding='utf-8')
            quoted_db = str(spaced_dir / 'my db.sqlite3')
            extra = f'run --db "{quoted_db}"'
            # 1. Dry-run register_c05_windows_task.ps1 with spaces in BOTH launcher path AND quoted --db argument
            r_ps = subprocess.run(
                ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(ps1),
                 '-LauncherPath', str(dummy_cmd), '-TaskName', 'OpenBot-RC6-QuoteTest', '-ExtraArgs', extra],
                capture_output=True, text=True, check=True,
            )
            self.assertIn('DRY RUN:', r_ps.stdout)
            self.assertIn('-Hidden', r_ps.stdout)
            self.assertIn('/d /s /c', r_ps.stdout)
            # Extract exact cmd.exe argument string printed by the script and EXECUTE it to prove quoting works!
            cmd_line = next(ln.split('Command: cmd.exe ', 1)[1].strip() for ln in r_ps.stdout.splitlines() if 'Command: cmd.exe ' in ln)
            r_exec = subprocess.run(f'cmd.exe {cmd_line}', capture_output=True, text=True, check=True)
            self.assertIn('ARG1=run', r_exec.stdout)
            self.assertIn('ARG2=--db', r_exec.stdout)
            self.assertIn(f'ARG3={quoted_db}', r_exec.stdout)


if __name__ == '__main__':
    unittest.main()
