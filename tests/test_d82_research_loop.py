"""Offline I5/I6 end-to-end and independent contract controls."""
import json
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch

from researcher import openbot_runner as runner
from researcher.contracts import ContractError, digest, encode
from researcher.discovery import scan_market_research
from researcher.file_transport import BOOT_ID, wait
from researcher.replay import synthetic_6b
from researcher.research_evidence import ResearchEvidence
from researcher.research_loop import EvidenceIndex, REPLY, date_remaining_findings, run_research, validate_finding
from researcher.research_publication import verify_delivery
from researcher.revalidation import changed_research_dependencies
from researcher.screening import closed_cutoff
from researcher.settings import ROOT, load_config


AT = '2026-11-14T03:45:05+00:00'


def reply(request, **updates):
    return {k: request[k] for k in ('run_id', 'revision', 'request_id', 'material_sha256')} | {
        'schema_version': REPLY, 'trade_authorization': False, **updates}


def finding(source, **updates):
    return {'id': 'quiet-reversal', 'symbol': 'BTCUSDT', 'timeframe': '1h',
            'status': 'CONDITIONAL', 'priority': 1, 'structure': 'The prior balance remains narrow.',
            'maturity': 'EARLY', 'direction': 'BULLISH',
            'trigger': 'A closed break followed by a defended retest.',
            'invalidation': 'Price closes back in the balance and holds.',
            'rival': 'Continued rotation within the established balance.',
            'uncertainty': 'Closed price evidence alone leaves participation unclear.',
            'support': [source], 'contradiction': [], 'facts': [], 'method': None,
            'scenario': None, 'room_evidence_id': None, **updates}


def number(eid, value, unit='USDT_PER_BASE', field='close'):
    return {'evidence_id': eid, 'field': field, 'value': value, 'units': unit}


def question(identifier, end, start, *, operation='HISTORICAL_RANGE', **updates):
    return {'id': identifier, 'operation': operation, 'symbol': 'BTCUSDT', 'timeframe': '1h',
            'start': start, 'end': end, 'question': 'Does the retained range favor continued rotation?',
            'changes': ['Retain conditional breakout', 'Reject the expansion premise'], **updates}


