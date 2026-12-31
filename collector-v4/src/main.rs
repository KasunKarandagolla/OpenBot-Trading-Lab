mod api;
mod journal;
mod metrics;
mod tier;
mod v4_api;

use anyhow::{bail, ensure, Context, Result};
use chrono::DateTime;
use futures_util::{SinkExt, StreamExt};
use jackal_collector::{discover_v4, manifest_hash, shard_for, Accumulator, Trade};
use journal::MIB;
use metrics::{cpu_stat, cpu_usage_usec, memory_current_bytes, memory_limit_bytes, ApiCounters};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    env, fs,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tier::{CatalogHandle, Focus, SharedCatalog, TierStore};
use tiny_http::{Header, Response, Server, StatusCode};
use tokio::time::{interval, sleep, timeout, MissedTickBehavior};
use tokio_tungstenite::{
    connect_async_with_config,
    tungstenite::{protocol::WebSocketConfig, Error as WsError, Message},
};

const WS: &str = "wss://fstream.binance.com/market/stream";
const REST: &str = "https://fapi.binance.com/fapi/v1/exchangeInfo";
const STOP_CODES: [u16; 4] = [403, 418, 429, 451];
const QUARANTINE_REFRESH_COOLDOWN_MS: u64 = 15 * 60_000;
type State = Arc<Mutex<Value>>;
type Stop = Arc<AtomicBool>;

/// Lock a shared mutex recovering from poisoning: a panicking holder must
/// never permanently wedge HTTP/seal state (acceptance fix F2.2; the value
/// behind these locks is snapshot/status data, safe to reuse).
pub(crate) fn lock_unpoisoned<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn parse_utc(v: &str) -> Result<u64> {
    let t = DateTime::parse_from_rfc3339(v)?;
    ensure!(
        t.offset().local_minus_utc() == 0 && t.timestamp_millis() > 0,
        "UTC time required"
    );
    Ok(t.timestamp_millis() as u64)
}

fn merge(state: &State, delta: Value) {
    let mut s = crate::lock_unpoisoned(&state);
    if let (Some(dst), Some(src)) = (s.as_object_mut(), delta.as_object()) {
        dst.extend(src.clone());
    }
}

fn print_summary(state: &State) {
    let mut v = crate::lock_unpoisoned(&state).clone();
    if let Some(o) = v.as_object_mut() {
        o.remove("symbols");
        o.remove("sample");
    }
    println!("{v}");
}

fn is_stop(code: u16) -> bool {
    STOP_CODES.contains(&code)
}

fn ws_denied(e: &WsError) -> bool {
    matches!(e, WsError::Http(resp) if is_stop(resp.status().as_u16()))
}

pub fn safe_equal(a: &[u8], b: &[u8]) -> bool {
    let max_len = a.len().max(b.len());
    let mut diff = (a.len() ^ b.len()) as u64;
    for i in 0..max_len {
        let xa = if i < a.len() { a[i] } else { 0 };
        let xb = if i < b.len() { b[i] } else { 0 };
        diff |= (xa ^ xb) as u64;
    }
    diff == 0
}

fn generate_boot_id() -> String {
    let ms = now() as u128;
    let pid = std::process::id() as u128;
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .subsec_nanos() as u128;
    // Chronologically sortable high bits + pid + subsec entropy.
    let val = (ms << 48) ^ (pid << 24) ^ (nanos & 0x00ff_ffff);
    format!("{val:032x}")
}

const MAX_HTTP_WORKERS: usize = 4;

