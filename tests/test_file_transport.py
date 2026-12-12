"""Offline transport checks; responses are fixtures, not model executions."""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from researcher import file_transport as transport
from researcher.contracts import ContractError, encode
from researcher.settings import ROOT


class FileTransport(unittest.TestCase):
    def setUp(self):
        (ROOT/'work').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=ROOT/'work')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.request = {'stage':'DISCOVERY', 'material_sha256':'a'*64, 'question_limit':1,
            'evidence':[{'id':'R1','citations':{'E1':{'value':'fixture'}}}]}
        self.reply = {'schema_version':'openbot.ai-research.reply.v1', 'stage':'DISCOVERY',
            'material_sha256':'a'*64, 'trade_authorization':False, 'rows':[{
                'row_id':'R1','family':'F4','method':'M05','direction':'BEARISH','stage':'EARLY',
                'support':['E1'],'contradiction':[],'rival':'F2',
                'question':'VERIFY_METHOD_SEQUENCE','expiry':'NEXT_CLOSED_RESPONSE'}]}

    def draft(self, reply):
        (self.root/'discovery'/'draft.json').write_text(encode(reply), encoding='utf-8')

    def rewrite_ready(self, **changes):
        path = self.root/'discovery'/'ready.json'
        ready = json.loads(path.read_text(encoding='utf-8'))
        ready.update(changes)
        path.write_text(encode(ready, compact=True)+'\n', encoding='utf-8')
        return ready

    def expire_ready(self, *, deadline_offset=-2, grace=0):
        now = time.monotonic()
        ready = json.loads((self.root/'discovery'/'ready.json').read_text(encoding='utf-8'))
        deadline = now + deadline_offset
        return self.rewrite_ready(deadline_monotonic=deadline,
            accept_until_monotonic=deadline+grace,
            published_monotonic=deadline-ready['stage_window_seconds'])

    def start_wait(self, seconds):
        outcome = {}
        def run():
            try:
                outcome['raw'] = transport.wait(self.root, 'DISCOVERY', seconds,
                    request=self.request, evidence='evidence')
            except BaseException as error:
                outcome['error'] = error
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, outcome

    def test_atomic_submission_duplicate_conflict_and_wait(self):
        transport.publish(self.root, self.request, 'evidence', 20)
        self.draft(self.reply)
        self.assertEqual(transport.submit(self.root, 'DISCOVERY')['status'], 'ACCEPTED')
        self.assertEqual(transport.submit(self.root, 'DISCOVERY')['status'], 'ALREADY_ACCEPTED')
        self.assertEqual(json.loads(transport.wait(self.root, 'DISCOVERY', 2,
            request=self.request, evidence='evidence')), self.reply)
        self.draft({**self.reply, 'rows':[]})
        with self.assertRaisesRegex(ContractError, 'FILE_SUBMISSION_CONFLICT'):
            transport.submit(self.root, 'DISCOVERY')

    def test_premature_invalid_citation_and_tampering(self):
        with self.assertRaisesRegex(ContractError, 'FILE_STAGE_ORDER'):
            transport.publish(self.root, {**self.request,'stage':'SHORTLIST'}, 'evidence', 20)
        transport.publish(self.root, self.request, 'evidence', 20)
        bad = {**self.reply, 'rows':[{**self.reply['rows'][0], 'support':['BAD']}]}
        self.draft(bad)
        with self.assertRaisesRegex(ContractError, 'NO_VALID_DISCOVERY_HYPOTHESES'):
            transport.submit(self.root, 'DISCOVERY')
        self.draft(self.reply)
        (self.root/'discovery'/'evidence.txt').write_text('changed', encoding='utf-8')
        with self.assertRaisesRegex(ContractError, 'FILE_STAGE_INTEGRITY'):
            transport.submit(self.root, 'DISCOVERY')

    def test_timeout_rejects_expired_stage_and_confines_root(self):
        transport.publish(self.root, self.request, 'evidence', 1)
        self.expire_ready(deadline_offset=-2, grace=0)
        self.draft(self.reply)
        with self.assertRaisesRegex(ContractError, 'FILE_STAGE_TIMEOUT'):
            transport.submit(self.root, 'DISCOVERY')
        self.assertFalse((self.root/'discovery'/'accepted.json').exists())
        with self.assertRaisesRegex(ContractError, 'FILE_STAGE_TIMEOUT'):
            transport.wait(self.root, 'DISCOVERY', 0, request=self.request, evidence='evidence')
        with self.assertRaises(ContractError):
            transport.publish(ROOT.parent, self.request, 'evidence', 20)

    def test_backward_wall_adjustment_does_not_reject_valid_draft(self):
        ready = transport.publish(self.root, self.request, 'evidence', 1)
        self.draft(self.reply)
        original = transport.time.time
        with patch.object(transport.time, 'time',
                          side_effect=lambda: original() - 3600):
            with patch.object(transport, 'DRAFT_SETTLE_SECONDS', 0):
                raw = transport.wait(self.root, 'DISCOVERY', 1,
                    request=self.request, evidence='evidence')
        self.assertEqual(json.loads(raw), self.reply)
        accepted = json.loads((self.root/'discovery'/'accepted.json').read_text(encoding='utf-8'))
        self.assertEqual(accepted['accepted_by'], 'worker_deadline')
        self.assertEqual(accepted['timeliness']['basis'], transport.WORKER_OBSERVATION)
        self.assertEqual(accepted['timeliness']['deadline_monotonic'],
                         ready['deadline_monotonic'])

    def test_forward_wall_adjustment_does_not_end_valid_wait(self):
        transport.publish(self.root, self.request, 'evidence', 1)
        self.draft(self.reply)
        original = transport.time.time
        with patch.object(transport.time, 'time',
                          side_effect=lambda: original() + 3600):
            with patch.object(transport, 'DRAFT_SETTLE_SECONDS', 0):
                raw = transport.wait(self.root, 'DISCOVERY', 1,
                    request=self.request, evidence='evidence')
        self.assertEqual(json.loads(raw), self.reply)

    def test_repeated_wall_adjustments_do_not_reset_or_extend(self):
        with patch.object(transport, 'ACCEPTANCE_GRACE_SECONDS', 0), \
                patch.object(transport, 'DRAFT_SETTLE_SECONDS', 0):
            transport.publish(self.root, self.request, 'evidence', 1)
            original = transport.time.time
            calls = {'n': 0}
            def stepping():
                calls['n'] += 1
                return original() + (50 if calls['n'] % 2 else -50)
            start = time.monotonic()
            with patch.object(transport.time, 'time', side_effect=stepping):
                with self.assertRaisesRegex(ContractError, 'FILE_STAGE_TIMEOUT'):
                    transport.wait(self.root, 'DISCOVERY', 1,
                        request=self.request, evidence='evidence')
            elapsed = time.monotonic() - start
        self.assertLess(elapsed, 3)
        submission = json.loads((self.root/'discovery'/'submission.json').read_text(encoding='utf-8'))
        self.assertEqual(submission['state'], 'TIMED_OUT')
        self.assertFalse((self.root/'discovery'/'accepted.json').exists())

    def test_lock_contention_before_wait_is_not_clock_uncertainty(self):
        transport.publish(self.root, self.request, 'evidence', 2)
        self.draft(self.reply)
        import fcntl
        stream = (self.root/'discovery'/'.lock').open('ab')
        fcntl.flock(stream, fcntl.LOCK_EX)
        def release():
            time.sleep(1.3)
            fcntl.flock(stream, fcntl.LOCK_UN)
            stream.close()
        thread = threading.Thread(target=release, daemon=True)
        thread.start()
        try:
            with patch.object(transport, 'DRAFT_SETTLE_SECONDS', 0):
                raw = transport.wait(self.root, 'DISCOVERY', 2,
                    request=self.request, evidence='evidence')
        finally:
            thread.join(3)
        self.assertEqual(json.loads(raw), self.reply)
        self.assertFalse(thread.is_alive())

    def test_delayed_ready_read_is_not_clock_uncertainty(self):
        transport.publish(self.root, self.request, 'evidence', 2)
        self.draft(self.reply)
        original = transport._read
        first = {'done': False}
        def slow(path, limit):
            if not first['done'] and Path(path).name == 'ready.json':
                first['done'] = True
                time.sleep(1.3)
            return original(path, limit)
        with patch.object(transport, '_read', side_effect=slow):
            with patch.object(transport, 'DRAFT_SETTLE_SECONDS', 0):
                raw = transport.wait(self.root, 'DISCOVERY', 2,
                    request=self.request, evidence='evidence')
        self.assertEqual(json.loads(raw), self.reply)

    def test_valid_in_time_submission_binds_deadline_and_draft_time(self):
        ready = transport.publish(self.root, self.request, 'evidence', 30)
        self.assertTrue(ready['submit_before_utc'].endswith('Z'))
        self.assertTrue(ready['accept_until_utc'].endswith('Z'))
        self.assertGreater(ready['accept_until_unix'], ready['deadline_unix'])
        self.draft(self.reply)
        draft_mtime = (self.root/'discovery'/'draft.json').stat().st_mtime
        result = transport.submit(self.root, 'DISCOVERY')
        self.assertEqual(result['status'], 'ACCEPTED')
        accepted = json.loads((self.root/'discovery'/'accepted.json').read_text(encoding='utf-8'))
        self.assertEqual(accepted['accepted_by'], 'submit')
        self.assertEqual(accepted['deadline_unix'], ready['deadline_unix'])
        self.assertEqual(accepted['draft_mtime_unix'], draft_mtime)
        self.assertLessEqual(accepted['draft_mtime_unix'], accepted['deadline_unix'])

    def test_near_deadline_draft_is_accepted_before_deadline(self):
        transport.publish(self.root, self.request, 'evidence', 30)
        self.expire_ready(deadline_offset=1, grace=15)
        self.draft(self.reply)
        result = transport.submit(self.root, 'DISCOVERY')
        self.assertEqual(result['status'], 'ACCEPTED')
        accepted = json.loads((self.root/'discovery'/'accepted.json').read_text(encoding='utf-8'))
        self.assertEqual(accepted['accepted_by'], 'submit')
        self.assertEqual(accepted['timeliness']['basis'], transport.SUBMIT_WINDOW)
        self.assertLessEqual(accepted['timeliness']['observed_monotonic'],
                             accepted['timeliness']['deadline_monotonic'])

    def test_submit_is_not_rejected_by_backward_wall_adjustment(self):
        transport.publish(self.root, self.request, 'evidence', 1)
        self.draft(self.reply)
        original = transport.time.time
        with patch.object(transport.time, 'time',
                          side_effect=lambda: original() - 7200):
            result = transport.submit(self.root, 'DISCOVERY')
        self.assertEqual(result['status'], 'ACCEPTED')
        accepted = json.loads((self.root/'discovery'/'accepted.json').read_text(encoding='utf-8'))
        self.assertEqual(accepted['timeliness']['basis'], transport.SUBMIT_WINDOW)

    def test_legacy_ready_record_retains_wall_fallback(self):
        transport.publish(self.root, self.request, 'evidence', 30)
        ready = json.loads((self.root/'discovery'/'ready.json').read_text(encoding='utf-8'))
        for name in ('published_monotonic', 'deadline_monotonic',
                     'accept_until_monotonic', 'monotonic_boot_id',
                     'timing_domain'):
            ready.pop(name)
        (self.root/'discovery'/'ready.json').write_text(
            encode(ready, compact=True)+'\n', encoding='utf-8')
        self.draft(self.reply)
        result = transport.submit(self.root, 'DISCOVERY')
        self.assertEqual(result['status'], 'ACCEPTED')
        accepted = json.loads((self.root/'discovery'/'accepted.json').read_text(encoding='utf-8'))
        self.assertEqual(accepted['timeliness'], {'basis': 'LEGACY_WALL_MTIME'})

    def test_legacy_ready_record_keeps_clock_uncertainty_guard(self):
        transport.publish(self.root, self.request, 'evidence', 30)
        ready = json.loads((self.root/'discovery'/'ready.json').read_text(encoding='utf-8'))
        for name in ('published_monotonic', 'deadline_monotonic',
                     'accept_until_monotonic', 'monotonic_boot_id',
                     'timing_domain'):
            ready.pop(name)
        (self.root/'discovery'/'ready.json').write_text(
            encode(ready, compact=True)+'\n', encoding='utf-8')
        self.draft(self.reply)
        with patch('researcher.file_transport.time.time',
                   return_value=ready['deadline_unix'] - 40):
            with self.assertRaisesRegex(ContractError, 'FILE_STAGE_CLOCK_UNCERTAINTY'):
                transport.wait(self.root, 'DISCOVERY', 0,
                               request=self.request, evidence='evidence')
        submission = json.loads((self.root/'discovery'/'submission.json').read_text(encoding='utf-8'))
        self.assertEqual(submission['reason'], 'FILE_STAGE_CLOCK_UNCERTAINTY')

    def test_late_draft_is_rejected_and_not_accepted(self):
        ready = transport.publish(self.root, self.request, 'evidence', 1)
        self.expire_ready(deadline_offset=-2, grace=0)
        self.draft(self.reply)
        stamp = ready['deadline_unix'] + 1
        os.utime(self.root/'discovery'/'draft.json', (stamp, stamp))
        with self.assertRaisesRegex(ContractError, 'FILE_STAGE_TIMEOUT'):
            transport.submit(self.root, 'DISCOVERY')
        self.assertFalse((self.root/'discovery'/'accepted.json').exists())
        submission = json.loads((self.root/'discovery'/'submission.json').read_text(encoding='utf-8'))
        self.assertEqual(submission['state'], 'REJECTED')
        self.assertEqual(submission['reason'], 'FILE_STAGE_TIMEOUT')

    def test_worker_waits_while_ai_prepares_then_accepts(self):
        transport.publish(self.root, self.request, 'evidence', 1)
        faults = []
        def prepare():
            try:
                time.sleep(.25)
                self.draft(self.reply)
            except BaseException as error:
                faults.append(error)
        thread = threading.Thread(target=prepare, daemon=True)
        thread.start()
        with patch.object(transport, 'DRAFT_SETTLE_SECONDS', 0):
            raw = transport.wait(self.root, 'DISCOVERY', 1, request=self.request, evidence='evidence')
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(faults, [])
        self.assertEqual(json.loads(raw), self.reply)
        accepted = json.loads((self.root/'discovery'/'accepted.json').read_text(encoding='utf-8'))
        self.assertEqual(accepted['accepted_by'], 'worker_deadline')

    def test_written_but_not_submitted_draft_is_accepted_at_deadline(self):
        transport.publish(self.root, self.request, 'evidence', 1)
        self.draft(self.reply)
        with patch.object(transport, 'DRAFT_SETTLE_SECONDS', 0):
            raw = transport.wait(self.root, 'DISCOVERY', 1, request=self.request, evidence='evidence')
        self.assertEqual(json.loads(raw), self.reply)
        submission = json.loads((self.root/'discovery'/'submission.json').read_text(encoding='utf-8'))
        self.assertEqual(submission['state'], 'ACCEPTED')

    def test_delayed_submit_of_observed_timely_draft_is_accepted(self):
        transport.publish(self.root, self.request, 'evidence', 2)
        self.draft(self.reply)
        with patch.object(transport, 'DRAFT_SETTLE_SECONDS', 2):
            thread, outcome = self.start_wait(2)
            time.sleep(2.2)
            with self.assertRaisesRegex(ContractError, 'FILE_STAGE_TIMEOUT'):
                transport.submit(self.root, 'DISCOVERY')
            submission = json.loads((self.root/'discovery'/'submission.json').read_text(encoding='utf-8'))
            self.assertEqual(submission['state'], 'SUBMITTED')
            thread.join(6)
        self.assertFalse(thread.is_alive())
        self.assertNotIn('error', outcome)
        self.assertEqual(json.loads(outcome['raw']), self.reply)
        accepted = json.loads((self.root/'discovery'/'accepted.json').read_text(encoding='utf-8'))
        self.assertEqual(accepted['accepted_by'], 'worker_deadline')
        self.assertEqual(accepted['timeliness']['basis'], transport.WORKER_OBSERVATION)

    def test_worker_rejects_predeadline_draft_after_acceptance_grace(self):
        transport.publish(self.root, self.request, 'evidence', 30)
        self.expire_ready(deadline_offset=-20, grace=0)
        self.draft(self.reply)
        stamp = time.time() - 1
        os.utime(self.root/'discovery'/'draft.json', (stamp, stamp))
        with self.assertRaisesRegex(ContractError, 'FILE_STAGE_TIMEOUT'):
            transport.wait(self.root, 'DISCOVERY', 30,
                           request=self.request, evidence='evidence')
        self.assertFalse((self.root/'discovery'/'accepted.json').exists())

    def test_draft_modified_after_timely_observation_is_not_accepted(self):
        with patch.object(transport, 'ACCEPTANCE_GRACE_SECONDS', 2), \
                patch.object(transport, 'DRAFT_SETTLE_SECONDS', 1):
            transport.publish(self.root, self.request, 'evidence', 1)
            self.draft(self.reply)
            thread, outcome = self.start_wait(1)
            time.sleep(1.2)
            self.draft({**self.reply, 'rows': []})
            thread.join(6)
        self.assertFalse(thread.is_alive())
        self.assertIn('error', outcome)
        self.assertIn('FILE_STAGE_TIMEOUT', str(outcome['error']))
        self.assertFalse((self.root/'discovery'/'accepted.json').exists())
        submission = json.loads((self.root/'discovery'/'submission.json').read_text(encoding='utf-8'))
        self.assertEqual(submission['state'], 'TIMED_OUT')
        self.assertEqual(submission['diagnostic']['detail'],
                         'DRAFT_CHANGED_AFTER_TIMELY_OBSERVATION')

    def test_incomplete_draft_is_not_accepted(self):
        with patch.object(transport, 'ACCEPTANCE_GRACE_SECONDS', 0), \
                patch.object(transport, 'DRAFT_SETTLE_SECONDS', 0):
            transport.publish(self.root, self.request, 'evidence', 1)
            (self.root/'discovery'/'draft.json').write_text('{', encoding='utf-8')
            with self.assertRaisesRegex(ContractError, 'FILE_STAGE_TIMEOUT'):
                transport.wait(self.root, 'DISCOVERY', 1,
                    request=self.request, evidence='evidence')
        self.assertFalse((self.root/'discovery'/'accepted.json').exists())
        submission = json.loads((self.root/'discovery'/'submission.json').read_text(encoding='utf-8'))
        self.assertEqual(submission['state'], 'TIMED_OUT')

    def test_wrong_stage_ready_is_rejected(self):
        transport.publish(self.root, self.request, 'evidence', 30)
        self.draft(self.reply)
        self.rewrite_ready(stage='SHORTLIST')
        with self.assertRaisesRegex(ContractError, 'FILE_STAGE_INTEGRITY'):
            transport.submit(self.root, 'DISCOVERY')
        self.assertFalse((self.root/'discovery'/'accepted.json').exists())

    def test_invalid_then_corrected_draft_is_explicitly_rejected_then_accepted(self):
        transport.publish(self.root, self.request, 'evidence', 30)
        (self.root/'discovery'/'draft.json').write_text('{', encoding='utf-8')
        with self.assertRaisesRegex(ContractError, 'AGENT_REPLY_JSON'):
            transport.submit(self.root, 'DISCOVERY')
        submission = json.loads((self.root/'discovery'/'submission.json').read_text(encoding='utf-8'))
        self.assertEqual(submission['state'], 'REJECTED')
        self.assertEqual(submission['reason'], 'AGENT_REPLY_JSON')
        self.assertFalse((self.root/'discovery'/'accepted.json').exists())
        self.draft(self.reply)
        self.assertEqual(transport.submit(self.root, 'DISCOVERY')['status'], 'ACCEPTED')

    def test_status_recovers_interrupted_worker_without_replay(self):
        from researcher import openbot_runner as runner
        job = '20261201T000000Z-' + 'd'*32
        with patch.object(runner, 'BASE', self.root):
            folder = runner._job(job)
            review = folder/'review'
            ready = transport.publish(review, self.request, 'evidence', 30)
            (review/'discovery'/'draft.json').write_text(encode(self.reply), encoding='utf-8')
            runner._write(folder/'state.json', {'job_id':job, 'state':'FILE_REVIEW_READY',
                'review_transport':runner.FILE_TRANSPORT, 'ai_stage':'DISCOVERY', 'commit':'a'*40,
                'authorization':'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED',
                'provider_model':{'provider':None,'model':None},
                'created_at_utc':'2026-12-01T00:00:00Z', 'trade_authorization':False})
            live = runner.file_status(job)
            self.assertEqual(live['state'], 'FILE_REVIEW_READY')
            self.assertEqual(live['draft_state'], 'DRAFT_WRITTEN')
            self.assertEqual(live['deadline_unix'], ready['deadline_unix'])
            self.assertGreater(live['remaining_seconds'], 0)
            self.assertTrue(live['submit_before_utc'].endswith('+00:00'))
            self.assertIn('file-submit --job-id '+job+' --stage DISCOVERY', live['submit_command'])
            with patch.object(runner.time, 'time',
                              return_value=ready['published_at_unix'] - 3600):
                shifted = runner.file_status(job)
            self.assertEqual(shifted['timing_basis'], 'MONOTONIC')
            self.assertEqual(shifted['draft_state'], 'DRAFT_WRITTEN')
            self.assertGreater(shifted['remaining_seconds'], 0)
            runner._write(folder/'process.json', {'pid':1})
            with patch.object(runner, '_process_alive', return_value=False):
                dead = runner.file_status(job)
            self.assertEqual(dead['state'], 'INTERRUPTED')
            self.assertEqual(dead['draft_state'], 'DRAFT_WRITTEN')
            self.assertIn('no automatic replay', dead['next_action'])
            with self.assertRaisesRegex(ContractError, 'FILE_STAGE_ORDER'):
                runner.run_file_job(job)

    def test_restart_recovers_only_a_hash_valid_final_report_checkpoint(self):
        from contextlib import nullcontext
        from researcher import openbot_runner as runner
        with patch.object(runner,'BASE',self.root), patch.object(runner,'_file_guard',
                side_effect=lambda *_args,**_kwargs:nullcontext()):
            job='20261201T000000Z-'+'f'*32
            folder=runner._job(job)
            commit='a'*40
            state={'job_id':job,'state':'INTERRUPTED','review_transport':runner.FILE_TRANSPORT,
                'commit':commit,'trade_authorization':False,'created_at_utc':'2026-12-01T00:00:00Z'}
            runner._write(folder/'state.json',state)
            report={'job_id':job,'trade_authorization':False,
                'ai_research':{'state':'AI_RESEARCH_COMPLETE'},'point_reconciliation':{'source_faults':[]}}
            (folder/'report.json').write_text(encode(report),encoding='utf-8')
            runner._write_completion_checkpoint(folder,job,commit,'COMPLETED')
            recovered=runner.file_status(job)
            self.assertEqual(recovered['state'],'COMPLETED')
            self.assertEqual(recovered['report_recovery'],'VERIFIED_FINAL_REPORT_CHECKPOINT')

            damaged='20261201T000000Z-'+'e'*32
            damaged_folder=runner._job(damaged)
            runner._write(damaged_folder/'state.json',{**state,'job_id':damaged})
            damaged_report={**report,'job_id':damaged}
            (damaged_folder/'report.json').write_text(encode(damaged_report),encoding='utf-8')
            runner._write_completion_checkpoint(damaged_folder,damaged,commit,'COMPLETED')
            (damaged_folder/'report.json').write_text(encode({**damaged_report,'shortlist':[{'tampered':True}]}),
                encoding='utf-8')
            rejected=runner.file_status(damaged)
            self.assertEqual(rejected['state'],'INTERRUPTED')

    def test_accepted_discovery_unlocks_next_stage(self):
        shortlist = {'stage':'SHORTLIST', 'material_sha256':'b'*64, 'question_limit':1,
            'evidence':[{'id':'R1','citations':{'E1':{'value':'fixture'}}}]}
        with self.assertRaisesRegex(ContractError, 'FILE_STAGE_ORDER'):
            transport.publish(self.root, shortlist, 'shortlist evidence', 30)
        transport.publish(self.root, self.request, 'evidence', 30)
        self.draft(self.reply)
        transport.submit(self.root, 'DISCOVERY')
        ready = transport.publish(self.root, shortlist, 'shortlist evidence', 30)
        self.assertEqual(ready['stage'], 'SHORTLIST')
        self.assertTrue((self.root/'shortlist'/'ready.json').is_file())

    def test_file_worker_exports_complete_and_failed_reports_without_private_records(self):
        from researcher import openbot_runner as runner
        job = '20261201T000000Z-' + 'a'*32
        with patch.object(runner, 'BASE', self.root), patch.object(runner, 'load_private', side_effect=AssertionError('private')):
            folder = runner._job(job)
            state = {'job_id':job,'state':'STARTING','review_transport':runner.FILE_TRANSPORT,
                'commit':'a'*40,'authorization':'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED',
                'provider_model':{'provider':None,'model':None},'created_at_utc':'2026-12-01T00:00:00Z',
                'trade_authorization':False}
            runner._write(folder/'state.json', state)
            report = {'ai_research':{'state':'AI_RESEARCH_COMPLETE'}, 'trade_authorization':False, 'shortlist':[]}
            with patch('researcher.discovery.scan_market_research', return_value=report):
                result = runner.run_file_job(job)
            self.assertEqual(result['state'], 'COMPLETED')
            self.assertTrue((folder/'report.json').is_file())
            self.assertIn('attachment_path', result)
            other = '20261201T000000Z-' + 'b'*32
            folder = runner._job(other)
            runner._write(folder/'state.json', {**state, 'job_id':other})
            with patch('researcher.discovery.scan_market_research', side_effect=ContractError('TEST_FAILURE')):
                result = runner.run_file_job(other)
            self.assertEqual(result['state'], 'FAILED')
            self.assertEqual(json.loads((folder/'report.json').read_text())['reason'], 'TEST_FAILURE')
            runner._write(folder/'state.json', {**state, 'job_id':other, 'state':'FAILED',
                'report_path':'/home/runner/report.json'})
            with self.assertRaises(ContractError):
                runner.file_status(other)
            runner._write(folder/'state.json', {**state, 'job_id':other, 'state':'FILE_REVIEW_READY',
                'ai_stage':'DISCOVERY'})
            ready = runner.file_status(other)
            self.assertTrue(ready['evidence_path'].endswith('/review/discovery/evidence.txt'))
            runner._write(folder/'state.json', {**state, 'job_id':other, 'state':'FILE_REVIEW_READY',
                'ai_stage':'../../outside'})
            with self.assertRaisesRegex(ContractError, 'FILE_STAGE_INVALID'):
                runner.file_status(other)

    def test_optional_point_source_failure_keeps_file_report_partial(self):
        from researcher import openbot_runner as runner
        job='20261201T000000Z-'+'e'*32
        state={'job_id':job,'state':'STARTING','review_transport':runner.FILE_TRANSPORT,
            'commit':'a'*40,'authorization':'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED',
            'provider_model':{'provider':None,'model':None},'created_at_utc':'2026-12-01T00:00:00Z',
            'trade_authorization':False}
        report={'ai_research':{'state':'AI_RESEARCH_COMPLETE'},
            'point_reconciliation':{'source_faults':[{'code':'CURRENT_BOOK_REFRESH_FAILED'}]},
            'shortlist':[{'card_id':'C01','reasoning_status':'FILE_VALIDATED_SHORTLIST'}],
            'trade_authorization':False}
        with patch.object(runner,'BASE',self.root):
            folder=runner._job(job);runner._write(folder/'state.json',state)
            with patch('researcher.discovery.scan_market_research',return_value=report):
                result=runner.run_file_job(job)
        saved=json.loads((folder/'report.json').read_text(encoding='utf-8'))
        self.assertEqual(result['state'],'PARTIAL')
        self.assertEqual(saved['shortlist'],report['shortlist'])
        self.assertEqual(saved['point_reconciliation'],report['point_reconciliation'])
        self.assertFalse(saved['trade_authorization'])

    def test_failed_file_scan_preserves_accepted_replies_and_never_exposes_stale_handoffs(self):
        from researcher import openbot_runner as runner
        from researcher.contracts import ResearchExecutionFailure
        job='20261201T000000Z-'+'c'*32
        discovery={'rows':[{'row_id':'R01'}]}
        shortlist={'rows':[{'id':'C01','decision':'WATCH'}]}
        report={'schema_version':'openbot.market-research.v5','job_id':job,
            'ai_research':{'state':'AI_RESEARCH_COMPLETE','stages':{'DISCOVERY':{'reply':discovery},
                'SHORTLIST':{'reply':shortlist}}},'shortlist':[{'card_id':'C01'}],
            'conditional_research_candidates':[{'card_id':'C02'}],'trade_authorization':False,
            'partial_research_preserved':{'accepted_discovery_reply':discovery,
                'accepted_shortlist_reply':shortlist}}
        failure=ResearchExecutionFailure(report,{'processing_stage':'ai_structural_interpretation',
            'exception_type':'KeyError','location':'researcher/discovery.py:1'})
        state={'job_id':job,'state':'STARTING','review_transport':runner.FILE_TRANSPORT,
            'commit':'a'*40,'authorization':'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED',
            'provider_model':{'provider':None,'model':None},'created_at_utc':'2026-12-01T00:00:00Z',
            'trade_authorization':False}
        with patch.object(runner,'BASE',self.root):
            folder=runner._job(job);runner._write(folder/'state.json',state)
            with patch('researcher.discovery.scan_market_research',side_effect=failure),                  patch('researcher.diagnostic_export.export_job',return_value={'verification':'FIXTURE_ONLY'}):
                result=runner.run_file_job(job)
        preserved=json.loads((folder/'report.json').read_text(encoding='utf-8'))
        self.assertEqual(result['state'],'FAILED')
        self.assertEqual(preserved['state'],'FAILED')
        self.assertEqual(preserved['partial_research_preserved']['accepted_discovery_reply'],discovery)
        self.assertEqual(preserved['partial_research_preserved']['accepted_shortlist_reply'],shortlist)
        self.assertEqual(preserved['pre_failure_admission']['shortlist'],[{'card_id':'C01'}])
        self.assertEqual(preserved['shortlist'],[])
        self.assertEqual(preserved['conditional_research_candidates'],[])
        self.assertEqual(preserved['failure_diagnostic']['exception_type'],'KeyError')
        self.assertFalse(preserved['trade_authorization'])

    def test_file_worker_records_the_last_accepted_stage_checkpoint(self):
        from contextlib import nullcontext
        from researcher import openbot_runner as runner
        job='20261201T000000Z-'+'9'*32
        with patch.object(runner,'BASE',self.root), patch.object(runner,'_file_guard',
                side_effect=lambda *_args,**_kwargs:nullcontext()):
            folder=runner._job(job)
            state={'job_id':job,'state':'STARTING','review_transport':runner.FILE_TRANSPORT,
                'commit':'a'*40,'authorization':'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED',
                'provider_model':{'provider':None,'model':None},'created_at_utc':'2026-12-01T00:00:00Z',
                'trade_authorization':False}
            runner._write(folder/'state.json',state)
            accepted=folder/'review'/'discovery'/'accepted.json'
            accepted.parent.mkdir(parents=True,exist_ok=True)
            accepted.write_text('{"fixture":"validated"}',encoding='utf-8')
            class Research:
                status={'state':'AI_RESEARCH_COMPLETE'}
            def fake_research(directory,**kwargs):
                kwargs['progress']('FILE_REVIEW_ACCEPTED',ai_stage='DISCOVERY')
                return Research()
            report={'job_id':job,'ai_research':{'state':'AI_RESEARCH_COMPLETE'},
                'trade_authorization':False,'shortlist':[]}
            with patch('researcher.ai_core.research_with_files',side_effect=fake_research), \
                    patch('researcher.discovery.scan_market_research',return_value=report):
                result=runner.run_file_job(job)
            checkpoint=result['last_successful_checkpoint']
            self.assertEqual(checkpoint['stage'],'DISCOVERY')
            self.assertEqual(checkpoint['accepted_file_sha256'],runner.digest(accepted.read_bytes()))

    def test_file_reconciliation_admits_only_current_qualified_card(self):
        from researcher import ai_view
        from researcher.ai_core import AIResearch, FILE_TRANSPORT, FINAL, reconcile
        research = AIResearch(model_view=ai_view.VIEW, transport=FILE_TRANSPORT)
        research.status['stages'][FINAL] = {'primary_families':{'A':'F4'},
            'qualified_alternatives':{}, 'supplied_ids':['A']}
        decision = {'id':'A', 'interpretation':'F4', 'decision':'HANDOFF',
            'stage':'READY_FOR_DEEP', 'next_question':'FIRST_OBSTACLE'}
        qualified = {'card_id':'A','instrument':'TESTUSDT','stage':'READY_FOR_DEEP'}
        report = {'mode':'SYNTHETIC','operation_status':'PARTIAL'}
        reconcile(report, research, [decision], [qualified], [], as_of='2026-01-20T12:00:00Z')
        self.assertEqual(report['shortlist'][0]['reasoning_status'], 'FILE_VALIDATED_SHORTLIST')
        research = AIResearch(model_view=ai_view.VIEW, transport=FILE_TRANSPORT)
        research.status['stages'][FINAL] = {'primary_families':{'A':'F4'},
            'qualified_alternatives':{}, 'supplied_ids':['A']}
        report = {'mode':'SYNTHETIC','operation_status':'PARTIAL'}
        reconcile(report, research, [decision], [{**qualified,'stage':'LATE'}], [], as_of='2026-01-20T12:00:00Z')
        self.assertEqual(report['shortlist'], [])

        research = AIResearch(model_view=ai_view.VIEW, transport=FILE_TRANSPORT)
        research.status['stages'][FINAL] = {'primary_families':{'A':'F4'},
            'qualified_alternatives':{},'supplied_ids':['A','B'],'pending_ids':['B']}
        report = {'mode':'SYNTHETIC','operation_status':'PARTIAL'}
        reconcile(report,research,[decision],[qualified],[],as_of='2026-01-20T12:00:00Z')
        self.assertEqual(research.status['state'],'AI_RESEARCH_PARTIAL')
        self.assertEqual(report['shortlist'],[])
        self.assertEqual(len(report['partial_shortlist_review']['provisional_handoffs']),1)
        self.assertEqual(report['partial_shortlist_review']['pending_card_ids'],['B'])
        self.assertEqual(research.status['reconciliation'][0]['disposition'],
            'PROVISIONAL_PARTIAL_REVIEW')
        self.assertFalse(research.status['current_market_interpretation'])

    def test_missing_file_reply_cannot_complete_research(self):
        from researcher.ai_core import research_with_files
        from researcher.discovery import scan_market_research
        from researcher.replay import synthetic_6b
        api, client, sources, at, _ = synthetic_6b()
        with patch('researcher.file_transport.wait', side_effect=ContractError('FILE_STAGE_TIMEOUT')):
            research = research_with_files(self.root, clock=lambda:at)
            report = scan_market_research(api=api, client=client, sources=sources, clock=lambda:at,
                mode=sources.mode, ledger_path=':memory:', route_ablation=('B',), ai_research=research)
        self.assertEqual(report['ai_research']['state'], 'AI_FILE_EXCHANGE_INCOMPLETE')
        self.assertEqual(report['shortlist'], [])
        self.assertEqual(report['operation_status'], 'AI_REQUIRED_INCOMPLETE')

    def test_scanner_investigates_file_selected_rivals_and_reports_zero_handoffs(self):
        from researcher.replay import synthetic_6b
        report = self.run_file_scan(synthetic_6b, 'CONTROLUSDT')
        stage = report['ai_research']['stages']['SHORTLIST']
        self.assertGreater(stage['dossier_count'], 0)
        self.assertEqual(set(stage['supplied_ids']), set(stage['primary_families']))
        investigations = report['ai_research']['investigations']
        self.assertTrue({('BULLISH','F3'), ('BEARISH','F3')} <= {
            (row['hypothesis']['direction'], row['hypothesis']['family']) for row in investigations})
        self.assertTrue(any(row['hypothesis']['method'] == 'M22' and row['status'] == 'UNKNOWN'
                            for row in investigations))

    def test_retained_source_scanner_runs_both_file_stages(self):
        from researcher.replay import retained_session5
        report = self.run_file_scan(retained_session5, None, allow_partial=True)
        self.assertEqual(report['mode'], 'AUTHENTIC_REPLAY')
        self.assertEqual(report['ai_research']['state'],'AI_RESEARCH_PARTIAL')
        self.assertEqual(report['operation_status'],'PARTIAL')
        self.assertGreater(len(report['native_review_coverage']['pending_card_ids']),0)
        self.assertEqual(report['shortlist'],[])

    def test_retained_source_worker_writes_partial_zero_handoff_report(self):
        from researcher.replay import retained_session5
        report = self.run_file_scan(retained_session5, None, worker=True, allow_partial=True)
        self.assertEqual(report['mode'], 'AUTHENTIC_REPLAY')
        self.assertEqual(report['ai_research']['state'],'AI_RESEARCH_PARTIAL')
        self.assertGreater(len(report['native_review_coverage']['pending_card_ids']),0)
        self.assertEqual(report['shortlist'],[])
        self.assertEqual(report['file_orchestration']['provenance'],
                         'FILE_SUBMISSION; MODEL_AUTHORSHIP_NOT_INDEPENDENTLY_VERIFIED')
        self.assertEqual(report['file_orchestration']['owner_authorization_status'],
                         'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED')

    def run_file_scan(self, factory, symbol, worker=False, allow_partial=False):
        from researcher import ai_view
        from researcher.ai_core import research_with_files
        from researcher.discovery import scan_market_research
        api, client, sources, at, _ = factory()
        directory = self.root
        if worker:
            from researcher import openbot_runner as runner
            job = '20261201T000000Z-'+'c'*32
            base_patch = patch.object(runner, 'BASE', self.root)
            base_patch.start(); self.addCleanup(base_patch.stop)
            clock_patch = patch.object(runner, 'now_utc', return_value=at)
            clock_patch.start(); self.addCleanup(clock_patch.stop)
            folder = runner._job(job)
            runner._write(folder/'state.json', {'job_id':job, 'state':'STARTING',
                'review_transport':runner.FILE_TRANSPORT, 'commit':'a'*40,
                'authorization':'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED',
                'provider_model':{'provider':None,'model':None}, 'created_at_utc':at,
                'trade_authorization':False})
            directory = folder/'review'
        faults = []
        def respond():
            try:
                for stage in ('DISCOVERY','SHORTLIST'):
                    folder = directory/stage.lower()
                    deadline = time.monotonic()+180
                    while not (folder/'ready.json').exists():
                        if time.monotonic() > deadline:
                            raise AssertionError('stage not published')
                        time.sleep(.05)
                    request = json.loads((folder/'request.json').read_text(encoding='utf-8'))
                    labels, citations, assessment, _ = ai_view.alias_map(request)
                    reply = {'schema_version':ai_view.REPLY,'stage':stage,'trade_authorization':False,'rows':[]}
                    if stage == 'DISCOVERY':
                        row = next(r for r in request['evidence'] if
                            (r['native_symbol'] == symbol if symbol else r['native_symbol'] not in {'BTCUSDT','ETHUSDT'}))
                        base = {'row_id':labels[row['id']], 'family':'F3','method':'M08','direction':'BULLISH',
                            'stage':'EARLY','support':[citations[next(iter(row['citations']))]],'contradiction':[],
                            'rival':'F4','rival_direction':'BEARISH','objective':'DISTINGUISH_RIVAL',
                            'expiry':'NEXT_CLOSED_RESPONSE','rationale':'Compare the gap with its rival',
                            'falsifier':'A later accepted opposing response'}
                        reply['rows'] = [base, {**base,'direction':'BEARISH','rival_direction':'BULLISH'},
                            {**base,'method':'M22','family':'F4','rival':'F2','objective':'CHECK_SOURCE_SCOPE'}]
                        market_citation = citations[next(iter(row['citations']))]
                        reply['market_view'] = {
                            'reading': f'The cited evidence {market_citation} shows mixed conditions; keep the competing structures under review.',
                            'citations': [market_citation]}
                    else:
                        self.assertTrue(request['investigations'])
                        for card in request['evidence']:
                            primary=card.get('primary_family')
                            supplied=card.get('rivals',[])
                            material=[h for h in supplied if isinstance(h,dict)
                                and h.get('family') not in {primary,'NULL'}
                                and bool((set(h.get('supporting_ids',()))|set(h.get('contradicting_ids',())))
                                    & set(card['citations']))]
                            known=[h for h in supplied if isinstance(h,dict)
                                and h.get('family') not in {primary,'NULL'}]
                            rival=(material or known)[0]['family'] if material or known else 'NULL'
                            card_stage=card.get('stage','UNKNOWN')
                            if card_stage not in {'EARLY','DEVELOPING','APPROACHING_DECISION',
                                'READY_FOR_DEEP','FAST_WITH_ROOM','LATE','INVALIDATED','UNKNOWN'}:
                                card_stage='UNKNOWN'
                            reply['rows'].append({'id':labels[card['id']],
                                'interpretation':primary if primary in card['families'] else 'UNKNOWN',
                                'rival':rival,'stage':card_stage,'decision':'WATCH',
                                'support':[citations[next(iter(card['citations']))]], 'contradiction':[],
                                'next_question':'SAME_REFERENCE_RIVAL' if rival!='NULL' else 'SOURCE_GAP',
                                'deciding_factor':'SOURCE_GAP',
                                'summary': f"The cited evidence {citations[next(iter(card['citations']))]} supports continued review while the strongest supplied rival remains unresolved.",
                                'rival_verdict':'UNRESOLVED'})
                        refs = list(assessment.values()) or list(citations.values())
                        reply['assessment'] = {'finding':'WATCH_ONLY','citations':[refs[0]]}
                    (folder/'draft.json').write_text(encode(reply),encoding='utf-8')
                    transport.submit(directory,stage)
            except BaseException as error:
                faults.append(error)
        thread = threading.Thread(target=respond, daemon=True)
        thread.start()
        if worker:
            def scan(**kwargs):
                kwargs.update(api=api, client=client, sources=sources, clock=lambda:at,
                              mode=sources.mode, ledger_path=':memory:')
                # A retained replay never carries the ordinary LIVE activation
                # scope; the runner only issues it for its own LIVE scan.
                if sources.mode != 'LIVE':
                    kwargs.pop('live_specialists', None)
                return scan_market_research(**kwargs)
            with patch('researcher.discovery.scan_market_research', side_effect=scan):
                result = runner.run_file_job(job)
            expected_state='PARTIAL' if allow_partial else 'COMPLETED'
            self.assertEqual(result['state'], expected_state, result)
            report = json.loads((folder/'report.json').read_text(encoding='utf-8'))
        else:
            research = research_with_files(directory, clock=lambda:at)
            report = scan_market_research(api=api, client=client, sources=sources, clock=lambda:at,
                mode=sources.mode, ledger_path=':memory:',
                route_ablation=('B',) if sources.mode == 'SYNTHETIC' else None, ai_research=research)
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(faults, [])
        if allow_partial:
            self.assertEqual(report['ai_research']['state'],'AI_RESEARCH_PARTIAL',
                report['ai_research'].get('stages'))
        else:
            self.assertEqual(report['ai_research']['state'], 'AI_RESEARCH_COMPLETE', report['ai_research'].get('stages'))
        shortlist_request = json.loads((directory/'shortlist'/'request.json').read_text(encoding='utf-8'))
        self.assertEqual(shortlist_request['max_input_bytes'], 180000)
        self.assertEqual(shortlist_request['input_budget_policy'], 'FILE_ANALYTICAL_INPUT_V2')
        self.assertGreaterEqual(len(report['ai_research']['investigations']), 2)
        self.assertTrue(any(item['status'] == 'UNKNOWN' for item in report['ai_research']['investigations']))
        self.assertEqual(report['shortlist'], [])
        self.assertIsNone(report['llm_calls'])
        self.assertFalse(report['trade_authorization'])
        return report


if __name__ == '__main__':
    unittest.main()
