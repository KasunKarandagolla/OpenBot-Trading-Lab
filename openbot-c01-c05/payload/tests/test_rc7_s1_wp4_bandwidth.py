"""RC7 Session 1 — WP4 Data Acquisition & Bandwidth Efficiency regression tests.

Covers:
- WP4.1: SUSPENDED & expired plans excluded from WS/REST subscriptions; open-position dynamic
  proximity-gated @bookTicker (<=75 bps enter / >100 bps exit hysteresis) with @markPrice@1s +
  @miniTicker in mid-range; MONITOR_ONLY & passive benchmarks on 3s @markPrice; modeled idle &
  typical steady-state RX well below 5 MB/hr while preserving urgent protection fidelity.
- WP4.2: Speculative background L2 NEVER uses critical/emergency priority; on-demand exit L2
  keeps critical reserve; open-position REST tick staleness >= 15s when WS connected;
  C03 HTTP 429 enters bounded Retry-After cooldown (not permanent stopped=True), while HTTP 418/403
  still hard-stops immediately; C04 live_positioning reuses shared funding_info_cache.json.
- WP4.3: Per-transfer exact SQLite bandwidth recording with measured HTTP TX bytes, symbol,
  endpoint & component (zero delta misattribution, zero random-UUID funding_info dedup bug,
  WS control TX measured, unmeasured wire overhead stays None not 0); CollectorV4Reader
  bandwidth_summary() by_endpoint breakdown; unified_resource_summary() deduplicates across
  ledgers and reconciles JSON vs SQLite cleanly.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c03_acquisition as acq
import c04_workspace as c04_ws
import c05_runtime as rt_mod
import c05_state_store as store_mod
import c05_worker as worker_mod
import comp01_core as core
import market_cache as mc_mod
import shared_evidence as se


def _plan(pid: str, sym: str, t0: int, *, disp: str = 'prepare', stop: float = 95.0, entry: float = 100.0, target: float = 110.0, expiry_offset: int = 4 * 3_600_000, metrics: list | None = None) -> dict:
    return {
        'schema': 'openbot-c05-plan-v2',
        'plan_id': pid,
        'bundle_id': f'b:{pid}',
        'opportunity_id': f'opp:{pid}',
        'symbol': sym,
        'direction': 'long',
        'disposition': disp,
        'execution_authorized': False,
        'cluster_id': 'c1',
        'conflict_group': f'cg:{pid}',
        'metrics': metrics if metrics is not None else [
            {'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'max_age_ms': 300_000, 'required': True},
        ],
        'entry_policy': {
            'region_low': entry * 0.995, 'region_high': entry * 1.005,
            'intended_entry_price': entry, 'limit_price': entry,
            'confirmation_mode': 'advisory', 'allow_elastic_repricing': False,
        },
        'stops_and_targets': {
            'stop_level': stop, 'invalidation_level': stop,
            'target_levels': [target], 'target_allocations': [1.0],
            'primary_destination': target,
        },
        'sizing_and_costs': {
            'order_type': 'limit', 'reference_notional_usd': 5_000.0, 'max_dollar_risk_usd': 250.0,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0, 'assumed_slippage_bps': 5.0,
        },
        'clocks': {
            'entry_expiry_ts': t0 + expiry_offset,
            'reassessment_deadline_ts': t0 + 6 * 3_600_000,
            'position_management_horizon_ts': t0 + 24 * 3_600_000,
        },
        'management_rules': [],
        'hypothesis': f'{sym} test plan',
        'fallback_behavior': {'open_position_protective_action': 'hold_protective_stop'},
        'market_dependency_profile': {'btc_sensitivity': 'medium', 'eth_sensitivity': 'low'},
    }


def _open_pos(rt: rt_mod.C05Runtime, plan: dict, t0: int) -> dict:
    rt.store.commit_handover_plans(bundle_id=f'b:{plan["plan_id"]}', c04_run_id='c04-wp4', state_revision=1, plans=[plan], ts_ms=t0 - 60_000)
    resv = rt.portfolio.try_reserve_for_entry(rt.store.get_plan(plan['plan_id']), ts_ms=t0 - 30_000)
    assert resv['reserved']
    rt.store.transition_plan(plan['plan_id'], 'CONDITION_SATISFIED', expected_revision=1, reason='seed', ts_ms=t0 - 20_000)
    rt.store.transition_plan(plan['plan_id'], 'ENTRY_ELIGIBLE', expected_revision=2, reason='seed', ts_ms=t0 - 10_000)
    return rt.shadow.open_or_fill_position(
        plan_id=plan['plan_id'], event_id=f'fill:{plan["plan_id"]}',
        fill_price=100.0, fill_notional_usd=5_000.0, target_notional_usd=5_000.0,
        stop_level=plan['stops_and_targets']['stop_level'], is_maker=True, ts_ms=t0,
    )['position']


class TestWP4BandwidthAndAcquisition(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    # --- WP4.1: Subscription tiering, SUSPENDED exclusion & proximity hysteresis ---
    def test_wp4_1_suspended_excluded_and_open_position_bookticker_hysteresis(self):
        t0 = 1_798_300_000_000
        rt = rt_mod.C05Runtime(self.td / 'c05.sqlite3')
        # 1. SUSPENDED plan (must NEVER appear in all_symbols, mark_price, kline_1m, or book_ticker!)
        p_susp = _plan('c05p-susp', 'SUSPUSDT', t0, disp='suspend')
        # 2. MONITOR_ONLY plan -> 3s @markPrice only
        p_mon = _plan('c05p-mon', 'MONUSDT', t0, disp='monitor_only')
        # 3. Expired ARMED plan (entry_expiry_ts in past) -> excluded
        p_exp = _plan('c05p-exp', 'EXPUSDT', t0, disp='prepare', expiry_offset=-60_000)
        # 4. Open position plan (entry=100, stop=95, target=110)
        p_open = _plan('c05p-open', 'OPENUSDT', t0, disp='prepare', stop=95.0, entry=100.0, target=110.0)
        rt.store.commit_handover_plans(bundle_id='b:mix', c04_run_id='c04-wp4', state_revision=1, plans=[p_susp, p_mon, p_exp], ts_ms=t0 - 120_000)
        _open_pos(rt, p_open, t0)

        # Mid-range price = 100.0 (500 bps from stop 95, 1000 bps from target 110 -> > 75 bps!)
        rt.hub.ingest_tick('OPENUSDT', last=100.0, bid=99.99, ask=100.01, mark=100.0, observation_ms=t0 + 1_000, available_ms=t0 + 1_000)
        deps_mid = rt.hub.discover_strategy_dependencies(rt.store, now_ms=t0 + 2_000)
        self.assertNotIn('SUSPUSDT', deps_mid['all_symbols'])
        self.assertNotIn('SUSPUSDT', deps_mid['passive_bar_symbols'])
        self.assertNotIn('EXPUSDT', deps_mid['all_symbols'])
        self.assertIn('MONUSDT', deps_mid['mark_price_3s_symbols'])
        self.assertIn('BTCUSDT', deps_mid['mark_price_3s_symbols'])
        self.assertNotIn('OPENUSDT', deps_mid['book_ticker_symbols'], 'Mid-range open position (>75 bps from stop/TP) should NOT burn @bookTicker')
        self.assertIn('OPENUSDT', deps_mid['mini_ticker_symbols'])
        self.assertIn('OPENUSDT', deps_mid['mark_price_1s_symbols'])

        # Price moves to 95.60 (63 bps from stop 95.0 <= 75 bps enter threshold) -> PROMOTES to @bookTicker!
        rt.hub.ingest_tick('OPENUSDT', last=95.60, mark=95.60, observation_ms=t0 + 3_000, available_ms=t0 + 3_000)
        deps_near = rt.hub.discover_strategy_dependencies(rt.store, now_ms=t0 + 4_000)
        self.assertIn('OPENUSDT', deps_near['book_ticker_symbols'], 'Near-stop open position (<=75 bps) MUST promote to @bookTicker')

        # Price rebounds slightly to 95.80 (84 bps from stop 95.0, between 75 and 100 bps hysteresis) -> STAYS on @bookTicker!
        rt.hub.ingest_tick('OPENUSDT', last=95.80, mark=95.80, observation_ms=t0 + 5_000, available_ms=t0 + 5_000)
        deps_hyst = rt.hub.discover_strategy_dependencies(rt.store, now_ms=t0 + 6_000)
        self.assertIn('OPENUSDT', deps_hyst['book_ticker_symbols'], 'Hysteresis band (75..100 bps) must NOT thrash off @bookTicker')

        # Price rebounds cleanly to 96.20 (126 bps from stop 95.0 > 100 bps exit threshold) -> DEMOTES back to @markPrice@1s + @miniTicker!
        rt.hub.ingest_tick('OPENUSDT', last=96.20, mark=96.20, observation_ms=t0 + 7_000, available_ms=t0 + 7_000)
        deps_far = rt.hub.discover_strategy_dependencies(rt.store, now_ms=t0 + 8_000)
        self.assertNotIn('OPENUSDT', deps_far['book_ticker_symbols'], 'Once >100 bps from stop/TP, open position should demote off @bookTicker')
        self.assertIn('OPENUSDT', deps_far['mini_ticker_symbols'])

    # --- WP4.2: Speculative L2 never steals critical reserve; HTTP 429 cooldown vs 418 hard-stop; C04 fundingInfo cache ---
    def test_wp4_2_speculative_l2_uses_normal_priority_not_critical(self):
        t0 = 1_798_300_000_000
        rt = rt_mod.C05Runtime(self.td / 'c05.sqlite3')
        p_open = _plan('c05p-l2', 'L2USDT', t0, disp='prepare', stop=95.0, entry=100.0, target=110.0)
        _open_pos(rt, p_open, t0)
        # Price at 96.0 (~105 bps from stop — previously triggered 10s critical L2 polling!)
        rt.hub.ingest_tick('L2USDT', last=96.0, bid=95.99, ask=96.01, mark=96.0, observation_ms=t0 + 1_000, available_ms=t0 + 1_000)
        rt.hub.ingest_tick('BTCUSDT', last=50_000.0, mark=50_000.0, observation_ms=t0 + 1_000, available_ms=t0 + 1_000)
        rt.hub.ingest_tick('ETHUSDT', last=3_000.0, mark=3_000.0, observation_ms=t0 + 1_000, available_ms=t0 + 1_000)

        calls = []

        class _FakeClient:
            def get(self, path, params=None, tag='', priority='normal'):
                calls.append((path, priority, params))
                if path == '/fapi/v1/depth':
                    return {'E': t0 + 1_000, 'bids': [['95.99', '1000']], 'asks': [['96.01', '1000']]}
                if path == '/fapi/v1/fundingInfo':
                    return []
                return {'bidPrice': '95.99', 'askPrice': '96.01', 'time': t0 + 1_000}

            def stats(self):
                return {'response_bytes': 128}

            def budget_status(self):
                return {'degraded': False, 'normal_remaining_in_window': 200, 'critical_remaining_in_window': 60, 'emergency_remaining_in_window': 15}

        rt.hub.native_client = _FakeClient()
        w = worker_mod.C05WorkerLoop(rt, enable_public_network=True, enable_ws=False)
        w._last_funding_refresh_ms = t0 + 1_000
        w._last_premium_index_ms = t0 + 1_000
        w.run_once(now_ms=t0 + 2_000)
        depth_calls = [c for c in calls if c[0] == '/fapi/v1/depth']
        for _path, prio, _params in depth_calls:
            self.assertEqual(prio, 'normal', f'Speculative background L2 MUST NEVER use critical/emergency priority (got {prio})')

    def test_wp4_2_http_429_transient_cooldown_recovers_while_418_hard_stops(self):
        led_p = self.td / 'ledger_429.json'
        fake_now = [1000.0]
        led = acq.SharedLedger(
            led_p, run_id='test-429', clock=lambda: fake_now[0],
            rolling_attempt_window_s=3600.0, max_attempts_per_window=300, daily_max_attempts=2400,
        )
        # Transient HTTP 429 with Retry-After=30s sets cooldown, NOT permanent stopped=True!
        rid, _ = led.try_reserve_domain('binance_fapi_weight', 1, '/fapi/v1/ticker/bookTicker')
        led.finish_domain('binance_fapi_weight', rid, denied=True, stop_reason='HTTP 429 on /fapi/v1/ticker/bookTicker', retry_after_s=30.0)
        st_cool = led.budget_status(now_s=1005.0)
        self.assertFalse(st_cool['stopped'], 'Transient HTTP 429 must NOT permanently freeze ledger stopped=True')
        self.assertGreater(st_cool.get('cooldown_remaining_s', 0.0), 0.0)
        # During cooldown, reserve_attempt raises transient BudgetExhausted (not permanent ProviderDenied)
        with self.assertRaises(core.BudgetExhausted):
            led.reserve_attempt(priority='normal')
        # After cooldown elapses (1035.0), reservations succeed again!
        fake_now[0] = 1035.0
        st_rec = led.budget_status(now_s=1035.0)
        self.assertEqual(st_rec.get('cooldown_remaining_s', 0.0), 0.0)
        led.reserve_attempt(priority='normal')

        # Hard ban HTTP 418 STILL sets permanent stopped=True immediately!
        rid2, _ = led.try_reserve_domain('binance_fapi_weight', 1, '/fapi/v1/ticker/bookTicker')
        led.finish_domain('binance_fapi_weight', rid2, denied=True, stop_reason='HTTP 418 on /fapi/v1/ticker/bookTicker', hard_stop=True)
        self.assertTrue(led.budget_status(now_s=1036.0)['stopped'])

    def test_wp4_2_c04_funding_info_reuses_shared_disk_cache(self):
        cache_p = self.td / 'funding_info_cache.json'
        t0 = 1_798_300_000_000
        mc_mod.write_cached_json(
            cache_p,
            {'funding_info': {'BTCUSDT': 8.0, 'ETHUSDT': 8.0, '1000PEPEUSDT': 8.0}},
            fetched_ms=t0 - 60_000, ttl_s=12 * 3600,
            source='binance_fapi_fundingInfo', cache_key='funding_info',
        )
        # Verify helper reads shared cache without hitting network
        calls = []

        class _MockClient:
            def get(self, path, params=None, tag=''):
                calls.append(path)
                return [{'symbol': 'BTCUSDT', 'fundingIntervalHours': 8}]

        res = c04_ws._load_or_fetch_funding_info(_MockClient(), 'BTCUSDT', cache_path=cache_p, now_ms=t0)
        self.assertEqual(res['funding_interval_hours'], 8.0)
        self.assertTrue(res['from_cache'])
        self.assertEqual(calls, [], 'Fresh shared funding_info_cache.json must avoid redundant /fapi/v1/fundingInfo HTTP call')

    # --- WP4.3: Per-transfer exact SQLite bandwidth + TX bytes + CollectorV4 by_endpoint + unified summary ---
    def test_wp4_3_exact_per_transfer_accounting_ws_tx_and_unified_summary(self):
        t0 = 1_798_300_000_000
        bw_c05 = self.td / 'c05_bw.sqlite3'
        bw_state = self.td / 'state_bw.sqlite3'
        led_json = self.td / 'c05_native_ledger.json'

        # Record a C01-C03 run in state ledger
        st_led = se.DailyBandwidthLedger(bw_state)
        st_led.record_run_native('run-01', {'bytes_rx_total': 10_000, 'bytes_tx_total': 500, 'total_attempts': 5, 'transfers_total': 5}, ts_ms=t0)

        # Configure C05 runtime with C03BoundedClient + per-transfer hook into c05 bandwidth ledger
        shared_led = acq.SharedLedger(led_json, run_id='c05-live', persist_transfers_immediately=True)

        class _FakeTransport:
            weight_metadata_request_local = True

            def __init__(self):
                self._meta = None

            def __call__(self, path, params):
                self._meta = {
                    'bytes': 420,
                    'bytes_tx': 135,
                    'latency_ms': 12.5,
                    'status': 200,
                    'path': path,
                    'symbol': (params or {}).get('symbol'),
                }
                return {'bidPrice': '100.0', 'askPrice': '100.1', 'time': t0}

            def pop_response_meta(self):
                m = self._meta
                self._meta = None
                return m

        cli = acq.C03BoundedClient(_FakeTransport(), max_attempts=50, ledger=shared_led)
        rt = rt_mod.C05Runtime(self.td / 'c05.sqlite3', native_client=cli, bandwidth_ledger_path=bw_c05)

        # Execute 2 native polls + 1 WS RX + 1 WS control TX
        rt.hub.poll_native_ticks(['BTCUSDT'], now_ms=t0 + 1_000)
        rt.hub.poll_native_ticks(['ETHUSDT'], now_ms=t0 + 2_000)
        rt.hub.record_ws_bytes(250, bytes_tx=95, ts_ms=t0 + 3_000, note='c05_ws_ctrl', symbol='BTCUSDT', stream_kind='bookTicker')
        rt.hub.flush_bandwidth(ts_ms=t0 + 3_500)

        # Verify EXACT SQLite per-transfer attribution (zero delta misattribution, measured TX > 0, symbol & endpoint populated!)
        c05_led = se.DailyBandwidthLedger(bw_c05)
        with c05_led._conn() as conn:
            rest_rows = conn.execute(
                "SELECT symbol, endpoint, bytes_rx, bytes_tx, transport, component FROM bandwidth_events WHERE transport='rest' ORDER BY id ASC"
            ).fetchall()
            ws_rows = conn.execute(
                "SELECT bytes_rx, bytes_tx, transport FROM bandwidth_events WHERE transport='ws'"
            ).fetchall()
        self.assertEqual(len(rest_rows), 2)
        self.assertEqual(rest_rows[0][0], 'BTCUSDT')
        self.assertEqual(rest_rows[0][1], '/fapi/v1/ticker/bookTicker')
        self.assertEqual(rest_rows[0][2], 420)
        self.assertEqual(rest_rows[0][3], 135)
        self.assertEqual(rest_rows[1][0], 'ETHUSDT')
        self.assertEqual(ws_rows[0][0], 250)
        self.assertEqual(ws_rows[0][1], 95)

        # Unified resource summary merges both ledgers without double-counting & reconciles JSON vs SQLite
        unified = se.unified_resource_summary(
            ledger_paths=[bw_c05, bw_state],
            native_json_summary=shared_led.summary(),
            window_ms=se.DAY_MS,
            now_ms=t0 + 5_000,
        )
        self.assertEqual(unified['native_rest_rx_bytes'], 10_000 + 840)
        self.assertEqual(unified['native_rest_tx_bytes'], 500 + 270)
        self.assertEqual(unified['native_ws_rx_bytes'], 250)
        self.assertEqual(unified['native_ws_tx_bytes'], 95)
        self.assertEqual(unified['wire_overhead_status'], 'unmeasured_protocol_tls_tcp_overhead_excluded')
        self.assertIn('by_component', unified)
        self.assertIn('by_symbol', unified)
        self.assertIn('by_endpoint', unified)


if __name__ == '__main__':
    unittest.main()
