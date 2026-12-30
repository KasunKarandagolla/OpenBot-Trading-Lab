"""Offline regressions for RC7 final Session 02 strategy preservation and review."""

from copy import deepcopy

import pytest

from test_rc7_s2_strategy_fidelity import DECISION, HOUR, MIN, SYMBOL, accept, close_bar, ingest_bar, plan, price, strategy, tick

import c04_context
import c04_economics
import c05_runtime
import c05_semantics


def _typed_strategy():
    handover = strategy()
    opportunity = handover['opportunities'][0]
    scenario = opportunity['scenarios'][0]
    scenario.pop('entry_sequence')
    scenario['conditions'] = {
        'wake': None,
        'readiness': price('1h', 'gt', 99),
        'invalidation': {
            'kind': 'any',
            'conditions': [price('1h', 'lt', 95), {**price('1h', 'lt', 49_113.8), 'symbol': 'BTCUSDT'}],
        },
        'expiry': None,
    }
    proposal = plan()
    local = proposal['metrics'][0]
    local['max_age_ms'] = HOUR
    proposal['metrics'].append({**local, 'id': 'btc_close', 'symbol': 'BTCUSDT'})
    proposal['invalidation_expr'] = {'kind': 'any', 'children': [
        {'kind': 'cmp', 'metric': 'btc_close', 'op': 'lt', 'value': '49113.8'},
        proposal['invalidation_expr'],
    ]}
    proposal['confirmation_expr'] = {'kind': 'cmp', 'metric': local['id'], 'op': 'gt', 'value': '99'}
    return handover, proposal


def test_cross_symbol_close_requires_eligible_evidence_and_no_lookahead(tmp_path):
    handover, proposal = _typed_strategy()
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    pid = accept(app, handover=handover, proposal=proposal)['plan_ids'][0]
    ingest_bar(app, '1h', close_bar('1h', 60, 102))
    now = DECISION + 60 * MIN
    app.hub.ingest_bar('BTCUSDT', '1h', open_time_ms=DECISION, close_time_ms=now - 1, closed=True,
                       o=49_000, c=49_000, h=49_100, l=48_900, v=10, qv=490_000,
                       observation_ms=now - 1, available_ms=now + MIN)
    tick(app, 60)
    assert app.store.get_plan(pid)['state'] == 'ARMED'
    assert app.store.get_open_position(pid) is None
    # The independently observed BTC close invalidates without needing a live quote.
    app.step_tick(now_ms=now + MIN)
    assert app.store.get_plan(pid)['state'] == 'INVALIDATED'


def test_compiler_returns_validation_errors_for_malformed_entry_policy(tmp_path):
    handover, proposal = _typed_strategy()
    proposal['entry_policy'] = 'invalid'
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    result = accept(app, handover=handover, proposal=proposal)
    assert result['status'] == 'failed'
    assert any(error['path'] == 'entry_policy' for error in result['rejected_plans'][0]['errors'])


@pytest.mark.parametrize('changed_field', ['branch', 'freshness', 'strictness', 'readiness', 'advisory'])
def test_compiler_rejects_missing_or_weaker_exact_source_conditions(tmp_path, changed_field):
    handover, proposal = _typed_strategy()
    if changed_field == 'branch':
        proposal['invalidation_expr']['children'].pop(0)
    elif changed_field == 'freshness':
        proposal['metrics'][1]['max_age_ms'] *= 2
    elif changed_field == 'strictness':
        proposal['invalidation_expr']['children'][0]['op'] = 'lte'
    elif changed_field == 'readiness':
        proposal['confirmation_expr'] = {'kind': 'not', 'child': deepcopy(proposal['invalidation_expr'])}
    else:
        proposal['entry_policy']['confirmation_mode'] = 'advisory'
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    result = accept(app, handover=handover, proposal=proposal)
    assert result['status'] == 'failed'
    expected = 'confirmation_expr' if changed_field in ('readiness', 'advisory') else 'invalidation_expr'
    assert any(error['path'] == expected for error in result['rejected_plans'][0]['errors'])


