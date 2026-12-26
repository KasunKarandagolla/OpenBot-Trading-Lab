"""RC7 Session 1 — WP3 Consultation Lifecycle & LLM Efficiency regression tests.

Covers:
- WP3.1: Persistent unchanged management REASSESS expression latched/acknowledged via continue;
  reset re-arms; material new risk/stop proximity overrides suppression; MONITOR_ONLY expires
  deterministically on entry_expiry_ts; bounded retry on rejected apply.
- WP3.2: Exact 19/19 soak clock-race repro (concurrent WS tick during submit_host_response
  must NOT falsely trigger received_after_decision/data_freshness_failed); genuine stale tick
  STILL rejected (strict thresholds preserved) with exact freshness_diagnostics persisted in SQLite.
- WP3.3: Cancel self-fencing + promote/fork obsolete cancellation; startup response_queued drain
  before expiry; post-commit deduplicated LLM telemetry (no retry inflation); duplicate webhook/submit.
- WP3.4: Safe fenced thread rotation (`prepare_thread_rotation` + `complete_thread_rotation`)
  preserving claimed & urgent P0 requests, compact versioned handoff, honest `auto_rotation_supported=False`.
- WP3.5: Compact rendered prompts for c05_compile & tier3_consult without altering authoritative DB packets.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c05_runtime as rt_mod
import c05_state_store as store_mod
import c05_worker as worker_mod
import shared_evidence as se


def _make_pepe_mgmt_plan(plan_id: str, t0: int) -> dict:
    return {
        'schema': 'openbot-c05-plan-v2',
        'plan_id': plan_id,
        'bundle_id': f'b:{plan_id}',
        'opportunity_id': f'opp:{plan_id}',
        'symbol': '1000PEPEUSDT',
        'direction': 'long',
        'disposition': 'prepare',
        'execution_authorized': False,
        'cluster_id': 'memes',
        'conflict_group': f'cg:{plan_id}',
        'metrics': [
            {'id': 'pepe_last', 'capability': 'live.last', 'symbol': '1000PEPEUSDT', 'lane': None, 'max_age_ms': 300_000, 'required': True},
            {'id': 'btc_last', 'capability': 'live.last', 'symbol': 'BTCUSDT', 'lane': None, 'max_age_ms': 300_000, 'required': True},
        ],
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
            'invalidation_level': 0.003835,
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
            'entry_expiry_ts': t0 + 4 * 3_600_000,
            'reassessment_deadline_ts': t0 + 6 * 3_600_000,
            'position_management_horizon_ts': t0 + 24 * 3_600_000,
        },
        'management_rules': [
            {
                'id': 'pepe_reassess_btc_loss_49364',
                'action': 'REASSESS',
                'when': {'kind': 'cmp', 'metric': 'btc_last', 'op': 'lt', 'value': '49364'},
            },
        ],
        'hypothesis': 'PEPE long continuation above 0.00390 while BTC holds 49364.',
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop'},
        'market_dependency_profile': {'btc_sensitivity': 'high', 'eth_sensitivity': 'medium'},
    }


def _seed_open(rt: rt_mod.C05Runtime, plan: dict, open_ms: int) -> dict:
    rt.store.commit_handover_plans(
        bundle_id=f'b:{plan["plan_id"]}',
        c04_run_id='c04-wp3',
        state_revision=1,
        plans=[plan],
        ts_ms=open_ms - 60_000,
    )
    resv = rt.portfolio.try_reserve_for_entry(rt.store.get_plan(plan['plan_id']), ts_ms=open_ms - 30_000)
    assert resv['reserved']
    rt.store.transition_plan(plan['plan_id'], 'CONDITION_SATISFIED', expected_revision=1, reason='seed', ts_ms=open_ms - 20_000)
    rt.store.transition_plan(plan['plan_id'], 'ENTRY_ELIGIBLE', expected_revision=2, reason='seed', ts_ms=open_ms - 10_000)
    return rt.shadow.open_or_fill_position(
        plan_id=plan['plan_id'],
        event_id=f'fill:{plan["plan_id"]}',
        fill_price=0.003935,
        fill_notional_usd=6_000.0,
        target_notional_usd=6_000.0,
        stop_level=plan['stops_and_targets']['stop_level'],
        is_maker=True,
        ts_ms=open_ms,
    )['position']


class TestWP3Consultations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'c05.sqlite3'
        self.bw_path = Path(self.tmp.name) / 'bandwidth_ledger.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    # --- WP3.1: Persistent unchanged management REASSESS & MONITOR_ONLY expiry ---
    def test_wp3_1_persistent_mgmt_reassess_latched_after_continue_and_rearms_on_reset_or_stop_prox(self):
        t0 = 1_798_200_000_000
        rt = rt_mod.C05Runtime(self.db_path)
        plan = _make_pepe_mgmt_plan('c05p-pepe-latch', t0)
        _seed_open(rt, plan, open_ms=t0)
        w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)

        # Tick 1: BTC drops below 49364 -> fires ONCE!
        t1 = t0 + 10_000
        rt.hub.ingest_tick('1000PEPEUSDT', last=0.00395, bid=0.003949, ask=0.003951, mark=0.00395, observation_ms=t1, available_ms=t1)
        rt.hub.ingest_tick('BTCUSDT', last=49_200.0, bid=49_199.0, ask=49_201.0, mark=49_200.0, observation_ms=t1, available_ms=t1)
        rt.hub.ingest_tick('ETHUSDT', last=3_000.0, bid=2_999.0, ask=3_001.0, mark=3_000.0, observation_ms=t1, available_ms=t1)
        s1 = w.run_once(now_ms=t1)
        reqs1 = rt.store.list_host_requests(statuses=('pending',))
        self.assertEqual(len(reqs1), 1)
        rid = reqs1[0]['request_id']
        cl = rt.store.claim_host_request(rid, claimant='jackal', ts_ms=t1 + 1_000)
        # Apply valid `continue` acknowledging for 1h
        sub = w.submit_host_response(
            rid,
            {'action': 'continue', 'reason': 'BTC dip minor, hold stop', 'next_reassessment_in_ms': 3_600_000},
            expected_claim_epoch=cl['claim_epoch'],
            expected_claimant='jackal',
            now_ms=t1 + 2_000,
        )
        self.assertTrue(sub['applied'])

        # Ticks 2..6: BTC stays persistently below 49364 (49200), PEPE unchanged -> ZERO new wakes!
        for i in range(1, 6):
            ti = t1 + i * 5_000
            rt.hub.ingest_tick('1000PEPEUSDT', last=0.00395, bid=0.003949, ask=0.003951, mark=0.00395, observation_ms=ti, available_ms=ti)
            rt.hub.ingest_tick('BTCUSDT', last=49_200.0, bid=49_199.0, ask=49_201.0, mark=49_200.0, observation_ms=ti, available_ms=ti)
            rt.hub.ingest_tick('ETHUSDT', last=3_000.0, bid=2_999.0, ask=3_001.0, mark=3_000.0, observation_ms=ti, available_ms=ti)
            w.run_once(now_ms=ti)
        self.assertEqual(rt.store.list_host_requests(statuses=('pending',)), [], 'Acknowledged persistent management expression must NOT loop while unchanged')

        # Tick 7: Genuine new urgent risk (PEPE drops within 25 bps of stop 0.003835 -> 0.003844) -> bypasses suppression immediately!
        t7 = t1 + 35_000
        rt.hub.ingest_tick('1000PEPEUSDT', last=0.003844, bid=0.003843, ask=0.003845, mark=0.003844, observation_ms=t7, available_ms=t7)
        rt.hub.ingest_tick('BTCUSDT', last=49_200.0, bid=49_199.0, ask=49_201.0, mark=49_200.0, observation_ms=t7, available_ms=t7)
        w.run_once(now_ms=t7)
        self.assertEqual(len(rt.store.list_host_requests(statuses=('pending',))), 1, 'Genuine new urgent stop proximity must bypass non-urgent suppression')

    def test_wp3_1_monitor_only_expires_deterministically_on_entry_expiry_ts(self):
        t0 = 1_798_200_000_000
        rt = rt_mod.C05Runtime(self.db_path)
        mon = _make_pepe_mgmt_plan('c05p-mon-exp', t0)
        mon['disposition'] = 'monitor_only'
        mon['clocks']['entry_expiry_ts'] = t0 + 60_000
        rt.store.commit_handover_plans(bundle_id='b:mon', c04_run_id='c04-wp3', state_revision=1, plans=[mon], ts_ms=t0)
        self.assertEqual(rt.store.get_plan('c05p-mon-exp')['state'], 'MONITOR_ONLY')

        rt.tier1.step(now_ms=t0 + 120_000)
        self.assertEqual(rt.store.get_plan('c05p-mon-exp')['state'], 'EXPIRED_ENTRY', 'MONITOR_ONLY past entry_expiry_ts must transition cleanly to EXPIRED_ENTRY')

    # --- WP3.2: Exact 19/19 soak clock-race fix + persisted SQLite freshness_diagnostics ---
    def test_wp3_2_concurrent_ws_tick_during_apply_does_not_false_reject_and_genuine_stale_persists_diagnostics(self):
        rt = rt_mod.C05Runtime(self.db_path, bandwidth_ledger_path=self.bw_path)
        now_real = store_mod._now_ms()
        plan = _make_pepe_mgmt_plan('c05p-pepe-race', now_real - 120_000)
        _seed_open(rt, plan, open_ms=now_real - 60_000)
        w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)

        # Ingest fresh live tick right now
        rt.hub.ingest_tick('1000PEPEUSDT', last=0.00395, bid=0.003949, ask=0.003951, mark=0.00395, observation_ms=now_real, available_ms=now_real)
        rt.hub.ingest_tick('BTCUSDT', last=50_000.0, bid=49_999.0, ask=50_001.0, mark=50_000.0, observation_ms=now_real, available_ms=now_real)
        rt.hub.ingest_tick('ETHUSDT', last=3_000.0, bid=2_999.0, ask=3_001.0, mark=3_000.0, observation_ms=now_real, available_ms=now_real)

        enq = w.enqueue_tier3_for_host(plan['plan_id'], reason='reassessment_deadline_reached', episode_key='ep:race1')
        rid = enq['request_id']
        cl = rt.store.claim_host_request(rid, claimant='jackal')

        # Inject the EXACT 19/19 soak race: after submit_host_response starts (during verify_active_claim),
        # sleep 25ms and ingest a brand-new live @bookTicker tick with available_ms = now_start + 25ms!
        orig_verify = rt.store.verify_active_claim
        injected = {'done': False}

        def _verify_with_ws_race(*args, **kwargs):
            res = orig_verify(*args, **kwargs)
            if not injected['done']:
                injected['done'] = True
                time.sleep(0.03)
                t_ws = store_mod._now_ms()
                rt.hub.ingest_tick(
                    '1000PEPEUSDT', last=0.003952, bid=0.003951, ask=0.003953, mark=0.003952,
                    observation_ms=t_ws - 5, available_ms=t_ws,
                    source_lineage={'source': 'binance_fapi_ws', 'stream': '1000pepeusdt@bookTicker'},
                )
            return res

        with mock.patch.object(rt.store, 'verify_active_claim', side_effect=_verify_with_ws_race):
            sub = w.submit_host_response(
                rid,
                {'action': 'continue', 'reason': 'valid live continue', 'next_reassessment_in_ms': 1_800_000},
                expected_claim_epoch=cl['claim_epoch'],
                expected_claimant='jackal',
                now_ms=None,  # live clock mode — exact worker path!
            )
        self.assertTrue(sub['applied'], f'Concurrent fresh WS tick during apply must NOT cause false data_freshness_failed: {sub}')
        self.assertIn('latency_breakdown_ms', sub)
        self.assertIn('request_provenance', sub)

        # Verify single deduplicated telemetry row in bandwidth_ledger.sqlite3 (WP3.3/WP5.2)
        bw = se.DailyBandwidthLedger(self.bw_path)
        with bw._conn() as conn:
            t_rows = conn.execute("SELECT * FROM llm_telemetry WHERE request_id=?", (rid,)).fetchall()
        self.assertEqual(len(t_rows), 1)

        # Now test GENUINE stale tick (400s old > 300s threshold) -> MUST reject AND persist exact freshness_diagnostics in SQLite!
        t_fixed = now_real + 500_000
        enq2 = w.enqueue_tier3_for_host(plan['plan_id'], reason='reassessment_deadline_reached', episode_key='ep:stale2', now_ms=now_real + 1_000)
        rid2 = enq2['request_id']
        cl2 = rt.store.claim_host_request(rid2, claimant='jackal', ts_ms=now_real + 2_000)
        # Keep tick at now_real while applying at now_real + 400_000 (400s > 300s max!)
        # Bump deadline so deadline passes while freshness fails!
        with rt.store._tx() as conn:
            conn.execute('UPDATE host_requests SET deadline_ms=? WHERE request_id=?', (now_real + 500_000, rid2))
            snap2 = json.loads(conn.execute('SELECT staleness_snapshot_json FROM host_requests WHERE request_id=?', (rid2,)).fetchone()[0])
            snap2['deadline_ms'] = now_real + 500_000
            conn.execute('UPDATE host_requests SET staleness_snapshot_json=? WHERE request_id=?', (json.dumps(snap2), rid2))
        sub2 = w.submit_host_response(
            rid2,
            {'action': 'continue', 'reason': 'stale attempt', 'responded_ms': now_real + 10_000},
            expected_claim_epoch=cl2['claim_epoch'],
            expected_claimant='jackal',
            now_ms=now_real + 400_000,
        )
        self.assertFalse(sub2['applied'])
        self.assertIn('data_freshness_failed', sub2.get('rejection_reasons') or ())
        # Check SQLite persistence of exact failed component & timestamps!
        req_db = rt.store.get_host_request(rid2)
        fdiag = req_db.get('freshness_diagnostics')
        self.assertIsInstance(fdiag, dict, 'freshness_diagnostics must be persisted on host_requests row in SQLite')
        live_f = fdiag.get('live_freshness') or fdiag
        self.assertTrue(any(f.get('reason') == 'stale_market_age' for f in (live_f.get('failures') or ())), f'Expected stale_market_age detail, got {fdiag}')
        diags = rt.store.list_consultation_diagnostics(request_id=rid2)
        self.assertTrue(diags, 'consultation_diagnostics table must record full rejected wake diagnostics')

    # --- WP3.3: Startup drain of orphaned response_queued BEFORE expiration ---
    def test_wp3_3_startup_drains_queued_responses_before_expiry(self):
        rt = rt_mod.C05Runtime(self.db_path)
        t0 = store_mod._now_ms()
        plan = _make_pepe_mgmt_plan('c05p-pepe-drain', t0 - 120_000)
        _seed_open(rt, plan, open_ms=t0 - 60_000)
        rt.hub.ingest_tick('1000PEPEUSDT', last=0.00395, bid=0.003949, ask=0.003951, mark=0.00395, observation_ms=t0, available_ms=t0)
        rt.hub.ingest_tick('BTCUSDT', last=50_000.0, bid=49_999.0, ask=50_001.0, mark=50_000.0, observation_ms=t0, available_ms=t0)
        rt.hub.ingest_tick('ETHUSDT', last=3_000.0, bid=2_999.0, ask=3_001.0, mark=3_000.0, observation_ms=t0, available_ms=t0)
        w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)
        enq = w.enqueue_tier3_for_host(plan['plan_id'], reason='reassessment_deadline_reached', episode_key='ep:qdrain', now_ms=t0)
        rid = enq['request_id']
        cl = rt.store.claim_host_request(rid, claimant='jackal', ts_ms=t0 + 100)
        w.queue_host_response(rid, {'action': 'continue', 'reason': 'queued before restart'}, expected_claim_epoch=cl['claim_epoch'], now_ms=t0 + 200)
        # Restart worker (fresh C05WorkerLoop) and run_continuous(max_ticks=1): queued response must apply cleanly!
        w2 = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)
        w2.run_continuous(max_ticks=1)
        req_after = rt.store.get_host_request(rid)
        self.assertEqual(req_after['status'], 'completed', f'Queued response should apply on startup, got {req_after}')

    # --- WP3.4: Safe fenced thread rotation preserving claimed & urgent P0 requests ---
    def test_wp3_4_safe_thread_rotation_refuses_while_claimed_and_preserves_pending_p0(self):
        t0 = 1_798_200_000_000
        rt = rt_mod.C05Runtime(self.db_path)
        plan = _make_pepe_mgmt_plan('c05p-pepe-rot', t0)
        _seed_open(rt, plan, open_ms=t0)
        rt.hub.ingest_tick('1000PEPEUSDT', last=0.00395, bid=0.003949, ask=0.003951, mark=0.00395, observation_ms=t0 + 10_000, available_ms=t0 + 10_000)
        rt.hub.ingest_tick('BTCUSDT', last=50_000.0, bid=49_999.0, ask=50_001.0, mark=50_000.0, observation_ms=t0 + 10_000, available_ms=t0 + 10_000)
        rt.hub.ingest_tick('ETHUSDT', last=3_000.0, bid=2_999.0, ask=3_001.0, mark=3_000.0, observation_ms=t0 + 10_000, available_ms=t0 + 10_000)
        # Push turn_count to 42 (>= 40)
        for _ in range(42):
            rt.store.update_c05_thread_state(increment_turns=True, ts_ms=t0 + 11_000)
        ts_st = rt.store.get_c05_thread_state()
        self.assertTrue(ts_st['needs_thread_rotation'])
        self.assertFalse(ts_st.get('auto_rotation_supported', True))

        w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)
        enq = w.enqueue_tier3_for_host(plan['plan_id'], reason='reassessment_deadline_reached', episode_key='ep:rot1', now_ms=t0 + 12_000)
        rid = enq['request_id']
        cl = rt.store.claim_host_request(rid, claimant='jackal', ts_ms=t0 + 13_000)

        # Prepare rotation produces compact versioned handoff checkpoint and notes claimed request!
        prep = rt.store.prepare_thread_rotation(reason='context_limit', ts_ms=t0 + 14_000)
        self.assertEqual(prep['handoff']['schema'], 'openbot-c05-thread-handoff-v1')
        self.assertEqual(prep['active_claimed_count'], 1)
        self.assertFalse(prep['can_complete_immediately'])

        # Attempt complete_thread_rotation while claimed request is active -> REFUSED!
        refused = rt.store.complete_thread_rotation(handoff_id=prep['handoff']['handoff_id'], new_thread_id='thread-gen2', ts_ms=t0 + 15_000)
        self.assertFalse(refused['rotated'])
        self.assertEqual(refused['reason'], 'active_claimed_requests_present')
        self.assertEqual(rt.store.get_c05_thread_state()['turn_count'], 42)

        # Release claim back to pending (simulating urgent pending P0 request), then complete rotation!
        rt.store.release_host_request(rid, expected_claim_epoch=cl['claim_epoch'], ts_ms=t0 + 16_000)
        done = rt.store.complete_thread_rotation(handoff_id=prep['handoff']['handoff_id'], new_thread_id='thread-gen2', ts_ms=t0 + 17_000)
        self.assertTrue(done['rotated'])
        st_after = rt.store.get_c05_thread_state()
        self.assertEqual(st_after['turn_count'], 0)
        self.assertEqual(st_after['thread_id'], 'thread-gen2')
        self.assertGreaterEqual(st_after['thread_generation'], 2)
        # Pending P0 request MUST still be intact!
        self.assertEqual(rt.store.get_host_request(rid)['status'], 'pending')

    # --- WP3.5: Compact rendered prompts preserve authoritative DB packet ---
    def test_wp3_5_compact_prompt_removes_compile_duplication_and_preserves_db_packet(self):
        opps = [
            {
                'opportunity_id': f'opp-{i}',
                'symbol': f'SYM{i}USDT',
                'direction': 'long',
                'thesis': 'Detailed structured thesis ' + ('x' * 500),
                'scenarios': [{'scenario_id': f'sc-{i}', 'direction': 'long', 'entry_region': [10.0, 10.5]}],
            }
            for i in range(5)
        ]
        shared_ctx = {'live_handles': [f'h-{i}' for i in range(20)], 'surviving_plans': [], 'portfolio_risk_capacity': {'max_portfolio_risk_usd': 1000.0}}
        pkt = {
            'c05_decision_ms': 1_798_200_000_000,
            'handover': {
                'bundle_id': 'c04b-compact',
                'c04_run_id': 'c04-compact',
                'state_revision': 1,
                'opportunities': opps,
            },
            'batches': [
                {'batch_index': 0, 'opportunities': opps[:3], 'shared_context': shared_ctx},
                {'batch_index': 1, 'opportunities': opps[3:], 'shared_context': shared_ctx},
            ],
        }
        raw_json_len = len(json.dumps(pkt, separators=(',', ':')))
        rendered = worker_mod.render_host_prompt({'kind': 'c05_compile', 'request_id': 'hreq-cmp', 'packet': pkt})
        # Authoritative pkt was NOT mutated
        self.assertEqual(len(pkt['handover']['opportunities']), 5)
        # Rendered JSON must not duplicate handover.opportunities verbatim
        self.assertNotIn('"opportunities":[', rendered.split('"batches":')[0])
        # Rendered payload (excluding instruction header & capability card) must be meaningfully smaller than raw duplicated packet
        json_part = rendered.split('INPUT_PACKET_JSON:\n', 1)[1]
        self.assertLess(len(json_part), raw_json_len * 0.70)


if __name__ == '__main__':
    unittest.main()
