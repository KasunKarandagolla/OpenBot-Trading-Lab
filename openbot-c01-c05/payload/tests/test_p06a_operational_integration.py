"""P06-A Operational Integration, Temporal Integrity, Non-Blocking Loop & Host Bridge Tests.

Verifies:
1. Temporal integrity across ticks, L2 depth, and Collector V4 (newly received old data
   is NEVER fresh; clock-inconsistent observations rejected; stale L2 falls back honestly).
2. Tier 3 delayed response validation: dynamic remaining-R recalculation, V2 contract
   validation on `revise_plan`, and honest unmeasured OpenBot host usage accounting.
3. Tier 1 adaptive `profile_tier` persistence, live funding accrual, final target exit,
   and automatic BTC/ETH rolling shock detection.
4. Strict non-blocking operation: Tier 1 protective stops and deterministic ticks run
   immediately while slow Tier 3 consultations and overlapping handover compilations
   are in flight.
5. Durable SQLite `host_requests` bridge (`c05_compile`, `tier2_shock`, `tier3_consult`,
   prompt rendering, claim/submit, 6-field staleness rejection, timeout fallback).
6. Shared 24h bandwidth accounting across measured native REST, WebSocket wire bytes,
   and Collector V4 without double-counting or fabricating unmeasured LLM bytes.
"""
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c03_acquisition as acq
import c05_compiler as comp
import c05_runtime as rt
import c05_state_store as st_mod
import c05_worker as wk_mod
import shared_evidence as se


def _d(v):
    s = format(Decimal(str(v)).normalize(), 'f')
    return '0' if s in ('-0', '+0') else s


