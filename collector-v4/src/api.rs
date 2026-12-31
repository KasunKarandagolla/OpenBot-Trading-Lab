//! Versioned authenticated API gateway (V3 `/v1/*` backward compatibility + V4 `/v4/*`).
//!
//! Improvements over V3:
//! - O(log N) catalog lookup from shared in-memory `CatalogHandle` (zero `fs::read_dir` storms).
//! - Non-blocking `/health`, `/status`, `/v4/status` even during a slow segment/pack stream.
//! - At most one concurrent streaming transfer per shard (returns 503 + `Retry-After` if busy).
//! - Explicit `Retry-After: 1` header on `429`/`503`.
//! - Prior-boot segment access via `/v4/pull` (and optional `?include_prior_boots=1` on V1).

use crate::{
    metrics::ApiCounters,
    now, safe_equal,
    tier::{CatalogHandle, Focus, LANES},
    v4_api, State,
};
use collector_proto::{parse_segment_id, MAX_SEGMENT_COMPRESSED_BYTES};
use serde_json::{json, Value};
use std::{
    fs::{self, File},
    io::Read,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
use tiny_http::{Header, Request, Response, StatusCode};

pub fn root() -> PathBuf {
    PathBuf::from(std::env::var("DATA_DIR").unwrap_or_else(|_| "/data".into()))
        .join("jackal-market-v3")
}

/// Read a bounded request body under an absolute deadline. Per-read socket
/// timeouts alone let a 1-byte-per-few-seconds trickle hold a worker slot
/// for hours; the deadline is checked between chunks (10 s is far above
/// any legitimate ≤32 KiB loopback/WAN body transfer).
pub(crate) fn read_body_bounded(mut reader: impl Read, max: usize) -> std::io::Result<Vec<u8>> {
    let deadline = Instant::now() + Duration::from_secs(10);
    let mut body = Vec::new();
    let mut buf = [0u8; 8192];
    loop {
        if Instant::now() >= deadline {
            return Err(std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                "request body deadline exceeded",
            ));
        }
        let n = reader.read(&mut buf)?;
        if n == 0 {
            break;
        }
        body.extend_from_slice(&buf[..n]);
        if body.len() > max {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "request body too large",
            ));
        }
    }
    Ok(body)
}

pub fn reply(req: Request, status: u16, value: Value) {
    reply_with_retry(req, status, value, None);
}

pub fn reply_with_retry(req: Request, status: u16, value: Value, retry_after_s: Option<u64>) {
    let mut r = Response::from_string(value.to_string()).with_status_code(StatusCode(status));
    r.add_header(Header::from_bytes("Content-Type", "application/json").unwrap());
    r.add_header(Header::from_bytes("Cache-Control", "no-store").unwrap());
    if let Some(secs) = retry_after_s {
        r.add_header(Header::from_bytes("Retry-After", secs.to_string()).unwrap());
    }
    let _ = req.respond(r);
}

pub fn authorized(req: &Request, token: &str) -> bool {
    !token.is_empty()
        && req.headers().iter().any(|h| {
            h.field.equiv("Authorization")
                && safe_equal(h.value.as_str().as_bytes(), format!("Bearer {token}").as_bytes())
        })
}

#[derive(Clone)]
pub struct Gateway {
    pub root: PathBuf,
    pub token: String,
    pub focus: Focus,
    pub enabled: bool,
    pub catalog: CatalogHandle,
    pub counters: Arc<ApiCounters>,
    pub stream_active: Arc<AtomicBool>,
    last_status: Arc<std::sync::Mutex<Option<Instant>>>,
    last_pull: Arc<std::sync::Mutex<Option<Instant>>>,
    last_other: Arc<std::sync::Mutex<Option<Instant>>>,
}

impl Gateway {
    #[cfg_attr(not(test), allow(dead_code))]
    pub fn new(root: PathBuf, token: String, focus: Focus, enabled: bool) -> Self {
        Self::new_v4(
            root,
            token,
            focus,
            enabled,
            Arc::new(std::sync::Mutex::new(Default::default())),
            ApiCounters::new(),
        )
    }

