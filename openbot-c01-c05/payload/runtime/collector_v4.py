"""Read-only, WAL-safe Python adapter for Local Rust Plugin V1 (`collector_v4.sqlite3`).

Matches `collector-v4/crates/collector-plugin/src/db.rs`, `sql_num.rs`, and
`collector-v4/crates/collector-proto/src/codec.rs` bit-for-bit:
- Read-only SQLite URI (`?mode=ro`), `PRAGMA query_only=ON`, `PRAGMA busy_timeout=5000`.
- Short-lived per-query connections closed in `finally` (zero WAL checkpoint starvation).
- Exact lossless `u64` / `u128` decoding matching `sql_num.rs` (INTEGER for `<= i64::MAX`,
  minimal big-endian BLOB above `i64::MAX`: 1..=8 bytes for u64, 1..=16 bytes for u128).
- Exact `decode_levels_compact` matching `codec.rs` (zlib stream, magic `0x4C`, version `1`,
  delta-ULEB128 strictly increasing `price_u`, `buy_u`, `sell_u`, `count`, 32 MiB cap,
  `MAX_RECORD_LEVELS = 200_000`).
- Revision selection: deduplicates immutable correction revisions by keeping the highest
  `revision` per `(shard, boot_id, symbol, start_ms, part)` (matching `db.rs:1368`).
- Multipart completeness requires every part of one exact shard/boot/revision and interval.
- Cross-boot overlap: detects multiple `boot_id`s covering the same `(symbol, start_ms)`,
  surfaces explicit overlap metadata, and deterministically selects one boot per window
  during aggregation so volume is never silently double-counted.
- Observation & availability timestamps: exposes `open_ms`, `close_ms`, `first_recv_ms`,
  `last_recv_ms`, `seal_ms`, `publish_ms`, `ingest_ms`, `available_ms`, `freshness_ms`,
  and `retrieved_after_cutoff` provenance.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import zlib
from contextlib import contextmanager
from decimal import Decimal, Context
from pathlib import Path
from typing import Any, Callable, Iterator

SCHEMA_VERSION_V4 = "4"
LEVEL_BLOB_MAGIC = 0x4C
LEVEL_BLOB_VERSION = 1
MAX_RECORD_LEVELS = 200_000
MAX_EXPANDED_LEVEL_BLOB = 32 * 1024 * 1024
DEFAULT_MAX_ROWS = 2_000
HARD_MAX_ROWS = 10_000
DEFAULT_MAX_LEVELS_PER_ROW = 50_000
DEFAULT_BUSY_TIMEOUT_MS = 5_000

MINUTE_MS = 60_000
DAY_MS = 86_400_000

# Native storage resolution per V4 lane (distinct from analytical aggregation windows).
# Verified against live collector_v4.sqlite3: benchmark & focus store 1m rows (60_000 ms),
# flow stores 5m rows (300_000 ms), profile stores 15m rows (900_000 ms), daily stores 1d rows.
V4_LANES: dict[str, int] = {
    "flow": 5 * MINUTE_MS,
    "benchmark": MINUTE_MS,
    "profile": 15 * MINUTE_MS,
    "focus": MINUTE_MS,
    "daily": DAY_MS,
}

QUALITY_BY_CODE: dict[int, str] = {
    0: "unknown",
    1: "observed_contiguous",
    2: "complete",
    3: "verified_zero_trade",
    4: "partial",
    5: "missing",
    6: "stale",
    7: "quarantined",
    8: "evicted",
    9: "correction",
}

_DEGRADED_QUALITIES = frozenset({"unknown", "partial", "missing", "stale", "evicted"})
QUALIFICATION_DETAIL_SCHEMA = "openbot-collector-qualification-detail-v1"


def classify_card_qualification(
    *,
    agg_quality: str,
    partial_reasons: list[str],
    expected_minutes: int,
    observed_minutes: int,
    shards_seen: list[int],
    boots_seen: list[str],
    cross_boot_overlap: bool,
    windows_complete: bool,
    minutes_complete: bool,
    all_multipart_complete: bool,
    unresolved_gap_count: int,
    grid: list[int] | None,
    truncated: bool,
    agg_count: int,
    off_tick_count: int,
    degraded_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Non-authoritative diagnostic breakdown of a Collector V4 card's qualification flags.

    Never promotes an unqualified (`insufficient`/`partial`/`quarantined`) card to
    `evaluated` or grants G1/readiness/execution authority.
    """
    is_fully_qualified = agg_quality in ("observed_contiguous_not_reconciled", "verified_zero_trade")
    exp_m = max(0, int(expected_minutes))
    obs_m = max(0, int(observed_minutes))
    cov_ratio = round(obs_m / exp_m, 6) if exp_m > 0 else 0.0
    missing_m = max(0, exp_m - obs_m)
    reasons_set = set(partial_reasons or ())
    single_boot_transition_only = (
        len(boots_seen) > 1
        and len(shards_seen) == 1
        and not cross_boot_overlap
        and unresolved_gap_count == 0
        and all_multipart_complete
        and grid is not None
        and not truncated
        and windows_complete
    )
    full_minutes_despite_boot_rollover = bool(single_boot_transition_only and minutes_complete)
    if is_fully_qualified:
        category = "none"
    elif "quarantined_rows" in reasons_set or agg_quality == "quarantined":
        category = "quarantined"
    elif "mixed_grids" in reasons_set or grid is None:
        category = "mixed_grids"
    elif "truncated_result" in reasons_set or truncated:
        category = "truncated"
    elif "physical_partition_conflict" in reasons_set:
        category = "physical_partition_conflict"
    elif unresolved_gap_count > 0 or not windows_complete or not all_multipart_complete:
        category = "gapped_or_incomplete"
    elif full_minutes_despite_boot_rollover:
        category = "boot_rollover_full_minutes"
    elif single_boot_transition_only:
        category = "boot_rollover_partial_minutes"
    else:
        category = "row_quality_degraded"

    all_degraded_partial = bool(degraded_rows) and all(
        (r.get("raw_quality") or r.get("quality")) == "partial" for r in degraded_rows
    )
    collector_hint = (
        "collector_boot_rollover_bucket_partial"
        if category in ("boot_rollover_full_minutes", "boot_rollover_partial_minutes") and all_degraded_partial
        else None
    )
    off_tick_rate = round(off_tick_count / agg_count, 6) if agg_count > 0 else 0.0
    display_only_eligible = bool(
        is_fully_qualified
        or (
            category == "boot_rollover_full_minutes"
            and obs_m == exp_m
            and grid is not None
            and unresolved_gap_count == 0
        )
    )
    return {
        "schema": QUALIFICATION_DETAIL_SCHEMA,
        "is_fully_qualified": is_fully_qualified,
        "coverage_ratio": cov_ratio,
        "expected_minutes": exp_m,
        "observed_minutes": obs_m,
        "missing_minutes": missing_m,
        "boot_count": len(boots_seen),
        "shard_count": len(shards_seen),
        "cross_boot_overlap": bool(cross_boot_overlap),
        "windows_complete": bool(windows_complete),
        "minutes_complete": bool(minutes_complete),
        "grid_consistent": grid is not None,
        "off_tick_count": int(off_tick_count),
        "off_tick_rate": off_tick_rate,
        "degraded_row_count": len(degraded_rows),
        "single_boot_transition_only": single_boot_transition_only,
        "full_minutes_despite_boot_rollover": full_minutes_despite_boot_rollover,
        "degradation_category": category,
        "collector_root_cause_hint": collector_hint,
        "display_only_eligible": display_only_eligible,
        "authority_note": "diagnostic_only; never upgrades insufficient/partial to evaluated or G1 authority",
    }
_TRANSPORT_GAP_REASONS = frozenset({"not_received", "budget_deferred", "server_unavailable", "evicted_mid_pack", "evicted_host"})


class CollectorV4Error(ValueError):
    """Raised on corrupt, invalid, or unsafe V4 collector data."""


def quality_from_code(code: int) -> str:
    try:
        return QUALITY_BY_CODE[int(code)]
    except (KeyError, TypeError, ValueError) as exc:
        raise CollectorV4Error(f"invalid V4 quality_code: {code!r}") from exc


def decode_u64(val: Any) -> int:
    if isinstance(val, bool):
        raise CollectorV4Error("unexpected bool for u64")
    if isinstance(val, int):
        if val < 0 or val > 0xFFFFFFFFFFFFFFFF:
            raise CollectorV4Error(f"u64 integer out of range: {val}")
        return val
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        # Rust sql_num.rs decode_u64 accepts minimal big-endian blobs of 1..=8 bytes.
        if not raw or len(raw) > 8:
            raise CollectorV4Error(f"invalid u64 blob length: {len(raw)}")
        return int.from_bytes(raw, "big", signed=False)
    raise CollectorV4Error(f"unexpected SQLite storage class for u64: {type(val).__name__}")


def decode_opt_u64(val: Any) -> int | None:
    if val is None:
        return None
    return decode_u64(val)


def decode_u128(val: Any) -> int:
    if isinstance(val, bool):
        raise CollectorV4Error("unexpected bool for u128")
    if isinstance(val, int):
        if val < 0:
            raise CollectorV4Error(f"u128 integer out of range: {val}")
        return val
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        # Rust sql_num.rs encode_u128 stores minimal big-endian blobs (1..=16 bytes)
        # for values above i64::MAX; decode_u128 accepts any length 1..=16.
        if not raw or len(raw) > 16:
            raise CollectorV4Error(f"invalid u128 blob length: {len(raw)}")
        return int.from_bytes(raw, "big", signed=False)
    raise CollectorV4Error(f"unexpected SQLite storage class for u128: {type(val).__name__}")


def scale_decimal(unscaled: int, scale: int) -> Decimal:
    if not isinstance(scale, int) or scale < 0 or scale > 36:
        raise CollectorV4Error(f"invalid decimal scale: {scale}")
    return Decimal(f"{unscaled}e-{scale}")


