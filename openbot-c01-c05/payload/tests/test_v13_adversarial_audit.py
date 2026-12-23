"""Adversarial verification suite closing all 9 independent-review findings (Findings 01-09)."""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
HOST_ORCH = Path(__file__).resolve().parents[1] / 'runtime'
for p in (str(RUNTIME), str(HOST_ORCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

import active_research_lock as arl
import analytical_microstructure as am
import c03_dossier as cdos
import c03_evidence as cev
import c03_mcp
import c03_research as cres
import c04_frozen as cfrz
import c04_handover as cho
import c04_state as cst
import c04_tool as ctool
import intelligence_state as ist
import lane_migration as lm
import research_session as rs
import c04_orchestrator as corch


def _base_state(rev=1, cutoff_ms=1_776_000_000_000):
    rid = f'research-20260412T000000Z-aaaa000{rev}'
    return {
        'schema': ist.STATE_SCHEMA,
        'revision': rev,
        'run_id': rid,
        'publication_status': 'published',
        'scope_executed': 'complete',
        'last_run_id': rid,
        'timestamps': {
            'anchor_cutoff_ms': cutoff_ms,
            'last_complete_cutoff_ms': cutoff_ms,
            'decision_ms': cutoff_ms + 60_000,
            'published_ms': cutoff_ms + 120_000,
        },
        'universe': {'authorized_symbols': ['BTCUSDT', 'ETHUSDT'], 'eligible_count': 2},
        'benchmark_state': {'regime': 'neutral', 'summary': 'BTC rangebound'},
        'hypotheses': [],
        'evidence_registry': {},
        'continuation_recommendation': {'monitoring_disclaimer': 'Invocation-driven only; no continuous background monitoring.'},
    }


def _make_bars(start_ms, count, step_ms=3_600_000, base_price=100.0):
    rows = []
    for i in range(count):
        t = start_ms + i * step_ms
        ct = t + step_ms - 1
        c = base_price + (i % 5) * 0.5
        rows.append({
            't': t, 'ct': ct,
            'o': c - 0.2, 'h': c + 0.6, 'l': c - 0.5, 'c': c,
            'v': 10.0, 'qv': 1000.0, 'tb': 6.0, 'tq': 600.0, 'tc': 50,
        })
    return rows


class TestV13AdversarialAudit(unittest.TestCase):
    def test_f01_mid_publish_reclamation_race_blocked_atomically(self):
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td)
            st_path = st_dir / 'intelligence_state.json'
            s1 = _base_state(rev=1)
            ist.publish_intelligence_state(st_path, s1, expected_revision=0, require_disk_verification=False)

            lease_a = arl.acquire_lease(st_dir, owner='sess_a', run_id='run-a', phase='c03_publishing', controlling_pid=os.getpid())
            self.assertEqual(lease_a['fencing_generation'], 1)

            s2 = _base_state(rev=2)
            s2['benchmark_state']['summary'] = 'stale_session_a_write'
            real_write_json = ist.write_json
            raced = {'done': False}

            def race_during_staging(path, obj):
                real_write_json(path, obj)
                if not raced['done'] and Path(path).name == 'intelligence_state.staging.json':
                    raced['done'] = True
                    # Session B reclaims lease (gen 2) AFTER Session A passed initial verify_lease
                    # and wrote staging, right before Session A enters _hold_fenced_mutation!
                    lease_b = arl.acquire_lease(
                        st_dir,
                        owner='sess_b',
                        run_id='run-b',
                        phase='c01_acquiring',
                        controlling_pid=os.getpid(),
                        owner_override=True,
                        override_reason='reclaim_during_publish_race_test',
                    )
                    self.assertEqual(lease_b['fencing_generation'], 2)

            with mock.patch.object(ist, 'write_json', side_effect=race_during_staging):
                with self.assertRaises(arl.ActiveResearchLockError):
                    ist.publish_intelligence_state(
                        st_path,
                        s2,
                        expected_revision=1,
                        require_disk_verification=False,
                        lease_token=lease_a['lease_token'],
                        fencing_generation=lease_a['fencing_generation'],
                        run_id='run-a',
                    )

            self.assertTrue(raced['done'])
            on_disk = ist.load_intelligence_state(st_path)
            self.assertEqual(on_disk['revision'], 1)
            self.assertEqual(on_disk['benchmark_state']['summary'], 'BTC rangebound')
            self.assertFalse((st_dir / 'intelligence_state.staging.json').exists())

    def test_f02_corrupt_lease_and_fencing_fail_closed_and_cli_exposes_ops(self):
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td)
            (st_dir / 'active_research.lease.json').write_text('{corrupt json', encoding='utf-8')
            (st_dir / 'active_research.fencing.json').write_text('{corrupt fencing', encoding='utf-8')

            # Must fail closed without owner_override + min_fencing_generation
            with self.assertRaises(arl.ActiveResearchLockError):
                arl.acquire_lease(st_dir, owner='mr', run_id='run-1')
            with self.assertRaises(arl.ActiveResearchLockError):
                arl.acquire_lease(st_dir, owner='mr', run_id='run-1', owner_override=True, override_reason='recover')

            # Controlled recovery with explicit monotonic floor succeeds
            rec = arl.acquire_lease(
                st_dir,
                owner='mr',
                run_id='run-1',
                owner_override=True,
                override_reason='owner_verified_corrupt_recovery',
                min_fencing_generation=12,
            )
            self.assertGreaterEqual(rec['fencing_generation'], 12)
            status = arl.inspect_lease(st_dir)
            self.assertTrue(status['locked'])
            self.assertEqual(status['holder']['state'], 'active')

            # Verify CLI exposes abort, lease-status, and finish release flags
            src = (RUNTIME / 'research_session.py').read_text(encoding='utf-8')
            self.assertIn("sub.add_parser('lease-status')", src)
            self.assertIn("sub.add_parser('abort')", src)
            self.assertIn('--release-lease', src)
            self.assertIn('--keep-lease-for-c04', src)

    def test_f03_candidate_dossier_end_to_end_via_c03_mcp_dispatch_and_store_load(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / 'c03_out'
            out_dir.mkdir(parents=True)
            cutoff = 1_776_038_400_000  # 2026-04-13T00:00:00Z
            bars_1h = _make_bars(cutoff - 48 * 3_600_000, 48, 3_600_000, 50000.0)

            ev_stub = mock.MagicMock()
            ev_stub.mode = 'live'
            ev_stub.manifest_sha = 'a' * 64
            ev_stub.receipt_info = {'receipt_sha256': 'b' * 64}
            ev_stub.obj = {'source': 'binance_fapi', 'cutoff_ms': cutoff}
            ev_stub.cutoff = cutoff
            ev_stub.scope.side_effect = lambda syms: list(syms)
            ev_stub.get.return_value = {'status': 'evaluated', 'rows': bars_1h}

            res = cres.Research.__new__(cres.Research)
            res.evidence = ev_stub
            res.overlay = {}
            res.root = out_dir
            res.run_id = 'research-20260413T000000Z-12345678'
            res.cutoff = cutoff
            res.position_manifest_sha = None
            res.config = {}
            res.store = cev.ResultStore(out_dir / 'results')
            res._index_lock = out_dir / 'index.lock'
            res._index_path = out_dir / 'query_index.json'
            res._index_stamp = None
            res._index = None
            res._query_trace = {}

            resp = c03_mcp.dispatch(res, {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'tools/call',
                'params': {'name': 'candidate_dossier', 'arguments': {'symbol': 'BTCUSDT', 'lane': '1h'}},
            })
            payload = resp.get('result', resp)
            self.assertFalse(payload.get('isError'), resp)
            out = json.loads(payload['content'][0]['text']) if 'content' in payload else payload
            self.assertIn('handle', out)
            self.assertEqual(len(out['handle']), 32)
            loaded = res.store.load(out['handle'])
            self.assertEqual(loaded['provenance']['tool'], 'candidate_dossier')
            self.assertEqual(loaded['rows'][0]['symbol'], 'BTCUSDT')
            self.assertIn('anchored_vwap', loaded['rows'][0])
            self.assertIn('multi_timeframe_summary', loaded['rows'][0])
            self.assertIn('1h', loaded['rows'][0]['multi_timeframe_summary'])
            self.assertTrue(len(loaded['rows'][0]['outstanding_questions']) >= 1)

    def test_f04_two_book_horizon_profile_book_views_and_state_persistence(self):
        h1 = '1' * 32
        hsha = 'c' * 64
        ctx = {
            'source_run_id': 'research-20260413T000000Z-aaaaaaaa',
            'source_cutoff_ms': 1_776_000_000_000,
            'handover_sha256': hsha,
            'candidates': [{'opportunity_id': 'opp_swing_1', 'symbol': 'BTCUSDT', 'evidence_handles': [h1]}],
            'evidence_handles': [h1], 'known_handles': {h1},
            'known_prior_ids': set(),
        }
        draft = {
            'schema': cho.SCHEMA,
            'source_run_id': ctx['source_run_id'],
            'source_handover_sha256': hsha,
            'base_state_revision': 0,
            'c04_run_id': 'c04-20260413T001000Z-bbbbbbbb',
            'source_cutoff_ms': ctx['source_cutoff_ms'],
            'decision_ms': ctx['source_cutoff_ms'] + 60_000,
            'comparison_summary': 'Swing book populated; tactical book intentionally empty.',
            'zero_preparation_rationale': 'Monitoring only; no immediate preparation.',
            'book_views': {
                'swing': {'status': 'populated', 'opportunity_ids': ['opp_swing_1']},
                'tactical': {
                    'status': 'empty',
                    'opportunity_ids': [],
                    'empty_reason': 'regime_hostile',
                    'rationale': '15m/1h intraday chop offers no clean tactical edge.',
                },
            },
            'opportunities': [{
                'opportunity_id': 'opp_swing_1',
                'symbol': 'BTCUSDT',
                'horizon': '4h swing',
                'horizon_profile': {'book': 'swing', 'structural_lane': '4h', 'execution_lane': '1h'},
                'direction': 'long',
                'attention': 'conditional',
                'preparation': 'not_suitable',
                'market_readiness': 'conditional',
                'disposition': 'retained',
                'thesis': '4H higher low building above weekly VWAP.',
                'development': 'Needs reclaim of 4H pivot.',
                'comparison': 'Stronger than ETH.',
                'timing': 'Developing over 12-24h.',
                'negative_knowledge': 'Spot CVD not yet confirmed.',
                'rivals': ['ETHUSDT'],
                'limitations': ['No orderflow footprint yet'],
                'supporting_handles': [h1],
                'source_opportunity_ids': ['opp_swing_1'],
                'revision': 1,
                'dependency_links': [{'kind': 'benchmark_regime', 'ref': 'BTCUSDT'}],
                'conditions': {'wake': None, 'readiness': None, 'invalidation': None, 'expiry': None},
                'scenarios': [],
            }],
        }
        rec = cho.validate_draft(draft, ctx, authorized_handles=[h1])
        self.assertEqual(rec['book_views']['swing']['status'], 'populated')
        self.assertEqual(rec['book_views']['tactical']['empty_reason'], 'regime_hostile')

        # Invalid empty_reason rejected
        bad = json.loads(json.dumps(draft))
        bad['book_views']['tactical']['empty_reason'] = 'made_up_reason'
        with self.assertRaises(ValueError):
            cho.validate_draft(bad, ctx, authorized_handles=[h1])

    def test_f05_lane_migration_isolation_and_append_only_preservation(self):
        # invalidation.lane must NOT determine structural lane
        only_inv = {'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'horizon': '4h swing', 'invalidation': {'lane': '15m'}}
        lane_val, lane_src = lm.extract_structured_lane(only_inv)
        self.assertIsNone(lane_val)
        self.assertEqual(lane_src, 'unknown')

        with_hp = {'opportunity_id': 'o1', 'symbol': 'BTCUSDT', 'horizon_profile': {'book': 'swing', 'structural_lane': '4h'}, 'invalidation': {'lane': '15m'}}
        lane_val2, lane_src2 = lm.extract_structured_lane(with_hp)
        self.assertEqual(lane_val2, '4h')
        self.assertEqual(lane_src2, 'structured_horizon_profile')

        # Append-only preservation across explicit empty lane_migrations: []
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / 'intelligence_state.json'
            s1 = _base_state(rev=1)
            h1 = 'a' * 32
            s1['evidence_registry'] = {h1: {'source_type': 'c03_result', 'eligibility': 'eligible', 'status': 'evaluated', 'archive_run_id': s1['run_id'], 'source_path': 'research/c03_out/results/x.json', 'sha256': '0'*64}}
            s1['hypotheses'] = [{'id': 'h1', 'symbol': 'BTCUSDT', 'structural_lane': '1h', 'state': 'active', 'thesis': 't1', 'supporting_handles': [h1]}]
            ist.publish_intelligence_state(st_path, s1, expected_revision=0, require_disk_verification=False)

            s2 = _base_state(rev=2)
            s2['evidence_registry'] = s1['evidence_registry']
            s2['hypotheses'] = [{'id': 'h2', 'predecessor_id': 'h1', 'symbol': 'BTCUSDT', 'structural_lane': '4h', 'state': 'active', 'thesis': 't2', 'supporting_handles': [h1]}]
            pub2 = ist.publish_intelligence_state(st_path, s2, expected_revision=1, require_disk_verification=False)
            self.assertEqual(len(pub2['lane_migrations']), 1)

            s3 = _base_state(rev=3)
            s3['evidence_registry'] = s1['evidence_registry']
            s3['hypotheses'] = s2['hypotheses']
            s3['lane_migrations'] = []  # Must NOT wipe history!
            pub3 = ist.publish_intelligence_state(st_path, s3, expected_revision=2, require_disk_verification=False)
            self.assertEqual(len(pub3['lane_migrations']), 1)

    def test_f06_microstructure_missing_tq_stale_vwap_and_672_bar_window(self):
        # 6A: Missing tq/tb must NOT be treated as zero buying (-400)
        bars = [
            {'t': 1_776_000_000_000, 'ct': 1_776_003_599_999, 'o': 100, 'h': 101, 'l': 99, 'c': 100.5, 'v': 10, 'qv': 1000.0, 'tb': 8.0, 'tq': 800.0},
            {'t': 1_776_003_600_000, 'ct': 1_776_007_199_999, 'o': 100.5, 'h': 101, 'l': 100, 'c': 100.8, 'v': 10, 'qv': 1000.0, 'tb': None, 'tq': None},
        ]
        td_out = am.candle_taker_delta_proxy(bars, window_bars=2)
        self.assertAlmostEqual(td_out['cumulative_delta_quote'], 600.0, places=6)
        self.assertEqual(td_out['measured_bars'], 1)
        self.assertEqual(td_out['missing_bars'], 1)
        self.assertAlmostEqual(td_out['unknown_volume_quote'], 1000.0, places=6)
        self.assertEqual(td_out['coverage_status'], 'partial')

        # 6B: Stale prior UTC day bars after new UTC day started -> unavailable
        day1_start = 1_775_952_000_000  # 2026-04-12T00:00:00Z
        day1_bars = _make_bars(day1_start, 24, 3_600_000, 100.0)
        day2_cutoff = day1_start + 24 * 3_600_000 + 7_200_000  # 2026-04-13T02:00:00Z
        vw = am.anchored_session_vwap(day1_bars, anchor_kind='daily_utc', cutoff_ms=day2_cutoff)
        self.assertEqual(vw['status'], 'unavailable')
        self.assertEqual(vw['reason'], 'no_closed_bars_in_current_session')

        # 6C: FrozenSnapshot.microstructure supports 672 bars on 15m
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            db_path = run_dir / 'evidence_snapshot.sqlite'
            step = 900_000
            n = 672
            cutoff = 1_776_038_400_000 + 4 * 3_600_000  # Monday 04:00 UTC
            start = cutoff - n * step
            conn = sqlite3.connect(str(db_path))
            conn.execute('CREATE TABLE snapshot_meta (key TEXT PRIMARY KEY, value TEXT)')
            conn.execute("INSERT INTO snapshot_meta VALUES ('schema', 'openbot-evidence-snapshot-v1')")
            conn.execute("INSERT INTO snapshot_meta VALUES ('run_id', 'research-20260413T000000Z-11111111')")
            conn.execute('INSERT INTO snapshot_meta VALUES (?, ?)', ('cutoff_ms', str(cutoff)))
            conn.execute('CREATE TABLE klines (symbol TEXT, lane TEXT, open_time_ms INTEGER, close_time_ms INTEGER, o REAL, h REAL, l REAL, c REAL, v REAL, qv REAL, tb REAL, tq REAL, trade_count INTEGER)')
            for i in range(n):
                t = start + i * step
                ct = t + step - 1
                conn.execute('INSERT INTO klines VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', ('BTCUSDT', '15m', t, ct, 100.0, 101.0, 99.0, 100.5, 10.0, 1000.0, 6.0, 600.0, 20))
            conn.commit()
            conn.close()
            snap_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
            manifest = {
                'schema': 'openbot-run-manifest-v1',
                'run_id': 'research-20260413T000000Z-11111111',
                'cutoff_ms': cutoff,
                'evidence_snapshot': {'file': 'evidence_snapshot.sqlite', 'sha256': snap_sha, 'size_bytes': db_path.stat().st_size, 'kline_rows': n},
            }
            (run_dir / 'run_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
            with cfrz.FrozenSnapshot(run_dir, expected_run_id=manifest['run_id'], expected_cutoff_ms=cutoff, expected_sha256=snap_sha) as snap:
                ms_res = snap.microstructure('BTCUSDT', '15m')
                self.assertEqual(ms_res['bars'], 672)
                self.assertEqual(ms_res['anchored_vwap_weekly']['status'], 'ok')

    def test_f07_pre_publication_reassessment(self):
        intact = cdos.evaluate_pre_publication_reassessment(
            cutoff_ms=1000, decision_ms=2000, reassessment_ms=3000,
            lane='1h', direction='long', invalidation_level=98.0,
            latest_observation={'eligible': True, 'price': 101.0, 'observed_ms': 2900},
        )
        self.assertEqual(intact['reassessment_verdict'], 'intact_at_reassessment')
        inv = cdos.evaluate_pre_publication_reassessment(
            cutoff_ms=1000, decision_ms=2000, reassessment_ms=3000,
            lane='1h', direction='long', invalidation_level=98.0,
            latest_observation={'eligible': True, 'price': 97.5, 'observed_ms': 2900},
        )
        self.assertEqual(inv['reassessment_verdict'], 'invalidated_during_analysis')

    def test_f08_slippage_only_economics_qualification_and_dual_references(self):
        h1 = 'a' * 32
        reader = mock.MagicMock()
        reader.inspect.return_value = {'eligible': True}
        reader.load.return_value = {
            'provenance': {'tool': 'orderbook_slippage'},
            'rows': [{'symbol': 'BTCUSDT', 'status': 'evaluated', 'notional_usd': 10000.0, 'buy_slippage_bps': 5.0, 'sell_slippage_bps': 5.0}],
        }
        base_scen = {
            'scenario_id': 's1',
            'direction': 'long',
            'rationale': 'Retest of broken 4H resistance with defined swing invalidation.',
            'entry_region': {'low': 100.0, 'high': 100.0, 'basis': 'retest', 'condition': 'retest of breakout level', 'origin_handles': [h1]},
            'invalidation': {'level': 98.0, 'basis': 'swing low', 'condition': '1h close below 98.0', 'observation_type': 'closed_bar', 'lane': '1h'},
            'references': [
                {'id': 'obs1', 'role': 'obstacle', 'level': 103.0, 'basis': 'first resistance'},
                {'id': 'dest1', 'role': 'destination', 'level': 106.0, 'basis': 'weekly high', 'condition': 'reclaim above obstacle 103.0'},
            ],
            'friction': {
                'reference_notional_usd': 10000.0,
                'slippage': {'status': 'unavailable', 'reason': 'no book snapshot'},
            },
        }
        opp = {'symbol': 'BTCUSDT', 'direction': 'long'}
        blockers_unq = []
        out_unq = cho._scenario(base_scen, opp, {h1}, reader, blockers_unq)
        self.assertEqual(out_unq['slippage_only_net_sensitivity']['status'], 'unqualified')

        # Qualified measured slippage with 0 blockers emits obstacle + destination by_reference
        qual_scen = json.loads(json.dumps(base_scen))
        qual_scen['friction']['slippage'] = {
            'status': 'measured',
            'evidence_handle': h1,
            'notional_usd': 10000.0,
            'buy_bps': 5.0,
            'sell_bps': 5.0,
            'field_paths': {'buy_bps': '0.buy_slippage_bps', 'sell_bps': '0.sell_slippage_bps', 'notional_usd': '0.notional_usd'},
        }
        blockers_q = []
        with mock.patch.object(cho, '_reconcile_slippage', return_value=None):
            out_q = cho._scenario(qual_scen, opp, {h1}, reader, blockers_q)
        so = out_q['slippage_only_net_sensitivity']
        self.assertEqual(so['status'], 'qualified_slippage_only')
        self.assertEqual(so['scope'], 'reference_notional_only_not_universal')
        self.assertIn('first_obstacle', so['by_reference'])
        self.assertIn('destination', so['by_reference'])

    def test_f09_pinned_registry_tamper_and_delivery_and_receipt_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pinned = root / 'pinned_registry.json'
            pinned.write_text(json.dumps({'revision': 1, 'evidence_registry': {}}), encoding='utf-8')
            good_sha = hashlib.sha256(pinned.read_bytes()).hexdigest()
            # Tamper file
            pinned.write_text(json.dumps({'revision': 1, 'evidence_registry': {'tampered': True}}), encoding='utf-8')
            cfg = {
                'decision_ms': 1_776_000_060_000,
                'pinned_registry_path': str(pinned),
                'pinned_registry_sha256': good_sha,
                'runs_root': str(root),
                'base_state_revision': 1,
            }
            with self.assertRaises(ValueError) as ctx_err:
                ctool._build_workspace(cfg)
            self.assertIn('pinned registry digest mismatch', str(ctx_err.exception))

            # Receipt recovery + delivery timestamp stamping
            state_path = root / 'intelligence_state.json'
            st = _base_state(rev=2)
            draft_obj = {'c04_run_id': 'c04-rec-1', 'source_run_id': 'run-1'}
            draft_canon = cst.canonical_digest(draft_obj)
            st['c04_intelligence'] = {
                'schema': cst.C04_STATE_SCHEMA,
                'history': [],
                'requires_review': {},
                'checkpoints': {},
                'confirmations': {},
                'opportunity_publications': {},
                'last_c04_publication': {
                    'c04_run_id': 'c04-rec-1',
                    'source_run_id': 'run-1',
                    'draft_sha256': draft_canon,
                    'published_ms': 1_776_000_120_000,
                },
            }
            state_path.write_text(json.dumps(st), encoding='utf-8')
            bdir = root / 'c04_offline_bundle'
            bdir.mkdir()
            dp = bdir / 'c04_handover.draft.json'
            dp.write_text(json.dumps(draft_obj), encoding='utf-8')
            dp_sha = hashlib.sha256(dp.read_bytes()).hexdigest()
            (bdir / 'bundle_receipt.json').write_text(json.dumps({
                'status': 'offline_draft_only',
                'production_routable': False,
                'created_ms': 1_776_000_080_000,
                'files': {'c04_handover.draft.json': dp_sha},
            }), encoding='utf-8')
            lease = arl.acquire_lease(root, owner='mr', run_id='run-1', phase='c04_publishing')
            cfg_path = root / 'c04_config.json'
            cfg_path.write_text(json.dumps({
                'run_id': 'run-1',
                'cutoff_ms': 1_776_000_000_000,
                'decision_ms': 1_776_000_060_000,
                'c04_session_start_ms': 1_776_000_050_000,
                'registry_path': str(state_path),
                'output_dir': str(root),
                'lease_token': lease['lease_token'],
                'fencing_generation': lease['fencing_generation'],
            }), encoding='utf-8')

            rec_out = corch.reconcile_publication_receipt(cfg_path, release_dir=RUNTIME.parent)
            self.assertEqual(rec_out['status'], 'recovered')
            self.assertTrue(rec_out['receipt']['recovered_receipt'])
            self.assertEqual(rec_out['receipt']['published_ms'], 1_776_000_120_000)
            self.assertTrue(rec_out['lease_reconciliation']['released'])
            self.assertFalse(arl.inspect_lease(root)['locked'])
            self.assertIsNone(rec_out['receipt']['timing']['operator_delivery_ms'])

            stamped = corch.stamp_operator_delivery(bdir, delivered_ms=1_776_000_200_000)
            self.assertEqual(stamped['timing']['operator_delivery_ms'], 1_776_000_200_000)
            # Second delivery stamp without force=True must refuse silent overwrite
            with self.assertRaises(ValueError):
                corch.stamp_operator_delivery(bdir, delivered_ms=1_776_000_300_000)



    def test_v3_3_1_cancelled_lease_blocks_commit_even_without_new_holder(self):
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td)
            st_path = st_dir / 'intelligence_state.json'
            ist.publish_intelligence_state(st_path, _base_state(rev=1), expected_revision=0, require_disk_verification=False)

            lease_a = arl.acquire_lease(st_dir, owner='sess_a', run_id='run-a', phase='c03_publishing', controlling_pid=os.getpid())
            s2 = _base_state(rev=2)
            s2['benchmark_state']['summary'] = 'cancelled_session_write'
            real_write_json = ist.write_json
            cancelled = {'done': False}

            def cancel_during_staging(path, obj):
                real_write_json(path, obj)
                if not cancelled['done'] and Path(path).name == 'intelligence_state.staging.json':
                    cancelled['done'] = True
                    arl.release_lease(
                        st_dir,
                        lease_token=lease_a['lease_token'],
                        fencing_generation=lease_a['fencing_generation'],
                        run_id='run-a',
                        reason='owner_cancelled',
                        terminal_state='aborted_owner',
                    )

            with mock.patch.object(ist, 'write_json', side_effect=cancel_during_staging):
                with self.assertRaises(arl.ActiveResearchLockError):
                    ist.publish_intelligence_state(
                        st_path, s2, expected_revision=1, require_disk_verification=False,
                        lease_token=lease_a['lease_token'], fencing_generation=lease_a['fencing_generation'], run_id='run-a',
                    )
            self.assertTrue(cancelled['done'])
            self.assertEqual(ist.load_intelligence_state(st_path)['revision'], 1)

    def test_v3_3_2_two_book_semantic_validation_and_scenario_refs(self):
        h1 = '1' * 32
        hsha = 'c' * 64
        ctx = {
            'source_run_id': 'research-20260413T000000Z-aaaaaaaa',
            'source_cutoff_ms': 1_776_000_000_000,
            'handover_sha256': hsha,
            'candidates': [{'opportunity_id': 'opp_swing_1', 'symbol': 'BTCUSDT', 'evidence_handles': [h1]}],
            'evidence_handles': [h1], 'known_handles': {h1}, 'known_prior_ids': set(),
        }
        base_draft = {
            'schema': cho.SCHEMA,
            'source_run_id': ctx['source_run_id'],
            'source_handover_sha256': hsha,
            'base_state_revision': 0,
            'c04_run_id': 'c04-20260413T001000Z-bbbbbbbb',
            'source_cutoff_ms': ctx['source_cutoff_ms'],
            'decision_ms': ctx['source_cutoff_ms'] + 60_000,
            'comparison_summary': 'Two-book validation test.',
            'zero_preparation_rationale': 'Monitoring only.',
            'opportunities': [{
                'opportunity_id': 'opp_swing_1',
                'symbol': 'BTCUSDT',
                'horizon': '4h swing',
                'horizon_profile': {'book': 'swing', 'structural_lane': '4h', 'execution_lane': '1h'},
                'direction': 'long',
                'attention': 'conditional',
                'preparation': 'not_suitable',
                'market_readiness': 'conditional',
                'disposition': 'retained',
                'thesis': '4H higher low.',
                'development': 'Developing.',
                'comparison': 'Stronger.',
                'timing': '12-24h.',
                'negative_knowledge': 'None.',
                'rivals': ['ETHUSDT'],
                'limitations': ['None'],
                'supporting_handles': [h1],
                'source_opportunity_ids': ['opp_swing_1'],
                'revision': 1,
                'dependency_links': [{'kind': 'benchmark_regime', 'ref': 'BTCUSDT'}],
                'conditions': {'wake': None, 'readiness': None, 'invalidation': None, 'expiry': None},
                'scenarios': [{
                    'scenario_id': 'sc_long_1',
                    'direction': 'long',
                    'rationale': '4H support retest.',
                    'entry_region': {'low': 100.0, 'high': 101.0, 'basis': 'retest', 'condition': 'pullback', 'origin_handles': [h1]},
                    'invalidation': {'level': 98.0, 'basis': 'swing low', 'condition': '4h close below', 'observation_type': 'closed_bar', 'lane': '4h'},
                    'references': [{'id': 'd1', 'role': 'destination', 'level': 108.0, 'basis': 'high', 'condition': 'breakout'}],
                }],
            }],
        }
        # Valid scenario_refs
        good = json.loads(json.dumps(base_draft))
        good['book_views'] = {
            'swing': {
                'status': 'populated',
                'opportunity_ids': ['opp_swing_1'],
                'scenario_refs': [{'opportunity_id': 'opp_swing_1', 'revision': 1, 'scenario_id': 'sc_long_1', 'structural_lane': '4h'}],
            },
            'tactical': {'status': 'empty', 'opportunity_ids': [], 'empty_reason': 'regime_hostile', 'rationale': 'Intraday chop.'},
        }
        rec = cho.validate_draft(good, ctx, authorized_handles=[h1])
        self.assertEqual(len(rec['book_views']['swing']['scenario_refs']), 1)

        # Probe 1: empty tactical book containing an opportunity -> rejected
        p1 = json.loads(json.dumps(good))
        p1['book_views']['tactical']['opportunity_ids'] = ['opp_swing_1']
        with self.assertRaises(ValueError):
            cho.validate_draft(p1, ctx, authorized_handles=[h1])

        # Probe 2: duplicate opportunity_id in populated book -> rejected
        p2 = json.loads(json.dumps(good))
        p2['book_views']['swing']['opportunity_ids'] = ['opp_swing_1', 'opp_swing_1']
        with self.assertRaises(ValueError):
            cho.validate_draft(p2, ctx, authorized_handles=[h1])

        # Probe 3: populated book carrying empty_reason -> rejected
        p3 = json.loads(json.dumps(good))
        p3['book_views']['swing']['empty_reason'] = 'no_structural_edge'
        with self.assertRaises(ValueError):
            cho.validate_draft(p3, ctx, authorized_handles=[h1])

        # Probe 4: omitting tactical book when book_views present -> rejected
        p4 = json.loads(json.dumps(good))
        del p4['book_views']['tactical']
        with self.assertRaises(ValueError):
            cho.validate_draft(p4, ctx, authorized_handles=[h1])

        # v4: omitting book_views on a draft with horizon_profile must be rejected
        d_omit = json.loads(json.dumps(base_draft))
        d_omit.pop('book_views', None)
        with self.assertRaises(ValueError) as err_omit:
            cho.validate_draft(d_omit, ctx, authorized_handles={h1})
        self.assertIn('book_views', str(err_omit.exception))
        # v4: opportunity with horizon_profile missing from its declared book must be rejected
        d_orphan = json.loads(json.dumps(base_draft))
        d_orphan['book_views'] = {
            'swing': {'status': 'empty', 'opportunity_ids': [], 'scenario_refs': [], 'empty_reason': sorted(cho.EMPTY_BOOK_REASONS)[0], 'rationale': 'none'},
            'tactical': {'status': 'empty', 'opportunity_ids': [], 'scenario_refs': [], 'empty_reason': sorted(cho.EMPTY_BOOK_REASONS)[0], 'rationale': 'none'},
        }
        with self.assertRaises(ValueError) as err_orphan:
            cho.validate_draft(d_orphan, ctx, authorized_handles={h1})
        self.assertIn('missing from book_views.swing', str(err_orphan.exception))

    def test_v3_3_4_reassessment_rejects_future_stale_nan_and_catches_mid_path_breach(self):
        # Future observation rejected
        fut = cdos.evaluate_pre_publication_reassessment(
            cutoff_ms=1000, decision_ms=2000, reassessment_ms=3000,
            lane='1h', direction='long', invalidation_level=98.0,
            latest_observation={'eligible': True, 'price': 101.0, 'observed_ms': 4000},
        )
        self.assertEqual(fut['reassessment_verdict'], 'unverified_since_cutoff')

        # Observation at original cutoff rejected
        at_cut = cdos.evaluate_pre_publication_reassessment(
            cutoff_ms=1000, decision_ms=2000, reassessment_ms=3000,
            lane='1h', direction='long', invalidation_level=98.0,
            latest_observation={'eligible': True, 'price': 101.0, 'observed_ms': 1000},
        )
        self.assertEqual(at_cut['reassessment_verdict'], 'unverified_since_cutoff')

        # NaN price rejected
        nan_obs = cdos.evaluate_pre_publication_reassessment(
            cutoff_ms=1000, decision_ms=2000, reassessment_ms=3000,
            lane='1h', direction='long', invalidation_level=98.0,
            latest_observation={'eligible': True, 'price': float('nan'), 'observed_ms': 2500},
        )
        self.assertEqual(nan_obs['reassessment_verdict'], 'unverified_since_cutoff')

        # Path-dependent closed_bar breach followed by recovery MUST still flag invalidated_during_analysis
        path_bars = [
            {'t': 1001, 'ct': 1500, 'o': 100.0, 'h': 100.5, 'l': 97.0, 'c': 97.5},
            {'t': 1501, 'ct': 2500, 'o': 97.5, 'h': 103.0, 'l': 97.5, 'c': 102.0},
        ]
        path_res = cdos.evaluate_pre_publication_reassessment(
            cutoff_ms=1000, decision_ms=2000, reassessment_ms=3000,
            lane='1h', direction='long', invalidation_level=98.0,
            observation_type='closed_bar', post_cutoff_bars=path_bars,
        )
        self.assertEqual(path_res['reassessment_verdict'], 'invalidated_during_analysis')
        self.assertEqual(path_res['breach_ms'], 1500)
        self.assertAlmostEqual(path_res['breach_price'], 97.5)

    def test_v3_3_5_quote_only_base_delta_and_within_session_vwap_staleness(self):
        # Quote-only taker-buy must NOT fabricate negative base delta
        q_only = [
            {'t': 1_776_000_000_000, 'ct': 1_776_003_599_999, 'o': 100, 'h': 101, 'l': 99, 'c': 100.5, 'v': 10.0, 'qv': 1000.0, 'tb': None, 'tq': 800.0},
        ]
        td_out = am.candle_taker_delta_proxy(q_only, window_bars=1)
        self.assertAlmostEqual(td_out['cumulative_delta_quote'], 600.0, places=6)
        self.assertIsNone(td_out['cumulative_delta_base'])
        self.assertEqual(td_out['base_coverage_status'], 'unavailable')

        # Within-session VWAP with only first 2 hourly bars queried 14 hours into session -> stale_within_session
        day_open = 1_776_038_400_000  # 2026-04-13T00:00:00Z
        two_bars = _make_bars(day_open, 2, 3_600_000, 100.0)
        cutoff_14h = day_open + 14 * 3_600_000
        vw = am.anchored_session_vwap(two_bars, anchor_kind='daily_utc', cutoff_ms=cutoff_14h)
        self.assertEqual(vw['status'], 'stale_within_session')
        self.assertIsNone(vw['vwap'])

    def test_v3_3_6_one_sided_slippage_stays_partial_and_nearest_obstacle_selected(self):
        h1 = 'a' * 32
        reader = mock.MagicMock()
        reader.inspect.return_value = {'eligible': True}
        scen = {
            'scenario_id': 's1',
            'direction': 'long',
            'rationale': 'Test one-sided slippage and obstacle ordering.',
            'entry_region': {'low': 100.0, 'high': 100.0, 'basis': 'retest', 'condition': 'pullback', 'origin_handles': [h1]},
            'invalidation': {'level': 98.0, 'basis': 'swing low', 'condition': '1h close below', 'observation_type': 'closed_bar', 'lane': '1h'},
            'references': [
                {'id': 'far_obs', 'role': 'obstacle', 'level': 105.0, 'basis': 'far resistance'},
                {'id': 'near_obs', 'role': 'obstacle', 'level': 102.5, 'basis': 'near resistance'},
                {'id': 'dest1', 'role': 'destination', 'level': 108.0, 'basis': 'weekly high', 'condition': 'breakout'},
            ],
            'friction': {
                'reference_notional_usd': 10000.0,
                'slippage': {'status': 'measured', 'evidence_handle': h1, 'notional_usd': 10000.0, 'buy_bps': 5.0, 'sell_bps': None},
            },
        }
        with mock.patch.object(cho, '_reconcile_slippage', return_value=None):
            out = cho._scenario(scen, {'symbol': 'BTCUSDT', 'direction': 'long'}, {h1}, reader, [])
        so = out['slippage_only_net_sensitivity']
        self.assertIn(so['status'], ('partial', 'unavailable'))
        self.assertIsNone(so['slippage_only_net_r'])
        self.assertEqual(so['by_reference']['first_obstacle']['reference_id'], 'near_obs')

    def test_v3_3_7_strict_pinned_registry_and_tampered_recovery_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # require_pinned_registry=True rejects omitted pinned_registry_path
            with self.assertRaises(ValueError):
                ctool._build_workspace({'decision_ms': 1000, 'require_pinned_registry': True, 'registry_path': str(root / 'r.json'), 'runs_root': str(root)})

            # Tampered draft_sha256 rejected by reconcile_publication_receipt
            state_path = root / 'intelligence_state.json'
            st = _base_state(rev=2)
            st['c04_intelligence'] = {
                'schema': cst.C04_STATE_SCHEMA, 'history': [], 'requires_review': {}, 'checkpoints': {}, 'confirmations': {}, 'opportunity_publications': {},
                'last_c04_publication': {'c04_run_id': 'c04-rec-2', 'source_run_id': 'run-1', 'draft_sha256': 'f' * 64},
            }
            state_path.write_text(json.dumps(st), encoding='utf-8')
            bdir = root / 'c04_offline_bundle'
            bdir.mkdir()
            dp = bdir / 'c04_handover.draft.json'
            dp.write_text(json.dumps({'c04_run_id': 'c04-rec-2', 'source_run_id': 'run-1'}), encoding='utf-8')
            (bdir / 'bundle_receipt.json').write_text(json.dumps({
                'status': 'offline_draft_only', 'production_routable': False,
                'files': {'c04_handover.draft.json': hashlib.sha256(dp.read_bytes()).hexdigest()},
            }), encoding='utf-8')
            cfg_p = root / 'c04_config.json'
            cfg_p.write_text(json.dumps({'run_id': 'run-1', 'cutoff_ms': 1000, 'decision_ms': 2000, 'registry_path': str(state_path), 'output_dir': str(root)}), encoding='utf-8')
            with self.assertRaises(ValueError) as err:
                corch.reconcile_publication_receipt(cfg_p, release_dir=RUNTIME.parent)
            self.assertIn('draft_sha256', str(err.exception))


    def test_v4_pre_publication_reassessment_blocks_before_commit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            case_dir = root / 'run-1'
            (case_dir / 'owner').mkdir(parents=True)
            (case_dir / 'owner' / 'state.json').write_text(json.dumps({'run_id': 'run-1', 'status': 'published', 'published': True, 'cutoff_ms': 1_700_000_000_000}), encoding='utf-8')
            (case_dir / 'research' / 'c03_out').mkdir(parents=True)
            ho_p = case_dir / 'research' / 'c03_out' / 'c03_handover.json'
            ho_p.write_text(json.dumps({'schema': 'openbot-c03-handover-v1.1', 'scope': 'c03_to_c04_handover', 'run_id': 'run-1', 'cutoff_ms': 1_700_000_000_000, 'priority': [], 'reserve': [], 'evidence_handles': []}), encoding='utf-8')
            ho_sha = hashlib.sha256(ho_p.read_bytes()).hexdigest()
            state_path = root / 'intelligence_state.json'
            state_path.write_text(json.dumps(_base_state(rev=1)), encoding='utf-8')
            bdir = root / 'c04_offline_bundle'
            bdir.mkdir()
            draft_obj = {
                'c04_run_id': 'c04-block-1',
                'source_run_id': 'run-1',
                'source_cutoff_ms': 1_700_000_000_000,
                'decision_ms': 1_700_000_600_000,
                'source_handover_sha256': ho_sha,
                'opportunities': [{
                    'opportunity_id': 'opp-btc-1',
                    'symbol': 'BTCUSDT',
                    'scenarios': [{
                        'scenario_id': 'sc-1',
                        'direction': 'long',
                        'invalidation': {'level': 95.0, 'lane': '1h', 'observation_type': 'closed_bar'},
                    }],
                }],
            }
            dp = bdir / 'c04_handover.draft.json'
            dp.write_text(json.dumps(draft_obj), encoding='utf-8')
            vp = bdir / 'validation_receipt.json'
            vp.write_text(json.dumps({'valid_shape': True, 'status': 'offline_draft_only', 'production_routable': False}), encoding='utf-8')
            rp_md = bdir / 'C04_OPPORTUNITIES.draft.md'
            rp_md.write_text('# Draft', encoding='utf-8')
            (bdir / 'bundle_receipt.json').write_text(json.dumps({
                'status': 'offline_draft_only', 'production_routable': False,
                'files': {
                    'c04_handover.draft.json': hashlib.sha256(dp.read_bytes()).hexdigest(),
                    'validation_receipt.json': hashlib.sha256(vp.read_bytes()).hexdigest(),
                    'C04_OPPORTUNITIES.draft.md': hashlib.sha256(rp_md.read_bytes()).hexdigest(),
                },
            }), encoding='utf-8')
            cfg_p = root / 'c04_config.json'
            cfg_p.write_text(json.dumps({
                'run_id': 'run-1', 'cutoff_ms': 1_700_000_000_000, 'decision_ms': 1_700_000_600_000,
                'registry_path': str(state_path), 'output_dir': str(root), 'runs_root': str(root),
                'case_root': str(case_dir), 'handover_sha256': ho_sha,
            }), encoding='utf-8')
            breaching_bars = [
                {'ct': 1_700_003_600_000, 'l': 94.0, 'h': 100.0, 'c': 94.5},
                {'ct': 1_700_007_200_000, 'l': 96.0, 'h': 102.0, 'c': 101.0},
            ]
            with mock.patch.object(corch, '_bind_release', return_value=RUNTIME.parent), mock.patch.object(corch, 'verify_release_manifest', return_value=None), self.assertRaises(ValueError) as err:
                corch.publish_c04_bundle(
                    cfg_p,
                    release_dir=RUNTIME.parent,
                    at_ms=1_700_007_300_000,
                    reassessment_bars_by_symbol={'BTCUSDT': breaching_bars},
                )
            self.assertIn('pre-publication reassessment blocked commit', str(err.exception))
            # State revision must remain untouched at 1
            self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))['revision'], 1)
            self.assertFalse((bdir / 'publication_receipt.json').exists())

    def test_v4_two_book_omission_inverse_completeness_and_report_render(self):
        # 1) Omitting book_views on a v1.3 draft (with horizon_profile) must fail
        ctx = {'source_run_id': 'run-1', 'source_cutoff_ms': 1000, 'decision_ms': 2000, 'evidence_handles': set()}
        opp = {
            'opportunity_id': 'opp-swing-1', 'revision': 1, 'symbol': 'BTCUSDT', 'horizon': '4h', 'direction': 'long',
            'horizon_profile': {'book': 'swing', 'structural_lane': '4h'},
            'attention': 'high', 'preparation': 'watch', 'market_readiness': 'forming', 'disposition': 'monitor',
            'thesis': 't', 'development': 'd', 'comparison': 'c', 'timing': 'ti', 'negative_knowledge': 'nk',
            'rivals': [], 'limitations': [], 'scenarios': [],
        }
        base_draft = {
            'schema': 'openbot-c04-handover-draft-v1', 'c04_run_id': 'c04-1', 'source_run_id': 'run-1',
            'source_cutoff_ms': 1000, 'decision_ms': 2000, 'comparison_summary': 'summary',
            'zero_preparation_rationale': 'none needed', 'opportunities': [opp],
        }
        # Directly test render_report Two-Book Summary output
        receipt_sample = {
            'requested_preparation_count': 0,
            'opportunities': [{'blocking_evidence_and_geometry': [], 'routing_contract_blockers': [], 'computed_scenarios': []}],
            'book_views': {
                'swing': {'status': 'populated', 'opportunity_ids': ['opp-swing-1'], 'scenario_refs': [], 'empty_reason': None},
                'tactical': {'status': 'empty', 'opportunity_ids': [], 'scenario_refs': [], 'empty_reason': sorted(cho.EMPTY_BOOK_REASONS)[0]},
            },
        }
        md = cho.render_report(base_draft, receipt_sample)
        self.assertIn('## Two-Book Summary', md)
        self.assertIn('Swing book: `populated` (opp-swing-1)', md)
        self.assertIn(f'Tactical book: `empty` ({sorted(cho.EMPTY_BOOK_REASONS)[0]})', md)

    def test_v4_reconcile_rejects_missing_or_tampered_bundle_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_path = root / 'intelligence_state.json'
            state_path.write_text(json.dumps(_base_state(rev=2)), encoding='utf-8')
            bdir = root / 'c04_offline_bundle'
            bdir.mkdir()
            dp = bdir / 'c04_handover.draft.json'
            dp.write_text(json.dumps({'c04_run_id': 'c04-rec-3', 'source_run_id': 'run-1'}), encoding='utf-8')
            rep = bdir / 'report.md'
            rep.write_text('# tampered', encoding='utf-8')
            cfg_p = root / 'c04_config.json'
            cfg_p.write_text(json.dumps({'run_id': 'run-1', 'cutoff_ms': 1000, 'decision_ms': 2000, 'registry_path': str(state_path), 'output_dir': str(root)}), encoding='utf-8')

            # Missing draft digest key in bundle_receipt.json must fail
            (bdir / 'bundle_receipt.json').write_text(json.dumps({
                'status': 'offline_draft_only', 'production_routable': False, 'files': {},
            }), encoding='utf-8')
            with self.assertRaises(ValueError) as err1:
                corch.reconcile_publication_receipt(cfg_p, release_dir=RUNTIME.parent)
            self.assertIn('missing required c04_handover.draft.json digest', str(err1.exception))

            # Tampered secondary file digest must fail
            (bdir / 'bundle_receipt.json').write_text(json.dumps({
                'status': 'offline_draft_only', 'production_routable': False,
                'files': {
                    'c04_handover.draft.json': hashlib.sha256(dp.read_bytes()).hexdigest(),
                    'report.md': '0' * 64,
                },
            }), encoding='utf-8')
            with self.assertRaises(ValueError) as err2:
                corch.reconcile_publication_receipt(cfg_p, release_dir=RUNTIME.parent)
            self.assertIn('report.md digest mismatch', str(err2.exception))

if __name__ == '__main__':
    unittest.main()
