"""Comprehensive 1.4.0-rc2 compound-scenario & finding-closure tests (Scenarios A–G)."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
PKG = HERE.parents[1]
RUNTIME = HERE.parent / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import analytical_microstructure as am
import c03_acquisition as acq
import c03_mcp as mcp
import c04_offline as off
import c04_orchestrator as orch
import c04_workspace as ws_mod
import c05_compiler as comp
import c05_runtime as rt
import c05_shadow as sh
import c05_state_store as st_mod
import c05_worker as wk_mod
import collector_evidence as cev
import collector_v4 as cv4
import comp01_core as core
import research_session as rs
import shared_evidence as se


def _plan(bundle_id, oid, sym, dec, *, direction='long', order_type='limit',
          region_low=100.0, region_high=101.0, inv_level=98.0, stop_level=98.0,
          target_level=110.0, risk_usd=100.0, notional_usd=2500.0, mgmt=None,
          metrics=None, conf=None, cluster_id='CL_A', conflict_group=None,
          elastic_bps=0.0, allow_elastic_repricing=False, limit_price=None,
          stop_trigger_price=None, btc_sens='high_positive', eth_sens='moderate_positive',
          disposition='prepare', max_chase_level=None):
    mets = metrics or [
        {'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True}
    ]
    chase_lv = max_chase_level if max_chase_level is not None else (
        round(region_high * 1.05, 4) if direction == 'long' else round(region_low * 0.95, 4)
    )
    ep = {
        'style': 'retest',
        'region_low': region_low,
        'region_high': region_high,
        'elastic_tolerance': {'bps': elastic_bps, 'rationale': 'bounded tolerance'},
        'allow_elastic_repricing': allow_elastic_repricing,
        'remaining_opportunity_eval': 'positive asymmetry',
        'missed_move_cancel': {'max_chase_level': chase_lv, 'min_remaining_r_ratio': 0.5},
    }
    if limit_price is not None:
        ep['limit_price'] = limit_price
    if stop_trigger_price is not None:
        ep['stop_trigger_price'] = stop_trigger_price
    p = {
        'schema': comp.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': oid,
        'scenario_id': f'{oid}_s1',
        'symbol': sym,
        'direction': direction,
        'disposition': disposition,
        'cluster_id': cluster_id,
        'rationale': f'RC2 closure test plan for {sym}',
        'hypothesis': f'{sym} {direction} hypothesis',
        'clocks': {
            'entry_expiry_ts': dec + 4 * 3600_000,
            'reassessment_deadline_ts': dec + 2 * 3600_000,
            'position_management_horizon_ts': dec + 24 * 3600_000,
        },
        'entry_policy': ep,
        'stops_and_targets': {'invalidation_level': inv_level, 'stop_level': stop_level, 'target_levels': [target_level]},
        'sizing_and_costs': {
            'reference_notional_usd': notional_usd, 'max_dollar_risk_usd': risk_usd, 'order_type': order_type,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0, 'fee_source': 'assumed_config', 'verified_account_fees': None,
        },
        'market_dependency_profile': {
            'btc_sensitivity': btc_sens, 'eth_sensitivity': eth_sens,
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
    if conflict_group is not None:
        p['conflict_group'] = conflict_group
    return p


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


def _book_ticker_frame(sym, bid, ask, ts_ms):
    return json.dumps({
        'stream': f'{sym.lower()}@bookTicker',
        'data': {'s': sym, 'b': str(bid), 'a': str(ask), 'E': ts_ms, 'T': ts_ms},
    })


def _kline_frame(sym, open_ms, close_ms, o, h, l, c, v, closed=True, ts_ms=None, q=None, tbv=None):
    return json.dumps({
        'stream': f'{sym.lower()}@kline_1m',
        'data': {
            'e': 'kline', 'E': ts_ms or close_ms, 's': sym,
            'k': {
                't': open_ms, 'T': close_ms, 's': sym, 'i': '1m',
                'o': str(o), 'h': str(h), 'l': str(l), 'c': str(c),
                'v': str(v), 'q': str(q if q is not None else v * c),
                'V': str(tbv if tbv is not None else v * 0.55),
                'x': closed,
            },
        },
    })


class ScenarioAPassiveFillLifecycleTests(unittest.TestCase):
    """F-01 / S3-01 / S3-09: Real WS bookTicker + kline_1m passive limit & stop-limit lifecycle."""

    def test_passive_limit_ws_chronology_touch_elastic_and_idempotency(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', bandwidth_ledger_path=Path(td) / 'bw.sqlite3')
            ho = _handover('c04b-scA', [
                {'opportunity_id': 'o_lim', 'symbol': 'BTCUSDT', 'direction': 'long'},
                {'opportunity_id': 'o_mkt', 'symbol': 'ETHUSDT', 'direction': 'long'},
            ], dec)
            pids = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'o_lim', 'BTCUSDT', dec, order_type='limit',
                      region_low=100.0, region_high=101.0, elastic_bps=50.0, allow_elastic_repricing=False),
                _plan(b['bundle_id'], 'o_mkt', 'ETHUSDT', dec, order_type='market',
                      region_low=2000.0, region_high=2020.0, inv_level=1950.0, stop_level=1950.0, target_level=2200.0),
            ], ts_ms=dec)['plan_ids']
            p_lim = pids[0]

            # Only passive limit symbol should subscribe to @kline_1m
            self.assertEqual(app.hub.passive_bar_symbols(app.store), ['BTCUSDT'])

            ws = wk_mod.BinanceBookTickerWS(
                app.hub,
                symbols_fn=lambda: ['BTCUSDT', 'ETHUSDT'],
                kline_symbols_fn=lambda: app.hub.passive_bar_symbols(app.store),
            )
            # 1. Elastic-region quote-only tick (101.3 is within +50bps elastic tolerance of 101.0, above region_high 101.0)
            t1 = dec + 10_000
            ws.process_frame(_book_ticker_frame('BTCUSDT', 101.25, 101.35, t1), avail_ms=t1)
            r1 = app.step_tick(now_ms=t1)
            self.assertEqual(app.store.get_plan(p_lim)['state'], 'SIM_ORDER_SUBMITTED')
            self.assertIsNone(app.store.get_open_position(p_lim))
            # Working limit stays anchored to core region_high=101.0 (S3-09: no silent worsening!)
            wo = app.store.get_meta(f'working_order:{p_lim}')
            self.assertIsNotNone(wo)
            self.assertEqual(wo['activated_ms'], t1)
            self.assertAlmostEqual(wo['working_limit_price'], 101.0, places=6)
            self.assertTrue(any(a['action'] == 'limit_waiting_bar_evidence' for a in r1['actions']))

            # 2. Pre-activation bar (closed before t1) MUST NOT fill!
            ws.process_frame(_kline_frame('BTCUSDT', t1 - 60_000, t1 - 1, 101.5, 101.6, 100.1, 100.5, 50.0, closed=True, ts_ms=t1 + 100), avail_ms=t1 + 100)
            app.step_tick(now_ms=t1 + 100)
            self.assertIsNone(app.store.get_open_position(p_lim))

            # 3. Straddling bar (opened before t1, closes after t1) MUST be deferred!
            ws.process_frame(_kline_frame('BTCUSDT', t1 - 5_000, t1 + 55_000, 101.5, 101.6, 100.1, 100.5, 50.0, closed=True, ts_ms=t1 + 55_000), avail_ms=t1 + 55_000)
            app.step_tick(now_ms=t1 + 55_000)
            self.assertIsNone(app.store.get_open_position(p_lim))

            # 4. Post-activation touch-only bar (low == 101.0, never trades strictly through) -> unfilled conservatively
            b_touch_open = t1 + 60_000
            ws.process_frame(_kline_frame('BTCUSDT', b_touch_open, b_touch_open + 59_999, 101.3, 101.4, 101.0, 101.2, 40.0, closed=True, ts_ms=b_touch_open + 60_000), avail_ms=b_touch_open + 60_000)
            app.step_tick(now_ms=b_touch_open + 60_000)
            self.assertIsNone(app.store.get_open_position(p_lim))

            # 5. Post-activation trade-through bar (low 100.4 < 101.0) -> passive maker fill!
            b_fill_open = t1 + 120_000
            ws.process_frame(_kline_frame('BTCUSDT', b_fill_open, b_fill_open + 59_999, 101.2, 101.3, 100.4, 100.8, 80.0, closed=False, ts_ms=b_fill_open + 20_000), avail_ms=b_fill_open + 20_000)
            app.step_tick(now_ms=b_fill_open + 20_000)
            pos = app.store.get_open_position(p_lim)
            self.assertIsNotNone(pos)
            self.assertEqual(app.store.get_plan(p_lim)['state'], 'SIM_POSITION_OPEN')
            self.assertAlmostEqual(pos['entry_avg_price'], 101.0, places=6)
            assump = json.loads(pos['assumptions_json'])
            self.assertEqual(assump['slippage_model'], 'passive_limit')
            self.assertEqual(assump['applied_fee_bps'], 2.0)
            self.assertFalse(assump['queue_position_certainty'])

            # 6. Repeated frames for same bar cannot create duplicate positions
            ws.process_frame(_kline_frame('BTCUSDT', b_fill_open, b_fill_open + 59_999, 101.2, 101.3, 100.4, 100.9, 95.0, closed=True, ts_ms=b_fill_open + 60_000), avail_ms=b_fill_open + 60_000)
            app.step_tick(now_ms=b_fill_open + 60_000)
            self.assertEqual(len([p for p in app.store.list_positions() if p['plan_id'] == p_lim]), 1)

    def test_stop_limit_requires_trigger_before_passive_fill(self):
        dec = 1_800_000_000_000
        # Missing stop_trigger_price rejected by validator
        bad_sl = _plan('c04b-sl', 'o_bad', 'BTCUSDT', dec, order_type='stop_limit', limit_price=101.0)
        self.assertFalse(comp.validate_plan_v2(bad_sl, bundle_id='c04b-sl', decision_ms=dec)['valid'])

        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            ho = _handover('c04b-sl', [{'opportunity_id': 'o_sl', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'o_sl', 'BTCUSDT', dec, order_type='stop_limit',
                      region_low=100.0, region_high=101.0, stop_trigger_price=101.5, limit_price=101.0)
            ], ts_ms=dec)['plan_ids'][0]

            # Activate order at 100.5
            t1 = dec + 10_000
            app.hub.ingest_tick('BTCUSDT', last=100.5, observation_ms=t1, available_ms=t1)
            app.step_tick(now_ms=t1)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')

            # Bar trading below limit 101.0 WITHOUT touching stop_trigger_price=101.5 -> MUST NOT fill!
            b1 = t1 + 60_000
            app.hub.ingest_bar('BTCUSDT', '1m', open_time_ms=b1, close_time_ms=b1 + 59_999, o=101.1, h=101.2, l=100.2, c=100.6, v=50.0, closed=True, available_ms=b1 + 60_000)
            app.step_tick(now_ms=b1 + 60_000)
            self.assertIsNone(app.store.get_open_position(pid))

            # Bar triggers 101.5 first, then next bar trades through 101.0 -> passive fill!
            b2 = t1 + 120_000
            app.hub.ingest_bar('BTCUSDT', '1m', open_time_ms=b2, close_time_ms=b2 + 59_999, o=100.6, h=101.8, l=101.1, c=101.6, v=60.0, closed=True, available_ms=b2 + 60_000)
            app.step_tick(now_ms=b2 + 60_000)
            self.assertIsNone(app.store.get_open_position(pid))
            self.assertIsNotNone(app.store.get_meta(f'working_order:{pid}')['stop_triggered_ms'])

            b3 = t1 + 180_000
            app.hub.ingest_bar('BTCUSDT', '1m', open_time_ms=b3, close_time_ms=b3 + 59_999, o=101.5, h=101.6, l=100.5, c=100.9, v=70.0, closed=True, available_ms=b3 + 60_000)
            app.step_tick(now_ms=b3 + 60_000)
            pos = app.store.get_open_position(pid)
            self.assertIsNotNone(pos)
            self.assertAlmostEqual(pos['entry_avg_price'], 101.0, places=6)


class ScenarioBQuoteChurnBarIndependenceAndBandwidthTests(unittest.TestCase):
    """F-02 / S3-04 / F-04 / S4-02: Quote churn cannot evict bars; buffered WS bandwidth cuts SQLite writes."""

    def test_500_quote_frames_preserve_bars_and_buffer_sqlite_writes(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', bandwidth_ledger_path=Path(td) / 'bw.sqlite3')
            worker = wk_mod.C05WorkerLoop(app)
            try:
                # Seed 20 closed 1m executed bars
                for i in range(20):
                    t_open = dec - (20 - i) * 60_000
                    px = 100.0 + i * 0.5
                    app.hub.ingest_bar(
                        'BTCUSDT', '1m',
                        open_time_ms=t_open, close_time_ms=t_open + 59_999,
                        o=px - 0.2, h=px + 0.6, l=px - 0.4, c=px,
                        v=100.0 + i * 5.0, qv=(100.0 + i * 5.0) * px, tb=60.0 + i * 3.0,
                        closed=True, available_ms=t_open + 60_000,
                    )

                ws = wk_mod.BinanceBookTickerWS(app.hub, symbols_fn=lambda: ['BTCUSDT'])
                total_frame_bytes = 0
                for i in range(500):
                    raw = _book_ticker_frame('BTCUSDT', 109.4 + (i % 5) * 0.01, 109.5 + (i % 5) * 0.01, dec + i * 10)
                    total_frame_bytes += len(raw.encode('utf-8'))
                    ws.process_frame(raw, avail_ms=dec + i * 10)

                # Independent executed bar history MUST remain intact (all 20 bars, zero eviction!)
                bars = app.hub.bar_history('BTCUSDT', '1m', closed_only=True)
                self.assertEqual(len(bars), 20)

                # Evaluate bar.* and math.* metrics via V2MetricView
                view = rt.V2MetricView(app.hub)
                m_close = {'id': 'bc', 'capability': 'bar.close', 'symbol': 'BTCUSDT', 'lane': '1m', 'params': {}, 'max_age_ms': 600_000, 'required': True}
                m_atr = {'id': 'ba', 'capability': 'math.atr', 'symbol': 'BTCUSDT', 'lane': '1m', 'params': {'length': 14}, 'max_age_ms': 600_000, 'required': True}
                m_vwap = {'id': 'bv', 'capability': 'math.vwap', 'symbol': 'BTCUSDT', 'lane': '1m', 'params': {'anchor': 'rolling', 'length': 10}, 'max_age_ms': 600_000, 'required': True}
                m_poc = {'id': 'bp', 'capability': 'math.bar_vp_poc', 'symbol': 'BTCUSDT', 'lane': '1m', 'params': {'length': 10}, 'max_age_ms': 600_000, 'required': True}
                self.assertAlmostEqual(float(view.metric(m_close, dec + 6000)['value']), 109.5, places=4)
                self.assertGreater(float(view.metric(m_atr, dec + 6000)['value']), 0.5)
                self.assertGreater(float(view.metric(m_vwap, dec + 6000)['value']), 100.0)
                self.assertGreater(float(view.metric(m_poc, dec + 6000)['value']), 100.0)
                self.assertTrue(view.cross(m_close, dec + 6000, 'above', '109.2'))

                # Buffered bandwidth ledger: 500 frames should take <= 4 SQLite commits (NOT 500!)
                pre_flush_commits = app.hub._bw_ledger.sqlite_flush_commits
                self.assertLessEqual(pre_flush_commits, 4)

                # Explicit flush / close persists 100% of bytes with 0 unflushed remainder
                worker.close()
                bw = se.DailyBandwidthLedger(Path(td) / 'bw.sqlite3')
                try:
                    summ = bw.rolling_summary(now_ms=dec + 10_000)
                    self.assertEqual(summ['native_rx_bytes'], total_frame_bytes)
                    self.assertEqual(summ['unflushed_bytes'], 0)
                finally:
                    bw.close()
            finally:
                try:
                    worker.close()
                except Exception:
                    pass


class ScenarioCRiskClocksStopPolicyAndForkTests(unittest.TestCase):
    """F-03 / S3-02 / S3-03 / S3-05 / S3-06 / S3-07 / S3-08: Risk invariants, clocks, stop_policy, forks."""

    def test_protective_bypass_removed_exit_cost_lineage_stop_policy_and_fork_cluster(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=400.0, max_cluster_risk_usd=180.0)
            ho = _handover('c04b-scC', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
            # Verify compilation batch context carries portfolio_risk_capacity (S3-07)
            batches = comp.plan_compilation_batches(
                ho,
                portfolio_risk_capacity={'max_portfolio_risk_usd': 400.0, 'max_cluster_risk_usd': 180.0, 'available_portfolio_risk_usd': 400.0},
            )
            self.assertEqual(batches[0]['shared_context']['portfolio_risk_capacity']['max_cluster_risk_usd'], 180.0)

            pid = app.ingest_handover(ho, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'o1', 'BTCUSDT', dec, order_type='market',
                      risk_usd=120.0, notional_usd=2500.0, stop_level=98.0, inv_level=98.0, cluster_id='CL_A',
                      mgmt=[
                          {'id': 'be_move', 'action': 'MOVE_PROTECTION',
                           'stop_policy': {'mode': 'breakeven_plus_fees', 'offset_bps': 2.0},
                           'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '104'}},
                      ])
            ], ts_ms=dec)['plan_ids'][0]

            # Open position at 100.05 (market synthetic 5bps slippage)
            app.hub.ingest_tick('BTCUSDT', last=100.0, observation_ms=dec + 1000, available_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            pos = app.store.get_open_position(pid)
            self.assertIsNotNone(pos)

            # S3-03: Lineage snapshot includes realistic adverse exit costs on OPEN position
            lin = app.store.get_lineage_risk_summary(app.store.get_plan(pid)['exposure_lineage_id'])
            raw_downside = abs(pos['entry_avg_price'] - 98.0) * pos['qty_remaining']
            self.assertGreater(lin['remaining_modeled_downside_usd'], raw_downside)

            # F-03 / S3-02: Malicious is_protective=True widening stop or inflating max_dollar_risk_usd MUST FAIL!
            cur = app.store.get_plan(pid)
            bad_wide = json.loads(json.dumps(cur['plan']))
            bad_wide['stops_and_targets']['stop_level'] = 95.0
            with self.assertRaises(st_mod.RiskInvariantError):
                app.store.revise_plan_in_place(pid, expected_revision=cur['plan_revision'], updates=bad_wide, reason='widen_attempt', is_protective=True, ts_ms=dec + 1500)

            bad_budget = json.loads(json.dumps(cur['plan']))
            bad_budget['sizing_and_costs']['max_dollar_risk_usd'] = 250.0
            with self.assertRaises(st_mod.RiskInvariantError):
                app.store.revise_plan_in_place(pid, expected_revision=cur['plan_revision'], updates=bad_budget, reason='inflate_budget', is_protective=True, ts_ms=dec + 1600)

            # S3-05: Stale reassessment_deadline_ts <= now rejected on revision, while past entry_expiry_ts allowed on open position
            late_now = dec + 5 * 3600_000  # past entry_expiry_ts (4h) and reassessment_deadline_ts (2h)
            snap_late = app.tier3.snapshot_6_fields(app.store.get_plan(pid), price=101.0, now_ms=late_now)
            stale_rev = json.loads(json.dumps(cur['plan']))
            stale_rev['stops_and_targets']['stop_level'] = 99.0  # tightening, but stale clocks
            r_stale = app.tier3.apply_response(pid, snapshot=snap_late, response={'action': 'revise_plan', 'updates': stale_rev}, current_price=101.0, now_ms=late_now)
            self.assertFalse(r_stale['applied'])
            self.assertEqual(r_stale['validation']['status'], 'invalid_revision_contract')

            # Fresh reassessment & horizon clocks with past entry_expiry_ts IS accepted for open position!
            fresh_rev = json.loads(json.dumps(stale_rev))
            fresh_rev['clocks']['reassessment_deadline_ts'] = late_now + 3600_000
            fresh_rev['clocks']['position_management_horizon_ts'] = late_now + 8 * 3600_000
            r_ok = app.tier3.apply_response(pid, snapshot=snap_late, response={'action': 'revise_plan', 'updates': fresh_rev}, current_price=101.0, now_ms=late_now)
            self.assertTrue(r_ok['applied'])
            self.assertAlmostEqual(app.store.get_open_position(pid)['stop_level'], 99.0, places=4)

            # S3-06: MOVE_PROTECTION stop_policy ('breakeven_plus_fees' + 2bps) executes at px >= 104
            app.hub.ingest_tick('BTCUSDT', last=104.5, observation_ms=late_now + 1000, available_ms=late_now + 1000)
            app.step_tick(now_ms=late_now + 1000)
            moved_pos = app.store.get_open_position(pid)
            expected_stop = round(moved_pos['entry_avg_price'] * (1.0 + (5.0 * 2.0 + 2.0) / 10_000.0), 8)
            self.assertAlmostEqual(moved_pos['stop_level'], expected_stop, places=5)

            # S3-08: Fork into occupied conflict_group or over-capacity cluster_id is rejected atomically
            ho2 = _handover('c04b-scC2', [{'opportunity_id': 'o2', 'symbol': 'ETHUSDT', 'direction': 'long'}], late_now + 2000)
            app.ingest_handover(ho2, compiler_fn=lambda b: [
                _plan(b['bundle_id'], 'o2', 'ETHUSDT', late_now + 2000, order_type='market',
                      region_low=2000.0, region_high=2010.0, inv_level=1950.0, stop_level=1950.0, target_level=2200.0,
                      risk_usd=100.0, cluster_id='CL_B', conflict_group='CG_LOCKED')
            ], ts_ms=late_now + 2000)
            # Open ETHUSDT so CL_B and CG_LOCKED hold active portfolio_reservations
            app.hub.ingest_tick('ETHUSDT', last=2005.0, observation_ms=late_now + 2500, available_ms=late_now + 2500)
            app.step_tick(now_ms=late_now + 2500)
            cur_after = app.store.get_plan(pid)
            fork_cg = _plan('c04b-scC', 'o1_fork_cg', 'BTCUSDT', late_now + 3000, risk_usd=120.0,
                            stop_level=99.5, cluster_id='CL_A', conflict_group='CG_LOCKED')
            with self.assertRaises(st_mod.RiskInvariantError):
                app.store.fork_plan_with_position_continuity(
                    pid, expected_revision=cur_after['plan_revision'], new_plan=fork_cg,
                    thesis_change_reason='cg_conflict', max_cluster_risk_usd=180.0, ts_ms=late_now + 3000,
                )
            # Forking to CL_B (already holds 100, adding 120 > 180 cap) also fails!
            fork_cl = _plan('c04b-scC', 'o1_fork_cl', 'BTCUSDT', late_now + 3000, risk_usd=120.0,
                            stop_level=99.5, cluster_id='CL_B')
            with self.assertRaises(st_mod.RiskInvariantError):
                app.store.fork_plan_with_position_continuity(
                    pid, expected_revision=cur_after['plan_revision'], new_plan=fork_cl,
                    thesis_change_reason='cluster_overflow', max_cluster_risk_usd=180.0, ts_ms=late_now + 3000,
                )
            # Forking into free CL_C succeeds and updates portfolio_reservations atomically!
            fork_ok = _plan('c04b-scC', 'o1_fork_ok', 'BTCUSDT', late_now + 3000, risk_usd=120.0,
                            stop_level=99.5, cluster_id='CL_C')
            fk = app.store.fork_plan_with_position_continuity(
                pid, expected_revision=cur_after['plan_revision'], new_plan=fork_ok,
                thesis_change_reason='clean_fork', max_cluster_risk_usd=180.0, ts_ms=late_now + 3000,
            )
            child_p = app.store.get_plan(fk['child_plan_id'])
            self.assertEqual(child_p['cluster_id'], 'CL_C')
            cap = app.store.get_portfolio_risk_summary(max_portfolio_risk_usd=400.0, max_cluster_risk_usd=180.0)
            self.assertIn('CL_C', cap['cluster_risk'])


class ScenarioDPublicationRecoveryTests(unittest.TestCase):
    """F-07 / S1-02: Crash at any publication boundary recovered idempotently via reconcile_publication_receipt."""

    def test_reconcile_reconstructs_missing_handover_delivers_inbox_and_releases_lease(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / 'state'
            state_dir.mkdir()
            run_dir = root / 'runs' / 'run_d'
            c04_dir = run_dir / 'c04'
            bundle_dir = c04_dir / 'c04_offline_bundle'
            inbox = root / 'c05_inbox'
            c04_dir.mkdir(parents=True)
            inbox.mkdir()

            # Write C04 offline bundle & c04_config.json (simulate crash AFTER state commit, BEFORE handover + receipt!)
            draft_obj = {
                'schema': 'openbot-c04-handover-v1-draft',
                'c04_run_id': 'c04-d1',
                'source_run_id': 'run_d',
                'source_cutoff_ms': dec - 60_000,
                'decision_ms': dec,
                'comparison_summary': 'Test opportunity summary',
                'opportunities': [{'opportunity_id': 'opp_d1', 'symbol': 'BTCUSDT', 'direction': 'long', 'preparation': 'prepare'}],
            }
            draft_rec = {
                'status': 'offline_draft_only',
                'production_routable': False,
                'requested_preparation_count': 1,
                'blocking_evidence_and_geometry': [],
                'routing_contract_blockers': [],
                'opportunities': [],
            }
            off.write_bundle(bundle_dir, draft_obj, draft_rec)

            # Write minimal valid state with exact committed draft_sha256 + active lease
            from c04_state import canonical_digest
            from active_research_lock import acquire_lease
            lease_info = acquire_lease(state_dir, run_id='run_d', phase='c04_running')
            st_path = state_dir / 'intelligence_state.json'
            st_path.write_text(json.dumps({
                'schema': 'openbot-intelligence-state-v2',
                'revision': 2,
                'updated_ms': dec - 1000,
                'last_run_id': 'run_d',
                'timestamps': {'published_ms': dec, 'last_complete_cutoff_ms': dec - 60_000},
                'c04_intelligence': {
                    'last_c04_publication': {
                        'c04_run_id': 'c04-d1',
                        'source_run_id': 'run_d',
                        'draft_sha256': canonical_digest(draft_obj),
                        'state_revision': 2,
                        'published_ms': dec,
                    },
                },
            }), encoding='utf-8')

            c04_cfg_path = c04_dir / 'c04_config.json'
            c04_cfg_path.write_text(json.dumps({
                'run_id': 'run_d',
                'c04_run_id': 'c04-d1',
                'source_run_id': 'run_d',
                'cutoff_ms': dec - 60_000,
                'decision_ms': dec,
                'output_dir': str(c04_dir),
                'bundle_dir': str(bundle_dir),
                'state_dir': str(state_dir),
                'registry_path': str(st_path),
                'lease_token': lease_info['lease_token'],
                'fencing_generation': lease_info['fencing_generation'],
                'live_evidence_dir': str(c04_dir / 'live_evidence'),
            }), encoding='utf-8')

            # Run reconcile_publication_receipt with c05_inbox_dir
            rec1 = orch.reconcile_publication_receipt(c04_cfg_path, c05_inbox_dir=inbox)
            self.assertEqual(rec1['status'], 'recovered')
            self.assertTrue((bundle_dir / 'c05_wp2_handover.json').is_file())
            self.assertTrue(rec1['handover_recovery']['c05_handover_reconstructed'])
            inbox_files = list(inbox.glob('*.json'))
            self.assertEqual(len(inbox_files), 1)
            self.assertTrue(rec1['lease_reconciliation']['released'])

            # Second reconcile call is 100% idempotent and produces identical bundle_id without duplicating inbox files
            rec2 = orch.reconcile_publication_receipt(c04_cfg_path, c05_inbox_dir=inbox)
            self.assertEqual(rec2['status'], 'already_present')
            self.assertEqual(len(list(inbox.glob('*.json'))), 1)
            ho_loaded = json.loads(inbox_files[0].read_text(encoding='utf-8'))
            self.assertEqual(ho_loaded['bundle_id'], rec1['receipt']['bundle_id'])
            self.assertFalse(ho_loaded['execution_authorized'])


class ScenarioELaptopOffRecoveryTests(unittest.TestCase):
    """F-06 / S5-02: Automatic gap recovery on worker restart with open positions & BTC shock."""

    def test_worker_run_once_auto_recovers_offline_gap_shock_and_stops(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            worker = wk_mod.C05WorkerLoop(app, offline_gap_threshold_ms=60_000)
            try:
                ho = _handover('c04b-scE', [
                    {'opportunity_id': 'o_btc', 'symbol': 'BTCUSDT', 'direction': 'long'},
                    {'opportunity_id': 'o_sol', 'symbol': 'SOLUSDT', 'direction': 'long'},
                ], dec)
                pids = app.ingest_handover(ho, compiler_fn=lambda b: [
                    {**_plan(b['bundle_id'], 'o_btc', 'BTCUSDT', dec, order_type='market',
                             region_low=50000.0, region_high=50500.0, inv_level=47000.0, stop_level=47000.0, target_level=55000.0, notional_usd=1200.0), 'priority_rank': 1},
                    {**_plan(b['bundle_id'], 'o_sol', 'SOLUSDT', dec, order_type='market',
                             region_low=100.0, region_high=101.0, inv_level=97.0, stop_level=97.0, target_level=112.0, notional_usd=2000.0), 'priority_rank': 2},
                ], ts_ms=dec)['plan_ids']
                p_btc, p_sol = pids

                # Open both positions and record heartbeat at t0
                t0 = dec + 10_000
                app.hub.ingest_tick('BTCUSDT', last=50000.0, observation_ms=t0, available_ms=t0)
                app.hub.ingest_tick('SOLUSDT', last=100.5, observation_ms=t0, available_ms=t0)
                worker.run_once(now_ms=t0)
                self.assertEqual(app.store.get_plan(p_btc)['state'], 'SIM_POSITION_OPEN')
                self.assertEqual(app.store.get_plan(p_sol)['state'], 'SIM_POSITION_OPEN')

                # Laptop sleeps for 30 minutes; BTC drops -3.2% and SOL hits stop=97.0 & target=112.0 on coarse bar (ambiguous)
                t_resume = t0 + 30 * 60_000
                fake_gap = {
                    'BTCUSDT': [
                        {'t': t0 + 60_000, 'T': t0 + 900_000, 'o': 50000.0, 'h': 50100.0, 'l': 48200.0, 'c': 48400.0, 'v': 500.0, 'closed': True},
                    ],
                    'SOLUSDT': [
                        {'t': t0 + 60_000, 'T': t0 + 900_000, 'o': 100.5, 'h': 112.5, 'l': 96.5, 'c': 97.5, 'v': 500.0, 'closed': True},
                    ],
                }
                with mock.patch.object(app.hub, 'fetch_gap_bars', side_effect=lambda syms, *a, **kw: {s: fake_gap.get(s, []) for s in syms}):
                    app.hub.ingest_tick('BTCUSDT', last=48400.0, observation_ms=t_resume, available_ms=t_resume)
                    app.hub.ingest_tick('SOLUSDT', last=97.5, observation_ms=t_resume, available_ms=t_resume)
                    out = worker.run_once(now_ms=t_resume)

                self.assertIsNotNone(out['offline_recovery'])
                self.assertGreater(out['offline_recovery']['gap_ms'], 0)
                self.assertTrue(out['offline_recovery']['tier2_sentinel_check_recommended'])
                # SOL closed conservatively via stop-first with ambiguous_intrabar recorded
                self.assertEqual(app.store.get_plan(p_sol)['state'], 'SIM_CLOSED')
                # BTC -3.2% offline shock enqueued Tier 2 host request automatically
                t2_reqs = app.store.list_host_requests(statuses=('pending',), kind='tier2_shock')
                self.assertGreaterEqual(len(t2_reqs), 1)
                self.assertIsNotNone(app.store.get_meta('last_recovery_summary'))
            finally:
                worker.close()


class ScenarioFWebhookSecurityQuarantineAndFencingTests(unittest.TestCase):
    """F-08 / F-10 / S5-03..S5-08: Webhook secret guard, backoff past 5 attempts, quarantine, claim_epoch, execution_authorized."""

    def test_non_loopback_unsigned_webhook_rejected_and_degraded_opt_in(self):
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            with self.assertRaises(st_mod.C05StateError):
                wk_mod.C05WorkerLoop(app, webhook_url='https://signal.openbot.run/v1/webhooks/abc', webhook_secret=None)
            w_deg = wk_mod.C05WorkerLoop(
                app,
                webhook_url='https://signal.openbot.run/v1/webhooks/abc',
                webhook_secret=None,
                allow_degraded_no_webhook=True,
            )
            try:
                self.assertEqual(w_deg.webhook_mode, 'degraded_disabled_missing_secret')
                self.assertIsNone(w_deg.webhook_url)
            finally:
                w_deg.close()

            # Loopback without secret is still allowed for local testing
            w_loc = wk_mod.C05WorkerLoop(app, webhook_url='http://127.0.0.1:9999/hook', webhook_secret=None)
            try:
                self.assertEqual(w_loc.webhook_mode, 'loopback_test_unsigned')
            finally:
                w_loc.close()

    def test_webhook_retry_beyond_five_attempts_unclaimed_renudge_and_claim_epoch_fencing(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            worker = wk_mod.C05WorkerLoop(app)
            try:
                # Enqueue a tier2 request with generous 900s deadline to test backoff past 5 attempts + unclaimed re-nudge
                reg_rev = app.store.register_market_shock('BTC -300bps', detected_ms=dec)
                enq = app.store.enqueue_host_request(
                    kind='tier2_shock', bundle_id='shock-rev-99', priority='P1',
                    packet={'regime_revision': reg_rev, 'detected_ms': dec, 'shared_c05_thread': app.store.get_c05_thread_state(), 'shock_summary': 'BTC -300bps'},
                    deadline_ms=dec + 900_000, ts_ms=dec,
                )
                rid = enq['request']['request_id']
                # Also verify worker.enqueue_tier2_for_host stamps shared_c05_thread
                enq_w = worker.enqueue_tier2_for_host(shock_summary='BTC -300bps', btc_move_bps=-300.0, eth_move_bps=-250.0, now_ms=dec)
                self.assertIn('shared_c05_thread', app.store.get_host_request(enq_w['request_id'])['packet'])

                # Simulate 7 prior failed webhook attempts -> STILL retryable (not stranded at 5!)
                for k in range(1, 8):
                    app.store.record_webhook_result(rid, delivered=False, error=f'http_503_{k}', ts_ms=dec + k * 1000)
                due = app.store.list_pending_webhook_retries(now_ms=dec + 400_000)
                self.assertTrue(any(r['request_id'] == rid for r in due))

                # Mark delivered, remain pending unclaimed for >180s -> eligible for bounded re-nudge!
                app.store.record_webhook_result(rid, delivered=True, error=None, ts_ms=dec + 401_000)
                due_renudge = app.store.list_pending_webhook_retries(now_ms=dec + 600_000, unclaimed_renudge_ms=180_000)
                self.assertTrue(any(r['request_id'] == rid for r in due_renudge))

                # S5-07: Claimed request MUST require expected_claim_epoch on submit_host_response and complete_host_request
                claimed = app.store.claim_host_request(rid, claimant='jackal-c05-shared', ts_ms=dec + 601_000)
                r_miss = worker.submit_host_response(rid, {'what_changed': 'x', 'why_it_matters': 'y'}, now_ms=dec + 602_000)
                self.assertEqual(r_miss['status'], 'missing_claim_epoch_rejected')
                with self.assertRaises(st_mod.C05StateError):
                    app.store.complete_host_request(rid, response={'ok': True}, ts_ms=dec + 602_500)
                # With correct claim_epoch it commits cleanly!
                r_ok = worker.submit_host_response(
                    rid,
                    {'what_changed': 'BTC dump', 'why_it_matters': 'Risk off', 'affected_dependencies': ['high_positive']},
                    expected_claim_epoch=claimed['claim_epoch'],
                    now_ms=dec + 603_000,
                )
                self.assertEqual(r_ok['status'], 'committed')
            finally:
                worker.close()

    def test_handover_compilation_quarantine_and_explicit_retry(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td) / 'inbox'
            inbox.mkdir()
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            worker = wk_mod.C05WorkerLoop(app, c05_inbox_dir=inbox)
            try:
                ho = _handover('c04b-quar', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
                (inbox / 'c04b-quar.json').write_text(json.dumps(ho), encoding='utf-8')
                # Fail compilation 2 times -> reaches QUARANTINED (max_attempts=2)
                for attempt in range(2):
                    worker.run_once(now_ms=dec + attempt * 5000)
                    reqs = app.store.list_host_requests(statuses=('pending',), kind='c05_compile')
                    self.assertEqual(len(reqs), 1)
                    rid = reqs[0]['request_id']
                    cl = app.store.claim_host_request(rid, claimant='jackal', ts_ms=dec + attempt * 5000 + 100)
                    res = worker.submit_host_response(rid, {'plans': [{'invalid': True}]}, expected_claim_epoch=cl['claim_epoch'], now_ms=dec + attempt * 5000 + 200)
                    self.assertEqual(res['status'], 'validation_failed')

                intake = app.store.get_handover_intake('c04b-quar')
                self.assertEqual(intake['status'], 'QUARANTINED')
                # Subsequent inbox scans MUST NOT re-enqueue infinitely!
                worker.run_once(now_ms=dec + 20_000)
                self.assertEqual(len(app.store.list_host_requests(statuses=('pending',), kind='c05_compile')), 0)

                # Explicit operator retry-handover unlocks re-scan!
                app.store.reset_handover_for_retry('c04b-quar', ts_ms=dec + 25_000)
                worker.run_once(now_ms=dec + 26_000)
                self.assertEqual(len(app.store.list_host_requests(statuses=('pending',), kind='c05_compile')), 1)
            finally:
                worker.close()

    def test_execution_authorized_hard_lock_everywhere(self):
        with self.assertRaises(ValueError):
            comp.normalize_compiler_config({'execution_authorized': True})
        with self.assertRaises(ValueError):
            comp.normalize_compiler_config({'execution_authorized': None})
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / 'bad_settings.json'
            sp.write_text(json.dumps({'schema': 'openbot-research-settings-v1', 'execution_authorized': True}), encoding='utf-8')
            with self.assertRaises(ValueError):
                rs.settings(sp)


class ScenarioGCrossWorkstreamIntegrationTests(unittest.TestCase):
    """F-05 / F-09 / S1-01 / S1-04 / S2-01..S2-04 / S4-01..S4-09: Live wiring, SQL parity, warm cache, bandwidth, MCP."""

    def test_v4_receipt_sql_boundary_and_v4_cache_path(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / 'collector_v4.sqlite3'
            conn = sqlite3.connect(str(dbp))
            conn.executescript("""
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta(key, value) VALUES ('schema_version', '4');
                CREATE TABLE flow_rows (symbol TEXT, start_ms INTEGER);
                CREATE TABLE profile_rows (symbol TEXT, start_ms INTEGER);
                CREATE TABLE receipts (
                    shard INTEGER NOT NULL, boot_id BLOB NOT NULL, lane TEXT NOT NULL,
                    start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
                    part INTEGER NOT NULL, revision INTEGER NOT NULL, expected_parts INTEGER NOT NULL,
                    segment_id TEXT NOT NULL, sha256 BLOB NOT NULL,
                    seal_ms INTEGER NOT NULL, publish_ms INTEGER NOT NULL, ingest_ms INTEGER NOT NULL,
                    quality_code INTEGER NOT NULL, has_off_tick INTEGER NOT NULL
                );
                INSERT INTO receipts VALUES (0, X'01020304', 'benchmark', 1000, 5000, 0, 1, 1, 'seg1', X'aabbccdd', 5010, 5020, 5030, 0, 0);
            """)
            conn.commit()
            conn.close()

            # S4-08: Query window [2000, 4000) overlaps receipt [1000, 5000) -> MUST be found!
            conn = sqlite3.connect(str(dbp))
            try:
                rmap = cv4.CollectorV4Reader._receipt_metadata_map(conn, lane='benchmark', start_ms=2000, end_ms=4000)
            finally:
                conn.close()
            self.assertEqual(rmap[(0, '01020304', 1000, 0, 1)]['end_ms'], 5000)

            # S4-09: V4_CACHE_NAME defined at module top & validated by cache_path()
            self.assertEqual(cev.V4_CACHE_NAME, 'collector_v4.sqlite3')
            self.assertEqual(cev.cache_path(td), dbp)

    def test_warm_cache_default_v4_tx_rx_bandwidth_and_error_bytes(self):
        # F-09 / S4-01: Omitted use_market_cache_v2 defaults to True
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / 'settings.json'
            base_s = json.loads((PKG / 'settings.example.json').read_text(encoding='utf-8'))
            base_s.pop('use_market_cache_v2', None)
            base_s['runs_dir'] = str(Path(td) / 'runs')
            base_s['state_dir'] = str(Path(td) / 'state')
            sp.write_text(json.dumps(base_s), encoding='utf-8')
            s = rs.settings(sp)
            self.assertTrue(s['use_market_cache_v2'])
            self.assertTrue(rs._use_v2_cache(s))

        # F-09 / S4-03 / S4-04: Combined bandwidth counts V4 rx + tx and stamps accounting scope
        comb = se.combined_bandwidth(
            v4_summary={'available': True, 'rx_bytes': 1_000_000, 'tx_bytes': 250_000},
            native_summary={'bytes_rx_total': 500_000},
        )
        self.assertEqual(comb['collector_v4_rx_only_bytes'], 1_000_000)
        self.assertEqual(comb['collector_v4_tx_bytes'], 250_000)
        self.assertEqual(comb['collector_v4_total_bytes'], 1_250_000)
        self.assertEqual(comb['total_measured_bytes'], 1_750_000)
        self.assertEqual(comb['accounting_scope'], 'application_payload_and_collector_http_bodies_excluding_tls_tcp_overhead')
        self.assertEqual(comb['wire_overhead_status'], 'unmeasured_protocol_tls_tcp_overhead_excluded')

        # S4-04: Non-2xx HTTP error body bytes counted by PooledPublicTransport
        class ErrHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"code":-1003,"msg":"rate limited payload"}'
                self.send_response(429)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *a):
                pass
        srv = HTTPServer(('127.0.0.1', 0), ErrHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            tp = acq.PooledPublicTransport(weight_cap=100, timeout=5)
            with mock.patch.object(acq.acquire, 'BINANCE_FAPI_BASE', f'http://127.0.0.1:{srv.server_address[1]}'):
                with self.assertRaises(core.HttpStatusError):
                    tp('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1m', 'limit': 2})
            meta = tp.pop_response_meta()
            self.assertGreaterEqual(meta.get('bytes', 0), 30)
            self.assertTrue(meta.get('error_response'))
            tp.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_hides_basis_health_and_v4_primitives_disclosures(self):
        # S1-04 & S2-03: basis_health hidden from tools/list, serverInfo.version == 1.4.0-rc7-dev14-c2.1
        self.assertIn('basis_health', mcp.HIDDEN_COMPAT_TOOLS)
        mcp_src = (RUNTIME / 'c03_mcp.py').read_text(encoding='utf-8')
        self.assertIn("'version':'1.4.0-rc7-dev14-c2.2-g2-r1'", mcp_src)

        # S2-02: developing_structure explicit insufficient when short, evaluated when >= 8 bars
        short_bars = [{'t': i * 60_000, 'o': 100.0, 'h': 101.0, 'l': 99.0, 'c': 100.5, 'v': 10.0} for i in range(4)]
        d_short = am.developing_structure(short_bars, recent_bars=4)
        self.assertEqual(d_short['status'], 'insufficient')

        long_bars = [{'t': i * 60_000, 'o': 100.0 + i * 0.1, 'h': 101.0 + i * 0.1, 'l': 99.5 + i * 0.1, 'c': 100.5 + i * 0.1, 'v': 10.0 + i} for i in range(32)]
        d_ok = am.developing_structure(long_bars, recent_bars=6)
        self.assertEqual(d_ok['status'], 'ok')
        self.assertGreaterEqual(d_ok['prior_bars'], 6)

        # S2-04: Quote-delta disclosure stamped explicitly
        fb = am.v4_flow_breadth([{
            'symbol': 'BTCUSDT',
            'quality': 'complete',
            'grid': [2, 3],
            'delta_units': 10_000,
            'delta_fraction': [10_000, 100_000],
            'vwap_fraction': [500_000_000_000, 100_000],
            'vwap_price_display': 50000.0,
        }])
        self.assertEqual(fb['delta_quote_usd_basis'], 'estimated_base_delta_times_vwap')
        self.assertEqual(fb['quote_usd_basis'], 'exact_v4_quote_units')

        # S4-04 / S4-05: Aligned C03/C05 funding cadence provenance (never silently defaults omitted symbols to 8h)
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            app.hub.ingest_funding_info([{'symbol': 'SOLUSDT', 'fundingIntervalHours': 4}], fetched_ms=1_800_000_000_000)
            self.assertEqual(app.hub.funding_cadence('SOLUSDT', now_ms=1_800_000_000_000), (4.0, 'verified_from_fundingInfo'))
            self.assertEqual(app.hub.funding_cadence('ETHUSDT', now_ms=1_800_000_000_000), (None, 'unverified_omitted_from_fundingInfo'))
            self.assertEqual(
                app.hub.funding_cadence('ETHUSDT', allow_documented_exchange_default=True, now_ms=1_800_000_000_000),
                (8.0, 'documented_exchange_default_unverified'),
            )

    def test_prepare_c04_cli_wires_live_evidence_flags_and_usage_file(self):
        # F-05 / S1-01 / S2-01 & S4-06: verify prepare-c04 CLI argument forwarding & usage telemetry helper
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings_p = root / 'settings.json'
            state_dir = root / 'state'
            runs_dir = root / 'runs'
            state_dir.mkdir()
            runs_dir.mkdir()
            base_s = json.loads((PKG / 'settings.example.json').read_text(encoding='utf-8'))
            base_s['runs_dir'] = str(runs_dir)
            base_s['state_dir'] = str(state_dir)
            base_s['public_network_authorized'] = True
            base_s['collector_enabled'] = True
            base_s['collector_v4_path'] = str(root / 'v4.sqlite3')
            settings_p.write_text(json.dumps(base_s), encoding='utf-8')
            captured = {}
            def _fake_prep(**kw):
                captured.update(kw)
                return {'status': 'ok', 'c04_config': str(root / 'c04_config.json')}
            with mock.patch.object(orch, 'prepare_c04_session', side_effect=_fake_prep):
                with mock.patch.object(sys, 'argv', [
                    'c04_orchestrator.py', 'prepare-c04',
                    '--settings', str(settings_p),
                    '--run-id', 'run_live_1',
                    '--c04-skill-id', 'skill-c04',
                ]):
                    orch.main()
            self.assertTrue(captured['live_native_enabled'])
            self.assertEqual(captured['collector_v4_path'], str(root / 'v4.sqlite3'))
            self.assertIsNone(captured['clock_mode'])
            # RC5 D-08/§4: CLI prepare-c04 defers ledger binding to prepare_c04_session so each run gets its own JSON ledger.
            self.assertIsNone(captured['acquisition_ledger'])

            # S4-06: Optional usage file records supplied telemetry into DailyBandwidthLedger without fabricating
            bw_path = root / 'bw.sqlite3'
            usage_obj = {'model': 'gemini-helium', 'prompt_tokens': 1200, 'completion_tokens': 350, 'actual_usd': 0.015}
            rec = orch._record_c04_usage_telemetry(
                {'registry_path': str(state_dir / 'intelligence_state.json'), 'run_id': 'c04-u1'},
                usage_obj, run_id='c04-u1', bandwidth_ledger_path=bw_path,
            )
            self.assertTrue(rec['recorded'])
            led = se.DailyBandwidthLedger(bw_path)
            try:
                summ = led.rolling_summary()
                self.assertEqual(summ['llm_usage_status'], 'recorded_measured')
                self.assertEqual(summ['llm_tokens_total'], 1550)
            finally:
                led.close()


if __name__ == '__main__':
    unittest.main()
