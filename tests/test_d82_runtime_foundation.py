"""Offline checks of the incremental ordinary-runner runtime protections."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from researcher import openbot_runner as runner
from researcher.settings import ROOT
from researcher.contracts import ContractError
from researcher.persistence import RunLedger


class RuntimeFoundation(unittest.TestCase):
    def test_blocked_worker_is_killed_at_original_deadline(self):
        child = subprocess.Popen([sys.executable, '-c',
            'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'],
            start_new_session=True)
        try:
            started = time.monotonic()
            self.assertFalse(runner._wait_for_worker(child, started + 0.25))
            self.assertIsNotNone(child.poll())
            self.assertLess(time.monotonic() - started, 3)
        finally:
            if child.poll() is None:
                runner._stop_process_group(child)

    def test_unconfirmed_kill_has_bounded_reap_and_does_not_report_interrupted(self):
        class Stuck:
            pid=123
            def poll(self):return None
            def wait(self,timeout):
                self.timeout=timeout
                raise subprocess.TimeoutExpired('fixture',timeout)
        child=Stuck()
        with patch.object(runner.os,'getpgid',return_value=123), \
                patch.object(runner.os,'killpg') as kill, \
                patch.object(runner.time,'monotonic',return_value=100):
            with self.assertRaisesRegex(ContractError,'RUNNER_TERMINATION_UNCONFIRMED'):
                runner._wait_for_worker(child,99)
        self.assertEqual(child.timeout,0.25)
        kill.assert_called_once_with(123,runner.signal.SIGKILL)

    def test_exited_or_wrong_group_process_is_never_signalled(self):
        class Exited:
            pid=123
            def poll(self):return 0
        class WrongGroup:
            pid=456
            def poll(self):return None
        with patch.object(runner.os,'killpg') as kill, patch.object(runner.os,'getpgid',return_value=999):
            self.assertTrue(runner._stop_process_group(Exited()))
            self.assertFalse(runner._stop_process_group(WrongGroup()))
        kill.assert_not_called()

    def test_launcher_preflight_is_killed_at_original_deadline(self):
        popen=subprocess.Popen
        def blocked(_command,**kwargs):
            return popen([sys.executable,'-c','import time; time.sleep(30)'],**kwargs)
        started=time.monotonic()-3599.75
        with patch.object(runner.subprocess,'Popen',side_effect=blocked):
            with self.assertRaisesRegex(ContractError,'RUN_ABSOLUTE_RUNTIME_LIMIT'):
                runner.bounded_file_start(None,None,'a'*32,started=started)
        self.assertLess(time.monotonic()-(started+3599.75),3)

    def test_git_preflight_uses_deadline_and_bounded_cleanup(self):
        popen=subprocess.Popen
        def blocked(_command,**kwargs):
            return popen([sys.executable,'-c','import time; time.sleep(30)'],**kwargs)
        started=time.monotonic()
        with patch.object(runner.subprocess,'Popen',side_effect=blocked):
            with self.assertRaisesRegex(ContractError,'RUN_ABSOLUTE_RUNTIME_LIMIT'):
                runner._bounded_git_output(('status','--porcelain'),deadline=started+0.25)
        self.assertLess(time.monotonic()-started,3)

    def test_launcher_passes_its_original_monotonic_origin_to_child(self):
        class Child:
            returncode=0
            def communicate(self,*,timeout):
                self.timeout=timeout
                return ('{"job_id":"fixture","state":"STARTING"}','')
        child=Child()
        with patch.object(runner.time,'monotonic',return_value=125), \
                patch.object(runner.subprocess,'Popen',return_value=child) as spawn:
            result=runner.bounded_file_start('provider','model','a'*32,started=100.0)
        self.assertEqual(child.timeout,3575)
        self.assertEqual(result['job_id'],'fixture')
        args=spawn.call_args.args[0]
        self.assertEqual(args[args.index('--started-monotonic')+1],'100.0')

    def test_direct_cli_excludes_file_runner_and_kills_blocked_worker(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            popen=subprocess.Popen
            def blocked(_command,**kwargs):
                with self.assertRaisesRegex(ContractError,'RUNNER_ALREADY_ACTIVE'):
                    runner._reject_direct_live()
                return popen([sys.executable,'-c','import time; time.sleep(30)'],**kwargs)
            with patch.object(runner,'_direct_configured_limit',return_value=3600), \
                    patch.object(runner.subprocess,'Popen',side_effect=blocked):
                with self.assertRaisesRegex(ContractError,'RUN_ABSOLUTE_RUNTIME_LIMIT'):
                    runner.bounded_direct_cli(['scan','now'],started=time.monotonic()-3599.7)
            runner._reject_direct_live()

    def test_direct_cli_does_not_overlap_reserved_file_job(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'6'*32
            runner._write(Path(tmp)/'file-active.json',{'job_id':job})
            runner._write(runner._job(job)/'state.json',{'job_id':job,'state':'SCANNING'})
            with patch.object(runner.subprocess,'Popen') as spawn:
                with self.assertRaisesRegex(ContractError,'RUNNER_ALREADY_ACTIVE'):
                    runner.bounded_direct_cli(['scan','now'],started=time.monotonic())
                spawn.assert_not_called()

    def test_unconfirmed_direct_worker_keeps_exclusion_after_parent_returns(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            popen=subprocess.Popen;children=[]
            def blocked(_command,**kwargs):
                child=popen([sys.executable,'-c','import time; time.sleep(30)'],**kwargs)
                children.append(child)
                return child
            try:
                with patch.object(runner,'_direct_configured_limit',return_value=3600), \
                        patch.object(runner.subprocess,'Popen',side_effect=blocked), \
                        patch.object(runner,'_wait_for_worker',side_effect=ContractError('RUNNER_TERMINATION_UNCONFIRMED')):
                    with self.assertRaisesRegex(ContractError,'RUNNER_TERMINATION_UNCONFIRMED'):
                        runner.bounded_direct_cli(['scan','now'],started=time.monotonic())
                with self.assertRaisesRegex(ContractError,'RUNNER_ALREADY_ACTIVE'):
                    runner._reject_direct_live()
            finally:
                for child in children:runner._stop_process_group(child)
            runner._reject_direct_live()

    def test_direct_cli_supervisor_uses_the_reserved_configured_limit(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        class Child:
            returncode=0
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)), \
                patch.object(runner.time,'monotonic',return_value=150), \
                patch.object(runner,'_direct_configured_limit',return_value=120), \
                patch.object(runner.subprocess,'Popen',return_value=Child()) as spawn, \
                patch.object(runner,'_wait_for_worker',return_value=True) as wait:
            self.assertEqual(runner.bounded_direct_cli(['scan','now'],started=100),0)
        self.assertEqual(wait.call_args.args[1],220)
        self.assertEqual(spawn.call_args.kwargs['env']['OPENBOT_DIRECT_LIMIT'],'120')

    def test_direct_worker_requires_its_parent_and_inherited_lock(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            with runner._file_guard(Path(tmp)/'direct-live.lock',nonblocking=True) as lock:
                env={'OPENBOT_DIRECT_PARENT':str(os.getpid()),'OPENBOT_DIRECT_LOCK_FD':str(lock.fileno()),
                     'OPENBOT_DIRECT_STARTED':str(time.monotonic()-1),'OPENBOT_DIRECT_LIMIT':'1200'}
                with patch.dict(os.environ,env), patch.object(runner.os,'getppid',return_value=os.getpid()):
                    self.assertEqual(runner.verify_direct_cli_parent(),(float(env['OPENBOT_DIRECT_STARTED']),1200))
                with patch.dict(os.environ,env), patch.object(runner.os,'getppid',return_value=os.getpid()+1):
                    with self.assertRaisesRegex(ContractError,'RUNNER_DIRECT_OWNERSHIP_INVALID'):
                        runner.verify_direct_cli_parent()

    def test_direct_worker_passes_original_remaining_time_to_scan(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from researcher import __main__ as cli
        started=time.monotonic()-100
        with patch('sys.argv',['researcher','scan','now','--json']), \
                patch.dict(os.environ,{'OPENBOT_DIRECT_PARENT':'fixture'}), \
                patch.object(runner,'verify_direct_cli_parent',return_value=(started,1200)), \
                patch.object(cli,'load_config',return_value={'ai_core':{'absolute_runtime_seconds':3600}}), \
                patch.object(cli,'scan_market_research',return_value={'operation_status':'PARTIAL'}) as scan, \
                redirect_stdout(StringIO()):
            self.assertEqual(cli.main(),0)
        self.assertEqual(scan.call_args.kwargs['ai_research'].absolute_started,started)
        remaining=scan.call_args.kwargs['runtime_remaining']()
        self.assertGreater(remaining,1090)
        self.assertLessEqual(remaining,1100)

    def test_startup_lock_wait_is_bounded_by_run_deadline(self):
        import fcntl
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            path=Path(tmp)/'state.lock'
            with path.open('ab') as held:
                fcntl.flock(held,fcntl.LOCK_EX)
                started=time.monotonic()
                with self.assertRaisesRegex(ContractError,'RUN_ABSOLUTE_RUNTIME_LIMIT'):
                    with runner._file_guard(path,deadline=started+0.2):
                        self.fail('contended lock acquired')
                self.assertLess(time.monotonic()-started,3)

    def test_process_identity_requires_matching_creation_token(self):
        with patch.object(runner, '_process_token', return_value='original'):
            self.assertTrue(runner._verified_process({'pid':123, 'start_token':'original'}))
            for record in ({'pid':123}, {'pid':123,'start_token':'reused'}, {'pid':True,'start_token':'original'}):
                self.assertFalse(runner._verified_process(record))
        with patch.object(runner, '_process_token', return_value=None):
            self.assertFalse(runner._verified_process({'pid':123,'start_token':'original'}))
        with patch.object(runner.os, 'kill'), patch.object(runner, '_proc_identity', return_value=(None,None)):
            self.assertEqual(runner._process_state({'pid':123,'start_token':'original'}), 'UNKNOWN')
        with patch.object(runner.os,'kill'), patch.object(runner,'_proc_identity',return_value=('S','replacement')):
            self.assertEqual(runner._process_state({'pid':123,'start_token':'original'}),'DEAD')
            self.assertEqual(runner._process_state({'pid':123,'start_token':'replacement'}),'ALIVE')
        with patch.object(runner.os,'kill'), patch.object(runner,'_proc_identity',return_value=('Z','original')):
            self.assertEqual(runner._process_state({'pid':123,'start_token':'original'}),'DEAD')

    def test_other_runner_reservation_blocks_until_known_terminal(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'4'*32
            pointer=Path(tmp)/'active.json'
            runner._write(pointer,{'job_id':job})
            with self.assertRaisesRegex(ContractError,'RUNNER_OTHER_OWNERSHIP_UNCERTAIN'):
                runner._reject_other_active(pointer)
            runner._write(runner._job(job)/'state.json',{'job_id':job,'state':'STARTING'})
            with self.assertRaisesRegex(ContractError,'RUNNER_ALREADY_ACTIVE'):
                runner._reject_other_active(pointer)
            runner._write(runner._job(job)/'state.json',{'job_id':job,'state':'FAILED'})
            runner._reject_other_active(pointer)

    def test_interrupted_reservation_without_process_does_not_spawn_a_worker(self):
        work=ROOT/'work'
        work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'a'*32
            folder=runner._job(job)
            runner._write(folder/'state.json', {'job_id':job,'state':'STARTING',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True,
                'trade_authorization':False})
            state=runner.file_status(job)
            self.assertEqual(state['state'],'INTERRUPTED')
            self.assertIn('NO_AUTOMATIC_REPLAY',state['reason'])
            self.assertFalse((folder/'worker-process.json').exists())

    def test_missing_supervisor_record_interrupts_only_a_known_dead_worker(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'7'*32;folder=runner._job(job)
            runner._write(folder/'state.json',{'job_id':job,'state':'SCANNING',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True})
            runner._write(folder/'worker-process.json',{'pid':123,'start_token':'original'})
            for state,label in (('UNKNOWN','UNKNOWN'),('ALIVE','VERIFIED_ALIVE')):
                with patch.object(runner,'_process_state',return_value=state):
                    status=runner.file_status(job)
                    self.assertEqual(status['state'],'SCANNING')
                    self.assertEqual(status['ownership'],{'supervisor':'MISSING','worker':label})
            with patch.object(runner,'_process_state',return_value='DEAD'):
                result=runner.file_status(job)
            self.assertEqual(result['state'],'INTERRUPTED')
            self.assertEqual(result['ownership']['worker'],'NOT_ALIVE_AS_RECORDED')
            self.assertIn('NO_AUTOMATIC_REPLAY',result['reason'])

    def test_unreadable_worker_identity_stays_reserved_without_supervisor(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'6'*32;folder=runner._job(job)
            runner._write(folder/'state.json',{'job_id':job,'state':'SCANNING',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True})
            (folder/'worker-process.json').write_text('{',encoding='utf-8')
            result=runner.file_status(job)
            self.assertEqual(result['state'],'SCANNING')
            self.assertEqual(result['ownership'],{'supervisor':'MISSING','worker':'UNKNOWN'})

    def test_missing_worker_record_after_scanning_stays_reserved(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'d'*32;folder=runner._job(job)
            runner._write(folder/'state.json',{'job_id':job,'state':'SCANNING',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True})
            runner._write(folder/'process.json',{'pid':123,'start_token':'supervisor'})
            with patch.object(runner,'_process_state',return_value='DEAD'):
                result=runner.file_status(job)
            self.assertEqual(result['state'],'SCANNING')
            self.assertEqual(result['ownership']['worker'],'MISSING')

    def test_expired_checkpoint_cannot_restore_success(self):
        from researcher.file_transport import BOOT_ID
        job='20261201T000000Z-'+'b'*32
        data={'state':'INTERRUPTED','supervisor_required':True,
              'runtime':{'started_monotonic':100,'absolute_runtime_seconds':60,'monotonic_boot_id':BOOT_ID}}
        with patch.object(runner.time,'monotonic',return_value=160):
            self.assertEqual(runner._recover_completion_checkpoint(Path('.'),job,data),data)

    def test_boot_change_interrupts_existing_run_without_renewal(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)), \
                patch('researcher.file_transport.BOOT_ID','current-boot'):
            job='20261201T000000Z-'+'1'*32;folder=runner._job(job)
            runner._write(folder/'state.json',{'job_id':job,'state':'SCANNING',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True,
                'runtime':{'started_monotonic':100,'absolute_runtime_seconds':60,
                           'monotonic_boot_id':'previous-boot'}})
            result=runner.file_status(job)
            self.assertEqual(result['state'],'INTERRUPTED')
            self.assertIn('MONOTONIC_CLOCK_CHANGED',result['reason'])
            self.assertIsNone(result['runtime']['remaining_seconds'])

    def test_submit_after_overall_deadline_cannot_create_accepted_evidence(self):
        from researcher.file_transport import BOOT_ID
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'2'*32;folder=runner._job(job)
            runner._write(folder/'state.json',{'job_id':job,'state':'FILE_REVIEW_READY','ai_stage':'DISCOVERY',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True,
                'runtime':{'started_monotonic':time.monotonic()-60,'absolute_runtime_seconds':60,
                           'monotonic_boot_id':BOOT_ID}})
            with self.assertRaisesRegex(ContractError,'RUN_ABSOLUTE_RUNTIME_LIMIT'):
                runner.submit_file(job,'DISCOVERY')
            self.assertFalse((folder/'review'/'discovery'/'accepted.json').exists())

    def test_terminal_completion_after_deadline_is_interrupted(self):
        from researcher.file_transport import BOOT_ID
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'3'*32;folder=runner._job(job)
            runner._write(folder/'state.json',{'job_id':job,'state':'SCANNING',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True,
                'runtime':{'started_monotonic':time.monotonic()-60,'absolute_runtime_seconds':60,
                           'monotonic_boot_id':BOOT_ID}})
            result=runner._transition(folder,'COMPLETED',report_path='unverified')
            self.assertEqual(result['state'],'INTERRUPTED')
            self.assertNotIn('report_path',result)

    def test_supervisor_cancels_blocked_worker_and_keeps_existing_evidence(self):
        from researcher.file_transport import BOOT_ID
        work=ROOT/'work'
        work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'c'*32
            folder=runner._job(job)
            runner._write(folder/'state.json', {'job_id':job,'state':'STARTING',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True,
                'runtime':{'started_monotonic':time.monotonic()-0.7,
                    'absolute_runtime_seconds':1,'monotonic_boot_id':BOOT_ID}})
            runner._write(folder/'process.json',runner._process_record(os.getpid()))
            evidence=folder/'accepted.json'
            evidence.write_text('committed evidence',encoding='utf-8')
            popen=subprocess.Popen
            def blocked(_argv, **kwargs):
                return popen([sys.executable,'-c','import time; time.sleep(30)'],**kwargs)
            with patch.object(runner.subprocess,'Popen',side_effect=blocked):
                runner.supervise_file_job(job)
            state=runner._read(folder/'state.json')
            self.assertEqual(state['state'],'INTERRUPTED')
            self.assertIn('RUN_ABSOLUTE_RUNTIME_LIMIT',state['reason'])
            self.assertEqual(evidence.read_text(encoding='utf-8'),'committed evidence')

    def test_unconfirmed_file_worker_remains_reserved(self):
        from researcher.file_transport import BOOT_ID
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'c'*32;folder=runner._job(job)
            state={'job_id':job,'state':'STARTING','review_transport':runner.FILE_TRANSPORT,
                'supervisor_required':True,'runtime':{'started_monotonic':time.monotonic(),
                    'absolute_runtime_seconds':60,'monotonic_boot_id':BOOT_ID}}
            runner._write(folder/'state.json',state)
            runner._write(folder/'process.json',runner._process_record(os.getpid()))
            popen=subprocess.Popen;children=[]
            def blocked(_argv,**kwargs):
                child=popen([sys.executable,'-c','import time; time.sleep(30)'],**kwargs)
                children.append(child)
                runner._write(folder/'worker-process.json',runner._process_record(child.pid))
                runner._write(folder/'state.json',{**state,'state':'SCANNING'})
                return child
            try:
                with patch.object(runner.subprocess,'Popen',side_effect=blocked), \
                        patch.object(runner,'_wait_for_worker',side_effect=ContractError('RUNNER_TERMINATION_UNCONFIRMED')):
                    with self.assertRaisesRegex(ContractError,'RUNNER_TERMINATION_UNCONFIRMED'):
                        runner.supervise_file_job(job)
                def identities(record):return 'DEAD' if record['pid']==os.getpid() else 'ALIVE'
                with patch.object(runner,'_process_state',side_effect=identities):
                    result=runner.file_status(job)
                self.assertEqual(result['state'],'SCANNING')
                self.assertEqual(result['ownership']['worker'],'VERIFIED_ALIVE')
            finally:
                for child in children:runner._stop_process_group(child)

    def test_worker_dies_when_supervisor_process_dies(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            marker=Path(tmp)/'worker-survived';ready=Path(tmp)/'worker-ready'
            worker=("import pathlib,sys,time; pathlib.Path(sys.argv[2]).write_text('ready'); "
                "time.sleep(1.5); pathlib.Path(sys.argv[1]).write_text('alive')")
            parent=("import os,pathlib,subprocess,sys,time; from researcher.openbot_runner import _parent_death_guard; "
                "pid=os.getpid(); subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]], "
                "preexec_fn=lambda:_parent_death_guard(pid),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                "deadline=time.monotonic()+5; "
                "exec('while not pathlib.Path(sys.argv[3]).exists() and time.monotonic()<deadline:\\n time.sleep(.02)'); "
                "os._exit(0 if pathlib.Path(sys.argv[3]).exists() else 1)")
            supervisor=subprocess.Popen([sys.executable,'-c',parent,worker,str(marker),str(ready)],cwd=ROOT)
            self.assertEqual(supervisor.wait(timeout=8),0)
            self.assertTrue(ready.exists())
            time.sleep(1.8)
            self.assertFalse(marker.exists())

    def test_scan_reserves_writer_without_holding_sqlite_write_transaction(self):
        work=ROOT/'work'
        work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            path=Path(tmp)/'metadata.sqlite'
            first=RunLedger(path)
            second=RunLedger(path)
            try:
                with first.writer('2026-01-01T00:00:00Z',defer_writes=True):
                    with sqlite3.connect(path,timeout=0.1) as probe:
                        probe.execute('BEGIN IMMEDIATE')
                        probe.rollback()
                    with self.assertRaisesRegex(ContractError,'RESEARCH_WRITER_BUSY'):
                        with second.writer('2026-01-01T00:00:00Z',defer_writes=True):
                            self.fail('concurrent writer admitted')
            finally:
                first.close();second.close()

    def test_publication_receipt_is_required_and_never_claims_delivery(self):
        from researcher.file_transport import BOOT_ID
        from researcher.contracts import encode
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'e'*32;folder=runner._job(job);commit='a'*40
            state={'job_id':job,'state':'INTERRUPTED','commit':commit,'supervisor_required':True,
                'review_transport':runner.FILE_TRANSPORT,'trade_authorization':False,
                'runtime':{'started_monotonic':time.monotonic(),
                    'absolute_runtime_seconds':60,'monotonic_boot_id':BOOT_ID}}
            runner._write(folder/'state.json',state)
            report={'job_id':job,'trade_authorization':False,
                'ai_research':{'state':'AI_RESEARCH_COMPLETE'},'point_reconciliation':{'source_faults':[]}}
            (folder/'report.json').write_text(encode(report),encoding='utf-8')
            with patch.object(runner,'_write',side_effect=OSError('disk failure')):
                with self.assertRaises(OSError):
                    runner._write_completion_checkpoint(folder,job,commit,'COMPLETED',publication_receipt=True)
            self.assertFalse((folder/'completion.json').exists())
            self.assertEqual(runner.file_status(job)['delivery_status'],'NOT_VERIFIED')
            runner._write_completion_checkpoint(folder,job,commit,'COMPLETED',publication_receipt=True)
            status=runner.file_status(job)
            self.assertEqual(status['state'],'INTERRUPTED')
            self.assertEqual(status['publication_status'],'LOCALLY_VERIFIED')
            self.assertEqual(status['delivery_status'],'NOT_VERIFIED')
            (folder/'report.json').write_text('{}',encoding='utf-8')
            self.assertEqual(runner.file_status(job)['publication_status'],'NOT_VERIFIED')
            self.assertEqual(runner.file_status(job)['delivery_status'],'NOT_VERIFIED')

    def test_accepted_observation_checkpoint_survives_later_scan_failure(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'f'*32;folder=runner._job(job)
            runner._write(folder/'state.json',{'job_id':job,'state':'STARTING',
                'review_transport':runner.FILE_TRANSPORT,'commit':'a'*40,
                'authorization':'fixture','provider_model':{},'trade_authorization':False})
            def scan(**kwargs):
                kwargs['checkpoint']('basis_broad_and_causal_batches',{'packs':[{'fixture':'observed'}]})
                raise ContractError('TEST_INTERRUPTION')
            with patch('researcher.discovery.scan_market_research',side_effect=scan):
                status=runner.run_file_job(job)
            self.assertEqual(status['state'],'FAILED')
            evidence=folder/'checkpoints'/'basis_broad_and_causal_batches.json'
            self.assertIn('observed',evidence.read_text(encoding='utf-8'))
            self.assertEqual(status['last_durable_evidence_checkpoint']['sha256'],runner.digest(evidence.read_bytes()))

    def test_preflight_consumes_runtime_and_duplicate_active_start_reuses_job(self):
        work = ROOT / 'work'
        work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            base = Path(tmp)
            clock = [100.0]
            calls = []
            class Child:
                pid = 123
            def git(argv, **kwargs):
                calls.append(kwargs['deadline']-clock[0])
                clock[0] += 5
                return 'a' * 40 if 'rev-parse' in argv else ''
            with patch.object(runner, 'BASE', base), patch.object(runner.Path, 'cwd', return_value=ROOT), \
                    patch.object(runner.time, 'monotonic', side_effect=lambda:clock[0]), \
                    patch('researcher.settings.load_config', return_value={'ai_core':{'absolute_runtime_seconds':60}}), \
                    patch.object(runner, '_bounded_git_output', side_effect=git), \
                    patch.object(runner.subprocess, 'Popen', return_value=Child()) as spawn, \
                    patch.object(runner, '_process_record', return_value={'pid':123,'start_token':'token'}), \
                    patch.object(runner, '_process_state', return_value='ALIVE'):
                request_id='d'*32
                native_job='20261201T000000Z-'+'5'*32
                runner._write(base/'active.json',{'job_id':native_job})
                runner._write(runner._job(native_job)/'state.json',{'job_id':native_job,'state':'SCANNING'})
                with self.assertRaisesRegex(ContractError,'RUNNER_ALREADY_ACTIVE'):
                    runner.start_file(request_id=request_id)
                spawn.assert_not_called()
                runner._write(runner._job(native_job)/'state.json',{'job_id':native_job,'state':'FAILED'})
                clock[0]=100.0;calls.clear()
                first=runner.start_file(request_id=request_id)
                state=runner._read(runner._job(first['job_id'])/'state.json')
                self.assertEqual(state['runtime']['started_monotonic'], 100)
                self.assertEqual(first['runtime']['remaining_seconds'], 50)
                self.assertEqual(calls[:2], [60, 55])
                second=runner.start_file(request_id=request_id)
                self.assertEqual(second['job_id'], first['job_id'])
                with self.assertRaisesRegex(ContractError,'RUNNER_ALREADY_ACTIVE'):
                    runner.start_file(request_id='e'*32)
                self.assertFalse((base/'file-requests'/('e'*32+'.json')).exists())
                corrupt=base/'file-requests'/('f'*32+'.json')
                runner._write(corrupt,{'job_id':first['job_id'],'request_id':'0'*32})
                with self.assertRaisesRegex(ContractError,'RUNNER_REQUEST_BINDING_INVALID'):
                    runner.start_file(request_id='f'*32)
                runner._transition(runner._job(first['job_id']),'INTERRUPTED',reason='TEST_INTERRUPTION')
                retry=runner.start_file(request_id=request_id)
                self.assertEqual(retry['job_id'],first['job_id'])
                self.assertEqual(retry['state'],'INTERRUPTED')
                with self.assertRaisesRegex(ContractError,'RUNNER_REQUEST_ID_REQUIRED_FOR_NEW_RUN'):
                    runner.start_file()
                self.assertEqual(spawn.call_count, 1)

    def test_next_start_repairs_interrupted_index_before_replacing_active(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)), \
                patch.object(runner.Path,'cwd',return_value=ROOT), \
                patch('researcher.settings.load_config',return_value={'ai_core':{'absolute_runtime_seconds':60}}), \
                patch.object(runner,'_bounded_git_output',side_effect=lambda args,**kw:'a'*40 if 'rev-parse' in args else ''), \
                patch.object(runner.subprocess,'Popen') as spawn, \
                patch.object(runner,'_process_record',return_value={'pid':123,'start_token':'token'}):
            original=runner._write
            def fail_index(path,value):
                if path.parent.name=='file-requests':raise OSError('injected index failure')
                return original(path,value)
            request='9'*32
            with patch.object(runner,'_write',side_effect=fail_index):
                with self.assertRaises(OSError):runner.start_file(request_id=request)
            old=runner._read(Path(tmp)/'file-active.json')['job_id']
            spawn.assert_not_called()
            successor=runner.start_file(request_id='a'*32)
            self.assertNotEqual(successor['job_id'],old)
            retry=runner.start_file(request_id=request)
            self.assertEqual(retry['job_id'],old)
            self.assertEqual(retry['state'],'INTERRUPTED')
            self.assertEqual(runner._bound_file_request(Path(tmp)/'file-requests'/(request+'.json'),request),retry['job_id'])
            spawn.assert_called_once()

    def test_failed_supervisor_publication_stops_child_before_releasing_worker_gate(self):
        import fcntl
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)), \
                patch.object(runner.Path,'cwd',return_value=ROOT), \
                patch('researcher.settings.load_config',return_value={}), \
                patch.object(runner,'_bounded_git_output',side_effect=lambda args,**kw:'a'*40 if 'rev-parse' in args else ''), \
                patch.object(runner.subprocess,'Popen') as spawn, \
                patch.object(runner,'_process_record',return_value={'pid':123,'start_token':'token'}):
            original=runner._write
            def fail_after_publish(path,value):
                original(path,value)
                if path.name=='process.json':raise OSError('injected directory sync failure')
            def stop(child):
                self.assertIs(child,spawn.return_value)
                key=runner._read(Path(tmp)/'file-active.json')['job_id']
                with (runner._job(key)/'state.lock').open('ab') as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                return True
            with patch.object(runner,'_write',side_effect=fail_after_publish), \
                    patch.object(runner,'_stop_process_group',side_effect=stop) as cleanup:
                with self.assertRaisesRegex(ContractError,'RUNNER_PROCESS_START_FAILED'):
                    runner.start_file(request_id='7'*32)
            cleanup.assert_called_once()
            self.assertEqual(runner.start_file(request_id='7'*32)['state'],'FAILED')
            spawn.assert_called_once()

    def test_failed_reservation_directory_sync_never_spawns(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)), \
                patch.object(runner.Path,'cwd',return_value=ROOT), \
                patch('researcher.settings.load_config',return_value={'ai_core':{'absolute_runtime_seconds':60}}), \
                patch.object(runner,'_bounded_git_output',side_effect=lambda args,**kw:'a'*40 if 'rev-parse' in args else ''), \
                patch.object(runner.subprocess,'Popen') as spawn:
            request='8'*32
            with patch.object(runner,'_sync_reservation_ancestors',side_effect=OSError('injected sync failure')):
                with self.assertRaises(OSError):runner.start_file(request_id=request)
            retry=runner.start_file(request_id=request)
            self.assertEqual(retry['state'],'INTERRUPTED')
            spawn.assert_not_called()

    def test_worker_registration_race_does_not_false_interrupt(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'a'*32;folder=runner._job(job)
            state={'job_id':job,'state':'STARTING','review_transport':runner.FILE_TRANSPORT,'supervisor_required':True}
            runner._write(folder/'state.json',state)
            runner._write(folder/'process.json',{'pid':111,'start_token':'supervisor'})
            observed=[False]
            def process_state(record):
                if record['pid']==111 and not observed[0]:
                    observed[0]=True
                    runner._write(folder/'worker-process.json',{'pid':222,'start_token':'worker'})
                    runner._write(folder/'state.json',{**state,'state':'SCANNING'})
                return 'DEAD' if record['pid']==111 else 'ALIVE'
            with patch.object(runner,'_process_state',side_effect=process_state):
                self.assertEqual(runner.file_status(job)['state'],'SCANNING')

    def test_recovery_does_not_block_on_held_state_lock(self):
        import fcntl
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            job='20261201T000000Z-'+'b'*32;folder=runner._job(job)
            runner._write(folder/'state.json',{'job_id':job,'state':'SCANNING',
                'review_transport':runner.FILE_TRANSPORT,'supervisor_required':True})
            runner._write(folder/'worker-process.json',{'pid':222,'start_token':'worker'})
            with (folder/'state.lock').open('ab') as held:
                fcntl.flock(held,fcntl.LOCK_EX)
                started=time.monotonic()
                with patch.object(runner,'_process_state',return_value='DEAD'):
                    self.assertEqual(runner.file_status(job)['state'],'SCANNING')
                self.assertLess(time.monotonic()-started,2)

    def test_request_index_and_run_must_bind_the_same_key_and_job(self):
        work=ROOT/'work';work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work) as tmp, patch.object(runner,'BASE',Path(tmp)):
            key='c'*32;job='20261201T000000Z-'+'8'*32
            path=Path(tmp)/'file-requests'/(key+'.json')
            runner._write(path,{'job_id':job,'request_id':key})
            runner._write(runner._job(job)/'state.json',{'job_id':job,'request_id':key,
                'state':'INTERRUPTED','review_transport':runner.FILE_TRANSPORT})
            self.assertEqual(runner._bound_file_request(path,key),job)
            runner._write(path,{'job_id':job,'request_id':'d'*32})
            with self.assertRaisesRegex(ContractError,'RUNNER_REQUEST_BINDING_INVALID'):
                runner._bound_file_request(path,key)
            runner._write(path,{'job_id':job,'request_id':key})
            runner._write(runner._job(job)/'state.json',{'job_id':job,'request_id':'d'*32,
                'state':'INTERRUPTED','review_transport':runner.FILE_TRANSPORT})
            with self.assertRaisesRegex(ContractError,'RUNNER_REQUEST_BINDING_INVALID'):
                runner._bound_file_request(path,key)


if __name__ == '__main__':
    unittest.main()
