"""Independent-review correction regression tests (Findings 1-6)."""
import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import c03_mcp
import comp01_core as core
import handover as ho
import intelligence_state as ist
import market_cache as mc
import preflight as pf
from c03_evidence import ResultStore, write_json
from c03_research import Research

STEP_15M = core.IV_MS['15m']
STEP_1H = core.IV_MS['1h']
STEP_4H = core.IV_MS['4h']


def _sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


class Finding1EvidenceBindingRegressionTests(unittest.TestCase):
    def _fixture(self, td):
        runs = Path(td) / 'runs'
        res = runs / 'run-x' / 'results'
        res.mkdir(parents=True)
        vp = res / 'vp_ok.json'
        vp.write_text(json.dumps({
            'provenance': {'tool': 'basis_profile', 'specialist_status': 'complete_reconciled', 'symbol': 'BTCUSDT', 'cutoff_ms': 1000},
            'summary': {'poc': 44100.0},
            'rows': [{'status': 'evaluated', 'price': 44100.0}],
        }), encoding='utf-8')
        vp_bad = res / 'vp_bad.json'
        vp_bad.write_text(json.dumps({
            'provenance': {'tool': 'basis_profile', 'specialist_status': 'provider_complete_discrepant', 'symbol': 'BTCUSDT', 'cutoff_ms': 1000},
            'summary': {'poc': 44100.0},
            'rows': [{'status': 'invalid', 'price': 44100.0}],
        }), encoding='utf-8')
        reg_ok = ist.make_registry_entry(runs, 'run-x', 'results/vp_ok.json', 'basis_profile', 1000, 1010)
        state = {
            'schema': ist.STATE_SCHEMA, 'revision': 1, 'run_id': 'run-x',
            'publication_status': 'published', 'scope_executed': 'complete',
            'timestamps': {'anchor_cutoff_ms': 1000, 'last_complete_cutoff_ms': 1000, 'latest_live_observation_ms': 1010, 'decision_ms': 1020, 'published_ms': 1030},
            'evidence_registry': {'vp_ok': reg_ok},
            'benchmark_state': {
                'claims': [],
                'decision_boundaries': [{
                    'id': 'b1', 'symbol': 'BTCUSDT', 'lane': '1h', 'level': 44100.0,
                    'breach_direction': 'above', 'reference_type': 'fixed_causal',
                    'supporting_refs': [{'handle_id': 'vp_ok', 'field': 'summary.poc'}],
                }],
                'active_rivals': [],
            },
            'external_clock': [], 'hypotheses': [],
            'continuation_recommendation': {'recommended_next_scope': 'partial', 'reason': 'ok', 'monitoring_disclaimer': 'Invocation-driven; no monitoring between runs.'},
        }
        return runs, state, vp_bad

    def test_rejects_missing_lineage_and_fabricated_999999_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            runs, state, _ = self._fixture(td)
            self.assertTrue(ist.validate_intelligence_state(state, runs_root=runs, require_disk_verification=True))
            # Exact reviewer repro: strip archive_run_id/source_path and fabricate 999999
            bad = copy.deepcopy(state)
            del bad['evidence_registry']['vp_ok']['archive_run_id']
            del bad['evidence_registry']['vp_ok']['source_path']
            bad['benchmark_state']['decision_boundaries'][0]['level'] = 999999.0
            with self.assertRaises(ist.StateValidationError):
                ist.validate_intelligence_state(bad)
            # Even with valid archive_run_id/source_path/sha256, fabricated 999999 MUST fail!
            bad_lvl = copy.deepcopy(state)
            bad_lvl['benchmark_state']['decision_boundaries'][0]['level'] = 999999.0
            with self.assertRaisesRegex(ist.StateValidationError, 'level mismatch'):
                ist.validate_intelligence_state(bad_lvl, runs_root=runs, require_disk_verification=True)
            # Even 45000 vs 44100 MUST fail!
            bad_45k = copy.deepcopy(state)
            bad_45k['benchmark_state']['decision_boundaries'][0]['level'] = 45000.0
            with self.assertRaisesRegex(ist.StateValidationError, 'level mismatch'):
                ist.validate_intelligence_state(bad_45k, runs_root=runs, require_disk_verification=True)

    def test_rejects_self_declared_eligibility_when_artifact_is_discrepant(self):
        with tempfile.TemporaryDirectory() as td:
            runs, state, vp_bad = self._fixture(td)
            lying = copy.deepcopy(state)
            lying['evidence_registry']['vp_ok'] = {
                'source_type': 'basis_profile', 'archive_run_id': 'run-x',
                'source_path': 'results/vp_bad.json', 'sha256': _sha(vp_bad),
                'cutoff_ms': 1000, 'observed_ms': 1010,
                # Lied self-declared labels!
                'eligibility': 'complete_reconciled', 'status': 'complete_reconciled',
            }
            with self.assertRaisesRegex(ist.StateValidationError, 'provider_complete_discrepant'):
                ist.validate_intelligence_state(lying, runs_root=runs, require_disk_verification=True)

    def test_rejects_symbol_mismatch_and_preserves_invalidated_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            runs, state, _ = self._fixture(td)
            bad_sym = copy.deepcopy(state)
            bad_sym['benchmark_state']['decision_boundaries'][0]['symbol'] = 'ETHUSDT'
            with self.assertRaisesRegex(ist.StateValidationError, 'symbol mismatch'):
                ist.validate_intelligence_state(bad_sym, runs_root=runs, require_disk_verification=True)
            # Invalidated boundary transitions to requires_revalidation and remains preservable!
            inv, rep = ist.invalidate_evidence_handle(state, 'vp_ok', 'discrepant', 'volume mismatch')
            self.assertEqual(rep['affected_boundaries'], ['b1'])
            self.assertEqual(inv['benchmark_state']['decision_boundaries'][0]['state'], 'requires_revalidation')
            self.assertTrue(ist.validate_intelligence_state(inv, runs_root=runs, require_disk_verification=True))

    def test_rejects_caller_supplied_tolerance_overrides_and_enforces_bounded_tolerance(self):
        with tempfile.TemporaryDirectory() as td:
            runs, state, _ = self._fixture(td)
            # Exact reviewer repro: fabricated 999999 against 44100 bypassed previously via rel_tol=1.0
            bypass = copy.deepcopy(state)
            bypass['benchmark_state']['decision_boundaries'][0]['level'] = 999999.0
            bypass['benchmark_state']['decision_boundaries'][0]['supporting_refs'][0]['rel_tol'] = 1.0
            with self.assertRaisesRegex(ist.StateValidationError, 'untrusted tolerance'):
                ist.validate_intelligence_state(bypass, runs_root=runs, require_disk_verification=True)
            with self.assertRaisesRegex(ist.StateValidationError, 'untrusted tolerance'):
                ist.validate_intelligence_state(bypass)
            # Also reject abs_tol override even if level matches
            abs_ovr = copy.deepcopy(state)
            abs_ovr['benchmark_state']['decision_boundaries'][0]['supporting_refs'][0]['abs_tol'] = 1e9
            with self.assertRaisesRegex(ist.StateValidationError, 'untrusted tolerance'):
                ist.validate_intelligence_state(abs_ovr, runs_root=runs, require_disk_verification=True)
            # Also reject tolerance override on claim supporting_ref
            cl_ovr = copy.deepcopy(state)
            cl_ovr['benchmark_state']['claims'] = [{
                'id': 'c1', 'state': 'active',
                'supporting_refs': [{'handle_id': 'vp_ok', 'field': 'summary.poc', 'expected_value': 999999.0, 'rel_tol': 1.0}],
            }]
            with self.assertRaisesRegex(ist.StateValidationError, 'untrusted tolerance'):
                ist.validate_intelligence_state(cl_ovr, runs_root=runs, require_disk_verification=True)
            # Tight validator-controlled tolerance: tiny rounding passes, 44101 fails
            ok_near = copy.deepcopy(state)
            ok_near['benchmark_state']['decision_boundaries'][0]['level'] = 44100.01
            self.assertTrue(ist.validate_intelligence_state(ok_near, runs_root=runs, require_disk_verification=True))
            bad_1 = copy.deepcopy(state)
            bad_1['benchmark_state']['decision_boundaries'][0]['level'] = 44101.0
            with self.assertRaisesRegex(ist.StateValidationError, 'level mismatch'):
                ist.validate_intelligence_state(bad_1, runs_root=runs, require_disk_verification=True)

    def test_rejects_archive_run_id_and_source_path_traversal_on_resolve_and_register(self):
        with tempfile.TemporaryDirectory() as td:
            runs, state, _ = self._fixture(td)
            # Place a real decoy JSON outside runs_root that would match POC=44100 if traversal succeeded!
            outside = Path(td) / 'outside_run'
            outside.mkdir()
            decoy = outside / 'decoy.json'
            decoy.write_text(json.dumps({
                'provenance': {'tool': 'basis_profile', 'specialist_status': 'complete_reconciled', 'symbol': 'BTCUSDT', 'cutoff_ms': 1000},
                'summary': {'poc': 44100.0},
            }), encoding='utf-8')
            decoy_sha = _sha(decoy)
            for bad_run_id in ('../outside_run', '..\\outside_run', 'run-x/../outside_run', 'a/b', '.', '..', 'run..evil', 'CON', 'C:\\outside'):
                with self.assertRaises(ist.StateValidationError, msg=f'make_registry_entry accepted {bad_run_id!r}'):
                    ist.make_registry_entry(runs, bad_run_id, 'decoy.json', 'basis_profile', 1000)
                bad = copy.deepcopy(state)
                bad['evidence_registry']['vp_ok']['archive_run_id'] = bad_run_id
                bad['evidence_registry']['vp_ok']['source_path'] = 'decoy.json'
                bad['evidence_registry']['vp_ok']['sha256'] = decoy_sha
                with self.assertRaises(ist.StateValidationError, msg=f'validate accepted {bad_run_id!r} with runs_root'):
                    ist.validate_intelligence_state(bad, runs_root=runs, require_disk_verification=True)
                with self.assertRaises(ist.StateValidationError, msg=f'validate accepted {bad_run_id!r} without runs_root'):
                    ist.validate_intelligence_state(bad)
            for bad_src in ('../outside_run/decoy.json', 'results/../../outside_run/decoy.json', '/etc/passwd', 'C:/decoy.json', 'results\\..\\..\\outside_run\\decoy.json'):
                with self.assertRaises(ist.StateValidationError, msg=f'make_registry_entry accepted source_path {bad_src!r}'):
                    ist.make_registry_entry(runs, 'run-x', bad_src, 'basis_profile', 1000)
                bad = copy.deepcopy(state)
                bad['evidence_registry']['vp_ok']['source_path'] = bad_src
                with self.assertRaises(ist.StateValidationError, msg=f'validate accepted source_path {bad_src!r}'):
                    ist.validate_intelligence_state(bad, runs_root=runs, require_disk_verification=True)

    def test_repair_invalidation_helper(self):
        with tempfile.TemporaryDirectory() as td:
            runs, state, _ = self._fixture(td)
            state['hypotheses'] = [
                {'id': 'BTCUSDT:1h:h1', 'state': 'developing', 'supporting_handles': ['vp_ok'], 'dependent_claim_ids': [], 'transition_history': []},
                {'id': 'hyp_nmr_neg_funding_08z', 'symbol': 'NMRUSDT', 'state': 'developing', 'supporting_handles': ['vp_ok'], 'dependent_claim_ids': [], 'transition_history': []},
                {'id': 'ZROUSDT:1h:h2', 'state': 'developing', 'supporting_handles': ['vp_ok'], 'dependent_claim_ids': [], 'transition_history': []},
            ]
            # Touch only ETHUSDT -> none invalidated
            out0, rep0 = ist.invalidate_symbols_after_repair(state, ['ETHUSDT'], 'gap fix')
            self.assertEqual(rep0['affected_hypotheses'], [])
            # Touch BTCUSDT & NMRUSDT -> both legacy ID-prefix and explicit non-prefixed symbol transition
            out1, rep1 = ist.invalidate_symbols_after_repair(state, ['BTCUSDT', 'NMRUSDT'], 'overlap revision')
            self.assertIn('BTCUSDT:1h:h1', rep1['affected_hypotheses'])
            self.assertIn('hyp_nmr_neg_funding_08z', rep1['affected_hypotheses'])
            self.assertNotIn('ZROUSDT:1h:h2', rep1['affected_hypotheses'])
            self.assertEqual(out1['benchmark_state']['decision_boundaries'][0]['state'], 'requires_revalidation')


