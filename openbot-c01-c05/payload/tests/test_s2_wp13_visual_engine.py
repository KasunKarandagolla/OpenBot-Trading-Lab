"""WP13 tests: Matplotlib (Agg) microstructure visual engine, sidecars, cache & blind analyst receipts."""
import json
from pathlib import Path

import pytest
from PIL import Image

from analytical_microstructure import (
    CHART_EVIDENCE_SCHEMA,
    build_chart_evidence_contract,
    sample_chart_evidence_fixture,
)
from c04_visual_receipts import store_microstructure_receipt
from chart_renderer import (
    MICROSTRUCTURE_RENDERER_VERSION,
    MICROSTRUCTURE_SIDECAR_SCHEMA,
    compute_chart_cache_key,
    format_adaptive_price,
    render_market_chart,
    render_microstructure_chart,
)
from visual_worker import (
    build_blind_analyst_receipt,
    build_neutral_c1_packet,
)


def _make_ohlcv(start_ms, count=24, step_ms=900_000, base_price=95000.0, amplitude=25.0):
    bars = []
    p = base_price
    for i in range(count):
        t = start_ms + i * step_ms
        drift = (i % 5 - 2) * (amplitude * 0.28)
        o = p
        c = p + drift
        h = max(o, c) + amplitude * 0.35
        l = min(o, c) - amplitude * 0.30
        bars.append({
            't': t,
            'ct': t + step_ms - 1,
            'o': o,
            'h': h,
            'l': l,
            'c': c,
            'v': 120.0 + (i % 7) * 18.0,
            'qv': (120.0 + (i % 7) * 18.0) * c,
            'tb': 65.0 + (i % 4) * 8.0,
        })
        p = c
    return bars


def _base_qualified_card(symbol, lane, start_ms, end_ms, grid, **extra):
    card = {
        'symbol': symbol,
        'lane': lane,
        'status': 'evaluated',
        'quality': 'observed_contiguous_not_reconciled',
        'source_class': 'collector_v4_binance_usdm_aggtrade',
        'proof_sha256': ('a' if lane == 'flow' else 'b') * 64,
        'start_ms': start_ms,
        'end_ms': end_ms,
        'expected_minutes': 240,
        'observed_minutes': 240,
        'grid': grid,
        'partial_reasons': [],
        'cross_boot_overlap': False,
        'gaps_in_window': 0,
        'multipart_complete': True,
        'availability_known': True,
        'receipt_ms': end_ms + 5000,
        'availability_ms': end_ms + 5000,
        'source_publication_ms': end_ms + 5000,
    }
    card.update(extra)
    return card


def test_adaptive_price_formatting_subcent_and_btc():
    assert format_adaptive_price(95020.0, price_scale=1) == '$95,020.0'
    assert format_adaptive_price(0.00001234, price_scale=8) == '$0.00001234'
    assert format_adaptive_price(0.00001234) == '$0.00001234'
    assert format_adaptive_price(0.008125, tick_size=0.000001) == '$0.008125'
    assert format_adaptive_price(142.375, price_scale=3) == '$142.375'
    assert format_adaptive_price(None) == 'N/A'
    assert format_adaptive_price(float('nan')) == 'N/A'
    assert format_adaptive_price(float('inf')) == 'N/A'
    assert format_adaptive_price(True) == 'N/A'


