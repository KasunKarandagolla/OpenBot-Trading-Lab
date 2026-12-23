"""Host integration regression tests for C04 Session 02:
- Authoritative atomic intelligence_state.json publication & preservation across complete/partial/targeted scopes
- Transitive dependency closure, cache repair review propagation & retry non-clearing
- Revision conflict, rollback isolation, and concurrent update safety
- Published-run attachment, observe_published authorization guard, and host-bound scenario reassessment
- Authoritative C05 consumer contract and CLI/chart-receipt end-to-end verification
"""
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(RUNTIME))

import comp01_core as core
import intelligence_state as ist
import market_cache as mc
import research_session as rs
from c04_consumer import consume_authoritative
from c04_context import read_json, sha256
from c04_frozen import FrozenSnapshot
from c04_handover import validate_draft
from c04_refresh import attach_published_run, build_confirmation_record, reassess_opportunity_scenarios
from c04_state import C04_STATE_KEY, C04_STATE_SCHEMA
from test_c04_offline import H, H2, context, draft, obs, price


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _write_json(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=2), encoding='utf-8')


def _qual_readiness(qid='long-retest'):
    p = price(op='gt', level=101)
    p['max_age_ms'] = 7_200_000
    return {
        'kind': 'all',
        'conditions': [
            p,
            {'kind': 'qualitative', 'id': qid, 'description': 'Constructive structural retest evidenced on closed bars.'},
        ],
    }


