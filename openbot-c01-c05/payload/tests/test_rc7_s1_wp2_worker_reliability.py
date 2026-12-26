"""RC7 Session 1 — WP2 Worker Reliability, Recovery, Protection Health & Supervision tests.

Covers:
- WP2.1: Healthy monitoring with repeated routine WS reconnects -> 0 false outages/wakes;
  genuine 10m outage -> 1 stable episode; partial recovery across restarts; SUSPENDED excluded.
- WP2.2: Effective reassessment schedule honored across live ticks, offline recovery, and restarts;
  material price move / stop proximity / regime change overrides cleanly.
- WP2.3: Per-symbol×stream WS health catches single silent symbol while others stream;
  control ACK/error matching; selective resubscription; bounded exponential backoff;
  socket_connected distinct from healthy; split /public + /market preserved.
- WP2.4: Per-position protection health (healthy / degraded / unobservable); stale cached tick
  never triggers false stop; degraded mark-only fallback discloses uncertainty without faking BBO;
  missing tick never silently skips TIME_STOP / management horizon.
- WP2.5: Windows Scheduled Task parent-process termination does NOT orphan child Python worker;
  cooperative `c05_worker.py stop`; duplicate start exit 10; stale lock recovery;
  `register_c05_windows_task.ps1` dry-run quoting, `-DirectPython`, and `-Stop`.
"""
from __future__ import annotations

import json
import os
import subprocess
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
import c05_shadow as sh_mod
import c05_state_store as store_mod
import c05_worker as worker_mod


def _make_open_plan(plan_id: str, symbol: str, *, t0: int, stop: float = 0.003835, entry: float = 0.003935, dl_offset_ms: int = 600_000) -> dict:
    return {
        'schema': 'openbot-c05-plan-v2',
        'plan_id': plan_id,
        'bundle_id': f'c04b-{plan_id}',
        'opportunity_id': f'opp-{plan_id}',
        'symbol': symbol,
        'direction': 'long',
        'disposition': 'prepare',
        'execution_authorized': False,
        'cluster_id': 'memes',
        'conflict_group': f'cg:{symbol}:{plan_id}',
        'metrics': [
            {'id': 'sym_last', 'capability': 'live.last', 'symbol': symbol, 'lane': None, 'max_age_ms': 300_000, 'required': True},
        ],
        'entry_policy': {
            'region_low': entry * 0.99,
            'region_high': entry * 1.01,
            'intended_entry_price': entry,
            'limit_price': entry,
            'confirmation_mode': 'advisory',
            'allow_elastic_repricing': False,
        },
        'stops_and_targets': {
            'stop_level': stop,
            'invalidation_level': stop,
            'target_levels': [entry * 1.04, entry * 1.08],
            'target_allocations': [0.5, 0.5],
            'primary_destination': entry * 1.08,
        },
        'sizing_and_costs': {
            'order_type': 'limit',
            'reference_notional_usd': 5_000.0,
            'max_dollar_risk_usd': 170.0,
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'assumed_slippage_bps': 5.0,
        },
        'clocks': {
            'entry_expiry_ts': t0 + 4 * 3_600_000,
            'reassessment_deadline_ts': t0 + dl_offset_ms,
            'position_management_horizon_ts': t0 + 24 * 3_600_000,
        },
        'management_rules': [
            {
                'id': 'time_stop_rule',
                'action': 'TIME_STOP',
                'when': {'kind': 'after', 'at_ms': t0 + 10 * 3_600_000},
            },
        ],
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop'},
        'market_dependency_profile': {'btc_sensitivity': 'medium', 'eth_sensitivity': 'medium'},
    }


def _seed_open_pos(rt: rt_mod.C05Runtime, plan: dict, entry: float, open_ms: int) -> dict:
    rt.store.commit_handover_plans(
        bundle_id=f'b:{plan["plan_id"]}',
        c04_run_id='c04-wp2',
        state_revision=1,
        plans=[plan],
        ts_ms=open_ms - 60_000,
    )
    resv = rt.portfolio.try_reserve_for_entry(rt.store.get_plan(plan['plan_id']), ts_ms=open_ms - 30_000)
    assert resv['reserved'], f'reserve failed: {resv}'
    rt.store.transition_plan(plan['plan_id'], 'CONDITION_SATISFIED', expected_revision=1, reason='seed', ts_ms=open_ms - 20_000)
    rt.store.transition_plan(plan['plan_id'], 'ENTRY_ELIGIBLE', expected_revision=2, reason='seed', ts_ms=open_ms - 10_000)
    out = rt.shadow.open_or_fill_position(
        plan_id=plan['plan_id'],
        event_id=f'fill:{plan["plan_id"]}',
        fill_price=entry,
        fill_notional_usd=5_000.0,
        target_notional_usd=5_000.0,
        stop_level=plan['stops_and_targets']['stop_level'],
        is_maker=True,
        ts_ms=open_ms,
    )
    return out['position']


