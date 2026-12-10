"""Independent source fixtures with scripted native responses and fault cases."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from researcher.ai_core import AIResearch, DISCOVERY, FINAL, Limits, REPLY, reconcile, validate
from researcher.contracts import ContractError, digest, encode
from researcher.discovery import scan_market_research
from researcher.native_codex import review_brief
from researcher.replay import synthetic_6b
from researcher.settings import load_config


def envelope(request, rows, *, finding=None):
    result = {'schema_version': REPLY, 'stage': request['stage'], 'material_sha256': request['material_sha256'],
              'trade_authorization': False, 'rows': rows}
    if finding:
        result['assessment'] = {'finding': finding, 'citations': [next(iter(request['assessment_evidence']))]}
    return result


def opportunity(row, method='M08', family='F3', direction='BULLISH', question='VERIFY_METHOD_SEQUENCE'):
    return {'row_id': row['id'], 'method': method, 'family': family, 'direction': direction,
        'stage': 'EARLY', 'support': [next(iter(row['citations']))], 'contradiction': [],
        'rival': 'NULL', 'question': question, 'expiry': 'NEXT_CLOSED_RESPONSE'}


class FixtureGateway:
    def __init__(self, discovery, *, finish='NO_SUPPORTED_OPPORTUNITY', failure=None):
        self.discovery = discovery
        self.finish = finish
        self.failure = failure
        self.requests = []

    def __call__(self, request, _remaining):
        self.requests.append(request)
        if self.failure:
            return {'collector': {'status': self.failure, 'observed_model_attempts': 0}}
        if request['stage'] == DISCOVERY:
            reply = envelope(request, self.discovery(request))
        else:
            reply = envelope(request, [{'id': c['id'], 'support': [next(iter(c['citations']))],
                        'contradiction': [], 'stage': 'UNKNOWN', 'interpretation': 'NULL', 'rival': 'NULL',
                        'decision': 'DECLINE','next_question': 'SOURCE_GAP','deciding_factor': 'NO_SUPPORTED_FORMATION'}
                        for c in request['evidence']], finding=self.finish)
        raw = encode(reply)
        return {'raw': raw, 'collector': {'status': 'FIXTURE', 'observed_model_attempts': 1},
                'receipt': {'native_invocation_verified': True, 'skill_and_request_read_completely': True,
                'unauthorized_tool_operations': 0, 'native_identity': request.get('native_identity'),
                'packet_sha256': digest(review_brief(request).encode()),
                'native_turn_ref': 'fixture-' + request['stage'],
                'material_sha256': request['material_sha256'], 'reply_sha256': digest(raw.encode()), 'model_requests': 1}}


class AICore(unittest.TestCase):
    def test_lazy_two_stage_clock_excludes_scan_and_caps_each_native_wait(self):
        remaining = []
        def gateway(request, budget):
            remaining.append(budget)
            return {'collector': {'status': 'NATIVE_PROVIDER_RESPONSE_NOT_OBSERVED',
                                 'observed_model_attempts': 0}}

        clock = patch('researcher.ai_core.monotonic', return_value=100)
        monotonic = clock.start()
        self.addCleanup(clock.stop)
        research = AIResearch(gateway=gateway, limits=Limits(deadline_seconds=1200))
        self.assertIsNone(research.started)

        # A long market scan has happened before Discovery starts.
        monotonic.return_value = 700
        research._run(DISCOVERY, [], at='2026-01-20T12:00:00Z', mode='AUTHENTIC_REPLAY',
                      extra={}, config=load_config())
        self.assertEqual(research.started, 700)
        self.assertEqual(remaining, [600])

        # Discovery plus targeted investigation can use nearly the old 600s
        # budget while Shortlisting still receives its own bounded window.
        monotonic.return_value = 1290
        research._run(FINAL, [], at='2026-01-20T12:00:00Z', mode='AUTHENTIC_REPLAY',
                      extra={}, config=load_config())
        self.assertEqual(remaining, [600, 600])

        monotonic.return_value = 1885
        self.assertEqual(research.limits.deadline_seconds - research._elapsed(), 15)
        self.assertEqual(research.status['model_tasks'], 2)

    def test_workflow_deadline_is_bounded_at_twenty_minutes_and_freshness_stays_ten(self):
        self.assertEqual(Limits().deadline_seconds, 1200)
        self.assertEqual(Limits().absolute_runtime_seconds, 3600)
        self.assertEqual(Limits().freshness_seconds, 600)
        self.assertEqual(Limits().file_stage_seconds, 900)
        Limits(deadline_seconds=1200)
        Limits(file_stage_seconds=1200)
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
            Limits(deadline_seconds=1201)
        for value in (0, 1201, True, '900'):
            with self.subTest(file_stage_seconds=value), self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
                Limits(file_stage_seconds=value)
        for value in (0, 3601, 7201, True, '3600'):
            with self.subTest(absolute_runtime_seconds=value), self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
                Limits(absolute_runtime_seconds=value)

    def test_file_stage_wait_ignores_market_freshness_cap(self):
        from researcher import ai_view
        from researcher.ai_core import FILE_TRANSPORT
        file_research = AIResearch(gateway=lambda request, budget: None, transport=FILE_TRANSPORT,
            model_view=ai_view.VIEW, limits=Limits(deadline_seconds=1200, file_stage_seconds=900))
        with patch('researcher.ai_core.monotonic', return_value=100):
            self.assertEqual(file_research._request_wait(1200), 3600)
            self.assertEqual(file_research._request_wait(300), 3600)
        native = AIResearch(gateway=lambda request, budget: None)
        self.assertEqual(native._request_wait(1200), 600)

    def test_file_investigation_uses_absolute_remaining_past_twenty_minutes(self):
        from researcher.ai_core import FILE_TRANSPORT
        from researcher import ai_view
        with patch('researcher.ai_core.monotonic', return_value=1600):
            research=AIResearch(transport=FILE_TRANSPORT,model_view=ai_view.VIEW,absolute_started=100)
            self.assertEqual(research._processing_remaining(),2100)
            self.assertEqual(research._revalidation_remaining(),2100)

    def test_file_research_uses_reserved_limit_when_configuration_changes(self):
        from researcher.ai_core import research_with_files
        from researcher.settings import ROOT
        with patch('researcher.settings.load_config',return_value={'ai_core':{'absolute_runtime_seconds':3600}}), \
                patch('researcher.ai_core.monotonic',return_value=160):
            research=research_with_files(ROOT/'work'/'fixture',clock=lambda:'2026-01-01T00:00:00Z',
                absolute_started=100,absolute_runtime_seconds=120)
            self.assertEqual(research._absolute_remaining(),60)

    def test_file_reasoning_time_does_not_starve_second_stage(self):
        from researcher import ai_view
        from researcher.ai_core import FILE_TRANSPORT
        now = [100.0]
        budgets = []
        def gateway(request, budget):
            budgets.append(budget)
            now[0] += 780
            raise ContractError('FILE_STAGE_TIMEOUT')
        research = AIResearch(gateway=gateway, transport=FILE_TRANSPORT,
            model_view=ai_view.VIEW, limits=Limits(deadline_seconds=1200, file_stage_seconds=900,
                absolute_runtime_seconds=1300))
        def request(stage, chosen, **kwargs):
            return {'stage': stage, 'material_sha256': 'a'*64, 'omitted_count': 0,
                    'evidence': [], 'view_coverage': {}, 'as_of_utc': '2026-01-20T12:00:00Z'}
        with patch('researcher.ai_core.monotonic', side_effect=lambda: now[0]), \
             patch.object(research, '_request', side_effect=request), \
             patch('researcher.ai_core.file_brief', return_value='evidence'):
            research._run(DISCOVERY, [], at='2026-01-20T12:00:00Z',
                          mode='SYNTHETIC', extra={}, config={})
            now[0] += 400  # Investigation consumes the same absolute allowance.
            research._run(FINAL, [], at='2026-01-20T12:00:00Z',
                          mode='SYNTHETIC', extra={}, config={})
            self.assertEqual(budgets, [1300, 120])
            self.assertEqual(research._elapsed(), 400)
            self.assertEqual(research.status['file_interactive_seconds'], 1560)
            self.assertEqual(research.status['state'], 'AI_WORKFLOW_ABSOLUTE_RUNTIME_LIMIT')

    def test_server_bound_native_reply_drops_hash_echo_but_legacy_reply_keeps_it(self):
        request={'stage':DISCOVERY,'evidence':[],'question_limit':0,
            'reply_binding_policy':'SERVER_BOUND_MATERIAL_V1','material_sha256':'a'*64}
        reply={'schema_version':REPLY,'stage':DISCOVERY,'rows':[],'trade_authorization':False}
        self.assertEqual(validate(reply,request),{'reply':reply,'accepted':0,'accepted_rows':[],'rejected_rows':[]})
        with self.assertRaisesRegex(ContractError,'AGENT_REPLY_CONTRACT'):
            validate({**reply,'material_sha256':'a'*64},request)
        legacy={k:v for k,v in request.items() if k!='reply_binding_policy'}
        with self.assertRaisesRegex(ContractError,'AGENT_REPLY_CONTRACT'):
            validate(reply,legacy)
        self.assertEqual(validate({**reply,'material_sha256':'a'*64},legacy),
            {'reply':{**reply,'material_sha256':'a'*64},'accepted':0,'accepted_rows':[],'rejected_rows':[]})

    def run_scan(self, gateway, *, limits=None):
        api, client, sources, at, _ = synthetic_6b()
        research = AIResearch(gateway=gateway, limits=limits)
        report = scan_market_research(api=api, client=client, sources=sources, clock=lambda: at,
                mode=sources.mode, ledger_path=':memory:', route_ablation=('B',), ai_research=research)
        return report, at

    def test_nonnominated_gap_and_opposing_hypotheses_guide_investigation(self):
        def propose(request):
            row = next(c for c in request['evidence'] if c['native_symbol'] == 'CONTROLUSDT')
            self.assertEqual(list(row['routes']), [])
            return [opportunity(row), opportunity(row, direction='BEARISH'),
                opportunity(row, 'M16', 'F6'), opportunity(row, 'M22', 'F4', question='CHECK_SOURCE_FIDELITY')]
        gateway = FixtureGateway(propose, finish='SOURCE_OR_COVERAGE_GAP')
        report, _ = self.run_scan(gateway, limits=Limits(max_questions=4))
        ai = report['ai_research']
        self.assertEqual(ai['state'], 'AI_RESEARCH_COMPLETE', {k:v.get('reason') for k,v in ai['stages'].items()})
        self.assertTrue(ai['snapshot_research']['complete'])
        self.assertFalse(ai['current_market_interpretation'])
        self.assertFalse(report['nominations'])
        self.assertIn('CONTROLUSDT', report['investigation_funnel']['actual_alt_symbols'])
        gap, rival, auction, footprint = ai['investigations']
        self.assertEqual(gap['status'], 'VERIFIED_SOURCE_OBSERVATION')
        self.assertIsNotNone(gap['observation']['value']['value'])
        self.assertEqual(gap['evidence_id'], rival['evidence_id'])
        self.assertTrue(rival['cache_reused'])
        self.assertEqual(auction['status'], 'VERIFIED_SOURCE_OBSERVATION')
        self.assertEqual(footprint['status'], 'UNKNOWN')
        self.assertEqual(footprint['reason'], 'QUALIFIED_SPECIALIST_INPUT_OR_DEFINITION_REQUIRED')
        self.assertEqual(gateway.requests[1]['investigations'][0]['evidence_id'], gap['evidence_id'])
        self.assertEqual(report['shortlist'], [])
        self.assertFalse(report['trade_authorization'])

    def test_provider_quota_preserves_broad_evidence_and_prevents_completion(self):
        report, _ = self.run_scan(FixtureGateway(lambda _: [], failure='PROVIDER_QUOTA_EXHAUSTED'))
        self.assertEqual(report['ai_research']['state'], 'AI_PROVIDER_UNAVAILABLE')
        self.assertEqual(list(report['ai_research']['stages']), [DISCOVERY])
        self.assertEqual(report['shortlist'], [])
        self.assertGreater(sum(p['evaluated'] for p in report['packs']), 0)

    def test_no_reply_or_native_receipt_cannot_complete(self):
        for gateway, state in ((None,'AI_PROVIDER_UNAVAILABLE'),
                               (lambda *_: {'collector':{'status':'NATIVE_PROVIDER_RESPONSE_NOT_OBSERVED'}},
                                'AI_RECEIPT_UNVERIFIED')):
            with self.subTest(state=state):
                report, _ = self.run_scan(gateway)
                self.assertEqual(report['ai_research']['state'], state)
                self.assertEqual(report['shortlist'], [])
                self.assertEqual(report['handoff_export']['research_handoffs'], [])

    def test_discovery_rows_reject_unsupported_values_without_mutating_response(self):
        request = {'stage': DISCOVERY, 'material_sha256': 'material', 'question_limit': 3,
                   'evidence': [{'id':'row','citations':{'cited':{'close':'100'}}}]}
        base = opportunity(request['evidence'][0])
        rows=[{**base,'question':'SHELL'},{**base,'support':['invented']},
            {**base,'family':'F2'},{**base,'stage':'READY_FOR_DEEP'},
            {**base,'unexpected':'untrusted extension'}]
        request['question_limit']=len(rows)
        reply=envelope(request,rows)
        original=encode(reply)
        checked=validate(reply,request)
        self.assertEqual(checked['accepted_rows'],[])
        self.assertEqual([r['field'] for r in checked['rejected_rows']],
            ['question','support_or_contradiction','method_family','stage','row_shape'])
        self.assertEqual([r['code'] for r in checked['rejected_rows']],
            ['AGENT_REPLY_ADVICE','AGENT_REPLY_CITATION','AGENT_REPLY_ADVICE','AGENT_REPLY_ADVICE',
             'AGENT_REPLY_CONTRACT'])
        self.assertEqual(encode(reply),original)

    def test_mixed_discovery_rows_continue_to_investigation_and_shortlist(self):
        def propose(request):
            row=request['evidence'][0]
            valid=opportunity(row)
            return [{**valid,'family':'F2'},valid,deepcopy(valid)]
        gateway=FixtureGateway(propose,finish='SOURCE_OR_COVERAGE_GAP')
        report,_=self.run_scan(gateway)
        ai=report['ai_research'];discovery=ai['stages'][DISCOVERY]
        self.assertEqual(ai['state'],'AI_RESEARCH_COMPLETE')
        self.assertEqual(discovery['status'],'AI_DISCOVERY_PARTIALLY_ACCEPTED')
        self.assertTrue(discovery['partial_acceptance'])
        self.assertEqual(len(discovery['reply']['rows']),3)
        self.assertEqual(len(discovery['accepted_rows']),1)
        self.assertEqual([r['field'] for r in discovery['rejected_rows']],['method_family','hypothesis_key'])
        self.assertEqual([r['code'] for r in discovery['rejected_rows']],
            ['AGENT_REPLY_ADVICE','AGENT_REPLY_DUPLICATE_HYPOTHESIS'])
        self.assertEqual(len(ai['investigations']),1)
        self.assertIn(FINAL,ai['stages'])
        self.assertEqual(ai['stages'][FINAL]['status'],'AI_SHORTLIST_VERIFIED')
        self.assertFalse(report['trade_authorization'])

    def test_file_shortlist_accepts_a_validated_subset_and_marks_unreviewed_cards_pending(self):
        from researcher.ai_core import PARTIAL_SHORTLIST_POLICY
        def card(card_id, citation):
            return {'id':card_id,'families':['F4'],'primary_family':'F4',
                'qualified_alternatives':{},'rivals':[],'native_symbol':card_id+'USDT',
                'timeframe':'15m','reference':{'id':'REF-'+card_id},'eligible':False,
                'conditional_research_eligible':False,'qualification':'UNQUALIFIED',
                'formation_citations':[citation],
                'citations':{citation:{'scope':'FROZEN_REFERENCE','value':'fixture'}}}
        request={'stage':FINAL,'material_sha256':'c'*64,'card_limit':2,
            'assessment_evidence':{},'evidence':[card('A','EA'),card('B','EB')],
            'partial_response_policy':PARTIAL_SHORTLIST_POLICY}
        row={'id':'A','interpretation':'F4','rival':'NULL','stage':'DEVELOPING',
            'decision':'WATCH','support':['EA'],'contradiction':[],
            'next_question':'SOURCE_GAP','deciding_factor':'SOURCE_GAP'}
        reply={'schema_version':REPLY,'stage':FINAL,'material_sha256':request['material_sha256'],
            'trade_authorization':False,'rows':[row],
            'assessment':{'finding':'WATCH_ONLY','citations':['EA']}}
        checked=validate(reply,request)
        self.assertEqual(checked['accepted'],1)
        self.assertEqual(checked['pending_ids'],['B'])
        self.assertTrue(checked['partial_acceptance'])
        with self.assertRaisesRegex(ContractError,'AGENT_REPLY_CONTRACT'):
            validate(reply,{**request,'partial_response_policy':None})

    def test_all_invalid_discovery_rows_are_analytical_failure_not_zero_opportunities(self):
        def propose(request):
            row=request['evidence'][0]
            return [{**opportunity(row),'family':'F2'}]
        report,_=self.run_scan(FixtureGateway(propose))
        ai=report['ai_research'];discovery=ai['stages'][DISCOVERY]
        self.assertEqual(ai['state'],'AI_ANALYTICAL_VALIDATION_FAILED')
        self.assertEqual(discovery['status'],'AI_ANALYTICAL_VALIDATION_FAILED')
        self.assertEqual(discovery['accepted_rows'],[])
        self.assertEqual(len(discovery['rejected_rows']),1)
        self.assertEqual(report['empty_shortlist_reason'],'AI_ANALYTICAL_VALIDATION_FAILED')
        self.assertEqual(report['shortlist'],[])

    def test_invalid_response_envelope_and_question_budget_still_fail_globally(self):
        request={'stage':DISCOVERY,'material_sha256':'material','question_limit':1,
            'evidence':[{'id':'row','citations':{'cited':{'close':'100'}}}]}
        row=opportunity(request['evidence'][0])
        for bad in ({**envelope(request,[row]),'trade_authorization':True},
                    envelope(request,[row,row])):
            with self.subTest(bad=bad):
                with self.assertRaises(ContractError):validate(bad,request)

    def test_packet_presents_registered_method_family_names_without_expanding_m05(self):
        request=AIResearch()._request(DISCOVERY,[],at='2026-01-20T12:00:00Z',mode='AUTHENTIC_REPLAY',
            extra={},config=load_config())
        m05=next(row for row in request['registry'] if row['id']=='M05')
        self.assertEqual(m05['families'],['F4','F5','F6','F9'])
        self.assertEqual(request['method_family_policy'],'REGISTRY_FAMILY_ALLOWLIST_V1')
        self.assertIn('only its families array lists allowed method-family combinations',review_brief(request))
        self.assertIn('F4', {family['id'] for family in request['families']})

    def test_second_call_budget_stops_completion(self):
        gateway = FixtureGateway(lambda _: [])
        report, _ = self.run_scan(gateway, limits=Limits(max_native_tasks=1))
        self.assertEqual(len(gateway.requests), 1)
        self.assertEqual(report['ai_research']['state'], 'AI_PROVIDER_UNAVAILABLE')
        self.assertEqual(report['shortlist'], [])

    def test_inline_packet_is_trim_stable_and_fails_closed_at_size_boundary(self):
        gateway = FixtureGateway(lambda _: [])
        self.run_scan(gateway)
        request = deepcopy(gateway.requests[0])
        self.assertEqual(review_brief(request), review_brief(request).strip())
        request['max_input_bytes'] = 100
        with self.assertRaisesRegex(ContractError, 'AGENT_INPUT_SIZE'):
            review_brief(request)
        request['guidance_sha256']='0'*64
        with self.assertRaisesRegex(ContractError, 'AGENT_SKILL_HASH'):
            review_brief(request)

    def test_reconciliation_preserves_snapshot_at_next_closed_cutoff(self):
        cutoff = '2026-12-02T01:00:00+00:00'
        at = '2026-12-02T01:10:00+00:00'
        decision = {'id': 'A', 'decision': 'HANDOFF', 'interpretation': 'F4',
                    'next_question': 'FIRST_OBSTACLE', 'support': ['original-citation']}
        review = {'card_id': 'A', 'instrument': 'TESTUSDT', 'stage': 'READY_FOR_DEEP'}
        stage = {'request_evidence_as_of_utc': at, 'primary_families': {'A': 'F4'},
                 'supplied_ids': ['A'], 'reply': {'rows': [decision]}, 'accepted': 1}

        for as_of, timeframe, anomalies, expected_reason in (
            ('2026-12-02T01:14:00+00:00', '15m', [], None),
            ('2026-12-02T01:15:00+00:00', '15m', [], 'CLOSED_CUTOFF_CHANGED'),
            ('2026-12-02T01:21:00+00:00', '1h', [], 'FRESHNESS_WINDOW_EXCEEDED'),
            ('2026-12-02T01:14:00+00:00', '15m', [{}], 'CLOCK_UNCERTAINTY'),
        ):
            with self.subTest(expected_reason=expected_reason):
                research = AIResearch()
                research.status['stages'][FINAL] = deepcopy(stage)
                report = {'mode': 'LIVE', 'operation_status': 'PARTIAL', 'release_status': 'PARTIAL',
                          'frozen_cutoffs': {timeframe: cutoff}, 'clock_anomalies': anomalies,
                          'trade_authorization': False}
                reconcile(report, research, [decision], [review], [], as_of=as_of)
                ai = report['ai_research']
                self.assertEqual(ai['stages'][FINAL], stage)
                self.assertTrue(ai['snapshot_research']['complete'])
                self.assertEqual(ai['snapshot_research']['evidence_as_of_utc'], at)
                self.assertEqual(ai['snapshot_research']['frozen_cutoffs'], {timeframe: cutoff})
                self.assertEqual(report['release_status'], 'PARTIAL')
                self.assertFalse(report['trade_authorization'])
                if expected_reason is None:
                    self.assertEqual(ai['state'], 'AI_RESEARCH_COMPLETE')
                    self.assertTrue(ai['current_market_interpretation'])
                    self.assertEqual(report['shortlist'][0]['ai_reasoning'], decision)
                else:
                    self.assertEqual(ai['state'], 'AI_EVIDENCE_STALE')
                    self.assertFalse(ai['current_market_interpretation'])
                    self.assertEqual(ai['reconciliation'], [{'card_id': 'A', 'disposition': 'HISTORICAL_REVIEW_ONLY'}])
                    self.assertEqual((report['shortlist'], report['conditional_research_candidates'], ai['watches']),
                                     ([], [], []))
                    freshness = ai['snapshot_research']['current_market_freshness']
                    self.assertEqual(freshness['reason'], expected_reason)
                    self.assertEqual(freshness['subsequent_observations'], 'NOT_EVALUATED')
                    self.assertEqual(freshness['subsequent_applicability'], 'UNKNOWN')

    def test_revalidation_retains_original_snapshot_time(self):
        from researcher.ai_core import REVALIDATION
        research = AIResearch()
        original_time = '2026-12-02T01:10:00+00:00'
        research.status['stages'][FINAL] = {'request_evidence_as_of_utc': original_time,
                                             'supplied_ids': [], 'primary_families': {}}
        research.status['stages'][REVALIDATION] = {'supplied_ids': [], 'primary_families': {}}
        report = {'mode':'SYNTHETIC', 'operation_status':'PARTIAL', 'frozen_cutoffs':{}}
        reconcile(report, research, [], [], [], as_of=original_time)
        self.assertEqual(report['ai_research']['snapshot_research']['evidence_as_of_utc'],
                         original_time)

    def test_revalidation_cannot_override_clock_anomaly(self):
        research = AIResearch()
        research.status['stages'][FINAL] = {'request_evidence_as_of_utc': '2026-12-02T01:10:00+00:00'}
        report = {'mode': 'LIVE', 'operation_status': 'PARTIAL',
                  'frozen_cutoffs': {'15m': '2026-12-02T01:00:00+00:00'},
                  'clock_anomalies': [{}]}
        decision = {'id': 'A', 'decision': 'WATCH'}
        reconcile(report, research, [decision], [], [],
                  as_of='2026-12-02T01:14:00+00:00',
                  valid_card_ids={'A'}, final_state='AI_RESEARCH_COMPLETE')
        self.assertEqual(report['ai_research']['state'], 'AI_EVIDENCE_STALE')
        self.assertEqual(report['shortlist'], [])
        self.assertFalse(report['ai_research']['current_market_interpretation'])

    def test_unavailable_revalidation_preserves_incomplete_status(self):
        research = AIResearch()
        research.status['state'] = 'AI_RESEARCH_COMPLETE'
        report = {'mode': 'LIVE', 'operation_status': 'PARTIAL',
                  'trade_authorization': False}
        reconcile(report, research, None, [], [], as_of='2026-12-02T01:15:00+00:00',
                  final_state='AI_REVALIDATION_INCOMPLETE',
                  final_reason='REVALIDATION_EVIDENCE_UNAVAILABLE',
                  unresolved={'A': 'SOURCE_UNAVAILABLE'})
        self.assertEqual(report['ai_research']['state'], 'AI_REVALIDATION_INCOMPLETE')
        self.assertEqual(report['partial_reason'], 'REVALIDATION_EVIDENCE_UNAVAILABLE')
        self.assertFalse(report['ai_research']['current_market_interpretation'])
        self.assertEqual(report['shortlist'], [])
        self.assertEqual(report['ai_research']['reconciliation'], [
            {'card_id': 'A', 'disposition': 'UNRESOLVED_REVALIDATION',
             'reason': 'SOURCE_UNAVAILABLE'}])

    def test_wrong_provider_attestation_cannot_be_reused_after_model_switch(self):
        trustworthy_fixture = FixtureGateway(lambda _: [])
        def wrong_model(request, remaining):
            result = trustworthy_fixture(request, remaining)
            result['receipt']['native_identity']={'model':'old'}
            return result
        research = AIResearch(gateway=wrong_model,identity={'model':'current'})
        decision = research._run(DISCOVERY,[{'id':'row','citations':{}}],at='2026-01-20T12:00:00Z',
                                 mode='AUTHENTIC_REPLAY',extra={},config=load_config())
        self.assertIsNone(decision)
        self.assertEqual(research.status['state'],'AI_RECEIPT_UNVERIFIED')

    def test_29_watch_cards_keep_evidenced_rivals_without_forcing_contradictions(self):
        counts=(('F1',10),('F2',2),('F3',1),('F4',2),('F5',1),('F7',8),('F8',1),('F9',4))
        cards=[];rows=[]
        index=0
        for primary,count in counts:
            for _ in range(count):
                index+=1;cid=f'C{index:02d}';support=f'S{index:02d}';rival_id=f'R{index:02d}'
                rival='F4' if primary=='F2' else 'F2'
                cards.append({'id':cid,'native_symbol':f'COIN{index}USDT','timeframe':'1h',
                    'primary_family':primary,'families':[primary,rival],'qualified_alternatives':{},
                    'qualification':'TRIAL','eligible':False,'stage':'DEVELOPING',
                    'room':{'status':'ROOM_UNKNOWN'},'economics':{'status':'ECONOMICS_UNKNOWN'},
                    'formation_citations':[support],'citations':{support:{'measurement':'FORMATION'},
                        rival_id:{'measurement':'RIVAL_OBSERVATION'}},
                    'rivals':[{'family':primary,'supporting_ids':[support],'contradicting_ids':[]},
                        {'family':rival,'supporting_ids':[rival_id],'contradicting_ids':[]},
                        {'family':'NULL','supporting_ids':[],'contradicting_ids':[]}]})
                rows.append({'id':cid,'interpretation':primary,'rival':rival,
                    'stage':'DEVELOPING','decision':'WATCH','support':[support],
                    'contradiction':[],'next_question':'SAME_REFERENCE_RIVAL',
                    'deciding_factor':'SOURCE_GAP'})
        self.assertEqual(index,29)
        request={'stage':FINAL,'material_sha256':'material','card_limit':29,
            'evidence':cards,'assessment_evidence':{'summary':{}},
            'handoff_policy':'STRICT_RESEARCH_READY_V1'}
        reply={'schema_version':REPLY,'stage':FINAL,'material_sha256':'material',
            'trade_authorization':False,'rows':rows,
            'assessment':{'finding':'WATCH_ONLY','citations':['summary']}}
        checked=validate(reply,request)
        self.assertEqual(checked['accepted'],29)
        self.assertTrue(all(not row['contradiction'] and row['decision']=='WATCH'
                            for row in checked['reply']['rows']))
        falsely_null=deepcopy(reply)
        falsely_null['rows']=[{**row,'rival':'NULL'} for row in rows]
        with self.assertRaisesRegex(ContractError,'AGENT_REPLY_RIVAL'):
            validate(falsely_null,request)

    def test_trial_missing_economics_cannot_be_ready_even_if_flagged_eligible(self):
        card = {'id':'ALLO', 'native_symbol':'ALLOUSDT', 'timeframe':'1h',
            'reference':{'id':'REF'}, 'primary_family':'F9', 'families':['F9','F8'],
            'eligible':True, 'qualification':'TRIAL', 'stage':'DEVELOPING',
            'room':{'status':'ROOM_UNKNOWN'}, 'economics':{'status':'ECONOMICS_UNKNOWN'},
            'citations':{'fact':{}}, 'formation_citations':['fact']}
        request = {'stage':FINAL,'material_sha256':'m','card_limit':1,'evidence':[card],
                   'assessment_evidence':{'fact2':{}}, 'handoff_policy':'STRICT_RESEARCH_READY_V1'}
        decision = {'id':'ALLO','interpretation':'F9','rival':'F8','stage':'READY_FOR_DEEP',
                    'decision':'HANDOFF','support':['fact'],'contradiction':[],
                    'next_question':'SAME_REFERENCE_RIVAL','deciding_factor':'ORDERED_CONFIRMATION'}
        with self.assertRaises(ContractError):
            validate(envelope(request,[decision],finding='RESEARCH_HANDOFFS'),request)
        watch = {**decision, 'decision':'WATCH', 'stage':'DEVELOPING'}
        self.assertEqual(validate(envelope(request,[watch],finding='WATCH_ONLY'),request)['accepted'],1)
        qualified = {**card, 'qualification':'QUALIFIED', 'stage':'READY_FOR_DEEP',
                     'room':{'status':'ROOM_OBSERVED'},
                     'economics':{'status':'ECONOMICS_FAVORABLE_FOR_RESEARCH'}}
        self.assertEqual(validate(envelope(request,[decision],finding='RESEARCH_HANDOFFS'),
                                  {**request,'evidence':[qualified]})['accepted'],1)

        research = AIResearch()
        research.status['stages'][FINAL] = {'primary_families':{'ALLO':'F9'},
            'supplied_ids':['ALLO'], 'handoff_policy':'STRICT_RESEARCH_READY_V1'}
        report = {'mode':'SYNTHETIC','operation_status':'PARTIAL'}
        conditional = [{'card_id':'ALLO','instrument':'ALLOUSDT','stage':'CONDITIONAL_FOR_DEEP'}]
        reconcile(report,research,[decision],[],conditional,as_of='2026-01-20T12:00:00Z')
        # The reply may not promote the trial card, and Python keeps it out of the
        # deep shortlist; the deterministic gate lands it in conditional research.
        self.assertEqual(report['shortlist'],[])
        self.assertEqual([r['card_id'] for r in report['conditional_research_candidates']],['ALLO'])
        self.assertEqual(report['ai_research']['reconciliation'][0]['disposition'],'SELECTED')
        self.assertEqual(report['ai_research']['reconciliation'][0]['selected_card_id'],'ALLO')

    def test_rival_handoff_requires_independently_qualified_same_reference_card(self):
        original={'id':'A','native_symbol':'TESTUSDT','timeframe':'1h','reference':{'id':'REF'},
            'primary_family':'F2','families':['F2','F4'],'eligible':False,'qualification':'TRIAL',
            'citations':{'a':{},'b':{}},'formation_citations':['a'],'qualified_alternatives':{'F4':'B'}}
        rival={'id':'B','native_symbol':'TESTUSDT','timeframe':'1h','reference':{'id':'REF'},
            'primary_family':'F4','families':['F2','F4'],'eligible':True,'qualification':'QUALIFIED',
            'citations':{'b':{}},'formation_citations':['b']}
        request={'stage':FINAL,'material_sha256':'material','card_limit':2,
            'evidence':[original,rival],'assessment_evidence':{'a':{}}}
        row={'id':'A','interpretation':'F4','rival':'F2','stage':'READY_FOR_DEEP',
            'decision':'HANDOFF','support':['b'],'contradiction':[],
            'next_question':'FIRST_OBSTACLE','deciding_factor':'ORDERED_CONFIRMATION'}
        other={**row,'id':'B','interpretation':'NULL','rival':'F2','stage':'UNKNOWN','decision':'DECLINE'}
        reply=envelope(request,[row,other],finding='RESEARCH_HANDOFFS')
        self.assertEqual(validate(reply,request)['accepted'],2)
        for change in ({'qualification':'TRIAL'},{'eligible':False},{'reference':{'id':'OTHER'}},
                       {'formation_citations':[]}):
            bad=deepcopy(request);bad['evidence'][1].update(change)
            with self.subTest(change=change),self.assertRaises(ContractError):validate(reply,bad)
        bad=deepcopy(request);bad['evidence'][0]['citations'].pop('b')
        with self.assertRaisesRegex(ContractError,'AGENT_REPLY_CITATION'):validate(reply,bad)
        bad=deepcopy(request);bad['evidence'][0]['citations']['b']={'different':'content'}
        with self.assertRaisesRegex(ContractError,'AGENT_REPLY_CITATION'):validate(reply,bad)

        research=AIResearch();research.status['stages'][FINAL]={'primary_families':{'A':'F2','B':'F4'},
            'qualified_alternatives':{'A':{'F4':'B'}},'supplied_ids':['A','B']}
        report={'mode':'SYNTHETIC','operation_status':'PARTIAL'}
        reviews=[{'card_id':'B','instrument':'TESTUSDT','primary_family':'F4','stage':'READY_FOR_DEEP'}]
        reconcile(report,research,[row],reviews,[],as_of='2026-01-20T12:00:00Z')
        self.assertEqual(report['shortlist'][0]['card_id'],'B')
        self.assertEqual(report['shortlist'][0]['primary_family'],'F4')
        self.assertEqual(report['ai_research']['reconciliation'][0]['selected_card_id'],'B')
        self.assertFalse(any(r['card_id']=='B' and r['disposition']=='NOT_REVIEWED_BY_VERIFIED_AI'
            for r in report['ai_research']['reconciliation']))
        research.status['stages'][FINAL]['supplied_ids']=['A']
        report={'mode':'SYNTHETIC','operation_status':'PARTIAL'}
        reconcile(report,research,[row],reviews,[],as_of='2026-01-20T12:00:00Z')
        self.assertEqual(report['shortlist'],[])


if __name__ == '__main__':
    unittest.main()
