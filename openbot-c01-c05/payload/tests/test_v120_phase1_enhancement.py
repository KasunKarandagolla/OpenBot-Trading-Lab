"""Targeted positive and negative regression tests for Phase 1 Final C01-C03 Enhancement (1.2.0-rc1 / runtime 1.3.0)."""
import concurrent.futures
import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
sys.path.insert(0, str(RUNTIME))

import basis_specialist as bs
import c01_digest
import c01_routine_v2
import c03_acquisition as acq
import c03_mcp
import c03_retained as retained
import c03_worker
import chart_renderer as cr
import comp01_core as core
import handover as ho
import intelligence_state as ist
import profile_segments as ps
import visual_worker as vw
from c03_evidence import ResultStore, prepare_manifest, write_json, write_live_receipt
from c03_research import Research

STEP_15M = core.IV_MS['15m']
STEP_1H = core.IV_MS['1h']
STEP_4H = core.IV_MS['4h']
DAY_MS = 86_400_000


def _make_bars(start_ms, step_ms, count, base_price=100.0, drift=0.0):
    rows = []
    p = base_price
    for i in range(count):
        t = start_ms + i * step_ms
        o = p
        c = max(1.0, p + drift)
        h = max(o, c) * 1.01
        l = min(o, c) * 0.99
        v = 100.0 + (i % 7) * 5.0
        qv = v * c
        tb = v * 0.55
        tq = qv * 0.55
        rows.append({'t': t, 'ct': t + step_ms - 1, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v, 'qv': qv, 'tb': tb, 'tq': tq})
        p = c
    return rows


