"""RC7 Session 1 P1 micro-patch regressions: RC7-S1-001 and RC7-S1-002.

- RC7-S1-001: Windows Scheduled Task `.cmd` launcher trailing-space env bug
  (`set C05_SUPERVISED_BY_TASK=1 &&` yields `'1 '`), disabling the orphan
  watchdog. Tests use the *actual generated* assignment from
  `register_c05_windows_task.ps1` executed through cmd.exe, plus defensive
  worker-side normalization, plus a real parent-kill orphan test launched
  through a generated `.cmd` (no manually injected clean env).
- RC7-S1-002: Management REASSESS latch reset/re-arm reused the completed
  episode key, so downstream dedup suppressed the legitimate new
  consultation. Tests cover generation-scoped episode identity across
  resets, restarts, unknown evidence, duplicate ticks, urgent P0 bypass,
  and legacy latch-record compatibility.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c05_runtime as rt_mod
import c05_worker as worker_mod


def _make_plan(plan_id: str, t0: int) -> dict:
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
            'region_low': 0.00390, 'region_high': 0.00396, 'intended_entry_price': 0.003935,
            'limit_price': 0.003935, 'confirmation_mode': 'advisory', 'allow_elastic_repricing': False,
        },
        'stops_and_targets': {
            'stop_level': 0.003835, 'invalidation_level': 0.003835,
            'target_levels': [0.004074, 0.0041622], 'target_allocations': [0.45, 0.55],
            'primary_destination': 0.0041622,
        },
        'sizing_and_costs': {
            'order_type': 'limit', 'reference_notional_usd': 6_000.0, 'max_dollar_risk_usd': 170.0,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0, 'assumed_slippage_bps': 5.0,
        },
        'clocks': {
            'entry_expiry_ts': t0 + 4 * 3_600_000,
            'reassessment_deadline_ts': t0 + 6 * 3_600_000,
            'position_management_horizon_ts': t0 + 24 * 3_600_000,
        },
        'management_rules': [{
            'id': 'pepe_reassess_btc_loss_49364',
            'action': 'REASSESS',
            'when': {'kind': 'cmp', 'metric': 'btc_last', 'op': 'lt', 'value': '49364'},
        }],
        'hypothesis': 'PEPE long continuation above 0.00390 while BTC holds 49364.',
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop'},
        'market_dependency_profile': {'btc_sensitivity': 'high', 'eth_sensitivity': 'medium'},
    }


def _seed_open(rt: rt_mod.C05Runtime, plan: dict, open_ms: int) -> dict:
    rt.store.commit_handover_plans(
        bundle_id=f'b:{plan["plan_id"]}', c04_run_id='c04-s1p1', state_revision=1,
        plans=[plan], ts_ms=open_ms - 60_000,
    )
    resv = rt.portfolio.try_reserve_for_entry(rt.store.get_plan(plan['plan_id']), ts_ms=open_ms - 30_000)
    assert resv['reserved']
    rt.store.transition_plan(plan['plan_id'], 'CONDITION_SATISFIED', expected_revision=1, reason='seed', ts_ms=open_ms - 20_000)
    rt.store.transition_plan(plan['plan_id'], 'ENTRY_ELIGIBLE', expected_revision=2, reason='seed', ts_ms=open_ms - 10_000)
    return rt.shadow.open_or_fill_position(
        plan_id=plan['plan_id'], event_id=f'fill:{plan["plan_id"]}', fill_price=0.003935,
        fill_notional_usd=6_000.0, target_notional_usd=6_000.0, stop_level=plan['stops_and_targets']['stop_level'],
        is_maker=True, ts_ms=open_ms,
    )['position']


def _tick(rt, now_ms, *, pepe=0.00395, btc=None):
    rt.hub.ingest_tick('1000PEPEUSDT', last=pepe, bid=pepe - 0.000001, ask=pepe + 0.000001, mark=pepe,
                       observation_ms=now_ms, available_ms=now_ms)
    if btc is not None:
        rt.hub.ingest_tick('BTCUSDT', last=btc, bid=btc - 1.0, ask=btc + 1.0, mark=btc,
                           observation_ms=now_ms, available_ms=now_ms)
    rt.hub.ingest_tick('ETHUSDT', last=3_000.0, bid=2_999.0, ask=3_001.0, mark=3_000.0,
                       observation_ms=now_ms, available_ms=now_ms)


def _pending(rt):
    return rt.store.list_host_requests(statuses=('pending',))


def _continue(rt_w, req, now_ms):
    cl = rt_w[0].store.claim_host_request(req['request_id'], claimant='jackal', ts_ms=now_ms)
    sub = rt_w[1].submit_host_response(
        req['request_id'],
        {'action': 'continue', 'reason': 'hold', 'next_reassessment_in_ms': 3_600_000},
        expected_claim_epoch=cl['claim_epoch'], expected_claimant='jackal', now_ms=now_ms + 1_000,
    )
    assert sub['applied'], sub
    return sub


class TestRC7S1001WindowsWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _ps1_assignment(self) -> str:
        ps1 = (RUNTIME / 'register_c05_windows_task.ps1').read_text(encoding='utf-8-sig')
        # PowerShell escapes quotes as `" ... `"` in the source; the generated
        # cmd.exe argument contains plain quotes. Normalize to the generated form.
        m = re.search(r'set\s+`?"([^"`]+)`?"\s*&&\s*\$innerCmd', ps1)
        self.assertIsNotNone(m, 'register_c05_windows_task.ps1 must keep a `set ... && $innerCmd` launcher assignment')
        return f'set "{m.group(1)}"'

    def test_s1_001_ps1_uses_quoted_assignment(self):
        ps1 = (RUNTIME / 'register_c05_windows_task.ps1').read_text(encoding='utf-8-sig')
        # Generated form is: set "C05_SUPERVISED_BY_TASK=1" && <launcher>
        # (PowerShell source escapes the quotes with backticks.)
        self.assertIsNotNone(
            re.search(r'set\s+`?"C05_SUPERVISED_BY_TASK=1`?"\s*&&', ps1),
            'ps1 must generate the quoted assignment set "C05_SUPERVISED_BY_TASK=1"')
        self.assertNotIn('set C05_SUPERVISED_BY_TASK=1 &&', ps1,
                         'Unquoted set followed by && embeds a trailing space in the value')

    @unittest.skipUnless(os.name == 'nt', 'cmd.exe required')
    def test_s1_001_actual_generated_cmd_assignment_yields_clean_value(self):
        assignment = self._ps1_assignment()
        probe = self.td / 'probe.py'
        probe.write_text(
            "import os\nv = os.environ.get('C05_SUPERVISED_BY_TASK')\nprint(repr(v))\nprint(v == '1')\n",
            encoding='utf-8',
        )
        launcher = self.td / 'launcher.cmd'
        launcher.write_text(f'@echo off\n{assignment} && "{sys.executable}" "{probe}"\n', encoding='utf-8')
        proc = subprocess.run(['cmd.exe', '/d', '/s', '/c', str(launcher)], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertIn("'1'", lines, f'Generated launcher must yield exactly "1", got: {proc.stdout!r}')
        self.assertIn('True', lines)

    def test_s1_001_worker_env_normalization_defensive(self):
        helper = getattr(worker_mod, '_supervised_by_task_env', None)
        self.assertIsNotNone(helper, 'c05_worker must expose _supervised_by_task_env() normalization helper')
        for val, expected in (('1', True), ('1 ', True), (' 1', True), (' 1 ', True), ('1  ', True),
                              ('true', False), ('0', False), ('', False), ('10', False)):
            with mock.patch.dict(os.environ, {'C05_SUPERVISED_BY_TASK': val}):
                self.assertEqual(helper(), expected, val)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(helper())

    @unittest.skipUnless(os.name == 'nt', 'Windows process-tree supervision test')
    def test_s1_001_orphan_prevention_through_generated_cmd_launcher(self):
        # Launch through a .cmd built from the actual ps1 assignment (no
        # manually injected C05_SUPERVISED_BY_TASK in the parent env).
        assignment = self._ps1_assignment()
        worker_py = RUNTIME / 'c05_worker.py'
        db1 = self.td / 'orphan_launcher.sqlite3'
        lock1 = self.td / 'orphan_launcher.worker.lock'
        launcher = self.td / 'c05_supervised_launcher.cmd'
        launcher.write_text(
            f'@echo off\n{assignment} && "{sys.executable}" "{worker_py}" run '
            f'--db "{db1}" --lock-file "{lock1}" --disable-ws\n',
            encoding='utf-8',
        )
        env_clean = {k: v for k, v in os.environ.items() if k != 'C05_SUPERVISED_BY_TASK'}
        parent = subprocess.Popen(
            ['cmd.exe', '/d', '/s', '/c', str(launcher)],
            env=env_clean, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        child_pid = None
        try:
            meta_p = Path(f'{lock1}.meta.json')
            import time as _time
            deadline = _time.monotonic() + 15.0
            while _time.monotonic() < deadline:
                if meta_p.is_file():
                    try:
                        meta = json.loads(meta_p.read_text(encoding='utf-8'))
                        if meta.get('pid'):
                            child_pid = int(meta['pid'])
                            break
                    except Exception:
                        pass
                _time.sleep(0.2)
            self.assertIsNotNone(child_pid, 'Python worker did not acquire lock within timeout')
            parent.kill()
            parent.wait(timeout=5)
            import time as _time2
            exit_deadline = _time2.monotonic() + 6.0
            alive = True
            while _time2.monotonic() < exit_deadline:
                if not worker_mod._is_pid_alive(child_pid):
                    alive = False
                    break
                _time2.sleep(0.2)
            self.assertFalse(alive, 'Python worker was ORPHANED after supervisor cmd.exe terminated')
        finally:
            if parent.poll() is None:
                parent.kill()
            if child_pid is not None and worker_mod._is_pid_alive(child_pid):
                subprocess.run(['taskkill', '/PID', str(child_pid), '/F'], capture_output=True, timeout=5)


class TestRC7S1002MgmtReassessRearm(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'c05.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    def _open_runtime(self, plan_id, t0):
        rt = rt_mod.C05Runtime(self.db_path)
        _seed_open(rt, _make_plan(plan_id, t0), open_ms=t0)
        w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)
        return rt, w

    def test_s1_002_reset_and_rearm_generates_new_episode_each_cycle(self):
        t0 = 1_798_200_000_000
        rt, w = self._open_runtime('c05p-s1p1-rearm', t0)

        # Cycle 1: false->true activates exactly one consultation (g1).
        t1 = t0 + 10_000
        _tick(rt, t1, btc=49_200.0)
        w.run_once(now_ms=t1)
        reqs = _pending(rt)
        self.assertEqual(len(reqs), 1)
        ep1 = reqs[0]['packet']['episode_key']
        self.assertEqual(ep1, 'mgmt:pepe_reassess_btc_loss_49364:g1')
        _continue((rt, w), reqs[0], t1 + 2_000)

        # Persistent unchanged true: no repeats; duplicate ticks: still none.
        for i in range(1, 4):
            ti = t1 + i * 5_000
            _tick(rt, ti, btc=49_200.0)
            w.run_once(now_ms=ti)
            w.run_once(now_ms=ti)
        self.assertEqual(_pending(rt), [])

        # Confirmed true->false reset: no consultation, latch inactive.
        t_reset = t1 + 25_000
        _tick(rt, t_reset, btc=50_000.0)
        w.run_once(now_ms=t_reset)
        self.assertEqual(_pending(rt), [])
        latch = (rt.store.get_meta('tier3_rule_latches') or {})['c05p-s1p1-rearm:mgmt:pepe_reassess_btc_loss_49364']
        self.assertFalse(latch.get('active'))

        # Unknown/stale BTC evidence must NOT count as a confirmed false or
        # re-arm: let BTC go stale (>300s max age) while PEPE stays fresh.
        # (The 400s jump legitimately raises unrelated offline-gap wakes;
        # assert specifically on management-REASSESS episodes + latch state.)
        t_unknown = t_reset + 400_000
        _tick(rt, t_unknown, btc=None)
        w.run_once(now_ms=t_unknown)
        mgmt_pending = [r for r in _pending(rt) if str(r['packet'].get('episode_key') or '').startswith('mgmt:pepe_reassess')]
        self.assertEqual(mgmt_pending, [], 'Stale/unknown evidence must not re-arm the episode')
        latch_u = (rt.store.get_meta('tier3_rule_latches') or {})['c05p-s1p1-rearm:mgmt:pepe_reassess_btc_loss_49364']
        self.assertFalse(latch_u.get('active'))
        self.assertEqual(latch_u.get('edge_gen'), 1, 'Unknown evidence must not consume a generation')
        # Drain the unrelated offline-gap consultations raised by the time
        # jump (a plan can only carry so many pending tier3 wakes); the
        # inactive mgmt latch is untouched by their continue acks.
        drain_now = t_unknown + 1_000
        for req in list(_pending(rt)):
            cl = rt.store.claim_host_request(req['request_id'], claimant='jackal', ts_ms=drain_now)
            if cl is not None:
                w.submit_host_response(
                    req['request_id'],
                    {'action': 'continue', 'reason': 'drain gap wake', 'next_reassessment_in_ms': 3_600_000},
                    expected_claim_epoch=cl['claim_epoch'], expected_claimant='jackal', now_ms=drain_now + 500,
                )
            drain_now += 2_000
        self.assertEqual([r for r in _pending(rt) if str(r['packet'].get('episode_key') or '').startswith('mgmt:pepe_reassess')], [])

        # Genuine false->true again: exactly one NEW consultation (g2), and
        # the unknown interval must not have consumed a generation.
        t2 = t_unknown + 5_000
        _tick(rt, t2, btc=49_200.0)
        w.run_once(now_ms=t2)
        reqs2 = [r for r in _pending(rt) if str(r['packet'].get('episode_key') or '').startswith('mgmt:pepe_reassess')]
        self.assertEqual(len(reqs2), 1, 'Genuine re-arm must produce exactly one new consultation')
        ep2 = reqs2[0]['packet']['episode_key']
        self.assertEqual(ep2, 'mgmt:pepe_reassess_btc_loss_49364:g2')
        self.assertNotEqual(ep1, ep2)
        _continue((rt, w), reqs2[0], t2 + 2_000)

        # Second reset/rearm cycle -> g3, exactly one.
        t_reset2 = t2 + 25_000
        _tick(rt, t_reset2, btc=50_000.0)
        w.run_once(now_ms=t_reset2)
        t3 = t_reset2 + 5_000
        _tick(rt, t3, btc=49_100.0)
        w.run_once(now_ms=t3)
        reqs3 = [r for r in _pending(rt) if str(r['packet'].get('episode_key') or '').startswith('mgmt:pepe_reassess') and ':g3' in r['packet']['episode_key']]
        self.assertEqual(len(reqs3), 1)
        self.assertEqual(reqs3[0]['packet']['episode_key'], 'mgmt:pepe_reassess_btc_loss_49364:g3')
        _continue((rt, w), reqs3[0], t3 + 2_000)

        # Genuine urgent P0 (stop proximity) still bypasses suppression.
        t4 = t3 + 10_000
        _tick(rt, t4, pepe=0.003844, btc=49_100.0)
        w.run_once(now_ms=t4)
        urg = [r for r in _pending(rt) if 'stop_prox' in str(r['packet'].get('episode_key') or '')]
        self.assertEqual(len(urg), 1, 'Urgent stop proximity must bypass ordinary suppression')
        self.assertIn('stop_prox', urg[0]['packet']['episode_key'])

    def test_s1_002_episode_identity_survives_worker_restart(self):
        t0 = 1_798_200_000_000
        rt, w = self._open_runtime('c05p-s1p1-restart', t0)
        t1 = t0 + 10_000
        _tick(rt, t1, btc=49_200.0)
        w.run_once(now_ms=t1)
        reqs = _pending(rt)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]['packet']['episode_key'], 'mgmt:pepe_reassess_btc_loss_49364:g1')
        _continue((rt, w), reqs[0], t1 + 2_000)

        # Restart mid-episode (new runtime/worker on same DB): persistent
        # true must not re-emit, and generation must not reset.
        rt2 = rt_mod.C05Runtime(self.db_path)
        w2 = worker_mod.C05WorkerLoop(rt2, enable_public_network=False, enable_ws=False)
        t2 = t1 + 10_000
        _tick(rt2, t2, btc=49_200.0)
        w2.run_once(now_ms=t2)
        self.assertEqual([r for r in _pending(rt2) if r['packet']['episode_key'].startswith('mgmt:')], [],
                         'Restart during acknowledged episode must not re-emit')

        # Confirmed reset after restart, then re-arm -> g2 (not g1 again).
        t3 = t2 + 5_000
        _tick(rt2, t3, btc=50_000.0)
        w2.run_once(now_ms=t3)
        t4 = t3 + 5_000
        _tick(rt2, t4, btc=49_200.0)
        w2.run_once(now_ms=t4)
        reqs2 = [r for r in _pending(rt2) if r['packet']['episode_key'].startswith('mgmt:')]
        self.assertEqual(len(reqs2), 1)
        self.assertEqual(reqs2[0]['packet']['episode_key'], 'mgmt:pepe_reassess_btc_loss_49364:g2')

    def test_s1_002_legacy_latch_record_without_edge_gen_is_compatible(self):
        t0 = 1_798_200_000_000
        rt, w = self._open_runtime('c05p-s1p1-legacy', t0)
        pid = 'c05p-s1p1-legacy'
        # Legacy persisted record: active + acknowledged, no edge_gen key.
        rt.store.set_meta('tier3_rule_latches', {
            f'{pid}:mgmt:pepe_reassess_btc_loss_49364': {
                'active': True,
                'acknowledged_at_ms': t0 + 1_000,
                'ack_price': 0.00395,
                'ack_regime_rev': rt.store.current_regime_revision(),
                'ack_plan_rev': rt.store.get_plan(pid)['plan_revision'],
                'next_reassess_ts': t0 + 3_600_000,
            },
        }, ts_ms=t0 + 2_000)

        # Persistent true with legacy ack: still suppressed.
        t1 = t0 + 10_000
        _tick(rt, t1, btc=49_200.0)
        w.run_once(now_ms=t1)
        self.assertEqual([r for r in _pending(rt) if r['packet']['episode_key'].startswith('mgmt:')], [])

        # Confirmed false resets; genuine re-arm starts generation at g2
        # (legacy active episode counts as generation 1).
        t2 = t1 + 5_000
        _tick(rt, t2, btc=50_000.0)
        w.run_once(now_ms=t2)
        t3 = t2 + 5_000
        _tick(rt, t3, btc=49_200.0)
        w.run_once(now_ms=t3)
        reqs = [r for r in _pending(rt) if r['packet']['episode_key'].startswith('mgmt:')]
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]['packet']['episode_key'], 'mgmt:pepe_reassess_btc_loss_49364:g2')


if __name__ == '__main__':
    unittest.main()
