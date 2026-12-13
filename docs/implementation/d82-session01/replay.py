"""Re-execute the ordinary investigation-presentation loop against retained answers."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
from time import perf_counter
import tracemalloc
from zipfile import ZipFile

from researcher.contracts import ContractError, digest, encode
from researcher.research_loop import EvidenceIndex, REPLY, run_research

ARCHIVE_SHA256 = '5949eedb088d757ee73a3ceedd937bf89dd1a77abdbbfb250cc928454f254efe'
SEQUENCE = ('eth-4h-methods-full', 'beamx-1h-f2', 'cc-4h-barflow')


def read_archive(path):
    with path.open('rb') as source:
        assert hashlib.file_digest(source, 'sha256').hexdigest() == ARCHIVE_SHA256
    with ZipFile(path) as archive:
        def read(suffix):
            matches = [name for name in archive.namelist() if name.endswith(suffix)]
            assert len(matches) == 1, suffix
            return archive.read(matches[0])

        manifest = read('/MANIFEST.sha256').decode().splitlines()
        for line in manifest:
            expected, name = line.split('  ./', 1)
            assert hashlib.sha256(read('/' + name)).hexdigest() == expected, name
        packet = read('694f00d7028b20e72b9e1ca2d1ef3dc1/request.json')
        report = json.loads(read('/report/report.json'))
        submissions = [json.loads(read(f'/submissions/submit-round{round_no}.json'))
                       for round_no in range(1, 7)]
        submission_requests = [json.loads(read('/' + draft['request_id'].lower() + '/request.json'))
                               for draft in submissions]
    return packet, report, submissions, submission_requests


def measure(packet):
    return {
        'request_bytes': len(encode(packet, compact=True).encode()),
        'questions': {
            q['question_id']: {
                'observations': len(q['observations']),
                'distinct': len({r['id'] for r in q['observations']}),
                'duplicates': len(q['observations']) - len({r['id'] for r in q['observations']}),
                'usable': len(set(q['presented_ids'])),
                'observation_bytes': len(encode(q['observations'], compact=True).encode()),
                'kinds': dict(Counter(r['kind'] for r in q['observations'])),
            } for f in packet['feedback'] if (q := f.get('question'))
        },
    }


def replay(archive_path):
    packet, report, submissions, submission_requests = read_archive(archive_path)
    original = json.loads(packet)
    assert len(encode(original, compact=True).encode()) == len(packet) - 1  # Stored with a newline.
    index = EvidenceIndex()
    index.items.update(report['evidence'])
    answers = {q['question_id']: q for q in report['questions']}
    incoming = submissions[1]['investigate']
    assert tuple(q['id'] for q in incoming) == SEQUENCE
    clock = lambda: original['as_of']

    def investigate(raw, current, *, remaining):
        answer = answers[raw['id']]
        return {k: v for k, v in answer.items() if k != 'presented_ids'}

    requests = []

    def exchange(request, remaining):
        requests.append(request)
        if len(requests) > 1:
            raise ContractError('FILE_STAGE_TIMEOUT')
        return {**{k: request[k] for k in ('run_id', 'revision', 'material_sha256', 'request_id')},
                'schema_version': REPLY, 'trade_authorization': False, 'investigate': incoming}

    tracemalloc.start()
    start = perf_counter()
    result = run_research(run_id=original['run_id'], index=index, members={},
        coverage={}, context=[], clock=clock, remaining=lambda: 900, exchange=exchange,
        investigate=investigate, refresh=None, publish_overview=lambda *_: original['overview'])
    seconds = perf_counter() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(requests) == 2, result.get('failure_diagnostic')
    assert all(index.items[i] == row for i, row in report['evidence'].items())
    matched = {**original, 'feedback': requests[1]['feedback']}
    if 'question_followups' in requests[1]:
        matched['question_followups'] = requests[1]['question_followups']
    matched['material_sha256'] = digest(encode({k: v for k, v in matched.items()
                                               if k != 'material_sha256'}, compact=True).encode())
    return {
        'archived_stored_bytes': len(packet),
        'archived': measure(original),
        'matched_envelope': measure(matched),
        'scripted_request': measure(requests[1]),
        'local_seconds_with_tracemalloc': round(seconds, 6),
        'local_peak_traced_python_bytes': peak,
    }, (original, report, submissions, submission_requests, index, requests[1])


if __name__ == '__main__':
    print(json.dumps(replay(Path(sys.argv[1]))[0], indent=2, sort_keys=True))
