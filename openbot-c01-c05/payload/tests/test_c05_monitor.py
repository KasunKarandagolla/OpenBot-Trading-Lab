"""Monitor regression: actual archived source, synthetic replay; no live network."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/"runtime"))
import c05_monitor as m
import test_c05_wp1 as t

class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.db=self.root/"c05_replay.sqlite"
        self.ledger=self.root/"daily.json"
        self.store=t.Store(self.db)
        self.addCleanup(self.temp.cleanup);self.addCleanup(self.store.close)
        self.plan,self.packet,self.receipt=t.plan("FETUSDT")
        self.store.import_plan(self.plan,self.packet,self.receipt,t.T)
    def basis(self,**kwargs):
        now=time.time()
        v=dict(day=datetime.fromtimestamp(now,timezone.utc).date().isoformat(),seed=100,http_attempts=120,analytical_attempts=100,overhead_attempts=20,cooldown_until=0)
        v.update(kwargs);self.ledger.write_text(json.dumps(v))
    def test_current_replay_status(self):
        self.store.batch(t.fet_obs(),t.T)
        r=m.replay_status(self.db)
        self.assertEqual(r["mode"],"offline_fixture")
        self.assertFalse(r["execution_authorized"]);self.assertFalse(r["production_routable"])
        self.assertEqual(r["plans"][0]["symbol"],"FETUSDT");self.assertTrue(r["plans"][0]["judgment_pending"])
        self.assertEqual(r["plans"][0]["phase"],"awaiting_judgment")
    def test_no_reducer_or_mutation(self):
        before=self.store.status();clock=self.store.conn.execute("SELECT v FROM metadata WHERE k='clock'").fetchone()[0]
        for _ in range(3):m.replay_status(self.db)
        self.assertEqual(before,self.store.status())
        self.assertEqual(clock,self.store.conn.execute("SELECT v FROM metadata WHERE k='clock'").fetchone()[0])
    def test_reads_committed_snapshot_not_uncommitted_writer(self):
        self.store.conn.execute("BEGIN IMMEDIATE")
        try:
            self.store.conn.execute("UPDATE metadata SET v=? WHERE k='clock'",(str(t.T+10000),))
            self.assertEqual(m.replay_status(self.db)["replay_clock_utc"],m.utc(t.T))
        finally:self.store.conn.execute("ROLLBACK")
    def test_symbol_filter(self):
        self.assertEqual(m.replay_status(self.db,"BTCUSDT")["plans"],[])
    def test_wrong_mode_refused(self):
        self.store.conn.execute("UPDATE metadata SET v='live' WHERE k='mode'")
        with self.assertRaises(m.MonitorError):m.replay_status(self.db)
    def test_tamper_reports_degraded(self):
        self.store.conn.execute("UPDATE active_state SET checkpoint_digest=?",("0"*64,))
        r=m.replay_status(self.db);self.assertEqual(r["status"],"degraded")
        self.assertEqual(r["unreadable_plans"],1);self.assertEqual(r["plans"],[])
    def test_missing_database_no_creation(self):
        p=self.root/"absent"/"c05_replay.sqlite"
        with self.assertRaises(m.MonitorError):m.replay_status(p)
        self.assertFalse(p.exists())
    def test_local_basis_accounting(self):
        self.basis()
        v=m.basis_status(self.ledger)
        self.assertEqual(v["local_used"],220);self.assertEqual(v["local_remaining"],9780)
        self.assertEqual(v["designated_alias"],"BASIS_API_KEY2")
        self.assertEqual(v["provider_auth"],"not_checked")
    def test_ledger_stale(self):
        self.basis(day="2000-01-01")
        self.assertIsNone(m.basis_status(self.ledger)["local_remaining"])
    def test_basis_cooldown(self):
        self.basis(cooldown_until=time.time()+3600)
        self.assertEqual(m.basis_status(self.ledger)["status"],"local_cooldown")
    def test_exhausted(self):
        self.basis(http_attempts=10000)
        v=m.basis_status(self.ledger);self.assertEqual(v["status"],"local_exhausted");self.assertEqual(v["local_remaining"],0)
    def test_malformed_basis(self):
        self.basis(http_attempts=True)
        with self.assertRaises(m.MonitorError):m.basis_status(self.ledger)
    def test_basis_failure_independent(self):
        self.ledger.write_text('{bad')
        a=argparse.Namespace(db=self.db,basis_ledger=self.ledger,basis_limit=10000,symbol=None,recent=5)
        r=m.snapshot(a)
        self.assertEqual(r["c05"]["status"],"readable");self.assertEqual(r["basis"]["status"],"unavailable")
    def test_no_secrets_in_output(self):
        self.basis(secret="DO_NOT_OUTPUT_PRIVATE_VALUE",by_run={"id":{"secret":"DO_NOT_OUTPUT_PRIVATE_VALUE"}})
        a=argparse.Namespace(db=self.db,basis_ledger=self.ledger,basis_limit=10000,symbol=None,recent=5)
        r=m.snapshot(a)
        self.assertNotIn("DO_NOT_OUTPUT_PRIVATE_VALUE",json.dumps(r))
        self.assertNotIn("DO_NOT_OUTPUT_PRIVATE_VALUE",m.display(r))
    def test_cli_output(self):
        result=subprocess.run([sys.executable,str(HERE.parent/"runtime/c05_monitor.py"),"--db",str(self.db),"--json"],capture_output=True,text=True,check=True)
        self.assertTrue(json.loads(result.stdout)["observer_only"])

if __name__=="__main__":unittest.main()