def _plan(bundle_id, oid, sym, dec, *, direction='long', btc_sens='high_positive',
          eth_sens='moderate_positive', region_low=100.0, region_high=101.0,
          inv_level=98.0, stop_level=98.0, target_level=108.0,
          max_chase=104.0, min_rem_r=1.0, risk_usd=100.0, notional_usd=2500.0,
          fallback_open='tighten_to_breakeven', v4_metric=False):
    metrics = [
        {'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True},
    ]
    if v4_metric:
        metrics.append({'id': 'v4df', 'capability': 'v4.flow_delta_fraction', 'symbol': sym, 'lane': 'flow', 'params': {}, 'max_age_ms': 600_000, 'required': True})
        conf = {'kind': 'all', 'children': [
            {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': _d(region_low)},
            {'kind': 'cmp', 'metric': 'v4df', 'op': 'gt', 'value': '0.1'},
        ]}
    else:
        conf = {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': _d(region_low)}
    return {
        'schema': comp.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': oid,
        'scenario_id': f'{oid}_s1',
        'symbol': sym,
        'direction': direction,
        'disposition': 'prepare',
        'cluster_id': 'CL_MAIN',
        'rationale': f'Individualized plan for {sym}',
        'hypothesis': f'{sym} {direction} setup',
        'clocks': {
            'entry_expiry_ts': dec + 4 * 3600_000,
            'reassessment_deadline_ts': dec + 2 * 3600_000,
            'position_management_horizon_ts': dec + 24 * 3600_000,
        },
        'entry_policy': {
            'style': 'retest',
            'region_low': region_low,
            'region_high': region_high,
            'elastic_tolerance': {'bps': 10.0, 'rationale': '15m spread'},
            'remaining_opportunity_eval': 'positive net R',
            'missed_move_cancel': {'max_chase_level': max_chase, 'min_remaining_r_ratio': min_rem_r},
        },
        'stops_and_targets': {
            'invalidation_level': inv_level,
            'stop_level': stop_level,
            'target_levels': [target_level],
        },
        'sizing_and_costs': {
            'reference_notional_usd': notional_usd,
            'max_dollar_risk_usd': risk_usd,
            'order_type': 'market',
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
        },
        'market_dependency_profile': {
            'btc_sensitivity': btc_sens,
            'eth_sensitivity': eth_sens,
            'regime_assumptions': 'BTC trend intact',
            'shock_routing_hints': ['reassess_on_btc_shock'],
            'dependency_revision': 1,
        },
        'metrics': metrics,
        'confirmation_expr': conf,
        'invalidation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'lt' if direction == 'long' else 'gt', 'value': _d(inv_level)},
        'management_rules': [
            {'id': 'hold1', 'action': 'HOLD', 'trigger': 'below target'},
        ],
        'worker_autonomy': {'authorized_actions': ['enter_in_region', 'exit_stop', 'exit_target']},
        'wake_triggers': {'conditions': ['reassess_deadline'], 'adaptive_cooldown_ms': 60_000, 'material_change_bps': 40.0},
        'fallback_behavior': {
            'open_position_protective_action': fallback_open,
            'pre_entry_action': 'hold_tier1_only',
            'pre_entry_rule': 'deterministic Tier 1 rules only',
        },
        'execution_authorized': False,
    }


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


class P06AOperationalIntegrationTests(unittest.TestCase):
    def test_temporal_integrity_newly_received_old_data_and_l2_staleness(self):
        now = 1_800_000_000_000
        hub = rt.SharedEvidenceHub()
        # 1. Newly received OLD V4 card (observation 2h old, received 2s ago) -> MUST NOT be fresh!
        hub.ingest_v4_metrics(
            'BTCUSDT', 'flow', {'flow_delta_fraction': 0.25},
            observation_end_ms=now - 7_200_000,
            available_ms=now - 2_000,
            quality='observed_contiguous_not_reconciled',
            source_lineage={'source': 'collector_v4', 'lane': 'flow', 'proof_sha256': 'abc123'},
        )
        vw = rt.V2MetricView(hub)
        m_v4 = {'capability': 'v4.flow_delta_fraction', 'symbol': 'BTCUSDT', 'lane': 'flow', 'max_age_ms': 600_000}
        self.assertIsNone(vw.metric(m_v4, now))

        # Fresh V4 card (observation 3m old, received 5s ago) -> eligible & returns exact timing!
        hub.ingest_v4_metrics(
            'BTCUSDT', 'flow', {'flow_delta_fraction': 0.25},
            observation_end_ms=now - 180_000,
            available_ms=now - 5_000,
            quality='observed_contiguous_not_reconciled',
        )
        got = vw.metric(m_v4, now)
        self.assertIsNotNone(got)
        self.assertEqual(got['event_ms'], now - 180_000)
        self.assertEqual(got['available_ms'], now - 5_000)
        self.assertEqual(got['delivery_latency_ms'], 175_000)

        # 2. Clock-inconsistent tick (available_ms < observation_ms) -> rejected!
        hub.ingest_tick('ETHUSDT', last=2500.0, observation_ms=now - 1000, available_ms=now - 5000)
        m_px = {'capability': 'live.last', 'symbol': 'ETHUSDT', 'max_age_ms': 60_000}
        self.assertIsNone(vw.metric(m_px, now))
        fresh = hub.evidence_freshness('ETHUSDT', now_ms=now)
        self.assertTrue(fresh['tick']['clock_inconsistent'])
        self.assertFalse(fresh['tick']['eligible_at_decision'])

        # 3. Stale L2 book rejected when max_age_ms exceeded
        book = {'E': now - 60_000, 'bids': [['100.0', '100']], 'asks': [['100.1', '100']]}
        hub.ingest_l2_book('BTCUSDT', book, observation_ms=now - 60_000, available_ms=now - 1000)
        self.assertIsNone(hub.latest_l2('BTCUSDT', now_ms=now, max_age_ms=15_000))
        self.assertIsNotNone(hub.latest_l2('BTCUSDT', now_ms=now, max_age_ms=120_000))

    def test_tier3_apply_response_recalculates_remaining_r_and_validates_v2_revisions(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            bw_path = Path(td) / 'bw.sqlite3'
            app = rt.C05Runtime(
                Path(td) / 'c05.sqlite3',
                bandwidth_ledger_path=bw_path,
                tier3_llm_fn=lambda pkt: {'action': 'continue', 'reason': 'thesis intact'},  # no actual_tokens/usd!
            )
            ho = _handover('c04b-v2', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
            pid = app.ingest_handover(
                ho, compiler_fn=lambda b: [_plan(b['bundle_id'], 'o1', 'BTCUSDT', dec, max_chase=104.0, min_rem_r=1.5)], ts_ms=dec,
            )['plan_ids'][0]
            app.hub.ingest_tick('BTCUSDT', last=100.5, observation_ms=dec + 1000, available_ms=dec + 1050)
            prec = app.store.get_plan(pid)
            snap = app.tier3.snapshot_6_fields(prec, price=100.5, price_band_bps=600.0, now_ms=dec + 1050)

            # 1. Delayed confirm_qualitative when price chased past 104.0 -> REJECTED!
            r_chase = app.tier3.apply_response(
                pid, snapshot=snap, response={'action': 'confirm_qualitative', 'verdict': 'go'},
                current_price=105.0, now_ms=dec + 2000,
            )
            self.assertFalse(r_chase['applied'])
            self.assertIn('remaining_opportunity_eroded_during_latency', r_chase['validation']['hard_reasons'])

            # 2. Malformed revise_plan injecting forbidden python_code -> REJECTED before DB write!
            r_bad = app.tier3.apply_response(
                pid, snapshot=snap,
                response={'action': 'revise_plan', 'updates': {'python_code': 'import os'}},
                current_price=100.5, now_ms=dec + 2000,
            )
            self.assertFalse(r_bad['applied'])
            self.assertEqual(r_bad['validation']['status'], 'invalid_revision_contract')

            # 3. Honest unmeasured OpenBot host usage -> actual_tokens/usd stay None, budget still tracks est!
            c = app.tier3.consult(pid, reason='reassess', episode_key='ep1', est_tokens=1500, est_usd=0.015, now_ms=dec + 3000)
            self.assertEqual(c['status'], 'completed')
            self.assertEqual(c['usage_basis'], 'estimated_unmeasured_host')
            bsum = app.store.budget_summary_24h(now_ms=dec + 3000)
            self.assertIsNone(bsum['measured_tokens_24h'])
            self.assertIsNone(bsum['measured_usd_24h'])
            self.assertEqual(bsum['effective_budget_tokens_24h'], 1500)
            bw = se.DailyBandwidthLedger(bw_path).rolling_summary(now_ms=dec + 3500)
            self.assertEqual(bw['llm_telemetry']['calls'], 1)
            self.assertIsNone(bw['llm_telemetry']['estimated_usd_total'])

    def test_adaptive_profile_tiers_target_exit_funding_and_auto_shock_detection(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            worker = wk_mod.C05WorkerLoop(app, shock_threshold_bps=200.0)
            try:
                ho = _handover('c04b-adapt', [{'opportunity_id': 'o1', 'symbol': 'SOLUSDT', 'direction': 'long'}], dec)
                pid = app.ingest_handover(
                    ho, compiler_fn=lambda b: [_plan(b['bundle_id'], 'o1', 'SOLUSDT', dec, region_low=100.0, region_high=101.0, target_level=108.0)], ts_ms=dec,
                )['plan_ids'][0]
                rev0 = app.store.get_plan(pid)['plan_revision']

                # Price 150 bps away -> developing; 60 bps away -> active; WITHOUT bumping plan_revision!
                app.hub.ingest_tick('SOLUSDT', last=98.5, observation_ms=dec + 1000, available_ms=dec + 1000)
                worker.run_once(now_ms=dec + 1000)
                self.assertEqual(app.store.get_plan(pid)['profile_tier'], 'developing')
                self.assertEqual(app.store.get_plan(pid)['plan_revision'], rev0)

                app.hub.ingest_tick('SOLUSDT', last=99.4, observation_ms=dec + 2000, available_ms=dec + 2000)
                worker.run_once(now_ms=dec + 2000)
                self.assertEqual(app.store.get_plan(pid)['profile_tier'], 'active')
                self.assertEqual(app.store.get_plan(pid)['plan_revision'], rev0)

                # Enter position in region -> funding settlement accrues -> hits final target 108.0 -> SIM_CLOSED!
                app.hub.ingest_tick('SOLUSDT', last=100.5, observation_ms=dec + 3000, available_ms=dec + 3000)
                worker.run_once(now_ms=dec + 3000)
                self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_POSITION_OPEN')
                app.hub.ingest_funding_snapshot(
                    'SOLUSDT', last_funding_rate=0.0001, mark_price=102.0,
                    next_funding_time_ms=dec + 4000, cadence_hours=8.0,
                    observation_ms=dec + 3500, available_ms=dec + 3500,
                )
                app.hub.ingest_tick('SOLUSDT', last=102.0, observation_ms=dec + 4000, available_ms=dec + 4000)
                r_fund = worker.run_once(now_ms=dec + 4000)
                self.assertFalse(any(a['action'] == 'funding_accrued' for a in r_fund['tier1_actions']))
                self.assertEqual(app.store.pending_funding_boundaries(dec + 4000), {'SOLUSDT': [dec + 4000]})
                settled = app.reconcile_funding_settlements({'SOLUSDT': [{
                    'settlement_ts_ms': dec + 4000, 'available_ms': dec + 4100,
                    'rate_pct': 0.01, 'mark_price': 102.0,
                }]}, now_ms=dec + 4100)
                self.assertEqual(settled[0]['settlement_status'], 'verified_booked')
                self.assertGreater(settled[0]['funding_cost_usd'], 0)
                app.hub.ingest_tick('SOLUSDT', last=108.5, observation_ms=dec + 5000, available_ms=dec + 5000)
                r_tgt = worker.run_once(now_ms=dec + 5000)
                self.assertTrue(any(a['action'] == 'target_exit' for a in r_tgt['tier1_actions']))
                self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_CLOSED')

                # Automatic BTC rolling shock detection (>200 bps) -> bumps regime_revision & enqueues tier2_shock!
                app.hub.ingest_tick('BTCUSDT', last=50000.0, observation_ms=dec + 6000, available_ms=dec + 6000)
                worker.run_once(now_ms=dec + 6000)
                app.hub.ingest_tick('BTCUSDT', last=48500.0, observation_ms=dec + 7000, available_ms=dec + 7000)  # -300 bps!
                r_shk = worker.run_once(now_ms=dec + 7000)
                self.assertIsNotNone(r_shk['shock_event'])
                self.assertTrue(r_shk['shock_event']['detected'])
                self.assertGreaterEqual(app.store.current_regime_revision(), 1)
                self.assertTrue(any(r['kind'] == 'tier2_shock' for r in app.store.list_host_requests(statuses=('pending',))))
            finally:
                worker.close()

    def test_non_blocking_tier1_stops_continue_during_slow_llm_and_handover_compilation(self):
        dec = 1_800_000_000_000
        llm_started = threading.Event()
        llm_release = threading.Event()
        comp_started = threading.Event()
        comp_release = threading.Event()

        def slow_t3(pkt):
            llm_started.set()
            llm_release.wait(timeout=3.0)
            return {'action': 'continue', 'reason': 'delayed_response'}

        def slow_compiler(batch):
            comp_started.set()
            comp_release.wait(timeout=3.0)
            return [_plan(batch['bundle_id'], o['opportunity_id'], o['symbol'], batch['shared_context']['c05_decision_ms']) for o in batch['opportunities']]

        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td) / 'inbox'
            inbox.mkdir()
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', tier3_llm_fn=slow_t3)
            worker = wk_mod.C05WorkerLoop(app, c05_inbox_dir=inbox, compiler_fn=slow_compiler)
            try:
                # Open BTCUSDT position first
                ho1 = _handover('c04b-open', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec)
                pid = app.ingest_handover(
                    ho1, compiler_fn=lambda b: [_plan(b['bundle_id'], 'o1', 'BTCUSDT', dec, stop_level=98.0)], ts_ms=dec,
                )['plan_ids'][0]
                app.hub.ingest_tick('BTCUSDT', last=100.5, observation_ms=dec + 1000, available_ms=dec + 1000)
                worker.run_once(now_ms=dec + 1000)
                self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_POSITION_OPEN')

                # Drop a NEW overlapping C04 handover into inbox AND pass reassessment deadline to trigger slow Tier 3!
                ho2 = _handover('c04b-new', [{'opportunity_id': 'o2', 'symbol': 'ETHUSDT', 'direction': 'long'}], dec + 3 * 3600_000)
                (inbox / 'c04b-new.json').write_text(json.dumps(ho2), encoding='utf-8')
                app.hub.ingest_tick('BTCUSDT', last=101.0, observation_ms=dec + 3 * 3600_000, available_ms=dec + 3 * 3600_000)
                t0 = time.monotonic()
                worker.run_once(now_ms=dec + 3 * 3600_000)
                dispatch_elapsed = time.monotonic() - t0
                self.assertLess(dispatch_elapsed, 1.5)  # NEVER blocked on 3s-held slow LLM or compiler!
                self.assertTrue(llm_started.wait(timeout=2.0))
                self.assertTrue(comp_started.wait(timeout=2.0))

                # WHILE BOTH slow LLM and slow compiler are still blocked, BTCUSDT drops through stop 98.0 -> Tier 1 exits IMMEDIATELY!
                app.hub.ingest_tick('BTCUSDT', last=97.5, observation_ms=dec + 3 * 3600_000 + 1000, available_ms=dec + 3 * 3600_000 + 1000)
                t1 = time.monotonic()
                r_stop = worker.run_once(now_ms=dec + 3 * 3600_000 + 1000)
                self.assertFalse(llm_release.is_set())
                self.assertFalse(comp_release.is_set())
                self.assertLess(time.monotonic() - t1, 1.5)
                self.assertTrue(any(a['action'] == 'stop_exit' for a in r_stop['tier1_actions']))
                self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_CLOSED')
            finally:
                llm_release.set()
                comp_release.set()
                worker.close()
            # Overlapping new handover finished cleanly without interfering with BTCUSDT!
            eth_plans = [p for p in app.store.list_plans() if p['symbol'] == 'ETHUSDT']
            self.assertEqual(len(eth_plans), 1)
            self.assertEqual(eth_plans[0]['state'], 'ARMED')

    def test_host_request_queue_compile_tier2_tier3_staleness_and_timeout_fallback(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td) / 'inbox'
            inbox.mkdir()
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', bandwidth_ledger_path=Path(td) / 'bw.sqlite3')
            worker = wk_mod.C05WorkerLoop(app, c05_inbox_dir=inbox)
            try:
                # 1. Handover -> host_requests (c05_compile) -> claim -> prompt -> submit_host_response!
                ho = _handover('c04b-host', [
                    {'opportunity_id': 'o_beta', 'symbol': 'SOLUSDT', 'direction': 'long'},
                    {'opportunity_id': 'o_idio', 'symbol': 'ZECUSDT', 'direction': 'long'},
                ], dec)
                (inbox / 'c04b-host.json').write_text(json.dumps(ho), encoding='utf-8')
                worker.run_once(now_ms=dec + 1000)
                reqs = app.store.list_host_requests(statuses=('pending',), kind='c05_compile')
                self.assertEqual(len(reqs), 1)
                prompt = wk_mod.render_host_prompt(reqs[0])
                self.assertIn('openbot-c05-plan-v2', prompt)
                claimed = app.store.claim_host_request(reqs[0]['request_id'], claimant='openbot-host-agent', ts_ms=dec + 1500)
                self.assertEqual(claimed['status'], 'claimed')
                c_res = worker.submit_host_response(
                    reqs[0]['request_id'],
                    {'plans': [
                        _plan('c04b-host', 'o_beta', 'SOLUSDT', dec + 1000, btc_sens='high_positive', eth_sens='high_positive'),
                        _plan('c04b-host', 'o_idio', 'ZECUSDT', dec + 1000, btc_sens='low_idiosyncratic', eth_sens='low_idiosyncratic'),
                    ]},
                    host_meta={'claimant': 'openbot-host-agent', 'model': 'opencode/muse-ember-1.1-free'},
                    expected_claim_epoch=claimed['claim_epoch'],
                    now_ms=dec + 2000,
                )
                self.assertEqual(c_res['status'], 'committed')
                by_oid = {p['plan']['opportunity_id']: p['plan_id'] for p in app.store.list_plans()}
                p_beta, p_idio = by_oid['o_beta'], by_oid['o_idio']
                app.hub.ingest_tick('SOLUSDT', last=100.5, observation_ms=dec + 2500, available_ms=dec + 2500)
                app.hub.ingest_tick('ZECUSDT', last=99.0, observation_ms=dec + 2500, available_ms=dec + 2500)

                # 2. Tier 2 shock via host queue -> routes ONLY to high_positive SOLUSDT, NOT low_idiosyncratic ZECUSDT!
                t2_enq = worker.enqueue_tier2_for_host(shock_summary='BTC -3% breakdown', btc_move_bps=-300.0, eth_move_bps=-250.0, now_ms=dec + 3000)
                t2_cl = app.store.claim_host_request(t2_enq['request_id'], claimant='openbot-host-agent', ts_ms=dec + 3200)
                t2_sub = worker.submit_host_response(
                    t2_enq['request_id'],
                    {
                        'what_changed': 'BTC lost support', 'why_it_matters': 'High beta exposed',
                        'affected_dependencies': ['high_positive'],
                        'per_plan_routing': {p_beta: 'trigger_tier3_reassessment', p_idio: 'trigger_tier3_reassessment'},
                    },
                    expected_claim_epoch=t2_cl['claim_epoch'],
                    now_ms=dec + 3500,
                )
                self.assertEqual(t2_sub['bulletin']['routed_tier3_plan_ids'], [p_beta])
                t3_reqs = app.store.list_host_requests(statuses=('pending',), kind='tier3_consult')
                self.assertEqual(len(t3_reqs), 1)
                self.assertEqual(t3_reqs[0]['plan_id'], p_beta)

                # 3. Another shock occurs BEFORE host answers Tier 3 -> 6-field staleness guard flags relevance_reevaluate!
                app.store.register_market_shock('Second leg down', detected_ms=dec + 4000)
                t3_cl = app.store.claim_host_request(t3_reqs[0]['request_id'], claimant='openbot-host-agent', ts_ms=dec + 4200)
                t3_sub = worker.submit_host_response(
                    t3_reqs[0]['request_id'], {'action': 'continue', 'reason': 'stale_view'},
                    expected_claim_epoch=t3_cl['claim_epoch'], now_ms=dec + 4500,
                )
                self.assertFalse(t3_sub['consultation_result']['result']['applied'])
                self.assertEqual(t3_sub['consultation_result']['result']['validation']['status'], 'relevance_reevaluate')

                # 4. Open position with expired Tier 3 host request -> run_once expires & executes protective fallback!
                app.step_tick(now_ms=dec + 5000)  # SOLUSDT opens position
                self.assertEqual(app.store.get_plan(p_beta)['state'], 'SIM_POSITION_OPEN')
                exp_enq = worker.enqueue_tier3_for_host(p_beta, reason='horizon_check', episode_key='exp_ep', now_ms=dec + 6000)
                r_exp = worker.run_once(now_ms=dec + 400_000)  # past 300s deadline!
                self.assertEqual(len(r_exp['expired_fallbacks']), 1)
                self.assertEqual(r_exp['expired_fallbacks'][0]['fallback']['action'], 'tighten_to_breakeven')
            finally:
                worker.close()

    def test_shared_bandwidth_accounting_measured_native_ws_and_v4(self):
        now = 1_800_000_000_000

        class FakeTransport:
            weight_metadata_request_local = True
            def __init__(self):
                self._meta = None
            def pop_response_meta(self):
                m = self._meta; self._meta = None; return m
            def __call__(self, path, params):
                if path == '/fapi/v1/ticker/bookTicker':
                    out = {'symbol': params['symbol'], 'bidPrice': '50000.0', 'askPrice': '50001.0', 'time': now - 50}
                elif path == '/fapi/v1/depth':
                    out = {'E': now - 40, 'bids': [['50000.0', '10']], 'asks': [['50001.0', '10']]}
                else:
                    out = {'symbol': params['symbol'], 'markPrice': '50000.5', 'lastFundingRate': '0.0001', 'nextFundingTime': now + 3600_000, 'time': now - 45}
                raw = json.dumps(out).encode('utf-8')
                self._meta = {'bytes': len(raw), 'latency_ms': 12.5, 'status': 200}
                return out

        with tempfile.TemporaryDirectory() as td:
            bw_path = Path(td) / 'bw.sqlite3'
            client = acq.C03BoundedClient(FakeTransport(), max_attempts=50)
            hub = rt.SharedEvidenceHub(native_client=client, bandwidth_ledger_path=bw_path)
            poll = hub.poll_native_ticks(['BTCUSDT'], include_funding=True, now_ms=now)
            self.assertEqual(poll['updated'], ['BTCUSDT'])
            self.assertGreater(poll['bytes_recorded'], 0)
            self.assertIsNotNone(hub.fetch_native_l2('BTCUSDT', limit=50, now_ms=now))
            hub.record_ws_bytes(512, ts_ms=now)

            bw = hub.shared_bandwidth_summary(now_ms=now)
            self.assertEqual(bw['bytes_basis_by_source']['native'], 'measured')
            self.assertGreaterEqual(bw['native_rx_bytes'], poll['bytes_recorded'] + 512)
            self.assertIn('llm_bytes', bw['unmeasured_sources'])
            self.assertEqual(bw['bytes_basis_by_source']['llm'], 'unmeasured')


if __name__ == '__main__':
    unittest.main()
