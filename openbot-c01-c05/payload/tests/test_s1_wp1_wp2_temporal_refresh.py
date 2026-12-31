"""Session 1 WP1 (C05 Temporal Correctness) & WP2 (Targeted Refresh Lifecycle) regression tests."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

RUNTIME_DIR = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import c04_refresh
import c05_compiler as compiler
import c05_engine as engine
import c05_state_store as store_mod
import c05_worker as worker_mod


class _StubMetricView:
    """Minimal metric view returning deterministic bar payloads for temporal tests."""

    def __init__(self, values: dict[str, dict]):
        self._values = values

    def metric(self, m: dict, t: int):
        return self._values.get(m['id'])


def _sol_fixture():
    """Exact SOLUSDT c05p-6f83e8d661ad60a5db9a6691 live evidence timestamps."""
    created_ms = 1798729673864       # 2026-12-31T15:07:53.864Z
    eval_ms = 1798729688750          # 2026-12-31T15:08:08.750Z (+14.886s after creation)
    sol_bar_close_ms = 1798725599999 # 2026-12-31T13:59:59.999Z (-67.90m before creation, -68.15m before eval)
    btc_bar_close_ms = 1798729199999 # 2026-12-31T14:59:59.999Z (-7.90m before creation)
    metrics = {
        'solusdt_1h_close': {'id': 'solusdt_1h_close', 'capability': 'bar.close', 'symbol': 'SOLUSDT', 'lane': '1h'},
        'btcusdt_15m_close': {'id': 'btcusdt_15m_close', 'capability': 'bar.close', 'symbol': 'BTCUSDT', 'lane': '15m'},
    }
    inv_expr = {
        'kind': 'any',
        'children': [
            {'kind': 'cmp', 'metric': 'solusdt_1h_close', 'op': 'gt', 'value': '62.66'},
            {'kind': 'cmp', 'metric': 'btcusdt_15m_close', 'op': 'gt', 'value': '51000'},
        ],
    }
    return created_ms, eval_ms, sol_bar_close_ms, btc_bar_close_ms, metrics, inv_expr


# ---------------------------------------------------------------------------
# WP1: C05 Temporal Correctness
# ---------------------------------------------------------------------------

def test_wp1_sol_pre_plan_bar_does_not_trigger_forward_invalidation():
    created_ms, eval_ms, sol_close_ms, btc_close_ms, metrics, inv_expr = _sol_fixture()
    view = _StubMetricView({
        'solusdt_1h_close': {'value': '62.72', 'event_ms': sol_close_ms, 'available_ms': sol_close_ms, 'is_closed': True},
        'btcusdt_15m_close': {'value': '50500', 'event_ms': btc_close_ms, 'available_ms': btc_close_ms, 'is_closed': True},
    })
    trace = []
    res = engine.eval_invalidation_expr(inv_expr, metrics, view, eval_ms, activation_ms=created_ms, trace=trace)
    assert res is None
    statuses = {entry['symbol']: entry['temporal_status'] for entry in trace}
    assert statuses['SOLUSDT'] == 'pre_activation'
    assert statuses['BTCUSDT'] == 'pre_activation'
    assert all(entry['eligible'] is False for entry in trace)


def test_wp1_distinguishes_historical_qualification_and_initial_assessment():
    created_ms, eval_ms, sol_close_ms, btc_close_ms, metrics, inv_expr = _sol_fixture()
    view = _StubMetricView({
        'solusdt_1h_close': {'value': '62.72', 'event_ms': sol_close_ms, 'available_ms': sol_close_ms, 'is_closed': True},
        'btcusdt_15m_close': {'value': '50500', 'event_ms': btc_close_ms, 'available_ms': btc_close_ms, 'is_closed': True},
    })
    assert engine.eval_expr(inv_expr, metrics, view, eval_ms, temporal_mode='historical_qualification', activation_ms=created_ms) is True
    assert engine.eval_invalidation_expr(inv_expr, metrics, view, eval_ms, activation_ms=created_ms, initial_assessment=True) is True


def test_wp1_post_activation_close_triggers_forward_invalidation():
    created_ms, _, sol_close_ms, _, metrics, inv_expr = _sol_fixture()
    # Next 1h close strictly after plan creation
    post_sol_close_ms = 1798732799999  # 2026-12-31T15:59:59.999Z
    post_btc_close_ms = 1798732799999
    eval_ms = post_sol_close_ms + 5_000
    view = _StubMetricView({
        'solusdt_1h_close': {'value': '62.72', 'event_ms': post_sol_close_ms, 'available_ms': post_sol_close_ms + 500, 'is_closed': True},
        'btcusdt_15m_close': {'value': '50500', 'event_ms': post_btc_close_ms, 'available_ms': post_btc_close_ms + 500, 'is_closed': True},
    })
    trace = []
    assert engine.eval_invalidation_expr(inv_expr, metrics, view, eval_ms, activation_ms=created_ms, trace=trace) is True
    assert all(e['temporal_status'] == 'eligible' for e in trace)
    assert sol_close_ms < created_ms < post_sol_close_ms


def test_wp1_post_activation_branch_wins_in_any_over_pre_activation_branch():
    created_ms, _, sol_close_ms, _, metrics, inv_expr = _sol_fixture()
    post_btc_close_ms = 1798730099999  # 2026-12-31T15:14:59.999Z (> created_ms)
    eval_ms = post_btc_close_ms + 2_000
    view = _StubMetricView({
        'solusdt_1h_close': {'value': '62.72', 'event_ms': sol_close_ms, 'available_ms': sol_close_ms, 'is_closed': True},
        'btcusdt_15m_close': {'value': '51250', 'event_ms': post_btc_close_ms, 'available_ms': post_btc_close_ms + 500, 'is_closed': True},
    })
    # Kleene any(UNKNOWN, TRUE) == TRUE
    assert engine.eval_invalidation_expr(inv_expr, metrics, view, eval_ms, activation_ms=created_ms) is True


def test_wp1_incomplete_future_skew_stale_and_boundary_bars():
    created_ms = 1_000_000
    eval_ms = 3_600_000 * 2
    lane_ms = 3_600_000

    # Incomplete flag
    r = engine.classify_bar_evidence(eval_ms - 1, eval_ms - 1, eval_ms, activation_ms=created_ms, is_closed=False, lane_step_ms=lane_ms)
    assert not r['eligible'] and r['status'] == 'incomplete_bar'

    # Event timestamp beyond due closed bar (open/in-progress bar)
    r = engine.classify_bar_evidence(eval_ms + 10_000, eval_ms + 10_000, eval_ms, activation_ms=created_ms, is_closed=True, lane_step_ms=lane_ms)
    assert not r['eligible'] and r['status'] == 'incomplete_bar'

    # Availability before event
    r = engine.classify_bar_evidence(3_599_999, 3_599_990, eval_ms, activation_ms=created_ms, is_closed=True, lane_step_ms=lane_ms)
    assert not r['eligible'] and r['status'] == 'availability_before_event'

    # Clock skew future beyond tolerance vs within tolerance
    r_bad = engine.classify_bar_evidence(eval_ms + 5_000, eval_ms + 5_000, eval_ms, activation_ms=created_ms, is_closed=True, clock_skew_tolerance_ms=1_000)
    assert not r_bad['eligible'] and r_bad['status'] == 'clock_skew_future'
    r_ok = engine.classify_bar_evidence(eval_ms + 500, eval_ms + 500, eval_ms, activation_ms=created_ms, is_closed=True, clock_skew_tolerance_ms=1_000)
    assert r_ok['eligible'] and r_ok['status'] == 'eligible'

    # Exact activation boundary is pre_activation (must close strictly after activation)
    r_eq = engine.classify_bar_evidence(3_599_999, 3_599_999, eval_ms, activation_ms=3_599_999, is_closed=True, lane_step_ms=lane_ms)
    assert not r_eq['eligible'] and r_eq['status'] == 'pre_activation'

    # Stale bar
    r_stale = engine.classify_bar_evidence(3_599_999, 3_599_999, eval_ms + 10_000, activation_ms=created_ms, is_closed=True, lane_step_ms=lane_ms, max_age_ms=1_000)
    assert not r_stale['eligible'] and r_stale['status'] == 'stale_bar'

    # Invalid temporal mode rejected explicitly
    with pytest.raises(ValueError):
        engine.classify_bar_evidence(3_599_999, 3_599_999, eval_ms, temporal_mode='unknown_mode')


def test_wp1_revision_advances_activation_boundary_and_backward_compat():
    _, _, _, _, metrics, inv_expr = _sol_fixture()
    rev1_activation = 1_798_720_000_000
    bar_between = 1_798_725_599_999
    rev2_activation = 1_798_729_673_864
    eval_ms = 1_798_730_000_000
    view = _StubMetricView({
        'solusdt_1h_close': {'value': '62.72', 'event_ms': bar_between, 'available_ms': bar_between, 'is_closed': True},
        'btcusdt_15m_close': {'value': '50500', 'event_ms': bar_between, 'available_ms': bar_between, 'is_closed': True},
    })
    # Eligible for rev 1, suppressed as pre_activation for rev 2
    assert engine.eval_invalidation_expr(inv_expr, metrics, view, eval_ms, activation_ms=rev1_activation) is True
    assert engine.eval_invalidation_expr(inv_expr, metrics, view, eval_ms, activation_ms=rev2_activation) is None
    # Backward compat: omitting temporal_mode preserves legacy behavior
    assert engine.eval_expr(inv_expr, metrics, view, eval_ms) is True


# ---------------------------------------------------------------------------
# WP2: Targeted Refresh Lifecycle
# ---------------------------------------------------------------------------

def _seed_monitor_only_plan(store: store_mod.C05StateStore, *, plan_id: str, symbol: str, reassess_ms: int, entry_expiry_ms: int, created_ms: int):
    plan_json = {
        'plan_id': plan_id,
        'symbol': symbol,
        'direction': 'long',
        'disposition': 'monitor_only',
        'execution_authorized': False,
        'clocks': {
            'reassessment_deadline_ts': reassess_ms,
            'entry_expiry_ts': entry_expiry_ms,
        },
        'stops_and_targets': {},
        'metrics': [],
    }
    with store._tx() as conn:
        conn.execute(
            """
            INSERT INTO plans (
                plan_id, bundle_id, parent_plan_id, exposure_lineage_id, plan_revision,
                symbol, direction, cluster_id, conflict_group, state, profile_tier,
                thesis_change_reason, owner_authorized_risk_usd, regime_revision_seen,
                cluster_revision_seen, plan_json, dependency_json, decision_ledger_json,
                created_ms, updated_ms
            ) VALUES (?, 'b-test', NULL, ?, 1, ?, 'long', NULL, NULL, 'MONITOR_ONLY', 'sentinel',
                      NULL, 0.0, 1, 0, ?, '{}', '[]', ?, ?)
            """,
            (plan_id, plan_id, symbol, json.dumps(plan_json), created_ms, created_ms),
        )


def test_wp2_c04_refresh_deadline_feasibility_and_terminal_suppression():
    reassess_ms = 1798723800000      # 2026-12-31T13:30:00Z
    entry_expiry_ms = 1798743600000  # 2026-12-31T19:00:00Z
    # Attempt 1 exact timestamp: 28.77m past reassessment_deadline_ts
    late_now = 1798725526119
    r_late = c04_refresh.request_targeted_c04_refresh(
        plan_id='c05p-a1aab4081b175c9ce845713a',
        symbol='HYPEUSDT',
        plan_state='MONITOR_ONLY',
        has_executable_scenario=False,
        reason='monitor_only_promotion_review',
        now_ms=late_now,
        reassessment_deadline_ms=reassess_ms,
        entry_expiry_ms=entry_expiry_ms,
    )
    assert r_late['accepted'] is False
    assert r_late['reason'] == 'reassessment_deadline_expired_before_enqueue'
    assert r_late['execution_authorized'] is False

    # Latency-infeasible before deadline
    r_infeas = c04_refresh.request_targeted_c04_refresh(
        plan_id='c05p-hype',
        symbol='HYPEUSDT',
        plan_state='MONITOR_ONLY',
        has_executable_scenario=False,
        reason='monitor_only_promotion_review',
        now_ms=reassess_ms - 30_000,
        reassessment_deadline_ms=reassess_ms,
        entry_expiry_ms=entry_expiry_ms,
        estimated_latency_ms=60_000,
    )
    assert r_infeas['accepted'] is False
    assert r_infeas['reason'] == 'deadline_infeasible_for_latency'

    # On-time request caps expires_ms at opportunity deadline (no blanket extension!)
    r_ok = c04_refresh.request_targeted_c04_refresh(
        plan_id='c05p-hype',
        symbol='HYPEUSDT',
        plan_state='MONITOR_ONLY',
        has_executable_scenario=False,
        reason='monitor_only_promotion_review',
        now_ms=reassess_ms - 600_000,
        ttl_ms=3_600_000,
        reassessment_deadline_ms=reassess_ms,
        entry_expiry_ms=entry_expiry_ms,
        estimated_latency_ms=60_000,
    )
    assert r_ok['accepted'] is True
    assert r_ok['expires_ms'] == reassess_ms
    assert r_ok['execution_authorized'] is False

    # Terminal suppression blocks repeat after terminal outcome
    r_sup = c04_refresh.request_targeted_c04_refresh(
        plan_id='c05p-hype',
        symbol='HYPEUSDT',
        plan_state='MONITOR_ONLY',
        has_executable_scenario=False,
        reason='monitor_only_promotion_review',
        now_ms=reassess_ms - 600_000,
        reassessment_deadline_ms=reassess_ms,
        last_outcome='rejected:reassessment_deadline_expired_during_refresh',
    )
    assert r_sup['accepted'] is False
    assert r_sup['reason'] == 'terminal_refresh_suppressed'


def test_wp2_hype_replay_suppresses_all_three_expired_requests_and_persists_across_restart(tmp_path):
    db_path = tmp_path / 'c05_wp2.sqlite'
    reassess_ms = 1798723800000      # 2026-12-31T13:30:00Z
    entry_expiry_ms = 1798743600000  # 2026-12-31T19:00:00Z
    created_ms = 1798712822525       # 2026-12-31T10:27:02.525Z
    pid = 'c05p-a1aab4081b175c9ce845713a'
    attempt_times = [1798725526119, 1798726466417, 1798727389708]

    st = store_mod.C05StateStore(db_path)
    _seed_monitor_only_plan(st, plan_id=pid, symbol='HYPEUSDT', reassess_ms=reassess_ms, entry_expiry_ms=entry_expiry_ms, created_ms=created_ms)

    # First attempt rejected before enqueue due to passed reassessment_deadline_ts
    r1 = st.enqueue_targeted_c04_refresh(pid, symbol='HYPEUSDT', plan_revision=1, reason='monitor_only_promotion_review', packet={}, now_ms=attempt_times[0])
    assert r1['accepted'] is False and r1['enqueued'] is False and r1['suppressed'] is True
    assert r1['reason'] == 'reassessment_deadline_expired_before_enqueue'

    # Reopen store (simulate restart) -> attempts 2 & 3 suppressed immediately
    st2 = store_mod.C05StateStore(db_path)
    for ts in attempt_times[1:]:
        rn = st2.enqueue_targeted_c04_refresh(pid, symbol='HYPEUSDT', plan_revision=1, reason='monitor_only_promotion_review', packet={}, now_ms=ts)
        assert rn['accepted'] is False and rn['enqueued'] is False and rn['suppressed'] is True
        assert rn['reason'] == 'terminal_refresh_suppressed'

    # Zero durable host_requests created!
    assert st2.list_host_requests() == []


def test_wp2_enqueue_caps_deadline_dedups_and_worker_skips_expired_before_inference(tmp_path):
    db_path = tmp_path / 'c05_wp2_worker.sqlite'
    created_ms = 1_798_720_000_000
    reassess_ms = created_ms + 300_000   # +5m
    entry_expiry_ms = created_ms + 3_600_000
    pid = 'c05p-hype-ontime'

    st = store_mod.C05StateStore(db_path)
    _seed_monitor_only_plan(st, plan_id=pid, symbol='HYPEUSDT', reassess_ms=reassess_ms, entry_expiry_ms=entry_expiry_ms, created_ms=created_ms)

    # On-time enqueue caps deadline_ms at reassessment_deadline_ts (NOT +60m)
    enq = st.enqueue_targeted_c04_refresh(pid, symbol='HYPEUSDT', plan_revision=1, reason='monitor_only_promotion_review', packet={}, now_ms=created_ms + 10_000, ttl_ms=3_600_000, estimated_latency_ms=30_000)
    assert enq['accepted'] is True and enq['enqueued'] is True
    assert enq['expires_ms'] == reassess_ms

    # Duplicate in-flight rejected cleanly
    dup = st.enqueue_targeted_c04_refresh(pid, symbol='HYPEUSDT', plan_revision=1, reason='monitor_only_promotion_review', packet={}, now_ms=created_ms + 15_000)
    assert dup['accepted'] is False and dup.get('duplicate') is True

    # Build minimal worker stub and run dispatch at reassess_ms + 1s (expired before dispatch)
    class _RuntimeStub:
        def __init__(self, store):
            self.store = store

    w = object.__new__(worker_mod.C05WorkerLoop)
    w.runtime = _RuntimeStub(st)
    w.agent_id = 'test-worker'
    called = []

    def _runner(_pkt):
        called.append(True)
        return {'status': 'ok'}

    # Give request a wider deadline_ms manually so we specifically exercise plan-clock pre-dispatch guard
    with st._tx() as conn:
        conn.execute("UPDATE host_requests SET deadline_ms=?", (reassess_ms + 60_000,))

    out = w.process_targeted_c04_refreshes(_runner, now_ms=reassess_ms + 1_000)
    assert called == []
    assert len(out) == 1 and out[0]['status'] == 'rejected'
    assert out[0]['reason'] == 'reassessment_deadline_expired_before_dispatch'

    # Subsequent enqueue is terminally suppressed
    after = st.enqueue_targeted_c04_refresh(pid, symbol='HYPEUSDT', plan_revision=1, reason='monitor_only_promotion_review', packet={}, now_ms=reassess_ms + 2_000)
    assert after['accepted'] is False and after['reason'] == 'terminal_refresh_suppressed'


def test_wp2_risk_caps_preserved():
    assert compiler.DEFAULT_MAX_PORTFOLIO_RISK_USD == 1000.0
    assert compiler.DEFAULT_MAX_CLUSTER_RISK_USD == 500.0
