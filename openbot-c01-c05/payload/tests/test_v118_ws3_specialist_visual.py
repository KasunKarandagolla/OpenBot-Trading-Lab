"""Workstream 3 tests: specialist profile segment composition, fixed Pillow renderer,
visual analyst skill loading, neutral C1 isolation, C2 adjudication, and non-fatal fallback.
"""
import copy
import sys
import tempfile
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import comp01_core as core
import profile_segments as ps
import chart_renderer as cr
import visual_worker as vw

STEP_15M = core.IV_MS['15m']
STEP_1H = core.IV_MS['1h']
STEP_1D = core.IV_MS['1d']


def _seg(start, end, bins, width=10, origin=0, venue='binance', market='futures',
         symbol='BTCUSDT', lifecycle='BTCUSDT:1', punit='USDT', vunit='BTC',
         complete=True, truncated=False, capped=False, handle='h1'):
    return {
        'venue': venue, 'market': market, 'symbol': symbol, 'lifecycle_key': lifecycle,
        'start_ms': start, 'end_ms': end, 'price_unit': punit, 'volume_unit': vunit,
        'bin_origin': origin, 'bin_width': width, 'bins': bins,
        'source_handle': handle, 'provider_complete': complete,
        'truncated': truncated, 'capped': capped,
    }


def _make_bars(count, start=0, step=STEP_1H, base=43000.0):
    bars = []
    p = base
    for i in range(count):
        t = start + i * step
        o = p
        c = p + (35.0 if i % 2 == 0 else -22.0)
        h = max(o, c) + 25.0
        l = min(o, c) - 20.0
        v = 100.0 + (i % 5) * 15.0
        qv = v * ((o + c) / 2.0)
        tb = v * (0.55 if i % 2 == 0 else 0.45)
        tq = qv * (0.55 if i % 2 == 0 else 0.45)
        bars.append({'t': t, 'ct': t + step - 1, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v, 'qv': qv, 'tb': tb, 'tq': tq})
        p = c
    return bars