class FlexibleContract(unittest.TestCase):
    def setUp(self):
        self.index = EvidenceIndex()
        self.close = self.index.add('HISTORY', 'BTCUSDT', '1h', closed_cutoff(AT, '1h'), {},
                                    numbers={'close': {'value': '100', 'units': 'USDT_PER_BASE'}})

    def test_scope_unit_value_and_citations(self):
        evidence = self.index.items
        members = {'BTCUSDT'}
        claim = number(self.close, '100')
        proposal = finding(self.close, facts=[claim], structure='The closing observation was {number:0}.')
        self.assertIn('100 USDT_PER_BASE', validate_finding(proposal, evidence, members, AT)['structure'])
        for bad in (number(self.close, '101'), number(self.close, '100', 'BPS'), number('unknown', '100')):
            with self.assertRaisesRegex(ContractError, 'RESEARCH_NUMERIC_BINDING'):
                validate_finding({**proposal, 'facts': [bad]}, evidence, members, AT)
        with self.assertRaisesRegex(ContractError, 'RESEARCH_CITATION_UNKNOWN'):
            validate_finding(finding('made-up'), evidence, members, AT)
        with self.assertRaisesRegex(ContractError, 'UNBOUND_NUMERIC'):
            validate_finding(finding(self.close, structure='It will reach 130.'), evidence, members, AT)
        with self.assertRaisesRegex(ContractError, 'BINDING'):
            validate_finding(finding(self.close, structure='It is trading at {number:0}.'), evidence, members, AT)

    def test_single_examined_record_cannot_complete_and_transport_preserves_partial(self):
        def run(complete, exchange, checkpoint=None):
            return run_research(run_id='offline', index=self.index, members={'BTCUSDT'},
                coverage={'acquisition_complete': complete}, context=[self.close], clock=lambda: AT,
                remaining=lambda: 300, exchange=exchange, investigate=None, refresh=None,
                checkpoint=checkpoint)
        finalize = lambda request, remaining: reply(request, examined=[self.close], finalize=True)
        self.assertEqual(run(True, finalize)['state'], 'INCOMPLETE')
        self.assertEqual(run(False, finalize)['state'], 'INCOMPLETE')
        self.assertEqual(run(True, lambda r, _: reply(r, finalize=True))['state'], 'INCOMPLETE')

        def fail(request, remaining):
            raise ContractError('FILE_STAGE_INTEGRITY')
        self.assertEqual(run(True, fail)['state'], 'FAILED')
        checkpoints = []
        def interrupted(request, remaining):
            if checkpoints:
                raise ContractError('FILE_STAGE_TIMEOUT')
            return reply(request, findings=[finding(self.close)])
        result = run(True, interrupted, checkpoints.append)
        self.assertEqual(result['state'], 'INTERRUPTED')
        self.assertEqual(result['findings'][0]['id'], 'quiet-reversal')
        self.assertEqual(len(result['requests']), 1)
        self.assertEqual(checkpoints[0]['evidence'][self.close]['id'], self.close)

    def test_refreshes_only_dependencies_and_keeps_dated_context(self):
        for tf, before, after in (('15m', '03:44:58', '03:45:01'),
                                  ('1h', '02:59:58', '03:00:01'),
                                  ('4h', '03:59:58', '04:00:01')):
            with self.subTest(timeframe=tf):
                before = f'2026-11-14T{before}+00:00'
                after = f'2026-11-14T{after}+00:00'
                index = EvidenceIndex()
                old = index.add('HISTORY', 'BTCUSDT', tf, closed_cutoff(before, tf), {}, qualification='QUALIFIED')
                current = index.add('HISTORY', 'ETHUSDT', tf, closed_cutoff(after, tf), {}, qualification='QUALIFIED')
                self.assertFalse(changed_research_dependencies({'evidence_ids': [current]}, index.items, after))
                crossed = changed_research_dependencies({'evidence_ids': [old, current]}, index.items, after)
                self.assertEqual(list(crossed), [('BTCUSDT', tf, closed_cutoff(after, tf))])
                refresh_calls = []
                def refresh(scope, index, *, remaining, dependencies):
                    refresh_calls.append(scope)
                    return {'status': 'UNANSWERED', 'reason': 'FIXTURE_SOURCE_UNAVAILABLE'}
                result = run_research(run_id='offline', index=index, members={'BTCUSDT', 'ETHUSDT'},
                    coverage={'acquisition_complete': True}, context=[old, current], clock=lambda: after,
                    remaining=lambda: 300, investigate=None, refresh=refresh,
                    exchange=lambda r, _: reply(r, findings=[
                        finding(old, timeframe=tf),
                        finding(current, id='independent', timeframe=tf, symbol='ETHUSDT')], finalize=True))
                self.assertEqual(result['state'], 'INCOMPLETE')
                self.assertEqual(refresh_calls, list(crossed))
                freshness = {f['id']: f['freshness'] for f in result['findings']}
                self.assertEqual(freshness, {'quiet-reversal': 'DATED_CONTEXT', 'independent': 'CURRENT'})

    def test_rollover_reopens_interpretation_and_current_keeps_new_ids(self):
        original_at = AT
        new_at = '2026-11-14T04:00:05+00:00'
        clock = [original_at]
        old = self.close
        new = []
        calls = []
        def refresh(scope, index, *, remaining, dependencies):
            new.append(index.add('METHOD', *scope,
                       {'method': 'M08', 'status': 'COMPUTED', 'qualification': 'QUALIFIED_SOURCE_SCOPE'},
                       qualification='QUALIFIED'))
            return {'status': 'ANSWERED', 'evidence_ids': new[:]}
        def exchange(request, remaining):
            calls.append(request['request_id'])
            if len(calls) == 1:
                clock[0] = new_at
                return reply(request, findings=[finding(old)], finalize=True)
            if len(calls) == 2:
                return reply(request, inspect=[{'ids': new[:]}])
            return reply(request, findings=[finding(new[0], method='M08', status='SUPPORTED')], finalize=True)
        result = run_research(run_id='offline', index=self.index, members={'BTCUSDT'},
            coverage={'acquisition_complete': True}, context=[old], clock=lambda: clock[0],
            remaining=lambda: 300, exchange=exchange, investigate=None, refresh=refresh)
        self.assertEqual(result['state'], 'INCOMPLETE')  # No market-wide assessment in this unit case.
        self.assertEqual(result['findings'][0]['evidence_ids'], new)
        self.assertEqual(result['findings'][0]['freshness'], 'CURRENT')
        self.assertEqual(len(set(calls)), 3)
        self.assertEqual(date_remaining_findings(result, original_at)['as_of'], new_at)

    def test_large_evidence_scope_is_retrievable_by_filter_and_cursor(self):
        for i in range(550):
            self.index.add('SCALAR', f'FIXTURE{i}USDT', '4h', closed_cutoff(AT, '4h'), {'formula': 'test'})
        seen = set()
        cursor = None
        while True:
            page = self.index.inspect({'timeframe': '4h', 'kind': 'SCALAR',
                                      'after': cursor, 'page_bytes': 10000}, 10000)
            self.assertFalse(seen.intersection(item['id'] for item in page['items']))
            seen.update(item['id'] for item in page['items'])
            cursor = page['after']
            if cursor is None:
                break
        self.assertEqual(len(seen), 550)

    def test_dated_snapshot_and_material_question_continue_to_complete_empty(self):
        later = '2026-11-14T04:00:05+00:00'
        market = self.index.add('BROAD_DISTRIBUTION', '', '1h', closed_cutoff(AT, '1h'),
                                {}, qualification='QUALIFIED')
        requests = []
        def investigate(raw, index, *, remaining):
            if raw['id'] == 'original':
                return {'question_id': 'original', 'question': 'Did the breakout hold?', 'essential': True,
                        'scope': {'symbol': 'BTCUSDT', 'timeframe': '1h'}, 'status': 'UNANSWERED',
                        'reason': 'HISTORY_NOT_AVAILABLE_FROM_FIRST_SOURCE', 'evidence_ids': []}
            evidence = index.add('HISTORY_CALCULATION', 'BTCUSDT', '1h', closed_cutoff(later, '1h'),
                                 {'calculation': 'CLOSED_WINDOW_PRICE_PATH_SUMMARY'}, qualification='QUALIFIED')
            return {'question_id': 'alternate', 'scope': {'symbol': 'BTCUSDT', 'timeframe': '1h'},
                    'status': 'ANSWERED', 'evidence_ids': [evidence], 'essential': False}

        def exchange(request, _):
            requests.append(request)
            if len(requests) == 1:
                return reply(request, assessments=[{'scope': 'universe', 'evidence_ids': [market],
                             'interpretation': 'The frozen breadth reading showed balance.'}],
                             investigate=[{'id': 'original'}])
            if len(requests) == 2:
                return reply(request, finalize=True)
            if len(requests) == 3:
                gap = request['feedback'][-1]['finalization']
                self.assertEqual(gap['essential_questions'][0]['question_id'], 'original')
                self.assertGreater(request['research_seconds_remaining'], 0)
                return reply(request, investigate=[{'id': 'alternate'}])
            evidence = request['feedback'][0]['question']['evidence_ids']
            return reply(request, finalize=True, dispositions=[{'question_id': 'original',
                         'resolution': 'RESOLVED_BY_ALTERNATE', 'evidence_ids': evidence,
                         'reason': 'The ordered closes support continued balance.'}])

        result = run_research(run_id='dated-market', index=self.index, members={'BTCUSDT'},
            coverage={'acquisition_complete': True, 'assessment_obligations': {'universe': {'id': market}}},
            context=[market], clock=lambda: later, remaining=lambda: 300, exchange=exchange,
            investigate=investigate, refresh=lambda *a, **kw: self.fail('Unexpected market refresh'),
            publish_overview=lambda *_: {'test': 'overview'})
        self.assertEqual(len(requests), 4)
        self.assertEqual(result['state'], 'COMPLETE_EMPTY')
        self.assertEqual(result['market_context'][0]['freshness'], 'SNAPSHOT_CONTEXT')
        self.assertFalse(result['completion_gaps'])

    def test_formal_gap_refresh_exposes_price_and_allows_explicit_method_followup(self):
        from researcher.structures import gap_lifecycle
        from test_session6a import bars, START, TICK
        from researcher.observations import WIDTHS, iso_seconds

        for tf in ('15m', '1h', '4h'):
            with self.subTest(interval=tf):
                api, client, sources, _, _ = synthetic_6b()
                api.max_sample_calls = 20
                n = 'BTCUSDT'
                series = bars([(100,101,99,100),(102,104,101,103),(105,106,104,105),
                    (104,105,103,104),(107,108,106,107),(103,105,100,104)],
                    tf=tf, start=START-START % WIDTHS[tf])
                series = [replace(bar, native_symbol=n) for bar in series]
                before, after = series[-2].end, series[-1].end
                clock = [before]
                def receipt(value, cutoff):
                    hash_value = digest(encode(value).encode())
                    return {'native_symbol':n, 'timeframe':tf, 'cutoff':cutoff,
                        'source_response_sha256':hash_value,
                        'receipt':{'received_at_utc':cutoff,'response_sha256':hash_value}}
                baseline = series[:-1]
                api.samples[n, tf] = (baseline, receipt(baseline, before))
                member = replace(api.instruments[0], captured_at_utc=before)
                report = {'nominations':[], 'packs':[], 'causal_packs':[], 'mode':'SYNTHETIC',
                          'context':{}, 'selected_research':[], 'created_at_utc':before,
                          'inventory':{'identity_hashes':{}}, 'consumed_obstacles':[]}
                broker = ResearchEvidence(report, members={n:member}, facts={}, cards=[], references=[],
                    histories={(n,tf):api.samples[n,tf]}, api=api, client=client, sources=sources,
                    live_scope=(), clock=lambda:clock[0], config=load_config(), quarantined=set())
                first = broker._analyze(n, tf, before, baseline, receipt(baseline, before))
                old_method = next(broker.index.items[i] for i in first
                    if broker.index.items[i]['kind']=='METHOD' and broker.index.items[i]['payload']['method']=='M08')
                self.assertEqual(old_method['payload']['result']['value'][0]['status'], 'ACTIVE')
                # Keep the defining gap and append a consuming bar. The existing
                # source adapter must still satisfy the exact requested window.
                api.samples[n, tf] = (series, receipt(series, after))
                clock[0] = after
                deps = [{'id': old_method['id'], 'prior_cutoff': before}]
                # The source adapter normally returns the exact requested slice.
                broker.histories[n, tf] = api.samples[n, tf]
                with patch.object(broker, '_analyze', side_effect=AssertionError('full analysis during refresh')):
                    answer = broker.refresh((n,tf,after), broker.index, remaining=lambda:300, dependencies=deps)
                self.assertEqual(answer['status'], 'ANSWERED', answer)
                self.assertEqual(len(answer['evidence_ids']), 1)
                current_price = broker.index.items[answer['evidence_ids'][0]]
                self.assertEqual(current_price['numbers']['close']['value'], series[-1].close)
                self.assertEqual(current_price['payload']['bars'], 2)
                self.assertFalse(changed_research_dependencies({'evidence_ids': answer['evidence_ids']},
                                                                broker.index.items, after))
                targeted = broker._answer(n, tf, iso_seconds(series[0].open_ms // 1000), after,
                                          'METHODS', 'M08', lambda:300)
                current = next(broker.index.items[i] for i in targeted
                    if broker.index.items[i]['kind']=='METHOD' and broker.index.items[i]['payload']['method']=='M08')
                oracle = gap_lifecycle(series, TICK, as_of=after)[0]
                self.assertEqual(oracle['status'], 'CONSUMED')
                self.assertEqual(current['payload']['result']['value'][0]['status'], oracle['status'])
                self.assertEqual(current['payload']['result']['value'][0]['reference'].id,
                                 old_method['payload']['result']['value'][0]['reference'].id)
                self.assertNotEqual(current['id'], old_method['id'])

    def test_readback_must_verify_exact_scope_clock_revision_and_bytes(self):
        artifact = b'fixture report'
        args = dict(job_id='job', revision='rev', expected_hash=digest(artifact), owner_scope='owner',
                    published_monotonic=10, deadline=20, boot_id='boot')
        def readback(job, scope):
            return dict(job_id=job, revision='rev', owner_scope=scope, artifact_bytes=artifact,
                        monotonic_boot_id='boot', observed_monotonic=15)
        self.assertEqual(verify_delivery(host_readback=None, **args)['delivery_status'], 'NOT_VERIFIED')
        self.assertEqual(verify_delivery(host_readback=readback, **args)['delivery_status'], 'VERIFIED')
        for wrong in ({'observed_monotonic': 21}, {'owner_scope': 'other'}, {'revision': 'old'},
                      {'artifact_bytes': artifact+b'edited'}, {'monotonic_boot_id': 'rebooted'}):
            check = verify_delivery(host_readback=lambda *scope: readback(*scope) | wrong, **args)
            self.assertEqual(check['delivery_status'], 'NOT_VERIFIED')


@unittest.skipUnless(BOOT_ID, 'uses the ordinary Linux worker')
class OrdinaryWorkflow(unittest.TestCase):
    def test_same_owner_token_recovers_one_ordinary_job(self):
        ROOT.joinpath('work').mkdir(exist_ok=True)
        with TemporaryDirectory(dir=ROOT/'work') as scratch, patch.object(runner, 'BASE', Path(scratch)), \
                 patch.object(runner.Path, 'cwd', return_value=ROOT), \
                 patch.object(runner, '_bounded_git_output', side_effect=lambda args, **_: 'a'*40
                              if 'rev-parse' in args else ''), \
                 patch.object(runner, '_process_record', return_value={'pid':42, 'start_token':'fixture'}), \
                 patch.object(runner, '_process_state', return_value='ALIVE'), \
                 patch.object(runner.subprocess, 'Popen') as spawn:
            spawn.return_value.pid = 42
            with self.assertRaisesRegex(ContractError, 'INVOCATION_TOKEN_REQUIRED'):
                runner.start_file(research_loop=True)
            first = runner.start_file(request_id='d'*32, research_loop=True)
            again = runner.start_file(request_id='d'*32, research_loop=True)
            self.assertEqual(first['job_id'], again['job_id'])
            self.assertIn('OWNER_SUPPLIED_INVOCATION_TOKEN', again['authorization'])
            spawn.assert_called_once()
            original = runner._read(runner._job(first['job_id'])/'state.json')['runtime']
            self.assertGreaterEqual(again['runtime']['elapsed_seconds'], first['runtime']['elapsed_seconds'])
            self.assertEqual(original['absolute_runtime_seconds'], again['runtime']['absolute_runtime_seconds'])

    def test_scanner_file_loop_publication_and_revisions(self):
        api, client, sources, at, _ = synthetic_6b()
        # This only supplies the synthetic adapter's finite call allowance.
        api.max_sample_calls = 20
        ROOT.joinpath('work').mkdir(exist_ok=True)
        with TemporaryDirectory(dir=ROOT/'work') as scratch, patch.object(runner, 'BASE', Path(scratch)):
            job = '20261114T000000Z-'+'e'*32
            folder = runner._job(job)
            started = time.monotonic()
            runner._write(folder/'state.json', {'job_id':job, 'state':'STARTING',
                'review_transport':runner.FILE_TRANSPORT, 'research_contract':'D82_INTERACTION_V1',
                'commit':'a'*40, 'authorization':'OWNER_SUPPLIED_INVOCATION_TOKEN; HOST_TURN_NOT_ATTESTED',
                'provider_model':{}, 'trade_authorization':False, 'supervisor_required':True,
                'runtime':{'started_monotonic':started, 'absolute_runtime_seconds':240,
                           'monotonic_boot_id':BOOT_ID}})
            runner._write(folder/'process.json', runner._process_record(os.getppid()))

            def scan(**kwargs):
                return scan_market_research(**(kwargs | dict(api=api, client=client, sources=sources,
                    clock=lambda: at, mode='SYNTHETIC', live_specialists=None)))

            statuses = []
            with patch('researcher.discovery.scan_market_research', side_effect=scan):
                worker = Thread(target=lambda: statuses.append(runner.run_file_job(job)), daemon=True)
                worker.start()
                used = set()
                packets = []
                while worker.is_alive() and time.monotonic() - started < 45:
                    try:
                        stage = runner._read(folder/'state.json')
                    except FileNotFoundError:
                        time.sleep(.02)
                        continue
                    if stage['state'] != 'FILE_REVIEW_READY' or stage['ai_stage'] in used:
                        time.sleep(.02)
                        continue
                    stage_id = stage['ai_stage']
                    info = runner.file_status(job)
                    packet = json.loads(Path(info['evidence_path']).read_text(encoding='utf-8'))
                    packets.append(packet)
                    response = self.scripted_model(packets, api, at)
                    self.assertTrue(Path(info['overview_path']).is_file())
                    self.assertTrue(Path(info['comparison_path']).is_file())
                    payload = {k:v for k,v in response.items() if k not in
                               {'run_id','revision','material_sha256','schema_version','trade_authorization'}}
                    self.assertEqual(runner.submit_file(job,stage_id,payload=payload)['status'],'ACCEPTED')
                    used.add(stage_id)
                worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertTrue(statuses)
            status = statuses[0]
            self.assertEqual(status['state'], 'PARTIAL', status)
            self.assertEqual(status['publication_status'], 'LOCALLY_VERIFIED')
            self.assertEqual(status['delivery_status'], 'NOT_VERIFIED')
            self.assertTrue(status['evidence_document_path'].endswith('report.json'))
            self.assertTrue(status['attachment_path'].endswith('report.md'))
            report = json.loads((folder/'report.json').read_text(encoding='utf-8'))
            artifact = (folder/'report.md').read_bytes()
            self.assertEqual(len(packets), 4)
            self.assertEqual(report['state'], 'INCOMPLETE')  # Whole-market structural coverage unavailable.
            self.assertEqual(report['findings'][0]['status'], 'CONDITIONAL')
            self.assertEqual(report['findings'][1]['status'], 'REJECTED')
            self.assertEqual(report['findings'][0]['scenario']['low'], '1.0')
            self.assertEqual(report['findings'][0]['room']['status'], 'UNKNOWN')
            self.assertTrue(report['findings'][1]['contradiction'])
            self.assertEqual([q['status'] for q in report['questions']], ['ANSWERED', 'ANSWERED'])
            self.assertTrue(report['evidence_access']['unexamined'])
            self.assertEqual(status['revision'], report['revision'])
            self.assertIn(report['revision'].encode(), artifact)
            self.assertEqual(digest(artifact), report['delivery_artifact']['sha256'])
            verified = runner.file_status(job, owner_scope='synthetic-owner', host_readback=lambda key, scope: {
                'job_id': key, 'owner_scope': scope, 'revision': report['revision'],
                'monotonic_boot_id': BOOT_ID, 'observed_monotonic': time.monotonic(), 'artifact_bytes': artifact})
            self.assertEqual(verified['delivery_status'], 'VERIFIED')
            self.assertTrue((folder/'checkpoints'/(packets[2]['request_id']+'.json')).is_file())
            final_packet = packets[-1]
            accepted_path = folder/'review'/final_packet['stage'].lower()/'accepted.json'
            accepted = json.loads(accepted_path.read_text())
            self.assertEqual(report['requests'][-1]['response_sha256'], accepted['reply_sha256'])
            accepted_path.write_text(encode({**accepted, 'request_sha256':'0'*64}), encoding='utf-8')
            with self.assertRaisesRegex(ContractError, 'FILE_STAGE_INTEGRITY'):
                wait(folder/'review', final_packet['stage'], 1, request=final_packet,
                     evidence=encode(final_packet, compact=True))
            (folder/'report.md').write_bytes(artifact+b'edited')
            self.assertEqual(runner.file_status(job)['publication_status'], 'NOT_VERIFIED')
            if os.environ.get('D82_KEEP_SAMPLE') == '1':
                (ROOT/'work'/'d82-session05-partial-example.md').write_bytes(artifact)
                print(f'Offline fixture publication elapsed {time.monotonic()-started:.3f}s')

    def scripted_model(self, packets, api, at):
        packet = packets[-1]
        start = api.samples['BTCUSDT', '1h'][0][-4].end
        end = closed_cutoff(at, '1h')
        n = len(packets)
        if n == 1:
            return reply(packet, inspect=[{'symbol':'BTCUSDT', 'timeframe':'1h',
                                          'kind':'HISTORY', 'nominated':False, 'page_bytes':32000}])
        if n == 3:
            self.assertIn('quiet-reversal', packet['findings'],
                          [item['rejections'] for item in packet['feedback'] if 'rejections' in item])
        source = packets[2]['findings']['quiet-reversal']['evidence_ids'][0] if n > 2 else \
            packet['feedback'][0]['inspection']['items'][0]['id']
        if n == 2:
            return reply(packet, findings=[finding(source)], investigate=[
                question('historical-range', end, start),
                question('method-sequence', end, start, operation='CLOSED_HISTORY')])
        if n == 3:
            details = [row for note in packet['feedback'] if 'question' in note
                       for row in note['question']['observations']]
            measured = next(row for row in details if row['observations']['calculation']=='MAX_HIGH_MINUS_MIN_LOW')
        else:
            self.assertEqual(packet['feedback'][-1]['rejections'][0]['reason'],'RESEARCH_NUMERIC_BINDING')
            return reply(packet,finalize=True,finalization_reason='The fixture lacks the full analytical scope.',context=[
                {'text':'The fixture benchmark remained in a narrow balance.','evidence_ids':[source]}])
        basis = number(measured['id'], '2', field='range')
        prospective = {'method':'HISTORICAL_RANGE_SCENARIO', 'basis':basis,
                       'low_multiple':'.5', 'high_multiple':'1', 'horizon_bars':2,
                       'assumptions':'The measured prior range provides a scale if a confirmed break holds.'}
        changed = finding(source, status='REJECTED', maturity='FAILED',
                          structure='The measured range weakens the immediate expansion premise.',
                          contradiction=[measured['id']])
        revised = finding(source, id='confirmed-break-watch', scenario=prospective,
                          facts=[basis], structure='Wait for a defended break. The measured range is {number:0}.')
        bad = finding(source, id='bad-number', facts=[number(measured['id'], '8', field='range')])
        return reply(packet, findings=[changed, revised, bad], finalize=True)


class ScannerCompletion(unittest.TestCase):
    def test_independent_scope_outcomes_through_scanner(self):
        from datetime import timedelta
        from researcher.contracts import utc

        for state in ('COMPLETE','COMPLETE_EMPTY','INCOMPLETE','INTERRUPTED','FAILED'):
            with self.subTest(expected=state):
                api, client, sources, at, _ = synthetic_6b()
                if state=='INCOMPLETE':
                    del api.samples['CONTROLUSDT','4h']
                if state=='FAILED':
                    def missing_inventory():
                        raise ContractError('INVENTORY_PROVENANCE_REQUIRED')
                    api.inventory = missing_inventory
                packets = []
                assessment_rows = []
                anchors = {}
                benchmark = []

                def model(packet, remaining):
                    packets.append(packet)
                    step = len(packets)
                    self.assertLessEqual(step, 4, packet.get("feedback"))
                    obligations = packet['coverage']['assessment_obligations']
                    if step==1:
                        return reply(packet, inspect=[{'ids':list(dict.fromkeys(
                            i for scope in obligations.values()
                            for i in (scope['id'],*scope['representatives']))),'page_bytes':64000}])
                    if state=='INTERRUPTED':
                        raise ContractError('FILE_STAGE_TIMEOUT')
                    if step==2:
                        evidence = {item['id']:item for note in packet['feedback'] if 'inspection' in note
                                    for item in note['inspection']['items']}
                        inquiries = []
                        for key, scope in obligations.items():
                            base = evidence[scope['id']]
                            ids = [scope['id'],*scope['representatives']]
                            if key=='universe':
                                ids.append(next(i for i,row in evidence.items()
                                                if row['kind']=='BROAD_SCOPE' and row['qualification']=='QUALIFIED'))
                            assessment_rows.append({'scope':key,'evidence_ids':ids,
                                'interpretation': 'The available aligned observations show a generally tight balance with isolated directional exceptions.'})
                            if key=='universe':
                                continue
                            anchors[key] = ids[1]
                            if base['payload']['lead_symbols']:
                                symbol = base['payload']['lead_symbols'][0]
                                end = base['payload']['cutoff']
                                from researcher.observations import WIDTHS
                                start = (utc(end)-timedelta(seconds=20*WIDTHS[key])).isoformat()
                                inquiries.append(question('lead-'+key,end,start,operation='CLOSED_HISTORY',
                                                          symbol=symbol,timeframe=key))
                        return reply(packet, investigate=inquiries,
                                     inspect=[{'symbol':'BTCUSDT','timeframe':'1h','kind':'HISTORY','page_bytes':32000}])
                    if step==3:
                        benchmark.extend(item['id'] for note in packet['feedback'] if 'inspection' in note
                                         for item in note['inspection']['items'])
                        ids = [i for note in packet['feedback'] if 'question' in note
                               for i in note['question']['evidence_ids']]
                        self.assertTrue(ids)
                        for note in packet['feedback']:
                            if 'question' in note:
                                q = note['question']
                                self.assertEqual(q['status'],'ANSWERED',q)
                                next(row for row in assessment_rows if row['scope']==q['scope']['timeframe'])[
                                    'evidence_ids'].extend(q['evidence_ids'])
                        return reply(packet, inspect=[{'ids':ids}], examined=[anchors['1h']])
                    kwargs = {'assessments':assessment_rows, 'finalize':True,
                              'context':[{'text':'The benchmark stayed in a narrow balance in this fixture.',
                                          'evidence_ids':benchmark}]}
                    if state=='COMPLETE':
                        kwargs['findings'] = [finding(benchmark[0])]
                    return reply(packet,**kwargs)

                scanned = scan_market_research(api=api,client=client,sources=sources,clock=lambda:at,
                    mode='SYNTHETIC',ledger_path=':memory:',job_id='synthetic-'+state.lower(),
                    runtime_remaining=lambda:600, research_exchange=model)
                result = scanned['market_research']
                self.assertEqual(result['state'],state,(result.get('failure'),result.get('rejections'),
                                 result.get('completion_gaps'),scanned['source_faults']))
                if state in ('COMPLETE','COMPLETE_EMPTY'):
                    self.assertEqual(set(result['assessments']),{'universe','15m','1h','4h'})
                    self.assertTrue(all(row['qualified']==3 for row in result['scope']['price_coverage'].values()))
                    self.assertTrue(result['evidence_access']['unexamined'])
                    if state=='COMPLETE' and os.environ.get('D82_KEEP_SAMPLE')=='1':
                        from researcher.research_publication import render, seal
                        artifact = ROOT/'work'/'d82-session05-example.md'
                        artifact.parent.mkdir(exist_ok=True)
                        document = seal({**result,'mode':'SYNTHETIC',
                                         'research_duration_seconds':scanned['costs']['wall_ms']/1000})
                        artifact.write_bytes(render(document))
                if state=='INCOMPLETE':
                    self.assertIn('CONTROLUSDT',result['scope']['price_coverage']['4h']['exceptions'])
                if state=='INTERRUPTED':
                    self.assertEqual(len(result['requests']),1)
                if state=='FAILED':
                    self.assertFalse(packets)

    def test_uncertified_provider_numbers_and_missing_inputs_fail(self):
        from researcher.research_loop import numeric_claim
        index = EvidenceIndex()
        trial = index.add('SCALAR','BTCUSDT','1h',closed_cutoff(AT,'1h'), {},
                          numbers={'close':{'value':'100','units':'USDT_PER_BASE'}},
                          qualification='PROVIDER_REPORTED')
        with self.assertRaisesRegex(ContractError,'RESEARCH_NUMERIC_BINDING'):
            numeric_claim(number(trial,'100'),index.items, as_of=AT)
        history = index.add('HISTORY','BTCUSDT','1h',closed_cutoff(AT,'1h'), {},
                            numbers={'close':{'value':'100','units':'USDT_PER_BASE'}},
                            dependencies=['missing'])
        with self.assertRaisesRegex(ContractError,'CURRENT_SCOPE'):
            numeric_claim(number(history,'100'),index.items,as_of=AT)
        parent = index.add('METHOD','BTCUSDT','1h',closed_cutoff(AT,'1h'),{},
                           dependencies=[history])
        dependencies = changed_research_dependencies({'evidence_ids':[parent,history],
                            'historical':[history]},index.items,AT)
        self.assertTrue(dependencies)

    def test_binance_ordinary_weight_policy_counts_more_than_eighty_requests(self):
        from types import SimpleNamespace
        from researcher.transport import PublicHTTP,ProviderError
        class Response:
            code = 200
            headers = {'x-mbx-used-weight-1m':'2'}
            def read(self,size): return b'[]'
            def __enter__(self): return self
            def __exit__(self,*args): pass
        transport = PublicHTTP(max_requests=None,binance_weighted=True,runtime_remaining=lambda:0.5,
            opener=SimpleNamespace(open=lambda *args,**kwargs:Response()))
        query = {'symbol':'BTCUSDT','interval':'4h','limit':120,'endTime':1794650400000}
        with self.assertRaisesRegex(ProviderError,'BINANCE_WEIGHT_LIMIT_UNVERIFIED'):
            transport.request('binance_klines',query=query)
        transport.configure_binance_weights([{'rateLimitType':'REQUEST_WEIGHT','interval':'MINUTE',
                                              'intervalNum':1,'limit':180}])
        for _ in range(90):
            transport.request('binance_klines',query=query)
        self.assertEqual(sum(r['binance_request_weight'] for r in transport.receipts),180)
        with self.assertRaisesRegex(ProviderError,'BINANCE_WEIGHT_DEFERRED'):
            transport.request('binance_klines',query=query)
