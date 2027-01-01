"""FND-02 regressions: superseded readiness evidence must not authorize progression.

Semantics under test (from the existing contract):
- Discrete observations (closed bars and other timestamped series) are bound to
  exact identity: a newer observation supersedes the cited one even when its
  value matches, because temporal context is part of that evidence.
- Continuously updating ``live.*`` quotes remain the cited evidence only while
  the current value still equals the cited value inside its validity window.
- Ordered entry-sequence witnesses must match exactly.
- A stored receipt is revalidated downstream (entry/revision/activation), so
  evidence superseded after confirmation cannot authorize new exposure.
"""

from copy import deepcopy

import pytest

from test_rc7_session02_strategy import _monitor_with_professional_review, _typed_strategy
from test_rc7_s2_strategy_fidelity import (
    DECISION, HOUR, MIN, SYMBOL, accept, close_bar, entry_sequence, ingest_bar,
)

import c05_runtime

BAR_REF = 'metric:invalidation_close'
LIVE_REF = 'metric:review_tick'
FINDING = 'The cited observation supports structural acceptance.'


def _promote_response(ref=BAR_REF):
    return {'action': 'promote_monitor_only', 'readiness_adjudications': [
        {'condition_id': 'professional_review', 'evidence_ids': [ref], 'finding': FINDING}]}


def _apply_promote(app, parent, snapshot, now_ms, ref=BAR_REF):
    return app.tier3.apply_response(
        parent, snapshot=snapshot, response=_promote_response(ref),
        current_price=102, now_ms=now_ms)


def test_same_timestamp_unchanged_value_promotes(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now)
    result = _apply_promote(app, parent, snapshot, now + 1)
    assert result['applied'], result
    child = result['plan_id']
    assert app.store.get_plan(parent)['state'] == 'SUPERSEDED'
    assert app.store.get_plan(child)['state'] == 'ARMED'
    receipt = app.store.get_meta(f'readiness_adjudication:{child}')
    assert receipt['conditions']['professional_review']['evidence'][BAR_REF]['observed_ms'] == now - 1
    # Receipt is immediately active downstream while the cited bar is current.
    assert c05_runtime._active_readiness_ids(app.store, app.store.get_plan(child), now + 1, hub=app.hub) == (
        'professional_review',)


def test_same_timestamp_corrected_value_rejected(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now)
    # Re-ingest the SAME 1h bar (same open/close timestamps) with a corrected close.
    ingest_bar(app, '1h', close_bar('1h', 60, 104))
    result = _apply_promote(app, parent, snapshot, now + 10)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'
    assert len(app.store.list_plans()) == 1


def test_older_observation_than_cited_rejected(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = deepcopy(app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now))
    # Cite an observation timestamped AFTER the hub's current observation.
    rec = snapshot['readiness_evidence'][BAR_REF]
    rec['observed_ms'] += HOUR
    rec['valid_until_ms'] += HOUR
    result = _apply_promote(app, parent, snapshot, now + 10)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'


