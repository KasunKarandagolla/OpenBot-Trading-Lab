"""Comprehensive producer-shaped tests for RC7 Final WP1 Defect Closure & Economic Trace.

Covers:
- NEW-WP05-01: opportunity_trace.py alignment with c05_decision_evidence.py, c05_state_store.py,
  c05_runtime.py, and c05_shadow.py (STATE_* events, plan_armed/order_submitted/confirmation/
  monitor_only_promoted decisions, legacy intake normalization, blocked-fill guard, duplicates,
  rearms/multiple attempts without cross-attempt interval mixing, operational costs, negative controls).
- OBS-D01-01: analytical_microstructure.py single-bar & tail-bar inverted timestamp (ct < t) rejection
  across candle_taker_delta_proxy, approximate_volume_profile, effort_vs_result, developing_structure,
  anchored_session_vwap, and participation_breadth while preserving valid single bars (ct >= t or no ct).
- OBS-D03-01: c04_workspace.py developing_structure late-availability reason parity with C03
  ('evidence became available after historical decision' / '...live decision') while preserving
  fail-closed behavior and independent compression/range metrics.
- OBS-D06-01 & D06-D07: production writer precision, cross-table consistency, funding boundary
  lookup after 0.3 - 0.07 partial exits, conservation, AAVE TP1/move-stop/restart/final-exit,
  and LIT end-to-end ordered progression through opportunity_trace.
- D08-D10 & D16-D17 regression controls.
"""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
TOOLS = Path(__file__).resolve().parents[1] / 'tools'
for p in (str(RUNTIME), str(TOOLS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import analytical_microstructure as am
import c05_decision_evidence as dec_ev
from c03_research import Research
from c04_context import EvidenceReader
from c04_workspace import C04Workspace
from c05_runtime import C05Runtime
from c05_state_store import C05StateError, C05StateStore
from c05_worker import C05WorkerLoop
import intelligence_state as ist
from shared_evidence import DAY_MS, DailyBandwidthLedger, unified_resource_summary
from test_rc7_s1_wp1_simulation import _make_wld_short_plan, _seed_open_position

from forward_calibration import (
    SealedConfirmationReceipts,
    _scenario_identity,
    calibrate_archive,
    evaluate_scenario_forward,
)
import opportunity_trace as ot


def _make_handover(opps, *, published_ms=1_700_000_000_000, source_run_id='run_wp1',
                   c04_run_id='c04_wp1', state_revision=1):
    identity = {
        'source_run_id': source_run_id,
        'c04_run_id': c04_run_id,
        'state_revision': state_revision,
    }
    digest = sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:24]
    bid = 'c04b-' + digest
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'execution_authorized': False,
        'bundle_identity': identity,
        'bundle_id': bid,
        'source_run_id': source_run_id,
        'c04_run_id': c04_run_id,
        'state_revision': state_revision,
        'published_ms': published_ms,
        'opportunities': opps,
    }


def _bars(count=8, *, step=1000, base_price=100.0):
    return [
        dict(t=i * step, ct=(i + 1) * step - 1, o=base_price, h=base_price + 1.0,
             l=base_price - 1.0, c=base_price, qv=100.0, v=1.0, tq=60.0, tb=0.6)
        for i in range(count)
    ]


# =============================================================================
# 1. NEW-WP05-01: opportunity_trace.py producer alignment, rearms, & negatives
# =============================================================================

