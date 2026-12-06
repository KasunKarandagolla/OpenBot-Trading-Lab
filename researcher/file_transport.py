"""File exchange for one research worker and its main agent.

This is application-level coordination, not an OS authorization boundary or
an attestation of model authorship.  Only the fixed stage paths are used.
"""
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .contracts import ContractError, digest, encode
from .agent_review import parse_reply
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


def _folder(directory, stage):
    if stage not in STAGES:
        raise ContractError('FILE_STAGE_INVALID')
    root = under_work(Path(directory))
    return under_work(root / stage.lower())


@contextmanager
def _guard(folder):
    import fcntl
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / '.lock').open('ab') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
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


def _submission(folder, stage, state, **fields):
    record = {'schema_version': 'openbot.file-submission.v1', 'stage': stage,
              'state': state, 'at_unix': time.time(), **fields}
    _replace(folder / SUBMISSION, (encode(record, compact=True) + '\n').encode())
    return record


def _accept_until(ready):
    value = ready.get('accept_until_unix', ready.get('deadline_unix'))
    return value if isinstance(value, (int, float)) else 0


def _stage_inputs(folder, stage):
    """Read and bind the immutable packet and the current draft."""
    try:
        ready = json.loads(_read(folder / 'ready.json', 8192))
        request_bytes = _read(folder / 'request.json', 2 * 1024 * 1024)
        evidence = _read(folder / 'evidence.txt', 2 * 1024 * 1024)
        raw = _read(folder / 'draft.json', MAX_REPLY)
        request = json.loads(request_bytes)
    except (ValueError, UnicodeDecodeError):
        raise ContractError('FILE_STAGE_INPUT_INVALID') from None
    if (not isinstance(ready, dict) or not isinstance(request, dict) or
            ready.get('stage') != stage or request.get('stage') != stage or
            ready.get('material_sha256') != request.get('material_sha256') or
            ready.get('request_sha256') != digest(request_bytes) or
            ready.get('evidence_sha256') != digest(evidence)):
        raise ContractError('FILE_STAGE_INTEGRITY')
    return ready, request_bytes, evidence, raw, request


def _accept_locked(folder, stage, ready, request, raw, draft_mtime, *, accepted_by):
    """Validate once and publish the single accepted reply."""
    from .ai_core import validate
    try:
        text = raw.decode('utf-8')
        checked = validate(parse_reply(text), request)
    except UnicodeDecodeError:
        raise ContractError('AGENT_REPLY_JSON') from None
    if stage == 'DISCOVERY' and checked['rejected_rows'] and not checked['accepted_rows']:
        raise ContractError('NO_VALID_DISCOVERY_HYPOTHESES')
    accepted_unix = time.time()
    if accepted_unix > _accept_until(ready) or draft_mtime > ready['deadline_unix']:
        raise ContractError('FILE_STAGE_TIMEOUT')
    accepted_record = {'stage': stage, 'material_sha256': request['material_sha256'],
        'reply': text, 'reply_sha256': digest(raw), 'accepted_unix': accepted_unix,
        'draft_mtime_unix': draft_mtime, 'deadline_unix': ready['deadline_unix'],
        'accepted_by': accepted_by}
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
        deadline = published_at + wait_seconds
        ready = {'schema_version': 'openbot.file-exchange.v1', 'stage': stage,
                 'material_sha256': request['material_sha256'],
                 'request_sha256': digest(request_bytes), 'evidence_sha256': digest(evidence_bytes),
                 'published_at_unix': published_at, 'stage_window_seconds': wait_seconds,
                 'deadline_unix': deadline,
                 'submit_before_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(deadline)),
                 'accept_until_unix': deadline + ACCEPTANCE_GRACE_SECONDS,
                 'accept_until_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ',
                     time.gmtime(deadline + ACCEPTANCE_GRACE_SECONDS)),
                 'submission_grace_seconds': ACCEPTANCE_GRACE_SECONDS,
                 'trade_authorization': False,
                 'provenance': 'FILE_SUBMISSION; MODEL_AUTHORSHIP_NOT_INDEPENDENTLY_VERIFIED'}
        _publish(folder / 'request.json', request_bytes)
        _publish(folder / 'evidence.txt', evidence_bytes)
        _publish(folder / 'ready.json', (encode(ready, compact=True) + '\n').encode())
        _submission(folder, stage, 'WAITING')
    return ready


