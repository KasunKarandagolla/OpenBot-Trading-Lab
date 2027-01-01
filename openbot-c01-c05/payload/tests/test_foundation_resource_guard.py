"""Bounded mobile accounting and observation decisions. All inputs are offline."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

from c05_state_store import C05StateStore
from qualification_resources import assess_observation
from shared_evidence import DAY_MS, DailyBandwidthLedger, unified_resource_summary


NOW = 1_800_000_000_000
MIN = 60_000


def assess(events, **settings):
    def measured(start, end):
        return sum(size for ts, size in events if start <= ts <= end)

    params = dict(
        now_ms=NOW, start_ms=NOW - 12 * MIN, end_ms=NOW + 170 * MIN,
        rolling_summary={'measured_payload_bytes': measured(NOW - DAY_MS, NOW), 'unmeasured_sources': ['llm_bytes']},
        measure_payload=measured, accounting_usable=True, open_positions=0, work_in_flight=False,
    )
    params.update(settings)
    return assess_observation(**params)


def test_rolloff_and_unattributed_interface_bytes_do_not_force_early_pause():
    events = [(NOW - DAY_MS + 2 * MIN, 20_000_000), (NOW - 100 * MIN, 108_000_000),
              (NOW - 9 * MIN, 500_000), (NOW - 2 * MIN, 500_000)]
    result = assess(events, interface_run_bytes=9_000_000)
    assert result['action'] == 'continue_observation'
    assert result['prior_payload_still_in_rolling_24h_bytes'] == 128_000_000
    assert result['observation_measured_payload_bytes'] == 1_000_000
    assert result['advisory_whole_host_interface_run_bytes'] == 9_000_000
    assert result['checkpoint_projected_rolling_payload_bytes'] == 110_000_000
    assert 'llm_bytes' in result['excluded_or_uncertain']


def test_burst_degraded_and_exhausted_assessments_keep_protection():
    events = [(NOW - 100 * MIN, 130_000_000), (NOW - MIN, 3_000_000)]
    assert assess(events)['reason'] == 'checkpoint_payload_forecast_reaches_reserve'
    assert assess(events, open_positions=1)['action'] == 'preserve_protection_and_in_flight'
    assert assess(events, accounting_usable=False, work_in_flight=True)['action'] == 'preserve_protection_and_in_flight'
    assert assess(events, accounting_usable=False)['reason'] == 'accounting_unavailable'
    assert assess(events, metered_rolling_24h_bytes=150_000_000)['reason'] == 'metered_mobile_link_exhausted'
    assert assess([(NOW - 100 * MIN, 150_000_000)])['reason'] == 'measured_payload_at_mobile_limit'
    assert assess([(NOW - 100 * MIN, 135_000_000)])['reason'] == 'unmeasured_traffic_reserve_reached'
    assert assess(events, start_ms=NOW - 2 * MIN)['forecast_sample_ms'] is None
    assert assess(events, end_ms=NOW)['reason'] == 'observation_elapsed'


def test_unified_bytes_count_both_directions_with_no_cross_scope_delta(tmp_path):
    first = DailyBandwidthLedger(tmp_path / 'first.sqlite3')
    second = DailyBandwidthLedger(tmp_path / 'second.sqlite3')
    first.record_bytes('native', 100, bytes_tx=25, dedup_key='durable-transfer', ts_ms=NOW, transport='rest')
    second.record_bytes('native', 100, bytes_tx=25, dedup_key='durable-transfer', ts_ms=NOW, transport='rest')
    for _ in range(2):
        second.record_bytes('native', 5, bytes_tx=2, ts_ms=NOW, transport='rest')
    second.record_bytes('collector_v4', 2000, ts_ms=NOW, transport='rest')
    second.record_bytes('llm', 1000, ts_ms=NOW, bytes_basis='estimated')
    result = unified_resource_summary(
        ledger_paths=(first.path, second.path), now_ms=NOW,
        native_json_summary={'bytes_rx_total': 5},
        v4_summary={'rx_bytes': 1000, 'tx_bytes': 50, 'window_ms': DAY_MS},
    )
    assert result['collector_v4_rx_bytes'] == 1000
    assert result['collector_v4_tx_bytes'] == 50
    assert result['native_rx_bytes'] == 110
    assert result['native_tx_bytes'] == 29
    assert result['total_measured_bytes'] == 1189
    assert result['native_reconciliation']['status'] == 'not_comparable_scope'
    assert result['native_reconciliation']['delta_sqlite_minus_json_bytes'] is None
    assert result['llm_bytes'] is None


def test_guard_cli_uses_staged_inputs_and_publishes_historical_gaps(tmp_path):
    timestamp = int(time.time() * 1000)
    c05 = tmp_path / 'c05' / 'c05.sqlite3'
    store = C05StateStore(c05)
    gaps = {'gap:1': {'status': 'closed_unverified', 'unresolved_by_symbol': {'AAVEUSDT': [[1, 2]]}}}
    store.set_meta('historical_recovery_gaps', gaps)
    c05_ledger = DailyBandwidthLedger(c05.parent / 'bandwidth_ledger.sqlite3')
    research_ledger = DailyBandwidthLedger(tmp_path / 'state' / 'bandwidth_ledger.sqlite3')
    c05_ledger.record_bytes('native', 500, bytes_tx=100, ts_ms=timestamp - 30_000)
    research_ledger.record_bytes('native', 1000, bytes_tx=50, ts_ms=timestamp - 20 * MIN)
    v4 = tmp_path / 'collector_v4.sqlite3'
    with sqlite3.connect(v4) as conn:
        conn.execute('CREATE TABLE bandwidth_journal (ts_ms INTEGER, tx_bytes INTEGER, rx_bytes INTEGER, succeeded INTEGER)')
        conn.executemany('INSERT INTO bandwidth_journal VALUES (?, ?, ?, 1)', [
            (timestamp - 2 * MIN, 15, 300), (timestamp + MIN, 10000, 10000),
        ])

    def file_digests():
        return {file: hashlib.sha256(file.read_bytes()).hexdigest() for file in tmp_path.rglob('*') if file.is_file()}

    command = [sys.executable, str(RUNTIME / 'c05_worker.py'), 'resource-guard',
               '--db', str(c05), '--collector-v4', str(v4),
               '--observation-start-ms', str(timestamp - 7 * MIN),
               '--observation-end-ms', str(timestamp + 30 * MIN)]
    before = file_digests()
    response = subprocess.run(command, capture_output=True, check=True, env={**os.environ, 'PYTHONUTF8': '1'})
    assert file_digests() == before
    payload = json.loads(response.stdout)
    assert payload['historical_recovery_gaps'] == gaps
    guard = payload['qualification_resource_guard']
    assert guard['rolling_24h_measured_payload_bytes'] == 1965
    assert guard['observation_measured_payload_bytes'] == 915
    assert guard['action'] == 'continue_observation'
    assert payload['execution_authorized'] is False
