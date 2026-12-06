"""Offline tests for the versioned analytical projection and reply contract."""
import json
from pathlib import Path
import unittest

from researcher import ai_view
from researcher.ai_core import (AIResearch, DISCOVERY, FINAL, Limits, MAX_BRIEF_BYTES,
    NATIVE_SHORTLIST_BUDGET, NATIVE_SHORTLIST_MAX_BYTES, specialist_points, validate)
from researcher.contracts import ContractError, digest, encode
from researcher.discovery import coverage_summary, research_summary, scan_market_research
from researcher.native_codex import review_brief
from researcher.native_handoff import packet
from researcher.query_planner import QueryPlanner
from researcher.replay import synthetic_6b
from researcher.settings import load_config

DIRECTORY = Path('work/openbot-integration/jobs/20261129T124551Z-' + 'a' * 32 + '/review')
AT = '2026-11-29T12:53:00Z'
CUTOFF = '2026-11-29T12:45:00Z'


def discovery_row(key, source):
    return {'id': key, 'native_symbol': key + 'USDT', 'timeframe': '15m', 'cutoff': CUTOFF,
        'citations': {source: {'values': {'close': '100.123456789123456789', 'upper_distance': '0.01'},
            'source_hashes': ['a' * 64], 'received_at': AT, 'cutoff': CUTOFF,
            'scope': 'BASIS_PRICE_PRECURSOR'}}, 'routes': [], 'prior_families': []}


def hypothesis(label, citation, *, family='F4', method='M05', objective='DISTINGUISH_RIVAL'):
    return {'row_id': label, 'family': family, 'method': method, 'direction': 'BEARISH',
        'stage': 'EARLY', 'support': [citation], 'contradiction': [], 'rival': 'F2',
        'rival_direction': 'BULLISH', 'objective': objective, 'expiry': 'NEXT_CLOSED_RESPONSE',
        'rationale': 'Compare the reclaim and ensuing response', 'falsifier': 'An outside hold'}


def reply(stage, rows):
    return {'schema_version': ai_view.REPLY, 'stage': stage, 'rows': rows, 'trade_authorization': False}


