"""JACKAL P03-HF1 — Targeted Safety Hotfix Verification Suite.

Covers:
- FIX01: Reassessment deadline, entry expiry, refresh-request deadline, and
  actual completion/persistence timestamps across both direct callback
  (`process_targeted_c04_refreshes`) and asynchronous host-response
  (`submit_host_response`) paths.
- FIX02: Atomic SQLite pre-commit fencing (`pre_commit_fence` inside
  `commit_handover_plans`) preventing stale refresh results from creating or
  arming plans when plan revision, claim epoch, plan state, deadlines,
  duplicate responses, or live risk capacity change between preliminary
  validation and final persistence.
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

RUNTIME_DIR = pathlib.Path(__file__).resolve().parents[1] / 'runtime'
TESTS_DIR = pathlib.Path(__file__).resolve().parent
for p in (str(RUNTIME_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import c05_runtime as rt
import c05_worker as wk
import test_p03_operational_integration as tp03


class TestP03HF1DeadlineEnforcement(unittest.TestCase):
    """FIX01: All 7 required deadline boundary cases across direct & async host paths."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.td.name) / 'hf1_deadlines.sqlite3'
        self.now = 1_800_000_000_000

    def tearDown(self):
        self.td.cleanup()

    def _setup_watch_plan(self, *, reassess_offset_ms: int = 10_000, expiry_offset_ms: int = 3_600_000):
        runtime = rt.C05Runtime(self.db)
        ho0 = tp03._make_handover('b_hf1_0', 'HYPEUSDT', 'opp_hype', self.now)
        watch = tp03._make_watch_only_hype_plan('b_hf1_0', 'opp_hype', self.now, expiry_offset_ms=expiry_offset_ms)
        watch['clocks']['reassessment_deadline_ts'] = self.now + reassess_offset_ms
        watch['clocks']['entry_expiry_ts'] = self.now + expiry_offset_ms
        ing0 = runtime.ingest_handover(ho0, compiler_fn=lambda b: [watch], c05_decision_ms=self.now, ts_ms=self.now)
        pid = ing0['plan_ids'][0]
        req = runtime.tier3.request_targeted_c04_refresh_for_plan(pid, reason='material_reprice', now_ms=self.now + 1_000)
        return runtime, pid, req

    def _make_worker(self, runtime, refresh_fn=None):
        return wk.C05WorkerLoop(
            runtime,
            compiler_fn=lambda b: [tp03._make_prepare_plan(b['bundle_id'], 'opp_hype_new', 'HYPEUSDT', b['shared_context']['c05_decision_ms'])],
            targeted_c04_refresh_fn=refresh_fn,
        )

    def test_1_valid_refresh_before_deadline_succeeds(self):
        runtime, pid, _ = self._setup_watch_plan(reassess_offset_ms=10_000, expiry_offset_ms=3_600_000)
        def _ok(pkt):
            t_done = self.now + 9_500  # 500 ms before reassessment_deadline_ts
            return {'status': 'ok', 'handover': tp03._make_handover('b_ok', 'HYPEUSDT', 'opp_hype_new', t_done), 'completed_ms': t_done}
        worker = self._make_worker(runtime, _ok)
        res = worker.process_targeted_c04_refreshes(_ok, now_ms=self.now + 2_000)
        self.assertEqual(res[0]['status'], 'updated_shadow_plan')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 1)

    def test_2_refresh_exactly_at_reassessment_deadline_rejected(self):
        """Authoritative semantics: now_ms >= reassessment_deadline_ts is expired."""
        runtime, pid, _ = self._setup_watch_plan(reassess_offset_ms=10_000, expiry_offset_ms=3_600_000)
        def _at_dl(pkt):
            t_done = self.now + 10_000  # exactly at reassessment_deadline_ts
            return {'status': 'ok', 'handover': tp03._make_handover('b_at_dl', 'HYPEUSDT', 'opp_hype_new', t_done), 'completed_ms': t_done}
        worker = self._make_worker(runtime, _at_dl)
        res = worker.process_targeted_c04_refreshes(_at_dl, now_ms=self.now + 2_000)
        self.assertEqual(res[0]['status'], 'rejected')
        self.assertEqual(res[0]['reason'], 'reassessment_deadline_expired_during_refresh')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)

    def test_3_and_4_devultra_repro_500ms_after_reassessment_deadline_while_entry_expiry_valid(self):
        """Exact DevUltra reproduction: +500 ms past reassessment_deadline_ts while entry_expiry_ts is still valid."""
        runtime, pid, _ = self._setup_watch_plan(reassess_offset_ms=10_000, expiry_offset_ms=3_600_000)
        def _late(pkt):
            t_done = self.now + 10_500  # +500 ms after reassessment_deadline_ts; entry_expiry_ts is +3,600,000
            return {'status': 'ok', 'handover': tp03._make_handover('b_late', 'HYPEUSDT', 'opp_hype_new', t_done), 'completed_ms': t_done}
        worker = self._make_worker(runtime, _late)
        res = worker.process_targeted_c04_refreshes(_late, now_ms=self.now + 2_000)
        self.assertEqual(res[0]['status'], 'rejected')
        self.assertEqual(res[0]['reason'], 'reassessment_deadline_expired_during_refresh')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)
        # Verify original plan was NOT permanently suppressed for a genuinely new future reassessment once revised/eligible
        prec = runtime.store.get_plan(pid)
        self.assertEqual(prec['state'], 'MONITOR_ONLY')

    def test_5_entry_expiry_passed_rejected(self):
        runtime, pid, _ = self._setup_watch_plan(reassess_offset_ms=20_000, expiry_offset_ms=10_000)
        def _after_exp(pkt):
            t_done = self.now + 10_500  # past entry_expiry_ts
            return {'status': 'ok', 'handover': tp03._make_handover('b_exp', 'HYPEUSDT', 'opp_hype_new', t_done), 'completed_ms': t_done}
        worker = self._make_worker(runtime, _after_exp)
        res = worker.process_targeted_c04_refreshes(_after_exp, now_ms=self.now + 2_000)
        self.assertEqual(res[0]['status'], 'rejected')
        self.assertEqual(res[0]['reason'], 'plan_expired_during_refresh')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)

    def test_6_deadline_passes_between_research_completion_and_final_persistence(self):
        """Research finishes before deadline, but clock crosses reassessment_deadline_ts before final SQLite commit."""
        runtime, pid, _ = self._setup_watch_plan(reassess_offset_ms=10_000, expiry_offset_ms=3_600_000)
        def _on_time(pkt):
            t_done = self.now + 9_800  # completes 200 ms BEFORE deadline
            return {'status': 'ok', 'handover': tp03._make_handover('b_between', 'HYPEUSDT', 'opp_hype_new', t_done), 'completed_ms': t_done}
        worker = self._make_worker(runtime, _on_time)
        # Simulate final persistence occurring 500 ms after reassessment_deadline_ts
        worker.persist_now_fn = lambda _base: self.now + 10_500
        res = worker.process_targeted_c04_refreshes(_on_time, now_ms=self.now + 2_000)
        self.assertEqual(res[0]['status'], 'rejected')
        self.assertEqual(res[0]['reason'], 'reassessment_deadline_expired_at_persist')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)

    def test_queued_host_proposals_are_consumed_without_an_inline_compiler(self):
        runtime, _, req = self._setup_watch_plan()
        rid = req['request_id']
        claimant = 'isolated-openbot-host'
        claim = runtime.store.claim_host_request(rid, claimant=claimant, ts_ms=self.now + 1_500)
        done = self.now + 2_000
        handover = tp03._make_handover('b_queued', 'HYPEUSDT', 'opp_hype_new', done)
        plan = tp03._make_prepare_plan('b_queued', 'opp_hype_new', 'HYPEUSDT', done)
        worker = wk.C05WorkerLoop(runtime)
        try:
            self.assertIn('"plans"', wk.render_host_prompt(runtime.store.get_host_request(rid)))
            queued = worker.queue_host_response(
                rid, {'status': 'ok', 'handover': handover, 'plans': [plan]},
                expected_claim_epoch=claim['claim_epoch'], expected_claimant=claimant, now_ms=done,
            )
            self.assertEqual(queued['status'], 'queued')
            applied = worker._process_submitted_responses(done)
            self.assertEqual(applied[0]['status'], 'updated_shadow_plan')
            self.assertTrue(applied[0]['applied'])
            self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 1)
            self.assertEqual(runtime.store.get_host_request(rid)['status'], 'completed')
        finally:
            worker.close()

    def test_deadline_crossed_during_final_writes_rolls_back_handover(self):
        runtime, pid, _ = self._setup_watch_plan()
        done = self.now + 9_500
        handover = tp03._make_handover('b_rollback', 'HYPEUSDT', 'opp_hype_new', done)
        worker = self._make_worker(runtime)
        times = iter((done, done, self.now + 10_000, self.now + 10_001))
        worker.persist_now_fn = lambda _: next(times)
        try:
            result = worker.process_targeted_c04_refreshes(
                lambda _: {'status': 'ok', 'handover': handover, 'completed_ms': done},
                now_ms=self.now + 2_000,
            )[0]
            self.assertEqual(result['reason'], 'reassessment_deadline_expired_at_persist')
            self.assertEqual(runtime.store.list_plans(states=('ARMED',)), [])
            self.assertEqual(runtime.store.get_plan(pid)['state'], 'MONITOR_ONLY')
            self.assertIsNone(runtime.store.get_handover_intake(handover['bundle_id']))
        finally:
            worker.close()

    def test_active_reservations_enforce_portfolio_and_cluster_memberships(self):
        runtime = rt.C05Runtime(self.db)
        candidates = [
            ('BTCUSDT', ['btc', 'common'], 350),
            ('ETHUSDT', ['eth', 'common'], 200),
            ('SOLUSDT', ['sol'], 450),
            ('XRPUSDT', ['xrp'], 250),
            ('BNBUSDT', ['btc'], 200),
        ]
        records = []
        for index, (symbol, clusters, risk) in enumerate(candidates):
            bundle = f'b_risk_{index}'
            plan = tp03._make_prepare_plan(bundle, f'opp_{index}', symbol, self.now, max_risk_usd=risk)
            plan['plan_id'] = f'plan_risk_{index}'
            plan['cluster_ids'] = clusters
            result = runtime.store.commit_handover_plans(
                bundle_id=bundle, c04_run_id=bundle, state_revision=None, plans=[plan], ts_ms=self.now,
            )
            records.append(runtime.store.get_plan(result['plan_ids'][0]))
        self.assertEqual(runtime.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'], 0)
        self.assertTrue(runtime.portfolio.try_reserve_for_entry(records[0], ts_ms=self.now)['reserved'])
        overlap = runtime.portfolio.try_reserve_for_entry(records[1], ts_ms=self.now)
        self.assertEqual(overlap['reason'], 'cluster_risk_cap_exceeded')
        self.assertEqual(overlap['cluster_id'], 'common')
        self.assertTrue(runtime.portfolio.try_reserve_for_entry(records[2], ts_ms=self.now)['reserved'])
        shared = runtime.portfolio.try_reserve_for_entry(records[4], ts_ms=self.now)
        self.assertEqual(shared['reason'], 'cluster_risk_cap_exceeded')
        self.assertEqual(shared['cluster_id'], 'btc')
        aggregate = runtime.portfolio.try_reserve_for_entry(records[3], ts_ms=self.now)
        self.assertEqual(aggregate['reason'], 'portfolio_risk_cap_exceeded')
        summary = runtime.portfolio.risk_capacity_summary()
        self.assertEqual(summary['active_portfolio_risk_usd'], 800)
        self.assertEqual(summary['cluster_risk']['common']['active_risk_usd'], 350)

    def test_7_async_host_response_path_enforces_reassessment_deadline(self):
        """Asynchronous submit_host_response path enforces the exact same reassessment_deadline_ts."""
        runtime, pid, req = self._setup_watch_plan(reassess_offset_ms=10_000, expiry_offset_ms=3_600_000)
        rid = req['request_id']
        cl = runtime.store.claim_host_request(rid, claimant='openbot-host', ts_ms=self.now + 2_000)
        worker = self._make_worker(runtime)
        t_late = self.now + 10_500
        out = worker.submit_host_response(
            rid,
            response={'status': 'ok', 'handover': tp03._make_handover('b_async_late', 'HYPEUSDT', 'opp_hype_new', t_late), 'completed_ms': t_late},
            expected_claim_epoch=cl['claim_epoch'],
            expected_claimant='openbot-host',
            now_ms=self.now + 9_000,  # even if caller passes earlier now_ms, completed_ms > deadline must reject!
        )
        self.assertEqual(out['status'], 'rejected')
        self.assertEqual(out['reason'], 'reassessment_deadline_expired_during_refresh')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)


