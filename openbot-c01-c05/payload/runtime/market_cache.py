"""Persistent operational native market cache (market_cache_v2.sqlite),
full-depth 15M->1H/4H aggregation & splice parity, dynamic COIN/COIN_RWA/INDEX taxonomy,
and immutable per-run evidence_snapshot.sqlite + run_manifest.json export.
"""
import hashlib
import json
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import comp01_core as core
import c03_math as cm
from c03_evidence import digest, write_json
from comp01_core import atomic_replace_with_retry, TRANSIENT_WINERRORS

CACHE_SCHEMA_VERSION = 'openbot-market-cache-v2'
SNAPSHOT_SCHEMA_VERSION = 'openbot-evidence-snapshot-v1'
MANIFEST_SCHEMA_VERSION = 'openbot-run-manifest-v1'

# Type-appropriate reference metadata TTLs (seconds); never a blanket 1h TTL.
METADATA_CACHE_TTLS_S = {
    'funding_info': 3600,          # Adjusted funding cadence metadata (changes rarely; 1h)
    'exchange_info': 21600,        # Contract specs / tick sizes / trading status (6h)
    'symbol_meta': 21600,          # Symbol precision / lot metadata (6h)
    'contract_taxonomy': 21600,    # COIN / COIN_RWA / INDEX classification (6h)
}


