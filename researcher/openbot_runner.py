"""Fixed-purpose asynchronous runner for the existing OpenBot Researcher.

Start is gated by a real current owner delivery AND a provider-recorded command
in that agent's current main turn. This module never submits a model request.
No MCP server, Local Scripts, scheduler, arbitrary shell endpoint or API key.
"""
import time
_MODULE_STARTED_MONOTONIC=time.monotonic()
import argparse
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sqlite3
import sys
import uuid
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from .contracts import ContractError, ResearchExecutionFailure, digest, encode, now_utc, utc
from .settings import ROOT
from .research_loop import interaction_stage
from .research_publication import OUTCOMES as _RESEARCH_OUTCOMES
from .screening import failure_diagnostic
from .file_transport import _file_checksum, overview_paths
from .native_identity import active_identity, assert_current, assert_parent, load_private, read_db, ref, under_work
from .native_handoff import COMPACT_PAGES, COMPACT_SUBMISSION_POLICY, CONFIRMED_PAGES, CONFIRMED_PUBLICATION_SECONDS, CONFIRMED_SUBMISSION_POLICY, FRESH_SECONDS, JOB_ID, SHA256, SUBMISSION_SECONDS

BASE=ROOT/'work/openbot-integration'
PRIVATE=BASE/'native-audit-local.json'
OWNER_COMMAND='run the complete market research now'
SMOKE_PROMPT=ROOT/'docs/implementation/OPENBOT_NATIVE_SMOKE_PROMPT.txt'
AI_SMOKE_PROMPT=ROOT/'docs/implementation/OPENBOT_AI_CORE_SMOKE_PROMPT.txt'
POLL_TEST_PROMPT=ROOT/'docs/implementation/OPENBOT_POLL_TEST_PROMPT.txt'
COMPACT_TEST_PROMPT=ROOT/'docs/implementation/OPENBOT_COMPACT_TEST_PROMPT.txt'
ACCEPTANCE_PROMPT=ROOT/'docs/implementation/OPENBOT_RECOVERY_ACCEPTANCE_PROMPT.txt'
OPENCODE_COMPACT_ACCEPTANCE_PROMPT=ROOT/'docs/implementation/OPENCODE_TEST1_COMPACT_PROMPT.txt'
OPENCODE_ARCHIVED_ACCEPTANCE_PROMPT=ROOT/'docs/implementation/OPENCODE_TEST2_ARCHIVED_PROMPT.txt'
OPENCODE_LIVE_ACCEPTANCE_PROMPT=ROOT/'docs/implementation/OPENCODE_TEST3_LIVE_PROMPT.txt'
FINAL={'COMPLETED','PARTIAL','FAILED','INTERRUPTED','FINAL_DELIVERED'}
FILE_TRANSPORT='FILE_EXCHANGE_V1'


def _job(key):
    if not isinstance(key,str) or not re.fullmatch(JOB_ID,key):
        raise ContractError('RUNNER_JOB_INVALID')
    return under_work(BASE/'jobs'/key)


def _read(path):
    path=under_work(path)
    limit=2*1024*1024
    with path.open('rb') as stream:
        content=stream.read(limit+1)
    if len(content)>limit:raise ContractError('RUNNER_STATE_INVALID')
    value=json.loads(content.decode('utf-8'))
    if not isinstance(value,dict):raise ContractError('RUNNER_STATE_INVALID')
    return value


