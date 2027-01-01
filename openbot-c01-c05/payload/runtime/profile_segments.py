"""Retention & deterministic composition of qualified specialist profile segments.

Enforces all mandatory invariants from Spec §6.3 and G1:
- Stores venue, market, immutable instrument identity (lifecycle_key), half-open [start_ms, end_ms),
  price/volume units, bin origin/width, exact Decimal underlying buy/sell bins, source handle,
  provider completeness/truncation/cap flags, reconciliation ref and status.
- Composes only identical venue/market/symbol/lifecycle/units, exact contiguous non-overlapping
  coverage, complete untruncated uncapped bins, compatible aligned grids (or exact integer
  coarsening without interpolation), and recomputes POC/VAH/VAL from merged bins (never averages).
- Exposes full-period POC/VAH/VAL ONLY when status == 'complete_reconciled' against matching native interval.
"""
import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

from basis_specialist import dec


def _now_ms():
    return int(time.time() * 1000)


def _canon_hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


def _is_int_ratio(num, den):
    if den <= 0 or num <= 0:
        return None
    q = num / den
    qi = q.to_integral_value()
    if abs(q - qi) <= Decimal('1e-9'):
        return int(qi)
    return None


def _is_aligned(val, origin, width):
    rem = (val - origin) / width
    return abs(rem - rem.to_integral_value()) <= Decimal('1e-7')


VALID_RECONCILIATION_STATUSES = frozenset({
    'complete_reconciled',
    'provider_complete_unreconciled',
    'provider_complete_discrepant',
    'partial',
    'aggregate_reconciled',
})
STATUS_RANK = {
    'partial': 0,
    'provider_complete_discrepant': 1,
    'provider_complete_unreconciled': 2,
    'complete_reconciled': 3,
    'aggregate_reconciled': 4,
}


