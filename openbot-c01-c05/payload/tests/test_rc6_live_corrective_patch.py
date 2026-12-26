"""RC6 Live Operational Corrective Patch — Worker-Driven Integrated Verification (WP1-WP8).

Reproduces every confirmed live operational defect from the 2026-12-25 Jackal RC6 export
using isolated fixtures and realistic worker-driven `run_once()` / CLI / webhook flows:
- WP1: Pre-dispatch & pre-claim consultation eligibility, selective refresh, deferral,
       apply-time rejection preservation, and zero budget churn on ineligible wakes.
- WP2: Episode-aware open-position consultation lifecycle (WLDUSDT short reproduction),
       backoff on continue/rejected/expired/deferred, material-change override, and
       uninterrupted deterministic protective stops.
- WP3: Durable queue-aware webhook notification coalescing (6 overdue MONITOR_ONLY plans ->
       1 POST, active-claim suppression, P0 priority escalation, boundary recovery,
       HTTP 503/401 backoff & recovery, restart continuity, cheap empty-queue exit).
- WP4: Explicit `continue` reassessment scheduling (`next_reassessment_ts`,
       `next_reassessment_in_ms`, `reassess_on_material_change_only`, bounded fallback)
       without silently extending expiry/horizon or repeating overdue loops.
- WP5: Acquisition efficiency (`@markPrice@1s` vs REST tick loop eliminated, idle open-position
       L2 polling decoupled from critical/emergency budget, on-demand exit L2, `market_cache_v2`
       gap reuse, live wall-clock propagation, honest `status` unavailable vs measured reporting).
- WP6: Structured freshness diagnostics (`stage`, exact component/timestamps/threshold),
       elimination of tick-by-tick `MONITOR_ONLY_WAKE`, `tier1_transition`, and
       `acquisition_budget_degraded` log spam, and separated measured vs estimated usage.
"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RT = ROOT / 'runtime'
if str(RT) not in sys.path:
    sys.path.insert(0, str(RT))

import c03_acquisition as acq
import c05_compiler as comp
import c05_logging as log_mod
import c05_runtime as rt
import c05_state_store as st_mod
import c05_worker as wk
import market_cache as mc_mod
import shared_evidence as se


def _make_plan(
    *,
    bundle_id: str,
    opp_id: str,
    symbol: str,
    dec_ms: int,
    direction: str = 'short',
    disposition: str = 'prepare',
    rlo: float = 0.263,
    rhi: float = 0.265,
    limit_price: float = 0.264,
    stop_level: float = 0.269,
    inv_level: float = 0.269,
    target_levels=(0.245,),
    max_chase: float = 0.258,
    notional: float = 10_000.0,
    risk_usd: float = 220.0,
    reassess_offset_ms: int = 3_600_000,
    expiry_offset_ms: int = 24 * 3_600_000,
    horizon_offset_ms: int = 48 * 3_600_000,
    adaptive_cooldown_ms: int = 900_000,
    material_change_bps: float = 60.0,
    order_type: str = 'market',
    btc_sens: str = 'high_positive',
    eth_sens: str = 'high_positive',
    wake_expr=None,
    metrics=None,
):
    m_list = list(metrics) if metrics is not None else [
        {'id': 'px', 'capability': 'live.last', 'symbol': symbol, 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True}
    ]
    return {
        'schema': 'openbot-c05-plan-v2',
        'bundle_id': bundle_id,
        'opportunity_id': opp_id,
        'scenario_id': f'{opp_id}_s1',
        'symbol': symbol,
        'direction': direction,
        'disposition': disposition,
        'hypothesis': f'Test thesis for {symbol}',
        'priority_rank': 1,
        'cluster_ids': [f'cl_{symbol.lower()}'],
        'clocks': {
            'entry_expiry_ts': dec_ms + expiry_offset_ms,
            'reassessment_deadline_ts': dec_ms + reassess_offset_ms,
            'position_management_horizon_ts': dec_ms + horizon_offset_ms,
        },
        'entry_policy': {
            'order_type': order_type,
            'region_low': rlo,
            'region_high': rhi,
            'intended_entry_price': limit_price,
            'limit_price': limit_price,
            'confirmation_mode': 'mandatory',
            'allow_elastic_repricing': False,
        },
        'stops_and_targets': {
            'invalidation_level': inv_level,
            'stop_level': stop_level,
            'target_levels': list(target_levels),
            'primary_destination': target_levels[-1],
            'max_chase_level': max_chase,
            'min_remaining_r_ratio': 1.2,
        },
        'sizing_and_costs': {
            'order_type': order_type,
            'reference_notional_usd': notional,
            'min_notional_usd': 100.0,
            'max_notional_usd': max(notional, 25_000.0),
            'max_dollar_risk_usd': risk_usd,
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
        },
        'market_dependency_profile': {
            'btc_sensitivity': btc_sens,
            'eth_sensitivity': eth_sens,
            'regime_assumptions': ['normal_liquidity'],
            'shock_routing_hints': ['reassess_on_btc_shock'],
            'dependency_revision': 1,
        },
        'metrics': m_list,
        'confirmation_expr': None,
        'invalidation_expr': None,
        'management_rules': [],
        'worker_autonomy': {'authorized_actions': ['hold_protective_stop'], 'wake_on_reprice_defer': False},
        'wake_triggers': {
            'adaptive_cooldown_ms': adaptive_cooldown_ms,
            'material_change_bps': material_change_bps,
            **({'trigger_expr': wake_expr} if wake_expr is not None else {}),
        },
        'fallback_behavior': {
            'open_position_protective_action': 'tighten_to_breakeven',
            'pre_entry_action': 'hold_tier1_only',
        },
        'execution_authorized': False,
    }


def _commit_plans(app: rt.C05Runtime, plans, *, bundle_id: str, ts_ms: int):
    enriched = [
        {**p, 'plan_id': comp._plan_key(bundle_id, p['opportunity_id'], p['scenario_id'])}
        for p in plans
    ]
    return app.store.commit_handover_plans(
        bundle_id=bundle_id, c04_run_id=f'c04-{bundle_id}', state_revision=1, plans=enriched, ts_ms=ts_ms,
    )


def _run_cli(args):
    proc = subprocess.run(
        [sys.executable, str(RT / 'c05_worker.py'), *args],
        capture_output=True, text=True, check=True,
    )
    return json.loads(proc.stdout)


class _StubNativeClient:
    """Minimal mock native REST client recording every endpoint call & priority."""

    def __init__(self, *, prices=None, fail_paths=None, l2_book=None, clock_fn=None):
        self.prices = dict(prices or {})
        self.fail_paths = set(fail_paths or ())
        self.l2_book = l2_book
        self.clock_fn = clock_fn
        self.calls = []
        self._bytes = 0

    def get(self, path, params=None, tag='', priority='normal'):
        self.calls.append({'path': path, 'params': dict(params or {}), 'tag': tag, 'priority': priority})
        if path in self.fail_paths:
            raise RuntimeError(f'simulated_outage:{path}')
        sym = (params or {}).get('symbol', 'WLDUSDT')
        px = float(self.prices.get(sym, 0.264))
        now_ms = int(self.clock_fn()) if callable(self.clock_fn) else int(time.time() * 1000)
        if path == '/fapi/v1/ticker/bookTicker':
            self._bytes += 120
            return {'symbol': sym, 'bidPrice': str(px - 0.0001), 'askPrice': str(px + 0.0001), 'time': now_ms - 50}
        if path == '/fapi/v1/premiumIndex':
            self._bytes += 220
            return {'symbol': sym, 'markPrice': str(px), 'indexPrice': str(px), 'lastFundingRate': '0.0001', 'nextFundingTime': now_ms + 3_600_000, 'time': now_ms - 50}
        if path == '/fapi/v1/depth':
            self._bytes += 2336
            if self.l2_book is not None:
                return dict(self.l2_book)
            return {'E': now_ms - 50, 'bids': [[str(px - 0.0001), '100000']], 'asks': [[str(px + 0.0001), '100000']]}
        if path == '/fapi/v1/fundingInfo':
            self._bytes += 146000
            return [{'symbol': sym, 'fundingIntervalHours': 8}]
        if path == '/fapi/v1/klines':
            self._bytes += 1200
            return []
        return {}

    def stats(self):
        return {'response_bytes': self._bytes, 'bytes_rx_total': self._bytes}


class RC6LiveCorrectivePatchTests(unittest.TestCase):
    """Comprehensive verification of WP1-WP8 live corrective patch."""

    # ------------------------------------------------------------------
    # WP1 & WP6: Pre-dispatch & pre-claim eligibility + freshness diagnostics
    # ------------------------------------------------------------------
    def test_wp1_pre_dispatch_eligibility_refresh_deferral_and_pre_claim_obsolete(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            log_p = Path(td) / 'worker.log'
            logger = log_mod.C05Logger(log_p, stream=False)
            app = rt.C05Runtime(db)
            w = wk.C05WorkerLoop(app, logger=logger, agent_id='agent-rc6-patch')
            try:
                p = _make_plan(bundle_id='b-wp1', opp_id='wld1', symbol='WLDUSDT', dec_ms=dec,
                               reassess_offset_ms=10_000)
                pid = _commit_plans(app, [p], bundle_id='b-wp1', ts_ms=dec)['plan_ids'][0]

                # 1. Stale/clock-inconsistent tick at preparation (reproduces negative delivery_latency_ms!)
                app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641,
                                    observation_ms=dec + 5_000, available_ms=dec + 1_000)
                enq_bad = w.enqueue_tier3_for_host(pid, reason='reassessment_deadline_reached',
                                                   episode_key='reassess_deadline:1', now_ms=dec + 12_000)
                self.assertEqual(enq_bad['status'], 'deferred_ineligible_evidence')
                self.assertEqual(enq_bad['stage'], 'preparation')
                self.assertTrue(enq_bad['recoverable'])
                fd = enq_bad['freshness_diagnostics']
                self.assertFalse(fd['ok'])
                self.assertEqual(fd['failure_components'][0]['component'], 'tick')
                self.assertEqual(fd['failure_components'][0]['reason'], 'clock_inconsistent')
                self.assertEqual(fd['failure_components'][0]['delivery_latency_ms'], -4000)
                # ZERO doomed host_requests and ZERO consultation_budget rows!
                self.assertEqual(len(app.store.list_host_requests()), 0)
                self.assertEqual(app.store.budget_summary_24h(now_ms=dec + 12_000)['calls_24h'], 0)

                # Immediate repeat is throttled by evidence_deferral_backoff (no spam!)
                enq_bo = w.enqueue_tier3_for_host(pid, reason='reassessment_deadline_reached',
                                                  episode_key='reassess_deadline:1', now_ms=dec + 14_000)
                self.assertEqual(enq_bo['status'], 'throttled')
                self.assertEqual(enq_bo['reason'], 'evidence_deferral_backoff')

                # 2. Selective pre-dispatch refresh succeeds when native_client is available!
                # Use live-relative clock so stub client timestamps match dec2 cleanly
                now_live = int(time.time() * 1000)
                p2 = _make_plan(bundle_id='b-wp1-ref', opp_id='sol1', symbol='SOLUSDT', dec_ms=now_live - 20_000,
                                rlo=140.0, rhi=142.0, limit_price=141.0, stop_level=146.0, inv_level=146.0,
                                target_levels=(130.0,), max_chase=136.0, reassess_offset_ms=5_000)
                pid2 = _commit_plans(app, [p2], bundle_id='b-wp1-ref', ts_ms=now_live - 20_000)['plan_ids'][0]
                stub = _StubNativeClient(prices={'SOLUSDT': 141.0})
                app.hub.native_client = stub
                enq_ref = w.enqueue_tier3_for_host(pid2, reason='reassessment_deadline_reached',
                                                   episode_key='reassess_ref', now_ms=None)
                self.assertEqual(enq_ref['status'], 'enqueued')
                self.assertTrue(any(c['path'] == '/fapi/v1/ticker/bookTicker' and c['params']['symbol'] == 'SOLUSDT' for c in stub.calls))
                req_ref = app.store.get_host_request(enq_ref['request_id'])
                self.assertTrue(req_ref['staleness_snapshot']['data_freshness_ok'])

                # 3. Request becomes obsolete before claim (plan revision changes) -> claim returns None & cancels obsolete + releases budget!
                app.store.revise_plan_in_place(
                    pid2, expected_revision=1, updates={'hypothesis': 'updated'}, reason='manual_rev', ts_ms=now_live + 1000,
                )
                claimed_obs = app.store.claim_host_request(enq_ref['request_id'], claimant='jackal-c05-shared', ts_ms=now_live + 1100)
                self.assertIsNone(claimed_obs)
                req_after = app.store.get_host_request(enq_ref['request_id'])
                self.assertEqual(req_after['status'], 'cancelled_obsolete')
                self.assertIn('plan_revision_mismatch', req_after['error'])
                # Unbilled budget released!
                self.assertEqual(app.store.budget_summary_24h(now_ms=now_live + 1100)['calls_24h'], 0)

                # 4. Request becomes invalid AFTER LLM processing (stale tick at apply time) -> apply-time check still rejects with diagnostics!
                app.hub.native_client = None
                app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641,
                                    observation_ms=dec + 40_000, available_ms=dec + 40_000)
                enq_ok = w.enqueue_tier3_for_host(pid, reason='reassessment_deadline_reached',
                                                  episode_key='reassess_apply_rej', now_ms=dec + 40_500)
                self.assertEqual(enq_ok['status'], 'enqueued')
                cl_ok = app.store.claim_host_request(enq_ok['request_id'], claimant='jackal-c05-shared', ts_ms=dec + 41_000)
                self.assertIsNotNone(cl_ok)
                # Inject clock-inconsistent tick right before apply time
                app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641,
                                    observation_ms=dec + 50_000, available_ms=dec + 45_000)
                sub_rej = w.submit_host_response(
                    enq_ok['request_id'], {'action': 'continue', 'reason': 'still ok'},
                    expected_claim_epoch=cl_ok['claim_epoch'], now_ms=dec + 46_000,
                )
                self.assertFalse(sub_rej['applied'])
                self.assertIn('data_freshness_failed', sub_rej['rejection_reasons'])
                self.assertEqual(sub_rej['freshness_diagnostics']['stage'], 'application')
                self.assertEqual(sub_rej['freshness_diagnostics']['live_freshness']['failure_components'][0]['component'], 'tick')
            finally:
                w.close()
                logger.close()

    # ------------------------------------------------------------------
    # WP2 & WP4: Open-position WLDUSDT lifecycle (continue, reject, expire,
    #            material-change override, deterministic protective stop)
    # ------------------------------------------------------------------
    def test_wp2_wp4_wldusdt_open_position_episode_lifecycle_and_protective_stop(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            app = rt.C05Runtime(db)
            w = wk.C05WorkerLoop(app, agent_id='agent-rc6-patch')
            try:
                p_wld = _make_plan(
                    bundle_id='b-wld', opp_id='wld_short', symbol='WLDUSDT', dec_ms=dec,
                    direction='short', order_type='market',
                    rlo=0.263, rhi=0.265, limit_price=0.264, stop_level=0.269, inv_level=0.269,
                    target_levels=(0.245,), max_chase=0.258, notional=10_000.0, risk_usd=220.0,
                    reassess_offset_ms=60_000, adaptive_cooldown_ms=900_000, material_change_bps=60.0,
                )
                pid = _commit_plans(app, [p_wld], bundle_id='b-wld', ts_ms=dec)['plan_ids'][0]
                # Fill simulated short at 0.264
                app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641, observation_ms=dec + 1000, available_ms=dec + 1000)
                w.run_once(now_ms=dec + 1000)
                self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_POSITION_OPEN')

                # 1. Reassessment deadline passes -> enqueues ONCE (P0)
                t1 = dec + 70_000
                app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641, observation_ms=t1, available_ms=t1)
                r1 = w.run_once(now_ms=t1)
                self.assertEqual(len(app.store.list_host_requests(statuses=('pending',))), 1)
                req1 = app.store.list_host_requests(statuses=('pending',))[0]
                self.assertEqual(req1['priority'], 'P0')

                # 2. Host responds `continue` with explicit `next_reassessment_in_ms` (30 min = 1_800_000 ms)
                cl1 = app.store.claim_host_request(req1['request_id'], claimant='jackal-c05-shared', ts_ms=t1 + 500)
                sub1 = w.submit_host_response(
                    req1['request_id'],
                    {'action': 'continue', 'reason': 'thesis intact, recheck in 30m', 'next_reassessment_in_ms': 1_800_000},
                    expected_claim_epoch=cl1['claim_epoch'], now_ms=t1 + 1000,
                )
                self.assertTrue(sub1['applied'])
                sched = sub1['consultation_result']['result']['reassessment_schedule']
                self.assertEqual(sched['basis'], 'llm_scheduled_delta')
                self.assertEqual(sched['next_reassessment_ts'], t1 + 1000 + 1_800_000)
                # Strategy-authored expiry/horizon NOT altered!
                plan_after = app.store.get_plan(pid)['plan']
                self.assertEqual(plan_after['clocks']['position_management_horizon_ts'], dec + 48 * 3_600_000)

                # 3. Repeated ticks over next 2.5 minutes with unchanged price -> ZERO new consultations!
                for step_i in range(1, 10):
                    ti = t1 + 1000 + step_i * 15_000
                    app.hub.ingest_tick('WLDUSDT', last=0.2641, bid=0.2640, ask=0.2642, observation_ms=ti, available_ms=ti)
                    w.run_once(now_ms=ti)
                self.assertEqual(len(app.store.list_host_requests()), 1)

                # 4. Material price move (>= 60 bps, from 0.264 -> 0.2615 = 94.7 bps) overrides routine schedule immediately!
                t_mat = t1 + 200_000
                app.hub.ingest_tick('WLDUSDT', last=0.2615, bid=0.2614, ask=0.2616, observation_ms=t_mat, available_ms=t_mat)
                w.run_once(now_ms=t_mat)
                pend2 = app.store.list_host_requests(statuses=('pending',))
                self.assertEqual(len(pend2), 1)
                req2 = pend2[0]

                # 5. Rejected response -> bounded backoff (does NOT immediately regenerate on next tick!)
                cl2 = app.store.claim_host_request(req2['request_id'], claimant='jackal-c05-shared', ts_ms=t_mat + 500)
                # Move price outside 50 bps band before submit -> relevance_reevaluate rejection
                app.hub.ingest_tick('WLDUSDT', last=0.258, bid=0.2579, ask=0.2581, observation_ms=t_mat + 1000, available_ms=t_mat + 1000)
                sub_rej = w.submit_host_response(
                    req2['request_id'], {'action': 'continue', 'reason': 'stale'},
                    expected_claim_epoch=cl2['claim_epoch'], now_ms=t_mat + 1000,
                )
                self.assertFalse(sub_rej['applied'])
                # Next tick 5s later with unchanged price -> throttled by episode_failure_backoff:rejected!
                app.hub.ingest_tick('WLDUSDT', last=0.258, bid=0.2579, ask=0.2581, observation_ms=t_mat + 6_000, available_ms=t_mat + 6_000)
                r_bo = w.run_once(now_ms=t_mat + 6_000)
                self.assertEqual(len(app.store.list_host_requests(statuses=('pending',))), 0)
                self.assertTrue(any(d.get('status') == 'throttled' for d in r_bo['dispatched_wakes']))

                # 6. Expired request -> executes deterministic fallback AND backs off (no tight loop!)
                # First apply a clean continue at 0.258 so price is settled, then test expiration backoff directly
                t_exp_start = t_mat + 60_000
                app.hub.ingest_tick('WLDUSDT', last=0.258, bid=0.2579, ask=0.2581, observation_ms=t_exp_start, available_ms=t_exp_start)
                enq_exp = w.enqueue_tier3_for_host(pid, reason='reassessment_deadline_reached', episode_key='exp_loop_ep', now_ms=t_exp_start)
                self.assertEqual(enq_exp['status'], 'enqueued')
                t_exp_after = t_exp_start + 310_000
                app.hub.ingest_tick('WLDUSDT', last=0.258, bid=0.2579, ask=0.2581, observation_ms=t_exp_after, available_ms=t_exp_after)
                r_exp = w.run_once(now_ms=t_exp_after)
                self.assertEqual(len(r_exp['expired_fallbacks']), 1)
                self.assertEqual(r_exp['expired_fallbacks'][0]['fallback']['action'], 'tighten_to_breakeven')
                # Repeating exact same expired episode 5s later is backed off (verified via should_throttle_wake)!
                thr_exp, why_exp = app.tier3.should_throttle_wake(
                    app.store.get_plan(pid), episode_key='exp_loop_ep', price=0.258,
                    now_ms=t_exp_after + 5_000, reason='reassessment_deadline_reached',
                )
                self.assertTrue(thr_exp)
                self.assertEqual(why_exp, 'episode_failure_backoff:expired')

                # 7. Critical protective stop executes deterministically EVEN WHILE consultation is deferred/throttled!
                # Fallback tightened stop to breakeven (0.264); hitting 0.269 closes the position immediately!
                t_stop = t_exp_after + 10_000
                app.hub.ingest_tick('WLDUSDT', last=0.2695, bid=0.2694, ask=0.2696, observation_ms=t_stop, available_ms=t_stop)
                r_stop = w.run_once(now_ms=t_stop)
                self.assertTrue(any(a.get('action') == 'stop_exit' for a in r_stop['tier1_actions']))
                self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_CLOSED')
                self.assertIsNone(app.store.get_open_position(pid))
            finally:
                w.close()

    # ------------------------------------------------------------------
    # WP3, WP4, WP6: Six simultaneously overdue MONITOR_ONLY plans ->
    #   1 coalesced webhook, continue scheduling, zero log spam,
    #   active-claim suppression, P0 escalation, boundary recovery,
    #   HTTP 503/401 backoff & recovery, restart continuity, empty-queue exit
    # ------------------------------------------------------------------
    def test_wp3_wp4_wp6_six_overdue_monitor_only_coalescing_and_notification_lifecycle(self):
        received = []
        mode = {'status': 202}

        def wait_for_webhook_idle(worker):
            # Receiving HTTP and recording its durable outcome are separate
            # asynchronous events. Wait until both have completed.
            deadline = time.monotonic() + 5.0
            while True:
                with worker._webhook_lock:
                    if not worker._inflight_webhooks:
                        return
                self.assertLess(time.monotonic(), deadline, 'webhook worker did not complete')
                time.sleep(0.01)

        class HookHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                st_code = mode['status']
                if 200 <= st_code < 300:
                    received.append(json.loads(raw))
                self.send_response(st_code)
                self.end_headers()
            def log_message(self, *args):
                pass

        srv = HTTPServer(('127.0.0.1', 0), HookHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{srv.server_port}/hook'
        dec = 1_800_000_000_000
        try:
            with tempfile.TemporaryDirectory() as td:
                db = Path(td) / 'c05.sqlite3'
                log_p = Path(td) / 'c05_worker.log'
                logger = log_mod.C05Logger(log_p, stream=False)
                app = rt.C05Runtime(db)
                w = wk.C05WorkerLoop(app, webhook_url=url, webhook_secret='sec-rc6', agent_id='agent-jackal', logger=logger)
                try:
                    # 1. Six simultaneously overdue MONITOR_ONLY plans (reproduces exact 17:24:08 IST burst!)
                    mon_specs = [
                        ('aave1', 'AAVEUSDT', 94.0),
                        ('trump1', 'TRUMPUSDT', 0.76),
                        ('wlfi1', 'WLFIUSDT', 0.0068),
                        ('aave2', 'AAVEUSDT', 94.0),
                        ('mon1', 'MONUSDT', 0.0089),
                        ('pepe1', '1000PEPEUSDT', 0.0039),
                    ]
                    plans = [
                        _make_plan(
                            bundle_id='b-mon6', opp_id=oid, symbol=sym, dec_ms=dec,
                            disposition='monitor_only', direction='long',
                            rlo=px * 0.99, rhi=px * 1.01, limit_price=px,
                            stop_level=px * 0.95, inv_level=px * 0.95, target_levels=(px * 1.08,),
                            max_chase=px * 1.04, notional=5000.0, risk_usd=0.0,
                            reassess_offset_ms=10_000, adaptive_cooldown_ms=1_800_000,
                        )
                        for oid, sym, px in mon_specs
                    ]
                    pids = _commit_plans(app, plans, bundle_id='b-mon6', ts_ms=dec)['plan_ids']
                    t_burst = dec + 30_000
                    for _oid, sym, px in mon_specs:
                        app.hub.ingest_tick(sym, last=px, bid=px * 0.999, ask=px * 1.001, observation_ms=t_burst, available_ms=t_burst)

                    # Single tick generates 6 eligible requests -> MUST fire EXACTLY ONE coalesced webhook POST!
                    r_burst = w.run_once(now_ms=t_burst)
                    wait_for_webhook_idle(w)
                    pend6 = app.store.list_host_requests(statuses=('pending',))
                    self.assertEqual(len(pend6), 6)
                    self.assertEqual(len(received), 1)
                    qs = received[0]['data']['queue_summary']
                    self.assertEqual(qs['pending_count'], 6)
                    self.assertTrue(qs['coalesced'])
                    self.assertEqual(len(qs['request_ids']), 6)

                    # 2. Drain all 6 with mixed `continue` scheduling styles (bare fallback, explicit delta, material-change-only)
                    for idx_r, rq in enumerate(pend6):
                        cl = app.store.claim_host_request(rq['request_id'], claimant='jackal-c05-shared', ts_ms=t_burst + 1000 + idx_r * 100)
                        if idx_r == 0:
                            resp = {'action': 'continue', 'reason': 'bare fallback'}
                        elif idx_r == 1:
                            resp = {'action': 'continue', 'reason': 'recheck 45m', 'next_reassessment_in_ms': 2_700_000}
                        elif idx_r == 2:
                            resp = {'action': 'continue', 'reason': 'material only', 'reassess_on_material_change_only': True}
                        else:
                            resp = {'action': 'continue', 'reason': 'recheck ts', 'next_reassessment_ts': t_burst + 3_600_000}
                        sub = w.submit_host_response(
                            rq['request_id'], resp, expected_claim_epoch=cl['claim_epoch'], now_ms=t_burst + 2000 + idx_r * 100,
                        )
                        self.assertTrue(sub['applied'])

                    # 3. Cheap empty-queue exit on poll-requests CLI!
                    poll_empty = _run_cli(['poll-requests', '--db', str(db), '--status', 'pending'])
                    self.assertEqual(poll_empty['count'], 0)
                    self.assertTrue(poll_empty['queue_empty'])
                    self.assertEqual(poll_empty['action_hint'], 'no_pending_work_exit_immediately')

                    # 4. Run 10 subsequent 2-second ticks -> ZERO new consultations and ZERO repeated MONITOR_ONLY_WAKE log spam!
                    for k in range(1, 11):
                        tk_ms = t_burst + 5000 + k * 2000
                        for _oid, sym, px in mon_specs:
                            app.hub.ingest_tick(sym, last=px, bid=px * 0.999, ask=px * 1.001, observation_ms=tk_ms, available_ms=tk_ms)
                        r_k = w.run_once(now_ms=tk_ms)
                        self.assertEqual(len(r_k['dispatched_wakes']), 0)
                    self.assertEqual(len(app.store.list_host_requests(statuses=('pending',))), 0)
                    logger.flush()
                    log_events = [json.loads(line) for line in log_p.read_text(encoding='utf-8').splitlines() if line.strip()]
                    t1_mon_logs = [e for e in log_events if e.get('event') == 'tier1_transition' and e.get('action') == 'MONITOR_ONLY_WAKE']
                    # Exactly 6 (one initial edge per plan across 11 ticks, NOT 66!)
                    self.assertEqual(len(t1_mon_logs), 6)

                    # 5. Active consultation (`claimed`) suppresses lower-priority nudges, while P0 escalates immediately!
                    # Advance past the 30-min adaptive cooldown on pids[0]/pids[1] so new authored wakes are eligible
                    t_act = t_burst + 1_900_000
                    p_open = _make_plan(
                        bundle_id='b-p0', opp_id='wld_p0', symbol='WLDUSDT', dec_ms=t_act - 10_000,
                        direction='short', order_type='market', rlo=0.263, rhi=0.265, limit_price=0.264,
                        stop_level=0.269, inv_level=0.269, target_levels=(0.245,), max_chase=0.258,
                        notional=10_000.0, risk_usd=220.0,
                    )
                    pid_open = _commit_plans(app, [p_open], bundle_id='b-p0', ts_ms=t_act - 10_000)['plan_ids'][0]
                    for _oid, sym, px in mon_specs:
                        app.hub.ingest_tick(sym, last=px, bid=px * 0.999, ask=px * 1.001, observation_ms=t_act, available_ms=t_act)
                    app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641, observation_ms=t_act, available_ms=t_act)
                    w.run_once(now_ms=t_act)
                    self.assertEqual(app.store.get_plan(pid_open)['state'], 'SIM_POSITION_OPEN')
                    # Clear any wake requests generated during recovery/cooldown expiry before testing claim suppression
                    for rq_old in app.store.list_host_requests(statuses=('pending',)):
                        cl_old = app.store.claim_host_request(rq_old['request_id'], claimant='jackal-c05-shared', ts_ms=t_act + 100)
                        if cl_old:
                            w.submit_host_response(rq_old['request_id'], {'action': 'continue', 'reason': 'clear', 'next_reassessment_in_ms': 3_600_000}, expected_claim_epoch=cl_old['claim_epoch'], now_ms=t_act + 200)
                    wait_for_webhook_idle(w)
                    wh_base = len(received)

                    # Enqueue a P2 request (fresh plan), claim it (Thread 3 actively processing!)
                    p_p2a = _make_plan(bundle_id='b-p2a', opp_id='sol_p2a', symbol='SOLUSDT', dec_ms=t_act, disposition='monitor_only', direction='long', rlo=140.0, rhi=142.0, limit_price=141.0, stop_level=135.0, inv_level=135.0, target_levels=(155.0,), max_chase=148.0, risk_usd=0.0)
                    p_p2b = _make_plan(bundle_id='b-p2a', opp_id='sui_p2b', symbol='SUIUSDT', dec_ms=t_act, disposition='monitor_only', direction='long', rlo=2.0, rhi=2.1, limit_price=2.05, stop_level=1.9, inv_level=1.9, target_levels=(2.4,), max_chase=2.2, risk_usd=0.0)
                    pid_p2a, pid_p2b = _commit_plans(app, [p_p2a, p_p2b], bundle_id='b-p2a', ts_ms=t_act)['plan_ids']
                    app.hub.ingest_tick('SOLUSDT', last=141.0, bid=140.9, ask=141.1, observation_ms=t_act + 1000, available_ms=t_act + 1000)
                    app.hub.ingest_tick('SUIUSDT', last=2.05, bid=2.049, ask=2.051, observation_ms=t_act + 1000, available_ms=t_act + 1000)
                    e_p2_a = w.enqueue_tier3_for_host(pid_p2a, reason='authored_wake_expr', episode_key='act_p2_a', now_ms=t_act + 1000)
                    self.assertEqual(e_p2_a['status'], 'enqueued')
                    wait_for_webhook_idle(w)
                    wh_after_p2a = len(received)
                    self.assertEqual(wh_after_p2a, wh_base + 1)
                    cl_p2a = app.store.claim_host_request(e_p2_a['request_id'], claimant='jackal-c05-shared', ts_ms=t_act + 1200)
                    # Another P2 arrives while P2 is claimed -> COALESCED (no redundant webhook!)
                    e_p2_b = w.enqueue_tier3_for_host(pid_p2b, reason='authored_wake_expr', episode_key='act_p2_b', now_ms=t_act + 1500)
                    self.assertEqual(e_p2_b['status'], 'enqueued')
                    wait_for_webhook_idle(w)
                    self.assertEqual(len(received), wh_after_p2a)
                    # Now a P0 open-position urgent wake arrives while P2 is claimed -> P0 ESCALATES IMMEDIATELY!
                    e_p0 = w.enqueue_tier3_for_host(pid_open, reason='authored_wake_expr', episode_key='urgent_p0', now_ms=t_act + 2000)
                    self.assertEqual(e_p0['status'], 'enqueued')
                    wait_for_webhook_idle(w)
                    self.assertEqual(len(received), wh_after_p2a + 1)
                    self.assertEqual(received[-1]['data']['priority'], 'P0')

                    # 6. Boundary arrival: P2a completes AND P0 completes, while P2b is STILL pending -> boundary recovery nudges!
                    w.submit_host_response(e_p2_a['request_id'], {'action': 'continue', 'reason': 'ok'}, expected_claim_epoch=cl_p2a['claim_epoch'], now_ms=t_act + 3000)
                    cl_p0 = app.store.claim_host_request(e_p0['request_id'], claimant='jackal-c05-shared', ts_ms=t_act + 3100)
                    w.submit_host_response(e_p0['request_id'], {'action': 'continue', 'reason': 'ok'}, expected_claim_epoch=cl_p0['claim_epoch'], now_ms=t_act + 3200)
                    wh_before_boundary = len(received)
                    rec_b = w.reconcile_webhook_notifications(now_ms=t_act + 3500)
                    wait_for_webhook_idle(w)
                    self.assertTrue(rec_b['dispatched'])
                    self.assertTrue(rec_b['boundary_recovery'])
                    self.assertEqual(len(received), wh_before_boundary + 1)
                    # Clean up P2b
                    cl_p2b = app.store.claim_host_request(e_p2_b['request_id'], claimant='jackal-c05-shared', ts_ms=t_act + 3600)
                    w.submit_host_response(e_p2_b['request_id'], {'action': 'continue', 'reason': 'ok'}, expected_claim_epoch=cl_p2b['claim_epoch'], now_ms=t_act + 3700)

                    # 7. HTTP 503 failure -> backoff -> automatic recovery when host returns 202!
                    t_fail = t_act + 100_000
                    mode['status'] = 503
                    app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641, observation_ms=t_fail, available_ms=t_fail)
                    e_503 = w.enqueue_tier3_for_host(pid_open, reason='authored_wake_expr', episode_key='fail_503_ep', now_ms=t_fail)
                    wait_for_webhook_idle(w)
                    nst_503 = app.store.get_webhook_notification_state()
                    self.assertEqual(nst_503['consecutive_failures'], 1)
                    self.assertEqual(nst_503['last_http_status'], 503)
                    # During backoff (5s later), reconcile does NOT hammer 503
                    self.assertEqual(w.reconcile_webhook_notifications(now_ms=t_fail + 5_000)['action'], 'retry_backoff')
                    # Host returns 401 -> slower 60s auth backoff
                    mode['status'] = 401
                    w.reconcile_webhook_notifications(now_ms=t_fail + 20_000)
                    wait_for_webhook_idle(w)
                    nst_401 = app.store.get_webhook_notification_state()
                    self.assertEqual(nst_401['last_http_status'], 401)
                    self.assertGreaterEqual(nst_401['next_retry_ms'], t_fail + 20_000 + 60_000)
                    # Worker restart + host recovers to 202 -> stranded pending request is delivered cleanly!
                    w.close()
                    mode['status'] = 202
                    wh_before_restart = len(received)
                    app2 = rt.C05Runtime(db)
                    w2 = wk.C05WorkerLoop(app2, webhook_url=url, webhook_secret='sec-rc6', agent_id='agent-jackal')
                    try:
                        rec_r = w2.reconcile_webhook_notifications(now_ms=nst_401['next_retry_ms'] + 1000)
                        wait_for_webhook_idle(w2)
                        self.assertTrue(rec_r['dispatched'])
                        self.assertEqual(len(received), wh_before_restart + 1)
                        self.assertEqual(app2.store.get_webhook_notification_state()['consecutive_failures'], 0)
                    finally:
                        w2.close()
                finally:
                    w.close()
                    logger.close()
        finally:
            srv.shutdown()
            srv.server_close()

    # ------------------------------------------------------------------
    # WP5 & WP6: Acquisition efficiency (@markPrice@1s vs REST tick loop,
    #   idle open-pos L2 cadence, budget warning dedup, market_cache gap reuse,
    #   live wall-clock propagation, and honest status reporting)
    # ------------------------------------------------------------------
    def test_wp5_wp6_acquisition_efficiency_l2_cadence_budget_logging_and_status(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            log_p = Path(td) / 'c05_worker.log'
            mc_p = Path(td) / 'market_cache_v2.sqlite'
            nl_p = Path(td) / 'c05_native_ledger.json'
            logger = log_mod.C05Logger(log_p, stream=False)
            sim_now = [dec + 1000]
            stub = _StubNativeClient(prices={
                'WLDUSDT': 0.264, 'BTCUSDT': 88000.0, 'ETHUSDT': 3000.0,
                'AAVEUSDT': 94.0, 'TRUMPUSDT': 0.76, 'MONUSDT': 0.0089,
            }, clock_fn=lambda: sim_now[0])
            app = rt.C05Runtime(db, native_client=stub, market_cache_path=mc_p)
            w = wk.C05WorkerLoop(app, enable_public_network=True, enable_ws=False, l2_refresh_interval_s=10.0, logger=logger, agent_id='agent-rc6-patch')
            try:
                # Open WLDUSDT short (far from stop 0.269 -> 189 bps away, NO explicit L2 metric!) + 3 MONITOR_ONLY plans
                p_wld = _make_plan(
                    bundle_id='b-acq', opp_id='wld_open', symbol='WLDUSDT', dec_ms=dec,
                    direction='short', order_type='market', rlo=0.263, rhi=0.265, limit_price=0.264,
                    stop_level=0.269, inv_level=0.269, target_levels=(0.245,), max_chase=0.258,
                    notional=10_000.0, risk_usd=220.0,
                )
                mons = [
                    _make_plan(bundle_id='b-acq', opp_id=f'm_{s}', symbol=s, dec_ms=dec, disposition='monitor_only',
                               direction='long', rlo=px * 0.99, rhi=px * 1.01, limit_price=px, stop_level=px * 0.95,
                               inv_level=px * 0.95, target_levels=(px * 1.08,), max_chase=px * 1.04, risk_usd=0.0)
                    for s, px in (('AAVEUSDT', 94.0), ('TRUMPUSDT', 0.76), ('MONUSDT', 0.0089))
                ]
                pid_wld = _commit_plans(app, [p_wld, *mons], bundle_id='b-acq', ts_ms=dec)['plan_ids'][0]

                # Seed initial REST ticks on tick 1 -> opens WLDUSDT position
                app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641, observation_ms=dec + 1000, available_ms=dec + 1000)
                for s, px in (('BTCUSDT', 88000.0), ('ETHUSDT', 3000.0), ('AAVEUSDT', 94.0), ('TRUMPUSDT', 0.76), ('MONUSDT', 0.0089)):
                    app.hub.ingest_tick(s, last=px, bid=px * 0.999, ask=px * 1.001, observation_ms=dec + 1000, available_ms=dec + 1000)
                w.run_once(now_ms=dec + 1000)
                self.assertEqual(app.store.get_plan(pid_wld)['state'], 'SIM_POSITION_OPEN')
                stub.calls.clear()

                # Simulate 10 ticks (2 seconds apart = 20s) where WS @bookTicker streams WLDUSDT and
                # @markPrice@1s streams BTC/ETH/AAVE/TRUMP/MON (exact live RC6 topology!)
                ws = wk.BinanceBookTickerWS(
                    app.hub,
                    lambda: app.hub.book_ticker_symbols(app.store),
                    mark_price_symbols_fn=lambda: app.hub.mark_price_symbols(app.store),
                )
                for i in range(1, 11):
                    ti = dec + 1000 + i * 2000
                    sim_now[0] = ti
                    ws.process_frame(json.dumps({
                        'stream': 'wldusdt@bookTicker',
                        'data': {'e': 'bookTicker', 'E': ti - 50, 's': 'WLDUSDT', 'b': '0.2639', 'a': '0.2641'},
                    }), avail_ms=ti)
                    for s, px in (('BTCUSDT', 88000.0), ('ETHUSDT', 3000.0), ('AAVEUSDT', 94.0), ('TRUMPUSDT', 0.76), ('MONUSDT', 0.0089)):
                        ws.process_frame(json.dumps({
                            'stream': f'{s.lower()}@markPrice@1s',
                            'data': {'e': 'markPriceUpdate', 'E': ti - 50, 's': s, 'p': str(px), 'i': str(px), 'r': '0.0001', 'T': ti + 3_600_000},
                        }), avail_ms=ti)
                    w.run_once(now_ms=ti)

                # ZERO redundant REST bookTicker calls (previously ~70+ calls in 20s!)
                bt_calls = [c for c in stub.calls if c['path'] == '/fapi/v1/ticker/bookTicker']
                self.assertEqual(len(bt_calls), 0)
                # At most 1 initial normal-priority L2 call during the 20s idle open-position window
                # (180s idle cadence, NOT 10s critical/emergency loop!)
                l2_calls = [c for c in stub.calls if c['path'] == '/fapi/v1/depth']
                self.assertEqual(len(l2_calls), 1)
                self.assertEqual(l2_calls[0]['priority'], 'normal')
                # ZERO emergency calls!
                self.assertEqual(len([c for c in stub.calls if c['priority'] == 'emergency']), 0)

                # When WLDUSDT actually hits stop (0.2695) after initial L2 ages > 15s,
                # Tier 1 fetches L2 ONCE on demand at critical priority!
                stub.calls.clear()
                t_stop = dec + 40_000
                sim_now[0] = t_stop
                app.hub.ingest_tick('WLDUSDT', last=0.2695, bid=0.2694, ask=0.2696, observation_ms=t_stop, available_ms=t_stop)
                r_stop = w.run_once(now_ms=t_stop)
                self.assertTrue(any(a.get('action') == 'stop_exit' for a in r_stop['tier1_actions']))
                exit_l2 = [c for c in stub.calls if c['path'] == '/fapi/v1/depth' and c['params']['symbol'] == 'WLDUSDT']
                self.assertEqual(len(exit_l2), 1)
                self.assertEqual(exit_l2[0]['priority'], 'critical')

                # Verify market_cache_v2 reuse in fetch_gap_bars avoids native REST /fapi/v1/klines!
                gap_start = (dec // 900_000) * 900_000
                gap_bars_seed = [
                    {'t': gap_start + i * 900_000, 'ct': gap_start + (i + 1) * 900_000 - 1,
                     'o': 0.264, 'h': 0.265, 'l': 0.263, 'c': 0.264, 'v': 100.0, 'qv': 26.4, 'tb': 50.0, 'tq': 13.2, 'tc': 10, 'source': 'native'}
                    for i in range(4)
                ]
                mc_mod.MarketCache(mc_p).upsert_klines('WLDUSDT', '15m', gap_bars_seed)
                stub.calls.clear()
                gb = app.hub.fetch_gap_bars(['WLDUSDT'], last_seen_ms=gap_start, now_ms=gap_start + 4 * 900_000, lane='15m')
                self.assertEqual(len(gb['WLDUSDT']), 4)
                self.assertEqual(len([c for c in stub.calls if c['path'] == '/fapi/v1/klines']), 0)

                # Verify acquisition_budget_degraded logs on state transitions, NOT every 1.5s tick!
                real_client = acq.public_client(
                    max_attempts=None, weight_cap=600, ledger_path=nl_p, run_id='c05-test-deg',
                    rolling_attempt_window_s=3600.0, max_attempts_per_window=5,
                    daily_max_attempts=20, critical_reserve_per_window=1,
                    critical_reserve_daily=4, emergency_max_per_window=2,
                )
                # Fill 4 normal attempts (normal_remaining = 0 -> degraded!)
                now_s = time.time()
                raw_nl = json.loads(nl_p.read_text(encoding='utf-8'))
                raw_nl['attempt_timestamps'] = [now_s - 10, now_s - 8, now_s - 6, now_s - 4]
                nl_p.write_text(json.dumps(raw_nl), encoding='utf-8')
                app.hub.native_client = real_client
                for j in range(5):
                    w.run_once(now_ms=t_stop + 5_000 + j * 2_000)
                logger.flush()
                evs = [json.loads(line) for line in log_p.read_text(encoding='utf-8').splitlines() if line.strip()]
                deg_logs = [e for e in evs if e.get('event') == 'acquisition_budget_degraded']
                # Exactly 1 transition log across 5 ticks (NOT 5!)
                self.assertEqual(len(deg_logs), 1)
                self.assertTrue(deg_logs[0]['transition'])

                # Verify `c05_worker.py status` without --bandwidth-ledger honestly reports unavailable accounting,
                # AND auto-discovers <db_dir>/bandwidth_ledger.sqlite3 when present!
                st_unavail = _run_cli(['status', '--db', str(db)])
                self.assertFalse(st_unavail['bandwidth_24h']['accounting_available'])
                self.assertEqual(st_unavail['bandwidth_24h']['accounting_status'], 'unavailable_no_bandwidth_ledger')
                self.assertTrue(st_unavail['native_rest_budget']['accounting_available'])
                self.assertEqual(st_unavail['native_rest_budget']['used_in_window'], 4)
                self.assertFalse(st_unavail['budget_24h']['host_telemetry_available'])
                self.assertIsNone(st_unavail['budget_24h']['measured_tokens_24h'])
                self.assertIsNone(st_unavail['budget_24h']['measured_usd_24h'])

                # Create bandwidth_ledger.sqlite3 next to c05.sqlite3 -> status auto-discovers it!
                bw_p = Path(td) / 'bandwidth_ledger.sqlite3'
                bw = se.DailyBandwidthLedger(bw_p)
                bw.record_bytes('native', 12345, ts_ms=int(time.time() * 1000), bytes_basis='measured', note='c05_rest_tick_poll', transport='rest')
                st_auto = _run_cli(['status', '--db', str(db)])
                self.assertTrue(st_auto['bandwidth_24h']['accounting_available'])
                self.assertEqual(st_auto['bandwidth_24h']['accounting_status'], 'measured_ledger')
                self.assertGreaterEqual(st_auto['bandwidth_24h']['native_rx_bytes'], 12345)
            finally:
                w.close()
                logger.close()

    def test_wp5_live_clock_evidence_freshness_no_ws_race(self):
        """Verify live-mode evidence_freshness(now_ms=None) never races behind concurrent WS frames."""
        hub = rt.SharedEvidenceHub()
        ws = wk.BinanceBookTickerWS(hub, lambda: ['WLDUSDT'])
        stop = threading.Event()

        def _spam_ws():
            while not stop.is_set():
                now_m = int(time.time() * 1000)
                ws.process_frame(json.dumps({
                    'stream': 'wldusdt@bookTicker',
                    'data': {'e': 'bookTicker', 'E': now_m - 10, 's': 'WLDUSDT', 'b': '0.2639', 'a': '0.2641'},
                }))
                time.sleep(0.002)

        th = threading.Thread(target=_spam_ws, daemon=True)
        th.start()
        try:
            time.sleep(0.03)
            for _ in range(50):
                fe = hub.evaluate_freshness_eligibility('WLDUSDT', now_ms=None, decision_ms=None)
                self.assertTrue(fe['ok'], fe)
                self.assertFalse(fe['freshness']['tick']['received_after_decision'])
                self.assertFalse(fe['freshness']['tick']['clock_inconsistent'])
        finally:
            stop.set()
            th.join(timeout=2.0)

    # ------------------------------------------------------------------
    # D1: Preserve worker ownership of consultation deadline expiration,
    #     protective fallbacks, and episode backoff across poll/claim CLI
    # ------------------------------------------------------------------
    def test_d1_poll_and_claim_preserve_worker_expiration_fallback_and_episode_backoff(self):
        now_live = int(time.time() * 1000)
        dec = now_live - 600_000  # 10 minutes ago so a 300s consultation deadline is already expired at real wall clock
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            app = rt.C05Runtime(db)
            w = wk.C05WorkerLoop(app, agent_id='agent-rc6-d1')
            try:
                p_open = _make_plan(
                    bundle_id='b-d1', opp_id='wld_d1', symbol='WLDUSDT', dec_ms=dec,
                    direction='short', order_type='market',
                    rlo=0.263, rhi=0.265, limit_price=0.264, stop_level=0.269, inv_level=0.269,
                    target_levels=(0.245,), max_chase=0.258, notional=10_000.0, risk_usd=220.0,
                )
                p_term = _make_plan(
                    bundle_id='b-d1', opp_id='sol_d1', symbol='SOLUSDT', dec_ms=dec,
                    direction='long', disposition='monitor_only',
                    rlo=140.0, rhi=142.0, limit_price=141.0, stop_level=135.0, inv_level=135.0,
                    target_levels=(155.0,), max_chase=148.0, risk_usd=0.0,
                )
                pid_open, pid_term = _commit_plans(app, [p_open, p_term], bundle_id='b-d1', ts_ms=dec)['plan_ids']
                # Open WLDUSDT simulated short at 0.264 (stop=0.269)
                app.hub.ingest_tick('WLDUSDT', last=0.264, bid=0.2639, ask=0.2641, observation_ms=dec + 1000, available_ms=dec + 1000)
                w.run_once(now_ms=dec + 1000)
                self.assertEqual(app.store.get_plan(pid_open)['state'], 'SIM_POSITION_OPEN')
                self.assertAlmostEqual(app.store.get_open_position(pid_open)['stop_level'], 0.269, places=6)

                # Enqueue open-position request at dec + 2000 (deadline = dec + 302_000 < now_live!)
                enq_exp = w.enqueue_tier3_for_host(
                    pid_open, reason='reassessment_deadline_reached', episode_key='d1_exp_ep', now_ms=dec + 2000,
                )
                self.assertEqual(enq_exp['status'], 'enqueued')
                exp_rid = enq_exp['request_id']

                # Also enqueue a non-expired request on SOLUSDT, then cancel SOLUSDT (non-expiration obsolete)
                app.hub.ingest_tick('SOLUSDT', last=141.0, bid=140.9, ask=141.1, observation_ms=now_live - 1000, available_ms=now_live - 1000)
                enq_obs = w.enqueue_tier3_for_host(
                    pid_term, reason='monitor_only_reassessment_due', episode_key='d1_obs_ep', now_ms=now_live - 500,
                )
                self.assertEqual(enq_obs['status'], 'enqueued')
                # Force a stale plan_revision mismatch (without calling transition_plan which auto-cancels)
                app.store.revise_plan_in_place(
                    pid_term, expected_revision=1, updates={'hypothesis': 'rev2'}, reason='d1_rev_bump', ts_ms=now_live - 200,
                )

                # 1. CLI poll-requests must NOT return the expired request AND must NOT mark it terminal 'expired',
                #    while still cancelling the non-expiration revision-mismatched obsolete row!
                poll_out = _run_cli(['poll-requests', '--db', str(db), '--status', 'pending'])
                self.assertEqual(poll_out['count'], 0)
                self.assertTrue(poll_out['queue_empty'])
                self.assertEqual(poll_out['action_hint'], 'no_pending_work_exit_immediately')
                self.assertEqual(poll_out['expired_awaiting_worker_count'], 1)
                self.assertEqual(poll_out['reconciled_obsolete_count'], 1)
                self.assertEqual(app.store.get_host_request(enq_obs['request_id'])['status'], 'cancelled_obsolete')
                # Critical D1 assertion: expired row remains 'pending' for worker ownership!
                self.assertEqual(app.store.get_host_request(exp_rid)['status'], 'pending')

                # 2. CLI claim-request on the expired row must refuse claim WITHOUT marking it terminal 'expired'!
                claim_out = _run_cli(['claim-request', '--db', str(db), '--request-id', exp_rid, '--claimant', 'jackal-c05-shared'])
                self.assertFalse(claim_out['claimed'])
                self.assertIsNone(claim_out['request'])
                self.assertEqual(app.store.get_host_request(exp_rid)['status'], 'pending')

                # 3. Running worker owns expiration -> expires request, runs protective fallback, releases unbilled budget, records backoff!
                app.hub.ingest_tick('WLDUSDT', last=0.258, bid=0.2579, ask=0.2581, observation_ms=now_live + 1000, available_ms=now_live + 1000)
                r_wk = w.run_once(now_ms=now_live + 1000)
                self.assertEqual(app.store.get_host_request(exp_rid)['status'], 'expired')
                self.assertEqual(len(r_wk['expired_fallbacks']), 1)
                self.assertEqual(r_wk['expired_fallbacks'][0]['request_id'], exp_rid)
                self.assertEqual(r_wk['expired_fallbacks'][0]['fallback']['action'], 'tighten_to_breakeven')
                pos_after = app.store.get_open_position(pid_open)
                self.assertAlmostEqual(pos_after['stop_level'], pos_after['entry_avg_price'], places=6)
                self.assertLess(pos_after['stop_level'], 0.269)
                # Episode backoff recorded for the expired episode!
                thr, why = app.tier3.should_throttle_wake(
                    app.store.get_plan(pid_open), episode_key='d1_exp_ep', price=0.258,
                    now_ms=now_live + 5_000, reason='reassessment_deadline_reached',
                )
                self.assertTrue(thr)
                self.assertEqual(why, 'episode_failure_backoff:expired')
                # Unbilled budget released (0 billed calls)
                self.assertEqual(app.store.budget_summary_24h(now_ms=now_live + 5_000)['calls_24h'], 0)
            finally:
                w.close()

    # ------------------------------------------------------------------
    # D2: Independent BBO market-age validation when require_bbo=True
    # ------------------------------------------------------------------
    def test_d2_require_bbo_enforces_independent_bbo_market_age_validation(self):
        t0 = 1_800_000_000_000
        hub = rt.SharedEvidenceHub()
        # 1. Ingest genuine BBO at t0
        hub.ingest_tick(
            'WLDUSDT', last=0.264, bid=0.2639, ask=0.2641,
            observation_ms=t0, available_ms=t0,
            source_lineage={'source': 'binance_fapi_rest', 'path': '/fapi/v1/ticker/bookTicker'},
        )
        # 2. 10 minutes later (t1 = t0 + 600_000), a fresh @markPrice@1s frame advances top-level tick timestamps
        #    while preserving bbo_observation_ms = t0 untouched (RC6-V06 + WP5)!
        t1 = t0 + 600_000
        hub.ingest_tick(
            'WLDUSDT', last=0.265, mark=0.265, index=0.2651,
            observation_ms=t1, available_ms=t1,
            source_lineage={'source': 'binance_fapi_ws_markPrice'},
            mark_index_only=True,
        )
        # Top-level tick is fresh (require_bbo=False -> ok=True)
        fe_no_bbo = hub.evaluate_freshness_eligibility(
            'WLDUSDT', now_ms=t1, decision_ms=t1, max_tick_age_ms=300_000, require_bbo=False,
        )
        self.assertTrue(fe_no_bbo['ok'])

        # With require_bbo=True, stale 600s BBO (> 300s max_tick_age_ms) MUST fail with exact tick.bbo provenance!
        fe_req_bbo = hub.evaluate_freshness_eligibility(
            'WLDUSDT', now_ms=t1, decision_ms=t1, max_tick_age_ms=300_000, require_bbo=True,
        )
        self.assertFalse(fe_req_bbo['ok'])
        self.assertEqual(len(fe_req_bbo['failure_components']), 1)
        fc = fe_req_bbo['failure_components'][0]
        self.assertEqual(fc['component'], 'tick.bbo')
        self.assertEqual(fc['reason'], 'stale_market_age')
        self.assertEqual(fc['market_age_ms'], 600_000)
        self.assertEqual(fc['required_max_age_ms'], 300_000)
        self.assertEqual(fc['observation_end_ms'], t0)

        # Explicit tighter max_bbo_age_ms=10_000 rejects 20s-old BBO and passes 5s-old BBO
        hub.ingest_tick(
            'WLDUSDT', last=0.265, bid=0.2649, ask=0.2651,
            observation_ms=t1, available_ms=t1,
            source_lineage={'source': 'binance_fapi_ws', 'stream': 'wldusdt@bookTicker'},
        )
        fe_tight_fail = hub.evaluate_freshness_eligibility(
            'WLDUSDT', now_ms=t1 + 20_000, decision_ms=t1 + 20_000,
            max_tick_age_ms=300_000, require_bbo=True, max_bbo_age_ms=10_000,
        )
        self.assertFalse(fe_tight_fail['ok'])
        self.assertEqual(fe_tight_fail['failure_components'][0]['component'], 'tick.bbo')
        self.assertEqual(fe_tight_fail['failure_components'][0]['reason'], 'stale_market_age')
        self.assertEqual(fe_tight_fail['failure_components'][0]['required_max_age_ms'], 10_000)

        fe_tight_ok = hub.evaluate_freshness_eligibility(
            'WLDUSDT', now_ms=t1 + 5_000, decision_ms=t1 + 5_000,
            max_tick_age_ms=300_000, require_bbo=True, max_bbo_age_ms=10_000,
        )
        self.assertTrue(fe_tight_ok['ok'])


if __name__ == '__main__':
    unittest.main()
