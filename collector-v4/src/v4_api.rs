//! V4 streaming delivery endpoints (`GET /v4/status`, `POST /v4/pull`).
//!
//! Uses a bounded O(64 KiB) pull-based `Read` adapter (`Obc4StreamReader`) so:
//! - Original immutable `.jsonl.gz` files are streamed directly without recompression or full-pack buffering.
//! - Mid-pack eviction (`NotFound`) emits an explicit `OBC4` `ERROR` frame + `evicted_before_fetch` counter.
//! - One stream runs per shard on its own worker thread so `/health` and `/status` stay responsive.
//! - Slow clients cannot amplify memory or stall ingestion.

use crate::{
    api::{reply, reply_with_retry},
    journal::CatalogEntry,
    metrics::{cpu_stat, memory_current_bytes, memory_limit_bytes, ApiCounters},
    now,
    tier::CatalogHandle,
    State,
};
use collector_proto::{
    compat::{PullCursorV41, PullRequestV41, V4SegmentHeaderV41, V4SummaryFrameV41},
    framing::{encode_prefix, FrameType},
    parse_segment_id, HostPressureState, PullTier, RangeOutcome, RangeStatus, TimeInterval,
    V4ErrorFrame, V4ManifestFrame, CONTENT_TYPE_OBC4, FRAME_VERSION,
    MAX_SEGMENT_COMPRESSED_BYTES, SCHEMA_MANIFEST_V4,
};
use flate2::{write::GzEncoder, Compression};
use sha2::{Digest, Sha256};
use std::io::Write;
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    fs::{self, File},
    io::{self, Read},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
use tiny_http::{Header, Request, Response, StatusCode};

#[allow(dead_code)]
pub fn build_v4_status(
    state: &State,
    catalog: &CatalogHandle,
    counters: &Arc<ApiCounters>,
) -> Value {
    build_v4_status_inner(state, catalog, counters, false).0
}

fn build_v4_status_inner(
    state: &State,
    catalog: &CatalogHandle,
    counters: &Arc<ApiCounters>,
    compact: bool,
) -> (Value, String) {
    let snap = crate::lock_unpoisoned(&state).clone();
    let cat = crate::lock_unpoisoned(&catalog).clone();

    let mut hasher = Sha256::new();
    hasher.update(serde_json::to_vec(&cat.horizons).unwrap_or_default());
    hasher.update(serde_json::to_vec(&snap["assigned_symbols"]).unwrap_or_default());
    hasher.update(serde_json::to_vec(&snap["quarantine_records"]).unwrap_or_default());
    let digest_hex = format!("{:x}", hasher.finalize());
    let short_digest = &digest_hex[..12];
    let shard = snap["shard"].as_u64().unwrap_or(0);
    let boot_id = snap["boot_id"].as_str().unwrap_or("");
    let phase = snap["phase"].as_str().unwrap_or("unknown");
    let host_state_str = serde_json::to_string(&cat.host_state)
        .unwrap_or_else(|_| "\"normal\"".into())
        .trim_matches('"')
        .to_owned();
    let mode_tag = if compact { "c" } else { "f" };
    let etag = format!(
        "\"s{shard}-{boot_id}-g{}-e{}-{phase}-{host_state_str}-{mode_tag}-{short_digest}\"",
        cat.catalog_generation, cat.metadata_epoch
    );

    let mut body = json!({
        "schema": SCHEMA_MANIFEST_V4,
        "boot_id": snap["boot_id"],
        "phase": snap["phase"],
        "shard": snap["shard"],
        "universe_sha256": snap["universe_sha256"],
        "shard_sha256": snap["shard_sha256"],
        "universe_count": snap["universe_count"],
        "assigned_count": snap["assigned_count"],
        "coverage_limit": snap["coverage_limit"],
        "metadata_epoch": cat.metadata_epoch,
        "catalog_generation": cat.catalog_generation,
        "available_boots": cat.available_boots,
        "lane_horizons": cat.horizons,
        "host_state": cat.host_state,
        "reported_ms": snap["reported_ms"],
        "server_ms": now(),
        "events": snap["events"],
        "quarantined_count": snap["quarantined_count"],
        "active_bins": snap["active_bins"],
        "peak_bins": snap["peak_bins"],
        "latency_p95_upper_ms": snap["latency_p95_upper_ms"],
        "max_seal_duration_us": snap["max_seal_duration_us"],
        "cpu_pct_of_0_1_vcpu": snap["cpu_pct_of_0_1_vcpu"],
        "peak_sample_cpu_pct": snap["peak_sample_cpu_pct"],
        "cgroup_cpu": cpu_stat(),
        "memory_bytes": memory_current_bytes(),
        "memory_limit_bytes": memory_limit_bytes(),
        "journal": snap["journal"],
        "api": counters.snapshot(),
        "qualification_degraded": snap["qualification_degraded"],
        "halt_reason": snap["halt_reason"],
        "restart_count": snap["restart_count"],
        "capabilities": ["compact_status"],
        "status_compact_supported": true,
        "production_routable": false,
    });
    if !compact {
        body["assigned_symbols"] = snap["assigned_symbols"].clone();
        body["quarantine_records"] = snap["quarantine_records"].clone();
    }
    (body, etag)
}