def _read_uleb128(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    n = len(data)
    while True:
        if pos >= n:
            raise CollectorV4Error("truncated ULEB128 in level blob")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            break
        shift += 7
        if shift > 128:
            raise CollectorV4Error("ULEB128 overflow in level blob")
    if value > (1 << 128) - 1:
        raise CollectorV4Error("ULEB128 exceeds u128")
    return value, pos


def decode_levels_compact(
    blob: bytes | bytearray | memoryview,
    *,
    max_levels: int = MAX_RECORD_LEVELS,
) -> list[tuple[int, int, int, int]]:
    """Decode a V4 compact level blob -> [(price_u, buy_u, sell_u, count), ...]."""
    cap = min(max(1, int(max_levels)), MAX_RECORD_LEVELS)
    dec = zlib.decompressobj()
    try:
        raw = dec.decompress(bytes(blob), MAX_EXPANDED_LEVEL_BLOB + 1)
    except zlib.error as exc:
        raise CollectorV4Error(f"corrupt level blob zlib stream: {exc}") from exc
    if len(raw) > MAX_EXPANDED_LEVEL_BLOB or not dec.eof or dec.unused_data:
        raise CollectorV4Error("level blob exceeds maximum expanded size bound")
    if len(raw) < 2 or raw[0] != LEVEL_BLOB_MAGIC or raw[1] != LEVEL_BLOB_VERSION:
        raise CollectorV4Error("invalid level blob header")

    count, pos = _read_uleb128(raw, 2)
    if count > MAX_RECORD_LEVELS:
        raise CollectorV4Error(f"decoded level count exceeds cap: {count}")
    if count > cap:
        raise CollectorV4Error(f"decoded level count {count} exceeds query cap {cap}")

    out: list[tuple[int, int, int, int]] = []
    prev_price = 0
    for idx in range(count):
        delta, pos = _read_uleb128(raw, pos)
        if delta > 0xFFFFFFFFFFFFFFFF:
            raise CollectorV4Error("price delta exceeds u64")
        # Rust codec.rs requires strictly increasing prices from prev=0, so the
        # first delta must also be positive (a zero first price is invalid).
        if delta == 0 or prev_price + delta > 0xFFFFFFFFFFFFFFFF:
            raise CollectorV4Error("non-increasing or overflowing decoded price level")
        price_u = prev_price + delta
        prev_price = price_u
        buy_u, pos = _read_uleb128(raw, pos)
        sell_u, pos = _read_uleb128(raw, pos)
        tcount, pos = _read_uleb128(raw, pos)
        if tcount > 0xFFFFFFFFFFFFFFFF:
            raise CollectorV4Error("trade count exceeds u64")
        out.append((price_u, buy_u, sell_u, tcount))
    if pos != len(raw):
        raise CollectorV4Error("trailing bytes in decoded level blob")
    return out


def _sqlite_ro_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def detect_db_schema(db_path: str | Path) -> str:
    """Return 'v4', 'v3', or 'missing' without blocking or writing to the database."""
    p = Path(db_path)
    if not p.is_file() or p.is_symlink():
        return "missing"
    conn = sqlite3.connect(_sqlite_ro_uri(p), uri=True, timeout=2.0)
    try:
        conn.execute("PRAGMA query_only=ON")
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "meta" in tables and "flow_rows" in tables and "profile_rows" in tables:
            row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row and str(row[0]) == SCHEMA_VERSION_V4:
                return "v4"
        if "manifests" in tables and "rows" in tables and "receipts" in tables:
            return "v3"
        return "unknown"
    except sqlite3.Error:
        return "unknown"
    finally:
        conn.close()


def _boot_hex(val: Any) -> str:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val).hex()
    return str(val)


def _compute_profile_summary(levels: list[tuple[int, int, int, int]], va_pct: float = 0.70) -> dict[str, Any] | None:
    if not levels:
        return None
    totals = [(int(p), int(b) + int(s)) for p, b, s, _ in levels]
    grand = sum(v for _, v in totals)
    if grand <= 0:
        return None
    pct_dec = Decimal(str(va_pct))
    if not pct_dec.is_finite() or pct_dec <= 0 or pct_dec > 1:
        raise CollectorV4Error(f"invalid value-area fraction: {va_pct!r}")
    # Match canonical Rust collector-v4/src/lib.rs:971-1015 bit-for-bit:
    # - POC tie-break: strictly greater -> lowest price wins.
    # - Goal: exact integer ceiling (total * 70 + 99) // 100 (or exact rational
    #   for non-70% callers) with zero float64 precision loss on u128 > 2^53.
    # - Expansion tie-break: left_v >= right_v picks the lower price.
    poc_idx = max(range(len(totals)), key=lambda i: (totals[i][1], -totals[i][0]))
    poc_price = totals[poc_idx][0]
    if pct_dec == Decimal("0.7") or pct_dec == Decimal("0.70"):
        goal = (grand * 70 + 99) // 100
    else:
        num, den = pct_dec.as_integer_ratio()
        goal = (grand * num + den - 1) // den
    acc = totals[poc_idx][1]
    lo = hi = poc_idx
    while acc < goal and (lo > 0 or hi + 1 < len(totals)):
        left_v = totals[lo - 1][1] if lo > 0 else None
        right_v = totals[hi + 1][1] if hi + 1 < len(totals) else None
        if left_v is not None and (right_v is None or left_v >= right_v):
            lo -= 1
            acc += left_v
        elif right_v is not None:
            hi += 1
            acc += right_v
        else:
            break
    return {
        "poc": poc_price,
        "vah": totals[hi][0],
        "val": totals[lo][0],
        "level_count": len(levels),
        "total_units": grand,
        "value_area_units": acc,
    }


