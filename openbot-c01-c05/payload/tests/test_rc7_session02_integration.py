"""Offline regressions for the Session 01 monitoring and acquisition interfaces."""

from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from test_rc7_session01_reliability import _make_plan, _open_position, acq, rt_mod, worker_mod


T0 = 1_798_368_600_000


def test_partial_target_keeps_fresh_executed_last_and_uses_no_stale_quote(tmp_path):
    runtime = rt_mod.C05Runtime(tmp_path / 'c05.sqlite3')
    sym = 'AAVEUSDT'
    plan = _make_plan('aave', sym, T0, stop=90.0, targets=(102.0, 115.0))
    plan['metrics'][0]['max_age_ms'] = 3_000
    plan['management_rules'] = [{
        'id': 'tp1', 'action': 'PARTIAL_EXIT', 'fraction': 0.45,
        'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '102'},
    }]
    position = _open_position(runtime, plan, entry=100.0, t0=T0)
    # The previous BBO is stale after quote demotion. New lightweight mark
    # frames cannot hide a TP1 trade or make stale execution prices eligible.
    runtime.hub.ingest_tick(sym, last=99.5, bid=99.4, ask=99.6, observation_ms=T0, available_ms=T0)
    ws = worker_mod.BinanceBookTickerWS(runtime.hub, symbols_fn=lambda: [sym])
    ws.process_frame(
        '{"stream":"aaveusdt@miniTicker","data":{"e":"24hrMiniTicker","s":"AAVEUSDT","E":1798368620000,"c":"102.1"}}',
        avail_ms=T0 + 20_000,
    )
    runtime.hub.ingest_tick(
        sym, last=101.8, mark=101.8, mark_index_only=True,
        observation_ms=T0 + 20_500, available_ms=T0 + 20_500,
    )
    check = runtime.hub.latest_tick(sym)
    assert check['last'] == 102.1
    assert check['last_price_basis'] == 'mini_ticker_last'
    assert rt_mod.V2MetricView(runtime.hub).metric(plan['metrics'][0], T0 + 23_200) is None

    outcome = runtime.tier1.step(now_ms=T0 + 21_000)
    assert [a['action'] for a in outcome['actions'] if a.get('rule_id') == 'tp1'] == ['PARTIAL_EXIT']
    remaining = runtime.store.get_open_position(plan['plan_id'])
    assert remaining['qty_remaining'] == pytest.approx(position['qty_initial'] * 0.55)
    assert remaining['realized_pnl_usd'] > 0
    assert runtime.tier1._executable_bbo_age(check, T0 + 21_000) == 21_000


def test_fast_promotion_accepts_new_quote_without_rolling_back_last(tmp_path):
    runtime = rt_mod.C05Runtime(tmp_path / 'c05.sqlite3')
    sym = 'MOVEUSDT'
    plan = _make_plan('move', sym, T0, max_chase=None)
    runtime.store.commit_handover_plans(bundle_id='b:move', c04_run_id='c04', state_revision=1, plans=[plan])
    runtime.hub.ingest_tick(sym, last=101.1, observation_ms=T0, available_ms=T0)
    assert sym not in runtime.hub.discover_strategy_dependencies(runtime.store, now_ms=T0)['book_ticker_symbols']
    runtime.hub.ingest_tick(sym, last=100.0, observation_ms=T0 + 4_000, available_ms=T0 + 4_000)
    assert sym in runtime.hub.discover_strategy_dependencies(runtime.store, now_ms=T0 + 4_000)['book_ticker_symbols']
    runtime.hub.ingest_tick(
        sym, last=99.8, bid=99.7, ask=99.9, observation_ms=T0 + 3_900, available_ms=T0 + 4_100,
    )
    tick = runtime.hub.latest_tick(sym)
    assert tick['last'] == 100.0
    assert tick['bid'] == 99.7
    assert runtime.tier1._executable_bbo_age(tick, T0 + 4_100) == 200


def test_cold_invalid_observation_cannot_block_valid_quote_or_funding(tmp_path):
    runtime = rt_mod.C05Runtime(tmp_path / 'c05.sqlite3')
    sym = 'AAVEUSDT'
    runtime.hub.ingest_tick(
        sym, last=140.0, bid=139.9, ask=140.1,
        observation_ms=T0 + 50_000, available_ms=T0,
    )
    runtime.hub.ingest_funding_snapshot(
        sym, last_funding_rate=0.04, mark_price=140.0, next_funding_time_ms=T0 + 200_000,
        observation_ms=T0 + 50_000, available_ms=T0,
    )
    runtime.hub.ingest_funding_snapshot(
        sym, last_funding_rate=0.001, mark_price=100.0, next_funding_time_ms=T0 + 200_000,
        observation_ms=T0 + 100, available_ms=T0 + 100,
    )
    runtime.hub.ingest_tick(
        sym, last=100.0, bid=99.9, ask=100.1,
        observation_ms=T0 + 100, available_ms=T0 + 100,
    )
    current = runtime.hub.latest_tick(sym)
    assert not current['clock_inconsistent']
    assert current['last'] == 100.0
    assert runtime.hub.latest_funding(sym)['rate_pct'] == pytest.approx(0.1)


