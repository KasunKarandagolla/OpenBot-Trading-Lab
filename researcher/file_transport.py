"""File exchange for one research worker and its main agent.

This is application-level coordination, not an OS authorization boundary or
an attestation of model authorship.  Only the fixed stage paths are used.

Execution timing is monotonic and submission evidence is the complete draft
digest observed inside the stage window.  UTC fields remain the communication
and market-chronology record; they are not used to end a valid wait after a
wall-clock adjustment.
"""
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from hashlib import sha256

from .contracts import ContractError, digest, encode
from .agent_review import parse_reply
from .research_loop import PACKET_BYTES, bind_research_payload, interaction_stage
from .native_identity import under_work

STAGES = ('DISCOVERY', 'SHORTLIST', 'REVALIDATION')
MAX_REPLY = 32768
# The analysis deadline is authoritative.  A complete draft written before it
# may still be accepted for a short, bounded period while its submit command
# starts or while the worker observes the accepted record.
ACCEPTANCE_GRACE_SECONDS = 15
# Do not validate a draft at the exact deadline while a slow writer may still
# be closing it.  The wait remains bounded by the acceptance grace.
DRAFT_SETTLE_SECONDS = 1
SUBMISSION = 'submission.json'
# These bases identify a complete draft whose timely presence was established
# by a monotonic observation rather than a filesystem timestamp.
WORKER_OBSERVATION = 'WORKER_OBSERVATION_BEFORE_MONOTONIC_DEADLINE'
SUBMIT_WINDOW = 'SUBMIT_COMMAND_BEFORE_MONOTONIC_DEADLINE'
MONOTONIC_BASES = frozenset({WORKER_OBSERVATION, SUBMIT_WINDOW})
TIMING_DOMAIN = 'HOST_MONOTONIC_SAME_BOOT_V1'


def _boot_id():
    try:
        return (Path('/proc/sys/kernel/random/boot_id')
                .read_text(encoding='ascii').strip() or None)
    except OSError:
        return None


BOOT_ID = _boot_id()


def _folder(directory, stage):
    if stage not in STAGES and not interaction_stage(stage):
        raise ContractError('FILE_STAGE_INVALID')
    root = under_work(Path(directory))
    return under_work(root / stage.lower())


@contextmanager
def _guard(folder, *, deadline=None):
    import fcntl
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / '.lock').open('ab') as stream:
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | (fcntl.LOCK_NB if deadline is not None else 0))
                break
            except BlockingIOError:
                remaining=deadline-time.monotonic()
                if remaining<=0:raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT') from None
                time.sleep(min(0.05,remaining))
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _read(path, limit):
    path = under_work(path)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, 'rb') as stream:
            data = stream.read(limit + 1)
    except OSError:
        raise ContractError('FILE_STAGE_INPUT_UNAVAILABLE') from None
    if len(data) > limit:
        raise ContractError('FILE_STAGE_INPUT_SIZE')
    return data


def _publish(path, raw):
    """Publish complete bytes without replacing an existing stage file."""
    path = under_work(path)
    temporary = path.with_name('.' + path.name + '-' + uuid.uuid4().hex)
    try:
        with temporary.open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise ContractError('FILE_STAGE_ALREADY_PUBLISHED') from None
    finally:
        temporary.unlink(missing_ok=True)


def _replace(path, raw):
    """Replace a mutable status file atomically."""
    path = under_work(path)
    temporary = path.with_name('.' + path.name + '-' + uuid.uuid4().hex)
    try:
        with temporary.open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _submission(folder, stage, state, *, diagnostic=None, **fields):
    record = {'schema_version': 'openbot.file-submission.v1', 'stage': stage,
              'state': state, 'at_unix': time.time(), **fields}
    if diagnostic is not None:
        record['diagnostic'] = diagnostic
    _replace(folder / SUBMISSION, (encode(record, compact=True) + '\n').encode())
    return record


