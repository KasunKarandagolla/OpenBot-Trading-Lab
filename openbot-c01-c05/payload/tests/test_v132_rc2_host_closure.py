"""Offline regression probes for the rc1 Windows host report; no private fixture required."""
import json
import os
import sqlite3
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import basis_specialist as bs
from c03_evidence import ResultStore
from c03_research import Research
from c05_store import Store
from contextlib import closing


class _Response:
    def __init__(self, result, ident, sid=None):
        self.headers = {'Mcp-Session-Id': sid} if sid else {}
        self.raw = json.dumps({'jsonrpc': '2.0', 'id': ident, 'result': result}).encode()
    def read(self, n): return self.raw[:n]
    def __enter__(self): return self
    def __exit__(self, *exc): return False


class _Opener:
    def __init__(self):
        self.calls = 0
        self.faults = []
    def open(self, req, timeout):
        v = json.loads(req.data)
        method, name, ident = v['method'], v['params'].get('name'), v.get('id')
        if method == 'initialize': return _Response({'protocolVersion': bs.PROTOCOL}, ident, 'mock-session')
        if method == 'notifications/initialized': return _Response({}, ident)
        if method == 'tools/list':
            return _Response({'tools': [
                {'name': name, 'annotations': {'readOnlyHint': True}, 'inputSchema':
                 {'properties': {'symbol': {}, 'exchange': {}, 'market': {}}} if name != 'market_dominance' else {'properties': {}}}
                for name in ('market_dominance','orderbook_read','orderflow_read')]}, ident)
        if name == 'live_connect':
            return _Response({'isError': True, 'content': [{'text': 'Live MCP is not on in Basis.'}]}, ident)
        self.calls += 1
        if self.faults: raise self.faults.pop(0)
        return _Response({'structuredContent': {'sequence': self.calls}}, ident)