@pytest.mark.parametrize('condition_id', ['skyai_oi_stability', 'home_stall', 'cati_weak_bounce', 'icnt_flow_oi', 'move_reclaim_followthrough'])
def test_required_professional_condition_stays_in_monitor(tmp_path, condition_id):
    handover, proposal = _typed_strategy()
    source = handover['opportunities'][0]['scenarios'][0]['conditions']
    source['readiness'] = {'kind': 'all', 'conditions': [source['readiness'], {
        'kind': 'qualitative', 'id': condition_id, 'description': 'Requires independent evidence-backed professional judgment.',
    }]}
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    result = accept(app, handover=handover, proposal=proposal)
    assert any('c04_readiness_requires_review' in e['message'] for e in result['rejected_plans'][0]['errors'])
    # A distinct fixture simulates a correct first-attempt disposition for the same source.
    monitor_app = c05_runtime.C05Runtime(tmp_path / 'monitor.sqlite3')
    proposal['disposition'] = 'monitor_only'
    pid = accept(monitor_app, handover=handover, proposal=proposal)['plan_ids'][0]
    record = monitor_app.store.get_plan(pid)
    assert record['state'] == 'MONITOR_ONLY'
    assert record['plan']['strategy_source']['typed_conditions']['readiness']['conditions'][1]['id'] == condition_id
    snapshot = monitor_app.tier3.snapshot_6_fields(record, price=102, now_ms=DECISION)
    response = monitor_app.tier3.apply_response(pid, snapshot=snapshot,
                                                response={'action': 'promote_monitor_only'}, current_price=102,
                                                now_ms=DECISION + 1)
    assert response['validation']['status'] == 'invalid_promotion_contract'
    assert monitor_app.store.get_plan(pid)['state'] == 'MONITOR_ONLY'


@pytest.mark.parametrize('cited_id', ['missing', 'metric:review_tick'])
def test_promotion_rejects_undispatched_or_expired_adjudication(tmp_path, cited_id):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now)
    response = {'action': 'promote_monitor_only', 'readiness_adjudications': [
        {'condition_id': 'professional_review', 'evidence_ids': [cited_id], 'finding': 'The required observation supports the scenario.'},
    ]}
    result = app.tier3.apply_response(parent, snapshot=snapshot, response=response, current_price=102, now_ms=now + 2_000)
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'
    assert len(app.store.list_plans()) == 1


def _monitor_with_professional_review(tmp_path):
    handover, proposal = _typed_strategy()
    scenario = handover['opportunities'][0]['scenarios'][0]
    readiness = scenario['conditions']['readiness']
    tick_metric = {
        'id': 'review_tick', 'symbol': SYMBOL, 'lane': None, 'capability': 'live.last', 'params': {},
        'max_age_ms': 1_000, 'required': True,
    }
    scenario['conditions']['readiness'] = {'kind': 'all', 'conditions': [readiness, {
        'kind': 'qualitative', 'id': 'professional_review', 'description': 'Review the retained closes for structural acceptance.',
        'evidence': {'kind': 'any', 'conditions': [
            {'kind': 'metric', 'metric': deepcopy(proposal['metrics'][0]), 'unit': 'price'},
            {'kind': 'metric', 'metric': tick_metric, 'unit': 'price'},
        ]},
    }]}
    proposal['disposition'] = 'monitor_only'
    proposal['sizing_and_costs']['order_type'] = 'market'
    app = c05_runtime.C05Runtime(tmp_path / 'monitor.sqlite3')
    compiled = accept(app, handover=handover, proposal=proposal)
    assert compiled['status'] == 'consumed', compiled
    parent = compiled['plan_ids'][0]
    now = DECISION + HOUR
    ingest_bar(app, '1h', close_bar('1h', 60, 102))
    app.hub.ingest_bar('BTCUSDT', '1h', open_time_ms=DECISION, close_time_ms=now - 1, closed=True,
                       o=49_500, c=49_500, h=49_520, l=49_480, v=10, qv=495_000,
                       observation_ms=now - 1, available_ms=now)
    app.hub.ingest_tick(SYMBOL, last=102, bid=101.99, ask=102.01, ts_ms=now)
    return app, parent, now