def test_wp05_producer_decision_evidence_and_state_events():
    now = 1_700_000_010_000
    handover = _make_handover(
        [{'opportunity_id': 'opp_1', 'symbol': 'BTCUSDT', 'disposition': 'prepared'}],
        published_ms=now - 10_000,
    )
    bid = handover['bundle_id']
    plans = [{
        'plan_id': 'plan_1', 'bundle_id': bid, 'symbol': 'BTCUSDT',
        'plan_revision': 4, 'state': 'SIM_POSITION_OPEN',
        'plan_json': json.dumps({'opportunity_id': 'opp_1'}),
    }]
    # Direct outputs from c05_decision_evidence.build_decision_evidence
    decisions = [
        dict(dec_ev.build_decision_evidence(
            dec_ev.STATE_TO_DECISION_KIND['ARMED'],
            plan_id='plan_1', plan_revision=1, symbol='BTCUSDT',
            state_from='NEW', state_to='ARMED',
        ), ts_ms=now, evidence_id='ev_d_armed'),
        dict(dec_ev.build_decision_evidence(
            dec_ev.STATE_TO_DECISION_KIND['CONDITION_SATISFIED'],
            plan_id='plan_1', plan_revision=2, symbol='BTCUSDT',
            state_from='ARMED', state_to='CONDITION_SATISFIED',
        ), ts_ms=now + 400, evidence_id='ev_d_conf'),
        dict(dec_ev.build_decision_evidence(
            dec_ev.STATE_TO_DECISION_KIND['ENTRY_ELIGIBLE'],
            plan_id='plan_1', plan_revision=3, symbol='BTCUSDT',
            state_from='CONDITION_SATISFIED', state_to='ENTRY_ELIGIBLE',
            evaluation_ms=now + 950,
        ), ts_ms=now + 1_000, evidence_id='ev_d_elig'),
        dict(dec_ev.build_decision_evidence(
            dec_ev.STATE_TO_DECISION_KIND['SIM_ORDER_SUBMITTED'],
            plan_id='plan_1', plan_revision=4, symbol='BTCUSDT',
            state_from='ENTRY_ELIGIBLE', state_to='SIM_ORDER_SUBMITTED',
        ), ts_ms=now + 2_000, evidence_id='ev_d_sub'),
        dict(dec_ev.build_decision_evidence(
            dec_ev.STATE_TO_DECISION_KIND['SIM_POSITION_OPEN'],
            plan_id='plan_1', plan_revision=5, symbol='BTCUSDT',
            state_from='SIM_ORDER_SUBMITTED', state_to='SIM_POSITION_OPEN',
        ), ts_ms=now + 3_000, evidence_id='ev_d_fill'),
    ]

    # Decision-evidence-only trace
    tr1 = ot.build_trace(handover, {}, plans, [], [], decisions)
    ex1 = tr1['opportunities'][0]['executions'][0]
    assert ex1['clocks']['armed'] == {'ms': now, 'source': 'ev_d_armed'}
    assert ex1['clocks']['confirmation'] == {'ms': now + 400, 'source': 'ev_d_conf'}
    assert ex1['clocks']['eligibility'] == {'ms': now + 1_000, 'source': 'ev_d_elig'}
    assert ex1['clocks']['decision'] == {'ms': now + 950, 'source': 'ev_d_elig'}
    assert ex1['clocks']['submission'] == {'ms': now + 2_000, 'source': 'ev_d_sub'}
    assert ex1['clocks']['fill'] == {'ms': now + 3_000, 'source': 'ev_d_fill'}
    assert ex1['intervals']['preparation_to_arming_ms'] == 10_000
    assert ex1['intervals']['eligibility_to_fill_ms'] == 2_000
    assert ex1['intervals']['decision_to_fill_ms'] == 2_050
    assert ex1['attempt_count'] == 1

    # STATE_* events + decisions (same-timestamp pairs stay single attempt!)
    events = [
        {'event_id': 'e1', 'plan_id': 'plan_1', 'ts_ms': now, 'event_type': 'STATE_ARMED'},
        {'event_id': 'e2', 'plan_id': 'plan_1', 'ts_ms': now + 400, 'event_type': 'STATE_CONDITION_SATISFIED'},
        {'event_id': 'e3', 'plan_id': 'plan_1', 'ts_ms': now + 1_000, 'event_type': 'STATE_ENTRY_ELIGIBLE'},
        {'event_id': 'e4', 'plan_id': 'plan_1', 'ts_ms': now + 2_000, 'event_type': 'STATE_SIM_ORDER_SUBMITTED'},
        {'event_id': 'e5', 'plan_id': 'plan_1', 'ts_ms': now + 3_000, 'event_type': 'STATE_SIM_POSITION_OPEN'},
    ]
    tr2 = ot.build_trace(handover, {}, plans, [], events, decisions)
    ex2 = tr2['opportunities'][0]['executions'][0]
    assert ex2['clocks']['armed'] == {'ms': now, 'source': 'e1'}
    assert ex2['clocks']['confirmation'] == {'ms': now + 400, 'source': 'e2'}
    assert ex2['clocks']['eligibility'] == {'ms': now + 1_000, 'source': 'e3'}
    assert ex2['clocks']['submission'] == {'ms': now + 2_000, 'source': 'e4'}
    assert ex2['clocks']['fill'] == {'ms': now + 3_000, 'source': 'e5'}
    assert ex2['clocks']['decision'] == {'ms': now + 950, 'source': 'ev_d_elig'}
    assert ex2['intervals']['preparation_to_arming_ms'] == 10_000
    assert ex2['attempt_count'] == 1


