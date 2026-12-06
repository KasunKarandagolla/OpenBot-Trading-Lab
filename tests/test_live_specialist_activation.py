"""Ordinary-runner activation of the named live specialist scope.

Everything here is offline: transport responses are stubs, the runner scan is
patched, and no credential is read or printed. These tests assert activation
wiring and default-deny boundaries, not live source qualification.
"""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from researcher.contracts import ContractError
from test_live_specialists import (AS_OF, FakeLiveClient, CUTOFF, derivatives,
    hypotheses, members, orderflow, relationships, rows)
from researcher.settings import ROOT, load_config, live_specialist_scope, validate_config
from researcher.transport import ProviderError, PublicHTTP

SCOPE = ['market_derivatives', 'market_relationships', 'orderflow_read']


class FakeResponse:
    def __init__(self, body=b'{"ok":true}', code=200, headers=None):
        self.body = body
        self.code = code
        self.headers = headers or {}

    def read(self, size):
        return self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        return self.responses.pop(0)


def call_payload(name):
    return {'jsonrpc': '2.0', 'method': 'tools/call',
            'params': {'name': name, 'arguments': {}}}


class ScopeConfigurationTests(unittest.TestCase):
    def test_manifest_names_each_qualified_operation_individually(self):
        self.assertEqual(sorted(live_specialist_scope()), SCOPE)
        result = validate_config(load_config())
        self.assertEqual(result['live_specialist_scope'], SCOPE)

    def test_absent_or_empty_scope_stays_default_denied(self):
        config = copy.deepcopy(load_config())
        del config['live_specialist_scope']
        self.assertEqual(live_specialist_scope(config), frozenset())
        validate_config(config)
        config['live_specialist_scope'] = []
        self.assertEqual(live_specialist_scope(config), frozenset())
        validate_config(config)

    def test_scope_rejects_unknown_duplicate_and_malformed_entries(self):
        for bad in (['screener_run'], ['orderflow_read', 'orderflow_read'],
                    'orderflow_read', [None], {'orderflow_read': True}, [1]):
            with self.subTest(bad=bad):
                config = copy.deepcopy(load_config())
                config['live_specialist_scope'] = bad
                with self.assertRaisesRegex(ContractError, 'PRODUCTION_SPECIALIST_SCOPE'):
                    validate_config(config)
                with self.assertRaisesRegex(ContractError, 'PRODUCTION_SPECIALIST_SCOPE'):
                    live_specialist_scope(config)


class NamedScopeTransportTests(unittest.TestCase):
    def test_scope_keeps_ordinary_reads_and_denies_every_other_specialist(self):
        opener = FakeOpener([FakeResponse(b'{"tools":[]}'), FakeResponse(b'{"ok":true}')])
        with patch.dict(os.environ), patch.object(Path, 'home',
                                                  return_value=Path(tempfile.mkdtemp())):
            os.environ.pop('OPENBOT_BASIS_TOKEN', None)
            http = PublicHTTP(live_specialists={'orderflow_read'}, opener=opener)
            # Ordinary read operations keep working for the same client.
            http.request('basis', payload=call_payload('market_candles'))
            self.assertEqual(len(opener.requests), 1)
            budget = http.remaining
            # Every operation outside the named scope stays explicitly denied.
            for name in ('market_derivatives', 'market_relationships', 'chart_link'):
                with self.subTest(name=name):
                    with self.assertRaisesRegex(ProviderError, 'MCP_TOOL_NOT_ALLOWED'):
                        http.request('basis', payload=call_payload(name))
            self.assertEqual(len(opener.requests), 1)
            self.assertEqual(http.remaining, budget)
            # The named operation is dispatched.
            http.request('basis', payload=call_payload('orderflow_read'))
            self.assertEqual(len(opener.requests), 2)

    def test_scope_never_widens_the_bounded_request_shape(self):
        from researcher.basis import BasisMCP
        http = PublicHTTP(live_specialists={'orderflow_read'})
        client = BasisMCP(qualification=True, live_specialists={'orderflow_read'}, http=http)
        client.initialized = True
        client.tools['orderflow_read'] = {'inputSchema': {
            'properties': {k: {} for k in ('symbol', 'exchange', 'market', 'timeframe',
                                           'candleTime', 'levels', 'includeSignals')},
            'required': []}}
        with self.assertRaisesRegex(ContractError, 'BOUNDED_SPECIALIST_PROBE_REQUIRED'):
            client.call('orderflow_read', {'symbol': 'BTCUSDT', 'exchange': 'binance',
                'market': 'futures', 'timeframe': '1m', 'candleTime': 1796456340,
                'levels': 41, 'includeSignals': False})
        self.assertEqual(http.remaining, PublicHTTP().remaining)