def read_cached_json_with_ttl(path, *, ttl_s, now_ms=None):
    """Read a disk-backed JSON metadata cache envelope if present and fresh within ttl_s.

    Returns {'payload': ..., 'fetched_ms': int, 'age_ms': int, 'ttl_s': float,
    'source': str|None, 'cache_key': str|None} or None if missing, corrupt, or expired.
    Never raises on corrupt/locked cache files so callers can fall back cleanly.
    """
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or ttl_s <= 0:
        raise ValueError('ttl_s must be positive number')
    p = Path(path)
    if not p.is_file() or p.is_symlink():
        return None
    try:
        env = json.loads(p.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(env, dict) or env.get('schema') != 'openbot-metadata-cache-v1':
        return None
    fetched_ms = env.get('fetched_ms')
    if type(fetched_ms) is not int or fetched_ms < 0:
        return None
    cur_ms = _now_ms() if now_ms is None else int(now_ms)
    age_ms = cur_ms - fetched_ms
    stored_ttl = env.get('ttl_s')
    effective_ttl = min(ttl_s, stored_ttl) if (
        type(stored_ttl) in (int, float) and math.isfinite(stored_ttl) and stored_ttl > 0
    ) else ttl_s
    if age_ms < 0 or age_ms > int(effective_ttl * 1000):
        return None
    return {
        'payload': env.get('payload'),
        'fetched_ms': fetched_ms,
        'age_ms': age_ms,
        'ttl_s': float(effective_ttl),
        'source': env.get('source'),
        'cache_key': env.get('cache_key'),
    }


def write_cached_json(path, payload, *, fetched_ms=None, ttl_s=None, source=None, cache_key=None):
    """Atomically persist a JSON metadata cache envelope using bounded Windows retry."""
    import uuid
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    ts = _now_ms() if fetched_ms is None else int(fetched_ms)
    env = {
        'schema': 'openbot-metadata-cache-v1',
        'fetched_ms': ts,
        'ttl_s': float(ttl_s) if ttl_s is not None else None,
        'source': source,
        'cache_key': cache_key,
        'payload': payload,
    }
    raw = json.dumps(env, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n'
    tmp = p.with_name(f'.{uuid.uuid4().hex[:12]}.tmp')
    try:
        with tmp.open('x', encoding='utf-8', newline='\n') as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        atomic_replace_with_retry(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)
    return env


def read_compatible_bars(
    cache_path,
    symbol,
    lane,
    *,
    max_end_ms=None,
    min_start_ms=None,
    limit=500,
    allowed_sources=('native', 'agg_15m'),
    require_contiguous=False,
    busy_timeout_ms=1000,
):
    """Short, read-only, bounded lookup of compatible closed bars from market_cache_v2.sqlite.

    Designed for C05 reuse without depending on an active research session:
    - Opens strictly read-only (`?mode=ro` URI, `PRAGMA query_only=ON`, short busy_timeout).
    - Never creates, writes, or blocks long on the research cache.
    - Never serves bars closing after `max_end_ms` (if supplied) or with incompatible source.
    - Never raises on missing/locked/corrupt cache: returns structured status + `rows: []`
      so callers can fall back independently to REST acquisition.
    """
    if lane not in ALL_LANES:
        return {'status': 'incompatible', 'reason': f'unsupported_lane:{lane}', 'rows': [], 'bar_count': 0, 'source': 'market_cache_v2'}
    if not isinstance(symbol, str) or not symbol.strip():
        return {'status': 'incompatible', 'reason': 'invalid_symbol', 'rows': [], 'bar_count': 0, 'source': 'market_cache_v2'}
    if type(limit) is not int or limit < 1:
        raise ValueError('limit must be integer >= 1')
    cap = min(limit, 2000)
    p = Path(cache_path) if cache_path else None
    if p is None or not p.is_file() or p.is_symlink():
        return {'status': 'missing', 'reason': 'cache_file_absent', 'rows': [], 'bar_count': 0, 'source': 'market_cache_v2'}
    timeout_ms = max(100, min(int(busy_timeout_ms), 5000))
    conn = None
    try:
        conn = sqlite3.connect(p.resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout_ms / 1000.0)
        conn.execute('PRAGMA query_only=ON;')
        conn.execute(f'PRAGMA busy_timeout={timeout_ms};')
        meta_row = conn.execute(
            'SELECT symbol, lane, contract_type, first_open_ms, last_closed_ms, bar_count, last_native_verified_ms, status, updated_at_ms '
            'FROM series_meta WHERE symbol=? AND lane=?',
            (symbol, lane),
        ).fetchone()
        meta = (
            {
                'symbol': meta_row[0], 'lane': meta_row[1], 'contract_type': meta_row[2],
                'first_open_ms': meta_row[3], 'last_closed_ms': meta_row[4], 'bar_count': meta_row[5],
                'last_native_verified_ms': meta_row[6], 'status': meta_row[7], 'updated_at_ms': meta_row[8],
            }
            if meta_row else None
        )
        where = ['symbol=?', 'lane=?']
        params = [symbol, lane]
        if max_end_ms is not None:
            where.append('close_time_ms<=?')
            params.append(int(max_end_ms))
        if min_start_ms is not None:
            where.append('open_time_ms>=?')
            params.append(int(min_start_ms))
        if allowed_sources:
            src_list = tuple(str(s) for s in allowed_sources)
            ph = ','.join('?' for _ in src_list)
            where.append(f'source IN ({ph})')
            params.extend(src_list)
        q = (
            'SELECT open_time_ms, close_time_ms, o, h, l, c, v, qv, tb, tq, trade_count, source '
            f'FROM klines WHERE {" AND ".join(where)} ORDER BY open_time_ms DESC LIMIT ?'
        )
        raw_rows = list(reversed(conn.execute(q, (*params, cap)).fetchall()))
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        st_kind = 'locked' if ('locked' in msg or 'busy' in msg) else 'error'
        return {'status': st_kind, 'reason': f'sqlite_{st_kind}:{str(exc)[:120]}', 'rows': [], 'bar_count': 0, 'source': 'market_cache_v2'}
    except (OSError, sqlite3.Error, ValueError) as exc:
        return {'status': 'error', 'reason': f'{type(exc).__name__}:{str(exc)[:120]}', 'rows': [], 'bar_count': 0, 'source': 'market_cache_v2'}
    finally:
        if conn is not None:
            conn.close()

    if not raw_rows:
        return {
            'status': 'empty',
            'reason': 'no_matching_closed_bars',
            'rows': [],
            'bar_count': 0,
            'meta': meta,
            'gap_detected': bool(meta and meta.get('status') == 'gap_detected'),
            'first_open_ms': None,
            'last_closed_ms': None,
            'source': 'market_cache_v2',
        }
    rows = [
        {
            't': r[0], 'ct': r[1], 'o': r[2], 'h': r[3], 'l': r[4], 'c': r[5],
            'v': r[6], 'qv': r[7], 'tb': r[8], 'tq': r[9], 'tc': r[10], 'source': r[11],
        }
        for r in raw_rows
    ]
    cont = core.continuity_report(rows, lane)
    if require_contiguous and not cont['present']:
        return {
            'status': 'incompatible',
            'reason': 'non_contiguous_cached_slice',
            'rows': [],
            'bar_count': 0,
            'available_bar_count': len(rows),
            'meta': meta,
            'coverage': cont,
            'gap_detected': True,
            'first_open_ms': rows[0]['t'],
            'last_closed_ms': rows[-1]['ct'],
            'source': 'market_cache_v2',
        }
    sources_seen = sorted({r['source'] for r in rows})
    return {
        'status': 'ok',
        'reason': None,
        'rows': rows,
        'bar_count': len(rows),
        'meta': meta,
        'coverage': cont,
        'sources_seen': sources_seen,
        'gap_detected': bool((meta and meta.get('status') == 'gap_detected') or not cont['present']),
        'first_open_ms': rows[0]['t'],
        'last_closed_ms': rows[-1]['ct'],
        'source': 'market_cache_v2',
    }


def read_compatible_history(cache_path, symbol, lane, *, max_end_ms=None, limit=500, **kwargs):
    """Alias for `read_compatible_bars` returning read-only bounded cache result dict."""
    return read_compatible_bars(cache_path, symbol, lane, max_end_ms=max_end_ms, limit=limit, **kwargs)

ALL_LANES = ('1d', '4h', '1h', '15m')
INTRADAY_LANES = ('4h', '1h', '15m')
AGG_FACTOR = {'1h': 4, '4h': 16}
GOLD_RWA_SYMBOLS = frozenset({'PAXGUSDT', 'XAUTUSDT'})
GOLD_RWA_KEYWORDS = ('GOLD', 'XAU', 'PAXG', 'XAUT', 'PRECIOUS')

DEFAULT_RETENTION = {'1d': 210, '4h': 260, '1h': 300, '15m': 384}
DEFAULT_ANALYTICAL_DEPTHS = {'1d': 180, '4h': 210, '1h': 240, '15m': 288}


def _now_ms():
    return int(time.time() * 1000)


def _iso_utc(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3] + 'Z'


def expected_last_open_ms(cutoff_ms, lane):
    step = core.IV_MS[lane]
    return ((cutoff_ms + 1) // step - 1) * step


def classify_contract(symbol_entry):
    """Dynamic taxonomy separating COIN, COIN_RWA (with gold tag), and INDEX."""
    sym = symbol_entry.get('symbol', '')
    utype = symbol_entry.get('underlyingType', 'UNKNOWN')
    subtypes = symbol_entry.get('underlyingSubType') or []
    if not isinstance(subtypes, list):
        subtypes = []
    sub_upper = [str(s).upper() for s in subtypes]
    if utype != 'COIN':
        return 'INDEX', False
    if 'RWA' in sub_upper or sym in GOLD_RWA_SYMBOLS:
        is_gold = (
            sym in GOLD_RWA_SYMBOLS
            or any(any(kw in st for kw in GOLD_RWA_KEYWORDS) for st in sub_upper)
        )
        return 'COIN_RWA', is_gold
    return 'COIN', False


def parse_universe_taxonomy(exchange_info, ticker24h=None, top_n=50, pinned=('BTCUSDT', 'ETHUSDT')):
    """Extract all trading USDT USD-M perpetuals with COIN/COIN_RWA/INDEX taxonomy and top_n tag.

    Preserves non-trading/SETTLING contracts separately so operational cache can mark them delisted
    without deleting historical replay data.
    """
    ticker_vol = {}
    if ticker24h:
        for r in ticker24h:
            if isinstance(r, dict) and 'symbol' in r:
                try:
                    qv = float(r['quoteVolume'])
                    if math.isfinite(qv) and qv >= 0:
                        ticker_vol[r['symbol']] = qv
                except (KeyError, TypeError, ValueError):
                    continue

    active = {}
    delisted = {}
    seen = set()
    for s in exchange_info.get('symbols', []):
        if s.get('contractType') != 'PERPETUAL' or s.get('quoteAsset') != 'USDT' or s.get('marginAsset') != 'USDT':
            continue
        sym = s.get('symbol', '')
        if not isinstance(sym, str) or not sym.endswith('USDT') or not sym.isalnum():
            continue
        if sym in seen:
            continue
        seen.add(sym)
        ctype, is_gold = classify_contract(s)
        onboard = s.get('onboardDate')
        lifecycle_key = f"{sym}:{onboard}" if onboard is not None else sym
        rec = {
            'symbol': sym,
            'contract_type': ctype,
            'is_gold_rwa': bool(is_gold),
            'underlyingType': s.get('underlyingType', 'UNKNOWN'),
            'underlyingSubType': s.get('underlyingSubType', []),
            'onboardDate': onboard,
            'lifecycle_key': lifecycle_key,
            'exchange_status': s.get('status', 'UNKNOWN'),
            'quote_volume_24h': ticker_vol.get(sym),
            'in_top50_turnover': False,
        }
        if s.get('status') == 'TRADING':
            active[sym] = rec
        else:
            delisted[sym] = rec

    coin_eligible = sorted(s for s, r in active.items() if r['contract_type'] in ('COIN', 'COIN_RWA'))
    coin_pure = sorted(s for s, r in active.items() if r['contract_type'] == 'COIN')
    coin_rwa = sorted(s for s, r in active.items() if r['contract_type'] == 'COIN_RWA')
    coin_rwa_gold = sorted(s for s, r in active.items() if r['contract_type'] == 'COIN_RWA' and r['is_gold_rwa'])
    index_syms = sorted(s for s, r in active.items() if r['contract_type'] == 'INDEX')

    ranked = sorted(
        ((s, active[s]['quote_volume_24h']) for s in active if active[s]['quote_volume_24h'] is not None),
        key=lambda kv: (-kv[1], kv[0]),
    )
    top_set = set(dict.fromkeys([*(p for p in pinned if p in active), *(s for s, _ in ranked[:top_n])]))
    for s in top_set:
        active[s]['in_top50_turnover'] = True

    universe_hash = hashlib.sha256(
        json.dumps(
            {
                'coin': coin_eligible,
                'rwa': coin_rwa,
                'index': index_syms,
            },
            separators=(',', ':'),
            sort_keys=True,
        ).encode('utf-8')
    ).hexdigest()

    return {
        'eligible_all': sorted(active),
        'eligible_coin': coin_eligible,
        'coin_pure': coin_pure,
        'coin_rwa': coin_rwa,
        'coin_rwa_gold': coin_rwa_gold,
        'index_symbols': index_syms,
        'delisted_symbols': sorted(delisted),
        'top50_cohort': sorted(top_set),
        'metadata': active,
        'delisted_metadata': delisted,
        'universe_hash': universe_hash,
    }


def aggregate_15m_to_lane(rows_15m, target_lane, cutoff_ms, prefix_15m=()):
    """Aggregate complete exchange-aligned 15m closed buckets into 1h (4b) or 4h (16b) bars.

    Preserves integer trade_count sums when ALL bars in a bucket carry integer trade_count;
    leaves trade_count None if ANY bar lacks it (never coerces missing legacy counts to zero).
    """
    if target_lane not in AGG_FACTOR:
        raise ValueError(f'unsupported aggregation target lane: {target_lane}')
    factor = AGG_FACTOR[target_lane]
    step_15m = core.IV_MS['15m']
    step_out = core.IV_MS[target_lane]
    core._integer(cutoff_ms, 'cutoff_ms', 0)

    by_open = {}
    for src in (prefix_15m, rows_15m):
        for r in src:
            if r['ct'] <= cutoff_ms and r['t'] % step_15m == 0 and r['ct'] == r['t'] + step_15m - 1:
                if core._row_error(r) is None:
                    by_open[r['t']] = r

    buckets = {}
    unclosed = {}
    for t, r in by_open.items():
        b_open = (t // step_out) * step_out
        if b_open + step_out - 1 > cutoff_ms:
            unclosed.setdefault(b_open, 0)
            unclosed[b_open] += 1
            continue
        buckets.setdefault(b_open, {})[t] = r

    out = []
    skipped = []
    for b_open in sorted(buckets):
        b_map = buckets[b_open]
        expected_opens = [b_open + i * step_15m for i in range(factor)]
        if len(b_map) != factor or any(eo not in b_map for eo in expected_opens):
            skipped.append({'bucket_open_ms': b_open, 'n_bars': len(b_map), 'expected': factor, 'reason': 'incomplete_bucket'})
            continue
        seg = [b_map[eo] for eo in expected_opens]
        tq_all = all(x.get('tq') is not None for x in seg)
        tc_all = all(x.get('tc') is not None for x in seg)
        out.append({
            't': b_open,
            'ct': b_open + step_out - 1,
            'o': seg[0]['o'],
            'h': max(x['h'] for x in seg),
            'l': min(x['l'] for x in seg),
            'c': seg[-1]['c'],
            'v': sum(x['v'] for x in seg),
            'qv': sum(x['qv'] for x in seg),
            'tb': sum(x['tb'] for x in seg),
            'tq': sum(x['tq'] for x in seg) if tq_all else None,
            'tc': sum(x['tc'] for x in seg) if tc_all else None,
            'source': 'agg_15m',
        })
    for b_open in sorted(unclosed):
        skipped.append({'bucket_open_ms': b_open, 'n_bars': unclosed[b_open], 'expected': factor, 'reason': 'unclosed_bucket_past_cutoff'})
    return out, skipped


def splice_higher_lane(native_rows, agg_rows, lane, cutoff_ms):
    """Splice native prefix with complete aligned agg_15m tail; reject gaps/duplicates/off-grid."""
    step = core.IV_MS[lane]
    native_closed = sorted((r for r in native_rows if r['ct'] <= cutoff_ms), key=lambda r: r['t'])
    agg_closed = sorted((r for r in agg_rows if r['ct'] <= cutoff_ms), key=lambda r: r['t'])
    if not agg_closed:
        return native_closed, {'native_prefix_bars': len(native_closed), 'aggregated_tail_bars': 0, 'status': 'no_agg_bars'}
    if len({r['t'] for r in native_closed}) != len(native_closed):
        return [], {'status': 'invalid', 'reason': 'duplicate_native_timestamps'}
    if len({r['t'] for r in agg_closed}) != len(agg_closed):
        return [], {'status': 'invalid', 'reason': 'duplicate_agg_timestamps'}

    first_agg_t = agg_closed[0]['t']
    prefix = [r for r in native_closed if r['t'] < first_agg_t]
    spliced = prefix + agg_closed
    err = core._window_error(spliced, step)
    if err:
        return [], {'status': 'invalid', 'reason': err}
    return spliced, {
        'status': 'ok',
        'native_prefix_bars': len(prefix),
        'aggregated_tail_bars': len(agg_closed),
        'first_agg_open_ms': first_agg_t,
        'last_agg_open_ms': agg_closed[-1]['t'],
        'total_bars': len(spliced),
    }


def _close_num(a, b, rel_tol=1e-12, abs_tol=1e-12):
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return math.isclose(float(a), float(b), rel_tol=rel_tol, abs_tol=abs_tol)


def verify_splice_parity(native_rows, spliced_rows, lane, cutoff_ms, rel_tol=1e-12, abs_tol=1e-12):
    """Compare native vs spliced series on exact t/ct/OHLC, exact int trade_count, tolerant volumes, and structural math."""
    nat = [r for r in native_rows if r['ct'] <= cutoff_ms]
    spl = [r for r in spliced_rows if r['ct'] <= cutoff_ms]
    if len(nat) != len(spl):
        return {'parity_ok': False, 'reason': 'length_mismatch', 'native_len': len(nat), 'spliced_len': len(spl)}
    mismatches = {}
    max_rel = {}
    for a, b in zip(nat, spl):
        for k in ('t', 'ct', 'o', 'h', 'l', 'c'):
            if a[k] != b[k]:
                mismatches[k] = mismatches.get(k, 0) + 1
        if a.get('tc') is not None and b.get('tc') is not None and a['tc'] != b['tc']:
            mismatches['tc'] = mismatches.get('tc', 0) + 1
        for k in ('v', 'qv', 'tb', 'tq'):
            va, vb = a.get(k), b.get(k)
            if (va is None) != (vb is None):
                mismatches[k] = mismatches.get(k, 0) + 1
                continue
            if va is None:
                continue
            diff = abs(float(va) - float(vb))
            scale = max(abs(float(va)), abs(float(vb)), 1.0)
            rel = diff / scale if max(abs(float(va)), abs(float(vb))) > 0 else 0.0
            if rel > max_rel.get(k, 0.0):
                max_rel[k] = rel
            if not _close_num(va, vb, rel_tol=rel_tol, abs_tol=abs_tol):
                mismatches[k] = mismatches.get(k, 0) + 1

    # Structural math parity (exact classifications / timestamps; tiny FP tolerance on continuous floats)
    struct_issues = []
    if len(nat) >= 33:
        atr_n, atr_s = core.atr_pct(nat, 14, cutoff_ms=cutoff_ms), core.atr_pct(spl, 14, cutoff_ms=cutoff_ms)
        if atr_n.get('status') != atr_s.get('status') or not _close_num(atr_n.get('atr_pct'), atr_s.get('atr_pct'), 1e-10, 1e-12):
            struct_issues.append('atr_pct_14')
        rrp_n = core.rolling_range_percentile(nat, 32, cutoff_ms=cutoff_ms, past_only=True, tie_mode='midrank')
        rrp_s = core.rolling_range_percentile(spl, 32, cutoff_ms=cutoff_ms, past_only=True, tie_mode='midrank')
        if rrp_n.get('status') != rrp_s.get('status') or not _close_num(rrp_n.get('percentile'), rrp_s.get('percentile'), 1e-10, 1e-12):
            struct_issues.append('rrp_32')
        vw_n = core.vwap(nat, method='quote_base', cutoff_ms=cutoff_ms, last_n=32)
        vw_s = core.vwap(spl, method='quote_base', cutoff_ms=cutoff_ms, last_n=32)
        if vw_n.get('status') != vw_s.get('status') or not _close_num(vw_n.get('vwap'), vw_s.get('vwap'), 1e-10, 1e-12):
            struct_issues.append('vwap_32')
        sw_n = cm.strict_swings_causal(nat, k=3, cutoff_ms=cutoff_ms)
        sw_s = cm.strict_swings_causal(spl, k=3, cutoff_ms=cutoff_ms)
        if sw_n.get('pivots') != sw_s.get('pivots'):
            struct_issues.append('strict_swings_k3')
        fc_n = cm.frozen_range_chronology(nat, 24, 8, cutoff_ms=cutoff_ms)
        fc_s = cm.frozen_range_chronology(spl, 24, 8, cutoff_ms=cutoff_ms)
        if (
            fc_n.get('status') != fc_s.get('status')
            or fc_n.get('close_counts') != fc_s.get('close_counts')
            or fc_n.get('first_event') != fc_s.get('first_event')
            or not _close_num(fc_n.get('obs_vs_ref_qv_ratio'), fc_s.get('obs_vs_ref_qv_ratio'), 1e-10, 1e-12)
        ):
            struct_issues.append('frozen_range_chronology')

    ok = not mismatches and not struct_issues
    return {
        'parity_ok': ok,
        'lane': lane,
        'bars_compared': len(nat),
        'mismatches': mismatches,
        'max_rel_diff': max_rel,
        'structural_issues': struct_issues,
        'rel_tol': rel_tol,
        'abs_tol': abs_tol,
    }


class MarketCache:
    """Mutable operational SQLite cache (`state/market_cache_v2.sqlite`, WAL, WITHOUT ROWID)."""

    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA journal_mode=WAL;')
            conn.execute('PRAGMA synchronous=NORMAL;')
            conn.execute('PRAGMA busy_timeout=30000;')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self):
        with self._conn() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS klines (
                    symbol TEXT NOT NULL,
                    lane TEXT NOT NULL,
                    open_time_ms INTEGER NOT NULL,
                    close_time_ms INTEGER NOT NULL,
                    o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL, c REAL NOT NULL,
                    v REAL NOT NULL, qv REAL NOT NULL, tb REAL NOT NULL, tq REAL NOT NULL,
                    trade_count INTEGER,
                    source TEXT NOT NULL,
                    PRIMARY KEY (symbol, lane, open_time_ms)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS series_meta (
                    symbol TEXT NOT NULL,
                    lane TEXT NOT NULL,
                    contract_type TEXT NOT NULL,
                    first_open_ms INTEGER NOT NULL,
                    last_closed_ms INTEGER NOT NULL,
                    bar_count INTEGER NOT NULL,
                    last_native_verified_ms INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    updated_at_ms INTEGER NOT NULL,
                    PRIMARY KEY (symbol, lane)
                ) WITHOUT ROWID;

                CREATE TABLE IF NOT EXISTS contract_meta (
                    symbol TEXT PRIMARY KEY,
                    contract_type TEXT NOT NULL,
                    is_gold_rwa INTEGER NOT NULL DEFAULT 0,
                    onboard_date INTEGER,
                    lifecycle_key TEXT NOT NULL,
                    in_top50_turnover INTEGER NOT NULL DEFAULT 0,
                    exchange_status TEXT NOT NULL,
                    underlying_sub_type TEXT,
                    updated_at_ms INTEGER NOT NULL
                ) WITHOUT ROWID;
            """)

    def sync_contract_taxonomy(self, taxonomy):
        """Update contract_meta, detect lifecycle/relisting changes, and mark delisted contracts."""
        now = _now_ms()
        relisted = []
        delisted_marked = []
        with self._conn() as c:
            existing = {r['symbol']: dict(r) for r in c.execute('SELECT symbol, lifecycle_key, contract_type FROM contract_meta')}
            for sym, rec in taxonomy['metadata'].items():
                old = existing.get(sym)
                if old and old['lifecycle_key'] != rec['lifecycle_key']:
                    # Symbol lifecycle reuse: archive/clear old klines so unrelated histories never splice.
                    c.execute('DELETE FROM klines WHERE symbol=?', (sym,))
                    c.execute('DELETE FROM series_meta WHERE symbol=?', (sym,))
                    relisted.append({'symbol': sym, 'old_lifecycle': old['lifecycle_key'], 'new_lifecycle': rec['lifecycle_key']})
                c.execute(
                    """INSERT INTO contract_meta
                       (symbol, contract_type, is_gold_rwa, onboard_date, lifecycle_key, in_top50_turnover, exchange_status, underlying_sub_type, updated_at_ms)
                       VALUES (?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(symbol) DO UPDATE SET
                         contract_type=excluded.contract_type,
                         is_gold_rwa=excluded.is_gold_rwa,
                         onboard_date=excluded.onboard_date,
                         lifecycle_key=excluded.lifecycle_key,
                         in_top50_turnover=excluded.in_top50_turnover,
                         exchange_status=excluded.exchange_status,
                         underlying_sub_type=excluded.underlying_sub_type,
                         updated_at_ms=excluded.updated_at_ms""",
                    (
                        sym, rec['contract_type'], int(bool(rec['is_gold_rwa'])), rec['onboardDate'],
                        rec['lifecycle_key'], int(bool(rec['in_top50_turnover'])), rec['exchange_status'],
                        json.dumps(rec['underlyingSubType'], ensure_ascii=False), now,
                    ),
                )
            active_syms = set(taxonomy['eligible_all'])
            for sym in list(existing):
                if sym not in active_syms:
                    c.execute("UPDATE contract_meta SET exchange_status='DELISTED', in_top50_turnover=0, updated_at_ms=? WHERE symbol=?", (now, sym))
                    c.execute("UPDATE series_meta SET status='delisted', updated_at_ms=? WHERE symbol=?", (now, sym))
                    delisted_marked.append(sym)
        return {'relisted': relisted, 'delisted_marked': delisted_marked}

    def upsert_klines(self, symbol, lane, rows, contract_type='COIN', source='native', last_native_verified_ms=None, expected_depth=None):
        """Transactionally upsert closed klines and refresh per-series watermark in series_meta."""
        if lane not in ALL_LANES:
            raise ValueError(f'unknown lane: {lane}')
        if source not in ('native', 'agg_15m'):
            raise ValueError(f'invalid source: {source}')
        if not rows:
            return None
        step = core.IV_MS[lane]
        now = _now_ms()
        cleaned = []
        for r in rows:
            err = core._row_error(r)
            if err:
                raise ValueError(f'invalid kline row for {symbol} {lane}: {err}')
            if r['t'] % step != 0 or r['ct'] != r['t'] + step - 1:
                raise ValueError(f'off-grid kline row for {symbol} {lane}: t={r["t"]}')
            tq_val = r.get('tq')
            if tq_val is None:
                raise ValueError(f'tq required in market_cache_v2 for {symbol} {lane}')
            tc_val = r.get('tc')
            if tc_val is not None and (type(tc_val) is not int or tc_val < 0):
                raise ValueError(f'invalid trade_count for {symbol} {lane}: {tc_val!r}')
            row_src = r.get('source', source)
            if row_src not in ('native', 'agg_15m'):
                row_src = source
            cleaned.append((
                symbol, lane, int(r['t']), int(r['ct']),
                float(r['o']), float(r['h']), float(r['l']), float(r['c']),
                float(r['v']), float(r['qv']), float(r['tb']), float(tq_val),
                tc_val, row_src,
            ))

        with self._conn() as c:
            c.executemany(
                """INSERT INTO klines
                   (symbol, lane, open_time_ms, close_time_ms, o, h, l, c, v, qv, tb, tq, trade_count, source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(symbol, lane, open_time_ms) DO UPDATE SET
                     close_time_ms=excluded.close_time_ms,
                     o=excluded.o, h=excluded.h, l=excluded.l, c=excluded.c,
                     v=excluded.v, qv=excluded.qv, tb=excluded.tb, tq=excluded.tq,
                     trade_count=COALESCE(excluded.trade_count, klines.trade_count),
                     source=excluded.source""",
                cleaned,
            )
            stats = c.execute(
                'SELECT MIN(open_time_ms), MAX(close_time_ms), COUNT(*), MAX(open_time_ms) FROM klines WHERE symbol=? AND lane=?',
                (symbol, lane),
            ).fetchone()
            first_open, last_closed, bar_count, last_open = stats
            span_expected = ((last_open - first_open) // step) + 1
            if bar_count != span_expected:
                status = 'gap_detected'
            elif expected_depth is not None and bar_count < expected_depth:
                status = 'short_history'
            else:
                status = 'ok'
            old_meta = c.execute('SELECT last_native_verified_ms FROM series_meta WHERE symbol=? AND lane=?', (symbol, lane)).fetchone()
            lnv = last_native_verified_ms if last_native_verified_ms is not None else (
                now if source == 'native' else (old_meta[0] if old_meta else 0)
            )
            c.execute(
                """INSERT INTO series_meta
                   (symbol, lane, contract_type, first_open_ms, last_closed_ms, bar_count, last_native_verified_ms, status, updated_at_ms)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(symbol, lane) DO UPDATE SET
                     contract_type=excluded.contract_type,
                     first_open_ms=excluded.first_open_ms,
                     last_closed_ms=excluded.last_closed_ms,
                     bar_count=excluded.bar_count,
                     last_native_verified_ms=excluded.last_native_verified_ms,
                     status=excluded.status,
                     updated_at_ms=excluded.updated_at_ms""",
                (symbol, lane, contract_type, first_open, last_closed, bar_count, lnv, status, now),
            )
            return {
                'symbol': symbol, 'lane': lane, 'contract_type': contract_type,
                'first_open_ms': first_open, 'last_closed_ms': last_closed,
                'bar_count': bar_count, 'last_native_verified_ms': lnv, 'status': status,
            }

    def get_meta(self, symbol, lane):
        with self._conn() as c:
            r = c.execute('SELECT * FROM series_meta WHERE symbol=? AND lane=?', (symbol, lane)).fetchone()
            return dict(r) if r else None

    def get_all_meta(self, lane=None):
        with self._conn() as c:
            if lane:
                rows = c.execute('SELECT * FROM series_meta WHERE lane=? ORDER BY symbol', (lane,)).fetchall()
            else:
                rows = c.execute('SELECT * FROM series_meta ORDER BY symbol, lane').fetchall()
            return [dict(r) for r in rows]

    def get_contract_meta(self, symbol=None):
        with self._conn() as c:
            if symbol:
                r = c.execute('SELECT * FROM contract_meta WHERE symbol=?', (symbol,)).fetchone()
                return dict(r) if r else None
            return {r['symbol']: dict(r) for r in c.execute('SELECT * FROM contract_meta ORDER BY symbol').fetchall()}

    def load_klines(self, symbol, lane, cutoff_ms=None, limit=None):
        """Load closed klines ordered chronologically; limit returns the latest N bars."""
        params = [symbol, lane]
        where = 'symbol=? AND lane=?'
        if cutoff_ms is not None:
            where += ' AND close_time_ms<=?'
            params.append(int(cutoff_ms))
        with self._conn() as c:
            if limit is not None:
                rows = c.execute(
                    f'SELECT open_time_ms, close_time_ms, o, h, l, c, v, qv, tb, tq, trade_count, source FROM klines WHERE {where} ORDER BY open_time_ms DESC LIMIT ?',
                    (*params, int(limit)),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = c.execute(
                    f'SELECT open_time_ms, close_time_ms, o, h, l, c, v, qv, tb, tq, trade_count, source FROM klines WHERE {where} ORDER BY open_time_ms ASC',
                    params,
                ).fetchall()
        return [
            {
                't': r[0], 'ct': r[1], 'o': r[2], 'h': r[3], 'l': r[4], 'c': r[5],
                'v': r[6], 'qv': r[7], 'tb': r[8], 'tq': r[9], 'tc': r[10], 'source': r[11],
            }
            for r in rows
        ]

    def load_klines_bulk(self, symbols, lane, cutoff_ms=None, limit=None):
        """Fast bulk read of one lane across many symbols (preserves slice depth)."""
        out = {}
        with self._conn() as c:
            for s in symbols:
                if cutoff_ms is not None:
                    q = 'SELECT open_time_ms, close_time_ms, o, h, l, c, v, qv, tb, tq, trade_count, source FROM klines WHERE symbol=? AND lane=? AND close_time_ms<=? ORDER BY open_time_ms '
                    params = (s, lane, int(cutoff_ms))
                else:
                    q = 'SELECT open_time_ms, close_time_ms, o, h, l, c, v, qv, tb, tq, trade_count, source FROM klines WHERE symbol=? AND lane=? ORDER BY open_time_ms '
                    params = (s, lane)
                if limit is not None:
                    rows = list(reversed(c.execute(q + 'DESC LIMIT ?', (*params, int(limit))).fetchall()))
                else:
                    rows = c.execute(q + 'ASC', params).fetchall()
                if rows:
                    out[s] = [
                        {
                            't': r[0], 'ct': r[1], 'o': r[2], 'h': r[3], 'l': r[4], 'c': r[5],
                            'v': r[6], 'qv': r[7], 'tb': r[8], 'tq': r[9], 'tc': r[10], 'source': r[11],
                        }
                        for r in rows
                    ]
        return out

    def derive_higher_lane_from_15m(self, symbol, target_lane, cutoff_ms, contract_type='COIN', expected_depth=None):
        """Update 1h or 4h from cached 15m (including retained prefix bars for boundary buckets).

        Falls back safely without modifying existing higher-lane rows if splicing fails validation.
        """
        if target_lane not in AGG_FACTOR:
            raise ValueError(f'not a derived lane: {target_lane}')
        rows_15m = self.load_klines(symbol, '15m', cutoff_ms=cutoff_ms)
        if not rows_15m:
            return {'status': 'unavailable', 'reason': 'no_15m_rows'}
        agg_rows, skipped = aggregate_15m_to_lane(rows_15m, target_lane, cutoff_ms)
        native_rows = self.load_klines(symbol, target_lane, cutoff_ms=cutoff_ms)
        spliced, sp_info = splice_higher_lane(native_rows, agg_rows, target_lane, cutoff_ms)
        if sp_info.get('status') not in ('ok', 'no_agg_bars'):
            return {'status': 'fallback_required', 'reason': sp_info.get('reason'), 'skipped_edge_buckets': skipped}
        if not agg_rows:
            return {'status': 'no_complete_agg_bucket', 'skipped_edge_buckets': skipped}
        meta = self.upsert_klines(
            symbol, target_lane, agg_rows, contract_type=contract_type,
            source='agg_15m', expected_depth=expected_depth,
        )
        # Validate final merged series continuity and freshness
        exp_open = expected_last_open_ms(cutoff_ms, target_lane)
        fresh = bool(spliced) and spliced[-1]['t'] == exp_open
        return {
            'status': 'ok' if meta['status'] in ('ok', 'short_history') and fresh else 'stale_or_gap',
            'fresh': fresh,
            'meta': meta,
            'splice': sp_info,
            'skipped_edge_buckets': skipped,
        }

    def repair_symbol_lane_from_15m_or_native(self, symbol, lane, cutoff_ms, contract_type, fetch_native_fn, expected_depth):
        """Repair stale/gapped/missing higher lane even when 15m watermark is current.

        Tries economical 15m aggregation when valid & fresh; falls back to native fetch otherwise.
        """
        meta = self.get_meta(symbol, lane)
        exp_close = expected_last_open_ms(cutoff_ms, lane) + core.IV_MS[lane] - 1
        needs_repair = (
            meta is None
            or meta['status'] == 'gap_detected'
            or meta['last_closed_ms'] < exp_close
            or (meta['status'] == 'ok' and meta['bar_count'] < expected_depth)
        )
        if not needs_repair:
            return {'status': 'current', 'source': 'cache', 'meta': meta}
        if lane in AGG_FACTOR and meta is not None and meta['status'] != 'gap_detected' and meta['bar_count'] >= expected_depth - 16:
            drv = self.derive_higher_lane_from_15m(symbol, lane, cutoff_ms, contract_type=contract_type, expected_depth=expected_depth)
            if drv.get('status') == 'ok' and drv.get('fresh'):
                return {'status': 'repaired_from_15m', 'source': 'agg_15m', 'detail': drv}
            fallback_reason = drv.get('reason') or drv.get('status')
        else:
            fallback_reason = 'missing_or_gap_or_short_higher_lane'
        rows = fetch_native_fn(symbol, lane, cutoff_ms, expected_depth)
        if not rows:
            return {'status': 'failed', 'fallback_reason': fallback_reason}
        updated = self.upsert_klines(symbol, lane, rows, contract_type=contract_type, source='native', last_native_verified_ms=_now_ms(), expected_depth=expected_depth)
        return {'status': 'repaired_native_fallback', 'source': 'native', 'fallback_reason': fallback_reason, 'meta': updated}

    def prune_to_retention(self, retention=None):
        """Prune oldest bars beyond retention + buffer, never touching current boundary 4H bucket."""
        ret = retention or DEFAULT_RETENTION
        deleted = {}
        with self._conn() as c:
            keys = c.execute('SELECT DISTINCT symbol, lane FROM series_meta').fetchall()
            for sym, lane in keys:
                keep = ret.get(lane)
                if not keep:
                    continue
                if lane == '15m':
                    # Keep at least 16 extra bars so the latest boundary 4h bucket can always close.
                    keep = max(keep, 32)
                cnt = c.execute('SELECT COUNT(*) FROM klines WHERE symbol=? AND lane=?', (sym, lane)).fetchone()[0]
                if cnt > keep:
                    cut = c.execute(
                        'SELECT open_time_ms FROM klines WHERE symbol=? AND lane=? ORDER BY open_time_ms DESC LIMIT 1 OFFSET ?',
                        (sym, lane, keep - 1),
                    ).fetchone()
                    if cut:
                        cur = c.execute('DELETE FROM klines WHERE symbol=? AND lane=? AND open_time_ms<?', (sym, lane, cut[0]))
                        deleted[f'{sym}:{lane}'] = cur.rowcount
                        stats = c.execute(
                            'SELECT MIN(open_time_ms), MAX(close_time_ms), COUNT(*) FROM klines WHERE symbol=? AND lane=?',
                            (sym, lane),
                        ).fetchone()
                        c.execute(
                            'UPDATE series_meta SET first_open_ms=?, last_closed_ms=?, bar_count=?, updated_at_ms=? WHERE symbol=? AND lane=?',
                            (stats[0], stats[1], stats[2], _now_ms(), sym, lane),
                        )
        return deleted

    def import_csv_dir(self, csv_dir, taxonomy=None, lanes=INTRADAY_LANES, expected_depths=None):
        """Migrate/seed cache from retained klines CSV directory (legacy nullable trade_count preserved)."""
        root = Path(csv_dir)
        exp = expected_depths or DEFAULT_ANALYTICAL_DEPTHS
        imported = 0
        errors = []
        meta_map = (taxonomy or {}).get('metadata', {})
        for p in sorted(root.glob('klines_*.csv')):
            parts = p.stem.split('_')
            if len(parts) < 3:
                continue
            lane = parts[-1]
            sym = '_'.join(parts[1:-1])
            if lane not in lanes:
                continue
            try:
                rows = core.load_klines_csv(str(p))
                ctype = meta_map.get(sym, {}).get('contract_type', 'COIN')
                self.upsert_klines(sym, lane, rows, contract_type=ctype, source='native', expected_depth=exp.get(lane))
                imported += 1
            except (OSError, ValueError) as exc:
                errors.append({'file': p.name, 'error': str(exc)[:180]})
        return {'imported_series': imported, 'errors': errors}

    def export_csv_mirror(self, symbols, lanes, cutoff_ms, out_dir, analytical_depths=None, sources_out=None):
        """Export closed-bar CSVs sized strictly to analytical depths (buffer never alters slice math).

        When `sources_out` (dict) is supplied, records non-'native' row sources from the exact
        exported rows so downstream immutable snapshot export preserves exact row provenance.
        """
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        depths = analytical_depths or DEFAULT_ANALYTICAL_DEPTHS
        written = {}
        for lane in lanes:
            lim = depths.get(lane)
            bulk = self.load_klines_bulk(symbols, lane, cutoff_ms=cutoff_ms, limit=lim)
            for sym, rows in bulk.items():
                p = out / f'klines_{sym}_{lane}.csv'
                core.save_klines_csv(str(p), rows, cutoff_ms=cutoff_ms)
                written[f'{sym}:{lane}'] = {'file': p.name, 'bars': len(rows), 'last_close_ms': rows[-1]['ct']}
                if isinstance(sources_out, dict):
                    non_def = {str(r['t']): r['source'] for r in rows if r.get('source') not in (None, 'native')}
                    if non_def:
                        sources_out[f'{sym}:{lane}'] = non_def
        return written


def _write_snapshot_sqlite(
    run_dir,
    run_id,
    symbols,
    lanes,
    cutoff_ms,
    kline_batches,
    contract_meta_map,
    *,
    eligible_count=None,
    lane_requested_symbols=None,
    universe_hash=None,
    snapshots=None,
    positioning=None,
    external_records=None,
    specialist_records=None,
    visual_records=None,
    later_observations=None,
    timestamps=None,
    source_mode='frozen_run_inputs',
    artifact_lineage=None,
    extra_manifest=None,
):
    """Shared atomic writer for immutable standalone read-only evidence_snapshot.sqlite + run_manifest.json."""
    rdir = Path(run_dir).resolve()
    rdir.mkdir(parents=True, exist_ok=True)
    snap_path = rdir / 'evidence_snapshot.sqlite'
    if snap_path.exists():
        raise FileExistsError(f'immutable evidence_snapshot already exists: {snap_path}')
    tmp_path = rdir / f'.evsnap.{os.getpid()}.tmp'
    if tmp_path.exists():
        tmp_path.unlink()

    c = sqlite3.connect(str(tmp_path))
    try:
        c.execute('PRAGMA journal_mode=DELETE;')
        c.execute('PRAGMA synchronous=FULL;')
        c.executescript("""
            CREATE TABLE klines (
                symbol TEXT NOT NULL,
                lane TEXT NOT NULL,
                open_time_ms INTEGER NOT NULL,
                close_time_ms INTEGER NOT NULL,
                o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL, c REAL NOT NULL,
                v REAL NOT NULL, qv REAL NOT NULL, tb REAL NOT NULL, tq REAL NOT NULL,
                trade_count INTEGER,
                source TEXT NOT NULL,
                PRIMARY KEY (symbol, lane, open_time_ms)
            ) WITHOUT ROWID;
            CREATE TABLE contract_meta (
                symbol TEXT PRIMARY KEY,
                contract_type TEXT NOT NULL,
                is_gold_rwa INTEGER NOT NULL,
                onboard_date INTEGER,
                lifecycle_key TEXT NOT NULL,
                in_top50_turnover INTEGER NOT NULL,
                exchange_status TEXT NOT NULL,
                underlying_sub_type TEXT
            ) WITHOUT ROWID;
            CREATE TABLE kv_evidence (
                kind TEXT NOT NULL,
                key TEXT NOT NULL,
                observed_ms INTEGER,
                payload_json TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                PRIMARY KEY (kind, key)
            ) WITHOUT ROWID;
            CREATE TABLE snapshot_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID;
        """)
        c.execute('INSERT INTO snapshot_meta VALUES (?,?)', ('schema', SNAPSHOT_SCHEMA_VERSION))
        c.execute('INSERT INTO snapshot_meta VALUES (?,?)', ('run_id', run_id))
        c.execute('INSERT INTO snapshot_meta VALUES (?,?)', ('cutoff_ms', str(int(cutoff_ms))))
        c.execute('INSERT INTO snapshot_meta VALUES (?,?)', ('source_mode', source_mode))

        cmap = contract_meta_map or {}
        for sym in symbols:
            cm_row = cmap.get(sym)
            if cm_row:
                ust = cm_row.get('underlying_sub_type')
                if not isinstance(ust, str) and ust is not None:
                    ust = json.dumps(ust, ensure_ascii=False)
                c.execute(
                    'INSERT OR REPLACE INTO contract_meta VALUES (?,?,?,?,?,?,?,?)',
                    (
                        cm_row.get('symbol', sym),
                        cm_row.get('contract_type', 'COIN'),
                        int(bool(cm_row.get('is_gold_rwa', 0))),
                        cm_row.get('onboard_date'),
                        cm_row.get('lifecycle_key', f"{sym}:{cm_row.get('onboard_date')}"),
                        int(bool(cm_row.get('in_top50_turnover', 0))),
                        cm_row.get('exchange_status', 'TRADING'),
                        ust,
                    ),
                )

        lane_counts = {}
        total_rows = 0
        for lane in lanes:
            bulk = kline_batches.get(lane) or {}
            ev_count = 0
            for sym, rows in bulk.items():
                if not rows:
                    continue
                if any(r['ct'] > cutoff_ms for r in rows):
                    raise ValueError(f'future bar leaked into snapshot: {sym} {lane}')
                ev_count += 1
                total_rows += len(rows)
                c.executemany(
                    'INSERT INTO klines VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    [
                        (
                            sym, lane, r['t'], r['ct'], r['o'], r['h'], r['l'], r['c'],
                            r['v'], r['qv'], r['tb'], r['tq'], r.get('tc'), r.get('source', 'unknown_frozen_csv'),
                        )
                        for r in rows
                    ],
                )
            scoped = (lane_requested_symbols or {}).get(lane)
            if scoped is None:
                requested = len(symbols)
            else:
                requested = len(set(scoped))
                if any(sym not in scoped for sym, rows in bulk.items() if rows):
                    raise ValueError(f'snapshot includes {lane} rows outside its requested scope')
            lane_counts[lane] = {'evaluated': ev_count, 'requested': requested}

        kv_counts = {'snapshot': 0, 'positioning': 0, 'external': 0, 'specialist': 0, 'visual': 0, 'later_observation': 0}

        def _put_kv(kind, key, payload, observed_ms=None):
            raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True)
            sha = hashlib.sha256(raw.encode('utf-8')).hexdigest()
            c.execute('INSERT INTO kv_evidence VALUES (?,?,?,?,?)', (kind, key, observed_ms, raw, sha))
            kv_counts[kind] = kv_counts.get(kind, 0) + 1

        for k, v in (snapshots or {}).items():
            _put_kv('snapshot', k, v, v.get('observed_ms') if isinstance(v, dict) else None)
        for k, v in (positioning or {}).items():
            _put_kv('positioning', k, v, v.get('observed_ms') if isinstance(v, dict) else None)
        for k, v in (external_records or {}).items():
            _put_kv('external', k, v, v.get('observed_ms') if isinstance(v, dict) else None)
        for k, v in (specialist_records or {}).items():
            _put_kv('specialist', k, v, v.get('observed_ms') if isinstance(v, dict) else None)
        for k, v in (visual_records or {}).items():
            _put_kv('visual', k, v, v.get('observed_ms') if isinstance(v, dict) else None)
        for k, v in (later_observations or {}).items():
            _put_kv('later_observation', k, v, v.get('observed_ms') if isinstance(v, dict) else None)

        c.commit()
    except BaseException:
        c.close()
        tmp_path.unlink(missing_ok=True)
        raise
    else:
        c.close()

    atomic_replace_with_retry(tmp_path, snap_path)
    try:
        os.chmod(snap_path, 0o444)
    except OSError:
        pass

    snap_sha = digest(snap_path)
    ts = timestamps or {}
    manifest = {
        'schema': MANIFEST_SCHEMA_VERSION,
        'run_id': run_id,
        'cutoff_ms': int(cutoff_ms),
        'cutoff_utc': _iso_utc(cutoff_ms),
        'universe_hash': universe_hash,
        'denominators': {
            'eligible': eligible_count if eligible_count is not None else len(symbols),
            'requested': len(symbols),
            'per_lane': lane_counts,
        },
        'evidence_snapshot': {
            'file': 'evidence_snapshot.sqlite',
            'sha256': snap_sha,
            'size_bytes': snap_path.stat().st_size,
            'kline_rows': total_rows,
            'kv_counts': kv_counts,
            'source_mode': source_mode,
        },
        'timestamps': {
            'anchor_cutoff_ms': ts.get('anchor_cutoff_ms', int(cutoff_ms)),
            'live_observation_ms': ts.get('live_observation_ms'),
            'decision_ms': ts.get('decision_ms'),
            'published_ms': ts.get('published_ms', _now_ms()),
        },
    }
    if artifact_lineage:
        manifest['artifact_lineage'] = artifact_lineage
    if extra_manifest:
        manifest.update(extra_manifest)
    man_path = rdir / 'run_manifest.json'
    write_json(man_path, manifest)
    return manifest


def export_evidence_snapshot(
    cache,
    run_dir,
    run_id,
    symbols,
    lanes,
    cutoff_ms,
    eligible_count=None,
    universe_hash=None,
    snapshots=None,
    positioning=None,
    external_records=None,
    specialist_records=None,
    visual_records=None,
    later_observations=None,
    analytical_depths=None,
    timestamps=None,
    extra_manifest=None,
):
    """Export immutable snapshot directly from a MarketCache (for standalone/unit usage)."""
    depths = analytical_depths or DEFAULT_ANALYTICAL_DEPTHS
    kline_batches = {
        lane: cache.load_klines_bulk(symbols, lane, cutoff_ms=cutoff_ms, limit=depths.get(lane))
        for lane in lanes
    }
    return _write_snapshot_sqlite(
        run_dir, run_id, symbols, lanes, cutoff_ms, kline_batches, cache.get_contract_meta(),
        eligible_count=eligible_count, universe_hash=universe_hash,
        snapshots=snapshots, positioning=positioning, external_records=external_records,
        specialist_records=specialist_records, visual_records=visual_records,
        later_observations=later_observations, timestamps=timestamps,
        source_mode='cache_export', extra_manifest=extra_manifest,
    )


def export_evidence_snapshot_from_files(
    run_dir,
    run_id,
    symbols,
    lanes,
    cutoff_ms,
    kline_csv_specs,
    contract_meta_map=None,
    row_sources_meta=None,
    eligible_count=None,
    universe_hash=None,
    snapshots=None,
    positioning=None,
    external_records=None,
    specialist_records=None,
    visual_records=None,
    later_observations=None,
    timestamps=None,
    artifact_lineage=None,
    extra_manifest=None,
    lane_requested_symbols=None,
):
    """Export immutable snapshot STRICTLY from hash-verified frozen run CSVs (never reads mutable cache)."""
    default_src = (row_sources_meta or {}).get('default_source', 'unknown_frozen_csv') if isinstance(row_sources_meta, dict) else 'unknown_frozen_csv'
    non_default = (row_sources_meta or {}).get('non_default_sources', {}) if isinstance(row_sources_meta, dict) else {}
    kline_batches = {lane: {} for lane in lanes}
    for spec in kline_csv_specs:
        sym = spec['symbol']
        lane = spec['lane']
        allowed_root = Path(spec['allowed_root']).resolve()
        raw_p = Path(spec['path'])
        if raw_p.is_symlink():
            raise ValueError(f'frozen kline CSV must not be a symlink: {raw_p.name}')
        p = raw_p.resolve()
        if allowed_root not in p.parents or not p.is_file():
            raise ValueError(f'frozen kline CSV missing or outside allowed root: {spec["path"]}')
        actual_sha = digest(p)
        if actual_sha != spec['sha256']:
            raise ValueError(f'frozen kline CSV SHA-256 mismatch: {sym} {lane} ({p.name})')
        rows = core.load_klines_csv(str(p))
        if any(r['ct'] > cutoff_ms for r in rows):
            raise ValueError(f'future bar present in frozen kline CSV: {sym} {lane}')
        override_map = non_default.get(f'{sym}:{lane}') or {}
        for r in rows:
            if r.get('tq') is None:
                raise ValueError(f'frozen kline CSV missing tq for {sym} {lane}')
            r['source'] = override_map.get(str(r['t']), default_src)
        kline_batches.setdefault(lane, {})[sym] = rows
    return _write_snapshot_sqlite(
        run_dir, run_id, symbols, lanes, cutoff_ms, kline_batches, contract_meta_map or {},
        eligible_count=eligible_count, universe_hash=universe_hash,
        snapshots=snapshots, positioning=positioning, external_records=external_records,
        specialist_records=specialist_records, visual_records=visual_records,
        later_observations=later_observations, timestamps=timestamps,
        source_mode='frozen_run_inputs', artifact_lineage=artifact_lineage, extra_manifest=extra_manifest,
        lane_requested_symbols=lane_requested_symbols,
    )


def verify_snapshot(run_dir):
    """Verify immutable snapshot SHA-256, schema, and absence of future bars."""
    rdir = Path(run_dir).resolve()
    man = json.loads((rdir / 'run_manifest.json').read_text(encoding='utf-8'))
    snap_path = rdir / man['evidence_snapshot']['file']
    actual_sha = digest(snap_path)
    expected_sha = man['evidence_snapshot']['sha256']
    if actual_sha != expected_sha:
        return {'valid': False, 'reason': 'sha256_mismatch', 'expected': expected_sha, 'actual': actual_sha}
    c = sqlite3.connect(f'file:{snap_path.as_posix()}?mode=ro', uri=True)
    try:
        future_count = c.execute('SELECT COUNT(*) FROM klines WHERE close_time_ms > ?', (man['cutoff_ms'],)).fetchone()[0]
        total_rows = c.execute('SELECT COUNT(*) FROM klines').fetchone()[0]
        if future_count > 0:
            return {'valid': False, 'reason': 'future_bars_present', 'future_count': future_count}
        return {'valid': True, 'sha256': actual_sha, 'kline_rows': total_rows, 'cutoff_ms': man['cutoff_ms']}
    finally:
        c.close()


def sync_cache_with_client(
    cache,
    client,
    taxonomy,
    cutoff_ms,
    symbols=None,
    include_1d_benchmarks=('BTCUSDT', 'ETHUSDT'),
    depths=None,
    workers=4,
    mode='auto',
    page_limit=499,
):
    """Hybrid incremental maintenance using per-series watermarks and 15M->1H/4H splice.

    mode: 'auto' | 'cold' | 'incremental' | 'targeted'
    - Never uses a single scalar prior_cutoff_ms across symbols.
    - Validates derived 1h/4h even when 15m watermark is current.
    - Falls back to native for any lane where 15m aggregation/splice fails validation.
    - Excludes delisted contracts from active sweeps while preserving their rows.
    """
    import concurrent.futures

    depths = depths or DEFAULT_RETENTION
    tax_res = cache.sync_contract_taxonomy(taxonomy)
    active_set = set(taxonomy['eligible_coin']) | set(taxonomy['index_symbols'])
    target_syms = [s for s in (symbols if symbols is not None else taxonomy['eligible_coin']) if s in active_set]
    meta_map = taxonomy['metadata']
    step_15m = core.IV_MS['15m']
    exp_15m_open = expected_last_open_ms(cutoff_ms, '15m')
    exp_15m_close = exp_15m_open + step_15m - 1

    def _fetch_range(sym, lane, start_open, end_open):
        step = core.IV_MS[lane]
        rows = []
        cur = start_open
        while cur <= end_open:
            if client.stopped:
                break
            count = min(page_limit, (end_open - cur) // step + 1)
            end_ms = cur + count * step - 1
            payload = client.get(
                '/fapi/v1/klines',
                {'symbol': sym, 'interval': lane, 'startTime': cur, 'endTime': end_ms, 'limit': count},
                tag=f'cache_{sym}_{lane}',
            )
            if not isinstance(payload, list):
                raise ValueError('kline response must be list')
            parsed = core.parse_api_klines(payload)
            if any(r['t'] < cur or r['t'] > end_ms or r['t'] % step or r['ct'] != r['t'] + step - 1 or core._row_error(r) for r in parsed):
                raise ValueError('invalid kline in cache sync')
            rows.extend(parsed)
            cur += count * step
        return core.closed_bars(rows, cutoff_ms)

    def _fetch_native_full(sym, lane, _cutoff, depth):
        step = core.IV_MS[lane]
        last = expected_last_open_ms(_cutoff, lane)
        start = max(0, last - (depth - 1) * step)
        return _fetch_range(sym, lane, start, last)

    def _sync_one_symbol(sym):
        if client.stopped:
            return {'symbol': sym, 'status': 'stopped'}
        ctype = meta_map.get(sym, {}).get('contract_type', 'COIN')
        res = {'symbol': sym, 'lanes': {}}
        m15 = cache.get_meta(sym, '15m')
        m1h = cache.get_meta(sym, '1h')
        m4h = cache.get_meta(sym, '4h')

        # 1. Decide whether 15m can be incrementally updated (<= 384 bars gap) or needs full cold fetch.
        try:
            need_15m_cold = (
                mode == 'cold'
                or m15 is None
                or m15['status'] == 'gap_detected'
                or (exp_15m_close - m15['last_closed_ms']) // step_15m > depths['15m']
            )
            if need_15m_cold:
                rows15 = _fetch_native_full(sym, '15m', cutoff_ms, depths['15m'])
                if rows15:
                    cache.upsert_klines(sym, '15m', rows15, contract_type=ctype, source='native', last_native_verified_ms=_now_ms(), expected_depth=depths['15m'])
                    res['lanes']['15m'] = {'action': 'cold_native', 'bars': len(rows15)}
                else:
                    res['lanes']['15m'] = {'action': 'empty'}
            elif m15['last_closed_ms'] < exp_15m_close:
                # Overlap by 1 closed bar for integrity validation
                start_open = max(0, (m15['last_closed_ms'] + 1) - step_15m)
                new15 = _fetch_range(sym, '15m', start_open, exp_15m_open)
                if new15:
                    # Validate overlap equality on the overlapping closed bar if present
                    prev_overlap = cache.load_klines(sym, '15m', cutoff_ms=m15['last_closed_ms'], limit=1)
                    if prev_overlap and new15[0]['t'] == prev_overlap[0]['t']:
                        if not core._rows_equal(prev_overlap[0], new15[0], rel_tol=1e-9, abs_tol=1e-12):
                            res['overlap_revision_15m'] = True
                    cache.upsert_klines(sym, '15m', new15, contract_type=ctype, source='native', last_native_verified_ms=_now_ms(), expected_depth=depths['15m'])
                    res['lanes']['15m'] = {'action': 'incremental', 'bars_fetched': len(new15)}
                else:
                    res['lanes']['15m'] = {'action': 'incremental_empty'}
            else:
                res['lanes']['15m'] = {'action': 'current'}

            # 2. Higher intraday lanes (1h, 4h): derive from 15m if warm & healthy, else native fallback.
            for lane in ('1h', '4h'):
                meta_h = m1h if lane == '1h' else m4h
                if mode == 'cold' or meta_h is None or meta_h['status'] == 'gap_detected':
                    rows_h = _fetch_native_full(sym, lane, cutoff_ms, depths[lane])
                    if rows_h:
                        cache.upsert_klines(sym, lane, rows_h, contract_type=ctype, source='native', last_native_verified_ms=_now_ms(), expected_depth=depths[lane])
                        res['lanes'][lane] = {'action': 'cold_native', 'bars': len(rows_h)}
                    else:
                        res['lanes'][lane] = {'action': 'empty'}
                else:
                    rep = cache.repair_symbol_lane_from_15m_or_native(
                        sym, lane, cutoff_ms, ctype, _fetch_native_full, depths[lane],
                    )
                    res['lanes'][lane] = {'action': rep['status'], 'source': rep.get('source'), 'fallback_reason': rep.get('fallback_reason')}
            res['status'] = 'ok'
        except (core.ProviderDenied, core.BudgetExhausted, core.HttpStatusError, OSError, ValueError) as exc:
            res['status'] = 'error'
            res['error'] = f'{type(exc).__name__}: {str(exc)[:180]}'
        return res

    t0 = time.perf_counter()
    results = []
    w = max(1, min(int(workers), 6))
    with concurrent.futures.ThreadPoolExecutor(max_workers=w) as pool:
        for r in pool.map(_sync_one_symbol, target_syms):
            results.append(r)

    # 3. Independent refresh schedule & completeness check for benchmark 1D series.
    bench_1d = {}
    for sym in include_1d_benchmarks:
        if sym not in active_set or client.stopped:
            continue
        m1d = cache.get_meta(sym, '1d')
        exp_1d_open = expected_last_open_ms(cutoff_ms, '1d')
        exp_1d_close = exp_1d_open + core.IV_MS['1d'] - 1
        ctype = meta_map.get(sym, {}).get('contract_type', 'COIN')
        try:
            if mode == 'cold' or m1d is None or m1d['status'] == 'gap_detected' or m1d['bar_count'] < depths['1d']:
                rows_1d = _fetch_native_full(sym, '1d', cutoff_ms, depths['1d'])
                if rows_1d:
                    cache.upsert_klines(sym, '1d', rows_1d, contract_type=ctype, source='native', last_native_verified_ms=_now_ms(), expected_depth=depths['1d'])
                bench_1d[sym] = {'action': 'cold_native', 'bars': len(rows_1d)}
            elif m1d['last_closed_ms'] < exp_1d_close:
                start_open = max(0, (m1d['last_closed_ms'] + 1) - core.IV_MS['1d'])
                rows_1d = _fetch_range(sym, '1d', start_open, exp_1d_open)
                if rows_1d:
                    cache.upsert_klines(sym, '1d', rows_1d, contract_type=ctype, source='native', last_native_verified_ms=_now_ms(), expected_depth=depths['1d'])
                bench_1d[sym] = {'action': 'incremental', 'bars_fetched': len(rows_1d)}
            else:
                bench_1d[sym] = {'action': 'current'}
        except (core.ProviderDenied, core.BudgetExhausted, core.HttpStatusError, OSError, ValueError) as exc:
            bench_1d[sym] = {'action': 'error', 'error': f'{type(exc).__name__}: {str(exc)[:180]}'}

    elapsed_s = round(time.perf_counter() - t0, 3)
    pruned = cache.prune_to_retention(depths)
    errors = [r for r in results if r.get('status') == 'error']
    repaired_symbols = sorted({
        r['symbol'] for r in results
        if r.get('overlap_revision_15m')
        or any(v.get('action') == 'repaired_native_fallback' for v in r.get('lanes', {}).values())
    })
    return {
        'mode': mode,
        'cutoff_ms': cutoff_ms,
        'target_symbols': len(target_syms),
        'ok_symbols': sum(1 for r in results if r.get('status') == 'ok'),
        'error_symbols': len(errors),
        'errors': errors[:20],
        'repaired_symbols': repaired_symbols,
        'benchmark_1d': bench_1d,
        'taxonomy_changes': tax_res,
        'pruned_rows': sum(pruned.values()),
        'elapsed_s': elapsed_s,
        'stopped': bool(client.stopped),
        'attempts': client.attempts,
        'lane_actions': {
            lane: {
                act: sum(1 for r in results if r.get('lanes', {}).get(lane, {}).get('action') == act)
                for act in sorted({r.get('lanes', {}).get(lane, {}).get('action') for r in results if r.get('lanes', {}).get(lane)})
            }
            for lane in INTRADAY_LANES
        },
    }
