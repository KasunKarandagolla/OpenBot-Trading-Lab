"""Behavioral acceptance tests for OpenBot v1.3 WP2 (Analytical Capabilities)."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

RUNTIME_DIR = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from analytical_microstructure import (
    DAY_MS,
    MONDAY_EPOCH_OFFSET_MS,
    WEEK_MS,
    anchored_session_vwap,
    approximate_volume_profile,
    candle_taker_delta_proxy,
    utc_session_anchor_ms,
)
from c03_dossier import assess_handoff_freshness, build_candidate_dossier
import c04_economics as econ
from chart_renderer import render_market_chart


def _make_bars(start_ms: int, count: int, step_ms: int = 3_600_000, base_price: float = 100.0):
    bars = []
    for i in range(count):
        t = start_ms + i * step_ms
        ct = t + step_ms - 1
        # Concentrate volume near 102.0 on bars 10..20 so POC is predictable
        if 10 <= i <= 20:
            o, h, l, c = 101.8, 102.4, 101.6, 102.1
            v = 500.0
            tb = 350.0
        else:
            p = base_price + (i % 7) * 0.8
            o, h, l, c = p, p + 0.6, p - 0.5, p + 0.2
            v = 100.0
            tb = 45.0
        qv = v * c
        tq = tb * c
        bars.append({
            't': t, 'ct': ct,
            'o': o, 'h': h, 'l': l, 'c': c,
            'v': v, 'qv': qv, 'tb': tb, 'tq': tq, 'tc': 100,
        })
    return bars


class TestWP2MicrostructureAndVWAP(unittest.TestCase):
    def test_01_anchored_daily_and_weekly_vwap_exact_and_insufficient_guard(self):
        # Start exactly on Monday 00:00 UTC (2026-12-14T00:00:00Z = 1797206400000)
        mon_utc = MONDAY_EPOCH_OFFSET_MS + 2971 * WEEK_MS
        self.assertEqual(utc_session_anchor_ms(mon_utc + 5 * 3_600_000, 'weekly_utc'), mon_utc)
        self.assertEqual(utc_session_anchor_ms(mon_utc + DAY_MS + 3_600_000, 'daily_utc'), mon_utc + DAY_MS)

        bars = _make_bars(mon_utc, 48, step_ms=3_600_000)  # 48h = Mon + Tue
        cutoff = bars[-1]['ct']
        d_vw = anchored_session_vwap(bars, anchor_kind='daily_utc', cutoff_ms=cutoff)
        w_vw = anchored_session_vwap(bars, anchor_kind='weekly_utc', cutoff_ms=cutoff)
        self.assertEqual(d_vw['status'], 'ok')
        self.assertEqual(w_vw['status'], 'ok')
        self.assertTrue(d_vw['formula_bound'])
        self.assertEqual(d_vw['anchor_start_ms'], mon_utc + DAY_MS)
        self.assertEqual(w_vw['anchor_start_ms'], mon_utc)

        # Window starting AFTER daily anchor must return insufficient (never fake partial day as full daily VWAP)
        partial_bars = bars[26:]  # starts at Tue 02:00 UTC
        d_partial = anchored_session_vwap(partial_bars, anchor_kind='daily_utc', cutoff_ms=cutoff)
        self.assertEqual(d_partial['status'], 'insufficient')
        self.assertIsNone(d_partial['vwap'])

    def test_02_approximate_volume_profile_provenance_and_poc(self):
        mon_utc = MONDAY_EPOCH_OFFSET_MS + 2971 * WEEK_MS
        bars = _make_bars(mon_utc, 40)
        vp = approximate_volume_profile(bars, bins=24, cutoff_ms=bars[-1]['ct'])
        self.assertEqual(vp['status'], 'bar_approximated')
        self.assertNotEqual(vp['status'], 'complete_reconciled')  # Never spoofs G1 Basis VP
        self.assertFalse(vp['tick_reconciled'])
        self.assertEqual(vp['construct_type'], 'bar_approximated_volume_profile')
        self.assertTrue(vp['val'] <= vp['poc'] <= vp['vah'])
        # Heavy volume was concentrated around 101.6-102.4
        self.assertTrue(101.4 <= vp['poc'] <= 102.6)
        self.assertTrue(any('not a tick-reconciled' in lim for lim in vp['limitations']))

    def test_03_candle_taker_delta_proxy_and_cutoff_causality(self):
        mon_utc = MONDAY_EPOCH_OFFSET_MS + 2971 * WEEK_MS
        bars = _make_bars(mon_utc, 30)
        # Cutoff at bar 15 excludes later bars
        cut = bars[15]['ct']
        delta = candle_taker_delta_proxy(bars, window_bars=32, cutoff_ms=cut)
        self.assertEqual(delta['status'], 'bar_approximated')
        self.assertFalse(delta['tick_reconciled'])
        self.assertEqual(delta['bar_count'], 16)
        self.assertEqual(delta['to_close_ms'], cut)
        self.assertGreater(delta['taker_buy_ratio'], 0.5)  # heavy buy bars 10..15 dominate


class TestWP2HonestEconomics(unittest.TestCase):
    def test_04_slippage_only_sensitivity_never_fabricates_fees(self):
        sl = {'status': 'measured', 'notional_usd': 50000.0, 'buy_bps': 4.5, 'sell_bps': 5.5}
        fr = econ.reference_friction('long', sl)  # fee_rt_bps=None, carry=None, spread=None
        # Original total_sensitivity_bps stays None (never invents 8 bps fee!)
        self.assertIsNone(fr['total_sensitivity_bps'])
        self.assertIsNone(fr['fee_assumption_bps_rt'])
        self.assertIn('fee', fr['unknown_components'])
        # New slippage_only_sensitivity is measured and explicit
        so = fr['slippage_only_sensitivity']
        self.assertEqual(so['status'], 'measured')
        self.assertAlmostEqual(so['round_trip_slippage_bps'], 10.0)
        self.assertAlmostEqual(so['round_trip_slippage_pct'], 0.10)
        self.assertTrue(so['excludes_fees_and_carry'])
        # Explicit component status map
        self.assertEqual(fr['component_statuses']['entry_slippage'], 'measured')
        self.assertEqual(fr['component_statuses']['fee'], 'unavailable')

        # Slippage-only adjusted geometry computes net R without fabricating fees
        adj = econ.slippage_only_adjusted_geometry('long', 100.0, 100.0, 98.0, 106.0, fr)
        self.assertEqual(adj['status'], 'measured')
        self.assertTrue(adj['excludes_fees_and_carry'])
        self.assertIsNotNone(adj['slippage_only_net_r'])
        # Gross R = 6 / 2 = 3.0; with 0.10% RT slippage -> (6 - 0.1) / (2 + 0.1) = 5.9 / 2.1 = 2.8095
        self.assertAlmostEqual(adj['slippage_only_net_r']['min'], 5.9 / 2.1, places=4)

    def test_05_unmeasured_slippage_stays_unavailable(self):
        fr = econ.reference_friction('short', {'status': 'unacquired'})
        self.assertEqual(fr['slippage_only_sensitivity']['status'], 'unavailable')
        adj = econ.slippage_only_adjusted_geometry('short', 100.0, 100.0, 102.0, 94.0, fr)
        self.assertEqual(adj['status'], 'unavailable')
        self.assertIsNone(adj['slippage_only_net_r'])


class TestWP2ChartOverlaysDossierAndFreshness(unittest.TestCase):
    def test_06_chart_renderer_approx_overlays_isolated_from_g1_vp_guard(self):
        mon_utc = MONDAY_EPOCH_OFFSET_MS + 2971 * WEEK_MS
        bars = _make_bars(mon_utc, 48)
        cutoff = bars[-1]['ct']
        d_vw = anchored_session_vwap(bars, anchor_kind='daily_utc', cutoff_ms=cutoff)
        vp = approximate_volume_profile(bars, bins=24, cutoff_ms=cutoff)
        with tempfile.TemporaryDirectory() as td:
            out_png = Path(td) / 'test_wp2.png'
            res = render_market_chart(
                bars, out_png, symbol='BTCUSDT', timeframe='1h', cutoff_ms=cutoff,
                vp_profile=vp,  # status='bar_approximated' MUST NOT trigger G1 tick-VP inset
                approx_overlays={
                    'd_vwap': d_vw['vwap'],
                    'approx_poc': vp['poc'],
                    'approx_vah': vp['vah'],
                    'approx_val': vp['val'],
                },
            )
            self.assertTrue(out_png.is_file())
            self.assertGreater(out_png.stat().st_size, 1000)
            price_panel = next(p for p in res['panels'] if p['name'] == 'price')
            keys = {ov['key'] for ov in price_panel['approx_overlays']}
            self.assertIn('d_vwap', keys)
            self.assertIn('approx_poc', keys)
            # Confirm G1 tick-VP inset was NOT rendered from bar_approximated profile
            self.assertFalse(any(p['name'] == 'volume_profile_inset' for p in res['panels']))

    def test_07_compact_candidate_dossier_and_advisory_freshness(self):
        mon_utc = MONDAY_EPOCH_OFFSET_MS + 2971 * WEEK_MS
        bars = _make_bars(mon_utc, 48)
        cutoff = bars[-1]['ct']
        dossier = build_candidate_dossier(
            symbol='BTCUSDT', lane='1h', rows=bars, cutoff_ms=cutoff,
            supporting_handles=['a' * 32, 'b' * 32],
            slippage_summary={'status': 'measured', 'round_trip_slippage_bps': 8.2},
        )
        self.assertEqual(dossier['schema'], 'openbot-c03-candidate-dossier-v1')
        self.assertEqual(dossier['approx_volume_profile']['status'], 'bar_approximated')
        self.assertFalse(dossier['approx_volume_profile']['tick_reconciled'])
        self.assertEqual(len(dossier['supporting_handles']), 2)

        # Freshness telemetry is advisory only (never rejects)
        f_fresh = assess_handoff_freshness(cutoff, cutoff + 5 * 60_000, lane='15m')
        self.assertEqual(f_fresh['freshness_status'], 'fresh')
        self.assertTrue(f_fresh['advisory_only'])
        f_stale = assess_handoff_freshness(cutoff, cutoff + 25 * 60_000, lane='15m')
        self.assertEqual(f_stale['freshness_status'], 'stale_for_tactical')
        self.assertTrue(f_stale['advisory_only'])


if __name__ == '__main__':
    unittest.main()
