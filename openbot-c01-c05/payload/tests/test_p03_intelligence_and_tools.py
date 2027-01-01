"""P03 regression & integration tests: V4 primitives, C03 schemas/batching/cache,
C04 dossier packets/feature cache/lane aliases, DailyBandwidthLedger, guidance consistency.
"""
import inspect
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import analytical_microstructure as am
import c03_acquisition as acq
import c03_dossier
import c03_mcp
import c03_research
import c04_economics
import c04_frozen
import c04_handover
import comp01_core as core
import shared_evidence as se
from c03_evidence import build_manifest_file_hashes, digest, write_json
from test_p01_foundation import _minimal_c03_config


class P03PrimitivesTests(unittest.TestCase):
    def _v4_card(self, symbol, delta_u, total_u, quote_u, vwap_disp, quality='ok'):
        return {
            'symbol': symbol,
            'quality': quality,
            'grid': [2, 3, 1],
            'delta_units': delta_u,
            'delta_fraction': [delta_u, total_u],
            'vwap_fraction': [quote_u, total_u],
            'vwap_price_display': vwap_disp,
        }

    def test_flow_persistence_uses_real_aggregate_card_units_and_rejects_gaps(self):
        cards = [
            {'symbol': 'BTCUSDT', 'start_ms': i * 300_000, 'end_ms': (i+1) * 300_000,
             'status': 'evaluated', 'quality': 'observed_contiguous_not_reconciled',
             'availability_known': True, 'observed_minutes': 5, 'expected_minutes': 5,
             'buy_units': buy, 'sell_units': sell, 'delta_units': buy-sell,
             'grid': [2, 3, 1], 'vwap_fraction': [quote, buy+sell]}
            for i, (buy, sell, quote) in enumerate(((100, 200, 1000), (120, 180, 2000),
                                                  (300, 100, 3000), (200, 200, 6000)))
        ]
        result = am.v4_flow_persistence(cards)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['early_delta_fraction'], -0.266667)
        self.assertEqual(result['recent_delta_fraction'], 0.25)
        self.assertEqual(result['participation_acceleration_ratio'], 3.0)
        for fields in ({'quality': 'stale'}, {'availability_known': False}, {'observed_minutes': 4}):
            self.assertEqual(am.v4_flow_persistence([*cards[:3], dict(cards[3], **fields)])['status'], 'insufficient')
        self.assertEqual(am.v4_flow_persistence([*cards[:3], dict(cards[3], start_ms=1200000, end_ms=1500000)])['status'], 'insufficient')
        missing_quote = am.v4_flow_persistence([*cards[:3], dict(cards[3], vwap_fraction=None)])
        self.assertEqual(missing_quote['status'], 'ok')
        self.assertIsNone(missing_quote['participation_acceleration_ratio'])

    def test_v4_flow_breadth_and_cohorts_exclude_unavailable(self):
        cards = [
            self._v4_card('BTCUSDT', 200, 1000, 5_000_000, 50.0),
            self._v4_card('ETHUSDT', -100, 1000, 2_000_000, 20.0),
            self._v4_card('BADUSDT', 0, 0, 0, None, quality='unavailable'),
        ]
        res = am.v4_flow_breadth(cards, cohorts={'majors': ['BTCUSDT', 'ETHUSDT'], 'empty': ['XYZUSDT']})
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(res['evaluated_symbols'], 2)
        self.assertEqual(res['unevaluated_symbols'], ['BADUSDT'])
        self.assertEqual(res['positive_delta_symbols'], 1)
        self.assertEqual(res['negative_delta_symbols'], 1)
        self.assertAlmostEqual(res['breadth_positive_share'], 0.5)
        self.assertEqual(res['cohorts']['empty']['evaluated_symbols'], 0)
        # Never asserts intent labels
        blob = json.dumps(res).lower()
        for forbidden in ('absorption', 'institutional', 'liquidation_confirmed', 'whales_buying'):
            self.assertNotIn(forbidden, blob)

    def test_v4_delta_displacement(self):
        card = self._v4_card('BTCUSDT', 1000, 5000, 50_000_000, 100.0)
        res = am.v4_delta_displacement(card, 100.0, 102.0)
        self.assertEqual(res['status'], 'ok')
        self.assertAlmostEqual(res['displacement_pct'], 2.0)
        self.assertAlmostEqual(res['delta_quote_usd'], 100.0)
        self.assertAlmostEqual(res['delta_quote_per_pct_displacement'], 50.0)
        bad = am.v4_delta_displacement(card, 0.0, 102.0)
        self.assertEqual(bad['status'], 'invalid')

    def test_poc_migration_velocity_and_lvn_zones(self):
        vel = am.poc_migration_velocity([
            {'end_ms': 0, 'poc': 100.0},
            {'end_ms': 3_600_000, 'poc': 101.0},
        ])
        self.assertEqual(vel['status'], 'ok')
        self.assertAlmostEqual(vel['overall_shift_bps'], 100.0)
        self.assertAlmostEqual(vel['overall_bps_per_hour'], 100.0)

        levels = [
            {'price': 100.0, 'buy_u': 50, 'sell_u': 50},
            {'price': 101.0, 'buy_u': 5, 'sell_u': 5},
            {'price': 102.0, 'buy_u': 4, 'sell_u': 6},
            {'price': 103.0, 'buy_u': 60, 'sell_u': 60},
        ]
        lvn = am.lvn_zones(levels, low_volume_fraction=0.4)
        self.assertEqual(lvn['status'], 'ok')
        self.assertEqual(len(lvn['zones']), 1)
        self.assertEqual(lvn['zones'][0]['price_low'], 101.0)
        self.assertEqual(lvn['zones'][0]['price_high'], 102.0)
        self.assertEqual(lvn['zones'][0]['levels'], 2)

    def test_developing_structure(self):
        rows = [
            {'t': i * 3600_000, 'ct': (i + 1) * 3600_000 - 1, 'o': 100.0, 'h': 104.0 if i < 6 else 101.0,
             'l': 96.0 if i < 6 else 99.0, 'c': 100.5, 'v': 100.0, 'qv': 10000.0, 'tb': 60.0, 'tq': 6000.0}
            for i in range(8)
        ]
        res = am.developing_structure(rows, recent_bars=2)
        self.assertEqual(res['status'], 'ok')
        self.assertLess(res['compression_ratio_recent_prior'], 0.5)
        self.assertTrue(res['inside_prior_range'])

    def test_flow_oi_co_movement_includes_price_change(self):
        flow = [
            {'t': 0, 'delta_quote': 10.0},
            {'t': 3600_000, 'delta_quote': 20.0},
            {'t': 7200_000, 'delta_quote': 30.0},
        ]
        oi = [
            {'t': 0, 'oi': 100.0},
            {'t': 3600_000, 'oi': 105.0},
            {'t': 7200_000, 'oi': 110.0},
        ]
        prices = [
            {'t': 0, 'c': 50.0},
            {'t': 3600_000, 'c': 51.0},
            {'t': 7200_000, 'c': 55.0},
        ]
        res = am.flow_oi_co_movement(flow, oi, price_rows=prices)
        self.assertAlmostEqual(res['price_first'], 50.0)
        self.assertAlmostEqual(res['price_last'], 55.0)
        self.assertAlmostEqual(res['price_change_pct'], 10.0)


