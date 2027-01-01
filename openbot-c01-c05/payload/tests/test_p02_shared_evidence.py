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
        if path in ('/fapi/v1/klines', '/api/v3/klines'):
            return [[0, '100', '101', '99', '100', '1', 3599999, '100', 1, '0.5', '50', '0']]
        return [{'x': 1}]

    def pop_response_meta(self):
        meta, self._meta = self._meta, None
        return meta


class DedupTests(unittest.TestCase):
    def test_closed_anchored_request_deduped_once(self):
        t = MetaTransport()
        c = core.BoundedClient(t, max_attempts=10)
        p = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3599999}
        a = c.get('/fapi/v1/klines', p)
        a.append({'mutated': True})
        b = c.get('/fapi/v1/klines', dict(p))
        self.assertEqual(t.calls, 1)
        self.assertEqual(b, [[0, '100', '101', '99', '100', '1', 3599999, '100', 1, '0.5', '50', '0']])  # mutation of first result does not poison cache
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
            c.get('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3599999})
            c.get('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3599999})  # dedup hit: no transfer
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

    def test_http_error_meta_measures_error_body_bytes(self):
        t = self._transport(status=500)
        with self.assertRaises(core.HttpStatusError):
            t('/fapi/v1/klines', {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2})
        meta = t.pop_response_meta()
        self.assertEqual(meta['status'], 500)
        self.assertEqual(meta['bytes'], 5)
        self.assertTrue(meta['error_response'])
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
        v = se.v4_row_timing({'end_ms': cut, 'available_ms': cut, 'quality': 'partial', 'segment_id': 'seg-1'}, decision_ms=cut)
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
                                    llm_bytes=500, daily_target_bytes=15000, native_window_ms=86400000,
                                    llm_window_ms=86400000)
        self.assertEqual(out['total_measured_bytes'], 3500)
        self.assertAlmostEqual(out['fraction_of_target'], 3500 / 15000, places=6)
        self.assertTrue(out['comparable_windows'])
        self.assertEqual(out['unmeasured_sources'], [])
        self.assertAlmostEqual(out['total_measured_mb'], 0.0035, places=9)
        self.assertAlmostEqual(out['total_measured_mib'], 3500 / 1048576, places=6)

    def test_combined_bandwidth_incomparable_windows_and_incomplete_coverage(self):
        # V4 1h rolling window + native run-cumulative (no declared window):
        # summing them against a daily target would be meaningless.
        out = se.combined_bandwidth({'rx_bytes': 1000, 'window_ms': 3600000},
                                    {'bytes_rx_total': 2000, 'transfers_total': 3},
                                    daily_target_bytes=15000)
        self.assertFalse(out['comparable_windows'])
        self.assertIsNone(out['fraction_of_target'])
        self.assertEqual(out['total_measured_bytes'], 3000)
        self.assertEqual(out['unmeasured_sources'], ['llm_bytes'])
        self.assertEqual(out['window_ms_by_source']['collector_v4_rx_bytes'], 3600000)
        self.assertIsNone(out['window_ms_by_source']['native_rx_bytes'])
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


class ClosureTimingTests(unittest.TestCase):
    def test_future_observation_is_clock_inconsistent_and_ineligible(self):
        t = se.timing(5000, 6000, decision_ms=7000, now_ms=4000)
        self.assertTrue(t['clock_inconsistent'])
        self.assertFalse(t['eligible_at_decision'])

    def test_negative_delivery_latency_is_clock_inconsistent(self):
        t = se.timing(5000, 4000, decision_ms=6000, now_ms=6000)
        self.assertEqual(t['delivery_latency_ms'], -1000)
        self.assertTrue(t['clock_inconsistent'])
        self.assertFalse(t['eligible_at_decision'])

    def test_consistent_timing_not_flagged(self):
        t = se.timing(1000, 1500, decision_ms=2000, now_ms=3000)
        self.assertFalse(t['clock_inconsistent'])
        self.assertTrue(t['eligible_at_decision'])

    def test_v4_fallback_availability_unknown_eligibility(self):
        # No receipt/daily lineage: available_ms fell back to window end,
        # so true availability is unverified and eligibility must be unknown.
        row = {'end_ms': 1000, 'available_ms': 1000, 'segment_id': None, 'quality': 'partial'}
        out = se.v4_row_timing(row, decision_ms=2000)
        self.assertIsNone(out['eligible_at_decision'])
        self.assertEqual(out['availability_basis'], 'window_end_fallback_unverified')
        self.assertFalse(out['availability_known'])
        known = dict(row, segment_id='seg-1', available_ms=1500)
        out2 = se.v4_row_timing(known, decision_ms=2000)
        self.assertTrue(out2['eligible_at_decision'])
        self.assertTrue(out2['availability_known'])

    def test_native_timing_retrieved_before_close_flagged(self):
        rows = bars([10, 11])
        cut = 2 * STEP - 1
        out = se.native_closed_timing(rows, retrieved_ms=cut - 5000, cutoff_ms=cut,
                                      decision_ms=cut, now_ms=cut)
        self.assertTrue(out['clock_inconsistent'])
        self.assertFalse(out['eligible_at_decision'])


class ClosureDedupTests(unittest.TestCase):
    def test_future_endtime_never_deduped(self):
        import time as _t
        t = MetaTransport()
        c = core.BoundedClient(t, max_attempts=10)
        p = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2,
             'endTime': int(_t.time() * 1000) + 3600000}
        c.get('/fapi/v1/klines', p)
        c.get('/fapi/v1/klines', dict(p))
        self.assertEqual(t.calls, 2)  # forming/future window must refetch

    def test_dedup_hit_reports_original_retrieved_ms(self):
        t = MetaTransport()
        c = core.BoundedClient(t, max_attempts=10)
        p = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3599999}
        c.get('/fapi/v1/klines', p)
        self.assertIsNone(c.pop_cache_meta())  # a fetch, not a hit
        c.get('/fapi/v1/klines', dict(p))
        meta = c.pop_cache_meta()
        self.assertIsNotNone(meta)
        self.assertTrue(meta['cache_hit'])
        self.assertIsInstance(meta['retrieved_ms'], int)
        self.assertIsNone(c.pop_cache_meta())  # consumed once

    def test_concurrent_identical_requests_singleflight(self):
        import time as _t

        class SlowTransport(MetaTransport):
            def __call__(self, path, params):
                _t.sleep(0.05)
                return super().__call__(path, params)

        t = SlowTransport()
        c = core.BoundedClient(t, max_attempts=10)
        p = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3599999}
        results = []
        threads = [threading.Thread(target=lambda: results.append(c.get('/fapi/v1/klines', dict(p))))
                   for _ in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        self.assertEqual(t.calls, 1)
        self.assertEqual(len(results), 4)

    def test_positioning_dedup_hit_keeps_original_availability(self):
        import time as _t
        cut = 4 * STEP

        def fake(path, params):
            return [{'symbol': 'BTCUSDT', 'timestamp': cut - STEP, 'buySellRatio': '1.05'}]

        c = core.BoundedClient(fake, max_attempts=10)
        r1 = acq.positioning(c, 'BTCUSDT', 'taker_ls', cut, limit=10, period='1h')
        _t.sleep(0.02)
        r2 = acq.positioning(c, 'BTCUSDT', 'taker_ls', cut, limit=10, period='1h')
        self.assertTrue(r2.get('retrieved_from_cache'))
        self.assertEqual(r2['retrieved_ms'], r1['retrieved_ms'])
        self.assertEqual(r2['timing']['available_ms'], r1['retrieved_ms'])


class ClosureLedgerTests(unittest.TestCase):
    def test_transfer_batching_flushes_on_summary_and_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / 'ledger.json'
            led = acq.SharedLedger(lp, run_id='p02closure', max_attempts=10000)
            for _ in range(3):
                led.record_transfer('binance_fapi_weight', response_bytes=100, latency_ms=1.0)
            on_disk = json.loads(lp.read_text(encoding='utf-8'))
            self.assertEqual(int(on_disk['domains']['binance_fapi_weight'].get('transfers', 0)), 0)  # batched, not yet flushed
            s = led.summary()  # summary flushes
            self.assertEqual(s['transfers_total'], 3)
            self.assertEqual(s['bytes_rx_total'], 300)
            for _ in range(40):
                led.record_transfer('binance_fapi_weight', response_bytes=10, latency_ms=1.0)
            on_disk = json.loads(lp.read_text(encoding='utf-8'))
            self.assertGreaterEqual(int(on_disk['domains']['binance_fapi_weight'].get('transfers', 0)), 32)  # threshold flush

    def test_two_ledger_instances_merge_without_loss(self):
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / 'ledger.json'
            a = acq.SharedLedger(lp, run_id='p02closure', max_attempts=10000)
            b = acq.SharedLedger(lp, run_id='p02closure', max_attempts=10000)
            for _ in range(40):
                a.record_transfer('binance_fapi_weight', response_bytes=10, latency_ms=1.0)
            for _ in range(40):
                b.record_transfer('binance_fapi_weight', response_bytes=20, latency_ms=1.0)
            b.flush_transfers()  # what atexit does at real process exit
            s = a.summary()
            self.assertEqual(s['transfers_total'], 80)
            self.assertEqual(s['bytes_rx_total'], 40 * 10 + 40 * 20)


class ClosureWarmTests(unittest.TestCase):
    def test_warm_incremental_across_client_instances_via_saved_rows(self):
        import comp01_acquire as acquire
        dataset = bars([100 + i for i in range(60)])
        cut1 = 48 * STEP - 1
        cut2 = cut1 + STEP

        def make_client(counter):
            def fake(path, params):
                counter.append(dict(params))
                sel = [r for r in dataset if params['startTime'] <= r['t'] <= params['endTime']]
                return [[r['t'], r['o'], r['h'], r['l'], r['c'], r['v'], r['ct'], r['qv'], 10, r['tb'], r['tq'], 0] for r in sel]
            return core.BoundedClient(fake, max_attempts=20)

        with tempfile.TemporaryDirectory() as td:
            calls1 = []
            c1 = make_client(calls1)
            rows1, rep1 = acquire.fetch_klines_incremental(c1, 'BTCUSDT', '1h', cut1, cold_start_bars=48, page_limit=99)
            self.assertEqual(rep1['status'], 'ok')
            csv_path = str(Path(td) / 'BTCUSDT_1h.csv')
            core.save_klines_csv(csv_path, rows1, cutoff_ms=cut1)
            loaded = core.load_klines_csv(csv_path)
            calls2 = []
            c2 = make_client(calls2)  # fresh client: no in-memory dedup survives
            rows2, rep2 = acquire.fetch_klines_incremental(
                c2, 'BTCUSDT', '1h', cut2, existing_rows=loaded,
                prior_cutoff_ms=cut1, cold_start_bars=48, page_limit=99)
            self.assertEqual(rep2['status'], 'ok')
            self.assertEqual(len(rows2), 49)
            self.assertEqual(len(calls2), 1)  # one overlap+delta page, not a cold refetch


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