def _make_authoritative_env(root: Path, *, cutoff_ms=3600000, decision_ms=3600000):
    """Create a self-contained disposable host runs_root + state/intelligence_state.json + snapshot."""
    runs_root = root / 'runs'
    run_id = 'research-20261217T100000Z-host0001'
    run_dir = runs_root / run_id
    owner = run_dir / 'owner'
    research = run_dir / 'research'
    out = research / 'c03_out'
    res_dir = out / 'results'
    res_dir.mkdir(parents=True, exist_ok=True)
    owner.mkdir(parents=True, exist_ok=True)

    # Create primary artifact (H) and a transitive dependency artifact (H2)
    dep_obj = {
        'handle': H2,
        'provenance': {'tool': 'native_closed_kline_math', 'cutoff_ms': cutoff_ms, 'created_ms': cutoff_ms},
        'rows': [{'symbol': 'EXAMPLEUSDT', 'lane': '1h', 'close': 100.0, 'observed_ms': cutoff_ms}],
    }
    _write_json(res_dir / f'{H2}.json', dep_obj)

    art_obj = {
        'handle': H,
        'provenance': {
            'tool': 'native_closed_kline_math',
            'cutoff_ms': cutoff_ms,
            'created_ms': cutoff_ms,
            'handles': [H2],
        },
        'rows': [{
            'symbol': 'EXAMPLEUSDT',
            'lane': '1h',
            'values': {'invalidation': 98.0, 'obstacle': 103.0, 'destination': 110.0},
            'observed_ms': cutoff_ms,
        }],
    }
    _write_json(res_dir / f'{H}.json', art_obj)

    ho = {
        'schema': 'openbot-c03-handover-v1.1',
        'run_id': run_id,
        'cutoff_ms': cutoff_ms,
        'scope': 'complete',
        'universe_denominators': {'eligible_coin': 1, 'evaluated_native': 1},
        'priority': [{
            'opportunity_id': 'upstream',
            'symbol': 'EXAMPLEUSDT',
            'horizon': '1h',
            'conditional_direction': 'long',
            'thesis': 'Valid long thesis.',
            'origin_and_stage': 'retest',
            'remaining_consequential_question': 'Reclaim 101?',
            'competing_interpretations': ['Failure below 98'],
            'reconsideration_conditions': ['Close > 101'],
            'priority_rationale': 'Clean structural risk.',
            'evidence_handles': [H],
            'cluster_ids': [],
            'dependency_links': [{'kind': 'benchmark_regime', 'ref': 'BTCUSDT:regime'}],
            'liquidity_positioning_summary': {
                'qv24h_usd': {'status': 'unavailable', 'value': None, 'reason': 'not requested'},
                'oi_notional': {'status': 'unavailable', 'value': None, 'reason': 'not requested'},
                'funding': {'status': 'unavailable', 'rate_pct': None, 'cadence_hours': None, 'reason': 'not requested'},
                'slippage': {'status': 'unavailable', 'buy_bps': None, 'sell_bps': None, 'reason': 'not requested'},
            },
            'nearby_references': [{'lane': '1h', 'pivot_type': 'resistance', 'price': 103.0, 'relation': 'above'}],
        }],
        'reserve': [],
        'controls': [],
        'dependency_clusters': [],
        'wider_evidence_index': {'native_math': [H]},
    }
    _write_json(out / 'c03_handover.json', ho)
    (out / 'C03_RESEARCH.md').write_text('# C03 Research\n', encoding='utf-8')
    (owner / 'MARKET_CONTEXT.md').write_text('# Market Context\n', encoding='utf-8')
    _write_json(owner / 'state.json', {
        'schema': 'openbot-research-run-v2',
        'run_id': run_id,
        'status': 'published',
        'cutoff_ms': cutoff_ms,
    })

    # Minimal valid frozen SQLite snapshot (10 1h closed bars ending at cutoff_ms)
    ev_dir = run_dir / 'c01_evidence'
    kl_dir = ev_dir / 'klines'
    kl_dir.mkdir(parents=True, exist_ok=True)
    csv_p = kl_dir / 'klines_EXAMPLEUSDT_1h.csv'
    bar_rows = []
    last_close_ms = cutoff_ms - 1
    for i in range(10):
        t = (i) * 3_600_000
        ct = t + 3_599_999
        bar_rows.append({'t': t, 'o': 99.0, 'h': 102.0, 'l': 98.5, 'c': 100.5, 'v': 1000.0, 'ct': ct, 'qv': 100500.0, 'tb': 500.0, 'tq': 50250.0, 'tc': 50})
    last_close_ms = bar_rows[-1]['ct']
    core.save_klines_csv(str(csv_p), bar_rows)
    manifest_info = mc.export_evidence_snapshot_from_files(
        run_dir,
        run_id,
        ['EXAMPLEUSDT'],
        ('1h',),
        cutoff_ms,
        [{
            'symbol': 'EXAMPLEUSDT',
            'lane': '1h',
            'path': str(csv_p),
            'sha256': sha256(csv_p),
            'allowed_root': str(kl_dir),
        }],
        artifact_lineage={'research/c03_out/c03_handover.json': sha256(out / 'c03_handover.json')},
    )

    state_path = root / 'state' / 'intelligence_state.json'
    reg = {
        H: ist.make_registry_entry(runs_root, run_id, f'research/c03_out/results/{H}.json', 'native_closed_kline_math', cutoff_ms, cutoff_ms),
        H2: ist.make_registry_entry(runs_root, run_id, f'research/c03_out/results/{H2}.json', 'native_closed_kline_math', cutoff_ms, cutoff_ms),
    }
    base_state = {
        'schema': ist.STATE_SCHEMA,
        'revision': 1,
        'run_id': run_id,
        'publication_status': 'published',
        'scope_executed': 'complete',
        'timestamps': {
            'anchor_cutoff_ms': cutoff_ms,
            'decision_ms': decision_ms,
            'published_ms': decision_ms,
            'last_complete_cutoff_ms': cutoff_ms,
            'latest_live_observation_ms': None,
        },
        'evidence_registry': reg,
        'benchmark_state': {'claims': [], 'decision_boundaries': []},
        'hypotheses': [],
        'external_clock': [],
        'continuation_recommendation': {'monitoring_disclaimer': 'Invocation-driven only; no monitoring.'},
    }
    ist.publish_intelligence_state(state_path, base_state, expected_revision=0, runs_root=runs_root, require_disk_verification=True)

    ctx = {
        'schema': 'openbot-c04-context-v1',
        'source_run_id': run_id,
        'source_cutoff_ms': cutoff_ms,
        'source_scope': 'complete',
        'handover_sha256': sha256(out / 'c03_handover.json'),
        'handover_digest_pinned': True,
        'decision_ms': decision_ms,
        'candidates': [{'opportunity_id': 'upstream', 'symbol': 'EXAMPLEUSDT'}],
        'evidence_status': {H: {'eligible': True}},
    }

    chart_dir = root / 'charts'
    chart_dir.mkdir(parents=True, exist_ok=True)
    with FrozenSnapshot(run_dir, expected_run_id=run_id, expected_cutoff_ms=cutoff_ms, expected_sha256=manifest_info['evidence_snapshot']['sha256']) as snap:
        chart_res = snap.chart('EXAMPLEUSDT', '1h', chart_dir / 'example_1h.png', 10, include_oi=False)
        from c04_visual_receipts import store_chart_receipt
        store_chart_receipt(chart_dir, chart_res)

    d = draft()
    d['source_run_id'] = run_id
    d['source_cutoff_ms'] = cutoff_ms
    d['source_handover_sha256'] = ctx['handover_sha256']
    d['decision_ms'] = decision_ms
    d['base_state_revision'] = 1
    opp = d['opportunities'][0]
    opp['supporting_handles'] = [H]
    opp['conditions']['readiness'] = _qual_readiness('long-retest')
    opp['conditions']['invalidation']['max_age_ms'] = 7_200_000
    opp['conditions']['expiry'] = {'kind': 'clock_at_or_after', 'at_ms': cutoff_ms + 86_400_000}
    sc = opp['scenarios'][0]
    sc['entry_region']['origin_handles'] = [H]
    sc['invalidation']['binding'] = {'handle_id': H, 'field': 'rows.0.values.invalidation', 'symbol': 'EXAMPLEUSDT', 'lane': '1h'}
    sc['references'][0]['binding'] = {'handle_id': H, 'field': 'rows.0.values.obstacle', 'symbol': 'EXAMPLEUSDT', 'lane': '1h'}
    sc['references'][1]['binding'] = {'handle_id': H, 'field': 'rows.0.values.destination', 'symbol': 'EXAMPLEUSDT', 'lane': '1h'}
    sc['conditions'] = copy.deepcopy(opp['conditions'])
    sc['friction'] = {
        'slippage': {'status': 'unknown', 'notional_usd': None, 'buy_bps': None, 'sell_bps': None},
        'fee_rt_bps_assumed': None,
        'extra_spread_bps_assumed': None,
        'slippage_includes_spread': None,
    }
    opp['visual_records'] = [{
        'symbol': 'EXAMPLEUSDT',
        'lane': '1h',
        'chart_sha256': chart_res['sha256'],
        'observation': 'Closed 1h bar held above 98 invalidation at 100.5.',
        'material_change': True,
        'adjudication': {
            'verdict': 'confirmed',
            'numerical_checks': ['Last closed 1h candle at cutoff_ms closed at 100.5.'],
            'supporting_handles': [H],
            'exact_checks': [{'kind': 'frozen_bar', 'close_ms': last_close_ms, 'field': 'c', 'expected': 100.5}],
        },
    }]
    return {
        'root': root,
        'runs_root': runs_root,
        'run_id': run_id,
        'run_dir': run_dir,
        'state_path': state_path,
        'chart_dir': chart_dir,
        'cutoff_ms': cutoff_ms,
        'decision_ms': decision_ms,
        'context': ctx,
        'draft': d,
        'manifest_info': manifest_info,
        'chart_res': chart_res,
    }