def test_wp05_negative_controls_and_legacy_misclassification_guards():
    now = 1_700_000_010_000
    handover = _make_handover(
        [{'opportunity_id': 'opp_neg', 'symbol': 'ETHUSDT', 'disposition': 'retained'}],
        published_ms=now - 5_000,
    )
    bid = handover['bundle_id']
    plans = [{
        'plan_id': 'plan_neg', 'bundle_id': bid, 'symbol': 'ETHUSDT',
        'plan_revision': 2, 'state': 'CANCELLED',
        'plan_json': json.dumps({'opportunity_id': 'opp_neg'}),
    }]
    # Unrelated events & legacy PLAN_ARMED with state=MONITOR_ONLY / SUSPENDED must NEVER arm
    events = [
        {'event_id': 'e_mon', 'plan_id': 'plan_neg', 'ts_ms': now, 'event_type': 'PLAN_ARMED',
         'payload_json': json.dumps({'state': 'MONITOR_ONLY', 'disposition': 'monitor_only'})},
        {'event_id': 'e_sus', 'plan_id': 'plan_neg', 'ts_ms': now + 100, 'event_type': 'PLAN_ARMED',
         'payload_json': json.dumps({'state': 'SUSPENDED', 'disposition': 'suspend'})},
        {'event_id': 'e_can', 'plan_id': 'plan_neg', 'ts_ms': now + 200, 'event_type': 'STATE_CANCELLED'},
        {'event_id': 'e_inv', 'plan_id': 'plan_neg', 'ts_ms': now + 300, 'event_type': 'STATE_INVALIDATED'},
        {'event_id': 'e_exp', 'plan_id': 'plan_neg', 'ts_ms': now + 400, 'event_type': 'STATE_EXPIRED_ENTRY'},
        {'event_id': 'e_cls', 'plan_id': 'plan_neg', 'ts_ms': now + 500, 'event_type': 'STATE_SIM_CLOSED'},
        {'event_id': 'e_mov', 'plan_id': 'plan_neg', 'ts_ms': now + 600, 'event_type': 'MOVE_PROTECTION'},
    ]
    # Unrelated decisions + legacy misclassified FILL_BLOCKED sim_fill must NEVER populate clocks
    decisions = [
        {'evidence_id': 'd_prot', 'plan_id': 'plan_neg', 'ts_ms': now + 50, 'decision_kind': 'protective_action'},
        {'evidence_id': 'd_can', 'plan_id': 'plan_neg', 'ts_ms': now + 200, 'decision_kind': 'cancelled'},
        {'evidence_id': 'd_inv', 'plan_id': 'plan_neg', 'ts_ms': now + 300, 'decision_kind': 'invalidated'},
        {'evidence_id': 'd_exp', 'plan_id': 'plan_neg', 'ts_ms': now + 400, 'decision_kind': 'expired_entry'},
        {'evidence_id': 'd_mon', 'plan_id': 'plan_neg', 'ts_ms': now + 450, 'decision_kind': 'plan_monitor_only'},
        {'evidence_id': 'd_blk', 'plan_id': 'plan_neg', 'ts_ms': now + 460, 'decision_kind': 'fill_blocked'},
        {'evidence_id': 'd_leg_blk', 'plan_id': 'plan_neg', 'ts_ms': now + 470, 'decision_kind': 'sim_fill',
         'reason': 'FILL_BLOCKED_CONFIRMATION_CONTRADICTED',
         'payload_json': json.dumps({'state_to': 'SIM_ORDER_SUBMITTED'})},
    ]
    tr = ot.build_trace(handover, {}, plans, [], events, decisions)
    ex = tr['opportunities'][0]['executions'][0]
    for stage in ('armed', 'confirmation', 'trigger', 'eligibility', 'decision', 'submission', 'fill'):
        assert ex['clocks'].get(stage) is None
    assert ex['intervals']['preparation_to_arming_ms'] is None
    assert ex['intervals']['eligibility_to_fill_ms'] is None


