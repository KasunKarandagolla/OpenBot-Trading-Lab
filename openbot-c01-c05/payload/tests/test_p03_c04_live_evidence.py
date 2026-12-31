"""Tests proving C04 can independently request live native + Collector V4 evidence
through shared infrastructure while keeping frozen comparative snapshots separate.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

RUNTIME = Path(__file__).resolve().parents[1] / 'runtime'
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

import c03_acquisition as acq
import c03_research
import c04_handover
import c04_tool
import c04_tool_schema
import c04_workspace
import comp01_core as core
from c03_evidence import digest, write_json
from c04_context import sha256
from test_p01_foundation import _minimal_c03_config

import time as _time

_NOW_MS = int(_time.time() * 1000)
DECISION = _NOW_MS + 60_000  # live decision clock slightly ahead of wall clock
CUTOFF = DECISION - 4 * 3_600_000  # Session 1 cutoff 4h earlier


def _make_case(root: Path):
    case = root / 'case'
    case.mkdir(parents=True, exist_ok=True)
    ho = case / 'c03_handover.json'
    ho.write_text(json.dumps({
        'schema': 'openbot-c03-handover-v1.1',
        'run_id': 'research-p03-live',
        'cutoff_ms': CUTOFF,
        'scope': 'complete',
        'universe_denominators': {'eligible_coin': 1, 'evaluated_native': 1},
        'dependency_clusters': [],
        'priority': [],
        'reserve': [],
        'controls': [],
        'wider_evidence_index': {'fixture': '0' * 32},
    }), encoding='utf-8')
    return case, ho, sha256(ho)


class _FakeNativeTransport:
    weight_metadata_request_local = True

    def __init__(self, decision_ms):
        self.decision_ms = decision_ms
        self.calls = []
        self._meta = None

    def __call__(self, path, params):
        self.calls.append((path, dict(params or {})))
        self._meta = {'bytes': 256, 'latency_ms': 2.0, 'status': 200}
        if path == '/fapi/v1/klines':
            step = 900_000
            end = ((self.decision_ms // step) * step) - 1
            return [
                [end - (8 - i) * step + 1, '100', '104' if i < 6 else '101',
                 '96' if i < 6 else '99', '100.5', '10', end - (7 - i) * step,
                 '1005', 10, '6', '603', '0']
                for i in range(8)
            ]
        if path == '/fapi/v1/ticker/price':
            return {'symbol': params['symbol'], 'price': '101.25', 'time': self.decision_ms - 1000}
        if path == '/fapi/v1/depth':
            return {
                'lastUpdateId': 42,
                'bids': [['100.0', '5000'], ['99.9', '5000']],
                'asks': [['100.1', '5000'], ['100.2', '5000']],
            }
        if path == '/fapi/v1/openInterest':
            return {'symbol': params['symbol'], 'openInterest': '12345.0', 'time': self.decision_ms - 500}
        if path == '/futures/data/openInterestHist':
            return [{'symbol': params['symbol'], 'sumOpenInterest': '1000', 'sumOpenInterestValue': '100000', 'timestamp': self.decision_ms - 3600_000}]
        if path == '/fapi/v1/fundingRate':
            return [{'symbol': params['symbol'], 'fundingRate': '0.0001', 'fundingTime': self.decision_ms - 3600_000}]
        if path == '/fapi/v1/premiumIndex':
            return {'symbol': params['symbol'], 'lastFundingRate': '0.0001', 'nextFundingTime': self.decision_ms + 3600_000}
        if path == '/fapi/v1/fundingInfo':
            return [{'symbol': 'BTCUSDT', 'fundingIntervalHours': 4}]
        raise AssertionError(f'unexpected path: {path}')

    def pop_response_meta(self):
        m, self._meta = self._meta, None
        return m


class C04LiveEvidenceTests(unittest.TestCase):
    def test_live_native_tools_register_eligible_handles_and_validate_in_handover(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            case, _ho, ho_sha = _make_case(root)
            live_dir = root / 'c04_live'
            led_path = root / 'ledger.json'
            t = _FakeNativeTransport(DECISION)
            ledger = acq.SharedLedger(led_path, run_id='c04-live', max_attempts=100)
            client = core.BoundedClient(t, max_attempts=50)
            client.ledger = ledger

            ws = c04_workspace.C04Workspace(
                case, run_id='research-p03-live', cutoff_ms=CUTOFF,
                handover_sha256=ho_sha, decision_ms=DECISION,
                native_client=client, live_output_dir=live_dir,
                live_clock=lambda: DECISION - 100,
            )
            caps = ws.dispatch('capabilities')
            self.assertEqual(caps['mode'], 'live_and_frozen')
            self.assertTrue(caps['live_native_enabled'])
            self.assertTrue(caps['specialist_network_enabled'])
            self.assertFalse(caps['production_routable'])

            # 1. live_price_and_bars (post-cutoff, separate handle, developing_structure works on it)
            pb = ws.dispatch('live_price_and_bars', {'symbol': 'BTCUSDT', 'lane': '15m', 'limit': 8})
            self.assertEqual(pb['eligibility'], 'eligible_authoritative')
            self.assertEqual(pb['row']['ticker']['price'], 101.25)
            self.assertTrue(pb['timing']['eligible_at_decision'])
            self.assertTrue(ws.dispatch('evidence_status', {'handle_id': pb['handle']})['eligible'])

            ds = ws.dispatch('live_v4_primitives', {'op': 'developing_structure', 'handle_id': pb['handle'], 'symbol': 'BTCUSDT', 'recent_bars': 2})
            self.assertEqual(ds['status'], 'ok')
            self.assertLess(ds['compression_ratio_recent_prior'], 0.5)

            # 2. live_positioning (funding + cadence snapshot -> passes _reconcile_funding with ZERO blockers!)
            fu = ws.dispatch('live_positioning', {'symbol': 'BTCUSDT', 'kind': 'funding', 'limit': 10})
            self.assertEqual(fu['eligibility'], 'eligible_authoritative')
            self.assertTrue(fu['row']['indicative_snapshot']['cadence_verified'])
            self.assertEqual(fu['row']['indicative_snapshot']['funding_interval_hours'], 4)
            f_blockers = []
            c04_handover._reconcile_funding(
                {'rate_pct': 0.01, 'cadence_hours': 4, 'settlements': 1, 'rate_kind': 'indicative', 'evidence_handle': fu['handle']},
                'BTCUSDT', {fu['handle']}, ws.reader, f_blockers,
            )
            self.assertEqual(f_blockers, [])

            # 3. live_l2_depth (passes _reconcile_slippage with ZERO blockers!)
            l2 = ws.dispatch('live_l2_depth', {'symbol': 'BTCUSDT', 'limit': 100, 'notionals_usd': [10000, 100000]})
            self.assertEqual(l2['eligibility'], 'eligible_authoritative')
            tier10k = next(x for x in l2['row']['tiers'] if x['notional_usd'] == 10000.0)
            s_blockers = []
            c04_handover._reconcile_slippage(
                {'status': 'measured', 'notional_usd': 10000.0, 'buy_bps': tier10k['buy']['adverseSlippageBpsFromMid'],
                 'sell_bps': tier10k['sell']['adverseSlippageBpsFromMid'], 'evidence_handle': l2['handle'],
                 'live_observed_ms': l2['row']['observed_ms']},
                {'slippage_includes_spread': True}, 'BTCUSDT', {l2['handle']}, ws.reader, s_blockers,
            )
            self.assertEqual(s_blockers, [])

            # 4. Separate workspace instance reloads live_evidence_registry.json automatically!
            ws2 = c04_workspace.C04Workspace(
                case, run_id='research-p03-live', cutoff_ms=CUTOFF,
                handover_sha256=ho_sha, decision_ms=DECISION,
                live_output_dir=live_dir,
            )
            self.assertEqual(ws2.dispatch('capabilities')['live_handle_count'], 3)
            self.assertTrue(ws2.dispatch('evidence_status', {'handle_id': l2['handle']})['eligible'])
            self.assertEqual(ws2.dispatch('artifact', {'handle_id': pb['handle']})['provenance']['observation_timing'], 'live_post_cutoff')

    def test_post_decision_live_observation_is_not_backdated(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            case, _ho, ho_sha = _make_case(root)
            t = _FakeNativeTransport(DECISION)
            client = core.BoundedClient(t, max_attempts=20)
            ws = c04_workspace.C04Workspace(
                case, run_id='research-p03-live', cutoff_ms=CUTOFF,
                handover_sha256=ho_sha, decision_ms=DECISION,
                native_client=client, live_output_dir=root / 'c04_live_late',
                live_clock=lambda: DECISION + 60_000,  # strictly AFTER decision_ms!
            )
            with mock.patch('time.time', return_value=(DECISION + 60_000) / 1000.0):
                oi = ws.dispatch('live_positioning', {'symbol': 'BTCUSDT', 'kind': 'oi_live'})
            self.assertEqual(oi['eligibility'], 'post_decision_unavailable')
            self.assertFalse(ws.dispatch('evidence_status', {'handle_id': oi['handle']})['eligible'])

    def test_live_v4_cards_authoritative_profile_vs_supporting_flow_and_primitives(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            case, _ho, ho_sha = _make_case(root)
            fake_v4_db = root / 'collector_v4.sqlite3'
            fake_v4_db.write_bytes(b'')
            ws = c04_workspace.C04Workspace(
                case, run_id='research-p03-live', cutoff_ms=CUTOFF,
                handover_sha256=ho_sha, decision_ms=DECISION,
                collector_v4_path=fake_v4_db, live_output_dir=root / 'c04_live_v4',
                live_clock=lambda: DECISION - 100,
            )
            prof_card = [{
                'symbol': 'BTCUSDT', 'status': 'evaluated', 'quality': 'complete', 'lane': 'profile',
                'observation_end_ms': DECISION - 900_000, 'availability_ms': DECISION - 600_000,
                'availability_known': True, 'availability_basis': 'receipt_timestamps',
                'source_class': 'collector_v4_binance_usdm_aggtrade', 'proof_sha256': 'a' * 64,
                'start_ms': DECISION - 1800_000, 'end_ms': DECISION - 900_000,
                'expected_minutes': 15, 'observed_minutes': 15, 'profile_prices_display': {'poc': 100.0},
                'poc': 100.0, 'levels': [{'price': 100.0, 'buy_u': 50, 'sell_u': 50},
                                          {'price': 101.0, 'buy_u': 5, 'sell_u': 5},
                                          {'price': 102.0, 'buy_u': 60, 'sell_u': 60}],
            }]
            flow_card = [{
                'symbol': 'BTCUSDT', 'status': 'evaluated', 'quality': 'complete', 'lane': 'flow',
                'observation_end_ms': DECISION - 300_000, 'availability_ms': DECISION - 200_000,
                'grid': [2, 3, 1], 'delta_units': 100, 'delta_fraction': [100, 500],
                'vwap_fraction': [5_000_000, 500], 'vwap_price_display': 100.0,
            }]
            with mock.patch('collector_v4.CollectorV4Reader.summarize_window', return_value=prof_card):
                p = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'profile',
                                                  'start_ms': DECISION - 1800_000, 'end_ms': DECISION - 900_000, 'detail': True})
            self.assertEqual(p['eligibility'], 'eligible_authoritative')
            self.assertTrue(ws.dispatch('evidence_status', {'handle_id': p['handle']})['eligible'])
            lvn = ws.dispatch('live_v4_primitives', {'op': 'lvn_zones', 'handle_id': p['handle'], 'symbol': 'BTCUSDT'})
            self.assertEqual(lvn['status'], 'ok')
            self.assertEqual(len(lvn['zones']), 1)
            imbalance = ws.dispatch('live_v4_primitives', {'op': 'footprint_imbalance', 'handle_id': p['handle'], 'symbol': 'BTCUSDT'})
            self.assertEqual(imbalance['status'], 'ok')

            partial = dict(prof_card[0], observed_minutes=14, quality='partial')
            with mock.patch('collector_v4.CollectorV4Reader.summarize_window', return_value=[partial]):
                part = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'profile',
                                                     'start_ms': DECISION - 1800_000, 'end_ms': DECISION - 900_000, 'detail': True})
            result = ws.dispatch('live_v4_primitives', {'op': 'footprint_imbalance', 'handle_id': part['handle'], 'symbol': 'BTCUSDT'})
            self.assertEqual(result['status'], 'insufficient')
            self.assertFalse(result['derived_lineage']['eligible_at_decision'])

            with mock.patch('collector_v4.CollectorV4Reader.summarize_window', return_value=flow_card):
                f = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'flow',
                                                  'start_ms': DECISION - 600_000, 'end_ms': DECISION - 300_000})
            self.assertEqual(f['eligibility'], 'collector_supporting_only')
            self.assertFalse(ws.dispatch('evidence_status', {'handle_id': f['handle']})['eligible'])
            br = ws.dispatch('live_v4_primitives', {'op': 'flow_breadth', 'handle_id': f['handle']})
            self.assertEqual(br['status'], 'ok')
            self.assertEqual(br['evaluated_symbols'], 1)

    def test_v4_materialization_advances_only_live_decision(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            case, _ho, ho_sha = _make_case(root)
            db = root / 'collector_v4.sqlite3'
            db.touch()
            card = {
                'symbol': 'BTCUSDT', 'status': 'evaluated', 'quality': 'complete', 'lane': 'profile',
                'start_ms': DECISION - 900_000, 'end_ms': DECISION - 1_000,
                'observation_end_ms': DECISION - 1_000, 'availability_ms': DECISION - 400,
                'retrieved_ms': DECISION + 11, 'availability_known': True,
                'expected_minutes': 15, 'observed_minutes': 15,
                'source_class': 'collector_v4_binance_usdm_aggtrade', 'proof_sha256': 'a' * 64,
            }
            for mode in ('live_advancing', 'historical_fixed'):
                ws = c04_workspace.C04Workspace(
                    case, run_id='research-p03-live', cutoff_ms=CUTOFF,
                    handover_sha256=ho_sha, decision_ms=DECISION, clock_mode=mode,
                    collector_v4_path=db, live_output_dir=root / mode, live_clock=lambda: DECISION + 12,
                )
                with mock.patch('collector_v4.CollectorV4Reader.summarize_window', return_value=[card]):
                    result = ws.dispatch('live_v4_cards', {'symbols': ['BTCUSDT'], 'lane': 'profile',
                        'start_ms': card['start_ms'], 'end_ms': card['end_ms']})
                if mode == 'live_advancing':
                    self.assertEqual(ws.decision_ms, card['retrieved_ms'])
                    self.assertEqual(result['symbol_eligibility']['BTCUSDT'], 'eligible_authoritative')
                    facts = ws.dispatch('live_v4_primitives', {'op': 'window_facts', 'handle_id': result['handle'], 'symbol': 'BTCUSDT'})
                    self.assertEqual(facts['status'], 'ok')
                    self.assertTrue(facts['derived_lineage']['eligible_at_decision'])
                else:
                    self.assertEqual(ws.decision_ms, DECISION)
                    self.assertEqual(result['eligibility'], 'post_decision_unavailable')
                    self.assertEqual(result['symbol_eligibility']['BTCUSDT'], 'post_decision_unavailable')

    def test_c03_positioning_freshness_evaluates_relative_to_as_of_ms(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _minimal_c03_config(root)
            r = c03_research.Research(cfg)
            try:
                # Seed retained OI fresh relative to r.cutoff (15m old)
                seed_ts = r.cutoff - 900_000
                rows = [{'symbol': 'BTCUSDT', 'timestamp': seed_ts - i * 3600_000, 'sumOpenInterest': '100', 'sumOpenInterestValue': '10000'} for i in range(3)][::-1]
                pdir = r.root / 'native_positioning' / 'seed'
                pdir.mkdir(parents=True, exist_ok=True)
                pf = pdir / 'BTCUSDT_oi_1h.json'
                rf = pdir / 'response.json'
                write_json(pf, rows)
                write_json(rf, {'rows': rows, 'retrieved_ms': seed_ts})
                r._index['positioning'] = [{
                    'symbol': 'BTCUSDT', 'kind': 'oi', 'period': '1h',
                    'file': pf.relative_to(r.root).as_posix(), 'sha256': digest(pf),
                    'response_file': rf.relative_to(r.root).as_posix(), 'response_sha256': digest(rf),
                    'available_ms': seed_ts, 'requested_limit': 3,
                }]
                r._save_overlay()
                r.native = object()
                calls = []
                later_as_of = r.cutoff + 5 * 3600_000

                def fake_pos(client, symbol, kind, cutoff_ms, limit=100, period=None, start_ms=None):
                    calls.append({'cutoff_ms': cutoff_ms, 'start_ms': start_ms})
                    return {'rows': [rows[-1], {'symbol': 'BTCUSDT', 'timestamp': later_as_of - 60_000, 'sumOpenInterest': '110', 'sumOpenInterestValue': '11000'}], 'retrieved_ms': later_as_of}

                with mock.patch.object(acq, 'positioning', side_effect=fake_pos):
                    # At original cutoff it IS fresh -> 0 fetches
                    r.position_record('BTCUSDT', 'oi', '1h', limit=3, fetch=True)
                    self.assertEqual(len(calls), 0)
                    # At later_as_of it IS stale -> MUST delta-fetch from seed_ts!
                    rec = r.position_record('BTCUSDT', 'oi', '1h', limit=3, fetch=True, as_of_ms=later_as_of)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0]['cutoff_ms'], later_as_of)
                    self.assertEqual(calls[0]['start_ms'], seed_ts)
                    self.assertTrue(rec['after_anchor'])
            finally:
                r.native = None
                r.close()

    def test_c04_tool_cli_exposes_all_live_tools_with_schema_parity(self):
        spec_names = {n for n, _ in c04_tool.TOOL_SPECS}
        expected = {'live_price_and_bars', 'live_positioning', 'live_l2_depth', 'live_v4_cards', 'live_v4_primitives'}
        self.assertTrue(expected <= spec_names)
        self.assertEqual(spec_names, set(c04_tool_schema.SCHEMAS))


if __name__ == '__main__':
    unittest.main()
