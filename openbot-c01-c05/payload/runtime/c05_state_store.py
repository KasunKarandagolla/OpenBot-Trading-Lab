"""Architecture D persistent SQLite WAL state store for C05 (P05).

Non-negotiable correctness invariants enforced in code:
- Hard structural lock: `execution_authorized=False` everywhere (real trading disabled).
- Short-lived WAL connections (`PRAGMA busy_timeout=5000`, closed in `finally`).
- Immutable terminal states: `INVALIDATED`, `EXPIRED_ENTRY`, `CANCELLED`,
  `SUPERSEDED`, `SIM_CLOSED` can NEVER be resurrected.
- Open-position continuity across thesis forks: superseding a plan that owns an
  `OPEN` simulated position MUST explicitly transfer that position to a child
  plan or close it atomically — never leaving an open position orphaned.
- Cumulative exposure-lineage risk invariant:
  `realized_losses + incurred_net_costs + remaining_modeled_downside <= owner_authorized_risk_usd`.
  Realized gains do NOT silently replenish risk; involuntary breaches from
  adverse simulated execution are recorded without clipping and NEVER block
  protective reduction or exit.
- Transactional handover intake: a handover `bundle_id` is marked `CONSUMED`
  in the EXACT same SQLite transaction that persists its compiled plans.
- Compare-and-swap (CAS) revision checks on plan, regime, and cluster revisions.
- Atomic portfolio capacity reservations and global rolling 24h consultation
  budget with dedicated `P0` reserve (15-20% default).
"""
from __future__ import annotations

import copy
import json
import math
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from c04_refresh import (
    TERMINAL_REFRESH_OUTCOME_TOKENS,
    is_terminal_refresh_outcome,
)
import c05_decision_evidence as dec_ev_mod

DAY_MS = 86_400_000

TERMINAL_STATES = frozenset((
    'EXPIRED_ENTRY',
    'INVALIDATED',
    'CANCELLED',
    'SUPERSEDED',
    'SIM_CLOSED',
))

ACTIVE_PRE_ENTRY_STATES = frozenset((
    'ARMED',
    'CONDITION_SATISFIED',
    'ENTRY_ELIGIBLE',
    'SIM_ORDER_SUBMITTED',
    'SUSPENDED',
    'MONITOR_ONLY',
))

OPEN_POSITION_STATES = frozenset((
    'SIM_PARTIAL_FILL',
    'SIM_POSITION_OPEN',
    'SIM_PARTIAL_EXIT',
))

ALL_PLAN_STATES = TERMINAL_STATES | ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES

PROFILE_TIERS = ('sentinel', 'developing', 'active', 'decision_critical')

EPISTEMIC_CLASSES = frozenset((
    'observed_live_shadow_decision',
    'hypothetical_simulated_execution',
    'retrospective_offline_reconstruction',
))


# Canonical schema-aware nested sections shared across validation and persistence (WP1 1.01/1.02).
NESTED_PLAN_SECTIONS: Dict[str, Tuple[str, ...]] = {
    'entry_policy': ('elastic_tolerance', 'missed_move_cancel'),
    'stops_and_targets': (),
    'sizing_and_costs': (),
    'clocks': (),
    'market_dependency_profile': (),
    'worker_autonomy': (),
    'wake_triggers': (),
    'fallback_behavior': (),
}


def merge_plan_updates(
    base_plan: Dict[str, Any],
    updates: Dict[str, Any],
    *,
    drop_none_keys: bool = False,
    bump_dependency_revision: bool = False,
) -> Dict[str, Any]:
    """Schema-aware deep merge for C05 strategy plan mutations.

    Preserves unaffected sibling fields across all 8 nested sections and known
    nested sub-sections (`elastic_tolerance`, `missed_move_cancel`). Enforces
    monotonic `dependency_revision = existing + 1` when `market_dependency_profile`
    is updated and `bump_dependency_revision=True`.
    """
    merged = copy.deepcopy(base_plan)
    if not isinstance(updates, dict):
        return merged
    for uk, uv in updates.items():
        if uk in NESTED_PLAN_SECTIONS and isinstance(uv, dict) and isinstance(merged.get(uk), dict):
            base_sec = copy.deepcopy(merged[uk])
            existing_dep_rev = (
                int(base_sec.get('dependency_revision') or 1)
                if uk == 'market_dependency_profile' and not isinstance(base_sec.get('dependency_revision'), bool)
                else None
            )
            sub_keys = set(NESTED_PLAN_SECTIONS[uk])
            for sk, sv in uv.items():
                if sk in sub_keys and isinstance(sv, dict) and isinstance(base_sec.get(sk), dict):
                    sub_sec = copy.deepcopy(base_sec[sk])
                    for ssk, ssv in sv.items():
                        if drop_none_keys and ssv is None:
                            sub_sec.pop(ssk, None)
                        else:
                            sub_sec[ssk] = copy.deepcopy(ssv)
                    base_sec[sk] = sub_sec
                elif drop_none_keys and sv is None:
                    base_sec.pop(sk, None)
                else:
                    base_sec[sk] = copy.deepcopy(sv)
            if uk == 'market_dependency_profile' and bump_dependency_revision:
                base_sec['dependency_revision'] = int(existing_dep_rev or 1) + 1
            merged[uk] = base_sec
        elif uk == 'market_dependency_profile' and isinstance(uv, dict):
            new_dep = copy.deepcopy(uv)
            if bump_dependency_revision:
                existing_dep = merged.get('market_dependency_profile') if isinstance(merged.get('market_dependency_profile'), dict) else {}
                existing_dep_rev = int(existing_dep.get('dependency_revision') or 1) if not isinstance(existing_dep.get('dependency_revision'), bool) else 1
                new_dep['dependency_revision'] = existing_dep_rev + 1
            merged[uk] = new_dep
        else:
            merged[uk] = copy.deepcopy(uv)
    return merged


class C05StateError(ValueError):
    """Raised on contract, revision, continuity, risk, or terminal-state violations."""


class TerminalStateError(C05StateError):
    """Raised when attempting to resurrect or mutate an immutable terminal plan."""


class RevisionConflictError(C05StateError):
    """Raised on compare-and-swap revision mismatch."""


class RiskInvariantError(C05StateError):
    """Raised when a discretionary revision breaches cumulative lineage or portfolio risk."""


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def extract_thread_id_from_meta(*sources: Optional[Dict[str, Any]]) -> Optional[str]:
    """Extract a real host-supplied thread_id without fabricating one (RC5 D-19)."""
    keys = ('thread_id', 'threadId', 'conversation_id', 'conversationId')
    for src in sources:
        if not isinstance(src, dict):
            continue
        for k in keys:
            val = src.get(k)
            if isinstance(val, str):
                cleaned = val.strip()
                if cleaned:
                    return cleaned
        nested = src.get('shared_c05_thread')
        if isinstance(nested, dict):
            val = nested.get('thread_id')
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _now_ms() -> int:
    return int(time.time() * 1000)


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    bundle_id TEXT NOT NULL,
    parent_plan_id TEXT,
    exposure_lineage_id TEXT NOT NULL,
    plan_revision INTEGER NOT NULL DEFAULT 1,
    symbol TEXT NOT NULL,
    direction TEXT,
    cluster_id TEXT,
    conflict_group TEXT,
    state TEXT NOT NULL,
    profile_tier TEXT NOT NULL DEFAULT 'sentinel',
    thesis_change_reason TEXT,
    owner_authorized_risk_usd REAL NOT NULL DEFAULT 0.0,
    regime_revision_seen INTEGER NOT NULL DEFAULT 0,
    cluster_revision_seen INTEGER NOT NULL DEFAULT 0,
    plan_json TEXT NOT NULL,
    dependency_json TEXT NOT NULL,
    decision_ledger_json TEXT NOT NULL DEFAULT '[]',
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plans_state ON plans(state);
CREATE INDEX IF NOT EXISTS idx_plans_symbol ON plans(symbol);
CREATE INDEX IF NOT EXISTS idx_plans_lineage ON plans(exposure_lineage_id);

CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    exposure_lineage_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,
    status TEXT NOT NULL,
    entry_avg_price REAL NOT NULL,
    qty_initial REAL NOT NULL,
    qty_remaining REAL NOT NULL,
    notional_usd REAL NOT NULL,
    stop_level REAL,
    owner_authorized_risk_usd REAL NOT NULL,
    realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    realized_loss_usd REAL NOT NULL DEFAULT 0.0,
    incurred_fees_usd REAL NOT NULL DEFAULT 0.0,
    incurred_funding_usd REAL NOT NULL DEFAULT 0.0,
    last_funding_ms INTEGER,
    involuntary_risk_breach INTEGER NOT NULL DEFAULT 0,
    opened_ms INTEGER NOT NULL,
    closed_ms INTEGER,
    epistemic_class TEXT NOT NULL,
    assumptions_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_positions_plan ON positions(plan_id);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);
