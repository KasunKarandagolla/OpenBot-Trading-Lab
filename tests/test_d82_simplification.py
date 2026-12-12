"""Focused D82 simplification checks. Retained fixtures are opt-in and read-only."""
import csv
import io
import json
import os
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from researcher import file_transport as transport, openbot_runner as runner
from researcher.contracts import ContractError, digest, encode
from researcher.research_evidence import research_overview
from researcher.research_loop import EvidenceIndex, REQUEST, bind_research_payload, run_research
from researcher.settings import ROOT
from test_d82_research_loop import finding, question


def verified_overview(folder, overview, rows):
    runner._write(folder/'overview.json', overview)
    transport._publish(folder/'observations.csv', rows.encode())
    return {'evidence_revision':overview['evidence_revision'],
            'overview_sha256':transport._file_checksum(folder/'overview.json'),
            'comparison_sha256':transport._file_checksum(folder/'observations.csv')}


@unittest.skipUnless(transport.BOOT_ID, 'requires same-boot file transport')
class BoundSubmission(unittest.TestCase):
    def test_same_draft_binding_explicit_and_deadline(self):
        (ROOT/'work').mkdir(exist_ok=True)
        with TemporaryDirectory(dir=ROOT/'work') as scratch:
            root=Path(scratch)
            ref=verified_overview(root,{'run_id':'fixture','evidence_revision':'frozen','trade_authorization':False},'observations\n')
            for mode in ('explicit','fallback'):
                with self.subTest(mode=mode):
                    stage='RESEARCH_'+('a' if mode=='explicit' else 'b')*32
                    request={'schema_version':REQUEST,'request_id':stage,'stage':stage,'run_id':'fixture',
                             'revision':'frozen','material_sha256':'1'*64,'overview':ref}
                    body=encode(request,compact=True)
                    transport.publish(root/'review',request,body,1 if mode=='fallback' else 30)
                    draft=transport._folder(root/'review',stage)/'draft.json'
                    payload={'request_id':stage,'finalize':True}
                    for bad in (payload | {'request_id':'RESEARCH_'+'c'*32},payload | {'trade_authorization':True}):
                        with self.assertRaisesRegex(ContractError,'RESEARCH_REPLY_BINDING'):
                            transport.submit(root/'review',stage,payload=bad)
                    self.assertFalse(draft.exists())
                    if mode=='explicit':
                        changed=root/'observations.csv'
                        saved=changed.read_bytes()
                        changed.write_bytes(saved+b'changed')
                        with self.assertRaisesRegex(ContractError,'RUNNER_OVERVIEW_INTEGRITY'):
                            transport.submit(root/'review',stage,payload=payload)
                        changed.write_bytes(saved)
                        self.assertEqual(transport.submit(root/'review',stage,payload={'finalize':True})['status'],'ACCEPTED')
                    else:
                        transport._publish(draft,encode(payload).encode())
                    accepted=transport.wait(root/'review',stage,1 if mode=='fallback' else 30,request=request,evidence=body)
                    self.assertEqual(json.loads(accepted),payload)
                    self.assertFalse(bind_research_payload(json.loads(accepted),request)['trade_authorization'])
                    receipt=json.loads((draft.parent/'accepted.json').read_bytes())
                    self.assertEqual(receipt['accepted_by'],'submit' if mode=='explicit' else 'worker_deadline')
                    self.assertEqual(receipt['reply_sha256'],digest(accepted.encode()))


class CompactReferences(unittest.TestCase):
    def test_same_job_reconstruction_and_ambiguous_or_foreign_reference(self):
        from researcher.research_loop import EvidenceReferences, citations

        exact = 'a'*64
        original = EvidenceReferences('job-one')
        ref = original.show(exact)
        reopened = EvidenceReferences('job-one')
        self.assertEqual(reopened.show(exact), ref)
        self.assertEqual(reopened.resolve(ref), exact)
        second_job = EvidenceReferences('job-two')
        self.assertNotEqual(second_job.show(exact), ref)
        with self.assertRaisesRegex(ContractError, 'RESEARCH_CITATION_UNKNOWN'):
            citations([second_job.resolve(ref)], {exact: {}})
        with patch('researcher.research_loop.fact_id', return_value='b'*64):
            collision = original.show(exact)
            other = 'c'*64
            self.assertEqual(original.show(other), other)
            with self.assertRaisesRegex(ContractError, 'RESEARCH_REFERENCE_AMBIGUOUS'):
                original.resolve(collision)
            self.assertEqual(original.resolve(ref), exact)


@unittest.skipUnless(os.environ.get('D82_RETAINED_ORIGINAL') and os.environ.get('D82_RETAINED_REPLAY')
                     and os.environ.get('D82_RETAINED_ADAPTER'),'requires the three retained D82 paths')