def _make_research_fixture(td, *, run_id='research-20261217T100000Z-a1b2c3d4', with_snapshots=True):
    root = Path(td)
    runs_root = root / 'runs'
    run_dir = runs_root / run_id
    ev_dir = run_dir / 'c01_evidence'
    kl_dir = ev_dir / 'klines'
    raw_dir = ev_dir / 'raw'
    owner_dir = run_dir / 'owner'
    out_dir = run_dir / 'research' / 'c03_out'
    for d in (kl_dir, raw_dir, owner_dir, out_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Align bars to a clean UTC cutoff
    t0 = 1797379200000  # 2026-12-16 00:00:00 UTC
    syms = ['BTCUSDT', 'ETHUSDT']
    cutoff_ms = t0 + 60 * STEP_1H - 1
    for idx, sym in enumerate(syms):
        b4 = _make_bars(t0 - 160 * STEP_4H, STEP_4H, 175, base_price=45000.0 if idx == 0 else 1400.0, drift=-20.0 if idx == 0 else -1.0)
        b1 = _make_bars(t0, STEP_1H, 60, base_price=45000.0 if idx == 0 else 1400.0, drift=5.0 if idx == 0 else 0.5)
        b15 = _make_bars(cutoff_ms + 1 - 120 * STEP_15M, STEP_15M, 120, base_price=45000.0 if idx == 0 else 1400.0)
        core.save_klines_csv(str(kl_dir / f'klines_{sym}_4h.csv'), core.closed_bars(b4, cutoff_ms), cutoff_ms=cutoff_ms)
        core.save_klines_csv(str(kl_dir / f'klines_{sym}_1h.csv'), core.closed_bars(b1, cutoff_ms), cutoff_ms=cutoff_ms)
        core.save_klines_csv(str(kl_dir / f'klines_{sym}_15m.csv'), core.closed_bars(b15, cutoff_ms), cutoff_ms=cutoff_ms)

    man_path = owner_dir / 'manifest.json'
    meta = {'BTCUSDT': {'onboardDate': 1569398400000}, 'ETHUSDT': {'onboardDate': 1574812800000}}
    man = prepare_manifest(kl_dir, syms, cutoff_ms, man_path, mode='live_closed', available_ms=cutoff_ms + 1000, metadata=meta, run_id=run_id)
    if with_snapshots:
        t24 = [
            {'symbol': 'BTCUSDT', 'lastPrice': '45100.5', 'priceChangePercent': '1.25', 'quoteVolume': '500000000.0', 'volume': '11000.0', 'closeTime': cutoff_ms},
            # ETHUSDT has explicit 0.0 priceChangePercent and intentionally OMITTED count (tests absent vs zero!)
            {'symbol': 'ETHUSDT', 'lastPrice': '1405.0', 'priceChangePercent': '0.0', 'quoteVolume': '200000000.0', 'volume': '142000.0', 'closeTime': cutoff_ms},
        ]
        t24_p = raw_dir / 'ticker24h.json'
        write_json(t24_p, t24)
        man['snapshot_entries'] = {
            'ticker24h': {'file': str(t24_p.resolve()), 'sha256': hashlib.sha256(t24_p.read_bytes()).hexdigest(), 'available_ms': cutoff_ms, 'kind': 'ticker24h'},
        }
        man['c01_archive'] = {'scope_kind': 'universe', 'cohort_symbols': ['BTCUSDT']}
        write_json(man_path, man)

    rec_path = owner_dir / 'acquisition_receipt.json'
    write_live_receipt(rec_path, run_id, cutoff_ms, cutoff_ms - 5000, cutoff_ms + 1000, man_path, man)
    ledger_path = owner_dir / 'acquisition_ledger.json'
    cfg = {
        'run_id': run_id,
        'manifest': str(man_path),
        'acquisition_receipt': str(rec_path),
        'output_dir': str(out_dir),
        'native_enabled': False,
        'basis_enabled': False,
        'acquisition_ledger': str(ledger_path),
        'specialist_segments_db': str(root / 'state' / 'specialist_segments.sqlite'),
    }
    return runs_root, run_dir, cfg, cutoff_ms


class WS02AutoEvidenceAndPromotionTests(unittest.TestCase):
    def test_auto_staging_transitive_promotion_and_dead_handle_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            runs_root, run_dir, cfg, cutoff_ms = _make_research_fixture(td)
            r = Research(cfg)
            try:
                # 1. Create two real handles via actual tool paths + one joined handle + one dead exploratory handle
                m1 = r.batch_measure('1h', [{'op': 'returns_at', 'as': 'ret6', 'args': {'n': 6}}])
                m2 = r.batch_measure('1h', [{'op': 'vwap', 'as': 'vw32', 'args': {'method': 'quote_base', 'last_n': 32}}])
                joined = r.join_results([m1['handle'], m2['handle']])
                dead_explore = r.batch_measure('4h', [{'op': 'atr_pct', 'as': 'atr14', 'args': {'n': 14}}])

                # Staging registry automatically recorded all 4 handles with real SHA-256 and dependencies
                staging_p = r.root / 'evidence_staging_registry.json'
                self.assertTrue(staging_p.is_file())
                staged = ist.load_staging_registry(staging_p)
                for h in (m1['handle'], m2['handle'], joined['handle'], dead_explore['handle']):
                    self.assertIn(h, staged['entries'])
                    self.assertTrue(staged['entries'][h]['auto_registered'])
                self.assertEqual(set(staged['entries'][joined['handle']]['dependencies']), {m1['handle'], m2['handle']})

                # Idempotent manual recovery call preserves lineage without corruption
                rec_out = r.register_evidence_handle(m2['handle'])
                self.assertEqual(rec_out['entry']['sha256'], staged['entries'][m2['handle']]['sha256'])

                # 2. Candidate state references ONLY joined['handle'] (and zero manual evidence_registry entries!)
                cand_state = {
                    'schema': ist.STATE_SCHEMA,
                    'revision': 1,
                    'run_id': r.run_id,
                    'publication_status': 'published',
                    'scope_executed': 'complete',
                    'timestamps': {
                        'anchor_cutoff_ms': cutoff_ms, 'last_complete_cutoff_ms': cutoff_ms,
                        'latest_live_observation_ms': cutoff_ms, 'decision_ms': cutoff_ms + 10, 'published_ms': cutoff_ms + 20,
                    },
                    'evidence_registry': {},
                    'benchmark_state': {'claims': [], 'decision_boundaries': [], 'active_rivals': []},
                    'external_clock': [],
                    'hypotheses': [{
                        'id': 'hyp_btc_1h', 'symbol': 'BTCUSDT', 'state': 'developing',
                        'supporting_handles': [joined['handle']], 'dependent_claim_ids': [], 'transition_history': [],
                    }],
                    'continuation_recommendation': {'recommended_next_scope': 'partial', 'reason': 'ok', 'monitoring_disclaimer': 'Invocation-driven; no monitoring.'},
                }

                # Stage 2 promotion: joined + transitive (m1, m2) promoted; dead_explore EXCLUDED!
                promoted, summary = ist.resolve_and_promote_evidence(
                    cand_state,
                    staging_registry=ist.load_staging_registry(staging_p),
                    runs_root=runs_root,
                    current_run_id=r.run_id,
                )
                self.assertIn(joined['handle'], promoted['evidence_registry'])
                self.assertIn(m1['handle'], promoted['evidence_registry'])
                self.assertIn(m2['handle'], promoted['evidence_registry'])
                self.assertNotIn(dead_explore['handle'], promoted['evidence_registry'])
                self.assertEqual(summary['excluded_exploratory_count'], 1)
                self.assertTrue(ist.validate_intelligence_state(promoted, runs_root=runs_root, require_disk_verification=True))

                # Publish rev 1 atomically, then verify revision conflict leaves rev 1 untouched
                st_path = Path(td) / 'state' / 'intelligence_state.json'
                pub1 = ist.publish_intelligence_state(st_path, promoted, expected_revision=0, runs_root=runs_root)
                self.assertEqual(pub1['revision'], 1)
                with self.assertRaises(ist.RevisionConflictError):
                    ist.publish_intelligence_state(st_path, promoted, expected_revision=0, runs_root=runs_root)

                # Negative: tampered SHA-256 in staging registry fails closed!
                bad_staged = copy.deepcopy(ist.load_staging_registry(staging_p))
                bad_staged['entries'][m1['handle']]['sha256'] = '0' * 64
                with self.assertRaisesRegex(ist.StateValidationError, 'SHA-256 mismatch'):
                    ist.resolve_and_promote_evidence(cand_state, staging_registry=bad_staged, runs_root=runs_root, current_run_id=r.run_id)

                # Negative: unresolved required handle fails closed!
                bad_cand = copy.deepcopy(cand_state)
                bad_cand['hypotheses'][0]['supporting_handles'] = ['f' * 32]
                with self.assertRaisesRegex(ist.StateValidationError, 'unresolved required evidence handle'):
                    ist.resolve_and_promote_evidence(bad_cand, staging_registry=staged, runs_root=runs_root, current_run_id=r.run_id)

                # Targeted update preserves unrelated hypothesis byte-for-byte & prior handles & last_complete_cutoff_ms
                eth_h = r.batch_measure('1h', [{'op': 'returns_at', 'as': 'r6', 'args': {'n': 6}}], symbols=['ETHUSDT'])['handle']
                patch = {
                    'targeted_patch': True,
                    'run_id': 'research-20261217T110000Z-deadbeef',
                    'publication_status': 'published_partial',
                    'timestamps': {'anchor_cutoff_ms': cutoff_ms + 3600000, 'decision_ms': cutoff_ms + 3600010, 'published_ms': cutoff_ms + 3600020},
                    'hypotheses': [{'id': 'hyp_eth_1h', 'symbol': 'ETHUSDT', 'state': 'developing', 'supporting_handles': [eth_h], 'dependent_claim_ids': [], 'transition_history': []}],
                }
                merged = ist.merge_targeted_update(pub1, patch)
                promoted2, _ = ist.resolve_and_promote_evidence(
                    merged,
                    staging_registry=ist.load_staging_registry(staging_p),
                    prior_state=pub1,
                    runs_root=runs_root,
                    current_run_id=r.run_id,
                )
                pub2 = ist.publish_intelligence_state(st_path, promoted2, expected_revision=1, runs_root=runs_root)
                self.assertEqual(pub2['timestamps']['last_complete_cutoff_ms'], cutoff_ms)
                btc_before = [h for h in pub1['hypotheses'] if h['id'] == 'hyp_btc_1h'][0]
                btc_after = [h for h in pub2['hypotheses'] if h['id'] == 'hyp_btc_1h'][0]
                self.assertEqual(btc_before, btc_after)
                self.assertIn(joined['handle'], pub2['evidence_registry'])
                self.assertIn(eth_h, pub2['evidence_registry'])
            finally:
                r.close()

    def test_no_staging_entry_if_artifact_write_fails(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, cfg, _ = _make_research_fixture(td)
            r = Research(cfg)
            try:
                with self.assertRaises(ValueError):
                    r.store.put([{'symbol': 'BTCUSDT', 'status': 'BOGUS_STATUS'}], r.provenance('test'))
                self.assertFalse((r.root / 'evidence_staging_registry.json').exists())
            finally:
                r.close()


class WS02AutoProfilePersistenceTests(unittest.TestCase):
    def test_auto_persists_reconciled_partial_and_discrepant_idempotently(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, cfg, cutoff_ms = _make_research_fixture(td)
            r = Research(cfg)
            try:
                bar0 = r.get('BTCUSDT', '1h', 'futures')['rows'][0]
                start_ms, end_ms = bar0['t'], bar0['ct'] + 1
                from_iso = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
                to_iso = datetime.fromtimestamp((end_ms - 1000) / 1000, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
                buy_v = round(bar0['tb'], 6)
                sell_v = round(bar0['v'] - bar0['tb'], 6)
                complete_val = {
                    'isError': False,
                    'items': [{
                        'evidenceType': 'executed_trades', 'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance',
                        'units': {'volume': 'base asset'}, 'dataAvailable': True, 'coverageComplete': True, 'capped': False,
                        'aggregateRows': 400, 'requestedMinutes': 60, 'from': from_iso, 'to': to_iso,
                        'bucketSize': 10, 'levelsShown': 2, 'levelsTotal': 2,
                        'buyVolume': buy_v, 'sellVolume': sell_v,
                        'footprint': [
                            {'price': 45000, 'buy': buy_v, 'sell': 0.0, 'delta': buy_v},
                            {'price': 45010, 'buy': 0.0, 'sell': sell_v, 'delta': -sell_v},
                        ],
                    }],
                }
                obj1 = r.store.put(
                    [{'symbol': 'BTCUSDT', 'status': 'evaluated', 'value': complete_val}],
                    r.provenance('basis_specialist', name='orderflow_read', arguments={'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance', 'endTime': end_ms, 'minutes': 60, 'bucketSize': 10}, specialist_status='provider_complete_unreconciled'),
                )
                res1 = r._persist_orderflow_handle_segment(obj1['handle'], obj1)
                self.assertEqual(res1['reconciliation_status'], 'complete_reconciled')

                # Second save with different handle UUID is idempotent (same segment_id, 1 row in DB!)
                obj2 = r.store.put(
                    [{'symbol': 'BTCUSDT', 'status': 'evaluated', 'value': complete_val}],
                    r.provenance('basis_specialist', name='orderflow_read', arguments={'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance', 'endTime': end_ms, 'minutes': 60, 'bucketSize': 10}, specialist_status='provider_complete_unreconciled'),
                )
                res2 = r._persist_orderflow_handle_segment(obj2['handle'], obj2)
                self.assertEqual(res1['segment_id'], res2['segment_id'])
                q = r.query_profile_segments('BTCUSDT', start_ms, end_ms)
                self.assertEqual(q['count'], 1)

                # Partial truncated candleTime segment is preserved as 'partial', NOT composable as complete!
                bar1 = r.get('BTCUSDT', '1h', 'futures')['rows'][1]
                partial_val = copy.deepcopy(complete_val)
                partial_val['items'][0].update({
                    'levelsShown': 1, 'levelsTotal': 5, 'coverageComplete': True, 'capped': False,
                    'candle': {
                        'timeframe': '1h',
                        'open': datetime.fromtimestamp(bar1['t'] / 1000, tz=timezone.utc).isoformat().replace('+00:00', 'Z'),
                        'close': datetime.fromtimestamp((bar1['ct'] + 1) / 1000, tz=timezone.utc).isoformat().replace('+00:00', 'Z'),
                        'complete': True,
                    },
                })
                obj_p = r.store.put(
                    [{'symbol': 'BTCUSDT', 'status': 'insufficient', 'value': partial_val}],
                    r.provenance('basis_specialist', name='orderflow_read', arguments={'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance', 'candleTime': bar1['t'], 'timeframe': '1h', 'bucketSize': 10}, specialist_status='partial'),
                )
                res_p = r._persist_orderflow_handle_segment(obj_p['handle'], obj_p)
                self.assertEqual(res_p['reconciliation_status'], 'partial')
                # Compose across bar1 MUST reject/quarantine partial segment!
                comp_p = r.compose_profile('BTCUSDT', bar1['t'], bar1['ct'] + 1, segment_ids=[res_p['segment_id']])
                self.assertEqual(comp_p['status'], 'partial')
                self.assertNotIn('poc', comp_p['summary'])
            finally:
                r.close()


class WS02ErgonomicsAndTelemetryTests(unittest.TestCase):
    def test_inspect_result_table_ergonomics_slices_and_conflict_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, cfg, _ = _make_research_fixture(td)
            r = Research(cfg)
            try:
                h = r.batch_measure('1h', [{'op': 'returns_at', 'as': 'ret6', 'args': {'n': 6}}])['handle']
                # Unambiguous dict filter + operator alias + sort_by + symbols
                v1 = r.inspect_result_table(h, filters={'status': 'evaluated'}, sort_by='measurements.ret6.ret_pct', descending=True, format='compact')
                self.assertEqual(v1['matching_rows'], 2)
                v2 = r.inspect_result_table(h, filters=[{'column': 'status', 'op': '==', 'value': 'evaluated'}], symbols=['BTCUSDT'], format='json')
                self.assertEqual([row['symbol'] for row in v2['rows']], ['BTCUSDT'])
                # Bounded multi-slice access in one call
                ms = r.inspect_result_table(h, slices=[
                    {'name': 'btc_only', 'symbols': ['BTCUSDT'], 'columns': ['symbol', 'measurements.ret6.ret_pct']},
                    {'name': 'eth_only', 'symbols': ['ETHUSDT'], 'columns': ['symbol', 'measurements.ret6.ret_pct']},
                ])
                self.assertEqual(ms['slice_count'], 2)
                self.assertEqual(ms['slices']['btc_only']['matching_rows'], 1)
                self.assertEqual(ms['slices']['eth_only']['matching_rows'], 1)

                # Negative: conflicting sort + sort_by, conflicting symbols + symbol filter, conflicting top-level + slices
                with self.assertRaisesRegex(ValueError, 'conflicting'):
                    r.inspect_result_table(h, sort='symbol', sort_by='symbol')
                with self.assertRaisesRegex(ValueError, 'conflicting'):
                    r.inspect_result_table(h, symbols=['BTCUSDT'], filters=[{'column': 'symbol', 'op': 'eq', 'value': 'ETHUSDT'}])
                with self.assertRaisesRegex(ValueError, 'conflicting'):
                    r.inspect_result_table(h, filters={'status': 'evaluated'}, slices=[{'name': 's1'}])
                with self.assertRaisesRegex(ValueError, '1..8'):
                    r.inspect_result_table(h, slices=[{'name': f's{i}'} for i in range(9)])

                # Sanitized telemetry & classification via c03_mcp.dispatch
                err_val = c03_mcp.dispatch(r, {'method': 'tools/call', 'params': {'name': 'history', 'arguments': {'symbol': 'BTCUSDT', 'lane': '1h', 'count': 10}}})
                self.assertTrue(err_val['isError'])
                self.assertEqual(err_val['errorCategory'], 'validation')
                self.assertIn('Example:', err_val['content'][0]['text'])

                sanitized = c03_mcp.sanitize_error_message(
                    'Auth failed Bearer sk-secret-token-123456789 at C:\\Users\\Alice\\private\\key.txt api_key=MYSECRETKEY999 ' + ('x' * 300),
                    max_len=200,
                )
                self.assertLessEqual(len(sanitized), 200)
                self.assertNotIn('sk-secret-token', sanitized)
                self.assertNotIn('Alice', sanitized)
                self.assertNotIn('MYSECRETKEY999', sanitized)
            finally:
                r.close()


class _FakeHttpResp:
    def __init__(self, body, headers=None):
        self._body = body.encode('utf-8') if isinstance(body, str) else body
        self.headers = headers or {}
    def read(self, n=-1):
        return self._body[:n] if n >= 0 else self._body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class WS02BasisPerRunAccountingTests(unittest.TestCase):
    def _make_fake_opener(self, fail_first_call_404=False, fail_timeout=False):
        state = {'calls': 0, 'sid': 'sid-1', 'did_404': False}
        def open_fn(req, timeout=35):
            state['calls'] += 1
            body = json.loads(req.data.decode('utf-8'))
            m = body['method']
            ident = body.get('id')
            if m == 'initialize':
                state['sid'] = f"sid-{state['calls']}"
                return _FakeHttpResp(json.dumps({'jsonrpc': '2.0', 'id': ident, 'result': {'protocolVersion': bs.PROTOCOL}}), {'Mcp-Session-Id': state['sid']})
            if m == 'notifications/initialized':
                return _FakeHttpResp('{}', {})
            if m == 'tools/call' and body['params']['name'] == 'live_connect':
                return _FakeHttpResp(json.dumps({'jsonrpc': '2.0', 'id': ident, 'result': {'isError': True, 'content': [{'type': 'text', 'text': 'Live MCP is not on in Basis. Use read-only tools.'}]}}))
            if m == 'tools/list':
                return _FakeHttpResp(json.dumps({'jsonrpc': '2.0', 'id': ident, 'result': {'tools': [{'name': 'market_dominance', 'annotations': {'readOnlyHint': True}, 'inputSchema': {'type': 'object', 'properties': {}}}]}}))
            if m == 'tools/call' and body['params']['name'] == 'market_dominance':
                if fail_timeout:
                    raise TimeoutError('simulated read timeout')
                if fail_first_call_404 and not state['did_404']:
                    state['did_404'] = True
                    raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, io.BytesIO(b''))
                return _FakeHttpResp(json.dumps({'jsonrpc': '2.0', 'id': ident, 'result': {'isError': False, 'structuredContent': {'btcDominancePct': 53.4}}}))
            raise RuntimeError('unexpected rpc: ' + m)
        opener = Mock()
        opener.open = open_fn
        return opener, state

    def test_per_run_accounting_overhead_retry_concurrent_and_cache_hits(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / 'BASIS_API_KEY'
            vault.write_text('test-secret-basis-key', encoding='utf-8')
            policy = {'key_alias': 'BASIS_API_KEY', 'vault_files': {'BASIS_API_KEY': str(vault)}, 'daily_http_limit': 1000}
            priv = root / 'basis_private'

            # 1. Run A with HTTP 404 reconnect retry -> 4 overhead + 1 failed analytical (404) + 4 reconnect overhead + 1 retried analytical = 10 HTTP attempts
            ledger_a = acq.SharedLedger(root / 'ledger_a.json', run_id='run-A')
            opener_a, st_a = self._make_fake_opener(fail_first_call_404=True)
            route_a = bs.BasisRoute(priv, 'run-A', policy, opener=opener_a, ledger=ledger_a, clock=lambda: 1797530000)
            res = route_a.call('market_dominance', {}, reuse_exact=True)
            self.assertFalse(res['isError'])
            self.assertEqual(st_a['calls'], 10)
            sum_a = ledger_a.summary()['basis_accounting']
            self.assertEqual(sum_a['http_attempts'], 10)
            self.assertEqual(sum_a['overhead_attempts'], 8)
            self.assertEqual(sum_a['analytical_attempts'], 2)
            self.assertEqual(sum_a['retries'], 1)
            self.assertEqual(sum_a['failures'], 1)
            # Cache hit does NOT increment http_attempts
            ledger_a.record_basis_cache_hit('orderflow_read')
            self.assertEqual(ledger_a.summary()['basis_accounting']['http_attempts'], 10)
            self.assertEqual(ledger_a.summary()['basis_accounting']['cache_hits'], 1)

            # 2. Concurrent Run B + Run C sharing same daily.json -> exact per-run attribution reconciles with daily total!
            ledger_b = acq.SharedLedger(root / 'ledger_b.json', run_id='run-B')
            ledger_c = acq.SharedLedger(root / 'ledger_c.json', run_id='run-C')
            op_b, _ = self._make_fake_opener()
            op_c, _ = self._make_fake_opener()
            route_b = bs.BasisRoute(priv, 'run-B', policy, opener=op_b, ledger=ledger_b, clock=lambda: 1797530000)
            route_c = bs.BasisRoute(priv, 'run-C', policy, opener=op_c, ledger=ledger_c, clock=lambda: 1797530000)

            def _do_calls(route, n):
                for _ in range(n):
                    route.call('market_dominance', {}, reuse_exact=True)

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_do_calls, route_b, 2)  # 4 overhead + 2 analytical = 6
                f2 = pool.submit(_do_calls, route_c, 3)  # 4 overhead + 3 analytical = 7
                f1.result(); f2.result()

            sb = ledger_b.summary()['basis_accounting']
            sc = ledger_c.summary()['basis_accounting']
            self.assertEqual(sb['http_attempts'], 4)
            self.assertEqual(sc['http_attempts'], 4)
            self.assertEqual(sb['cache_hits'],2)
            self.assertEqual(sc['cache_hits'],3)
            daily = bs.read(priv / 'daily.json')
            self.assertEqual(daily['http_attempts'], sum_a['http_attempts'] + sb['http_attempts'] + sc['http_attempts'])
            self.assertEqual(daily['by_run']['run-A']['http_attempts'], 10)
            self.assertEqual(daily['by_run']['run-B']['http_attempts'], 4)
            self.assertEqual(daily['by_run']['run-C']['http_attempts'], 4)

            # 3. Zero-call run reports exactly 0 (never inflated)
            ledger_z = acq.SharedLedger(root / 'ledger_z.json', run_id='run-Z')
            self.assertEqual(ledger_z.summary()['basis_accounting']['http_attempts'], 0)


class WS03WorkerFacadeSnapshotAndDailyTests(unittest.TestCase):
    def test_safe_core_facade_parity_and_negative_sandbox_escapes(self):
        t0 = 1797379200000
        # Declining series so normalized vs absolute range clearly diverge
        bars = _make_bars(t0, STEP_4H, 120, base_price=100.0, drift=-0.45)
        cutoff_ms = bars[-1]['ct']
        code = """
result = {}
for s, lanes in data.items():
    rows = lanes['4h']
    rrp = core.rolling_range_percentile(rows, 32, past_only=True, tie_mode='midrank')
    watr = core.wilder_atr(rows, 14)
    vw = core.vwap(rows, method='quote_base', last_n=32)
    seff = core.signed_efficiency(rows, 16)
    frc = core.frozen_range_chronology(rows, ref_bars=24, obs_bars=8)
    result[s] = {
        'status': 'evaluated',
        'rrp32': rrp['percentile'],
        'atr': watr['atr'],
        'vwap': vw['vwap'],
        'seff': seff['signed_efficiency'],
        'frc_status': frc['status'],
    }
"""
        out = c03_worker.execute_payload({'data': {'BTCUSDT': {'4h': bars}}, 'cutoff_ms': cutoff_ms, 'code': code, 'extra': {}})
        expected_rrp = core.rolling_range_percentile(bars, 32, cutoff_ms=cutoff_ms, past_only=True, tie_mode='midrank')['percentile']
        self.assertAlmostEqual(out['BTCUSDT']['rrp32'], expected_rrp, places=10)
        self.assertEqual(out['BTCUSDT']['frc_status'], 'ok')

        # Negative sandbox escape attempts MUST all fail!
        escapes = [
            "result = {'BTCUSDT': {'status': 'evaluated', 'x': core.__class__}}",
            "result = {'BTCUSDT': {'status': 'evaluated', 'x': core.__dict__}}",
            "core = {}\nresult = {}",
            "import os\nresult = {}",
            "result = {'BTCUSDT': {'status': 'evaluated', 'x': core.nonexistent_fn()}}",
            "x = {}\nresult = {'BTCUSDT': {'status': 'evaluated', 'y': x.rolling_range_percentile}}",
            f"result = {{'BTCUSDT': {{'status': 'evaluated', 'x': core.returns_at(data['BTCUSDT']['4h'], 6, cutoff_ms={cutoff_ms + 1000})}}}}",
        ]
        for bad_code in escapes:
            with self.assertRaises((ValueError, AttributeError), msg=f'escape allowed: {bad_code}'):
                c03_worker.execute_payload({'data': {'BTCUSDT': {'4h': bars}}, 'cutoff_ms': cutoff_ms, 'code': bad_code, 'extra': {}})

    def test_snapshot_worker_parity_and_absent_vs_zero(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, cfg, _ = _make_research_fixture(td, with_snapshots=True)
            r = Research(cfg)
            try:
                # Capture exact extra payload passed to runner.run without needing Docker
                captured = {}
                def fake_run(data, cutoff_ms, code, extra=None):
                    captured['extra'] = extra
                    return c03_worker.execute_payload({'data': data, 'cutoff_ms': cutoff_ms, 'code': code, 'extra': extra})
                r.runner.available = True
                r.runner.run = fake_run

                tbl = r.snapshot_table('ticker24h')
                code = """
result = {}
for s in data:
    sn = snapshots['ticker24h'][s]
    result[s] = {
        'status': 'evaluated',
        'qv_top': sn.get('quoteVolume'),
        'qv_val': sn['values'].get('quoteVolume'),
        'qv_norm': sn['normalized'].get('quoteVolume'),
        'qv_raw': sn['raw'].get('quoteVolume'),
        'pct': sn.get('priceChangePercent'),
        'has_count': 'count' in sn['values'],
        'count_top': sn.get('count'),
        'market': sn['market'],
        'unit_qv': sn['units']['quoteVolume'],
        'cohort': sn['cohort_member'],
    }
"""
                res = r.run_local_python(code, lanes=['1h'], snapshot_kinds=['ticker24h'])
                rows = {row['symbol']: row['values'] for row in r.store.load(res['handle'])['rows']}
                # BTCUSDT parity
                self.assertEqual(rows['BTCUSDT']['qv_top'], 500000000.0)
                self.assertEqual(rows['BTCUSDT']['qv_val'], 500000000.0)
                self.assertEqual(rows['BTCUSDT']['qv_norm'], 500000000.0)
                self.assertEqual(rows['BTCUSDT']['qv_raw'], '500000000.0')
                self.assertEqual(rows['BTCUSDT']['market'], 'futures')
                self.assertEqual(rows['BTCUSDT']['unit_qv'], 'USDT')
                self.assertTrue(rows['BTCUSDT']['cohort'])
                # ETHUSDT preserves 0.0 vs absent cleanly (count was omitted -> None, NOT 0!)
                self.assertEqual(rows['ETHUSDT']['pct'], 0.0)
                self.assertFalse(rows['ETHUSDT']['has_count'])
                self.assertIsNone(rows['ETHUSDT']['count_top'])
                self.assertFalse(rows['ETHUSDT']['cohort'])
                # Verify snapshot_table also carries market & units
                st_rows = {row['symbol']: row for row in r.store.load(tbl['handle'])['rows']}
                self.assertEqual(st_rows['BTCUSDT']['market'], 'futures')
                self.assertEqual(st_rows['BTCUSDT']['units']['quoteVolume'], 'USDT')
            finally:
                r.close()

    def test_c01_daily_and_closed_weekly_derivation(self):
        # 2026-12-07 is Monday 00:00:00 UTC -> 10 closed days = 1 full closed week (Dec 7..13) + 3 closed days in current week (Dec 14..16)
        mon_ms = int(datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        rows_1d = _make_bars(mon_ms, DAY_MS, 10, base_price=48000.0, drift=-300.0)
        cutoff_ms = rows_1d[-1]['ct'] + 3600000  # Dec 17 00:59:59 UTC (mid-week)
        wk = c01_routine_v2.derive_closed_weekly_context(rows_1d, cutoff_ms)
        self.assertEqual(wk['status'], 'ok')
        self.assertEqual(wk['closed_weeks_count'], 1)
        self.assertTrue(wk['latest_closed_week']['complete'])
        self.assertEqual(wk['latest_closed_week']['days_present'], 7)
        self.assertFalse(wk['current_week_progress']['complete'])
        self.assertEqual(wk['current_week_progress']['status'], 'incomplete_week_in_progress')
        self.assertEqual(wk['current_week_progress']['closed_days_so_far'], 3)

        # Digest surfaces daily_context cleanly
        summary_1d = c01_routine_v2.build_benchmark_1d_summary(rows_1d, cutoff_ms)
        dig = c01_digest.build_digest(
            {'cutoff_ms': cutoff_ms, 'eligible_count': 2, 'coin_count': 2},
            {'BTCUSDT': {'1d': summary_1d}},
            {}, {}, {}, {}, {},
        )
        self.assertIn('BTCUSDT', dig['overview']['daily_context'])
        self.assertEqual(dig['overview']['daily_context']['BTCUSDT']['weekly_status'], 'ok')


class WS05HandoverV11AndFootprintTests(unittest.TestCase):
    def _valid_v1_1(self):
        h1, h2 = 'a' * 32, 'b' * 32
        item_prio = {
            'opportunity_id': 'HYPEUSDT:4H:breakout',
            'symbol': 'HYPEUSDT',
            'horizon': '4H/1H',
            'thesis': 'Developing breakout out of 4H compression',
            'conditional_direction': 'long',
            'origin_and_stage': 'developing_breakout',
            'cluster_ids': ['cl_1'],
            'dependency_links': [
                {'kind': 'cluster', 'ref': 'cl_1'},
                {'kind': 'benchmark_regime', 'ref': 'rival_a_continuation'},
            ],
            'nearby_references': [{'lane': '1h', 'pivot_type': 'swing_high', 'price': 66.855, 'relation': 'above_observation', 'signed_distance_atr': -1.16}],
            'liquidity_positioning_summary': {
                'qv24h_usd': {'value': 573600000.0, 'status': 'measured', 'unit': 'USD', 'evidence_handle': h1},
                'oi_notional': {'value': 315400000.0, 'status': 'measured', 'unit': 'USD', 'scope': 'binance_usdm_futures', 'evidence_handle': h2},
                'funding': {'rate_pct': 0.005, 'cadence_hours': 4, 'rate_kind': 'indicative_last', 'status': 'measured', 'evidence_handle': h2},
                'slippage': {'notional_usd': 250000.0, 'buy_bps': 6.4, 'sell_bps': 5.6, 'status': 'measured', 'evidence_handle': h2},
            },
            'competing_interpretations': ['Failed breakout if BTC rejects 45,621'],
            'priority_rationale': 'Liquid clean breakout with remaining room',
            'remaining_consequential_question': 'Does 64.62 hold on BTC pullback?',
            'evidence_handles': [h1, h2],
            'reconsideration_conditions': ['Demote if 1H closes back below 64.62'],
        }
        item_res = copy.deepcopy(item_prio)
        item_res.update({
            'opportunity_id': 'LITUSDT:4H:mature_leader',
            'symbol': 'LITUSDT',
            'conditional_direction': 'uncertain',
            'reserve_rationale': 'Liquid clean leader held in reserve for maturity',
            'liquidity_positioning_summary': {
                'qv24h_usd': {'value': 57600000.0, 'status': 'measured', 'unit': 'USD', 'evidence_handle': h1},
                'oi_notional': {'value': None, 'status': 'unacquired'},
                'funding': {'rate_pct': None, 'cadence_hours': None, 'status': 'unacquired'},
                'slippage': {'notional_usd': None, 'buy_bps': None, 'sell_bps': None, 'status': 'unacquired'},
            },
            'reconsideration_conditions': ['Promote if pullback resets 4H extension while holding 2.30'],
        })
        del item_res['priority_rationale']
        obj = {
            'schema': ho.HANDOVER_SCHEMA_V1_1,
            'run_id': 'run-v11',
            'cutoff_ms': 1000,
            'scope': 'complete',
            'universe_denominators': {'eligible_coin': 517, 'evaluated_native': 517, 'rwa_tagged': 4, 'index_excluded': 2},
            'dependency_clusters': [{'id': 'cl_1', 'members': ['HYPEUSDT', 'LITUSDT']}],
            'priority': [item_prio],
            'reserve': [item_res],
            'controls': [{'symbol': 'BLESSUSDT', 'reason': 'late waterfall control', 'evidence_handles': [h1]}],
            'wider_evidence_index': {'universe': h1},
        }
        return obj, {h1, h2}, {'HYPEUSDT', 'LITUSDT', 'BLESSUSDT'}

    def test_handover_v1_1_validation_and_v1_backward_compat(self):
        obj, handles, syms = self._valid_v1_1()
        out = ho.validate_handover(obj, known_handles=handles, expected_run_id='run-v11', expected_cutoff_ms=1000, expected_eligible_coin=517, known_symbols=syms)
        self.assertTrue(out['valid'])
        self.assertEqual(out['schema'], ho.HANDOVER_SCHEMA_V1_1)

        # Negative: false zero on unacquired slippage rejected
        bad_slip = copy.deepcopy(obj)
        bad_slip['reserve'][0]['liquidity_positioning_summary']['slippage']['buy_bps'] = 0.0
        with self.assertRaisesRegex(ValueError, 'guessed'):
            ho.validate_handover(bad_slip, known_handles=handles)

        # Negative: false zero on unacquired oi_notional rejected
        bad_oi = copy.deepcopy(obj)
        bad_oi['reserve'][0]['liquidity_positioning_summary']['oi_notional']['value'] = 0.0
        with self.assertRaisesRegex(ValueError, 'no false zeros'):
            ho.validate_handover(bad_oi, known_handles=handles)

        # Negative: measured oi_notional without scope rejected
        bad_scope = copy.deepcopy(obj)
        del bad_scope['priority'][0]['liquidity_positioning_summary']['oi_notional']['scope']
        with self.assertRaisesRegex(ValueError, 'scope'):
            ho.validate_handover(bad_scope, known_handles=handles)

        # Negative: invalid conditional_direction rejected
        bad_dir = copy.deepcopy(obj)
        bad_dir['priority'][0]['conditional_direction'] = 'guaranteed_moon'
        with self.assertRaisesRegex(ValueError, 'conditional_direction'):
            ho.validate_handover(bad_dir, known_handles=handles)

        # Backward compatibility: v1 validates AND normalizes to v1.1 without fabricating values
        v1 = {
            'schema': ho.HANDOVER_SCHEMA, 'run_id': 'run-old', 'cutoff_ms': 500, 'scope': 'complete',
            'universe_denominators': {'eligible_coin': 10, 'evaluated_native': 10},
            'dependency_clusters': [],
            'priority': [],
            'reserve': [{'symbol': 'LITUSDT', 'reason': 'watch', 'evidence_handles': ['a' * 32]}],
            'controls': [],
            'wider_evidence_index': {'bm': 'a' * 32},
        }
        self.assertTrue(ho.validate_handover(v1, known_handles={'a' * 32})['valid'])
        norm = ho.normalize_handover_for_consumer(v1)
        self.assertEqual(norm['schema'], ho.HANDOVER_SCHEMA_V1_1)
        self.assertEqual(norm['source_schema'], ho.HANDOVER_SCHEMA)
        self.assertEqual(norm['reserve'][0]['liquidity_positioning_summary']['slippage']['status'], 'unacquired')
        self.assertIsNone(norm['reserve'][0]['liquidity_positioning_summary']['slippage']['buy_bps'])

    def test_bounded_executed_flow_ladder_truncation_gaps_and_multi_candle_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, cfg, cutoff_ms = _make_research_fixture(td)
            r = Research(cfg)
            try:
                # Truncated (20/25) + missing interior price grid bin (8.32 omitted between 8.33 and 8.31!)
                of_payload = {
                    'isError': False,
                    'items': [{
                        'evidenceType': 'executed_trades', 'restingLiquidityAvailable': False,
                        'symbol': 'BTCUSDT', 'exchange': 'binance', 'market': 'futures',
                        'requestedMinutes': 15, 'coveredMinutes': 15, 'coveredSeconds': 899.9,
                        'from': '2026-12-17T08:00:00.095Z', 'to': '2026-12-17T08:15:00.000Z',
                        'dataAvailable': True, 'coverageComplete': True, 'capped': False,
                        'aggregateRows': 6551, 'buyVolume': 420.0, 'sellVolume': 530.0, 'delta': -110.0,
                        'units': {'volume': 'base asset', 'notional': 'quote currency', 'trades': 'aggregate records'},
                        'bucketSize': 10, 'levelsShown': 3, 'levelsTotal': 5,
                        'pointOfControl': {'price': 45020, 'buy': 200.0, 'sell': 300.0, 'delta': -100.0},
                        'footprint': [
                            {'price': 45040, 'buy': 120.0, 'sell': 130.0, 'delta': -10.0, 'trades': 50},
                            # 45030 intentionally missing -> must be marked observed=False, NOT 0!
                            {'price': 45020, 'buy': 200.0, 'sell': 300.0, 'delta': -100.0, 'trades': 120},
                            {'price': 45010, 'buy': 100.0, 'sell': 100.0, 'delta': 0.0, 'trades': 40},
                        ],
                    }],
                }
                of_h = r.store.put(
                    [{'symbol': 'BTCUSDT', 'status': 'insufficient', 'value': of_payload}],
                    r.provenance('basis_specialist', name='orderflow_read', arguments={'symbol': 'BTCUSDT', 'market': 'futures', 'exchange': 'binance', 'minutes': 15, 'bucketSize': 10}, specialist_status='partial'),
                )['handle']

                # Positive: single-window executed-flow ladder renders PNG with honest truncation & missing-bin metadata
                rendered = r.render_executed_flow(of_h, mask_ticker='ASSET_X')
                self.assertTrue(Path(rendered['path']).is_file())
                self.assertTrue(rendered['footprint_rendered'])
                self.assertTrue(rendered['footprint_truncated'])
                self.assertEqual(rendered['footprint_missing_grid_bins'], 1)
                self.assertFalse(rendered['multi_candle_supported'])
                self.assertEqual(rendered['display_symbol'], 'ASSET_X')

                # Neutral visual worker packet accepts render_executed_flow handle and strips thesis keys
                pkt_res = r.prepare_visual_review([rendered['handle']])
                pkt = json.loads(Path(pkt_res['packet_path']).read_text(encoding='utf-8'))
                self.assertTrue(pkt['charts'][0]['footprint_rendered'])
                self.assertTrue(pkt['charts'][0]['footprint_truncated'])
                self.assertFalse(pkt['charts'][0]['multi_candle_supported'])

                # Negative: multi-candle chronological footprint explicitly rejected as unsupported limitation!
                with self.assertRaisesRegex(ValueError, 'MULTI_CANDLE_FOOTPRINT_UNSUPPORTED'):
                    r.render_executed_flow(of_h, multi_candle=True)
            finally:
                r.close()


class WS04GuidanceIntegrityTests(unittest.TestCase):
    def test_guidance_byte_budget_and_visual_skill_parity(self):
        root = Path(__file__).resolve().parents[2]
        files = [
            'payload/c01/contracts/MARKET_CONTEXT_CONTRACT.md',
            'payload/c01/knowledge/01_MASTER_INTELLIGENCE.md',
            'payload/c01/knowledge/05_CRITICAL_ASSESSMENT.md',
            'payload/runtime/BASIS_SPECIALIST_GUIDE.md',
            'payload/runtime/C01_INTELLIGENCE_ADDENDUM.md',
            'payload/runtime/C02_GUIDANCE.md',
            'payload/runtime/C03_RESEARCH_GUIDANCE.md',
            'payload/runtime/C03_TRANSLATION_EXAMPLES.md',
            'payload/runtime/COMMON_RESEARCH_MISSION.md',
            'payload/runtime/METHOD_LENSES.md',
            'payload/runtime/REASONING_EXAMPLES.md',
            'payload/runtime/SHARED_INTELLIGENCE.md',
            'payload/runtime/SKILL.md',
            'payload/runtime/VISUAL_ANALYST_SKILL.md',
        ]
        total_lf = sum(len((root / f).read_bytes().replace(b'\r\n', b'\n')) for f in files)
        self.assertLessEqual(total_lf, 95000, f'14-file guidance exceeded 95KB target: {total_lf}')
        v_rt = (root / 'payload/runtime/VISUAL_ANALYST_SKILL.md').read_bytes().replace(b'\r\n', b'\n')
        v_sk = (root / 'payload/skills/openbot-visual-structure-analyst/SKILL.md').read_bytes().replace(b'\r\n', b'\n')
        self.assertEqual(v_rt, v_sk)


class Phase2ClosureRegressionTests(unittest.TestCase):
    def test_c03_tool_cli_writes_sanitized_error_trace(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            _, _, cfg, _ = _make_research_fixture(td)
            cfg_p = Path(td) / 'cfg.json'
            write_json(cfg_p, cfg)
            cli = Path(__file__).resolve().parents[1] / 'runtime' / 'c03_tool.py'
            proc = subprocess.run(
                [sys.executable, str(cli), '--config', str(cfg_p), 'call', 'history', '--args-json', json.dumps({'symbol': 'BTCUSDT', 'lane': '1h', 'count': 10})],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 2)
            trace_p = Path(cfg['output_dir']) / 'c03_tool_trace.jsonl'
            self.assertTrue(trace_p.is_file())
            rec = json.loads(trace_p.read_text(encoding='utf-8').splitlines()[-1])
            self.assertTrue(rec['is_error'])
            self.assertEqual(rec['error_category'], 'validation')
            self.assertIsInstance(rec['error_msg'], str)
            self.assertLessEqual(len(rec['error_msg']), 200)
            self.assertIn('ValidationError', rec['error_msg'])

    def test_compose_profile_dedups_upgraded_status_and_rejects_conflicting_bins(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, cfg, _ = _make_research_fixture(td)
            r = Research(cfg)
            try:
                bar0 = r.get('BTCUSDT', '1h', 'futures')['rows'][0]
                start_ms, end_ms = bar0['t'], bar0['ct'] + 1
                buy_v = round(bar0['tb'], 6)
                sell_v = round(bar0['v'] - bar0['tb'], 6)
                store = r._segments_store()
                base = {
                    'venue': 'binance', 'market': 'futures', 'symbol': 'BTCUSDT',
                    'lifecycle_key': r._lifecycle_key('BTCUSDT'),
                    'start_ms': start_ms, 'end_ms': end_ms,
                    'price_unit': 'USDT', 'volume_unit': 'base_asset',
                    'bin_origin': '0', 'bin_width': '10',
                    'bins': [['45000', str(buy_v), '0'], ['45010', '0', str(sell_v)]],
                    'source_handle': 'a' * 32, 'provider_complete': True, 'truncated': False, 'capped': False,
                }
                store.save_segment({**base, 'reconciliation_status': 'provider_complete_unreconciled'})
                store.save_segment({**base, 'reconciliation_status': 'complete_reconciled', 'reconciliation_ref': 'native:test'})
                comp = r.compose_profile('BTCUSDT', start_ms, end_ms)
                self.assertEqual(comp['status'], 'complete_reconciled')
                self.assertIn('poc', comp['summary'])

                # Conflicting bins on the SAME interval MUST still fail as overlapping_segments!
                store.save_segment({**base, 'bins': [['45000', str(buy_v + 1.0), '0'], ['45010', '0', str(sell_v)]], 'reconciliation_status': 'provider_complete_unreconciled'})
                comp_bad = r.compose_profile('BTCUSDT', start_ms, end_ms)
                self.assertEqual(comp_bad['status'], 'invalid')
                self.assertEqual(comp_bad['summary']['reason'], 'overlapping_segments')
            finally:
                r.close()

    def test_promotion_preserves_prior_discrepant_invalidation_on_same_sha(self):
        with tempfile.TemporaryDirectory() as td:
            runs_root, run_dir, cfg, cutoff_ms = _make_research_fixture(td)
            r = Research(cfg)
            try:
                h = r.batch_measure('1h', [{'op': 'returns_at', 'as': 'r6', 'args': {'n': 6}}])['handle']
                staged = ist.load_staging_registry(r.root / 'evidence_staging_registry.json')
                base_state = {
                    'schema': ist.STATE_SCHEMA, 'revision': 1, 'run_id': r.run_id,
                    'publication_status': 'published', 'scope_executed': 'complete',
                    'timestamps': {'anchor_cutoff_ms': cutoff_ms, 'last_complete_cutoff_ms': cutoff_ms, 'latest_live_observation_ms': cutoff_ms, 'decision_ms': cutoff_ms, 'published_ms': cutoff_ms},
                    'evidence_registry': {}, 'benchmark_state': {'claims': [], 'decision_boundaries': [], 'active_rivals': []},
                    'external_clock': [], 'hypotheses': [{'id': 'h1', 'symbol': 'BTCUSDT', 'state': 'developing', 'supporting_handles': [h], 'dependent_claim_ids': [], 'transition_history': []}],
                    'continuation_recommendation': {'recommended_next_scope': 'partial', 'reason': 'ok', 'monitoring_disclaimer': 'no monitoring'},
                }
                p1, _ = ist.resolve_and_promote_evidence(base_state, staging_registry=staged, runs_root=runs_root, current_run_id=r.run_id)
                prior_inv, _ = ist.invalidate_evidence_handle(p1, h, 'discrepant', 'late mismatch', at_ms=cutoff_ms + 100)
                # Candidate attempts to re-promote same handle from clean staging registry
                p2, _ = ist.resolve_and_promote_evidence(base_state, staging_registry=staged, prior_state=prior_inv, runs_root=runs_root, current_run_id=r.run_id)
                self.assertEqual(p2['evidence_registry'][h]['status'], 'discrepant')
                self.assertEqual(p2['evidence_registry'][h]['eligibility'], 'requires_revalidation')
            finally:
                r.close()


if __name__ == '__main__':
    unittest.main()
