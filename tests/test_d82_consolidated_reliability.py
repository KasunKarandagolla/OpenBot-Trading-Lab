"""Ordinary D82 reliability regressions. All source and model inputs are offline."""
import copy
import json
import os
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from researcher import openbot_runner as runner
from researcher.candidate_review import Hypothesis
from researcher.contracts import ContractError, digest, utc
from researcher.discovery import scan_market_research
from researcher.file_transport import BOOT_ID
from researcher.observations import WIDTHS
from researcher.replay import synthetic_6b
from researcher.research_evidence import ResearchEvidence
from researcher.research_loop import EvidenceIndex, run_research
from researcher.research_publication import OUTCOMES, render, seal
from researcher.revalidation import changed_research_dependencies
from researcher.screening import closed_cutoff
from researcher.settings import ROOT
from researcher.transport import ENDPOINTS, ProviderError, PublicHTTP
from test_d82_research_loop import AT, finding, question, reply


class InteractionReliability(unittest.TestCase):
    def setUp(self):
        self.index = EvidenceIndex()
        self.close = self.index.add('SCALAR', 'BTCUSDT', '1h', closed_cutoff(AT, '1h'), {},
                                    numbers={'close':{'value':'100', 'units':'USDT_PER_BASE'}})

    def test_typed_and_serialized_hypothesis_views_match(self):
        hypothesis = Hypothesis('F4', 'BULLISH', 'TRIAL', (), (), 'Require a reclaim')
        scope = {'symbol':'BTCUSDT', 'timeframe':'1h'}
        views = []
        for entry in (hypothesis, asdict(hypothesis)):
            index = EvidenceIndex()
            cid = index.add('CANDIDATE', 'BTCUSDT', '1h', closed_cutoff(AT, '1h'),
                            {'hypotheses':(entry,), 'reference_id':'r'}, dependencies=['r'])
            views.append(index.answer_view({'evidence_ids':[cid], 'scope':scope}, AT, 16_000))
            self.assertIs(index.items[cid]['payload']['hypotheses'][0], entry)
        self.assertEqual(*views)
        self.assertEqual(views[0]['observations'][0]['observations']['hypotheses'],
                         [{'family':'F4','direction':'BULLISH','verdict':'TRIAL',
                           'next_discriminator':'Require a reclaim'}])

    def test_failure_mid_exchange_preserves_valid_analysis_and_primary_diagnostic(self):
        seen, checkpoints = [], []
        end = closed_cutoff(AT, '1h')
        inspections = [question('first', end, end), question('unfinished', end, end)]

        def model(request, _):
            seen.append(request)
            if len(seen) == 1:
                return reply(request, findings=[finding(self.close)])
            return reply(request, investigate=inspections,
                         assessments=[{'scope':'1h', 'evidence_ids':[self.close],
                                       'interpretation':'Balance remains the rival interpretation.'}])

        def investigate(inquiry, _, **kwargs):
            if inquiry['id'] == 'unfinished':
                raise RuntimeError('https://private.example/?token=synthetic-secret')
            return {'question_id':inquiry['id'], 'question':inquiry['question'],
                    'status':'ANSWERED', 'evidence_ids':[self.close], 'essential':False}

        def checkpoint(record):
            if len(record['requests']) > 1:
                raise OSError('unsafe diagnostic text')
            checkpoints.append(copy.deepcopy(record))

        result = run_research(run_id='offline', index=self.index, members={'BTCUSDT'},
            coverage={'acquisition_complete':True,'assessment_obligations':{'1h':{'id':self.close}}},
            context=[self.close], clock=lambda:AT, remaining=lambda:600, exchange=model,
            investigate=investigate, refresh=None, checkpoint=checkpoint)
        self.assertEqual(result['state'], 'FAILED')
        self.assertTrue(result['scope']['acquisition_complete'])
        self.assertEqual(len(checkpoints), 1)
        self.assertEqual(len(result['findings']), 1)
        self.assertIn('1h', result['assessments'])
        self.assertEqual([q['question_id'] for q in result['questions']], ['first'])
        self.assertEqual(result['requests'][-1]['processing_status'], 'PARTIALLY_PROCESSED')
        self.assertIn('INVESTIGATION_UNFINISHED', result['completion_gaps'])
        self.assertEqual(result['failure_diagnostic']['investigation_id'], 'unfinished')
        self.assertEqual(result['failure_diagnostic']['request_id'], seen[-1]['request_id'])
        self.assertEqual(result['failure_diagnostic']['exception_type'], 'RuntimeError')
        self.assertEqual(result['checkpoint_diagnostic']['exception_type'], 'OSError')
        self.assertNotIn('synthetic-secret', str(result))
        self.assertNotIn('unsafe diagnostic text', str(result))

    def test_malformed_nested_content_stays_recoverable(self):
        received = []
        cases = [
            finding(self.close, id='bad-method', scenario={'method':[], 'basis':{},
                'low_multiple':1,'high_multiple':2,'horizon_bars':1,'assumptions':'Conditional'}),
            finding(self.close, id='bad-basis', scenario={'method':'HISTORICAL_RANGE_SCENARIO',
                'basis':{'evidence_id':{}},'low_multiple':1,'high_multiple':2,
                'horizon_bars':'two','assumptions':'Conditional'}),
            finding(self.close, id='unknown-ref', support=['missing']),
            finding(self.close, id='wrong-scope', symbol='ETHUSDT'),
        ]

        def model(request, _):
            received.append(request)
            if len(received) == 1:
                return reply(request, findings=[finding(self.close), *cases],
                    inspect=[{'ids':[{}]}], investigate=[{'id':{}}],
                    assessments=[{'scope':[], 'evidence_ids':[self.close], 'interpretation':'Balance'}],
                    dispositions=[{'question_id':[], 'resolution':{},'reason':'Reason','evidence_ids':[]}],
                    external_context={'status':'AVAILABLE','sources':[{'url':'https://[bad'}]})
            return reply(request, finalize=True)

        result=run_research(run_id='offline', index=self.index, members={'BTCUSDT','ETHUSDT'},
            coverage={'acquisition_complete':True}, context=[self.close], clock=lambda:AT,
            remaining=lambda:600, exchange=model, investigate=None, refresh=None)
        self.assertEqual([row['id'] for row in result['findings']], ['quiet-reversal'])
        self.assertEqual({row['action'] for row in result['rejections']},
                         {'FINDING','INSPECT','INVESTIGATE','ASSESSMENT','DISPOSITION','EXTERNAL_CONTEXT'})
        self.assertEqual(len(received), 2)
        self.assertEqual(result['state'], 'INCOMPLETE')

    def test_rollover_does_not_refresh_constituents_of_a_full_universe(self):
        lanes = ('4h','1h','15m')
        later = (utc(AT)+timedelta(hours=4)).isoformat()
        aggregates, direct = [], []
        for tf in lanes:
            cutoff = closed_cutoff(AT, tf)
            ids = [self.index.add('BROAD_SCOPE', f'TEST{n}USDT', tf, cutoff, {})
                   for n in range(520)]
            direct.append(ids[0])
            aggregates.append(self.index.add('BROAD_DISTRIBUTION', '', tf, cutoff, {},
                                             dependencies=ids, qualification='QUALIFIED'))
        historical = {'evidence_ids':aggregates,'historical':aggregates}
        self.assertFalse(changed_research_dependencies(historical, self.index.items, later))
        changes = changed_research_dependencies({'evidence_ids':aggregates}, self.index.items, later)
        self.assertEqual({(n,tf) for n,tf,_ in changes}, {('',tf) for tf in lanes})
        separately_cited = {'evidence_ids': [*aggregates,*direct], 'historical': aggregates}
        changes = changed_research_dependencies(separately_cited, self.index.items, later)
        self.assertEqual({(n,tf) for n,tf,_ in changes}, {('TEST0USDT',tf) for tf in lanes})
        calls = []

        def model(request, _):
            return reply(request, context=[
                {'text':'The aggregate was observed at the earlier cutoff.',**historical},
                {'text':'The cited cases need a current check.', 'evidence_ids':direct},
                {'text':'The current market interpretation needs a new aggregate.', 'evidence_ids':aggregates}],
                finalize=True)

        def refresh(scope, _, **kwargs):
            calls.append(scope)
            return {'status':'UNANSWERED','reason':'CURRENT_SOURCE_NOT_AVAILABLE'}

        started=time.monotonic()
        result = run_research(run_id='rollover', index=self.index, members={'TEST0USDT'},
            coverage={'acquisition_complete':True}, context=[*aggregates,*direct], clock=lambda:later,
            remaining=lambda:600, exchange=model, investigate=None, refresh=refresh)
        print(f'D82 rollover check {time.monotonic()-started:.3f}s, {len(calls)} refresh calls')
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(symbol == 'TEST0USDT' for symbol, _, _ in calls))
        self.assertIn('CURRENT_MARKET_CONTEXT_UNVERIFIED', result['completion_gaps'])
        self.assertEqual({r['reason'] for record in result['reconciliation'] for r in record['refresh']},
                         {'CURRENT_SOURCE_NOT_AVAILABLE', 'CURRENT_MARKET_SCOPE_UNAVAILABLE'})
        self.assertEqual([row['freshness'] for row in result['market_context']],
                         ['SNAPSHOT_CONTEXT','DATED_CONTEXT','DATED_CONTEXT'])
        self.index.items[direct[0]]['qualification'] = 'INVALIDATED'
        del self.index.items[direct[1]]
        self.index.items[direct[2]]['cutoff'] = (utc(later)+timedelta(hours=1)).isoformat()
        changed = changed_research_dependencies(historical, self.index.items, later)
        self.assertEqual({row['reason'] for item in changed.values() for row in item['dependencies']},
                         {'MATERIAL_DEPENDENCY_UNAVAILABLE','EVIDENCE_NOT_YET_AVAILABLE'})

    def test_live_style_methods_answer_through_scanner_and_failure_after_acquisition(self):
        api, client, sources, at, _ = synthetic_6b()
        end = closed_cutoff(at, '1h')
        start = (utc(end)-timedelta(hours=180)).isoformat()
        packets, progress = [], []
        captured = []

        def model(request, _):
            packets.append(request)
            if len(packets) == 1:
                return reply(request, investigate=[question('rivals',end,start,
                             operation='METHODS',symbol='CONTROLUSDT')])
            observations = request['feedback'][0]['question']['observations']
            self.assertTrue(any(row['kind']=='METHOD' for row in observations))
            candidates = [row['observations']['hypotheses'] for row in observations
                          if row['kind']=='CANDIDATE']
            self.assertTrue(any(candidates), observations[:1])
            raise RuntimeError('private material from the response boundary')

        original = ResearchEvidence._card
        def card(evidence, candidate, at, **scope):
            captured.extend(candidate.hypotheses)
            return original(evidence, candidate, at, **scope)

        with patch.object(ResearchEvidence, '_card', card):
            result = scan_market_research(api=api, client=client, sources=sources, clock=lambda:at,
                mode='SYNTHETIC', ledger_path=':memory:', job_id='methods-offline',
                runtime_remaining=lambda:600, research_exchange=model,
                operation_progress=lambda operation, **fields:progress.append((operation,fields)))
        research = result['market_research']
        self.assertTrue(captured and all(isinstance(h,Hypothesis) for h in captured))
        self.assertEqual(research['failure_diagnostic']['exception_type'], 'RuntimeError', research['failure_diagnostic'])
        self.assertTrue(research['scope']['acquisition_complete'])
        self.assertEqual(research['questions'][0]['status'], 'ANSWERED')
        self.assertTrue(research['questions'][0]['presented_ids'])
        self.assertNotIn('private material', str(research['failure_diagnostic']))
        self.assertIn('binance_broad_acquisition', [label for label, _ in progress])
        self.assertIn('targeted_investigation', [label for label, _ in progress])


