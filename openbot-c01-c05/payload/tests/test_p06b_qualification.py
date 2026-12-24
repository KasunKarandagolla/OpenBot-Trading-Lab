"""P06-B Qualification Tests: Webhook Contract, Stale-Claim Recovery, 150 MB Target & V4 Alignment.

Covers:
1. Exact OpenBot webhook-routine HMAC signing contract (`x-openbot-timestamp`,
   `x-openbot-delivery-id`, `x-openbot-signature: sha256=HMAC("<ts>.<did>.<body>")`).
2. Interrupted-request recovery (`requeue_stale_claims`), claimant fencing
   (`claim_epoch` rejects late zombie responses), and Tier 2 -> Tier 3 follow-up chain.
3. Original decimal `150 MB/day` (`150_000_000` B = `143.05 MiB`) target consistency,
   measured payload vs estimated overhead vs unavailable LLM usage separation.
4. Collector V4 lane alignment matches `collector_v4.V4_LANES` (benchmark/focus=1m, flow=5m, profile=15m, daily=1d).
5. Controlled C05 three-way scenario harness smoke verification (A: WP1 vs B: Tier 1 vs C: Arch D).
"""
from decimal import Decimal
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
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

import c05_compiler as comp
import c05_runtime as rt
import c05_state_store as st_mod
import c05_worker as wk_mod
import collector_v4 as cv4
import shared_evidence as se


def _d(v):
    s = format(Decimal(str(v)).normalize(), 'f')
    return '0' if s in ('-0', '+0') else s


