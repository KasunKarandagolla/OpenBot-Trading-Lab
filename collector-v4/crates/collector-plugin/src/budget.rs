//! Persistent rolling 24-hour bandwidth accounting (includes retries, headers, and failures)
//! plus optional atomic cross-process shared-ledger coordination (`bandwidth_ledger.sqlite3`)
//! matching Python `shared_evidence.DailyBandwidthLedger`'s `budget_reservations` schema.

use crate::config::{BandwidthPolicy, DAY_MS};
use anyhow::{Context, Result};
use rusqlite::{params, Connection, TransactionBehavior};
use serde::Serialize;
use std::{
    path::Path,
    sync::atomic::{AtomicU64, Ordering},
};

pub const DEFAULT_SHARED_RESERVATION_TTL_MS: u64 = 120_000;
pub const MAX_SHARED_RETENTION_DAYS: u64 = 30;
static SHARED_RES_SEQ: AtomicU64 = AtomicU64::new(1);

#[derive(Clone, Debug, Serialize)]
pub struct BudgetSnapshot {
    pub used_24h_bytes: u64,
    pub failed_24h_bytes: u64,
    pub tx_24h_bytes: u64,
    pub rx_24h_bytes: u64,
    pub soft_limit_bytes: u64,
    pub hard_limit_bytes: u64,
    pub remaining_hard_bytes: u64,
    pub soft_exceeded: bool,
    pub hard_exceeded: bool,
    pub unmetered_mode: bool,
}

#[derive(Clone, Debug)]
pub struct SharedReservation {
    pub reservation_id: String,
    pub ledger_path: String,
    pub reserved_bytes: u64,
    pub is_live_core: bool,
}

#[allow(clippy::too_many_arguments)]
pub fn record_transfer(
    conn: &Connection,
    ts_ms: u64,
    shard: u8,
    endpoint: &str,
    tx_bytes: u64,
    rx_bytes: u64,
    succeeded: bool,
    http_status: Option<u16>,
    note: Option<&str>,
) -> Result<()> {
    conn.execute(
        "INSERT INTO bandwidth_journal(ts_ms, shard, endpoint, tx_bytes, rx_bytes, succeeded, http_status, note)
         VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
        params![
            ts_ms as i64,
            shard as i64,
            endpoint,
            tx_bytes as i64,
            rx_bytes as i64,
            if succeeded { 1i64 } else { 0i64 },
            http_status.map(|s| s as i64),
            note
        ],
    )?;
    Ok(())
}

