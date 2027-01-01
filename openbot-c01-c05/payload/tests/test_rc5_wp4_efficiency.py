"""RC5 WP4 tests: batched scenario economics, compact evidence-linked dossiers,
read-cache dedup, stage telemetry, A5 specialist audit reconciliation,
liquidity-relative priority context, candidate differentiation, and
OI/flow temporal decomposition.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c01_c02_context as ctx12
import c01_digest
import c03_dossier
import c03_research
import c03_tool
import c04_context
import c04_economics
import c04_tool
import c04_tool_schema
import c05_semantics as sem


class TestWP4BatchedEconomics(unittest.TestCase):
    def test_schema_and_tool_spec_registered(self):
        self.assertIn('evaluate_scenarios_batch', c04_tool_schema.SCHEMAS)
        spec_names = [n for n, _d in c04_tool.TOOL_SPECS]
        self.assertIn('evaluate_scenarios_batch', spec_names)

    def test_spread_error_messages_are_actionable(self):
        with self.assertRaises(ValueError) as ctx:
            c04_economics.reference_friction(
                'long',
                {'status': 'measured', 'notional_usd': 25000, 'buy_bps': 2.0, 'sell_bps': 2.0},
                extra_spread_bps=1.0,
                slippage_includes_spread=True,
            )
        msg = str(ctx.exception)
        self.assertIn('would double count spread', msg)
        self.assertIn('extra_spread_bps=null', msg)

        with self.assertRaises(ValueError) as ctx2:
            c04_economics.reference_friction(
                'long',
                {'status': 'measured', 'notional_usd': 25000, 'buy_bps': 2.0, 'sell_bps': 2.0},
                extra_spread_bps=1.0,
                slippage_includes_spread=None,
            )
        self.assertIn('spread semantics unknown', str(ctx2.exception))
        self.assertIn('slippage_includes_spread=false', str(ctx2.exception))

    def test_batch_parity_with_c05_semantics_and_isolated_errors(self):
        batch = c04_economics.evaluate_scenarios_batch([
            {
                'id': 'cand_a',
                'symbol': 'AAAUSDT',
                'direction': 'long',
                'entry_low': 100.0,
                'entry_high': 102.0,
                'intended_entry': 101.0,
                'invalidation': 98.0,
                'stop_level': 97.5,
                'targets': [{'id': 'tp1', 'level': 108.0}, {'id': 'tp2', 'level': 115.0}],
                'target_allocations': [0.4, 0.6],
                'entry_role': 'maker',
                'exit_role': 'taker',
                'slippage': {'status': 'measured', 'notional_usd': 20000, 'buy_bps': 2.0, 'sell_bps': 3.0},
                'slippage_includes_spread': True,
                'funding': {'rate_pct': 0.01, 'cadence_hours': 8, 'horizon_ms': 16 * 3600_000},
                'notional_usd': 10000.0,
                'max_dollar_risk_usd': 250.0,
            },
            {
                'id': 'bad_one',
                'symbol': 'BADUSDT',
                'direction': 'long',
                'entry_low': 105.0,
                'entry_high': 100.0,  # reversed
                'invalidation': 98.0,
            },
        ])
        self.assertEqual(batch['schema'], 'openbot-c04-scenario-batch-v1')
        self.assertEqual(batch['semantics_source'], 'c05_semantics')
        self.assertEqual(batch['scenario_count'], 2)
        self.assertEqual(batch['ok_count'], 1)
        self.assertEqual(batch['error_count'], 1)
        self.assertFalse(batch['scoring_applied'])
        self.assertIsNone(batch['verified_account_fees'])

        ok_res = batch['results'][0]
        self.assertEqual(ok_res['status'], 'ok')
        self.assertEqual(ok_res['stop_source'], 'stop_level')
        self.assertEqual(len(ok_res['target_scenarios']), 2)
        self.assertGreaterEqual(len(ok_res['comparative_entries']), 2)
        self.assertIsNotNone(ok_res['c05_semantics_economics']['sizing_at_max_risk'])

        # Direct parity check against c05_semantics.scenario_economics
        expected = sem.scenario_economics(
            direction='long',
            entry=101.0,
            stop=97.5,
            targets_=[108.0, 115.0],
            allocations=[0.4, 0.6],
            notional_usd=10000.0,
            entry_role='maker',
            exit_role='taker',
            maker_bps=sem.DEFAULT_MAKER_BPS,
            taker_bps=sem.DEFAULT_TAKER_BPS,
            slippage_bps=2.5,
            funding_bps=ok_res['carry']['cost_bps'],
        )
        self.assertAlmostEqual(ok_res['c05_semantics_economics']['net_r'], expected['net_r'], places=9)
        self.assertAlmostEqual(ok_res['c05_semantics_economics']['loss_at_stop_usd'], expected['loss_at_stop_usd'], places=9)
        self.assertEqual(batch['results'][1]['status'], 'error')

    def test_batch_rejects_bad_target_allocations_loudly(self):
        batch = c04_economics.evaluate_scenarios_batch([
            {
                'id': 'bad_alloc',
                'direction': 'long',
                'entry_low': 10.0,
                'entry_high': 10.5,
                'invalidation': 9.5,
                'targets': [11.0, 12.0],
                'target_allocations': [0.7, 0.5],  # > 1.0
            }
        ])
        self.assertEqual(batch['error_count'], 1)
        self.assertIn('target_allocations', batch['results'][0]['error'])

    def test_backward_compat_single_calculators_unchanged(self):
        g = c04_economics.geometry('short', 100.0, 102.0, 105.0, [{'id': 't1', 'level': 92.0}])
        self.assertTrue(g['risk_positive_entire_region'])
        c = c04_economics.carry_sensitivity('short', 0.01, 8, 3)
        self.assertAlmostEqual(c['cost_bps'], -3.0)


class TestWP4DossiersLiquidityAndDifferentiation(unittest.TestCase):
    def test_liquidity_context_is_relative_no_universal_50k_gate(self):
        slip = {
            'status': 'measured',
            'spread_bps': 2.0,
            'tiers': [
                {
                    'notional_usd': 5000.0,
                    'is_operating_size': True,
                    'buy': {'coverageRatio': 1.0, 'fullyCoveredByObservedDepth': True, 'adverseSlippageBpsFromMid': 3.0},
                    'sell': {'coverageRatio': 1.0, 'fullyCoveredByObservedDepth': True, 'adverseSlippageBpsFromMid': 4.0},
                    'fully_covered_both_sides': True,
                    'round_trip_slippage_bps_illustration': 7.0,
                },
                {
                    'notional_usd': 50000.0,
                    'is_operating_size': False,
                    'buy': {'coverageRatio': 0.6, 'fullyCoveredByObservedDepth': False, 'adverseSlippageBpsFromMid': None},
                    'sell': {'coverageRatio': 1.0, 'fullyCoveredByObservedDepth': True, 'adverseSlippageBpsFromMid': 18.0},
                    'fully_covered_both_sides': False,
                    'round_trip_slippage_bps_illustration': None,
                },
            ],
        }
        small = c03_dossier.assess_liquidity_context(slip, reference_notional_usd=5000.0, atr_pct=2.0)
        self.assertEqual(small['status'], 'measured')
        self.assertTrue(small['fully_covered_both_sides'])
        self.assertFalse(small['universal_threshold_applied'])
        self.assertAlmostEqual(small['slippage_to_atr_pct'], 3.5)

        large = c03_dossier.assess_liquidity_context(slip, reference_notional_usd=50000.0, atr_pct=2.0)
        self.assertEqual(large['status'], 'insufficient_depth')
        self.assertFalse(large['fully_covered_both_sides'])
        self.assertFalse(large['universal_threshold_applied'])

    def test_candidate_differentiation_ticker_agnostic(self):
        cands = [
            {'symbol': 'AAAUSDT', 'conditional_direction': 'long', 'horizon': '4h', 'cluster_ids': ['c1']},
            {'symbol': 'BBBUSDT', 'conditional_direction': 'long', 'horizon': '4h', 'cluster_ids': ['c1']},
            {'symbol': 'CCCUSDT', 'conditional_direction': 'short', 'horizon': '4h', 'cluster_ids': ['c2']},
        ]
        corr = {('AAAUSDT', 'BBBUSDT'): 0.86, ('AAAUSDT', 'CCCUSDT'): 0.12, ('BBBUSDT', 'CCCUSDT'): -0.08}
        out = c03_dossier.assess_candidate_differentiation(cands, corr)
        by_sym = {r['symbol']: r for r in out['candidates']}
        self.assertEqual(by_sym['AAAUSDT']['differentiation_label'], 'high_peer_overlap')
        self.assertEqual(by_sym['CCCUSDT']['differentiation_label'], 'relatively_decoupled')
        self.assertFalse(out['scoring_applied'])

    def test_compact_packet_extracts_batch_values_and_drilldown(self):
        h_bm = '1' * 32

        class Reader:
            def inspect(self, h):
                return {'eligible': True, 'available_ms': 2000, 'status': 'eligible'}

            def artifact(self, h):
                return {
                    'provenance': {'tool': 'batch_measure', 'lane': '4h', 'cutoff_ms': 1000},
                    'rows': [{'symbol': 'ZZZUSDT', 'lane': '4h', 'status': 'evaluated', 'values': {'rrp4_32': 12.5, 'eff16': 0.42}}],
                }

        item = {'opportunity_id': 'o1', 'symbol': 'ZZZUSDT', 'horizon': '4h', 'evidence_handles': [h_bm], 'dossier_handles': []}
        pkt = c03_dossier.handover_candidate_packet(item, 'priority', 1000, reader=Reader())
        self.assertEqual(pkt['qualified_measurement_count'], 1)
        m = pkt['qualified_measurements'][0]
        self.assertEqual(m['metrics']['values']['rrp4_32'], 12.5)
        self.assertEqual(m['drill_down_ref']['handle_id'], h_bm)
        self.assertIn('liquidity_context', pkt)


class TestWP4CacheAndTelemetry(unittest.TestCase):
    def test_frozen_cli_results_survive_live_clock_and_registry_changes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            live = root / 'live'
            live.mkdir()
            registry = live / 'live_evidence_registry.json'
            registry.write_text('{}', encoding='utf-8')
            snapshot = root / 'evidence_snapshot.sqlite'
            sealed_bytes = b'sealed fixture bytes'
            snapshot.write_bytes(sealed_bytes)
            (root / 'run_manifest.json').write_text('{}', encoding='utf-8')
            cfg = {'output_dir': d, 'snapshot_dir': d, 'snapshot_sha256': hashlib.sha256(sealed_bytes).hexdigest(),
                   'live_output_dir': str(live), 'run_id': 'cache_scope', 'decision_ms': 100}
            args = {'symbol': 'BTCUSDT', 'lane': '1h', 'bars': 4}
            key, _ = c04_tool._read_cache_lookup(cfg, 'frozen_bars', args)
            c04_tool._read_cache_store(cfg, key, 'frozen_bars', 'frozen result')
            cfg['decision_ms'] = 200
            registry.write_text('{"new":1}', encoding='utf-8')
            self.assertEqual(c04_tool._read_cache_lookup(cfg, 'frozen_bars', args), (key, 'frozen result'))
            before = snapshot.stat()
            snapshot.write_bytes(b'X' + sealed_bytes[1:])
            os.utime(snapshot, ns=(before.st_atime_ns, before.st_mtime_ns))
            new_key, result = c04_tool._read_cache_lookup(cfg, 'frozen_bars', args)
            self.assertNotEqual(new_key, key)
            self.assertIsNone(result)

    def test_read_cache_hits_for_pinned_immutable_reads_and_skips_live(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = {
                'run_id': 'r1',
                'cutoff_ms': 1000,
                'decision_ms': 2000,
                'handover_sha256': 'a' * 64,
                'pinned_registry_sha256': 'b' * 64,
                'snapshot_sha256': 'c' * 64,
                'output_dir': td,
            }
            # Live tool must never cache
            ck_live, hit_live = c04_tool._read_cache_lookup(cfg, 'live_price_and_bars', {'symbol': 'AAAUSDT'})
            self.assertIsNone(ck_live)
            self.assertIsNone(hit_live)

            # Pinned artifact read caches cleanly
            ck, hit = c04_tool._read_cache_lookup(cfg, 'artifact', {'handle_id': 'd' * 32, 'symbol': 'AAAUSDT'})
            self.assertIsNotNone(ck)
            self.assertIsNone(hit)
            c04_tool._read_cache_store(cfg, ck, 'artifact', '{"ok":true}')
            ck2, hit2 = c04_tool._read_cache_lookup(cfg, 'artifact', {'handle_id': 'd' * 32, 'symbol': 'AAAUSDT'})
            self.assertEqual(ck2, ck)
            self.assertEqual(hit2, '{"ok":true}')

            # Trace summary tracks stages and never invents LLM cost
            c04_tool._append_trace(cfg, 'artifact', False, None, 12.0, 11, {'handle_id': 'd' * 32, 'symbol': 'AAAUSDT'}, cache_hit=False)
            c04_tool._append_trace(cfg, 'artifact', False, None, 1.0, 11, {'handle_id': 'd' * 32, 'symbol': 'AAAUSDT'}, cache_hit=True)
            c04_tool._append_trace(cfg, 'evaluate_scenarios_batch', False, None, 3.0, 500, {'scenarios': [{}]}, cache_hit=False)
            summ = c04_tool.summarize_tool_trace(Path(td) / 'c04_tool_trace.jsonl')
            self.assertEqual(summ['total_calls'], 3)
            self.assertEqual(summ['cache_hits'], 1)
            self.assertEqual(summ['duplicate_calls'], 1)
            self.assertIn('evidence_retrieval', summ['by_stage'])
            self.assertIn('local_compute', summ['by_stage'])
            self.assertIsNone(summ['llm_usage']['estimated_usd'])
            self.assertEqual(summ['llm_usage']['usage_source'], 'unavailable_from_openbot_host')

    def test_c03_trace_summary(self):
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / 'c03_tool_trace.jsonl'
            tp.write_text('\n'.join([
                json.dumps({'ts_ms': 1000, 'tool': 'batch_measure', 'elapsed_ms': 250.0, 'output_bytes': 1200, 'is_error': False, 'is_duplicate_query': False, 'cache_hit': False}),
                json.dumps({'ts_ms': 2000, 'tool': 'native_l2_depth', 'elapsed_ms': 100.0, 'output_bytes': 800, 'is_error': False, 'is_duplicate_query': False, 'cache_hit': False}),
            ]) + '\n', encoding='utf-8')
            s = c03_tool.summarize_c03_trace(tp)
            self.assertEqual(s['total_calls'], 2)
            self.assertIn('local_compute', s['by_stage'])
            self.assertIn('native_acquisition', s['by_stage'])
            self.assertIsNone(s['llm_usage']['estimated_usd'])


class TestWP4A5AuditAndTemporalDecomposition(unittest.TestCase):
    def test_reconcile_specialist_audit_dedups_and_stays_honest(self):
        r = object.__new__(c03_research.Research)
        h_disc = '1' * 32
        h_l2 = '2' * 32
        h_drv = '3' * 32
        h_dos = '4' * 32
        raw_audit = {
            'responsibilities': [
                {'scope': 'run', 'family': 'volume_profile', 'status': 'omitted_or_unsubstantiated', 'handles': []},
                {'scope': 'run', 'family': 'footprint', 'status': 'omitted_or_unsubstantiated', 'handles': []},
                {'scope': 'run', 'family': 'independent_discovery', 'status': 'omitted_or_unsubstantiated', 'handles': []},
                {'scope': 'run', 'family': 'order_book', 'status': 'attempts_present_but_review_missing', 'handles': [h_l2, h_l2]},
                {'scope': 'run', 'family': 'derivatives', 'status': 'attempts_present_but_review_missing', 'handles': [h_drv] * 10},
            ],
            'attempts': [
                {'handle': h_drv, 'family': 'derivatives', 'symbol': 'AAAUSDT', 'status': 'evaluated'},
                {'handle': h_drv, 'family': 'derivatives', 'symbol': 'AAAUSDT', 'status': 'evaluated'},
            ],
        }
        disc_receipt = {'audit': {'valid': True, 'coverage_verified': True, 'coverage': {'4h': {'handles': [h_disc]}}}}
        bound = {
            h_l2: {'tool': 'native_l2_depth'},
            h_drv: {'tool': 'targeted_positioning'},
            h_dos: {'tool': 'candidate_dossier'},
        }
        rec = r._reconcile_specialist_audit(raw_audit, discovery_receipt=disc_receipt, bound=bound, specialist_review=None, collector_enabled=False)
        by_fam = {e['family']: e for e in rec['responsibilities']}
        self.assertEqual(by_fam['independent_discovery']['status'], 'verified_via_independent_discovery_receipt')
        self.assertEqual(by_fam['independent_discovery']['handles'], [h_disc])
        self.assertEqual(by_fam['order_book']['status'], 'acquired_and_bound_in_report')
        self.assertFalse(by_fam['order_book']['explicit_specialist_review_supplied'])
        self.assertEqual(by_fam['derivatives']['handles'], [h_drv])
        self.assertEqual(len(rec['attempts']), 1)
        # Never fabricates tick-level profile or footprint!
        self.assertEqual(by_fam['volume_profile']['status'], 'bar_proxy_only_not_tick_reconciled')
        self.assertFalse(by_fam['volume_profile']['tick_reconciled'])
        self.assertEqual(by_fam['footprint']['status'], 'candle_delta_proxy_only_not_tick_reconciled')
        self.assertFalse(by_fam['footprint']['tick_reconciled'])

    def test_oi_flow_temporal_decomposition_and_digest_divergence(self):
        dec = ctx12.compute_oi_flow_temporal_decomposition(
            [
                {'from_ms': 0, 'to_ms': 1000, 'oi_qty_pct': 2.5, 'oi_usd_pct': 2.9},
                {'from_ms': 1000, 'to_ms': 2000, 'oi_qty_pct': -0.9, 'oi_usd_pct': 1.6},
                {'from_ms': 2000, 'to_ms': 3000, 'oi_qty_pct': 1.0, 'oi_usd_pct': 1.0},  # post-cutoff excluded
            ],
            [
                {'from_ms': 0, 'to_ms': 1000, 'delta_pct': -2.8},
                {'from_ms': 1000, 'to_ms': 2000, 'delta_pct': 1.1},
            ],
            cutoff_ms=2000,
        )
        self.assertEqual(dec['slice_count'], 2)
        self.assertEqual(dec['tension_slice_count'], 2)
        self.assertEqual(dec['oi_qty_vs_usd_divergent_count'], 1)
        self.assertEqual(dec['slices'][0]['relation'], 'oi_up_delta_negative')
        self.assertTrue(dec['slices'][1]['oi_qty_vs_usd_divergent'])

        dig = c01_digest.build_digest(
            universe={'premium_summary': {'funding_by_interval': {}}},
            primary={},
            broad={},
            spot={},
            oi={'XXXUSDT': {'4h': {'status': 'ok', 'last_timestamp_ms': 2000, 'changes': {'last_1': {'quantity_pct': -0.94, 'usd_pct': 1.66, 'cadence_matches_expected': True}}}}},
            funding={},
            watermarks={},
        )
        divs = dig['positioning']['oi_qty_usd_divergences']
        self.assertEqual(len(divs), 1)
        self.assertEqual(divs[0]['symbol'], 'XXXUSDT')
        self.assertEqual(divs[0]['window'], 'last_1')


if __name__ == '__main__':
    unittest.main()