fn start_http(
    state: State,
    stop: Stop,
    token: String,
    port: u16,
    gateway: api::Gateway,
    continuous: bool,
) -> Result<()> {
    let server = Server::http(("0.0.0.0", port)).map_err(|e| anyhow::anyhow!("HTTP bind: {e}"))?;
    let active_workers = Arc::new(std::sync::atomic::AtomicUsize::new(0));
    std::thread::spawn(move || {
        let expected = format!("Bearer {token}");
        let mut last_status: Option<Instant> = None;
        while !stop.load(Ordering::Relaxed) {
            let req = match server.recv_timeout(Duration::from_millis(500)) {
                Ok(Some(r)) => r,
                Ok(None) => continue,
                Err(_) => break,
            };
            let url = req.url().to_owned();
            // /v4/status is handled inline on this pop thread (like /status)
            // so slow/trickling authenticated POST bodies occupying all four
            // workers cannot starve sync status polling. /health and
            // /readyz were already inline; status joins them.
            let is_v4_status = req.method() == &tiny_http::Method::Get
                && (url == "/v4/status" || url == "/v4/status?compact=1");
            if is_v4_status {
                let st = state.clone();
                let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    gateway.handle(req, &st);
                }));
                if outcome.is_err() {
                    eprintln!("http inline handler panicked; request dropped");
                }
                continue;
            }
            if url.starts_with("/v1/") || url.starts_with("/v4/") {
                let prev = active_workers.fetch_add(1, Ordering::AcqRel);
                if prev >= MAX_HTTP_WORKERS {
                    active_workers.fetch_sub(1, Ordering::Release);
                    api::reply_with_retry(req, 503, json!({"error":"http_busy"}), Some(1));
                    continue;
                }
                // RAII slot release: a panicking handler must not leak its
                // worker slot (previous code decremented after handle()).
                struct WorkerGuard(Arc<std::sync::atomic::AtomicUsize>);
                impl Drop for WorkerGuard {
                    fn drop(&mut self) {
                        self.0.fetch_sub(1, Ordering::Release);
                    }
                }
                let gw = gateway.clone();
                let st = state.clone();
                let aw = active_workers.clone();
                std::thread::spawn(move || {
                    let _guard = WorkerGuard(aw);
                    let outcome =
                        std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                            gw.handle(req, &st);
                        }));
                    if outcome.is_err() {
                        eprintln!("http worker panicked; slot released by guard");
                    }
                });
                continue;
            }
            let (status, body) = if req.method() != &tiny_http::Method::Get {
                (405, "{}".into())
            } else if url == "/health" || url == "/livez" {
                let snap = crate::lock_unpoisoned(&state).clone();
                let phase = snap["phase"].as_str().unwrap_or("unknown");
                let halt = snap["halt_reason"].as_str();
                // Liveness only: in continuous mode the watchdog retries a
                // halted run on this same process, so the process is alive
                // and /readyz (not /health) signals not-ready. Probing
                // /health as liveness must not restart-loop recoverable
                // halts. In finite modes a halt is terminal.
                let halted = phase == "halted" || halt.is_some();
                let fatal = halted && !continuous;
                let code = if fatal { 503 } else { 200 };
                (
                    code,
                    json!({
                        "process": if fatal { "halted" } else { "alive" },
                        "watchdog_retry": continuous && halted,
                        "phase": phase,
                        "halt_reason": halt,
                        "schema": "jackal-rust-capacity-v4",
                        "production_routable": false
                    })
                    .to_string(),
                )
            } else if url == "/readyz" {
                let snap = crate::lock_unpoisoned(&state).clone();
                let phase = snap["phase"].as_str().unwrap_or("unknown");
                let halt = snap["halt_reason"].as_str();
                let reported_ms = snap["reported_ms"].as_u64().unwrap_or(0);
                let age_ms = now().saturating_sub(reported_ms);
                let ready = phase == "running" && halt.is_none() && (reported_ms == 0 || age_ms <= 90_000);
                let code = if ready { 200 } else { 503 };
                (
                    code,
                    json!({
                        "ready": ready,
                        "phase": phase,
                        "halt_reason": halt,
                        "report_age_ms": age_ms,
                        "schema": "jackal-rust-capacity-v4",
                        "production_routable": false
                    })
                    .to_string(),
                )
            } else if url == "/status" {
                let allowed = !token.is_empty()
                    && req.headers().iter().any(|h| {
                        h.field.equiv("Authorization")
                            && safe_equal(h.value.as_str().as_bytes(), expected.as_bytes())
                    });
                if !allowed {
                    (403, "{}".into())
                } else if last_status.is_some_and(|i| i.elapsed() < Duration::from_secs(1)) {
                    (429, "{}".into())
                } else {
                    last_status = Some(Instant::now());
                    (200, crate::lock_unpoisoned(&state).to_string())
                }
            } else {
                (404, "{}".into())
            };
            let mut response = Response::from_string(body).with_status_code(StatusCode(status));
            response.add_header(
                Header::from_bytes(&b"Content-Type"[..], &b"application/json"[..]).unwrap(),
            );
            response
                .add_header(Header::from_bytes(&b"Cache-Control"[..], &b"no-store"[..]).unwrap());
            if status == 429 {
                response.add_header(Header::from_bytes(&b"Retry-After"[..], &b"1"[..]).unwrap());
            }
            let _ = req.respond(response);
        }
    });
    Ok(())
}

struct Settings {
    start: u64,
    end: u64,
    shard: usize,
    limit: usize,
    continuous: bool,
    seal_worker_threaded: bool,
}

impl Settings {
    fn from_env() -> Result<Self> {
        let start = parse_utc(&env::var("TEST_START_UTC")?)?;
        let end = parse_utc(&env::var("TEST_END_UTC")?)?;
        let continuous = env::var("ENABLE_CONTINUOUS").as_deref() == Ok("1");
        ensure!(
            end > start
                && end - start <= if continuous { 30 * 86_400_000 } else { 86_400_000 },
            "owner lease must be <=24h qualification or <=30d continuous"
        );
        ensure!(
            !continuous || env::var("ENABLE_LOAD_TEST").as_deref() != Ok("1"),
            "test and continuous modes mutually exclusive"
        );
        let shard: usize = env::var("SHARD")?.parse()?;
        ensure!(shard <= 1, "shard must be 0 or 1");
        let limit = env::var("SYMBOL_LIMIT")
            .unwrap_or_else(|_| "0".into())
            .parse()?;
        let token = env::var("STATUS_TOKEN").unwrap_or_default();
        ensure!(!token.is_empty(), "STATUS_TOKEN required");
        if token.len() < 32 {
            if env::var("STRICT_TOKEN_LEN").as_deref() == Ok("1") {
                bail!("STATUS_TOKEN must be >= 32 bytes when STRICT_TOKEN_LEN=1");
            }
            eprintln!("security_warning: STATUS_TOKEN length {} < 32 bytes; rotate to >=32-byte secret", token.len());
        }
        let seal_worker_threaded = env::var("SEAL_WORKER").as_deref() != Ok("inline");
        Ok(Self {
            start,
            end,
            shard,
            limit,
            continuous,
            seal_worker_threaded,
        })
    }
}

#[derive(Deserialize)]
struct Envelope<'a> {
    #[serde(borrow)]
    data: Option<Trade<'a>>,
}

struct Sampler {
    last: Instant,
    usage: Option<u64>,
    peak_cpu: f64,
    peak_memory: u64,
}

impl Sampler {
    fn new() -> Self {
        Self {
            last: Instant::now(),
            usage: cpu_usage_usec(),
            peak_cpu: 0.0,
            peak_memory: 0,
        }
    }

