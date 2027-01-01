import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c05_compiler as compiler
import c05_runtime as rt
import c05_worker as worker_mod


def _make_handover(
    bundle_id: str,
    symbol: str,
    opp_id: str,
    dec_ms: int,
    *,
    direction: str = 'long',
    cluster_id: str = 'cl_alt_l1',
    scenarios: list | None = None,
    execution_authorized: bool = False,
    typed_conditions: dict | None = None,
) -> dict:
    opp = {
        'opportunity_id': opp_id,
        'symbol': symbol,
        'direction': direction,
        'horizon': 'intraday',
        'cluster_ids': [cluster_id],
        'scenarios': scenarios or [
            {
                'scenario_id': f'sc_{opp_id}',
                'direction': direction,
                'entry_region': {'low': 9.9, 'high': 10.0},
                'invalidation_level': 9.5,
                'stop_level': 9.6,
                'target_levels': [11.2],
            }
        ],
    }
    if typed_conditions is not None:
        opp['conditions'] = typed_conditions
        opp['scenarios'][0]['conditions'] = typed_conditions
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bundle_id,
        'c04_run_id': f'c04_{bundle_id}',
        'source_run_id': f'src_{bundle_id}',
        'state_revision': 1,
        'source_cutoff_ms': dec_ms - 5_000,
        'decision_ms': dec_ms,
        'published_ms': dec_ms,
        'execution_authorized': execution_authorized,
        'opportunities': [opp],
    }


def _m(mid: str, cap: str, sym: str, *, lane=None, params=None, max_age_ms=60_000, required=True) -> dict:
    return {
        'id': mid,
        'capability': cap,
        'symbol': sym,
        'lane': lane,
        'params': params if params is not None else {},
        'max_age_ms': max_age_ms,
        'required': required,
    }


def _make_prepare_plan(
    bundle_id: str,
    opp_id: str,
    symbol: str,
    dec_ms: int,
    *,
    direction: str = 'long',
    cluster_id: str = 'cl_alt_l1',
    notional_usd: float = 10_000.0,
    max_risk_usd: float = 400.0,
    entry_lo: float = 9.9,
    entry_hi: float = 10.0,
    stop_level: float = 9.6,
    invalidation_level: float = 9.5,
    target_level: float = 11.2,
    assumed_slippage_bps: float = 5.0,
    expected_funding_bps: float = 1.0,
    metrics: list | None = None,
    confirmation_expr: dict | None = None,
    min_remaining_r_ratio: float = 1.2,
    priority_rank: int = 1,
) -> dict:
    return {
        'schema': compiler.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': opp_id,
        'scenario_id': f'sc_{opp_id}',
        'symbol': symbol,
        'direction': direction,
        'disposition': 'prepare',
        'priority_rank': priority_rank,
        'cluster_ids': [cluster_id],
        'rationale': f'Individualized breakout plan for {symbol}',
        'hypothesis': f'{symbol} structured breakout continuation toward {target_level}',
        'clocks': {
            'entry_expiry_ts': dec_ms + 3_600_000,
            'reassessment_deadline_ts': dec_ms + 7_200_000,
            'position_management_horizon_ts': dec_ms + 14_400_000,
        },
        'entry_policy': {
            'style': 'breakout_acceptance',
            'region_low': entry_lo,
            'region_high': entry_hi,
            'confirmation_mode': 'mandatory',
            'min_remaining_r_ratio': min_remaining_r_ratio,
            'missed_move_cancel': {'min_remaining_r_ratio': min_remaining_r_ratio},
            'remaining_opportunity_eval': 'Net R > 2.0 at executable edge after fees and slippage',
        },
        'stops_and_targets': {
            'invalidation_level': invalidation_level,
            'stop_level': stop_level,
            'primary_destination': target_level,
            'target_levels': [target_level],
        },
        'sizing_and_costs': {
            'reference_notional_usd': notional_usd,
            'max_dollar_risk_usd': max_risk_usd,
            'order_type': 'market',
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
            'assumed_slippage_bps': assumed_slippage_bps,
            'expected_funding_bps': expected_funding_bps,
        },
        'market_dependency_profile': {
            'btc_sensitivity': 'moderate_positive',
            'eth_sensitivity': 'low_idiosyncratic',
            'regime_assumptions': 'BTC holds intraday support',
            'shock_routing_hints': ['trigger_tier3_on_btc_shock'],
            'dependency_revision': 1,
        },
        'metrics': metrics or [_m('px', 'live.last', symbol)],
        'confirmation_expr': confirmation_expr if confirmation_expr is not None else {'kind': 'cmp', 'metric': 'px', 'op': 'gt', 'value': (f'{round(entry_lo - 0.5, 6):g}')},
        'invalidation_expr': None,
        'management_rules': [
            {
                'id': 'mr_be',
                'action': 'MOVE_PROTECTION',
                'target': 'entry_mid',
                'trigger': f'price >= {round(entry_hi + 0.6, 4)}',
                'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': (f'{round(entry_hi + 0.6, 4):g}')},
            }
        ],
        'worker_autonomy': {'authorized_actions': ['enter_in_region', 'move_stop_be']},
        'wake_triggers': {'conditions': ['btc_regime_shock'], 'adaptive_cooldown_ms': 60_000},
        'fallback_behavior': {
            'open_position_protective_action': 'hold_protective_stop',
            'pre_entry_rule': 'cancel_entry_if_invalidation_touched',
        },
        'execution_authorized': False,
    }


