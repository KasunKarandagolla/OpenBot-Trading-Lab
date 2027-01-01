"""Targeted 1.4.0-rc3 closure & Gemini failure-reproduction regression suite (Packages 1–4)."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
PKG = HERE.parents[1]
RUNTIME = HERE.parent / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c04_orchestrator as orch
import c05_compiler as comp
import c05_runtime as rt
import c05_shadow as sh
import c05_state_store as st_mod
import c05_worker as wk_mod
import shared_evidence as se


def _plan(bundle_id, oid, sym, dec, *, direction='long', order_type='limit',
          region_low=100.0, region_high=101.0, inv_level=98.0, stop_level=98.0,
          target_level=110.0, risk_usd=100.0, notional_usd=2500.0, mgmt=None,
          metrics=None, conf=None, cluster_id='CL_A', conflict_group=None,
          disposition='prepare', max_chase_level=None, limit_price=None):
    mets = metrics or [
        {'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True}
    ]
    chase_lv = max_chase_level if max_chase_level is not None else (
        round(region_high * 1.05, 4) if direction == 'long' else round(region_low * 0.95, 4)
    )
    ep = {
        'style': 'retest',
        'region_low': region_low,
        'region_high': region_high,
        'elastic_tolerance': {'bps': 5.0, 'rationale': 'bounded tolerance'},
        'allow_elastic_repricing': False,
        'remaining_opportunity_eval': 'positive asymmetry',
        'missed_move_cancel': {'max_chase_level': chase_lv, 'min_remaining_r_ratio': 0.5},
    }
    if limit_price is not None:
        ep['limit_price'] = limit_price
    p = {
        'plan_id': comp._plan_key(bundle_id, oid, f'{oid}_s1'),
        'schema': comp.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': oid,
        'scenario_id': f'{oid}_s1',
        'symbol': sym,
        'direction': direction,
        'disposition': disposition,
        'cluster_id': cluster_id,
        'rationale': f'RC3 closure test plan for {sym}',
        'hypothesis': f'{sym} {direction} hypothesis',
        'clocks': {
            'entry_expiry_ts': dec + 4 * 3600_000,
            'reassessment_deadline_ts': dec + 2 * 3600_000,
            'position_management_horizon_ts': dec + 24 * 3600_000,
        },
        'entry_policy': ep,
        'stops_and_targets': {'invalidation_level': inv_level, 'stop_level': stop_level, 'target_levels': [target_level]},
        'sizing_and_costs': {
            'reference_notional_usd': notional_usd, 'max_dollar_risk_usd': risk_usd, 'order_type': order_type,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0, 'fee_source': 'assumed_config', 'verified_account_fees': None,
        },
        'market_dependency_profile': {
            'btc_sensitivity': 'high_positive', 'eth_sensitivity': 'moderate_positive',
            'regime_assumptions': 'BTC intact', 'shock_routing_hints': ['reassess'], 'dependency_revision': 1,
        },
        'metrics': mets,
        'confirmation_expr': conf or {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': str(int(region_low))},
        'invalidation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'lt', 'value': str(int(inv_level))},
        'management_rules': mgmt or [
            {'id': 'tp1', 'action': 'PARTIAL_EXIT', 'fraction': 0.5,
             'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '108'}},
        ],
        'worker_autonomy': {'authorized_actions': ['enter_in_region', 'exit_stop', 'exit_target']},
        'wake_triggers': {'conditions': ['shock'], 'adaptive_cooldown_ms': 30_000, 'material_change_bps': 40.0},
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop', 'pre_entry_action': 'hold_tier1_only', 'pre_entry_rule': 'Tier 1 only'},
        'execution_authorized': False,
    }
    if conflict_group is not None:
        p['conflict_group'] = conflict_group
    return p


def _handover(bid, opps, dec):
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bid,
        'c04_run_id': f'c04-{bid}',
        'source_run_id': f'src-{bid}',
        'state_revision': 1,
        'decision_ms': dec,
        'opportunities': opps,
        'execution_authorized': False,
    }


def _make_mini_v4_db(db_path: Path, *, rows_benchmark=(), rows_flow=(), rows_daily=(), rows_profile=()):
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE receipts (
            symbol TEXT, lane TEXT, bucket_start_ms INTEGER, segment_span_ms INTEGER,
            status TEXT, received_at_ms INTEGER, payload_bytes INTEGER
        );
        CREATE TABLE collector_gaps (
            symbol TEXT, lane TEXT, bucket_start_ms INTEGER, reason TEXT,
            resolved INTEGER, detected_at_ms INTEGER
        );
        CREATE TABLE benchmark_1m (
            symbol TEXT, open_time_ms INTEGER, close_time_ms INTEGER, interval_ms INTEGER,
            open_px REAL, high_px REAL, low_px REAL, close_px REAL,
            volume REAL, quote_volume REAL, vwap_px REAL, trade_count INTEGER
        );
        CREATE TABLE flow_5m (
            symbol TEXT, bucket_start_ms INTEGER, bucket_end_ms INTEGER, interval_ms INTEGER,
            open_px REAL, high_px REAL, low_px REAL, close_px REAL,
            volume REAL, quote_volume REAL, taker_buy_base REAL, taker_buy_quote REAL,
            flow_delta_fraction REAL, trade_count INTEGER
        );
        CREATE TABLE daily_1d (
            symbol TEXT, bucket_start_ms INTEGER, bucket_end_ms INTEGER,
            open_px REAL, high_px REAL, low_px REAL, close_px REAL,
            volume REAL, quote_volume REAL, taker_buy_quote REAL
        );
        CREATE TABLE profile_15m (
            symbol TEXT, bucket_start_ms INTEGER, bucket_end_ms INTEGER,
            poc_px REAL, vah_px REAL, val_px REAL, total_volume REAL, bin_count INTEGER
        );
    """)
    conn.execute("INSERT INTO meta VALUES ('schema_version', '4')")
    for r in rows_benchmark:
        conn.execute('INSERT INTO benchmark_1m VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', r)
    for r in rows_flow:
        conn.execute('INSERT INTO flow_5m VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', r)
    for r in rows_daily:
        conn.execute('INSERT INTO daily_1d VALUES (?,?,?,?,?,?,?,?,?,?)', r)
    for r in rows_profile:
        conn.execute('INSERT INTO profile_15m VALUES (?,?,?,?,?,?,?,?)', r)
    conn.commit()
    conn.close()


