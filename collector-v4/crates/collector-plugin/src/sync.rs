//! Incremental priority sync engine with persistent HTTPS keep-alive pool,
//! latest-first recovery, Retry-After/backoff, independent shard progress,
//! interval-based gap tracking, adaptive hard-bounded reservations, ETag/gzip
//! `/v4/status` support, and exact byte-budget enforcement.

use crate::{
    budget,
    config::{PluginConfig, ShardEndpoint, DAY_MS},
    db::{CheckpointTelemetry, IngestOutcome, PluginDb},
};
use anyhow::{ensure, Context, Result};
use collector_proto::{
    compat::{
        effective_range_status, read_pack_stream_v41, PullCursorV41, PullRequestV41,
    },
    framing::CountingReader,
    PullRange, PullTier, RangeStatus, V4ManifestFrame, HARD_PACK_PAYLOAD_BYTES,
    MAX_PACK_DURATION_MS, MINUTE_MS, SOFT_PACK_MAX_SEGMENTS, SOFT_PACK_PAYLOAD_BYTES,
};
use flate2::read::GzDecoder;
use reqwest::{
    blocking::Client,
    header::{ACCEPT_ENCODING, CONTENT_ENCODING, ETAG, IF_NONE_MATCH, RETRY_AFTER},
    redirect::Policy,
};
use serde::Serialize;
use serde_json::Value;
use std::{
    collections::{HashMap, HashSet, VecDeque},
    io::Read,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

/// Hosted `POST /v4/pull` rejects bodies over 32 KiB (`pull_body_bound`).
/// Real segment IDs are ~134 chars, so the protocol's 256-ID count bound
/// serializes to ~35 KiB and always failed. Keep a 2x safety margin and
/// cap the serialized `exclude_ids` payload explicitly by bytes.
pub const MAX_PULL_BODY_BYTES: usize = 16 * 1024;
pub const MAX_EXCLUDE_SERIALIZED_BYTES: usize = 4 * 1024;
const MAX_EXCLUDE_IDS: usize = 256;
const MIN_INTER_REQUEST_MS: u64 = 220;
const INITIAL_STATUS_RESERVE_BYTES: u64 = 16 * 1024;
const MAX_STATUS_BODY_BYTES: u64 = 2 * 1024 * 1024;
const HTTP_HEADER_ALLOWANCE_BYTES: u64 = 4 * 1024;
const MAX_RECONCILE_ROUNDS: u32 = 2;
const PULL_HISTORY_LEN: usize = 16;

fn exclude_serialized_len(ids: &[String]) -> usize {
    ids.iter().map(|s| s.len() + 3).sum()
}

/// Drop oldest IDs until the serialized exclude list fits the byte budget.
fn trim_exclude_ids(ids: &mut Vec<String>) {
    while ids.len() > MAX_EXCLUDE_IDS || exclude_serialized_len(ids) > MAX_EXCLUDE_SERIALIZED_BYTES {
        if ids.is_empty() {
            break;
        }
        ids.remove(0);
    }
}

fn lane_idx(lane: &str) -> usize {
    match lane {
        "benchmark" => 0,
        "flow" => 1,
        "profile" => 2,
        "focus" => 3,
        _ => 1,
    }
}

fn lane_initial_pack_bytes(lane: &str) -> u64 {
    match lane {
        "benchmark" | "focus" => 32 * 1024,
        "flow" => 64 * 1024,
        "profile" => 256 * 1024,
        _ => 64 * 1024,
    }
}

fn lane_floor_pack_bytes(lane: &str) -> u64 {
    match lane {
        "benchmark" | "focus" => 16 * 1024,
        "flow" => 32 * 1024,
        "profile" => 64 * 1024,
        _ => 32 * 1024,
    }
}

/// Clamp pull ranges to the server lane horizons from `/v4/status`
/// (`oldest_ms`..`newest_ms + cadence`). This eliminates empty pulls for
/// not-yet-sealed tails and for pre-retention history the server no longer
/// holds. Lanes absent from the horizon map keep their original ranges
/// (back-compat with mock servers).
fn clamp_ranges_to_horizons(
    ranges: Vec<PullRange>,
    horizons: &HashMap<String, (Option<u64>, Option<u64>)>,
) -> Vec<PullRange> {
    let mut out = Vec::with_capacity(ranges.len());
    for r in ranges {
        let Some(&(oldest, newest)) = horizons.get(&r.lane) else {
            out.push(r);
            continue;
        };
        let Some(newest) = newest else { continue };
        let cadence = collector_proto::lane_cadence_ms(&r.lane).unwrap_or(MINUTE_MS);
        let start_ms = r.start_ms.max(oldest.unwrap_or(r.start_ms));
        let end_ms = r.end_ms.min(newest.saturating_add(cadence));
        if start_ms < end_ms {
            out.push(PullRange {
                start_ms,
                end_ms,
                ..r
            });
        }
    }
    out
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct ShardSyncReport {
    pub shard: u8,
    pub reachable: bool,
    pub boot_id: Option<String>,
    pub segments_accepted: u32,
    pub segments_duplicate: u32,
    pub segments_evicted: u32,
    pub segments_deferred: u32,
    pub rows_ingested: u64,
    pub bytes_rx: u64,
    pub bytes_tx: u64,
    pub gaps_recorded: u32,
    pub error: Option<String>,
    pub truncated_packs: u32,
    pub incomplete_ranges: u32,
    pub cursor_loops_detected: u32,
    pub reconcile_rounds: u32,
    pub reserved_bytes_total: u64,
    pub peak_reserved_bytes: u64,
    pub status_304_hits: u32,
    pub status_gzip_responses: u32,
    pub http_429_count: u32,
    pub failed_bytes_unknown_rx: u32,
}

#[derive(Clone, Debug, Serialize)]
pub struct SyncCycleReport {
    pub ts_ms: u64,
    pub shards: Vec<ShardSyncReport>,
    pub daily_rollups_built: u64,
    pub retention_rows_pruned: u64,
    pub budget: budget::BudgetSnapshot,
    pub db_total_bytes: u64,
    pub db_wal_bytes: u64,
    pub db_free_bytes: u64,
    pub wal_checkpoint: Option<CheckpointTelemetry>,
    pub reservation_summary: budget::ReservationSummary,
}

enum StatusFetchOutcome {
    Ready(Value),
    Failed,
}

pub struct SyncEngine {
    cfg: PluginConfig,
    client: Client,
    seq: u64,
    backoff_s: [u64; 2],
    next_eligible_ms: [u64; 2],
    last_req_instant: [Option<Instant>; 2],
    status_etag: [Option<String>; 2],
    cached_status_json: [Option<Value>; 2],
    cached_status_fetched_ms: [u64; 2],
    status_compact_supported: [bool; 2],
    status_reserve_bytes: [u64; 2],
    pull_body_history: [VecDeque<u64>; 8],
}

impl SyncEngine {
    pub fn new(cfg: PluginConfig) -> Result<Self> {
        let client = Client::builder()
            .redirect(Policy::none())
            .connect_timeout(Duration::from_secs(10))
            .timeout(Duration::from_secs(35))
            .pool_max_idle_per_host(2)
            .pool_idle_timeout(Duration::from_secs(90))
            .user_agent("openbot-collector-plugin/0.1")
            .build()
            .context("build persistent HTTP client")?;
        Ok(Self {
            cfg,
            client,
            seq: 0,
            backoff_s: [0, 0],
            next_eligible_ms: [0, 0],
            last_req_instant: [None, None],
            status_etag: [None, None],
            cached_status_json: [None, None],
            cached_status_fetched_ms: [0, 0],
            status_compact_supported: [false, false],
            status_reserve_bytes: [INITIAL_STATUS_RESERVE_BYTES; 2],
            pull_body_history: Default::default(),
        })
    }

    fn pace_shard(&mut self, shard: u8) {
        let idx = shard as usize;
        if let Some(prev) = self.last_req_instant[idx] {
            let elapsed = prev.elapsed();
            let min_gap = Duration::from_millis(MIN_INTER_REQUEST_MS);
            if elapsed < min_gap {
                std::thread::sleep(min_gap - elapsed);
            }
        }
        self.last_req_instant[idx] = Some(Instant::now());
    }

    fn record_pull_size(&mut self, shard: u8, lane: &str, body_bytes: u64) {
        if body_bytes == 0 {
            return;
        }
        let ring = &mut self.pull_body_history[shard as usize * 4 + lane_idx(lane)];
        if ring.len() >= PULL_HISTORY_LEN {
            ring.pop_front();
        }
        ring.push_back(body_bytes);
    }

    fn adaptive_pack_bytes(&self, shard: u8, ranges: &[PullRange]) -> u64 {
        let primary_lane = ranges.first().map(|r| r.lane.as_str()).unwrap_or("flow");
        let cadence = collector_proto::lane_cadence_ms(primary_lane).unwrap_or(MINUTE_MS);
        let total_intervals: u64 = ranges
            .iter()
            .map(|r| {
                let c = collector_proto::lane_cadence_ms(&r.lane).unwrap_or(cadence);
                r.end_ms.saturating_sub(r.start_ms).saturating_add(c - 1) / c
            })
            .sum::<u64>()
            .max(1);
        let floor = lane_floor_pack_bytes(primary_lane);
        let init = lane_initial_pack_bytes(primary_lane);
        let ring = &self.pull_body_history[shard as usize * 4 + lane_idx(primary_lane)];
        let base = if ring.len() >= 3 {
            let mut sorted: Vec<u64> = ring.iter().copied().collect();
            sorted.sort_unstable();
            let p95 = sorted[((sorted.len() * 95) / 100).min(sorted.len() - 1)];
            let med = sorted[sorted.len() / 2];
            if total_intervals <= 2 {
                p95.saturating_mul(13) / 10 + 4 * 1024
            } else {
                med.saturating_mul(total_intervals)
                    .max(p95.saturating_mul(13) / 10)
                    .saturating_add(16 * 1024)
            }
        } else if total_intervals <= 2 {
            init
        } else {
            init.saturating_mul(total_intervals.min(8))
        };
        base.clamp(floor, SOFT_PACK_PAYLOAD_BYTES)
    }

    pub fn run_once(&mut self, db: &mut PluginDb, ts_ms: u64) -> Result<SyncCycleReport> {
        // Always prune BEFORE checking ceiling or writing new data (fixes V3 deadlock!).
        let pruned = db.run_retention(&self.cfg, ts_ms).unwrap_or(0);
        let mut reports = Vec::with_capacity(self.cfg.shards.len());
        let shards = self.cfg.shards.clone();
        for ep in &shards {
            // Independent shard progress: one unreachable shard never blocks the healthy shard.
            let rep = self.sync_shard(db, ep, ts_ms);
            reports.push(rep);
        }
        let daily = db.build_dirty_daily_rollups(ts_ms).unwrap_or(0);
        let snap = budget::shared_snapshot(&db.conn, &self.cfg.bandwidth, ts_ms)?;
        let res_sum = budget::reservation_summary(&self.cfg.bandwidth, ts_ms).unwrap_or_default();
        let disk = db.disk_stats();
        Ok(SyncCycleReport {
            ts_ms,
            shards: reports,
            daily_rollups_built: daily,
            retention_rows_pruned: pruned,
            budget: snap,
            db_total_bytes: disk.total_bytes,
            db_wal_bytes: disk.wal_bytes,
            db_free_bytes: disk.free_bytes,
            wal_checkpoint: db.last_checkpoint.clone(),
            reservation_summary: res_sum,
        })
    }

    pub fn run_daemon(&mut self, db: &mut PluginDb, stop: Arc<AtomicBool>) -> Result<()> {
        let poll = Duration::from_secs(self.cfg.poll_interval_s);
        // Scheduled-task launches have no visible stdout; also append each
        // cycle report next to the DB so failures are diagnosable later.
        let log_path = std::path::Path::new(&self.cfg.db_path)
            .parent()
            .map(|p| p.join("plugin_daemon.jsonl"));
        while !stop.load(Ordering::Relaxed) {
            let ts = now_ms();
            let rep = self.run_once(db, ts)?;
            if let Ok(line) = serde_json::to_string(&rep) {
                println!("{line}");
                if let Some(p) = &log_path {
                    use std::io::Write;
                    if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(p) {
                        let _ = writeln!(f, "{line}");
                    }
                }
            }
            let slept_steps = poll.as_secs().max(1) * 4;
            for _ in 0..slept_steps {
                if stop.load(Ordering::Relaxed) {
                    break;
                }
                std::thread::sleep(Duration::from_millis(250));
            }
        }
        let _ = db.checkpoint_with_telemetry(self.cfg.wal_checkpoint_bytes, true, now_ms());
        Ok(())
    }

    fn fetch_status(
        &mut self,
        db: &mut PluginDb,
        ep: &ShardEndpoint,
        token: &str,
        ts_ms: u64,
        rep: &mut ShardSyncReport,
    ) -> StatusFetchOutcome {
        let idx = ep.shard as usize;
        let mut tried_compact_fallback = false;
        let mut tried_reserve_bump = false;

        loop {
            let use_compact = self.status_compact_supported[idx];
            let status_url = if use_compact {
                format!("{}/v4/status?compact=1", ep.url.trim_end_matches('/'))
            } else {
                format!("{}/v4/status", ep.url.trim_end_matches('/'))
            };
            let etag_hdr_extra = self.status_etag[idx]
                .as_ref()
                .map(|e| e.len() as u64 + 18)
                .unwrap_or(0);
            let tx_est = 180u64 + status_url.len() as u64 + etag_hdr_extra;
            let reserve_rx = self.status_reserve_bytes[idx].clamp(INITIAL_STATUS_RESERVE_BYTES, MAX_STATUS_BODY_BYTES);
            let res_est = tx_est.saturating_add(reserve_rx);

            let status_res = if self.cfg.bandwidth.shared_budget_ledger_path.is_some() {
                match budget::try_reserve_shared(
                    &db.conn,
                    &self.cfg.bandwidth,
                    true,
                    res_est,
                    "/v4/status",
                    ts_ms,
                    budget::DEFAULT_SHARED_RESERVATION_TTL_MS,
                ) {
                    Ok(Some(r)) => {
                        rep.reserved_bytes_total = rep.reserved_bytes_total.saturating_add(r.reserved_bytes);
                        rep.peak_reserved_bytes = rep.peak_reserved_bytes.max(r.reserved_bytes);
                        Some(r)
                    }
                    Ok(None) => {
                        rep.error = Some("budget_hard_limit".into());
                        return StatusFetchOutcome::Failed;
                    }
                    Err(e) => {
                        rep.error = Some(format!("shared_budget_error: {e:#}"));
                        return StatusFetchOutcome::Failed;
                    }
                }
            } else {
                None
            };

            self.pace_shard(ep.shard);
            let req_started = Instant::now();
            let mut req_builder = self
                .client
                .get(&status_url)
                .bearer_auth(token)
                .header("Accept", "application/json")
                .header(ACCEPT_ENCODING, "gzip");
            if let Some(ref etag) = self.status_etag[idx] {
                if self.cached_status_json[idx].is_some() {
                    req_builder = req_builder.header(IF_NONE_MATCH, etag);
                }
            }

            let resp = match req_builder.send() {
                Ok(r) => r,
                Err(e) => {
                    let note = "connect_error;rx_unknown_app_layer";
                    let rec_ok = budget::record_transfer(
                        &db.conn,
                        ts_ms,
                        ep.shard,
                        "/v4/status",
                        tx_est,
                        0,
                        false,
                        None,
                        Some(note),
                    )
                    .is_ok();
                    if let Some(ref sr) = status_res {
                        let _ = budget::reconcile_shared_detailed(
                            sr,
                            tx_est,
                            0,
                            false,
                            tx_est,
                            rec_ok,
                            Some(note),
                            ts_ms.saturating_add(req_started.elapsed().as_millis() as u64),
                        );
                    }
                    rep.bytes_tx += tx_est;
                    rep.failed_bytes_unknown_rx += 1;
                    self.bump_backoff(ep.shard, ts_ms, None);
                    rep.error = Some(format!("status connect: {e}"));
                    return StatusFetchOutcome::Failed;
                }
            };

            let code = resp.status().as_u16();
            let rx_hdr = estimate_header_bytes(resp.headers());
            let retry_after_s = parse_retry_after(resp.headers());
            let resp_etag = resp
                .headers()
                .get(ETAG)
                .and_then(|v| v.to_str().ok())
                .map(str::to_owned);
            let is_gzip = resp
                .headers()
                .get(CONTENT_ENCODING)
                .and_then(|v| v.to_str().ok())
                .is_some_and(|s| s.to_ascii_lowercase().contains("gzip"));

            // Strict non-oversubscription read cap when shared ledger is active:
            // reserve room for the +1 overflow sentinel byte so total rx <= reserve_rx.
            let body_cap = if status_res.is_some() {
                reserve_rx.saturating_sub(rx_hdr).saturating_sub(1)
            } else {
                MAX_STATUS_BODY_BYTES
            };

            let mut wire_body = Vec::new();
            let mut counted = CountingReader::new(resp.take(body_cap.saturating_add(1)));
            let read_res = counted.read_to_end(&mut wire_body);
            let wire_body_bytes = counted.bytes_read();
            let truncated_body = wire_body_bytes > body_cap;
            let read_ok = read_res.is_ok() && !truncated_body;
            let rx_total = rx_hdr.saturating_add(wire_body_bytes);
            rep.bytes_tx += tx_est;
            rep.bytes_rx += rx_total;

            let is_304 = code == 304 && self.cached_status_json[idx].is_some() && read_ok;
            let ok = is_304 || (code == 200 && read_ok);
            let enc_label = if is_gzip { "gzip" } else { "identity" };
            let note = if is_304 {
                format!("basis=app_counted;status=304;hdr_est={rx_hdr};enc={enc_label}")
            } else if truncated_body {
                format!("basis=app_counted;truncated_status_cap;hdr_est={rx_hdr};enc={enc_label}")
            } else if read_res.is_err() {
                format!("basis=app_counted;status_read_error;hdr_est={rx_hdr};enc={enc_label}")
            } else {
                format!("basis=app_counted;hdr_est={rx_hdr};enc={enc_label};body_wire={wire_body_bytes}")
            };
            let rec_ok = budget::record_transfer(
                &db.conn,
                ts_ms,
                ep.shard,
                "/v4/status",
                tx_est,
                rx_total,
                ok,
                Some(code),
                Some(&note),
            )
            .is_ok();
            if let Some(ref sr) = status_res {
                let _ = budget::reconcile_shared_detailed(
                    sr,
                    tx_est,
                    rx_total,
                    ok,
                    tx_est.saturating_add(rx_hdr),
                    rec_ok,
                    Some(&note),
                    ts_ms.saturating_add(req_started.elapsed().as_millis() as u64),
                );
            }

            if use_compact && (code == 400 || code == 404) && !tried_compact_fallback {
                self.status_compact_supported[idx] = false;
                tried_compact_fallback = true;
                continue;
            }
            if truncated_body && self.status_reserve_bytes[idx] < MAX_STATUS_BODY_BYTES && !tried_reserve_bump {
                self.status_reserve_bytes[idx] =
                    (self.status_reserve_bytes[idx].saturating_mul(2)).min(MAX_STATUS_BODY_BYTES);
                tried_reserve_bump = true;
                continue;
            }
            if code == 429 || code == 503 {
                if code == 429 {
                    rep.http_429_count += 1;
                }
                self.bump_backoff(ep.shard, ts_ms, retry_after_s);
                rep.error = Some(format!("HTTP {code}"));
                return StatusFetchOutcome::Failed;
            }
            if !ok {
                if code == 401 || code == 403 {
                    self.next_eligible_ms[idx] = ts_ms + 300_000;
                } else {
                    self.bump_backoff(ep.shard, ts_ms, retry_after_s);
                }
                rep.error = Some(if truncated_body {
                    format!("status exceeded reserve cap ({wire_body_bytes} > {body_cap})")
                } else {
                    format!("status HTTP {code}")
                });
                return StatusFetchOutcome::Failed;
            }

            self.backoff_s[idx] = 0;

            if is_304 {
                rep.status_304_hits += 1;
                if let Some(cached) = self.cached_status_json[idx].clone() {
                    // Track cached fetch age locally to avoid falsely flagging unchanged ETag stale.
                    let age = ts_ms.saturating_sub(self.cached_status_fetched_ms[idx]);
                    if age > 900_000 {
                        self.status_etag[idx] = None;
                        self.cached_status_json[idx] = None;
                    } else {
                        return StatusFetchOutcome::Ready(cached);
                    }
                }
            }

            let decoded = if is_gzip {
                rep.status_gzip_responses += 1;
                let mut out = Vec::new();
                let gz = GzDecoder::new(&wire_body[..]);
                match gz.take(MAX_STATUS_BODY_BYTES + 1).read_to_end(&mut out) {
                    Ok(_) if out.len() as u64 <= MAX_STATUS_BODY_BYTES => out,
                    Ok(_) => {
                        rep.error = Some("status gzip exceeded 2 MiB decoded cap".into());
                        return StatusFetchOutcome::Failed;
                    }
                    Err(e) => {
                        rep.error = Some(format!("status gzip decode: {e}"));
                        return StatusFetchOutcome::Failed;
                    }
                }
            } else {
                wire_body
            };

            let status_json: Value = match serde_json::from_slice(&decoded) {
                Ok(v) => v,
                Err(e) => {
                    rep.error = Some(format!("status JSON: {e}"));
                    return StatusFetchOutcome::Failed;
                }
            };
            if status_json["shard"].as_u64() != Some(ep.shard as u64)
                || status_json["production_routable"].as_bool() != Some(false)
            {
                rep.error = Some("manifest shard/routable invariant failed".into());
                return StatusFetchOutcome::Failed;
            }
            // Learn optional V4.1 compact status capability only when explicitly advertised.
            if !use_compact {
                let cap_flag = status_json["status_compact_supported"].as_bool() == Some(true)
                    || status_json["capabilities"]
                        .as_array()
                        .is_some_and(|a| a.iter().any(|v| v.as_str() == Some("compact_status")));
                if cap_flag {
                    self.status_compact_supported[idx] = true;
                }
            }
            if let Some(etag) = resp_etag {
                self.status_etag[idx] = Some(etag);
                self.cached_status_json[idx] = Some(status_json.clone());
                self.cached_status_fetched_ms[idx] = ts_ms;
            } else {
                self.status_etag[idx] = None;
                self.cached_status_json[idx] = None;
            }
            return StatusFetchOutcome::Ready(status_json);
        }
    }

    fn sync_shard(&mut self, db: &mut PluginDb, ep: &ShardEndpoint, ts_ms: u64) -> ShardSyncReport {
        let mut rep = ShardSyncReport {
            shard: ep.shard,
            ..Default::default()
        };
        if ts_ms < self.next_eligible_ms[ep.shard as usize] {
            rep.error = Some("backoff_active".into());
            return rep;
        }
        let token = match self.cfg.resolve_token(ep) {
            Ok(t) => t,
            Err(e) => {
                rep.error = Some(format!("{e:#}"));
                return rep;
            }
        };

        // 1. Check rolling budget and fetch `/v4/status`.
        let snap_pre = match budget::shared_snapshot(&db.conn, &self.cfg.bandwidth, ts_ms) {
            Ok(s) => s,
            Err(e) => {
                rep.error = Some(format!("{e:#}"));
                return rep;
            }
        };
        if snap_pre.hard_exceeded {
            rep.error = Some("budget_hard_limit".into());
            return rep;
        }

        let status_json = match self.fetch_status(db, ep, &token, ts_ms, &mut rep) {
            StatusFetchOutcome::Ready(v) => v,
            StatusFetchOutcome::Failed => return rep,
        };

        rep.reachable = true;
        rep.boot_id = status_json["boot_id"].as_str().map(str::to_owned);

        // Halted / not-running host: do not issue pulls that can only return empty packs.
        let phase = status_json["phase"].as_str().unwrap_or("");
        let report_age_ms = match (
            status_json["server_ms"].as_u64(),
            status_json["reported_ms"].as_u64(),
        ) {
            (Some(srv), Some(rep_ms)) => Some(srv.saturating_sub(rep_ms)),
            _ => None,
        };
        if phase == "halted" || report_age_ms.is_some_and(|a| a > 900_000) {
            self.next_eligible_ms[ep.shard as usize] = ts_ms + 300_000;
            let halt_reason = status_json["halt_reason"].as_str().unwrap_or("");
            rep.error = Some(format!(
                "host_not_running phase={phase} report_age_ms={}{}",
                report_age_ms
                    .map(|a| a.to_string())
                    .unwrap_or_else(|| "?".into()),
                if halt_reason.is_empty() {
                    String::new()
                } else {
                    format!(" halt_reason={}", &halt_reason[..halt_reason.len().min(160)])
                }
            ));
            return rep;
        }
        if !phase.is_empty() && phase != "running" {
            self.next_eligible_ms[ep.shard as usize] = ts_ms + 60_000;
            rep.error = Some(format!("host_not_running phase={phase}"));
            return rep;
        }

        // Lane horizons (oldest/newest retained segment starts) drive no-empty-pull clamping.
        let mut horizons: HashMap<String, (Option<u64>, Option<u64>)> = HashMap::new();
        if let Some(arr) = status_json["lane_horizons"].as_array() {
            for h in arr {
                if let Some(lane) = h["lane"].as_str() {
                    horizons.insert(
                        lane.to_owned(),
                        (h["oldest_ms"].as_u64(), h["newest_ms"].as_u64()),
                    );
                }
            }
        }

        let allowed_symbols: Option<HashSet<String>> = status_json["assigned_symbols"]
            .as_array()
            .filter(|a| !a.is_empty())
            .map(|a| {
                a.iter()
                    .filter_map(|v| v.as_str().map(str::to_owned))
                    .collect()
            });

        // 2. Build priority pull plan (latest-first!):
        let warm_ms = self.cfg.warm_start_hours.saturating_mul(3_600_000);
        let recent_start = (ts_ms.saturating_sub(warm_ms)) / MINUTE_MS * MINUTE_MS;
        let end_ms = ((ts_ms / MINUTE_MS) + 1) * MINUTE_MS;

        let mut lanes = vec!["benchmark", "flow", "profile"];
        if self.cfg.focus_enabled {
            lanes.push("focus");
        }

        // Priority A: live/recent core (newest_first = true so latest data lands first!).
        for lane in &lanes {
            if ts_ms < self.next_eligible_ms[ep.shard as usize] {
                break;
            }
            let missing = db
                .missing_windows(ep.shard, lane, recent_start, end_ms)
                .unwrap_or_else(|_| vec![(recent_start, end_ms)]);
            let ranges: Vec<PullRange> = missing
                .into_iter()
                .map(|(ms, me)| PullRange {
                    lane: (*lane).into(),
                    start_ms: ms,
                    end_ms: me,
                    boot_id: None,
                    newest_first: true,
                })
                .collect();
            let mut ranges = clamp_ranges_to_horizons(ranges, &horizons);
            ranges.reverse();
            ranges.truncate(8);
            if ranges.is_empty() {
                continue;
            }
            let mut exclude_ids = Vec::new();
            for r in &ranges {
                if let Ok(held) = db.held_segment_ids(ep.shard, &r.lane, r.start_ms, r.end_ms) {
                    exclude_ids.extend(held);
                }
            }
            trim_exclude_ids(&mut exclude_ids);
            let _ = self.execute_pull(
                db,
                ep,
                &token,
                ranges,
                exclude_ids,
                PullTier::Recent,
                true,
                allowed_symbols.as_ref(),
                ts_ms,
                &mut rep,
            );
        }

        // Priority B: older backfill within retention window (only if budget leaves core reserve!).
        let snap_mid = budget::shared_snapshot(&db.conn, &self.cfg.bandwidth, ts_ms).ok();
        if snap_mid.as_ref().is_some_and(|s| {
            budget::max_allowed_payload(s, false, self.cfg.bandwidth.core_reserve_bytes).is_some()
        }) {
            for lane in ["flow", "profile", "benchmark"] {
                if ts_ms < self.next_eligible_ms[ep.shard as usize] {
                    break;
                }
                let hist_start = ts_ms
                    .saturating_sub(self.cfg.retention.age_ms_for_lane(lane).min(7 * DAY_MS))
                    / MINUTE_MS
                    * MINUTE_MS;
                if hist_start >= recent_start {
                    continue;
                }
                let missing = db
                    .missing_windows(ep.shard, lane, hist_start, recent_start)
                    .unwrap_or_default();
                let ranges: Vec<PullRange> = missing
                    .into_iter()
                    .map(|(ms, me)| PullRange {
                        lane: lane.into(),
                        start_ms: ms,
                        end_ms: me,
                        boot_id: None,
                        newest_first: true,
                    })
                    .collect();
                let mut ranges = clamp_ranges_to_horizons(ranges, &horizons);
                ranges.reverse();
                ranges.truncate(8);
                if ranges.is_empty() {
                    continue;
                }
                let mut exclude_ids = Vec::new();
                for r in &ranges {
                    if let Ok(held) = db.held_segment_ids(ep.shard, &r.lane, r.start_ms, r.end_ms) {
                        exclude_ids.extend(held);
                    }
                }
                trim_exclude_ids(&mut exclude_ids);
                let _ = self.execute_pull(
                    db,
                    ep,
                    &token,
                    ranges,
                    exclude_ids,
                    PullTier::Backfill,
                    false,
                    allowed_symbols.as_ref(),
                    ts_ms,
                    &mut rep,
                );
            }
        }
        rep
    }

    #[allow(clippy::too_many_arguments)]
    fn execute_pull(
        &mut self,
        db: &mut PluginDb,
        ep: &ShardEndpoint,
        token: &str,
        initial_ranges: Vec<PullRange>,
        mut exclude_ids: Vec<String>,
        tier: PullTier,
        is_live_core: bool,
        allowed_symbols: Option<&HashSet<String>>,
        ts_ms: u64,
        rep: &mut ShardSyncReport,
    ) -> Result<()> {
        let max_packs = if is_live_core { 8usize } else { 4usize };
        let mut active_ranges = initial_ranges.clone();
        let mut continuation: Option<PullCursorV41> = None;
        let mut seen_cursors: HashSet<(usize, String, Option<u64>, bool)> = HashSet::new();
        let mut pack_cap_override: Option<u64> = None;
        let mut oversized_retry_used = false;
        let mut reconcile_rounds = 0u32;
        let mut accepted_since_reconcile = 0u32;

        let mut pack_idx = 0usize;
        while pack_idx < max_packs {
            pack_idx += 1;
            let snap = budget::shared_snapshot(&db.conn, &self.cfg.bandwidth, ts_ms)?;
            let Some(allowed_bytes) =
                budget::max_allowed_payload(&snap, is_live_core, self.cfg.bandwidth.core_reserve_bytes)
            else {
                for r in &active_ranges {
                    let _ = db.record_gap(
                        ep.shard,
                        &r.lane,
                        r.start_ms,
                        r.end_ms,
                        "budget_deferred",
                        Some("24h_mobile_budget_guard"),
                        ts_ms,
                    );
                    rep.segments_deferred += 1;
                    rep.gaps_recorded += 1;
                }
                return Ok(());
            };
            let adaptive_cap = pack_cap_override
                .take()
                .unwrap_or_else(|| self.adaptive_pack_bytes(ep.shard, &active_ranges));
            let max_payload_bytes = adaptive_cap
                .min(allowed_bytes)
                .min(HARD_PACK_PAYLOAD_BYTES)
                .max(1);
            let frame_allowance = (max_payload_bytes / 4).clamp(16 * 1024, 64 * 1024);

            self.seq += 1;
            trim_exclude_ids(&mut exclude_ids);
            let mut pull_req = PullRequestV41 {
                schema_version: 1,
                shard: ep.shard,
                request_id: format!("p-{ts_ms}-{}", self.seq),
                max_payload_bytes,
                max_segments: SOFT_PACK_MAX_SEGMENTS,
                max_duration_ms: MAX_PACK_DURATION_MS,
                tier,
                include_prior_boots: true,
                ranges: active_ranges.clone(),
                exclude_ids: exclude_ids.clone(),
                continuation: continuation.clone(),
            };
            // Hard guarantee: never send a body the hosted 32 KiB bound will reject.
            let mut req_bytes = serde_json::to_vec(&pull_req)?;
            while req_bytes.len() > MAX_PULL_BODY_BYTES && !pull_req.exclude_ids.is_empty() {
                pull_req.exclude_ids.remove(0);
                req_bytes = serde_json::to_vec(&pull_req)?;
            }
            if req_bytes.len() > MAX_PULL_BODY_BYTES {
                rep.error = Some(format!(
                    "pull request still oversized ({} bytes); not sent",
                    req_bytes.len()
                ));
                return Ok(());
            }
            let url = format!("{}/v4/pull", ep.url.trim_end_matches('/'));
            let tx_total = 220u64 + url.len() as u64 + req_bytes.len() as u64;
            let res_est = tx_total
                .saturating_add(HTTP_HEADER_ALLOWANCE_BYTES)
                .saturating_add(max_payload_bytes)
                .saturating_add(frame_allowance);
            let pull_res = if self.cfg.bandwidth.shared_budget_ledger_path.is_some() {
                match budget::try_reserve_shared(
                    &db.conn,
                    &self.cfg.bandwidth,
                    is_live_core,
                    res_est,
                    "/v4/pull",
                    ts_ms,
                    budget::DEFAULT_SHARED_RESERVATION_TTL_MS,
                )? {
                    Some(r) => {
                        rep.reserved_bytes_total = rep.reserved_bytes_total.saturating_add(r.reserved_bytes);
                        rep.peak_reserved_bytes = rep.peak_reserved_bytes.max(r.reserved_bytes);
                        Some(r)
                    }
                    None => {
                        for r in &active_ranges {
                            let _ = db.record_gap(
                                ep.shard,
                                &r.lane,
                                r.start_ms,
                                r.end_ms,
                                "budget_deferred",
                                Some("shared_24h_mobile_budget_guard"),
                                ts_ms,
                            );
                            rep.segments_deferred += 1;
                            rep.gaps_recorded += 1;
                        }
                        return Ok(());
                    }
                }
            } else {
                None
            };
            rep.bytes_tx += tx_total;

            self.pace_shard(ep.shard);
            let req_started = Instant::now();
            let resp = match self
                .client
                .post(&url)
                .bearer_auth(token)
                .header("Content-Type", "application/json")
                .body(req_bytes)
                .send()
            {
                Ok(r) => r,
                Err(e) => {
                    let note = "pull_connect_error;rx_unknown_app_layer";
                    let rec_ok = budget::record_transfer(
                        &db.conn,
                        ts_ms,
                        ep.shard,
                        "/v4/pull",
                        tx_total,
                        0,
                        false,
                        None,
                        Some(note),
                    )
                    .is_ok();
                    if let Some(ref sr) = pull_res {
                        let _ = budget::reconcile_shared_detailed(
                            sr,
                            tx_total,
                            0,
                            false,
                            tx_total,
                            rec_ok,
                            Some(note),
                            ts_ms.saturating_add(req_started.elapsed().as_millis() as u64),
                        );
                    }
                    rep.failed_bytes_unknown_rx += 1;
                    self.bump_backoff(ep.shard, ts_ms, None);
                    rep.error = Some(format!("pull connect: {e}"));
                    return Err(e.into());
                }
            };
            let code = resp.status().as_u16();
            let rx_hdr = estimate_header_bytes(resp.headers());
            let retry_after_s = parse_retry_after(resp.headers());
            if code != 200 {
                let mut err_body = Vec::new();
                let mut counted_err = CountingReader::new(resp.take(4096));
                let _ = counted_err.read_to_end(&mut err_body);
                let rx_total = rx_hdr.saturating_add(counted_err.bytes_read());
                rep.bytes_rx += rx_total;
                let note = format!("pull_http_error;hdr_est={rx_hdr}");
                let rec_ok = budget::record_transfer(
                    &db.conn,
                    ts_ms,
                    ep.shard,
                    "/v4/pull",
                    tx_total,
                    rx_total,
                    false,
                    Some(code),
                    Some(&note),
                )
                .is_ok();
                if let Some(ref sr) = pull_res {
                    let _ = budget::reconcile_shared_detailed(
                        sr,
                        tx_total,
                        rx_total,
                        false,
                        tx_total.saturating_add(rx_hdr),
                        rec_ok,
                        Some(&note),
                        ts_ms.saturating_add(req_started.elapsed().as_millis() as u64),
                    );
                }
                if code == 429 {
                    rep.http_429_count += 1;
                }
                if code == 401 || code == 403 {
                    self.next_eligible_ms[ep.shard as usize] = ts_ms + 300_000;
                } else {
                    self.bump_backoff(ep.shard, ts_ms, retry_after_s);
                }
                let err_text = String::from_utf8_lossy(&err_body);
                let err_text = err_text.trim();
                rep.error = Some(if err_text.is_empty() {
                    format!("pull HTTP {code}")
                } else {
                    format!("pull HTTP {code}: {}", &err_text[..err_text.len().min(200)])
                });
                return Ok(());
            }

            // Stream OBC4 frames directly with strict non-oversubscription hard-budget cap
            // (reserving 1 byte for the overflow sentinel so total tx+rx <= res_est always).
            let body_read_cap = if pull_res.is_some() {
                res_est
                    .saturating_sub(tx_total)
                    .saturating_sub(rx_hdr)
                    .saturating_sub(1)
            } else {
                allowed_bytes.saturating_add(256 * 1024)
            };
            let max_single_payload = Some(body_read_cap);
            let cap_reader = resp.take(body_read_cap.saturating_add(1));
            let mut buf_reader = std::io::BufReader::with_capacity(64 * 1024, cap_reader);
            let outcome = read_pack_stream_v41(&mut buf_reader, max_single_payload);
            let rx_total = rx_hdr.saturating_add(outcome.wire_bytes);
            rep.bytes_rx += rx_total;
            let stream_ok = outcome.stream_error.is_none() && outcome.summary.is_some();
            let note = match &outcome.stream_error {
                Some(err) => format!("basis=app_counted;hdr_est={rx_hdr};stream_err={err}"),
                None => format!("basis=app_counted;hdr_est={rx_hdr};body_wire={}", outcome.wire_bytes),
            };
            let rec_ok = budget::record_transfer(
                &db.conn,
                ts_ms,
                ep.shard,
                "/v4/pull",
                tx_total,
                rx_total,
                stream_ok,
                Some(200),
                Some(&note),
            )
            .is_ok();
            if let Some(ref sr) = pull_res {
                let _ = budget::reconcile_shared_detailed(
                    sr,
                    tx_total,
                    rx_total,
                    stream_ok,
                    tx_total.saturating_add(rx_hdr),
                    rec_ok,
                    Some(&note),
                    ts_ms.saturating_add(req_started.elapsed().as_millis() as u64),
                );
            }
            if stream_ok && !outcome.segments.is_empty() {
                let lane_name = active_ranges
                    .first()
                    .map(|r| r.lane.as_str())
                    .unwrap_or("flow");
                self.record_pull_size(ep.shard, lane_name, outcome.wire_bytes);
            }

            if let Some(m) = &outcome.manifest {
                if let Err(e) = validate_manifest_frame(m, ep.shard) {
                    rep.error = Some(format!("manifest invalid: {e}"));
                    return Err(e);
                }
                let _ = db.store_manifest(m, &serde_json::to_string(m)?, ts_ms);
            }

            // Commit every completely verified segment individually (partial progress survives!).
            let commit_ts = ts_ms.saturating_add(req_started.elapsed().as_millis() as u64);
            for (hdr_v41, gz) in &outcome.segments {
                let hdr = hdr_v41.to_legacy();
                match db.ingest_segment(&hdr, gz, allowed_symbols, commit_ts) {
                    Ok(IngestOutcome::Accepted { rows }) => {
                        rep.segments_accepted += 1;
                        accepted_since_reconcile += 1;
                        rep.rows_ingested += rows as u64;
                        if exclude_ids.len() < MAX_EXCLUDE_IDS
                            && exclude_serialized_len(&exclude_ids) + hdr.id.len() + 3
                                <= MAX_EXCLUDE_SERIALIZED_BYTES
                        {
                            exclude_ids.push(hdr.id.clone());
                        }
                    }
                    Ok(IngestOutcome::Duplicate) => {
                        rep.segments_duplicate += 1;
                        if exclude_ids.len() < MAX_EXCLUDE_IDS
                            && exclude_serialized_len(&exclude_ids) + hdr.id.len() + 3
                                <= MAX_EXCLUDE_SERIALIZED_BYTES
                        {
                            exclude_ids.push(hdr.id.clone());
                        }
                    }
                    Err(e) => {
                        let _ = db.record_gap(
                            ep.shard,
                            &hdr.lane,
                            hdr.start_ms,
                            hdr.end_ms,
                            "corrupt_rejected",
                            Some(&format!("{e:#}")),
                            commit_ts,
                        );
                        rep.gaps_recorded += 1;
                        rep.error = Some(format!("segment rejected: {e:#}"));
                    }
                }
            }

            for err_frame in &outcome.errors {
                if err_frame.code == "evicted_mid_pack" {
                    rep.segments_evicted += 1;
                    if let (Some(lane), Some(s)) = (&err_frame.lane, err_frame.start_ms) {
                        let _ = db.record_gap(
                            ep.shard,
                            lane,
                            s,
                            s + collector_proto::lane_cadence_ms(lane).unwrap_or(MINUTE_MS),
                            "evicted_mid_pack",
                            Some(&err_frame.message),
                            ts_ms,
                        );
                        rep.gaps_recorded += 1;
                    }
                }
            }

            // If a single legitimate segment exceeded the adaptive reservation cap,
            // retry ONCE with a bumped cap (hard-bounded by allowed_bytes and 16 MiB).
            if let Some(needed) = outcome.oversized_payload_needed {
                let target = needed
                    .saturating_add(32 * 1024)
                    .min(HARD_PACK_PAYLOAD_BYTES);
                if !oversized_retry_used && target <= allowed_bytes {
                    oversized_retry_used = true;
                    pack_cap_override = Some(target);
                    continue;
                }
                for r in &active_ranges {
                    if let Ok(rem) = db.missing_windows(ep.shard, &r.lane, r.start_ms, r.end_ms) {
                        for (ms, me) in rem {
                            let _ = db.record_gap(
                                ep.shard,
                                &r.lane,
                                ms,
                                me,
                                if target > allowed_bytes {
                                    "budget_deferred"
                                } else {
                                    "not_received"
                                },
                                Some("single_segment_exceeds_cap"),
                                ts_ms,
                            );
                            rep.gaps_recorded += 1;
                        }
                    }
                }
                rep.incomplete_ranges += active_ranges.len() as u32;
                rep.truncated_packs += 1;
                rep.error = outcome.stream_error;
                break;
            }

            let mut next_cursor: Option<PullCursorV41> = None;
            let mut needs_reconcile = false;
            if let Some(summary) = &outcome.summary {
                if summary.truncated {
                    rep.truncated_packs += 1;
                }
                for ro in &summary.ranges {
                    let residual = db
                        .missing_windows(ep.shard, &ro.lane, ro.start_ms, ro.end_ms)
                        .unwrap_or_default();
                    let eff_status = effective_range_status(
                        ro,
                        stream_ok,
                        Some(summary),
                        !residual.is_empty(),
                    );
                    if eff_status != RangeStatus::Satisfied {
                        rep.incomplete_ranges += 1;
                    }
                    match eff_status {
                        RangeStatus::Evicted => {
                            for m in &ro.missing_intervals {
                                let _ = db.record_gap(
                                    ep.shard,
                                    &ro.lane,
                                    m.start_ms,
                                    m.end_ms,
                                    "evicted_host",
                                    ro.evicted_reason.as_deref(),
                                    ts_ms,
                                );
                                rep.gaps_recorded += 1;
                            }
                        }
                        RangeStatus::Unavailable => {
                            for m in &ro.missing_intervals {
                                let _ = db.record_gap(
                                    ep.shard,
                                    &ro.lane,
                                    m.start_ms,
                                    m.end_ms,
                                    "server_unavailable",
                                    None,
                                    ts_ms,
                                );
                                rep.gaps_recorded += 1;
                            }
                        }
                        RangeStatus::Deferred => {
                            for m in &ro.missing_intervals {
                                let _ = db.record_gap(
                                    ep.shard,
                                    &ro.lane,
                                    m.start_ms,
                                    m.end_ms,
                                    "budget_deferred",
                                    ro.evicted_reason.as_deref(),
                                    ts_ms,
                                );
                                rep.segments_deferred += 1;
                                rep.gaps_recorded += 1;
                            }
                        }
                        RangeStatus::Partial | RangeStatus::Unknown => {
                            if !ro.missing_intervals.is_empty() {
                                for m in &ro.missing_intervals {
                                    let _ = db.record_gap(
                                        ep.shard,
                                        &ro.lane,
                                        m.start_ms,
                                        m.end_ms,
                                        "not_received",
                                        ro.evicted_reason.as_deref(),
                                        ts_ms,
                                    );
                                    rep.gaps_recorded += 1;
                                }
                            } else {
                                for (ms, me) in &residual {
                                    let _ = db.record_gap(
                                        ep.shard,
                                        &ro.lane,
                                        *ms,
                                        *me,
                                        "not_received",
                                        summary.truncation_reason.as_deref(),
                                        ts_ms,
                                    );
                                    rep.gaps_recorded += 1;
                                }
                            }
                            if ro.sent_segments < ro.matched_segments
                                || (!residual.is_empty() && continuation.is_some())
                            {
                                needs_reconcile = true;
                            }
                        }
                        RangeStatus::Satisfied => {}
                    }
                }
                if summary.truncated {
                    if let Some(ref cur) = summary.continuation {
                        if summary.segments_sent == 0 {
                            // F-04 defense-in-depth: never advance past an unreceived segment.
                            rep.error = Some(format!(
                                "truncated_zero_segments: {}",
                                summary.truncation_reason.as_deref().unwrap_or("unknown")
                            ));
                        } else if !seen_cursors.insert(cur.dedup_key()) {
                            rep.cursor_loops_detected += 1;
                            rep.error = Some("cursor_loop_detected".into());
                            // Halt immediately without looping or retrying the broken cursor this cycle.
                            needs_reconcile = false;
                            next_cursor = None;
                            continuation = None;
                            self.bump_backoff(ep.shard, ts_ms, None);
                        } else {
                            next_cursor = Some(cur.clone());
                            if summary.truncation_reason.as_deref() == Some("pack_bytes") {
                                pack_cap_override = Some(
                                    max_payload_bytes
                                        .saturating_mul(2)
                                        .min(allowed_bytes)
                                        .min(SOFT_PACK_PAYLOAD_BYTES),
                                );
                            }
                        }
                    } else {
                        needs_reconcile = true;
                    }
                }
            } else {
                // Missing terminal SUMMARY frame: commit verified progress above and record
                // explicit `not_received` gaps for all remaining missing sub-intervals!
                rep.truncated_packs += 1;
                rep.incomplete_ranges += active_ranges.len() as u32;
                for r in &active_ranges {
                    if let Ok(rem) = db.missing_windows(ep.shard, &r.lane, r.start_ms, r.end_ms) {
                        for (ms, me) in rem {
                            let _ = db.record_gap(
                                ep.shard,
                                &r.lane,
                                ms,
                                me,
                                "not_received",
                                Some("missing_terminal_summary"),
                                ts_ms,
                            );
                            rep.gaps_recorded += 1;
                        }
                    }
                }
                needs_reconcile = accepted_since_reconcile > 0;
            }

            if let Some(err) = outcome.stream_error {
                rep.error = Some(err);
                if accepted_since_reconcile > 0 && reconcile_rounds < MAX_RECONCILE_ROUNDS {
                    if let Some(rec_ranges) =
                        build_reconcile_ranges(db, ep.shard, &initial_ranges)
                    {
                        reconcile_rounds += 1;
                        accepted_since_reconcile = 0;
                        rep.reconcile_rounds += 1;
                        active_ranges = rec_ranges;
                        continuation = None;
                        seed_exclude_ids(db, ep.shard, &active_ranges, &mut exclude_ids);
                        continue;
                    }
                }
                break;
            }
            if let Some(cur) = next_cursor {
                continuation = Some(cur);
                continue;
            }
            // Bounded cursor-free reconciliation fallback for F-05 old-host mixed-ID skips
            // or non-advancing cursor halts (only when strict forward progress occurred!).
            if (needs_reconcile || continuation.is_some())
                && accepted_since_reconcile > 0
                && reconcile_rounds < MAX_RECONCILE_ROUNDS
            {
                if let Some(rec_ranges) = build_reconcile_ranges(db, ep.shard, &initial_ranges) {
                    reconcile_rounds += 1;
                    accepted_since_reconcile = 0;
                    rep.reconcile_rounds += 1;
                    active_ranges = rec_ranges;
                    continuation = None;
                    seed_exclude_ids(db, ep.shard, &active_ranges, &mut exclude_ids);
                    continue;
                }
            }
            break;
        }
        Ok(())
    }

    fn bump_backoff(&mut self, shard: u8, now_ms: u64, retry_after_s: Option<u64>) {
        let idx = shard as usize;
        let next = if let Some(ra) = retry_after_s {
            ra.clamp(1, 300)
        } else {
            let prev = self.backoff_s[idx];
            if prev == 0 {
                2
            } else {
                (prev * 2).min(120)
            }
        };
        // Deterministic small jitter based on timestamp to avoid synchronized herd spikes.
        let jitter_ms = (now_ms % 500) + 100;
        self.backoff_s[idx] = next;
        self.next_eligible_ms[idx] = now_ms + next * 1_000 + jitter_ms;
    }
}

fn build_reconcile_ranges(
    db: &PluginDb,
    shard: u8,
    original_ranges: &[PullRange],
) -> Option<Vec<PullRange>> {
    let mut out = Vec::new();
    for r in original_ranges {
        let rem = db
            .missing_windows(shard, &r.lane, r.start_ms, r.end_ms)
            .unwrap_or_default();
        for (ms, me) in rem {
            out.push(PullRange {
                lane: r.lane.clone(),
                start_ms: ms,
                end_ms: me,
                boot_id: r.boot_id.clone(),
                newest_first: r.newest_first,
            });
            if out.len() >= 8 {
                return Some(out);
            }
        }
    }
    if out.is_empty() {
        None
    } else {
        Some(out)
    }
}

fn seed_exclude_ids(
    db: &PluginDb,
    shard: u8,
    ranges: &[PullRange],
    exclude_ids: &mut Vec<String>,
) {
    let mut seen: HashSet<String> = exclude_ids.iter().cloned().collect();
    for r in ranges {
        if let Ok(held) = db.held_segment_ids(shard, &r.lane, r.start_ms, r.end_ms) {
            for id in held {
                if seen.insert(id.clone()) {
                    exclude_ids.push(id);
                }
            }
        }
    }
    trim_exclude_ids(exclude_ids);
}

fn validate_manifest_frame(m: &V4ManifestFrame, expected_shard: u8) -> Result<()> {
    ensure!(m.shard == expected_shard, "manifest shard mismatch");
    ensure!(!m.production_routable, "manifest must not be production_routable");
    Ok(())
}

fn estimate_header_bytes(headers: &reqwest::header::HeaderMap) -> u64 {
    let mut n = 32u64; // HTTP status line
    for (k, v) in headers {
        n += k.as_str().len() as u64 + v.as_bytes().len() as u64 + 4;
    }
    n
}

fn parse_retry_after(headers: &reqwest::header::HeaderMap) -> Option<u64> {
    headers
        .get(RETRY_AFTER)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<u64>().ok())
}

#[cfg(test)]
mod sync_backoff_tests {
    use super::*;
    use crate::config::{BandwidthPolicy, PluginConfig, RetentionPolicy, ShardEndpoint};

    #[test]
    fn bounded_backoff_exponential_and_retry_after_clamped() -> Result<()> {
        let cfg = PluginConfig {
            db_path: "unused.sqlite3".into(),
            shards: vec![
                ShardEndpoint { shard: 0, url: "http://127.0.0.1:9000".into(), token_env: "T0".into() },
                ShardEndpoint { shard: 1, url: "http://127.0.0.1:9001".into(), token_env: "T1".into() },
            ],
            poll_interval_s: 60,
            warm_start_hours: 6,
            soft_disk_bytes: 1_000_000,
            hard_disk_bytes: 2_000_000,
            free_space_floor_bytes: 1024,
            wal_checkpoint_bytes: 1_000_000,
            retention: RetentionPolicy::default(),
            bandwidth: BandwidthPolicy { allow_insecure_loopback: true, ..Default::default() },
            focus_enabled: false,
        };
        let mut eng = SyncEngine::new(cfg)?;
        let t0 = 1_798_500_000_000u64;
        eng.bump_backoff(0, t0, None);
        assert_eq!(eng.backoff_s[0], 2);
        assert_eq!(eng.backoff_s[1], 0, "shard 1 backoff must remain independent");
        for _ in 0..10 {
            eng.bump_backoff(0, t0, None);
        }
        assert_eq!(eng.backoff_s[0], 120, "exponential backoff must stay bounded at 120s");
        eng.bump_backoff(1, t0, Some(9_999));
        assert_eq!(eng.backoff_s[1], 300, "Retry-After header must be clamped at 300s");
        assert!(eng.next_eligible_ms[1] >= t0 + 300_100 && eng.next_eligible_ms[1] <= t0 + 300_600);
        Ok(())
    }
}