pub fn handle_v4_status(
    req: Request,
    state: &State,
    catalog: &CatalogHandle,
    counters: &Arc<ApiCounters>,
    compact: bool,
) {
    let (body, etag) = build_v4_status_inner(state, catalog, counters, compact);
    let if_none_match = req
        .headers()
        .iter()
        .find(|h| h.field.equiv("If-None-Match"))
        .map(|h| h.value.as_str().trim().to_owned());
    if if_none_match.as_deref() == Some(etag.as_str()) {
        let mut r = Response::empty(StatusCode(304));
        r.add_header(Header::from_bytes("ETag", etag.as_bytes()).unwrap());
        r.add_header(Header::from_bytes("Cache-Control", "no-store").unwrap());
        r.add_header(Header::from_bytes("Vary", "Accept-Encoding").unwrap());
        let _ = req.respond(r);
        return;
    }
    let accepts_gzip = req.headers().iter().any(|h| {
        h.field.equiv("Accept-Encoding")
            && h.value
                .as_str()
                .split(',')
                .any(|tok| tok.trim().split(';').next().unwrap_or("").eq_ignore_ascii_case("gzip"))
    });
    let json_bytes = body.to_string().into_bytes();
    if accepts_gzip {
        let mut enc = GzEncoder::new(Vec::new(), Compression::new(6));
        if enc.write_all(&json_bytes).is_ok() {
            if let Ok(gz) = enc.finish() {
                let mut r = Response::from_data(gz).with_status_code(StatusCode(200));
                r.add_header(Header::from_bytes("Content-Type", "application/json").unwrap());
                r.add_header(Header::from_bytes("Content-Encoding", "gzip").unwrap());
                r.add_header(Header::from_bytes("ETag", etag.as_bytes()).unwrap());
                r.add_header(Header::from_bytes("Cache-Control", "no-store").unwrap());
                r.add_header(Header::from_bytes("Vary", "Accept-Encoding").unwrap());
                let _ = req.respond(r);
                return;
            }
        }
    }
    let mut r = Response::from_data(json_bytes).with_status_code(StatusCode(200));
    r.add_header(Header::from_bytes("Content-Type", "application/json").unwrap());
    r.add_header(Header::from_bytes("ETag", etag.as_bytes()).unwrap());
    r.add_header(Header::from_bytes("Cache-Control", "no-store").unwrap());
    r.add_header(Header::from_bytes("Vary", "Accept-Encoding").unwrap());
    let _ = req.respond(r);
}