class P03DedupAndPositioningTests(unittest.TestCase):
    def test_kline_dedup_requires_aligned_bar_close_boundary(self):
        calls = []

        class T:
            def __call__(self, path, params):
                calls.append(dict(params))
                return [[0, '100', '101', '99', '100', '1', 3599_999, '100', 1, '0.5', '50', '0']]

        c = core.BoundedClient(T(), max_attempts=10)
        # Mid-bar endTime (not aligned to 1h boundary) must NOT memoize.
        p_mid = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3600_000 + 12345}
        c.get('/fapi/v1/klines', p_mid)
        c.get('/fapi/v1/klines', dict(p_mid))
        self.assertEqual(len(calls), 2)
        # Aligned bar-close endTime ((end+1) % 3600000 == 0) in the past with CLOSED bar MUST memoize.
        p_aligned = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3599_999}
        c.get('/fapi/v1/klines', p_aligned)
        c.get('/fapi/v1/klines', dict(p_aligned))
        self.assertEqual(len(calls), 3)

    def test_kline_dedup_rejects_unclosed_malformed_or_empty_responses(self):
        import time as _t
        past_end = 3599_999
        future_ct = int(_t.time() * 1000) + 3_600_000
        for bad_resp in (
            [],  # empty response must not be pinned
            [[0, '1', '1', '1', '1', '1', future_ct, '1', 1, '1', '1', '0']],  # unclosed future bar
            [[0, '1', '1', '1', '1', '1', 12345, '1', 1, '1', '1', '0']],  # misaligned close_time
            [[0, '1', '1']],  # malformed row
        ):
            calls = []

            def _t_fn(path, params, _r=bad_resp, _c=calls):
                _c.append(1)
                return _r

            c = core.BoundedClient(_t_fn, max_attempts=10)
            p = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 1, 'endTime': past_end}
            c.get('/fapi/v1/klines', p)
            c.get('/fapi/v1/klines', dict(p))
            self.assertEqual(len(calls), 2, f'bad response should not be memoized: {bad_resp!r}')

    def test_positioning_watermark(self):
        rows = [{'timestamp': 1000}, {'timestamp': 5000}, {'timestamp': 3000}]
        self.assertEqual(acq.positioning_watermark(rows, 'oi'), 5000)
        self.assertIsNone(acq.positioning_watermark([], 'oi'))
        self.assertIsNone(acq.positioning_watermark(rows, 'unknown_kind'))


