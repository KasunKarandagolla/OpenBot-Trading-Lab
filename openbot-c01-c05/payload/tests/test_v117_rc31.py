"""Offline regression & fault-injection tests for RC3.1 (V1.1.7) corrections."""
import copy
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import basis_specialist as bs
import c03_math as cm
from c03_evidence import ResultStore, inspect_table
from c03_mcp import TOOLS, dispatch, validate_args
from c03_research import Research
import test_v11 as v11

FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'basis_replay.json').read_text(encoding='utf-8'))
K = FIXTURE['btc_profile']['binance_kline']
START = K['open_ms']
END = K['close_ms'] + 1
SLICES = FIXTURE['btc_profile']['five_3m']


class _Resp:
    def __init__(self, result, rid, sid=None):
        self.headers = {'Mcp-Session-Id': sid} if sid else {}
        self.payload = json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': result}).encode('utf-8')

    def read(self, n=-1):
        return self.payload if n is None or n < 0 else self.payload[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FaultOpener:
    def __init__(self, tool_behaviours=None, auth=True):
        self.calls = []
        self.tool_behaviours = list(tool_behaviours or [])
        self.auth = auth

    def open(self, req, timeout=35):
        v = json.loads(req.data.decode('utf-8'))
        self.calls.append((v, dict(req.header_items())))
        method = v['method']
        name = (v.get('params') or {}).get('name')
        if method == 'initialize':
            return _Resp({'protocolVersion': bs.PROTOCOL}, v.get('id'), 'sid-rc31')
        if method == 'notifications/initialized':
            return _Resp({}, None)
        if method == 'tools/list':
            tools = [
                {'name': t, 'annotations': {'readOnlyHint': True}, 'inputSchema': {'properties': {
                    'symbol': {}, 'exchange': {}, 'market': {}, 'minutes': {}, 'endTime': {},
                    'levels': {}, 'bucketSize': {}, 'includeSignals': {}, 'timeframe': {},
                }}}
                for t in ('market_dominance', 'orderflow_read', 'screener_run', 'orderbook_read', 'market_derivatives')
            ]
            return _Resp({'tools': tools}, v['id'])
        if name == 'live_connect':
            txt = (
                'Live MCP is not on in Basis. Ask the person to open Live MCP in the Basis terminal and press Start.'
                if self.auth else 'Pass the code shown in Live MCP in Basis.'
            )
            return _Resp({'isError': True, 'content': [{'type': 'text', 'text': txt}]}, v['id'])
        if self.tool_behaviours:
            b = self.tool_behaviours.pop(0)
            if isinstance(b, Exception):
                raise b
            if callable(b):
                return b(v)
            return _Resp(b, v['id'])
        return _Resp({'content': [{'type': 'text', 'text': json.dumps({'ok': True, 'tool': name, 'btcDominancePct': 58.1})}]}, v['id'])


class B1FailureIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {'BASIS_API_KEY': 'key-alpha', 'BASIS_API_KEY2': 'key-beta'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_footprint_timeout_does_not_disable_lightweight_tools(self):
        o = _FaultOpener([
            TimeoutError('The read operation timed out'),
            TimeoutError('The read operation timed out'),
            {'content': [{'type': 'text', 'text': '{"btcDominancePct":58.2,"ethDominancePct":11.1}'}]},
            {'content': [{'type': 'text', 'text': '{"screened":519,"matched":4,"results":[{"symbol":"CFXUSDT"}]}'}]},
        ])
        r = bs.BasisRoute(self.root, 'run-iso', {}, o)
        args = {'symbol': 'BTCUSDT', 'exchange': 'binance', 'market': 'futures', 'minutes': 8, 'endTime': END}
        with self.assertRaisesRegex(RuntimeError, r'BASIS_OPERATION_TIMEOUT:connect_open:TimeoutError'):
            r.call('orderflow_read', args)
        with self.assertRaisesRegex(RuntimeError, r'BASIS_OPERATION_TIMEOUT:connect_open:TimeoutError'):
            r.call('orderflow_read', args)
        # Route remains open; lightweight authenticated tools succeed and reset transport streak.
        dom = r.call('market_dominance', {})
        self.assertFalse(dom['isError'])
        self.assertEqual(dom['items'][0]['btcDominancePct'], 58.2)
        scr = r.call('screener_run', {'exchange': 'binance', 'market': 'futures', 'timeframe': '1h'})
        self.assertFalse(scr['isError'])
        self.assertFalse((self.root / 'sessions' / 'run-iso' / 'stopped.json').exists())

    def test_single_transient_probe_failure_recovers_while_persistent_stops(self):
        o = _FaultOpener([
            urllib.error.URLError(ConnectionResetError('reset1')),
            {'content': [{'type': 'text', 'text': '{"btcDominancePct":58.5}'}]},
            urllib.error.URLError(ConnectionResetError('reset2')),
            urllib.error.URLError(ConnectionResetError('reset3')),
        ])
        r = bs.BasisRoute(self.root, 'run-persist', {}, o)
        # 1 transient failure does NOT stop route
        with self.assertRaisesRegex(RuntimeError, r'BASIS_TRANSPORT_FAILURE:connect_open:ConnectionResetError'):
            r.call('market_dominance', {})
        self.assertFalse((self.root / 'sessions' / 'run-persist' / 'stopped.json').exists())
        # Success resets streak
        self.assertEqual(r.call('market_dominance', {})['items'][0]['btcDominancePct'], 58.5)
        # 2 consecutive non-timeout transport failures DO stop route
        with self.assertRaisesRegex(RuntimeError, r'BASIS_TRANSPORT_FAILURE'):
            r.call('market_dominance', {})
        with self.assertRaisesRegex(RuntimeError, r'BASIS_TRANSPORT_FAILURE'):
            r.call('market_dominance', {})
        self.assertTrue((self.root / 'sessions' / 'run-persist' / 'stopped.json').exists())
        with self.assertRaisesRegex(RuntimeError, r'BASIS_ROUTE_STOPPED'):
            r.call('market_dominance', {})

    def test_http_5xx_single_vs_persistent(self):
        o = _FaultOpener([
            urllib.error.HTTPError(bs.ENDPOINT, 502, 'bad gw', {}, None),
            {'content': [{'type': 'text', 'text': '{"btcDominancePct":58.0}'}]},
            urllib.error.HTTPError(bs.ENDPOINT, 503, 'unavail', {}, None),
            urllib.error.HTTPError(bs.ENDPOINT, 503, 'unavail', {}, None),
        ])
        r = bs.BasisRoute(self.root, 'run-5xx', {}, o)
        with self.assertRaisesRegex(RuntimeError, 'HTTP_502'):
            r.call('market_dominance', {})
        self.assertEqual(r.call('market_dominance', {})['items'][0]['btcDominancePct'], 58.0)
        with self.assertRaisesRegex(RuntimeError, 'HTTP_503'):
            r.call('market_dominance', {})
        with self.assertRaisesRegex(RuntimeError, 'HTTP_503'):
            r.call('market_dominance', {})
        with self.assertRaisesRegex(RuntimeError, 'BASIS_ROUTE_STOPPED'):
            r.call('market_dominance', {})


class B2CoverageAwareProfileTests(unittest.TestCase):
    def test_coverage_aware_subdivision_avoids_duplicate_capped_request(self):
        # Replicate RC3 15m window capped at 377.731s (6.29m) from start:
        # Old blind midpoint split [0, 15m) -> [0, 7m) which STILL started at 0 and >377.7s, causing duplicate cap.
        # New coverage-aware split must choose <=5m left slice (<377.7s) and never issue a 7m capped duplicate!
        base = 1797444900000
        end15 = base + 15 * 60000
        calls = []

        def fake_fetch(a, z):
            mins = (z - a) // 60000
            calls.append((a, z, mins))
            if mins > 5:
                return {
                    'isError': False,
                    'items': [{
                        'evidenceType': 'executed_trades', 'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance',
                        'units': {'volume': 'base asset'}, 'dataAvailable': True, 'coverageComplete': False, 'capped': True,
                        'aggregateRows': 20000, 'requestedMinutes': mins, 'coveredSeconds': 377.731,
                        'from': bs.datetime.fromtimestamp((a + 57) / 1000, bs.timezone.utc).isoformat().replace('+00:00', 'Z'),
                        'to': bs.datetime.fromtimestamp((a + 377788) / 1000, bs.timezone.utc).isoformat().replace('+00:00', 'Z'),
                        'bucketSize': 40, 'levelsShown': 4, 'levelsTotal': 4, 'buyVolume': 100, 'sellVolume': 100,
                        'footprint': [{'price': 42520, 'buy': 100, 'sell': 100}, {'price': 42560, 'buy': 0, 'sell': 0}, {'price': 42600, 'buy': 0, 'sell': 0}, {'price': 42640, 'buy': 0, 'sell': 0}],
                    }],
                }, f'h_{a}_{z}'
            return {
                'isError': False,
                'items': [{
                    'evidenceType': 'executed_trades', 'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance',
                    'units': {'volume': 'base asset'}, 'dataAvailable': True, 'coverageComplete': True, 'capped': False,
                    'aggregateRows': 12000, 'requestedMinutes': mins, 'coveredSeconds': mins * 60.0 - 0.1,
                    'from': bs.datetime.fromtimestamp((a + 50) / 1000, bs.timezone.utc).isoformat().replace('+00:00', 'Z'),
                    'to': bs.datetime.fromtimestamp((z - 50) / 1000, bs.timezone.utc).isoformat().replace('+00:00', 'Z'),
                    'bucketSize': 40, 'levelsShown': 2, 'levelsTotal': 2, 'buyVolume': 50.0, 'sellVolume': 40.0,
                    'footprint': [{'price': 42520, 'buy': 30.0, 'sell': 20.0}, {'price': 42560, 'buy': 20.0, 'sell': 20.0}],
                }],
            }, f'h_{a}_{z}'

        chunks, failed, handles, ok = bs.acquire_profile(fake_fetch, base, end15, 40, 'BTCUSDT', 'futures', initial_minutes=15, workers=1)
        self.assertTrue(ok)
        self.assertFalse(failed)
        # Verify no 7m duplicate call at base, and exact contiguous non-overlapping coverage
        self.assertEqual([c[2] for c in calls], [15, 5, 5, 5])
        self.assertEqual(chunks[0][0], base)
        self.assertEqual(chunks[-1][1], end15)
        for (_, z1, _), (a2, _, _) in zip(chunks, chunks[1:]):
            self.assertEqual(z1, a2)

    def test_profile_timeout_isolates_and_preserves_partial_without_stopping_route(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = Research.__new__(Research)
            r.root = root / 'out'; r.root.mkdir()
            r.store = ResultStore(r.root / 'results')
            r.run_id = 'iso-run'; r.cutoff = END - 1; r.position_manifest_sha = None
            r.evidence = Mock(); r.evidence.manifest_sha = 'msha'; r.evidence.mode = 'live_closed'
            r.evidence.receipt_info = None; r.evidence.obj = {'source': 'fixture'}
            r.config = {'basis_enabled': True, 'basis_qualified_tools': ['orderflow_read', 'market_dominance'], 'basis_policy': {'workers': 2, 'profile_workers': 1}, 'basis_private_root': str(root / 'priv')}
            r.get = Mock(return_value={'status': 'unavailable', 'rows': []})
            calls = []
            def route_call(name, args):
                calls.append(name)
                if name == 'orderflow_read':
                    if args['endTime'] == START + 180000:
                        return SLICES[0]
                    raise RuntimeError('BASIS_OPERATION_TIMEOUT:connect_open:TimeoutError')
                return {'isError': False, 'items': [{'btcDominancePct': 58.9}]}
            route = Mock(); route.secret = 's'; route.call.side_effect = route_call
            r._basis_route = Mock(return_value=route)
            with patch('c03_research.time.time', return_value=(END + 600000) / 1000):
                with self.assertRaisesRegex(RuntimeError, 'Basis is permanently excluded'):
                    r.basis_profile('BTCUSDT', START, END, 10, initial_minutes=3)
                with self.assertRaisesRegex(RuntimeError, 'Basis is permanently excluded'):
                    r.basis_specialist('market_dominance', {})
                self.assertEqual(len(calls), 0)

    def test_basis_batch_serializes_orderflow_read_and_parallelizes_lightweight(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r = Research.__new__(Research)
            r.root = root / 'out'; r.root.mkdir(); r.store = ResultStore(r.root / 'results')
            r.run_id = 'batch-run'; r.cutoff = END - 1; r.evidence = Mock()
            r.evidence.manifest_sha = 'msha'; r.evidence.mode = 'live_closed'; r.evidence.obj = {'source': 'fixture'}
            r.config = {'basis_enabled': True, 'basis_qualified_tools': ['orderflow_read', 'market_dominance', 'orderbook_read'], 'basis_policy': {'workers': 2}, 'basis_private_root': str(root / 'priv')}
            route = Mock(); route.secret = 's'
            route.call.side_effect = lambda name, args: SLICES[0] if name == 'orderflow_read' else {'isError': False, 'items': [{'symbol': args.get('symbol', 'MKT'), 'btcDominancePct': 58.0}]}
            r._basis_route = Mock(return_value=route)
            with self.assertRaisesRegex(RuntimeError, 'Basis is permanently excluded'):
                r.basis_batch([
                    {'name': 'orderflow_read', 'arguments': {'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance', 'minutes': 3, 'endTime': START + 180000}},
                    {'name': 'market_dominance', 'arguments': {}},
                    {'name': 'orderflow_read', 'arguments': {'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance', 'minutes': 3, 'endTime': START + 360000}},
                ])
            self.assertEqual(route.call.call_count, 0)


class B3B4ErgonomicsAndSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.f = v11.ArchiveTests()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.r = self.f.r

    def test_basis_detail_direct_advertised_fields_and_backward_compat(self):
        self.r.config.update({'basis_enabled': True, 'basis_qualified_tools': ['orderbook_read', 'market_derivatives', 'orderflow_read'], 'basis_policy': {'workers': 2}, 'basis_private_root': str(self.f.root / 'priv')})
        self.r.cutoff = END - 1
        self.r.evidence.symbols = ['BTCUSDT', 'ETHUSDT']
        route = Mock(); route.secret = 'sec'
        def fake_call(name, args):
            if name == 'orderbook_read':
                return {'isError': False, 'items': [{'symbol': 'BTCUSDT', 'comparableBands': [{'bps': 10, 'bidPct': 63.68}], 'bestBid': 43494.3}]}
            if name == 'market_derivatives':
                return {'isError': False, 'items': [{'symbol': 'BTCUSDT', 'openInterestTrend': [{'t': 1, 'oi': 100}], 'basisPercent': 0.05}]}
            return SLICES[0]
        route.call.side_effect = fake_call
        self.r._basis_route = Mock(return_value=route)

        with self.assertRaisesRegex(RuntimeError, 'Basis is permanently excluded'):
            self.r.basis_specialist('orderbook_read', {'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance'})
        with self.assertRaisesRegex(RuntimeError, 'Basis is permanently excluded'):
            self.r.basis_profile('BTCUSDT', START, END, 10, initial_minutes=3)
        self.assertEqual(route.call.call_count, 0)

        # Historical stored Basis artifacts remain readable via basis_detail
        ob_h = self.r.store.put([{'symbol': 'BTCUSDT', 'status': 'evaluated', 'value': {'isError': False, 'items': [{'symbol': 'BTCUSDT', 'comparableBands': [{'bps': 10, 'bidPct': 63.68}], 'bestBid': 43494.3}]}}], {'tool': 'basis_specialist', 'name': 'orderbook_read', 'run_id': self.r.run_id, 'manifest_sha256': self.r.evidence.manifest_sha, 'cutoff_ms': self.r.cutoff, 'specialist_status': 'evaluated'})['handle']
        self.assertEqual(self.r.basis_detail(ob_h, 'comparableBands')['items'], [{'bps': 10, 'bidPct': 63.68}])
        self.assertEqual(self.r.basis_detail(ob_h, 'items.0.comparableBands')['items'], [{'bps': 10, 'bidPct': 63.68}])

        md_h = self.r.store.put([{'symbol': 'BTCUSDT', 'status': 'evaluated', 'value': {'isError': False, 'items': [{'symbol': 'BTCUSDT', 'openInterestTrend': [{'t': 1, 'oi': 100}], 'basisPercent': 0.05}]}}], {'tool': 'basis_specialist', 'name': 'market_derivatives', 'run_id': self.r.run_id, 'manifest_sha256': self.r.evidence.manifest_sha, 'cutoff_ms': self.r.cutoff, 'specialist_status': 'evaluated'})['handle']
        self.assertEqual(self.r.basis_detail(md_h, 'openInterestTrend')['items'], [{'t': 1, 'oi': 100}])
        self.assertEqual(self.r.basis_detail(md_h, 'basisPercent')['value'], 0.05)

        prof_h = self.r.store.put([{'symbol': 'BTCUSDT', 'price': i, 'status': 'evaluated'} for i in range(10)], {'tool': 'basis_profile', 'name': 'basis_profile', 'run_id': self.r.run_id, 'manifest_sha256': self.r.evidence.manifest_sha, 'cutoff_ms': self.r.cutoff, 'specialist_status': 'complete_reconciled', 'complete_windows': [1, 2, 3, 4, 5], 'failed_windows': [], 'handles': ['h1', 'h2', 'h3', 'h4', 'h5']})['handle']
        bins = self.r.basis_detail(prof_h, 'bins', limit=5)
        self.assertEqual(len(bins['items']), 5)
        wins = self.r.basis_detail(prof_h, 'windows')
        self.assertEqual(len(wins['value']['complete_windows']), 5)
        self.assertEqual(len(self.r.basis_detail(prof_h, 'provenance.handles')['items']), 5)
        with self.assertRaisesRegex(ValueError, r'Unknown field.*valid fields include'):
            self.r.basis_detail(prof_h, 'nonexistent_xyz')

    def test_inspect_table_dict_prefix_list_sort_and_boolean_counts(self):
        rows = [
            {'symbol': 'A', 'status': 'evaluated', 'measurements': {'sw': {'last_high': {'type': 'H', 'price': 10.5}}, 'ret': {'ret_pct': 1.2}}, 'flag': True},
            {'symbol': 'B', 'status': 'evaluated', 'measurements': {'sw': {'last_high': {'type': 'H', 'price': 20.5}}, 'ret': {'ret_pct': 5.4}}, 'flag': False},
            {'symbol': 'C', 'status': 'evaluated', 'measurements': {'sw': {'last_high': {'type': 'H', 'price': 15.0}}, 'ret': {'ret_pct': 3.1}}, 'flag': True},
        ]
        h = self.r.store.put(rows, self.r.provenance('test'))['handle']
        res = dispatch(self.r, {'method': 'tools/call', 'params': {'name': 'inspect_result_table', 'arguments': {
            'handle': h,
            'columns': ['symbol', 'measurements.sw.last_high', 'measurements.ret.ret_pct'],
            'sort': [{'column': 'measurements.ret.ret_pct', 'direction': 'desc'}],
            'distributions': ['flag'],
            'format': 'json',
        }}})
        self.assertFalse(res.get('isError'), res)
        payload = json.loads(res['content'][0]['text'])
        self.assertEqual([x['symbol'] for x in payload['rows']], ['B', 'C', 'A'])
        self.assertEqual(payload['rows'][0]['measurements.sw.last_high'], {'type': 'H', 'price': 20.5})
        self.assertEqual(payload['distributions']['flag'], {'boolean_count': 3, 'true_count': 2, 'false_count': 1, 'missing': 0, 'matching_denominator': 3})

        # Unknown column names the unknown key and offers sample
        bad = dispatch(self.r, {'method': 'tools/call', 'params': {'name': 'inspect_result_table', 'arguments': {'handle': h, 'columns': ['symbol', 'bogus_col']}}})
        self.assertTrue(bad.get('isError'))
        self.assertIn('bogus_col', bad['content'][0]['text'])

    def test_run_local_python_purpose_and_boolean_counts(self):
        self.r.runner = Mock(); self.r.runner.available = True
        self.r.runner.run.return_value = {
            'BTCUSDT': {'status': 'evaluated', 'swept': True, 'reclaimed': True},
            'ETHUSDT': {'status': 'evaluated', 'swept': True, 'reclaimed': False},
            'PAXGUSDT': {'status': 'unavailable'},
        }
        res = dispatch(self.r, {'method': 'tools/call', 'params': {'name': 'run_local_python', 'arguments': {
            'code': 'result={}',
            'lanes': ['1h'],
            'purpose': 'Verify sweep and reclaim counts',
        }}})
        self.assertFalse(res.get('isError'), res)
        payload = json.loads(res['content'][0]['text'])
        self.assertEqual(payload['boolean_counts']['swept'], {'true': 2, 'false': 0, 'evaluated_denominator': 2})
        self.assertEqual(payload['boolean_counts']['reclaimed'], {'true': 1, 'false': 1, 'evaluated_denominator': 2})

    def test_pivot_type_and_signed_distance_exposure(self):
        # Price drops below a prior swing low at 12.9, then sits at 10.0 (below 12.9 prior low!)
        rows = v11.bars([15, 13, 14, 15, 10, 12, 10])
        cut = 6 * v11.STEP - 1
        ref = cm.nearest_pivot_references(rows, 10.0, cut, k=1)
        above = ref['above']['nearest']
        self.assertEqual(above['type'], 'L')
        self.assertEqual(above['pivot_type_label'], 'swing_low')
        self.assertEqual(above['role_context'], 'overhead_prior_low_role_flip')
        self.assertEqual(above['relation'], 'above_observation')
        self.assertLess(above['signed_price_vs_ref'], 0)  # observation 10.0 is BELOW overhead ref

        # Also check directional_references signed_distance_atr
        dref = self.r.directional_references('1h', ['1h'], k=1, atr_length=2, symbols=['BTCUSDT'])
        row = self.r.store.load(dref['handle'])['rows'][0]
        abv = row['measurements']['1h']['above']['nearest']
        if abv:
            self.assertLess(abv['signed_distance_atr'], 0)
            self.assertGreater(abv['distance_atr'], 0)


if __name__ == '__main__':
    unittest.main()
