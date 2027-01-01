"""Gate 1 WP02 closure tests: multipath economics structural default, sensitivity, and exact exchange filters."""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from c04_economics import evaluate_multipath_scenario, evaluate_scenarios_batch
from c04_frozen import FrozenSnapshot


# Exact archived Gate 1 witness scenarios from validation_receipt.json (research-20270101T110859Z-f51add32)
ARCHIVED_WITNESSES = [
    {
        'scenario_id': 'enj-retake-failure',
        'symbol': 'ENJUSDT',
        'direction': 'short',
        'entry_price': 0.01826,
        'invalidation_level': 0.01856,
        'first_obstacle': 0.01813,
        'distant_objective': 0.01688,
        'expiry_exit_price': 0.01826,
        'fee_rt_bps': 10.0,
        'slippage': {'status': 'measured', 'notional_usd': 15000.0, 'buy_bps': 11.1357, 'sell_bps': 11.4265},
        'funding_rate_pct': -0.059721,
        'funding_cadence_hours': 4.0,
        'funding_settlements': 1,
        'notional_usd': 15000.0,
        'expected_structural_pr_r': -0.419489,
        'expected_be_pr_r': -0.014482,
    },
    {
        'scenario_id': 'hype-renewed-reclaim',
        'symbol': 'HYPEUSDT',
        'direction': 'long',
        'entry_price': 71.915,
        'invalidation_level': 71.369,
        'first_obstacle': 72.176,
        'distant_objective': 72.244,
        'expiry_exit_price': 71.915,
        'fee_rt_bps': 10.0,
        'slippage': {'status': 'measured', 'notional_usd': 15000.0, 'buy_bps': 0.9434, 'sell_bps': 0.1562},
        'funding_rate_pct': 0.005,
        'funding_cadence_hours': 4.0,
        'funding_settlements': 0,
        'notional_usd': 15000.0,
        'expected_structural_pr_r': -0.355249,
        'expected_be_pr_r': 0.080977,
    },
    {
        'scenario_id': 'ldo-shelf-renewal',
        'symbol': 'LDOUSDT',
        'direction': 'long',
        'entry_price': 0.2297,
        'invalidation_level': 0.2280,
        'first_obstacle': 0.2315,
        'distant_objective': 0.2319,
        'expiry_exit_price': 0.2297,
        'fee_rt_bps': 10.0,
        'slippage': {'status': 'measured', 'notional_usd': 15000.0, 'buy_bps': 8.1749, 'sell_bps': 7.5456},
        'funding_rate_pct': 0.01,
        'funding_cadence_hours': 8.0,
        'funding_settlements': 0,
        'notional_usd': 15000.0,
        'expected_structural_pr_r': -0.236075,
        'expected_be_pr_r': 0.134975,
    },
]


@pytest.mark.parametrize('case', ARCHIVED_WITNESSES, ids=[c['scenario_id'] for c in ARCHIVED_WITNESSES])
def test_wp02_omitted_after_partial_stop_defaults_to_structural_stop(case):
    """Negative/positive closure: omitting after_partial_stop NEVER silently assumes breakeven."""
    res = evaluate_multipath_scenario(
        case['direction'],
        entry_price=case['entry_price'],
        invalidation_level=case['invalidation_level'],
        first_obstacle=case['first_obstacle'],
        distant_objective=case['distant_objective'],
        invalidation_mechanism='closed_bar',
        partial_exit_fraction=0.5,
        expiry_exit_price=case['expiry_exit_price'],
        fee_rt_bps=case['fee_rt_bps'],
        slippage=case['slippage'],
        slippage_includes_spread=True,
        funding_rate_pct=case['funding_rate_pct'],
        funding_cadence_hours=case['funding_cadence_hours'],
        funding_settlements=case['funding_settlements'],
        notional_usd=case['notional_usd'],
        symbol=case['symbol'],
    )
    assert res['after_partial_stop_policy'] == 'structural_stop_default_unspecified'
    assert res['management_policy_unspecified'] is True
    assert res['levels']['raw']['after_partial_stop'] == pytest.approx(case['invalidation_level'], rel=1e-9)
    pr_r = res['paths']['partial_exit_then_reversal']['net_r']
    assert pr_r == pytest.approx(case['expected_structural_pr_r'], abs=1e-5)
    assert pr_r < case['expected_be_pr_r'] - 0.35
    assert res['structural_partial_reversal_sensitivity']['net_r'] == pytest.approx(pr_r, abs=1e-6)
    assert res['filter_source'] == 'missing'


@pytest.mark.parametrize('case', ARCHIVED_WITNESSES, ids=[c['scenario_id'] for c in ARCHIVED_WITNESSES])
def test_wp02_explicit_breakeven_allowed_with_structural_sensitivity(case):
    """Explicit after_partial_stop=entry is permitted, labeled explicit_breakeven, and paired with structural sensitivity."""
    res = evaluate_multipath_scenario(
        case['direction'],
        entry_price=case['entry_price'],
        invalidation_level=case['invalidation_level'],
        first_obstacle=case['first_obstacle'],
        distant_objective=case['distant_objective'],
        invalidation_mechanism='closed_bar',
        partial_exit_fraction=0.5,
        after_partial_stop=case['entry_price'],
        expiry_exit_price=case['expiry_exit_price'],
        fee_rt_bps=case['fee_rt_bps'],
        slippage=case['slippage'],
        slippage_includes_spread=True,
        funding_rate_pct=case['funding_rate_pct'],
        funding_cadence_hours=case['funding_cadence_hours'],
        funding_settlements=case['funding_settlements'],
        notional_usd=case['notional_usd'],
        symbol=case['symbol'],
    )
    assert res['after_partial_stop_policy'] == 'explicit_breakeven'
    assert res['management_policy_unspecified'] is False
    assert res['paths']['partial_exit_then_reversal']['net_r'] == pytest.approx(case['expected_be_pr_r'], abs=1e-5)
    assert res['structural_partial_reversal_sensitivity']['net_r'] == pytest.approx(case['expected_structural_pr_r'], abs=1e-5)