def submit(directory, stage):
    """Validate a fixed draft and atomically accept at most one reply."""
    folder = _folder(directory, stage)
    with _guard(folder):
        try:
            ready, _, _, raw, request = _stage_inputs(folder, stage)
        except ContractError as error:
            _submission(folder, stage, 'REJECTED', reason=str(error))
            raise
        accepted = folder / 'accepted.json'
        if accepted.exists():
            prior = json.loads(_read(accepted, 2 * MAX_REPLY + 8192))
            if prior.get('reply') != raw.decode('utf-8') or prior.get('reply_sha256') != digest(raw):
                raise ContractError('FILE_SUBMISSION_CONFLICT')
            return {'stage': stage, 'status': 'ALREADY_ACCEPTED', 'sha256': digest(raw)}
        submission_path = folder / SUBMISSION
        if submission_path.exists():
            try:
                submission = json.loads(_read(submission_path, 16384))
            except (ValueError, UnicodeDecodeError):
                submission = {}
            if submission.get('reason') == 'FILE_STAGE_CLOCK_UNCERTAINTY':
                raise ContractError('FILE_STAGE_CLOCK_UNCERTAINTY')
        draft_mtime = (folder / 'draft.json').stat().st_mtime
        _submission(folder, stage, 'SUBMITTED')
        try:
            if time.time() > _accept_until(ready):
                raise ContractError('FILE_STAGE_TIMEOUT')
            if draft_mtime > ready['deadline_unix']:
                raise ContractError('FILE_STAGE_TIMEOUT')
            return _accept_locked(folder, stage, ready, request, raw, draft_mtime,
                                  accepted_by='submit')
        except ContractError as error:
            # A delayed submit command must not poison a valid draft that was
            # written before the analysis deadline.  The worker remains able to
            # accept it during the bounded grace period.
            if str(error) != 'FILE_STAGE_TIMEOUT' or draft_mtime > ready['deadline_unix']:
                _submission(folder, stage, 'REJECTED', reason=str(error))
            raise


def _verify_accepted(folder, stage, ready, request, evidence_bytes, expected_request):
    request_bytes = _read(folder / 'request.json', 2 * 1024 * 1024)
    evidence = _read(folder / 'evidence.txt', 2 * 1024 * 1024)
    accepted = json.loads(_read(folder / 'accepted.json', 2 * MAX_REPLY + 8192))
    if (request_bytes != expected_request or evidence != evidence_bytes or
            ready['request_sha256'] != digest(request_bytes) or
            ready['evidence_sha256'] != digest(evidence)):
        raise ContractError('FILE_STAGE_INTEGRITY_OR_TIMEOUT')
    if request['stage'] != stage or request['material_sha256'] != ready['material_sha256']:
        raise ContractError('FILE_STAGE_INTEGRITY')
    text = accepted['reply']
    accepted_unix = accepted['accepted_unix']
    draft_mtime = accepted.get('draft_mtime_unix', accepted_unix)
    if (accepted['stage'] != stage or accepted['material_sha256'] != request['material_sha256'] or
            accepted['reply_sha256'] != digest(text.encode('utf-8')) or
            accepted_unix > _accept_until(ready) or draft_mtime > ready['deadline_unix']):
        raise ContractError('FILE_STAGE_INTEGRITY')
    from .ai_core import validate
    validate(parse_reply(text), request)
    return text


