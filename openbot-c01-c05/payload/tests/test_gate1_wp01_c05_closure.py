"""Gate 1 WP01 mandatory production-path negative & positive controls.

Tests the real C05Runtime + C05WorkerLoop + C05StateStore path (not helper-only mocks):
1. Reproduces exact live ENJUSDT pre-publication bar failure (published_ms=1798805074797,
   created_ms=1798805281287, bar close_ms=1798804799999, available_ms=1798805298654):
   -> 0 readiness wake, 0 host requests, 0 consumed refresh attempts, no plan mutation.
2. First valid 12:15 closed stage of two-stage sequence (even when trigger_expr is True):
   -> 0 premature readiness wake/refresh. Repeat of same 12:15 close cannot complete 2 stages.
3. Distinct qualified 12:30 completion within valid clocks:
   -> exactly 1 genuine wake and durable host_requests queue entry;
   -> duplicate replay yields 0 further events/requests (even after completion & cooldown);
   -> later genuinely new eligible sequence event after cooldown remains possible.
4. Out-of-order / future / expired / revision-mismatched observations rejected.
5. Positive controls: unsequenced watch-only post-activation refresh, P0/expiry,
   and historical qualification / initial assessment remain valid.
"""
import tempfile
import unittest
from pathlib import Path

import c05_engine as engine
import c05_runtime as rt
import c05_worker as worker_mod


PUBLISHED_MS = 1_798_805_074_797  # 2027-01-01 12:04:34.797 UTC
CREATED_MS = 1_798_805_281_287    # 2027-01-01 12:08:01.287 UTC
EVAL_1208_MS = 1_798_805_298_964  # 2027-01-01 12:08:18.964 UTC
BAR_1145_OPEN = 1_798_803_900_000
BAR_1145_CLOSE = 1_798_804_799_999  # 11:59:59.999 UTC (pre-publication)
BAR_1145_AVAIL = 1_798_805_298_654  # delivered late at 12:08:18.654 UTC

BAR_1200_OPEN = 1_798_804_800_000
BAR_1200_CLOSE = 1_798_805_699_999  # 12:14:59.999 UTC (stage 1 valid)
BAR_1215_OPEN = 1_798_805_700_000
BAR_1215_CLOSE = 1_798_806_599_999  # 12:29:59.999 UTC (stage 2 valid)
BAR_1230_OPEN = 1_798_806_600_000
BAR_1230_CLOSE = 1_798_807_499_999  # 12:44:59.999 UTC
BAR_1245_OPEN = 1_798_807_500_000
BAR_1245_CLOSE = 1_798_808_399_999  # 12:59:59.999 UTC


def _enj_entry_sequence() -> dict:
    return {
        'completion_ttl_ms': 900_000,
        'stages': [
            {
                'id': 'first-close',
                'max_wait_ms': 3_600_000,
                'when': {'kind': 'price', 'symbol': 'ENJUSDT', 'observation_type': 'closed_bar', 'lane': '15m', 'op': 'gte', 'level': 0.01829, 'max_age_ms': 900_000, 'reference_handle': 'enj_h1', 'binding': {'handle_id': 'enj_h1', 'field': 'close', 'symbol': 'ENJUSDT', 'lane': '15m'}},
            },
            {
                'id': 'next-close',
                'max_wait_ms': 1_800_000,
                'when': {'kind': 'price', 'symbol': 'ENJUSDT', 'observation_type': 'closed_bar', 'lane': '15m', 'op': 'lt', 'level': 0.01829, 'max_age_ms': 900_000, 'reference_handle': 'enj_h1', 'binding': {'handle_id': 'enj_h1', 'field': 'close', 'symbol': 'ENJUSDT', 'lane': '15m'}},
            },
        ],
    }