def _accept_until(ready):
    value = ready.get('accept_until_unix', ready.get('deadline_unix'))
    return value if isinstance(value, (int, float)) else 0


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _timing(ready, *, wall, monotonic):
    """Resolve the authoritative stage window.

    New records carry a same-boot monotonic deadline.  Records written before
    this correction have only wall metadata; they retain a conservative wall
    fallback so historical stage files stay readable.
    """
    published = ready.get('published_monotonic')
    deadline = ready.get('deadline_monotonic')
    accept = ready.get('accept_until_monotonic')
    boot = ready.get('monotonic_boot_id')
    window = ready.get('stage_window_seconds')
    domain_ok = boot is None or BOOT_ID is None or boot == BOOT_ID
    if (_number(published) and _number(deadline) and _number(accept)
            and domain_ok):
        if _number(window):
            # A corrupt or foreign record must not stretch the configured
            # window.  This is a structural guard, not a wall-clock tolerance.
            if (deadline - monotonic > window + 1
                    or accept - deadline > ACCEPTANCE_GRACE_SECONDS + 1):
                return {'basis': 'WALL_UNCERTAIN',
                        'detail': 'MONOTONIC_WINDOW_INCONSISTENT',
                        'deadline_monotonic': deadline,
                        'accept_until_monotonic': accept,
                        'published_monotonic': published,
                        'monotonic_boot_id': boot, 'window': window}
        if accept < deadline:
            return {'basis': 'WALL_UNCERTAIN',
                    'detail': 'MONOTONIC_ACCEPTANCE_INCONSISTENT',
                    'deadline_monotonic': deadline,
                    'accept_until_monotonic': accept,
                    'published_monotonic': published,
                    'monotonic_boot_id': boot, 'window': window}
        return {'basis': 'MONOTONIC', 'deadline_monotonic': deadline,
                'accept_until_monotonic': accept,
                'published_monotonic': published,
                'monotonic_boot_id': boot, 'window': window}
    deadline_wall = ready.get('deadline_unix')
    accept_wall = _accept_until(ready)
    published_wall = ready.get('published_at_unix')
    if not (_number(deadline_wall) and _number(accept_wall)):
        return {'basis': 'INVALID', 'detail': 'MISSING_DEADLINE'}
    span = window if _number(window) and window > 0 else max(0, deadline_wall - wall)
    remaining = deadline_wall - wall
    if remaining > span + 1:
        return {'basis': 'WALL_UNCERTAIN', 'detail': 'WALL_BEFORE_PUBLICATION',
                'deadline_monotonic': monotonic + max(0, remaining),
                'accept_until_monotonic': monotonic + max(0, accept_wall - wall),
                'monotonic_boot_id': None, 'window': window,
                'published_at_unix': published_wall, 'deadline_unix': deadline_wall}
    remaining = max(0, remaining)
    accept_remaining = max(remaining, max(0, accept_wall - wall))
    return {'basis': 'WALL_FALLBACK',
            'deadline_monotonic': monotonic + remaining,
            'accept_until_monotonic': monotonic + accept_remaining,
            'monotonic_boot_id': None, 'window': window,
            'published_at_unix': published_wall, 'deadline_unix': deadline_wall}


def timing(ready):
    """Return this host's authoritative view of a published stage window.

    The runner uses this for status without reimplementing the wall versus
    monotonic policy.  Legacy records still resolve to ``WALL_FALLBACK``.
    """
    return _timing(ready, wall=time.time(), monotonic=time.monotonic())


def _diagnostic(timing, *, started_wall, started_monotonic, now_wall,
                now_monotonic, ready, draft_mtime=None, timely=None,
                current_sha=None, detail=None):
    wall_elapsed = now_wall - started_wall
    monotonic_elapsed = now_monotonic - started_monotonic
    value = {
        'timing_basis': timing.get('basis'),
        'started_wall_unix': started_wall,
        'started_monotonic': started_monotonic,
        'now_wall_unix': now_wall,
        'now_monotonic': now_monotonic,
        'wall_elapsed_seconds': wall_elapsed,
        'monotonic_elapsed_seconds': monotonic_elapsed,
        'wall_adjustment_seconds': wall_elapsed - monotonic_elapsed,
        'published_at_unix': ready.get('published_at_unix'),
        'deadline_unix': ready.get('deadline_unix'),
        'deadline_monotonic': timing.get('deadline_monotonic'),
        'accept_until_unix': ready.get('accept_until_unix'),
        'accept_until_monotonic': timing.get('accept_until_monotonic'),
        'draft_mtime_unix': draft_mtime,
        'timely_draft_sha256': timely.get('draft_sha256') if timely else None,
        'current_draft_sha256': current_sha,
    }
    if timing.get('detail'):
        value['timing_detail'] = timing['detail']
    if detail:
        value['detail'] = detail
    return value