def _sync_directory(path):
    if os.name=='nt':return  # The supervised runner requires POSIX locks.
    fd=os.open(path,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
    try:os.fsync(fd)
    finally:os.close(fd)


def _sync_reservation_ancestors(path):
    """Persist newly created reservation directories before spawning."""
    work=(ROOT/'work').resolve()
    current=under_work(path).resolve()
    while current!=work:
        _sync_directory(current)
        current=current.parent
    _sync_directory(work)
    _sync_directory(work.parent)


def _write(path,value,*,compact=False):
    path=under_work(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name('.'+path.name+'-'+uuid.uuid4().hex)
    try:
        with temp.open('x',encoding='utf-8') as f:
            f.write(encode(value,compact=compact)+'\n');f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
        _sync_directory(path.parent)
    finally:temp.unlink(missing_ok=True)


def _write_completion_checkpoint(folder,job_id,commit,state,*,publication_receipt=False):
    if state not in {'COMPLETED','PARTIAL','FAILED'}:
        raise ContractError('RUNNER_COMPLETION_CHECKPOINT_INVALID')
    target=under_work(folder/'report.json')
    if not target.is_file():raise ContractError('RUNNER_COMPLETION_CHECKPOINT_INVALID')
    report_hash=_file_checksum(target)
    if publication_receipt:
        # This confirms local publication only; owner delivery requires its own proof.
        report=json.loads(target.read_text(encoding='utf-8'))
        if (not isinstance(report,dict) or report.get('job_id')!=job_id
                or report.get('trade_authorization') is not False):
            raise ContractError('RUNNER_COMPLETION_CHECKPOINT_INVALID')
        publication = {'schema_version':'openbot.file-publication.v1',
            'job_id':job_id,'commit':commit,'report_sha256':report_hash,
            'publication_status':'LOCALLY_VERIFIED','delivery_status':'NOT_VERIFIED',
            'published_at_utc':now_utc()}
        if 'delivery_artifact' in report:
            from .file_transport import BOOT_ID
            artifact = under_work(folder/'report.md')
            markdown_hash = _file_checksum(artifact)
            research_state = report.get('state')
            if (markdown_hash != report['delivery_artifact']['sha256']
                    or report.get('commit', commit)!=commit
                    or report['delivery_artifact']['revision']!=report.get('revision')
                    or not re.fullmatch(SHA256, report.get('revision',''))
                    or research_state not in _RESEARCH_OUTCOMES
                    or _RESEARCH_OUTCOMES[research_state][0]!=state):
                raise ContractError('RUNNER_ARTIFACT_INTEGRITY')
            publication.update(schema_version='openbot.file-publication.v3',
                revision=report['revision'], artifact_sha256=markdown_hash,
                research_state=research_state, terminal_state=state,
                published_monotonic=time.monotonic(), monotonic_boot_id=BOOT_ID)
        _write(folder/'publication.json', publication)
    _write(folder/'completion.json',{'schema_version':'openbot.file-completion.v1',
        'job_id':job_id,'commit':commit,'state':state,'report_sha256':report_hash,
        'trade_authorization':False,'written_at_utc':now_utc()})


def _valid_publication_receipt(folder,job_id,commit,expected_hash):
    receipt=_read(folder/'publication.json')
    fields = {'schema_version','job_id','commit','report_sha256','publication_status',
              'delivery_status','published_at_utc'}
    version = receipt.get('schema_version')
    if version in {'openbot.file-publication.v2','openbot.file-publication.v3'}:
        fields.update(('revision','artifact_sha256','published_monotonic','monotonic_boot_id'))
    if version=='openbot.file-publication.v3':
        fields.update(('research_state','terminal_state'))
    if (version not in {'openbot.file-publication.v1','openbot.file-publication.v2',
                        'openbot.file-publication.v3'}
            or set(receipt)!=fields or receipt.get('job_id')!=job_id or receipt.get('commit')!=commit
            or receipt.get('report_sha256')!=expected_hash
            or receipt.get('publication_status')!='LOCALLY_VERIFIED'
            or receipt.get('delivery_status')!='NOT_VERIFIED'):
        raise ContractError('RUNNER_PUBLICATION_RECEIPT')
    return receipt


def _verified_publication(folder,job_id,commit,terminal_state=None, *, require_receipt=True):
    """Verify the two fixed local files against the worker’s sealed publication."""
    marker = _read(folder/'completion.json')
    expected = marker.get('state')
    expected_hash = marker.get('report_sha256')
    if (set(marker)!={'schema_version','job_id','commit','state','report_sha256',
                      'trade_authorization','written_at_utc'}
            or marker.get('schema_version')!='openbot.file-completion.v1'
            or marker.get('job_id')!=job_id or marker.get('commit')!=commit
            or marker.get('trade_authorization') is not False
            or expected not in {'COMPLETED','PARTIAL','FAILED'}
            or terminal_state is not None and expected!=terminal_state
            or not isinstance(expected_hash,str) or not re.fullmatch(SHA256,expected_hash)):
        raise ContractError('RUNNER_COMPLETION_CHECKPOINT_INVALID')
    if (under_work(folder/'report.json')!=folder/'report.json'
            or _file_checksum(folder/'report.json')!=expected_hash):
        raise ContractError('RUNNER_REPORT_INTEGRITY')
    receipt = _valid_publication_receipt(folder,job_id,commit,expected_hash) if require_receipt else {}
    if 'artifact_sha256' in receipt:
        artifact = under_work(folder/'report.md')
        revision = receipt['revision']
        if (artifact!=folder/'report.md' or not re.fullmatch(SHA256,revision) or not re.fullmatch(SHA256,receipt['artifact_sha256'])
                or _file_checksum(artifact)!=receipt['artifact_sha256']):
            raise ContractError('RUNNER_ARTIFACT_INTEGRITY')
        # Older markers have no typed outcome. Read only the renderer’s bounded header.
        with artifact.open('rb') as f:
            lines = f.read(8192).splitlines()
        state = next((state for state, (_, title) in _RESEARCH_OUTCOMES.items()
                      if ('**'+title+'**').encode() in lines),None)
        revision_line = ('Revision '+chr(96)+revision+chr(96)+'.').encode()
        if (state is None or _RESEARCH_OUTCOMES[state][0]!=expected or revision_line not in lines
                or receipt.get('terminal_state',expected)!=expected
                or receipt.get('research_state',state)!=state):
            raise ContractError('RUNNER_ARTIFACT_INTEGRITY')
        receipt = {**receipt,'research_state':state}
    return marker,receipt


def _recover_completion_checkpoint(folder,job_id,data):
    if data.get('state') in {'COMPLETED','PARTIAL','FAILED'}:return data
    if data.get('state') not in {'STARTING','SCANNING','FILE_REVIEW_ACCEPTED','INTERRUPTED'}:return data
    if data.get('supervisor_required') and data.get('state')=='INTERRUPTED':return data
    if data.get('supervisor_required'):
        from .file_transport import BOOT_ID
        runtime=data.get('runtime',{})
        if (not BOOT_ID or runtime.get('monotonic_boot_id')!=BOOT_ID
                or type(runtime.get('started_monotonic')) not in (int,float)
                or type(runtime.get('absolute_runtime_seconds')) is not int
                or time.monotonic() >= runtime['started_monotonic']+runtime['absolute_runtime_seconds']):
            return data
    target=folder/'report.json'
    try:
        marker,publication=_verified_publication(folder,job_id,data.get('commit'),
                                                 require_receipt=bool(data.get('supervisor_required')))
        expected=marker['state']
        if 'research_state' not in publication:
            # Legacy jobs without a sealed research outcome still require semantic readback.
            if target.stat().st_size>128*1024*1024:return data
            report=json.loads(target.read_text(encoding='utf-8'))
            if (not isinstance(report,dict) or report.get('job_id')!=job_id
                    or report.get('trade_authorization') is not False):return data
            if expected=='FAILED':
                if report.get('state')!='FAILED':return data
            else:
                ai=report.get('ai_research',{})
                complete=(isinstance(ai,dict) and ai.get('state')=='AI_RESEARCH_COMPLETE'
                    and not bool(report.get('point_reconciliation',{}).get('source_faults')))
                if expected!=('COMPLETED' if complete else 'PARTIAL'):return data
    except (ContractError,OSError,ValueError,TypeError,KeyError):
        return data
    with _file_guard(folder/'state.lock',nonblocking=True):
        latest=_read(folder/'state.json')
        if latest.get('state') in {'COMPLETED','PARTIAL','FAILED'}:return latest
        if latest.get('supervisor_required') and latest.get('state')=='INTERRUPTED':return latest
        if latest.get('supervisor_required'):
            from .file_transport import BOOT_ID
            latest_runtime=latest.get('runtime',{})
            started=latest_runtime.get('started_monotonic');limit=latest_runtime.get('absolute_runtime_seconds')
            if (not BOOT_ID or latest_runtime.get('monotonic_boot_id')!=BOOT_ID
                    or type(started) not in (int,float) or type(limit) is not int
                    or time.monotonic()>=started+limit):return latest
        return _transition_locked(folder, expected, report_path=str(target),
            report_recovery='VERIFIED_FINAL_REPORT_CHECKPOINT',
            recovered_report_sha256=marker['report_sha256'])


def _transition(folder,state,*,nonblocking=False,**fields):
    with _file_guard(folder/'state.lock',nonblocking=nonblocking):
        return _transition_locked(folder,state,**fields)


def _transition_locked(folder,state,**fields):
    data=_read(folder/'state.json');at=now_utc()
    state=state or data['state']
    if state in {'COMPLETED','PARTIAL'} and data.get('supervisor_required'):
        from .file_transport import BOOT_ID
        runtime=data.get('runtime',{})
        started=runtime.get('started_monotonic');limit=runtime.get('absolute_runtime_seconds')
        if (not BOOT_ID or runtime.get('monotonic_boot_id')!=BOOT_ID
                or type(started) not in (int,float) or type(limit) is not int
                or time.monotonic()>=started+limit):
            state='INTERRUPTED'
            fields={'reason':'RUN_ABSOLUTE_RUNTIME_LIMIT; NO_AUTOMATIC_REPLAY'}
    # A stale status/progress reader cannot overwrite a terminal worker result.
    delivery=(state=='FINAL_DELIVERED' and data['state'] in {'COMPLETED','PARTIAL'})
    delivery_timeout=(state==data['state'] and state in {'COMPLETED','PARTIAL'}
        and fields=={'delivery_observation_status':'FINAL_DELIVERY_NOT_OBSERVED_WITHIN_BOUND'})
    recovered_legacy = (data['state']=='INTERRUPTED' and not data.get('supervisor_required')
        and fields.get('report_recovery')=='VERIFIED_FINAL_REPORT_CHECKPOINT'
        and state in {'COMPLETED','PARTIAL','FAILED'})
    if data['state'] in FINAL and not (delivery or delivery_timeout or recovered_legacy):return data
    if delivery:fields['delivery_observation_status']='FINAL_DELIVERY_VERIFIED'
    if state in FINAL and data['state'] not in FINAL:
        from .file_transport import BOOT_ID
        runtime = data.get('runtime') or {}
        started = runtime.get('started_monotonic')
        if BOOT_ID and runtime.get('monotonic_boot_id') == BOOT_ID and type(started) in (int, float):
            fields['runtime_elapsed_seconds'] = round(max(0, time.monotonic() - started), 3)
        if data.get('active_operation') and 'active_operation' not in fields:
            fields['terminal_operation'] = data['active_operation']
            fields['active_operation'] = None
    if data['state']!=state or 'native_task_state' in fields and fields['native_task_state']!=data.get('native_task_state'):
        data.setdefault('lifecycle',[]).append({'state':state,'at_utc':at,
            **({'recovery':fields['report_recovery']} if 'report_recovery' in fields else {}),
            **{k:fields[k] for k in ('material_sha256','batch_index','batch_count','first_error','native_task_state',
                'submission_attempts','submission_state','submission_observation_status','observed_model_attempts',
                'verified_model_requests','model_execution_observed') if k in fields}})
    data.update(fields,state=state,updated_at_utc=at)
    _write(folder/'state.json',data)
    return data


@contextmanager
def _file_guard(path, *, nonblocking=False, deadline=None, unlock_on_exit=True,
                timeout_error='RUN_ABSOLUTE_RUNTIME_LIMIT'):
    # The approved runner executes in WSL/POSIX. OS ownership releases this
    # guard on a crash; an abandoned exclusive-create file must not block forever.
    try:import fcntl
    except ImportError:raise ContractError('RUNNER_PROCESS_LOCK_UNSUPPORTED') from None
    path=under_work(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('ab') as stream:
        while True:
            try:
                fcntl.flock(stream,fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking or deadline is not None else 0))
                break
            except BlockingIOError:
                if nonblocking:raise ContractError('RUNNER_ALREADY_ACTIVE') from None
                remaining=deadline-time.monotonic()
                if remaining<=0:raise ContractError(timeout_error) from None
                time.sleep(min(0.05,remaining))
        try:yield stream
        finally:
            # A direct worker inherits the same open-file description. If its
            # termination is unconfirmed, closing only our descriptor retains
            # exclusion until that worker actually exits.
            if unlock_on_exit:fcntl.flock(stream,fcntl.LOCK_UN)


def _proc_identity(pid):
    try:
        fields=(Path('/proc')/str(pid)/'stat').read_text().rsplit(') ',1)[1].split()
        return fields[0],fields[19]
    except (OSError,IndexError):
        return None,None


def _process_token(pid):
    return _proc_identity(pid)[1]


def _process_record(pid):
    return {'pid':pid,'start_token':_process_token(pid)}


def _process_alive(record):
    try:os.kill(record['pid'],0)
    except ProcessLookupError:return False
    token=_process_token(record['pid'])
    return not (record.get('start_token') and token and record['start_token']!=token)


def _verified_process(record):
    """Require a creation token; PID existence by itself proves nothing."""
    if not isinstance(record,dict) or type(record.get('pid')) is not int:
        return False
    token=record.get('start_token')
    return isinstance(token,str) and bool(token) and _process_token(record['pid'])==token


def _process_state(record):
    """Distinguish a known-dead process from an uninspectable live PID."""
    if not isinstance(record,dict) or type(record.get('pid')) is not int or record['pid']<=0:
        return 'UNKNOWN'
    try:os.kill(record['pid'],0)
    except ProcessLookupError:return 'DEAD'
    except (OSError,OverflowError):return 'UNKNOWN'
    state,actual=_proc_identity(record['pid'])
    if state in {'Z','X','x'}:return 'DEAD'
    expected=record.get('start_token')
    if not isinstance(expected,str) or not expected or not actual:return 'UNKNOWN'
    return 'ALIVE' if expected==actual else 'DEAD'


def _record_process_state(path):
    try:
        return _process_state(_read(path))
    except FileNotFoundError:
        return 'MISSING'
    except (OSError,ValueError,TypeError,KeyError,ContractError):
        return 'UNKNOWN'


def _record_identity_status(path):
    state=_record_process_state(path)
    return {'ALIVE':'VERIFIED_ALIVE','DEAD':'NOT_ALIVE_AS_RECORDED'}.get(state,state)


def _stop_process_group(child):
    """Kill only our unreaped session leader and bound the cleanup wait."""
    if child.poll() is not None:return True
    try:
        if os.getpgid(child.pid)!=child.pid:return False
        os.killpg(child.pid,signal.SIGKILL)
    except ProcessLookupError:
        pass
    except (PermissionError,OSError):
        return False
    try:
        # Cleanup grace only: it never extends permission to execute research.
        child.wait(timeout=0.25)
        return True
    except subprocess.TimeoutExpired:
        return False


def _wait_for_worker(child, deadline):
    """Enforce the original monotonic deadline even when a worker is blocked."""
    remaining=deadline-time.monotonic()
    if remaining > 0:
        try:
            child.wait(timeout=remaining)
            return True
        except subprocess.TimeoutExpired:
            pass
    if not _stop_process_group(child):
        raise ContractError('RUNNER_TERMINATION_UNCONFIRMED')
    return False


def _parent_death_guard(parent_pid):
    # The ordinary runner is Linux/WSL-only. A worker must die if its detached
    # supervisor disappears, including a supervisor killed before registration.
    import ctypes
    if os.getppid()!=parent_pid or ctypes.CDLL(None, use_errno=True).prctl(1,signal.SIGKILL,0,0,0)!=0:
        os._exit(127)
    if os.getppid()!=parent_pid:
        os._exit(127)


def _bounded_git_output(args,*,deadline):
    """Bound Git and its cleanup without an unbounded post-kill wait."""
    if time.monotonic()>=deadline:raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
    parent=os.getpid()
    child=subprocess.Popen(['git',*args],cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,text=True,start_new_session=True,
        preexec_fn=lambda:_parent_death_guard(parent))
    try:
        stdout,_stderr=child.communicate(timeout=max(0,deadline-time.monotonic()))
    except subprocess.TimeoutExpired:
        stopped=False
        try:stopped=_stop_process_group(child)
        finally:
            if child.stdout is not None:child.stdout.close()
            if child.stderr is not None:child.stderr.close()
        if not stopped:raise ContractError('RUNNER_TERMINATION_UNCONFIRMED') from None
        raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT') from None
    if child.returncode:raise ContractError('RUNNER_GIT_PREFLIGHT_FAILED')
    return stdout


def _reject_other_active(pointer):
    """Called with the shared start lock; uncertain prior ownership fails closed."""
    if not pointer.exists():return
    try:
        reservation=_read(pointer)
        state=_read(_job(reservation['job_id'])/'state.json')
    except (OSError,ValueError,TypeError,KeyError,ContractError):
        raise ContractError('RUNNER_OTHER_OWNERSHIP_UNCERTAIN') from None
    if state.get('job_id')!=reservation.get('job_id') or state.get('state') not in FINAL:
        raise ContractError('RUNNER_ALREADY_ACTIVE')


def _bound_file_request(path,request_id):
    """A durable key is valid only if both its index and run agree."""
    try:
        binding=_read(path)
        if set(binding)!={'job_id','request_id'} or binding.get('request_id')!=request_id:
            raise ValueError()
        key=binding['job_id']
        state=_read(_job(key)/'state.json')
        if (state.get('job_id')!=key or state.get('request_id')!=request_id
                or state.get('review_transport')!=FILE_TRANSPORT):
            raise ValueError()
        return key
    except (OSError,ValueError,TypeError,KeyError,ContractError):
        raise ContractError('RUNNER_REQUEST_BINDING_INVALID') from None


def _reject_direct_live():
    # The direct CLI passes this lock into its worker. It remains held even if
    # the supervisor dies while the worker is still being terminated.
    with _file_guard(BASE/'direct-live.lock',nonblocking=True):
        pass


def _direct_configured_limit(started):
    """Read the direct run's limit under the outer 60-minute boundary."""
    remaining=3600-(time.monotonic()-started)
    if remaining<=0:raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
    code=('from researcher.settings import load_config; from researcher.ai_core import Limits; '
          'print(Limits(**load_config().get("ai_core", {})).absolute_runtime_seconds)')
    child=subprocess.Popen([sys.executable,'-c',code],cwd=ROOT,stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,start_new_session=True)
    try:stdout,_stderr=child.communicate(timeout=remaining)
    except subprocess.TimeoutExpired:
        stopped=False
        try:stopped=_stop_process_group(child)
        finally:
            if child.stdout is not None:child.stdout.close()
            if child.stderr is not None:child.stderr.close()
        if not stopped:raise ContractError('RUNNER_TERMINATION_UNCONFIRMED') from None
        raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT') from None
    try:limit=int(stdout.strip())
    except (ValueError,TypeError):raise ContractError('RUNNER_CONFIGURATION_INVALID') from None
    if child.returncode or not 0<limit<=3600:raise ContractError('RUNNER_CONFIGURATION_INVALID')
    return limit


def bounded_direct_cli(arguments, *, started):
    """Preserve direct CLI output while supervising its live process group."""
    remaining=3600-(time.monotonic()-started)
    if remaining<=0:raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
    with _file_guard(BASE/'direct-live.lock',nonblocking=True,unlock_on_exit=False) as direct_lock:
        with _file_guard(BASE/'start.lock',nonblocking=True):
            _reject_other_active(BASE/'active.json')
            _reject_other_active(BASE/'file-active.json')
        limit=_direct_configured_limit(started)
        deadline=started+limit
        if time.monotonic()>=deadline:raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
        parent=os.getpid()
        env=dict(os.environ)
        env['OPENBOT_DIRECT_PARENT']=str(parent)
        env['OPENBOT_DIRECT_LOCK_FD']=str(direct_lock.fileno())
        env['OPENBOT_DIRECT_STARTED']=repr(started)
        env['OPENBOT_DIRECT_LIMIT']=str(limit)
        child=subprocess.Popen([sys.executable,'-m','researcher',*arguments],
            env=env,pass_fds=(direct_lock.fileno(),),start_new_session=True,
            preexec_fn=lambda:_parent_death_guard(parent))
        if not _wait_for_worker(child,deadline):
            raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
        return child.returncode


def verify_direct_cli_parent():
    """Check the inherited lock and parent before a direct worker can scan."""
    try:
        parent=int(os.environ['OPENBOT_DIRECT_PARENT'])
        fd=int(os.environ['OPENBOT_DIRECT_LOCK_FD'])
        started=float(os.environ['OPENBOT_DIRECT_STARTED'])
        limit=int(os.environ['OPENBOT_DIRECT_LIMIT'])
        supplied=os.fstat(fd);expected=os.stat(BASE/'direct-live.lock')
    except (KeyError,ValueError,OSError):
        raise ContractError('RUNNER_DIRECT_OWNERSHIP_INVALID') from None
    if (parent!=os.getppid() or not 0<=started<=time.monotonic() or not 0<limit<=3600
            or (supplied.st_dev,supplied.st_ino)!=(expected.st_dev,expected.st_ino)):
        raise ContractError('RUNNER_DIRECT_OWNERSHIP_INVALID')
    return started,limit


def _owner_proof(identity,config,*,expected_commit=None):
    from .native_host import delegated,call
    if delegated(config):return call(config,'owner_proof',{'identity':identity,'expected_commit':expected_commit})
    with read_db(config['openbot_db']) as db:
        rows=db.execute('''SELECT d.turn_id,m.text,m.sender_kind FROM projection_deliveries d
          JOIN projection_mailbox_messages m ON m.message_id=d.message_id
          WHERE d.recipient_agent_id=? AND m.sender_kind='user' ''',(identity['agent_id'],)).fetchall()
    def mode(text):
        if not isinstance(text,str):return None
        if text.strip().casefold().rstrip('.!')==OWNER_COMMAND:return 'ORDINARY_RESEARCH'
        if (isinstance(expected_commit,str) and re.fullmatch('[0-9a-f]{40}',expected_commit) and
                text.strip()==SMOKE_PROMPT.read_text(encoding='utf-8').replace('@@APPROVED_COMMIT@@',expected_commit).strip()):
            return 'NATIVE_SMOKE'
        if (isinstance(expected_commit,str) and re.fullmatch('[0-9a-f]{40}',expected_commit) and
                text.strip()==AI_SMOKE_PROMPT.read_text(encoding='utf-8').replace('@@APPROVED_COMMIT@@',expected_commit).strip()):
            return 'AI_CORE_SMOKE'
        if (isinstance(expected_commit,str) and re.fullmatch('[0-9a-f]{40}',expected_commit) and
                text.strip()==POLL_TEST_PROMPT.read_text(encoding='utf-8').replace('@@APPROVED_COMMIT@@',expected_commit).strip()):
            return 'POLL_TEST'
        if (isinstance(expected_commit,str) and re.fullmatch('[0-9a-f]{40}',expected_commit) and
                text.strip()==COMPACT_TEST_PROMPT.read_text(encoding='utf-8').replace('@@APPROVED_COMMIT@@',expected_commit).strip()):
            return 'COMPACT_POLL_TEST'
        # Exact versioned owner message, pinned to the checkout being launched.
        # Substrings, negated/quoted instructions and delegated senders fail.
        if (isinstance(expected_commit,str) and re.fullmatch('[0-9a-f]{40}',expected_commit) and
                text.strip()==ACCEPTANCE_PROMPT.read_text(encoding='utf-8').replace('@@APPROVED_COMMIT@@',expected_commit).strip()):
            return 'SETUP_AND_ACCEPTANCE'
        # These three files are the canonical, exact-message owner prompts
        # published for OpenCode. Their modes deliberately reuse the existing
        # synthetic, archived-only and full read-only runner paths.
        if (identity.get('provider')=='opencode' and isinstance(expected_commit,str)
                and re.fullmatch('[0-9a-f]{40}',expected_commit)):
            prompts=(
                (OPENCODE_COMPACT_ACCEPTANCE_PROMPT,'COMPACT_POLL_TEST'),
                (OPENCODE_ARCHIVED_ACCEPTANCE_PROMPT,'AI_CORE_SMOKE'),
                (OPENCODE_LIVE_ACCEPTANCE_PROMPT,'SETUP_AND_ACCEPTANCE'),
            )
            for prompt_path,run_mode in prompts:
                if text.strip()==prompt_path.read_text(encoding='utf-8').replace(
                        '@@APPROVED_COMMIT@@',expected_commit).strip():
                    return run_mode
        return None
    rows=[(*r,mode(r[1])) for r in rows if ref(r[0])==identity['turn_ref']]
    rows=[r for r in rows if r[3] is not None]
    if len(rows)!=1:raise ContractError('RUNNER_OWNER_START_REQUIRED')
    return {'owner_message_sha256':digest(rows[0][1].encode()),'owner_origin':'OPENBOT_CURRENT_USER_DELIVERY',
        'owner_run_mode':rows[0][3]}


def start(request_id):
    started=time.monotonic()
    if not isinstance(request_id,str) or not re.fullmatch('[0-9a-f]{32}',request_id):
        raise ContractError('RUNNER_REQUEST_INVALID')
    if Path.cwd().resolve()!=ROOT:raise ContractError('RUNNER_WRONG_WORKING_DIRECTORY')
    config=load_private(PRIVATE);identity=active_identity(config)
    from .native_identity import compact_adapter_supported
    if not compact_adapter_supported(identity):raise ContractError('RUNNER_AUTONOMOUS_HANDOFF_UNSUPPORTED_FOR_PROVIDER')
    sha=_bounded_git_output(('rev-parse','HEAD'),deadline=started+3600).strip()
    if _bounded_git_output(('status','--porcelain'),deadline=started+3600):
        raise ContractError('RUNNER_DIRTY_CHECKOUT')
    owner=_owner_proof(identity,config,expected_commit=sha)
    BASE.mkdir(parents=True,exist_ok=True);lock=under_work(BASE/'active.json')
    # The owner message/turn is the idempotency key, even if the model invents a
    # new request id on retry. Concurrent or interrupted work never starts twice.
    with _file_guard(BASE/'start.lock',nonblocking=True):
        _reject_direct_live()
        _reject_other_active(BASE/'file-active.json')
        if lock.exists():
            existing=_read(lock)
            if existing.get('turn_ref')==identity['turn_ref']:
                from .native_handoff import wsl_root
                result=status(existing['job_id'],_allow_compact_dispatch=False)
                root=wsl_root().replace("'", "''")
                if 'begin_frame' not in result:
                    result['status_command']=f"wsl.exe --cd '{root}' -- python3 -m researcher.openbot_runner status --job-id {existing['job_id']}"
                return result
            if status(existing['job_id'])['state'] not in FINAL:raise ContractError('RUNNER_ALREADY_ACTIVE')
        key=utc(now_utc()).strftime('%Y%m%dT%H%M%SZ')+'-'+request_id
        initial={'schema_version':'openbot.research-job.v1','job_id':key,
            'state':'STARTING','created_at_utc':now_utc(),'updated_at_utc':now_utc(),
            'commit':sha,'native_identity':identity,'request_id':request_id,**owner,
            'lifecycle':[{'state':'OWNER_AUTHORIZED','at_utc':now_utc()}],
            'trade_authorization':False,'live_acceptance':'PARTIAL; NO_LIVE_RUN_YET'}
        # Atomically publish enough state to recover a crash before state.json.
        folder=_job(key)
        with _file_guard(folder/'state.lock',deadline=started+3600):
            _write(lock,{'job_id':key,'turn_ref':identity['turn_ref'],'initial_state':initial})
            _write(folder/'state.json',initial)
    try:
        with (folder/'worker.log').open('x',encoding='utf-8') as log:
            child=subprocess.Popen([sys.executable,'-m','researcher.openbot_runner','_worker','--job-id',key],
                cwd=ROOT,stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
        with _file_guard(folder/'state.lock',deadline=started+3600):
            _write(folder/'process.json',_process_record(child.pid))
    except OSError:
        _transition(folder,'FAILED',reason='RUNNER_PROCESS_START_FAILED');raise ContractError('RUNNER_PROCESS_START_FAILED') from None
    result=status(key,_allow_compact_dispatch=False)
    from .native_handoff import wsl_root
    root=wsl_root().replace("'", "''")
    result['status_command']=f"wsl.exe --cd '{root}' -- python3 -m researcher.openbot_runner status --job-id {key}"
    return result


def start_file(configured_provider=None, configured_model=None, request_id=None, *,
               started_monotonic=None, research_loop=False):
    """Start one main-agent file run; authorization is an agent instruction."""
    # Capture the monotonic origin before any validation or preflight work.
    started = time.monotonic() if started_monotonic is None else started_monotonic
    if type(started) not in (int,float) or started>time.monotonic():
        raise ContractError('RUNNER_MONOTONIC_CLOCK_CHANGED')
    if Path.cwd().resolve() != ROOT:
        raise ContractError('RUNNER_WRONG_WORKING_DIRECTORY')
    if any(v is not None and (not isinstance(v, str) or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,160}', v))
           for v in (configured_provider, configured_model)):
        raise ContractError('RUNNER_CONFIGURATION_INVALID')
    if request_id is not None and (not isinstance(request_id,str) or not re.fullmatch('[0-9a-f]{32}',request_id)):
        raise ContractError('RUNNER_REQUEST_INVALID')
    if research_loop and request_id is None:
        raise ContractError('RUNNER_OWNER_INVOCATION_TOKEN_REQUIRED')
    from .ai_core import Limits
    from .file_transport import BOOT_ID
    from .settings import load_config
    limits = Limits(**load_config().get('ai_core', {}))
    if not BOOT_ID:
        raise ContractError('RUNNER_MONOTONIC_CLOCK_UNAVAILABLE')
    deadline=started+limits.absolute_runtime_seconds
    sha = _bounded_git_output(('rev-parse','HEAD'),deadline=deadline).strip()
    if _bounded_git_output(('status','--porcelain'),deadline=deadline):
        raise ContractError('RUNNER_DIRTY_CHECKOUT')
    BASE.mkdir(parents=True, exist_ok=True)
    with _file_guard(BASE/'start.lock', nonblocking=True):
        request_path=BASE/'file-requests'/('%s.json' % request_id) if request_id else None
        if request_path is not None and request_path.exists():
            return file_status(_bound_file_request(request_path,request_id),_start_guard_held=True)
        _reject_direct_live()
        _reject_other_active(BASE/'active.json')
        active = BASE/'file-active.json'
        if active.exists():
            try:
                active_record=_read(active)
                if set(active_record)!={'job_id'}:raise ValueError()
                old=active_record['job_id']
                old_state=_read(_job(old)/'state.json')
                if old_state.get('job_id')!=old or old_state.get('review_transport')!=FILE_TRANSPORT:
                    raise ValueError()
                old_request=old_state.get('request_id')
                if old_request is not None and (not isinstance(old_request,str)
                        or not re.fullmatch('[0-9a-f]{32}',old_request)):
                    raise ValueError()
            except (OSError,ValueError,TypeError,KeyError,ContractError):
                raise ContractError('RUNNER_REQUEST_BINDING_INVALID') from None
            prior=file_status(old,_start_guard_held=True)
            if old_request is not None and (old_request==request_id or prior['state'] in FINAL):
                old_path=BASE/'file-requests'/('%s.json' % old_request)
                if old_path.exists():
                    if _bound_file_request(old_path,old_request)!=old:
                        raise ContractError('RUNNER_REQUEST_BINDING_INVALID')
                else:
                    # Keep the previous key reachable before replacing active.
                    _write(old_path,{'job_id':old,'request_id':old_request})
                    _sync_reservation_ancestors(old_path.parent)
            if request_id is not None and old_request==request_id:
                return prior
            if prior['state'] not in FINAL:
                raise ContractError('RUNNER_ALREADY_ACTIVE')
            if request_id is None:
                # An unkeyed retry cannot be distinguished from a new owner
                # request once the previous run is terminal. Fail closed.
                raise ContractError('RUNNER_REQUEST_ID_REQUIRED_FOR_NEW_RUN')
        if time.monotonic() - started >= limits.absolute_runtime_seconds:
            raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
        key = utc(now_utc()).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex
        folder = _job(key)
        initial = {'schema_version':'openbot.research-job.v1', 'job_id':key,
            'state':'STARTING', 'created_at_utc':now_utc(), 'updated_at_utc':now_utc(),
            'commit':sha, 'review_transport':FILE_TRANSPORT, 'trade_authorization':False,
            'request_id':request_id,
            'research_contract':'D82_INTERACTION_V1' if research_loop else None,
            'supervisor_required':True,
            'runtime':{'started_monotonic':started,'monotonic_boot_id':BOOT_ID,
                'absolute_runtime_seconds':limits.absolute_runtime_seconds},
            'authorization':('OWNER_SUPPLIED_INVOCATION_TOKEN; HOST_TURN_NOT_ATTESTED' if research_loop
                             else 'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED'),
            'provider_model':{'provider':configured_provider, 'model':configured_model,
                'status':'REPORTED_CONFIGURATION_NOT_INDEPENDENTLY_VERIFIED', 'effective':None},
            'lifecycle':[{'state':'OWNER_REQUEST_REQUIRED','at_utc':now_utc()}]}
        _write(folder/'state.json', initial)
        _write(active, {'job_id':key})
        if request_path is not None:
            _write(request_path,{'job_id':key,'request_id':request_id})
        _sync_reservation_ancestors(folder)
        if request_path is not None:
            _sync_reservation_ancestors(request_path.parent)
        with _file_guard(folder/'state.lock',deadline=deadline):
            if time.monotonic()>=deadline:
                _transition_locked(folder,'INTERRUPTED',reason='RUN_ABSOLUTE_RUNTIME_LIMIT; NO_AUTOMATIC_REPLAY')
                raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
            child=None
            try:
                with (folder/'worker.log').open('x', encoding='utf-8') as log:
                    child = subprocess.Popen([sys.executable, '-m', 'researcher.openbot_runner',
                        '_file_supervisor', '--job-id', key], cwd=ROOT, stdin=subprocess.DEVNULL,
                        stdout=log, stderr=log, start_new_session=True)
                record=_process_record(child.pid)
                if not record['start_token']:raise OSError('supervisor identity unavailable')
                _write(folder/'process.json', record)
            except OSError:
                # The supervisor needs this lock before it can spawn a worker.
                # A failed directory sync can leave the process record visible.
                if child is not None and not _stop_process_group(child):
                    raise ContractError('RUNNER_TERMINATION_UNCONFIRMED') from None
                _transition_locked(folder,'FAILED',reason='RUNNER_PROCESS_START_FAILED')
                raise ContractError('RUNNER_PROCESS_START_FAILED') from None
    return file_status(key)


def bounded_file_start(provider,model,request_id,*,started):
    """Bound the launcher itself; its child preserves the original origin."""
    remaining=3600-(time.monotonic()-started)
    if remaining<=0:raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
    command=[sys.executable,'-m','researcher.openbot_runner','_file_start',
        '--started-monotonic',repr(started)]
    for option,value in (('--configured-provider',provider),('--configured-model',model),('--request-id',request_id)):
        if value is not None:command.extend((option,value))
    child=subprocess.Popen(command,cwd=ROOT,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,text=True,start_new_session=True)
    try:
        stdout,_stderr=child.communicate(timeout=remaining)
    except subprocess.TimeoutExpired:
        stopped=False
        try:stopped=_stop_process_group(child)
        finally:
            if child.stdout is not None:child.stdout.close()
            if child.stderr is not None:child.stderr.close()
        if not stopped:raise ContractError('RUNNER_TERMINATION_UNCONFIRMED') from None
        raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT') from None
    try:result=json.loads(stdout)
    except (ValueError,TypeError):raise ContractError('RUNNER_START_RESULT_INVALID') from None
    if not isinstance(result,dict):raise ContractError('RUNNER_START_RESULT_INVALID')
    if child.returncode:
        reason=result.get('reason')
        if not isinstance(reason,str) or not re.fullmatch('[A-Z0-9_; ]{1,160}',reason):
            reason='RUNNER_START_RESULT_INVALID'
        raise ContractError(reason)
    return result


def supervise_file_job(key):
    """Supervise one reserved worker without renewing its original deadline."""
    from .file_transport import BOOT_ID
    folder=_job(key)
    state=_read(folder/'state.json')
    runtime=state.get('runtime',{})
    started=runtime.get('started_monotonic');limit=runtime.get('absolute_runtime_seconds')
    if (not BOOT_ID or runtime.get('monotonic_boot_id')!=BOOT_ID
            or type(started) not in (int,float) or type(limit) is not int or not 0 < limit <= 3600):
        _transition(folder,'INTERRUPTED',nonblocking=True,reason='RUNNER_MONOTONIC_CLOCK_CHANGED; NO_AUTOMATIC_REPLAY')
        return
    deadline=started+limit
    # The launcher publishes our identity. If it dies before publication, no
    # worker is started. A status observer may safely interrupt the reservation.
    while time.monotonic()<deadline:
        if (folder/'process.json').exists():
            record=_read(folder/'process.json')
            if record.get('pid')!=os.getpid() or not _verified_process(record):
                raise ContractError('RUNNER_SUPERVISOR_IDENTITY_INVALID')
            break
        if _read(folder/'state.json').get('state')!='STARTING':
            return
        time.sleep(min(0.05,max(0,deadline-time.monotonic())))
    else:
        _transition(folder,'INTERRUPTED',nonblocking=True,reason='RUN_ABSOLUTE_RUNTIME_LIMIT; NO_AUTOMATIC_REPLAY')
        return
    with _file_guard(folder/'state.lock',deadline=deadline):
        if _read(folder/'state.json').get('state')!='STARTING':return
        if time.monotonic()>=deadline:
            _transition_locked(folder,'INTERRUPTED',reason='RUN_ABSOLUTE_RUNTIME_LIMIT; NO_AUTOMATIC_REPLAY')
            return
        parent=os.getpid()
        child=subprocess.Popen([sys.executable,'-m','researcher.openbot_runner','_file_worker','--job-id',key],
            cwd=ROOT,stdin=subprocess.DEVNULL,start_new_session=True,
            preexec_fn=lambda:_parent_death_guard(parent))
    completed=_wait_for_worker(child,deadline)
    if not completed:
        _transition(folder,'INTERRUPTED',nonblocking=True,reason='RUN_ABSOLUTE_RUNTIME_LIMIT; NO_AUTOMATIC_REPLAY')
    else:
        state=_read(folder/'state.json')
        if state.get('state') not in FINAL:
            _transition(folder,'INTERRUPTED',nonblocking=True,reason='RUNNER_WORKER_ENDED; NO_AUTOMATIC_REPLAY')


def file_status(key, *, _start_guard_held=False, host_readback=None, owner_scope=None):
    folder = _job(key)
    data = _read(folder/'state.json')
    if data.get('review_transport') != FILE_TRANSPORT:
        raise ContractError('FILE_STAGE_INVALID')
    data = _recover_completion_checkpoint(folder,key,data)
    if data['state'] not in FINAL and data.get('supervisor_required'):
        from .file_transport import BOOT_ID
        origin=data.get('runtime',{}).get('monotonic_boot_id')
        if BOOT_ID and origin and BOOT_ID!=origin:
            data=_transition(folder,'INTERRUPTED',nonblocking=True,reason='RUNNER_MONOTONIC_CLOCK_CHANGED; NO_AUTOMATIC_REPLAY')
    if data['state'] not in FINAL and data.get('supervisor_required') and not (folder/'process.json').exists():
        def interrupt_unregistered():
            with _file_guard(folder/'state.lock',nonblocking=True):
                latest=_read(folder/'state.json')
                worker=folder/'worker-process.json'
                if latest.get('state') not in FINAL and not (folder/'process.json').exists():
                    worker_state=_record_process_state(worker)
                    if worker_state=='DEAD':
                        return _transition_locked(folder,'INTERRUPTED',
                            reason='RUNNER_WORKER_ENDED_WITHOUT_SUPERVISOR_RECORD; NO_AUTOMATIC_REPLAY')
                    if latest.get('state')=='STARTING' and worker_state=='MISSING':
                        return _transition_locked(folder,'INTERRUPTED',
                            reason='RUNNER_START_PUBLICATION_INTERRUPTED; NO_AUTOMATIC_REPLAY')
                return latest
        if _start_guard_held:
            data=interrupt_unregistered()
        else:
            try:
                with _file_guard(BASE/'start.lock',nonblocking=True):
                    data=interrupt_unregistered()
            except ContractError as error:
                if str(error)!='RUNNER_ALREADY_ACTIVE':raise
    if data['state'] not in FINAL and (folder/'process.json').exists():
        process=folder/'process.json'
        dead=(_record_process_state(process)=='DEAD') if data.get('supervisor_required') else not _process_alive(_read(process))
        if dead:
            # Recheck both records under the worker's registration lock. A
            # worker may have registered after our first liveness observation.
            with _file_guard(folder/'state.lock',nonblocking=True):
                latest=_read(folder/'state.json');process=folder/'process.json';worker=folder/'worker-process.json'
                if latest.get('state') not in FINAL and process.exists():
                    still_dead=(_record_process_state(process)=='DEAD') if latest.get('supervisor_required') else not _process_alive(_read(process))
                    worker_state=_record_process_state(worker)
                    worker_dead=worker_state=='DEAD' or (worker_state=='MISSING' and (
                        latest.get('state')=='STARTING' or not latest.get('supervisor_required')))
                    if still_dead and worker_dead:
                        latest=_transition_locked(folder,'INTERRUPTED',reason='RUNNER_PROCESS_ENDED; NO_AUTOMATIC_REPLAY')
                data=latest
    result = {k:data[k] for k in ('job_id','state','stage','ai_stage','reason','commit','trade_authorization',
        'authorization','provider_model','report_path','last_successful_checkpoint',
        'last_durable_evidence_checkpoint','report_recovery','runtime_elapsed_seconds','runtime_remaining_seconds',
        'context_cache_status','active_operation','operation_started_at_utc','last_completed_operation',
        'last_completed_at_utc','acquisition_progress','last_transport_submission','terminal_operation',
        'failure_diagnostic','publication_diagnostic') if k in data}
    publication = {}
    if data.get('supervisor_required'):
        result['ownership']={'supervisor':_record_identity_status(folder/'process.json'),
            'worker':_record_identity_status(folder/'worker-process.json')}
        result['delivery_status']='NOT_VERIFIED'
        result['publication_status']='NOT_VERIFIED'
        result['report_availability']='PENDING' if data['state'] not in FINAL else 'UNVERIFIED'
        if data['state'] in {'COMPLETED','PARTIAL','FAILED','INTERRUPTED'}:
            try:
                state = None if data['state']=='INTERRUPTED' else data['state']
                _,publication = _verified_publication(folder,key,data.get('commit'),state)
                result['publication_status']='LOCALLY_VERIFIED'
                result['report_availability']='AVAILABLE'
            except (ContractError,OSError,ValueError,TypeError,KeyError):
                result['report_availability']='UNVERIFIED'
    runtime=data.get('runtime')
    if isinstance(runtime,dict):
        from .file_transport import BOOT_ID
        started=runtime.get('started_monotonic');limit=runtime.get('absolute_runtime_seconds')
        if data['state'] in FINAL:
            elapsed = result.get('runtime_elapsed_seconds')
            result['runtime']={'basis':'TERMINAL','remaining_seconds':None,
                'elapsed_seconds':elapsed, 'absolute_runtime_seconds':limit,
                'unused_original_allowance_seconds':round(max(0,limit-elapsed),3)
                    if type(limit) is int and type(elapsed) in (int,float) else None}
            result.pop('runtime_remaining_seconds',None)
            result['terminal_outcome']=data['state']
            result['next_action']=('Deliver the verified local report through OpenBot.'
                                   if result.get('report_availability')=='AVAILABLE'
                                   else 'Report the terminal outcome and whether a verified artifact is available.')
        elif (BOOT_ID and runtime.get('monotonic_boot_id')==BOOT_ID and type(started) in (int,float)
                and type(limit) is int and limit>0):
            elapsed=max(0,time.monotonic()-started)
            result['runtime']={'basis':'SAME_BOOT_MONOTONIC','elapsed_seconds':round(elapsed,3),
                'absolute_runtime_seconds':limit,
                'remaining_seconds':max(0,round(limit-elapsed,3))}
            result['runtime_elapsed_seconds'] = result['runtime']['elapsed_seconds']
            result['runtime_remaining_seconds'] = result['runtime']['remaining_seconds']
        else:
            result.pop('runtime_remaining_seconds',None)
            result['runtime']={'basis':'CLOCK_COMPARISON_UNAVAILABLE',
                'absolute_runtime_seconds':limit if type(limit) is int else None,
                'remaining_seconds':None}
    if data['state'] in {'STARTING','SCANNING','FILE_REVIEW_ACCEPTED'}:
        result['next_action']='Check the same job for the next research request or terminal outcome.'
    if data['state'] in {'FILE_REVIEW_READY','INTERRUPTED'} and 'ai_stage' in data:
        stage = data['ai_stage']
        if stage not in {'DISCOVERY', 'SHORTLIST', 'REVALIDATION'} and not interaction_stage(stage):
            raise ContractError('FILE_STAGE_INVALID')
        stage_dir = under_work(folder/'review'/stage.lower())
        ready = {}
        try:
            if (stage_dir/'ready.json').is_file():
                ready = _read(stage_dir/'ready.json')
        except (ContractError, ValueError):
            ready = {}
        submission = {}
        try:
            if (stage_dir/'submission.json').is_file():
                submission = _read(stage_dir/'submission.json')
        except (ContractError, ValueError):
            submission = {}
        deadline = ready.get('deadline_unix')
        accept_until = ready.get('accept_until_unix', deadline)
        timing = {}
        if ready:
            from .file_transport import timing as stage_timing
            try:
                timing = stage_timing(ready)
            except ContractError:
                timing = {'basis': 'INVALID'}
        monotonic_basis = timing.get('basis') == 'MONOTONIC'
        draft_path = under_work(stage_dir/'draft.json')
        draft_present = draft_path.is_file()
        draft_mtime = draft_path.stat().st_mtime if draft_present else None
        now = time.time()
        now_monotonic = time.monotonic()
        file_state = 'WAITING'
        if (stage_dir/'accepted.json').exists() or submission.get('state') == 'ACCEPTED':
            file_state = 'ACCEPTED'
        elif submission.get('state') == 'REJECTED':
            file_state = 'REJECTED'
        elif submission.get('state') == 'TIMED_OUT':
            file_state = 'TIMED_OUT'
        elif monotonic_basis and now_monotonic > timing['accept_until_monotonic']:
            file_state = 'TIMED_OUT'
        elif not monotonic_basis and interaction_stage(stage):
            file_state = 'CLOCK_UNAVAILABLE'
        elif not monotonic_basis and isinstance(accept_until, (int, float)) and now > accept_until:
            file_state = 'TIMED_OUT'
        elif submission.get('state') == 'SUBMITTED':
            file_state = 'SUBMITTED'
        elif draft_present and not monotonic_basis and isinstance(deadline, (int, float)) and draft_mtime > deadline:
            file_state = 'DRAFT_LATE'
        elif draft_present:
            file_state = 'DRAFT_WRITTEN'
        actions = {
            'WAITING': 'Read complete evidence, write draft.json before submit_before_utc, then submit this stage.',
            'DRAFT_WRITTEN': 'Draft is present. Submit this stage now; a complete draft observed before the stage deadline is accepted.',
            'DRAFT_LATE': 'Draft was written after submit_before_utc and will be rejected. Do not submit; report the stage timeout.',
            'SUBMITTED': 'Submission received. Keep polling for acceptance or a rejection reason.',
            'ACCEPTED': 'Stage accepted. Continue polling for the next stage.',
            'REJECTED': 'Submission rejected: %s. Correct it only if time remains, then submit again.' % submission.get('reason'),
            'TIMED_OUT': 'Stage timed out. Report the incomplete stage.',
            'CLOCK_UNAVAILABLE': 'The current process cannot compare the job clock. Reopen status in the same running WSL environment.',
        }
        next_action = actions.get(file_state, actions['WAITING'])
        if interaction_stage(stage) and file_state in ('WAITING', 'DRAFT_WRITTEN'):
            next_action = 'Read this request and submit its reply before the same-boot monotonic deadline.'
        if data['state'] == 'INTERRUPTED':
            next_action = 'Worker ended; no automatic replay. Report the incomplete interaction.'
        submit_command = ("wsl.exe --cd '%s' -- python3 -m researcher.openbot_runner "
            "file-submit --job-id %s --stage %s" % (ROOT, data['job_id'], stage))
        result.update(evidence_path=str(under_work(stage_dir/'evidence.txt')),
                      draft_path=str(draft_path),
                      submission_path=str(under_work(stage_dir/'submission.json')),
                      submit_command=submit_command,
                      deadline_unix=deadline, accept_until_unix=accept_until,
                      submit_before_utc=(datetime.fromtimestamp(deadline, timezone.utc).isoformat()
                          if isinstance(deadline, (int, float)) else None),
                      accept_until_utc=(datetime.fromtimestamp(accept_until, timezone.utc).isoformat()
                          if isinstance(accept_until, (int, float)) else None),
                      timing_basis=timing.get('basis'),
                      deadline_monotonic=timing.get('deadline_monotonic'),
                      accept_until_monotonic=timing.get('accept_until_monotonic'),
                      remaining_seconds=(None if data['state'] in FINAL else
                          max(0, int(timing['deadline_monotonic']-now_monotonic)) if monotonic_basis else
                          (max(0, int(deadline-now))
                           if timing.get('basis')=='WALL_FALLBACK' and not interaction_stage(stage)
                           and isinstance(deadline, (int, float)) else None)),
                      submission_state=submission.get('state'),
                      submission_reason=submission.get('reason'),
                      draft_state=file_state, draft_present=draft_present,
                      draft_mtime_unix=draft_mtime, next_action=next_action)
        if interaction_stage(stage):
            try:
                request_file = under_work(stage_dir/'request.json')
                request = _read(request_file)
                if (_file_checksum(request_file)!=ready.get('request_sha256')
                        or request.get('request_id')!=stage):
                    raise ContractError('FILE_STAGE_INTEGRITY')
                reference = request.get('overview')
                if reference is not None:
                    result.update({f'{name}_path':str(path)
                                   for name,path in overview_paths(folder,request).items()})
                    if data['state']=='FILE_REVIEW_READY' and file_state in {'WAITING','DRAFT_WRITTEN','REJECTED'}:
                        result['next_action']='Read the overview and active request, compare contracts, then submit a substantive reply.'
            except (ContractError,OSError,KeyError,ValueError,TypeError):
                result.pop('overview_path',None)
                result.pop('comparison_path',None)
                if data['state']=='FILE_REVIEW_READY' and file_state in {'WAITING','DRAFT_WRITTEN','REJECTED'}:
                    result['next_action']='Read and verify the active request. The overview is unavailable.'
        for name in ('evidence_path', 'draft_path', 'submission_path','overview_path','comparison_path'):
            if name not in result:
                continue
            windows = _wsl_windows_path(Path(result[name]))
            if windows:
                result[name + '_windows'] = windows
    if data.get('research_contract') == 'D82_INTERACTION_V1' and data['state'] in FINAL:
        if data.get('research_overview'):
            try:
                for name, path in overview_paths(folder, {'overview':data['research_overview'],'run_id':key}).items():
                    result[f'{name}_path'] = _owner_path(path)
                    windows = _wsl_windows_path(path)
                    if windows:
                        result[f'{name}_path_windows'] = windows
            except (ContractError, OSError, KeyError, ValueError, TypeError):
                pass
        checkpoint = data.get('last_durable_evidence_checkpoint', {})
        name = checkpoint.get('request_id')
        if interaction_stage(name):
            suffix = '-accepted' if checkpoint.get('phase') == 'ACCEPTED' else ''
            target = under_work(folder/'checkpoints'/(name+suffix+'.json'))
            try:
                if _file_checksum(target) == checkpoint['sha256']:
                    result['evidence_checkpoint_path'] = _owner_path(target)
                    windows = _wsl_windows_path(target)
                    if windows:
                        result['evidence_checkpoint_path_windows'] = windows
            except OSError:
                pass
    if data.get('research_contract')=='D82_INTERACTION_V1' and 'research_state' in publication:
        from .file_transport import BOOT_ID
        from .research_publication import verify_delivery
        runtime = data.get('runtime',{})
        if (BOOT_ID and BOOT_ID==runtime.get('monotonic_boot_id')==publication.get('monotonic_boot_id')
                and type(runtime.get('started_monotonic')) in (int,float)
                and type(runtime.get('absolute_runtime_seconds')) is int):
            result.update(verify_delivery(host_readback=host_readback,job_id=key,
                revision=publication['revision'],expected_hash=publication['artifact_sha256'],owner_scope=owner_scope,
                published_monotonic=publication['published_monotonic'],
                deadline=runtime['started_monotonic']+runtime['absolute_runtime_seconds'],boot_id=BOOT_ID))
        result.update(research_state=publication['research_state'], revision=publication['revision'],
                      artifact_sha256=publication['artifact_sha256'], attachment_path=_owner_path(folder/'report.md'),
                      evidence_document_path=_owner_path(folder/'report.json'))
        for name,path in (('attachment_path',folder/'report.md'),('evidence_document_path',folder/'report.json')):
            windows=_wsl_windows_path(path)
            if windows:result[name+'_windows']=windows
    elif data.get('report_path') and (publication or not data.get('supervisor_required')):
        path=under_work(data['report_path'])
        if path!=under_work(folder/'report.json'):
            raise ContractError('RUNNER_REPORT_PATH_INVALID')
        result['attachment_path']=_owner_path(path)

    return result


def _owner_path(path):
    parts = path.parts
    if len(parts) > 3 and parts[1] == 'mnt' and len(parts[2]) == 1:
        return parts[2].upper() + ':\\' + '\\'.join(parts[3:])
    return str(path)


def _wsl_windows_path(path):
    mapped = _owner_path(path)
    if mapped != str(path):
        return mapped
    distro = os.environ.get('WSL_DISTRO_NAME')
    if distro and re.fullmatch(r'[A-Za-z0-9_. -]+', distro) and path.is_absolute() and os.name == 'posix':
        return rf'\\wsl.localhost\{distro}' + '\\' + '\\'.join(path.parts[1:])
    return None


def _write_research_publication(folder, document, markdown):
    from .__main__ import write_report
    from .diagnostic_export import _publish

    _publish(under_work(folder/'report.md'), markdown)
    _sync_directory(folder)
    document['delivery_artifact'] = {'sha256':digest(markdown), 'revision':document['revision']}
    write_report(folder/'report.json', document, compact=True)


def run_file_job(key):
    folder = _job(key)
    with _file_guard(folder/'state.lock'):
        state = _read(folder/'state.json')
        if state.get('review_transport') != FILE_TRANSPORT or state['state'] != 'STARTING':
            raise ContractError('FILE_STAGE_ORDER')
        if state.get('supervisor_required'):
            supervisor=_read(folder/'process.json')
            if supervisor.get('pid')!=os.getppid() or not _verified_process(supervisor):
                raise ContractError('RUNNER_SUPERVISOR_IDENTITY_INVALID')
            record=_process_record(os.getpid())
            if not record['start_token']:
                raise ContractError('RUNNER_WORKER_IDENTITY_INVALID')
            _write(folder/'worker-process.json',record)
        _transition_locked(folder, 'SCANNING')
    ordinary = state.get('research_contract') == 'D82_INTERACTION_V1'
    research = None
    active_operation = 'runtime_validation'
    try:
        from .ai_core import research_with_files
        from .discovery import scan_market_research
        from .settings import live_specialist_scope
        from .__main__ import write_report
        from .diagnostic_export import sanitize
        runtime=state.get('runtime',{})
        from .file_transport import BOOT_ID
        def runtime_remaining():
            if not isinstance(runtime,dict):
                return None
            started=runtime.get('started_monotonic');limit=runtime.get('absolute_runtime_seconds')
            if type(started) not in (int,float) or type(limit) is not int:
                return None
            if runtime.get('monotonic_boot_id')!=BOOT_ID:
                raise ContractError('RUNNER_MONOTONIC_CLOCK_CHANGED')
            return limit-(time.monotonic()-started)
        def progress(stage, seconds):
            remaining=runtime_remaining()
            if remaining is not None and remaining<=0:
                raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
            _transition(folder, None, stage=stage, stage_seconds=seconds,
                last_completed_operation=stage, last_completed_at_utc=now_utc(),
                **({'runtime_elapsed_seconds':round(runtime['absolute_runtime_seconds']-remaining,3),
                    'runtime_remaining_seconds':round(remaining,3)} if remaining is not None else {}))
        def operation_progress(name, **counts):
            nonlocal active_operation
            fields = {}
            if name != active_operation:
                fields['operation_started_at_utc'] = now_utc()
            active_operation = name
            if counts:
                fields['acquisition_progress'] = counts
            _transition(folder, None, active_operation=name, **fields)

        def file_progress(state, **fields):
            remaining=runtime_remaining()
            checkpoint=None
            stage = fields.get('ai_stage')
            if state=='FILE_REVIEW_ACCEPTED' and (stage in {'DISCOVERY','SHORTLIST','REVALIDATION'}
                                                  or interaction_stage(stage)):
                accepted=folder/'review'/fields['ai_stage'].lower()/'accepted.json'
                if accepted.is_file():
                    checkpoint={'stage':fields['ai_stage'],'accepted_file_sha256':digest(accepted.read_bytes()),
                        'checkpointed_at_utc':now_utc()}
            if checkpoint:
                fields['last_successful_checkpoint']=checkpoint
                fields['last_transport_submission']=checkpoint
            if remaining is not None:
                fields['runtime_elapsed_seconds']=round(runtime['absolute_runtime_seconds']-remaining,3)
                fields['runtime_remaining_seconds']=round(max(0,remaining),3)
            _transition(folder, state, **fields)
            if remaining is not None and remaining<=0:
                raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
        def checkpoint(stage,evidence):
            remaining=runtime_remaining()
            if remaining is not None and remaining<=0:
                raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
            phase = None
            if stage == 'research_interaction':
                submitted = evidence['requests'][-1]
                name = submitted['id']
                phase = 'ACCEPTED' if submitted['processing_status'] == 'VALIDATING_CONTENT' else 'PROCESSED'
                if not interaction_stage(name):
                    raise ContractError('RUNNER_CHECKPOINT_INVALID')
            elif stage in {'inventory_and_initial_context','basis_broad_and_causal_batches'}:
                name = stage
            else:
                raise ContractError('RUNNER_CHECKPOINT_INVALID')
            suffix = '-accepted' if phase == 'ACCEPTED' else ''
            target=folder/'checkpoints'/(name+suffix+'.json')
            write_report(target,sanitize({'schema_version':'openbot.evidence-checkpoint.v1',
                'job_id':key,'stage':stage,'captured_at_utc':now_utc(),
                'trade_authorization':False,'evidence':evidence}))
            _transition(folder,None,last_durable_evidence_checkpoint={'stage':stage,
                'sha256':digest(target.read_bytes()), **({'request_id':name,'phase':phase} if phase else {})})
        if ordinary:
            from . import external_context
            from .agent_review import parse_reply
            from .file_transport import publish, wait
            from .research_loop import PACKET_BYTES, bind_research_payload
            from .research_publication import render, seal
            from .diagnostic_export import _publish

            def exchange(request, remaining):
                window = int(remaining)
                stage = request['stage']
                evidence = encode(request, compact=True)
                publish(folder/'review', request, evidence, window)
                operation_progress('await_research_submission')
                file_progress('FILE_REVIEW_READY', ai_stage=stage)
                raw = wait(folder/'review', stage, window, request=request, evidence=evidence)
                file_progress('FILE_REVIEW_ACCEPTED', ai_stage=stage)
                operation_progress('validate_research_submission')
                reply = parse_reply(raw,max_bytes=PACKET_BYTES)
                if 'schema_version' not in reply:
                    reply = bind_research_payload(reply,request)
                return reply,digest(raw.encode())
            def publish_overview(overview, observations):
                overview_path=folder/'overview.json'
                comparison_path=folder/'observations.csv'
                _write(overview_path,overview,compact=False)
                _publish(under_work(comparison_path),observations.encode('utf-8'))
                _sync_directory(folder)
                reference = {'evidence_revision':overview['evidence_revision'],
                             'overview_sha256':_file_checksum(overview_path),
                             'comparison_sha256':_file_checksum(comparison_path)}
                _transition(folder, None, research_overview=reference,
                            last_completed_operation='research_overview', last_completed_at_utc=now_utc())
                return reference

            rolling_path = BASE/'external-context.json'
            try:
                carried = external_context.read_rolling(_read(rolling_path), now_utc())
                rolling = ('AVAILABLE', carried)
            except FileNotFoundError:
                rolling = ('EMPTY', {})
            except (ContractError, OSError, ValueError, TypeError, OverflowError):
                rolling = ('UNAVAILABLE', {})
            kwargs = {'research_exchange': exchange, 'rolling_context': rolling,
                      'research_overview':publish_overview, 'operation_progress':operation_progress}
        else:
            research = research_with_files(folder/'review', clock=now_utc, progress=file_progress,
                provider_model=state.get('provider_model'),
                absolute_started=runtime.get('started_monotonic') if runtime.get('monotonic_boot_id')==BOOT_ID else None,
                absolute_runtime_seconds=runtime.get('absolute_runtime_seconds') if state.get('supervisor_required') else None)
            kwargs = {'ai_research': research}
        report = scan_market_research(ledger_path=BASE/'research.sqlite', progress=progress,
                                      job_id=key, clock=now_utc,
                                      live_specialists=live_specialist_scope(),checkpoint=checkpoint,
                                      runtime_remaining=runtime_remaining if state.get('supervisor_required') else None,
                                      **kwargs)
        provenance = {'job_id':key, 'commit':state['commit'],
            'owner_authorization_status':state['authorization'], 'provider_model':state['provider_model'],
            'provenance':'FILE_SUBMISSION; MODEL_AUTHORSHIP_NOT_INDEPENDENTLY_VERIFIED',
            'host_permissions':'NOT_ENFORCED_BY_FILE_TRANSPORT', 'trade_authorization':False}
        if runtime_remaining() is not None and runtime_remaining()<=0:
            raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
        target = folder/'report.json'
        if ordinary:
            from .research_loop import date_remaining_findings
            research = report['market_research']
            research['research_duration_seconds'] = round(time.monotonic() - runtime['started_monotonic'],3)
            operation_progress('rendering_and_publication')
            if report['mode'] == 'LIVE':
                date_remaining_findings(research, now_utc())
            document = seal({**research, **provenance, 'mode':report['mode']})
            markdown = render(document)
            if report['mode'] == 'LIVE':
                # Serialization can straddle a candle close. Downgrade any
                # dependent conclusions before writing the commit marker.
                statements = [*research['findings'], *research.get('market_context', ())]
                before = (research['state'], [row['freshness'] for row in statements],
                          research.get('external_context', {}).get('freshness'))
                date_remaining_findings(research, now_utc())
                if before != (research['state'], [row['freshness'] for row in statements],
                              research.get('external_context', {}).get('freshness')):
                    document = seal({**research, **provenance, 'mode':report['mode']})
                    markdown = render(document)
            _write_research_publication(folder, document, markdown)
            final_state = _RESEARCH_OUTCOMES[document['state']][0]
        else:
            report['file_orchestration'] = provenance
            write_report(target, sanitize(report))
            complete = report.get('ai_research', {}).get('state') == 'AI_RESEARCH_COMPLETE'
            complete = complete and not bool(report.get('point_reconciliation',{}).get('source_faults'))
            final_state='COMPLETED' if complete else 'PARTIAL'
        _write_completion_checkpoint(folder,key,state['commit'],final_state,
            publication_receipt=bool(state.get('supervisor_required')))
        if runtime_remaining() is not None and runtime_remaining()<=0:
            raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
        with _file_guard(folder/'state.lock'):
            context_cache = {}
            if (ordinary and document.get('external_context', {}).get('freshness')
                    and _read(folder/'state.json')['state'] not in FINAL
                    and (runtime_remaining() or 0) > 0):
                # A recovered terminal state may already have admitted the
                # next job. Update only while this job still owns the checkout.
                try:
                    _write(rolling_path, external_context.carry_forward(document, rolling[1]), compact=True)
                    context_cache['context_cache_status'] = 'UPDATED'
                except (ContractError, OSError, ValueError, TypeError):
                    context_cache['context_cache_status'] = 'UNAVAILABLE'
            fields = {'report_path':str(target), **context_cache}
            if ordinary:
                if research.get('failure_diagnostic'):
                    fields['failure_diagnostic'] = research['failure_diagnostic']
                fields.update(last_completed_operation='local_publication', last_completed_at_utc=now_utc())
            _transition_locked(folder, final_state, **fields)
    except ResearchExecutionFailure as error:
        diagnostic=error.diagnostic
        code=diagnostic.get('contract_code') if isinstance(diagnostic,dict) else None
        if not isinstance(code,str) or not re.fullmatch('[A-Z0-9_; ]{1,160}',code):
            code='RUNNER_DEPENDENCY_OR_STORAGE_UNAVAILABLE'
        target=folder/'report.json';written=False;artifact=None
        try:
            from .__main__ import write_report
            from .diagnostic_export import export_job, sanitize
            from .settings import load_config
            partial=dict(error.report)
            partial['state']='FAILED'
            partial['execution_status']='FAILED'
            partial['failure_reason']=code
            partial['failure_diagnostic']=diagnostic
            partial['trade_authorization']=False
            partial['pre_failure_admission']={
                'status':'UNRECONCILED; NOT A CURRENT HANDOFF',
                'shortlist':partial.get('shortlist',[]),
                'conditional_research_candidates':partial.get('conditional_research_candidates',[])}
            partial['shortlist']=[]
            partial['conditional_research_candidates']=[]
            partial=sanitize(partial)
            write_report(target,partial);written=True
            _write_completion_checkpoint(folder,key,state['commit'],'FAILED',
                publication_receipt=bool(state.get('supervisor_required')))
            artifact=export_job(folder,partial,load_config())
        except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error):
            pass
        fields={'reason':code,'failure_diagnostic':diagnostic}
        if written:fields['report_path']=str(target)
        if artifact:fields['artifact']=artifact
        _transition(folder,'FAILED',**fields)
    except Exception as error:
        if ordinary:
            from .__main__ import write_report
            from .diagnostic_export import sanitize
            latest = _read(folder/'state.json')
            publication = active_operation == 'rendering_and_publication'
            diagnostic = failure_diagnostic(error, 'PUBLICATION' if publication else 'RUNNER_EXECUTION',
                active_operation, request_id=latest.get('ai_stage'),
                last_completed_operation=latest.get('last_completed_operation'))
            primary = (research or {}).get('failure_diagnostic')
            code = ((research or {}).get('failure') if primary else diagnostic.get('contract_code'))
            code = code or ('RUNNER_PUBLICATION_FAILED' if publication else 'RUNNER_EXECUTION_FAILED')
            fields = {'reason':code, 'failure_diagnostic':primary or diagnostic}
            if publication:
                fields['publication_diagnostic'] = diagnostic
            target = folder/'report.json'
            try:
                if not target.exists():
                    partial = {'scope':{'acquisition_complete':None}, 'evidence':{}, 'findings':[],
                        **(research or {}), 'schema_version':'openbot.market-research.d82.v1',
                        'job_id':key, 'run_id':key, 'commit':state['commit'], 'state':'FAILED', 'failure':code,
                        'failure_diagnostic':primary or diagnostic, 'trade_authorization':False}
                    partial.setdefault('as_of', now_utc())
                    runtime = state.get('runtime') or {}
                    started, limit = runtime.get('started_monotonic'), runtime.get('absolute_runtime_seconds')
                    from .file_transport import BOOT_ID
                    if (not publication and BOOT_ID and runtime.get('monotonic_boot_id')==BOOT_ID
                            and type(started) in (int,float) and type(limit) is int
                            and time.monotonic()<started+limit):
                        from .research_publication import render, seal
                        document = seal(partial)
                        _write_research_publication(folder, document, render(document))
                        _write_completion_checkpoint(folder,key,state['commit'],'FAILED',
                            publication_receipt=bool(state.get('supervisor_required')))
                    else:
                        if publication:
                            partial['publication_diagnostic'] = diagnostic
                        write_report(target, sanitize(partial), compact=True)
                fields['report_path'] = str(target)
            except (ContractError, OSError, ValueError, TypeError, KeyError) as write_error:
                fields.setdefault('publication_diagnostic', failure_diagnostic(
                    write_error, 'PUBLICATION', 'retain_failure_evidence'))
            _transition(folder, 'FAILED', **fields)
            return file_status(key)
        if not isinstance(error, (ContractError, OSError, ValueError, TypeError, KeyError, sqlite3.Error)):
            raise
        code = str(error) if isinstance(error, ContractError) else 'RUNNER_DEPENDENCY_OR_STORAGE_UNAVAILABLE'
        name=type(error).__name__
        diagnostic={'processing_stage':state.get('stage') or 'file_orchestration',
            'exception_type':name if re.fullmatch('[A-Za-z_][A-Za-z0-9_]{0,63}',name) else 'Exception'}
        target = folder/'report.json'
        try:
            from .__main__ import write_report
            from .diagnostic_export import sanitize
            write_report(target, sanitize({'schema_version':'openbot.file-failure-report.v1', 'job_id':key,
                'state':'FAILED', 'reason':code, 'failure_diagnostic':diagnostic,
                'trade_authorization':False, 'shortlist':[],
                'coverage':'INCOMPLETE', 'model_execution_observed':False}))
            _write_completion_checkpoint(folder,key,state['commit'],'FAILED',
                publication_receipt=bool(state.get('supervisor_required')))
            _transition(folder, 'FAILED', reason=code, report_path=str(target),failure_diagnostic=diagnostic)
        except (ContractError, OSError, ValueError, TypeError):
            _transition(folder, 'FAILED', reason=code,failure_diagnostic=diagnostic)
    return file_status(key)


def submit_file(key,stage,*,payload=None):
    from .file_transport import BOOT_ID,submit
    folder=_job(key)
    state=_read(folder/'state.json')
    deadline=None
    if state.get('supervisor_required'):
        runtime=state.get('runtime',{})
        started=runtime.get('started_monotonic');limit=runtime.get('absolute_runtime_seconds')
        if (not BOOT_ID or runtime.get('monotonic_boot_id')!=BOOT_ID
                or type(started) not in (int,float) or type(limit) is not int or not 0 < limit <= 3600):
            raise ContractError('RUNNER_MONOTONIC_CLOCK_CHANGED')
        deadline=started+limit
        if state.get('state')!='FILE_REVIEW_READY' or state.get('ai_stage')!=stage:
            raise ContractError('FILE_STAGE_ORDER')
        if time.monotonic()>=deadline:raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
    return submit(folder/'review',stage,absolute_deadline=deadline,payload=payload)


def recorded_launch_matches(item,request_id,root,host_os):
    """Match the observed argv schema, not text mentioning an authorized command."""
    import shlex
    from pathlib import PureWindowsPath
    expected=['python3','-m','researcher.openbot_runner','start','--request-id',request_id]
    command=item.get('command')
    if not isinstance(command,list) or not all(isinstance(v,str) for v in command):return False
    if (len(command) in {3,4} and PureWindowsPath(command[0]).name.casefold()=='powershell.exe'
            and command[1:-1] in (['-Command'],['-NoProfile','-Command'])):
        try:argv=shlex.split(command[-1])
        except ValueError:return False
        if host_os=='nt':root='/mnt/'+root[0].lower()+'/'+root[3:].replace(chr(92),'/')
        return argv==['wsl.exe','--cd',root,'--',*expected]
    return command==expected and str(item.get('cwd',''))==root


def attest_start(state,config):
    from .native_host import delegated,call
    if delegated(config):return call(config,'attest_start',{'state':state})
    from .native_codex import turn_records,check_turn_model
    from datetime import timedelta
    identity=state['native_identity'];assert_current(identity,config)
    if _owner_proof(identity,config,expected_commit=state['commit'])['owner_message_sha256']!=state['owner_message_sha256']:
        raise ContractError('RUNNER_OWNER_START_REQUIRED')
    if identity.get('provider')=='opencode':
        from .native_opencode import attest_start_command
        return attest_start_command(identity,config,state)
    with read_db(config['openbot_db']) as db:
        rows=db.execute('''SELECT p.external_session_id,t.turn_id,t.started_at FROM projection_turns t
          JOIN projection_provider_sessions p ON p.id=t.provider_session_id
          JOIN projection_threads h ON h.thread_id=t.thread_id WHERE h.agent_id=?''',(identity['agent_id'],)).fetchall()
    rows=[r for r in rows if ref(r[0])==identity['external_session_ref'] and ref(r[1])==identity['turn_ref']]
    if len(rows)!=1:raise ContractError('RUNNER_START_UNATTESTED')
    session,turn,start_at=rows[0]
    context=False;proof=None
    for x in turn_records(config,session,turn,config['agent_workspace'],start=utc(start_at)-timedelta(seconds=1),end=utc(now_utc()),backend=identity.get('provider_backend')):
        p=x['payload']
        context=check_turn_model(x,session,turn,identity['model'],config['agent_workspace'],context)
        if x['type']=='event_msg' and p.get('type')=='item_completed' and p.get('turn_id')==turn:
            if p.get('thread_id')!=session:raise ContractError('NATIVE_SESSION_MISMATCH')
            item=p.get('item',{})
            if (context and item.get('type')=='CommandExecution' and item.get('status')=='completed'
                    and type(item.get('exit_code')) is int and item['exit_code']==0
                    and recorded_launch_matches(item,state['request_id'],str(ROOT),os.name)):
                proof={'status':'VERIFIED_OPENBOT_AGENT_COMMAND','source':'CODEX_PROVIDER_COMMAND_EXECUTION',
                    'parent_turn_ref':ref(turn),'command_sha256':digest(encode(item['command']).encode()),
                    'verified_at_utc':now_utc()}
    if proof is not None:return proof
    raise ContractError('RUNNER_START_UNATTESTED')


def _prior_live_packet(current):
    """Only the approved runner's prior command-attested live capture area."""
    for folder in sorted((BASE/'jobs').iterdir(),reverse=True)[:32]:
        if folder==current or not folder.is_dir():continue
        state_path=under_work(folder/'state.json')
        if not state_path.is_file():continue
        state=_read(state_path)
        if (state.get('start_proof',{}).get('status')!='VERIFIED_OPENBOT_AGENT_COMMAND' or
                not state.get('scanner_started_at_utc')):continue
        for path in sorted((folder/'review').glob('*.request.json')):
            path=under_work(path)
            if path.stat().st_size>131072:continue
            request=json.loads(path.read_text(encoding='utf-8'))
            if request.get('cards') and all(c.get('mode')=='LIVE' for c in request['cards']):return path
    return None


def run_job(key):
    """Called only by the detached worker. Offline tests patch the dependencies."""
    folder=_job(key);config=load_private(PRIVATE)
    claimed=False
    with _file_guard(folder/'state.lock'):
        state=_read(folder/'state.json')
        if state['state']=='STARTING':
            try:
                with (folder/'worker.claim').open('x',encoding='utf-8') as stream:
                    stream.write(encode({'claimed_at_utc':now_utc()}))
                claimed=True
            except FileExistsError:pass
            if claimed and not (folder/'process.json').exists():
                _write(folder/'process.json',_process_record(os.getpid()))
    if not claimed:return status(key)
    try:
        # The launching command must finish before its completed provider receipt
        # exists. Wait for that receipt only; no market operation before proof.
        proof=None
        for _ in range(30):
            try:proof=attest_start(state,config);break
            except ContractError as error:
                if str(error)!='RUNNER_START_UNATTESTED':raise
            time.sleep(1)
        if proof is None:raise ContractError('RUNNER_START_UNATTESTED')
        # Select the current transport before publishing any review files. A
        # status poll in the publication window must never issue a legacy ticket.
        _transition(folder,'COMMAND_ATTESTED',start_proof=proof,review_transport='PAGED_V2')
        from .discovery import scan_market_research
        def progress(stage,seconds):
            _transition(folder,None,stage=stage,stage_seconds=seconds)
        def native_progress(state,**fields):
            _transition(folder,state,**fields)
        transport=None
        smoke=state.get('owner_run_mode')=='NATIVE_SMOKE'
        discovery=None
        if state.get('owner_run_mode') in {'SETUP_AND_ACCEPTANCE','NATIVE_SMOKE'}:
            from .native_runtime import integration_preflight
            source=None
            try:
                setup=integration_preflight(config,as_of=now_utc())
                if smoke:
                    from .native_runtime import attest_smoke_discovery
                    discovery=attest_smoke_discovery(state['native_identity'],config,as_of=now_utc())
                    setup['native_tool_discovery']=discovery
                _transition(folder,'NATIVE_INTEGRATION_PREFLIGHT',integration_preflight=setup)
                source=_prior_live_packet(folder)
            except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
                if not smoke:raise
                from .native_app import failure
                transport={'status':'NATIVE_REVIEW_INCOMPLETE','first_error':failure(error,'NATIVE_SMOKE_PREFLIGHT'),
                    'observed_model_attempts':0,'current_market_interpretation':False}
            if source and transport is None:
                from .native_workflow import probe_captured_request
                try:
                    transport=probe_captured_request(folder/'review',source,native_identity=state['native_identity'],
                        audit_config=PRIVATE,clock=now_utc,progress=lambda s,**v:native_progress(s,
                            review_scope='ARCHIVED_TRANSPORT_PREFLIGHT',**v))
                except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
                    from .native_app import failure
                    transport={'status':'NATIVE_REVIEW_INCOMPLETE','first_error':failure(error,'NATIVE_TRANSPORT_PREFLIGHT'),
                        'observed_model_attempts':0,'current_market_interpretation':False}
            elif transport is None:
                transport={'status':'NO_PREVIOUS_LIVE_PACKET; CURRENT_SCAN_REVIEW_REQUIRED','observed_model_attempts':0}
        transport_failed=(transport and not transport['status'].startswith('NO_PREVIOUS_LIVE_PACKET') and
            (transport['status']!='VALIDATED_ADVISORY_ONLY' or transport.get('accepted',0)<1 or
                transport.get('native_receipt',{}).get('native_identity')!=state['native_identity']))
        ai_smoke=state.get('owner_run_mode')=='AI_CORE_SMOKE'
        if state.get('owner_run_mode') in {'POLL_TEST','COMPACT_POLL_TEST'}:
            report=_run_poll_test(key,folder,state,config,native_progress,compact=state['owner_run_mode']=='COMPACT_POLL_TEST')
        elif ai_smoke:
            report=_run_ai_smoke(key,folder,state,config,progress,native_progress)
        elif smoke or transport_failed:
            report={'schema_version':'openbot.native-preflight-report.v1','mode':'AUTHENTIC_REPLAY',
                'release_status':('ARCHIVED_NATIVE_SMOKE' if smoke else 'PARTIAL_NATIVE_PREFLIGHT_FAILED'),
                'job_id':key,'market_scan_started':False,
                'completed_at_utc':now_utc(),'trade_authorization':False,'shortlist':[],
                'coverage':{'eligible_contracts':None,'all_market_structurally_covered':False},
                'consultant':{'status':('NOT_INVOKED_CURRENT_MARKET; ARCHIVED_SMOKE_ONLY' if smoke
                    else 'NOT_INVOKED_CURRENT_MARKET; PREFLIGHT_FAILED')},
                'costs':{'market_http_requests':0,'archived_native_model_attempts':transport.get('observed_model_attempts',0)}}
            if smoke:
                reconciliation={'status':'REVIEW_NOT_VALIDATED','current_market_interpretation':False}
                if not transport_failed and source and transport.get('accepted',0)>0:
                    try:
                        from .native_workflow import reconcile_archived_smoke
                        reconciliation=reconcile_archived_smoke(source,transport,as_of=now_utc())
                    except (ContractError,OSError,ValueError,TypeError,KeyError,zipfile.BadZipFile) as error:
                        from .native_app import failure
                        reconciliation={'status':'RECONCILIATION_FAILED',
                            'error':failure(error,'ARCHIVED_RECONCILIATION'),'current_market_interpretation':False}
                report['smoke_result']={'status':'VERIFIED_REVIEW' if not transport_failed and source
                    and transport.get('accepted',0)>0 else 'INCOMPLETE',
                    'tool_discovery':discovery or {'status':'NOT_VERIFIED'},
                    'reconciliation':reconciliation,
                    'final_delivery':'PENDING_PROVIDER_RECEIPT'}
        else:
            _transition(folder,'SCANNING',scanner_started_at_utc=now_utc())
            from .ai_core import research_with_native
            from .settings import load_config, live_specialist_scope
            research=research_with_native(folder/'review',audit_config=PRIVATE,
                identity=state['native_identity'],clock=now_utc,model_view=load_config().get('ai_model_view'),
                progress=lambda s,**v:native_progress(s,
                    review_scope='CURRENT_MARKET_AI_RESEARCH',**v))
            report=scan_market_research(ledger_path=BASE/'research.sqlite',
                progress=progress,job_id=key,clock=now_utc,ai_research=research,
                live_specialists=live_specialist_scope())
            report['market_scan_started']=True
        if transport:report['native_transport_preflight']=transport
        report['openbot_orchestration']={'job_id':key,'commit':state['commit'],'start_proof':proof,
            'native_identity':state['native_identity'],'invocation_source':'EXISTING_OPENBOT_RESEARCHER',
            'acceptance':'PARTIAL; FINAL_APP_DELIVERY_NOT_YET_OBSERVED','trade_authorization':False}
        data=_transition(folder,'RECONCILED' if report['market_scan_started'] or report.get('ai_research') else 'PREFLIGHT_REJECTED',
            scanner_completed_at_utc=now_utc() if report['market_scan_started'] else None)
        report['openbot_orchestration']['lifecycle']=data.get('lifecycle',[])
        report['openbot_orchestration']['final_delivery']='AWAITING_NATIVE_APP_ATTACHMENT_AND_RESPONSE_PROOF'
        from .__main__ import write_report
        from .diagnostic_export import sanitize
        report=sanitize(report)
        report['output_payload_sha256']=digest(encode({k:v for k,v in report.items()
            if k not in {'persistence','output_payload_sha256'}}).encode())
        write_report(folder/'report.json',report,compact=True)
        from .diagnostic_export import export_job
        artifact=export_job(folder,report,config)
        _transition(folder,'EXPORTED',artifact=artifact)
        native=report.get('consultant',{})
        complete=(report.get('mode')=='LIVE' and report.get('ai_research',{}).get('state')=='AI_RESEARCH_COMPLETE')
        archived_complete=(ai_smoke and report.get('ai_research',{}).get('state')=='AI_RESEARCH_COMPLETE')
        poll_complete=(state.get('owner_run_mode') in {'POLL_TEST','COMPACT_POLL_TEST'} and report.get('poll_test',{}).get('status')=='VERIFIED')
        # Delivery is a subsequent native main-chat action. This worker never
        # asserts FULL acceptance before observing the real delivered answer.
        _transition(folder,'COMPLETED' if complete or archived_complete or poll_complete else 'PARTIAL',artifact=artifact,
            native_status=native.get('status'),native_collector=native.get('native_collector'),
            first_error=native.get('first_error') or (transport or {}).get('first_error') or
                (transport or {}).get('native_collector',{}).get('first_error'),
            observed_model_attempts=native.get('observed_model_attempts',0),
            verified_model_requests=native.get('verified_model_requests',0),
            model_execution_observed=native.get('model_execution_observed',False),
            transport_model_attempts=(transport or {}).get('observed_model_attempts',0),
            live_acceptance=('NATIVE_POLL_TEST_ONLY' if poll_complete else 'ARCHIVED_NATIVE_SMOKE_ONLY' if ai_smoke else
                'PARTIAL; AWAITING_OPENBOT_RESULT_AND_ZIP_DELIVERY' if complete else 'PARTIAL; NATIVE_OR_SOURCE_GATE_NOT_PASSED'))
    except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
        # No private exception/path/token is included in the user-facing state.
        code=str(error) if isinstance(error,ContractError) and re.fullmatch('[A-Z0-9_; ]{1,160}',str(error)) else 'RUNNER_DEPENDENCY_OR_STORAGE_UNAVAILABLE'
        from .native_identity import safe_diagnostic
        diagnostic=safe_diagnostic(getattr(error,'diagnostic',None))
        _transition(folder,'FAILED',reason=code,live_acceptance='PARTIAL',
            **({'native_diagnostic':diagnostic} if diagnostic else {}))
    return status(key)


def _run_poll_test(key,folder,state,config,native_progress,*,compact=False):
    """One owner-authorized harmless native receipt test, with no market input."""
    from .agent_review import _material, parse_reply, validate_reply
    from .ai_core import DISCOVERY, research_with_native
    from .native_app import failure
    from .native_runtime import attest_smoke_discovery, integration_preflight
    from .settings import load_config
    stamp=now_utc()
    result={'status':'INCOMPLETE'}
    try:
        setup=integration_preflight(config,as_of=stamp)
        discovery=attest_smoke_discovery(state['native_identity'],config,as_of=now_utc())
        _transition(folder,'NATIVE_INTEGRATION_PREFLIGHT',integration_preflight=setup)
        research=research_with_native(folder/'review',audit_config=PRIVATE,identity=state['native_identity'],
            clock=now_utc,progress=lambda stage,**fields:native_progress(stage,review_scope='NATIVE_POLL_TEST',**fields))
        evidence=[{'id':'SYNTHETIC-ROW-1','native_symbol':'SYNTHETICUSDT','methods':['M05'],
            'citations':{'SYN-E1':'Synthetic only: a previously known range edge was briefly crossed and the closed bar returned inside. Breakout, rejection and noise remain rivals.'}}]
        request=research._request(DISCOVERY,evidence if compact else [],at=now_utc(),mode='SYNTHETIC',
            extra={'context':{},'integration_test':('Compare the synthetic observation, cite SYN-E1, name a rival and select an allowed discriminating question.' if compact else 'Return a valid discovery reply with an empty rows array.'),
                   'omitted_count':0},config=load_config())
        if not compact:
            request['input_transport']=CONFIRMED_PAGES
            request['dispatch_reservation_policy']=CONFIRMED_SUBMISSION_POLICY
        request['registry']=[m for m in request['registry'] if m['id']=='M05'] if compact else []
        request['material_sha256']=digest(encode(_material(request)).encode())
        received=research.gateway(request,600)
        collector=received['collector']
        result={'status':'INCOMPLETE','collector':collector,'tool_discovery':discovery,
                'material_sha256':request['material_sha256']}
        receipt=received.get('receipt')
        if receipt and collector.get('status')=='NATIVE_RECEIPT_COLLECTED':
            reply=validate_reply(parse_reply(received['raw']),request)['reply']
            if ((bool(reply['rows']) if compact else reply['rows']==[]) and receipt.get('native_invocation_verified') is True
                    and receipt.get('native_identity')==state['native_identity']
                    and receipt.get('reply_sha256')==digest(received['raw'].encode())
                    and receipt.get('parent_delivery')==('EXACT_TASK_ARGUMENTS_IN_PROVIDER_RECORD' if compact else 'EXACT_ARGUMENT_BYTES_CONFIRMED')):
                result.update(status='VERIFIED',receipt=receipt,reply=reply)
    except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
        result['first_error']=failure(error,'NATIVE_SMOKE_PREFLIGHT')
    return {'schema_version':'openbot.native-poll-test.v1','mode':'SYNTHETIC','job_id':key,
        'completed_at_utc':now_utc(),'market_scan_started':False,'shortlist':[],
        'coverage':{'all_market_structurally_covered':False},
        'consultant':{'status':result['status'],'observed_model_attempts':result.get('collector',{}).get('observed_model_attempts',0),
                      'first_error':result.get('first_error') or result.get('collector',{}).get('terminal_error')},
        'costs':{'market_http_requests':0},'poll_test':result,'trade_authorization':False}


def _run_ai_smoke(key,folder,state,config,progress,native_progress):
    from .ai_core import research_with_native
    from .ai_view import VIEW
    from .discovery import scan_market_research
    from .native_app import failure
    from .native_runtime import attest_smoke_discovery, integration_preflight
    from .replay import retained_session5

    discovery={'status':'NOT_VERIFIED'}
    try:
        setup=integration_preflight(config,as_of=now_utc())
        discovery=attest_smoke_discovery(state['native_identity'],config,as_of=now_utc())
        _transition(folder,'NATIVE_INTEGRATION_PREFLIGHT',integration_preflight=setup)
        api,client,sources,evidence_at,_=retained_session5()
        research=research_with_native(folder/'review',audit_config=PRIVATE,identity=state['native_identity'],
            clock=now_utc,model_view=VIEW,progress=lambda stage,**fields:native_progress(stage,
                review_scope='ARCHIVED_AI_CORE_SMOKE',**fields))
        report=scan_market_research(api=api,client=client,sources=sources,mode=sources.mode,
            clock=lambda:evidence_at,ledger_path=folder/'archived-replay.sqlite',progress=progress,
            job_id=key,ai_research=research)
    except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
        report={'schema_version':'openbot.ai-core-smoke.v1','mode':'AUTHENTIC_REPLAY',
            'job_id':key,'completed_at_utc':now_utc(),'shortlist':[],
            'consultant':{'status':'AI_DISCOVERY_NOT_STARTED', 'first_error':failure(error,'NATIVE_SMOKE_PREFLIGHT')},
            'coverage':{'all_market_structurally_covered':False},'costs':{},'trade_authorization':False}
    report['market_scan_started']=False
    report['costs']['market_http_requests']=0
    report['costs']['archived_native_model_attempts']=report.get('ai_research',{}).get('provider_attempts',0)
    ai=report.get('ai_research',{})
    report['smoke_result']={'status':'VERIFIED_AI_CORE_REPLAY' if ai.get('state')=='AI_RESEARCH_COMPLETE' else 'INCOMPLETE',
        'tool_discovery':discovery,'current_market_interpretation':False,'final_delivery':'PENDING_PROVIDER_RECEIPT',
        'ai_state':ai.get('state','AI_DISCOVERY_NOT_STARTED'),
        'reasoning_stages':{name:stage['status'] for name,stage in ai.get('stages',{}).items()},
        'reconciliation':{'decisions':len(ai.get('reconciliation',[])),
            'investigations':len(ai.get('investigations',[])),
            'handoffs':len(report.get('shortlist',[]))+len(report.get('conditional_research_candidates',[]))}}
    return report


def _confirmed_review(folder, state, material, stamp, *, check_reservation_window=True):
    from .agent_review import _material
    from .native_handoff import dispatch_frame, packet

    if (state['state'] != 'REVIEW_READY' or state.get('material_sha256') != material
            or state.get('review_transport') != CONFIRMED_PAGES
            or not isinstance(material, str) or not re.fullmatch(SHA256, material)):
        raise ContractError('NATIVE_DISPATCH_WINDOW_CLOSED')
    directory = folder/'review'
    request = _read(directory/(material+'.request.json'))
    if (request.get('material_sha256') != material or request.get('input_transport') != CONFIRMED_PAGES
            or request.get('native_identity') != state['native_identity']
            or digest(encode(_material(request)).encode()) != material):
        raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
    published = state['request_prepared_at_utc']
    publication_limit=CONFIRMED_PUBLICATION_SECONDS if request.get('dispatch_reservation_policy')==CONFIRMED_SUBMISSION_POLICY else SUBMISSION_SECONDS
    if (not 0 <= (utc(stamp)-utc(request['as_of_utc'])).total_seconds() < FRESH_SECONDS
            or check_reservation_window and (
                not 0 <= (utc(stamp)-utc(published)).total_seconds() < publication_limit
                or time.monotonic() >= state['submission_expires_monotonic'])):
        raise ContractError('NATIVE_DISPATCH_WINDOW_CLOSED')
    args, fingerprint, pages = packet(request, directory)
    task = under_work(directory/(material+'.review-task.json'))
    if task.read_bytes() != encode(args).encode():
        raise ContractError('NATIVE_HANDOFF_UNATTESTED')
    frame = dispatch_frame(folder.name, material, request['stage'], args, fingerprint, pages)
    return request, frame


def _preview_metadata(frame, stamp):
    return {'preview_sha256': digest((encode(frame, compact=True)+'\n').encode()), 'previewed_at_utc': stamp}


def _confirmed_status(folder, state, result, include_review):
    """Render a recoverable preview from the caller's locked state snapshot."""
    from .native_handoff import load_dispatch

    material = state.get('material_sha256')
    if state['state'] != 'REVIEW_READY' or state.get('review_transport') != CONFIRMED_PAGES:
        return
    directory = folder/'review'
    lease = directory/(material+'.dispatch.json')
    preview = directory/(material+'.preview.json')
    stamp = now_utc()
    request, frame = _confirmed_review(folder, state, material, stamp, check_reservation_window=not lease.is_file())
    if lease.is_file():
        _, _, _, receipt = load_dispatch(directory, request, as_of=stamp)
        result.update(state='REVIEW_DISPATCH_RESERVED', dispatch_state='DISPATCH_RESERVED',
                      submission_permitted=False, dispatch_receipt=receipt)
        return
    if not preview.is_file():
        _write(preview, _preview_metadata(frame, stamp))
    result.clear()
    result.update(frame)


def _compact_status(folder, state, result):
    """Issue one small task object under the job lock; never reissue on uncertainty."""
    from .agent_review import _material
    from .native_handoff import PARENT_OUTPUT_BYTES, load_dispatch, packet, request_dispatch_policy
    if state['state'] != 'REVIEW_READY':
        return
    material = state.get('material_sha256')
    if not isinstance(material, str) or not re.fullmatch(SHA256, material):
        raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
    directory = folder/'review'
    request = _read(directory/(material+'.request.json'))
    if (request.get('material_sha256') != material or request.get('native_identity') != state['native_identity']
            or digest(encode(_material(request)).encode()) != material
            or request.get('input_transport') != COMPACT_PAGES
            or request_dispatch_policy(request) != COMPACT_SUBMISSION_POLICY):
        raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
    stamp = now_utc()
    if (not 0 <= (utc(stamp)-utc(request['as_of_utc'])).total_seconds() < FRESH_SECONDS
            or time.monotonic() >= state.get('request_expires_monotonic', float('inf'))):
        raise ContractError('NATIVE_REQUEST_STALE')
    lease = directory/(material+'.dispatch.json')
    if lease.exists():
        _, _, _, ticket = load_dispatch(directory, request, as_of=stamp)
        result.update(state='REVIEW_DISPATCH_RESERVED', submission_permitted=False, dispatch_receipt=ticket)
        return
    if 'model_view' in request:
        for dispatched in directory.glob('*.dispatch.json'):
            ticket = _read(dispatched)
            if ticket.get('review_stage') == request['stage']:
                raise ContractError('NATIVE_STAGE_ALREADY_DISPATCHED')
    assert_parent(state['native_identity'], load_private(PRIVATE), require_configured_model=True)
    args, fingerprint, pages = packet(request, directory)
    if under_work(directory/(material+'.review-task.json')).read_bytes() != encode(args).encode():
        raise ContractError('NATIVE_HANDOFF_UNATTESTED')
    stamp = now_utc()
    if (not 0 <= (utc(stamp)-utc(request['as_of_utc'])).total_seconds() < FRESH_SECONDS
            or time.monotonic() >= state.get('request_expires_monotonic', float('inf'))):
        raise ContractError('NATIVE_REQUEST_STALE')
    published = state['request_prepared_at_utc']
    if not utc(request['as_of_utc']) <= utc(published) <= utc(stamp):
        raise ContractError('NATIVE_HANDOFF_UNATTESTED')
    ticket = {'material_sha256':material, 'arguments_sha256':digest(encode(args).encode()),
        'packet_sha256':fingerprint, 'evidence_pages':len(pages), 'reserved_at_utc':stamp,
        'published_at_utc':published, 'submission_policy':COMPACT_SUBMISSION_POLICY}
    if request.get('page_command_policy')=='IMMUTABLE_JOB_STAGE_BOUND_V4':
        ticket.update(review_stage=request['stage'],review_batch_index=request.get('review_batch_index',1))
    frame = {'begin_frame':'OPENBOT_COMPACT_DISPATCH_V1', 'state':'REVIEW_READY',
        'review_transport':COMPACT_PAGES, 'material_sha256':material, 'ai_stage':request['stage'],
        'submission_permitted':True, 'start_task_arguments':args, 'end_frame':'END_OPENBOT_COMPACT_DISPATCH_V1',
        'trade_authorization':False}
    if len(encode(frame, compact=True).encode()) + 1 > PARENT_OUTPUT_BYTES:
        raise ContractError('NATIVE_PARENT_OUTPUT_TOO_LARGE')
    _write(lease, ticket)
    result.clear(); result.update(frame)


def reserve_review(key, material, proof=None, end=None):
    """Grant once, only after a round trip of the complete canonical arguments."""
    from .native_handoff import confirm_dispatch, load_dispatch, request_dispatch_policy, submission_deadline

    folder = _job(key)
    directory = folder/'review'
    with _file_guard(folder/'state.lock'):
        state = _read(folder/'state.json')
        stamp = now_utc()
        request, frame = _confirmed_review(folder, state, material, stamp)
        lease = directory/(material+'.dispatch.json')
        if lease.is_file():
            _, _, _, receipt = load_dispatch(directory, request, as_of=stamp)
            return {'state': 'REVIEW_DISPATCH_RESERVED', 'submission_permitted': False,
                    'material_sha256': material, 'arguments_sha256': receipt['arguments_sha256'],
                    'trade_authorization': False}
        try:
            confirm_dispatch(frame, proof, end)
        except ContractError as error:
            _write(directory/(material+'.preview-error.json'), {'reason': str(error)})
            return {'state': 'REVIEW_READY', 'dispatch_state': str(error), 'reason': str(error),
                    'material_sha256': material, 'submission_permitted': False, 'trade_authorization': False}
        preview = _read(directory/(material+'.preview.json'))
        if (preview != _preview_metadata(frame, preview.get('previewed_at_utc'))
                or not utc(state['request_prepared_at_utc']) <= utc(preview['previewed_at_utc']) <= utc(stamp)):
            raise ContractError('NATIVE_HANDOFF_UNATTESTED')
        identity = state['native_identity']

    # Keep the lock free during the one scoped identity check. Recheck the
    # publication window and the ticket under the lock before granting.
    assert_parent(identity, load_private(PRIVATE), require_configured_model=True)
    with _file_guard(folder/'state.lock'):
        state = _read(folder/'state.json')
        stamp = now_utc()
        request, frame = _confirmed_review(folder, state, material, stamp)
        if request['native_identity'] != identity:
            raise ContractError('NATIVE_HANDOFF_UNATTESTED')
        if lease.is_file():
            _, _, _, receipt = load_dispatch(directory, request, as_of=stamp)
            return {'state': 'REVIEW_DISPATCH_RESERVED', 'submission_permitted': False,
                    'material_sha256': material, 'arguments_sha256': receipt['arguments_sha256'],
                    'trade_authorization': False}
        confirm_dispatch(frame, proof, end)
        reserved_monotonic = time.monotonic()
        if reserved_monotonic >= state['submission_expires_monotonic']:
            raise ContractError('NATIVE_DISPATCH_WINDOW_CLOSED')
        integrity = frame['argument_integrity']
        ticket = {'material_sha256': material, 'arguments_sha256': integrity['arguments_sha256'],
                  'packet_sha256': frame['packet_sha256'], 'evidence_pages': frame['evidence_pages'],
                  'reserved_at_utc': stamp, 'published_at_utc': state['request_prepared_at_utc'],
                  'reserved_monotonic': reserved_monotonic, 'submission_policy': request_dispatch_policy(request),
                  'parent_delivery': 'EXACT_ARGUMENT_BYTES_CONFIRMED', 'argument_integrity': integrity, **preview}
        if request.get('page_command_policy')=='IMMUTABLE_JOB_STAGE_BOUND_V4':
            ticket.update(review_stage=request['stage'],review_batch_index=request.get('review_batch_index',1))
        _write(lease, ticket)
        submit_before = min(submission_deadline(ticket), utc(request['as_of_utc'])+timedelta(seconds=FRESH_SECONDS))
        return {'state': 'REVIEW_DISPATCH_RESERVED', 'submission_permitted': True,
                'material_sha256': material, 'arguments_sha256': integrity['arguments_sha256'],
                'submit_before_utc': submit_before.isoformat(), 'trade_authorization': False}


def _paged_status(folder,data,result,include_review):
    from .agent_review import _material
    from .native_handoff import (RESERVED_SUBMISSION_POLICY, load_dispatch, packet, request_dispatch_policy,
        submission_deadline)
    import tempfile

    if data['state']!='REVIEW_READY':return
    material=data['material_sha256'];directory=folder/'review'
    if not re.fullmatch(SHA256,material):raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
    lease=directory/(material+'.dispatch.json')
    request=_read(directory/(material+'.request.json'))
    if (request.get('material_sha256')!=material or request.get('native_identity')!=data['native_identity']
            or digest(encode(_material(request)).encode())!=material):
        raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
    as_of=now_utc()
    if lease.exists():
        _,_,_,receipt=load_dispatch(directory,request,as_of=as_of)
        result.update(state='REVIEW_DISPATCH_RESERVED',dispatch_receipt=receipt)
        return
    if not include_review:return
    assert_parent(data['native_identity'],load_private(PRIVATE),require_configured_model=True)
    args,fingerprint,pages=packet(request,directory)
    task=under_work(directory/(material+'.review-task.json'))
    if task.read_bytes()!=encode(args).encode('utf-8'):raise ContractError('NATIVE_HANDOFF_UNATTESTED')
    with _file_guard(folder/'state.lock'):
        current=_read(folder/'state.json')
        as_of=now_utc();reserved_monotonic=time.monotonic();published=current.get('request_prepared_at_utc')
        if (current['state']!='REVIEW_READY' or current.get('material_sha256')!=material
                or not 0<=(utc(as_of)-utc(request['as_of_utc'])).total_seconds()<FRESH_SECONDS
                or not 0<=(utc(as_of)-utc(published)).total_seconds()<SUBMISSION_SECONDS
                or reserved_monotonic>=current.get('submission_expires_monotonic',float('inf'))):
            return
        if lease.exists():
            _,_,_,receipt=load_dispatch(directory,request,as_of=as_of)
            result.update(state='REVIEW_DISPATCH_RESERVED',dispatch_receipt=receipt)
            return
        policy=request_dispatch_policy(request)
        receipt={'material_sha256':material,'arguments_sha256':digest(encode(args).encode('utf-8')),
            'packet_sha256':fingerprint,'evidence_pages':len(pages),'reserved_at_utc':as_of,
            'published_at_utc':published,'submission_policy':policy}
        if request.get('page_command_policy')=='IMMUTABLE_JOB_STAGE_BOUND_V4':
            receipt.update(review_stage=request['stage'],review_batch_index=request.get('review_batch_index',1))
        if policy==RESERVED_SUBMISSION_POLICY:receipt['reserved_monotonic']=reserved_monotonic
        handoff={k:result[k] for k in ('job_id','state','review_transport','material_sha256',
            'batch_index','batch_count','ai_stage','trade_authorization') if k in result}
        submit_before=min(submission_deadline(receipt),utc(request['as_of_utc'])+timedelta(seconds=FRESH_SECONDS))
        handoff.update(start_task_arguments=args,dispatch_receipt=receipt,submit_before_utc=submit_before.isoformat())
        # Earlier batches' lifecycle does not compete with the one-shot reply.
        if len(encode(handoff).encode('utf-8'))+1>64*1024:raise ContractError('NATIVE_REVIEW_FILE_SIZE')
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=directory,delete=False) as stream:
                temporary=Path(stream.name)
                stream.write(encode(receipt));stream.flush();os.fsync(stream.fileno())
            os.link(temporary,under_work(lease))
        finally:
            if temporary is not None:temporary.unlink(missing_ok=True)
        result.clear();result.update(handoff)


def review_page(key,material,fingerprint,page,*,stage=None,batch_index=1):
    """Read one complete page of the pinned, unexpired packet from WSL."""
    from .agent_review import _material
    from .native_handoff import load_dispatch, page_command_fingerprint, STAGE_BOUND_PAGE_COMMANDS

    if stage is None and (not isinstance(material,str) or not re.fullmatch(SHA256,material)):
        raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
    if stage is not None and (material is not None or fingerprint is not None):
        raise ContractError('NATIVE_PAGE_BINDING_INVALID')
    folder=_job(key);directory=folder/'review'
    with _file_guard(folder/'state.lock'):
        state=_read(folder/'state.json')
        if stage is not None:
            if stage not in {'DISCOVERY','SHORTLIST','REVALIDATION'} or type(batch_index) is not int or batch_index<1:
                raise ContractError('NATIVE_PAGE_BINDING_INVALID')
            material=state.get('material_sha256')
            if not isinstance(material,str) or not re.fullmatch(SHA256,material):
                raise ContractError('NATIVE_DISPATCH_WINDOW_CLOSED')
        if (state['state'] not in {'REVIEW_READY','TASK_SUBMISSION_ATTEMPTED','TASK_CREATED','REVIEW_RUNNING',
                'REVIEW_SUBMISSION_UNVERIFIED'} or state.get('material_sha256')!=material
                or state.get('review_transport') not in {'PAGED_V2',CONFIRMED_PAGES,COMPACT_PAGES}):
            raise ContractError('NATIVE_DISPATCH_WINDOW_CLOSED')
        request=_read(directory/(material+'.request.json'))
        if (request.get('material_sha256')!=material or request.get('native_identity')!=state['native_identity']
                or digest(encode(_material(request)).encode())!=material):
            raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
        if ((request.get('page_command_policy')==STAGE_BOUND_PAGE_COMMANDS and stage is None)
                or (request.get('page_command_policy')!=STAGE_BOUND_PAGE_COMMANDS and stage is not None)):
            raise ContractError('NATIVE_PAGE_BINDING_INVALID')
        if stage is not None and (request.get('stage')!=stage
                or request.get('review_batch_index',1)!=batch_index
                or request.get('page_command_policy')!=STAGE_BOUND_PAGE_COMMANDS):
            raise ContractError('NATIVE_PAGE_BINDING_INVALID')
        _,expected,pages,ticket=load_dispatch(directory,request,as_of=now_utc())
        if (ticket['published_at_utc']!=state.get('request_prepared_at_utc')
                or (stage is None and fingerprint!=page_command_fingerprint(request,expected))
                or type(page) is not int or not 1<=page<=len(pages)):
            raise ContractError('NATIVE_HANDOFF_UNATTESTED')
        if (not 0<=(utc(now_utc())-utc(request['as_of_utc'])).total_seconds()<FRESH_SECONDS
                or time.monotonic()>=state.get('request_expires_monotonic',float('inf'))):
            raise ContractError('NATIVE_REQUEST_STALE')
        return pages[page-1]


def status(key,include_review=False,*,_allow_compact_dispatch=True):
    folder=_job(key)
    confirmed_result={}
    from contextlib import ExitStack
    with ExitStack() as locks:
        try:
            locks.enter_context(_file_guard(folder/'state.lock', deadline=time.monotonic()+1,
                                           timeout_error='RUNNER_ALREADY_ACTIVE'))
        except ContractError as error:
            if str(error) != 'RUNNER_ALREADY_ACTIVE' or not (folder/'state.json').is_file():
                raise
            snapshot = _read(folder/'state.json')
            if snapshot.get('review_transport') != COMPACT_PAGES or snapshot.get('state') != 'REVIEW_READY':
                raise
            # State is atomically replaced. Observation is safe without the
            # writer lock. Only the locked path can issue a dispatch ticket.
            return {'job_id':key, 'state':snapshot['state'], 'review_transport':COMPACT_PAGES,
                    'submission_permitted':False, 'reason':'NATIVE_DISPATCH_STATUS_BUSY',
                    'trade_authorization':False}
        try:data=_read(folder/'state.json')
        except FileNotFoundError:
            reservation=_read(BASE/'active.json');initial=reservation.get('initial_state',{})
            if (reservation.get('job_id')!=key or initial.get('job_id')!=key or
                    initial.get('native_identity',{}).get('turn_ref')!=reservation.get('turn_ref')):
                raise ContractError('RUNNER_STATE_INVALID') from None
            _write(folder/'state.json',initial)
            data=_transition_locked(folder,'INTERRUPTED',reason='RUNNER_START_PUBLICATION_INTERRUPTED; NO_AUTOMATIC_LIVE_REPLAY')
        if data['state'] not in FINAL:
            process=folder/'process.json'
            if process.exists() and not _process_alive(_read(process)):
                data=_transition_locked(folder,'INTERRUPTED',reason='RUNNER_PROCESS_ENDED; NO_AUTOMATIC_LIVE_REPLAY')
            elif not process.exists() and (utc(now_utc())-utc(data['created_at_utc'])).total_seconds()>30:
                data=_transition_locked(folder,'INTERRUPTED',reason='RUNNER_PROCESS_NOT_PUBLISHED; NO_AUTOMATIC_LIVE_REPLAY')
        if data.get('review_transport')==CONFIRMED_PAGES:
            # A second snapshot could pair a stale REVIEW_READY status with no
            # preview after the worker has advanced to a different phase.
            _confirmed_status(folder,data,confirmed_result,include_review)
        elif data.get('review_transport')==COMPACT_PAGES and _allow_compact_dispatch:
            _compact_status(folder,data,confirmed_result)
    if 'begin_frame' in confirmed_result:return confirmed_result
    delivery_error=None
    if data['state'] in {'COMPLETED','PARTIAL'} and data.get('artifact'):
        try:
            from .native_runtime import delivery_proof
            receipt=delivery_proof(data,load_private(PRIVATE))
            if receipt:data=_transition(folder,'FINAL_DELIVERED',nonblocking=True,delivery_receipt=receipt)
        except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
            from .native_app import failure
            delivery_error=failure(error,'FINAL_DELIVERY_OBSERVATION')
    result={k:data[k] for k in ('schema_version','job_id','state','created_at_utc','updated_at_utc','commit',
        'stage','stage_seconds','reason','native_status','native_collector','artifact','live_acceptance','trade_authorization',
        'delivery_receipt','lifecycle','material_sha256','batch_index','batch_count','first_error','observed_model_attempts',
        'verified_model_requests','model_execution_observed',
        'native_task_state','native_task_observation','transport_model_attempts','review_transport','ai_stage',
        'submission_state','submission_attempts','attempted_at_utc','responded_at_utc','submission_error',
        'clock_diagnostic','submission_observation_status','delivery_observation_status') if k in data}
    if data['state']=='REVIEW_FAILED':
        result['artifact_status']='PENDING_RECONCILIATION_AND_EXPORT'
        result['next_action']=('Continue polling until the worker reaches a terminal state. '
            'Attach the returned artifact if present and report the native review failure.')
    if delivery_error:result['delivery_observation_error']=delivery_error
    from .native_identity import safe_diagnostic
    diagnostic=safe_diagnostic(data.get('native_diagnostic'))
    if diagnostic:result['native_diagnostic']=diagnostic
    if data.get('review_transport') in {CONFIRMED_PAGES,COMPACT_PAGES}:
        if data['state'] not in FINAL:
            result.pop('lifecycle',None)
        result.update(confirmed_result)
    elif data.get('review_transport') in {'PAGED_V2','INLINE_AI_CORE_V1'}:
        # The main chat must see the current state even when earlier batches
        # have accumulated more history than the status console can return.
        if data['state'] not in FINAL:result.pop('lifecycle',None)
        _paged_status(folder,data,result,include_review)
    elif data['state'] not in FINAL:
        material=data.get('material_sha256')
        if material and re.fullmatch('[0-9a-f]{64}',material):
            task=folder/'review'/(material+'.review-task.json')
            ready=[task] if task.is_file() and data['state'] in {'REVIEW_READY','REVIEW_RUNNING'} else []
        else:ready=list((folder/'review').glob('*.review-task.json'))
        if len(ready)>1:raise ContractError('RUNNER_REVIEW_COLLISION')
        if ready:
            args=_read(ready[0]);result['state']='REVIEW_READY'
            if (set(args)!={'title','brief'} or args['title']!='OPENBOT-RESEARCH-'+ready[0].name.split('.')[0]
                    or not isinstance(args['brief'],str) or len(args['brief'])>100000):
                raise ContractError('NATIVE_HANDOFF_UNATTESTED')
            try:
                private=load_private(PRIVATE)
                assert_parent(data['native_identity'],private,require_configured_model=True)
                from .native_app import review_count
                observed=review_count({'native_identity':data['native_identity'],
                    'material_sha256':ready[0].name.split('.')[0]},private,details=True)
                count=observed['count'];result['native_task_state']=observed['task_state']
                result['native_task_observation']=observed
                if count>1:
                    result.update(state='REVIEW_FAILED',reason='NATIVE_HANDOFF_UNATTESTED')
                elif count:result['state']='REVIEW_RUNNING'
            except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
                from .native_app import failure
                result['review_observation_error']=failure(error,'DISPATCH_OBSERVATION')
                # Publication remains usable during a receipt-reader outage.
                fault=result['review_observation_error']
                if fault['code'] in {'NATIVE_STORAGE_UNAVAILABLE','NATIVE_STORAGE_TIMED_OUT',
                        'NATIVE_STORAGE_LOCKED','NATIVE_READER_PROCESS_UNAVAILABLE'}:
                    result['state']=data['state'] if data['state']=='REVIEW_RUNNING' else 'REVIEW_READY'
                else:result.update(state='REVIEW_FAILED',reason=fault['code'])
            if result['state']=='REVIEW_READY':
                # Atomic one-shot dispatch reservation. A second status caller
                # cannot receive another submission ticket while app storage is
                # catching up. Lost callers time out; never auto-resubmit.
                lease=ready[0].with_name(ready[0].name.replace('.review-task.json','.dispatch.json'))
                if lease.exists():
                    result['state']='REVIEW_DISPATCH_RESERVED'
                    result['dispatch_receipt']=_read(lease)
                elif include_review:
                    receipt={'material_sha256':ready[0].name.split('.')[0],
                        'arguments_sha256':digest(encode(args).encode()),'reserved_at_utc':now_utc(),
                        'submission_policy':'EXACTLY_ONE_TICKET; NEVER_AUTOMATICALLY_RESUBMIT'}
                    try:
                        with lease.open('x',encoding='utf-8') as stream:
                            stream.write(encode(receipt));stream.flush();os.fsync(stream.fileno())
                    except FileExistsError:result['state']='REVIEW_DISPATCH_RESERVED'
                    else:
                        result['start_task_arguments']=args;result['dispatch_receipt']=receipt

    if data['state'] in {'COMPLETED','PARTIAL','FINAL_DELIVERED'} and (folder/'report.json').is_file():
        from .discovery import research_summary,coverage_summary,watch_summary
        report=json.loads((folder/'report.json').read_text(encoding='utf-8'))
        native=report.get('consultant',{})
        scanned=report.get('market_scan_started',True)
        result.update(results=research_summary(report) if scanned else (
                'Native polling integration test only; zero market requests.' if report.get('poll_test') else
                'Archived native smoke only. No current-market candidate conclusion.' if report.get('smoke_result')
                else 'Market scan not started: native transport preflight failed. No current-market candidate conclusion.'),
            coverage=coverage_summary(report) if scanned else 'NOT_SCANNED',
            watches=watch_summary(report) if scanned else 'NOT_REFRESHED; PREVIOUS_LEDGER_UNCHANGED',
            costs=report.get('costs'),native_review={'status':native.get('status'),'accepted':native.get('accepted'),
                'verified_model_requests':native.get('verified_model_requests',native.get('observed_model_attempts')),
                'model_execution_observed':native.get('model_execution_observed',False),
                'model_requests_total':native.get('model_requests_total'),
                'unverified_dispatch_tickets':native.get('unverified_dispatch_tickets'),
                'invalid_reply_batches':native.get('invalid_reply_batches'),
                'unreviewed_cards':len(native['not_reviewed']) if 'not_reviewed' in native else None,
                'reply':native.get('reply'),'decision_delta':report.get('native_control_comparison')},
            ai_research={name:value for name,value in report.get('ai_research',{}).items()
                if name in {'state','current_market_interpretation','model_tasks','provider_attempts'}},

            native_transport_preflight=report.get('native_transport_preflight'),
            **({'smoke_result':report['smoke_result']} if 'smoke_result' in report else {}),
            **({'poll_test':report['poll_test']} if 'poll_test' in report else {}))
        if 'smoke_result' in result and data['state']=='FINAL_DELIVERED' and data.get('delivery_receipt'):
            result['smoke_result']={**result['smoke_result'],'final_delivery':'VERIFIED_PROVIDER_RECEIPT'}
    return result


def watch_delivery(key,*,wait_seconds=600):
    """Bounded receipt observation after export; no task/model/scan submission."""
    if type(wait_seconds) is not int or not 0<=wait_seconds<=600:raise ContractError('RUNNER_WAIT_INVALID')
    deadline=time.monotonic()+wait_seconds
    while True:
        result=status(key)
        if result['state']=='FINAL_DELIVERED' or result['state'] not in {'COMPLETED','PARTIAL'}:return result
        if time.monotonic()>=deadline:
            _transition(_job(key),result['state'],nonblocking=True,
                delivery_observation_status='FINAL_DELIVERY_NOT_OBSERVED_WITHIN_BOUND')
            return status(key)
        time.sleep(min(5,max(0,deadline-time.monotonic())))


def replay_native(key):
    """Reaudit a finished saved job without creating a task or changing its files."""
    from .agent_review import _material
    from .native_app import failure
    from .native_runtime import collect,delivery_proof
    from .diagnostic_export import verify_zip
    folder=_job(key)
    state=_read(folder/'state.json')
    if state.get('state') not in FINAL:
        raise ContractError('NATIVE_REVIEW_INCOMPLETE')
    review=folder/'review'
    paths=sorted(review.glob('*.request.json'))
    config=load_private(PRIVATE)
    entries=[]
    for path in paths:
        request=_read(path)
        material=request.get('material_sha256')
        if path.name!=str(material)+'.request.json' or digest(encode(_material(request)).encode())!=material:
            raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
        moments=[e['at_utc'] for e in state.get('lifecycle',())
            if e.get('material_sha256')==material and e.get('state') in {'REVIEW_FAILED','REVIEW_VERIFIED',
                'REVIEW_REJECTED','REVIEW_TIMED_OUT','NATIVE_EXECUTION_VERIFIED'}]
        if not moments:
            entries.append({'material_sha256':material,'status':'NO_TERMINAL_REVIEW_TIME'})
            continue
        try:
            result=collect(request,config,as_of=moments[-1],directory=review,require_configured_model=False)
            if result is None:entry={'status':'NO_COMPLETED_CHILD_RECEIPT'}
            else:
                _,audit=result
                entry={'status':'VERIFIED_RECEIPT','verified_evidence_pages':audit.get('verified_evidence_pages'),
                    'reply_validation_status':audit['reply_validation_status'],'validated_rows':audit['validated_rows']}
                if audit.get('parent_delivery'):
                    entry.update(parent_delivery=audit['parent_delivery'],
                        arguments_sha256=audit['arguments_sha256'],packet_sha256=audit['packet_sha256'])
        except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
            entry={'status':'REJECTED','error':failure(error,'HISTORICAL_RECEIPT')}
        entries.append({'material_sha256':material,'ai_stage':request.get('stage'),**entry})
    artifact=state.get('artifact',{})
    artifact_result={'status':'ABSENT'}
    if artifact.get('sha256'):
        archive=under_work(folder/(key+'.zip'))
        raw=archive.read_bytes()
        if digest(raw)!=artifact['sha256']:raise ContractError('NATIVE_REPLY_PROVENANCE')
        verify_zip(raw)
        report_path=under_work(folder/'report.json')
        if not report_path.is_file() or report_path.stat().st_size>100*1024*1024:
            raise ContractError('NATIVE_REPLY_PROVENANCE')
        report=json.loads(report_path.read_bytes())
        with zipfile.ZipFile(io.BytesIO(raw)) as saved:
            if json.loads(saved.read('report.json'))!=report or report.get('job_id')!=key:
                raise ContractError('NATIVE_REPLY_PROVENANCE')
        comparison=report.get('native_control_comparison') or {}
        artifact_result={'status':'VERIFIED_SAVED_ARCHIVE_AND_REPORT','sha256':artifact['sha256'],
            'saved_reconciliation':{'accepted_current_advice':comparison.get('accepted_current_advice'),
                'hard_gates_changed':comparison.get('hard_gates_changed'),
                'scope':'HISTORICAL_REPORT_ONLY'}}
        if report.get('ai_research'):
            artifact_result['saved_ai_reconciliation']={'state':report['ai_research']['state'],
                'decisions':report['ai_research'].get('reconciliation',[])}
        try:
            proof=delivery_proof(state,config)
            artifact_result['delivery']='VERIFIED' if proof else 'NOT_OBSERVED'
        except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
            artifact_result['delivery_error']=failure(error,'HISTORICAL_DELIVERY')
    return {'mode':'HISTORICAL_READ_ONLY','job_id':key,'reviews':entries,'artifact':artifact_result,
        'market_requests':0,'model_requests':0,'trade_authorization':False}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['start','status','_worker','preflight','provider-status','review-page','replay-native','reserve-review',
        'file-start','file-status','file-submit','_file_start','_file_worker','_file_supervisor'])
    parser.add_argument('--request-id');parser.add_argument('--job-id');parser.add_argument('--include-review',action='store_true')
    parser.add_argument('--material');parser.add_argument('--packet-sha256');parser.add_argument('--page',type=int)
    parser.add_argument('--stage');parser.add_argument('--payload');parser.add_argument('--batch-index',type=int,default=1)
    parser.add_argument('--confirm');parser.add_argument('--end-frame')
    parser.add_argument('--configured-provider');parser.add_argument('--configured-model')
    parser.add_argument('--started-monotonic',type=float)
    args=parser.parse_args()
    try:
        if args.action=='review-page':
            sys.stdout.buffer.write(review_page(args.job_id,args.material,args.packet_sha256,args.page,
                stage=args.stage,batch_index=args.batch_index).encode('utf-8'))
            return 0
        if args.action=='provider-status':
            from .native_identity import configured_capability
            result=configured_capability(load_private(PRIVATE))
        elif args.action=='preflight':
            from .native_runtime import integration_preflight
            config=load_private(PRIVATE)
            from .settings import validate_config,load_config
            validate_config(load_config())
            result={**integration_preflight(config,as_of=now_utc()),'live_calls':0,
                'live_acceptance':'PARTIAL; AUTHENTIC_MODEL_EXECUTION_NOT_YET_VERIFIED'}
        elif args.action=='replay-native':result=replay_native(args.job_id)
        elif args.action=='file-start':
            result=bounded_file_start(args.configured_provider,args.configured_model,args.request_id,
                started=_MODULE_STARTED_MONOTONIC)
        elif args.action=='_file_start':
            if args.started_monotonic is None:raise ContractError('RUNNER_MONOTONIC_CLOCK_CHANGED')
            result=start_file(args.configured_provider,args.configured_model,args.request_id,
                started_monotonic=args.started_monotonic, research_loop=True)
        elif args.action=='file-status':result=file_status(args.job_id)
        elif args.action=='file-submit':
            payload=None
            if args.payload is not None:
                from .agent_review import parse_reply
                from .research_loop import PACKET_BYTES
                if args.payload=='-':
                    raw=sys.stdin.buffer.read(PACKET_BYTES+1)
                else:
                    with under_work(Path(args.payload)).open('rb') as stream:
                        raw=stream.read(PACKET_BYTES+1)
                payload=parse_reply(raw.decode('utf-8-sig'),max_bytes=PACKET_BYTES)
            result=submit_file(args.job_id,args.stage,payload=payload)
        elif args.action=='_file_worker':result=run_file_job(args.job_id)
        elif args.action=='_file_supervisor':
            supervise_file_job(args.job_id)
            return 0
        elif args.action=='start':result=start(args.request_id)
        elif args.action=='status':result=status(args.job_id,args.include_review)
        elif args.action=='reserve-review':result=reserve_review(args.job_id,args.material,args.confirm,args.end_frame)
        else:
            result=run_job(args.job_id)
            if result['state'] in {'COMPLETED','PARTIAL'}:result=watch_delivery(args.job_id)
        print(encode(result,compact='begin_frame' in result));return 0
    except (ContractError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
        code=str(error) if isinstance(error,ContractError) else 'RUNNER_PRIVATE_DEPENDENCY_UNAVAILABLE'
        print(encode({'state':'REJECTED','reason':code,'trade_authorization':False}));return 2


if __name__=='__main__':raise SystemExit(main())
