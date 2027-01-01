"""DEV12 readiness replay with causal synthetic market observations and real shadow transitions."""

from copy import deepcopy
from contextlib import closing
import json
import sqlite3

import pytest

import c05_runtime
from test_rc7_s2_strategy_fidelity import DECISION, HOUR, MIN, SYMBOL, accept, close_bar, ingest_bar
from test_rc7_session02_strategy import _typed_strategy


def _declared_market_path(tmp_path, *, declared=True, order_type='limit', evidence=None):
    handover, proposal = _typed_strategy()
    scenario = handover['opportunities'][0]['scenarios'][0]
    tree = {
        'kind': 'all',
        'conditions': [
            {'kind': 'metric', 'metric': deepcopy(proposal['metrics'][0]), 'unit': 'price'},
            {'kind': 'metric', 'metric': deepcopy(proposal['metrics'][1]), 'unit': 'price'},
            {'kind': 'metric', 'unit': 'bps', 'op': 'lte', 'value': 8, 'recheck': True,
             'metric': {'id': 'operating_depth', 'symbol': SYMBOL, 'lane': None,
                        'capability': 'l2.rt_slippage_bps', 'params': {'notional_usd': 1000},
                        'max_age_ms': 15_000, 'required': True}},
        ],
    }
    thesis = {'kind': 'qualitative', 'id': 'local_and_benchmark_review',
              'description': 'Review both closes and require acceptable operating-size depth.'}
    if declared:
        thesis['evidence'] = tree if evidence is None else evidence
    conditions = scenario['conditions']
    conditions['readiness'] = {'kind': 'all', 'conditions': [conditions['readiness'], thesis]}
    proposal['disposition'] = 'monitor_only'
    proposal['sizing_and_costs']['order_type'] = order_type
    proposal['clocks']['entry_expiry_ts'] = DECISION + HOUR + 5 * MIN
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    result = accept(app, handover=handover, proposal=proposal)
    assert result['status'] == 'consumed', result
    assert accept(app, handover=handover, proposal=proposal)['status'] == 'duplicate_ignored'
    parent = result['plan_ids'][0]
    _bars(app)
    return app, parent


def _bars(app):
    now = DECISION + HOUR
    ingest_bar(app, '1h', close_bar('1h', 60, 102))
    app.hub.ingest_bar('BTCUSDT', '1h', open_time_ms=DECISION, close_time_ms=now - 1, closed=True,
                       o=49_500, c=49_500, h=49_520, l=49_480, v=10, qv=495_000,
                       observation_ms=now - 1, available_ms=now)


def _market(app, now, *, quality='good', last=102):
    app.hub.ingest_tick(SYMBOL, last=last, bid=last - 0.01, ask=last + 0.01, ts_ms=now)
    if quality != 'missing':
        spread = 0.20 if quality == 'expensive' else 0.01
        qty = '0.1' if quality == 'thin' else '500'
        app.hub.ingest_l2_book(SYMBOL, {'bids': [[str(last - spread), qty]],
                                       'asks': [[str(last + spread), qty]]},
                               observation_ms=now - 1, available_ms=now)


def _response(refs=('metric:invalidation_close', 'metric:btc_close')):
    return {'action': 'promote_monitor_only', 'readiness_adjudications': [{
        'condition_id': 'local_and_benchmark_review', 'evidence_ids': list(refs),
        'finding': 'Both closed observations support the declared scenario.'}]}


def _review(app, parent, now):
    return app.tier3.prepare_async_consultation(
        parent, reason='monitor_only_promotion_review', episode_key='dev12-review',
        now_ms=now, allow_refresh=False,
    )