def test_wp02_ldo_02300_barrier_and_off_tick_midpoint_rounding():
    """LDOUSDT off-tick midpoint 0.228675 with tick_size=0.0001 rounds conservatively without crashing."""
    res = evaluate_multipath_scenario(
        'long',
        entry_price=0.228675,
        invalidation_level=0.2248,
        first_obstacle=0.2300,
        distant_objective=0.2390,
        partial_exit_fraction=0.5,
        fee_rt_bps=10.0,
        slippage_bps=5.0,
        funding_rate_pct=0.0,
        funding_cadence_hours=8.0,
        funding_settlements=0,
        symbol='LDOUSDT',
        tick_size=0.0001,
        lot_size=1.0,
        min_notional_usd=5.0,
        notional_usd=500.0,
    )
    assert res['levels']['raw']['entry'] == pytest.approx(0.228675, rel=1e-9)
    assert res['levels']['effective']['entry'] == pytest.approx(0.2287, rel=1e-9)
    assert res['levels']['rounding_drag_bps']['entry_drag_bps'] > 0.0
    assert res['filter_source'] == 'explicit_caller'
    assert res['paths']['partial_exit_then_reversal']['net_r'] < -0.35

    # Below min_notional rejects deterministically
    res_tiny = evaluate_multipath_scenario(
        'long',
        entry_price=0.228675,
        invalidation_level=0.2248,
        first_obstacle=0.2300,
        distant_objective=0.2390,
        fee_rt_bps=10.0,
        slippage_bps=5.0,
        funding_rate_pct=0.0,
        funding_cadence_hours=8.0,
        funding_settlements=0,
        symbol='LDOUSDT',
        tick_size=0.0001,
        lot_size=1.0,
        min_notional_usd=5.0,
        notional_usd=3.0,
    )
    assert res_tiny['disposition'] == 'rejected'
    assert any(r['code'] == 'below_min_notional' for r in res_tiny['disposition_reasons'])


def test_wp02_evaluate_scenarios_batch_propagates_multipath_structural_default():
    batch = evaluate_scenarios_batch([
        {
            'id': 'ldo_batch',
            'symbol': 'LDOUSDT',
            'direction': 'long',
            'entry_low': 0.2285,
            'entry_high': 0.22885,
            'invalidation': 0.2248,
            'targets': [0.2314, 0.2390],
            'first_obstacle': 0.2314,
            'distant_objective': 0.2390,
            'fee_rt_bps': 10.0,
            'slippage_bps': 5.0,
            'funding_rate_pct': 0.0,
            'funding_cadence_hours': 8.0,
            'funding_settlements': 0,
            'tick_size': 0.0001,
        }
    ])
    assert batch['ok_count'] == 1, batch['results']
    item = batch['results'][0]
    assert item['multipath']['after_partial_stop_policy'] == 'structural_stop_default_unspecified'
    assert item['multipath']['paths']['partial_exit_then_reversal']['net_r'] < -0.20
    assert item['exchange_filters']['filter_source'] == 'explicit_caller'


def test_wp02_frozen_snapshot_symbol_filters_exact_and_missing(tmp_path):
    """FrozenSnapshot.symbol_filters reads exact exchange_info from kv_evidence and returns missing when absent."""
    db_path = tmp_path / 'evidence_snapshot.sqlite'
    con = sqlite3.connect(str(db_path))
    con.execute('CREATE TABLE kv_evidence (key TEXT PRIMARY KEY, value_json TEXT)')
    ex_info = {
        'symbols': [
            {
                'symbol': 'LDOUSDT',
                'filters': [
                    {'filterType': 'PRICE_FILTER', 'tickSize': '0.0001'},
                    {'filterType': 'LOT_SIZE', 'stepSize': '1'},
                    {'filterType': 'MIN_NOTIONAL', 'notional': '5'},
                ],
            }
        ]
    }
    con.execute('INSERT INTO kv_evidence(key, value_json) VALUES (?, ?)', ('exchange_info', json.dumps(ex_info)))
    con.commit()
    con.close()

    snap = object.__new__(FrozenSnapshot)
    snap.root = tmp_path
    snap.path = db_path
    snap._conn = lambda: sqlite3.connect(str(db_path))

    flt = snap.symbol_filters('LDOUSDT')
    assert flt == {'tick_size': 0.0001, 'lot_size': 1.0, 'min_notional_usd': 5.0, 'filter_source': 'snapshot_exchange_info'}

    miss = snap.symbol_filters('UNKNOWNUSDT')
    assert miss == {'tick_size': None, 'lot_size': None, 'min_notional_usd': None, 'filter_source': 'missing'}
