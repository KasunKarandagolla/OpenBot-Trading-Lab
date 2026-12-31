# Hosted Collector V4 <-> Local Plugin V4.1 Compatibility Contract

**Status:** Additive backward-compatible handover specification (local implementation complete; hosted implementation owned by Gemini).  
**Base protocol:** `OBC4` (`protocol_version = 4`, `frame_version = 1`, `SCHEMA_MANIFEST_V4 = "jackal-data-v4"`).  
**Base repository commit:** `fac916f3753e3d1dd5ef94a59f33b3a564b52c4a` (`DEV14+C2.1`).  
**Unchanged golden pack:** `collector-v4/fixtures/v4_golden/golden_pack_v4.obc4` (`16,538` bytes, SHA-256 `ba0a234e9ac91ba2de096fd56e4f21487e66d6d07bb37fc2d707cc5250b827d6`).

> **Non-breaking guarantee:** Existing `OBC4` 18-byte big-endian framing, magic `OBC4`, `frame_version = 1`, frame types `1..=4`, segment filenames (`minute-*` and `seg-*`), `WireRecord` 4-tuple exact `u64`/`u128` conservation rules, and legacy SQLite table DDL remain unchanged. Existing `jackal-collector` and `collector-harness` structs in `collector-proto` keep exact existing fields; V4.1 optional extensions live in `collector_proto::compat` so old hosts, mixed shards, and rollback binaries continue compiling and interoperating without flag days.

---

## 1. Compatibility Matrix

| Pair | Expected Behavior | Status |
|---|---|---|
| Old host (DEV14 `fac916f`) + New local plugin | Sends plain `GET /v4/status` (with `Accept-Encoding: gzip` + optional `If-None-Match` — ignored safely by old host), never sends `?compact=1` unless advertised, omits `after_start_ms` when `None`, enforces `effective_range_status` locally (`F-23`), blocks `segments_sent == 0` cursor advance (`F-04`), detects cursor loops, and runs bounded cursor-free range reconciliation for `F-05` shortfalls. | Verified by Rust mock-HTTP tests |
| Mixed shards (1 old host + 1 new host) + New local plugin | Per-shard capability state (`status_etag`, `status_compact_supported`, `status_reserve_bytes`, lane pull-size ring) is isolated per `shard` index (`0` vs `1`). One shard failing, halting, or lagging never blocks or taints the other. | Verified by Rust tests |
| New host (planned Gemini artifact) + Old local plugin | New fields (`after_start_ms`, `bin_step_ticks`, `capabilities`, `ETag`, `gzip` only when requested via `Accept-Encoding`) are all optional (`#[serde(default)]`). Old plugin ignores unknown JSON fields and never sends `Accept-Encoding: gzip`, so old plugin keeps working during rollback. | Fixture-verified; real executable interop pending Gemini artifact |
| Historical SQLite DB + New local plugin | Zero destructive schema migrations; zero altered table DDL. New telemetry is stored in existing `meta` table key `'wal_checkpoint_telemetry'`. Rollback to old `collector-plugin.exe` ignores unknown `meta` keys cleanly. | Verified by Rust tests |

---

## 2. Composite Cursor & Zero-Segment Deadline (`F-04`, `F-05`)

**Additive golden vector:** `collector-v4/fixtures/v4_compat/cursor_composite_v41.json`

### Required hosted fix (Gemini)
1. **`F-04` (`collector-v4/src/v4_api.rs:446-469`):** In `Obc4StreamReader::advance`, when `Instant::now() >= self.deadline` and `self.cursor == 0`, DO NOT emit `plan[0].id` as `after_id`. Preserve the caller's original request continuation cursor (or `None` if the request had no continuation) so segment `0` is delivered on retry.
2. **`F-05` (`collector-v4/src/v4_api.rs:215-255`):** `handle_v4_pull` sorts by `(start_ms, id)` but currently filters continuation by lexicographic `id` alone (`'m' < 's'`, so a `seg-*` cursor skips subsequent `minute-*` segments!).
   - Extend `PullCursor` with optional:
     ```json
     "after_start_ms": 1800000000000
     ```
     (`#[serde(default, skip_serializing_if = "Option::is_none")] pub after_start_ms: Option<u64>`).
   - Compare `(entry.start_ms, entry.id)` against `(after_start_ms, after_id)` (ascending: skip `<=`; `newest_first`: skip `>=`).
   - When `after_start_ms` is absent (old plugin request), locate `after_id` by exact match in the sorted plan and slice after that index (or parse `start_ms` strictly from `parse_segment_id(after_id)`).

### Local plugin behavior already implemented
- Parses `after_start_ms` if present in `SUMMARY.continuation` and echoes it on the next page.
- Omits `after_start_ms` in JSON when `None` (`skip_serializing_if = "Option::is_none"`).
- Refuses to advance on `summary.truncated && summary.segments_sent == 0` (`F-04` defense-in-depth).
- Tracks `seen_cursors` per pull call to halt non-advancing cursor loops immediately.
- On shortfall / missing-`SUMMARY` / cursor halt, records explicit `not_received` gaps and runs bounded (`<= 2` rounds, strict forward-progress gated) cursor-free range reconciliation using only `db.missing_windows()` and bounded `exclude_ids` from `db.held_segment_ids()`.

---

## 3. Terminal `SUMMARY` Grace Window & Effective Range Status (`F-20`, `F-23`)

**Additive golden vector:** `collector-v4/fixtures/v4_compat/summary_grace_v41.json`