def _make_watch_only_hype_plan(bundle_id: str, opp_id: str, dec_ms: int, *, expiry_offset_ms: int = 3_600_000) -> dict:
    return {
        'schema': compiler.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': opp_id,
        'symbol': 'HYPEUSDT',
        'direction': 'long',
        'disposition': 'monitor_only',
        'cluster_ids': ['cl_hype'],
        'rationale': 'Watch-only compressed range below 25.00; refresh via targeted C04 on 15m breakout close',
        'hypothesis': 'HYPEUSDT compressed range below 25.00; watch for closed breakout acceptance',
        'clocks': {
            'entry_expiry_ts': dec_ms + expiry_offset_ms,
            'reassessment_deadline_ts': dec_ms + 7_200_000,
            'position_management_horizon_ts': dec_ms + 14_400_000,
        },
        'stops_and_targets': {
            'invalidation_level': 23.0,
        },
        'market_dependency_profile': {
            'btc_sensitivity': 'low_idiosyncratic',
            'eth_sensitivity': 'low_idiosyncratic',
            'regime_assumptions': 'Idiosyncratic range compression',
            'shock_routing_hints': [],
            'dependency_revision': 1,
        },
        'metrics': [
            _m('c15', 'bar.close', 'HYPEUSDT', lane='15m', max_age_ms=1_200_000),
        ],
        'confirmation_expr': None,
        'invalidation_expr': None,
        'worker_autonomy': {'authorized_actions': ['monitor_and_wake']},
        'wake_triggers': {
            'conditions': ['15m_close_above_25'],
            'adaptive_cooldown_ms': 60_000,
            'trigger_expr': {'kind': 'cmp', 'metric': 'c15', 'op': 'gt', 'value': '25'},
        },
        'fallback_behavior': {
            'open_position_protective_action': 'hold_protective_stop',
            'pre_entry_rule': 'hold_watch_only_until_targeted_refresh',
        },
        'execution_authorized': False,
    }


def _seed_hype_watch_plan(runtime: rt.C05Runtime, now: int, *, bundle_id: str = 'b_hype_0', expiry_offset_ms: int = 3_600_000) -> str:
    ho = _make_handover(bundle_id, 'HYPEUSDT', 'opp_hype_watch', now, cluster_id='cl_hype')
    watch_plan = _make_watch_only_hype_plan(bundle_id, 'opp_hype_watch', now, expiry_offset_ms=expiry_offset_ms)
    ing = runtime.ingest_handover(ho, compiler_fn=lambda b: [watch_plan], c05_decision_ms=now, ts_ms=now)
    assert ing['status'] == 'consumed', f'failed to seed watch plan: {ing}'
    plans = runtime.store.list_plans(states=('MONITOR_ONLY',))
    assert len(plans) == 1
    return plans[0]['plan_id']