pub fn snapshot(conn: &Connection, policy: &BandwidthPolicy, now_ms: u64) -> Result<BudgetSnapshot> {
    let since = now_ms.saturating_sub(DAY_MS);
    let (tx, rx, failed): (i64, i64, i64) = conn.query_row(
        "SELECT COALESCE(SUM(tx_bytes),0), COALESCE(SUM(rx_bytes),0),
                COALESCE(SUM(CASE WHEN succeeded=0 THEN tx_bytes+rx_bytes ELSE 0 END),0)
         FROM bandwidth_journal WHERE ts_ms BETWEEN ?1 AND ?2",
        params![since as i64, now_ms as i64],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    let tx_u = tx.max(0) as u64;
    let rx_u = rx.max(0) as u64;
    let used = tx_u.saturating_add(rx_u);
    let (soft, hard) = effective_limits(policy);
    Ok(BudgetSnapshot {
        used_24h_bytes: used,
        failed_24h_bytes: failed.max(0) as u64,
        tx_24h_bytes: tx_u,
        rx_24h_bytes: rx_u,
        soft_limit_bytes: soft,
        hard_limit_bytes: hard,
        remaining_hard_bytes: hard.saturating_sub(used),
        soft_exceeded: used >= soft,
        hard_exceeded: used >= hard,
        unmetered_mode: policy.unmetered_catchup_enabled,
    })
}

fn effective_limits(policy: &BandwidthPolicy) -> (u64, u64) {
    let hard = if policy.unmetered_catchup_enabled {
        policy.unmetered_hard_bytes_24h
    } else {
        policy.hard_bytes_24h
    };
    let soft = if policy.unmetered_catchup_enabled {
        hard.saturating_mul(9) / 10
    } else {
        policy.soft_bytes_24h
    };
    (soft, hard)
}

fn open_shared_ledger(path: &Path) -> Result<Connection> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent)?;
        }
    }
    let conn = Connection::open(path)
        .with_context(|| format!("open shared budget ledger {}", path.display()))?;
    conn.pragma_update(None, "journal_mode", "WAL")?;
    conn.pragma_update(None, "busy_timeout", 5_000)?;
    conn.execute_batch(
        "CREATE TABLE IF NOT EXISTS bandwidth_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts_ms INTEGER NOT NULL,
            day_utc TEXT NOT NULL,
            source TEXT NOT NULL,
            run_id TEXT,
            dedup_key TEXT UNIQUE,
            bytes_rx INTEGER,
            bytes_tx INTEGER,
            bytes_basis TEXT NOT NULL,
            transport TEXT,
            direction_scope TEXT,
            window_ms INTEGER,
            note TEXT,
            component TEXT,
            symbol TEXT,
            endpoint TEXT,
            attempts INTEGER,
            responses INTEGER,
            wire_bytes_rx INTEGER,
            wire_bytes_tx INTEGER,
            http_status INTEGER,
            request_weight INTEGER,
            error_kind TEXT,
            failed_bytes INTEGER,
            protocol_overhead_bytes INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_bw_ts_source ON bandwidth_events(ts_ms, source);
        CREATE TABLE IF NOT EXISTS budget_reservations (
            reservation_id TEXT PRIMARY KEY,
            producer TEXT NOT NULL,
            priority TEXT NOT NULL,
            reserved_bytes INTEGER NOT NULL CHECK(reserved_bytes >= 0),
            actual_bytes INTEGER CHECK(actual_bytes IS NULL OR actual_bytes >= 0),
            actual_rx_bytes INTEGER CHECK(actual_rx_bytes IS NULL OR actual_rx_bytes >= 0),
            actual_tx_bytes INTEGER CHECK(actual_tx_bytes IS NULL OR actual_tx_bytes >= 0),
            failed_bytes INTEGER NOT NULL DEFAULT 0 CHECK(failed_bytes >= 0),
            protocol_overhead_bytes INTEGER NOT NULL DEFAULT 0 CHECK(protocol_overhead_bytes >= 0),
            created_ms INTEGER NOT NULL,
            expires_ms INTEGER NOT NULL,
            reconciled_ms INTEGER,
            status TEXT NOT NULL,
            recorded_in_events INTEGER NOT NULL DEFAULT 0,
            endpoint TEXT,
            pid INTEGER,
            note TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_budget_res_status_exp ON budget_reservations(status, expires_ms);
        CREATE INDEX IF NOT EXISTS idx_budget_res_created ON budget_reservations(created_ms);
        CREATE INDEX IF NOT EXISTS idx_budget_res_producer_status ON budget_reservations(producer, status);",
    )?;
    Ok(conn)
}

