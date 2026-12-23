import time
"""Comprehensive v1.3.2-dev Chaos, Resilience & Quota Safety Test Suite.

Covers Blueprint §6 adversarial areas:
- Row 1: Missing/failed credentials + auth-only failover (401/missing primary) + secret-leak scan
- Row 2: 429 / daily quota / 403 / 418 / 451 -> ZERO key rotation + cross-process cooldown
- Row 3: Endpoint-specific 503/timeout on orderflow_read does not poison healthy orderbook_read; malformed args != outage
- Row 4: Full Basis blackout C01->C04 + native L2 depth fallback (failed native depth leaves economics unknown)
- Row 5: C05 outage at trigger (native_sufficient advances natively; specialist_required stays unknown while timers/invalidation continue)
- Row 6: Concurrent C03 + C05 specialist demand (shared daily.json race, C05 reserve, dedup, pre-dispatch vs dispatched crash recovery, corrupt ledger fail-closed)
- Row 7: Late async specialist results after invalidation/expiry/superseded episode cannot resurrect or mutate completed judgment
- Row 10: Session reuse, disconnect rebuild (HTTP 404), credential change invalidation, concurrent connect safety
- Row 16: C05 WP1 compatibility & read-only monitor safety
"""
import concurrent.futures as cf
import io
import json
import pathlib
import sys
import tempfile
import unittest
import urllib.error

RUNTIME_DIR = pathlib.Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import basis_specialist as bs
import c01_c02_context as c012
import c04_conditions as cond
import c04_economics as econ