@unittest.skipUnless(BOOT_ID, 'requires Linux same-boot file worker')
class PublicationReliability(unittest.TestCase):
    def setUp(self):
        ROOT.joinpath('work').mkdir(exist_ok=True)
        scratch = self.enterContext(TemporaryDirectory(dir=ROOT/'work'))
        self.enterContext(patch.object(runner,'BASE',Path(scratch)))
        self.job = '20261114T000000Z-'+'b'*32
        self.folder = runner._job(self.job)
        self.commit = 'a'*40

    def state(self, state):
        return {'job_id':self.job,'state':state,'review_transport':runner.FILE_TRANSPORT,
            'research_contract':'D82_INTERACTION_V1','supervisor_required':True,
            'commit':self.commit,'trade_authorization':False,'authorization':'OFFLINE_TEST',
            'provider_model':{},'runtime':{'started_monotonic':time.monotonic(),
                'absolute_runtime_seconds':240,'monotonic_boot_id':BOOT_ID}}

    def test_every_outcome_and_mismatch(self):
        for outcome, (terminal, _) in OUTCOMES.items():
            with self.subTest(outcome=outcome):
                runner._write(self.folder/'state.json',self.state('SCANNING'))
                doc = seal({'job_id':self.job,'commit':self.commit,'state':outcome,
                    'trade_authorization':False,'scope':{},'as_of':AT,'findings':[]})
                markdown = render(doc)
                (self.folder/'report.md').write_bytes(markdown)
                doc['delivery_artifact'] = {'revision':doc['revision'],'sha256':digest(markdown)}
                runner._write(self.folder/'report.json',doc)
                runner._write_completion_checkpoint(self.folder,self.job,self.commit,terminal,
                                                    publication_receipt=True)
                status = runner.file_status(self.job)
                self.assertEqual(status['state'],terminal)
                self.assertEqual(status['research_state'],outcome)
                self.assertEqual(status['publication_status'],'LOCALLY_VERIFIED')
                self.assertIsNone(status['runtime']['remaining_seconds'])
                self.assertGreater(status['runtime']['unused_original_allowance_seconds'],0)
                receipt = runner._read(self.folder/'publication.json')
                for key,value in [('revision','f'*64),('job_id','wrong'),('commit','c'*40),
                                  ('research_state','UNKNOWN'),
                                  ('terminal_state','PARTIAL' if terminal!='PARTIAL' else 'COMPLETED')]:
                    runner._write(self.folder/'publication.json',receipt | {key:value})
                    self.assertEqual(runner.file_status(self.job)['publication_status'],'NOT_VERIFIED')
                runner._write(self.folder/'publication.json',receipt)
                for filename in ('report.json','report.md'):
                    target = self.folder/filename
                    raw = target.read_bytes()
                    target.write_bytes(raw+b' ')
                    self.assertEqual(runner.file_status(self.job)['publication_status'],'NOT_VERIFIED')
                    target.write_bytes(raw)

    def test_configuration_failure_gets_a_verified_failed_report(self):
        runner._write(self.folder/'state.json',self.state('STARTING'))
        runner._write(self.folder/'process.json',runner._process_record(os.getppid()))
        with patch('researcher.discovery.scan_market_research',
                   side_effect=ContractError('BASIS_HTTP_ALLOWANCE_INVALID')):
            status = runner.run_file_job(self.job)
        self.assertEqual(status['research_state'],'FAILED')
        self.assertEqual(status['publication_status'],'LOCALLY_VERIFIED')
        self.assertEqual(status['failure_diagnostic']['contract_code'],'BASIS_HTTP_ALLOWANCE_INVALID')
        self.assertTrue(status['attachment_path'].endswith('report.md'))

    def test_secondary_publication_failure_keeps_original_research_cause(self):
        runner._write(self.folder/'state.json',self.state('STARTING'))
        runner._write(self.folder/'process.json',runner._process_record(os.getppid()))
        primary = {'category':'INTERNAL_RESEARCH','exception_type':'TypeError',
                   'processing_stage':'investigation_presentation'}
        scanned = {'mode':'SYNTHETIC','market_research':{'state':'FAILED',
            'as_of':AT,'failure':'RESEARCH_PROCESSING_FAILED','failure_diagnostic':primary,
            'scope':{'acquisition_complete':True},'findings':[],'evidence':{}}}
        with patch('researcher.discovery.scan_market_research',return_value=scanned), patch(
                'researcher.diagnostic_export._publish',side_effect=OSError('private publication path')):
            status = runner.run_file_job(self.job)
        self.assertEqual(status['state'],'FAILED')
        self.assertEqual(status['failure_diagnostic'],primary)
        self.assertEqual(status['publication_diagnostic']['category'],'PUBLICATION')
        retained = runner._read(self.folder/'report.json')
        self.assertTrue(retained['scope']['acquisition_complete'])
        self.assertEqual(retained['failure_diagnostic'],primary)
        self.assertNotIn('private publication path',str(retained))
        self.assertNotIn('attachment_path',status)

    def test_full_universe_ordinary_worker(self):
        from dataclasses import replace
        import csv
        from threading import Event, Thread
        from researcher.replay import ReplayAPI
        from test_d82_external_context import contribution, source

        base, client, sources, at, _ = synthetic_6b()
        members = list(base.instruments)
        samples = dict(base.samples)
        for n in range(517):
            name = f'FIXTURE{n:04d}USDT'
            members.append(replace(members[1],native_symbol=name))
            for tf in WIDTHS:
                bars, origin = base.samples['ETHUSDT',tf]
                # The broad reducers need the last closed bars and their baseline.
                tail = [replace(bar,native_symbol=name) for bar in bars[-175:]]
                if n == 0 and tf == '1h':
                    bar = tail[-1]
                    tail[-1] = replace(bar, base_volume=bar.base_volume*10, quote_volume=bar.quote_volume*10,
                                       buy_base=bar.buy_base*10, buy_quote=bar.buy_quote*10)
                sha = digest(f'{name}:{tf}:offline'.encode())
                samples[name,tf] = (tail,{**origin,'native_symbol':name,
                    'source_response_sha256':sha,'receipt':origin['receipt'] | {'response_sha256':sha}})
        api = ReplayAPI(at=at,mode='SYNTHETIC',instruments=members,samples=samples,
                        inventory_hash='FULL_UNIVERSE_OFFLINE')
        sources.screen_source.api = api
        started, release = Event(), Event()
        now = [at]
        original_klines = api.klines
        history_sizes = []

        def klines(*args, **kwargs):
            if not started.is_set():
                started.set()
                if not release.wait(10):
                    raise RuntimeError('controlled acquisition did not resume')
            result = original_klines(*args, **kwargs)
            history_sizes.append((kwargs['bars'],len(result[0])))
            return result

        api.klines = klines
        def rate_limited():
            raise ProviderError('HTTP_429')
        client.connect = rate_limited
        sources.screen_source.screen = lambda *_: rate_limited()
        state = self.state('STARTING')
        state['runtime']['absolute_runtime_seconds'] = 3600
        runner._write(self.folder/'state.json',state)
        runner._write(self.folder/'process.json',runner._process_record(os.getppid()))

        def scan(**kwargs):
            return scan_market_research(**(kwargs | {'api':api,'client':client,'sources':sources,
                                                     'mode':'SYNTHETIC','clock':lambda:now[0], 'live_specialists':None}))

        result = []
        start_wall = time.monotonic()
        with patch('researcher.discovery.scan_market_research',side_effect=scan):
            thread = Thread(target=lambda:result.append(runner.run_file_job(self.job)),daemon=True)
            thread.start()
            try:
                self.assertTrue(started.wait(30),result or runner._read(self.folder/'state.json'))
                active = runner.file_status(self.job)
                self.assertEqual(active['active_operation'],'binance_broad_acquisition')
                self.assertEqual(active['last_completed_operation'],'basis_handshake_and_resource_plan')
                self.assertEqual(active['acquisition_progress']['total_contract_timeframes'],1560)
                self.assertGreater(active['runtime']['remaining_seconds'],0)
                release.set()
                seen = set()
                deadline = time.monotonic()+80
                while thread.is_alive() and time.monotonic()<deadline:
                    state = runner._read(self.folder/'state.json')
                    stage = state.get('ai_stage')
                    if state['state']!='FILE_REVIEW_READY' or stage in seen:
                        time.sleep(.02)
                        continue
                    status = runner.file_status(self.job)
                    packet = json.loads(Path(status['evidence_path']).read_bytes())
                    if not seen:
                        self.assertEqual(status['active_operation'],'await_research_submission')
                        overview=json.loads(Path(status['overview_path']).read_bytes())
                        with Path(status['comparison_path']).open(newline='',encoding='utf8') as file:
                            rows=list(csv.DictReader(file))
                        self.assertEqual(len(rows),1560)
                        self.assertEqual(overview['eligible_contracts'],520)
                        self.assertTrue(overview['acquisition_complete'],overview['lanes'])
                        selected = next(row for row in rows if row['symbol']=='BTCUSDT' and row['timeframe']=='1h')
                        benchmark = selected['evidence_ref']
                        unusual = next(row for row in rows if row['symbol']=='FIXTURE0000USDT'
                                       and row['timeframe']=='1h')
                        self.assertGreater(float(unusual['quote_rvol32']),5)
                        end = closed_cutoff(at,'1h')
                        start = (utc(end)-timedelta(hours=180)).isoformat()
                        assessments = [{'scope':tf,'evidence_ids':[lane['distribution_ref']], 'interpretation':'Fixture observations show a broad balance.'}
                            for tf,lane in overview['lanes'].items()]
                        assessments.append({'scope':'universe','evidence_ids':[benchmark],
                                            'interpretation':'The benchmark and the sampled formation call for separate interpretations.'})
                        event = (utc(at)-timedelta(hours=90)).isoformat()
                        extras={'scope':'Sample exchange', 'units':'Announcements', 'estimate_status':'Reported',
                                'asset_relevance':'Fixture contract sector'}
                        inquiries = [question('competing-methods',end,start,operation='METHODS',symbol='CONTROLUSDT'),
                            question('participation-outlier',end,(utc(end)-timedelta(hours=8)).isoformat(),
                                     operation='BAR_FLOW',symbol=unusual['symbol'],
                                     question='Did reported aggressor activity accompany the unusual quote participation?')]
                        payload = {'assessments':assessments, 'findings':[finding(benchmark)],
                            'investigate':[{k:v for k,v in q.items() if k!='id'} for q in inquiries],
                            'external_context':contribution(source(event_at=event,published_at=event,
                                                                   retrieved_at=at,**extras))}
                    else:
                        answer, flow = [r['question'] for r in packet['feedback'] if 'question' in r]
                        self.assertEqual(flow['status'],'ANSWERED')
                        flow_ref = next(row['ref'] for row in flow['observations']
                                        if row['kind']=='HISTORY_CALCULATION' and row['qualification']=='QUALIFIED')
                        self.assertEqual(answer['status'],'ANSWERED')
                        methods=[row for row in answer['observations'] if row['kind']=='METHOD']
                        self.assertGreater(len(methods),1)
                        self.assertTrue(any(row['kind']=='CANDIDATE' for row in answer['observations']))
                        dated=overview['lanes']['15m']['distribution_ref']
                        now[0]=(utc(at)+timedelta(minutes=15)).isoformat()
                        hour = next(row for row in assessments if row['scope']=='1h')
                        window=next(row for row in answer['observations'] if
                                    row['kind']=='HISTORY_CALCULATION' and row['qualification']=='QUALIFIED')
                        payload={'findings':[finding(window['ref'],id='control-rotation',symbol='CONTROLUSDT',
                            priority=2,direction='TWO_SIDED',maturity='MATURE',
                            structure='An earlier expansion already retraced into the measured window.',
                            prospective_view='The earlier benchmark setup has a clearer new test. Revisit this mature move only if an edge holds after a fresh rejection.',
                            trigger='A confirmed rejection at either boundary.',
                            rival='A sustained move beyond the range could mark repricing.',
                            reassess_after_bars=2,
                            scenario={'method':'HISTORICAL_RANGE_SCENARIO','basis':{'evidence_id':window['ref'],'field':'range'},
                                'low_multiple':'0.1','high_multiple':'0.2','horizon_bars':None,
                                'assumptions':'An illustrative part of the observed range if the rejection holds.'}),
                            finding(flow_ref, id='participation-outlier', symbol=unusual['symbol'],
                                direction='UNKNOWN', maturity='UNKNOWN', status='UNKNOWN', priority=3,
                                structure='Quote participation expanded without establishing a directional formation.',
                                rival='Two-sided trade could explain the volume without resolving price direction.',
                                uncertainty='Closed bar aggressor totals cannot establish the intrabar sequence.')],
                                 'context':[{'text':'The benchmark remained in balance at its current cutoff.',
                                             'evidence_ids':[benchmark]},
                                            {'text':'The shortest lane is a dated distribution.',
                                             'evidence_ids':[dated],'historical':[dated]}],
                                 'assessments':[hour | {'evidence_ids':[*hour['evidence_ids'],window['ref']]}],
                                 'dispositions':[{'question_id':answer['question_id'],'resolution':'RESOLVED_BY_ALTERNATE',
                                     'reason':'The qualified history bounds price rotation while the formation alternatives remain conditional.',
                                     'evidence_ids':[next(row['ref'] for row in answer['observations'] if
                                         row['kind']=='HISTORY_CALCULATION' and row['qualification']=='QUALIFIED')]},
                                     {'question_id':flow['question_id'],'resolution':'ANSWERED_INCONCLUSIVE',
                                      'reason':'The bar aggregate leaves the intrabar response unclassified.',
                                      'evidence_ids':[flow_ref]}],
                                 'finalize':True}
                    self.assertEqual(runner.submit_file(self.job,stage,payload=payload)['status'],'ACCEPTED')
                    seen.add(stage)
                    self.assertLessEqual(len(seen),2,packet.get('feedback'))
                thread.join(2)
            finally:
                release.set()
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(seen),2)
        self.assertEqual(result[0]['publication_status'],'LOCALLY_VERIFIED',result)
        self.assertTrue(result[0]['overview_path'].endswith('overview.json'))
        report=json.loads((self.folder/'report.json').read_bytes())
        self.assertEqual(result[0]['research_state'],'COMPLETE',
                         (report['completion_gaps'],report['rejections'],report['reconciliation']))
        self.assertEqual(set(report['assessments']),{'universe','4h','1h','15m'})
        first = report['requests'][0]['id']
        early = runner._read(self.folder/'checkpoints'/(first+'-accepted.json'))['evidence']
        processed = runner._read(self.folder/'checkpoints'/(first+'.json'))['evidence']
        self.assertEqual(early['assessments'],processed['assessments'])
        self.assertFalse(early['questions'])
        self.assertEqual(processed['questions'][0]['question_id'],f'q-{first[9:]}-1')
        self.assertEqual(report['market_context'][1]['freshness'],'SNAPSHOT_CONTEXT')
        self.assertEqual(report['findings'][0]['rival'],finding('')['rival'])
        self.assertEqual(set(report['external_context']['freshness'].values()),{'DATED'})
        context_id=report['external_context']['evidence_ids'][0]
        self.assertEqual(report['evidence'][context_id]['payload']['asset_relevance'],'Fixture contract sector')
        self.assertIn('HTTP_429',[f['code'] for f in report['scope']['source_faults']])
        self.assertIs(report['trade_authorization'],False)
        control = next(f for f in report['findings'] if f['id']=='control-rotation')
        self.assertEqual(control['scenario']['status'],'CONDITIONAL_SCENARIO')
        self.assertEqual(control['reassess_after_bars'],2)
        self.assertEqual([f['maturity'] for f in report['findings'][:2]],['EARLY','MATURE'])
        self.assertEqual(report['findings'][-1]['id'],'participation-outlier')
        self.assertEqual(report['findings'][-1]['status'],'UNKNOWN')
        if output := os.environ.get('D82_SESSION02B_EXAMPLE'):
            Path(output).write_bytes((self.folder/'report.md').read_bytes())
        packets = list(self.folder.glob('review/*/request.json'))
        context_files = list(self.folder.glob('review/*/evidence.txt'))
        requested_bars = sum(requested for requested, _ in history_sizes)
        returned_bars = sum(returned for _, returned in history_sizes)
        print(f'D82 full offline workflow {time.monotonic()-start_wall:.3f}s, {len(rows)} comparison rows, '
              f'{api.sample_calls} fixture history reads, {requested_bars} requested and {returned_bars} returned bars, '
              f'{(self.folder/"report.json").stat().st_size} evidence bytes, '
              f'{sum(p.stat().st_size for p in packets)} request bytes, '
              f'{sum(p.stat().st_size for p in context_files)} evidence packet bytes, '
              f'{Path(result[0]["overview_path"]).stat().st_size} overview bytes, '
              f'{(self.folder/"observations.csv").stat().st_size} comparison bytes')

    def test_dual_room_revalidation_through_file_worker(self):
        from dataclasses import replace
        from decimal import Decimal as D
        from threading import Thread
        from test_session6a import bars as candles

        api, client, sources, at, _ = synthetic_6b()
        name, tf = 'CONTROLUSDT', '1h'
        end = closed_cutoff(at, tf)
        later = (utc(closed_cutoff(at, '4h')) + timedelta(hours=4, minutes=1)).isoformat()
        now = [at]
        future = {}
        for lane, (high, close) in {'1h':(118,108), '4h':(114,116)}.items():
            points, source = api.samples[name, lane]
            points = list(points)
            points[-24] = replace(points[-24], high=D(high))
            sha = digest(f'{name}:{lane}:corrective'.encode())
            api.samples[name,lane] = (points, {**source, 'source_response_sha256':sha,
                'receipt':source['receipt'] | {'response_sha256':sha}})
            new_end = closed_cutoff(later, lane)
            extra = int((utc(new_end)-utc(points[-1].end)).total_seconds())//WIDTHS[lane]
            appended = candles([(close,close+1,close-1,close)]*extra, name=name, tf=lane,
                               start=points[-1].end_ms//1000)
            sha = digest(f'{name}:{lane}:rolled'.encode())
            future[name,lane] = ([*points,*appended], {**source, 'cutoff':new_end,
                'source_response_sha256':sha, 'receipt':{'response_sha256':sha,'received_at_utc':later}})

        def unavailable(*_):
            raise ProviderError('HTTP_429')

        def unsupported_formula(*_):
            raise ProviderError('MCP_TOOL_ERROR')

        sources.screen_source.screen = unavailable
        client.connect = unavailable
        client.explore = unsupported_formula
        state = self.state('STARTING')
        state['runtime']['absolute_runtime_seconds'] = 3600
        runner._write(self.folder/'state.json',state)
        runner._write(self.folder/'process.json',runner._process_record(os.getppid()))

        def scan(**kwargs):
            return scan_market_research(**(kwargs | {'api':api,'client':client,'sources':sources,
                'mode':'SYNTHETIC','clock':lambda:now[0],'live_specialists':None}))

        status, seen = [], set()
        alternate_questions = []
        refresh_observations = []
        started = time.monotonic()
        with patch('researcher.discovery.scan_market_research',side_effect=scan):
            thread = Thread(target=lambda:status.append(runner.run_file_job(self.job)),daemon=True)
            thread.start()
            while thread.is_alive() and time.monotonic()-started<65:
                state = runner._read(self.folder/'state.json')
                stage = state.get('ai_stage')
                if state['state']!='FILE_REVIEW_READY' or stage in seen:
                    time.sleep(.02)
                    continue
                active = runner.file_status(self.job)
                packet = json.loads(Path(active['evidence_path']).read_bytes())
                if len(seen) == 0:
                    overview = json.loads(Path(active['overview_path']).read_bytes())
                    self.assertTrue(overview['acquisition_complete'], overview['source_faults'])
                    dated = overview['lanes'][tf]['distribution_ref']
                    assessment = [{'scope':lane,'evidence_ids':[row['distribution_ref']],
                                   'interpretation':'Each interval has its own closed observation window.'}
                                  for lane,row in overview['lanes'].items()]
                    assessment.append({'scope':'universe', 'evidence_ids':[dated],
                                       'interpretation':'Visible cases differ by structural stage.'})
                    start = (utc(end)-timedelta(hours=180)).isoformat()
                    inquiries = [question('dual',end,start,operation='METHODS',symbol=name),
                        question('formula',end,start,operation='FORMULA_EVALUATE',symbol=name,
                                 formula={'expression':'unsupported(close)','units':'USDT_PER_BASE','minimum_bars':1}),
                        question('footprint',end,start,operation='SPECIALIST_EVIDENCE',symbol=name,method='M22'),
                        question('depth',end,start,operation='SPECIALIST_POINT',symbol=name,method='M25')]
                    payload = {'assessments':assessment,'investigate':[
                        {k:v for k,v in inquiry.items() if k not in ('id','start','end')
                         or k in ('start','end') and inquiry['operation'] in ('METHODS','SPECIALIST_EVIDENCE')}
                        for inquiry in inquiries]}
                elif len(seen) == 1:
                    answers = [row['question'] for row in packet['feedback'] if 'question' in row]
                    answer, formula, footprint, depth = answers
                    self.assertEqual(formula['reason'],'MCP_TOOL_ERROR')
                    self.assertEqual(footprint['status'],'UNANSWERED')
                    self.assertEqual(depth['status'],'ANSWERED')
                    depth_question = depth['question_id']
                    alternate_questions.extend((formula['question_id'],footprint['question_id']))
                    observations = answer['observations']
                    higher = next(r for r in observations if r['kind']=='STRUCTURAL_ROOM'
                                  and r['observations'].get('obstacle_scope')=='HIGHER_TIMEFRAME'
                                  and r['observations']['direction']=='BULLISH')
                    local = next(r for r in observations if r['kind']=='STRUCTURAL_ROOM'
                                 and r['observations'].get('obstacle_scope')=='LOCAL'
                                 and r['observations']['candidate_ref']==higher['observations']['candidate_ref'])
                    scale = next(r for r in observations if r['kind']=='HISTORY_CALCULATION'
                                 and r['qualification']=='QUALIFIED')
                    book = next(row['ref'] for row in depth['observations'] if row['qualification']=='QUALIFIED')
                    initial = finding(scale['ref'],id='control-dual-room',symbol=name, direction='BULLISH',
                        support=[scale['ref'],book],
                        structure='Local price already reached the nearby structure while the higher barrier remains.',
                        rival='The early response may stall inside the local formation.',
                        room_evidence_id=local['ref'],higher_room_evidence_id=higher['ref'])
                    followup = question('alternate',end,(utc(end)-timedelta(hours=8)).isoformat(),
                                        operation='CLOSED_HISTORY',symbol=name)
                    payload = {'findings':[initial],'investigate':[{k:v for k,v in followup.items() if k!='id'}],
                               'dispositions':[{'question_id':answer['question_id'],'resolution':'ANSWERED_INCONCLUSIVE',
                                   'reason':'The rooms establish separate barriers. Close chronology is still needed.',
                                   'evidence_ids':[scale['ref']]}],
                               'context':[{'text':'The initial lane overview gives dated context.',
                                           'evidence_ids':[dated],'historical':[dated]}]}
                elif len(seen) == 2:
                    answer = next(row['question'] for row in packet['feedback'] if 'question' in row)
                    alternate = next(row['ref'] for row in answer['observations']
                                     if row['kind']=='HISTORY_CALCULATION' and row['qualification']=='QUALIFIED')
                    api.samples.update(future)
                    api.prices[name] = D(108)
                    api.at = now[0] = later
                    payload = {'finalize':True,'dispositions':[
                        {'question_id':key,'resolution':'RESOLVED_BY_ALTERNATE',
                         'reason':'Closed price tests the rotation premise. Executed-flow uncertainty remains.',
                         'evidence_ids':[alternate]} for key in alternate_questions] + [
                        {'question_id':answer['question_id'],'resolution':'ANSWERED_INCONCLUSIVE',
                         'reason':'Close chronology cannot distinguish aggressor participation from repricing.',
                         'evidence_ids':[alternate]}]}
                else:
                    refresh_observations.extend(obs for row in packet['feedback'] if 'refresh' in row
                                                for obs in row['refresh']['observations'])
                    summary = next(r for r in refresh_observations if r['kind']=='HISTORY_CALCULATION'
                                   and r['observations'].get('room_rechecks'))
                    updated = [r for r in refresh_observations if r['kind']=='STRUCTURAL_ROOM']
                    replacement = next((r for r in updated
                        if r['observations'].get('obstacle_scope')=='LOCAL'),None)
                    refreshed_depth = next(row['ref'] for row in refresh_observations
                        if row['observations'].get('measurement')=='DISPLAYED_DEPTH')
                    payload = {'findings':[finding(summary['ref'],id='control-dual-room',symbol=name,
                        support=[summary['ref'],refreshed_depth], direction='BULLISH', structure='The local close advanced while the original higher obstacle was crossed.',
                        rival='The advance may be mature until price establishes a new defended structure.',
                        prospective_view='Reassess after the next completed local candle.',
                        reassess_after_bars=1,room_evidence_id=replacement['ref'] if replacement else None)],
                        'dispositions':[{'question_id':depth_question,'resolution':'RESOLVED_BY_ALTERNATE',
                            'reason':'The new displayed book replaces the earlier point for current friction.',
                            'evidence_ids':[refreshed_depth]}],
                        'finalize':True,'finalization_reason':'The revised case uses the refreshed structural evidence.'}
                accepted = runner.submit_file(self.job,stage,payload=payload)
                self.assertEqual(accepted['status'],'ACCEPTED',accepted)
                seen.add(stage)
                self.assertLessEqual(len(seen),4,packet.get('feedback'))
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(seen),4,status)
        self.assertEqual(status[0]['publication_status'],'LOCALLY_VERIFIED',status)
        report = json.loads((self.folder/'report.json').read_bytes())
        self.assertEqual(report['state'],'COMPLETE',(report['completion_gaps'],report['rejections']))
        self.assertFalse(report['rejections'])
        self.assertTrue(any(check['status']=='CONSUMED'
                            for row in refresh_observations for check in row['observations'].get('room_rechecks',())))
        self.assertEqual(report['findings'][0]['freshness'],'CURRENT')
        self.assertEqual(len(report['questions']),5)
        self.assertEqual({row['resolution'] for row in report['question_dispositions'].values()},
                         {'ANSWERED_INCONCLUSIVE','RESOLVED_BY_ALTERNATE'})
        self.assertIs(report['trade_authorization'],False)
        if target := os.environ.get('D82_SESSION02B_DUAL_EXAMPLE'):
            Path(target).write_bytes((self.folder/'report.md').read_bytes())
        print(f'D82 dual room worker {time.monotonic()-started:.3f}s, {api.sample_calls} fixture history reads, '
              f'{(self.folder/"report.json").stat().st_size} evidence bytes, '
              f'{sum(p.stat().st_size for p in self.folder.glob("review/*/evidence.txt"))} evidence packet bytes')

    @unittest.skipUnless(os.environ.get('D82_RETAINED_LATEST'),'needs retained incident files')
    def test_latest_incident_original_bindings_and_equivalent_methods(self):
        import csv
        from dataclasses import replace
        import shutil
        from researcher.replay import ReplayAPI
        from researcher.research_loop import bind_research_payload

        original=Path(os.environ['D82_RETAINED_LATEST'])
        report=json.loads((original/'report.json').read_bytes())
        self.job,self.commit=original.name,report['commit']
        self.folder=runner._job(self.job)
        self.folder.mkdir(parents=True)
        for item in ('report.md','report.json'):
            shutil.copyfile(original/item,self.folder/item)
        self.assertEqual(digest((self.folder/'report.md').read_bytes()),report['delivery_artifact']['sha256'])
        runner._write(self.folder/'state.json',self.state('FAILED'))
        runner._write_completion_checkpoint(self.folder,self.job,self.commit,'FAILED',publication_receipt=True)
        exact=runner.file_status(self.job)
        self.assertEqual(exact['research_state'],'FAILED')
        self.assertEqual(exact['revision'],report['revision'])
        self.assertEqual(exact['publication_status'],'LOCALLY_VERIFIED')

        accepted=list(original.glob('review/*/accepted.json'))
        self.assertEqual(len(accepted),4)
        questions=[]
        overview=json.loads((original/'overview.json').read_bytes())
        with (original/'observations.csv').open(encoding='utf8',newline='') as file:
            self.assertEqual(len(list(csv.DictReader(file))),1560)
        self.assertTrue(overview['acquisition_complete'])
        for path in accepted:
            record=json.loads(path.read_bytes())
            request_path=path.with_name('request.json')
            self.assertEqual(digest(request_path.read_bytes()),record['request_sha256'])
            self.assertEqual(digest(path.with_name('evidence.txt').read_bytes()),record['evidence_sha256'])
            self.assertEqual(digest(record['reply'].encode()),record['reply_sha256'])
            request=json.loads(request_path.read_bytes())
            bound=bind_research_payload(json.loads(record['reply']),request)
            questions.extend(bound.get('investigate',()))
        self.assertEqual(len(questions),9)

        base,client,sources,_,_=synthetic_6b()
        at=report['as_of']
        names={q['symbol'] for q in questions}
        members = [replace(m,captured_at_utc=at) for m in base.instruments]
        members.extend(replace(members[2],native_symbol=n) for n in sorted(names))
        api=ReplayAPI(at=at,mode='SYNTHETIC',instruments=members,samples={},
                      inventory_hash='EQUIVALENT_RETAINED_WINDOW_FIXTURE')
        sources.screen_source.api=api
        def rate_limited(*_):
            raise ProviderError('HTTP_429')
        sources.screen_source.screen=rate_limited

        def klines(instrument, *, timeframe, cutoff, bars=300):
            n=instrument.native_symbol
            template='BTCUSDT' if n=='BTCUSDT' else 'ETHUSDT' if n=='ETHUSDT' else 'CONTROLUSDT'
            values=base.samples[template,timeframe][0][-bars:]
            shift=utc(cutoff)-utc(values[-1].end)
            rows=[replace(bar,native_symbol=n,open_ms=bar.open_ms+int(shift.total_seconds()*1000),
                          received_at=(utc(bar.received_at)+shift).isoformat(),
                          available_at=(utc(bar.available_at)+shift).isoformat()) for bar in values]
            sha=digest(f'{n}:{timeframe}:{cutoff}:synthetic'.encode())
            return rows,{'native_symbol':n,'timeframe':timeframe,'cutoff':cutoff,
                         'source_response_sha256':sha,'receipt':{'response_sha256':sha,'received_at_utc':at}}

        api.klines=klines
        replies=[]
        def model(request, _):
            replies.append(request)
            return reply(request,investigate=questions) if len(replies)==1 else reply(request,finalize=True)
        scanned=scan_market_research(api=api, client=client, sources=sources, clock=lambda:at,
            mode='SYNTHETIC', ledger_path=':memory:', job_id='offline-retained-incident',
            runtime_remaining=lambda:600, research_exchange=model)
        result=scanned['market_research']
        self.assertEqual(len(result['questions']),9,result.get('failure_diagnostic'))
        self.assertTrue(all(q['status']=='ANSWERED' and q['presented_ids'] for q in result['questions']),
                        [(q['scope'],q.get('reason')) for q in result['questions']])
        self.assertEqual(result['state'],'INCOMPLETE')
        self.assertTrue(result['scope']['acquisition_complete'])
        print('D82 incident: four original accepted bindings, nine equivalent METHODS answers, '
              'original failed Markdown and evidence sealed and discovered on copies')


