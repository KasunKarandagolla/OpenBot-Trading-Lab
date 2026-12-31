"""Session 2 WP14 + F1/F3/F5 tests for C04 multi-path scenario economics and carry-forward closures."""
import json
import os
from pathlib import Path
from unittest import mock

import pytest

from c04_economics import (
    DEFAULT_CLUSTER_RISK_CAP_USD,
    DEFAULT_PORTFOLIO_RISK_CAP_USD,
    _round_to_lot,
    _round_to_tick,
    evaluate_multipath_scenario,
)
from c04_frozen import FrozenSnapshot, _bounded_content_fingerprint
import c04_tool as ct
from c04_handover import render_report, validate_draft
from market_cache import MANIFEST_SCHEMA_VERSION, SNAPSHOT_SCHEMA_VERSION


def _make_book(mid, levels, spread_bps=4.0, depth_per_level_usd=15000.0):
    """Build a valid sorted L2 orderbook around mid."""
    half = mid * (spread_bps / 20000.0)
    bids = []
    asks = []
    for i in range(levels):
        step = mid * 0.0005 * i
        bpx = round(mid - half - step, 8)
        apx = round(mid + half + step, 8)
        bqty = round(depth_per_level_usd / bpx, 6)
        aqty = round(depth_per_level_usd / apx, 6)
        bids.append([bpx, bqty])
        asks.append([apx, aqty])
    return {'bids': bids, 'asks': asks}


# --- WP14: Multi-path scenario economics ---

def test_wp14_hype_like_weak_first_obstacle_with_distant_objective():
    """Weak first obstacle (non-mandatory) + conditional distant objective with 50% partial exit."""
    res = evaluate_multipath_scenario(
        'long',
        entry_price=24.00,
        invalidation_level=22.80,  # 1.20 risk (5.0%)
        first_obstacle=24.60,      # +0.60 (+0.5R gross, weak obstacle)
        distant_objective=28.80,   # +4.80 (+4.0R gross, conditional continuation)
        partial_exit_fraction=0.5,
        fee_rt_bps=7.0,
        slippage_bps=3.0,
        funding_rate_pct=0.01,
        funding_cadence_hours=8.0,
        funding_settlements=3,
        max_risk_usd=250.0,
        symbol='HYPEUSDT',
        first_obstacle_is_mandatory_target=False,
    )
    assert res['execution_authorized'] is False
    assert res['calibrated_probabilities_used'] is False
    assert res['expectancy_estimate'] is False
    assert res['probability_model'] == 'none_uncalibrated'
    assert res['first_obstacle']['is_mandatory_target'] is False
    assert res['first_obstacle']['gross_r'] == pytest.approx(0.5, abs=1e-4)
    assert res['distant_objective']['gross_r'] == pytest.approx(4.0, abs=1e-4)

    paths = res['paths']
    assert set(paths.keys()) == {
        'full_stop',
        'partial_exit_then_reversal',
        'continuation_to_distant_objective',
        'expiry_or_time_decay',
    }
    assert paths['full_stop']['net_r'] == pytest.approx(-1.0, abs=1e-6)
    # Partial 50% at +0.5R then 50% breakeven => positive gross ~ +0.25R, net slightly positive after friction
    assert paths['partial_exit_then_reversal']['net_r'] > 0.0
    # Continuation blends 50% at 0.5R + 50% at 4.0R => ~2.25R gross, >1.8R net
    assert paths['continuation_to_distant_objective']['net_r'] > 1.8
    # Expiry flat at entry loses only friction + funding
    assert paths['expiry_or_time_decay']['net_r'] < 0.0
    assert res['breakeven_win_rate']['vs_full_stop_continuation'] < 0.40
    assert res['disposition'] == 'conditionally_actionable'

    # If first obstacle IS mandatory, weak first obstacle demotes to monitor_only
    res_mand = evaluate_multipath_scenario(
        'long',
        entry_price=24.00,
        invalidation_level=22.80,
        first_obstacle=24.60,
        distant_objective=28.80,
        partial_exit_fraction=0.5,
        fee_rt_bps=7.0,
        slippage_bps=3.0,
        funding_rate_pct=0.01,
        funding_cadence_hours=8.0,
        funding_settlements=3,
        max_risk_usd=250.0,
        symbol='HYPEUSDT',
        first_obstacle_is_mandatory_target=True,
    )
    assert res_mand['disposition'] == 'monitor_only'
    assert any(r['code'] == 'mandatory_first_obstacle_below_threshold' for r in res_mand['disposition_reasons'])


