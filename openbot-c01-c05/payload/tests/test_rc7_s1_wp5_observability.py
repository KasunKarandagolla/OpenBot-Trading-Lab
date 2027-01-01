"""RC7 Session 1 — WP5 Comprehensive Diagnostic Instrumentation & Export tests.

Covers:
- WP5.1: Concurrency-safe span interval merging (overlapping spans never double-count wall time)
  and explicit labeling of uninstrumented external/host gaps as `unattributed_external_wait_or_host_turn_ms`.
- WP5.2: Honest token/cost accounting (provider usage file recorded separately from budget estimates
  and serialized byte proxies; unavailable host usage stays None).
- WP5.4: C03 MCP tool call trace mirroring into `c03_tool_trace.jsonl`; C01-C03 `research_diagnostics.json`
  and C04 `c04_diagnostics_summary.json` generation with honest handle-utilization caveats.
- WP5.5: Single-command redacted diagnostic export (`export_diagnostic_bundle` + `c05_worker.py export-diagnostics`),
  CAS deduplication, omissions manifest under tight size cap preserving failures, fail-closed secret scan,
  SHA-256 MANIFEST.json, and zipfile CRC verification.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c03_acquisition as acq
import c03_mcp
import c05_runtime as rt_mod
import c05_worker as worker_mod
import diagnostic_export as diag_exp
import diagnostic_spans as spans_mod
import shared_evidence as se


class TestWP5Observability(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_wp5_1_span_interval_merging_and_unattributed_host_wait(self):
        sp_path = self.td / 'spans.jsonl'
        rec = spans_mod.SpanRecorder(sp_path, run_id='run-s1', component='c03')
        # Two overlapping concurrent spans [1000..1500] and [1200..1800] -> merged = 800ms (NOT 1100ms!)
        rec.record('batch_measure', started_ms=1000, ended_ms=1500, elapsed_ms=500.0, stage='local_compute')
        rec.record('batch_measure', started_ms=1200, ended_ms=1800, elapsed_ms=600.0, stage='local_compute')
        # Disjoint later span [3000..3400] -> +400ms => merged total = 1200ms
        rec.record('render_report', started_ms=3000, ended_ms=3400, elapsed_ms=400.0, stage='publication')

        # Total wall time = 5000ms -> unattributed external/host wait = 5000 - 1200 = 3800ms!
        summ = spans_mod.summarize_spans(sp_path, total_wall_ms=5000)
        self.assertEqual(summ['span_count'], 3)
        self.assertEqual(summ['merged_instrumented_wall_ms'], 1200)
        self.assertAlmostEqual(summ['sum_task_elapsed_ms'], 1500.0, places=3)
        self.assertEqual(summ['unattributed_external_wait_or_host_turn_ms'], 3800)
        bm = summ['by_component_phase']['c03:batch_measure']
        self.assertEqual(bm['merged_wall_ms'], 800)
        self.assertAlmostEqual(bm['sum_task_elapsed_ms'], 1100.0, places=3)
        self.assertGreater(bm['concurrency_factor'], 1.3)

    def test_wp5_2_honest_provider_usage_file_vs_unavailable_host(self):
        t0 = 1_798_400_000_000
        bw_p = self.td / 'bw.sqlite3'
        rt = rt_mod.C05Runtime(self.td / 'c05.sqlite3', bandwidth_ledger_path=bw_p)
        w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)

        # Call 1: No provider usage supplied -> tokens stay None, usage_source='unavailable_from_openbot_host'
        led = se.DailyBandwidthLedger(bw_p)
        led.record_llm_call(
            'c05_tier3', 'reassess', request_id='req-1', input_bytes=2400, output_bytes=180,
            usage_basis='estimated_unmeasured_host', usage_source='unavailable_from_openbot_host',
            budget_est_tokens=2000, budget_est_usd=0.02, dedup_key='llm:req-1:e1', ts_ms=t0,
        )
        # Duplicate retry with same dedup_key must be ignored!
        led.record_llm_call(
            'c05_tier3', 'reassess', request_id='req-1', input_bytes=2400, output_bytes=180,
            usage_basis='estimated_unmeasured_host', usage_source='unavailable_from_openbot_host',
            budget_est_tokens=2000, budget_est_usd=0.02, dedup_key='llm:req-1:e1', ts_ms=t0 + 500,
        )
        u1 = se.unified_resource_summary(ledger_paths=[bw_p], now_ms=t0 + 1000)
        self.assertEqual(u1['llm_telemetry']['calls'], 1)
        self.assertIsNone(u1['llm_telemetry']['prompt_tokens_total'])
        self.assertEqual(u1['llm_telemetry']['serialized_input_bytes_proxy'], 2400)

        # Call 2: Explicit provider usage supplied -> measured tokens & cached/reasoning tokens recorded!
        led.record_llm_call(
            'c05_tier3', 'reassess', request_id='req-2',
            prompt_tokens=1200, completion_tokens=150, cached_tokens=800, reasoning_tokens=60,
            estimated_usd=0.0042, input_bytes=3100, output_bytes=220,
            usage_basis='measured_host', usage_source='measured_host_usage_file',
            dedup_key='llm:req-2:e1', ts_ms=t0 + 2000,
        )
        u2 = se.unified_resource_summary(ledger_paths=[bw_p], now_ms=t0 + 3000)
        self.assertEqual(u2['llm_telemetry']['calls'], 2)
        self.assertEqual(u2['llm_telemetry']['measured_host_calls'], 1)
        self.assertEqual(u2['llm_telemetry']['prompt_tokens_total'], 1200)
        self.assertEqual(u2['llm_telemetry']['cached_tokens_total'], 800)
        self.assertEqual(u2['llm_telemetry']['reasoning_tokens_total'], 60)

    def test_wp5_4_c03_mcp_mirrors_tool_calls_to_trace_jsonl(self):
        out_dir = self.td / 'c03_out'
        out_dir.mkdir()

        class _FakeResearch:
            def __init__(self):
                self.out = out_dir
                self.run_id = 'run-mcp-trace'
                self.cfg = {'run_id': 'run-mcp-trace', 'output_dir': str(out_dir)}

            def refresh_overlay(self):
                pass

            def capabilities(self):
                return {'ok': True, 'run_id': self.run_id}

        res = c03_mcp.dispatch(_FakeResearch(), {'method': 'tools/call', 'params': {'name': 'capabilities', 'arguments': {}}})
        self.assertFalse(res.get('isError'))
        trace_p = out_dir / 'c03_tool_trace.jsonl'
        self.assertTrue(trace_p.is_file(), 'MCP dispatch must mirror tool calls into c03_tool_trace.jsonl')
        rows = [json.loads(ln) for ln in trace_p.read_text(encoding='utf-8').splitlines() if ln.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['tool'], 'capabilities')
        self.assertEqual(rows[0]['via'], 'mcp')

    def test_wp5_5_diagnostic_export_redacts_secrets_dedups_cas_enforces_size_and_verifies_crc(self):
        t0 = 1_798_400_000_000
        db_p = self.td / 'c05.sqlite3'
        bw_p = self.td / 'bandwidth_ledger.sqlite3'
        logs_d = self.td / 'logs'
        logs_d.mkdir()
        secret_tok = 'SUPER_SECRET_TOKEN_XYZ_987654'
        # Create a log containing a secret AND an ERROR line + bulky info lines
        log_lines = [
            json.dumps({'level': 'INFO', 'event': 'boot', 'authorization': f'Bearer {secret_tok}', 'note': f'token={secret_tok}'}),
            json.dumps({'level': 'ERROR', 'event': 'critical_failure', 'detail': 'preserved_error_marker'}),
        ] + [json.dumps({'level': 'INFO', 'event': 'heartbeat', 'pad': 'x' * 400}) for _ in range(300)]
        (logs_d / 'c05_worker.log').write_text('\n'.join(log_lines) + '\n', encoding='utf-8')
        # Also create a sensitive file that must be excluded completely
        (logs_d / 'webhook.secret').write_text(secret_tok, encoding='utf-8')

        rt = rt_mod.C05Runtime(db_p, bandwidth_ledger_path=bw_p)
        # Seed a failed consultation request with duplicate large packet (to verify CAS dedup & failure preservation!)
        big_pkt = {'plan_id': 'p1', 'blob': 'y' * 2000, 'api_key': secret_tok}
        r1 = rt.store.enqueue_host_request(kind='tier2_shock', bundle_id='b-fail-1', packet=big_pkt, priority='P0', ts_ms=t0)['request']
        cl = rt.store.claim_host_request(r1['request_id'], claimant='jackal', ts_ms=t0 + 100)
        self.assertIsNotNone(cl)
        rt.store.complete_host_request(
            r1['request_id'], response={'action': 'continue'}, status='rejected',
            apply_outcome='rejected', error='data_freshness_failed',
            freshness_diagnostics={'ok': False, 'failures': [{'component': 'tick', 'reason': 'stale_market_age'}]},
            expected_claim_epoch=cl['claim_epoch'], ts_ms=t0 + 200,
        )
        # Export with normal budget
        zip_p = self.td / 'diag_bundle.zip'
        res = diag_exp.export_diagnostic_bundle(
            zip_p, c05_db=db_p, c05_log_dir=logs_d, redact_literals=[secret_tok], max_bytes=200_000,
        )
        self.assertTrue(res['exported'])
        self.assertTrue(res['secret_scan_passed'])
        self.assertTrue(res['crc_verified'])
        self.assertLessEqual(res['zip_bytes'], 200_000)

        with zipfile.ZipFile(zip_p, 'r') as zf:
            names = set(zf.namelist())
            self.assertIn('MANIFEST.json', names)
            self.assertIn('summary.json', names)
            self.assertIn('omissions_manifest.json', names)
            self.assertIn('consultations/failures.json', names)
            self.assertNotIn('logs/webhook.secret', names)
            # Zero secret leakage across EVERY file inside the zip!
            for nm in names:
                raw_txt = zf.read(nm).decode('utf-8', errors='replace')
                self.assertNotIn(secret_tok, raw_txt, f'Secret leaked in {nm}!')
            # Verify MANIFEST SHA-256 integrity
            man = json.loads(zf.read('MANIFEST.json').decode('utf-8'))
            for rel, meta in man['files'].items():
                import hashlib
                self.assertEqual(hashlib.sha256(zf.read(rel)).hexdigest(), meta['sha256'])
            # Verify failure preserved
            fails = json.loads(zf.read('consultations/failures.json').decode('utf-8'))
            self.assertEqual(len(fails), 1)
            self.assertEqual(fails[0]['error'], 'data_freshness_failed')

        # Test tight budget (70 KB) -> trims bulky log while keeping failures & recording omission!
        zip_tight = self.td / 'diag_tight.zip'
        res_tight = diag_exp.export_diagnostic_bundle(
            zip_tight, c05_db=db_p, c05_log_dir=logs_d, redact_literals=[secret_tok], max_bytes=70_000,
        )
        self.assertLessEqual(res_tight['zip_bytes'], 70_000)
        with zipfile.ZipFile(zip_tight, 'r') as zf:
            om = json.loads(zf.read('omissions_manifest.json').decode('utf-8'))
            self.assertTrue(len(om['omissions']) >= 1)
            self.assertIn('consultations/failures.json', zf.namelist())


    def test_dev12_export_masks_private_locations_inside_structured_worker_lines(self):
        import diagnostic_export

        event = {'event': 'compile_queued', 'created_ms': 1234, 'request_id': 'hreq-fixture', 'nested': {
            'db_path': r'C:\Users\Fixture Person\private.sqlite',
            'serialized': json.dumps({'root': r'D:\Workspace\private-copy'}),
            'url': 'https://example.invalid/v1/webhooks/opaque-route',
            'endpoint': '/fapi/v1/depth',
        }}
        out = diagnostic_export._redact_text_bytes(json.dumps(event) + '\n', ())
        result = json.loads(out)
        self.assertEqual(result['created_ms'], 1234)
        self.assertEqual(result['request_id'], 'hreq-fixture')
        self.assertEqual(result['nested']['endpoint'], '/fapi/v1/depth')
        for private in (b'Fixture Person', b'private-copy', b'opaque-route'):
            self.assertNotIn(private, out)

    def test_wp5_5_export_does_not_modify_ledger_or_overwrite_existing_output(self):
        ledger_path = self.td / 'native.json'
        ledger = acq.SharedLedger(ledger_path, run_id='test-run', clock=lambda: 1700000000)
        ledger.lock_path.unlink(missing_ok=True)
        wal_path = ledger.transfers_wal_path
        wal_path.write_text(
            json.dumps({'id': 'pending-transfer', 'd': 'binance_fapi_weight', 'b': 23, 'tx': 11, 'l': 5}) + '\n',
            encoding='utf-8',
        )
        before = {p.name: p.read_bytes() for p in self.td.iterdir() if p.is_file()}
        output = self.td / 'export.zip'
        diag_exp.export_diagnostic_bundle(output, c05_ledger_path=ledger_path)
        after = {p.name: p.read_bytes() for p in self.td.iterdir() if p.is_file() and p != output}
        self.assertEqual(after, before)
        with zipfile.ZipFile(output) as zf:
            summary = json.loads(zf.read('summary.json'))
            self.assertEqual(summary['release_version'], '1.4.0-rc7-dev14-c2.2-p03-hf2')
            self.assertIsNotNone(summary['release_manifest_sha256'])
            self.assertEqual(summary['native_ledger_read_only']['sidecar_transfers_included'], 1)
        original_export = output.read_bytes()
        with self.assertRaises(FileExistsError):
            diag_exp.export_diagnostic_bundle(output, c05_ledger_path=ledger_path)
        self.assertEqual(output.read_bytes(), original_export)
        with self.assertRaises(FileExistsError):
            diag_exp.export_diagnostic_bundle(ledger_path, c05_ledger_path=ledger_path)
        self.assertEqual(ledger_path.read_bytes(), before[ledger_path.name])

    def test_wp5_2_unified_usage_distinguishes_missing_subfields_and_legacy_estimate(self):
        ledger_path = self.td / 'usage.sqlite3'
        ledger = se.DailyBandwidthLedger(ledger_path)
        ts = 1_798_400_000_000
        ledger.record_llm_call('c05', 'legacy', estimated_usd=0.02, ts_ms=ts)
        ledger.record_llm_call(
            'c05', 'provider', prompt_tokens=300, usage_basis='measured_host',
            usage_source='measured_host_usage_file', ts_ms=ts + 1,
        )
        usage = se.unified_resource_summary(ledger_paths=[ledger_path], now_ms=ts + 2)['llm_telemetry']
        self.assertEqual(usage['measured_host_calls'], 1)
        self.assertEqual(usage['prompt_tokens_total'], 300)
        self.assertIsNone(usage['cached_tokens_total'])
        self.assertIsNone(usage['completion_tokens_total'])
        self.assertIsNone(usage['measured_usd_total'])
        self.assertEqual(usage['legacy_unverified_usd_total'], 0.02)


if __name__ == '__main__':
    unittest.main()
