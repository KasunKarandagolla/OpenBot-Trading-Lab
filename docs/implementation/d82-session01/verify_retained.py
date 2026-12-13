"""Check retained values, presentation, binding and scripted interpretation offline."""
from dataclasses import fields
from decimal import Decimal as D
import json
from pathlib import Path
import re
from statistics import median
import sys

from replay import ARCHIVE_SHA256, replay
from researcher.contracts import ContractError, digest, encode
from researcher.numerics import Bar, validate_bars
from researcher.research_evidence import ResearchEvidence, investigation_correction
from researcher.research_loop import EvidenceReferences, REPLY, run_research, validate_finding
from researcher.research_publication import render, seal
from researcher.revalidation import changed_research_dependencies


def reject(action, expected):
    try:
        action()
    except ContractError as error:
        assert str(error) == expected, (str(error), expected)
    else:
        raise AssertionError(f'Accepted a case expected to fail with {expected}')
    return expected


def retained_bars(index, parent):
    rows = sorted((index.items[i]['payload'] for i in parent['depends_on']),
                  key=lambda row:row['open_ms'])
    def bar(row):
        kw = {f.name:row[f.name] for f in fields(Bar)}
        for name in ('open','high','low','close','base_volume','quote_volume','buy_base','buy_quote'):
            kw[name] = D(kw[name])
        return Bar(**kw)
    return [bar(row) for row in rows]