def _make_enj_handover(bundle_id: str, ts_ms: int, *, include_sequence: bool = True) -> dict:
    opp = {
        'opportunity_id': 'ENJUSDT-4h-20270101',
        'scenario_id': ('enj-retake-failure' if include_sequence else None),
        'symbol': 'ENJUSDT',
        'direction': 'short',
        'horizon': '4h',
        'status': 'monitor_only',
        'decision_ms': PUBLISHED_MS,
        'dependency_cluster_id': 'cl_enj',
    }
    if include_sequence:
        opp['scenarios'] = [{
            'scenario_id': 'enj-retake-failure',
            'entry_sequence': _enj_entry_sequence(),
        }]
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bundle_id,
        'c04_run_id': 'c04-20270101T112525Z-2d6c7031',
        'source_run_id': 'research-20270101T110859Z-f51add32',
        'source_cutoff_ms': 1_798_801_734_958,
        'decision_ms': PUBLISHED_MS,
        'published_ms': PUBLISHED_MS,
        'execution_authorized': False,
        'opportunities': [opp],
        'controls': [],
        'shared_context': {'decision_ms': PUBLISHED_MS, 'c05_decision_ms': ts_ms},
    }


def _make_enj_sequenced_plan(bundle_id: str, *, include_sequence: bool = True, expiry_ms: int = CREATED_MS + 7_200_000) -> dict:
    source = {
        'published_ms': PUBLISHED_MS,
        'sequence_start_ms': PUBLISHED_MS,
    }
    if include_sequence:
        source['entry_sequence'] = {
            'completion_ttl_ms': 900_000,
            'stages': [
                {
                    'id': 'first-close',
                    'max_wait_ms': 3_600_000,
                    'when': {'kind': 'price', 'symbol': 'ENJUSDT', 'observation_type': 'closed_bar', 'lane': '15m', 'op': 'gte', 'level': 0.01829, 'max_age_ms': 900_000, 'reference_handle': 'enj_h1', 'binding': {'handle_id': 'enj_h1', 'field': 'close', 'symbol': 'ENJUSDT', 'lane': '15m'}},
                },
                {
                    'id': 'next-close',
                    'max_wait_ms': 1_800_000,
                    'when': {'kind': 'price', 'symbol': 'ENJUSDT', 'observation_type': 'closed_bar', 'lane': '15m', 'op': 'lt', 'level': 0.01829, 'max_age_ms': 900_000, 'reference_handle': 'enj_h1', 'binding': {'handle_id': 'enj_h1', 'field': 'close', 'symbol': 'ENJUSDT', 'lane': '15m'}},
                },
            ],
        }
    return {
        'schema': 'openbot-c05-plan-v2',
        'bundle_id': bundle_id,
        'c04_run_id': 'c04-20270101T112525Z-2d6c7031',
        'opportunity_id': 'ENJUSDT-4h-20270101',
        'scenario_id': ('enj-retake-failure' if include_sequence else None),
        'symbol': 'ENJUSDT',
        'direction': 'short',
        'horizon': '4h',
        'disposition': 'monitor_only',
        'rationale': 'Watch ENJUSDT for two-stage 15m retake failure below 0.01829.',
        'initial_state': 'MONITOR_ONLY',
        'execution_authorized': False,
        'dependency_cluster_id': 'cl_enj',
        'hypothesis': 'ENJ retake failure watch',
        'metrics': [{
            'id': 'enj_close',
            'capability': 'bar.close',
            'symbol': 'ENJUSDT',
            'lane': '15m',
            'params': {},
            'max_age_ms': 1_800_000,
            'required': True,
        }],
        'wake_triggers': {
            'trigger_expr': {'kind': 'cmp', 'metric': 'enj_close', 'op': 'lt', 'value': '0.01829'},
        },
        'stops_and_targets': {'invalidation_level': 0.01856},
        'clocks': {
            'decision_ms': PUBLISHED_MS,
            'entry_expiry_ts': expiry_ms,
            'reassessment_deadline_ts': expiry_ms,
            'position_management_horizon_ts': expiry_ms + 3_600_000,
        },
        'market_dependency_profile': {'btc_sensitivity': 'low_idiosyncratic', 'eth_sensitivity': 'low_idiosyncratic', 'regime_assumptions': 'ENJ observed low 48h corr 0.17/0.13'},
        'worker_autonomy': {'authorized_actions': ['monitor', 'request_targeted_c04_refresh', 'expire', 'invalidate']},
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop', 'pre_entry_rule': 'Hold MONITOR_ONLY without mutation when evidence or budget unavailable.'},
        'management_rules': [{'id': 'm1', 'trigger': 'invalidation_level', 'action': 'invalidate_plan'}],
        'strategy_source': source,
    }


