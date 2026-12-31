"""Corrective patch regression tests for Workstreams 2 & 3 (RC5-F03, F04 wiring, F06, F07, F08, F13)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
PAYLOAD_ROOT = TESTS_DIR.parent
RT = PAYLOAD_ROOT / 'runtime'
if str(RT) not in sys.path:
    sys.path.insert(0, str(RT))

import c03_acquisition as acq
import c04_tool
import c04_workspace as cw_mod
import c05_logging as log_mod
import c05_runtime as cr
import c05_state_store as st_mod
import c05_worker as cw
import shared_evidence as se


def _seed_armed_plan(store: st_mod.C05StateStore, now_ms: int, *, opp_id='w23-1', symbol='BTCUSDT'):
    import test_rc5_reliability as _tr
    pid = _tr._seed_plan(store, now_ms, opp_id=opp_id, symbol=symbol, entry=100.0, stop=98.0, target=106.0)
    rec = store.get_plan(pid)
    plan = dict(rec['plan'])
    plan['metrics'] = [{'metric_id': 'm_atr_1h', 'capability': 'math.atr', 'symbol': symbol, 'lane': '1h', 'params': {'length': 3}}]
    # Also switch order_type to market so only the 1h bar requirement is active
    sz = dict(plan.get('sizing_and_costs') or {})
    sz['order_type'] = 'market'
    plan['sizing_and_costs'] = sz
    conn = sqlite3.connect(str(store.path))
    try:
        conn.execute('UPDATE plans SET plan_json=? WHERE plan_id=?', (json.dumps(plan), pid))
        conn.commit()
    finally:
        conn.close()
    return pid


# ---------------------------------------------------------------------------
# RC5-F03: Lifetime OS-level single-instance locking & 8-process race
# ---------------------------------------------------------------------------
class TestRC5F03WorkerLock(unittest.TestCase):
    def test_f03_eight_process_synchronized_startup_race_zero_dual_acquisitions(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            st_mod.C05StateStore(db)
            lock_path = cw.WorkerInstanceLock.default_path_for_db(db)
            meta_path = lock_path.with_name(lock_path.name + '.meta.json')

            worker_code = f"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, {str(RT)!r})
import c05_worker as cw

lock_path = Path(sys.argv[1])
db_path = Path(sys.argv[2])
go_flag = Path(sys.argv[3])
ready_dir = Path(sys.argv[4])
idx = sys.argv[5]
hold_s = float(sys.argv[6])

(ready_dir / f'r{{idx}}').write_text(str(os.getpid()), encoding='utf-8')
deadline = time.monotonic() + 10.0
while not go_flag.exists() and time.monotonic() < deadline:
    time.sleep(0.002)

lk = cw.WorkerInstanceLock(lock_path, db_path=db_path)
try:
    lk.acquire()
    # Record acquisition success + verify no other holder is recorded simultaneously
    print(json.dumps({{'status': 'acquired', 'pid': os.getpid(), 'recovered': bool(lk.recovered_stale_owner)}}), flush=True)
    time.sleep(hold_s)
    lk.release()
except cw.WorkerAlreadyRunningError as exc:
    print(json.dumps({{'status': 'blocked', 'pid': os.getpid(), 'owner_pid': (exc.owner or {{}}).get('pid')}}), flush=True)
"""

            scenarios = [
                ('fresh', None, None),
                ('stale_meta_dead_pid', 'meta', json.dumps({'pid': 99999997, 'token': 'dead', 'started_ms': 1})),
                ('stale_legacy_lock_json', 'legacy', json.dumps({'pid': 99999996, 'token': 'old', 'started_ms': 1})),
                ('fresh_round2', None, None),
            ]
            for label, seed_kind, seed_body in scenarios:
                sub = Path(td) / label
                sub.mkdir(exist_ok=True)
                go_flag = sub / 'go'
                ready_dir = sub / 'ready'
                ready_dir.mkdir(exist_ok=True)
                if seed_kind == 'meta':
                    meta_path.write_text(seed_body, encoding='utf-8')
                elif seed_kind == 'legacy':
                    meta_path.unlink(missing_ok=True)
                    lock_path.write_text(seed_body, encoding='utf-8')
                procs = [
                    subprocess.Popen(
                        [sys.executable, '-c', worker_code, str(lock_path), str(db), str(go_flag), str(ready_dir), str(i), '0.35'],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    for i in range(8)
                ]
                deadline = time.monotonic() + 10.0
                while len(list(ready_dir.glob('r*'))) < 8 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(len(list(ready_dir.glob('r*'))), 8, f'scenario {label}: workers did not all reach barrier')
                go_flag.write_text('1', encoding='utf-8')
                results = []
                for p in procs:
                    out, err = p.communicate(timeout=15)
                    self.assertEqual(p.returncode, 0, f'scenario {label}: rc={p.returncode} out={out} err={err}')
                    results.append(json.loads(out.strip()))
                acquired = [r for r in results if r['status'] == 'acquired']
                blocked = [r for r in results if r['status'] == 'blocked']
                self.assertEqual(len(acquired), 1, f'scenario {label}: expected exactly 1 acquisition, got {len(acquired)}: {results}')
                self.assertEqual(len(blocked), 7, f'scenario {label}: expected 7 blocked, got {len(blocked)}: {results}')
                # Blocked processes must read owner metadata cleanly via sidecar (zero PermissionError!)
                allowed_pids = {None, acquired[0]['pid']}
                if seed_kind == 'meta':
                    allowed_pids.add(json.loads(seed_body)['pid'])
                self.assertTrue(
                    all(b['owner_pid'] in allowed_pids for b in blocked),
                    f'scenario {label}: unexpected owner_pid in {blocked}',
                )
                # Lockfile itself is NEVER unlinked
                self.assertTrue(lock_path.exists())
                # Sidecar removed on clean release
                self.assertFalse(meta_path.exists())

    def test_f03_abrupt_owner_kill_releases_os_lock_automatically(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            lock_path = cw.WorkerInstanceLock.default_path_for_db(db)
            meta_path = lock_path.with_name(lock_path.name + '.meta.json')
            holder_code = f"""
import os, sys, time
sys.path.insert(0, {str(RT)!r})
import c05_worker as cw
lk = cw.WorkerInstanceLock({str(lock_path)!r}, db_path={str(db)!r})
lk.acquire()
print('LOCKED', flush=True)
time.sleep(30)
"""
            proc = subprocess.Popen(
                [sys.executable, '-c', holder_code],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                line = proc.stdout.readline().strip()
                self.assertEqual(line, 'LOCKED')
                # While alive, another process is blocked and reads sidecar PID cleanly
                dup = cw.WorkerInstanceLock(lock_path, db_path=db)
                with self.assertRaises(cw.WorkerAlreadyRunningError) as cm:
                    dup.acquire()
                self.assertEqual(cm.exception.owner.get('pid'), proc.pid)
                # Abruptly kill owner (no finally, no release!)
                proc.kill()
                proc.wait(timeout=5)
                # Sidecar metadata still exists (crashed), but OS lock is immediately released!
                self.assertTrue(meta_path.exists())
                rec = cw.WorkerInstanceLock(lock_path, db_path=db)
                rec.acquire()
                try:
                    self.assertIsNotNone(rec.recovered_stale_owner)
                    self.assertEqual(rec.recovered_stale_owner.get('pid'), proc.pid)
                finally:
                    rec.release()
                self.assertFalse(meta_path.exists())
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()
                proc.stderr.close()

    def test_f03_normalized_db_path_and_independent_dbs(self):
        with tempfile.TemporaryDirectory() as td:
            sub = Path(td) / 'sub'
            sub.mkdir()
            db_a = sub / 'alpha.sqlite3'
            db_b = sub / 'beta.sqlite3'
            db_a_alt = Path(td) / 'sub' / '..' / 'sub' / ('ALPHA.SQLITE3' if os.name == 'nt' else 'alpha.sqlite3')
            lock_a1 = cw.WorkerInstanceLock(cw.WorkerInstanceLock.default_path_for_db(db_a), db_path=db_a)
            lock_a2 = cw.WorkerInstanceLock(cw.WorkerInstanceLock.default_path_for_db(db_a_alt), db_path=db_a_alt)
            lock_b = cw.WorkerInstanceLock(cw.WorkerInstanceLock.default_path_for_db(db_b), db_path=db_b)
            self.assertEqual(lock_a1.db_path, lock_a2.db_path)
            self.assertNotEqual(lock_a1.db_path, lock_b.db_path)
            lock_a1.acquire()
            try:
                with self.assertRaises(cw.WorkerAlreadyRunningError):
                    lock_a2.acquire()
                # Distinct DB lock succeeds concurrently
                lock_b.acquire()
                lock_b.release()
            finally:
                lock_a1.release()


# ---------------------------------------------------------------------------
# RC5-F13: Complete credential redaction
# ---------------------------------------------------------------------------
class TestRC5F13LoggingRedaction(unittest.TestCase):
    def test_f13_redacts_bare_signature_headers_tokens_exceptions_and_preserves_analytics(self):
        secrets = [
            'sigBareHex0123456789abcdef',
            'sigMixedCase99887766aabbcc',
            'sigUrlEncDeadBeef11223344',
            'mbxKeySynth5566778899',
            'accessTokSynthEyJhbGciOi',
            'clientSecSynthXYZ12345',
            'authBearerSynthABC9876',
            'webhookSecSynthWH001122',
            'hmacDigest' + 'f' * 32,
        ]
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / 'c05_worker.log'
            logger = log_mod.C05Logger(log_path)
            try:
                exc = RuntimeError(
                    f'GET https://fapi.binance.com/fapi/v1/order?symbol=BTCUSDT&timestamp=1700000000&'
                    f'signature={secrets[0]}&recvWindow=5000 failed; '
                    f'pad={"p" * 260} signature={secrets[0]}'
                )
                logger.error(
                    'http_failure',
                    bare_url=f'signature={secrets[0]}',
                    mixed_url=f'https://example.test/hook?foo=1&SIGNATURE={secrets[1]}&bar=2#frag',
                    encoded_url=f'https://example.test/hook?foo=1%26signature%3D{secrets[2]}%26bar=2',
                    headers={
                        'X-MBX-APIKEY': secrets[3],
                        'Authorization': f'Bearer {secrets[6]}',
                        'X-Webhook-Signature': f'sha256={secrets[8]}',
                    },
                    inline_hdr=f'x-mbx-apikey: {secrets[3]} access_token={secrets[4]} client_secret={secrets[5]} webhook_secret={secrets[7]}',
                    exc=exc,
                    hmac_inline=f'hmac={secrets[8]}',
                    # Ordinary analytical fields MUST remain intact
                    remaining_r=2.45,
                    delta=-0.0321,
                    price=100.5,
                    symbol='BTCUSDT',
                )
                raw = log_path.read_text(encoding='utf-8')
                for s in secrets:
                    self.assertNotIn(s, raw, f'synthetic secret leaked into log: {s}')
                parsed = json.loads(raw.strip())
                self.assertEqual(parsed['remaining_r'], 2.45)
                self.assertEqual(parsed['delta'], -0.0321)
                self.assertEqual(parsed['price'], 100.5)
                self.assertEqual(parsed['symbol'], 'BTCUSDT')
                self.assertIn('foo=1', parsed['mixed_url'])
                self.assertIn('bar=2#frag', parsed['mixed_url'])
                self.assertIn('recvWindow=5000', parsed['exc'])
                self.assertNotIn('[REDACTED]]', raw)
                self.assertIn(log_mod.REDACTED, raw)
            finally:
                logger.close()


# ---------------------------------------------------------------------------
# RC5-F06: Advancing decision persistence for non-default config filenames
# ---------------------------------------------------------------------------
class TestRC5F06NonDefaultConfigPersistence(unittest.TestCase):
    def _make_minimal_case(self, root: Path, cutoff_ms: int):
        import test_rc5_wp1_wp5 as _tw
        case_dir, _ho, ho_sha = _tw._make_case(root, cutoff_ms)
        return case_dir, ho_sha

    def test_f06_cli_persists_effective_decision_ms_on_non_default_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now_ms = int(time.time() * 1000)
            cutoff = now_ms - 600_000
            init_dec = now_ms - 300_000
            case_dir, ho_sha = self._make_minimal_case(root, cutoff)
            out_dir = root / 'out'
            live_dir = root / 'live'
            out_dir.mkdir()
            live_dir.mkdir()

            cfg_path = root / 'custom_live_cfg.json'
            cfg = {
                'case_root': str(case_dir),
                'run_id': 'research-rc5-test',
                'cutoff_ms': cutoff,
                'decision_ms': init_dec,
                'handover_sha256': ho_sha,
                'output_dir': str(out_dir),
                'live_output_dir': str(live_dir),
                'clock_mode': 'live_advancing',
                'enable_read_cache': False,
            }
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding='utf-8')

            # Invoke c04_tool.py via CLI with non-default config filename
            p1 = subprocess.run(
                [sys.executable, str(RT / 'c04_tool.py'), '--config', str(cfg_path), 'call', 'capabilities'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            cap1 = json.loads(p1.stdout)
            self.assertEqual(cap1['clock_mode'], 'live_advancing')
            self.assertEqual(cap1['effective_decision_ms'], init_dec)

            # Verify _build_workspace receives _config_path from c04_tool.main and advances persistently
            loaded = json.loads(cfg_path.read_text(encoding='utf-8'))
            loaded['_config_path'] = str(cfg_path.resolve())
            t_new = now_ms - 60_000
            ws, _ = c04_tool._build_workspace(loaded)
            ws.live_clock = lambda: now_ms
            _, e_ok, _ = ws._register_live_artifact(
                [{'status': 'evaluated', 'value': 1}], 'live_price_and_bars',
                symbol='BTCUSDT', observed_ms=t_new, available_ms=t_new, allow_clock_advance=True,
            )
            self.assertEqual(e_ok['eligibility'], 'eligible_authoritative')
            self.assertEqual(ws.effective_decision_ms, t_new)

            # Genuinely future evidence MUST stay rejected!
            t_future = now_ms + 300_000
            _, e_fut, _ = ws._register_live_artifact(
                [{'status': 'evaluated', 'value': 2}], 'live_price_and_bars',
                symbol='BTCUSDT', observed_ms=t_future, available_ms=t_future, allow_clock_advance=True,
            )
            self.assertEqual(e_fut['eligibility'], 'post_decision_unavailable')
            self.assertEqual(ws.effective_decision_ms, t_new)

            # Separate second CLI invocation sees persisted advanced effective_decision_ms!
            p2 = subprocess.run(
                [sys.executable, str(RT / 'c04_tool.py'), '--config', str(cfg_path), 'call', 'capabilities'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            cap2 = json.loads(p2.stdout)
            self.assertEqual(cap2['effective_decision_ms'], t_new)
            self.assertEqual(cap2['initial_decision_ms'], init_dec)

            # historical_fixed stays frozen!
            fix_cfg_path = root / 'custom_fixed_cfg.json'
            fix_cfg = dict(cfg, clock_mode='historical_fixed', decision_ms=init_dec)
            fix_cfg_path.write_text(json.dumps(fix_cfg, indent=2), encoding='utf-8')
            fix_loaded = json.loads(fix_cfg_path.read_text(encoding='utf-8'))
            fix_loaded['_config_path'] = str(fix_cfg_path.resolve())
            ws_fix, _ = c04_tool._build_workspace(fix_loaded)
            ws_fix.live_clock = lambda: now_ms
            _, e_fix, _ = ws_fix._register_live_artifact(
                [{'status': 'evaluated', 'value': 3}], 'live_price_and_bars',
                symbol='BTCUSDT', observed_ms=t_new, available_ms=t_new, allow_clock_advance=True,
            )
            self.assertEqual(e_fix['eligibility'], 'post_decision_unavailable')
            self.assertEqual(ws_fix.effective_decision_ms, init_dec)


# ---------------------------------------------------------------------------
# RC5-F07: Prevent stale C04 context / candidate / report memoization
# ---------------------------------------------------------------------------
class TestRC5F07ReadCacheInvalidation(unittest.TestCase):
    def test_f07_unpinned_bypass_and_invalidation_rules(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            case_dir = root / 'case'
            live_dir = root / 'live'
            case_dir.mkdir()
            live_dir.mkdir()
            ho_path = case_dir / 'c03_handover.json'
            ho_path.write_text('{"v":1}', encoding='utf-8')
            rep_path = case_dir / 'MARKET_CONTEXT.md'
            rep_path.write_text('context v1', encoding='utf-8')

            base_cfg = {
                'run_id': 'r-f07',
                'cutoff_ms': 1000,
                'decision_ms': 2000,
                'effective_decision_ms': 2000,
                'clock_mode': 'live_advancing',
                'handover_sha256': 'a' * 64,
                'pinned_registry_sha256': 'b' * 64,
                'snapshot_sha256': 'c' * 64,
                'case_root': str(case_dir),
                'output_dir': str(root / 'out'),
                'live_output_dir': str(live_dir),
            }

            # Missing pinned_registry_sha256 bypasses ALL registry/dossier tools
            unpinned = dict(base_cfg)
            unpinned.pop('pinned_registry_sha256')
            for tool, args in (
                ('artifact', {'handle_id': 'd' * 32}),
                ('evidence_status', {'handle_id': 'd' * 32}),
                ('context', {}),
                ('candidate', {'opportunity_id': 'o1'}),
                ('report', {'name': 'MARKET_CONTEXT.md'}),
            ):
                ck, hit = c04_tool._read_cache_lookup(unpinned, tool, args)
                self.assertIsNone(ck, f'{tool} must bypass cache when unpinned')
                self.assertIsNone(hit)

            # Missing snapshot_sha256 bypasses frozen tools
            no_snap = dict(base_cfg)
            no_snap.pop('snapshot_sha256')
            for tool, args in (
                ('frozen_measures', {'symbol': 'BTCUSDT', 'lane': '1h', 'bars': 20}),
                ('frozen_measures_batch', {'requests': []}),
            ):
                ck, hit = c04_tool._read_cache_lookup(no_snap, tool, args)
                self.assertIsNone(ck)
                self.assertIsNone(hit)

            # Pinned repeated hit succeeds
            ck_ctx, hit0 = c04_tool._read_cache_lookup(base_cfg, 'context', {})
            self.assertIsNotNone(ck_ctx)
            self.assertIsNone(hit0)
            c04_tool._read_cache_store(base_cfg, ck_ctx, 'context', '{"ctx":"v1"}')
            ck_ctx2, hit1 = c04_tool._read_cache_lookup(base_cfg, 'context', {})
            self.assertEqual(ck_ctx2, ck_ctx)
            self.assertEqual(hit1, '{"ctx":"v1"}')

            # Advancing effective_decision_ms invalidates cache
            adv_cfg = dict(base_cfg, effective_decision_ms=2500)
            ck_adv, hit_adv = c04_tool._read_cache_lookup(adv_cfg, 'context', {})
            self.assertNotEqual(ck_adv, ck_ctx)
            self.assertIsNone(hit_adv)

            # Pinned registry hash change invalidates cache
            reg_cfg = dict(base_cfg, pinned_registry_sha256='e' * 64)
            ck_reg, hit_reg = c04_tool._read_cache_lookup(reg_cfg, 'context', {})
            self.assertNotEqual(ck_reg, ck_ctx)
            self.assertIsNone(hit_reg)

            # Live evidence registry update invalidates even with static pinned upstream registry!
            (live_dir / 'live_evidence_registry.json').write_text('{"h1":{"status":"evaluated"}}', encoding='utf-8')
            ck_live, hit_live = c04_tool._read_cache_lookup(base_cfg, 'context', {})
            self.assertNotEqual(ck_live, ck_ctx)
            self.assertIsNone(hit_live)
            (live_dir / 'live_evidence_registry.json').unlink()

            # Candidate/handover file mutation invalidates candidate cache
            ck_cand1, _ = c04_tool._read_cache_lookup(base_cfg, 'candidate', {'opportunity_id': 'o1'})
            c04_tool._read_cache_store(base_cfg, ck_cand1, 'candidate', '{"c":1}')
            ho_path.write_text('{"v":2}', encoding='utf-8')
            ck_cand2, hit_cand2 = c04_tool._read_cache_lookup(base_cfg, 'candidate', {'opportunity_id': 'o1'})
            self.assertNotEqual(ck_cand2, ck_cand1)
            self.assertIsNone(hit_cand2)

            # Different args produce distinct cache keys
            ck_cand_other, _ = c04_tool._read_cache_lookup(base_cfg, 'candidate', {'opportunity_id': 'o2'})
            self.assertNotEqual(ck_cand_other, ck_cand2)

            # Report file mutation invalidates report cache
            ck_rep1, _ = c04_tool._read_cache_lookup(base_cfg, 'report', {'name': 'MARKET_CONTEXT.md'})
            c04_tool._read_cache_store(base_cfg, ck_rep1, 'report', 'context v1')
            rep_path.write_text('context v2', encoding='utf-8')
            ck_rep2, hit_rep2 = c04_tool._read_cache_lookup(base_cfg, 'report', {'name': 'MARKET_CONTEXT.md'})
            self.assertNotEqual(ck_rep2, ck_rep1)
            self.assertIsNone(hit_rep2)


# ---------------------------------------------------------------------------
# RC5-F08: Small-transfer crash durability & transport hygiene
# ---------------------------------------------------------------------------
class TestRC5F08DurabilityAndTransport(unittest.TestCase):
    def test_f08_small_transfers_survive_abrupt_os_exit_without_double_counting(self):
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / 'ledger.json'
            crash_code = f"""
import os, sys
sys.path.insert(0, {str(RT)!r})
import c03_acquisition as acq
led = acq.SharedLedger({str(lp)!r}, run_id='f08-crash', max_attempts=100)
led.record_transfer('binance_fapi_weight', response_bytes=1111, latency_ms=5.0, transfer_id='tx-1')
led.record_transfer('binance_fapi_weight', response_bytes=2222, latency_ms=6.5, transfer_id='tx-2')
led.record_transfer('binance_fapi_funding_5m', response_bytes=3333, latency_ms=7.5, transfer_id='tx-3')
os._exit(42)  # abrupt termination: no atexit, no flush_transfers()
"""
            proc = subprocess.run([sys.executable, '-c', crash_code], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 42)
            # Main JSON ledger was NOT rewritten on every small transfer (zero extra fsync),
            # yet the sidecar WAL captured all 3 completed transfers!
            raw_before = json.loads(lp.read_text(encoding='utf-8'))
            self.assertEqual(int(raw_before['domains']['binance_fapi_weight'].get('transfers', 0)), 0)
            wal_path = lp.with_name(lp.name + '.transfers.jsonl')
            self.assertTrue(wal_path.exists())

            # Append a simulated partial/corrupt trailing line from mid-write crash
            with wal_path.open('a', encoding='utf-8') as fh:
                fh.write('{"id":"partial-corrupt')

            # Reopening replays WAL idempotently
            led2 = acq.SharedLedger(lp, run_id='f08-crash', max_attempts=100)
            s1 = led2.summary()
            self.assertEqual(s1['transfers_total'], 3)
            self.assertEqual(s1['bytes_rx_total'], 6666)
            self.assertAlmostEqual(s1['latency_ms_total'], 19.0, places=3)

            # Replaying already-applied transfer_ids (simulating crash before WAL unlink) causes zero double-counting
            with wal_path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps({'id': 'tx-1', 'd': 'binance_fapi_weight', 'b': 1111, 'l': 5.0, 't': 1}) + '\n')
                fh.write(json.dumps({'id': 'tx-2', 'd': 'binance_fapi_weight', 'b': 2222, 'l': 6.5, 't': 2}) + '\n')
            led2.record_transfer('binance_fapi_weight', response_bytes=1111, latency_ms=5.0, transfer_id='tx-1')
            s2 = led2.summary()
            self.assertEqual(s2['transfers_total'], 3)
            self.assertEqual(s2['bytes_rx_total'], 6666)

            led3 = acq.SharedLedger(lp, run_id='f08-crash', max_attempts=100)
            s3 = led3.summary()
            self.assertEqual(s3['transfers_total'], 3)
            self.assertEqual(s3['bytes_rx_total'], 6666)

    def test_f08_daily_ledger_preserves_distinct_transfers_and_transport_scopes(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'bw.sqlite'
            led = se.DailyBandwidthLedger(db)
            now = int(time.time() * 1000)
            # Three distinct fundingInfo transfers within the same bucket
            for i in range(3):
                led.record_bytes(
                    'native', 146_033, bytes_tx=120, run_id='r1', ts_ms=now + i,
                    transport='rest', dedup_key=f'funding_info:tx-{i}', note='c05_funding_info',
                )
            # Idempotent replay of tx-1 with partial/unmeasured metadata preserves measured bytes & transport
            led.record_bytes(
                'native', None, run_id=None, ts_ms=now + 1,
                bytes_basis='unmeasured', transport=None, dedup_key='funding_info:tx-1', note=None,
            )
            # Distinct WS transfer
            led.record_bytes(
                'native', 5000, bytes_tx=50, run_id='r1', ts_ms=now + 10,
                transport='ws', dedup_key='ws:tx-1', note='c05_ws_payload',
            )
            summ = led.rolling_summary(now_ms=now + 1000)
            self.assertEqual(summ['native_rx_bytes'], 3 * 146_033 + 5000)
            self.assertEqual(summ['native_tx_bytes'], 3 * 120 + 50)
            bt = summ['by_source_transport']
            self.assertEqual(bt['native:rest']['events'], 3)
            self.assertEqual(bt['native:rest']['rx_bytes'], 3 * 146_033)
            self.assertEqual(bt['native:ws']['events'], 1)
            self.assertEqual(bt['native:ws']['rx_bytes'], 5000)
            self.assertNotIn('native:unknown', bt)


# ---------------------------------------------------------------------------
# RC5-F04: Production wiring in c05_worker.py
# ---------------------------------------------------------------------------
class TestRC5F04WorkerCacheWiring(unittest.TestCase):
    def test_f04_cli_args_parsed_and_run_once_warms_from_cache_before_rest(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            mc_path = Path(td) / 'custom_market_cache.sqlite'
            fi_path = Path(td) / 'custom_funding_info.json'
            mc_path.write_bytes(b'')  # placeholder for arg propagation check

            # Verify CLI args propagation through _build_worker_from_args
            parser_args = [
                'run', '--db', str(db),
                '--market-cache', str(mc_path),
                '--funding-info-cache', str(fi_path),
            ]
            # Parse directly by invoking main with mocked run_continuous
            with mock.patch.object(cw.C05WorkerLoop, 'run_continuous', return_value={'ok': True}):
                with mock.patch.object(cw, '_build_worker_from_args', wraps=cw._build_worker_from_args) as spy_build:
                    rc = cw.main(parser_args)
                    self.assertEqual(rc, 0)
                    ns = spy_build.call_args[0][0]
                    self.assertEqual(ns.market_cache, str(mc_path))
                    self.assertEqual(ns.funding_info_cache, str(fi_path))

            # Verify run_once calls read_compatible_history BEFORE poll_native_klines and skips redundant REST fetch
            now = (int(time.time() * 1000) // 3_600_000) * 3_600_000 + 10_000
            rt = cr.C05Runtime(str(db), market_cache_path=str(mc_path), funding_info_cache_path=str(fi_path))
            _seed_armed_plan(rt.store, now)
            rt.hub.native_client = mock.MagicMock()
            w = cw.C05WorkerLoop(rt, enable_public_network=True, agent_id='agent-w23-test')
            try:
                call_order = []

                def fake_read_cache(sym, lane, *, max_end_ms=None, limit=500):
                    call_order.append(('cache', sym, lane, limit))
                    step = 3_600_000
                    last_ct = (now // step) * step - 1
                    for i in range(limit):
                        ct = last_ct - (limit - 1 - i) * step
                        ot = ct - step + 1
                        rt.hub.ingest_bar(
                            sym, lane,
                            open_time_ms=ot, close_time_ms=ct,
                            o=100.0, h=101.0, l=99.0, c=100.5, v=10.0, qv=1000.0,
                            closed=True, available_ms=ct,
                        )
                    return {'status': 'ok', 'bar_count': limit, 'ingested_count': limit}

                def fake_poll_klines(syms, *, lane='1m', limit=500, now_ms=None):
                    call_order.append(('rest', tuple(syms), lane, limit))
                    return {'updated': list(syms)}

                with (
                    mock.patch.object(rt.hub, 'read_compatible_history', side_effect=fake_read_cache),
                    mock.patch.object(rt.hub, 'poll_native_klines', side_effect=fake_poll_klines),
                    mock.patch.object(rt.hub, 'poll_native_ticks', return_value={'updated': []}),
                ):
                    res = w.run_once(now_ms=now)
                    cw_info = res['acquisition']['cache_warmup']
                    self.assertEqual(cw_info['attempted'], 1)
                    self.assertEqual(cw_info['ingested'], 5)
                    self.assertTrue(any(c[0] == 'cache' for c in call_order))
                    # All 5 required closed bars satisfied by cache up to latest closed -> ZERO REST kline fetches!
                    self.assertEqual([c for c in call_order if c[0] == 'rest'], [])
            finally:
                w.close()

    def test_f04_cache_miss_throttled_per_symbol_lane(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / 'c05.sqlite3'
            mc_path = Path(td) / 'missing_bars.sqlite'
            now = int(time.time() * 1000)
            rt = cr.C05Runtime(str(db), market_cache_path=str(mc_path))
            _seed_armed_plan(rt.store, now)
            w = cw.C05WorkerLoop(rt, enable_public_network=False, agent_id='agent-w23-test')
            try:
                calls = []
                def fake_miss(sym, lane, *, max_end_ms=None, limit=500):
                    calls.append((sym, lane))
                    return {'status': 'empty', 'bar_count': 0}

                with mock.patch.object(rt.hub, 'read_compatible_history', side_effect=fake_miss):
                    r1 = w.run_once(now_ms=now)
                    r2 = w.run_once(now_ms=now + 1_000)  # 1s later -> throttled!
                    r3 = w.run_once(now_ms=now + 31_000)  # 31s later -> allowed retry
                self.assertEqual(len(calls), 2)
                self.assertEqual(r1['acquisition']['cache_warmup']['attempted'], 1)
                self.assertEqual(r2['acquisition']['cache_warmup']['attempted'], 0)
                self.assertEqual(r3['acquisition']['cache_warmup']['attempted'], 1)
            finally:
                w.close()


if __name__ == '__main__':
    unittest.main()
