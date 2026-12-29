"""Offline package controls for independent clocks and qualified accounting."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from test_rc7_s1_wp1_simulation import _list_events, _make_wld_short_plan, _seed_open_position
from c05_runtime import C05Runtime, SharedEvidenceHub, store_mod
from c05_worker import C05WorkerLoop
from collector_v4 import CollectorV4Reader

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from forward_calibration import calibrate_archive, evaluate_scenario_forward


def test_premium_and_bbo_use_their_own_completion_clocks():
    clock = [1_800_000_000_000]
    start = clock[0]
    hub = SharedEvidenceHub(native_client=object())

    def respond(path, params, **kwargs):
        if path.endswith('bookTicker'):
            clock[0] += 100
            return {'bidPrice': '99', 'askPrice': '101', 'time': clock[0] - 10}
        clock[0] += 400
        return {'indexPrice': '97', 'time': clock[0] - 10}

    with patch.object(store_mod, '_now_ms', side_effect=lambda: clock[0]), patch.object(hub, '_native_get', side_effect=respond):
        result = hub.poll_native_ticks(['TESTUSDT'], mark_index_symbols=['TESTUSDT'])
    assert result['updated'] == result['premium_updated'] == ['TESTUSDT']
    tick = hub.latest_tick('TESTUSDT')
    assert (tick['bbo_observation_ms'], tick['bbo_available_ms']) == (start + 90, start + 100)
    assert (tick['index_observation_ms'], tick['index_available_ms']) == (start + 490, start + 500)
    assert tick['mark'] is None and tick['mark_available_ms'] is None


def test_premium_remains_usable_when_quote_fails_and_delayed_mark_does_not_renew():
    hub = SharedEvidenceHub(native_client=object())
    now = 1_800_000_000_000
    with patch.object(hub, '_native_get', side_effect=[TimeoutError(), {'markPrice': '99', 'time': now - 10}]):
        report = hub.poll_native_ticks(['TESTUSDT'], mark_index_symbols=['TESTUSDT'], now_ms=now)
    assert report['updated'] == [] and report['premium_updated'] == ['TESTUSDT']
    with patch.object(hub, '_native_get', return_value={'markPrice': '101', 'time': now - 20}):
        report = hub.poll_native_premium_index(['TESTUSDT'], now_ms=now + 100)
    assert report['updated'] == []
    tick = hub.latest_tick('TESTUSDT')
    assert tick['mark'] == 99 and tick['mark_available_ms'] == now


def test_funding_refresh_replaces_snapshot_and_malformed_does_not_renew(tmp_path):
    from time import time

    now = int(time() * 1000) - 1_000
    cache = tmp_path / 'funding.json'
    hub = SharedEvidenceHub(native_client=object(), funding_info_cache_path=cache)
    for offset, rows, expected in (
        (0, [{'symbol': 'TESTUSDT', 'fundingIntervalHours': 4.0}], True),
        (1, [{'symbol': 'TESTUSDT', 'fundingIntervalHours': 2.5}], False),
        (2, [], True),
    ):
        with patch.object(hub, '_native_get', return_value=rows):
            assert hub.refresh_funding_info(now_ms=now + offset, force=True) is expected
    assert hub.funding_cadence('TESTUSDT', now_ms=now + 2)[0] is None
    restored = SharedEvidenceHub(funding_info_cache_path=cache)
    assert restored.funding_cadence('TESTUSDT')[1] == 'unverified_omitted_from_fundingInfo'
    assert restored.funding_cadence('TESTUSDT', now_ms=now + 13 * 3_600_000)[1] == 'unverified_stale_fundingInfo'


def test_settlement_endpoint_requires_venue_symbol_boundary_rate_and_mark():
    hub = SharedEvidenceHub(native_client=object())
    boundary = 1_800_000_000_000
    rows = [
        {'symbol': 'TESTUSDT', 'fundingTime': boundary, 'fundingRate': '0', 'markPrice': '100'},
        {'symbol': 'OTHERUSDT', 'fundingTime': boundary, 'fundingRate': '0.01', 'markPrice': '50'},
        {'symbol': 'TESTUSDT', 'fundingTime': boundary + 1, 'fundingRate': '0.01'},
    ]
    with patch.object(hub, '_native_get', return_value=rows) as fetch:
        result = hub.fetch_settled_funding('TESTUSDT', [boundary, boundary + 1], now_ms=boundary + 100)
    assert fetch.call_args.args[0] == '/fapi/v1/fundingRate'
    assert result == [{'settlement_ts_ms': boundary, 'rate_pct': 0.0, 'mark_price': 100.0,
                       'available_ms': boundary + 100, 'source': 'binance_fapi_fundingRate'}]


def test_worker_checkpoint_shares_research_usage_and_keeps_protective_capacity(tmp_path):
    from shared_evidence import DailyBandwidthLedger

    now = 1_800_000_000_000
    research = DailyBandwidthLedger(tmp_path / 'state' / 'bandwidth_ledger.sqlite3')
    research.record_bytes('native', 100_000_000, bytes_tx=1, ts_ms=now)
    app = C05Runtime(tmp_path / 'c05' / 'runtime.sqlite', native_client=object(),
                     bandwidth_ledger_path=tmp_path / 'c05' / 'bandwidth_ledger.sqlite3')
    app.hub.bandwidth_ledger.record_bytes('native', 21_000_000, bytes_tx=1, ts_ms=now)
    worker = C05WorkerLoop(app, enable_public_network=True, enable_ws=False)
    try:
        worker._refresh_application_checkpoint(now)
        assert worker._application_checkpoint == 'soft_exceeded'
        with pytest.raises(RuntimeError, match='application_budget_restricted'):
            worker._application_budget_admission('/fapi/v1/ticker/bookTicker', 'normal')
        worker._application_budget_admission('/fapi/v1/ticker/bookTicker', 'critical')
        with pytest.raises(RuntimeError, match='application_budget_restricted'):
            worker._application_budget_admission('/fapi/v1/fundingRate', 'critical')
        recovery = now + 86_400_001
        research.record_bytes('native', 1, bytes_tx=1, ts_ms=recovery)
        worker._refresh_application_checkpoint(recovery)
        assert worker._application_checkpoint == 'soft_exceeded'  # Collector coverage still unknown.
        collector = tmp_path / 'collector.sqlite'
        collector.touch()
        app.hub.collector_v4_path = collector
        recovery += 30_000
        with patch.object(CollectorV4Reader, 'bandwidth_summary', return_value={
            'window_ms': 86_400_000, 'checked_ms': recovery, 'rx_bytes': 0, 'tx_bytes': 0,
        }):
            worker._refresh_application_checkpoint(recovery)
        assert worker._application_checkpoint == 'below_soft_checkpoint'
    finally:
        worker.close()


@pytest.mark.parametrize('rate', [0.1, 0.0, -0.1])
def test_funding_rollover_and_late_settlement_quantity_after_restart(tmp_path, rate):
    db = tmp_path / 'runtime.sqlite'
    app = C05Runtime(db)
    start = 1_798_200_120_000
    boundary = start + 60_000
    plan = _make_wld_short_plan(created_ms=start - 120_000)
    position = _seed_open_position(app, plan, 0.264, 10_000.0, start - 60_000)
    symbol = position['symbol']
    app.hub.ingest_funding_snapshot(symbol, last_funding_rate=0.02, mark_price=0.264,
                                    next_funding_time_ms=boundary, observation_ms=start, available_ms=start)
    app.step_tick(now_ms=start)
    app.hub.ingest_funding_snapshot(symbol, last_funding_rate=0.03, mark_price=0.264,
                                    next_funding_time_ms=boundary + 3_600_000,
                                    observation_ms=boundary + 1, available_ms=boundary + 1)
    app.step_tick(now_ms=boundary + 1)
    assert app.store.get_open_position(plan['plan_id'])['incurred_funding_usd'] == 0
    assert any(event['event_type'] == 'SIM_FUNDING_EXPECTED' and event['ts_ms'] == boundary
               for event in _list_events(app.store, plan['plan_id']))
    app.shadow.exit_position(position_id=position['position_id'], event_id='partial', exit_price=0.264,
                             fraction=0.5, ts_ms=boundary + 10)
    app.shadow.exit_position(position_id=position['position_id'], event_id='closed', exit_price=0.264,
                             ts_ms=boundary + 20)
    restarted = C05Runtime(db)
    evidence = {symbol: [{'settlement_ts_ms': boundary, 'available_ms': boundary + 30,
                          'rate_pct': rate, 'mark_price': 0.265}]}
    assert restarted.reconcile_funding_settlements(evidence, now_ms=boundary + 29) == []
    booked = restarted.reconcile_funding_settlements(evidence, now_ms=boundary + 30)[0]
    assert booked['boundary_qty'] == position['qty_remaining']
    assert booked['funding_cost_usd'] == pytest.approx(-position['qty_remaining'] * 0.265 * rate / 100, abs=1e-6)
    assert booked['settlement_status'] == ('verified_zero_booked' if rate == 0 else 'verified_booked')
    assert restarted.reconcile_funding_settlements(evidence, now_ms=boundary + 31)[0]['status'] == 'duplicate_ignored'


def bar(start, end, o, h, l, c):
    return {'open_ms': start, 'close_ms': end, 'available_ms': end, 'o': o, 'h': h, 'l': l, 'c': c}


def test_forward_overlap_confirmation_and_median():
    scenario = {'direction': 'long', 'entry_region': {'low': 99, 'high': 101}, 'invalidation': {'level': 95}}
    trigger = bar(1000, 1100, 100, 120, 99, 102)
    later = bar(1100, 1200, 102, 105, 101, 103)
    kwargs = dict(decision_ms=1000, horizon_end_ms=1200)
    result = evaluate_scenario_forward(scenario, [dict(trigger, open_ms=900), later], **kwargs)
    assert result['mfe_r'] is None
    assert evaluate_scenario_forward(dict(scenario, confirmation={'required': True}), [trigger, later],
                                     **kwargs)['reason'] == 'contact_without_qualified_entry_confirmation'
    result = evaluate_scenario_forward(scenario, [trigger, later], fee_rt_bps=2, **kwargs)
    assert result['mfe_r'] == 1 and result['net_mfe_r_illustration'] is None
    short = dict(scenario, direction='short', invalidation={'level': 105})
    report = calibrate_archive([
        dict(scenario=scenario, bars=[trigger, later], **kwargs),
        dict(scenario=short, bars=[bar(1000, 1100, 100, 101, 80, 98), bar(1100, 1200, 98, 99, 85, 95)], **kwargs),
    ])
    assert report['mfe_sample_count'] == 2 and report['median_mfe_r'] == 2


def test_discovery_flow_normalizes_units_and_preserves_partition_identity():
    step = 300_000
    def row(symbol, start, part, scale):
        return {'symbol': symbol, 'start_ms': start, 'end_ms': start + step, 'part': part,
                'price_scale': scale, 'qty_scale': scale, 'interval_ms': step, 'observed_minutes': 5,
                'open': '10', 'close': '10', 'buy': '7', 'sell': '3', 'quote': '100',
                'lane': 'flow', 'quality': 'observed_contiguous', 'available_ms': start + step,
                'availability_known': True, 'receipt_sha256': 'a' * 64, 'segment_id': 'synthetic',
                'multipart_complete': True, 'boot_id': 'synthetic'}

    reader = CollectorV4Reader('synthetic.sqlite')
    supplied = [row('TESTUSDT', 0, 1, 1), row('TESTUSDT', step, 1, 3),
                dict(row('LATEUSDT', step, 0, 1), available_ms=2 * step + 1)]
    with patch.object(reader, 'query_flow', return_value={'rows': supplied, 'truncated': False}):
        report = reader.scan_flow_anomalies(start_ms=0, end_ms=2 * step, cutoff_ms=2 * step,
                                            min_quote_usd=0)
    ranked = report['top_participation_quote_usd']
    assert len(ranked) == 1 and ranked[0]['quote_usd_exact'] == '200'
    assert ranked[0]['base_volume_exact'] == '20'