class P03EconomicsAndDossierTests(unittest.TestCase):
    def test_settlements_for_horizon_and_fee_source(self):
        s = c04_economics.settlements_for_horizon(10 * 3600_000, 4)
        self.assertEqual(s['settlements_min'], 2)
        self.assertEqual(s['settlements_max'], 3)
        self.assertAlmostEqual(s['settlements_expected'], 2.5)
        exact = c04_economics.settlements_for_horizon(8 * 3600_000, 4)
        self.assertEqual(exact['settlements_min'], 2)
        self.assertEqual(exact['settlements_max'], 2)

        fr = c04_economics.reference_friction(
            'long',
            {'status': 'measured', 'notional_usd': 25000, 'buy_bps': 2.0, 'sell_bps': 2.0},
            fee_rt_bps=8.0,
        )
        self.assertEqual(fr['fee_source'], 'assumed_config')
        self.assertIsNone(fr['verified_account_fees'])

    def test_handover_candidate_packet_shape(self):
        item = {
            'opportunity_id': 'opp_1',
            'symbol': 'BTCUSDT',
            'horizon': '4h',
            'conditional_direction': 'long',
            'thesis': 'test thesis',
            'origin_and_stage': 'early',
            'nearby_references': [{'level': 100.0}],
            'liquidity_positioning_summary': {'oi': {'status': 'evaluated'}},
            'competing_interpretations': ['rival'],
            'reconsideration_conditions': ['break'],
            'remaining_consequential_question': 'volume?',
            'dependency_links': [],
            'cluster_ids': ['CL_MAJORS'],
            'evidence_handles': ['a' * 32],
            'dossier_handles': [],
        }
        pkt = c03_dossier.handover_candidate_packet(item, 'priority', 123456)
        self.assertEqual(pkt['schema'], c03_dossier.PACKET_SCHEMA)
        self.assertEqual(pkt['opportunity_id'], 'opp_1')
        self.assertFalse(pkt['qualified'])
        self.assertEqual(pkt['evidence_handles'], ['a' * 32])

    def test_v4_lane_alias_binding_constants(self):
        self.assertEqual(c04_handover._V4_LANE_ALIASES['profile'], '15m')
        self.assertEqual(c04_handover._V4_LANE_ALIASES['daily'], '1d')
        # benchmark is 1m resolution (NOT structural 15m!)
        self.assertNotIn('benchmark', c04_handover._V4_LANE_ALIASES)
        self.assertEqual(c04_handover._V4_NON_STRUCTURAL_RESOLUTIONS['benchmark'], '1m')
        self.assertEqual(c04_handover._V4_NON_STRUCTURAL_RESOLUTIONS['flow'], '5m')
        self.assertEqual(c04_handover._V4_NON_STRUCTURAL_RESOLUTIONS['focus'], '5m')

    def test_hype_near_zec_synthetic_reference_binding_replay(self):
        # Synthetic replay of HYPE/NEAR/ZEC cross-TF & V4 lane bindings
        # (raw Dec 22 archive files are not present in this repo).
        class FakeReader:
            decision_ms = 2_000_000_000

            def __init__(self, artifacts):
                self._arts = artifacts

            def inspect(self, h):
                return {'eligible': h in self._arts, 'status': 'eligible' if h in self._arts else 'missing'}

            def artifact(self, h):
                return self._arts[h]

        h_hype_prof = '1' * 32
        h_hype_1h = '2' * 32
        h_near_15m = '3' * 32
        h_zec_bench = '4' * 32
        arts = {
            h_hype_prof: {'provenance': {'lane': 'profile', 'cutoff_ms': 1_900_000_000},
                          'rows': [{'symbol': 'HYPEUSDT', 'lane': 'profile', 'poc': 24.5, 'status': 'evaluated'}]},
            h_hype_1h: {'provenance': {'lane': '1h', 'cutoff_ms': 1_900_000_000},
                        'rows': [{'symbol': 'HYPEUSDT', 'lane': '1h', 'swing_low': 25.0, 'status': 'evaluated'}]},
            h_near_15m: {'provenance': {'lane': '15m', 'cutoff_ms': 1_900_000_000},
                         'rows': [{'symbol': 'NEARUSDT', 'lane': '15m', 'level': 5.2, 'status': 'evaluated'}]},
            h_zec_bench: {'provenance': {'lane': 'benchmark', 'cutoff_ms': 1_900_000_000},
                          'rows': [{'symbol': 'ZECUSDT', 'lane': 'benchmark', 'close': 60.0, 'status': 'evaluated'}]},
        }
        rd = FakeReader(arts)
        # HYPE: profile aliases cleanly to 15m structural destination
        b1 = []
        c04_handover._binding({'handle_id': h_hype_prof, 'field': 'rows.0.poc', 'symbol': 'HYPEUSDT', 'lane': '15m'},
                              'hype_dest', 'HYPEUSDT', 24.5, {h_hype_prof}, rd, b1)
        self.assertEqual(b1, [])
        # HYPE: cross-TF 1h obstacle binds cleanly
        b2 = []
        c04_handover._binding({'handle_id': h_hype_1h, 'field': 'rows.0.swing_low', 'symbol': 'HYPEUSDT', 'lane': '1h'},
                              'hype_obs', 'HYPEUSDT', 25.0, {h_hype_1h}, rd, b2)
        self.assertEqual(b2, [])
        # NEAR: 15m structural level binds cleanly
        b3 = []
        c04_handover._binding({'handle_id': h_near_15m, 'field': 'rows.0.level', 'symbol': 'NEARUSDT', 'lane': '15m'},
                              'near_ref', 'NEARUSDT', 5.2, {h_near_15m}, rd, b3)
        self.assertEqual(b3, [])
        # ZEC: benchmark (1m) MUST be rejected when bound as structural 15m!
        b4 = []
        c04_handover._binding({'handle_id': h_zec_bench, 'field': 'rows.0.close', 'symbol': 'ZECUSDT', 'lane': '15m'},
                              'zec_bad', 'ZECUSDT', 60.0, {h_zec_bench}, rd, b4)
        self.assertEqual(len(b4), 1)
        self.assertIn('1m', b4[0])

    def test_handover_packet_extracts_qualified_measurements_when_reader_supplied(self):
        h_ok = 'a' * 32
        h_bad = 'b' * 32

        class Reader:
            def inspect(self, h):
                return {'eligible': h == h_ok, 'available_ms': 123456, 'status': 'eligible' if h == h_ok else 'quarantined'}

            def artifact(self, h):
                return {'provenance': {'tool': 'batch_measure', 'lane': '4h', 'cutoff_ms': 123400},
                        'rows': [{'symbol': 'BTCUSDT', 'status': 'evaluated', 'lane': '4h',
                                  'poc': 100.5, 'vah': 102.0, 'val': 99.0}]}

        item = {
            'opportunity_id': 'opp_ev', 'symbol': 'BTCUSDT', 'horizon': '4h',
            'evidence_handles': [h_ok, h_bad], 'dossier_handles': [],
        }
        pkt = c03_dossier.handover_candidate_packet(item, 'priority', 123400, reader=Reader())
        self.assertEqual(pkt['packet_kind'], 'evidence_backed_handover_packet')
        self.assertEqual(pkt['qualified_measurement_count'], 1)
        self.assertEqual(pkt['measurement_handles'], [h_ok])
        self.assertEqual(pkt['qualified_measurements'][0]['metrics']['poc'], 100.5)
        self.assertEqual(pkt['ineligible_handles'][0]['handle'], h_bad)
        self.assertFalse(pkt['qualified'])  # still honestly not a full dossier artifact