fn query_shared_non_collector_and_active(
    shared_conn: &Connection,
    since_ms: u64,
    now_ms: u64,
) -> Result<(u64, u64, u64)> {
    // Completed non-collector measured events in rolling 24h (zero double-counting with collector bandwidth_journal).
    let native_ev: i64 = shared_conn.query_row(
        "SELECT COALESCE(SUM(COALESCE(bytes_rx,0)+COALESCE(bytes_tx,0)),0)
         FROM bandwidth_events
         WHERE source='native' AND bytes_basis='measured' AND ts_ms BETWEEN ?1 AND ?2",
        params![since_ms as i64, now_ms as i64],
        |r| r.get(0),
    )?;
    // Unlogged non-collector reconciled reservations + active non-expired reservations across ALL producers.
    let (reconciled_unlogged, active_reserved, shared_failed): (i64, i64, i64) = shared_conn.query_row(
        "SELECT
            COALESCE(SUM(CASE WHEN status='reconciled' AND recorded_in_events=0 AND producer!='collector'
                              AND COALESCE(reconciled_ms, created_ms) BETWEEN ?1 AND ?2
                         THEN COALESCE(actual_bytes,0) ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN status='active' AND expires_ms > ?2 THEN reserved_bytes ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN status='reconciled' AND recorded_in_events=0
                              AND COALESCE(reconciled_ms, created_ms) BETWEEN ?1 AND ?2
                         THEN failed_bytes ELSE 0 END), 0)
         FROM budget_reservations",
        params![since_ms as i64, now_ms as i64],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )?;
    let non_collector = (native_ev.max(0) as u64).saturating_add(reconciled_unlogged.max(0) as u64);
    Ok((non_collector, active_reserved.max(0) as u64, shared_failed.max(0) as u64))
}

/// Rolling 24h budget snapshot incorporating both `collector_v4.sqlite3::bandwidth_journal`
/// and (when `shared_budget_ledger_path` is configured) Python's `bandwidth_ledger.sqlite3`
/// without double-counting.
pub fn shared_snapshot(
    collector_conn: &Connection,
    policy: &BandwidthPolicy,
    now_ms: u64,
) -> Result<BudgetSnapshot> {
    let mut snap = snapshot(collector_conn, policy, now_ms)?;
    let Some(ref raw_path) = policy.shared_budget_ledger_path else {
        return Ok(snap);
    };
    if raw_path.trim().is_empty() {
        return Ok(snap);
    }
    let shared_conn = open_shared_ledger(Path::new(raw_path))?;
    let since = now_ms.saturating_sub(DAY_MS);
    let (non_collector, active_res, shared_failed) =
        query_shared_non_collector_and_active(&shared_conn, since, now_ms)?;
    let total_used = snap
        .used_24h_bytes
        .saturating_add(non_collector)
        .saturating_add(active_res);
    snap.used_24h_bytes = total_used;
    snap.failed_24h_bytes = snap.failed_24h_bytes.saturating_add(shared_failed);
    snap.remaining_hard_bytes = snap.hard_limit_bytes.saturating_sub(total_used);
    snap.soft_exceeded = total_used >= snap.soft_limit_bytes;
    snap.hard_exceeded = total_used >= snap.hard_limit_bytes;
    Ok(snap)
}