pub fn handle_v4_pull(
    mut req: Request,
    state: &State,
    root: PathBuf,
    catalog: CatalogHandle,
    counters: Arc<ApiCounters>,
    stream_active: Arc<AtomicBool>,
) {
    let len = req.body_length().unwrap_or(0);
    if len == 0 || len > 32 * 1024 {
        counters.errors_other.fetch_add(1, Ordering::Relaxed);
        reply(req, 400, json!({"error":"pull_body_bound"}));
        return;
    }
    let body = match crate::api::read_body_bounded(req.as_reader(), 32 * 1024) {
        Ok(b) if b.len() == len => b,
        _ => {
            counters.errors_other.fetch_add(1, Ordering::Relaxed);
            reply(req, 400, json!({"error":"pull_body_read"}));
            return;
        }
    };
    let pull: PullRequestV41 = match serde_json::from_slice(&body) {
        Ok(p) => p,
        Err(e) => {
            counters.errors_other.fetch_add(1, Ordering::Relaxed);
            reply(req, 400, json!({"error": format!("pull_json: {e}")}));
            return;
        }
    };
    if let Err(e) = pull.validate() {
        counters.errors_other.fetch_add(1, Ordering::Relaxed);
        reply(req, 400, json!({"error": format!("pull_invalid: {e}")}));
        return;
    }
    let snap = crate::lock_unpoisoned(&state).clone();
    let shard = snap["shard"].as_u64().unwrap_or(0) as u8;
    if pull.shard != shard {
        counters.errors_other.fetch_add(1, Ordering::Relaxed);
        reply(req, 400, json!({"error": "shard_mismatch"}));
        return;
    }
    if stream_active
        .compare_exchange(false, true, Ordering::Acquire, Ordering::Relaxed)
        .is_err()
    {
        counters.errors_503.fetch_add(1, Ordering::Relaxed);
        reply_with_retry(req, 503, json!({"error":"stream_busy"}), Some(1));
        return;
    }

    let cat = crate::lock_unpoisoned(&catalog).clone();
    let current_boot = snap["boot_id"].as_str().unwrap_or("").to_owned();
    let manifest = V4ManifestFrame {
        schema: SCHEMA_MANIFEST_V4.into(),
        shard,
        boot_id: current_boot.clone(),
        phase: snap["phase"].as_str().unwrap_or("unknown").into(),
        universe_sha256: snap["universe_sha256"].as_str().unwrap_or("").into(),
        shard_sha256: snap["shard_sha256"].as_str().unwrap_or("").into(),
        universe_count: snap["universe_count"].as_u64().unwrap_or(0) as usize,
        assigned_count: snap["assigned_count"].as_u64().unwrap_or(0) as usize,
        metadata_epoch: cat.metadata_epoch,
        catalog_generation: cat.catalog_generation,
        server_ms: now(),
        reported_ms: snap["reported_ms"].as_u64(),
        production_routable: false,
        available_boots: cat.available_boots.clone(),
        lane_horizons: cat.horizons.clone(),
        host_state: cat.host_state,
    };

    let exclude: HashSet<String> = pull.exclude_ids.iter().cloned().collect();
    let mut plan = Vec::new();
    let mut outcomes = Vec::with_capacity(pull.ranges.len());
    let defer_backfill = matches!(
        (pull.tier, cat.host_state),
        (PullTier::Backfill, HostPressureState::Constrained | HostPressureState::Degraded)
    );

    let start_range = pull
        .continuation
        .as_ref()
        .map(|c| c.range_index)
        .unwrap_or(0);
    let cont_after = pull.continuation.as_ref().map(|c| c.after_id.as_str());
    let cont_after_start_ms = pull
        .continuation
        .as_ref()
        .and_then(|c| c.after_start_ms.or_else(|| parse_segment_id(&c.after_id).map(|p| p.start_ms)));

    for (ri, r) in pull.ranges.iter().enumerate() {
        let horizon = cat.horizons.iter().find(|h| h.lane == r.lane);
        let oldest_ms = horizon.and_then(|h| h.oldest_ms);
        let newest_ms = horizon.and_then(|h| h.newest_ms);
        let evicted_through = horizon.and_then(|h| h.oldest_evicted_through_ms);
        let eviction_reason = horizon.and_then(|h| h.eviction_reason.clone());

        if defer_backfill {
            outcomes.push(RangeOutcome {
                lane: r.lane.clone(),
                start_ms: r.start_ms,
                end_ms: r.end_ms,
                status: RangeStatus::Deferred,
                matched_segments: 0,
                sent_segments: 0,
                evicted_before_fetch: 0,
                missing_intervals: vec![TimeInterval {
                    start_ms: r.start_ms,
                    end_ms: r.end_ms,
                }],
                evicted_reason: Some("host_pressure".into()),
                oldest_retained_ms: oldest_ms,
                newest_retained_ms: newest_ms,
            });
            continue;
        }

        let mut matched: Vec<CatalogEntry> = cat
            .lanes
            .get(&r.lane)
            .map(|list| {
                list.iter()
                    .filter(|e| {
                        let boot_ok = match &r.boot_id {
                            Some(b) => &e.boot_id == b,
                            None => pull.include_prior_boots || e.boot_id == current_boot,
                        };
                        boot_ok
                            && e.start_ms >= r.start_ms
                            && e.start_ms < r.end_ms
                            && !exclude.contains(&e.id)
                    })
                    .cloned()
                    .collect()
            })
            .unwrap_or_default();

        if r.newest_first {
            matched.sort_by(|a, b| (b.start_ms, &b.id).cmp(&(a.start_ms, &a.id)));
        } else {
            matched.sort_by(|a, b| (a.start_ms, &a.id).cmp(&(b.start_ms, &b.id)));
        }

        // Compute missing intervals against full matching retained set (before exclude_ids).
        let covered_all: Vec<(u64, u64)> = cat
            .lanes
            .get(&r.lane)
            .map(|list| {
                list.iter()
                    .filter(|e| {
                        let boot_ok = match &r.boot_id {
                            Some(b) => &e.boot_id == b,
                            None => pull.include_prior_boots || e.boot_id == current_boot,
                        };
                        boot_ok && e.start_ms < r.end_ms && e.end_ms > r.start_ms
                    })
                    .map(|e| (e.start_ms.max(r.start_ms), e.end_ms.min(r.end_ms)))
                    .collect()
            })
            .unwrap_or_default();
        let missing = compute_missing_intervals(r.start_ms, r.end_ms, &covered_all);

        let matched_count = matched.len() as u32;
        if ri >= start_range {
            let exact_idx = if ri == start_range {
                cont_after.and_then(|after| matched.iter().position(|e| e.id == after).map(|p| p + 1))
            } else {
                Some(0)
            };
            if let Some(idx) = exact_idx {
                for e in matched.into_iter().skip(idx) {
                    plan.push((ri, r.newest_first, e));
                }
            } else if cont_after.is_some() {
                for e in matched {
                    if let Some(after) = cont_after {
                        let skip = if let Some(ams) = cont_after_start_ms {
                            if r.newest_first {
                                (e.start_ms, e.id.as_str()) >= (ams, after)
                            } else {
                                (e.start_ms, e.id.as_str()) <= (ams, after)
                            }
                        } else if r.newest_first {
                            e.id.as_str() >= after
                        } else {
                            e.id.as_str() <= after
                        };
                        if skip {
                            continue;
                        }
                    }
                    plan.push((ri, r.newest_first, e));
                }
            } else {
                for e in matched {
                    plan.push((ri, r.newest_first, e));
                }
            }
        }

        let status = if !missing.is_empty() {
            if evicted_through.is_some_and(|et| r.start_ms < et) && matched_count == 0 && covered_all.is_empty() {
                RangeStatus::Evicted
            } else if covered_all.is_empty() {
                RangeStatus::Unavailable
            } else {
                RangeStatus::Partial
            }
        } else {
            RangeStatus::Satisfied
        };

        outcomes.push(RangeOutcome {
            lane: r.lane.clone(),
            start_ms: r.start_ms,
            end_ms: r.end_ms,
            status,
            matched_segments: matched_count,
            sent_segments: 0,
            evicted_before_fetch: 0,
            missing_intervals: missing,
            evicted_reason: if matches!(status, RangeStatus::Evicted | RangeStatus::Partial) {
                eviction_reason
            } else {
                None
            },
            oldest_retained_ms: oldest_ms,
            newest_retained_ms: newest_ms,
        });
    }

    let reader = Obc4StreamReader::new(
        root,
        shard,
        pull,
        cat.catalog_generation,
        cat.host_state,
        manifest,
        plan,
        outcomes,
        counters.clone(),
        stream_active.clone(),
    );

    std::thread::spawn(move || {
        let mut resp = Response::new(StatusCode(200), vec![], reader, None, None);
        resp.add_header(Header::from_bytes("Content-Type", CONTENT_TYPE_OBC4).unwrap());
        resp.add_header(Header::from_bytes("X-OBC4-Version", FRAME_VERSION.to_string()).unwrap());
        resp.add_header(Header::from_bytes("Cache-Control", "no-store").unwrap());
        let _ = req.respond(resp);
        stream_active.store(false, Ordering::Release);
    });
}