def test_wp05_duplicates_rearms_multiple_attempts_and_partial_fills():
    now = 1_700_000_010_000
    handover = _make_handover(
        [{'opportunity_id': 'opp_rearm', 'symbol': 'SOLUSDT', 'disposition': 'prepared'}],
        published_ms=now - 5_000,
    )
    bid = handover['bundle_id']
    plans = [{
        'plan_id': 'plan_r', 'bundle_id': bid, 'symbol': 'SOLUSDT',
        'plan_revision': 7, 'state': 'SIM_POSITION_OPEN',
        'plan_json': json.dumps({'opportunity_id': 'opp_rearm'}),
    }]
    # Attempt 1: armed(now), eligibility(now+1000), then suspended(now+1500)
    # Attempt 2 (rearm): STATE_ARMED(now+5000), STATE_ENTRY_ELIGIBLE(now+6000),
    #                    SIM_FILL partial 1(now+6200), SIM_FILL partial 2(now+6500)
    # Plus duplicate replay of e1_arm!
    events = [
        {'event_id': 'e1_arm', 'plan_id': 'plan_r', 'ts_ms': now, 'event_type': 'STATE_ARMED'},
        {'event_id': 'e1_arm', 'plan_id': 'plan_r', 'ts_ms': now, 'event_type': 'STATE_ARMED'},  # duplicate
        {'event_id': 'e1_elig', 'plan_id': 'plan_r', 'ts_ms': now + 1_000, 'event_type': 'STATE_ENTRY_ELIGIBLE'},
        {'event_id': 'e1_sus', 'plan_id': 'plan_r', 'ts_ms': now + 1_500, 'event_type': 'STATE_SUSPENDED'},
        {'event_id': 'e2_arm', 'plan_id': 'plan_r', 'ts_ms': now + 5_000, 'event_type': 'STATE_ARMED'},
        {'event_id': 'e2_elig', 'plan_id': 'plan_r', 'ts_ms': now + 6_000, 'event_type': 'STATE_ENTRY_ELIGIBLE'},
        {'event_id': 'e2_fill1', 'plan_id': 'plan_r', 'ts_ms': now + 6_200, 'event_type': 'SIM_FILL'},
        {'event_id': 'e2_fill2', 'plan_id': 'plan_r', 'ts_ms': now + 6_500, 'event_type': 'SIM_FILL'},
    ]
    tr = ot.build_trace(handover, {}, plans, [], events, [])
    ex = tr['opportunities'][0]['executions'][0]
    assert ex['attempt_count'] == 2
    assert ex['first_clocks']['armed'] == {'ms': now, 'source': 'e1_arm'}
    assert ex['last_clocks']['armed'] == {'ms': now + 5_000, 'source': 'e2_arm'}
    assert ex['first_clocks']['fill'] == {'ms': now + 6_200, 'source': 'e2_fill1'}
    assert ex['last_clocks']['fill'] == {'ms': now + 6_500, 'source': 'e2_fill2'}
    # preparation_to_arming_ms anchored to first armed (5000ms)
    assert ex['intervals']['preparation_to_arming_ms'] == 5_000
    # eligibility_to_fill_ms MUST use attempt 2's eligibility (6000 -> 6200 = 200ms), NEVER attempt 1 (1000 -> 6200 = 5200ms)!
    assert ex['intervals']['eligibility_to_fill_ms'] == 200
    assert ex['attempts'][0]['intervals']['eligibility_to_fill_ms'] is None
    assert ex['attempts'][1]['intervals']['eligibility_to_fill_ms'] == 200

    # If attempt 2 has NO eligibility before fill, eligibility_to_fill_ms must stay None (no cross-attempt bleed!)
    events_no_elig2 = [e for e in events if e['event_id'] != 'e2_elig']
    tr_no_elig2 = ot.build_trace(handover, {}, plans, [], events_no_elig2, [])
    assert tr_no_elig2['opportunities'][0]['executions'][0]['intervals']['eligibility_to_fill_ms'] is None


