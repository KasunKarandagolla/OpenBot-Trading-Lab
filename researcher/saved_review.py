"""Preserve supplied file-review records without starting a scan or reviewer."""
import io
import json
from math import isfinite
import os
from pathlib import Path
import re
import stat
import zipfile

from .agent_review import parse_reply
from .contracts import ContractError, digest, encode
from .diagnostic_export import _publish, sanitize, verify_zip
from .file_transport import MAX_REPLY, MONOTONIC_BASES, _accept_until
from .native_identity import under_work

SCHEMA = 'openbot.saved-file-review.v1'
LIMITS = {'request.json': 2 << 20, 'evidence.txt': 2 << 20, 'ready.json': 8192,
          'draft.json': MAX_REPLY, 'submission.json': 8192, 'accepted.json': 2 * MAX_REPLY + 8192}
STAGES = ('discovery', 'shortlist')
RECORDS = {'report.json': 100 << 20, **{
    f'review/{stage}/{name}': limit for stage in STAGES for name, limit in LIMITS.items()}}
MAX_ARCHIVE = sum(RECORDS.values()) + (1 << 20)


def _retained(path):
    """Read a fixed set of bounded inputs. ZIP members are never extracted."""
    if path.is_dir():
        for name, limit in RECORDS.items():
            entry = path / name
            if any(p.is_symlink() for p in (entry, *entry.parents)):
                yield name, 'INTENTIONALLY_EXCLUDED', None, {}, 'SYMLINK'
                continue
            try:
                meta = entry.stat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(meta.st_mode) or meta.st_size > limit:
                yield name, 'INVALID', None, {}, 'UNSUPPORTED_FILE_OR_SIZE'
                continue
            with entry.open('rb') as stream:
                raw = stream.read(limit + 1)
                if len(raw) > limit or os.fstat(stream.fileno()).st_mtime_ns != meta.st_mtime_ns:
                    yield name, 'INVALID', None, {}, 'SIZE_OR_FILE_CHANGED'
                    continue
            yield name, 'PRESENT', raw, {'source_file_mtime_ns': meta.st_mtime_ns}, None
        return
    if path.stat().st_size > MAX_ARCHIVE:
        raise ContractError('SAVED_REVIEW_ARCHIVE_INVALID')
    try:
        with zipfile.ZipFile(path) as archive:
            by_name = {}
            for member in archive.infolist():
                if member.filename in by_name:
                    raise ContractError('SAVED_REVIEW_ARCHIVE_INVALID')
                by_name[member.filename] = member
            legacy_reports = [name for name in by_name
                              if re.fullmatch(r'(?:TradingLab-\d{8}T\d{6}Z-report|market-research-report-\d{8}\.partial)\.json', name)]
            if 'report.json' not in by_name and len(legacy_reports) > 1:
                raise ContractError('SAVED_REVIEW_ARCHIVE_INVALID')
            for name, limit in RECORDS.items():
                original = (legacy_reports[0] if name == 'report.json' and name not in by_name
                            and legacy_reports else name)
                member = by_name.get(original)
                if not member:
                    continue
                if member.file_size > limit or stat.S_ISLNK(member.external_attr >> 16):
                    yield name, 'INVALID', None, {}, 'UNSUPPORTED_ZIP_MEMBER_OR_SIZE'
                    continue
                try:
                    raw = archive.read(member)
                except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError):
                    yield name, 'INVALID', None, {}, 'ZIP_MEMBER_UNREADABLE'
                    continue
                yield name, 'PRESENT', raw, {'transfer_zip_member_time': list(member.date_time),
                                             'source_member_name': original}, None
    except zipfile.BadZipFile as error:
        raise ContractError('SAVED_REVIEW_ARCHIVE_INVALID') from error


def _json(raw):
    from .replay_archive import _unique_object, _invalid_constant
    value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError('expected record')
    return value


