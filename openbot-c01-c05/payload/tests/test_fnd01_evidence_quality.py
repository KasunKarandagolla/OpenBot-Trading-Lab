"""FND-01 evidence-quality tests: partial/unqualified Collector V4 windows
must not produce qualified ('ok') analytical outputs through the shared
analytical functions or the C03/C04 wrappers, while complete qualified
evidence (and legacy bare measurement inputs) remain usable.
"""
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import analytical_microstructure as am
import c03_research
import opportunity_discovery as discovery
from test_p01_foundation import _minimal_c03_config

LEVELS = [
    {'price': 100.0, 'buy_u': 50, 'sell_u': 50},
    {'price': 101.0, 'buy_u': 5, 'sell_u': 5},
    {'price': 102.0, 'buy_u': 60, 'sell_u': 60},
]


def qualified(symbol="BTCUSDT", **chg):
    """A Collector V4 card satisfying collector_window_facts in full."""
    card = dict(
        symbol=symbol, status="evaluated",
        source_class="collector_v4_binance_usdm_aggtrade",
        quality="observed_contiguous_not_reconciled", lane="profile",
        start_ms=0, end_ms=900_000, observed_minutes=15, expected_minutes=15,
        proof_sha256="1" * 64, availability_known=True, availability_ms=900_020,
        receipt_ms=900_020, retrieved_ms=990_000, retrieved_after_cutoff=True,
        first_open_display=100.0, last_close_display=101.0,
        delta_fraction=[200, 1000], delta_units=200, grid=[2, 3, 1],
        vwap_fraction=[5_000_000, 1000], vwap_price_display=100.0,
        profile_prices_display={"poc": 100.0, "vah": 102.0, "val": 99.0},
        levels=[dict(x) for x in LEVELS],
    )
    return dict(card, **chg)


def partial(symbol="ETHUSDT", **chg):
    base = dict(quality="partial", status="insufficient", observed_minutes=10,
                partial_reasons=["incomplete_minute_coverage"])
    return qualified(symbol, **dict(base, **chg))


def minimal(symbol="BTCUSDT", **chg):
    """Legacy bare measurement input without V4 provenance fields."""
    card = dict(symbol=symbol, quality='ok', grid=[2, 3, 1], delta_units=100,
                delta_fraction=[100, 500], vwap_fraction=[5_000_000, 500],
                vwap_price_display=100.0)
    return dict(card, **chg)


# ---------------------------------------------------------------- flow breadth

def test_flow_breadth_excludes_partial_missing_and_zero_total_with_coverage():
    cards = [
        qualified("BTCUSDT"),
        qualified("FLATUSDT", delta_fraction=[0, 800], delta_units=0),
        partial("ETHUSDT"),
        qualified("ALTUSDT", delta_fraction=None, delta_units=None),
        qualified("ZECUSDT", delta_fraction=[0, 0], delta_units=0),
    ]
    res = am.v4_flow_breadth(cards, cohorts={'majors': ['BTCUSDT', 'ETHUSDT', 'FLATUSDT'],
                                             'absent': ['NOPEUSDT']})
    assert res['status'] == 'ok'
    assert res['evaluated_symbols'] == 2
    assert res['supplied_symbols'] == 5
    assert res['coverage_fraction'] == pytest.approx(0.4)
    assert res['unevaluated_symbols'] == ['ETHUSDT', 'ALTUSDT', 'ZECUSDT']
    reasons = {d['symbol']: d['reason'] for d in res['excluded_details']}
    assert 'partial' in reasons['ETHUSDT'] or 'incomplete' in reasons['ETHUSDT']
    assert 'missing' in reasons['ALTUSDT']
    assert 'zero total' in reasons['ZECUSDT']
    # Genuine zero net delta over nonzero total is flat, not excluded.
    assert res['flat_delta_symbols'] == 1
    assert res['positive_delta_symbols'] == 1
    assert res['breadth_positive_share'] == pytest.approx(0.5)
    majors = res['cohorts']['majors']
    assert majors['evaluated_symbols'] == 2
    assert majors['supplied_symbols'] == 3
    assert majors['excluded_symbols'] == ['ETHUSDT']
    assert res['cohorts']['absent']['evaluated_symbols'] == 0
    assert res['cohorts']['absent']['supplied_symbols'] == 0


def test_flow_breadth_partial_only_is_insufficient_not_zero():
    res = am.v4_flow_breadth([partial()])
    assert res['status'] == 'insufficient'
    assert res['evaluated_symbols'] == 0
    assert res['supplied_symbols'] == 1
    assert res['excluded_details'][0]['symbol'] == 'ETHUSDT'


