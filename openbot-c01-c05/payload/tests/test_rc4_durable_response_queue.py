"""1.4.0-rc4 targeted regression suite: durable Tier 3 response queue, honest outcomes, and agent-ID guard."""
import json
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

import c05_runtime as cr
import c05_state_store as st_mod
import c05_worker as cw
from test_p06a_operational_integration import _plan as _p06a_plan


def _make_plan(bundle_id: str, opp_id: str, symbol: str, dec_ms: int, *, btc_sens: str = 'high_positive', entry: float = 100.0):
    return _p06a_plan(
        bundle_id, opp_id, symbol, dec_ms,
        btc_sens=btc_sens, eth_sens='moderate_positive',
        region_low=entry, region_high=entry + 1.0,
        inv_level=entry - 2.0, stop_level=entry - 2.0,
        target_level=entry + 8.0, max_chase=entry + 4.0,
    )


def _arm_plan(db_path: Path, dec_ms: int, symbol: str = 'BTCUSDT'):
    rt = cr.C05Runtime(str(db_path))
    ho = {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': 'rc4-bundle-1',
        'c04_run_id': 'rc4-c04-1',
        'c03_run_id': 'rc4-c03-1',
        'decision_ms': dec_ms - 1000,
        'execution_authorized': False,
        'opportunities': [{
            'opportunity_id': 'opp-rc4-1',
            'symbol': symbol,
            'direction': 'long',
            'horizon': 'intraday',
            'cluster_ids': ['btc_major'],
            'scenarios': [{'scenario_id': 'opp-rc4-1_s1', 'direction': 'long'}],
        }],
    }
    ho_p = db_path.parent / 'ho.json'
    ho_p.write_text(json.dumps(ho), encoding='utf-8')
    w = cw.C05WorkerLoop(rt, agent_id='agent-test-new-jackal')
    enq = w.enqueue_handover_for_host(ho_p, c05_decision_ms=dec_ms, now_ms=dec_ms)
    cl = rt.store.claim_host_request(enq['request_id'], claimant='jackal-c05-shared', ts_ms=dec_ms + 100)
    res = w.submit_host_response(
        enq['request_id'],
        {'plans': [_make_plan('rc4-bundle-1', 'opp-rc4-1', symbol, dec_ms)]},
        expected_claim_epoch=cl['claim_epoch'],
        now_ms=dec_ms + 200,
    )
    assert res['status'] == 'committed', res
    pid = rt.store.list_plans()[0]['plan_id']
    return rt, w, pid


def _run_cli(args):
    p = subprocess.run(
        [sys.executable, str(RT / 'c05_worker.py'), *args],
        capture_output=True, text=True, check=True,
    )
    return json.loads(p.stdout)