/// Atomically reserve capacity in the shared `bandwidth_ledger.sqlite3::budget_reservations`
/// table under `BEGIN IMMEDIATE` before Collector dispatches an HTTP request.
/// Returns `Ok(None)` when denied by shared soft/hard ceiling (or when shared ledger is unconfigured).
pub fn try_reserve_shared(
    collector_conn: &Connection,
    policy: &BandwidthPolicy,
    is_live_core: bool,
    bytes_est: u64,
    endpoint: &str,
    now_ms: u64,
    ttl_ms: u64,
) -> Result<Option<SharedReservation>> {
    let Some(ref raw_path) = policy.shared_budget_ledger_path else {
        return Ok(None);
    };
    if raw_path.trim().is_empty() {
        return Ok(None);
    }
    let (soft, hard) = effective_limits(policy);
    let normal_limit = soft.min(hard.saturating_sub(policy.core_reserve_bytes));

    let mut shared_conn = open_shared_ledger(Path::new(raw_path))?;
    let tx = shared_conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    // Reconciliation commits to the shared store only after journaling the transfer.
    // Holding the shared lock first prevents a gap between the two reads.
    let observed_ms = crate::sync::now_ms();
    let accounting_ms = if observed_ms > now_ms && observed_ms - now_ms <= 1_000 {
        observed_ms
    } else {
        now_ms
    };
    let since = now_ms.saturating_sub(DAY_MS);
    let local_snap = snapshot(collector_conn, policy, accounting_ms)?;
    // Reclaim leaked/crashed reservations past TTL.
    tx.execute(
        "UPDATE budget_reservations SET status='expired', reconciled_ms=?1
         WHERE status='active' AND expires_ms <= ?1",
        params![now_ms as i64],
    )?;
    // Enforce <=30-day retention pruning on aged completed/expired reservation rows.
    let ret_cutoff = now_ms.saturating_sub(MAX_SHARED_RETENTION_DAYS * DAY_MS);
    tx.execute(
        "DELETE FROM budget_reservations
         WHERE created_ms < ?1 AND (status != 'active' OR expires_ms <= ?2)",
        params![ret_cutoff as i64, now_ms as i64],
    )?;

    let (non_collector, active_res, _) = query_shared_non_collector_and_active(&tx, since, accounting_ms)?;
    let used = local_snap
        .used_24h_bytes
        .saturating_add(non_collector)
        .saturating_add(active_res);
    let projected = used.saturating_add(bytes_est);
    let allowed = if is_live_core {
        used < hard && projected <= hard
    } else {
        used < normal_limit && projected <= normal_limit
    };
    if !allowed {
        tx.commit()?;
        return Ok(None);
    }

    let seq = SHARED_RES_SEQ.fetch_add(1, Ordering::Relaxed);
    let res_id = format!("res-collector-{}-{}-{seq}", now_ms, std::process::id());
    let priority = if is_live_core { "critical" } else { "normal" };
    let expires_ms = now_ms.saturating_add(ttl_ms.max(1_000));
    tx.execute(
        "INSERT INTO budget_reservations (
            reservation_id, producer, priority, reserved_bytes, actual_bytes,
            actual_rx_bytes, actual_tx_bytes, failed_bytes, protocol_overhead_bytes,
            created_ms, expires_ms, reconciled_ms, status, recorded_in_events,
            endpoint, pid, note
         ) VALUES (?1, 'collector', ?2, ?3, NULL, NULL, NULL, 0, 0, ?4, ?5, NULL, 'active', 0, ?6, ?7, 'collector_plugin_v1')",
        params![
            &res_id,
            priority,
            bytes_est as i64,
            now_ms as i64,
            expires_ms as i64,
            endpoint,
            std::process::id() as i64,
        ],
    )?;
    tx.commit()?;
    Ok(Some(SharedReservation {
        reservation_id: res_id,
        ledger_path: raw_path.clone(),
        reserved_bytes: bytes_est,
        is_live_core,
    }))
}

/// Reconcile a Collector reservation after `record_transfer()` has attempted to commit to `bandwidth_journal`.
/// Sets `recorded_in_events=1` ONLY when `recorded_in_journal` is true so bytes are never lost or double-counted!
#[allow(clippy::too_many_arguments)]
pub fn reconcile_shared_detailed(
    res: &SharedReservation,
    tx_bytes: u64,
    rx_bytes: u64,
    succeeded: bool,
    protocol_overhead_bytes: u64,
    recorded_in_journal: bool,
    note: Option<&str>,
    now_ms: u64,
) -> Result<()> {
    let mut shared_conn = open_shared_ledger(Path::new(&res.ledger_path))?;
    let tx = shared_conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let actual = tx_bytes.saturating_add(rx_bytes);
    let failed = if succeeded { 0 } else { actual };
    let note_val = note.unwrap_or("collector_plugin_v1");
    tx.execute(
        "UPDATE budget_reservations
         SET status='reconciled', actual_bytes=?1, actual_rx_bytes=?2, actual_tx_bytes=?3,
             failed_bytes=?4, protocol_overhead_bytes=?5, reconciled_ms=?6,
             recorded_in_events=?7, note=?8
         WHERE reservation_id=?9",
        params![
            actual as i64,
            rx_bytes as i64,
            tx_bytes as i64,
            failed as i64,
            protocol_overhead_bytes as i64,
            now_ms as i64,
            i64::from(recorded_in_journal),
            note_val,
            &res.reservation_id,
        ],
    )?;
    tx.commit()?;
    Ok(())
}