def _stage_checks(stage, entries, documents, records):
    prefix = f'review/{stage}/'
    stage_id = stage.upper()
    def issue(name, reason):
        records[prefix + name].update(status='INVALID', reason=reason)
    def document(name):
        return documents.get(prefix + name)

    request, evidence, ready = document('request.json'), entries.get(prefix + 'evidence.txt'), document('ready.json')
    accepted, submission = document('accepted.json'), document('submission.json')
    for name, doc in [('request.json', request), ('ready.json', ready),
                      ('accepted.json', accepted), ('submission.json', submission)]:
        if doc is not None and doc.get('stage') != stage_id:
            issue(name, 'STAGE_ID_MISMATCH')
    checks = {}
    if ready:
        for name, field in [('request.json', 'request_sha256'), ('evidence.txt', 'evidence_sha256')]:
            record = records[prefix + name]
            if isinstance(ready.get(field), str):
                record['ready_expected_sha256'] = ready[field]
            raw = entries.get(prefix + name)
            if raw is not None:
                checks[field] = digest(raw) == ready.get(field)
                if not checks[field]:
                    issue(name, 'READY_HASH_MISMATCH')
        if request is not None and request.get('material_sha256') != ready.get('material_sha256'):
            issue('request.json', 'READY_MATERIAL_ID_MISMATCH')
    if request and records[prefix + 'request.json']['status'] == 'PRESENT' and document('draft.json') is not None:
        try:
            from .ai_core import validate
            checked = validate(document('draft.json'), request)
            checks['draft_reply_contract'] = {'accepted_rows': checked['accepted'],
                                             'rejected_rows': len(checked.get('rejected_rows', ()))}
        except (ContractError, ValueError, TypeError, KeyError, AttributeError, IndexError):
            issue('draft.json', 'DRAFT_CONTRACT_REJECTED')
    if accepted is not None:
        reply = accepted.get('reply')
        try:
            evidence = accepted.get('timeliness')
            observed = (isinstance(evidence, dict)
                        and evidence.get('basis') in MONOTONIC_BASES)
            if observed:
                timely = (evidence.get('stage') == stage_id
                          and evidence.get('draft_sha256') == accepted.get('reply_sha256')
                          and type(evidence.get('observed_monotonic')) in (int, float)
                          and isfinite(evidence['observed_monotonic'])
                          and type(evidence.get('deadline_monotonic')) in (int, float)
                          and isfinite(evidence['deadline_monotonic'])
                          and evidence['observed_monotonic'] <= evidence['deadline_monotonic']
                          and (not ready or (
                              type(ready.get('deadline_monotonic')) in (int, float)
                              and evidence['deadline_monotonic'] == ready['deadline_monotonic'])))
                if not timely:
                    raise ValueError('monotonic acceptance binding')
            valid = (isinstance(reply, str) and digest(reply.encode()) == accepted['reply_sha256']
                     and type(accepted['accepted_unix']) in (int, float)
                     and type(accepted.get('draft_mtime_unix', accepted['accepted_unix'])) in (int, float)
                     and isfinite(accepted['accepted_unix'])
                     and isfinite(accepted.get('draft_mtime_unix', accepted['accepted_unix']))
                     and (not ready or (
                         accepted['material_sha256'] == ready['material_sha256']
                         and accepted['deadline_unix'] == ready['deadline_unix']
                         and (observed if observed else (
                             accepted['accepted_unix'] <= _accept_until(ready)
                             and accepted.get('draft_mtime_unix', accepted['accepted_unix'])
                                 <= ready['deadline_unix']))))
                     and (not request or accepted['material_sha256'] == request['material_sha256']))
            if not valid:
                raise ValueError('acceptance binding')
            parsed = parse_reply(reply)
            if request and records[prefix + 'request.json']['status'] == 'PRESENT':
                from .ai_core import validate
                result = validate(parsed, request)
                if stage == 'discovery' and result.get('rejected_rows') and not result['accepted']:
                    raise ValueError('no accepted discovery rows')
                checks['accepted_reply_contract'] = {'accepted_rows': result['accepted'],
                                                     'source': 'SAVED_REQUEST_AND_ACCEPTED_REPLY'}
        except (ContractError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, UnicodeError):
            issue('accepted.json', 'ACCEPTED_REPLY_OR_BINDING_INVALID')
    return checks