class OrdinaryRunnerActivationTests(unittest.TestCase):
    def test_file_worker_passes_the_named_scope_into_the_ordinary_scan(self):
        from researcher import openbot_runner as runner
        (ROOT/'work').mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT/'work') as temp, \
                patch.object(runner, 'BASE', Path(temp)), \
                patch.object(runner, 'load_private', side_effect=AssertionError('private')):
            job = '20261205T000000Z-' + 'c'*32
            folder = runner._job(job)
            state = {'job_id': job, 'state': 'STARTING',
                'review_transport': runner.FILE_TRANSPORT, 'commit': 'a'*40,
                'authorization': 'OWNER_REQUEST_REQUIRED; NOT_INDEPENDENTLY_ATTESTED',
                'provider_model': {'provider': None, 'model': None},
                'created_at_utc': '2026-12-05T00:00:00Z', 'trade_authorization': False}
            runner._write(folder/'state.json', state)
            report = {'ai_research': {'state': 'AI_RESEARCH_COMPLETE'},
                      'trade_authorization': False, 'shortlist': []}
            captured = {}

            def scan(**kwargs):
                captured.update(kwargs)
                return report

            with patch('researcher.discovery.scan_market_research', side_effect=scan):
                result = runner.run_file_job(job)
        self.assertEqual(result['state'], 'COMPLETED')
        self.assertEqual(sorted(captured['live_specialists']), SCOPE)

    def test_non_live_mode_still_rejects_a_live_scope(self):
        from researcher.discovery import scan_market_research
        with self.assertRaisesRegex(ContractError, 'LIVE_SPECIALIST_SCOPE_REQUIRES_LIVE_MODE'):
            scan_market_research(mode='SYNTHETIC',
                                 live_specialists={'orderflow_read'})