class TransportClosure(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        self.clock = [1797530000.]
        self.op = _Opener()
        env = patch.dict(os.environ, {'BASIS_API_KEY':'offline-test-only'})
        env.start()
        self.addCleanup(env.stop)
        self.r = bs.BasisRoute(self.root,'offline',{}, self.op, clock=lambda: self.clock[0])
    def test_identical_fresh_calls_and_accounting(self):
        for n in (1,2):
            self.assertEqual(self.r.call('market_dominance',{})['items'][0]['sequence'], n)
            self.assertFalse(self.r.last_response_reused)
        self.assertEqual(bs.read(self.r.daily)['analytical_attempts'],2)
    def test_explicit_reuse_preserves_receipt_and_expiry(self):
        a = self.r.call('market_dominance',{},reuse_exact=True)
        stamp = self.r.last_response_retrieved_ms
        self.clock[0] += 1
        self.assertEqual(self.r.call('market_dominance',{},reuse_exact=True),a)
        self.assertTrue(self.r.last_response_reused)
        self.assertEqual(self.r.last_response_retrieved_ms,stamp)
        self.clock[0] += 2
        self.assertNotEqual(self.r.call('market_dominance',{},reuse_exact=True),a)
        self.assertEqual(self.op.calls,2)
        self.assertEqual(bs.read(self.r.daily)['cache_hits'],1)
    def test_fresh_failure_invalidates_prior_success(self):
        self.r.call('market_dominance',{},reuse_exact=True)
        self.op.faults.append(urllib.error.HTTPError(bs.ENDPOINT,503,'offline',{},None))
        with self.assertRaisesRegex(RuntimeError,'HTTP_503'): self.r.call('market_dominance',{})
        self.assertIsNone(self.r.last_response_retrieved_ms)
        self.assertEqual(self.r.call('market_dominance',{},reuse_exact=True)['items'][0]['sequence'],3)
    def test_lightweight_probe_persistent_failure_stops_route(self):
        for fault in (urllib.error.URLError(ConnectionResetError('one')),urllib.error.URLError(ConnectionResetError('two'))):
            self.op.faults.append(fault)
            with self.assertRaisesRegex(RuntimeError,'BASIS_TRANSPORT_FAILURE'): self.r.call('market_dominance',{})
            if self.op.calls == 1:self.assertFalse((self.r.run/'stopped.json').exists())
        with self.assertRaisesRegex(RuntimeError,'BASIS_ROUTE_STOPPED'): self.r.call('market_dominance',{})
    def test_footprint_failure_does_not_poison_book(self):
        args = dict(symbol='BTCUSDT',exchange='binance',market='futures')
        for _ in range(2):
            self.op.faults.append(TimeoutError('read timed out'))
            with self.assertRaisesRegex(RuntimeError,'BASIS_OPERATION_TIMEOUT'):self.r.call('orderflow_read',args)
        self.assertFalse((self.r.run/'stopped.json').exists())
        self.assertFalse(self.r.call('orderbook_read',args)['isError'])


class EvidenceReceiptClosure(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name)
        self.r = r = Research.__new__(Research)
        r.root=root/'results_root';r.root.mkdir()
        r.store=ResultStore(r.root/'results');r.run_id='fixture';r.cutoff=1797530000000;r.position_manifest_sha=None
        r.evidence=Mock();r.evidence.manifest_sha='fixture_sha';r.evidence.mode='live_closed';r.evidence.receipt_info=None;r.evidence.obj={'source':'fixture'}
        r.config={'basis_enabled':True,'basis_qualified_tools':['orderflow_read','market_dominance'],'basis_private_root':str(root/'private')}
        self.now=1797530400000
        clock=patch('c03_research.time.time',return_value=self.now/1000);clock.start();self.addCleanup(clock.stop)
        self.route=Mock()
        r._basis_route=Mock(return_value=self.route)
    def test_mock_without_metadata_serializes_normal_response(self):
        self.route.call.return_value={'isError':False,'items':[{'btcDominancePct':58.1}]}
        _,h,status,reused=self.r._basis_raw('market_dominance',{})
        pv=self.r.store.load(h)['provenance']
        self.assertEqual(status,'evaluated');self.assertFalse(reused);self.assertEqual(pv['retrieved_ms'],self.now)
        json.dumps(pv,allow_nan=False)
    def test_mock_complete_historical_ladder_cache(self):
        end=self.now-60000;start=end-60000
        def iso(ms):return datetime.fromtimestamp(ms/1000,timezone.utc).isoformat()
        self.route.call.return_value={'isError':False,'items':[dict(evidenceType='executed_trades',symbol='BTCUSDT',market='futures',exchange='binance',units={'volume':'base asset'},dataAvailable=True,coverageComplete=True,capped=False,aggregateRows=10,requestedMinutes=1,**{'from':iso(start),'to':iso(end-1)},bucketSize=10,levelsTotal=1,levelsShown=1,footprint=[dict(price=100,buy=2,sell=1)],buyVolume=2,sellVolume=1)]}
        args=dict(symbol='BTCUSDT',endTime=end)
        window=('BTCUSDT','futures',start,end,10)
        _,h,status,reused=self.r._basis_raw('orderflow_read',args,window)
        self.assertEqual(status,'provider_complete_unreconciled');self.assertFalse(reused)
        _,h,status,reused=self.r._basis_raw('orderflow_read',args,window)
        self.assertTrue(reused);self.assertEqual(self.route.call.call_count,1)
        self.assertEqual(self.r.store.load(h)['provenance']['retrieved_ms'],self.now)
    def test_explicit_reused_stamp_never_restamped(self):
        self.route.call.return_value={'isError':False,'items':[{'btcDominancePct':58.1}]}
        self.route.last_response_reused=True
        self.route.last_response_retrieved_ms=self.now-123
        _,h,status,reused=self.r._basis_raw('market_dominance',{})
        self.assertTrue(reused);self.assertEqual(self.r.store.load(h)['provenance']['retrieved_ms'],self.now-123)
        self.route.last_response_retrieved_ms=Mock()
        value,_,status,reused=self.r._basis_raw('market_dominance',{})
        self.assertEqual(status,'unavailable');self.assertFalse(reused);self.assertEqual(value['reason'],'BASIS_REUSED_RECEIPT_INVALID')


class SQLiteClosure(unittest.TestCase):
    def test_backup_target_closed_on_success(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);connections=[]
            original=sqlite3.connect
            class TrackingConnection(sqlite3.Connection):
                def close(self):
                    self.closed_explicitly=True
                    super().close()
            def connect(*a,**kw):
                c=original(*a,**kw,factory=TrackingConnection)
                connections.append(c)
                return c
            with Store(root/'c05_replay.sqlite') as store:
                with patch('c05_store.sqlite3.connect',side_effect=connect):
                    store.backup(root/'backup.sqlite')
                self.assertTrue(connections[0].closed_explicitly)
                with self.assertRaises(sqlite3.ProgrammingError):connections[0].execute('SELECT 1')
                # This operation is particularly relevant on Windows; connection remains referenced.
                (root/'backup.sqlite').unlink()

if __name__=='__main__':unittest.main()