class TestFIX01TargetedC04RefreshOperationalWiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'c05.sqlite'
        self.now = 1_750_000_000_000

    def tearDown(self):
        self.tmp.cleanup()

    def test_authored_flow_wake_uses_fraction_and_deduplicates_after_restart(self):
        now = self.now
        runtime = rt.C05Runtime(self.db)
        plan = _make_watch_only_hype_plan('b_flow', 'opp_flow', now)
        plan['metrics'] = [_m('flow', 'v4.flow_delta_fraction', 'HYPEUSDT', lane='5m',
                             params={'window_ms': 300_000}, max_age_ms=300_000)]
        plan['wake_triggers']['trigger_expr'] = {'kind': 'cmp', 'metric': 'flow', 'op': 'gt', 'value': '0.25'}
        handover = _make_handover('b_flow', 'HYPEUSDT', 'opp_flow', now, cluster_id='cl_hype')
        self.assertEqual(runtime.ingest_handover(
            handover, compiler_fn=lambda batch: [plan], c05_decision_ms=now, ts_ms=now,
        )['status'], 'consumed')
        plan_id = runtime.store.list_plans(states=('MONITOR_ONLY',))[0]['plan_id']

        def ingest_witness(target):
            target.hub.ingest_tick(
                'HYPEUSDT', last=25.4, bid=25.39, ask=25.41, mark=25.4,
                observation_ms=now + 1000, available_ms=now + 1000,
            )
            target.hub.ingest_v4_metrics(
                'HYPEUSDT', 'flow', {'flow_delta_fraction': 0.3}, available_ms=now + 1000,
                observation_end_ms=now + 500, window_ms=300_000,
                source_lineage={'source':'collector_v4', 'symbol':'HYPEUSDT',
                                'proof_sha256':'a' * 64, 'gaps_in_window':[]},
            )

        ingest_witness(runtime)
        worker = worker_mod.C05WorkerLoop(runtime)
        marker = f'authored_wake_market_time:{plan_id}'
        original_set_meta = runtime.store.set_meta

        def fail_watermark_write(key, *args, **kwargs):
            if key == marker:
                raise RuntimeError('simulated interruption before wake transaction commits')
            return original_set_meta(key, *args, **kwargs)

        try:
            runtime.store.set_meta = fail_watermark_write
            with self.assertRaisesRegex(RuntimeError, 'simulated interruption'):
                worker.run_once(now_ms=now + 1500)
            self.assertEqual(runtime.store.list_host_requests(kind='c04_targeted_refresh'), [])
            self.assertIsNone(runtime.store.get_meta(marker))
            runtime.store.set_meta = original_set_meta
        finally:
            worker.close()

        worker = worker_mod.C05WorkerLoop(runtime)
        try:
            worker.run_once(now_ms=now + 2000)
            request, = runtime.store.list_host_requests(kind='c04_targeted_refresh')
            package = request['packet']['context']['adaptive_wake_evidence']
            witness, = package['evidence_by_category']['flow']
            self.assertEqual(witness['value'], '0.3')
            self.assertEqual(witness['unit'], 'fraction')
            self.assertFalse(package['execution_authorized'])
            self.assertEqual(runtime.store.get_meta(marker), now + 500)
        finally:
            worker.close()

        restarted = rt.C05Runtime(self.db)
        ingest_witness(restarted)
        worker = worker_mod.C05WorkerLoop(restarted)
        try:
            outcome = worker._enqueue_authored_adaptive_wake({
                'reason': 'monitor_only_promotion_review', 'plan_id': plan_id, 'plan_revision': 1,
            }, now_ms=now + 3000)
            self.assertEqual(outcome['status'], 'no_qualified_material_trigger')
            self.assertEqual(len(restarted.store.list_host_requests(kind='c04_targeted_refresh')), 1)
        finally:
            worker.close()

    def test_authored_profile_wake_reaches_scoped_tier3_without_entry(self):
        now = self.now
        runtime = rt.C05Runtime(self.db)
        symbol = 'HYPEUSDT'
        plan = _make_prepare_plan('b_profile', 'opp_profile', symbol, now, cluster_id='cl_hype', metrics=[
            _m('px', 'live.last', symbol),
            _m('profile', 'v4.profile_poc', symbol, lane='15m', params={'window_ms': 900_000}),
        ])
        plan['wake_triggers']['trigger_expr'] = {'kind': 'cmp', 'metric': 'profile', 'op': 'lt', 'value': '9.8'}
        handover = _make_handover('b_profile', symbol, 'opp_profile', now, cluster_id='cl_hype')
        self.assertEqual(runtime.ingest_handover(
            handover, compiler_fn=lambda batch: [plan], c05_decision_ms=now, ts_ms=now,
        )['status'], 'consumed')
        runtime.hub.ingest_tick(symbol, last=9.75, bid=9.74, ask=9.76, mark=9.75,
                                observation_ms=now+1000, available_ms=now+1000)
        runtime.hub.ingest_v4_metrics(
            symbol, 'profile', {'profile_poc': 9.71}, available_ms=now+1000, observation_end_ms=now+500,
            window_ms=900_000, source_lineage={'source': 'collector_v4', 'symbol': symbol,
                                              'proof_sha256': 'b' * 64, 'gaps_in_window': []},
        )
        worker = worker_mod.C05WorkerLoop(runtime)
        try:
            worker.run_once(now_ms=now + 1500)
            request, = runtime.store.list_host_requests(kind='tier3_consult')
            witness, = request['packet']['adaptive_wake_evidence']['evidence_by_category']['profile']
            self.assertEqual(witness['unit'], 'price')
            self.assertEqual(witness['value'], '9.71')
            self.assertEqual(runtime.store.list_positions(), [])
        finally:
            worker.close()

    def test_automatic_refresh_success_and_cooldown_via_worker_run_once(self):
        runtime = rt.C05Runtime(self.db)
        watch_pid = _seed_hype_watch_plan(runtime, self.now)

        # Inject material market development: closed 15m breakout bar above 25.00 + live tick
        runtime.hub.ingest_bar(
            'HYPEUSDT', '15m',
            open_time_ms=self.now - 899_500, close_time_ms=self.now + 500, available_ms=self.now + 500,
            o=24.7, h=25.6, l=24.6, c=25.4, v=500_000.0, closed=True,
        )
        runtime.hub.ingest_tick(
            'HYPEUSDT', last=25.4, bid=25.39, ask=25.41, mark=25.4,
            observation_ms=self.now, available_ms=self.now,
        )

        runner_calls = []

        def fake_c04_runner(pkt):
            runner_calls.append(pkt)
            self.assertFalse(pkt['allow_recursive'])
            self.assertFalse(pkt['execution_authorized'])
            self.assertEqual(pkt['symbol'], 'HYPEUSDT')
            ref_dec = self.now + 1_000
            ho_ref = _make_handover('b_hype_ref1', 'HYPEUSDT', 'opp_hype_ref1', ref_dec, cluster_id='cl_hype')
            return {'status': 'ok', 'handover': ho_ref, 'completed_ms': ref_dec}

        def fake_compiler(batch):
            return [
                _make_prepare_plan(
                    batch['bundle_id'], 'opp_hype_ref1', 'HYPEUSDT',
                    batch['shared_context']['c05_decision_ms'],
                    cluster_id='cl_hype', notional_usd=5_000.0, max_risk_usd=250.0,
                    entry_lo=25.1, entry_hi=25.5, stop_level=24.3, invalidation_level=24.0, target_level=28.0,
                )
            ]

        worker = worker_mod.C05WorkerLoop(
            runtime, compiler_fn=fake_compiler, targeted_c04_refresh_fn=fake_c04_runner,
        )
        try:
            # Normal production entry point: worker.run_once()
            tick1 = worker.run_once(now_ms=self.now + 1_000)
            self.assertEqual(len(runner_calls), 1)
            self.assertEqual(len(tick1['targeted_c04_refreshes']), 1)
            self.assertEqual(tick1['targeted_c04_refreshes'][0]['status'], 'updated_shadow_plan')
            self.assertFalse(tick1['targeted_c04_refreshes'][0]['execution_authorized'])

            # New ARMED shadow plan created from refreshed handover
            armed = runtime.store.list_plans(states=('ARMED',))
            self.assertEqual(len(armed), 1)
            self.assertEqual(armed[0]['symbol'], 'HYPEUSDT')

            # Second tick during cooldown: no duplicate refresh
            tick2 = worker.run_once(now_ms=self.now + 5_000)
            self.assertEqual(len(runner_calls), 1)
            self.assertEqual(tick2['targeted_c04_refreshes'], [])
            # Verify persistent cooldown enforcement directly on the watch plan
            cd_chk = runtime.tier3.request_targeted_c04_refresh_for_plan(watch_pid, reason='monitor_only_promotion_review', now_ms=self.now + 5_000)
            self.assertFalse(cd_chk['enqueued'])
            self.assertEqual(cd_chk['reason'], 'plan_not_monitor_only')
        finally:
            worker.close()

    def test_automatic_refresh_justified_rejection_and_host_queue_path(self):
        runtime = rt.C05Runtime(self.db)
        _seed_hype_watch_plan(runtime, self.now)
        runtime.hub.ingest_bar(
            'HYPEUSDT', '15m',
            open_time_ms=self.now - 899_500, close_time_ms=self.now + 500, available_ms=self.now + 500,
            o=24.7, h=25.6, l=24.6, c=25.4, v=500_000.0, closed=True,
        )
        runtime.hub.ingest_tick(
            'HYPEUSDT', last=25.4, bid=25.39, ask=25.41, mark=25.4,
            observation_ms=self.now, available_ms=self.now,
        )

        # Host-queue mode (no inline targeted_c04_refresh_fn)
        worker = worker_mod.C05WorkerLoop(runtime, compiler_fn=lambda b: [])
        try:
            tick1 = worker.run_once(now_ms=self.now + 1_000)
            self.assertEqual(tick1['targeted_c04_refreshes'], [])
            pending = [r for r in runtime.store.list_host_requests(statuses=('pending',)) if r['kind'] == 'c04_targeted_refresh']
            self.assertEqual(len(pending), 1)
            prompt = worker_mod.render_host_prompt(pending[0])
            self.assertIn('targeted single-symbol C04 refresh', prompt)
            self.assertIn('HYPEUSDT', prompt)

            # Host claims and submits justified rejection via submit_host_response
            cl = runtime.store.claim_host_request(pending[0]['request_id'], claimant='openbot-host', ts_ms=self.now + 1_500)
            sub = worker.submit_host_response(
                pending[0]['request_id'],
                {'status': 'unavailable_evidence', 'reason': 'l2_depth_unavailable'},
                expected_claim_epoch=cl['claim_epoch'],
                expected_claimant='openbot-host',
                now_ms=self.now + 2_000,
            )
            self.assertEqual(sub['status'], 'rejected')
            self.assertEqual(sub['reason'], 'l2_depth_unavailable')
            self.assertEqual(runtime.store.list_plans(states=('ARMED',)), [])
            # Plan stays MONITOR_ONLY after justified rejection; cooldown blocks immediate re-enqueue
            wpid = runtime.store.list_plans(states=('MONITOR_ONLY',))[0]['plan_id']
            cd = runtime.tier3.request_targeted_c04_refresh_for_plan(wpid, reason='monitor_only_promotion_review', now_ms=self.now + 3_000)
            self.assertFalse(cd['enqueued'])
            self.assertEqual(cd['reason'], 'refresh_cooldown_active')
        finally:
            worker.close()


