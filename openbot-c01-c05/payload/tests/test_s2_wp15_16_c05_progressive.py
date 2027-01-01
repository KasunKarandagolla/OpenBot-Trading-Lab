"""Session 2 WP15 (Adaptive Execution), WP16 (Progressive Publication), and F2 regression tests."""
from __future__ import annotations

import concurrent.futures
import json
import sys
from pathlib import Path

import pytest

RUNTIME_DIR = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import c04_orchestrator as orch
import c04_refresh
import c05_compiler as compiler
import c05_runtime as rt_mod
import c05_state_store as store_mod


def _make_plan(
    plan_id: str,
    symbol: str = 'SOLUSDT',
    *,
    disposition: str = 'prepare',
    risk_usd: float = 400.0,
    cluster_id: str = 'alt_l1',
    conflict_group: str | None = None,
    plan_revision: int = 1,
    entry_expiry_ts: int | None = None,
    reassessment_deadline_ts: int | None = None,
    execution_authorized: bool = False,
) -> dict:
    clocks = {}
    if entry_expiry_ts is not None:
        clocks['entry_expiry_ts'] = entry_expiry_ts
    if reassessment_deadline_ts is not None:
        clocks['reassessment_deadline_ts'] = reassessment_deadline_ts
    return {
        'plan_id': plan_id,
        'exposure_lineage_id': plan_id,
        'plan_revision': plan_revision,
        'symbol': symbol,
        'direction': 'long',
        'disposition': disposition,
        'cluster_id': cluster_id,
        'cluster_ids': [cluster_id] if cluster_id else [],
        'conflict_group': conflict_group,
        'execution_authorized': execution_authorized,
        'sizing_and_costs': {'max_dollar_risk_usd': risk_usd},
        'clocks': clocks,
        'wake_triggers': {'adaptive_cooldown_ms': 60_000, 'material_change_bps': 40.0},
        'market_dependency_profile': {'symbols': [symbol, 'BTCUSDT']},
    }


# ---------------------------------------------------------------------------
# F2: Single-source canonical TERMINAL_REFRESH_OUTCOME_TOKENS
# ---------------------------------------------------------------------------

def test_f2_single_source_terminal_refresh_tokens():
    assert store_mod.TERMINAL_REFRESH_OUTCOME_TOKENS is c04_refresh.TERMINAL_REFRESH_OUTCOME_TOKENS
    assert store_mod.is_terminal_refresh_outcome is c04_refresh.is_terminal_refresh_outcome
    for tok in c04_refresh.TERMINAL_REFRESH_OUTCOME_TOKENS:
        assert store_mod.is_terminal_refresh_outcome(f'rejected:{tok}') is True
    assert store_mod.is_terminal_refresh_outcome('expired') is True
    assert store_mod.is_terminal_refresh_outcome('updated_shadow_plan') is False
    assert store_mod.is_terminal_refresh_outcome(None) is False


# ---------------------------------------------------------------------------
# WP15: Adaptive Execution Intelligence
# ---------------------------------------------------------------------------

def _qualified_events(events):
    return [
        {
            'symbol': 'BTCUSDT' if event['category'] == 'btc_macro_shock' else 'SOLUSDT',
            'qualified': True,
            'available_ms': event['event_ms'],
            **event,
        }
        for event in events
    ]


