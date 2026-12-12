import copy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from researcher.contracts import ContractError, digest, encode
from researcher.core import make_pack
from researcher.replay import OfflineClient, ReplayAPI, SyntheticScreen, offline_price_coverage, synthetic_6b
from researcher.replay_archive import fingerprint, make_archive, reproduce_archive, run_capture, source_snapshot
from researcher.screening import PartitionEngine, RequestBudget, closed_cutoff
from researcher.settings import load_config


def source_for(bars):
    tail = bars[-1]
    source_hash = digest(encode(bars).encode())
    return {'native_symbol': tail.native_symbol, 'timeframe': tail.timeframe,
            'cutoff': tail.end, 'source_response_sha256': source_hash,
            'receipt': {'received_at_utc': tail.received_at, 'response_sha256': source_hash}}


class OfflineArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_config()
        source = synthetic_6b()
        snapshot = source_snapshot(source[0], source[2])
        cls.report, cls.graph = run_capture(cls.config, source)
        cls.archive = make_archive(cls.config, snapshot, cls.report, cls.graph)

    def write(self, directory, archive):
        path = Path(directory) / 'archive.json'
        path.write_text(encode(archive, compact=True), encoding='utf-8')
        return path

    def test_source_round_trip_and_recomputed_outputs(self):
        payload = self.archive['payload']
        sample = next(s for s in payload['source']['samples']
                      if s['symbol'] == 'CONTROLUSDT' and s['timeframe'] == '1h')
        bars = sample['bars']
        self.assertEqual(sample['source']['source_response_sha256'], digest(encode(bars).encode()))
        self.assertEqual(bars[-1]['volume_units'], 'BASE_ASSET_AND_USDT_QUOTE')
        self.assertEqual(bars[-1]['available_at'], bars[-1]['received_at'])
        close = float(bars[-1]['close'])
        self.assertEqual(close, 104.5)
        pack = next(p for p in payload['expected']['packs'] if p['timeframe'] == '1h')
        self.assertEqual(float(pack['measurements']['CONTROLUSDT']['values']['close']), close)
        for full, reduced in zip(payload['pre_reduction_graph']['selected_analytical_engine'],
                                 payload['expected']['selected_research'], strict=True):
            self.assertEqual((full['native_symbol'], full['timeframe']),
                             (reduced['native_symbol'], reduced['timeframe']))
            methods = full['analytical_engine']['methods']
            compact = reduced['analytical_engine']['methods']
            for original, projection in zip(methods, compact, strict=True):
                self.assertEqual(projection['method_id'], original['method_id'])
                self.assertEqual(projection['value_sha256'], digest(encode(original['value']).encode()))
                self.assertNotIn('value', projection)
            for original, projection in zip(full['analytical_engine']['families'],
                                            reduced['analytical_engine']['families'], strict=True):
                self.assertEqual(projection['ordered_event_ids'], [e['id'] for e in original['timeline']])
        with TemporaryDirectory() as tmp:
            path = self.write(tmp, self.archive)
            result = reproduce_archive(self.config, path)
        self.assertEqual(result['status'], 'REPRODUCED_OFFLINE_OUTPUTS')
        self.assertFalse(result['trade_authorization'])

    def test_corrupt_incomplete_and_false_reproduction_are_rejected(self):
        cases = (
            ('modified_record', lambda p: p['source']['samples'][0]['bars'][0].update(close='101'),
             False, 'OFFLINE_ARCHIVE_INTEGRITY'),
            ('source_hash', lambda p: p['source']['samples'][0]['source'].update(source_response_sha256='bad'),
             True, 'OFFLINE_ARCHIVE_SOURCE_HASH'),
            ('missing_original_record', lambda p: p['source']['samples'].pop(0),
             True, 'OFFLINE_ARCHIVE_OUTPUT_MISMATCH'),
            ('missing_metadata', lambda p: p['source']['samples'][0]['source']['receipt'].pop('received_at_utc'),
             True, 'OFFLINE_ARCHIVE_INPUT'),
            ('duplicate_sample', lambda p: p['source']['samples'].append(p['source']['samples'][0]),
             True, 'OFFLINE_ARCHIVE_DUPLICATE_SAMPLE'),
            ('incomplete_archive', lambda p: p.pop('source'), True, 'OFFLINE_ARCHIVE_INTEGRITY'),
            ('incorrect_expected_output', lambda p: p['expected']['packs'][0]['measurements'].clear(),
             True, 'OFFLINE_ARCHIVE_OUTPUT_MISMATCH'),
            ('wrong_implementation', lambda p: p.update(implementation_sha256='wrong'),
             True, 'OFFLINE_ARCHIVE_VERSION'),
        )
        with TemporaryDirectory() as tmp:
            for case, mutate, rehash, error in cases:
                with self.subTest(case=case):
                    archive = copy.deepcopy(self.archive)
                    mutate(archive['payload'])
                    if rehash:
                        archive['sha256'] = fingerprint(archive['payload'])
                    with self.assertRaisesRegex(ContractError, error):
                        reproduce_archive(self.config, self.write(tmp, archive))
            path = self.write(tmp, self.archive)
            for data, error in ((b'\xff', 'OFFLINE_ARCHIVE_INTEGRITY'),
                                (b'{"payload":{},"payload":{}}', 'DUPLICATE_JSON_KEY')):
                path.write_bytes(data)
                with self.assertRaisesRegex(ContractError, error):
                    reproduce_archive(self.config, path)

    def test_graph_limit_preserves_sources_and_verifies_regenerated_detail(self):
        snapshot = self.archive['payload']['source']
        with patch('researcher.replay_archive.GRAPH_BYTES', 0):
            archive = make_archive(self.config, snapshot, self.report, self.graph)
        payload = archive['payload']
        self.assertEqual(payload['source'], snapshot)
        self.assertEqual(payload['pre_reduction_graph'], {})
        self.assertEqual(payload['graph_sections_requiring_recomputation'], sorted(self.graph))
        with TemporaryDirectory() as tmp:
            result = reproduce_archive(self.config, self.write(tmp, archive))
        self.assertEqual(result['graph_sections_recomputed_from_inputs'], sorted(self.graph))

    def test_private_input_is_rejected_before_export(self):
        snapshot = copy.deepcopy(self.archive['payload']['source'])
        snapshot['provenance']['api_key'] = 'SYNTHETIC_TEST_PLACEHOLDER'
        with self.assertRaisesRegex(ContractError, 'OFFLINE_ARCHIVE_PRIVATE_CONTENT'):
            make_archive(self.config, snapshot, self.report, self.graph)

    def test_missing_and_invalid_histories_preserve_healthy_rows(self):
        api, _, sources, at, provenance = synthetic_6b()
        api.samples.pop(('BTCUSDT', '15m'))
        key = 'ETHUSDT', '15m'
        bars = list(api.samples[key][0])
        bars[0] = replace(bars[0], volume_units='UNRECOGNIZED')
        api.samples[key] = bars, source_for(bars)
        report, _ = run_capture(self.config, (api, OfflineClient(), sources, at, provenance))
        coverage = report['offline_price_coverage']
        self.assertEqual(coverage['scope_status'], 'PARTIAL')
        self.assertEqual(coverage['by_timeframe']['15m']['processed'], 1)
        self.assertEqual(coverage['by_timeframe']['15m']['rejected'], {'ETHUSDT': 'INVALID_VOLUME_UNITS'})
        self.assertEqual(coverage['by_timeframe']['15m']['unavailable'], {'BTCUSDT': 'OFFLINE_SOURCE_UNAVAILABLE'})
        self.assertEqual(coverage['by_timeframe']['1h']['processed'], 3)
        self.assertEqual(report['costs']['http_requests'], 0)

    def test_empty_inventory_is_blocked_and_duplicates_are_invalid(self):
        api, _, sources, at, provenance = synthetic_6b()
        for instruments, reason in [((), 'OFFLINE_INPUT_EMPTY'),
                                    ((api.instruments[0], api.instruments[0]), 'INVENTORY_MEMBERSHIP')]:
            with self.subTest(reason=reason):
                replay = ReplayAPI(at=at, mode='SYNTHETIC', instruments=instruments,
                                   samples={}, inventory_hash='SYNTHETIC')
                sources.screen_source = SyntheticScreen(replay)
                report, _ = run_capture(self.config, (replay, OfflineClient(), sources, at, provenance))
                self.assertEqual(report['offline_price_coverage']['scope_status'], 'BLOCKED')
                self.assertIn({'phase': 'scan', 'code': reason}, report['source_faults'])


