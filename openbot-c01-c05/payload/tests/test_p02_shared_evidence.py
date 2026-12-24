"""P02: shared evidence timing, measured bandwidth/telemetry, dedup, primitives. No network."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import analytical_microstructure as am
import c03_acquisition as acq
import comp01_core as core
import shared_evidence as se

STEP = 3600000


def bars(closes, step=STEP, start=0, tq_frac=0.6):
    out = []
    for i, c in enumerate(closes):
        out.append(dict(t=start + i * step, ct=start + (i + 1) * step - 1,
                        o=c, h=c * 1.01, l=c * 0.99, c=c, v=10.0, qv=c * 10.0,
                        tb=10.0 * tq_frac, tq=c * 10.0 * tq_frac))
    return out


class MetaTransport:
    weight_metadata_request_local = True

    def __init__(self):
        self.calls = 0
        self._meta = None

    def __call__(self, path, params):
        self.calls += 1
        self._meta = {'bytes': 123, 'latency_ms': 4.5, 'status': 200}
        return [{'x': 1}]

    def pop_response_meta(self):
        meta, self._meta = self._meta, None
        return meta


class DedupTests(unittest.TestCase):
    def test_closed_anchored_request_deduped_once(self):
        t = MetaTransport()
        c = core.BoundedClient(t, max_attempts=10)
        p = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 999}
        a = c.get('/fapi/v1/klines', p)
        a.append({'mutated': True})
        b = c.get('/fapi/v1/klines', dict(p))
        self.assertEqual(t.calls, 1)
        self.assertEqual(b, [{'x': 1}])  # mutation of first result does not poison cache
        st = c.stats()
        self.assertEqual(st['dedup_hits'], 1)
        self.assertEqual(st['response_bytes'], 123)  # counted once, at the wire
        self.assertEqual(st['requests_completed'], 1)

    def test_live_and_unanchored_requests_never_deduped(self):
        t = MetaTransport()
        c = core.BoundedClient(t, max_attempts=10)
        c.get('/fapi/v1/openInterest', {'symbol': 'BTCUSDT'})
        c.get('/fapi/v1/openInterest', {'symbol': 'BTCUSDT'})
        c.get('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2})  # no endTime
        c.get('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2})
        self.assertEqual(t.calls, 4)
        self.assertEqual(c.stats()['dedup_hits'], 0)

    def test_ledger_records_measured_transfer(self):
        t = MetaTransport()
        with tempfile.TemporaryDirectory() as td:
            ledger = acq.SharedLedger(Path(td) / 'ledger.json', run_id='p02', max_attempts=10)
            c = acq.C03BoundedClient(t, max_attempts=10, ledger=ledger)
            c.get('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 999})
            c.get('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 999})  # dedup hit: no transfer
            s = ledger.summary()
            self.assertEqual(s['bytes_rx_total'], 123)
            self.assertEqual(s['transfers_total'], 1)
            self.assertEqual(s['latency_ms_total'], 4.5)


class PooledTransportMetaTests(unittest.TestCase):
    def _transport(self, status=200, body=b'[1,2]'):
        class Resp:
            headers = {'X-MBX-USED-WEIGHT-1M': '3'}
            status_code = status

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def iter_content(self, n):
                yield body

        class Sess:
            trust_env = True

            def get(self, url, params=None, timeout=None, allow_redirects=True, stream=False):
                return Resp()

            def close(self):
                pass

        class Pacer:
            def reserve(self, unit, path, track_attempt=True):
                return 'rid'

            def finish(self, *a, **k):
                pass

        t = acq.PooledPublicTransport.__new__(acq.PooledPublicTransport)
        t.local = threading.local()
        t.lock = threading.Lock()
        t.sessions = []
        t.timeout = 5
        t.pacers = {d: Pacer() for d in set(acq.ENDPOINT_DOMAIN.values())}
        class FakeRequestException(Exception):
            pass

        t.requests = SimpleNamespace(Session=Sess, exceptions=SimpleNamespace(RequestException=FakeRequestException))
        return t

    def test_success_meta_bytes_latency_status_and_pop_clears(self):
        t = self._transport()
        out = t('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2})
        self.assertEqual(out, [1, 2])
        meta = t.pop_response_meta()
        self.assertEqual(meta['bytes'], 5)
        self.assertEqual(meta['status'], 200)
        self.assertIsNotNone(meta['latency_ms'])
        self.assertGreaterEqual(meta['latency_ms'], 0)
        self.assertIsNone(t.pop_response_meta())

    def test_http_error_meta_has_no_bytes_claim(self):
        t = self._transport(status=500)
        with self.assertRaises(core.HttpStatusError):
            t('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2})
        meta = t.pop_response_meta()
        self.assertEqual(meta['status'], 500)
        self.assertIsNone(meta['bytes'])
        self.assertIsNotNone(meta['latency_ms'])


class SharedEvidenceTests(unittest.TestCase):
    def test_timing_eligibility_and_latency(self):
        ok = se.timing(1000, 1500, decision_ms=2000, now_ms=3000)
        self.assertTrue(ok['eligible_at_decision'])
        self.assertEqual(ok['delivery_latency_ms'], 500)
        self.assertEqual(ok['market_age_ms'], 2000)
        late = se.timing(1000, 2500, decision_ms=2000, now_ms=3000)
        self.assertFalse(late['eligible_at_decision'])
        self.assertTrue(late['received_after_decision'])
        self.assertIsNone(se.timing(1000, None)['eligible_at_decision'])

    def test_native_and_v4_timing(self):
        rows = bars([10, 11, 12])
        cut = 3 * STEP - 1
        n = se.native_closed_timing(rows, retrieved_ms=cut + 100, cutoff_ms=cut, decision_ms=cut, now_ms=cut + 100)
        self.assertEqual(n['status'], 'ok')
        self.assertEqual(n['bar_count'], 3)
        self.assertEqual(n['last_close_ms'], cut)
        self.assertFalse(n['eligible_at_decision'])  # retrieved after decision time
        v = se.v4_row_timing({'end_ms': cut, 'available_ms': cut - 10, 'quality': 'partial'}, decision_ms=cut)
        self.assertTrue(v['eligible_at_decision'])
        self.assertEqual(v['quality'], 'partial')

    def test_positioning_carries_timing(self):
        cut = 4 * STEP

        def fake(path, params):
            if path == '/fapi/v1/openInterest':
                return {'symbol': 'BTCUSDT', 'openInterest': '1', 'time': cut + 50}
            return [{'symbol': 'BTCUSDT', 'timestamp': cut - STEP, 'buySellRatio': '1.05'}]

        c = core.BoundedClient(fake, max_attempts=5)
        r = acq.positioning(c, 'BTCUSDT', 'taker_ls', cut, limit=10, period='1h')
        self.assertEqual(r['timing']['observation_end_ms'], cut - STEP)
        self.assertFalse(r['timing']['eligible_at_decision'])
        live = acq.positioning(c, 'BTCUSDT', 'oi_live', cut)
        self.assertEqual(live['timing']['observation_end_ms'], cut + 50)

    def test_combined_bandwidth_measured_only(self):
        out = se.combined_bandwidth({'rx_bytes': 1000, 'window_ms': 86400000},
                                    {'bytes_rx_total': 2000, 'transfers_total': 3, 'latency_ms_total': 9.0},
                                    llm_bytes=500, daily_target_bytes=15000)
        self.assertEqual(out['total_measured_bytes'], 3500)
        self.assertAlmostEqual(out['fraction_of_target'], 3500 / 15000, places=6)
        none_out = se.combined_bandwidth()
        self.assertEqual(none_out['total_measured_bytes'], 0)
        self.assertEqual(none_out['sources_measured'], [])
        with self.assertRaises(ValueError):
            se.combined_bandwidth({'rx_bytes': -1})

    def test_tool_telemetry_summary_and_jsonl(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'telemetry.jsonl'
            tel = se.ToolTelemetry(p)
            tel.record('c03', 'klines', latency_ms=10.0, output_bytes=100)
            tel.record('c03', 'klines', latency_ms=20.0, output_bytes=50, cache_hit=True)
            tel.record('llm', 'interpret', model='m1', prompt_tokens=1000, completion_tokens=200,
                       latency_ms=30.0, estimated_usd=0.01, error='none' if False else None)
            s = tel.summary()
            self.assertEqual(s['calls'], 3)
            self.assertEqual(s['output_bytes_measured_total'], 150)
            self.assertEqual(s['cache_hits'], 1)
            self.assertEqual(s['estimated_usd_total'], 0.01)
            lines = p.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(json.loads(lines[0])['stage'], 'c03')


class PrimitiveTests(unittest.TestCase):
    def test_participation_breadth_and_missing_coverage(self):
        missing = bars([10, 11])
        for r in missing:
            r.pop('tq'); r.pop('tb')
        out = am.participation_breadth({'AAAUSDT': bars([100, 101, 102]),
                                        'BBBUSDT': bars([50, 49, 48], tq_frac=0.3),
                                        'CCCUSDT': missing})
        self.assertEqual(out['status'], 'ok')
        self.assertEqual(out['evaluated_symbols'], 2)
        self.assertEqual(out['positive_delta_symbols'], 1)
        self.assertEqual(out['negative_delta_symbols'], 1)
        self.assertEqual(am.participation_breadth({'CCCUSDT': missing})['status'], 'insufficient')

    def test_effort_vs_result_flat_has_no_division(self):
        flat = am.effort_vs_result(bars([100, 100, 100]))
        self.assertEqual(flat['status'], 'ok')
        self.assertEqual(flat['displacement_pct'], 0.0)
        self.assertIsNone(flat['delta_quote_per_pct_displacement'])
        up = am.effort_vs_result(bars([100, 101, 102, 103]))
        self.assertGreater(up['displacement_pct'], 0)
        self.assertIsNotNone(up['signed_efficiency'])
        self.assertLessEqual(abs(up['signed_efficiency']), 1.0)

    def test_value_migration_and_profile_position(self):
        m = am.value_migration({'poc': 101, 'vah': 103, 'val': 99}, {'poc': 100, 'vah': 102, 'val': 98})
        self.assertEqual(m['shift_bps']['poc'], 100.0)
        self.assertEqual(m['direction']['poc'], 'higher')
        self.assertEqual(am.value_migration({}, {})['status'], 'insufficient')
        pos = am.profile_position(104, {'poc': 101, 'vah': 103, 'val': 99})
        self.assertEqual(pos['position_vs_value_area'], 'above_value_area')
        self.assertEqual(am.profile_position(101, {'poc': 101, 'vah': 103, 'val': 99})['position_vs_value_area'],
                         'inside_value_area')

    def test_flow_oi_co_movement(self):
        flow = [{'t': i * 1000, 'delta_quote': float(i)} for i in range(5)]
        oi = [{'timestamp': i * 1000, 'sumOpenInterest': str(100 + 2 * i)} for i in range(5)]
        out = am.flow_oi_co_movement(flow, oi)
        self.assertEqual(out['status'], 'ok')
        self.assertEqual(out['oi_change_pct'], 8.0)
        self.assertEqual(out['pearson_delta_oi'], 1.0)
        self.assertEqual(am.flow_oi_co_movement(flow[:2], oi[:2])['status'], 'insufficient')


if __name__ == '__main__':
    unittest.main()
