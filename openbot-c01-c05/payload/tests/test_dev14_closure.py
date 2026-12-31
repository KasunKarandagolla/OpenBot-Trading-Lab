import importlib.util
from pathlib import Path
import time
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))

from c04_tool import _shadow_capacity
from c05_runtime import SharedEvidenceHub
from c05_state_store import C05StateStore, C05StateError
from c05_worker import C05WorkerLoop
from comp01_core import BudgetExhausted


def test_depth_schedule_rotates_distant_watches_and_services_simultaneous_final_closes():
    symbols = ('ALGOUSDT', 'FETUSDT', 'TAOUSDT', 'VVVUSDT')
    stage = {'id': 'confirm', 'when': {'kind': 'price', 'lane': '15m', 'level': 100}}
    records = {symbol: {symbol: {'symbol': symbol, 'state': 'MONITOR_ONLY', 'plan_id': symbol,
                                 'plan': {'symbol': symbol, 'strategy_source': {'entry_sequence': {'stages': [stage]}}}}}
               for symbol in symbols}
    complete = set()
    hub = SimpleNamespace(
        entry_sequence_status=lambda plan, now: {'satisfied': plan['symbol'] in complete, 'awaiting_stage': 'confirm'},
        latest_bar=lambda *args, **kwargs: None, latest_tick=lambda *args: {'last': 90},
    )
    worker = SimpleNamespace(runtime=SimpleNamespace(hub=hub), l2_refresh_interval_s=10,
                             _last_l2_refresh_ms={}, _last_l2_attempt_ms={}, _near_sequence_depth=set())
    schedule = C05WorkerLoop._depth_poll_schedule
    attempts = {symbol: 0 for symbol in symbols}
    for index in range(120):
        now = 1_800_000 + index * 30_000
        if index in (12, 42, 72):
            complete.update(symbols)
        due, _ = schedule(worker, symbols, records, open_symbols=set(), now=now)
        if complete:
            assert {item[2] for item in due if item[0] == 0} == complete
        speculative = False
        for tier, last, symbol in due:
            if tier == 2 and speculative:
                continue
            speculative |= tier == 2
            attempts[symbol] += 1
            worker._last_l2_attempt_ms[symbol] = worker._last_l2_refresh_ms[symbol] = now
        complete.clear()
    assert sum(attempts.values()) < 75
    assert min(attempts.values()) >= 10
    assert max(attempts.values()) - min(attempts.values()) <= 1

    due, _ = schedule(worker, symbols, records, open_symbols={'TAOUSDT'}, now=now + 30_000)
    assert due[0][0] == 0 and due[0][2] == 'TAOUSDT'


def test_rest_budget_denial_is_distinct_from_one_shared_invocation():
    calls = []
    hub = SharedEvidenceHub(native_client=SimpleNamespace(get=lambda *a, **kw: calls.append(a) or {}))
    hub._native_get('/fapi/v1/depth', {'symbol': 'TAOUSDT'})
    def deny(*args, **kwargs):
        raise BudgetExhausted('fixture_budget')
    hub.application_budget_gate = deny
    with pytest.raises(BudgetExhausted):
        hub._native_get('/fapi/v1/depth', {'symbol': 'TAOUSDT'})
    assert len(calls) == 1
    assert [(row['outcome'], row['count']) for row in hub.drain_rest_admissions()] == [
        ('client_returned', 1), ('budget_denied', 1)]
    assert hub.drain_rest_admissions() == []


def test_read_only_capacity_requires_current_worker_and_keeps_historical_clock_separate(tmp_path):
    p = tmp_path / 'c05.db'
    store = C05StateStore(p)
    cfg = {'shadow_capacity_db': str(p), 'clock_mode': 'live_advancing'}
    assert _shadow_capacity(cfg)['status'] == 'unavailable'
    store.set_meta('shadow_capacity_policy', {'pid': 12, 'max_portfolio_risk_usd': 987,
                                              'max_cluster_risk_usd': 99})
    store.set_meta('worker_lifecycle_heartbeat', {'pid': 12, 'status': 'running', 'ts_ms': time.time_ns() // 1_000_000})
    assert _shadow_capacity(cfg)['remaining_portfolio_risk_usd'] == 987
    assert _shadow_capacity({**cfg, 'clock_mode': 'historical_fixed'})['status'] == 'unavailable'
    with pytest.raises(C05StateError):
        C05StateStore(p, read_only=True).set_meta('would_write', True)
    assert store.get_meta('would_write') is None


def test_retrospective_distinguishes_late_receipt_partial_and_verified_zero():
    path = Path(__file__).resolve().parents[1] / 'tools' / 'export_retrospective.py'
    spec = importlib.util.spec_from_file_location('export_retrospective', path)
    exporter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exporter)
    step = exporter.STEP
    row = dict(lane='flow', symbol='TAOUSDT', start_ms=0, end_ms=step, interval_ms=step,
               observed_minutes=5, availability_known=True, available_ms=step+100,
               quality='verified_zero_trade', receipt_sha256='receipt', segment_id='physical',
               multipart_complete=True, boot_id='boot', buy_u=0, sell_u=0, qty_scale=16,
               close='100', high='100', low='100')
    assert not exporter.qualified_slots([row], step)
    assert not exporter.qualified_slots([row, row], step+100)
    slots = exporter.qualified_slots([row], step+100)
    full = exporter.horizon_summary(slots, 'TAOUSDT', start_ms=0, end_ms=step,
                                    observed_through_ms=step+100, reference=None)
    partial = exporter.horizon_summary(slots, 'TAOUSDT', start_ms=0, end_ms=step*2,
                                       observed_through_ms=step+100, reference=None)
    absent = exporter.horizon_summary(slots, 'VVVUSDT', start_ms=0, end_ms=step,
                                      observed_through_ms=step+100, reference=None)
    assert full['window_complete'] and full['flow_status'] == 'qualified_zero'
    assert not partial['window_complete'] and partial['imbalance_base_quantity'] is None
    assert absent['bars_observed'] == 0 and absent['buy_base_quantity'] is None