class Session02StateAndLifecycleTests(unittest.TestCase):
    def test_authoritative_c04_publish_and_preservation_across_upstream_scopes(self):
        with tempfile.TemporaryDirectory() as td:
            env = _make_authoritative_env(Path(td), cutoff_ms=36_000_000, decision_ms=36_000_000)
            with FrozenSnapshot(env['run_dir'], expected_run_id=env['run_id'], expected_cutoff_ms=env['cutoff_ms']) as snap:
                pub, receipt = ist.publish_c04_intelligence(
                    env['state_path'],
                    env['draft'],
                    env['context'],
                    runs_root=env['runs_root'],
                    expected_revision=1,
                    chart_dir=env['chart_dir'],
                    snapshot=snap,
                    at_ms=36_000_100,
                )
            self.assertEqual(pub['revision'], 2)
            self.assertEqual(pub['timestamps']['last_complete_cutoff_ms'], 36_000_000)
            self.assertEqual(pub[C04_STATE_KEY]['schema'], C04_STATE_SCHEMA)
            self.assertEqual(len(pub[C04_STATE_KEY]['history']), 1)
            self.assertEqual(receipt['requested_preparation_count'], 1)

            # Upstream partial/complete/targeted runs preserve c04_intelligence and its transitive handles
            for idx, (scope, pstatus) in enumerate([('partial', 'published_partial'), ('complete', 'published'), ('targeted', 'published_partial')], start=1):
                cur = ist.load_intelligence_state(env['state_path'])
                # Candidate state from upstream omits H2 and c04_intelligence; resolve_and_promote_evidence must preserve both!
                cand = {
                    'schema': ist.STATE_SCHEMA,
                    'revision': cur['revision'] + 1,
                    'run_id': env['run_id'],
                    'publication_status': pstatus,
                    'scope_executed': scope,
                    'timestamps': {
                        'anchor_cutoff_ms': env['cutoff_ms'] + idx * 1000,
                        'decision_ms': env['decision_ms'] + idx * 1000,
                        'published_ms': env['decision_ms'] + idx * 1000,
                        'last_complete_cutoff_ms': env['cutoff_ms'] if scope == 'complete' else None,
                        'latest_live_observation_ms': None,
                    },
                    'evidence_registry': {},
                    'benchmark_state': {'claims': [], 'decision_boundaries': []},
                    'hypotheses': [],
                    'external_clock': [],
                    'continuation_recommendation': {'monitoring_disclaimer': 'Invocation-driven only; no monitoring.'},
                }
                if scope == 'targeted':
                    patch = {
                        'run_id': env['run_id'],
                        'publication_status': 'published_partial',
                        'timestamps': cand['timestamps'],
                        'evidence_registry': {},
                        'hypotheses': [],
                    }
                    merged = ist.merge_targeted_update(cur, patch, at_ms=env['decision_ms'] + idx * 1000)
                    out_state = ist.publish_intelligence_state(
                        env['state_path'], merged, expected_revision=cur['revision'], runs_root=env['runs_root'], require_disk_verification=True
                    )
                else:
                    promoted, _ = ist.resolve_and_promote_evidence(
                        cand, prior_state=cur, runs_root=env['runs_root'], current_run_id=env['run_id']
                    )
                    self.assertIn(H, promoted['evidence_registry'])
                    self.assertIn(H2, promoted['evidence_registry'])
                    out_state = ist.publish_intelligence_state(
                        env['state_path'], promoted, expected_revision=cur['revision'], runs_root=env['runs_root'], require_disk_verification=True
                    )
                self.assertIn(C04_STATE_KEY, out_state)
                self.assertEqual(len(out_state[C04_STATE_KEY]['history']), 1)

    def test_transitive_invalidation_repair_propagation_and_retry_non_clearing(self):
        with tempfile.TemporaryDirectory() as td:
            env = _make_authoritative_env(Path(td), cutoff_ms=36_000_000, decision_ms=36_000_000)
            with FrozenSnapshot(env['run_dir'], expected_run_id=env['run_id'], expected_cutoff_ms=env['cutoff_ms']) as snap:
                pub, _ = ist.publish_c04_intelligence(
                    env['state_path'], env['draft'], env['context'], runs_root=env['runs_root'],
                    expected_revision=1, chart_dir=env['chart_dir'], snapshot=snap, at_ms=36_000_100,
                )

            # Invalidate transitive dependency handle H2 -> must flag dossier for review
            oid = env['draft']['opportunities'][0]['opportunity_id']
            inv_state, inv_rep = ist.invalidate_evidence_handle(pub, H2, 'discrepant', 'upstream gap', at_ms=36_000_200)
            self.assertIn(oid, inv_rep['affected_c04_opportunities'])
            self.assertTrue(any('transitive_dependency_changed:' + H2 in r for r in inv_state[C04_STATE_KEY]['requires_review'][oid]))

            # Symbol repair propagation also flags dossier
            rep_state, rep_summary = ist.invalidate_symbols_after_repair(pub, ['EXAMPLEUSDT'], 'cache_gap_fix', at_ms=36_000_300)
            self.assertIn(oid, rep_summary['affected_c04_opportunities'])
            rep_state['revision'] = pub['revision'] + 1
            published_rep = ist.publish_intelligence_state(
                env['state_path'], rep_state, expected_revision=pub['revision'], runs_root=env['runs_root'], require_disk_verification=True, repaired_symbols=['EXAMPLEUSDT']
            )
            self.assertTrue(published_rep[C04_STATE_KEY]['requires_review'].get(oid))

            # Upstream publication cannot clear requires_review or replace C04 history
            tampered = copy.deepcopy(published_rep)
            tampered['revision'] = published_rep['revision'] + 1
            tampered[C04_STATE_KEY]['requires_review'] = {}
            with self.assertRaises(ist.StateValidationError):
                ist.publish_intelligence_state(env['state_path'], tampered, expected_revision=published_rep['revision'], runs_root=env['runs_root'])

            # Mere repeated identical C04 draft MUST NOT clear requires_review
            retry_draft = copy.deepcopy(env['draft'])
            retry_draft['base_state_revision'] = published_rep['revision']
            with FrozenSnapshot(env['run_dir'], expected_run_id=env['run_id'], expected_cutoff_ms=env['cutoff_ms']) as snap:
                after_retry, _ = ist.publish_c04_intelligence(
                    env['state_path'], retry_draft, env['context'], runs_root=env['runs_root'],
                    expected_revision=published_rep['revision'], chart_dir=env['chart_dir'], snapshot=snap, at_ms=36_000_400,
                )
            self.assertTrue(after_retry[C04_STATE_KEY]['requires_review'].get(oid))

            # Explicit new revision (revision=2) clears review only after clean re-validation
            rev2 = copy.deepcopy(env['draft'])
            rev2['base_state_revision'] = after_retry['revision']
            rev2['opportunities'][0]['revision'] = 2
            with FrozenSnapshot(env['run_dir'], expected_run_id=env['run_id'], expected_cutoff_ms=env['cutoff_ms']) as snap:
                after_rev2, _ = ist.publish_c04_intelligence(
                    env['state_path'], rev2, env['context'], runs_root=env['runs_root'],
                    expected_revision=after_retry['revision'], chart_dir=env['chart_dir'], snapshot=snap, at_ms=36_000_500,
                )
            self.assertEqual(after_rev2[C04_STATE_KEY]['requires_review'], {})

    def test_revision_conflict_rollback_and_concurrent_publish_guard(self):
        with tempfile.TemporaryDirectory() as td:
            env = _make_authoritative_env(Path(td), cutoff_ms=36_000_000, decision_ms=36_000_000)

            # Reject legacy draft missing scenario conditions (rollback leaves no staging file & state untouched)
            legacy_draft = copy.deepcopy(env['draft'])
            legacy_draft['opportunities'][0]['scenarios'][0].pop('conditions')
            with self.assertRaises(ist.StateValidationError):
                ist.publish_c04_intelligence(
                    env['state_path'], legacy_draft, env['context'], runs_root=env['runs_root'], expected_revision=1, at_ms=36_000_100
                )
            self.assertFalse((env['state_path'].parent / 'intelligence_state.staging.json').exists())
            self.assertEqual(ist.load_intelligence_state(env['state_path'])['revision'], 1)

            # Concurrent race on expected_revision=1: exactly one succeeds, one raises RevisionConflictError
            results = []
            barrier = threading.Barrier(2)

            def _worker(c04_run_id):
                d_copy = copy.deepcopy(env['draft'])
                d_copy['c04_run_id'] = c04_run_id
                barrier.wait()
                try:
                    with FrozenSnapshot(env['run_dir'], expected_run_id=env['run_id'], expected_cutoff_ms=env['cutoff_ms']) as snap:
                        pub, _ = ist.publish_c04_intelligence(
                            env['state_path'], d_copy, env['context'], runs_root=env['runs_root'],
                            expected_revision=1, chart_dir=env['chart_dir'], snapshot=snap, at_ms=36_000_100,
                        )
                    results.append(('ok', pub['revision']))
                except ist.RevisionConflictError:
                    results.append(('conflict', None))

            t1 = threading.Thread(target=_worker, args=('c04-w1',))
            t2 = threading.Thread(target=_worker, args=('c04-w2',))
            t1.start(); t2.start(); t1.join(); t2.join()
            self.assertEqual(sorted(r[0] for r in results), ['conflict', 'ok'])
            self.assertEqual(ist.load_intelligence_state(env['state_path'])['revision'], 2)


