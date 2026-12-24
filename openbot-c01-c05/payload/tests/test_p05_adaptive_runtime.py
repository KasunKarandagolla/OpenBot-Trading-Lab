"""Comprehensive P05 Architecture D integration & compound-failure tests.

Covers: transactional handover & overlapping research, Tier 1 deterministic
execution & V4 Kleene metrics, flexible entries / missed-move / 3 independent
clocks, realistic shadow fills / partial exits / funding / involuntary risk
breach, Tier 2 selective sentinel & detection-time shock revisions, Tier 3
6-field staleness guard & budget P0 reserve & anti-thrashing, open-position
fork continuity & cumulative lineage risk, portfolio mutual exclusion,
and laptop-shutdown offline recovery with intrabar ambiguity dual bounds.
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c05_compiler as comp
import c05_runtime as rt
import c05_shadow as shadow_mod
import c05_state_store as st_mod


from decimal import Decimal


def _d(v):
    s = format(Decimal(str(v)).normalize(), 'f')
    return '0' if s in ('-0', '+0') else s


def _make_plan(bundle_id, oid, sym, dec, *, direction='long', style='breakout_acceptance',
               btc_sens='high_positive', eth_sens='moderate_positive',
               cluster_id='CL_MAJORS', conflict_group=None, priority_rank=None,
               order_type='market', region_low=100.0, region_high=101.0,
               inv_level=98.0, stop_level=98.0, target_level=108.0,
               max_chase=104.0, min_rem_r=None, entry_hours=4, horizon_hours=24,
               risk_usd=100.0, notional_usd=2500.0, fallback_open='hold_protective_stop',
               cooldown_ms=60_000, v4_metric=False, mgmt_when=None):
    metrics = [
        {'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True},
    ]
    if v4_metric:
        metrics.append({'id': 'v4df', 'capability': 'v4.flow_delta_fraction', 'symbol': sym, 'lane': 'flow', 'params': {}, 'max_age_ms': 600000, 'required': True})
        conf = {'kind': 'all', 'children': [
            {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': _d(region_low)},
            {'kind': 'cmp', 'metric': 'v4df', 'op': 'gt', 'value': '0.1'},
        ]}
    else:
        conf = {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': _d(region_low)}
    mgmt = [
        {'id': 'tp1', 'action': 'PARTIAL_EXIT', 'fraction': 0.5, 'trigger': f'price >= {target_level - 2}',
         'when': mgmt_when or {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': _d(target_level - 2)}},
        {'id': 'be', 'action': 'MOVE_PROTECTION', 'new_stop_level': region_low, 'trigger': f'price >= {target_level - 2}',
         'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': _d(target_level - 2)}},
    ]
    p = {
        'schema': comp.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': oid,
        'scenario_id': f'{oid}_s1',
        'symbol': sym,
        'direction': direction,
        'disposition': 'prepare',
        'cluster_id': cluster_id,
        'conflict_group': conflict_group,
        'priority_rank': priority_rank,
        'rationale': f'Individualized {style} plan for {sym}',
        'hypothesis': f'{sym} {direction} thesis',
        'clocks': {
            'entry_expiry_ts': dec + entry_hours * 3600_000,
            'reassessment_deadline_ts': dec + 6 * 3600_000,
            'position_management_horizon_ts': dec + horizon_hours * 3600_000,
        },
        'entry_policy': {
            'style': style,
            'region_low': region_low,
            'region_high': region_high,
            'elastic_tolerance': {'bps': 10.0, 'rationale': '15m spread tolerance'},
            'remaining_opportunity_eval': 'positive net R to destination',
            'missed_move_cancel': {
                **({'max_chase_level': max_chase} if max_chase is not None else {}),
                **({'min_remaining_r_ratio': min_rem_r} if min_rem_r is not None else {}),
            },
        },
        'stops_and_targets': {
            'invalidation_level': inv_level,
            'stop_level': stop_level,
            'target_levels': [target_level],
        },
        'sizing_and_costs': {
            'reference_notional_usd': notional_usd,
            'max_dollar_risk_usd': risk_usd,
            'order_type': order_type,
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
        },
        'market_dependency_profile': {
            'btc_sensitivity': btc_sens,
            'eth_sensitivity': eth_sens,
            'regime_assumptions': 'BTC above daily VAL',
            'shock_routing_hints': ['reassess_on_btc_breakdown'],
            'dependency_revision': 1,
        },
        'metrics': metrics,
        'confirmation_expr': conf,
        'invalidation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'lt' if direction == 'long' else 'gt', 'value': _d(inv_level)},
        'management_rules': mgmt,
        'worker_autonomy': {'authorized_actions': ['enter_in_region', 'partial_exit', 'move_stop']},
        'wake_triggers': {'conditions': ['btc_regime_shock'], 'adaptive_cooldown_ms': cooldown_ms, 'material_change_bps': 40.0},
        'fallback_behavior': {
            'open_position_protective_action': fallback_open,
            'reduce_fraction': 0.5,
            'pre_entry_action': 'hold_tier1_only',
            'pre_entry_rule': 'hold deterministic Tier 1 rules only',
        },
        'execution_authorized': False,
    }
    return p


def _handover(bundle_id, opps, dec):
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bundle_id,
        'c04_run_id': f'c04-{bundle_id}',
        'source_run_id': f'src-{bundle_id}',
        'state_revision': 1,
        'decision_ms': dec,
        'opportunities': opps,
        'execution_authorized': False,
    }


class P05AdaptiveRuntimeTests(unittest.TestCase):
    def test_transactional_intake_and_overlapping_research_preserves_open_positions(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            app = rt.C05Runtime(db)
            # WAL mode verified
            conn = sqlite3.connect(str(db))
            self.assertEqual(conn.execute('PRAGMA journal_mode;').fetchone()[0].lower(), 'wal')
            conn.close()

            ho1 = _handover('c04b-run1', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long', 'cluster_ids': ['CL_MAJORS']}], dec)
            # 1. Incomplete compilation MUST NOT mark bundle consumed!
            fail_res = app.ingest_handover(ho1, compiler_fn=lambda b: [], c05_decision_ms=dec + 5000)
            self.assertEqual(fail_res['status'], 'failed')
            self.assertEqual(fail_res['missing_dispositions'], ['o1'])
            # 2. Retry succeeds and persists plan atomically
            ok1 = app.ingest_handover(
                ho1,
                compiler_fn=lambda b: [_make_plan(b['bundle_id'], 'o1', 'BTCUSDT', b['shared_context']['c05_decision_ms'])],
                c05_decision_ms=dec + 5000,
                ts_ms=dec + 5000,
            )
            self.assertEqual(ok1['status'], 'consumed')
            pid1 = ok1['plan_ids'][0]
            # 3. Duplicate retry returns duplicate_ignored with zero duplicate plans
            dup = app.ingest_handover(
                ho1,
                compiler_fn=lambda b: [_make_plan(b['bundle_id'], 'o1', 'BTCUSDT', b['shared_context']['c05_decision_ms'])],
                c05_decision_ms=dec + 5000,
            )
            self.assertEqual(dup['status'], 'duplicate_ignored')
            self.assertEqual(len(app.store.list_plans()), 1)

            # Open simulated position on pid1 via Tier 1
            app.hub.ingest_tick('BTCUSDT', last=100.5, ts_ms=dec + 10_000)
            t1 = app.step_tick(now_ms=dec + 10_000)
            self.assertEqual(app.store.get_plan(pid1)['state'], 'SIM_POSITION_OPEN')
            self.assertIsNotNone(app.store.get_open_position(pid1))

            # 4. Overlapping NEW research session (bundle 2) MUST preserve pid1 & its open position!
            seen_surviving = []
            ho2 = _handover('c04b-run2', [{'opportunity_id': 'o2', 'symbol': 'ETHUSDT', 'direction': 'long', 'cluster_ids': ['CL_MAJORS']}], dec + 60_000)

            def comp2(b):
                seen_surviving.extend(b['shared_context']['surviving_plans_summary'])
                return [_make_plan(b['bundle_id'], 'o2', 'ETHUSDT', b['shared_context']['c05_decision_ms'])]

            ok2 = app.ingest_handover(ho2, compiler_fn=comp2, c05_decision_ms=dec + 65_000, ts_ms=dec + 65_000)
            self.assertEqual(ok2['status'], 'consumed')
            self.assertEqual(ok2['surviving_plans_preserved'], 1)
            self.assertEqual(seen_surviving[0]['plan_id'], pid1)
            self.assertEqual(app.store.get_plan(pid1)['state'], 'SIM_POSITION_OPEN')
            self.assertIsNotNone(app.store.get_open_position(pid1))

    def test_tier1_autonomy_clocks_missed_move_management_and_v4_outage(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            ho = _handover('c04b-t1', [
                {'opportunity_id': 'o_win', 'symbol': 'BTCUSDT', 'direction': 'long', 'cluster_ids': ['CL1']},
                {'opportunity_id': 'o_miss', 'symbol': 'ETHUSDT', 'direction': 'long', 'cluster_ids': ['CL1']},
                {'opportunity_id': 'o_v4', 'symbol': 'SOLUSDT', 'direction': 'long', 'cluster_ids': ['CL2']},
            ], dec)
            plans_by_oid = {
                'o_win': _make_plan('c04b-t1', 'o_win', 'BTCUSDT', dec, entry_hours=2, horizon_hours=24, target_level=108.0),
                'o_miss': _make_plan('c04b-t1', 'o_miss', 'ETHUSDT', dec, max_chase=102.0, min_rem_r=1.5, target_level=106.0),
                'o_v4': _make_plan('c04b-t1', 'o_v4', 'SOLUSDT', dec, v4_metric=True, entry_hours=1),
            }
            res = app.ingest_handover(
                ho,
                compiler_fn=lambda b: [plans_by_oid[o['opportunity_id']] for o in b['opportunities']],
                ts_ms=dec,
            )
            self.assertEqual(res['status'], 'consumed')
            by_oid = {p['plan']['opportunity_id']: p['plan_id'] for p in app.store.list_plans()}
            p_win, p_miss, p_v4 = by_oid['o_win'], by_oid['o_miss'], by_oid['o_v4']

            # V4 outage -> SOLUSDT V4 metric evaluates Unknown (None), MUST NOT enter or zero-fill!
            app.hub.set_v4_outage(True)
            app.hub.ingest_tick('BTCUSDT', last=100.5, ts_ms=dec + 1000)
            app.hub.ingest_tick('ETHUSDT', last=103.0, ts_ms=dec + 1000)  # above max_chase=102!
            app.hub.ingest_tick('SOLUSDT', last=100.5, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(p_win)['state'], 'SIM_POSITION_OPEN')
            self.assertEqual(app.store.get_plan(p_miss)['state'], 'CANCELLED')  # missed_move_cancel!
            self.assertEqual(app.store.get_plan(p_v4)['state'], 'ARMED')  # stayed armed safely during outage

            # Pass entry_expiry_ts (3h later): SOLUSDT expires, while OPEN winner BTCUSDT MUST NOT close!
            app.hub.ingest_tick('BTCUSDT', last=106.5, ts_ms=dec + 3 * 3600_000)  # hits TP1 partial exit + BE move!
            app.hub.ingest_tick('SOLUSDT', last=100.5, ts_ms=dec + 3 * 3600_000)
            app.step_tick(now_ms=dec + 3 * 3600_000)
            self.assertEqual(app.store.get_plan(p_v4)['state'], 'EXPIRED_ENTRY')
            # BTCUSDT executed PARTIAL_EXIT (50%) + MOVE_PROTECTION to entry (100.0) with ZERO LLM calls!
            self.assertEqual(app.store.get_plan(p_win)['state'], 'SIM_PARTIAL_EXIT')
            pos = app.store.get_open_position(p_win)
            self.assertIsNotNone(pos)
            self.assertAlmostEqual(pos['stop_level'], 100.0)
            self.assertAlmostEqual(pos['qty_remaining'], pos['qty_initial'] * 0.5, places=6)

    def test_shadow_limit_realism_l2_slippage_funding_and_involuntary_breach(self):
        dec = 1_800_000_000_000
        # Passive limit touch-only vs trade-through
        touch = shadow_mod.evaluate_passive_limit_fill(direction='long', limit_price=100.0, bar={'h': 102.0, 'l': 100.0, 'v': 5.0})
        self.assertFalse(touch['filled'])
        self.assertEqual(touch['fill_status'], 'touched_unfilled')
        self.assertFalse(touch['queue_position_certainty'])
        thru = shadow_mod.evaluate_passive_limit_fill(direction='long', limit_price=100.0, bar={'h': 102.0, 'l': 99.5, 'v': 5.0})
        self.assertTrue(thru['filled'])
        self.assertFalse(thru['queue_position_certainty'])

        # Market fill with L2 VWAP vs synthetic fallback
        book = {'bids': [['100.0', '100'], ['99.9', '100']], 'asks': [['100.1', '100'], ['100.2', '100']]}
        f_l2 = shadow_mod.compute_market_fill_price(direction='long', is_entry=True, reference_price=100.05, notional_usd=5000.0, l2_book=book, symbol='BTCUSDT')
        self.assertEqual(f_l2['slippage_model'], 'l2_depth_vwap')
        f_fb = shadow_mod.compute_market_fill_price(direction='long', is_entry=True, reference_price=100.05, notional_usd=5000.0, l2_book=None, symbol='BTCUSDT')
        self.assertEqual(f_fb['slippage_model'], 'synthetic_fallback')

        # Funding accrual idempotency + adverse unclipped exit recording involuntary risk breach
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            ho = _handover('c04b-sh', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [_make_plan(b['bundle_id'], 'o1', 'BTCUSDT', dec, risk_usd=50.0, notional_usd=1500.0)], ts_ms=dec)['plan_ids'][0]
            filled = app.shadow.open_or_fill_position(plan_id=pid, event_id='fill1', fill_price=100.0, fill_notional_usd=5000.0, target_notional_usd=5000.0, stop_level=99.0, is_maker=False, ts_ms=dec + 1000)
            pos_id = filled['position']['position_id']
            # Idempotent funding accrual
            f1 = app.shadow.accrue_funding(position_id=pos_id, settlement_ts_ms=dec + 4 * 3600_000, rate_pct=0.02, mark_price=100.0, cadence_hours=4)
            f2 = app.shadow.accrue_funding(position_id=pos_id, settlement_ts_ms=dec + 4 * 3600_000, rate_pct=0.02, mark_price=100.0, cadence_hours=4)
            self.assertEqual(f1['status'], 'accrued')
            self.assertEqual(f2['status'], 'duplicate_ignored')
            # Severe gap-down exit at 95.0 -> -$250 loss (> $50 authorized risk) recorded UNCLIPPED & allowed!
            ex = app.shadow.exit_position(position_id=pos_id, event_id='gap_exit', exit_price=95.0, fraction=1.0, reason='protective_gap_exit', ts_ms=dec + 5 * 3600_000)
            self.assertEqual(ex['status'], 'closed')
            self.assertTrue(ex['involuntary_risk_breach'])
            self.assertLess(ex['net_pnl_usd'], -240.0)  # unclipped actual loss

    def test_tier2_selective_sentinel_and_tier3_6field_staleness_during_shock(self):
        dec = 1_800_000_000_000
        t2_calls = []
        t3_calls = []

        def shared_llm(pkt):
            t2_calls.append(pkt['regime_revision'])
            return {
                'what_changed': 'BTC broke daily VAL -3.2%',
                'why_it_matters': 'High-beta longs invalidated or weakened',
                'affected_dependencies': ['high_positive'],
                'per_plan_routing': {p['plan_id']: 'trigger_tier3_reassessment' for p in pkt['active_plans']},
            }

        def t3_llm(pkt):
            t3_calls.append(pkt['plan_id'])
            return {'action': 'continue', 'actual_tokens': 500, 'actual_usd': 0.005}

        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', shared_llm_fn=shared_llm, tier3_llm_fn=t3_llm)
            ho = _handover('c04b-t2', [
                {'opportunity_id': 'o_beta', 'symbol': 'SOLUSDT', 'direction': 'long', 'cluster_ids': ['CL_BETA']},
                {'opportunity_id': 'o_idio', 'symbol': 'ZECUSDT', 'direction': 'long', 'cluster_ids': ['CL_IDIO']},
            ], dec)
            t2_plans = {
                'o_beta': _make_plan('c04b-t2', 'o_beta', 'SOLUSDT', dec, btc_sens='high_positive', eth_sens='high_positive', cluster_id='CL_BETA'),
                'o_idio': _make_plan('c04b-t2', 'o_idio', 'ZECUSDT', dec, btc_sens='low_idiosyncratic', eth_sens='low_idiosyncratic', cluster_id='CL_IDIO'),
            }
            res_t2 = app.ingest_handover(
                ho,
                compiler_fn=lambda b: [t2_plans[o['opportunity_id']] for o in b['opportunities']],
                ts_ms=dec,
            )
            self.assertEqual(res_t2['status'], 'consumed')
            t2_by_oid = {p['plan']['opportunity_id']: p['plan_id'] for p in app.store.list_plans()}
            p_beta, p_idio = t2_by_oid['o_beta'], t2_by_oid['o_idio']
            app.hub.ingest_tick('SOLUSDT', last=100.5, ts_ms=dec + 1000)
            app.hub.ingest_tick('ZECUSDT', last=100.5, ts_ms=dec + 1000)

            # 1. Shock handled by deterministic rules -> ZERO Tier 2 LLM calls!
            s_det = app.handle_market_shock(shock_summary='minor dip', btc_move_bps=-80.0, deterministic_rules_suffice=True, now_ms=dec + 2000)
            self.assertFalse(s_det['tier2']['llm_invoked'])
            self.assertEqual(len(t2_calls), 0)

            # 2. Compound failure: snapshot Tier 3 BEFORE shock, register shock at detection time (before LLM finishes),
            #    then try applying delayed response -> high_positive rejects for re-evaluation, low_idiosyncratic applies!
            snap_beta = app.tier3.snapshot_6_fields(app.store.get_plan(p_beta), price=100.5, now_ms=dec + 3000)
            snap_idio = app.tier3.snapshot_6_fields(app.store.get_plan(p_idio), price=100.5, now_ms=dec + 3000)
            app.store.register_market_shock('BTC flash drop detected', detected_ms=dec + 3500)
            r_beta = app.tier3.apply_response(p_beta, snapshot=snap_beta, response={'action': 'continue'}, current_price=100.5, now_ms=dec + 4000)
            r_idio = app.tier3.apply_response(p_idio, snapshot=snap_idio, response={'action': 'continue'}, current_price=100.5, now_ms=dec + 4000)
            self.assertFalse(r_beta['applied'])
            self.assertEqual(r_beta['validation']['status'], 'relevance_reevaluate')
            self.assertTrue(r_idio['applied'])

            # 3. Value-adding Tier 2 shock routes ONLY to high_positive (SOLUSDT), NOT low_idiosyncratic (ZECUSDT)!
            s_val = app.handle_market_shock(shock_summary='BTC structural breakdown', btc_move_bps=-320.0, deterministic_rules_suffice=False, now_ms=dec + 5000)
            self.assertTrue(s_val['tier2']['llm_invoked'])
            self.assertEqual(s_val['tier2']['routed_tier3_plan_ids'], [p_beta])
            self.assertEqual(t3_calls, [p_beta])

    def test_open_position_fork_continuity_risk_invariants_and_terminal_non_resurrection(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            ho = _handover('c04b-fk', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(ho, compiler_fn=lambda b: [_make_plan(b['bundle_id'], 'o1', 'BTCUSDT', dec, risk_usd=150.0)], ts_ms=dec)['plan_ids'][0]
            app.hub.ingest_tick('BTCUSDT', last=100.5, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            pos = app.store.get_open_position(pid)
            self.assertIsNotNone(pos)

            # Cannot cancel/supersede plan directly while position is OPEN!
            with self.assertRaises(st_mod.C05StateError):
                app.store.transition_plan(pid, 'SUPERSEDED', reason='illegal_orphan')
            # Cannot inflate risk on fork!
            child_bad = _make_plan('c04b-fk', 'o1_v2', 'BTCUSDT', dec + 2000, risk_usd=250.0)
            with self.assertRaises(st_mod.RiskInvariantError):
                app.store.fork_plan_with_position_continuity(pid, expected_revision=app.store.get_plan(pid)['plan_revision'], new_plan=child_bad, thesis_change_reason='pivot')
            # Valid fork transfers OPEN position atomically & marks parent SUPERSEDED (immutable!)
            child_ok = _make_plan('c04b-fk', 'o1_v2', 'BTCUSDT', dec + 2000, risk_usd=150.0)
            forked = app.store.fork_plan_with_position_continuity(pid, expected_revision=app.store.get_plan(pid)['plan_revision'], new_plan=child_ok, thesis_change_reason='higher_tf_structure_shift', ts_ms=dec + 2000)
            self.assertEqual(forked['transferred_position_id'], pos['position_id'])
            self.assertEqual(app.store.get_plan(pid)['state'], 'SUPERSEDED')
            self.assertIsNotNone(app.store.get_open_position(forked['child_plan_id']))
            # Non-resurrection: SUPERSEDED parent cannot transition again!
            with self.assertRaises(st_mod.TerminalStateError):
                app.store.transition_plan(pid, 'ARMED', reason='resurrect_attempt')

    def test_budget_p0_reserve_anti_thrashing_exhaustion_and_portfolio_conflict(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            # Small budget: 1000 tokens total, 20% P0 reserve -> P1/P2 capped at 800, P0 gets full 1000!
            app = rt.C05Runtime(
                Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=150.0, max_cluster_risk_usd=150.0,
                max_tokens_24h=1000, max_usd_24h=1.0, p0_reserve_fraction=0.20,
                tier3_llm_fn=lambda pkt: {'action': 'continue', 'actual_tokens': 800, 'actual_usd': 0.1},
            )
            ho = _handover('c04b-bg', [
                {'opportunity_id': 'o_open', 'symbol': 'BTCUSDT', 'direction': 'long'},
                {'opportunity_id': 'o_pre', 'symbol': 'ETHUSDT', 'direction': 'long'},
                {'opportunity_id': 'o_rival', 'symbol': 'ETHUSDT', 'direction': 'short'},
            ], dec)
            p_open, p_pre, p_rival = app.ingest_handover(ho, compiler_fn=lambda b: [
                _make_plan(b['bundle_id'], 'o_open', 'BTCUSDT', dec, risk_usd=100.0, fallback_open='tighten_to_breakeven', priority_rank=1),
                _make_plan(b['bundle_id'], 'o_pre', 'ETHUSDT', dec, risk_usd=100.0, conflict_group='eth_2sided', priority_rank=2),
                _make_plan(b['bundle_id'], 'o_rival', 'ETHUSDT', dec, direction='short', inv_level=103.0, stop_level=103.0, target_level=90.0, max_chase=96.0, risk_usd=100.0, conflict_group='eth_2sided', priority_rank=3),
            ], ts_ms=dec)['plan_ids']
            app.hub.ingest_tick('BTCUSDT', last=100.5, ts_ms=dec + 1000)
            app.hub.ingest_tick('ETHUSDT', last=100.5, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)  # BTCUSDT opens (uses $100 of $150 portfolio cap -> ETHUSDT blocked!)
            self.assertEqual(app.store.get_plan(p_open)['state'], 'SIM_POSITION_OPEN')
            self.assertEqual(app.store.get_plan(p_pre)['state'], 'ENTRY_ELIGIBLE')  # capacity blocked, NOT filled!

            # 1. Pre-entry consumes 800 tokens (hits 80% non-reserve ceiling)
            c1 = app.tier3.consult(p_pre, reason='imminent_entry', episode_key='ep1', est_tokens=800, est_usd=0.1, now_ms=dec + 2000)
            self.assertEqual(c1['status'], 'completed')
            # 2. Immediate repeat pre-entry wake throttled by anti-thrashing (plan stays alive!)
            c_thr = app.tier3.consult(p_pre, reason='imminent_entry', episode_key='ep1', est_tokens=100, est_usd=0.01, now_ms=dec + 5000)
            self.assertEqual(c_thr['status'], 'throttled')
            self.assertNotIn(app.store.get_plan(p_pre)['state'], st_mod.TERMINAL_STATES)
            # 3. After cooldown, pre-entry hits non-reserve exhaustion -> fallback (hold_tier1_only)
            c_fb = app.tier3.consult(p_pre, reason='imminent_entry', episode_key='ep2', est_tokens=100, est_usd=0.01, now_ms=dec + 120_000)
            self.assertEqual(c_fb['status'], 'budget_fallback')
            # 4. P0 open position STILL succeeds from the 20% P0 reserve!
            app.tier3.tier3_llm_fn = lambda pkt: {'action': 'continue', 'actual_tokens': 200, 'actual_usd': 0.05}
            c_p0 = app.tier3.consult(p_open, reason='open_safety', episode_key='p0_ep1', est_tokens=200, est_usd=0.05, now_ms=dec + 125_000)
            self.assertEqual(c_p0['status'], 'completed')
            self.assertEqual(c_p0['priority'], 'P0')
            # 5. Total budget now 1000/1000 exhausted -> P0 executes deterministic fallback (`tighten_to_breakeven`)!
            c_exh = app.tier3.consult(p_open, reason='open_safety', episode_key='p0_ep2', est_tokens=100, est_usd=0.05, now_ms=dec + 130_000)
            self.assertEqual(c_exh['status'], 'budget_fallback')
            self.assertEqual(c_exh['fallback']['action'], 'tighten_to_breakeven')

    def test_laptop_shutdown_offline_recovery_and_intrabar_ambiguity(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            ho = _handover('c04b-off', [
                {'opportunity_id': 'o_open', 'symbol': 'BTCUSDT', 'direction': 'long'},
                {'opportunity_id': 'o_inv', 'symbol': 'ETHUSDT', 'direction': 'long'},
                {'opportunity_id': 'o_exp', 'symbol': 'SOLUSDT', 'direction': 'long'},
            ], dec)
            p_open, p_inv, p_exp = app.ingest_handover(ho, compiler_fn=lambda b: [
                _make_plan(b['bundle_id'], 'o_open', 'BTCUSDT', dec, stop_level=98.0, target_level=108.0),
                _make_plan(b['bundle_id'], 'o_inv', 'ETHUSDT', dec, inv_level=95.0, entry_hours=10),
                _make_plan(b['bundle_id'], 'o_exp', 'SOLUSDT', dec, inv_level=80.0, entry_hours=2),
            ], ts_ms=dec)['plan_ids']
            app.hub.ingest_tick('BTCUSDT', last=100.5, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)  # opens BTCUSDT; sets last_seen_ms = dec + 1000

            # Laptop offline for 5 hours!
            resume_ms = dec + 5 * 3600_000
            rec = app.recover_from_offline(
                now_ms=resume_ms,
                bars_by_symbol={
                    # Coarse bar touches BOTH stop (98) and target (108) -> ambiguous_intrabar!
                    'BTCUSDT': [{'t': dec + 3600_000, 'ct': dec + 2 * 3600_000, 'h': 110.0, 'l': 97.0, 'c': 105.0}],
                    # ETHUSDT invalidation (95) breached offline -> non-resurrectable INVALIDATED!
                    'ETHUSDT': [{'t': dec + 3600_000, 'ct': dec + 2 * 3600_000, 'h': 101.0, 'l': 94.0, 'c': 102.0}],
                    # SOLUSDT stayed above invalidation but entry_expiry (2h) passed -> EXPIRED_ENTRY!
                    'SOLUSDT': [{'t': dec + 3600_000, 'ct': dec + 2 * 3600_000, 'h': 102.0, 'l': 99.0, 'c': 101.0}],
                },
                btc_eth_move_bps=-260.0,
                has_1m_disambiguation=False,
            )
            self.assertEqual(rec['epistemic_class'], 'retrospective_offline_reconstruction')
            self.assertTrue(rec['tier2_sentinel_check_recommended'])
            self.assertEqual(app.store.get_plan(p_open)['state'], 'SIM_CLOSED')
            self.assertEqual(app.store.get_plan(p_inv)['state'], 'INVALIDATED')
            self.assertEqual(app.store.get_plan(p_exp)['state'], 'EXPIRED_ENTRY')
            btc_out = next(o for o in rec['outcomes'] if o['plan_id'] == p_open)
            self.assertEqual(btc_out['sequencing_status'], 'ambiguous_intrabar')
            self.assertLess(btc_out['dual_bounds']['conservative_pnl_usd'], 0)
            self.assertGreater(btc_out['dual_bounds']['optimistic_pnl_usd'], 0)


if __name__ == '__main__':
    unittest.main()
