"""Workstream 1 regression tests: G1-G5, trade_count, basis_detail_batch, rich summaries, silent-auth."""
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import basis_specialist as bs
import c03_math as cm
import comp01_acquire as acq
import comp01_core as core
from c03_evidence import ResultStore
from c03_mcp import TOOLS, validate_args
from c03_research import Research

FIXTURE = json.loads((Path(__file__).parent / 'fixtures' / 'basis_replay.json').read_text(encoding='utf-8'))
K = FIXTURE['btc_profile']['binance_kline']
START = K['open_ms']
END = K['close_ms'] + 1
SLICES = FIXTURE['btc_profile']['five_3m']
STEP_1H = 3_600_000


def _make_api_kline(t, step=STEP_1H, o=100.0, h=105.0, l=99.0, c=103.0, v=10.0, qv=1020.0, tc=42, tb=6.0, tq=612.0):
    return [t, str(o), str(h), str(l), str(c), str(v), t + step - 1, str(qv), tc, str(tb), str(tq), "0"]


def _make_row(t, step=STEP_1H, o=100.0, h=105.0, l=99.0, c=103.0, v=10.0, qv=1020.0, tc=42, tb=6.0, tq=612.0):
    return {'t': t, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v, 'ct': t + step - 1, 'qv': qv, 'tb': tb, 'tq': tq, 'tc': tc}