class RetainedCases(unittest.TestCase):
    def test_comparison_and_substantive_answer(self):
        # Reuse the frozen diagnostic evidence adapter. Its launch path is never called.
        adapter=runpy.run_path(os.environ['D82_RETAINED_ADAPTER'])['RetainedEvidence']
        original=json.loads((Path(os.environ['D82_RETAINED_ORIGINAL'])/'report.json').read_bytes())
        observed=json.loads((Path(os.environ['D82_RETAINED_REPLAY'])/'report.json').read_bytes())
        index=EvidenceIndex()
        index.items=original['evidence']
        as_of=observed['as_of']
        coverage=original['scope']
        universe=coverage['assessment_obligations']['universe']['id']
        members=set(index.items[universe]['payload']['eligible'])
        retained=adapter(index,members,set(),as_of)
        asked={}
        for row in observed['questions']:
            args={k:row['scope'][k] for k in ('operation','symbol','timeframe','start','end')}
            asked[row['question_id']]=dict(args, id=row['question_id'], question=row['question'],
                changes=row['decision_effects'],essential=row['essential'])
        carried={i:row['payload'] for i,row in observed['evidence'].items() if row['kind']=='EXTERNAL_CONTEXT'}
        requests=[]
        companion={}
        answers=[]

        def save(overview,rows):
            companion.update(overview=overview, comparison=rows)
            return {'evidence_revision':overview['evidence_revision'],
                    'overview_sha256':digest((encode(overview)+'\n').encode()),
                    'comparison_sha256':digest(rows.encode())}

        def scripted(request,remaining):
            requests.append(request)
            self.assertNotIn('market_context',request)
            self.assertNotIn('coverage',request)
            self.assertNotIn('index',request)
            self.assertNotIn('external_context',request)
            lanes=companion['overview']['lanes']
            reader=list(csv.DictReader(io.StringIO(companion['comparison'])))
            observations={(r['symbol'],r['timeframe']):r for r in reader}
            self.assertEqual(len(reader),1560)
            self.assertEqual({r['symbol'] for r in reader},members)
            self.assertEqual(observations['PHAROSUSDT','4h']['close_vs_prior_range'],'ABOVE')
            self.assertEqual(observations['PHAROSUSDT','15m']['close_vs_prior_range'],'INSIDE_OR_AT')
            self.assertEqual(observations['YBUSDT','15m']['close_vs_prior_range'],'ABOVE')
            self.assertEqual(observations['YBUSDT','15m']['temporal_status'],'DATED')
            self.assertEqual(observations['1000SHIBUSDT','1h']['quiet_percentile'],'0.0')
            wide=max((r for r in reader if r['timeframe']=='4h'), key=lambda r:float(r['width16']))
            volume=max((r for r in reader if r['timeframe']=='4h'), key=lambda r:float(r['quote_rvol32']))
            self.assertEqual((wide['symbol'],volume['symbol']),('ZETAUSDT','ATUSDT'))
            if len(requests)==1:
                return bind_research_payload({'request_id':request['request_id'],'investigate':list(asked.values())},request)
            if len(requests)==2:
                answers.extend(n['question'] for n in request['feedback'] if 'question' in n)
                by_id={a['question_id']:a for a in answers}
                answer=by_id['inv-btc-4h-recovery']
                self.assertEqual(answer['observations'][0]['observations']['bars'],159)
                summary=answer['evidence_ids'][0]
                self.assertEqual(str(index.items[summary]['numbers']['close']['value']),'46921.70')
                self.assertEqual(len(index.items[summary]['depends_on']),159)
                for missing in ('inv-atusdt-4h-liquidity','inv-pharos-4h-run'):
                    self.assertEqual(by_id[missing]['reason'],'HISTORICAL_EVIDENCE_UNAVAILABLE')
                    self.assertFalse(by_id[missing]['evidence_ids'])
                btc=observations['BTCUSDT','4h']['evidence_id']
                assessments=[{'scope':tf,'evidence_ids':[v['scope_evidence_id'],v['distribution_evidence_id']],
                              'facts':[{'evidence_id':v['distribution_evidence_id'],'field':'median_quote_rvol32'}],
                              'interpretation':'The median participation reading is {number:0}.'}
                             for tf,v in lanes.items()]
                assessments.append({'scope':'universe','evidence_ids':[universe,lanes['4h']['distribution_evidence_id']],
                                    'interpretation':'The frozen eligible set is covered; the tails differ from ordinary participation.'})
                scenarios={'method':'HISTORICAL_RANGE_SCENARIO','basis':{'evidence_id':summary,'field':'range'},
                           'low_multiple':'0.1','high_multiple':'0.2','horizon_bars':None,
                           'assumptions':'This is an illustrative historical price scale if a defended recovery develops.'}
                old=[finding(observations[n,tf]['evidence_id'],id='historical-'+n,symbol=n,timeframe=tf)
                     for n,tf in [('1000SHIBUSDT','1h'),('YBUSDT','15m')]]
                return bind_research_payload({'request_id':request['request_id'],
                    'findings':[finding(btc,id='btc-recovery',timeframe='4h',support=[btc,summary],
                                        facts=[{'evidence_id':summary,'field':'close'}],scenario=scenarios,
                                        structure='The recovery has competing explanations. The retained close was {number:0}.'),
                                *old],
                    'assessments':assessments,'finalize':True,
                    'context':[{'text':'Compare the historical participation with the benchmark recovery.',
                                'evidence_ids':[lanes['4h']['distribution_evidence_id']]}]}, request)
            self.fail(f"Unexpected follow-up in this scripted case: {request['feedback']}")

        result=run_research(run_id='retained-case-measurement',index=index,members=members,coverage=coverage,
            context=original['market_context_evidence_ids'],clock=lambda:as_of,remaining=lambda:900,
            exchange=scripted,investigate=retained.investigate,refresh=retained.refresh,
            publish_overview=save,rolling_context=('AVAILABLE',carried))
        self.assertEqual(result['completion_gaps'],['UNRESOLVED_QUESTION:inv-pharos-4h-run'])
        self.assertEqual(result['state'],'INCOMPLETE')
        self.assertFalse(result['trade_authorization'])
        self.assertFalse(result['rejections'])
        self.assertEqual(len(result['reconciliation']),2)
        btc=next(r for r in result['findings'] if r['id']=='btc-recovery')
        self.assertEqual(btc['scenario']['status'],'CONDITIONAL_SCENARIO')
        self.assertEqual(btc['room']['status'],'UNKNOWN')
        self.assertIn(answers[0]['evidence_ids'][0],result['evidence_access']['examined'])
        returned_id=answers[0]['evidence_ids'][0]
        self.assertFalse(set(index.items[returned_id]['depends_on']) & set(result['evidence_access']['exposed']))
        self.assertEqual({f['id']:f['freshness'] for f in result['findings']},
                         {'btc-recovery':'CURRENT','historical-1000SHIBUSDT':'DATED_CONTEXT','historical-YBUSDT':'DATED_CONTEXT'})
        print('RETAINED_METRICS '+json.dumps({'exchanges':len(requests),
            'request_bytes':[len((encode(r,compact=True)+'\n').encode()) for r in requests],
            'overview_bytes':len((encode(companion['overview'])+'\n').encode()),
            'comparison_bytes':len(companion['comparison'].encode()),
            'inspection_calls':0,'qualified_comparison_rows':1560,'finding_statuses':{
                r['id']:r['status'] for r in result['findings']},'research_result':result['state']}))


    def test_large_sealed_historical_report_discovery_and_corruption(self):
        src=Path(os.environ['D82_RETAINED_REPLAY'])
        (ROOT/'work').mkdir(exist_ok=True)
        with TemporaryDirectory(dir=ROOT/'work') as scratch,patch.object(runner,'BASE',Path(scratch)):
            job=src.name
            folder=runner._job(job)
            folder.mkdir(parents=True)
            for name in ('report.json','report.md','publication.json','completion.json','state.json'):
                shutil.copyfile(src/name,folder/name)
            self.assertGreater((folder/'report.json').stat().st_size,128*1024*1024)
            status=runner.file_status(job)
            self.assertEqual(status['publication_status'],'LOCALLY_VERIFIED')
            self.assertEqual(status['runtime']['basis'],'TERMINAL')
            self.assertIsNone(status['runtime']['remaining_seconds'])
            self.assertEqual(status['runtime']['elapsed_seconds'],status.get('runtime_elapsed_seconds'))
            if status['runtime']['elapsed_seconds'] is not None:
                self.assertAlmostEqual(status['runtime']['unused_original_allowance_seconds'],
                    max(0,status['runtime']['absolute_runtime_seconds']-status['runtime']['elapsed_seconds']),3)
            self.assertEqual(status['delivery_status'],'NOT_VERIFIED')
            self.assertTrue(status['attachment_path'].endswith('report.md'))
            prior=runner._read(folder/'state.json')
            recovering={**prior,'state':'SCANNING','runtime':{'absolute_runtime_seconds':60,
                'started_monotonic':time.monotonic(),'monotonic_boot_id':transport.BOOT_ID}}
            runner._write(folder/'state.json',recovering)
            repaired=runner._recover_completion_checkpoint(folder,job,recovering)
            self.assertEqual(repaired['state'],'PARTIAL')
            self.assertEqual(repaired['report_recovery'],'VERIFIED_FINAL_REPORT_CHECKPOINT')
            marker=runner._read(folder/'publication.json')
            runner._write(folder/'publication.json',marker | {'revision':'0'*64})
            self.assertEqual(runner.file_status(job)['publication_status'],'NOT_VERIFIED')
            runner._write(folder/'publication.json',marker)
            with (folder/'report.md').open('ab') as stream:
                stream.write(b'corrupted')
            tampered=runner.file_status(job)
            self.assertEqual(tampered['publication_status'],'NOT_VERIFIED')
            self.assertNotIn('attachment_path',tampered)
            shutil.copyfile(src/'report.md',folder/'report.md')
            with (folder/'report.json').open('ab') as stream:
                stream.write(b' ')
            self.assertEqual(runner.file_status(job)['publication_status'],'NOT_VERIFIED')