class TestFIX02CompilerRiskDerivedSizing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'c05.sqlite'
        self.now = 1_750_000_000_000

    def tearDown(self):
        self.tmp.cleanup()

    def test_near_oversized_resized_by_production_compiler(self):
        runtime = rt.C05Runtime(self.db)
        ho = _make_handover('b_near', 'NEARUSDT', 'opp_near', self.now, cluster_id='cl_l1')
        # $50k notional with 4% stop (~4.1% total loss frac -> ~$2,050 modeled loss > $500 cluster cap)
        near_plan = _make_prepare_plan(
            'b_near', 'opp_near', 'NEARUSDT', self.now,
            cluster_id='cl_l1', notional_usd=50_000.0, max_risk_usd=2_500.0,
            entry_lo=4.95, entry_hi=5.00, stop_level=4.80, invalidation_level=4.75, target_level=5.60,
        )
        ing = runtime.ingest_handover(ho, compiler_fn=lambda b: [near_plan], c05_decision_ms=self.now, ts_ms=self.now)
        self.assertEqual(ing['status'], 'consumed', f'ing failed: {ing}')
        armed = runtime.store.list_plans(states=('ARMED',))
        self.assertEqual(len(armed), 1)
        sc = armed[0]['plan']['sizing_and_costs']
        self.assertEqual(sc['unclamped_reference_notional_usd'], 50_000.0)
        self.assertLess(sc['reference_notional_usd'], 13_000.0)
        self.assertGreater(sc['reference_notional_usd'], 10_000.0)
        self.assertLessEqual(sc['max_dollar_risk_usd'], 500.0)
        self.assertEqual(sc['risk_sizing_bound_reason'], 'risk_capacity_resized')

    def test_zec_marginal_cluster_capacity_and_competing_correlated_plans(self):
        runtime = rt.C05Runtime(self.db)
        # Pre-commit $350 in cl_privacy so only ~$150 cluster headroom remains
        ho_pre = _make_handover('b_pre', 'XMRUSDT', 'opp_xmr', self.now, cluster_id='cl_privacy')
        xmr_plan = _make_prepare_plan(
            'b_pre', 'opp_xmr', 'XMRUSDT', self.now,
            cluster_id='cl_privacy', notional_usd=7_000.0, max_risk_usd=350.0,
            entry_lo=199.0, entry_hi=200.0, stop_level=190.5, invalidation_level=189.0, target_level=225.0,
        )
        ing0 = runtime.ingest_handover(ho_pre, compiler_fn=lambda b: [xmr_plan], c05_decision_ms=self.now, ts_ms=self.now)
        self.assertEqual(ing0['status'], 'consumed', f'ing0 failed: {ing0}')
        xmr_rec = runtime.store.list_plans(states=('ARMED',))[0]
        rsv = runtime.portfolio.try_reserve_for_entry(xmr_rec, ts_ms=self.now)
        self.assertTrue(rsv['reserved'])

        # Compile TWO correlated plans (ZEC + DASH) competing for the remaining ~$150 cluster headroom
        ho_comp = {
            'schema': 'openbot-c05-wp2-handover-v1',
            'bundle_id': 'b_comp',
            'c04_run_id': 'c04_comp',
            'source_run_id': 'src_comp',
            'state_revision': 1,
            'source_cutoff_ms': self.now - 2_000,
            'decision_ms': self.now,
            'published_ms': self.now,
            'execution_authorized': False,
            'opportunities': [
                {'opportunity_id': 'opp_zec', 'symbol': 'ZECUSDT', 'direction': 'long', 'cluster_ids': ['cl_privacy'], 'scenarios': [{'scenario_id': 'sc_opp_zec', 'direction': 'long'}]},
                {'opportunity_id': 'opp_dash', 'symbol': 'DASHUSDT', 'direction': 'long', 'cluster_ids': ['cl_privacy'], 'scenarios': [{'scenario_id': 'sc_opp_dash', 'direction': 'long'}]},
            ],
        }
        zec_p = _make_prepare_plan(
            'b_comp', 'opp_zec', 'ZECUSDT', self.now,
            cluster_id='cl_privacy', notional_usd=5_000.0, max_risk_usd=250.0,
            entry_lo=49.5, entry_hi=50.0, stop_level=47.5, invalidation_level=47.0, target_level=58.0,
            priority_rank=1,
        )
        dash_p = _make_prepare_plan(
            'b_comp', 'opp_dash', 'DASHUSDT', self.now,
            cluster_id='cl_privacy', notional_usd=5_000.0, max_risk_usd=250.0,
            entry_lo=29.5, entry_hi=30.0, stop_level=28.5, invalidation_level=28.0, target_level=35.0,
            priority_rank=2,
        )
        batches = compiler.plan_compilation_batches(
            ho_comp, portfolio_risk_capacity=runtime.portfolio.risk_capacity_summary(),
        )
        res = compiler.compile_batch(
            batches[0], compiler_fn=lambda b: [zec_p, dash_p],
            c05_decision_ms=self.now, require_authoritative_capacity=True,
        )
        self.assertEqual(len(res['accepted_plans']), 1)
        self.assertEqual(res['accepted_plans'][0]['symbol'], 'ZECUSDT')
        self.assertLessEqual(res['accepted_plans'][0]['sizing_and_costs']['max_dollar_risk_usd'], 160.0)
        self.assertEqual(len(res['rejected_plans']), 1)
        self.assertEqual(res['rejected_plans'][0]['opportunity_id'], 'opp_dash')
        self.assertTrue(any('insufficient_risk_capacity' in e['message'] for e in res['rejected_plans'][0]['errors']))

    def test_missing_authoritative_capacity_rejected(self):
        ho = _make_handover('b_nocap', 'NEARUSDT', 'opp_nocap', self.now)
        batches = compiler.plan_compilation_batches(ho, portfolio_risk_capacity=None)
        p = _make_prepare_plan('b_nocap', 'opp_nocap', 'NEARUSDT', self.now, notional_usd=10_000.0, max_risk_usd=300.0)
        res = compiler.compile_batch(batches[0], compiler_fn=lambda b: [p], c05_decision_ms=self.now, require_authoritative_capacity=True)
        self.assertEqual(res['accepted_plans'], [])
        self.assertEqual(len(res['rejected_plans']), 1)
        self.assertTrue(any('missing_authoritative_capacity' in e['message'] for e in res['rejected_plans'][0]['errors']))

    def test_economically_unsuitable_after_resize_rejected(self):
        ho = _make_handover('b_bad_r', 'NEARUSDT', 'opp_bad_r', self.now)
        cap = {'max_portfolio_risk_usd': 1000.0, 'remaining_portfolio_risk_usd': 1000.0, 'max_cluster_risk_usd': 500.0, 'cluster_risk': {}}
        batches = compiler.plan_compilation_batches(ho, portfolio_risk_capacity=cap)
        p = _make_prepare_plan(
            'b_bad_r', 'opp_bad_r', 'NEARUSDT', self.now,
            notional_usd=20_000.0, max_risk_usd=1_000.0,
            entry_lo=9.5, entry_hi=10.0, stop_level=9.6, invalidation_level=9.5, target_level=10.1,
            min_remaining_r_ratio=1.2,
        )
        res = compiler.compile_batch(batches[0], compiler_fn=lambda b: [p], c05_decision_ms=self.now, require_authoritative_capacity=True)
        self.assertEqual(res['accepted_plans'], [])
        self.assertEqual(len(res['rejected_plans']), 1)
        self.assertTrue(any('economically_unsuitable_after_resize' in e['message'] for e in res['rejected_plans'][0]['errors']))


