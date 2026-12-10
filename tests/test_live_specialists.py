"""Focused tests for the live Basis specialist acquisition path.

These tests use synthetic response fixtures with the same contracts as the
retained owner probes. They do not make network requests, do not print the
credential and do not claim live source certification.
"""
import copy
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from researcher.contracts import ContractError
from researcher.query_planner import QueryPlanner
from researcher.replay import synthetic_6b
from researcher.specialists import (derivatives_observation, live_aggregate_bins,
    orderflow_flow_totals, relationships_observation)
from researcher.transport import ProviderError

AT = '2026-11-14T10:00:10Z'
RECEIVED = '2026-11-14T10:00:11Z'
AS_OF = '2026-11-14T10:00:12Z'
CUTOFF = '2026-11-14T10:00:00Z'


def members():
    api, _, _, _, _ = synthetic_6b()
    return {i.native_symbol: i for i in api.instruments}


def orderflow(full=True):
    data = {'symbol': 'ETHUSDT', 'exchange': 'binance', 'market': 'futures',
        'evidenceType': 'executed_trades', 'units': {'volume': 'base asset'},
        'candle': {'open': '2026-11-14T09:45:00Z', 'close': CUTOFF,
                   'complete': True, 'timeframe': '15m'},
        'from': '2026-11-14T09:45:01Z', 'to': CUTOFF,
        'dataAvailable': True, 'coverageComplete': True, 'capped': False,
        'levelsShown': 3, 'levelsTotal': 3, 'bucketSize': 1,
        'buyVolume': 6, 'sellVolume': 3, 'delta': 3,
        'footprint': [{'price': 1, 'buy': 1, 'sell': 0, 'delta': 1},
                      {'price': 2, 'buy': 2, 'sell': 1, 'delta': 1},
                      {'price': 3, 'buy': 3, 'sell': 2, 'delta': 1}]}
    if not full:
        data.update(capped=True, coverageComplete=False, levelsShown=2,
                    buyVolume=4, sellVolume=2, delta=2, footprint=data['footprint'][:2])
    return data


def derivatives():
    return {'symbol': 'ETHUSDT', 'exchange': 'binance', 'market': 'futures',
        'asOfUtc': '2026-11-14T09:59:30Z',
        'fetchedAt': int(datetime(2026, 11, 14, 9, 59, 30, tzinfo=timezone.utc).timestamp() * 1000),
        'openInterest': '123456.5', 'openInterestNotional': '5000000',
        'openInterestUnits': 'quote notional', 'basisPercent': '-0.03',
        'openInterestTrend': {'last': '123456.5', 'min': '100000', 'max': '130000',
                              'mean': '115000', 'median': '114000', 'defined': 10, 'of': 10},
        'funding': {'current': '0.0001', 'currentPercent': '0.01',
                    'annualisedPercent': '10.95', 'lastSettledRate': '0.00009',
                    'intervalHours': 8,
                    'nextFundingTime': int(datetime(2026, 11, 14, 12, 0,
                                                    tzinfo=timezone.utc).timestamp() * 1000),
                    'history': {'mean': '0.0001'}},
        'longShortRatio': '1.2', 'topTraderRatio': '1.1', 'takerDelta': '0.05'}


def relationships():
    start = int(datetime(2026, 11, 14, 8, 0, tzinfo=timezone.utc).timestamp())
    end = int(datetime(2026, 11, 14, 9, 0, tzinfo=timezone.utc).timestamp())
    return {'benchmark': 'BTCUSDT', 'symbols': ['ETHUSDT', 'BTCUSDT'],
        'timeframe': '1h', 'rollingWindow': 20, 'returnType': 'log',
        'loadFailures': [], 'relationships': [{
            'symbol': 'ETHUSDT', 'benchmark': 'BTCUSDT', 'from': start, 'to': end,
            'correlation': '0.8457', 'beta': '0.7923', 'rSquared': '0.7153',
            'assetReturnPct': '1.2', 'benchmarkReturnPct': '0.7',
            'relativeReturnPct': '0.5', 'alphaPerBarPct': '0.0471',
            'rollingCorrelation': '0.8', 'upsideCorrelation': '0.9',
            'downsideCorrelation': '0.7', 'observations': 98,
            'leadLag': {'bestLag': 0}, 'spread': {'halfLifeBars': 12,
                                                'hedgeRatio': '1.1', 'zScore': '0.2',
                                                'warning': None}}]}