class CompactViewTests(unittest.TestCase):
    def test_participation_objective_requires_relevant_structure_and_family(self):
        research = AIResearch(model_view=ai_view.VIEW)
        request = research._request(DISCOVERY,[discovery_row('AAA','b'*64)],at=AT,
            mode='AUTHENTIC_REPLAY',extra={'omitted_count':0},config=load_config())
        useful = hypothesis('R01','D01',method='M02',family='F4',
                            objective='COMPARE_EXECUTED_PARTICIPATION')
        accepted = validate(reply(DISCOVERY,[useful]), request)
        self.assertEqual(accepted['accepted'],1)
        self.assertEqual(accepted['accepted_rows'][0]['question'],'VERIFY_METHOD_SEQUENCE')
        wrong = hypothesis('R01','D01',method='M29',family='F8',
                           objective='COMPARE_EXECUTED_PARTICIPATION')
        self.assertEqual(validate(reply(DISCOVERY,[wrong]), request)['accepted'],0)
        for method, family, objective in (
                ('M01','F8','COMPARE_RELATIVE_PERFORMANCE'),
                ('M03','F2','COMPARE_DERIVATIVES_CONTEXT')):
            candidate = hypothesis('R01','D01',method=method,family=family,objective=objective)
            self.assertEqual(validate(reply(DISCOVERY,[candidate]), request)['accepted'],1)
        wrong = hypothesis('R01','D01',method='M03',family='F2',
                           objective='COMPARE_RELATIVE_PERFORMANCE')
        self.assertEqual(validate(reply(DISCOVERY,[wrong]), request)['accepted'],0)

    def test_discovery_shared_literals_preserve_every_observation_and_citation(self):
        from researcher.ai_core import FILE_TRANSPORT
        research = AIResearch(model_view=ai_view.VIEW, transport=FILE_TRANSPORT)
        rows = [discovery_row('SYM'+str(i), hex(i+1)[2:].zfill(64)) for i in range(20)]
        for row in rows:
            row['routes'] = ['A_FIXED_WINDOW_PRESSURE_PRECURSOR']
        request = research._request(DISCOVERY, rows, at=AT, mode='AUTHENTIC_REPLAY',
            extra={'omitted_count':0}, config=load_config())
        compressed = ai_view.analytical_view(request)
        original = ai_view.analytical_view({**request, 'input_budget_policy':'UNSHARED_TEST'})
        records, values = compressed.pop('shared_records'), compressed.pop('shared_values')
        def expand(value):
            if isinstance(value, dict):
                return {key:expand(item) for key,item in value.items()}
            if isinstance(value, list):
                return [expand(item) for item in value]
            if isinstance(value, tuple):
                return [expand(item) for item in value]
            if isinstance(value, str) and value in records:
                return expand(records[value])
            if isinstance(value, str) and value in values:
                return values[value]
            return value
        self.assertEqual(encode(expand(compressed),compact=True), encode(original,compact=True))
        self.assertLess(len(encode(ai_view.analytical_view(request),compact=True)),
                        len(encode(original,compact=True)))

    def test_response_objective_requires_v2_and_one_frozen_m05_reference(self):
        research = AIResearch(model_view=ai_view.VIEW)
        row = discovery_row('AAA','b'*64)
        row['citations']['b'*64]['scope'] = 'FROZEN_REFERENCE'
        request = research._request(DISCOVERY,[row],at=AT,mode='AUTHENTIC_REPLAY',
            extra={'omitted_count':0},config=load_config())
        candidate = hypothesis('R01','D01',objective='TEST_OPPOSING_RESPONSE_AFTER_RECLAIM')
        for policy, expected in (('M05_RECLAIM_V1',0),('M05_SEQUENCE_V2',1)):
            self.assertEqual(validate(reply(DISCOVERY,[candidate]),
                {**request,'investigation_reply_policy':policy})['accepted'],expected)
        wrong = hypothesis('R01','D01',family='F2',method='M05',
                           objective='TEST_OPPOSING_RESPONSE_AFTER_RECLAIM')
        self.assertEqual(validate(reply(DISCOVERY,[wrong]),
            {**request,'investigation_reply_policy':'M05_SEQUENCE_V2'})['accepted'],0)

    def test_canonical_roundtrip_and_stage_scoped_aliases(self):
        research = AIResearch(model_view=ai_view.VIEW)
        request = research._request(DISCOVERY, [discovery_row('AAA', 'b' * 64),
            discovery_row('BBB', 'c' * 64)], at=AT, mode='AUTHENTIC_REPLAY',
            extra={'omitted_count': 0}, config=load_config())
        args, fingerprint, pages = packet(request, DIRECTORY)
        self.assertEqual((args, fingerprint, pages), packet(json.loads(encode(request)), DIRECTORY))
        self.assertTrue(all(len(page.encode()) <= 12288 for page in pages))
        view = ''.join(json.loads(page)['text'] for page in pages)
        self.assertIn('100.123456789123456789', view)
        self.assertIn('Blueprint: preselected 1H/4H candle', view)
        self.assertIn('Automatic trial: first UTC candle on analyzed interval, including 15m.', view)
        self.assertNotIn('b' * 64, view)
        self.assertNotIn('deciding_factor', view)
        self.assertNotIn('material_sha256', view)
        self.assertIn('Never open skill files', args['brief'])

        valid = hypothesis('R01', 'D01')
        checked = validate(reply(DISCOVERY, [valid,
            hypothesis('R01', 'D02'), hypothesis('R02', 'E02'),
            hypothesis('R02', 'P01'), valid, hypothesis('R02', 'D02', family='F1')]), request)
        self.assertEqual(checked['accepted'], 1)
        self.assertEqual(checked['accepted_rows'][0]['support'], ['b' * 64])
        self.assertEqual(checked['accepted_rows'][0]['question'], 'VERIFY_METHOD_SEQUENCE')
        self.assertEqual([item['code'] for item in checked['rejected_rows']], ['AGENT_REPLY_CITATION'] * 3 +
            ['AGENT_REPLY_DUPLICATE_HYPOTHESIS', 'AGENT_REPLY_ADVICE'])
        self.assertEqual(valid['support'], ['D01'])

    def test_discovery_rationale_may_cite_row_alias_but_not_other_numbers(self):
        research = AIResearch(model_view=ai_view.VIEW)
        request = research._request(DISCOVERY, [discovery_row('AAA', 'b' * 64)], at=AT,
            mode='AUTHENTIC_REPLAY', extra={'omitted_count': 0}, config=load_config())
        cited = hypothesis('R01', 'D01')
        cited['rationale'] = 'Compare D01 with the later close'
        checked = validate(reply(DISCOVERY, [cited]), request)
        self.assertEqual(checked['accepted'], 1)
        self.assertEqual(checked['accepted_rows'][0]['rationale'], cited['rationale'])
        numeric = hypothesis('R01', 'D01')
        numeric['rationale'] = 'Compare D01 with a 2 percent move'
        checked = validate(reply(DISCOVERY, [numeric]), request)
        self.assertEqual(checked['accepted'], 0)
        self.assertEqual(checked['rejected_rows'], [{'row_index': 1, 'row_id': 'R01',
            'code': 'AGENT_REPLY_ADVICE', 'field': 'rationale_or_falsifier'}])
        missing_direction = hypothesis('R01', 'D01')
        missing_direction['rival_direction'] = None
        checked = validate(reply(DISCOVERY, [missing_direction]), request)
        self.assertEqual(checked['accepted'], 1)
        self.assertEqual(checked['accepted_rows'][0]['rival_direction'], 'NULL')

    def test_conflicting_canonical_evidence_identity_fails_closed(self):
        first = discovery_row('AAA', 'fact')
        second = discovery_row('BBB', 'fact')
        second['citations']['fact']['values']['close'] = '9'
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_ALIAS_COLLISION'):
            ai_view.alias_map({'stage': DISCOVERY, 'evidence': [first, second]})

    def test_official_funding_point_and_missing_full_method(self):
        api, _, _, at, _ = synthetic_6b()
        member = next(i for i in api.instruments if i.native_symbol == 'BTCUSDT')
        scope = {'id': 'row', 'native_symbol': 'BTCUSDT', 'timeframe': '15m',
            'cutoff': CUTOFF, 'citations': {'fact': 'public-source observation'}}
        points = specialist_points({'current_economics': {'BTCUSDT': [{
            'values': {'lastFundingRate': '0.000123456'}, 'source_time_utc': at,
            'received_at_utc': at, 'source_response_sha256': 'a' * 64}]}},
            {'BTCUSDT': member}, as_of=at, mode='SYNTHETIC')
        choice = {'row_id': 'row', 'support': ['fact'], 'method': 'M27', 'family': 'F9',
            'question': 'CHECK_SOURCE_FIDELITY', 'objective': 'CHECK_CURRENT_POINT'}
        planner = QueryPlanner()
        answer = planner.opportunity(choice, scope, start=CUTOFF, as_of=at,
            points=points, adapter=lambda _: self.fail('point query performed a new read'))
        self.assertEqual(answer['status'], 'VERIFIED_POINT_OBSERVATION')
        self.assertEqual(answer['fact'].value['lastFundingRate'], '0.000123456')
        gap = planner.opportunity({**choice, 'objective': 'CHECK_SOURCE_SCOPE'}, scope,
            start=CUTOFF, as_of=at, points=points, adapter=lambda _: self.fail('unsupported history read'))
        self.assertEqual(gap, {'status': 'UNKNOWN', 'reason': 'RATE_KIND_ACTUAL_INTERVAL_UNITS_AND_ALIGNED_MARK_INDEX'})

    def test_current_point_route_is_narrowly_bound_to_declared_methods(self):
        research = AIResearch(model_view=ai_view.VIEW)
        request = research._request(DISCOVERY, [discovery_row('AAA', 'b' * 64)], at=AT,
            mode='AUTHENTIC_REPLAY', extra={'omitted_count': 0}, config=load_config())
        point = hypothesis('R01', 'D01', family='F8', method='M29',
                           objective='CHECK_CURRENT_POINT')
        checked = validate(reply(DISCOVERY, [point]), request)
        self.assertEqual(checked['accepted'], 1)
        self.assertEqual(checked['accepted_rows'][0]['question'], 'CHECK_SOURCE_FIDELITY')
        closed = hypothesis('R01', 'D01', family='F8', method='M29')
        checked = validate(reply(DISCOVERY, [closed]), request)
        self.assertEqual(checked['accepted_rows'][0]['question'], 'VERIFY_METHOD_SEQUENCE')
        unsupported = hypothesis('R01', 'D01', family='F4', method='M22',
                                 objective='CHECK_CURRENT_POINT')
        checked = validate(reply(DISCOVERY, [unsupported]), request)
        self.assertEqual(checked['accepted'], 0)
        self.assertEqual(checked['rejected_rows'][0]['code'], 'AGENT_REPLY_ADVICE')

    def test_shortlist_contradictions_retain_their_explicit_family_targets(self):
        card = {'id': 'card', 'primary_family': 'F4', 'families': ['F4', 'F2'],
                'reference': {'id': 'frozen-reference'}, 'formation_citations': [],
                'citations': {'break': {'kind': 'RECLAIM_DISCONFIRMS_STRAIGHT_BREAK'},
                              'reclaim': {'kind': 'RECLAIM'},
                              'unknown': {'kind': 'OTHER'}},
                'rivals': [{'family': 'F2', 'contradicting_ids': ['break']}]}
        request = {'stage': FINAL, 'model_view': ai_view.VIEW, 'card_limit': 1,
                   'evidence': [card], 'assessment_evidence': {}}
        _, aliases, _, _ = ai_view.alias_map(request)
        row = {'id': 'C01', 'interpretation': 'F4', 'rival': 'F2', 'stage': 'DEVELOPING',
               'decision': 'WATCH', 'support': [aliases['reclaim']],
               'contradiction': [aliases['break'], aliases['unknown']],
               'next_question': 'NEXT_CLOSED_RESPONSE', 'deciding_factor': 'EARLY_SEQUENCE'}
        original = {**reply(FINAL, [row]), 'assessment': {
            'finding': 'WATCH_ONLY', 'citations': [aliases['reclaim']]}}
        raw = encode(original)
        checked = validate(original, request)
        self.assertEqual(checked['accepted'], 1)
        self.assertEqual(encode(original), raw)
        self.assertEqual(checked['reply']['rows'][0]['contradiction'], ['break', 'unknown'])
        self.assertEqual(checked['contradiction_attributions'], [
            {'card_id': 'card', 'citation_id': 'break', 'interpretation': 'F4', 'rival': 'F2',
             'card_reference_id': 'frozen-reference', 'contradicted_families': ['F2']},
            {'card_id': 'card', 'citation_id': 'unknown', 'interpretation': 'F4', 'rival': 'F2',
             'card_reference_id': 'frozen-reference', 'contradicted_families': []},
        ])

    def test_summary_distinguishes_coverage_and_analytical_resolution(self):
        report = {'mode': 'AUTHENTIC_REPLAY', 'release_status': 'PARTIAL', 'completed_at_utc': AT,
                  'coverage': {'eligible_contracts': 4}, 'shortlist': [], 'watches': [],
                  'near_misses': [], 'invalidations': [], 'not_reviewed_budget': [], 'time_gaps': [],
                  'costs': {'http_requests': 0, 'response_bytes': 0, 'wall_ms': 0}, 'source_faults': []}
        report['packs'] = [
            {'timeframe': tf, 'cutoff_utc': CUTOFF, 'requested': 3, 'returned': 2, 'evaluated': 2,
             'missing': 1, 'failed': 1, 'column_ids': [], 'per_formula': {}, 'evaluated_symbols': symbols}
            for tf, symbols in (('15m', ['AUSDT', 'BUSDT']), ('1h', ['AUSDT', 'CUSDT']))]
        report['ai_research'] = {'state': 'AI_RESEARCH_COMPLETE', 'stages': {
            DISCOVERY: {'status': 'ACCEPTED', 'accepted': 1, 'omitted_count': 2},
            FINAL: {'status': 'ACCEPTED', 'accepted': 1, 'omitted_count': 3,
                    'contradiction_attributions': [{'interpretation': 'F4', 'contradicted_families': ['F2']}]}},
            'investigations': [{'status': 'VERIFIED_SOURCE_OBSERVATION',
                                'analytical_resolution': 'INTERPRETATION_PENDING'},
                               {'status': 'UNKNOWN', 'analytical_resolution': 'UNRESOLVED'}]}
        self.assertIn('3 unique contracts across 4 observed symbol-timeframes.', coverage_summary(report))
        summary = research_summary(report)
        self.assertIn('Discovery packet omitted 2 observed symbol-timeframes.', summary)
        self.assertIn('Shortlist packet omitted 3 cards', summary)
        self.assertIn('1/2 verified source observations; pending analytical interpretations: 1; '
                      'investigations without returned observations: 1.', summary)
        self.assertIn('1 target another family', summary)

    def test_shortlist_sharing_round_trips_exact_records_and_text(self):
        finding = {'value': '100.123456789123456789', 'occurred_from': CUTOFF,
                   'verdict': 'CONTRADICTION', 'source_id': 'OFFICIAL_BINANCE'}
        status = 'IMPLEMENTED_AND_INDEPENDENTLY_ORACLE_TESTED_OFFLINE'
        view = {key: [] for key in ('dossiers', 'facts', 'provenance', 'method_definitions',
            'method_availability', 'investigations', 'assessment_evidence')}
        view['facts'] = [{'cite': 'E01', 'finding': finding, 'raw_alias': '~B01'}]
        view['investigations'] = [{'cite': 'A01', 'observation': finding, 'raw_alias': '~V01'}]
        view['method_availability'] = [{'method': method, 'status': status} for method in ('M01', 'M02', 'M03')]
        compact = ai_view._share_shortlist_literals(view)
        records = compact.pop('shared_records')
        values = compact.pop('shared_values')
        self.assertEqual(list(records.values()), [finding])
        self.assertEqual(list(values.values()), [status])
        self.assertNotIn('~B01', records)
        self.assertNotIn('~V01', values)

        def expand(value):
            if isinstance(value, dict):
                return {key: expand(item) for key, item in value.items()}
            if isinstance(value, list):
                return [expand(item) for item in value]
            if isinstance(value, str):
                return records.get(value, values.get(value, value))
            return value

        self.assertEqual(expand(compact), view)

    def test_offline_trial_cannot_use_native_identity(self):
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
            AIResearch(model_view=ai_view.VIEW, offline_frame_trial=True, identity={'model': 'fixture'})

    def test_stage_specific_native_budget_is_frozen_and_bounded(self):
        config = load_config()
        limits = Limits(**config['ai_core'])
        self.assertEqual(limits.max_input_bytes, MAX_BRIEF_BYTES)
        self.assertEqual(limits.max_native_shortlist_input_bytes, NATIVE_SHORTLIST_MAX_BYTES)

        for provider, adapter in (('codex', 'CODEX_ROLLOUT_0169'),
                                  ('opencode', 'OPENCODE_V2_SESSION_PART')):
            with self.subTest(provider=provider):
                identity = {'provider': provider, 'adapter': adapter, 'model': 'fixture-model'}
                research = AIResearch(identity=identity, model_view=ai_view.VIEW, limits=limits)
                discovery = research._request(DISCOVERY, [], at=AT, mode='LIVE',
                    extra={'omitted_count': 0}, config=config)
                self.assertEqual(discovery['max_input_bytes'], MAX_BRIEF_BYTES)
                self.assertNotIn('input_budget_policy', discovery)
                shortlist = research._request(FINAL, [], at=AT, mode='LIVE',
                    extra={'omitted_count': 0, 'context': {'fixture': 'closed-market evidence ' * 1750}},
                    config=config)
                self.assertEqual(shortlist['max_input_bytes'], NATIVE_SHORTLIST_MAX_BYTES)
                self.assertEqual(shortlist['input_budget_policy'], NATIVE_SHORTLIST_BUDGET)
                brief = review_brief(shortlist)
                self.assertGreater(len(brief.encode()), MAX_BRIEF_BYTES)
                _, _, frames = packet(shortlist, DIRECTORY)
                self.assertEqual(len(frames), 5)
                self.assertTrue(all(len(frame.encode()) <= 12288 for frame in frames))
                self.assertEqual(''.join(json.loads(frame)['text'] for frame in frames), brief)

                with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
                    review_brief(dict(discovery, input_budget_policy=NATIVE_SHORTLIST_BUDGET,
                                      max_input_bytes=NATIVE_SHORTLIST_MAX_BYTES))

                for changed in ({'native_identity': dict(identity, adapter='legacy')},
                                {'model': 'other-model'}, {'max_input_bytes': NATIVE_SHORTLIST_MAX_BYTES + 1},
                                {'max_input_bytes': True}, {'page_command_policy': None},
                                {'trade_authorization': True}, {'input_budget_policy': 'unknown'}):
                    with self.subTest(changed=changed), self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
                        review_brief({**shortlist, **changed})
                without_policy = {k: v for k, v in shortlist.items() if k != 'input_budget_policy'}
                with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
                    review_brief(without_policy)

        for limit in (False, 0, -1, 50001, '50000'):
            with self.subTest(limit=limit), self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
                Limits(max_native_shortlist_input_bytes=limit)

    def test_native_shortlist_policy_is_not_added_to_historical_material(self):
        config = load_config()
        limits = Limits(**config['ai_core'])
        identity = {'provider': 'codex', 'adapter': 'CODEX_ROLLOUT_0169', 'model': 'fixture-model'}
        historical = AIResearch(identity=identity, limits=limits)
        request = historical._request(FINAL, [], at=AT, mode='AUTHENTIC_REPLAY',
            extra={'omitted_count': 0}, config=config)
        self.assertEqual(request['max_input_bytes'], MAX_BRIEF_BYTES)
        self.assertNotIn('input_budget_policy', request)
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
            review_brief({**request, 'input_budget_policy': NATIVE_SHORTLIST_BUDGET})

    def test_two_stage_pipeline_with_partial_reply_or_valid_empty(self):
        for empty in (False, True):
            with self.subTest(empty=empty):
                requests = []
                def gateway(request, remaining):
                    requests.append(request)
                    self.assertEqual(packet(request, DIRECTORY), packet(json.loads(encode(request)), DIRECTORY))
                    labels, _, assessment, scopes = ai_view.alias_map(request)
                    stage = request['stage']
                    if stage == DISCOVERY:
                        row = next(r for r in request['evidence'] if r['native_symbol'] == 'CONTROLUSDT')
                        choice = hypothesis(labels[row['id']], next(iter(scopes[row['id']])))
                        chosen = [] if empty else [{**choice, 'row_id': 'C01'}, choice]
                        response = reply(stage, chosen)
                    else:
                        self.assertEqual([item['status'] for item in request['investigations']],
                                         [] if empty else ['VERIFIED_SOURCE_OBSERVATION'])
                        rows = []
                        for card in request['evidence']:
                            primary = card.get('primary_family')
                            supplied = card.get('rivals', [])
                            material = [h for h in supplied if isinstance(h, dict)
                                and h.get('family') not in {primary, 'NULL'}
                                and bool((set(h.get('supporting_ids', ())) | set(h.get('contradicting_ids', ())))
                                    & set(card['citations']))]
                            known = [h for h in supplied if isinstance(h, dict)
                                and h.get('family') not in {primary, 'NULL'}]
                            rival = (material or known)[0]['family'] if material or known else 'NULL'
                            rows.append({'id': labels[card['id']], 'interpretation': 'NULL', 'rival': rival,
                                'stage': 'UNKNOWN', 'decision': 'DECLINE',
                                'support': [next(iter(scopes[card['id']]))], 'contradiction': [],
                                'next_question': 'SAME_REFERENCE_RIVAL' if rival != 'NULL' else 'SOURCE_GAP',
                                'deciding_factor': 'NO_SUPPORTED_FORMATION'})
                        response = {**reply(stage, rows), 'assessment': {'finding': 'SOURCE_OR_COVERAGE_GAP',
                            'citations': [next(iter(assessment.values()))]}}
                    raw = encode(response)
                    return {'raw': raw, 'collector': {'status': 'SYNTHETIC_RECEIPT', 'observed_model_attempts': 1},
                        'receipt': {'native_invocation_verified': True, 'skill_and_request_read_completely': True,
                            'unauthorized_tool_operations': 0, 'native_identity': None,
                            'material_sha256': request['material_sha256'],
                            'reply_sha256': digest(raw.encode()), 'model_requests': 1}}

                api, client, sources, stamp, _ = synthetic_6b()
                research = AIResearch(model_view=ai_view.VIEW, gateway=gateway, packet_directory=DIRECTORY)
                report = scan_market_research(api=api, client=client, sources=sources, mode=sources.mode,
                    clock=lambda: stamp, ledger_path=':memory:', ai_research=research)
                self.assertEqual([r['stage'] for r in requests], [DISCOVERY, FINAL], research.status['stages'])
                self.assertEqual(research.status['state'], 'AI_RESEARCH_COMPLETE')
                first = research.status['stages'][DISCOVERY]
                self.assertEqual(first['accepted'], 0 if empty else 1)
                self.assertIn('raw_reply', research.status['stages'][FINAL])
                candidates = research.status['stages'][FINAL]['candidate_ids']
                self.assertEqual(requests[-1]['candidate_manifest'], {'count': len(candidates),
                    'sha256': digest(encode(candidates, compact=True).encode())})
                self.assertNotIn('candidate_ids', requests[-1])
                self.assertEqual(report['shortlist'], [])
                self.assertIs(report['trade_authorization'], False)
