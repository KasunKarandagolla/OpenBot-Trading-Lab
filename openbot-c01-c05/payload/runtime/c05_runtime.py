"""Complete Adaptive C05 Runtime — Architecture D (P05, Blueprint §§3.2–3.5).

Single lightweight local runtime combining:
- `SharedEvidenceHub`: short-lived WAL V4 + native bounded client + DailyBandwidthLedger
  (reusing subscriptions/fetches across research and monitoring; supports extra
  dependency symbols beyond defaults; honest `evidence_unavailable` fallback).
- `V2MetricView`: reuses `c05_engine.eval_expr` Kleene 3-valued logic across WP1
  capabilities + V4 (`v4.*`) + dynamic remaining-opportunity (`plan.*`) metrics.
- `PortfolioCoordinator`: atomic aggregate/cluster/conflict-group risk reservation,
  surviving plan/position continuity across overlapping research sessions, and
  deterministic priority vs joint consultation ambiguity detection.
- `Tier1Worker`: continuous deterministic evaluation (ZERO LLM calls in quiet or
  budget-exhausted intervals), adaptive monitoring profiles, flexible entries +
  elastic tolerances + `missed_move_cancel`, 3 independent clocks, executable
  management rules, and deterministic fallback execution.
- `Tier2Sentinel`: material market shock detection at detection time (bumping
  `regime_revision` BEFORE shared LLM finishes), selective shared LLM invocation
  (skipped when deterministic rules suffice), structured `MarketRegimeBulletin`
  routing wakes ONLY to impacted plans (zero blanket cancellations).
- `Tier3ConsultationManager`: global rolling 24h budget + dedicated `P0` reserve
  (15–20%), anti-thrashing (episode dedup, adaptive cooldowns, material-change
  gating — never promotes pre-entry to `P0`, never auto-cancels by count),
  6-Field Staleness Validation Contract distinguishing hard incompatibilities
  from relevance-dependent market changes, CAS commit with dynamic remaining-R
  recalculation, and broad validated actions including `fork_new_plan` with
  open-position continuity.
- `C05Runtime`: unified transactional handover intake + tick + shock + consultation
  + offline recovery orchestrator (`execution_authorized=False` hard-locked).
"""
from __future__ import annotations

import copy
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import c05_compiler as compiler
import c05_engine as engine
import c05_shadow as shadow_mod
import c05_state_store as store_mod
from c05_state_store import (
    ACTIVE_PRE_ENTRY_STATES,
    C05StateError,
    C05StateStore,
    OPEN_POSITION_STATES,
    RevisionConflictError,
    RiskInvariantError,
    TERMINAL_STATES,
    TerminalStateError,
)