class Finding2HandoverValidationRegressionTests(unittest.TestCase):
    def _valid(self):
        h1 = 'a' * 32
        h2 = 'b' * 32
        return {
            'schema': ho.HANDOVER_SCHEMA, 'run_id': 'run-1', 'cutoff_ms': 1000, 'scope': 'complete',
            'universe_denominators': {'eligible_coin': 517, 'evaluated_native': 517, 'rwa_tagged': 4, 'index_excluded': 2},
            'dependency_clusters': [{'id': 'c1', 'members': ['BTCUSDT']}],
            'priority': [{
                'opportunity_id': 'BTCUSDT:1h:t', 'symbol': 'BTCUSDT', 'horizon': '1h', 'cluster_ids': ['c1'],
                'origin_and_stage': 'developing', 'priority_rationale': 'r', 'remaining_consequential_question': 'q',
                'evidence_handles': [h1],
            }],
            'reserve': [{'symbol': 'ETHUSDT', 'reason': 'watch', 'evidence_handles': [h2]}],
            'controls': [{'symbol': 'SOLUSDT', 'reason': 'control', 'evidence_handles': [h2]}],
            'wider_evidence_index': {'bm': h1},
        }, {h1, h2}, {'BTCUSDT', 'ETHUSDT', 'SOLUSDT'}

    def test_rejects_evaluated_exceeding_eligible_and_nonexistent_handles_everywhere(self):
        obj, handles, syms = self._valid()
        self.assertTrue(ho.validate_handover(obj, known_handles=handles, expected_run_id='run-1', expected_cutoff_ms=1000, expected_eligible_coin=517, known_symbols=syms)['valid'])
        # Exact reviewer repro 1: evaluated_native=9999 vs eligible_coin=517
        bad_den = copy.deepcopy(obj)
        bad_den['universe_denominators']['evaluated_native'] = 9999
        with self.assertRaisesRegex(ValueError, 'exceeds eligible_coin'):
            ho.validate_handover(bad_den, known_handles=handles)
        # Exact reviewer repro 2: nonexistent reserve handle
        bad_res = copy.deepcopy(obj)
        bad_res['reserve'][0]['evidence_handles'] = ['f' * 32]
        with self.assertRaisesRegex(ValueError, 'unknown handles'):
            ho.validate_handover(bad_res, known_handles=handles)
        # Nonexistent handle in wider_evidence_index
        bad_wide = copy.deepcopy(obj)
        bad_wide['wider_evidence_index']['bm'] = 'e' * 32
        with self.assertRaisesRegex(ValueError, 'unknown handle'):
            ho.validate_handover(bad_wide, known_handles=handles)
        # Unknown cluster_id
        bad_cl = copy.deepcopy(obj)
        bad_cl['priority'][0]['cluster_ids'] = ['missing_cluster']
        with self.assertRaisesRegex(ValueError, 'unknown cluster_id'):
            ho.validate_handover(bad_cl, known_handles=handles)
        # Run ID mismatch
        with self.assertRaisesRegex(ValueError, 'run_id mismatch'):
            ho.validate_handover(obj, known_handles=handles, expected_run_id='other-run')