def _draft_bytes(folder, limit=MAX_REPLY):
    path = folder / 'draft.json'
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None, None
    try:
        return _read(path, limit), mtime
    except ContractError:
        return None, mtime


def _complete_sha(raw, limit=MAX_REPLY):
    try:
        parse_reply(raw.decode('utf-8'), max_bytes=limit)
    except (UnicodeDecodeError, ContractError):
        return None
    return digest(raw)


def _timeliness(basis, stage, raw, timing, *, observed_wall,
                observed_monotonic):
    return {'basis': basis, 'stage': stage, 'draft_sha256': digest(raw),
            'observed_unix': observed_wall,
            'observed_monotonic': observed_monotonic,
            'published_monotonic': timing.get('published_monotonic'),
            'deadline_monotonic': timing['deadline_monotonic'],
            'monotonic_boot_id': BOOT_ID}


def _file_checksum(path):
    checksum = sha256()
    with under_work(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            checksum.update(chunk)
    return checksum.hexdigest()


def overview_paths(folder, request):
    """Resolve and verify the immutable companion files for this request."""
    reference=request.get('overview')
    if (not isinstance(reference,dict)
            or set(reference)!={'evidence_revision','overview_sha256','comparison_sha256'}):
        raise ContractError('RUNNER_OVERVIEW_INTEGRITY')
    paths={'overview':folder/'overview.json','comparison':folder/'observations.csv'}
    for name,path in paths.items():
        if under_work(path)!=path or _file_checksum(path)!=reference[name+'_sha256']:
            raise ContractError('RUNNER_OVERVIEW_INTEGRITY')
    overview=json.loads(_read(paths['overview'],PACKET_BYTES))
    if (overview.get('evidence_revision')!=reference['evidence_revision']
            or overview.get('run_id')!=request['run_id'] or overview.get('trade_authorization') is not False):
        raise ContractError('RUNNER_OVERVIEW_INTEGRITY')
    return paths


def _stage_inputs(folder, stage, *, read_draft=True):
    """Read and bind the immutable packet and the current draft."""
    try:
        ready = json.loads(_read(folder / 'ready.json', 8192))
        request_bytes = _read(folder / 'request.json', 2 * 1024 * 1024)
        evidence = _read(folder / 'evidence.txt', 2 * 1024 * 1024)
        raw = (_read(folder / 'draft.json', PACKET_BYTES if interaction_stage(stage) else MAX_REPLY)
               if read_draft else None)
        request = json.loads(request_bytes)
    except (ValueError, UnicodeDecodeError):
        raise ContractError('FILE_STAGE_INPUT_INVALID') from None
    if (not isinstance(ready, dict) or not isinstance(request, dict) or
            ready.get('stage') != stage or request.get('stage') != stage or
            ready.get('material_sha256') != request.get('material_sha256') or
            ready.get('request_sha256') != digest(request_bytes) or
            ready.get('evidence_sha256') != digest(evidence)):
        raise ContractError('FILE_STAGE_INTEGRITY')
    if interaction_stage(stage) and (
            not BOOT_ID or ready.get('monotonic_boot_id') != BOOT_ID
            or ready.get('timing_domain') != TIMING_DOMAIN
            or not _number(ready.get('published_monotonic'))
            or not _number(ready.get('deadline_monotonic'))):
        raise ContractError('FILE_STAGE_CLOCK_UNCERTAINTY')
    return ready, request_bytes, evidence, raw, request


def _validated_reply(folder, stage, text, request):
    from .ai_core import validate
    reply = parse_reply(text, max_bytes=PACKET_BYTES if interaction_stage(stage) else MAX_REPLY)
    if interaction_stage(stage) and 'overview' in request:
        overview_paths(folder.parent.parent,request)
        if isinstance(reply,dict) and 'schema_version' not in reply:
            reply=bind_research_payload(reply,request)
    return validate(reply,request)


def _accept_locked(folder, stage, ready, request, raw, draft_mtime, *,
                   accepted_by, timeliness=None, absolute_deadline=None):
    """Validate once and publish the single accepted reply."""
    try:
        text = raw.decode('utf-8')
        checked = _validated_reply(folder,stage,text,request)
    except UnicodeDecodeError:
        raise ContractError('AGENT_REPLY_JSON') from None
    if stage == 'DISCOVERY' and checked['rejected_rows'] and not checked['accepted_rows']:
        raise ContractError('NO_VALID_DISCOVERY_HYPOTHESES')
    accepted_unix = time.time()
    if timeliness is None:
        # Historical records only.  New records always carry monotonic
        # evidence, so a wall step or an untrustworthy mtime cannot end them.
        if accepted_unix > _accept_until(ready) or draft_mtime > ready['deadline_unix']:
            raise ContractError('FILE_STAGE_TIMEOUT')
    else:
        if (timeliness.get('basis') not in MONOTONIC_BASES
                or timeliness.get('stage') != stage
                or timeliness.get('draft_sha256') != digest(raw)
                or not _number(timeliness.get('observed_monotonic'))
                or not _number(timeliness.get('deadline_monotonic'))
                or timeliness['observed_monotonic'] > timeliness['deadline_monotonic']
                or timeliness.get('monotonic_boot_id') not in (None, BOOT_ID)):
            raise ContractError('FILE_STAGE_TIMING_EVIDENCE')
        if (_number(ready.get('deadline_monotonic'))
                and timeliness['deadline_monotonic'] != ready['deadline_monotonic']):
            raise ContractError('FILE_STAGE_TIMING_EVIDENCE')
        if (_number(ready.get('published_monotonic'))
                and timeliness.get('published_monotonic') != ready['published_monotonic']):
            raise ContractError('FILE_STAGE_TIMING_EVIDENCE')
    accepted_record = {'stage': stage, 'material_sha256': request['material_sha256'],
        'reply': text, 'reply_sha256': digest(raw), 'accepted_unix': accepted_unix,
        'draft_mtime_unix': draft_mtime, 'deadline_unix': ready['deadline_unix'],
        'accepted_by': accepted_by,
        'request_sha256': ready['request_sha256'], 'evidence_sha256': ready['evidence_sha256'],
        'timeliness': timeliness or {'basis': 'LEGACY_WALL_MTIME'}}
    if absolute_deadline is not None and time.monotonic()>=absolute_deadline:
        raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
    _publish(folder / 'accepted.json', (encode(accepted_record, compact=True) + '\n').encode())
    _submission(folder, stage, 'ACCEPTED')
    return {'stage': stage, 'status': 'ACCEPTED', 'sha256': digest(raw),
            'provenance': ready['provenance']}


def publish(directory, request, evidence, wait_seconds):
    stage = request['stage']
    folder = _folder(directory, stage)
    if type(wait_seconds) is not int or wait_seconds <= 0:
        raise ContractError('FILE_STAGE_TIMEOUT')
    with _guard(folder):
        if stage == 'SHORTLIST' and not (_folder(directory, 'DISCOVERY') / 'accepted.json').is_file():
            raise ContractError('FILE_STAGE_ORDER')
        if stage == 'REVALIDATION' and not (_folder(directory, 'SHORTLIST') / 'accepted.json').is_file():
            raise ContractError('FILE_STAGE_ORDER')
        request_bytes = (encode(request, compact=True) + '\n').encode()
        evidence_bytes = evidence.encode('utf-8')
        published_at = time.time()
        published_monotonic = time.monotonic()
        deadline = published_at + wait_seconds
        deadline_monotonic = published_monotonic + wait_seconds
        ready = {'schema_version': 'openbot.file-exchange.v1', 'stage': stage,
                 'material_sha256': request['material_sha256'],
                 'request_sha256': digest(request_bytes), 'evidence_sha256': digest(evidence_bytes),
                 'published_at_unix': published_at, 'stage_window_seconds': wait_seconds,
                 'deadline_unix': deadline,
                 'published_monotonic': published_monotonic,
                 'deadline_monotonic': deadline_monotonic,
                 'submit_before_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(deadline)),
                 'accept_until_unix': deadline + ACCEPTANCE_GRACE_SECONDS,
                 'accept_until_monotonic': deadline_monotonic + ACCEPTANCE_GRACE_SECONDS,
                 'accept_until_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ',
                     time.gmtime(deadline + ACCEPTANCE_GRACE_SECONDS)),
                 'submission_grace_seconds': ACCEPTANCE_GRACE_SECONDS,
                 'timing_domain': TIMING_DOMAIN,
                 'monotonic_boot_id': BOOT_ID,
                 'trade_authorization': False,
                 'provenance': 'FILE_SUBMISSION; MODEL_AUTHORSHIP_NOT_INDEPENDENTLY_VERIFIED'}
        _publish(folder / 'request.json', request_bytes)
        _publish(folder / 'evidence.txt', evidence_bytes)
        _publish(folder / 'ready.json', (encode(ready, compact=True) + '\n').encode())
        _submission(folder, stage, 'WAITING')
    return ready


