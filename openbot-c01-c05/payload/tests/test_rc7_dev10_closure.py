"""Production-shaped offline controls for the dev10 closure."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import sys
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
import analytical_microstructure as am
from c03_research import Research
from c04_workspace import C04Workspace
from c05_runtime import C05Runtime
from c05_state_store import C05StateError
from c05_worker import C05WorkerLoop
from shared_evidence import ApplicationTransferBudget, DAY_MS, DailyBandwidthLedger, unified_resource_summary
from test_rc7_s1_wp1_simulation import _make_wld_short_plan, _seed_open_position

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from forward_calibration import SealedConfirmationReceipts, _scenario_identity, calibrate_archive, evaluate_scenario_forward
from opportunity_trace import _compare_economics, build_trace


def bars():
    return [dict(t=i * 1000, ct=(i + 1) * 1000 - 1, o=100, h=101, l=99, c=100,
                 qv=100, v=1, tq=60, tb=0.6) for i in range(8)]


@pytest.mark.parametrize('invalid', [200, -1, float('inf'), float('nan'), 'broken'])
def test_invalid_taker_data_keeps_independent_base_and_partial_quote(invalid):
    rows = bars()
    rows[0]['tq'] = invalid
    result = am.candle_taker_delta_proxy(rows, cutoff_ms=7999)
    assert result['taker_buy_ratio'] == 0.6
    assert result['coverage_status'] == 'partial' and result['measured_bars'] == 7
    assert result['measured_base_bars'] == 8 and result['unknown_volume_quote'] == 100


def test_base_fallback_and_inconsistent_units_are_distinct():
    rows = bars()
    del rows[0]['tq']
    rows[1]['tb'] = 0.1
    result = am.candle_taker_delta_proxy(rows)
    assert result['estimated_quote_bars'] == 1 and result['estimated_delta_quote'] == 20
    assert result['measured_bars'] == 6 and result['measured_base_bars'] == 7
    assert result['measured_quote_volume'] == 600


def test_profile_partial_zero_and_overlap():
    rows = bars()
    rows[0].update(qv=0, v=0)
    rows[1]['qv'] = -1
    rows[2]['h'] = float('nan')
    rows[3]['qv'] = 'bad'
    result = am.approximate_volume_profile(rows, cutoff_ms=7999)
    assert result['coverage_status'] == 'partial' and result['excluded_bars'] == 3
    assert result['bar_count'] == 5 and result['total_volume'] == 400
    assert result['val'] <= result['poc'] <= result['vah']
    assert am.approximate_volume_profile(rows + [rows[-1]])['status'] == 'invalid'
    assert am.candle_taker_delta_proxy(rows + [rows[-1]])['status'] == 'unavailable'


@pytest.mark.parametrize('variant, expected', [('qualified', 'ok'), ('receipt', 'insufficient'),
    ('available', 'insufficient'), ('bare', 'insufficient'), ('proof', 'insufficient'), ('observation', 'insufficient')])
def test_both_developing_structure_dispatches(variant, expected):
    levels = {'poc': 100, 'vah': 101, 'val': 99}
    card = dict(symbol='BTCUSDT', start_ms=0, end_ms=8000, status='evaluated',
                source_class='collector_v4_binance_usdm_aggtrade', expected_minutes=1,
                observed_minutes=1, receipt_ms=8001, availability_ms=8001,
                availability_known=True, proof_sha256='a' * 64, profile_prices_display=levels)
    if variant == 'receipt': card['receipt_ms'] = 9100
    if variant == 'available': card['availability_ms'] = 9100
    if variant == 'bare': card = dict(levels, symbol='BTCUSDT')
    if variant == 'proof': card['proof_sha256'] = 'invalid'
    if variant == 'observation': card['end_ms'] = 8100
    artifact = {'rows': [card]}
    store = SimpleNamespace(load=lambda _: artifact)
    evidence = SimpleNamespace(mode='live_closed', get=lambda *_: {'status': 'evaluated', 'rows': bars()}, scope=list)
    c03 = SimpleNamespace(store=store, evidence=evidence, cutoff=7999)
    with patch('c03_research.time.time', return_value=9):
        result = Research.v4_primitives(c03, 'developing_structure', handle='fixture', symbol='BTCUSDT')
    assert result['status'] == 'ok' and result['profile_position']['status'] == expected
    reader = SimpleNamespace(artifact_unqualified=lambda _: {'data': artifact},
                             inspect=lambda _: {'available_ms': 8002, 'observed_ms': 7999, 'eligible': False})
    workspace = SimpleNamespace(permitted_handles={'fixture'}, reader=reader, clock_mode='historical_fixed',
                                snapshot=SimpleNamespace(cutoff=7999, bars=lambda *_: bars()), decision_ms=9000)
    result = C04Workspace.dispatch(workspace, 'live_v4_primitives', {
        'op': 'developing_structure', 'handle_id': 'fixture', 'symbol': 'BTCUSDT', 'recent_bars': 2})
    assert result['status'] == 'ok' and result['profile_position']['status'] == expected


def test_partial_exit_uses_base_quantity_and_unmeasured_exit_remains_available(tmp_path):
    now = 1_798_200_240_000
    app = C05Runtime(tmp_path / 'c05.sqlite')
    plan = _make_wld_short_plan(created_ms=now - 120_000)
    pos = _seed_open_position(app, plan, 100, 100, now - 60_000)
    args = dict(position_id=pos['position_id'], event_id='depth', exit_price=90, ts_ms=now)
    with pytest.raises(C05StateError, match='unresolved'):
        app.shadow.exit_position(**args, fully_covered=False)
    book = {'bids': [[89, 1]], 'asks': [[90, 0.4]]}
    with patch.object(app.tier1, '_get_exit_l2', return_value=book):
        result = app.tier1._execute_market_exit_with_liquidity(
            prec=app.store.get_plan(plan['plan_id']), pos=pos, tk=None, price=100,
            requested_fraction=1, event_id='depth', reason='protective_stop', now_ms=now)['result']
    assert result['exit_qty'] == 0.4 and result['qty_remaining'] == 0.6
    assert result['execution_coverage'] == 'measured_partial'
    restored = C05Runtime(tmp_path / 'c05.sqlite')
    assert restored.shadow.exit_position(**args, fraction=0.4)['status'] == 'duplicate_ignored'
    final = restored.shadow.exit_position(**dict(args, event_id='synthetic'), slippage_model='synthetic_fallback',
                                         liquidity_measured=False, fully_covered=False)
    assert final['status'] == 'closed' and final['execution_coverage'] == 'estimated_unverified_liquidity'


def test_funding_actual_writer_uses_fill_qty_and_exact_storage_precision(tmp_path):
    now = 1_798_200_240_000
    path = tmp_path / 'funding.sqlite'
    app = C05Runtime(path)
    plan = _make_wld_short_plan(created_ms=now - 120_000)
    pos = _seed_open_position(app, plan, 100, 10, now - 60_000)
    added = app.shadow.open_or_fill_position(plan_id=plan['plan_id'], event_id='second', fill_price=100,
        fill_notional_usd=20, target_notional_usd=30, stop_level=pos['stop_level'], is_maker=True, ts_ms=now)
    assert added['position']['qty_remaining'] == 0.3
    app.shadow.exit_position(position_id=pos['position_id'], event_id='partial', exit_price=99,
                             fraction=0.5, ts_ms=now + 20)
    restored = C05Runtime(path)
    def fund(boundary, rate=0.01):
        return restored.shadow.accrue_funding(position_id=pos['position_id'], settlement_ts_ms=now + boundary,
                                             rate_pct=rate, mark_price=100, available_ms=now + 100)
    assert fund(20)['status'] == 'boundary_quantity_unresolved'
    first = fund(10)
    assert (first['boundary_qty'], first['funding_cost_usd']) == (0.3, -0.003)
    assert fund(10)['status'] == 'duplicate_ignored'
    assert fund(30, 0)['settlement_status'] == 'verified_zero_booked'
    with restored.store._tx() as conn:
        conn.execute('UPDATE positions SET qty_remaining=0.151 WHERE position_id=?', (pos['position_id'],))
    assert fund(40)['status'] == 'boundary_quantity_unresolved'


def test_pinned_confirmation_and_separate_censored_population():
    scenario = dict(scenario_id='s1', symbol='BTCUSDT', timeframe='1m', direction='long',
                    entry_region={'low': 99, 'high': 101}, invalidation={'level': 90},
                    confirmation={'condition': 'close_above_reference'},
                    eligibility_evidence={'confirmed': True, 'proof_ref': 'receipt-1'})
    proof = dict(scenario_id='s1', symbol='BTCUSDT', timeframe='1m', proof_ref='receipt-1', confirmed=True,
                 observed_ms=1000, available_ms=1000, valid_until_ms=1999,
                 scenario_sha256=_scenario_identity(scenario))
    def sealed(receipt):
        raw = json.dumps({'schema': 'jackal-calibration-confirmations-v1', 'receipts': {'receipt-1': receipt}}).encode()
        return SealedConfirmationReceipts(raw, sha256(raw).hexdigest())
    data = [dict(open_ms=1000, close_ms=1999, available_ms=1999, o=100, h=101, l=99, c=100),
            dict(open_ms=2000, close_ms=2999, available_ms=2999, o=100, h=120, l=99, c=110)]
    def outcome(spec, receipts):
        return evaluate_scenario_forward(spec, data, decision_ms=1000, horizon_end_ms=2999,
                                         confirmation_receipts=receipts)
    assert outcome(scenario, sealed(proof))['mfe_r'] == 2
    for bad in (dict(proof, symbol='ETHUSDT'), dict(proof, scenario_id='s2'), dict(proof, available_ms=2000),
                dict(proof, valid_until_ms=1500), dict(proof, superseded_ms=1500)):
        assert outcome(scenario, sealed(bad))['mfe_r'] is None
    assert outcome(scenario, None)['mfe_r'] is None
    typed = dict(scenario, conditions={'readiness': [{'type': 'closed_price'}]})
    del typed['confirmation']
    assert outcome(typed, None)['mfe_r'] is None
    assert outcome(typed, sealed(dict(proof, scenario_sha256=_scenario_identity(typed))))['mfe_r'] == 2
    assert outcome(dict(scenario, confirmation={}), sealed(proof))['simulated_fill_ms'] is None
    bare = {k: v for k, v in scenario.items() if k not in ('confirmation', 'eligibility_evidence')}
    report = calibrate_archive([{ 'scenario': bare, 'bars': data, 'decision_ms': 1000, 'horizon_end_ms': h}
                                for h in (2999, 3999)])
    assert report['path_populations']['censored']['gross_excursion_samples'] == 1
    assert report['path_populations']['resolved']['gross_excursion_samples'] == report['mfe_sample_count'] == 1


def test_missing_budget_source_revokes_previously_unrestricted_sample(tmp_path):
    now = 1_798_200_240_000
    research = DailyBandwidthLedger(tmp_path / 'state' / 'bandwidth_ledger.sqlite3')
    research.record_bytes('native', 100, bytes_tx=1, ts_ms=now)
    app = C05Runtime(tmp_path / 'c05' / 'runtime.sqlite', native_client=object(),
                     bandwidth_ledger_path=tmp_path / 'c05' / 'bandwidth_ledger.sqlite3')
    worker = C05WorkerLoop(app, enable_public_network=True, enable_ws=False)
    endpoint = '/fapi/v1/ticker/bookTicker'
    collector = tmp_path / 'collector.sqlite'
    collector.touch()
    app.hub.collector_v4_path = collector
    try:
        worker._refresh_application_checkpoint(now)
        with pytest.raises(RuntimeError, match='unknown'):
            worker._application_budget_admission(endpoint, 'normal')
        now += 30_000
        valid = {'window_ms': DAY_MS, 'checked_ms': now, 'rx_bytes': 10, 'tx_bytes': 2}
        with patch('collector_v4.CollectorV4Reader.bandwidth_summary', return_value=valid):
            worker._refresh_application_checkpoint(now)
        worker._application_budget_admission(endpoint, 'normal', now_ms=now)
        with pytest.raises(RuntimeError, match='application_budget_restricted'):
            worker._application_budget_admission(endpoint, 'normal', now_ms=now + 30_000)
        worker._refresh_application_checkpoint(now + 30_000)
        with pytest.raises(RuntimeError, match='unknown'):
            worker._application_budget_admission(endpoint, 'normal')
        worker._application_budget_admission(endpoint, 'critical')
        summary = unified_resource_summary(ledger_paths=[research.path], now_ms=now)
        assert summary['application_checkpoint_state'] == 'unknown' and summary['remaining_headroom_bytes'] is None
    finally:
        worker.close()


def test_transfer_reservation_uses_rolling_sample_and_simultaneous_protective_capacity(tmp_path):
    now = 1_798_200_240_000
    path = tmp_path / 'partition.sqlite'
    budget = ApplicationTransferBudget(path, soft_bytes=15_000_000, hard_bytes=20_000_000)
    with pytest.raises(RuntimeError, match='transfer_reservation'):
        budget.reserve(20_000_000, now_ms=now, remaining_normal=1_000_000, sampled_ms=now)
    ticket = budget.reserve(900_000, now_ms=now, remaining_normal=1_000_000, sampled_ms=now)
    budget.finish(ticket, 800_000, now_ms=now + 1)
    with pytest.raises(RuntimeError, match='transfer_reservation'):
        budget.reserve(400_000, now_ms=now + 2, remaining_normal=1_000_000, sampled_ms=now)
    barrier = Barrier(2)
    def contend():
        reopened = ApplicationTransferBudget(path, soft_bytes=15_000_000, hard_bytes=20_000_000)
        barrier.wait(timeout=5)
        try:
            reopened.reserve(10_000_000, priority='critical', now_ms=now + 3)
            return 'admitted'
        except RuntimeError:
            return 'restricted'
    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [pool.submit(contend) for _ in range(2)]
        assert sorted(result.result() for result in contenders) == ['admitted', 'restricted']


def test_trace_explicit_bundle_and_missing_joins():
    identity = {'source_run_id': 'run', 'c04_run_id': 'c04', 'state_revision': 1}
    bid = 'c04b-' + sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:24]
    handover = dict(identity, schema='openbot-c05-wp2-handover-v1', bundle_id=bid, bundle_identity=identity,
                    execution_authorized=False, published_ms=300, opportunities=[{'opportunity_id': 'op', 'symbol': 'BTCUSDT'}])
    research = {'run_id': 'run', 'opportunities': [
        {'opportunity_id': 'op', 'research_published_ms': 230, 'publication_ref': 'publication',
         'discovery_available_ms': 100, 'discovery_ref': 'discovery'},
        {'opportunity_id': 'defer', 'disposition': 'defer'}]}
    plans = [{'plan_id': 'plan', 'bundle_id': bid, 'symbol': 'BTCUSDT', 'plan_json': {'opportunity_id': 'op'}},
             {'plan_id': 'unlinked', 'bundle_id': 'older', 'symbol': 'BTCUSDT', 'plan_json': {'opportunity_id': 'op'}}]
    events = [dict(plan_id='plan', event_type=kind, ts_ms=ms, event_id=kind) for kind, ms in
              [('PLAN_ARMED', 350), ('TRIGGER_DETECTED', 360), ('ENTRY_ELIGIBLE', 370), ('SIM_FILL', 375)]]
    decisions = [dict(plan_id='plan', decision_kind='entry_eligibility', evaluation_ms=369, ts_ms=370, evidence_id='decision')]
    trace = build_trace(handover, research, plans, [], events, decisions)
    complete, deferred = trace['opportunities']
    assert trace['unlinked_plan_count'] == 1 and deferred['disposition'] == 'defer'
    assert complete['executions'][0]['intervals'] == dict(discovery_to_research_ms=130, research_to_preparation_ms=70,
        preparation_to_arming_ms=50, trigger_to_decision_ms=9, eligibility_to_fill_ms=5, decision_to_fill_ms=6)


def test_economic_comparison_requires_causal_and_matching_inputs():
    initial = dict(scenario_id='s', symbol='BTCUSDT', direction='long', entry_low=98, entry_high=103,
                   invalidation=90, destination=120, obstacle_refs=['o'], cost_basis='fees_and_slippage',
                   observed_ms=10, available_ms=11, cutoff_ms=12, entry_quote_with_spread=100,
                   price_evidence_ref='p1', cost_evidence_ref='c1', remaining_cost_bps=10)
    later = dict(initial, observed_ms=20, available_ms=21, cutoff_ms=22, entry_quote_with_spread=102,
                 price_evidence_ref='p2', confirmation_ref='confirmed')
    result = _compare_economics(initial, later)
    assert result['change_r'] < 0 and result['confirmation_interval'] == 'confirmed'
    assert _compare_economics(initial, dict(later, available_ms=23)) is None
    assert _compare_economics(initial, dict(later, obstacle_refs=['revised'])) is None
