"""Comprehensive v1.3.2-dev Evidence Intelligence & Correctness Test Suite.

Covers Blueprint §6 adversarial areas:
- Row 8: near_reconciled missing decisive bins, overlaps, truncation, unknown denominator
- Row 9: Immutable historical lineage vs fresher qualified live observation + partial->qualified recovery
- Row 11: Clocks & scope (cutoff vs live_observed_ms, future/malformed clocks, base_state_revision, wider_evidence_index keys+values)
- Row 12: Native L2 depth & economics (empty/crossed/unsorted/insufficient books, multi-size tiers, null fees, no double-counted half-spread)
- Row 13: Path-dependent closed-bar invalidation with gaps + all 6 wake origins including pre-publication + two-book refresh isolation
- Row 14: Discovery, 10-group Microstructure Card parity, $100k literal safety, session/weekend baselines, C02 lens dispositions, forward calibration (5 outcome states + intrabar ambiguity)
- Row 15: Paired native-only vs specialist-available adjudication replay + counterexample rejection
"""
import hashlib
import json
import pathlib
import sys
import tempfile
import unittest

RUNTIME_DIR = pathlib.Path(__file__).resolve().parents[1] / 'runtime'
TOOLS_DIR = pathlib.Path(__file__).resolve().parents[1] / 'tools'
for _p in (str(RUNTIME_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import basis_specialist as bs
import c01_c02_context as c012
import c03_dossier as dossier
import c03_tool
import c04_conditions as cond
import c04_context as ctx
import c04_economics as econ
import c04_handover as c04h
import c04_refresh as c04r
import forward_calibration as fcal
import handover as c03h
import intelligence_state as ist


class TestV132EvidenceIntelligence(unittest.TestCase):
    # ------------------------------------------------------------------
    # Row 8: Profile reconciliation & diagnostic near_reconciled
    # ------------------------------------------------------------------
    def test_row08_near_reconciled_never_equivalent_and_rejects_decisive_gaps(self):
        exact = bs.classify_profile_reconciliation(observed_volume=1000.0, expected_total_volume=1000.0)
        self.assertEqual(exact['canonical_status'], 'complete_reconciled')
        self.assertTrue(exact['equivalent_to_complete_reconciled'])

        near = bs.classify_profile_reconciliation(observed_volume=995.0, expected_total_volume=1000.0)
        self.assertEqual(near['canonical_status'], 'unreconciled')
        self.assertEqual(near['diagnostic_status'], 'near_reconciled')
        self.assertFalse(near['equivalent_to_complete_reconciled'])

        # Missing decisive price-level bins MUST NOT become near_reconciled even at 99.8% ratio
        miss_bins = bs.classify_profile_reconciliation(
            observed_volume=998.0, expected_total_volume=1000.0, missing_decisive_bins=True
        )
        self.assertEqual(miss_bins['diagnostic_status'], 'missing_decisive_bins')
        self.assertFalse(miss_bins['equivalent_to_complete_reconciled'])

        # Truncation/cap, segment overlap/conflict, method mismatch, unknown denominator
        trunc = bs.classify_profile_reconciliation(observed_volume=999.0, expected_total_volume=1000.0, truncated_or_capped=True)
        self.assertEqual(trunc['diagnostic_status'], 'truncated_or_capped')
        ovlp = bs.classify_profile_reconciliation(observed_volume=1000.0, expected_total_volume=1000.0, segment_overlap_or_conflict=True)
        self.assertEqual(ovlp['diagnostic_status'], 'segment_conflict')
        mm = bs.classify_profile_reconciliation(observed_volume=1000.0, expected_total_volume=1000.0, method_mismatch=True)
        self.assertEqual(mm['diagnostic_status'], 'method_mismatch')
        unk = bs.classify_profile_reconciliation(observed_volume=1000.0, expected_total_volume=None)
        self.assertEqual(unk['diagnostic_status'], 'unknown_denominator')

    # ------------------------------------------------------------------
    # Row 9: Historical lineage preservation vs fresher live observation
    # ------------------------------------------------------------------
    def test_row09_fresher_qualified_live_selected_and_partial_recovery(self):
        records = [
            {'id': 'hist_basis', 'source_kind': 'basis_direct', 'status': 'qualified', 'observed_ms': 1000},
            {'id': 'partial_native', 'source_kind': 'native_public', 'status': 'partial', 'observed_ms': 1500},
            {'id': 'fresh_native', 'source_kind': 'native_public', 'status': 'qualified', 'live_observed_ms': 2000},
        ]
        sel = bs.select_qualified_observation(records, need_class='specialist_enhanced', now_ms=2500, max_age_ms=5000)
        self.assertEqual(sel['status'], 'qualified')
        self.assertEqual(sel['selected']['id'], 'fresh_native')
        self.assertTrue(sel['recovered_from_partial'])
        self.assertEqual(sel['retained_lineage_count'], 3)
        self.assertTrue(sel['provenance_non_equivalent'])

        # specialist_required MUST NOT downgrade to native_public
        req_only_native = [{'id': 'fresh_native', 'source_kind': 'native_public', 'status': 'qualified', 'live_observed_ms': 2000}]
        sel_req = bs.select_qualified_observation(req_only_native, need_class='specialist_required', now_ms=2500)
        self.assertEqual(sel_req['status'], 'unresolved')
        self.assertIsNone(sel_req['selected'])

    # ------------------------------------------------------------------
    # Row 11: Clocks, wider_evidence_index keys+values, live_observed_ms, base_state_revision
    # ------------------------------------------------------------------
    def test_row11_wider_evidence_keys_live_observed_ms_and_revision_binding(self):
        h_ob = 'a4143d9ac8b9450ab0b342d813579dc1'
        ho = {
            'priority': [{'symbol': 'ENAUSDT', 'evidence_handles': []}],
            'reserve': [],
            'controls': [],
            'wider_evidence_index': {h_ob: 'orderbook_read ENAUSDT $100k slippage (post-cutoff)'},
        }
        self.assertIn(h_ob, ctx.handles(ho))
        self.assertIn(h_ob, ist._collect_handover_handles(ho))

        # Test EvidenceReader live_observed_ms validation (valid vs future vs pre-cutoff)
        with tempfile.TemporaryDirectory() as td:
            runs_root = pathlib.Path(td)
            run_dir = runs_root / 'run_1'
            run_dir.mkdir(parents=True)
            art_path = run_dir / 'ob.json'
            art_payload = {
                'handle': h_ob,
                'status': 'evaluated',
                'provenance': {'cutoff_ms': 1000, 'live_observed_ms': 1500},
                'rows': [{'symbol': 'ENAUSDT', 'status': 'evaluated', 'value': {'items': []}}],
            }
            raw = json.dumps(art_payload).encode('utf-8')
            art_path.write_bytes(raw)
            sha = hashlib.sha256(raw).hexdigest()
            reg = {
                h_ob: {
                    'archive_run_id': 'run_1',
                    'source_path': 'ob.json',
                    'sha256': sha,
                    'cutoff_ms': 1000,
                    'observed_ms': 1500,
                    'live_observed_ms': 1500,
                    'eligibility': 'eligible_authoritative',
                    'status': 'evaluated',
                }
            }
            reader_ok = ctx.EvidenceReader(reg, runs_root, decision_ms=2000)
            meta_ok = reader_ok.inspect(h_ob)
            self.assertTrue(meta_ok['eligible'])
            self.assertTrue(meta_ok['post_cutoff_live'])
            self.assertEqual(meta_ok['live_observed_ms'], 1500)

            # Future live_observed_ms > decision_ms MUST fail closed
            reader_early = ctx.EvidenceReader(reg, runs_root, decision_ms=1200)
            self.assertFalse(reader_early.inspect(h_ob)['eligible'])

        # State hypothesis lineage parity catches silent drops
        cand_state = {'hypotheses': [{'symbol': 'ENAUSDT'}]}
        ho2 = {'priority': [{'symbol': 'ENAUSDT'}, {'symbol': 'XMRUSDT'}, {'symbol': 'AEROUSDT'}]}
        audit = ist.reconcile_hypothesis_lineage(cand_state, ho2)
        self.assertFalse(audit['parity_ok'])
        self.assertEqual({m['symbol'] for m in audit['missing_priority']}, {'XMRUSDT', 'AEROUSDT'})
        with self.assertRaises(ValueError):
            ist.reconcile_hypothesis_lineage(cand_state, ho2, strict=True)

        # Adding explicit dispositions restores parity
        cand_state['hypothesis_dispositions'] = [
            {'symbol': 'XMRUSDT', 'disposition': 'retained'},
            {'symbol': 'AEROUSDT', 'disposition': 'declined'},
        ]
        self.assertTrue(ist.reconcile_hypothesis_lineage(cand_state, ho2, strict=True)['parity_ok'])

    # ------------------------------------------------------------------
    # Row 12: Native L2 depth & economics
    # ------------------------------------------------------------------
    def test_row12_native_l2_depth_and_economics_edge_cases(self):
        # Empty, crossed, unsorted, non-finite books rejected
        self.assertEqual(econ.compute_native_l2_slippage({'bids': [], 'asks': [[101, 10]]}, 'BTCUSDT')['status'], 'invalid_book')
        self.assertEqual(econ.compute_native_l2_slippage({'bids': [[101, 10]], 'asks': [[100, 10]]}, 'BTCUSDT')['reason'], 'crossed_or_locked_book')
        self.assertEqual(econ.compute_native_l2_slippage({'bids': [[99, 10], [100, 10]], 'asks': [[101, 10]]}, 'BTCUSDT')['reason'], 'unsorted_bids_levels')
        self.assertEqual(econ.compute_native_l2_slippage({'bids': [[float('nan'), 10]], 'asks': [[101, 10]]}, 'BTCUSDT')['status'], 'invalid_book')

        # Valid multi-tier book: operating size + $10k + $100k
        book = {
            'bids': [[100.0, 200.0], [99.5, 500.0], [99.0, 1000.0]],
            'asks': [[100.2, 200.0], [100.8, 500.0], [101.5, 1000.0]],
        }
        res = econ.compute_native_l2_slippage(book, 'ENAUSDT', notionals_usd=(10000.0, 100000.0), operating_size_usd=25000.0, observed_ms=5000, cutoff_ms=4000)
        self.assertEqual(res['status'], 'measured')
        self.assertEqual([t['notional_usd'] for t in res['tiers']], [10000.0, 25000.0, 100000.0])
        self.assertIsNone(res['fee_assumption_bps_rt'])
        self.assertTrue(res['slippage_includes_spread'])
        # $10k buy sits entirely on best ask 100.2 vs mid 100.1 -> (0.1/100.1)*10000 = 9.9900 bps (half-spread included once)
        t10k = res['tiers'][0]
        self.assertAlmostEqual(t10k['buy']['adverseSlippageBpsFromMid'], 9.99, places=2)
        self.assertAlmostEqual(t10k['sell']['adverseSlippageBpsFromMid'], 9.99, places=2)

        # Insufficient depth: no extrapolation!
        thin = econ.compute_native_l2_slippage({'bids': [[100.0, 10.0]], 'asks': [[100.2, 10.0]]}, 'THINUSDT', notionals_usd=(100000.0,))
        self.assertEqual(thin['status'], 'insufficient_depth')
        self.assertFalse(thin['tiers'][0]['buy']['fullyCoveredByObservedDepth'])
        self.assertIsNone(thin['tiers'][0]['buy']['adverseSlippageBpsFromMid'])

    # ------------------------------------------------------------------
    # Row 13: All 6 wake origins (incl prepublication) + latching invalidation + two-book refresh
    # ------------------------------------------------------------------
    def test_row13_all_six_wake_states_latching_invalidation_and_two_book_refresh(self):
        w_cond = {
            'kind': 'price', 'symbol': 'XMRUSDT', 'observation_type': 'closed_bar',
            'lane': '1h', 'op': 'gt', 'level': 379.08, 'max_age_ms': 7200000,
            'reference_handle': '23cfb281529f4154bb755383fdc99a69',
        }
        def obs(px, t):
            return {'symbol': 'XMRUSDT', 'observation_type': 'closed_bar', 'lane': '1h', 'price': px, 'observed_ms': t, 'eligible': True}

        # 1. not_yet_satisfied
        s1 = cond.evaluate_wake_state(w_cond, [obs(375.0, 1000), obs(376.0, 2000)], 2000, cutoff_ms=1000, publication_ms=1500)
        self.assertEqual(s1['derived_state'], 'not_yet_satisfied')

        # 2. already_satisfied_at_cutoff (XMR 380.95 > 379.08 at cutoff)
        s2 = cond.evaluate_wake_state(w_cond, [obs(380.95, 1000)], 2000, cutoff_ms=1000, publication_ms=3000)
        self.assertEqual(s2['derived_state'], 'already_satisfied_at_cutoff')
        self.assertFalse(s2['emit_new_episode'])
        self.assertTrue(s2['reassessment_recommended'])

        # 3. newly_satisfied_prepublication (False at cutoff 1000, True at 2000 <= publication 3000)
        s3 = cond.evaluate_wake_state(w_cond, [obs(377.0, 1000), obs(380.5, 2000)], 2500, cutoff_ms=1000, publication_ms=3000)
        self.assertEqual(s3['derived_state'], 'newly_satisfied_prepublication')
        self.assertFalse(s3['emit_new_episode'])

        # 4. newly_satisfied_postpublication (False at cutoff 1000 & pub 3000, True at 4000)
        s4 = cond.evaluate_wake_state(w_cond, [obs(377.0, 1000), obs(378.0, 3000), obs(381.0, 4000)], 4500, cutoff_ms=1000, publication_ms=3000)
        self.assertEqual(s4['derived_state'], 'newly_satisfied_postpublication')
        self.assertTrue(s4['emit_new_episode'])

        # 5. previously_satisfied_then_false
        s5 = cond.evaluate_wake_state(w_cond, [obs(381.0, 1000), obs(377.0, 4000)], 4500, cutoff_ms=1000, publication_ms=3000, prior_wake_state=s4)
        self.assertEqual(s5['derived_state'], 'previously_satisfied_then_false')
        self.assertFalse(s5['emit_new_episode'])

        # 6. unknown_history (no observations)
        s6 = cond.evaluate_wake_state(w_cond, [], 4500, cutoff_ms=1000, publication_ms=3000)
        self.assertEqual(s6['derived_state'], 'unknown_history')

        # Terminal invalidation precedence latches
        s_inv = cond.evaluate_wake_state(w_cond, [obs(377.0, 1000), obs(378.0, 3000), obs(381.0, 4000)], 4500, cutoff_ms=1000, publication_ms=3000, invalidated=True)
        self.assertTrue(s_inv['terminal_precedence'])
        self.assertFalse(s_inv['emit_new_episode'])

        # Independent two-book refresh preserves opposing book & authoritative revision
        plan = c04r.plan_scoped_book_refresh({'revision': 8}, target_book='tactical', c01_regime_changed=False, cutoff_ms=5000)
        self.assertEqual(plan['base_state_revision'], 8)
        self.assertEqual(plan['preserved_opposing_book'], 'swing')
        self.assertFalse(plan['overwrite_opposing_book'])
        self.assertEqual(plan['target_lanes'], ['15m', '1h'])

    # ------------------------------------------------------------------
    # Row 14: Discovery, 10-group card, $100k literal, baselines, C02 dispositions, calibration
    # ------------------------------------------------------------------
    def test_row14_microstructure_card_literal_100k_and_forward_calibration(self):
        # 10-group Microstructure Card exact parity & non-scoring
        card = dossier.build_microstructure_card(
            candidate_id='enausdt_4h',
            symbol='ENAUSDT',
            lane='4h',
            cutoff_ms=1000,
            structure={'close': 0.1305, 'compression_pct': 0.12},
            supporting_handles=['a4143d9ac8b9450ab0b342d813579dc1'],
        )
        for g in dossier.MICROSTRUCTURE_CARD_GROUPS:
            self.assertIn(g, card)
        self.assertFalse(card['scoring_applied'])
        self.assertEqual(card['structure']['close'], 0.1305)
        self.assertEqual(card['positioning']['status'], 'unavailable')

        # $100k literal intact in PowerShell here-string & deterministic C03 Markdown
        ps_txt = c03_tool.format_powershell_literal_here_string({'text': 'ENAUSDT slippage 8.6 bps at $100k'})
        self.assertIn('$100k', ps_txt)
        md = c03h.render_c03_research_md({
            'run_id': 'r1', 'cutoff_ms': 1000, 'scope': 'universe',
            'priority': [{
                'symbol': 'ENAUSDT', 'horizon': '4h', 'conditional_direction': 'long',
                'thesis': 'Held expansion with $100k depth check',
                'priority_rationale': 'Alpha positive',
                'liquidity_positioning_summary': {'slippage': {'status': 'measured', 'notional_usd': 100000, 'buy_bps': 8.6, 'sell_bps': 7.1}},
                'competing_interpretations': ['Range fade risk'],
            }],
        }, cards=[card])
        self.assertIn('$100k', md)
        self.assertIn('buy 8.6 bps / sell 7.1 bps', md)

        # C01 session/weekend baseline (no mechanical discount)
        base_ms = (1700000000000 // 3600000) * 3600000
        bars = [{'t': base_ms + i * 3600000, 'ct': base_ms + (i + 1) * 3600000 - 1, 'close_ms': base_ms + (i + 1) * 3600000 - 1, 'o': 100, 'h': 102, 'l': 99, 'c': 101, 'v': 10000.0 + i * 10, 'qv': 1000000 + i * 1000, 'tb': 5000.0} for i in range(40)]
        bl = c012.compute_session_contextual_baseline(bars, cutoff_ms=base_ms + 40 * 3600000, lane='1h')
        self.assertFalse(bl['mechanical_discount_applied'])
        self.assertEqual(bl['status'], 'evaluated')

        # C02 lens dispositions (outage never censors)
        vd = c012.validate_c02_lens_dispositions(
            [{'lens_id': 'L1'}, {'lens_id': 'L2'}],
            [{'lens_id': 'L1', 'disposition': 'investigated_supported'}, {'lens_id': 'L2', 'disposition': 'deferred_evidence_unavailable'}],
        )
        self.assertTrue(vd['valid'])
        self.assertFalse(vd['basis_outage_censors_lenses'])

        # Progressive disclosure + single C02 artifact + static-prefix determinism
        brief = c012.render_c01_inline_brief({'run_id': 'r1', 'cutoff_ms': 1000, 'benchmarks': {'BTCUSDT': {'regime': 'balance', 'close': 90000}}})
        self.assertLess(brief['bytes'], 3072)
        staged = c012.stage_single_c02_artifact({'lenses': []})
        self.assertFalse(staged['duplicate_md_injected'])
        p1 = c012.assemble_static_prefix_prompt(['SKILL A', 'SCHEMA B'], {'run_id': 'r1'})
        p2 = c012.assemble_static_prefix_prompt(['SKILL A', 'SCHEMA B'], {'run_id': 'r2'})
        self.assertEqual(p1['static_prefix_sha256'], p2['static_prefix_sha256'])

        # Close-only legacy OHLC cannot certify a path after the decision.
        scen = {'scenario_id': 's1', 'direction': 'long', 'entry_region': {'low': 100.0, 'high': 101.0}, 'invalidation': {'level': 98.0}, 'references': [{'level': 105.0}]}
        old_row = {'close_ms': 2000, 'h': 104, 'l': 102, 'c': 103}
        legacy = fcal.evaluate_scenario_forward(scen, [old_row], decision_ms=1000, horizon_end_ms=5000)
        self.assertEqual(legacy['outcome'], 'indeterminable_or_censored')
        self.assertIsNone(legacy['mfe_r'])

        def evaluate(bars, scenario=scen, **friction):
            return fcal.evaluate_scenario_forward(scenario, bars, decision_ms=1000, horizon_end_ms=3000, **friction)

        def qualified(start, end, high, low, close):
            return {'open_ms': start, 'close_ms': end, 'available_ms': end, 'o': close, 'h': high, 'l': low, 'c': close}

        untouched = qualified(1000, 2000, 104, 102, 103)
        trigger = qualified(1000, 2000, 101.5, 100.2, 101.2)
        clear = qualified(2000, 3000, 106, 102, 105.5)
        self.assertEqual(evaluate([untouched, clear])['outcome'], 'never_triggered')
        favorable = evaluate([trigger, clear], slippage_rt_bps=15.0)
        self.assertEqual(favorable['outcome'], 'triggered_and_developed_favorable')
        self.assertIsNone(favorable['realized_pnl'])
        self.assertIsNone(favorable['net_mfe_r_illustration'])
        self.assertEqual(evaluate([trigger, qualified(2000, 3000, 101, 97.5, 97.8)])['outcome'], 'triggered_and_invalidated')
        ambiguous = evaluate([qualified(1000, 2000, 101, 97, 99)])
        self.assertEqual(ambiguous['outcome'], 'indeterminable_or_censored')
        self.assertIn('intrabar_ambiguity', ambiguous['reason'])
        self.assertEqual(evaluate([untouched, clear], {**scen, 'expiry_ms': 2000})['outcome'], 'expired')

    # ------------------------------------------------------------------
    # Row 15: Paired native-only vs specialist-available adjudication + counterexample
    # ------------------------------------------------------------------
    def test_row15_paired_native_vs_specialist_adjudication_and_counterexample(self):
        # Case A: Specialist available materially qualifies a specialist_required gate
        native_only_obs = [{'id': 'n1', 'source_kind': 'native_public', 'status': 'qualified', 'observed_ms': 1000, 'delta_proxy': 0.8}]
        res_native = bs.select_qualified_observation(native_only_obs, need_class='specialist_required', now_ms=1500)
        self.assertEqual(res_native['status'], 'unresolved')

        with_specialist = native_only_obs + [{'id': 'b1', 'source_kind': 'basis_direct', 'status': 'qualified', 'observed_ms': 1200, 'executed_delta': 1420000.0}]
        res_spec = bs.select_qualified_observation(with_specialist, need_class='specialist_required', now_ms=1500)
        self.assertEqual(res_spec['status'], 'qualified')
        self.assertEqual(res_spec['selected']['id'], 'b1')

        # Case B (Counterexample): Specialist reveals severe adverse friction / rejected depth -> C04 blocks qualification
        thin_book = {'bids': [[1.0, 5000.0]], 'asks': [[1.005, 5000.0]]}
        depth = econ.compute_native_l2_slippage(thin_book, 'ILLIQUSDT', notionals_usd=(100000.0,))
        self.assertEqual(depth['status'], 'insufficient_depth')
        self.assertFalse(depth['tiers'][0]['fully_covered_both_sides'])


    def test_e2e_c03_mcp_dispatch_all_new_tools_and_native_l2_weight(self):
        """Pass 2 E2E: /fapi/v1/depth weight validation, C03BoundedClient L2 fetch,
        all 7 newly registered c03_mcp tools, normalized_positioning_snapshot on real
        retained.snapshot_observations(), candidate_correlation_matrix, and populated
        10-group microstructure_card inside candidate_dossier.
        """
        import csv, hashlib
        import c03_acquisition as acq
        import c03_mcp
        import c03_research as c03r

        # 1. Verify /fapi/v1/depth registered in ENDPOINT_DOMAIN & request_weight()
        self.assertIn('/fapi/v1/depth', acq.ENDPOINT_DOMAIN)
        self.assertIn('/fapi/v1/depth', acq.PUBLIC_PATHS)
        self.assertEqual(acq.request_weight('/fapi/v1/depth', {'symbol': 'ENAUSDT', 'limit': 50}), 2)
        self.assertEqual(acq.request_weight('/fapi/v1/depth', {'symbol': 'ENAUSDT', 'limit': 100}), 5)
        self.assertEqual(acq.request_weight('/fapi/v1/depth', {'symbol': 'ENAUSDT', 'limit': 500}), 10)
        self.assertEqual(acq.request_weight('/fapi/v1/depth', {'symbol': 'ENAUSDT', 'limit': 1000}), 20)
        self.assertEqual(acq.request_weight('/fapi/v1/depth', {'symbol': 'ENAUSDT'}), 10)
        with self.assertRaises(ValueError):
            acq.request_weight('/fapi/v1/depth', {'symbol': 'ENAUSDT', 'limit': 999})

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ev_dir = td_p / 'evidence'
            kl_dir = ev_dir / 'klines'
            snap_dir = ev_dir / 'snapshots'
            out_dir = td_p / 'c03_out'
            kl_dir.mkdir(parents=True)
            snap_dir.mkdir(parents=True)
            out_dir.mkdir(parents=True)

            base_ms = (1700000000000 // 3600000) * 3600000
            n_bars = 40
            cutoff_ms = base_ms + n_bars * 3600000

            def _sha(path):
                return hashlib.sha256(path.read_bytes()).hexdigest()

            entries = []
            for sym, drift in (('BTCUSDT', 0.4), ('ENAUSDT', 0.8), ('FETUSDT', 0.6)):
                csv_p = kl_dir / f'klines_{sym}_1h.csv'
                with csv_p.open('w', newline='', encoding='utf-8') as f:
                    w = csv.writer(f)
                    w.writerow(['open_time_ms', 'open', 'high', 'low', 'close', 'volume', 'close_time_ms', 'quote_volume', 'taker_base_volume', 'taker_quote_volume', 'trade_count'])
                    px = 100.0
                    for i in range(n_bars):
                        t0 = base_ms + i * 3600000
                        ct = t0 + 3600000 - 1
                        o = px
                        c = px * (1.0 + (drift / 100.0) * (1 if i % 3 != 0 else -0.4))
                        h = max(o, c) * 1.005
                        l = min(o, c) * 0.995
                        v = 1000.0 + i * 10
                        qv = v * c
                        w.writerow([t0, f'{o:.4f}', f'{h:.4f}', f'{l:.4f}', f'{c:.4f}', f'{v:.2f}', ct, f'{qv:.2f}', f'{v*0.55:.2f}', f'{qv*0.55:.2f}', 100])
                        px = c
                entries.append({
                    'symbol': sym, 'lane': '1h', 'market': 'futures',
                    'file': f'klines_{sym}_1h.csv', 'sha256': _sha(csv_p),
                    'rows': n_bars, 'first_open_ms': base_ms, 'last_close_ms': cutoff_ms - 1,
                })

            # Real retained premium_all + funding_info snapshots (FETUSDT omitted from funding_info!)
            prem_p = snap_dir / 'premium_all.json'
            prem_p.write_text(json.dumps([
                {'symbol': 'BTCUSDT', 'markPrice': '90018.0', 'indexPrice': '90000.0', 'lastFundingRate': '0.0001', 'time': cutoff_ms - 1000, 'nextFundingTime': cutoff_ms + 3600000},
                {'symbol': 'ENAUSDT', 'markPrice': '0.5010', 'indexPrice': '0.5000', 'lastFundingRate': '0.00025', 'time': cutoff_ms - 1000, 'nextFundingTime': cutoff_ms + 3600000},
                {'symbol': 'FETUSDT', 'markPrice': '1.2012', 'indexPrice': '1.2000', 'lastFundingRate': '-0.00015', 'time': cutoff_ms - 1000, 'nextFundingTime': cutoff_ms + 3600000},
            ]), encoding='utf-8')
            finfo_p = snap_dir / 'funding_info.json'
            finfo_p.write_text(json.dumps([
                {'symbol': 'BTCUSDT', 'fundingIntervalHours': 8, 'adjustedFundingRateCap': '0.02', 'adjustedFundingRateFloor': '-0.02'},
                {'symbol': 'ENAUSDT', 'fundingIntervalHours': 4, 'adjustedFundingRateCap': '0.02', 'adjustedFundingRateFloor': '-0.02'},
            ]), encoding='utf-8')

            manifest_p = ev_dir / 'manifest.json'
            manifest_obj = {
                'schema': 'c03-evidence-v1',
                'run_id': 'run_e2e_v132',
                'cutoff_ms': cutoff_ms,
                'mode': 'archive_reconstruction',
                'source': 'binance_fapi',
                'history_root': str(kl_dir),
                'symbols': ['BTCUSDT', 'ENAUSDT', 'FETUSDT'],
                'metadata': {s: {'contract_type': 'COIN', 'underlyingType': 'COIN'} for s in ('BTCUSDT', 'ENAUSDT', 'FETUSDT')},
                'entries': entries,
                'snapshot_entries': {
                    'snap_prem_id': {'kind': 'premium_all', 'file': str(prem_p), 'sha256': _sha(prem_p), 'available_ms': cutoff_ms - 500},
                    'snap_finfo_id': {'kind': 'funding_info', 'file': str(finfo_p), 'sha256': _sha(finfo_p), 'available_ms': cutoff_ms - 500},
                },
                'positioning_entries': {},
                'document_entries': {},
            }
            manifest_p.write_text(json.dumps(manifest_obj), encoding='utf-8')
            cfg_p = td_p / 'c03_config.json'
            cfg_p.write_text(json.dumps({
                'manifest': str(manifest_p),
                'output_dir': str(out_dir),
                'expected_run_id': 'run_e2e_v132',
            }), encoding='utf-8')

            # Wire C03BoundedClient with mocked transport returning L2 book (exercises request_weight!)
            depth_book = {
                'bids': [['0.5000', '400000'], ['0.4995', '400000']],
                'asks': [['0.5002', '400000'], ['0.5008', '400000']],
            }
            seen_calls = []

            class _FakeTransport:
                def __call__(self, path, params):
                    w = acq.request_weight(path, params)
                    seen_calls.append((path, params, w))
                    return depth_book

            ledger = acq.SharedLedger(td_p / 'ledger.json')
            client = acq.C03BoundedClient(transport=_FakeTransport(), ledger=ledger)
            research = c03r.Research(json.loads(cfg_p.read_text(encoding='utf-8')))
            research.native = client

            def _call(name, arguments):
                resp = c03_mcp.dispatch(research, {'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}})
                self.assertFalse(resp.get('isError'), f'{name} failed: {resp}')
                return json.loads(resp['content'][0]['text'])

            # Tool 1: basis_health
            bh = _call('basis_health', {})
            self.assertEqual(bh['state'], 'retired')

            # Tool 2: native_l2_depth (end-to-end through C03BoundedClient + request_weight)
            l2 = _call('native_l2_depth', {'symbol': 'ENAUSDT', 'limit': 100, 'operating_size_usd': 25000.0})
            self.assertEqual(l2['provenance']['tool'], 'native_l2_depth')
            self.assertEqual(seen_calls[-1][0], '/fapi/v1/depth')
            self.assertEqual(seen_calls[-1][2], 5)
            self.assertEqual(l2['rows'][0]['status'], 'evaluated')
            l2_full = research.store.load(l2['handle'])['rows'][0]
            self.assertTrue(any(t.get('is_operating_size') and t.get('notional_usd') == 25000.0 for t in l2_full['tiers']))

            # Tool 3: normalized_positioning_snapshot (real retained.snapshot_observations!)
            nps = _call('normalized_positioning_snapshot', {'symbols': ['BTCUSDT', 'ENAUSDT', 'FETUSDT']})
            by_s = {r['symbol']: r for r in research.store.load(nps['handle'])['rows']}
            self.assertEqual(by_s['ENAUSDT']['status'], 'evaluated')
            self.assertAlmostEqual(by_s['ENAUSDT']['mark_index_basis_bps'], 20.0, places=2)
            self.assertAlmostEqual(by_s['ENAUSDT']['indicative_funding_rate_pct'], 0.025, places=4)
            self.assertTrue(by_s['ENAUSDT']['cadence_verified'])
            self.assertEqual(by_s['ENAUSDT']['funding_interval_hours'], 4.0)
            self.assertEqual(by_s['ENAUSDT']['spot_perp_spread_status'], 'unavailable_not_conflated_with_mark_index')
            # FETUSDT omitted from funding_info -> NEVER defaulted to 8h!
            self.assertEqual(by_s['FETUSDT']['status'], 'evaluated')
            self.assertFalse(by_s['FETUSDT']['cadence_verified'])
            self.assertIsNone(by_s['FETUSDT']['funding_interval_hours'])

            # Tool 4: broad_positioning_survey
            bps = _call('broad_positioning_survey', {})
            self.assertEqual(len(bps['rows']), 3)
            bps_full = research.store.load(bps['handle'])['rows']
            self.assertFalse(bps_full[0]['full_universe_oi_recalled'])

            # Tool 5: targeted_positioning (offline fetch=False)
            tp = _call('targeted_positioning', {'symbols': ['ENAUSDT'], 'fetch': False})
            self.assertEqual(tp['rows'][0]['symbol'], 'ENAUSDT')
            tp_full = research.store.load(tp['handle'])['rows'][0]
            self.assertEqual(tp_full['indicative_snapshot']['funding_interval_hours'], 4.0)

            # Tool 6: candidate_correlation_matrix (real Research fixture data!)
            ccm = _call('candidate_correlation_matrix', {'symbols': ['BTCUSDT', 'ENAUSDT', 'FETUSDT'], 'lane': '1h', 'lookback': 30, 'min_overlap': 10})
            self.assertEqual(len(ccm['rows']), 3)
            self.assertEqual(ccm['rows'][0]['status'], 'evaluated')
            self.assertIsNotNone(ccm['rows'][0]['correlation'])
            self.assertGreater(ccm['rows'][0]['correlation'], 0.95)

            # Tool 7: batch_measure_multi_lane
            bml = _call('batch_measure_multi_lane', {'lanes': ['1h'], 'measurements': [{'op': 'returns_at', 'as': 'ret', 'args': {'n': 8}}], 'symbols': ['ENAUSDT'], 'workers': 1})
            self.assertEqual(bml['status'], 'evaluated')
            self.assertIn('1h', bml['handles_by_lane'])

            # candidate_dossier with native_l2_depth handle -> populated 10-group microstructure_card + auto funding_summary
            dos = _call('candidate_dossier', {'symbol': 'ENAUSDT', 'lane': '1h', 'supporting_handles': [l2['handle']]})
            card = dos['dossier']['microstructure_card']
            d=dos['dossier']
            self.assertIsNotNone(card['structure']['atr'])
            self.assertEqual(card['structure']['atr'],d['volatility']['wilder_atr_14'])
            self.assertEqual(card['structure']['signed_efficiency'],d['efficiency']['signed_efficiency_16'])
            self.assertEqual(card['auction_value']['daily_vwap'],d['anchored_vwap']['daily_utc'])
            self.assertEqual(card['auction_value']['weekly_vwap'],d['anchored_vwap']['weekly_utc'])
            self.assertEqual(card['auction_value']['approximate_volume_profile'],d['approx_volume_profile'])
            self.assertEqual(card['executed_participation']['candle_taker_delta_proxy'],d['taker_delta_proxy'])
            self.assertEqual(card['structure']['status'], 'evaluated')
            self.assertEqual(card['auction_value']['status'], 'evaluated')
            self.assertEqual(card['positioning']['status'], 'evaluated')
            self.assertEqual(card['positioning']['funding_interval_hours'], 4.0)
            self.assertEqual(card['liquidity']['status'], 'evaluated')
            self.assertEqual(card['liquidity']['source_class'], 'native_l2_depth')
            self.assertEqual(card['economics']['status'], 'evaluated')
            self.assertEqual(dos['dossier']['execution_context']['funding']['status'], 'snapshot_normalized')

            prof=research.store.put([{'symbol':'ENAUSDT','status':'evaluated','price':100}],research.provenance('basis_profile',symbol='ENAUSDT',arguments={'symbol':'ENAUSDT','start_ms':cutoff_ms-3600000,'end_ms':cutoff_ms,'market':'futures'},specialist_status='complete_reconciled',summary={'poc':100,'vah':101,'val':99,'total':1000,'delta':100}))
            enriched=_call('candidate_dossier',{'symbol':'ENAUSDT','lane':'1h','supporting_handles':[l2['handle'],prof['handle']]})
            ec=enriched['dossier']['microstructure_card']
            self.assertEqual(ec['auction_value']['direct_profiles'][0]['summary']['poc'],100)
            self.assertEqual(ec['auction_value']['direct_profiles'][0]['handle'],prof['handle'])
            declared={'priority':[{'symbol':'ENAUSDT','opportunity_id':'fixture','dossier_handles':[enriched['handle']],'evidence_handles':[enriched['handle']]}]}
            projected=dossier.qualify_candidate_dossiers(declared,research.store.load,expected_cutoff_ms=cutoff_ms)
            self.assertEqual(projected[0]['microstructure_card'],ec)
            self.assertIn(prof['handle'],ist.extract_artifact_dependencies(research.store.load(enriched['handle'])))


    def test_e2e_c01_inline_brief_and_native_funding_reconciliation(self):
        """Pass 2 E2E: render_c01_inline_brief on real build_c01_v131_context_bundle()
        output (zero None/keys placeholders) and _reconcile_funding on verified vs. unverified native snapshots.
        """
        import csv, hashlib
        import c01_c02_context as c012
        import c04_handover as c04h

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            ev_dir = td_p / 'ev'
            kl_dir = ev_dir / 'klines'
            kl_dir.mkdir(parents=True)
            base_4h = (1700000000000 // (4 * 3600000)) * (4 * 3600000)
            cutoff_ms = base_4h + 60 * 4 * 3600000

            def _sha(path):
                return hashlib.sha256(path.read_bytes()).hexdigest()

            entries = []
            for sym in ('BTCUSDT', 'ETHUSDT', 'SOLUSDT'):
                for lane, step, count in (('4h', 4 * 3600000, 60), ('1h', 3600000, 60), ('15m', 900000, 100)):
                    t_start = cutoff_ms - count * step
                    csv_p = kl_dir / f'klines_{sym}_{lane}.csv'
                    with csv_p.open('w', newline='', encoding='utf-8') as f:
                        w = csv.writer(f)
                        w.writerow(['open_time_ms', 'open', 'high', 'low', 'close', 'volume', 'close_time_ms', 'quote_volume', 'taker_base_volume', 'taker_quote_volume', 'trade_count'])
                        px = 100.0 if sym != 'BTCUSDT' else 90000.0
                        for i in range(count):
                            t0 = t_start + i * step
                            ct = t0 + step - 1
                            o = px
                            c = px * (1.001 if lane != '15m' else 0.9995)
                            h = max(o, c) * 1.003
                            l = min(o, c) * 0.997
                            v = 5000.0
                            qv = v * c
                            w.writerow([t0, f'{o:.4f}', f'{h:.4f}', f'{l:.4f}', f'{c:.4f}', f'{v:.2f}', ct, f'{qv:.2f}', f'{v*0.52:.2f}', f'{qv*0.52:.2f}', 200])
                            px = c
                    entries.append({
                        'symbol': sym, 'lane': lane, 'market': 'futures',
                        'file': f'klines_{sym}_{lane}.csv', 'sha256': _sha(csv_p),
                        'rows': count, 'first_open_ms': t_start, 'last_close_ms': cutoff_ms - 1,
                    })

            manifest_p = ev_dir / 'manifest.json'
            manifest_p.write_text(json.dumps({
                'schema': 'c03-evidence-v1',
                'run_id': 'run_c01_brief',
                'cutoff_ms': cutoff_ms,
                'mode': 'archive_reconstruction',
                'source': 'binance_fapi',
                'history_root': str(kl_dir),
                'symbols': ['BTCUSDT', 'ETHUSDT', 'SOLUSDT'],
                'metadata': {s: {'contract_type': 'COIN', 'underlyingType': 'COIN'} for s in ('BTCUSDT', 'ETHUSDT', 'SOLUSDT')},
                'entries': entries,
                'snapshot_entries': {},
                'positioning_entries': {},
                'document_entries': {},
            }), encoding='utf-8')

            built = c012.build_c01_v131_context_bundle(ev_dir, str(manifest_p), cutoff_ms=cutoff_ms, expected_run_id='run_c01_brief')
            brief = c012.render_c01_inline_brief(built)
            md = brief['brief_markdown']
            self.assertIn('BTCUSDT', md)
            self.assertIn('4h: eff=', md)
            self.assertIn('advancing=', md)
            self.assertNotIn('close=None', md)
            self.assertNotIn('keys: 15m, 1h, 4h', md)
            self.assertLess(brief['bytes'], 3072)

        # Native funding reconciliation: verified cadence passes, unverified fails closed
        h_ver = 'a' * 32
        h_unv = 'b' * 32
        class _Reader:
            def inspect(self, h): return {'eligible': True}
            def artifact(self, h):
                if h == h_ver:
                    return {'provenance': {'tool': 'normalized_positioning_snapshot'}, 'rows': [{'symbol': 'ENAUSDT', 'cadence_verified': True, 'funding_interval_hours': 4.0, 'indicative_funding_rate_pct': 0.025}]}
                return {'provenance': {'tool': 'normalized_positioning_snapshot'}, 'rows': [{'symbol': 'FETUSDT', 'cadence_verified': False, 'funding_interval_hours': None, 'indicative_funding_rate_pct': -0.015}]}

        b_ok = []
        c04h._reconcile_funding({'evidence_handle': h_ver, 'cadence_hours': 4.0, 'rate_pct': 0.025}, 'ENAUSDT', {h_ver}, _Reader(), b_ok)
        self.assertEqual(b_ok, [])
        b_fail = []
        c04h._reconcile_funding({'evidence_handle': h_unv, 'cadence_hours': 8.0, 'rate_pct': -0.015}, 'FETUSDT', {h_unv}, _Reader(), b_fail)
        self.assertTrue(any('unverified or null funding_interval_hours' in x for x in b_fail))


if __name__ == '__main__':
    unittest.main()