class MethodRequiredTriggeringTests(unittest.TestCase):
    def test_derivatives_point_is_acquired_from_the_method_not_the_objective(self):
        from researcher.ai_core import live_specialist_observations
        chosen = [{**hypothesis, 'objective': 'TEST_FORMATION'}
                  for hypothesis in hypotheses()
                  if hypothesis['method'] in {'M26', 'M27'}]
        client = FakeLiveClient({'market_derivatives': derivatives()})
        specialist, points, _, _, _, faults = live_specialist_observations(
            chosen, rows(), members(), client=client, as_of=AS_OF, mode='LIVE')
        self.assertEqual([name for name, _ in client.calls], ['market_derivatives'])
        self.assertIn(('ETHUSDT', 'M26'), points)
        self.assertIn(('ETHUSDT', 'M27'), points)
        self.assertFalse(faults)

    def test_structure_question_can_request_participation_without_method_id(self):
        from researcher.ai_core import live_specialist_observations
        client = FakeLiveClient({'orderflow_read': orderflow()})
        hypothesis = {**hypotheses()[0], 'method': 'M02', 'family': 'F4',
                      'objective': 'COMPARE_EXECUTED_PARTICIPATION'}
        _, _, context, _, evidence, faults = live_specialist_observations(
            [hypothesis], rows(), members(), client=client, as_of=AS_OF, mode='LIVE')
        self.assertEqual([name for name, _ in client.calls], ['orderflow_read'])
        self.assertIn(('ETHUSDT', '15m', 'M02', 'F4'), context)
        self.assertTrue(evidence)
        self.assertFalse(faults)

    def test_structure_question_reuses_existing_qualified_flow(self):
        from researcher.ai_core import live_specialist_observations
        original = hypotheses()[0]
        first = FakeLiveClient({'orderflow_read': orderflow()})
        specialist, _, context, _, _, _ = live_specialist_observations(
            [original], rows(), members(), client=first, as_of=AS_OF, mode='LIVE')
        self.assertTrue(specialist)
        second = FakeLiveClient({})
        candidate = {**original, 'method': 'M02', 'family': 'F4',
                     'objective': 'COMPARE_EXECUTED_PARTICIPATION'}
        _, _, linked, _, _, faults = live_specialist_observations(
            [candidate], rows(), members(), client=second, as_of=AS_OF, mode='LIVE',
            existing_specialist=specialist)
        self.assertEqual(second.calls, [])
        self.assertEqual(linked[('ETHUSDT','15m','M02','F4')], next(iter(specialist.values())))
        self.assertFalse(faults)

    def test_structure_questions_can_request_relative_or_derivatives_context(self):
        from researcher.ai_core import live_specialist_observations
        source = hypotheses()
        relative = {**source[3], 'method':'M01', 'family':'F8',
                    'objective':'COMPARE_RELATIVE_PERFORMANCE'}
        derivatives_question = {**source[1], 'method':'M03', 'family':'F2',
                                'objective':'COMPARE_DERIVATIVES_CONTEXT'}
        client = FakeLiveClient({'market_relationships':relationships(),
                                 'market_derivatives':derivatives()})
        _, _, context, _, _, faults = live_specialist_observations(
            [relative, derivatives_question], rows(), members(), client=client, as_of=AS_OF, mode='LIVE')
        self.assertEqual({name for name, _ in client.calls},
                         {'market_relationships','market_derivatives'})
        self.assertIn(('ETHUSDT','1h','M01','F8'),context)
        self.assertIn(('ETHUSDT','1h','M03','F2'),context)
        self.assertFalse(faults)

    def test_structure_question_without_participation_need_makes_no_flow_call(self):
        from researcher.ai_core import live_specialist_observations
        client = FakeLiveClient({'orderflow_read': orderflow()})
        hypothesis = {**hypotheses()[0], 'method': 'M02', 'family': 'F4',
                      'objective': 'DISTINGUISH_RIVAL'}
        live_specialist_observations([hypothesis], rows(), members(),
                                    client=client, as_of=AS_OF, mode='LIVE')
        self.assertEqual(client.calls, [])

    def test_uncapped_basis_transport_can_acquire_specialist_evidence(self):
        from researcher.ai_core import live_specialist_observations
        class UncappedClient(FakeLiveClient):
            def call(self, name, arguments):
                self.http.remaining = 10
                try:
                    return super().call(name, arguments)
                finally:
                    self.http.remaining = None
        client = UncappedClient({'market_derivatives': derivatives()}, budget=None)
        selected = [h for h in hypotheses() if h['method'] == 'M26']
        _, points, _, _, _, faults = live_specialist_observations(
            selected, rows(), members(), client=client, as_of=AS_OF, mode='LIVE')
        self.assertIn(('ETHUSDT', 'M26'), points)
        self.assertFalse(faults)

    def test_answered_measurements_are_reused_instead_of_refetched(self):
        from researcher.ai_core import live_specialist_observations
        first = FakeLiveClient({'orderflow_read': orderflow(),
            'market_derivatives': derivatives(), 'market_relationships': relationships()})
        answered_flow, answered_points, _, _, _, _ = live_specialist_observations(
            hypotheses(), rows(), members(), client=first, as_of=AS_OF, mode='LIVE')
        client = FakeLiveClient({})
        specialist, points, _, _, _, faults = live_specialist_observations(
            hypotheses(), rows(), members(), client=client, as_of=AS_OF, mode='LIVE',
            existing_points=answered_points, existing_specialist=answered_flow)
        self.assertEqual(client.calls, [])
        self.assertEqual((specialist, points, faults), ({}, {}, []))

    def test_stale_existing_point_is_not_treated_as_answered(self):
        from dataclasses import replace
        from researcher.ai_core import live_specialist_observations
        selected = [h for h in hypotheses() if h['method'] == 'M26']
        first = FakeLiveClient({'market_derivatives': derivatives()})
        _, points, _, _, _, _ = live_specialist_observations(
            selected, rows(), members(), client=first, as_of=AS_OF, mode='LIVE')
        stale = replace(points[('ETHUSDT','M26')], max_age_seconds=1)
        self.assertFalse(stale.usable(as_of=AS_OF, native_symbol='ETHUSDT', qualified=True))
        second = FakeLiveClient({'market_derivatives': derivatives()})
        _, renewed, _, _, _, faults = live_specialist_observations(
            selected, rows(), members(), client=second, as_of=AS_OF, mode='LIVE',
            existing_points={('ETHUSDT','M26'):stale})
        self.assertEqual(len(second.calls),1)
        self.assertIn(('ETHUSDT','M26'),renewed)
        self.assertFalse(faults)

    def test_a_failed_source_is_asked_once_for_the_same_window(self):
        from researcher.ai_core import live_specialist_observations
        first = hypotheses()[0]
        repeated = [first, {**first, 'family': 'F2'}, {**first, 'family': 'F6'}]
        client = FakeLiveClient({'orderflow_read': ProviderError('HTTP_503')})
        _, _, _, _, _, faults = live_specialist_observations(
            repeated, rows(), members(), client=client, as_of=AS_OF, mode='LIVE')
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(len(faults), 1)
        self.assertEqual(faults[0]['source_operation'], 'orderflow_read')

        derivatives_client = FakeLiveClient(
            {'market_derivatives': ProviderError('HTTP_503')})
        _, points, _, _, _, faults = live_specialist_observations(
            [h for h in hypotheses() if h['method'] in {'M26', 'M27'}],
            rows(), members(), client=derivatives_client, as_of=AS_OF, mode='LIVE')
        self.assertEqual(len(derivatives_client.calls), 1)
        self.assertEqual(len(faults), 1)
        self.assertEqual(points, {})