class TestP03HF1FinalPersistenceFencing(unittest.TestCase):
    """FIX02: Atomic SQLite pre-commit fencing when state mutates between validation and final commit."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.td.name) / 'hf1_fencing.sqlite3'
        self.now = 1_800_000_000_000

    def tearDown(self):
        self.td.cleanup()

    def _run_with_mid_compile_mutation(self, mutate_fn, *, bundle_id='b_fence'):
        runtime = rt.C05Runtime(self.db)
        ho0 = tp03._make_handover('b_init', 'HYPEUSDT', 'opp_hype', self.now)
        watch = tp03._make_watch_only_hype_plan('b_init', 'opp_hype', self.now)
        ing0 = runtime.ingest_handover(ho0, compiler_fn=lambda b: [watch], c05_decision_ms=self.now, ts_ms=self.now)
        pid = ing0['plan_ids'][0]
        req = runtime.tier3.request_targeted_c04_refresh_for_plan(pid, reason='material_reprice', now_ms=self.now + 1_000)
        rid = req['request_id']
        cl = runtime.store.claim_host_request(rid, claimant='worker-a', ts_ms=self.now + 2_000)

        def _mutating_compiler(batch):
            if callable(mutate_fn):
                mutate_fn(runtime, pid, rid, cl['claim_epoch'])
            return [tp03._make_prepare_plan(batch['bundle_id'], 'opp_hype_new', 'HYPEUSDT', batch['shared_context']['c05_decision_ms'])]

        worker = wk.C05WorkerLoop(runtime, compiler_fn=_mutating_compiler)
        t_ok = self.now + 3_000
        out = worker.submit_host_response(
            rid,
            response={'status': 'ok', 'handover': tp03._make_handover(bundle_id, 'HYPEUSDT', 'opp_hype_new', t_ok), 'completed_ms': t_ok},
            expected_claim_epoch=cl['claim_epoch'],
            expected_claimant='worker-a',
            now_ms=t_ok,
        )
        return runtime, pid, rid, cl['claim_epoch'], out

    def test_1_plan_revision_changes_before_final_persistence(self):
        def _bump_rev(runtime, pid, _rid, _ep):
            with runtime.store._tx() as conn:
                conn.execute('UPDATE plans SET plan_revision = plan_revision + 1 WHERE plan_id=?', (pid,))
        runtime, _pid, _rid, _ep, out = self._run_with_mid_compile_mutation(_bump_rev)
        self.assertEqual(out['status'], 'rejected')
        self.assertEqual(out['reason'], 'plan_revision_changed_at_persist')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)

    def test_2_claim_epoch_changes_before_final_persistence(self):
        def _bump_epoch(runtime, _pid, rid, _ep):
            with runtime.store._tx() as conn:
                conn.execute("UPDATE host_requests SET claim_epoch = claim_epoch + 1, claimant = 'worker-b' WHERE request_id=?", (rid,))
        runtime, _pid, _rid, _ep, out = self._run_with_mid_compile_mutation(_bump_epoch)
        self.assertEqual(out['status'], 'rejected')
        self.assertIn('stale_claim', out['reason'])
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)

    def test_3_plan_superseded_before_final_persistence(self):
        def _supersede(runtime, pid, _rid, _ep):
            runtime.store.transition_plan(pid, 'SUPERSEDED', reason='newer_run_superseded', ts_ms=self.now + 2_500)
        runtime, _pid, _rid, _ep, out = self._run_with_mid_compile_mutation(_supersede)
        self.assertEqual(out['status'], 'rejected')
        self.assertIn('plan_state_changed_at_persist:SUPERSEDED', out['reason'])
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)

    def test_4_duplicate_refresh_response_rejected(self):
        runtime, _pid, rid, ep, out1 = self._run_with_mid_compile_mutation(None, bundle_id='b_dup_1')
        self.assertEqual(out1['status'], 'updated_shadow_plan')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 1)
        # Second / duplicate response for same request_id must be rejected cleanly
        worker = wk.C05WorkerLoop(
            runtime,
            compiler_fn=lambda b: [tp03._make_prepare_plan(b['bundle_id'], 'opp_hype_dup', 'HYPEUSDT', b['shared_context']['c05_decision_ms'])],
        )
        t_dup = self.now + 4_000
        out2 = worker.submit_host_response(
            rid,
            response={'status': 'ok', 'handover': tp03._make_handover('b_dup_2', 'HYPEUSDT', 'opp_hype_dup', t_dup), 'completed_ms': t_dup},
            expected_claim_epoch=ep,
            expected_claimant='worker-a',
            now_ms=t_dup,
        )
        self.assertEqual(out2['status'], 'already_finalized')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 1)

    def test_5_risk_capacity_exhausted_before_final_persistence(self):
        def _exhaust_cap(runtime, _pid, _rid, _ep):
            with runtime.store._tx() as conn:
                conn.execute(
                    "INSERT INTO portfolio_reservations(reservation_id, plan_id, exposure_lineage_id, symbol, cluster_id, conflict_group, reserved_risk_usd, status, updated_ms) "
                    "VALUES('rsv-full', 'p-other', 'lin-other', 'BTCUSDT', 'cl_btc', NULL, 950.0, 'ACTIVE', ?)",
                    (self.now + 2_500,),
                )
        runtime, _pid, _rid, _ep, out = self._run_with_mid_compile_mutation(_exhaust_cap)
        self.assertEqual(out['status'], 'rejected')
        self.assertEqual(out['reason'], 'portfolio_capacity_exhausted_at_persist')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 0)

    def test_6_valid_unchanged_state_permits_successful_persistence(self):
        runtime, _pid, _rid, _ep, out = self._run_with_mid_compile_mutation(None, bundle_id='b_clean_ok')
        self.assertEqual(out['status'], 'updated_shadow_plan')
        self.assertEqual(len(runtime.store.list_plans(states=('ARMED',))), 1)


if __name__ == '__main__':
    unittest.main()