@pytest.mark.parametrize('delay_ms', [0, 65_000, 130_000])
def test_worker_rechecks_book_at_promotion_and_before_fill(tmp_path, delay_ms):
    app, parent = _declared_market_path(tmp_path, order_type='market')
    now = DECISION + HOUR
    assert SYMBOL in app.hub.discover_strategy_dependencies(app.store, now_ms=now)['l2_symbols']
    _market(app, now, quality='missing')
    waiting = _review(app, parent, now)
    assert waiting['status'] == 'readiness_evidence_pending', waiting
    _market(app, now)
    ready = _review(app, parent, now)
    assert ready['ready'], ready
    applied_ms = now + delay_ms
    if delay_ms:
        _market(app, applied_ms)
    blocked = app.tier3.apply_response(parent, snapshot=ready['snapshot'],
                                      response=_response(('metric:invalidation_close',)),
                                      current_price=102, now_ms=applied_ms)
    assert not blocked['applied'] and app.store.get_plan(parent)['state'] == 'MONITOR_ONLY', blocked
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0
    promoted = app.tier3.apply_response(parent, snapshot=ready['snapshot'], response=_response(),
                                       current_price=102, now_ms=applied_ms)
    assert promoted['applied'], promoted
    child = promoted['plan_id']
    assert app.store.get_plan(parent)['state'] == 'SUPERSEDED'
    assert app.store.get_plan(child)['state'] == 'ARMED'
    receipt = app.store.get_meta(f'readiness_adjudication:{child}')['conditions']['local_and_benchmark_review']
    assert receipt['worker_checks_at_dispatch']['metric:operating_depth']['observed_ms'] == now - 1
    assert receipt['worker_checks_at_confirmation']['metric:operating_depth']['observed_ms'] == applied_ms - 1
    duplicate = app.tier3.apply_response(parent, snapshot=ready['snapshot'], response=_response(),
                                        current_price=102, now_ms=applied_ms)
    assert not duplicate['applied'] and len(app.store.list_plans()) == 2
    _market(app, applied_ms + 1, quality='expensive')
    app.step_tick(now_ms=applied_ms + 1)
    assert app.store.get_open_position(child) is None
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0
    _market(app, applied_ms + 2)
    filled = app.step_tick(now_ms=applied_ms + 2)
    assert filled['execution_authorized'] is False
    assert app.store.get_open_position(child) is not None, filled
    expiry = app.store.get_plan(child)['plan']['clocks']['entry_expiry_ts']
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    _market(app, expiry + 1)
    app.step_tick(now_ms=expiry + 1)
    assert app.store.get_open_position(child) is not None
    _market(app, expiry + 2, last=93)
    result = app.step_tick(now_ms=expiry + 2)
    assert result['execution_authorized'] is False
    assert app.store.get_plan(child)['state'] == 'SIM_CLOSED', result
    positions = app.store.list_positions()
    assert len(positions) == 1 and positions[0]['realized_pnl_usd'] < 0
    assert positions[0]['qty_remaining'] == 0
    assert positions[0]['incurred_fees_usd'] > 0
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0


@pytest.mark.parametrize('adverse', ['expensive', 'thin', 'missing', 'price_move'])
def test_delay_with_unqualified_book_or_incompatible_price_preserves_watch_and_risk(tmp_path, adverse):
    app, parent = _declared_market_path(tmp_path)
    now = DECISION + HOUR
    _market(app, now)
    ready = _review(app, parent, now)
    assert ready['ready'], ready
    at = now + 65_000
    last = 103 if adverse == 'price_move' else 102
    _market(app, at, quality=adverse, last=last)
    result = app.tier3.apply_response(parent, snapshot=ready['snapshot'], response=_response(),
                                      current_price=last, now_ms=at)
    assert not result['applied'], result
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'
    assert len(app.store.list_plans()) == 1 and not app.store.list_positions()
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0


def test_legacy_untyped_review_cannot_arm_from_candle_evidence(tmp_path):
    app, parent = _declared_market_path(tmp_path, declared=False)
    now = DECISION + HOUR
    _market(app, now)
    assert _review(app, parent, now)['status'] == 'readiness_evidence_pending'
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now)
    result = app.tier3.apply_response(parent, snapshot=snapshot, response=_response(('metric:invalidation_close',)),
                                      current_price=102, now_ms=now)
    assert not result['applied'] and 'unresolved' in result['validation']['reason'], result
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'
    assert not app.store.list_positions()
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0


def test_readiness_distinguishes_normal_budget_checkpoint_from_scheduled_depth(tmp_path):
    app, parent = _declared_market_path(tmp_path)
    now = DECISION + HOUR
    _market(app, now, quality='missing')
    # A client exists but the worker-wide application limit blocks normal acquisition.
    app.hub.native_client = object()
    scheduled = _review(app, parent, now)
    assert scheduled['requirements']['local_and_benchmark_review']['observations']['metric:operating_depth'] == 'scheduled'
    app.store.set_meta('application_restrictive_checkpoint', {'state': 'soft_exceeded'})
    waiting = _review(app, parent, now)
    assert waiting['requirements']['local_and_benchmark_review']['observations']['metric:operating_depth'] == 'budget_exhausted'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'