class WS3ProfileCompositionTests(unittest.TestCase):
    def test_store_and_compose_contiguous_subsegments_with_exact_integer_coarsening(self):
        # Three contiguous 5m provider-complete subsegments inside one 15m native candle!
        t0 = 1797450000000
        with tempfile.TemporaryDirectory() as td:
            store = ps.ProfileSegmentStore(Path(td) / 'specialist_segments.sqlite')
            # First two at width=5, third at width=10 -> coarsen cleanly to width=10!
            store.save_segment(_seg(t0, t0 + 300000, [[100, 2, 1], [105, 3, 2]], width=5, origin=0, handle='h_5a'))
            store.save_segment(_seg(t0 + 300000, t0 + 600000, [[100, 1, 2], [110, 4, 1]], width=5, origin=0, handle='h_5b'))
            store.save_segment(_seg(t0 + 600000, t0 + 900000, [[110, 5, 3], [120, 1, 1]], width=10, origin=0, handle='h_5c'))
            loaded = store.query_segments('binance', 'futures', 'BTCUSDT', 'BTCUSDT:1', t0, t0 + 900000)
            self.assertEqual(len(loaded), 3)

            # Without native_ref -> provider_complete_unreconciled, POC/VAL/VAH withheld!
            unrec = ps.compose_volume_profile(loaded, native_ref=None, target_bin_width=10)
            self.assertEqual(unrec['status'], 'provider_complete_unreconciled')
            self.assertTrue(unrec['quarantined'])
            for k in ('poc', 'val', 'vah'):
                self.assertNotIn(k, unrec)

            # Matching 15m native candle totals: buy=2+3+1+4+5+1=16, sell=1+2+2+1+3+1=10, total=26
            rec = ps.compose_volume_profile(
                loaded,
                native_ref={'start_ms': t0, 'end_ms': t0 + 900000, 'buy': 16.0, 'sell': 10.0, 'total': 26.0, 'ref_handle': 'nat15m'},
                target_bin_width=10,
            )
            self.assertEqual(rec['status'], 'complete_reconciled')
            self.assertFalse(rec['quarantined'])
            self.assertEqual(rec['total'], 26.0)
            self.assertEqual(rec['poc'], 110.0)  # bin 110 has 4+1+5+3=13 vs bin 100 has 2+1+3+2+1+2=11 vs bin 120 has 2
            self.assertIn('val', rec)
            self.assertIn('vah', rec)
            self.assertTrue(all(r['status'] == 'evaluated' for r in rec['rows']))

            # Discrepant native ref -> quarantine!
            disc = ps.compose_volume_profile(
                loaded,
                native_ref={'start_ms': t0, 'end_ms': t0 + 900000, 'buy': 17.0, 'sell': 10.0, 'total': 27.0, 'ref_handle': 'bad'},
                target_bin_width=10,
            )
            self.assertEqual(disc['status'], 'provider_complete_discrepant')
            self.assertTrue(disc['quarantined'])
            for k in ('poc', 'val', 'vah'):
                self.assertNotIn(k, disc)

    def test_composition_rejects_all_invalid_cases(self):
        base = _seg(0, 300000, [[100, 1, 1]], handle='a')
        # Overlapping
        self.assertEqual(ps.compose_volume_profile([base, _seg(240000, 540000, [[100, 1, 1]], handle='b')])['reason'], 'overlapping_segments')
        # Gapped
        self.assertEqual(ps.compose_volume_profile([base, _seg(360000, 660000, [[100, 1, 1]], handle='b')])['reason'], 'gapped_segments')
        # Wrong venue / market / symbol / lifecycle / unit
        for field, bad_val in [('venue', 'okx'), ('market', 'spot'), ('symbol', 'ETHUSDT'), ('lifecycle_key', 'BTCUSDT:2'), ('price_unit', 'EUR'), ('volume_unit', 'contracts')]:
            bad = copy.deepcopy(_seg(300000, 600000, [[100, 1, 1]], handle='b'))
            bad[field] = bad_val
            self.assertEqual(ps.compose_volume_profile([base, bad])['reason'], 'mismatched_venue_market_symbol_lifecycle_or_units')
        # Incomplete / capped / truncated
        self.assertEqual(ps.compose_volume_profile([base, _seg(300000, 600000, [[100, 1, 1]], complete=False)])['reason'], 'segment_not_provider_complete')
        self.assertEqual(ps.compose_volume_profile([base, _seg(300000, 600000, [[100, 1, 1]], capped=True)])['reason'], 'segment_capped_or_truncated')
        self.assertEqual(ps.compose_volume_profile([base, _seg(300000, 600000, [[100, 1, 1]], truncated=True)])['reason'], 'segment_capped_or_truncated')
        # Incompatible non-integer grid coarsening
        self.assertEqual(ps.compose_volume_profile([base, _seg(300000, 600000, [[105, 1, 1]], width=7, origin=0)])['reason'], 'incompatible_bin_width_non_integer_coarsening')
        # Misaligned origin
        self.assertEqual(ps.compose_volume_profile([base, _seg(300000, 600000, [[103, 1, 1]], width=10, origin=3)])['reason'], 'misaligned_bin_origin')


