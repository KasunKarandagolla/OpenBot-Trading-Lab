"""Closed-source identity and recovery checks for the ordinary research broker."""
from dataclasses import replace
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from researcher.candidate_review import formation_cards
from researcher.contracts import ContractError, encode, utc
from researcher.engine_capabilities import analyze_selected
from researcher.observations import WIDTHS
from researcher.replay import synthetic_6b
from researcher.research import EvidenceConflict, Fact, fact_id
from researcher.research_evidence import ResearchEvidence
from researcher.research_loop import EvidenceReferences, run_research
from researcher.research_publication import render, seal
from researcher.settings import load_config
from test_d82_research_loop import reply
from test_session5 import instrument
from test_session6a import TICK, bars, ref


class InvestigationIdentity(unittest.TestCase):
    def setUp(self):
        api, client, sources, self.at, _ = synthetic_6b()
        self.broker = ResearchEvidence(
            {'mode':'SYNTHETIC','nominations':[],'packs':[],'causal_packs':[],
             'selected_research':[],'consumed_obstacles':[],'inventory':{'identity_hashes':{}}},
            members={m.native_symbol:m for m in api.instruments}, facts={}, cards=[], references=[],
            histories=api.samples, api=api, client=client, sources=sources, live_scope=(),
            clock=lambda:self.at, config=load_config(), quarantined=set())
        self.index = self.broker.index

    def question(self, name, tf, count, *, symbol='CONTROLUSDT', method='M01', operation='METHODS'):
        series = self.broker.histories[symbol,tf][0]
        return {'id':name,'operation':operation,'symbol':symbol,'timeframe':tf,
                'start':(utc(series[-1].end)-timedelta(seconds=count*WIDTHS[tf])).isoformat(),
                'end':series[-1].end,'essential':False,'question':'Is there an ordered closed path?',
                'changes':['Support the formation','Keep the rival open'],
                **({'method':method} if method else {})}

    def ask(self, question):
        return self.broker.investigate(question,self.index,remaining=lambda:600)

    def test_same_cutoff_windows_across_lanes_and_repeat_after_other_work(self):
        for tf in ('4h','1h','15m'):
            with self.subTest(timeframe=tf):
                first = self.question('first-'+tf,tf,54)
                wide = self.ask(first)
                saved = self.index.items[wide['evidence_ids'][-1]]
                self.assertEqual(saved['payload']['evaluation_window']['bars'],54)
                narrow = self.ask(self.question('narrow-'+tf,tf,30))
                overlap = self.ask(self.question('overlap-'+tf,tf,36))
                self.assertEqual({wide['status'],narrow['status'],overlap['status']},{'ANSWERED'})
                self.assertEqual(len({wide['evidence_ids'][-1],narrow['evidence_ids'][-1],
                                      overlap['evidence_ids'][-1]}),3)
                count = len(self.index.items)
                self.at = (utc(self.at)+timedelta(seconds=1)).isoformat()
                self.broker.answers.clear()
                self.assertEqual(self.ask(first)['evidence_ids'],wide['evidence_ids'])
                self.assertIs(self.index.items[saved['id']],saved)
                self.assertEqual(len(self.index.items),count)
                short = EvidenceReferences('fixture')
                self.assertEqual(short.resolve(short.show(saved['id'])),saved['id'])

    def test_method_reuse_binds_version_parameters_qualification_and_support(self):
        name, tf = 'CONTROLUSDT','4h'
        all_bars, source = self.broker.histories[name,tf]
        selected = all_bars[-30:]
        cutoff = selected[-1].end
        histories = {(name,tf):(selected,source)}
        tick = self.broker.members[name].tick_size
        engine = analyze_selected(selected,tick,cutoff=cutoff,as_of=self.at,selection='M01')
        first, = self.broker._methods(name,tf,cutoff,engine,source,histories)
        full = analyze_selected(selected,tick,cutoff=cutoff,as_of=self.at)
        full_ids = self.broker._methods(name,tf,cutoff,full,source,histories)
        self.assertIn(first,full_ids)
        versions = dict(engine,methods=[engine['methods'][0] | {'version':'fixture-reducer-v2'}])
        version, = self.broker._methods(name,tf,cutoff,versions,source,histories)
        parameterized = analyze_selected(selected,tick*2,cutoff=cutoff,as_of=self.at,selection='M01')
        parameters, = self.broker._methods(name,tf,cutoff,parameterized,source,histories)
        with patch.object(self.broker.sources,'qualified',return_value={'M01'}):
            qualified, = self.broker._methods(name,tf,cutoff,engine,source,histories)
        with patch.object(self.broker.sources,'method_observations',{
                (name,tf,'M01','F1'):Fact('fixture-support',self.broker.members[name],
                'FIXTURE_SUPPORT',True,'BOOLEAN',tf,cutoff,cutoff,self.at,self.at,
                'FIXTURE',fact_id('support'),'EXACT_REPORTED',True,'QUALIFIED','SYNTHETIC',86400)},
                create=True):
            supported, = self.broker._methods(name,tf,cutoff,engine,source,histories)
            self.assertIn('fixture-support', self.index.items[supported]['depends_on'])
        self.assertEqual(len({first,version,parameters,qualified,supported}),5)

        inconsistent = dict(engine,methods=[engine['methods'][0] | {'value':{'unexpected':True}}])
        with self.assertRaises(EvidenceConflict) as raised:
            self.broker._methods(name,tf,cutoff,inconsistent,source,histories)
        diagnostic = raised.exception.diagnostic
        self.assertEqual(diagnostic['evidence_id'],first)
        self.assertIn('payload.result',diagnostic['differing_fields'])
        self.assertEqual(self.index.items[first]['payload']['result'], engine['methods'][0])

    def test_named_family_has_same_results_as_full_engine(self):
        from researcher.structures import swing_references

        for tf in ('4h','1h','15m'):
            with self.subTest(timeframe=tf):
                series = self.broker.histories['CONTROLUSDT',tf][0][-40:]
                tick = self.broker.members['CONTROLUSDT'].tick_size
                refs = swing_references(series,tick,as_of=self.at)
                scope = dict(cutoff=series[-1].end,as_of=self.at,references=refs,current_episodes=True)
                full = analyze_selected(series,tick,**scope)
                named = analyze_selected(series,tick,selection='F2',**scope)
                self.assertEqual(named['families'],[f for f in full['families'] if f['family']=='F2'])
                self.assertEqual(named['family_inputs_sha256']['F2'],full['family_inputs_sha256']['F2'])
                self.assertFalse(named['methods'])
                self.assertFalse(named['shadow_methods'])

    def test_bar_reuse_keeps_first_receipt_and_checks_claimed_identity(self):
        name, tf = 'CONTROLUSDT','1h'
        bar_series, source = self.broker.histories[name,tf]
        bar = bar_series[-1]
        first = self.broker._history(name,tf,[bar],source)
        saved = self.index.items[bar.id] = json.loads(encode(self.index.items[bar.id]))
        later = (utc(bar.received_at)+timedelta(seconds=1)).isoformat()
        second_bar = replace(bar,received_at=later,source_hash=fact_id('second-body'))
        second = self.broker._history(name,tf,[second_bar],source | {
            'source_response_sha256':second_bar.source_hash,
            'receipt':source['receipt'] | {'received_at_utc':later,'response_sha256':second_bar.source_hash}})
        self.assertNotEqual(first,second)
        self.assertIs(self.index.items[bar.id],saved)
        self.assertEqual(self.index.items[first]['depends_on'],self.index.items[second]['depends_on'])
        forged = replace(bar,close=bar.close+TICK)
        forged.__dict__['id'] = bar.id
        with self.assertRaises(EvidenceConflict):
            self.broker._history(name,tf,[forged],source)
        self.assertIs(self.index.items[bar.id],saved)

    def test_optional_failure_rolls_back_and_terminal_faults_stop(self):
        original_answer = self.broker._answer
        name, tf = 'CONTROLUSDT','1h'
        anchor = self.index.add('CONTEXT','', 'MARKET',None,{'source':'fixture'},qualification='QUALIFIED')
        root = self.index.items[anchor]
        first = self.question('fault',tf,54,method=None,operation='CLOSED_HISTORY')
        second = self.question('independent',tf,30,method=None,operation='CLOSED_HISTORY')

        for fault, state in (('local','COMPLETE_EMPTY'),('arithmetic','COMPLETE_EMPTY'),
                             ('shared','FAILED'),('cancel','INTERRUPTED')):
            with self.subTest(fault=fault):
                self.broker.answers.clear()
                saved = set(self.index.items)
                saved_references = self.broker.references
                checkpoints, packets, operations = [], [], []
                def investigate(n, tf, start, end, operation, method, remaining):
                    operations.append(start)
                    if start == second['start']:
                        return original_answer(n,tf,start,end,operation,method,remaining)
                    original_answer(n,tf,start,end,operation,method,remaining)
                    marker = self.index.add('FACT',name,tf,end,{'value':'staged'})
                    self.broker.point_answers[name,tf,'M29'] = [marker]
                    self.broker.facts[marker] = 'staged fixture'
                    self.broker.references = ('staged fixture',)
                    if fault == 'shared':
                        raise ContractError('RESEARCH_EVIDENCE_ID_COLLISION')
                    if fault == 'cancel':
                        raise ContractError('RUNNER_CANCELLATION_REQUESTED')
                    if fault == 'arithmetic':
                        raise ArithmeticError('untrusted diagnostic sample')
                    self.index.add('CONTEXT','','MARKET',None,{'private-credential-field':'fixture secret'},
                                   evidence_id=anchor,qualification='QUALIFIED')
                def exchange(packet, remaining):
                    packets.append(packet)
                    if len(packets)==1:
                        assessment={'scope':'universe','evidence_ids':[anchor],
                                    'interpretation':'The fixture establishes the assessment scope.'}
                        return reply(packet,assessments=[assessment],investigate=[first,second])
                    return reply(packet,finalize=True,context=[{
                        'text':'The benchmark remains in fixture balance.','evidence_ids':[anchor]}])
                with patch.object(self.broker,'_answer',side_effect=investigate):
                    result = run_research(run_id='fixture',index=self.index,members=self.broker.members,
                        coverage={'acquisition_complete':True,'assessment_obligations':{'universe':{'id':anchor}}},
                        context=[anchor],clock=lambda:self.at,remaining=lambda:600,exchange=exchange,
                        investigate=self.broker.investigate,refresh=self.broker.refresh,
                        checkpoint=lambda wrapped:checkpoints.append(encode(wrapped)))
                self.assertEqual(result['state'],state,(result.get('failure_diagnostic'),
                                                        result['completion_gaps'],result['rejections']))
                self.assertIs(self.index.items[anchor],root)
                self.assertIs(self.broker.references,saved_references)
                self.assertFalse(self.broker.facts)
                self.assertFalse(self.broker.point_answers)
                self.assertFalse(any(row['payload']=={'value':'staged'} for row in self.index.items.values()))
                self.assertTrue(checkpoints)
                if fault in ('shared','cancel'):
                    self.assertEqual(operations,[first['start']])
                    self.assertEqual(set(self.index.items),saved)
                    self.assertEqual(result['requests'][0]['processing_status'],'PARTIALLY_PROCESSED')
                else:
                    self.assertEqual(operations,[first['start'],second['start']])
                    failed, succeeded = result['questions']
                    self.assertEqual((failed['status'],succeeded['status']),('UNANSWERED','ANSWERED'))
                    self.assertFalse(failed['evidence_ids'])
                    self.assertEqual(failed['failure_diagnostic']['investigation_id'],'fault')
                    self.assertNotIn('fixture secret',encode(failed['failure_diagnostic']))
                    self.assertNotIn('private-credential-field',encode(failed['failure_diagnostic']))
                    self.assertTrue(succeeded['presented_ids'])
                    self.assertTrue(render(seal(result)))