class ShortlistSpecialistVisibilityTests(unittest.TestCase):
    def test_acquisition_summary_is_rendered_for_the_shortlist_stage(self):
        from researcher import ai_view
        from researcher.ai_core import AIResearch, FINAL, live_specialist_acquisition
        status = {'live_specialist_evidence': [{'source_operation': 'orderflow_read',
                      'native_symbol': 'ETHUSDT', 'timeframe': '15m', 'fact_ids': ['a'*64]}],
            'live_specialist_faults': [{'route': 'LIVE_SPECIALIST',
                      'source_operation': 'market_derivatives', 'native_symbol': 'ETHUSDT',
                      'timeframe': '1h', 'status': 'UNAVAILABLE_SOURCE',
                      'reason': 'PROVIDER_ERROR'}],
            'live_specialist_partial_fact_ids': ['b'*64]}
        summary = live_specialist_acquisition(status)
        self.assertEqual(len(summary['evidence']), 1)
        self.assertEqual(len(summary['faults']), 1)
        research = AIResearch(model_view=ai_view.VIEW)
        request = research._request(FINAL, [], at='2026-11-29T12:53:00Z', mode='LIVE',
            extra={'omitted_count': 0, 'assessment_evidence': {},
                   'live_specialist_acquisition': summary},
            config=load_config())
        view = ai_view.analytical_view(request)
        rendered = view['live_specialist_acquisition']
        self.assertEqual(len(rendered['evidence']), 1)
        self.assertEqual(rendered['evidence'][0]['source_operation'], 'orderflow_read')
        self.assertEqual(rendered['faults'][0]['status'], 'UNAVAILABLE_SOURCE')
        self.assertNotIn('a'*64, json.dumps(rendered))
        empty = live_specialist_acquisition({})
        self.assertEqual(empty, {'evidence': [], 'faults': [], 'partial_fact_ids': []})


class GuidanceInstructionTests(unittest.TestCase):
    def test_both_guidance_files_state_the_required_interpretation_rules(self):
        v2 = (ROOT/'.agents/skills/market-research-review/ai-core-v2.md').read_text(encoding='utf-8')
        legacy = (ROOT/'.agents/skills/market-research-review/ai-core.md').read_text(encoding='utf-8')
        for name, text in (('v2', v2), ('legacy', legacy)):
            with self.subTest(file=name):
                self.assertIn('not independent confirmations', text)
                self.assertIn('missing evidence is UNKNOWN', text)
                self.assertIn('the size of the move', text)
                self.assertIn('change the conclusion', text)
        self.assertIn('Do not force a shortlist', v2)
        self.assertIn('M25/M26/M27/M29', v2)
        self.assertIn('one reading of price', v2)


if __name__ == '__main__':
    unittest.main()