fn compute_missing_intervals(start: u64, end: u64, covered: &[(u64, u64)]) -> Vec<TimeInterval> {
    if start >= end {
        return Vec::new();
    }
    let mut intervals = covered.to_vec();
    intervals.sort_unstable();
    let mut missing = Vec::new();
    let mut cur = start;
    for (s, e) in intervals {
        if s > cur {
            missing.push(TimeInterval {
                start_ms: cur,
                end_ms: s.min(end),
            });
        }
        cur = cur.max(e);
        if cur >= end {
            break;
        }
    }
    if cur < end {
        missing.push(TimeInterval {
            start_ms: cur,
            end_ms: end,
        });
    }
    missing
}

enum StreamPhase {
    PendingBytes(Vec<u8>, usize),
    StreamingFile {
        file: File,
        remaining: u64,
        range_idx: usize,
    },
    NextItem,
    EmitSummary,
    Done,
}

/// Zero-buffering pull-based reader producing framed `OBC4` bytes using at most a 64 KiB read slice.
struct Obc4StreamReader {
    root: PathBuf,
    shard: u8,
    request_id: String,
    catalog_generation: u64,
    host_state: HostPressureState,
    max_payload_bytes: u64,
    max_segments: u32,
    deadline: Instant,
    grace_deadline: Instant,
    original_continuation: Option<PullCursorV41>,
    plan: Vec<(usize, bool, CatalogEntry)>,
    cursor: usize,
    outcomes: Vec<RangeOutcome>,
    segments_sent: u32,
    last_sent: Option<usize>,
    payload_bytes_sent: u64,
    frame_bytes_sent: u64,
    truncated: bool,
    truncation_reason: Option<String>,
    continuation: Option<PullCursorV41>,
    phase: StreamPhase,
    next_after_bytes: Option<StreamPhase>,
    counters: Arc<ApiCounters>,
    stream_active: Arc<AtomicBool>,
}

