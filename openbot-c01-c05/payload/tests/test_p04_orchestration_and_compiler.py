"""P04 regression & integration tests: C04 temporal integrity & live-registry recovery,
advancing vs fixed C04 clocks, automatic authoritative publication & idempotent C05 WP2 handover,
and individualized Architecture D batch strategy compilation (`openbot-c05-plan-v2`).
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c04_orchestrator as orch
import c04_workspace as cw
import c05_compiler as comp
import comp01_core as core
from c03_evidence import write_json
from c04_context import sha256


def _make_case(root: Path, cutoff: int):
    case = root / 'case'
    case.mkdir(parents=True, exist_ok=True)
    ho = case / 'c03_handover.json'
    ho.write_text(json.dumps({
        'schema': 'openbot-c03-handover-v1.1',
        'run_id': 'research-p04',
        'cutoff_ms': cutoff,
        'scope': 'complete',
        'universe_denominators': {'eligible_coin': 2, 'evaluated_native': 2},
        'dependency_clusters': [],
        'priority': [],
        'reserve': [],
        'controls': [],
        'wider_evidence_index': {'fixture': '0' * 32},
    }), encoding='utf-8')
    return case, ho, sha256(ho)


def _sample_prepare_plan(bundle_id, oid, sym, decision_ms, *, style='breakout_acceptance', horizon_hours=24, entry_hours=4):
    return {
        'schema': comp.PLAN_V2_SCHEMA,
        'bundle_id': bundle_id,
        'opportunity_id': oid,
        'scenario_id': f'{oid}_s1',
        'symbol': sym,
        'direction': 'long',
        'disposition': 'prepare',
        'rationale': f'Individualized {style} plan for {sym}',
        'hypothesis': f'{sym} expected to hold structure toward destination',
        'live_evidence_handles': ['a' * 32],
        'clocks': {
            'entry_expiry_ts': decision_ms + entry_hours * 3600_000,
            'reassessment_deadline_ts': decision_ms + 6 * 3600_000,
            'position_management_horizon_ts': decision_ms + horizon_hours * 3600_000,
        },
        'entry_policy': {
            'style': style,
            'region_low': 100.0,
            'region_high': 101.0,
            'elastic_tolerance': {'bps': 15.0, 'rationale': 'recent 15m ATR spread buffer'},
            'remaining_opportunity_eval': 'destination at 110 leaves >3x risk distance net of fees',
            'missed_move_cancel': {'max_chase_level': 103.0},
        },
        'sizing_and_costs': {
            'reference_notional_usd': 12500.0,
            'max_dollar_risk_usd': 150.0,
            'order_type': 'limit',
            'assumed_maker_bps': 2.0,
            'assumed_taker_bps': 5.0,
            'fee_source': 'assumed_config',
            'verified_account_fees': None,
            'funding_accrual': {'cadence_hours': 4, 'rate_pct': 0.01},
        },
        'market_dependency_profile': {
            'btc_sensitivity': 'high_positive',
            'eth_sensitivity': 'moderate_positive',
            'regime_assumptions': 'BTC holds daily POC',
            'shock_routing_hints': ['trigger_tier3_on_btc_poc_loss'],
            'dependency_revision': 1,
        },
        'metrics': [
            {'id': 'px', 'capability': 'live.last', 'symbol': sym, 'lane': None, 'params': {}, 'max_age_ms': 60000, 'required': True},
        ],
        'confirmation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '100.5'},
        'invalidation_expr': {'kind': 'cmp', 'metric': 'px', 'op': 'lt', 'value': '98'},
        'management_rules': [
            {'id': 'tp1', 'action': 'PARTIAL_EXIT', 'fraction': 0.5, 'trigger': 'price >= 106',
             'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '106'}},
            {'id': 'be', 'action': 'MOVE_PROTECTION', 'target': 'entry_mid', 'trigger': 'after tp1',
             'when': {'kind': 'cmp', 'metric': 'px', 'op': 'gte', 'value': '106'}},
        ],
        'worker_autonomy': {'authorized_actions': ['enter_in_region', 'partial_exit_tp1', 'move_stop_be']},
        'wake_triggers': {'conditions': ['btc_regime_shock'], 'adaptive_cooldown_ms': 300_000},
        'fallback_behavior': {
            'open_position_protective_action': 'hold_protective_stop',
            'pre_entry_rule': 'cancel_entry_if_invalidation_touched',
        },
        'execution_authorized': False,
    }


class P04TemporalIntegrityAndRecoveryTests(unittest.TestCase):
    def test_funding_snapshot_availability_and_derived_lineage_and_recovery(self):
        now = int(time.time() * 1000)
        decision = now + 60_000
        cutoff = decision - 4 * 3600_000
        tick = [now - 5000]

        def clock():
            tick[0] += 1000
            return tick[0]

        def transport(path, params):
            if path == '/fapi/v1/fundingRate':
                return [{'symbol': 'BTCUSDT', 'fundingRate': '0.0001', 'fundingTime': cutoff}]
            if path == '/fapi/v1/premiumIndex':
                return {'symbol': 'BTCUSDT', 'lastFundingRate': '0.0002', 'nextFundingTime': decision + 3600_000}
            if path == '/fapi/v1/fundingInfo':
                return [{'symbol': 'BTCUSDT', 'fundingIntervalHours': 4}]
            raise AssertionError(path)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            case, _ho, ho_sha = _make_case(root, cutoff)
            live_dir = root / 'live'
            client = core.BoundedClient(transport, max_attempts=20)
            ws = cw.C04Workspace(
                case, run_id='research-p04', cutoff_ms=cutoff,
                handover_sha256=ho_sha, decision_ms=decision,
                native_client=client, live_output_dir=live_dir, live_clock=clock,
            )
            fu = ws.dispatch('live_positioning', {'symbol': 'BTCUSDT', 'kind': 'funding', 'limit': 5})
            snap_avail = fu['row']['indicative_snapshot']['retrieved_ms']
            reg_entry = ws.live_registry[fu['handle']]
            # Combined availability MUST be >= funding snapshot retrieved_ms!
            self.assertGreaterEqual(reg_entry['available_ms'], snap_avail)

            # Derived primitive from a supporting-only V4 flow card MUST NOT launder into authoritative!
            flow_card = [{
                'symbol': 'BTCUSDT', 'status': 'evaluated', 'quality': 'complete', 'lane': 'flow',
                'observation_end_ms': cutoff + 60_000, 'availability_ms': cutoff + 120_000,
                'grid': [2, 3, 1], 'delta_units': 50, 'delta_fraction': [50, 200],
                'vwap_fraction': [2_000_000, 200], 'vwap_price_display': 100.0,
            }]
            fake_v4 = root / 'v4.sqlite3'
            fake_v4.write_bytes(b'')
            ws.collector_v4_path = fake_v4
            with mock.patch('collector_v4.CollectorV4Reader.summarize_window', return_value=flow_card):
                f = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'flow',
                                                  'start_ms': cutoff, 'end_ms': cutoff + 300_000})
            self.assertEqual(f['eligibility'], 'collector_supporting_only')
            br = ws.dispatch('live_v4_primitives', {'op': 'flow_breadth', 'handle_id': f['handle'], 'persist': True})
            self.assertFalse(br['derived_lineage']['all_inputs_eligible'])
            self.assertEqual(br['derived_lineage']['dependencies'], [f['handle']])
            self.assertEqual(br['eligibility'], 'collector_supporting_only')
            self.assertFalse(ws.dispatch('evidence_status', {'handle_id': br['handle']})['eligible'])

            # 1. Corrupt recovery must NOT launder unknown-availability V4 profile card into authoritative!
            prof_unknown = [{
                'symbol': 'BTCUSDT', 'status': 'evaluated', 'quality': 'complete', 'lane': 'profile',
                'observation_end_ms': cutoff + 900_000, 'availability_ms': None,
                'availability_known': False, 'availability_basis': 'window_end_fallback_unverified',
                'poc': 100.0,
            }]
            with mock.patch('collector_v4.CollectorV4Reader.summarize_window', return_value=prof_unknown):
                pu = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'profile',
                                                   'start_ms': cutoff, 'end_ms': cutoff + 900_000})
            self.assertEqual(pu['eligibility'], 'collector_supporting_only')
            self.assertFalse(ws.dispatch('evidence_status', {'handle_id': pu['handle']})['eligible'])

            # Corrupt live_evidence_registry.json -> new workspace MUST recover all 4 immutable handles!
            reg_p = live_dir / 'live_evidence_registry.json'
            reg_p.write_text('{corrupt truncated json', encoding='utf-8')
            ws2 = cw.C04Workspace(
                case, run_id='research-p04', cutoff_ms=cutoff,
                handover_sha256=ho_sha, decision_ms=decision,
                live_output_dir=live_dir,
            )
            self.assertIsNotNone(ws2.live_registry_recovery)
            self.assertEqual(ws2.live_registry_recovery['status'], 'corrupt_rebuilt')
            self.assertEqual(ws2.live_registry_recovery['recovered_handles'], 4)
            self.assertIn(fu['handle'], ws2.live_registry)
            self.assertIn(br['handle'], ws2.live_registry)
            # Recovered flow card, derived breadth, AND unknown-availability profile must NOT become authoritative!
            self.assertEqual(ws2.live_registry[f['handle']]['eligibility'], 'collector_supporting_only')
            self.assertEqual(ws2.live_registry[pu['handle']]['eligibility'], 'collector_supporting_only')


class P04ClockAndHandoverTests(unittest.TestCase):
    def test_advance_live_clock_and_reject_fixed_or_backwards(self):
        with tempfile.TemporaryDirectory() as td:
            p_live = Path(td) / 'live_cfg.json'
            write_json(p_live, {'decision_ms': 1000, 'clock_mode': 'live_advancing'})
            adv = orch.advance_live_decision_clock(p_live, new_decision_ms=2000)
            self.assertEqual(adv['decision_ms'], 2000)
            with self.assertRaises(ValueError):
                orch.advance_live_decision_clock(p_live, new_decision_ms=1500)

            p_hist = Path(td) / 'hist_cfg.json'
            write_json(p_hist, {'decision_ms': 1000, 'clock_mode': 'historical_fixed'})
            with self.assertRaises(ValueError):
                orch.advance_live_decision_clock(p_hist, new_decision_ms=2000)

    def test_auto_publish_and_idempotent_c05_wp2_handover(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ho_path = root / 'c05_wp2_handover.json'
            write_json(ho_path, {
                'schema': 'openbot-c05-wp2-handover-v1',
                'bundle_id': 'c04b-deadbeef1234567890abcdef',
                'c04_run_id': 'c04-test',
                'state_revision': 7,
                'opportunities': [{'opportunity_id': 'o1', 'symbol': 'BTCUSDT'}],
                'execution_authorized': False,
            })
            ledger = root / 'c05_intake.json'
            calls = []
            r1 = orch.consume_c05_handover(ho_path, ledger_path=ledger, c05_consumer=lambda ho: calls.append(ho['bundle_id']) or 'armed')
            r2 = orch.consume_c05_handover(ho_path, ledger_path=ledger, c05_consumer=lambda ho: calls.append(ho['bundle_id']) or 'armed')
            self.assertEqual(r1['status'], 'consumed')
            self.assertEqual(r2['status'], 'duplicate_ignored')
            self.assertEqual(len(calls), 1)
            self.assertFalse(r1['execution_authorized'])

            # Hard lock: execution_authorized=True MUST be rejected!
            bad_ho = root / 'bad_ho.json'
            write_json(bad_ho, {
                'schema': 'openbot-c05-wp2-handover-v1',
                'bundle_id': 'c04b-bad',
                'execution_authorized': True,
            })
            with self.assertRaises(ValueError):
                orch.consume_c05_handover(bad_ho, ledger_path=ledger)

            # Failed consumer MUST leave handover unconsumed so retry succeeds!
            retry_ho = root / 'retry_ho.json'
            write_json(retry_ho, {
                'schema': 'openbot-c05-wp2-handover-v1',
                'bundle_id': 'c04b-retry-me',
                'c04_run_id': 'c04-retry',
                'state_revision': 8,
                'opportunities': [],
                'execution_authorized': False,
            })
            retry_ledger = root / 'retry_intake.json'
            with self.assertRaises(RuntimeError):
                orch.consume_c05_handover(retry_ho, ledger_path=retry_ledger,
                                          c05_consumer=lambda _ho: {'status': 'failed', 'reason': 'transient'})
            self.assertFalse(retry_ledger.is_file())
            ok = orch.consume_c05_handover(retry_ho, ledger_path=retry_ledger, c05_consumer=lambda _ho: {'status': 'ok'})
            self.assertEqual(ok['status'], 'consumed')

            # auto_publish_and_handoff delegates cleanly to publish_c04_bundle + inbox + idempotent consumer
            inbox = root / 'inbox'
            bdir = root / 'bundle'
            bdir.mkdir()
            fake_pub = {
                'published': True, 'bundle_id': 'c04b-deadbeef1234567890abcdef',
                'c05_wp2_handover_path': str(ho_path), 'state_revision': 7,
                'execution_authorized': False, 'production_routable': False,
            }
            calls2 = []
            with mock.patch.object(orch, 'publish_c04_bundle', return_value=fake_pub):
                out = orch.auto_publish_and_handoff(
                    root / 'cfg.json', bundle_dir=bdir, c05_inbox_dir=inbox,
                    c05_ledger_path=root / 'intake2.json',
                    c05_consumer=lambda ho: calls2.append(ho['bundle_id']) or 'ok',
                )
            self.assertTrue((inbox / 'c04b-deadbeef1234567890abcdef.json').is_file())
            self.assertEqual(out['c05_intake']['status'], 'consumed')
            self.assertFalse(out['execution_authorized'])
            self.assertEqual(calls2, ['c04b-deadbeef1234567890abcdef'])


class P04CompilerTests(unittest.TestCase):
    def test_batching_heterogeneous_compilation_and_invariants(self):
        dec = 1_800_000_000_000
        ho = {
            'schema': 'openbot-c05-wp2-handover-v1',
            'bundle_id': 'c04b-0123456789abcdef01234567',
            'c04_run_id': 'c04-1',
            'source_run_id': 'src-1',
            'state_revision': 3,
            'decision_ms': dec,
            'live_output_dir': None,
            'live_handles': ['a' * 32],
            'opportunities': [
                {'opportunity_id': f'opp_{i}', 'symbol': sym, 'cluster_ids': ['CL_MAJORS'], 'horizon_profile': {'book': 'swing'}}
                for i, sym in enumerate(('BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'HYPEUSDT', 'NEARUSDT'))
            ],
            'execution_authorized': False,
        }
        batches = comp.plan_compilation_batches(ho, config={'batch_size_min': 2, 'batch_size_max': 3},
                                                shared_regime_context={'btc': 'range'},
                                                surviving_plans_summary=[{'plan_id': 'old_open'}])
        # 5 correlated items with max 3 -> 2 batches (3 + 2), shared context once per batch
        self.assertEqual([len(b['opportunities']) for b in batches], [3, 2])
        self.assertEqual(batches[0]['shared_context']['surviving_plans_summary'], [{'plan_id': 'old_open'}])

        def fake_compiler(batch):
            return [
                _sample_prepare_plan(batch['bundle_id'], 'opp_0', 'BTCUSDT', dec, style='breakout_acceptance', horizon_hours=48, entry_hours=6),
                _sample_prepare_plan(batch['bundle_id'], 'opp_1', 'ETHUSDT', dec, style='retest', horizon_hours=12, entry_hours=2),
                {
                    'schema': comp.PLAN_V2_SCHEMA, 'bundle_id': batch['bundle_id'],
                    'opportunity_id': 'opp_3', 'symbol': 'HYPEUSDT', 'disposition': 'reject',
                    'rationale': 'remaining opportunity degraded after live check',
                    'execution_authorized': False,
                },
            ]

        res = comp.compile_batch(batches[0], compiler_fn=fake_compiler)
        self.assertEqual(len(res['accepted_plans']), 3)
        self.assertEqual(res['rejected_plans'], [])
        # Heterogeneous styles & independent clocks preserved (NOT uniform 8h templates!)
        styles = {p['entry_policy']['style'] for p in res['accepted_plans'] if p['disposition'] == 'prepare'}
        self.assertEqual(styles, {'breakout_acceptance', 'retest'})
        # Replaying with existing_plan_ids skips duplicates cleanly
        dup = comp.compile_batch(batches[0], compiler_fn=fake_compiler,
                                 existing_plan_ids=[p['plan_id'] for p in res['accepted_plans']])
        self.assertEqual(dup['accepted_plans'], [])
        self.assertEqual(len(dup['skipped_duplicates']), 3)

        # Reject forbidden violations
        bad_exec = _sample_prepare_plan(ho['bundle_id'], 'o_x', 'BTCUSDT', dec)
        bad_exec['execution_authorized'] = True
        self.assertFalse(comp.validate_plan_v2(bad_exec, bundle_id=ho['bundle_id'], decision_ms=dec)['valid'])

        bad_code = _sample_prepare_plan(ho['bundle_id'], 'o_x', 'BTCUSDT', dec)
        bad_code['python_code'] = 'print(1)'
        self.assertFalse(comp.validate_plan_v2(bad_code, bundle_id=ho['bundle_id'], decision_ms=dec)['valid'])

        bad_cap = _sample_prepare_plan(ho['bundle_id'], 'o_x', 'BTCUSDT', dec)
        bad_cap['wake_triggers']['max_consultations_per_plan'] = 3
        self.assertFalse(comp.validate_plan_v2(bad_cap, bundle_id=ho['bundle_id'], decision_ms=dec)['valid'])

        bad_fees = _sample_prepare_plan(ho['bundle_id'], 'o_x', 'BTCUSDT', dec)
        bad_fees['sizing_and_costs']['verified_account_fees'] = 0.0002
        self.assertFalse(comp.validate_plan_v2(bad_fees, bundle_id=ho['bundle_id'], decision_ms=dec)['valid'])

        bad_size = _sample_prepare_plan(ho['bundle_id'], 'o_x', 'BTCUSDT', dec)
        bad_size['sizing_and_costs']['reference_notional_usd'] = 999_999.0
        self.assertFalse(comp.validate_plan_v2(bad_size, bundle_id=ho['bundle_id'], decision_ms=dec)['valid'])

    def test_compiler_binding_missing_dispositions_and_focused_repair(self):
        dec = 1_800_000_000_000
        batch = {
            'schema': comp.BATCH_SCHEMA,
            'batch_id': 'b1',
            'bundle_id': 'c04b-bindtest',
            'opportunities': [
                {'opportunity_id': 'opp_a', 'symbol': 'BTCUSDT', 'direction': 'long',
                 'scenarios': [{'scenario_id': 'opp_a_s1', 'direction': 'long'}]},
                {'opportunity_id': 'opp_b', 'symbol': 'ETHUSDT', 'direction': 'short', 'scenarios': []},
            ],
            'shared_context': {'decision_ms': dec},
            'compiler_config': comp.DEFAULT_CONFIG,
            'execution_authorized': False,
        }
        # First proposal is missing PARTIAL_EXIT fraction; repair_fn fixes it. opp_b omitted -> missing_dispositions!
        def broken_compiler(b):
            p = _sample_prepare_plan(b['bundle_id'], 'opp_a', 'BTCUSDT', dec)
            p['management_rules'][0].pop('fraction')
            p['direction'] = 'long'
            return [p]

        def repair_fn(prop, errs, b):
            if any('fraction' in e['path'] for e in errs):
                prop['management_rules'][0]['fraction'] = 0.5
            return prop

        res = comp.compile_batch(batch, compiler_fn=broken_compiler, repair_fn=repair_fn,
                                 eligible_handles={'a' * 32})
        self.assertEqual(len(res['accepted_plans']), 1)
        self.assertEqual(res['repaired_count'], 1)
        self.assertEqual(res['accepted_plans'][0]['repair_attempts'], 1)
        self.assertEqual(res['missing_dispositions'], ['opp_b'])
        self.assertFalse(res['dispositions_complete'])

        # Direction contradiction & ineligible handle MUST be rejected!
        def bad_bind_compiler(b):
            p = _sample_prepare_plan(b['bundle_id'], 'opp_a', 'BTCUSDT', dec)
            p['direction'] = 'short'  # contradicts authoritative 'long'
            return [p]

        r2 = comp.compile_batch(batch, compiler_fn=bad_bind_compiler, eligible_handles={'b' * 32})
        self.assertEqual(r2['accepted_plans'], [])
        self.assertEqual(len(r2['rejected_plans']), 1)
        paths = {e['path'] for e in r2['rejected_plans'][0]['errors']}
        self.assertIn('direction', paths)
        self.assertIn('live_evidence_handles', paths)

    def test_strategy_compilation_skill_modernized(self):
        skill = (RUNTIME.parent / 'skills' / 'openbot-strategy-compilation' / 'SKILL.md').read_text(encoding='utf-8')
        for req in ('openbot-c05-plan-v2', 'entry_expiry_ts', 'reassessment_deadline_ts',
                    'position_management_horizon_ts', 'market_dependency_profile', 'adaptive_cooldown_ms',
                    'Basis is permanently retired'):
            self.assertIn(req, skill)
        self.assertNotIn('BASIS_API_KEY2', skill)
        self.assertNotIn('Two total fixture', skill)


if __name__ == '__main__':
    unittest.main()