def test_wp15_trigger_storm_coalescing_and_dedup():
    now_ms = 1_800_000_000_000
    act_ms = now_ms - 120_000
    prec = {'plan_id': 'c05p-storm', 'symbol': 'SOLUSDT', 'plan_revision': 1, 'state': 'ARMED', 'plan': _make_plan('c05p-storm')}
    events = [
        {'event_id': 'e1', 'category': 'price', 'event_ms': now_ms - 10_000, 'delta_bps': 55.0, 'summary': 'breakout push 1'},
        {'event_id': 'e1', 'category': 'price', 'event_ms': now_ms - 10_000, 'delta_bps': 55.0, 'summary': 'dup push 1'},
        {'event_id': 'e2', 'category': 'flow', 'event_ms': now_ms - 5_000, 'value': 2.5, 'summary': 'cvd burst'},
        {'event_id': 'e3', 'category': 'profile', 'event_ms': now_ms - 3_000, 'value': 1.8, 'summary': 'poc shift'},
        {'event_id': 'e4', 'category': 'positioning', 'event_ms': now_ms - 2_000, 'value': 3.2, 'summary': 'oi expansion'},
    ]
    res = rt_mod.evaluate_adaptive_wake_triggers(prec, _qualified_events(events), now_ms=now_ms, activation_ms=act_ms, seen_event_ids=set())
    assert res['wake'] is True
    assert res['coalesced_count'] == 4
    assert res['deduped_count'] == 1
    assert set(res['reasons']) == {
        'material_price_move',
        'material_flow_shift',
        'material_profile_shift',
        'material_positioning_shift',
    }
    assert res['full_c04_redo_requested'] is False
    assert res['execution_authorized'] is False
    pkg = res['wake_package']
    assert pkg['no_full_c04_redo'] is True
    assert pkg['qualified_event_count'] == 4
    assert pkg['duplicate_events_dropped'] == 0  # already deduped before packaging


def test_wp15_stale_delayed_out_of_order_and_pre_activation_dropped():
    now_ms = 1_800_000_000_000
    act_ms = now_ms - 60_000
    prec = {'plan_id': 'c05p-ooo', 'symbol': 'SOLUSDT', 'plan_revision': 1, 'state': 'ARMED', 'plan': _make_plan('c05p-ooo')}
    events = [
        # Pre-activation bar
        {'event_id': 'pre', 'category': 'price', 'event_ms': act_ms - 1_000, 'delta_bps': 120.0},
        # Stale beyond max_age_ms
        {'event_id': 'stale', 'category': 'price', 'event_ms': now_ms - 600_000, 'delta_bps': 120.0},
        # Incomplete / unqualified
        {'event_id': 'unq', 'category': 'price', 'event_ms': now_ms - 5_000, 'delta_bps': 120.0, 'is_closed': False},
        # Out-of-order delayed event (older than last_event_ms)
        {'event_id': 'ooo', 'category': 'price', 'event_ms': now_ms - 30_000, 'delta_bps': 120.0},
        # Future clock skew beyond 5s
        {'event_id': 'fut', 'category': 'price', 'event_ms': now_ms + 20_000, 'delta_bps': 120.0},
    ]
    res = rt_mod.evaluate_adaptive_wake_triggers(
        prec, _qualified_events(events), now_ms=now_ms, activation_ms=act_ms,
        last_event_ms=now_ms - 20_000, seen_event_ids=set(),
    )
    assert res['wake'] is False
    assert res['reason'] == 'no_qualified_material_trigger'
    assert res['dropped_count'] == 5


def test_wp15_btc_macro_shock_priority_and_budget_reserve():
    now_ms = 1_800_000_000_000
    act_ms = now_ms - 60_000
    prec = {'plan_id': 'c05p-btc', 'symbol': 'SOLUSDT', 'plan_revision': 1, 'state': 'ARMED', 'plan': _make_plan('c05p-btc')}
    # Only P0 reserve left (15% < 20%)
    budget = {'used_usd': 8.5, 'max_usd_24h': 10.0}

    # Routine P2 trigger deferred to protect P0 reserve
    r_routine = rt_mod.evaluate_adaptive_wake_triggers(
        prec,
        _qualified_events([{'event_id': 'p1', 'category': 'price', 'event_ms': now_ms - 5_000, 'delta_bps': 60.0}]),
        now_ms=now_ms, activation_ms=act_ms, seen_event_ids=set(), budget_summary=budget, p0_reserve_fraction=0.20,
    )
    assert r_routine['wake'] is False and r_routine['deferred'] is True and r_routine['reason'] == 'reserved_for_p0'

    # BTC macro shock elevates to P1 and is NOT suppressed by P0-only routine guard
    r_shock = rt_mod.evaluate_adaptive_wake_triggers(
        prec,
        _qualified_events([{'event_id': 's1', 'category': 'btc_macro_shock', 'event_ms': now_ms - 3_000, 'delta_bps': -250.0, 'summary': 'BTC dump'}]),
        now_ms=now_ms, activation_ms=act_ms, seen_event_ids=set(), budget_summary=budget, p0_reserve_fraction=0.20,
    )
    assert r_shock['wake'] is True and r_shock['priority'] == 'P1' and 'btc_macro_shock' in r_shock['reasons']

    # Budget completely exhausted defers cleanly
    r_ex = rt_mod.evaluate_adaptive_wake_triggers(
        prec,
        _qualified_events([{'event_id': 's2', 'category': 'btc_macro_shock', 'event_ms': now_ms - 2_000, 'delta_bps': -300.0}]),
        now_ms=now_ms, activation_ms=act_ms, seen_event_ids=set(), budget_summary={'used_usd': 10.0, 'max_usd_24h': 10.0},
    )
    assert r_ex['wake'] is False and r_ex['deferred'] is True and r_ex['reason'] == 'budget_exhausted'


