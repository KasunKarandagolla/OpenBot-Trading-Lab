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

STAGES = ('DISCOVERY', 'SHORTLIST')
MAX_REPLY = 32768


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


def publish(directory, request, evidence, wait_seconds):
    stage = request['stage']
    folder = _folder(directory, stage)
    if type(wait_seconds) is not int or wait_seconds <= 0:
        raise ContractError('FILE_STAGE_TIMEOUT')
    with _guard(folder):
        if stage == 'SHORTLIST' and not (_folder(directory, 'DISCOVERY') / 'accepted.json').is_file():
            raise ContractError('FILE_STAGE_ORDER')
        request_bytes = (encode(request, compact=True) + '\n').encode()
        evidence_bytes = evidence.encode('utf-8')
        ready = {'schema_version': 'openbot.file-exchange.v1', 'stage': stage,
                 'material_sha256': request['material_sha256'],
                 'request_sha256': digest(request_bytes), 'evidence_sha256': digest(evidence_bytes),
                 'deadline_unix': time.time() + wait_seconds, 'trade_authorization': False,
                 'provenance': 'FILE_SUBMISSION; MODEL_AUTHORSHIP_NOT_INDEPENDENTLY_VERIFIED'}
        _publish(folder / 'request.json', request_bytes)
        _publish(folder / 'evidence.txt', evidence_bytes)
        _publish(folder / 'ready.json', (encode(ready, compact=True) + '\n').encode())
    return ready


def submit(directory, stage):
    """Validate a fixed draft and atomically accept at most one reply."""
    from .ai_core import validate
    folder = _folder(directory, stage)
    with _guard(folder):
        try:
            ready = json.loads(_read(folder / 'ready.json', 8192))
            request_bytes = _read(folder / 'request.json', 2 * 1024 * 1024)
            evidence = _read(folder / 'evidence.txt', 2 * 1024 * 1024)
            raw = _read(folder / 'draft.json', MAX_REPLY)
            request = json.loads(request_bytes)
        except (ValueError, UnicodeDecodeError):
            raise ContractError('FILE_STAGE_INPUT_INVALID') from None
        if (ready.get('stage') != stage or request.get('stage') != stage or
                ready.get('material_sha256') != request.get('material_sha256') or
                ready.get('request_sha256') != digest(request_bytes) or
                ready.get('evidence_sha256') != digest(evidence)):
            raise ContractError('FILE_STAGE_INTEGRITY')
        accepted = folder / 'accepted.json'
        if accepted.exists():
            prior = json.loads(_read(accepted, 2 * MAX_REPLY + 8192))
            if prior.get('reply') != raw.decode('utf-8') or prior.get('reply_sha256') != digest(raw):
                raise ContractError('FILE_SUBMISSION_CONFLICT')
            return {'stage': stage, 'status': 'ALREADY_ACCEPTED', 'sha256': digest(raw)}
        if time.time() > ready['deadline_unix']:
            raise ContractError('FILE_STAGE_TIMEOUT')
        try:
            checked = validate(parse_reply(raw.decode('utf-8')), request)
        except UnicodeDecodeError:
            raise ContractError('AGENT_REPLY_JSON') from None
        if stage == 'DISCOVERY' and checked['rejected_rows'] and not checked['accepted_rows']:
            raise ContractError('NO_VALID_DISCOVERY_HYPOTHESES')
        accepted_record = {'stage': stage, 'material_sha256': request['material_sha256'],
            'reply': raw.decode('utf-8'), 'reply_sha256': digest(raw), 'accepted_unix': time.time()}
        _publish(accepted, (encode(accepted_record, compact=True) + '\n').encode())
        return {'stage': stage, 'status': 'ACCEPTED', 'sha256': digest(raw),
                'provenance': ready['provenance']}


def wait(directory, stage, wait_seconds, *, request, evidence):
    """Bounded wait; recheck the immutable packet and response before return."""
    from .ai_core import validate
    folder = _folder(directory, stage)
    evidence_bytes = evidence.encode('utf-8')
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        with _guard(folder):
            if (folder / 'accepted.json').exists():
                ready = json.loads(_read(folder / 'ready.json', 8192))
                request_bytes = _read(folder / 'request.json', 2 * 1024 * 1024)
                evidence = _read(folder / 'evidence.txt', 2 * 1024 * 1024)
                accepted = json.loads(_read(folder / 'accepted.json', 2 * MAX_REPLY + 8192))
                expected_request = (encode(request, compact=True) + '\n').encode()
                if (request_bytes != expected_request or evidence != evidence_bytes or
                        ready['request_sha256'] != digest(request_bytes) or
                        ready['evidence_sha256'] != digest(evidence) or time.time() > ready['deadline_unix']):
                    raise ContractError('FILE_STAGE_INTEGRITY_OR_TIMEOUT')
                if request['stage'] != stage or request['material_sha256'] != ready['material_sha256']:
                    raise ContractError('FILE_STAGE_INTEGRITY')
                text = accepted['reply']
                if (accepted['stage'] != stage or accepted['material_sha256'] != request['material_sha256'] or
                        accepted['reply_sha256'] != digest(text.encode('utf-8')) or
                        accepted['accepted_unix'] > ready['deadline_unix']):
                    raise ContractError('FILE_STAGE_INTEGRITY')
                validate(parse_reply(text), request)
                return text
        time.sleep(min(.2, max(0, deadline - time.monotonic())))
    raise ContractError('FILE_STAGE_TIMEOUT')