def test_flow_breadth_minimal_partial_quality_excluded_but_legacy_ok_usable():
    assert am.v4_flow_breadth([minimal(quality='partial')])['status'] == 'insufficient'
    assert am.v4_flow_breadth([minimal(quality='stale')])['status'] == 'insufficient'
    assert am.v4_flow_breadth([minimal()])['status'] == 'ok'


def test_flow_breadth_historical_cutoff_excludes_late_window():
    late = qualified(end_ms=1_800_000, start_ms=900_000, availability_ms=1_800_020,
                     receipt_ms=1_800_020, retrieved_ms=1_900_000)
    assert am.v4_flow_breadth([late])['status'] == 'ok'
    res = am.v4_flow_breadth([late], observation_cutoff_ms=899_999)
    assert res['status'] == 'insufficient'
    assert 'after cutoff' in res['excluded_details'][0]['reason']


# ---------------------------------------------------------- delta displacement

def test_delta_displacement_partial_and_missing_flow_are_insufficient():
    res = am.v4_delta_displacement(partial(), 100.0, 101.0)
    assert res['status'] == 'insufficient'
    assert res['delta_quote_usd'] is None
    res = am.v4_delta_displacement(minimal(grid=None, vwap_fraction=None), 100.0, 102.0)
    assert res['status'] == 'insufficient'


def test_delta_displacement_qualified_ok_zero_displacement_and_estimate_label():
    res = am.v4_delta_displacement(qualified(), 100.0, 101.0)
    assert res['status'] == 'ok'
    assert res['price_basis'] == 'card_window_displays'
    assert res['delta_quote_usd'] == pytest.approx(20.0)
    assert res['delta_quote_usd_basis'] == 'estimated_base_delta_times_vwap'
    assert any('estimated' in x for x in res['limitations'])
    zero = am.v4_delta_displacement(
        qualified(first_open_display=100.0, last_close_display=100.0), 100.0, 100.0)
    assert zero['status'] == 'ok'
    assert zero['displacement_pct'] == 0.0
    assert zero['delta_quote_per_pct_displacement'] is None


def test_delta_displacement_mismatched_window_prices_insufficient():
    res = am.v4_delta_displacement(qualified(), 100.0, 102.0)
    assert res['status'] == 'insufficient'
    assert 'do not correspond' in res['reason']
    assert res['card_last_close_display'] == 101.0


# ---------------------------------------------------------------- POC migration

def test_poc_migration_partial_excluded_and_gap_is_endpoint_comparison():
    cards = [
        qualified(start_ms=0, end_ms=900_000),
        partial(start_ms=900_000, end_ms=1_800_000,
                profile_prices_display={"poc": 101.0, "vah": 103.0, "val": 100.0}),
        qualified(start_ms=1_800_000, end_ms=2_700_000,
                  profile_prices_display={"poc": 102.0, "vah": 104.0, "val": 101.0}),
    ]
    res = am.poc_migration_velocity(cards)
    assert res['status'] == 'ok'
    assert res['points'] == 2
    assert [d['symbol'] for d in res['excluded_profiles']] == ['ETHUSDT']
    assert res['continuity'] == 'discontinuous_endpoint_comparison'
    assert res['window_gaps'] == 1
    assert res['intervals'][0]['basis'] == 'endpoint_comparison'
    assert res['intervals'][0]['gap_ms'] == 900_000
    assert res['overall_shift_bps'] == pytest.approx(200.0)


def test_poc_migration_contiguous_qualified_ok():
    cards = [
        qualified(start_ms=0, end_ms=900_000),
        qualified(start_ms=900_000, end_ms=1_800_000,
                  profile_prices_display={"poc": 101.0, "vah": 103.0, "val": 100.0}),
    ]
    res = am.poc_migration_velocity(cards)
    assert res['status'] == 'ok'
    assert res['continuity'] == 'contiguous'
    assert res['overall_shift_bps'] == pytest.approx(100.0)


def test_poc_migration_mixed_symbols_and_conflicting_duplicates_insufficient():
    mixed = am.poc_migration_velocity([
        qualified("BTCUSDT", start_ms=0, end_ms=900_000),
        qualified("ETHUSDT", start_ms=900_000, end_ms=1_800_000),
    ])
    assert mixed['status'] == 'insufficient'
    conflict = am.poc_migration_velocity([
        qualified(start_ms=0, end_ms=900_000),
        qualified(start_ms=0, end_ms=900_000,
                  profile_prices_display={"poc": 105.0, "vah": 106.0, "val": 104.0}),
        qualified(start_ms=900_000, end_ms=1_800_000),
    ])
    assert conflict['status'] == 'insufficient'
    agreeing = am.poc_migration_velocity([
        qualified(start_ms=0, end_ms=900_000),
        qualified(start_ms=0, end_ms=900_000),
        qualified(start_ms=900_000, end_ms=1_800_000,
                  profile_prices_display={"poc": 101.0, "vah": 103.0, "val": 100.0}),
    ])
    assert agreeing['status'] == 'ok'
    assert agreeing['points'] == 2


