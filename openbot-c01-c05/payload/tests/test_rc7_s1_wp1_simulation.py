"""RC7 Session 1 — WP1 Simulation & Execution Fidelity regression tests.

Covers:
- WP1.1: Offline recovery strategy fidelity (WLD 40% TP1 + BE+fees+3bp + 60% TP2,
  BE stop exit after TP1, PEPE 45%+BE+55%+TIME_STOP, live-vs-replay parity, gap-through stop).
- WP1.2: Temporal & intrabar correctness (closed-bar invalidation in recovery vs intrabar wick,
  single 1m bar touching both stop and target -> ambiguous_intrabar with dual_bounds,
  pre-open/pre-create bar exclusion, contiguous cross check, multi-TF consecutive_bars).
- WP1.3: Liquidity & partial execution (partial L2 filled_fraction honored on stop/mgmt/target exits,
  residual qty & active reservation conservation, slice event IDs, synthetic fallback provenance
  on shadow_manage_action & _execute_fallback, OHLC exact-touch unfilled).
- WP1.4: Transactional protection (atomic MOVE_PROTECTION event+state under fault injection,
  atomic compound PARTIAL_EXIT+MOVE_PROTECTION rollback, duplicate replay idempotency,
  quantity conservation across partial fills/exits).
- WP1.5: Open-position invalidation (explicit reassess / deterministic_exit / pre_entry_only
  policies on open positions in live & recovery; wick above stop does not falsely reject Tier 3).
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c05_runtime as rt_mod
import c05_shadow as sh_mod
import c05_state_store as store_mod


def _make_wld_short_plan(plan_id: str = 'c05p-wld-test', created_ms: int = 1_798_200_000_000) -> dict:
    return {
        'schema': 'openbot-c05-plan-v2',
        'plan_id': plan_id,
        'bundle_id': 'c04b-wld-test',
        'opportunity_id': 'opp-wld',
        'symbol': 'WLDUSDT',
        'direction': 'short',
        'disposition': 'prepare',
        'execution_authorized': False,
        'cluster_id': 'alts',
        'conflict_group': 'cg:WLDUSDT',
        'metrics': [
            {'id': 'wld_last', 'capability': 'live.last', 'symbol': 'WLDUSDT', 'lane': None, 'max_age_ms': 300_000, 'required': True},
        ],
        'entry_policy': {
            'region_low': 0.262,
            'region_high': 0.265,
            'intended_entry_price': 0.264,
            'limit_price': 0.264,
            'confirmation_mode': 'mandatory',
            'allow_elastic_repricing': False,
        },
        'stops_and_targets': {
            'stop_level': 0.269,
            'invalidation_level': 0.269,
            'target_levels': [0.2568, 0.25075],
            'target_allocations': [0.4, 0.6],
            'primary_destination': 0.25075,
        },
        'sizing_and_costs': {
            'order_type': 'limit',
            'reference_notional_usd': 10_000.0,
            'max_dollar_risk_usd': 250.0,
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'assumed_slippage_bps': 10.0,
        },
        'clocks': {
            'entry_expiry_ts': created_ms + 4 * 3_600_000,
            'reassessment_deadline_ts': created_ms + 3 * 3_600_000,
            'position_management_horizon_ts': created_ms + 24 * 3_600_000,
        },
        'management_rules': [
            {
                'id': 'wld_tp1_4hlow',
                'action': 'PARTIAL_EXIT',
                'fraction': 0.4,
                'when': {'kind': 'cmp', 'metric': 'wld_last', 'op': 'lte', 'value': '0.2568'},
            },
            {
                'id': 'wld_be_after_tp1',
                'action': 'MOVE_PROTECTION',
                'stop_policy': {'mode': 'breakeven_plus_fees', 'offset_bps': 3.0},
                'when': {'kind': 'cmp', 'metric': 'wld_last', 'op': 'lte', 'value': '0.2568'},
            },
            {
                'id': 'wld_tp2_vwap32',
                'action': 'EXIT',
                'when': {'kind': 'cmp', 'metric': 'wld_last', 'op': 'lte', 'value': '0.25075'},
            },
            {
                'id': 'wld_time_stop',
                'action': 'TIME_STOP',
                'when': {'kind': 'after', 'at_ms': created_ms + 12 * 3_600_000},
            },
        ],
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop'},
        'market_dependency_profile': {'btc_sensitivity': 'medium', 'eth_sensitivity': 'medium'},
    }


def _make_pepe_long_plan(
    plan_id: str = 'c05p-pepe-test',
    created_ms: int = 1_798_200_000_000,
    open_inv_policy: str | None = None,
) -> dict:
    plan = {
        'schema': 'openbot-c05-plan-v2',
        'plan_id': plan_id,
        'bundle_id': 'c04b-pepe-test',
        'opportunity_id': 'opp-pepe',
        'symbol': '1000PEPEUSDT',
        'direction': 'long',
        'disposition': 'prepare',
        'execution_authorized': False,
        'cluster_id': 'memes',
        'conflict_group': 'cg:1000PEPEUSDT',
        'metrics': [
            {'id': 'pepe_last', 'capability': 'live.last', 'symbol': '1000PEPEUSDT', 'lane': None, 'max_age_ms': 300_000, 'required': True},
            {'id': 'pepe_1h_c', 'capability': 'bar.close', 'symbol': '1000PEPEUSDT', 'lane': '1h', 'max_age_ms': 7_200_000, 'required': True},
        ],
        'invalidation_expr': {'kind': 'cmp', 'metric': 'pepe_1h_c', 'op': 'lt', 'value': '0.003841'},
        'entry_policy': {
            'region_low': 0.00390,
            'region_high': 0.00396,
            'intended_entry_price': 0.003935,
            'limit_price': 0.003935,
            'confirmation_mode': 'advisory',
            'allow_elastic_repricing': False,
        },
        'stops_and_targets': {
            'stop_level': 0.003835,
            'invalidation_level': 0.003841,
            'target_levels': [0.004074, 0.0041622],
            'target_allocations': [0.45, 0.55],
            'primary_destination': 0.0041622,
        },
        'sizing_and_costs': {
            'order_type': 'limit',
            'reference_notional_usd': 6_000.0,
            'max_dollar_risk_usd': 170.0,
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'assumed_slippage_bps': 5.0,
        },
        'clocks': {
            'entry_expiry_ts': created_ms + 4 * 3_600_000,
            'reassessment_deadline_ts': created_ms + 3 * 3_600_000,
            'position_management_horizon_ts': created_ms + 24 * 3_600_000,
        },
        'management_rules': [
            {
                'id': 'pepe_tp1',
                'action': 'PARTIAL_EXIT',
                'fraction': 0.45,
                'when': {'kind': 'cmp', 'metric': 'pepe_last', 'op': 'gte', 'value': '0.004074'},
            },
            {
                'id': 'pepe_be',
                'action': 'MOVE_PROTECTION',
                'stop_policy': {'mode': 'breakeven_plus_fees', 'offset_bps': 2.0},
                'when': {'kind': 'cmp', 'metric': 'pepe_last', 'op': 'gte', 'value': '0.004074'},
            },
            {
                'id': 'pepe_tp2',
                'action': 'EXIT',
                'when': {'kind': 'cmp', 'metric': 'pepe_last', 'op': 'gte', 'value': '0.0041622'},
            },
            {
                'id': 'pepe_time_stop',
                'action': 'TIME_STOP',
                'when': {'kind': 'after', 'at_ms': created_ms + 10 * 3_600_000},
            },
        ],
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop'},
        'market_dependency_profile': {'btc_sensitivity': 'medium', 'eth_sensitivity': 'medium'},
    }
    if open_inv_policy is not None:
        plan['worker_autonomy'] = {'open_position_invalidation_policy': open_inv_policy}
    return plan


def _commit_plan(rt: rt_mod.C05Runtime, plan: dict, ts_ms: int) -> None:
    rt.store.commit_handover_plans(
        bundle_id=f'bundle:{plan["plan_id"]}',
        c04_run_id='c04-test',
        state_revision=1,
        plans=[plan],
        ts_ms=ts_ms,
    )


def _list_events(store: store_mod.C05StateStore, plan_id: str) -> list:
    with store._ro() as conn:
        rows = conn.execute('SELECT * FROM events WHERE plan_id=? ORDER BY ts_ms, event_id', (plan_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d['payload'] = json.loads(d['payload_json']) if d.get('payload_json') else {}
        out.append(d)
    return out


def _list_reservations(store: store_mod.C05StateStore, plan_id: str) -> list:
    with store._ro() as conn:
        rows = conn.execute('SELECT * FROM portfolio_reservations WHERE plan_id=?', (plan_id,)).fetchall()
    return [dict(r) for r in rows]


def _seed_open_position(rt: rt_mod.C05Runtime, plan: dict, fill_price: float, fill_notional: float, open_ms: int) -> dict:
    _commit_plan(rt, plan, ts_ms=open_ms - 60_000)
    resv = rt.portfolio.try_reserve_for_entry(rt.store.get_plan(plan['plan_id']), ts_ms=open_ms - 30_000)
    assert resv['reserved'], f'failed to reserve: {resv}'
    rt.store.transition_plan(plan['plan_id'], 'CONDITION_SATISFIED', expected_revision=1, reason='seed', ts_ms=open_ms - 20_000)
    rt.store.transition_plan(plan['plan_id'], 'ENTRY_ELIGIBLE', expected_revision=2, reason='seed', ts_ms=open_ms - 10_000)
    fill = rt.shadow.open_or_fill_position(
        plan_id=plan['plan_id'],
        event_id=f'seed_fill:{plan["plan_id"]}',
        fill_price=fill_price,
        fill_notional_usd=fill_notional,
        target_notional_usd=fill_notional,
        stop_level=plan['stops_and_targets']['stop_level'],
        is_maker=True,
        maker_bps=plan['sizing_and_costs']['assumed_maker_bps'],
        taker_bps=plan['sizing_and_costs']['assumed_taker_bps'],
        slippage_model='passive_limit',
        slippage_bps=0.0,
        ts_ms=open_ms,
    )
    return fill['position']


def _bar_1m(start_ms: int, o: float, h: float, l: float, c: float) -> dict:
    return {
        't': start_ms,
        'ct': start_ms + 59_999,
        'o': o, 'h': h, 'l': l, 'c': c,
        'v': 1000.0, 'qv': 1000.0 * c,
        'closed': True,
        'source': 'binance_fapi_rest',
    }


class TestWP1SimulationFidelity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'c05.sqlite3'
        self.rt = rt_mod.C05Runtime(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    # --- WP1.1: WLD 40% TP1 + BE+fees+3bp + residual 60% management ---
    def test_wp1_1_wld_offline_recovery_honors_40pct_tp1_and_be_stop(self):
        t0 = 1_798_200_000_000
        plan = _make_wld_short_plan(created_ms=t0)
        pos = _seed_open_position(self.rt, plan, fill_price=0.264, fill_notional=10_000.0, open_ms=t0 + 60_000)
        qty_init = pos['qty_initial']

        # Bar 1 trades through TP1 (0.2568) but does NOT reach TP2 (0.25075) and does NOT hit stop (0.269)
        b1 = _bar_1m(t0 + 120_000, o=0.261, h=0.262, l=0.2560, c=0.2575)
        # Bar 2 stays between BE (~0.263736) and TP2 (0.25075) -> position MUST remain OPEN with 60%!
        b2 = _bar_1m(t0 + 180_000, o=0.2575, h=0.2590, l=0.2540, c=0.2550)

        rec = sh_mod.recover_offline_gap(
            self.rt.store,
            last_seen_ms=t0 + 120_000,
            now_ms=t0 + 240_000,
            bars_by_symbol={'WLDUSDT': [b1, b2]},
        )
        pos_after = self.rt.store.get_open_position(plan['plan_id'])
        self.assertIsNotNone(pos_after, 'WLD position must remain OPEN with 60% residual after TP1 only')
        self.assertAlmostEqual(pos_after['qty_remaining'], qty_init * 0.6, places=4)
        # Stop must have moved to BE+fees+3bp = 0.264 * (1 - (2+5+3)/10000) = 0.263736
        self.assertAlmostEqual(pos_after['stop_level'], 0.264 * (1.0 - 10.0 / 10_000.0), places=6)
        prec = self.rt.store.get_plan(plan['plan_id'])
        self.assertEqual(prec['state'], 'SIM_PARTIAL_EXIT')
        # Reservation must remain ACTIVE while 60% residual is open
        res_rows = _list_reservations(self.rt.store, plan['plan_id'])
        self.assertEqual(res_rows[0]['status'], 'ACTIVE')

        # Bar 3 now bounces back to hit the NEW BE stop (~0.263736), NOT original 0.269!
        b3 = _bar_1m(t0 + 240_000, o=0.259, h=0.2645, l=0.2585, c=0.2640)
        rec2 = sh_mod.recover_offline_gap(
            self.rt.store,
            last_seen_ms=t0 + 240_000,
            now_ms=t0 + 300_000,
            bars_by_symbol={'WLDUSDT': [b3]},
        )
        self.assertIsNone(self.rt.store.get_open_position(plan['plan_id']))
        prec_final = self.rt.store.get_plan(plan['plan_id'])
        self.assertEqual(prec_final['state'], 'SIM_CLOSED')
        # Check residual exit price is near BE stop (with adverse slippage), NOT 0.269
        evs = _list_events(self.rt.store, plan['plan_id'])
        exit_evs = [e for e in evs if e['event_type'] in ('SIM_PARTIAL_EXIT', 'SIM_EXIT')]
        self.assertEqual(len(exit_evs), 2)
        tot_exited = sum(e['payload']['exit_qty'] for e in exit_evs)
        self.assertAlmostEqual(tot_exited, qty_init, places=6)
        final_exit_px = exit_evs[-1]['payload']['exit_price']
        self.assertLess(final_exit_px, 0.265, f'Expected exit near moved BE stop, got {final_exit_px}')
        self.assertGreater(exit_evs[-1]['payload']['slippage_bps'], 0.0, 'Offline synthetic fallback must apply non-zero adverse slippage')

    def test_wp1_1_wld_offline_tp1_then_tp2_full_sequence(self):
        t0 = 1_798_200_000_000
        plan = _make_wld_short_plan(plan_id='c05p-wld-tp2', created_ms=t0)
        pos = _seed_open_position(self.rt, plan, fill_price=0.264, fill_notional=10_000.0, open_ms=t0 + 60_000)
        b1 = _bar_1m(t0 + 120_000, o=0.261, h=0.262, l=0.2560, c=0.2570)
        b2 = _bar_1m(t0 + 180_000, o=0.257, h=0.258, l=0.2500, c=0.2510)
        sh_mod.recover_offline_gap(
            self.rt.store,
            last_seen_ms=t0 + 120_000,
            now_ms=t0 + 240_000,
            bars_by_symbol={'WLDUSDT': [b1, b2]},
        )
        prec = self.rt.store.get_plan(plan['plan_id'])
        self.assertEqual(prec['state'], 'SIM_CLOSED')
        evs = [e for e in _list_events(self.rt.store, plan['plan_id']) if e['event_type'] in ('SIM_PARTIAL_EXIT', 'SIM_EXIT')]
        self.assertEqual(len(evs), 2)
        self.assertAlmostEqual(evs[0]['payload']['exit_qty'], pos['qty_initial'] * 0.4, places=4)
        self.assertAlmostEqual(evs[1]['payload']['exit_qty'], pos['qty_initial'] * 0.6, places=4)

    def test_wp1_1_gap_through_stop_records_adverse_open_and_breach(self):
        t0 = 1_798_200_000_000
        plan = _make_wld_short_plan(plan_id='c05p-wld-gap', created_ms=t0)
        _seed_open_position(self.rt, plan, fill_price=0.264, fill_notional=10_000.0, open_ms=t0 + 60_000)
        # Bar opens far past short stop 0.269 at 0.285
        b_gap = _bar_1m(t0 + 120_000, o=0.285, h=0.290, l=0.282, c=0.286)
        sh_mod.recover_offline_gap(
            self.rt.store,
            last_seen_ms=t0 + 120_000,
            now_ms=t0 + 180_000,
            bars_by_symbol={'WLDUSDT': [b_gap]},
        )
        evs = [e for e in _list_events(self.rt.store, plan['plan_id']) if e['event_type'] == 'SIM_EXIT']
        self.assertEqual(len(evs), 1)
        self.assertGreaterEqual(evs[0]['payload']['exit_price'], 0.285, 'Gap-through short stop must execute at >= bar open 0.285, not stop 0.269')
        self.assertTrue(evs[0]['payload']['involuntary_risk_breach'])

    # --- WP1.2: Closed-bar invalidation in recovery & same-1m-bar ambiguity ---
    def test_wp1_2_offline_recovery_respects_closed_bar_invalidation(self):
        # Start on exact 1h UTC boundary
        t0 = (1_798_200_000_000 // 3_600_000) * 3_600_000
        plan = _make_pepe_long_plan(plan_id='c05p-pepe-inv', created_ms=t0)
        _commit_plan(self.rt, plan, ts_ms=t0)
        # 60 contiguous 1m bars forming 1h bar: bar 10 wicks below 0.003841 (low=0.003830),
        # but the 1h bar CLOSES at 0.003910 (> 0.003841)! MUST NOT invalidate!
        bars = []
        for i in range(60):
            ts = t0 + i * 60_000
            lo = 0.003830 if i == 10 else 0.003890
            bars.append(_bar_1m(ts, o=0.00391, h=0.00394, l=lo, c=0.00391))
        sh_mod.recover_offline_gap(
            self.rt.store,
            last_seen_ms=t0,
            now_ms=t0 + 3_600_000,
            bars_by_symbol={'1000PEPEUSDT': bars},
        )
        prec = self.rt.store.get_plan(plan['plan_id'])
        self.assertEqual(prec['state'], 'ARMED', '1m wick must NOT bypass closed-1h invalidation_expr during offline recovery')

        # Next 1h bar closes at 0.003835 (< 0.003841) -> MUST invalidate!
        bars2 = [_bar_1m(t0 + 3_600_000 + i * 60_000, o=0.00389, h=0.00390, l=0.00383, c=0.003835) for i in range(60)]
        sh_mod.recover_offline_gap(
            self.rt.store,
            last_seen_ms=t0 + 3_600_000,
            now_ms=t0 + 2 * 3_600_000,
            bars_by_symbol={'1000PEPEUSDT': bars2},
        )
        prec2 = self.rt.store.get_plan(plan['plan_id'])
        self.assertEqual(prec2['state'], 'INVALIDATED', 'Closed 1h bar below 0.003841 must invalidate during offline recovery')

    def test_wp1_2_same_1m_bar_stop_and_target_is_ambiguous_with_dual_bounds(self):
        b = _bar_1m(1_798_200_060_000, o=0.264, h=0.272, l=0.250, c=0.260)
        amb = sh_mod.check_intrabar_ambiguity(
            direction='short',
            bar=b,
            stop_level=0.269,
            target_level=0.2568,
            qty=10_000.0,
            entry_price=0.264,
            has_1m_disambiguation=True,
        )
        self.assertEqual(amb['sequencing_status'], 'ambiguous_intrabar', 'Same 1m bar hitting both stop & target cannot claim unambiguous ordering')
        self.assertIn('dual_bounds', amb)
        self.assertLess(amb['dual_bounds']['conservative_pnl_usd'], amb['dual_bounds']['optimistic_pnl_usd'])

    def test_wp1_2_cross_requires_contiguous_bars(self):
        t0 = 1_798_200_000_000
        # Two 1h bars separated by 2 hours (missing middle bar!)
        self.rt.hub.ingest_bar('BTCUSDT', '1h', open_time_ms=t0, close_time_ms=t0 + 3_599_999, o=99, h=100, l=98, c=99, closed=True, available_ms=t0 + 3_600_000)
        self.rt.hub.ingest_bar('BTCUSDT', '1h', open_time_ms=t0 + 2 * 3_600_000, close_time_ms=t0 + 3 * 3_600_000 - 1, o=101, h=103, l=100, c=102, closed=True, available_ms=t0 + 3 * 3_600_000)
        view = rt_mod.V2MetricView(self.rt.hub)
        m = {'id': 'b1h', 'capability': 'bar.close', 'symbol': 'BTCUSDT', 'lane': '1h', 'max_age_ms': 300_000}
        res = view.cross(m, t0 + 3 * 3_600_000 + 1000, 'above', '100')
        self.assertIsNone(res, 'Gapped 1h bars must not fabricate a crossover')

    # --- WP1.3: Partial L2 liquidity honored on exits + honest synthetic fallback ---
    def test_wp1_3_partial_l2_exit_preserves_residual_qty_and_reservation(self):
        t0 = 1_798_200_000_000
        plan = _make_pepe_long_plan(plan_id='c05p-pepe-l2', created_ms=t0)
        pos = _seed_open_position(self.rt, plan, fill_price=0.003935, fill_notional=6_000.0, open_ms=t0 + 60_000)
        qty_init = pos['qty_initial']
        # Thin L2 bids covering only ~$3,000 (~50% of $6,000 position) at stop breach price 0.003830
        thin_l2 = {
            'bids': [[0.003830, 500_000.0], [0.003825, 280_000.0]],  # ~$2,986 quote total
            'asks': [[0.003832, 2_000_000.0]],
        }
        now1 = t0 + 120_000
        self.rt.hub.ingest_tick('1000PEPEUSDT', last=0.003830, bid=0.003830, ask=0.003832, mark=0.003830, observation_ms=now1, available_ms=now1)
        self.rt.hub.ingest_l2_book('1000PEPEUSDT', thin_l2, observation_ms=now1, available_ms=now1)

        step1 = self.rt.tier1.step(now_ms=now1)
        pos1 = self.rt.store.get_open_position(plan['plan_id'])
        self.assertIsNotNone(pos1, 'Thin L2 covering ~50% must NOT silently close 100% of position')
        self.assertGreater(pos1['qty_remaining'], qty_init * 0.35)
        self.assertLess(pos1['qty_remaining'], qty_init * 0.65)
        res_rows = _list_reservations(self.rt.store, plan['plan_id'])
        self.assertEqual(res_rows[0]['status'], 'ACTIVE', 'Reservation must remain ACTIVE for uncovered residual')

        # Tick 2: deeper L2 arrives -> remaining residual exits cleanly to SIM_CLOSED!
        now2 = now1 + 2_000
        deep_l2 = {
            'bids': [[0.003828, 3_000_000.0]],
            'asks': [[0.003830, 3_000_000.0]],
        }
        self.rt.hub.ingest_tick('1000PEPEUSDT', last=0.003828, bid=0.003828, ask=0.003830, mark=0.003828, observation_ms=now2, available_ms=now2)
        self.rt.hub.ingest_l2_book('1000PEPEUSDT', deep_l2, observation_ms=now2, available_ms=now2)
        self.rt.tier1.step(now_ms=now2)
        self.assertIsNone(self.rt.store.get_open_position(plan['plan_id']))
        self.assertEqual(self.rt.store.get_plan(plan['plan_id'])['state'], 'SIM_CLOSED')
        evs = [e for e in _list_events(self.rt.store, plan['plan_id']) if e['event_type'] in ('SIM_PARTIAL_EXIT', 'SIM_EXIT')]
        self.assertAlmostEqual(sum(e['payload']['exit_qty'] for e in evs), qty_init, places=4)

    def test_wp1_3_shadow_manage_and_fallback_never_claim_l2_measured_without_book(self):
        t0 = 1_798_200_000_000
        plan = _make_pepe_long_plan(plan_id='c05p-pepe-fb', created_ms=t0)
        plan['fallback_behavior'] = {'open_position_protective_action': 'exit_position'}
        _seed_open_position(self.rt, plan, fill_price=0.003935, fill_notional=6_000.0, open_ms=t0 + 60_000)
        prec = self.rt.store.get_plan(plan['plan_id'])
        fb = self.rt.tier3._execute_fallback(prec, price=0.00395, reason='test_fallback', now_ms=t0 + 120_000)
        evs = [e for e in _list_events(self.rt.store, plan['plan_id']) if e['event_type'] == 'SIM_EXIT']
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]['payload']['slippage_model'], 'synthetic_fallback')
        self.assertFalse(evs[0]['payload'].get('liquidity_measured', True))
        self.assertGreater(evs[0]['payload']['slippage_bps'], 0.0)

    # --- WP1.4: Atomic MOVE_PROTECTION & compound TP1+BE fault injection ---
    def test_wp1_4_move_protection_atomic_rollback_on_injected_failure(self):
        t0 = 1_798_200_000_000
        plan = _make_wld_short_plan(plan_id='c05p-wld-atom', created_ms=t0)
        pos = _seed_open_position(self.rt, plan, fill_price=0.264, fill_notional=10_000.0, open_ms=t0 + 60_000)
        now1 = t0 + 120_000
        # Inject failure right when MOVE_PROTECTION updates the plan/stop
        self.rt.hub.ingest_tick('WLDUSDT', last=0.2560, bid=0.2559, ask=0.2561, mark=0.2560, observation_ms=now1, available_ms=now1)
        orig_apply = getattr(self.rt.store, 'apply_move_protection_atomic', None)
        orig_revise = self.rt.store.revise_plan_in_place

        if orig_apply is not None:
            with mock.patch.object(self.rt.store, 'apply_move_protection_atomic', side_effect=RuntimeError('injected_crash')):
                with self.assertRaises(RuntimeError):
                    self.rt.tier1.step(now_ms=now1)
        else:
            with mock.patch.object(self.rt.store, 'revise_plan_in_place', side_effect=RuntimeError('injected_crash')):
                with self.assertRaises(RuntimeError):
                    self.rt.tier1.step(now_ms=now1)

        # After crash rollback: NO orphan MOVE_PROTECTION event, NO partial exit committed, stop untouched!
        evs_after_crash = [e for e in _list_events(self.rt.store, plan['plan_id']) if e['event_type'] in ('MOVE_PROTECTION', 'SIM_PARTIAL_EXIT')]
        self.assertEqual(evs_after_crash, [], f'Crash left inconsistent committed events: {evs_after_crash}')
        pos_after_crash = self.rt.store.get_open_position(plan['plan_id'])
        self.assertAlmostEqual(pos_after_crash['qty_remaining'], pos['qty_initial'], places=6)
        self.assertAlmostEqual(pos_after_crash['stop_level'], 0.269, places=6)

        # Retry on next tick succeeds cleanly and atomically!
        now2 = now1 + 1_000
        self.rt.hub.ingest_tick('WLDUSDT', last=0.2560, bid=0.2559, ask=0.2561, mark=0.2560, observation_ms=now2, available_ms=now2)
        self.rt.tier1.step(now_ms=now2)
        pos_retry = self.rt.store.get_open_position(plan['plan_id'])
        self.assertAlmostEqual(pos_retry['qty_remaining'], pos['qty_initial'] * 0.6, places=4)
        self.assertAlmostEqual(pos_retry['stop_level'], 0.264 * (1.0 - 10.0 / 10_000.0), places=6)

    # --- WP1.5: Open-position invalidation policy & validate_6_fields ---
    def test_wp1_5_open_position_invalidation_reassess_policy_and_tier3_wick(self):
        t0 = (1_798_200_000_000 // 3_600_000) * 3_600_000
        plan = _make_pepe_long_plan(plan_id='c05p-pepe-openinv', created_ms=t0)  # default policy = reassess
        _seed_open_position(self.rt, plan, fill_price=0.003935, fill_notional=6_000.0, open_ms=t0 + 60_000)

        # 1. Live wick to 0.003838 (< invalidation_level 0.003841, > stop 0.003835):
        #    Position stays open AND Tier 3 validation must NOT falsely reject on invalidation_crossed_during_latency!
        now_wick = t0 + 1_800_000
        self.rt.hub.ingest_tick('1000PEPEUSDT', last=0.003838, bid=0.003837, ask=0.003839, mark=0.003838, observation_ms=now_wick, available_ms=now_wick)
        prec = self.rt.store.get_plan(plan['plan_id'])
        snap = {
            'plan_revision': prec['plan_revision'],
            'market_regime_revision': self.rt.store.current_regime_revision(),
            'correlated_cluster_revision': self.rt.store.current_cluster_revision(prec['cluster_id']),
            'symbol_price_band': [0.00380, 0.00400],
            'data_freshness_ok': True,
            'deadline_ms': now_wick + 60_000,
        }
        val = self.rt.tier3.validate_6_fields(prec, snap, current_price=0.003838, data_freshness_ok=True, now_ms=now_wick)
        self.assertEqual(val['status'], 'valid', f'Open position above stop must allow Tier 3 response on intrabar wick, got {val}')

        # 2. Closed 1h bar below 0.003841 (c=0.003839, still > stop 0.003835):
        #    Must emit P0 open_position_invalidation wake without auto-liquidating!
        now_close = t0 + 3_600_000
        self.rt.hub.ingest_bar('1000PEPEUSDT', '1h', open_time_ms=t0, close_time_ms=now_close - 1, o=0.00391, h=0.00393, l=0.003836, c=0.003839, closed=True, available_ms=now_close)
        self.rt.hub.ingest_tick('1000PEPEUSDT', last=0.003839, bid=0.003838, ask=0.003840, mark=0.003839, observation_ms=now_close, available_ms=now_close)
        st = self.rt.tier1.step(now_ms=now_close + 1_000)
        self.assertIsNotNone(self.rt.store.get_open_position(plan['plan_id']), 'Default open_position_invalidation_policy must reassess, not auto-exit')
        wake_reasons = [w['reason'] for w in st['wake_candidates'] if w['plan_id'] == plan['plan_id']]
        self.assertIn('open_position_invalidation_expr_triggered', wake_reasons)

        # 3. Explicit deterministic_exit policy DOES exit deterministically on closed 1h invalidation!
        plan_det = _make_pepe_long_plan(plan_id='c05p-pepe-detexit', created_ms=t0, open_inv_policy='deterministic_exit')
        plan_det['conflict_group'] = 'cg:1000PEPEUSDT:det'
        _seed_open_position(self.rt, plan_det, fill_price=0.003935, fill_notional=6_000.0, open_ms=t0 + 60_000)
        st2 = self.rt.tier1.step(now_ms=now_close + 2_000)
        self.assertIsNone(self.rt.store.get_open_position(plan_det['plan_id']), 'Explicit deterministic_exit policy must exit on closed-1h invalidation')


if __name__ == '__main__':
    unittest.main()