class Session02RefreshAndConsumerTests(unittest.TestCase):
    def test_published_attachment_revalidate_guard_and_scenario_reassessment(self):
        with tempfile.TemporaryDirectory() as td:
            env = _make_authoritative_env(Path(td), cutoff_ms=36_000_000, decision_ms=36_000_000)
            settings_obj = {
                'schema': 'openbot-research-settings-v1',
                'runs_dir': str(env['runs_root']),
                'state_dir': str(env['state_path'].parent),
                'public_network_authorized': False,
            }
            # Existing revalidate guard remains strict for published runs even if public network were authorized
            with self.assertRaises(PermissionError):
                rs.observe_published(settings_obj, env['run_id'], ['EXAMPLEUSDT'], authorized=False)
            settings_obj['public_network_authorized'] = True
            with self.assertRaises(ValueError):
                rs.revalidate(settings_obj, env['run_id'], ['EXAMPLEUSDT'], authorized=True)
            with self.assertRaises(PermissionError):
                rs.observe_published(settings_obj, env['run_id'], ['EXAMPLEUSDT'], authorized=False)

            # Stage a hash-verified post-publication observation fixture (bar 1: breach <98, bar 2: recovery >101)
            obs_dir = env['run_dir'] / 'research' / 'later_observations' / 'obs001'
            obs_dir.mkdir(parents=True, exist_ok=True)
            k_csv = obs_dir / 'klines_EXAMPLEUSDT_1h.csv'
            t1, ct1 = 36_000_000, 39_599_999
            t2, ct2 = 39_600_000, 43_199_999
            core.save_klines_csv(str(k_csv), [
                {'t': t1, 'o': 100.5, 'h': 100.8, 'l': 96.5, 'c': 97.0, 'v': 900.0, 'ct': ct1, 'qv': 87300.0, 'tb': 400.0, 'tq': 38800.0, 'tc': 40},
                {'t': t2, 'o': 97.0, 'h': 103.5, 'l': 96.9, 'c': 103.0, 'v': 1100.0, 'ct': ct2, 'qv': 113300.0, 'tb': 700.0, 'tq': 72100.0, 'tc': 55},
            ])
            obs_json = obs_dir / 'observation.json'
            _write_json(obs_json, {
                'run_id': env['run_id'],
                'original_cutoff_ms': env['cutoff_ms'],
                'observation_cutoff_ms': ct2,
                'finished_ms': ct2,
                'post_publication': True,
                'snapshot_rows': [],
                'closed_histories': [{
                    'symbol': 'EXAMPLEUSDT',
                    'lane': '1h',
                    'bars': 2,
                    'last_close_ms': ct2,
                    'close': 103.0,
                    'file': k_csv.name,
                    'sha256': sha256(k_csv),
                }],
            })

            attached = attach_published_run(
                env['runs_root'],
                env['run_id'],
                decision_ms=ct2,
                state_path=env['state_path'],
                observation_files=[obs_json],
                snapshot_symbols=['EXAMPLEUSDT'],
                snapshot_lanes=['1h'],
            )
            self.assertTrue(attached['last_complete_cutoff_ms_unchanged'])
            self.assertEqual(attached['last_complete_cutoff_ms'], env['cutoff_ms'])
            self.assertEqual(len(attached['observations']), 12)

            # Build host-bound confirmation record at ct2
            reg = ist.load_intelligence_state(env['state_path'])['evidence_registry']
            from c04_context import EvidenceReader
            reader = EvidenceReader(reg, env['runs_root'], ct2)
            conf_rec = build_confirmation_record(
                qualitative_id='long-retest',
                value=True,
                observed_ms=ct2,
                available_ms=ct2,
                decision_ms=ct2,
                state_revision=1,
                source_handles=[H],
                reader=reader,
                rationale='Reclaim verified on closed bars.',
            )

            # Even though bar ct2 recovered to 103.0 and confirmation was given, prior breach at ct1 keeps scenario invalidated!
            reassessed = reassess_opportunity_scenarios(
                env['draft']['opportunities'][0],
                observations=attached['observations'],
                now_ms=ct2,
                confirmations_by_id={'long-retest': [conf_rec]},
                since_ms=env['cutoff_ms'],
            )
            self.assertTrue(reassessed['scenario_statuses'][0]['invalidation'])
            self.assertFalse(reassessed['scenario_statuses'][0]['structural_ready_supported'])
            self.assertTrue(reassessed['checkpoints']['s1']['prior_invalidated'])
            self.assertTrue(reassessed['disposition_unchanged'])
            self.assertFalse(reassessed['production_routable'])

            # Missing coverage (e.g. gap to ct2 + 3*3600s) -> unknown invalidation, blocks readiness
            reassessed_gap = reassess_opportunity_scenarios(
                env['draft']['opportunities'][0],
                observations=[o for o in attached['observations'] if o['observed_ms'] != ct1],
                now_ms=ct2,
                confirmations_by_id={'long-retest': [conf_rec]},
                since_ms=env['cutoff_ms'],
            )
            self.assertIsNone(reassessed_gap['scenario_statuses'][0]['invalidation'])
            self.assertFalse(reassessed_gap['scenario_statuses'][0]['structural_ready_supported'])

            # Tampered observation CSV fails closed
            k_csv.write_text('corrupted\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                attach_published_run(
                    env['runs_root'], env['run_id'], decision_ms=ct2, observation_files=[obs_json]
                )

    def test_authoritative_c05_consumer_contract_gates(self):
        with tempfile.TemporaryDirectory() as td:
            env = _make_authoritative_env(Path(td), cutoff_ms=36_000_000, decision_ms=36_000_000)
            with FrozenSnapshot(env['run_dir'], expected_run_id=env['run_id'], expected_cutoff_ms=env['cutoff_ms']) as snap:
                pub, receipt = ist.publish_c04_intelligence(
                    env['state_path'], env['draft'], env['context'], runs_root=env['runs_root'],
                    expected_revision=1, chart_dir=env['chart_dir'], snapshot=snap, at_ms=36_000_100,
                )

            # 1. Without confirmation, conditional preparation is allowed but NOT market readiness; unknown fees stay explicit obligations
            c05_prep = consume_authoritative(
                env['state_path'], env['draft'], receipt,
                runs_root=env['runs_root'], expected_state_revision=2,
                now_ms=36_000_000, max_decision_age_ms=60_000,
            )
            self.assertFalse(c05_prep['production_routable'])
            self.assertFalse(c05_prep['execution_authorized'])
            p0 = c05_prep['plans'][0]
            self.assertEqual(p0['status'], 'conditional_preparation_only')
            self.assertTrue(p0['conditional_preparation_allowed'])
            self.assertFalse(p0['market_readiness_verified'])
            self.assertFalse(p0['participation_authorized'])
            self.assertTrue(p0['actual_execution_economics_unknown'])
            self.assertTrue(any('fee_rt_bps_assumed is null' in x for x in p0['pending_execution_economics_obligations']))

            # 2. Same positive assertions, now through the authoritative archived-observation
            # and confirmation publication boundary rather than raw injected dictionaries.
            from test_c04_rc2_lifecycle import write_observation, confirmation_request
            now=39_599_999
            files=write_observation(env,'ready',[(36_000_000,102.0)],now)
            committed,_=ist.publish_c04_reassessment(env['state_path'],env['draft']['opportunities'][0]['opportunity_id'],
                runs_root=env['runs_root'],expected_revision=2,expected_opportunity_revision=1,now_ms=now,
                observation_receipts=files,confirmation_requests=[confirmation_request('s1','long-retest',now)],at_ms=now)
            c05_ready = consume_authoritative(
                env['state_path'], env['draft'], receipt,
                runs_root=env['runs_root'], expected_state_revision=committed['revision'],
                now_ms=now, max_decision_age_ms=7_200_000,
            )
            self.assertEqual(c05_ready['plans'][0]['status'], 'qualified_for_c05_evaluation')
            self.assertTrue(c05_ready['plans'][0]['market_readiness_verified'])
            self.assertFalse(c05_ready['plans'][0]['orders_constructed'])

            # 3. Stale decision blocks C05, even with a valid committed assessment.
            c05_stale = consume_authoritative(
                env['state_path'], env['draft'], receipt,
                runs_root=env['runs_root'], expected_state_revision=committed['revision'],
                now_ms=now, max_decision_age_ms=60_000,
            )
            self.assertEqual(c05_stale['plans'][0]['status'], 'blocked')
            self.assertTrue(any('decision_stale_for_c05' in b for b in c05_stale['plans'][0]['blockers']))

            # 4. Old receipt missing routing_contract_blockers is rejected
            bad_receipt = copy.deepcopy(receipt)
            bad_receipt['opportunities'][0].pop('routing_contract_blockers')
            with self.assertRaises(ValueError):
                consume_authoritative(
                    env['state_path'], env['draft'], bad_receipt,
                    runs_root=env['runs_root'], expected_state_revision=2,
                )

    def test_cli_list_tools_handle_alias_projection_and_chart_receipt_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            env = _make_authoritative_env(Path(td), cutoff_ms=36_000_000, decision_ms=36_000_000)
            cfg_p = Path(td) / 'c04_config.json'
            _write_json(cfg_p, {
                'case_root': str(env['run_dir']),
                'run_id': env['run_id'],
                'cutoff_ms': env['cutoff_ms'],
                'handover_sha256': env['context']['handover_sha256'],
                'decision_ms': env['decision_ms'],
                'registry_path': str(env['state_path']),
                'runs_root': str(env['runs_root']),
                'snapshot_dir': str(env['run_dir']),
                'snapshot_sha256': env['manifest_info']['evidence_snapshot']['sha256'],
                'chart_dir': str(Path(td) / 'cli_charts'),
                'output_dir': str(Path(td) / 'cli_out'),
                'direct_image_transport_verified': True,
            })
            cli = str(RUNTIME / 'c04_tool.py')
            r_list = subprocess.run([sys.executable, cli, '--config', str(cfg_p), 'list-tools'], capture_output=True, text=True, check=True)
            tools = json.loads(r_list.stdout)
            art_spec = next(t for t in tools if t['name'] == 'artifact')
            self.assertIn('handle_id', art_spec['input_schema']['required'])
            self.assertNotIn('description', art_spec['input_schema']['properties']['symbol'])

            # Canonical handle_id and legacy handle alias work; conflicting pair fails
            for arg_obj in ({'handle_id': H, 'symbol': 'EXAMPLEUSDT', 'fields': ['values.invalidation']}, {'handle': H, 'symbol': 'EXAMPLEUSDT', 'fields': ['values.invalidation']}):
                r_art = subprocess.run(
                    [sys.executable, cli, '--config', str(cfg_p), 'call', 'artifact', '--args-json', json.dumps(arg_obj)],
                    capture_output=True, text=True,
                )
                self.assertEqual(r_art.returncode, 0, msg=r_art.stderr)
                proj = json.loads(r_art.stdout)
                self.assertEqual(proj['values'][0]['path'], 'rows.0.values.invalidation')
                self.assertEqual(proj['values'][0]['value'], 98.0)

            r_bad = subprocess.run(
                [sys.executable, cli, '--config', str(cfg_p), 'call', 'artifact', '--args-json', json.dumps({'handle': H, 'handle_id': H2})],
                capture_output=True, text=True,
            )
            self.assertNotEqual(r_bad.returncode, 0)

            # frozen_chart writes .receipt.json sidecar and validate_draft verifies it
            r_ch = subprocess.run(
                [sys.executable, cli, '--config', str(cfg_p), 'call', 'frozen_chart', '--args-json', json.dumps({'symbol': 'EXAMPLEUSDT', 'lane': '1h', 'bars': 10, 'include_oi': False})],
                capture_output=True, text=True, check=True,
            )
            ch_out = json.loads(r_ch.stdout)
            self.assertTrue((Path(td) / 'cli_charts' / (ch_out['sha256'] + '.receipt.json')).is_file())
            d_cli = copy.deepcopy(env['draft'])
            d_cli['opportunities'][0]['visual_records'][0]['chart_sha256'] = ch_out['sha256']
            r_val = subprocess.run(
                [sys.executable, cli, '--config', str(cfg_p), 'call', 'validate_draft', '--args-json', json.dumps({'draft': d_cli, 'full_receipt': True})],
                capture_output=True, text=True, check=True,
            )
            val_out = json.loads(r_val.stdout)
            self.assertEqual(val_out['opportunities'][0]['routing_contract_blockers'], [])

    def test_two_sided_scenario_checkpoint_and_invalidation_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            env = _make_authoritative_env(Path(td), cutoff_ms=36_000_000, decision_ms=36_000_000)
            d2 = copy.deepcopy(env['draft'])
            opp = d2['opportunities'][0]
            opp['direction'] = 'two_sided'
            s_long = opp['scenarios'][0]
            s_short = copy.deepcopy(s_long)
            s_short['scenario_id'] = 's2_short'
            s_short['direction'] = 'short'
            s_short['entry_region'] = {'low': 100, 'high': 102, 'basis': 'Short origin', 'condition': 'Conditional', 'origin_handles': [H]}
            s_short['invalidation'] = {
                'level': 103.0, 'basis': 'Short invalidation', 'condition': 'Hourly close above 103',
                'observation_type': 'closed_bar', 'lane': '1h',
                'binding': {'handle_id': H, 'field': 'rows.0.values.obstacle', 'symbol': 'EXAMPLEUSDT', 'lane': '1h'},
            }
            s_short['references'] = [
                {'id': 'short_near', 'level': 98.0, 'role': 'obstacle', 'basis': 'Short obstacle',
                 'binding': {'handle_id': H, 'field': 'rows.0.values.invalidation', 'symbol': 'EXAMPLEUSDT', 'lane': '1h'}},
            ]
            p_short_ready = price(op='lt', level=101)
            p_short_ready['max_age_ms'] = 7_200_000
            p_short_inv = price(op='gt', level=103.0)
            p_short_inv['max_age_ms'] = 7_200_000
            s_short['conditions'] = {
                'wake': {'kind': 'clock_at_or_after', 'at_ms': 36_000_000},
                'readiness': {'kind': 'all', 'conditions': [p_short_ready, {'kind': 'qualitative', 'id': 'short-reject', 'description': 'Rejection confirmed'}]},
                'invalidation': p_short_inv,
                'expiry': {'kind': 'clock_at_or_after', 'at_ms': 36_000_000 + 86_400_000},
            }
            opp['scenarios'] = [s_long, s_short]

            with FrozenSnapshot(env['run_dir'], expected_run_id=env['run_id'], expected_cutoff_ms=env['cutoff_ms']) as snap:
                pub, receipt = ist.publish_c04_intelligence(
                    env['state_path'], d2, env['context'], runs_root=env['runs_root'],
                    expected_revision=1, chart_dir=env['chart_dir'], snapshot=snap, at_ms=36_000_100,
                )
            self.assertEqual(receipt['opportunities'][0]['routing_contract_blockers'], [])

            # Bar at 39_599_999 closes at 97.0 (breaks long invalidation <98, satisfies short readiness <101)
            ct1 = 39_599_999
            from c04_context import EvidenceReader
            reader = EvidenceReader(pub['evidence_registry'], env['runs_root'], ct1)
            short_conf = build_confirmation_record(
                qualitative_id='short-reject', value=True, observed_ms=ct1, available_ms=ct1,
                decision_ms=ct1, state_revision=2, source_handles=[H], reader=reader, rationale='Short rejection verified.',
            )
            bars = [
                {'symbol': 'EXAMPLEUSDT', 'observation_type': 'closed_bar', 'lane': '1h', 'observed_ms': 36_000_000, 'available_ms': 36_000_000, 'price': 100.5, 'eligible': True},
                {'symbol': 'EXAMPLEUSDT', 'observation_type': 'closed_bar', 'lane': '1h', 'observed_ms': ct1, 'available_ms': ct1, 'price': 97.0, 'eligible': True},
            ]
            reassessed = reassess_opportunity_scenarios(
                opp, observations=bars, now_ms=ct1, confirmations_by_id={'short-reject': [short_conf]}, since_ms=36_000_000,
            )
            by_sid = {s['scenario_id']: s for s in reassessed['scenario_statuses']}
            self.assertTrue(by_sid['s1']['invalidation'])
            self.assertFalse(by_sid['s1']['structural_ready_supported'])
            self.assertFalse(by_sid['s2_short']['invalidation'])
            self.assertTrue(by_sid['s2_short']['structural_ready_supported'])
            self.assertTrue(reassessed['checkpoints']['s1']['prior_invalidated'])
            self.assertFalse(reassessed['checkpoints']['s2_short']['prior_invalidated'])


if __name__ == '__main__':
    unittest.main()
