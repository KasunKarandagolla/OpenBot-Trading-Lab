use anyhow::Result;
use collector_plugin::{
    budget,
    config::{BandwidthPolicy, PluginConfig, RetentionPolicy, ShardEndpoint},
    consumer,
    db::{IngestOutcome, PluginDb},
    sync::SyncEngine,
};
use collector_proto::{
    compat::{effective_range_status, read_pack_stream_v41, PullCursorV41, V4SummaryFrameV41},
    format_v3_segment_id, format_v4_segment_id,
    framing::{read_pack_stream, write_manifest_frame, write_segment_frame, write_summary_frame},
    sha256_hex, HostPressureState, QualityStatus, RangeOutcome, RangeStatus, TimeInterval,
    V4ManifestFrame, V4SegmentHeader, V4SummaryFrame, WireRecord, WireRow, DAY_MS, MINUTE_MS,
    SCHEMA_MANIFEST_V4,
};
use flate2::{write::GzEncoder, Compression};
use rusqlite::params;
use serde_json::{json, Value};
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

const BOOT_A: &str = "0000000001a2a128dcf600000374dd66";
const BOOT_B: &str = "0000000001a2a125111500000347c79b";

fn temp_dir(tag: &str) -> std::path::PathBuf {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let d = std::env::temp_dir().join(format!("jackal-wp-{tag}-{}-{nonce}", std::process::id()));
    std::fs::create_dir_all(&d).unwrap();
    d
}

#[allow(clippy::too_many_arguments)]
fn make_seg(
    shard: u8,
    boot: &str,
    lane: &str,
    start_ms: u64,
    minutes: u16,
    part: u16,
    expected_parts: u16,
    revision: u16,
    quality: QualityStatus,
    symbol: &str,
    buy: u128,
    v3_name: bool,
    extra_pad: usize,
) -> Result<(V4SegmentHeader, Vec<u8>)> {
    let interval_ms = u64::from(minutes) * MINUTE_MS;
    let rec = WireRecord {
        interval_ms,
        observed_minutes: if quality == QualityStatus::Partial {
            u32::from(minutes).saturating_sub(1).max(1)
        } else {
            u32::from(minutes)
        },
        profile_available: false,
        row: WireRow {
            symbol: symbol.into(),
            minute_ms: start_ms,
            price_scale: 2,
            qty_scale: 3,
            tick_units: 10,
            open: 10000,
            high: 10100,
            low: 9900,
            close: 10050,
            open_ms: start_ms,
            close_ms: start_ms + interval_ms - 1,
            buy,
            sell: 100,
            quote: (buy + 100) * 10000,
            count: 5,
            first_id: 1,
            last_id: 5,
            quality: quality.as_str().into(),
            levels: Vec::new(),
            order_tick_units: Some(10),
            off_order_tick_count: 0,
            metadata_epoch: 1,
            first_recv_ms: Some(start_ms + 50),
            last_recv_ms: Some(start_ms + interval_ms - 50),
            verified_zero_activity: false,
        },
        part,
        expected_parts,
        revision,
        seal_ms: Some(start_ms + interval_ms + 50),
    };
    let mut enc = GzEncoder::new(Vec::new(), Compression::fast());
    writeln!(enc, "{}", serde_json::to_string(&rec)?)?;
    if extra_pad > 0 {
        // Compress low-redundancy deterministic bytes via separate trailing gzip member? No — keep valid single jsonl by using symbol-free field? Skip: repeat whitespace before \n!
        let _ = extra_pad;
    }
    let gz = enc.finish()?;
    let sha = sha256_hex(&gz);
    let end_ms = start_ms + interval_ms;
    let id = if v3_name {
        format_v3_segment_id(start_ms, boot, 1 + u64::from(revision), &sha)
    } else {
        format_v4_segment_id(start_ms, end_ms, boot, part, revision, 1 + u64::from(part), &sha)
    };
    let hdr = V4SegmentHeader {
        id,
        shard,
        boot_id: boot.into(),
        lane: lane.into(),
        start_ms,
        end_ms,
        interval_ms,
        symbol_partition: part,
        part,
        expected_parts,
        revision,
        seq: 1 + u64::from(part),
        schema_version: if v3_name { 1 } else { 2 },
        metadata_epoch: 1,
        compression: "gzip".into(),
        compressed_bytes: gz.len() as u64,
        sha256: sha,
        row_count: 1,
        seal_ms: end_ms + 50,
        publish_ms: end_ms + 100,
        quality,
        has_off_tick_prices: false,
        supersedes_sha256: None,
    };
    Ok((hdr, gz))
}

fn make_manifest(shard: u8, boot: &str, now_ms: u64) -> V4ManifestFrame {
    V4ManifestFrame {
        schema: SCHEMA_MANIFEST_V4.into(),
        shard,
        boot_id: boot.into(),
        phase: "running".into(),
        universe_sha256: "a".repeat(64),
        shard_sha256: "b".repeat(64),
        universe_count: 2,
        assigned_count: 1,
        metadata_epoch: 1,
        catalog_generation: 1,
        server_ms: now_ms,
        reported_ms: Some(now_ms),
        production_routable: false,
        available_boots: vec![boot.into()],
        lane_horizons: vec![],
        host_state: HostPressureState::Normal,
    }
}

struct MockReq {
    request_line: String,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
}

fn read_http_req(s: &mut TcpStream) -> Option<MockReq> {
    s.set_read_timeout(Some(Duration::from_secs(5))).ok()?;
    let mut r = BufReader::new(s.try_clone().ok()?);
    let mut request_line = String::new();
    if r.read_line(&mut request_line).ok()? == 0 {
        return None;
    }
    let mut headers = Vec::new();
    let mut cl = 0usize;
    loop {
        let mut hl = String::new();
        if r.read_line(&mut hl).ok()? == 0 || hl == "\r\n" || hl == "\n" {
            break;
        }
        if let Some((k, v)) = hl.split_once(':') {
            let kl = k.trim().to_ascii_lowercase();
            let vt = v.trim().to_owned();
            if kl == "content-length" {
                cl = vt.parse().unwrap_or(0);
            }
            headers.push((kl, vt));
        }
    }
    let mut body = vec![0u8; cl];
    if cl > 0 {
        r.read_exact(&mut body).ok()?;
    }
    Some(MockReq {
        request_line: request_line.trim().to_owned(),
        headers,
        body,
    })
}

fn hdr_val<'a>(req: &'a MockReq, name: &str) -> Option<&'a str> {
    let lower = name.to_ascii_lowercase();
    req.headers
        .iter()
        .find(|(k, _)| k == &lower)
        .map(|(_, v)| v.as_str())
}

fn spawn_mock<F>(handler: F) -> (std::net::SocketAddr, Arc<AtomicBool>, std::thread::JoinHandle<()>)
where
    F: Fn(&MockReq, &mut TcpStream) + Send + 'static,
{
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let addr = listener.local_addr().unwrap();
    let stop = Arc::new(AtomicBool::new(false));
    let stop_c = stop.clone();
    let h = std::thread::spawn(move || {
        while !stop_c.load(Ordering::Relaxed) {
            match listener.accept() {
                Ok((mut s, _)) => {
                    s.set_nonblocking(false).unwrap();
                    if let Some(req) = read_http_req(&mut s) {
                        handler(&req, &mut s);
                    }
                }
                Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(_) => break,
            }
        }
    });
    (addr, stop, h)
}

