"""Offline regression for RC7 Session 2 reliability and accounting repairs."""
from contextlib import closing
import json
import shutil
import sqlite3
import time
from unittest.mock import patch
import zipfile

import pytest

from test_rc7_s1_wp1_simulation import (
    _bar_1m, _list_events, _make_pepe_long_plan, _make_wld_short_plan, _seed_open_position,
)
import c05_runtime as rt
import c05_worker as worker_mod
import diagnostic_export as export
import diagnostic_spans as spans
import shared_evidence as evidence
import sqlite_readonly as sql_ro


def _copy_uncheckpointed_db(donor, target, statement, args):
    with closing(sqlite3.connect(donor)) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.execute(statement, args)
        conn.commit()
        shutil.copyfile(donor, target)
        shutil.copyfile(donor.with_name(donor.name + '-wal'), target.with_name(target.name + '-wal'))


def _source_files(root):
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.iterdir()}


def test_export_and_status_include_committed_wal_without_source_sidecars(tmp_path, capsys):
    source = tmp_path / 'input'
    source.mkdir()
    db = source / 'c05 # fixture.sqlite'
    donor = tmp_path / 'donor.sqlite'
    rt.C05Runtime(donor)
    now = int(time.time() * 1000)
    _copy_uncheckpointed_db(
        donor, db, 'INSERT INTO runtime_meta VALUES (?, ?, ?)', ('last_seen_ms', str(now - 1), now),
    )
    bw = source / 'bandwidth_ledger.sqlite3'
    bw_donor = tmp_path / 'bandwidth-donor.sqlite'
    evidence.DailyBandwidthLedger(bw_donor)
    _copy_uncheckpointed_db(
        bw_donor, bw,
        'INSERT INTO llm_telemetry(ts_ms, stage, prompt_tokens, call_purpose, usage_basis) VALUES (?, ?, ?, ?, ?)',
        (now - 1, 'c05', 321, 'consultation', 'measured_host'),
    )
    collector = source / 'collector.sqlite'
    v4_donor = tmp_path / 'collector-donor.sqlite'
    with closing(sqlite3.connect(v4_donor)) as conn:
        conn.execute('CREATE TABLE bandwidth_journal(ts_ms, tx_bytes, rx_bytes, succeeded, endpoint)')
        conn.commit()
    _copy_uncheckpointed_db(
        v4_donor, collector, 'INSERT INTO bandwidth_journal VALUES (?, ?, ?, ?, ?)',
        (now - 1, 3, 13, 1, 'fixture-endpoint'),
    )
    before = _source_files(source)
    assert not any(name.endswith('-shm') for name in before)

    archive = tmp_path / 'summary.zip'
    result = export.export_diagnostic_bundle(archive, c05_db=db, collector_v4_path=collector)
    assert result['exported']
    with zipfile.ZipFile(archive) as bundle:
        assert json.loads(bundle.read('c05/runtime_meta.json'))['last_seen_ms'] == now - 1
        summary = json.loads(bundle.read('resources/unified_bandwidth.json'))
        assert summary['llm_telemetry']['prompt_tokens_total'] == 321
        assert summary['collector_v4_rx_only_bytes'] == 13
        assert summary['collector_v4_tx_bytes'] == 3
    assert _source_files(source) == before

    assert worker_mod.main(['status', '--db', str(db), '--collector-v4', str(collector)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['runtime']['last_seen_ms'] == now - 1
    assert status['unified_resource_summary']['llm_telemetry']['prompt_tokens_total'] == 321
    assert status['resource_snapshot_errors'] == {}
    assert _source_files(source) == before


def test_sqlite_capture_refuses_moving_source_and_read_only_never_creates_db(tmp_path):
    missing = tmp_path / 'missing.sqlite'
    assert evidence.unified_resource_summary(ledger_paths=[missing])['ledgers_read'] == []
    with pytest.raises(sqlite3.OperationalError):
        with sql_ro.read_only(missing):
            pytest.fail('a missing source opened')
    assert not missing.exists()

    db = tmp_path / 'source.sqlite'
    with closing(sqlite3.connect(db)) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE samples(n)')
        writer.commit()
        original_digest = sql_ro._digest

        def move_after_copy(file, copy_to=None):
            checksum = original_digest(file, copy_to)
            if copy_to is not None and file == db.with_name(db.name + '-wal'):
                writer.execute('INSERT INTO samples VALUES (1)')
                writer.commit()
            return checksum

        with patch.object(sql_ro, '_digest', side_effect=move_after_copy):
            with pytest.raises(sql_ro.SnapshotUnavailable, match='changed during capture'):
                with sql_ro.stable_snapshot(db):
                    pytest.fail('a moving source produced a snapshot')
        with sql_ro.read_only(db) as read:
            assert read.execute('SELECT COUNT(*) FROM samples').fetchone()[0] == 3
            with pytest.raises(sqlite3.OperationalError, match='readonly'):
                read.execute('INSERT INTO samples VALUES (2)')


@pytest.mark.parametrize('known_settlement', [False, True])
def test_short_funding_boundary_uses_persisted_symbol_schedule_and_observed_cost(tmp_path, known_settlement):
    db = tmp_path / 'runtime.sqlite'
    app = rt.C05Runtime(db)
    start = 1_798_200_120_000
    boundary = start + 60_000
    plan = _make_wld_short_plan(created_ms=start - 120_000)
    pos = _seed_open_position(app, plan, 0.264, 10_000.0, start - 60_000)
    sym = pos['symbol']
    app.hub.ingest_funding_info([{'symbol': sym, 'fundingIntervalHours': 1}], fetched_ms=start - 1_000)
    app.hub.ingest_funding_snapshot(
        sym, next_funding_time_ms=boundary, mark_price=0.264, last_funding_rate=0.02,
        observation_ms=start, available_ms=start,
    )
    app.hub.ingest_tick(sym, last=0.264, bid=0.2639, ask=0.2641, observation_ms=start, available_ms=start)
    app.step_tick(now_ms=start)
    app.store.set_meta('last_seen_ms', start)

    restarted = rt.C05Runtime(db)
    if known_settlement:
        settlements = {sym: [{'settlement_ts_ms': boundary, 'rate_pct': 0.10, 'mark_price': 0.265}]}
    else:
        # This rate has no qualified mark at settlement. The bar close must
        # never be silently substituted to manufacture an accounting entry.
        settlements = {sym: [{'settlement_ts_ms': boundary, 'rate_pct': 0.10}]}
    result = restarted.recover_from_offline(
        now_ms=boundary, bars_by_symbol={sym: [_bar_1m(start, 0.264, 0.265, 0.263, 0.264)]},
        funding_events_by_symbol=settlements,
    )
    coverage = result['funding_coverage'][pos['position_id']]
    assert coverage['expected_boundary_count'] == 1
    updated = restarted.store.get_open_position(plan['plan_id'])
    if known_settlement:
        assert coverage['accrued_settlements_ms'] == [boundary]
        assert coverage['unverified_boundaries_ms'] == []
        assert updated['incurred_funding_usd'] == pytest.approx(-pos['qty_remaining'] * 0.265 * 0.001, abs=1e-6)
    else:
        assert coverage['accrued_settlements_ms'] == []
        assert coverage['unverified_boundaries_ms'] == [boundary]
        assert f'funding_settlement_unverified_offline:{sym}' in result['evidence_uncertainty']
        assert updated['incurred_funding_usd'] == 0


def test_reconstructed_exit_retires_gap_without_erasing_uncertainty(tmp_path):
    db = tmp_path / 'runtime.sqlite'
    app = rt.C05Runtime(db)
    start = 1_798_200_120_000
    opened = start + 20_000
    plan = _make_wld_short_plan(created_ms=start - 60_000)
    pos = _seed_open_position(app, plan, 0.264, 10_000.0, opened)
    sym = pos['symbol']
    app.store.set_meta('last_seen_ms', start)
    app.store.set_meta(f'funding_schedule:{sym}', {
        'observation_end_ms': start + 5_000, 'available_ms': start + 10_000,
        'next_funding_time_ms': start + 3_600_000, 'cadence_hours': 1,
        'cadence_source': 'verified_from_fundingInfo',
    })
    app.store.set_meta('position_protection_health', {pos['position_id']: {'status': 'unobservable'}})
    close_at = start + 120_000
    recovered = app.recover_from_offline(now_ms=close_at, bars_by_symbol={
        sym: [_bar_1m(start + 60_000, 0.264, 0.35, 0.263, 0.34)],
    })
    assert recovered['epistemic_class'] == 'retrospective_offline_reconstruction'
    assert recovered['funding_coverage'][pos['position_id']]['basis'] == 'verified_from_fundingInfo'
    assert recovered['retired_unresolved_intervals'] == {sym: [[start, start + 60_000]]}
    assert app.store.get_open_position(plan['plan_id']) is None
    assert app.store.get_meta('unresolved_recovery_intervals') == {}
    saved = app.store.get_meta('historical_recovery_gaps')
    assert saved[f'gap:{start}']['status'] == 'closed_unverified'
    before = _list_events(app.store, plan['plan_id'])
    restored = rt.C05Runtime(db)
    restored.recover_from_offline(now_ms=close_at, bars_by_symbol={})
    restored.step_tick(now_ms=close_at)
    assert restored.store.get_meta('historical_recovery_gaps') == saved
    assert restored.store.get_meta('position_protection_health') == {}
    assert _list_events(restored.store, plan['plan_id']) == before


@pytest.mark.parametrize('direction,reference,plan_factory', [
    ('short', 0.264, _make_wld_short_plan),
    ('long', 0.003935, _make_pepe_long_plan),
])
def test_explicit_exit_reference_slippage_fees_and_pnl_agree(tmp_path, direction, reference, plan_factory):
    app = rt.C05Runtime(tmp_path / 'runtime.sqlite')
    now = 1_798_200_240_000
    plan = plan_factory(created_ms=now - 120_000)
    pos = _seed_open_position(app, plan, reference, 5_000.0, now - 60_000)
    pid = plan['plan_id']
    snapshot = app.tier3.snapshot_6_fields(app.store.get_plan(pid), price=reference, now_ms=now)
    result = app.tier3.apply_response(
        pid, snapshot=snapshot, now_ms=now, current_price=reference,
        response={'action': 'shadow_manage_action', 'manage_action': 'exit', 'exit_price': reference},
    )
    assert result['applied']
    exit_record = next(e['payload'] for e in _list_events(app.store, pid) if e['event_type'] == 'SIM_EXIT')
    direction_sign = 1 if direction == 'long' else -1
    expected_bps = plan['sizing_and_costs']['assumed_slippage_bps']
    expected_px = round(reference * (1 - direction_sign * expected_bps / 10_000), 8)
    assert exit_record['slippage_bps'] == expected_bps
    assert exit_record['reference_price_basis'] == 'explicit_response_price'
    assert exit_record['exit_price'] == expected_px
    assert exit_record['liquidity_measured'] is False
    assert exit_record['exit_fee_usd'] == pytest.approx(pos['qty_remaining'] * expected_px * 0.0005, abs=1e-6)
    expected_gross = (expected_px - reference) * pos['qty_remaining'] * direction_sign
    assert exit_record['net_pnl_usd'] == pytest.approx(expected_gross - exit_record['exit_fee_usd'] - pos['incurred_fees_usd'], abs=1e-6)


def test_queued_response_drains_before_thread_rotation_and_has_apply_span(tmp_path):
    app = rt.C05Runtime(tmp_path / 'runtime.sqlite')
    span_path = tmp_path / 'task-spans.jsonl'
    worker = worker_mod.C05WorkerLoop(app, task_spans_path=span_path)
    try:
        now = 1_798_200_240_000
        plan = _make_wld_short_plan(created_ms=now - 120_000)
        pos = _seed_open_position(app, plan, 0.264, 5_000.0, now - 60_000)
        app.hub.ingest_tick(pos['symbol'], last=0.264, bid=0.2639, ask=0.2641, observation_ms=now, available_ms=now)
        app.store.update_c05_thread_state(thread_id='original-thread', ts_ms=now)
        enqueued = worker.enqueue_tier3_for_host(plan['plan_id'], reason='authored_wake_expr', episode_key='test', now_ms=now)
        assert enqueued['status'] == 'enqueued'
        rid = enqueued['request_id']
        claim = app.store.claim_host_request(rid, claimant='fixture-host', ts_ms=now + 1)
        queued = worker.queue_host_response(
            rid, {'action': 'continue'}, host_meta={'thread_id': 'original-thread'},
            expected_claim_epoch=claim['claim_epoch'], now_ms=now + 2,
        )
        assert queued['status'] == 'queued'
        prepared = app.store.prepare_thread_rotation(ts_ms=now + 3)
        assert prepared['queued_response_ids'] == [rid]
        assert prepared['can_complete_immediately'] is False
        handoff = prepared['handoff']['handoff_id']
        held = app.store.complete_thread_rotation(
            handoff_id=handoff, new_thread_id='new-thread', force_requeue_claims=True, ts_ms=now + 4,
        )
        assert held['reason'] == 'durable_queued_responses_present'
        assert app.store.get_host_request(rid)['status'] == 'response_queued'

        completed = worker._process_submitted_responses(now + 5)
        assert completed[0]['applied']
        assert app.store.get_host_request(rid)['status'] == 'completed'
        rotated = app.store.complete_thread_rotation(handoff_id=handoff, new_thread_id='new-thread', ts_ms=now + 6)
        assert rotated['rotated']
        assert rotated['shared_c05_thread']['thread_id'] == 'new-thread'
        worker.run_once(now_ms=now + 7)
        worker.run_once(now_ms=now + 8)
        assert [span['phase'] for span in spans.load_spans_jsonl(span_path)] == [
            'consultation_prepare_and_enqueue', 'consultation_apply', 'worker_cycle_sample',
        ]
    finally:
        worker.close()


def test_protection_rounding_and_tiny_partial_exit_preserve_open_risk(tmp_path):
    app = rt.C05Runtime(tmp_path / 'runtime.sqlite')
    now = 1_798_200_240_000
    plan = _make_wld_short_plan(created_ms=now - 120_000)
    pid = plan['plan_id']
    pos = _seed_open_position(app, plan, 0.264, 5_000.0, now - 60_000)
    with pytest.raises(rt.RiskInvariantError, match='below supported price precision'):
        app.store.apply_move_protection_atomic(
            pid, position_id=pos['position_id'], event_id='bad-rounding', new_stop_level=1e-9, reason='test',
        )
    assert app.store.get_open_position(pid)['stop_level'] == pos['stop_level']

    fraction = 0.9999999
    result = app.shadow.exit_position(
        position_id=pos['position_id'], event_id='near-full-depth', exit_price=0.2642,
        fraction=fraction, slippage_model='l2_depth_partial', liquidity_measured=True,
        fully_covered=False, filled_fraction=fraction, requested_fraction=1.0,
    )
    assert result['status'] == 'partial_exit'
    assert result['qty_remaining'] > 0.0
    assert result['exit_qty'] + result['qty_remaining'] == pytest.approx(pos['qty_remaining'])
    assert result['requested_exit_fraction_of_position'] == 1.0
    assert result['executed_exit_fraction_of_position'] == pytest.approx(fraction, rel=1e-12)