def test_promotion_rejects_changed_operating_size_without_reserving_risk(tmp_path):
    app, parent = _declared_market_path(tmp_path)
    now = DECISION + HOUR
    _market(app, now)
    ready = _review(app, parent, now)
    response = _response()
    response['updates'] = {'sizing_and_costs': {'reference_notional_usd': 1500}}
    outcome = app.tier3.apply_response(parent, snapshot=ready['snapshot'], response=response,
                                       current_price=102, now_ms=now)
    assert not outcome['applied'], outcome
    assert 'size' in str(outcome['validation']), outcome
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0


def test_no_fill_working_order_expiry_survives_restart(tmp_path):
    app, parent = _declared_market_path(tmp_path)
    now = DECISION + HOUR
    _market(app, now)
    ready = _review(app, parent, now)
    promoted = app.tier3.apply_response(parent, snapshot=ready['snapshot'], response=_response(),
                                       current_price=102, now_ms=now)
    assert promoted['applied'], promoted
    child = promoted['plan_id']
    state = app.step_tick(now_ms=now)
    assert app.store.get_plan(child)['state'] == 'SIM_ORDER_SUBMITTED', state
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] > 0
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    assert app.store.get_plan(child)['state'] == 'SIM_ORDER_SUBMITTED'
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] > 0
    expiry = app.store.get_plan(child)['plan']['clocks']['entry_expiry_ts']
    app.step_tick(now_ms=expiry)
    assert app.store.get_plan(child)['state'] == 'EXPIRED_ENTRY'
    assert not app.store.list_positions()
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0


def test_flow_and_oi_are_scoped_and_required_in_the_dispatch(tmp_path):
    _, proposal = _typed_strategy()
    tree = {'kind': 'all', 'conditions': [
        {'kind': 'metric', 'unit': 'price', 'metric': deepcopy(proposal['metrics'][1])},
        {'kind': 'metric', 'unit': 'fraction', 'op': 'gte', 'value': 0.2,
         'metric': {'id': 'flow', 'capability': 'v4.flow_delta_fraction', 'symbol': SYMBOL,
                    'lane': '15m', 'params': {'window_ms': 15 * MIN}, 'max_age_ms': 2 * MIN, 'required': True}},
        {'kind': 'metric', 'unit': 'pct', 'metric': {
            'id': 'oi', 'capability': 'snapshot.oi_change_pct', 'symbol': SYMBOL,
            'lane': '15m', 'params': {'window_ms': 15 * MIN}, 'max_age_ms': 2 * MIN, 'required': True}},
    ]}
    app, parent = _declared_market_path(tmp_path, evidence=tree)
    now = DECISION + HOUR
    _market(app, now, quality='missing')
    dependencies = app.hub.discover_strategy_dependencies(app.store, now_ms=now)
    assert dependencies['v4_window_requirements'][SYMBOL] == [('flow', 15 * MIN)]
    assert (SYMBOL, '15m') in dependencies['oi_period_requirements']
    assert not dependencies['l2_symbols']
    app.hub.ingest_oi_period(SYMBOL, '15m', timestamp_ms=now - 15 * MIN, sum_open_interest=100,
                             available_ms=now - 15 * MIN)
    app.hub.ingest_oi_period(SYMBOL, '15m', timestamp_ms=now, sum_open_interest=110, available_ms=now + 1)
    app.hub.ingest_v4_metrics(SYMBOL, 'profile', {'flow_delta_fraction': 0.3},
                              available_ms=now, window_ms=15 * MIN)
    missing = _review(app, parent, now)
    assert missing['status'] == 'readiness_evidence_pending'
    app.hub.ingest_v4_metrics(SYMBOL, 'flow', {'flow_delta_fraction': 0.3},
                              available_ms=now + 1, window_ms=15 * MIN)
    ready = _review(app, parent, now + 1)
    assert ready['ready'], ready
    refs = ('metric:btc_close', 'metric:flow', 'metric:oi')
    assert set(refs) == set(ready['snapshot']['readiness_evidence'])
    result = app.tier3.apply_response(parent, snapshot=ready['snapshot'], response=_response(refs),
                                      current_price=102, now_ms=now + 1)
    assert result['applied'], result