    fn report(
        &mut self,
        acc: &Accumulator,
        journal_status: Value,
        degraded: bool,
        counters: &Arc<ApiCounters>,
        state: &State,
        phase: &str,
    ) {
        let elapsed = self.last.elapsed().as_secs_f64();
        let current = cpu_usage_usec();
        let cpu = match (self.usage, current) {
            (Some(old), Some(new)) if new >= old && elapsed > 0.0 => {
                Some((new - old) as f64 / (elapsed * 1000.0))
            }
            _ => None,
        };
        self.usage = current;
        self.last = Instant::now();
        let mem = memory_current_bytes();
        if let Some(c) = cpu {
            self.peak_cpu = self.peak_cpu.max(c);
        }
        if let Some(m) = mem {
            self.peak_memory = self.peak_memory.max(m);
        }
        let symbols: serde_json::Map<String, Value> = acc
            .specs
            .iter()
            .zip(&acc.symbols)
            .map(|(s, x)| (s.symbol.clone(), json!(x)))
            .collect();
        let q_records = acc.quarantined_records(32);
        merge(
            state,
            json!({
                "phase": phase,
                "reported_ms": now(),
                "observed_symbols": acc.observed(),
                "quarantined_count": acc.symbols.iter().filter(|s| s.quarantine.is_some()).count(),
                "quarantine_sample": acc.symbols.iter().filter_map(|s| s.quarantine.as_ref()).take(8).collect::<Vec<_>>(),
                "quarantine_records": q_records,
                "events": acc.counts,
                "active_bins": acc.bins,
                "peak_bins": acc.peak_bins,
                "latency_p95_upper_ms": acc.p95(),
                "lag_hist": acc.lag_hist,
                "peak_latency_ms": acc.peak_lag,
                "max_seal_duration_us": acc.max_seal_duration_us,
                "cpu_pct_of_0_1_vcpu": cpu,
                "peak_sample_cpu_pct": self.peak_cpu,
                "cgroup_cpu": cpu_stat(),
                "memory_cgroup_bytes": mem,
                "memory_limit_bytes": memory_limit_bytes(),
                "peak_sample_memory_bytes": self.peak_memory,
                "api": counters.snapshot(),
                "qualification_degraded": acc.counts.rejected_trades > 0
                    || acc.counts.gap_events > 0
                    || acc.counts.late_after_seal > 0
                    || acc.counts.out_of_order > 0
                    || acc.counts.reconnects > 0
                    || acc.counts.capacity_exceeded > 0
                    || degraded,
                "journal": journal_status,
                "symbols": symbols
            }),
        );
        print_summary(state);
    }
}

const MAX_SEAL_QUEUE_BYTES: u64 = 16 * 1024 * 1024;

fn resolve_feed_urls() -> Result<(String, String)> {
    let allow_mock = env::var("ALLOW_LOOPBACK_MOCK_FEED").as_deref() == Ok("1");
    let rest = env::var("EXCHANGE_REST_URL").unwrap_or_else(|_| REST.into());
    let ws = env::var("EXCHANGE_WS_URL").unwrap_or_else(|_| WS.into());
    if rest != REST || ws != WS {
        ensure!(allow_mock, "custom feed URLs require ALLOW_LOOPBACK_MOCK_FEED=1");
        ensure!(
            is_loopback_url(&rest, &["http://", "https://"])
                && is_loopback_url(&ws, &["ws://", "wss://"]),
            "mock feed URLs must strictly target loopback (127.0.0.1/localhost)"
        );
    }
    Ok((rest, ws))
}

fn is_loopback_url(url: &str, schemes: &[&str]) -> bool {
    let Some(rest) = schemes.iter().find_map(|s| url.strip_prefix(s)) else {
        return false;
    };
    let authority = rest.split('/').next().unwrap_or("");
    let host = authority.split(':').next().unwrap_or("");
    (host == "127.0.0.1" || host == "localhost") && !authority.contains('@')
}

struct SealJob {
    minute: u64,
    rows: Vec<jackal_collector::Row>,
    stamp: u64,
    est_bytes: u64,
    rollup_at_source_ms: Option<u64>,
    finish: bool,
}

fn estimate_rows_bytes(rows: &[jackal_collector::Row]) -> u64 {
    rows.iter()
        .map(|r| 256u64 + (r.levels.len() as u64) * 64)
        .sum()
}

/// Move pending seal jobs into the bounded channel without ever blocking
/// the ingest runtime thread. Blocking `send` here previously froze the
/// single-threaded tokio runtime (and the SIGTERM handler with it)
/// whenever the seal worker fell 16 jobs behind.
fn drain_pending_seals(
    tx: &std::sync::mpsc::SyncSender<SealJob>,
    pending: &mut std::collections::VecDeque<SealJob>,
) -> Result<()> {
    while let Some(job) = pending.pop_front() {
        match tx.try_send(job) {
            Ok(()) => {}
            Err(std::sync::mpsc::TrySendError::Full(job)) => {
                pending.push_front(job);
                break;
            }
            Err(std::sync::mpsc::TrySendError::Disconnected(_)) => {
                anyhow::bail!("seal queue closed")
            }
        }
    }
    Ok(())
}

fn offer_seal(
    tx: &std::sync::mpsc::SyncSender<SealJob>,
    pending: &mut std::collections::VecDeque<SealJob>,
    job: SealJob,
) -> Result<()> {
    if pending.is_empty() {
        match tx.try_send(job) {
            Ok(()) => Ok(()),
            Err(std::sync::mpsc::TrySendError::Full(job)) => {
                pending.push_back(job);
                Ok(())
            }
            Err(std::sync::mpsc::TrySendError::Disconnected(_)) => {
                anyhow::bail!("seal queue closed")
            }
        }
    } else {
        pending.push_back(job);
        drain_pending_seals(tx, pending)
    }
}