class FakeLiveClient:
    def __init__(self, responses, *, budget=10):
        self.http = SimpleNamespace(remaining=budget, receipts=[])
        self.responses = responses
        self.calls = []

    def call(self, name, arguments):
        self.calls.append((name, copy.deepcopy(arguments)))
        self.http.remaining -= 1
        value = self.responses[name]
        if isinstance(value, Exception):
            raise value
        self.http.receipts.append({'http_status': 200, 'elapsed_ms': 5,
            'response_bytes': 100, 'response_sha256': (name.encode().hex() + 'a' * 64)[:64],
            'received_at_utc': RECEIVED})
        return value


def rows():
    return {
        'r22': {'id': 'r22', 'native_symbol': 'ETHUSDT', 'timeframe': '15m',
                'cutoff': CUTOFF, 'citations': {'fact': {}}},
        'r26': {'id': 'r26', 'native_symbol': 'ETHUSDT', 'timeframe': '1h',
                'cutoff': '2026-11-14T09:00:00Z', 'citations': {'fact': {}}},
        'r29': {'id': 'r29', 'native_symbol': 'ETHUSDT', 'timeframe': '1h',
                'cutoff': '2026-11-14T09:00:00Z', 'citations': {'fact': {}}},
    }


def hypotheses():
    return [
        {'row_id': 'r22', 'method': 'M22', 'family': 'F4', 'support': ['fact'], 'contradiction': [],
         'question': 'CHECK_SOURCE_FIDELITY', 'objective': 'TEST_FORMATION'},
        {'row_id': 'r26', 'method': 'M26', 'family': 'F2', 'support': ['fact'], 'contradiction': [],
         'question': 'CHECK_SOURCE_FIDELITY', 'objective': 'CHECK_CURRENT_POINT'},
        {'row_id': 'r26', 'method': 'M27', 'family': 'F9', 'support': ['fact'], 'contradiction': [],
         'question': 'CHECK_SOURCE_FIDELITY', 'objective': 'CHECK_CURRENT_POINT'},
        {'row_id': 'r29', 'method': 'M29', 'family': 'F8', 'support': ['fact'], 'contradiction': [],
         'question': 'CHECK_SOURCE_FIDELITY', 'objective': 'CHECK_CURRENT_POINT'},
    ]


