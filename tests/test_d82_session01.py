"""Session 01 contract regressions. All fixtures in this module are synthetic."""
import unittest
from unittest.mock import patch

from researcher.contracts import ContractError
from researcher.research_evidence import ResearchEvidence, investigation_correction
from researcher.research_loop import EvidenceIndex, EvidenceReferences, run_research, validate_finding, wire_size
from researcher.screening import closed_cutoff
from test_d82_research_loop import AT, finding, number, reply


class AnalyticalInteraction(unittest.TestCase):
    def setUp(self):
        self.index = EvidenceIndex()
        self.references = EvidenceReferences('session01')
        self.members = {'BTCUSDT', 'ETHUSDT'}

    def measure(self, symbol='BTCUSDT', tf='1h', cutoff=None):
        return self.index.add('SCALAR', symbol, tf, cutoff or closed_cutoff(AT, tf), {},
            numbers={'close':{'value':'103.12345678912345','units':'USDT_PER_BASE'}})

    def test_direct_tokens_bind_and_render_only_verified_scope(self):
        own = self.measure()
        lane = self.measure(tf='4h')
        peer = self.measure(symbol='ETHUSDT')
        dated = self.measure(cutoff='2026-11-14T02:00:00+00:00')
        tokens = ['{number:' + self.references.show(i) + '.close}' for i in (own, lane, peer, dated)]
        proposal = finding(own, structure=' against '.join(tokens), historical=[dated])
        del proposal['facts']
        result = validate_finding(proposal, self.index.items, self.members, AT, resolve=self.references.resolve)
        self.assertEqual([f['value'] for f in result['facts']], ['103.12345678912345'] * 4)
        for label in ('103.1235 USDT per base unit', 'BTCUSDT 1H close', 'BTCUSDT 4H close',
                      'ETHUSDT 1H close', 'historical BTCUSDT 1H close at'):
            self.assertIn(label, result['structure'])
        cases = [
            ({'structure':'{number:E000000000000.close}'}, 'NUMERIC_BINDING'),
            ({'structure':tokens[0].replace('close','undefined')}, 'NUMERIC_BINDING'),
            ({'structure':'Price will move 50 USDT.'}, 'UNBOUND_NUMERIC_PROSE'),
            ({'structure':'The probability is ' + tokens[0]}, 'UNBOUND_NUMERIC_PROSE'),
            ({'structure':tokens[3]}, 'NUMERIC_CURRENT_SCOPE'),
            ({'facts':[number(own,'103.12345678912345','BPS')]}, 'NUMERIC_BINDING'),
            ({'facts':[number(own,'103')]}, 'NUMERIC_BINDING'),
            ({'facts':[number(lane,'103.12345678912345')]}, 'NUMERIC_COMPARISON_SCOPE'),
        ]
        for change, error in cases:
            with self.subTest(change=change), self.assertRaisesRegex(ContractError, error):
                validate_finding(finding(own, **change), self.index.items, self.members, AT,
                                 resolve=self.references.resolve)
        with self.assertRaisesRegex(ContractError, 'NUMERIC_BINDING'):
            validate_finding(finding(own, structure=tokens[2]), {own:self.index.items[own]},
                             self.members, AT, evidence=self.index.items, resolve=self.references.resolve)

    def test_limited_feedback_retains_siblings_and_exact_inspection(self):
        rows = [self.index.add('FACT', 'BTCUSDT', '1h', None, {'value':'x'*700, 'detail': n})
                for n in range(30)]
        other = self.measure(symbol='ETHUSDT')
        source = self.measure()
        scope = {'symbol':'BTCUSDT', 'timeframe':'1h'}
        packets = []
        def investigate(raw, index, *, remaining):
            ids = [rows[0], *rows] if raw['id'] == 'long' else [other]
            return {'question_id':raw['id'], 'question':'Does the observation change the interpretation?',
                    'status':'ANSWERED', 'scope':scope, 'essential':False, 'evidence_ids':ids}

        def exchange(request, remaining):
            packets.append(request)
            if len(packets) == 1:
                return reply(request, investigate=[{'id':'long'},{'id':'later'}],
                             inspect=[{'ids':[source]}])
            if len(packets) == 2:
                long, later, inspection = request['feedback']
                shown = [o['id'] for o in long['question']['observations']]
                self.assertEqual(len(shown), len(set(shown)))
                self.assertEqual(later['question']['evidence_ids'], [other])
                self.assertEqual(inspection['inspection']['items'][0]['id'], source)
                self.assertGreater(long['question']['detail_records'], 0)
                self.assertLess(wire_size(request['feedback']), 7000)
                self.assertNotIn(rows[-1], shown)
                return reply(request, examined=[rows[-1]], inspect=[
                    {'question_id':'long', 'ids':[rows[-1]]},
                    {'ids':[rows[-1]], 'page_bytes':4000}])
            self.assertEqual(request['feedback'][0]['inspection']['items'], [self.index.items[rows[-1]]])
            issues = {x['reason'] for x in request['feedback'][-1]['rejections']}
            self.assertEqual(issues, {'RESEARCH_CITATION_UNKNOWN', 'RESEARCH_INSPECT_QUESTION'})
            return reply(request, examined=[rows[-1]], finalize=True)

        with patch('researcher.research_loop.PACKET_BYTES', 14000):
            result = run_research(run_id='fair', index=self.index, members=self.members,
                coverage={}, context=[], clock=lambda:AT, remaining=lambda:500, exchange=exchange,
                investigate=investigate, refresh=None)
        self.assertIn(rows[-1], result['evidence_access']['examined'])
        self.assertEqual(len(packets), 3)

    def test_scope_specific_specialist_correction(self):
        probe = ResearchEvidence.__new__(ResearchEvidence)
        probe.members = self.members
        probe.quarantined = set()
        probe.clock = lambda:AT
        probe.answers = {}
        raw = {'id':'flow', 'operation':'SPECIALIST_EVIDENCE', 'symbol':'BTCUSDT', 'timeframe':'1h',
               'start':'2026-11-14T02:00:00+00:00', 'end':closed_cutoff(AT,'1h'),
               'question':'Does aggression change the interpretation?', 'changes':['Wait','Discard']}
        with self.assertRaisesRegex(ContractError, 'RESEARCH_METHOD_UNSUPPORTED'):
            probe.investigate(raw, self.index, remaining=lambda:500)
        correction = investigation_correction('RESEARCH_METHOD_UNSUPPORTED', raw)
        for name in ('BAR_FLOW', 'SPECIALIST_POINT', 'M21', 'M22'):
            self.assertIn(name, correction)
        with self.assertRaisesRegex(ContractError, 'RESEARCH_POINT_SCOPE_REQUIRED'):
            probe.investigate({**raw, 'operation':'SPECIALIST_POINT', 'method':'M26'}, self.index,
                              remaining=lambda:500)

    def test_meaningful_dispositions_and_reasoned_partial(self):
        market = self.index.add('BROAD_DISTRIBUTION', '', '1h', closed_cutoff(AT,'1h'), {},
                                qualification='QUALIFIED')
        scope = {'symbol':'BTCUSDT', 'timeframe':'1h', 'operation':'METHODS'}
        observed = self.index.add('METHOD', 'BTCUSDT', '1h', closed_cutoff(AT,'1h'),
            {'status':'COMPUTED', 'method':'M01', 'result':{'value':{'state':'MIXED'}}},
            qualification='QUALIFIED')
        requested = ('mixed', 'missing', 'withdraw', 'exploratory')
        counters = []
        def investigate(raw, index, *, remaining):
            name = raw['id']
            ids = [observed] if name == 'mixed' else []
            return {'question_id':name, 'scope':scope, 'question':name, 'evidence_ids':ids,
                    'essential':name != 'exploratory', 'status':'ANSWERED' if ids else 'UNANSWERED'}

        def exchange(request, remaining):
            counters.append(request)
            if len(counters) == 1:
                return reply(request, assessments=[{'scope':'universe', 'evidence_ids':[market],
                             'interpretation':'The breadth snapshot was balanced.'}],
                             investigate=[{'id':name} for name in requested])
            ref = {'reason':'The qualified ladder was mixed without a directional resolution.',
                   'evidence_ids':[observed], 'resolution':'ANSWERED_INCONCLUSIVE'}
            if len(counters) == 2:
                followups = {row['question_id']:row for row in request['question_followups']}
                self.assertEqual(followups['mixed']['inspect'], {'question_id':'mixed'})
                self.assertEqual(followups['missing']['status'], 'UNANSWERED')
                return reply(request, dispositions=[{**ref,'question_id':'mixed'},
                    {**ref,'question_id':'missing'},
                    {**ref,'question_id':'withdraw', 'resolution':'WITHDRAWN_NOT_DECISION_CHANGING',
                     'reason':'The observed mixed ladder makes the secondary directional label immaterial.'}])
            if len(counters) == 3:
                self.assertEqual(request['feedback'][-1]['rejections'][0]['reason'],
                                 'RESEARCH_QUESTION_DISPOSITION_EVIDENCE')
                return reply(request, finalize=True)
            gaps = request['feedback'][-1]['finalization']['essential_questions']
            self.assertEqual([row['question_id'] for row in gaps], ['missing'])
            return reply(request, finalize=True, finalization_reason='The material source remains unavailable.')

        result = run_research(run_id='dispositions', index=self.index, members=self.members,
            coverage={'acquisition_complete':True, 'assessment_obligations':{'universe':{'id':market}}},
            context=[market], clock=lambda:AT, remaining=lambda:500, exchange=exchange, investigate=investigate,
            refresh=None, publish_overview=lambda *_: {'test':'overview'})
        self.assertEqual(result['state'], 'INCOMPLETE')
        self.assertEqual(result['completion_gaps'], ['UNRESOLVED_QUESTION:missing'])
        self.assertEqual(set(result['question_dispositions']), {'mixed','withdraw'})
        self.assertEqual(len(counters), 4)