fn make_cfg(
    db_path: &std::path::Path,
    shared_path: Option<&std::path::Path>,
    url0: String,
    url1: String,
) -> PluginConfig {
    std::env::set_var("JACKAL_TEST_TOK", "t".repeat(40));
    PluginConfig {
        db_path: db_path.to_string_lossy().into_owned(),
        shards: vec![
            ShardEndpoint {
                shard: 0,
                url: url0,
                token_env: "JACKAL_TEST_TOK".into(),
            },
            ShardEndpoint {
                shard: 1,
                url: url1,
                token_env: "JACKAL_TEST_TOK".into(),
            },
        ],
        poll_interval_s: 60,
        warm_start_hours: 1,
        soft_disk_bytes: 1_000_000_000,
        hard_disk_bytes: 2_000_000_000,
        free_space_floor_bytes: 1,
        wal_checkpoint_bytes: 64 * 1024 * 1024,
        retention: RetentionPolicy::default(),
        bandwidth: BandwidthPolicy {
            allow_insecure_loopback: true,
            shared_budget_ledger_path: shared_path.map(|p| p.to_string_lossy().into_owned()),
            ..Default::default()
        },
        focus_enabled: false,
    }
}

fn write_http_bytes(s: &mut TcpStream, status: &str, extra_headers: &str, body: &[u8]) {
    let hdr = format!(
        "HTTP/1.1 {status}\r\n{extra_headers}Content-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    let _ = s.write_all(hdr.as_bytes());
    let _ = s.write_all(body);
}

#[test]
fn wp1_multipart_missing_windows_coverage_gaps_and_revision_isolation() -> Result<()> {
    let dir = temp_dir("wp1-db");
    let mut db = PluginDb::open_writer(&dir.join("col.sqlite3"))?;
    let start = 20 * DAY_MS;

    // 1. Part 0 of 2 (Partial): window MUST remain missing and coverage MUST be "partial"!
    let (p0, gz0) = make_seg(0, BOOT_A, "flow", start, 5, 0, 2, 0, QualityStatus::Partial, "ETHUSDT", 500, false, 0)?;
    assert_eq!(db.ingest_segment(&p0, &gz0, None, start + 600_000)?, IngestOutcome::Accepted { rows: 1 });
    assert_eq!(
        db.missing_windows(0, "flow", start, start + 5 * MINUTE_MS)?,
        vec![(start, start + 5 * MINUTE_MS)]
    );
    let cov0: String = db.conn.query_row(
        "SELECT status FROM coverage_intervals WHERE shard=0 AND lane='flow' AND start_ms=?1",
        params![start as i64],
        |r| r.get(0),
    )?;
    assert_eq!(cov0, "partial");

    // 2. Part 1 of 2 (ObservedContiguous): now complete parts, BUT coverage MUST remain "partial"
    //    because part 0 is Partial!
    let (p1, gz1) = make_seg(0, BOOT_A, "flow", start, 5, 1, 2, 0, QualityStatus::ObservedContiguous, "AAVEUSDT", 600, false, 0)?;
    assert_eq!(db.ingest_segment(&p1, &gz1, None, start + 600_000)?, IngestOutcome::Accepted { rows: 1 });
    assert!(db.missing_windows(0, "flow", start, start + 5 * MINUTE_MS)?.is_empty());
    let cov1: String = db.conn.query_row(
        "SELECT status FROM coverage_intervals WHERE shard=0 AND lane='flow' AND start_ms=?1",
        params![start as i64],
        |r| r.get(0),
    )?;
    assert_eq!(cov1, "partial");

    // 3. Revision 1 of part 0 (ObservedContiguous) arrives without revising part 1:
    //    per-part latest revision MUST keep part 1 visible AND upgrade coverage to "covered"!
    let (p0r1, gz0r1) = make_seg(0, BOOT_A, "flow", start, 5, 0, 2, 1, QualityStatus::ObservedContiguous, "ETHUSDT", 550, false, 0)?;
    assert_eq!(db.ingest_segment(&p0r1, &gz0r1, None, start + 700_000)?, IngestOutcome::Accepted { rows: 1 });
    assert!(db.missing_windows(0, "flow", start, start + 5 * MINUTE_MS)?.is_empty());
    let cov2: String = db.conn.query_row(
        "SELECT status FROM coverage_intervals WHERE shard=0 AND lane='flow' AND start_ms=?1",
        params![start as i64],
        |r| r.get(0),
    )?;
    assert_eq!(cov2, "covered");

    // 4. Flow gap reconciliation: part 0 of 2 MUST NOT resolve gap; part 1 resolves it!
    //    Safety gaps (evicted_host, corrupt_rejected) MUST NEVER be resolved!
    let f1 = start + 10 * MINUTE_MS;
    let f2 = start + 15 * MINUTE_MS;
    db.record_gap(0, "flow", f1, f2, "not_received", None, f2 + 100)?;
    db.record_gap(0, "flow", f1, f2, "evicted_host", Some("trim"), f2 + 100)?;
    db.record_gap(0, "flow", f1, f2, "corrupt_rejected", Some("bad_sha"), f2 + 100)?;
    let (fp0, fgz0) = make_seg(0, BOOT_A, "flow", f1, 5, 0, 2, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 700, false, 0)?;
    db.ingest_segment(&fp0, &fgz0, None, f2 + 200)?;
    let resolved_mid: i64 = db.conn.query_row(
        "SELECT resolved FROM gaps WHERE shard=0 AND lane='flow' AND start_ms=?1 AND reason='not_received'",
        params![f1 as i64],
        |r| r.get(0),
    )?;
    assert_eq!(resolved_mid, 0, "incomplete multi-part must not resolve flow transport gap");
    let (fp1, fgz1) = make_seg(0, BOOT_A, "flow", f1, 5, 1, 2, 0, QualityStatus::ObservedContiguous, "LINKUSDT", 701, false, 0)?;
    db.ingest_segment(&fp1, &fgz1, None, f2 + 300)?;
    let unresolved_reasons: Vec<String> = db
        .conn
        .prepare("SELECT reason FROM gaps WHERE shard=0 AND lane='flow' AND start_ms=?1 AND resolved=0 ORDER BY reason")?
        .query_map(params![f1 as i64], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    assert_eq!(unresolved_reasons, vec!["corrupt_rejected", "evicted_host"]);

    // 5. Adjacent multi-segment flow gap resolves once BOTH adjacent segments arrive,
    //    and cross-boot overlap records boot_seam without blending!
    let a1 = start + 30 * MINUTE_MS;
    let a2 = start + 35 * MINUTE_MS;
    let a3 = start + 40 * MINUTE_MS;
    db.record_gap(0, "flow", a1, a3, "server_unavailable", None, a3 + 100)?;
    let (fa1, fagz1) = make_seg(0, BOOT_A, "flow", a1, 5, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 800, false, 0)?;
    let (fa2, fagz2) = make_seg(0, BOOT_A, "flow", a2, 5, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 900, false, 0)?;
    db.ingest_segment(&fa1, &fagz1, None, a3 + 200)?;
    assert_eq!(
        db.conn.query_row::<i64, _, _>(
            "SELECT resolved FROM gaps WHERE shard=0 AND lane='flow' AND start_ms=?1 AND end_ms=?2",
            params![a1 as i64, a3 as i64],
            |r| r.get(0),
        )?,
        0
    );
    db.ingest_segment(&fa2, &fagz2, None, a3 + 300)?;
    assert_eq!(
        db.conn.query_row::<i64, _, _>(
            "SELECT resolved FROM gaps WHERE shard=0 AND lane='flow' AND start_ms=?1 AND end_ms=?2",
            params![a1 as i64, a3 as i64],
            |r| r.get(0),
        )?,
        1
    );
    // Cross-boot segment creates boot_seam; duplicate is idempotent.
    let (fa1_b, fagz1_b) = make_seg(0, BOOT_B, "flow", a1, 5, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 810, false, 0)?;
    assert_eq!(db.ingest_segment(&fa1_b, &fagz1_b, None, a3 + 400)?, IngestOutcome::Accepted { rows: 1 });
    assert_eq!(db.ingest_segment(&fa1_b, &fagz1_b, None, a3 + 500)?, IngestOutcome::Duplicate);
    let seams: i64 = db.conn.query_row(
        "SELECT COUNT(*) FROM gaps WHERE reason='boot_seam' AND resolved=0",
        [],
        |r| r.get(0),
    )?;
    assert_eq!(seams, 1);

    drop(db);
    let _ = std::fs::remove_dir_all(&dir);
    Ok(())
}

#[test]
fn wp1_counting_reader_tracks_exact_bytes_on_truncation_corrupt_and_oversized() -> Result<()> {
    let start = 20 * DAY_MS;
    let (seg, gz) = make_seg(0, BOOT_A, "benchmark", start, 1, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 10, false, 0)?;
    let man = make_manifest(0, BOOT_A, start + 60_000);
    let mut pack = Vec::new();
    write_manifest_frame(&mut pack, &man)?;
    write_segment_frame(&mut pack, &seg, &gz)?;

    // Truncated mid-payload
    let trunc_len = pack.len() - 10;
    let leg = read_pack_stream(&mut std::io::Cursor::new(&pack[..trunc_len]));
    assert!(leg.stream_error.is_some());
    assert_eq!(leg.wire_bytes, trunc_len as u64);
    let v41 = read_pack_stream_v41(&mut std::io::Cursor::new(&pack[..trunc_len]), None);
    assert!(v41.stream_error.is_some());
    assert_eq!(v41.wire_bytes, trunc_len as u64);

    // Truncated header (5 bytes after prefix)
    let hdr_trunc = 18 + 5;
    let ht = read_pack_stream_v41(&mut std::io::Cursor::new(&pack[..hdr_trunc]), None);
    assert!(ht.stream_error.is_some());
    assert_eq!(ht.wire_bytes, hdr_trunc as u64);

    // Missing terminal SUMMARY preserves verified segment AND counts all bytes
    let miss_sum = read_pack_stream_v41(&mut std::io::Cursor::new(&pack), None);
    assert_eq!(miss_sum.segments.len(), 1);
    assert!(miss_sum.summary.is_none());
    assert!(miss_sum.stream_error.as_deref().unwrap_or("").contains("SUMMARY"));
    assert_eq!(miss_sum.wire_bytes, pack.len() as u64);

    // Corrupt checksum counts full payload read and preserves zero corrupt segments
    let mut corrupt = pack.clone();
    *corrupt.last_mut().unwrap() ^= 0xff;
    let bad = read_pack_stream_v41(&mut std::io::Cursor::new(&corrupt), None);
    assert!(bad.segments.is_empty());
    assert!(bad.stream_error.as_deref().unwrap_or("").contains("sha256"));
    assert_eq!(bad.wire_bytes, corrupt.len() as u64);

    // Oversized payload cap stops before read_exact and reports exact needed len
    let ov = read_pack_stream_v41(&mut std::io::Cursor::new(&pack), Some(10));
    assert_eq!(ov.oversized_payload_needed, Some(gz.len() as u64));
    assert!(ov.wire_bytes < pack.len() as u64);

    // effective_range_status refuses Satisfied without proof
    let fake_sum = V4SummaryFrameV41 {
        request_id: "r".into(),
        shard: 0,
        catalog_generation: 1,
        segments_sent: 1,
        payload_bytes_sent: 10,
        frame_bytes_sent: 20,
        truncated: false,
        truncation_reason: None,
        continuation: None,
        ranges: vec![RangeOutcome {
            lane: "flow".into(),
            start_ms: start,
            end_ms: start + 5 * MINUTE_MS,
            status: RangeStatus::Satisfied,
            matched_segments: 2,
            sent_segments: 1,
            evicted_before_fetch: 0,
            missing_intervals: vec![],
            evicted_reason: None,
            oldest_retained_ms: Some(start),
            newest_retained_ms: Some(start),
        }],
        server_ms: start + 1000,
        host_state: HostPressureState::Normal,
        retry_after_ms: None,
    };
    assert_eq!(effective_range_status(&fake_sum.ranges[0], true, Some(&fake_sum), false), RangeStatus::Partial);
    assert_eq!(effective_range_status(&fake_sum.ranges[0], false, None, false), RangeStatus::Partial);
    Ok(())
}

#[test]
fn wp1_mock_http_f04_f05_f23_cursor_loop_and_pacing() -> Result<()> {
    let dir = temp_dir("wp1-http");
    let db_path = dir.join("col.sqlite3");
    let shared_path = dir.join("shared.sqlite3");
    let start = 20 * DAY_MS;
    let p_end = start + 15 * MINUTE_MS;
    let m_end = p_end + MINUTE_MS;

    // F-05 mixed prefix segments: seg-* at start, minute-* at start+15m
    let (seg_p, gz_p) = make_seg(0, BOOT_A, "profile", start, 15, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 1000, false, 0)?;
    let (seg_m, gz_m) = make_seg(0, BOOT_A, "profile", p_end, 1, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 1100, true, 0)?;
    let man = make_manifest(0, BOOT_A, m_end + 1000);

    let status_json = json!({
        "schema": SCHEMA_MANIFEST_V4,
        "boot_id": BOOT_A,
        "phase": "running",
        "shard": 0,
        "production_routable": false,
        "server_ms": m_end + 1000,
        "reported_ms": m_end + 900,
        "assigned_symbols": ["ETHUSDT"],
        "lane_horizons": [
            {"lane": "profile", "oldest_ms": start, "newest_ms": p_end},
            {"lane": "benchmark", "oldest_ms": null, "newest_ms": null},
            {"lane": "flow", "oldest_ms": null, "newest_ms": null}
        ]
    })
    .to_string();

    let call_log = Arc::new(Mutex::new(Vec::<String>::new()));
    let last_t = Arc::new(Mutex::new(Option::<Instant>::None));
    let min_gap_ms = Arc::new(Mutex::new(u128::MAX));
    let call_log_c = call_log.clone();
    let last_t_c = last_t.clone();
    let min_gap_c = min_gap_ms.clone();
    let seg_p_c = (seg_p.clone(), gz_p.clone());
    let seg_m_c = (seg_m.clone(), gz_m.clone());
    let man_c = man.clone();

    let (addr, stop, h) = spawn_mock(move |req, s| {
        {
            let mut lt = last_t_c.lock().unwrap();
            if let Some(prev) = *lt {
                let d = prev.elapsed().as_millis();
                let mut mg = min_gap_c.lock().unwrap();
                *mg = (*mg).min(d);
            }
            *lt = Some(Instant::now());
        }
        call_log_c.lock().unwrap().push(req.request_line.clone());
        if req.request_line.starts_with("GET /v4/status ") {
            // Assert client never blindly sends ?compact=1 to old host!
            assert!(!req.request_line.contains("compact="));
            write_http_bytes(s, "200 OK", "Content-Type: application/json\r\n", status_json.as_bytes());
            return;
        }
        if req.request_line.starts_with("POST /v4/pull ") {
            let body: Value = serde_json::from_slice(&req.body).unwrap();
            let has_cont = !body["continuation"].is_null();
            let r0_start = body["ranges"][0]["start_ms"].as_u64().unwrap();
            let r0_end = body["ranges"][0]["end_ms"].as_u64().unwrap();
            let mut out = Vec::new();
            write_manifest_frame(&mut out, &man_c).unwrap();
            if !has_cont && r0_start == start && r0_end >= m_end {
                // Page 1: send seg-* and legacy cursor WITHOUT after_start_ms (F-05 old host).
                write_segment_frame(&mut out, &seg_p_c.0, &seg_p_c.1).unwrap();
                let sum = V4SummaryFrame {
                    request_id: body["request_id"].as_str().unwrap().into(),
                    shard: 0,
                    catalog_generation: 1,
                    segments_sent: 1,
                    payload_bytes_sent: seg_p_c.1.len() as u64,
                    frame_bytes_sent: 0,
                    truncated: true,
                    truncation_reason: Some("pack_segments".into()),
                    continuation: Some(collector_proto::PullCursor {
                        catalog_generation: 1,
                        range_index: 0,
                        after_id: seg_p_c.0.id.clone(),
                        newest_first: false,
                    }),
                    ranges: vec![RangeOutcome {
                        lane: "profile".into(),
                        start_ms: start,
                        end_ms: r0_end,
                        status: RangeStatus::Satisfied, // intentional host lie (F-23)!
                        matched_segments: 2,
                        sent_segments: 1,
                        evicted_before_fetch: 0,
                        missing_intervals: vec![],
                        evicted_reason: None,
                        oldest_retained_ms: Some(start),
                        newest_retained_ms: Some(p_end),
                    }],
                    server_ms: m_end + 1000,
                    host_state: HostPressureState::Normal,
                    retry_after_ms: None,
                };
                write_summary_frame(&mut out, &sum).unwrap();
            } else if has_cont {
                // Page 2: exact old-host F-05 lexicographic skip! Returns 0 segments!
                let sum = V4SummaryFrame {
                    request_id: body["request_id"].as_str().unwrap().into(),
                    shard: 0,
                    catalog_generation: 1,
                    segments_sent: 0,
                    payload_bytes_sent: 0,
                    frame_bytes_sent: 0,
                    truncated: false,
                    truncation_reason: None,
                    continuation: None,
                    ranges: vec![RangeOutcome {
                        lane: "profile".into(),
                        start_ms: start,
                        end_ms: r0_end,
                        status: RangeStatus::Satisfied, // host wrongly claims Satisfied!
                        matched_segments: 0,
                        sent_segments: 0,
                        evicted_before_fetch: 0,
                        missing_intervals: vec![],
                        evicted_reason: None,
                        oldest_retained_ms: Some(start),
                        newest_retained_ms: Some(p_end),
                    }],
                    server_ms: m_end + 1000,
                    host_state: HostPressureState::Normal,
                    retry_after_ms: None,
                };
                write_summary_frame(&mut out, &sum).unwrap();
            } else if r0_start == p_end && r0_end >= m_end {
                // Page 3: bounded cursor-free reconciliation recovers minute-* cleanly!
                write_segment_frame(&mut out, &seg_m_c.0, &seg_m_c.1).unwrap();
                let sum = V4SummaryFrame {
                    request_id: body["request_id"].as_str().unwrap().into(),
                    shard: 0,
                    catalog_generation: 1,
                    segments_sent: 1,
                    payload_bytes_sent: seg_m_c.1.len() as u64,
                    frame_bytes_sent: 0,
                    truncated: false,
                    truncation_reason: None,
                    continuation: None,
                    ranges: vec![RangeOutcome {
                        lane: "profile".into(),
                        start_ms: p_end,
                        end_ms: r0_end,
                        status: RangeStatus::Satisfied,
                        matched_segments: 1,
                        sent_segments: 1,
                        evicted_before_fetch: 0,
                        missing_intervals: vec![],
                        evicted_reason: None,
                        oldest_retained_ms: Some(start),
                        newest_retained_ms: Some(p_end),
                    }],
                    server_ms: m_end + 1000,
                    host_state: HostPressureState::Normal,
                    retry_after_ms: None,
                };
                write_summary_frame(&mut out, &sum).unwrap();
            }
            write_http_bytes(s, "200 OK", "Content-Type: application/x-openbot-obc4\r\n", &out);
        }
    });

    // Shard 1: F-04 old-host zero-segment deadline returning after_id = plan[0].id
    let (s1_seg, _) = make_seg(1, BOOT_B, "benchmark", start, 1, 0, 1, 0, QualityStatus::ObservedContiguous, "BTCUSDT", 10, false, 0)?;
    let s1_status = json!({
        "schema": SCHEMA_MANIFEST_V4,
        "boot_id": BOOT_B,
        "phase": "running",
        "shard": 1,
        "production_routable": false,
        "server_ms": m_end + 1000,
        "reported_ms": m_end + 900,
        "assigned_symbols": ["BTCUSDT"],
        "lane_horizons": [
            {"lane": "benchmark", "oldest_ms": start, "newest_ms": start},
            {"lane": "flow", "oldest_ms": null, "newest_ms": null},
            {"lane": "profile", "oldest_ms": null, "newest_ms": null}
        ]
    })
    .to_string();
    let s1_pulls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let s1_pulls_c = s1_pulls.clone();
    let s1_seg_c = s1_seg.clone();
    let (addr1, stop1, h1) = spawn_mock(move |req, s| {
        if req.request_line.starts_with("GET /v4/status ") {
            write_http_bytes(s, "200 OK", "Content-Type: application/json\r\n", s1_status.as_bytes());
        } else {
            s1_pulls_c.fetch_add(1, Ordering::Relaxed);
            let mut out = Vec::new();
            write_manifest_frame(&mut out, &make_manifest(1, BOOT_B, m_end + 1000)).unwrap();
            let sum = V4SummaryFrame {
                request_id: "f04".into(),
                shard: 1,
                catalog_generation: 1,
                segments_sent: 0,
                payload_bytes_sent: 0,
                frame_bytes_sent: 0,
                truncated: true,
                truncation_reason: Some("deadline".into()),
                continuation: Some(collector_proto::PullCursor {
                    catalog_generation: 1,
                    range_index: 0,
                    after_id: s1_seg_c.id.clone(),
                    newest_first: false,
                }),
                ranges: vec![RangeOutcome {
                    lane: "benchmark".into(),
                    start_ms: start,
                    end_ms: start + MINUTE_MS,
                    status: RangeStatus::Satisfied,
                    matched_segments: 1,
                    sent_segments: 0,
                    evicted_before_fetch: 0,
                    missing_intervals: vec![],
                    evicted_reason: None,
                    oldest_retained_ms: Some(start),
                    newest_retained_ms: Some(start),
                }],
                server_ms: m_end + 1000,
                host_state: HostPressureState::Normal,
                retry_after_ms: None,
            };
            write_summary_frame(&mut out, &sum).unwrap();
            write_http_bytes(s, "200 OK", "Content-Type: application/x-openbot-obc4\r\n", &out);
        }
    });

    let mut cfg = make_cfg(
        &db_path,
        Some(&shared_path),
        format!("http://{addr}"),
        format!("http://{addr1}"),
    );
    cfg.warm_start_hours = 1;
    // Set ts_ms = start + 16m so recent_start <= start? warm_start_hours=1 => recent_start = (start+16m-60m) < start!
    let mut db = PluginDb::open_writer(&db_path)?;
    // Pre-fill [recent_start, start) on shard 0 profile with 15m-boundary-aligned segments!
    let ts_ms = m_end;
    let recent_start = (ts_ms.saturating_sub(3_600_000)) / MINUTE_MS * MINUTE_MS;
    let mut filler = recent_start;
    while filler < start {
        let boundary = (filler / (15 * MINUTE_MS) + 1) * (15 * MINUTE_MS);
        let seg_end = boundary.min(start);
        let len_m = ((seg_end - filler) / MINUTE_MS) as u16;
        let (fs, fgz) = make_seg(0, BOOT_A, "profile", filler, len_m, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 1, false, 0)?;
        db.ingest_segment(&fs, &fgz, None, ts_ms)?;
        filler = seg_end;
    }

    let mut eng = SyncEngine::new(cfg.clone())?;
    let rep = eng.run_once(&mut db, ts_ms)?;
    stop.store(true, Ordering::Relaxed);
    stop1.store(true, Ordering::Relaxed);
    h.join().unwrap();
    h1.join().unwrap();

    // Shard 0: F-05 skip recovered via 1 bounded cursor-free reconciliation round!
    assert_eq!(rep.shards[0].segments_accepted, 2, "both seg-* and minute-* must be recovered");
    assert_eq!(rep.shards[0].reconcile_rounds, 1);
    assert!(rep.shards[0].incomplete_ranges >= 1, "F-23 must downgrade premature Satisfied");
    assert_eq!(rep.shards[0].http_429_count, 0);
    assert!(db.missing_windows(0, "profile", start, m_end)?.is_empty());
    assert!(*min_gap_ms.lock().unwrap() >= 200, "inter-request pacer must honor >=200ms host limiter");

    // Shard 1: F-04 zero-segment deadline MUST NOT advance cursor or loop!
    assert_eq!(s1_pulls.load(Ordering::Relaxed), 1, "must stop after 0-segment deadline");
    assert!(rep.shards[1].error.as_deref().unwrap_or("").contains("truncated_zero_segments"));
    assert!(rep.shards[1].incomplete_ranges >= 1);
    let s1_gap: i64 = db.conn.query_row(
        "SELECT COUNT(*) FROM gaps WHERE shard=1 AND lane='benchmark' AND reason='not_received' AND resolved=0",
        [],
        |r| r.get(0),
    )?;
    assert!(s1_gap >= 1);

    // Zero oversubscription!
    let res_sum = budget::reservation_summary(&cfg.bandwidth, ts_ms)?;
    assert_eq!(res_sum.oversubscribed_count, 0);
    assert_eq!(res_sum.active_count, 0);

    // Verify V4.1 cursor echo helper preserves after_start_ms
    let c = PullCursorV41 {
        catalog_generation: 5,
        range_index: 0,
        after_id: seg_p.id,
        newest_first: false,
        after_start_ms: Some(start),
    };
    assert_eq!(serde_json::to_value(&c)?["after_start_ms"].as_u64(), Some(start));

    drop(db);
    let _ = std::fs::remove_dir_all(&dir);
    Ok(())
}

#[test]
fn wp2_status_gzip_etag_304_compact_capability_and_cursor_loop_and_replay() -> Result<()> {
    let dir = temp_dir("wp2-replay");
    let db_path = dir.join("col.sqlite3");
    let shared_path = dir.join("shared.sqlite3");
    let start = 20 * DAY_MS;

    // Build a realistic 10-cycle replay comparing old 2 MiB+64 KiB static reservation vs new adaptive.
    // Explicitly report empty flow/profile horizons in mock status so tests only pull
    // benchmark (just like real hosted shards report all lanes in lane_horizons!).
    let status_plain = json!({
        "schema": SCHEMA_MANIFEST_V4,
        "boot_id": BOOT_A,
        "phase": "running",
        "shard": 0,
        "production_routable": false,
        "server_ms": start + 10 * MINUTE_MS,
        "reported_ms": start + 10 * MINUTE_MS - 100,
        "capabilities": ["compact_status"],
        "status_compact_supported": true,
        "assigned_symbols": vec!["ETHUSDT"; 60],
        "lane_horizons": [
            {"lane": "benchmark", "oldest_ms": start, "newest_ms": start + 9 * MINUTE_MS},
            {"lane": "flow", "oldest_ms": null, "newest_ms": null},
            {"lane": "profile", "oldest_ms": null, "newest_ms": null}
        ]
    })
    .to_string();
    let mut gz_enc = GzEncoder::new(Vec::new(), Compression::default());
    gz_enc.write_all(status_plain.as_bytes())?;
    let status_gz = gz_enc.finish()?;
    assert!(status_gz.len() < status_plain.len());

    let compact_plain = json!({
        "schema": SCHEMA_MANIFEST_V4,
        "boot_id": BOOT_A,
        "phase": "running",
        "shard": 0,
        "production_routable": false,
        "server_ms": start + 10 * MINUTE_MS,
        "reported_ms": start + 10 * MINUTE_MS - 100,
        "lane_horizons": [
            {"lane": "benchmark", "oldest_ms": start, "newest_ms": start + 9 * MINUTE_MS},
            {"lane": "flow", "oldest_ms": null, "newest_ms": null},
            {"lane": "profile", "oldest_ms": null, "newest_ms": null}
        ]
    })
    .to_string();

    let status_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    let saw_compact = Arc::new(AtomicBool::new(false));
    let saw_304 = Arc::new(AtomicBool::new(false));
    let status_calls_c = status_calls.clone();
    let saw_compact_c = saw_compact.clone();
    let saw_304_c = saw_304.clone();
    let status_gz_c = status_gz.clone();
    let compact_c = compact_plain.clone();

    let segs: Vec<(V4SegmentHeader, Vec<u8>)> = (0..10)
        .map(|i| {
            make_seg(0, BOOT_A, "benchmark", start + i * MINUTE_MS, 1, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 100 + u128::from(i), false, 0).unwrap()
        })
        .collect();
    let segs_c = segs.clone();

    let (addr0, stop0, h0) = spawn_mock(move |req, s| {
        if req.request_line.starts_with("GET /v4/status") {
            let n = status_calls_c.fetch_add(1, Ordering::Relaxed);
            let is_compact = req.request_line.contains("compact=1");
            if is_compact {
                saw_compact_c.store(true, Ordering::Relaxed);
            }
            if n == 0 {
                assert!(hdr_val(req, "accept-encoding").is_some_and(|v| v.contains("gzip")));
                write_http_bytes(
                    s,
                    "200 OK",
                    "Content-Type: application/json\r\nContent-Encoding: gzip\r\nETag: \"v1\"\r\n",
                    &status_gz_c,
                );
            } else if n == 1 {
                assert!(is_compact, "must use ?compact=1 after capability advertised");
                assert_eq!(hdr_val(req, "if-none-match"), Some("\"v1\""));
                saw_304_c.store(true, Ordering::Relaxed);
                write_http_bytes(s, "304 Not Modified", "ETag: \"v1\"\r\n", &[]);
            } else {
                write_http_bytes(s, "200 OK", "Content-Type: application/json\r\nETag: \"v2\"\r\n", compact_c.as_bytes());
            }
            return;
        }
        if req.request_line.starts_with("POST /v4/pull ") {
            let body: Value = serde_json::from_slice(&req.body).unwrap();
            let rs = body["ranges"][0]["start_ms"].as_u64().unwrap();
            let re = body["ranges"][0]["end_ms"].as_u64().unwrap();
            let mut out = Vec::new();
            write_manifest_frame(&mut out, &make_manifest(0, BOOT_A, re)).unwrap();
            let mut sent = 0u32;
            let mut pbytes = 0u64;
            for (hdr, gz) in &segs_c {
                if hdr.start_ms >= rs && hdr.start_ms < re {
                    write_segment_frame(&mut out, hdr, gz).unwrap();
                    sent += 1;
                    pbytes += gz.len() as u64;
                }
            }
            let sum = V4SummaryFrame {
                request_id: body["request_id"].as_str().unwrap().into(),
                shard: 0,
                catalog_generation: 1,
                segments_sent: sent,
                payload_bytes_sent: pbytes,
                frame_bytes_sent: 0,
                truncated: false,
                truncation_reason: None,
                continuation: None,
                ranges: vec![RangeOutcome {
                    lane: "benchmark".into(),
                    start_ms: rs,
                    end_ms: re,
                    status: RangeStatus::Satisfied,
                    matched_segments: sent,
                    sent_segments: sent,
                    evicted_before_fetch: 0,
                    missing_intervals: vec![],
                    evicted_reason: None,
                    oldest_retained_ms: Some(start),
                    newest_retained_ms: Some(start + 9 * MINUTE_MS),
                }],
                server_ms: re,
                host_state: HostPressureState::Normal,
                retry_after_ms: None,
            };
            write_summary_frame(&mut out, &sum).unwrap();
            write_http_bytes(s, "200 OK", "Content-Type: application/x-openbot-obc4\r\n", &out);
        }
    });

    // Shard 1: repeating cursor loop defense (must halt immediately, zero endless retries!)
    let (lp_seg, lp_gz) = make_seg(1, BOOT_B, "benchmark", start, 1, 0, 1, 0, QualityStatus::ObservedContiguous, "BTCUSDT", 10, false, 0)?;
    let s1_status = json!({
        "schema": SCHEMA_MANIFEST_V4,
        "boot_id": BOOT_B,
        "phase": "running",
        "shard": 1,
        "production_routable": false,
        "server_ms": start + 10 * MINUTE_MS,
        "reported_ms": start + 10 * MINUTE_MS - 100,
        "assigned_symbols": ["BTCUSDT"],
        "lane_horizons": [
            {"lane": "benchmark", "oldest_ms": start, "newest_ms": start},
            {"lane": "flow", "oldest_ms": null, "newest_ms": null},
            {"lane": "profile", "oldest_ms": null, "newest_ms": null}
        ]
    })
    .to_string();
    let s1_lp_c = (lp_seg.clone(), lp_gz.clone());
    let (addr1, stop1, h1) = spawn_mock(move |req, s| {
        if req.request_line.starts_with("GET /v4/status ") {
            write_http_bytes(s, "200 OK", "Content-Type: application/json\r\n", s1_status.as_bytes());
        } else {
            let mut out = Vec::new();
            write_manifest_frame(&mut out, &make_manifest(1, BOOT_B, start + 10 * MINUTE_MS)).unwrap();
            write_segment_frame(&mut out, &s1_lp_c.0, &s1_lp_c.1).unwrap();
            let sum = V4SummaryFrame {
                request_id: "loop".into(),
                shard: 1,
                catalog_generation: 1,
                segments_sent: 1,
                payload_bytes_sent: s1_lp_c.1.len() as u64,
                frame_bytes_sent: 0,
                truncated: true,
                truncation_reason: Some("pack_segments".into()),
                continuation: Some(collector_proto::PullCursor {
                    catalog_generation: 1,
                    range_index: 0,
                    after_id: s1_lp_c.0.id.clone(), // repeats identical cursor forever!
                    newest_first: false,
                }),
                ranges: vec![RangeOutcome {
                    lane: "benchmark".into(),
                    start_ms: start,
                    end_ms: start + 2 * MINUTE_MS,
                    status: RangeStatus::Partial,
                    matched_segments: 2,
                    sent_segments: 1,
                    evicted_before_fetch: 0,
                    missing_intervals: vec![TimeInterval {
                        start_ms: start + MINUTE_MS,
                        end_ms: start + 2 * MINUTE_MS,
                    }],
                    evicted_reason: None,
                    oldest_retained_ms: Some(start),
                    newest_retained_ms: Some(start),
                }],
                server_ms: start + 10 * MINUTE_MS,
                host_state: HostPressureState::Normal,
                retry_after_ms: None,
            };
            write_summary_frame(&mut out, &sum).unwrap();
            write_http_bytes(s, "200 OK", "Content-Type: application/x-openbot-obc4\r\n", &out);
        }
    });

    let cfg = make_cfg(
        &db_path,
        Some(&shared_path),
        format!("http://{addr0}"),
        format!("http://{addr1}"),
    );
    let mut db = PluginDb::open_writer(&db_path)?;
    let mut eng = SyncEngine::new(cfg.clone())?;

    // Run 3 cycles: cycle 0 gzip+ETag, cycle 1 ?compact=1 + 304, cycle 2 ?compact=1 200.
    let rep0 = eng.run_once(&mut db, start + MINUTE_MS)?;
    let rep1 = eng.run_once(&mut db, start + 2 * MINUTE_MS)?;
    let _rep2 = eng.run_once(&mut db, start + 3 * MINUTE_MS)?;
    stop0.store(true, Ordering::Relaxed);
    stop1.store(true, Ordering::Relaxed);
    h0.join().unwrap();
    h1.join().unwrap();

    assert_eq!(rep0.shards[0].status_gzip_responses, 1);
    assert!(saw_compact.load(Ordering::Relaxed));
    assert!(saw_304.load(Ordering::Relaxed));
    assert_eq!(rep1.shards[0].status_304_hits, 1);
    assert_eq!(rep0.shards[1].cursor_loops_detected, 1, "repeating cursor must be halted immediately");

    // Verify compressed wire bytes (NOT inflated status_plain.len()) were recorded in bandwidth_journal!
    let first_status_rx: i64 = db.conn.query_row(
        "SELECT rx_bytes FROM bandwidth_journal WHERE shard=0 AND endpoint='/v4/status' ORDER BY id LIMIT 1",
        [],
        |r| r.get(0),
    )?;
    assert!(
        (first_status_rx as usize) < status_plain.len(),
        "must account compressed wire bytes ({first_status_rx}) < inflated ({})",
        status_plain.len()
    );

    let res_sum = budget::reservation_summary(&cfg.bandwidth, start + 3 * MINUTE_MS)?;
    let ratio = res_sum.total_reserved_bytes as f64 / res_sum.total_actual_bytes.max(1) as f64;
    println!(
        "WP2_REPLAY_SUMMARY: count={} reserved={} actual={} ratio={:.2}x oversub={} active={}",
        res_sum.count, res_sum.total_reserved_bytes, res_sum.total_actual_bytes, ratio, res_sum.oversubscribed_count, res_sum.active_count
    );
    assert_eq!(res_sum.oversubscribed_count, 0);
    assert_eq!(res_sum.active_count, 0);

    // Check compact reservation on routine benchmark pulls is FAR below old 2.16 MiB static reservation!
    let sconn = rusqlite::Connection::open(&shared_path)?;
    let (n_pull, sum_pull_res, sum_pull_act, max_pull_res): (i64, i64, i64, i64) = sconn.query_row(
        "SELECT COUNT(*), COALESCE(SUM(reserved_bytes),0), COALESCE(SUM(actual_bytes),0), COALESCE(MAX(reserved_bytes),0)
         FROM budget_reservations WHERE endpoint='/v4/pull'",
        [],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
    )?;
    let (n_st, sum_st_res, sum_st_act): (i64, i64, i64) = sconn.query_row(
        "SELECT COUNT(*), COALESCE(SUM(reserved_bytes),0), COALESCE(SUM(actual_bytes),0)
         FROM budget_reservations WHERE endpoint='/v4/status'",
        [],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    let old_pull_res_est = n_pull * (2 * 1024 * 1024 + 64 * 1024 + 600);
    let old_status_res_est = n_st * (64 * 1024 + 220);
    println!(
        "WP2_REPLAY_BREAKDOWN: pulls={n_pull} pull_res={sum_pull_res} (old_est={old_pull_res_est}) pull_act={sum_pull_act} max_pull_res={max_pull_res} | status={n_st} status_res={sum_st_res} (old_est={old_status_res_est}) status_act={sum_st_act} | total_ratio={:.2}x vs_old_ratio={:.2}x",
        res_sum.total_reserved_bytes as f64 / res_sum.total_actual_bytes.max(1) as f64,
        (old_pull_res_est + old_status_res_est) as f64 / res_sum.total_actual_bytes.max(1) as f64,
    );
    assert!(max_pull_res < 128 * 1024, "routine benchmark pull reservation must be << 2 MiB (got {max_pull_res})");

    drop(db);
    let _ = std::fs::remove_dir_all(&dir);
    Ok(())
}

#[test]
fn wp3_wal_checkpoint_telemetry_backoff_backup_and_concurrent_reader() -> Result<()> {
    let dir = temp_dir("wp3-wal");
    let db_path = dir.join("col.sqlite3");
    let backup_path = dir.join("snapshot.sqlite3");
    let start = 20 * DAY_MS;

    let mut db = PluginDb::open_writer(&db_path)?;
    let (seg, gz) = make_seg(0, BOOT_A, "flow", start, 5, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 42, false, 0)?;
    db.ingest_segment(&seg, &gz, None, start + 600_000)?;

    // Concurrent read-only reader pins snapshot!
    let ro = PluginDb::open_readonly(&db_path)?;
    ro.conn.execute_batch("BEGIN DEFERRED; SELECT COUNT(*) FROM flow_rows;")?;
    let (seg2, gz2) = make_seg(0, BOOT_A, "flow", start + 5 * MINUTE_MS, 5, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 43, false, 0)?;
    db.ingest_segment(&seg2, &gz2, None, start + 900_000)?;

    // checkpoint_if_needed must now return Ok(false) when pinned (NOT fake Ok(true)!)
    assert!(!db.checkpoint_if_needed(1)?);

    // checkpoint_with_telemetry surfaces busy=true + consecutive_busy=1 + backoff!
    let t1 = db.checkpoint_with_telemetry(1, true, start + 1_000_000)?;
    assert!(t1.attempted);
    assert!(t1.busy);
    assert_eq!(t1.consecutive_busy, 1);

    // Non-forced call within backoff window must NOT spin!
    let t_back = db.checkpoint_with_telemetry(1, false, start + 1_001_000)?;
    assert!(!t_back.attempted);
    assert_eq!(t_back.mode, "backoff");

    // status_report on a FRESH read-only snapshot exposes wal_checkpoint telemetry from meta!
    // (The pinned `ro` handle intentionally stays isolated on its pre-checkpoint snapshot.)
    let ro_fresh = PluginDb::open_readonly(&db_path)?;
    let st = consumer::status_report(&ro_fresh, &BandwidthPolicy::default(), start + 1_001_000, false)?;
    assert_eq!(st["wal_checkpoint"]["busy"].as_bool(), Some(true));
    assert_eq!(st["wal_checkpoint"]["consecutive_busy"].as_u64(), Some(1));
    drop(ro_fresh);

    // Backup API (`VACUUM INTO`) works cleanly even while reader holds snapshot!
    db.backup_to(&backup_path)?;
    let bak = PluginDb::open_readonly(&backup_path)?;
    assert_eq!(bak.integrity_check()?, "ok");
    let bak_rows: i64 = bak.conn.query_row("SELECT COUNT(*) FROM flow_rows", [], |r| r.get(0))?;
    assert_eq!(bak_rows, 2);
    drop(bak);

    // Release reader -> TRUNCATE succeeds cleanly, consecutive_busy resets to 0, WAL truncated!
    ro.conn.execute_batch("COMMIT;")?;
    drop(ro);
    let t2 = db.checkpoint_with_telemetry(1, true, start + 1_010_000)?;
    assert!(t2.attempted);
    assert!(!t2.busy);
    assert_eq!(t2.consecutive_busy, 0);
    assert_eq!(t2.wal_bytes_after, 0);

    // Clock-jump safety check (backward jump halts age pruning and records meta marker)
    let cfg = make_cfg(&db_path, None, "http://127.0.0.1:9".into(), "http://127.0.0.1:9".into());
    assert_eq!(db.run_retention(&cfg, start + 2_000_000)?, 0);
    assert_eq!(db.run_retention(&cfg, start)?, 0);
    let cj: String = db.conn.query_row("SELECT value FROM meta WHERE key='clock_jump_detected'", [], |r| r.get(0))?;
    assert!(cj.contains("prev="));

    drop(db);
    let _ = std::fs::remove_dir_all(&dir);
    Ok(())
}

#[test]
fn wp1_wp2_missing_summary_compact_404_offline_reconnect_and_c05_reserve() -> Result<()> {
    let dir = temp_dir("wp1-wp2-extra");
    let db_path = dir.join("col.sqlite3");
    let shared_path = dir.join("shared.sqlite3");
    let start = 20 * DAY_MS;

    let (seg1, gz1) = make_seg(0, BOOT_A, "benchmark", start, 1, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 200, false, 0)?;
    let (seg2, gz2) = make_seg(0, BOOT_A, "benchmark", start + MINUTE_MS, 1, 0, 1, 0, QualityStatus::ObservedContiguous, "ETHUSDT", 201, false, 0)?;
    let man = make_manifest(0, BOOT_A, start + 2 * MINUTE_MS);

    let full_status = json!({
        "schema": SCHEMA_MANIFEST_V4,
        "boot_id": BOOT_A,
        "phase": "running",
        "shard": 0,
        "production_routable": false,
        "server_ms": start + 2 * MINUTE_MS,
        "reported_ms": start + 2 * MINUTE_MS - 100,
        "capabilities": ["compact_status"],
        "assigned_symbols": ["ETHUSDT"],
        "lane_horizons": [
            {"lane": "benchmark", "oldest_ms": start, "newest_ms": start + MINUTE_MS},
            {"lane": "flow", "oldest_ms": null, "newest_ms": null},
            {"lane": "profile", "oldest_ms": null, "newest_ms": null}
        ]
    })
    .to_string();

    let s0_status_c = full_status.clone();
    let s0_seg1_c = (seg1.clone(), gz1.clone());
    let s0_seg2_c = (seg2.clone(), gz2.clone());
    let man_c = man.clone();
    let compact_404_seen = Arc::new(AtomicBool::new(false));
    let compact_404_c = compact_404_seen.clone();
    let trunc_sent = Arc::new(AtomicBool::new(false));
    let trunc_sent_c = trunc_sent.clone();
    let (addr0, stop0, h0) = spawn_mock(move |req, s| {
        if req.request_line.starts_with("GET /v4/status?compact=1 ") {
            compact_404_c.store(true, Ordering::Relaxed);
            write_http_bytes(s, "404 Not Found", "Content-Type: application/json\r\n", br#"{"error":"not_found"}"#);
            return;
        }
        if req.request_line.starts_with("GET /v4/status ") {
            write_http_bytes(s, "200 OK", "Content-Type: application/json\r\n", s0_status_c.as_bytes());
            return;
        }
        if req.request_line.starts_with("POST /v4/pull ") {
            let mut out = Vec::new();
            write_manifest_frame(&mut out, &man_c).unwrap();
            if !trunc_sent_c.swap(true, Ordering::Relaxed) {
                // Deliver seg1 completely, then truncate mid-way through seg2 with NO SUMMARY!
                write_segment_frame(&mut out, &s0_seg1_c.0, &s0_seg1_c.1).unwrap();
                let before_s2 = out.len();
                write_segment_frame(&mut out, &s0_seg2_c.0, &s0_seg2_c.1).unwrap();
                let cut = before_s2 + 40;
                out.truncate(cut);
                write_http_bytes(s, "200 OK", "Content-Type: application/x-openbot-obc4\r\n", &out);
            } else {
                write_segment_frame(&mut out, &s0_seg2_c.0, &s0_seg2_c.1).unwrap();
                let sum = V4SummaryFrame {
                    request_id: "r2".into(),
                    shard: 0,
                    catalog_generation: 2,
                    segments_sent: 1,
                    payload_bytes_sent: s0_seg2_c.1.len() as u64,
                    frame_bytes_sent: 0,
                    truncated: false,
                    truncation_reason: None,
                    continuation: None,
                    ranges: vec![RangeOutcome {
                        lane: "benchmark".into(),
                        start_ms: start + MINUTE_MS,
                        end_ms: start + 2 * MINUTE_MS,
                        status: RangeStatus::Satisfied,
                        matched_segments: 1,
                        sent_segments: 1,
                        evicted_before_fetch: 0,
                        missing_intervals: vec![],
                        evicted_reason: None,
                        oldest_retained_ms: Some(start),
                        newest_retained_ms: Some(start + MINUTE_MS),
                    }],
                    server_ms: start + 2 * MINUTE_MS,
                    host_state: HostPressureState::Normal,
                    retry_after_ms: None,
                };
                write_summary_frame(&mut out, &sum).unwrap();
                write_http_bytes(s, "200 OK", "Content-Type: application/x-openbot-obc4\r\n", &out);
            }
        }
    });

    // Dead shard 1 for offline independence test
    let dead = TcpListener::bind("127.0.0.1:0")?;
    let dead_addr = dead.local_addr()?;
    drop(dead);

    let cfg = make_cfg(
        &db_path,
        Some(&shared_path),
        format!("http://{addr0}"),
        format!("http://{dead_addr}"),
    );
    let mut db = PluginDb::open_writer(&db_path)?;
    let mut eng = SyncEngine::new(cfg.clone())?;

    // Cycle 0: shard 1 offline, shard 0 learns compact_status, commits seg1, truncates mid-seg2!
    let rep0 = eng.run_once(&mut db, start + 2 * MINUTE_MS)?;
    assert!(!rep0.shards[1].reachable);
    assert!(rep0.shards[0].reachable);
    assert!(rep0.shards[0].segments_accepted >= 1);
    assert!(rep0.shards[0].truncated_packs >= 1);
    // Both seg1 and seg2 recovered via bounded reconciliation (or seg2 recovered cleanly)!
    assert!(db.missing_windows(0, "benchmark", start, start + 2 * MINUTE_MS)?.is_empty());

    // Cycle 1: client tries ?compact=1, gets 404, clears flag and falls back to plain /v4/status!
    let rep1 = eng.run_once(&mut db, start + 3 * MINUTE_MS)?;
    assert!(compact_404_seen.load(Ordering::Relaxed));
    assert!(rep1.shards[0].reachable);

    // Verify truncated pull bytes exceeded manifest+seg1 (partial seg2 bytes were counted!)
    let trunc_rx: i64 = db.conn.query_row(
        "SELECT rx_bytes FROM bandwidth_journal WHERE shard=0 AND endpoint='/v4/pull' AND succeeded=0 ORDER BY id LIMIT 1",
        [],
        |r| r.get(0),
    )?;
    assert!(trunc_rx > (gz1.len() as i64) + 200, "partial truncated segment bytes must be accounted (got {trunc_rx})");

    // Verify C05 15 MB core reserve protection: seed 121 MB used (120 MB soft exceeded, 14 MB left < 135 MB hard).
    budget::record_transfer(&db.conn, start + 3 * MINUTE_MS, 0, "/v4/pull", 0, 121_000_000, true, Some(200), Some("seed"))?;
    let snap = budget::shared_snapshot(&db.conn, &cfg.bandwidth, start + 3 * MINUTE_MS)?;
    assert!(snap.soft_exceeded && !snap.hard_exceeded);
    assert!(budget::max_allowed_payload(&snap, false, cfg.bandwidth.core_reserve_bytes).is_none(), "normal/backfill must be blocked inside 15 MB core reserve");
    assert!(budget::max_allowed_payload(&snap, true, cfg.bandwidth.core_reserve_bytes).is_some(), "live core must still be allowed inside 15 MB core reserve");

    let res_sum = budget::reservation_summary(&cfg.bandwidth, start + 3 * MINUTE_MS)?;
    assert_eq!(res_sum.oversubscribed_count, 0);

    stop0.store(true, Ordering::Relaxed);
    h0.join().unwrap();
    drop(db);
    let _ = std::fs::remove_dir_all(&dir);
    Ok(())
}