    pub fn new_v4(
        root: PathBuf,
        token: String,
        focus: Focus,
        enabled: bool,
        catalog: CatalogHandle,
        counters: Arc<ApiCounters>,
    ) -> Self {
        Self {
            root,
            token,
            focus,
            enabled,
            catalog,
            counters,
            stream_active: Arc::new(AtomicBool::new(false)),
            last_status: Arc::new(std::sync::Mutex::new(None)),
            last_pull: Arc::new(std::sync::Mutex::new(None)),
            last_other: Arc::new(std::sync::Mutex::new(None)),
        }
    }

    pub fn handle(&self, mut req: Request, state: &State) {
        self.counters.requests_total.fetch_add(1, Ordering::Relaxed);
        if !self.enabled || !authorized(&req, &self.token) {
            self.counters.errors_other.fetch_add(1, Ordering::Relaxed);
            reply(req, 403, json!({"error":"forbidden"}));
            return;
        }
        let path = req.url().to_owned();
        if path.len() > 512 {
            self.counters.errors_other.fetch_add(1, Ordering::Relaxed);
            reply(req, 400, json!({"error":"path"}));
            return;
        }
        let is_v4_status = (path == "/v4/status" || path == "/v4/status?compact=1")
            && req.method() == &tiny_http::Method::Get;
        let is_v4_pull = path == "/v4/pull" && req.method() == &tiny_http::Method::Post;
        let (bucket, min_gap) = if is_v4_status {
            (&self.last_status, Duration::from_millis(100))
        } else if is_v4_pull {
            (&self.last_pull, Duration::from_millis(150))
        } else {
            (&self.last_other, Duration::from_millis(200))
        };
        {
            let mut guard = crate::lock_unpoisoned(&bucket);
            if guard.is_some_and(|x| x.elapsed() < min_gap) {
                self.counters.errors_429.fetch_add(1, Ordering::Relaxed);
                reply_with_retry(req, 429, json!({"error":"slow_down"}), Some(1));
                return;
            }
            *guard = Some(Instant::now());
        }

        if is_v4_status {
            self.counters.v4_status_requests.fetch_add(1, Ordering::Relaxed);
            let compact = path == "/v4/status?compact=1";
            v4_api::handle_v4_status(req, state, &self.catalog, &self.counters, compact);
            return;
        }

        if is_v4_pull {
            self.counters.v4_pull_requests.fetch_add(1, Ordering::Relaxed);
            v4_api::handle_v4_pull(
                req,
                state,
                self.root.clone(),
                self.catalog.clone(),
                self.counters.clone(),
                self.stream_active.clone(),
            );
            return;
        }

        let snap = crate::lock_unpoisoned(&state).clone();
        let boot = snap["boot_id"].as_str().unwrap_or("");
        if path == "/v1/manifest" && req.method() == &tiny_http::Method::Get {
            reply(
                req,
                200,
                json!({
                    "schema": "jackal-data-v1",
                    "boot_id": boot,
                    "phase": snap["phase"],
                    "shard": snap["shard"],
                    "universe_sha256": snap["universe_sha256"],
                    "shard_sha256": snap["shard_sha256"],
                    "assigned_symbols": snap["assigned_symbols"],
                    "universe_count": snap["universe_count"],
                    "assigned_count": snap["assigned_count"],
                    "coverage_limit": snap["coverage_limit"],
                    "reported_ms": snap["reported_ms"],
                    "journal": snap["journal"],
                    "events": snap["events"],
                    "symbols": snap["symbols"],
                    "qualification_degraded": snap["qualification_degraded"],
                    "production_routable": false,
                    "server_ms": now()
                }),
            );
            return;
        }
        if path == "/v1/focus" && req.method() == &tiny_http::Method::Post {
            let len = req.body_length().unwrap_or(0);
            if len == 0 || len > 4096 {
                reply(req, 400, json!({"error":"body_bound"}));
                return;
            }
            let body = match read_body_bounded(req.as_reader(), 4096) {
                Ok(b) if b.len() == len => b,
                _ => {
                    reply(req, 400, json!({"error":"body"}));
                    return;
                }
            };
            let Ok(v) = serde_json::from_slice::<Value>(&body) else {
                reply(req, 400, json!({"error":"json"}));
                return;
            };
            let Some(ss) = v["symbols"].as_array() else {
                reply(req, 400, json!({"error":"symbols"}));
                return;
            };
            let ttl = v["ttl_s"].as_u64().unwrap_or(0);
            let assigned = snap["assigned_symbols"].as_array();
            if !matches!(snap["phase"].as_str(), Some("running" | "reconnecting"))
                || ss.len() > 8
                || !(60..=7200).contains(&ttl)
                || assigned.is_none_or(|a| ss.iter().any(|s| s.as_str().is_none() || !a.contains(s)))
            {
                reply(req, 400, json!({"error":"focus_scope_or_ttl"}));
                return;
            }
            let start = (now() / 60_000 + 1) * 60_000;
            let expires = start + ttl * 1000;
            let mut f = crate::lock_unpoisoned(&self.focus);
            f.clear();
            for s in ss {
                f.insert(s.as_str().unwrap().to_owned(), (start, expires));
            }
            let selected = f.clone();
            drop(f);
            reply(
                req,
                200,
                json!({"focus":selected,"prospective_only":true,"effective_from_ms":start,"production_routable":false}),
            );
            return;
        }
        if req.method() != &tiny_http::Method::Get {
            reply(req, 405, json!({"error":"method"}));
            return;
        }
        if let Some(raw) = path.strip_prefix("/v1/catalog/") {
            let (lane, after) = raw.split_once("?after=").unwrap_or((raw, ""));
            if !LANES.contains(&lane) || (!after.is_empty() && parse_segment_id(after).is_none()) {
                reply(req, 400, json!({"error":"catalog_scope"}));
                return;
            }
            // Prefer shared O(log N) in-memory index; fall back to read_dir only in standalone unit tests
            // where Gateway was instantiated directly without TierStore.
            let mut entries = Vec::new();
            let cat_entries = {
                let guard = crate::lock_unpoisoned(&self.catalog);
                guard.lanes.get(lane).cloned()
            };
            if let Some(list) = cat_entries {
                for e in list {
                    if e.boot_id != boot || e.id.as_str() <= after || e.bytes == 0 || e.bytes > MAX_SEGMENT_COMPRESSED_BYTES {
                        continue;
                    }
                    entries.push((
                        e.id.clone(),
                        json!({"id":e.id,"start_ms":e.start_ms,"sha256":e.sha256,"bytes":e.bytes}),
                    ));
                }
            } else {
                match fs::read_dir(self.root.join(lane)) {
                    Ok(iter) => {
                        for item in iter {
                            let Ok(e) = item else {
                                reply_with_retry(req, 503, json!({"error":"catalog_io"}), Some(1));
                                return;
                            };
                            let name = e.file_name();
                            let Some(id) = name.to_str() else { continue };
                            let Some(parsed) = parse_segment_id(id) else {
                                continue;
                            };
                            if parsed.boot_id != boot || id <= after || !e.file_type().is_ok_and(|x| x.is_file()) {
                                continue;
                            }
                            let Ok(meta) = e.metadata() else { continue };
                            if meta.len() == 0 || meta.len() > MAX_SEGMENT_COMPRESSED_BYTES {
                                continue;
                            }
                            entries.push((
                                id.to_owned(),
                                json!({"id":id,"start_ms":parsed.start_ms,"sha256":parsed.sha256,"bytes":meta.len()}),
                            ));
                        }
                    }
                    Err(_) => {
                        reply_with_retry(req, 503, json!({"error":"catalog_not_ready"}), Some(1));
                        return;
                    }
                }
            }
            entries.sort_by(|a, b| a.0.cmp(&b.0));
            let more = entries.len() > 256;
            entries.truncate(256);
            let cursor = if more {
                entries.last().map(|x| x.0.clone())
            } else {
                None
            };
            reply(
                req,
                200,
                json!({"boot_id":boot,"lane":lane,"entries":entries.into_iter().map(|x|x.1).collect::<Vec<_>>(),"next":cursor}),
            );
            return;
        }
        if let Some(raw) = path.strip_prefix("/v1/segment/") {
            let Some((lane, id)) = raw.split_once('/') else {
                reply(req, 400, json!({"error":"segment"}));
                return;
            };
            let Some(parsed) = parse_segment_id(id) else {
                reply(req, 400, json!({"error":"segment_id"}));
                return;
            };
            if !LANES.contains(&lane) || parsed.boot_id != boot {
                reply(req, 404, json!({"error":"not_retained"}));
                return;
            }
            let file = self.root.join(lane).join(Path::new(id));
            if !fs::symlink_metadata(&file).is_ok_and(|m| m.file_type().is_file()) {
                reply(req, 404, json!({"error":"not_retained"}));
                return;
            }
            let Ok(f) = File::open(file) else {
                reply(req, 404, json!({"error":"not_retained"}));
                return;
            };
            let Ok(meta) = f.metadata() else {
                reply(req, 404, json!({"error":"not_retained"}));
                return;
            };
            if meta.len() == 0 || meta.len() > MAX_SEGMENT_COMPRESSED_BYTES {
                self.counters.errors_503.fetch_add(1, Ordering::Relaxed);
                reply_with_retry(req, 503, json!({"error":"segment_bound"}), Some(1));
                return;
            }
            if self
                .stream_active
                .compare_exchange(false, true, Ordering::Acquire, Ordering::Relaxed)
                .is_err()
            {
                self.counters.errors_503.fetch_add(1, Ordering::Relaxed);
                reply_with_retry(req, 503, json!({"error":"stream_busy"}), Some(1));
                return;
            }
            let len = meta.len();
            let flag = self.stream_active.clone();
            let counters = self.counters.clone();
            let hash = parsed.sha256;
            // Stream off the accept thread so `/health` and `/status` remain responsive.
            std::thread::spawn(move || {
                // RAII: release the single-stream slot even on panic.
                struct ClearOnDrop(std::sync::Arc<std::sync::atomic::AtomicBool>);
                impl Drop for ClearOnDrop {
                    fn drop(&mut self) {
                        self.0.store(false, Ordering::Release);
                    }
                }
                let _guard = ClearOnDrop(flag);
                let mut r = Response::new(StatusCode(200), vec![], f, Some(len as usize), None);
                r.add_header(Header::from_bytes("Content-Type", "application/gzip").unwrap());
                r.add_header(Header::from_bytes("X-Content-SHA256", hash).unwrap());
                r.add_header(Header::from_bytes("Cache-Control", "no-store").unwrap());
                if req.respond(r).is_ok() {
                    counters.v1_bytes_sent.fetch_add(len, Ordering::Relaxed);
                    counters.segments_served.fetch_add(1, Ordering::Relaxed);
                }
            });
            return;
        }
        reply(req, 404, json!({"error":"not_found"}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn segment_names_are_strict() {
        let id = format!(
            "minute-1800000000000-{}-000001-{}.jsonl.gz",
            "a".repeat(32),
            "b".repeat(64)
        );
        assert!(parse_segment_id(&id).is_some());
        for bad in [
            "../etc/passwd",
            "minute-1800000000000-x-000001-x.jsonl.gz",
            "x.jsonl.gz",
            "minute-1800000000000-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-000001.jsonl.gz",
        ] {
            assert!(parse_segment_id(bad).is_none());
        }
    }

    #[tokio::test]
    async fn authenticated_catalog_download_focus_roundtrip() {
        use sha2::{Digest, Sha256};
        use std::sync::{Arc, Mutex};
        use tiny_http::Server;
        let root = std::env::temp_dir().join(format!("jackal-api-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("profile")).unwrap();
        let boot = "a".repeat(32);
        let data = b"immutable test segment";
        let hash = format!("{:x}", Sha256::digest(data));
        let id = format!("minute-1800000000000-{boot}-000001-{hash}.jsonl.gz");
        fs::write(root.join("profile").join(&id), data).unwrap();
        let state = Arc::new(Mutex::new(json!({
            "boot_id": boot,
            "phase": "running",
            "shard": 0,
            "assigned_symbols": ["ALTUSDT"],
            "production_routable": false
        })));
        let focus: Focus = Arc::new(Mutex::new(Default::default()));
        let server = Server::http(("127.0.0.1", 0)).unwrap();
        let addr = server.server_addr().to_ip().unwrap();
        let token = "test-token-012345678901234567890123";
        let gw = Gateway::new(root.clone(), token.into(), focus.clone(), true);
        let worker = std::thread::spawn(move || {
            for _ in 0..7 {
                gw.handle(server.recv().unwrap(), &state);
            }
        });
        let c = reqwest::Client::builder().no_proxy().build().unwrap();
        let url = format!("http://{addr}");
        let r = c.get(format!("{url}/v1/manifest")).send().await.unwrap();
        assert_eq!(r.status().as_u16(), 403);
        let r = c
            .get(format!("{url}/v1/manifest"))
            .bearer_auth(token)
            .send()
            .await
            .unwrap();
        assert_eq!(r.status().as_u16(), 200);
        tokio::time::sleep(Duration::from_millis(220)).await;
        let r = c
            .get(format!("{url}/v1/catalog/profile"))
            .bearer_auth(token)
            .send()
            .await
            .unwrap()
            .json::<Value>()
            .await
            .unwrap();
        assert_eq!(r["entries"][0]["id"], id);
        assert_eq!(r["entries"][0]["sha256"], hash);
        tokio::time::sleep(Duration::from_millis(220)).await;
        let r = c
            .get(format!("{url}/v1/segment/profile/{id}"))
            .bearer_auth(token)
            .send()
            .await
            .unwrap();
        assert_eq!(r.status().as_u16(), 200);
        assert_eq!(r.headers()["x-content-sha256"], hash);
        assert_eq!(r.bytes().await.unwrap().as_ref(), data);
        tokio::time::sleep(Duration::from_millis(220)).await;
        let r = c
            .get(format!("{url}/v1/segment/profile/not-a-name"))
            .bearer_auth(token)
            .send()
            .await
            .unwrap();
        assert_eq!(r.status().as_u16(), 400);
        tokio::time::sleep(Duration::from_millis(220)).await;
        let r = c
            .post(format!("{url}/v1/focus"))
            .bearer_auth(token)
            .json(&json!({"symbols":["UNASSIGNED"],"ttl_s":600}))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status().as_u16(), 400);
        tokio::time::sleep(Duration::from_millis(220)).await;
        let r = c
            .post(format!("{url}/v1/focus"))
            .bearer_auth(token)
            .json(&json!({"symbols":["ALTUSDT"],"ttl_s":600}))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status().as_u16(), 200);
        assert!(crate::lock_unpoisoned(&focus).contains_key("ALTUSDT"));
        worker.join().unwrap();
        fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn v41_status_etag_304_gzip_compact_and_f04_f05_pull_interop() {
        use collector_proto::compat::{read_pack_stream_v41, PullRequestV41};
        use collector_proto::{PullRange, PullTier};
        use flate2::read::GzDecoder;
        use std::io::Read;
        use tiny_http::Server;

        let root = std::env::temp_dir().join(format!("jackal-v41-api-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let boot = "a".repeat(32);
        let focus: Focus = Arc::new(std::sync::Mutex::new(std::collections::HashMap::new()));
        let cat: CatalogHandle = Arc::new(std::sync::Mutex::new(Default::default()));
        let mut store = crate::tier::TierStore::new_with_catalog(
            root.clone(),
            boot.clone(),
            focus.clone(),
            cat.clone(),
        )
        .unwrap();
        // Write 2 profile windows so we can test pagination & ETag
        let m0 = 1_800_000_000_000u64;
        let row0 = jackal_collector::Row {
            symbol: "BTCUSDT".into(),
            minute_ms: m0,
            price_scale: 2,
            qty_scale: 3,
            tick_units: 10,
            open: 10000,
            high: 10100,
            low: 9900,
            close: 10050,
            open_ms: m0,
            close_ms: m0 + 50_000,
            buy: 1000,
            sell: 500,
            quote: 15_000_000,
            count: 2,
            first_id: 1,
            last_id: 2,
            quality: "observed_contiguous".into(),
            levels: vec![(9900, 0, 500, 1), (10100, 1000, 0, 1)],
            order_tick_units: Some(10),
            off_order_tick_count: 0,
            metadata_epoch: 1,
            first_recv_ms: Some(m0 + 100),
            last_recv_ms: Some(m0 + 50_100),
            verified_zero_activity: false,
            bin_step_ticks: None,
        };
        store.write(m0, &[row0], m0 + 65_000).unwrap();
        let stamp = m0 + 900_000 + 10_000;
        store.tick_at_source_time(stamp, stamp, false).unwrap();

        let state: State = Arc::new(std::sync::Mutex::new(json!({
            "boot_id": boot,
            "phase": "running",
            "shard": 0,
            "universe_sha256": "u",
            "shard_sha256": "s",
            "assigned_symbols": ["BTCUSDT", "ETHUSDT"],
            "quarantine_records": [],
            "universe_count": 2,
            "assigned_count": 2,
            "coverage_limit": 0,
            "reported_ms": now(),
        })));
        let token = "t".repeat(40);
        let gw = Gateway::new_v4(
            root.clone(),
            token.clone(),
            focus.clone(),
            true,
            cat.clone(),
            ApiCounters::new(),
        );
        let server = Server::http(("127.0.0.1", 0)).unwrap();
        let addr = server.server_addr().to_ip().unwrap();
        let st_bg = state.clone();
        let srv_handle = std::thread::spawn(move || {
            for _ in 0..8 {
                if let Ok(Some(req)) = server.recv_timeout(Duration::from_secs(5)) {
                    gw.handle(req, &st_bg);
                }
            }
        });
        let client = reqwest::Client::new();
        let base = format!("http://{addr}");

        // 1. Full /v4/status with gzip + ETag
        let r1 = client
            .get(format!("{base}/v4/status"))
            .header("Authorization", format!("Bearer {token}"))
            .header("Accept-Encoding", "gzip")
            .send()
            .await
            .unwrap();
        assert_eq!(r1.status(), 200);
        assert_eq!(r1.headers().get("content-encoding").unwrap(), "gzip");
        let etag = r1.headers().get("etag").unwrap().to_str().unwrap().to_owned();
        let gz_bytes = r1.bytes().await.unwrap();
        let mut dec = GzDecoder::new(&gz_bytes[..]);
        let mut json_str = String::new();
        dec.read_to_string(&mut json_str).unwrap();
        let body: Value = serde_json::from_str(&json_str).unwrap();
        assert_eq!(body["status_compact_supported"], true);
        assert!(body["assigned_symbols"].is_array());

        // 2. Conditional GET with matching ETag returns 304 Not Modified (empty body)
        tokio::time::sleep(Duration::from_millis(120)).await;
        let r2 = client
            .get(format!("{base}/v4/status"))
            .header("Authorization", format!("Bearer {token}"))
            .header("If-None-Match", &etag)
            .send()
            .await
            .unwrap();
        assert_eq!(r2.status(), 304);
        assert!(r2.bytes().await.unwrap().is_empty());

        // 3. Compact status omits assigned_symbols & quarantine_records
        tokio::time::sleep(Duration::from_millis(120)).await;
        let r3 = client
            .get(format!("{base}/v4/status?compact=1"))
            .header("Authorization", format!("Bearer {token}"))
            .send()
            .await
            .unwrap();
        assert_eq!(r3.status(), 200);
        let cbody: Value = r3.json().await.unwrap();
        assert!(cbody.get("assigned_symbols").is_none());
        assert!(cbody.get("quarantine_records").is_none());
        assert_eq!(cbody["status_compact_supported"], true);

        // 4. Separate rate-limit buckets: immediate POST /v4/pull right after GET /v4/status does NOT 429 (F-19)
        let pull_req = PullRequestV41 {
            schema_version: 1,
            shard: 0,
            request_id: "f04-zero-dl".into(),
            max_payload_bytes: 2 * 1024 * 1024,
            max_segments: 10,
            max_duration_ms: 5_000,
            tier: PullTier::Backfill,
            include_prior_boots: true,
            ranges: vec![PullRange {
                lane: "profile".into(),
                start_ms: m0,
                end_ms: m0 + 900_000,
                boot_id: None,
                newest_first: false,
            }],
            exclude_ids: vec![],
            continuation: None,
        };
        let r4 = client
            .post(format!("{base}/v4/pull"))
            .header("Authorization", format!("Bearer {token}"))
            .json(&pull_req)
            .send()
            .await
            .unwrap();
        assert_eq!(r4.status(), 200);
        let pack = r4.bytes().await.unwrap();
        let decoded = read_pack_stream_v41(&mut std::io::Cursor::new(pack.as_ref()), None);
        assert!(decoded.stream_error.is_none());
        let s = decoded.summary.expect("summary frame");
        assert_eq!(s.segments_sent, 1);
        assert!(!s.truncated);

        // 5. Normal pull delivers the segment with V4.1 header
        tokio::time::sleep(Duration::from_millis(160)).await;
        let mut pull_ok = pull_req.clone();
        pull_ok.request_id = "f04-retry".into();
        pull_ok.max_duration_ms = 5_000;
        let r5 = client
            .post(format!("{base}/v4/pull"))
            .header("Authorization", format!("Bearer {token}"))
            .json(&pull_ok)
            .send()
            .await
            .unwrap();
        assert_eq!(r5.status(), 200);
        let pack5 = r5.bytes().await.unwrap();
        let dec5 = read_pack_stream_v41(&mut std::io::Cursor::new(pack5.as_ref()), None);
        assert!(dec5.stream_error.is_none());
        assert_eq!(dec5.segments.len(), 1);

        // 6. Corrupt (truncated) segment: SUMMARY must report Partial, never
        // a plan-time Satisfied (acceptance M2; old plugins trust it).
        {
            let seg_file = fs::read_dir(root.join("profile"))
                .unwrap()
                .filter_map(|e| e.ok())
                .map(|e| e.path())
                .find(|p| p.extension().is_some_and(|x| x == "gz"))
                .expect("sealed segment file");
            let len = fs::metadata(&seg_file).unwrap().len();
            let f = std::fs::OpenOptions::new().write(true).open(&seg_file).unwrap();
            f.set_len(len / 2).unwrap();
        }
        tokio::time::sleep(Duration::from_millis(160)).await;
        let mut pull_bad = pull_req.clone();
        pull_bad.request_id = "f04-corrupt".into();
        let r6 = client
            .post(format!("{base}/v4/pull"))
            .header("Authorization", format!("Bearer {token}"))
            .json(&pull_bad)
            .send()
            .await
            .unwrap();
        assert_eq!(r6.status(), 200);
        let pack6 = r6.bytes().await.unwrap();
        let dec6 = read_pack_stream_v41(&mut std::io::Cursor::new(pack6.as_ref()), None);
        let s6 = dec6.summary.expect("summary frame");
        assert_eq!(s6.segments_sent, 0);
        assert_eq!(s6.ranges.len(), 1);
        assert_eq!(s6.ranges[0].evicted_before_fetch, 1);
        let status_dbg = format!("{:?}", s6.ranges[0].status).to_lowercase();
        assert!(
            status_dbg.contains("partial"),
            "corrupt segment must downgrade SUMMARY status, got {status_dbg}"
        );

        let _ = srv_handle.join();
        let _ = fs::remove_dir_all(root);
    }
}
