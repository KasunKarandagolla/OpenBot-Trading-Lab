"""Focused regression checks for C03 V1.1.2 integration fixes. No live network or LLM."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import comp01_core as core
import c03_acquisition as acq
from c03_evidence import Evidence, prepare_manifest, write_json, write_live_receipt, digest
from c03_retained import prepare_c01_archive, prepare_c01_live
from c03_research import Research

STEP = 3600000


def bars(closes, step=STEP, start=0):
    return [
        dict(t=start + i * step, ct=start + (i + 1) * step - 1, o=c, h=c + 0.2, l=max(c - 0.2, 0.01), c=c, v=10.0, qv=c * 10.0, tb=5.0, tq=c * 5.0)
        for i, c in enumerate(closes)
    ]


def raw_klines(rows):
    return [[r['t'], r['o'], r['h'], r['l'], r['c'], r['v'], r['ct'], r['qv'], 10, r['tb'], r['tq'], 0] for r in rows]


class LiveReceiptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ev = self.root / 'evidence'
        self.cut = 6 * STEP - 1
        for d in ('raw', 'klines', 'spot', 'positioning', 'analysis', 'basis', 'external'):
            (self.ev / d).mkdir(parents=True)
        self.syms = ['BTCUSDT', 'ETHUSDT']
        self.meta = {s: {'underlyingType': 'COIN', 'underlyingSubType': ['Crypto']} for s in self.syms}
        write_json(self.ev / 'raw' / 'universe_parsed.json', dict(eligible=self.syms, metadata=self.meta))
        write_json(self.ev / 'raw' / 'cohort_top50.json', dict(cohort=self.syms))
        write_json(self.ev / 'raw' / 'snapshot_summary.json', dict(cutoff_ms=self.cut, watermarks_utc={'premium_all': '1970-01-01T06:00:01+00:00'}))
        for s in self.syms:
            core.save_klines_csv(str(self.ev / 'klines' / f'klines_{s}_1h.csv'), bars([10, 11, 12, 13, 14, 15]), self.cut)
            core.save_klines_csv(str(self.ev / 'spot' / f'spot_klines_{s}_1h.csv'), bars([10, 11, 12, 13, 14, 15]), self.cut)
        write_json(self.ev / 'raw' / 'premium_all.json', [dict(symbol=s, markPrice='15', indexPrice='15', lastFundingRate='0.0001', time=self.cut + 500) for s in self.syms])
        write_json(self.ev / 'positioning' / 'oihist_BTCUSDT_1h.json', [dict(symbol='BTCUSDT', timestamp=i * STEP, sumOpenInterest='100', sumOpenInterestValue='1500') for i in range(1, 6)])
        write_json(self.ev / 'analysis' / 'primary_btc_eth.json', {'status': 'ok'})
        self.acq_report = self.ev / 'acquisition_report.json'
        write_json(self.acq_report, {
            'schema': 'c01-acquisition-report-v1',
            'run_id': 'run-test-001',
            'cutoff_ms': self.cut,
            'acquisition_start_ms': self.cut + 100,
            'acquisition_end_ms': self.cut + 1000,
            'file_available_ms': {},
        })
        self.mc = self.root / 'MARKET_CONTEXT.md'
        self.mc.write_text('# Fresh Context\n', encoding='utf-8')
        self.out = self.root / 'out'
        self.out.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_archive_forged_to_live_rejected(self):
        man = self.root / 'manifest_arch.json'
        prepare_c01_archive(self.ev, man, 'universe')
        obj = json.loads(man.read_text(encoding='utf-8'))
        obj['mode'] = 'live_closed'
        write_json(man, obj)
        with self.assertRaises(ValueError):
            Evidence(man)
        with self.assertRaises(ValueError):
            Research({'manifest': str(man), 'output_dir': str(self.out), 'native_enabled': True, 'native_max_attempts': 5, 'native_weight_cap': 100})

    def test_receipt_mismatches_and_forbidden_dir_rejected(self):
        man = self.root / 'manifest.json'
        rec = self.root / 'owner_receipt.json'
        prepare_c01_live(self.ev, man, 'universe', 'run-test-001', self.acq_report, rec, market_context_path=self.mc)

        # Mismatched run_id
        with self.assertRaises(ValueError):
            Research({'manifest': str(man), 'acquisition_receipt': str(rec), 'run_id': 'wrong-run', 'output_dir': str(self.out)})

        # Receipt placed inside researcher output_dir rejected
        bad_rec = self.out / 'forged_receipt.json'
        bad_rec.write_text(rec.read_text(encoding='utf-8'), encoding='utf-8')
        with self.assertRaises(ValueError):
            Research({'manifest': str(man), 'acquisition_receipt': str(bad_rec), 'run_id': 'run-test-001', 'output_dir': str(self.out)})

        # Tampered manifest entry hash rejected
        obj = json.loads(man.read_text(encoding='utf-8'))
        obj['entries'][0]['sha256'] = '0' * 64
        write_json(man, obj)
        with self.assertRaises(ValueError):
            Evidence(man, receipt=rec)

    def test_valid_live_staging_and_report_binding(self):
        man = self.root / 'manifest.json'
        rec = self.root / 'owner_receipt.json'
        ledger = self.root / 'acquisition_ledger.json'
        prepare_c01_live(self.ev, man, 'universe', 'run-test-001', self.acq_report, rec, market_context_path=self.mc, forbidden_parents=(self.out,))
        r = Research({
            'manifest': str(man),
            'acquisition_receipt': str(rec),
            'acquisition_ledger': str(ledger),
            'run_id': 'run-test-001',
            'output_dir': str(self.out),
            'market_context': str(self.mc),
            'native_enabled': True,
            'native_max_attempts': 10,
            'native_weight_cap': 100,
        })
        try:
            es = r.evidence_summary()
            self.assertEqual(es['mode'], 'live_closed')
            self.assertEqual(es['run_id'], 'run-test-001')
            self.assertTrue(es['receipt_verified'])
            self.assertEqual(es['histories']['futures']['unique_usable_symbols'], 2)
            self.assertEqual(es['histories']['spot']['unique_usable_symbols'], 2)
            self.assertIn('Independent Structural Anticipation', r.read_resource('C02_GUIDANCE.md')['text'])
            h = r.batch_measure('1h', [{'op': 'returns_at', 'as': 'r2', 'args': {'n': 2}}])['handle']
            rep = r.render_report('# Report\n## C02 Anticipation\nTest\n{{table:t1}}', tables={'t1': {'handle': h, 'columns': ['symbol', 'measurements.r2.ret_pct']}})
            ev_out = json.loads((self.out / 'report_evidence.json').read_text(encoding='utf-8'))
            self.assertEqual(ev_out['run_id'], 'run-test-001')
            self.assertEqual(ev_out['c02_mode'], 'embedded_in_c03')
            self.assertEqual(ev_out['acquisition_receipt']['receipt_sha256'], digest(rec))
            self.assertEqual(ev_out['context_inputs']['market_context']['sha256'], digest(self.mc))
            self.assertEqual(rep['status'], 'written')
        finally:
            r.close()


class DomainAndLedgerTests(unittest.TestCase):
    def test_distinct_domains_and_spot_acquisition(self):
        self.assertEqual(acq.ENDPOINT_DOMAIN['/fapi/v1/fundingInfo'], 'binance_fapi_funding_5m')
        self.assertEqual(acq.ENDPOINT_DOMAIN['/fapi/v1/fundingRate'], 'binance_fapi_funding_5m')
        self.assertEqual(acq.ENDPOINT_DOMAIN['/futures/data/takerlongshortRatio'], 'binance_futures_data')
        self.assertEqual(acq.ENDPOINT_DOMAIN['/api/v3/klines'], 'binance_spot_weight')
        self.assertEqual(acq.request_weight('/fapi/v1/ticker/24hr', {}), 40)
        self.assertEqual(acq.request_weight('/fapi/v1/ticker/24hr', {'symbol': 'BTCUSDT'}), 1)
        self.assertEqual(acq.request_weight('/api/v3/ticker/24hr', {}), 80)
        self.assertEqual(acq.request_weight('/api/v3/klines', {'limit': 240}), 2)

        cut = 4 * STEP - 1
        rs = bars([10, 11, 12, 13, 14])  # 5th bar is forming (t > cut)
        with tempfile.TemporaryDirectory() as td:
            c = core.BoundedClient(lambda path, params: raw_klines([r for r in rs if params['startTime'] <= r['t'] <= params['endTime']]), max_attempts=4)
            srep = acq.acquire_spot_histories(c, ['BTCUSDT'], ['1h'], cut, Path(td), depths={'1h': 4}, workers=1)
            self.assertEqual(srep['status'], 'ok')
            saved = core.load_klines_csv(str(Path(td) / 'spot_klines_BTCUSDT_1h.csv'))
            self.assertEqual(len(saved), 4)
            self.assertEqual(saved[-1]['ct'], cut)

    def test_positioning_all_kinds(self):
        cut = 4 * STEP
        def fake(path, params):
            if path == '/fapi/v1/openInterest':
                return {'symbol': 'BTCUSDT', 'openInterest': '123.4', 'time': cut + 50}
            return [{'symbol': 'BTCUSDT', 'timestamp': cut - STEP, 'buySellRatio': '1.05', 'buyVol': '105', 'sellVol': '100'}]
        c = core.BoundedClient(fake, max_attempts=5)
        r_taker = acq.positioning(c, 'BTCUSDT', 'taker_ls', cut, limit=10, period='1h')
        self.assertEqual(len(r_taker['rows']), 1)
        r_live = acq.positioning(c, 'BTCUSDT', 'oi_live', cut)
        self.assertEqual(r_live['rows'][0]['openInterest'], '123.4')

    def test_cross_process_ledger_rollover_and_denial(self):
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / 'ledger.json'
            now = [100.0]  # minute 1 (100 // 60 == 1)
            l1 = acq.SharedLedger(lp, run_id='r1', max_attempts=5, caps={'binance_fapi_weight': 10}, clock=lambda: now[0])
            rid, delay = l1.try_reserve_domain('binance_fapi_weight', 2, '/fapi/v1/klines')
            self.assertIsNotNone(rid)
            self.assertIsNone(delay)
            l1.finish_domain('binance_fapi_weight', rid, observed_weight=10)

            # New process instance in same minute: weight=10 is observed, so reserve(2) must wait!
            l2 = acq.SharedLedger(lp, run_id='r1', max_attempts=5, caps={'binance_fapi_weight': 10}, clock=lambda: now[0])
            rid2, delay2 = l2.try_reserve_domain('binance_fapi_weight', 2, '/fapi/v1/klines')
            self.assertIsNone(rid2)
            self.assertIsNotNone(delay2)

            # Advance clock past 60s rollover (minute 2, and >60s since event)
            now[0] = 180.0
            rid3, delay3 = l2.try_reserve_domain('binance_fapi_weight', 2, '/fapi/v1/klines')
            self.assertIsNotNone(rid3)
            self.assertIsNone(delay3)
            l2.finish_domain('binance_fapi_weight', rid3, observed_weight=2, denied=True, stop_reason='HTTP 429')

            # Third instance sees persistent denial stop across processes!
            l3 = acq.SharedLedger(lp, run_id='r1', max_attempts=5, clock=lambda: now[0])
            with self.assertRaises(core.ProviderDenied):
                l3.check_stopped()


if __name__ == '__main__':
    unittest.main()