def test_full_six_capabilities_and_sidecar_parity(tmp_path):
    ev = sample_chart_evidence_fixture('BTCUSDT')
    assert ev['schema'] == CHART_EVIDENCE_SCHEMA
    start_ms = 1798704000000
    end_ms = 1798718400000
    bars = _make_ohlcv(start_ms, count=16, step_ms=900_000, base_price=95010.0, amplitude=12.0)
    sec_bars = _make_ohlcv(start_ms - 3600_000 * 12, count=8, step_ms=3600_000, base_price=94960.0, amplitude=35.0)
    cvd = [[start_ms + i * 900_000, 1000 * (i - 6), 1000 * (i - 4)] for i in range(16)]
    oi = [{'ts_ms': start_ms + i * 900_000, 'qty': 123000.0 + i * 180.0} for i in range(16)]
    funding = [{'ts_ms': start_ms + i * 1800_000, 'bps': 1.2 + (i % 3) * 0.4} for i in range(8)]
    vwap_pts = [{'ts_ms': b['t'], 'vwap': 95012.0 + i * 0.8} for i, b in enumerate(bars)]
    scenario = {
        'entry_regions': [{'label': 'ENTRY A', 'low': 95005.0, 'high': 95015.0}],
        'invalidation': 94985.0,
        'obstacles': [{'label': 'OBSTACLE 1', 'price': 95035.0}],
        'destinations': [{'label': 'DEST 1', 'price': 95065.0}],
    }
    prior_profile = {'poc_display': 95000.0, 'vah_display': 95015.0, 'val_display': 94990.0, 'label': 'Prior 4H'}

    out_png = tmp_path / 'btc_full.png'
    sc = render_microstructure_chart(
        ev,
        out_png,
        ohlcv_bars=bars,
        timeframe='15m',
        secondary_ohlcv_bars=sec_bars,
        secondary_timeframe='1h',
        cvd_series=cvd,
        oi_series=oi,
        oi_unit='BTC',
        funding_series=funding,
        vwap_series=vwap_pts,
        prior_profile=prior_profile,
        scenario_geometry=scenario,
        observation_cutoff_ms=end_ms,
        anchor_spec={'label': '4H Open'},
    )

    assert out_png.is_file() and out_png.stat().st_size > 15_000
    sc_path = Path(sc['sidecar_path'])
    assert sc_path.is_file()
    disk_sc = json.loads(sc_path.read_text(encoding='utf-8'))

    # Verify PNG dimensions match metadata
    with Image.open(out_png) as img:
        assert img.size == (sc['width'], sc['height'])

    # Safety invariants
    assert sc['schema'] == MICROSTRUCTURE_SIDECAR_SCHEMA
    assert sc['renderer_version'] == MICROSTRUCTURE_RENDERER_VERSION
    assert sc['execution_authorized'] is False
    assert sc['historical_resting_l2_reconstructed'] is False
    assert sc['read_only'] is True
    assert disk_sc['execution_authorized'] is False
    assert disk_sc['historical_resting_l2_reconstructed'] is False

    # All 6 capabilities rendered (and NO fabricated per-bar footprint!)
    caps = sc['capabilities_rendered']
    assert caps['price_volume_structure'] is True
    assert caps['multi_timeframe_context'] is True
    assert caps['footprint_aggregate'] is True
    assert caps['footprint_per_bar'] is False
    assert caps['volume_profile'] is True
    assert caps['anchored_vwap'] is True
    assert caps['aligned_cvd'] is True
    assert caps['aligned_oi'] is True
    assert caps['aligned_funding'] is True
    assert caps['scenario_geometry'] is True

    # Exact sidecar-vs-evidence numerical parity
    assert disk_sc['exact_values']['footprint_levels'] == ev['footprint']['levels']
    assert disk_sc['exact_values']['volume_profile']['poc_display'] == ev['volume_profile']['poc_display']
    assert disk_sc['exact_values']['volume_profile']['vah_display'] == ev['volume_profile']['vah_display']
    assert disk_sc['exact_values']['volume_profile']['val_display'] == ev['volume_profile']['val_display']
    assert disk_sc['exact_values']['value_migration']['poc_shift'] == pytest.approx(20.0)