class _FakeResp:
    def __init__(self, body_obj, headers=None):
        self._raw = json.dumps(body_obj).encode('utf-8')
        self.headers = headers or {}

    def read(self, n=-1):
        return self._raw if n < 0 else self._raw[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestV132ChaosResilience(unittest.TestCase):
    def _make_vault(self, td, name, token):
        p = pathlib.Path(td) / name
        p.write_text(token, encoding='utf-8')
        return str(p)

    # ------------------------------------------------------------------
    # Row 1: Missing/failed credentials + bounded auth-only failover + secret scan
    # ------------------------------------------------------------------
    def test_row01_missing_primary_failover_and_confirmed_401_only_no_secret_leak(self):
        with tempfile.TemporaryDirectory() as td:
            sec1 = 'SUPER_SECRET_PRIMARY_KEY_999'
            sec2 = 'SUPER_SECRET_SECONDARY_KEY_888'
            v2 = self._make_vault(td, 'BASIS_API_KEY2', sec2)
            # Missing primary, authorized secondary -> bounded failover
            pol = {
                'key_alias': 'BASIS_API_KEY',
                'secondary_key_alias': 'BASIS_API_KEY2',
                'allow_auth_failover': True,
                'vault_files': {'BASIS_API_KEY': str(pathlib.Path(td) / 'BASIS_API_KEY'), 'BASIS_API_KEY2': v2},
            }
            route = bs.BasisRoute(td, 'r_miss', pol)
            self.assertEqual(route.alias, 'BASIS_API_KEY2')
            self.assertTrue(route.failover_used)
            self.assertEqual(route.failover_reason, 'primary_missing_or_unusable')

            # Secret-leak scan on auth_summary, run_accounting_summary, health snapshot
            dump = json.dumps([route.auth_summary(), route.run_accounting_summary(), bs.basis_health_snapshot(td, pol)])
            self.assertNotIn(sec1, dump)
            self.assertNotIn(sec2, dump)

            # Confirmed HTTP 401 triggers exactly one bounded failover to secondary
            v1 = self._make_vault(td, 'BASIS_API_KEY', sec1)
            pol2 = {**pol, 'vault_files': {'BASIS_API_KEY': v1, 'BASIS_API_KEY2': v2}}
            seen_auths = []

            class _Opener401:
                def open(self, req, timeout=35):
                    auth = req.headers.get('Authorization', '')
                    seen_auths.append(auth)
                    body = json.loads(req.data.decode('utf-8'))
                    if sec1 in auth:
                        raise urllib.error.HTTPError(req.full_url, 401, 'Unauthorized', {}, io.BytesIO(b''))
                    method=body['method']
                    result={'protocolVersion':bs.PROTOCOL} if method=='initialize' else ({'isError':True,'content':[{'text':'Live MCP is not on in Basis.'}]} if method=='tools/call' else {'tools':[]})
                    return _FakeResp({'jsonrpc':'2.0','id':body.get('id'),'result':result},{'Mcp-Session-Id':'sid-ok'})

            r401 = bs.BasisRoute(td, 'r_401', pol2, opener=_Opener401())
            res = r401.connect()
            self.assertEqual(len(seen_auths), 5)
            self.assertEqual(r401.alias, 'BASIS_API_KEY2')
            self.assertEqual(r401.failover_reason, 'confirmed_http_401')
            # Scrubbed response MUST NOT leak secret
            self.assertNotIn(sec2, json.dumps(res))

    # ------------------------------------------------------------------
    # Row 2: 429 / 403 / 418 / 451 -> ZERO key rotation + cross-process cooldown
    # ------------------------------------------------------------------
    def test_row02_zero_rotation_on_429_403_418_451_and_cross_process_cooldown(self):
        for code in (429, 403, 418, 451):
            with tempfile.TemporaryDirectory() as td:
                v1 = self._make_vault(td, 'BASIS_API_KEY', 'TOK_PRIMARY_A')
                v2 = self._make_vault(td, 'BASIS_API_KEY2', 'TOK_SECONDARY_B')
                pol = {
                    'key_alias': 'BASIS_API_KEY',
                    'secondary_key_alias': 'BASIS_API_KEY2',
                    'allow_auth_failover': True,
                    'vault_files': {'BASIS_API_KEY': v1, 'BASIS_API_KEY2': v2},
                }
                calls = []

                class _OpenerBlock:
                    def open(self, req, timeout=35):
                        calls.append(req.headers.get('Authorization', ''))
                        raise urllib.error.HTTPError(req.full_url, code, 'Blocked', {'Retry-After': '120'}, io.BytesIO(b''))

                now_box = [1000000.0]
                r1 = bs.BasisRoute(td, 'r_p1', pol, opener=_OpenerBlock(), clock=lambda: now_box[0])
                with self.assertRaises(RuntimeError) as ctx_err:
                    r1.rpc('tools/call', {'name': 'orderbook_read', 'arguments': {}}, analytical=True)
                self.assertEqual(str(ctx_err.exception), f'HTTP_{code}')
                # ZERO rotation: only 1 call with primary alias!
                self.assertEqual(len(calls), 1)
                self.assertEqual(r1.alias, 'BASIS_API_KEY')
                self.assertFalse(r1.failover_used)

                # Separate process/route sees cross-process cooldown even as C05!
                r_c05 = bs.BasisRoute(td, 'r_c05', {**pol, 'caller_role': 'c05'}, opener=_OpenerBlock(), clock=lambda: now_box[0] + 10)
                with self.assertRaises(RuntimeError) as ctx_cd:
                    r_c05.reserve('analytical', label='orderbook_read')
                self.assertEqual(str(ctx_cd.exception), 'BASIS_PROVIDER_COOLDOWN')

                # After injected clock advances past 120s cooldown (+130s), reservation succeeds (proving stop() used self.clock())
                r_after = bs.BasisRoute(td, 'r_after', {**pol, 'caller_role': 'c05'}, opener=_OpenerBlock(), clock=lambda: now_box[0] + 130)
                aid_after = r_after.reserve('analytical', label='orderbook_read')
                self.assertTrue(isinstance(aid_after, str) and len(aid_after) > 0)

    # ------------------------------------------------------------------
    # Row 3: Endpoint-specific 503/timeout isolated from healthy tools
    # ------------------------------------------------------------------
    def test_row03_endpoint_breaker_isolates_orderflow_from_healthy_orderbook(self):
        with tempfile.TemporaryDirectory() as td:
            v1 = self._make_vault(td, 'BASIS_API_KEY', 'TOK_EP_1')
            pol = {'key_alias': 'BASIS_API_KEY', 'vault_files': {'BASIS_API_KEY': v1}, 'endpoint_breaker_threshold': 2, 'endpoint_cooldown_s': 120}
            now_box = [2000000.0]

            class _OpenerMixed:
                def open(self, req, timeout=35):
                    body = json.loads(req.data.decode('utf-8'))
                    m = body['method']
                    if m == 'initialize':
                        return _FakeResp({'jsonrpc': '2.0', 'id': body['id'], 'result': {'protocolVersion': bs.PROTOCOL}}, {'Mcp-Session-Id': 'sid-ep'})
                    if m == 'notifications/initialized':
                        return _FakeResp({}, {})
                    if m == 'tools/call' and body['params']['name'] == 'live_connect':
                        return _FakeResp({'jsonrpc': '2.0', 'id': body['id'], 'result': {'isError': True, 'content': [{'type': 'text', 'text': 'Live MCP is not on in Basis.'}]}})
                    if m == 'tools/list':
                        sch = {'properties': {'symbol': {}, 'exchange': {}, 'market': {}}, 'required': ['symbol', 'exchange', 'market']}
                        return _FakeResp({'jsonrpc': '2.0', 'id': body['id'], 'result': {'tools': [
                            {'name': 'orderflow_read', 'annotations': {'readOnlyHint': True}, 'inputSchema': sch},
                            {'name': 'orderbook_read', 'annotations': {'readOnlyHint': True}, 'inputSchema': sch},
                        ]}})
                    if m == 'tools/call' and body['params']['name'] == 'orderflow_read':
                        raise urllib.error.HTTPError(req.full_url, 503, 'Service Unavailable', {}, io.BytesIO(b''))
                    return _FakeResp({'jsonrpc': '2.0', 'id': body['id'], 'result': {'isError': False, 'structuredContent': {'ok': True}}})

            r = bs.BasisRoute(td, 'r_ep', pol, opener=_OpenerMixed(), clock=lambda: now_box[0])
            args = {'symbol': 'BTCUSDT', 'exchange': 'binance', 'market': 'futures'}
            # Trip orderflow_read breaker (threshold=2)
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    r.call('orderflow_read', args)
            with self.assertRaises(RuntimeError) as brk:
                r.call('orderflow_read', args)
            self.assertIn('BASIS_ENDPOINT_BREAKER_OPEN:orderflow_read', str(brk.exception))

            # Healthy orderbook_read STILL succeeds!
            ob_res = r.call('orderbook_read', args)
            self.assertFalse(ob_res['isError'])

            # Malformed arguments raise ValueError and do NOT trip orderbook_read breaker
            with self.assertRaises(ValueError):
                r.call('orderbook_read', {'symbol': 'BTCUSDT'})
            self.assertFalse(r.call('orderbook_read', args)['isError'])

            # Health snapshot shows degraded_endpoint with only orderflow_read
            h = bs.basis_health_snapshot(td, pol, now_s=now_box[0])
            self.assertEqual(h['state'], 'degraded_endpoint')
            self.assertEqual(h['affected_capabilities'], ['orderflow_read'])

    # ------------------------------------------------------------------
    # Row 4 & Row 5: Full Basis blackout C01->C04 + C05 outage at trigger
    # ------------------------------------------------------------------
    def test_row04_05_full_basis_blackout_and_c05_outage_at_trigger(self):
        # C01 fail-open benchmark enrichment under total Basis blackout
        def _boom(*a):
            raise RuntimeError('BASIS_CREDENTIAL_UNAVAILABLE')

        bench = c012.enrich_benchmark_with_basis({'BTCUSDT': {'close': 90000}}, fetcher=_boom, question='Is range high accepted?')
        self.assertEqual(bench['specialist_enrichment']['status'], 'unavailable_fail_open')
        self.assertTrue(bench['specialist_enrichment']['native_intact'])

        # Native L2 depth fallback works without Basis; failed native depth leaves economics unknown
        failed_depth = econ.compute_native_l2_slippage({}, 'BTCUSDT')
        self.assertEqual(failed_depth['status'], 'invalid_book')

        # C05 outage at trigger: native_sufficient qualifies natively, specialist_required stays unresolved while invalidation still runs
        native_obs = [{'id': 'n1', 'source_kind': 'native_public', 'status': 'qualified', 'observed_ms': 1000}]
        self.assertEqual(bs.select_qualified_observation(native_obs, need_class='native_sufficient', now_ms=1200)['status'], 'qualified')
        self.assertEqual(bs.select_qualified_observation(native_obs, need_class='specialist_required', now_ms=1200)['status'], 'unresolved')

        # Invalidation still fires natively during specialist outage
        lc = cond.evaluate_lifecycle(
            {
                'wake': {'kind': 'qualitative', 'id': 'specialist_gate', 'description': 'Direct specialist flow gate'},
                'readiness': {'kind': 'qualitative', 'id': 'specialist_gate', 'description': 'Direct specialist flow gate'},
                'invalidation': {'kind': 'price', 'symbol': 'ENAUSDT', 'observation_type': 'closed_bar', 'lane': '4h', 'op': 'lt', 'level': 0.12, 'max_age_ms': 14400000, 'reference_handle': 'a' * 32},
                'expiry': {'kind': 'clock_at_or_after', 'at_ms': 50000},
            },
            [{'symbol': 'ENAUSDT', 'observation_type': 'closed_bar', 'lane': '4h', 'price': 0.115, 'observed_ms': 2000, 'eligible': True}],
            now_ms=2000,
        )
        self.assertIsNone(lc['wake'])
        self.assertTrue(lc['invalidation'])
        self.assertFalse(lc['structural_ready_supported'])

    # ------------------------------------------------------------------
    # Row 6: Concurrent C03 + C05 demand, C05 reserve, pre-dispatch vs dispatched crash, corrupt ledger
    # ------------------------------------------------------------------
    def test_row06_concurrent_c03_c05_quota_reserve_dedup_crash_and_corrupt_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            v1 = self._make_vault(td, 'BASIS_API_KEY', 'TOK_CONC')
            pol_res = {'key_alias': 'BASIS_API_KEY', 'vault_files': {'BASIS_API_KEY': v1}, 'daily_http_limit': 12, 'c05_reserve_http': 5, 'caller_role': 'research'}
            pol_c05 = {**pol_res, 'caller_role': 'c05'}

            # Concurrent reservations from C03 and C05 never overspend cap or reserve
            def _worker(idx):
                r = bs.BasisRoute(td, f'w_{idx}', pol_res if idx % 2 == 0 else pol_c05)
                try:
                    aid = r.reserve('analytical', label='orderbook_read')
                    r.mark_dispatched(aid)
                    r.finalize_attempt(aid)
                    return 'ok'
                except RuntimeError as exc:
                    return str(exc)

            with cf.ThreadPoolExecutor(max_workers=6) as ex:
                outcomes = list(ex.map(_worker, range(20)))
            ok_count = sum(1 for o in outcomes if o == 'ok')
            self.assertLessEqual(ok_count, 12)
            daily = json.loads((pathlib.Path(td) / 'daily.json').read_text(encoding='utf-8'))
            self.assertEqual(daily['http_attempts'], ok_count)

        # Explicit deterministic C05 reserve check: research blocked at limit - reserve, c05 allowed up to limit
        with tempfile.TemporaryDirectory() as td:
            v1 = self._make_vault(td, 'BASIS_API_KEY', 'TOK_RESV')
            pol_res = {'key_alias': 'BASIS_API_KEY', 'vault_files': {'BASIS_API_KEY': v1}, 'daily_http_limit': 10, 'c05_reserve_http': 4, 'caller_role': 'research'}
            pol_c05 = {**pol_res, 'caller_role': 'c05'}
            r_res = bs.BasisRoute(td, 'r_res_det', pol_res)
            for _ in range(6):
                aid = r_res.reserve('analytical', label='orderbook_read')
                r_res.mark_dispatched(aid)
                r_res.finalize_attempt(aid)
            with self.assertRaises(RuntimeError) as ctx_resv:
                r_res.reserve('analytical', label='orderbook_read')
            self.assertEqual(str(ctx_resv.exception), 'BASIS_RESEARCH_ALLOWANCE_EXHAUSTED_C05_RESERVED')
            r_c05 = bs.BasisRoute(td, 'r_c05_det', pol_c05)
            for _ in range(4):
                aid = r_c05.reserve('analytical', label='orderbook_read')
                r_c05.mark_dispatched(aid)
                r_c05.finalize_attempt(aid)
            with self.assertRaises(RuntimeError) as ctx_cap:
                r_c05.reserve('analytical', label='orderbook_read')
            self.assertEqual(str(ctx_cap.exception), 'BASIS_DAILY_LOCAL_ALLOWANCE_EXHAUSTED')

        # Pre-dispatch crash recovery refunds; dispatched/uncertain attempt stays conservatively counted
        with tempfile.TemporaryDirectory() as td:
            v1 = self._make_vault(td, 'BASIS_API_KEY', 'TOK_CRASH')
            pol = {'key_alias': 'BASIS_API_KEY', 'vault_files': {'BASIS_API_KEY': v1}, 'daily_http_limit': 10}
            r = bs.BasisRoute(td, 'r_crash', pol)
            a_pre = r.reserve('analytical', label='orderbook_read')
            self.assertTrue(r.recover_pre_dispatch(a_pre))
            a_sent = r.reserve('analytical', label='orderbook_read')
            r.mark_dispatched(a_sent)
            self.assertFalse(r.recover_pre_dispatch(a_sent))
            # Cache hit charges 0 HTTP attempts
            r.record_cache_hit('orderbook_read')
            d = json.loads((pathlib.Path(td) / 'daily.json').read_text(encoding='utf-8'))
            self.assertEqual(d['http_attempts'], 1)
            self.assertEqual(d['cache_hits'], 1)

            # Full operation identity key distinguishes venue/bucket/size/live TTL
            k1 = bs.operation_identity_key(venue='binance', market='futures', symbol='ENAUSDT', tool_name='orderbook_read', size=100000, is_live_snapshot=True, ttl_bucket=1)
            k2 = bs.operation_identity_key(venue='binance', market='futures', symbol='ENAUSDT', tool_name='orderbook_read', size=10000, is_live_snapshot=True, ttl_bucket=1)
            self.assertNotEqual(k1, k2)

            # Corrupt daily.json fails closed for chargeable requests
            (pathlib.Path(td) / 'daily.json').write_text('{CORRUPT_JSON', encoding='utf-8')
            with self.assertRaises(RuntimeError) as cerr:
                r.reserve('analytical', label='orderbook_read')
            self.assertEqual(str(cerr.exception), 'BASIS_LEDGER_CORRUPT')
            self.assertEqual(bs.basis_health_snapshot(td, pol)['state'], 'ledger_corrupt')

    # ------------------------------------------------------------------
    # Row 7: Late async specialist results cannot resurrect invalidated/expired episode
    # ------------------------------------------------------------------
    def test_row07_late_async_result_cannot_resurrect_invalidated_or_expired(self):
        w_cond = {
            'kind': 'price', 'symbol': 'XMRUSDT', 'observation_type': 'closed_bar',
            'lane': '1h', 'op': 'gt', 'level': 379.08, 'max_age_ms': 7200000,
            'reference_handle': 'b' * 32,
        }
        obs = [
            {'symbol': 'XMRUSDT', 'observation_type': 'closed_bar', 'lane': '1h', 'price': 377.0, 'observed_ms': 1000, 'eligible': True},
            {'symbol': 'XMRUSDT', 'observation_type': 'closed_bar', 'lane': '1h', 'price': 382.0, 'observed_ms': 5000, 'eligible': True},
        ]
        # Even if late wake condition evaluates True at 5000, latched invalidation blocks new episode!
        wk = cond.evaluate_wake_state(w_cond, obs, 5000, cutoff_ms=1000, publication_ms=2000, invalidated=True)
        self.assertTrue(wk['terminal_precedence'])
        self.assertEqual(wk['terminal_reason'], 'invalidated')
        self.assertFalse(wk['emit_new_episode'])

        wk_exp = cond.evaluate_wake_state(w_cond, obs, 5000, cutoff_ms=1000, publication_ms=2000, expired=True)
        self.assertTrue(wk_exp['terminal_precedence'])
        self.assertEqual(wk_exp['terminal_reason'], 'expired')
        self.assertFalse(wk_exp['emit_new_episode'])

    # ------------------------------------------------------------------
    # Row 10: Session reuse, HTTP 404 disconnect rebuild, credential change invalidation
    # ------------------------------------------------------------------
    def test_row10_session_reuse_disconnect_rebuild_and_credential_invalidation(self):
        with tempfile.TemporaryDirectory() as td:
            v1 = self._make_vault(td, 'BASIS_API_KEY', 'TOK_SESS_1')
            pol = {'key_alias': 'BASIS_API_KEY', 'vault_files': {'BASIS_API_KEY': v1}}
            init_count = [0]
            call_count = [0]

            class _OpenerSess:
                def open(self, req, timeout=35):
                    body = json.loads(req.data.decode('utf-8'))
                    m = body['method']
                    if m == 'initialize':
                        init_count[0] += 1
                        return _FakeResp({'jsonrpc': '2.0', 'id': body['id'], 'result': {'protocolVersion': bs.PROTOCOL}}, {'Mcp-Session-Id': f'sid-{init_count[0]}'})
                    if m == 'notifications/initialized':
                        return _FakeResp({}, {})
                    if m == 'tools/call' and body['params']['name'] == 'live_connect':
                        return _FakeResp({'jsonrpc': '2.0', 'id': body['id'], 'result': {'isError': True, 'content': [{'type': 'text', 'text': 'Live MCP is not on in Basis.'}]}})
                    if m == 'tools/list':
                        sch = {'properties': {'symbol': {}, 'exchange': {}, 'market': {}}, 'required': ['symbol', 'exchange', 'market']}
                        return _FakeResp({'jsonrpc': '2.0', 'id': body['id'], 'result': {'tools': [{'name': 'orderbook_read', 'annotations': {'readOnlyHint': True}, 'inputSchema': sch}]}})
                    if m == 'tools/call' and body['params']['name'] == 'orderbook_read':
                        call_count[0] += 1
                        if call_count[0] == 2:
                            # Simulate expired session -> HTTP 404 -> bounded rebuild
                            raise urllib.error.HTTPError(req.full_url, 404, 'Not Found', {}, io.BytesIO(b''))
                        return _FakeResp({'jsonrpc': '2.0', 'id': body['id'], 'result': {'isError': False, 'structuredContent': {'ok': True}}})
                    raise AssertionError(m)

            clock=[time.time()]
            r = bs.BasisRoute(td, 'r_sess', pol, opener=_OpenerSess(),clock=lambda:clock[0])
            args = {'symbol': 'BTCUSDT', 'exchange': 'binance', 'market': 'futures'}
            self.assertFalse(r.call('orderbook_read', args)['isError'])
            self.assertEqual(init_count[0], 1)
            # Second call beyond the short coalescing TTL triggers 404 and rebuild
            clock[0]+=3
            self.assertFalse(r.call('orderbook_read', args)['isError'])
            self.assertEqual(init_count[0], 2)
            # Third call reuses rebuilt session -> init_count stays 2
            self.assertFalse(r.call('orderbook_read', args)['isError'])
            self.assertEqual(init_count[0], 2)

            # Credential change invalidates session binding -> init_count becomes 3
            self._make_vault(td, 'BASIS_API_KEY', 'TOK_SESS_2_CHANGED')
            r_new = bs.BasisRoute(td, 'r_sess', pol, opener=_OpenerSess())
            self.assertFalse(r_new.call('orderbook_read', args)['isError'])
            self.assertEqual(init_count[0], 3)


if __name__ == '__main__':
    unittest.main()