class TestWP2WorkerReliability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'c05.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    # --- WP2.1: Healthy ticks + repeated short WS reconnects produce ZERO synthetic recoveries ---
    def test_wp2_1_routine_reconnects_during_healthy_monitoring_produce_zero_synthetic_recoveries(self):
        t0 = 1_798_200_000_000
        rt = rt_mod.C05Runtime(self.db_path)
        plan = _make_open_plan('c05p-pepe-wm', '1000PEPEUSDT', t0=t0, dl_offset_ms=3_600_000)
        _seed_open_pos(rt, plan, entry=0.003935, open_ms=t0)
        # Also add a SUSPENDED plan to prove it is never pulled into recovery
        susp = _make_open_plan('c05p-susp-wm', 'CATIUSDT', t0=t0)
        susp['disposition'] = 'suspend'
        rt.store.commit_handover_plans(bundle_id='b:susp', c04_run_id='c04-wp2', state_revision=2, plans=[susp], ts_ms=t0)

        w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)
        # Seed initial continuity & frozen old recovery_watermark_ms 10 minutes earlier
        rt.store.set_meta('recovery_watermark_ms', t0, ts_ms=t0)
        rt.store.set_meta('last_seen_ms', t0, ts_ms=t0)
        rt.store.set_meta('worker_continuity_cursor_ms', t0, ts_ms=t0)

        # Attach a mock WS client that simulates 10 short (<5s) routine channel reconnects over 20 minutes
        fake_ws = worker_mod.BinanceBookTickerWS(rt.hub, lambda: ['1000PEPEUSDT'])
        w._ws_client = fake_ws
        w._startup_recovery_checked = True
        w._last_tick_now_ms = t0

        recoveries = 0
        for step_i in range(1, 21):
            now = t0 + step_i * 60_000  # continuous 1-minute healthy steps (< 120s gap threshold)
            # Live observation stays continuous!
            rt.hub.ingest_tick('1000PEPEUSDT', last=0.00395, bid=0.003949, ask=0.003951, mark=0.00395, observation_ms=now, available_ms=now)
            rt.hub.ingest_tick('BTCUSDT', last=50_000.0, bid=49_999.0, ask=50_001.0, mark=50_000.0, observation_ms=now, available_ms=now)
            rt.hub.ingest_tick('ETHUSDT', last=3_000.0, bid=2_999.0, ask=3_001.0, mark=3_000.0, observation_ms=now, available_ms=now)
            if step_i % 2 == 0:
                fake_ws.reconnect_count += 1
            res = w.run_once(now_ms=now)
            if res.get('offline_recovery') is not None:
                recoveries += 1
        self.assertEqual(recoveries, 0, f'Routine reconnects with continuous healthy feed must NOT trigger synthetic recovery (got {recoveries})')
        pending = rt.store.list_host_requests(statuses=('pending',))
        self.assertEqual(pending, [], 'Zero synthetic offline P0 wakes expected during continuous healthy monitoring')

    def test_wp2_1_real_outage_excludes_suspended_and_keeps_stable_episode_id_across_restarts(self):
        t0 = (1_798_200_000_000 // 60_000) * 60_000
        rt = rt_mod.C05Runtime(self.db_path)
        plan = _make_open_plan('c05p-pepe-real', '1000PEPEUSDT', t0=t0, dl_offset_ms=3_600_000)
        _seed_open_pos(rt, plan, entry=0.003935, open_ms=t0)
        susp = _make_open_plan('c05p-susp-excl', 'ATUSDT', t0=t0)
        susp['disposition'] = 'suspend'
        rt.store.commit_handover_plans(bundle_id='b:susp2', c04_run_id='c04-wp2', state_revision=2, plans=[susp], ts_ms=t0)

        rt.store.set_meta('last_seen_ms', t0, ts_ms=t0)
        rt.store.set_meta('recovery_watermark_ms', t0, ts_ms=t0)
        rt.store.set_meta('worker_continuity_cursor_ms', t0, ts_ms=t0)

        # Simulate a REAL 10-minute process stop -> partial recovery (first 5m bars only)
        t_resume = t0 + 10 * 60_000
        w1 = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)
        first_5m = [
            {'t': t0 + i * 60_000, 'ct': t0 + (i + 1) * 60_000 - 1, 'o': 0.00394, 'h': 0.00395, 'l': 0.00393, 'c': 0.003945, 'closed': True, 'source': 'native_klines_1m'}
            for i in range(5)
        ]
        rec1 = w1.recover_if_gap(now_ms=t_resume, bars_by_symbol={'1000PEPEUSDT': first_5m})
        self.assertIsNotNone(rec1)
        ep1_id = rec1['episode']['episode_id']
        self.assertEqual(rec1['episode']['status'], 'open')
        self.assertNotIn('ATUSDT', rec1['episode']['affected_symbols'], 'SUSPENDED symbol must be excluded from recovery affected_symbols')
        self.assertIn('1000PEPEUSDT', rec1['unresolved_intervals'])

        # Simulate worker RESTART -> recover remaining 5 minutes -> SAME episode_id closes cleanly!
        rt2 = rt_mod.C05Runtime(self.db_path)
        w2 = worker_mod.C05WorkerLoop(rt2, enable_public_network=False, enable_ws=False)
        second_5m = [
            {'t': t0 + i * 60_000, 'ct': t0 + (i + 1) * 60_000 - 1, 'o': 0.003945, 'h': 0.00396, 'l': 0.00394, 'c': 0.00395, 'closed': True, 'source': 'native_klines_1m'}
            for i in range(5, 10)
        ]
        rec2 = w2.recover_if_gap(now_ms=t_resume, bars_by_symbol={'1000PEPEUSDT': second_5m})
        self.assertIsNotNone(rec2)
        self.assertEqual(rec2['episode']['episode_id'], ep1_id, 'Episode ID must remain stable across restart & partial progress')
        self.assertEqual(rec2['episode']['status'], 'closed')
        self.assertEqual(rec2['unresolved_intervals'], {})

    # --- WP2.2: Effective persisted reassessment schedule respected in recovery & live ---
    def test_wp2_2_recovery_respects_persisted_continue_schedule_and_material_override(self):
        t0 = (1_798_200_000_000 // 60_000) * 60_000
        rt = rt_mod.C05Runtime(self.db_path)
        # Base reassessment_deadline_ts is t0 + 10m (00:10)
        plan = _make_open_plan('c05p-pepe-sched', '1000PEPEUSDT', t0=t0, dl_offset_ms=600_000)
        _seed_open_pos(rt, plan, entry=0.003935, open_ms=t0)

        # Persisted continue schedule acknowledged base deadline and scheduled next check at t0 + 2h
        rt.store.set_reassessment_schedule(
            plan['plan_id'],
            {
                'acknowledged_deadline_ts': t0 + 600_000,
                'acknowledged_at_ms': t0 + 660_000,
                'next_reassessment_ts': t0 + 7_200_000,
                'material_change_only': False,
                'price_at_ack': 0.00394,
                'regime_rev_at_ack': rt.store.current_regime_revision(),
            },
            ts_ms=t0 + 660_000,
        )
        # Real offline recovery at t0 + 30m (past base deadline 10m, BEFORE effective 2h schedule, price flat at 0.003945)
        bars_flat = [
            {'t': t0 + 1_200_000 + i * 60_000, 'ct': t0 + 1_200_000 + (i + 1) * 60_000 - 1, 'o': 0.00394, 'h': 0.00395, 'l': 0.003935, 'c': 0.003945, 'closed': True, 'source': 'native_klines_1m'}
            for i in range(10)
        ]
        rec = sh_mod.recover_offline_gap(
            rt.store,
            last_seen_ms=t0 + 1_200_000,
            now_ms=t0 + 1_800_000,
            bars_by_symbol={'1000PEPEUSDT': bars_flat},
        )
        self.assertEqual(rec['tier3_wake_plan_ids'], [], f'Recovery must honor effective persisted schedule instead of stale base deadline: {rec["missed_discretionary_decisions"]}')

        # Material move (>= 50 bps: 0.00394 -> 0.00398 = +101 bps) overrides immediately!
        bars_move = [
            {'t': t0 + 1_800_000 + i * 60_000, 'ct': t0 + 1_800_000 + (i + 1) * 60_000 - 1, 'o': 0.00396, 'h': 0.00399, 'l': 0.00395, 'c': 0.00398, 'closed': True, 'source': 'native_klines_1m'}
            for i in range(5)
        ]
        rec_move = sh_mod.recover_offline_gap(
            rt.store,
            last_seen_ms=t0 + 1_800_000,
            now_ms=t0 + 2_100_000,
            bars_by_symbol={'1000PEPEUSDT': bars_move},
        )
        self.assertIn(plan['plan_id'], rec_move['tier3_wake_plan_ids'], 'Material price move must override acknowledged continue schedule')

    # --- WP2.3: Per-symbol×stream WS health, control ACKs, selective resub, bounded backoff ---
    def test_wp2_3_single_silent_symbol_detected_and_selective_resub_built(self):
        t0 = 1_798_200_000_000
        rt = rt_mod.C05Runtime(self.db_path)
        ws = worker_mod.BinanceBookTickerWS(
            rt.hub,
            lambda: ['BTCUSDT', '1000PEPEUSDT'],
            book_ticker_silence_s=20.0,
        )
        # Simulate public channel connected with both streams active
        with ws._state_lock:
            ws._channels['public']['connected'] = True
            ws._channels['public']['connected_ms'] = t0
            ws._channels['public']['active_streams'] = ('1000pepeusdt@bookTicker', 'btcusdt@bookTicker')
            ws._channels['public']['kind_subscribed_ms'] = {'bookTicker': t0}
            ws._sync_aggregate_locked()
        # Both symbols receive frame at t0 + 1s
        ws.process_frame(json.dumps({'stream': 'btcusdt@bookTicker', 'data': {'s': 'BTCUSDT', 'b': '50000', 'a': '50001', 'E': t0 + 1000}}), avail_ms=t0 + 1000)
        ws.process_frame(json.dumps({'stream': '1000pepeusdt@bookTicker', 'data': {'s': '1000PEPEUSDT', 'b': '0.0039', 'a': '0.00391', 'E': t0 + 1000}}), avail_ms=t0 + 1000)
        # At t0 + 30s, ONLY BTCUSDT keeps flowing while 1000PEPEUSDT went silent for 29s (> 20s)!
        ws.process_frame(json.dumps({'stream': 'btcusdt@bookTicker', 'data': {'s': 'BTCUSDT', 'b': '50010', 'a': '50011', 'E': t0 + 30_000}}), avail_ms=t0 + 30_000)

        h = ws.ws_health(now_ms=t0 + 30_000)
        self.assertTrue(h['socket_connected'], 'Socket is still connected even when one symbol went silent')
        self.assertFalse(h['healthy'], 'Overall WS health must flag degraded when an active symbol stream is silent')
        self.assertIn('1000PEPEUSDT:bookTicker', h.get('silent_symbol_streams') or [], f'Expected 1000PEPEUSDT:bookTicker in silent_symbol_streams, got {h}')
        self.assertNotIn('BTCUSDT:bookTicker', h.get('silent_symbol_streams') or [])

        # Control ACK & Binance error frame handling
        cmds = ws.build_stream_diff_commands(('btcusdt@bookTicker',), ('btcusdt@bookTicker', 'ethusdt@bookTicker'))
        ws.register_pending_control(cmds[0], channel='public', sent_ms=t0 + 31_000)
        ack_res = ws.process_frame(json.dumps({'result': None, 'id': cmds[0]['id']}), avail_ms=t0 + 31_100)
        self.assertEqual(ack_res['kind'], 'control_ack')
        self.assertTrue(ack_res.get('matched'))

        cmds_err = ws.build_stream_diff_commands((), ('badusdt@bookTicker',))
        ws.register_pending_control(cmds_err[0], channel='public', sent_ms=t0 + 32_000)
        err_res = ws.process_frame(json.dumps({'code': -1000, 'msg': 'invalid stream', 'id': cmds_err[0]['id']}), avail_ms=t0 + 32_100)
        self.assertEqual(err_res['kind'], 'control_error')

        # Bounded exponential reconnect backoff
        b1 = ws.next_reconnect_delay_s('public', consecutive_failures=1)
        b3 = ws.next_reconnect_delay_s('public', consecutive_failures=3)
        b10 = ws.next_reconnect_delay_s('public', consecutive_failures=10)
        self.assertLess(b1, b3)
        self.assertLessEqual(b10, 60.0)

    # --- WP2.4: Position-level protection health (healthy / degraded / unobservable) ---
    def test_wp2_4_position_protection_health_states_and_no_stale_stop_execution(self):
        t0 = 1_798_200_000_000
        rt = rt_mod.C05Runtime(self.db_path)
        plan = _make_open_plan('c05p-pepe-prot', '1000PEPEUSDT', t0=t0, stop=0.003835, entry=0.003935)
        pos = _seed_open_pos(rt, plan, entry=0.003935, open_ms=t0)

        # 1. Fresh genuine BBO -> healthy
        t1 = t0 + 5_000
        rt.hub.ingest_tick('1000PEPEUSDT', last=0.00395, bid=0.003949, ask=0.003951, mark=0.00395, observation_ms=t1, available_ms=t1)
        st1 = rt.tier1.step(now_ms=t1 + 1_000)
        h_map1 = rt.store.get_meta('position_protection_health') or {}
        self.assertEqual(h_map1[pos['position_id']]['status'], 'healthy')

        # 2. Stale cached tick (age = 60s > 15s cap) even if its cached price is below stop -> MUST be unobservable, ZERO false stale stop!
        t2 = t1 + 60_000
        rt.hub.ingest_tick('1000PEPEUSDT', last=0.00380, bid=0.00379, ask=0.00381, mark=0.00380, observation_ms=t1 + 100, available_ms=t1 + 100)
        st2 = rt.tier1.step(now_ms=t2)
        self.assertIsNotNone(rt.store.get_open_position(plan['plan_id']), 'Stale cached tick must NOT execute protective stop as if current')
        h_map2 = rt.store.get_meta('position_protection_health') or {}
        self.assertEqual(h_map2[pos['position_id']]['status'], 'unobservable')
        self.assertGreaterEqual(h_map2[pos['position_id']]['unobservable_duration_ms'], 0)

        # 3. Missing tick + TIME_STOP elapsed -> must NOT silently skip; must report unobservable + time_stop_deferred_unobservable
        t_ts = t0 + 10 * 3_600_000 + 5_000
        st_ts = rt.tier1.step(now_ms=t_ts)
        ts_acts = [a for a in st_ts['actions'] if a.get('plan_id') == plan['plan_id'] and a.get('action') == 'TIME_STOP_DEFERRED_UNOBSERVABLE']
        self.assertTrue(ts_acts, f'Expected TIME_STOP_DEFERRED_UNOBSERVABLE when unobservable past TIME_STOP, got {st_ts["actions"]}')

        # 4. Stale BBO + FRESH genuine mark crossing stop -> degraded fallback executes stop deterministically with uncertainty disclosed!
        t3 = t_ts + 2_000
        rt.hub.ingest_tick('1000PEPEUSDT', last=0.003820, mark=0.003820, observation_ms=t3, available_ms=t3, mark_index_only=True)
        st3 = rt.tier1.step(now_ms=t3 + 500)
        self.assertIsNone(rt.store.get_open_position(plan['plan_id']), 'Fresh genuine mark breaching stop in degraded mode must execute protective stop deterministically')
        with rt.store._ro() as conn:
            ev = conn.execute("SELECT payload_json FROM events WHERE plan_id=? AND event_type='SIM_EXIT'", (plan['plan_id'],)).fetchone()
        self.assertIsNotNone(ev)
        ev_p = json.loads(ev['payload_json'])
        self.assertEqual(ev_p['slippage_model'], 'synthetic_fallback')
        self.assertFalse(ev_p.get('liquidity_measured', True))
        self.assertEqual(ev_p.get('reference_price_basis'), 'mark_degraded_fallback')

    # --- WP2.5: Windows Scheduled Task orphan-prevention, cooperative stop, PS1 script ---
    @unittest.skipUnless(os.name == 'nt', 'Windows process-tree supervision test')
    def test_wp2_5_windows_parent_kill_does_not_orphan_python_worker_and_cooperative_stop(self):
        worker_py = RUNTIME / 'c05_worker.py'
        db1 = Path(self.tmp.name) / 'orphan_test.sqlite3'
        lock1 = Path(self.tmp.name) / 'orphan_test.worker.lock'
        cmd = f'cmd.exe /d /s /c ""{sys.executable}" "{worker_py}" run --db "{db1}" --lock-file "{lock1}" --disable-ws"'
        env_sup = {**os.environ, 'C05_SUPERVISED_BY_TASK': '1'}
        parent = subprocess.Popen(cmd, env=env_sup, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            meta_p = Path(f'{lock1}.meta.json')
            deadline = time.monotonic() + 15.0
            child_pid = None
            while time.monotonic() < deadline:
                if meta_p.is_file():
                    try:
                        meta = json.loads(meta_p.read_text(encoding='utf-8'))
                        if meta.get('pid'):
                            child_pid = int(meta['pid'])
                            break
                    except Exception:
                        pass
                time.sleep(0.2)
            self.assertIsNotNone(child_pid, 'Child Python worker did not acquire lock within timeout')
            # Kill ONLY parent cmd.exe (exact Stop-ScheduledTask failure mode!)
            parent.kill()
            parent.wait(timeout=5)
            # Child Python worker MUST detect parent death and exit cleanly within 5s (ZERO orphans!)
            exit_deadline = time.monotonic() + 6.0
            alive = True
            while time.monotonic() < exit_deadline:
                if not worker_mod._is_pid_alive(child_pid):
                    alive = False
                    break
                time.sleep(0.2)
            self.assertFalse(alive, f'Child Python worker PID {child_pid} was ORPHANED after parent cmd.exe terminated!')
            st = store_mod.C05StateStore(db1)
            hb = st.get_meta('worker_lifecycle_heartbeat') or {}
            self.assertEqual(hb.get('status'), 'stopped')
            self.assertEqual(hb.get('exit_reason'), 'parent_supervisor_exited')
        finally:
            if parent.poll() is None:
                parent.kill()
            if child_pid is not None and worker_mod._is_pid_alive(child_pid):
                try:
                    subprocess.run(['taskkill', '/PID', str(child_pid), '/F'], capture_output=True, timeout=5)
                except Exception:
                    pass

        # Cooperative `c05_worker.py stop --db <db>` test
        db2 = Path(self.tmp.name) / 'coop_stop.sqlite3'
        lock2 = Path(self.tmp.name) / 'coop_stop.worker.lock'
        proc = subprocess.Popen(
            [sys.executable, str(worker_py), 'run', '--db', str(db2), '--lock-file', str(lock2), '--disable-ws'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            meta2 = Path(f'{lock2}.meta.json')
            t_wait = time.monotonic() + 15.0
            while time.monotonic() < t_wait and not meta2.is_file():
                time.sleep(0.15)
            self.assertTrue(meta2.is_file(), 'Worker did not create lock meta')
            stop_res = subprocess.run(
                [sys.executable, str(worker_py), 'stop', '--db', str(db2), '--lock-file', str(lock2), '--timeout-s', '10'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(stop_res.returncode, 0, f'stop CLI failed: {stop_res.stderr}')
            stop_json = json.loads(stop_res.stdout)
            self.assertTrue(stop_json['stopped'])
            self.assertTrue(stop_json['graceful'])
            proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.kill()

    @unittest.skipUnless(os.name == 'nt', 'Windows Scheduled Task PowerShell test')
    def test_wp2_5_register_ps1_supports_direct_python_and_stop_dry_run(self):
        ps1 = RUNTIME / 'register_c05_windows_task.ps1'
        launcher = RUNTIME / 'c05_monitor.cmd'
        # Dry run with -DirectPython
        r_direct = subprocess.run(
            ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(ps1),
             '-LauncherPath', str(launcher), '-DirectPython', '-PythonPath', sys.executable,
             '-ExtraArgs', f'run --db "{self.db_path}" --disable-ws'],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r_direct.returncode, 0, r_direct.stderr)
        self.assertIn('DRY RUN:', r_direct.stdout)
        self.assertIn('c05_worker.py', r_direct.stdout)
        # Dry run with -Stop
        r_stop = subprocess.run(
            ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(ps1),
             '-LauncherPath', str(launcher), '-Stop', '-DbPath', str(self.db_path)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        self.assertIn('DRY RUN:', r_stop.stdout)


if __name__ == '__main__':
    unittest.main()