def test_newer_bar_changed_value_rejected(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(
        app.store.get_plan(parent), price=102, now_ms=now, deadline_ms=now + 2 * HOUR)
    # Newer closed bar (close 104) supersedes the cited bar before the response,
    # while the spot price stays inside the dispatch band.
    ingest_bar(app, '1h', close_bar('1h', 120, 104))
    result = _apply_promote(app, parent, snapshot, now + HOUR - 1)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'
    assert len(app.store.list_plans()) == 1
    assert app.store.get_meta(f'readiness_adjudication:{parent}') is None


def test_newer_bar_same_value_rejected_discrete_identity(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(
        app.store.get_plan(parent), price=102, now_ms=now, deadline_ms=now + 2 * HOUR)
    # Same numeric close on the NEXT bar is still different evidence.
    ingest_bar(app, '1h', close_bar('1h', 120, 102))
    result = _apply_promote(app, parent, snapshot, now + HOUR - 1)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'


def test_newer_live_changed_value_rejected(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now)
    app.hub.ingest_tick(SYMBOL, last=103, bid=102.99, ask=103.01, ts_ms=now + 400)
    result = _apply_promote(app, parent, snapshot, now + 500, ref=LIVE_REF)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'


def test_newer_live_same_value_accepted_within_validity_window(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now)
    # Continuously updating quote, unchanged value at a newer timestamp.
    app.hub.ingest_tick(SYMBOL, last=102, bid=101.99, ask=102.01, ts_ms=now + 400)
    result = _apply_promote(app, parent, snapshot, now + 500, ref=LIVE_REF)
    assert result['applied'], result
    assert app.store.get_plan(parent)['state'] == 'SUPERSEDED'


def test_missing_dispatched_evidence_rejected(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = deepcopy(app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now))
    del snapshot['readiness_evidence'][BAR_REF]
    result = _apply_promote(app, parent, snapshot, now + 1)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'


def test_expired_evidence_rejected(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(
        app.store.get_plan(parent), price=102, now_ms=now, deadline_ms=now + 2 * HOUR)
    # review_tick validity window is 1000 ms; respond just after it expires.
    result = _apply_promote(app, parent, snapshot, now + 1001, ref=LIVE_REF)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'


@pytest.mark.parametrize('tamper', ['plan_id', 'digest'])
def test_evidence_bound_to_other_plan_or_digest_rejected(tmp_path, tamper):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = deepcopy(app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now))
    if tamper == 'plan_id':
        snapshot['readiness_binding']['plan_id'] = 'some-other-plan'
    else:
        snapshot['readiness_binding']['plan_sha256'] = '0' * 64
    result = _apply_promote(app, parent, snapshot, now + 1)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'


def test_obsolete_plan_revision_cannot_promote(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(parent), price=102, now_ms=now)
    prec = app.store.get_plan(parent)
    app.store.revise_plan_in_place(
        parent, expected_revision=prec['plan_revision'],
        updates={'clocks': {'entry_expiry_ts': DECISION + 48 * HOUR}},
        reason='test revision', ts_ms=now)
    result = _apply_promote(app, parent, snapshot, now + 10)
    assert result['applied'] is False
    assert 'plan_revision_mismatch' in str(result['validation'])
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'


def test_concurrent_supersession_between_receipt_and_commit_rejected(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(
        app.store.get_plan(parent), price=102, now_ms=now, deadline_ms=now + 2 * HOUR)
    apply_at = now + MIN - 1  # exactly the next 1h bar's close availability
    original = app.tier3._readiness_receipt

    def racing_receipt(prec, plan, snap, response, *, now_ms_kw, request_id):
        receipt = original(prec, plan, snap, response, now=now_ms_kw, request_id=request_id)
        # A competing evidence update lands after generation, before commit.
        ingest_bar(app, '1h', close_bar('1h', 61, 104))
        return receipt

    app.tier3._readiness_receipt = lambda prec, plan, snap, response, *, now, request_id: racing_receipt(
        prec, plan, snap, response, now_ms_kw=now, request_id=request_id)
    result = _apply_promote(app, parent, snapshot, apply_at)
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert 'superseded before promotion commit' in result['validation']['reason']
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'
    assert len(app.store.list_plans()) == 1


def _valid_promotion(tmp_path, *, deadline_delta=2 * HOUR):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(
        app.store.get_plan(parent), price=102, now_ms=now, deadline_ms=now + deadline_delta)
    result = _apply_promote(app, parent, snapshot, now + 1)
    assert result['applied'], result
    return app, result['plan_id'], now


def test_regime_change_invalidates_stored_receipt_downstream(tmp_path):
    app, child, now = _valid_promotion(tmp_path)
    prec = app.store.get_plan(child)
    assert c05_runtime._active_readiness_ids(app.store, prec, now + 2, hub=app.hub) == ('professional_review',)
    app.store.register_market_shock('test regime shock', detected_ms=now + 2)
    assert c05_runtime._active_readiness_ids(
        app.store, app.store.get_plan(child), now + 2, hub=app.hub) == ()
    if prec['cluster_id']:
        app.store.bump_cluster_revision(prec['cluster_id'], ts_ms=now + 2)
        assert c05_runtime._active_readiness_ids(
            app.store, app.store.get_plan(child), now + 2, hub=app.hub) == ()


def test_superseded_receipt_blocks_entry_and_wakes_renewal(tmp_path):
    app, child, now = _valid_promotion(tmp_path)
    later = now + HOUR - 1  # receipt still inside its time validity, bar superseded
    ingest_bar(app, '1h', close_bar('1h', 120, 104))
    app.hub.ingest_tick(SYMBOL, last=102, bid=101.99, ask=102.01, ts_ms=later)
    assert c05_runtime._active_readiness_ids(app.store, app.store.get_plan(child), later, hub=app.hub) == ()
    step = app.step_tick(now_ms=later)
    assert app.store.get_open_position(child) is None
    assert app.store.get_plan(child)['state'] == 'ARMED'
    assert [w for w in step['wake_candidates']
            if w['plan_id'] == child and w['reason'] == 'readiness_evidence_renewal']
    assert not [a for a in step['actions'] if a.get('plan_id') == child and a.get('action') == 'SIM_FILL']


def test_confirm_qualitative_newer_changed_rejected_receipt_preserved(tmp_path):
    app, child, now = _valid_promotion(tmp_path)
    before = app.store.get_meta(f'readiness_adjudication:{child}')
    snapshot = app.tier3.snapshot_6_fields(
        app.store.get_plan(child), price=102, now_ms=now + 2 * MIN, deadline_ms=now + 4 * HOUR)
    ingest_bar(app, '1h', close_bar('1h', 120, 104))
    later = now + HOUR - 1
    result = app.tier3.apply_response(
        child, snapshot=snapshot, current_price=102, now_ms=later,
        response={'action': 'confirm_qualitative', 'verdict': 'confirm',
                  'readiness_adjudications': [
                      {'condition_id': 'professional_review', 'evidence_ids': [BAR_REF], 'finding': FINDING}]})
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    # The previously stored receipt was not overwritten by the invalid confirmation.
    assert app.store.get_meta(f'readiness_adjudication:{child}') == before


def test_repeated_invalid_promotions_create_no_plans_or_receipts(tmp_path):
    app, parent, now = _monitor_with_professional_review(tmp_path)
    snapshot = app.tier3.snapshot_6_fields(
        app.store.get_plan(parent), price=102, now_ms=now, deadline_ms=now + 2 * HOUR)
    ingest_bar(app, '1h', close_bar('1h', 120, 104))
    for _ in range(3):
        result = _apply_promote(app, parent, snapshot, now + HOUR - 1)
        assert result['applied'] is False
        assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'
    assert len(app.store.list_plans()) == 1
    assert app.store.get_meta(f'readiness_adjudication:{parent}') is None


def test_repeated_invalid_renewal_consultation_is_throttled(tmp_path):
    app, child, now = _valid_promotion(tmp_path)
    # Dispatch two minutes before the next 1h close (inside the 300s deadline),
    # so the superseding bar lands while the consultation is in flight.
    dispatched = DECISION + 2 * HOUR - 1 - 120_000
    app.hub.ingest_tick(SYMBOL, last=102, bid=101.99, ask=102.01, ts_ms=dispatched)
    prepared = app.tier3.prepare_async_consultation(
        child, reason='readiness_evidence_renewal', episode_key='readiness_evidence_renewal',
        now_ms=dispatched, allow_refresh=False)
    assert prepared['ready'], prepared
    # The bar cited at dispatch is superseded before the response lands.
    ingest_bar(app, '1h', close_bar('1h', 120, 104))
    responded = DECISION + 2 * HOUR - 1
    app.hub.ingest_tick(SYMBOL, last=102, bid=101.99, ask=102.01, ts_ms=responded)
    committed = app.tier3.commit_async_consultation(
        plan_id=child, budget_id=prepared['budget_id'], snapshot=prepared['snapshot'],
        response={'action': 'confirm_qualitative', 'verdict': 'confirm',
                  'readiness_adjudications': [
                      {'condition_id': 'professional_review', 'evidence_ids': [BAR_REF], 'finding': FINDING}]},
        episode_key='readiness_evidence_renewal', reason='readiness_evidence_renewal',
        dispatched_ms=prepared['dispatched_ms'], price_at_dispatch=102, now_ms=responded)
    assert committed['result']['applied'] is False
    assert committed['result']['validation']['status'] == 'invalid_readiness_adjudication'
    assert app.store.get_open_position(child) is None
    # Existing cooldown/backoff controls prevent an uncontrolled renewal loop.
    again = app.tier3.prepare_async_consultation(
        child, reason='readiness_evidence_renewal', episode_key='readiness_evidence_renewal',
        now_ms=responded + 1000, allow_refresh=False)
    assert again['ready'] is False
    assert again['status'] == 'throttled'


def _sequence_monitor(tmp_path):
    handover, proposal = _typed_strategy()
    scenario = handover['opportunities'][0]['scenarios'][0]
    scenario['entry_sequence'] = entry_sequence()
    scenario['conditions']['readiness'] = {'kind': 'all', 'conditions': [scenario['conditions']['readiness'], {
        'kind': 'qualitative', 'id': 'professional_review',
        'description': 'Review the ordered sequence witnesses.', 'evidence': {'kind': 'entry_sequence'}}]}
    proposal['disposition'] = 'monitor_only'
    proposal['sizing_and_costs']['order_type'] = 'market'
    app = c05_runtime.C05Runtime(tmp_path / 'seq.sqlite3')
    compiled = accept(app, handover=handover, proposal=proposal)
    assert compiled['status'] == 'consumed', compiled
    parent = compiled['plan_ids'][0]
    ingest_bar(app, '1h', close_bar('1h', 60, 106))
    ingest_bar(app, '15m', close_bar('15m', 75, 102))
    ingest_bar(app, '15m', close_bar('15m', 90, 104))
    app.hub.ingest_tick(SYMBOL, last=104, bid=103.99, ask=104.01, ts_ms=DECISION + 90 * MIN)
    return app, parent


def test_entry_sequence_witness_change_rejected_at_receipt(tmp_path):
    app, parent = _sequence_monitor(tmp_path)
    dispatched = DECISION + 90 * MIN
    snapshot = app.tier3.snapshot_6_fields(
        app.store.get_plan(parent), price=104, now_ms=dispatched, deadline_ms=dispatched + 2 * HOUR)
    assert 'entry_sequence' in snapshot['readiness_evidence']
    # A new renewed-acceptance witness replaces the cited ordered sequence.
    ingest_bar(app, '15m', close_bar('15m', 105, 104))
    result = app.tier3.apply_response(
        parent, snapshot=snapshot, current_price=104, now_ms=DECISION + 105 * MIN,
        response={'action': 'promote_monitor_only', 'readiness_adjudications': [
            {'condition_id': 'professional_review', 'evidence_ids': ['entry_sequence'],
             'finding': 'Ordered sequence completed and remains valid.'}]})
    assert result['applied'] is False
    assert result['validation']['status'] == 'invalid_readiness_adjudication'
    assert 'no longer the active closed sequence' in result['validation']['reason']
    assert app.store.get_plan(parent)['state'] == 'MONITOR_ONLY'


def test_entry_sequence_record_current_helper_lifecycle(tmp_path):
    app, parent = _sequence_monitor(tmp_path)
    plan = app.store.get_plan(parent)['plan']
    status = app.hub.entry_sequence_status(plan, DECISION + 90 * MIN)
    assert status['satisfied']
    rec = {'witnesses': status['witnesses'], 'valid_until_ms': status['witnesses'][-1]['close_ms'] + 20 * MIN}
    assert c05_runtime._readiness_record_current(app.hub, plan, 'entry_sequence', rec, DECISION + 90 * MIN)
    # Witnesses superseded by a later completion.
    ingest_bar(app, '15m', close_bar('15m', 105, 104))
    assert not c05_runtime._readiness_record_current(app.hub, plan, 'entry_sequence', rec, DECISION + 105 * MIN)
    # And after the completion TTL the cited record is expired regardless.
    assert not c05_runtime._readiness_record_current(
        app.hub, plan, 'entry_sequence', rec, rec['valid_until_ms'] + 1)


def test_confirmation_rejects_regime_change_between_receipt_and_commit(tmp_path, monkeypatch):
    app, child, now = _valid_promotion(tmp_path)
    before = app.store.get_meta(f'readiness_adjudication:{child}')
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(child), price=102, now_ms=now + 3)
    original = app.tier3._readiness_receipt

    def build_receipt(*args, **kwargs):
        receipt = original(*args, **kwargs)
        app.store.register_market_shock('regime changed during confirmation', detected_ms=now + 4)
        return receipt

    monkeypatch.setattr(app.tier3, '_readiness_receipt', build_receipt)
    result = app.tier3.apply_response(
        child, snapshot=snapshot, response={
            **_promote_response(), 'action': 'confirm_qualitative', 'verdict': 'confirm',
        },
        current_price=102, now_ms=now + 4,
    )
    assert result['applied'] is False
    assert result['validation']['status'] == 'confirmation_evidence_context_changed'
    assert app.store.get_meta(f'readiness_adjudication:{child}') == before
