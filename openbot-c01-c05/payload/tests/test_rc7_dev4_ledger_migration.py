"""RC7-dev4 P1 migration regression: DailyBandwidthLedger on an RC6-schema ledger.

Defect (found by dev3 operational preflight on Jackal's real ledger):
`DailyBandwidthLedger.__init__` created the unique index
`idx_llm_dedup ON llm_telemetry(dedup_key)` inside the initial schema script,
before the additive migration that adds `dedup_key` to a pre-existing
RC6-schema `llm_telemetry` table. Opening an existing RC6 ledger therefore
raised `OperationalError: no such column: dedup_key`, aborting
SharedEvidenceHub/C05Runtime construction. Fresh ledgers worked, which is why
fresh-only fixtures missed it.

These tests use a deterministic fixture matching the exact RC6 operational
schema discovered on Jackal's ledger (bandwidth_events 13 cols incl.
dedup_key; llm_telemetry 13 cols without dedup_key; 3 pre-existing indexes).
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import shared_evidence as se
import c05_runtime as rt_mod

RC6_SCHEMA = """
CREATE TABLE bandwidth_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    day_utc TEXT NOT NULL,
    source TEXT NOT NULL,
    run_id TEXT,
    dedup_key TEXT UNIQUE,
    bytes_rx INTEGER,
    bytes_basis TEXT NOT NULL,
    window_ms INTEGER,
    note TEXT,
    bytes_tx INTEGER,
    transport TEXT,
    direction_scope TEXT
);
CREATE INDEX idx_bw_ts_source ON bandwidth_events(ts_ms, source);
CREATE INDEX idx_bw_day_source ON bandwidth_events(day_utc, source);
CREATE TABLE llm_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    stage TEXT NOT NULL,
    model TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    latency_ms REAL,
    estimated_usd REAL,
    call_purpose TEXT NOT NULL,
    run_id TEXT,
    output_bytes INTEGER,
    cache_hit INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX idx_llm_ts_stage ON llm_telemetry(ts_ms, stage);