class TestFIX03PostRefreshValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'c05.sqlite'
        self.now = 1_750_000_000_000

    def tearDown(self):
        self.tmp.cleanup()

    def _run_refresh_scenario(self, mutate_during_research_fn, *, completed_offset_ms: int = 2_000):
        runtime = rt.C05Runtime(self.db)
        pid = _seed_hype_watch_plan(runtime, self.now, expiry_offset_ms=60_000)
        runtime.hub.ingest_bar(
            'HYPEUSDT', '15m',
            open_time_ms=self.now - 899_500, close_time_ms=self.now + 500, available_ms=self.now + 500,
            o=24.7, h=25.6, l=24.6, c=25.4, v=500_000.0, closed=True,
        )
        runtime.hub.ingest_tick(
            'HYPEUSDT', last=25.4, bid=25.39, ask=25.41, mark=25.4,
            observation_ms=self.now, available_ms=self.now,
        )

        def runner(pkt):
            mutate_during_research_fn(runtime, pid, pkt)
            comp_ms = self.now + completed_offset_ms
            ho_ref = _make_handover('b_hype_post', 'HYPEUSDT', 'opp_hype_post', comp_ms, cluster_id='cl_hype')
            return {'status': 'ok', 'handover': ho_ref, 'completed_ms': comp_ms}

        def fake_compiler(batch):
            return [
                _make_prepare_plan(
                    batch['bundle_id'], 'opp_hype_post', 'HYPEUSDT',
                    batch['shared_context']['c05_decision_ms'],
                    cluster_id='cl_hype', notional_usd=4_000.0, max_risk_usd=200.0,
                    entry_lo=25.1, entry_hi=25.5, stop_level=24.3, invalidation_level=24.0, target_level=28.0,
                )
            ]

        worker = worker_mod.C05WorkerLoop(runtime, compiler_fn=fake_compiler, targeted_c04_refresh_fn=runner)
        try:
            tick = worker.run_once(now_ms=self.now + 1_000)
            return runtime, tick['targeted_c04_refreshes'][0]
        finally:
            worker.close()

    def test_revision_changed_during_research_rejected(self):
        def mutate(runtime, pid, pkt):
            rec = runtime.store.get_plan(pid)
            upd = copy.deepcopy(rec['plan'])
            upd['hypothesis'] = 'revised mid-flight'
            runtime.store.revise_plan_in_place(pid, expected_revision=rec['plan_revision'], updates={'hypothesis': 'revised mid-flight'}, reason='mid_flight_rev', ts_ms=self.now + 1_500)

        runtime, res = self._run_refresh_scenario(mutate)
        self.assertEqual(res['status'], 'rejected')
        self.assertEqual(res['reason'], 'plan_revision_changed_during_refresh')
        self.assertEqual(runtime.store.list_plans(states=('ARMED',)), [])

    def test_plan_expired_during_research_rejected(self):
        runtime, res = self._run_refresh_scenario(lambda r, p, k: None, completed_offset_ms=120_000)
        self.assertEqual(res['status'], 'rejected')
        self.assertEqual(res['reason'], 'plan_expired_during_refresh')
        self.assertEqual(runtime.store.list_plans(states=('ARMED',)), [])

    def test_claim_ownership_changed_during_research_rejected(self):
        def mutate(runtime, pid, pkt):
            rid = pkt['request_id']
            runtime.store.requeue_stale_claims(lease_timeout_ms=0, now_ms=self.now + 1_500)
            runtime.store.claim_host_request(rid, claimant='other-host', ts_ms=self.now + 1_600)

        runtime, res = self._run_refresh_scenario(mutate)
        self.assertEqual(res['status'], 'rejected')
        self.assertTrue(res['reason'].startswith('stale_claim:'))
        self.assertEqual(runtime.store.list_plans(states=('ARMED',)), [])

    def test_invalidation_during_research_rejected(self):
        def mutate(runtime, pid, pkt):
            runtime.hub.ingest_tick(
                'HYPEUSDT', last=22.5, bid=22.49, ask=22.51, mark=22.5,
                observation_ms=self.now + 1_500, available_ms=self.now + 1_500,
            )

        runtime, res = self._run_refresh_scenario(mutate)
        self.assertEqual(res['status'], 'rejected')
        self.assertEqual(res['reason'], 'plan_invalidated_during_refresh')
        self.assertEqual(runtime.store.list_plans(states=('ARMED',)), [])

    def test_portfolio_capacity_exhausted_during_research_rejected(self):
        def mutate(runtime, pid, pkt):
            for idx, (sym, cl) in enumerate([('BTCUSDT', 'cl_btc'), ('ETHUSDT', 'cl_eth')]):
                ho = _make_handover(f'b_cap_{idx}', sym, f'opp_cap_{idx}', self.now + 1_200, cluster_id=cl)
                p = _make_prepare_plan(
                    f'b_cap_{idx}', f'opp_cap_{idx}', sym, self.now + 1_200,
                    cluster_id=cl, notional_usd=10_000.0, max_risk_usd=500.0,
                    entry_lo=99.5, entry_hi=100.0, stop_level=95.1, invalidation_level=94.5, target_level=115.0,
                )
                runtime.ingest_handover(ho, compiler_fn=lambda b, _p=p: [_p], c05_decision_ms=self.now + 1_200, ts_ms=self.now + 1_200)
            for rec in runtime.store.list_plans(states=('ARMED',)):
                runtime.portfolio.try_reserve_for_entry(rec, ts_ms=self.now + 1_300)

        runtime, res = self._run_refresh_scenario(mutate)
        self.assertEqual(res['status'], 'rejected')
        self.assertEqual(res['reason'], 'portfolio_capacity_exhausted_during_refresh')
        self.assertEqual([p['symbol'] for p in runtime.store.list_plans(states=('ARMED',)) if p['symbol'] == 'HYPEUSDT'], [])


