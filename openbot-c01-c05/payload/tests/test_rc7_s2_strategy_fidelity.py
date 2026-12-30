"""Synthetic market evidence for RC7 C04-to-C05 ordered strategy confirmation."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from test_rc6_integrated_verification import _make_v2_plan

import c04_conditions as conditions
import c05_runtime as runtime
import c05_semantics as semantics


SYMBOL = 'LINKUSDT'
DECISION = 1_800_000_000_000
MIN = 60_000
HOUR = 60 * MIN
HANDLE = '1' * 32


def price(lane, op, level):
    return {
        'kind': 'price', 'symbol': SYMBOL, 'observation_type': 'closed_bar',
        'lane': lane, 'op': op, 'level': level, 'max_age_ms': HOUR,
        'reference_handle': HANDLE,
        'binding': {'handle_id': HANDLE, 'field': 'value_boundary', 'symbol': SYMBOL, 'lane': lane},
    }


def entry_sequence():
    return {
        'stages': [
            {'id': 'breakout', 'when': price('1h', 'gt', 105), 'max_wait_ms': 4 * HOUR},
            {'id': 'retest', 'when': {
                'kind': 'all', 'conditions': [price('15m', 'gte', 100), price('15m', 'lte', 102)],
            }, 'max_wait_ms': 35 * MIN},
            {'id': 'renewed_acceptance', 'when': {
                'kind': 'any', 'conditions': [price('15m', 'gte', 104), price('15m', 'eq', 102)],
            }, 'max_wait_ms': 30 * MIN},
        ],
        'completion_ttl_ms': 20 * MIN,
    }


def close_bar(lane, after_minutes, price_level, *, receipt_delay=0, closed=True):
    step = conditions.LANE_STEP_MS[lane] if lane != '1m' else MIN
    end = DECISION + after_minutes * MIN - 1
    return {
        'ct': end, 't': end - step + 1, 'c': price_level, 'closed': closed,
        'observation_end_ms': end, 'available_ms': end + receipt_delay,
    }


def sequence_outcome(sequence, history, *, minutes):
    return semantics.evaluate_entry_sequence(sequence, history, start_ms=DECISION, now_ms=DECISION + minutes * MIN)


def strategy():
    scenario = {
        'scenario_id': 'link_s1', 'direction': 'long',
        'invalidation': {'observation_type': 'closed_bar', 'lane': '1h', 'level': 95},
        'entry_sequence': entry_sequence(),
    }
    opportunity = {
        'opportunity_id': 'link', 'symbol': SYMBOL, 'direction': 'long',
        'thesis': 'Local resistance breaks, bids hold during a retest, then buyers reclaim the retest high.',
        'scenarios': [scenario],
    }
    return {
        'schema': 'openbot-c05-wp2-handover-v1', 'bundle_id': 'bundle-sequence',
        'c04_run_id': 'c04-strategy-sequence', 'source_cutoff_ms': DECISION - HOUR,
        'published_ms': DECISION, 'decision_ms': DECISION, 'opportunities': [opportunity],
        'execution_authorized': False,
    }


def plan():
    inv_metric = {
        'id': 'invalidation_close', 'capability': 'bar.close', 'lane': '1h', 'symbol': SYMBOL,
        'params': {}, 'max_age_ms': 2 * HOUR, 'required': True,
    }
    return _make_v2_plan(
        bundle_id='bundle-sequence', opp_id='link', symbol=SYMBOL, dec_ms=DECISION,
        direction='long', rlo=101, rhi=104, limit_price=102, stop_level=94, invalidation_level=95,
        targets=(118,), max_chase=107, min_r=1.1, notional=1000, risk_usd=150,
        metrics=[inv_metric], inv_expr={'kind': 'cmp', 'metric': 'invalidation_close', 'op': 'lt', 'value': '95'},
    )


def accept(app, *, handover=None, proposal=None):
    return app.ingest_handover(handover or strategy(), compiler_fn=lambda _: [proposal or plan()], ts_ms=DECISION)


def ingest_bar(app, lane, bar):
    price_level = bar['c']
    app.hub.ingest_bar(
        SYMBOL, lane, open_time_ms=bar['t'], close_time_ms=bar['ct'], closed=bar['closed'],
        o=price_level, c=price_level, h=price_level + 1, l=price_level - 1,
        v=10, qv=10 * price_level, observation_ms=bar['observation_end_ms'], available_ms=bar['available_ms'],
    )


def tick(app, minutes):
    now = DECISION + minutes * MIN
    app.hub.ingest_tick(SYMBOL, last=102, bid=101.99, ask=102.01, ts_ms=now)
    return app.step_tick(now_ms=now)


def test_ordered_mixed_lanes_reject_same_close_forming_future_and_expired_evidence():
    sequence = entry_sequence()
    conditions.validate_entry_sequence(sequence, SYMBOL)
    breakout = close_bar('1h', 60, 106)
    retest = close_bar('15m', 75, 102)
    renewal = close_bar('15m', 90, 104)
    history = {'1h': [breakout], '15m': [close_bar('15m', 45, 102), retest]}
    same_close = sequence_outcome(sequence, history, minutes=76)
    assert same_close == {'satisfied': False, 'awaiting_stage': 'renewed_acceptance'}
    history['15m'].append({**renewal, 'closed': False})
    assert not sequence_outcome(sequence, history, minutes=90)['satisfied']
    history['15m'][-1] = {**renewal, 'available_ms': renewal['ct'] + 2 * MIN}
    assert not sequence_outcome(sequence, history, minutes=90)['satisfied']
    completed = sequence_outcome(sequence, history, minutes=92)
    assert [w['close_ms'] for w in completed['witnesses']] == [breakout['ct'], retest['ct'], renewal['ct']]
    assert not sequence_outcome(sequence, history, minutes=111)['satisfied']


def test_sequence_can_use_later_valid_path_and_blocks_unknown_or_unbound_stages():
    sequence = entry_sequence()
    history = {
        '1h': [close_bar('1h', 60, 106), close_bar('1h', 120, 107)],
        '15m': [close_bar('15m', 135, 101), close_bar('15m', 150, 104)],
    }
    result = sequence_outcome(sequence, history, minutes=150)
    assert result['witnesses'][0]['close_ms'] == DECISION + 2 * HOUR - 1
    history['15m'].append(close_bar('15m', 135, 89))
    assert not sequence_outcome(sequence, history, minutes=150)['satisfied']
    sequence['stages'][0]['when'].pop('binding')
    with pytest.raises(ValueError, match='evidence-bound'):
        conditions.validate_entry_sequence(sequence, SYMBOL)
    sequence['stages'][0]['when'] = {'kind': 'qualitative', 'id': 'reclaim', 'description': 'unknown assessment'}
    with pytest.raises(ValueError, match='closed price'):
        conditions.validate_entry_sequence(sequence, SYMBOL)


def test_published_strategy_sequence_survives_restart_and_does_not_backdate_fills(tmp_path):
    db = tmp_path / 'shadow.sqlite3'
    app = runtime.C05Runtime(db)
    handover = strategy()
    proposal = plan()
    proposal['strategy_source'] = {'entry_sequence': None}
    pid = accept(app, handover=handover, proposal=proposal)['plan_ids'][0]
    authoritative = app.store.get_plan(pid)['plan']['strategy_source']
    assert authoritative['entry_sequence'] == handover['opportunities'][0]['scenarios'][0]['entry_sequence']
    assert authoritative['sequence_start_ms'] == DECISION
    requirements = app.hub.discover_strategy_dependencies(app.store)['bar_requirements']
    assert requirements[(SYMBOL, '15m')] > 2
    assert requirements[(SYMBOL, '1h')] > 2
    ingest_bar(app, '1h', close_bar('1h', 60, 106))
    ingest_bar(app, '15m', close_bar('15m', 75, 101))
    tick(app, 76)
    assert app.store.get_plan(pid)['state'] == 'ARMED'

    app = runtime.C05Runtime(db)
    ingest_bar(app, '15m', close_bar('15m', 90, 104))
    tick(app, 90)
    assert app.store.get_plan(pid)['state'] == 'ARMED'
    ingest_bar(app, '1h', close_bar('1h', 60, 106))
    ingest_bar(app, '15m', close_bar('15m', 75, 101))
    ingest_bar(app, '1m', close_bar('1m', 91, 101.5))
    tick(app, 92)
    assert app.store.get_plan(pid)['state'] == 'SIM_ORDER_SUBMITTED'
    assert app.store.get_open_position(pid) is None
    decision_evidence = app.store.list_decision_evidence(plan_id=pid)
    sequence_evidence = next(row['payload'] for row in decision_evidence if row['payload']['metrics'].get('entry_sequence_satisfied'))
    assert [ref['stage_id'] for ref in sequence_evidence['source_refs']] == ['breakout', 'retest', 'renewed_acceptance']

    # An order that remained resting after the old path expired must not fill
    # from a bar during its paused interval when new evidence re-arms it.
    tick(app, 111)
    ingest_bar(app, '1m', close_bar('1m', 114, 101.5))
    ingest_bar(app, '1h', close_bar('1h', 120, 106))
    ingest_bar(app, '15m', close_bar('15m', 135, 101))
    ingest_bar(app, '15m', close_bar('15m', 150, 104))
    tick(app, 150)
    assert app.store.get_open_position(pid) is None
    ingest_bar(app, '1m', close_bar('1m', 152, 101.5))
    tick(app, 152)
    assert app.store.get_open_position(pid)['entry_avg_price'] == pytest.approx(102)


@pytest.mark.parametrize('defect', ['mixed_ticks', 'wrong_lane', 'wrong_level', 'missing', 'ambiguous_scenario'])
def test_compiler_rejects_weakened_or_ambiguous_c04_strategy(tmp_path, defect):
    handover = strategy()
    proposal = plan()
    if defect == 'mixed_ticks':
        proposal['metrics'].append({
            'id': 'tick', 'capability': 'live.last', 'lane': None, 'symbol': SYMBOL,
            'params': {}, 'max_age_ms': MIN, 'required': False,
        })
        proposal['invalidation_expr'] = {'kind': 'any', 'children': [
            proposal['invalidation_expr'], {'kind': 'cmp', 'metric': 'tick', 'op': 'lt', 'value': '95'},
        ]}
    elif defect == 'wrong_lane':
        proposal['metrics'][0]['lane'] = '15m'
    elif defect == 'wrong_level':
        proposal['invalidation_expr']['value'] = '94'
    elif defect == 'missing':
        proposal['invalidation_expr'] = None
    else:
        scenarios = handover['opportunities'][0]['scenarios']
        scenarios.append({**deepcopy(scenarios[0]), 'scenario_id': 'link_s2'})
        proposal.pop('scenario_id')
    app = runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    result = accept(app, handover=handover, proposal=proposal)
    assert result['status'] == 'failed'
    errors = result['rejected_plans'][0]['errors']
    expected_path = 'scenario_id' if defect == 'ambiguous_scenario' else 'invalidation_expr'
    assert any(error['path'] == expected_path for error in errors)
    assert app.store.list_plans() == []


def test_advisory_confirmation_never_substitutes_for_sequence_and_does_not_block_it(tmp_path):
    app = runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    prep = plan()
    prep['metrics'].append({
        'id': 'tick', 'capability': 'live.last', 'lane': None, 'symbol': SYMBOL,
        'params': {}, 'max_age_ms': MIN, 'required': False,
    })
    prep['confirmation_expr'] = {'kind': 'cmp', 'metric': 'tick', 'op': 'gt', 'value': '103'}
    prep['entry_policy']['confirmation_mode'] = 'advisory'
    pid = accept(app, proposal=prep)['plan_ids'][0]
    ingest_bar(app, '1h', close_bar('1h', 60, 106))
    tick(app, 70)
    assert app.store.get_plan(pid)['state'] == 'ARMED'
    ingest_bar(app, '15m', close_bar('15m', 75, 101))
    ingest_bar(app, '15m', close_bar('15m', 90, 104))
    tick(app, 90)
    assert app.store.get_plan(pid)['state'] == 'SIM_ORDER_SUBMITTED'
    requests = tick(app, 91)['wake_candidates']
    assert not any(wake['reason'] == 'confirmation_contradicted' for wake in requests)


def test_monitor_promotion_requires_completed_source_sequence_and_preserves_origin(tmp_path):
    app = runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    watch = plan()
    watch['disposition'] = 'monitor_only'
    pid = accept(app, proposal=watch)['plan_ids'][0]

    def promote(minutes, updates):
        now = DECISION + minutes * MIN
        current = app.store.get_plan(pid)
        snapshot = app.tier3.snapshot_6_fields(current, price=102, now_ms=now)
        return app.tier3.apply_response(
            pid, snapshot=snapshot, response={'action': 'promote_monitor_only', 'updates': updates},
            current_price=102, now_ms=now,
        )

    assert promote(30, {})['validation']['status'] == 'entry_sequence_unconfirmed'
    assert promote(30, {'strategy_source': None})['validation']['status'] == 'immutable_strategy_source'
    ingest_bar(app, '1h', close_bar('1h', 60, 106))
    ingest_bar(app, '15m', close_bar('15m', 75, 101))
    ingest_bar(app, '15m', close_bar('15m', 90, 104))
    first = tick(app, 90)['wake_candidates']
    second = tick(app, 91)['wake_candidates']
    assert first[0]['reason'] == 'monitor_only_entry_sequence_completed'
    assert first[0]['episode_key'] == second[0]['episode_key']
    assert app.store.get_plan(pid)['state'] == 'MONITOR_ONLY'
    outcome = promote(91, {})
    assert outcome['applied'] and outcome['state'] == 'ARMED'
    assert app.store.get_plan(pid)['plan']['strategy_source']['entry_sequence'] == entry_sequence()


def test_sequence_wake_review_survives_restart_and_expired_evidence_spends_no_budget(tmp_path):
    db = tmp_path / 'shadow.sqlite3'
    app = runtime.C05Runtime(db)
    watch = plan()
    watch['disposition'] = 'monitor_only'
    pid = accept(app, proposal=watch)['plan_ids'][0]
    relevant_bars = [('1h', 60, 106), ('15m', 75, 101), ('15m', 90, 104)]
    for lane, minutes, close in relevant_bars:
        ingest_bar(app, lane, close_bar(lane, minutes, close))
    wake = tick(app, 90)['wake_candidates'][0]
    app.tier3.record_episode_outcome(
        pid, episode_key=wake['episode_key'], outcome='completed_continue', price=102,
        reason=wake['reason'], now_ms=DECISION + 90 * MIN,
    )

    app = runtime.C05Runtime(db)
    for lane, minutes, close in relevant_bars:
        ingest_bar(app, lane, close_bar(lane, minutes, close))
    repeat = app.tier3.prepare_async_consultation(
        pid, reason=wake['reason'], episode_key=wake['episode_key'], now_ms=DECISION + 100 * MIN,
        allow_refresh=False,
    )
    assert repeat['status'] == 'throttled' and repeat['reason'] == 'entry_sequence_episode_already_reviewed'
    expired = app.tier3.prepare_async_consultation(
        pid, reason=wake['reason'], episode_key=wake['episode_key'], now_ms=DECISION + 111 * MIN,
        allow_refresh=False,
    )
    assert expired['status'] == 'obsolete_entry_sequence'
    assert 'budget_id' not in repeat and 'budget_id' not in expired


def test_disjoint_historical_confirmation_can_precede_executable_retest(tmp_path):
    handover = strategy()
    sequence = handover['opportunities'][0]['scenarios'][0]['entry_sequence']
    sequence['stages'][2]['when'] = {
        'kind': 'all', 'conditions': [price('15m', 'gte', 100), price('15m', 'lt', 101)],
    }
    app = runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    pid = accept(app, handover=handover)['plan_ids'][0]
    ingest_bar(app, '1h', close_bar('1h', 60, 106))
    ingest_bar(app, '15m', close_bar('15m', 75, 102))
    ingest_bar(app, '15m', close_bar('15m', 90, 100.5))
    tick(app, 91)
    assert app.store.get_plan(pid)['state'] == 'SIM_ORDER_SUBMITTED'
    assert app.store.get_open_position(pid) is None
    ingest_bar(app, '1m', close_bar('1m', 93, 101.5))
    tick(app, 93)
    assert app.store.get_open_position(pid)['entry_avg_price'] == pytest.approx(102)


def test_source_validator_rejects_empty_stage_but_preserves_alternatives():
    sequence = entry_sequence()
    simultaneous = {'kind': 'all', 'conditions': [price('15m', 'gte', 101), price('15m', 'lt', 101)]}
    sequence['stages'][2]['when'] = simultaneous
    with pytest.raises(ValueError, match='no price satisfies'):
        conditions.validate_entry_sequence(sequence, SYMBOL)
    sequence['stages'][2]['when'] = {'kind': 'any', 'conditions': [simultaneous, price('15m', 'eq', 101)]}
    conditions.validate_entry_sequence(sequence, SYMBOL)
    sequence['stages'][2]['max_wait_ms'] = 15 * MIN - 1
    with pytest.raises(ValueError, match='cannot reach a strictly later close'):
        conditions.validate_entry_sequence(sequence, SYMBOL)


def test_invalidation_evidence_keeps_exact_closed_bar_and_separate_tick(tmp_path):
    app = runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    pid = accept(app)['plan_ids'][0]
    bar = close_bar('1h', 60, 93)
    ingest_bar(app, '1h', bar)
    tick(app, 60)
    assert app.store.get_plan(pid)['state'] == 'INVALIDATED'
    evidence = app.store.list_decision_evidence(plan_id=pid)[-1]['payload']
    check = next(ref for ref in evidence['source_refs'] if ref['source'] == 'closed_bar')
    assert json.loads(check['condition']) == {
        'kind': 'cmp', 'metric': 'invalidation_close', 'op': 'lt', 'value': '95',
    }
    assert check['result'] is True
    assert (check['symbol'], check['lane'], float(check['close'])) == (SYMBOL, '1h', 93)
    assert (check['close_ms'], check['available_ms']) == (bar['ct'], bar['available_ms'])
    assert evidence['evidence_timestamps']['observation_end_ms'] == bar['ct']
    assert evidence['metrics']['live_reference_price'] == 102
    assert evidence['price_snapshot']['last'] == 102