def submit(directory, stage, *, absolute_deadline=None, payload=None):
    """Validate a fixed draft and atomically accept at most one reply."""
    folder = _folder(directory, stage)
    with _guard(folder,deadline=absolute_deadline):
        if absolute_deadline is not None and time.monotonic()>=absolute_deadline:
            raise ContractError('RUN_ABSOLUTE_RUNTIME_LIMIT')
        try:
            ready, request_bytes, evidence, raw, request = _stage_inputs(folder, stage, read_draft=payload is None)
        except ContractError as error:
            _submission(folder, stage, 'REJECTED', reason=str(error))
            raise
        if payload is not None:
            if stage!=request.get('request_id'):
                raise ContractError('RESEARCH_REPLY_BINDING')
            overview_paths(folder.parent.parent,request)
            # The caller already named this exact stage in the command.
            if 'request_id' not in payload:
                payload = {**payload, 'request_id':stage}
            bind_research_payload(payload,request)
            raw=(encode(payload,compact=True)+chr(10)).encode('utf-8')
            if len(raw)>PACKET_BYTES:
                raise ContractError('AGENT_REPLY_CAPACITY')
        accepted = folder / 'accepted.json'
        if accepted.exists():
            prior = json.loads(_read(accepted, 6 * PACKET_BYTES + 8192 if interaction_stage(stage) else 2 * MAX_REPLY + 8192))
            if interaction_stage(stage):
                _verify_accepted(folder, stage, ready, request, evidence, request_bytes)
            try:
                prior_reply = prior.get('reply')
            except AttributeError:
                raise ContractError('FILE_STAGE_INTEGRITY') from None
            if prior_reply != raw.decode('utf-8') or prior.get('reply_sha256') != digest(raw):
                raise ContractError('FILE_SUBMISSION_CONFLICT')
            return {'stage': stage, 'status': 'ALREADY_ACCEPTED', 'sha256': digest(raw)}
        wall = time.time()
        monotonic = time.monotonic()
        timing = _timing(ready, wall=wall, monotonic=monotonic)
        if payload is not None:
            if timing['basis'] != 'MONOTONIC':
                raise ContractError('FILE_STAGE_CLOCK_UNCERTAINTY')
            if monotonic >= timing['deadline_monotonic']:
                raise ContractError('FILE_STAGE_TIMEOUT')
            _publish(folder / 'draft.json', raw)
            wall, monotonic = time.time(), time.monotonic()
        draft_mtime = (folder / 'draft.json').stat().st_mtime
        _submission(folder, stage, 'SUBMITTED')
        try:
            if timing['basis'] == 'MONOTONIC':
                if monotonic <= timing['deadline_monotonic']:
                    timeliness = _timeliness(SUBMIT_WINDOW, stage, raw, timing,
                                             observed_wall=wall,
                                             observed_monotonic=monotonic)
                elif monotonic <= timing['accept_until_monotonic']:
                    # A delayed submit command cannot prove the draft was
                    # complete before the deadline.  Leave SUBMITTED so the
                    # worker can accept the exact digest it observed.
                    raise ContractError('FILE_STAGE_TIMEOUT')
                else:
                    raise ContractError('FILE_STAGE_TIMEOUT')
            elif timing['basis'] == 'WALL_FALLBACK':
                if wall > _accept_until(ready) or draft_mtime > ready['deadline_unix']:
                    raise ContractError('FILE_STAGE_TIMEOUT')
                timeliness = None
            else:
                raise ContractError('FILE_STAGE_CLOCK_UNCERTAINTY')
            return _accept_locked(folder, stage, ready, request, raw, draft_mtime,
                                  accepted_by='submit', timeliness=timeliness,absolute_deadline=absolute_deadline)
        except ContractError as error:
            # A delayed submit must not poison a draft the worker observed as
            # timely.  Only a provable timeout or a validation error is final.
            if (str(error) == 'FILE_STAGE_TIMEOUT'
                    and timing['basis'] == 'MONOTONIC'
                    and monotonic <= timing['accept_until_monotonic']):
                raise
            if (str(error) != 'FILE_STAGE_TIMEOUT'
                    or timing['basis'] == 'MONOTONIC'
                    or draft_mtime > ready['deadline_unix']):
                diagnostic = _diagnostic(
                    timing, started_wall=wall, started_monotonic=monotonic,
                    now_wall=time.time(), now_monotonic=time.monotonic(),
                    ready=ready, draft_mtime=draft_mtime,
                    current_sha=digest(raw), detail=str(error))
                _submission(folder, stage, 'REJECTED', reason=str(error),
                            diagnostic=diagnostic)
            raise