def test_wp14_beamx_size_sensitivity_and_insufficient_depth():
    """BEAMX-like thin book: $10k/$50k/$100k tiers report insufficient depth honestly without extrapolation."""
    # Total depth per side = 4 levels * $10k = $40k -> $10k covered, $50k and $100k NOT covered
    book = _make_book(mid=0.01520, levels=4, spread_bps=12.0, depth_per_level_usd=10000.0)
    res_small = evaluate_multipath_scenario(
        'long',
        entry_price=0.01520,
        invalidation_level=0.01440,
        first_obstacle=0.01680,
        distant_objective=0.01840,
        fee_rt_bps=7.0,
        funding_rate_pct=0.01,
        funding_cadence_hours=8.0,
        funding_settlements=2,
        orderbook=book,
        symbol='BEAMXUSDT',
        reference_notionals_usd=(10000.0, 50000.0, 100000.0),
        notional_usd=8000.0,  # covered by $40k depth
        tick_size=0.00001,
        lot_size=10.0,
        min_notional_usd=5.0,
    )
    tiers = {t['notional_usd']: t for t in res_small['size_sensitivity_matrix']}
    assert tiers[10000.0]['status'] == 'measured'
    assert tiers[50000.0]['status'] == 'insufficient_depth'
    assert tiers[50000.0]['round_trip_slippage_bps'] is None
    assert tiers[100000.0]['status'] == 'insufficient_depth'
    assert tiers[100000.0]['round_trip_slippage_bps'] is None
    assert res_small['costs']['slippage_source'] == 'native_l2_depth'
    assert res_small['disposition'] == 'conditionally_actionable'

    # Oversized operating notional ($60k > $40k depth) must be rejected without extrapolation
    res_big = evaluate_multipath_scenario(
        'long',
        entry_price=0.01520,
        invalidation_level=0.01440,
        first_obstacle=0.01680,
        distant_objective=0.01840,
        fee_rt_bps=7.0,
        funding_rate_pct=0.01,
        funding_cadence_hours=8.0,
        funding_settlements=2,
        orderbook=book,
        symbol='BEAMXUSDT',
        notional_usd=60000.0,
    )
    assert res_big['disposition'] == 'rejected'
    assert any(r['code'] == 'insufficient_orderbook_depth' for r in res_big['disposition_reasons'])


def test_wp14_subcent_tick_and_lot_rounding_and_min_notional():
    """Decimal tick/lot rounding is conservative (never inflates R) and enforces min_notional."""
    assert _round_to_tick(0.015203, 0.00001, mode='ceil') == pytest.approx(0.01521, abs=1e-9)
    assert _round_to_tick(0.015209, 0.00001, mode='floor') == pytest.approx(0.01520, abs=1e-9)
    assert _round_to_lot(1234.99, 10.0) == pytest.approx(1230.0, abs=1e-9)

    res = evaluate_multipath_scenario(
        'short',
        entry_price=0.008543,
        invalidation_level=0.008902,
        first_obstacle=0.007901,
        distant_objective=0.007201,
        fee_rt_bps=7.0,
        slippage_bps=4.0,
        funding_rate_pct=-0.01,
        funding_cadence_hours=8.0,
        funding_settlements=1,
        notional_usd=4.0,
        tick_size=0.00001,
        lot_size=100.0,
        min_notional_usd=5.0,
    )
    # Short conservative rounding: entry floored, stop/targets ceiled
    assert res['levels']['effective']['entry'] <= res['levels']['raw']['entry']
    assert res['levels']['effective']['executable_stop'] >= res['levels']['raw']['executable_stop']
    assert res['levels']['effective']['first_obstacle'] >= res['levels']['raw']['first_obstacle']
    assert res['levels']['rounding_drag_bps'] is not None
    assert res['sizing']['below_min_notional'] is True
    assert res['disposition'] == 'rejected'
    assert any(r['code'] == 'below_min_notional' for r in res['disposition_reasons'])