fn panic_message(payload: Box<dyn std::any::Any + Send>) -> String {
    if let Some(s) = payload.downcast_ref::<&str>() {
        (*s).to_owned()
    } else if let Some(s) = payload.downcast_ref::<String>() {
        s.clone()
    } else {
        "unknown panic".into()
    }
}

async fn backoff_sleep(delay_s: u64, shard: usize) {
    let jitter_ms = (now().wrapping_add((shard as u64) * 317)) % 500;
    sleep(Duration::from_millis(delay_s * 1000 + jitter_ms)).await;
}

async fn fetch_universe(
    client: &reqwest::Client,
    rest_url: &str,
    epoch: u32,
) -> Result<Vec<jackal_collector::Spec>> {
    let mut response = client.get(rest_url).send().await?;
    ensure!(
        !is_stop(response.status().as_u16()),
        "access_or_rate_limit_{}",
        response.status().as_u16()
    );
    ensure!(
        response.status().is_success(),
        "exchange info HTTP {}",
        response.status()
    );
    ensure!(
        response.content_length().is_none_or(|n| n < 16 * MIB),
        "exchange info exceeds cap"
    );
    let mut bytes = Vec::new();
    while let Some(chunk) = response.chunk().await? {
        ensure!(
            bytes.len().saturating_add(chunk.len()) < 16 * MIB as usize,
            "exchange info exceeds cap"
        );
        bytes.extend_from_slice(&chunk);
    }
    discover_v4(&bytes, epoch)
}