def test_wp05_end_to_end_real_sqlite_lit_progression_and_costs(tmp_path):
    """End-to-end producer SQLite test: LIT ordered progression + funding + operational costs."""
    now = 1_798_200_000_000
    db_path = tmp_path / 'lit_c05.sqlite'
    app = C05Runtime(db_path)
    handover = _make_handover(
        [{'opportunity_id': 'opp-lit-1h-short', 'symbol': 'WLDUSDT', 'disposition': 'prepare'}],
        published_ms=now - 5_000,
    )
    bid = handover['bundle_id']
    plan = _make_wld_short_plan(plan_id='c05p-lit-prog', created_ms=now)
    plan['bundle_id'] = bid
    plan['opportunity_id'] = 'opp-lit-1h-short'
    app.store.commit_handover_plans(
        bundle_id=bid, c04_run_id=handover['c04_run_id'], state_revision=1,
        plans=[plan], ts_ms=now,
    )
    # Ordered state transitions through real C05StateStore.transition_plan
    p1 = app.store.transition_plan(plan['plan_id'], 'CONDITION_SATISFIED', expected_revision=1, reason='cond_met', ts_ms=now + 1_000)
    p2 = app.store.transition_plan(plan['plan_id'], 'ENTRY_ELIGIBLE', expected_revision=p1['plan_revision'], reason='elig', evaluation_ms=now + 1_900, ts_ms=now + 2_000)
    app.portfolio.try_reserve_for_entry(p2, ts_ms=now + 2_000)
    p3 = app.store.transition_plan(plan['plan_id'], 'SIM_ORDER_SUBMITTED', expected_revision=p2['plan_revision'], reason='sub', ts_ms=now + 3_000)
    assert p3['state'] == 'SIM_ORDER_SUBMITTED'
    fill = app.shadow.open_or_fill_position(
        plan_id=plan['plan_id'], event_id='lit_fill_1', fill_price=0.264,
        fill_notional_usd=1000.0, target_notional_usd=1000.0,
        stop_level=0.269, is_maker=True, slippage_model='passive_limit', ts_ms=now + 4_000,
    )
    pos_id = fill['position']['position_id']
    # Record 2 expected funding boundaries; reconcile only 1 -> incomplete funding coverage
    app.store.record_event_idempotent(
        f'fund_due:{pos_id}:{now + 5_000}', 'SIM_FUNDING_EXPECTED',
        plan_id=plan['plan_id'], position_id=pos_id, ts_ms=now + 5_000,
        payload={'settlement_status': 'unresolved'},
    )
    app.store.record_event_idempotent(
        f'fund_due:{pos_id}:{now + 6_000}', 'SIM_FUNDING_EXPECTED',
        plan_id=plan['plan_id'], position_id=pos_id, ts_ms=now + 6_000,
        payload={'settlement_status': 'unresolved'},
    )
    app.shadow.accrue_funding(
        position_id=pos_id, settlement_ts_ms=now + 5_000, rate_pct=0.01,
        mark_price=0.264, available_ms=now + 5_100,
    )
    app.shadow.exit_position(
        position_id=pos_id, event_id='lit_exit_1', exit_price=0.2568, fraction=1.0,
        slippage_model='synthetic_fallback', liquidity_measured=False, fully_covered=False,
        ts_ms=now + 7_000,
    )
    # Operational cost rows: one unmeasured estimate, one qualified measured cost
    costs = [
        {'plan_id': plan['plan_id'], 'status': 'RECONCILED', 'usage_basis': 'estimated_unmeasured_host',
         'est_usd': 0.02, 'actual_usd': None},
        {'plan_id': plan['plan_id'], 'status': 'RECONCILED', 'usage_basis': 'measured_provider_usage',
         'est_usd': 0.02, 'actual_usd': 0.015},
    ]
    trace = ot.build_trace(handover, {}, *ot.read_records(db_path), operational_costs=costs)
    ex = trace['opportunities'][0]['executions'][0]
    assert ex['clocks']['armed']['ms'] == now
    assert ex['clocks']['confirmation']['ms'] == now + 1_000
    assert ex['clocks']['decision']['ms'] == now + 1_900
    assert ex['clocks']['eligibility']['ms'] == now + 2_000
    assert ex['clocks']['submission']['ms'] == now + 3_000
    assert ex['clocks']['fill']['ms'] == now + 4_000
    assert ex['intervals']['preparation_to_arming_ms'] == 5_000
    assert ex['intervals']['eligibility_to_fill_ms'] == 2_000
    assert ex['intervals']['decision_to_fill_ms'] == 2_100
    pos_rep = ex['positions'][0]
    assert pos_rep['status'] == 'CLOSED'
    assert pos_rep['funding_coverage_status'] == 'incomplete'
    assert pos_rep['unresolved_funding_boundary_count'] == 1
    assert pos_rep['verified_simulated_net_usd'] is None
    assert pos_rep['post_fill_excursions'] is None
    assert pos_rep['slippage_models'] == ['passive_limit', 'synthetic_fallback']
    assert ex['operational_costs']['qualified_actual_usd'] == 0.015
    assert ex['operational_costs']['unmeasured_estimated_usd'] == 0.02
    assert ex['operational_costs']['status'] == 'partial'


# =============================================================================
# 2. OBS-D01-01: Single-bar & tail-bar inverted timestamps (ct < t)
# =============================================================================

def test_obs_d01_single_and_tail_inverted_bars_rejected_while_valid_bars_pass():
    inverted_single = [dict(t=2000, ct=1000, o=100, h=101, l=99, c=100, qv=100, v=1, tq=60, tb=0.6)]
    assert am.candle_taker_delta_proxy(inverted_single)['status'] == 'unavailable'
    assert am.approximate_volume_profile(inverted_single)['status'] == 'invalid'
    assert am.effort_vs_result(inverted_single)['status'] == 'invalid'
    assert am.developing_structure(inverted_single)['status'] == 'invalid'
    assert am.anchored_session_vwap(inverted_single)['status'] == 'invalid'

    # Tail inverted bar after valid bars must ALSO be rejected
    tail_inverted = _bars(8)
    tail_inverted[-1]['ct'] = tail_inverted[-1]['t'] - 1
    assert am.candle_taker_delta_proxy(tail_inverted)['status'] == 'unavailable'
    assert am.approximate_volume_profile(tail_inverted)['status'] == 'invalid'
    assert am.effort_vs_result(tail_inverted)['status'] == 'invalid'
    assert am.developing_structure(tail_inverted)['status'] == 'invalid'

    # Valid single bars (ct > t, ct == t, and no ct) MUST pass cleanly
    valid_ct_gt = [dict(t=1000, ct=1999, o=100, h=101, l=99, c=100, qv=100, v=1, tq=60, tb=0.6)]
    valid_ct_eq = [dict(t=1000, ct=1000, o=100, h=101, l=99, c=100, qv=100, v=1, tq=60, tb=0.6)]
    valid_no_ct = [dict(t=1000, o=100, h=101, l=99, c=100, qv=100, v=1, tq=60, tb=0.6)]
    for sample in (valid_ct_gt, valid_ct_eq, valid_no_ct):
        res = am.candle_taker_delta_proxy(sample)
        assert res['status'] == 'bar_approximated'
        assert res['taker_buy_ratio'] == 0.6

    # Independent evidence survival in participation_breadth
    breadth = am.participation_breadth({'BADUSDT': inverted_single, 'GOODUSDT': valid_ct_gt})
    assert breadth['status'] == 'ok'
    assert breadth['evaluated_symbols'] == 1
    assert breadth['supplied_symbols'] == 2
    assert 'GOODUSDT' in breadth['per_symbol_net_delta_pct']
    assert 'BADUSDT' not in breadth['per_symbol_net_delta_pct']


