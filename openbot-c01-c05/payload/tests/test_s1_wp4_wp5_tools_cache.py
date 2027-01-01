"""Session 1 WP4 (Tool Contracts) & WP5 (Workspace & Cache Efficiency) tests."""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

PAYLOAD_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = PAYLOAD_ROOT / 'runtime'
if str(RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNTIME_ROOT))

import c03_mcp
import c03_research
import c03_tool
import c04_frozen
import c04_handover
import c04_tool
import comp01_core as core
from market_cache import MANIFEST_SCHEMA_VERSION, SNAPSHOT_SCHEMA_VERSION


def _make_bars(n: int = 40, start_ms: int = 1_699_999_200_000, step_ms: int = 3_600_000):
    bars = []
    px = 100.0
    for i in range(n):
        t = start_ms + i * step_ms
        ct = t + step_ms - 1
        o = px
        c = px + 0.5
        h = c + 0.4
        l = o - 0.3
        bars.append({
            't': t, 'ct': ct, 'o': o, 'h': h, 'l': l, 'c': c,
            'v': 1000.0 + i, 'qv': (1000.0 + i) * c, 'tb': 550.0, 'tq': 550.0 * c, 'tc': 100,
        })
        px = c
    return bars


def _build_snapshot_dir(root: Path, *, run_id: str = 'run-wp5-1', symbols=('BTCUSDT',), bars_per_sym: int = 120):
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / 'evidence_snapshot.sqlite'
    conn = sqlite3.connect(str(db_path))
    conn.execute('CREATE TABLE snapshot_meta (key TEXT PRIMARY KEY, value TEXT)')
    conn.execute(
        'CREATE TABLE klines (symbol TEXT, lane TEXT, open_time_ms INTEGER, close_time_ms INTEGER, '
        'o REAL, h REAL, l REAL, c REAL, v REAL, qv REAL, tb REAL, tq REAL, trade_count INTEGER, '
        'PRIMARY KEY(symbol, lane, open_time_ms))'
    )
    conn.execute(
        'CREATE TABLE kv_evidence (kind TEXT, key TEXT, payload_json TEXT, PRIMARY KEY(kind, key))'
    )
    rows = []
    cutoff_ms = 0
    for sym in symbols:
        for b in _make_bars(bars_per_sym):
            rows.append((sym, '1h', b['t'], b['ct'], b['o'], b['h'], b['l'], b['c'], b['v'], b['qv'], b['tb'], b['tq'], b['tc']))
            cutoff_ms = max(cutoff_ms, b['ct'])
    conn.executemany('INSERT INTO klines VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
    conn.executemany('INSERT INTO snapshot_meta VALUES (?,?)', [
        ('schema', SNAPSHOT_SCHEMA_VERSION),
        ('run_id', run_id),
        ('cutoff_ms', str(cutoff_ms)),
    ])
    conn.commit()
    conn.close()
    digest = hashlib.sha256(db_path.read_bytes()).hexdigest()
    manifest = {
        'schema': MANIFEST_SCHEMA_VERSION,
        'run_id': run_id,
        'cutoff_ms': cutoff_ms,
        'evidence_snapshot': {
            'file': 'evidence_snapshot.sqlite',
            'sha256': digest,
            'size_bytes': db_path.stat().st_size,
            'kline_rows': len(rows),
        },
    }
    (root / 'run_manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    return db_path, digest, cutoff_ms


def _make_c03_research(tmp_path: Path, *, run_id: str = 'c03-wp4-test', symbols=('BTCUSDT', 'SOLUSDT')):
    from c03_evidence import prepare_manifest
    bars = _make_bars(40)
    cutoff_ms = bars[-1]['ct']
    hist_dir = tmp_path / 'hist'
    hist_dir.mkdir(parents=True, exist_ok=True)
    for sym in symbols:
        core.save_klines_csv(hist_dir / f'klines_{sym}_1h.csv', bars, cutoff_ms)
    mpath = tmp_path / 'manifest.json'
    prepare_manifest(hist_dir, list(symbols), cutoff_ms, mpath)
    out_dir = tmp_path / 'c03_out'
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        'run_id': run_id,
        'cutoff_ms': cutoff_ms,
        'manifest': str(mpath),
        'output_dir': str(out_dir),
    }
    return c03_research.Research(cfg), cfg, out_dir


# ---------------------------------------------------------------------------
# WP4 — C04 Tool Contracts
# ---------------------------------------------------------------------------

def test_c04_schema_summary_includes_batch_and_write_bundle():
    summary = c04_tool.build_c04_schema_summary()
    assert 'batch(calls)' in summary
    assert 'write-bundle(draft,bundle-name?)' in summary
    assert 'frozen_chart' in summary
    assert 'live_v4_primitives' in summary


def test_c04_batch_allowlist_and_rejections(tmp_path: Path, capsys):
    cfg = {
        'case_root': str(tmp_path / 'case'),
        'run_id': 'r1',
        'cutoff_ms': 1000,
        'decision_ms': 1000,
        'handover_sha256': '0' * 64,
        'output_dir': str(tmp_path / 'out'),
    }
    cfg_path = tmp_path / 'c04_config.json'
    cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

    batch_args = {
        'calls': [
            {'tool': 'live_price_and_bars', 'args': {'symbol': 'BTCUSDT'}},
            {'tool': 'live_v4_primitives', 'args': {'op': 'flow_breadth', 'handle_id': 'a' * 32, 'persist': True}},
            {'tool': 'validate_draft', 'args': {'draft': {}}},
            {'tool': 'write-bundle', 'args': {}},
            {'tool': 'unknown_tool_xyz', 'args': {}},
            {'tool': 'bps_to_pct', 'args': 'not-a-dict'},
            {'tool': 'bps_to_pct', 'args': {'bps': 12}},
        ]
    }
    assert 'frozen_chart' in c04_tool._BATCH_ALLOWED_READ_TOOLS
    assert 'live_v4_primitives' in c04_tool._BATCH_ALLOWED_READ_TOOLS

    class FakeWS:
        def dispatch(self, method, args=None):
            if method == 'bps_to_pct':
                return {'pct': args['bps'] / 100.0}
            raise AssertionError(f'unexpected dispatch: {method}')

    with patch.object(c04_tool, '_build_workspace', return_value=(FakeWS(), None)):
        c04_tool.main(['--config', str(cfg_path), 'batch', '--args-json', json.dumps(batch_args)])

    out = json.loads(capsys.readouterr().out)
    assert out['count'] == 7
    results = out['results']
    assert results[0]['ok'] is False and 'rejected' in results[0]['error']
    assert results[1]['ok'] is False and 'persist' in results[1]['error']
    assert results[2]['ok'] is False and 'rejected' in results[2]['error']
    assert results[3]['ok'] is False and 'rejected' in results[3]['error']
    assert results[4]['ok'] is False and 'rejected' in results[4]['error']
    assert results[5]['ok'] is False and 'JSON object' in results[5]['error']
    # Partial batch failure: valid call still succeeded
    assert results[6]['ok'] is True and results[6]['result']['pct'] == pytest.approx(0.12)


def test_c04_batch_permits_frozen_chart_and_live_v4_primitives(tmp_path: Path, capsys):
    cfg = {
        'case_root': str(tmp_path / 'case'),
        'run_id': 'r1',
        'cutoff_ms': 1000,
        'decision_ms': 1000,
        'handover_sha256': '0' * 64,
        'output_dir': str(tmp_path / 'out'),
    }
    cfg_path = tmp_path / 'c04_config.json'
    cfg_path.write_text(json.dumps(cfg), encoding='utf-8')

    seen = []

    class FakeWS:
        def dispatch(self, method, args=None):
            seen.append((method, args))
            return {'ok_method': method}

    batch_args = {
        'calls': [
            {'tool': 'frozen_chart', 'args': {'symbol': 'SOLUSDT', 'lane': '1h', 'bars': 32}},
            {'tool': 'live_v4_primitives', 'args': {'op': 'window_facts', 'handle_id': 'a' * 32, 'symbol': 'SOLUSDT'}},
        ]
    }
    with patch.object(c04_tool, '_build_workspace', return_value=(FakeWS(), None)):
        c04_tool.main(['--config', str(cfg_path), 'batch', '--args-json', json.dumps(batch_args)])

    out = json.loads(capsys.readouterr().out)
    assert all(r['ok'] for r in out['results'])
    assert [m for m, _ in seen] == ['frozen_chart', 'live_v4_primitives']


def _minimal_valid_c04_draft(*, revision: int = 1, include_book_views: bool = True, horizon_profile=None):
    opp = {
        'opportunity_id': 'HYPEUSDT-1h-20261231',
        'symbol': 'HYPEUSDT',
        'horizon': '1h',
        'direction': 'long',
        'attention': 'high',
        'preparation': 'not_suitable',
        'market_readiness': 'conditional',
        'disposition': 'developed',
        'thesis': 'test thesis',
        'development': 'test dev',
        'comparison': 'test cmp',
        'timing': 'test timing',
        'negative_knowledge': 'none',
        'rivals': [],
        'limitations': [],
        'supporting_handles': [],
        'source_opportunity_ids': [],
        'new_hypothesis_basis': 'fresh discovery',
        'revision': revision,
        'dependency_links': [],
        'conditions': {'wake': None, 'readiness': None, 'invalidation': None, 'expiry': None},
        'scenarios': [],
    }
    if horizon_profile is not None:
        opp['horizon_profile'] = horizon_profile
    draft = {
        'schema': c04_handover.SCHEMA,
        'c04_run_id': 'c04-test-1',
        'source_run_id': 'src-1',
        'source_cutoff_ms': 1000,
        'source_handover_sha256': 'a' * 64,
        'decision_ms': 2000,
        'base_state_revision': 0,
        'comparison_summary': 'summary',
        'zero_preparation_rationale': 'no setup ready in synthetic test',
        'opportunities': [opp],
    }
    if include_book_views:
        draft['book_views'] = {
            'swing': {'opportunity_ids': [], 'empty_reason': 'none'},
            'tactical': {'opportunity_ids': ['HYPEUSDT-1h-20261231']},
        }
    return draft


def test_c04_validate_draft_strict_stale_revision_and_book_views_hints():
    ctx = {
        'source_run_id': 'src-1',
        'source_cutoff_ms': 1000,
        'handover_sha256': 'a' * 64,
        'decision_ms': 2000,
        'candidates': [],
        'evidence_status': {},
    }
    # Stale revision strictly rejected with write-bundle auto-bump explanation
    draft_stale = _minimal_valid_c04_draft(revision=1, include_book_views=False)
    with pytest.raises(ValueError, match=r'must exceed prior published revision 1.*write-bundle auto-bumps'):
        c04_handover.validate_draft(
            draft_stale, ctx, prior_revisions_by_id={'HYPEUSDT-1h-20261231': 1}
        )

    # Missing book_views with horizon_profile rejected with explicit keys hint
    draft_no_bv = _minimal_valid_c04_draft(
        revision=2,
        include_book_views=False,
        horizon_profile={'book': 'tactical', 'structural_lane': '1h'},
    )
    with pytest.raises(ValueError, match=r'book_views explicitly.*swing, tactical'):
        c04_handover.validate_draft(draft_no_bv, ctx)

    # Auto-bump helper still works for write-bundle
    bumped = c04_handover.normalize_prior_revisions(draft_stale, {'HYPEUSDT-1h-20261231': 1})
    assert bumped['HYPEUSDT-1h-20261231']['to'] == 2
    assert draft_stale['opportunities'][0]['revision'] == 2


# ---------------------------------------------------------------------------
# WP4 — C03 Tool Contracts
# ---------------------------------------------------------------------------

def test_c03_batch_measure_hf2_contract_errors_are_recoverable(tmp_path: Path):
    r, _cfg, _out = _make_c03_research(tmp_path)
    try:
        bad_cases = [
            # HF2: 'operation' + 'params' instead of 'op' + 'args' (was KeyError: 'op')
            ([{'alias': 'ret8', 'operation': 'returns_at', 'params': {'n': 8}}], r"missing required string key 'op'"),
            # HF2: 'params' instead of 'args' (was uncaught TypeError)
            ([{'alias': 'ret8', 'op': 'returns_at', 'params': {'n': 8}}], r'unexpected keys'),
            # HF2: top-level 'n' instead of inside 'args' (was uncaught TypeError)
            ([{'alias': 'ret8', 'op': 'returns_at', 'n': 8}], r'unexpected keys'),
            # Valid keys but missing required 'n' inside 'args'
            ([{'op': 'returns_at', 'args': {}}], r"invalid args.*expected args keys=\['n', 'offset'\]"),
            # Non-dict item
            (['not-a-dict'], r'must be a JSON object'),
        ]
        for measurements, pattern in bad_cases:
            with pytest.raises(ValueError, match=pattern):
                r.batch_measure('1h', measurements)

            # Through c03_mcp.dispatch it MUST be recoverable_tool_error, never uncaught_runtime_failure
            resp = c03_mcp.dispatch(r, {
                'method': 'tools/call',
                'params': {'name': 'batch_measure', 'arguments': {'lane': '1h', 'measurements': measurements}},
            })
            assert resp['isError'] is True
            assert resp['errorCategory'] in ('validation', 'recoverable_tool_error')

        # batch_measure_multi_lane fails fast on missing/empty measurements
        for bad_ml in (None, []):
            with pytest.raises(ValueError, match=r'measurements required'):
                r.batch_measure_multi_lane(['1h'], bad_ml)
    finally:
        r.close()


def test_c03_inspect_result_table_structured_unknown_column_hints(tmp_path: Path):
    r, _cfg, _out = _make_c03_research(tmp_path)
    try:
        rows = [{
            'symbol': 'SOLUSDT',
            'status': 'evaluated',
            'method': 'l2_depth',
            'best_bid': 100.0,
            'best_ask': 100.1,
            'reference_mid': 100.05,
            'spread_bps': 10.0,
            'slippage_includes_spread': True,
            'execution_estimates': {'notional_10000': {'rt_bps': 1.59}},
        }]
        h = r.store.put(rows, r.provenance('native_l2_depth'))['handle']
        with pytest.raises(ValueError) as excinfo:
            r.inspect_result_table(h, columns=['symbol', 'spread_bps', 'slippage_by_notional'])
        msg = str(excinfo.value)
        assert "unknown column 'slippage_by_notional'" in msg
        assert 'similar:' in msg
        assert 'slippage_includes_spread' in msg
        assert 'execution_estimates.notional_10000.rt_bps' in msg
        assert 'available_columns' in msg

        with pytest.raises(ValueError) as fexc:
            r.inspect_result_table(h, filters={'nonexistent_col': 1})
        assert "unknown filter column 'nonexistent_col'" in str(fexc.value)
        assert 'available_columns' in str(fexc.value)
    finally:
        r.close()


# ---------------------------------------------------------------------------
# WP5 — Workspace & Cache Efficiency
# ---------------------------------------------------------------------------

def test_wp5_frozen_snapshot_stamp_cache_hit_invalidation_and_isolation(tmp_path: Path):
    snap_dir = tmp_path / 'snap'
    cache_dir = tmp_path / 'cache'
    db_path, digest, cutoff_ms = _build_snapshot_dir(snap_dir, run_id='run-stamp-1', symbols=('BTCUSDT', 'SOLUSDT'), bars_per_sym=200)

    # Cold load: full verification, writes stamp outside frozen run dir
    with c04_frozen.FrozenSnapshot(snap_dir, expected_run_id='run-stamp-1', expected_cutoff_ms=cutoff_ms, expected_sha256=digest, cache_dir=cache_dir) as s1:
        assert s1.verification_cache_hit is False
        assert s1.digest == digest
    assert not list(snap_dir.glob('snapshot_stamp_*.json'))
    assert len(list(cache_dir.glob('snapshot_stamp_*.json'))) == 1

    # Warm hits reuse the row verification only, and still hash the entire file.
    with patch.object(c04_frozen, 'sha256', wraps=c04_frozen.sha256) as verify_digest:
        with c04_frozen.FrozenSnapshot(snap_dir, expected_run_id='run-stamp-1', expected_cutoff_ms=cutoff_ms, expected_sha256=digest, cache_dir=cache_dir) as s2:
            assert s2.verification_cache_hit is True
            assert s2.digest == digest
            assert len(s2.bars('BTCUSDT', '1h', 10)) == 10
        verify_digest.assert_called_once_with(db_path)

    # Disabled stamp cache forces full verification
    with c04_frozen.FrozenSnapshot(snap_dir, expected_run_id='run-stamp-1', expected_cutoff_ms=cutoff_ms, expected_sha256=digest, cache_dir=cache_dir, enable_stamp_cache=False) as s3:
        assert s3.verification_cache_hit is False

    # Adding WAL sidecar invalidates/rejects snapshot even with warm stamp
    wal = Path(str(db_path) + '-wal')
    wal.write_bytes(b'dirty')
    with pytest.raises(ValueError, match='snapshot not sealed'):
        c04_frozen.FrozenSnapshot(snap_dir, expected_run_id='run-stamp-1', expected_cutoff_ms=cutoff_ms, expected_sha256=digest, cache_dir=cache_dir)
    wal.unlink()

    # Cross-run isolation: different run_id rejected
    with pytest.raises(ValueError, match='snapshot manifest identity mismatch'):
        c04_frozen.FrozenSnapshot(snap_dir, expected_run_id='other-run', expected_cutoff_ms=cutoff_ms, cache_dir=cache_dir)


def test_wp5_c04_batch_cache_hit_skips_workspace_build(tmp_path: Path, capsys):
    snap_dir = tmp_path / 'snap'
    out_dir = tmp_path / 'out'
    _db, digest, cutoff_ms = _build_snapshot_dir(snap_dir, run_id='run-bcache', symbols=('BTCUSDT',), bars_per_sym=60)
    cfg = {
        'case_root': str(tmp_path / 'case'),
        'run_id': 'run-bcache',
        'cutoff_ms': cutoff_ms,
        'decision_ms': cutoff_ms,
        'handover_sha256': '0' * 64,
        'snapshot_dir': str(snap_dir),
        'snapshot_sha256': digest,
        'output_dir': str(out_dir),
    }
    cfg_path = tmp_path / 'c04_config.json'
    cfg_path.write_text(json.dumps(cfg), encoding='utf-8')
    assert 'frozen_microstructure' in c04_tool._CACHEABLE_READ_TOOLS
    assert 'handoff_freshness' in c04_tool._CACHEABLE_READ_TOOLS

    class FakeWS:
        def __init__(self):
            self.calls = 0

        def dispatch(self, method, args=None):
            self.calls += 1
            return {'method': method, 'bars': args.get('bars')}

    fake_ws = FakeWS()
    batch_args = {'calls': [{'tool': 'frozen_bars', 'args': {'symbol': 'BTCUSDT', 'lane': '1h', 'bars': 12}}]}

    # Call 1 (miss): builds workspace, stores cache
    with patch.object(c04_tool, '_build_workspace', return_value=(fake_ws, None)) as bw:
        c04_tool.main(['--config', str(cfg_path), 'batch', '--args-json', json.dumps(batch_args)])
        assert bw.call_count == 1
    out1 = json.loads(capsys.readouterr().out)
    assert out1['results'][0]['ok'] is True
    assert out1['results'][0].get('cache_hit') is not True

    # Call 2 (hit): skips _build_workspace entirely!
    with patch.object(c04_tool, '_build_workspace', side_effect=AssertionError('must not build workspace on full cache hit')):
        c04_tool.main(['--config', str(cfg_path), 'batch', '--args-json', json.dumps(batch_args)])
    out2 = json.loads(capsys.readouterr().out)
    assert out2['results'][0]['ok'] is True
    assert out2['results'][0]['cache_hit'] is True

    trace_rows = [json.loads(line) for line in (out_dir / 'c04_tool_trace.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    assert trace_rows[-1]['cache_hit'] is True


def test_wp5_c03_read_cache_hit_invalidation_and_error_skip(tmp_path: Path):
    r, cfg, out_dir = _make_c03_research(tmp_path)
    try:
        rows = [{'symbol': 'BTCUSDT', 'lane': '1h', 'status': 'evaluated', 'val': 42}]
        h = r.store.put(rows, r.provenance('test_table'))['handle']
        args = {'handle': h, 'columns': ['symbol', 'val']}

        # Miss on first lookup
        key1, hit1 = c03_tool._c03_read_cache_lookup(out_dir, r, cfg, 'inspect_result_table', args)
        assert key1 is not None and hit1 is None

        # Store valid response -> hit on second lookup
        c03_tool._c03_read_cache_store(out_dir, key1, 'inspect_result_table', '{"ok":true}')
        key2, hit2 = c03_tool._c03_read_cache_lookup(out_dir, r, cfg, 'inspect_result_table', args)
        assert key2 == key1 and hit2 == '{"ok":true}'

        # Cross-run isolation: different run_id changes key & misses
        cfg_other = dict(cfg, run_id='other-run-id')
        r.run_id = 'other-run-id'
        key_other, hit_other = c03_tool._c03_read_cache_lookup(out_dir, r, cfg_other, 'inspect_result_table', args)
        assert key_other != key1 and hit_other is None
        r.run_id = cfg['run_id']

        # Handle file mutation invalidates cache key
        hp = Path(r.store.root) / f'{h}.json'
        old = hp.read_text(encoding='utf-8')
        time.sleep(0.01)
        hp.write_text(old + '\n', encoding='utf-8')
        key_mut, hit_mut = c03_tool._c03_read_cache_lookup(out_dir, r, cfg, 'inspect_result_table', args)
        assert key_mut != key1 and hit_mut is None

        # Live/network tools are never eligible for read cache
        klive, hlive = c03_tool._c03_read_cache_lookup(out_dir, r, cfg, 'native_l2_depth', {'symbol': 'BTCUSDT'})
        assert klive is None and hlive is None
    finally:
        r.close()


def test_wp5_concurrent_atomic_cache_writes(tmp_path: Path):
    out_dir = tmp_path / 'out'
    cfg = {'output_dir': str(out_dir), 'enable_read_cache': True}

    def writer(i: int):
        c04_tool._read_cache_store(cfg, 'k' * 64, 'frozen_bars', json.dumps({'i': i}))
        c03_tool._c03_read_cache_store(out_dir, 'c' * 64, 'inspect_result_table', json.dumps({'i': i}))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(writer, range(40)))

    c04_rec = json.loads((out_dir / 'c04_read_cache' / ('k' * 64 + '.json')).read_text(encoding='utf-8'))
    c03_rec = json.loads((out_dir / 'c03_read_cache' / ('c' * 64 + '.json')).read_text(encoding='utf-8'))
    assert json.loads(c04_rec['output_text'])['i'] in range(40)
    assert json.loads(c03_rec['output_text'])['i'] in range(40)
    # Zero leftover temp files
    assert not list((out_dir / 'c04_read_cache').glob('.*.tmp'))
    assert not list((out_dir / 'c03_read_cache').glob('.*.tmp'))


def test_wp5_cold_vs_warm_snapshot_benchmark(tmp_path: Path):
    snap_dir = tmp_path / 'bench_snap'
    cache_dir = tmp_path / 'bench_cache'
    # 50 symbols x 200 bars = 10,000 rows to measure real I/O + full-table-scan savings
    syms = tuple(f'SYM{i:02d}USDT' for i in range(50))
    _db, digest, cutoff_ms = _build_snapshot_dir(snap_dir, run_id='run-bench', symbols=syms, bars_per_sym=200)

    t0 = time.perf_counter()
    with c04_frozen.FrozenSnapshot(snap_dir, expected_run_id='run-bench', expected_cutoff_ms=cutoff_ms, expected_sha256=digest, cache_dir=cache_dir) as s:
        assert s.verification_cache_hit is False
    cold_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    for _ in range(5):
        with c04_frozen.FrozenSnapshot(snap_dir, expected_run_id='run-bench', expected_cutoff_ms=cutoff_ms, expected_sha256=digest, cache_dir=cache_dir) as s:
            assert s.verification_cache_hit is True
    warm_cum_ms = (time.perf_counter() - t1) * 1000.0
    warm_avg_ms = warm_cum_ms / 5.0
    assert warm_avg_ms < cold_ms