impl Obc4StreamReader {
    #[allow(clippy::too_many_arguments)]
    fn new(
        root: PathBuf,
        shard: u8,
        pull: PullRequestV41,
        catalog_generation: u64,
        host_state: HostPressureState,
        manifest: V4ManifestFrame,
        plan: Vec<(usize, bool, CatalogEntry)>,
        outcomes: Vec<RangeOutcome>,
        counters: Arc<ApiCounters>,
        stream_active: Arc<AtomicBool>,
    ) -> Self {
        let mut init = Vec::new();
        if let Ok(hdr) = serde_json::to_vec(&manifest) {
            if let Ok(prefix) = encode_prefix(FrameType::Manifest, hdr.len(), 0) {
                init.extend_from_slice(&prefix);
                init.extend_from_slice(&hdr);
            }
        }
        Self {
            root,
            shard,
            request_id: pull.request_id,
            catalog_generation,
            host_state,
            max_payload_bytes: pull.max_payload_bytes,
            max_segments: pull.max_segments,
            deadline: Instant::now() + Duration::from_millis(pull.max_duration_ms),
            grace_deadline: Instant::now() + Duration::from_millis(pull.max_duration_ms.saturating_add(1_500)),
            original_continuation: pull.continuation,
            plan,
            cursor: 0,
            outcomes,
            segments_sent: 0,
            last_sent: None,
            payload_bytes_sent: 0,
            frame_bytes_sent: 0,
            truncated: false,
            truncation_reason: None,
            continuation: None,
            phase: StreamPhase::PendingBytes(init, 0),
            next_after_bytes: Some(StreamPhase::NextItem),
            counters,
            stream_active,
        }
    }