# =============================================================================
# 3. OBS-D03-01: C04 developing_structure late-availability reason matches C03
# =============================================================================

@pytest.mark.parametrize('clock_mode, expected_reason', [
    ('historical_fixed', 'evidence became available after historical decision'),
    ('live_advancing', 'evidence became available after live decision'),
])
def test_obs_d03_c04_late_availability_reason_matches_c03(clock_mode, expected_reason):
    levels = {'poc': 100, 'vah': 101, 'val': 99}
    card = dict(
        symbol='BTCUSDT', start_ms=0, end_ms=8000, status='evaluated',
        source_class='collector_v4_binance_usdm_aggtrade', expected_minutes=1,
        observed_minutes=1, receipt_ms=8001, availability_ms=8001,
        availability_known=True, proof_sha256='a' * 64, profile_prices_display=levels,
    )
    artifact = {'rows': [card]}

    # C03 reference on late card
    c03_card = dict(card, availability_ms=9500, receipt_ms=9500)
    c03_mode = 'live_closed' if clock_mode == 'live_advancing' else 'strict_asof'
    c03 = SimpleNamespace(
        store=SimpleNamespace(load=lambda _: {'rows': [c03_card]}),
        evidence=SimpleNamespace(mode=c03_mode, get=lambda *_: {'status': 'evaluated', 'rows': _bars()}, scope=list),
        cutoff=7999,
    )
    with patch('c03_research.time.time', return_value=9):
        c03_res = Research.v4_primitives(c03, 'developing_structure', handle='fixture', symbol='BTCUSDT')
    assert c03_res['status'] == 'ok'
    assert c03_res['profile_position']['status'] == 'insufficient'
    assert c03_res['profile_position']['reason'] == expected_reason

    # C04 with late handle availability (meta.available_ms > decision_ms)
    reader = SimpleNamespace(
        artifact_unqualified=lambda _: {'data': artifact},
        inspect=lambda _: {'available_ms': 9500, 'observed_ms': 7999, 'eligible': False},
    )
    workspace = SimpleNamespace(
        permitted_handles={'fixture'}, reader=reader, clock_mode=clock_mode,
        snapshot=SimpleNamespace(cutoff=7999, bars=lambda *_: _bars()), decision_ms=9000,
    )
    c04_res = C04Workspace.dispatch(workspace, 'live_v4_primitives', {
        'op': 'developing_structure', 'handle_id': 'fixture', 'symbol': 'BTCUSDT', 'recent_bars': 2,
    })
    assert c04_res['status'] == 'ok'
    assert c04_res['range_recent_pct'] is not None
    assert c04_res['compression_ratio_recent_prior'] is not None
    assert c04_res['profile_position']['status'] == 'insufficient'
    assert c04_res['profile_position']['reason'] == expected_reason
    assert 'Collector lineage' not in c04_res['profile_position']['reason']


def test_obs_d03_c04_real_evidence_reader_late_handle(tmp_path):
    """Real EvidenceReader with future registry available_ms preserves compression and reports late reason."""
    runs = tmp_path / 'runs'
    run_dir = runs / 'run1'
    run_dir.mkdir(parents=True)
    h = 'a' * 32
    card = dict(
        symbol='BTCUSDT', start_ms=0, end_ms=8000, status='evaluated',
        source_class='collector_v4_binance_usdm_aggtrade', expected_minutes=1,
        observed_minutes=1, receipt_ms=8001, availability_ms=8001,
        availability_known=True, proof_sha256='b' * 64,
        profile_prices_display={'poc': 100, 'vah': 101, 'val': 99},
    )
    p = run_dir / f'{h}.json'
    p.write_text(json.dumps({'handle': h, 'rows': [card]}), encoding='utf-8')
    entry = ist.make_registry_entry(runs, 'run1', p.name, 'collector_cards', 7999, 8000)
    entry['available_ms'] = 9500  # Late relative to decision_ms=9000!
    reader = EvidenceReader({h: entry}, runs, decision_ms=9000)
    workspace = SimpleNamespace(
        permitted_handles={h}, reader=reader, clock_mode='historical_fixed',
        snapshot=SimpleNamespace(cutoff=7999, bars=lambda *_: _bars()), decision_ms=9000,
        _now_ms=lambda: 9000,
    )
    res = C04Workspace.dispatch(workspace, 'live_v4_primitives', {
        'op': 'developing_structure', 'handle_id': h, 'symbol': 'BTCUSDT', 'recent_bars': 2,
    })
    assert res['status'] == 'ok'
    assert res['profile_position']['status'] == 'insufficient'
    assert res['profile_position']['reason'] == 'evidence became available after historical decision'