def test_wp15_admission_requires_causal_symbol_specific_events_and_dedup_state():
    now = 1_800_000_000_000
    rec = {'plan_id': 'p', 'state': 'ARMED', 'plan': _make_plan('p')}
    event, = _qualified_events([
        {'event_id': 'flow', 'category': 'flow', 'event_ms': now - 1_000, 'value': 2.5},
    ])
    invalid = [
        (dict(event, symbol='ETHUSDT'), 'symbol_mismatch'),
        (dict(event, category='btc_macro_shock', delta_bps=500), 'symbol_mismatch'),
        (dict(event, event_ms=now + 1, available_ms=now + 1), 'clock_skew_future'),
        (dict(event, available_ms=now + 1), 'clock_skew_future'),
        (dict(event, available_ms=None), 'missing_timestamp'),
        (dict(event, qualified=None), 'unqualified_or_incomplete'),
        (dict(event, event_id=None), 'missing_event_identity'),
    ]
    decision = rt_mod.evaluate_adaptive_wake_triggers
    for row, reason in invalid:
        rejected = decision(rec, [row], now_ms=now, seen_event_ids=set())
        assert not rejected['wake']
        assert rejected['dropped'][0]['reason'] == reason

    assert decision(rec, [event], now_ms=now)['reason'] == 'deduplication_state_missing'
    fresh = decision(rec, [event], now_ms=now, seen_event_ids=set())
    assert fresh['wake'] and fresh['material_event_ids'] == ['flow']
    replay = decision(rec, [event], now_ms=now + 60_000, seen_event_ids=set(fresh['material_event_ids']))
    assert not replay['wake'] and replay['deduped_count'] == 1


def test_authored_positioning_requires_contiguous_provenanced_quantity_history():
    now = 1_800_000_000_000
    sym = 'SOLUSDT'
    hub = rt_mod.SharedEvidenceHub()
    plan = _make_plan('p')
    plan['metrics'] = [{
        'id': 'oi', 'capability': 'snapshot.oi_change_pct', 'symbol': sym, 'lane': '5m',
        'params': {'lookback_bars': 1}, 'max_age_ms': 60_000,
    }]
    plan['wake_triggers']['trigger_expr'] = {'kind': 'cmp', 'metric': 'oi', 'op': 'lt', 'value': '-4'}
    rec = {'plan_id': 'p', 'plan_revision': 1, 'state': 'ARMED', 'symbol': sym,
           'created_ms': now - 30_000, 'plan': plan}
    lineage = {'source': 'binance_open_interest_history', 'symbol': sym}
    hub.ingest_oi_period(sym, '5m', timestamp_ms=now - 301_000, sum_open_interest=100, available_ms=now - 300_000)
    hub.ingest_oi_period(sym, '5m', timestamp_ms=now - 1000, sum_open_interest=95, available_ms=now, source_lineage=lineage)
    decision = rt_mod.authored_adaptive_wake(rec, hub, now_ms=now)
    assert decision['reason'] == 'positioning_evidence_unqualified'
    hub.ingest_oi_period(sym, '5m', timestamp_ms=now - 301_000, sum_open_interest=100,
                         available_ms=now - 300_000, source_lineage=lineage)
    decision = rt_mod.authored_adaptive_wake(rec, hub, now_ms=now)
    assert decision['wake']
    witness, = decision['wake_package']['evidence_by_category']['positioning']
    assert witness['value'] == '-5.0' and witness['unit'] == 'pct'
    assert witness['base_event_ms'] == now - 301_000


