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
                return []

        c = core.BoundedClient(T(), max_attempts=10)
        # Mid-bar endTime (not aligned to 1h boundary) must NOT memoize.
        p_mid = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3600_000 + 12345}
        c.get('/fapi/v1/klines', p_mid)
        c.get('/fapi/v1/klines', dict(p_mid))
        self.assertEqual(len(calls), 2)
        # Aligned bar-close endTime ((end+1) % 3600000 == 0) in the past MUST memoize.
        p_aligned = {'symbol': 'BTCUSDT', 'interval': '1h', 'limit': 2, 'endTime': 3599_999}
        c.get('/fapi/v1/klines', p_aligned)
        c.get('/fapi/v1/klines', dict(p_aligned))
        self.assertEqual(len(calls), 3)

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
        self.assertEqual(c04_handover._V4_LANE_ALIASES['benchmark'], '15m')
        self.assertEqual(c04_handover._V4_LANE_ALIASES['daily'], '1d')
        self.assertNotIn('flow', c04_handover._V4_LANE_ALIASES)
        self.assertNotIn('focus', c04_handover._V4_LANE_ALIASES)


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
            base / 'C04_RESEARCH_GUIDANCE.md': ['RC3 inherited collector evidence', 'quarantined', 'artifact_unqualified'],
            base / 'COLLECTOR_GUIDE.md': ['jackal_market_v3.sqlite3', 'Basis remains an optional'],
            base / 'VISUAL_ANALYST_SKILL.md': ['RC3: A detailed collector card'],
            skills / 'openbot-visual-structure-analyst' / 'SKILL.md': ['RC3: A detailed collector card'],
            skills / 'openbot-integrated-market-research' / 'SKILL.md': ['Basis optional for material gaps'],
        }
        for path, banned in checks.items():
            text = path.read_text(encoding='utf-8')
            for phrase in banned:
                self.assertNotIn(phrase, text, f'{path.name} still contains legacy phrase: {phrase!r}')


if __name__ == '__main__':
    unittest.main()