class FormationIdentity(unittest.TestCase):
    def test_formation_fingerprint_and_qualification_leave_prior_facts_immutable(self):
        history=bars([(99,100,98,99),(99,102,98,99),(99,101,92,93),(93,94,92,93),
                      (99,103,98,102),(102,103,101,102),(102,103,101,102)])
        frozen=ref(history)
        at=history[-1].end
        member=replace(instrument(frozen.native_symbol),captured_at_utc=at)
        facts={b.id:Fact(b.id,member,'SELECTED_CLOSED_BAR',{'close':b.close},'USDT_PER_BASE',
               b.timeframe,b.end,b.end,b.end,b.end,'FIXTURE',fact_id(b.id),'EXACT_REPORTED',
               True,'QUALIFIED','SYNTHETIC',86400) for b in history}
        full=analyze_selected(history,TICK,cutoff=at,as_of=at,references=(frozen,))
        engine={**full,'families':[entry for entry in full['families'] if entry['reference_id']==frozen.id]}
        def form(bundle,qualified=()):
            cards, references, _ = formation_cards(bundle,member,facts,cutoff=at,as_of=at,
                mode='SYNTHETIC',qualified_families=qualified)
            self.assertTrue(references)
            return next(card for card in cards if card.primary_family=='F4')
        first=form(engine)
        before={i:facts[i] for i in first.evidence_ids}
        distinct=form(engine | {'evaluation_inputs_sha256':fact_id('different-warm-up-policy')})
        qualified=form(engine,('F4',))
        self.assertEqual(first.id,distinct.id)
        self.assertEqual(first.id,qualified.id)
        self.assertEqual(len(set(first.evidence_ids+distinct.evidence_ids+qualified.evidence_ids)),6)
        self.assertEqual(form(engine).evidence_ids,first.evidence_ids)
        self.assertEqual({i:facts[i] for i in before},before)

        inconsistent={**engine,'families':[h if h['family']!='F4' else
            h | {'details':h['details'] | {'unexpected':True}} for h in engine['families']]}
        with self.assertRaises(EvidenceConflict) as raised:
            form(inconsistent)
        self.assertIn('response_hash',raised.exception.diagnostic['differing_fields'])
        self.assertEqual({i:facts[i] for i in before},before)