def test_wp14_missing_costs_and_closed_bar_protection_and_caps():
    """Missing costs demote to monitor_only; closed_bar without distinct stop flagged; caps enforced."""
    res_missing = evaluate_multipath_scenario(
        'long',
        entry_price=100.0,
        invalidation_level=95.0,
        first_obstacle=106.0,
        distant_objective=115.0,
        # no fee, slippage, or funding supplied
    )
    assert res_missing['costs']['cost_complete'] is False
    assert set(res_missing['costs']['unknown_components']) == {
        'fee_rt_bps', 'entry_slippage_bps', 'exit_slippage_bps', 'funding_bps'
    }
    assert res_missing['disposition'] == 'monitor_only'
    assert any(r['code'] == 'incomplete_cost_inputs' for r in res_missing['disposition_reasons'])

    # closed_bar invalidation without distinct executable stop
    res_cb = evaluate_multipath_scenario(
        'long',
        entry_price=100.0,
        invalidation_level=95.0,
        first_obstacle=106.0,
        distant_objective=115.0,
        invalidation_mechanism='closed_bar',
        fee_rt_bps=7.0,
        slippage_bps=3.0,
        funding_rate_pct=0.01,
        funding_cadence_hours=8.0,
        funding_settlements=1,
    )
    assert res_cb['invalidation_protection']['distinct_from_analytical'] is False
    assert res_cb['disposition'] == 'monitor_only'
    assert any(r['code'] == 'closed_bar_without_distinct_protective_stop' for r in res_cb['disposition_reasons'])

    # With distinct executable stop, closed_bar warning clears
    res_cb_ok = evaluate_multipath_scenario(
        'long',
        entry_price=100.0,
        invalidation_level=95.0,
        executable_stop=93.5,
        first_obstacle=106.0,
        distant_objective=115.0,
        invalidation_mechanism='closed_bar',
        fee_rt_bps=7.0,
        slippage_bps=3.0,
        funding_rate_pct=0.01,
        funding_cadence_hours=8.0,
        funding_settlements=1,
    )
    assert res_cb_ok['invalidation_protection']['distinct_from_analytical'] is True
    assert not any(r['code'] == 'closed_bar_without_distinct_protective_stop' for r in res_cb_ok['disposition_reasons'])

    # Caps: cannot request > $1,000 portfolio or > $500 cluster
    with pytest.raises(ValueError, match='portfolio_risk_cap_usd'):
        evaluate_multipath_scenario('long', 100.0, 95.0, 110.0, portfolio_risk_cap_usd=1500.0)
    with pytest.raises(ValueError, match='cluster_risk_cap_usd'):
        evaluate_multipath_scenario('long', 100.0, 95.0, 110.0, cluster_risk_cap_usd=600.0)
    res_over = evaluate_multipath_scenario(
        'long', 100.0, 95.0, 108.0, distant_objective=120.0,
        fee_rt_bps=7.0, slippage_bps=2.0, funding_settlements=0,
        max_risk_usd=750.0,
    )
    assert res_over['risk_caps']['portfolio_risk_cap_usd'] == DEFAULT_PORTFOLIO_RISK_CAP_USD
    assert res_over['risk_caps']['cluster_risk_cap_usd'] == DEFAULT_CLUSTER_RISK_CAP_USD
    assert res_over['disposition'] == 'rejected'
    assert any(r['code'] == 'exceeds_cluster_risk_cap' for r in res_over['disposition_reasons'])


def test_wp14_adverse_fill_sensitivity_and_expiry_funding_decay():
    """Adverse fill sensitivity monotonically worsens net R; expiry horizon computes max settlements."""
    res = evaluate_multipath_scenario(
        'long',
        entry_price=50.0,
        invalidation_level=47.5,  # 5% risk
        first_obstacle=52.0,
        distant_objective=57.5,
        expiry_horizon_hours=30.0,  # 8h cadence => 3 full, max 4 settlements
        funding_rate_pct=0.05,
        funding_cadence_hours=8.0,
        fee_rt_bps=7.0,
        slippage_bps=3.0,
        adverse_fill_bps_grid=(0.0, 5.0, 15.0, 30.0),
    )
    assert res['costs']['settlements']['settlements_max'] == 4
    assert res['costs']['funding_bps'] == pytest.approx(20.0, abs=1e-6)
    cont_rs = [row['continuation_net_r'] for row in res['adverse_fill_sensitivity']['grid']]
    assert cont_rs == sorted(cont_rs, reverse=True)
    assert res['adverse_fill_sensitivity']['intervals']['continuation_net_r']['min'] == cont_rs[-1]
    assert res['adverse_fill_sensitivity']['intervals']['continuation_net_r']['max'] == cont_rs[0]
    assert res['paths']['expiry_or_time_decay']['funding_pct'] == pytest.approx(0.20, abs=1e-6)