def test_wp15_post_refresh_revalidation_and_terminal_suppression():
    now_ms = 1_800_000_000_000
    plan = _make_plan('c05p-reval', entry_expiry_ts=now_ms + 60_000, reassessment_deadline_ts=now_ms + 30_000)

    # Valid case
    ok = rt_mod.revalidate_adaptive_candidate(plan, now_ms=now_ms, current_price=100.2, reference_price=100.0, max_slippage_bps=50.0)
    assert ok['valid'] is True and ok['mutated'] is False and ok['execution_authorized'] is False

    # Slippage exceeded
    slip = rt_mod.revalidate_adaptive_candidate(plan, now_ms=now_ms, current_price=101.0, reference_price=100.0, max_slippage_bps=50.0)
    assert slip['valid'] is False and slip['reason'] == 'slippage_exceeded' and slip['mutated'] is False

    # Expired
    exp = rt_mod.revalidate_adaptive_candidate(plan, now_ms=now_ms + 61_000)
    assert exp['valid'] is False and exp['reason'] == 'plan_expired' and exp['mutated'] is False

    # Degraded network / stale evidence
    deg = rt_mod.revalidate_adaptive_candidate(plan, now_ms=now_ms, evidence_fresh=False)
    assert deg['valid'] is False and deg['reason'] == 'stale_evidence' and deg['mutated'] is False

    # Terminal plan never wakes
    term_prec = {'plan_id': 'c05p-reval', 'symbol': 'SOLUSDT', 'state': 'INVALIDATED', 'plan': plan}
    w = rt_mod.evaluate_adaptive_wake_triggers(
        term_prec,
        [{'event_id': 'x', 'category': 'btc_macro_shock', 'event_ms': now_ms - 1_000, 'delta_bps': 500.0}],
        now_ms=now_ms,
    )
    assert w['wake'] is False and w['reason'] == 'terminal_state_suppressed'


# ---------------------------------------------------------------------------
# WP16: Bounded Backward-Compatible Progressive Candidate Publication
# ---------------------------------------------------------------------------

def test_wp16_concurrent_cap_contention_never_overshoots_portfolio_or_cluster(tmp_path):
    db_path = tmp_path / 'wp16_caps.sqlite'
    st = store_mod.C05StateStore(db_path)
    run_id = 'prun-cap-race'
    st.open_progressive_run(run_id, bundle_id='b-cap-race', expected_candidates=6)

    # 6 simultaneous actionable candidates, $300 each ($1,800 total demand):
    # - 4 in cluster 'alt_l1' ($1,200 demand, cap $500 -> at most 1 fits!)
    # - 2 in cluster 'btc_maj' ($600 demand, cap $500 -> at most 1 fits!)
    # Total active reserved risk must NEVER exceed $1,000 portfolio or $500 per cluster.
    specs = [
        ('c1', 'p-sol-1', 'SOLUSDT', 'alt_l1', 300.0),
        ('c2', 'p-avax-1', 'AVAXUSDT', 'alt_l1', 300.0),
        ('c3', 'p-sui-1', 'SUIUSDT', 'alt_l1', 300.0),
        ('c4', 'p-near-1', 'NEARUSDT', 'alt_l1', 300.0),
        ('c5', 'p-btc-1', 'BTCUSDT', 'btc_maj', 300.0),
        ('c6', 'p-eth-1', 'ETHUSDT', 'btc_maj', 300.0),
    ]

    def _publish_one(spec):
        cid, pid, sym, cl, risk = spec
        worker_store = store_mod.C05StateStore(db_path)
        return worker_store.publish_progressive_candidate(
            run_id=run_id,
            bundle_id='b-cap-race',
            candidate_id=cid,
            plan=_make_plan(pid, sym, disposition='prepare', risk_usd=risk, cluster_id=cl),
            max_portfolio_risk_usd=compiler.DEFAULT_MAX_PORTFOLIO_RISK_USD,
            max_cluster_risk_usd=compiler.DEFAULT_MAX_CLUSTER_RISK_USD,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_publish_one, specs))

    assert len(results) == 6
    assert all(r['plan_available'] is True for r in results)
    reserved = [r for r in results if r['risk_reserved']]
    blocked = [r for r in results if not r['risk_reserved']]
    assert len(reserved) == 2
    assert len(blocked) == 4
    assert all(r['risk_reservation_reason'] == 'cluster_risk_cap_exceeded' for r in blocked)
    assert all(r['actionable'] is False for r in blocked)

    with st._ro() as conn:
        tot = float(conn.execute("SELECT COALESCE(SUM(reserved_risk_usd),0.0) FROM portfolio_reservations WHERE status='ACTIVE'").fetchone()[0])
        by_cl = dict(conn.execute("SELECT cluster_id, SUM(reserved_risk_usd) FROM portfolio_reservations WHERE status='ACTIVE' GROUP BY cluster_id").fetchall())
    assert tot <= 1000.0 + 1e-6
    assert all(v <= 500.0 + 1e-6 for v in by_cl.values())

    # Restart verification
    st_after = store_mod.C05StateStore(db_path)
    fin = st_after.finalize_progressive_run(run_id, status='completed')
    assert fin['status'] == 'completed' and fin['published_count'] == 6


