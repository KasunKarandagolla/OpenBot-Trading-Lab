"""Session 2 WP10, WP11, WP12 and Session 1 F3/F4 closure tests for C01–C03."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import pytest

import c01_c02_context as ctx
import c01_digest as dig
import c03_dossier as dos
import c03_research as res
import c03_tool as tool
import opportunity_discovery as od


CUTOFF_MS = 1_760_000_000_000


class TestWP10AnticipatoryIntelligence:
    def test_lifecycle_stage_fixtures(self):
        # Bullish early breakout -> active_expansion
        assert ctx.classify_lifecycle_stage(
            family='breakout_acceptance',
            direction='long',
            features={'closes_above': 2, 'closes_below': 0},
        ) == 'active_expansion'
        # Bearish developing trend continuation -> developing_migration
        assert ctx.classify_lifecycle_stage(
            family='trend_continuation',
            direction='short',
            features={'efficiency': -0.70},
        ) == 'developing_migration'
        # Range compression -> early_compression
        assert ctx.classify_lifecycle_stage(
            features={'range_ratio': 0.65, 'prior_range_ratio': 0.72},
        ) == 'early_compression'
        # Failed breakout -> exhausted_or_failed
        assert ctx.classify_lifecycle_stage(
            family='failed_breakout',
            direction='short',
            features={'failed_high': 1, 'failed_low': 0},
        ) == 'exhausted_or_failed'
        # Mature extended trend
        assert ctx.classify_lifecycle_stage(
            family='breakout_acceptance',
            direction='long',
            features={'closes_above': 7},
        ) == 'mature_extended'
        # Unknown when insufficient evidence
        assert ctx.classify_lifecycle_stage(features={}) == 'unknown'

    def test_map_nomination_lifecycle_stage_pure(self):
        nom = {'strength': 1.25, 'direction': 'long', 'lifecycle_stage': 'early'}
        assert od.map_nomination_lifecycle_stage('early_breakout', nom) == 'active_expansion'
        assert nom['strength'] == 1.25  # never mutated
        assert od.map_nomination_lifecycle_stage('failed_breakout', {}) == 'exhausted_or_failed'
        assert od.map_nomination_lifecycle_stage('pre_expansion_pressure', {}) == 'pre_expansion'

    def test_anticipatory_hypothesis_point_in_time_and_epistemics(self):
        hyp = ctx.build_anticipatory_hypothesis(
            symbol='BTCUSDT',
            horizon='1h',
            lifecycle_stage='pre_expansion',
            direction_hypothesis='two_sided',
            cutoff_ms=CUTOFF_MS,
            observed_ms=CUTOFF_MS - 5 * 60_000,
            observations=['Range ratio compressed to 0.72 on closed 1h bars.'],
            inferences=['Executed delta proves passive absorption at range low.'],
            competing_explanations=['Low-volatility drift awaiting macro catalyst'],
            invalidating_evidence=['Two consecutive 1h closes below range low'],
            unresolved_uncertainty=['4H positioning pending'],
            flow_4h_status={'status': 'unqualified', 'reason': 'boot_rollover_quality_code_4'},
            lower_tf_preserved=True,
        )
        assert hyp['execution_authorized'] is False
        assert hyp['freshness']['status'] == 'fresh'
        assert hyp['flow_qualification']['status'] == 'unqualified'
        assert hyp['flow_qualification']['substituted_with_lower_tf'] is False
        assert hyp['flow_qualification']['lower_tf_opportunities_preserved'] is True
        assert hyp['epistemic_separation']['executed_delta_proves_intent_absorption_or_l2'] is False
        assert len(hyp['epistemic_separation']['warnings']) == 1
        assert 'executed_delta_cannot_prove_intent_or_absorption' in hyp['unresolved_uncertainty']
        assert '4h_flow_unqualified' in hyp['unresolved_uncertainty']
        assert ctx.validate_anticipatory_hypothesis(hyp, cutoff_ms=CUTOFF_MS)['valid'] is True

        # Point-in-time violation rejected
        with pytest.raises(ValueError, match='point-in-time'):
            ctx.build_anticipatory_hypothesis(
                symbol='BTCUSDT',
                horizon='1h',
                lifecycle_stage='unknown',
                cutoff_ms=CUTOFF_MS,
                observed_ms=CUTOFF_MS + 1,
            )

        # Validation rejects silent 4H substitution
        bad = dict(hyp, flow_qualification={**hyp['flow_qualification'], 'substituted_with_lower_tf': True})
        val = ctx.validate_anticipatory_hypothesis(bad, cutoff_ms=CUTOFF_MS)
        assert val['valid'] is False
        assert any('substituted' in e for e in val['errors'])

    def test_c01_digest_preserves_unqualified_4h_flow(self):
        out = dig.build_digest(
            universe={'cutoff_ms': CUTOFF_MS, 'eligible_count': 515},
            primary={},
            broad={},
            spot={},
            oi={},
            funding={},
            watermarks={},
            flow_qualification={'lane_4h': {'status': 'unqualified', 'qualified': False, 'reason': 'quality_code_4'}},
        )
        fq = out['overview']['flow_qualification']['lane_4h']
        assert fq['status'] == 'unqualified'
        assert fq['qualified'] is False
        assert fq['substituted_with_lower_tf'] is False
        assert fq['lower_tf_opportunities_preserved'] is True
        assert out['overview']['epistemic_limits']['executed_delta_proves_intent_absorption_or_l2'] is False


class TestWP11ComparativeTriage:
    def test_triage_ties_conflicts_low_liq_and_no_quotas(self):
        candidates = [
            {
                'symbol': 'STARUSDT',
                'lane': '4h',
                'lifecycle_stage': 'developing_migration',
                'timeframe_directions': {'4h': 'long', '1h': 'short', '15m': 'short'},
                'evidence_handles': ['h1', 'h2'],
                'nominations': {'breakout_acceptance': {'strength': 2.5, 'direction': 'short'}},
                'remaining_room_pct': 6.4,
                'observed_ms': CUTOFF_MS - 10 * 60_000,
            },
            {
                'symbol': 'WLDUSDT',
                'lane': '4h',
                'lifecycle_stage': 'active_expansion',
                'timeframe_directions': {'4h': 'short', '1h': 'short'},
                'evidence_handles': ['h3', 'h4', 'h5'],
                'nominations': {'breakout_acceptance': {'strength': 2.5, 'direction': 'short'}},
                'remaining_room_pct': 9.2,
                'observed_ms': CUTOFF_MS - 5 * 60_000,
            },
            {
                'symbol': 'THINUSDT',
                'lane': '1h',
                'lifecycle_stage': 'pre_expansion',
                'timeframe_directions': {'1h': 'long'},
                'evidence_handles': ['h6'],
                'liquidity_context': {'status': 'insufficient_depth', 'fully_covered_both_sides': False},
                'observed_ms': CUTOFF_MS - 2 * 60_000,
            },
        ]
        # Accessible via both c03_dossier and c03_research
        assert res.build_comparative_triage is dos.build_comparative_triage
        tri = dos.build_comparative_triage(
            candidates,
            cutoff_ms=CUTOFF_MS,
            selected_symbols=['WLDUSDT', 'THINUSDT'],
            close_alternative_symbols=['STARUSDT'],
        )
        assert tri['schema'] == dos.COMPARATIVE_TRIAGE_SCHEMA
        assert tri['input_count'] == 3  # inclusive, no premature exclusion
        assert tri['scoring_applied'] is False
        assert tri['quotas_applied'] is False
        assert tri['shortlist_cap_applied'] is False
        assert tri['liquidity_cutoff_applied'] is False
        assert tri['execution_authorized'] is False

        # Score-ceiling tie detection
        assert len(tri['tie_group_summary']) == 1
        assert tri['tie_group_summary'][0]['symbols'] == ['STARUSDT', 'WLDUSDT']

        # STAR conflicting timeframes surfaced
        star = tri['by_symbol']['STARUSDT']
        assert star['timeframe_alignment'] == 'conflicting'
        assert star['timeframe_conflict'] is True
        assert 'STARUSDT' in tri['conflict_symbols']
        assert star['contradictory_evidence_count'] >= 1

        # Low-liquidity exception preserved and NOT blocked
        thin = tri['by_symbol']['THINUSDT']
        assert thin['low_liquidity_exception'] is True
        assert thin['blocked_by_liquidity_cutoff'] is False
        assert 'THINUSDT' in tri['low_liquidity_exceptions']

        # Actionable witness comparing selected WLD vs close rejected STAR
        w_pair = next(w for w in tri['selected_vs_rejected_witnesses'] if w['selected'] == 'WLDUSDT' and w['close_alternative'] == 'STARUSDT')
        assert any('tf:aligned_bearish vs conflicting' in d for d in w_pair['distinguishing_factors'])
        assert any('shared_tie_groups:' in d for d in w_pair['distinguishing_factors'])


class TestWP12PreliminaryEconomics:
    def _beamx_slippage(self):
        return {
            'spread_bps': 4.5,
            'tiers': [
                {
                    'notional_usd': 10_000.0,
                    'fully_covered_both_sides': True,
                    'buy': {'adverseSlippageBpsFromMid': 18.35, 'fullyCoveredByObservedDepth': True},
                    'sell': {'adverseSlippageBpsFromMid': 18.35, 'fullyCoveredByObservedDepth': True},
                    'round_trip_slippage_bps_illustration': 36.70,
                },
                {
                    'notional_usd': 50_000.0,
                    'fully_covered_both_sides': True,
                    'buy': {'adverseSlippageBpsFromMid': 56.555, 'fullyCoveredByObservedDepth': True},
                    'sell': {'adverseSlippageBpsFromMid': 56.555, 'fullyCoveredByObservedDepth': True},
                    'round_trip_slippage_bps_illustration': 113.11,
                },
                {
                    'notional_usd': 100_000.0,
                    'fully_covered_both_sides': False,
                    'buy': {'adverseSlippageBpsFromMid': 176.985, 'fullyCoveredByObservedDepth': False},
                    'sell': {'adverseSlippageBpsFromMid': 176.985, 'fullyCoveredByObservedDepth': False},
                    'round_trip_slippage_bps_illustration': 353.97,
                },
            ],
        }

    def test_beamx_size_sensitivity_no_extrapolation_and_distinct_tiers(self):
        assert res.assess_preliminary_economics is dos.assess_preliminary_economics
        # Proposed notional $25k does NOT match $10k/$50k/$100k tiers -> no extrapolation!
        econ_25k = dos.assess_preliminary_economics(
            symbol='BEAMXUSDT',
            proposed_notional_usd=25_000.0,
            direction='long',
            entry_low=0.0100,
            entry_high=0.0102,
            invalidation=0.0095,
            target_price=0.0115,
            slippage_summary=self._beamx_slippage(),
            fee_rt_bps=8.0,
            funding_carry_bps=0.0,  # explicit known zero
            slippage_includes_spread=True,
        )
        assert econ_25k['reference_tiers_distinct'] is True
        assert [t['notional_usd'] for t in econ_25k['reference_tiers']] == [10_000.0, 50_000.0, 100_000.0]
        assert econ_25k['proposed_size_slippage']['status'] == 'unknown_unmeasured_at_proposed_size'
        assert econ_25k['proposed_size_slippage']['extrapolated'] is False
        assert econ_25k['proposed_size_slippage']['round_trip_slippage_bps'] is None
        assert econ_25k['cost_components']['slippage_rt']['status'] == 'unknown'
        assert econ_25k['cost_components']['funding_carry']['status'] == 'known_zero'
        assert econ_25k['cost_components']['funding_carry']['value'] == 0.0
        assert econ_25k['net_r_interval'] is None
        assert econ_25k['net_r_reason'] == 'unknown_cost_components'
        assert econ_25k['research_effort_allocation'] == 'data_needed'
        assert econ_25k['authorizes_execution'] is False
        assert econ_25k['universal_rejection_threshold_applied'] is False

    def test_exact_measured_size_and_insufficient_depth(self):
        # Exact $10k match -> measured and net R computed via c04_economics
        econ_10k = dos.assess_preliminary_economics(
            symbol='BEAMXUSDT',
            proposed_notional_usd=10_000.0,
            direction='long',
            entry_low=1.00,
            entry_high=1.02,
            invalidation=0.95,
            target_price=1.20,
            slippage_summary=self._beamx_slippage(),
            fee_rt_bps=10.0,
            funding_carry_bps=2.0,
            slippage_includes_spread=True,
        )
        assert econ_10k['proposed_size_slippage']['status'] == 'measured'
        assert econ_10k['proposed_size_slippage']['round_trip_slippage_bps'] == pytest.approx(36.70)
        assert econ_10k['cost_components']['spread']['status'] == 'included_in_slippage'
        assert econ_10k['total_known_round_trip_cost_bps'] == pytest.approx(48.70)
        assert econ_10k['net_r_interval'] is not None
        assert econ_10k['net_r_interval']['max'] > econ_10k['net_r_interval']['min'] > 0
        assert econ_10k['research_effort_allocation'] == 'high'

        # Exact $100k match with insufficient depth -> never extrapolated, effort conditional_resize
        econ_100k = dos.assess_preliminary_economics(
            symbol='BEAMXUSDT',
            proposed_notional_usd=100_000.0,
            slippage_summary=self._beamx_slippage(),
        )
        assert econ_100k['proposed_size_slippage']['status'] == 'insufficient_depth'
        assert econ_100k['proposed_size_slippage']['extrapolated'] is False
        assert econ_100k['proposed_size_slippage']['round_trip_slippage_bps'] is None
        assert econ_100k['research_effort_allocation'] == 'conditional_resize'


class TestC03ToolF3F4Closure:
    def test_f3_cleans_up_orphaned_tmp_on_replace_failure(self, tmp_path):
        with mock.patch('os.replace', side_effect=OSError('simulated NTFS lock')):
            tool._c03_read_cache_store(tmp_path, 'a' * 64, 'context', '{"ok": true}')
        cdir = tmp_path / 'c03_read_cache'
        assert cdir.is_dir()
        assert list(cdir.glob('*.tmp')) == []
        assert list(cdir.glob('*.json')) == []

    def test_f3_prune_ignores_vanished_file_stat_error(self, tmp_path):
        cdir = tmp_path / 'c03_read_cache'
        cdir.mkdir(parents=True)
        ghost = cdir / 'ghost.json'
        ghost.write_text('{}', encoding='utf-8')
        real_stat = Path.stat

        def flaky_stat(self, *args, **kwargs):
            if self.name == 'ghost.json':
                raise FileNotFoundError('concurrently pruned')
            return real_stat(self, *args, **kwargs)

        with mock.patch.object(Path, 'stat', flaky_stat):
            tool._c03_read_cache_store(tmp_path, 'b' * 64, 'context', '{"ok": true}')
        assert (cdir / f"{'b' * 64}.json").is_file()

    def test_f4_summarize_c03_trace_separates_cap_and_read_cache_hits(self, tmp_path):
        trace = tmp_path / 'c03_tool_trace.jsonl'
        rows = [
            {'ts_ms': 1000, 'tool': 'capabilities', 'stage': 'tool_execution', 'elapsed_ms': 1.0, 'output_bytes': 10, 'cache_hit': True, 'cap_cache_hit': True, 'read_cache_hit': False},
            {'ts_ms': 1010, 'tool': 'context', 'stage': 'evidence_retrieval', 'elapsed_ms': 2.0, 'output_bytes': 20, 'cache_hit': True, 'cap_cache_hit': False, 'read_cache_hit': True},
            {'ts_ms': 1020, 'tool': 'inspect_result_table', 'stage': 'evidence_retrieval', 'elapsed_ms': 3.0, 'output_bytes': 30, 'cache_hit': True},
            {'ts_ms': 1030, 'tool': 'history', 'stage': 'evidence_retrieval', 'elapsed_ms': 4.0, 'output_bytes': 40, 'cache_hit': False},
        ]
        trace.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
        summary = tool.summarize_c03_trace(trace)
        assert summary['cache_hits'] == 3
        assert summary['cap_cache_hits'] == 1
        assert summary['read_cache_hits'] == 1
        assert summary['by_stage']['tool_execution']['cap_cache_hits'] == 1
        assert summary['by_stage']['tool_execution']['read_cache_hits'] == 0
        assert summary['by_stage']['evidence_retrieval']['cap_cache_hits'] == 0
        assert summary['by_stage']['evidence_retrieval']['read_cache_hits'] == 1
        assert summary['by_stage']['evidence_retrieval']['cache_hits'] == 2