### Required hosted fix (Gemini)
- **`F-20` (`collector-v4/src/v4_api.rs:654-657`):** Check `self.deadline` only between segments (leaving a bounded 1–2s grace window to finish the active segment and emit the terminal `SUMMARY` frame). Avoid aborting mid-segment without `SUMMARY`.

### Local plugin behavior already implemented
- **`F-23`:** `collector_proto::compat::effective_range_status(...)` NEVER reports `RangeStatus::Satisfied` when:
  - `stream_error.is_some()` or `summary.is_none()`,
  - `missing_intervals` is non-empty,
  - `sent_segments < matched_segments` (even when `truncated && continuation.is_some()` — it stays `Partial` until subsequent pages complete coverage),
  - local DB `missing_windows` still has uncovered intervals (including missing multi-part fragments where `part < expected_parts`).
- Completely verified segments received before truncation commit individually; remaining unreceived windows stay explicitly flagged `not_received` so the next cycle retries without losing progress.

---

## 4. Profile Coarsening Metadata (`F-07`)

**Additive golden vector:** `collector-v4/fixtures/v4_compat/bin_step_ticks_v41.json`

### Proposed optional field (Gemini)
- Add optional `#[serde(default, skip_serializing_if = "Option::is_none")] pub bin_step_ticks: Option<u64>` to `WireRow` and `V4SegmentHeader` (`None` implies `1` for legacy rows).
- **Invariant for legacy validator compatibility:** `tick_units` MUST remain the exact divisor of every `levels[i][0]` price unit (i.e., `levels[i][0] % tick_units == 0`). When coarsening by factor `k` (e.g., `2`, `5`, `10`), set `tick_units = base_tick_units * k` (or keep `tick_units = 1` when off-order-tick prices are present and scale bins explicitly) and record `bin_step_ticks = Some(k)`. Never drop trades from OHLC/buy/sell/quote/count when the level map hits its cap.

---

## 5. `/v4/status` Bandwidth Reduction Contract (`F-16`)

**Additive golden vector:** `collector-v4/fixtures/v4_compat/status_compat_v41.json`

> **CRITICAL old-host quirk (`collector-v4/src/api.rs:119`):** The DEV14 hosted server matches `path == "/v4/status"` by exact string equality. Sending `GET /v4/status?compact=1` to an old host returns **`404 Not Found`**. Local plugin therefore MUST NOT send `?compact=1` unless a prior `GET /v4/status` explicitly advertised capability support.

### Proposed hosted enhancements (Gemini — all optional)
1. **HTTP `ETag` + `If-None-Match` (`304 Not Modified`):**
   - Return a strong or weak `ETag` reflecting `(boot_id, phase, catalog_generation, host_state, metadata_epoch, lane_horizons_digest)` (exclude volatile `server_ms` / `reported_ms` / CPU sample jitter from the ETag so unchanged shards return `304`!).
   - On matching `If-None-Match`, return `304 Not Modified` with empty body (`~200–350 B` headers vs `~8.4 KiB` JSON).
2. **`Accept-Encoding: gzip`:**
   - When the request includes `Accept-Encoding: gzip`, compress the JSON body with gzip and set `Content-Encoding: gzip`.
   - Local plugin decompresses via `flate2::read::GzDecoder` with a strict `2 MiB` output cap and accounts **compressed wire body bytes** (not inflated JSON bytes).
3. **Capability-gated `?compact=1`:**
   - Advertise `"capabilities": ["compact_status"]` (or `"status_compact_supported": true`) in normal `GET /v4/status` JSON.
   - When `?compact=1` is requested, omit large unchanged arrays (`assigned_symbols`, `quarantine_records`) while preserving `schema`, `boot_id`, `phase`, `shard`, `production_routable`, `server_ms`, `reported_ms`, `catalog_generation`, `metadata_epoch`, `host_state`, `halt_reason`, `lane_horizons`, and `available_boots`.
   - Local plugin automatically clears the capability flag and falls back to plain `GET /v4/status` if `?compact=1` ever returns `400` or `404`.

---

## 6. Additional Hosted Handover Items Observed Live (Read-Only Evidence)

- **`F-06` live manifestation on Shard 1:** Analysis of `C:\OpenBotCollectorV4\data\plugin_daemon.jsonl` (8,517 lines, 192.27h span, read-only) shows Shard 0 and Shard 1 were symmetric 41h prior (`77` segs/h, `~1.8–2.0 MB/h`, `0` gaps). Starting 40h prior, Shard 1 jumped to `91–101` segs/h (`+14–24` extra segs/h), `4.7–6.7 MB/h` (~`127 MB/day` vs `~50 MB/day` on Shard 0), and ~1 `gaps_recorded` per cycle (trailing 344-cycle streak). This matches `F-06` (`TierStore::update_pressure` permanently latching `Degraded` on monotonic `profile_drops > 0`, forcing fragmented profile segments).
- **`F-09` (hosted eviction):** Recommended gzip-6 for sealed segments (`-10.7%` observed on golden profile) and evicting `benchmark` before `flow`/`profile` under the `600 MiB` cap.
- **`F-17` (prior-boot recovery):** Recommended append-only fsynced `journal_index.jsonl` sidecar preserving `expected_parts`, `row_count`, `metadata_epoch`, `quality`, and `supersedes_sha256` across container restarts so incomplete multi-part chains are never misreported as complete.
- **`F-01`, `F-02`, `F-03`, `F-19`, `F-22`:** Remain hosted-owned in `collector-v4/src/` and `collector-v4/Dockerfile`. Local plugin mitigates `F-19` global `200ms` limiter collisions via per-shard `220ms` request pacing.
