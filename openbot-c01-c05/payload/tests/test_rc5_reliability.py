"""RC5 WP6 + Consultation Reliability verification suite.

Covers:
- D-13 / §35: Bounded worker memory (eliminated `history` leak + future/cache pruning) with tracemalloc soak
- D-09 / §36: Single-instance PID lockfile guard, duplicate exit code 10, dead/reused-PID stale recovery, clean shutdown
- D-09 / §38: Flushed bounded rotating structured JSONL logging with secret redaction
- D-11 / A2 / §37: Fresh evaluation timestamps eliminating ETHUSDT 523ms PLAN_ARMED/STATE_CANCELLED inversion
- §39: Compact material-decision evidence persistence, bounded retention, size cap, RC4 DB copy migration
- D-18 / A4 / §20: Zero consultation_budget churn while a Tier 3 request is pending/claimed/response_queued
- D-19 / §19-§20: Real thread_id registration without fabrication + accurate turn_count check on pkg03 DB copy
- §40: Compound scenarios #2, #3, #6, #9 preserving atomic transitions, fencing, durable queue, reservations, execution_authorized=False
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest

ROOT = Path(__file__).resolve().parents[1]
RT = ROOT / 'runtime'
if str(RT) not in sys.path:
    sys.path.insert(0, str(RT))
PKG_ROOT = ROOT.parent
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

import c05_decision_evidence as dec_ev
import c05_logging as c05_log
import c05_runtime as cr
import c05_state_store as st_mod
import c05_worker as cw
import install_release

PKG03_DB = Path(
    r'C:\Users\User\OpenBot\Shared\rc5_scratch\diag\pkg03'
    r'\05_C05_COMPILATION_AND_MONITORING\db_snapshots\c05.sqlite3'
)


def _valid_plan(
    bundle_id: str,
    opp_id: str,
    symbol: str,
    dec_ms: int,
    *,
    plan_id: str | None = None,
    direction: str = 'long',
    entry: float = 100.0,
    stop: float = 98.0,
    target: float = 108.0,
    risk_usd: float = 100.0,
    notional_usd: float = 4000.0,
    cluster_id: str = 'majors',
    btc_sens: str = 'high_positive',
    cooldown_ms: int = 900_000,
) -> dict:
    pid = plan_id or f'c05p-{opp_id}'
    return {
        'schema': 'openbot-c05-plan-v2',
        'plan_id': pid,
        'bundle_id': bundle_id,
        'opportunity_id': opp_id,
        'scenario_id': f'{opp_id}_s1',
        'symbol': symbol,
        'direction': direction,
        'disposition': 'prepare',
        'cluster_id': cluster_id,
        'hypothesis': f'{symbol} test setup',
        'rationale': 'WP6 reliability test fixture',
        'execution_authorized': False,
        'clocks': {
            'entry_expiry_ts': dec_ms + 3_600_000,
            'reassessment_deadline_ts': dec_ms + 1_800_000,
            'position_management_horizon_ts': dec_ms + 7_200_000,
        },
        'entry_policy': {
            'style': 'pullback',
            'region_low': entry,
            'region_high': entry + 1.0,
            'limit_price': entry,
            'allow_elastic_repricing': False,
            'missed_move_cancel': {
                'max_chase_level': entry + 4.0,
                'min_remaining_r_ratio': 1.2,
            },
        },
        'stops_and_targets': {
            'invalidation_level': stop,
            'stop_level': stop,
            'target_levels': [target],
        },
        'sizing_and_costs': {
            'order_type': 'limit',
            'reference_notional_usd': notional_usd,
            'max_dollar_risk_usd': risk_usd,
            'assumed_maker_bps': 2,
            'assumed_taker_bps': 5,
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
        },
        'metrics': [
            {'id': 'px', 'capability': 'live.last', 'symbol': symbol, 'lane': None, 'max_age_ms': 300_000, 'required': True, 'params': {}},
        ],
        'confirmation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': str(entry)},
        'invalidation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'lt', 'value': str(stop)},
        'management_rules': [],
        'market_dependency_profile': {
            'btc_sensitivity': btc_sens,
            'eth_sensitivity': 'moderate_positive',
            'dependency_revision': 1,
        },
        'wake_triggers': {
            'adaptive_cooldown_ms': cooldown_ms,
            'material_change_bps': 50,
            'trigger_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': str(entry)},
        },
        'fallback_behavior': {
            'pre_entry_action': 'cancel_on_invalidation_or_expiry',
            'open_position_protective_action': 'hold_protective_stop',
        },
        'worker_autonomy': {'authorized_actions': ['HOLD', 'EXIT', 'MOVE_PROTECTION']},
    }


def _seed_plan(store: st_mod.C05StateStore, dec_ms: int, **kwargs) -> str:
    bundle_id = kwargs.pop('bundle_id', 'rc5-rel-bundle')
    opp_id = kwargs.pop('opp_id', 'opp-1')
    symbol = kwargs.pop('symbol', 'BTCUSDT')
    plan = _valid_plan(bundle_id, opp_id, symbol, dec_ms, **kwargs)
    res = store.commit_handover_plans(
        bundle_id=bundle_id,
        c04_run_id='c04-rel',
        state_revision=1,
        plans=[plan],
        ts_ms=dec_ms,
    )
    assert res['status'] in ('consumed', 'duplicate_ignored')
    return plan['plan_id']


class TestRC5Reliability(unittest.TestCase):
    # --- D-13 / §35: Unbounded memory leak fix & soak test ---
    def test_d13_bounded_memory_soak_and_cache_pruning(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt = cr.C05Runtime(str(db))
            _seed_plan(rt.store, now, opp_id='soak1', symbol='BTCUSDT', entry=999_999.0, stop=900_000.0, target=1_200_000.0)
            rt.hub.ingest_tick('BTCUSDT', last=100.0, observation_ms=now, available_ms=now)
            w = cw.C05WorkerLoop(
                rt,
                agent_id='agent-rc5-test',
                tier_intervals_s={'sentinel': 0.0, 'developing': 0.0, 'active': 0.0, 'decision_critical': 0.0},
            )
            try:
                # 1. Real SQLite WAL soak: warm up 50 ticks, measure tracemalloc delta across 150 real ticks
                w.run_continuous(max_ticks=50)
                tracemalloc.start(1)
                snap_before = tracemalloc.take_snapshot()
                out_real = w.run_continuous(max_ticks=200)
                snap_after = tracemalloc.take_snapshot()
                tracemalloc.stop()

                self.assertEqual(out_real['ticks_executed'], 200)
                self.assertIsNotNone(out_real['last_tick'])
                self.assertEqual(out_real['last_tick']['tick_number'], 200)
                self.assertLessEqual(out_real['recent_tick_stats_count'], 64)
                self.assertFalse(out_real['execution_authorized'])
                total_diff = sum(
                    st.size_diff for st in snap_after.compare_to(snap_before, 'lineno') if st.size_diff > 0
                )
                self.assertLess(total_diff, 512 * 1024, f'Unexpected heap growth on real ticks: {total_diff} bytes')

                # 2. Extended 3000-tick loop soak verifying run_continuous retains NO per-tick history list
                orig_run_once = w.run_once
                def _fast_tick():
                    w.ticks_executed += 1
                    s = {'tick_number': w.ticks_executed, 'pad': 'x' * 2048}
                    w.last_tick_summary = s
                    w._recent_tick_stats.append({'tick': w.ticks_executed})
                    return s
                w.run_once = _fast_tick
                tracemalloc.start(1)
                snap_l0 = tracemalloc.take_snapshot()
                out_loop = w.run_continuous(max_ticks=3200)
                snap_l1 = tracemalloc.take_snapshot()
                tracemalloc.stop()
                w.run_once = orig_run_once
                self.assertEqual(out_loop['ticks_executed'], 3200)
                self.assertEqual(out_loop['last_tick']['tick_number'], 3200)
                self.assertLessEqual(out_loop['recent_tick_stats_count'], 64)
                loop_diff = sum(
                    st.size_diff for st in snap_l1.compare_to(snap_l0, 'lineno') if st.size_diff > 0
                )
                # 3000 * 2KB would be >6 MB if history list still existed!
                self.assertLess(loop_diff, 512 * 1024, f'Unbounded loop history growth detected: {loop_diff} bytes')

                # Verify completed background futures are pruned and results deque is bounded at 128
                for i in range(200):
                    w._dispatch_bg(f'task-{i}', lambda _i=i: {'ok': True, 'i': _i})
                w._executor.shutdown(wait=True)
                self.assertEqual(len(w.pending_bg_keys()), 0)
                self.assertEqual(len(w._bg_futures), 0)
                self.assertLessEqual(len(w._bg_results), 128)
                drained = w.drain_bg_results()
                self.assertEqual(len(drained), 128)

                # Verify poll timestamp dicts prune inactive symbols/lanes once > 64 entries
                for i in range(100):
                    w._last_l2_refresh_ms[f'STALE{i}USDT'] = now
                    w._last_bar_poll_ms[(f'STALE{i}USDT', '1m')] = now
                    w._last_oih_poll_ms[(f'STALE{i}USDT', '5m')] = now
                w._prune_poll_caches({'all_symbols': ['BTCUSDT'], 'l2_symbols': [], 'bar_requirements': {}, 'oi_period_requirements': {}})
                self.assertLessEqual(len(w._last_l2_refresh_ms), 1)
                self.assertEqual(len(w._last_bar_poll_ms), 0)
                self.assertEqual(len(w._last_oih_poll_ms), 0)
            finally:
                if tracemalloc.is_tracing():
                    tracemalloc.stop()
                # Re-init executor safe? close() handles already-shutdown executor cleanly
                w.close()

    # --- D-09 / §36: Single-instance lock, duplicate prevention, stale & reused-PID recovery ---
    def test_d09_single_instance_lock_duplicate_stale_and_pid_reuse(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            st_mod.C05StateStore(db)
            lock_path = cw.WorkerInstanceLock.default_path_for_db(db)
            log_path = Path(td) / 'logs' / 'c05_worker.log'
            logger = c05_log.C05Logger(log_path)
            try:
                lock1 = cw.WorkerInstanceLock(lock_path, db_path=db, logger=logger)
                meta = lock1.acquire()
                self.assertEqual(meta['pid'], os.getpid())
                self.assertTrue(lock_path.is_file())

                # Second in-process acquisition must fail
                lock2 = cw.WorkerInstanceLock(lock_path, db_path=db, logger=logger)
                with self.assertRaises(cw.WorkerAlreadyRunningError):
                    lock2.acquire()

                # Real duplicate CLI subprocess MUST exit with EXIT_DUPLICATE_WORKER (10)
                proc = subprocess.run(
                    [sys.executable, str(RT / 'c05_worker.py'), 'run', '--db', str(db), '--max-ticks', '1'],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(proc.returncode, cw.EXIT_DUPLICATE_WORKER, proc.stdout + proc.stderr)
                parsed = json.loads(proc.stdout)
                self.assertEqual(parsed['status'], 'duplicate_worker_blocked')

                # Release cleanly -> sidecar metadata removed and OS lock re-acquirable (lockfile itself is never unlinked, RC5-F03)
                lock1.release()
                self.assertFalse(lock1.meta_path.exists())

                # Dead PID stale lockfile -> safely recovered
                lock_path.write_text(json.dumps({'pid': 99999999, 'token': 'dead', 'started_ms': 1}), encoding='utf-8')
                lock3 = cw.WorkerInstanceLock(lock_path, db_path=db, logger=logger)
                lock3.acquire()
                self.assertIsNotNone(lock3.recovered_stale_owner)
                self.assertEqual(lock3.recovered_stale_owner['stale_reason'], 'dead_pid')
                lock3.release()

                # Reused PID (alive PID with materially different OS create_time) -> safely recovered
                cur_ct = cw._get_process_create_time(os.getpid())
                if cur_ct is not None:
                    lock_path.write_text(
                        json.dumps({'pid': os.getpid(), 'token': 'old', 'started_ms': 1, 'create_time': cur_ct - 3600.0}),
                        encoding='utf-8',
                    )
                    lock4 = cw.WorkerInstanceLock(lock_path, db_path=db, logger=logger)
                    lock4.acquire()
                    self.assertEqual(lock4.recovered_stale_owner['stale_reason'], 'pid_reused_create_time_mismatch')
                    lock4.release()

                # Fresh CLI run succeeds, writes non-zero flushed log, and releases lock on exit
                proc_ok = subprocess.run(
                    [sys.executable, str(RT / 'c05_worker.py'), 'run', '--db', str(db), '--max-ticks', '1'],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
                self.assertFalse(lock1.meta_path.exists())
                self.assertTrue(log_path.is_file())
                self.assertGreater(log_path.stat().st_size, 0)
            finally:
                logger.close()

    # --- D-09 / §38: Bounded flushed rotating logs + secret redaction + launcher notes ---
    def test_d09_logging_flush_rotation_redaction_and_launcher(self):
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / 'c05_worker.log'
            secret_lit = 'super-secret-webhook-99887766'
            logger = c05_log.C05Logger(log_path, max_bytes=4096, backup_count=2, redact_literals=[secret_lit])
            try:
                logger.info(
                    'worker_start',
                    webhook_secret=secret_lit,
                    api_key='raw-api-key-val',
                    headers={'Authorization': 'Bearer tok12345', 'x-openbot-signature': 'sha256=' + 'a' * 64},
                    note=f'inline {secret_lit} and sha256={"b" * 64}',
                )
                # MUST be non-zero immediately without closing!
                self.assertGreater(log_path.stat().st_size, 0)
                raw = log_path.read_text(encoding='utf-8')
                self.assertNotIn(secret_lit, raw)
                self.assertNotIn('raw-api-key-val', raw)
                self.assertNotIn('tok12345', raw)
                self.assertNotIn('a' * 64, raw)
                self.assertNotIn('b' * 64, raw)
                self.assertIn(c05_log.REDACTED, raw)

                # Trigger rotation and verify bounded backup count
                for i in range(80):
                    logger.info('health_heartbeat', tick_number=i, pad='x' * 150)
                files = list(Path(td).glob('c05_worker.log*'))
                self.assertLessEqual(len(files), 3)
                self.assertGreaterEqual(len(files), 2)
            finally:
                logger.close()

            # Check c05_monitor.cmd and install_release._render_c05_launcher include lifecycle notes
            cmd_txt = (RT / 'c05_monitor.cmd').read_text(encoding='utf-8')
            self.assertIn('exit code 10', cmd_txt)
            launcher_txt = install_release._render_c05_launcher(Path(sys.executable)).decode('utf-8')
            self.assertIn('Single-instance', launcher_txt)
            self.assertIn('exit code 10', launcher_txt)

    # --- D-11 / A2 / §37: Fresh evaluation timestamp prevents ETHUSDT 523ms inversion ---
    def test_d11_fresh_eval_timestamp_prevents_armed_cancel_inversion(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            rt = cr.C05Runtime(str(db))
            w = cw.C05WorkerLoop(rt, agent_id='agent-rc5-test')
            armed_holder = {}
            orig_discover = rt.hub.discover_strategy_dependencies

            def _slow_discover(store):
                res = orig_discover(store)
                # Simulate blocking I/O during run_once while another thread arms ETHUSDT at fresh wall-clock time!
                if 'ts' not in armed_holder:
                    time.sleep(0.08)
                    t_arm = st_mod._now_ms()
                    pid = _seed_plan(
                        rt.store, t_arm, opp_id='eth-race', symbol='ETHUSDT',
                        direction='short', entry=1578.5, stop=1589.99, target=1549.78,
                    )
                    # Force cancellation inside step_tick using live price below invalidation/missed-move
                    rt.hub.ingest_tick('ETHUSDT', last=1595.0, observation_ms=t_arm, available_ms=t_arm)
                    armed_holder['ts'] = t_arm
                    armed_holder['pid'] = pid
                    time.sleep(0.05)
                return res

            rt.hub.discover_strategy_dependencies = _slow_discover
            try:
                step = w.run_once()
                self.assertIn('ts', armed_holder)
                self.assertGreaterEqual(step['evaluation_ms'], armed_holder['ts'])
                self.assertGreaterEqual(step['evaluation_ms'], step['cycle_started_ms'])
                # Verify any transition event on ETHUSDT is NEVER stamped earlier than PLAN_ARMED!
                import sqlite3
                con = sqlite3.connect(str(db))
                con.row_factory = sqlite3.Row
                evs = [dict(r) for r in con.execute('SELECT event_type, ts_ms FROM events WHERE plan_id=? ORDER BY rowid', (armed_holder['pid'],))]
                con.close()
                armed_ev = next(e for e in evs if e['event_type'] == 'PLAN_ARMED')
                for e in evs:
                    if e['event_type'] != 'PLAN_ARMED':
                        self.assertGreaterEqual(
                            e['ts_ms'], armed_ev['ts_ms'],
                            f'Timestamp inversion detected: {e} < {armed_ev}',
                        )
            finally:
                w.close()

    # --- §39 & D-19: RC4 DB copy migration, decision_evidence retention & pkg03 turn_count verification ---
    def test_s39_decision_evidence_migration_retention_and_pkg03_copy(self):
        with tempfile.TemporaryDirectory() as td:
            if PKG03_DB.is_file():
                db_copy = Path(td) / 'c05_copy.sqlite3'
                shutil.copy2(PKG03_DB, db_copy)
                for suf in ('-wal', '-shm'):
                    src_s = Path(str(PKG03_DB) + suf)
                    if src_s.is_file():
                        shutil.copy2(src_s, Path(str(db_copy) + suf))
                st = st_mod.C05StateStore(db_copy)
                # Confirm existing RC4 data intact + pkg03 turn_count=2/40 accurate + thread_id=null
                th = st.get_c05_thread_state()
                self.assertEqual(th['turn_count'], 2)
                self.assertEqual(th['context_compact_after_turns'], 40)
                self.assertIsNone(th['thread_id'])
                self.assertEqual(len(st.list_plans()), 8)
                self.assertEqual(len(st.list_decision_evidence(limit=50)), 0)
            else:
                db_copy = Path(td) / 'c05_new.sqlite3'
                st = st_mod.C05StateStore(db_copy)

            now = int(time.time() * 1000)
            pid = _seed_plan(st, now, opp_id='ev-test', symbol='SOLUSDT', entry=100.0, stop=98.0, target=108.0)
            # Transition automatically records compact decision evidence with distinct timestamps
            st.transition_plan(
                pid, 'CONDITION_SATISFIED', expected_revision=1, reason='region_and_confirmation_met',
                evaluation_ms=now + 100, ts_ms=now + 105,
                evidence={
                    'price_ref': 100.25,
                    'price_snapshot': {'last': 100.25, 'bid': 100.2, 'ask': 100.3},
                    'metrics': {'sol_v4_delta': 0.12},
                    'evidence_timestamps': {'observation_end_ms': now, 'available_ms': now + 50},
                    'source_refs': [{'source': 'collector_v4', 'lane': '5m'}],
                },
            )
            st.revise_plan_in_place(
                pid, expected_revision=2, updates={'rationale': 'updated thesis'},
                reason='minor refinement', evaluation_ms=now + 200, ts_ms=now + 205,
            )
            evs = st.list_decision_evidence(plan_id=pid)
            self.assertEqual([e['decision_kind'] for e in evs], ['confirmation', 'material_revision'])
            self.assertEqual(evs[0]['observation_end_ms'], now)
            self.assertEqual(evs[0]['available_ms'], now + 50)
            self.assertEqual(evs[0]['evaluation_ms'], now + 100)
            self.assertEqual(evs[0]['ts_ms'], now + 105)
            self.assertAlmostEqual(evs[0]['price_ref'], 100.25)

            # Bounded retention
            for i in range(80):
                st.record_decision_evidence(
                    dec_ev.build_decision_evidence('confirmation', plan_id=pid, reason=f'r{i}', extra={'big': 'z' * 5000}),
                    max_rows=50,
                    ts_ms=now + 1000 + i,
                )
            import sqlite3
            con = sqlite3.connect(str(db_copy))
            cnt = con.execute('SELECT COUNT(*) FROM decision_evidence').fetchone()[0]
            con.close()
            self.assertEqual(cnt, 50)

            # Size ceiling check trims extra/metrics without dropping core fields
            huge = dec_ev.build_decision_evidence(
                'cancelled', plan_id=pid, plan_revision=3, reason='missed_move',
                price=101.0, metrics={f'm{i}': i for i in range(24)},
                extra={f'e{i}': 'x' * 190 for i in range(16)},
            )
            self.assertEqual(huge['decision_kind'], 'cancelled')
            self.assertEqual(huge['plan_id'], pid)
            self.assertLessEqual(len(json.dumps(huge, separators=(',', ':'))), dec_ev.MAX_EVIDENCE_JSON_BYTES)

    # --- D-18 / A4 / §20: Consultation budget zero churn ---
    def test_d18_consultation_budget_zero_churn_while_active(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt = cr.C05Runtime(str(db))
            pid = _seed_plan(rt.store, now, opp_id='hype-churn', symbol='HYPEUSDT', direction='short', entry=69.35, stop=70.05, target=66.68)
            rt.hub.ingest_tick('HYPEUSDT', last=69.25, observation_ms=now, available_ms=now)
            w = cw.C05WorkerLoop(rt, agent_id='agent-rc5-test')
            try:
                # First enqueue reserves 1 budget row
                e1 = w.enqueue_tier3_for_host(pid, reason='authored_wake_expr', episode_key='wake_expr', now_ms=now + 100)
                self.assertEqual(e1['status'], 'enqueued')

                # Repeat enqueue 10x across ticks while pending, claimed, and response_queued
                for i in range(4):
                    dup = w.enqueue_tier3_for_host(pid, reason='authored_wake_expr', episode_key='wake_expr', now_ms=now + 200 + i * 3000)
                    self.assertEqual(dup['status'], 'duplicate_in_flight')
                cl = rt.store.claim_host_request(e1['request_id'], claimant='jackal-c05-shared', ts_ms=now + 15_000)
                for i in range(4):
                    dup = w.enqueue_tier3_for_host(pid, reason='authored_wake_expr', episode_key='wake_expr', now_ms=now + 16_000 + i * 3000)
                    self.assertEqual(dup['status'], 'duplicate_in_flight')
                w.queue_host_response(e1['request_id'], {'action': 'continue', 'reason': 'ok'}, expected_claim_epoch=cl['claim_epoch'], now_ms=now + 30_000)
                for i in range(2):
                    dup = w.enqueue_tier3_for_host(pid, reason='authored_wake_expr', episode_key='wake_expr', now_ms=now + 31_000 + i * 3000)
                    self.assertEqual(dup['status'], 'duplicate_in_flight')

                # Also verify tier2_shock routing skips budget reservation when Tier 3 already active
                t2 = w.enqueue_tier2_for_host(shock_summary='shock', btc_move_bps=250.0, eth_move_bps=200.0, now_ms=now + 35_000)
                cl2 = rt.store.claim_host_request(t2['request_id'], claimant='jackal-c05-shared', ts_ms=now + 35_100)
                sub2 = w.submit_host_response(
                    t2['request_id'],
                    {'what_changed': 'jump', 'why_it_matters': 'test', 'per_plan_routing': {pid: 'trigger_tier3_reassessment'}},
                    expected_claim_epoch=cl2['claim_epoch'],
                    now_ms=now + 35_200,
                )
                self.assertEqual(sub2['enqueued_tier3'][0]['status'], 'duplicate_in_flight')

                import sqlite3
                con = sqlite3.connect(str(db))
                rows = con.execute('SELECT status FROM consultation_budget').fetchall()
                con.close()
                self.assertEqual(len(rows), 1, f'Expected 1 budget row (zero churn), got {rows}')
                self.assertEqual(rows[0][0], 'RESERVED')

                # Verify P0 reserve capacity still enforced (non-P0 cannot consume P0 reserve)
                r_p2 = rt.store.reserve_consultation_budget(
                    priority='P2', plan_id=pid, est_tokens=900_000, est_usd=9.0,
                    max_tokens_24h=1_000_000, max_usd_24h=10.0, p0_reserve_fraction=0.20, ts_ms=now + 36_000,
                )
                self.assertFalse(r_p2['approved'])
                self.assertEqual(r_p2['reason'], 'non_reserve_budget_exhausted')
                r_p0 = rt.store.reserve_consultation_budget(
                    priority='P0', plan_id=pid, est_tokens=150_000, est_usd=1.5,
                    max_tokens_24h=1_000_000, max_usd_24h=10.0, p0_reserve_fraction=0.20, ts_ms=now + 36_000,
                )
                self.assertTrue(r_p0['approved'])
            finally:
                w.close()

    # --- D-19: real thread_id persistence (no fabrication) + rotation tracking ---
    def test_d19_thread_id_registration_and_no_fabrication(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt = cr.C05Runtime(str(db))
            pid = _seed_plan(rt.store, now, opp_id='th1', symbol='BTCUSDT')
            rt.hub.ingest_tick('BTCUSDT', last=100.1, observation_ms=now, available_ms=now)
            w = cw.C05WorkerLoop(rt, agent_id='agent-rc5-test')
            try:
                # Whitespace-only thread_id is ignored (never fabricated)
                st0 = rt.store.update_c05_thread_state(thread_id='   ', context_compact_after_turns=2)
                self.assertIsNone(st0['thread_id'])
                self.assertEqual(st0['thread_generation'], 0)

                # Real thread_id supplied via host_meta persists on queue + submit
                e1 = w.enqueue_tier3_for_host(pid, reason='t1', episode_key='e1', now_ms=now + 100)
                cl1 = rt.store.claim_host_request(e1['request_id'], claimant='jackal-c05-shared', ts_ms=now + 200)
                w.queue_host_response(
                    e1['request_id'], {'action': 'continue', 'reason': 'ok'},
                    host_meta={'claimant': 'jackal-c05-shared', 'thread_id': 'conv-real-abc'},
                    expected_claim_epoch=cl1['claim_epoch'], now_ms=now + 300,
                )
                th1 = rt.store.get_c05_thread_state()
                self.assertEqual(th1['thread_id'], 'conv-real-abc')
                self.assertEqual(th1['thread_generation'], 1)
                step = w.run_once(now_ms=now + 400)
                self.assertEqual(step['submitted_responses'][0]['outcome'], 'applied')
                th2 = rt.store.get_c05_thread_state()
                self.assertEqual(th2['thread_id'], 'conv-real-abc')
                self.assertEqual(th2['turn_count'], 1)
                self.assertFalse(th2['needs_thread_rotation'])

                # Second turn hits compact_after_turns=2 -> needs_thread_rotation=True
                rt.tier3._last_wake_by_plan.clear()
                rt.store.set_meta('tier3_wake_cooldowns', {})
                e2 = w.enqueue_tier3_for_host(pid, reason='t2', episode_key='e2', now_ms=now + 500)
                cl2 = rt.store.claim_host_request(e2['request_id'], claimant='jackal-c05-shared', ts_ms=now + 600)
                w.submit_host_response(
                    e2['request_id'], {'action': 'continue', 'reason': 'ok2'},
                    host_meta={'claimant': 'jackal-c05-shared', 'thread_id': 'conv-real-abc'},
                    expected_claim_epoch=cl2['claim_epoch'], now_ms=now + 700,
                )
                th3 = rt.store.get_c05_thread_state()
                self.assertEqual(th3['turn_count'], 2)
                self.assertTrue(th3['needs_thread_rotation'])
                self.assertEqual(th3['thread_generation'], 1)
            finally:
                w.close()

    # --- §40 Compound Scenarios #2, #3, #6, #9 ---
    def test_compound_scenario_2_revision_while_consult_in_flight(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt = cr.C05Runtime(str(db))
            pid = _seed_plan(rt.store, now, opp_id='cs2', symbol='BTCUSDT')
            rt.hub.ingest_tick('BTCUSDT', last=100.2, observation_ms=now, available_ms=now)
            w = cw.C05WorkerLoop(rt, agent_id='agent-rc5-test')
            try:
                enq = w.enqueue_tier3_for_host(pid, reason='check', episode_key='ep-cs2', now_ms=now + 100)
                cl = rt.store.claim_host_request(enq['request_id'], claimant='jackal-c05-shared', ts_ms=now + 200)
                # Strategy revised while consultation is in flight (rev 1 -> 2)
                rt.store.revise_plan_in_place(pid, expected_revision=1, updates={'rationale': 'revised'}, reason='in-flight revision', ts_ms=now + 300)
                res = w.submit_host_response(
                    enq['request_id'], {'action': 'suspend', 'reason': 'stale'},
                    expected_claim_epoch=cl['claim_epoch'], now_ms=now + 400,
                )
                self.assertEqual(res['status'], 'rejected')
                self.assertFalse(res['applied'])
                self.assertEqual(rt.store.get_plan(pid)['plan_revision'], 2)
                self.assertEqual(rt.store.get_plan(pid)['state'], 'ARMED')
                kinds = [e['decision_kind'] for e in rt.store.list_decision_evidence(plan_id=pid)]
                self.assertIn('consultation_triggered', kinds)
                self.assertIn('material_revision', kinds)
                self.assertIn('consultation_rejected', kinds)
            finally:
                w.close()

    def test_compound_scenario_3_crash_restart_with_open_sim_position(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            lock_path = cw.WorkerInstanceLock.default_path_for_db(db)
            now = int(time.time() * 1000)
            rt1 = cr.C05Runtime(str(db))
            pid = _seed_plan(rt1.store, now, opp_id='cs3', symbol='BTCUSDT', entry=100.0, stop=98.0, target=108.0)
            prec = rt1.store.get_plan(pid)
            rt1.portfolio.try_reserve_for_entry(prec, ts_ms=now + 50)
            rt1.shadow.open_or_fill_position(
                plan_id=pid, event_id='fill-cs3', fill_price=100.0,
                fill_notional_usd=4000.0, target_notional_usd=4000.0,
                stop_level=98.0, is_maker=True, slippage_model='passive_limit', slippage_bps=0.0, ts_ms=now + 100,
            )
            # Simulate crashed worker leaving dead PID lockfile
            lock_path.write_text(json.dumps({'pid': 99999998, 'token': 'crashed', 'started_ms': now}), encoding='utf-8')
            lock = cw.WorkerInstanceLock(lock_path, db_path=db)
            lock.acquire()
            try:
                rt2 = cr.C05Runtime(str(db))
                w2 = cw.C05WorkerLoop(rt2, agent_id='agent-rc5-test')
                try:
                    self.assertIsNotNone(lock.recovered_stale_owner)
                    self.assertEqual(w2.current_monitoring_tier(), 'decision_critical')
                    pos = rt2.store.get_open_position(pid)
                    self.assertIsNotNone(pos)
                    self.assertEqual(pos['status'], 'OPEN')
                    # Terminal non-closed transition blocked while position OPEN
                    with self.assertRaises(st_mod.C05StateError):
                        rt2.store.transition_plan(pid, 'CANCELLED', reason='must fail')
                finally:
                    w2.close()
            finally:
                lock.release()

    def test_compound_scenario_6_delayed_response_during_critical_market_change(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt = cr.C05Runtime(str(db))
            pid = _seed_plan(rt.store, now, opp_id='cs6', symbol='BTCUSDT', entry=100.0, stop=98.0, target=108.0)
            rt.hub.ingest_tick('BTCUSDT', last=100.1, observation_ms=now, available_ms=now)
            w = cw.C05WorkerLoop(rt, agent_id='agent-rc5-test')
            try:
                enq = w.enqueue_tier3_for_host(pid, reason='pre_shock', episode_key='ep-cs6', now_ms=now + 100)
                cl = rt.store.claim_host_request(enq['request_id'], claimant='jackal-c05-shared', ts_ms=now + 200)
                # Critical market change: regime shock + sharp price drop
                rt.store.register_market_shock('BTC flash drop -3%', detected_ms=now + 300)
                rt.hub.ingest_tick('BTCUSDT', last=97.0, observation_ms=now + 400, available_ms=now + 400)
                res = w.submit_host_response(
                    enq['request_id'], {'action': 'continue', 'reason': 'delayed continue'},
                    expected_claim_epoch=cl['claim_epoch'], now_ms=now + 500,
                )
                self.assertEqual(res['status'], 'rejected')
                self.assertFalse(res['applied'])
                self.assertFalse(res['execution_authorized'])
            finally:
                w.close()

    def test_compound_scenario_9_restart_with_pending_responses_and_reservations(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            now = int(time.time() * 1000)
            rt1 = cr.C05Runtime(str(db), max_portfolio_risk_usd=500.0, max_cluster_risk_usd=300.0)
            pid = _seed_plan(rt1.store, now, opp_id='cs9', symbol='BTCUSDT', risk_usd=150.0, notional_usd=6000.0)
            prec = rt1.store.get_plan(pid)
            resv = rt1.portfolio.try_reserve_for_entry(prec, ts_ms=now + 50)
            self.assertTrue(resv['reserved'])
            rt1.hub.ingest_tick('BTCUSDT', last=100.1, observation_ms=now, available_ms=now)
            w1 = cw.C05WorkerLoop(rt1, agent_id='agent-rc5-test')
            enq = w1.enqueue_tier3_for_host(pid, reason='before_restart', episode_key='ep-cs9', now_ms=now + 100)
            cl = rt1.store.claim_host_request(enq['request_id'], claimant='jackal-c05-shared', ts_ms=now + 200)
            w1.queue_host_response(
                enq['request_id'], {'action': 'suspend', 'reason': 'restart apply'},
                expected_claim_epoch=cl['claim_epoch'], now_ms=now + 300,
            )
            w1.close()

            # Restart worker 2 on same DB
            rt2 = cr.C05Runtime(str(db), max_portfolio_risk_usd=500.0, max_cluster_risk_usd=300.0)
            w2 = cw.C05WorkerLoop(rt2, agent_id='agent-rc5-test')
            try:
                self.assertAlmostEqual(rt2.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'], 150.0)
                t_apply = now + 500
                rt2.hub.ingest_tick('BTCUSDT', last=100.2, observation_ms=t_apply, available_ms=t_apply)
                step = w2.run_once(now_ms=t_apply)
                self.assertEqual(len(step['submitted_responses']), 1)
                self.assertTrue(step['submitted_responses'][0]['applied'])
                self.assertEqual(rt2.store.get_plan(pid)['state'], 'SUSPENDED')
                self.assertFalse(step['execution_authorized'])
                # Reservation still tracked consistently (not silently wiped on restart or suspend)
                self.assertAlmostEqual(rt2.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'], 150.0)
            finally:
                w2.close()


if __name__ == '__main__':
    unittest.main()