def verify(path):
    metrics, (original, report, submissions, submission_requests, index, packet) = replay(path)
    questions = {q['question_id']:q for q in report['questions']}
    feedback = {f['question']['question_id']:f['question'] for f in packet['feedback']}
    references = EvidenceReferences(original['run_id'])
    for i in index.items:
        references.show(i)
    for q in feedback.values():
        for row in q['observations']:
            assert references.resolve(row['ref']) == row['id']
    assert all(q['duplicates'] == 0 for q in metrics['matched_envelope']['questions'].values())
    assert len(feedback['beamx-1h-f2']['evidence_ids']) == 22
    assert len(feedback['cc-4h-barflow']['evidence_ids']) == 1

    raw = dict(submissions[3]['findings'][0])
    assert raw['room_evidence_id'] and 'candidate_evidence_id' not in raw
    room_id = references.resolve(raw['room_evidence_id'])
    room_record = index.items[room_id]
    room = room_record['payload']
    candidate = room['candidate_id']
    eth = feedback['eth-4h-methods-full']
    shown = {row['id']:row for row in eth['observations']}
    assert candidate in shown and room_id in shown
    assert references.resolve(shown[room_id]['observations']['candidate_ref']) == candidate
    assert 'evidence_ids' not in shown[room_id]['observations']
    page = index.inspect({'ids':[room_id, candidate], 'page_bytes':100_000}, 100_000,
                         references=references)
    assert all(references.resolve(row['ref']) == row['id'] and index.items[row['id']] ==
               {k:v for k,v in row.items() if k != 'ref'} for row in page['items'])
    assert len(page['items']) == 2

    # The original draft used short refs. Expose its retained citations and
    # the replayed answer. The selected candidate and room are both displayed.
    old_visible = set(report['evidence_access']['exposed'])
    visible = {i:index.items[i] for i in old_visible | set(eth['evidence_ids'])}
    members = {r['symbol'] for r in index.items.values() if r['kind'] == 'INSTRUMENT'}
    at = submission_requests[3]['as_of']
    accepted = validate_finding(references.bind(raw), visible, members, at, evidence=index.items)
    assert accepted['candidate_evidence_id'] == candidate and candidate in accepted['support']
    assert room['gross_room'] == '25.39' and room['level'] == '1517.70'
    assert room['reference_price'] == '1492.31'
    support_without_candidate = [ref for ref in raw['support'] if references.resolve(ref) != candidate]

    def apply(updates=None, hidden=None, mutated=None, clock=at):
        rows = {i:r for i,r in visible.items() if i != hidden}
        evidence = dict(index.items)
        if mutated:
            rows[room_id] = evidence[room_id] = {**room_record, **mutated}
        return validate_finding(references.bind({**raw, **(updates or {})}), rows, members, clock,
                                evidence=evidence, resolve=references.resolve)

    room_checks = {
        'wrong_direction':reject(lambda:apply({'direction':'BEARISH'}), 'RESEARCH_ROOM_BINDING'),
        'wrong_timeframe':reject(lambda:apply({'timeframe':'1h','facts':[]}), 'RESEARCH_ROOM_BINDING'),
        'other_candidate':reject(lambda:apply({'candidate_evidence_id':room['reference_id']}), 'RESEARCH_ROOM_BINDING'),
        'unseen_room':reject(lambda:apply(hidden=room_id), 'RESEARCH_ROOM_BINDING'),
        'unseen_candidate':reject(lambda:apply({'support':support_without_candidate}, hidden=candidate),
                                  'RESEARCH_ROOM_BINDING'),
        'wrong_reference':reject(lambda:apply(mutated={'payload':{**room,'reference_id':room['first_obstacle_id']}}),
                                  'RESEARCH_ROOM_BINDING'),
        'missing_obstacle':reject(lambda:apply(mutated={'depends_on':[i for i in room_record['depends_on']
                                       if i != room['first_obstacle_id']]}), 'RESEARCH_ROOM_BINDING'),
        'stale_price':reject(lambda:apply({'facts':[]}, clock='2026-12-13T12:00:01+00:00'), 'RESEARCH_ROOM_BINDING'),
    }
    numerical_replays = {}
    for turn, name, reason in (
            (0, 'agt-1h-breakout', 'RESEARCH_UNBOUND_NUMERIC_PROSE'),
            (2, 'beamx-quiet-preparation', 'RESEARCH_NUMERIC_COMPARISON_SCOPE')):
        original_finding = next(f for f in submissions[turn]['findings'] if f['id'] == name)
        cutoff = submission_requests[turn]['as_of']
        revised = dict(original_finding)
        facts = revised.pop('facts')
        for field in ('structure', 'trigger', 'rival', 'invalidation', 'uncertainty'):
            revised[field] = re.sub(r'\{number:(\d+)\}', lambda m:
                '{number:' + facts[int(m[1])]['evidence_id'] + '.' + facts[int(m[1])]['field'] + '}', revised[field])
            revised[field] = revised[field].replace('16-bar', 'sixteen-bar')
            revised[field] = revised[field].replace(' times baseline', ' relative to baseline')
        reject(lambda:validate_finding(references.bind(original_finding), visible, members, cutoff,
                                       evidence=index.items), reason)
        revision = validate_finding(references.bind(revised), visible, members, cutoff,
                                    evidence=index.items, resolve=references.resolve)
        assert len(revision['facts']) == len(facts)
        numerical_replays[name] = {'original_rejection':reason,'revised_measured_fields':revision['facts']}
    history_by_symbol = {}
    for name, question_id in (('ETHUSDT', 'eth-4h-methods-full'), ('BTCUSDT', 'btc-4h-m01')):
        answer = questions[question_id]
        parent = next(index.items[i] for i in answer['evidence_ids'] if index.items[i]['kind'] == 'HISTORY')
        bars = retained_bars(index, parent)
        validate_bars(bars, cutoff=parent['cutoff'])
        history_by_symbol[name] = bars
    simple = {name:{'return_over_16':str(bars[-1].close / bars[-17].close - 1),
                    'quote_volume_to_previous_32_median':str(
                        bars[-1].quote_volume / median(b.quote_volume for b in bars[-33:-1]))}
              for name,bars in history_by_symbol.items()}
    simple['ETHUSDT']['return_in_excess_of_BTC'] = str(
        D(simple['ETHUSDT']['return_over_16']) - D(simple['BTCUSDT']['return_over_16']))

    cc = feedback['cc-4h-barflow']['observations'][0]
    cc_record = index.items[cc['id']]
    cc_parent = index.items[cc_record['depends_on'][0]]
    cc_bars = retained_bars(index, cc_parent)
    validate_bars(cc_bars, cutoff=cc_parent['cutoff'])
    cc_scope = questions['cc-4h-barflow']['scope']
    broker = ResearchEvidence.__new__(ResearchEvidence)
    broker.members = members
    broker.quarantined = set()
    broker.clock = lambda:cc_record['available_at']
    broker.index = index
    broker.nominations = {(cc_parent['symbol'], cc_parent['timeframe'])} if cc_parent['nominated'] else set()
    broker.answers = {}
    broker._load = lambda *args: (cc_bars, cc_parent['payload']['source'])
    specialist = next(q for q in submissions[0]['investigate'] if q['id'] == 'cc-4h-specialist')
    specialist_error = reject(lambda:broker.investigate(specialist, index, remaining=lambda:500),
                              'RESEARCH_METHOD_UNSUPPORTED')
    retry = investigation_correction(specialist_error, specialist)
    wanted = next(q for q in submissions[1]['investigate'] if q['id'] == 'cc-4h-barflow')
    reevaluated = broker.investigate(wanted, index, remaining=lambda:500)
    assert reevaluated['evidence_ids'] == [cc['id']] and reevaluated['scope'] == cc_scope, (
        reevaluated, cc_record['depends_on'])
    assert cc['numbers'] == {
        'aggressor_delta_base':{'units':'BASE','value':'8528240'},
        'aggressor_delta_quote':{'units':'USDT','value':'610970.5980000'}}
    assert 'trade sequence or absorption' in cc['observations']['limitation']

    # Scripted judgment. The original observations and cutoffs are retained.
    price_ref = raw['facts'][0]['evidence_id']
    summary = next(r for r in eth['observations'] if r['kind'] == 'HISTORY_CALCULATION')
    proposal = {**raw, 'support':support_without_candidate,
                'structure': ('Confirmed higher lows support a conditional continuation. The evaluated '
                                    'close was {number:' + price_ref + '.close}. The first obstacle '
                                    'leaves a narrow distance for the initial move.'),
                'scenario':{'method':'HISTORICAL_RANGE_SCENARIO',
                            'basis':{'evidence_id':summary['ref'],'field':'range'},
                            'low_multiple':'0.10','high_multiple':'0.25','horizon_bars':3,
                            'assumptions':'A close through the first obstacle and a defended retest would reopen continuation.',
                            'rationale':'A small slice of the wider recent price excursion allows for compression. '
                                        'The upper bound needs acceptance beyond the first obstacle.'}}
    del proposal['facts']
    scripted = validate_finding(references.bind(proposal), visible, members, at,
                                evidence=index.items, resolve=references.resolve)
    scenario = scripted['scenario']
    assert D(scenario['low']) == D(summary['numbers']['range']['value']) * D('.10')
    assert D(scenario['high']) == D(summary['numbers']['range']['value']) * D('.25')
    assert scenario['basis']['symbol'] == 'ETHUSDT' and scenario['basis']['timeframe'] == '4h'
    assert scripted['facts'][0]['value'] == '1492.31'
    assert scenario['basis']['evidence_id'] in scripted['analytical_historical_ids']
    aged_dependencies = changed_research_dependencies(scripted, index.items, report['as_of'])
    scripted['freshness'] = 'DATED_CONTEXT' if aged_dependencies else 'CURRENT'
    doc = seal({'as_of':report['as_of'], 'mode':'RETAINED_REPLAY', 'state':'INCOMPLETE',
                'scope':{}, 'evidence':index.items,
                'findings':[scripted], 'trade_authorization':False})
    markdown = render(doc)
    for expected in (b'Conditional magnitude', b'Historical scale', b'After 3 closed 4H bars', b'25.39'):
        assert expected in markdown, expected
    assert scripted['room_evidence_id'] in doc['evidence_labels']

    btc = questions['btc-4h-m01']
    btc_method = next(index.items[i] for i in btc['evidence_ids'] if index.items[i]['kind'] == 'METHOD')
    assert btc_method['payload']['result']['value']['ladder'] == 'MIXED'
    assert btc_method['qualification'] == 'QUALIFIED'

    def exchange(request, remaining):
        base = {k:request[k] for k in ('run_id', 'revision', 'request_id', 'material_sha256')}
        base.update(schema_version=REPLY, trade_authorization=False)
        if not request['feedback']:
            return {**base, 'investigate':[{'id':btc['question_id']}]}
        row = next(r for r in request['feedback'][0]['question']['observations'] if r['kind'] == 'METHOD')
        assert row['id'] == btc_method['id']
        return {**base, 'finalize':True, 'dispositions':[{'question_id':btc['question_id'],
            'resolution':'ANSWERED_INCONCLUSIVE','evidence_ids':[row['ref']],
            'reason':'The confirmed pivot ladder was mixed and leaves direction unresolved.'}]}

    btc_run = run_research(run_id=original['run_id'], index=index, members={'BTCUSDT'}, coverage={},
        context=[], clock=lambda:at, remaining=lambda:500, exchange=exchange, refresh=None,
        investigate=lambda *_args, **_kwargs:dict(btc), publish_overview=lambda *_:original['overview'])
    assert not btc_run['rejections'] and btc['question_id'] in btc_run['question_dispositions']
    assert 'UNRESOLVED_QUESTION:' + btc['question_id'] not in btc_run['completion_gaps']
    return {
        'archive_sha256':ARCHIVE_SHA256, 'commit':report['commit'], 'job_id':report['job_id'],
        'retained_presentation':metrics, 'checked_exact_inspection':{'records':2,'room_dependencies':len(room_record['depends_on'])},
        'simple_price_volume_relative_baseline':{'cutoff':'2026-12-13T08:00:00+00:00', 'values':simple},
        'archived_observations':{'room_id':room_id,'candidate_id':candidate,'price':room['reference_price'],
            'obstacle':room['level'],'gross_room':room['gross_room'],'room_bps':room['room_bps'],
            'cc_numbers':cc['numbers'],'cc_limitation':cc['observations']['limitation'],'btc_ladder':'MIXED',
            'original_rejections':report['rejections'][-4:]},
        'scripted_checks':{'room_rejections':room_checks,'numerical_replays':numerical_replays,
            'specialist_error':specialist_error,
            'specialist_retry':retry,'cc_alternative_original_identity':cc['id'],
            'btc_inconclusive':btc_run['question_dispositions'][btc['question_id']],
            'scenario':scenario,'scripted_finding_freshness_at_retained_terminal':scripted['freshness'],
            'report_revision':doc['revision'],'report_sha256':digest(markdown),
            'report_excerpt':markdown.decode().split('## Open questions')[0],
            'report_findings_exact_sha256':digest(encode(doc['findings'],compact=True).encode())},
    }


if __name__ == '__main__':
    print(json.dumps(verify(Path(sys.argv[1])), indent=2, sort_keys=True))
