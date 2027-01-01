"""RC5 WP1 + WP5 targeted verification tests.

Covers:
- D-08 / §4: C04 JSON acquisition ledger config generation & SQLite rejection
- D-02 / §5: C04 live evidence `source_type` emission, recovery & publication compatibility
- D-06 / §6: Collector V4 binding preference in `research_session.py`
- D-07 / §7: C04 `live_advancing` chronology vs frozen `historical_fixed` & future rejection
- D-12 / §8: Windows `WinError 5/32/33` bounded `atomic_replace_with_retry` & CSV preservation
- D-16 / §9: `novel_python_enabled` capability reporting
- §31: Native cache persistence, incremental fetch & gap repair across sessions
- §32: C05 read-only bounded `read_compatible_bars` / `read_compatible_history` reuse & fallback
- D-15 / §33-§34: Metadata disk cache TTL helpers & restart-safe bandwidth accounting/reconciliation
- D-10: `live_v4_cards` compact default projection vs `detail=True` / `artifact(full=True)`
"""
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PAYLOAD_ROOT = Path(__file__).resolve().parents[1]
RUNTIME = PAYLOAD_ROOT / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c03_acquisition as acq
import c04_orchestrator as orch
import c04_workspace
import comp01_core as core
import intelligence_state as ist
import market_cache as mc
import research_session as rs
import shared_evidence as se
from c04_context import sha256

STEP_15M = core.IV_MS['15m']
STEP_1H = core.IV_MS['1h']
STEP_4H = core.IV_MS['4h']


def _make_bars(start_open_ms, step_ms, count, base_price=100.0, source='native'):
    out = []
    for i in range(count):
        t = start_open_ms + i * step_ms
        p = base_price + i * 0.1
        out.append({
            't': t, 'ct': t + step_ms - 1,
            'o': p, 'h': p + 0.5, 'l': p - 0.5, 'c': p + 0.2,
            'v': 10.0, 'qv': (p + 0.2) * 10.0,
            'tb': 6.0, 'tq': (p + 0.2) * 6.0,
            'tc': 10, 'source': source,
        })
    return out


def _make_case(root: Path, cutoff_ms: int, run_id='research-rc5-test'):
    case = root / 'case'
    case.mkdir(parents=True, exist_ok=True)
    ho = case / 'c03_handover.json'
    ho.write_text(json.dumps({
        'schema': 'openbot-c03-handover-v1.1',
        'run_id': run_id,
        'cutoff_ms': cutoff_ms,
        'scope': 'complete',
        'universe_denominators': {'eligible_coin': 1, 'evaluated_native': 1},
        'dependency_clusters': [],
        'priority': [],
        'reserve': [],
        'controls': [],
        'wider_evidence_index': {'fixture': '0' * 32},
    }), encoding='utf-8')
    return case, ho, sha256(ho)