def test_resting_order_holds_reservation_and_cannot_replay_outage_bar(tmp_path):
    runtime = rt_mod.C05Runtime(tmp_path / 'c05.sqlite3')
    _open_position(runtime, _make_plan('aave', 'AAVEUSDT', T0), entry=100.0, t0=T0)
    plan = _make_plan('move', 'MOVEUSDT', T0, max_chase=None)
    runtime.store.commit_handover_plans(
        bundle_id='b:move', c04_run_id='c04', state_revision=2, plans=[plan], ts_ms=T0,
    )
    for sym in ('AAVEUSDT', 'MOVEUSDT'):
        runtime.hub.ingest_tick(sym, last=100.0, bid=99.99, ask=100.01, observation_ms=T0, available_ms=T0)
    runtime.tier1.step(now_ms=T0)
    assert runtime.store.get_plan('move')['state'] == 'SIM_ORDER_SUBMITTED'
    initial_risk = runtime.portfolio.risk_capacity_summary()['active_portfolio_risk_usd']
    runtime.tier1.step(now_ms=T0 + 20_000)
    assert runtime.store.get_meta('working_order:move')['protection_pause_ms'] == T0 + 20_000

    runtime.hub.ingest_bar(
        'MOVEUSDT', '1m', open_time_ms=T0 + 30_000, close_time_ms=T0 + 90_000,
        o=100.0, h=100.4, l=99.5, c=100.1, v=12.0, qv=1200.0,
        observation_ms=T0 + 90_000, available_ms=T0 + 90_000, closed=True,
    )
    runtime.tier1.step(now_ms=T0 + 90_000)
    assert runtime.store.get_open_position('move') is None
    assert runtime.store.get_open_position('aave') is not None
    runtime.hub.ingest_tick(
        'AAVEUSDT', last=100.0, bid=99.99, ask=100.01, observation_ms=T0 + 95_000, available_ms=T0 + 95_000,
    )
    runtime.tier1.step(now_ms=T0 + 95_000)
    assert runtime.store.get_plan('move')['state'] == 'SIM_ORDER_SUBMITTED'
    assert runtime.store.get_open_position('move') is None
    assert runtime.store.get_meta('working_order:move')['protection_resumed_ms'] == T0 + 95_000
    assert runtime.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == initial_risk

    # A newly observed, fully post-recovery bar can fill the original order.
    runtime.hub.ingest_bar(
        'MOVEUSDT', '1m', open_time_ms=T0 + 120_000, close_time_ms=T0 + 180_000,
        o=100.0, h=100.4, l=99.5, c=100.1, v=12.0, qv=1200.0,
        observation_ms=T0 + 180_000, available_ms=T0 + 180_000, closed=True,
    )
    runtime.hub.ingest_tick(
        'AAVEUSDT', last=100.0, bid=99.99, ask=100.01, observation_ms=T0 + 180_000, available_ms=T0 + 180_000,
    )
    runtime.tier1.step(now_ms=T0 + 180_000)
    assert runtime.store.get_open_position('move') is not None


def test_protective_rest_does_not_inherit_normal_failure():
    class Transport:
        def __call__(self, path, params):
            if threading.current_thread().name.startswith('normal'):
                normal_started.set()
                assert allow_normal_exit.wait(5)
                raise acq.core.BudgetExhausted('normal budget exhausted')
            return {'price': '100'}

    normal_started = threading.Event()
    allow_normal_exit = threading.Event()
    client = acq.C03BoundedClient(Transport())
    path = '/fapi/v1/premiumIndex'
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='normal') as pool:
        pending = pool.submit(client.get, path, {'symbol': 'AAVEUSDT'})
        try:
            assert normal_started.wait(5)
            assert client.get(path, {'symbol': 'AAVEUSDT'}, priority='critical') == {'price': '100'}
            assert client.last_retrieved_ms() is not None
        finally:
            allow_normal_exit.set()
        with pytest.raises(acq.core.BudgetExhausted):
            pending.result(timeout=5)