def test_wp16_idempotency_supersession_cas_and_monitor_only_not_actionable(tmp_path):
    db_path = tmp_path / 'wp16_idemp.sqlite'
    st = store_mod.C05StateStore(db_path)
    run_id = 'prun-idemp'

    # 1. MONITOR_ONLY is available but NEVER actionable or risk-reserved
    m_res = orch.publish_progressive_candidate_from_orchestrator(
        st,
        run_id=run_id,
        bundle_id='b-idemp',
        candidate_id='cm',
        plan=_make_plan('p-mon', 'HYPEUSDT', disposition='monitor_only', risk_usd=250.0, cluster_id='alt_l1'),
    )
    assert m_res['plan_available'] is True
    assert m_res['risk_reserved'] is False
    assert m_res['actionable'] is False
    assert m_res['risk_reservation_reason'] == 'not_actionable_state'

    # 2. Publish r1 actionable
    p1 = _make_plan('p-sol', 'SOLUSDT', disposition='prepare', risk_usd=200.0, cluster_id='alt_l1', plan_revision=1)
    r1 = st.publish_progressive_candidate(run_id=run_id, bundle_id='b-idemp', candidate_id='cs', plan=p1, plan_revision=1)
    assert r1['accepted'] is True and r1['actionable'] is True and r1['duplicate'] is False

    # 3. Exact duplicate (run_id, candidate_id, plan_revision) is idempotent
    r1_dup = st.publish_progressive_candidate(run_id=run_id, bundle_id='b-idemp', candidate_id='cs', plan=p1, plan_revision=1)
    assert r1_dup['duplicate'] is True and r1_dup['plan_revision'] == 1

    # 4. Upgrade to r2 with CAS succeeds and supersedes r1
    p2 = _make_plan('p-sol', 'SOLUSDT', disposition='prepare', risk_usd=250.0, cluster_id='alt_l1', plan_revision=2)
    r2 = st.publish_progressive_candidate(
        run_id=run_id, bundle_id='b-idemp', candidate_id='cs', plan=p2, plan_revision=2, expected_plan_revision=1,
    )
    assert r2['accepted'] is True and r2['plan_revision'] == 2

    # 5. Stale revision r1 arriving on a different candidate_id is fenced
    r_stale = st.publish_progressive_candidate(
        run_id=run_id, bundle_id='b-idemp', candidate_id='cs-late', plan=p1, plan_revision=1,
    )
    assert r_stale['accepted'] is False and r_stale['status'] == 'superseded' and r_stale['reason'] == 'stale_revision_fenced'

    # 6. Wrong CAS expected_plan_revision is rejected
    p3 = _make_plan('p-sol', 'SOLUSDT', disposition='prepare', risk_usd=250.0, cluster_id='alt_l1', plan_revision=3)
    r_cas = st.publish_progressive_candidate(
        run_id=run_id, bundle_id='b-idemp', candidate_id='cs-cas', plan=p3, plan_revision=3, expected_plan_revision=1,
    )
    assert r_cas['accepted'] is False and r_cas['reason'] == 'cas_revision_mismatch'

    # Verify plan stayed at r2
    cur_plan = st.get_plan('p-sol')
    assert cur_plan['plan_revision'] == 2