class LiveSpecialistObservationTests(unittest.TestCase):
    def test_complete_orderflow_reaches_envelope_and_partial_totals_are_retained(self):
        from researcher.ai_core import live_specialist_observations
        client = FakeLiveClient({'orderflow_read': orderflow()})
        specialist, points, context, partials, evidence, faults = \
            live_specialist_observations(hypotheses()[:1], rows(), members(),
                client=client, as_of=AS_OF, mode='LIVE')
        fact = specialist[('ETHUSDT', '15m', 'M22', 'F4')]
        self.assertEqual(fact.timeframe, '15m')
        self.assertEqual(fact.window_end, CUTOFF)
        self.assertTrue(fact.usable(as_of=AS_OF, native_symbol='ETHUSDT',
                                    cutoff=CUTOFF, qualified=True))
        self.assertEqual(fact.value['observation']['buy_volume'], Decimal('6'))
        self.assertEqual(fact.value['observation']['source_operation'], 'orderflow_read')
        self.assertFalse(faults)
        self.assertEqual(len(evidence), 1)

        client = FakeLiveClient({'orderflow_read': orderflow(full=False)})
        specialist, points, context, partials, evidence, faults = \
            live_specialist_observations(hypotheses()[:1], rows(), members(),
                client=client, as_of=AS_OF, mode='LIVE')
        self.assertFalse(specialist)
        partial = context[('ETHUSDT', '15m', 'M22', 'F4')]
        self.assertFalse(partial.complete)
        self.assertFalse(partial.usable(as_of=AS_OF, native_symbol='ETHUSDT',
                                        cutoff=CUTOFF, qualified=True))
        self.assertIn('PARTIAL_CANDLE_COVERED_SUBWINDOW', partial.value['scope'])
        self.assertEqual(partials, [partial])

    def test_one_derivatives_response_serves_m26_and_m27_and_relationships_is_point(self):
        from researcher.ai_core import live_specialist_observations
        client = FakeLiveClient({'orderflow_read': orderflow(),
                                 'market_derivatives': derivatives(),
                                 'market_relationships': relationships()})
        specialist, points, context, partials, evidence, faults = \
            live_specialist_observations(hypotheses(), rows(), members(),
                client=client, as_of=AS_OF, mode='LIVE')
        self.assertEqual([name for name, _ in client.calls],
                         ['orderflow_read', 'market_derivatives', 'market_relationships'])
        self.assertIn(('ETHUSDT', 'M26'), points)
        self.assertIn(('ETHUSDT', 'M27'), points)
        self.assertIn(('ETHUSDT', 'M29'), points)
        m26, m27 = points[('ETHUSDT', 'M26')], points[('ETHUSDT', 'M27')]
        self.assertEqual(m26.response_hash, m27.response_hash)
        self.assertEqual(m26.timeframe, 'CURRENT')
        self.assertFalse(m26.usable(as_of=AS_OF, native_symbol='ETHUSDT',
                                    cutoff=points[('ETHUSDT', 'M29')].window_end))
        self.assertTrue(m26.usable(as_of=AS_OF, native_symbol='ETHUSDT', qualified=True))
        self.assertEqual(m26.value['open_interest_units'], 'quote notional')
        self.assertIn('NO_DATED_OI_SERIES', m26.value['scope'])
        self.assertEqual(m27.value['funding']['interval_hours'], 8)
        relationship = points[('ETHUSDT', 'M29')]
        self.assertTrue(relationship.usable(as_of=AS_OF, native_symbol='ETHUSDT', qualified=True))
        self.assertFalse(relationship.usable(as_of=AS_OF, native_symbol='ETHUSDT',
                                             cutoff=CUTOFF))
        self.assertIn('NOT_PREDICTION_OR_VETO', relationship.value['scope'])
        self.assertFalse(faults)
        self.assertEqual(len(evidence), 4)

    def test_planner_consumes_live_specialist_and_point_without_extra_reads(self):
        from researcher.ai_core import live_specialist_observations
        client = FakeLiveClient({'orderflow_read': orderflow(),
                                 'market_derivatives': derivatives(),
                                 'market_relationships': relationships()})
        specialist, points, _, _, _, _ = live_specialist_observations(
            hypotheses(), rows(), members(), client=client, as_of=AS_OF, mode='LIVE')
        scope = {'id': 'r22', 'native_symbol': 'ETHUSDT', 'timeframe': '15m',
                 'cutoff': CUTOFF, 'citations': {'fact': 'observation'}}
        choice = {'row_id': 'r22', 'support': ['fact'], 'contradiction': [], 'method': 'M22',
                  'family': 'F4', 'question': 'CHECK_SOURCE_FIDELITY',
                  'objective': 'TEST_FORMATION'}
        answered = QueryPlanner().opportunity(choice, scope,
            start='2026-11-14T09:45:00Z', as_of=AS_OF, specialist=specialist,
            adapter=lambda _: self.fail('live specialist performed a history read'))
        self.assertEqual(answered['status'], 'VERIFIED_SOURCE_OBSERVATION')
        self.assertEqual(answered['fact'].measurement, 'AI_METHOD_M22')

        point_scope = {'id': 'r29', 'native_symbol': 'ETHUSDT', 'timeframe': '1h',
                       'cutoff': '2026-11-14T09:00:00Z',
                       'citations': {'fact': 'observation'}}
        point_choice = {'row_id': 'r29', 'support': ['fact'], 'contradiction': [], 'method': 'M29',
                        'family': 'F8', 'question': 'CHECK_SOURCE_FIDELITY',
                        'objective': 'CHECK_CURRENT_POINT'}
        pointed = QueryPlanner().opportunity(point_choice, point_scope,
            start='2026-11-14T08:00:00Z', as_of=AS_OF, points=points,
            adapter=lambda _: self.fail('point answered with a history read'))
        self.assertEqual(pointed['status'], 'VERIFIED_POINT_OBSERVATION')
        self.assertIn('POINT_ONLY', pointed['reason'])

    def test_unavailable_and_budget_exhausted_are_faults_not_aborts(self):
        from researcher.ai_core import live_specialist_observations
        denied = FakeLiveClient({name: ProviderError('HTTP_503')
            for name in ('orderflow_read', 'market_derivatives', 'market_relationships')})
        specialist, points, context, partials, evidence, faults = \
            live_specialist_observations(hypotheses(), rows(), members(),
                client=denied, as_of=AS_OF, mode='LIVE')
        self.assertEqual((specialist, points, context, partials), ({}, {}, {}, []))
        self.assertEqual({f['source_operation'] for f in faults},
                         {'orderflow_read', 'market_derivatives', 'market_relationships'})
        self.assertTrue(all(f['status'] == 'UNAVAILABLE_SOURCE' for f in faults))

        empty = FakeLiveClient({}, budget=0)
        _, _, _, _, _, faults = live_specialist_observations(
            hypotheses(), rows(), members(), client=empty, as_of=AS_OF, mode='LIVE')
        self.assertEqual(empty.calls, [])
        self.assertEqual({f['reason'] for f in faults}, {'NOT_REVIEWED_BUDGET'})