class TestPackage1OfflineRecovery(unittest.TestCase):
    """Package 1 (S4-01, S4-02, S4-03): Complete offline recovery & watermark integrity."""

    def test_single_v4_bar_does_not_suppress_59m_native_backfill(self):
        """1 V4 bar inside a 60m outage must trigger leading & terminal native backfill (S4-01)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = 1_798_000_020_000  # aligned nicely
            t0 = (t0 // 60_000) * 60_000
            t_end = t0 + 60 * 60_000  # 60-minute outage
            v4_mid = t0 + 30 * 60_000  # single 1m V4 bar at minute 30

            store = st_mod.C05StateStore(Path(td) / 'c05.sqlite3')
            p = _plan('b-p1-1', 'opp1', 'BTCUSDT', t0 - 60_000, region_low=100, region_high=101, inv_level=97, stop_level=97, target_level=112)
            res = store.commit_handover_plans(bundle_id='b-p1-1', c04_run_id='c04-1', state_revision=1, plans=[p], ts_ms=t0 - 60_000)
            pid = res['plan_ids'][0]
            shadow = sh.ShadowExecutionEngine(store)
            shadow.open_or_fill_position(
                plan_id=pid, event_id='fill-1', fill_price=100.5, fill_notional_usd=5000.0,
                target_notional_usd=5000.0, stop_level=97.0, is_maker=True, ts_ms=t0 - 30_000,
            )

            # Native client generates 1m klines; minute 45 hits stop 96.5!
            native_calls = []
            def fake_get_json(path, params=None):
                native_calls.append((path, dict(params or {})))
                s_req = int(params['startTime'])
                e_req = int(params['endTime'])
                lim = int(params.get('limit', 500))
                out = []
                cur = (s_req // 60_000) * 60_000
                if cur < s_req:
                    cur += 60_000
                while cur < e_req and len(out) < lim:
                    minute_idx = (cur - t0) // 60_000
                    lo = 96.5 if minute_idx == 45 else 99.5
                    out.append([cur, '100.5', '101.0', str(lo), '100.2', '10.0', cur + 59_999, '1000.0', 50, '5.0', '500.0', '0'])
                    cur += 60_000
                return out

            mock_native = mock.MagicMock()
            mock_native.get.side_effect = lambda path, params=None, **kw: fake_get_json(path, params)
            hub = rt.SharedEvidenceHub(collector_v4_path=Path(td) / 'fake_v4.sqlite3', native_client=mock_native)

            # Mock CollectorV4Reader.query_profiles returning ONLY 1 single bar at minute 30!
            mock_reader = mock.MagicMock()
            mock_reader.query_profiles.return_value = {
                'rows': [{'start_ms': v4_mid, 'end_ms': v4_mid + 59_999, 'open': 100.5, 'high': 100.8, 'low': 100.1, 'close': 100.4, 'buy': 2.5, 'sell': 2.5, 'quote': 500.0, 'quality': 'complete', 'availability_known': True}]
            }
            with mock.patch('collector_v4.CollectorV4Reader', return_value=mock_reader):
                bars_by_sym = hub.fetch_gap_bars(['BTCUSDT'], last_seen_ms=t0, now_ms=t_end)
            # Must have backfilled BOTH leading [t0, v4_mid] and terminal [v4_mid+60s, t_end]!
            self.assertGreaterEqual(len(native_calls), 2)
            cov = sh.assess_interval_coverage(bars_by_sym['BTCUSDT'], start_ms=t0, end_ms=t_end)
            self.assertTrue(cov['complete'], f'Expected complete coverage, got {cov}')
            self.assertGreaterEqual(len(bars_by_sym['BTCUSDT']), 59)

            rec = sh.recover_offline_gap(store, last_seen_ms=t0, now_ms=t_end, bars_by_symbol=bars_by_sym)
            self.assertEqual(rec['coverage_completeness'], 'complete')
            self.assertEqual(rec['recovery_watermark_ms'], t_end)
            self.assertEqual(len(store.list_positions(status='OPEN')), 0)
            self.assertEqual(rec['outcomes'][0]['sequencing_status'], 'unambiguous_stop')
            pass  # short-lived connections per tx

    def test_long_outage_paginates_beyond_500_bars(self):
        """10-hour (600-bar) outage paginates cleanly beyond single-page 500-bar limit (S4-01)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = (1_798_000_000_000 // 60_000) * 60_000
            t_end = t0 + 600 * 60_000  # 10 hours = 600 1m bars

            store = st_mod.C05StateStore(Path(td) / 'c05.sqlite3')
            p = _plan('b-p1-2', 'opp2', 'ETHUSDT', t0 - 60_000, region_low=2000, region_high=2020, inv_level=1950, stop_level=1950, target_level=2150)
            p['clocks']['entry_expiry_ts'] = t_end + 3600_000
            store.commit_handover_plans(bundle_id='b-p1-2', c04_run_id='c04-2', state_revision=1, plans=[p], ts_ms=t0 - 60_000)

            pages = []
            def fake_paginated_klines(path, params=None):
                s_req = int(params['startTime'])
                e_req = int(params['endTime'])
                lim = min(int(params.get('limit', 500)), 500)
                out = []
                cur = (s_req // 60_000) * 60_000
                if cur < s_req:
                    cur += 60_000
                while cur < e_req and len(out) < lim:
                    idx = (cur - t0) // 60_000
                    # Invalidation happens at minute 575 (past the 500-bar single-page limit!)
                    lo = 1940.0 if idx == 575 else 2005.0
                    out.append([cur, '2010', '2015', str(lo), '2012', '10', cur + 59_999, '20000', 100, '5', '10000', '0'])
                    cur += 60_000
                pages.append(len(out))
                return out

            mock_native = mock.MagicMock()
            mock_native.get.side_effect = lambda path, params=None, **kw: fake_paginated_klines(path, params)
            hub = rt.SharedEvidenceHub(native_client=mock_native)

            bars = hub.fetch_gap_bars(['ETHUSDT'], last_seen_ms=t0, now_ms=t_end)
            self.assertGreaterEqual(len(pages), 2)
            self.assertEqual(len(bars['ETHUSDT']), 600)

            rec = sh.recover_offline_gap(store, last_seen_ms=t0, now_ms=t_end, bars_by_symbol=bars)
            self.assertEqual(rec['coverage_completeness'], 'complete')
            self.assertEqual(rec['recovery_watermark_ms'], t_end)
            self.assertEqual(rec['outcomes'][0]['outcome'], 'INVALIDATED')
            self.assertEqual(store.list_plans()[0]['state'], 'INVALIDATED')
            pass  # short-lived connections per tx

    def test_zero_bars_holds_watermark_and_live_step_does_not_erase_it(self):
        """Zero historical bars holds recovery_watermark_ms & last_seen_ms; live step preserves it (S4-02)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = (1_798_000_000_000 // 60_000) * 60_000
            t_end = t0 + 30 * 60_000

            runtime = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            p = _plan('b-p1-3', 'opp3', 'SOLUSDT', t0 - 60_000, region_low=60, region_high=61, inv_level=58, stop_level=58, target_level=66)
            runtime.store.commit_handover_plans(bundle_id='b-p1-3', c04_run_id='c04-3', state_revision=1, plans=[p], ts_ms=t0 - 60_000)
            runtime.store.set_meta('last_seen_ms', t0, ts_ms=t0)

            # Outage recovery with ZERO bars available!
            rec = runtime.recover_from_offline(now_ms=t_end, bars_by_symbol={'SOLUSDT': []})
            self.assertEqual(rec['coverage_completeness'], 'unavailable')
            self.assertEqual(rec['outcome'], 'unresolved_no_historical_bars')
            self.assertEqual(rec['recovery_watermark_ms'], t0)
            self.assertEqual(rec['live_observation_cursor_ms'], t_end)
            self.assertEqual(runtime.store.get_meta('last_seen_ms'), t0)
            self.assertEqual(runtime.store.get_meta('recovery_watermark_ms'), t0)
            self.assertEqual(runtime.store.get_meta('live_observation_cursor_ms'), t_end)
            self.assertIn('SOLUSDT', runtime.store.get_meta('unresolved_recovery_intervals'))

            # Subsequent live Tier1Worker.step() advances live cursor ONLY, NEVER erases last_seen_ms!
            t_live = t_end + 15_000
            runtime.hub.ingest_tick('SOLUSDT', bid=61.5, ask=61.6, last=61.55, ts_ms=t_live)
            runtime.tier1.step(now_ms=t_live)
            self.assertEqual(runtime.store.get_meta('last_seen_ms'), t0)
            self.assertEqual(runtime.store.get_meta('live_observation_cursor_ms'), t_live)

            # Retry recovery once historical bars arrive -> advances watermark & clears unresolved intervals!
            full_bars = [
                {'t': t0 + i * 60_000, 'ct': t0 + (i + 1) * 60_000 - 1, 'o': 61.0, 'h': 61.5, 'l': 60.5, 'c': 61.2, 'closed': True, 'source': 'native_klines_1m'}
                for i in range(30)
            ]
            rec2 = runtime.recover_from_offline(now_ms=t_end, bars_by_symbol={'SOLUSDT': full_bars})
            self.assertEqual(rec2['coverage_completeness'], 'complete')
            self.assertEqual(rec2['recovery_watermark_ms'], t_end)
            self.assertEqual(runtime.store.get_meta('last_seen_ms'), t_end)
            self.assertEqual(runtime.store.get_meta('unresolved_recovery_intervals'), {})
            pass  # short-lived connections per tx

    def test_v4_integrity_failure_excludes_v4_bars_and_refuses_silent_advance(self):
        """v4_integrity_ok=False excludes V4 bars; advances only with complete native fallback (S4-02)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = (1_798_000_000_000 // 60_000) * 60_000
            t_end = t0 + 10 * 60_000
            store = st_mod.C05StateStore(Path(td) / 'c05.sqlite3')
            p = _plan('b-p1-4', 'opp4', 'BTCUSDT', t0 - 60_000)
            store.commit_handover_plans(bundle_id='b-p1-4', c04_run_id='c04-4', state_revision=1, plans=[p], ts_ms=t0 - 60_000)

            v4_only_bars = [
                {'t': t0 + i * 60_000, 'ct': t0 + (i + 1) * 60_000 - 1, 'o': 100.5, 'h': 101.0, 'l': 100.0, 'c': 100.5, 'closed': True, 'source': 'collector_v4_benchmark'}
                for i in range(10)
            ]
            rec_fail = sh.recover_offline_gap(store, last_seen_ms=t0, now_ms=t_end, bars_by_symbol={'BTCUSDT': v4_only_bars}, v4_integrity_ok=False)
            self.assertEqual(rec_fail['coverage_completeness'], 'unavailable')
            self.assertEqual(rec_fail['recovery_watermark_ms'], t0)
            self.assertIn('collector_v4_integrity_failed_v4_bars_excluded', rec_fail['evidence_uncertainty'])

            native_bars = [dict(b, source='native_klines_1m') for b in v4_only_bars]
            rec_ok = sh.recover_offline_gap(store, last_seen_ms=t0, now_ms=t_end, bars_by_symbol={'BTCUSDT': native_bars}, v4_integrity_ok=False)
            self.assertEqual(rec_ok['coverage_completeness'], 'complete_via_native_fallback')
            self.assertEqual(rec_ok['recovery_watermark_ms'], t_end)
            pass  # short-lived connections per tx

    def test_mixed_resolution_per_symbol_benchmark_honesty_and_idempotency(self):
        """Per-symbol mixed 1m vs 5m disambiguation + incomplete benchmark honesty + idempotent restart (S4-03)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = (1_798_000_000_000 // 300_000) * 300_000
            t_end = t0 + 10 * 60_000
            store = st_mod.C05StateStore(Path(td) / 'c05.sqlite3')
            p_btc = _plan('b-p1-5', 'opp_btc', 'BTCUSDT', t0 - 60_000, region_low=100, region_high=101, inv_level=98, stop_level=98, target_level=105)
            p_sol = _plan('b-p1-5', 'opp_sol', 'SOLUSDT', t0 - 60_000, region_low=60, region_high=61, inv_level=58, stop_level=58, target_level=64)
            res = store.commit_handover_plans(bundle_id='b-p1-5', c04_run_id='c04-5', state_revision=1, plans=[p_btc, p_sol], ts_ms=t0 - 60_000)
            shadow = sh.ShadowExecutionEngine(store)
            for pid, sym, px, stp in [(res['plan_ids'][0], 'BTCUSDT', 100.5, 98.0), (res['plan_ids'][1], 'SOLUSDT', 60.5, 58.0)]:
                shadow.open_or_fill_position(
                    plan_id=pid, event_id=f'fill-{sym}', fill_price=px, fill_notional_usd=5000.0,
                    target_notional_usd=5000.0, stop_level=stp, is_maker=True, ts_ms=t0 - 30_000,
                )

            # BTC has 1m bars hitting target unambiguously at minute 1, stop at minute 2 (never both in same 1m bar).
            btc_1m = [
                {'t': t0 + i * 60_000, 'ct': t0 + (i + 1) * 60_000 - 1, 'o': 100.5,
                 'h': 106.0 if i == 1 else 101.0, 'l': 97.0 if i == 2 else 100.0, 'c': 105.0 if i == 1 else 100.5,
                 'closed': True, 'source': 'native_klines_1m'}
                for i in range(10)
            ]
            # SOL only has 5m coarse V4 flow bars where bar 0 touches BOTH stop (57.5) and target (65.0) -> ambiguous_intrabar!
            sol_5m = [
                {'t': t0, 'ct': t0 + 300_000 - 1, 'o': 60.5, 'h': 65.0, 'l': 57.5, 'c': 61.0, 'closed': True, 'source': 'collector_v4_flow'},
                {'t': t0 + 300_000, 'ct': t0 + 600_000 - 1, 'o': 61.0, 'h': 61.5, 'l': 60.5, 'c': 61.2, 'closed': True, 'source': 'collector_v4_flow'},
            ]
            bench_cov = {'BTCUSDT': {'complete': False, 'coverage_fraction': 0.5, 'unresolved_intervals': [[t0 + 300_000, t_end]]}}

            rec1 = sh.recover_offline_gap(
                store, last_seen_ms=t0, now_ms=t_end,
                bars_by_symbol={'BTCUSDT': btc_1m, 'SOLUSDT': sol_5m},
                has_1m_disambiguation=None,
                benchmark_coverage=bench_cov,
            )
            by_pos = {o['plan_id']: o for o in rec1['outcomes']}
            self.assertEqual(by_pos[res['plan_ids'][0]]['sequencing_status'], 'unambiguous_target')
            self.assertTrue(by_pos[res['plan_ids'][0]]['bar_has_1m_disambiguation'])
            self.assertEqual(by_pos[res['plan_ids'][1]]['sequencing_status'], 'ambiguous_intrabar')
            self.assertFalse(by_pos[res['plan_ids'][1]]['bar_has_1m_disambiguation'])
            self.assertIn('benchmark_coverage_incomplete:BTCUSDT', rec1['evidence_uncertainty'])

            # Idempotent restart replay: zero additional exits or duplicate events!
            with store._ro() as conn:
                events_before = conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
            rec2 = sh.recover_offline_gap(
                store, last_seen_ms=t0, now_ms=t_end,
                bars_by_symbol={'BTCUSDT': btc_1m, 'SOLUSDT': sol_5m},
            )
            self.assertEqual(rec2['outcomes'], [])
            with store._ro() as conn:
                events_after = conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
            self.assertEqual(events_after, events_before)
            pass  # short-lived connections per tx


class TestPackage2AtomicClaimAndStateIntegrity(unittest.TestCase):
    """Package 2 (S3-01, S3-02, S3-08, S3-09, S3-10): Atomic claim fencing & revision invariants."""

    def test_stale_tier3_claimant_cannot_mutate_plan_position_or_budget(self):
        """Stale Tier 3 claimant after reassignment leaves plan, position, and budget untouched (S3-01/S3-02)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = 1_798_000_000_000
            app = wk_mod.C05WorkerLoop(rt.C05Runtime(Path(td) / 'c05.sqlite3'))
            p = _plan('b-p2-1', 'opp1', 'BTCUSDT', t0, region_low=100, region_high=101, inv_level=98, stop_level=98, target_level=110)
            res = app.runtime.store.commit_handover_plans(bundle_id='b-p2-1', c04_run_id='c04-1', state_revision=1, plans=[p], ts_ms=t0)
            pid = res['plan_ids'][0]
            app.runtime.hub.ingest_tick('BTCUSDT', bid=100.4, ask=100.6, last=100.5, ts_ms=t0 + 1000)
            app.runtime.shadow.open_or_fill_position(
                plan_id=pid, event_id='fill-p2-1', fill_price=100.5, fill_notional_usd=5000.0,
                target_notional_usd=5000.0, stop_level=98.0, is_maker=True, ts_ms=t0 + 1000,
            )

            enq = app.enqueue_tier3_for_host(pid, reason='reassess', episode_key='ep-1', now_ms=t0 + 2000)
            rid = enq['request_id']
            c1 = app.runtime.store.claim_host_request(rid, claimant='worker-A', ts_ms=t0 + 2100)
            self.assertEqual(c1['claim_epoch'], 1)

            # Worker A stalls -> requeue -> Worker B claims next epoch!
            app.runtime.store.requeue_stale_claims(lease_timeout_ms=5000, now_ms=t0 + 10_000)
            c2 = app.runtime.store.claim_host_request(rid, claimant='worker-B', ts_ms=t0 + 10_100)
            self.assertGreater(c2['claim_epoch'], c1['claim_epoch'])

            plan_before = app.runtime.store.get_plan(pid)
            pos_before = app.runtime.store.list_positions(status='OPEN')[0]
            bud_before = app.runtime.store.budget_summary_24h(now_ms=t0 + 10_200)

            # Worker A submits stale response trying to move stop to 99.5!
            stale_res = app.submit_host_response(
                rid,
                {'action': 'revise_plan', 'reason': 'stale tighten', 'updates': {'stops_and_targets': {'stop_level': 99.5}}},
                usage={'actual_tokens': 1500, 'actual_usd': 0.015},
                expected_claim_epoch=c1['claim_epoch'],
                expected_claimant='worker-A',
                now_ms=t0 + 10_200,
            )
            self.assertEqual(stale_res['status'], 'stale_claim_rejected')
            # Zero mutation to plan, position, or consultation budget!
            self.assertEqual(app.runtime.store.get_plan(pid)['plan_revision'], plan_before['plan_revision'])
            self.assertEqual(app.runtime.store.list_positions(status='OPEN')[0]['stop_level'], pos_before['stop_level'])
            bud_after_stale = app.runtime.store.budget_summary_24h(now_ms=t0 + 10_200)
            self.assertEqual(bud_after_stale, bud_before)

            # Worker B (current epoch) submits legitimately and commits atomically!
            ok_res = app.submit_host_response(
                rid,
                {'action': 'revise_plan', 'reason': 'active tighten', 'updates': {'stops_and_targets': {'stop_level': 99.2}}},
                usage={'actual_tokens': 1200, 'actual_usd': 0.012},
                expected_claim_epoch=c2['claim_epoch'],
                expected_claimant='worker-B',
                now_ms=t0 + 10_300,
            )
            self.assertEqual(ok_res['status'], 'committed')
            self.assertEqual(app.runtime.store.list_positions(status='OPEN')[0]['stop_level'], 99.2)
            app.close()

    def test_stale_compile_claimant_cannot_poison_handover_intake(self):
        """Stale c05_compile claimant submitting invalid plans cannot increment handover failure count (S3-01/S3-02)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = 1_798_000_000_000
            inbox = Path(td) / 'inbox'
            inbox.mkdir()
            ho = _handover('b-p2-2', [{'opportunity_id': 'opp1', 'symbol': 'BTCUSDT', 'direction': 'long'}], t0)
            (inbox / 'handover.json').write_text(json.dumps(ho), encoding='utf-8')

            app = wk_mod.C05WorkerLoop(rt.C05Runtime(Path(td) / 'c05.sqlite3'), c05_inbox_dir=inbox)
            q = app.enqueue_handover_for_host(inbox / 'handover.json', now_ms=t0 + 1000)
            rid = q['request_id']
            c1 = app.runtime.store.claim_host_request(rid, claimant='worker-A', ts_ms=t0 + 1100)
            app.runtime.store.requeue_stale_claims(lease_timeout_ms=5000, now_ms=t0 + 10_000)
            c2 = app.runtime.store.claim_host_request(rid, claimant='worker-B', ts_ms=t0 + 10_100)

            # Stale Worker A sends invalid empty plans list -> must NOT fail request or increment handover_intake!
            stale_r = app.submit_host_response(
                rid, {'plans': []}, expected_claim_epoch=c1['claim_epoch'], expected_claimant='worker-A', now_ms=t0 + 10_200
            )
            self.assertEqual(stale_r['status'], 'stale_claim_rejected')
            self.assertEqual(app.runtime.store.get_host_request(rid)['status'], 'claimed')
            self.assertIsNone(app.runtime.store.get_handover_intake('b-p2-2'))

            # Active Worker B commits valid plan cleanly!
            valid_p = _plan('b-p2-2', 'opp1', 'BTCUSDT', t0)
            ok_r = app.submit_host_response(
                rid, {'plans': [valid_p]}, expected_claim_epoch=c2['claim_epoch'], expected_claimant='worker-B', now_ms=t0 + 10_300
            )
            self.assertEqual(ok_r['status'], 'committed')
            self.assertEqual(len(app.runtime.store.list_plans()), 1)
            app.close()

    def test_unclaimed_expired_duplicate_and_mid_tx_rollback(self):
        """Pending/expired claims rejected; mid-tx error rolls back all mutations atomically (S3-01/S3-08)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = 1_798_000_000_000
            app = wk_mod.C05WorkerLoop(rt.C05Runtime(Path(td) / 'c05.sqlite3'))
            p = _plan('b-p2-3', 'opp1', 'BTCUSDT', t0)
            res = app.runtime.store.commit_handover_plans(bundle_id='b-p2-3', c04_run_id='c04-3', state_revision=1, plans=[p], ts_ms=t0)
            pid = res['plan_ids'][0]

            enq = app.enqueue_tier2_for_host(shock_summary='BTCUSDT dropped 3%', btc_move_bps=-300.0, eth_move_bps=-250.0, now_ms=t0 + 1000)
            rid = enq['request_id']

            # 1. Pending (unclaimed) request rejected by BOTH submit_host_response & complete_host_request!
            unclaimed = app.submit_host_response(rid, {'what_changed': 'shock'}, now_ms=t0 + 1100)
            self.assertEqual(unclaimed['status'], 'unclaimed_request_rejected')
            with self.assertRaises(st_mod.C05StateError):
                app.runtime.store.complete_host_request(rid, response={'what_changed': 'shock'}, ts_ms=t0 + 1100)

            # 2. Claim, then let deadline expire (deadline_ms = t0+1000+300_000) -> claim_expired_rejected!
            cl = app.runtime.store.claim_host_request(rid, claimant='worker-A', ts_ms=t0 + 1200)
            expired = app.submit_host_response(
                rid, {'what_changed': 'late'}, expected_claim_epoch=cl['claim_epoch'],
                expected_claimant='worker-A', now_ms=t0 + 400_000,
            )
            self.assertEqual(expired['status'], 'claim_expired_rejected')
            self.assertIsNone(app.runtime.store.latest_bulletin()['bulletin'])

            # 3. Simulate mid-transaction crash inside complete_host_request -> bulletin & Tier 3 enqueue roll back!
            app.runtime.store.requeue_stale_claims(lease_timeout_ms=5000, now_ms=t0 + 10_100)
            cl2 = app.runtime.store.claim_host_request(rid, claimant='worker-B', ts_ms=t0 + 10_200)
            with mock.patch.object(app.runtime.store, 'complete_host_request', side_effect=RuntimeError('simulated_crash')):
                with self.assertRaises(RuntimeError):
                    app.submit_host_response(
                        rid,
                        {'what_changed': 'crash test', 'per_plan_routing': {pid: 'trigger_tier3_reassessment'}},
                        expected_claim_epoch=cl2['claim_epoch'], expected_claimant='worker-B', now_ms=t0 + 10_300,
                    )
            # Atomic rollback verified: NO bulletin, NO orphaned Tier 3 request, request still claimed!
            self.assertIsNone(app.runtime.store.latest_bulletin()['bulletin'])
            self.assertEqual(len(app.runtime.store.list_host_requests(kind='tier3_consult')), 0)
            self.assertEqual(app.runtime.store.get_host_request(rid)['status'], 'claimed')

            # 4. Retry succeeds cleanly, and duplicate submission returns already_finalized!
            ok = app.submit_host_response(
                rid, {'what_changed': 'recovered'}, expected_claim_epoch=cl2['claim_epoch'],
                expected_claimant='worker-B', now_ms=t0 + 10_400,
            )
            self.assertEqual(ok['status'], 'committed')
            dup = app.submit_host_response(
                rid, {'what_changed': 'dup'}, expected_claim_epoch=cl2['claim_epoch'],
                expected_claimant='worker-B', now_ms=t0 + 10_500,
            )
            self.assertEqual(dup['status'], 'already_finalized')
            app.close()

    def test_open_position_null_stop_direction_change_and_cluster_conflict_sync(self):
        """Reject null stop on OPEN position (S3-09), reject direction change & sync cluster/conflict (S3-10)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = 1_798_000_000_000
            store = st_mod.C05StateStore(Path(td) / 'c05.sqlite3')
            p1 = _plan('b-p2-4', 'opp1', 'BTCUSDT', t0, cluster_id='CL_A', conflict_group='CG_1', risk_usd=200.0)
            p2 = _plan('b-p2-4', 'opp2', 'ETHUSDT', t0, cluster_id='CL_B', conflict_group='CG_2', risk_usd=200.0)
            res = store.commit_handover_plans(bundle_id='b-p2-4', c04_run_id='c04-4', state_revision=1, plans=[p1, p2], ts_ms=t0)
            pid1, pid2 = res['plan_ids']

            # Reserve both plans in portfolio_reservations and open position on pid1
            store.reserve_portfolio_risk(
                plan_id=pid1, risk_usd=200.0, max_portfolio_risk_usd=1000.0, max_cluster_risk_usd=350.0, ts_ms=t0,
            )
            store.reserve_portfolio_risk(
                plan_id=pid2, risk_usd=200.0, max_portfolio_risk_usd=1000.0, max_cluster_risk_usd=350.0, ts_ms=t0,
            )
            sh.ShadowExecutionEngine(store).open_or_fill_position(
                plan_id=pid1, event_id='fill-p1', fill_price=100.5, fill_notional_usd=5000.0,
                target_notional_usd=5000.0, stop_level=98.0, is_maker=True, ts_ms=t0 + 1000,
            )

            # S3-09: Clearing stop_level to None or <= 0 on an OPEN position MUST fail!
            rev = store.get_plan(pid1)['plan_revision']
            with self.assertRaises(st_mod.RiskInvariantError):
                store.revise_plan_in_place(pid1, expected_revision=rev, updates={'stops_and_targets': {'stop_level': None}}, reason='clear stop')
            with self.assertRaises(st_mod.RiskInvariantError):
                store.revise_plan_in_place(pid1, expected_revision=rev, updates={'stops_and_targets': {'stop_level': 0}}, reason='zero stop')
            self.assertEqual(store.get_plan(pid1)['plan']['stops_and_targets']['stop_level'], 98.0)

            # S3-10: Changing direction in-place MUST fail!
            with self.assertRaises(st_mod.C05StateError):
                store.revise_plan_in_place(pid1, expected_revision=rev, updates={'direction': 'short'}, reason='flip')

            # S3-10: Revising conflict_group into already-occupied CG_2 MUST fail!
            with self.assertRaises(st_mod.RiskInvariantError):
                store.revise_plan_in_place(pid1, expected_revision=rev, updates={'conflict_group': 'CG_2'}, reason='collide cg')

            # S3-10: Revising cluster_id into CL_B exceeding max_cluster_risk_usd=350 (200+200=400) MUST fail!
            with self.assertRaises(st_mod.RiskInvariantError):
                store.revise_plan_in_place(pid1, expected_revision=rev, updates={'cluster_id': 'CL_B'}, max_cluster_risk_usd=350.0, reason='exceed cap')

            # S3-10: Legitimate cluster_id & conflict_group revision atomically updates BOTH plans and portfolio_reservations!
            upd = store.revise_plan_in_place(
                pid1, expected_revision=rev, updates={'cluster_id': 'CL_C', 'conflict_group': 'CG_3'},
                max_cluster_risk_usd=350.0, reason='reclassify',
            )
            self.assertEqual(upd['cluster_id'], 'CL_C')
            self.assertEqual(upd['conflict_group'], 'CG_3')
            with store._ro() as conn:
                row = conn.execute("SELECT cluster_id, conflict_group FROM portfolio_reservations WHERE plan_id=? AND status='ACTIVE'", (pid1,)).fetchone()
            self.assertEqual((row['cluster_id'], row['conflict_group']), ('CL_C', 'CG_3'))
            pass  # short-lived connections per tx


class TestPackage3ExecutableC05Intelligence(unittest.TestCase):
    """Package 3 (S2-01, S2-03, S2-04): Multi-TF, cross-symbol, OI, index, V4 lanes & chronological guards."""

    def test_worker_acquires_multi_tf_cross_symbol_oi_index_and_v4_end_to_end(self):
        """Real worker run_once() acquires & evaluates 5m/15m, cross-symbol, index, OI, V4 lanes & survives restart (S2-01)."""
        with tempfile.TemporaryDirectory() as td:
            t0 = (1_798_000_000_000 // 900_000) * 900_000  # aligned to 15m boundary
            v4_path = Path(td) / 'collector_v4.sqlite3'
            _make_mini_v4_db(
                v4_path,
                rows_benchmark=[('SOLUSDT', t0 - 60_000, t0 - 1, 60_000, 60.0, 60.5, 59.8, 60.2, 100.0, 6020.0, 60.15, 40)],
                rows_flow=[('SOLUSDT', t0 - 300_000, t0 - 1, 300_000, 59.9, 60.5, 59.8, 60.2, 500.0, 30100.0, 300.0, 18060.0, 0.20, 200)],
                rows_daily=[('SOLUSDT', t0 - 86_400_000, t0 - 1, 58.0, 61.0, 57.5, 60.2, 100_000.0, 6_000_000.0, 3_200_000.0)],
                rows_profile=[('SOLUSDT', t0 - 900_000, t0 - 1, 60.0, 60.4, 59.6, 1500.0, 20)],
            )

            # Plan on SOLUSDT referencing: 5m ATR, 15m close, cross-symbol ETHUSDT 5m close,
            # live.index, snapshot.oi_quantity, snapshot.oi_usd, math.oi_change_fraction, v4.vwap_price (benchmark), v4.quote_volume (daily)
            metrics = [
                {'id': 'px', 'capability': 'live.last', 'symbol': 'SOLUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True},
                {'id': 'idx_px', 'capability': 'live.index', 'symbol': 'SOLUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60_000, 'required': True},
                {'id': 'atr5', 'capability': 'math.atr', 'symbol': 'SOLUSDT', 'lane': '5m', 'params': {'length': 5}, 'max_age_ms': 600_000, 'required': True},
                {'id': 'c15', 'capability': 'bar.close', 'symbol': 'SOLUSDT', 'lane': '15m', 'params': {'shift': 0}, 'max_age_ms': 1_800_000, 'required': True},
                {'id': 'eth5', 'capability': 'bar.close', 'symbol': 'ETHUSDT', 'lane': '5m', 'params': {'shift': 0}, 'max_age_ms': 600_000, 'required': True},
                {'id': 'oi_q', 'capability': 'snapshot.oi_quantity', 'symbol': 'SOLUSDT', 'lane': None, 'params': {}, 'max_age_ms': 600_000, 'required': True},
                {'id': 'oi_u', 'capability': 'snapshot.oi_usd', 'symbol': 'SOLUSDT', 'lane': None, 'params': {}, 'max_age_ms': 600_000, 'required': True},
                {'id': 'oi_chg', 'capability': 'math.oi_change_fraction', 'symbol': 'SOLUSDT', 'lane': '5m', 'params': {'length': 3}, 'max_age_ms': 600_000, 'required': True},
                {'id': 'v4_bm', 'capability': 'v4.vwap_price', 'symbol': 'SOLUSDT', 'lane': 'benchmark', 'params': {}, 'max_age_ms': 600_000, 'required': True},
                {'id': 'v4_day', 'capability': 'v4.quote_volume', 'symbol': 'SOLUSDT', 'lane': 'daily', 'params': {}, 'max_age_ms': 90_000_000, 'required': True},
            ]
            p = _plan(
                'b-p3-1', 'opp1', 'SOLUSDT', t0 - 60_000,
                region_low=60.0, region_high=61.0, inv_level=58.0, stop_level=58.0, target_level=66.0,
                metrics=metrics,
                conf={'kind': 'all', 'children': [
                    {'kind': 'cmp', 'metric': 'atr5', 'op': 'gt', 'value': '0'},
                    {'kind': 'cmp', 'metric': 'c15', 'op': 'gt', 'value': '50'},
                    {'kind': 'cmp', 'metric': 'eth5', 'op': 'gt', 'value': '1500'},
                    {'kind': 'cmp', 'metric': 'idx_px', 'op': 'gt', 'value': '59'},
                    {'kind': 'cmp', 'metric': 'oi_q', 'op': 'gt', 'value': '1000'},
                    {'kind': 'cmp', 'metric': 'oi_u', 'op': 'gt', 'value': '50000'},
                    {'kind': 'cmp', 'metric': 'oi_chg', 'op': 'gt', 'value': '0.05'},
                    {'kind': 'cmp', 'metric': 'v4_bm', 'op': 'gt', 'value': '59'},
                    {'kind': 'cmp', 'metric': 'v4_day', 'op': 'gt', 'value': '1000000'},
                ]},
            )

            def fake_native_get(path, params=None):
                params = params or {}
                sym = params.get('symbol', 'SOLUSDT')
                if path == '/fapi/v1/ticker/bookTicker':
                    return {'symbol': sym, 'bidPrice': '60.4', 'askPrice': '60.5', 'time': t0 + 1000}
                if path == '/fapi/v1/premiumIndex':
                    px = '60.45' if sym == 'SOLUSDT' else '2000.0'
                    return {'symbol': sym, 'markPrice': px, 'indexPrice': px, 'lastFundingRate': '0.0001', 'nextFundingTime': t0 + 3600_000, 'time': t0 + 1000}
                if path == '/fapi/v1/depth':
                    return {'bids': [['60.4', '500'], ['60.3', '500']], 'asks': [['60.5', '500'], ['60.6', '500']]}
                if path == '/fapi/v1/openInterest':
                    return {'symbol': sym, 'openInterest': '1500.0', 'time': t0 + 1000}
                if path == '/futures/data/openInterestHist':
                    per = params.get('period', '5m')
                    step = 300_000 if per == '5m' else 900_000
                    # Rising OI from 1000 -> 1100 -> 1200 -> 1300 (+30% over 3 periods)
                    return [
                        {'symbol': sym, 'sumOpenInterest': str(1000.0 + i * 100.0), 'sumOpenInterestValue': str((1000.0 + i * 100.0) * 60.0), 'timestamp': t0 - (4 - i) * step}
                        for i in range(4)
                    ]
                if path == '/fapi/v1/klines':
                    iv = params.get('interval', '1m')
                    step = {'1m': 60_000, '5m': 300_000, '15m': 900_000, '1h': 3_600_000}.get(iv, 60_000)
                    lim = int(params.get('limit', 10))
                    base = 2000.0 if sym == 'ETHUSDT' else 60.0
                    # Return lim closed bars ending at t0 - 1
                    out = []
                    for i in range(lim):
                        bt = t0 - (lim - i) * step
                        out.append([bt, str(base), str(base + 1.0), str(base - 0.5), str(base + 0.4), '100', bt + step - 1, str(100 * base), 50, '60', str(60 * base), '0'])
                    return out
                if path == '/fapi/v1/fundingInfo':
                    return [{'symbol': 'SOLUSDT', 'fundingIntervalHours': 4}]
                return {}

            mock_native = mock.MagicMock()
            mock_native.get.side_effect = lambda path, params=None, **kw: fake_native_get(path, params)

            def fake_v4_card(symbol, lane, start_ms, end_ms, cutoff_ms=None, *, now_ms=None):
                if lane == 'benchmark':
                    return {
                        'status': 'evaluated', 'availability_known': True, 'quality': 'complete',
                        'availability_ms': t0, 'observation_end_ms': t0 - 1,
                        'vwap_price_display': 60.15, 'delta_fraction': [20, 100],
                        'vwap_fraction': [6020_0000, 100_00], 'grid': [2, 2],
                    }
                if lane == 'daily':
                    return {
                        'status': 'evaluated', 'availability_known': True, 'quality': 'complete',
                        'availability_ms': t0, 'observation_end_ms': t0 - 1,
                        'vwap_price_display': 59.8, 'delta_fraction': [200, 1000],
                        'vwap_fraction': [6_000_000_0000, 100_000_00], 'grid': [2, 2],
                    }
                return None

            db_p = Path(td) / 'c05.sqlite3'
            runtime = rt.C05Runtime(db_p, collector_v4_path=v4_path, native_client=mock_native)
            hub = runtime.hub
            app = wk_mod.C05WorkerLoop(runtime, enable_public_network=True)
            app.runtime.store.commit_handover_plans(bundle_id='b-p3-1', c04_run_id='c04-1', state_revision=1, plans=[p], ts_ms=t0 - 60_000)

            # Dependency discovery must include cross-symbol ETHUSDT 5m, SOLUSDT 5m/15m, OI, index, and V4 benchmark+daily!
            deps = hub.discover_strategy_dependencies(app.runtime.store)
            self.assertIn('ETHUSDT', deps['all_symbols'])
            self.assertIn(('ETHUSDT', '5m'), deps['bar_requirements'])
            self.assertIn(('SOLUSDT', '5m'), deps['bar_requirements'])
            self.assertIn(('SOLUSDT', '15m'), deps['bar_requirements'])
            self.assertIn('SOLUSDT', deps['oi_snapshot_symbols'])
            self.assertIn(('SOLUSDT', '5m'), deps['oi_period_requirements'])
            self.assertIn('benchmark', deps['v4_requirements']['SOLUSDT'])
            self.assertIn('daily', deps['v4_requirements']['SOLUSDT'])

            # Real operational worker run_once() warms up all dependencies and evaluates ALL metrics cleanly!
            with mock.patch.object(hub, 'read_v4_live_card', side_effect=fake_v4_card):
                step_res = app.run_once(now_ms=t0 + 2000)
            self.assertEqual(step_res['execution_authorized'], False)
            view = rt.V2MetricView(hub)
            for m in p['metrics']:
                val = view.metric(m, t0 + 2000)
                self.assertIsNotNone(val, f'metric {m["id"]} was None after real worker run_once()')
            # Confirm cross-bar history works on higher TF (c15 cross check)
            c15_m = [m for m in p['metrics'] if m['id'] == 'c15'][0]
            c_prev = view.cross(c15_m, t0 + 2000, 'above', '50')
            self.assertIsNotNone(c_prev)
            app.close()
            pass  # short-lived connections per tx

            # Restart worker from SQLite -> rediscovers and re-warms all dependencies without losing coverage!
            runtime2 = rt.C05Runtime(db_p, collector_v4_path=v4_path, native_client=mock_native)
            hub2 = runtime2.hub
            app2 = wk_mod.C05WorkerLoop(runtime2, enable_public_network=True)
            with mock.patch.object(hub2, 'read_v4_live_card', side_effect=fake_v4_card):
                app2.run_once(now_ms=t0 + 5000)
            view2 = rt.V2MetricView(hub2)
            atr_m = [m for m in p['metrics'] if m['id'] == 'atr5'][0]
            oic_m = [m for m in p['metrics'] if m['id'] == 'oi_chg'][0]
            self.assertIsNotNone(view2.metric(atr_m, t0 + 5000))
            self.assertIsNotNone(view2.metric(oic_m, t0 + 5000))
            app2.close()
            pass  # short-lived connections per tx

    def test_capability_validation_rejects_retired_basis_and_classifies_readiness(self):
        """Reject retired basis.* / unknown capabilities and classify 4 readiness states (S2-01/S2-04)."""
        # Retired specialist basis.* must fail with structurally_unsupported
        with self.assertRaises(comp.ws1.ContractError) as ctx:
            comp.validate_v2_metric({'id': 'b1', 'capability': 'basis.liquidation_map', 'symbol': 'BTCUSDT', 'params': {}, 'max_age_ms': 60000}, 'metrics.0')
        self.assertEqual(ctx.exception.item['code'], 'structurally_unsupported')

        # Unknown capability fails with structurally_unsupported
        with self.assertRaises(comp.ws1.ContractError) as ctx2:
            comp.validate_v2_metric({'id': 'u1', 'capability': 'custom.magic_signal', 'symbol': 'BTCUSDT', 'params': {}, 'max_age_ms': 60000}, 'metrics.0')
        self.assertEqual(ctx2.exception.item['code'], 'structurally_unsupported')

        hub = rt.SharedEvidenceHub()
        t0 = 1_798_000_000_000
        hub.ingest_tick('BTCUSDT', bid=50000.0, ask=50001.0, last=50000.5, ts_ms=t0)

        s_imm = comp.classify_capability_status({'id': 'px', 'capability': 'live.last', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True}, hub=hub, now_ms=t0 + 1000)
        self.assertEqual(s_imm['status'], 'supported_immediately_available')

        s_warm = comp.classify_capability_status({'id': 'atr', 'capability': 'math.atr', 'symbol': 'BTCUSDT', 'lane': '15m', 'params': {'length': 14}, 'max_age_ms': 1_800_000, 'required': True}, hub=hub, now_ms=t0 + 1000)
        self.assertEqual(s_warm['status'], 'supported_requires_warmup_or_acquisition')

        hub.set_v4_outage(True)
        s_deg = comp.classify_capability_status({'id': 'v4f', 'capability': 'v4.flow_delta_fraction', 'symbol': 'BTCUSDT', 'lane': 'flow', 'params': {}, 'max_age_ms': 600_000, 'required': True}, hub=hub, now_ms=t0 + 1000)
        self.assertEqual(s_deg['status'], 'temporarily_unavailable_or_degraded')

        s_uns = comp.classify_capability_status({'id': 'b1', 'capability': 'basis.heatmap', 'symbol': 'BTCUSDT', 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True}, hub=hub, now_ms=t0 + 1000)
        self.assertEqual(s_uns['status'], 'structurally_unsupported')

    def test_out_of_order_ingestion_guards(self):
        """Delayed quotes, L2, funding, OI, V4, and unclosed bars never overwrite newer snapshots (S2-03)."""
        hub = rt.SharedEvidenceHub()
        t_new = 1_798_000_100_000
        t_old = t_new - 10_000

        # Quote tick
        hub.ingest_tick('BTCUSDT', bid=50000, ask=50001, last=50000.5, mark=50000.4, index=50000.3, ts_ms=t_new)
        hub.ingest_tick('BTCUSDT', bid=49000, ask=49001, last=49000.5, mark=49000.4, index=49000.3, ts_ms=t_old)
        self.assertEqual(hub.latest_tick('BTCUSDT')['last'], 50000.5)
        self.assertEqual(hub.latest_tick('BTCUSDT')['index'], 50000.3)
        # Newer quote omitting mark/index preserves existing mark/index instead of wiping to None!
        hub.ingest_tick('BTCUSDT', bid=50010, ask=50011, last=50010.5, ts_ms=t_new + 1000)
        self.assertEqual(hub.latest_tick('BTCUSDT')['last'], 50010.5)
        self.assertEqual(hub.latest_tick('BTCUSDT')['mark'], 50000.4)
        self.assertEqual(hub.latest_tick('BTCUSDT')['index'], 50000.3)

        # L2 book
        hub.ingest_l2_book('BTCUSDT', {'bids': [[50000, 10]], 'asks': [[50001, 10]]}, observation_ms=t_new, available_ms=t_new)
        hub.ingest_l2_book('BTCUSDT', {'bids': [[48000, 10]], 'asks': [[48001, 10]]}, observation_ms=t_old, available_ms=t_old)
        self.assertEqual(hub.latest_l2('BTCUSDT')['bids'][0][0], 50000)

        # Funding snapshot
        hub.ingest_funding_snapshot('BTCUSDT', last_funding_rate=0.0001, mark_price=50000.0, next_funding_time_ms=t_new + 3600_000, observation_ms=t_new, available_ms=t_new)
        hub.ingest_funding_snapshot('BTCUSDT', last_funding_rate=-0.0005, mark_price=48000.0, next_funding_time_ms=t_old + 3600_000, observation_ms=t_old, available_ms=t_old)
        self.assertAlmostEqual(hub.latest_funding('BTCUSDT')['rate_pct'], 0.01, places=6)

        # OI snapshot
        hub.ingest_oi_snapshot('BTCUSDT', open_interest_qty=2000.0, mark_price=50000.0, observation_ms=t_new, available_ms=t_new)
        hub.ingest_oi_snapshot('BTCUSDT', open_interest_qty=1000.0, mark_price=50000.0, observation_ms=t_old, available_ms=t_old)
        self.assertEqual(hub.latest_oi('BTCUSDT')['oi_quantity'], 2000.0)

        # V4 metrics
        hub.ingest_v4_metrics('BTCUSDT', 'flow', {'flow_delta_fraction': 0.25}, observation_end_ms=t_new, available_ms=t_new)
        hub.ingest_v4_metrics('BTCUSDT', 'flow', {'flow_delta_fraction': -0.99}, observation_end_ms=t_old, available_ms=t_old)
        self.assertEqual(hub.latest_v4('BTCUSDT', 'flow')['values']['flow_delta_fraction'], 0.25)

        # Closed bar cannot be downgraded by delayed developing bar; older bar inserts chronologically!
        hub.ingest_bar('BTCUSDT', '1m', open_time_ms=t_new, close_time_ms=t_new + 59_999, o=50000, h=50100, l=49900, c=50050, closed=True, available_ms=t_new + 60_000)
        hub.ingest_bar('BTCUSDT', '1m', open_time_ms=t_new, close_time_ms=t_new + 59_999, o=50000, h=50010, l=49990, c=50005, closed=False, available_ms=t_new + 65_000)
        self.assertTrue(hub.latest_bar('BTCUSDT', '1m')['closed'])
        self.assertEqual(hub.latest_bar('BTCUSDT', '1m')['c'], 50050.0)
        hub.ingest_bar('BTCUSDT', '1m', open_time_ms=t_new - 60_000, close_time_ms=t_new - 1, o=49900, h=50000, l=49850, c=50000, closed=True, available_ms=t_new)
        hist = hub.bar_history('BTCUSDT', '1m')
        self.assertEqual([b['t'] for b in hist], [t_new - 60_000, t_new])


class TestPackage4DefensiveAndP3Fixes(unittest.TestCase):
    """Package 4 (S2-02, S4-04, S1-01, P3s): Passive touch volume, funding cadence, C04 recovery, P3s."""

    def test_passive_limit_touch_never_falls_back_to_whole_candle_volume(self):
        """Touch-only bar ignores aggregate candle v/qv; fills ONLY with explicit matching level volume (S2-02)."""
        # Touch-only bar (long limit 100.0, bar low=100.0) with HUGE aggregate candle volume but NO level_executed_volume!
        bar_agg_only = {'o': 101.0, 'h': 102.0, 'l': 100.0, 'c': 101.5, 'v': 1_000_000.0, 'qv': 100_000_000.0}
        res1 = sh.evaluate_passive_limit_fill(direction='long', limit_price=100.0, bar=bar_agg_only, min_volume_at_level=10.0)
        self.assertFalse(res1['filled'])
        self.assertEqual(res1['fill_confidence'], 'touch_only_unfilled')

        # Mismatched unit (base vs quote) must ALSO refuse fill!
        bar_bad_unit = dict(bar_agg_only, level_executed_volume=500.0, level_volume_unit='quote')
        res2 = sh.evaluate_passive_limit_fill(direction='long', limit_price=100.0, bar=bar_bad_unit, min_volume_at_level=10.0, volume_unit='base')
        self.assertFalse(res2['filled'])
        self.assertEqual(res2['fill_confidence'], 'touch_only_unfilled')

        # Explicit matching level_executed_volume >= threshold fills cleanly!
        bar_ok = dict(bar_agg_only, level_executed_volume=25.0, level_volume_unit='base')
        res3 = sh.evaluate_passive_limit_fill(direction='long', limit_price=100.0, bar=bar_ok, min_volume_at_level=10.0, volume_unit='base')
        self.assertTrue(res3['filled'])
        self.assertEqual(res3['fill_confidence'], 'simulated_level_volume_threshold')

    def test_c05_funding_cadence_aligns_with_c03_no_silent_8h(self):
        """C05 funding_cadence() never silently defaults omitted symbols to 8h (S4-04)."""
        hub = rt.SharedEvidenceHub()
        # Before fundingInfo fetched
        self.assertEqual(hub.funding_cadence('BTCUSDT'), (None, 'unknown_fundingInfo_not_fetched'))

        # Fetch fundingInfo containing only ETHUSDT (4h); SOLUSDT omitted
        hub.ingest_funding_info([{'symbol': 'ETHUSDT', 'fundingIntervalHours': 4}])
        self.assertEqual(hub.funding_cadence('ETHUSDT'), (4.0, 'verified_from_fundingInfo'))
        self.assertEqual(hub.funding_cadence('SOLUSDT'), (None, 'unverified_omitted_from_fundingInfo'))
        # Explicit opt-in documented fallback works only when requested
        self.assertEqual(
            hub.funding_cadence('SOLUSDT', allow_documented_exchange_default=True),
            (8.0, 'documented_exchange_default_unverified'),
        )
        # Inferred from fundingRate history (4h intervals) overrides omission with verified history inference
        t0 = 1_798_000_000_000
        hub.ingest_funding_rate_history('SOLUSDT', [
            {'fundingTime': t0 - 8 * 3600_000, 'fundingRate': '0.0001'},
            {'fundingTime': t0 - 4 * 3600_000, 'fundingRate': '0.0001'},
            {'fundingTime': t0, 'fundingRate': '0.0001'},
        ])
        self.assertEqual(hub.funding_cadence('SOLUSDT'), (4.0, 'inferred_from_fundingRate_history'))

    def test_c04_recovery_forwards_c05_inbox_dir(self):
        """recover_interrupted_c04() accepts and forwards c05_inbox_dir into reconcile_publication_receipt() (S1-01)."""
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / 'out'
            bdir = out_dir / 'c04_offline_bundle'
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / 'bundle_receipt.json').write_text(json.dumps({'bundle_id': 'b1'}), encoding='utf-8')
            c04_cfg = Path(td) / 'c04_config.json'
            c04_cfg.write_text(json.dumps({
                'run_id': 'r1',
                'output_dir': str(out_dir),
                'registry_path': str(Path(td) / 'state' / 'registry.json'),
            }), encoding='utf-8')
            inbox = Path(td) / 'c05_inbox'
            with mock.patch.object(orch, 'reconcile_publication_receipt', return_value={'status': 'recovered', 'c05_inbox_delivered': True}) as m_rec:
                out = orch.recover_interrupted_c04(c04_cfg, c05_inbox_dir=inbox)
                self.assertEqual(out['status'], 'recovered')
                m_rec.assert_called_once()
                _, kwargs = m_rec.call_args
                self.assertEqual(kwargs.get('c05_inbox_dir'), inbox)

    def test_p3_non_blocking_ws_flush_webhook_overlap_maker_be_and_cooldown_persistence(self):
        """Verify P3s: non-blocking WS flush, webhook overlap guard, maker BE fees, Tier 3 cooldown persistence."""
        with tempfile.TemporaryDirectory() as td:
            t0 = 1_798_000_000_000
            # 1. Non-blocking WS flush + exact accounting on close()
            bw = se.DailyBandwidthLedger(Path(td) / 'bw.sqlite3')
            for i in range(600):
                bw.record_bytes_buffered('native', 120, ts_ms=t0 + i, bytes_basis='measured', note='bookTicker', non_blocking=True)
            bw.close()
            bw2 = se.DailyBandwidthLedger(Path(td) / 'bw.sqlite3')
            summ = bw2.rolling_summary(now_ms=t0 + 2000)
            self.assertEqual(summ['native_rx_bytes'], 600 * 120)
            self.assertEqual(summ['unflushed_bytes'], 0)
            bw2.close()

            # 2. Maker breakeven_plus_fees uses actual maker entry (2 bps) + taker exit (5 bps) + offset (2 bps) = 9 bps!
            db_p = Path(td) / 'c05.sqlite3'
            runtime = rt.C05Runtime(db_p)
            p = _plan(
                'b-p4-1', 'opp1', 'BTCUSDT', t0,
                order_type='limit', region_low=100.0, region_high=100.0, inv_level=95.0, stop_level=95.0, target_level=120.0,
                mgmt=[{'id': 'be1', 'action': 'MOVE_PROTECTION', 'target': 'breakeven_plus_fees', 'offset_bps': 2.0,
                       'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '105'}}],
            )
            res = runtime.store.commit_handover_plans(bundle_id='b-p4-1', c04_run_id='c04-1', state_revision=1, plans=[p], ts_ms=t0)
            pid = res['plan_ids'][0]
            runtime.shadow.open_or_fill_position(
                plan_id=pid, event_id='fill-be', fill_price=100.0, fill_notional_usd=5000.0,
                target_notional_usd=5000.0, stop_level=95.0, is_maker=True, maker_bps=2.0, taker_bps=5.0, ts_ms=t0 + 1000,
            )
            runtime.hub.ingest_tick('BTCUSDT', bid=105.0, ask=105.2, last=105.1, ts_ms=t0 + 2000)
            runtime.tier1.step(now_ms=t0 + 2000)
            pos = runtime.store.list_positions(status='OPEN')[0]
            # Maker entry 2 bps + taker exit 5 bps + offset 2 bps = 9 bps -> 100 * 1.0009 = 100.09 (NOT 100.12!)
            self.assertAlmostEqual(pos['stop_level'], 100.09, places=6)

            # 3. Tier 3 wake cooldowns persist across C05Runtime restarts!
            p_pre = _plan('b-p4-2', 'opp_cd', 'ETHUSDT', t0, region_low=2000.0, region_high=2010.0, inv_level=1950.0, stop_level=1950.0, target_level=2150.0)
            res_cd = runtime.store.commit_handover_plans(bundle_id='b-p4-2', c04_run_id='c04-2', state_revision=2, plans=[p_pre], ts_ms=t0)
            pid_cd = res_cd['plan_ids'][0]
            runtime.hub.ingest_tick('ETHUSDT', bid=2005.0, ask=2006.0, last=2005.5, ts_ms=t0 + 5000)
            prep = runtime.tier3.prepare_async_consultation(pid_cd, reason='reassess', episode_key='ep-cd', now_ms=t0 + 5000)
            self.assertTrue(prep['ready'])
            runtime.tier3.commit_async_consultation(
                plan_id=pid_cd, budget_id=prep['budget_id'], snapshot=prep['snapshot'],
                response={'action': 'confirm_qualitative', 'verdict': 'confirm', 'reason': 'still valid'},
                episode_key='ep-cd', dispatched_ms=t0 + 5000, price_at_dispatch=2005.5, now_ms=t0 + 5100,
            )
            runtime2 = rt.C05Runtime(db_p)
            self.assertIn(pid_cd, runtime2.tier3._last_wake_by_plan)
            throttled, why = runtime2.tier3.should_throttle_wake(runtime2.store.get_plan(pid_cd), episode_key='ep-cd', price=2005.6, now_ms=t0 + 6000)
            self.assertTrue(throttled)
            self.assertEqual(why, 'episode_dedup_cooldown')
            pass  # short-lived connections per tx

            # 4. Concurrent webhook overlap guard deduplicates identical in-flight request dispatch!
            rt_wh = rt.C05Runtime(Path(td) / 'c05_wh.sqlite3')
            app = wk_mod.C05WorkerLoop(rt_wh, webhook_url='https://example.invalid/hook', webhook_secret='sec', agent_id='agent-test-rc3')
            gate = threading.Event()
            entered = threading.Event()
            call_count = [0]

            def slow_notify(*args, **kwargs):
                call_count[0] += 1
                entered.set()
                gate.wait(timeout=2.0)
                return {'delivered': True, 'status': 200}

            req_obj = {'request_id': 'hreq-overlap-1', 'kind': 'tier2_shock', 'priority': 'P0', 'plan_id': None}
            with mock.patch.object(app, '_notify_webhook', side_effect=slow_notify):
                first_ok = app._dispatch_webhook(req_obj, now_ms=t0)
                self.assertTrue(first_ok)
                self.assertTrue(entered.wait(timeout=2.0))
                # Second concurrent dispatch for the same request_id must be skipped cleanly!
                second_ok = app._dispatch_webhook(req_obj, now_ms=t0 + 10)
                self.assertFalse(second_ok)
                gate.set()
            app.close()
            self.assertEqual(call_count[0], 1)
            pass  # short-lived connections per tx


if __name__ == '__main__':
    unittest.main()
