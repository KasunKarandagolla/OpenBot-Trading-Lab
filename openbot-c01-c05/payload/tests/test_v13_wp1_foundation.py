"""Behavioral acceptance test suite for OpenBot v1.3 WP1 (Engineering Foundation)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIR = Path(__file__).resolve().parents[1] / 'runtime'
HOST_ORCH_DIR = RUNTIME_DIR
BASELINE_DIR = WORKSPACE_ROOT / 'v13_dev_baseline'

if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from active_research_lock import (
    ActiveResearchLockError,
    acquire_lease,
    inspect_lease,
    release_lease,
    renew_lease,
    verify_lease,
)
from lane_migration import (
    detect_authoritative_lane_events,
    extract_structured_lane,
    revision_safe_backup,
    revision_safe_recover,
)
import c04_handover
import c04_tool
import intelligence_state as ist
import research_session as rs


def _minimal_valid_state(revision: int, run_id: str, cutoff_ms: int, hypotheses=None) -> dict:
    return {
        'schema': ist.STATE_SCHEMA,
        'revision': revision,
        'run_id': run_id,
        'publication_status': 'published',
        'scope_executed': 'complete',
        'timestamps': {
            'anchor_cutoff_ms': cutoff_ms,
            'decision_ms': cutoff_ms + 1000,
            'published_ms': cutoff_ms + 2000,
            'last_complete_cutoff_ms': cutoff_ms,
            'latest_live_observation_ms': None,
        },
        'evidence_registry': {},
        'benchmark_state': {'claims': []},
        'hypotheses': hypotheses or [],
        'attention_registry': [],
        'continuation_recommendation': {'monitoring_disclaimer': 'Invocation-driven only; no monitoring.'},
    }


class TestWP1LeaseLifecycleAndFencing(unittest.TestCase):
    def test_01_lease_persists_across_c01_c03_and_c04_until_terminal_release(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. C01 acquires lease
            lease = acquire_lease(
                td, owner='market_researcher', run_id='run-pipe-1',
                phase='c01_acquiring', controlling_pid=os.getpid(),
            )
            self.assertEqual(lease['fencing_generation'], 1)
            self.assertEqual(inspect_lease(td)['locked'], True)

            # 2. C01 -> C03 -> C03 published (C04 pending) keeps lease active
            renew_lease(td, lease_token=lease['lease_token'], fencing_generation=1, run_id='run-pipe-1', phase='c01_ready')
            renew_lease(td, lease_token=lease['lease_token'], fencing_generation=1, run_id='run-pipe-1', phase='c03_ready')
            renew_lease(td, lease_token=lease['lease_token'], fencing_generation=1, run_id='run-pipe-1', phase='c03_published_c04_pending')

            info = inspect_lease(td)
            self.assertTrue(info['locked'])
            self.assertEqual(info['holder']['phase'], 'c03_published_c04_pending')

            # 3. Competing production run rejected while C04 is pending
            with self.assertRaises(ActiveResearchLockError):
                acquire_lease(td, owner='competing_run', run_id='run-pipe-2', phase='c01_acquiring')

            # 4. C04 session renews to c04_running, then releases on terminal C04 publication
            renew_lease(td, lease_token=lease['lease_token'], fencing_generation=1, run_id='run-pipe-1', phase='c04_running')
            rel = release_lease(td, lease_token=lease['lease_token'], fencing_generation=1, run_id='run-pipe-1', reason='c04_published')
            self.assertTrue(rel['released'])
            self.assertFalse(inspect_lease(td)['locked'])

    def test_02_competing_start_rejected_before_acquisition_work(self):
        with tempfile.TemporaryDirectory() as td:
            runs_dir = Path(td) / 'runs'
            state_dir = Path(td) / 'state'
            runs_dir.mkdir()
            state_dir.mkdir()
            settings = {
                'public_network_authorized': True,
                'runs_dir': str(runs_dir),
                'state_dir': str(state_dir),
            }
            acquire_lease(state_dir, owner='market_researcher', run_id='run-active', phase='c03_published_c04_pending', controlling_pid=os.getpid())
            with mock.patch.object(rs, '_start_locked') as mocked_start:
                with self.assertRaises(ActiveResearchLockError):
                    rs.start(settings, authorized=True)
                mocked_start.assert_not_called()

    def test_03_ttl_expiration_alone_never_displaces_slow_active_session(self):
        with tempfile.TemporaryDirectory() as td:
            old_ms = int(time.time() * 1000) - (3 * 60 * 60 * 1000)  # 3 hours old
            acquire_lease(
                td, owner='slow_researcher', run_id='run-slow',
                phase='c04_running', controlling_pid=os.getpid(),
                ttl_ms=60_000, current_ms=old_ms,
            )
            with self.assertRaises(ActiveResearchLockError) as ctx:
                acquire_lease(td, owner='impatient_run', run_id='run-new', phase='c01_acquiring')
            self.assertEqual(ctx.exception.code, 'heartbeat_stale_but_controlling_pid_alive')

        # Also test when controlling_pid is None (remote/detached): still refuses automatic reclaim
        with tempfile.TemporaryDirectory() as td:
            old_ms = int(time.time() * 1000) - (3 * 60 * 60 * 1000)
            acquire_lease(
                td, owner='detached_researcher', run_id='run-detached',
                phase='c03_ready', controlling_pid=None,
                ttl_ms=60_000, current_ms=old_ms,
            )
            with self.assertRaises(ActiveResearchLockError) as ctx:
                acquire_lease(td, owner='impatient_run', run_id='run-new', phase='c01_acquiring')
            self.assertEqual(ctx.exception.code, 'heartbeat_stale_requires_owner_override_or_dead_pid')

    def test_04_concurrent_stale_reclamation_produces_exactly_one_owner(self):
        with tempfile.TemporaryDirectory() as td:
            # Seed a dead-PID lease
            acquire_lease(
                td, owner='crashed', run_id='run-dead',
                phase='c03_ready', controlling_pid=99999999,
            )
            def try_reclaim(idx: int):
                try:
                    res = acquire_lease(
                        td, owner=f'worker-{idx}', run_id=f'run-win-{idx}',
                        phase='c01_acquiring', controlling_pid=os.getpid(),
                    )
                    return ('ok', res['lease_token'], res['fencing_generation'])
                except ActiveResearchLockError as exc:
                    return ('err', exc.code, None)

            with ThreadPoolExecutor(max_workers=8) as ex:
                outcomes = list(ex.map(try_reclaim, range(8)))

            winners = [o for o in outcomes if o[0] == 'ok']
            losers = [o for o in outcomes if o[0] == 'err']
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(losers), 7)
            self.assertEqual(winners[0][2], 2)  # strictly incremented fencing generation

    def test_05_displaced_owner_cannot_publish_authoritative_state(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / 'intelligence_state.json'
            l1 = acquire_lease(td, owner='writer-1', run_id='run-1', phase='c03_ready', controlling_pid=os.getpid())
            s1 = _minimal_valid_state(1, 'run-1', 1797500000000)
            ist.publish_intelligence_state(
                state_path, s1, expected_revision=0, require_disk_verification=False,
                lease_token=l1['lease_token'], fencing_generation=l1['fencing_generation'], run_id='run-1',
            )
            # Owner overrides and displaces writer-1 -> writer-2 gets fencing_generation=2
            l2 = acquire_lease(
                td, owner='writer-2', run_id='run-2', phase='c01_acquiring',
                controlling_pid=os.getpid(), owner_override=True, override_reason='manual_recovery',
            )
            self.assertEqual(l2['fencing_generation'], 2)

            # Displaced writer-1 tries to publish rev 2 -> MUST be blocked
            s2_stale = _minimal_valid_state(2, 'run-1', 1797503600000)
            with self.assertRaises(ActiveResearchLockError):
                ist.publish_intelligence_state(
                    state_path, s2_stale, expected_revision=1, require_disk_verification=False,
                    lease_token=l1['lease_token'], fencing_generation=l1['fencing_generation'], run_id='run-1',
                )
            # Active writer-2 succeeds
            s2_valid = _minimal_valid_state(2, 'run-2', 1797503600000)
            pub = ist.publish_intelligence_state(
                state_path, s2_valid, expected_revision=1, require_disk_verification=False,
                lease_token=l2['lease_token'], fencing_generation=l2['fencing_generation'], run_id='run-2',
            )
            self.assertEqual(pub['revision'], 2)

    def test_06_interrupted_research_safe_resume_and_abort(self):
        with tempfile.TemporaryDirectory() as td:
            runs_dir = Path(td) / 'runs'
            state_dir = Path(td) / 'state'
            run_id = 'research-20261218T120000Z-abcdef12'
            owner_dir = runs_dir / run_id / 'owner'
            owner_dir.mkdir(parents=True)
            state_dir.mkdir()
            lease = acquire_lease(state_dir, owner='market_researcher', run_id=run_id, phase='c03_ready', controlling_pid=os.getpid())
            (owner_dir / 'state.json').write_text(json.dumps({
                'run_id': run_id, 'status': 'c03_ready',
                'lease_token': lease['lease_token'], 'fencing_generation': lease['fencing_generation'],
            }), encoding='utf-8')
            settings = {'runs_dir': str(runs_dir), 'state_dir': str(state_dir)}
            # Resume via heartbeat/verify succeeds
            v = verify_lease(state_dir, lease_token=lease['lease_token'], fencing_generation=lease['fencing_generation'], run_id=run_id)
            self.assertEqual(v['run_id'], run_id)
            # Safe abort terminates and releases lease
            st = rs.abort_run(settings, run_id, reason='interrupted_by_operator')
            self.assertEqual(st['status'], 'aborted')
            self.assertFalse(inspect_lease(state_dir)['locked'])

    def test_07_read_only_and_isolated_dev_cannot_bypass_production_protection(self):
        with tempfile.TemporaryDirectory() as prod_td, tempfile.TemporaryDirectory() as iso_td:
            acquire_lease(prod_td, owner='prod', run_id='run-prod', phase='c03_ready', controlling_pid=os.getpid())
            # Read-only inspection works without blocking
            self.assertTrue(inspect_lease(prod_td)['locked'])
            # Read-only cannot acquire a lease
            with self.assertRaises(ActiveResearchLockError):
                acquire_lease(prod_td, owner='ro', run_id='run-ro', mode='read_only')
            # isolated_dev works in its own isolated directory
            self.assertIsNone(acquire_lease(iso_td, owner='dev', run_id='run-dev', mode='isolated_dev'))
            # isolated_dev CANNOT bypass an active production lease if pointed at prod_td
            with self.assertRaises(ActiveResearchLockError) as ctx:
                acquire_lease(prod_td, owner='dev', run_id='run-dev', mode='isolated_dev')
            self.assertEqual(ctx.exception.code, 'isolated_dev_bypass_blocked')


class TestWP1LaneMigrationAndAtomicRecovery(unittest.TestCase):
    def test_08_structured_lane_events_five_cases(self):
        prior = [
            {'opportunity_id': 'opp-1', 'symbol': 'ADAUSDT', 'primary_lane': '1h', 'disposition': 'developed'},
            {'opportunity_id': 'opp-2', 'symbol': 'BTCUSDT', 'primary_lane': '1h', 'disposition': 'developed'},
            {'opportunity_id': 'opp-3', 'symbol': 'ETHUSDT', 'primary_lane': '4h', 'disposition': 'developed'},
            {'opportunity_id': 'opp-4', 'symbol': 'XMRUSDT', 'primary_lane': '1h', 'disposition': 'invalidated'},
            {'opportunity_id': 'opp-legacy', 'symbol': 'SOLUSDT', 'horizon': 'short-term swing', 'disposition': 'developed'},
        ]
        new = [
            # Case 1: 1h -> 4h evolution
            {'opportunity_id': 'opp-1-v2', 'predecessor_id': 'opp-1', 'symbol': 'ADAUSDT', 'primary_lane': '4h', 'evolution_reason': 'broadened to 4h range'},
            # Case 2: Coexisting independent 1h & 4h on BTCUSDT (no predecessor replacement)
            {'opportunity_id': 'opp-2', 'symbol': 'BTCUSDT', 'primary_lane': '1h'},
            {'opportunity_id': 'opp-2-4h', 'symbol': 'BTCUSDT', 'primary_lane': '4h'},
            # Case 3: Thesis split (2 successors from opp-3)
            {'opportunity_id': 'opp-3a', 'predecessor_id': 'opp-3', 'symbol': 'ETHUSDT', 'primary_lane': '4h', 'evolution_reason': 'swing leg'},
            {'opportunity_id': 'opp-3b', 'predecessor_id': 'opp-3', 'symbol': 'ETHUSDT', 'primary_lane': '1h', 'evolution_reason': 'tactical pullback'},
            # Case 4: Invalidated prior thesis -> preserved untouched (no fabricated migration)
            {'opportunity_id': 'opp-4-new', 'predecessor_id': 'opp-4', 'symbol': 'XMRUSDT', 'primary_lane': '4h', 'evolution_reason': 'ignored'},
            # Case 5: Legacy ambiguous prose horizon -> unknown, no invented migration
            {'opportunity_id': 'opp-legacy-v2', 'predecessor_id': 'opp-legacy', 'symbol': 'SOLUSDT', 'horizon': 'multi-day swing'},
        ]
        events = detect_authoritative_lane_events(prior, new, cutoff_ms=1797508799999, run_id='run-3')
        kinds = [(e['kind'], e['opportunity_id'], e['from_lane'], e['to_lane']) for e in events]
        self.assertIn(('lane_migration', 'opp-1-v2', '1h', '4h'), kinds)
        self.assertIn(('thesis_split', 'opp-3a', '4h', '4h'), kinds)
        self.assertIn(('thesis_split', 'opp-3b', '4h', '1h'), kinds)
        self.assertEqual(len(events), 3)
        # Verify ambiguous legacy horizon returns unknown
        self.assertEqual(extract_structured_lane(prior[4]), (None, 'unknown'))

    def test_09_revision_safe_recovery_blocks_unsafe_rollback_and_handles_crash_scenarios(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / 'intelligence_state.json'
            # Publish rev 1, then rev 2 (creates rev-1 .bak)
            ist.publish_intelligence_state(target, _minimal_valid_state(1, 'r1', 1797500000000), expected_revision=0, require_disk_verification=False)
            ist.publish_intelligence_state(target, _minimal_valid_state(2, 'r2', 1797503600000), expected_revision=1, require_disk_verification=False)

            # Scenario A: Valid rev 2 exists (e.g. commit succeeded, receipt lost) -> MUST NOT roll back to rev 1
            res = revision_safe_recover(target, expected_min_revision=1)
            self.assertFalse(res['recovered'])
            self.assertEqual(res['reason'], 'target_valid_refused_rollback')
            self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['revision'], 2)

            # Scenario B: Crash BEFORE replacement (invalid candidate fails validation) -> rev 2 untouched, staging cleaned
            bad_state = {'schema': 'wrong', 'revision': 3}
            with self.assertRaises(ist.StateValidationError):
                ist.publish_intelligence_state(target, bad_state, expected_revision=2, require_disk_verification=False)
            self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['revision'], 2)
            self.assertFalse((Path(td) / 'intelligence_state.staging.json').exists())

            # Scenario C: Target corrupted, but expected_min_revision=2 > backup rev 1 -> refuses unsafe older restore
            target.write_text('{corrupt', encoding='utf-8')
            res_old = revision_safe_recover(target, expected_min_revision=2)
            self.assertFalse(res_old['recovered'])
            self.assertEqual(res_old['reason'], 'backup_revision_older_than_expected_min')

            # Scenario D: Target corrupted and backup rev 1 satisfies expected_min_revision=1 -> recovers cleanly
            res_ok = revision_safe_recover(target, expected_min_revision=1)
            self.assertTrue(res_ok['recovered'])
            self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['revision'], 1)


class TestWP1RemainingAdjustmentsAndBaseline(unittest.TestCase):
    def test_10_all_authorized_alias_rejects_mixed_lists(self):
        from c03_evidence import Evidence
        ev = object.__new__(Evidence)
        ev.symbols = ['BTCUSDT', 'ETHUSDT']
        self.assertEqual(ev.scope('ALL_AUTHORIZED'), ['BTCUSDT', 'ETHUSDT'])
        self.assertEqual(ev.scope(['ALL_AUTHORIZED']), ['BTCUSDT', 'ETHUSDT'])
        with self.assertRaises(ValueError):
            ev.scope(['ALL_AUTHORIZED', 'BTCUSDT'])
        with self.assertRaises(ValueError):
            ev.scope(['ALL_AUTHORIZED', 'UNAUTHORIZEDUSDT'])

    def test_11_docker_diagnostics_bounded_and_sanitized(self):
        with tempfile.TemporaryDirectory() as td:
            qpath = Path(td) / 'qual.json'
            qpath.write_text(json.dumps({
                'status': 'qualification_checks_passed',
                'image_id': 'sha256:' + 'b' * 64,
                'container_checks': {'uid_nonroot': True, 'readonly_app': True, 'host_mount_paths_absent': True, 'interfaces': ['lo']},
                'safe_computation': True, 'timeout': True, 'blocked_operations': 3,
            }), encoding='utf-8')
            leaky = subprocess.CompletedProcess(
                args=['docker'], returncode=1, stdout='',
                stderr='failed at /home/secret/path token=supersecret123 ' + ('x' * 400),
            )
            with mock.patch('shutil.which', return_value='/usr/bin/docker'), \
                 mock.patch('subprocess.run', return_value=leaky):
                out = rs.qualified_worker({'worker_qualification_file': str(qpath)})
            self.assertFalse(out['isolated_worker_qualified'])
            self.assertNotIn('supersecret123', out['worker_status'])
            self.assertNotIn('/home/secret/path', out['worker_status'])

    def test_12_c04_registry_pinning_detects_revision_drift(self):
        with tempfile.TemporaryDirectory() as td:
            reg_p = Path(td) / 'intelligence_state.json'
            reg_p.write_text(json.dumps({'revision': 7, 'evidence_registry': {}}), encoding='utf-8')
            cfg = {
                'decision_ms': 1797508800000,
                'registry_path': str(reg_p),
                'runs_root': td,
                'base_state_revision': 6,  # drifted!
                'case_root': td,
                'run_id': 'r1',
                'cutoff_ms': 1797508799999,
                'handover_sha256': 'a' * 64,
            }
            with self.assertRaises(ValueError) as ctx:
                c04_tool._build_workspace(cfg)
            self.assertIn('revision drift', str(ctx.exception))

    def test_13_visual_contract_example_passes_actual_validator(self):
        md = (RUNTIME_DIR / 'C04_DRAFT_CONTRACT.md').read_text(encoding='utf-8')
        blocks = re.findall(r'```json\s*(\{.*?\})\s*```', md, flags=re.S)
        vr = json.loads(blocks[0])
        # Substitute real 64-hex / 32-hex test digests into the contract example placeholders
        vr['chart_sha256'] = 'a' * 64
        vr['adjudication']['supporting_handles'] = ['1' * 32]
        blockers = []
        c04_handover._validate_visual_records([vr], 'EXAMPLEUSDT', {'1' * 32}, blockers)
        self.assertEqual(blockers, [])

        # Confirm validator rejects invalid verdict and non-bool material_change
        bad_verdict = json.loads(json.dumps(vr))
        bad_verdict['adjudication']['verdict'] = 'looks_good'
        with self.assertRaises(ValueError):
            c04_handover._validate_visual_records([bad_verdict], 'EXAMPLEUSDT', {'1' * 32}, [])
        bad_bool = json.loads(json.dumps(vr))
        bad_bool['material_change'] = 'true'
        with self.assertRaises(ValueError):
            c04_handover._validate_visual_records([bad_bool], 'EXAMPLEUSDT', {'1' * 32}, [])

    def test_14_version_bindings_and_orchestrator_timing_fields(self):
        self.assertEqual(rs.VERSION, '1.4.0-rc7-dev14-c2.1-v41i1')
        self.assertEqual(rs.RELEASE_ID, '1.4.0-rc7-dev14-c2.1-v41i1')
        orch_src = (HOST_ORCH_DIR / 'c04_orchestrator.py').read_text(encoding='utf-8')
        self.assertIn("ORCHESTRATOR_VERSION = '1.4.0-rc7-dev14-c2.1-v41i1'", orch_src)
        for field in ('evidence_cutoff_ms', 'c04_session_start_ms', 'draft_completed_ms', 'published_ms', 'operator_delivery_ms'):
            self.assertIn(f"'{field}'", orch_src)
        self.assertIn("publication_receipt.json", orch_src)

    def test_15_rc3_baseline_files_remain_untouched(self):
        sums_file = BASELINE_DIR / 'PACKAGE_SHA256SUMS.txt'
        if not sums_file.is_file():
            self.skipTest('host-only baseline PACKAGE_SHA256SUMS.txt not included in portable repo')
        checked = 0
        for line in sums_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line:
                continue
            expected_sha, rel_path = line.split(None, 1)
            rel_path = rel_path.lstrip('*')
            fp = BASELINE_DIR / rel_path
            self.assertTrue(fp.is_file(), f'missing baseline file: {rel_path}')
            actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
            self.assertEqual(actual_sha, expected_sha, f'baseline modified: {rel_path}')
            checked += 1
        self.assertGreater(checked, 100)


if __name__ == '__main__':
    unittest.main()