def test_valid_promotion_is_audited_restart_safe_and_rechecks_at_entry(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    prepared = app.tier3.prepare_async_consultation(parent, reason='monitor_only_promotion_review',
                                                     episode_key='source-review', now_ms=now, allow_refresh=False)
    assert prepared['ready']
    evidence_id = 'metric:invalidation_close'
    adjudications = [
        {'condition_id': 'professional_review', 'evidence_ids': [evidence_id], 'finding': 'The eligible local close confirms structural acceptance.'},
    ]
    result = app.tier3.apply_response(
        parent, snapshot=prepared['snapshot'],
        response={'action': 'promote_monitor_only', 'readiness_adjudications': adjudications},
        current_price=102, now_ms=now + 1,
    )
    assert result['applied'], result
    child = result['plan_id']
    assert app.store.get_plan(parent)['state'] == 'SUPERSEDED'
    assert app.store.get_plan(child)['plan']['strategy_source'] == app.store.get_plan(parent)['plan']['strategy_source']
    receipt = app.store.get_meta(f'readiness_adjudication:{child}')
    assert receipt['conditions']['professional_review']['evidence'][evidence_id]['observed_ms'] == now - 1
    assert receipt['source_plan_id'] == parent

    app = c05_runtime.C05Runtime(tmp_path / 'monitor.sqlite3')
    later = now + 6 * MIN
    ingest_bar(app, '1h', close_bar('1h', 60, 102))
    app.hub.ingest_bar('BTCUSDT', '1h', open_time_ms=DECISION, close_time_ms=now - 1, closed=True,
                       o=49_500, c=49_500, h=49_520, l=49_480, v=10, qv=495_000,
                       observation_ms=now - 1, available_ms=now)
    app.hub.ingest_tick(SYMBOL, last=102, bid=101.99, ask=102.01, ts_ms=later)
    result = app.step_tick(now_ms=later)
    assert app.store.get_plan(child)['state'] == 'ARMED'
    assert [wake for wake in result['wake_candidates'] if wake['reason'] == 'readiness_evidence_renewal']
    assert app.store.get_open_position(child) is None
    new_snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(child), price=102, now_ms=later)
    result = app.tier3.apply_response(child, snapshot=new_snapshot, current_price=102, now_ms=later,
                                     response={'action': 'confirm_qualitative', 'verdict': 'confirm',
                                               'readiness_adjudications': adjudications})
    assert result['applied'], result
    actions = app.step_tick(now_ms=later)['actions']
    assert app.store.get_open_position(child) is not None, actions
    # Expired readiness is an entry guard. The simulated stop remains active.
    after_expiry = later + 6 * MIN
    app.hub.ingest_tick(SYMBOL, last=93, bid=92.99, ask=93.01, ts_ms=after_expiry)
    app.step_tick(now_ms=after_expiry)
    assert app.store.get_plan(child)['state'] == 'SIM_CLOSED'


def test_ordered_rejection_wakes_separately_from_earlier_rebound_trigger(tmp_path):
    handover = strategy()
    scenario = handover['opportunities'][0]['scenarios'][0]
    scenario['entry_sequence']['stages'] = [
        {'id': 'rebound', 'when': price('15m', 'gte', 105), 'max_wait_ms': HOUR},
        {'id': 'rejection', 'when': price('15m', 'lt', 105), 'max_wait_ms': HOUR},
    ]
    proposal = plan()
    proposal['disposition'] = 'monitor_only'
    proposal['metrics'].append({**proposal['metrics'][0], 'id': 'quarter_close', 'lane': '15m'})
    proposal['wake_triggers']['trigger_expr'] = {'kind': 'cmp', 'metric': 'quarter_close', 'op': 'gte', 'value': '105'}
    proposal['confirmation_expr'] = {'kind': 'cmp', 'metric': 'quarter_close', 'op': 'lt', 'value': '105'}
    app = c05_runtime.C05Runtime(tmp_path / 'ordered.sqlite3')
    parent = accept(app, handover=handover, proposal=proposal)['plan_ids'][0]
    ingest_bar(app, '15m', close_bar('15m', 15, 106))
    assert not tick(app, 15)['wake_candidates']
    ingest_bar(app, '15m', close_bar('15m', 30, 103))
    second = tick(app, 30)
    assert any(wake['plan_id'] == parent and wake['reason'] == 'monitor_only_entry_sequence_completed'
               for wake in second['wake_candidates'])