class ProfileSegmentStore:
    """SQLite store for opportunistic and automatic retention of qualified profile segments."""

    def __init__(self, db_path):
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(str(self.path), timeout=30.0)
        c.row_factory = sqlite3.Row
        try:
            c.execute('PRAGMA journal_mode=WAL;')
            c.execute('PRAGMA synchronous=NORMAL;')
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def _init_schema(self):
        with self._conn() as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS specialist_profile_segments (
                    segment_id TEXT PRIMARY KEY,
                    venue TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    lifecycle_key TEXT NOT NULL,
                    start_ms INTEGER NOT NULL,
                    end_ms INTEGER NOT NULL,
                    price_unit TEXT NOT NULL,
                    volume_unit TEXT NOT NULL,
                    bin_origin TEXT NOT NULL,
                    bin_width TEXT NOT NULL,
                    bins_json TEXT NOT NULL,
                    buy_total TEXT NOT NULL,
                    sell_total TEXT NOT NULL,
                    total_volume TEXT NOT NULL,
                    source_handle TEXT NOT NULL,
                    provider_complete INTEGER NOT NULL,
                    truncated INTEGER NOT NULL,
                    capped INTEGER NOT NULL,
                    reconciliation_ref TEXT,
                    reconciliation_status TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    created_ms INTEGER NOT NULL,
                    source_identity TEXT NOT NULL DEFAULT 'basis:orderflow_read',
                    archive_run_id TEXT
                ) WITHOUT ROWID
            """)
            cols = {r[1] for r in c.execute('PRAGMA table_info(specialist_profile_segments)').fetchall()}
            if 'source_identity' not in cols:
                c.execute("ALTER TABLE specialist_profile_segments ADD COLUMN source_identity TEXT NOT NULL DEFAULT 'basis:orderflow_read'")
            if 'archive_run_id' not in cols:
                c.execute('ALTER TABLE specialist_profile_segments ADD COLUMN archive_run_id TEXT')
            c.execute('CREATE INDEX IF NOT EXISTS idx_seg_lookup ON specialist_profile_segments (venue, market, symbol, lifecycle_key, start_ms, end_ms)')

    def save_segment(self, seg):
        """Validate and idempotently persist one profile segment (complete, reconciled, discrepant, or scoped partial)."""
        required = ('venue', 'market', 'symbol', 'lifecycle_key', 'start_ms', 'end_ms',
                    'price_unit', 'volume_unit', 'bin_origin', 'bin_width', 'bins',
                    'source_handle', 'provider_complete', 'truncated', 'capped')
        missing = [k for k in required if k not in seg]
        if missing:
            raise ValueError(f'segment missing required fields: {missing}')
        if type(seg['start_ms']) is not int or type(seg['end_ms']) is not int or seg['end_ms'] <= seg['start_ms']:
            raise ValueError('invalid half-open [start_ms, end_ms) interval')
        width = dec(seg['bin_width'])
        origin = dec(seg['bin_origin'])
        if width <= 0:
            raise ValueError('bin_width must be positive')
        norm_bins = []
        buy_sum = Decimal(0)
        sell_sum = Decimal(0)
        for row in seg['bins']:
            p, b, s = dec(row[0]), dec(row[1]), dec(row[2])
            if p <= 0 or b < 0 or s < 0:
                raise ValueError('invalid negative/nonpositive bin values')
            if not _is_aligned(p, origin, width):
                raise ValueError(f'bin price {p} misaligned with origin={origin} width={width}')
            norm_bins.append([str(p), str(b), str(s)])
            buy_sum += b
            sell_sum += s
        norm_bins.sort(key=lambda r: dec(r[0]))
        total = buy_sum + sell_sum
        source_identity = str(seg.get('source_identity') or f"{seg['venue']}:orderflow_read")
        archive_run_id = seg.get('archive_run_id')
        status = seg.get('reconciliation_status')
        if not status:
            status = 'provider_complete_unreconciled' if (bool(seg['provider_complete']) and not bool(seg['truncated']) and not bool(seg['capped'])) else 'partial'
        if status not in VALID_RECONCILIATION_STATUSES:
            raise ValueError(f'invalid reconciliation_status: {status!r}')
        # Enforce honest status: incomplete/capped/truncated segments can NEVER claim complete_reconciled or provider_complete.
        if (not bool(seg['provider_complete']) or bool(seg['truncated']) or bool(seg['capped'])) and status != 'partial':
            raise ValueError(f'incomplete/truncated/capped segment cannot carry status {status!r}')
        # Idempotent canonical key includes venue, market, symbol, lifecycle, window, bins, units, source identity, and reconciliation status.
        idempotent_payload = {
            'venue': seg['venue'], 'market': seg['market'], 'symbol': seg['symbol'],
            'lifecycle_key': seg['lifecycle_key'], 'start_ms': seg['start_ms'], 'end_ms': seg['end_ms'],
            'price_unit': seg['price_unit'], 'volume_unit': seg['volume_unit'],
            'bin_origin': str(origin), 'bin_width': str(width),
            'bins': norm_bins, 'source_identity': source_identity,
            'provider_complete': bool(seg['provider_complete']),
            'truncated': bool(seg['truncated']), 'capped': bool(seg['capped']),
            'reconciliation_status': status,
        }
        sha = _canon_hash(idempotent_payload)
        seg_id = seg.get('segment_id') or f"{seg['symbol']}:{seg['market']}:{seg['start_ms']}:{seg['end_ms']}:{status}:{sha[:12]}"
        with self._conn() as c:
            existing = c.execute(
                'SELECT segment_id, reconciliation_status FROM specialist_profile_segments WHERE segment_id=?',
                (seg_id,),
            ).fetchone()
            if existing is not None and STATUS_RANK.get(existing['reconciliation_status'], -1) > STATUS_RANK.get(status, -1):
                return existing['segment_id']
            c.execute(
                """INSERT OR REPLACE INTO specialist_profile_segments
                   (segment_id, venue, market, symbol, lifecycle_key, start_ms, end_ms,
                    price_unit, volume_unit, bin_origin, bin_width, bins_json,
                    buy_total, sell_total, total_volume, source_handle,
                    provider_complete, truncated, capped, reconciliation_ref,
                    reconciliation_status, sha256, created_ms, source_identity, archive_run_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    seg_id, seg['venue'], seg['market'], seg['symbol'], seg['lifecycle_key'],
                    seg['start_ms'], seg['end_ms'], seg['price_unit'], seg['volume_unit'],
                    str(origin), str(width), json.dumps(norm_bins, separators=(',', ':')),
                    str(buy_sum), str(sell_sum), str(total), seg['source_handle'],
                    int(bool(seg['provider_complete'])), int(bool(seg['truncated'])), int(bool(seg['capped'])),
                    seg.get('reconciliation_ref'), status, sha, _now_ms(),
                    source_identity, archive_run_id,
                ),
            )
        return seg_id

    def query_segments(self, venue, market, symbol, lifecycle_key, start_ms, end_ms, *, include_partial=True, only_composable=False):
        with self._conn() as c:
            rows = c.execute(
                """SELECT * FROM specialist_profile_segments
                   WHERE venue=? AND market=? AND symbol=? AND lifecycle_key=?
                     AND start_ms>=? AND end_ms<=?
                   ORDER BY start_ms ASC, end_ms ASC, created_ms DESC""",
                (venue, market, symbol, lifecycle_key, int(start_ms), int(end_ms)),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d['bins'] = json.loads(d.pop('bins_json'))
            d['provider_complete'] = bool(d['provider_complete'])
            d['truncated'] = bool(d['truncated'])
            d['capped'] = bool(d['capped'])
            if only_composable:
                if not d['provider_complete'] or d['truncated'] or d['capped'] or d['reconciliation_status'] in ('partial', 'provider_complete_discrepant'):
                    continue
            elif not include_partial and d['reconciliation_status'] == 'partial':
                continue
            out.append(d)
        return out


def compose_volume_profile(
    segments,
    native_ref=None,
    target_bin_width=None,
    target_bin_origin=None,
    value_area_percent=70,
    rel_tol=1e-6,
    abs_tol=1e-8,
):
    """Deterministically compose contiguous qualified segments and gate POC/VAH/VAL on reconciliation.

    native_ref (optional): {'buy': float, 'sell': float, 'total': float, 'start_ms': int, 'end_ms': int, 'ref_handle': str}
    """
    if not segments:
        return {'status': 'unavailable', 'reason': 'no_segments', 'quarantined': True}
    if type(value_area_percent) is not int or not 1 <= value_area_percent <= 99:
        raise ValueError('value_area_percent must be integer 1..99')

    # 1. Verify identical venue, market, symbol, lifecycle_key, price_unit, volume_unit
    id_fields = ('venue', 'market', 'symbol', 'lifecycle_key', 'price_unit', 'volume_unit')
    ref_id = {k: segments[0].get(k) for k in id_fields}
    if any(not ref_id[k] for k in id_fields):
        return {'status': 'invalid', 'reason': 'missing_segment_identity', 'quarantined': True}
    for seg in segments[1:]:
        if any(seg.get(k) != ref_id[k] for k in id_fields):
            return {'status': 'invalid', 'reason': 'mismatched_venue_market_symbol_lifecycle_or_units', 'quarantined': True}

    # 2. Verify provider completeness, no cap/truncation, and not individually discrepant on every segment
    for seg in segments:
        if seg.get('provider_complete') is not True:
            return {'status': 'partial', 'reason': 'segment_not_provider_complete', 'quarantined': True}
        if seg.get('truncated') is True or seg.get('capped') is True:
            return {'status': 'partial', 'reason': 'segment_capped_or_truncated', 'quarantined': True}
        if seg.get('reconciliation_status') == 'provider_complete_discrepant':
            return {'status': 'provider_complete_discrepant', 'reason': 'segment_individually_discrepant', 'quarantined': True}

    # 3. Verify exact contiguous non-overlapping half-open coverage
    ordered = sorted(segments, key=lambda s: (s['start_ms'], s['end_ms']))
    for i, seg in enumerate(ordered):
        if seg['end_ms'] <= seg['start_ms']:
            return {'status': 'invalid', 'reason': 'invalid_segment_interval', 'quarantined': True}
        if i > 0:
            prev = ordered[i - 1]
            if seg['start_ms'] < prev['end_ms']:
                return {'status': 'invalid', 'reason': 'overlapping_segments', 'overlap_ms': prev['end_ms'] - seg['start_ms'], 'quarantined': True}
            if seg['start_ms'] > prev['end_ms']:
                return {'status': 'partial', 'reason': 'gapped_segments', 'gap_start_ms': prev['end_ms'], 'gap_end_ms': seg['start_ms'], 'quarantined': True}

    full_start = ordered[0]['start_ms']
    full_end = ordered[-1]['end_ms']

    # 4. Verify compatible aligned grids (exact equality OR exact integer coarsening without interpolation)
    widths = [dec(s['bin_width']) for s in ordered]
    origins = [dec(s['bin_origin']) for s in ordered]
    if target_bin_width is not None:
        t_width = dec(target_bin_width)
    else:
        t_width = max(widths)
    t_origin = dec(target_bin_origin) if target_bin_origin is not None else origins[0]
    if t_width <= 0:
        return {'status': 'invalid', 'reason': 'invalid_target_bin_width', 'quarantined': True}

    for w, o in zip(widths, origins):
        ratio = _is_int_ratio(t_width, w)
        if ratio is None:
            return {'status': 'invalid', 'reason': 'incompatible_bin_width_non_integer_coarsening', 'quarantined': True}
        if not _is_aligned(o, t_origin, w):
            return {'status': 'invalid', 'reason': 'misaligned_bin_origin', 'quarantined': True}

    # 5. Merge underlying buy/sell bins in exact Decimal arithmetic (never average POC/VA!)
    merged = {}
    for seg in ordered:
        for row in seg['bins']:
            p, b, s = dec(row[0]), dec(row[1]), dec(row[2])
            if p <= 0 or b < 0 or s < 0:
                return {'status': 'invalid', 'reason': 'invalid_bin_values', 'quarantined': True}
            # Exact floor to target grid cell (no interpolation)
            k = int(((p - t_origin) / t_width).to_integral_value(rounding='ROUND_FLOOR'))
            cell = merged.setdefault(k, [Decimal(0), Decimal(0)])
            cell[0] += b
            cell[1] += s

    if not merged:
        return {'status': 'unavailable', 'reason': 'empty_merged_bins', 'quarantined': True}
    lo, hi = min(merged), max(merged)
    if hi - lo > 100000:
        return {'status': 'invalid', 'reason': 'price_span_too_large', 'quarantined': True}
    for k in range(lo, hi + 1):
        merged.setdefault(k, [Decimal(0), Decimal(0)])

    total = sum(v[0] + v[1] for v in merged.values())
    buy_tot = sum(v[0] for v in merged.values())
    sell_tot = total - buy_tot
    if total <= 0:
        return {'status': 'unavailable', 'reason': 'zero_total_volume', 'quarantined': True}

    # 6. Aggregate reconciliation check against exact matching native interval
    per_segment_meta = [
        {
            'segment_id': s.get('segment_id'),
            'source_handle': s.get('source_handle'),
            'start_ms': s['start_ms'],
            'end_ms': s['end_ms'],
            'status': s.get('reconciliation_status', 'provider_complete_unreconciled'),
        }
        for s in ordered
    ]
    base_out = {
        **ref_id,
        'start_ms': full_start,
        'end_ms': full_end,
        'bin_origin': float(t_origin),
        'bin_width': float(t_width),
        'buy': float(buy_tot),
        'sell': float(sell_tot),
        'total': float(total),
        'delta': float(buy_tot - sell_tot),
        'segment_count': len(ordered),
        'segments': per_segment_meta,
        'reconciliation_relative_tolerance': rel_tol,
        'reconciliation_absolute_floor': abs_tol,
    }

    if native_ref is None:
        return {
            **base_out,
            'status': 'provider_complete_unreconciled',
            'quarantined': True,
            'value_area_withheld_reason': 'missing_matching_native_reconciliation',
        }
    if native_ref.get('start_ms') != full_start or native_ref.get('end_ms') != full_end:
        return {
            **base_out,
            'status': 'provider_complete_unreconciled',
            'quarantined': True,
            'value_area_withheld_reason': 'native_ref_interval_mismatch',
        }
    diffs = {
        'buy': float(buy_tot) - float(native_ref['buy']),
        'sell': float(sell_tot) - float(native_ref['sell']),
        'total': float(total) - float(native_ref['total']),
    }
    reconciled = all(abs(diffs[k]) <= max(abs_tol, abs(float(native_ref[k])) * rel_tol) for k in diffs)
    if not reconciled:
        return {
            **base_out,
            'status': 'provider_complete_discrepant',
            'quarantined': True,
            'reference_difference': diffs,
            'reconciliation_ref': native_ref.get('ref_handle'),
            'value_area_withheld_reason': 'native_volume_mismatch',
        }

    # 7. Only when complete_reconciled: compute and expose POC/VAH/VAL and evaluated bins!
    poc = max(sorted(merged), key=lambda k: merged[k][0] + merged[k][1])
    left = right = poc
    inside = merged[poc][0] + merged[poc][1]
    target = total * (Decimal(value_area_percent) / Decimal(100))
    while inside < target and (left > lo or right < hi):
        if right == hi or (left > lo and sum(merged[left - 1]) >= sum(merged[right + 1])):
            left -= 1
            inside += sum(merged[left])
        else:
            right += 1
            inside += sum(merged[right])

    rows = [
        {
            'status': 'evaluated',
            'price': float(t_origin + k * t_width),
            'buy': float(v[0]),
            'sell': float(v[1]),
            'delta': float(v[0] - v[1]),
            'volume': float(v[0] + v[1]),
        }
        for k, v in sorted(merged.items())
    ]
    return {
        **base_out,
        'status': 'complete_reconciled',
        'quarantined': False,
        'reconciliation_ref': native_ref.get('ref_handle'),
        'reference_difference': diffs,
        'poc': float(t_origin + poc * t_width),
        'val': float(t_origin + left * t_width),
        'vah': float(t_origin + right * t_width),
        'value_fraction': float(inside / total),
        'target_fraction': value_area_percent / 100.0,
        'value_area_method': 'one adjacent bin expansion; tie lower; bin labels from merged Decimal bins',
        'rows': rows,
    }