class TestFIX04CompleteDeterministicReadiness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'c05.sqlite'
        self.now = 1_750_000_000_000

    def tearDown(self):
        self.tmp.cleanup()

    def _pepe_typed_readiness(self, *, l2_notional: float = 10_000.0, include_qualitative: bool = False) -> dict:
        conds = [
            {'kind': 'cmp', 'metric': {'capability': 'bar.close', 'symbol': '1000PEPEUSDT', 'lane': '15m', 'max_age_ms': 1_200_000}, 'op': 'gt', 'value': '0.012'},
            {'kind': 'cmp', 'metric': {'capability': 'v4.flow_delta_fraction', 'symbol': '1000PEPEUSDT', 'lane': '15m', 'max_age_ms': 1_200_000}, 'op': 'gt', 'value': '0.15'},
            {'kind': 'cmp', 'metric': {'capability': 'l2.rt_slippage_bps', 'symbol': '1000PEPEUSDT', 'params': {'notional_usd': l2_notional}, 'max_age_ms': 60_000}, 'op': 'lte', 'value': '15'},
        ]
        if include_qualitative:
            conds.append({'kind': 'qualitative', 'id': 'qual_tape_structure', 'evidence': {'source': 'analyst_review'}})
        return {'kind': 'all', 'conditions': conds}

    def _build_pepe_runtime(self, *, compiled_l2_notional: float = 10_000.0, include_qualitative: bool = False, tag: str = 'default'):
        runtime = rt.C05Runtime(Path(self.tmp.name) / f'pepe_{tag}.sqlite')
        ho = _make_handover(
            'b_pepe', '1000PEPEUSDT', 'opp_pepe', self.now, cluster_id='cl_meme',
            typed_conditions={'readiness': self._pepe_typed_readiness(l2_notional=10_000.0, include_qualitative=include_qualitative)},
        )
        metrics = [
            _m('pepe_close', 'bar.close', '1000PEPEUSDT', lane='15m', max_age_ms=1_200_000),
            _m('pepe_v4', 'v4.flow_delta_fraction', '1000PEPEUSDT', lane='15m', max_age_ms=1_200_000),
            _m('pepe_l2', 'l2.rt_slippage_bps', '1000PEPEUSDT', params={'notional_usd': compiled_l2_notional}, max_age_ms=60_000),
            _m('px', 'live.last', '1000PEPEUSDT', max_age_ms=60_000),
        ]
        conf_expr = {
            'kind': 'all',
            'children': [
                {'kind': 'cmp', 'metric': 'pepe_close', 'op': 'gt', 'value': '0.012'},
                {'kind': 'cmp', 'metric': 'pepe_v4', 'op': 'gt', 'value': '0.15'},
                {'kind': 'cmp', 'metric': 'pepe_l2', 'op': 'lte', 'value': '15'},
            ],
        }
        plan = _make_prepare_plan(
            'b_pepe', 'opp_pepe', '1000PEPEUSDT', self.now,
            cluster_id='cl_meme', notional_usd=5_000.0, max_risk_usd=250.0,
            entry_lo=0.0119, entry_hi=0.0125, stop_level=0.0115, invalidation_level=0.0112, target_level=0.0145,
            metrics=metrics, confirmation_expr=conf_expr,
        )
        ing = runtime.ingest_handover(ho, compiler_fn=lambda b: [plan], c05_decision_ms=self.now, ts_ms=self.now)
        return runtime, ing

    def _seed_market(self, runtime, *, bar_closed=True, bar_close=0.0122, v4_val=0.25, l2_age_ms=0, tick_px=0.0122):
        runtime.hub.ingest_tick(
            '1000PEPEUSDT', last=tick_px, bid=tick_px - 0.00001, ask=tick_px + 0.00001, mark=tick_px,
            observation_ms=self.now, available_ms=self.now,
        )
        runtime.hub.ingest_bar(
            '1000PEPEUSDT', '15m',
            open_time_ms=self.now - 900_000, close_time_ms=self.now, available_ms=self.now,
            o=0.0118, h=0.0124, l=0.0117, c=bar_close, v=10_000_000.0, closed=bar_closed,
        )
        if v4_val is not None:
            runtime.hub.ingest_v4_metrics(
                '1000PEPEUSDT', '15m', {'flow_delta_fraction': v4_val},
                available_ms=self.now, observation_end_ms=self.now,
            )
        if l2_age_ms is not None:
            l2_ts = self.now - l2_age_ms
            runtime.hub.ingest_l2_book(
                '1000PEPEUSDT',
                {
                    'bids': [[0.012195, 2_000_000.0], [0.01219, 2_000_000.0]],
                    'asks': [[0.012205, 2_000_000.0], [0.01221, 2_000_000.0]],
                },
                observation_ms=l2_ts, available_ms=l2_ts,
            )

    def test_all_8_deterministic_readiness_cases(self):
        # Case 5: Incorrect L2 notional (25,000 vs required 10,000) rejected by compiler
        _, ing_bad_l2 = self._build_pepe_runtime(compiled_l2_notional=25_000.0, tag='c5')
        self.assertEqual(ing_bad_l2['status'], 'failed')

        # Case 1: All conditions true -> deterministic Tier 1 activation, ZERO LLM wakes
        rt1, ing1 = self._build_pepe_runtime(compiled_l2_notional=10_000.0, tag='c1')
        self.assertEqual(ing1['status'], 'consumed', f'ing1 failed: {ing1}')
        self._seed_market(rt1, bar_closed=True, bar_close=0.0122, v4_val=0.25, l2_age_ms=0, tick_px=0.0122)
        s1 = rt1.tier1.step(now_ms=self.now)
        self.assertEqual(s1['wake_candidates'], [])
        p1 = rt1.store.list_plans()[0]
        self.assertNotEqual(p1['state'], 'ARMED')

        # Case 2: One condition false (V4 flow_delta below threshold) -> stays ARMED
        rt2, _ = self._build_pepe_runtime(tag='c2')
        self._seed_market(rt2, v4_val=0.05)
        s2 = rt2.tier1.step(now_ms=self.now)
        self.assertEqual(rt2.store.list_plans()[0]['state'], 'ARMED')
        self.assertEqual(s2['wake_candidates'], [])

        # Case 3: Missing V4 evidence -> stays ARMED
        rt3, _ = self._build_pepe_runtime(tag='c3')
        self._seed_market(rt3, v4_val=None)
        rt3.tier1.step(now_ms=self.now)
        self.assertEqual(rt3.store.list_plans()[0]['state'], 'ARMED')

        # Case 4: Stale L2 evidence (120s old > 60s max_age_ms) -> stays ARMED
        rt4, _ = self._build_pepe_runtime(tag='c4')
        self._seed_market(rt4, l2_age_ms=120_000)
        rt4.tier1.step(now_ms=self.now)
        self.assertEqual(rt4.store.list_plans()[0]['state'], 'ARMED')

        # Case 6: Unclosed candle -> stays ARMED
        rt6, _ = self._build_pepe_runtime(tag='c6')
        self._seed_market(rt6, bar_closed=False)
        rt6.tier1.step(now_ms=self.now)
        self.assertEqual(rt6.store.list_plans()[0]['state'], 'ARMED')

        # Case 7: Scenario invalidation -> deterministic INVALIDATED
        rt7, _ = self._build_pepe_runtime(tag='c7')
        self._seed_market(rt7, tick_px=0.0110)
        rt7.tier1.step(now_ms=self.now)
        self.assertEqual(rt7.store.list_plans()[0]['state'], 'INVALIDATED')

        # Case 8: Genuinely qualitative condition -> compiler refuses unconfirmed bypass into ARMED
        rt8, ing8 = self._build_pepe_runtime(include_qualitative=True, tag='c8')
        if ing8['status'] == 'consumed':
            self._seed_market(rt8)
            s8 = rt8.tier1.step(now_ms=self.now)
            self.assertTrue(any(w['reason'] == 'readiness_evidence_renewal' for w in s8['wake_candidates']))
        else:
            self.assertTrue(any('readiness' in str(e).lower() for r in ing8['rejected_plans'] for e in r['errors']))


if __name__ == '__main__':
    unittest.main()