def test_wp16_partial_failure_cancellation_and_batch_backward_compat(tmp_path):
    db_path = tmp_path / 'wp16_cancel.sqlite'
    st = store_mod.C05StateStore(db_path)

    # Partial failure run
    st.open_progressive_run('prun-pf', bundle_id='b-pf', expected_candidates=2)
    st.publish_progressive_candidate(
        run_id='prun-pf', bundle_id='b-pf', candidate_id='ok1',
        plan=_make_plan('p-ok1', 'BTCUSDT', risk_usd=200.0, cluster_id='btc_maj'),
    )
    pf = st.finalize_progressive_run('prun-pf', status='partial_failed', error_summary='cand 2 timed out')
    assert pf['status'] == 'partial_failed' and pf['published_count'] == 1

    # Cancellation run releases its reservations and blocks late arrivals
    st.open_progressive_run('prun-cxl', bundle_id='b-cxl', expected_candidates=2)
    r_a = st.publish_progressive_candidate(
        run_id='prun-cxl', bundle_id='b-cxl', candidate_id='a1',
        plan=_make_plan('p-cxl-1', 'ETHUSDT', risk_usd=200.0, cluster_id='eth_maj'),
    )
    assert r_a['risk_reserved'] is True
    cx = st.finalize_progressive_run('prun-cxl', status='cancelled', release_reservations=True)
    assert cx['status'] == 'cancelled' and cx['reservations_released'] == 1

    late = st.publish_progressive_candidate(
        run_id='prun-cxl', bundle_id='b-cxl', candidate_id='a2',
        plan=_make_plan('p-cxl-2', 'SOLUSDT', risk_usd=200.0, cluster_id='alt_l1'),
    )
    assert late['accepted'] is False and late['status'] == 'run_closed'

    # Batch backward compatibility: commit_handover_plans continues to work identically
    batch_res = st.commit_handover_plans(
        bundle_id='b-batch-compat',
        c04_run_id='c04-compat',
        state_revision=1,
        plans=[_make_plan('p-batch-1', 'LINKUSDT', risk_usd=100.0, cluster_id='defi')],
    )
    assert batch_res['status'] == 'consumed'
    assert batch_res['plan_ids'] == ['p-batch-1']


def test_wp16_synthetic_batch_vs_progressive_benchmark(tmp_path):
    db_path = tmp_path / 'wp16_bench.sqlite'
    st = store_mod.C05StateStore(db_path)
    candidates = [
        _make_plan('p-b1', 'HYPEUSDT', disposition='monitor_only', risk_usd=0.0, cluster_id='alt_l1'),
        _make_plan('p-b2', 'SOLUSDT', disposition='prepare', risk_usd=200.0, cluster_id='alt_l1'),
        _make_plan('p-b3', 'BTCUSDT', disposition='prepare', risk_usd=200.0, cluster_id='btc_maj'),
        _make_plan('p-b4', 'ETHUSDT', disposition='prepare', risk_usd=200.0, cluster_id='eth_maj'),
    ]
    res = rt_mod.benchmark_batch_vs_progressive(st, candidates, run_prefix='s2bench', compile_delay_ms=10.0)
    assert res['benchmark_kind'] == 'synthetic_controlled_timing'
    assert res['execution_authorized'] is False
    # Progressive first validated plan (MONITOR_ONLY #1) arrives strictly before batch commit
    assert res['progressive']['time_to_first_validated_plan_ms'] < res['batch']['time_to_first_validated_plan_ms']
    # Progressive first ACTIONABLE plan (#2, NOT #1 MONITOR_ONLY!) is strictly later than first validated
    assert res['progressive']['time_to_first_actionable_plan_ms'] > res['progressive']['time_to_first_validated_plan_ms']
    assert res['progressive']['actionable_count'] == 3
    assert res['progressive']['published_count'] == 4