# =============================================================================
# 4. OBS-D06-01, D06 (AAVE TP1/BE/restart/final exit) & D07 (0.1+0.2=0.3)
# =============================================================================

def test_obs_d06_cross_table_funding_conservation_and_aave_restart_lifecycle(tmp_path):
    now = 1_798_200_240_000
    db = tmp_path / 'aave_d06.sqlite'
    app = C05Runtime(db)
    plan = _make_wld_short_plan(plan_id='c05p-aave-d06', created_ms=now - 120_000)
    # 0.1 + 0.2 = 0.3 (D07 writer precision)
    pos = _seed_open_position(app, plan, 100.0, 10.0, now - 60_000)
    app.shadow.open_or_fill_position(
        plan_id=plan['plan_id'], event_id='fill_02', fill_price=100.0, fill_notional_usd=20.0,
        target_notional_usd=30.0, stop_level=pos['stop_level'], is_maker=True, ts_ms=now - 30_000,
    )
    assert app.store.get_open_position(plan['plan_id'])['qty_remaining'] == 0.3

    # Measured partial exit of 0.07 -> IEEE-754 0.22999999999999998 (valid non-crossed book: bid < ask)
    with patch.object(app.tier1, '_get_exit_l2', return_value={'bids': [[97.0, 1.0]], 'asks': [[98.0, 0.07]]}):
        ex1 = app.tier1._execute_market_exit_with_liquidity(
            prec=app.store.get_plan(plan['plan_id']), pos=app.store.get_open_position(plan['plan_id']),
            tk=None, price=98.0, requested_fraction=1.0, event_id='aave_tp1_part', reason='tp1_partial', now_ms=now,
        )['result']
    assert ex1['execution_coverage'] == 'measured_partial'
    # Move protection to breakeven + fees after TP1
    app.store.apply_move_protection_atomic(
        plan['plan_id'], position_id=pos['position_id'], new_stop_level=99.9,
        expected_revision=app.store.get_plan(plan['plan_id'])['plan_revision'],
        reason='aave_be_after_tp1', event_id='aave_move_be', ts_ms=now + 1_000,
    )

    # Restart runtime and verify cross-table equality + funding lookup before & after partial exit
    restored = C05Runtime(db)
    with restored.store._ro() as conn:
        pos_row = conn.execute('SELECT qty_remaining, stop_level FROM positions WHERE position_id=?', (pos['position_id'],)).fetchone()
        ev_row = conn.execute("SELECT payload_json FROM events WHERE event_id='aave_tp1_part'").fetchone()
    assert pos_row['qty_remaining'] == json.loads(ev_row['payload_json'])['qty_remaining_after']
    assert pos_row['stop_level'] == 99.9

    f1 = restored.shadow.accrue_funding(
        position_id=pos['position_id'], settlement_ts_ms=now - 10_000,
        rate_pct=0.01, mark_price=100.0, available_ms=now + 20_000,
    )
    f2 = restored.shadow.accrue_funding(
        position_id=pos['position_id'], settlement_ts_ms=now + 5_000,
        rate_pct=0.01, mark_price=100.0, available_ms=now + 20_000,
    )
    assert f1['status'] == 'accrued' and f1['boundary_qty'] == 0.3
    assert f2['status'] == 'accrued' and f2['boundary_qty'] == pos_row['qty_remaining']

    # Synthetic protective final exit after restart
    final = restored.shadow.exit_position(
        position_id=pos['position_id'], event_id='aave_stop_final', exit_price=99.9,
        fraction=1.0, reason='breakeven_stop', slippage_model='synthetic_fallback',
        liquidity_measured=False, fully_covered=False, ts_ms=now + 10_000,
    )
    assert final['status'] == 'closed'
    assert final['execution_coverage'] == 'estimated_unverified_liquidity'
    assert ex1['exit_qty'] + final['exit_qty'] + final['qty_remaining'] == 0.3


# =============================================================================
# 5. D08-D10 & D16-D17 regression controls
# =============================================================================

