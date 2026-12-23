"""Workstream 2 tests: market_cache_v2.sqlite, taxonomy, 15m->1h/4h splice parity,
per-series watermarks, repair, relisting, delisting, immutable snapshots, and 517-symbol regression.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import comp01_core as core
import market_cache as mc

STEP_15M = core.IV_MS['15m']
STEP_1H = core.IV_MS['1h']
STEP_4H = core.IV_MS['4h']
STEP_1D = core.IV_MS['1d']

HOST_WP_B_DIR = Path(r"C:\Users\User\AppData\Roaming\OpenBot\provider-accounts\ac31b6c027d8ce5a7\antigravity-acp\brain\df54e167-c233-4102-9b2c-648a4d9f877f\scratch\pre_upgrade_diag\wp_b_shared_klines")
HOST_WP_B_PARITY = Path(r"C:\Users\User\OpenBot\Agents\agent-8ed28fb2-79ca-4af6-8e31-667ed0767e98\wp_b3_full_depth_splice_parity.json")


def _gen_15m(start_open, count, base=100.0, tc_base=10, omit_tc=False):
    rows = []
    p = base
    for i in range(count):
        t = start_open + i * STEP_15M
        o = p
        c = p + (0.25 if i % 3 else -0.15)
        h = max(o, c) + 0.5
        l = min(o, c) - 0.4
        v = 10.0 + (i % 7) * 0.5
        qv = v * ((o + c) / 2.0)
        tb = v * 0.52
        tq = qv * 0.52
        tc = None if omit_tc else tc_base + i
        rows.append({'t': t, 'ct': t + STEP_15M - 1, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v, 'qv': qv, 'tb': tb, 'tq': tq, 'tc': tc, 'source': 'native'})
        p = c
    return rows


def _to_api(r):
    return [r['t'], str(r['o']), str(r['h']), str(r['l']), str(r['c']), str(r['v']), r['ct'], str(r['qv']), r['tc'] if r['tc'] is not None else 0, str(r['tb']), str(r['tq']), '0']


class WS2TaxonomyAndLifecycleTests(unittest.TestCase):
    def test_taxonomy_separates_coin_rwa_gold_index_and_delisted(self):
        ex = {'symbols': [
            {'symbol': 'BTCUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'underlyingSubType': ['PoW'], 'onboardDate': 1567969200000},
            {'symbol': 'PAXGUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'underlyingSubType': ['RWA'], 'onboardDate': 1700000000000},
            {'symbol': 'CFGUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'underlyingSubType': ['RWA'], 'onboardDate': 1710000000000},
            {'symbol': 'BTCDOMUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'INDEX', 'underlyingSubType': [], 'onboardDate': 1620000000000},
            {'symbol': 'OLDUSDT', 'status': 'SETTLING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'underlyingSubType': [], 'onboardDate': 1600000000000},
        ]}
        tickers = [
            {'symbol': 'BTCUSDT', 'quoteVolume': '1000000000'},
            {'symbol': 'PAXGUSDT', 'quoteVolume': '50000000'},
            {'symbol': 'CFGUSDT', 'quoteVolume': '1000000'},
            {'symbol': 'BTCDOMUSDT', 'quoteVolume': '2000000'},
        ]
        tax = mc.parse_universe_taxonomy(ex, tickers, top_n=2, pinned=('BTCUSDT',))
        self.assertEqual(tax['eligible_coin'], ['BTCUSDT', 'CFGUSDT', 'PAXGUSDT'])
        self.assertEqual(tax['coin_pure'], ['BTCUSDT'])
        self.assertEqual(tax['coin_rwa'], ['CFGUSDT', 'PAXGUSDT'])
        self.assertEqual(tax['coin_rwa_gold'], ['PAXGUSDT'])
        self.assertEqual(tax['index_symbols'], ['BTCDOMUSDT'])
        self.assertEqual(tax['delisted_symbols'], ['OLDUSDT'])
        self.assertTrue(tax['metadata']['BTCUSDT']['in_top50_turnover'])
        self.assertFalse(tax['metadata']['CFGUSDT']['in_top50_turnover'])
        self.assertEqual(len(tax['universe_hash']), 64)

    def test_relisting_resets_unrelated_history_and_delisting_preserves_rows(self):
        with tempfile.TemporaryDirectory() as td:
            cache = mc.MarketCache(Path(td) / 'market_cache_v2.sqlite')
            ex1 = {'symbols': [
                {'symbol': 'ABCUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1000},
                {'symbol': 'DELUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 2000},
            ]}
            tax1 = mc.parse_universe_taxonomy(ex1)
            cache.sync_contract_taxonomy(tax1)
            base_rows = _gen_15m(0, 16)
            cache.upsert_klines('ABCUSDT', '15m', base_rows, 'COIN', 'native')
            cache.upsert_klines('DELUSDT', '15m', base_rows, 'COIN', 'native')

            # ABCUSDT relisted with new onboardDate; DELUSDT delisted
            ex2 = {'symbols': [
                {'symbol': 'ABCUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 999999},
                {'symbol': 'DELUSDT', 'status': 'SETTLING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 2000},
            ]}
            changes = cache.sync_contract_taxonomy(mc.parse_universe_taxonomy(ex2))
            self.assertEqual(len(changes['relisted']), 1)
            self.assertEqual(changes['relisted'][0]['symbol'], 'ABCUSDT')
            self.assertEqual(cache.load_klines('ABCUSDT', '15m'), [])
            self.assertIn('DELUSDT', changes['delisted_marked'])
            self.assertEqual(cache.get_meta('DELUSDT', '15m')['status'], 'delisted')
            # Delisted rows preserved for historical replay
            self.assertEqual(len(cache.load_klines('DELUSDT', '15m')), 16)


class WS2AggregationSpliceAndSnapshotTests(unittest.TestCase):
    def test_15m_to_1h_and_4h_aggregation_and_trade_count_semantics(self):
        # Start 1 bar after a 4h boundary (partial leading edge) and end 2 bars past a 4h boundary (partial trailing edge)
        t0 = STEP_4H + STEP_15M
        rows = _gen_15m(t0, 15 + 16 + 2, tc_base=100)
        cutoff = rows[-1]['ct']
        agg_4h, skipped_4h = mc.aggregate_15m_to_lane(rows, '4h', cutoff)
        self.assertEqual(len(agg_4h), 1)
        self.assertEqual(agg_4h[0]['t'], 2 * STEP_4H)
        self.assertEqual(agg_4h[0]['tc'], sum(r['tc'] for r in rows[15:31]))
        self.assertEqual(len(skipped_4h), 2)  # partial leading 15/16 + trailing 2/16

        agg_1h, _ = mc.aggregate_15m_to_lane(rows, '1h', cutoff)
        self.assertTrue(all(r['source'] == 'agg_15m' and r['tc'] is not None for r in agg_1h))

        # Missing legacy trade_count on any bar in bucket -> bucket tc must remain None (never 0)
        rows_missing_tc = [dict(r) for r in rows]
        rows_missing_tc[20]['tc'] = None
        agg_null, _ = mc.aggregate_15m_to_lane(rows_missing_tc, '4h', cutoff)
        self.assertIsNone(agg_null[0]['tc'])

        # Reject interior gap and duplicate timestamps in splice
        dup_agg = agg_4h + [agg_4h[0]]
        spliced, info = mc.splice_higher_lane([], dup_agg, '4h', cutoff)
        self.assertEqual(info['status'], 'invalid')
        self.assertEqual(info['reason'], 'duplicate_agg_timestamps')

        gapped = [agg_1h[0], agg_1h[2]]
        spliced_g, info_g = mc.splice_higher_lane([], gapped, '1h', cutoff)
        self.assertEqual(info_g['status'], 'invalid')
        self.assertEqual(info_g['reason'], 'missing_duplicate_or_unordered_bars')

    def test_splice_parity_with_exact_trade_count_and_structural_outputs(self):
        # 40 full 4h bars built from 640 15m bars with exact trade_count
        rows_15m = _gen_15m(0, 40 * 16, tc_base=5)
        cutoff = rows_15m[-1]['ct']
        native_4h, _ = mc.aggregate_15m_to_lane(rows_15m, '4h', cutoff)
        for r in native_4h:
            r['source'] = 'native'
        tail_agg, _ = mc.aggregate_15m_to_lane(rows_15m[30 * 16:], '4h', cutoff)
        spliced, sp = mc.splice_higher_lane(native_4h, tail_agg, '4h', cutoff)
        self.assertEqual(sp['status'], 'ok')
        self.assertEqual(sp['native_prefix_bars'], 30)
        self.assertEqual(sp['aggregated_tail_bars'], 10)
        parity = mc.verify_splice_parity(native_4h, spliced, '4h', cutoff)
        self.assertTrue(parity['parity_ok'], parity)
        # Perturb trade_count -> must fail exact int parity
        bad_spliced = [dict(r) for r in spliced]
        bad_spliced[-1]['tc'] += 1
        bad_parity = mc.verify_splice_parity(native_4h, bad_spliced, '4h', cutoff)
        self.assertFalse(bad_parity['parity_ok'])
        self.assertEqual(bad_parity['mismatches'].get('tc'), 1)

    def test_per_series_watermark_stale_higher_lane_repair_and_1d_schedule(self):
        with tempfile.TemporaryDirectory() as td:
            cache = mc.MarketCache(Path(td) / 'market_cache_v2.sqlite')
            ex = {'symbols': [
                {'symbol': 'BTCUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1},
                {'symbol': 'ETHUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1},
            ]}
            tax = mc.parse_universe_taxonomy(ex)
            # Seed BTC up to bar 80, ETH only up to bar 64 (different watermarks!)
            rows15 = _gen_15m(0, 80, tc_base=1)
            cutoff = rows15[-1]['ct']
            btc_1h, _ = mc.aggregate_15m_to_lane(rows15[:64], '1h', rows15[63]['ct'])
            btc_4h, _ = mc.aggregate_15m_to_lane(rows15[:64], '4h', rows15[63]['ct'])
            cache.sync_contract_taxonomy(tax)
            # BTC has current 15m (80 bars), STALE 1h/4h (64 bars) -> must repair higher lanes even though 15m is current!
            cache.upsert_klines('BTCUSDT', '15m', rows15, 'COIN', 'native', expected_depth=64)
            cache.upsert_klines('BTCUSDT', '1h', btc_1h, 'COIN', 'native', expected_depth=16)
            cache.upsert_klines('BTCUSDT', '4h', btc_4h, 'COIN', 'native', expected_depth=4)
            # ETH lags behind on 15m (only 64 bars)
            cache.upsert_klines('ETHUSDT', '15m', rows15[:64], 'COIN', 'native', expected_depth=64)
            cache.upsert_klines('ETHUSDT', '1h', btc_1h, 'COIN', 'native', expected_depth=16)
            cache.upsert_klines('ETHUSDT', '4h', btc_4h, 'COIN', 'native', expected_depth=4)

            calls = []
            def fake_get(path, params, tag=''):
                calls.append((params['symbol'], params['interval'], params['startTime'], params['endTime']))
                sym = params['symbol']; iv = params['interval']; st = params['startTime']; en = params['endTime']
                if iv == '15m':
                    return [_to_api(r) for r in rows15 if st <= r['t'] <= en]
                if iv == '1d':
                    step = STEP_1D
                    return [[t, '100', '102', '99', '101', '10', t + step - 1, '1010', 5, '5', '505', '0'] for t in range(st, en + 1, step) if t + step - 1 <= cutoff]
                step = core.IV_MS[iv]
                src = _gen_15m(0, 80, tc_base=1)
                agg, _ = mc.aggregate_15m_to_lane(src, iv, cutoff)
                return [_to_api(r) for r in agg if st <= r['t'] <= en]

            client = Mock()
            client.stopped = False
            client.attempts = 0
            client.get.side_effect = fake_get

            summary = mc.sync_cache_with_client(
                cache, client, tax, cutoff,
                depths={'1d': 1, '4h': 5, '1h': 20, '15m': 80},
                workers=1,
            )
            self.assertEqual(summary['ok_symbols'], 2)
            self.assertEqual(summary['lane_actions']['15m'].get('current'), 1)  # BTC untouched
            self.assertEqual(summary['lane_actions']['15m'].get('incremental'), 1)  # ETH caught up
            self.assertEqual(summary['lane_actions']['4h'].get('repaired_from_15m'), 2)
            self.assertEqual(summary['lane_actions']['1h'].get('repaired_from_15m'), 2)
            # Confirm BTC 15m was NOT refetched (per-series watermark!)
            self.assertFalse(any(s == 'BTCUSDT' and iv == '15m' for s, iv, _, _ in calls))
            # Confirm ETH 15m started near its own watermark (bar 63 overlap), not bar 0
            eth15_calls = [st for s, iv, st, _ in calls if s == 'ETHUSDT' and iv == '15m']
            self.assertTrue(eth15_calls and eth15_calls[0] == 63 * STEP_15M)
            # Confirm benchmark 1D was refreshed independently
            self.assertIn('BTCUSDT', summary['benchmark_1d'])

    def test_immutable_evidence_snapshot_survives_cache_repair_and_prune(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = mc.MarketCache(root / 'state' / 'market_cache_v2.sqlite')
            ex = {'symbols': [{'symbol': 'BTCUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1}]}
            cache.sync_contract_taxonomy(mc.parse_universe_taxonomy(ex))
            rows = _gen_15m(0, 40, tc_base=10)
            cutoff = rows[29]['ct']  # leave bars 30..39 as "future" bars in cache later
            cache.upsert_klines('BTCUSDT', '15m', rows, 'COIN', 'native')

            run_dir = root / 'runs' / 'run-snap-1'
            man = mc.export_evidence_snapshot(
                cache, run_dir, 'run-snap-1', ['BTCUSDT'], ['15m'], cutoff,
                eligible_count=1, universe_hash='uhash', analytical_depths={'15m': 20},
                snapshots={'ticker24h': {'observed_ms': cutoff + 500, 'data': []}},
            )
            snap_sha_before = man['evidence_snapshot']['sha256']
            self.assertEqual(man['evidence_snapshot']['kline_rows'], 20)  # analytical depth respected!
            self.assertTrue(mc.verify_snapshot(run_dir)['valid'])

            # Mutate and prune operational cache heavily
            cache.prune_to_retention({'15m': 5})
            cache.upsert_klines('BTCUSDT', '15m', _gen_15m(0, 10, base=999.0), 'COIN', 'native')

            # Immutable snapshot MUST remain byte-identical and valid!
            check = mc.verify_snapshot(run_dir)
            self.assertTrue(check['valid'])
            self.assertEqual(check['sha256'], snap_sha_before)
            self.assertEqual(check['kline_rows'], 20)
            # No WAL sidecars alongside immutable snapshot
            self.assertFalse((run_dir / 'evidence_snapshot.sqlite-wal').exists())
            # Exported CSV mirror also respects analytical depth, independent of buffer
            mirror_dir = root / 'mirror'
            cache.export_csv_mirror(['BTCUSDT'], ['15m'], rows[29]['ct'], mirror_dir, analytical_depths={'15m': 10})
            self.assertLessEqual(len(core.load_klines_csv(str(mirror_dir / 'klines_BTCUSDT_15m.csv'))), 10)
            # Allow TemporaryDirectory cleanup on Windows for chmod 0o444 file
            os.chmod(run_dir / 'evidence_snapshot.sqlite', 0o666)

    @unittest.skipUnless(HOST_WP_B_DIR.is_dir() and HOST_WP_B_PARITY.is_file(), 'Retained 517-symbol host fixture unavailable')
    def test_production_full_depth_splice_regression_517_symbols(self):
        ref_meta = json.loads(HOST_WP_B_PARITY.read_text(encoding='utf-8'))
        cutoff_ms = ref_meta['cutoff_ms']
        csv_4h_files = sorted(HOST_WP_B_DIR.glob('klines_*_4h.csv'))
        self.assertEqual(len(csv_4h_files), ref_meta['eligible_symbols'])
        passed = 0
        failures = []
        for p4 in csv_4h_files:
            sym = p4.stem[len('klines_'):-len('_4h')]
            p15 = HOST_WP_B_DIR / f'klines_{sym}_15m.csv'
            nat4 = core.load_klines_csv(str(p4))
            nat15 = core.load_klines_csv(str(p15))
            agg4, _ = mc.aggregate_15m_to_lane(nat15, '4h', cutoff_ms)
            spliced, sp = mc.splice_higher_lane(nat4, agg4, '4h', cutoff_ms)
            if sp.get('status') != 'ok':
                failures.append((sym, sp))
                continue
            par = mc.verify_splice_parity(nat4, spliced, '4h', cutoff_ms, rel_tol=1e-12, abs_tol=1e-12)
            if not par['parity_ok']:
                failures.append((sym, par))
                continue
            passed += 1
        self.assertEqual(failures, [], f'{len(failures)} failures, sample: {failures[:3]}')
        self.assertEqual(passed, ref_meta['eligible_symbols'])


if __name__ == '__main__':
    unittest.main()