def test_poc_migration_bare_legacy_profiles_still_ok():
    res = am.poc_migration_velocity([
        {'end_ms': 0, 'poc': 100.0},
        {'end_ms': 3_600_000, 'poc': 101.0},
    ])
    assert res['status'] == 'ok'
    assert res['overall_bps_per_hour'] == pytest.approx(100.0)
    assert res['continuity'] == 'endpoint_comparison'


# ---------------------------------------------- level reducers with source card

def test_level_reducers_require_qualified_source_card():
    assert am.lvn_zones(LEVELS, card=partial())['status'] == 'insufficient'
    assert am.v4_footprint_imbalance(LEVELS, card=partial())['status'] == 'insufficient'
    assert am.v4_extreme_price_aggression(LEVELS, card=partial())['status'] == 'insufficient'
    assert am.lvn_zones(LEVELS, card=qualified())['status'] == 'ok'
    assert am.v4_footprint_imbalance(LEVELS, card=qualified())['status'] == 'ok'
    assert am.v4_extreme_price_aggression(LEVELS, card=qualified())['status'] == 'ok'
    # Bare levels without a source card keep the direct measurement contract.
    assert am.lvn_zones(LEVELS)['status'] == 'ok'


def test_collector_window_facts_rejects_partial_quality_and_incomplete_multipart():
    assert discovery.collector_window_facts(qualified(quality='partial'))['status'] == 'unavailable'
    assert discovery.collector_window_facts(
        qualified(multipart_complete=False))['status'] == 'unavailable'
    assert discovery.collector_window_facts(qualified())['status'] == 'evaluated'


# ---------------------------------------------------------------- C03 wrappers

def test_c03_wrappers_gate_partial_and_accept_qualified():
    with tempfile.TemporaryDirectory() as td:
        r = c03_research.Research(_minimal_c03_config(Path(td)))
        try:
            qh = r.store.put([qualified()], r.provenance("collector_cards"))["handle"]
            ph = r.store.put([partial()], r.provenance("collector_cards"))["handle"]
            for op in ('lvn_zones', 'footprint_imbalance', 'extreme_price_aggression'):
                assert r.v4_primitives(op, handle=qh, symbol="BTCUSDT")['status'] == 'ok', op
                assert r.v4_primitives(op, handle=ph, symbol="ETHUSDT")['status'] == 'insufficient', op
            assert r.v4_primitives('flow_breadth', handle=qh)['status'] == 'ok'
            assert r.v4_primitives('flow_breadth', handle=ph)['status'] == 'insufficient'
            assert r.v4_primitives('delta_displacement', handle=qh, symbol="BTCUSDT",
                                   first_open=100.0, last_close=101.0)['status'] == 'ok'
            assert r.v4_primitives('delta_displacement', handle=ph, symbol="ETHUSDT",
                                   first_open=100.0, last_close=101.0)['status'] == 'insufficient'
            qh2 = r.store.put([qualified(start_ms=900_000, end_ms=1_800_000,
                                         profile_prices_display={"poc": 101.0, "vah": 103.0, "val": 100.0})],
                              r.provenance("collector_cards"))["handle"]
            mig = r.v4_primitives('poc_migration', handles=[qh, qh2], symbol="BTCUSDT")
            assert mig['status'] == 'ok' and mig['points'] == 2
            mig_p = r.v4_primitives('poc_migration', handles=[qh, ph], symbol="BTCUSDT")
            assert mig_p['status'] == 'insufficient'
        finally:
            r.close()


# ---------------------------------------------------------------- C04 wrappers