CREATE INDEX IF NOT EXISTS idx_positions_lineage ON positions(exposure_lineage_id);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    plan_id TEXT,
    position_id TEXT,
    ts_ms INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    epistemic_class TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_plan ON events(plan_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_events_position_type ON events(position_id, event_type, ts_ms);

CREATE TABLE IF NOT EXISTS portfolio_reservations (
    reservation_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    exposure_lineage_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    cluster_id TEXT,
    conflict_group TEXT,
    reserved_risk_usd REAL NOT NULL,
    status TEXT NOT NULL,
    updated_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_status ON portfolio_reservations(status);

CREATE TABLE IF NOT EXISTS consultation_budget (
    budget_id TEXT PRIMARY KEY,
    ts_ms INTEGER NOT NULL,
    priority TEXT NOT NULL,
    plan_id TEXT,
    status TEXT NOT NULL,
    est_tokens INTEGER NOT NULL,
    actual_tokens INTEGER,
    est_usd REAL NOT NULL,
    actual_usd REAL,
    usage_basis TEXT NOT NULL DEFAULT 'estimated_unmeasured_host',
    stage TEXT NOT NULL,
    model TEXT,
    purpose TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_budget_ts ON consultation_budget(ts_ms, status);

CREATE TABLE IF NOT EXISTS c04_refresh_attempts (
    plan_id TEXT PRIMARY KEY,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_requested_ms INTEGER,
    last_request_id TEXT,
    last_outcome TEXT
);

CREATE TABLE IF NOT EXISTS host_requests (
    request_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    plan_id TEXT,
    bundle_id TEXT,
    budget_id TEXT,
    priority TEXT NOT NULL,
    status TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    claimed_ms INTEGER,
    completed_ms INTEGER,
    deadline_ms INTEGER,
    claimant TEXT,
    claim_epoch INTEGER NOT NULL DEFAULT 0,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    webhook_attempts INTEGER NOT NULL DEFAULT 0,
    webhook_last_ms INTEGER,
    webhook_last_error TEXT,
    webhook_delivered_ms INTEGER,
    submitted_ms INTEGER,
    apply_attempts INTEGER NOT NULL DEFAULT 0,
    apply_last_ms INTEGER,
    apply_last_error TEXT,
    apply_outcome TEXT,
    staleness_snapshot_json TEXT,
    packet_json TEXT NOT NULL,
    response_json TEXT,
    usage_json TEXT,
    host_meta_json TEXT,
    freshness_diagnostics_json TEXT,
    diagnostics_json TEXT,
    thread_generation INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_host_req_status ON host_requests(status, priority, created_ms);
CREATE INDEX IF NOT EXISTS idx_host_req_plan ON host_requests(plan_id, status);

CREATE TABLE IF NOT EXISTS consultation_diagnostics (
    diag_id TEXT PRIMARY KEY,
    request_id TEXT,
    episode_key TEXT,
    plan_id TEXT,
    plan_revision INTEGER,
    dependency_revision INTEGER,
    stage TEXT NOT NULL,
    trigger_reason TEXT,
    priority TEXT,
    disposition TEXT NOT NULL,
    freshness_diagnostics_json TEXT,
    payload_json TEXT NOT NULL,
    ts_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_consult_diag_req ON consultation_diagnostics(request_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_consult_diag_plan ON consultation_diagnostics(plan_id, ts_ms);

CREATE TABLE IF NOT EXISTS market_bulletins (
    regime_revision INTEGER PRIMARY KEY AUTOINCREMENT,
    detected_ms INTEGER NOT NULL,
    published_ms INTEGER,
    shock_summary TEXT NOT NULL,
    bulletin_json TEXT
);

CREATE TABLE IF NOT EXISTS handover_intake (
    bundle_id TEXT PRIMARY KEY,
    c04_run_id TEXT NOT NULL,
    state_revision INTEGER,
    status TEXT NOT NULL,
    consumed_ms INTEGER NOT NULL,
    plan_ids_json TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_ms INTEGER
);

CREATE TABLE IF NOT EXISTS runtime_meta (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS decision_evidence (
    evidence_id TEXT PRIMARY KEY,
    plan_id TEXT,
    plan_revision INTEGER,
    decision_kind TEXT NOT NULL,
    symbol TEXT,
    ts_ms INTEGER NOT NULL,
    evaluation_ms INTEGER,
    observation_end_ms INTEGER,
    available_ms INTEGER,
    reason TEXT,
    price_ref REAL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dec_ev_plan ON decision_evidence(plan_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_dec_ev_ts ON decision_evidence(ts_ms);
CREATE TABLE IF NOT EXISTS progressive_runs (
    run_id TEXT PRIMARY KEY,
    bundle_id TEXT NOT NULL,
    c04_run_id TEXT,
    status TEXT NOT NULL,
    expected_candidates INTEGER,
    published_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    error_summary TEXT,
    created_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    completed_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_prog_runs_status ON progressive_runs(status);

CREATE TABLE IF NOT EXISTS progressive_candidates (
    run_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    plan_revision INTEGER NOT NULL,
    plan_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    disposition TEXT NOT NULL,
    state TEXT NOT NULL,
    risk_usd REAL NOT NULL DEFAULT 0.0,
    cluster_id TEXT,
    conflict_group TEXT,
    status TEXT NOT NULL,
    risk_reserved INTEGER NOT NULL DEFAULT 0,
    risk_reservation_reason TEXT,
    plan_json TEXT NOT NULL,
    published_ms INTEGER NOT NULL,
    updated_ms INTEGER NOT NULL,
    PRIMARY KEY (run_id, candidate_id, plan_revision)
);
CREATE INDEX IF NOT EXISTS idx_prog_cand_plan ON progressive_candidates(plan_id, plan_revision);
CREATE INDEX IF NOT EXISTS idx_prog_cand_run_status ON progressive_candidates(run_id, status);
"""


def compute_remaining_downside_usd(
    *,
    direction: str,
    entry_price: float,
    qty_remaining: float,
    stop_level: Optional[float],
    est_exit_cost_bps: float = 0.0,
) -> float:
    """Modeled remaining downside USD on an open position including estimated exit costs."""
    if qty_remaining <= 0 or entry_price <= 0:
        return 0.0
    if stop_level is None:
        adverse_per_unit = entry_price
    elif direction == 'long':
        adverse_per_unit = max(0.0, entry_price - stop_level)
    else:
        adverse_per_unit = max(0.0, stop_level - entry_price)
    raw_downside = adverse_per_unit * qty_remaining
    exit_cost = (stop_level or entry_price) * qty_remaining * (max(0.0, est_exit_cost_bps) / 10_000.0)
    return round(raw_downside + exit_cost, 6)


def compute_cumulative_lineage_risk(
    *,
    realized_loss_usd: float,
    incurred_net_costs_usd: float,
    remaining_modeled_downside_usd: float,
) -> float:
    """Conservative cumulative risk for an exposure lineage.

    Realized gains do NOT silently replenish the owner-authorized risk budget.
    `incurred_net_costs_usd` = incurred_fees_usd + max(0, incurred_funding_usd)
    (funding credits do not silently expand discretionary risk).
    """
    return round(
        max(0.0, realized_loss_usd)
        + max(0.0, incurred_net_costs_usd)
        + max(0.0, remaining_modeled_downside_usd),
        6,
    )


class C05StateStore:
    """Short-lived WAL SQLite store for Architecture D plans, positions, budget, and intake."""

    def __init__(self, path: Any, *, read_only: bool = False):
        self.path = Path(path)
        self._tx_local = threading.local()
        self._read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        try:
            conn.execute('PRAGMA busy_timeout=5000;')
            conn.executescript(SCHEMA_SQL)
            # Forward-compatible migration for existing P05 SQLite files
            cols = {r[1] for r in conn.execute('PRAGMA table_info(consultation_budget)').fetchall()}
            if 'usage_basis' not in cols:
                conn.execute("ALTER TABLE consultation_budget ADD COLUMN usage_basis TEXT NOT NULL DEFAULT 'estimated_unmeasured_host'")
            hcols = {r[1] for r in conn.execute('PRAGMA table_info(host_requests)').fetchall()}
            if 'claim_epoch' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN claim_epoch INTEGER NOT NULL DEFAULT 0")
            if 'attempt_count' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0")
            if 'webhook_attempts' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN webhook_attempts INTEGER NOT NULL DEFAULT 0")
            if 'webhook_last_ms' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN webhook_last_ms INTEGER")
            if 'webhook_last_error' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN webhook_last_error TEXT")
            if 'webhook_delivered_ms' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN webhook_delivered_ms INTEGER")
            if 'submitted_ms' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN submitted_ms INTEGER")
            if 'apply_attempts' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN apply_attempts INTEGER NOT NULL DEFAULT 0")
            if 'apply_last_ms' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN apply_last_ms INTEGER")
            if 'apply_last_error' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN apply_last_error TEXT")
            if 'apply_outcome' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN apply_outcome TEXT")
            if 'freshness_diagnostics_json' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN freshness_diagnostics_json TEXT")
            if 'diagnostics_json' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN diagnostics_json TEXT")
            if 'thread_generation' not in hcols:
                conn.execute("ALTER TABLE host_requests ADD COLUMN thread_generation INTEGER")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS consultation_diagnostics (
                    diag_id TEXT PRIMARY KEY,
                    request_id TEXT,
                    episode_key TEXT,
                    plan_id TEXT,
                    plan_revision INTEGER,
                    dependency_revision INTEGER,
                    stage TEXT NOT NULL,
                    trigger_reason TEXT,
                    priority TEXT,
                    disposition TEXT NOT NULL,
                    freshness_diagnostics_json TEXT,
                    payload_json TEXT NOT NULL,
                    ts_ms INTEGER NOT NULL
                )
                """
            )
            conn.execute('CREATE INDEX IF NOT EXISTS idx_consult_diag_req ON consultation_diagnostics(request_id, ts_ms)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_consult_diag_plan ON consultation_diagnostics(plan_id, ts_ms)')
            icols = {r[1] for r in conn.execute('PRAGMA table_info(handover_intake)').fetchall()}
            if 'attempt_count' not in icols:
                conn.execute("ALTER TABLE handover_intake ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0")
            if 'last_error' not in icols:
                conn.execute("ALTER TABLE handover_intake ADD COLUMN last_error TEXT")
            if 'updated_ms' not in icols:
                conn.execute("ALTER TABLE handover_intake ADD COLUMN updated_ms INTEGER")
            # RC5 §39 additive table for compact material-decision evidence (safe on RC4 copies)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS decision_evidence (
                    evidence_id TEXT PRIMARY KEY,
                    plan_id TEXT,
                    plan_revision INTEGER,
                    decision_kind TEXT NOT NULL,
                    symbol TEXT,
                    ts_ms INTEGER NOT NULL,
                    evaluation_ms INTEGER,
                    observation_end_ms INTEGER,
                    available_ms INTEGER,
                    reason TEXT,
                    price_ref REAL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute('CREATE INDEX IF NOT EXISTS idx_dec_ev_plan ON decision_evidence(plan_id, ts_ms)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_dec_ev_ts ON decision_evidence(ts_ms)')
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def _tx(self):
        """Re-entrant SQLite `BEGIN IMMEDIATE` transaction with nested SAVEPOINTs.

        Outer `atomic()` / `_tx()` acquires a single `BEGIN IMMEDIATE` write lock
        and commits all nested store calls atomically (or rolls back ALL of them
        on any failure/stale-claim rejection). Never held across network/LLM calls.
        """
        if self._read_only:
            raise C05StateError('read-only C05 store')
        active = getattr(self._tx_local, 'conn', None)
        if active is not None:
            depth = int(getattr(self._tx_local, 'depth', 1)) + 1
            self._tx_local.depth = depth
            sp = f'sp_{depth}'
            active.execute(f'SAVEPOINT {sp};')
            try:
                yield active
                active.execute(f'RELEASE SAVEPOINT {sp};')
            except BaseException:
                try:
                    active.execute(f'ROLLBACK TO SAVEPOINT {sp};')
                    active.execute(f'RELEASE SAVEPOINT {sp};')
                except sqlite3.Error:
                    pass
                raise
            finally:
                self._tx_local.depth = depth - 1
            return

        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA busy_timeout=5000;')
            try:
                conn.execute('BEGIN IMMEDIATE;')
            except sqlite3.OperationalError as exc:
                error_code = getattr(exc, 'sqlite_errorcode', None)
                if error_code is not None and error_code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise C05StateError('c05_store_busy') from exc
                raise
            self._tx_local.conn = conn
            self._tx_local.depth = 1
            yield conn
            conn.execute('COMMIT;')
        except BaseException:
            try:
                conn.execute('ROLLBACK;')
            except sqlite3.Error:
                pass
            raise
        finally:
            self._tx_local.conn = None
            self._tx_local.depth = 0
            conn.close()

    @contextmanager
    def atomic(self):
        """Execute multiple store operations inside one ACID `BEGIN IMMEDIATE` transaction."""
        with self._tx() as conn:
            yield conn

    @contextmanager
    def _ro(self):
        active = getattr(self._tx_local, 'conn', None)
        if active is not None:
            yield active
            return
        uri = self.path.resolve().as_uri() + '?mode=ro'
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA busy_timeout=5000;')
            yield conn
        finally:
            conn.close()

    # --- Runtime metadata & revisions ---
    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._ro() as conn:
            row = conn.execute('SELECT value_json FROM runtime_meta WHERE key=?', (key,)).fetchone()
            return json.loads(row['value_json']) if row else default

    def set_meta(self, key: str, value: Any, *, ts_ms: Optional[int] = None) -> None:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            conn.execute(
                'INSERT INTO runtime_meta(key,value_json,updated_ms) VALUES(?,?,?) '
                'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_ms=excluded.updated_ms',
                (key, _dumps(value), now),
            )

    def get_c05_thread_state(self) -> Dict[str, Any]:
        """Return single-agent shared C05 thread state (SQLite stays authoritative).

        Never falls back to any hardcoded previous agent ID; operational identity
        must come from validated configuration or persisted state.
        """
        default = {
            'agent_id': None,
            'agent_name': 'Jackal',
            'thread_id': None,
            'thread_generation': 0,
            'turn_count': 0,
            'context_compact_after_turns': 40,
            'last_turn_ms': None,
            'rotation_reason': None,
            'auto_rotation_supported': False,
            'rotation_mode': 'operator_or_host_assisted',
            'rotation_state': 'idle',
            'last_handoff_id': None,
            'last_handoff_ms': None,
        }
        cur = self.get_meta('c05_shared_thread', None)
        merged = {**default, **(cur if isinstance(cur, dict) else {})}
        turns = int(merged.get('turn_count') or 0)
        limit = max(1, int(merged.get('context_compact_after_turns') or 40))
        merged['needs_thread_rotation'] = bool(turns >= limit)
        merged['rotation_overdue_turns'] = max(0, turns - limit)
        merged['auto_rotation_supported'] = False
        return merged

    def resolve_c05_agent_id(self, configured_agent_id: Optional[str] = None, *, required: bool = False) -> Optional[str]:
        """Resolve operational agent_id from config, persisted state, or env — never a hardcoded fallback."""
        import os as _os
        cand = (str(configured_agent_id).strip() if configured_agent_id is not None else '') or None
        if not cand:
            st_aid = self.get_c05_thread_state().get('agent_id')
            cand = (str(st_aid).strip() if st_aid is not None else '') or None
        if not cand:
            env_aid = _os.environ.get('C05_AGENT_ID', '').strip()
            cand = env_aid or None
        if required and not cand:
            raise C05StateError(
                'C05 operational agent_id is not configured or persisted; '
                'provide --agent-id, set C05_AGENT_ID, or run set-thread --agent-id'
            )
        return cand

    def update_c05_thread_state(
        self,
        *,
        thread_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        agent_name: Optional[str] = None,
        increment_turns: bool = False,
        rotate_reason: Optional[str] = None,
        context_compact_after_turns: Optional[int] = None,
        allow_with_claimed: bool = False,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Persist or rotate the single shared Jackal C05 thread metadata atomically.

        Never fabricates thread IDs; ignores empty/whitespace-only `thread_id`.
        Refuses unforced rotation while `claimed` host_requests exist.
        """
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            if rotate_reason is not None and conn.execute(
                "SELECT 1 FROM host_requests WHERE status='response_queued' LIMIT 1"
            ).fetchone():
                raise C05StateError('cannot rotate shared C05 thread while durable responses await application')
            if rotate_reason is not None and not allow_with_claimed:
                claimed_cnt = int(conn.execute("SELECT COUNT(*) FROM host_requests WHERE status='claimed'").fetchone()[0])
                if claimed_cnt > 0:
                    raise C05StateError(
                        f'cannot rotate shared C05 thread while {claimed_cnt} claimed host_request(s) are active; '
                        'use prepare_thread_rotation()/complete_thread_rotation() after claims drain'
                    )
            cur = self.get_c05_thread_state()
            clean_tid: Optional[str] = None
            if thread_id is not None:
                cand = str(thread_id).strip()
                clean_tid = cand if cand else None
            if agent_id is not None:
                clean_aid = str(agent_id).strip()
                if clean_aid:
                    cur['agent_id'] = clean_aid
            if agent_name is not None:
                clean_name = str(agent_name).strip()
                if clean_name:
                    cur['agent_name'] = clean_name
            if context_compact_after_turns is not None:
                cur['context_compact_after_turns'] = max(1, int(context_compact_after_turns))
            if rotate_reason is not None:
                cur['thread_generation'] = max(int(cur.get('thread_generation') or 0) + 1, 2 if cur.get('turn_count') or cur.get('thread_id') else 1)
                cur['thread_id'] = clean_tid
                cur['turn_count'] = 0
                cur['rotation_reason'] = str(rotate_reason)
                cur['rotation_state'] = 'idle'
            elif clean_tid is not None:
                if cur.get('thread_id') != clean_tid:
                    cur['thread_generation'] = int(cur.get('thread_generation') or 0) + 1
                cur['thread_id'] = clean_tid
            if increment_turns:
                cur['turn_count'] = int(cur.get('turn_count') or 0) + 1
                cur['last_turn_ms'] = now
            turns = int(cur.get('turn_count') or 0)
            limit = max(1, int(cur.get('context_compact_after_turns') or 40))
            cur['needs_thread_rotation'] = bool(turns >= limit)
            cur['rotation_overdue_turns'] = max(0, turns - limit)
            cur['auto_rotation_supported'] = False
            self.set_meta('c05_shared_thread', cur, ts_ms=now)
            return cur

    def prepare_thread_rotation(
        self,
        *,
        reason: str = 'context_limit',
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Build a compact versioned thread-handoff checkpoint and fence rotation readiness (WP3.4).

        Host thread creation is operator/host-assisted (`auto_rotation_supported=False`).
        """
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            cur = self.get_c05_thread_state()
            claimed = conn.execute(
                "SELECT request_id, kind, plan_id, priority, claimant, claim_epoch, claimed_ms "
                "FROM host_requests WHERE status='claimed' ORDER BY priority ASC, created_ms ASC"
            ).fetchall()
            pending = conn.execute(
                "SELECT request_id, kind, plan_id, priority, created_ms, deadline_ms, status "
                "FROM host_requests WHERE status IN ('pending','response_queued') ORDER BY priority ASC, created_ms ASC"
            ).fetchall()
            queued = [r['request_id'] for r in pending if r['status'] == 'response_queued']
            open_pos = conn.execute(
                "SELECT position_id, plan_id, symbol, direction, entry_avg_price, qty_remaining, stop_level "
                "FROM positions WHERE status='OPEN' ORDER BY opened_ms ASC"
            ).fetchall()
            active_plans = conn.execute(
                "SELECT plan_id, symbol, direction, state, plan_revision, profile_tier "
                "FROM plans WHERE state NOT IN ('EXPIRED_ENTRY','INVALIDATED','CANCELLED','SUPERSEDED','SIM_CLOSED') "
                "ORDER BY created_ms ASC"
            ).fetchall()
            handoff_id = f'thh-{uuid.uuid4().hex[:12]}'
            handoff = {
                'schema': 'openbot-c05-thread-handoff-v1',
                'handoff_id': handoff_id,
                'created_ms': now,
                'reason': str(reason or 'context_limit'),
                'prior_thread_id': cur.get('thread_id'),
                'prior_thread_generation': int(cur.get('thread_generation') or 0),
                'prior_turn_count': int(cur.get('turn_count') or 0),
                'regime_revision': self.current_regime_revision(),
                'open_positions': [dict(r) for r in open_pos],
                'active_plans': [dict(r) for r in active_plans],
                'pending_requests': [dict(r) for r in pending],
                'claimed_requests_at_prepare': [dict(r) for r in claimed],
                'position_protection_health': self.get_meta('position_protection_health') or {},
                'execution_authorized': False,
            }
            self.set_meta('c05_thread_handoff', handoff, ts_ms=now)
            cur['rotation_state'] = 'prepared'
            cur['last_handoff_id'] = handoff_id
            cur['last_handoff_ms'] = now
            self.set_meta('c05_shared_thread', cur, ts_ms=now)
            ev = dec_ev_mod.build_decision_evidence(
                'thread_rotation_prepared',
                reason=str(reason or 'context_limit'),
                evaluation_ms=now,
                transition_ms=now,
                metrics={'prior_turn_count': cur['turn_count'], 'active_claimed_count': len(claimed), 'pending_count': len(pending)},
                extra={'handoff_id': handoff_id},
            )
            self._insert_decision_evidence(conn, ev, evidence_id=f'ev:trot:prep:{handoff_id}', ts_ms=now)
            return {
                'prepared': True,
                'handoff': handoff,
                'active_claimed_count': len(claimed),
                'claimed_request_ids': [r['request_id'] for r in claimed],
                'pending_request_count': len(pending),
                'queued_response_ids': queued,
                'can_complete_immediately': not claimed and not queued,
                'auto_rotation_supported': False,
                'shared_c05_thread': cur,
                'execution_authorized': False,
            }

    def complete_thread_rotation(
        self,
        *,
        handoff_id: Optional[str] = None,
        new_thread_id: Optional[str] = None,
        force_requeue_claims: bool = False,
        reason: Optional[str] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically complete a fenced thread rotation while preserving pending P0/P1/P2 requests (WP3.4)."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            queued = conn.execute(
                "SELECT request_id FROM host_requests WHERE status='response_queued' ORDER BY created_ms ASC"
            ).fetchall()
            if queued:
                return {
                    'rotated': False,
                    'reason': 'durable_queued_responses_present',
                    'queued_response_ids': [r['request_id'] for r in queued],
                    'shared_c05_thread': self.get_c05_thread_state(),
                    'execution_authorized': False,
                }
            claimed = conn.execute(
                "SELECT request_id FROM host_requests WHERE status='claimed' ORDER BY priority ASC, created_ms ASC"
            ).fetchall()
            claimed_ids = [r['request_id'] for r in claimed]
            if claimed_ids and not force_requeue_claims:
                return {
                    'rotated': False,
                    'reason': 'active_claimed_requests_present',
                    'active_claimed_count': len(claimed_ids),
                    'claimed_request_ids': claimed_ids,
                    'shared_c05_thread': self.get_c05_thread_state(),
                    'execution_authorized': False,
                }
            saved_ho = self.get_meta('c05_thread_handoff')
            if handoff_id is not None and isinstance(saved_ho, dict) and saved_ho.get('handoff_id') and saved_ho['handoff_id'] != handoff_id:
                return {
                    'rotated': False,
                    'reason': 'handoff_id_mismatch',
                    'expected_handoff_id': saved_ho.get('handoff_id'),
                    'provided_handoff_id': handoff_id,
                    'shared_c05_thread': self.get_c05_thread_state(),
                    'execution_authorized': False,
                }
            requeued_ids: List[str] = []
            if claimed_ids and force_requeue_claims:
                for rid in claimed_ids:
                    conn.execute(
                        "UPDATE host_requests SET status='pending', claimant=NULL, claimed_ms=NULL, "
                        "claim_epoch=claim_epoch+1, webhook_delivered_ms=NULL, webhook_attempts=0, "
                        "error='requeued_for_thread_rotation' WHERE request_id=? AND status='claimed'",
                        (rid,),
                    )
                    requeued_ids.append(rid)
            cur = self.get_c05_thread_state()
            eff_reason = str(reason or (saved_ho.get('reason') if isinstance(saved_ho, dict) else None) or 'context_limit')
            clean_tid = (str(new_thread_id).strip() if new_thread_id is not None else '') or None
            prior_gen = int(cur.get('thread_generation') or 0)
            cur['thread_generation'] = max(prior_gen + 1, 2 if (cur.get('turn_count') or cur.get('thread_id') or prior_gen >= 1) else 1)
            cur['thread_id'] = clean_tid
            cur['turn_count'] = 0
            cur['rotation_reason'] = eff_reason
            cur['rotation_state'] = 'idle'
            cur['needs_thread_rotation'] = False
            cur['rotation_overdue_turns'] = 0
            cur['last_rotated_ms'] = now
            cur['auto_rotation_supported'] = False
            self.set_meta('c05_shared_thread', cur, ts_ms=now)
            pending_cnt = int(conn.execute("SELECT COUNT(*) FROM host_requests WHERE status IN ('pending','response_queued')").fetchone()[0])
            ev_id = f'ev:trot:done:{handoff_id or now}:{cur["thread_generation"]}'
            ev = dec_ev_mod.build_decision_evidence(
                'thread_rotation_completed',
                reason=eff_reason,
                evaluation_ms=now,
                transition_ms=now,
                metrics={'new_generation': cur['thread_generation'], 'preserved_pending_count': pending_cnt, 'requeued_claims': len(requeued_ids)},
                extra={'handoff_id': handoff_id, 'new_thread_id': clean_tid},
            )
            self._insert_decision_evidence(conn, ev, evidence_id=ev_id, ts_ms=now)
            return {
                'rotated': True,
                'handoff_id': handoff_id or cur.get('last_handoff_id'),
                'requeued_claim_ids': requeued_ids,
                'preserved_pending_count': pending_cnt,
                'shared_c05_thread': cur,
                'execution_authorized': False,
            }

    def current_regime_revision(self) -> int:
        with self._ro() as conn:
            row = conn.execute('SELECT COALESCE(MAX(regime_revision), 0) AS r FROM market_bulletins').fetchone()
            return int(row['r'])

    def current_cluster_revision(self, cluster_id: Optional[str]) -> int:
        if not cluster_id:
            return 0
        revs = self.get_meta('cluster_revisions', {}) or {}
        return int(revs.get(cluster_id, 0))

    def bump_cluster_revision(self, cluster_id: str, *, ts_ms: Optional[int] = None) -> int:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            row = conn.execute('SELECT value_json FROM runtime_meta WHERE key=?', ('cluster_revisions',)).fetchone()
            revs = json.loads(row['value_json']) if row else {}
            nxt = int(revs.get(cluster_id, 0)) + 1
            revs[cluster_id] = nxt
            conn.execute(
                'INSERT INTO runtime_meta(key,value_json,updated_ms) VALUES(?,?,?) '
                'ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_ms=excluded.updated_ms',
                ('cluster_revisions', _dumps(revs), now),
            )
            return nxt

    # --- Transactional handover intake + plan persistence ---
    @staticmethod
    def _risk_clusters(plan, primary):
        clusters = plan.get('cluster_ids')
        return {cluster for cluster in [primary, *(clusters if isinstance(clusters, list) else [])]
                if isinstance(cluster, str) and cluster}

    def _active_risk_by_cluster(self, conn, *, exclude_plan_id=None):
        rows = conn.execute(
            "SELECT r.plan_id, r.cluster_id, r.reserved_risk_usd, p.plan_json "
            "FROM portfolio_reservations r JOIN plans p ON p.plan_id=r.plan_id WHERE r.status='ACTIVE'"
        )
        totals = {}
        for row in rows:
            if row['plan_id'] != exclude_plan_id:
                for cluster in self._risk_clusters(json.loads(row['plan_json']), row['cluster_id']):
                    totals[cluster] = totals.get(cluster, 0.0) + float(row['reserved_risk_usd'])
        return totals

    def commit_handover_plans(
        self,
        *,
        bundle_id: str,
        c04_run_id: str,
        state_revision: Optional[int],
        plans: List[Dict[str, Any]],
        ts_ms: Optional[int] = None,
        pre_commit_fence: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Atomically persist compiled plans AND mark `bundle_id` CONSUMED in one transaction.

        Never acknowledges consumption without durable plan persistence.
        Never terminates, overwrites, or blocks surviving plans/positions.
        """
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            fence_rid = None
            fence_now = now
            deadlines = []
            if isinstance(pre_commit_fence, dict):
                persistence_time = pre_commit_fence.get('persistence_time', _now_ms)
                fence_now = int(persistence_time())
                now = fence_now
                fence_rid = pre_commit_fence.get('request_id')
                exp_epoch = pre_commit_fence.get('expected_claim_epoch')
                exp_claimant = pre_commit_fence.get('expected_claimant')
                trusted_ovr = bool(pre_commit_fence.get('trusted_internal_override'))
                if fence_rid:
                    hrow = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (fence_rid,)).fetchone()
                    if hrow is None:
                        return {'status': 'fenced_rejected', 'reason': 'stale_claim:unknown_request', 'claim_valid': False, 'execution_authorized': False}
                    hreq = self._row_to_host_request(hrow)
                    if hreq['status'] not in ('pending', 'claimed', 'response_queued'):
                        return {'status': 'fenced_rejected', 'reason': f"stale_claim:already_finalized:{hreq['status']}", 'claim_valid': False, 'execution_authorized': False}
                    if not trusted_ovr:
                        if hreq['status'] == 'pending':
                            return {'status': 'fenced_rejected', 'reason': 'stale_claim:unclaimed_request_rejected', 'claim_valid': False, 'execution_authorized': False}
                        if exp_epoch is None or int(hreq['claim_epoch']) != int(exp_epoch):
                            return {'status': 'fenced_rejected', 'reason': 'stale_claim:stale_claim_rejected', 'claim_valid': False, 'execution_authorized': False}
                        if exp_claimant is not None and hreq.get('claimant') and hreq['claimant'] != str(exp_claimant):
                            return {'status': 'fenced_rejected', 'reason': 'stale_claim:claimant_mismatch_rejected', 'claim_valid': False, 'execution_authorized': False}
                        if hreq.get('claim_expires_ms') is not None:
                            deadlines.append((int(hreq['claim_expires_ms']) + 1, 'stale_claim:claim_expired', False))
                    if hreq.get('deadline_ms') is not None:
                        deadlines.append((int(hreq['deadline_ms']) + 1, 'refresh_request_deadline_expired', True))
                f_pid = pre_commit_fence.get('plan_id')
                if f_pid:
                    prow = conn.execute('SELECT * FROM plans WHERE plan_id=?', (f_pid,)).fetchone()
                    if prow is None:
                        return {'status': 'fenced_rejected', 'reason': 'plan_missing_at_persist', 'claim_valid': True, 'execution_authorized': False}
                    exp_state = pre_commit_fence.get('expected_state') or 'MONITOR_ONLY'
                    if prow['state'] != exp_state:
                        return {'status': 'fenced_rejected', 'reason': f"plan_state_changed_at_persist:{prow['state']}", 'claim_valid': True, 'execution_authorized': False}
                    exp_rev = pre_commit_fence.get('expected_plan_revision')
                    if exp_rev is not None and int(prow['plan_revision'] or 0) != int(exp_rev):
                        return {'status': 'fenced_rejected', 'reason': 'plan_revision_changed_at_persist', 'claim_valid': True, 'execution_authorized': False}
                    p_obj = json.loads(prow['plan_json']) if prow['plan_json'] else {}
                    p_clocks = p_obj.get('clocks') or {}
                    e_exp = p_clocks.get('entry_expiry_ts')
                    if type(e_exp) is int:
                        deadlines.append((e_exp, 'plan_expired_at_persist', True))
                    r_dl = p_clocks.get('reassessment_deadline_ts')
                    if type(r_dl) is int:
                        deadlines.append((r_dl, 'reassessment_deadline_expired_at_persist', True))
                _dl_prio = {
                    'stale_claim:claim_expired': 0,
                    'plan_expired_at_persist': 1,
                    'reassessment_deadline_expired_at_persist': 1,
                    'refresh_request_deadline_expired': 2,
                }
                for deadline, reason, claim_valid in sorted(deadlines, key=lambda item: (item[0], _dl_prio.get(item[1], 9))):
                    if fence_now >= deadline:
                        return {'status': 'fenced_rejected', 'reason': reason, 'claim_valid': claim_valid, 'execution_authorized': False}
                max_port = pre_commit_fence.get('max_portfolio_risk_usd')
                max_cl = pre_commit_fence.get('max_cluster_risk_usd')
                if max_port is not None or max_cl is not None:
                    act_port = float(conn.execute(
                        "SELECT COALESCE(SUM(reserved_risk_usd),0) FROM portfolio_reservations WHERE status='ACTIVE'"
                    ).fetchone()[0])
                    act_cl_map = self._active_risk_by_cluster(conn) if max_cl is not None else {}
                    for inc_p in plans:
                        if not isinstance(inc_p, dict) or inc_p.get('disposition') != 'prepare':
                            continue
                        inc_risk = float((inc_p.get('sizing_and_costs') or {}).get('max_dollar_risk_usd') or 0.0)
                        if max_port is not None and (act_port + inc_risk) > float(max_port) + 1e-6:
                            return {'status': 'fenced_rejected', 'reason': 'portfolio_capacity_exhausted_at_persist', 'claim_valid': True, 'execution_authorized': False}
                        clusters = self._risk_clusters(inc_p, inc_p.get('cluster_id'))
                        if max_cl is not None and any(
                            act_cl_map.get(cluster, 0.0) + inc_risk > float(max_cl) + 1e-6 for cluster in clusters
                        ):
                            return {'status': 'fenced_rejected', 'reason': 'cluster_capacity_exhausted_at_persist', 'claim_valid': True, 'execution_authorized': False}
            existing = conn.execute('SELECT status, plan_ids_json FROM handover_intake WHERE bundle_id=?', (bundle_id,)).fetchone()
            if existing is not None and existing['status'] == 'CONSUMED':
                return {
                    'status': 'duplicate_ignored',
                    'bundle_id': bundle_id,
                    'plan_ids': json.loads(existing['plan_ids_json']),
                    'execution_authorized': False,
                }
            if deadlines:
                conn.execute('SAVEPOINT refresh_persistence')
            reg_rev = int(conn.execute('SELECT COALESCE(MAX(regime_revision), 0) FROM market_bulletins').fetchone()[0])
            crev_row = conn.execute('SELECT value_json FROM runtime_meta WHERE key=?', ('cluster_revisions',)).fetchone()
            crevs = json.loads(crev_row['value_json']) if crev_row else {}
            persisted_ids: List[str] = []
            reconciliation_decisions: List[Dict[str, Any]] = []
            # WP5 5.15/5.16: Intelligent cross-run strategy reconciliation!
            # Never auto-supersede valid older strategies solely on symbol overlap, and NEVER
            # supersede/orphan plans with OPEN positions. Consider thesis identity, direction,
            # timeframe/book, conflicts, disposition, and explicit carryover directives.
            incoming_by_symbol: Dict[str, List[Dict[str, Any]]] = {}
            explicit_carryovers: set = set()
            explicit_supersedes: set = set()
            for p in plans:
                if not isinstance(p, dict):
                    continue
                if p.get('carryover_plan_id'):
                    explicit_carryovers.add(str(p['carryover_plan_id']))
                for rpid in (p.get('retain_plan_ids') or ()):
                    explicit_carryovers.add(str(rpid))
                if p.get('supersedes_plan_id'):
                    explicit_supersedes.add(str(p['supersedes_plan_id']))
                if p.get('symbol'):
                    incoming_by_symbol.setdefault(str(p['symbol']), []).append(p)

            prior_non_terminal = conn.execute(
                "SELECT * FROM plans WHERE bundle_id != ? AND state NOT IN ('EXPIRED_ENTRY','INVALIDATED','CANCELLED','SUPERSEDED','SIM_CLOSED')",
                (bundle_id,),
            ).fetchall()
            for old_row in prior_non_terminal:
                old_pid = old_row['plan_id']
                old_sym = old_row['symbol']
                inc_list = incoming_by_symbol.get(old_sym) or []
                if not inc_list and old_pid not in explicit_supersedes:
                    continue
                # Rule 1: NEVER supersede a plan that owns an OPEN simulated position!
                has_open_p = conn.execute(
                    "SELECT position_id FROM positions WHERE plan_id=? AND status='OPEN'",
                    (old_pid,),
                ).fetchone()
                if has_open_p is not None or old_row['state'] in OPEN_POSITION_STATES:
                    reconciliation_decisions.append({
                        'plan_id': old_pid, 'symbol': old_sym, 'decision': 'retain_open_position',
                        'reason': 'open_position_continuity_preserved',
                    })
                    continue
                # Rule 2: Explicit carryover / retain directive
                if old_pid in explicit_carryovers:
                    reconciliation_decisions.append({
                        'plan_id': old_pid, 'symbol': old_sym, 'decision': 'retain_explicit_carryover',
                        'reason': 'explicit_carryover_requested',
                    })
                    continue
                try:
                    old_plan = json.loads(old_row['plan_json'])
                except Exception:
                    old_plan = {}
                old_oid = old_plan.get('opportunity_id')
                old_book = ((old_plan.get('horizon_profile') or {}).get('book') or old_plan.get('book') or '').lower()
                old_tf = ((old_plan.get('horizon_profile') or {}).get('structural_lane') or old_plan.get('timeframe') or '').lower()
                old_dir = old_row['direction']
                old_cg = old_row['conflict_group']

                should_supersede = False
                sup_reason = ''
                if old_pid in explicit_supersedes:
                    should_supersede = True
                    sup_reason = f'explicit_supersedes:{bundle_id}'
                else:
                    for inc in inc_list:
                        inc_disp = str(inc.get('disposition') or 'prepare').lower()
                        inc_oid = inc.get('opportunity_id')
                        inc_book = ((inc.get('horizon_profile') or {}).get('book') or inc.get('book') or '').lower()
                        inc_tf = ((inc.get('horizon_profile') or {}).get('structural_lane') or inc.get('timeframe') or '').lower()
                        inc_dir = inc.get('direction')
                        inc_cg = inc.get('conflict_group')
                        same_thesis = bool(old_oid and inc_oid and old_oid == inc_oid)
                        distinct_tf_book = bool(
                            (old_book and inc_book and old_book != inc_book)
                            or (old_tf and inc_tf and old_tf != inc_tf)
                        )
                        conflict_clash = bool(old_cg and inc_cg and old_cg == inc_cg)
                        opposing_dir = bool(old_dir in ('long', 'short') and inc_dir in ('long', 'short') and old_dir != inc_dir)
                        if inc_disp in ('suspend', 'reject'):
                            # New research explicitly suspends/rejects this symbol (e.g. RC5 TRUMPUSDT SUSPENDED vs RC4 MONITOR_ONLY)
                            if same_thesis or not distinct_tf_book:
                                should_supersede = True
                                sup_reason = f'reconciled_by_handover:{bundle_id}:{inc_disp}'
                                break
                        elif same_thesis or conflict_clash or not distinct_tf_book:
                            # Same thesis, conflicting conflict_group, or same-timeframe replacement (e.g. RC5 AAVE vs RC4 AAVE)
                            should_supersede = True
                            sup_reason = (
                                f'reconciled_same_thesis:{bundle_id}'
                                if same_thesis
                                else (f'reconciled_conflict_group:{bundle_id}' if conflict_clash else f'reconciled_same_timeframe:{bundle_id}')
                            )
                            break
                        elif opposing_dir and not inc.get('allow_coexisting_opposite_timeframe'):
                            should_supersede = True
                            sup_reason = f'reconciled_opposing_direction:{bundle_id}'
                            break
                if should_supersede:
                    old_ledger = json.loads(old_row['decision_ledger_json'])
                    old_ledger.append({'ts_ms': now, 'from': old_row['state'], 'to': 'SUPERSEDED', 'reason': sup_reason})
                    conn.execute(
                        "UPDATE plans SET state='SUPERSEDED', plan_revision=plan_revision+1, thesis_change_reason=?, decision_ledger_json=?, updated_ms=? WHERE plan_id=?",
                        (sup_reason, _dumps(old_ledger[-64:]), now, old_pid),
                    )
                    conn.execute(
                        "UPDATE portfolio_reservations SET status='RELEASED', updated_ms=? WHERE plan_id=? AND status='ACTIVE'",
                        (now, old_pid),
                    )
                    self._cancel_obsolete_host_requests_unlocked(conn, old_pid, reason=sup_reason, now_ms=now)
                    conn.execute(
                        'INSERT OR IGNORE INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                        'VALUES(?,?,NULL,?,?,?,?)',
                        (f'reconcile:{bundle_id}:{old_pid}', old_pid, now, 'STATE_SUPERSEDED', 'observed_live_shadow_decision',
                         _dumps({'from': old_row['state'], 'to': 'SUPERSEDED', 'reason': sup_reason, 'new_bundle_id': bundle_id})),
                    )
                    reconciliation_decisions.append({
                        'plan_id': old_pid, 'symbol': old_sym, 'decision': 'supersede', 'reason': sup_reason,
                    })
                else:
                    reconciliation_decisions.append({
                        'plan_id': old_pid, 'symbol': old_sym, 'decision': 'retain_distinct_timeframe_thesis',
                        'reason': 'distinct_book_or_timeframe_compatible',
                    })
            for p in plans:
                if p.get('execution_authorized') is not False:
                    raise C05StateError('hard lock violation: execution_authorized must be false')
                pid = p['plan_id']
                disp = p.get('disposition', 'prepare')
                if disp == 'reject':
                    continue
                init_state = 'ARMED' if disp == 'prepare' else ('MONITOR_ONLY' if disp == 'monitor_only' else 'SUSPENDED')
                dup = conn.execute('SELECT plan_id FROM plans WHERE plan_id=?', (pid,)).fetchone()
                if dup is not None:
                    persisted_ids.append(pid)
                    continue
                cluster_id = (p.get('cluster_ids') or [None])[0] if isinstance(p.get('cluster_ids'), list) else p.get('cluster_id')
                risk_usd = float((p.get('sizing_and_costs') or {}).get('max_dollar_risk_usd') or 0.0)
                lineage_id = p.get('exposure_lineage_id') or pid
                conn.execute(
                    """
                    INSERT INTO plans (
                        plan_id, bundle_id, parent_plan_id, exposure_lineage_id, plan_revision,
                        symbol, direction, cluster_id, conflict_group, state, profile_tier,
                        thesis_change_reason, owner_authorized_risk_usd, regime_revision_seen,
                        cluster_revision_seen, plan_json, dependency_json, decision_ledger_json,
                        created_ms, updated_ms
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, 'sentinel', NULL, ?, ?, ?, ?, ?, '[]', ?, ?)
                    """,
                    (
                        pid, bundle_id, p.get('parent_plan_id'), lineage_id,
                        p['symbol'], p.get('direction'), cluster_id, p.get('conflict_group'),
                        init_state, risk_usd, reg_rev, int(crevs.get(cluster_id, 0) if cluster_id else 0),
                        _dumps(p), _dumps(p.get('market_dependency_profile') or {}), now, now,
                    ),
                )
                ev_id = f'intake:{bundle_id}:{pid}'
                event_type = {
                    'ARMED': 'PLAN_ARMED', 'MONITOR_ONLY': 'PLAN_MONITOR_ONLY',
                    'SUSPENDED': 'PLAN_SUSPENDED',
                }[init_state]
                conn.execute(
                    'INSERT OR IGNORE INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                    'VALUES(?,?,NULL,?,?,?,?)',
                    (ev_id, pid, now, event_type, 'observed_live_shadow_decision',
                     _dumps({'bundle_id': bundle_id, 'state': init_state, 'disposition': disp})),
                )
                persisted_ids.append(pid)
            conn.execute(
                'INSERT INTO handover_intake(bundle_id,c04_run_id,state_revision,status,consumed_ms,plan_ids_json,attempt_count,last_error,updated_ms) '
                'VALUES(?,?,?,?,?,?,1,NULL,?) '
                'ON CONFLICT(bundle_id) DO UPDATE SET '
                'status=\'CONSUMED\', consumed_ms=excluded.consumed_ms, plan_ids_json=excluded.plan_ids_json, '
                'attempt_count=attempt_count+1, last_error=NULL, updated_ms=excluded.updated_ms',
                (bundle_id, c04_run_id, state_revision, 'CONSUMED', now, _dumps(persisted_ids), now),
            )
            if fence_rid:
                conn.execute(
                    "UPDATE host_requests SET status='completed', response_json=?, completed_ms=?, apply_outcome='updated_shadow_plan', error=NULL WHERE request_id=?",
                    (_dumps({'status': 'updated_shadow_plan', 'bundle_id': bundle_id, 'plan_ids': persisted_ids}), fence_now, fence_rid),
                )
            if deadlines:
                # Reconciliation may perform multiple writes. Discard the whole
                # handover if a deadline passed before it could become durable.
                final_now = int(persistence_time())
                for deadline, reason, claim_valid in deadlines:
                    if final_now >= deadline:
                        conn.execute('ROLLBACK TO SAVEPOINT refresh_persistence')
                        conn.execute('RELEASE SAVEPOINT refresh_persistence')
                        return {'status': 'fenced_rejected', 'reason': reason, 'claim_valid': claim_valid, 'execution_authorized': False}
                conn.execute('RELEASE SAVEPOINT refresh_persistence')
            return {
                'status': 'consumed',
                'bundle_id': bundle_id,
                'plan_ids': persisted_ids,
                'reconciliation_decisions': reconciliation_decisions,
                'host_request_completed': bool(fence_rid),
                'execution_authorized': False,
            }

    def get_handover_intake(self, bundle_id: str) -> Optional[Dict[str, Any]]:
        with self._ro() as conn:
            row = conn.execute('SELECT * FROM handover_intake WHERE bundle_id=?', (bundle_id,)).fetchone()
            if row is None:
                return None
            return {
                'bundle_id': row['bundle_id'],
                'c04_run_id': row['c04_run_id'],
                'state_revision': row['state_revision'],
                'status': row['status'],
                'consumed_ms': row['consumed_ms'],
                'plan_ids': json.loads(row['plan_ids_json']),
                'attempt_count': int(row['attempt_count']) if 'attempt_count' in row.keys() else 0,
                'last_error': row['last_error'] if 'last_error' in row.keys() else None,
                'updated_ms': row['updated_ms'] if 'updated_ms' in row.keys() else row['consumed_ms'],
            }

    def record_handover_failure(
        self,
        bundle_id: str,
        *,
        c04_run_id: str = 'unknown',
        error: str,
        max_attempts: int = 2,
        terminal: bool = False,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Durably track handover compilation failures and quarantine repeated/terminal failures."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            cur = conn.execute('SELECT status, attempt_count FROM handover_intake WHERE bundle_id=?', (bundle_id,)).fetchone()
            if cur is not None and cur['status'] == 'CONSUMED':
                return {'bundle_id': bundle_id, 'status': 'CONSUMED', 'attempt_count': int(cur['attempt_count'])}
            next_attempts = (int(cur['attempt_count']) if cur is not None else 0) + 1
            new_status = 'FAILED_TERMINAL' if terminal else ('QUARANTINED' if next_attempts >= int(max_attempts) else 'FAILED_RETRYABLE')
            conn.execute(
                'INSERT INTO handover_intake(bundle_id,c04_run_id,state_revision,status,consumed_ms,plan_ids_json,attempt_count,last_error,updated_ms) '
                'VALUES(?,?,NULL,?,?,?, ?,?,?) '
                'ON CONFLICT(bundle_id) DO UPDATE SET '
                'status=excluded.status, attempt_count=excluded.attempt_count, last_error=excluded.last_error, updated_ms=excluded.updated_ms',
                (bundle_id, c04_run_id, new_status, now, '[]', next_attempts, str(error)[:4096], now),
            )
            return {'bundle_id': bundle_id, 'status': new_status, 'attempt_count': next_attempts, 'last_error': str(error)[:4096]}

    def reset_handover_for_retry(self, bundle_id: str, *, ts_ms: Optional[int] = None) -> Dict[str, Any]:
        """Explicitly authorize retry of a QUARANTINED or FAILED_TERMINAL handover bundle."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            cur = conn.execute('SELECT status FROM handover_intake WHERE bundle_id=?', (bundle_id,)).fetchone()
            if cur is None:
                return {'bundle_id': bundle_id, 'reset': False, 'reason': 'not_found'}
            if cur['status'] == 'CONSUMED':
                return {'bundle_id': bundle_id, 'reset': False, 'reason': 'already_consumed'}
            conn.execute(
                "UPDATE handover_intake SET status='RETRY_AUTHORIZED', attempt_count=0, last_error=NULL, updated_ms=? WHERE bundle_id=?",
                (now, bundle_id),
            )
            return {'bundle_id': bundle_id, 'reset': True, 'status': 'RETRY_AUTHORIZED'}

    # --- Plan queries & CAS transitions ---
    def _row_to_plan(self, row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'plan_id': row['plan_id'],
            'bundle_id': row['bundle_id'],
            'parent_plan_id': row['parent_plan_id'],
            'exposure_lineage_id': row['exposure_lineage_id'],
            'plan_revision': row['plan_revision'],
            'symbol': row['symbol'],
            'direction': row['direction'],
            'cluster_id': row['cluster_id'],
            'conflict_group': row['conflict_group'],
            'state': row['state'],
            'profile_tier': row['profile_tier'],
            'thesis_change_reason': row['thesis_change_reason'],
            'owner_authorized_risk_usd': row['owner_authorized_risk_usd'],
            'regime_revision_seen': row['regime_revision_seen'],
            'cluster_revision_seen': row['cluster_revision_seen'],
            'plan': json.loads(row['plan_json']),
            'dependency': json.loads(row['dependency_json']),
            'decision_ledger': json.loads(row['decision_ledger_json']),
            'created_ms': row['created_ms'],
            'updated_ms': row['updated_ms'],
        }

    def get_plan(self, plan_id: str) -> Optional[Dict[str, Any]]:
        with self._ro() as conn:
            row = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            return self._row_to_plan(row) if row else None

    def list_plans(self, *, states: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        with self._ro() as conn:
            if states:
                st = list(states)
                ph = ','.join('?' for _ in st)
                rows = conn.execute(f'SELECT * FROM plans WHERE state IN ({ph}) ORDER BY created_ms, plan_id', st).fetchall()
            else:
                rows = conn.execute('SELECT * FROM plans ORDER BY created_ms, plan_id').fetchall()
            return [self._row_to_plan(r) for r in rows]

    def update_profile_tier(self, plan_id: str, new_tier: str, *, ts_ms: Optional[int] = None) -> bool:
        """Update adaptive monitoring profile tier without bumping plan_revision."""
        if new_tier not in PROFILE_TIERS:
            raise C05StateError(f'unknown profile_tier: {new_tier!r}')
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            cur = conn.execute(
                'UPDATE plans SET profile_tier=?, updated_ms=? WHERE plan_id=? AND profile_tier!=?',
                (new_tier, now, plan_id, new_tier),
            )
            return cur.rowcount == 1

    def _insert_decision_evidence(
        self,
        conn: sqlite3.Connection,
        evidence: Dict[str, Any],
        *,
        evidence_id: Optional[str] = None,
        ts_ms: int,
        max_rows: int = 10_000,
    ) -> str:
        eid = evidence_id or f'de-{uuid.uuid4().hex[:16]}'
        ts_map = evidence.get('evidence_timestamps') if isinstance(evidence.get('evidence_timestamps'), dict) else {}
        px = evidence.get('price_ref')
        px_val = float(px) if isinstance(px, (int, float)) and not isinstance(px, bool) and math.isfinite(float(px)) else None
        conn.execute(
            """
            INSERT OR IGNORE INTO decision_evidence (
                evidence_id, plan_id, plan_revision, decision_kind, symbol,
                ts_ms, evaluation_ms, observation_end_ms, available_ms,
                reason, price_ref, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid,
                evidence.get('plan_id'),
                evidence.get('plan_revision'),
                str(evidence.get('decision_kind') or 'state_transition')[:64],
                evidence.get('symbol'),
                int(ts_ms),
                ts_map.get('evaluation_ms'),
                ts_map.get('observation_end_ms'),
                ts_map.get('available_ms'),
                str(evidence.get('reason') or '')[:280],
                px_val,
                _dumps(evidence),
            ),
        )
        # Bounded retention: prune oldest rows when exceeding max_rows
        if max_rows > 0:
            cnt = int(conn.execute('SELECT COUNT(*) FROM decision_evidence').fetchone()[0])
            if cnt > max_rows:
                drop = cnt - max_rows
                conn.execute(
                    'DELETE FROM decision_evidence WHERE rowid IN ('
                    'SELECT rowid FROM decision_evidence ORDER BY ts_ms ASC, rowid ASC LIMIT ?'
                    ')',
                    (drop,),
                )
        return eid

    def record_decision_evidence(
        self,
        evidence: Dict[str, Any],
        *,
        evidence_id: Optional[str] = None,
        max_rows: int = 10_000,
        ts_ms: Optional[int] = None,
    ) -> str:
        """Persist a compact material-decision evidence snapshot with bounded retention (RC5 §39)."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        if not isinstance(evidence, dict):
            raise C05StateError('decision evidence must be a dict')
        with self._tx() as conn:
            return self._insert_decision_evidence(conn, evidence, evidence_id=evidence_id, ts_ms=now, max_rows=max_rows)

    def list_decision_evidence(
        self,
        *,
        plan_id: Optional[str] = None,
        decision_kind: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Query persisted material-decision evidence snapshots (newest last or bounded)."""
        clauses: List[str] = []
        params: List[Any] = []
        if plan_id is not None:
            clauses.append('plan_id=?')
            params.append(plan_id)
        if decision_kind is not None:
            clauses.append('decision_kind=?')
            params.append(decision_kind)
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        lim = max(1, min(1000, int(limit)))
        with self._ro() as conn:
            rows = conn.execute(
                f'SELECT * FROM decision_evidence{where} ORDER BY ts_ms ASC, rowid ASC LIMIT ?',
                [*params, lim],
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            out.append({
                'evidence_id': r['evidence_id'],
                'plan_id': r['plan_id'],
                'plan_revision': r['plan_revision'],
                'decision_kind': r['decision_kind'],
                'symbol': r['symbol'],
                'ts_ms': r['ts_ms'],
                'evaluation_ms': r['evaluation_ms'],
                'observation_end_ms': r['observation_end_ms'],
                'available_ms': r['available_ms'],
                'reason': r['reason'],
                'price_ref': r['price_ref'],
                'payload': json.loads(r['payload_json']),
            })
        return out

    def _cancel_obsolete_host_requests_unlocked(
        self,
        conn: sqlite3.Connection,
        plan_id: str,
        *,
        reason: str,
        now_ms: int,
        exclude_request_id: Optional[str] = None,
    ) -> int:
        """Mark active pending/claimed/response_queued tier3 requests obsolete when a plan turns terminal (WP5 5.05).

        When triggered by an in-flight consultation finishing (e.g. action='cancel'), `exclude_request_id`
        prevents self-cancellation so the completing request can still pass active-claim fencing and
        record its terminal outcome atomically while all *other* obsolete requests are cancelled.
        """
        rows = conn.execute(
            "SELECT request_id, status, budget_id, submitted_ms FROM host_requests "
            "WHERE plan_id=? AND kind='tier3_consult' AND status IN ('pending','claimed','response_queued')",
            (plan_id,),
        ).fetchall()
        cancelled = 0
        for r in rows:
            if exclude_request_id is not None and r['request_id'] == exclude_request_id:
                continue
            conn.execute(
                "UPDATE host_requests SET status='cancelled_obsolete', completed_ms=?, error=?, apply_outcome='cancelled_obsolete' WHERE request_id=?",
                (now_ms, f'plan_terminal:{reason}'[:200], r['request_id']),
            )
            if r['budget_id']:
                # Release unbilled budget if never claimed/submitted; keep billed if LLM already ran.
                was_billed = (r['status'] in ('claimed', 'response_queued') or r['submitted_ms'] is not None)
                if not was_billed:
                    conn.execute(
                        "UPDATE consultation_budget SET status='RELEASED', actual_tokens=0, actual_usd=0.0, usage_basis='cancelled_before_dispatch' "
                        "WHERE budget_id=? AND status='RESERVED'",
                        (r['budget_id'],),
                    )
            cancelled += 1
        return cancelled

    def transition_plan(
        self,
        plan_id: str,
        new_state: str,
        *,
        expected_revision: Optional[int] = None,
        reason: str = '',
        profile_tier: Optional[str] = None,
        epistemic_class: str = 'observed_live_shadow_decision',
        event_id: Optional[str] = None,
        evidence: Optional[Dict[str, Any]] = None,
        evaluation_ms: Optional[int] = None,
        ts_ms: Optional[int] = None,
        exclude_request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if new_state not in ALL_PLAN_STATES:
            raise C05StateError(f'unknown plan state: {new_state!r}')
        if epistemic_class not in EPISTEMIC_CLASSES:
            raise C05StateError(f'unknown epistemic_class: {epistemic_class!r}')
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            if row is None:
                raise C05StateError(f'unknown plan_id: {plan_id}')
            cur_state = row['state']
            if cur_state in TERMINAL_STATES:
                raise TerminalStateError(f'immutable terminal state {cur_state} cannot transition to {new_state}')
            if expected_revision is not None and row['plan_revision'] != expected_revision:
                raise RevisionConflictError(f'plan_revision mismatch: expected {expected_revision}, got {row["plan_revision"]}')
            # Prevent orphaning an open position when entering a terminal non-closed state!
            if new_state in ('SUPERSEDED', 'CANCELLED', 'EXPIRED_ENTRY'):
                open_pos = conn.execute(
                    "SELECT position_id FROM positions WHERE plan_id=? AND status='OPEN'",
                    (plan_id,),
                ).fetchone()
                if open_pos is not None:
                    raise C05StateError(
                        f'cannot transition plan {plan_id} with OPEN position {open_pos["position_id"]} to {new_state}; '
                        'use fork_plan_with_position_continuity() or close the position first'
                    )
            new_rev = row['plan_revision'] + 1
            tier = profile_tier if profile_tier in PROFILE_TIERS else row['profile_tier']
            ledger = json.loads(row['decision_ledger_json'])
            ledger.append({'ts_ms': now, 'from': cur_state, 'to': new_state, 'reason': reason, 'epistemic_class': epistemic_class})
            conn.execute(
                'UPDATE plans SET state=?, plan_revision=?, profile_tier=?, decision_ledger_json=?, updated_ms=? WHERE plan_id=?',
                (new_state, new_rev, tier, _dumps(ledger[-64:]), now, plan_id),
            )
            if new_state in TERMINAL_STATES:
                conn.execute(
                    "UPDATE portfolio_reservations SET status='RELEASED', updated_ms=? WHERE plan_id=? AND status='ACTIVE'",
                    (now, plan_id),
                )
                self._cancel_obsolete_host_requests_unlocked(
                    conn, plan_id, reason=reason or new_state, now_ms=now,
                    exclude_request_id=exclude_request_id,
                )
            eid = event_id or f'tr:{plan_id}:{new_rev}:{new_state}'
            conn.execute(
                'INSERT OR IGNORE INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,NULL,?,?,?,?)',
                (eid, plan_id, now, f'STATE_{new_state}', epistemic_class,
                 _dumps({'from': cur_state, 'to': new_state, 'reason': reason})),
            )
            dec_kind = dec_ev_mod.STATE_TO_DECISION_KIND.get(new_state, 'state_transition')
            ev_payload = dict(evidence) if isinstance(evidence, dict) else {}
            ev_ts = dict(ev_payload.get('evidence_timestamps')) if isinstance(ev_payload.get('evidence_timestamps'), dict) else {}
            ev_snap = dec_ev_mod.build_decision_evidence(
                ev_payload.get('decision_kind') or dec_kind,
                plan_id=plan_id,
                plan_revision=new_rev,
                symbol=row['symbol'],
                state_from=cur_state,
                state_to=new_state,
                reason=reason or ev_payload.get('reason'),
                price=ev_payload.get('price_ref'),
                price_snapshot=ev_payload.get('price_snapshot'),
                metrics=ev_payload.get('metrics'),
                observation_end_ms=ev_ts.get('observation_end_ms'),
                available_ms=ev_ts.get('available_ms'),
                evaluation_ms=evaluation_ms if evaluation_ms is not None else ev_ts.get('evaluation_ms'),
                transition_ms=now,
                dispatch_ms=ev_ts.get('dispatch_ms'),
                response_ms=ev_ts.get('response_ms'),
                source_refs=ev_payload.get('source_refs'),
                extra=ev_payload.get('extra'),
            )
            self._insert_decision_evidence(conn, ev_snap, evidence_id=f'ev:{eid}', ts_ms=now)
            updated = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            return self._row_to_plan(updated)

    def revise_plan_in_place(
        self,
        plan_id: str,
        *,
        expected_revision: int,
        updates: Dict[str, Any],
        reason: str,
        is_protective: bool = False,
        max_cluster_risk_usd: Optional[float] = None,
        evidence: Optional[Dict[str, Any]] = None,
        evaluation_ms: Optional[int] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """In-place revision incrementing plan_revision with CAS, position-stop integrity,
        cluster/conflict reservation sync, and cumulative lineage risk enforcement."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            if row is None:
                raise C05StateError(f'unknown plan_id: {plan_id}')
            if row['state'] in TERMINAL_STATES:
                raise TerminalStateError(f'cannot revise terminal plan {plan_id} ({row["state"]})')
            if row['plan_revision'] != expected_revision:
                raise RevisionConflictError(f'expected rev {expected_revision}, actual {row["plan_revision"]}')
            # S3-10: Explicitly reject unsupported direction changes rather than silently ignoring them!
            if 'direction' in updates and updates['direction'] != row['direction']:
                raise C05StateError(
                    f'direction change ({row["direction"]!r} -> {updates["direction"]!r}) is not supported in revise_plan_in_place; '
                    'use fork_new_plan or close/cancel instead'
                )
            if 'execution_authorized' in updates and updates['execution_authorized'] is not False:
                raise C05StateError('execution_authorized must remain false')
            plan_obj = json.loads(row['plan_json'])
            dep_obj = json.loads(row['dependency_json'])
            if isinstance(dep_obj, dict) and dep_obj and not isinstance(plan_obj.get('market_dependency_profile'), dict):
                plan_obj['market_dependency_profile'] = copy.deepcopy(dep_obj)
            elif isinstance(dep_obj, dict) and isinstance(plan_obj.get('market_dependency_profile'), dict):
                if 'dependency_revision' in dep_obj and 'dependency_revision' not in plan_obj['market_dependency_profile']:
                    plan_obj['market_dependency_profile']['dependency_revision'] = dep_obj['dependency_revision']
            plan_obj = merge_plan_updates(
                plan_obj,
                updates,
                drop_none_keys=False,
                bump_dependency_revision=('market_dependency_profile' in updates and isinstance(updates.get('market_dependency_profile'), dict)),
            )
            if plan_obj.get('execution_authorized') is not False:
                raise C05StateError('execution_authorized must remain false')
            if isinstance(plan_obj.get('market_dependency_profile'), dict):
                dep_obj = copy.deepcopy(plan_obj['market_dependency_profile'])
            open_pos = conn.execute(
                "SELECT * FROM positions WHERE plan_id=? AND status='OPEN'", (plan_id,)
            ).fetchone()
            # S3-09: Never allow stop_level=None or non-positive stop on an OPEN position (prevents plan/position divergence!)
            new_stop = (plan_obj.get('stops_and_targets') or {}).get('stop_level')
            if open_pos is not None:
                if (
                    new_stop is None
                    or isinstance(new_stop, bool)
                    or not isinstance(new_stop, (int, float))
                    or not math.isfinite(float(new_stop))
                    or float(new_stop) <= 0.0
                ):
                    raise RiskInvariantError(
                        f'cannot clear or invalidate stop_level ({new_stop!r}) while simulated position {open_pos["position_id"]} is OPEN'
                    )
            # Deterministically evaluate cumulative risk across the ENTIRE exposure lineage
            # (NEVER trust caller/LLM `is_protective=True` as a blanket bypass!).
            new_max_risk = float((plan_obj.get('sizing_and_costs') or {}).get('max_dollar_risk_usd') or row['owner_authorized_risk_usd'])
            before_lin = self._lineage_risk_snapshot(conn, row['exposure_lineage_id'])
            after_lin = self._lineage_risk_snapshot(
                conn,
                row['exposure_lineage_id'],
                override_open_plan_id=plan_id,
                override_stop_level=float(new_stop) if new_stop is not None else None,
                override_direction=row['direction'],
            )
            auth_risk = before_lin['owner_authorized_risk_usd']
            # No flag may ever inflate owner_authorized_risk_usd!
            if new_max_risk > auth_risk + 1e-6:
                raise RiskInvariantError(
                    f'discretionary revision cannot raise authorized risk ({new_max_risk} > {auth_risk})'
                )
            has_open = before_lin['open_position_count'] > 0
            strictly_risk_reducing = (
                has_open
                and after_lin['remaining_modeled_downside_usd'] < before_lin['remaining_modeled_downside_usd'] - 1e-6
                and after_lin['cumulative_risk_usd'] < before_lin['cumulative_risk_usd'] - 1e-6
            )
            if after_lin['cumulative_risk_usd'] > auth_risk + 1e-6:
                if not strictly_risk_reducing:
                    raise RiskInvariantError(
                        f'revised plan breaches cumulative lineage risk: '
                        f'{after_lin["cumulative_risk_usd"]} > {auth_risk} '
                        f'(before={before_lin["cumulative_risk_usd"]}, strictly_risk_reducing={strictly_risk_reducing})'
                    )
            if not has_open:
                prior_consumed = before_lin['realized_loss_usd'] + before_lin['incurred_net_costs_usd']
                if prior_consumed + new_max_risk > auth_risk + 1e-6:
                    raise RiskInvariantError(
                        f'pre-entry revision risk exceeds remaining exposure-lineage capacity: '
                        f'{round(prior_consumed + new_max_risk, 6)} > {auth_risk}'
                    )
            # S3-10: Synchronize legitimate cluster_id / conflict_group revisions with portfolio_reservations atomically!
            new_cluster = row['cluster_id']
            if 'cluster_id' in updates:
                new_cluster = updates['cluster_id']
            elif 'cluster_ids' in updates and isinstance(updates['cluster_ids'], list):
                new_cluster = updates['cluster_ids'][0] if updates['cluster_ids'] else None
            new_cg = updates['conflict_group'] if 'conflict_group' in updates else row['conflict_group']
            active_res = conn.execute(
                "SELECT reserved_risk_usd, cluster_id, conflict_group FROM portfolio_reservations WHERE plan_id=? AND status='ACTIVE'",
                (plan_id,),
            ).fetchone()
            target_res_risk = (
                min(float(active_res['reserved_risk_usd']), new_max_risk)
                if (active_res is not None and open_pos is None and new_max_risk > 0.0)
                else (float(active_res['reserved_risk_usd']) if active_res is not None else 0.0)
            )
            old_clusters = self._risk_clusters(json.loads(row['plan_json']), row['cluster_id'])
            new_clusters = self._risk_clusters(plan_obj, new_cluster)
            if active_res is not None and (
                new_cluster != active_res['cluster_id']
                or new_clusters != old_clusters
                or new_cg != active_res['conflict_group']
                or abs(target_res_risk - float(active_res['reserved_risk_usd'])) > 1e-6
            ):
                if new_cg:
                    cg_hit = conn.execute(
                        "SELECT plan_id FROM portfolio_reservations WHERE conflict_group=? AND status='ACTIVE' AND plan_id!=?",
                        (new_cg, plan_id),
                    ).fetchone()
                    if cg_hit is not None:
                        raise RiskInvariantError(
                            f'revised conflict_group {new_cg!r} already occupied by active plan {cg_hit["plan_id"]}'
                        )
                added_clusters = new_clusters - old_clusters
                if added_clusters and max_cluster_risk_usd is not None:
                    active_by_cluster = self._active_risk_by_cluster(conn, exclude_plan_id=plan_id)
                    for cluster in sorted(added_clusters):
                        if active_by_cluster.get(cluster, 0.0) + target_res_risk > max_cluster_risk_usd + 1e-6:
                            raise RiskInvariantError(f'revised cluster {cluster!r} exceeds capacity')
                conn.execute(
                    "UPDATE portfolio_reservations SET cluster_id=?, conflict_group=?, reserved_risk_usd=?, updated_ms=? WHERE plan_id=? AND status='ACTIVE'",
                    (new_cluster, new_cg, target_res_risk, now, plan_id),
                )
            new_rev = row['plan_revision'] + 1
            ledger = json.loads(row['decision_ledger_json'])
            ledger.append({
                'ts_ms': now, 'action': 'revise_plan', 'rev': new_rev, 'reason': reason,
                'strictly_risk_reducing': strictly_risk_reducing,
                'cumulative_risk_before_usd': before_lin['cumulative_risk_usd'],
                'cumulative_risk_after_usd': after_lin['cumulative_risk_usd'],
            })
            conn.execute(
                'UPDATE plans SET plan_revision=?, cluster_id=?, conflict_group=?, plan_json=?, dependency_json=?, decision_ledger_json=?, updated_ms=? WHERE plan_id=?',
                (new_rev, new_cluster, new_cg, _dumps(plan_obj), _dumps(dep_obj), _dumps(ledger[-64:]), now, plan_id),
            )
            if new_stop is not None and open_pos is not None:
                conn.execute("UPDATE positions SET stop_level=? WHERE plan_id=? AND status='OPEN'", (float(new_stop), plan_id))
            conn.execute(
                'INSERT OR IGNORE INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,NULL,?,?,?,?)',
                (f'rev:{plan_id}:{new_rev}', plan_id, now, 'PLAN_REVISED', 'observed_live_shadow_decision',
                 _dumps({'rev': new_rev, 'reason': reason, 'keys': sorted(updates.keys())})),
            )
            ev_payload = dict(evidence) if isinstance(evidence, dict) else {}
            ev_ts = dict(ev_payload.get('evidence_timestamps')) if isinstance(ev_payload.get('evidence_timestamps'), dict) else {}
            ev_extra = {'updated_keys': ','.join(sorted(updates.keys()))[:160], 'strictly_risk_reducing': strictly_risk_reducing}
            if isinstance(ev_payload.get('extra'), dict):
                ev_extra.update(ev_payload['extra'])
            ev_snap = dec_ev_mod.build_decision_evidence(
                'material_revision',
                plan_id=plan_id,
                plan_revision=new_rev,
                symbol=row['symbol'],
                state_from=row['state'],
                state_to=row['state'],
                reason=reason,
                price=ev_payload.get('price_ref'),
                price_snapshot=ev_payload.get('price_snapshot'),
                metrics=ev_payload.get('metrics'),
                observation_end_ms=ev_ts.get('observation_end_ms'),
                available_ms=ev_ts.get('available_ms'),
                evaluation_ms=evaluation_ms if evaluation_ms is not None else ev_ts.get('evaluation_ms'),
                transition_ms=now,
                dispatch_ms=ev_ts.get('dispatch_ms'),
                response_ms=ev_ts.get('response_ms'),
                source_refs=ev_payload.get('source_refs'),
                extra=ev_extra,
            )
            self._insert_decision_evidence(conn, ev_snap, evidence_id=f'ev:rev:{plan_id}:{new_rev}', ts_ms=now)
            return self._row_to_plan(conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone())

    def apply_move_protection_atomic(
        self,
        plan_id: str,
        *,
        position_id: str,
        event_id: str,
        new_stop_level: float,
        reason: str,
        expected_revision: Optional[int] = None,
        legacy_event_ids: Iterable[str] = (),
        epistemic_class: str = 'observed_live_shadow_decision',
        rule_id: Optional[str] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically record MOVE_PROTECTION event, revise plan stop_level, and update open position stop.

        Eliminates the split-transaction hazard where a crash between event insertion and
        stop revision permanently suppresses protective stop updates on retry.
        """
        now = _now_ms() if ts_ms is None else int(ts_ms)
        if (
            new_stop_level is None
            or isinstance(new_stop_level, bool)
            or not isinstance(new_stop_level, (int, float))
            or not math.isfinite(float(new_stop_level))
            or float(new_stop_level) <= 0.0
        ):
            raise RiskInvariantError(f'invalid protective stop_level: {new_stop_level!r}')
        stop_f = round(float(new_stop_level), 8)
        if stop_f <= 0.0:
            raise RiskInvariantError('protective stop_level is below supported price precision')
        check_ids = [str(event_id)] + [str(eid) for eid in (legacy_event_ids or ()) if eid]
        with self._tx() as conn:
            for cid in check_ids:
                if conn.execute('SELECT 1 FROM events WHERE event_id=?', (cid,)).fetchone() is not None:
                    row_cur = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
                    pos_cur = conn.execute('SELECT * FROM positions WHERE position_id=?', (position_id,)).fetchone()
                    return {
                        'status': 'duplicate_ignored',
                        'applied': False,
                        'event_id': cid,
                        'plan': self._row_to_plan(row_cur) if row_cur is not None else None,
                        'position': dict(pos_cur) if pos_cur is not None else None,
                        'execution_authorized': False,
                    }
            row = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            if row is None:
                raise C05StateError(f'unknown plan_id: {plan_id}')
            if row['state'] in TERMINAL_STATES:
                raise TerminalStateError(f'cannot move protection on terminal plan {plan_id} ({row["state"]})')
            if expected_revision is not None and row['plan_revision'] != int(expected_revision):
                raise RevisionConflictError(f'expected rev {expected_revision}, actual {row["plan_revision"]}')
            open_pos = conn.execute(
                "SELECT * FROM positions WHERE position_id=? AND plan_id=? AND status='OPEN'",
                (position_id, plan_id),
            ).fetchone()
            if open_pos is None:
                raise C05StateError(f'open position not found for MOVE_PROTECTION: {position_id} ({plan_id})')
            if open_pos['direction'] != row['direction']:
                raise RiskInvariantError('open position direction disagrees with its protective plan')
            plan_obj = json.loads(row['plan_json'])
            if plan_obj.get('execution_authorized') is not False:
                raise C05StateError('execution_authorized must remain false')
            before_lin = self._lineage_risk_snapshot(conn, row['exposure_lineage_id'])
            after_lin = self._lineage_risk_snapshot(
                conn,
                row['exposure_lineage_id'],
                override_open_plan_id=plan_id,
                override_stop_level=stop_f,
                override_direction=row['direction'],
            )
            auth_risk = before_lin['owner_authorized_risk_usd']
            strictly_risk_reducing = (
                after_lin['remaining_modeled_downside_usd'] < before_lin['remaining_modeled_downside_usd'] - 1e-6
                and after_lin['cumulative_risk_usd'] < before_lin['cumulative_risk_usd'] - 1e-6
            )
            if after_lin['cumulative_risk_usd'] > auth_risk + 1e-6 and not strictly_risk_reducing:
                raise RiskInvariantError(
                    f'MOVE_PROTECTION breaches cumulative lineage risk: '
                    f'{after_lin["cumulative_risk_usd"]} > {auth_risk}'
                )
            sat_new = dict(plan_obj.get('stops_and_targets') or {})
            old_stop = open_pos['stop_level']
            sat_new['stop_level'] = stop_f
            plan_obj['stops_and_targets'] = sat_new
            new_rev = row['plan_revision'] + 1
            ledger = json.loads(row['decision_ledger_json'])
            ledger.append({
                'ts_ms': now, 'action': 'move_protection', 'rev': new_rev, 'reason': reason,
                'old_stop': old_stop, 'new_stop': stop_f, 'rule_id': rule_id,
                'strictly_risk_reducing': strictly_risk_reducing,
            })
            conn.execute(
                'UPDATE plans SET plan_revision=?, plan_json=?, decision_ledger_json=?, updated_ms=? WHERE plan_id=?',
                (new_rev, _dumps(plan_obj), _dumps(ledger[-64:]), now, plan_id),
            )
            conn.execute(
                "UPDATE positions SET stop_level=? WHERE position_id=? AND status='OPEN'",
                (stop_f, position_id),
            )
            conn.execute(
                'INSERT INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (
                    event_id, plan_id, position_id, now, 'MOVE_PROTECTION', epistemic_class,
                    _dumps({'old_stop': old_stop, 'new_stop': stop_f, 'rule_id': rule_id, 'reason': reason, 'plan_revision': new_rev}),
                ),
            )
            ev_snap = dec_ev_mod.build_decision_evidence(
                'protective_action',
                plan_id=plan_id,
                plan_revision=new_rev,
                symbol=row['symbol'],
                state_from=row['state'],
                state_to=row['state'],
                reason=reason,
                evaluation_ms=now,
                transition_ms=now,
                metrics={'old_stop': old_stop, 'new_stop': stop_f},
                extra={'action': 'MOVE_PROTECTION', 'rule_id': rule_id, 'epistemic_class': epistemic_class},
            )
            self._insert_decision_evidence(conn, ev_snap, evidence_id=f'ev:move:{event_id}', ts_ms=now)
            upd_plan = self._row_to_plan(conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone())
            upd_pos = dict(conn.execute('SELECT * FROM positions WHERE position_id=?', (position_id,)).fetchone())
            return {
                'status': 'applied',
                'applied': True,
                'event_id': event_id,
                'old_stop_level': old_stop,
                'new_stop_level': stop_f,
                'plan': upd_plan,
                'position': upd_pos,
                'execution_authorized': False,
            }

    def fork_plan_with_position_continuity(
        self,
        parent_plan_id: str,
        *,
        expected_revision: int,
        new_plan: Dict[str, Any],
        thesis_change_reason: str,
        open_position_action: str = 'transfer',
        max_cluster_risk_usd: Optional[float] = None,
        exclude_request_id: Optional[str] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Fork a materially new thesis linked via parent_plan_id + exposure_lineage_id.

        Preserves cumulative lineage risk (including realistic exit costs; never
        resetting budget on a fork), atomically validates/updates cluster_id &
        conflict_group on reservations, and guarantees uninterrupted management
        of any open simulated position!
        """
        if not thesis_change_reason or not thesis_change_reason.strip():
            raise C05StateError('thesis_change_reason required for fork_new_plan')
        if new_plan.get('execution_authorized') is not False:
            raise C05StateError('execution_authorized must remain false')
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            parent = conn.execute('SELECT * FROM plans WHERE plan_id=?', (parent_plan_id,)).fetchone()
            if parent is None:
                raise C05StateError(f'unknown parent_plan_id: {parent_plan_id}')
            if parent['state'] in TERMINAL_STATES:
                raise TerminalStateError(f'cannot fork terminal plan {parent_plan_id} ({parent["state"]})')
            if parent['plan_revision'] != expected_revision:
                raise RevisionConflictError(f'expected rev {expected_revision}, got {parent["plan_revision"]}')
            lineage_id = parent['exposure_lineage_id']
            open_pos = conn.execute(
                "SELECT * FROM positions WHERE plan_id=? AND status='OPEN'", (parent_plan_id,)
            ).fetchone()
            if open_pos is not None and open_position_action != 'transfer':
                raise C05StateError('open simulated position must be explicitly transferred or closed before forking')
            child_id = new_plan.get('plan_id') or f'c05fork-{uuid.uuid4().hex[:16]}'
            child_risk = float((new_plan.get('sizing_and_costs') or {}).get('max_dollar_risk_usd') or parent['owner_authorized_risk_usd'])
            child_stop = (new_plan.get('stops_and_targets') or {}).get('stop_level')
            before_lin = self._lineage_risk_snapshot(conn, lineage_id)
            lin = self._lineage_risk_snapshot(
                conn,
                lineage_id,
                override_open_plan_id=parent_plan_id if open_pos is not None else None,
                override_stop_level=float(child_stop) if (open_pos is not None and child_stop is not None) else None,
                override_direction=new_plan.get('direction', parent['direction']),
            )
            auth_risk = before_lin['owner_authorized_risk_usd']
            # Do NOT reset or inflate cumulative risk budget on a fork!
            if child_risk > auth_risk + 1e-6:
                raise RiskInvariantError(
                    f'fork cannot increase exposure-lineage authorized risk ({child_risk} > {auth_risk})'
                )
            if open_pos is not None:
                strictly_reducing = (
                    lin['remaining_modeled_downside_usd'] < before_lin['remaining_modeled_downside_usd'] - 1e-6
                    and lin['cumulative_risk_usd'] < before_lin['cumulative_risk_usd'] - 1e-6
                )
                if lin['cumulative_risk_usd'] > auth_risk + 1e-6 and not strictly_reducing:
                    raise RiskInvariantError(
                        f'fork breaches cumulative lineage risk with transferred position: {lin["cumulative_risk_usd"]} > {auth_risk}'
                    )
            else:
                consumed_prior = lin['realized_loss_usd'] + lin['incurred_net_costs_usd'] + lin['remaining_modeled_downside_usd']
                if consumed_prior + child_risk > auth_risk + 1e-6:
                    raise RiskInvariantError(
                        f'fork risk exceeds remaining exposure-lineage capacity: '
                        f'{round(consumed_prior + child_risk, 6)} > {auth_risk}'
                    )
            # Honor & atomically validate proposed cluster_id / conflict_group changes (never silently drop!)
            raw_cl = new_plan.get('cluster_id') if 'cluster_id' in new_plan else (
                (new_plan.get('cluster_ids') or [None])[0] if isinstance(new_plan.get('cluster_ids'), list) else parent['cluster_id']
            )
            child_cluster = raw_cl if raw_cl is not None else parent['cluster_id']
            child_conflict = new_plan['conflict_group'] if 'conflict_group' in new_plan else parent['conflict_group']
            if open_pos is not None:
                active_res = conn.execute(
                    "SELECT * FROM portfolio_reservations WHERE plan_id=? AND status='ACTIVE'", (parent_plan_id,)
                ).fetchone()
                if child_conflict:
                    conf_hit = conn.execute(
                        "SELECT plan_id FROM portfolio_reservations WHERE conflict_group=? AND status='ACTIVE' AND plan_id!=?",
                        (child_conflict, parent_plan_id),
                    ).fetchone()
                    if conf_hit is not None:
                        raise RiskInvariantError(
                            f'fork conflict_group {child_conflict!r} already active on plan {conf_hit["plan_id"]}'
                        )
                added_clusters = self._risk_clusters(new_plan, child_cluster) - self._risk_clusters(
                    json.loads(parent['plan_json']), parent['cluster_id'],
                )
                if active_res is not None and max_cluster_risk_usd is not None and added_clusters:
                    active_by_cluster = self._active_risk_by_cluster(conn, exclude_plan_id=parent_plan_id)
                    for cluster in sorted(added_clusters):
                        if active_by_cluster.get(cluster, 0.0) + float(active_res['reserved_risk_usd']) > max_cluster_risk_usd + 1e-6:
                            raise RiskInvariantError(f'fork cluster_id {cluster!r} risk cap exceeded')
            child_state = 'SIM_POSITION_OPEN' if open_pos is not None else 'ARMED'
            child_obj = copy.deepcopy(new_plan)
            child_obj['plan_id'] = child_id
            child_obj['parent_plan_id'] = parent_plan_id
            child_obj['exposure_lineage_id'] = lineage_id
            child_obj['cluster_id'] = child_cluster
            child_obj['conflict_group'] = child_conflict
            child_obj['thesis_change_reason'] = thesis_change_reason
            child_obj['execution_authorized'] = False
            conn.execute(
                """
                INSERT INTO plans (
                    plan_id, bundle_id, parent_plan_id, exposure_lineage_id, plan_revision,
                    symbol, direction, cluster_id, conflict_group, state, profile_tier,
                    thesis_change_reason, owner_authorized_risk_usd, regime_revision_seen,
                    cluster_revision_seen, plan_json, dependency_json, decision_ledger_json,
                    created_ms, updated_ms
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    child_id, parent['bundle_id'], parent_plan_id, lineage_id,
                    parent['symbol'], new_plan.get('direction', parent['direction']),
                    child_cluster, child_conflict, child_state,
                    'active' if open_pos is not None else 'sentinel',
                    thesis_change_reason, parent['owner_authorized_risk_usd'],
                    parent['regime_revision_seen'], parent['cluster_revision_seen'],
                    _dumps(child_obj), _dumps(new_plan.get('market_dependency_profile') or json.loads(parent['dependency_json'])),
                    _dumps([{'ts_ms': now, 'action': 'fork_created', 'parent': parent_plan_id, 'reason': thesis_change_reason}]),
                    now, now,
                ),
            )
            transferred_pos_id = None
            if open_pos is not None:
                transferred_pos_id = open_pos['position_id']
                conn.execute('UPDATE positions SET plan_id=?, stop_level=? WHERE position_id=?',
                             (child_id, float(child_stop) if child_stop is not None else open_pos['stop_level'], transferred_pos_id))
                conn.execute(
                    "UPDATE portfolio_reservations SET plan_id=?, cluster_id=?, conflict_group=?, updated_ms=? WHERE plan_id=? AND status='ACTIVE'",
                    (child_id, child_cluster, child_conflict, now, parent_plan_id),
                )
            else:
                conn.execute(
                    "UPDATE portfolio_reservations SET status='RELEASED', updated_ms=? WHERE plan_id=? AND status='ACTIVE'",
                    (now, parent_plan_id),
                )
            # Mark parent SUPERSEDED atomically (position already transferred!).
            p_ledger = json.loads(parent['decision_ledger_json'])
            p_ledger.append({'ts_ms': now, 'action': 'superseded_by_fork', 'child_plan_id': child_id, 'reason': thesis_change_reason})
            conn.execute(
                "UPDATE plans SET state='SUPERSEDED', plan_revision=?, thesis_change_reason=?, decision_ledger_json=?, updated_ms=? WHERE plan_id=?",
                (parent['plan_revision'] + 1, thesis_change_reason, _dumps(p_ledger[-64:]), now, parent_plan_id),
            )
            self._cancel_obsolete_host_requests_unlocked(
                conn,
                parent_plan_id,
                reason=f'plan_superseded_by_fork:{child_id}',
                now_ms=now,
                exclude_request_id=exclude_request_id,
            )
            conn.execute(
                'INSERT OR IGNORE INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (f'fork:{parent_plan_id}:{child_id}', child_id, transferred_pos_id, now, 'PLAN_FORKED',
                 'observed_live_shadow_decision',
                 _dumps({'parent_plan_id': parent_plan_id, 'child_plan_id': child_id, 'transferred_position_id': transferred_pos_id, 'reason': thesis_change_reason})),
            )
            return {
                'parent_plan_id': parent_plan_id,
                'child_plan_id': child_id,
                'exposure_lineage_id': lineage_id,
                'transferred_position_id': transferred_pos_id,
                'child_state': child_state,
            }

    # --- Exposure-lineage & portfolio risk summaries ---
    def _lineage_risk_snapshot(
        self,
        conn: sqlite3.Connection,
        exposure_lineage_id: str,
        *,
        override_open_plan_id: Optional[str] = None,
        override_stop_level: Optional[float] = None,
        override_direction: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Aggregate realized losses, incurred costs, and remaining downside across ALL positions in a lineage."""
        plan_rows = conn.execute(
            'SELECT plan_id, owner_authorized_risk_usd FROM plans WHERE exposure_lineage_id=? ORDER BY created_ms ASC',
            (exposure_lineage_id,),
        ).fetchall()
        auth_risk = float(plan_rows[0]['owner_authorized_risk_usd']) if plan_rows else 0.0
        pos_rows = conn.execute(
            'SELECT * FROM positions WHERE exposure_lineage_id=?', (exposure_lineage_id,)
        ).fetchall()
        realized_loss = 0.0
        realized_pnl = 0.0
        incurred_fees = 0.0
        incurred_funding_cost = 0.0
        incurred_funding_net = 0.0
        rem_downside = 0.0
        open_count = 0
        for p in pos_rows:
            realized_loss += float(p['realized_loss_usd'])
            realized_pnl += float(p['realized_pnl_usd'])
            incurred_fees += float(p['incurred_fees_usd'])
            f_val = float(p['incurred_funding_usd'])
            incurred_funding_net += f_val
            incurred_funding_cost += max(0.0, f_val)
            if p['status'] == 'OPEN':
                open_count += 1
                stop_lv = p['stop_level']
                direction = p['direction']
                if override_open_plan_id is not None and p['plan_id'] == override_open_plan_id:
                    if override_stop_level is not None:
                        stop_lv = override_stop_level
                    if override_direction is not None:
                        direction = override_direction
                # Realistic estimated adverse exit cost (taker fee + adverse slippage assumption).
                try:
                    assump = json.loads(p['assumptions_json']) if p['assumptions_json'] else {}
                except Exception:
                    assump = {}
                taker_bps = float(assump.get('taker_bps') if assump.get('taker_bps') is not None else 5.0)
                slip_bps = max(5.0, float(assump.get('slippage_bps') or 0.0))
                exit_cost_bps = taker_bps + slip_bps
                rem_downside += compute_remaining_downside_usd(
                    direction=direction,
                    entry_price=float(p['entry_avg_price']),
                    qty_remaining=float(p['qty_remaining']),
                    stop_level=(float(stop_lv) if stop_lv is not None else None),
                    est_exit_cost_bps=exit_cost_bps,
                )
        net_costs = round(incurred_fees + incurred_funding_cost, 6)
        cum_risk = compute_cumulative_lineage_risk(
            realized_loss_usd=realized_loss,
            incurred_net_costs_usd=net_costs,
            remaining_modeled_downside_usd=rem_downside,
        )
        return {
            'exposure_lineage_id': exposure_lineage_id,
            'owner_authorized_risk_usd': round(auth_risk, 6),
            'position_count': len(pos_rows),
            'open_position_count': open_count,
            'realized_pnl_usd': round(realized_pnl, 6),
            'realized_loss_usd': round(realized_loss, 6),
            'incurred_fees_usd': round(incurred_fees, 6),
            'incurred_funding_net_usd': round(incurred_funding_net, 6),
            'incurred_net_costs_usd': net_costs,
            'remaining_modeled_downside_usd': round(rem_downside, 6),
            'cumulative_risk_usd': cum_risk,
            'remaining_risk_capacity_usd': round(max(0.0, auth_risk - cum_risk), 6),
        }

    def get_lineage_risk_summary(self, exposure_lineage_id: str) -> Dict[str, Any]:
        with self._ro() as conn:
            return self._lineage_risk_snapshot(conn, exposure_lineage_id)

    def get_portfolio_risk_summary(
        self,
        *,
        max_portfolio_risk_usd: float,
        max_cluster_risk_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Snapshot active aggregate, committed-position, working-order, per-cluster, and conflict-group risk capacity."""
        with self._ro() as conn:
            rows = conn.execute(
                """
                SELECT r.plan_id, r.cluster_id, r.conflict_group, r.reserved_risk_usd,
                       p.state AS plan_state, p.plan_json,
                       EXISTS(
                           SELECT 1 FROM positions pos
                           WHERE pos.plan_id = r.plan_id AND pos.status = 'OPEN'
                       ) AS has_open_position
                FROM portfolio_reservations r
                LEFT JOIN plans p ON p.plan_id = r.plan_id
                WHERE r.status = 'ACTIVE'
                """
            ).fetchall()
        active_total = 0.0
        committed_total = 0.0
        working_order_total = 0.0
        by_cluster: Dict[str, Dict[str, float]] = {}
        conflicts: List[str] = []
        for r in rows:
            amt = float(r['reserved_risk_usd'])
            active_total = round(active_total + amt, 6)
            is_committed = bool(r['has_open_position']) or (r['plan_state'] in OPEN_POSITION_STATES)
            if is_committed:
                committed_total = round(committed_total + amt, 6)
            else:
                working_order_total = round(working_order_total + amt, 6)
            for cid in sorted(self._risk_clusters(json.loads(r['plan_json'] or '{}'), r['cluster_id'])):
                c_ent = by_cluster.setdefault(cid, {'active': 0.0, 'committed': 0.0, 'working': 0.0})
                c_ent['active'] = round(c_ent['active'] + amt, 6)
                if is_committed:
                    c_ent['committed'] = round(c_ent['committed'] + amt, 6)
                else:
                    c_ent['working'] = round(c_ent['working'] + amt, 6)
            if r['conflict_group'] and r['conflict_group'] not in conflicts:
                conflicts.append(r['conflict_group'])
        cluster_capacity = {
            cid: {
                'active_risk_usd': ent['active'],
                'committed_position_risk_usd': ent['committed'],
                'working_order_risk_usd': ent['working'],
                'max_cluster_risk_usd': max_cluster_risk_usd,
                'remaining_risk_usd': (round(max(0.0, float(max_cluster_risk_usd) - ent['active']), 6) if max_cluster_risk_usd is not None else None),
                'available_risk_usd': (round(max(0.0, float(max_cluster_risk_usd) - ent['active']), 6) if max_cluster_risk_usd is not None else None),
            }
            for cid, ent in sorted(by_cluster.items())
        }
        remaining = round(max(0.0, float(max_portfolio_risk_usd) - active_total), 6)
        return {
            'max_portfolio_risk_usd': float(max_portfolio_risk_usd),
            'active_portfolio_risk_usd': active_total,
            'committed_position_risk_usd': committed_total,
            'working_order_risk_usd': working_order_total,
            'remaining_portfolio_risk_usd': remaining,
            'available_portfolio_risk_usd': remaining,
            'max_cluster_risk_usd': float(max_cluster_risk_usd) if max_cluster_risk_usd is not None else None,
            'cluster_risk': cluster_capacity,
            'active_conflict_groups': sorted(conflicts),
            'active_reservation_count': len(rows),
        }

    # --- Positions & idempotent shadow event application ---
    def pending_funding_boundaries(self, now_ms: int) -> Dict[str, List[int]]:
        """Find the oldest retained due boundaries without a booked settlement."""
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT DISTINCT p.symbol,e.ts_ms FROM positions p JOIN events e ON e.position_id=p.position_id "
                "WHERE e.event_type='SIM_FUNDING_EXPECTED' AND e.ts_ms>? AND e.ts_ms<=? "
                "AND NOT EXISTS (SELECT 1 FROM events booked "
                "WHERE booked.event_id='fund:'||p.position_id||':'||e.ts_ms) "
                'ORDER BY e.ts_ms,p.symbol LIMIT 256',
                (max(0, now_ms - 30 * 86_400_000), now_ms),
            ).fetchall()
        pending: Dict[str, List[int]] = {}
        for row in rows:
            pending.setdefault(row['symbol'], []).append(row['ts_ms'])
        return pending

    def read_plan_lifecycle(self, plan_id: str, *, max_events: int = 256) -> Dict[str, Any]:
        """Project existing lifecycle records with provenance and explicit gaps."""
        if type(max_events) is not int or not 1 <= max_events <= 1024:
            raise ValueError('max_events must be an integer between 1 and 1024')
        with self._ro() as conn:
            state = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            if state is None:
                return {'status': 'plan_unavailable', 'plan_id': plan_id}
            plan = json.loads(state['plan_json'])
            intake = conn.execute(
                'SELECT consumed_ms,c04_run_id FROM handover_intake WHERE bundle_id=?', (state['bundle_id'],)
            ).fetchone()
            rows = conn.execute(
                'SELECT event_id,event_type,ts_ms,position_id,epistemic_class,payload_json '
                'FROM events WHERE plan_id=? ORDER BY ts_ms,rowid LIMIT ?', (plan_id, max_events + 1),
            ).fetchall()
            positions = conn.execute(
                'SELECT position_id,opened_ms,closed_ms,qty_remaining,incurred_fees_usd,'
                'incurred_funding_usd,realized_pnl_usd FROM positions WHERE plan_id=? ORDER BY opened_ms',
                (plan_id,),
            ).fetchall()
        points = []
        first_armed = eligibility = submission = fill = None
        booked = set()
        expected = set()
        for row in rows[:max_events]:
            payload = json.loads(row['payload_json'])
            event_type = row['event_type']
            at = row['ts_ms']
            if event_type == 'PLAN_ARMED' and payload.get('state') in ('MONITOR_ONLY', 'SUSPENDED'):
                event_type = 'PLAN_' + payload['state']
            if first_armed is None and (event_type in ('PLAN_ARMED', 'STATE_ARMED')
                                        or payload.get('to') == 'ARMED'):
                first_armed = at
            if eligibility is None and (event_type in ('ENTRY_ELIGIBLE', 'STATE_ENTRY_ELIGIBLE')
                                        or payload.get('to') == 'ENTRY_ELIGIBLE'):
                eligibility = at
            if submission is None and (event_type in ('SIM_ORDER_SUBMITTED', 'STATE_SIM_ORDER_SUBMITTED')
                                       or payload.get('to') == 'SIM_ORDER_SUBMITTED'):
                submission = at
            if fill is None and event_type == 'SIM_FILL':
                fill = at
            if event_type == 'SIM_FUNDING_EXPECTED':
                expected.add((row['position_id'], at))
            if event_type == 'SIM_FUNDING_ACCRUAL' and payload.get('settlement_status') in (
                    'verified_booked', 'verified_zero_booked'):
                booked.add((row['position_id'], at))
            points.append({
                'event_id': row['event_id'], 'event_type': event_type, 'recorded_event_type': row['event_type'],
                'ts_ms': at, 'position_id': row['position_id'], 'epistemic_class': row['epistemic_class'],
                'data': {k: payload[k] for k in (
                    'state', 'from', 'to', 'reason', 'disposition', 'fill_price', 'fill_qty',
                    'exit_price', 'exit_qty', 'qty_remaining_after', 'settlement_status',
                ) if k in payload},
            })
        return {
            'status': 'recorded', 'plan_id': plan_id, 'opportunity_id': plan.get('opportunity_id'),
            'bundle_id': state['bundle_id'], 'state': state['state'], 'as_recorded': True,
            'c04_run_id': intake['c04_run_id'] if intake else None,
            'intake_ms': intake['consumed_ms'] if intake else None,
            'recorded_plan_geometry': {key: plan.get(key) for key in ('entry', 'stops_and_targets', 'sizing_and_costs')},
            'first_armed_ms': first_armed, 'first_eligible_ms': eligibility,
            'first_submission_ms': submission, 'first_fill_ms': fill,
            'eligibility_to_fill_ms': fill - eligibility if fill is not None and eligibility is not None and fill >= eligibility else None,
            'events': points, 'events_truncated': len(rows) > max_events,
            'positions': [dict(p) for p in positions],
            'booked_verified_funding_count': len(booked),
            'unresolved_expected_funding': sorted(expected - booked),
            'funding_coverage_status': 'incomplete' if expected - booked else 'full_lifecycle_coverage_unverified',
            'verified_net_pnl_usd': None,
        }

    def get_open_position(self, plan_id: str) -> Optional[Dict[str, Any]]:
        with self._ro() as conn:
            row = conn.execute("SELECT * FROM positions WHERE plan_id=? AND status='OPEN'", (plan_id,)).fetchone()
            return dict(row) if row else None

    def list_positions(self, *, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._ro() as conn:
            if status:
                rows = conn.execute('SELECT * FROM positions WHERE status=? ORDER BY opened_ms', (status,)).fetchall()
            else:
                rows = conn.execute('SELECT * FROM positions ORDER BY opened_ms').fetchall()
            return [dict(r) for r in rows]

    def record_event_idempotent(
        self,
        event_id: str,
        event_type: str,
        *,
        plan_id: Optional[str] = None,
        position_id: Optional[str] = None,
        epistemic_class: str = 'observed_live_shadow_decision',
        payload: Optional[Dict[str, Any]] = None,
        ts_ms: Optional[int] = None,
    ) -> bool:
        """Returns True if inserted (new), False if already applied (idempotent duplicate)."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            cur = conn.execute(
                'INSERT OR IGNORE INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,?,?,?,?,?)',
                (event_id, plan_id, position_id, now, event_type, epistemic_class, _dumps(payload or {})),
            )
            return cur.rowcount == 1

    # --- Atomic portfolio capacity reservations ---
    def reserve_portfolio_risk(
        self,
        *,
        plan_id: str,
        risk_usd: float,
        max_portfolio_risk_usd: float,
        max_cluster_risk_usd: Optional[float] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically reserve portfolio & cluster risk and enforce conflict_group mutual exclusion."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            plan = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
            if plan is None:
                raise C05StateError(f'unknown plan_id: {plan_id}')
            if plan['state'] in TERMINAL_STATES:
                raise TerminalStateError(f'cannot reserve risk for terminal plan {plan_id}')
            existing = conn.execute("SELECT * FROM portfolio_reservations WHERE plan_id=? AND status='ACTIVE'", (plan_id,)).fetchone()
            if existing is not None:
                return {'reserved': True, 'already_reserved': True, 'reserved_risk_usd': existing['reserved_risk_usd']}
            # Mutually exclusive two-sided branch conflict check
            if plan['conflict_group']:
                conflict = conn.execute(
                    "SELECT plan_id FROM portfolio_reservations WHERE conflict_group=? AND status='ACTIVE' AND plan_id!=?",
                    (plan['conflict_group'], plan_id),
                ).fetchone()
                if conflict is not None:
                    return {'reserved': False, 'reason': 'conflict_group_active', 'conflicting_plan_id': conflict['plan_id']}
            tot_risk = float(conn.execute("SELECT COALESCE(SUM(reserved_risk_usd),0.0) FROM portfolio_reservations WHERE status='ACTIVE'").fetchone()[0])
            if tot_risk + risk_usd > max_portfolio_risk_usd + 1e-6:
                return {'reserved': False, 'reason': 'portfolio_risk_cap_exceeded', 'active_risk_usd': tot_risk, 'max_portfolio_risk_usd': max_portfolio_risk_usd}
            clusters = self._risk_clusters(json.loads(plan['plan_json']), plan['cluster_id'])
            if max_cluster_risk_usd is not None and clusters:
                active_by_cluster = self._active_risk_by_cluster(conn)
                for cluster in sorted(clusters):
                    used = active_by_cluster.get(cluster, 0.0)
                    if used + risk_usd > max_cluster_risk_usd + 1e-6:
                        return {'reserved': False, 'reason': 'cluster_risk_cap_exceeded', 'cluster_id': cluster, 'active_cluster_risk_usd': used}
            conn.execute(
                """
                INSERT INTO portfolio_reservations (
                    reservation_id, plan_id, exposure_lineage_id, symbol, cluster_id,
                    conflict_group, reserved_risk_usd, status, updated_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
                ON CONFLICT(reservation_id) DO UPDATE SET
                    exposure_lineage_id=excluded.exposure_lineage_id,
                    cluster_id=excluded.cluster_id,
                    conflict_group=excluded.conflict_group,
                    reserved_risk_usd=excluded.reserved_risk_usd,
                    status='ACTIVE',
                    updated_ms=excluded.updated_ms
                """,
                (plan_id, plan_id, plan['exposure_lineage_id'], plan['symbol'], plan['cluster_id'], plan['conflict_group'], risk_usd, now),
            )
            return {'reserved': True, 'already_reserved': False, 'reserved_risk_usd': risk_usd, 'total_active_risk_usd': round(tot_risk + risk_usd, 6)}

    def release_portfolio_risk(self, plan_id: str, *, ts_ms: Optional[int] = None) -> None:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            conn.execute("UPDATE portfolio_reservations SET status='RELEASED', updated_ms=? WHERE plan_id=? AND status='ACTIVE'", (now, plan_id))

    # --- Rolling 24h consultation budget with dedicated P0 reserve ---
    def reserve_consultation_budget(
        self,
        *,
        priority: str,
        plan_id: Optional[str],
        est_tokens: int,
        est_usd: float,
        max_tokens_24h: int,
        max_usd_24h: float,
        p0_reserve_fraction: float = 0.20,
        stage: str = 'tier3',
        model: Optional[str] = None,
        purpose: str = 'consultation',
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically reserve global rolling 24h consultation budget.

        `P0` (critical open-position safety) can spend up to 100% of total budget
        (including the dedicated `p0_reserve_fraction`). `P1`/`P2` are capped at
        `(1 - p0_reserve_fraction)` so noisy pre-entry plans can NEVER starve P0!
        """
        if priority not in ('P0', 'P1', 'P2'):
            raise C05StateError(f'invalid priority: {priority!r}')
        now = _now_ms() if ts_ms is None else int(ts_ms)
        since = now - DAY_MS
        with self._tx() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status='RECONCILED' THEN COALESCE(actual_tokens, est_tokens) ELSE est_tokens END), 0) AS used_tok,
                    COALESCE(SUM(CASE WHEN status='RECONCILED' THEN COALESCE(actual_usd, est_usd) ELSE est_usd END), 0.0) AS used_usd
                FROM consultation_budget
                WHERE ts_ms >= ? AND status IN ('RESERVED', 'RECONCILED')
                """,
                (since,),
            ).fetchone()
            used_tok = int(row['used_tok'])
            used_usd = float(row['used_usd'])
            allowed_tok = max_tokens_24h if priority == 'P0' else int(max_tokens_24h * (1.0 - p0_reserve_fraction))
            allowed_usd = max_usd_24h if priority == 'P0' else (max_usd_24h * (1.0 - p0_reserve_fraction))
            if used_tok + est_tokens > allowed_tok or used_usd + est_usd > allowed_usd + 1e-9:
                total_exhausted = (used_tok + est_tokens > max_tokens_24h) or (used_usd + est_usd > max_usd_24h + 1e-9)
                return {
                    'approved': False,
                    'reason': 'total_budget_exhausted' if total_exhausted else 'non_reserve_budget_exhausted',
                    'priority': priority,
                    'used_tokens_24h': used_tok,
                    'used_usd_24h': round(used_usd, 6),
                    'allowed_tokens': allowed_tok,
                    'allowed_usd': round(allowed_usd, 6),
                }
            bid = f'cb-{uuid.uuid4().hex[:16]}'
            conn.execute(
                """
                INSERT INTO consultation_budget (
                    budget_id, ts_ms, priority, plan_id, status, est_tokens, actual_tokens,
                    est_usd, actual_usd, stage, model, purpose
                ) VALUES (?, ?, ?, ?, 'RESERVED', ?, NULL, ?, NULL, ?, ?, ?)
                """,
                (bid, now, priority, plan_id, int(est_tokens), float(est_usd), stage, model, purpose),
            )
            return {'approved': True, 'budget_id': bid, 'priority': priority, 'used_tokens_24h': used_tok + est_tokens, 'used_usd_24h': round(used_usd + est_usd, 6)}

    def reconcile_consultation_budget(
        self,
        budget_id: str,
        *,
        actual_tokens: Optional[int] = None,
        actual_usd: Optional[float] = None,
        billed: bool = True,
        usage_basis: Optional[str] = None,
    ) -> None:
        """Reconcile a budget reservation honestly.

        When the OpenBot host does not expose provider token/USD billing,
        `actual_tokens` and `actual_usd` remain NULL (never fabricated!) and
        `usage_basis` is stamped `'estimated_unmeasured_host'`; rolling 24h
        budget enforcement still conservatively counts `est_tokens`/`est_usd`.
        """
        with self._tx() as conn:
            if not billed:
                conn.execute(
                    "UPDATE consultation_budget SET status='RELEASED', actual_tokens=0, actual_usd=0.0, usage_basis='released_unbilled' WHERE budget_id=? AND status='RESERVED'",
                    (budget_id,),
                )
            else:
                basis = usage_basis or (
                    'measured_host' if (actual_tokens is not None or actual_usd is not None) else 'estimated_unmeasured_host'
                )
                conn.execute(
                    "UPDATE consultation_budget SET status='RECONCILED', actual_tokens=?, actual_usd=?, usage_basis=? WHERE budget_id=? AND status='RESERVED'",
                    (actual_tokens, actual_usd, basis, budget_id),
                )

    def budget_summary_24h(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Rolling 24h consultation budget summary separating measured vs estimated usage."""
        now = _now_ms() if now_ms is None else int(now_ms)
        since = now - DAY_MS
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT priority, status, est_tokens, actual_tokens, est_usd, actual_usd, usage_basis "
                "FROM consultation_budget WHERE ts_ms >= ? AND status IN ('RESERVED', 'RECONCILED')",
                (since,),
            ).fetchall()
        measured_tok = sum(int(r['actual_tokens']) for r in rows if r['actual_tokens'] is not None)
        measured_usd = sum(float(r['actual_usd']) for r in rows if r['actual_usd'] is not None)
        measured_cnt = sum(1 for r in rows if r['usage_basis'] == 'measured_host')
        est_only_cnt = sum(1 for r in rows if r['usage_basis'] != 'measured_host')
        effective_tok = sum(
            int(r['actual_tokens']) if (r['status'] == 'RECONCILED' and r['actual_tokens'] is not None) else int(r['est_tokens'])
            for r in rows
        )
        effective_usd = sum(
            float(r['actual_usd']) if (r['status'] == 'RECONCILED' and r['actual_usd'] is not None) else float(r['est_usd'])
            for r in rows
        )
        return {
            'window_ms': DAY_MS,
            'calls_24h': len(rows),
            'measured_host_calls': measured_cnt,
            'estimated_unmeasured_calls': est_only_cnt,
            'host_telemetry_available': bool(measured_cnt > 0),
            'measured_tokens_24h': measured_tok if measured_cnt else None,
            'measured_usd_24h': round(measured_usd, 6) if measured_cnt else None,
            'effective_budget_tokens_24h': effective_tok,
            'effective_budget_usd_24h': round(effective_usd, 6),
        }

    # --- Durable OpenBot Host Request Queue (non-blocking Tier 1 <-> Host LLM bridge) ---
    def _row_to_host_request(self, row: sqlite3.Row) -> Dict[str, Any]:
        return {
            'request_id': row['request_id'],
            'kind': row['kind'],
            'plan_id': row['plan_id'],
            'bundle_id': row['bundle_id'],
            'budget_id': row['budget_id'],
            'priority': row['priority'],
            'status': row['status'],
            'created_ms': row['created_ms'],
            'claimed_ms': row['claimed_ms'],
            'completed_ms': row['completed_ms'],
            'deadline_ms': row['deadline_ms'],
            'claimant': row['claimant'],
            'claim_epoch': int(row['claim_epoch']) if 'claim_epoch' in row.keys() else 0,
            'attempt_count': int(row['attempt_count']) if 'attempt_count' in row.keys() else 0,
            'webhook_attempts': int(row['webhook_attempts']) if 'webhook_attempts' in row.keys() else 0,
            'webhook_last_ms': row['webhook_last_ms'] if 'webhook_last_ms' in row.keys() else None,
            'webhook_last_error': row['webhook_last_error'] if 'webhook_last_error' in row.keys() else None,
            'webhook_delivered_ms': row['webhook_delivered_ms'] if 'webhook_delivered_ms' in row.keys() else None,
            'submitted_ms': row['submitted_ms'] if 'submitted_ms' in row.keys() else None,
            'apply_attempts': int(row['apply_attempts']) if 'apply_attempts' in row.keys() else 0,
            'apply_last_ms': row['apply_last_ms'] if 'apply_last_ms' in row.keys() else None,
            'apply_last_error': row['apply_last_error'] if 'apply_last_error' in row.keys() else None,
            'apply_outcome': row['apply_outcome'] if 'apply_outcome' in row.keys() else None,
            'staleness_snapshot': json.loads(row['staleness_snapshot_json']) if row['staleness_snapshot_json'] else None,
            'packet': json.loads(row['packet_json']),
            'response': json.loads(row['response_json']) if row['response_json'] else None,
            'usage': json.loads(row['usage_json']) if row['usage_json'] else None,
            'host_meta': json.loads(row['host_meta_json']) if row['host_meta_json'] else None,
            'freshness_diagnostics': (
                json.loads(row['freshness_diagnostics_json'])
                if 'freshness_diagnostics_json' in row.keys() and row['freshness_diagnostics_json']
                else None
            ),
            'diagnostics': (
                json.loads(row['diagnostics_json'])
                if 'diagnostics_json' in row.keys() and row['diagnostics_json']
                else None
            ),
            'thread_generation': row['thread_generation'] if 'thread_generation' in row.keys() else None,
            'error': row['error'],
        }

    def record_consultation_diagnostic(
        self,
        *,
        stage: str,
        disposition: str,
        request_id: Optional[str] = None,
        episode_key: Optional[str] = None,
        plan_id: Optional[str] = None,
        plan_revision: Optional[int] = None,
        dependency_revision: Optional[int] = None,
        trigger_reason: Optional[str] = None,
        priority: Optional[str] = None,
        freshness_diagnostics: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        diag_id: Optional[str] = None,
        max_rows: int = 10_000,
        ts_ms: Optional[int] = None,
    ) -> str:
        """Durably persist full per-wake/per-request consultation diagnostics in SQLite (WP3.2/WP5.3)."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        did = diag_id or f'cdiag-{uuid.uuid4().hex[:16]}'
        with self._tx() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO consultation_diagnostics (
                    diag_id, request_id, episode_key, plan_id, plan_revision, dependency_revision,
                    stage, trigger_reason, priority, disposition, freshness_diagnostics_json, payload_json, ts_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did, request_id, episode_key, plan_id, plan_revision, dependency_revision,
                    str(stage)[:64], (str(trigger_reason)[:240] if trigger_reason else None),
                    priority, str(disposition)[:64],
                    (_dumps(freshness_diagnostics) if freshness_diagnostics is not None else None),
                    _dumps(payload or {}), now,
                ),
            )
            if max_rows > 0:
                cnt = int(conn.execute('SELECT COUNT(*) FROM consultation_diagnostics').fetchone()[0])
                if cnt > max_rows:
                    conn.execute(
                        'DELETE FROM consultation_diagnostics WHERE rowid IN ('
                        'SELECT rowid FROM consultation_diagnostics ORDER BY ts_ms ASC, rowid ASC LIMIT ?'
                        ')',
                        (cnt - max_rows,),
                    )
        return did

    def list_consultation_diagnostics(
        self,
        *,
        request_id: Optional[str] = None,
        plan_id: Optional[str] = None,
        stage: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if request_id is not None:
            clauses.append('request_id=?')
            params.append(request_id)
        if plan_id is not None:
            clauses.append('plan_id=?')
            params.append(plan_id)
        if stage is not None:
            clauses.append('stage=?')
            params.append(stage)
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        lim = max(1, min(1000, int(limit)))
        with self._ro() as conn:
            rows = conn.execute(
                f'SELECT * FROM consultation_diagnostics{where} ORDER BY ts_ms ASC, rowid ASC LIMIT ?',
                [*params, lim],
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            out.append({
                'diag_id': r['diag_id'],
                'request_id': r['request_id'],
                'episode_key': r['episode_key'],
                'plan_id': r['plan_id'],
                'plan_revision': r['plan_revision'],
                'dependency_revision': r['dependency_revision'],
                'stage': r['stage'],
                'trigger_reason': r['trigger_reason'],
                'priority': r['priority'],
                'disposition': r['disposition'],
                'freshness_diagnostics': json.loads(r['freshness_diagnostics_json']) if r['freshness_diagnostics_json'] else None,
                'payload': json.loads(r['payload_json']) if r['payload_json'] else {},
                'ts_ms': r['ts_ms'],
            })
        return out

    def get_latest_terminal_request_ms(self) -> int:
        """Indexed aggregate query for latest response_queued/completed/rejected/failed activity timestamp."""
        with self._ro() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(MAX(COALESCE(submitted_ms, 0), COALESCE(completed_ms, 0))), 0) "
                "FROM host_requests WHERE status IN ('response_queued', 'completed', 'rejected', 'failed')"
            ).fetchone()
            return int(row[0] or 0) if row is not None else 0

    def get_c04_refresh_attempts(self, plan_id: str) -> Dict[str, Any]:
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM c04_refresh_attempts WHERE plan_id=?", (plan_id,)).fetchone()
            if row is None:
                return {'plan_id': plan_id, 'attempt_count': 0, 'last_requested_ms': None, 'last_request_id': None, 'last_outcome': None}
            return dict(row)

    def record_targeted_c04_refresh_outcome(self, plan_id: str, outcome: str) -> None:
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO c04_refresh_attempts (plan_id, attempt_count, last_outcome)
                VALUES (?, 0, ?)
                ON CONFLICT(plan_id) DO UPDATE SET last_outcome=excluded.last_outcome
                """,
                (plan_id, str(outcome)),
            )

    def is_targeted_refresh_episode_consumed(self, plan_id: str, plan_revision: int, episode_key: Optional[str]) -> bool:
        if not isinstance(episode_key, str) or not episode_key.strip():
            return False
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT packet_json FROM host_requests WHERE kind='c04_targeted_refresh' AND plan_id=? AND status IN ('pending','claimed','response_queued','completed')",
                (plan_id,),
            ).fetchall()
            for row in rows:
                try:
                    pkt = json.loads(row['packet_json']) if row['packet_json'] else {}
                except Exception:
                    pkt = {}
                if pkt.get('plan_revision') == int(plan_revision) and (pkt.get('context') or {}).get('episode_key') == episode_key:
                    return True
        return False

    def enqueue_targeted_c04_refresh(
        self,
        plan_id: str,
        *,
        symbol: str,
        plan_revision: int,
        reason: str,
        packet: Dict[str, Any],
        now_ms: Optional[int] = None,
        cooldown_ms: int = 900_000,
        max_refresh_count: int = 3,
        ttl_ms: int = 3_600_000,
        allow_recursive: bool = False,
        estimated_latency_ms: int = 0,
    ) -> Dict[str, Any]:
        """Atomically enforce persistent refresh limits, deadline feasibility, terminal suppression, and cooldown."""
        if allow_recursive:
            raise ValueError('recursive C04 refresh is prohibited')
        now = _now_ms() if now_ms is None else int(now_ms)

        with self._tx() as conn:
            prow = conn.execute("SELECT * FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
            if prow is None:
                return {'accepted': False, 'enqueued': False, 'reason': 'unknown_plan', 'execution_authorized': False}
            if prow['state'] != 'MONITOR_ONLY':
                return {'accepted': False, 'enqueued': False, 'reason': 'plan_not_monitor_only', 'execution_authorized': False}
            att = conn.execute("SELECT * FROM c04_refresh_attempts WHERE plan_id=?", (plan_id,)).fetchone()
            last_outcome = att['last_outcome'] if att is not None else None
            if is_terminal_refresh_outcome(last_outcome):
                return {
                    'accepted': False,
                    'enqueued': False,
                    'suppressed': True,
                    'reason': 'terminal_refresh_suppressed',
                    'prior_outcome': last_outcome,
                    'execution_authorized': False,
                }
            plan_obj = json.loads(prow['plan_json']) if prow['plan_json'] else {}
            clocks = plan_obj.get('clocks') or {}
            reassess_ms = clocks.get('reassessment_deadline_ts')
            entry_exp_ms = clocks.get('entry_expiry_ts')
            opp_deadlines = [
                (int(d), label)
                for d, label in (
                    (reassess_ms, 'reassessment_deadline_expired_before_enqueue'),
                    (entry_exp_ms, 'plan_expired_before_enqueue'),
                )
                if type(d) is int
            ]
            opp_deadline = min((d for d, _ in opp_deadlines), default=None)
            if opp_deadlines:
                for d, label in sorted(opp_deadlines, key=lambda item: item[0]):
                    if now >= d:
                        prior_cnt = int(att['attempt_count']) if att is not None else 0
                        conn.execute(
                            """
                            INSERT INTO c04_refresh_attempts (plan_id, attempt_count, last_requested_ms, last_request_id, last_outcome)
                            VALUES (?, ?, ?, NULL, ?)
                            ON CONFLICT(plan_id) DO UPDATE SET last_outcome=excluded.last_outcome
                            """,
                            (plan_id, prior_cnt, now, f'rejected:{label}'),
                        )
                        return {
                            'accepted': False,
                            'enqueued': False,
                            'suppressed': True,
                            'reason': label,
                            'opportunity_deadline_ms': d,
                            'execution_authorized': False,
                        }
                if estimated_latency_ms and int(estimated_latency_ms) > 0 and (now + int(estimated_latency_ms)) >= opp_deadline:
                    return {
                        'accepted': False,
                        'enqueued': False,
                        'reason': 'deadline_infeasible_for_latency',
                        'opportunity_deadline_ms': opp_deadline,
                        'estimated_latency_ms': int(estimated_latency_ms),
                        'execution_authorized': False,
                    }
            dup = conn.execute(
                "SELECT * FROM host_requests WHERE kind='c04_targeted_refresh' AND plan_id=? AND status IN ('pending','claimed','response_queued') LIMIT 1",
                (plan_id,),
            ).fetchone()
            if dup is not None:
                return {'accepted': False, 'enqueued': False, 'duplicate': True, 'reason': 'refresh_already_in_flight', 'request': self._row_to_host_request(dup), 'execution_authorized': False}
            ep_key = ((packet or {}).get('context') or {}).get('episode_key')
            if isinstance(ep_key, str) and ep_key.strip():
                completed_rows = conn.execute(
                    "SELECT * FROM host_requests WHERE kind='c04_targeted_refresh' AND plan_id=? AND status='completed'",
                    (plan_id,),
                ).fetchall()
                for crow in completed_rows:
                    try:
                        cpkt = json.loads(crow['packet_json']) if crow['packet_json'] else {}
                    except Exception:
                        cpkt = {}
                    c_rev = cpkt.get('plan_revision')
                    c_ep = (cpkt.get('context') or {}).get('episode_key')
                    if c_rev == int(plan_revision) and c_ep == ep_key:
                        return {
                            'accepted': False,
                            'enqueued': False,
                            'duplicate': True,
                            'reason': 'episode_already_consumed',
                            'episode_key': ep_key,
                            'plan_revision': int(plan_revision),
                            'request': self._row_to_host_request(crow),
                            'execution_authorized': False,
                        }
            prior_count = int(att['attempt_count']) if att is not None else 0
            last_req_ms = int(att['last_requested_ms']) if (att is not None and att['last_requested_ms'] is not None) else None
            if prior_count >= int(max_refresh_count):
                return {'accepted': False, 'enqueued': False, 'reason': 'max_refresh_count_reached', 'prior_refresh_count': prior_count, 'execution_authorized': False}
            if last_req_ms is not None and (now - last_req_ms) < int(cooldown_ms):
                return {'accepted': False, 'enqueued': False, 'reason': 'refresh_cooldown_active', 'retry_after_ms': last_req_ms + int(cooldown_ms), 'execution_authorized': False}
            req_id = f'hreq-{uuid.uuid4().hex[:16]}'
            safe_pkt = dict(packet or {})
            safe_pkt.update({
                'schema': 'openbot-targeted-c04-refresh-v1',
                'plan_id': plan_id,
                'symbol': symbol,
                'plan_revision': int(plan_revision),
                'reason': reason,
                'refresh_attempt': prior_count + 1,
                'max_refresh_count': int(max_refresh_count),
                'allow_recursive': False,
                'execution_authorized': False,
            })
            if type(reassess_ms) is int:
                safe_pkt['reassessment_deadline_ts'] = int(reassess_ms)
            if type(entry_exp_ms) is int:
                safe_pkt['entry_expiry_ts'] = int(entry_exp_ms)
            deadline = now + int(ttl_ms)
            if opp_deadline is not None:
                deadline = min(deadline, opp_deadline)
            conn.execute(
                """
                INSERT INTO host_requests (
                    request_id, kind, plan_id, bundle_id, budget_id, priority, status,
                    created_ms, claimed_ms, completed_ms, deadline_ms, claimant,
                    claim_epoch, packet_json, staleness_snapshot_json, response_json, error
                ) VALUES (?, 'c04_targeted_refresh', ?, NULL, NULL, 'P1', 'pending', ?, NULL, NULL, ?, NULL, 0, ?, NULL, NULL, NULL)
                """,
                (req_id, plan_id, now, deadline, json.dumps(safe_pkt, ensure_ascii=False, separators=(',', ':'))),
            )
            conn.execute(
                """
                INSERT INTO c04_refresh_attempts (plan_id, attempt_count, last_requested_ms, last_request_id, last_outcome)
                VALUES (?, ?, ?, ?, 'enqueued')
                ON CONFLICT(plan_id) DO UPDATE SET
                    attempt_count=excluded.attempt_count,
                    last_requested_ms=excluded.last_requested_ms,
                    last_request_id=excluded.last_request_id,
                    last_outcome='enqueued'
                """,
                (plan_id, prior_count + 1, now, req_id),
            )
            row = conn.execute("SELECT * FROM host_requests WHERE request_id=?", (req_id,)).fetchone()
            return {
                'accepted': True,
                'enqueued': True,
                'request_id': req_id,
                'refresh_attempt': prior_count + 1,
                'expires_ms': deadline,
                'opportunity_deadline_ms': opp_deadline,
                'allow_recursive': False,
                'execution_authorized': False,
                'request': self._row_to_host_request(row),
            }

    def enqueue_host_request(
        self,
        *,
        kind: str,
        packet: Dict[str, Any],
        priority: str = 'P1',
        plan_id: Optional[str] = None,
        bundle_id: Optional[str] = None,
        budget_id: Optional[str] = None,
        staleness_snapshot: Optional[Dict[str, Any]] = None,
        deadline_ms: Optional[int] = None,
        ts_ms: Optional[int] = None,
        coalesce_expired_window_ms: int = 0,
        coalesce_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Durably enqueue an OpenBot host request without blocking Tier 1.

        Deduplicates active pending/claimed requests for the same `(kind, plan_id)`
        or `(kind, bundle_id)`, and coalesces recently expired non-P0 consultations
        ONLY when the new request is event-equivalent (same plan_revision and reason,
        and no urgency escalation).
        """
        if kind not in ('c05_compile', 'tier2_shock', 'tier3_consult', 'c04_targeted_refresh'):
            raise C05StateError(f'unsupported host request kind: {kind!r}')
        now = _now_ms() if ts_ms is None else int(ts_ms)
        _prio_rank = {'P0': 0, 'P1': 1, 'P2': 2, 'P3': 3}
        new_prio_rank = _prio_rank.get(str(priority), 2)
        eff_ckey = coalesce_key
        if eff_ckey is None and isinstance(packet, dict):
            eff_ckey = f"{packet.get('plan_revision')}|{packet.get('reason') or packet.get('wake_reason') or ''}"
        with self._tx() as conn:
            if plan_id is not None:
                dup = conn.execute(
                    "SELECT * FROM host_requests WHERE kind=? AND plan_id=? AND status IN ('pending','claimed','response_queued') LIMIT 1",
                    (kind, plan_id),
                ).fetchone()
                if dup is not None:
                    return {'enqueued': False, 'duplicate': True, 'request': self._row_to_host_request(dup)}
                if coalesce_expired_window_ms > 0 and kind == 'tier3_consult' and priority != 'P0':
                    recent_rows = conn.execute(
                        "SELECT * FROM host_requests WHERE kind=? AND plan_id=? AND status='expired' AND completed_ms >= ? ORDER BY completed_ms DESC LIMIT 5",
                        (kind, plan_id, now - int(coalesce_expired_window_ms)),
                    ).fetchall()
                    for r_exp in recent_rows:
                        prev_req = self._row_to_host_request(r_exp)
                        prev_prio_rank = _prio_rank.get(str(prev_req.get('priority')), 2)
                        # Urgency escalation (e.g., P2 -> P1) must NEVER be suppressed
                        if new_prio_rank < prev_prio_rank:
                            continue
                        prev_pkt = prev_req.get('packet') or {}
                        prev_ckey = prev_pkt.get('_coalesce_key') or f"{prev_pkt.get('plan_revision')}|{prev_pkt.get('reason') or prev_pkt.get('wake_reason') or ''}"
                        if eff_ckey and prev_ckey == eff_ckey:
                            return {
                                'enqueued': False,
                                'duplicate': False,
                                'coalesced_recent_expiry': True,
                                'coalesce_key': eff_ckey,
                                'request': prev_req,
                            }
            elif bundle_id is not None:
                dup = conn.execute(
                    "SELECT * FROM host_requests WHERE kind=? AND bundle_id=? AND status IN ('pending','claimed','response_queued') LIMIT 1",
                    (kind, bundle_id),
                ).fetchone()
                if dup is not None:
                    return {'enqueued': False, 'duplicate': True, 'request': self._row_to_host_request(dup)}
            req_id = f'hreq-{uuid.uuid4().hex[:16]}'
            conn.execute(
                """
                INSERT INTO host_requests (
                    request_id, kind, plan_id, bundle_id, budget_id, priority, status,
                    created_ms, claimed_ms, completed_ms, deadline_ms, claimant,
                    staleness_snapshot_json, packet_json, response_json, usage_json, host_meta_json, error
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL, NULL, ?, NULL, ?, ?, NULL, NULL, NULL, NULL)
                """,
                (
                    req_id, kind, plan_id, bundle_id, budget_id, priority, now, deadline_ms,
                    _dumps(staleness_snapshot) if staleness_snapshot is not None else None,
                    _dumps(packet),
                ),
            )
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (req_id,)).fetchone()
            return {'enqueued': True, 'duplicate': False, 'request': self._row_to_host_request(row)}

    def get_active_host_request(
        self,
        kind: str,
        *,
        plan_id: Optional[str] = None,
        bundle_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return any active (`pending`, `claimed`, `response_queued`) request matching `(kind, plan_id|bundle_id)`.

        Used BEFORE consultation budget reservation to avoid churn (RC5 D-18/A4).
        """
        with self._ro() as conn:
            if plan_id is not None:
                row = conn.execute(
                    "SELECT * FROM host_requests WHERE kind=? AND plan_id=? "
                    "AND status IN ('pending','claimed','response_queued') LIMIT 1",
                    (kind, plan_id),
                ).fetchone()
                return self._row_to_host_request(row) if row else None
            if bundle_id is not None:
                row = conn.execute(
                    "SELECT * FROM host_requests WHERE kind=? AND bundle_id=? "
                    "AND status IN ('pending','claimed','response_queued') LIMIT 1",
                    (kind, bundle_id),
                ).fetchone()
                return self._row_to_host_request(row) if row else None
        return None

    def get_host_request_by_bundle(self, kind: str, bundle_id: str) -> Optional[Dict[str, Any]]:
        """Return the latest host_request for `(kind, bundle_id)` regardless of status (origin dedup across restarts)."""
        with self._ro() as conn:
            row = conn.execute(
                "SELECT * FROM host_requests WHERE kind=? AND bundle_id=? ORDER BY created_ms DESC, rowid DESC LIMIT 1",
                (kind, bundle_id),
            ).fetchone()
            return self._row_to_host_request(row) if row else None

    def get_host_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        with self._ro() as conn:
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            return self._row_to_host_request(row) if row else None

    def list_host_requests(
        self, *, statuses: Optional[Iterable[str]] = None, kind: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        with self._ro() as conn:
            clauses = []
            params: List[Any] = []
            if statuses:
                st = list(statuses)
                clauses.append(f"status IN ({','.join('?' for _ in st)})")
                params.extend(st)
            if kind:
                clauses.append('kind=?')
                params.append(kind)
            where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
            rows = conn.execute(
                f'SELECT * FROM host_requests{where} ORDER BY priority ASC, created_ms ASC',
                params,
            ).fetchall()
            return [self._row_to_host_request(r) for r in rows]

    def _check_pending_request_obsolete_unlocked(
        self, conn: sqlite3.Connection, row: sqlite3.Row, *, now_ms: int, include_expired: bool = True
    ) -> Optional[Tuple[str, str]]:
        """Return `(new_status, reason)` if a pending host request is already obsolete/expired before claim."""
        if include_expired:
            dl = row['deadline_ms']
            if dl is not None and int(dl) < int(now_ms):
                return ('expired', 'deadline_expired')
        if row['kind'] != 'tier3_consult':
            return None
        snap = json.loads(row['staleness_snapshot_json']) if row['staleness_snapshot_json'] else {}
        if isinstance(snap, dict) and snap.get('data_freshness_ok') is False:
            return ('cancelled_obsolete', 'pre_claim_ineligible:data_freshness_ok_false')
        pid = row['plan_id']
        if not pid:
            return None
        prow = conn.execute('SELECT state, plan_revision, plan_json FROM plans WHERE plan_id=?', (pid,)).fetchone()
        if prow is None:
            return ('cancelled_obsolete', 'pre_claim_obsolete:plan_missing')
        if prow['state'] in TERMINAL_STATES:
            return ('cancelled_obsolete', f'pre_claim_obsolete:terminal_state:{prow["state"]}')
        if isinstance(snap, dict) and snap.get('plan_revision') is not None:
            if int(prow['plan_revision']) != int(snap['plan_revision']):
                return (
                    'cancelled_obsolete',
                    f'pre_claim_obsolete:plan_revision_mismatch:{snap["plan_revision"]}!={prow["plan_revision"]}',
                )
        if prow['state'] in ACTIVE_PRE_ENTRY_STATES:
            try:
                pobj = json.loads(prow['plan_json'])
                exp_ts = (pobj.get('clocks') or {}).get('entry_expiry_ts')
                if exp_ts is not None and int(now_ms) >= int(exp_ts):
                    return ('cancelled_obsolete', 'pre_claim_obsolete:entry_expiry_ts_reached')
            except Exception:
                pass
        return None

    def _finalize_obsolete_request_unlocked(
        self, conn: sqlite3.Connection, row: sqlite3.Row, *, new_status: str, reason: str, now_ms: int
    ) -> Dict[str, Any]:
        conn.execute(
            "UPDATE host_requests SET status=?, completed_ms=?, apply_outcome=?, error=? WHERE request_id=?",
            (new_status, now_ms, new_status, str(reason)[:480], row['request_id']),
        )
        if row['budget_id']:
            was_billed = (row['status'] in ('claimed', 'response_queued') or row['submitted_ms'] is not None)
            if not was_billed:
                basis = 'cancelled_before_dispatch' if new_status == 'cancelled_obsolete' else 'released_unbilled'
                conn.execute(
                    "UPDATE consultation_budget SET status='RELEASED', actual_tokens=0, actual_usd=0.0, usage_basis=? "
                    "WHERE budget_id=? AND status='RESERVED'",
                    (basis, row['budget_id']),
                )
        return self._row_to_host_request(
            conn.execute('SELECT * FROM host_requests WHERE request_id=?', (row['request_id'],)).fetchone()
        )

    def reconcile_obsolete_pending_requests(
        self, *, now_ms: Optional[int] = None, include_expired: bool = False
    ) -> List[Dict[str, Any]]:
        """Cancel non-expiration obsolete pending requests before host processing and release unbilled budget (WP1/WP6/D1).

        Defaults to `include_expired=False` so the running C05 worker retains exclusive ownership
        of deadline expiration, deterministic protective fallback execution, and episode backoff.
        """
        now = _now_ms() if now_ms is None else int(now_ms)
        finalized: List[Dict[str, Any]] = []
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM host_requests WHERE status='pending'").fetchall()
            for r in rows:
                obs = self._check_pending_request_obsolete_unlocked(conn, r, now_ms=now, include_expired=include_expired)
                if obs is not None:
                    new_st, why = obs
                    finalized.append(
                        self._finalize_obsolete_request_unlocked(conn, r, new_status=new_st, reason=why, now_ms=now)
                    )
        return finalized

    def claim_host_request(self, request_id: str, *, claimant: str, ts_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM host_requests WHERE request_id=? AND status='pending'", (request_id,)).fetchone()
            if row is None:
                return None
            # D1: Refuse to claim past-deadline requests WITHOUT marking them terminal here;
            # the running worker owns deadline expiration, protective fallbacks, and episode backoff.
            if row['deadline_ms'] is not None and int(row['deadline_ms']) < int(now):
                return None
            # WP1: Pre-claim eligibility gate cancels non-expiration obsolete/guaranteed-reject requests.
            obs = self._check_pending_request_obsolete_unlocked(conn, row, now_ms=now, include_expired=False)
            if obs is not None:
                new_st, why = obs
                self._finalize_obsolete_request_unlocked(conn, row, new_status=new_st, reason=why, now_ms=now)
                return None
            cur = conn.execute(
                "UPDATE host_requests SET status='claimed', claimed_ms=?, claimant=?, "
                "claim_epoch=claim_epoch+1, attempt_count=attempt_count+1 "
                "WHERE request_id=? AND status='pending'",
                (now, str(claimant), request_id),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            return self._row_to_host_request(row)

    def requeue_stale_claims(
        self, *, lease_timeout_ms: int = 300_000, now_ms: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Recover interrupted host requests stuck in `claimed` past lease_timeout_ms.

        Only requeues claims that have NOT expired past `deadline_ms`, increments
        `claim_epoch` to fence off late responses from the crashed claimant, and
        preserves `budget_id` and `staleness_snapshot` intact.
        """
        now = _now_ms() if now_ms is None else int(now_ms)
        cutoff = now - int(lease_timeout_ms)
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT request_id FROM host_requests "
                "WHERE status='claimed' AND claimed_ms IS NOT NULL AND claimed_ms < ? "
                "AND (deadline_ms IS NULL OR deadline_ms >= ?)",
                (cutoff, now),
            ).fetchall()
            requeued = []
            for r in rows:
                conn.execute(
                    "UPDATE host_requests SET status='pending', claimant=NULL, claimed_ms=NULL, "
                    "claim_epoch=claim_epoch+1, webhook_delivered_ms=NULL, webhook_attempts=0, "
                    "error='requeued_stale_claim' WHERE request_id=?",
                    (r['request_id'],),
                )
                requeued.append(self._row_to_host_request(
                    conn.execute('SELECT * FROM host_requests WHERE request_id=?', (r['request_id'],)).fetchone()
                ))
            return requeued

    def release_host_request(
        self, request_id: str, *, claimant: Optional[str] = None,
        expected_claim_epoch: Optional[int] = None, reason: str = 'released_by_claimant',
        ts_ms: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Explicitly return a claimed request to pending (fenced by claim_epoch if supplied)."""
        with self._tx() as conn:
            clauses = ["request_id=?", "status='claimed'"]
            params: List[Any] = [request_id]
            if claimant is not None:
                clauses.append("claimant=?")
                params.append(str(claimant))
            if expected_claim_epoch is not None:
                clauses.append("claim_epoch=?")
                params.append(int(expected_claim_epoch))
            cur = conn.execute(
                f"UPDATE host_requests SET status='pending', claimant=NULL, claimed_ms=NULL, "
                f"claim_epoch=claim_epoch+1, error=? WHERE {' AND '.join(clauses)}",
                [str(reason)[:240], *params],
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            return self._row_to_host_request(row)

    def verify_active_claim(
        self,
        request_id: str,
        *,
        expected_claim_epoch: Optional[int] = None,
        expected_claimant: Optional[str] = None,
        now_ms: Optional[int] = None,
        trusted_internal_override: bool = False,
    ) -> Dict[str, Any]:
        """Validate claim ownership, epoch, status, and deadline inside the current transaction.

        Pending requests CANNOT bypass mandatory claim authorization unless
        `trusted_internal_override=True` is explicitly provided for internal recovery.
        """
        now = _now_ms() if now_ms is None else int(now_ms)
        with self._ro() as conn:
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            if row is None:
                return {'ok': False, 'status': 'unknown_request', 'request_id': request_id}
            req = self._row_to_host_request(row)
            if req['status'] not in ('pending', 'claimed', 'response_queued'):
                return {
                    'ok': False, 'status': 'already_finalized', 'request_status': req['status'],
                    'application_outcome': req.get('apply_outcome'),
                    'request_id': request_id, 'request': req,
                }
            if not trusted_internal_override:
                if req['status'] == 'pending':
                    return {
                        'ok': False, 'status': 'unclaimed_request_rejected', 'request_id': request_id,
                        'actual_claim_epoch': int(req['claim_epoch']),
                        'reason': 'host_request must be claimed with a valid claim_epoch before submitting a response',
                        'request': req,
                    }
                if expected_claim_epoch is None:
                    return {
                        'ok': False, 'status': 'missing_claim_epoch_rejected', 'request_id': request_id,
                        'actual_claim_epoch': int(req['claim_epoch']),
                        'reason': 'expected_claim_epoch is mandatory when submitting a response for a claimed request',
                        'request': req,
                    }
                if int(req['claim_epoch']) != int(expected_claim_epoch):
                    return {
                        'ok': False, 'status': 'stale_claim_rejected', 'request_id': request_id,
                        'expected_claim_epoch': int(expected_claim_epoch),
                        'actual_claim_epoch': int(req['claim_epoch']),
                        'request': req,
                    }
                if expected_claimant is not None and req.get('claimant') and req['claimant'] != str(expected_claimant):
                    return {
                        'ok': False, 'status': 'claimant_mismatch_rejected', 'request_id': request_id,
                        'expected_claimant': str(expected_claimant), 'actual_claimant': req['claimant'],
                        'request': req,
                    }
                if req.get('deadline_ms') is not None and now > int(req['deadline_ms']):
                    return {
                        'ok': False, 'status': 'claim_expired_rejected', 'request_id': request_id,
                        'deadline_ms': int(req['deadline_ms']), 'now_ms': now,
                        'request': req,
                    }
            elif expected_claim_epoch is not None and int(req['claim_epoch']) != int(expected_claim_epoch):
                return {
                    'ok': False, 'status': 'stale_claim_rejected', 'request_id': request_id,
                    'expected_claim_epoch': int(expected_claim_epoch),
                    'actual_claim_epoch': int(req['claim_epoch']),
                    'request': req,
                }
            return {'ok': True, 'request': req}

    def queue_host_response(
        self,
        request_id: str,
        *,
        response: Dict[str, Any],
        usage: Optional[Dict[str, Any]] = None,
        host_meta: Optional[Dict[str, Any]] = None,
        expected_claim_epoch: Optional[int] = None,
        expected_claimant: Optional[str] = None,
        trusted_internal_override: bool = False,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Durably queue a claimed host LLM response for warm-hub application by the running worker.

        Preserves legitimate claim ownership (`claimant`, `claim_epoch`) while preventing
        stale-claim requeueing or duplicate webhook nudges. Handles identical duplicates
        idempotently and rejects conflicting duplicates or stale epochs.
        """
        now = _now_ms() if ts_ms is None else int(ts_ms)
        resp_dump = _dumps(response)
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            if row is None:
                return {'ok': False, 'status': 'unknown_request', 'request_id': request_id}
            req = self._row_to_host_request(row)
            if req['status'] == 'response_queued':
                if expected_claim_epoch is not None and int(req['claim_epoch']) != int(expected_claim_epoch):
                    return {
                        'ok': False, 'status': 'stale_claim_rejected', 'request_id': request_id,
                        'expected_claim_epoch': int(expected_claim_epoch), 'actual_claim_epoch': int(req['claim_epoch']),
                        'request': req,
                    }
                if expected_claimant is not None and req.get('claimant') and req['claimant'] != str(expected_claimant):
                    return {
                        'ok': False, 'status': 'claimant_mismatch_rejected', 'request_id': request_id,
                        'expected_claimant': str(expected_claimant), 'actual_claimant': req['claimant'],
                        'request': req,
                    }
                if row['response_json'] == resp_dump:
                    return {
                        'ok': True, 'duplicate': True, 'status': 'queued', 'application_outcome': 'queued',
                        'already_queued': True, 'request_id': request_id, 'request': req,
                    }
                return {
                    'ok': False, 'status': 'response_already_queued_conflict', 'application_outcome': 'queued',
                    'request_id': request_id, 'request': req,
                }
            chk = self.verify_active_claim(
                request_id,
                expected_claim_epoch=expected_claim_epoch,
                expected_claimant=expected_claimant,
                now_ms=now,
                trusted_internal_override=trusted_internal_override,
            )
            if not chk['ok']:
                return chk
            clauses = ["request_id=?", "status='claimed'"]
            params: List[Any] = [request_id]
            if not trusted_internal_override:
                clauses.append("claim_epoch=?")
                params.append(int(expected_claim_epoch))
            elif expected_claim_epoch is not None:
                clauses.append("claim_epoch=?")
                params.append(int(expected_claim_epoch))
            cur = conn.execute(
                f"UPDATE host_requests SET status='response_queued', submitted_ms=?, response_json=?, "
                f"usage_json=?, host_meta_json=?, apply_outcome='queued', apply_last_error=NULL "
                f"WHERE {' AND '.join(clauses)}",
                [
                    now, resp_dump,
                    _dumps(usage) if usage is not None else None,
                    _dumps(host_meta) if host_meta is not None else None,
                    *params,
                ],
            )
            if cur.rowcount != 1:
                return {'ok': False, 'status': 'stale_claim_rejected', 'request_id': request_id}
            new_row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            return {
                'ok': True, 'duplicate': False, 'status': 'queued', 'application_outcome': 'queued',
                'already_queued': False, 'request_id': request_id, 'request': self._row_to_host_request(new_row),
            }

    def list_queued_responses(self, *, kind: Optional[str] = None, now_ms: Optional[int] = None) -> List[Dict[str, Any]]:
        """List durably queued responses awaiting warm-hub application (P0 first)."""
        now = _now_ms() if now_ms is None else int(now_ms)
        with self._ro() as conn:
            clauses = ["status='response_queued'", "(deadline_ms IS NULL OR deadline_ms >= ?)"]
            params: List[Any] = [now]
            if kind:
                clauses.append('kind=?')
                params.append(kind)
            rows = conn.execute(
                f"SELECT * FROM host_requests WHERE {' AND '.join(clauses)} "
                f"ORDER BY priority ASC, COALESCE(submitted_ms, created_ms) ASC, created_ms ASC",
                params,
            ).fetchall()
            return [self._row_to_host_request(r) for r in rows]

    def has_queued_responses(self) -> bool:
        with self._ro() as conn:
            row = conn.execute("SELECT 1 FROM host_requests WHERE status='response_queued' LIMIT 1").fetchone()
            return row is not None

    def has_pending_undelivered_webhooks(self) -> bool:
        with self._ro() as conn:
            row = conn.execute(
                "SELECT 1 FROM host_requests WHERE status='pending' AND webhook_delivered_ms IS NULL LIMIT 1"
            ).fetchone()
            return row is not None

    def record_response_deferred(
        self,
        request_id: str,
        *,
        error: str,
        expected_claim_epoch: Optional[int] = None,
        max_apply_attempts: int = 5,
        freshness_diagnostics: Optional[Dict[str, Any]] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Record a bounded deferral when live market evidence is temporarily unavailable."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        fdiag_json = _dumps(freshness_diagnostics) if freshness_diagnostics is not None else None
        diag_json = _dumps(diagnostics) if diagnostics is not None else None
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            if row is None:
                return {'ok': False, 'status': 'unknown_request', 'request_id': request_id}
            req = self._row_to_host_request(row)
            if req['status'] != 'response_queued':
                return {'ok': False, 'status': 'not_queued', 'request_status': req['status'], 'request': req}
            if expected_claim_epoch is not None and int(req['claim_epoch']) != int(expected_claim_epoch):
                return {'ok': False, 'status': 'stale_claim_rejected', 'request': req}
            next_att = int(req.get('apply_attempts') or 0) + 1
            if next_att >= int(max_apply_attempts):
                err_txt = f'evidence_unavailable_exhausted:{str(error)[:420]}'
                conn.execute(
                    "UPDATE host_requests SET status='rejected', completed_ms=?, apply_attempts=?, "
                    "apply_last_ms=?, apply_last_error=?, apply_outcome='rejected', error=?, "
                    "freshness_diagnostics_json=COALESCE(?, freshness_diagnostics_json), "
                    "diagnostics_json=COALESCE(?, diagnostics_json) "
                    "WHERE request_id=? AND status='response_queued' AND claim_epoch=?",
                    (now, next_att, now, err_txt, err_txt, fdiag_json, diag_json, request_id, int(req['claim_epoch'])),
                )
                fin = self._row_to_host_request(conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone())
                return {'ok': True, 'outcome': 'rejected', 'exhausted': True, 'apply_attempts': next_att, 'request': fin}
            err_txt = str(error)[:480]
            conn.execute(
                "UPDATE host_requests SET apply_attempts=?, apply_last_ms=?, apply_last_error=?, apply_outcome='deferred', "
                "freshness_diagnostics_json=COALESCE(?, freshness_diagnostics_json), "
                "diagnostics_json=COALESCE(?, diagnostics_json) "
                "WHERE request_id=? AND status='response_queued' AND claim_epoch=?",
                (next_att, now, err_txt, fdiag_json, diag_json, request_id, int(req['claim_epoch'])),
            )
            upd = self._row_to_host_request(conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone())
            return {'ok': True, 'outcome': 'deferred', 'exhausted': False, 'apply_attempts': next_att, 'request': upd}

    def finalize_queued_host_response(
        self,
        request_id: str,
        *,
        status: str,
        apply_outcome: str,
        error: Optional[str] = None,
        expected_claim_epoch: Optional[int] = None,
        ts_ms: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically finalize a queued response as applied/completed or rejected (CAS fenced)."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            clauses = ["request_id=?", "status='response_queued'"]
            params: List[Any] = [request_id]
            if expected_claim_epoch is not None:
                clauses.append("claim_epoch=?")
                params.append(int(expected_claim_epoch))
            cur = conn.execute(
                f"UPDATE host_requests SET status=?, completed_ms=?, apply_attempts=apply_attempts+1, "
                f"apply_last_ms=?, apply_last_error=?, apply_outcome=?, error=? WHERE {' AND '.join(clauses)}",
                [status, now, now, (str(error)[:480] if error else None), apply_outcome, (str(error)[:480] if error else None), *params],
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            return self._row_to_host_request(row)

    def complete_host_request(
        self,
        request_id: str,
        *,
        response: Dict[str, Any],
        usage: Optional[Dict[str, Any]] = None,
        host_meta: Optional[Dict[str, Any]] = None,
        status: str = 'completed',
        apply_outcome: Optional[str] = None,
        error: Optional[str] = None,
        freshness_diagnostics: Optional[Dict[str, Any]] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
        thread_generation: Optional[int] = None,
        expected_claim_epoch: Optional[int] = None,
        expected_claimant: Optional[str] = None,
        trusted_internal_override: bool = False,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        eff_outcome = apply_outcome or ('applied' if status == 'completed' else status)
        with self._tx() as conn:
            chk = self.verify_active_claim(
                request_id,
                expected_claim_epoch=expected_claim_epoch,
                expected_claimant=expected_claimant,
                now_ms=now,
                trusted_internal_override=trusted_internal_override,
            )
            if not chk['ok']:
                raise C05StateError(f"host_request fencing rejected ({chk['status']}): {request_id}")
            clauses = ["request_id=?", "status IN ('pending','claimed','response_queued')"]
            params: List[Any] = [request_id]
            if not trusted_internal_override:
                clauses[1] = "status IN ('claimed','response_queued')"
                clauses.append("claim_epoch=?")
                params.append(int(expected_claim_epoch))
            elif expected_claim_epoch is not None:
                clauses.append("claim_epoch=?")
                params.append(int(expected_claim_epoch))
            cur = conn.execute(
                f"UPDATE host_requests SET status=?, completed_ms=?, response_json=?, usage_json=?, host_meta_json=?, "
                f"apply_attempts=apply_attempts+1, apply_last_ms=?, apply_outcome=?, apply_last_error=?, error=?, "
                f"freshness_diagnostics_json=COALESCE(?, freshness_diagnostics_json), "
                f"diagnostics_json=COALESCE(?, diagnostics_json), "
                f"thread_generation=COALESCE(?, thread_generation) "
                f"WHERE {' AND '.join(clauses)}",
                [
                    status, now, _dumps(response),
                    _dumps(usage) if usage is not None else None,
                    _dumps(host_meta) if host_meta is not None else None,
                    now, eff_outcome, (str(error)[:480] if error else None), (str(error)[:480] if error else None),
                    (_dumps(freshness_diagnostics) if freshness_diagnostics is not None else None),
                    (_dumps(diagnostics) if diagnostics is not None else None),
                    (int(thread_generation) if thread_generation is not None else None),
                    *params,
                ],
            )
            if cur.rowcount != 1:
                raise C05StateError(f'host_request CAS update failed: {request_id}')
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            return self._row_to_host_request(row)

    def fail_host_request(
        self, request_id: str, *, error: str, status: str = 'failed',
        response: Optional[Dict[str, Any]] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
        expected_claim_epoch: Optional[int] = None, expected_claimant: Optional[str] = None,
        trusted_internal_override: bool = False, ts_ms: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            chk = self.verify_active_claim(
                request_id,
                expected_claim_epoch=expected_claim_epoch,
                expected_claimant=expected_claimant,
                now_ms=now,
                trusted_internal_override=trusted_internal_override,
            )
            if not chk['ok']:
                return None
            clauses = ["request_id=?", "status IN ('pending','claimed')"]
            params: List[Any] = [request_id]
            if not trusted_internal_override:
                clauses[1] = "status='claimed'"
                clauses.append("claim_epoch=?")
                params.append(int(expected_claim_epoch))
            elif expected_claim_epoch is not None:
                clauses.append("claim_epoch=?")
                params.append(int(expected_claim_epoch))
            cur = conn.execute(
                f"UPDATE host_requests SET status=?, completed_ms=?, error=?, "
                f"response_json=COALESCE(?, response_json), "
                f"diagnostics_json=COALESCE(?, diagnostics_json) "
                f"WHERE {' AND '.join(clauses)}",
                [
                    status, now, str(error)[:4096],
                    (_dumps(response) if response is not None else None),
                    (_dumps(diagnostics) if diagnostics is not None else None),
                    *params,
                ],
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute('SELECT * FROM host_requests WHERE request_id=?', (request_id,)).fetchone()
            return self._row_to_host_request(row)

    def record_webhook_result(
        self,
        request_id: str,
        *,
        delivered: bool,
        error: Optional[str] = None,
        ts_ms: Optional[int] = None,
        covered_request_ids: Optional[Iterable[str]] = None,
    ) -> None:
        """Persist webhook delivery outcome across the primary and any coalesced request IDs."""
        now = _now_ms() if ts_ms is None else int(ts_ms)
        rids = sorted({str(x) for x in (covered_request_ids or (request_id,)) if x})
        if not rids:
            return
        with self._tx() as conn:
            for rid in rids:
                if delivered:
                    conn.execute(
                        "UPDATE host_requests SET webhook_attempts=webhook_attempts+1, webhook_last_ms=?, "
                        "webhook_delivered_ms=?, webhook_last_error=NULL WHERE request_id=?",
                        (now, now, rid),
                    )
                else:
                    conn.execute(
                        "UPDATE host_requests SET webhook_attempts=webhook_attempts+1, webhook_last_ms=?, "
                        "webhook_last_error=? WHERE request_id=?",
                        (now, str(error or 'delivery_failed')[:240], rid),
                    )

    def get_webhook_notification_state(self) -> Dict[str, Any]:
        st = self.get_meta('webhook_notification_state')
        if isinstance(st, dict):
            return copy.deepcopy(st)
        return {
            'last_attempt_ms': None,
            'last_delivered_ms': None,
            'last_error': None,
            'last_http_status': None,
            'consecutive_failures': 0,
            'next_retry_ms': 0,
            'notified_priority': None,
            'notified_request_ids': [],
            'notified_queue_watermark_ms': 0,
            'coalesced_count': 0,
            'delivered_count': 0,
            'failed_count': 0,
        }

    def update_webhook_notification_state(self, state: Dict[str, Any], *, ts_ms: Optional[int] = None) -> Dict[str, Any]:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        self.set_meta('webhook_notification_state', state, ts_ms=now)
        return state

    def get_reassessment_schedule(self, plan_id: Optional[str] = None) -> Dict[str, Any]:
        all_sched = self.get_meta('reassessment_schedule')
        if not isinstance(all_sched, dict):
            all_sched = {}
        if plan_id is not None:
            rec = all_sched.get(str(plan_id))
            return copy.deepcopy(rec) if isinstance(rec, dict) else {}
        return copy.deepcopy(all_sched)

    def set_reassessment_schedule(self, plan_id: str, schedule: Dict[str, Any], *, ts_ms: Optional[int] = None) -> Dict[str, Any]:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        all_sched = self.get_meta('reassessment_schedule')
        if not isinstance(all_sched, dict):
            all_sched = {}
        all_sched[str(plan_id)] = copy.deepcopy(schedule)
        self.set_meta('reassessment_schedule', all_sched, ts_ms=now)
        return copy.deepcopy(schedule)

    def clear_reassessment_schedule(self, plan_id: str, *, ts_ms: Optional[int] = None) -> None:
        now = _now_ms() if ts_ms is None else int(ts_ms)
        all_sched = self.get_meta('reassessment_schedule')
        if isinstance(all_sched, dict) and str(plan_id) in all_sched:
            all_sched.pop(str(plan_id), None)
            self.set_meta('reassessment_schedule', all_sched, ts_ms=now)

    def list_pending_webhook_retries(
        self,
        *,
        retry_after_ms: int = 15_000,
        max_backoff_ms: int = 300_000,
        unclaimed_renudge_ms: int = 180_000,
        now_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """List valid pending requests needing deadline-aware webhook retry or unclaimed re-nudge.

        Continues bounded exponential backoff until delivered, claimed, cancelled, or expired
        (never permanently stranding a valid pending consultation after a fixed attempt cap).
        """
        now = _now_ms() if now_ms is None else int(now_ms)
        with self._ro() as conn:
            rows = conn.execute(
                "SELECT * FROM host_requests WHERE status='pending' "
                "AND (deadline_ms IS NULL OR deadline_ms >= ?) "
                "ORDER BY priority ASC, created_ms ASC",
                (now,),
            ).fetchall()
        due: List[Dict[str, Any]] = []
        for r in rows:
            req = self._row_to_host_request(r)
            att = int(req.get('webhook_attempts') or 0)
            last_ms = req.get('webhook_last_ms')
            deliv_ms = req.get('webhook_delivered_ms')
            if deliv_ms is None:
                # Failed or never sent: bounded exponential backoff
                backoff = min(int(max_backoff_ms), int(retry_after_ms) * (2 ** min(max(0, att - 1), 6))) if att > 0 else 0
                if last_ms is None or (now - int(last_ms)) >= backoff:
                    due.append(req)
            else:
                # Delivered HTTP 2xx, yet host still has not claimed it: bounded re-nudge
                ref_ms = int(last_ms or deliv_ms)
                if (now - ref_ms) >= int(unclaimed_renudge_ms):
                    due.append(req)
        return due

    def expire_stale_host_requests(self, *, now_ms: Optional[int] = None) -> List[Dict[str, Any]]:
        now = _now_ms() if now_ms is None else int(now_ms)
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM host_requests WHERE status IN ('pending','claimed','response_queued') AND deadline_ms IS NOT NULL AND deadline_ms < ?",
                (now,),
            ).fetchall()
            expired = []
            for r in rows:
                conn.execute(
                    "UPDATE host_requests SET status='expired', completed_ms=?, apply_outcome='expired', error='deadline_expired' WHERE request_id=?",
                    (now, r['request_id']),
                )
                expired.append(self._row_to_host_request(conn.execute('SELECT * FROM host_requests WHERE request_id=?', (r['request_id'],)).fetchone()))
            return expired

    # --- Tier 2 Market Shock Detection & Bulletins ---
    def register_market_shock(self, shock_summary: str, *, detected_ms: Optional[int] = None) -> int:
        """Register a material market development at DETECTION time (before shared LLM finishes)."""
        now = _now_ms() if detected_ms is None else int(detected_ms)
        with self._tx() as conn:
            cur = conn.execute(
                'INSERT INTO market_bulletins(detected_ms, published_ms, shock_summary, bulletin_json) VALUES(?, NULL, ?, NULL)',
                (now, shock_summary),
            )
            return int(cur.lastrowid)

    def publish_market_bulletin(self, regime_revision: int, bulletin: Dict[str, Any], *, published_ms: Optional[int] = None) -> None:
        now = _now_ms() if published_ms is None else int(published_ms)
        with self._tx() as conn:
            conn.execute(
                'UPDATE market_bulletins SET published_ms=?, bulletin_json=? WHERE regime_revision=?',
                (now, _dumps(bulletin), int(regime_revision)),
            )

    def latest_bulletin(self) -> Optional[Dict[str, Any]]:
        with self._ro() as conn:
            row = conn.execute('SELECT * FROM market_bulletins ORDER BY regime_revision DESC LIMIT 1').fetchone()
            if row is None:
                return None
            return {
                'regime_revision': row['regime_revision'],
                'detected_ms': row['detected_ms'],
                'published_ms': row['published_ms'],
                'shock_summary': row['shock_summary'],
                'bulletin': json.loads(row['bulletin_json']) if row['bulletin_json'] else None,
            }

    # --- WP16: Bounded Backward-Compatible Progressive Candidate Publication ---

    PROGRESSIVE_RUN_STATUSES = frozenset(('open', 'completed', 'partial_failed', 'cancelled'))

    def open_progressive_run(
        self,
        run_id: str,
        *,
        bundle_id: str,
        c04_run_id: Optional[str] = None,
        expected_candidates: Optional[int] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Open a progressive candidate publication run idempotently."""
        if not run_id or not bundle_id:
            raise C05StateError('run_id and bundle_id are required')
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM progressive_runs WHERE run_id=?', (run_id,)).fetchone()
            if row is not None:
                return {
                    'run_id': row['run_id'],
                    'bundle_id': row['bundle_id'],
                    'c04_run_id': row['c04_run_id'],
                    'status': row['status'],
                    'expected_candidates': row['expected_candidates'],
                    'published_count': int(row['published_count']),
                    'failed_count': int(row['failed_count']),
                    'already_existed': True,
                    'execution_authorized': False,
                }
            conn.execute(
                """
                INSERT INTO progressive_runs (
                    run_id, bundle_id, c04_run_id, status, expected_candidates,
                    published_count, failed_count, error_summary, created_ms, updated_ms, completed_ms
                ) VALUES (?, ?, ?, 'open', ?, 0, 0, NULL, ?, ?, NULL)
                """,
                (run_id, bundle_id, c04_run_id, expected_candidates, now, now),
            )
            return {
                'run_id': run_id,
                'bundle_id': bundle_id,
                'c04_run_id': c04_run_id,
                'status': 'open',
                'expected_candidates': expected_candidates,
                'published_count': 0,
                'failed_count': 0,
                'already_existed': False,
                'execution_authorized': False,
            }

    def publish_progressive_candidate(
        self,
        *,
        run_id: str,
        bundle_id: str,
        candidate_id: str,
        plan: Dict[str, Any],
        plan_revision: Optional[int] = None,
        c04_run_id: Optional[str] = None,
        expected_plan_revision: Optional[int] = None,
        reserve_risk: bool = True,
        max_portfolio_risk_usd: float = 1000.0,
        max_cluster_risk_usd: float = 500.0,
        now_ms: Optional[int] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically publish one validated candidate with immutable (run_id, candidate_id, plan_revision).

        Separates plan availability from portfolio/cluster risk commitment:
        - Persists/updates the plan immediately so plan consumers can inspect it.
        - Serializes `$1,000` portfolio / `$500` cluster risk reservations inside the same
          SQLite `BEGIN IMMEDIATE` transaction across concurrent arrivals.
        - Never reserves risk for or labels `MONITOR_ONLY` plans as actionable.
        - Never replaces a terminal plan or newer revision with a stale candidate.
        """
        if not isinstance(plan, dict):
            raise C05StateError('plan must be a dict')
        if plan.get('execution_authorized') is not False:
            raise C05StateError('hard lock violation: execution_authorized must be false')
        if not run_id or not bundle_id or not candidate_id:
            raise C05StateError('run_id, bundle_id, and candidate_id are required')
        pid = str(plan.get('plan_id') or '').strip()
        sym = str(plan.get('symbol') or '').strip()
        if not pid or not sym:
            raise C05StateError('plan.plan_id and plan.symbol are required')
        rev = int(plan_revision if plan_revision is not None else (plan.get('plan_revision') or 1))
        if rev < 1:
            raise C05StateError('plan_revision must be >= 1')
        now = _now_ms() if ts_ms is None else int(ts_ms)
        check_now = now if now_ms is None else int(now_ms)

        disp = str(plan.get('disposition') or 'prepare')
        if disp == 'reject':
            init_state = 'CANCELLED'
        elif disp == 'prepare':
            init_state = 'ARMED'
        elif disp == 'monitor_only':
            init_state = 'MONITOR_ONLY'
        else:
            init_state = 'SUSPENDED'

        cluster_id = (
            (plan.get('cluster_ids') or [None])[0]
            if isinstance(plan.get('cluster_ids'), list)
            else plan.get('cluster_id')
        )
        conflict_group = plan.get('conflict_group')
        risk_usd = float((plan.get('sizing_and_costs') or {}).get('max_dollar_risk_usd') or 0.0)
        lineage_id = str(plan.get('exposure_lineage_id') or pid)
        plan_serialized = _dumps(plan)

        with self._tx() as conn:
            # 1. Ensure progressive run exists and is open.
            rrow = conn.execute('SELECT * FROM progressive_runs WHERE run_id=?', (run_id,)).fetchone()
            if rrow is None:
                conn.execute(
                    """
                    INSERT INTO progressive_runs (
                        run_id, bundle_id, c04_run_id, status, expected_candidates,
                        published_count, failed_count, error_summary, created_ms, updated_ms, completed_ms
                    ) VALUES (?, ?, ?, 'open', NULL, 0, 0, NULL, ?, ?, NULL)
                    """,
                    (run_id, bundle_id, c04_run_id, now, now),
                )
            elif rrow['status'] in ('cancelled', 'completed'):
                return {
                    'accepted': False,
                    'status': 'run_closed',
                    'run_status': rrow['status'],
                    'run_id': run_id,
                    'candidate_id': candidate_id,
                    'plan_id': pid,
                    'plan_revision': rev,
                    'plan_available': False,
                    'actionable': False,
                    'risk_reserved': False,
                    'execution_authorized': False,
                }

            # 2. Immutable (run_id, candidate_id, plan_revision) idempotency check.
            dup = conn.execute(
                'SELECT * FROM progressive_candidates WHERE run_id=? AND candidate_id=? AND plan_revision=?',
                (run_id, candidate_id, rev),
            ).fetchone()
            if dup is not None:
                is_actionable = bool(dup['state'] == 'ARMED' and dup['risk_reserved'])
                return {
                    'accepted': dup['status'] == 'published',
                    'duplicate': True,
                    'status': dup['status'],
                    'run_id': run_id,
                    'candidate_id': candidate_id,
                    'plan_id': dup['plan_id'],
                    'plan_revision': int(dup['plan_revision']),
                    'state': dup['state'],
                    'disposition': dup['disposition'],
                    'plan_available': dup['status'] == 'published',
                    'actionable': is_actionable,
                    'risk_reserved': bool(dup['risk_reserved']),
                    'risk_reservation_reason': dup['risk_reservation_reason'],
                    'execution_authorized': False,
                }

            # 3. Expiry guard before mutating state.
            clocks = plan.get('clocks') or {}
            e_exp = clocks.get('entry_expiry_ts')
            r_dl = clocks.get('reassessment_deadline_ts')
            expired_reason = None
            if type(e_exp) is int and check_now >= e_exp:
                expired_reason = 'plan_expired_at_publish'
            elif disp == 'monitor_only' and type(r_dl) is int and check_now >= r_dl:
                expired_reason = 'reassessment_deadline_expired_at_publish'
            if expired_reason is not None:
                conn.execute(
                    """
                    INSERT INTO progressive_candidates (
                        run_id, candidate_id, plan_revision, plan_id, symbol, disposition, state,
                        risk_usd, cluster_id, conflict_group, status, risk_reserved, risk_reservation_reason,
                        plan_json, published_ms, updated_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'rejected', 0, ?, ?, ?, ?)
                    """,
                    (run_id, candidate_id, rev, pid, sym, disp, init_state, risk_usd, cluster_id, conflict_group, expired_reason, plan_serialized, now, now),
                )
                conn.execute(
                    'UPDATE progressive_runs SET failed_count=failed_count+1, updated_ms=? WHERE run_id=?',
                    (now, run_id),
                )
                return {
                    'accepted': False,
                    'duplicate': False,
                    'status': 'rejected',
                    'reason': expired_reason,
                    'run_id': run_id,
                    'candidate_id': candidate_id,
                    'plan_id': pid,
                    'plan_revision': rev,
                    'plan_available': False,
                    'actionable': False,
                    'risk_reserved': False,
                    'execution_authorized': False,
                }

            # 4. CAS & supersession fence against existing plan and candidate revisions.
            existing_plan = conn.execute('SELECT * FROM plans WHERE plan_id=?', (pid,)).fetchone()
            if existing_plan is not None:
                cur_state = existing_plan['state']
                cur_rev = int(existing_plan['plan_revision'])
                if cur_state in TERMINAL_STATES:
                    conn.execute(
                        """
                        INSERT INTO progressive_candidates (
                            run_id, candidate_id, plan_revision, plan_id, symbol, disposition, state,
                            risk_usd, cluster_id, conflict_group, status, risk_reserved, risk_reservation_reason,
                            plan_json, published_ms, updated_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'superseded', 0, 'terminal_plan_immutable', ?, ?, ?)
                        """,
                        (run_id, candidate_id, rev, pid, sym, disp, cur_state, risk_usd, cluster_id, conflict_group, plan_serialized, now, now),
                    )
                    return {
                        'accepted': False,
                        'duplicate': False,
                        'status': 'superseded',
                        'reason': 'terminal_plan_immutable',
                        'run_id': run_id,
                        'candidate_id': candidate_id,
                        'plan_id': pid,
                        'plan_revision': rev,
                        'current_plan_revision': cur_rev,
                        'plan_available': False,
                        'actionable': False,
                        'risk_reserved': False,
                        'execution_authorized': False,
                    }
                if expected_plan_revision is not None and cur_rev != int(expected_plan_revision):
                    conn.execute(
                        """
                        INSERT INTO progressive_candidates (
                            run_id, candidate_id, plan_revision, plan_id, symbol, disposition, state,
                            risk_usd, cluster_id, conflict_group, status, risk_reserved, risk_reservation_reason,
                            plan_json, published_ms, updated_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'rejected', 0, 'cas_revision_mismatch', ?, ?, ?)
                        """,
                        (run_id, candidate_id, rev, pid, sym, disp, cur_state, risk_usd, cluster_id, conflict_group, plan_serialized, now, now),
                    )
                    return {
                        'accepted': False,
                        'duplicate': False,
                        'status': 'rejected',
                        'reason': 'cas_revision_mismatch',
                        'run_id': run_id,
                        'candidate_id': candidate_id,
                        'plan_id': pid,
                        'plan_revision': rev,
                        'current_plan_revision': cur_rev,
                        'plan_available': False,
                        'actionable': False,
                        'risk_reserved': False,
                        'execution_authorized': False,
                    }
                if rev <= cur_rev:
                    conn.execute(
                        """
                        INSERT INTO progressive_candidates (
                            run_id, candidate_id, plan_revision, plan_id, symbol, disposition, state,
                            risk_usd, cluster_id, conflict_group, status, risk_reserved, risk_reservation_reason,
                            plan_json, published_ms, updated_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'superseded', 0, 'stale_revision_fenced', ?, ?, ?)
                        """,
                        (run_id, candidate_id, rev, pid, sym, disp, cur_state, risk_usd, cluster_id, conflict_group, plan_serialized, now, now),
                    )
                    return {
                        'accepted': False,
                        'duplicate': False,
                        'status': 'superseded',
                        'reason': 'stale_revision_fenced',
                        'run_id': run_id,
                        'candidate_id': candidate_id,
                        'plan_id': pid,
                        'plan_revision': rev,
                        'current_plan_revision': cur_rev,
                        'plan_available': False,
                        'actionable': False,
                        'risk_reserved': False,
                        'execution_authorized': False,
                    }

            # Mark any older published candidate revisions for the same (run_id, candidate_id) as superseded.
            conn.execute(
                """
                UPDATE progressive_candidates
                SET status='superseded', updated_ms=?
                WHERE run_id=? AND candidate_id=? AND plan_revision<? AND status='published'
                """,
                (now, run_id, candidate_id, rev),
            )

            # 5. Persist plan availability in `plans` table.
            reg_row = conn.execute('SELECT COALESCE(MAX(regime_revision),0) FROM market_bulletins').fetchone()
            reg_rev = int(reg_row[0]) if reg_row else 0
            if existing_plan is None:
                ledger = [{'ts_ms': now, 'from': None, 'to': init_state, 'reason': f'progressive_publish:{run_id}:{candidate_id}', 'epistemic_class': 'observed_live_shadow_decision'}]
                conn.execute(
                    """
                    INSERT INTO plans (
                        plan_id, bundle_id, parent_plan_id, exposure_lineage_id, plan_revision,
                        symbol, direction, cluster_id, conflict_group, state, profile_tier,
                        thesis_change_reason, owner_authorized_risk_usd, regime_revision_seen,
                        cluster_revision_seen, plan_json, dependency_json, decision_ledger_json,
                        created_ms, updated_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sentinel', NULL, ?, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        pid, bundle_id, plan.get('parent_plan_id'), lineage_id, rev,
                        sym, plan.get('direction'), cluster_id, conflict_group,
                        init_state, risk_usd, reg_rev, plan_serialized,
                        _dumps(plan.get('market_dependency_profile') or {}),
                        _dumps(ledger), now, now,
                    ),
                )
            else:
                old_ledger = json.loads(existing_plan['decision_ledger_json'] or '[]')
                old_ledger.append({'ts_ms': now, 'from': existing_plan['state'], 'to': init_state, 'reason': f'progressive_supersede:{run_id}:{candidate_id}:r{rev}', 'epistemic_class': 'observed_live_shadow_decision'})
                conn.execute(
                    """
                    UPDATE plans
                    SET bundle_id=?, plan_revision=?, cluster_id=?, conflict_group=?, state=?,
                        owner_authorized_risk_usd=?, plan_json=?, dependency_json=?,
                        decision_ledger_json=?, updated_ms=?
                    WHERE plan_id=?
                    """,
                    (
                        bundle_id, rev, cluster_id, conflict_group, init_state,
                        risk_usd, plan_serialized,
                        _dumps(plan.get('market_dependency_profile') or {}),
                        _dumps(old_ledger[-64:]), now, pid,
                    ),
                )

            # 6. Serialized portfolio/cluster risk commitment (separate from plan availability).
            risk_reserved = False
            risk_reason = None
            if init_state != 'ARMED':
                risk_reason = 'not_actionable_state'
            elif not reserve_risk:
                risk_reason = 'reservation_deferred'
            elif risk_usd <= 0:
                risk_reason = 'zero_risk_plan'
            else:
                existing_res = conn.execute(
                    "SELECT * FROM portfolio_reservations WHERE plan_id=? AND status='ACTIVE'",
                    (pid,),
                ).fetchone()
                if existing_res is not None:
                    risk_reserved = True
                    risk_reason = 'already_reserved'
                else:
                    conflict = None
                    if conflict_group:
                        conflict = conn.execute(
                            "SELECT plan_id FROM portfolio_reservations WHERE conflict_group=? AND status='ACTIVE' AND plan_id!=?",
                            (conflict_group, pid),
                        ).fetchone()
                    if conflict is not None:
                        risk_reserved = False
                        risk_reason = 'conflict_group_active'
                    else:
                        tot_risk = float(
                            conn.execute(
                                "SELECT COALESCE(SUM(reserved_risk_usd),0.0) FROM portfolio_reservations WHERE status='ACTIVE'"
                            ).fetchone()[0]
                        )
                        if tot_risk + risk_usd > max_portfolio_risk_usd + 1e-6:
                            risk_reserved = False
                            risk_reason = 'portfolio_risk_cap_exceeded'
                        else:
                            clusters = self._risk_clusters(plan, cluster_id)
                            cluster_blocked = False
                            if max_cluster_risk_usd is not None and clusters:
                                active_by_cluster = self._active_risk_by_cluster(conn)
                                for cl in sorted(clusters):
                                    used = active_by_cluster.get(cl, 0.0)
                                    if used + risk_usd > max_cluster_risk_usd + 1e-6:
                                        risk_reserved = False
                                        risk_reason = 'cluster_risk_cap_exceeded'
                                        cluster_blocked = True
                                        break
                            if not cluster_blocked:
                                conn.execute(
                                    """
                                    INSERT INTO portfolio_reservations (
                                        reservation_id, plan_id, exposure_lineage_id, symbol, cluster_id,
                                        conflict_group, reserved_risk_usd, status, updated_ms
                                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
                                    ON CONFLICT(reservation_id) DO UPDATE SET
                                        exposure_lineage_id=excluded.exposure_lineage_id,
                                        cluster_id=excluded.cluster_id,
                                        conflict_group=excluded.conflict_group,
                                        reserved_risk_usd=excluded.reserved_risk_usd,
                                        status='ACTIVE',
                                        updated_ms=excluded.updated_ms
                                    """,
                                    (pid, pid, lineage_id, sym, cluster_id, conflict_group, risk_usd, now),
                                )
                                risk_reserved = True
                                risk_reason = 'reserved'

            # 7. Record candidate row & bump run counter atomically.
            conn.execute(
                """
                INSERT INTO progressive_candidates (
                    run_id, candidate_id, plan_revision, plan_id, symbol, disposition, state,
                    risk_usd, cluster_id, conflict_group, status, risk_reserved, risk_reservation_reason,
                    plan_json, published_ms, updated_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'published', ?, ?, ?, ?, ?)
                """,
                (
                    run_id, candidate_id, rev, pid, sym, disp, init_state,
                    risk_usd, cluster_id, conflict_group, int(risk_reserved), risk_reason,
                    plan_serialized, now, now,
                ),
            )
            conn.execute(
                'UPDATE progressive_runs SET published_count=published_count+1, updated_ms=? WHERE run_id=?',
                (now, run_id),
            )
            conn.execute(
                'INSERT OR IGNORE INTO events(event_id,plan_id,position_id,ts_ms,event_type,epistemic_class,payload_json) '
                'VALUES(?,?,NULL,?,?,?,?)',
                (
                    f'prog:{run_id}:{candidate_id}:r{rev}', pid, now,
                    'PROGRESSIVE_CANDIDATE_PUBLISHED', 'observed_live_shadow_decision',
                    _dumps({
                        'run_id': run_id, 'candidate_id': candidate_id, 'plan_revision': rev,
                        'state': init_state, 'disposition': disp, 'risk_reserved': risk_reserved,
                        'risk_reservation_reason': risk_reason,
                    }),
                ),
            )
            return {
                'accepted': True,
                'duplicate': False,
                'status': 'published',
                'run_id': run_id,
                'candidate_id': candidate_id,
                'plan_id': pid,
                'plan_revision': rev,
                'state': init_state,
                'disposition': disp,
                'plan_available': True,
                'actionable': bool(init_state == 'ARMED' and risk_reserved),
                'risk_reserved': risk_reserved,
                'risk_reservation_reason': risk_reason,
                'risk_usd': risk_usd,
                'execution_authorized': False,
            }

    def finalize_progressive_run(
        self,
        run_id: str,
        *,
        status: str = 'completed',
        error_summary: Optional[str] = None,
        release_reservations: bool = True,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Finalize a progressive run as completed, partial_failed, or cancelled."""
        if status not in ('completed', 'partial_failed', 'cancelled'):
            raise C05StateError(f'invalid progressive run terminal status: {status}')
        now = _now_ms() if ts_ms is None else int(ts_ms)
        with self._tx() as conn:
            row = conn.execute('SELECT * FROM progressive_runs WHERE run_id=?', (run_id,)).fetchone()
            if row is None:
                raise C05StateError(f'unknown progressive run_id: {run_id}')
            released_count = 0
            if status == 'cancelled' and release_reservations:
                crows = conn.execute(
                    "SELECT DISTINCT plan_id FROM progressive_candidates WHERE run_id=? AND status='published'",
                    (run_id,),
                ).fetchall()
                for crow in crows:
                    cur = conn.execute(
                        "UPDATE portfolio_reservations SET status='RELEASED', updated_ms=? WHERE plan_id=? AND status='ACTIVE'",
                        (now, crow['plan_id']),
                    )
                    released_count += int(cur.rowcount or 0)
                conn.execute(
                    "UPDATE progressive_candidates SET status='cancelled', risk_reserved=0, updated_ms=? WHERE run_id=? AND status='published'",
                    (now, run_id),
                )
            conn.execute(
                """
                UPDATE progressive_runs
                SET status=?, error_summary=?, updated_ms=?, completed_ms=?
                WHERE run_id=?
                """,
                (status, error_summary, now, now, run_id),
            )
            return {
                'run_id': run_id,
                'status': status,
                'published_count': int(row['published_count']),
                'failed_count': int(row['failed_count']),
                'reservations_released': released_count,
                'error_summary': error_summary,
                'execution_authorized': False,
            }

    def get_progressive_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._ro() as conn:
            row = conn.execute('SELECT * FROM progressive_runs WHERE run_id=?', (run_id,)).fetchone()
            if row is None:
                return None
            return dict(row)

    def list_progressive_candidates(
        self,
        *,
        run_id: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        q = 'SELECT * FROM progressive_candidates WHERE 1=1'
        params: List[Any] = []
        if run_id is not None:
            q += ' AND run_id=?'
            params.append(run_id)
        if status is not None:
            q += ' AND status=?'
            params.append(status)
        q += ' ORDER BY published_ms ASC, candidate_id ASC, plan_revision ASC'
        with self._ro() as conn:
            return [dict(r) for r in conn.execute(q, params).fetchall()]