class WS1G1ProfileGateTests(unittest.TestCase):
    def _build_research(self, root, ref_vol):
        r = Research.__new__(Research)
        r.root = root / 'out'
        r.root.mkdir(parents=True, exist_ok=True)
        r.store = ResultStore(r.root / 'results')
        r.run_id = 'run-g1'
        r.cutoff = END - 1
        r.position_manifest_sha = None
        r.evidence = Mock()
        r.evidence.manifest_sha = 'sha-g1'
        r.evidence.mode = 'live_closed'
        r.evidence.receipt_info = None
        r.evidence.obj = {'source': 'fixture'}
        r.evidence.scope = Mock(side_effect=lambda s=None: s or ['BTCUSDT'])
        r.config = {
            'basis_enabled': True,
            'basis_qualified_tools': ['orderflow_read', 'market_derivatives', 'orderbook_read'],
            'basis_policy': {'workers': 2, 'profile_workers': 1, 'operation_timeout_s': 120},
            'basis_private_root': str(root / 'private'),
        }
        if ref_vol is None:
            r.get = Mock(return_value={'status': 'unavailable', 'rows': []})
        else:
            r.get = Mock(side_effect=lambda s, l, m='futures': {
                'status': 'evaluated',
                'rows': [dict(t=START, ct=END - 1, v=ref_vol, tb=K['tb_base'])],
                'sha256': 'ref-sha',
            } if l == '15m' else {'status': 'unavailable', 'rows': []})
        route = Mock()
        route.secret = 's3cr3t'
        route.call.side_effect = lambda name, args: SLICES[(args['endTime'] - START) // 180000 - 1]
        r._basis_route = Mock(return_value=route)
        return r

    def test_g1_discrepant_profile_withholds_poc_va_and_evaluated_bins(self):
        with tempfile.TemporaryDirectory() as td, patch('c03_research.time.time', return_value=(END + 60000) / 1000):
            # Replicate 4f86ebe1-style +0.170 BTC discrepancy
            r = self._build_research(Path(td), K['v'] - 0.170)
            out = r.basis_profile('BTCUSDT', START, END, 10, initial_minutes=3)
            self.assertEqual(out['status'], 'provider_complete_discrepant')
            self.assertTrue(out['summary'].get('quarantined'))
            for forbidden in ('poc', 'val', 'vah'):
                self.assertNotIn(forbidden, out['summary'])
            self.assertIn('reference_difference', out['summary'])
            stored = r.store.load(out['handle'])
            self.assertTrue(all(row['status'] != 'evaluated' for row in stored['rows']))
            self.assertTrue(all(row['status'] == 'invalid' for row in stored['rows']))
            detail = r.basis_detail(out['handle'], 'bins')
            self.assertEqual(detail['items'], [])
            self.assertIn('no full-period evaluated bins', detail.get('note', ''))

    def test_g1_unreconciled_profile_withholds_poc_va_and_evaluated_bins(self):
        with tempfile.TemporaryDirectory() as td, patch('c03_research.time.time', return_value=(END + 60000) / 1000):
            r = self._build_research(Path(td), None)
            out = r.basis_profile('BTCUSDT', START, END, 10, initial_minutes=3)
            self.assertEqual(out['status'], 'provider_complete_unreconciled')
            self.assertTrue(out['summary'].get('quarantined'))
            for forbidden in ('poc', 'val', 'vah'):
                self.assertNotIn(forbidden, out['summary'])
            stored = r.store.load(out['handle'])
            self.assertTrue(all(row['status'] == 'insufficient' for row in stored['rows']))

    def test_g1_reconciled_profile_exposes_poc_va_and_evaluated_bins(self):
        with tempfile.TemporaryDirectory() as td, patch('c03_research.time.time', return_value=(END + 60000) / 1000):
            r = self._build_research(Path(td), K['v'])
            out = r.basis_profile('BTCUSDT', START, END, 10, initial_minutes=3)
            self.assertEqual(out['status'], 'complete_reconciled')
            for required in ('poc', 'val', 'vah'):
                self.assertIn(required, out['summary'])
            stored = r.store.load(out['handle'])
            self.assertTrue(all(row['status'] == 'evaluated' for row in stored['rows']))


class WS1G2StopCauseTests(unittest.TestCase):
    def test_stop_causes_and_attempted_flags(self):
        cases = [
            ('BASIS_WINDOW_OUTSIDE_QUALIFIED_48H_WITHOUT_RETAINED_DATA', 'beyond_48h_envelope'),
            ('BASIS_DAILY_LOCAL_ALLOWANCE_EXHAUSTED', 'unattempted_after_budget_stop'),
            ('BASIS_ROUTE_STOPPED', 'route_stopped_auth_or_rate'),
        ]
        for err_msg, expected in cases:
            details = {}
            _, failed, _, ok = bs.acquire_profile(
                lambda a, z, e=err_msg: ({'isError': True, 'reason': e, 'items': []}, 'h'),
                START, END, 10, 'BTCUSDT', 'futures', initial_minutes=3, workers=1, details_out=details
            )
            self.assertFalse(ok)
            self.assertEqual(details['stop_cause'], expected)
            self.assertTrue(failed[0]['attempted'])
            self.assertFalse(any(f['attempted'] for f in failed[1:]))
            self.assertFalse(any('not_attempted_after_time_or_route_stop' in f['reason'] for f in failed))
            self.assertTrue(all(f['reason'] == expected for f in failed[1:]))

    def test_transport_timeout_stop_cause(self):
        details = {}
        _, failed, _, ok = bs.acquire_profile(
            lambda a, z: ({'isError': True, 'reason': 'BASIS_OPERATION_TIMEOUT:read_body:TimeoutError', 'items': []}, 'h'),
            START, END, 10, 'BTCUSDT', 'futures', initial_minutes=3, workers=1, details_out=details
        )
        self.assertFalse(ok)
        self.assertEqual(details['stop_cause'], 'provider_transport_timeout')
        self.assertEqual(sum(1 for f in failed if f['attempted']), 2)
        self.assertEqual(sum(1 for f in failed if not f['attempted']), 3)

    def test_deadline_exceeded_stop_cause(self):
        details = {}
        ticks = iter([0.0, 200.0, 200.0])
        with patch('basis_specialist.time.monotonic', side_effect=lambda: next(ticks)):
            _, failed, _, ok = bs.acquire_profile(
                lambda a, z: ({'isError': False, 'items': []}, 'h'),
                START, END, 10, 'BTCUSDT', 'futures', initial_minutes=3, workers=1, timeout=10, details_out=details
            )
        self.assertFalse(ok)
        self.assertEqual(details['stop_cause'], 'operation_deadline_exceeded')
        self.assertTrue(all(not f['attempted'] and f['reason'] == 'operation_deadline_exceeded' for f in failed))


class WS1G4SummariesAndDetailBatchTests(unittest.TestCase):
    def test_observation_summary_embeds_compact_scalars(self):
        deriv = {'isError': False, 'items': [{
            'symbol': 'BTCUSDT', 'openInterestNotional': 5.1e9,
            'globalLongShort': {'longShortRatio': 0.51},
            'topPositions': {'longShortRatio': 1.42},
        }]}
        sd = bs.observation_summary(deriv, 'market_derivatives')
        self.assertEqual(sd['longShortRatio'], 0.51)
        self.assertEqual(sd['topPositionRatio'], 1.42)
        self.assertEqual(sd['openInterestNotional'], 5.1e9)

        book = {'isError': False, 'items': [{
            'symbol': 'BTCUSDT', 'spreadBps': 0.1,
            'comparableBands': [
                {'bps': 10, 'bidNotional': 1e6, 'askNotional': 1.1e6, 'imbalancePct': -4.8},
                {'bps': 25, 'bidNotional': 2e6, 'askNotional': 2.2e6, 'imbalancePct': -4.8},
                {'bps': 50, 'bidNotional': 4e6, 'askNotional': 3.9e6, 'imbalancePct': 1.3},
                {'bps': 100, 'bidNotional': 8e6, 'askNotional': 8e6, 'imbalancePct': 0.0},
            ]
        }]}
        sb = bs.observation_summary(book, 'orderbook_read')
        self.assertEqual([x['bps'] for x in sb['comparableBands']], [10, 25, 50])

        of = {'isError': False, 'items': [{
            'symbol': 'BTCUSDT', 'coverageComplete': True, 'capped': False, 'levelsShown': 12, 'levelsTotal': 12,
            'flowSegments': [{'from': 't0', 'to': 't1', 'delta': 12.5, 'buyVolume': 20, 'sellVolume': 7.5, 'priceProgress': 15.0, 'extraNoise': 'x' * 500}],
        }]}
        so = bs.observation_summary(of, 'orderflow_read')
        self.assertEqual(so['flowSegmentsCount'], 1)
        self.assertEqual(so['flowSegments'][0]['delta'], 12.5)
        self.assertNotIn('extraNoise', so['flowSegments'][0])

    def test_basis_detail_batch_and_mcp_schema(self):
        validate_args(TOOLS['basis_detail_batch'][1], {'requests': [{'handle': 'a' * 32, 'fields': ['comparableBands']}]})
        with tempfile.TemporaryDirectory() as td:
            r = Research.__new__(Research)
            r.root = Path(td)
            r.store = ResultStore(r.root / 'results')
            r.run_id = 'run-g4'
            r.cutoff = END - 1
            r.evidence = Mock()
            r.evidence.manifest_sha = 'sha-g4'
            r.evidence.mode = 'live_closed'
            r.evidence.receipt_info = None
            r.evidence.obj = {'source': 'fixture'}
            r.position_manifest_sha = None
            h1 = r.store.put(
                [{'symbol': 'BTCUSDT', 'status': 'evaluated', 'value': {'items': [{'spreadBps': 0.2, 'comparableBands': [{'bps': 10}]}]}}],
                r.provenance('basis_specialist', name='orderbook_read', specialist_status='evaluated')
            )['handle']
            h2 = r.store.put(
                [{'symbol': 'BTCUSDT', 'status': 'evaluated', 'value': {'items': [{'openInterestNotional': 1234.0, 'longShortRatio': 0.88}]}}],
                r.provenance('basis_specialist', name='market_derivatives', specialist_status='evaluated')
            )['handle']
            res = r.basis_detail_batch([
                {'handle': h1, 'fields': ['spreadBps', 'comparableBands']},
                {'handle': h2, 'fields': ['openInterestNotional', 'longShortRatio']},
            ])
            self.assertEqual(res['count'], 2)
            self.assertEqual(res['results'][0]['fields']['spreadBps'], 0.2)
            self.assertEqual(res['results'][1]['fields']['longShortRatio'], 0.88)


class WS1G5AndTradeCountTests(unittest.TestCase):
    def test_trade_count_parse_csv_validation_and_equality(self):
        raw = [_make_api_kline(0, tc=123), _make_api_kline(STEP_1H, tc=456)]
        parsed = core.parse_api_klines(raw)
        self.assertEqual([r['tc'] for r in parsed], [123, 456])
        self.assertIsNone(core._row_error(parsed[0]))
        bad = dict(parsed[0], tc=True)
        self.assertEqual(core._row_error(bad), 'invalid_trade_count')
        bad_neg = dict(parsed[0], tc=-1)
        self.assertEqual(core._row_error(bad_neg), 'invalid_trade_count')
        # _rows_equal enforces exact int equality when both present; allows legacy None
        self.assertTrue(core._rows_equal(parsed[0], dict(parsed[0])))
        self.assertFalse(core._rows_equal(parsed[0], dict(parsed[0], tc=124)))
        self.assertTrue(core._rows_equal(parsed[0], dict(parsed[0], tc=None)))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'k.csv'
            core.save_klines_csv(str(p), parsed)
            reloaded = core.load_klines_csv(str(p))
            self.assertEqual([r['tc'] for r in reloaded], [123, 456])
            # Legacy CSV without trade_count column loads as None
            leg = Path(td) / 'leg.csv'
            leg.write_text(
                'open_time_ms,open,high,low,close,volume,close_time_ms,quote_volume,taker_base_volume,taker_quote_volume\n'
                f'0,100,105,99,103,10,{STEP_1H-1},1020,6,612\n',
                encoding='utf-8'
            )
            leg_rows = core.load_klines_csv(str(leg))
            self.assertIsNone(leg_rows[0]['tc'])

    def test_g5_causal_lag_disclosure_and_short_history_non_wipe(self):
        rows = [_make_row(i * STEP_1H, o=100.0, h=100.0 + (5.0 if i == 3 else 1.0), l=95.0, c=100.0) for i in range(10)]
        sw = cm.strict_swings_causal(rows, k=3)
        self.assertEqual(sw['status'], 'ok')
        self.assertEqual(sw['causal_lag_bars'], 3)
        self.assertEqual(sw['unconfirmable_tail_bars'], 3)
        self.assertIn('unconfirmable', sw['causal_disclosure'])

        # Short history must NOT be wiped when requested_depth > len(existing)
        with tempfile.TemporaryDirectory() as td:
            prior_dir = Path(td) / 'prior'
            out_dir = Path(td) / 'out'
            prior_dir.mkdir(); out_dir.mkdir()
            existing = [_make_row(i * STEP_1H, tc=10 + i) for i in range(5, 10)]  # 5 bars
            core.save_klines_csv(str(prior_dir / 'klines_NEWUSDT_1h.csv'), existing)
            cutoff = 11 * STEP_1H - 1
            prior_cutoff = 10 * STEP_1H - 1
            # Exchange has only bars 5..10 (new listing: head request returns empty)
            def fake_get(path, params, tag=''):
                st = params['startTime']; en = params['endTime']
                return [_make_api_kline(t, tc=10 + (t // STEP_1H)) for t in range(5 * STEP_1H, 11 * STEP_1H, STEP_1H) if st <= t <= en]
            client = Mock()
            client.stopped = False
            client.attempts = 0
            client.get.side_effect = fake_get
            rep = acq.fetch_cohort_klines(
                client, ['NEWUSDT'], ['1h'], cutoff, out_dir,
                prior_history_dir=prior_dir, prior_cutoff_ms=prior_cutoff,
                cold_start_by_lane={'1h': 20}, publish_partial_valid=True, reuse_unchanged=True,
            )
            res = rep['results'][('NEWUSDT', '1h')]
            self.assertTrue(res['published'])
            self.assertEqual(res['status'], 'partial_valid')
            saved = core.load_klines_csv(str(out_dir / 'klines_NEWUSDT_1h.csv'))
            self.assertEqual(len(saved), 6)
            self.assertEqual([r['t'] for r in saved], [i * STEP_1H for i in range(5, 11)])
            self.assertEqual([r['tc'] for r in saved], [10 + i for i in range(5, 11)])


class WS1SilentAuthTests(unittest.TestCase):
    def test_auth_status_distinguishes_authenticated_anonymous_and_unknown(self):
        class _Resp:
            def __init__(self, result, rid, sid=None):
                self.headers = {'Mcp-Session-Id': sid} if sid else {}
                self.payload = json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': result}).encode('utf-8')
            def read(self, n=-1): return self.payload if n is None or n < 0 else self.payload[:n]
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def make_opener(live_result):
            class _Op:
                def open(self, req, timeout=35):
                    v = json.loads(req.data.decode('utf-8'))
                    m = v['method']; name = (v.get('params') or {}).get('name')
                    if m == 'initialize': return _Resp({'protocolVersion': bs.PROTOCOL}, v.get('id'), 'secret-sid')
                    if m == 'notifications/initialized': return _Resp({}, None)
                    if m == 'tools/list': return _Resp({'tools': []}, v['id'])
                    if name == 'live_connect': return _Resp(live_result, v['id'])
                    return _Resp({}, v['id'])
            return _Op()

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'BASIS_API_KEY': 'my-secret-key'}):
            root = Path(td)
            r_ok = bs.BasisRoute(root, 'ok', {}, make_opener({'isError': True, 'content': [{'type': 'text', 'text': 'Live MCP is not on in Basis.'}]}))
            r_ok.connect()
            s_ok = r_ok.auth_summary()
            self.assertEqual(s_ok['auth_status'], 'verified_authenticated')
            self.assertNotIn('my-secret-key', json.dumps(s_ok))
            self.assertNotIn('secret-sid', json.dumps(s_ok))

            r_anon = bs.BasisRoute(root, 'anon', {}, make_opener({'isError': True, 'content': [{'type': 'text', 'text': 'Pass the code shown in Live MCP in Basis.'}]}))
            with self.assertRaisesRegex(RuntimeError, 'AUTHENTICATION_NOT_ESTABLISHED'):
                r_anon.connect()
            self.assertEqual(r_anon.auth_summary()['auth_status'], 'verified_anonymous')

            r_unk = bs.BasisRoute(root, 'unk', {}, make_opener({'isError': False, 'content': [{'type': 'text', 'text': 'unexpected 200 ok'}]}))
            with self.assertRaisesRegex(RuntimeError, 'AUTHENTICATION_NOT_ESTABLISHED'):
                r_unk.connect()
            self.assertEqual(r_unk.auth_summary()['auth_status'], 'unknown_auth')


if __name__ == '__main__':
    unittest.main()
