"""Compact transport security regressions; all provider records are fixtures."""
import copy
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from researcher import openbot_runner as runner
from researcher.agent_review import _material
from researcher.contracts import ContractError, digest, encode, utc
from researcher.native_app import observe_handoff, prepare
from researcher.native_handoff import COMPACT_PAGES, COMPACT_SUBMISSION_POLICY
from researcher.native_runtime import collect
import test_native_dispatch_confirmation as historical


class CompactNative(unittest.TestCase):
    def setUp(self):
        self.h = historical.ConfirmedDispatch()
        self.h.setUp()
        self.addCleanup(self.h.doCleanups)
        h = self.h
        h.pin_request()
        request = h.request
        request['input_transport'] = COMPACT_PAGES
        request['dispatch_reservation_policy'] = COMPACT_SUBMISSION_POLICY
        request['evidence'] = [{'id':'SYN-ROW','native_symbol':'SYNTHETICUSDT','methods':['M05'],
            'citations':{'SYN-E1':'A synthetic boundary was crossed and reclaimed.'}}]
        h.material = request['material_sha256'] = digest(encode(_material(request)).encode())
        h.lease = h.directory/(h.material+'.dispatch.json')
        (h.directory/(h.material+'.request.json')).write_text(encode(request),encoding='utf-8')
        prepare(h.directory,h.material,h.j.private,verified_identity=h.f.identity,as_of=h.clock())
        runner._transition(h.folder,'REVIEW_READY',review_transport=COMPACT_PAGES,material_sha256=h.material,
            request_prepared_at_utc=h.clock(),request_expires_monotonic=600,submission_expires_monotonic=600)

    def issue(self):
        h=self.h
        frame=runner.status(h.job)
        self.assertEqual(frame['begin_frame'],'OPENBOT_COMPACT_DISPATCH_V1')
        self.assertEqual(frame['end_frame'],'END_OPENBOT_COMPACT_DISPATCH_V1')
        self.assertTrue(frame['submission_permitted'])
        self.assertLessEqual(len((encode(frame,compact=True)+'\n').encode()),4096)
        second=runner.status(h.job)
        self.assertFalse(second['submission_permitted'])
        self.assertNotIn('start_task_arguments',second)
        return frame['start_task_arguments'],second['dispatch_receipt']

    def completed(self):
        h=self.h
        args,ticket=self.issue()
        self.assertTrue(h.app.dispatch_once(args,h.job,ticket))
        h.sleep(2)
        h.app.complete_due()
        return args,ticket

    def read(self):
        h=self.h
        return collect(h.request,h.f.config,as_of=h.clock(),directory=h.directory)

    def test_compact_exact_task_and_pages_are_bound(self):
        self.completed()
        raw,audit=self.read()
        self.assertGreater(audit['verified_evidence_pages'],1)
        self.assertEqual(audit['parent_delivery'],'EXACT_TASK_ARGUMENTS_IN_PROVIDER_RECORD')
        self.assertEqual(audit['reply_sha256'],digest(raw.encode()))
        self.assertEqual(audit['reply_validation_status'],'PENDING_AI_ANALYTICAL_VALIDATION')
        self.assertEqual(audit['unauthorized_tool_operations'],0)

    def test_no_publication_countdown_but_request_expiry_remains(self):
        self.h.sleep(181)
        self.issue()
        self.h.sleep(420)
        with self.assertRaises(ContractError):
            runner.review_page(self.h.job,self.h.material,None,1)

    def test_identity_check_cannot_publish_after_request_expiry(self):
        with patch('researcher.openbot_runner.assert_parent',side_effect=lambda *a,**k:self.h.sleep(601)):
            with self.assertRaises(ContractError): runner.status(self.h.job)
        self.assertFalse(self.h.lease.exists())

    def test_internal_start_status_does_not_consume_dispatch(self):
        status=runner.status(self.h.job,_allow_compact_dispatch=False)
        self.assertNotIn('start_task_arguments',status)
        self.assertFalse(self.h.lease.exists())
        self.issue()

    def test_uncertain_or_duplicate_submission_never_reissues_permission(self):
        h=self.h
        args,ticket=self.issue()
        wrapper={'name':'openbot.start_task','arguments':args}
        h.f.parent.append(h.f.record(h.seconds,'response_item',{'type':'function_call',
            'name':'tool_call','namespace':'openbot','call_id':'FIRST_CALL','arguments':json.dumps(wrapper)}))
        h.app.write('PARENT',h.f.parent)
        observation=observe_handoff(h.f.config,identity=h.f.identity,directory=h.directory,material=h.material,as_of=h.clock())
        self.assertEqual(observation['submission_state'],'ATTEMPTED')
        self.assertNotIn('start_task_arguments',runner.status(h.job))
        h.f.parent.append(h.f.record(h.seconds,'response_item',{'type':'function_call',
            'name':'tool_call','namespace':'openbot','call_id':'ANOTHER_CALL','arguments':json.dumps(wrapper)}))
        h.app.write('PARENT',h.f.parent)
        with self.assertRaises(ContractError):
            observe_handoff(h.f.config,identity=h.f.identity,directory=h.directory,material=h.material,as_of=h.clock())
        self.assertNotIn('start_task_arguments',runner.status(h.job))

    def test_concurrent_polls_issue_only_one_permission(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:runner.status(self.h.job),range(4)))
        self.assertEqual(sum(r.get('submission_permitted') is True for r in results),1)
        self.assertEqual(sum('start_task_arguments' in r for r in results),1)

    def test_wrong_acknowledged_task_cannot_bind_child(self):
        self.completed()
        h=self.h
        for row in h.f.parent:
            item=row['payload'].get('item',{})
            if item.get('tool')=='tool_call' and item.get('success') is True:
                item['content_items'][0]['text']=json.dumps({'taskId':'WRONG_TASK','title':next(iter(h.app.submitted))})
        h.app.write('PARENT',h.f.parent)
        with self.assertRaises(ContractError): self.read()

    def test_missing_duplicate_reordered_modified_and_unapproved_pages_fail(self):
        self.completed()
        path=self.h.f.root/'sessions/REVIEW_1.jsonl'
        original=[json.loads(line) for line in path.read_text().splitlines()]
        calls=[i for i,r in enumerate(original) if r['type']=='response_item' and r['payload'].get('name')=='exec_command']
        outputs=[i for i,r in enumerate(original) if r['type']=='response_item' and r['payload'].get('type')=='function_call_output']
        self.assertGreaterEqual(len(calls),2)
        variants={}
        rows=copy.deepcopy(original); rows.pop(outputs[0]); variants['missing']=rows
        rows=copy.deepcopy(original); rows.insert(calls[0]+1,copy.deepcopy(rows[calls[0]])); variants['duplicate']=rows
        rows=copy.deepcopy(original); rows[calls[0]],rows[calls[1]]=rows[calls[1]],rows[calls[0]]; variants['reordered']=rows
        rows=copy.deepcopy(original); rows[outputs[0]]['payload']['output']+='tampered'; variants['modified']=rows
        rows=copy.deepcopy(original); rows.insert(calls[0],{'timestamp':rows[calls[0]]['timestamp'],'type':'response_item',
            'payload':{'type':'function_call','name':'unexpected_tool','call_id':'OTHER','arguments':'{}'}}); variants['unauthorized']=rows
        for label,rows in variants.items():
            with self.subTest(label=label):
                self.h.app.write('REVIEW_1',rows)
                with self.assertRaises(ContractError): self.read()

    def test_code_mode_timestamp_tolerance_preserves_native_receipt_checks(self):
        self.completed()
        path = self.h.f.root/'sessions/REVIEW_1.jsonl'
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0]['payload']['cli_version'] = '0.172.0'
        metadata = 'internal_chat_message_metadata_passthrough'
        calls, outputs, commands = [], [], []
        for index, row in enumerate(rows):
            payload = row['payload']
            stamp = utc(row['timestamp']).timestamp()
            if payload.get('type') == 'function_call' and payload.get('name') == 'exec_command':
                call = payload['call_id']
                flags = json.loads(payload['arguments'])
                command = json.dumps(flags['cmd'])
                skew = 1.723352 if len(calls) == 1 else 0
                row['payload'] = {'type': 'custom_tool_call', 'id': 'request-'+call, 'call_id': call,
                    'name': 'exec', 'status': 'completed',
                    'input': f'const r = await tools.exec_command({{cmd:{command},login:false,'
                             'max_output_tokens:16000,yield_time_ms:30000}); text(r.output);',
                    metadata: {'turn_id': 'TURN_1', 'create_time': stamp+skew}}
                calls.append(index)
            elif payload.get('type') == 'function_call_output':
                call = payload['call_id']
                page = payload['output'].split('\nOutput:\n', 1)[1]
                row['payload'] = {'type': 'custom_tool_call_output', 'id': 'result-'+call,
                    'call_id': call, metadata: {'turn_id': 'TURN_1', 'create_time': stamp},
                    'output': [{'type': 'input_text', 'text': 'Script completed\nWall time 0.01 seconds\nOutput:\n'},
                               {'type': 'input_text', 'text': page}]}
                outputs.append(index)
            elif payload.get('item', {}).get('type') == 'CommandExecution':
                payload['item']['source'] = 'unified_exec_startup'
                payload.update(started_at_ms=round(stamp*1000), completed_at_ms=round(stamp*1000))
                commands.append(index)

        self.h.app.write('REVIEW_1', rows)
        raw, audit = self.read()
        self.assertEqual(audit['verified_evidence_pages'], len(calls))
        self.assertEqual(audit['verified_model_requests'], len(calls)+1)
        self.assertEqual(audit['reply_sha256'], digest(raw.encode()))

        def set_created(record, index, value):
            record[index]['payload'][metadata]['create_time'] = value

        index = calls[1]
        original_time = utc(rows[index]['timestamp']).timestamp()
        edge = copy.deepcopy(rows)
        set_created(edge, index, original_time+2)
        self.h.app.write('REVIEW_1', edge)
        self.assertEqual(self.read()[1]['verified_evidence_pages'], len(calls))

        diagnostic = 'NATIVE_CODE_MODE_TIMESTAMP_INCONSISTENT'
        unauthorized = 'NATIVE_UNAUTHORIZED_TOOL'
        variants = [
            ('past-version', lambda r: r[0]['payload'].update(cli_version='0.169.0'), diagnostic),
            ('unknown-version', lambda r: r[0]['payload'].update(cli_version='0.172.1'), diagnostic),
            ('beyond-tolerance', lambda r: set_created(r, index, original_time+2.001), diagnostic),
            ('bad-type', lambda r: set_created(r, index, str(original_time)), diagnostic),
            ('boolean-time', lambda r: set_created(r, index, True), diagnostic),
            ('zero-time', lambda r: set_created(r, index, 0), diagnostic),
            ('nonfinite-time', lambda r: set_created(r, index, float('inf')), diagnostic),
            ('missing-time', lambda r: r[index]['payload'][metadata].pop('create_time'), diagnostic),
            ('output-time', lambda r: set_created(r, outputs[1], original_time+0.01), diagnostic),
            ('wrong-turn', lambda r: r[index]['payload'][metadata].update(turn_id='OTHER_TURN'), unauthorized),
            ('duplicate-call', lambda r: r[index]['payload'].update(call_id=r[calls[0]]['payload']['call_id']),
             unauthorized),
            ('wrong-output-call', lambda r: r[outputs[1]]['payload'].update(call_id='OTHER_CALL'), unauthorized),
            ('command-before-call', lambda r: r[commands[1]]['payload'].update(
                started_at_ms=round(original_time*1000)-1), unauthorized),
            ('reversed-records', lambda r: r.insert(index, r.pop(commands[1])), unauthorized),
        ]
        for label, mutation, reason in variants:
            with self.subTest(label=label):
                changed = copy.deepcopy(rows)
                mutation(changed)
                self.h.app.write('REVIEW_1', changed)
                with self.assertRaisesRegex(ContractError, reason) as caught:
                    self.read()
                if reason == diagnostic:
                    from researcher.native_app import failure
                    self.assertEqual(failure(caught.exception, 'RECEIPT_COLLECTION')['diagnostic']['check'],
                                     'CODE_MODE_CREATE_TIME')

        self.h.app.write('REVIEW_1', rows)
        self.h.sleep(601)
        with self.assertRaisesRegex(ContractError, 'NATIVE_REQUEST_STALE'):
            self.read()

    def test_changed_child_model_fails_and_invalid_discovery_citation_is_row_rejected(self):
        self.completed()
        path=self.h.f.root/'sessions/REVIEW_1.jsonl'
        original=[json.loads(line) for line in path.read_text().splitlines()]
        changed=copy.deepcopy(original)
        next(r for r in changed if r['type']=='turn_context')['payload']['model']='different-model'
        self.h.app.write('REVIEW_1',changed)
        with self.assertRaises(ContractError): self.read()
        self.h.app.write('REVIEW_1',original)
        from researcher.ai_core import validate
        raw,_=self.read()
        reply=json.loads(raw); reply['rows'][0]['support']=['NOT-TRANSMITTED']
        checked=validate(reply,self.h.request)
        self.assertEqual(checked['accepted'],0)
        self.assertEqual(checked['rejected_rows'][0]['code'],'AGENT_REPLY_CITATION')

    def test_unsupported_provider_gateway_fails_before_publication(self):
        from researcher.ai_core import research_with_native
        identity={**self.h.f.identity,'provider':'unsupported'}
        research=research_with_native(self.h.directory,audit_config=self.h.j.private,
            identity=identity,clock=self.h.clock)
        result=research.gateway(self.h.request,60)
        self.assertNotIn('receipt',result)
        self.assertEqual(result['collector']['terminal_error']['code'],'NATIVE_PROVIDER_UNSUPPORTED')

    def test_opencode_compact_cannot_fall_back_to_legacy_file_reader(self):
        h=self.h
        request={**h.request,'native_identity':{**h.f.identity,'provider':'opencode'}}
        with patch('researcher.native_runtime.assert_parent'), \
             patch('researcher.native_app.collect') as legacy:
            with self.assertRaisesRegex(ContractError,'NATIVE_PROVIDER_SCHEMA_UNSUPPORTED'):
                collect(request,h.f.config,as_of=h.clock(),directory=h.directory)
        legacy.assert_not_called()