def test_weighted_path_carry_and_stop_role_use_same_risk_denominator():
    model = c05_semantics.scenario_economics(direction='long', entry=100, stop=99, targets_=[101, 103],
                                             allocations=[0.45, 0.55], notional_usd=10_000,
                                             entry_role='maker', exit_role='maker', maker_bps=2,
                                             taker_bps=5, funding_bps=4, slippage_bps=3)
    assert model['risk_per_unit_net'] == pytest.approx(1 + 0.05 + 99 * 0.0008 + 0.04)
    assert model['loss_at_stop_usd'] == pytest.approx(100 * model['risk_per_unit_net'])
    assert model['legs'][0]['net_r'] == pytest.approx((1 - 0.05 - 101 * 0.0005 - 0.04) / model['risk_per_unit_net'])
    assert model['conditional_reward_usd'] == pytest.approx(model['weighted_reward_net'] * 100)
    partial = model['partial_then_stop_paths'][0]
    assert partial['whole_trade_net_r'] < model['net_r']
    assert partial['remainder_stop_for_whole_trade_break_even'] < model['stop_for_whole_trade_break_even']


def test_c04_reachability_is_reference_scoped_and_unknown_carry_is_explicit():
    result = c04_economics.evaluate_scenarios_batch([{
        'direction': 'short', 'entry_low': 100, 'entry_high': 102, 'invalidation': 104,
        'targets': [98, 94], 'max_chase_level': 99, 'reference_price': 98,
    }])['results'][0]
    assert result['reachability_sensitivity']['beyond_chase_at_reference'] is True
    assert 'activation' in result['reachability_sensitivity']['scope']
    assert result['c05_semantics_economics']['assumed_funding_bps'] is None


def test_expired_consultation_cannot_promote_or_extend_preentry_clock(tmp_path):
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    proposal = plan()
    proposal['disposition'] = 'monitor_only'
    proposal['clocks']['entry_expiry_ts'] = DECISION + MIN
    pid = accept(app, proposal=proposal)['plan_ids'][0]
    record = app.store.get_plan(pid)
    snapshot = app.tier3.snapshot_6_fields(record, price=102, now_ms=DECISION)
    result = app.tier3.apply_response(pid, snapshot=snapshot, now_ms=DECISION + MIN, current_price=102,
                                     response={'action': 'promote_monitor_only', 'updates': {'clocks': {'entry_expiry_ts': DECISION + HOUR}}})
    assert result['applied'] is False
    assert 'entry_expired_during_latency' in result['validation']['hard_reasons']


def test_new_routed_regime_episode_survives_unrelated_preentry_cooldown(tmp_path):
    app = c05_runtime.C05Runtime(tmp_path / 'shadow.sqlite3')
    proposal = plan()
    proposal['wake_triggers']['adaptive_cooldown_ms'] = HOUR
    pid = accept(app, proposal=proposal)['plan_ids'][0]
    record = app.store.get_plan(pid)
    app.tier3._last_wake_by_plan[pid] = (DECISION, 102, 'routine')
    check = app.tier3.should_throttle_wake
    assert check(record, episode_key='shock:4', price=102, now_ms=DECISION + MIN, reason='tier2_routed') == (False, None)
    assert check(record, episode_key='routine', price=102, now_ms=DECISION + MIN, reason='tier2_routed')[0]
    assert check(record, episode_key='new_routine', price=102, now_ms=DECISION + MIN, reason='monitor_only_reassessment_due')[0]


def test_lineage_comes_from_pinned_same_symbol_sources_and_missing_is_unknown():
    context = {
        'handover_digest_pinned': True, 'handover_sha256': 'a' * 64,
        'c02_context': {'source_sha256': 'b' * 64, 'lenses': {'flow': {'falsifier': 'No qualified divergence'}, 'market': {}}},
        'candidates': [
            {'symbol': SYMBOL, 'opportunity_id': 'link', 'source_lens_ids': ['flow']},
            {'symbol': 'BTCUSDT', 'opportunity_id': 'btc', 'source_lens_ids': ['market']},
        ],
    }
    candidate = {'symbol': SYMBOL, 'source_opportunity_ids': ['link', 'btc']}
    lineage = c04_context.candidate_lineage(context, candidate)
    assert lineage['source_candidate_lenses'] == {'link': ['flow']}
    assert set(lineage['lenses']) == {'flow'}
    assert c04_context.candidate_lineage({**context, 'handover_digest_pinned': False}, candidate) is None