class P03C03ToolsAndSchemaTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.config = _minimal_c03_config(self.root)
        self.r = c03_research.Research(self.config)

    def tearDown(self):
        self.r.close()
        self.td.cleanup()

    def test_exposed_c03_schemas_match_research_signatures(self):
        from c03_evidence import inspect_table
        for name, (_desc, spec) in c03_mcp.TOOLS.items():
            if name in c03_mcp.RETIRED_TOOLS:
                continue
            self.assertTrue(hasattr(self.r, name), f'missing Research.{name}')
            fn = getattr(self.r, name)
            sig = inspect.signature(fn)
            params = {k: p for k, p in sig.parameters.items() if k != 'self' and p.kind is not inspect.Parameter.VAR_KEYWORD}
            if name == 'inspect_result_table':
                fwd = inspect.signature(inspect_table).parameters
                for k, p in fwd.items():
                    if k != 'obj':
                        params.setdefault(k, p)
            props = set(spec.get('properties', {}).keys())
            req = set(spec.get('required', []))
            # Every property must match a real parameter.
            self.assertEqual(props - set(params), set(), f'{name}: extra schema props {props - set(params)}')
            # Every required schema field must exist in signature.
            self.assertEqual(req - set(params), set(), f'{name}: unknown required {req - set(params)}')
            # Every Python param without a default must be required in schema.
            py_req = {k for k, p in params.items() if p.default is inspect.Parameter.empty}
            self.assertEqual(py_req - req, set(), f'{name}: missing required Python params {py_req - req}')

    def test_retired_tools_hidden_and_rejected_on_call(self):
        listed = c03_mcp.dispatch(self.r, {'method': 'tools/list'})['tools']
        names = {t['name'] for t in listed}
        for retired in c03_mcp.RETIRED_TOOLS:
            self.assertNotIn(retired, names)
            res = c03_mcp.dispatch(self.r, {'method': 'tools/call', 'params': {'name': retired, 'arguments': {}}})
            self.assertTrue(res['isError'])
            self.assertEqual(res['errorCategory'], 'validation')
            self.assertIn('retired', res['content'][0]['text'].lower())
        # Both inputSchema and input_schema exposed.
        for t in listed:
            self.assertEqual(t['inputSchema'], t['input_schema'])

    def test_c03_tool_cli_list_tools_and_capabilities_cache(self):
        cfg_p = self.root / 'cfg.json'
        write_json(cfg_p, self.config)
        cli = str(RUNTIME / 'c03_tool.py')
        out_list = subprocess.run([sys.executable, cli, '--config', str(cfg_p), 'list-tools'],
                                  capture_output=True, text=True, check=True)
        tools = json.loads(out_list.stdout)
        names = {t['name'] for t in tools}
        for retired in c03_mcp.RETIRED_TOOLS:
            self.assertNotIn(retired, names)
        self.assertIn('batch_candidate_bundle', names)
        self.assertIn('input_schema', tools[0])
        self.assertIn('inputSchema', tools[0])

        # First call populates capabilities_cache.json; second hits cache.
        r1 = subprocess.run([sys.executable, cli, '--config', str(cfg_p), 'call', 'capabilities'],
                            capture_output=True, text=True, check=True)
        r2 = subprocess.run([sys.executable, cli, '--config', str(cfg_p), 'call', 'capabilities'],
                            capture_output=True, text=True, check=True)
        self.assertFalse(json.loads(r1.stdout)['capabilities_cached'])
        self.assertTrue(json.loads(r2.stdout)['capabilities_cached'])
        self.assertTrue((Path(self.config['output_dir']) / 'capabilities_cache.json').is_file())

    def test_notionals_usd_coercion_and_actionable_errors(self):
        coerced = c03_mcp.coerce_args('native_l2_depth', {
            'symbol': 'BTCUSDT', 'notionals_usd': ['10000', 25000, '100,000.5'],
            'operating_size_usd': '15000',
        })
        self.assertEqual(coerced['notionals_usd'], [10000.0, 25000.0, 100000.5])
        self.assertEqual(coerced['operating_size_usd'], 15000.0)
        c03_mcp.validate_args(c03_mcp.TOOLS['native_l2_depth'][1], coerced, tool_name='native_l2_depth')

        coerced_json = c03_mcp.coerce_args('native_l2_depth', {
            'symbol': 'BTCUSDT', 'notionals_usd': '[5000, 50000]',
        })
        self.assertEqual(coerced_json['notionals_usd'], [5000.0, 50000.0])

        for bad in (['$10k'], [True], [float('nan')], 'not_json'):
            with self.assertRaises(c03_mcp.ValidationError) as ctx:
                c03_mcp.coerce_args('native_l2_depth', {'symbol': 'BTCUSDT', 'notionals_usd': bad})
            self.assertIn('Example:', str(ctx.exception))

    def test_capabilities_in_instance_cache(self):
        c1 = self.r.capabilities()
        c2 = self.r.capabilities()
        self.assertFalse(c1['capabilities_cached'])
        self.assertTrue(c2['capabilities_cached'])
        self.assertTrue(c2['batch_candidate_bundle_enabled'])
        self.assertTrue(c2['basis_retired'])

    def test_batch_candidate_bundle_isolates_errors(self):
        # Build a two-symbol fixture for per-symbol error isolation.
        base = 1_797_998_400_000
        cutoff = base + 900_000 - 1
        ev = self.root / 'ev2'
        kdir = ev / 'klines'
        kdir.mkdir(parents=True, exist_ok=True)
        entries = []
        for sym in ('BTCUSDT', 'ETHUSDT'):
            kp = kdir / f'klines_{sym}_15m.csv'
            kp.write_text(
                'open_time,open,high,low,close,volume,close_time,quote_volume,trades,taker_buy_base,taker_buy_quote\n'
                f'{base},100.0,101.0,99.0,100.5,9.0,{cutoff},900.0,10,5.0,500.0\n',
                encoding='utf-8',
            )
            entries.append({'symbol': sym, 'lane': '15m', 'file': kp.name, 'sha256': digest(kp)})
        man = {'schema': 'c03-evidence-v1', 'mode': 'live_closed', 'source': 'binance_usdm_klines',
               'run_id': 'p03-bundle', 'cutoff_ms': cutoff, 'history_root': str(kdir),
               'symbols': ['BTCUSDT', 'ETHUSDT'], 'entries': entries}
        mp = ev / 'manifest.json'
        write_json(mp, man)
        rp = ev / 'acquisition_receipt.json'
        write_json(rp, {'schema': 'c03-acquisition-receipt-v1', 'run_id': 'p03-bundle',
                        'mode': 'live_closed', 'archive_reconstruction': False,
                        'cutoff_ms': cutoff, 'manifest_sha256': digest(mp),
                        'acquisition_start_ms': base, 'acquisition_end_ms': base + 900_000,
                        'entries_sha256': build_manifest_file_hashes(man)})
        r2 = c03_research.Research({'run_id': 'p03-bundle', 'manifest': str(mp),
                                    'acquisition_receipt': str(rp), 'output_dir': str(self.root / 'out2')})
        try:
            r2.native = object()  # enable L2 branch
            with mock.patch.object(r2, 'targeted_positioning', return_value={'status': 'ok', 'symbols': ['BTCUSDT', 'ETHUSDT']}), \
                 mock.patch.object(r2, 'native_l2_depth', side_effect=[{'handle': 'a' * 32}, RuntimeError('boom')]):
                res = r2.batch_candidate_bundle(['BTCUSDT', 'ETHUSDT'], include_l2=True)
            self.assertEqual(res['positioning']['status'], 'ok')
            self.assertEqual(res['l2_depth']['BTCUSDT']['handle'], 'a' * 32)
            self.assertEqual(res['l2_depth']['ETHUSDT']['status'], 'error')
            self.assertEqual(res['collector']['status'], 'skipped')
        finally:
            r2.native = None
            r2.close()

    def test_v4_primitives_mcp_dispatch_and_fresh_positioning_fetch(self):
        # 1. v4_primitives exposed & executable through c03_mcp.dispatch
        stored = self.r.store.put(
            [
                {'symbol': 'BTCUSDT', 'status': 'evaluated', 'quality': 'ok', 'grid': [2, 3, 1], 'delta_units': 100,
                 'delta_fraction': [100, 500], 'vwap_fraction': [5_000_000, 500], 'vwap_price_display': 100.0},
            ],
            {'tool': 'collector_cards', 'run_id': self.r.run_id, 'cutoff_ms': self.r.cutoff,
             'manifest_sha256': self.r.evidence.manifest_sha},
        )
        res = c03_mcp.dispatch(self.r, {'method': 'tools/call', 'params': {
            'name': 'v4_primitives', 'arguments': {'op': 'flow_breadth', 'handle': stored['handle']},
        }})
        self.assertFalse(res.get('isError'))
        payload = json.loads(res['content'][0]['text'])
        self.assertEqual(payload['status'], 'ok')
        self.assertEqual(payload['evaluated_symbols'], 1)

        # 2. Fresh positioning acquisition: stale retained history MUST delta-fetch even when len >= limit
        stale_ts = self.r.cutoff - 10 * 3600_000
        old_rows = [{'symbol': 'BTCUSDT', 'timestamp': stale_ts - i * 3600_000, 'sumOpenInterest': '100', 'sumOpenInterestValue': '10000'} for i in range(5)][::-1]
        pdir = self.r.root / 'native_positioning' / 'seed'
        pdir.mkdir(parents=True, exist_ok=True)
        pf = pdir / 'BTCUSDT_oi_1h.json'
        write_json(pf, old_rows)
        rf = pdir / 'response.json'
        write_json(rf, {'rows': old_rows, 'retrieved_ms': stale_ts})
        self.r._index['positioning'] = [{
            'symbol': 'BTCUSDT', 'kind': 'oi', 'period': '1h',
            'file': pf.relative_to(self.r.root).as_posix(), 'sha256': digest(pf),
            'response_file': rf.relative_to(self.r.root).as_posix(), 'response_sha256': digest(rf),
            'available_ms': stale_ts, 'requested_limit': 5,
        }]
        self.r._save_overlay()
        fetch_calls = []
        self.r.native = object()
        new_ts = self.r.cutoff - 60_000
        try:
            def fake_pos(client, symbol, kind, cutoff_ms, limit=100, period=None, start_ms=None):
                fetch_calls.append({'start_ms': start_ms, 'limit': limit})
                return {
                    'rows': [old_rows[-1], {'symbol': 'BTCUSDT', 'timestamp': new_ts, 'sumOpenInterest': '105', 'sumOpenInterestValue': '10500'}],
                    'retrieved_ms': self.r.cutoff,
                }
            with mock.patch.object(acq, 'positioning', side_effect=fake_pos):
                self.r.position_record('BTCUSDT', 'oi', '1h', limit=5, fetch=True)
            self.assertEqual(len(fetch_calls), 1)
            self.assertEqual(fetch_calls[0]['start_ms'], stale_ts)
            # Now retained data IS fresh at cutoff -> second fetch=True MUST NOT hit wire!
            with mock.patch.object(acq, 'positioning', side_effect=fake_pos):
                self.r.position_record('BTCUSDT', 'oi', '1h', limit=5, fetch=True)
            self.assertEqual(len(fetch_calls), 1)
        finally:
            self.r.native = None

    def test_c04_settlements_tool_and_retention_pruner(self):
        import c04_tool_schema
        import c04_retention
        self.assertIn('settlements', c04_tool_schema.SCHEMAS)
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td)
            import os as _os
            for idx, name in enumerate(('r1_old', 'r2_mid', 'r3_new')):
                d = runs / name / 'native_histories'
                d.mkdir(parents=True)
                (d / 'a.csv').write_text('1,2,3\n', encoding='utf-8')
                (runs / name / 'C03_RESEARCH.md').write_text('keep', encoding='utf-8')
                _os.utime(runs / name, (1_700_000_000 + idx * 100, 1_700_000_000 + idx * 100))
            dry = c04_retention.prune_diagnostic_artifacts(runs, keep_latest=2, dry_run=True)
            self.assertEqual(dry['status'], 'dry_run')
            self.assertEqual(len(dry['candidates']), 1)
            self.assertTrue((runs / dry['candidates'][0]['run_id'] / 'native_histories').is_dir())
            pruned = c04_retention.prune_diagnostic_artifacts(runs, keep_latest=2, dry_run=False)
            self.assertEqual(pruned['status'], 'pruned')
            self.assertFalse((runs / pruned['candidates'][0]['run_id'] / 'native_histories').exists())
            self.assertTrue((runs / pruned['candidates'][0]['run_id'] / 'C03_RESEARCH.md').is_file())