class WS3ChartRendererAndVisualWorkerTests(unittest.TestCase):
    def test_renderer_oi_units_zoomed_vp_inset_withheld_vp_and_1d_default(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            bars_1h = _make_bars(96, start=1797100000000, step=STEP_1H)
            cutoff = bars_1h[-1]['ct']
            oi_qty = [{'ts': b['ct'], 'qty': 80000.0 - i * 10.0} for i, b in enumerate(bars_1h)]
            oi_notional = [{'ts': b['ct'], 'notional': (80000.0 - i * 10.0) * b['c']} for i, b in enumerate(bars_1h)]
            vp_ok = {
                'status': 'complete_reconciled',
                'start_ms': bars_1h[-2]['t'],
                'end_ms': bars_1h[-1]['ct'] + 1,
                'bucket_size': 10.0,
                'poc': bars_1h[-1]['c'],
                'val': bars_1h[-1]['c'] - 15.0,
                'vah': bars_1h[-1]['c'] + 15.0,
                'rows': [
                    {'price': bars_1h[-1]['c'] - 20.0, 'buy': 5.0, 'sell': 8.0, 'volume': 13.0},
                    {'price': bars_1h[-1]['c'] - 10.0, 'buy': 12.0, 'sell': 10.0, 'volume': 22.0},
                    {'price': bars_1h[-1]['c'], 'buy': 30.0, 'sell': 25.0, 'volume': 55.0},
                    {'price': bars_1h[-1]['c'] + 10.0, 'buy': 15.0, 'sell': 14.0, 'volume': 29.0},
                    {'price': bars_1h[-1]['c'] + 20.0, 'buy': 4.0, 'sell': 6.0, 'volume': 10.0},
                ],
            }
            meta = cr.render_market_chart(
                bars_1h, out / 'btc_1h.png',
                symbol='BTCUSDT', timeframe='1h', cutoff_ms=cutoff,
                oi_series=oi_qty, oi_unit='BTC', oi_notional_series=oi_notional, vp_profile=vp_ok,
            )
            self.assertTrue((out / 'btc_1h.png').is_file())
            self.assertEqual(meta['oi_unit'], 'BTC')
            self.assertLess(meta['oi_pct_chg'], 0.0)  # falling BTC OI qty preserved despite price rising!
            self.assertTrue(meta['vp_rendered'])
            self.assertTrue(meta['vp_meta']['separate_scale'])
            self.assertTrue(meta['vp_meta']['labels_non_overlapping'])
            self.assertFalse(meta['footprint_rendered'])  # gated off unless qualified

            # Discrepant VP MUST be withheld from rendering
            vp_bad = {**vp_ok, 'status': 'provider_complete_discrepant'}
            meta_bad = cr.render_market_chart(
                bars_1h, out / 'btc_1h_badvp.png',
                symbol='BTCUSDT', timeframe='1h', cutoff_ms=cutoff,
                oi_series=oi_qty, oi_unit='BTC', vp_profile=vp_bad,
            )
            self.assertFalse(meta_bad['vp_rendered'])
            self.assertIsNone(meta_bad['vp_meta'])

            # 1D strategic chart omits session VWAP & CVD by default; masking supported
            bars_1d = _make_bars(60, start=1792000000000, step=STEP_1D)
            meta_1d = cr.render_market_chart(
                bars_1d, out / 'case_a_1d.png',
                symbol='BTCUSDT', timeframe='1d', cutoff_ms=bars_1d[-1]['ct'],
                mask_ticker='Case_A',
            )
            self.assertEqual(meta_1d['display_symbol'], 'Case_A')
            self.assertTrue(meta_1d['masked'])
            panel_names = [p['name'] for p in meta_1d['panels']]
            self.assertNotIn('candle_aggregate_cvd', panel_names)

            # Neutral C1 packet strips thesis keys and includes skill
            dirty_meta = {**meta, 'thesis': 'bullish breakout', 'ranking': 1, 'entry': 43000, 'c01_prose': 'leading'}
            pkt = vw.build_neutral_c1_packet([dirty_meta, meta_1d])
            self.assertEqual(pkt['skill_name'], 'openbot-visual-structure-analyst')
            self.assertIn('Visual Regime', pkt['skill_text'])
            self.assertTrue(pkt['isolation_guarantees']['thesis_omitted'])
            self.assertEqual(set(pkt['isolation_guarantees']['stripped_forbidden_keys']), {'thesis', 'ranking', 'entry', 'c01_prose'})
            self.assertNotIn('bullish breakout', str(pkt['charts']))

            # Non-fatal worker failure fallback
            fallback = vw.run_visual_worker_safe(pkt, lambda p: (_ for _ in ()).throw(RuntimeError('worker offline')))
            self.assertTrue(fallback['non_fatal'])
            self.assertEqual(fallback['status'], 'unavailable_fallback_numerical')

            # Valid C1 output & C2 adjudication
            good_c1 = (
                "Visual Regime & Location: Rotating inside range.\n"
                "Stage, Maturity & Visible Obstacles: Mid-range developing.\n"
                "Participation, Auction & Positioning Read: Base OI falling.\n"
                "Cross-Timeframe Tension: 1H reclaim vs 1D range.\n"
                "Primary Visual Interpretation vs. Strongest Rival: Unresolved.\n"
                "Visual Limits & Uncertainties: No orderbook depth."
            )
            res_ok = vw.run_visual_worker_safe(pkt, lambda p: good_c1)
            self.assertEqual(res_ok['status'], 'ok')
            adj = vw.record_c2_adjudication(
                'OI divergence', 'C1 noted falling OI qty', [{'check': 'oi:1h', 'pct': -1.2}],
                'confirmed', ['handle_oi_1h'], notes='Verified directly against BTC sumOpenInterest.',
            )
            self.assertEqual(adj['verdict'], 'confirmed')


if __name__ == '__main__':
    unittest.main()