class TestRC4DurableResponseQueue(unittest.TestCase):
    def test_no_hardcoded_legacy_agent_id_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            st = st_mod.C05StateStore(db)
            th = st.get_c05_thread_state()
            self.assertIsNone(th['agent_id'])
            self.assertNotIn('36e3121b', str(th))
            with self.assertRaises(st_mod.C05StateError):
                st.resolve_c05_agent_id(required=True)

            # Non-loopback webhook must fail explicitly when agent_id is missing
            rt = cr.C05Runtime(str(db))
            with self.assertRaises(st_mod.C05StateError):
                cw.C05WorkerLoop(
                    rt,
                    webhook_url='https://signal.openbot.run/v1/webhooks/example',
                    webhook_secret='dummy-secret-value',
                )
            # Persisted agent_id mismatch must fail explicitly
            st.update_c05_thread_state(agent_id='agent-new-123')
            with self.assertRaises(st_mod.C05StateError):
                cw.C05WorkerLoop(rt, agent_id='agent-other-456')

    def test_cli_cold_hub_repro_and_durable_queue_apply(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt, w, pid = _arm_plan(db, now)
            try:
                # 1. Cold-hub direct CLI mode MUST reject honestly (never report 'committed'!)
                rt.hub.ingest_tick('BTCUSDT', last=100.2, observation_ms=now, available_ms=now)
                e_dir = w.enqueue_tier3_for_host(pid, reason='cold_repro', episode_key='ep-cold', now_ms=now + 500)
                c_dir = rt.store.claim_host_request(e_dir['request_id'], claimant='jackal-c05-shared', ts_ms=now + 600)
                rf = Path(td) / 'suspend.json'
                rf.write_text(json.dumps({'action': 'suspend', 'reason': 'verify suspend'}), encoding='utf-8')
                out_direct = _run_cli([
                    'submit-response', '--db', str(db), '--request-id', e_dir['request_id'],
                    '--response-file', str(rf), '--claimant', 'jackal-c05-shared',
                    '--claim-epoch', str(c_dir['claim_epoch']), '--apply-mode', 'direct',
                ])
                self.assertEqual(out_direct['status'], 'rejected')
                self.assertFalse(out_direct['applied'])
                self.assertEqual(out_direct['application_outcome'], 'rejected')
                self.assertIn('data_freshness_failed', out_direct['rejection_reasons'])
                self.assertEqual(rt.store.get_plan(pid)['state'], 'ARMED')
                self.assertEqual(rt.store.get_plan(pid)['plan_revision'], 1)

                # 2. Default auto CLI mode queues durably (no cold-hub decision!), preserves claim, and running worker applies!
                rt.tier3._last_wake_by_plan.clear()
                rt.store.set_meta('tier3_wake_cooldowns', {})
                e_q = w.enqueue_tier3_for_host(pid, reason='queued_apply', episode_key='ep-q', now_ms=now + 1000)
                c_q = rt.store.claim_host_request(e_q['request_id'], claimant='jackal-c05-shared', ts_ms=now + 1100)
                out_q = _run_cli([
                    'submit-response', '--db', str(db), '--request-id', e_q['request_id'],
                    '--response-file', str(rf), '--claimant', 'jackal-c05-shared',
                    '--claim-epoch', str(c_q['claim_epoch']),
                ])
                self.assertEqual(out_q['status'], 'queued')
                self.assertFalse(out_q['applied'])
                self.assertEqual(out_q['application_outcome'], 'queued')
                self.assertEqual(rt.store.get_host_request(e_q['request_id'])['status'], 'response_queued')

                # Identical duplicate submission is idempotent; conflicting duplicate is rejected
                out_dup = _run_cli([
                    'submit-response', '--db', str(db), '--request-id', e_q['request_id'],
                    '--response-file', str(rf), '--claimant', 'jackal-c05-shared',
                    '--claim-epoch', str(c_q['claim_epoch']),
                ])
                self.assertTrue(out_dup['duplicate'])
                self.assertEqual(out_dup['status'], 'queued')
                rf_conflict = Path(td) / 'conflict.json'
                rf_conflict.write_text(json.dumps({'action': 'continue', 'reason': 'conflict'}), encoding='utf-8')
                out_conf = _run_cli([
                    'submit-response', '--db', str(db), '--request-id', e_q['request_id'],
                    '--response-file', str(rf_conflict), '--claimant', 'jackal-c05-shared',
                    '--claim-epoch', str(c_q['claim_epoch']),
                ])
                self.assertEqual(out_conf['status'], 'response_already_queued_conflict')
                self.assertFalse(out_conf['applied'])

                # Stale-claim requeue MUST NOT touch response_queued or trigger duplicate webhook retries!
                self.assertEqual(rt.store.requeue_stale_claims(lease_timeout_ms=100, now_ms=now + 60_000), [])
                self.assertEqual(rt.store.list_pending_webhook_retries(now_ms=now + 60_000), [])

                # Duplicate Tier 3 enqueue while response_queued is blocked
                dup_enq = w.enqueue_tier3_for_host(pid, reason='dup_while_queued', episode_key='ep-q2', now_ms=now + 1200)
                self.assertIn(dup_enq['status'], ('duplicate_in_flight', 'cooldown_active'))

                # Restart worker on same SQLite DB with warm hub -> recovers & applies queued response atomically!
                w.close()
                rt2 = cr.C05Runtime(str(db))
                w2 = cw.C05WorkerLoop(rt2, agent_id='agent-test-new-jackal')
                try:
                    t_apply = now + 1500
                    rt2.hub.ingest_tick('BTCUSDT', last=100.3, observation_ms=t_apply, available_ms=t_apply)
                    step = w2.run_once(now_ms=t_apply)
                    self.assertEqual(len(step['submitted_responses']), 1)
                    self.assertTrue(step['submitted_responses'][0]['applied'])
                    self.assertEqual(step['submitted_responses'][0]['outcome'], 'applied')
                    p_after = rt2.store.get_plan(pid)
                    self.assertEqual(p_after['state'], 'SUSPENDED')
                    self.assertEqual(p_after['plan_revision'], 2)
                    hr = rt2.store.get_host_request(e_q['request_id'])
                    self.assertEqual(hr['status'], 'completed')
                    self.assertEqual(hr['apply_outcome'], 'applied')
                    self.assertFalse(step['execution_authorized'])
                    # Re-submitting after finalized is rejected cleanly, budget reconciled exactly once
                    out_fin = _run_cli([
                        'submit-response', '--db', str(db), '--request-id', e_q['request_id'],
                        '--response-file', str(rf), '--claimant', 'jackal-c05-shared',
                        '--claim-epoch', str(c_q['claim_epoch']),
                    ])
                    self.assertEqual(out_fin['status'], 'already_finalized')
                    self.assertEqual(rt2.store.budget_summary_24h()['calls_24h'], 2)
                finally:
                    w2.close()
            finally:
                try:
                    w.close()
                except Exception:
                    pass

    def test_stale_queued_response_rejected_without_mutation(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt, w, pid = _arm_plan(db, now)
            try:
                rt.hub.ingest_tick('BTCUSDT', last=100.1, observation_ms=now, available_ms=now)
                enq = w.enqueue_tier3_for_host(pid, reason='stale_check', episode_key='ep-stale', now_ms=now + 500)
                cl = rt.store.claim_host_request(enq['request_id'], claimant='jackal-c05-shared', ts_ms=now + 600)
                q = w.queue_host_response(enq['request_id'], {'action': 'suspend', 'reason': 'stale'}, expected_claim_epoch=cl['claim_epoch'], now_ms=now + 700)
                self.assertEqual(q['status'], 'queued')
                # Regime shock bumps revision before worker applies (price stays below entry trigger 100.0)
                rt.store.register_market_shock('New shock before apply', detected_ms=now + 800)
                rt.hub.ingest_tick('BTCUSDT', last=99.5, observation_ms=now + 900, available_ms=now + 900)
                step = w.run_once(now_ms=now + 900)
                sr = step['submitted_responses'][0]
                self.assertEqual(sr['outcome'], 'rejected')
                self.assertFalse(sr['applied'])
                self.assertEqual(rt.store.get_host_request(enq['request_id'])['status'], 'rejected')
                self.assertEqual(rt.store.get_plan(pid)['state'], 'ARMED')
                self.assertEqual(rt.store.get_plan(pid)['plan_revision'], 1)
            finally:
                w.close()

    def test_deferred_then_exhausted_missing_evidence_and_expired_queued(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt, w, pid = _arm_plan(db, now)
            w.max_apply_attempts = 2
            try:
                # 1. Temporarily missing evidence defers then rejects honestly on exhaustion
                rt.hub.ingest_tick('BTCUSDT', last=100.1, observation_ms=now, available_ms=now)
                enq = w.enqueue_tier3_for_host(pid, reason='missing_ev', episode_key='ep-miss', now_ms=now + 500)
                cl = rt.store.claim_host_request(enq['request_id'], claimant='jackal-c05-shared', ts_ms=now + 600)
                w.queue_host_response(enq['request_id'], {'action': 'suspend', 'reason': 'no tick'}, expected_claim_epoch=cl['claim_epoch'], now_ms=now + 700)
                # Simulate temporarily missing live tick in warm hub (e.g., feed drop)
                rt.hub._live_ticks.clear()
                s1 = w.run_once(now_ms=now + 120_000)
                self.assertEqual(s1['submitted_responses'][0]['outcome'], 'deferred')
                self.assertEqual(rt.store.get_host_request(enq['request_id'])['status'], 'response_queued')
                # Second attempt past backoff exhausts and rejects cleanly without mutating plan
                s2 = w.run_once(now_ms=now + 130_000)
                self.assertEqual(s2['submitted_responses'][0]['outcome'], 'rejected')
                self.assertEqual(rt.store.get_host_request(enq['request_id'])['status'], 'rejected')
                self.assertEqual(rt.store.get_plan(pid)['state'], 'ARMED')

                # 2. Expired queued response executes fallback & reconciles budget once as billed
                rt.tier3._last_wake_by_plan.clear()
                rt.store.set_meta('tier3_wake_cooldowns', {})
                rt.hub.ingest_tick('BTCUSDT', last=99.5, observation_ms=now + 131_000, available_ms=now + 131_000)
                enq2 = w.enqueue_tier3_for_host(pid, reason='expire_q', episode_key='ep-exp', now_ms=now + 131_000)
                cl2 = rt.store.claim_host_request(enq2['request_id'], claimant='jackal-c05-shared', ts_ms=now + 131_100)
                w.queue_host_response(enq2['request_id'], {'action': 'suspend', 'reason': 'late'}, expected_claim_epoch=cl2['claim_epoch'], now_ms=now + 131_200)
                s_exp = w.run_once(now_ms=now + 600_000)
                self.assertEqual(len(s_exp['expired_fallbacks']), 1)
                hr2 = rt.store.get_host_request(enq2['request_id'])
                self.assertEqual(hr2['status'], 'expired')
                self.assertEqual(hr2['apply_outcome'], 'expired')
                self.assertEqual(rt.store.budget_summary_24h()['calls_24h'], 2)
            finally:
                w.close()

    def test_tier2_followup_webhook_auto_dispatch_no_duplicates(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                received.append(json.loads(raw))
                self.send_response(202)
                self.end_headers()
            def log_message(self, *args):
                pass

        srv = HTTPServer(('127.0.0.1', 0), Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f'http://127.0.0.1:{srv.server_port}/hook'
            with tempfile.TemporaryDirectory() as td:
                db = Path(td) / 'c05.sqlite3'
                now = int(time.time() * 1000)
                rt, w_arm, pid = _arm_plan(db, now)
                w_arm.close()
                rt2 = cr.C05Runtime(str(db))
                w = cw.C05WorkerLoop(rt2, webhook_url=url, webhook_secret='test-secret', agent_id='agent-test-new-jackal')
                try:
                    t2 = w.enqueue_tier2_for_host(shock_summary='BTC jump', btc_move_bps=220.0, eth_move_bps=120.0, now_ms=now + 1000)
                    time.sleep(0.3)
                    c2 = rt2.store.claim_host_request(t2['request_id'], claimant='jackal-c05-shared', ts_ms=now + 1100)
                    # Commit Tier 2 via standalone CLI (no webhook URL passed to CLI!)
                    rf = Path(td) / 't2.json'
                    rf.write_text(json.dumps({
                        'what_changed': 'BTC impulse', 'why_it_matters': 'high beta',
                        'affected_dependencies': ['high_positive'],
                        'per_plan_routing': {pid: 'trigger_tier3_reassessment'},
                    }), encoding='utf-8')
                    out_t2 = _run_cli([
                        'submit-response', '--db', str(db), '--request-id', t2['request_id'],
                        '--response-file', str(rf), '--claimant', 'jackal-c05-shared',
                        '--claim-epoch', str(c2['claim_epoch']),
                    ])
                    self.assertEqual(out_t2['status'], 'queued')
                    self.assertFalse(out_t2['applied'])
                    self.assertEqual(rt2.store.get_host_request(t2['request_id'])['status'], 'response_queued')

                    # Warm live tick in running worker (above invalidation 98, outside [100,101] fill band)
                    # ensures follow-up Tier 3 gets data_freshness_ok=True + real price band while plan stays ARMED rev 1!
                    rt2.hub.ingest_tick('BTCUSDT', last=99.2, observation_ms=now + 1500, available_ms=now + 1500)
                    w.run_once(now_ms=now + 1500)
                    time.sleep(0.4)
                    t3_reqs = rt2.store.list_host_requests(statuses=('pending',), kind='tier3_consult')
                    self.assertEqual(len(t3_reqs), 1)
                    t3_after = rt2.store.get_host_request(t3_reqs[0]['request_id'])
                    self.assertTrue(t3_after['staleness_snapshot']['data_freshness_ok'])
                    self.assertIsNotNone(t3_after['staleness_snapshot']['symbol_price_band'][0])
                    self.assertEqual(t3_after['webhook_attempts'], 1)
                    self.assertIsNotNone(t3_after['webhook_delivered_ms'])
                    types = [r['type'] for r in received]
                    self.assertIn('c05.tier3_consult', types)

                    # Claiming Tier 3 stops duplicate webhook nudges
                    count_before = len(received)
                    rt2.store.claim_host_request(t3_reqs[0]['request_id'], claimant='jackal-c05-shared', ts_ms=now + 2000)
                    w.run_once(now_ms=now + 300_000)
                    time.sleep(0.2)
                    self.assertEqual(len(received), count_before)
                finally:
                    w.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    unittest.main()
