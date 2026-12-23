"""Workstream 4 tests: intelligence_state governance, atomic publish, invalidation,
preflight routing/deltas, scope isolation, and c03_handover validation.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import comp01_core as core
import handover as ho
import intelligence_state as ist
import market_cache as mc
import preflight as pf

STEP_4H = core.IV_MS['4h']


def _base_state(run_id='run-1', rev=1, scope='complete', pub='published', cutoff=1_000_000, shas=None):
    shas = shas or {}
    h_nat_sha = shas.get('h_native', '1' * 64)
    h_vp_sha = shas.get('h_vp_ok', '2' * 64)
    h_oth_sha = shas.get('h_other', '3' * 64)
    return {
        'schema': ist.STATE_SCHEMA,
        'revision': rev,
        'run_id': run_id,
        'publication_status': pub,
        'scope_executed': scope,
        'timestamps': {
            'anchor_cutoff_ms': cutoff,
            'last_complete_cutoff_ms': cutoff if (scope == 'complete' and pub == 'published') else None,
            'latest_live_observation_ms': cutoff + 1000,
            'decision_ms': cutoff + 2000,
            'published_ms': cutoff + 3000,
        },
        'evidence_registry': {
            'h_native': {
                'source_type': 'native_closed_kline_math', 'archive_run_id': run_id,
                'source_path': 'results/h_native.json', 'sha256': h_nat_sha, 'cutoff_ms': cutoff,
                'observed_ms': cutoff + 100, 'eligibility': 'eligible_authoritative', 'status': 'valid',
            },
            'h_vp_ok': {
                'source_type': 'basis_profile', 'archive_run_id': run_id,
                'source_path': 'results/h_vp_ok.json', 'sha256': h_vp_sha, 'cutoff_ms': cutoff,
                'observed_ms': cutoff + 200, 'eligibility': 'complete_reconciled', 'status': 'complete_reconciled',
            },
            'h_other': {
                'source_type': 'native_closed_kline_math', 'archive_run_id': run_id,
                'source_path': 'results/h_other.json', 'sha256': h_oth_sha, 'cutoff_ms': cutoff,
                'observed_ms': cutoff + 100, 'eligibility': 'eligible_authoritative', 'status': 'valid',
            },
        },
        'benchmark_state': {
            'claims': [{
                'id': 'claim-btc-range', 'statement': 'BTC rotating in range',
                'supporting_refs': [{'handle_id': 'h_native', 'field': 'close', 'scope': 'closed_bar'}],
                'state': 'active', 'validated_ms': cutoff + 2000,
            }],
            'decision_boundaries': [{
                'id': 'btc-4h-poc', 'symbol': 'BTCUSDT', 'lane': '4h',
                'level': 44100.0, 'breach_direction': 'above', 'reference_type': 'fixed_causal',
                'supporting_refs': [{'handle_id': 'h_vp_ok', 'field': 'poc'}],
            }],
            'active_rivals': [],
        },
        'external_clock': [
            {'event_id': 'ev-1', 'name': 'Macro release', 'event_ms': cutoff + 3_600_000},
        ],
        'hypotheses': [
            {
                'id': 'ETHUSDT:1h:reclaim', 'state': 'developing', 'tier': 'priority',
                'rationale': 'Developing reclaim', 'supporting_handles': ['h_native'],
                'dependent_claim_ids': ['claim-btc-range'], 'rivals': [],
                'last_validated_ms': cutoff + 2000, 'reconsider_if': ['BTC closes above 45000'],
                'transition_history': [],
            },
            {
                'id': 'ZROUSDT:1h:independent', 'state': 'developing', 'tier': 'reserve',
                'rationale': 'Independent quiet compression', 'supporting_handles': ['h_other'],
                'dependent_claim_ids': [], 'rivals': [],
                'last_validated_ms': cutoff + 2000, 'reconsider_if': ['Break of 1H low'],
                'transition_history': [],
            },
        ],
        'continuation_recommendation': {
            'recommended_next_scope': 'partial',
            'reason': 'Valid state; monitor at next invocation.',
            'monitoring_disclaimer': 'Invocation-driven; no monitoring between runs.',
        },
    }


class WS4IntelligenceStateTests(unittest.TestCase):
    def test_eligibility_gate_rejects_discrepant_unreconciled_partial_and_numeric_mismatch(self):
        import hashlib
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td) / 'runs'
            res_dir = runs / 'run-1' / 'results'
            res_dir.mkdir(parents=True)
            p_nat = res_dir / 'h_native.json'; p_nat.write_text(json.dumps({'close': 44000.0}), encoding='utf-8')
            p_vp = res_dir / 'h_vp_ok.json'; p_vp.write_text(json.dumps({'poc': 44100.0, 'provenance': {'tool': 'basis_profile', 'specialist_status': 'complete_reconciled', 'symbol': 'BTCUSDT', 'cutoff_ms': 1_000_000}}), encoding='utf-8')
            p_oth = res_dir / 'h_other.json'; p_oth.write_text(json.dumps({'close': 1.0}), encoding='utf-8')
            shas = {
                'h_native': hashlib.sha256(p_nat.read_bytes()).hexdigest(),
                'h_vp_ok': hashlib.sha256(p_vp.read_bytes()).hexdigest(),
                'h_other': hashlib.sha256(p_oth.read_bytes()).hexdigest(),
            }

            s = _base_state(shas=shas)
            self.assertTrue(ist.validate_intelligence_state(s, runs_root=runs, require_disk_verification=True))

            # Level mismatch (45000 vs artifact POC 44100) rejected even without expected_value!
            s_num = copy.deepcopy(s)
            s_num['benchmark_state']['decision_boundaries'][0]['level'] = 45000.0
            with self.assertRaisesRegex(ist.StateValidationError, 'level mismatch'):
                ist.validate_intelligence_state(s_num, runs_root=runs, require_disk_verification=True)

            # Discrepant, unreconciled, and partial profiles rejected on decision_boundary!
            for bad_status in ('provider_complete_discrepant', 'provider_complete_unreconciled', 'partial'):
                sb = copy.deepcopy(s)
                sb['evidence_registry']['h_vp_ok']['status'] = bad_status
                sb['evidence_registry']['h_vp_ok']['eligibility'] = bad_status
                with self.assertRaisesRegex(ist.StateValidationError, 'ineligible handle'):
                    ist.validate_intelligence_state(sb, runs_root=runs)

            # Missing handle rejected
            sm = copy.deepcopy(s)
            sm['hypotheses'][0]['supporting_handles'] = ['nonexistent']
            with self.assertRaisesRegex(ist.StateValidationError, 'unknown handle'):
                ist.validate_intelligence_state(sm)

            # Retired without explicit reason rejected
            sr = copy.deepcopy(s)
            sr['hypotheses'][0]['state'] = 'retired'
            with self.assertRaisesRegex(ist.StateValidationError, 'retirement_reason'):
                ist.validate_intelligence_state(sr)

            # Rolling reference requires lane + window
            srol = copy.deepcopy(s)
            srol['benchmark_state']['decision_boundaries'][0]['reference_type'] = 'rolling'
            srol['benchmark_state']['decision_boundaries'][0].pop('lane')
            with self.assertRaisesRegex(ist.StateValidationError, 'lane and window'):
                ist.validate_intelligence_state(srol)

    def test_invalidation_propagates_only_to_dependents(self):
        s = _base_state()
        updated, rep = ist.invalidate_evidence_handle(s, 'h_native', 'repaired', 'late bar corrected', at_ms=2_000_000)
        self.assertEqual(rep['affected_claims'], ['claim-btc-range'])
        self.assertEqual(rep['affected_hypotheses'], ['ETHUSDT:1h:reclaim'])
        by_id = {h['id']: h for h in updated['hypotheses']}
        self.assertEqual(by_id['ETHUSDT:1h:reclaim']['state'], 'requires_revalidation')
        self.assertTrue(by_id['ETHUSDT:1h:reclaim']['transition_history'])
        # Unrelated hypothesis untouched!
        self.assertEqual(by_id['ZROUSDT:1h:independent']['state'], 'developing')

    def test_atomic_publish_revision_guard_failed_run_isolation_and_clock_preservation(self):
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / 'state' / 'intelligence_state.json'
            s1 = _base_state(run_id='run-1', rev=1, scope='complete', pub='published', cutoff=100_000)
            pub1 = ist.publish_intelligence_state(sp, s1, require_disk_verification=False)
            self.assertEqual(pub1['timestamps']['last_complete_cutoff_ms'], 100_000)

            # Failed invalid update must NOT overwrite valid state!
            bad = _base_state(run_id='run-bad', rev=2, scope='complete', pub='published', cutoff=200_000)
            bad['evidence_registry']['h_vp_ok']['status'] = 'provider_complete_discrepant'
            with self.assertRaises(ist.StateValidationError):
                ist.publish_intelligence_state(sp, bad, expected_revision=1, require_disk_verification=False)
            disk = ist.load_intelligence_state(sp)
            self.assertEqual(disk['run_id'], 'run-1')
            self.assertEqual(disk['revision'], 1)

            # Partial run MUST NOT reset last_complete_cutoff_ms!
            s2 = _base_state(run_id='run-2', rev=2, scope='partial', pub='published_partial', cutoff=150_000)
            pub2 = ist.publish_intelligence_state(sp, s2, expected_revision=1, require_disk_verification=False)
            self.assertEqual(pub2['timestamps']['anchor_cutoff_ms'], 150_000)
            self.assertEqual(pub2['timestamps']['last_complete_cutoff_ms'], 100_000)

            # Concurrent stale revision rejected!
            s_stale = _base_state(run_id='run-stale', rev=2, scope='partial', pub='published_partial', cutoff=160_000)
            with self.assertRaises(ist.RevisionConflictError):
                ist.publish_intelligence_state(sp, s_stale, expected_revision=1, require_disk_verification=False)

            # Targeted merge preserves unrelated prior hypotheses AND preserves last_complete_cutoff_ms!
            patch_tgt = {
                'run_id': 'run-3-tgt',
                'publication_status': 'published_partial',
                'timestamps': {'anchor_cutoff_ms': 170_000, 'latest_live_observation_ms': 171_000},
                'evidence_registry': {
                    'h_zro_new': {'source_type': 'native_closed_kline_math', 'archive_run_id': 'run-3-tgt', 'source_path': 'results/z.json', 'sha256': '9' * 64, 'eligibility': 'eligible_authoritative', 'status': 'valid'},
                },
                'hypotheses': [{
                    'id': 'ZROUSDT:1h:independent', 'state': 'active', 'tier': 'priority',
                    'rationale': 'Targeted check upgraded', 'supporting_handles': ['h_zro_new'],
                    'dependent_claim_ids': [], 'rivals': [], 'last_validated_ms': 171_000, 'reconsider_if': [], 'transition_history': [],
                }],
            }
            merged = ist.merge_targeted_update(pub2, patch_tgt, at_ms=172_000)
            pub3 = ist.publish_intelligence_state(sp, merged, expected_revision=2, require_disk_verification=False)
            self.assertEqual(pub3['timestamps']['last_complete_cutoff_ms'], 100_000)
            ids = {h['id']: h['state'] for h in pub3['hypotheses']}
            self.assertEqual(ids['ETHUSDT:1h:reclaim'], 'developing')  # preserved untouched!
            self.assertEqual(ids['ZROUSDT:1h:independent'], 'active')  # updated cleanly!


class WS4PreflightAndHandoverTests(unittest.TestCase):
    def test_routing_and_preflight_scopes_and_breach_detection(self):
        # Cold state + explicit targeted request MUST preserve targeted scope (no forced complete sync)
        rt = pf.route_request_scope('targeted check on ZROUSDT', state=None, target_symbols=['ZROUSDT'])
        self.assertEqual(rt['sync_scope'], 'targeted')
        self.assertEqual(rt['initial_analytical_scope'], 'targeted')
        self.assertTrue(rt['disclosures'])

        # Generic fresh research with cold state -> broad sync, suggests complete
        rg_cold = pf.route_request_scope('Perform fresh market research.', state=None)
        self.assertEqual(rg_cold['sync_scope'], 'broad')
        self.assertEqual(rg_cold['initial_analytical_scope'], 'complete')

        # Generic fresh research with valid state < 24h -> broad sync, suggests partial
        s = _base_state(cutoff=10_000_000)
        rg_warm = pf.route_request_scope('Perform fresh market research.', state=s, now_ms=10_000_000 + 6 * 3_600_000)
        self.assertEqual(rg_warm['sync_scope'], 'broad')
        self.assertEqual(rg_warm['initial_analytical_scope'], 'partial')

        # Build cache with BTC closing above boundary (45500 > 45000), crypto coin, RWA coin, and INDEX
        with tempfile.TemporaryDirectory() as td:
            cache = mc.MarketCache(Path(td) / 'market_cache_v2.sqlite')
            ex = {'symbols': [
                {'symbol': 'BTCUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1},
                {'symbol': 'ETHUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1},
                {'symbol': 'PAXGUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'underlyingSubType': ['RWA'], 'onboardDate': 1},
                {'symbol': 'BTCDOMUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'INDEX', 'onboardDate': 1},
            ]}
            tax = mc.parse_universe_taxonomy(ex, [{'symbol': 'BTCUSDT', 'quoteVolume': '1000'}, {'symbol': 'ETHUSDT', 'quoteVolume': '500'}], top_n=2)
            cache.sync_contract_taxonomy(tax)
            for sym, c_end in [('BTCUSDT', 45500.0), ('ETHUSDT', 3200.0), ('PAXGUSDT', 2600.0)]:
                rows = []
                for i in range(36):
                    t = i * STEP_4H
                    p = c_end if i == 35 else c_end * 0.98
                    rows.append({'t': t, 'ct': t + STEP_4H - 1, 'o': p, 'h': p * 1.01, 'l': p * 0.99, 'c': p, 'v': 10.0, 'qv': p * 10.0, 'tb': 5.0, 'tq': p * 5.0, 'tc': 10})
                cache.upsert_klines(sym, '4h', rows, tax['metadata'][sym]['contract_type'], 'native')
            cutoff = 36 * STEP_4H - 1

            # Broad preflight detects breach, separates RWA & INDEX
            rep_b = pf.compute_preflight_attention(cache=cache, cutoff_ms=cutoff, sync_scope='broad', universe_taxonomy=tax, state=s, now_ms=cutoff)
            self.assertEqual(rep_b['universe_delta']['status'], 'observed')
            self.assertEqual(rep_b['universe_delta']['eligible_coin'], 3)
            self.assertEqual(rep_b['universe_delta']['rwa_count'], 1)
            self.assertEqual(rep_b['universe_delta']['index_excluded'], 1)
            self.assertEqual(len(rep_b['benchmark_boundary_breaches']), 1)
            self.assertEqual(rep_b['suggested_analytical_scope'], 'complete')

            # Targeted preflight does NOT claim whole-market stability
            rep_t = pf.compute_preflight_attention(cache=cache, cutoff_ms=cutoff, sync_scope='targeted', state=s, target_symbols=['BTCUSDT'], now_ms=cutoff)
            self.assertEqual(rep_t['universe_delta']['status'], 'not_observed_targeted_scope')

    def test_handover_schema_accepts_zero_or_many_priority_without_quotas(self):
        base = {
            'schema': ho.HANDOVER_SCHEMA, 'run_id': 'r1', 'cutoff_ms': 1000, 'scope': 'partial',
            'universe_denominators': {'eligible_coin': 517, 'evaluated_native': 517, 'rwa_tagged': 4, 'index_excluded': 2},
            'dependency_clusters': [{'id': 'btc_reclaim', 'members': []}],
            'priority': [], 'reserve': [], 'controls': [],
            'wider_evidence_index': {'native_math_handle': 'h_all'},
        }
        # 0 priority items is valid (no quota!)
        self.assertEqual(ho.validate_handover(base)['counts']['priority'], 0)
        # 18 priority items is also valid (no ceiling!)
        many = copy.deepcopy(base)
        many['priority'] = [{
            'opportunity_id': f'COIN{i}:1h:thesis', 'symbol': f'COIN{i}USDT', 'horizon': '1h',
            'origin_and_stage': 'developing', 'priority_rationale': 'Info gain',
            'remaining_consequential_question': 'Check auction?', 'evidence_handles': ['h1'],
            'nearby_references': [{'lane': '1h', 'pivot_type': 'swing_low', 'price': 0.6438, 'relation': 'above_observation'}],
        } for i in range(18)]
        self.assertEqual(ho.validate_handover(many, known_handles={'h1'})['counts']['priority'], 18)
        # Unknown handle rejected
        with self.assertRaisesRegex(ValueError, 'unknown handles'):
            ho.validate_handover(many, known_handles={'other'})
        # Targeted handover requires scoped_coverage_note
        tgt = copy.deepcopy(base); tgt['scope'] = 'targeted'
        with self.assertRaisesRegex(ValueError, 'scoped_coverage_note'):
            ho.validate_handover(tgt)


if __name__ == '__main__':
    unittest.main()
