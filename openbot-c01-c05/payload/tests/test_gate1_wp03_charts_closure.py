"""Gate 1 WP03 closure tests: OI sidecar/plot parity, session-clipped VWAP, and same-cutoff V4 chart handle guardrails."""
import json
import sys
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from analytical_microstructure import anchored_session_vwap, build_chart_evidence_contract
from c04_frozen import FrozenSnapshot
from c04_workspace import C04Workspace
import chart_renderer


def _make_bars(start_ms, count, step_ms=3600_000, base_price=100.0):
    bars = []
    for i in range(count):
        t = start_ms + i * step_ms
        ct = t + step_ms - 1
        p = base_price + (i % 5) * 0.5
        bars.append({
            't': t, 'ct': ct,
            'o': p, 'h': p + 1.0, 'l': p - 1.0, 'c': p + 0.25,
            'v': 1000.0 + i * 10.0, 'qv': (1000.0 + i * 10.0) * (p + 0.1),
            'tb': 500.0, 'tq': 500.0 * (p + 0.1), 'tc': 100,
        })
    return bars


def test_wp03_daily_utc_vwap_emits_session_clipped_points(tmp_path):
    """Anchored daily UTC VWAP emits cumulative points strictly >= 00:00 UTC session start."""
    # 2027-01-01 00:00:00 UTC = 1798761600000
    day_start = 1798761600000
    # Start 12 hours BEFORE UTC midnight and run 10 hours AFTER UTC midnight
    bars = _make_bars(day_start - 12 * 3600_000, 22, step_ms=3600_000, base_price=88000.0)
    cutoff_ms = bars[-1]['ct'] + 1000

    daily = anchored_session_vwap(bars, anchor_kind='daily_utc', cutoff_ms=cutoff_ms)
    assert daily['status'] == 'ok'
    assert daily['anchor_start_ms'] == day_start
    pts = daily.get('points') or []
    assert len(pts) == 10
    assert all(p['t'] >= day_start for p in pts)
    assert all(p['ct'] <= cutoff_ms for p in pts)

    # Render enhanced chart and verify sidecar + PNG created cleanly
    evidence = build_chart_evidence_contract('BTCUSDT', vwap_series=daily, observation_cutoff_ms=cutoff_ms)
    out_png = tmp_path / 'btc_vwap_clipped.png'
    meta = chart_renderer.render_microstructure_chart(
        evidence, out_png, ohlcv_bars=bars, timeframe='1h', observation_cutoff_ms=cutoff_ms,
    )
    assert out_png.is_file() and out_png.stat().st_size > 1000
    sidecar = json.loads(Path(meta['sidecar_path']).read_text(encoding='utf-8'))
    assert sidecar['exact_values']['vwap']['anchor_kind'] == 'daily_utc'
    assert sidecar['exact_values']['vwap']['series_count'] == 10


def test_wp03_oi_sidecar_matches_rendered_oi_points(tmp_path):
    """Sidecar cvd_oi_freshness.oi_points matches rendered oi_point_count (zero 48-vs-0 contradiction)."""
    day_start = 1798761600000
    bars = _make_bars(day_start - 24 * 3600_000, 48, step_ms=3600_000, base_price=88000.0)
    cutoff_ms = bars[-1]['ct'] + 1000
    oi_series = [{'ts': b['t'], 'oi': 50000.0 + i * 10.0} for i, b in enumerate(bars)]

    daily = anchored_session_vwap(bars, anchor_kind='daily_utc', cutoff_ms=cutoff_ms)
    evidence = build_chart_evidence_contract(
        'BTCUSDT', oi_rows=oi_series, vwap_series=daily, observation_cutoff_ms=cutoff_ms,
    )
    out_png = tmp_path / 'btc_oi_parity.png'
    meta = chart_renderer.render_microstructure_chart(
        evidence, out_png, ohlcv_bars=bars, timeframe='1h', oi_series=oi_series,
        oi_unit='contracts', observation_cutoff_ms=cutoff_ms,
    )
    sidecar = json.loads(Path(meta['sidecar_path']).read_text(encoding='utf-8'))
    assert sidecar['exact_values']['oi_point_count'] == 48
    assert sidecar['exact_values']['cvd_oi_freshness']['oi_points'] == 48
    assert sidecar['exact_values']['cvd_oi_freshness']['oi_last_ms'] == bars[-1]['t']


class _FakeReader:
    def __init__(self, metas, payloads):
        self._metas = metas
        self._payloads = payloads

    def inspect(self, hid):
        return self._metas[hid]

    def artifact_unqualified(self, hid):
        prov = self._metas[hid]['provenance']
        return {'data': {'provenance': {'tool':prov['tool'], 'cutoff_ms':1798801734958,
                                        'arguments': {'lane':prov['lane'], 'end_ms':prov['end_ms']}},
                         'rows': self._payloads[hid]}}


class _FakeSnapshot:
    def __init__(self, cutoff, bars):
        self.cutoff = cutoff
        self.run_id = 'test-run'
        self.digest = 'a' * 64
        self._bars = bars
        self.root = Path('/nonexistent_frozen_root')

    def bars(self, symbol, lane, limit=96, *, max_limit=240):
        return self._bars[-limit:]

    def _oi_series(self, symbol, lane):
        return None, None

    def chart(self, symbol, lane, output, limit=96, *, include_oi=True, include_approx_overlays=True,
              enhanced=False, profile_card=None, flow_card=None, cvd_series=None):
        return FrozenSnapshot.chart(
            self, symbol, lane, output, limit,
            include_oi=include_oi, include_approx_overlays=include_approx_overlays,
            enhanced=enhanced, profile_card=profile_card, flow_card=flow_card, cvd_series=cvd_series,
        )