def test_market_book_changed_during_fill_keeps_portfolio_capacity(tmp_path, monkeypatch):
    app, parent = _declared_market_path(tmp_path, order_type='market')
    now = DECISION + HOUR
    _market(app, now)
    snapshot = _review(app, parent, now)['snapshot']
    result = app.tier3.apply_response(parent, snapshot=snapshot, response=_response(), current_price=102, now_ms=now)
    assert result['applied'], result
    child = result['plan_id']
    compute = c05_runtime.shadow_mod.compute_market_fill_price

    def replace_after_pricing(**kwargs):
        fill = compute(**kwargs)
        app.hub.ingest_l2_book(SYMBOL, {'bids': [['101.99', '600']], 'asks': [['102.01', '600']]},
                               observation_ms=now, available_ms=now)
        return fill

    with monkeypatch.context() as patch:
        patch.setattr(c05_runtime.shadow_mod, 'compute_market_fill_price', replace_after_pricing)
        result = app.step_tick(now_ms=now)
    assert any(action['action'] == 'FILL_BLOCKED_BOOK_CHANGED' for action in result['actions']), result
    assert app.store.get_open_position(child) is None
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0
    app.step_tick(now_ms=now + 1)
    assert app.store.get_open_position(child) is not None
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] > 0


def test_partial_market_entry_funding_and_protective_exit_reconcile_across_restart(tmp_path):
    _, proposal = _typed_strategy()
    evidence = {'kind': 'all', 'conditions': [
        {'kind': 'metric', 'metric': metric, 'unit': 'price'} for metric in proposal['metrics']
    ]}
    app, parent = _declared_market_path(tmp_path, order_type='market', evidence=evidence)
    now = DECISION + HOUR
    _market(app, now, quality='missing')
    app.hub.ingest_l2_book(SYMBOL, {'bids': [['101.99', '4']], 'asks': [['102.01', '4']]},
                           observation_ms=now - 1, available_ms=now)
    ready = _review(app, parent, now)
    assert ready['ready'], ready
    promoted = app.tier3.apply_response(parent, snapshot=ready['snapshot'], response=_response(),
                                       current_price=102, now_ms=now)
    assert promoted['applied'], promoted
    child = promoted['plan_id']
    fill = app.step_tick(now_ms=now)
    assert fill['execution_authorized'] is False
    assert app.store.get_plan(child)['state'] == 'SIM_PARTIAL_FILL', fill
    opened = app.store.get_open_position(child)
    assert opened['qty_initial'] == pytest.approx(4)
    assert opened['entry_avg_price'] == pytest.approx(102.01)
    assert opened['notional_usd'] == pytest.approx(408.04)
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] > 0

    db = tmp_path / 'shadow.sqlite3'
    app = c05_runtime.C05Runtime(db)
    assert app.store.get_open_position(child)['position_id'] == opened['position_id']
    boundary = now + MIN
    settlement = {SYMBOL: [{'settlement_ts_ms': boundary, 'available_ms': boundary+1,
                            'rate_pct': 0.1, 'mark_price': 102}]}
    assert app.reconcile_funding_settlements(settlement, now_ms=boundary) == []
    booked, = app.reconcile_funding_settlements(settlement, now_ms=boundary + 1)
    assert booked['boundary_qty'] == pytest.approx(4)
    assert booked['funding_cost_usd'] == pytest.approx(0.408)
    duplicate, = app.reconcile_funding_settlements(settlement, now_ms=boundary + 2)
    assert duplicate['status'] == 'duplicate_ignored'

    _market(app, boundary + 3, last=93)
    app.step_tick(now_ms=boundary + 3)
    app.step_tick(now_ms=boundary + 4)
    assert app.store.get_plan(child)['state'] == 'SIM_CLOSED'
    closed, = app.store.list_positions()
    assert closed['position_id'] == opened['position_id'] and closed['qty_remaining'] == 0
    assert app.portfolio.risk_capacity_summary()['active_portfolio_risk_usd'] == 0
    with closing(sqlite3.connect(db)) as conn:
        records = [(kind, json.loads(payload)) for kind, payload in conn.execute(
            "SELECT event_type,payload_json FROM events WHERE plan_id=? AND event_type IN ('SIM_FILL','SIM_EXIT')",
            (child,),
        )]
    assert len(records) == 2
    by_kind = dict(records)
    entry = by_kind['SIM_FILL']
    exit_event = by_kind['SIM_EXIT']
    gross = (exit_event['exit_price'] - entry['fill_price']) * entry['fill_qty']
    fees = entry['fee_usd'] + exit_event['exit_fee_usd']
    assert closed['realized_pnl_usd'] == pytest.approx(gross, abs=1e-6)
    assert closed['incurred_fees_usd'] == pytest.approx(fees)
    assert closed['incurred_funding_usd'] == pytest.approx(booked['funding_cost_usd'])
    assert exit_event['net_pnl_usd'] == pytest.approx(gross - fees - booked['funding_cost_usd'], abs=1e-6)
