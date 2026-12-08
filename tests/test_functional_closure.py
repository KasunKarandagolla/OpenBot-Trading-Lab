"""Regression tests for offline review preservation and evidence integrity."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from researcher import ai_view, file_transport
from researcher.contracts import ContractError, digest, encode
from researcher.measurements import catalyst, funding_basis, oi_decomposition
from researcher.method_engine import auction, depth_walls, specialist_method
from researcher.settings import ROOT
from researcher.specialists import aggression_attempts, first_profile_revisit, liquidations, true_profile
from test_session6a import START, iso_seconds, tape


class SavedReview(unittest.TestCase):
    def setUp(self):
        (ROOT / 'work').mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=ROOT / 'work')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'run'

    def stage(self, stage):
        request = {'stage': stage, 'material_sha256': 'a' * 64, 'question_limit': 1, 'card_limit': 1, 'evidence': [],
                   'assessment_evidence': {'fixture': {}}, 'omitted_count': 2}
        reply = {'stage': stage, 'schema_version': 'openbot.ai-research.reply.v1',
                 'material_sha256': request['material_sha256'], 'rows': [], 'trade_authorization': False}
        if stage == 'SHORTLIST':
            reply['assessment'] = {'finding': 'SOURCE_OR_COVERAGE_GAP', 'citations': ['fixture']}
        directory = self.source / 'review'
        file_transport.publish(directory, request, 'Fixture https://example.com/observation\n', 30)
        (directory / stage.lower() / 'draft.json').write_bytes(encode(reply).encode())
        file_transport.submit(directory, stage)

    def test_supplied_stages_and_report_preserved_byte_for_byte(self):
        from researcher.saved_review import export_saved_review
        self.stage('DISCOVERY')
        self.stage('SHORTLIST')
        report = {'trade_authorization': False, 'ai_research': {'stages': {'DISCOVERY': {'accepted': 0}},
                  'investigations': [{'evidence_id': 'OBS-2', 'status': 'VERIFIED_SOURCE_OBSERVATION',
                                      'analytical_resolution': 'INTERPRETATION_PENDING'}]}}
        (self.source / 'report.json').write_bytes(encode(report).encode())
        (self.source / 'worker.log').write_text('private fixture')
        output = self.root / 'copy.zip'
        manifest = export_saved_review(self.source, output)
        self.assertEqual(manifest, export_saved_review(self.source, output))
        for stage in ('discovery', 'shortlist'):
            self.assertEqual(manifest['stage_checks'][stage]['accepted_reply_contract']['accepted_rows'], 0)
        with zipfile.ZipFile(output) as archive:
            sums = json.loads(archive.read('SHA256SUMS.json'))
            self.assertNotIn('worker.log', archive.namelist())
            self.assertEqual(manifest['records']['review/shortlist/request.json']['evidence_scope'], 'REDUCED')
            for name, record in manifest['records'].items():
                original = self.source / name
                with self.subTest(name=name):
                    self.assertEqual(record['status'], 'PRESENT')
                    self.assertEqual(record['source_file_mtime_ns'], original.stat().st_mtime_ns)
                    self.assertEqual(original.read_bytes(), archive.read(name))
                    self.assertEqual(sums[name], digest(original.read_bytes()))

    def test_saved_review_prefers_monotonic_timeliness_after_wall_step(self):
        from researcher.saved_review import export_saved_review
        self.stage('DISCOVERY')
        path = self.source / 'review/discovery/accepted.json'
        accepted = json.loads(path.read_text(encoding='utf-8'))
        ready = json.loads((self.source / 'review/discovery/ready.json').read_text(encoding='utf-8'))
        accepted['accepted_unix'] = ready['accept_until_unix'] + 3600
        accepted['timeliness']['observed_monotonic'] = ready['deadline_monotonic'] + 1
        path.write_bytes(encode(accepted).encode())
        manifest = export_saved_review(self.source, self.root / 'late-evidence.zip')
        self.assertEqual(manifest['records']['review/discovery/accepted.json']['status'],
                         'INVALID')
        accepted['timeliness']['observed_monotonic'] = ready['deadline_monotonic'] - 1
        path.write_bytes(encode(accepted).encode())
        manifest = export_saved_review(self.source, self.root / 'timely-evidence.zip')
        self.assertEqual(manifest['records']['review/discovery/accepted.json']['status'],
                         'PRESENT')
        self.assertEqual(manifest['stage_checks']['discovery']
                         ['accepted_reply_contract']['accepted_rows'], 0)

    def test_legacy_accepted_record_without_monotonic_evidence_still_replays(self):
        from researcher.saved_review import export_saved_review
        self.stage('DISCOVERY')
        path = self.source / 'review/discovery/accepted.json'
        accepted = json.loads(path.read_text(encoding='utf-8'))
        ready = json.loads((self.source / 'review/discovery/ready.json').read_text(encoding='utf-8'))
        accepted.pop('timeliness')
        accepted['accepted_unix'] = ready['deadline_unix'] - 1
        accepted['draft_mtime_unix'] = ready['deadline_unix'] - 2
        path.write_bytes(encode(accepted).encode())
        manifest = export_saved_review(self.source, self.root / 'legacy-evidence.zip')
        self.assertEqual(manifest['records']['review/discovery/accepted.json']['status'],
                         'PRESENT')
        self.assertIn('accepted_reply_contract', manifest['stage_checks']['discovery'])

    def test_transfer_missing_corrupt_and_excluded_are_distinct(self):
        from researcher.saved_review import export_saved_review
        self.stage('DISCOVERY')
        transfer = self.root / 'transfer.zip'
        evidence = 'review/discovery/evidence.txt'
        with zipfile.ZipFile(transfer, 'w') as archive:
            for name in ('request.json', 'ready.json', 'submission.json'):
                path = f'review/discovery/{name}'
                archive.write(self.source / path, path)
            archive.writestr(evidence, b'wrong bytes')
            archive.writestr('review/discovery/draft.json', '{')
            archive.writestr('market-research-report-20261201.partial.json',
                             encode({'report': 'retained', 'session_id': 'synthetic-redaction'}))
            archive.writestr('review/shortlist/draft.json', encode({'secret': 'synthetic-redaction'}))
        stamp = digest(transfer.read_bytes())
        output = self.root / 'export.zip'
        manifest = export_saved_review(transfer, output)
        records = manifest['records']
        self.assertEqual(records['review/discovery/accepted.json']['status'], 'UNAVAILABLE_ORIGINAL')
        self.assertEqual(records['review/shortlist/ready.json']['status'], 'MISSING')
        self.assertEqual(records['review/shortlist/draft.json']['status'], 'INTENTIONALLY_EXCLUDED')
        self.assertEqual(records['review/discovery/draft.json']['status'], 'INVALID')
        self.assertFalse(manifest['stage_checks']['discovery']['evidence_sha256'])
        self.assertEqual(records[evidence]['status'], 'INVALID')
        self.assertEqual(records['report.json']['status'], 'REDUCED')
        self.assertEqual(records['report.json']['source_member_name'],
                         'market-research-report-20261201.partial.json')
        with zipfile.ZipFile(output) as archive:
            self.assertEqual(archive.read(evidence), b'wrong bytes')
            self.assertNotIn('synthetic-redaction', archive.read('report.json').decode())
            self.assertNotIn('review/discovery/accepted.json', archive.namelist())
        self.assertEqual(digest(transfer.read_bytes()), stamp)


class CapabilityStatus(unittest.TestCase):
    def test_timing_component_does_not_claim_full_definition_verification(self):
        from researcher.engine_capabilities import manifest
        from researcher.settings import load_config
        data = manifest(load_config())
        methods = {item['id']: item for item in data['methods']}
        self.assertEqual(len(methods), 31)
        self.assertEqual({item['id'] for item in data['shadow_methods']}, {'M32', 'M33'})
        self.assertEqual(methods['M13']['component_verification_scope'],
                         'EXPERIMENTAL_UTC_SESSION_VARIANT_ONLY')
        self.assertEqual(methods['M14']['status'], 'DEFINITION_PENDING')
        self.assertFalse(methods['M14']['algorithm_oracle_tested'])
        self.assertTrue(methods['M14']['implemented_code'])
        self.assertIsNone(methods['M15']['code_path'])


class EvidenceLinks(unittest.TestCase):
    def test_opposing_response_question_uses_original_reference_and_later_events(self):
        from types import SimpleNamespace
        from dataclasses import asdict
        from researcher.ai_core import _opposing_response_test, validate
        from researcher.family_engine import boundary_family
        from test_session6a import bars, mirror, ref
        rows = [(96,97,95,96),(99,100,99,99.8),(97,98,96,97),(99,100,99,99.8),
                (100,102,99,101),(99,99.5,98,99),(99,99,95,95.5),
                (100,102,100,101),(101,103,101,102),(102,104,102,103)]
        base = bars(rows)
        for history, side in ((base,1), (mirror(base),-1)):
            reference = ref(history, side=side)
            formation = boundary_family('F4', reference, history, as_of=history[-1].end)
            entry = {'question_id':'question', 'evidence_id':'reading',
                     'hypothesis':{'objective':'TEST_OPPOSING_RESPONSE_AFTER_RECLAIM'},
                     'reference_correspondence':'SAME_REFERENCE', 'original_reference_ids':[reference.id],
                     'origin_citations':{reference.id:{'reference':asdict(reference)}}, 'observation':{}}
            value = {'scope':'COMPLETE_SELECTED_METHOD_VALUE', 'selected_window_start':history[0].end,
                     'value':[formation]}
            fact = SimpleNamespace(value=value,window_end=history[-1].end)
            answer = _opposing_response_test(entry,fact)
            self.assertEqual(answer['observed_outcome'],'SUPPORTED')
            self.assertEqual(answer['event']['kind'],'OPPOSING_INITIATIVE')
            self.assertEqual(answer['subsequent_events'][-1]['kind'],'LATER_OUTSIDE_ACCEPTANCE')
            entry['response_test'] = answer
            request = {'stage':'SHORTLIST','model_view':ai_view.VIEW,'card_limit':1,'evidence':[],
                       'assessment_evidence':{'other':{},'reading':{}},'investigations':[entry],
                       'investigation_reply_policy':'M05_SEQUENCE_V2'}
            reply = {'stage':'SHORTLIST','schema_version':ai_view.REPLY,'rows':[],
                     'trade_authorization':False,'assessment':{'finding':'WATCH_ONLY','citations':['A01']},
                     'investigation_answers':[{'question_id':'Q01','outcome':'SUPPORTED','citation':'A02'}]}
            self.assertEqual(validate(reply,request)['investigation_answers'][0]['outcome'],'SUPPORTED')
            with self.assertRaisesRegex(ContractError,'AGENT_REPLY_INVESTIGATION'):
                validate({**reply,'investigation_answers':[{'question_id':'Q01','outcome':'SUPPORTED','citation':'A01'}]},request)
            entry['reference_correspondence']='DIFFERENT_REFERENCE'
            self.assertEqual(_opposing_response_test(entry,fact)['observed_outcome'],'UNRESOLVED')
            entry['reference_correspondence']='SAME_REFERENCE'
            value['scope']='RECENT_METHOD_EXCERPT'
            self.assertEqual(_opposing_response_test(entry,fact)['observed_outcome'],'UNRESOLVED')

    def test_opposing_response_question_acceptance_and_incomplete_sequence(self):
        from types import SimpleNamespace
        from dataclasses import asdict
        from researcher.ai_core import _opposing_response_test
        from researcher.family_engine import boundary_family
        from test_session6a import bars, ref
        history = bars([(96,97,95,96),(99,100,99,99.8),(97,98,96,97),(99,100,99,99.8),
                        (100,102,99,101),(99,99.5,98,99),
                        (100,102,100,101),(101,103,101,102),(102,104,102,103)])
        reference = ref(history)
        formation = boundary_family('F4',reference,history,as_of=history[-1].end)
        entry = {'reference_correspondence':'SAME_REFERENCE','original_reference_ids':[reference.id],
                 'origin_citations':{reference.id:{'reference':asdict(reference)}}}
        value = {'scope':'COMPLETE_SELECTED_METHOD_VALUE','selected_window_start':history[0].end,'value':[formation]}
        fact = SimpleNamespace(value=value,window_end=history[-1].end)
        self.assertEqual(_opposing_response_test(entry,fact)['observed_outcome'],'CONTRADICTED')
        formation['timeline'] = [event for event in formation['timeline'] if event['kind']!='LATER_OUTSIDE_ACCEPTANCE']
        self.assertEqual(_opposing_response_test(entry,fact)['observed_outcome'],'UNRESOLVED')
        self.assertEqual(_opposing_response_test(entry,None)['observed_outcome'],'UNRESOLVED')
        formation['timeline'].reverse()
        self.assertEqual(_opposing_response_test(entry,fact)['observed_outcome'],'UNRESOLVED')
        formation['timeline']=[{'kind':'RECLAIM','reference_id':reference.id,'id':'bad','occurred_to':'not-a-time'}]
        self.assertEqual(_opposing_response_test(entry,fact)['observed_outcome'],'UNRESOLVED')

    def test_typed_shortlist_answer_is_bound_to_question_and_decisive_event(self):
        from types import SimpleNamespace
        from researcher.ai_core import _reclaim_test, validate

        start, end = '2026-01-01T00:00:00Z', '2026-01-01T01:00:00Z'
        investigation = {'question_id': 'question', 'evidence_id': 'reading',
                         'reference_correspondence': 'SAME_REFERENCE', 'original_reference_ids': ['ref'],
                         'origin_citations': {'ref': {'reference': {'known_at': start, 'available_at': start}}},
                         'observation': {}}
        event = {'kind': 'RECLAIM', 'id': 'event', 'reference_id': 'ref', 'occurred_to': end}
        value = {'scope': 'COMPLETE_SELECTED_METHOD_VALUE', 'selected_window_start': start,
                 'value': [{'reference_id': 'ref', 'timeline': [event]}]}
        fact = SimpleNamespace(value=value, window_end=end)
        request = {'stage': 'SHORTLIST', 'model_view': ai_view.VIEW, 'card_limit': 1, 'evidence': [],
                   'assessment_evidence': {'other': {}, 'reading': {}},
                   'investigations': [investigation], 'investigation_reply_policy': 'M05_RECLAIM_V1'}
        outcome = {'question_id': 'Q01', 'outcome': 'SUPPORTED', 'citation': 'A02'}
        reply = {'stage': 'SHORTLIST', 'schema_version': ai_view.REPLY, 'rows': [],
                 'trade_authorization': False, 'assessment': {'finding': 'WATCH_ONLY', 'citations': ['A01']}}
        self.assertEqual(validate(reply, request)['investigation_answers'][0]['outcome'], 'UNRESOLVED')
        for kind, expected in [('RECLAIM', 'SUPPORTED'), ('LATER_OUTSIDE_ACCEPTANCE', 'CONTRADICTED')]:
            event['kind'] = kind
            investigation['reclaim_test'] = _reclaim_test(investigation, fact)
            outcome['outcome'] = expected
            self.assertEqual(validate({**reply, 'investigation_answers': [outcome]}, request)['investigation_answers'],
                             [{'question_id': 'question', 'outcome': expected, 'evidence_id': 'reading'}])
        with self.assertRaisesRegex(ContractError, 'AGENT_REPLY_INVESTIGATION'):
            validate({**reply, 'investigation_answers': [{**outcome, 'citation': 'A01'}]}, request)
        reference = investigation['origin_citations']['ref']['reference']
        reference['available_at'] = end
        self.assertEqual(_reclaim_test(investigation, fact)['observed_outcome'], 'UNRESOLVED')
        reference['available_at'] = start
        for scope, reference in [('RECENT_METHOD_EXCERPT', 'ref'), ('COMPLETE_SELECTED_METHOD_VALUE', 'other')]:
            value['scope'], event['reference_id'] = scope, reference
            investigation['reclaim_test'] = _reclaim_test(investigation, fact)
            self.assertEqual(investigation['reclaim_test']['observed_outcome'], 'UNRESOLVED')
            with self.assertRaisesRegex(ContractError, 'AGENT_REPLY_INVESTIGATION'):
                validate({**reply, 'investigation_answers': [outcome]}, request)

    def test_generic_question_interpretation_is_cited_and_not_certified(self):
        from researcher.ai_core import _validate_investigation_answers
        item = {'question_id':'q', 'evidence_id':'reading', 'status':'VERIFIED_SOURCE_OBSERVATION',
                'reference_correspondence':'SAME_REFERENCE',
                'hypothesis':{'objective':'DISTINGUISH_RIVAL'},
                'observation':{'complete':True, 'qualification':'QUALIFIED',
                               'value':{'scope':'COMPLETE_SELECTED_METHOD_VALUE'}}}
        request = {'investigations':[item], 'investigation_reply_policy':'AI_INTERPRETATION_V3'}
        answer = {'question_id':'Q01', 'outcome':'SUPPORTED', 'citation':'A01',
                  'explanation':'The observed response supports the cited rival comparison'}
        result = _validate_investigation_answers([answer], request, {'reading':'A01'})
        self.assertEqual(result[0]['outcome'],'AI_INTERPRETED_SUPPORTED')
        self.assertEqual(result[0]['evidence_id'],'reading')
        item['reference_correspondence'] = 'DIFFERENT_REFERENCE'
        with self.assertRaisesRegex(ContractError,'AGENT_REPLY_INVESTIGATION'):
            _validate_investigation_answers([answer], request, {'reading':'A01'})
        item['reference_correspondence'] = 'SAME_REFERENCE'
        item['observation']['value']['scope'] = 'RECENT_METHOD_EXCERPT'
        with self.assertRaisesRegex(ContractError,'AGENT_REPLY_INVESTIGATION'):
            _validate_investigation_answers([answer], request, {'reading':'A01'})

    def test_reference_correspondence_never_certifies_an_interpretation(self):
        from researcher.ai_core import _investigation_link, _observation_reference_ids

        hypothesis = {'row_id': 'ROW', 'support': ['REF', 'BAR'], 'contradiction': ['RIVAL'],
                      'method': 'M05', 'question': 'VERIFY_METHOD_SEQUENCE'}
        citations = {'REF': {'scope': 'FROZEN_REFERENCE'}, 'BAR': {},
                     'RIVAL': {'scope': 'FROZEN_REFERENCE'}}
        unrelated = _observation_reference_ids({'events': [{'reference_id': 'RIVAL'}]})
        cases = ((None, None, 'NO_OBSERVATION'), (True, set(), 'OBSERVATION_REFERENCE_UNSPECIFIED'),
                 (True, unrelated, 'DIFFERENT_REFERENCE'),
                 (True, unrelated | {'REF'}, 'SAME_REFERENCE'))
        links = []
        for reading, references, correspondence in cases:
            link = _investigation_link(hypothesis, citations, reading, references, 'INCOMPLETE_HISTORY')
            self.assertEqual(link['original_reference_ids'], ['REF'])
            self.assertEqual(link['reference_correspondence'], correspondence)
            self.assertTrue(link['remaining_uncertainty'])
            links.append(link['question_id'])
        self.assertEqual(len(set(links)), 1)

    def test_wire_type_and_scope_substitution_are_rejected(self):
        request = {'stage': 'SHORTLIST', 'evidence': [
            {'id': 'room-1', 'citations': {'reading': {'value': True, 'known_at': '09:00'}}},
            {'id': 'room-2', 'citations': {'reading': {'value': 1, 'known_at': '09:00'}}}]}
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_ALIAS_COLLISION'):
            ai_view.alias_map(request)
        request['evidence'].pop()
        request['assessment_evidence'] = {'reading': {'value': 1, 'scope': 'building'}}
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_ALIAS_COLLISION'):
            ai_view.alias_map(request)
        request.pop('assessment_evidence')
        _, _, _, scopes = ai_view.alias_map(request)
        with self.assertRaisesRegex(ContractError, 'AGENT_REPLY_CITATION'):
            ai_view.normalize_citations({'support': ['A01'], 'contradiction': []}, scopes['room-1'])

    def test_investigation_reuse_requires_the_same_observation(self):
        observation = {'measurement': 'temperature', 'value': 19, 'received_at': '09:01'}
        item = {'evidence_id': 'observation', 'observation': observation,
                'status': 'VERIFIED_SOURCE_OBSERVATION', 'analytical_resolution': 'INTERPRETATION_PENDING'}
        request = {'stage': 'SHORTLIST', 'evidence': [], 'assessment_evidence': {'observation': {}},
                   'investigations': [item, deepcopy(item)]}
        # One point can answer questions originating in two different timeframes.
        request['investigations'][0]['timeframe'] = '15m'
        request['investigations'][1]['timeframe'] = '1h'
        ai_view.alias_map(request)
        request['investigations'][1]['observation']['received_at'] = '09:03'
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_ALIAS_COLLISION'):
            ai_view.alias_map(request)
        request['investigations'][1].pop('evidence_id')
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_INVESTIGATION_LINK'):
            ai_view.alias_map(request)
        self.assertEqual(item['analytical_resolution'], 'INTERPRETATION_PENDING')


class SpecialistIntegrity(unittest.TestCase):
    def test_profile_completeness_provenance_and_receipt(self):
        first = tape([4, 4, 2])
        later = tape([3, 1], start=START + 60)
        profile = true_profile(first, width=Decimal(1))
        following = true_profile(later, width=Decimal(1))
        with self.assertRaises(ContractError):
            first_profile_revisit({**profile, 'coverage': 'PARTIAL'}, later)
        with self.assertRaises(ContractError):
            first_profile_revisit(profile, replace(later, mode='AUTHENTIC_REPLAY'))
        received = iso_seconds(START + 180)
        revisit = first_profile_revisit({**profile, 'received_at': received}, later)
        self.assertEqual(revisit['received_at'], received)
        self.assertEqual(revisit['later_source_hash'], later.source_hash)
        with self.assertRaises(ContractError):
            auction([], [], profiles=(profile, following), as_of=profile['received_at'])

    def test_attempts_require_comparable_modes_and_liquidations_require_ids(self):
        first = tape([4, 4, 2])
        second = tape([3, 1], start=START + 60)
        response = tape([1, 1], start=START + 120)
        with self.assertRaisesRegex(ContractError, 'ATTEMPT_SCOPE_OR_ORDER'):
            aggression_attempts([first, second], replace(response, mode='AUTHENTIC_REPLAY'),
                                direction=1, lo=99, hi=104, max_progress=1, minimum_aggression=2)
        args = {'native_symbol': 'TESTUSDT', 'venue': 'BINANCE_USDM',
                'start': iso_seconds(START), 'end': iso_seconds(START + 60),
                'coverage': 'SAMPLED', 'source_hash': 'SYNTHETIC'}
        with self.assertRaisesRegex(ContractError, 'FORCED_ORDER_IDENTITY_OR_WINDOW'):
            liquidations([{'native_symbol': 'TESTUSDT', 'venue': 'BINANCE_USDM', 'id': '',
                           'at': iso_seconds(START), 'kind': 'OBSERVED_FORCED_EXECUTION',
                           'price': 100, 'base': 1}], **args)

    def test_depth_missing_side_and_decimal_wire_units(self):
        when = iso_seconds(START)
        base = {'venue': 'BINANCE_USDM', 'units': 'PRICE_USDT_PER_BASE; QUANTITY_NATIVE_BASE',
                'time': when, 'received': when}
        with self.assertRaisesRegex(ContractError, 'TWO_SIDED_DEPTH_REQUIRED'):
            depth_walls({**base, 'levels': {'asks': []}})
        levels = {'bids': [['99', '10']], 'asks': [['101', '5']]}
        result = depth_walls({**base, 'levels': levels}, bps=200)
        self.assertEqual(result['displayed_usdt'], {'bids': 990, 'asks': 505})
        self.assertTrue(result['snapshot_only'])

    def test_depth_sequence_reports_common_level_changes_and_sampling_gaps(self):
        def snapshot(offset, bids, asks):
            stamp = iso_seconds(START + offset)
            return {'native_symbol':'TESTUSDT', 'venue':'BINANCE_USDM',
                    'units':'PRICE_USDT_PER_BASE; QUANTITY_NATIVE_BASE',
                    'coverage':'FIRST_100_DISPLAYED_LEVELS', 'source':'SYNTHETIC_DEPTH',
                    'time':stamp, 'received':stamp, 'source_hash':'hash-'+str(offset),
                    'levels':{'bids':bids, 'asks':asks}}
        a = snapshot(0, [['99','10'],['98','2']], [['101','5']])
        b = snapshot(1, [['99','7'],['97','4']], [['101','9']])
        c = snapshot(4, [['99','8']], [['101','6']])
        output = specialist_method('M25', snapshots=[a,b,c], expected_interval_seconds=1,
                                   as_of=iso_seconds(START+4))
        self.assertEqual(output['status'], 'INCOMPLETE_HISTORY')
        result = output['value']
        self.assertEqual(result['status'], 'GAP_UNOBSERVED')
        first = result['comparisons'][0]['changes']
        self.assertEqual(first['bids']['common_levels'][0]['net_displayed_change'], Decimal('-3'))
        self.assertEqual(first['asks']['common_levels'][0]['net_displayed_change'], Decimal('4'))
        self.assertEqual(first['bids']['only_before'], [Decimal('98')])
        self.assertEqual(first['bids']['only_after'], [Decimal('97')])
        self.assertEqual(result['gaps'][0]['seconds'], 3)
        self.assertFalse(result['comparisons'][1]['sample_interval_complete'])
        self.assertEqual(specialist_method('M25', snapshots=[a,b], expected_interval_seconds=1,
                                          as_of=iso_seconds(START+1))['value']['status'], 'SAMPLED_CONTIGUOUS')
        for bad in ({**b,'native_symbol':'OTHERUSDT'}, {**b,'source':'OTHER'},
                    {**b,'time':a['time']}, {**b,'received':iso_seconds(START+2)}):
            with self.assertRaises(ContractError):
                specialist_method('M25', snapshots=[a,bad], expected_interval_seconds=1,
                                  as_of=iso_seconds(START+1))
        from researcher.specialists import SpecialistEnvelope
        from researcher.method_engine import analyze_specialist_envelope
        envelope = SpecialistEnvelope('TESTUSDT','BINANCE_USDM','LINEAR_USDT_PERPETUAL',
            'DISPLAYED_NATIVE_BASE',iso_seconds(START),iso_seconds(START+1),
            iso_seconds(START+1),iso_seconds(START+1),iso_seconds(START+1),'fixture',
            'COMPLETE','SYNTHETIC',{'snapshots':[a,b],'expected_interval_seconds':1,
                                    'as_of':iso_seconds(START+1)})
        self.assertEqual(analyze_specialist_envelope('M25',envelope,as_of=iso_seconds(START+1))
                         ['value']['status'], 'SAMPLED_CONTIGUOUS')
        wrong = replace(envelope, payload={**envelope.payload, 'snapshots':[a,{**b,'native_symbol':'OTHERUSDT'}]})
        with self.assertRaisesRegex(ContractError, 'SPECIALIST_ENVELOPE_SCOPE_OR_TIME'):
            analyze_specialist_envelope('M25',wrong,as_of=iso_seconds(START+1))

    def test_economic_equal_instants_and_unknown_catalyst(self):
        start, end = iso_seconds(START), iso_seconds(START + 60)
        def short(value):
            return value.replace('+00:00', 'Z')
        inputs = {'venue': 'BINANCE_USDM', 'native_symbol': 'TESTUSDT',
                  'contract_type': 'LINEAR_USDT_PERPETUAL', 'native_units': 'BASE_ASSET'}
        first = {**inputs, 'at': start, 'mark_at': short(start), 'native': 12, 'mark': 10}
        then = {**inputs, 'at': end, 'mark_at': short(end), 'native': 14, 'mark': 11}
        self.assertEqual(oi_decomposition(first, then)['delta_usdt'], 34)
        self.assertEqual(funding_basis({'rate_kind': 'NEXT_PREDICTED', 'units': 'PERCENT',
            'interval_seconds': 3600, 'rate': 1, 'mark_at': end, 'index_at': short(end),
            'settlement_at': end, 'mark': 11, 'index': 10})['basis_fraction'], Decimal('.1'))
        row = {'source_url': 'https://example.com/event', 'publisher': 'Fixture',
               'response_hash': 'synthetic', 'published_at': start, 'first_known_at': start,
               'received_at': end, 'kind': 'ANNOUNCEMENT', 'contracts': []}
        self.assertEqual(catalyst(row, native_symbol='TESTUSDT', at=end)['received_at'], end)
        self.assertEqual(specialist_method('M31', row=row, native_symbol='TESTUSDT', at=end)['status'],
                         'SOURCE_UNKNOWN')
