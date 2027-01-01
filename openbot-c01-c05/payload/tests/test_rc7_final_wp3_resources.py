"""RC7 Final WP3 (D18) — Comprehensive Shared Resource Management Test Suite.

Covers all local traffic producers under the unified atomic SQLite reservation
ledger (`bandwidth_ledger.sqlite3::budget_reservations` + `bandwidth_events` +
`collector_v4.sqlite3::bandwidth_journal`), with zero network I/O:
  1. Simultaneous multi-producer contention (Research REST + C05 REST + C05 WS + Collector writer)
  2. 119 MB + 20 MB burst rejection
  3. Exact soft (120 MB) vs hard (135 MB) transitions & 15 MB critical protection reserve survival
  4. Research REST (`c03_acquisition.py`) reservation + reconciliation (success, HTTP 500 error body,
     transport failure, auto-discovery, and unit-test backward compatibility)
  5. C05 REST (`c05_worker.py`) unified reservation without double-counting with `on_transfer_recorded`
  6. C05 WebSocket (`BinanceBookTickerWS`) bounded admission, periodic incremental reconciliation,
     flush across restart, bounded backoff without retry storms, controlled degrade/disconnect of
     normal streams while preserving open-position protective streams
  7. Restart persistence of spent bytes & restrictive checkpoints
  8. Stale/missing Collector accounting revoking normal admission (`unknown`, never free capacity)
     while preserving dedicated critical protection reserve
  9. Reservation leak/crash TTL expiry reclamation
 10. Bounded in-flight concurrency & failure-byte limits
 11. Rolling 24h boundary rollover -> recovery without retry storm
 12. Zero double-counting between Rust Collector `bandwidth_journal` and Python `bandwidth_ledger`
 13. <=30-day retention enforcement across all ledger tables
 14. Separate accounting for app payload, protocol overhead, failed traffic, provider/LLM telemetry,
     and OS wire bytes (`sample_os_wire_bytes` / `os_wire_delta` / unavailable fallback)
 15. Compound failure scenario combining stale collector + leaked reservation + HTTP error body +
     WS degrade + open-position protection + worker restart
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c03_acquisition as acq
import c05_runtime as rt_mod
import c05_worker as worker_mod
import comp01_core as core
import shared_evidence as se
from test_rc7_s1_wp1_simulation import _make_wld_short_plan, _seed_open_position


NOW_BASE = 1_798_550_000_000


def _create_collector_db(path: Path, *, now_ms: int, bw_rows=(), manifest_updated_ms=None) -> Path:
    """Create a realistic minimal `collector_v4.sqlite3` matching Rust `collector-plugin` schema."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS manifests (
                shard INTEGER PRIMARY KEY, boot_id TEXT NOT NULL, universe_sha256 TEXT NOT NULL,
                metadata_epoch INTEGER NOT NULL, updated_ms INTEGER NOT NULL, body_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bandwidth_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms INTEGER NOT NULL,
                shard INTEGER NOT NULL,
                endpoint TEXT NOT NULL,
                tx_bytes INTEGER NOT NULL,
                rx_bytes INTEGER NOT NULL,
                succeeded INTEGER NOT NULL,
                http_status INTEGER,
                note TEXT
            );
            INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', '4');
            INSERT OR REPLACE INTO meta(key, value) VALUES('generation', '1');
            """
        )
        m_ts = now_ms if manifest_updated_ms is None else manifest_updated_ms
        if m_ts is not None:
            for sh in (0, 1):
                conn.execute(
                    "INSERT OR REPLACE INTO manifests VALUES(?, ?, ?, 1, ?, ?)",
                    (sh, f"0000000001a2a128dcf600000374dd6{sh}", "a" * 64, m_ts, json.dumps({"phase": "running"})),
                )
        for ts, sh, ep, tx, rx, ok, code, note in bw_rows:
            conn.execute(
                "INSERT INTO bandwidth_journal(ts_ms, shard, endpoint, tx_bytes, rx_bytes, succeeded, http_status, note) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (ts, sh, ep, tx, rx, 1 if ok else 0, code, note),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def _make_mock_requests(status=200, body=b'{"bidPrice":"100.0","askPrice":"100.1","time":1798550000000}', raise_exc=None):
    class FakeRequestException(Exception):
        pass

    class FakeReq:
        def __init__(self, method, url, params=None, headers=None):
            self.method = method
            self.path_url = url
            self.headers = dict(headers or {})
            self.body = None

    class _RawStream:
        def __init__(self, payload: bytes):
            self._bio = io.BytesIO(payload)

        def read(self, amt=-1, decode_content=False):
            return self._bio.read(amt)

    class FakeResp:
        def __init__(self, req):
            self.status_code = status
            self.headers = {'X-MBX-USED-WEIGHT-1M': '2', 'Content-Encoding': 'identity'}
            self.request = req
            self.raw = _RawStream(body)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_content(self, n):
            yield body

    class FakeSess:
        trust_env = True
        send_count = 0

        def prepare_request(self, req):
            return req

        def send(self, req, **kw):
            FakeSess.send_count += 1
            if raise_exc is not None:
                raise FakeRequestException(raise_exc)
            return FakeResp(req)

        def get(self, url, **kw):
            FakeSess.send_count += 1
            if raise_exc is not None:
                raise FakeRequestException(raise_exc)
            return FakeResp(FakeReq('GET', url))

        def close(self):
            pass

    return SimpleNamespace(
        Session=FakeSess,
        Request=FakeReq,
        exceptions=SimpleNamespace(RequestException=FakeRequestException),
    ), FakeSess


def test_119mb_plus_20mb_burst_and_soft_hard_critical_transitions(tmp_path):
    now = NOW_BASE
    col_db = _create_collector_db(
        tmp_path / 'collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 60_000, 0, '/v4/pull', 1_000_000, 108_000_000, True, 200, None)],
    )
    ledger = se.DailyBandwidthLedger(tmp_path / 'bandwidth_ledger.sqlite3', collector_v4_path=col_db)
    # Add 10 MB of native traffic -> combined 119 MB!
    ledger.record_bytes('native', 9_500_000, bytes_tx=500_000, ts_ms=now - 30_000, transport='rest', component='research_rest')

    snap0 = ledger.budget_snapshot(now_ms=now)
    assert snap0['measured_app_payload_bytes_24h'] == 119_000_000
    assert snap0['application_checkpoint_state'] == 'below_soft_checkpoint'
    assert snap0['remaining_normal_bytes'] == 1_000_000
    assert snap0['remaining_critical_bytes'] == 16_000_000

    # 119 MB + 20 MB burst MUST be rejected for BOTH normal AND critical (139 MB > 135 MB hard)!
    with pytest.raises(se.BudgetRestrictedError, match='application_budget_restricted:soft_exceeded'):
        ledger.reserve_budget('research_rest', 20_000_000, priority='normal', now_ms=now)
    with pytest.raises(se.BudgetRestrictedError, match='application_budget_restricted:hard_exceeded'):
        ledger.reserve_budget('c05_rest', 20_000_000, priority='critical', now_ms=now)

    # Exact soft boundary (119 MB + 1 MB = 120 MB) is admitted for normal!
    r_edge = ledger.reserve_budget('research_rest', 1_000_000, priority='normal', now_ms=now)
    ledger.reconcile_reservation(r_edge['reservation_id'], bytes_rx=900_000, bytes_tx=100_000, now_ms=now + 100)

    # Now at exact 120 MB -> ANY normal request is rejected, while critical protection (15 MB reserve) SURVIVES!
    snap_soft = ledger.budget_snapshot(now_ms=now + 200)
    assert snap_soft['application_checkpoint_state'] == 'soft_exceeded'
    with pytest.raises(se.BudgetRestrictedError, match='soft_exceeded'):
        ledger.reserve_budget('research_rest', 1_024, priority='normal', now_ms=now + 200)

    r_crit = ledger.reserve_budget('c05_rest', 10_000_000, priority='critical', now_ms=now + 300)
    ledger.reconcile_reservation(r_crit['reservation_id'], bytes_rx=9_900_000, bytes_tx=100_000, now_ms=now + 400)

    # At 130 MB -> 5 MB critical fits (exact 135 MB hard), 6 MB critical rejected!
    with pytest.raises(se.BudgetRestrictedError, match='hard_exceeded'):
        ledger.reserve_budget('c05_rest', 6_000_000, priority='critical', now_ms=now + 500)
    r_hard = ledger.reserve_budget('c05_rest', 5_000_000, priority='critical', now_ms=now + 500)
    ledger.reconcile_reservation(r_hard['reservation_id'], bytes_rx=5_000_000, bytes_tx=0, now_ms=now + 600)

    snap_hard = ledger.budget_snapshot(now_ms=now + 700)
    assert snap_hard['application_checkpoint_state'] == 'hard_exceeded'
    with pytest.raises(se.BudgetRestrictedError, match='hard_exceeded'):
        ledger.reserve_budget('c05_rest', 1_024, priority='critical', now_ms=now + 700)


def test_simultaneous_multi_producer_contention_all_four_producers(tmp_path):
    """Research REST + C05 REST + C05 WS + simulated Rust Collector writer contend concurrently."""
    now = NOW_BASE
    col_db = _create_collector_db(
        tmp_path / 'collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 5_000, 0, '/v4/pull', 0, 110_000_000, True, 200, None)],
    )
    ledger_path = tmp_path / 'bandwidth_ledger.sqlite3'
    se.DailyBandwidthLedger(ledger_path, collector_v4_path=col_db)

    # 110 MB used -> 10 MB normal headroom remaining.
    # Launch 4 concurrent producers each requesting 4 MB normal (= 16 MB total demand -> max 2 can win!).
    producers = ['research_rest', 'c05_rest', 'c05_ws', 'collector']
    barrier = threading.Barrier(len(producers))

    def _contend(prod: str):
        led = se.DailyBandwidthLedger(ledger_path, collector_v4_path=col_db)
        barrier.wait(timeout=5.0)
        try:
            res = led.reserve_budget(prod, 4_000_000, priority='normal', now_ms=now)
            return ('admitted', prod, res['reservation_id'])
        except se.BudgetRestrictedError:
            return ('rejected', prod, None)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_contend, producers))

    admitted = [r for r in results if r[0] == 'admitted']
    rejected = [r for r in results if r[0] == 'rejected']
    assert len(admitted) == 2, f'Expected exactly 2 winners (8 MB <= 10 MB headroom), got {results}'
    assert len(rejected) == 2

    # Projected total across all active reservations must never exceed 120 MB soft!
    snap = se.DailyBandwidthLedger(ledger_path, collector_v4_path=col_db).budget_snapshot(now_ms=now)
    assert snap['projected_app_bytes_24h'] == 118_000_000
    assert snap['active_inflight_count'] == 2


def test_no_double_counting_between_rust_bandwidth_journal_and_python_ledger(tmp_path):
    """Collector writes to bandwidth_journal AND reconciles budget_reservations(recorded_in_events=1)."""
    now = NOW_BASE
    col_db = _create_collector_db(
        tmp_path / 'collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 60_000, 0, '/v4/pull', 500_000, 9_500_000, True, 200, None)],
    )
    ledger = se.DailyBandwidthLedger(tmp_path / 'bandwidth_ledger.sqlite3', collector_v4_path=col_db)

    # Simulate Rust Collector reserving 2 MB, writing 1.5 MB to bandwidth_journal, and reconciling.
    col_res = ledger.reserve_budget('collector', 2_000_000, priority='normal', now_ms=now)
    snap_inflight = ledger.budget_snapshot(now_ms=now + 100)
    assert snap_inflight['projected_app_bytes_24h'] == 12_000_000  # 10 MB journal + 2 MB active

    conn = sqlite3.connect(str(col_db))
    conn.execute(
        "INSERT INTO bandwidth_journal(ts_ms, shard, endpoint, tx_bytes, rx_bytes, succeeded, http_status, note) "
        "VALUES(?, 1, '/v4/pull', 200000, 1300000, 1, 200, NULL)",
        (now + 200,),
    )
    conn.commit()
    conn.close()
    ledger.reconcile_reservation(
        col_res['reservation_id'], bytes_rx=1_300_000, bytes_tx=200_000,
        now_ms=now + 200, already_recorded_in_events=True, record_event=False,
    )

    # Exact total must be 10 MB + 1.5 MB = 11.5 MB (NEVER 13.0 MB double-counted!).
    snap_after = ledger.budget_snapshot(now_ms=now + 300)
    assert snap_after['collector_bytes_24h'] == 11_500_000
    assert snap_after['native_local_bytes_24h'] == 0
    assert snap_after['measured_app_payload_bytes_24h'] == 11_500_000
    assert snap_after['active_reserved_bytes'] == 0


def test_research_rest_wired_to_shared_ledger_success_http_error_and_backcompat(tmp_path):
    now = NOW_BASE
    col_db = _create_collector_db(
        tmp_path / 'collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 10_000, 0, '/v4/pull', 0, 50_000_000, True, 200, None)],
    )
    bw_path = tmp_path / 'state' / 'bandwidth_ledger.sqlite3'
    ledger = se.DailyBandwidthLedger(bw_path, collector_v4_path=col_db)

    # 1. Explicit shared ledger wiring on Research REST client (success + failed HTTP 500 error body)
    cli = acq.public_client(
        max_attempts=10,
        weight_cap=100,
        ledger_path=tmp_path / 'state' / 'research_ledger.json',
        run_id='res-wp3',
        shared_bandwidth_ledger=ledger,
        collector_v4_path=col_db,
        budget_producer='research_rest',
    )
    fake_req_ok, fake_sess_ok = _make_mock_requests(status=200, body=b'{"serverTime":1798550000000}')
    cli.transport.requests = fake_req_ok
    cli.transport.shared_clock_ms = lambda: now
    res = cli.get('/fapi/v1/time', {})
    assert res['serverTime'] == 1798550000000
    assert fake_sess_ok.send_count == 1

    # Verify reconciled & recorded once in bandwidth_events
    snap1 = ledger.budget_snapshot(now_ms=now + 100)
    assert snap1['active_reserved_bytes'] == 0
    assert snap1['native_local_bytes_24h'] > 20
    assert snap1['protocol_overhead_bytes_24h'] > 0

    # HTTP 500 with error body: failed traffic MUST be reconciled and counted in failed_bytes_24h!
    err_body = b'{"code":-1000,"msg":"internal error payload"}'
    fake_req_err, _ = _make_mock_requests(status=500, body=err_body)
    cli.transport.requests = fake_req_err
    if hasattr(cli.transport.local, 'session'):
        delattr(cli.transport.local, 'session')
    with pytest.raises(core.HttpStatusError):
        cli.get('/fapi/v1/time', {})
    snap2 = ledger.budget_snapshot(now_ms=now + 200)
    assert snap2['failed_bytes_24h'] >= len(err_body)
    assert snap2['active_reserved_bytes'] == 0

    # Now push combined usage to 119.9 MB -> Research REST normal request MUST be rejected BEFORE send!
    ledger.record_bytes('native', 69_900_000, bytes_tx=0, ts_ms=now + 250, transport='rest')
    cli.transport.shared_clock_ms = lambda: now + 300
    fake_req_block, fake_sess_block = _make_mock_requests(status=200, body=b'{"serverTime":1}')
    cli.transport.requests = fake_req_block
    if hasattr(cli.transport.local, 'session'):
        delattr(cli.transport.local, 'session')
    with pytest.raises(se.BudgetRestrictedError, match='application_budget_restricted'):
        cli.get('/fapi/v1/time', {})
    assert fake_sess_block.send_count == 0, 'Budget-denied request must NEVER hit the network!'

    # 2. Auto-discovery when sibling bandwidth_ledger.sqlite3 exists vs backward compatibility when absent
    cli_auto = acq.public_client(10, 100, ledger_path=tmp_path / 'state' / 'auto_ledger.json', run_id='auto')
    assert cli_auto.transport.shared_bandwidth_ledger is not None
    cli_isolated = acq.public_client(10, 100, ledger_path=tmp_path / 'a' / 'b' / 'c' / 'unit_ledger.json', run_id='iso')
    assert cli_isolated.transport.shared_bandwidth_ledger is None


def test_c05_rest_unified_reservation_zero_double_count_and_restart_persistence(tmp_path):
    now = NOW_BASE
    col_db = _create_collector_db(
        tmp_path / 'collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 5_000, 0, '/v4/pull', 0, 100_000_000, True, 200, None)],
    )
    c05_dir = tmp_path / 'c05'
    c05_dir.mkdir(parents=True)
    state_ledger = se.DailyBandwidthLedger(tmp_path / 'state' / 'bandwidth_ledger.sqlite3')
    state_ledger.record_bytes('native', 100, bytes_tx=50, ts_ms=now - 1_000, transport='rest', component='research_rest')
    bw_path = c05_dir / 'bandwidth_ledger.sqlite3'
    cli = acq.public_client(100, 600, ledger_path=c05_dir / 'native.json', run_id='c05-t', auto_discover_shared_ledger=False)
    rt = rt_mod.C05Runtime(c05_dir / 'c05.sqlite', collector_v4_path=col_db, native_client=cli, bandwidth_ledger_path=bw_path)
    worker = worker_mod.C05WorkerLoop(rt, enable_public_network=True, enable_ws=False)
    try:
        assert cli.transport.shared_bandwidth_ledger is rt.hub.bandwidth_ledger
        assert cli.transport.shared_budget_producer == 'c05_rest'
        assert cli.transport.shared_record_event_on_reconcile is False  # hub hook records bandwidth_events once!

        body = b'{"symbol":"BTCUSDT","bidPrice":"50000.0","askPrice":"50001.0","time":1798550000000}'
        fake_req, _ = _make_mock_requests(status=200, body=body)
        cli.transport.requests = fake_req
        cli.transport.shared_clock_ms = lambda: now
        # Refresh checkpoint so hub gate admits normal
        worker._refresh_application_checkpoint(now)
        res = rt.hub._native_get('/fapi/v1/ticker/bookTicker', {'symbol': 'BTCUSDT'}, priority='normal', ts_ms=now)
        assert res['symbol'] == 'BTCUSDT'

        # Verify exact single-counting (1 row in bandwidth_events, 1 reconciled row with recorded_in_events=1)
        conn = sqlite3.connect(str(bw_path))
        ev_cnt, ev_rx, ev_tx = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes_rx),0), COALESCE(SUM(bytes_tx),0) FROM bandwidth_events WHERE component='c05_rest'"
        ).fetchone()
        res_st, res_flag = conn.execute(
            "SELECT status, recorded_in_events FROM budget_reservations WHERE producer='c05_rest'"
        ).fetchone()
        conn.close()
        assert ev_cnt == 1 and ev_rx == len(body) and ev_tx > 0
        assert (res_st, res_flag) == ('reconciled', 1)

        snap_before_restart = rt.hub.bandwidth_ledger.budget_snapshot(now_ms=now + 100)
        assert snap_before_restart['native_local_bytes_24h'] == ev_rx + ev_tx
    finally:
        worker.close()

    # Restart persistence: fresh ledger & worker instance sees exact spent bytes & persists restrictive checkpoint!
    rt2 = rt_mod.C05Runtime(c05_dir / 'c05.sqlite', collector_v4_path=col_db, bandwidth_ledger_path=bw_path)
    snap_after_restart = rt2.hub.bandwidth_ledger.budget_snapshot(now_ms=now + 200, collector_v4_path=col_db)
    assert snap_after_restart['native_local_bytes_24h'] == snap_before_restart['native_local_bytes_24h']
    assert snap_after_restart['collector_bytes_24h'] == 100_000_000


def test_c05_ws_bounded_admission_reconciliation_degrade_and_critical_protection(tmp_path):
    """C05 WS reserves bounded slices, reconciles RX+TX, sheds normal at soft, preserves open positions, pauses cleanly at hard."""
    now = NOW_BASE
    col_db = _create_collector_db(
        tmp_path / 'collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 5_000, 0, '/v4/pull', 0, 118_000_000, True, 200, None)],
    )
    bw_path = tmp_path / 'bandwidth_ledger.sqlite3'
    rt = rt_mod.C05Runtime(tmp_path / 'c05.sqlite', collector_v4_path=col_db, bandwidth_ledger_path=bw_path)

    open_syms = ['WLDUSDT']
    clock = {'ms': now}
    ws = worker_mod.BinanceBookTickerWS(
        rt.hub,
        lambda: ['WLDUSDT', 'DOGEUSDT', 'SOLUSDT'],
        open_position_symbols_fn=lambda: open_syms,
        budget_ledger=rt.hub.bandwidth_ledger,
        collector_v4_path=col_db,
        require_collector=True,
        ws_slice_bytes=512 * 1024,
        ws_reconcile_bytes_threshold=4 * 1024,
        ws_reconcile_interval_s=10.0,
        ws_budget_retry_delay_s=30.0,
        clock_ms_fn=lambda: clock['ms'],
    )

    # 1. At 118 MB (< 120 MB soft): bounded normal admission succeeds for all desired streams!
    desired = ('dogeusdt@bookTicker', 'solusdt@bookTicker', 'wldusdt@bookTicker')
    adm1 = ws.admit_ws_streams('public', desired, now_ms=now)
    assert adm1['admitted'] is True
    assert adm1['degraded'] is False
    assert adm1['streams'] == desired

    # Process WS frames + control TX and trigger periodic incremental reconciliation!
    frame = json.dumps({
        'stream': 'wldusdt@bookTicker',
        'data': {'s': 'WLDUSDT', 'b': '1.00', 'a': '1.01', 'E': now},
    })
    for i in range(60):
        ws.process_frame(frame, avail_ms=now + i * 10)
    ws.register_pending_control({'method': 'SUBSCRIBE', 'params': ['wldusdt@bookTicker'], 'id': 1}, channel='public', sent_ms=now + 700)
    rec1 = ws.reconcile_ws_budget('public', now_ms=now + 1000, desired_streams=desired)
    assert rec1 is not None and rec1['action'] == 'continue'
    assert rec1['rx_bytes'] >= 60 * len(frame.encode('utf-8'))
    assert rec1['tx_bytes'] > 0
    assert ws.ws_reconciliations == 1

    # Verify WS bytes persisted cleanly across restart (no double-counting!)
    reopened = se.DailyBandwidthLedger(bw_path, collector_v4_path=col_db)
    snap_ws = reopened.budget_snapshot(now_ms=now + 1100)
    assert snap_ws['native_local_bytes_24h'] == rec1['rx_bytes'] + rec1['tx_bytes']

    # 2. Push usage over 120 MB soft (to 121 MB) -> WS reconciles & DEGRADES: sheds normal streams,
    #    PRESERVES open-position protective stream (`wldusdt@bookTicker`)!
    reopened.record_bytes('native', 3_000_000, bytes_tx=0, ts_ms=now + 1500, transport='rest', component='research_rest')
    rec2 = ws.reconcile_ws_budget('public', now_ms=now + 2000, force=True, desired_streams=desired)
    assert rec2['action'] == 'degrade'
    assert rec2['admission']['streams'] == ('wldusdt@bookTicker',)
    assert set(rec2['admission']['shed_streams']) == {'dogeusdt@bookTicker', 'solusdt@bookTicker'}
    h_deg = ws.ws_health(now_ms=now + 2100)
    assert h_deg['budget_degraded'] is True
    assert h_deg['budget_paused'] is False
    assert h_deg['protective_streams_preserved'] == ['wldusdt@bookTicker']

    # 3. Push usage to 135 MB hard -> WS pauses cleanly with bounded backoff (NO retry storm!)
    reopened.record_bytes('native', 14_000_000, bytes_tx=0, ts_ms=now + 2500, transport='rest', component='c05_rest')
    rec3 = ws.reconcile_ws_budget('public', now_ms=now + 3000, force=True, desired_streams=desired)
    assert rec3['action'] == 'disconnect'
    assert rec3['admission']['paused'] is True
    b1 = rec3['admission']['backoff_s']
    assert b1 >= 30.0
    adm_again = ws.admit_ws_streams('public', desired, now_ms=now + 3500)
    assert adm_again['admitted'] is False
    assert adm_again['backoff_s'] >= b1  # bounded exponential backoff, never tight spin!

    # 4. Rolling 24h rollover -> usage expires -> WS recovers cleanly!
    later = now + se.DAY_MS + 10_000
    _create_collector_db(col_db, now_ms=later, bw_rows=[(later - 1_000, 0, '/v4/status', 200, 1_000, True, 200, None)])
    adm_rec = ws.admit_ws_streams('public', desired, now_ms=later)
    assert adm_rec['admitted'] is True
    assert adm_rec['degraded'] is False
    assert adm_rec['streams'] == desired


def test_stale_or_missing_collector_revokes_normal_preserves_critical_and_reclaims_leaks(tmp_path):
    now = NOW_BASE
    missing_col = tmp_path / 'missing_collector_v4.sqlite3'
    ledger = se.DailyBandwidthLedger(tmp_path / 'bandwidth_ledger.sqlite3', collector_v4_path=missing_col)

    # Missing collector -> normal MUST fail closed (`unknown`), NEVER free capacity!
    with pytest.raises(se.BudgetRestrictedError, match='unknown'):
        ledger.reserve_budget('research_rest', 64 * 1024, priority='normal', now_ms=now)

    # Critical protection MUST still survive up to core_reserve_bytes (15 MB)!
    crit_ok = ledger.reserve_budget('c05_rest', 1_000_000, priority='critical', now_ms=now)
    assert crit_ok['checkpoint_state'] == 'unknown'
    ledger.reconcile_reservation(crit_ok['reservation_id'], bytes_rx=500_000, bytes_tx=100_000, now_ms=now + 100)

    # Stale collector (last activity 10 minutes old > 3 min stale limit) -> normal STILL fails closed!
    stale_col = _create_collector_db(
        tmp_path / 'stale_collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 600_000, 0, '/v4/status', 100, 1000, True, 200, None)],
        manifest_updated_ms=now - 600_000,
    )
    with pytest.raises(se.BudgetRestrictedError, match='unknown'):
        ledger.reserve_budget('research_rest', 64 * 1024, priority='normal', now_ms=now, collector_v4_path=stale_col)

    # Leak/crash reclamation + rolling 24h boundary rollover + <=30-day retention!
    fresh_col = _create_collector_db(
        tmp_path / 'fresh_collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 5_000, 0, '/v4/status', 200, 800, True, 200, None)],
    )
    led2 = se.DailyBandwidthLedger(tmp_path / 'leak_ledger.sqlite3', collector_v4_path=fresh_col, max_inflight=3, max_inflight_per_producer=2)
    leaked = led2.reserve_budget('research_rest', 119_500_000, priority='normal', now_ms=now, ttl_ms=10_000)
    assert leaked['reserved_bytes'] == 119_500_000
    # Before TTL expiry: another 1 MB normal request is blocked.
    with pytest.raises(se.BudgetRestrictedError):
        led2.reserve_budget('c05_rest', 1_000_000, priority='normal', now_ms=now + 5_000)
    # After TTL expiry: leaked reservation is reclaimed automatically!
    after_ttl = led2.reserve_budget('c05_rest', 1_000_000, priority='normal', now_ms=now + 15_000)
    assert after_ttl['reclaimed_expired_count'] == 1
    led2.reconcile_reservation(after_ttl['reservation_id'], release_only=True, now_ms=now + 15_100)

    # Bounded in-flight concurrency guard (max_inflight_per_producer=2)
    r1 = led2.reserve_budget('research_rest', 100_000, priority='normal', now_ms=now + 16_000)
    r2 = led2.reserve_budget('research_rest', 100_000, priority='normal', now_ms=now + 16_000)
    with pytest.raises(se.BudgetRestrictedError, match='producer_inflight_limit'):
        led2.reserve_budget('research_rest', 100_000, priority='normal', now_ms=now + 16_000)
    led2.reconcile_reservation(r1['reservation_id'], release_only=True, now_ms=now + 16_100)
    led2.reconcile_reservation(r2['reservation_id'], release_only=True, now_ms=now + 16_100)

    # <=30-day retention enforcement
    with pytest.raises(ValueError, match='retention_days'):
        led2.prune_retention(now_ms=now, retention_days=31)
    old_ts = now - 31 * se.DAY_MS
    led2.record_bytes('native', 12_345, bytes_tx=100, ts_ms=old_ts, transport='rest')
    led2.record_llm_call('c05', 'test', prompt_tokens=10, completion_tokens=5, estimated_usd=0.001, ts_ms=old_ts)
    pruned = led2.prune_retention(now_ms=now, retention_days=30)
    assert pruned['bandwidth_events_deleted'] >= 1
    assert pruned['llm_telemetry_deleted'] >= 1


def test_separate_accounting_for_llm_failed_overhead_and_os_wire_bytes(tmp_path):
    now = NOW_BASE
    col_db = _create_collector_db(
        tmp_path / 'collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 1_000, 0, '/v4/pull', 500, 4500, True, 200, None)],
    )
    ledger = se.DailyBandwidthLedger(tmp_path / 'bandwidth_ledger.sqlite3', collector_v4_path=col_db)
    r_ok = ledger.reserve_budget('research_rest', 100_000, priority='normal', now_ms=now)
    ledger.reconcile_reservation(
        r_ok['reservation_id'], bytes_rx=2000, bytes_tx=300, failed=False, protocol_overhead_bytes=250, now_ms=now + 50,
    )
    r_fail = ledger.reserve_budget('c05_rest', 100_000, priority='normal', now_ms=now + 60)
    ledger.reconcile_reservation(
        r_fail['reservation_id'], bytes_rx=500, bytes_tx=200, failed=True, protocol_overhead_bytes=180,
        http_status=503, error_kind='http_503', now_ms=now + 100,
    )
    ledger.record_llm_call(
        'c05', 'tier3_consult', model='test-model', prompt_tokens=1200, completion_tokens=300,
        estimated_usd=0.015, output_bytes=900, input_bytes=4000, usage_basis='measured_host', ts_ms=now + 120,
    )

    # Sample OS wire bytes cleanly (measured on host, or unavailable fallback when counters absent)
    w_sample = se.sample_os_wire_bytes(now_ms=now + 150)
    assert w_sample['status'] in ('measured', 'unavailable')
    assert w_sample['wire_compliance_established_by_app_payload'] is False

    w_delta = se.os_wire_delta(
        {'status': 'measured', 'ts_ms': now, 'rx_bytes': 1000, 'tx_bytes': 500},
        {'status': 'measured', 'ts_ms': now + 1000, 'rx_bytes': 2500, 'tx_bytes': 900},
    )
    assert w_delta['status'] == 'measured' and w_delta['total_bytes'] == 1900
    assert se.os_wire_delta({'status': 'unavailable'}, w_sample)['status'] == 'unavailable'

    # Even when OS counter fails/unavailable, helper returns explicit 'unavailable' without raising
    with patch.dict(sys.modules, {'psutil': None}), patch.object(Path, 'is_file', return_value=False):
        unavail = se.sample_os_wire_bytes(now_ms=now + 200)
        assert unavail['status'] == 'unavailable'
        assert unavail['total_bytes'] is None
        assert unavail['wire_compliance_established_by_app_payload'] is False

    snap = ledger.budget_snapshot(now_ms=now + 200, os_wire_sample=w_delta)
    assert snap['collector_bytes_24h'] == 5000
    assert snap['native_local_bytes_24h'] == 3000  # 2300 ok + 700 failed
    assert snap['failed_bytes_24h'] == 700
    assert snap['protocol_overhead_bytes_24h'] == 430
    assert snap['provider_llm_telemetry']['calls'] == 1
    assert snap['provider_llm_telemetry']['prompt_tokens_total'] == 1200
    assert snap['provider_llm_telemetry']['separate_from_app_payload'] is True
    assert snap['os_wire_bytes']['status'] == 'measured'
    assert snap['wire_cap_compliance_proven_by_app_payload'] is False

    # Unified summary also keeps all categories distinct and never claims wire cap compliance from app bytes!
    v4_sum = {'window_ms': se.DAY_MS, 'checked_ms': now + 200, 'rx_bytes': 4500, 'tx_bytes': 500, 'failed_bytes': 0}
    uni = se.unified_resource_summary(ledger_paths=[ledger.path], v4_summary=v4_sum, now_ms=now + 200)
    assert uni['failed_bytes_24h'] == 700
    assert uni['protocol_overhead_bytes_24h'] == 430
    assert uni['os_wire_bytes']['status'] == 'unavailable'
    assert uni['wire_cap_compliance_proven_by_app_payload'] is False


def test_compound_failure_stale_collector_leak_ws_degrade_and_open_position_survival(tmp_path):
    """Compound failure: collector goes stale + leaked reservation + normal blocked + open position survives + restart."""
    now = NOW_BASE
    col_db = _create_collector_db(
        tmp_path / 'collector_v4.sqlite3',
        now_ms=now,
        bw_rows=[(now - 5_000, 0, '/v4/pull', 0, 115_000_000, True, 200, None)],
    )
    c05_dir = tmp_path / 'c05'
    c05_dir.mkdir(parents=True)
    state_ledger = se.DailyBandwidthLedger(tmp_path / 'state' / 'bandwidth_ledger.sqlite3')
    state_ledger.record_bytes('native', 100, bytes_tx=50, ts_ms=now - 1_000, transport='rest', component='research_rest')
    bw_path = c05_dir / 'bandwidth_ledger.sqlite3'
    rt = rt_mod.C05Runtime(c05_dir / 'c05.sqlite', collector_v4_path=col_db, bandwidth_ledger_path=bw_path)
    plan = _make_wld_short_plan(created_ms=now - 120_000)
    pos = _seed_open_position(rt, plan, 1.00, 1000.0, now - 60_000)
    assert pos['symbol'] == 'WLDUSDT'

    # Leak a 4.5 MB reservation from a crashed Research REST worker
    rt.hub.bandwidth_ledger.reserve_budget('research_rest', 4_500_000, priority='normal', now_ms=now, ttl_ms=5_000)

    # Collector becomes stale (move clock +400s): normal WS & Research REST blocked, WLDUSDT protective WS SURVIVES!
    t_stale = now + 400_000
    ws = worker_mod.BinanceBookTickerWS(
        rt.hub,
        lambda: ['WLDUSDT', 'BTCUSDT'],
        open_position_symbols_fn=lambda: [p['symbol'] for p in rt.store.list_positions(status='OPEN')],
        budget_ledger=rt.hub.bandwidth_ledger,
        collector_v4_path=col_db,
        require_collector=True,
        ws_slice_bytes=256 * 1024,
        clock_ms_fn=lambda: t_stale,
    )
    adm = ws.admit_ws_streams('public', ('btcusdt@bookTicker', 'wldusdt@bookTicker'), now_ms=t_stale)
    assert adm['admitted'] is True
    assert adm['degraded'] is True
    assert adm['streams'] == ('wldusdt@bookTicker',)
    assert adm['shed_streams'] == ('btcusdt@bookTicker',)

    # Reconcile & verify leaked reservation was reclaimed and open position stays protected across restart
    ws.reconcile_ws_budget('public', now_ms=t_stale + 100, force=True, release_if_idle=True)
    rt2 = rt_mod.C05Runtime(c05_dir / 'c05.sqlite', collector_v4_path=col_db, bandwidth_ledger_path=bw_path)
    assert rt2.store.get_open_position(plan['plan_id']) is not None
    conn = sqlite3.connect(str(bw_path))
    expired_cnt = conn.execute("SELECT COUNT(*) FROM budget_reservations WHERE status='expired'").fetchone()[0]
    conn.close()
    assert expired_cnt == 1

def test_collector_budget_coherent_snapshot_keeps_concurrent_receipt_bytes(tmp_path, monkeypatch):
    now = NOW_BASE
    path = _create_collector_db(tmp_path / 'collector.sqlite3', now_ms=now)
    # Simulate a committed writer between the caller's budget timestamp and reader snapshot.
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE receipts (ingest_ms INTEGER NOT NULL)')
        conn.execute('INSERT INTO receipts VALUES (?)', (now + 1,))
        conn.executemany(
            'INSERT INTO bandwidth_journal(ts_ms,shard,endpoint,tx_bytes,rx_bytes,succeeded) '
            'VALUES (?,0,\'/v4/pull\',?,?,?)',
            [(now - se.DAY_MS - 1, 0, 9000, True), (now - se.DAY_MS, 1, 2, True),
             (now, 10, 20, True), (now + 1, 100, 200, False)],
        )
    monkeypatch.setattr(se.time, 'time_ns', lambda: (now + 1) * 1_000_000)

    result = se.DailyBandwidthLedger._read_collector_24h(path, now_ms=now)

    assert result['ok']
    assert result['latest_activity_ms'] == now + 1
    assert (result['tx_bytes'], result['rx_bytes'], result['failed_bytes']) == (111, 222, 300)


@pytest.mark.parametrize('writer_ms,read_ms', [(5_000, 5_000), (1, -1), (1, 0)])
def test_collector_budget_stays_unknown_with_unverified_future_clock(tmp_path, monkeypatch, writer_ms, read_ms):
    now = NOW_BASE
    path = _create_collector_db(
        tmp_path / 'collector.sqlite3', now_ms=now, manifest_updated_ms=now - 1,
        bw_rows=[(now + writer_ms, 0, '/v4/pull', 0, 200, True, 200, None)],
    )
    monkeypatch.setattr(se.time, 'time_ns', lambda: (now + read_ms) * 1_000_000)
    result = se.DailyBandwidthLedger._read_collector_24h(path, now_ms=now)
    assert not result['ok']
    assert result['reason'] == 'collector_future_ingestion_clock'


def test_collector_transfer_reconciled_before_shared_lock_cannot_disappear(tmp_path, monkeypatch):
    now = NOW_BASE
    collector = _create_collector_db(tmp_path / 'collector.sqlite3', now_ms=now)
    ledger = se.DailyBandwidthLedger(tmp_path / 'shared.sqlite3', collector_v4_path=collector)
    old = ledger.reserve_budget('collector', 119_000_000, now_ms=now - 1, require_collector=False)
    original_open = ledger._open

    def transfer_then_open():
        monkeypatch.setattr(ledger, '_open', original_open)
        with sqlite3.connect(collector) as conn:
            conn.execute(
                "INSERT INTO bandwidth_journal(ts_ms,shard,endpoint,tx_bytes,rx_bytes,succeeded) "
                "VALUES (?,0,'/v4/pull',0,119000000,1)", (now,),
            )
        ledger.reconcile_reservation(old['reservation_id'], bytes_rx=119_000_000,
                                     bytes_tx=0, now_ms=now, record_event=False)
        return original_open()

    monkeypatch.setattr(ledger, '_open', transfer_then_open)
    # Do not trigger the injected writer while flushing unrelated buffer state.
    monkeypatch.setattr(ledger, 'flush_buffered', lambda **_: None)
    with pytest.raises(se.BudgetRestrictedError) as error:
        ledger.reserve_budget('c05_rest', 2_000_000, now_ms=now)
    assert error.value.reason == 'soft_budget_exceeded'
