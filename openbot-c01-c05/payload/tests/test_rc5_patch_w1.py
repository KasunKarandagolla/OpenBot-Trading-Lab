"""RC5 final corrective patch tests — Workstreams 1 & 4 + F04/F08/F10/F11/F12.

Reproduces Gemini's exact failure cases for:
- RC5-F01: Elastic repricing risk overflow ($207 -> $289.94 vs $210 max), BBO passive check, qty reduction, evidence
- RC5-F02: Confirmation contradiction blocking fills on same tick & subsequent ticks (mandatory vs advisory, recovery)
- RC5-F04: market_cache_v2 short-key contract (`t,ct,o,h,l,c,v,qv`) actually ingesting 5/5 bars into hub
- RC5-F05: limit_price vs intended_entry_price risk bypass, expected_funding_bps, explicit required direction
- RC5-F08: Multiple fundingInfo transfers inside same 6h window + transport='rest' attribution
- RC5-F09: Excessive risk fixture rejection (negative qualification check)
- RC5-F10: Ambiguous untagged V4 `flow` lookup / history mixing across both insertion orders
- RC5-F11: Monitor-only promotion schema-aware nested merge + atomic event/evidence transaction rollback
- RC5-F12: Visual skill mirror parity
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1] / 'runtime'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import c05_compiler as compiler
import c05_runtime as rt
import c05_semantics as sem
import market_cache as mc


def _ho(bid, opps, dec):
    return {
        'schema': 'openbot-c05-wp2-handover-v1',
        'bundle_id': bid,
        'c04_run_id': f'c04-{bid}',
        'source_run_id': f'run-{bid}',
        'run_id': f'run-{bid}',
        'decision_ms': dec,
        'execution_authorized': False,
        'opportunities': opps,
    }


def _plan(bid, oid, sym, dec, *, direction='long', disp='prepare', rlo=99.0, rhi=100.0,
          lp=100.0, ie=100.0, stop=98.0, inv=98.0, targets=(110.0,), dest=110.0,
          chase=105.0, min_r=1.0, notional=10000.0, risk=210.0, allow_elastic=True,
          elastic_bps=100.0, allow_qty_red=True, metrics=None, conf_expr=None, wake_expr=None,
          conf_mode='mandatory', funding_bps=0.0, qty_step=None, min_notional=None):
    p = {
        'schema': compiler.PLAN_V2_SCHEMA,
        'execution_authorized': False,
        'bundle_id': bid,
        'opportunity_id': oid,
        'symbol': sym,
        'direction': direction,
        'disposition': disp,
        'rationale': f'patch test {sym}',
        'hypothesis': f'patch hyp {sym}',
        'cluster_ids': ['cl_p'],
        'clocks': {
            'entry_expiry_ts': dec + 3_600_000,
            'reassessment_deadline_ts': dec + 1_800_000,
            'position_management_horizon_ts': dec + 14_400_000,
        },
        'market_dependency_profile': {
            'btc_sensitivity': 'moderate_positive',
            'eth_sensitivity': 'moderate_positive',
            'regime_assumptions': 'normal',
            'dependency_revision': 1,
        },
        'worker_autonomy': {'authorized_actions': ['cancel_pre_entry', 'protective_stop']},
        'wake_triggers': {
            'adaptive_cooldown_ms': 10_000,
            'material_change_bps': 20.0,
            **({'trigger_expr': wake_expr} if wake_expr is not None else {}),
        },
        'fallback_behavior': {
            'open_position_protective_action': 'hold_protective_stop',
            'pre_entry_rule': 'cancel on invalidation or expiry',
        },
        'metrics': list(metrics or []),
        'confirmation_expr': conf_expr,
    }
    if disp == 'prepare':
        p['entry_policy'] = {
            'style': 'limit', 'region_low': rlo, 'region_high': rhi,
            'intended_entry_price': ie, 'limit_price': lp,
            'allow_elastic_repricing': allow_elastic,
            'allow_risk_preserving_qty_reduction': allow_qty_red,
            'confirmation_mode': conf_mode,
            'elastic_tolerance': {'bps': elastic_bps, 'rationale': 'elastic test'},
            'remaining_opportunity_eval': 'resting to destination',
            'missed_move_cancel': {'max_chase_level': chase, 'min_remaining_r_ratio': min_r, 'destination_level': dest},
        }
        p['stops_and_targets'] = {'invalidation_level': inv, 'stop_level': stop, 'target_levels': list(targets)}
        p['sizing_and_costs'] = {
            'reference_notional_usd': notional, 'max_dollar_risk_usd': risk, 'order_type': 'limit',
            'fee_source': 'assumed_config', 'verified_account_fees': None,
            'assumed_maker_bps': 2.0, 'assumed_taker_bps': 5.0,
            'expected_funding_bps': funding_bps,
            **({'qty_step': qty_step} if qty_step is not None else {}),
            **({'min_notional_usd': min_notional} if min_notional is not None else {}),
        }
        p['management_rules'] = [{'id': 'h1', 'action': 'HOLD', 'trigger': 'hold'}]
    return p


class TestRC5PatchF01ElasticRepricing(unittest.TestCase):
    def test_gemini_repro_never_exceeds_authorized_risk(self):
        dec = 1_800_000_000_000
        # Exact Gemini reproduction: region [99,100], limit 100, stop 98, notional $10k, max_risk $210, elastic 100 bps, px 100.8
        p = _plan('f1', 'o1', 'BTCUSDT', dec, rlo=99.0, rhi=100.0, lp=100.0, ie=100.0,
                  stop=98.0, inv=98.0, targets=(110.0,), dest=110.0, chase=105.0, min_r=1.0,
                  notional=10000.0, risk=210.0, allow_elastic=True, elastic_bps=100.0, allow_qty_red=False)
        r_block = sem.propose_reprice(
            p, direction='long', current_price=100.8, working_limit=100.0,
            tick_size=0.01, best_bid=100.79, best_ask=100.81, bbo_fresh=True,
        )
        self.assertEqual(r_block['action'], 'reassess')
        self.assertEqual(r_block['reason'], 'repriced_risk_exceeds_authorized_budget')
        self.assertGreater(r_block['candidate_loss_usd'], 210.0)
        self.assertLessEqual(r_block['original_loss_usd'], 210.0)

        # With risk-preserving qty reduction enabled: stays <= $210 and strictly passive below best_ask!
        p_red = _plan('f1', 'o1', 'BTCUSDT', dec, rlo=99.0, rhi=100.0, lp=100.0, ie=100.0,
                      stop=98.0, inv=98.0, targets=(110.0,), dest=110.0, chase=105.0, min_r=1.0,
                      notional=10000.0, risk=210.0, allow_elastic=True, elastic_bps=100.0,
                      allow_qty_red=True, qty_step=0.1, min_notional=100.0)
        r_ok = sem.propose_reprice(
            p_red, direction='long', current_price=100.8, working_limit=100.0,
            tick_size=0.01, best_bid=100.79, best_ask=100.81, bbo_fresh=True,
        )
        self.assertEqual(r_ok['action'], 'reprice')
        self.assertTrue(r_ok['quantity_reduced'])
        self.assertLess(r_ok['new_limit'], 100.81)
        self.assertLess(r_ok['adjusted_notional_usd'], 10000.0)
        self.assertLessEqual(r_ok['new_loss_usd'], 210.0 + 1e-6)

    def test_stale_or_missing_bbo_blocks_passive_reprice(self):
        dec = 1_800_000_000_000
        p = _plan('f1', 'o1', 'BTCUSDT', dec, notional=2500.0, risk=100.0)
        self.assertEqual(sem.propose_reprice(p, direction='long', current_price=100.5, working_limit=100.0, tick_size=0.01)['action'], 'reassess')
        self.assertEqual(sem.propose_reprice(p, direction='long', current_price=100.5, working_limit=100.0,
                                             tick_size=0.01, best_bid=100.49, best_ask=100.51, bbo_fresh=False)['action'], 'reassess')

    def test_runtime_persists_elastic_reprice_decision_evidence(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            p = _plan('f1r', 'o1', 'BTCUSDT', dec, notional=10000.0, risk=210.0, qty_step=0.1, min_notional=100.0)
            pid = app.ingest_handover(_ho('f1r', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec),
                                      compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]
            app.hub.ingest_tick('BTCUSDT', last=100.0, bid=99.99, ask=100.01, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            app.hub.ingest_tick('BTCUSDT', last=100.8, bid=100.79, ask=100.81, ts_ms=dec + 2000)
            out = app.step_tick(now_ms=dec + 2000)
            reps = [a for a in out['actions'] if a.get('action') == 'ELASTIC_REPRICE']
            self.assertEqual(len(reps), 1)
            self.assertLessEqual(reps[0]['new_loss_usd'], 210.0 + 1e-6)
            evs = app.store.list_decision_evidence(plan_id=pid, decision_kind='elastic_reprice')
            self.assertEqual(len(evs), 1)


class TestRC5PatchF02ConfirmationContradiction(unittest.TestCase):
    def test_same_tick_and_subsequent_ticks_block_fill_when_mandatory_contradicted(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            m_d5 = {'id': 'd5', 'capability': 'v4.flow_delta_fraction', 'symbol': 'HYPEUSDT', 'lane': '5m',
                    'params': {}, 'max_age_ms': 600_000, 'required': True}
            p = _plan('f2', 'h', 'HYPEUSDT', dec, direction='short', rlo=69.2, rhi=69.9, lp=69.4, ie=69.4,
                      stop=70.1, inv=70.0, targets=(66.0,), dest=66.0, chase=66.5, min_r=1.5,
                      notional=14000.0, risk=160.0, metrics=[m_d5],
                      conf_expr={'kind': 'cmp', 'metric': 'd5', 'op': 'lte', 'value': '0'},
                      conf_mode='mandatory')
            pid = app.ingest_handover(_ho('f2', [{'opportunity_id': 'h', 'symbol': 'HYPEUSDT', 'direction': 'short'}], dec),
                                      compiler_fn=lambda b: [p], ts_ms=dec)['plan_ids'][0]
            app.hub.ingest_tick('HYPEUSDT', last=69.4, bid=69.39, ask=69.41, ts_ms=dec + 1000)
            app.hub.ingest_v4_metrics('HYPEUSDT', '5m', {'flow_delta_fraction': -0.05},
                                      observation_end_ms=dec, available_ms=dec + 1000, quality='complete')
            app.step_tick(now_ms=dec + 1000)
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_ORDER_SUBMITTED')

            # Contradictory 5m delta + trade-through bar arrive on SAME tick -> MUST NOT FILL!
            app.hub.ingest_v4_metrics('HYPEUSDT', '5m', {'flow_delta_fraction': 0.25},
                                      observation_end_ms=dec + 300_000, available_ms=dec + 301_000, quality='complete')
            app.hub.ingest_bar('HYPEUSDT', '1m', open_time_ms=dec + 240_000, close_time_ms=dec + 299_999,
                               o=69.3, h=69.8, l=69.2, c=69.7, v=100.0, qv=6950.0, closed=True, available_ms=dec + 301_000)
            out = app.step_tick(now_ms=dec + 302_000)
            self.assertIsNone(app.store.get_open_position(pid))
            self.assertTrue(any(a['action'] == 'FILL_BLOCKED_CONFIRMATION_CONTRADICTED' for a in out['actions']))
            self.assertTrue(any(w['reason'] == 'confirmation_contradicted' for w in out['wake_candidates']))

            # Subsequent tick while confirmation still contradicted remains blocked.
            out2 = app.step_tick(now_ms=dec + 305_000)
            self.assertIsNone(app.store.get_open_position(pid))
            self.assertTrue(any(a['action'] == 'FILL_BLOCKED_CONFIRMATION_CONTRADICTED' for a in out2['actions']))

            # Valid confirmation recovery resumes eligibility cleanly!
            app.hub.ingest_v4_metrics('HYPEUSDT', '5m', {'flow_delta_fraction': -0.10},
                                      observation_end_ms=dec + 600_000, available_ms=dec + 601_000, quality='complete')
            out3 = app.step_tick(now_ms=dec + 602_000)
            self.assertIsNotNone(app.store.get_open_position(pid))


class TestRC5PatchF04CacheIngestion(unittest.TestCase):
    def test_five_bar_short_key_contract_actually_ingests_into_hub(self):
        dec = 1_800_000_000_000
        base = (dec // 900_000) * 900_000 - 5 * 900_000
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / 'market_cache_v2.sqlite'
            c = mc.MarketCache(cp)
            rows = [
                {'t': base + i * 900_000, 'ct': base + (i + 1) * 900_000 - 1,
                 'o': 100.0 + i, 'h': 101.0 + i, 'l': 99.5 + i, 'c': 100.5 + i,
                 'v': 10.0 + i, 'qv': 1000.0 + i * 10, 'tc': 5, 'tb': 5.0, 'tq': 500.0}
                for i in range(5)
            ]
            c.upsert_klines('BTCUSDT', '15m', rows)
            hub = rt.SharedEvidenceHub(market_cache_path=cp)
            r = hub.read_compatible_history('BTCUSDT', '15m', max_end_ms=dec, limit=50)
            self.assertEqual(r['status'], 'ok')
            self.assertEqual(r['retrieved'], 5)
            self.assertEqual(r['validated'], 5)
            self.assertEqual(r['ingested'], 5)
            self.assertEqual(r['duplicates'], 0)
            self.assertEqual(r['rejected'], 0)
            self.assertEqual(len(hub.bar_history('BTCUSDT', '15m', closed_only=True)), 5)
            # Second read counts all 5 as duplicates, 0 re-ingested
            r2 = hub.read_compatible_history('BTCUSDT', '15m', max_end_ms=dec, limit=50)
            self.assertEqual((r2['ingested'], r2['duplicates']), (0, 5))


class TestRC5PatchF05CompilerConsistency(unittest.TestCase):
    def test_limit_price_bypass_funding_and_missing_direction_rejected(self):
        dec = 1_800_000_000_000
        # 1. Conflicting intended_entry_price (99.0) vs executable limit_price (100.0) MUST evaluate at limit_price 100.0!
        p_bypass = _plan('f5', 'o1', 'BTCUSDT', dec, rlo=99.0, rhi=100.0, ie=99.0, lp=100.0,
                         stop=98.0, inv=98.0, notional=10000.0, risk=150.0, allow_elastic=False)
        vr = compiler.validate_plan_v2(p_bypass, bundle_id='f5', decision_ms=dec, direction='long')
        self.assertFalse(vr['valid'])
        self.assertTrue(any('modeled_stop_loss_exceeds_max_dollar_risk' in e['message'] for e in vr['errors']))

        # 2. Adverse expected_funding_bps pushes modeled loss over max_dollar_risk_usd
        p_fund = _plan('f5', 'o2', 'BTCUSDT', dec, rlo=99.0, rhi=100.0, ie=100.0, lp=100.0,
                       stop=98.0, inv=98.0, notional=10000.0, risk=210.0, funding_bps=15.0)
        vrf = compiler.validate_plan_v2(p_fund, bundle_id='f5', decision_ms=dec, direction='long')
        self.assertFalse(vrf['valid'])
        self.assertTrue(any('adverse funding' in e['message'] for e in vrf['errors']))

        # 3. Missing direction MUST be rejected, never silently coerced to 'long'
        p_nodir = _plan('f5', 'o3', 'BTCUSDT', dec, notional=2500.0, risk=100.0)
        p_nodir.pop('direction', None)
        vnd = compiler.validate_plan_v2(p_nodir, bundle_id='f5', decision_ms=dec, direction=None)
        self.assertFalse(vnd['valid'])
        self.assertTrue(any('direction_required_or_invalid' in e['message'] for e in vnd['errors']))


class TestRC5PatchF08F09F10F11F12(unittest.TestCase):
    def test_f08_three_funding_transfers_same_window_and_rest_transport(self):
        dec = 1_800_000_000_000
        class _Client:
            def __init__(self): self.calls = 0
            def get(self, *a, **kw):
                self.calls += 1
                return [{'symbol': 'SOLUSDT', 'fundingIntervalHours': 4}]
            def stats(self): return {'response_bytes': self.calls * 146_033}

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            fc = _Client()
            hub = rt.SharedEvidenceHub(native_client=fc, bandwidth_ledger_path=tdp / 'bw.sqlite3',
                                       funding_info_cache_path=tdp / 'fi.json')
            for i in range(3):
                self.assertTrue(hub.refresh_funding_info(now_ms=dec + i * 1000, force=True))
            import sqlite3
            conn = sqlite3.connect(str(tdp / 'bw.sqlite3'))
            rows = conn.execute("SELECT bytes_rx, transport FROM bandwidth_events WHERE note='c05_funding_info'").fetchall()
            conn.close()
            self.assertEqual(len(rows), 3)
            self.assertEqual(sum(r[0] for r in rows), 3 * 146_033)
            self.assertTrue(all(r[1] == 'rest' for r in rows))

    def test_f09_excessive_risk_plan_rejected(self):
        dec = 1_800_000_000_000
        bad = _plan('f9', 'o1', 'BTCUSDT', dec, rlo=100.0, rhi=101.0, lp=101.0, ie=101.0,
                    stop=98.0, inv=98.0, notional=5000.0, risk=100.0)
        vr = compiler.validate_plan_v2(bad, bundle_id='f9', decision_ms=dec, direction='long')
        self.assertFalse(vr['valid'])
        self.assertTrue(any('modeled_stop_loss_exceeds_max_dollar_risk' in e['message'] for e in vr['errors']))

    def test_f10_untagged_flow_deterministic_in_both_insertion_orders(self):
        dec = 1_800_000_000_000
        for order in (('5m', '1h'), ('1h', '5m')):
            hub = rt.SharedEvidenceHub()
            for ln in order:
                val = 0.17 if ln == '5m' else -0.18
                hub.ingest_v4_metrics('HYPEUSDT', ln, {'flow_delta_fraction': val},
                                      observation_end_ms=dec - 300_000, available_ms=dec - 299_000, quality='complete')
                hub.ingest_v4_metrics('HYPEUSDT', ln, {'flow_delta_fraction': val + 0.01},
                                      observation_end_ms=dec, available_ms=dec + 1000, quality='complete')
            # Untagged 'flow' deterministically resolves to default 1h window (NEVER first-inserted 5m!)
            self.assertEqual(hub.latest_v4('HYPEUSDT', 'flow')['window_ms'], 3_600_000)
            hist_flow = hub.v4_history('HYPEUSDT', 'flow')
            self.assertTrue(all(r['window_ms'] == 3_600_000 for r in hist_flow))
            self.assertEqual(len(hist_flow), 2)
            # Explicit 5m returns strictly 5m
            self.assertEqual(hub.latest_v4('HYPEUSDT', '5m')['window_ms'], 300_000)
            self.assertTrue(all(r['window_ms'] == 300_000 for r in hub.v4_history('HYPEUSDT', '5m')))

    def test_f11_monitor_only_promotion_nested_merge_and_atomic_event(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3', max_portfolio_risk_usd=500.0)
            m_px = {'id': 'px', 'capability': 'live.last', 'symbol': 'AAVEUSDT', 'lane': None,
                    'params': {}, 'max_age_ms': 60_000, 'required': True}
            mon = _plan('f11', 'aave', 'AAVEUSDT', dec, disp='monitor_only', metrics=[m_px],
                        wake_expr={'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '95'})
            mon['fallback_behavior'] = {'open_position_protective_action': 'hold_protective_stop', 'pre_entry_rule': 'preserve me'}
            pid = app.ingest_handover(_ho('f11', [{'opportunity_id': 'aave', 'symbol': 'AAVEUSDT', 'direction': 'long'}], dec),
                                      compiler_fn=lambda b: [mon], ts_ms=dec)['plan_ids'][0]
            snap = app.tier3.snapshot_6_fields(app.store.get_plan(pid), price=95.0, now_ms=dec + 1000)
            # Partial nested update: updates open_position_protective_action, MUST preserve pre_entry_rule!
            upd = _plan('f11', 'aave', 'AAVEUSDT', dec + 1000, rlo=94.0, rhi=95.0, ie=94.5, lp=94.5,
                        stop=92.0, inv=92.0, targets=(99.5,), dest=99.5, chase=97.0, min_r=1.5,
                        notional=5000.0, risk=150.0, metrics=[m_px])
            upd['fallback_behavior'] = {'open_position_protective_action': 'tighten_to_breakeven'}
            # Explicitly drop the monitor-only wake trigger on promotion (optional field removal via None)
            upd['wake_triggers'] = {'trigger_expr': None}
            res = app.tier3.apply_response(pid, snapshot=snap, response={'action': 'promote_monitor_only', 'updates': upd},
                                           current_price=95.0, now_ms=dec + 1000)
            self.assertTrue(res['applied'])
            child = app.store.get_plan(res['plan_id'])
            self.assertEqual(child['plan']['fallback_behavior']['pre_entry_rule'], 'preserve me')
            self.assertEqual(child['plan']['fallback_behavior']['open_position_protective_action'], 'tighten_to_breakeven')
            # Verify MONITOR_ONLY_PROMOTED event & decision_evidence committed together
            import sqlite3
            conn = sqlite3.connect(str(Path(td) / 'c05.sqlite3'))
            ev_n = conn.execute("SELECT COUNT(*) FROM events WHERE event_type='MONITOR_ONLY_PROMOTED' AND plan_id=?", (res['plan_id'],)).fetchone()[0]
            de_n = conn.execute("SELECT COUNT(*) FROM decision_evidence WHERE decision_kind='monitor_only_promoted' AND plan_id=?", (res['plan_id'],)).fetchone()[0]
            conn.close()
            self.assertEqual((ev_n, de_n), (1, 1))
            # Duplicate promotion attempt rejected cleanly (no orphan events)
            dup = app.tier3.apply_response(pid, snapshot=snap, response={'action': 'promote_monitor_only', 'updates': upd},
                                           current_price=95.0, now_ms=dec + 2000)
            self.assertFalse(dup['applied'])

    def test_f12_visual_skill_mirror_parity(self):
        base = Path(__file__).resolve().parents[1]
        a = (base / 'runtime' / 'VISUAL_ANALYST_SKILL.md').read_text(encoding='utf-8').replace('\r\n', '\n')
        b = (base / 'skills' / 'openbot-visual-structure-analyst' / 'SKILL.md').read_text(encoding='utf-8').replace('\r\n', '\n')
        self.assertEqual(a, b)


class TestRC5MicroCorrectionsP01P02(unittest.TestCase):
    def test_p01_partial_fill_notional_usd_used_in_elastic_reprice(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            p = _plan('p01', 'o1', 'BTCUSDT', dec, rlo=99.0, rhi=100.0, lp=100.0, ie=100.0,
                      stop=98.0, inv=98.0, targets=(110.0,), dest=110.0, chase=105.0, min_r=1.0,
                      notional=10000.0, risk=210.0, allow_elastic=True, elastic_bps=100.0,
                      allow_qty_red=True, qty_step=0.1, min_notional=100.0)
            pid = app.ingest_handover(
                _ho('p01', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec),
                compiler_fn=lambda b: [p], ts_ms=dec,
            )['plan_ids'][0]

            # Activate passive working order
            app.hub.ingest_tick('BTCUSDT', last=100.0, bid=99.99, ask=100.01, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)

            # Record a $4,000 partial fill (positions.notional_usd = 4000.0; plan -> SIM_PARTIAL_FILL)
            fres = app.shadow.open_or_fill_position(
                plan_id=pid, event_id='partial-fill-1', fill_price=100.0,
                fill_notional_usd=4000.0, target_notional_usd=10000.0,
                stop_level=98.0, is_maker=True, ts_ms=dec + 1500,
            )
            self.assertEqual(fres['plan_state'], 'SIM_PARTIAL_FILL')
            pos = app.store.get_open_position(pid)
            self.assertAlmostEqual(pos['notional_usd'], 4000.0, places=6)
            self.assertNotIn('filled_notional_usd', pos)

            # Compute what the buggy code (filled_notional_usd=0.0) would have proposed
            buggy = sem.propose_reprice(
                p, direction='long', current_price=100.8, working_limit=100.0,
                tick_size=0.01, best_bid=100.79, best_ask=100.81, bbo_fresh=True,
                notional_usd=10000.0, filled_notional_usd=0.0, qty_step=0.1, min_notional_usd=100.0,
            )

            # Ensure remainder working order re-enters SIM_ORDER_SUBMITTED while keeping open partial position
            with app.store._tx() as conn:
                conn.execute("UPDATE plans SET state='SIM_ORDER_SUBMITTED' WHERE plan_id=?", (pid,))
                conn.execute("UPDATE portfolio_reservations SET status='ACTIVE' WHERE plan_id=?", (pid,))

            # Reprice on fresh BBO at 100.8
            app.hub.ingest_tick('BTCUSDT', last=100.8, bid=100.79, ask=100.81, ts_ms=dec + 2000)
            out = app.step_tick(now_ms=dec + 2000)
            reps = [a for a in out['actions'] if a.get('action') == 'ELASTIC_REPRICE']
            self.assertEqual(len(reps), 1)
            rep = reps[0]
            self.assertAlmostEqual(rep['filled_notional_usd'], 4000.0, places=6)
            self.assertLessEqual(rep['new_loss_usd'], 210.0 + 1e-6)
            self.assertGreater(rep['new_notional_usd'], 4000.0)
            self.assertLess(rep['new_notional_usd'], 10000.0)
            # Must include the already-filled $4,000 exposure at 100.0, so target notional differs from filled=0
            self.assertGreater(rep['new_notional_usd'], buggy['adjusted_notional_usd'] + 100.0)
            self.assertTrue(rep['quantity_reduced'])
            self.assertAlmostEqual(
                rep['new_notional_usd'],
                4000.0 + rep['adjusted_rem_notional_usd'],
                places=4,
            )
            # Portfolio reservation stays ACTIVE while partial position is open
            cap = app.portfolio.risk_capacity_summary()
            self.assertEqual(cap['active_reservation_count'], 1)
            # Persisted decision evidence records filled exposure
            evs = app.store.list_decision_evidence(plan_id=pid, decision_kind='elastic_reprice')
            self.assertEqual(len(evs), 1)
            self.assertAlmostEqual(evs[0]['payload']['metrics']['filled_notional_usd'], 4000.0, places=6)

            # Subsequent bar fills ONLY the remaining notional (no double counting above adjusted total)
            bar_t = dec + 2500
            app.hub.ingest_tick(
                'BTCUSDT', last=rep['new_limit'], bid=rep['new_limit'] - 0.01, ask=rep['new_limit'] + 0.01,
                ts_ms=bar_t + 100,
                bar={'t': bar_t, 'ct': bar_t + 60_000, 'o': 100.8, 'h': 100.85,
                     'l': rep['new_limit'] - 0.05, 'c': rep['new_limit'], 'v': 10.0, 'evidence_kind': 'executed_bar'},
            )
            app.step_tick(now_ms=bar_t + 100)
            pos_after = app.store.get_open_position(pid)
            self.assertAlmostEqual(pos_after['notional_usd'], rep['new_notional_usd'], places=4)
            # Protective stop management still protects the open position
            app.hub.ingest_tick('BTCUSDT', last=97.9, bid=97.89, ask=97.91, ts_ms=bar_t + 2000)
            out_stop = app.step_tick(now_ms=bar_t + 2000)
            self.assertTrue(any(a.get('action') == 'stop_exit' for a in out_stop['actions']))
            self.assertIsNone(app.store.get_open_position(pid))

    def test_p01_partial_fill_protective_management_active(self):
        dec = 1_800_000_000_000
        with tempfile.TemporaryDirectory() as td:
            app = rt.C05Runtime(Path(td) / 'c05.sqlite3')
            p = _plan('p01s', 'o1', 'BTCUSDT', dec, notional=10000.0, risk=210.0)
            pid = app.ingest_handover(
                _ho('p01s', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec),
                compiler_fn=lambda b: [p], ts_ms=dec,
            )['plan_ids'][0]
            app.shadow.open_or_fill_position(
                plan_id=pid, event_id='pf-stop', fill_price=100.0,
                fill_notional_usd=4000.0, target_notional_usd=10000.0,
                stop_level=98.0, is_maker=True, ts_ms=dec + 1000,
            )
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_PARTIAL_FILL')
            app.hub.ingest_tick('BTCUSDT', last=97.9, bid=97.89, ask=97.91, ts_ms=dec + 2000)
            out = app.step_tick(now_ms=dec + 2000)
            self.assertTrue(any(a.get('action') == 'stop_exit' for a in out['actions']))
            self.assertEqual(app.store.get_plan(pid)['state'], 'SIM_CLOSED')

    def test_p02_bbo_freshness_rejects_missing_invalid_future_and_stale_timestamps(self):
        dec = 1_800_000_000_000

        def _setup():
            td = tempfile.TemporaryDirectory()
            app = rt.C05Runtime(Path(td.name) / 'c05.sqlite3')
            p = _plan('p02', 'o1', 'BTCUSDT', dec, notional=10000.0, risk=210.0, qty_step=0.1, min_notional=100.0)
            pid = app.ingest_handover(
                _ho('p02', [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'direction': 'long'}], dec),
                compiler_fn=lambda b: [p], ts_ms=dec,
            )['plan_ids'][0]
            app.hub.ingest_tick('BTCUSDT', last=100.0, bid=99.99, ask=100.01, ts_ms=dec + 1000)
            app.step_tick(now_ms=dec + 1000)
            return td, app, pid

        now = dec + 20_000
        # 1. Fresh BBO via available_ms -> reprices
        td, app, _ = _setup()
        try:
            app.hub.ingest_tick('BTCUSDT', last=100.8, bid=100.79, ask=100.81, ts_ms=now - 2000)
            out = app.step_tick(now_ms=now)
            self.assertTrue(any(a.get('action') == 'ELASTIC_REPRICE' for a in out['actions']))
        finally:
            td.cleanup()

        # 2. Fresh BBO via ts_ms when available_ms is None -> reprices
        td, app, _ = _setup()
        try:
            app.hub._live_ticks['BTCUSDT'] = {
                'symbol': 'BTCUSDT', 'last': 100.8, 'bid': 100.79, 'ask': 100.81,
                'available_ms': None, 'ts_ms': now - 1000, 'observation_end_ms': now - 1000,
            }
            out = app.step_tick(now_ms=now)
            self.assertTrue(any(a.get('action') == 'ELASTIC_REPRICE' for a in out['actions']))
        finally:
            td.cleanup()

        # 3. Stale, missing, invalid, and future timestamps -> MUST defer/reassess, never treat fresh
        bad_cases = [
            ('stale', {'available_ms': now - 20_000, 'ts_ms': now - 20_000}),
            ('missing_both', {}),
            ('none_both', {'available_ms': None, 'ts_ms': None}),
            ('str_ts', {'available_ms': str(now - 1000), 'ts_ms': now - 1000}),
            ('bool_ts', {'available_ms': True, 'ts_ms': now - 1000}),
            ('zero_ts', {'available_ms': 0, 'ts_ms': now - 1000}),
            ('negative_ts', {'available_ms': -5000, 'ts_ms': now - 1000}),
            ('float_ts', {'available_ms': float(now - 1000), 'ts_ms': now - 1000}),
            ('future_ts', {'available_ms': now + 5000, 'ts_ms': now + 5000}),
        ]
        for label, ts_fields in bad_cases:
            with self.subTest(case=label):
                td, app, _ = _setup()
                try:
                    tick = {'symbol': 'BTCUSDT', 'last': 100.8, 'bid': 100.79, 'ask': 100.81, 'observation_end_ms': now}
                    tick.update(ts_fields)
                    app.hub._live_ticks['BTCUSDT'] = tick
                    out = app.step_tick(now_ms=now)
                    self.assertFalse(any(a.get('action') == 'ELASTIC_REPRICE' for a in out['actions']), f'{label} must not reprice')
                    deferred = [a for a in out['actions'] if a.get('action') == 'ELASTIC_REPRICE_DEFERRED']
                    self.assertEqual(len(deferred), 1, f'{label} must defer/reassess')
                    self.assertEqual(deferred[0]['reason'], 'bbo_missing_or_stale_for_passive_reprice')
                finally:
                    td.cleanup()


if __name__ == '__main__':
    unittest.main()