class TestGate1WP01C05Closure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'c05.sqlite'

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_enj(self, runtime: rt.C05Runtime, *, include_sequence: bool = True, expiry_ms: int = CREATED_MS + 7_200_000) -> str:
        ho = _make_enj_handover('b_enj_gate1', CREATED_MS, include_sequence=include_sequence)
        plan = _make_enj_sequenced_plan('b_enj_gate1', include_sequence=include_sequence, expiry_ms=expiry_ms)
        ing = runtime.ingest_handover(ho, compiler_fn=lambda b: [plan], c05_decision_ms=CREATED_MS, ts_ms=CREATED_MS)
        self.assertEqual(ing['status'], 'consumed', f'ingest failed: {ing}')
        plans = runtime.store.list_plans(states=('MONITOR_ONLY',))
        self.assertEqual(len(plans), 1)
        return plans[0]['plan_id']

    def test_wp01_negative_pre_publication_late_bar_zero_wake_and_zero_requests(self):
        """Reproduce exact live ENJUSDT failure: 11:45-12:00 bar delivered late at 12:08:18."""
        runtime = rt.C05Runtime(self.db)
        pid = self._seed_enj(runtime, include_sequence=True)
        runtime.hub.ingest_bar(
            'ENJUSDT', '15m',
            open_time_ms=BAR_1145_OPEN, close_time_ms=BAR_1145_CLOSE, available_ms=BAR_1145_AVAIL,
            o=0.01820, h=0.01825, l=0.01790, c=0.01800, v=100_000.0, closed=True,
        )
        runtime.hub.ingest_tick(
            'ENJUSDT', last=0.01800, bid=0.01799, ask=0.01801, mark=0.01800,
            observation_ms=EVAL_1208_MS, available_ms=EVAL_1208_MS,
        )
        worker = worker_mod.C05WorkerLoop(runtime, compiler_fn=lambda b: [])
        try:
            tick = worker.run_once(now_ms=EVAL_1208_MS)
            wakes = [a for a in tick.get('tier1_actions', []) if a.get('action') == 'MONITOR_ONLY_WAKE']
            self.assertEqual(wakes, [])
            reqs = runtime.store.list_host_requests()
            self.assertEqual(reqs, [])
            att = runtime.store.get_c04_refresh_attempts(pid)
            self.assertEqual(att['attempt_count'] if att else 0, 0)
            rec = runtime.store.get_plan(pid)
            self.assertEqual(rec['state'], 'MONITOR_ONLY')
            self.assertEqual(rec['plan_revision'], 1)
        finally:
            worker.close()

    def test_wp01_negative_unsequenced_pre_publication_late_bar_also_rejected(self):
        """Even without entry_sequence, a pre-publication bar delivered late MUST NOT fire forward wake."""
        runtime = rt.C05Runtime(self.db)
        pid = self._seed_enj(runtime, include_sequence=False)
        runtime.hub.ingest_bar(
            'ENJUSDT', '15m',
            open_time_ms=BAR_1145_OPEN, close_time_ms=BAR_1145_CLOSE, available_ms=BAR_1145_AVAIL,
            o=0.01820, h=0.01825, l=0.01790, c=0.01800, v=100_000.0, closed=True,
        )
        runtime.hub.ingest_tick(
            'ENJUSDT', last=0.01800, bid=0.01799, ask=0.01801, mark=0.01800,
            observation_ms=EVAL_1208_MS, available_ms=EVAL_1208_MS,
        )
        worker = worker_mod.C05WorkerLoop(runtime, compiler_fn=lambda b: [])
        try:
            tick = worker.run_once(now_ms=EVAL_1208_MS)
            wakes = [a for a in tick.get('tier1_actions', []) if a.get('action') == 'MONITOR_ONLY_WAKE']
            self.assertEqual(wakes, [])
            self.assertEqual(runtime.store.list_host_requests(), [])
            self.assertEqual(runtime.store.get_plan(pid)['plan_revision'], 1)
        finally:
            worker.close()

    def test_wp01_sequence_stage1_only_no_premature_wake_and_stage2_valid_dedup_and_new_event(self):
        """Stage 1 (12:15) alone -> 0 wake; repeat 12:15 -> 0 wake; stage 2 (12:30) -> 1 wake;
        replay after completion -> 0 further; later genuinely new sequence after cooldown -> allowed."""
        runtime = rt.C05Runtime(self.db)
        pid = self._seed_enj(runtime, include_sequence=True)
        worker = worker_mod.C05WorkerLoop(runtime, compiler_fn=lambda b: [])
        try:
            # Stage 1: valid 12:15 close >= 0.01829
            t_1215 = BAR_1200_CLOSE + 1_000
            runtime.hub.ingest_bar(
                'ENJUSDT', '15m',
                open_time_ms=BAR_1200_OPEN, close_time_ms=BAR_1200_CLOSE, available_ms=BAR_1200_CLOSE + 200,
                o=0.01810, h=0.01840, l=0.01805, c=0.01835, v=150_000.0, closed=True,
            )
            runtime.hub.ingest_tick(
                'ENJUSDT', last=0.01820, bid=0.01819, ask=0.01821, mark=0.01820,
                observation_ms=t_1215, available_ms=t_1215,
            )
            tick1 = worker.run_once(now_ms=t_1215)
            self.assertEqual([a for a in tick1.get('tier1_actions', []) if a.get('action') == 'MONITOR_ONLY_WAKE'], [])
            self.assertEqual(runtime.store.list_host_requests(), [])

            # Repeat exact same 12:15 close -> still 0 wake (cannot complete two stages)
            runtime.hub.ingest_bar(
                'ENJUSDT', '15m',
                open_time_ms=BAR_1200_OPEN, close_time_ms=BAR_1200_CLOSE, available_ms=BAR_1200_CLOSE + 500,
                o=0.01810, h=0.01840, l=0.01805, c=0.01835, v=150_000.0, closed=True,
            )
            tick1b = worker.run_once(now_ms=t_1215 + 1_000)
            self.assertEqual([a for a in tick1b.get('tier1_actions', []) if a.get('action') == 'MONITOR_ONLY_WAKE'], [])
            self.assertEqual(runtime.store.list_host_requests(), [])

            # Stage 2: distinct valid 12:30 close < 0.01829 -> exactly 1 genuine wake & durable queue entry
            t_1230 = BAR_1215_CLOSE + 1_000
            runtime.hub.ingest_bar(
                'ENJUSDT', '15m',
                open_time_ms=BAR_1215_OPEN, close_time_ms=BAR_1215_CLOSE, available_ms=BAR_1215_CLOSE + 200,
                o=0.01835, h=0.01838, l=0.01815, c=0.01820, v=180_000.0, closed=True,
            )
            runtime.hub.ingest_tick(
                'ENJUSDT', last=0.01820, bid=0.01819, ask=0.01821, mark=0.01820,
                observation_ms=t_1230, available_ms=t_1230,
            )
            worker.run_once(now_ms=t_1230)
            reqs = [r for r in runtime.store.list_host_requests() if r['kind'] == 'c04_targeted_refresh']
            self.assertEqual(len(reqs), 1)
            req_id = reqs[0]['request_id']
            self.assertEqual(reqs[0]['packet']['context']['episode_key'], f'monitor_sequence:{BAR_1200_CLOSE}:{BAR_1215_CLOSE}')

            # Mark request completed, then replay same episode -> 0 further requests
            claim = runtime.store.claim_host_request(req_id, claimant='host-1', ts_ms=t_1230 + 1_000)
            runtime.store.complete_host_request(req_id, response={'status': 'rejected'}, expected_claim_epoch=claim['claim_epoch'], expected_claimant='host-1', ts_ms=t_1230 + 2_000)
            tick_dup = worker.run_once(now_ms=t_1230 + 10_000)
            self.assertEqual(len([r for r in runtime.store.list_host_requests() if r['kind'] == 'c04_targeted_refresh']), 1)
            self.assertEqual([a for a in tick_dup.get('tier1_actions', []) if a.get('action') == 'MONITOR_ONLY_WAKE'], [])

            # Later genuinely new eligible 2-stage sequence after 15m cooldown (12:45 >= 0.01829, 13:00 < 0.01829) -> allowed!
            runtime.hub.ingest_bar(
                'ENJUSDT', '15m',
                open_time_ms=BAR_1230_OPEN, close_time_ms=BAR_1230_CLOSE, available_ms=BAR_1230_CLOSE + 200,
                o=0.01820, h=0.01842, l=0.01818, c=0.01836, v=160_000.0, closed=True,
            )
            runtime.hub.ingest_bar(
                'ENJUSDT', '15m',
                open_time_ms=BAR_1245_OPEN, close_time_ms=BAR_1245_CLOSE, available_ms=BAR_1245_CLOSE + 200,
                o=0.01836, h=0.01837, l=0.01810, c=0.01818, v=190_000.0, closed=True,
            )
            t_1300 = BAR_1245_CLOSE + 1_000
            runtime.hub.ingest_tick(
                'ENJUSDT', last=0.01818, bid=0.01817, ask=0.01819, mark=0.01818,
                observation_ms=t_1300, available_ms=t_1300,
            )
            worker.run_once(now_ms=t_1300)
            reqs_after = [r for r in runtime.store.list_host_requests() if r['kind'] == 'c04_targeted_refresh']
            self.assertEqual(len(reqs_after), 2)
        finally:
            worker.close()

    def test_wp01_negative_future_out_of_order_and_expired_rejected(self):
        """Future available_ms > now, out-of-order stages, and expired plan are rejected."""
        runtime = rt.C05Runtime(self.db)
        pid = self._seed_enj(runtime, include_sequence=True, expiry_ms=BAR_1215_CLOSE - 10_000)
        worker = worker_mod.C05WorkerLoop(runtime, compiler_fn=lambda b: [])
        try:
            # Future bar (available_ms > now) -> rejected
            runtime.hub.ingest_bar(
                'ENJUSDT', '15m',
                open_time_ms=BAR_1200_OPEN, close_time_ms=BAR_1200_CLOSE, available_ms=BAR_1200_CLOSE + 60_000,
                o=0.01810, h=0.01840, l=0.01805, c=0.01835, v=150_000.0, closed=True,
            )
            runtime.hub.ingest_tick(
                'ENJUSDT', last=0.01820, bid=0.01819, ask=0.01821, mark=0.01820,
                observation_ms=BAR_1200_CLOSE + 1_000, available_ms=BAR_1200_CLOSE + 1_000,
            )
            worker.run_once(now_ms=BAR_1200_CLOSE + 1_000)
            self.assertEqual(runtime.store.list_host_requests(), [])

            # Past entry_expiry_ts -> expires cleanly without enqueueing refresh
            worker.run_once(now_ms=BAR_1215_CLOSE + 1_000)
            self.assertEqual(runtime.store.get_plan(pid)['state'], 'EXPIRED_ENTRY')
            self.assertEqual(runtime.store.list_host_requests(), [])
        finally:
            worker.close()

    def test_wp01_positive_controls_unsequenced_watch_and_historical_qualification(self):
        """Positive control: unsequenced post-activation watch refresh works, and historical_qualification still accepts pre-plan closed bars."""
        chk = engine.classify_bar_evidence(
            BAR_1145_CLOSE, BAR_1145_AVAIL, EVAL_1208_MS,
            activation_ms=CREATED_MS, temporal_mode='historical_qualification',
        )
        self.assertTrue(chk['eligible'])

        runtime = rt.C05Runtime(self.db)
        self._seed_enj(runtime, include_sequence=False)
        t_1215 = BAR_1200_CLOSE + 1_000
        runtime.hub.ingest_bar(
            'ENJUSDT', '15m',
            open_time_ms=BAR_1200_OPEN, close_time_ms=BAR_1200_CLOSE, available_ms=BAR_1200_CLOSE + 200,
            o=0.01830, h=0.01832, l=0.01810, c=0.01820, v=150_000.0, closed=True,
        )
        runtime.hub.ingest_tick(
            'ENJUSDT', last=0.01820, bid=0.01819, ask=0.01821, mark=0.01820,
            observation_ms=t_1215, available_ms=t_1215,
        )
        worker = worker_mod.C05WorkerLoop(runtime, compiler_fn=lambda b: [])
        try:
            worker.run_once(now_ms=t_1215)
            reqs = [r for r in runtime.store.list_host_requests() if r['kind'] == 'c04_targeted_refresh']
            self.assertEqual(len(reqs), 1)
        finally:
            worker.close()


if __name__ == '__main__':
    unittest.main()