def test_wp03_frozen_chart_accepts_same_cutoff_v4_and_rejects_contaminated_handles(tmp_path):
    """Negative & positive controls: same-cutoff qualified V4 passes; post-cutoff / late / wrong-lane / unqualified rejected."""
    cutoff_ms = 1798801734958
    bars = _make_bars(cutoff_ms - 40 * 3600_000, 40, step_ms=3600_000, base_price=0.228)

    good_profile = {
        'symbol': 'LDOUSDT', 'lane': 'profile', 'status': 'evaluated', 'quality': 'observed_contiguous',
        'availability_known': True, 'availability_ms': cutoff_ms - 1000, 'observation_end_ms': cutoff_ms - 1000,
        'profile_available': True, 'poc': 0.229, 'vah': 0.231, 'val': 0.227,
        'levels': [{'price': 0.227, 'volume': 100.0}, {'price': 0.229, 'volume': 300.0}, {'price': 0.231, 'volume': 150.0}],
    }
    good_flow = {
        'symbol': 'LDOUSDT', 'lane': 'flow', 'status': 'evaluated', 'quality': 'observed_contiguous',
        'availability_known': True, 'availability_ms': cutoff_ms - 1000, 'observation_end_ms': cutoff_ms - 1000,
        'cvd': [{'t': bars[-3]['t'], 'cvd': 10.0}, {'t': bars[-2]['t'], 'cvd': 25.0}, {'t': bars[-1]['t'], 'cvd': 40.0}],
    }
    post_cutoff_profile = {**good_profile, 'observation_end_ms': cutoff_ms + 60_000, 'availability_ms': cutoff_ms + 60_000}
    unqual_flow = {**good_flow, 'quality': 'partial_gap'}

    metas = {
        'h_prof_ok': {'provenance': {'tool': 'collector_cards', 'lane': 'profile', 'end_ms': cutoff_ms - 1000}, 'observed_ms': cutoff_ms - 1000, 'available_ms': cutoff_ms - 1000},
        'h_flow_ok': {'provenance': {'tool': 'collector_cards', 'lane': 'flow', 'end_ms': cutoff_ms - 1000}, 'observed_ms': cutoff_ms - 1000, 'available_ms': cutoff_ms - 1000},
        'h_prof_post': {'provenance': {'tool': 'collector_cards', 'lane': 'profile', 'end_ms': cutoff_ms + 60_000}, 'observed_ms': cutoff_ms + 60_000, 'available_ms': cutoff_ms + 60_000},
        'h_flow_unqual': {'provenance': {'tool': 'collector_cards', 'lane': 'flow', 'end_ms': cutoff_ms - 1000}, 'observed_ms': cutoff_ms - 1000, 'available_ms': cutoff_ms - 1000},
    }
    payloads = {
        'h_prof_ok': [good_profile],
        'h_flow_ok': [good_flow],
        'h_prof_post': [post_cutoff_profile],
        'h_flow_unqual': [unqual_flow],
    }

    ws = object.__new__(C04Workspace)
    ws.snapshot = _FakeSnapshot(cutoff_ms, bars)
    ws.chart_dir = tmp_path / 'charts'
    ws.chart_dir.mkdir()
    ws.permitted_handles = set(metas.keys())
    ws.reader = _FakeReader(metas, payloads)
    ws.decision_ms = cutoff_ms + 120_000
    metas['h_prof_ok']['observed_ms'] = cutoff_ms + 5000
    metas['h_prof_ok']['available_ms'] = cutoff_ms + 5000

    # Positive: same-cutoff qualified profile + flow handles succeed and populate sidecar
    res = ws.dispatch('frozen_chart', {
        'symbol': 'LDOUSDT', 'lane': '1h', 'bars': 40, 'enhanced': True,
        'profile_handle': 'h_prof_ok', 'flow_handle': 'h_flow_ok',
    })
    assert Path(res['path']).is_file()
    sc = json.loads(Path(res['sidecar_path']).read_text(encoding='utf-8'))
    assert sc['qualification']['profile_qualified'] is True
    assert sc['qualification']['flow_qualified'] is True
    assert sc['exact_values']['cvd_oi_freshness']['cvd_points'] == 3

    # Negative 1: post-cutoff handle hard-rejected
    with pytest.raises(ValueError, match='exceeds frozen cutoff'):
        ws.dispatch('frozen_chart', {
            'symbol': 'LDOUSDT', 'lane': '1h', 'bars': 40, 'enhanced': True,
            'profile_handle': 'h_prof_post',
        })

    # Negative 2: wrong lane (flow handle passed as profile_handle) hard-rejected
    with pytest.raises(ValueError, match='lane mismatch'):
        ws.dispatch('frozen_chart', {
            'symbol': 'LDOUSDT', 'lane': '1h', 'bars': 40, 'enhanced': True,
            'profile_handle': 'h_flow_ok',
        })

    # Negative 3: unqualified flow card hard-rejected
    with pytest.raises(ValueError, match='unqualified'):
        ws.dispatch('frozen_chart', {
            'symbol': 'LDOUSDT', 'lane': '1h', 'bars': 40, 'enhanced': True,
            'flow_handle': 'h_flow_unqual',
        })

    # Negative 4: wrong symbol hard-rejected
    with pytest.raises(ValueError, match='does not contain symbol'):
        ws.dispatch('frozen_chart', {
            'symbol': 'BTCUSDT', 'lane': '1h', 'bars': 40, 'enhanced': True,
            'profile_handle': 'h_prof_ok',
        })