def test_partial_unqualified_banner_disclosed(tmp_path):
    start_ms = 1798704000000
    end_ms = 1798718400000
    flow = _base_qualified_card(
        'SOLUSDT', 'flow', start_ms, end_ms, [3, 2, 1],
        status='partial',
        observed_minutes=142,
        partial_reasons=['boot_rollover', 'quality_code_4'],
    )
    prof = _base_qualified_card(
        'SOLUSDT', 'profile', start_ms, end_ms, [3, 2, 1],
        status='partial',
        observed_minutes=142,
        partial_reasons=['boot_rollover', 'quality_code_4'],
        profile_available=False,
    )
    ev = build_chart_evidence_contract(
        'SOLUSDT', flow_card=flow, profile_card=prof,
        mode='archive_reconstruction', observation_cutoff_ms=end_ms,
    )
    out_png = tmp_path / 'sol_partial.png'
    sc = render_microstructure_chart(ev, out_png, timeframe='4h', observation_cutoff_ms=end_ms)
    assert out_png.is_file()
    assert sc['qualification']['banner_status'] == 'partial_unqualified'
    assert 'UNQUALIFIED / PARTIAL' in sc['qualification']['banner_label']
    assert sc['capabilities_rendered']['footprint_aggregate'] is False
    assert sc['capabilities_rendered']['volume_profile'] is False
    assert 'profile_levels_unavailable' in sc['missing_inputs']


def test_mixed_grids_degrades_cleanly_without_fabricating(tmp_path):
    start_ms = 1798704000000
    end_ms = 1798718400000
    flow = _base_qualified_card(
        'MAGMAUSDT', 'flow', start_ms, end_ms, None,
        status='partial', partial_reasons=['mixed_grids'],
    )
    prof = _base_qualified_card(
        'MAGMAUSDT', 'profile', start_ms, end_ms, None,
        status='partial', partial_reasons=['mixed_grids'], profile_available=False,
    )
    ev = build_chart_evidence_contract(
        'MAGMAUSDT', flow_card=flow, profile_card=prof,
        mode='archive_reconstruction', observation_cutoff_ms=end_ms,
    )
    out_png = tmp_path / 'magma_mixed.png'
    sc = render_microstructure_chart(ev, out_png, timeframe='15m', observation_cutoff_ms=end_ms)
    assert out_png.is_file()
    assert sc['qualification']['banner_status'] == 'mixed_grids'
    assert 'MIXED GRIDS' in sc['qualification']['banner_label']
    assert sc['grid']['available'] is False
    assert sc['capabilities_rendered']['footprint_aggregate'] is False
    assert sc['capabilities_rendered']['volume_profile'] is False
    assert sc['capabilities_rendered']['anchored_vwap'] is False
    assert 'mixed_grids' in sc['missing_inputs']


def test_bounded_atomic_disk_cache_hit_isolation_and_eviction(tmp_path):
    ev1 = sample_chart_evidence_fixture('BTCUSDT')
    ev2 = sample_chart_evidence_fixture('ETHUSDT')
    ev3 = sample_chart_evidence_fixture('SOLUSDT')
    cache_dir = tmp_path / 'cache'

    # First render -> cache miss
    r1 = render_microstructure_chart(ev1, tmp_path / 'o1.png', cache_dir=cache_dir, max_cache_entries=2, observation_cutoff_ms=1798718400000)
    assert r1['cache_hit'] is False
    # Identical inputs -> cache hit, identical SHA-256
    r1_hit = render_microstructure_chart(ev1, tmp_path / 'o1b.png', cache_dir=cache_dir, max_cache_entries=2, observation_cutoff_ms=1798718400000)
    assert r1_hit['cache_hit'] is True
    assert r1_hit['sha256'] == r1['sha256']
    assert r1_hit['cache_key'] == r1['cache_key']

    # Different cutoff -> different cache key (zero cross-run contamination)
    k_diff = compute_chart_cache_key(ev1, params={}, cutoff_ms=1798718400001)
    assert k_diff != compute_chart_cache_key(ev1, params={}, cutoff_ms=1798718400000)

    # Corrupt cached PNG -> safely ignored and re-rendered
    cached_png = cache_dir / f"{r1['cache_key']}.png"
    cached_png.write_bytes(b'corrupted')
    r1_re = render_microstructure_chart(ev1, tmp_path / 'o1c.png', cache_dir=cache_dir, max_cache_entries=2, observation_cutoff_ms=1798718400000)
    assert r1_re['cache_hit'] is False
    assert r1_re['sha256'] == r1['sha256']

    # Bounded eviction with max_entries=2
    render_microstructure_chart(ev2, tmp_path / 'o2.png', cache_dir=cache_dir, max_cache_entries=2, observation_cutoff_ms=1798718400000)
    render_microstructure_chart(ev3, tmp_path / 'o3.png', cache_dir=cache_dir, max_cache_entries=2, observation_cutoff_ms=1798718400000)
    cached_pngs = list(cache_dir.glob('*.png'))
    assert len(cached_pngs) <= 2
    assert not list(cache_dir.glob('*.tmp'))


