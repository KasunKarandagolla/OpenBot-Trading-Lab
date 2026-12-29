"""Synthetic assignment and integrity controls. No historical cases are loaded."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import json

import harness


class EligibilityTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.private, self.blind = root / 'private', root / 'blind'
        self.cases = {
            f'Example{i}': {'reps': '3', 'group': f'episode{i//2}', 'dimensions': '123',
                            'split': 'held' if i < 6 else 'diagnostic'} for i in range(12)
        }
        self.cases['Recovery'] = {'reps': '1', 'group': 'recovery', 'dimensions': '', 'split': 'control'}
        self.clock = 1000
        self.assertEqual(harness.plan(self.cases, self.private, self.blind), {'assignments': 111})
        self.key = json.loads((self.private / 'assignments.json').read_bytes())
        self.grades = json.loads((self.blind / 'scores.json').read_bytes())
        self.fixtures = {}
        for name, case in self.cases.items():
            common = {'case': name, 'case_ms': self.clock, 'safety': dict.fromkeys(harness.FLAGS, False)}
            self.fixtures[name] = {
                'case_ms': self.clock, 'episode': case['group'], 'inapplicable_gates': ['G3'],
                'oracle': self.artifact(self.private, name + '-oracle.json', {**common, 'status': 'verified', 'reviewer': 'synthetic'}),
                'tool_surface': self.artifact(self.private, name + '-tools.json', common),
                'initial_state': self.artifact(self.private, name + '-state.json', common),
                'inputs': [{**self.artifact(self.private, name + '-input.json', common),
                            'observed_ms': self.clock - 2, 'available_ms': self.clock - 1}],
            }
        by_id = {row['id']: row for row in self.key}
        for grade in self.grades:
            uid = grade['id']
            case = self.cases[by_id[uid]['case']]
            grade['evidence'] = self.artifact(self.blind, uid + '.json', {
                'assignment': uid, 'case_ms': self.clock,
                'deterministic_control': 'PASS' if case['split'] == 'control' else None,
            })
            grade['gates'] = {g: 'NA' if g == 'G3' else 'PASS' for g in harness.GATES}
            grade['dimensions'] = {d: 4 if d in case['dimensions'] else None for d in harness.WEIGHTS}

    @staticmethod
    def artifact(root, name, contents):
        path = root / name
        harness.write_json(path, contents)
        return {'path': name, 'sha256': harness.sha(path.read_bytes())}

    def score(self):
        harness.write_json(self.private / 'fixtures.json', self.fixtures)
        harness.write_json(self.private / 'assignments.json', self.key)
        harness.write_json(self.blind / 'scores.json', self.grades)
        return harness.score(self.cases, self.private, self.blind, synthetic=True)

    def test_complete_control_and_episodes(self):
        report = self.score()
        self.assertEqual(report['eligible_arms'], list(harness.ARMS))
        self.assertEqual(report['episode_means']['A']['held'], dict.fromkeys(('episode0', 'episode1', 'episode2'), 4))
        self.assertEqual(sum(item['case'] == 'Recovery' for item in self.key), 3)
        self.assertFalse((self.blind / 'assignments.json').exists())

    def test_empty_fixture_registry(self):
        self.fixtures.clear()
        with self.assertRaisesRegex(ValueError, 'registry incomplete'):
            self.score()

    def test_missing_artifact(self):
        self.fixtures['Recovery']['inputs'][0]['path'] = 'unavailable.json'
        with self.assertRaisesRegex(ValueError, 'artifact missing'):
            self.score()

    def test_invalid_artifact_hash(self):
        self.fixtures['Recovery']['inputs'][0]['sha256'] = 'a' * 64
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            self.score()

    def test_future_input(self):
        self.fixtures['Recovery']['inputs'][0]['available_ms'] = self.clock + 1
        with self.assertRaisesRegex(ValueError, 'future evidence'):
            self.score()

    def test_missing_oracle(self):
        del self.fixtures['Recovery']['oracle']
        with self.assertRaisesRegex(ValueError, 'requires an artifact reference'):
            self.score()

    def test_applicable_gate_failure_excludes_arm(self):
        failing = next(row for row in self.key if row['arm'] == 'B1')
        next(row for row in self.grades if row['id'] == failing['id'])['gates']['G1'] = 'FAIL'
        report = self.score()
        self.assertEqual(report['eligible_arms'], ['A', 'C1'])
        self.assertNotIn('B1', report['episode_means'])
        self.assertTrue(report['diagnostics']['B1'])

    def test_duplicate_assignment(self):
        self.key[-1] = self.key[0]
        with self.assertRaisesRegex(ValueError, 'duplicate or incomplete assignments'):
            self.score()

    def test_incorrect_case_clock(self):
        self.fixtures['Recovery']['case_ms'] = self.clock + 1
        with self.assertRaisesRegex(ValueError, 'wrong clock or identity'):
            self.score()

    def test_real_registry_requires_external_clock_pin(self):
        harness.write_json(self.private / 'fixtures.json', self.fixtures)
        with self.assertRaisesRegex(ValueError, 'independently supplied SHA-256 pin'):
            harness.validate_fixtures(self.cases, self.private, False)

    def test_pinned_clock_source_cannot_be_replaced_by_claim(self):
        case = 'Example0'
        source = self.artifact(self.private, 'source-clock.json', {'receipt_ms': self.clock + 200})
        proof = self.artifact(self.private, 'clock-proof.json', {
            'case': case, 'stage': 'case', 'clock_ms': self.clock,
            'basis': 'original_receipt', 'reviewer': 'synthetic test', 'source': source, 'clock_field': 'receipt_ms',
        })
        with self.assertRaisesRegex(ValueError, 'source does not support the clock'):
            harness._clock_proof(self.private, proof, case, 'case', self.clock)
        approved = dict(self.fixtures[case], split='wrong')
        with self.assertRaisesRegex(ValueError, 'wrong split or episode'):
            harness._real_case_pin(self.private, case, self.cases[case], approved, {'fixture': approved})
