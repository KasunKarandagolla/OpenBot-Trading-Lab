"""Simulated provider responses with synthetic non-financial measurements."""
from dataclasses import replace
import unittest

from researcher.query_planner import Query, QueryPlanner, Question
from researcher.transport import ProviderError
from test_session4 import case, fact


class OfflineQueryContract(unittest.TestCase):
    def test_optional_fault_preserves_other_observations_and_budget(self):
        card, _, _, bars = case()
        at = bars[-1].end
        categories = ('TEMPERATURE', 'OPTIONAL_SENSOR', 'HUMIDITY')
        template = Query('SYNTHETIC_SOURCE', 'formula_evaluate', card.native_symbol,
                         card.venue, card.timeframe, card.window_start, card.cutoff,
                         categories[0], 'CELSIUS', 'targeted', 1, 1, 20, True, True, True, True)
        responses = {
            name: fact(name, value, units, at, measurement=name)
            for name, value, units in zip(categories, (19, 20, 60), ('CELSIUS', 'CELSIUS', 'PERCENT'))
        }
        optional = responses[categories[1]]
        tests = (
            ('success', {}, optional, None),
            ('empty', {}, None, 'EMPTY_SOURCE_RESPONSE'),
            ('unavailable', {'qualified': False}, None, 'UNQUALIFIED_SOURCE'),
            ('unsupported', {'operation': 'unsupported'}, None, 'UNSUPPORTED_OPERATION'),
            ('incomplete', {}, replace(optional, complete=False), 'INCOMPLETE_SOURCE_WINDOW'),
            ('missing', {}, KeyError('private payload'), 'MISSING_RESPONSE_FIELD'),
            ('invalid', {}, [], 'INVALID_RESPONSE_FORMAT'),
            ('units', {}, replace(optional, units='KELVIN'), 'UNIT_MISMATCH'),
            ('time', {}, replace(optional, window_end=card.window_start), 'QUERY_RESPONSE_SCOPE_OR_FRESHNESS'),
            ('rate limit', {}, ProviderError('private payload', {'http_status':429}), 'SOURCE_RATE_LIMITED'),
            ('provider error', {}, ProviderError('private payload', {'http_status':503}), 'PROVIDER_ERROR'),
            ('timeout', {}, TimeoutError('private payload'), 'SOURCE_TIMEOUT'),
            ('reuse collision', {}, replace(optional, id=categories[0]), 'OBSERVATION_ID_COLLISION'),
            ('byte budget', {'response_bytes': 61}, None, 'NOT_REVIEWED_BUDGET'),
        )
        for label, changes, response, fault in tests:
            with self.subTest(label=label):
                def run():
                    planner = QueryPlanner(byte_budget=60)
                    requests = [replace(template, fact=name, units=responses[name].units,
                                        **(changes if name == categories[1] else {})) for name in categories]
                    questions = [Question(q.fact, i, q.units, ('KEEP', 'RECHECK'), necessary=i != 1)
                                 for i, q in enumerate(requests)]
                    calls = []

                    def adapter(query):
                        calls.append(query.fact)
                        reading = response if query.fact == categories[1] else responses[query.fact]
                        if isinstance(reading, Exception):
                            raise reading
                        return reading

                    observations, plans = planner.investigate(card, questions, requests, {}, as_of=at,
                        adapters={(template.source_id, template.operation): adapter})
                    self.assertEqual(observations[categories[0]], responses[categories[0]])
                    self.assertEqual(observations[categories[2]], responses[categories[2]])
                    self.assertEqual(categories[1] in observations, fault is None)
                    self.assertNotIn('private payload', repr(planner.audit))
                    self.assertEqual(planner.byte_budget, 60 - 20 * len(calls))
                    self.assertEqual(planner.budgets['targeted'], 4 - len(calls))
                    return observations, plans, planner.audit, calls

                result = run()
                self.assertEqual(result, run())
                if fault:
                    audit = [row for row in result[2] if row.get('fact') == categories[1]]
                    self.assertEqual(len(audit), 1)
                    row = audit[0]
                    self.assertIn(fault, [row['reason'], *(item['reason'] for item in row.get('rejections', ()))])