def _verify_accepted(folder, stage, ready, request, evidence_bytes, expected_request):
    request_bytes = _read(folder / 'request.json', 2 * 1024 * 1024)
    evidence = _read(folder / 'evidence.txt', 2 * 1024 * 1024)
    accepted = json.loads(_read(folder / 'accepted.json', 6 * PACKET_BYTES + 8192 if interaction_stage(stage) else 2 * MAX_REPLY + 8192))
    if (request_bytes != expected_request or evidence != evidence_bytes or
            ready['request_sha256'] != digest(request_bytes) or
            ready['evidence_sha256'] != digest(evidence)):
        raise ContractError('FILE_STAGE_INTEGRITY_OR_TIMEOUT')
    if request['stage'] != stage or request['material_sha256'] != ready['material_sha256']:
        raise ContractError('FILE_STAGE_INTEGRITY')
    text = accepted['reply']
    accepted_unix = accepted['accepted_unix']
    draft_mtime = accepted.get('draft_mtime_unix', accepted_unix)
    timeliness = accepted.get('timeliness')
    if interaction_stage(stage) and (not BOOT_ID or ready.get('monotonic_boot_id') != BOOT_ID
            or not isinstance(timeliness, dict) or timeliness.get('basis') not in MONOTONIC_BASES):
        raise ContractError('FILE_STAGE_INTEGRITY')
    if isinstance(timeliness, dict) and timeliness.get('basis') in MONOTONIC_BASES:
        if (timeliness.get('stage') != stage
                or timeliness.get('draft_sha256') != accepted['reply_sha256']
                or not _number(timeliness.get('observed_monotonic'))
                or not _number(timeliness.get('deadline_monotonic'))
                or timeliness['observed_monotonic'] > timeliness['deadline_monotonic']
                or timeliness.get('monotonic_boot_id') not in (None, BOOT_ID)
                or (_number(ready.get('deadline_monotonic'))
                    and timeliness['deadline_monotonic'] != ready['deadline_monotonic'])
                or (_number(ready.get('published_monotonic'))
                    and timeliness.get('published_monotonic')
                    != ready['published_monotonic'])):
            raise ContractError('FILE_STAGE_INTEGRITY')
    elif (accepted_unix > _accept_until(ready) or draft_mtime > ready['deadline_unix']):
        # Historical accepted records retain their wall/mtime validation.
        raise ContractError('FILE_STAGE_INTEGRITY')
    if (accepted['stage'] != stage or accepted['material_sha256'] != request['material_sha256'] or
            accepted['reply_sha256'] != digest(text.encode('utf-8'))):
        raise ContractError('FILE_STAGE_INTEGRITY')
    if interaction_stage(stage) and (accepted.get('request_sha256') != ready['request_sha256']
            or accepted.get('evidence_sha256') != ready['evidence_sha256']):
        raise ContractError('FILE_STAGE_INTEGRITY')
    _validated_reply(folder,stage,text,request)
    return text