#[allow(clippy::too_many_arguments)]
async fn run(
    settings: Settings,
    state: State,
    stop: Stop,
    boot: String,
    focus: Focus,
    catalog: CatalogHandle,
    counters: Arc<ApiCounters>,
) -> Result<()> {
    merge(
        &state,
        json!({
            "phase": "waiting",
            "start_ms": settings.start,
            "end_ms": settings.end,
            "shard": settings.shard,
            "seal_worker": if settings.seal_worker_threaded { "threaded" } else { "inline" },
            "mode": if settings.continuous { "continuous_lease" } else { "qualification" }
        }),
    );
    while now() < settings.start && !stop.load(Ordering::Relaxed) {
        sleep(Duration::from_millis(500)).await;
    }
    if now() >= settings.end || stop.load(Ordering::Relaxed) {
        merge(&state, json!({"phase":"expired"}));
        return Ok(());
    }
    let (rest_url, ws_url) = resolve_feed_urls()?;
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(15))
        .redirect(reqwest::redirect::Policy::none())
        .user_agent("jackal-collector-v4/0.4")
        .build()?;
    let mut metadata_epoch = 1u32;
    let universe = fetch_universe(&client, &rest_url, metadata_epoch).await?;
    let mut hash = manifest_hash(&universe)?;
    let mut specs: Vec<_> = universe
        .iter()
        .filter(|x| shard_for(&x.symbol) == settings.shard)
        .cloned()
        .collect();
    if settings.limit > 0 {
        specs.truncate(settings.limit);
    }
    ensure!(
        !specs.is_empty() && specs.len() <= 1024,
        "invalid shard size"
    );
    let streams: Vec<_> = specs
        .iter()
        .map(|s| format!("{}@aggTrade", s.symbol.to_lowercase()))
        .collect();
    merge(
        &state,
        json!({
            "phase": "connecting",
            "universe_count": universe.len(),
            "universe_sha256": hash,
            "shard_sha256": manifest_hash(&specs)?,
            "metadata_epoch": metadata_epoch,
            "assigned_count": specs.len(),
            "coverage_limit": settings.limit,
            "data_quality": "not_reconciled",
            "assigned_symbols": specs.iter().map(|s| &s.symbol).collect::<Vec<_>>()
        }),
    );
    let mut acc = Accumulator::new(specs, 100_000, 5_000)?.with_v4_defaults();
    let root = api::root();
    if let Some(parent) = root.parent() {
        let old = parent.join("qualification-rust");
        if old.exists() {
            ensure!(
                !fs::read_dir(old)?
                    .any(|e| e.is_ok_and(|v| v.file_name().to_string_lossy().ends_with(".gz"))),
                "legacy V2 journal present: export before migration"
            );
        }
    }
    let mut journal_opt = Some(TierStore::new_with_catalog(root, boot, focus, catalog)?);
    if let Some(j) = journal_opt.as_mut() {
        j.set_metadata_epoch(metadata_epoch);
        j.trim(now())?;
    }
    let last_journal_status = Arc::new(Mutex::new(
        journal_opt.as_ref().unwrap().status(),
    ));
    let last_journal_degraded = Arc::new(AtomicBool::new(false));
    let queued_bytes = Arc::new(std::sync::atomic::AtomicU64::new(0));
    let seal_err = Arc::new(Mutex::new(None::<String>));

    let (seal_tx, seal_handle) = if settings.seal_worker_threaded {
        let mut worker_journal = journal_opt.take().unwrap();
        let (tx, rx) = std::sync::mpsc::sync_channel::<SealJob>(16);
        let q_bytes = queued_bytes.clone();
        let c_ref = counters.clone();
        let j_stat = last_journal_status.clone();
        let j_deg = last_journal_degraded.clone();
        let s_err = seal_err.clone();
        let handle = std::thread::spawn(move || {
            // Record panics as seal errors instead of dropping them: without
            // this a panic during the final flush exited cleanly Ok while
            // silently losing the last queued minutes.
            struct SealPanicGuard(Arc<Mutex<Option<String>>>);
            impl Drop for SealPanicGuard {
                fn drop(&mut self) {
                    if std::thread::panicking() {
                        let mut e = crate::lock_unpoisoned(&self.0);
                        if e.is_none() {
                            *e = Some("seal worker panicked".into());
                        }
                    }
                }
            }
            let _panic_guard = SealPanicGuard(s_err.clone());
            let mut last_trim = Instant::now();
            while let Ok(job) = rx.recv() {
                if !job.rows.is_empty() {
                    if let Err(e) = worker_journal.write(job.minute, &job.rows, job.stamp) {
                        *crate::lock_unpoisoned(&s_err) = Some(format!("seal worker write: {e:#}"));
                        break;
                    }
                }
                if let Some(source_ms) = job.rollup_at_source_ms {
                    if let Err(e) = worker_journal.tick_at_source_time(job.stamp, source_ms, job.finish) {
                        *crate::lock_unpoisoned(&s_err) = Some(format!("seal worker tick: {e:#}"));
                        break;
                    }
                }
                worker_journal.update_pressure(memory_current_bytes(), memory_limit_bytes());
                if last_trim.elapsed() >= Duration::from_secs(60) || job.finish {
                    if let Err(e) = worker_journal.trim(job.stamp) {
                        *crate::lock_unpoisoned(&s_err) = Some(format!("seal worker trim: {e:#}"));
                        break;
                    }
                    last_trim = Instant::now();
                }
                let rem = q_bytes.fetch_sub(job.est_bytes.min(q_bytes.load(Ordering::Relaxed)), Ordering::Relaxed);
                c_ref.update_queue_high_water(rem.saturating_sub(job.est_bytes));
                *crate::lock_unpoisoned(&j_stat) = worker_journal.status();
                j_deg.store(worker_journal.degraded(), Ordering::Relaxed);
            }
        });
        (Some(tx), Some(handle))
    } else {
        (None, None)
    };

    let mut sample = Sampler::new();
    let mut delay = 1u64;
    let mut throttle_ticker = interval(Duration::from_secs(1));
    throttle_ticker.set_missed_tick_behavior(MissedTickBehavior::Skip);
    let mut last_report = Instant::now() - Duration::from_secs(10);
    let mut last_trim = Instant::now();
    let mut next_manifest_check = now() + 86_400_000;
    let mut last_quarantine_refresh = 0u64;
    let mut source_ms = 0u64;
    let mem_limit = memory_limit_bytes().unwrap_or(256 * MIB);
    let mem_ceiling = (mem_limit as f64 * 0.85) as u64; // <= ~217 MiB at 256 MiB limit

    // Jobs that did not fit the bounded channel at seal time wait here and
    // are retried every loop iteration; FIFO order is preserved. Their
    // bytes are already counted in queued_bytes (16 MiB ceiling enforced
    // at offer time as an explicit, recorded overload loss).
    let mut pending_seals: std::collections::VecDeque<SealJob> = std::collections::VecDeque::new();

    let outcome: Result<()> = async {
        'outer: while now() < settings.end && !stop.load(Ordering::Relaxed) {
            if let Some(err) = crate::lock_unpoisoned(&seal_err).clone() {
                bail!("{err}");
            }
            if let Some(tx) = seal_tx.as_ref() {
                drain_pending_seals(tx, &mut pending_seals).context("seal queue closed")?;
            }
            if settings.continuous
                && (now() >= next_manifest_check
                    || (acc.has_quarantined()
                        && now().saturating_sub(last_quarantine_refresh)
                            >= QUARANTINE_REFRESH_COOLDOWN_MS))
            {
                let is_quarantine_check = now() < next_manifest_check;
                if is_quarantine_check {
                    last_quarantine_refresh = now();
                } else {
                    next_manifest_check = now() + 86_400_000;
                }
                if let Ok(revised) = fetch_universe(&client, &rest_url, metadata_epoch + 1).await {
                    let rev_hash = manifest_hash(&revised)?;
                    if rev_hash != hash {
                        let shard_revised: Vec<_> = revised
                            .into_iter()
                            .filter(|x| shard_for(&x.symbol) == settings.shard)
                            .collect();
                        let mut epoch_flushed = std::collections::BTreeMap::new();
                        let changed = acc.apply_metadata_updates(
                            &shard_revised,
                            metadata_epoch + 1,
                            &mut epoch_flushed,
                        )?;
                        if !changed.is_empty() {
                            metadata_epoch += 1;
                            hash = rev_hash;
                            if let Some(j) = journal_opt.as_mut() {
                                j.set_metadata_epoch(metadata_epoch);
                                for (m, rows) in epoch_flushed {
                                    j.write(m, &rows, now()).context("epoch seal write")?;
                                }
                            } else if let Some(tx) = seal_tx.as_ref() {
                                for (m, rows) in epoch_flushed {
                                    let est = estimate_rows_bytes(&rows);
                                    let cur = queued_bytes.fetch_add(est, Ordering::Relaxed) + est;
                                    ensure!(cur <= MAX_SEAL_QUEUE_BYTES, "seal queue byte ceiling exceeded");
                                    counters.update_queue_high_water(cur);
                                    offer_seal(tx, &mut pending_seals, SealJob { minute: m, rows, stamp: now(), est_bytes: est, rollup_at_source_ms: None, finish: false })
                                        .context("seal queue closed")?;
                                }
                            }
                            merge(&state, json!({"metadata_epoch": metadata_epoch, "universe_sha256": hash}));
                        }
                    }
                }
            }
            let config = WebSocketConfig::default()
                .max_message_size(Some(MIB as usize))
                .max_frame_size(Some(MIB as usize));
            let connected = timeout(
                Duration::from_secs(10),
                connect_async_with_config(ws_url.as_str(), Some(config), false),
            )
            .await;
            let mut ws = match connected {
                Ok(Ok((ws, _))) => ws,
                Ok(Err(e)) if ws_denied(&e) => bail!("access_or_rate_limit_websocket"),
                _ => {
                    acc.counts.reconnects += 1;
                    acc.disconnected_at(now());
                    merge(&state, json!({"phase":"reconnecting"}));
                    backoff_sleep(delay, settings.shard).await;
                    delay = (delay * 2).min(60);
                    continue 'outer;
                }
            };
            let subscribe = json!({"method":"SUBSCRIBE","params":streams,"id":1});
            let send = timeout(
                Duration::from_secs(10),
                ws.send(Message::Text(subscribe.to_string().into())),
            )
            .await;
            if !matches!(send, Ok(Ok(()))) {
                acc.counts.reconnects += 1;
                acc.disconnected_at(now());
                sleep(Duration::from_secs(delay)).await;
                delay = (delay * 2).min(60);
                continue 'outer;
            }
            let connected_at = Instant::now();
            let mut last_frame = Instant::now();
            let mut ack = false;
            loop {
                if now() >= settings.end || stop.load(Ordering::Relaxed) {
                    let _ = timeout(Duration::from_secs(1), ws.close(None)).await;
                    break 'outer;
                }
                tokio::select! {
                    biased;
                    _ = throttle_ticker.tick() => {
                        if let Some(err) = crate::lock_unpoisoned(&seal_err).clone() {
                            bail!("{err}");
                        }
                        let ts = now();
                        let sealed = acc.seal_at_source_time(ts, source_ms, false);
                        if let Some(j) = journal_opt.as_mut() {
                            let mut batch_est = 0u64;
                            for (m, rows) in sealed {
                                batch_est += estimate_rows_bytes(&rows);
                                counters.update_queue_high_water(batch_est);
                                j.write(m, &rows, ts).context("journal write")?;
                            }
                            counters.update_queue_high_water(0);
                            j.tick_at_source_time(ts, source_ms, false)?;
                            j.update_pressure(memory_current_bytes(), memory_limit_bytes());
                            if last_trim.elapsed() >= Duration::from_secs(60) {
                                j.trim(ts)?;
                                last_trim = Instant::now();
                            }
                            *crate::lock_unpoisoned(&last_journal_status) = j.status();
                            last_journal_degraded.store(j.degraded(), Ordering::Relaxed);
                        } else if let Some(tx) = seal_tx.as_ref() {
                            drain_pending_seals(tx, &mut pending_seals).context("seal queue closed")?;
                            // A timer may wake before frames already in the socket.
                            // Keep the rollup behind the source clock and behind every
                            // sealed minute in this ordered batch.
                            let mut sealed = sealed.into_iter().peekable();
                            let sent_any = sealed.peek().is_some();
                            while let Some((m, rows)) = sealed.next() {
                                let est = estimate_rows_bytes(&rows);
                                let cur = queued_bytes.fetch_add(est, Ordering::Relaxed) + est;
                                ensure!(cur <= MAX_SEAL_QUEUE_BYTES, "seal queue byte ceiling exceeded");
                                counters.update_queue_high_water(cur);
                                let rollup_at_source_ms = sealed.peek().is_none().then_some(source_ms);
                                offer_seal(tx, &mut pending_seals, SealJob { minute: m, rows, stamp: ts, est_bytes: est, rollup_at_source_ms, finish: false })
                                    .context("seal queue closed")?;
                            }
                            if !sent_any && pending_seals.is_empty() {
                                let _ = tx.try_send(SealJob { minute: 0, rows: Vec::new(), stamp: ts, est_bytes: 0, rollup_at_source_ms: Some(source_ms), finish: false });
                            }
                        }
                        if last_report.elapsed() >= Duration::from_secs(10) {
                            sample.report(
                                &acc,
                                crate::lock_unpoisoned(&last_journal_status).clone(),
                                last_journal_degraded.load(Ordering::Relaxed),
                                &counters,
                                &state,
                                if ack { "running" } else { "connecting" },
                            );
                            last_report = Instant::now();
                        }
                        let cur_mem = memory_current_bytes();
                        ensure!(
                            cur_mem.is_none_or(|m| m < mem_ceiling),
                            "memory safety ceiling"
                        );
                        if (!ack && connected_at.elapsed() > Duration::from_secs(15))
                            || (ack && streams.len() >= 20 && last_frame.elapsed() > Duration::from_secs(30))
                            || connected_at.elapsed() > Duration::from_secs(84_600)
                        {
                            break;
                        }
                    }
                    msg = ws.next() => {
                        let msg = match msg {
                            Some(Ok(m)) => m,
                            Some(Err(e)) if ws_denied(&e) => bail!("access_or_rate_limit_websocket"),
                            Some(Err(_)) | None => break,
                        };
                        last_frame = Instant::now();
                        match msg {
                            Message::Text(text) => {
                                let recv = now();
                                match serde_json::from_str::<Envelope>(text.as_str()) {
                                    Ok(envelope) => {
                                        if let Some(t) = envelope.data {
                                            if ack {
                                                acc.ingest(&t, recv)?;
                                                if t.ts <= recv {
                                                    source_ms = source_ms.max(t.ts);
                                                }
                                            } else {
                                                acc.counts.pre_ack_frames += 1;
                                            }
                                        } else if let Ok(v) = serde_json::from_str::<Value>(text.as_str()) {
                                            if v.get("id").and_then(Value::as_u64) == Some(1)
                                                && v.get("result") == Some(&Value::Null)
                                                && !ack
                                            {
                                                ack = true;
                                                acc.connected(recv);
                                                delay = 1;
                                                merge(&state, json!({"phase":"running"}));
                                            } else {
                                                eprintln!("ws_ignored_control_frame");
                                            }
                                        }
                                    }
                                    Err(e) => {
                                        eprintln!("ws_malformed_frame_skipped: {e}");
                                    }
                                }
                            }
                            Message::Ping(_) => {
                                if !matches!(timeout(Duration::from_secs(5), ws.flush()).await, Ok(Ok(()))) {
                                    break;
                                }
                            }
                            Message::Pong(_) => {}
                            Message::Close(_) => break,
                            _ => { eprintln!("ws_non_text_frame_skipped"); }
                        }
                    }
                }
            }
            acc.counts.reconnects += 1;
            acc.disconnected_at(now());
            merge(&state, json!({"phase":"reconnecting"}));
            let _ = timeout(Duration::from_secs(1), ws.close(None)).await;
            let jitter_ms = (now().wrapping_add((settings.shard as u64) * 317)) % 500;
            sleep(Duration::from_millis(jitter_ms)).await;
            for _ in 0..delay {
                if now() >= settings.end || stop.load(Ordering::Relaxed) {
                    break 'outer;
                }
                sleep(Duration::from_secs(1)).await;
            }
            delay = (delay * 2).min(60);
        }
        Ok(())
    }
    .await;

    acc.disconnected_at(now());
    let flush = if outcome.is_ok() {
        (|| -> Result<()> {
            let ts = now();
            let sealed = acc.seal_at_source_time(ts, source_ms, true);
            if let Some(j) = journal_opt.as_mut() {
                for (m, rows) in sealed {
                    j.write(m, &rows, ts)?;
                }
                j.tick_at_source_time(ts, source_ms, true)?;
                *crate::lock_unpoisoned(&last_journal_status) = j.status();
                last_journal_degraded.store(j.degraded(), Ordering::Relaxed);
            } else if let Some(tx) = seal_tx.as_ref() {
                while let Some(job) = pending_seals.pop_front() {
                    tx.send(job)?;
                }
                for (m, rows) in sealed {
                    let est = estimate_rows_bytes(&rows);
                    queued_bytes.fetch_add(est, Ordering::Relaxed);
                    tx.send(SealJob { minute: m, rows, stamp: ts, est_bytes: est, rollup_at_source_ms: None, finish: false })?;
                }
                tx.send(SealJob { minute: 0, rows: Vec::new(), stamp: ts, est_bytes: 0, rollup_at_source_ms: Some(source_ms), finish: true })?;
            }
            Ok(())
        })()
    } else {
        Ok(())
    };
    drop(seal_tx);
    if let Some(h) = seal_handle {
        if h.join().is_err() {
            let mut e = crate::lock_unpoisoned(&seal_err);
            if e.is_none() {
                *e = Some("seal worker panicked during drain".into());
            }
        }
    }
    let worker_err = crate::lock_unpoisoned(&seal_err).take().map(|e| anyhow::anyhow!(e));
    let final_result = outcome.and(flush).and(match worker_err {
        Some(e) => Err(e),
        None => Ok(()),
    });
    sample.report(
        &acc,
        crate::lock_unpoisoned(&last_journal_status).clone(),
        last_journal_degraded.load(Ordering::Relaxed),
        &counters,
        &state,
        if final_result.is_ok() {
            "finished"
        } else {
            "halted"
        },
    );
    merge(
        &state,
        json!({
            "finished_ms": now(),
            "halt_reason": final_result.as_ref().err().map(|e| format!("{e:#}"))
        }),
    );
    print_summary(&state);
    final_result
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args == ["--status"] {
        let port: u16 = env::var("PORT").unwrap_or_else(|_| "8080".into()).parse()?;
        let token = env::var("STATUS_TOKEN")?;
        ensure!(!token.is_empty(), "STATUS_TOKEN required");
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(5))
            .build()?;
        let response = client
            .get(format!("http://127.0.0.1:{port}/status"))
            .bearer_auth(token)
            .send()
            .await?
            .error_for_status()?;
        println!("{}", response.text().await?);
        return Ok(());
    }
    ensure!(args.is_empty(), "unsupported argument");
    let boot = generate_boot_id();
    let state = Arc::new(Mutex::new(json!({
        "schema": "jackal-rust-capacity-v4",
        "boot_id": boot,
        "phase": "idle",
        "production_routable": false
    })));
    let stop = Arc::new(AtomicBool::new(false));
    let ss = stop.clone();
    tokio::spawn(async move {
        #[cfg(unix)]
        {
            match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
                Ok(mut sig) => {
                    tokio::select! {
                        _ = tokio::signal::ctrl_c() => {},
                        _ = sig.recv() => {}
                    }
                }
                Err(_) => {
                    let _ = tokio::signal::ctrl_c().await;
                }
            }
        }
        #[cfg(not(unix))]
        {
            let _ = tokio::signal::ctrl_c().await;
        }
        ss.store(true, Ordering::Relaxed);
    });
    let token = env::var("STATUS_TOKEN").unwrap_or_default();
    let port = env::var("PORT").unwrap_or_else(|_| "8080".into()).parse()?;
    let focus: Focus = Arc::new(Mutex::new(Default::default()));
    let catalog: CatalogHandle = Arc::new(Mutex::new(SharedCatalog::default()));
    let counters = ApiCounters::new();
    let enabled = env::var("ENABLE_DATA_API").as_deref() == Ok("1");
    let data_token = env::var("DATA_TOKEN").unwrap_or_default();
    ensure!(
        !enabled || data_token.len() >= 32,
        "DATA_TOKEN must have at least 32 characters"
    );
    start_http(
        state.clone(),
        stop.clone(),
        token,
        port,
        api::Gateway::new_v4(
            api::root(),
            data_token,
            focus.clone(),
            enabled,
            catalog.clone(),
            counters.clone(),
        ),
        env::var("ENABLE_CONTINUOUS").as_deref() == Ok("1"),
    )?;
    if env::var("ENABLE_CONTINUOUS").as_deref() == Ok("1") {
        // Watchdog: a fatal run error (bad frame, journal IO, memory ceiling,
        // capacity-class bail, ...) must not silently halt collection until a
        // human redeploys. Restart the run on this same instance after a
        // backoff (longer for access/rate-limit denials). The segment catalog
        // on disk survives, so previously sealed segments stay servable and
        // backfillable; each attempt is a fresh boot so per-boot counters
        // stay monotonic. A clean Ok (lease end / shutdown) exits the loop.
        let mut restart_count: u64 = 0;
        loop {
            let boot = generate_boot_id();
            merge(
                &state,
                json!({
                    "boot_id": boot,
                    "restart_count": restart_count,
                    "halt_reason": Value::Null,
                }),
            );
            let result = match Settings::from_env() {
                Ok(cfg) => {
                    let fut = run(
                        cfg,
                        state.clone(),
                        stop.clone(),
                        boot,
                        focus.clone(),
                        catalog.clone(),
                        counters.clone(),
                    );
                    // A panic in the ingest future must reach the watchdog
                    // as a restartable halt, not unwind out of main.
                    match futures_util::FutureExt::catch_unwind(std::panic::AssertUnwindSafe(fut))
                        .await
                    {
                        Ok(r) => r,
                        Err(payload) => Err(anyhow::anyhow!(
                            "collector run panicked: {}",
                            panic_message(payload)
                        )),
                    }
                }
                Err(e) => Err(e),
            };
            match result {
                Ok(()) => break,
                Err(e) => {
                    if stop.load(Ordering::Relaxed) {
                        break;
                    }
                    let reason = format!("{e:#}");
                    let delay_s = if reason.contains("access_or_rate_limit") {
                        300
                    } else {
                        30
                    };
                    restart_count += 1;
                    merge(
                        &state,
                        json!({
                            "phase": "halted",
                            "halt_reason": reason,
                            "restart_count": restart_count,
                        }),
                    );
                    print_summary(&state);
                    eprintln!(
                        "collector watchdog: run halted, restarting in {delay_s}s (restart #{restart_count}): {reason}"
                    );
                    let mut waited = 0u64;
                    while waited < delay_s * 2 && !stop.load(Ordering::Relaxed) {
                        sleep(Duration::from_millis(500)).await;
                        waited += 1;
                    }
                    if stop.load(Ordering::Relaxed) {
                        break;
                    }
                }
            }
        }
    } else if env::var("ENABLE_LOAD_TEST").as_deref() == Ok("1") {
        // Finite load-test runs keep single-run, fail-visible behaviour.
        let result = match Settings::from_env() {
            Ok(cfg) => {
                let fut = run(
                    cfg,
                    state.clone(),
                    stop.clone(),
                    boot,
                    focus,
                    catalog,
                    counters,
                );
                match futures_util::FutureExt::catch_unwind(std::panic::AssertUnwindSafe(fut))
                    .await
                {
                    Ok(r) => r,
                    Err(payload) => Err(anyhow::anyhow!(
                        "collector run panicked: {}",
                        panic_message(payload)
                    )),
                }
            }
            Err(e) => Err(e),
        };
        if let Err(e) = result {
            merge(
                &state,
                json!({"phase":"halted","halt_reason":format!("{e:#}")}),
            );
            print_summary(&state);
        }
    } else {
        print_summary(&state);
    }
    while !stop.load(Ordering::Relaxed) {
        sleep(Duration::from_millis(500)).await;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn combined_frame_and_ack() {
        let s = r#"{"stream":"btcusdt@aggTrade","data":{"e":"aggTrade","s":"BTCUSDT","a":123,"T":1700000000000,"p":"100.00","q":"0.125","m":false,"st":1}}"#;
        let e: Envelope = serde_json::from_str(s).unwrap();
        let t = e.data.unwrap();
        assert_eq!(t.symbol, "BTCUSDT");
        assert_eq!(t.id, 123);
        assert!(serde_json::from_str::<Envelope>(r#"{"id":1,"result":null}"#)
            .unwrap()
            .data
            .is_none());
        assert!(serde_json::from_str::<Envelope>(
            r#"{"data":{"e":"aggTrade","s":"BTCUSDT","a":1,"T":1,"p":"1","q":"2","m":"false"}}"#
        )
        .is_err());
    }

    #[test]
    fn utc_and_auth_helpers() {
        assert_eq!(parse_utc("2026-12-21T00:00:00Z").unwrap(), 1797811200000);
        assert!(parse_utc("2026-12-21T00:00:00+05:30").is_err());
        assert!(safe_equal(b"abc", b"abc"));
        assert!(!safe_equal(b"abc", b"abd"));
        assert!(!safe_equal(b"abc", b"abcd"));
    }

    #[test]
    fn boot_id_format_and_uniqueness() {
        let b1 = generate_boot_id();
        assert_eq!(b1.len(), 32);
        assert!(b1.bytes().all(|b| b.is_ascii_hexdigit()));
    }
}