@pytest.mark.parametrize('direction,entry,inv,fo,do,expected_disp', [
    # 1-4: Clean long/short conditionally actionable
    ('long', 100.0, 95.0, 105.0, 115.0, 'conditionally_actionable'),
    ('long', 24.0, 22.8, 24.6, 28.8, 'conditionally_actionable'),
    ('short', 100.0, 105.0, 95.0, 85.0, 'conditionally_actionable'),
    ('short', 5.0, 5.25, 4.75, 4.2, 'conditionally_actionable'),
    # 5-8: Weak continuation => monitor_only
    ('long', 100.0, 95.0, 102.0, 104.0, 'monitor_only'),
    ('short', 100.0, 105.0, 98.0, 96.0, 'monitor_only'),
    ('long', 100.0, 96.0, 101.0, 103.0, 'monitor_only'),
    ('short', 100.0, 104.0, 99.0, 97.0, 'monitor_only'),
    # 9-12: Structural errors => rejected
    ('long', 100.0, 102.0, 110.0, 120.0, 'rejected'),   # stop above entry
    ('short', 100.0, 98.0, 90.0, 80.0, 'rejected'),     # stop below entry
    ('long', 100.0, 95.0, 99.0, 110.0, 'rejected'),     # fo behind entry
    ('long', 100.0, 95.0, 110.0, 105.0, 'rejected'),    # do not beyond fo
    # 13-14: High friction eats entire reward => rejected
    ('long', 100.0, 99.8, 100.05, 100.08, 'rejected'),
    ('short', 100.0, 100.2, 99.95, 99.92, 'rejected'),
])
def test_wp14_geometry_sweep_14_cases(direction, entry, inv, fo, do, expected_disp):
    res = evaluate_multipath_scenario(
        direction, entry, inv, fo,
        distant_objective=do,
        fee_rt_bps=7.0,
        slippage_bps=3.0,
        funding_settlements=0,
    )
    assert res['disposition'] == expected_disp
    assert res['execution_authorized'] is False
    assert res['calibrated_probabilities_used'] is False


# --- F1: live_v4_primitives batch persist guard ---

@pytest.mark.parametrize('bad_persist', [True, 1, 'yes', 'true', 0, '', [], {}])
def test_f1_batch_rejects_truthy_and_non_bool_persist(tmp_path, bad_persist):
    cfg = tmp_path / 'cfg.json'
    cfg.write_text(json.dumps({
        'case_root': str(tmp_path),
        'run_id': 'r1',
        'cutoff_ms': 1000,
        'decision_ms': 2000,
        'handover_sha256': '0' * 64,
        'output_dir': str(tmp_path / 'out'),
    }), encoding='utf-8')
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        ct.main([
            '--config', str(cfg),
            'batch', '--args-json', json.dumps({'calls': [
                {'tool': 'live_v4_primitives', 'args': {'persist': bad_persist}},
            ]}),
        ])
    out = json.loads(buf.getvalue())
    assert out['count'] == 1
    assert out['results'][0]['ok'] is False
    assert 'persist' in out['results'][0]['error'].lower()


# --- F3: read-cache tmp cleanup on os.replace OSError & pruning stat guard ---

def test_f3_read_cache_cleans_orphan_tmp_on_replace_oserror(tmp_path):
    cfg = {'output_dir': str(tmp_path), 'enable_read_cache': True}
    with mock.patch('os.replace', side_effect=OSError('simulated replace failure')):
        ct._read_cache_store(cfg, 'a' * 64, 'candidate', '{"ok": true}')
    cdir = tmp_path / 'c04_read_cache'
    assert cdir.is_dir()
    assert list(cdir.glob('*.tmp')) == []
    assert list(cdir.glob('*.json')) == []