    /// Continuation points after the last segment actually sent; when
    /// nothing was sent it preserves the caller's continuation verbatim.
    /// Never mint past a consumed-but-unsent (evicted/corrupt) item.
    fn mint_continuation(&mut self) {
        if let Some(idx) = self.last_sent {
            let prev = &self.plan[idx];
            self.continuation = Some(PullCursorV41 {
                catalog_generation: self.catalog_generation,
                range_index: prev.0,
                after_id: prev.2.id.clone(),
                newest_first: prev.1,
                after_start_ms: Some(prev.2.start_ms),
            });
        } else {
            self.continuation = self.original_continuation.clone();
        }
    }

    fn enqueue_error(&mut self, err: V4ErrorFrame) {
        if let Ok(hdr) = serde_json::to_vec(&err) {
            if let Ok(prefix) = encode_prefix(FrameType::Error, hdr.len(), 0) {
                let mut buf = Vec::with_capacity(prefix.len() + hdr.len());
                buf.extend_from_slice(&prefix);
                buf.extend_from_slice(&hdr);
                self.phase = StreamPhase::PendingBytes(buf, 0);
                self.next_after_bytes = Some(StreamPhase::NextItem);
                return;
            }
        }
        self.phase = StreamPhase::NextItem;
    }

    fn advance(&mut self) {
        match std::mem::replace(&mut self.phase, StreamPhase::Done) {
            StreamPhase::NextItem => {
                if self.cursor >= self.plan.len() {
                    self.phase = StreamPhase::EmitSummary;
                    return;
                }
                if Instant::now() >= self.deadline {
                    self.counters.stream_timeouts.fetch_add(1, Ordering::Relaxed);
                    self.truncated = true;
                    self.truncation_reason = Some(if self.segments_sent > 0 {
                        "deadline_grace".into()
                    } else {
                        "deadline".into()
                    });
                    self.mint_continuation();
                    self.phase = StreamPhase::EmitSummary;
                    return;
                }
                if self.segments_sent >= self.max_segments {
                    self.truncated = true;
                    self.truncation_reason = Some("pack_segments".into());
                    self.mint_continuation();
                    self.phase = StreamPhase::EmitSummary;
                    return;
                }
                let (ri, _nf, entry) = self.plan[self.cursor].clone();
                // Allow a single large segment (>soft cap) as the very first item in a pack
                // as long as it fits the 16 MiB hard cap; otherwise defer to next pack.
                if self.segments_sent > 0
                    && self.payload_bytes_sent.saturating_add(entry.bytes) > self.max_payload_bytes
                {
                    self.truncated = true;
                    self.truncation_reason = Some("pack_bytes".into());
                    self.mint_continuation();
                    self.phase = StreamPhase::EmitSummary;
                    return;
                }
                self.cursor += 1;

                let path = self.root.join(&entry.lane).join(Path::new(&entry.id));
                let meta_ok = fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_file());
                let file_res = if meta_ok { File::open(&path) } else { Err(io::Error::from(io::ErrorKind::NotFound)) };
                let file = match file_res {
                    Ok(f) => f,
                    Err(_) => {
                        self.outcomes[ri].evicted_before_fetch += 1;
                        self.outcomes[ri].status = RangeStatus::Partial;
                        self.outcomes[ri].evicted_reason = Some("evicted_mid_pack".into());
                        self.counters.evicted_mid_pack.fetch_add(1, Ordering::Relaxed);
                        self.enqueue_error(V4ErrorFrame {
                            code: "evicted_mid_pack".into(),
                            message: "segment evicted before stream".into(),
                            retryable: false,
                            retry_after_ms: None,
                            segment_id: Some(entry.id),
                            lane: Some(entry.lane),
                            start_ms: Some(entry.start_ms),
                        });
                        return;
                    }
                };
                let Ok(meta) = file.metadata() else {
                    self.outcomes[ri].evicted_before_fetch += 1;
                    self.outcomes[ri].status = RangeStatus::Partial;
                    self.outcomes[ri].evicted_reason = Some("segment_unreadable".into());
                    self.phase = StreamPhase::NextItem;
                    return;
                };
                let len = meta.len();
                if len == 0 || len > MAX_SEGMENT_COMPRESSED_BYTES || len != entry.bytes {
                    self.outcomes[ri].evicted_before_fetch += 1;
                    self.outcomes[ri].status = RangeStatus::Partial;
                    self.outcomes[ri].evicted_reason = Some("corrupt_segment".into());
                    self.enqueue_error(V4ErrorFrame {
                        code: "corrupt_segment".into(),
                        message: "segment size mismatch".into(),
                        retryable: false,
                        retry_after_ms: None,
                        segment_id: Some(entry.id),
                        lane: Some(entry.lane),
                        start_ms: Some(entry.start_ms),
                    });
                    return;
                }
                let header = V4SegmentHeaderV41 {
                    id: entry.id,
                    shard: self.shard,
                    boot_id: entry.boot_id,
                    lane: entry.lane,
                    start_ms: entry.start_ms,
                    end_ms: entry.end_ms,
                    interval_ms: entry.end_ms - entry.start_ms,
                    symbol_partition: entry.part,
                    part: entry.part,
                    expected_parts: entry.expected_parts.max(entry.part + 1),
                    revision: entry.revision,
                    seq: entry.seq,
                    schema_version: if entry.is_v4_name { 2 } else { 1 },
                    metadata_epoch: entry.metadata_epoch,
                    compression: "gzip".into(),
                    compressed_bytes: len,
                    sha256: entry.sha256,
                    row_count: entry.row_count,
                    seal_ms: entry.seal_ms,
                    publish_ms: now(),
                    quality: entry.quality,
                    has_off_tick_prices: entry.has_off_tick_prices,
                    supersedes_sha256: entry.supersedes_sha256,
                    bin_step_ticks: entry.bin_step_ticks,
                };
                let hdr_bytes = serde_json::to_vec(&header).unwrap_or_default();
                let Ok(prefix) = encode_prefix(FrameType::Segment, hdr_bytes.len(), len) else {
                    self.phase = StreamPhase::NextItem;
                    return;
                };
                let mut buf = Vec::with_capacity(prefix.len() + hdr_bytes.len());
                buf.extend_from_slice(&prefix);
                buf.extend_from_slice(&hdr_bytes);
                self.segments_sent += 1;
                self.last_sent = Some(self.cursor - 1);
                self.payload_bytes_sent += len;
                self.outcomes[ri].sent_segments += 1;
                self.counters.segments_served.fetch_add(1, Ordering::Relaxed);
                self.counters.payload_bytes_sent.fetch_add(len, Ordering::Relaxed);
                self.phase = StreamPhase::PendingBytes(buf, 0);
                self.next_after_bytes = Some(StreamPhase::StreamingFile {
                    file,
                    remaining: len,
                    range_idx: ri,
                });
            }
            StreamPhase::EmitSummary => {
                // SUMMARY status must reflect what actually shipped: any
                // range still marked Satisfied with unsent or
                // evicted-before-fetch segments is Partial. Old plugins
                // trust this field directly, so a plan-time Satisfied
                // must never reach the wire unchanged after a short pack.
                let plan_ranges: HashSet<usize> = self.plan.iter().map(|p| p.0).collect();
                for (idx, outcome) in self.outcomes.iter_mut().enumerate() {
                    if outcome.status == RangeStatus::Satisfied
                        && plan_ranges.contains(&idx)
                        && (outcome.sent_segments < outcome.matched_segments
                            || outcome.evicted_before_fetch > 0)
                    {
                        outcome.status = RangeStatus::Partial;
                        if outcome.evicted_reason.is_none() {
                            outcome.evicted_reason = Some("segment_not_sent".into());
                        }
                    }
                }
                let summary = V4SummaryFrameV41 {
                    request_id: self.request_id.clone(),
                    shard: self.shard,
                    catalog_generation: self.catalog_generation,
                    segments_sent: self.segments_sent,
                    payload_bytes_sent: self.payload_bytes_sent,
                    frame_bytes_sent: self.frame_bytes_sent,
                    truncated: self.truncated,
                    truncation_reason: self.truncation_reason.clone(),
                    continuation: self.continuation.clone(),
                    ranges: self.outcomes.clone(),
                    server_ms: now(),
                    host_state: self.host_state,
                    retry_after_ms: if matches!(
                        self.host_state,
                        HostPressureState::Constrained | HostPressureState::Degraded
                    ) {
                        Some(5_000)
                    } else {
                        None
                    },
                };
                let mut buf = Vec::new();
                if let Ok(hdr) = serde_json::to_vec(&summary) {
                    if let Ok(prefix) = encode_prefix(FrameType::Summary, hdr.len(), 0) {
                        buf.extend_from_slice(&prefix);
                        buf.extend_from_slice(&hdr);
                    }
                }
                self.phase = StreamPhase::PendingBytes(buf, 0);
                self.next_after_bytes = Some(StreamPhase::Done);
            }
            other => self.phase = other,
        }
    }
}