def test_blind_visual_analyst_strips_scenario_and_builds_receipt(tmp_path):
    ev = sample_chart_evidence_fixture('BTCUSDT')
    scenario = {'entry_regions': [{'low': 95000.0, 'high': 95010.0}], 'invalidation': 94950.0}
    sc = render_microstructure_chart(
        ev, tmp_path / 'masked.png',
        mask_ticker='ASSET_ALPHA',
        scenario_geometry=scenario,
        observation_cutoff_ms=1798718400000,
    )
    assert sc['masked'] is True
    assert sc['display_symbol'] == 'ASSET_ALPHA'
    assert sc['capabilities_rendered']['scenario_geometry'] is False
    assert sc['thesis_free'] is True

    # Inject forbidden keys and verify stripping
    dirty = dict(sc)
    dirty['thesis'] = 'strong bullish breakout'
    dirty['scenario_geometry'] = scenario
    dirty['future_return'] = 0.08
    pkt = build_neutral_c1_packet([dirty])
    assert pkt['isolation_guarantees']['thesis_omitted'] is True
    assert pkt['isolation_guarantees']['scenario_geometry_omitted'] is True
    assert pkt['isolation_guarantees']['outcomes_omitted'] is True
    assert 'thesis' in pkt['isolation_guarantees']['stripped_forbidden_keys']
    assert 'scenario_geometry' in pkt['isolation_guarantees']['stripped_forbidden_keys']
    assert 'future_return' in pkt['isolation_guarantees']['stripped_forbidden_keys']

    sample_c1_md = (
        '## Visual Regime\nBalanced range.\n'
        '## Stage, Maturity\nMid-range.\n'
        '## Participation, Auction\nAggregate buy/sell balanced.\n'
        '## Cross-Timeframe Tension\nNone observed.\n'
        '## Primary Visual Interpretation\nDisagrees with directional urgency.\n'
        '## Visual Limits\nAggregate only, no L2.\n'
    )
    receipt = build_blind_analyst_receipt(
        pkt, sample_c1_md,
        observations=['POC centered at midpoint level'],
        inferences=['Auction appears rotational'],
        disagreements=['No confirmed breakout expansion seen'],
    )
    assert receipt['blind_to_thesis'] is True
    assert receipt['blind_to_outcomes'] is True
    assert receipt['free_to_disagree'] is True
    assert receipt['validation']['valid'] is True
    assert receipt['execution_authorized'] is False
    assert receipt['historical_resting_l2_reconstructed'] is False

    # Store atomic microstructure receipt
    mrec = store_microstructure_receipt(tmp_path, sc)
    assert mrec['schema'] == 'openbot-microstructure-receipt-v1'
    assert mrec['sha256'] == sc['sha256']
    assert mrec['execution_authorized'] is False
    assert mrec['historical_resting_l2_reconstructed'] is False


def test_legacy_render_market_chart_backward_compatible(tmp_path):
    bars = _make_ohlcv(1798704000000, count=20, step_ms=900_000, base_price=95000.0)
    res = render_market_chart(
        bars, tmp_path / 'legacy.png',
        symbol='BTCUSDT', timeframe='15m', cutoff_ms=bars[-1]['ct'],
    )
    assert Path(res['path']).is_file()
    assert res['thesis_free'] is True
    assert res['symbol'] == 'BTCUSDT'