class LiveInvestigationIntegrationTests(unittest.TestCase):
    def _research(self):
        from types import SimpleNamespace
        return SimpleNamespace(question_limit=6, discovery_rows=rows(),
            status={'investigations': [], 'state': 'TEST'}, started=1.0,
            limits=SimpleNamespace(deadline_seconds=1200), model_view=False,
            _elapsed=lambda: 0, _processing_remaining=lambda: 1200)

    def _run(self, client):
        from researcher.ai_core import investigate_opportunities
        research = self._research()
        facts = {}
        investigate_opportunities(research, hypotheses(), capacity=0,
            fetch_selected=lambda *a, **k: None, selected={}, members=members(),
            facts=facts, clock=lambda: AS_OF, mode='LIVE', client=client, as_of=AS_OF)
        return research, facts

    def test_ordinary_investigation_links_live_facts_and_partial_context(self):
        client = FakeLiveClient({'orderflow_read': orderflow(),
                                 'market_derivatives': derivatives(),
                                 'market_relationships': relationships()})
        research, facts = self._run(client)
        investigations = research.status['investigations']
        self.assertEqual(len(investigations), 4)
        self.assertTrue(all(item.get('evidence_id') for item in investigations))
        self.assertEqual(len(research.status['live_specialist_evidence']), 4)
        self.assertFalse(research.status['live_specialist_faults'])
        self.assertEqual({item['status'] for item in investigations},
                         {'VERIFIED_SOURCE_OBSERVATION', 'VERIFIED_POINT_OBSERVATION'})
        self.assertTrue(all(item['evidence_id'] in facts for item in investigations))
        self.assertIn('POINT_ONLY', next(item['reason'] for item in investigations
                                        if item['hypothesis']['method'] == 'M29'))

        client = FakeLiveClient({'orderflow_read': orderflow(full=False),
                                 'market_derivatives': derivatives(),
                                 'market_relationships': relationships()})
        research, facts = self._run(client)
        m22 = next(item for item in research.status['investigations']
                   if item['hypothesis']['method'] == 'M22')
        self.assertEqual(m22['status'], 'UNKNOWN')
        self.assertIn(m22['context_evidence_id'], facts)
        self.assertEqual(facts[m22['context_evidence_id']].qualification, 'TRIAL')
        self.assertIn(m22['context_evidence_id'],
                      research.status['live_specialist_partial_fact_ids'])

        from researcher.ai_core import shortlist_assessment_evidence
        material = shortlist_assessment_evidence(research.discovery_rows,
            set(research.discovery_rows), research.status['investigations'])
        self.assertIn(m22['context_evidence_id'], material)
        self.assertEqual(material[m22['context_evidence_id']]['status'],
                         'CONTEXT_ONLY_PARTIAL_OR_UNQUALIFIED_OBSERVATION')
        self.assertTrue(all(item['evidence_id'] in material for item in
                            research.status['investigations'] if item.get('evidence_id')))

    def test_short_child_flow_window_is_bound_and_not_skipped(self):
        from researcher.ai_core import investigate_opportunities
        data = orderflow()
        data['candle'] = {'open': '2026-11-14T09:59:00Z', 'close': CUTOFF,
                          'complete': True, 'timeframe': '1m'}
        data['from'] = '2026-11-14T09:59:01Z'
        row = {'id': 'r1m', 'native_symbol': 'ETHUSDT', 'timeframe': '1m',
               'cutoff': CUTOFF, 'citations': {'fact': {}}}
        choice = [{'row_id': 'r1m', 'method': 'M22', 'family': 'F4',
                   'support': ['fact'], 'contradiction': [],
                   'question': 'CHECK_SOURCE_FIDELITY', 'objective': 'TEST_FORMATION'}]
        research = self._research()
        research.discovery_rows = {'r1m': row}
        facts = {}
        investigate_opportunities(research, choice, capacity=0,
            fetch_selected=lambda *a, **k: None, selected={}, members=members(),
            facts=facts, clock=lambda: AS_OF, mode='LIVE',
            client=FakeLiveClient({'orderflow_read': data}), as_of=AS_OF)
        item = research.status['investigations'][0]
        self.assertEqual(item['status'], 'VERIFIED_SOURCE_OBSERVATION')
        self.assertEqual(item['evidence_id'], facts[item['evidence_id']].id)
        self.assertEqual(facts[item['evidence_id']].timeframe, '1m')
        self.assertEqual(facts[item['evidence_id']].window_end, CUTOFF)