def wait(directory, stage, wait_seconds, *, request, evidence, notify=None):
    """Bounded wait; accept a complete draft observed before the deadline.

    The worker samples wall and monotonic time once on entry strictly for
    diagnostics.  The authoritative deadline comes from ready.json's
    same-boot monotonic fields.  A complete draft digest seen before that
    deadline is accepted after a short settle period even if the wall clock
    moves or the explicit submit command is delayed.  A draft first seen after
    the deadline is never accepted from its filesystem timestamp.
    """
    folder = _folder(directory, stage)
    evidence_bytes = evidence.encode('utf-8')
    expected_request = (encode(request, compact=True) + '\n').encode()
    started_wall = time.time()
    started_monotonic = time.monotonic()
    with _guard(folder):
        ready = json.loads(_read(folder / 'ready.json', 8192))
        read_wall = time.time()
        read_monotonic = time.monotonic()
    timing = _timing(ready, wall=read_wall, monotonic=read_monotonic)
    deadline = ready.get('deadline_unix')
    if not _number(deadline):
        raise ContractError('FILE_STAGE_INTEGRITY')
    if (timing['basis'] not in {'MONOTONIC', 'WALL_FALLBACK'}
            or interaction_stage(stage) and timing['basis'] != 'MONOTONIC'):
        diagnostic = _diagnostic(
            timing, started_wall=started_wall, started_monotonic=started_monotonic,
            now_wall=read_wall, now_monotonic=read_monotonic, ready=ready)
        with _guard(folder):
            _submission(folder, stage, 'REJECTED',
                        reason='FILE_STAGE_CLOCK_UNCERTAINTY',
                        diagnostic=diagnostic)
        if notify:
            notify('REJECTED', reason='FILE_STAGE_CLOCK_UNCERTAINTY')
        raise ContractError('FILE_STAGE_CLOCK_UNCERTAINTY')
    deadline_monotonic = timing['deadline_monotonic']
    accept_until_monotonic = timing['accept_until_monotonic']
    window = ready.get('stage_window_seconds')
    full_window = _number(window) and wait_seconds >= window
    requested_end = read_monotonic + max(0, wait_seconds)
    wait_end = (accept_until_monotonic if full_window or
                requested_end >= deadline_monotonic else requested_end)
    wait_end = min(wait_end, accept_until_monotonic)
    timely = None
    last = None
    limit = PACKET_BYTES if interaction_stage(stage) else MAX_REPLY

    def signal(state, **fields):
        nonlocal last
        current = (state, tuple(sorted(fields.items())))
        if notify and current != last:
            notify(state, **fields)
            last = current

    signal('WAITING')
    while True:
        with _guard(folder):
            if (folder / 'accepted.json').exists():
                return _verify_accepted(folder, stage, ready, request, evidence_bytes,
                                        expected_request)
            submission = {}
            if (folder / SUBMISSION).exists():
                try:
                    submission = json.loads(_read(folder / SUBMISSION, 16384))
                except (ValueError, UnicodeDecodeError):
                    submission = {}
            draft_raw, draft_mtime = _draft_bytes(folder, limit)
            current_sha = digest(draft_raw) if draft_raw is not None else None
            if timing['basis'] == 'MONOTONIC' and draft_raw is not None:
                observed_wall = time.time()
                observed_monotonic = time.monotonic()
                if observed_monotonic <= deadline_monotonic:
                    complete_sha = _complete_sha(draft_raw, limit)
                    if (complete_sha is not None and
                            (timely is None or timely['draft_sha256'] != complete_sha)):
                        timely = {
                            'basis': WORKER_OBSERVATION, 'stage': stage,
                            'draft_sha256': complete_sha,
                            'observed_unix': observed_wall,
                            'observed_monotonic': observed_monotonic,
                            'published_monotonic': timing.get('published_monotonic'),
                            'deadline_monotonic': deadline_monotonic,
                            'monotonic_boot_id': BOOT_ID,
                        }
            if submission.get('state') == 'REJECTED':
                signal('REJECTED', reason=submission.get('reason'))
            elif draft_mtime is not None:
                signal('DRAFT_WRITTEN')
            else:
                signal('WAITING')
            now_wall = time.time()
            now_monotonic = time.monotonic()
            if now_monotonic > deadline_monotonic + DRAFT_SETTLE_SECONDS:
                if (timing['basis'] == 'MONOTONIC' and timely is not None and
                        current_sha == timely['draft_sha256']):
                    try:
                        # Rebind the immutable packet and draft under the lock.
                        # The accepted identity must be the one observed as
                        # timely, not merely the one read during polling.
                        actual_ready, _, _, actual_raw, actual_request = _stage_inputs(folder, stage)
                        if (digest(actual_raw) != timely['draft_sha256']
                                or actual_ready.get('deadline_monotonic')
                                != deadline_monotonic):
                            raise ContractError('FILE_STAGE_TIMING_EVIDENCE')
                        actual_mtime = (folder / 'draft.json').stat().st_mtime
                        _accept_locked(folder, stage, actual_ready, actual_request,
                                       actual_raw, actual_mtime,
                                       accepted_by='worker_deadline',
                                       timeliness=timely)
                        return actual_raw.decode('utf-8')
                    except ContractError as error:
                        diagnostic = _diagnostic(
                            timing, started_wall=started_wall,
                            started_monotonic=started_monotonic, now_wall=now_wall,
                            now_monotonic=now_monotonic, ready=ready,
                            draft_mtime=draft_mtime, timely=timely,
                            current_sha=current_sha, detail=str(error))
                        _submission(folder, stage, 'REJECTED', reason=str(error),
                                    diagnostic=diagnostic)
                        signal('REJECTED', reason=str(error))
                        raise
                elif (timing['basis'] == 'WALL_FALLBACK' and
                        draft_mtime is not None and draft_mtime <= deadline):
                    actual_ready, _, _, actual_raw, actual_request = _stage_inputs(folder, stage)
                    try:
                        actual_mtime = (folder / 'draft.json').stat().st_mtime
                        if actual_mtime > deadline:
                            raise ContractError('FILE_STAGE_TIMEOUT')
                        _accept_locked(folder, stage, actual_ready, actual_request,
                                       actual_raw, actual_mtime,
                                       accepted_by='worker_deadline')
                        return actual_raw.decode('utf-8')
                    except ContractError as error:
                        diagnostic = _diagnostic(
                            timing, started_wall=started_wall,
                            started_monotonic=started_monotonic, now_wall=now_wall,
                            now_monotonic=now_monotonic, ready=ready,
                            draft_mtime=draft_mtime, current_sha=current_sha,
                            detail=str(error))
                        _submission(folder, stage, 'REJECTED', reason=str(error),
                                    diagnostic=diagnostic)
                        signal('REJECTED', reason=str(error))
                        raise
            if now_monotonic >= wait_end:
                diagnostic = _diagnostic(
                    timing, started_wall=started_wall,
                    started_monotonic=started_monotonic, now_wall=now_wall,
                    now_monotonic=now_monotonic, ready=ready,
                    draft_mtime=draft_mtime, timely=timely,
                    current_sha=current_sha,
                    detail=('DRAFT_CHANGED_AFTER_TIMELY_OBSERVATION'
                            if timely is not None and current_sha != timely['draft_sha256']
                            else 'NO_TIMELY_COMPLETE_DRAFT'))
                _submission(folder, stage, 'TIMED_OUT',
                            reason='FILE_STAGE_TIMEOUT', diagnostic=diagnostic)
                signal('TIMED_OUT', reason='FILE_STAGE_TIMEOUT')
                raise ContractError('FILE_STAGE_TIMEOUT')
        time.sleep(min(.2, max(0, wait_end - time.monotonic())))