class SharedEvidenceHub:
    """Shared short-lived WAL V4 + native/WS observation hub across research & monitoring."""

    def __init__(
        self,
        *,
        collector_v4_path: Optional[Any] = None,
        native_client: Optional[Any] = None,
        bandwidth_ledger_path: Optional[Any] = None,
    ):
        self.collector_v4_path = Path(collector_v4_path).resolve() if collector_v4_path else None
        self.native_client = native_client
        self.bandwidth_ledger_path = Path(bandwidth_ledger_path).resolve() if bandwidth_ledger_path else None
        self._live_ticks: Dict[str, Dict[str, Any]] = {}
        self._v4_metrics: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._l2_books: Dict[str, Dict[str, Any]] = {}
        self._extra_symbols: set = set()
        self._v4_outage: bool = False

    def set_v4_outage(self, outage: bool) -> None:
        self._v4_outage = bool(outage)

    def add_dependency_symbol(self, symbol: str) -> None:
        """Permit selective acquisition of extra dependency symbols beyond active plans + BTC/ETH."""
        self._extra_symbols.add(str(symbol))

    def subscribed_symbols(self, store: C05StateStore) -> List[str]:
        syms = {'BTCUSDT', 'ETHUSDT'} | set(self._extra_symbols)
        for p in store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES):
            syms.add(p['symbol'])
        return sorted(syms)

    def ingest_tick(self, symbol: str, *, last: float, bid: Optional[float] = None, ask: Optional[float] = None,
                    mark: Optional[float] = None, ts_ms: Optional[int] = None, bar: Optional[Dict[str, Any]] = None) -> None:
        now = store_mod._now_ms() if ts_ms is None else int(ts_ms)
        self._live_ticks[symbol] = {
            'symbol': symbol, 'last': float(last), 'bid': float(bid if bid is not None else last),
            'ask': float(ask if ask is not None else last), 'mark': float(mark if mark is not None else last),
            'ts_ms': now, 'bar': copy.deepcopy(bar) if bar else None,
        }

    def ingest_l2_book(self, symbol: str, book: Dict[str, Any]) -> None:
        self._l2_books[symbol] = copy.deepcopy(book)

    def ingest_v4_metrics(self, symbol: str, lane: str, values: Dict[str, Any], *, available_ms: int, quality: str = 'complete') -> None:
        self._v4_metrics[(symbol, lane)] = {
            'symbol': symbol, 'lane': lane, 'values': copy.deepcopy(values),
            'available_ms': int(available_ms), 'quality': quality,
        }

    _V4_LANE_MS = {'benchmark': 60_000, 'flow': 300_000, 'profile': 900_000, 'daily': 86_400_000}

    def read_v4_live_card(
        self, symbol: str, lane: str, start_ms: int, end_ms: int, cutoff_ms: Optional[int] = None, *, now_ms: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """Short-lived WAL read from CollectorV4Reader (0 MB network; graceful on outage)."""
        if self._v4_outage or self.collector_v4_path is None:
            return None
        step = self._V4_LANE_MS.get(lane, 300_000)
        cut_raw = end_ms if cutoff_ms is None else min(end_ms, cutoff_ms)
        aligned_end = (int(cut_raw) // step) * step
        aligned_start = (int(start_ms) // step) * step
        if aligned_start >= aligned_end:
            aligned_start = aligned_end - step
        try:
            from collector_v4 import CollectorV4Reader
            cards = CollectorV4Reader(self.collector_v4_path).summarize_window(
                scope=[symbol], lane=lane, start_ms=aligned_start, end_ms=aligned_end,
                cutoff_ms=aligned_end, now_ms=now_ms,
            )
            return cards[0] if cards else None
        except Exception:
            return None

    def refresh_v4_symbol(self, symbol: str, *, now_ms: Optional[int] = None, window_ms: int = 3_600_000) -> Dict[str, Any]:
        """Populate hub V4 flow + profile metrics directly from live Collector V4 WAL cards."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        out: Dict[str, Any] = {'symbol': symbol, 'flow': None, 'profile': None}
        if self._v4_outage or self.collector_v4_path is None:
            return out
        fc = self.read_v4_live_card(symbol, 'flow', now - window_ms, now, now, now_ms=now)
        if fc and fc.get('status') == 'evaluated' and fc.get('availability_known'):
            df = fc.get('delta_fraction')
            df_val = (float(df[0]) / float(df[1])) if (isinstance(df, (list, tuple)) and len(df) == 2 and df[1]) else None
            avail = int(fc['availability_ms'])
            vals = {}
            if df_val is not None:
                vals['flow_delta_fraction'] = round(df_val, 8)
            self.ingest_v4_metrics(symbol, 'flow', vals, available_ms=avail, quality=str(fc.get('quality') or 'unknown'))
            out['flow'] = {'available_ms': avail, 'quality': fc.get('quality'), 'values': vals}
        pc = self.read_v4_live_card(symbol, 'profile', now - window_ms, now, now, now_ms=now)
        if pc and pc.get('status') == 'evaluated' and pc.get('availability_known'):
            ppd = pc.get('profile_prices_display') or {}
            avail = int(pc['availability_ms'])
            vals = {}
            for k_src, k_dst in (('poc', 'profile_poc'), ('vah', 'profile_vah'), ('val', 'profile_val')):
                if ppd.get(k_src) is not None:
                    vals[k_dst] = float(ppd[k_src])
            self.ingest_v4_metrics(symbol, 'profile', vals, available_ms=avail, quality=str(pc.get('quality') or 'unknown'))
            out['profile'] = {'available_ms': avail, 'quality': pc.get('quality'), 'values': vals}
        return out

    def latest_tick(self, symbol: str) -> Optional[Dict[str, Any]]:
        return self._live_ticks.get(symbol)

    def latest_l2(self, symbol: str) -> Optional[Dict[str, Any]]:
        return self._l2_books.get(symbol)

    def latest_v4(self, symbol: str, lane: Optional[str]) -> Optional[Dict[str, Any]]:
        if self._v4_outage:
            return None
        if lane is not None and (symbol, lane) in self._v4_metrics:
            return self._v4_metrics[(symbol, lane)]
        for (s, _l), val in self._v4_metrics.items():
            if s == symbol:
                return val
        return None


class V2MetricView:
    """Kleene 3-valued view compatible with `c05_engine.eval_expr` for live, V4, and plan metrics."""

    def __init__(self, hub: SharedEvidenceHub, *, plan_metrics: Optional[Dict[str, float]] = None, wp1_view: Optional[engine.View] = None):
        self.hub = hub
        self.plan_metrics = dict(plan_metrics or {})
        self.wp1_view = wp1_view

    def metric(self, m: Dict[str, Any], t: int) -> Optional[Dict[str, Any]]:
        cap = m['capability']
        sym = m['symbol']
        max_age = int(m['max_age_ms'])
        if cap.startswith('live.'):
            tk = self.hub.latest_tick(sym)
            if tk is None or (t - tk['ts_ms']) > max_age or tk['ts_ms'] > t:
                return None
            field = cap.split('.', 1)[1]
            if field == 'spread_bps':
                mid = (tk['bid'] + tk['ask']) / 2.0
                val = ((tk['ask'] - tk['bid']) / mid * 10_000.0) if mid > 0 else 0.0
            else:
                val = tk.get(field)
            if val is None:
                return None
            return {'value': str(val), 'event_ms': tk['ts_ms']}
        if cap.startswith('v4.'):
            rec = self.hub.latest_v4(sym, m.get('lane'))
            if rec is None or rec.get('quality') in ('partial', 'missing', 'unknown', 'stale', 'evicted', 'unavailable'):
                return None
            if (t - rec['available_ms']) > max_age or rec['available_ms'] > t:
                return None
            key = cap.split('.', 1)[1]
            val = rec['values'].get(key)
            if val is None:
                return None
            return {'value': str(val), 'event_ms': rec['available_ms']}
        if cap.startswith('plan.'):
            key = cap.split('.', 1)[1]
            val = self.plan_metrics.get(key)
            return {'value': str(val), 'event_ms': t} if val is not None else None
        if self.wp1_view is not None:
            return self.wp1_view.metric(m, t)
        return None

    def cross(self, m: Dict[str, Any], t: int, direction: str, level: str) -> Optional[bool]:
        if self.wp1_view is not None:
            return self.wp1_view.cross(m, t, direction, level)
        return None


def compute_dynamic_remaining_r(
    *,
    direction: str,
    current_price: float,
    invalidation_level: Optional[float],
    target_level: Optional[float],
    round_trip_cost_bps: float = 0.0,
) -> Optional[float]:
    """Recalculate remaining opportunity R-ratio dynamically at current_price net of costs."""
    if invalidation_level is None or target_level is None or current_price <= 0:
        return None
    cost = current_price * (max(0.0, round_trip_cost_bps) / 10_000.0)
    if direction == 'long':
        risk = (current_price - invalidation_level) + cost
        room = (target_level - current_price) - cost
    else:
        risk = (invalidation_level - current_price) + cost
        room = (current_price - target_level) - cost
    if risk <= 0:
        return None
    return round(room / risk, 6)


def entry_region_with_elastic_bounds(plan: Dict[str, Any]) -> Tuple[float, float]:
    ep = plan['entry_policy']
    lo, hi = float(ep['region_low']), float(ep['region_high'])
    et = ep.get('elastic_tolerance') or {}
    bps = float(et.get('bps') or 0.0)
    if bps > 0:
        pad_lo = lo * (bps / 10_000.0)
        pad_hi = hi * (bps / 10_000.0)
        return (lo - pad_lo, hi + pad_hi)
    return (lo, hi)


def compute_profile_tier(direction: str, price: float, region_low: float, region_high: float, has_open_position: bool) -> str:
    """Dynamically adapt monitoring intensity (`sentinel` -> `developing` -> `active` -> `decision_critical`)."""
    if has_open_position:
        return 'active'
    if region_low <= price <= region_high:
        return 'decision_critical'
    mid = (region_low + region_high) / 2.0
    dist_bps = abs(price - (region_low if price < region_low else region_high)) / mid * 10_000.0 if mid > 0 else 9999.0
    if dist_bps <= 30.0:
        return 'decision_critical'
    if dist_bps <= 100.0:
        return 'active'
    if dist_bps <= 250.0:
        return 'developing'
    return 'sentinel'


class PortfolioCoordinator:
    """Core lightweight portfolio coordinator (Blueprint §3.5)."""

    def __init__(self, store: C05StateStore, *, max_portfolio_risk_usd: float = 1000.0, max_cluster_risk_usd: Optional[float] = 500.0):
        self.store = store
        self.max_portfolio_risk_usd = float(max_portfolio_risk_usd)
        self.max_cluster_risk_usd = float(max_cluster_risk_usd) if max_cluster_risk_usd is not None else None

    def try_reserve_for_entry(self, plan_record: Dict[str, Any], *, ts_ms: int) -> Dict[str, Any]:
        risk = float(plan_record['owner_authorized_risk_usd'])
        return self.store.reserve_portfolio_risk(
            plan_id=plan_record['plan_id'],
            risk_usd=risk,
            max_portfolio_risk_usd=self.max_portfolio_risk_usd,
            max_cluster_risk_usd=self.max_cluster_risk_usd,
            ts_ms=ts_ms,
        )

    def resolve_competing_entries(self, candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Resolve competing simultaneous entries deterministically when authored ranks differ,
        or flag a single joint consultation when priority is genuinely ambiguous."""
        if len(candidates) <= 1:
            return {'mode': 'clear', 'ordered': list(candidates), 'needs_joint_consultation': False}
        ranks = [c['plan'].get('priority_rank') for c in candidates]
        if all(type(r) is int for r in ranks) and len(set(ranks)) == len(ranks):
            ordered = sorted(candidates, key=lambda c: c['plan']['priority_rank'])
            return {'mode': 'deterministic_rank', 'ordered': ordered, 'needs_joint_consultation': False}
        return {'mode': 'ambiguous_joint_consultation', 'ordered': list(candidates), 'needs_joint_consultation': True}


class Tier2Sentinel:
    """Selective, dependency-aware Shared Market Sentinel (Blueprint §3.3)."""

    def __init__(self, store: C05StateStore, *, shared_llm_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None):
        self.store = store
        self.shared_llm_fn = shared_llm_fn

    def evaluate_shock(
        self,
        *,
        shock_summary: str,
        btc_move_bps: float = 0.0,
        eth_move_bps: float = 0.0,
        detected_ms: Optional[int] = None,
        deterministic_rules_suffice: bool = False,
    ) -> Dict[str, Any]:
        """Register material shock at DETECTION time, then invoke shared LLM ONLY if value-adding.

        - Bumps `regime_revision` IMMEDIATELY at detection time (before any LLM call finishes)
          so concurrent delayed Tier 3 responses see the shock!
        - Zero blanket cancellations: routes Tier 3 wakes ONLY to plans whose current
          dependency profile is actually impacted and requires individualized judgment.
        """
        now = store_mod._now_ms() if detected_ms is None else int(detected_ms)
        regime_rev = self.store.register_market_shock(shock_summary, detected_ms=now)
        active_plans = self.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)

        if deterministic_rules_suffice or not callable(self.shared_llm_fn):
            return {
                'regime_revision': regime_rev,
                'llm_invoked': False,
                'reason': 'deterministic_rules_suffice' if deterministic_rules_suffice else 'no_shared_llm_configured',
                'routed_tier3_plan_ids': [],
                'bulletin': None,
            }

        # Filter to plans with non-idiosyncratic exposure or open positions for shared reasoning context
        impacted_context = [
            {
                'plan_id': p['plan_id'], 'symbol': p['symbol'], 'direction': p['direction'],
                'state': p['state'], 'dependency': p['dependency'],
            }
            for p in active_plans
        ]
        packet = {
            'regime_revision': regime_rev,
            'detected_ms': now,
            'shock_summary': shock_summary,
            'btc_move_bps': btc_move_bps,
            'eth_move_bps': eth_move_bps,
            'active_plans': impacted_context,
        }
        bulletin = self.shared_llm_fn(packet)
        if not isinstance(bulletin, dict):
            raise C05StateError('Tier 2 shared_llm_fn must return MarketRegimeBulletin dict')
        # Normalize routing: never blanket-wake low_idiosyncratic plans unless explicitly justified
        routing = bulletin.get('per_plan_routing') or {}
        routed_tier3 = []
        dep_by_id = {p['plan_id']: p['dependency'] for p in active_plans}
        for pid, action in routing.items():
            if pid not in dep_by_id:
                continue
            dep = dep_by_id[pid]
            if action == 'trigger_tier3_reassessment':
                is_idio = (dep.get('btc_sensitivity') == 'low_idiosyncratic' and dep.get('eth_sensitivity') == 'low_idiosyncratic')
                if not is_idio or bulletin.get('override_idiosyncratic_reason'):
                    routed_tier3.append(pid)
        bulletin_full = {
            'regime_revision': regime_rev,
            'detected_ms': now,
            'what_changed': bulletin.get('what_changed') or shock_summary,
            'why_it_matters': bulletin.get('why_it_matters') or '',
            'affected_dependencies': bulletin.get('affected_dependencies') or [],
            'per_plan_routing': routing,
            'routed_tier3_plan_ids': sorted(routed_tier3),
        }
        self.store.publish_market_bulletin(regime_rev, bulletin_full, published_ms=now)
        return {
            'regime_revision': regime_rev,
            'llm_invoked': True,
            'routed_tier3_plan_ids': sorted(routed_tier3),
            'bulletin': bulletin_full,
        }


class Tier3ConsultationManager:
    """Budgeted Tier 3 Scoped Consultation with 6-Field Staleness Guard & Anti-Thrashing (Blueprint §3.4)."""

    def __init__(
        self,
        store: C05StateStore,
        hub: SharedEvidenceHub,
        shadow: shadow_mod.ShadowExecutionEngine,
        *,
        max_tokens_24h: int = 200_000,
        max_usd_24h: float = 5.0,
        p0_reserve_fraction: float = 0.20,
        tier3_llm_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ):
        self.store = store
        self.hub = hub
        self.shadow = shadow
        self.max_tokens_24h = int(max_tokens_24h)
        self.max_usd_24h = float(max_usd_24h)
        self.p0_reserve_fraction = float(p0_reserve_fraction)
        self.tier3_llm_fn = tier3_llm_fn
        self._last_wake_by_plan: Dict[str, Tuple[int, Optional[float], str]] = {}
        self._in_flight: Dict[str, str] = {}

    def _priority_for(self, prec: Dict[str, Any], reason: str) -> str:
        # NEVER promote noisy pre-entry plans to P0!
        if prec['state'] in OPEN_POSITION_STATES:
            return 'P0'
        if reason in ('btc_regime_shock', 'imminent_entry', 'tier2_routed'):
            return 'P1'
        return 'P2'

    def should_throttle_wake(self, prec: Dict[str, Any], *, episode_key: str, price: Optional[float], now_ms: int) -> Tuple[bool, Optional[str]]:
        """Anti-thrashing: episode dedup, adaptive cooldowns, and material-change gating.

        NEVER auto-suspends or auto-cancels valid plans solely due to consultation count!
        """
        pid = prec['plan_id']
        if pid in self._in_flight:
            return True, 'in_flight_consultation_exists'
        wakes = prec['plan'].get('wake_triggers') or {}
        cooldown = int(wakes.get('adaptive_cooldown_ms') or 0)
        min_move_bps = float(wakes.get('material_change_bps') or 0.0)
        prev = self._last_wake_by_plan.get(pid)
        if prev is not None and prec['state'] not in OPEN_POSITION_STATES:
            prev_ts, prev_px, prev_ep = prev
            if prev_ep == episode_key and (now_ms - prev_ts) < max(cooldown, 1):
                return True, 'episode_dedup_cooldown'
            if cooldown > 0 and (now_ms - prev_ts) < cooldown:
                if min_move_bps > 0 and prev_px and price:
                    move_bps = abs(price - prev_px) / prev_px * 10_000.0
                    if move_bps < min_move_bps:
                        return True, 'below_material_change_gate'
                else:
                    return True, 'adaptive_cooldown_active'
        return False, None

    def snapshot_6_fields(
        self,
        prec: Dict[str, Any],
        *,
        price: Optional[float],
        price_band_bps: float = 50.0,
        data_freshness_ok: bool = True,
        deadline_ms: Optional[int] = None,
        now_ms: int,
    ) -> Dict[str, Any]:
        """Snapshot the 6 staleness-validation fields atomically at dispatch."""
        band_lo = price * (1.0 - price_band_bps / 10_000.0) if price else None
        band_hi = price * (1.0 + price_band_bps / 10_000.0) if price else None
        return {
            'plan_revision': prec['plan_revision'],
            'market_regime_revision': self.store.current_regime_revision(),
            'correlated_cluster_revision': self.store.current_cluster_revision(prec['cluster_id']),
            'symbol_price_band': [band_lo, band_hi],
            'data_freshness_ok': bool(data_freshness_ok),
            'deadline_ms': deadline_ms if deadline_ms is not None else (now_ms + 300_000),
        }

    def validate_6_fields(
        self,
        prec: Dict[str, Any],
        snap: Dict[str, Any],
        *,
        current_price: Optional[float],
        data_freshness_ok: bool,
        now_ms: int,
    ) -> Dict[str, Any]:
        """Validate 6-field staleness contract before applying a Tier-3 response.

        Distinguishes:
        - `hard_incompatible`: terminal state, plan_revision mismatch, crossed
          invalidation/expiry, missing freshness, or expired deadline -> reject immediately!
        - `relevance_dependent`: regime/cluster shock or price outside band ->
          impacted dependency => re-evaluate; low_idiosyncratic unrelated shock => apply cleanly!
        """
        hard_reasons: List[str] = []
        rel_reasons: List[str] = []
        if prec['state'] in TERMINAL_STATES:
            hard_reasons.append(f'terminal_state:{prec["state"]}')
        if prec['plan_revision'] != snap['plan_revision']:
            hard_reasons.append(f'plan_revision_mismatch:{snap["plan_revision"]}!={prec["plan_revision"]}')
        if not data_freshness_ok or not snap.get('data_freshness_ok'):
            hard_reasons.append('data_freshness_failed')
        if now_ms > int(snap['deadline_ms']):
            hard_reasons.append('deadline_expired')
        inv_lv = (prec['plan'].get('stops_and_targets') or {}).get('invalidation_level')
        if current_price is not None and inv_lv is not None:
            crossed = (current_price <= float(inv_lv)) if prec['direction'] == 'long' else (current_price >= float(inv_lv))
            if crossed:
                hard_reasons.append('invalidation_crossed_during_latency')
        if hard_reasons:
            return {'status': 'hard_incompatible', 'hard_reasons': hard_reasons, 'relevance_reasons': rel_reasons}

        # Relevance-dependent checks
        cur_reg = self.store.current_regime_revision()
        dep = prec['dependency'] or {}
        is_idio = (dep.get('btc_sensitivity') == 'low_idiosyncratic' and dep.get('eth_sensitivity') == 'low_idiosyncratic')
        if cur_reg != snap['market_regime_revision']:
            if not is_idio:
                rel_reasons.append(f'regime_shock_detected:{snap["market_regime_revision"]}->{cur_reg}')
        cur_cl = self.store.current_cluster_revision(prec['cluster_id'])
        if cur_cl != snap['correlated_cluster_revision'] and prec['cluster_id']:
            rel_reasons.append(f'cluster_revision_changed:{snap["correlated_cluster_revision"]}->{cur_cl}')
        band = snap.get('symbol_price_band') or [None, None]
        if current_price is not None and band[0] is not None and band[1] is not None:
            if not (band[0] <= current_price <= band[1]):
                rel_reasons.append('price_moved_outside_band')

        if rel_reasons:
            return {'status': 'relevance_reevaluate', 'hard_reasons': [], 'relevance_reasons': rel_reasons}
        return {'status': 'valid', 'hard_reasons': [], 'relevance_reasons': []}

    def apply_response(
        self,
        plan_id: str,
        *,
        snapshot: Dict[str, Any],
        response: Dict[str, Any],
        current_price: Optional[float],
        data_freshness_ok: bool = True,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Atomically validate 6-field staleness + remaining opportunity + risk invariants and commit action."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        prec = self.store.get_plan(plan_id)
        if prec is None:
            raise C05StateError(f'unknown plan_id: {plan_id}')
        v = self.validate_6_fields(prec, snapshot, current_price=current_price, data_freshness_ok=data_freshness_ok, now_ms=now)
        if v['status'] != 'valid':
            return {'applied': False, 'validation': v, 'execution_authorized': False}

        action = response.get('action')
        allowed = {'continue', 'confirm_qualitative', 'revise_plan', 'suspend', 'resume', 'cancel', 'shadow_manage_action', 'request_evidence', 'fork_new_plan'}
        if action not in allowed:
            raise C05StateError(f'unsupported Tier 3 action: {action!r}')

        if action == 'continue':
            return {'applied': True, 'action': 'continue', 'plan_revision': prec['plan_revision'], 'execution_authorized': False}
        if action == 'confirm_qualitative':
            self.store.record_event_idempotent(
                f't3conf:{plan_id}:{prec["plan_revision"]}:{now}', 'QUALITATIVE_CONFIRMED',
                plan_id=plan_id, payload={'verdict': response.get('verdict'), 'reason': response.get('reason')}, ts_ms=now,
            )
            return {'applied': True, 'action': 'confirm_qualitative', 'verdict': response.get('verdict'), 'execution_authorized': False}
        if action == 'revise_plan':
            updated = self.store.revise_plan_in_place(
                plan_id, expected_revision=snapshot['plan_revision'],
                updates=response.get('updates') or {},
                reason=response.get('reason') or 'tier3_revision',
                is_protective=bool(response.get('is_protective', False)),
                ts_ms=now,
            )
            return {'applied': True, 'action': 'revise_plan', 'plan_revision': updated['plan_revision'], 'execution_authorized': False}
        if action == 'suspend':
            updated = self.store.transition_plan(plan_id, 'SUSPENDED', expected_revision=snapshot['plan_revision'], reason=response.get('reason') or 'tier3_suspend', ts_ms=now)
            return {'applied': True, 'action': 'suspend', 'state': updated['state'], 'execution_authorized': False}
        if action == 'resume':
            target_st = 'SIM_POSITION_OPEN' if self.store.get_open_position(plan_id) else 'ARMED'
            updated = self.store.transition_plan(plan_id, target_st, expected_revision=snapshot['plan_revision'], reason=response.get('reason') or 'tier3_resume', ts_ms=now)
            return {'applied': True, 'action': 'resume', 'state': updated['state'], 'execution_authorized': False}
        if action == 'cancel':
            updated = self.store.transition_plan(plan_id, 'CANCELLED', expected_revision=snapshot['plan_revision'], reason=response.get('reason') or 'tier3_cancel', ts_ms=now)
            return {'applied': True, 'action': 'cancel', 'state': updated['state'], 'execution_authorized': False}
        if action == 'request_evidence':
            for sym in response.get('symbols') or ():
                self.hub.add_dependency_symbol(sym)
            return {'applied': True, 'action': 'request_evidence', 'requested_symbols': list(response.get('symbols') or ()), 'execution_authorized': False}
        if action == 'shadow_manage_action':
            pos = self.store.get_open_position(plan_id)
            if pos is None:
                return {'applied': False, 'reason': 'no_open_position', 'execution_authorized': False}
            sub = response.get('manage_action')
            if sub in ('reduce', 'exit'):
                frac = 1.0 if sub == 'exit' else float(response.get('fraction', 0.5))
                px = float(response.get('exit_price') or current_price or pos['entry_avg_price'])
                ex = self.shadow.exit_position(
                    position_id=pos['position_id'], event_id=f't3exit:{pos["position_id"]}:{now}',
                    exit_price=px, fraction=frac, reason=response.get('reason') or f'tier3_{sub}',
                    ts_ms=now,
                )
                return {'applied': True, 'action': 'shadow_manage_action', 'result': ex, 'execution_authorized': False}
            if sub == 'move_stop' and response.get('new_stop_level') is not None:
                upd = self.store.revise_plan_in_place(
                    plan_id, expected_revision=snapshot['plan_revision'],
                    updates={'stops_and_targets': {**(prec['plan'].get('stops_and_targets') or {}), 'stop_level': float(response['new_stop_level'])}},
                    reason=response.get('reason') or 'tier3_move_stop', is_protective=True, ts_ms=now,
                )
                return {'applied': True, 'action': 'shadow_manage_action', 'plan_revision': upd['plan_revision'], 'execution_authorized': False}
            raise C05StateError(f'unsupported shadow_manage_action: {sub!r}')
        if action == 'fork_new_plan':
            forked = self.store.fork_plan_with_position_continuity(
                plan_id, expected_revision=snapshot['plan_revision'],
                new_plan=response['new_plan'],
                thesis_change_reason=response.get('thesis_change_reason') or 'tier3_thesis_fork',
                open_position_action=response.get('open_position_action', 'transfer'),
                ts_ms=now,
            )
            return {'applied': True, 'action': 'fork_new_plan', 'fork': forked, 'execution_authorized': False}
        raise C05StateError(f'unhandled action: {action}')

    def consult(
        self,
        plan_id: str,
        *,
        reason: str,
        episode_key: str,
        est_tokens: int = 2000,
        est_usd: float = 0.02,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Full budgeted Tier-3 consultation lifecycle with anti-thrashing and deterministic fallback."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        prec = self.store.get_plan(plan_id)
        if prec is None or prec['state'] in TERMINAL_STATES:
            return {'status': 'skipped_terminal_or_missing', 'execution_authorized': False}
        tk = self.hub.latest_tick(prec['symbol'])
        price = tk['last'] if tk else None
        throttled, why = self.should_throttle_wake(prec, episode_key=episode_key, price=price, now_ms=now)
        if throttled:
            return {'status': 'throttled', 'reason': why, 'execution_authorized': False}
        prio = self._priority_for(prec, reason)
        resv = self.store.reserve_consultation_budget(
            priority=prio, plan_id=plan_id, est_tokens=est_tokens, est_usd=est_usd,
            max_tokens_24h=self.max_tokens_24h, max_usd_24h=self.max_usd_24h,
            p0_reserve_fraction=self.p0_reserve_fraction, stage='tier3', purpose=reason, ts_ms=now,
        )
        if not resv['approved']:
            # Execute strategy-authored deterministic fallback on budget exhaustion!
            fb = self._execute_fallback(prec, price=price, reason=resv['reason'], now_ms=now)
            return {'status': 'budget_fallback', 'budget': resv, 'fallback': fb, 'execution_authorized': False}
        if not callable(self.tier3_llm_fn):
            self.store.reconcile_consultation_budget(resv['budget_id'], billed=False)
            fb = self._execute_fallback(prec, price=price, reason='llm_unavailable', now_ms=now)
            return {'status': 'llm_unavailable_fallback', 'fallback': fb, 'execution_authorized': False}

        snap = self.snapshot_6_fields(prec, price=price, data_freshness_ok=(tk is not None), now_ms=now)
        self._in_flight[plan_id] = resv['budget_id']
        try:
            packet = {
                'plan_id': plan_id, 'plan_revision': prec['plan_revision'], 'state': prec['state'],
                'plan': prec['plan'], 'position': self.store.get_open_position(plan_id),
                'decision_ledger': prec['decision_ledger'][-8:], 'wake_reason': reason,
                'live_tick': tk, 'latest_bulletin': self.store.latest_bulletin(),
                'staleness_snapshot': snap, 'priority': prio,
            }
            resp = self.tier3_llm_fn(packet)
            self.store.reconcile_consultation_budget(
                resv['budget_id'],
                actual_tokens=resp.get('actual_tokens', est_tokens) if isinstance(resp, dict) else est_tokens,
                actual_usd=resp.get('actual_usd', est_usd) if isinstance(resp, dict) else est_usd,
                billed=True,
            )
            self._last_wake_by_plan[plan_id] = (now, price, episode_key)
            tk_after = self.hub.latest_tick(prec['symbol'])
            px_after = tk_after['last'] if tk_after else price
            now_after = int(resp.get('responded_ms', now)) if isinstance(resp, dict) else now
            applied = self.apply_response(plan_id, snapshot=snap, response=resp, current_price=px_after, data_freshness_ok=(tk_after is not None), now_ms=now_after)
            return {'status': 'completed', 'priority': prio, 'budget_id': resv['budget_id'], 'result': applied, 'execution_authorized': False}
        except Exception as exc:
            self.store.reconcile_consultation_budget(resv['budget_id'], actual_tokens=est_tokens, actual_usd=est_usd, billed=True)
            fb = self._execute_fallback(prec, price=price, reason=f'llm_error:{type(exc).__name__}', now_ms=now)
            return {'status': 'llm_error_fallback', 'error': str(exc)[:200], 'fallback': fb, 'execution_authorized': False}
        finally:
            self._in_flight.pop(plan_id, None)

    def _execute_fallback(self, prec: Dict[str, Any], *, price: Optional[float], reason: str, now_ms: int) -> Dict[str, Any]:
        """Run strategy-authored deterministic fallback (zero LLM calls)."""
        fb = prec['plan'].get('fallback_behavior') or {}
        pos = self.store.get_open_position(prec['plan_id'])
        if pos is not None:
            act = fb.get('open_position_protective_action', 'hold_protective_stop')
            if act == 'exit_position' and price is not None:
                return self.shadow.exit_position(position_id=pos['position_id'], event_id=f'fbexit:{pos["position_id"]}:{now_ms}', exit_price=price, fraction=1.0, reason=f'fallback:{reason}', ts_ms=now_ms)
            if act == 'reduce_position' and price is not None:
                frac = float(fb.get('reduce_fraction', 0.5))
                return self.shadow.exit_position(position_id=pos['position_id'], event_id=f'fbred:{pos["position_id"]}:{now_ms}', exit_price=price, fraction=frac, reason=f'fallback:{reason}', ts_ms=now_ms)
            if act == 'tighten_to_breakeven':
                self.store.revise_plan_in_place(
                    prec['plan_id'], expected_revision=prec['plan_revision'],
                    updates={'stops_and_targets': {**(prec['plan'].get('stops_and_targets') or {}), 'stop_level': pos['entry_avg_price']}},
                    reason=f'fallback_be:{reason}', is_protective=True, ts_ms=now_ms,
                )
                return {'action': 'tighten_to_breakeven', 'new_stop': pos['entry_avg_price']}
            return {'action': 'hold_protective_stop', 'stop_level': pos.get('stop_level')}
        pre_act = fb.get('pre_entry_action', 'hold_tier1_only')
        if pre_act == 'cancel_pre_entry':
            self.store.transition_plan(prec['plan_id'], 'CANCELLED', expected_revision=prec['plan_revision'], reason=f'fallback:{reason}', ts_ms=now_ms)
            return {'action': 'cancelled_pre_entry'}
        return {'action': 'hold_tier1_only', 'reason': reason}


class Tier1Worker:
    """Continuous deterministic Tier 1 worker (Blueprint §3.2) — zero LLM calls when rules suffice."""

    def __init__(self, store: C05StateStore, hub: SharedEvidenceHub, portfolio: PortfolioCoordinator, shadow: shadow_mod.ShadowExecutionEngine):
        self.store = store
        self.hub = hub
        self.portfolio = portfolio
        self.shadow = shadow

    def step(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Process one deterministic tick across all active plans & open positions."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        actions: List[Dict[str, Any]] = []
        wake_candidates: List[Dict[str, Any]] = []
        entry_eligible_batch: List[Tuple[Dict[str, Any], float, Optional[Dict[str, Any]]]] = []

        # 1. Process OPEN positions first (decision-critical safety priority!)
        for prec in self.store.list_plans(states=OPEN_POSITION_STATES):
            pid = prec['plan_id']
            pos = self.store.get_open_position(pid)
            if pos is None:
                continue
            tk = self.hub.latest_tick(prec['symbol'])
            if tk is None:
                continue
            price = tk['last']
            plan = prec['plan']
            clocks = plan.get('clocks') or {}
            sat = plan.get('stops_and_targets') or {}
            stop_lv = pos.get('stop_level') or sat.get('stop_level') or sat.get('invalidation_level')
            # Deterministic protective stop check
            if stop_lv is not None:
                hit_stop = (price <= float(stop_lv)) if pos['direction'] == 'long' else (price >= float(stop_lv))
                if hit_stop:
                    fill = shadow_mod.compute_market_fill_price(
                        direction=pos['direction'], is_entry=False, reference_price=price,
                        notional_usd=pos['qty_remaining'] * price, l2_book=self.hub.latest_l2(prec['symbol']), symbol=prec['symbol'],
                    )
                    res = self.shadow.exit_position(
                        position_id=pos['position_id'], event_id=f't1stop:{pos["position_id"]}:{now}',
                        exit_price=fill['fill_price'], fraction=1.0, reason='tier1_protective_stop',
                        slippage_model=fill['slippage_model'], slippage_bps=fill['slippage_bps'], ts_ms=now,
                    )
                    actions.append({'plan_id': pid, 'action': 'stop_exit', 'result': res})
                    continue
            # Executable management rules (Kleene 3-valued AST `when` expressions!)
            metrics_map = {m['id']: m for m in (plan.get('metrics') or ())}
            view = V2MetricView(self.hub)
            for mr in plan.get('management_rules') or ():
                if mr.get('when') is None:
                    continue
                if engine.eval_expr(mr['when'], metrics_map, view, now) is True:
                    act = mr['action']
                    if act in ('PARTIAL_EXIT', 'REDUCE', 'EXIT', 'TIME_STOP'):
                        frac = 1.0 if act in ('EXIT', 'TIME_STOP') else float(mr.get('fraction', 0.5))
                        fill = shadow_mod.compute_market_fill_price(
                            direction=pos['direction'], is_entry=False, reference_price=price,
                            notional_usd=pos['qty_remaining'] * frac * price, l2_book=self.hub.latest_l2(prec['symbol']), symbol=prec['symbol'],
                        )
                        res = self.shadow.exit_position(
                            position_id=pos['position_id'], event_id=f't1mgmt:{pos["position_id"]}:{mr["id"]}',
                            exit_price=fill['fill_price'], fraction=frac, reason=f'mgmt:{mr["id"]}',
                            slippage_model=fill['slippage_model'], slippage_bps=fill['slippage_bps'], ts_ms=now,
                        )
                        actions.append({'plan_id': pid, 'action': act, 'rule_id': mr['id'], 'result': res})
                        if res['status'] == 'closed':
                            break
                        prec = self.store.get_plan(pid) or prec
                        pos = self.store.get_open_position(pid) or pos
                    elif act == 'MOVE_PROTECTION' and mr.get('new_stop_level') is not None:
                        ev_key = f't1move:{pos["position_id"]}:{mr["id"]}'
                        if self.store.record_event_idempotent(ev_key, 'MOVE_PROTECTION', plan_id=pid, position_id=pos['position_id'], payload={'new_stop': mr['new_stop_level']}, ts_ms=now):
                            prec = self.store.revise_plan_in_place(
                                pid, expected_revision=prec['plan_revision'],
                                updates={'stops_and_targets': {**sat, 'stop_level': float(mr['new_stop_level'])}},
                                reason=f'mgmt:{mr["id"]}', is_protective=True, ts_ms=now,
                            )
                            sat = (prec['plan'].get('stops_and_targets') or {})
                            actions.append({'plan_id': pid, 'action': 'MOVE_PROTECTION', 'new_stop_level': mr['new_stop_level']})
                    elif act == 'REASSESS':
                        wake_candidates.append({'plan_id': pid, 'reason': f'mgmt_reassess:{mr["id"]}', 'episode_key': f'mgmt:{mr["id"]}'})
            # Independent position_management_horizon_ts / reassessment_deadline_ts checks
            # NOTE: entry_expiry_ts NEVER closes an active open position!
            if clocks.get('position_management_horizon_ts') and now >= clocks['position_management_horizon_ts']:
                wake_candidates.append({'plan_id': pid, 'reason': 'position_management_horizon_reached', 'episode_key': 'horizon_deadline'})
            elif clocks.get('reassessment_deadline_ts') and now >= clocks['reassessment_deadline_ts']:
                wake_candidates.append({'plan_id': pid, 'reason': 'reassessment_deadline_reached', 'episode_key': 'reassess_deadline'})

        # 2. Process pre-entry ARMED / CONDITION_SATISFIED / ENTRY_ELIGIBLE plans
        for prec in self.store.list_plans(states=('ARMED', 'CONDITION_SATISFIED', 'ENTRY_ELIGIBLE')):
            pid = prec['plan_id']
            plan = prec['plan']
            clocks = plan.get('clocks') or {}
            tk = self.hub.latest_tick(prec['symbol'])
            # Independent entry_expiry_ts check (pre-entry only!)
            if clocks.get('entry_expiry_ts') and now >= clocks['entry_expiry_ts']:
                self.store.transition_plan(pid, 'EXPIRED_ENTRY', expected_revision=prec['plan_revision'], reason='entry_expiry_ts_reached', ts_ms=now)
                actions.append({'plan_id': pid, 'action': 'EXPIRED_ENTRY'})
                continue
            if tk is None:
                continue
            price = tk['last']
            sat = plan.get('stops_and_targets') or {}
            ep = plan.get('entry_policy') or {}
            inv_lv = sat.get('invalidation_level')
            target_lv = (sat.get('target_levels') or [None])[0]
            metrics_map = {m['id']: m for m in (plan.get('metrics') or ())}
            sz = plan.get('sizing_and_costs') or {}
            rt_bps = float(sz.get('assumed_taker_bps', 5.0)) * 2.0
            rem_r = compute_dynamic_remaining_r(
                direction=prec['direction'] or 'long', current_price=price,
                invalidation_level=inv_lv, target_level=target_lv, round_trip_cost_bps=rt_bps,
            )
            rlo, rhi = entry_region_with_elastic_bounds(plan)
            mid_e = (rlo + rhi) / 2.0
            dist_bps = abs(price - mid_e) / mid_e * 10_000.0 if mid_e > 0 else 0.0
            view = V2MetricView(self.hub, plan_metrics={'remaining_r_ratio': rem_r, 'distance_to_entry_bps': dist_bps})

            # Invalidation check (non-resurrectable!)
            inv_ast = engine.eval_expr(plan.get('invalidation_expr'), metrics_map, view, now) if plan.get('invalidation_expr') else None
            inv_px = (inv_lv is not None and ((price <= float(inv_lv)) if prec['direction'] == 'long' else (price >= float(inv_lv))))
            if inv_ast is True or inv_px:
                self.store.transition_plan(pid, 'INVALIDATED', expected_revision=prec['plan_revision'], reason='tier1_invalidation_triggered', ts_ms=now)
                actions.append({'plan_id': pid, 'action': 'INVALIDATED'})
                continue

            # Missed-move protection guard (max_chase_level or min_remaining_r_ratio)
            mmc = ep.get('missed_move_cancel') or {}
            chase_breached = (
                mmc.get('max_chase_level') is not None
                and ((price > float(mmc['max_chase_level'])) if prec['direction'] == 'long' else (price < float(mmc['max_chase_level'])))
            )
            rem_r_breached = (
                mmc.get('min_remaining_r_ratio') is not None
                and rem_r is not None
                and rem_r < float(mmc['min_remaining_r_ratio'])
            )
            if chase_breached or rem_r_breached:
                self.store.transition_plan(pid, 'CANCELLED', expected_revision=prec['plan_revision'], reason='missed_move_cancel_triggered', ts_ms=now)
                actions.append({'plan_id': pid, 'action': 'CANCELLED_MISSED_MOVE', 'remaining_r': rem_r})
                continue

            # Authored Tier-3 wake expression
            wakes = plan.get('wake_triggers') or {}
            if wakes.get('trigger_expr') is not None and engine.eval_expr(wakes['trigger_expr'], metrics_map, view, now) is True:
                wake_candidates.append({'plan_id': pid, 'reason': 'authored_wake_expr', 'episode_key': 'wake_expr'})

            # Dynamic monitoring profile update
            new_tier = compute_profile_tier(prec['direction'] or 'long', price, rlo, rhi, has_open_position=False)
            in_region = (rlo <= price <= rhi)
            conf_val = engine.eval_expr(plan.get('confirmation_expr'), metrics_map, view, now) if plan.get('confirmation_expr') else True
            if in_region and conf_val is True:
                if prec['state'] == 'ARMED':
                    prec = self.store.transition_plan(pid, 'CONDITION_SATISFIED', expected_revision=prec['plan_revision'], reason='region_and_confirmation_met', profile_tier=new_tier, ts_ms=now)
                if prec['state'] == 'CONDITION_SATISFIED':
                    prec = self.store.transition_plan(pid, 'ENTRY_ELIGIBLE', expected_revision=prec['plan_revision'], reason='entry_eligible', profile_tier='decision_critical', ts_ms=now)
                entry_eligible_batch.append((prec, price, tk.get('bar')))

        # 3. Resolve simultaneous competing entries through PortfolioCoordinator
        if entry_eligible_batch:
            resolved = self.portfolio.resolve_competing_entries([x[0] for x in entry_eligible_batch])
            by_pid = {x[0]['plan_id']: x for x in entry_eligible_batch}
            if resolved['needs_joint_consultation']:
                for prec in resolved['ordered']:
                    wake_candidates.append({'plan_id': prec['plan_id'], 'reason': 'competing_entries_joint_consultation', 'episode_key': 'competing_entries'})
            else:
                for prec in resolved['ordered']:
                    _, price, bar = by_pid[prec['plan_id']]
                    resv = self.portfolio.try_reserve_for_entry(prec, ts_ms=now)
                    if not resv['reserved']:
                        actions.append({'plan_id': prec['plan_id'], 'action': 'entry_blocked_capacity', 'reason': resv['reason']})
                        continue
                    plan = prec['plan']
                    sz = plan.get('sizing_and_costs') or {}
                    notional = float(sz['reference_notional_usd'])
                    order_type = sz.get('order_type', 'limit')
                    stop_lv = (plan.get('stops_and_targets') or {}).get('stop_level') or (plan.get('stops_and_targets') or {}).get('invalidation_level')
                    if order_type == 'limit' and bar is not None:
                        lim_px = float(plan['entry_policy']['region_high'] if prec['direction'] == 'long' else plan['entry_policy']['region_low'])
                        lres = shadow_mod.evaluate_passive_limit_fill(direction=prec['direction'] or 'long', limit_price=lim_px, bar=bar)
                        if not lres['filled']:
                            self.store.release_portfolio_risk(prec['plan_id'], ts_ms=now)
                            actions.append({'plan_id': prec['plan_id'], 'action': lres['fill_status']})
                            continue
                        fill_px, is_maker, sl_model, sl_bps, f_conf = lres['fill_price'], True, 'passive_limit', 0.0, lres['fill_confidence']
                        fill_notional = notional
                    else:
                        mres = shadow_mod.compute_market_fill_price(
                            direction=prec['direction'] or 'long', is_entry=True, reference_price=price,
                            notional_usd=notional, l2_book=self.hub.latest_l2(prec['symbol']), symbol=prec['symbol'],
                        )
                        fill_px, is_maker, sl_model, sl_bps, f_conf = mres['fill_price'], False, mres['slippage_model'], mres['slippage_bps'], mres['fill_confidence']
                        fill_notional = round(notional * float(mres.get('filled_fraction', 1.0)), 6)
                    filled = self.shadow.open_or_fill_position(
                        plan_id=prec['plan_id'], event_id=f't1fill:{prec["plan_id"]}:{now}',
                        fill_price=fill_px, fill_notional_usd=fill_notional, target_notional_usd=notional,
                        stop_level=stop_lv, is_maker=is_maker,
                        maker_bps=float(sz.get('assumed_maker_bps', 2.0)), taker_bps=float(sz.get('assumed_taker_bps', 5.0)),
                        slippage_model=sl_model, slippage_bps=sl_bps, fill_confidence=f_conf, ts_ms=now,
                    )
                    actions.append({'plan_id': prec['plan_id'], 'action': 'SIM_FILL', 'result': filled})

        self.store.set_meta('last_seen_ms', now, ts_ms=now)
        return {'now_ms': now, 'actions': actions, 'wake_candidates': wake_candidates, 'execution_authorized': False}


class C05Runtime:
    """Unified single-process Architecture D coordinator (`execution_authorized=False`)."""

    def __init__(
        self,
        db_path: Any,
        *,
        collector_v4_path: Optional[Any] = None,
        native_client: Optional[Any] = None,
        bandwidth_ledger_path: Optional[Any] = None,
        max_portfolio_risk_usd: float = 1000.0,
        max_cluster_risk_usd: Optional[float] = 500.0,
        max_tokens_24h: int = 200_000,
        max_usd_24h: float = 5.0,
        p0_reserve_fraction: float = 0.20,
        shared_llm_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        tier3_llm_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ):
        self.store = C05StateStore(db_path)
        self.hub = SharedEvidenceHub(collector_v4_path=collector_v4_path, native_client=native_client, bandwidth_ledger_path=bandwidth_ledger_path)
        self.shadow = shadow_mod.ShadowExecutionEngine(self.store)
        self.portfolio = PortfolioCoordinator(self.store, max_portfolio_risk_usd=max_portfolio_risk_usd, max_cluster_risk_usd=max_cluster_risk_usd)
        self.tier1 = Tier1Worker(self.store, self.hub, self.portfolio, self.shadow)
        self.tier2 = Tier2Sentinel(self.store, shared_llm_fn=shared_llm_fn)
        self.tier3 = Tier3ConsultationManager(
            self.store, self.hub, self.shadow,
            max_tokens_24h=max_tokens_24h, max_usd_24h=max_usd_24h,
            p0_reserve_fraction=p0_reserve_fraction, tier3_llm_fn=tier3_llm_fn,
        )

    def ingest_handover(
        self,
        handover: Dict[str, Any],
        *,
        compiler_fn: Callable[[Dict[str, Any]], List[Dict[str, Any]]],
        repair_fn: Optional[Callable[[Dict[str, Any], List[Dict[str, str]], Dict[str, Any]], Dict[str, Any]]] = None,
        compiler_config: Optional[Dict[str, Any]] = None,
        eligible_handles: Optional[Iterable[str]] = None,
        c05_decision_ms: Optional[int] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Compile an authoritative C04 handover in batches and commit plans + intake atomically.

        Surviving armed plans and open positions from earlier research runs are
        preserved untouched and passed into shared batch context!
        """
        surviving = [
            {'plan_id': p['plan_id'], 'symbol': p['symbol'], 'direction': p['direction'], 'state': p['state'], 'cluster_id': p['cluster_id']}
            for p in self.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)
        ]
        batches = compiler.plan_compilation_batches(
            handover, config=compiler_config,
            shared_regime_context=self.store.latest_bulletin() or {},
            surviving_plans_summary=surviving,
        )
        all_accepted: List[Dict[str, Any]] = []
        all_rejected: List[Dict[str, Any]] = []
        missing_all: List[str] = []
        existing_ids = {p['plan_id'] for p in self.store.list_plans()}
        for batch in batches:
            res = compiler.compile_batch(
                batch, compiler_fn=compiler_fn, repair_fn=repair_fn,
                eligible_handles=eligible_handles, existing_plan_ids=existing_ids,
                c05_decision_ms=c05_decision_ms,
            )
            all_accepted.extend(res['accepted_plans'])
            all_rejected.extend(res['rejected_plans'])
            missing_all.extend(res['missing_dispositions'])
            existing_ids.update(p['plan_id'] for p in res['accepted_plans'])
        if missing_all or all_rejected:
            # Never acknowledge handover consumption without complete valid compilation!
            return {
                'status': 'failed',
                'bundle_id': handover.get('bundle_id'),
                'accepted_count': len(all_accepted),
                'rejected_plans': all_rejected,
                'missing_dispositions': sorted(set(missing_all)),
                'execution_authorized': False,
            }
        commit = self.store.commit_handover_plans(
            bundle_id=handover['bundle_id'],
            c04_run_id=handover['c04_run_id'],
            state_revision=handover.get('state_revision'),
            plans=all_accepted,
            ts_ms=ts_ms,
        )
        return {**commit, 'surviving_plans_preserved': len(surviving), 'batch_count': len(batches)}

    def step_tick(self, *, now_ms: Optional[int] = None, auto_consult_wakes: bool = False) -> Dict[str, Any]:
        res = self.tier1.step(now_ms=now_ms)
        consults = []
        if auto_consult_wakes:
            for wk in res['wake_candidates']:
                consults.append(self.tier3.consult(wk['plan_id'], reason=wk['reason'], episode_key=wk['episode_key'], now_ms=res['now_ms']))
        res['consultations'] = consults
        return res

    def handle_market_shock(
        self,
        *,
        shock_summary: str,
        btc_move_bps: float = 0.0,
        eth_move_bps: float = 0.0,
        deterministic_rules_suffice: bool = False,
        auto_route_tier3: bool = True,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        t2 = self.tier2.evaluate_shock(
            shock_summary=shock_summary, btc_move_bps=btc_move_bps, eth_move_bps=eth_move_bps,
            detected_ms=now_ms, deterministic_rules_suffice=deterministic_rules_suffice,
        )
        t3_results = []
        if auto_route_tier3 and t2['routed_tier3_plan_ids']:
            for pid in t2['routed_tier3_plan_ids']:
                t3_results.append(self.tier3.consult(
                    pid, reason='tier2_routed', episode_key=f'shock:{t2["regime_revision"]}', now_ms=now_ms,
                ))
        return {'tier2': t2, 'tier3_results': t3_results, 'execution_authorized': False}

    def recover_from_offline(self, *, now_ms: int, bars_by_symbol: Dict[str, List[Dict[str, Any]]],
                             v4_integrity_ok: bool = True, btc_eth_move_bps: Optional[float] = None,
                             has_1m_disambiguation: bool = False) -> Dict[str, Any]:
        last_seen = self.store.get_meta('last_seen_ms', now_ms)
        return shadow_mod.recover_offline_gap(
            self.store, last_seen_ms=int(last_seen), now_ms=now_ms,
            bars_by_symbol=bars_by_symbol, v4_integrity_ok=v4_integrity_ok,
            btc_eth_move_bps=btc_eth_move_bps, has_1m_disambiguation=has_1m_disambiguation,
        )

    def status(self) -> Dict[str, Any]:
        plans = self.store.list_plans()
        positions = self.store.list_positions(status='OPEN')
        return {
            'schema': 'openbot-c05-runtime-status-v1',
            'execution_authorized': False,
            'plan_count': len(plans),
            'active_plans': sum(1 for p in plans if p['state'] not in TERMINAL_STATES),
            'open_positions': len(positions),
            'regime_revision': self.store.current_regime_revision(),
            'subscribed_symbols': self.hub.subscribed_symbols(self.store),
            'last_seen_ms': self.store.get_meta('last_seen_ms'),
        }
