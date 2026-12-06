"""Focused checks for the restored owner revalidation path."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from researcher.revalidation import refresh_cards, revalidate_shortlist


class RevalidationClock(unittest.TestCase):
    def setUp(self):
        self.card = SimpleNamespace(id='old', native_symbol='ABCUSDT', timeframe='15m',
            cutoff='2026-12-02T01:00:00+00:00', qualification='TRIAL',
            formation=None, reference=SimpleNamespace(id='ref'), evidence_ids=(),
            primary_family='F4', origins=(), mode='LIVE')
        self.bar = SimpleNamespace(id='bar', native_symbol='ABCUSDT', timeframe='15m',
                                   end='2026-12-02T01:15:00+00:00')
        self.source = {'receipt': {'received_at_utc':'2026-12-02T01:16:10+00:00'},
                       'source_response_sha256':'a'*64}
        self.fetch = lambda *args: ([self.bar], self.source)

    def test_real_boundary_refresh_preserves_reference_and_trial_qualification(self):
        from researcher.candidate_review import boundary_card
        from researcher.contracts import Instrument
        from researcher.observations import iso_seconds
        from researcher.structures import boundary_events
        from test_session6a import START, bars, ref
        history = bars([(99,100,98,99),(99,100,98,99),(98,99,97,98),
                        (99,100,98,99),(101,102,100,101),(99,100,98,99),
                        (98,99,97,98),(99,100,98,99)], tf='15m')
        reference = ref(history)
        previous = history[:-1]
        old = boundary_card(reference, boundary_events(reference, previous, as_of=previous[-1].end),
            cutoff=previous[-1].end, evidence_ids=('seed',), primary_family='F4', mode='SYNTHETIC')
        receipt_at = iso_seconds(START+8*900+10)
        now = iso_seconds(START+8*900+11)
        source = {'receipt':{'received_at_utc':receipt_at}, 'source_response_sha256':'a'*64}
        facts = {}
        refreshed, records, unresolved = refresh_cards([old], as_of=iso_seconds(START+8*900+1),
            facts=facts, members={'TESTUSDT':Instrument('TESTUSDT','BINANCE_USDM')},
            fetch=lambda *args:(history,source), clock=lambda:now)
        self.assertEqual(unresolved,{})
        self.assertEqual(len(refreshed),1)
        self.assertEqual(refreshed[0].reference.id, reference.id)
        self.assertEqual(refreshed[0].qualification,'TRIAL')
        self.assertTrue(any(f.measurement == 'CAUSAL_SEQUENCE' and f.qualification == 'TRIAL'
                            for f in facts.values()))
        self.assertEqual(records[0]['status'],'REFRESHED')

    def test_fetch_receipt_after_snapshot_is_checked_against_fresh_clock(self):
        with patch('researcher.revalidation.validate_bars'), \
             patch('researcher.revalidation._bar_fact', return_value=object()), \
             patch('researcher.revalidation.Fact', return_value=object()), \
             patch('researcher.revalidation.boundary_events', return_value=object()), \
             patch('researcher.revalidation.boundary_card', return_value=SimpleNamespace(id='new', qualification='TRIAL')):
            refreshed, records, unresolved = refresh_cards([self.card],
                as_of='2026-12-02T01:16:00+00:00', facts={}, members={'ABCUSDT':object()},
                fetch=self.fetch, clock=lambda:'2026-12-02T01:16:11+00:00')
        self.assertEqual([c.id for c in refreshed], ['new'])
        self.assertEqual(records[0]['status'], 'REFRESHED')
        self.assertEqual(unresolved, {})

    def test_unaffected_fresh_decision_survives_missing_other_card(self):
        from researcher.ai_core import FINAL
        current = SimpleNamespace(id='current', native_symbol='ABCUSDT', timeframe='15m',
                                  cutoff='2026-12-02T01:15:00+00:00')
        research = SimpleNamespace(status={'stages':{FINAL:{'supplied_ids':['current','missing'],
            'request_evidence_as_of_utc':'2026-12-02T01:10:00+00:00'}}},
            limits=SimpleNamespace(freshness_seconds=600))
        with patch('researcher.revalidation.review_card', return_value={'card_id':'current'}) as review, \
             patch('researcher.revalidation.conditional_research', return_value=([], [])):
            result = revalidate_shortlist(research, [current], [{'card_id':'current'}],
                [{'id':'current'},{'id':'missing'}], {}, [], as_of='2026-12-02T01:16:00+00:00',
                mode='LIVE', context={}, config={}, fetch=self.fetch, members={},
                clock=lambda:'2026-12-02T01:16:01+00:00')
        self.assertEqual(review.call_args.kwargs['as_of'], '2026-12-02T01:16:01+00:00')
        self.assertEqual(result['status'],'PARTIAL')
        self.assertEqual([d['id'] for d in result['decisions']],['current'])
        self.assertEqual(result['valid_card_ids'], {'current'})
        self.assertEqual(result['unresolved']['missing'], 'ORIGINAL_SHORTLIST_CARD_NOT_AVAILABLE')

    def test_old_unaffected_decision_is_not_current_after_freshness_expires(self):
        from researcher.ai_core import FINAL, REVALIDATION
        affected = self.card
        other = SimpleNamespace(id='other', native_symbol='XYZUSDT', timeframe='1h',
                                cutoff='2026-12-02T01:00:00+00:00')
        new = SimpleNamespace(id='new', native_symbol='ABCUSDT', timeframe='15m',
                              cutoff='2026-12-02T01:15:00+00:00')
        stage = {'supplied_ids':['old','other'], 'request_evidence_as_of_utc':'2026-12-02T01:10:00+00:00'}
        research = SimpleNamespace(status={'stages':{FINAL:stage}}, limits=SimpleNamespace(freshness_seconds=600))
        def decide(*args, **kwargs):
            research.status['stages'][REVALIDATION] = {'supplied_ids':['new'],
                'request_evidence_as_of_utc':'2026-12-02T01:16:11+00:00'}
            return [{'id':'new'}]
        research.revalidate = decide
        records=[{'card_id':'old','refreshed_card_id':'new'}]
        with patch('researcher.revalidation.refresh_cards', return_value=([new], records, {})), \
             patch('researcher.revalidation.review_card', return_value={'card_id':'new'}), \
             patch('researcher.revalidation.conditional_research', return_value=([], [])):
            result = revalidate_shortlist(research, [affected,other], [{'card_id':'other'}],
                [{'id':'old'},{'id':'other'}], {}, [], as_of='2026-12-02T01:16:00+00:00',
                mode='LIVE', context={}, config={}, fetch=self.fetch, members={},
                clock=iter(['2026-12-02T01:16:11+00:00','2026-12-02T01:25:00+00:00']).__next__)
        self.assertEqual([d['id'] for d in result['decisions']], ['new'])
        self.assertEqual(result['unresolved']['other'], 'ORIGINAL_DECISION_OUTSIDE_FRESHNESS_WINDOW')
        self.assertEqual(result['status'], 'PARTIAL')

    def test_cutoff_rolling_during_fetch_is_unresolved(self):
        with patch('researcher.revalidation.validate_bars'):
            refreshed, _, unresolved = refresh_cards([self.card],
                as_of='2026-12-02T01:16:00+00:00', facts={}, members={'ABCUSDT':object()},
                fetch=self.fetch, clock=lambda:'2026-12-02T01:30:00+00:00')
        self.assertEqual(refreshed, [])
        self.assertEqual(unresolved['old'], 'REVALIDATION_CUTOFF_CHANGED_DURING_FETCH')


if __name__ == '__main__':
    unittest.main()
