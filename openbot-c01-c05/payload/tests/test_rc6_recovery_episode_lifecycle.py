"""Offline-recovery / tier2_shock episode lifecycle regression suite.

Reproduces the live feedback loop observed against 03714e4 (repeated unresolved gap
generating P1 consultations every ~3-30s, advancing regime_revision 4->15, and
consuming newly refilled critical REST capacity) and verifies:
1. Exhausted-budget recovery (normal=0, critical>0 -> non-position skips REST,
   open-position still uses critical, Tier 1 stop stays active, zero regime bumps).
2. Repeated identical gaps (7 retries with noisy sub-threshold BTC/ETH moves ->
   exactly 1 origin-deduped coverage_uncertainty request even after completion,
   0 regime_revision bumps, genuine bulletin preserved, exponential backoff).
3. Partial recovery (already-verified BTCUSDT and half-recovered WLDUSDT spans
   are NOT re-fetched; progress resets no-progress backoff counter).
4. WS reconnects inside persisted backoff do NOT re-trigger recovery or REST calls.
5. Worker restarts load persisted episode state, honor backoff, and keep origin dedup.
6. New material market shock during an unresolved gap bumps regime_revision once
   per direction/severity bucket and re-escalates cleanly on reversal or worsening.
7. Successful recovery closure advances watermarks, clears unresolved intervals,
   closes the episode, and allows a future fresh gap to open normally.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
RT = ROOT / 'runtime'
TS = Path(__file__).resolve().parent
for p in (str(RT), str(TS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import c05_runtime as rt
import c05_worker as wk
from test_rc6_live_corrective_patch import _commit_plans, _make_plan


def _bars(start_ms: int, count: int, *, o: float = 100.0, c: float = 100.0, h: float | None = None, l: float | None = None, step_ms: int = 60_000, source: str = 'binance_fapi_rest'):
    out = []
    for i in range(count):
        ot = start_ms + i * step_ms
        ct = ot + step_ms - 1
        bo = o if i == 0 else c
        bc = c
        bh = h if h is not None else max(bo, bc) + 0.1
        bl = l if l is not None else min(bo, bc) - 0.1
        out.append({
            't': ot, 'ct': ct, 'interval_ms': step_ms,
            'o': bo, 'h': bh, 'l': bl, 'c': bc,
            'v': 10.0, 'qv': 1000.0, 'closed': True, 'source': source,
        })
    return out


class _BudgetStubClient:
    def __init__(self, *, normal_rem: int = 0, critical_rem: int = 10, stopped: bool = False, bar_fn=None):
        self.normal_rem = normal_rem
        self.critical_rem = critical_rem
        self.stopped = stopped
        self.bar_fn = bar_fn
        self.calls: list[dict] = []

    def budget_status(self, now_s=None):
        return {
            'stopped': self.stopped,
            'normal_remaining_in_window': self.normal_rem,
            'critical_remaining_in_window': self.critical_rem,
            'emergency_remaining_in_window': 5,
        }

    def get(self, path, params=None, tag='', priority='normal'):
        p = dict(params or {})
        self.calls.append({'path': path, 'params': p, 'tag': tag, 'priority': priority})
        if priority == 'normal':
            if self.stopped or self.normal_rem <= 0:
                raise RuntimeError('budget_exhausted:normal')
            self.normal_rem -= 1
        elif priority == 'critical':
            if self.stopped or self.critical_rem <= 0:
                raise RuntimeError('budget_exhausted:critical')
            self.critical_rem -= 1
        if path == '/fapi/v1/klines' and callable(self.bar_fn):
            return self.bar_fn(p['symbol'], int(p['startTime']), int(p['endTime']))
        return []

    def stats(self):
        return {'response_bytes': len(self.calls) * 200, 'bytes_rx_total': len(self.calls) * 200}


def _raw_kline_rows(start_ms: int, count: int, *, o: float = 100.0, c: float = 100.0, step_ms: int = 60_000):
    rows = []
    for i in range(count):
        ot = start_ms + i * step_ms
        ct = ot + step_ms - 1
        bo = o if i == 0 else c
        bc = c
        rows.append([
            ot, str(bo), str(max(bo, bc) * 1.001), str(min(bo, bc) * 0.999), str(bc),
            '10.0', ct, '1000.0', 5, '5.0', '500.0', '0',
        ])
    return rows


class RecoveryEpisodeLifecycleTests(unittest.TestCase):
    def test_exhausted_budget_protects_critical_and_defers_non_position_retries(self):
        t0 = (1_800_000_000_000 // 60_000) * 60_000
        t_gap = t0 + 10 * 60_000
        with tempfile.TemporaryDirectory() as td:
            cli = _BudgetStubClient(normal_rem=0, critical_rem=5)
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', native_client=cli)
            w = wk.C05WorkerLoop(app, agent_id='agent-rec-budget')
            try:
                p_pre = _make_plan(bundle_id='b-b1', opp_id='wld_pre', symbol='WLDUSDT', dec_ms=t0 - 60_000,
                                   rlo=0.25, rhi=0.27, limit_price=0.26, stop_level=0.28, inv_level=0.28,
                                   target_levels=(0.22,), max_chase=0.23, risk_usd=200.0)
                p_open = _make_plan(bundle_id='b-b1', opp_id='hype_open', symbol='HYPEUSDT', dec_ms=t0 - 60_000,
                                    direction='short', rlo=20.0, rhi=21.0, limit_price=20.5, stop_level=22.0, inv_level=22.0,
                                    target_levels=(17.0,), max_chase=18.0, risk_usd=200.0)
                pids = _commit_plans(app, [p_pre, p_open], bundle_id='b-b1', ts_ms=t0 - 60_000)['plan_ids']
                app.shadow.open_or_fill_position(
                    plan_id=pids[1], event_id='fill-hype', fill_price=20.5, fill_notional_usd=2000.0,
                    target_notional_usd=2000.0, stop_level=22.0, is_maker=True, ts_ms=t0 - 30_000,
                )
                app.store.set_meta('last_seen_ms', t0, ts_ms=t0)

                rec = w.recover_if_gap(now_ms=t_gap)
                self.assertTrue(rec['budget_deferred'])
                self.assertEqual(rec['episode']['status'], 'open')
                # Non-position WLDUSDT, BTCUSDT, ETHUSDT MUST skip REST completely; only open-position HYPEUSDT uses critical!
                kline_calls = [c for c in cli.calls if c['path'] == '/fapi/v1/klines']
                called_syms = {c['params']['symbol'] for c in kline_calls}
                self.assertEqual(called_syms, {'HYPEUSDT'})
                self.assertTrue(all(c['priority'] == 'critical' for c in kline_calls))
                self.assertGreaterEqual(rec['episode']['next_retry_ms'] - t_gap, 120_000)
                # Coverage uncertainty MUST NOT bump regime_revision
                self.assertEqual(app.store.current_regime_revision(), 0)
                # Deterministic Tier 1 stop protection still closes HYPEUSDT immediately on a live stop breach!
                app.hub.ingest_tick('HYPEUSDT', last=22.1, bid=22.05, ask=22.15, observation_ms=t_gap + 1000, available_ms=t_gap + 1000)
                t1 = app.step_tick(now_ms=t_gap + 1000, auto_consult_wakes=False)
                self.assertTrue(any(a.get('action') == 'stop_exit' for a in t1['actions']))
                self.assertEqual(app.store.get_plan(pids[1])['state'], 'SIM_CLOSED')
            finally:
                w.close()

    def test_repeated_identical_gaps_reconnects_and_restarts_dedup_at_origin(self):
        t0 = (1_800_000_000_000 // 60_000) * 60_000
        t_gap = t0 + 10 * 60_000
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            app = rt.C05Runtime(db)
            w = wk.C05WorkerLoop(app, agent_id='agent-rec-dedup')
            try:
                p = _make_plan(bundle_id='b-d1', opp_id='wld1', symbol='WLDUSDT', dec_ms=t0 - 60_000,
                               rlo=0.25, rhi=0.27, limit_price=0.26, stop_level=0.28, inv_level=0.28,
                               target_levels=(0.22,), max_chase=0.23, risk_usd=200.0)
                _commit_plans(app, [p], bundle_id='b-d1', ts_ms=t0 - 60_000)
                app.store.set_meta('last_seen_ms', t0, ts_ms=t0)

                # Seed a genuine prior market shock bulletin (rev 1) to verify coverage reviews NEVER overwrite it!
                gen_rev = app.store.register_market_shock('Prior genuine BTC -280 bps shock', detected_ms=t0 - 120_000)
                app.store.publish_market_bulletin(gen_rev, {'regime_revision': gen_rev, 'what_changed': 'genuine_shock'}, published_ms=t0 - 119_000)

                # 7 repeated unresolved gaps with noisy sub-threshold BTC/ETH moves (reproducing rev 4->10 live loop)
                noisy = [(1.1, -6.2), (1.1, -6.2), (3.0, -2.3), (-3.1, -7.5), (0.1, -2.1), (13.5, 5.9), (19.2, 12.1)]
                for i, (bm, em) in enumerate(noisy):
                    t_cur = t_gap + i * 30_000
                    # Small incomplete bars (only 1 min covered -> incomplete_coverage, sub-threshold bps)
                    b_in = {
                        'BTCUSDT': _bars(t0, 1, o=50000.0, c=50000.0 * (1.0 + bm / 10_000.0)),
                        'ETHUSDT': _bars(t0, 1, o=1600.0, c=1600.0 * (1.0 + em / 10_000.0)),
                        'WLDUSDT': [],
                    }
                    rec = w.recover_if_gap(now_ms=t_cur, bars_by_symbol=b_in)
                    self.assertEqual(rec['tier2_reason'], 'incomplete_benchmark_coverage')
                    if i == 0:
                        self.assertIsNotNone(rec['tier2_action'])
                        # Complete the first coverage_uncertainty request — subsequent retries MUST STILL suppress!
                        rid0 = rec['tier2_action']['request_id']
                        c0 = app.store.claim_host_request(rid0, claimant='jackal', ts_ms=t_cur + 100)
                        w.submit_host_response(
                            rid0,
                            {'what_changed': 'coverage_note_only', 'why_it_matters': 'waiting_for_rest', 'per_plan_routing': {}},
                            expected_claim_epoch=c0['claim_epoch'], now_ms=t_cur + 200,
                        )
                    else:
                        self.assertIsNone(rec['tier2_action'])

                # Exactly 1 tier2_shock (coverage_uncertainty) request created; regime_revision UNCHANGED at 1; genuine bulletin intact!
                all_t2 = app.store.list_host_requests(statuses=('pending', 'claimed', 'response_queued', 'completed'), kind='tier2_shock')
                self.assertEqual(len(all_t2), 1)
                self.assertEqual(all_t2[0]['packet']['event_kind'], 'coverage_uncertainty')
                self.assertFalse(all_t2[0]['packet']['regime_revision_bumped'])
                self.assertEqual(app.store.current_regime_revision(), gen_rev)
                self.assertEqual(app.store.latest_bulletin()['bulletin']['what_changed'], 'genuine_shock')
                self.assertEqual(app.store.get_meta('last_coverage_uncertainty_bulletin')['what_changed'], 'coverage_note_only')

                # Backoff grew exponentially (capped at 900s)
                ep = app.store.get_meta('offline_recovery_episode_state')
                self.assertEqual(ep['consecutive_no_progress'], 6)
                self.assertEqual(ep['next_retry_ms'] - (t_gap + 6 * 30_000), 900_000)

                # WS reconnects inside persisted backoff window do NOT invoke recover_if_gap!
                w._ws_client = SimpleNamespace(
                    reconnect_count=5,
                    stop=lambda: None,
                    ws_health=lambda **kw: {'healthy': True, 'public_connected': True, 'market_connected': True, 'silent_streams': [], 'book_ticker_frames_received': 1, 'mark_price_frames_received': 1, 'kline_frames_received': 0},
                )
                w._last_ws_reconnect_seen = 0
                w._startup_recovery_checked = True
                step_ws = w.run_once(now_ms=t_gap + 6 * 30_000 + 5_000)
                self.assertIsNone(step_ws['offline_recovery'])
            finally:
                w.close()

            # Worker restart loads persisted episode state, STILL honors backoff and origin dedup!
            app2 = rt.C05Runtime(db)
            w2 = wk.C05WorkerLoop(app2, agent_id='agent-rec-dedup')
            try:
                step_restart = w2.run_once(now_ms=t_gap + 6 * 30_000 + 10_000)
                self.assertIsNone(step_restart['offline_recovery'])
                # Even once backoff expires after restart, NO duplicate coverage_uncertainty request is created!
                rec_after = w2.recover_if_gap(
                    now_ms=t_gap + 6 * 30_000 + 901_000,
                    bars_by_symbol={'BTCUSDT': [], 'ETHUSDT': [], 'WLDUSDT': []},
                )
                self.assertIsNone(rec_after['tier2_action'])
                all_t2_after = app2.store.list_host_requests(statuses=('pending', 'claimed', 'response_queued', 'completed'), kind='tier2_shock')
                self.assertEqual(len(all_t2_after), 1)
                self.assertEqual(app2.store.current_regime_revision(), gen_rev)
            finally:
                w2.close()

    def test_partial_recovery_skips_verified_symbols_and_closes_cleanly(self):
        t0 = (1_800_000_000_000 // 60_000) * 60_000
        t_mid = t0 + 5 * 60_000
        t_end = t0 + 10 * 60_000
        stage = {'n': 1}

        def _bar_fn(sym, s_ms, e_ms):
            if stage['n'] == 1:
                # Attempt 1: BTC & ETH complete [t0, t_end]; WLD only returns first half [t0, t_mid]
                if sym in ('BTCUSDT', 'ETHUSDT'):
                    return _raw_kline_rows(t0, 10, o=50000.0 if sym == 'BTCUSDT' else 1600.0, c=50050.0 if sym == 'BTCUSDT' else 1602.0)
                if sym == 'WLDUSDT':
                    return _raw_kline_rows(t0, 5, o=0.26, c=0.261)
            else:
                # Attempt 2: WLD returns remaining second half [t_mid, t_end]
                if sym == 'WLDUSDT':
                    return _raw_kline_rows(t_mid, 5, o=0.261, c=0.262)
            return []

        with tempfile.TemporaryDirectory() as td:
            cli = _BudgetStubClient(normal_rem=20, critical_rem=10, bar_fn=_bar_fn)
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', native_client=cli)
            w = wk.C05WorkerLoop(app, agent_id='agent-rec-partial')
            try:
                p = _make_plan(bundle_id='b-p1', opp_id='wld_p', symbol='WLDUSDT', dec_ms=t0 - 60_000,
                               rlo=0.25, rhi=0.27, limit_price=0.26, stop_level=0.28, inv_level=0.28,
                               target_levels=(0.22,), max_chase=0.23, risk_usd=200.0)
                _commit_plans(app, [p], bundle_id='b-p1', ts_ms=t0 - 60_000)
                app.store.set_meta('last_seen_ms', t0, ts_ms=t0)

                # Attempt 1: partial recovery (BTC/ETH verified complete, WLD half recovered)
                r1 = w.recover_if_gap(now_ms=t_end)
                self.assertEqual(r1['coverage_completeness'], 'partial')
                self.assertEqual(r1['episode']['status'], 'open')
                self.assertEqual(r1['recovery_watermark_ms'], t_mid)
                self.assertIn('WLDUSDT', r1['unresolved_intervals'])
                self.assertNotIn('BTCUSDT', r1['unresolved_intervals'])
                self.assertEqual(r1['tier2_action'], None)  # benchmarks complete & sub-shock -> 0 Tier 2!
                self.assertEqual(app.store.current_regime_revision(), 0)

                # Attempt 2: MUST preserve same episode_id & MUST NOT re-fetch BTCUSDT/ETHUSDT or WLD's first half!
                ep1_id = r1['episode']['episode_id']
                cli.calls.clear()
                stage['n'] = 2
                r2 = w.recover_if_gap(now_ms=t_end)
                self.assertEqual(r2['episode']['episode_id'], ep1_id)
                called_syms2 = {c['params']['symbol'] for c in cli.calls}
                self.assertEqual(called_syms2, {'WLDUSDT'})
                self.assertGreaterEqual(int(cli.calls[0]['params']['startTime']), t_mid)
                self.assertEqual(r2['coverage_completeness'], 'complete')
                self.assertEqual(r2['unresolved_intervals'], {})
                self.assertEqual(r2['recovery_watermark_ms'], t_end)
                self.assertEqual(r2['episode']['status'], 'closed')
                self.assertEqual(app.store.get_meta('last_seen_ms'), t_end)
                self.assertEqual(app.store.get_meta('unresolved_recovery_intervals'), {})

                # Subsequent fresh offline gap opens cleanly as a brand-new episode
                t_end2 = t_end + 10 * 60_000
                r3 = w.recover_if_gap(now_ms=t_end2, bars_by_symbol={'BTCUSDT': [], 'ETHUSDT': [], 'WLDUSDT': []})
                self.assertNotEqual(r3['episode']['episode_id'], ep1_id)
                self.assertEqual(r3['episode']['status'], 'open')
            finally:
                w.close()

    def test_material_shock_during_unresolved_gap_escalates_and_dedups_bucket(self):
        t0 = (1_800_000_000_000 // 60_000) * 60_000
        t_gap = t0 + 10 * 60_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            w = wk.C05WorkerLoop(app, agent_id='agent-rec-shock')
            try:
                p = _make_plan(bundle_id='b-s1', opp_id='wld_s', symbol='WLDUSDT', dec_ms=t0 - 60_000,
                               rlo=0.25, rhi=0.27, limit_price=0.26, stop_level=0.28, inv_level=0.28,
                               target_levels=(0.22,), max_chase=0.23, risk_usd=200.0)
                _commit_plans(app, [p], bundle_id='b-s1', ts_ms=t0 - 60_000)
                app.store.set_meta('last_seen_ms', t0, ts_ms=t0)

                # 1. Initial unresolved gap with no measured shock -> coverage_uncertainty, rev stays 0
                r1 = w.recover_if_gap(now_ms=t_gap, bars_by_symbol={'BTCUSDT': [], 'ETHUSDT': [], 'WLDUSDT': []})
                self.assertEqual(r1['tier2_action']['event_kind'], 'coverage_uncertainty')
                self.assertEqual(app.store.current_regime_revision(), 0)

                # 2. Genuine BTC -250 bps shock arrives during the still-unresolved gap -> MUST bump rev & escalate!
                r2 = w.recover_if_gap(
                    now_ms=t_gap + 60_000,
                    bars_by_symbol={
                        'BTCUSDT': _bars(t0, 2, o=50000.0, c=48750.0),  # -250 bps
                        'ETHUSDT': [],
                        'WLDUSDT': [],
                    },
                )
                self.assertTrue(r2['material_market_shock'])
                self.assertEqual(r2['tier2_action']['event_kind'], 'market_shock')
                self.assertTrue(r2['tier2_action']['regime_revision_bumped'])
                self.assertEqual(app.store.current_regime_revision(), 1)

                # 3. Repeating the exact same -250 bps shock bucket -> deduplicated!
                r3 = w.recover_if_gap(
                    now_ms=t_gap + 120_000,
                    bars_by_symbol={
                        'BTCUSDT': _bars(t0, 2, o=50000.0, c=48700.0),  # -260 bps (same down:2 bucket)
                        'ETHUSDT': [],
                        'WLDUSDT': [],
                    },
                )
                self.assertIsNone(r3['tier2_action'])
                self.assertEqual(app.store.current_regime_revision(), 1)

                # 4. Material worsening to -380 bps -> escalates cleanly as rev 2!
                r4 = w.recover_if_gap(
                    now_ms=t_gap + 180_000,
                    bars_by_symbol={
                        'BTCUSDT': _bars(t0, 2, o=50000.0, c=48100.0),  # -380 bps (down:3 bucket)
                        'ETHUSDT': [],
                        'WLDUSDT': [],
                    },
                )
                self.assertEqual(r4['tier2_action']['event_kind'], 'market_shock')
                self.assertEqual(app.store.current_regime_revision(), 2)
            finally:
                w.close()

    def test_compound_failure_exhausted_budget_llm_unavailable_t3_valid_shock_and_closure(self):
        """Compound failure: normal=0 & critical=0, LLM unavailable (expired coverage request),
        concurrent legitimate Tier 3 consultation surviving validate_6_fields, repeated WS reconnects,
        worker restart, partial recovery, genuine market shock during unresolved gap, bucket dedup,
        eventual closure without re-fetching verified symbols, and uninterrupted Tier 1 stop exit.
        """
        t0 = (1_800_000_000_000 // 60_000) * 60_000
        t_mid = t0 + 5 * 60_000
        t_end = t0 + 10 * 60_000
        stage = {'n': 1}

        def _bar_fn(sym, s_ms, e_ms):
            if stage['n'] == 1:
                # Partial recovery: BTC/ETH/HYPE complete, WLD returns first half only
                if sym == 'BTCUSDT':
                    return _raw_kline_rows(t0, 10, o=50000.0, c=50020.0)
                if sym == 'ETHUSDT':
                    return _raw_kline_rows(t0, 10, o=1600.0, c=1601.0)
                if sym == 'HYPEUSDT':
                    return _raw_kline_rows(t0, 10, o=20.5, c=20.55)
                if sym == 'WLDUSDT':
                    return _raw_kline_rows(t0, 5, o=0.26, c=0.261)
            else:
                # Final closure: remaining WLD second half
                if sym == 'WLDUSDT':
                    return _raw_kline_rows(t_mid, 5, o=0.261, c=0.262)
            return []

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            cli = _BudgetStubClient(normal_rem=0, critical_rem=0, bar_fn=_bar_fn)
            app = rt.C05Runtime(db, native_client=cli)
            w = wk.C05WorkerLoop(app, agent_id='agent-rec-compound')
            try:
                p_pre = _make_plan(
                    bundle_id='b-c1', opp_id='wld_c', symbol='WLDUSDT', dec_ms=t0 - 60_000,
                    rlo=0.25, rhi=0.27, limit_price=0.26, stop_level=0.28, inv_level=0.28,
                    target_levels=(0.22,), max_chase=0.23, risk_usd=200.0,
                )
                p_open = _make_plan(
                    bundle_id='b-c1', opp_id='hype_c', symbol='HYPEUSDT', dec_ms=t0 - 60_000,
                    direction='short', rlo=20.0, rhi=21.0, limit_price=20.5, stop_level=22.0, inv_level=22.0,
                    target_levels=(17.0,), max_chase=18.0, risk_usd=200.0,
                )
                pids = _commit_plans(app, [p_pre, p_open], bundle_id='b-c1', ts_ms=t0 - 60_000)['plan_ids']
                wld_pid, hype_pid = pids[0], pids[1]
                app.shadow.open_or_fill_position(
                    plan_id=hype_pid, event_id='fill-hype-c', fill_price=20.5, fill_notional_usd=2000.0,
                    target_notional_usd=2000.0, stop_level=22.0, is_maker=True, ts_ms=t0 - 30_000,
                )
                # Seed genuine prior regime bulletin rev 1
                gen_rev = app.store.register_market_shock('Genuine prior BTC -240 bps shock', detected_ms=t0 - 120_000)
                app.store.publish_market_bulletin(
                    gen_rev, {'regime_revision': gen_rev, 'what_changed': 'genuine_prior_shock'}, published_ms=t0 - 119_000,
                )

                # Seed live fresh ticks & enqueue a legitimate in-flight Tier 3 consultation at rev 1
                # WLD short waits for [0.25, 0.27] (limit 0.26): 0.248 keeps it ARMED without auto-filling.
                app.hub.ingest_tick('WLDUSDT', last=0.248, bid=0.2478, ask=0.2482, observation_ms=t_end - 1_000, available_ms=t_end - 1_000)
                app.hub.ingest_tick('HYPEUSDT', last=20.5, bid=20.48, ask=20.52, observation_ms=t_end - 1_000, available_ms=t_end - 1_000)
                t3_enq = w.enqueue_tier3_for_host(
                    wld_pid, reason='manual_review', episode_key='legit-t3-rev1', now_ms=t_end - 1_000,
                )
                self.assertEqual(t3_enq['status'], 'enqueued')
                t3_rid = t3_enq['request_id']
                t3_claim = app.store.claim_host_request(t3_rid, claimant='jackal', ts_ms=t_end - 500)
                self.assertIsNotNone(t3_claim)
                app.store.set_meta('last_seen_ms', t0, ts_ms=t0)

                # 1. Exhausted REST budget (normal=0, critical=0): 0 REST kline calls, backoff >= 120s,
                #    1 coverage_uncertainty P1 enqueued, regime_revision UNCHANGED at gen_rev (1).
                r1 = w.recover_if_gap(now_ms=t_end)
                self.assertTrue(r1['budget_deferred'])
                self.assertEqual(r1['episode']['status'], 'open')
                self.assertEqual([c for c in cli.calls if c['path'] == '/fapi/v1/klines'], [])
                self.assertGreaterEqual(r1['episode']['next_retry_ms'] - t_end, 120_000)
                self.assertIsNotNone(r1['tier2_action'])
                self.assertEqual(r1['tier2_action']['event_kind'], 'coverage_uncertainty')
                cov_rid = r1['tier2_action']['request_id']
                cov_bundle = r1['tier2_action']['bundle_id']
                self.assertEqual(app.store.current_regime_revision(), gen_rev)
                ep_id = r1['episode']['episode_id']

                # 2. LLM unavailability: coverage_uncertainty request expires unanswered (status='expired')
                # Keep legitimate T3 request unexpired (e.g. a later-deadline consultation) before expiring cov_rid
                with app.store._tx() as conn:
                    conn.execute(
                        "UPDATE host_requests SET deadline_ms=? WHERE request_id=?",
                        (t_end + 600_000, t3_rid),
                    )
                    conn.execute(
                        "UPDATE host_requests SET staleness_snapshot_json=json_set(staleness_snapshot_json, '$.deadline_ms', ?) WHERE request_id=?",
                        (t_end + 600_000, t3_rid),
                    )
                expired = app.store.expire_stale_host_requests(now_ms=t_end + 301_000)
                self.assertEqual([e['request_id'] for e in expired if e['request_id'] == cov_rid], [cov_rid])
                self.assertEqual(app.store.get_host_request(cov_rid)['status'], 'expired')
                self.assertEqual(app.store.get_host_request(t3_rid)['status'], 'claimed')

                # 3. Repeated WS reconnects inside backoff window trigger 0 recovery calls & 0 REST calls
                w._ws_client = SimpleNamespace(
                    reconnect_count=10,
                    stop=lambda: None,
                    ws_health=lambda **kw: {
                        'healthy': True, 'public_connected': True, 'market_connected': True,
                        'silent_streams': [], 'book_ticker_frames_received': 10,
                        'mark_price_frames_received': 10, 'kline_frames_received': 5,
                    },
                )
                w._last_ws_reconnect_seen = 0
                w._startup_recovery_checked = True
                cli.calls.clear()
                for off in (10_000, 30_000, 60_000):
                    w._ws_client.reconnect_count += 1
                    st_ws = w.run_once(now_ms=t_end + off)
                    self.assertIsNone(st_ws['offline_recovery'])
                self.assertEqual([c for c in cli.calls if c['path'] == '/fapi/v1/klines'], [])

                # 4. Concurrent legitimate Tier 3 consultation MUST still apply (NOT invalidated by
                #    artificial regime_revision bumps, since coverage_uncertainty never bumped rev!)
                app.hub.ingest_tick('WLDUSDT', last=0.248, bid=0.2478, ask=0.2482, observation_ms=t_end + 65_000, available_ms=t_end + 65_000)
                t3_out = w.submit_host_response(
                    t3_rid,
                    {'action': 'continue', 'reason': 'Thesis intact while waiting for gap bars', 'next_reassessment_in_ms': 900_000},
                    expected_claim_epoch=t3_claim['claim_epoch'], now_ms=t_end + 65_000,
                )
                self.assertTrue(t3_out['applied'], t3_out)
                self.assertEqual(app.store.current_regime_revision(), gen_rev)
            finally:
                w.close()

            # 5. Restart worker on same DB with REST still exhausted -> honors persisted backoff,
            #    and after backoff expires, expired coverage_uncertainty is NOT re-enqueued!
            cli2 = _BudgetStubClient(normal_rem=0, critical_rem=0, bar_fn=_bar_fn)
            app2 = rt.C05Runtime(db, native_client=cli2)
            w2 = wk.C05WorkerLoop(app2, agent_id='agent-rec-compound')
            try:
                st_r = w2.run_once(now_ms=t_end + 70_000)
                self.assertIsNone(st_r['offline_recovery'])
                # Direct re-check after backoff expires (still normal=0, critical=0)
                r2 = w2.recover_if_gap(now_ms=t_end + 125_000)
                self.assertTrue(r2['budget_deferred'])
                self.assertIsNone(r2['tier2_action'])
                self.assertEqual(r2['episode']['episode_id'], ep_id)
                # Explicit origin-dedup verification against the expired coverage_uncertainty bundle
                dup_chk = w2.enqueue_tier2_for_host(
                    shock_summary='retry after expiry', btc_move_bps=None, eth_move_bps=None,
                    now_ms=t_end + 125_000, event_kind='coverage_uncertainty',
                    dedup_bundle_id=cov_bundle, bump_regime_revision=False,
                )
                self.assertEqual(dup_chk['status'], 'duplicate_episode_suppressed')
                self.assertEqual(app2.store.current_regime_revision(), gen_rev)

                # 6. Partial recovery when REST budget partially returns
                cli2.normal_rem = 10
                cli2.critical_rem = 5
                cli2.calls.clear()
                r_part = w2.recover_if_gap(now_ms=t_end)
                self.assertTrue(r_part['made_progress'])
                self.assertEqual(r_part['episode']['episode_id'], ep_id)
                self.assertEqual(r_part['episode']['consecutive_no_progress'], 0)
                self.assertEqual(r_part['recovery_watermark_ms'], t_mid)
                self.assertEqual(set(r_part['unresolved_intervals'].keys()), {'WLDUSDT'})
                self.assertEqual(app2.store.current_regime_revision(), gen_rev)

                # 7. Genuine material market shock (-260 bps) during unresolved WLDUSDT gap ->
                #    bumps rev 1 -> 2 and enqueues market_shock once; repeat in same bucket dedups!
                r_sh1 = w2.recover_if_gap(
                    now_ms=t_end + 120_000,
                    bars_by_symbol={
                        'BTCUSDT': _bars(t0, 2, o=50000.0, c=48700.0),  # -260 bps (down:2)
                        'ETHUSDT': [], 'HYPEUSDT': [], 'WLDUSDT': [],
                    },
                )
                self.assertTrue(r_sh1['material_market_shock'])
                self.assertEqual(r_sh1['tier2_action']['event_kind'], 'market_shock')
                self.assertTrue(r_sh1['tier2_action']['regime_revision_bumped'])
                self.assertEqual(app2.store.current_regime_revision(), gen_rev + 1)

                r_sh2 = w2.recover_if_gap(
                    now_ms=t_end + 180_000,
                    bars_by_symbol={
                        'BTCUSDT': _bars(t0, 2, o=50000.0, c=48650.0),  # -270 bps (same down:2 bucket)
                        'ETHUSDT': [], 'HYPEUSDT': [], 'WLDUSDT': [],
                    },
                )
                self.assertIsNone(r_sh2['tier2_action'])
                self.assertEqual(app2.store.current_regime_revision(), gen_rev + 1)

                # 8. Eventual closure: fetches ONLY remaining WLDUSDT span [t_mid, t_end], never
                #    re-fetches BTCUSDT/ETHUSDT/HYPEUSDT, closes episode cleanly, and preserves Tier 1 stop!
                cli2.calls.clear()
                stage['n'] = 2
                r_close = w2.recover_if_gap(now_ms=t_end)
                kline_syms = {c['params']['symbol'] for c in cli2.calls if c['path'] == '/fapi/v1/klines'}
                self.assertEqual(kline_syms, {'WLDUSDT'})
                wld_starts = [int(c['params']['startTime']) for c in cli2.calls if c['path'] == '/fapi/v1/klines']
                self.assertTrue(all(s >= t_mid for s in wld_starts))
                self.assertEqual(r_close['coverage_completeness'], 'complete')
                self.assertEqual(r_close['unresolved_intervals'], {})
                self.assertEqual(r_close['recovery_watermark_ms'], t_end)
                self.assertEqual(r_close['episode']['status'], 'closed')
                self.assertEqual(app2.store.get_meta('last_seen_ms'), t_end)
                self.assertEqual(app2.store.get_meta('unresolved_recovery_intervals'), {})
                self.assertEqual(app2.store.latest_bulletin()['regime_revision'], gen_rev + 1)

                # Tier 1 stop protection remains uninterrupted after closure
                app2.hub.ingest_tick('HYPEUSDT', last=22.1, bid=22.05, ask=22.15, observation_ms=t_end + 1_000, available_ms=t_end + 1_000)
                t1 = app2.step_tick(now_ms=t_end + 1_000, auto_consult_wakes=False)
                self.assertTrue(any(a.get('action') == 'stop_exit' for a in t1['actions']))
                self.assertEqual(app2.store.get_plan(hype_pid)['state'], 'SIM_CLOSED')
            finally:
                w2.close()


if __name__ == '__main__':
    unittest.main()