class BasisWorkload(unittest.TestCase):
    def test_ordinary_allowance_defaults_to_free_policy_and_override_is_validated(self):
        from researcher import settings
        with TemporaryDirectory() as name, patch.object(settings,'ROOT',Path(name)), patch.dict(os.environ,{}):
            os.environ.pop('OPENBOT_D82_BASIS_HTTP_LIMIT', None)
            self.assertIsNone(settings.ordinary_basis_limit())
            self.assertEqual(settings.ordinary_basis_limit(default=settings.BASIS_FREE_DAILY_CALLS),10_000)
            work = Path(name)/'work'
            work.mkdir()
            (work/'d82-basis-http-limit').write_text('1000\n',encoding='ascii')
            self.assertEqual(settings.ordinary_basis_limit(), 1000)
            os.environ['OPENBOT_D82_BASIS_HTTP_LIMIT'] = '500'
            self.assertEqual(settings.ordinary_basis_limit(), 500)
            os.environ['OPENBOT_D82_BASIS_HTTP_LIMIT'] = '12000'
            self.assertEqual(settings.ordinary_basis_limit(), 12000)
            for invalid in ('0', '-1', '1.5'):
                os.environ['OPENBOT_D82_BASIS_HTTP_LIMIT'] = invalid
                with self.assertRaisesRegex(ContractError,'BASIS_HTTP_ALLOWANCE_INVALID'):
                    settings.ordinary_basis_limit()

    def test_anonymous_budget_counts_physical_attempts_without_using_saved_key(self):
        seen=[]
        class Unavailable:
            def open(self, request, timeout):
                seen.append(request.full_url)
                raise OSError('offline fixture')
        with patch.dict(os.environ,{'OPENBOT_BASIS_TOKEN':'dummy-key'}):
            transport = PublicHTTP(max_requests=2,opener=Unavailable(),basis_anonymous=True)
            for counter in range(2):
                with self.assertRaisesRegex(ProviderError,'NETWORK_OR_TLS_FAILURE'):
                    transport.request('basis',payload={'jsonrpc':'2.0','method':'tools/list','id':counter})
            with self.assertRaisesRegex(ProviderError,'REQUEST_BUDGET_EXHAUSTED'):
                transport.request('basis',payload={'jsonrpc':'2.0','method':'tools/list','id':3})
        self.assertEqual(seen,[ENDPOINTS['basis']]*2)