impl Read for Obc4StreamReader {
    fn read(&mut self, dst: &mut [u8]) -> io::Result<usize> {
        loop {
            match &mut self.phase {
                StreamPhase::PendingBytes(buf, pos) => {
                    let avail = buf.len() - *pos;
                    if avail > 0 {
                        let n = dst.len().min(avail);
                        dst[..n].copy_from_slice(&buf[*pos..*pos + n]);
                        *pos += n;
                        self.frame_bytes_sent += n as u64;
                        self.counters.frame_bytes_sent.fetch_add(n as u64, Ordering::Relaxed);
                        return Ok(n);
                    }
                    self.phase = self.next_after_bytes.take().unwrap_or(StreamPhase::Done);
                }
                StreamPhase::StreamingFile {
                    file,
                    remaining,
                    range_idx,
                } => {
                    if *remaining == 0 {
                        self.phase = StreamPhase::NextItem;
                        continue;
                    }
                    if Instant::now() >= self.grace_deadline {
                        self.counters.stream_timeouts.fetch_add(1, Ordering::Relaxed);
                        return Err(io::Error::new(io::ErrorKind::TimedOut, "pack grace deadline exceeded"));
                    }
                    let max_read = dst.len().min(64 * 1024).min(*remaining as usize);
                    let n = file.read(&mut dst[..max_read])?;
                    if n == 0 {
                        self.outcomes[*range_idx].evicted_before_fetch += 1;
                        return Err(io::Error::new(
                            io::ErrorKind::UnexpectedEof,
                            "segment truncated during read",
                        ));
                    }
                    *remaining -= n as u64;
                    self.frame_bytes_sent += n as u64;
                    self.counters.frame_bytes_sent.fetch_add(n as u64, Ordering::Relaxed);
                    return Ok(n);
                }
                StreamPhase::NextItem | StreamPhase::EmitSummary => self.advance(),
                StreamPhase::Done => return Ok(0),
            }
        }
    }
}

impl Drop for Obc4StreamReader {
    fn drop(&mut self) {
        self.stream_active.store(false, Ordering::Release);
    }
}