def export_saved_review(source, output):
    source = Path(source)
    if Path(output).suffix != '.zip':
        raise ContractError('SAVED_REVIEW_OUTPUT_REQUIRED')
    output = under_work(output)
    from_transfer = source.is_file()
    entries, documents = {}, {}
    records = {name: {'status': 'MISSING', 'retained': False} for name in RECORDS}
    for name, status, raw, times, reason in _retained(source):
        entry = records[name]
        entry.update(status=status, **times)
        if raw is None:
            entry['reason'] = reason
            continue
        entry['source_sha256'] = digest(raw)
        try:
            content = raw.decode('utf-8')
            value = _json(raw) if name.endswith('.json') else content
            embedded = (parse_reply(value['reply']) if name.endswith('/accepted.json')
                        and isinstance(value.get('reply'), str) else None)
            # Match the export privacy contract without changing retained bytes.
            if sanitize(value) != value or sanitize(embedded) != embedded:
                if name != 'report.json':
                    entry.update(status='INTENTIONALLY_EXCLUDED', reason='PRIVATE_CONTENT')
                    continue
                raw = (encode(sanitize(value)) + '\n').encode()
                if len(raw) > RECORDS[name]:
                    entry.update(status='INTENTIONALLY_EXCLUDED', reason='REDUCED_REPORT_SIZE')
                    continue
                entry.update(status='REDUCED', reason='SANITIZED_REPORT_PROJECTION')
            if isinstance(value, dict):
                documents[name] = value
        except (ContractError, ValueError, UnicodeError, RecursionError):
            entry.update(status='INVALID', reason='INVALID_RECORD_ENCODING_OR_JSON')
            continue
        entries[name] = raw
        entry.update(retained=True, archived_sha256=digest(raw))
    validation = {stage: _stage_checks(stage, entries, documents, records) for stage in STAGES}
    for stage in STAGES:
        prefix = f'review/{stage}/'
        ready = documents.get(prefix + 'ready.json', {})
        submission = documents.get(prefix + 'submission.json', {})
        request = documents.get(prefix + 'request.json', {})
        for name, signal in [('request.json', ready.get('request_sha256')),
                             ('evidence.txt', ready.get('evidence_sha256')),
                             ('accepted.json', submission.get('state') == 'ACCEPTED')]:
            record = records[prefix + name]
            if from_transfer and signal and record['status'] == 'MISSING':
                record.update(status='UNAVAILABLE_ORIGINAL', reason='SOURCE_TRANSFER_OMITS_ORIGINAL')
        if request.get('omitted_count'):
            records[prefix + 'request.json']['evidence_scope'] = 'REDUCED'
            records[prefix + 'request.json']['omitted_count'] = request['omitted_count']
    manifest = {'schema': SCHEMA, 'source_kind': 'TRANSFER_ZIP' if from_transfer else 'DIRECTORY',
                'scope': 'SUPPLIED_RECORDS_ONLY; NO_MODEL_AUTHORSHIP_OR_INTERPRETATION_VALIDATION',
                'records': records, 'stage_checks': validation,
                'exclusions': {'worker_state_logs_locks_and_other_non_allowlisted_files': 'INTENTIONALLY_EXCLUDED'},
                'trade_authorization': False}
    if 'report.json' in entries:
        manifest['report_scope'] = 'SUPPLIED_VALIDATION_AND_INVESTIGATION_RECORDS; ORIGINAL_SOURCE_BODIES_NOT_ASSUMED'
    entries['manifest.json'] = (encode(manifest) + '\n').encode()
    entries['SHA256SUMS.json'] = (encode({name: digest(raw) for name, raw in entries.items()}) + '\n').encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, raw in entries.items():
            archive.writestr(zipfile.ZipInfo(name), raw, compress_type=zipfile.ZIP_DEFLATED)
    raw = buffer.getvalue()
    verify_zip(raw, allowed_names=set(RECORDS) | {'manifest.json', 'SHA256SUMS.json'})
    _publish(output, raw)
    return {**manifest, 'archive_sha256': digest(raw)}