class _FakeTransport:
    weight_metadata_request_local = True

    def __init__(self, as_of_ms):
        self.as_of_ms = as_of_ms
        self._meta = None

    def __call__(self, path, params):
        self._meta = {'bytes': 256, 'latency_ms': 1.0, 'status': 200}
        if path == '/fapi/v1/klines':
            step = STEP_15M
            end = ((self.as_of_ms // step) * step) - 1
            return [
                [end - (4 - i) * step + 1, '100', '101', '99', '100.5', '10',
                 end - (3 - i) * step, '1005', 10, '6', '603', '0']
                for i in range(4)
            ]
        if path == '/fapi/v1/ticker/price':
            return {'symbol': params['symbol'], 'price': '100.75', 'time': self.as_of_ms - 1000}
        raise AssertionError(f'unexpected path: {path}')

    def pop_response_meta(self):
        m, self._meta = self._meta, None
        return m


class TestD08AcquisitionLedger(unittest.TestCase):
    def test_rejects_sqlite_extension_and_magic_header_actionably(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sq_ext = root / 'bandwidth_ledger.sqlite3'
            conn = sqlite3.connect(str(sq_ext))
            conn.execute('CREATE TABLE t (id INT)')
            conn.commit()
            conn.close()
            with self.assertRaises(ValueError) as ctx1:
                acq.SharedLedger(sq_ext, run_id='r1')
            self.assertIn('c03-acquisition-ledger-v1', str(ctx1.exception))
            self.assertIn('SQLite', str(ctx1.exception))

            # Renamed SQLite file with .json extension must ALSO fail on magic header (no UnicodeDecodeError)
            disguised = root / 'disguised_ledger.json'
            disguised.write_bytes(sq_ext.read_bytes())
            with self.assertRaises(ValueError) as ctx2:
                acq.SharedLedger(disguised, run_id='r1')
            self.assertIn('SQLite', str(ctx2.exception))
            self.assertNotIsInstance(ctx2.exception, UnicodeDecodeError)

            # Corrupt non-UTF8 bytes must raise actionable ValueError, not UnicodeDecodeError
            bad_bin = root / 'corrupt_ledger.json'
            bad_bin.write_bytes(b'\xff\xfe\x00\x01binary')
            with self.assertRaises(ValueError) as ctx3:
                acq.SharedLedger(bad_bin, run_id='r1')
            self.assertIn('not valid UTF-8 JSON', str(ctx3.exception))

    def test_valid_json_ledger_works_and_rejects_sqlite_in_validate_helper(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jp = root / 'c04_acquisition_ledger.json'
            led = acq.SharedLedger(jp, run_id='c04-r1', max_attempts=50)
            self.assertEqual(led.summary()['schema'], 'c03-acquisition-ledger-v1')
            self.assertEqual(acq.validate_ledger_path(jp), jp)
            with self.assertRaises(ValueError):
                acq.validate_ledger_path(root / 'bw.sqlite3')

    def test_maybe_auto_prepare_c04_never_passes_sqlite_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad_settings = {
                'runs_dir': str(root / 'runs'),
                'state_dir': str(root / 'state'),
                'acquisition_ledger': str(root / 'state' / 'bandwidth_ledger.sqlite3'),
            }
            res = rs._maybe_auto_prepare_c04(bad_settings, 'research-x')
            self.assertEqual(res['status'], 'failed')
            self.assertIn('SQLite', res['error'])


class TestD02SourceTypePublication(unittest.TestCase):
    def test_register_and_recover_live_registry_emit_authoritative_source_type(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = int(time.time() * 1000)
            dec = now + 5000
            cut = dec - 4 * STEP_1H
            case, _ho, ho_sha = _make_case(root, cut)
            live_dir = root / 'live'
            t = _FakeTransport(dec - 1000)
            client = core.BoundedClient(t, max_attempts=20)
            ws = c04_workspace.C04Workspace(
                case, run_id='research-rc5-test', cutoff_ms=cut,
                handover_sha256=ho_sha, decision_ms=dec,
                native_client=client, live_output_dir=live_dir,
                live_clock=lambda: dec - 500,
                clock_mode='historical_fixed',
            )
            pb = ws.dispatch('live_price_and_bars', {'symbol': 'BTCUSDT', 'lane': '15m', 'limit': 4})
            h = pb['handle']
            reg = json.loads((live_dir / 'live_evidence_registry.json').read_text(encoding='utf-8'))
            self.assertEqual(reg[h]['source_type'], 'live_price_and_bars')
            self.assertEqual(reg[h]['tool'], 'live_price_and_bars')

            # Delete registry and verify recover_live_registry restores source_type from provenance
            (live_dir / 'live_evidence_registry.json').unlink()
            rebuilt = ws.recover_live_registry()
            self.assertEqual(rebuilt[h]['source_type'], 'live_price_and_bars')

            # Validate entry satisfies intelligence_state.py contract (non-empty source_type, valid sha256)
            state_doc = {
                'schema': ist.STATE_SCHEMA,
                'revision': 1,
                'run_id': 'research-rc5-test',
                'publication_status': 'published',
                'scope_executed': 'complete',
                'timestamps': {
                    'anchor_cutoff_ms': cut,
                    'decision_ms': dec,
                    'published_ms': dec,
                    'last_complete_cutoff_ms': cut,
                    'latest_live_observation_ms': dec - 500,
                },
                'evidence_registry': rebuilt,
                'benchmark_state': {'claims': [], 'decision_boundaries': []},
                'hypotheses': [],
                'continuation_recommendation': {
                    'monitoring_disclaimer': 'Invocation-driven only; no monitoring between runs.',
                },
            }
            ist.validate_intelligence_state(state_doc, runs_root=live_dir, require_disk_verification=True)

            # Confirm intelligence_state.py validation is NOT weakened: removing source_type still raises!
            broken = json.loads(json.dumps(state_doc))
            broken['evidence_registry'][h].pop('source_type')
            with self.assertRaises(ist.StateValidationError):
                ist.validate_intelligence_state(broken, runs_root=live_dir, require_disk_verification=True)


class TestD06CollectorV4Binding(unittest.TestCase):
    def test_bind_prefers_collector_v4_path_in_settings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v4_db = root / 'collector_v4.sqlite3'
            conn = sqlite3.connect(str(v4_db))
            conn.executescript("""
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta VALUES ('schema_version', '4');
                INSERT INTO meta VALUES ('generation', '1');
                CREATE TABLE manifests (shard INT, boot_id TEXT, universe_sha256 TEXT, metadata_epoch INT, updated_ms INT, body_json TEXT);
                CREATE TABLE flow_rows (shard INT);
                CREATE TABLE profile_rows (shard INT);
                CREATE TABLE gaps (resolved INT);
                CREATE TABLE quarantine_events (id INT);
                CREATE TABLE receipts (id INT);
            """)
            conn.commit()
            conn.close()

            import collector_evidence as ce
            binding = ce.bind(v4_db)
            self.assertEqual(binding['status'], 'v4_bound_readonly')
            self.assertTrue(binding['read_only'])
            self.assertEqual(Path(binding['db_path']).resolve(), v4_db.resolve())

            # Verify research_session.py resolves collector_v4_path before collector_cache_path
            src = (RUNTIME / 'research_session.py').read_text(encoding='utf-8')
            self.assertIn("if s.get('collector_v4_path'):", src)
            self.assertIn("collector_v4_path=(str(cp) if binding.get('status')=='v4_bound_readonly' else None)", src)


class TestD07LiveAdvancingChronology(unittest.TestCase):
    def test_live_advancing_accepts_newer_available_evidence_and_rejects_future(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_cut = 1_798_120_055_592
            init_dec = 1_798_121_394_591
            fetch_now = 1_798_121_903_993  # ~8.5m after init_dec (matches RC4 live run!)
            bar_obs = 1_798_120_799_999    # closed bar BEFORE init_dec!
            case, _ho, ho_sha = _make_case(root, base_cut)
            c04_dir = root / 'c04_run'
            live_dir = c04_dir / 'live'
            c04_dir.mkdir(parents=True)
            cfg_p = c04_dir / 'c04_config.json'
            cfg_p.write_text(json.dumps({
                'run_id': 'research-rc5-test',
                'cutoff_ms': base_cut,
                'anchor_cutoff_ms': base_cut,
                'decision_ms': init_dec,
                'initial_decision_ms': init_dec,
                'clock_mode': 'live_advancing',
            }), encoding='utf-8')

            ws = c04_workspace.C04Workspace(
                case, run_id='research-rc5-test', cutoff_ms=base_cut,
                handover_sha256=ho_sha, decision_ms=init_dec,
                live_output_dir=live_dir,
                live_clock=lambda: fetch_now,
                clock_mode='live_advancing',
                config_path=cfg_p,
            )
            # Legitimate live evidence retrieved at fetch_now with observation bar_obs <= fetch_now
            obj, entry, tinfo = ws._register_live_artifact(
                [{'symbol': 'APTUSDT', 'status': 'evaluated', 'last_close_ms': bar_obs}],
                'live_price_and_bars',
                symbol='APTUSDT', lane='15m',
                observed_ms=bar_obs, available_ms=fetch_now,
                allow_clock_advance=True,
            )
            self.assertEqual(entry['eligibility'], 'eligible_authoritative')
            self.assertTrue(entry['decision_context_advanced'])
            self.assertEqual(entry['anchor_cutoff_ms'], base_cut)
            self.assertEqual(entry['initial_decision_ms'], init_dec)
            self.assertEqual(entry['effective_decision_ms'], fetch_now)
            self.assertTrue(tinfo['eligible_at_decision'])

            # Persisted config monotonically advanced while preserving initial_decision_ms
            saved_cfg = json.loads(cfg_p.read_text(encoding='utf-8'))
            self.assertEqual(saved_cfg['decision_ms'], fetch_now)
            self.assertEqual(saved_cfg['initial_decision_ms'], init_dec)
            self.assertEqual(saved_cfg['anchor_cutoff_ms'], base_cut)

            # Genuinely future evidence (available_ms > wall_now) MUST remain rejected!
            _obj2, entry2, _t2 = ws._register_live_artifact(
                [{'symbol': 'ETHUSDT', 'status': 'evaluated'}],
                'live_price_and_bars',
                symbol='ETHUSDT', lane='15m',
                observed_ms=bar_obs, available_ms=fetch_now + 60_000,
                allow_clock_advance=True,
            )
            self.assertEqual(entry2['eligibility'], 'post_decision_unavailable')

    def test_historical_fixed_stays_strictly_frozen(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base_cut = 1_798_120_055_592
            init_dec = 1_798_121_394_591
            fetch_now = init_dec + 60_000
            case, _ho, ho_sha = _make_case(root, base_cut)
            ws = c04_workspace.C04Workspace(
                case, run_id='research-rc5-test', cutoff_ms=base_cut,
                handover_sha256=ho_sha, decision_ms=init_dec,
                live_output_dir=root / 'live_fixed',
                live_clock=lambda: fetch_now,
                clock_mode='historical_fixed',
            )
            _obj, entry, _t = ws._register_live_artifact(
                [{'symbol': 'APTUSDT', 'status': 'evaluated'}],
                'live_price_and_bars',
                symbol='APTUSDT', lane='15m',
                observed_ms=base_cut, available_ms=fetch_now,
                allow_clock_advance=True,
            )
            self.assertEqual(entry['eligibility'], 'post_decision_unavailable')
            self.assertFalse(entry['decision_context_advanced'])
            self.assertEqual(ws.decision_ms, init_dec)


class TestD12AtomicReplaceRetry(unittest.TestCase):
    def test_retries_transient_winerror5_and_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'src.tmp'
            dst = root / 'dst.csv'
            src.write_text('new', encoding='utf-8')
            dst.write_text('old', encoding='utf-8')
            calls = {'n': 0}
            real_replace = core.os.replace

            def flaky_replace(a, b):
                calls['n'] += 1
                if calls['n'] < 3:
                    err = PermissionError('access denied')
                    err.winerror = 5
                    raise err
                return real_replace(a, b)

            sleeps = []
            with mock.patch.object(core.os, 'replace', side_effect=flaky_replace):
                core.atomic_replace_with_retry(src, dst, max_attempts=5, base_delay_s=0.01, sleep=sleeps.append)
            self.assertEqual(calls['n'], 3)
            self.assertEqual(sleeps, [0.01, 0.02])
            self.assertEqual(dst.read_text(encoding='utf-8'), 'new')

    def test_exhausted_winerror5_preserves_existing_target_and_raises(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dst = root / 'PENGUUSDT_4h.csv'
            old_rows = _make_bars(1_700_000_000_000 - (1_700_000_000_000 % STEP_4H), STEP_4H, 3)
            core.save_klines_csv(dst, old_rows)
            before = dst.read_text(encoding='utf-8')

            def always_locked(a, b):
                err = OSError('sharing violation')
                err.winerror = 32
                raise err

            new_rows = _make_bars(1_700_000_000_000 - (1_700_000_000_000 % STEP_4H), STEP_4H, 5)
            with mock.patch.object(core.os, 'replace', side_effect=always_locked):
                with mock.patch.object(core.time, 'sleep', return_value=None):
                    with self.assertRaises(OSError):
                        core.save_klines_csv(dst, new_rows)
            # Existing valid file untouched!
            self.assertEqual(dst.read_text(encoding='utf-8'), before)


class TestD16NovelPythonCapability(unittest.TestCase):
    def test_unqualified_worker_reports_accurate_capabilities(self):
        res = rs.qualified_worker({})
        self.assertFalse(res['isolated_worker_qualified'])
        self.assertFalse(res['novel_python_enabled'])
        self.assertFalse(res['novel_python_required'])
        self.assertTrue(res['deterministic_tools_sufficient'])
        self.assertEqual(res['worker_status'], 'not_qualified')
        self.assertTrue(res.get('reason'))


class TestS31S32CachePersistenceAndReuse(unittest.TestCase):
    def test_read_compatible_bars_readonly_bounds_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing = mc.read_compatible_bars(root / 'nope.sqlite', 'BTCUSDT', '15m')
            self.assertEqual(missing['status'], 'missing')
            self.assertEqual(missing['rows'], [])

            db_path = root / 'market_cache_v2.sqlite'
            cache = mc.MarketCache(db_path)
            base_open = 1_700_000_000_000 - (1_700_000_000_000 % STEP_15M)
            bars = _make_bars(base_open, STEP_15M, 10)
            cache.upsert_klines('BTCUSDT', '15m', bars, contract_type='COIN', source='native', expected_depth=10)

            # Bounded by max_end_ms: never leaks bars closing after max_end_ms
            cut = bars[5]['ct']
            res = mc.read_compatible_bars(db_path, 'BTCUSDT', '15m', max_end_ms=cut, limit=10)
            self.assertEqual(res['status'], 'ok')
            self.assertEqual(res['bar_count'], 6)
            self.assertEqual(res['last_closed_ms'], cut)
            self.assertFalse(res['gap_detected'])

            # Alias works identically
            res_alias = mc.read_compatible_history(db_path, 'BTCUSDT', '15m', max_end_ms=cut, limit=3)
            self.assertEqual(res_alias['bar_count'], 3)

            # Incompatible lane returns clean status
            bad_lane = mc.read_compatible_bars(db_path, 'BTCUSDT', '5m')
            self.assertEqual(bad_lane['status'], 'incompatible')
            self.assertEqual(bad_lane['rows'], [])

            # Gap detection respected when require_contiguous=True
            gapped = [bars[0], bars[2]]
            cache.upsert_klines('GAPUSDT', '15m', gapped, contract_type='COIN', source='native', expected_depth=3)
            g_res = mc.read_compatible_bars(db_path, 'GAPUSDT', '15m', require_contiguous=True)
            self.assertEqual(g_res['status'], 'incompatible')
            self.assertTrue(g_res['gap_detected'])

            # §31 persistence across separate MarketCache instances + incremental fetch (no full re-download)
            fetched_ranges = []

            class _FakeCacheClient:
                stopped = False
                attempts = 0

                def get(self, path, params, tag=None):
                    self.attempts += 1
                    fetched_ranges.append((params['symbol'], params['interval'], params['startTime'], params['endTime']))
                    step = core.IV_MS[params['interval']]
                    rows = []
                    cur = params['startTime']
                    while cur <= params['endTime']:
                        rows.append([cur, '100', '101', '99', '100.5', '10', cur + step - 1, '1005', 10, '6', '603', '0'])
                        cur += step
                    return rows

            tax = {
                'eligible_coin': ['BTCUSDT'],
                'index_symbols': [],
                'eligible_all': ['BTCUSDT'],
                'metadata': {
                    'BTCUSDT': {
                        'symbol': 'BTCUSDT', 'contract_type': 'COIN', 'is_gold_rwa': False,
                        'onboardDate': 1_600_000_000_000, 'lifecycle_key': 'BTCUSDT:1600000000000',
                        'in_top50_turnover': True, 'exchange_status': 'TRADING',
                        'underlyingSubType': [],
                    }
                },
            }
            cache2 = mc.MarketCache(db_path)
            cut_next = bars[-1]['ct'] + 2 * STEP_15M
            cli = _FakeCacheClient()
            rep = mc.sync_cache_with_client(
                cache2, cli, tax, cut_next,
                symbols=['BTCUSDT'], include_1d_benchmarks=(),
                depths={'1d': 10, '4h': 10, '1h': 10, '15m': 10}, workers=1, mode='auto',
            )
            self.assertEqual(rep['ok_symbols'], 1)
            self.assertEqual(rep['lane_actions']['15m'].get('incremental'), 1)
            # Incremental 15m fetch must only ask for overlap + 2 new bars (3 bars, not full 10!)
            f15 = [x for x in fetched_ranges if x[1] == '15m']
            self.assertEqual(len(f15), 1)
            self.assertEqual((f15[0][3] - f15[0][2] + 1) // STEP_15M, 3)

    def test_metadata_disk_cache_ttl_and_atomic_write(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'funding_info_cache.json'
            t0 = 1_798_120_000_000
            self.assertIsNone(mc.read_cached_json_with_ttl(p, ttl_s=3600, now_ms=t0))
            payload = [{'symbol': 'BTCUSDT', 'fundingIntervalHours': 8}]
            mc.write_cached_json(
                p, payload, fetched_ms=t0,
                ttl_s=mc.METADATA_CACHE_TTLS_S['funding_info'],
                source='/fapi/v1/fundingInfo', cache_key='binance_usdm',
            )
            hit = mc.read_cached_json_with_ttl(p, ttl_s=3600, now_ms=t0 + 1800_000)
            self.assertIsNotNone(hit)
            self.assertEqual(hit['payload'], payload)
            self.assertEqual(hit['age_ms'], 1800_000)
            # Expired after TTL
            self.assertIsNone(mc.read_cached_json_with_ttl(p, ttl_s=3600, now_ms=t0 + 3601_000))
            # Corrupt cache falls back cleanly to None
            p.write_text('{bad json', encoding='utf-8')
            self.assertIsNone(mc.read_cached_json_with_ttl(p, ttl_s=3600, now_ms=t0))


class TestD15BandwidthAccounting(unittest.TestCase):
    def test_large_transfer_flushes_immediately_and_reconciles(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lp = root / 'c05_native.json'
            led = acq.SharedLedger(lp, run_id='c05-live', max_attempts=100)
            # 146 KB fundingInfo must flush immediately to survive abrupt restart
            led.record_transfer('binance_fapi_funding_5m', response_bytes=146_033, latency_ms=250.0)
            on_disk = json.loads(lp.read_text(encoding='utf-8'))
            self.assertEqual(on_disk['domains']['binance_fapi_funding_5m']['transfers'], 1)
            self.assertEqual(on_disk['domains']['binance_fapi_funding_5m']['bytes_rx'], 146_033)

            bw = se.DailyBandwidthLedger(root / 'bw.sqlite3')
            now = int(time.time() * 1000)
            bw.record_bytes(
                'native', 146_033, run_id='c05-live', dedup_key='funding_info:1',
                ts_ms=now, transport='rest', direction_scope='rx', note='c05_funding_info',
            )
            # Duplicate dedup_key must NOT double-count!
            bw.record_bytes(
                'native', 146_033, run_id='c05-live', dedup_key='funding_info:1',
                ts_ms=now, transport='rest', direction_scope='rx', note='c05_funding_info',
            )
            bw.record_bytes_buffered('native', 512, bytes_tx=128, run_id='c05-live', transport='ws', ts_ms=now, note='ws_tick')
            summary = bw.rolling_summary(now_ms=now + 1000)
            self.assertEqual(summary['native_rx_bytes'], 146_545)
            self.assertEqual(summary['native_tx_bytes'], 128)
            self.assertIn('native:rest', summary['by_source_transport'])
            self.assertIn('native:ws', summary['by_source_transport'])

            rec = se.reconcile_native_ledgers(led.summary(), summary)
            self.assertEqual(rec['status'], 'discrepancy_detected')
            self.assertEqual(rec['delta_sqlite_minus_json_bytes'], 512)


class TestD10CompactLiveV4Cards(unittest.TestCase):
    def test_live_v4_cards_compact_default_vs_full_detail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = int(time.time() * 1000)
            dec = now + 5000
            cut = dec - 4 * STEP_1H
            case, _ho, ho_sha = _make_case(root, cut)
            fake_db = root / 'v4.sqlite3'
            fake_db.write_bytes(b'')
            ws = c04_workspace.C04Workspace(
                case, run_id='research-rc5-test', cutoff_ms=cut,
                handover_sha256=ho_sha, decision_ms=dec,
                collector_v4_path=fake_db, live_output_dir=root / 'live',
                live_clock=lambda: dec - 100,
                clock_mode='historical_fixed',
            )
            many_intervals = [
                {'shard': 0, 'boot_id': 'b1', 'start_ms': cut - (i + 1) * 900_000, 'end_ms': cut - i * 900_000, 'status': 'complete'}
                for i in range(80)
            ]
            many_gaps = [
                {'shard': 0, 'lane': 'profile', 'start_ms': cut - (i + 10) * 900_000, 'end_ms': cut - (i + 9) * 900_000,
                 'reason': 'server_unavailable', 'detail': 'historical', 'recorded_ms': cut - 100_000, 'resolved': False}
                for i in range(35)
            ]
            cards = [
                {
                    'symbol': sym, 'status': 'insufficient', 'quality': 'partial', 'lane': 'profile',
                    'observation_end_ms': dec - 900_000, 'availability_ms': dec - 600_000,
                    'availability_known': True, 'availability_basis': 'receipt_timestamps',
                    'delta_fraction': [100, 500], 'vwap_price_display': 100.5,
                    'gaps_in_window': 35, 'shard_health': {'0': {'health': 'degraded_gaps'}},
                    'coverage_intervals': many_intervals, 'gaps': many_gaps,
                }
                for sym in ('ETHUSDT', 'HYPEUSDT', 'SUIUSDT', 'APTUSDT', 'XLMUSDT')
            ]
            with mock.patch('collector_v4.CollectorV4Reader.summarize_window', return_value=cards):
                compact = ws.dispatch('live_v4_cards', {
                    'symbols': [c['symbol'] for c in cards], 'lane': 'profile',
                    'start_ms': dec - 1800_000, 'end_ms': dec - 900_000,
                })
            self.assertEqual(compact['detail'], 'compact')
            self.assertIn('detail_hint', compact)
            c0 = compact['preview'][0]
            self.assertNotIn('coverage_intervals', c0)
            self.assertNotIn('gaps', c0)
            self.assertEqual(c0['coverage_summary']['interval_count'], 80)
            self.assertEqual(c0['gap_summary']['total_gaps'], 35)
            self.assertEqual(c0['gap_summary']['unresolved_gaps'], 35)
            self.assertEqual(c0['vwap_price_display'], 100.5)

            # Full raw arrays remain accessible via artifact(handle_id, full=True)
            full_art = ws.dispatch('artifact_unqualified', {'handle_id': compact['handle'], 'full': True})
            full_rows = full_art['data']['rows']
            self.assertEqual(len(full_rows[0]['coverage_intervals']), 80)
            self.assertEqual(len(full_rows[0]['gaps']), 35)

            compact_bytes = len(json.dumps(compact))
            full_bytes = len(json.dumps(cards))
            self.assertLess(compact_bytes, full_bytes // 5)


if __name__ == '__main__':
    unittest.main()