class P03DailyBandwidthLedgerTests(unittest.TestCase):
    def test_wal_sqlite_idempotent_and_honest_coverage(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'bw.sqlite3'
            led = se.DailyBandwidthLedger(db)
            now = 1_800_000_000_000
            # Verify WAL journal mode.
            conn = sqlite3.connect(str(db))
            mode = conn.execute('PRAGMA journal_mode;').fetchone()[0]
            conn.close()
            self.assertEqual(mode.lower(), 'wal')

            # Record native run twice — idempotent, must NOT double-count.
            led.record_run_native('run1', {'bytes_rx_total': 10_000}, ts_ms=now)
            led.record_run_native('run1', {'bytes_rx_total': 12_000}, ts_ms=now)
            # Estimated row must NOT enter total_measured_bytes.
            led.record_bytes('llm', 999_999, bytes_basis='estimated', ts_ms=now)
            # Stored V4 row should be superseded when live v4_summary is passed.
            led.record_bytes('collector_v4', 50_000, bytes_basis='measured', window_ms=se.DAY_MS, ts_ms=now)
            led.record_llm_call('c03', 'discovery', model='test-model', prompt_tokens=100,
                                completion_tokens=50, latency_ms=250.0, estimated_usd=0.01, ts_ms=now)

            s = led.rolling_summary(
                window_ms=se.DAY_MS, now_ms=now,
                v4_summary={'rx_bytes': 1_000_000, 'window_ms': se.DAY_MS},
            )
            self.assertEqual(s['collector_v4_rx_bytes'], 1_000_000)
            self.assertEqual(s['native_rx_bytes'], 12_000)
            self.assertIsNone(s['llm_bytes'])
            self.assertEqual(s['total_measured_bytes'], 1_012_000)
            self.assertAlmostEqual(s['total_measured_mb'], 1.012)
            self.assertAlmostEqual(s['total_measured_mib'], round(1_012_000 / 1_048_576, 6))
            self.assertEqual(s['unmeasured_sources'], ['llm_bytes'])
            self.assertFalse(s['coverage_complete'])
            self.assertTrue(s['comparable_windows'])
            self.assertIsNotNone(s['fraction_of_target'])
            self.assertEqual(s['bytes_basis_by_source']['llm'], 'estimated')
            self.assertEqual(s['llm_telemetry']['calls'], 1)
            self.assertEqual(s['llm_telemetry']['prompt_tokens_total'], 100)
            self.assertAlmostEqual(s['llm_telemetry']['estimated_usd_total'], 0.01)


class P03GuidanceConsistencyTests(unittest.TestCase):
    def test_modernized_docs_have_no_legacy_v3_or_active_basis_directives(self):
        base = RUNTIME
        skills = RUNTIME.parent / 'skills'
        checks = {
            base / 'C01_INTELLIGENCE_ADDENDUM.md': ['Affirmative Benchmark Basis', 'Use Basis only'],
            base / 'C02_GUIDANCE.md': ['Collector or Basis outages'],
            base / 'C03_RESEARCH_GUIDANCE.md': ['Basis remains optional'],
            base / 'C04_RESEARCH_GUIDANCE.md': ['RC3 inherited collector evidence', 'quarantined', 'artifact_unqualified', 'profile`/`benchmark'],
            base / 'C04_DRAFT_CONTRACT.md': ['`profile` and `benchmark` map to `15m`'],
            base / 'COLLECTOR_GUIDE.md': ['jackal_market_v3.sqlite3', 'Basis remains an optional', 'profile`/`benchmark'],
            base / 'VISUAL_ANALYST_SKILL.md': ['RC3: A detailed collector card'],
            base / 'METHOD_LENSES.md': ['supplementary orderflow_read'],
            base / 'REASONING_EXAMPLES.md': ['basis_profile'],
            base / 'SKILL.md': ['Basis supplement:'],
            base / 'SKILL.template.md': ['Basis optional for material gaps'],
            base.parent.parent / 'SKILL.template.md': ['Basis is first-class'],
            base / 'BASIS_SPECIALIST_GUIDE.md': [],
            base / 'COLLECTOR_V3_CONTRACT.md': [],
            base.parent / 'c01' / 'runtime' / 'skills' / 'openbot-market-context' / 'SKILL.md': ['optional Basis client'],
            skills / 'openbot-visual-structure-analyst' / 'SKILL.md': ['RC3: A detailed collector card'],
            skills / 'openbot-integrated-market-research' / 'SKILL.md': ['Basis optional for material gaps'],
            skills / 'openbot-opportunity-research' / 'SKILL.md': ['profile`/`benchmark'],
        }
        for path, banned in checks.items():
            text = path.read_text(encoding='utf-8')
            for phrase in banned:
                self.assertNotIn(phrase, text, f'{path.name} still contains legacy phrase: {phrase!r}')
        self.assertIn('RETIRED', (base / 'BASIS_SPECIALIST_GUIDE.md').read_text(encoding='utf-8'))
        self.assertIn('SUPERSEDED BY COLLECTOR V4', (base / 'COLLECTOR_V3_CONTRACT.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