def test_f3_read_cache_pruning_ignores_disappearing_file(tmp_path):
    cfg = {'output_dir': str(tmp_path), 'enable_read_cache': True}
    cdir = tmp_path / 'c04_read_cache'
    cdir.mkdir(parents=True)
    # Seed 258 dummy entries
    for i in range(258):
        (cdir / f'seed_{i:04d}.json').write_text('{}', encoding='utf-8')
    real_stat = Path.stat
    calls = {'n': 0}

    def flaky_stat(self, *args, **kwargs):
        if self.name == 'seed_0000.json' and calls['n'] == 0:
            calls['n'] += 1
            self.unlink(missing_ok=True)
            raise FileNotFoundError('concurrent unlink')
        return real_stat(self, *args, **kwargs)

    with mock.patch.object(Path, 'stat', flaky_stat):
        ct._read_cache_store(cfg, 'b' * 64, 'candidate', '{"ok": true}')
    assert (cdir / f'{"b" * 64}.json').is_file()
    assert len(list(cdir.glob('*.json'))) <= 256


# --- F5: FrozenSnapshot stamp cache catches same-size preserved-mtime edits ---

def test_f5_frozen_snapshot_stamp_cache_catches_same_size_preserved_mtime_edit(tmp_path):
    import hashlib
    import sqlite3

    snap_dir = tmp_path / 'snap'
    cache_dir = tmp_path / 'cache'
    snap_dir.mkdir()
    db_path = snap_dir / 'evidence_snapshot.sqlite'
    conn = sqlite3.connect(db_path)
    conn.execute('CREATE TABLE snapshot_meta (key TEXT PRIMARY KEY, value TEXT)')
    conn.execute('INSERT INTO snapshot_meta VALUES (?, ?)', ('schema', SNAPSHOT_SCHEMA_VERSION))
    conn.execute('INSERT INTO snapshot_meta VALUES (?, ?)', ('run_id', 'r_f5'))
    conn.execute('INSERT INTO snapshot_meta VALUES (?, ?)', ('cutoff_ms', '100000'))
    conn.execute(
        'CREATE TABLE klines (symbol TEXT, lane TEXT, open_time_ms INT, close_time_ms INT, '
        'o REAL, h REAL, l REAL, c REAL, v REAL, qv REAL, tb REAL, tq REAL, trade_count INT)'
    )
    # Pad with a table so file > 192 KiB to exercise head/middle/tail windows
    conn.execute('CREATE TABLE pad (id INT PRIMARY KEY, body TEXT)')
    conn.executemany('INSERT INTO pad VALUES (?, ?)', [(i, 'X' * 500) for i in range(600)])
    conn.commit()
    conn.close()

    orig_bytes = db_path.read_bytes()
    assert len(orig_bytes) > 65536 * 3
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()
    manifest = {
        'schema': MANIFEST_SCHEMA_VERSION,
        'run_id': 'r_f5',
        'cutoff_ms': 100000,
        'evidence_snapshot': {
            'file': 'evidence_snapshot.sqlite',
            'size_bytes': len(orig_bytes),
            'sha256': orig_sha,
            'kline_rows': 0,
        },
    }
    (snap_dir / 'run_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')

    # Cold open populates stamp cache
    with FrozenSnapshot(snap_dir, expected_run_id='r_f5', expected_cutoff_ms=100000, cache_dir=cache_dir) as fs1:
        assert fs1.verification_cache_hit is False
    # Warm open hits stamp cache
    with FrozenSnapshot(snap_dir, expected_run_id='r_f5', expected_cutoff_ms=100000, cache_dir=cache_dir) as fs2:
        assert fs2.verification_cache_hit is True

    # Tamper 1 byte in the middle window, keeping exact file size AND preserved mtime/atime
    st_before = db_path.stat()
    fp_before = _bounded_content_fingerprint(db_path, st_before.st_size)
    mutated = bytearray(orig_bytes)
    mid = len(mutated) // 2
    mutated[mid] ^= 0x01
    assert len(mutated) == len(orig_bytes)
    db_path.write_bytes(bytes(mutated))
    os.utime(db_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))

    fp_after = _bounded_content_fingerprint(db_path, db_path.stat().st_size)
    assert fp_after != fp_before

    with pytest.raises(ValueError, match='snapshot digest mismatch'):
        FrozenSnapshot(snap_dir, expected_run_id='r_f5', expected_cutoff_ms=100000, cache_dir=cache_dir)