/// Reconcile a Collector reservation after `record_transfer()` has committed to `bandwidth_journal`.
/// Sets `recorded_in_events=1` so neither Rust nor Python double-counts Collector bytes!
pub fn reconcile_shared(
    res: &SharedReservation,
    tx_bytes: u64,
    rx_bytes: u64,
    succeeded: bool,
    now_ms: u64,
) -> Result<()> {
    reconcile_shared_detailed(res, tx_bytes, rx_bytes, succeeded, 0, true, None, now_ms)
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct ReservationSummary {
    pub count: u64,
    pub total_reserved_bytes: u64,
    pub total_actual_bytes: u64,
    pub active_reserved_bytes: u64,
    pub active_count: u64,
    pub expired_count: u64,
    pub oversubscribed_count: u64,
}

pub fn reservation_summary(policy: &BandwidthPolicy, now_ms: u64) -> Result<ReservationSummary> {
    let Some(ref raw_path) = policy.shared_budget_ledger_path else {
        return Ok(ReservationSummary::default());
    };
    if raw_path.trim().is_empty() {
        return Ok(ReservationSummary::default());
    }
    let shared_conn = open_shared_ledger(Path::new(raw_path))?;
    let (cnt, sum_res, sum_act, act_res, act_cnt, exp_cnt, over_cnt): (
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
    ) = shared_conn.query_row(
        "SELECT
            COUNT(*),
            COALESCE(SUM(reserved_bytes), 0),
            COALESCE(SUM(COALESCE(actual_bytes, 0)), 0),
            COALESCE(SUM(CASE WHEN status='active' AND expires_ms > ?1 THEN reserved_bytes ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN status='active' AND expires_ms > ?1 THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN status='expired' THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN actual_bytes IS NOT NULL AND actual_bytes > reserved_bytes THEN 1 ELSE 0 END), 0)
         FROM budget_reservations",
        params![now_ms as i64],
        |r| {
            Ok((
                r.get(0)?,
                r.get(1)?,
                r.get(2)?,
                r.get(3)?,
                r.get(4)?,
                r.get(5)?,
                r.get(6)?,
            ))
        },
    )?;
    Ok(ReservationSummary {
        count: cnt.max(0) as u64,
        total_reserved_bytes: sum_res.max(0) as u64,
        total_actual_bytes: sum_act.max(0) as u64,
        active_reserved_bytes: act_res.max(0) as u64,
        active_count: act_cnt.max(0) as u64,
        expired_count: exp_cnt.max(0) as u64,
        oversubscribed_count: over_cnt.max(0) as u64,
    })
}

/// Decide maximum payload bytes permissible for the next request.
/// Reserves `core_reserve_bytes` against backfill/optional requests so live core always has room.
pub fn max_allowed_payload(snap: &BudgetSnapshot, is_live_core: bool, core_reserve_bytes: u64) -> Option<u64> {
    if snap.hard_exceeded {
        return None;
    }
    let est_overhead = 64 * 1024u64;
    if is_live_core {
        let avail = snap.remaining_hard_bytes.saturating_sub(est_overhead);
        if avail < 32 * 1024 {
            None
        } else {
            Some(avail)
        }
    } else {
        if snap.soft_exceeded {
            return None;
        }
        let avail = snap
            .remaining_hard_bytes
            .saturating_sub(core_reserve_bytes)
            .saturating_sub(est_overhead);
        if avail < 64 * 1024 {
            None
        } else {
            Some(avail)
        }
    }
}

#[cfg(test)]
mod shared_budget_tests {
    use super::*;
    use crate::db::PluginDb;

    fn temp_path(tag: &str) -> std::path::PathBuf {
        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        std::env::temp_dir().join(format!("jackal-budget-{tag}-{}-{nonce}.sqlite3", std::process::id()))
    }

    #[test]
    fn shared_budget_enforces_119mb_plus_20mb_burst_and_preserves_core_reserve() -> Result<()> {
        let col_path = temp_path("col");
        let shared_path = temp_path("shared");
        let now = 1_798_500_000_000u64;
        let db = PluginDb::open_writer(&col_path)?;

        // Seed 100 MB in Collector bandwidth_journal + 19 MB in Python bandwidth_events = 119 MB!
        record_transfer(&db.conn, now - 60_000, 0, "/v4/pull", 1_000_000, 99_000_000, true, Some(200), None)?;
        let shared_conn = open_shared_ledger(&shared_path)?;
        shared_conn.execute(
            "INSERT INTO bandwidth_events(ts_ms, day_utc, source, dedup_key, bytes_rx, bytes_tx, bytes_basis, transport)
             VALUES(?1, '2026-12-29', 'native', 'py-rest-1', 18000000, 1000000, 'measured', 'rest')",
            params![(now - 30_000) as i64],
        )?;
        drop(shared_conn);

        let mut pol = BandwidthPolicy::default();
        pol.shared_budget_ledger_path = Some(shared_path.to_string_lossy().into_owned());

        let snap = shared_snapshot(&db.conn, &pol, now)?;
        assert_eq!(snap.used_24h_bytes, 119_000_000);
        assert!(!snap.soft_exceeded);
        assert!(!snap.hard_exceeded);

        // 119 MB + 20 MB burst MUST be rejected for BOTH normal/backfill AND live_core (139 MB > 135 MB hard)!
        assert!(try_reserve_shared(&db.conn, &pol, false, 20_000_000, "/v4/pull", now, 60_000)?.is_none());
        assert!(try_reserve_shared(&db.conn, &pol, true, 20_000_000, "/v4/pull", now, 60_000)?.is_none());

        // 2 MB backfill crosses 120 MB soft -> rejected, while 2 MB live_core fits in 15 MB core reserve (121 MB <= 135 MB)!
        assert!(try_reserve_shared(&db.conn, &pol, false, 2_000_000, "/v4/pull", now, 60_000)?.is_none());
        let res = try_reserve_shared(&db.conn, &pol, true, 2_000_000, "/v4/pull", now, 60_000)?
            .expect("live core must be admitted into 15 MB core reserve");

        // While active, snapshot includes active 2 MB -> 121 MB (soft exceeded).
        let snap_mid = shared_snapshot(&db.conn, &pol, now + 1000)?;
        assert_eq!(snap_mid.used_24h_bytes, 121_000_000);
        assert!(snap_mid.soft_exceeded);
        assert!(!snap_mid.hard_exceeded);

        // Collector records actual 1.5 MB to bandwidth_journal and reconciles reservation -> ZERO double-counting!
        record_transfer(&db.conn, now + 1500, 0, "/v4/pull", 500_000, 1_000_000, true, Some(200), None)?;
        reconcile_shared(&res, 500_000, 1_000_000, true, now + 1500)?;
        let snap_after = shared_snapshot(&db.conn, &pol, now + 2000)?;
        assert_eq!(snap_after.used_24h_bytes, 120_500_000);

        drop(db);
        let _ = std::fs::remove_file(&col_path);
        let _ = std::fs::remove_file(&shared_path);
        Ok(())
    }

    #[test]
    fn shared_budget_reclaims_leaked_reservations_and_rolls_over_24h() -> Result<()> {
        let col_path = temp_path("col_ttl");
        let shared_path = temp_path("shared_ttl");
        let now = 1_798_500_000_000u64;
        let db = PluginDb::open_writer(&col_path)?;
        let mut pol = BandwidthPolicy::default();
        pol.shared_budget_ledger_path = Some(shared_path.to_string_lossy().into_owned());

        // Simulate a crashed process that leaked a 119 MB active reservation with 10s TTL.
        let leaked = try_reserve_shared(&db.conn, &pol, false, 119_000_000, "/v4/pull", now, 10_000)?
            .expect("initial 119 MB admitted");
        assert_eq!(leaked.reserved_bytes, 119_000_000);
        // Before expiry: 2 MB normal is blocked.
        assert!(try_reserve_shared(&db.conn, &pol, false, 2_000_000, "/v4/pull", now + 5_000, 10_000)?.is_none());
        // After TTL expiry: leaked reservation is reclaimed automatically and 2 MB normal succeeds!
        let recovered = try_reserve_shared(&db.conn, &pol, false, 2_000_000, "/v4/pull", now + 15_000, 10_000)?
            .expect("expired reservation must be reclaimed");
        reconcile_shared(&recovered, 100, 900, true, now + 16_000)?;

        // Rolling 24h rollover: 119 MB recorded at `now` expires completely at `now + DAY_MS + 1000`.
        record_transfer(&db.conn, now, 0, "/v4/pull", 0, 119_000_000, true, Some(200), None)?;
        assert!(try_reserve_shared(&db.conn, &pol, false, 2_000_000, "/v4/pull", now + 20_000, 10_000)?.is_none());
        let after_24h = try_reserve_shared(&db.conn, &pol, false, 2_000_000, "/v4/pull", now + DAY_MS + 1_000, 10_000)?;
        assert!(after_24h.is_some(), "rolling 24h expiry must restore normal admission");

        drop(db);
        let _ = std::fs::remove_file(&col_path);
        let _ = std::fs::remove_file(&shared_path);
        Ok(())
    }

    #[test]
    fn legacy_unconfigured_shared_ledger_preserves_exact_behavior_and_concurrent_contention() -> Result<()> {
        let col_path = temp_path("col_legacy");
        let shared_path = temp_path("shared_contend");
        let now = 1_798_500_000_000u64;
        let db = PluginDb::open_writer(&col_path)?;
        record_transfer(&db.conn, now - 10_000, 0, "/v4/pull", 1000, 999_000, true, Some(200), None)?;

        // Legacy config (`shared_budget_ledger_path: None`) behaves identically to standalone snapshot.
        let legacy_pol = BandwidthPolicy::default();
        assert!(legacy_pol.shared_budget_ledger_path.is_none());
        let snap_leg = shared_snapshot(&db.conn, &legacy_pol, now)?;
        assert_eq!(snap_leg.used_24h_bytes, 1_000_000);
        assert!(try_reserve_shared(&db.conn, &legacy_pol, true, 500_000, "/v4/pull", now, 60_000)?.is_none());

        // Concurrent multi-thread contention at 115 MB: two 4 MB normal contenders -> exactly ONE admitted, ONE rejected!
        record_transfer(&db.conn, now - 5_000, 1, "/v4/pull", 0, 114_000_000, true, Some(200), None)?;
        let mut shared_pol = BandwidthPolicy::default();
        shared_pol.shared_budget_ledger_path = Some(shared_path.to_string_lossy().into_owned());
        let _ = open_shared_ledger(&shared_path)?;

        let barrier = std::sync::Arc::new(std::sync::Barrier::new(2));
        let mut handles = Vec::new();
        for _ in 0..2 {
            let b = barrier.clone();
            let cp = col_path.clone();
            let p = shared_pol.clone();
            handles.push(std::thread::spawn(move || -> Result<bool> {
                let ro = PluginDb::open_readonly(&cp)?;
                b.wait();
                let res = try_reserve_shared(&ro.conn, &p, false, 4_000_000, "/v4/pull", now, 60_000)?;
                Ok(res.is_some())
            }));
        }
        let mut admitted = 0usize;
        for h in handles {
            if h.join().unwrap()? {
                admitted += 1;
            }
        }
        assert_eq!(admitted, 1, "BEGIN IMMEDIATE must admit exactly one 4 MB contender at 115 MB / 120 MB soft");

        drop(db);
        let _ = std::fs::remove_file(&col_path);
        let _ = std::fs::remove_file(&shared_path);
        Ok(())
    }
}
