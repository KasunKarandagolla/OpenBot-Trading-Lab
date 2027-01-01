"""Verification tests for OpenBot v1.3 WP3 (Research Intelligence & Two-Book Guidance)."""
from __future__ import annotations

from pathlib import Path
import unittest

RUNTIME_DIR = Path(__file__).resolve().parents[1] / 'runtime'

EMPTY_BOOK_REASONS = (
    'no_structural_edge',
    'regime_hostile',
    'benchmark_blocked',
    'data_or_coverage_gap',
    'correlated_exposure_only',
    'awaiting_confirmation',
)


class TestWP3GuidanceAndTwoBook(unittest.TestCase):
    def test_01_c01_advisory_regime_gates_present(self):
        txt = (RUNTIME_DIR / 'C01_INTELLIGENCE_ADDENDUM.md').read_text(encoding='utf-8')
        self.assertIn('regime_gates', txt)
        self.assertIn('advisory', txt.lower())
        self.assertIn('never as a mechanical blocker', txt.lower())

    def test_02_c02_two_book_and_coexistence_preserved(self):
        txt = (RUNTIME_DIR / 'C02_GUIDANCE.md').read_text(encoding='utf-8')
        self.assertIn('Book 1 (`4h` Swing)', txt)
        self.assertIn('Book 2 (`1h`/`15m` Tactical)', txt)
        self.assertIn('coexist', txt)
        self.assertIn('quiet compression coils', txt.lower())

    def test_03_c03_dossier_and_no_rigid_cluster_cap(self):
        txt = (RUNTIME_DIR / 'C03_RESEARCH_GUIDANCE.md').read_text(encoding='utf-8')
        self.assertIn('candidate_dossier', txt)
        self.assertIn('tick_reconciled=False', txt)
        self.assertIn('max 1 per cluster', txt)
        skill = (RUNTIME_DIR / 'SKILL.md').read_text(encoding='utf-8')
        self.assertIn('candidate_dossier', skill)

    def test_04_c04_two_book_six_empty_reasons_and_honest_economics(self):
        txt = (RUNTIME_DIR / 'C04_RESEARCH_GUIDANCE.md').read_text(encoding='utf-8')
        for reason in EMPTY_BOOK_REASONS:
            self.assertIn(reason, txt)
        self.assertIn('handoff_freshness', txt)
        self.assertIn('slippage_only_sensitivity', txt)
        self.assertIn('BTCUSDT', txt)
        self.assertIn('Never fabricate unknown fees', txt)


if __name__ == '__main__':
    unittest.main()