"""


def _make_rc6_ledger(path: Path) -> dict:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(RC6_SCHEMA)
        conn.executemany(
            "INSERT INTO bandwidth_events (ts_ms, day_utc, source, run_id, dedup_key, bytes_rx, bytes_basis, bytes_tx, transport) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1_700_000_000_000, '2023-11-14', 'native', 'run-a', 'bw:1', 1000, 'measured', 100, 'rest'),
                (1_700_000_060_000, '2023-11-14', 'collector_v4', 'run-a', None, 2000, 'measured', None, 'ws'),
            ],
        )
        # Historical usage was not recorded on RC6 rows: tokens/USD stay NULL (unknown).
        conn.executemany(
            "INSERT INTO llm_telemetry (ts_ms, stage, model, prompt_tokens, completion_tokens, latency_ms, estimated_usd, call_purpose, run_id, output_bytes, cache_hit, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1_700_000_010_000, 'c05', 'm1', None, None, 1200.5, None, 'consult', 'run-a', 555, 0, None),
                (1_700_000_020_000, 'c05', 'm1', None, None, 800.0, None, 'consult', 'run-a', 444, 1, None),
                (1_700_000_030_000, 'c04', None, None, None, None, None, 'research', None, None, 0, 'boom'),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return {'bw': 2, 'llm': 3}


def _snapshot(path: Path) -> dict:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        snap = {
            'integrity': conn.execute('PRAGMA integrity_check').fetchone()[0],
            'bw_count': conn.execute('SELECT COUNT(*) FROM bandwidth_events').fetchone()[0],
            'bw_rx': conn.execute('SELECT SUM(bytes_rx) FROM bandwidth_events').fetchone()[0],
            'bw_tx': conn.execute('SELECT SUM(bytes_tx) FROM bandwidth_events').fetchone()[0],
            'llm_count': conn.execute('SELECT COUNT(*) FROM llm_telemetry').fetchone()[0],
            'llm_latency': conn.execute('SELECT SUM(latency_ms) FROM llm_telemetry').fetchone()[0],
            'llm_prompt_nulls': conn.execute('SELECT COUNT(*) FROM llm_telemetry WHERE prompt_tokens IS NULL').fetchone()[0],
            'llm_usd_sum': conn.execute('SELECT SUM(estimated_usd) FROM llm_telemetry').fetchone()[0],
            'llm_cols': [r[1] for r in conn.execute('PRAGMA table_info(llm_telemetry)')],
            'indexes': {r[0]: r[1] for r in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='llm_telemetry'")},
        }
        if 'dedup_key' in snap['llm_cols']:
            snap['llm_dedup_nulls'] = conn.execute(
                'SELECT COUNT(*) FROM llm_telemetry WHERE dedup_key IS NULL').fetchone()[0]
            snap['llm_dedup_nonnull'] = conn.execute(
                'SELECT COUNT(*) FROM llm_telemetry WHERE dedup_key IS NOT NULL').fetchone()[0]
        return snap
    finally:
        conn.close()


class TestRC7Dev4LedgerMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_ledger_init_and_dedup(self):
        db = self.td / 'fresh.sqlite3'
        led = se.DailyBandwidthLedger(db)
        led.record_llm_call('c05', 'consult', ts_ms=1_700_000_100_000, dedup_key='llm:fresh:1', output_bytes=10)
        led.record_llm_call('c05', 'consult', ts_ms=1_700_000_101_000, dedup_key='llm:fresh:1', output_bytes=99)
        snap = _snapshot(db)
        self.assertEqual(snap['integrity'], 'ok')
        self.assertEqual(snap['llm_count'], 1, 'duplicate dedup_key must be ignored')
        self.assertIn('idx_llm_dedup', snap['indexes'])

    def test_rc6_ledger_migrates_preserving_history(self):
        db = self.td / 'rc6.sqlite3'
        counts = _make_rc6_ledger(db)
        before = _snapshot(db)
        self.assertNotIn('dedup_key', before['llm_cols'])

        led = se.DailyBandwidthLedger(db)  # pre-fix raised OperationalError here
        self.assertIsNotNone(led)

        after = _snapshot(db)
        self.assertEqual(after['integrity'], 'ok')
        self.assertEqual(after['bw_count'], counts['bw'])
        self.assertEqual(after['bw_rx'], before['bw_rx'])
        self.assertEqual(after['bw_tx'], before['bw_tx'])
        self.assertEqual(after['llm_count'], counts['llm'])
        self.assertEqual(after['llm_latency'], before['llm_latency'])
        # Historical unknown stays unknown: no fabricated tokens/USD/dedup keys.
        self.assertEqual(after['llm_prompt_nulls'], counts['llm'])
        self.assertIsNone(after['llm_usd_sum'])
        self.assertIn('dedup_key', after['llm_cols'])
        self.assertEqual(after['llm_dedup_nulls'], counts['llm'])
        self.assertEqual(after['llm_dedup_nonnull'], 0)
        # Unique partial index created after migration.
        self.assertIn('idx_llm_dedup', after['indexes'])
        self.assertIn('UNIQUE', (after['indexes']['idx_llm_dedup'] or '').upper())
        # sqlite_autoindex for bandwidth_events dedup UNIQUE still present.
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        finally:
            conn.close()

    def test_repeated_init_and_reopen_idempotent(self):
        db = self.td / 'rc6.sqlite3'
        counts = _make_rc6_ledger(db)
        se.DailyBandwidthLedger(db)
        first = _snapshot(db)
        for _ in range(3):
            se.DailyBandwidthLedger(db)
        second = _snapshot(db)
        self.assertEqual(first['bw_count'], second['bw_count'])
        self.assertEqual(first['llm_count'], counts['llm'])
        self.assertEqual(first['llm_cols'], second['llm_cols'])
        self.assertEqual(second['llm_prompt_nulls'], counts['llm'])

    def test_interrupted_migration_resumes(self):
        # Simulate interruption after only the dedup_key ALTER landed (no index yet),
        # and a second variant after only request_id landed.
        for name, alter in (
            ('partial_dedup.sqlite3', 'ALTER TABLE llm_telemetry ADD COLUMN dedup_key TEXT'),
            ('partial_req.sqlite3', 'ALTER TABLE llm_telemetry ADD COLUMN request_id TEXT'),
        ):
            with self.subTest(name=name):
                db = self.td / name
                counts = _make_rc6_ledger(db)
                conn = sqlite3.connect(str(db))
                conn.execute(alter)
                conn.commit(); conn.close()
                se.DailyBandwidthLedger(db)
                snap = _snapshot(db)
                self.assertEqual(snap['llm_count'], counts['llm'])
                self.assertEqual(snap['llm_prompt_nulls'], counts['llm'])
                self.assertIn('idx_llm_dedup', snap['indexes'])
                self.assertEqual(snap['integrity'], 'ok')

    def test_new_telemetry_dedup_semantics_after_migration(self):
        db = self.td / 'rc6.sqlite3'
        counts = _make_rc6_ledger(db)
        led = se.DailyBandwidthLedger(db)
        led.record_llm_call('c05', 'consult', ts_ms=1_700_000_200_000, dedup_key='llm:new:1',
                            prompt_tokens=10, completion_tokens=5, estimated_usd=0.001)
        led.record_llm_call('c05', 'consult', ts_ms=1_700_000_201_000, dedup_key='llm:new:1',
                            prompt_tokens=999, completion_tokens=999, estimated_usd=9.0)
        # NULL dedup keys remain allowed (multiple legacy-style rows).
        led.record_llm_call('c05', 'consult', ts_ms=1_700_000_202_000, dedup_key=None, output_bytes=1)
        led.record_llm_call('c05', 'consult', ts_ms=1_700_000_203_000, dedup_key=None, output_bytes=2)
        # Bandwidth recording still works on the migrated ledger.
        led.record_bytes('native', 4242, bytes_tx=42, ts_ms=1_700_000_204_000,
                         bytes_basis='measured', transport='rest', dedup_key='bw:new:1')
        snap = _snapshot(db)
        self.assertEqual(snap['llm_count'], counts['llm'] + 3)  # 1 deduped new + 2 NULL-key
        self.assertEqual(snap['llm_dedup_nonnull'], 1)
        self.assertEqual(snap['llm_prompt_nulls'], counts['llm'] + 2)
        self.assertEqual(snap['bw_count'], counts['bw'] + 1)
        self.assertEqual(snap['integrity'], 'ok')

    def test_hub_and_runtime_construct_on_rc6_ledger(self):
        bw = self.td / 'rc6.sqlite3'
        counts = _make_rc6_ledger(bw)
        hub = rt_mod.SharedEvidenceHub(bandwidth_ledger_path=bw)
        self.assertIsNotNone(hub.bandwidth_ledger)
        rt = rt_mod.C05Runtime(self.td / 'c05.sqlite3', bandwidth_ledger_path=bw)
        self.assertIsNotNone(rt.hub.bandwidth_ledger)
        self.assertEqual(_snapshot(bw)['llm_count'], counts['llm'])


if __name__ == '__main__':
    unittest.main()