class CollectorV4Reader:
    """Short-lived, read-only, WAL-safe reader for `collector_v4.sqlite3`."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_levels_per_row: int = DEFAULT_MAX_LEVELS_PER_ROW,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        self.busy_timeout_ms = max(500, int(busy_timeout_ms))
        self.max_rows = min(max(1, int(max_rows)), HARD_MAX_ROWS)
        self.max_levels_per_row = min(max(1, int(max_levels_per_row)), MAX_RECORD_LEVELS)
        self._materialization_clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    def _bounded_limit(self, limit: int | None) -> int:
        if limit is None:
            return self.max_rows
        if type(limit) is not int or limit < 1:
            raise CollectorV4Error(f"invalid query limit: {limit!r}")
        return min(limit, HARD_MAX_ROWS)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if not self.db_path.is_file() or self.db_path.is_symlink():
            raise CollectorV4Error(f"V4 collector database absent or unsafe: {self.db_path}")
        conn = sqlite3.connect(
            _sqlite_ro_uri(self.db_path),
            uri=True,
            timeout=self.busy_timeout_ms / 1000.0,
        )
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
            yield conn
        finally:
            conn.close()

    def _file_sizes(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for key, suffix in (("db_bytes", ""), ("wal_bytes", "-wal"), ("shm_bytes", "-shm")):
            p = Path(str(self.db_path) + suffix)
            try:
                out[key] = p.stat().st_size if p.is_file() else 0
            except OSError:
                out[key] = 0
        out["total_bytes"] = out["db_bytes"] + out["wal_bytes"] + out["shm_bytes"]
        return out

    def _active_manifests(self, conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], dict[int, str], dict[str, dict[str, Any]]]:
        manifests: list[dict[str, Any]] = []
        active_boot_by_shard: dict[int, str] = {}
        owner_by_symbol: dict[str, dict[str, Any]] = {}
        for shard, boot_id, usha, epoch, updated_ms, body_json in conn.execute(
            "SELECT shard, boot_id, universe_sha256, metadata_epoch, updated_ms, body_json "
            "FROM manifests ORDER BY shard"
        ):
            try:
                body = json.loads(body_json)
            except ValueError:
                body = {}
            rec = {
                "shard": int(shard),
                "boot_id": str(boot_id),
                "universe_sha256": str(usha),
                "metadata_epoch": int(epoch),
                "updated_ms": int(updated_ms),
                "body": body,
            }
            manifests.append(rec)
            active_boot_by_shard[int(shard)] = str(boot_id)
            assigned = body.get("assigned_symbols") or body.get("symbols") or []
            if isinstance(assigned, list):
                for sym in assigned:
                    if isinstance(sym, str):
                        owner_by_symbol[sym] = rec
        return manifests, active_boot_by_shard, owner_by_symbol

    def status(self, *, now_ms: int | None = None) -> dict[str, Any]:
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with self._connect() as conn:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            if meta.get("schema_version") != SCHEMA_VERSION_V4:
                raise CollectorV4Error(f"unsupported schema_version: {meta.get('schema_version')!r}")
            manifests_raw, _, _ = self._active_manifests(conn)
            manifests = []
            for m in manifests_raw:
                age_ms = max(0, now - m["updated_ms"])
                body = m["body"]
                manifests.append({
                    "shard": m["shard"],
                    "boot_id": m["boot_id"],
                    "universe_sha256": m["universe_sha256"],
                    "metadata_epoch": m["metadata_epoch"],
                    "updated_ms": m["updated_ms"],
                    "age_ms": age_ms,
                    "phase": body.get("phase"),
                    "assigned_count": body.get("assigned_count") or len(body.get("assigned_symbols") or []),
                    "universe_count": body.get("universe_count"),
                })
            unresolved_gaps = conn.execute(
                "SELECT COUNT(*) FROM gaps WHERE resolved=0"
            ).fetchone()[0]
            quarantine_count = conn.execute(
                "SELECT COUNT(*) FROM quarantine_events"
            ).fetchone()[0]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            receipt_count = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] if "receipts" in tables else 0
        return {
            "schema_version": SCHEMA_VERSION_V4,
            "generation": int(meta.get("generation", "0")),
            "db_path": str(self.db_path),
            "read_only": True,
            "manifests": manifests,
            "receipt_count": int(receipt_count),
            "unresolved_gaps": int(unresolved_gaps),
            "quarantine_events": int(quarantine_count),
            "disk": self._file_sizes(),
            "checked_ms": now,
        }

    def coverage(
        self,
        *,
        lane: str,
        start_ms: int,
        end_ms: int,
        shard: int | None = None,
        now_ms: int | None = None,
        stale_manifest_ms: int = 10 * 60 * 1000,
    ) -> dict[str, Any]:
        if lane not in V4_LANES:
            raise CollectorV4Error(f"invalid V4 lane: {lane!r}")
        if type(start_ms) is not int or type(end_ms) is not int or end_ms <= start_ms:
            raise CollectorV4Error("invalid coverage window")
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        shards_requested = [shard] if shard is not None else [0, 1]

        with self._connect() as conn:
            manifests_raw, _, _ = self._active_manifests(conn)
            manifest_map = {m["shard"]: m for m in manifests_raw}
            intervals: list[dict[str, Any]] = []
            gaps: list[dict[str, Any]] = []
            shard_health: dict[str, Any] = {}

            for sh in shards_requested:
                m = manifest_map.get(sh)
                for boot_b, s_ms, e_ms, st in conn.execute(
                    "SELECT boot_id, start_ms, end_ms, status FROM coverage_intervals "
                    "WHERE shard=? AND lane=? AND end_ms>? AND start_ms<? "
                    "ORDER BY start_ms, boot_id",
                    (sh, lane, start_ms, end_ms),
                ):
                    intervals.append({
                        "shard": sh,
                        "boot_id": _boot_hex(boot_b),
                        "start_ms": int(s_ms),
                        "end_ms": int(e_ms),
                        "status": str(st),
                    })
                sh_gaps = []
                for s_ms, e_ms, reason, detail, rec_ms, resolved in conn.execute(
                    "SELECT start_ms, end_ms, reason, detail, recorded_ms, resolved FROM gaps "
                    "WHERE shard=? AND lane=? AND end_ms>? AND start_ms<? "
                    "ORDER BY start_ms",
                    (sh, lane, start_ms, end_ms),
                ):
                    g = {
                        "shard": sh,
                        "lane": lane,
                        "start_ms": int(s_ms),
                        "end_ms": int(e_ms),
                        "reason": str(reason),
                        "detail": detail,
                        "recorded_ms": int(rec_ms),
                        "resolved": bool(resolved),
                    }
                    gaps.append(g)
                    if not g["resolved"]:
                        sh_gaps.append(g)

                if m is None:
                    health = "v4_unavailable_native_only"
                    age_ms = None
                else:
                    age_ms = max(0, now - m["updated_ms"])
                    if age_ms > stale_manifest_ms:
                        health = "stale_manifest"
                    elif sh_gaps:
                        health = "degraded_gaps"
                    else:
                        health = "healthy"
                shard_health[str(sh)] = {
                    "health": health,
                    "manifest_age_ms": age_ms,
                    "boot_id": m["boot_id"] if m else None,
                    "unresolved_gaps_in_window": len(sh_gaps),
                }

        return {
            "lane": lane,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "shard_health": shard_health,
            "intervals": intervals,
            "gaps": gaps,
            "checked_ms": now,
        }

    def bandwidth_summary(self, *, window_ms: int = DAY_MS, now_ms: int | None = None) -> dict[str, Any]:
        if type(window_ms) is not int or window_ms < 0:
            raise ValueError('invalid window_ms')
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        since_ms = now - window_ms
        by_endpoint: dict[str, dict[str, int]] = {}
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(tx_bytes),0), COALESCE(SUM(rx_bytes),0), "
                "COALESCE(SUM(CASE WHEN succeeded=1 THEN 1 ELSE 0 END),0) "
                "FROM bandwidth_journal WHERE ts_ms BETWEEN ? AND ?",
                (since_ms, now),
            ).fetchone()
            bcols = {r[1] for r in conn.execute("PRAGMA table_info(bandwidth_journal)").fetchall()}
            if "endpoint" in bcols:
                for ep, cnt, tx_b, rx_b, ok_cnt in conn.execute(
                    "SELECT COALESCE(endpoint, 'unknown'), COUNT(*), COALESCE(SUM(tx_bytes),0), "
                    "COALESCE(SUM(rx_bytes),0), COALESCE(SUM(CASE WHEN succeeded=1 THEN 1 ELSE 0 END),0) "
                    "FROM bandwidth_journal WHERE ts_ms BETWEEN ? AND ? GROUP BY COALESCE(endpoint, 'unknown')",
                    (since_ms, now),
                ).fetchall():
                    by_endpoint[str(ep)] = {
                        "requests": int(cnt),
                        "succeeded": int(ok_cnt),
                        "tx_bytes": int(tx_b),
                        "rx_bytes": int(rx_b),
                    }
        return {
            "window_ms": int(window_ms),
            "since_ms": since_ms,
            "requests": int(row[0]),
            "succeeded": int(row[3]),
            "tx_bytes": int(row[1]),
            "rx_bytes": int(row[2]),
            "by_endpoint": by_endpoint,
            "checked_ms": now,
        }

    @staticmethod
    def _receipt_metadata_map(
        conn: sqlite3.Connection,
        *,
        lane: str,
        start_ms: int,
        end_ms: int,
    ) -> dict[tuple[int, str, int, int, int], dict[str, Any]]:
        """Return receipts by their physical primary key within the requested lane."""
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "receipts" not in tables:
            return {}

        receipt_map: dict[tuple[int, str, int, int, int], dict[str, Any]] = {}
        for sh, boot_b, s_ms, e_ms, part, rev, exp_parts, seg_id, sha_b, seal_ms, pub_ms, ing_ms, q_code, has_ot in conn.execute(
            "SELECT shard, boot_id, start_ms, end_ms, part, revision, expected_parts, segment_id, sha256, "
            "seal_ms, publish_ms, ingest_ms, quality_code, has_off_tick "
            "FROM receipts WHERE lane=? AND end_ms>? AND start_ms<?",
            (lane, start_ms, end_ms),
        ):
            receipt_map[(int(sh), _boot_hex(boot_b), int(s_ms), int(part), int(rev))] = {
                "segment_id": str(seg_id),
                "receipt_sha256": _boot_hex(sha_b),
                "end_ms": int(e_ms),
                "expected_parts": int(exp_parts),
                "seal_ms": int(seal_ms),
                "publish_ms": int(pub_ms),
                "ingest_ms": int(ing_ms),
                "receipt_quality": quality_from_code(int(q_code)),
                "has_off_tick": bool(has_ot),
            }
        return receipt_map

    @staticmethod
    def _part_availability(receipts, decision_ms):
        """Validate coherent local receipt sets as of the decision clock.

        Strictly enforces three independent clock-domain invariants:
        1. Producer-clock monotonicity: start < end <= seal <= publish
        2. Strict event-time eligibility (zero future-event leakage): end <= decision_ms
        3. Strict local availability (zero post-decision leakage): ingest <= decision_ms
        Does not require publish <= ingest, tolerating cross-host NTP skew where
        the hosted Collector clock is slightly ahead of the local ingest clock.
        """
        fragments = {}
        extents = {}
        for (shard, boot, start, part, revision), receipt in receipts.items():
            end, expected = receipt["end_ms"], receipt["expected_parts"]
            seal, publish, ingest = (receipt[k] for k in ("seal_ms", "publish_ms", "ingest_ms"))
            producer_monotonic = (start < end <= seal <= publish)
            event_time_eligible = (end <= decision_ms)
            local_available = (ingest <= decision_ms)
            if not (len(boot) == 32 and 0 <= part < expected and producer_monotonic
                    and event_time_eligible and local_available
                    and receipt["segment_id"] and len(receipt["receipt_sha256"]) == 64
                    and receipt["receipt_quality"] != "quarantined"):
                continue
            slot = (shard, boot, start, revision)
            extents.setdefault(slot, set()).add((end, expected))
            parts = fragments.setdefault((*slot, end, expected), {})
            parts[part] = ingest
        return {key: parts for key, parts in fragments.items() if len(extents[key[:4]]) == 1}

    @staticmethod
    def _daily_lineage_map(
        conn: sqlite3.Connection,
        *,
        symbol: str | None,
        start_ms: int,
        end_ms: int,
    ) -> dict[tuple[int, str, str, int], dict[str, Any]]:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        out: dict[tuple[int, str, str, int], dict[str, Any]] = {}
        if "daily_lineage" not in tables:
            return out
        if symbol is not None:
            cur = conn.execute(
                "SELECT shard, boot_id, symbol, day_ms, source_lane, source_digest, source_records, built_ms "
                "FROM daily_lineage WHERE symbol=? AND day_ms>=? AND day_ms<?",
                (symbol, start_ms, end_ms),
            )
        else:
            cur = conn.execute(
                "SELECT shard, boot_id, symbol, day_ms, source_lane, source_digest, source_records, built_ms "
                "FROM daily_lineage WHERE day_ms>=? AND day_ms<?",
                (start_ms, end_ms),
            )
        for sh, boot_b, sym, day_ms, src_lane, src_dig, src_rec, built_ms in cur:
            out[(int(sh), _boot_hex(boot_b), str(sym), int(day_ms))] = {
                "source_lane": str(src_lane),
                "source_digest": _boot_hex(src_dig),
                "source_records": int(src_rec),
                "built_ms": int(built_ms),
            }
        return out

    @staticmethod
    def _decode_common_row(
        row: tuple[Any, ...],
        *,
        now_ms: int,
        lane: str,
        receipt_parts: dict[int, int] | None = None,
        receipt_info: dict[str, Any] | None = None,
        daily_info: dict[str, Any] | None = None,
        cutoff_ms: int | None = None,
    ) -> dict[str, Any]:
        (
            shard, boot_b, symbol, start_ms, part, revision, interval_ms, observed_minutes,
            price_scale, qty_scale, tick_u, order_tick_u,
            open_u, high_u, low_u, close_u, open_ms, close_ms,
            buy_u, sell_u, quote_u, agg_count, first_id, last_id,
            off_tick_count, metadata_epoch, quality_code, verified_zero,
            first_recv_ms, last_recv_ms,
        ) = row[:30]

        ps = int(price_scale)
        qs = int(qty_scale)
        buy_i = decode_u128(buy_u)
        sell_i = decode_u128(sell_u)
        quote_i = decode_u128(quote_u)
        delta_i = buy_i - sell_i
        open_i = decode_u64(open_u)
        high_i = decode_u64(high_u)
        low_i = decode_u64(low_u)
        close_i = decode_u64(close_u)
        tick_i = decode_u64(tick_u)
        order_tick_i = decode_opt_u64(order_tick_u)
        agg_i = decode_u64(agg_count)
        first_i = decode_u64(first_id)
        last_i = decode_u64(last_id)
        s_ms = int(start_ms)
        iv_ms = int(interval_ms)
        end_ms = s_ms + iv_ms
        raw_quality = quality_from_code(int(quality_code))

        expected_parts = receipt_info["expected_parts"] if receipt_info else 0
        present_parts = len(receipt_parts) if receipt_parts is not None else 0
        receipt_verified = bool(receipt_info and receipt_parts and int(part) in receipt_parts)
        multipart_complete = (receipt_verified and present_parts == expected_parts) if lane != "daily" else True

        # Effective quality degrades to partial when multipart is incomplete or receipt is degraded
        effective_quality = raw_quality
        if not multipart_complete and effective_quality in ("observed_contiguous", "complete", "verified_zero_trade", "correction"):
            effective_quality = "partial"
        if receipt_info is not None and receipt_info.get("receipt_quality") in ("quarantined",):
            effective_quality = "quarantined"

        seal_ms = receipt_info["seal_ms"] if receipt_info else None
        publish_ms = receipt_info["publish_ms"] if receipt_info else None
        ingest_ms = receipt_info["ingest_ms"] if receipt_info else (daily_info["built_ms"] if daily_info else None)
        ts_candidates = [t for t in (seal_ms, publish_ms, ingest_ms) if t is not None]
        availability_known = bool(ts_candidates)
        clock_skew_ms = (publish_ms - ingest_ms) if (publish_ms is not None and ingest_ms is not None) else None
        if ingest_ms is not None:
            available_ms = ingest_ms
            availability_basis = (
                "local_ingest_ms" if receipt_info and receipt_info.get("ingest_ms") is not None
                else "daily_lineage_built_ms"
            )
        else:
            available_ms = max(ts_candidates, default=end_ms)
            availability_basis = (
                "receipt_timestamps" if receipt_info and any(t is not None for t in (receipt_info.get("seal_ms"), receipt_info.get("publish_ms")))
                else ("daily_lineage_built_ms" if (daily_info and daily_info.get("built_ms") is not None) else "window_end_fallback_unverified")
            )
        if receipt_parts:
            available_ms = max(available_ms, max(receipt_parts.values()))
        retrieved_after_cutoff = bool(cutoff_ms is not None and availability_known and available_ms > cutoff_ms)

        out = {
            "lane": lane,
            "shard": int(shard),
            "boot_id": _boot_hex(boot_b),
            "symbol": str(symbol),
            "start_ms": s_ms,
            "end_ms": end_ms,
            "part": int(part),
            "revision": int(revision),
            "interval_ms": iv_ms,
            "observed_minutes": int(observed_minutes),
            "price_scale": ps,
            "qty_scale": qs,
            "tick_units": tick_i,
            "order_tick_units": order_tick_i,
            "open_u": open_i,
            "high_u": high_i,
            "low_u": low_i,
            "close_u": close_i,
            "open": str(scale_decimal(open_i, ps)),
            "high": str(scale_decimal(high_i, ps)),
            "low": str(scale_decimal(low_i, ps)),
            "close": str(scale_decimal(close_i, ps)),
            "open_ms": int(open_ms),
            "close_ms": int(close_ms),
            "buy_u": buy_i,
            "sell_u": sell_i,
            "delta_u": delta_i,
            "quote_u": quote_i,
            "buy": str(scale_decimal(buy_i, qs)),
            "sell": str(scale_decimal(sell_i, qs)),
            "delta": str(scale_decimal(delta_i, qs)),
            "quote": str(scale_decimal(quote_i, ps + qs)),
            "agg_count": agg_i,
            "first_id": first_i,
            "last_id": last_i,
            "off_tick_count": int(off_tick_count),
            "metadata_epoch": int(metadata_epoch),
            "quality_code": int(quality_code),
            "raw_quality": raw_quality,
            "quality": effective_quality,
            "verified_zero": bool(verified_zero),
            "first_recv_ms": int(first_recv_ms) if first_recv_ms is not None else None,
            "last_recv_ms": int(last_recv_ms) if last_recv_ms is not None else None,
            "seal_ms": seal_ms,
            "publish_ms": publish_ms,
            "ingest_ms": ingest_ms,
            "clock_skew_ms": clock_skew_ms,
            "available_ms": available_ms,
            "availability_known": availability_known,
            "availability_basis": availability_basis,
            "retrieved_after_cutoff": retrieved_after_cutoff,
            "freshness_ms": max(0, now_ms - end_ms),
            "expected_parts": expected_parts,
            "present_parts": present_parts,
            "multipart_complete": multipart_complete,
            "segment_id": receipt_info["segment_id"] if receipt_info else None,
            "receipt_sha256": receipt_info["receipt_sha256"] if receipt_info else None,
            "receipt_quality": receipt_info["receipt_quality"] if receipt_info else None,
            "receipt_verified": receipt_verified,
            "daily_lineage": daily_info,
            "source_schema": "collector_v4",
        }
        return out

    @staticmethod
    def _select_highest_revisions(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        """Deduplicate immutable correction revisions: keep highest revision per (shard, boot_id, symbol, start_ms, part)."""
        best: dict[tuple[int, str, str, int, int], dict[str, Any]] = {}
        dropped = 0
        for r in rows:
            key = (r["shard"], r["boot_id"], r["symbol"], r["start_ms"], r["part"])
            prev = best.get(key)
            if prev is None:
                best[key] = r
            elif (not r["retrieved_after_cutoff"], r["availability_known"], r["revision"]) > (
                not prev["retrieved_after_cutoff"], prev["availability_known"], prev["revision"]
            ):
                best[key] = r
                dropped += 1
            else:
                dropped += 1
        selected = sorted(best.values(), key=lambda x: (x["start_ms"], x["symbol"], x["shard"], x["boot_id"], x["part"]))
        return selected, dropped

    @staticmethod
    def _handle_cross_boot_overlap(
        rows: list[dict[str, Any]],
        *,
        active_boot_by_shard: dict[int, str],
        deduplicate_boots: bool,
    ) -> tuple[list[dict[str, Any]], bool, list[str], int]:
        """Detect cross-boot overlap on (symbol, start_ms, part) and optionally deduplicate deterministically."""
        by_slot: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for r in rows:
            by_slot.setdefault((r["symbol"], r["start_ms"]), []).append(r)

        overlap_boots: set[str] = set()
        has_overlap = False
        dropped = 0
        out: list[dict[str, Any]] = []

        for slot_key in sorted(by_slot.keys()):
            group = by_slot[slot_key]
            distinct_boots = {g["boot_id"] for g in group}
            repeated_partitions = len({(g["shard"], g["boot_id"], g["part"]) for g in group}) > len(distinct_boots)
            if len(distinct_boots) > 1:
                has_overlap = True
                overlap_boots.update(distinct_boots)
                if deduplicate_boots:
                    # Prefer active manifest boot for that shard, then highest ingest_ms, observed_minutes, revision, boot_id
                    def _rank(item: dict[str, Any]) -> tuple:
                        is_active = 1 if active_boot_by_shard.get(item["shard"]) == item["boot_id"] else 0
                        return (
                            not item["retrieved_after_cutoff"],
                            item["availability_known"],
                            is_active,
                            item.get("ingest_ms") or 0,
                            item.get("observed_minutes") or 0,
                            item.get("revision") or 0,
                            item["boot_id"],
                        )
                    winner = max(group, key=_rank)
                    winner["cross_boot_overlap"] = True
                    winner["overlapping_boot_ids"] = sorted(distinct_boots)
                    winner["physical_partition_conflict"] = len({
                        (row["shard"], row["boot_id"], row["part"]) for row in group
                        if row["boot_id"] == winner["boot_id"]
                    }) > 1
                    out.append(winner)
                    dropped += len(group) - 1
                else:
                    for g in group:
                        g["cross_boot_overlap"] = True
                        g["overlapping_boot_ids"] = sorted(distinct_boots)
                        g["physical_partition_conflict"] = repeated_partitions
                        out.append(g)
            else:
                retained = group
                if repeated_partitions and deduplicate_boots:
                    winner = max(group, key=lambda row: (not row["retrieved_after_cutoff"],
                                                         row["availability_known"], row["revision"],
                                                         -row["shard"], -row["part"]))
                    retained = [winner]
                    dropped += len(group) - 1
                for g in retained:
                    g["cross_boot_overlap"] = False
                    g["physical_partition_conflict"] = repeated_partitions
                    out.append(g)
        return out, has_overlap, sorted(overlap_boots), dropped

    def query_flow(
        self,
        symbols: list[str] | tuple[str, ...] | str | None = None,
        start_ms: int = 0,
        end_ms: int = 0,
        *,
        symbol: str | None = None,
        limit: int | None = None,
        cutoff_ms: int | None = None,
        deduplicate_boots: bool = False,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        if symbol is None and isinstance(symbols, str):
            symbol = symbols
        sym_list = [symbol] if symbol is not None else ([str(s) for s in symbols] if symbols else None)
        if type(start_ms) is not int or type(end_ms) is not int or end_ms <= start_ms:
            raise CollectorV4Error("invalid flow query window")
        if end_ms - start_ms > 14 * DAY_MS:
            raise CollectorV4Error("flow query span exceeds 14-day safety bound")
        cap = self._bounded_limit(limit)
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)

        # The output limit applies after revision selection. Bound the raw scan independently.
        sql_limit = HARD_MAX_ROWS + 1
        cols = (
            "shard, boot_id, symbol, start_ms, part, revision, interval_ms, observed_minutes, "
            "price_scale, qty_scale, tick_units, order_tick_units, "
            "open_u, high_u, low_u, close_u, open_ms, close_ms, "
            "buy_u, sell_u, quote_u, agg_count, first_id, last_id, "
            "off_tick_count, metadata_epoch, quality_code, verified_zero, "
            "first_recv_ms, last_recv_ms"
        )
        with self._connect() as conn:
            _, active_boot_by_shard, _ = self._active_manifests(conn)
            receipt_map = self._receipt_metadata_map(conn, lane="flow", start_ms=start_ms, end_ms=end_ms)
            if sym_list:
                ph = ",".join("?" for _ in sym_list)
                raw_rows = conn.execute(
                    f"SELECT {cols} FROM flow_rows "
                    f"WHERE symbol IN ({ph}) AND start_ms>=? AND start_ms<? "
                    "ORDER BY start_ms, symbol, shard, boot_id, part, revision LIMIT ?",
                    (*sym_list, start_ms, end_ms, sql_limit),
                ).fetchall()
            else:
                raw_rows = conn.execute(
                    f"SELECT {cols} FROM flow_rows "
                    "WHERE start_ms>=? AND start_ms<? "
                    "ORDER BY start_ms, symbol, shard, boot_id, part, revision LIMIT ?",
                    (start_ms, end_ms, sql_limit),
                ).fetchall()

        scan_truncated = len(raw_rows) == sql_limit
        decoded: list[dict[str, Any]] = []
        fragment_parts = self._part_availability(receipt_map, now)
        future_rows = 0
        for r in raw_rows[:HARD_MAX_ROWS]:
            sh, boot_b, _, s_ms, part, rev = int(r[0]), r[1], r[2], int(r[3]), int(r[4]), int(r[5])
            b_hex = _boot_hex(boot_b)
            iv_ms = int(r[6])
            if cutoff_ms is not None and s_ms + iv_ms > cutoff_ms + 1:
                continue
            receipt = receipt_map.get((sh, b_hex, s_ms, part, rev))
            parts = fragment_parts.get((sh, b_hex, s_ms, rev, s_ms + iv_ms, receipt["expected_parts"])) if receipt else None
            item = self._decode_common_row(
                r, now_ms=now, lane="flow", receipt_parts=parts, receipt_info=receipt, cutoff_ms=cutoff_ms,
            )
            if item["availability_known"] and item["available_ms"] > now:
                future_rows += 1
                continue
            decoded.append(item)

        selected, superseded_dropped = self._select_highest_revisions(decoded)
        final_rows, cross_boot_overlap, overlap_boots, overlap_dropped = self._handle_cross_boot_overlap(
            selected, active_boot_by_shard=active_boot_by_shard, deduplicate_boots=deduplicate_boots
        )
        truncated = scan_truncated or len(final_rows) > cap
        final_rows = final_rows[:cap]
        return {
            "lane": "flow",
            "symbol": symbol,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "row_count": len(final_rows),
            "truncated": truncated,
            "superseded_revisions_dropped": superseded_dropped,
            "cross_boot_overlap": cross_boot_overlap,
            "overlapping_boot_ids": overlap_boots,
            "dropped_overlap_rows": overlap_dropped,
            "future_receipt_rows_skipped": future_rows,
            "rows": final_rows,
            "checked_ms": now,
        }

    def query_profiles(
        self,
        lane: str = "profile",
        symbols: list[str] | tuple[str, ...] | str | None = None,
        start_ms: int = 0,
        end_ms: int = 0,
        *,
        symbol: str | None = None,
        decode_levels: bool = False,
        limit: int | None = None,
        cutoff_ms: int | None = None,
        deduplicate_boots: bool = False,
        now_ms: int | None = None,
        coverage_decision_ms: int | None = None,
    ) -> dict[str, Any]:
        if symbol is None and isinstance(symbols, str):
            symbol = symbols
        sym_list = [symbol] if symbol is not None else ([str(s) for s in symbols] if symbols else None)
        if lane not in ("benchmark", "profile", "focus", "daily"):
            raise CollectorV4Error(f"invalid profile lane: {lane!r}")
        if type(start_ms) is not int or type(end_ms) is not int or end_ms <= start_ms:
            raise CollectorV4Error("invalid profile query window")
        max_span = 31 * DAY_MS if lane == "daily" else 14 * DAY_MS
        if end_ms - start_ms > max_span:
            raise CollectorV4Error(f"profile query span exceeds {max_span // DAY_MS}-day safety bound")
        cap = self._bounded_limit(limit)
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        sql_limit = HARD_MAX_ROWS + 1
        verify_fragments = lane == "profile" and coverage_decision_ms is not None
        # Include an overlap from the preceding native bucket so corrupt boundary
        # splices cannot disappear from the coverage check.
        scan_start = max(0, start_ms - V4_LANES["profile"] + MINUTE_MS) if verify_fragments else start_ms

        cols = (
            "shard, boot_id, symbol, start_ms, part, revision, interval_ms, observed_minutes, "
            "price_scale, qty_scale, tick_units, order_tick_units, "
            "open_u, high_u, low_u, close_u, open_ms, close_ms, "
            "buy_u, sell_u, quote_u, agg_count, first_id, last_id, "
            "off_tick_count, metadata_epoch, quality_code, verified_zero, "
            "first_recv_ms, last_recv_ms, profile_available, levels_blob"
        )
        with self._connect() as conn:
            _, active_boot_by_shard, _ = self._active_manifests(conn)
            receipt_map = self._receipt_metadata_map(conn, lane=lane, start_ms=start_ms, end_ms=end_ms)
            daily_map = self._daily_lineage_map(conn, symbol=symbol, start_ms=start_ms, end_ms=end_ms) if lane == "daily" else {}
            if sym_list:
                ph = ",".join("?" for _ in sym_list)
                raw_rows = conn.execute(
                    f"SELECT {cols} FROM profile_rows "
                    f"WHERE lane=? AND symbol IN ({ph}) AND start_ms>=? AND start_ms<? "
                    "ORDER BY start_ms, symbol, shard, boot_id, part, revision LIMIT ?",
                    (lane, *sym_list, scan_start, end_ms, sql_limit),
                ).fetchall()
            else:
                raw_rows = conn.execute(
                    f"SELECT {cols} FROM profile_rows "
                    "WHERE lane=? AND start_ms>=? AND start_ms<? "
                    "ORDER BY start_ms, symbol, shard, boot_id, part, revision LIMIT ?",
                    (lane, scan_start, end_ms, sql_limit),
                ).fetchall()

        scan_truncated = len(raw_rows) == sql_limit
        decoded: list[dict[str, Any]] = []
        future_rows = 0
        receipt_decision_ms = coverage_decision_ms if verify_fragments else now
        fragment_parts = self._part_availability(receipt_map, receipt_decision_ms)
        for r in raw_rows[:HARD_MAX_ROWS]:
            sh, boot_b, sym, s_ms, part, rev = int(r[0]), r[1], str(r[2]), int(r[3]), int(r[4]), int(r[5])
            b_hex = _boot_hex(boot_b)
            iv_ms = int(r[6])
            row_end = s_ms + iv_ms
            if verify_fragments and s_ms < start_ms and row_end <= start_ms:
                continue
            if not verify_fragments and cutoff_ms is not None and row_end > cutoff_ms + 1:
                continue
            receipt = receipt_map.get((sh, b_hex, s_ms, part, rev)) if lane != "daily" else None
            parts = fragment_parts.get((sh, b_hex, s_ms, rev, row_end, receipt["expected_parts"])) if receipt else None
            item = self._decode_common_row(
                r[:30],
                now_ms=now,
                lane=lane,
                receipt_parts=parts,
                receipt_info=receipt,
                daily_info=daily_map.get((sh, b_hex, sym, s_ms)) if lane == "daily" else None,
                cutoff_ms=cutoff_ms,
            )
            if lane != "daily" and item["availability_known"] and item["available_ms"] > receipt_decision_ms:
                future_rows += 1
                continue
            prof_avail = bool(r[30])
            blob = r[31]
            item["profile_available"] = prof_avail
            item["levels_blob_bytes"] = len(blob) if blob is not None else 0
            if decode_levels and prof_avail and blob is not None:
                item["_levels_blob"] = blob
            decoded.append(item)

        selected, superseded_dropped = self._select_highest_revisions(decoded)
        final_rows, cross_boot_overlap, overlap_boots, overlap_dropped = self._handle_cross_boot_overlap(
            selected, active_boot_by_shard=active_boot_by_shard, deduplicate_boots=deduplicate_boots
        )
        truncated = scan_truncated or len(final_rows) > cap
        final_rows = final_rows[:cap]
        for item in final_rows:
            blob = item.pop("_levels_blob", None)
            if blob is not None:
                ps = item["price_scale"]
                qs = item["qty_scale"]
                try:
                    raw_levels = decode_levels_compact(blob, max_levels=self.max_levels_per_row)
                except CollectorV4Error:
                    item.update(quality="quarantined", profile_available=False, decode_status="invalid_levels")
                    continue
                item["levels_raw"] = raw_levels
                item["levels"] = [
                    {
                        "price_u": p_u,
                        "price": str(scale_decimal(p_u, ps)),
                        "buy_u": b_u,
                        "sell_u": s_u,
                        "buy": str(scale_decimal(b_u, qs)),
                        "sell": str(scale_decimal(s_u, qs)),
                        "delta_u": b_u - s_u,
                        "count": cnt,
                    }
                    for p_u, b_u, s_u, cnt in raw_levels
                ]
        return {
            "lane": lane,
            "symbol": symbol,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "row_count": len(final_rows),
            "truncated": truncated,
            "superseded_revisions_dropped": superseded_dropped,
            "cross_boot_overlap": cross_boot_overlap,
            "overlapping_boot_ids": overlap_boots,
            "dropped_overlap_rows": overlap_dropped,
            "future_receipt_rows_skipped": future_rows,
            "rows": final_rows,
            "checked_ms": now,
        }

    def summarize_window(
        self,
        *,
        scope: list[str],
        lane: str,
        start_ms: int,
        end_ms: int,
        cutoff_ms: int,
        detail: bool = False,
        broad: bool = False,
        now_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return C03-compatible per-symbol evidence cards over [start_ms, end_ms) from V4 WAL DB."""
        if lane not in V4_LANES or (broad and lane != "flow"):
            raise CollectorV4Error(f"invalid V4 collector lane: {lane!r}")
        step = V4_LANES[lane]
        if (
            type(start_ms) is not int
            or type(end_ms) is not int
            or start_ms < 0
            or end_ms <= start_ms
            or start_ms % step
            or end_ms % step
            or end_ms > cutoff_ms + 1
        ):
            raise CollectorV4Error("collector window must align to lane and end at/before closed research cutoff")
        max_span = DAY_MS if broad else (31 * DAY_MS if lane == "daily" else 2 * DAY_MS)
        if end_ms - start_ms > max_span or not scope or len(scope) != len(set(scope)) or (not broad and len(scope) > 16) or (detail and (broad or len(scope) != 1)):
            raise CollectorV4Error("collector query bounds")

        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        expected_minutes = (end_ms - start_ms) // MINUTE_MS
        cov = self.coverage(lane=lane, start_ms=start_ms, end_ms=end_ms, now_ms=now)
        unresolved_gaps = [g for g in cov["gaps"] if not g["resolved"]]
        with self._connect() as conn:
            manifests_raw, _, owner_by_symbol = self._active_manifests(conn)
        manifest_by_shard = {m["shard"]: m for m in manifests_raw}

        cards: list[dict[str, Any]] = []
        for sym in scope:
            if lane == "flow":
                res = self.query_flow(
                    symbol=sym,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    cutoff_ms=cutoff_ms,
                    deduplicate_boots=True,
                    now_ms=now,
                )
            else:
                res = self.query_profiles(
                    lane=lane,
                    symbol=sym,
                    start_ms=start_ms,
                    end_ms=end_ms,
                    decode_levels=True,
                    limit=expected_minutes if lane == "profile" else None,
                    cutoff_ms=cutoff_ms,
                    deduplicate_boots=True,
                    now_ms=now,
                    coverage_decision_ms=now if lane == "profile" else None,
                )

            rows = res["rows"]
            if not rows:
                reason = "no_retained_v4_records_for_window"
                if res.get("future_receipt_rows_skipped"):
                    reason = f"{lane}_receipts_after_decision"
                elif owner_by_symbol and sym not in owner_by_symbol:
                    reason = "symbol_not_in_collector_manifest"
                _owner = owner_by_symbol.get(sym) if owner_by_symbol else None
                _oshard = _owner["shard"] if _owner else None
                if reason == "no_retained_v4_records_for_window" and any(
                    gap["shard"] == _oshard and gap["reason"] == "expired_local"
                    for gap in unresolved_gaps
                ):
                    reason = "v4_records_evicted_locally"
                cards.append({
                    "symbol": sym,
                    "status": "unavailable",
                    "quality": "unavailable",
                    "lane": lane,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "expected_minutes": expected_minutes,
                    "observed_minutes": 0,
                    "buy_units": None,
                    "sell_units": None,
                    "delta_units": None,
                    "delta_fraction": None,
                    "vwap_fraction": None,
                    "profile": None,
                    "profile_available": False,
                    "reason": reason,
                    "schema_version": SCHEMA_VERSION_V4,
                    "source_class": "collector_v4_binance_usdm_aggtrade",
                    "production_routable": False,
                    "observation_end_ms": end_ms,
                    "availability_ms": None,
                    "coverage_intervals": [i for i in cov["intervals"] if _oshard is None or i["shard"] == _oshard],
                    "gaps": [g for g in cov["gaps"] if _oshard is not None and g["shard"] == _oshard],
                    "shard_health": ({str(_oshard): cov["shard_health"][str(_oshard)]} if _oshard is not None and str(_oshard) in cov["shard_health"] else dict(cov["shard_health"])),
                })
                continue

            # Aggregate exact integer units and verify grid consistency
            grids = {(r["price_scale"], r["qty_scale"], r["tick_units"]) for r in rows}
            grid = list(next(iter(grids))) if len(grids) == 1 else None
            obs_min = sum(r["observed_minutes"] for r in rows)
            buy_sum = sum(r["buy_u"] for r in rows)
            sell_sum = sum(r["sell_u"] for r in rows)
            quote_sum = sum(r["quote_u"] for r in rows)
            delta_sum = buy_sum - sell_sum
            total_u = buy_sum + sell_sum
            agg_sum = sum(r["agg_count"] for r in rows)
            off_tick_sum = sum(r["off_tick_count"] for r in rows)

            shards_seen = sorted({r["shard"] for r in rows})
            boots_seen = sorted({r["boot_id"] for r in rows})
            sh_gaps = [g for g in unresolved_gaps if g["shard"] in shards_seen]
            all_multipart_complete = all(r["multipart_complete"] for r in rows)
            row_qualities = {r["quality"] for r in rows}
            quality_breakdown: dict[str, int] = {}
            raw_quality_breakdown: dict[str, int] = {}
            degraded_rows = []
            for r in rows:
                eq = r["quality"]
                rq = r.get("raw_quality") or eq
                quality_breakdown[eq] = quality_breakdown.get(eq, 0) + 1
                raw_quality_breakdown[rq] = raw_quality_breakdown.get(rq, 0) + 1
                if eq == "quarantined" or eq in _DEGRADED_QUALITIES:
                    degraded_rows.append(r)

            minutes_complete = obs_min == expected_minutes
            if lane == "profile":
                # The producer may split a 15m bucket at any minute boundary.
                # A volume total cannot distinguish a missing span from an overlap.
                profile_cursor = start_ms
                windows_complete = True
                for row in rows:
                    start, end = row["start_ms"], row["end_ms"]
                    if not (start == profile_cursor and start % MINUTE_MS == 0
                            and end % MINUTE_MS == 0 and start < end <= min(end_ms, (start // step + 1) * step)):
                        windows_complete = False
                    minutes_complete = minutes_complete and row["observed_minutes"] * MINUTE_MS == end - start
                    profile_cursor = end
                windows_complete = windows_complete and profile_cursor == end_ms
            else:
                windows_complete = (
                    [r["start_ms"] for r in rows] == list(range(start_ms, end_ms, step))
                    and all(r["end_ms"] - r["start_ms"] == step for r in rows)
                )
                minutes_complete = minutes_complete and all(r["observed_minutes"] * MINUTE_MS == step for r in rows)

            owner = owner_by_symbol.get(sym)
            continuous_source = (len(shards_seen) == 1 and len(boots_seen) == 1 and not res["cross_boot_overlap"]
                                 and (not owner or owner["shard"] == shards_seen[0]))
            transport_proven = (
                lane != "daily" and continuous_source and windows_complete and minutes_complete and all_multipart_complete
                and not res["truncated"] and all(r["receipt_verified"] and not r["physical_partition_conflict"] for r in rows)
            )
            # A stale transport flag is shard-wide diagnostics, not proof of
            # missing source activity for a symbol with exact receipt coverage.
            verified_transport_gaps = [
                g for g in sh_gaps if transport_proven and g["reason"] in _TRANSPORT_GAP_REASONS
            ]
            sh_gaps = [g for g in sh_gaps if g not in verified_transport_gaps]

            partial_reasons: list[str] = []
            if "quarantined" in row_qualities:
                agg_quality = "quarantined"
                partial_reasons.append("quarantined_rows")
            else:
                if not windows_complete:
                    partial_reasons.append("non_contiguous_windows")
                if not minutes_complete:
                    partial_reasons.append("incomplete_minute_coverage")
                if not all_multipart_complete:
                    partial_reasons.append("multipart_incomplete")
                if sh_gaps:
                    partial_reasons.append("unresolved_shard_gaps")
                if row_qualities & _DEGRADED_QUALITIES:
                    partial_reasons.append("degraded_row_quality")
                if grid is None:
                    partial_reasons.append("mixed_grids")
                if res["truncated"]:
                    partial_reasons.append("truncated_result")
                if any(r.get("physical_partition_conflict") for r in rows):
                    partial_reasons.append("physical_partition_conflict")
                if lane != "daily" and not all(r["receipt_verified"] for r in rows):
                    partial_reasons.append("profile_receipt_unverified" if lane == "profile" else "receipt_unverified")
                if lane == "flow" and not continuous_source:
                    partial_reasons.append("flow_source_discontinuity")
                if lane == "profile":
                    if not continuous_source:
                        partial_reasons.append("profile_source_discontinuity")
                    if any(not r["start_ms"] <= r["open_ms"] <= r["close_ms"] < r["end_ms"] for r in rows):
                        partial_reasons.append("profile_event_outside_interval")
                    if any(not (r.get("profile_available") and r.get("levels_raw"))
                           for r in rows if r["quality"] != "verified_zero_trade"):
                        partial_reasons.append("profile_levels_unavailable")
                if partial_reasons:
                    agg_quality = "partial"
                elif row_qualities == {"verified_zero_trade"}:
                    agg_quality = "verified_zero_trade"
                else:
                    agg_quality = "observed_contiguous_not_reconciled"
            qualification_detail = classify_card_qualification(
                agg_quality=agg_quality,
                partial_reasons=partial_reasons,
                expected_minutes=expected_minutes,
                observed_minutes=obs_min,
                shards_seen=shards_seen,
                boots_seen=boots_seen,
                cross_boot_overlap=bool(res["cross_boot_overlap"]),
                windows_complete=bool(windows_complete),
                minutes_complete=bool(minutes_complete),
                all_multipart_complete=bool(all_multipart_complete),
                unresolved_gap_count=len(sh_gaps),
                grid=grid,
                truncated=bool(res["truncated"]),
                agg_count=agg_sum,
                off_tick_count=off_tick_sum,
                degraded_rows=degraded_rows,
            )
            degraded_window_starts = [
                {
                    "start_ms": r["start_ms"],
                    "end_ms": r["end_ms"],
                    "quality": r["quality"],
                    "raw_quality": r.get("raw_quality") or r["quality"],
                    "quality_code": r["quality_code"],
                    "observed_minutes": r["observed_minutes"],
                    "multipart_complete": r["multipart_complete"],
                }
                for r in degraded_rows[:10]
            ]

            # Merge levels across rows for profile lanes
            merged_levels: dict[int, list[int]] = {}
            prof_available = False
            if lane != "flow" and grid is not None:
                for r in rows:
                    if r.get("profile_available") and r.get("levels_raw"):
                        prof_available = True
                        for p_u, b_u, s_u, cnt in r["levels_raw"]:
                            acc = merged_levels.get(p_u)
                            if acc is None:
                                merged_levels[p_u] = [b_u, s_u, cnt]
                            else:
                                acc[0] += b_u
                                acc[1] += s_u
                                acc[2] += cnt
            sorted_levels = [(p, v[0], v[1], v[2]) for p, v in sorted(merged_levels.items())]
            profile = _compute_profile_summary(sorted_levels) if prof_available and sorted_levels else None

            # CVD series & lineage proof
            cvd = []
            cum_delta = 0
            lineage = []
            for r in rows:
                cum_delta += r["delta_u"]
                cvd.append([r["start_ms"], r["delta_u"], cum_delta])
                lineage.append([
                    r["start_ms"],
                    r["part"],
                    r["revision"],
                    r["boot_id"],
                    r["segment_id"],
                    r["receipt_sha256"] or (r["daily_lineage"]["source_digest"] if r["daily_lineage"] else None),
                ])

            avail_known_all = all(r.get("availability_known") is True for r in rows)
            avail_max = max(r["available_ms"] for r in rows)
            avail_bases = sorted({str(r.get("availability_basis") or "unknown") for r in rows})
            freshness_min = min(r["freshness_ms"] for r in rows)
            first_recv_vals = [r["first_recv_ms"] for r in rows if r["first_recv_ms"] is not None]
            last_recv_vals = [r["last_recv_ms"] for r in rows if r["last_recv_ms"] is not None]
            retrieved_after = any(r["retrieved_after_cutoff"] for r in rows)
            ingest_times = [r["ingest_ms"] for r in rows]
            publish_times = [r["publish_ms"] for r in rows]
            skew_vals = [r["clock_skew_ms"] for r in rows if r.get("clock_skew_ms") is not None]
            # Detect local clock rollback/discontinuity across monotonically increasing event starts on same shard/boot
            rollback_detected = False
            last_ingest_by_sb = {}
            for r in sorted(rows, key=lambda x: (x["shard"], x["boot_id"], x["start_ms"])):
                ing = r.get("ingest_ms")
                if ing is None:
                    continue
                sb = (r["shard"], r["boot_id"])
                prev_ing = last_ingest_by_sb.get(sb)
                if prev_ing is not None and ing < prev_ing:
                    rollback_detected = True
                last_ingest_by_sb[sb] = ing
            clock_skew_summary = (
                {
                    "min_ms": min(skew_vals),
                    "max_ms": max(skew_vals),
                    "samples": len(skew_vals),
                    "local_clock_rollback_detected": rollback_detected,
                }
                if skew_vals else None
            )
            sh0 = shards_seen[0]
            m0 = manifest_by_shard.get(sh0)

            card: dict[str, Any] = {
                "symbol": sym,
                "lane": lane,
                "schema_version": SCHEMA_VERSION_V4,
                "shard": sh0,
                "boot_id": boots_seen[0],
                "boot_ids": boots_seen,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "native_storage_resolution_ms": step,
                "aggregation_window_ms": end_ms - start_ms,
                "records": len(rows),
                "expected_minutes": expected_minutes,
                "observed_minutes": obs_min,
                "buy_units": buy_sum,
                "sell_units": sell_sum,
                "delta_units": delta_sum,
                "delta_fraction": [delta_sum, total_u] if total_u else None,
                "vwap_fraction": [quote_sum, total_u] if total_u and grid is not None else None,
                "agg_count": agg_sum,
                "off_tick_count": off_tick_sum,
                "grid": grid,
                "profile": profile,
                "profile_available": bool(profile is not None),
                "quality": agg_quality,
                "status": "evaluated" if agg_quality in ("observed_contiguous_not_reconciled", "verified_zero_trade") else "insufficient",
                "quality_breakdown": quality_breakdown,
                "raw_quality_breakdown": raw_quality_breakdown,
                "degraded_row_count": len(degraded_rows),
                "partial_reasons": partial_reasons,
                "degraded_window_starts": degraded_window_starts,
                "qualification_detail": qualification_detail,
                "multipart_complete": all_multipart_complete,
                "cross_boot_overlap": res["cross_boot_overlap"],
                "overlapping_boot_ids": res["overlapping_boot_ids"],
                "superseded_revisions_dropped": res["superseded_revisions_dropped"],
                "gaps_in_window": len(sh_gaps),
                "verified_transport_gaps_in_window": len(verified_transport_gaps),
                "first_recv_ms": min(first_recv_vals) if first_recv_vals else None,
                "last_recv_ms": max(last_recv_vals) if last_recv_vals else None,
                "receipt_ms": max(ingest_times) if lane != "daily" and all(type(t) is int for t in ingest_times) else None,
                "source_publication_ms": max(publish_times) if all(type(t) is int for t in publish_times) else None,
                "clock_skew_summary": clock_skew_summary,
                # Freshness is evaluated at the cutoff. The local query has
                # a separate materialization time for strict decision replay.
                "retrieved_ms": self._materialization_clock_ms(),
                "available_ms_max": avail_max if avail_known_all else None,
                "retrieved_after_cutoff": retrieved_after,
                "freshness_ms": freshness_min,
                "observation_end_ms": end_ms,
                "availability_ms": avail_max if avail_known_all else None,
                "availability_known": avail_known_all,
                "availability_basis": (avail_bases[0] if len(avail_bases) == 1 else "mixed:" + ",".join(avail_bases)),
                "coverage_intervals": [i for i in cov["intervals"] if i["shard"] in shards_seen],
                "gaps": sh_gaps,
                "verified_transport_gaps": verified_transport_gaps,
                "shard_health": {str(s): cov["shard_health"][str(s)] for s in shards_seen if str(s) in cov["shard_health"]},
                "source_reported_ms": m0["updated_ms"] if m0 else None,
                "source_phase": (m0["body"].get("phase") if m0 else None),
                "source_class": "collector_v4_binance_usdm_aggtrade",
                "proof_rows": len(lineage),
                "proof_version": "v2_symbol_bound",
                "proof_legacy_sha256": hashlib.sha256(json.dumps(lineage, separators=(",", ":")).encode()).hexdigest(),
                "proof_sha256": hashlib.sha256(
                    json.dumps({"v": 2, "symbol": sym, "lane": lane, "lineage": lineage}, separators=(",", ":")).encode()
                ).hexdigest(),
                "proof_note": (
                    "V4 daily derived lineage digests; source segments may have aged out"
                    if lane == "daily"
                    else "V4 WAL read-only segment receipt digests with revision/multipart verification; not exchange reconciliation"
                ),
                "production_routable": False,
            }
            if grid is not None:
                ps, qs, _ = grid
                card["vwap_price_display"] = (
                    card["vwap_fraction"][0] / card["vwap_fraction"][1] / (10 ** ps)
                    if card["vwap_fraction"]
                    else None
                )
                # WP3: Expose exact OHLC display prices so v4_delta_displacement & auction acceptance work live!
                card["first_open_display"] = rows[0]["open_u"] / (10 ** ps)
                card["last_close_display"] = rows[-1]["close_u"] / (10 ** ps)
                card["high_display"] = max(r["high_u"] for r in rows) / (10 ** ps)
                card["low_display"] = min(r["low_u"] for r in rows) / (10 ** ps)
                if profile is not None:
                    prof_disp: dict[str, Any] = {
                        k: profile[k] / (10 ** ps) for k in ("poc", "vah", "val")
                    }
                    if sorted_levels:
                        scaled_lvls = [(p / (10 ** ps), b, s, c) for p, b, s, c in sorted_levels]
                        vols_nz = [b + s for _, b, s, _ in scaled_lvls if (b + s) > 0]
                        if vols_nz:
                            mean_lv = sum(vols_nz) / len(vols_nz)
                            prof_disp["hvns"] = [round(p, 10) for p, b, s, _ in scaled_lvls if (b + s) >= 1.5 * mean_lv][:8]
                            prof_disp["lvns"] = [round(p, 10) for p, b, s, _ in scaled_lvls if 0 < (b + s) <= 0.4 * mean_lv][:8]
                        try:
                            import analytical_microstructure as _am
                            fp_imb = _am.v4_footprint_imbalance(scaled_lvls, card=card)
                            ext_agg = _am.v4_extreme_price_aggression(
                                scaled_lvls,
                                open_price=card["first_open_display"],
                                close_price=card["last_close_display"],
                                card=card,
                            )
                            if fp_imb.get("status") == "ok":
                                card["footprint_imbalance_summary"] = {
                                    "buy_imbalance_count": fp_imb["buy_imbalance_count"],
                                    "sell_imbalance_count": fp_imb["sell_imbalance_count"],
                                    "net_imbalance_count": fp_imb["net_imbalance_count"],
                                    "stacked_buy_clusters": len(fp_imb["stacked_buy_clusters"]),
                                    "stacked_sell_clusters": len(fp_imb["stacked_sell_clusters"]),
                                }
                            if ext_agg.get("status") == "ok":
                                card["extreme_aggression_summary"] = {
                                    "low_extreme_volume_share": ext_agg["low_extreme"]["volume_share"],
                                    "low_extreme_delta_fraction": ext_agg["low_extreme"]["net_delta_fraction"],
                                    "high_extreme_volume_share": ext_agg["high_extreme"]["volume_share"],
                                    "high_extreme_delta_fraction": ext_agg["high_extreme"]["net_delta_fraction"],
                                    "close_position_in_range": ext_agg["close_position_in_range"],
                                    "objective_patterns": ext_agg["objective_patterns"],
                                }
                        except Exception:
                            pass
                    card["profile_prices_display"] = prof_disp
            if lineage:
                card["proof_first"] = lineage[0]
                card["proof_last"] = lineage[-1]
            if detail:
                card["proof"] = lineage
                card["cvd"] = cvd
                if sorted_levels and grid is not None:
                    ps, qs, _ = grid
                    card["levels"] = [
                        {
                            "price_u": p,
                            "price": str(scale_decimal(p, ps)),
                            "buy_u": b,
                            "sell_u": s,
                            "delta_u": b - s,
                            "count": c,
                        }
                        for p, b, s, c in sorted_levels
                    ]
            cards.append(card)
        return cards

    def query_benchmark_summary(
        self,
        *,
        start_ms: int,
        end_ms: int,
        cutoff_ms: int,
        symbols: list[str] | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Bounded 1m BTC/ETH benchmark lane summary (0 MB network, WP3 3.09)."""
        syms = list(symbols or ["BTCUSDT", "ETHUSDT"])
        step = V4_LANES["benchmark"]
        s_al = (int(start_ms) // step) * step
        e_al = (int(end_ms) // step) * step
        c_al = min(int(cutoff_ms), e_al)
        if e_al <= s_al:
            raise CollectorV4Error("benchmark window end_ms must exceed start_ms")
        cards = self.summarize_window(
            scope=syms, lane="benchmark", start_ms=s_al, end_ms=e_al, cutoff_ms=c_al,
            detail=False, broad=False, now_ms=now_ms,
        )
        has_eval = any(c.get("status") == "evaluated" for c in cards)
        has_rows = any((c.get("records") or 0) > 0 for c in cards)
        return {
            "status": "ok" if has_eval else ("partial" if has_rows else "unavailable"),
            "lane": "benchmark",
            "native_resolution_ms": step,
            "start_ms": s_al,
            "end_ms": e_al,
            "symbols": syms,
            "cards": cards,
        }

    def query_daily_continuity(
        self,
        *,
        symbol: str,
        days: int = 7,
        cutoff_ms: int | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Multi-day auction continuity from retained V4 `daily` profiles + `daily_lineage` (WP3 3.10)."""
        n_days = min(14, max(2, int(days)))
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cut = now if cutoff_ms is None else int(cutoff_ms)
        end_day = (cut // DAY_MS) * DAY_MS
        start_day = max(0, end_day - n_days * DAY_MS)
        res = self.query_profiles(
            lane="daily", symbol=symbol, start_ms=start_day, end_ms=end_day,
            decode_levels=True, cutoff_ms=cut, deduplicate_boots=True, limit=n_days * 2, now_ms=now,
        )
        day_cards = []
        for r in res["rows"]:
            ps = int(r["price_scale"])
            lvls = r.get("levels_raw") or []
            prof = _compute_profile_summary(lvls) if (r.get("profile_available") and lvls) else None
            day_cards.append({
                "symbol": symbol,
                "start_ms": r["start_ms"],
                "end_ms": r["end_ms"],
                "quality": r["quality"],
                "first_open_display": r["open_u"] / (10 ** ps),
                "high_display": r["high_u"] / (10 ** ps),
                "low_display": r["low_u"] / (10 ** ps),
                "last_close_display": r["close_u"] / (10 ** ps),
                "profile_prices_display": ({k: prof[k] / (10 ** ps) for k in ("poc", "vah", "val")} if prof else None),
                "levels": [{"price": p / (10 ** ps), "buy_u": b, "sell_u": s, "count": c} for p, b, s, c in lvls] if lvls else [],
                "daily_lineage": r.get("daily_lineage"),
            })
        import analytical_microstructure as _am
        comp = _am.v4_composite_auction(day_cards) if day_cards else {"status": "insufficient", "periods": 0}
        return {
            "status": "ok" if day_cards else "unavailable",
            "symbol": symbol,
            "days_requested": n_days,
            "days_retained": len(day_cards),
            "start_ms": start_day,
            "end_ms": end_day,
            "composite_auction": comp,
            "daily_lineage_count": sum(1 for d in day_cards if d.get("daily_lineage")),
            "days": [
                {k: v for k, v in dc.items() if k != "levels"}
                for dc in day_cards
            ],
        }

    @staticmethod
    def qualified_flow_row(row: dict[str, Any], *, cutoff_ms: int, decision_ms: int | None = None) -> bool:
        """Native flow requires its own window, receipt, qualified minutes and physical identity."""
        start, end = row.get("start_ms"), row.get("end_ms")
        available = row.get("available_ms")
        step = V4_LANES["flow"]
        decision = cutoff_ms if decision_ms is None else decision_ms
        return (
            row.get("lane") == "flow" and isinstance(row.get("symbol"), str)
            and type(start) is int and type(end) is int and 0 <= start < end <= cutoff_ms + 1
            and start % step == 0 and end - start == step
            and row.get("interval_ms") == step and row.get("observed_minutes") == step // MINUTE_MS
            and row.get("quality") in ("observed_contiguous", "complete", "correction", "verified_zero_trade")
            and row.get("availability_known") is True and type(available) is int and end <= available <= decision
            and bool(row.get("receipt_sha256")) and bool(row.get("segment_id"))
            and row.get("multipart_complete") is True and bool(row.get("boot_id"))
            and not row.get("cross_boot_overlap") and not row.get("physical_partition_conflict")
        )

    def scan_flow_anomalies(
        self,
        *,
        start_ms: int,
        end_ms: int,
        cutoff_ms: int,
        top_k: int = 15,
        min_quote_usd: float = 1_000_000.0,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Fast bounded read-only SQL scan across retained `flow_rows` for independent collector-driven discovery (WP3 3.11).

        Single indexed SQL scan with zero `levels_blob` decoding; ranks symbols by:
        - strongest positive/negative executed delta fraction,
        - strongest flow-vs-price divergence (high executed delta with opposing/muted displacement),
        - strongest participation concentration.
        """
        step = V4_LANES["flow"]
        s_al = (int(start_ms) // step) * step
        e_al = (int(end_ms) // step) * step
        decision_ms = int(cutoff_ms)
        if e_al <= s_al or (e_al - s_al) > 2 * DAY_MS:
            raise CollectorV4Error("scan_flow_anomalies requires a valid window <= 48h")
        k_lim = min(50, max(3, int(top_k)))
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        per_sym: dict[str, dict[str, Any]] = {}
        decimals = Context(prec=90)
        excluded = 0
        # Bound each raw window without diluting earlier windows or truncating revisions to top_k.
        for start in range(s_al, e_al, 3_600_000):
            end = min(start + 3_600_000, e_al)
            result = self.query_flow(start_ms=start, end_ms=end, cutoff_ms=decision_ms,
                                     limit=HARD_MAX_ROWS, deduplicate_boots=True, now_ms=now)
            if result["truncated"]:
                return {"status": "insufficient", "reason": "flow_scan_truncated", "lane": "flow"}
            for row in result["rows"]:
                if not self.qualified_flow_row(row, cutoff_ms=min(e_al, decision_ms), decision_ms=decision_ms):
                    excluded += 1
                    continue
                sym = row["symbol"]
                if sym not in per_sym:
                    per_sym[sym] = {
                        "symbol": sym, "first_open": Decimal(row["open"]),
                        "buy": Decimal(0), "sell": Decimal(0), "quote": Decimal(0), "rows": 0,
                    }
                acc = per_sym[sym]
                acc["last_close"] = Decimal(row["close"])
                for field in ("buy", "sell", "quote"):
                    acc[field] = decimals.add(acc[field], Decimal(row[field]))
                acc["rows"] += 1
        expected_rows = max(1, (e_al - s_al) // step)
        candidates = []
        for acc in per_sym.values():
            total = decimals.add(acc["buy"], acc["sell"])
            if total <= 0 or acc["first_open"] <= 0:
                continue
            quote_usd = acc["quote"]
            if quote_usd < Decimal(str(min_quote_usd)):
                continue
            df = float(decimals.divide(decimals.subtract(acc["buy"], acc["sell"]), total))
            ret_pct = float(100 * (acc["last_close"] / acc["first_open"] - 1))
            cov_ratio = min(1.0, acc["rows"] / expected_rows)
            # Objective divergence score: opposite-sign flow vs return, or strong delta with muted move
            div_score = abs(df) * max(0.0, 1.0 - abs(ret_pct) / 2.0) if (df * ret_pct <= 0 or abs(ret_pct) < 1.0) else 0.0
            candidates.append({
                "symbol": acc["symbol"],
                "delta_fraction": round(df, 6),
                "return_pct": round(ret_pct, 4),
                "quote_usd": round(float(quote_usd), 2),
                "quote_usd_exact": str(quote_usd),
                "base_volume_exact": str(total),
                "coverage_status": "complete" if acc["rows"] == expected_rows else "partial",
                "coverage_ratio": round(cov_ratio, 4),
                "rows": acc["rows"],
                "flow_price_divergence_score": round(div_score, 6),
            })
        top_pos = sorted([c for c in candidates if c["delta_fraction"] > 0], key=lambda x: x["delta_fraction"], reverse=True)[:k_lim]
        top_neg = sorted([c for c in candidates if c["delta_fraction"] < 0], key=lambda x: x["delta_fraction"])[:k_lim]
        top_div = sorted([c for c in candidates if c["flow_price_divergence_score"] > 0], key=lambda x: x["flow_price_divergence_score"], reverse=True)[:k_lim]
        top_vol = sorted(candidates, key=lambda x: x["quote_usd"], reverse=True)[:k_lim]
        pos_cnt = sum(1 for c in candidates if c["delta_fraction"] > 0)
        return {
            "status": "ok" if candidates else "insufficient",
            "lane": "flow",
            "start_ms": s_al,
            "end_ms": e_al,
            "evaluated_symbols": len(candidates),
            "excluded_unqualified_rows": excluded,
            "min_quote_usd": float(min_quote_usd),
            "universe_breadth_positive_share": round(pos_cnt / len(candidates), 6) if candidates else None,
            "top_positive_delta": top_pos,
            "top_negative_delta": top_neg,
            "top_flow_price_divergence": top_div,
            "top_participation_quote_usd": top_vol,
            "provenance": {"source": "collector_v4_flow_rows_readonly", "scanned_at_ms": now},
            "limitations": [
                "Independent objective flow-anomaly scan from local Collector V4 SQLite (0 MB exchange traffic); candidates require structural/L2/regime validation.",
            ],
        }


def open_v4(db_path: str | Path, **kwargs: Any) -> CollectorV4Reader:
    return CollectorV4Reader(db_path, **kwargs)