class LiveObservationFieldTests(unittest.TestCase):
    def test_derivatives_require_explicit_units_and_times(self):
        holder = members()['ETHUSDT']
        good = derivatives_observation(derivatives(), instrument=holder,
            received_at=RECEIVED, source_hash='a' * 64)
        self.assertEqual(good['open_interest_units'], 'quote notional')
        self.assertEqual(good['funding']['interval_hours'], 8)
        self.assertTrue(good['funding']['next_funding_time'].endswith('+00:00'))
        for mutate in (lambda d: d.update(openInterestUnits='usd'),
                       lambda d: d['funding'].update(intervalHours=0),
                       lambda d: d.pop('asOfUtc')):
            data = derivatives()
            mutate(data)
            with self.assertRaises(ContractError):
                derivatives_observation(data, instrument=holder,
                    received_at=RECEIVED, source_hash='a' * 64)

    def test_relationships_bind_aligned_window_and_reject_mismatch(self):
        holders = members()
        observed = relationships_observation(relationships(),
            instruments={'ETHUSDT': holders['ETHUSDT'], 'BTCUSDT': holders['BTCUSDT']},
            benchmark='BTCUSDT', received_at=RECEIVED, source_hash='b' * 64)
        self.assertEqual(observed['timeframe'], '1h')
        self.assertEqual(observed['assets'][0]['symbol'], 'ETHUSDT')
        from datetime import datetime, timezone
        expected = datetime.fromtimestamp(observed['to_epoch_seconds'],
                                          tz=timezone.utc).isoformat()
        self.assertEqual(observed['to_utc'], expected)
        bad = relationships()
        bad['from'] = bad['relationships'][0]['from']
        bad['to'] = bad['relationships'][0]['to']
        bad['relationships'][0]['from'] += 60
        with self.assertRaisesRegex(ContractError, 'RELATIONSHIPS_ALIGNMENT'):
            relationships_observation(bad,
                instruments={'ETHUSDT': holders['ETHUSDT'], 'BTCUSDT': holders['BTCUSDT']},
                benchmark='BTCUSDT', received_at=RECEIVED, source_hash='b' * 64)
        bad = relationships()
        bad['relationships'][0]['correlation'] = '1.4'
        with self.assertRaisesRegex(ContractError, 'RELATIONSHIPS_CORRELATION'):
            relationships_observation(bad,
                instruments={'ETHUSDT': holders['ETHUSDT'], 'BTCUSDT': holders['BTCUSDT']},
                benchmark='BTCUSDT', received_at=RECEIVED, source_hash='b' * 64)
        later = relationships()
        future = int(datetime(2026, 11, 14, 11, 0, tzinfo=timezone.utc).timestamp())
        later['relationships'][0]['to'] = future
        with self.assertRaisesRegex(ContractError, 'RELATIONSHIPS_CLOCK'):
            relationships_observation(later,
                instruments={'ETHUSDT': holders['ETHUSDT'], 'BTCUSDT': holders['BTCUSDT']},
                benchmark='BTCUSDT', received_at=RECEIVED, source_hash='b' * 64)

    def test_live_aggregate_bins_keep_the_full_footprint_contract(self):
        holder = members()['ETHUSDT']
        window = live_aggregate_bins(orderflow(), instrument=holder,
            received_at=RECEIVED, source_hash='c' * 64)
        self.assertEqual(window.mode, 'LIVE')
        self.assertEqual(window.coverage, 'COMPLETE')
        totals = orderflow_flow_totals(orderflow(full=False), instrument=holder,
            received_at=RECEIVED, source_hash='c' * 64)
        self.assertFalse(totals['complete_window'])
        self.assertIn('PARTIAL_CANDLE_COVERED_SUBWINDOW', totals['scope'])


if __name__ == '__main__':
    unittest.main()