def wait(directory, stage, wait_seconds, *, request, evidence, notify=None):
    """Bounded wait; accept a complete draft written before the deadline.

    The worker and the AI both use ready.json's deadline_unix.  A valid draft
    that is present before that deadline is not lost merely because the
    separate submit command was delayed; the worker validates and accepts it
    after a short settle period.  A draft written after the deadline is never
    accepted.  The wait remains bounded by the stage budget and acceptance
    grace, including a monotonic guard against wall-clock movement.
    """
    folder = _folder(directory, stage)
    evidence_bytes = evidence.encode('utf-8')
    expected_request = (encode(request, compact=True) + '\n').encode()
    started = time.time()
    with _guard(folder):
        ready = json.loads(_read(folder / 'ready.json', 8192))
    deadline = ready.get('deadline_unix')
    if not isinstance(deadline, (int, float)):
        raise ContractError('FILE_STAGE_INTEGRITY')
    accept_until = _accept_until(ready)
    published_at = ready.get('published_at_unix')
    if isinstance(published_at, (int, float)) and started < published_at:
        with _guard(folder):
            _submission(folder, stage, 'REJECTED', reason='FILE_STAGE_CLOCK_UNCERTAINTY')
        raise ContractError('FILE_STAGE_CLOCK_UNCERTAINTY')
    window = ready.get('stage_window_seconds')
    full_window = isinstance(window, (int, float)) and wait_seconds >= window
    expected_end = started + max(0, wait_seconds)
    wait_end = accept_until if full_window or expected_end >= deadline else expected_end
    monotonic_start = time.monotonic()
    monotonic_end = monotonic_start + max(0, min(wait_end - started,
        wait_seconds + ACCEPTANCE_GRACE_SECONDS)) + 1
    last = None

    def signal(state, **fields):
        nonlocal last
        current = (state, tuple(sorted(fields.items())))
        if notify and current != last:
            notify(state, **fields)
            last = current

    signal('WAITING')
    while True:
        now = time.time()
        # A wall-clock step makes file modification times unreliable.  Do not
        # turn that into an early timeout or accept a possibly late draft.
        if abs((now - started) - (time.monotonic() - monotonic_start)) > 1:
            with _guard(folder):
                _submission(folder, stage, 'REJECTED', reason='FILE_STAGE_CLOCK_UNCERTAINTY')
            signal('REJECTED', reason='FILE_STAGE_CLOCK_UNCERTAINTY')
            raise ContractError('FILE_STAGE_CLOCK_UNCERTAINTY')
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
            draft = folder / 'draft.json'
            draft_mtime = draft.stat().st_mtime if draft.is_file() else None
            if submission.get('state') == 'REJECTED':
                signal('REJECTED', reason=submission.get('reason'))
            elif draft_mtime is not None:
                signal('DRAFT_WRITTEN')
            else:
                signal('WAITING')
            if now > deadline + DRAFT_SETTLE_SECONDS:
                # Validate the current draft even after an earlier rejected
                # submit: a correction written before the deadline is valid.
                if draft_mtime is not None and draft_mtime <= deadline:
                    actual_ready, _, _, raw, actual_request = _stage_inputs(folder, stage)
                    try:
                        _accept_locked(folder, stage, actual_ready, actual_request,
                                       raw, draft_mtime, accepted_by='worker_deadline')
                        return raw.decode('utf-8')
                    except ContractError as error:
                        _submission(folder, stage, 'REJECTED', reason=str(error))
                        signal('REJECTED', reason=str(error))
                        raise
            if now >= wait_end:
                _submission(folder, stage, 'TIMED_OUT', reason='FILE_STAGE_TIMEOUT')
                signal('TIMED_OUT', reason='FILE_STAGE_TIMEOUT')
                raise ContractError('FILE_STAGE_TIMEOUT')
            if time.monotonic() >= monotonic_end:
                if now < wait_end:
                    _submission(folder, stage, 'REJECTED', reason='FILE_STAGE_CLOCK_UNCERTAINTY')
                    signal('REJECTED', reason='FILE_STAGE_CLOCK_UNCERTAINTY')
                    raise ContractError('FILE_STAGE_CLOCK_UNCERTAINTY')
                _submission(folder, stage, 'TIMED_OUT', reason='FILE_STAGE_TIMEOUT')
                signal('TIMED_OUT', reason='FILE_STAGE_TIMEOUT')
                raise ContractError('FILE_STAGE_TIMEOUT')
        time.sleep(min(.2, max(0, wait_end - now)))