def test_c04_wrappers_match_c03_qualification():
    import c04_workspace
    from test_p03_c04_live_evidence import DECISION, _make_case

    def prof_card(start, end, poc, **chg):
        stamp = min(end + 1000, DECISION)
        base = dict(
            start_ms=start, end_ms=end, availability_ms=stamp, receipt_ms=stamp,
            retrieved_ms=stamp,
            observed_minutes=(end - start) // 60_000, expected_minutes=(end - start) // 60_000,
            profile_prices_display={"poc": poc, "vah": poc + 2.0, "val": poc - 1.0})
        base.update(chg)
        return qualified(**base)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        case, _ho, ho_sha = _make_case(root)
        fake_v4_db = root / 'collector_v4.sqlite3'
        fake_v4_db.write_bytes(b'')
        ws = c04_workspace.C04Workspace(
            case, run_id='research-p03-live', cutoff_ms=DECISION - 4 * 3_600_000,
            handover_sha256=ho_sha, decision_ms=DECISION,
            collector_v4_path=fake_v4_db, live_output_dir=root / 'c04_fnd01',
            live_clock=lambda: DECISION - 100,
        )
        w1 = (DECISION - 1800_000, DECISION - 900_000)
        w2 = (DECISION - 900_000, DECISION)
        with mock.patch('collector_v4.CollectorV4Reader.summarize_window',
                        return_value=[prof_card(w1[0], w1[1], 100.0)]):
            h1 = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'profile',
                                               'start_ms': w1[0], 'end_ms': w1[1], 'detail': True})['handle']
        with mock.patch('collector_v4.CollectorV4Reader.summarize_window',
                        return_value=[prof_card(w2[0], w2[1], 101.0)]):
            h2 = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'profile',
                                               'start_ms': w2[0], 'end_ms': w2[1], 'detail': True})['handle']
        # Qualified: consistent positive behaviour across ops.
        assert ws.dispatch('live_v4_primitives', {'op': 'lvn_zones', 'handle_id': h1, 'symbol': 'BTCUSDT'})['status'] == 'ok'
        assert ws.dispatch('live_v4_primitives', {'op': 'footprint_imbalance', 'handle_id': h1, 'symbol': 'BTCUSDT'})['status'] == 'ok'
        assert ws.dispatch('live_v4_primitives', {'op': 'flow_breadth', 'handle_id': h1})['status'] == 'ok'
        assert ws.dispatch('live_v4_primitives', {'op': 'delta_displacement', 'handle_id': h1, 'symbol': 'BTCUSDT',
                                                  'first_open': 100.0, 'last_close': 101.0})['status'] == 'ok'
        mig = ws.dispatch('live_v4_primitives', {'op': 'poc_migration', 'handles': [h1, h2], 'symbol': 'BTCUSDT'})
        assert mig['status'] == 'ok' and mig['points'] == 2

        pcard = prof_card(w2[0], w2[1], 101.0, quality='partial', status='insufficient',
                          observed_minutes=14, partial_reasons=['incomplete_minute_coverage'])
        with mock.patch('collector_v4.CollectorV4Reader.summarize_window', return_value=[pcard]):
            hp = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'profile',
                                               'start_ms': w2[0], 'end_ms': w2[1], 'detail': True})['handle']
        assert ws.dispatch('live_v4_primitives', {'op': 'lvn_zones', 'handle_id': hp, 'symbol': 'BTCUSDT'})['status'] == 'insufficient'
        assert ws.dispatch('live_v4_primitives', {'op': 'footprint_imbalance', 'handle_id': hp, 'symbol': 'BTCUSDT'})['status'] == 'insufficient'
        assert ws.dispatch('live_v4_primitives', {'op': 'flow_breadth', 'handle_id': hp})['status'] == 'insufficient'
        assert ws.dispatch('live_v4_primitives', {'op': 'delta_displacement', 'handle_id': hp, 'symbol': 'BTCUSDT',
                                                  'first_open': 100.0, 'last_close': 101.0})['status'] == 'insufficient'
        mig_p = ws.dispatch('live_v4_primitives', {'op': 'poc_migration', 'handles': [h1, hp], 'symbol': 'BTCUSDT'})
        assert mig_p['status'] == 'insufficient'
        assert len(mig_p['excluded_profiles']) == 1


def test_breadth_requires_aligned_windows():
    cards = [qualified(), qualified("ETHUSDT", start_ms=900_000, end_ms=1_800_000)]
    result = am.v4_flow_breadth(cards)
    assert result['status'] == 'insufficient'
    assert result['evaluated_symbols'] == 0
    assert result['unevaluated_symbols'] == ['BTCUSDT', 'ETHUSDT']


def test_displacement_requires_v4_window_prices():
    result = am.v4_delta_displacement(qualified(first_open_display=None), 100.0, 101.0)
    assert result['status'] == 'insufficient'
    assert 'window open/close' in result['reason']


def test_poc_duplicate_same_value_with_different_window_is_ambiguous():
    result = am.poc_migration_velocity([
        qualified(start_ms=0), qualified(start_ms=60_000),
        qualified(start_ms=900_000, end_ms=1_800_000),
    ])
    assert result['status'] == 'insufficient'


def test_unbounded_card_cannot_be_qualified_at_decision():
    assert discovery.collector_window_facts(
        qualified(end_ms=None), decision_ms=990_001)['status'] == 'unavailable'