class OfflineCoverageTests(unittest.TestCase):
    def test_completion_uses_exact_authorized_lanes(self):
        for timeframes in (('15m','1h'), ('15m','1h','4h')):
            report = {'inventory':{'source_total_rows':1}, 'packs':[
                {'timeframe':tf,'evaluated_symbols':['TESTUSDT']} for tf in timeframes]}
            self.assertEqual(offline_price_coverage(report, object(), timeframes=timeframes)['scope_status'],
                             'COMPLETE')
            report['packs'].pop()
            self.assertEqual(offline_price_coverage(report, object(), timeframes=timeframes)['scope_status'],
                             'PARTIAL')

    def test_variable_size_and_existing_request_limit(self):
        api, _, _, at, _ = synthetic_6b()
        template = api.instruments[0]
        baseline = api.samples['BTCUSDT', '1h'][0]
        for count, limit, expected in [(3, 26, 3), (399, 26, 399), (400, 26, 400),
                                       (401, 26, 401), (401, 8, 400)]:
            with self.subTest(count=count, limit=limit):
                names = [f'FIXTURE{i:04}USDT' for i in range(count)]
                instruments = tuple(replace(template, native_symbol=n) for n in names)
                # Use a complete non-financial synthetic measurement history.
                samples = {(n, '1h'): ([replace(b, native_symbol=n) for b in baseline], {}) for n in names}
                source = SyntheticScreen(ReplayAPI(at=at, mode='SYNTHETIC', instruments=instruments,
                                                   samples=samples, inventory_hash='SYNTHETIC'))
                pack = make_pack('1h', names, ['close'])
                inventory = source.api.inventory()
                engine = PartitionEngine(source, RequestBudget(limit, interval_seconds=0))
                result = engine.run(inventory, pack, closed_cutoff(at, '1h'))
                report = {'inventory': {**inventory.report(), 'source_total_rows': count}, 'packs': [result]}
                coverage = offline_price_coverage(report, source)['by_timeframe']['1h']
                self.assertEqual(coverage['processed'], expected)
                self.assertEqual(len(coverage['deferred']), count - expected)
                self.assertEqual(set(coverage['deferred'].values()),
                                 {'REQUEST_BUDGET_EXHAUSTED'} if count > expected else set())
                self.assertEqual(coverage['status'], 'COMPLETE' if count == expected else 'PARTIAL')