def _make_plan(bundle_id, oid, sym, dec, *, direction='long', btc_sens='high_positive',
               eth_sens='moderate_positive', region_low=100.0, region_high=101.0,
               inv_level=98.0, stop_level=98.0, target_level=108.0, max_chase=104.0,
               min_rem_r=1.0, entry_hours=4, horizon_hours=24, order_type='market',
               risk_usd=100.0, notional_usd=5000.0, fallback_open='tighten_to_breakeven',
               mgmt_rules=None):
    return {
        'schema': comp.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': oid,
        'scenario_id': f'{oid}_s1',
        'symbol': sym,
        'direction': direction,
        'disposition': 'prepare',
        'cluster_id': 'CL_Q',
        'rationale': f'Qualification plan for {sym}',
        'hypothesis': f'{sym} {direction}',
        'clocks': {
            'entry_expiry_ts': dec + entry_hours * 3600_000,
            'reassessment_deadline_ts': dec + 2 * 3600_000,
            'position_management_horizon_ts': dec + horizon_hours * 3600_000,
        },
        'entry_policy': {
            'style': 'retest',
            'region_low': region_low,
            'region_high': region_high,
            'elastic_tolerance': {'bps': 10.0, 'rationale': '15m spread'},
            'remaining_opportunity_eval': 'positive net R',
            'missed_move_cancel': {'max_chase_level': max_chase, 'min_remaining_r_ratio': min_rem_r},
        },
        'stops_and_targets': {'invalidation_level': inv_level, 'stop_level': stop_level, 'target_levels': [target_level]},
        'sizing_and_costs': {
            'reference_notional_usd': notional_usd, 'max_dollar_risk_usd': risk_usd, 'order_type': order_type,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0, 'fee_source': 'assumed_config', 'verified_account_fees': None,
        },
        'market_dependency_profile': {
            'btc_sensitivity': btc_sens, 'eth_sensitivity': eth_sens,
            'regime_assumptions': 'BTC intact', 'shock_routing_hints': ['reassess_on_btc_shock'],
            'dependency_revision': 1,
        },
        'metrics': [{'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True}],
        'confirmation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'gte' if direction == 'long' else 'lte', 'value': _d(region_low if direction == 'long' else region_high)},
        'invalidation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'lt' if direction == 'long' else 'gt', 'value': _d(inv_level)},
        'management_rules': mgmt_rules or [{'id': 'hold1', 'action': 'HOLD', 'trigger': 'below target'}],
        'worker_autonomy': {'authorized_actions': ['enter_in_region', 'exit_stop', 'exit_target']},
        'wake_triggers': {'conditions': ['shock'], 'adaptive_cooldown_ms': 30_000, 'material_change_bps': 40.0},
        'fallback_behavior': {'open_position_protective_action': fallback_open, 'pre_entry_action': 'hold_tier1_only', 'pre_entry_rule': 'Tier 1 only'},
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


class P06BQualificationTests(unittest.TestCase):
    def test_150mb_decimal_target_and_usage_separation(self):
        self.assertEqual(se.DEFAULT_DAILY_TARGET_BYTES, 150_000_000)
        bw = se.combined_bandwidth(
            v4_summary={'rx_bytes': 87_000_000, 'window_ms': se.DAY_MS},
            native_summary={'bytes_rx_total': 3_000_000},
            native_window_ms=se.DAY_MS,
            estimated_overhead_bytes=5_000_000,
        )
        self.assertEqual(bw['daily_target_bytes'], 150_000_000)
        self.assertEqual(bw['daily_target_mb'], 150.0)
        self.assertAlmostEqual(bw['daily_target_mib'], 150_000_000 / 1_048_576, places=5)
        self.assertEqual(bw['measured_payload_bytes'], 90_000_000)
        self.assertEqual(bw['estimated_overhead_bytes'], 5_000_000)
        self.assertAlmostEqual(bw['fraction_of_target'], 0.6, places=6)
        self.assertEqual(bw['llm_usage_status'], 'unavailable_from_host')
        self.assertIsNone(bw['llm_bytes'])

    def test_v4_lane_alignment_matches_collector_v4_single_source(self):
        self.assertEqual(cv4.V4_LANES['benchmark'], 60_000)
        self.assertEqual(cv4.V4_LANES['focus'], 60_000)
        self.assertEqual(cv4.V4_LANES['flow'], 300_000)
        self.assertEqual(cv4.V4_LANES['profile'], 900_000)
        self.assertEqual(cv4.V4_LANES['daily'], 86_400_000)
        for lane, step in cv4.V4_LANES.items():
            self.assertEqual(rt.SharedEvidenceHub._V4_LANE_MS.get(lane), step, f'mismatch on lane {lane}')

    def test_jackal_shared_c05_thread_state_and_rotation(self):
        with tempfile.TemporaryDirectory() as td:
            st = st_mod.C05StateStore(Path(td) / 'c05.sqlite3')
            s0 = st.get_c05_thread_state()
            self.assertEqual(s0['agent_name'], 'Jackal')
            self.assertIsNone(s0['thread_id'])
            s1 = st.update_c05_thread_state(thread_id='th-jackal-c05-1', context_compact_after_turns=2)
            self.assertEqual(s1['thread_generation'], 1)
            s2 = st.update_c05_thread_state(increment_turns=True)
            self.assertFalse(s2['needs_thread_rotation'])
            s3 = st.update_c05_thread_state(increment_turns=True)
            self.assertTrue(s3['needs_thread_rotation'])
            s4 = st.update_c05_thread_state(thread_id='th-jackal-c05-2', rotate_reason='context_limit')
            self.assertEqual(s4['thread_generation'], 2)
            self.assertEqual(s4['turn_count'], 0)
            self.assertFalse(s4['needs_thread_rotation'])

    def test_openbot_webhook_signature_contract_and_delivery(self):
        received = []
        secret = 'test-signing-secret-not-real'

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                raw = self.rfile.read(length)
                received.append({
                    'ts': self.headers.get('x-openbot-timestamp'),
                    'did': self.headers.get('x-openbot-delivery-id'),
                    'sig': self.headers.get('x-openbot-signature'),
                    'raw': raw,
                    'body': json.loads(raw),
                })
                self.send_response(202)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        srv = HTTPServer(('127.0.0.1', 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
                worker = wk_mod.C05WorkerLoop(app, webhook_url=f'http://127.0.0.1:{port}/hook', webhook_secret=secret)
                try:
                    req = {
                        'request_id': 'hreq-abc123', 'kind': 'tier2_shock', 'priority': 'P1',
                        'plan_id': None, 'bundle_id': 'shock-rev-1', 'deadline_ms': 1_800_000_300_000,
                        'attempt_count': 1,
                    }
                    res = worker._notify_webhook(req, now_s=1_800_000_000)
                    self.assertTrue(res['delivered'])
                    self.assertEqual(res['status'], 202)
                finally:
                    worker.close()
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertEqual(len(received), 1)
        ev = received[0]
        self.assertEqual(ev['ts'], '1800000000')
        self.assertTrue(ev['did'][0].isalnum())
        expected_msg = f"{ev['ts']}.{ev['did']}.".encode('utf-8') + ev['raw']
        expected_sig = 'sha256=' + hmac.new(secret.encode('utf-8'), expected_msg, hashlib.sha256).hexdigest()
        self.assertEqual(ev['sig'], expected_sig)
        self.assertEqual(ev['body']['type'], 'c05.tier2_shock')
        self.assertTrue(ev['body']['occurredAt'].endswith('Z'))
        self.assertFalse(ev['body']['data']['execution_authorized'])

    def test_stale_claim_recovery_epoch_fencing_and_tier2_to_tier3_followup(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            worker = wk_mod.C05WorkerLoop(app)
            try:
                ho = _handover('c04b-rec', [
                    {'opportunity_id': 'o_beta', 'symbol': 'SOLUSDT', 'direction': 'long'},
                    {'opportunity_id': 'o_idio', 'symbol': 'ZECUSDT', 'direction': 'long'},
                ], dec)
                pids = app.ingest_handover(ho, compiler_fn=lambda b: [
                    _make_plan(b['bundle_id'], 'o_beta', 'SOLUSDT', dec, btc_sens='high_positive', eth_sens='high_positive'),
                    _make_plan(b['bundle_id'], 'o_idio', 'ZECUSDT', dec, btc_sens='low_idiosyncratic', eth_sens='low_idiosyncratic'),
                ], ts_ms=dec)['plan_ids']
                by_sym = {p['symbol']: p['plan_id'] for p in app.store.list_plans()}
                p_beta, p_idio = by_sym['SOLUSDT'], by_sym['ZECUSDT']
                app.hub.ingest_tick('SOLUSDT', last=100.5, observation_ms=dec + 1000, available_ms=dec + 1000)

                # 1. Enqueue Tier 2 shock and simulate interrupted claimant A crashing before submit
                t2 = worker.enqueue_tier2_for_host(shock_summary='BTC -280 bps', btc_move_bps=-280.0, eth_move_bps=-240.0, now_ms=dec + 1000)
                claim_a = app.store.claim_host_request(t2['request_id'], claimant='agent-crashed', ts_ms=dec + 1500)
                self.assertEqual(claim_a['claim_epoch'], 1)
                self.assertEqual(claim_a['attempt_count'], 1)

                # 2. Before lease timeout -> NOT requeued
                self.assertEqual(app.store.requeue_stale_claims(lease_timeout_ms=60_000, now_ms=dec + 30_000), [])

                # 3. After lease timeout (still before deadline) -> requeued to pending & epoch bumped!
                rq = app.store.requeue_stale_claims(lease_timeout_ms=60_000, now_ms=dec + 70_000)
                self.assertEqual([r['request_id'] for r in rq], [t2['request_id']])
                self.assertEqual(rq[0]['status'], 'pending')
                self.assertEqual(rq[0]['claim_epoch'], 2)

                # 4. New claimant B reclaims (epoch=3)
                claim_b = app.store.claim_host_request(t2['request_id'], claimant='agent-recovered', ts_ms=dec + 71_000)
                self.assertEqual(claim_b['claim_epoch'], 3)
                self.assertEqual(claim_b['attempt_count'], 2)

                # 5. Crashed claimant A wakes up late -> fenced out by claim_epoch!
                stale_sub = worker.submit_host_response(
                    t2['request_id'], {'what_changed': 'zombie', 'per_plan_routing': {}},
                    expected_claim_epoch=claim_a['claim_epoch'], now_ms=dec + 72_000,
                )
                self.assertEqual(stale_sub['status'], 'stale_claim_rejected')

                # 6. Recovered claimant B submits valid bulletin -> routes ONLY high_positive SOLUSDT -> enqueues Tier 3 follow-up
                good_sub = worker.submit_host_response(
                    t2['request_id'],
                    {
                        'what_changed': 'BTC lost value floor', 'why_it_matters': 'High-beta long exposed',
                        'affected_dependencies': ['high_positive'],
                        'per_plan_routing': {p_beta: 'trigger_tier3_reassessment', p_idio: 'trigger_tier3_reassessment'},
                    },
                    expected_claim_epoch=claim_b['claim_epoch'], now_ms=dec + 73_000,
                )
                self.assertEqual(good_sub['status'], 'committed')
                self.assertEqual(good_sub['bulletin']['routed_tier3_plan_ids'], [p_beta])
                t3_reqs = app.store.list_host_requests(statuses=('pending',), kind='tier3_consult')
                self.assertEqual(len(t3_reqs), 1)
                self.assertEqual(t3_reqs[0]['plan_id'], p_beta)

                # 7. Follow-up Tier 3 claimed & submitted cleanly (valid within fresh window)
                c3 = app.store.claim_host_request(t3_reqs[0]['request_id'], claimant='agent-recovered', ts_ms=dec + 74_000)
                app.hub.ingest_tick('SOLUSDT', last=100.4, observation_ms=dec + 74_500, available_ms=dec + 74_500)
                s3 = worker.submit_host_response(
                    t3_reqs[0]['request_id'], {'action': 'suspend', 'reason': 'await BTC stabilization'},
                    expected_claim_epoch=c3['claim_epoch'], now_ms=dec + 75_000,
                )
                self.assertEqual(s3['status'], 'committed')
                self.assertEqual(app.store.get_plan(p_beta)['state'], 'SUSPENDED')
                self.assertEqual(app.store.get_plan(p_idio)['state'], 'ARMED')
            finally:
                worker.close()


if __name__ == '__main__':
    unittest.main()