class Finding3To6IntegrationRegressionTests(unittest.TestCase):
    def test_new_bounded_tools_registered_and_pillow_declared(self):
        for tool in ('prior_intelligence', 'register_evidence_handle', 'save_profile_segment',
                     'query_profile_segments', 'compose_profile', 'render_chart',
                     'prepare_visual_review', 'record_visual_adjudication', 'basis_detail_batch'):
            self.assertIn(tool, c03_mcp.TOOLS)
        req_txt = (Path(__file__).resolve().parents[1] / 'requirements.txt').read_text(encoding='utf-8')
        self.assertIn('Pillow', req_txt)

    def test_compulsory_wording_reconciled_in_guides_and_templates(self):
        root = Path(__file__).resolve().parents[2]
        for rel in ('SKILL.template.md', 'payload/runtime/SKILL.md', 'payload/runtime/BASIS_SPECIALIST_GUIDE.md'):
            txt = (root / rel).read_text(encoding='utf-8').lower()
            self.assertNotIn('pursuit is compulsory', txt, rel)
            self.assertNotIn('compulsory inquiry responsibility', txt, rel)

    def test_bounded_tools_roundtrip_segments_chart_visual_and_prior_intelligence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_dir = root / 'runs' / 'run-t1'
            out_dir = run_dir / 'research' / 'c03_out'
            out_dir.mkdir(parents=True)
            prior_p = run_dir / 'owner' / 'prior_intelligence_snapshot.json'
            prior_p.parent.mkdir(parents=True)
            write_json(prior_p, {
                'schema': ist.STATE_SCHEMA, 'revision': 4, 'run_id': 'run-0',
                'timestamps': {'last_complete_cutoff_ms': 1000},
                'hypotheses': [
                    {'id': 'BTCUSDT:1h:a'},
                    {'id': 'ETHUSDT:1h:b'},
                    {'id': 'hyp_nmr_neg_funding_08z', 'symbol': 'NMRUSDT'},
                    {'id': 'hyp_arb_coil', 'symbol': 'ARBUSDT'},
                    {'id': 'hyp_multi', 'symbols': ['SOLUSDT', 'JUPUSDT']},
                    {'id': 'BTCUSDT:override_test', 'symbol': 'DOGEUSDT'},
                ],
                'benchmark_state': {}, 'external_clock': [],
            })

            t0 = 1797480000000
            bars_1h = [{'t': t0 + i * STEP_1H, 'ct': t0 + (i + 1) * STEP_1H - 1, 'o': 44000.0, 'h': 44150.0, 'l': 43900.0, 'c': 44050.0 + i, 'v': 100.0, 'qv': 4.4e6, 'tb': 55.0, 'tq': 2.4e6} for i in range(40)]
            r = Research.__new__(Research)
            r.root = out_dir; r.store = ResultStore(out_dir / 'results'); r.run_id = 'run-t1'; r.cutoff = bars_1h[-1]['ct']
            r.position_manifest_sha = None
            r.evidence = Mock(); r.evidence.manifest_sha = 'sha-m'; r.evidence.mode = 'live_closed'; r.evidence.receipt_info = None; r.evidence.obj = {'source': 'test'}
            r.evidence.scope = Mock(side_effect=lambda s=None: s or ['BTCUSDT'])
            r.evidence.metadata = {'BTCUSDT': {'onboardDate': 1}}
            r.config = {'specialist_segments_db': str(root / 'state' / 'segs.sqlite'), 'prior_intelligence_file': str(prior_p)}
            r.get = Mock(return_value={'status': 'evaluated', 'rows': bars_1h, 'sha256': 'refsha'})
            r.position_record = Mock(return_value={'status': 'evaluated', 'rows': [{'timestamp': b['ct'], 'sumOpenInterest': '100000.0', 'sumOpenInterestValue': '4.4e9'} for b in bars_1h[-20:]]})

            # prior_intelligence bounded read: explicit symbol wins over ID prefix; legacy prefix still works
            pi = r.prior_intelligence(section='hypotheses', symbol='BTCUSDT')
            self.assertEqual([h['id'] for h in pi['hypotheses']], ['BTCUSDT:1h:a'])
            self.assertEqual(pi['revision'], 4)
            self.assertEqual([h['id'] for h in r.prior_intelligence(section='hypotheses', symbol='NMRUSDT')['hypotheses']], ['hyp_nmr_neg_funding_08z'])
            self.assertEqual([h['id'] for h in r.prior_intelligence(section='hypotheses', symbol='ARBUSDT')['hypotheses']], ['hyp_arb_coil'])
            self.assertEqual([h['id'] for h in r.prior_intelligence(section='hypotheses', symbol='JUPUSDT')['hypotheses']], ['hyp_multi'])
            self.assertEqual([h['id'] for h in r.prior_intelligence(section='hypotheses', symbol='DOGEUSDT')['hypotheses']], ['BTCUSDT:override_test'])

            # save_profile_segment -> query_profile_segments -> compose_profile
            h_of = r.store.put(
                [{'symbol': 'BTCUSDT', 'status': 'evaluated', 'value': {
                    'isError': False, 'items': [{
                        'evidenceType': 'executed_trades', 'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance',
                        'units': {'volume': 'base asset'}, 'dataAvailable': True, 'coverageComplete': True, 'capped': False,
                        'aggregateRows': 500, 'requestedMinutes': 60,
                        'from': '2026-12-17T02:40:00Z', 'to': '2026-12-17T03:39:00Z',
                        'bucketSize': 10, 'levelsShown': 2, 'levelsTotal': 2,
                        'buyVolume': 55.0, 'sellVolume': 45.0,
                        'footprint': [{'price': 44000, 'buy': 30, 'sell': 20}, {'price': 44010, 'buy': 25, 'sell': 25}],
                    }],
                }}],
                r.provenance('basis_specialist', name='orderflow_read', arguments={'symbol': 'BTCUSDT', 'market': 'futures', 'endTime': bars_1h[0]['ct'] + 1, 'minutes': 60, 'bucketSize': 10}),
            )['handle']
            # Adjust window timestamps cleanly for fixture
            saved_obj = r.store.load(h_of)
            from datetime import datetime, timezone
            saved_obj['rows'][0]['value']['items'][0]['from'] = datetime.fromtimestamp(bars_1h[0]['t'] / 1000, timezone.utc).isoformat().replace('+00:00', 'Z')
            saved_obj['rows'][0]['value']['items'][0]['to'] = datetime.fromtimestamp(bars_1h[0]['ct'] / 1000, timezone.utc).isoformat().replace('+00:00', 'Z')
            write_json(r.store.root / (h_of + '.json'), saved_obj)

            seg = r.save_profile_segment(h_of)
            self.assertTrue(seg['provider_complete'])
            q = r.query_profile_segments('BTCUSDT', bars_1h[0]['t'], bars_1h[0]['ct'] + 1)
            self.assertEqual(q['count'], 1)
            comp = r.compose_profile('BTCUSDT', bars_1h[0]['t'], bars_1h[0]['ct'] + 1)
            self.assertEqual(comp['status'], 'complete_reconciled')
            self.assertIn('poc', comp['summary'])

            # render_chart -> prepare_visual_review -> record_visual_adjudication -> register_evidence_handle
            ch = r.render_chart('BTCUSDT', '1h', bars=30, vp_handle=comp['handle'], include_oi=True, include_oi_notional=True)
            self.assertTrue(ch['vp_rendered'])
            self.assertEqual(ch['oi_unit'], 'BTC')
            pkt = r.prepare_visual_review([ch['handle']])
            self.assertTrue(pkt['isolation_guarantees']['thesis_omitted'])
            adj = r.record_visual_adjudication('POC check', 'C1 read POC 44000', [{'check': 'poc'}], 'confirmed', [comp['handle']])
            self.assertEqual(adj['verdict'], 'confirmed')
            reg = r.register_evidence_handle(comp['handle'], 'composed_profile')
            self.assertEqual(reg['entry']['status'], 'complete_reconciled')
            self.assertEqual(len(reg['entry']['sha256']), 64)

    def test_preflight_material_change_deltas_and_boundary_crossing_aggregation(self):
        with tempfile.TemporaryDirectory() as td:
            cache = mc.MarketCache(Path(td) / 'c.sqlite')
            # Build 15m bars crossing a real 4H boundary (04:00 -> 08:00 UTC)
            t0 = 1797480000000  # 2026-12-17 04:00:00Z (aligned to 4H!)
            rows_15m = [{'t': t0 + i * STEP_15M, 'ct': t0 + (i + 1) * STEP_15M - 1, 'o': 100.0, 'h': 102.0, 'l': 99.0, 'c': 101.0, 'v': 10.0, 'qv': 1005.0, 'tb': 5.5, 'tq': 552.75, 'tc': 100 + i} for i in range(16)]
            # First insert only 15 of 16 bars -> 4H bucket NOT closed yet!
            cache.upsert_klines('BTCUSDT', '15m', rows_15m[:15], 'COIN', 'native')
            d_before = cache.derive_higher_lane_from_15m('BTCUSDT', '4h', rows_15m[14]['ct'], 'COIN')
            self.assertEqual(d_before['status'], 'no_complete_agg_bucket')
            # Now add the 16th bar crossing the 08:00Z boundary -> 4H bucket closes cleanly with exact tc sum!
            cache.upsert_klines('BTCUSDT', '15m', rows_15m[15:], 'COIN', 'native')
            d_after = cache.derive_higher_lane_from_15m('BTCUSDT', '4h', rows_15m[15]['ct'], 'COIN')
            self.assertEqual(d_after['status'], 'ok')
            h4 = cache.load_klines('BTCUSDT', '4h')
            self.assertEqual(len(h4), 1)
            self.assertEqual(h4[0]['tc'], sum(r['tc'] for r in rows_15m))

            # Preflight material_change_vs_prior check
            ex = {'symbols': [{'symbol': 'BTCUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1}]}
            tax = mc.parse_universe_taxonomy(ex)
            bars4 = [{'t': t0 + i * STEP_4H, 'ct': t0 + (i + 1) * STEP_4H - 1, 'o': 100.0 + i, 'h': 105.0 + i, 'l': 95.0 + i, 'c': 102.0 + i, 'v': 10.0, 'qv': 1000.0, 'tb': 5.0, 'tq': 500.0, 'tc': 10} for i in range(40)]
            cache.upsert_klines('BTCUSDT', '4h', bars4, 'COIN', 'native')
            prior_pf = {'cutoff_ms': bars4[-2]['ct'], 'universe_delta': {'status': 'observed', 'advancing_pct_all_coin': 0.0, 'returns_24h_pct_all_coin': {'p25': -1.0, 'median': 0.0, 'p75': 1.0}, 'compression_4h_pct_le_p25': 50.0}}
            # Defensive external_clock dict handling (reproduces real autonomous Run 1 crash!)
            legacy_state = {'schema': ist.STATE_SCHEMA, 'timestamps': {'last_complete_cutoff_ms': t0}, 'external_clock': {'upcoming_events': [{'name': 'BoE', 'time_utc': '2026-12-17T05:00:00Z'}]}}
            rep = pf.compute_preflight_attention(cache=cache, cutoff_ms=bars4[-1]['ct'], sync_scope='broad', universe_taxonomy=tax, state=legacy_state, prior_preflight=prior_pf)
            self.assertIsNotNone(rep['universe_delta']['material_change_vs_prior'])
            # 40 bars < 83 required for past_only RRP32 -> must report unavailable / None, never 0.0!
            self.assertIsNone(rep['universe_delta']['compression_4h_pct_le_p25'])
            self.assertEqual(rep['universe_delta']['compression_4h_status'], 'unavailable')
            self.assertEqual(rep['universe_delta']['compression_4h_evaluated'], 0)
            self.assertIsNone(rep['universe_delta']['material_change_vs_prior']['compression_4h_delta_pp'])
            self.assertIn('BTCUSDT:4h:qb_vwap_32', rep['dynamic_benchmark_references'])
            self.assertEqual(len(rep['elapsed_external_events']), 1)
            self.assertTrue(rep['escalation_reasons'])
            # intelligence_state rejects non-list external_clock on new publications!
            bad_ec = {'schema': ist.STATE_SCHEMA, 'revision': 1, 'run_id': 'r', 'publication_status': 'published', 'scope_executed': 'complete', 'timestamps': {'anchor_cutoff_ms': 1, 'last_complete_cutoff_ms': 1, 'latest_live_observation_ms': 1, 'decision_ms': 1, 'published_ms': 1}, 'evidence_registry': {}, 'benchmark_state': {}, 'external_clock': {'upcoming_events': []}, 'hypotheses': [], 'continuation_recommendation': {'monitoring_disclaimer': 'no monitoring'}}
            with self.assertRaisesRegex(ist.StateValidationError, 'external_clock'):
                ist.validate_intelligence_state(bad_ec)

    def test_preflight_compression_uses_full_depth_and_metric_denominator(self):
        with tempfile.TemporaryDirectory() as td:
            cache = mc.MarketCache(Path(td) / 'c.sqlite')
            t0 = 1794456000000
            ex = {'symbols': [
                {'symbol': 'COMPUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1},
                {'symbol': 'EXPAUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1},
                {'symbol': 'SHORTUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1},
            ]}
            tax = mc.parse_universe_taxonomy(ex)
            # COMPUSDT: wide ranges early, tight ranges at end -> compressed (RRP32 <= 25)
            comp_bars = []
            for i in range(210):
                spread = 20.0 if i < 170 else 1.0
                comp_bars.append({'t': t0 + i * STEP_4H, 'ct': t0 + (i + 1) * STEP_4H - 1, 'o': 100.0, 'h': 100.0 + spread, 'l': 100.0 - spread, 'c': 100.5, 'v': 10.0, 'qv': 1000.0, 'tb': 5.0, 'tq': 500.0, 'tc': 10})
            # EXPAUSDT: tight ranges early, wide ranges at end -> NOT compressed
            exp_bars = []
            for i in range(210):
                spread = 1.0 if i < 170 else 20.0
                exp_bars.append({'t': t0 + i * STEP_4H, 'ct': t0 + (i + 1) * STEP_4H - 1, 'o': 100.0, 'h': 100.0 + spread, 'l': 100.0 - spread, 'c': 100.5, 'v': 10.0, 'qv': 1000.0, 'tb': 5.0, 'tq': 500.0, 'tc': 10})
            # SHORTUSDT: only 40 bars -> counted in 24h return (evaluated_4h=3), excluded from RRP32 (evaluated_rrp32=2)
            short_bars = comp_bars[-40:]
            cache.upsert_klines('COMPUSDT', '4h', comp_bars, 'COIN', 'native')
            cache.upsert_klines('EXPAUSDT', '4h', exp_bars, 'COIN', 'native')
            cache.upsert_klines('SHORTUSDT', '4h', short_bars, 'COIN', 'native')
            rep = pf.compute_preflight_attention(cache=cache, cutoff_ms=comp_bars[-1]['ct'], sync_scope='broad', universe_taxonomy=tax)
            ud = rep['universe_delta']
            self.assertEqual(ud['evaluated_4h_24h_ret'], 3)
            self.assertEqual(ud['compression_4h_evaluated'], 2)
            self.assertEqual(ud['compression_4h_compressed_count'], 1)
            self.assertEqual(ud['compression_4h_status'], 'observed')
            self.assertEqual(ud['compression_4h_pct_le_p25'], 50.0)
            self.assertEqual(ud['compression_4h_depth_bars'], 210)

    def test_finish_exports_frozen_inputs_immune_to_intervening_cache_mutation(self):
        import sqlite3
        import research_session as rs
        from c03_evidence import Evidence, digest, write_live_receipt
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runs = root / 'runs'
            state_dir = root / 'state'
            runs.mkdir(); state_dir.mkdir()
            run_id = 'research-20261217T090000Z-abcdef01'
            run = runs / run_id
            owner = run / 'owner'; research = run / 'research'; out = research / 'c03_out'
            ev = run / 'c01_evidence'
            for d in (owner, out / 'results', research / 'external', ev / 'klines', ev / 'klines_1d', ev / 'raw', ev / 'spot'):
                d.mkdir(parents=True)
            t0 = 1797480000000
            bars_15m = [{'t': t0 + i * STEP_15M, 'ct': t0 + (i + 1) * STEP_15M - 1, 'o': 100.0, 'h': 102.0, 'l': 99.0, 'c': 100.0, 'v': 10.0, 'qv': 1000.0, 'tb': 5.0, 'tq': 500.0, 'tc': 10, 'source': 'native'} for i in range(4)]
            bars_1h = [{'t': t0, 'ct': t0 + STEP_1H - 1, 'o': 100.0, 'h': 102.0, 'l': 99.0, 'c': 100.0, 'v': 40.0, 'qv': 4000.0, 'tb': 20.0, 'tq': 2000.0, 'tc': 40, 'source': 'agg_15m'}]
            cutoff = bars_1h[0]['ct']
            cache = mc.MarketCache(state_dir / 'market_cache_v2.sqlite')
            ex = {'symbols': [{'symbol': 'BTCUSDT', 'status': 'TRADING', 'contractType': 'PERPETUAL', 'quoteAsset': 'USDT', 'marginAsset': 'USDT', 'underlyingType': 'COIN', 'onboardDate': 1}]}
            tax = mc.parse_universe_taxonomy(ex)
            cache.sync_contract_taxonomy(tax)
            cache.upsert_klines('BTCUSDT', '15m', bars_15m, 'COIN', 'native')
            cache.upsert_klines('BTCUSDT', '1h', bars_1h, 'COIN', 'agg_15m')
            kline_sources = {}
            cache.export_csv_mirror(['BTCUSDT'], ('15m', '1h'), cutoff, ev / 'klines', sources_out=kline_sources)
            write_json(ev / 'raw' / 'kline_row_sources.json', {'schema': 'openbot-kline-row-sources-v1', 'default_source': 'native', 'non_default_sources': kline_sources})
            write_json(ev / 'raw' / 'frozen_contract_meta.json', cache.get_contract_meta())
            write_json(ev / 'raw' / 'universe_taxonomy_v2.json', tax)
            write_json(ev / 'raw' / 'cache_sync_report.json', {'mode': 'auto', 'repaired_symbols': []})
            write_json(ev / 'raw' / 'exchange_info.json', ex)
            write_json(ev / 'spot' / 'spot_summary.json', {'cutoff_ms': cutoff})
            file_hashes = {}
            for p in ev.rglob('*'):
                if p.is_file():
                    file_hashes[p.relative_to(ev).as_posix()] = digest(p)
            acq_rep = {
                'run_id': run_id, 'cutoff_ms': cutoff, 'acquisition_end_ms': cutoff + 1000,
                'eligible_coin_count': 1, 'active_symbols': ['BTCUSDT'], 'universe_hash': tax['universe_hash'],
                'file_sha256': file_hashes,
            }
            write_json(ev / 'acquisition_report.json', acq_rep)
            entries = [
                {'symbol': 'BTCUSDT', 'lane': l, 'file': f'klines_BTCUSDT_{l}.csv', 'sha256': digest(ev / 'klines' / f'klines_BTCUSDT_{l}.csv'), 'available_ms': cutoff + 500}
                for l in ('15m', '1h')
            ]
            man_obj = {
                'schema': 'c03-evidence-v1', 'mode': 'live_closed', 'source': 'live_binance_public_rest',
                'run_id': run_id, 'cutoff_ms': cutoff, 'created_ms': cutoff + 500,
                'history_root': str((ev / 'klines').resolve()),
                'symbols': ['BTCUSDT'], 'entries': entries, 'spot_entries': [], 'positioning_entries': [],
                'snapshot_entries': {}, 'document_entries': {}, 'metadata': tax['metadata'],
            }
            man_p = owner / 'manifest.json'; rec_p = owner / 'acquisition_receipt.json'
            write_json(man_p, man_obj)
            write_live_receipt(rec_p, run_id, cutoff, cutoff, cutoff + 500, man_p, man_obj)
            ev_obj = Evidence(str(man_p), receipt=str(rec_p), expected_run_id=run_id)
            ctx_txt = 'Frozen C01 context.'
            (owner / 'MARKET_CONTEXT.md').write_text(ctx_txt, encoding='utf-8')
            (research / 'MARKET_CONTEXT.md').write_text(ctx_txt, encoding='utf-8')
            ctx_sha = digest(owner / 'MARKET_CONTEXT.md')
            (out / 'C03_RESEARCH.md').write_text('# Report\n', encoding='utf-8')
            write_json(out / 'report_evidence.json', {
                'run_id': run_id, 'cutoff_ms': cutoff, 'manifest_sha256': ev_obj.manifest_sha,
                'report_sha256': digest(out / 'C03_RESEARCH.md'),
                'context_inputs': {'market_context': {'sha256': ctx_sha}},
                'evidence_handles': {},
            })
            h_ok = 'a' * 32
            write_json(out / 'results' / f'{h_ok}.json', {'provenance': {'tool': 'batch_measure', 'cutoff_ms': cutoff}, 'rows': [], 'coverage': {'evaluated': 1}})
            ho_obj = {
                'schema': ho.HANDOVER_SCHEMA, 'run_id': run_id, 'cutoff_ms': cutoff, 'scope': 'complete',
                'universe_denominators': {'eligible_coin': 1, 'evaluated_native': 1, 'rwa_tagged': 0, 'index_excluded': 0},
                'dependency_clusters': [], 'priority': [], 'reserve': [], 'controls': [],
                'wider_evidence_index': {'bm': h_ok},
            }
            write_json(out / 'c03_handover.json', ho_obj)
            cand_state = {
                'schema': ist.STATE_SCHEMA, 'revision': 1, 'run_id': run_id,
                'publication_status': 'published', 'scope_executed': 'complete',
                'timestamps': {'anchor_cutoff_ms': cutoff, 'last_complete_cutoff_ms': cutoff, 'latest_live_observation_ms': cutoff + 500, 'decision_ms': cutoff + 600, 'published_ms': cutoff + 700},
                'evidence_registry': {}, 'benchmark_state': {}, 'external_clock': [], 'hypotheses': [],
                'continuation_recommendation': {'monitoring_disclaimer': 'Invocation-driven; no monitoring between runs.'},
            }
            write_json(research / 'intelligence_state_candidate.json', cand_state)
            write_json(owner / 'c03_config.json', {
                'output_dir': str(out), 'manifest': str(man_p), 'acquisition_receipt': str(rec_p),
                'market_context': str(owner / 'MARKET_CONTEXT.md'), 'market_context_sha256': ctx_sha,
                'external_documents': {},
            })
            write_json(owner / 'state.json', {
                'run_id': run_id, 'status': 'c03_ready', 'cutoff_ms': cutoff, 'sync_scope': 'broad', 'prior_state_revision': 0,
            })

            # INTERVENING HISTORICAL CACHE REPAIR + FUTURE BAR + CONTRACT META MUTATION!
            mut_1h = [dict(bars_1h[0], c=777777.0, h=777777.0)]
            cache.upsert_klines('BTCUSDT', '1h', mut_1h, 'COIN', 'native')
            fut_15m = [{'t': cutoff + 1, 'ct': cutoff + STEP_15M, 'o': 999.0, 'h': 999.0, 'l': 999.0, 'c': 999.0, 'v': 1.0, 'qv': 999.0, 'tb': 0.5, 'tq': 499.5, 'tc': 1, 'source': 'native'}]
            cache.upsert_klines('BTCUSDT', '15m', fut_15m, 'COIN', 'native')
            with cache._conn() as c:
                c.execute("UPDATE contract_meta SET exchange_status='DELISTED' WHERE symbol='BTCUSDT'")

            s = {'runs_dir': str(runs), 'state_dir': str(state_dir), 'use_market_cache_v2': True, 'basis_enabled': False}
            st_out = rs.finish(s, run_id)
            self.assertEqual(st_out['status'], 'published')
            self.assertEqual(st_out['run_manifest'], 'run_manifest.json')
            ver = mc.verify_snapshot(run)
            self.assertTrue(ver['valid'])
            man = json.loads((run / 'run_manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(man['evidence_snapshot']['source_mode'], 'frozen_run_inputs')
            self.assertIn('c01_evidence/raw/kline_row_sources.json', man['artifact_lineage'])
            self.assertIn('research/c03_out/c03_handover.json', man['artifact_lineage'])
            con = sqlite3.connect(f"file:{(run / 'evidence_snapshot.sqlite').as_posix()}?mode=ro", uri=True)
            try:
                h1_row = con.execute("SELECT c, source FROM klines WHERE symbol='BTCUSDT' AND lane='1h'").fetchone()
                self.assertEqual(h1_row, (100.0, 'agg_15m'))
                cm_st = con.execute("SELECT exchange_status FROM contract_meta WHERE symbol='BTCUSDT'").fetchone()[0]
                self.assertEqual(cm_st, 'TRADING')
                fut_cnt = con.execute("SELECT COUNT(*) FROM klines WHERE close_time_ms > ?", (cutoff,)).fetchone()[0]
                self.assertEqual(fut_cnt, 0)
            finally:
                con.close()

            # Tampering with a frozen CSV BEFORE export MUST fail SHA-256 verification!
            tampered_csv = ev / 'klines' / 'klines_BTCUSDT_1h.csv'
            with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
                mc.export_evidence_snapshot_from_files(
                    root / 'tamper_out', 'tamper-run', ['BTCUSDT'], ('1h',), cutoff,
                    [{'symbol': 'BTCUSDT', 'lane': '1h', 'path': str(tampered_csv), 'sha256': '0' * 64, 'allowed_root': str((ev / 'klines').resolve())}],
                )
            # Also verify finish works even when market_cache_v2.sqlite is deleted!
            (state_dir / 'market_cache_v2.sqlite').unlink()
            out_nocache = root / 'nocache_out'
            m_nc = mc.export_evidence_snapshot_from_files(
                out_nocache, 'nc-run', ['BTCUSDT'], ('1h',), cutoff,
                [{'symbol': 'BTCUSDT', 'lane': '1h', 'path': str(tampered_csv), 'sha256': digest(tampered_csv), 'allowed_root': str((ev / 'klines').resolve())}],
                row_sources_meta=json.loads((ev / 'raw' / 'kline_row_sources.json').read_text(encoding='utf-8')),
            )
            self.assertEqual(m_nc['evidence_snapshot']['source_mode'], 'frozen_run_inputs')

            # The current freeze path uses the declared daily benchmark subset,
            # even when one of the requested daily files is absent.
            proof = mc.export_evidence_snapshot_from_files(
                root / 'scoped_out', 'scoped-run', ['BTCUSDT', 'ETHUSDT', 'ALTUSDT'],
                ('1d', '1h'), cutoff,
                [{'symbol': 'BTCUSDT', 'lane': '1h', 'path': str(tampered_csv),
                  'sha256': digest(tampered_csv), 'allowed_root': str((ev / 'klines').resolve())}],
                lane_requested_symbols={'1d': ['BTCUSDT', 'ETHUSDT']},
            )
            self.assertEqual(proof['denominators']['per_lane'], {
                '1d': {'requested': 2, 'evaluated': 0}, '1h': {'requested': 3, 'evaluated': 1},
            })



if __name__ == '__main__':
    unittest.main()