def test_d08_d10_proof_gating_ambiguity_censoring_and_missing_cost():
    scenario = dict(
        scenario_id='wp1-s1', symbol='BTCUSDT', timeframe='1m', direction='long',
        entry_region={'low': 99, 'high': 101}, invalidation={'level': 90},
        confirmation={'essential': 'close_above'},
        eligibility_evidence={'confirmed': True, 'proof_ref': 'p1'},
    )
    proof = dict(
        scenario_id='wp1-s1', symbol='BTCUSDT', timeframe='1m', proof_ref='p1', confirmed=True,
        observed_ms=1000, available_ms=1000, valid_until_ms=1999,
        scenario_sha256=_scenario_identity(scenario),
    )
    raw = json.dumps({'schema': 'jackal-calibration-confirmations-v1', 'receipts': {'p1': proof}}).encode()
    sealed = SealedConfirmationReceipts(raw, sha256(raw).hexdigest())
    data = [
        dict(open_ms=1000, close_ms=1999, available_ms=1999, o=100, h=101, l=99, c=100),
        dict(open_ms=2000, close_ms=2999, available_ms=2999, o=100, h=120, l=99, c=110),
    ]
    ok = evaluate_scenario_forward(scenario, data, decision_ms=1000, horizon_end_ms=2999,
                                   confirmation_receipts=sealed, fee_rt_bps=10.0)
    assert ok['mfe_r'] == 2.0
    assert ok['realized_pnl'] is None
    assert ok['verified_simulated_net_r'] is None
    assert ok['economic_outcome_status'] == 'incomplete'

    # Empty confirmation {} still blocks entry
    assert evaluate_scenario_forward(
        dict(scenario, confirmation={}), data, decision_ms=1000, horizon_end_ms=2999,
        confirmation_receipts=sealed,
    )['simulated_fill_ms'] is None

    # Ambiguous bar (hits both entry and stop in same bar) separated in calibrate_archive
    bare = {k: v for k, v in scenario.items() if k not in ('confirmation', 'eligibility_evidence')}
    ambig_bars = [
        dict(open_ms=1000, close_ms=1999, available_ms=1999, o=100, h=102, l=89, c=95),
        dict(open_ms=2000, close_ms=2999, available_ms=2999, o=95, h=105, l=94, c=100),
    ]
    report = calibrate_archive([
        dict(scenario=bare, bars=data, decision_ms=1000, horizon_end_ms=2999),
        dict(scenario=bare, bars=ambig_bars, decision_ms=1000, horizon_end_ms=2999),
        dict(scenario=bare, bars=data, decision_ms=1000, horizon_end_ms=3999),
    ])
    assert report['path_populations']['resolved']['gross_excursion_samples'] == 1
    assert report['path_populations']['ambiguous']['count'] == 1
    assert report['path_populations']['censored']['count'] == 1


def test_d16_d17_stale_collector_unknown_and_soft_exceeded_persists_across_restart(tmp_path):
    now = 1_800_000_000_000
    research = DailyBandwidthLedger(tmp_path / 'state' / 'bandwidth_ledger.sqlite3')
    research.record_bytes('native', 100_000_000, bytes_tx=1, ts_ms=now)
    c05_db = tmp_path / 'c05' / 'runtime.sqlite'
    c05_bw = tmp_path / 'c05' / 'bandwidth_ledger.sqlite3'
    collector = tmp_path / 'collector.sqlite'
    collector.touch()

    app = C05Runtime(c05_db, native_client=object(), bandwidth_ledger_path=c05_bw)
    app.hub.collector_v4_path = collector
    app.hub.bandwidth_ledger.record_bytes('native', 21_000_000, bytes_tx=1, ts_ms=now)
    w1 = C05WorkerLoop(app, enable_public_network=True, enable_ws=False)
    try:
        with patch('collector_v4.CollectorV4Reader.bandwidth_summary', return_value={
            'window_ms': DAY_MS, 'checked_ms': now - 35_000, 'rx_bytes': 0, 'tx_bytes': 0,
        }):
            w1._refresh_application_checkpoint(now)
        # 121 MB triggers soft_exceeded
        assert w1._application_checkpoint == 'soft_exceeded'
    finally:
        w1.close()

    # Restart with missing/stale Collector -> soft_exceeded persists; normal blocked, critical /klines allowed
    app2 = C05Runtime(c05_db, native_client=object(), bandwidth_ledger_path=c05_bw)
    app2.hub.collector_v4_path = collector
    w2 = C05WorkerLoop(app2, enable_public_network=True, enable_ws=False)
    try:
        w2._refresh_application_checkpoint(now + 10_000)
        assert w2._application_checkpoint == 'soft_exceeded'
        with pytest.raises(RuntimeError, match='application_budget_restricted'):
            w2._application_budget_admission('/fapi/v1/ticker/bookTicker', 'normal')
        w2._application_budget_admission('/fapi/v1/klines', 'critical')
        summary = unified_resource_summary(ledger_paths=[research.path], now_ms=now + 10_000)
        assert summary['application_checkpoint_state'] == 'unknown'
        assert summary['remaining_headroom_bytes'] is None
    finally:
        w2.close()
