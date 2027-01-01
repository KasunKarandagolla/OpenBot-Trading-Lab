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
import hashlib
import json
import math
import os
import threading
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from c04_conditions import LANE_STEP_MS, entry_sequence_lookback, sequence_stage_lane
import c05_compiler as compiler
import c05_engine as engine
import c05_schema as ws1
import c05_semantics as sem
import c05_shadow as shadow_mod
from comp01_core import BudgetExhausted
import c05_state_store as store_mod
import shared_evidence as se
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
    """Shared short-lived WAL V4 + native/WS observation hub across research & monitoring.

    Preserves explicit observation_end_ms (exchange/window end), available_ms (local
    receipt), delivery_latency_ms, market_age_ms, clock_inconsistent, decision-time
    eligibility, and source_lineage throughout C05 via `shared_evidence.timing()`.
    """

    def __init__(
        self,
        *,
        collector_v4_path: Optional[Any] = None,
        native_client: Optional[Any] = None,
        bandwidth_ledger_path: Optional[Any] = None,
        funding_info_cache_path: Optional[Any] = None,
        market_cache_path: Optional[Any] = None,
        oi_cache_path: Optional[Any] = None,
        oi_cache: Optional[Any] = None,
        run_id: Optional[str] = None,
    ):
        self.collector_v4_path = Path(collector_v4_path).resolve() if collector_v4_path else None
        self.native_client = native_client
        self.bandwidth_ledger_path = Path(bandwidth_ledger_path).resolve() if bandwidth_ledger_path else None
        self.funding_info_cache_path = Path(funding_info_cache_path).resolve() if funding_info_cache_path else (
            (self.bandwidth_ledger_path.parent / 'funding_info_cache.json') if self.bandwidth_ledger_path else None
        )
        self.market_cache_path = Path(market_cache_path).resolve() if market_cache_path else None
        self.oi_cache = oi_cache
        _oi_p = oi_cache_path or os.environ.get('JACKAL_OI_CACHE_DB')
        self.oi_cache_path = Path(_oi_p).resolve() if _oi_p else None
        if self.oi_cache is None and self.oi_cache_path is not None:
            try:
                from oi_cache import OiCache
                self.oi_cache = OiCache(self.oi_cache_path)
            except Exception:
                self.oi_cache = None
        self.run_id = run_id
        self._bw_ledger = se.DailyBandwidthLedger(self.bandwidth_ledger_path) if self.bandwidth_ledger_path else None
        self._lock = threading.RLock()
        self._live_ticks: Dict[str, Dict[str, Any]] = {}
        self._tick_history: Dict[str, List[Dict[str, Any]]] = {}
        self._executed_bars: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._v4_metrics: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._v4_history: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        # RC5 D-04/§15: window-scoped V4 storage keyed by (symbol, canonical_lane, window_ms)
        # so a 1h rolling aggregate can never silently answer a 5m metric request.
        self._v4_window_metrics: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
        self._v4_window_history: Dict[Tuple[str, str, int], List[Dict[str, Any]]] = {}
        self._l2_books: Dict[str, Dict[str, Any]] = {}
        self._funding_state: Dict[str, Dict[str, Any]] = {}
        self._funding_info: Dict[str, float] = {}
        self._funding_inferred: Dict[str, float] = {}
        self._funding_info_fetched_ms: Optional[int] = None
        self._funding_info_last_attempt_ms: Optional[int] = None
        self._funding_info_fail_count: int = 0
        self._funding_info_next_retry_ms: int = 0
        self._oi_snapshots: Dict[str, Dict[str, Any]] = {}
        self._oi_periods: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._bar_max_len: int = 512
        self._extra_symbols: set = set()
        self._v4_outage: bool = False
        self._last_native_bytes_recorded: int = 0
        self._ws_bytes_total: int = 0
        self._open_pos_bt_active: set = set()
        self._armed_bt_active: set = set()
        self._per_transfer_hook_attached: bool = False
        self._hook_bytes_total: int = 0
        self._last_hook_bytes_reported: int = 0
        self._transfer_ctx = threading.local()
        self._attach_native_transfer_hook()
        self._load_funding_info_cache()

    def _attach_native_transfer_hook(self) -> None:
        """Bind per-transfer exact SQLite accounting on C03BoundedClient (WP4.3)."""
        cli = self.native_client
        if cli is None or self._bw_ledger is None or not hasattr(cli, 'on_transfer_recorded'):
            return
        prev_cb = getattr(cli, 'on_transfer_recorded', None)

        def _on_transfer(info: Dict[str, Any]) -> None:
            if callable(prev_cb):
                try:
                    prev_cb(info)
                except Exception:
                    pass
            try:
                rx_b = info.get('bytes_rx')
                tx_b = info.get('bytes_tx')
                if rx_b is None and tx_b is None:
                    return
                tid = str(info.get('transfer_id') or uuid.uuid4().hex)
                path = info.get('path')
                sym = info.get('symbol')
                status = info.get('status')
                ctx_ts = getattr(self._transfer_ctx, 'ts_ms', None)
                self._bw_ledger.record_bytes(
                    'native',
                    rx_b,
                    bytes_tx=tx_b,
                    run_id=self.run_id,
                    ts_ms=ctx_ts,
                    bytes_basis='measured',
                    transport='rest',
                    dedup_key=f'native_tx:{tid}',
                    note=f'c05_rest:{path or "unknown"}',
                    component='c05_rest',
                    symbol=sym,
                    endpoint=path,
                    attempts=1,
                    responses=(1 if status is not None else 0),
                    http_status=(int(status) if type(status) is int else None),
                    request_weight=info.get('request_weight'),
                    error_kind=info.get('error_kind'),
                )
                with self._lock:
                    self._hook_bytes_total += int(rx_b or 0)
            except Exception:
                pass

        try:
            cli.on_transfer_recorded = _on_transfer
            self._per_transfer_hook_attached = True
        except Exception:
            self._per_transfer_hook_attached = False

    @property
    def bandwidth_ledger(self) -> Optional[se.DailyBandwidthLedger]:
        return self._bw_ledger

    def _native_get(self, path: str, params: Optional[Dict[str, Any]] = None, *, tag: str = '', priority: str = 'normal', ts_ms: Optional[int] = None) -> Any:
        """Invoke native_client.get forwarding priority when supported (RC6-V02), compatible with legacy/mock clients."""
        if self.native_client is None:
            raise RuntimeError('native_client_not_configured')
        gate = getattr(self, 'application_budget_gate', None)
        outcome = 'denied_before_client'
        prev_ts = getattr(self._transfer_ctx, 'ts_ms', None)
        try:
            if gate is not None:
                gate(path, priority, now_ms=ts_ms if ts_ms is not None else int(time.time() * 1000))
            if ts_ms is not None:
                self._transfer_ctx.ts_ms = int(ts_ms)
            outcome = 'client_error'
            try:
                response = self.native_client.get(path, params or {}, tag=tag, priority=priority)
            except TypeError:
                response = self.native_client.get(path, params or {}, tag=tag)
            outcome = 'client_returned'
            return response
        except BudgetExhausted:
            outcome = 'budget_denied'
            raise
        finally:
            self._transfer_ctx.ts_ms = prev_ts
            key = (path, (params or {}).get('symbol'), priority, outcome)
            with self._lock:
                counts = self.__dict__.setdefault('_rest_admissions', {})
                counts[key] = counts.get(key, 0) + 1

    def drain_rest_admissions(self) -> List[Dict[str, Any]]:
        """Count client invocations separately from physical transfers."""
        with self._lock:
            counts = self.__dict__.pop('_rest_admissions', {})
        return [dict(endpoint=path, symbol=symbol, priority=priority, outcome=outcome, count=count)
                for (path, symbol, priority, outcome), count in counts.items()]

    def native_budget_status(self) -> Optional[Dict[str, Any]]:
        if self.native_client is None:
            return None
        fn = getattr(self.native_client, 'budget_status', None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                return None
        return None

    def set_v4_outage(self, outage: bool) -> None:
        with self._lock:
            self._v4_outage = bool(outage)

    def add_dependency_symbol(self, symbol: str) -> None:
        """Permit selective acquisition of extra dependency symbols beyond active plans + BTC/ETH."""
        with self._lock:
            self._extra_symbols.add(str(symbol))

    _OI_LANE_MS = {'5m': 300_000, '15m': 900_000, '30m': 1_800_000, '1h': 3_600_000, '4h': 14_400_000, '1d': 86_400_000}

    @classmethod
    def resolve_oi_lookback(cls, metric: Dict[str, Any]) -> Tuple[str, int, int, int]:
        """Unify OI history lane, step_ms, target_window_ms, and required points across discovery & runtime (RC6-V07)."""
        params = (metric or {}).get('params') or {}
        lane = str((metric or {}).get('lane') or params.get('period') or '5m')
        step_ms = int(cls._OI_LANE_MS.get(lane) or ws1.LANES.get(lane, 300_000))
        if params.get('window_ms') is not None:
            target_window_ms = max(step_ms, int(params['window_ms']))
            n_steps = max(1, int(math.ceil(target_window_ms / max(1, step_ms))))
        else:
            n_steps = max(1, int(params.get('length') or 1))
            target_window_ms = n_steps * step_ms
        return (lane, step_ms, target_window_ms, n_steps + 1)

    @staticmethod
    def _collect_consecutive_bars_counts(plan: Dict[str, Any]) -> Dict[str, int]:
        """Collect max `consecutive_bars` count per metric_id across all plan expressions (RC6-V05)."""
        counts: Dict[str, int] = {}

        def _walk(node: Any) -> None:
            if not isinstance(node, dict):
                return
            k = node.get('kind')
            if k == 'consecutive_bars' and isinstance(node.get('metric'), str):
                mid = node['metric']
                cnt = int(node.get('count') or 2)
                counts[mid] = max(counts.get(mid, 0), cnt)
            elif k in ('all', 'any'):
                for ch in node.get('children') or ():
                    _walk(ch)
            elif k == 'not':
                _walk(node.get('child'))

        for fld in ('confirmation_expr', 'invalidation_expr'):
            _walk(plan.get(fld))
        _walk((plan.get('wake_triggers') or {}).get('trigger_expr'))
        for mr in plan.get('management_rules') or ():
            if isinstance(mr, dict):
                _walk(mr.get('when'))
        return counts

    def discover_strategy_dependencies(self, store: C05StateStore, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Discover exact symbol, timeframe, warmup, OI, mark/index, L2, and V4 requirements from active plans (WP4.1).

        Excludes `SUSPENDED` and expired pre-entry plans; applies proximity-gated `@bookTicker`
        hysteresis (`<= 75 bps` enter / `> 100 bps` exit) for open positions (using `@markPrice@1s` +
        `@miniTicker` in mid-range) and 3s `@markPrice` for `MONITOR_ONLY` / far `ARMED` / passive benchmarks.
        """
        eff_now = int(now_ms) if now_ms is not None else None
        with self._lock:
            all_syms = {'BTCUSDT', 'ETHUSDT'} | set(self._extra_symbols)
        passive_1m: set = set()
        book_ticker_syms: set = set()
        mark_price_1s_syms: set = set()
        mark_price_3s_syms: set = set()
        mini_ticker_syms: set = set()
        bar_reqs: Dict[Tuple[str, str], int] = {}
        oi_snap_syms: set = set()
        oi_period_reqs: Dict[Tuple[str, str], int] = {}
        mark_index_syms: set = set()
        l2_syms: set = set()
        l2_marketable_syms: set = set()
        l2_depth_limits: Dict[str, int] = {}
        l2_required_notionals: Dict[str, float] = {}
        l2_plans = {}
        v4_reqs: Dict[str, set] = {}
        v4_win_reqs: Dict[str, set] = {}
        monitor_only_syms: set = set()

        def _bump_bar(sym: str, lane: str, need: int) -> None:
            k = (str(sym), str(lane))
            bar_reqs[k] = min(500, max(bar_reqs.get(k, 0), int(need)))

        open_positions = store.list_positions(status='OPEN')
        open_pos_by_plan = {p['plan_id']: p for p in open_positions}
        open_pos_syms = {p['symbol'] for p in open_positions}
        l2_marketable_syms.update(open_pos_syms)
        # Clean hysteresis sets for symbols that are no longer active in those roles
        with self._lock:
            self._open_pos_bt_active &= open_pos_syms
        armed_active_syms: set = set()

        # Exclude SUSPENDED and terminal plans completely (WP4.1: eliminates ~12.1 MB/hr waste!)
        active_states = (ACTIVE_PRE_ENTRY_STATES - {'SUSPENDED'}) | OPEN_POSITION_STATES
        for p in store.list_plans(states=active_states):
            psym = p['symbol']
            pstate = p['state']
            ptier = str(p.get('profile_tier') or 'sentinel')
            plan = p.get('plan') or {}
            clocks = plan.get('clocks') or {}
            # Skip already-expired pre-entry plans when an authoritative evaluation clock `now_ms` is supplied
            if eff_now is not None and pstate not in OPEN_POSITION_STATES and clocks.get('entry_expiry_ts') is not None and eff_now >= int(clocks['entry_expiry_ts']):
                continue
            is_mon = (pstate == 'MONITOR_ONLY')
            if is_mon:
                monitor_only_syms.add(psym)
            all_syms.add(psym)
            sz = plan.get('sizing_and_costs') or {}
            ep = plan.get('entry_policy') or {}
            order_type = str(sz.get('order_type') or 'limit').lower()
            cb_counts = self._collect_consecutive_bars_counts(plan)
            tk_cur = self.latest_tick(psym)

            sequence = (plan.get('strategy_source') or {}).get('entry_sequence')
            if sequence is not None and pstate not in OPEN_POSITION_STATES:
                lookback = entry_sequence_lookback(sequence)
                for stage in sequence['stages']:
                    lane = sequence_stage_lane(stage['when'])
                    _bump_bar(psym, lane, math.ceil(lookback / LANE_STEP_MS[lane]) + 2)

            if pstate in OPEN_POSITION_STATES:
                mark_price_1s_syms.add(psym)
                pos = open_pos_by_plan.get(p['plan_id'])
                sat = plan.get('stops_and_targets') or {}
                levels = []
                if pos and pos.get('stop_level') is not None:
                    levels.append(float(pos['stop_level']))
                elif sat.get('stop_level') is not None:
                    levels.append(float(sat['stop_level']))
                # The lightweight executed last serves partial targets; only the
                # stop and final destination drive high-frequency quote promotion.
                t_list = sat.get('target_levels') or ()
                if t_list:
                    try:
                        levels.append(float(t_list[-1]))
                    except (TypeError, ValueError):
                        pass
                px_cur = float(tk_cur['last']) if (tk_cur and tk_cur.get('last')) else None
                if px_cur is None or not levels:
                    # Cold start (no tick yet): keep @bookTicker briefly so initial executable BBO arrives
                    book_ticker_syms.add(psym)
                else:
                    min_dist_bps = min(
                        (abs(px_cur - lv) / lv * 10_000.0 for lv in levels if lv > 0),
                        default=9999.0,
                    )
                    with self._lock:
                        was_bt = psym in self._open_pos_bt_active
                        if min_dist_bps <= 75.0:
                            self._open_pos_bt_active.add(psym)
                            use_bt = True
                        elif min_dist_bps > 100.0:
                            self._open_pos_bt_active.discard(psym)
                            use_bt = False
                        else:
                            use_bt = was_bt
                    if use_bt:
                        book_ticker_syms.add(psym)
                    else:
                        mini_ticker_syms.add(psym)
            elif pstate in ('CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED'):
                book_ticker_syms.add(psym)
            elif pstate == 'ARMED':
                armed_active_syms.add(psym)
                # WP06: Promote ARMED plans to unthrottled @bookTicker ONLY when imminent (<=30 bps enter /
                # >50 bps exit hysteresis, or decision_critical). Mid-range active/developing ARMED plans use
                # lightweight 1s @miniTicker (real executed trade last) + 3s @markPrice (~90% less WS traffic!).
                px_cur = float(tk_cur['last']) if (tk_cur and tk_cur.get('last')) else None
                rlo_a, rhi_a = entry_region_with_elastic_bounds(plan)
                if px_cur is not None and rlo_a > 0 and rhi_a > 0:
                    if rlo_a <= px_cur <= rhi_a:
                        entry_dist_bps = 0.0
                    else:
                        edge_px = rlo_a if px_cur < rlo_a else rhi_a
                        mid_e = (rlo_a + rhi_a) / 2.0
                        entry_dist_bps = abs(px_cur - edge_px) / mid_e * 10_000.0 if mid_e > 0 else 9999.0
                    with self._lock:
                        was_abt = psym in self._armed_bt_active
                        if entry_dist_bps <= 30.0:
                            self._armed_bt_active.add(psym)
                            use_abt = True
                        elif entry_dist_bps > 50.0:
                            self._armed_bt_active.discard(psym)
                            use_abt = False
                        else:
                            use_abt = was_abt
                    if use_abt:
                        book_ticker_syms.add(psym)
                    elif entry_dist_bps <= 250.0 or ptier in ('developing', 'active', 'decision_critical'):
                        mini_ticker_syms.add(psym)
                        mark_price_3s_syms.add(psym)
                    else:
                        mark_price_3s_syms.add(psym)
                elif ptier == 'decision_critical':
                    book_ticker_syms.add(psym)
                else:
                    mini_ticker_syms.add(psym)
                    mark_price_3s_syms.add(psym)
            elif is_mon:
                mark_price_3s_syms.add(psym)

            # WP2 2.04: Demand-driven L2 — only open positions, explicit L2 metrics, or marketable active orders
            if (not is_mon) and pstate in ACTIVE_PRE_ENTRY_STATES and ptier in ('active', 'decision_critical') and order_type not in ('limit', 'stop_limit'):
                l2_marketable_syms.add(psym)
            # WP4.1 + WP06: @kline_1m for active/working passive limits (and cold-start/imminent decision_critical
            # ARMED limits; never distant sentinel/active ARMED limits with known far price, never MONITOR_ONLY/SUSPENDED!)
            if (not is_mon) and pstate in ('CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED') and order_type in ('limit', 'stop_limit'):
                passive_1m.add(psym)
                _bump_bar(psym, '1m', 3)
            elif pstate == 'ARMED' and order_type in ('limit', 'stop_limit') and (psym in book_ticker_syms or ptier == 'decision_critical' or tk_cur is None):
                passive_1m.add(psym)
                _bump_bar(psym, '1m', 3)

            for m in plan.get('metrics') or ():
                if not isinstance(m, dict):
                    continue
                cap = str(m.get('capability') or '')
                msym = str(m.get('symbol') or psym)
                lane = m.get('lane')
                params = m.get('params') or {}
                cb_extra = max(0, int(cb_counts.get(str(m.get('id') or ''), 0)) - 1)
                all_syms.add(msym)
                if pstate in OPEN_POSITION_STATES and msym in ('BTCUSDT', 'ETHUSDT') and cap.startswith('live.'):
                    mark_price_1s_syms.add(msym)
                if cap in ('live.bid', 'live.ask', 'live.spread_bps'):
                    if not is_mon:
                        book_ticker_syms.add(msym)
                if cap in ('live.mark', 'live.index', 'snapshot.funding_rate', 'snapshot.funding_rate_bps', 'snapshot.funding_next_ms', 'snapshot.oi_usd'):
                    mark_index_syms.add(msym)
                if cap in ('snapshot.oi_quantity', 'snapshot.oi_usd', 'snapshot.oi_change_pct'):
                    oi_snap_syms.add(msym)
                if cap in ('snapshot.depth_impact_bps', 'l2.rt_slippage_bps'):
                    l2_syms.add(msym)
                    l2_plans.setdefault(msym, {})[p["plan_id"]] = p
                    l2_marketable_syms.add(msym)
                    dlim = params.get('depth_limit')
                    if isinstance(dlim, int) and not isinstance(dlim, bool) and dlim > 0:
                        l2_depth_limits[msym] = min(500, max(l2_depth_limits.get(msym, 50), dlim))
                    req_not = params.get('notional_usd') if params.get('notional_usd') is not None else params.get('notional_quote')
                    try:
                        if req_not is not None and float(req_not) > 0:
                            l2_required_notionals[msym] = max(l2_required_notionals.get(msym, 0.0), float(req_not))
                    except (TypeError, ValueError):
                        pass
                if cap in ('math.oi_change_fraction', 'snapshot.oi_change_pct'):
                    olane, _ostep, _owin, o_pts = self.resolve_oi_lookback(m)
                    oi_period_reqs[(msym, olane)] = min(500, max(oi_period_reqs.get((msym, olane), 0), o_pts + 1))
                elif cap.startswith('bar.'):
                    blane = str(lane or '1m')
                    _bump_bar(msym, blane, max(3, 1 + cb_extra + 1))
                    if blane == '1m' and not is_mon:
                        passive_1m.add(msym)
                elif cap.startswith('math.'):
                    blane = str(lane or '1m')
                    n_len = int(params['length']) if params.get('length') is not None else 24
                    if cap == 'math.range_atr_ratio':
                        need = n_len + 3 + cb_extra
                    elif cap in ('math.atr', 'math.signed_efficiency', 'math.quote_volume_ratio'):
                        need = n_len + 2 + cb_extra
                    elif cap == 'math.vwap' and params.get('anchor') in ('daily_utc', 'weekly_utc'):
                        lane_ms = int(ws1.LANES.get(blane, 3_600_000))
                        span = 86_400_000 if params.get('anchor') == 'daily_utc' else 7 * 86_400_000
                        need = min(500, max(24, int(span // max(1, lane_ms)) + 2 + cb_extra))
                    else:
                        need = n_len + 2 + cb_extra
                    _bump_bar(msym, blane, need)
                    if blane == '1m' and not is_mon:
                        passive_1m.add(msym)
                elif cap.startswith('v4.'):
                    norm_lane, win_ms = self.resolve_v4_lane_and_window(lane, capability=cap, params=params)
                    v4_reqs.setdefault(msym, set()).add(norm_lane)
                    v4_win_reqs.setdefault(msym, set()).add((norm_lane, win_ms))

        with self._lock:
            self._armed_bt_active &= armed_active_syms
        # Any remaining non-bookTicker, non-1s symbols (e.g. passive BTCUSDT/ETHUSDT benchmarks) use lightweight 3s @markPrice
        mark_price_3s_syms |= (all_syms - book_ticker_syms - mark_price_1s_syms)
        mark_price_3s_syms -= mark_price_1s_syms
        mark_price_3s_syms -= book_ticker_syms
        mini_ticker_syms -= book_ticker_syms
        # Legacy combined mark_price_symbols preserves compatibility for callers without mark_price_3s_symbols_fn
        mark_price_ws_syms = sorted((all_syms - book_ticker_syms) | mark_price_1s_syms)
        return {
            'all_symbols': sorted(all_syms),
            'monitor_only_symbols': sorted(monitor_only_syms),
            'book_ticker_symbols': sorted(book_ticker_syms),
            'mark_price_symbols': mark_price_ws_syms,
            'mark_price_1s_symbols': sorted(mark_price_1s_syms),
            'mark_price_3s_symbols': sorted(mark_price_3s_syms),
            'mini_ticker_symbols': sorted(mini_ticker_syms),
            'passive_bar_symbols': sorted(passive_1m),
            'bar_requirements': bar_reqs,
            'oi_snapshot_symbols': sorted(oi_snap_syms),
            'oi_period_requirements': oi_period_reqs,
            'mark_index_symbols': sorted(mark_index_syms),
            'l2_symbols': sorted(l2_syms),
            'l2_marketable_symbols': sorted(l2_marketable_syms),
            'l2_depth_limits': l2_depth_limits,
            'l2_required_notionals': l2_required_notionals,
            'l2_plans': l2_plans,
            'v4_requirements': {s: sorted(ls) for s, ls in v4_reqs.items()},
            'v4_window_requirements': {s: sorted(ws) for s, ws in v4_win_reqs.items()},
        }

    def subscribed_symbols(self, store: C05StateStore) -> List[str]:
        return self.discover_strategy_dependencies(store)['all_symbols']

    def book_ticker_symbols(self, store: C05StateStore) -> List[str]:
        """High-frequency `@bookTicker` subset: active/near-entry plans and danger-zone open positions only."""
        return self.discover_strategy_dependencies(store)['book_ticker_symbols']

    def mark_price_symbols(self, store: C05StateStore) -> List[str]:
        """Combined mark-price subset for backward-compatible WS callers."""
        return self.discover_strategy_dependencies(store)['mark_price_symbols']

    def mark_price_1s_symbols(self, store: C05StateStore) -> List[str]:
        """1-second `@markPrice@1s` subset: open positions & active benchmarks."""
        return self.discover_strategy_dependencies(store)['mark_price_1s_symbols']

    def mark_price_3s_symbols(self, store: C05StateStore) -> List[str]:
        """3-second `@markPrice` subset: MONITOR_ONLY, far ARMED, and passive benchmarks."""
        return self.discover_strategy_dependencies(store)['mark_price_3s_symbols']

    def mini_ticker_symbols(self, store: C05StateStore) -> List[str]:
        """1-second `@miniTicker` real executed-last subset for mid-range open positions."""
        return self.discover_strategy_dependencies(store)['mini_ticker_symbols']

    def passive_bar_symbols(self, store: C05StateStore) -> List[str]:
        """Targeted subset of symbols actually requiring live 1m executed-bar evidence."""
        return self.discover_strategy_dependencies(store)['passive_bar_symbols']

    def ingest_bar(
        self,
        symbol: str,
        lane: str = '1m',
        *,
        open_time_ms: int,
        close_time_ms: int,
        o: float,
        h: float,
        l: float,
        c: float,
        v: float = 0.0,
        qv: float = 0.0,
        tb: Optional[float] = None,
        tq: Optional[float] = None,
        trade_count: Optional[int] = None,
        closed: bool = False,
        observation_ms: Optional[int] = None,
        available_ms: Optional[int] = None,
        source_lineage: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Ingest an executed-market bar into an independent bounded per-(symbol, lane) history.

        - Completely separate from quote ticks: high-frequency bookTicker churn can NEVER
          overwrite or evict executed-bar history.
        - Deduplicates by `open_time_ms`; never downgrades a closed bar back to developing.
        - Enforces explicit `closed` flag and `shared_evidence.timing()` provenance.
        """
        o_ms = int(open_time_ms)
        c_ms = int(close_time_ms)
        avail = store_mod._now_ms() if available_ms is None else int(available_ms)
        obs = (c_ms if closed else min(avail, c_ms)) if observation_ms is None else int(observation_ms)
        tmeta = se.timing(obs, avail, decision_ms=avail, now_ms=avail)
        bar_rec: Dict[str, Any] = {
            'symbol': str(symbol),
            'lane': str(lane),
            't': o_ms,
            'ct': c_ms,
            'o': float(o),
            'h': float(h),
            'l': float(l),
            'c': float(c),
            'v': float(v),
            'qv': float(qv),
            'tb': float(tb) if tb is not None else None,
            'tq': float(tq) if tq is not None else None,
            'tc': int(trade_count) if trade_count is not None else None,
            'closed': bool(closed),
            'evidence_kind': 'executed_bar',
            'observation_end_ms': obs,
            'available_ms': avail,
            'delivery_latency_ms': tmeta['delivery_latency_ms'],
            'clock_inconsistent': tmeta['clock_inconsistent'],
            'source_lineage': copy.deepcopy(source_lineage or {'source': 'executed_bar_input', 'symbol': symbol, 'lane': lane}),
        }
        key = (str(symbol), str(lane))
        with self._lock:
            hist = self._executed_bars.setdefault(key, [])
            replaced = False
            for idx, existing in enumerate(hist):
                if existing['t'] == o_ms:
                    # Never overwrite a closed bar with an unclosed developing snapshot or older revision
                    if existing['closed'] and not bar_rec['closed']:
                        return copy.deepcopy(existing)
                    if bar_rec.get('clock_inconsistent') and not existing.get('clock_inconsistent'):
                        return copy.deepcopy(existing)
                    if existing['closed'] == bar_rec['closed'] and existing['available_ms'] > avail:
                        return copy.deepcopy(existing)
                    hist[idx] = bar_rec
                    replaced = True
                    break
            if not replaced:
                hist.append(bar_rec)
                hist.sort(key=lambda r: r['t'])
                if len(hist) > self._bar_max_len:
                    del hist[:-self._bar_max_len]
        return copy.deepcopy(bar_rec)

    def aggregate_bars_from_1m(self, symbol: str, target_lane: str) -> List[Dict[str, Any]]:
        """Aggregate closed 1m bars into exchange-aligned higher-timeframe bars when contiguous buckets are complete."""
        lane_ms = int(ws1.LANES.get(target_lane, 0))
        if lane_ms <= 60_000 or lane_ms % 60_000 != 0:
            return []
        need_per_bucket = lane_ms // 60_000
        bars_1m = self.bar_history(symbol, '1m', closed_only=True)
        if len(bars_1m) < need_per_bucket:
            return []
        buckets: Dict[int, List[Dict[str, Any]]] = {}
        for b in bars_1m:
            bt = (int(b['t']) // lane_ms) * lane_ms
            buckets.setdefault(bt, []).append(b)
        built: List[Dict[str, Any]] = []
        for bt in sorted(buckets.keys()):
            grp = sorted(buckets[bt], key=lambda r: int(r['t']))
            if len(grp) != need_per_bucket:
                continue
            # Ensure exact contiguous 1m alignment with no internal missing minute
            if any(int(grp[i]['t']) != bt + i * 60_000 for i in range(need_per_bucket)):
                continue
            ct = bt + lane_ms - 1
            avail = max(int(r['available_ms']) for r in grp)
            has_tb = all(r.get('tb') is not None for r in grp)
            has_tq = all(r.get('tq') is not None for r in grp)
            has_tc = all(r.get('tc') is not None for r in grp)
            agg = self.ingest_bar(
                symbol, target_lane,
                open_time_ms=bt, close_time_ms=ct,
                o=float(grp[0]['o']), h=max(float(r['h']) for r in grp),
                l=min(float(r['l']) for r in grp), c=float(grp[-1]['c']),
                v=sum(float(r['v']) for r in grp), qv=sum(float(r['qv']) for r in grp),
                tb=(sum(float(r['tb']) for r in grp) if has_tb else None),
                tq=(sum(float(r['tq']) for r in grp) if has_tq else None),
                trade_count=(sum(int(r['tc']) for r in grp) if has_tc else None),
                closed=True, observation_ms=ct, available_ms=avail,
                source_lineage={'source': 'aggregated_from_1m', 'symbol': symbol, 'lane': target_lane},
            )
            built.append(agg)
        return built

    def bar_history(self, symbol: str, lane: str = '1m', *, closed_only: bool = False) -> List[Dict[str, Any]]:
        with self._lock:
            rows = list(self._executed_bars.get((str(symbol), str(lane))) or ())
        if closed_only:
            rows = [r for r in rows if r.get('closed') is True]
        return copy.deepcopy(rows)

    def entry_sequence_status(self, plan: Dict[str, Any], now_ms: int, *, activation_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        source = plan.get('strategy_source') or {}
        sequence = source.get('entry_sequence')
        if sequence is None:
            return None
        symbol = plan['symbol']
        start = int(source['sequence_start_ms'])
        if type(activation_ms) is int and activation_ms > start:
            start = activation_ms
        lower = max(start, now_ms - entry_sequence_lookback(sequence))
        lanes = {sequence_stage_lane(stage['when']) for stage in sequence['stages']}
        with self._lock:
            # Stored bar records are replaced, not mutated. Snapshot only the
            # relevant closed history without copying large evidence payloads.
            rows = {
                lane: [bar for bar in self._executed_bars.get((symbol, lane), ()) if bar['closed'] and bar['ct'] >= lower]
                for lane in lanes
            }
        return sem.evaluate_entry_sequence(sequence, rows, start_ms=start, now_ms=now_ms)

    def latest_bar(self, symbol: str, lane: str = '1m', *, closed_only: bool = False) -> Optional[Dict[str, Any]]:
        rows = self.bar_history(symbol, lane, closed_only=closed_only)
        return rows[-1] if rows else None

    def bars_since(self, symbol: str, lane: str = '1m', *, since_ms: int, closed_only: bool = False) -> List[Dict[str, Any]]:
        return [r for r in self.bar_history(symbol, lane, closed_only=closed_only) if int(r['ct']) > int(since_ms)]

    def poll_native_klines(
        self,
        symbols: Iterable[str],
        *,
        lane: str = '1m',
        limit: int = 5,
        now_ms: Optional[int] = None,
        priority: str = 'normal',
    ) -> Dict[str, Any]:
        """Targeted bounded native REST kline acquisition for symbols needing executed bars."""
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        syms = sorted({str(s) for s in symbols if s})
        updated: List[str] = []
        errors: List[Dict[str, str]] = []
        for sym in syms:
            try:
                raw = self._native_get(
                    '/fapi/v1/klines', {'symbol': sym, 'interval': lane, 'limit': int(limit)}, tag=f'c05_kl_{sym}_{lane}', priority=priority,
                )
                avail = store_mod._now_ms() if now_ms is None else int(now_ms)
                if isinstance(raw, list):
                    for k in raw:
                        if not isinstance(k, list) or len(k) < 11:
                            continue
                        ot = int(k[0])
                        ct = int(k[6])
                        is_closed = ct <= avail
                        self.ingest_bar(
                            sym, lane, open_time_ms=ot, close_time_ms=ct,
                            o=float(k[1]), h=float(k[2]), l=float(k[3]), c=float(k[4]),
                            v=float(k[5]), qv=float(k[7]), trade_count=int(k[8]),
                            tb=float(k[9]), tq=float(k[10]), closed=is_closed,
                            observation_ms=(ct if is_closed else avail), available_ms=avail,
                            source_lineage={'source': 'binance_fapi_rest', 'path': '/fapi/v1/klines', 'lane': lane, 'symbol': sym},
                        )
                    updated.append(sym)
            except Exception as exc:
                errors.append({'symbol': sym, 'endpoint': '/fapi/v1/klines', 'error': str(exc)[:160]})
        delta_b = self._sync_native_bandwidth(ts_ms=now_ms, note=f'c05_rest_klines_{lane}')
        return {'ok': bool(updated) or not syms, 'updated': updated, 'errors': errors, 'bytes_recorded': delta_b}

    def fetch_gap_bars(
        self,
        symbols: Iterable[str],
        *,
        last_seen_ms: int,
        now_ms: int,
        lane: str = '1m',
        max_bars: int = 2000,
        max_pages_per_gap: int = 6,
        priority: str = 'critical',
        target_intervals_by_symbol: Optional[Dict[str, List[List[int]]]] = None,
        priority_by_symbol: Optional[Dict[str, str]] = None,
        allow_native_by_symbol: Optional[Dict[str, bool]] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Acquire missing historical bars over `[last_seen_ms, now_ms]` with interval-level coverage & pagination.

        - Reuses Collector V4 WAL rows wherever valid/complete (0 MB network).
        - Assesses actual leading, internal, and terminal missing intervals per symbol (never letting
          1 V4 bar suppress 59 minutes of native backfill!).
        - Supports selective `target_intervals_by_symbol`, per-symbol `priority_by_symbol`, and
          budget-aware `allow_native_by_symbol` so unresolved retries never exhaust critical capacity.
        - Paginates bounded native `/fapi/v1/klines` beyond 500 bars for prolonged (12-24h) outages
          up to `max_bars` per symbol and `max_pages_per_gap` per gap.
        - Deduplicates overlapping evidence and returns chronologically ordered valid closed bars.
        """
        out: Dict[str, List[Dict[str, Any]]] = {}
        syms = sorted({str(s) for s in symbols if s})
        v4_bars_by_sym: Dict[str, List[Dict[str, Any]]] = {s: [] for s in syms}
        v4_ok = not self._v4_outage and self.collector_v4_path is not None
        fetch_meta: Dict[str, Any] = {
            'native_attempts': 0,
            'native_denied': 0,
            'skipped_budget_symbols': [],
            'skipped_covered_symbols': [],
        }
        self._last_gap_fetch_meta = fetch_meta

        # 1. Reuse retained Collector V4 WAL rows first (0 MB network)
        if v4_ok:
            try:
                from collector_v4 import CollectorV4Reader
                reader = CollectorV4Reader(self.collector_v4_path)
                for sym in syms:
                    v4_lane = 'benchmark' if sym in ('BTCUSDT', 'ETHUSDT') else 'flow'
                    res = (
                        reader.query_profiles(lane='benchmark', symbol=sym, start_ms=last_seen_ms, end_ms=now_ms, cutoff_ms=now_ms, deduplicate_boots=True, now_ms=now_ms)
                        if v4_lane == 'benchmark'
                        else reader.query_flow(symbol=sym, start_ms=last_seen_ms, end_ms=now_ms, cutoff_ms=now_ms, deduplicate_boots=True, now_ms=now_ms)
                    )
                    _qualified_v4_qualities = ('observed_contiguous', 'complete', 'correction', 'verified_zero_trade')
                    bars = [
                        {
                            't': int(r['start_ms']), 'ct': int(r['end_ms']),
                            'interval_ms': int(r['end_ms']) - int(r['start_ms']),
                            'o': float(r['open']), 'h': float(r['high']), 'l': float(r['low']), 'c': float(r['close']),
                            'v': float(r['buy']) + float(r['sell']), 'qv': float(r['quote']),
                            'closed': True, 'quality': str(r['quality']),
                            'source': f'collector_v4_{v4_lane}',
                        }
                        for r in (res.get('rows') or ())
                        if r.get('quality') in _qualified_v4_qualities
                        and r.get('availability_known') is True
                        and r.get('multipart_complete', True) is True
                        and int(r['end_ms']) <= now_ms
                    ]
                    v4_bars_by_sym[sym] = bars
            except Exception:
                v4_ok = False
                v4_bars_by_sym = {s: [] for s in syms}

        # 1b. Reuse compatible local market_cache_v2.sqlite bars before native REST backfill (0 MB network!)
        cache_bars_by_sym: Dict[str, List[Dict[str, Any]]] = {s: [] for s in syms}
        if self.market_cache_path is not None:
            try:
                import market_cache as _mc
                for sym in syms:
                    cres = _mc.read_compatible_bars(
                        self.market_cache_path, str(sym), str(lane),
                        max_end_ms=now_ms, limit=min(2000, int(max_bars)),
                    )
                    if cres.get('status') == 'ok' and cres.get('rows'):
                        cbars = []
                        for r in cres['rows']:
                            ot = int(r['t'])
                            ct = int(r['ct'])
                            if ct <= now_ms and ct >= int(last_seen_ms):
                                cbars.append({
                                    't': ot, 'ct': ct, 'interval_ms': max(1, ct - ot + 1),
                                    'o': float(r['o']), 'h': float(r['h']), 'l': float(r['l']), 'c': float(r['c']),
                                    'v': float(r.get('v') or 0.0), 'qv': float(r.get('qv') or 0.0),
                                    'tb': (float(r['tb']) if r.get('tb') is not None else None),
                                    'tq': (float(r['tq']) if r.get('tq') is not None else None),
                                    'tc': (int(r['tc']) if r.get('tc') is not None else None),
                                    'closed': True, 'source': 'market_cache_v2_readonly',
                                })
                        cache_bars_by_sym[sym] = cbars
            except Exception:
                cache_bars_by_sym = {s: [] for s in syms}

        # 2. Assess interval-level coverage per symbol & paginate native REST ONLY for uncovered sub-intervals!
        step_ms = int(ws1.LANES.get(lane, 60_000))
        any_native_fetched = False
        for sym in syms:
            v4_bars = v4_bars_by_sym.get(sym) or []
            cache_bars = cache_bars_by_sym.get(sym) or []
            local_bars = list(cache_bars) + list(v4_bars)
            cov = shadow_mod.assess_interval_coverage(
                local_bars, start_ms=last_seen_ms, end_ms=now_ms, v4_integrity_ok=(v4_ok or bool(cache_bars)), boundary_tolerance_ms=step_ms,
            )
            missing_intervals = cov['unresolved_intervals']
            if target_intervals_by_symbol is not None:
                req_ivs = target_intervals_by_symbol.get(sym)
                if not req_ivs:
                    missing_intervals = []
                    fetch_meta['skipped_covered_symbols'].append(sym)
                else:
                    clipped: List[List[int]] = []
                    for ms, me in missing_intervals:
                        for rs, re_ in req_ivs:
                            cs, ce = max(int(ms), int(rs)), min(int(me), int(re_))
                            if (ce - cs) >= step_ms:
                                clipped.append([cs, ce])
                    # Merge overlapping clipped sub-intervals
                    clipped.sort()
                    merged_clip: List[List[int]] = []
                    for cs, ce in clipped:
                        if merged_clip and cs <= merged_clip[-1][1] + 1000:
                            merged_clip[-1][1] = max(merged_clip[-1][1], ce)
                        else:
                            merged_clip.append([cs, ce])
                    missing_intervals = merged_clip
            sym_allow_native = (
                bool(allow_native_by_symbol.get(sym, True))
                if allow_native_by_symbol is not None
                else True
            )
            sym_priority = (
                str(priority_by_symbol.get(sym) or priority)
                if priority_by_symbol is not None
                else priority
            )
            native_bars: List[Dict[str, Any]] = []
            if missing_intervals and not sym_allow_native:
                fetch_meta['skipped_budget_symbols'].append(sym)
            elif missing_intervals and self.native_client is not None:
                fetched_total = 0
                budget_blocked = False
                for gap_s, gap_e in missing_intervals:
                    if budget_blocked:
                        break
                    cursor = int(gap_s)
                    pages = 0
                    while cursor < int(gap_e) and fetched_total < int(max_bars) and pages < int(max_pages_per_gap):
                        req_limit = min(1000, int(max_bars) - fetched_total)
                        if req_limit <= 0:
                            break
                        try:
                            fetch_meta['native_attempts'] += 1
                            raw = self._native_get(
                                '/fapi/v1/klines',
                                {'symbol': sym, 'interval': lane, 'startTime': cursor, 'endTime': int(gap_e), 'limit': req_limit},
                                tag=f'c05_gap_{sym}_{lane}_p{pages}',
                                priority=sym_priority,
                            )
                        except Exception as exc:
                            emsg = str(exc).lower()
                            if 'budget' in emsg or 'stopped' in emsg or 'cap' in emsg or 'exhaust' in emsg or 'rate' in emsg:
                                fetch_meta['native_denied'] += 1
                                budget_blocked = True
                            break
                        pages += 1
                        any_native_fetched = True
                        if not isinstance(raw, list) or not raw:
                            break
                        max_ct_seen = cursor - 1
                        added_page = 0
                        for k in raw:
                            if not isinstance(k, list) or len(k) < 11:
                                continue
                            ot = int(k[0])
                            ct = int(k[6])
                            if ct > max_ct_seen:
                                max_ct_seen = ct
                            if ct <= now_ms and ct >= int(last_seen_ms):
                                native_bars.append({
                                    't': ot, 'ct': ct, 'interval_ms': max(1, ct - ot + 1),
                                    'o': float(k[1]), 'h': float(k[2]), 'l': float(k[3]), 'c': float(k[4]),
                                    'v': float(k[5]), 'qv': float(k[7]),
                                    'tb': float(k[9]), 'tq': float(k[10]), 'tc': int(k[8]),
                                    'closed': True, 'source': 'binance_fapi_rest',
                                })
                                added_page += 1
                                fetched_total += 1
                        if max_ct_seen < cursor or added_page == 0:
                            break
                        next_cursor = max_ct_seen + 1
                        if next_cursor <= cursor:
                            break
                        cursor = next_cursor
                        # If exchange returned fewer rows than requested and already reached gap_e, stop paging
                        if len(raw) < req_limit and cursor >= int(gap_e) - step_ms:
                            break

            # 3. Merge, deduplicate (prefer finer native/cache 1m over coarse V4 when overlapping), sort chronologically
            finer_bars = list(cache_bars) + list(native_bars)
            merged: List[Dict[str, Any]] = []
            if finer_bars and v4_bars:
                finer_spans = [shadow_mod._bar_bounds(b, step_ms) for b in finer_bars]
                for vb in v4_bars:
                    vs, ve = shadow_mod._bar_bounds(vb, step_ms)
                    # Keep V4 bar unless fully covered by finer cache/native bars
                    covered_by_finer = any(ns <= vs and ne >= ve for ns, ne in finer_spans)
                    if not covered_by_finer:
                        merged.append(vb)
                merged.extend(finer_bars)
            else:
                merged.extend(v4_bars)
                merged.extend(finer_bars)
            dedup: Dict[Tuple[int, int], Dict[str, Any]] = {}
            for b in merged:
                k = shadow_mod._bar_bounds(b, step_ms)
                prev = dedup.get(k)
                if prev is None or (str(prev.get('source', '')).startswith('collector_v4') and not str(b.get('source', '')).startswith('collector_v4')):
                    dedup[k] = b
            final_bars = [dedup[k] for k in sorted(dedup.keys())]
            if final_bars:
                out[sym] = final_bars

        if any_native_fetched:
            self._sync_native_bandwidth(ts_ms=now_ms, note='c05_offline_gap_recovery')
        return out

    def ingest_tick(
        self,
        symbol: str,
        *,
        last: float,
        bid: Optional[float] = None,
        ask: Optional[float] = None,
        mark: Optional[float] = None,
        index: Optional[float] = None,
        ts_ms: Optional[int] = None,
        observation_ms: Optional[int] = None,
        available_ms: Optional[int] = None,
        source_lineage: Optional[Dict[str, Any]] = None,
        bar: Optional[Dict[str, Any]] = None,
        mark_index_only: bool = False,
    ) -> Dict[str, Any]:
        """Ingest a live tick preserving separate exchange observation_ms and local available_ms.

        Enforces S2-03 chronological integrity: delayed/out-of-order observations NEVER
        overwrite a newer authoritative current snapshot or regress observation timestamps.
        Tracks `index_available_ms` independently so `@bookTicker` frames never wipe or force
        redundant REST fetches for `index`/`mark` prices (WP2 2.01).
        """
        base_now = store_mod._now_ms() if ts_ms is None else int(ts_ms)
        obs = base_now if observation_ms is None else int(observation_ms)
        avail = (max(base_now, obs) if available_ms is None else int(available_ms))
        tmeta = se.timing(obs, avail, decision_ms=avail, now_ms=avail)
        src_name = str((source_lineage or {}).get('source') or 'live_tick_input')
        with self._lock:
            existing = self._live_ticks.get(symbol)
            # WP02 chronological & future-observation guard: never let an invalid future observation
            # (obs > avail, clock_inconsistent=True) overwrite prices or poison observation_end_ms!
            # Flag recent_clock_inconsistent_ms so freshness checks stay fail-closed until a valid tick arrives.
            if existing is not None and tmeta['clock_inconsistent'] and not existing.get('clock_inconsistent'):
                existing['recent_clock_inconsistent_ms'] = avail
                return {
                    'symbol': symbol,
                    'rejected': True,
                    'rejected_reason': 'clock_inconsistent_future_observation',
                    'observation_end_ms': obs,
                    'available_ms': avail,
                    'clock_inconsistent': True,
                    'retained_observation_end_ms': existing.get('observation_end_ms'),
                }
            if existing is not None and not tmeta['clock_inconsistent']:
                if existing.get('clock_inconsistent'):
                    # On a cold start, a bad first observation must not set
                    # the chronological floor for the first valid price.
                    existing = None
                else:
                    existing.pop('recent_clock_inconsistent_ms', None)
            if mark_index_only:
                if existing is not None:
                    # RC6-V06: Update ONLY mark/index fields with independent timestamps & sources.
                    # NEVER overwrite genuine BBO or fabricate synthetic bid/ask from mark!
                    mark_advanced = False
                    if mark is not None and obs >= int(existing.get('mark_observation_ms') or 0):
                        existing['mark'] = float(mark)
                        existing['mark_genuine'] = True
                        existing['mark_observation_ms'] = obs
                        existing['mark_available_ms'] = avail
                        existing['mark_source'] = src_name
                        mark_advanced = True
                    if index is not None and obs >= int(existing.get('index_observation_ms') or 0):
                        existing['index'] = float(index)
                        existing['index_observation_ms'] = obs
                        existing['index_available_ms'] = avail
                        existing['index_source'] = src_name
                    # WP5 + WP02: Advance top-level tick liveness timestamps ONLY on newer, non-future mark/index
                    # frames (never advancing available_ms on out-of-order delayed frames!), keeping genuine BBO untouched!
                    if obs >= int(existing.get('observation_end_ms') or 0):
                        existing['ts_ms'] = max(int(existing.get('ts_ms') or 0), obs)
                        existing['observation_end_ms'] = obs
                        existing['available_ms'] = max(int(existing.get('available_ms') or 0), avail)
                        tm_up = se.timing(existing['observation_end_ms'], existing['available_ms'], decision_ms=existing['available_ms'], now_ms=existing['available_ms'])
                        existing['delivery_latency_ms'] = tm_up['delivery_latency_ms']
                        existing['clock_inconsistent'] = tm_up['clock_inconsistent']
                    # Between quote subscriptions a mark frame must not replace a
                    # newer or recently received executed trade used by TP1 rules.
                    last_obs = existing.get('last_observation_ms')
                    last_basis = existing.get('last_price_basis')
                    if mark_advanced and (
                        last_basis == 'mark_reference'
                        or last_obs is None
                        or (obs >= last_obs and avail - last_obs > 5_000)
                    ):
                        existing['last'] = float(mark if mark is not None else last)
                        existing['last_source'] = src_name
                        existing['last_price_basis'] = 'mark_reference'
                        existing['last_observation_ms'] = obs
                        existing['last_available_ms'] = avail
                        existing['bbo_stale_overridden'] = bool(existing.get('bbo_genuine'))
                    return copy.deepcopy(existing)
                # First tick for symbol is mark/index-only: explicitly bbo_genuine=False, bid/ask=None!
                rec_m = {
                    'symbol': symbol,
                    'last': float(mark if mark is not None else last),
                    'last_source': src_name,
                    'last_price_basis': 'mark_reference',
                    'last_observation_ms': obs if mark is not None else None,
                    'last_available_ms': avail if mark is not None else None,
                    'bbo_stale_overridden': False,
                    'bid': None,
                    'ask': None,
                    'bbo_genuine': False,
                    'bbo_observation_ms': None,
                    'bbo_available_ms': None,
                    'bbo_source': None,
                    'mark': float(mark) if mark is not None else None,
                    'mark_genuine': mark is not None,
                    'mark_observation_ms': obs if mark is not None else None,
                    'mark_available_ms': avail if mark is not None else None,
                    'mark_source': src_name if mark is not None else None,
                    'index': float(index) if index is not None else None,
                    'index_observation_ms': obs if index is not None else None,
                    'index_available_ms': avail if index is not None else None,
                    'index_source': src_name if index is not None else None,
                    'ts_ms': obs,
                    'observation_end_ms': obs,
                    'available_ms': avail,
                    'delivery_latency_ms': tmeta['delivery_latency_ms'],
                    'clock_inconsistent': tmeta['clock_inconsistent'],
                    'evidence_kind': 'mark_index_only',
                    'source_lineage': copy.deepcopy(source_lineage or {'source': src_name, 'symbol': symbol}),
                    'bar': None,
                }
                self._live_ticks[symbol] = rec_m
                self._tick_history.setdefault(symbol, []).append(rec_m)
                return copy.deepcopy(rec_m)

            # Regular quote / tick ingestion (RC6-V06):
            # - NEVER let a bookTicker/midpoint tick overwrite genuine mark or refresh mark_observation_ms!
            # - Distinguish genuine BBO (explicit bid & ask) from last-only observations.
            has_bbo = (bid is not None and ask is not None)
            eff_bbo_gen = bool(has_bbo)
            eff_bid = float(bid) if has_bbo else (float(existing['bid']) if (existing and existing.get('bbo_genuine') and existing.get('bid') is not None) else None)
            eff_ask = float(ask) if has_bbo else (float(existing['ask']) if (existing and existing.get('bbo_genuine') and existing.get('ask') is not None) else None)
            if not has_bbo and existing and existing.get('bbo_genuine'):
                eff_bbo_gen = True
                eff_bbo_obs = existing.get('bbo_observation_ms')
                eff_bbo_avail = existing.get('bbo_available_ms')
                eff_bbo_src = existing.get('bbo_source')
            elif has_bbo:
                eff_bbo_obs = obs
                eff_bbo_avail = avail
                eff_bbo_src = src_name
            else:
                eff_bbo_obs = None
                eff_bbo_avail = None
                eff_bbo_src = None

            if mark is not None:
                eff_mark: Optional[float] = float(mark)
                eff_mark_gen = True
                eff_mark_obs: Optional[int] = obs
                eff_mark_avail: Optional[int] = avail
                eff_mark_src: Optional[str] = src_name
            elif existing and existing.get('mark') is not None:
                eff_mark = float(existing['mark'])
                eff_mark_gen = bool(existing.get('mark_genuine', True))
                eff_mark_obs = existing.get('mark_observation_ms')
                eff_mark_avail = existing.get('mark_available_ms')
                eff_mark_src = existing.get('mark_source')
            else:
                eff_mark = None
                eff_mark_gen = False
                eff_mark_obs = None
                eff_mark_avail = None
                eff_mark_src = None

            if index is not None:
                eff_index: Optional[float] = float(index)
                eff_idx_obs: Optional[int] = obs
                eff_idx_avail: Optional[int] = avail
                eff_idx_src: Optional[str] = src_name
            elif existing and existing.get('index') is not None:
                eff_index = float(existing['index'])
                eff_idx_obs = existing.get('index_observation_ms')
                eff_idx_avail = existing.get('index_available_ms')
                eff_idx_src = existing.get('index_source')
            else:
                eff_index = None
                eff_idx_obs = None
                eff_idx_avail = None
                eff_idx_src = None

            src_low = src_name.lower()
            last_basis = 'bbo_mid' if has_bbo else ('mini_ticker_last' if 'miniticker' in src_low else 'explicit_last')
            rec = {
                'symbol': symbol,
                'last': float(last),
                'last_source': src_name,
                'last_price_basis': last_basis,
                'last_observation_ms': obs,
                'last_available_ms': avail,
                'bbo_stale_overridden': False,
                'bid': eff_bid,
                'ask': eff_ask,
                'bbo_genuine': eff_bbo_gen,
                'bbo_observation_ms': eff_bbo_obs,
                'bbo_available_ms': eff_bbo_avail,
                'bbo_source': eff_bbo_src,
                'mark': eff_mark,
                'mark_genuine': eff_mark_gen,
                'mark_observation_ms': eff_mark_obs,
                'mark_available_ms': eff_mark_avail,
                'mark_source': eff_mark_src,
                'index': eff_index,
                'index_observation_ms': eff_idx_obs,
                'index_available_ms': eff_idx_avail,
                'index_source': eff_idx_src,
                'ts_ms': obs,
                'observation_end_ms': obs,
                'available_ms': avail,
                'delivery_latency_ms': tmeta['delivery_latency_ms'],
                'clock_inconsistent': tmeta['clock_inconsistent'],
                'evidence_kind': 'executed_bar' if (isinstance(bar, dict) and bar.get('evidence_kind') != 'quote_only') else 'quote_only',
                'source_lineage': copy.deepcopy(source_lineage or {'source': src_name, 'symbol': symbol}),
                'bar': copy.deepcopy(bar) if bar else None,
            }
            # Chronological guard (S2-03 + RC6-V06): never let a delayed quote overwrite a newer snapshot!
            if existing is None or obs >= int(existing['observation_end_ms']):
                self._live_ticks[symbol] = rec
            else:
                # Streams are independent. A quote can follow a newer mark
                # frame on arrival and still advance its own observation.
                if has_bbo and obs >= int(existing.get('bbo_observation_ms') or 0):
                    existing.update(
                        bid=float(bid), ask=float(ask), bbo_genuine=True,
                        bbo_observation_ms=obs, bbo_available_ms=avail, bbo_source=src_name,
                    )
                if (
                    not has_bbo and existing.get('last_price_basis') == 'mark_reference'
                    and obs >= int(existing['observation_end_ms']) - 5_000 and avail - obs <= 5_000
                ):
                    existing.update(
                        last=float(last), last_price_basis=last_basis, last_source=src_name,
                        last_observation_ms=obs, last_available_ms=avail,
                    )
                if mark is not None and obs >= int(existing.get('mark_observation_ms') or 0):
                    existing['mark'] = float(mark)
                    existing['mark_genuine'] = True
                    existing['mark_observation_ms'] = obs
                    existing['mark_available_ms'] = avail
                    existing['mark_source'] = src_name
                if index is not None and obs >= int(existing.get('index_observation_ms') or 0):
                    existing['index'] = float(index)
                    existing['index_observation_ms'] = obs
                    existing['index_available_ms'] = avail
                    existing['index_source'] = src_name
            hist = self._tick_history.setdefault(symbol, [])
            replaced = False
            for idx_h, hrec in enumerate(hist):
                if hrec['observation_end_ms'] == obs:
                    if avail >= int(hrec['available_ms']):
                        hist[idx_h] = rec
                    replaced = True
                    break
            if not replaced:
                hist.append(rec)
                hist.sort(key=lambda r: int(r['observation_end_ms']))
                if len(hist) > 32:
                    del hist[:-32]
        # Mirror explicit executed bars into the independent per-(symbol, lane) bar history so
        # subsequent quote-only ticks NEVER overwrite or evict executed-bar evidence.
        if isinstance(bar, dict) and bar.get('evidence_kind') != 'quote_only' and bar.get('h') is not None and bar.get('l') is not None:
            b_lane = str(bar.get('lane') or '1m')
            b_open = int(bar['t']) if bar.get('t') is not None else max(0, obs - 60_000)
            b_close = int(bar['ct']) if bar.get('ct') is not None else obs
            self.ingest_bar(
                symbol, b_lane,
                open_time_ms=b_open, close_time_ms=b_close,
                o=float(bar.get('o', last)), h=float(bar['h']), l=float(bar['l']), c=float(bar.get('c', last)),
                v=float(bar.get('v') or 0.0), qv=float(bar.get('qv') or 0.0),
                tb=(float(bar['tb']) if bar.get('tb') is not None else None),
                tq=(float(bar['tq']) if bar.get('tq') is not None else None),
                trade_count=(int(bar['tc']) if bar.get('tc') is not None else None),
                closed=bool(bar.get('closed', True)),
                observation_ms=obs, available_ms=avail,
                source_lineage=source_lineage or {'source': 'tick_attached_bar', 'symbol': symbol, 'lane': b_lane},
            )
        return rec

    def ingest_l2_book(
        self,
        symbol: str,
        book: Dict[str, Any],
        *,
        observation_ms: Optional[int] = None,
        available_ms: Optional[int] = None,
        source_lineage: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = store_mod._now_ms()
        ev = book.get('E', book.get('T')) if isinstance(book, dict) else None
        obs = int(observation_ms) if observation_ms is not None else (int(ev) if type(ev) is int and ev > 0 else now)
        avail = int(available_ms) if available_ms is not None else now
        tmeta = se.timing(obs, avail, decision_ms=avail, now_ms=avail)
        if not isinstance(book, dict):
            return
        lineage = source_lineage or {'source': 'native_public_orderbook', 'symbol': symbol}
        if lineage.get('symbol') != symbol:
            return
        with self._lock:
            existing = self._l2_books.get(symbol)
            if existing is not None and (obs, avail) < (existing['observation_end_ms'], existing['available_ms']):
                return
            self._l2_books[symbol] = {
                'book': copy.deepcopy(book),
                'observation_sha256': _readiness_plan_digest({'book': book, 'observation_ms': obs,
                                                             'available_ms': avail, 'source_lineage': lineage}),
                'observation_end_ms': obs,
                'available_ms': avail,
                'delivery_latency_ms': tmeta['delivery_latency_ms'],
                'clock_inconsistent': tmeta['clock_inconsistent'],
                'source_lineage': copy.deepcopy(lineage),
            }

    def _replace_funding_info(self, intervals: Dict[str, int], fetched_ms: int, *, ttl_ms: int) -> bool:
        with self._lock:
            if self._funding_info_fetched_ms is not None and fetched_ms < self._funding_info_fetched_ms:
                return False
            self._funding_info = intervals
            self._funding_info_fetched_ms = fetched_ms
            self._funding_info_ttl_ms = ttl_ms
            return True

    def ingest_funding_info(self, records: Iterable[Dict[str, Any]], *, fetched_ms: Optional[int] = None) -> int:
        """Ingest a complete snapshot of adjusted cadences."""
        from comp01_core import funding_info_snapshot
        intervals = funding_info_snapshot(list(records))
        now = store_mod._now_ms() if fetched_ms is None else int(fetched_ms)
        if intervals is None or not self._replace_funding_info(intervals, now, ttl_ms=12 * 3_600_000):
            return 0
        return len(intervals)

    def _load_funding_info_cache(self) -> None:
        import market_cache as mc
        from comp01_core import funding_interval_hours
        candidates = [self.funding_info_cache_path]
        if self.market_cache_path is not None:
            candidates.append(self.market_cache_path.parent / 'funding_info_cache.json')
        for path in set(candidates) - {None}:
            cached = mc.read_cached_json_with_ttl(path, ttl_s=12 * 3600)
            if not cached or not isinstance(cached.get('payload'), dict):
                continue
            payload = cached['payload']
            intervals = payload.get('funding_info', payload)
            if not isinstance(intervals, dict):
                continue
            converted = {sym: funding_interval_hours(value) for sym, value in intervals.items()}
            if any(v is None for v in converted.values()):
                continue
            self._replace_funding_info(converted, cached['fetched_ms'], ttl_ms=int(cached['ttl_s'] * 1000))

    def _save_funding_info_cache(self, *, ttl_s: int = 6 * 3600) -> None:
        p = self.funding_info_cache_path
        if p is None:
            return
        try:
            import market_cache as _mc
            with self._lock:
                payload = {'funding_info': dict(self._funding_info)}
                fetched = self._funding_info_fetched_ms
            _mc.write_cached_json(
                p, payload, fetched_ms=fetched, ttl_s=ttl_s,
                source='binance_fapi_fundingInfo', cache_key='funding_info',
            )
        except Exception:
            pass

    def read_compatible_history(
        self, symbol: str, lane: str, *, max_end_ms: Optional[int] = None, limit: int = 500,
    ) -> Dict[str, Any]:
        """RC5 §32 / RC5-F04: Bounded read-only reuse of compatible closed history from `market_cache_v2.sqlite`.

        Matches `market_cache.read_compatible_bars()`'s canonical short-key schema
        (`t, ct, o, h, l, c, v, qv, tb, tq, tc, source`), validates every bar explicitly,
        calls `ingest_bar()` with keyword arguments, and distinguishes requested/retrieved/
        validated/ingested/duplicate/rejected counts. Never reports 'ok' when retrieved > 0
        but zero usable bars entered the hub.
        """
        import math as _m
        req_limit = max(1, int(limit))
        base = {
            'requested': req_limit, 'retrieved': 0, 'validated': 0, 'ingested': 0,
            'duplicates': 0, 'rejected': 0, 'rejected_reasons': [], 'missing_intervals': [],
            'bar_count': 0, 'rows': [], 'source': 'market_cache_v2',
        }
        if self.market_cache_path is None:
            return {**base, 'status': 'missing', 'reason': 'market_cache_path_not_configured'}
        try:
            import market_cache as _mc
            res = _mc.read_compatible_bars(
                self.market_cache_path, str(symbol), str(lane),
                max_end_ms=max_end_ms, limit=req_limit,
            )
        except Exception as exc:
            return {**base, 'status': 'error', 'reason': str(exc)[:160]}
        st = res.get('status')
        raw_rows = list(res.get('rows') or ())
        out = {**base, **{k: v for k, v in res.items() if k not in ('rows', 'bar_count', 'status')},
               'requested': req_limit, 'retrieved': len(raw_rows), 'status': st, 'rows': raw_rows}
        if st != 'ok' or not raw_rows:
            return out

        def _fin(val: Any) -> Optional[float]:
            if isinstance(val, bool) or val is None:
                return None
            try:
                f = float(val)
                return f if _m.isfinite(f) else None
            except (TypeError, ValueError):
                return None

        lane_ms = int(ws1.LANES.get(str(lane), 0))
        existing_ts = {int(b['t']) for b in self.bar_history(str(symbol), str(lane), closed_only=True)}
        prev_t: Optional[int] = None
        validated = ingested = duplicates = rejected = 0
        reasons: List[str] = []
        missing_intervals: List[List[int]] = []
        for r in raw_rows:
            if not isinstance(r, dict):
                rejected += 1
                reasons.append('non_dict_row')
                continue
            ot_raw = r.get('t') if 't' in r else r.get('open_time_ms')
            ct_raw = r.get('ct') if 'ct' in r else r.get('close_time_ms')
            o_v = _fin(r.get('o') if 'o' in r else r.get('open'))
            h_v = _fin(r.get('h') if 'h' in r else r.get('high'))
            l_v = _fin(r.get('l') if 'l' in r else r.get('low'))
            c_v = _fin(r.get('c') if 'c' in r else r.get('close'))
            v_v = _fin(r.get('v') if 'v' in r else r.get('volume'))
            qv_v = _fin(r.get('qv') if 'qv' in r else r.get('quote_volume'))
            tb_v = _fin(r.get('tb') if 'tb' in r else r.get('taker_buy_base'))
            tq_v = _fin(r.get('tq') if 'tq' in r else r.get('taker_buy_quote'))
            tc_raw = r.get('tc') if 'tc' in r else r.get('trade_count')
            if (ot_raw is None or ct_raw is None or o_v is None or h_v is None or l_v is None or c_v is None
                    or o_v <= 0 or h_v <= 0 or l_v <= 0 or c_v <= 0 or h_v < l_v):
                rejected += 1
                reasons.append(f'invalid_ohlc_or_ts:{ot_raw}')
                continue
            try:
                ot, ct = int(ot_raw), int(ct_raw)
            except (TypeError, ValueError):
                rejected += 1
                reasons.append('non_integer_ts')
                continue
            if ct < ot or (max_end_ms is not None and ct > int(max_end_ms)):
                rejected += 1
                reasons.append(f'ts_out_of_bounds:{ot}-{ct}')
                continue
            if prev_t is not None and lane_ms > 0 and (ot - prev_t) > lane_ms:
                missing_intervals.append([prev_t + lane_ms, ot - 1])
            prev_t = ot
            validated += 1
            if ot in existing_ts:
                duplicates += 1
                continue
            self.ingest_bar(
                str(symbol), str(lane),
                open_time_ms=ot, close_time_ms=ct,
                o=o_v, h=h_v, l=l_v, c=c_v,
                v=(0.0 if v_v is None else v_v),
                qv=(0.0 if qv_v is None else qv_v),
                tb=tb_v, tq=tq_v,
                trade_count=(int(tc_raw) if isinstance(tc_raw, int) and not isinstance(tc_raw, bool) else None),
                closed=True, observation_ms=ct, available_ms=ct,
                source_lineage={'source': 'market_cache_v2_readonly', 'bar_source': r.get('source', 'native')},
            )
            existing_ts.add(ot)
            ingested += 1
        out.update(
            validated=validated, ingested=ingested, duplicates=duplicates,
            rejected=rejected, rejected_reasons=reasons[:20],
            missing_intervals=missing_intervals[:20], bar_count=ingested + duplicates,
        )
        if len(raw_rows) > 0 and ingested == 0 and duplicates == 0:
            out['status'] = 'incompatible'
            out['reason'] = 'no_valid_bars_ingested'
        return out

    def refresh_funding_info(self, *, now_ms: Optional[int] = None, max_age_ms: int = 12 * 3_600_000, force: bool = False, priority: str = 'normal') -> bool:
        """Fetch `/fapi/v1/fundingInfo` with restart-safe disk cache & exponential failure backoff (RC6-V03)."""
        if self.native_client is None:
            return False
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if (not force) and self._funding_info_fetched_ms is not None and 0 <= now - self._funding_info_fetched_ms < min(max_age_ms, self._funding_info_ttl_ms):
                return False
            if (not force) and self._funding_info_next_retry_ms > 0 and now < self._funding_info_next_retry_ms:
                return False
            self._funding_info_last_attempt_ms = now
        from comp01_core import funding_info_snapshot
        try:
            raw = self._native_get('/fapi/v1/fundingInfo', {}, tag='c05_funding_info', priority=priority, ts_ms=now)
            completed = store_mod._now_ms() if now_ms is None else int(now_ms)
            intervals = funding_info_snapshot(raw)
            self._sync_native_bandwidth(ts_ms=completed, note='c05_funding_info', transport='rest')
            if intervals is not None and self._replace_funding_info(intervals, completed, ttl_ms=max_age_ms):
                with self._lock:
                    self._funding_info_fail_count = 0
                    self._funding_info_next_retry_ms = 0
                self._save_funding_info_cache(ttl_s=max(1, int(max_age_ms // 1000)))
                return True
        except Exception:
            pass
        with self._lock:
            self._funding_info_fail_count += 1
            backoff_ms = min(600_000, 30_000 * (2 ** min(self._funding_info_fail_count - 1, 5)))
            completed = store_mod._now_ms() if now_ms is None else int(now_ms)
            self._funding_info_next_retry_ms = completed + backoff_ms
        return False

    def ingest_funding_rate_history(self, symbol: str, records: Iterable[Dict[str, Any]]) -> Optional[float]:
        """Infer symbol funding cadence from consecutive settled `/fapi/v1/fundingRate` timestamps."""
        ts_list = sorted({int(r['fundingTime']) for r in (records or ()) if isinstance(r, dict) and r.get('fundingTime') is not None})
        if len(ts_list) < 2:
            return None
        diffs_h = [round((ts_list[i] - ts_list[i - 1]) / 3_600_000.0, 4) for i in range(1, len(ts_list)) if ts_list[i] > ts_list[i - 1]]
        if not diffs_h:
            return None
        cand = diffs_h[-1]
        if cand in (1.0, 2.0, 4.0, 8.0, 12.0, 24.0):
            with self._lock:
                self._funding_inferred[str(symbol)] = cand
            return cand
        return None

    def funding_cadence(self, symbol: str, *, allow_documented_exchange_default: bool = False,
                        now_ms: Optional[int] = None) -> Tuple[Optional[float], str]:
        """Resolve funding cadence aligned with C03 (S4-04): NEVER silently default omitted symbols to 8h!

        Distinguishes:
        - `verified_from_fundingInfo`: explicitly present in `/fapi/v1/fundingInfo`.
        - `inferred_from_fundingRate_history`: inferred from consecutive settled timestamps.
        - `unverified_omitted_from_fundingInfo`: `fundingInfo` fetched but symbol omitted (cadence=None unless explicit default opt-in).
        - `documented_exchange_default_unverified`: 8h ONLY when caller explicitly passes `allow_documented_exchange_default=True`.
        - `unknown_fundingInfo_not_fetched`: `fundingInfo` not yet retrieved.
        """
        with self._lock:
            fetched = self._funding_info_fetched_ms
            now = store_mod._now_ms() if now_ms is None else int(now_ms)
            current = fetched is not None and 0 <= now - fetched <= self._funding_info_ttl_ms
            if symbol in self._funding_info and current:
                return (self._funding_info[symbol], 'verified_from_fundingInfo')
            if symbol in self._funding_inferred:
                return (self._funding_inferred[symbol], 'inferred_from_fundingRate_history')
            if fetched is not None:
                if not current:
                    return (None, 'unverified_stale_fundingInfo')
                if allow_documented_exchange_default:
                    return (8.0, 'documented_exchange_default_unverified')
                return (None, 'unverified_omitted_from_fundingInfo')
        return (None, 'unknown_fundingInfo_not_fetched')

    def ingest_funding_snapshot(
        self,
        symbol: str,
        *,
        last_funding_rate: float,
        mark_price: Optional[float],
        next_funding_time_ms: int,
        index_price: Optional[float] = None,
        cadence_hours: Optional[float] = None,
        cadence_source: Optional[str] = None,
        observation_ms: Optional[int] = None,
        available_ms: Optional[int] = None,
    ) -> bool:
        now = store_mod._now_ms()
        obs = now if observation_ms is None else int(observation_ms)
        avail = now if available_ms is None else int(available_ms)
        if not math.isfinite(last_funding_rate) or not 0 < obs <= avail or next_funding_time_ms <= obs:
            return False
        if cadence_hours is not None:
            cad_val: Optional[float] = float(cadence_hours)
            cad_src = cadence_source or 'supplied'
        else:
            cad_val, cad_src = self.funding_cadence(symbol, now_ms=avail)
        with self._lock:
            existing = self._funding_state.get(symbol)
            if obs > avail or (existing is not None and obs < int(existing['observation_end_ms'])):
                return False
            self._funding_state[symbol] = {
                'symbol': symbol,
                'rate_pct': float(last_funding_rate) * 100.0,
                'mark_price': self._rest_field_number(mark_price, positive=True),
                'index_price': float(index_price) if index_price is not None else None,
                'next_funding_time_ms': int(next_funding_time_ms),
                'cadence_hours': cad_val,
                'cadence_source': cad_src,
                'cadence_verified': cad_src == 'verified_from_fundingInfo',
                'observation_end_ms': obs,
                'available_ms': avail,
                'settlement_status': 'estimated',
            }
            return True

    def ingest_oi_snapshot(
        self,
        symbol: str,
        *,
        open_interest_qty: float,
        mark_price: Optional[float] = None,
        observation_ms: Optional[int] = None,
        available_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        now = store_mod._now_ms()
        obs = now if observation_ms is None else int(observation_ms)
        avail = now if available_ms is None else int(available_ms)
        tmeta = se.timing(obs, avail, decision_ms=avail, now_ms=avail)
        qty = float(open_interest_qty)
        tk = self.latest_tick(symbol)
        mp = float(mark_price) if mark_price is not None else (float(tk['mark']) if tk and tk.get('mark') else None)
        rec = {
            'symbol': str(symbol),
            'oi_quantity': qty,
            'oi_usd': round(qty * mp, 6) if (mp is not None and mp > 0) else None,
            'observation_end_ms': obs,
            'available_ms': avail,
            'delivery_latency_ms': tmeta['delivery_latency_ms'],
            'clock_inconsistent': tmeta['clock_inconsistent'],
        }
        with self._lock:
            existing = self._oi_snapshots.get(str(symbol))
            if existing is None or obs >= int(existing['observation_end_ms']):
                self._oi_snapshots[str(symbol)] = rec
        return copy.deepcopy(rec)

    def latest_oi(self, symbol: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._oi_snapshots.get(str(symbol))
            return copy.deepcopy(r) if r else None

    def ingest_oi_period(
        self,
        symbol: str,
        lane: str,
        *,
        timestamp_ms: int,
        sum_open_interest: float,
        sum_open_interest_value: Optional[float] = None,
        available_ms: Optional[int] = None,
        source_lineage: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        obs = int(timestamp_ms)
        avail = store_mod._now_ms() if available_ms is None else int(available_ms)
        tmeta = se.timing(obs, avail, decision_ms=avail, now_ms=avail)
        rec = {
            'symbol': str(symbol),
            'lane': str(lane),
            't': obs,
            'observation_end_ms': obs,
            'available_ms': avail,
            'oi_quantity': float(sum_open_interest),
            'oi_usd': float(sum_open_interest_value) if sum_open_interest_value is not None else None,
            'delivery_latency_ms': tmeta['delivery_latency_ms'],
            'clock_inconsistent': tmeta['clock_inconsistent'],
            'source_lineage': copy.deepcopy(source_lineage),
        }
        key = (str(symbol), str(lane))
        with self._lock:
            hist = self._oi_periods.setdefault(key, [])
            replaced = False
            for idx, ex in enumerate(hist):
                if ex['t'] == obs:
                    if avail >= int(ex['available_ms']):
                        hist[idx] = rec
                    replaced = True
                    break
            if not replaced:
                hist.append(rec)
                hist.sort(key=lambda r: int(r['t']))
                if len(hist) > self._bar_max_len:
                    del hist[:-self._bar_max_len]
        return copy.deepcopy(rec)

    def oi_period_history(self, symbol: str, lane: str) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(list(self._oi_periods.get((str(symbol), str(lane))) or ()))

    def poll_native_oi(self, symbols: Iterable[str], *, now_ms: Optional[int] = None, priority: str = 'normal') -> Dict[str, Any]:
        """Selective `/fapi/v1/openInterest` snapshot polling ONLY for strategies requesting OI."""
        if self.native_client is None and self.oi_cache is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        updated, errors = [], []
        for sym in sorted({str(s) for s in symbols if s}):
            try:
                eff_now = store_mod._now_ms() if now_ms is None else int(now_ms)
                if self.oi_cache is not None:
                    try:
                        _lr = self.oi_cache.get_live_snapshot(sym, max_age_ms=30_000, as_of_ms=eff_now)
                        if _lr is not None:
                            self.ingest_oi_snapshot(
                                sym,
                                open_interest_qty=float(_lr['open_interest_dec']),
                                observation_ms=int(_lr['exchange_time_ms']),
                                available_ms=int(_lr['fetched_ms']),
                            )
                            updated.append(sym)
                            continue
                    except Exception:
                        pass
                if self.native_client is None:
                    errors.append({'symbol': sym, 'endpoint': '/fapi/v1/openInterest', 'error': 'native_client_not_configured'})
                    continue
                raw = self._native_get('/fapi/v1/openInterest', {'symbol': sym}, tag=f'c05_oi_{sym}', priority=priority)
                avail = store_mod._now_ms() if now_ms is None else int(now_ms)
                obs = int(raw['time']) if type(raw.get('time')) is int and raw['time'] > 0 else avail
                self.ingest_oi_snapshot(sym, open_interest_qty=float(raw['openInterest']), observation_ms=obs, available_ms=avail)
                if self.oi_cache is not None:
                    try:
                        self.oi_cache.store_live_snapshot(sym, {'symbol': sym, 'openInterest': str(raw['openInterest']), 'time': obs}, fetched_ms=avail)
                    except Exception:
                        pass
                updated.append(sym)
            except Exception as exc:
                errors.append({'symbol': sym, 'endpoint': '/fapi/v1/openInterest', 'error': str(exc)[:160]})
        delta_b = self._sync_native_bandwidth(ts_ms=now_ms, note='c05_rest_oi')
        return {'ok': bool(updated) or not symbols, 'updated': updated, 'errors': errors, 'bytes_recorded': delta_b}

    def poll_native_oi_hist(self, symbol: str, lane: str, *, limit: int = 30, now_ms: Optional[int] = None, priority: str = 'normal') -> Dict[str, Any]:
        """Selective `/futures/data/openInterestHist` acquisition ONLY for strategies declaring `math.oi_change_fraction`."""
        eff_now = store_mod._now_ms() if now_ms is None else int(now_ms)
        req_lim = min(500, max(2, int(limit)))
        if self.oi_cache is not None:
            try:
                _q = self.oi_cache.query_history(str(symbol), str(lane), as_of_ms=eff_now, limit=req_lim, now_ms=eff_now)
                if _q.get('status') == 'ok' and len(_q.get('rows') or ()) >= req_lim:
                    cnt_c = 0
                    for row in _q['rows']:
                        self.ingest_oi_period(
                            symbol, lane,
                            timestamp_ms=int(row['bar_end_ms']),
                            sum_open_interest=float(row['sumOpenInterest']),
                            sum_open_interest_value=(float(row['sumOpenInterestValue']) if row.get('sumOpenInterestValue') is not None else None),
                            available_ms=int(row['available_ms']),
                            source_lineage={'source': 'binance_open_interest_history_cache', 'symbol': symbol},
                        )
                        cnt_c += 1
                    return {'ok': True, 'symbol': symbol, 'lane': lane, 'count': cnt_c, 'from_cache': True}
            except Exception:
                pass
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'count': 0}
        try:
            raw = self._native_get(
                '/futures/data/openInterestHist',
                {'symbol': str(symbol), 'period': str(lane), 'limit': req_lim},
                tag=f'c05_oih_{symbol}_{lane}',
                priority=priority,
            )
            avail = store_mod._now_ms() if now_ms is None else int(now_ms)
            cnt = 0
            if isinstance(raw, list):
                if self.oi_cache is not None:
                    try:
                        self.oi_cache.store_hist_rows(str(symbol), str(lane), raw, fetched_ms=avail)
                    except Exception:
                        pass
                for row in raw:
                    if not isinstance(row, dict) or row.get('timestamp') is None or row.get('sumOpenInterest') is None:
                        continue
                    self.ingest_oi_period(
                        symbol, lane,
                        timestamp_ms=int(row['timestamp']),
                        sum_open_interest=float(row['sumOpenInterest']),
                        sum_open_interest_value=(float(row['sumOpenInterestValue']) if row.get('sumOpenInterestValue') is not None else None),
                        available_ms=avail,
                        source_lineage={'source': 'binance_open_interest_history', 'symbol': symbol},
                    )
                    cnt += 1
            self._sync_native_bandwidth(ts_ms=avail, note=f'c05_rest_oih_{lane}')
            return {'ok': True, 'symbol': symbol, 'lane': lane, 'count': cnt, 'from_cache': False}
        except Exception as exc:
            return {'ok': False, 'symbol': symbol, 'lane': lane, 'error': str(exc)[:160]}

    def latest_funding(self, symbol: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            f = self._funding_state.get(symbol)
            return copy.deepcopy(f) if f else None

    def fetch_settled_funding(self, symbol, boundaries, *, now_ms=None):
        """Use the settled funding endpoint for known due boundaries only."""
        wanted = set(sorted(boundaries)[:100])
        if not wanted:
            return []
        start = store_mod._now_ms() if now_ms is None else now_ms
        path = '/fapi/v1/fundingRate'
        try:
            rows = self._native_get(path, {'symbol': symbol, 'startTime': min(wanted),
                                          'endTime': max(wanted), 'limit': 100},
                                    tag='c05_settled_funding', ts_ms=start)
            completed = store_mod._now_ms() if now_ms is None else now_ms
            if not isinstance(rows, list):
                raise ValueError('invalid_settled_funding_payload')
            results = []
            for row in rows:
                if not isinstance(row, dict) or row.get('symbol') != symbol:
                    continue
                boundary = row.get('fundingTime')
                rate = self._rest_field_number(row.get('fundingRate'))
                mark = self._rest_field_number(row.get('markPrice'), positive=True)
                if type(boundary) is int and boundary in wanted and rate is not None and mark is not None:
                    results.append({'settlement_ts_ms': boundary, 'rate_pct': rate * 100.0,
                                    'mark_price': mark, 'available_ms': completed,
                                    'source': 'binance_fapi_fundingRate'})
            return results
        finally:
            self._sync_native_bandwidth(ts_ms=now_ms, note='c05_settled_funding')

    def ingest_v4_metrics(
        self,
        symbol: str,
        lane: str,
        values: Dict[str, Any],
        *,
        available_ms: int,
        observation_end_ms: Optional[int] = None,
        window_ms: Optional[int] = None,
        quality: str = 'complete',
        source_lineage: Optional[Dict[str, Any]] = None,
    ) -> None:
        obs = int(available_ms) if observation_end_ms is None else int(observation_end_ms)
        avail = int(available_ms)
        vkeys = set(values.keys()) if isinstance(values, dict) else set()
        has_prof_keys = bool(vkeys & {'profile_poc', 'profile_vah', 'profile_val', 'lvn_proximity_bps', 'imbalance_net', 'low_extreme_delta_fraction', 'high_extreme_delta_fraction'})
        has_flow_keys = bool(vkeys & {'flow_delta_fraction', 'delta_displacement', 'flow_breadth'})
        if str(lane) in ('15m', '30m', '1h', '4h') and has_flow_keys and not has_prof_keys:
            norm_lane = 'flow'
        else:
            norm_lane = self._V4_LANE_ALIAS.get(str(lane), str(lane))
        eff_win = int(window_ms) if window_ms is not None else self._V4_TF_WINDOW_MS.get(str(lane))
        tmeta = se.timing(obs, avail, decision_ms=avail, now_ms=avail)
        rec = {
            'symbol': symbol,
            'lane': norm_lane,
            'requested_lane': str(lane),
            'window_ms': eff_win,
            'values': copy.deepcopy(values),
            'observation_end_ms': obs,
            'available_ms': avail,
            'delivery_latency_ms': tmeta['delivery_latency_ms'],
            'clock_inconsistent': tmeta['clock_inconsistent'],
            'quality': quality,
            'source_lineage': copy.deepcopy(source_lineage or {'source': 'collector_v4', 'symbol': symbol, 'lane': norm_lane, 'window_ms': eff_win}),
        }
        with self._lock:
            if eff_win is not None:
                wk = (symbol, norm_lane, int(eff_win))
                exw = self._v4_window_metrics.get(wk)
                if exw is None or obs >= int(exw['observation_end_ms']):
                    self._v4_window_metrics[wk] = rec
                whist = self._v4_window_history.setdefault(wk, [])
                wrep = False
                for idx_w, wrec in enumerate(whist):
                    if wrec['observation_end_ms'] == obs:
                        if avail >= int(wrec['available_ms']):
                            whist[idx_w] = rec
                        wrep = True
                        break
                if not wrep:
                    whist.append(rec)
                    whist.sort(key=lambda r: int(r['observation_end_ms']))
                    if len(whist) > 16:
                        del whist[:-16]
            existing = self._v4_metrics.get((symbol, norm_lane))
            if existing is None or obs >= int(existing['observation_end_ms']):
                # Only update legacy generic slot when window_ms matches default or no window specified,
                # so a 1h snapshot never silently overwrites a 5m generic slot (and vice versa when tagged).
                if eff_win is None or existing is None or existing.get('window_ms') in (None, eff_win):
                    self._v4_metrics[(symbol, norm_lane)] = rec
            if lane != norm_lane:
                ex_alias = self._v4_metrics.get((symbol, str(lane)))
                if ex_alias is None or obs >= int(ex_alias['observation_end_ms']):
                    self._v4_metrics[(symbol, str(lane))] = rec
            hist = self._v4_history.setdefault((symbol, norm_lane), [])
            replaced = False
            for idx_h, hrec in enumerate(hist):
                if hrec['observation_end_ms'] == obs and hrec.get('window_ms') == eff_win:
                    if avail >= int(hrec['available_ms']):
                        hist[idx_h] = rec
                    replaced = True
                    break
            if not replaced:
                hist.append(rec)
                hist.sort(key=lambda r: int(r['observation_end_ms']))
                if len(hist) > 32:
                    del hist[:-32]

    _V4_LANE_MS = {'benchmark': 60_000, 'flow': 300_000, 'profile': 900_000, 'focus': 60_000, 'daily': 86_400_000}
    _V4_TF_WINDOW_MS = {
        '1m': 60_000, '5m': 300_000, '15m': 900_000, '30m': 1_800_000,
        '1h': 3_600_000, '4h': 14_400_000, '1d': 86_400_000,
    }
    _V4_LANE_DEFAULT_WINDOW_MS = {
        'benchmark': 900_000, 'flow': 3_600_000, 'profile': 3_600_000, 'daily': 14 * 86_400_000, 'focus': 900_000,
    }

    @classmethod
    def resolve_v4_lane_and_window(
        cls, lane: Optional[str], *, capability: Optional[str] = None, params: Optional[Dict[str, Any]] = None,
        default_window_ms: Optional[int] = None,
    ) -> Tuple[str, int]:
        """Resolve canonical Collector V4 storage lane AND exact aggregation window_ms.

        Preserves timeframe intent: ``5m`` -> ``('flow', 300_000)``, NEVER silently
        collapsing ``5m`` into a 1-hour ``3_600_000`` rolling window!
        """
        lstr = str(lane or '').strip()
        cap = str(capability or '')
        is_prof_cap = ('profile' in cap or 'lvn' in cap or 'imbalance' in cap or 'extreme' in cap)
        if not lstr:
            norm = 'profile' if is_prof_cap else 'flow'
        elif lstr in ('flow', 'profile', 'benchmark', 'daily', 'focus'):
            norm = lstr
        elif lstr in ('1m', 'benchmark'):
            norm = 'benchmark'
        elif lstr in ('1d', 'daily'):
            norm = 'daily'
        elif lstr in ('15m', '30m', '1h', '4h') and is_prof_cap:
            norm = 'profile'
        elif lstr == '15m' and not cap:
            norm = 'profile'
        elif lstr in ('5m', '15m', '30m', '1h', '4h'):
            norm = 'flow'
        else:
            norm = cls._V4_LANE_ALIAS.get(lstr, lstr)
        p = params or {}
        explicit_win = p.get('window_ms') if p.get('window_ms') is not None else p.get('aggregation_window_ms')
        if type(explicit_win) is int and explicit_win > 0:
            return (norm, explicit_win)
        if lstr in cls._V4_TF_WINDOW_MS:
            return (norm, cls._V4_TF_WINDOW_MS[lstr])
        if default_window_ms is not None and int(default_window_ms) > 0:
            return (norm, int(default_window_ms))
        return (norm, cls._V4_LANE_DEFAULT_WINDOW_MS.get(norm, 3_600_000))

    def read_v4_live_card(
        self, symbol: str, lane: str, start_ms: int, end_ms: int, cutoff_ms: Optional[int] = None, *, now_ms: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """Short-lived WAL read from CollectorV4Reader (0 MB network; graceful on outage)."""
        with self._lock:
            if self._v4_outage or self.collector_v4_path is None:
                return None
            v4_path = self.collector_v4_path
        step = self._V4_LANE_MS.get(lane, 300_000)
        cut_raw = end_ms if cutoff_ms is None else min(end_ms, cutoff_ms)
        aligned_end = (int(cut_raw) // step) * step
        aligned_start = (int(start_ms) // step) * step
        if aligned_start >= aligned_end:
            aligned_start = aligned_end - step
        try:
            from collector_v4 import CollectorV4Reader
            cards = CollectorV4Reader(v4_path).summarize_window(
                scope=[symbol], lane=lane, start_ms=aligned_start, end_ms=aligned_end,
                cutoff_ms=aligned_end, now_ms=now_ms,
            )
            return cards[0] if cards else None
        except Exception:
            return None

    def refresh_v4_symbol(
        self,
        symbol: str,
        *,
        lanes: Optional[Iterable[str]] = None,
        now_ms: Optional[int] = None,
        window_ms: int = 3_600_000,
        requests: Optional[Iterable[Tuple[str, int]]] = None,
    ) -> Dict[str, Any]:
        """Populate hub V4 metrics across requested lanes and exact aggregation windows from live WAL cards.

        Supports:
        - ``requests=[('flow', 300_000), ('flow', 3_600_000)]`` (exact per-window acquisition)
        - ``lanes=['5m', 'profile']`` (timeframe aliases resolve to their exact window width, NOT 1h!)
        - legacy ``lanes=['flow', 'profile']`` (uses caller ``window_ms``)
        """
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        out: Dict[str, Any] = {'symbol': symbol, 'flow': None, 'profile': None, 'benchmark': None, 'daily': None, 'windows': {}}
        with self._lock:
            if self._v4_outage or self.collector_v4_path is None:
                return out
        plan_reqs: List[Tuple[str, int, str]] = []
        if requests is not None:
            for rq in requests:
                ln_raw, wm = rq[0], int(rq[1])
                norm, _ = self.resolve_v4_lane_and_window(ln_raw, default_window_ms=wm)
                plan_reqs.append((norm, wm, str(ln_raw)))
        else:
            for l_raw in (lanes or ('flow', 'profile')):
                norm, wm = self.resolve_v4_lane_and_window(l_raw, default_window_ms=window_ms)
                plan_reqs.append((norm, wm, str(l_raw)))
        seen_pairs = set()
        for ln, win, raw_label in plan_reqs:
            if ln not in ('flow', 'profile', 'benchmark', 'daily') or (ln, win) in seen_pairs:
                continue
            seen_pairs.add((ln, win))
            step = self._V4_LANE_MS[ln]
            # Try the latest sealed bucket; step back only for collector delivery lag (never silently widen window!).
            card = self.read_v4_live_card(symbol, ln, now - win, now, now, now_ms=now)
            if not (card and card.get('status') == 'evaluated' and card.get('availability_known')):
                card = self.read_v4_live_card(symbol, ln, now - win - step, now - step, now - step, now_ms=now)
            if not (card and card.get('status') == 'evaluated' and card.get('availability_known')):
                continue
            avail = int(card['availability_ms'])
            obs_end = int(card.get('observation_end_ms') or card.get('end_ms') or avail)
            vals: Dict[str, Any] = {}
            df = card.get('delta_fraction')
            if isinstance(df, (list, tuple)) and len(df) == 2 and df[1]:
                vals['flow_delta_fraction'] = round(float(df[0]) / float(df[1]), 8)
            if card.get('vwap_price_display') is not None:
                vals['vwap_price'] = float(card['vwap_price_display'])
            if isinstance(card.get('vwap_fraction'), (list, tuple)) and len(card['vwap_fraction']) == 2 and card.get('grid'):
                try:
                    ps, qs = int(card['grid'][0]), int(card['grid'][1])
                    vals['quote_volume'] = float(card['vwap_fraction'][0]) / (10 ** (ps + qs))
                except Exception:
                    pass
            ppd = card.get('profile_prices_display') or {}
            for k_src, k_dst in (('poc', 'profile_poc'), ('vah', 'profile_vah'), ('val', 'profile_val')):
                if ppd.get(k_src) is not None:
                    vals[k_dst] = float(ppd[k_src])
            tk = self.latest_tick(symbol)
            if tk and tk.get('last') and ppd.get('lvns'):
                try:
                    lpx = float(tk['last'])
                    dists = [abs(lpx - float(lv)) / lpx * 10_000.0 for lv in ppd['lvns'] if float(lv) > 0]
                    if dists:
                        vals['lvn_proximity_bps'] = round(min(dists), 4)
                except Exception:
                    pass
            if card.get('first_open_display') and card.get('last_close_display'):
                try:
                    import analytical_microstructure as _am
                    dd = _am.v4_delta_displacement(card, float(card['first_open_display']), float(card['last_close_display']))
                    if dd.get('status') == 'ok' and dd.get('delta_quote_per_pct_displacement') is not None:
                        vals['delta_displacement'] = float(dd['delta_quote_per_pct_displacement'])
                except Exception:
                    pass
            fp_sum = card.get('footprint_imbalance_summary') or {}
            if fp_sum.get('net_imbalance_count') is not None:
                vals['imbalance_net'] = float(fp_sum['net_imbalance_count'])
            ext_sum = card.get('extreme_aggression_summary') or {}
            if ext_sum.get('low_extreme_delta_fraction') is not None:
                vals['low_extreme_delta_fraction'] = float(ext_sum['low_extreme_delta_fraction'])
            if ext_sum.get('high_extreme_delta_fraction') is not None:
                vals['high_extreme_delta_fraction'] = float(ext_sum['high_extreme_delta_fraction'])
            lineage = {
                'source': 'collector_v4', 'lane': ln, 'requested_lane': raw_label, 'window_ms': win, 'symbol': symbol,
                'proof_sha256': card.get('proof_sha256'), 'gaps_in_window': card.get('gaps_in_window'),
                'availability_basis': card.get('availability_basis'), 'shard_health': card.get('shard_health'),
            }
            self.ingest_v4_metrics(
                symbol, raw_label if raw_label in self._V4_TF_WINDOW_MS else ln, vals,
                available_ms=avail, observation_end_ms=obs_end, window_ms=win,
                quality=str(card.get('quality') or 'unknown'), source_lineage=lineage,
            )
            entry = {'observation_end_ms': obs_end, 'available_ms': avail, 'window_ms': win, 'quality': card.get('quality'), 'values': vals, 'source_lineage': lineage}
            out['windows'][f'{ln}:{win}'] = entry
            if out.get(ln) is None:
                out[ln] = entry
        return out

    def _sync_native_bandwidth(
        self, *, ts_ms: Optional[int] = None, note: str = 'c05_native_poll',
        dedup_key: Optional[str] = None, transport: str = 'rest',
    ) -> int:
        """Record incremental measured bytes from native_client into DailyBandwidthLedger.

        When per-transfer hook accounting is attached on C03BoundedClient, each transfer
        is already recorded accurately at completion (eliminating delta misattribution).
        """
        if self._per_transfer_hook_attached:
            with self._lock:
                delta_h = self._hook_bytes_total - self._last_hook_bytes_reported
                self._last_hook_bytes_reported = self._hook_bytes_total
                return max(0, delta_h)
        if self.native_client is None or self._bw_ledger is None:
            return 0
        try:
            stats = self.native_client.stats() if callable(getattr(self.native_client, 'stats', None)) else {}
            cur_bytes = int(stats.get('response_bytes') or stats.get('bytes_rx_total') or 0)
            with self._lock:
                delta = cur_bytes - self._last_native_bytes_recorded
                if delta <= 0:
                    return 0
                self._last_native_bytes_recorded = cur_bytes
            eff_key = dedup_key or f'{note}:{ts_ms or store_mod._now_ms()}:{uuid.uuid4().hex[:12]}'
            try:
                self._bw_ledger.record_bytes(
                    'native', delta, ts_ms=ts_ms, bytes_basis='measured', note=note,
                    run_id=self.run_id, dedup_key=eff_key, transport=transport, component='c05_rest',
                )
            except TypeError:
                self._bw_ledger.record_bytes('native', delta, ts_ms=ts_ms, bytes_basis='measured', note=note)
            return delta
        except Exception:
            return 0

    def record_ws_bytes(
        self,
        byte_count: int = 0,
        *,
        bytes_tx: Optional[int] = None,
        ts_ms: Optional[int] = None,
        note: str = 'c05_ws_payload',
        symbol: Optional[str] = None,
        stream_kind: Optional[str] = None,
    ) -> None:
        """Accumulate WebSocket UTF-8 RX & control TX payload bytes with non-blocking background flushes (WP4.3)."""
        rx_val = int(byte_count) if (type(byte_count) is int and byte_count > 0) else None
        tx_val = int(bytes_tx) if (type(bytes_tx) is int and bytes_tx > 0) else None
        if rx_val is None and tx_val is None:
            return
        with self._lock:
            if rx_val is not None:
                self._ws_bytes_total += rx_val
        if self._bw_ledger is not None:
            try:
                self._bw_ledger.record_bytes_buffered(
                    'native', rx_val, bytes_tx=tx_val, ts_ms=ts_ms, bytes_basis='measured',
                    transport='ws', note=note, component='c05_ws', symbol=symbol, endpoint=stream_kind,
                    non_blocking=True,
                )
            except Exception:
                pass

    def flush_bandwidth(self, *, ts_ms: Optional[int] = None) -> int:
        if self._bw_ledger is None:
            return 0
        try:
            return int(self._bw_ledger.flush_buffered(ts_ms=ts_ms))
        except Exception:
            return 0

    @staticmethod
    def _rest_field_number(value: Any, *, positive: bool = False) -> Optional[float]:
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (ValueError, TypeError, OverflowError):
            return None
        return number if math.isfinite(number) and (not positive or number > 0) else None

    @staticmethod
    def _rest_observation(raw: Dict[str, Any], available_ms: int) -> int:
        observation = raw.get('time', available_ms)
        if type(observation) is not int or not 0 < observation <= available_ms:
            raise ValueError('invalid_exchange_observation_time')
        return observation

    def poll_native_ticks(
        self,
        symbols: Iterable[str],
        *,
        include_funding: bool = False,
        mark_index_symbols: Optional[Iterable[str]] = None,
        now_ms: Optional[int] = None,
        priority: str = 'normal',
    ) -> Dict[str, Any]:
        """Acquire BBO and optional premium data independently, including on partial failure."""
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        syms = sorted({str(s) for s in symbols if s})
        pm_syms = syms if include_funding else sorted(set(syms) & set(mark_index_symbols or ()))
        updated: List[str] = []
        errors: List[Dict[str, str]] = []
        path = '/fapi/v1/ticker/bookTicker'
        for sym in syms:
            try:
                started = store_mod._now_ms() if now_ms is None else int(now_ms)
                raw = self._native_get(path, {'symbol': sym}, tag=f'c05_bt_{sym}', priority=priority, ts_ms=started)
                avail = store_mod._now_ms() if now_ms is None else int(now_ms)
                if not isinstance(raw, dict) or raw.get('symbol', sym) != sym:
                    raise ValueError('invalid_bbo_payload')
                bid = self._rest_field_number(raw.get('bidPrice'), positive=True)
                ask = self._rest_field_number(raw.get('askPrice'), positive=True)
                if bid is None or ask is None or ask < bid:
                    raise ValueError('invalid_bbo_prices')
                obs = self._rest_observation(raw, avail)
                self.ingest_tick(
                    sym, last=(bid + ask) / 2.0, bid=bid, ask=ask,
                    observation_ms=obs, available_ms=avail,
                    source_lineage={'source': 'binance_fapi_rest', 'path': path, 'symbol': sym,
                                    'request_started_ms': started, 'request_completed_ms': avail},
                )
                accepted = self.latest_tick(sym)
                if accepted is None or (obs, avail) != (accepted.get('bbo_observation_ms'), accepted.get('bbo_available_ms')):
                    raise ValueError('out_of_order_bbo_observation')
                updated.append(sym)
            except Exception as exc:
                errors.append({'symbol': sym, 'endpoint': path, 'error': str(exc)[:160]})
        delta_b = self._sync_native_bandwidth(ts_ms=now_ms, note='c05_rest_tick_poll')
        pm = self.poll_native_premium_index(pm_syms, include_funding=include_funding,
                                            now_ms=now_ms, priority=priority) if pm_syms else {}
        return {
            'ok': bool(updated or pm.get('updated') or pm.get('funding_updated')) or not syms,
            'updated': updated, 'premium_updated': pm.get('updated', []),
            'premium_attempted': pm_syms,
            'funding_updated': pm.get('funding_updated', []),
            'errors': errors + pm.get('errors', []),
            'bytes_recorded': delta_b + pm.get('bytes_recorded', 0),
        }

    def poll_native_premium_index(
        self,
        symbols: Iterable[str],
        *,
        include_funding: bool = False,
        now_ms: Optional[int] = None,
        priority: str = 'normal',
    ) -> Dict[str, Any]:
        """Acquire each premium field on its own evidence clock without refreshing BBO."""
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        syms = sorted({str(s) for s in symbols if s})
        updated: List[str] = []
        funded: List[str] = []
        errors: List[Dict[str, str]] = []
        if include_funding:
            self.refresh_funding_info(now_ms=now_ms, priority=priority)
        path = '/fapi/v1/premiumIndex'
        for sym in syms:
            try:
                started = store_mod._now_ms() if now_ms is None else int(now_ms)
                pm = self._native_get(path, {'symbol': sym}, tag=f'c05_pm_only_{sym}', priority=priority, ts_ms=started)
                avail = store_mod._now_ms() if now_ms is None else int(now_ms)
                if not isinstance(pm, dict) or pm.get('symbol', sym) != sym:
                    raise ValueError('invalid_premium_index_payload')
                obs = self._rest_observation(pm, avail)
                mark = self._rest_field_number(pm.get('markPrice'), positive=True)
                index = self._rest_field_number(pm.get('indexPrice'), positive=True)
                rate = self._rest_field_number(pm.get('lastFundingRate'))
                boundary = pm.get('nextFundingTime')
                if rate is not None and type(boundary) is int and boundary > obs:
                    if self.ingest_funding_snapshot(
                        sym, last_funding_rate=rate, mark_price=mark, index_price=index,
                        next_funding_time_ms=boundary, observation_ms=obs, available_ms=avail,
                    ):
                        funded.append(sym)
                if mark is not None or index is not None:
                    result = self.ingest_tick(
                        sym, last=mark if mark is not None else index,
                        mark=mark, index=index, observation_ms=obs, available_ms=avail,
                        source_lineage={'source': 'binance_fapi_rest', 'path': path, 'symbol': sym,
                                        'request_started_ms': started, 'request_completed_ms': avail},
                        mark_index_only=True,
                    )
                    if any(value is not None and (obs, avail) == (result.get(f'{field}_observation_ms'),
                              result.get(f'{field}_available_ms'))
                           for field, value in (('mark', mark), ('index', index))):
                        updated.append(sym)
                if sym not in funded and sym not in updated:
                    raise ValueError('no_admitted_premium_fields')
            except Exception as exc:
                errors.append({'symbol': sym, 'endpoint': path, 'error': str(exc)[:160]})
        delta_b = self._sync_native_bandwidth(ts_ms=now_ms, note='c05_rest_premium_index')
        return {'ok': bool(updated or funded) or not syms, 'updated': updated,
                'funding_updated': funded, 'errors': errors, 'bytes_recorded': delta_b}

    def local_benchmark_move_bps(
        self,
        symbol: str,
        *,
        start_ms: int,
        end_ms: int,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Compute benchmark price move from local Collector V4 `benchmark` (1m) or `flow` (5m) at 0 MB network (WP2 2.13/2.14)."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        if self._v4_outage or self.collector_v4_path is None:
            return {'available': False, 'move_bps': None, 'source': None, 'coverage_complete': False, 'bars_count': 0}
        try:
            from collector_v4 import CollectorV4Reader
            reader = CollectorV4Reader(self.collector_v4_path)
            lanes_to_try = ('benchmark', 'flow') if str(symbol).upper() in ('BTCUSDT', 'ETHUSDT') else ('flow',)
            for lane in lanes_to_try:
                res = (
                    reader.query_profiles(
                        lane='benchmark', symbol=symbol, start_ms=int(start_ms), end_ms=int(end_ms),
                        cutoff_ms=now, deduplicate_boots=True, now_ms=now,
                    )
                    if lane == 'benchmark'
                    else reader.query_flow(
                        symbol=symbol, start_ms=int(start_ms), end_ms=int(end_ms),
                        cutoff_ms=now, deduplicate_boots=True, now_ms=now,
                    )
                )
                rows = [
                    r for r in (res.get('rows') or ())
                    if r.get('quality') not in ('missing', 'unavailable', 'quarantined', 'incomplete', 'partial')
                    and int(r['end_ms']) <= now
                ]
                if not rows:
                    continue
                rows.sort(key=lambda r: int(r['start_ms']))
                first_o = float(rows[0].get('open') or rows[0].get('close') or 0.0)
                last_c = float(rows[-1].get('close') or 0.0)
                if first_o <= 0.0 or last_c <= 0.0:
                    continue
                step_ms = 60_000 if lane == 'benchmark' else 300_000
                cov_ok = (int(rows[0]['start_ms']) <= int(start_ms) + step_ms) and (int(rows[-1]['end_ms']) >= int(end_ms) - step_ms)
                mv_bps = round((last_c - first_o) / first_o * 10_000.0, 4)
                return {
                    'available': True,
                    'move_bps': mv_bps,
                    'source': f'collector_v4_{lane}',
                    'coverage_complete': bool(cov_ok),
                    'bars_count': len(rows),
                    'first_open': first_o,
                    'last_close': last_c,
                    'span_start_ms': int(rows[0]['start_ms']),
                    'span_end_ms': int(rows[-1]['end_ms']),
                }
        except Exception:
            pass
        return {'available': False, 'move_bps': None, 'source': None, 'coverage_complete': False, 'bars_count': 0}

    def fetch_native_l2(self, symbol: str, *, limit: int = 50, now_ms: Optional[int] = None, priority: str = 'normal') -> Optional[Dict[str, Any]]:
        """On-demand L2 orderbook snapshot via existing C03BoundedClient (preserving mobile data)."""
        if self.native_client is None:
            return None
        try:
            book = self._native_get('/fapi/v1/depth', {'symbol': symbol, 'limit': int(limit)}, tag=f'c05_l2_{symbol}', priority=priority)
            avail = store_mod._now_ms() if now_ms is None else int(now_ms)
            ev = book.get('E', book.get('T')) if isinstance(book, dict) else None
            obs = int(ev) if type(ev) is int and ev > 0 else avail
            self.ingest_l2_book(
                symbol, book, observation_ms=obs, available_ms=avail,
                source_lineage={'source': 'binance_fapi_rest', 'path': '/fapi/v1/depth', 'limit': int(limit), 'symbol': symbol,
                                'timestamp_basis': 'exchange_event' if type(ev) is int and ev > 0 else 'receipt_only'},
            )
            self._sync_native_bandwidth(ts_ms=avail, note=f'c05_l2_{symbol}')
            return book
        except Exception:
            return None

    def shared_bandwidth_summary(self, *, now_ms: Optional[int] = None, daily_target_bytes: int = se.DEFAULT_DAILY_TARGET_BYTES) -> Dict[str, Any]:
        """Combined rolling 24h bandwidth across Collector V4 + native REST/WS + LLM telemetry.

        Explicitly distinguishes unavailable accounting (`accounting_available=False`) from
        genuine zero measured consumption (`accounting_available=True`, 0 bytes).
        """
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        self._sync_native_bandwidth(ts_ms=now, note='c05_bandwidth_sync')
        v4_sum = None
        if self.collector_v4_path is not None:
            try:
                from collector_v4 import CollectorV4Reader
                v4_sum = CollectorV4Reader(self.collector_v4_path).bandwidth_summary(window_ms=se.DAY_MS, now_ms=now)
            except Exception:
                v4_sum = None
        if self._bw_ledger is not None:
            out = self._bw_ledger.rolling_summary(
                window_ms=se.DAY_MS, now_ms=now, v4_summary=v4_sum, daily_target_bytes=daily_target_bytes,
            )
            out['accounting_available'] = True
            out['accounting_status'] = 'measured_ledger'
            out['ledger_path'] = str(self._bw_ledger.path)
            return out
        native_stats = self.native_client.stats() if (self.native_client and callable(getattr(self.native_client, 'stats', None))) else None
        out = se.combined_bandwidth(v4_summary=v4_sum, native_summary=native_stats, daily_target_bytes=daily_target_bytes)
        has_any_source = (v4_sum is not None or native_stats is not None)
        out['accounting_available'] = bool(has_any_source)
        out['accounting_status'] = (
            'partial_no_bandwidth_ledger' if has_any_source else 'unavailable_no_bandwidth_ledger'
        )
        out['ledger_path'] = None
        return out

    @staticmethod
    def _annotate_freshness_eligibility(timing_rec: Dict[str, Any], max_age_ms: Optional[int]) -> Dict[str, Any]:
        """Apply source-specific freshness ceiling so stale live components NEVER show `eligible_at_decision=True` (WP04)."""
        out = dict(timing_rec)
        causal_elig = out.get('eligible_at_decision')
        out['causally_eligible_at_decision'] = causal_elig
        if max_age_ms is not None:
            lim = int(max_age_ms)
            m_age = out.get('market_age_ms')
            is_stale = (m_age is not None and int(m_age) > lim)
            out['max_age_ms'] = lim
            out['stale'] = bool(is_stale)
            if out.get('clock_inconsistent'):
                out['eligible_at_decision'] = False
                out['ineligible_reason'] = 'received_after_decision' if out.get('received_after_decision') else 'clock_inconsistent'
            elif causal_elig is not True:
                out['eligible_at_decision'] = False
                out['ineligible_reason'] = 'received_after_decision' if out.get('received_after_decision') else 'ineligible_at_decision'
            elif is_stale:
                out['eligible_at_decision'] = False
                out['ineligible_reason'] = 'stale_market_age'
            else:
                out['eligible_at_decision'] = True
                out['ineligible_reason'] = None
        return out

    def _build_evidence_freshness_from_snap(
        self,
        symbol: str,
        *,
        tk: Optional[Dict[str, Any]],
        l2: Optional[Dict[str, Any]],
        v4_flow: Optional[Dict[str, Any]],
        v4_prof: Optional[Dict[str, Any]],
        now: int,
        dec: int,
        max_tick_age_ms: Optional[int] = None,
        max_bbo_age_ms: Optional[int] = None,
        max_mark_age_ms: Optional[int] = None,
        max_index_age_ms: Optional[int] = None,
        max_l2_age_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        out: Dict[str, Any] = {'symbol': symbol, 'now_ms': now, 'decision_ms': dec}
        if tk:
            eff_bbo_lim = max_bbo_age_ms if max_bbo_age_ms is not None else max_tick_age_ms
            eff_mark_lim = max_mark_age_ms if max_mark_age_ms is not None else max_tick_age_ms
            eff_idx_lim = max_index_age_ms if max_index_age_ms is not None else eff_mark_lim
            t_bbo = (
                self._annotate_freshness_eligibility({
                    **se.timing(tk['bbo_observation_ms'], tk['bbo_available_ms'], decision_ms=dec, now_ms=now),
                    'genuine': True,
                    'source': tk.get('bbo_source'),
                }, eff_bbo_lim)
                if tk.get('bbo_genuine') is True and tk.get('bbo_observation_ms') is not None and tk.get('bbo_available_ms') is not None
                else {'genuine': False, 'source': None, 'eligible_at_decision': False, 'stale': None}
            )
            t_mark = (
                self._annotate_freshness_eligibility({
                    **se.timing(tk['mark_observation_ms'], tk['mark_available_ms'], decision_ms=dec, now_ms=now),
                    'genuine': bool(tk.get('mark_genuine', True)),
                    'source': tk.get('mark_source'),
                }, eff_mark_lim)
                if tk.get('mark') is not None and tk.get('mark_observation_ms') is not None and tk.get('mark_available_ms') is not None
                else None
            )
            t_idx = (
                self._annotate_freshness_eligibility({
                    **se.timing(tk['index_observation_ms'], tk['index_available_ms'], decision_ms=dec, now_ms=now),
                    'source': tk.get('index_source'),
                }, eff_idx_lim)
                if tk.get('index') is not None and tk.get('index_observation_ms') is not None and tk.get('index_available_ms') is not None
                else None
            )
            tk_base_timing = se.timing(tk['observation_end_ms'], tk['available_ms'], decision_ms=dec, now_ms=now)
            if tk.get('recent_clock_inconsistent_ms') is not None and int(tk['recent_clock_inconsistent_ms']) >= int(tk.get('available_ms') or 0):
                tk_base_timing = {**tk_base_timing, 'clock_inconsistent': True, 'eligible_at_decision': False}
            out['tick'] = self._annotate_freshness_eligibility({
                **tk_base_timing,
                'source_lineage': tk.get('source_lineage'),
                'bbo': t_bbo,
                'mark': t_mark,
                'index': t_idx,
            }, max_tick_age_ms)
        else:
            out['tick'] = None
        if l2:
            out['l2'] = self._annotate_freshness_eligibility({
                **se.timing(l2['observation_end_ms'], l2['available_ms'], decision_ms=dec, now_ms=now),
                'source_lineage': l2.get('source_lineage'),
            }, max_l2_age_ms)
        else:
            out['l2'] = None
        for lname, rec in (('v4_flow', v4_flow), ('v4_profile', v4_prof)):
            if rec:
                out[lname] = {
                    **se.timing(rec['observation_end_ms'], rec['available_ms'], decision_ms=dec, now_ms=now),
                    'quality': rec.get('quality'),
                    'source_lineage': rec.get('source_lineage'),
                }
            else:
                out[lname] = None
        return out

    def evidence_freshness(
        self,
        symbol: str,
        *,
        now_ms: Optional[int] = None,
        decision_ms: Optional[int] = None,
        max_tick_age_ms: Optional[int] = None,
        max_bbo_age_ms: Optional[int] = None,
        max_mark_age_ms: Optional[int] = None,
        max_index_age_ms: Optional[int] = None,
        max_l2_age_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Full temporal provenance & eligibility snapshot for a symbol across tick, L2, and V4 lanes.

        When `now_ms is None` (live mode), samples the local wall clock INSIDE `self._lock`
        immediately after snapshotting hub state so concurrent WebSocket frame ingestion
        cannot race ahead of `now` and spuriously flag `received_after_decision`.
        """
        with self._lock:
            tk = copy.deepcopy(self._live_ticks.get(symbol))
            l2 = copy.deepcopy(self._l2_books.get(symbol))
            v4_flow = copy.deepcopy(self._v4_metrics.get((symbol, 'flow')))
            v4_prof = copy.deepcopy(self._v4_metrics.get((symbol, 'profile')))
            now = store_mod._now_ms() if now_ms is None else int(now_ms)
        dec = now if decision_ms is None else int(decision_ms)
        return self._build_evidence_freshness_from_snap(
            symbol, tk=tk, l2=l2, v4_flow=v4_flow, v4_prof=v4_prof, now=now, dec=dec,
            max_tick_age_ms=max_tick_age_ms,
            max_bbo_age_ms=max_bbo_age_ms,
            max_mark_age_ms=max_mark_age_ms,
            max_index_age_ms=max_index_age_ms,
            max_l2_age_ms=max_l2_age_ms,
        )

    def _evaluate_freshness_dict(
        self,
        symbol: str,
        fresh: Dict[str, Any],
        *,
        max_tick_age_ms: Optional[int] = 300_000,
        require_bbo: bool = False,
        max_bbo_age_ms: Optional[int] = None,
        require_l2: bool = False,
        max_l2_age_ms: int = 30_000,
    ) -> Dict[str, Any]:
        failures: List[Dict[str, Any]] = []
        tk = fresh.get('tick')
        if tk is None:
            failures.append({
                'component': 'tick',
                'reason': 'missing',
                'source': None,
                'observation_end_ms': None,
                'available_ms': None,
                'decision_ms': fresh.get('decision_ms'),
                'market_age_ms': None,
                'receipt_age_ms': None,
                'delivery_latency_ms': None,
                'required_max_age_ms': max_tick_age_ms,
                'recoverable': True,
            })
        else:
            tk_src = (tk.get('source_lineage') or {}).get('source') if isinstance(tk.get('source_lineage'), dict) else None
            if tk.get('clock_inconsistent'):
                sub_reason = 'received_after_decision' if tk.get('received_after_decision') else 'clock_inconsistent'
                failures.append({
                    'component': 'tick',
                    'reason': sub_reason,
                    'source': tk_src,
                    'observation_end_ms': tk.get('observation_end_ms'),
                    'available_ms': tk.get('available_ms'),
                    'decision_ms': tk.get('decision_ms'),
                    'market_age_ms': tk.get('market_age_ms'),
                    'receipt_age_ms': tk.get('receipt_age_ms'),
                    'delivery_latency_ms': tk.get('delivery_latency_ms'),
                    'required_max_age_ms': max_tick_age_ms,
                    'recoverable': True,
                })
            elif tk.get('received_after_decision') is True or tk.get('causally_eligible_at_decision', tk.get('eligible_at_decision')) is not True:
                failures.append({
                    'component': 'tick',
                    'reason': 'received_after_decision' if tk.get('received_after_decision') else 'ineligible_at_decision',
                    'source': tk_src,
                    'observation_end_ms': tk.get('observation_end_ms'),
                    'available_ms': tk.get('available_ms'),
                    'decision_ms': tk.get('decision_ms'),
                    'market_age_ms': tk.get('market_age_ms'),
                    'receipt_age_ms': tk.get('receipt_age_ms'),
                    'delivery_latency_ms': tk.get('delivery_latency_ms'),
                    'required_max_age_ms': max_tick_age_ms,
                    'recoverable': True,
                })
            elif (max_tick_age_ms is not None and tk.get('market_age_ms') is not None and int(tk['market_age_ms']) > int(max_tick_age_ms)) or tk.get('stale') is True:
                failures.append({
                    'component': 'tick',
                    'reason': 'stale_market_age',
                    'source': tk_src,
                    'observation_end_ms': tk.get('observation_end_ms'),
                    'available_ms': tk.get('available_ms'),
                    'decision_ms': tk.get('decision_ms'),
                    'market_age_ms': tk.get('market_age_ms'),
                    'receipt_age_ms': tk.get('receipt_age_ms'),
                    'delivery_latency_ms': tk.get('delivery_latency_ms'),
                    'required_max_age_ms': max_tick_age_ms,
                    'recoverable': True,
                })
            if require_bbo:
                bbo = tk.get('bbo') or {}
                eff_bbo_max_age = max_bbo_age_ms if max_bbo_age_ms is not None else max_tick_age_ms
                bbo_age = bbo.get('market_age_ms')
                bbo_stale = (
                    bbo.get('stale') is True
                    or (eff_bbo_max_age is not None and bbo_age is not None and int(bbo_age) > int(eff_bbo_max_age))
                )
                if not bbo.get('genuine'):
                    bbo_fail_reason = 'missing_or_non_genuine'
                elif bbo.get('clock_inconsistent'):
                    bbo_fail_reason = 'received_after_decision' if bbo.get('received_after_decision') else 'clock_inconsistent'
                elif bbo.get('received_after_decision') is True or bbo.get('causally_eligible_at_decision', bbo.get('eligible_at_decision')) is not True:
                    bbo_fail_reason = 'received_after_decision' if bbo.get('received_after_decision') else 'ineligible_at_decision'
                elif bbo_stale or (eff_bbo_max_age is not None and bbo_age is None):
                    bbo_fail_reason = 'stale_market_age'
                else:
                    bbo_fail_reason = None
                if bbo_fail_reason is not None:
                    failures.append({
                        'component': 'tick.bbo',
                        'reason': bbo_fail_reason,
                        'source': bbo.get('source'),
                        'observation_end_ms': bbo.get('observation_end_ms'),
                        'available_ms': bbo.get('available_ms'),
                        'decision_ms': fresh.get('decision_ms'),
                        'market_age_ms': bbo_age,
                        'receipt_age_ms': bbo.get('receipt_age_ms'),
                        'delivery_latency_ms': bbo.get('delivery_latency_ms'),
                        'required_max_age_ms': eff_bbo_max_age,
                        'recoverable': True,
                    })
        if require_l2:
            l2 = fresh.get('l2')
            l2_src = (l2.get('source_lineage') or {}).get('source') if isinstance(l2, dict) and isinstance(l2.get('source_lineage'), dict) else None
            if l2 is None:
                failures.append({
                    'component': 'l2',
                    'reason': 'missing',
                    'source': None,
                    'observation_end_ms': None,
                    'available_ms': None,
                    'decision_ms': fresh.get('decision_ms'),
                    'market_age_ms': None,
                    'receipt_age_ms': None,
                    'delivery_latency_ms': None,
                    'required_max_age_ms': max_l2_age_ms,
                    'recoverable': True,
                })
            elif l2.get('clock_inconsistent') or l2.get('eligible_at_decision') is not True or (l2.get('market_age_ms') is not None and int(l2['market_age_ms']) > int(max_l2_age_ms)):
                failures.append({
                    'component': 'l2',
                    'reason': 'clock_inconsistent' if l2.get('clock_inconsistent') else (
                        'stale_market_age' if (l2.get('market_age_ms') is not None and int(l2['market_age_ms']) > int(max_l2_age_ms)) else 'ineligible_at_decision'
                    ),
                    'source': l2_src,
                    'observation_end_ms': l2.get('observation_end_ms'),
                    'available_ms': l2.get('available_ms'),
                    'decision_ms': l2.get('decision_ms'),
                    'market_age_ms': l2.get('market_age_ms'),
                    'receipt_age_ms': l2.get('receipt_age_ms'),
                    'delivery_latency_ms': l2.get('delivery_latency_ms'),
                    'required_max_age_ms': max_l2_age_ms,
                    'recoverable': True,
                })
        summary = '; '.join(
            f"{f['component']}:{f['reason']}"
            + (f"(age_ms={f['market_age_ms']},lat_ms={f['delivery_latency_ms']},max_ms={f['required_max_age_ms']})"
               if f.get('market_age_ms') is not None or f.get('delivery_latency_ms') is not None else '')
            for f in failures
        )
        return {
            'ok': len(failures) == 0,
            'symbol': symbol,
            'decision_ms': fresh.get('decision_ms'),
            'required_max_age_ms': max_tick_age_ms,
            'failure_components': failures,
            'failures': failures,
            'summary': summary or 'ok',
            'recoverable': all(f.get('recoverable', True) for f in failures) if failures else True,
            'freshness': fresh,
        }

    def snapshot_tick_and_freshness(
        self,
        symbol: str,
        *,
        now_ms: Optional[int] = None,
        decision_ms: Optional[int] = None,
        max_tick_age_ms: Optional[int] = 300_000,
        require_bbo: bool = False,
        max_bbo_age_ms: Optional[int] = None,
        require_l2: bool = False,
        max_l2_age_ms: int = 30_000,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        """Atomically snapshot live tick + L2/V4 + wall clock inside ONE hub lock (WP3.2).

        Prevents the concurrent WS-tick clock-race where a fresh frame ingested between
        `now = _now_ms()` and freshness evaluation makes `available_ms > decision_ms`.
        """
        with self._lock:
            tk = copy.deepcopy(self._live_ticks.get(symbol))
            l2 = copy.deepcopy(self._l2_books.get(symbol))
            v4_flow = copy.deepcopy(self._v4_metrics.get((symbol, 'flow')))
            v4_prof = copy.deepcopy(self._v4_metrics.get((symbol, 'profile')))
            now = store_mod._now_ms() if now_ms is None else int(now_ms)
        dec = now if decision_ms is None else int(decision_ms)
        fresh = self._build_evidence_freshness_from_snap(
            symbol, tk=tk, l2=l2, v4_flow=v4_flow, v4_prof=v4_prof, now=now, dec=dec,
            max_tick_age_ms=max_tick_age_ms,
            max_bbo_age_ms=max_bbo_age_ms,
            max_l2_age_ms=max_l2_age_ms,
        )
        ev = self._evaluate_freshness_dict(
            symbol, fresh,
            max_tick_age_ms=max_tick_age_ms,
            require_bbo=require_bbo,
            max_bbo_age_ms=max_bbo_age_ms,
            require_l2=require_l2,
            max_l2_age_ms=max_l2_age_ms,
        )
        return tk, ev

    def evaluate_freshness_eligibility(
        self,
        symbol: str,
        *,
        now_ms: Optional[int] = None,
        decision_ms: Optional[int] = None,
        max_tick_age_ms: Optional[int] = 300_000,
        require_bbo: bool = False,
        max_bbo_age_ms: Optional[int] = None,
        max_mark_age_ms: Optional[int] = None,
        max_index_age_ms: Optional[int] = None,
        require_l2: bool = False,
        max_l2_age_ms: int = 30_000,
    ) -> Dict[str, Any]:
        """Evaluate freshness eligibility with exact per-component provenance diagnostics (WP1/WP6)."""
        fresh = self.evidence_freshness(
            symbol, now_ms=now_ms, decision_ms=decision_ms,
            max_tick_age_ms=max_tick_age_ms,
            max_bbo_age_ms=max_bbo_age_ms,
            max_mark_age_ms=max_mark_age_ms,
            max_index_age_ms=max_index_age_ms,
            max_l2_age_ms=max_l2_age_ms,
        )
        return self._evaluate_freshness_dict(
            symbol, fresh,
            max_tick_age_ms=max_tick_age_ms,
            require_bbo=require_bbo,
            max_bbo_age_ms=max_bbo_age_ms,
            require_l2=require_l2,
            max_l2_age_ms=max_l2_age_ms,
        )

    def latest_tick(self, symbol: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            tk = self._live_ticks.get(symbol)
            return copy.deepcopy(tk) if tk else None

    def latest_l2_record(self, symbol: str, *, now_ms: Optional[int] = None, max_age_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Return full L2 record including actual observation_end_ms, available_ms & source_lineage (RC6-V08)."""
        with self._lock:
            rec = self._l2_books.get(symbol)
            if rec is None:
                return None
            rec = copy.deepcopy(rec)
        if now_ms is not None and max_age_ms is not None:
            tmeta = se.timing(rec['observation_end_ms'], rec['available_ms'], decision_ms=now_ms, now_ms=now_ms)
            if tmeta['clock_inconsistent'] or tmeta['eligible_at_decision'] is not True:
                return None
            if tmeta['market_age_ms'] is None or tmeta['market_age_ms'] > max_age_ms:
                return None
        return rec

    def latest_l2(self, symbol: str, *, now_ms: Optional[int] = None, max_age_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        rec = self.latest_l2_record(symbol, now_ms=now_ms, max_age_ms=max_age_ms)
        return rec['book'] if rec is not None else None

    _V4_LANE_ALIAS = {'1m': 'benchmark', '5m': 'flow', '15m': 'profile', '30m': 'flow', '1h': 'flow', '4h': 'flow', '1d': 'daily'}

    def latest_v4(
        self, symbol: str, lane: Optional[str], *, window_ms: Optional[int] = None, capability: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return latest eligible V4 observation with unambiguous timeframe/window resolution (RC5-F10).

        - Explicit timeframe aliases (e.g. ``5m``, ``1h``) or ``window_ms`` return ONLY that exact window.
        - Legacy untagged canonical lanes (e.g. ``'flow'`` with ``window_ms=None``) deterministically
          resolve to the canonical default window (``_V4_LANE_DEFAULT_WINDOW_MS``: ``flow`` -> ``3_600_000``),
          NEVER whichever timeframe happened to be inserted first!
        - When ``lane is None``, returns ``None`` if multiple distinct ``(lane, window_ms)`` records exist
          so callers cannot receive an arbitrary observation.
        """
        with self._lock:
            if self._v4_outage:
                return None
            if lane is not None:
                lstr = str(lane)
                norm_lane, def_win = self.resolve_v4_lane_and_window(lstr, capability=capability, default_window_ms=window_ms)
                req_win = int(window_ms) if window_ms is not None else (
                    self._V4_TF_WINDOW_MS.get(lstr) or self._V4_LANE_DEFAULT_WINDOW_MS.get(norm_lane, def_win)
                )
                exact = self._v4_window_metrics.get((symbol, norm_lane, req_win))
                if exact is not None:
                    return copy.deepcopy(exact)
                cand = self._v4_metrics.get((symbol, lstr))
                if cand is not None and cand.get('window_ms') in (None, req_win):
                    return copy.deepcopy(cand)
                cand_n = self._v4_metrics.get((symbol, norm_lane))
                if cand_n is not None and cand_n.get('window_ms') in (None, req_win):
                    return copy.deepcopy(cand_n)
                return None
            matches = [val for (s, _l, _w), val in self._v4_window_metrics.items() if s == symbol]
            if not matches:
                matches = [val for (s, _l), val in self._v4_metrics.items() if s == symbol]
            return copy.deepcopy(matches[0]) if len(matches) == 1 else None

    def v4_history(
        self, symbol: str, lane: Optional[str], *, window_ms: Optional[int] = None, capability: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return V4 history strictly scoped to a single unambiguous timeframe/window (RC5-F10).

        Legacy untagged calls (e.g. ``lane='flow', window_ms=None``) deterministically scope
        to ``_V4_LANE_DEFAULT_WINDOW_MS`` and NEVER mix ``5m`` and ``1h`` records!
        """
        with self._lock:
            if self._v4_outage:
                return []
            if lane is not None:
                lstr = str(lane)
                norm_lane, def_win = self.resolve_v4_lane_and_window(lstr, capability=capability, default_window_ms=window_ms)
                req_win = int(window_ms) if window_ms is not None else (
                    self._V4_TF_WINDOW_MS.get(lstr) or self._V4_LANE_DEFAULT_WINDOW_MS.get(norm_lane, def_win)
                )
                whist = self._v4_window_history.get((symbol, norm_lane, req_win))
                if whist:
                    return copy.deepcopy(whist)
                cand = [
                    r for r in (self._v4_history.get((symbol, lstr)) or self._v4_history.get((symbol, norm_lane)) or [])
                    if r.get('window_ms') == req_win or (r.get('window_ms') is None and r.get('requested_lane') in (lstr, norm_lane))
                ]
                return copy.deepcopy(cand)
            keys = [k for k in self._v4_window_history if k[0] == symbol]
            if len(keys) == 1:
                return copy.deepcopy(self._v4_window_history[keys[0]])
            return []

    def tick_history(self, symbol: str) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._tick_history.get(symbol) or [])


class V2MetricView:
    """Kleene 3-valued view compatible with `c05_engine.eval_expr` for live, V4, and plan metrics.

    Enforces `shared_evidence.timing()` temporal integrity:
    - Clock-inconsistent observations (availability before observation or future obs) -> Unknown (None).
    - Evidence not yet available at decision time (`available_ms > t`) -> Unknown (None).
    - Newly received OLD data (`market_age_ms = t - observation_end_ms > max_age_ms`) -> Unknown (None).
    """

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
            if tk is None:
                return None
            field = cap.split('.', 1)[1]
            # RC6-V06: Independent source identity, observation timestamps, and freshness per live field!
            if field == 'mark':
                if tk.get('mark') is None or tk.get('mark_genuine') is False:
                    return None
                obs_f = tk.get('mark_observation_ms')
                avail_f = tk.get('mark_available_ms')
                if obs_f is None or avail_f is None:
                    return None
                val = tk.get('mark')
                src_f = tk.get('mark_source')
            elif field == 'index':
                if tk.get('index') is None:
                    return None
                obs_f = tk.get('index_observation_ms')
                avail_f = tk.get('index_available_ms')
                if obs_f is None or avail_f is None:
                    return None
                val = tk.get('index')
                src_f = tk.get('index_source')
            elif field in ('bid', 'ask', 'spread_bps'):
                if tk.get('bbo_genuine') is not True or tk.get('bid') is None or tk.get('ask') is None:
                    return None
                obs_f = tk.get('bbo_observation_ms')
                avail_f = tk.get('bbo_available_ms')
                if obs_f is None or avail_f is None:
                    return None
                if field == 'spread_bps':
                    mid = (float(tk['bid']) + float(tk['ask'])) / 2.0
                    val = ((float(tk['ask']) - float(tk['bid'])) / mid * 10_000.0) if mid > 0 else 0.0
                else:
                    val = tk.get(field)
                src_f = tk.get('bbo_source')
            elif field == 'last':
                obs_f = tk.get('last_observation_ms', tk.get('observation_end_ms', tk.get('ts_ms')))
                avail_f = tk.get('last_available_ms', tk.get('available_ms', tk.get('ts_ms')))
                val = tk.get('last')
                src_f = tk.get('last_source')
            else:
                obs_f = tk.get('observation_end_ms', tk.get('ts_ms'))
                avail_f = tk.get('available_ms', tk.get('ts_ms'))
                val = tk.get(field)
                src_f = tk.get('last_source') or (tk.get('source_lineage') or {}).get('source')
            if val is None or obs_f is None or avail_f is None:
                return None
            obs = int(obs_f)
            avail = int(avail_f)
            tm = se.timing(obs, avail, decision_ms=t, now_ms=t)
            if tm['clock_inconsistent'] or tm['eligible_at_decision'] is not True:
                return None
            if tm['market_age_ms'] is None or tm['market_age_ms'] > max_age:
                return None
            return {'value': str(val), 'event_ms': obs, 'available_ms': avail, 'delivery_latency_ms': tm['delivery_latency_ms'], 'source': src_f}
        if cap.startswith('v4.'):
            params_m = m.get('params') or {}
            exp_win = params_m.get('window_ms') if params_m.get('window_ms') is not None else params_m.get('aggregation_window_ms')
            rec = self.hub.latest_v4(sym, m.get('lane'), window_ms=exp_win, capability=cap)
            if rec is None or rec.get('quality') in ('partial', 'missing', 'unknown', 'stale', 'evicted', 'unavailable'):
                return None
            obs = int(rec.get('observation_end_ms', rec['available_ms']))
            avail = int(rec['available_ms'])
            tm = se.timing(obs, avail, decision_ms=t, now_ms=t)
            if tm['clock_inconsistent'] or tm['eligible_at_decision'] is not True:
                return None
            if tm['market_age_ms'] is None or tm['market_age_ms'] > max_age:
                return None
            key = cap.split('.', 1)[1]
            val = rec['values'].get(key)
            if val is None:
                return None
            return {
                'value': str(val), 'event_ms': obs, 'available_ms': avail,
                'delivery_latency_ms': tm['delivery_latency_ms'],
                'window_ms': rec.get('window_ms'), 'lane': rec.get('lane'),
                'source_lineage': rec.get('source_lineage'), 'quality': rec.get('quality'),
            }
        if cap.startswith('bar.'):
            lane = m.get('lane') or '1m'
            bars = [
                b for b in self.hub.bar_history(sym, lane, closed_only=True)
                if not b.get('clock_inconsistent')
                and int(b['available_ms']) <= t
                and int(b['observation_end_ms']) <= t
            ]
            if bars:
                bar = bars[-1]
                obs = int(bar['observation_end_ms'])
                avail = int(bar['available_ms'])
                tm = se.timing(obs, avail, decision_ms=t, now_ms=t)
                if not tm['clock_inconsistent'] and tm['eligible_at_decision'] is True and (tm['market_age_ms'] is not None and tm['market_age_ms'] <= max_age):
                    name = cap[4:]
                    bmap = {'open': 'o', 'high': 'h', 'low': 'l', 'close': 'c', 'quote_volume': 'qv', 'base_volume': 'v', 'trade_count': 'tc'}
                    if name in bmap and bar.get(bmap[name]) is not None:
                        return {'value': str(bar[bmap[name]]), 'event_ms': obs, 'available_ms': avail,
                            'delivery_latency_ms': tm['delivery_latency_ms'], 'source_lineage': bar.get('source_lineage')}
                    if name in ('taker_buy_share', 'taker_delta'):
                        basis = (m.get('params') or {}).get('basis', 'quote')
                        tot_k, buy_k = ('qv', 'tq') if basis == 'quote' else ('v', 'tb')
                        if bar.get(tot_k) is not None and bar.get(buy_k) is not None:
                            a_v, b_v = float(bar[tot_k]), float(bar[buy_k])
                            val = (b_v / a_v if a_v > 0 else None) if name == 'taker_buy_share' else (2.0 * b_v - a_v)
                            if val is not None:
                                return {'value': str(val), 'event_ms': obs, 'available_ms': avail, 'delivery_latency_ms': tm['delivery_latency_ms']}
            if self.wp1_view is not None:
                return self.wp1_view.metric(m, t)
            return None
        if cap in ('math.oi_change_fraction', 'snapshot.oi_change_pct'):
            # RC6-V07: Timestamp-accurate OI window evaluation — unified with discover_strategy_dependencies().
            # Rejects stale, misaligned, or materially gapped OI series rather than slicing by raw array index!
            lane, step_ms, target_window_ms, _req_pts = self.hub.resolve_oi_lookback(m)
            ois = [
                r for r in self.hub.oi_period_history(sym, lane)
                if not r.get('clock_inconsistent')
                and int(r['available_ms']) <= t
                and int(r['observation_end_ms']) <= t
            ]
            if len(ois) >= 2:
                cur_oi = ois[-1]
                obs = int(cur_oi['observation_end_ms'])
                avail = int(cur_oi['available_ms'])
                tm = se.timing(obs, avail, decision_ms=t, now_ms=t)
                if not tm['clock_inconsistent'] and tm['eligible_at_decision'] is True and (tm['market_age_ms'] is not None and tm['market_age_ms'] <= max_age):
                    target_base_ms = obs - target_window_ms
                    tol_ms = max(1_000, step_ms // 10)
                    base_idx = None
                    best_diff = tol_ms + 1
                    for idx_o in range(len(ois) - 2, -1, -1):
                        diff = abs(int(ois[idx_o]['observation_end_ms']) - target_base_ms)
                        if diff <= tol_ms and diff < best_diff:
                            best_diff = diff
                            base_idx = idx_o
                    if base_idx is not None:
                        seg = ois[base_idx:]
                        max_allowed_step = int(step_ms * 1.15)
                        contiguous_ok = all(
                            0 < (int(b['observation_end_ms']) - int(a['observation_end_ms'])) <= max_allowed_step
                            for a, b in zip(seg, seg[1:])
                        )
                        base_oi = seg[0]
                        if contiguous_ok and float(base_oi['oi_quantity']) > 0:
                            frac = (float(cur_oi['oi_quantity']) - float(base_oi['oi_quantity'])) / float(base_oi['oi_quantity'])
                            val = round(frac * 100.0, 6) if cap == 'snapshot.oi_change_pct' else frac
                            return {
                                'value': str(val),
                                'event_ms': obs,
                                'available_ms': max(row['available_ms'] for row in seg),
                                'source_lineage': cur_oi.get('source_lineage') if all(
                                    (row.get('source_lineage') or {}).get('source') in (
                                        'binance_open_interest_history', 'binance_open_interest_history_cache',
                                    ) and row['source_lineage'].get('symbol') == sym for row in seg
                                ) else None,
                                'base_event_ms': int(base_oi['observation_end_ms']),
                                'window_ms_actual': obs - int(base_oi['observation_end_ms']),
                            }
            if self.wp1_view is not None:
                return self.wp1_view.metric(m, t)
            return None
        if cap.startswith('math.'):
            lane = m.get('lane') or '1m'
            params = m.get('params') or {}
            bars = [
                b for b in self.hub.bar_history(sym, lane, closed_only=True)
                if not b.get('clock_inconsistent')
                and int(b['available_ms']) <= t
                and int(b['observation_end_ms']) <= t
            ]
            if bars:
                last_b = bars[-1]
                obs = int(last_b['observation_end_ms'])
                avail = int(last_b['available_ms'])
                if (t - obs) <= max_age:
                    val = self._eval_math_on_bars(cap, params, bars)
                    if val is not None:
                        return {'value': str(val), 'event_ms': obs, 'available_ms': avail}
            if self.wp1_view is not None:
                return self.wp1_view.metric(m, t)
            return None
        if cap in ('snapshot.oi_quantity', 'snapshot.oi_usd'):
            oi = self.hub.latest_oi(sym)
            if oi is not None and not oi.get('clock_inconsistent'):
                obs = int(oi['observation_end_ms'])
                avail = int(oi['available_ms'])
                tm = se.timing(obs, avail, decision_ms=t, now_ms=t)
                if not tm['clock_inconsistent'] and tm['eligible_at_decision'] is True and (tm['market_age_ms'] is not None and tm['market_age_ms'] <= max_age):
                    val = oi['oi_quantity'] if cap == 'snapshot.oi_quantity' else oi.get('oi_usd')
                    if val is not None:
                        return {'value': str(val), 'event_ms': obs, 'available_ms': avail, 'delivery_latency_ms': tm['delivery_latency_ms']}
            if self.wp1_view is not None:
                return self.wp1_view.metric(m, t)
            return None
        if cap == 'snapshot.depth_impact_bps':
            # RC6-V08: Return ACTUAL L2 observation_end_ms & available_ms (never decision time t!).
            l2_rec = self.hub.latest_l2_record(sym, now_ms=t, max_age_ms=max_age)
            if l2_rec is not None:
                l2 = l2_rec['book']
                import c04_economics as _econ
                params = m.get('params') or {}
                side = params.get('side', 'buy')
                notional = float(params.get('notional_quote', '10000'))
                sl = _econ.compute_native_l2_slippage(l2, sym, notionals_usd=(notional,), operating_size_usd=notional)
                if sl.get('status') in ('measured', 'insufficient_depth') and sl.get('tiers'):
                    side_obj = sl['tiers'][0]['buy' if side == 'buy' else 'sell']
                    bps = side_obj.get('adverseSlippageBpsFromMid')
                    if bps is not None and side_obj.get('fullyCoveredByObservedDepth'):
                        return {
                            'value': str(bps),
                            'event_ms': int(l2_rec['observation_end_ms']),
                            'available_ms': int(l2_rec['available_ms']),
                            'delivery_latency_ms': l2_rec.get('delivery_latency_ms'),
                            'source_lineage': l2_rec.get('source_lineage'),
                            'observation_sha256': l2_rec['observation_sha256'],
                        }
            if self.wp1_view is not None:
                return self.wp1_view.metric(m, t)
            return None
        if cap == 'l2.rt_slippage_bps':
            # WP5 5.13 + RC6-V08: Intended-notional round-trip L2 execution cost (buy + sell slippage in bps)
            # with ACTUAL L2 observation/availability provenance. Returns None if stale/missing or uncovered!
            l2_rec = self.hub.latest_l2_record(sym, now_ms=t, max_age_ms=max_age)
            if l2_rec is not None:
                l2 = l2_rec['book']
                import c04_economics as _econ
                params = m.get('params') or {}
                notional = float(params.get('notional_usd') or params.get('notional_quote') or 10_000.0)
                sl = _econ.compute_native_l2_slippage(l2, sym, notionals_usd=(notional,), operating_size_usd=notional)
                if sl.get('status') in ('measured', 'insufficient_depth') and sl.get('tiers'):
                    tier0 = sl['tiers'][0]
                    b_obj = tier0.get('buy') or {}
                    s_obj = tier0.get('sell') or {}
                    b_bps = b_obj.get('adverseSlippageBpsFromMid')
                    s_bps = s_obj.get('adverseSlippageBpsFromMid')
                    if (
                        b_bps is not None and s_bps is not None
                        and b_obj.get('fullyCoveredByObservedDepth') is True
                        and s_obj.get('fullyCoveredByObservedDepth') is True
                    ):
                        rt_bps = round(float(b_bps) + float(s_bps), 6)
                        return {
                            'value': str(rt_bps),
                            'event_ms': int(l2_rec['observation_end_ms']),
                            'available_ms': int(l2_rec['available_ms']),
                            'delivery_latency_ms': l2_rec.get('delivery_latency_ms'),
                            'source_lineage': l2_rec.get('source_lineage'),
                            'observation_sha256': l2_rec['observation_sha256'],
                        }
            return None
        if cap in ('snapshot.funding_rate', 'snapshot.funding_rate_bps', 'snapshot.funding_next_ms'):
            fund = self.hub.latest_funding(sym)
            if fund is not None:
                obs = int(fund['observation_end_ms'])
                avail = int(fund['available_ms'])
                tm = se.timing(obs, avail, decision_ms=t, now_ms=t)
                if not tm['clock_inconsistent'] and tm['eligible_at_decision'] is True and (tm['market_age_ms'] is not None and tm['market_age_ms'] <= max_age):
                    if cap == 'snapshot.funding_rate':
                        val = fund['rate_pct'] / 100.0
                    elif cap == 'snapshot.funding_rate_bps':
                        # rate_pct is in percent (e.g. -0.0436%); 1% = 100 bps -> -4.36 bps
                        val = round(float(fund['rate_pct']) * 100.0, 6)
                    else:
                        val = fund['next_funding_time_ms']
                    return {
                        'value': str(val), 'event_ms': obs, 'available_ms': avail,
                        'delivery_latency_ms': tm['delivery_latency_ms'],
                        'cadence_hours': fund.get('cadence_hours'),
                        'cadence_source': fund.get('cadence_source'),
                    }
            if self.wp1_view is not None:
                return self.wp1_view.metric(m, t)
            return None
        if cap.startswith('plan.'):
            key = cap.split('.', 1)[1]
            val = self.plan_metrics.get(key)
            return {'value': str(val), 'event_ms': t} if val is not None else None
        if self.wp1_view is not None:
            return self.wp1_view.metric(m, t)
        return None

    def consecutive_bars(self, m: Dict[str, Any], t: int, op_name: str, target_val: str, count: int) -> Optional[bool]:
        """Evaluate `consecutive_bars` over contiguous closed bars (`bar.*`, closed-bar `math.*`) or `v4.*` history (WP4 4.18 / RC6-V05)."""
        ok_cb, _msg = ws1.supports_consecutive_bars(m)
        if not ok_cb or count < 2:
            return None
        from decimal import Decimal
        cap = str(m.get('capability') or '')
        lane = m.get('lane')
        max_age = int(m.get('max_age_ms') or 0)
        sym = m['symbol']
        op_fn = engine.OPS[op_name]
        tgt = Decimal(str(target_val))

        if cap.startswith('v4.'):
            params_m = m.get('params') or {}
            exp_win = params_m.get('window_ms') if params_m.get('window_ms') is not None else params_m.get('aggregation_window_ms')
            norm_lane, win_ms = self.hub.resolve_v4_lane_and_window(lane, capability=cap, params=params_m)
            step_ms = int(exp_win) if exp_win is not None else int(win_ms)
            key = cap.split('.', 1)[1]
            hist = [
                r for r in self.hub.v4_history(sym, lane, window_ms=exp_win, capability=cap)
                if r.get('quality') not in ('partial', 'missing', 'unknown', 'stale', 'evicted', 'unavailable')
                and not r.get('clock_inconsistent')
                and int(r['available_ms']) <= t
                and int(r['observation_end_ms']) <= t
                and key in (r.get('values') or {})
                and r['values'][key] is not None
            ]
            if len(hist) < count:
                return None
            tail = hist[-count:]
            if (t - int(tail[-1]['observation_end_ms'])) > max_age:
                return None
            # Require contiguous V4 window/lane step progression (exact window or lane step)
            lane_step = int(self.hub._V4_LANE_MS.get(norm_lane, step_ms))
            allowed_steps = {step_ms, lane_step}
            for a, b in zip(tail, tail[1:]):
                diff = int(b['observation_end_ms']) - int(a['observation_end_ms'])
                if diff not in allowed_steps:
                    return None
            for r in tail:
                if not op_fn(Decimal(str(r['values'][key])), tgt):
                    return False
            return True

        if lane not in ws1.LANES:
            return None
        step = int(ws1.LANES[lane])
        bars = [
            b for b in self.hub.bar_history(sym, lane, closed_only=True)
            if not b.get('clock_inconsistent')
            and int(b['available_ms']) <= t
            and int(b['observation_end_ms']) <= t
        ]
        if len(bars) < count:
            return None
        tail = bars[-count:]
        if (t - int(tail[-1]['observation_end_ms'])) > max_age:
            return None
        # Require exact contiguous bar open spacing (no hidden gaps!)
        for a, b in zip(tail, tail[1:]):
            if int(b['t']) - int(a['t']) != step:
                return None

        if cap.startswith('bar.'):
            name = cap[4:]
            bmap = {'open': 'o', 'high': 'h', 'low': 'l', 'close': 'c', 'quote_volume': 'qv', 'base_volume': 'v', 'trade_count': 'tc'}
            for b in tail:
                if name in bmap:
                    v_raw = b.get(bmap[name])
                elif name in ('taker_buy_share', 'taker_delta'):
                    basis = (m.get('params') or {}).get('basis', 'quote')
                    tot_k, buy_k = ('qv', 'tq') if basis == 'quote' else ('v', 'tb')
                    if b.get(tot_k) is None or b.get(buy_k) is None:
                        return None
                    a_v, b_v = float(b[tot_k]), float(b[buy_k])
                    v_raw = (b_v / a_v if a_v > 0 else None) if name == 'taker_buy_share' else (2.0 * b_v - a_v)
                else:
                    return None
                if v_raw is None:
                    return None
                if not op_fn(Decimal(str(v_raw)), tgt):
                    return False
            return True

        if cap.startswith('math.'):
            params = m.get('params') or {}
            # Evaluate the closed-bar math metric at each of the trailing `count` contiguous bar endings!
            total_n = len(bars)
            for idx_end in range(total_n - count + 1, total_n + 1):
                seg = bars[:idx_end]
                val = self._eval_math_on_bars(cap, params, seg)
                if val is None:
                    return None
                if not op_fn(Decimal(str(val)), tgt):
                    return False
            return True

        return None

    @staticmethod
    def _eval_math_on_bars(cap: str, params: Dict[str, Any], bars: List[Dict[str, Any]]) -> Optional[float]:
        if not bars:
            return None
        last_b = bars[-1]
        obs = int(last_b['observation_end_ms'])
        import c03_math as _cm
        import analytical_microstructure as _am
        n_len = int(params['length']) if params.get('length') is not None else None
        if cap == 'math.atr' and n_len and len(bars) >= n_len + 1:
            r = _cm.wilder_atr(bars, n_len, cutoff_ms=obs)
            return r.get('atr') if r.get('status') == 'ok' else None
        if cap == 'math.range_atr_ratio' and n_len and len(bars) >= n_len + 2:
            r = _cm.wilder_atr(bars[:-1], n_len, cutoff_ms=int(bars[-2]['ct']))
            a = r.get('atr') if r.get('status') == 'ok' else None
            return ((float(last_b['h']) - float(last_b['l'])) / float(a)) if (a and a > 0) else None
        if cap == 'math.signed_efficiency' and n_len and len(bars) >= n_len + 1:
            r = _cm.signed_efficiency(bars, n_len, cutoff_ms=obs)
            return r.get('signed_efficiency') if r.get('status') == 'ok' else None
        if cap == 'math.quote_volume_ratio' and n_len and len(bars) >= n_len + 1:
            qvs = [float(b['qv']) for b in bars[-(n_len + 1):] if b.get('qv') is not None]
            if len(qvs) == n_len + 1:
                import statistics as _st
                base_v = _st.median(qvs[:-1]) if params.get('baseline') == 'median' else _st.mean(qvs[:-1])
                return (qvs[-1] / base_v) if base_v > 0 else None
        if cap.startswith('math.bar_vp_') and n_len and len(bars) >= n_len:
            r = _am.approximate_volume_profile(
                bars[-n_len:], bins=int(params.get('bins', 24)),
                value_area_pct=float(params.get('value_area_fraction', '0.7')),
                cutoff_ms=obs, use_quote_volume=True,
            )
            if r.get('status') == 'bar_approximated' and r.get('coverage_status') == 'complete':
                return r.get(cap.rsplit('_', 1)[1])
        if cap == 'math.vwap':
            if params.get('anchor') == 'rolling' and n_len and len(bars) >= n_len:
                seg = bars[-n_len:]
                tot_qv = sum(float(b['qv']) for b in seg)
                tot_v = sum(float(b['v']) for b in seg)
                return (tot_qv / tot_v) if tot_v > 0 else None
            if params.get('anchor') in ('daily_utc', 'weekly_utc'):
                r = _am.anchored_session_vwap(bars, anchor_kind=params['anchor'], cutoff_ms=obs)
                return r.get('vwap') if r.get('status') == 'ok' else None
        return None

    def cross(self, m: Dict[str, Any], t: int, direction: str, level: str) -> Optional[bool]:
        if self.wp1_view is not None:
            res = self.wp1_view.cross(m, t, direction, level)
            if res is not None:
                return res
        cap = m['capability']
        sym = m['symbol']
        max_age = int(m['max_age_ms'])
        key = cap.split('.', 1)[1]
        if cap.startswith('v4.'):
            params_m = m.get('params') or {}
            exp_win = params_m.get('window_ms') if params_m.get('window_ms') is not None else params_m.get('aggregation_window_ms')
            hist = [
                r for r in self.hub.v4_history(sym, m.get('lane'), window_ms=exp_win, capability=cap)
                if r.get('quality') not in ('partial', 'missing', 'unknown', 'stale', 'evicted', 'unavailable')
                and not r.get('clock_inconsistent')
                and int(r['available_ms']) <= t
                and int(r['observation_end_ms']) <= t
                and key in (r.get('values') or {})
                and r['values'][key] is not None
            ]
            if len(hist) < 2:
                return None
            prev_r, cur_r = hist[-2], hist[-1]
            if (t - int(cur_r['observation_end_ms'])) > max_age or int(prev_r['observation_end_ms']) >= int(cur_r['observation_end_ms']):
                return None
            a, b = Decimal(str(prev_r['values'][key])), Decimal(str(cur_r['values'][key]))
            x = Decimal(level)
            return (a <= x < b) if direction == 'above' else (a >= x > b)
        if cap.startswith('bar.'):
            bmap = {'open': 'o', 'high': 'h', 'low': 'l', 'close': 'c', 'quote_volume': 'qv', 'base_volume': 'v', 'trade_count': 'tc'}
            bk = bmap.get(key)
            lane = m.get('lane') or '1m'
            hist = [
                b for b in self.hub.bar_history(sym, lane, closed_only=True)
                if not b.get('clock_inconsistent')
                and int(b['available_ms']) <= t
                and int(b['observation_end_ms']) <= t
            ]
            if len(hist) < 2:
                return None
            prev_r, cur_r = hist[-2], hist[-1]
            step = int(ws1.LANES.get(lane, 60_000))
            if (
                (t - int(cur_r['observation_end_ms'])) > max_age
                or int(prev_r['observation_end_ms']) >= int(cur_r['observation_end_ms'])
                or (int(cur_r['t']) - int(prev_r['t'])) != step
            ):
                return None
            if bk and prev_r.get(bk) is not None and cur_r.get(bk) is not None:
                a, b = Decimal(str(prev_r[bk])), Decimal(str(cur_r[bk]))
            elif key in ('taker_buy_share', 'taker_delta'):
                basis = (m.get('params') or {}).get('basis', 'quote')
                tot_k, buy_k = ('qv', 'tq') if basis == 'quote' else ('v', 'tb')
                if any(r.get(tot_k) is None or r.get(buy_k) is None for r in (prev_r, cur_r)):
                    return None
                def _tkv(r):
                    av, bv = float(r[tot_k]), float(r[buy_k])
                    return (bv / av if av > 0 else None) if key == 'taker_buy_share' else (2.0 * bv - av)
                va, vb = _tkv(prev_r), _tkv(cur_r)
                if va is None or vb is None:
                    return None
                a, b = Decimal(str(va)), Decimal(str(vb))
            else:
                return None
            x = Decimal(level)
            return (a <= x < b) if direction == 'above' else (a >= x > b)
        if cap == 'math.oi_change_fraction':
            lane = m.get('lane') or '5m'
            n_len = int((m.get('params') or {}).get('length') or 1)
            ois = [
                r for r in self.hub.oi_period_history(sym, lane)
                if not r.get('clock_inconsistent') and int(r['available_ms']) <= t and int(r['observation_end_ms']) <= t
            ]
            if len(ois) < n_len + 2 or (t - int(ois[-1]['observation_end_ms'])) > max_age:
                return None
            b0, b1 = float(ois[-(n_len + 2)]['oi_quantity']), float(ois[-(n_len + 1)]['oi_quantity'])
            if b0 <= 0 or b1 <= 0:
                return None
            va = (float(ois[-2]['oi_quantity']) - b0) / b0
            vb = (float(ois[-1]['oi_quantity']) - b1) / b1
            a, b, x = Decimal(str(va)), Decimal(str(vb)), Decimal(level)
            return (a <= x < b) if direction == 'above' else (a >= x > b)
        if cap.startswith('math.'):
            lane = m.get('lane') or '1m'
            step = int(ws1.LANES.get(lane, 60_000))
            params = m.get('params') or {}
            hist = [
                b for b in self.hub.bar_history(sym, lane, closed_only=True)
                if not b.get('clock_inconsistent') and int(b['available_ms']) <= t and int(b['observation_end_ms']) <= t
            ]
            if len(hist) < 2 or (t - int(hist[-1]['observation_end_ms'])) > max_age or (int(hist[-1]['t']) - int(hist[-2]['t'])) != step:
                return None
            va = self._eval_math_on_bars(cap, params, hist[:-1])
            vb = self._eval_math_on_bars(cap, params, hist)
            if va is None or vb is None:
                return None
            a, b, x = Decimal(str(va)), Decimal(str(vb)), Decimal(level)
            return (a <= x < b) if direction == 'above' else (a >= x > b)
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


def distance_to_entry_bps(plan: Dict[str, Any], price: Optional[float]) -> float:
    """Canonical bps distance from `price` to the entry-region midpoint (elastic bounds honored)."""
    if price is None:
        return 0.0
    ep = (plan or {}).get('entry_policy') or {}
    if ep.get('region_low') is None or ep.get('region_high') is None:
        return 0.0
    try:
        rlo, rhi = entry_region_with_elastic_bounds(plan)
    except (KeyError, TypeError, ValueError):
        return 0.0
    mid = (rlo + rhi) / 2.0
    return abs(float(price) - mid) / mid * 10_000.0 if mid > 0 else 0.0


def _classify_revision_execution_context(
    old_plan: Dict[str, Any],
    merged_plan: Dict[str, Any],
    *,
    state: str,
    working_order: Optional[Dict[str, Any]],
) -> str:
    """Classify a `revise_plan` mutation so non-execution edits, retained resting orders,
    repricing, and new/pre-entry execution revisions are guarded accurately (`C05-WORKING-ORDER-GUARD-07`).
    """
    old_ep = (old_plan or {}).get('entry_policy') or {}
    new_ep = (merged_plan or {}).get('entry_policy') or {}
    old_sat = (old_plan or {}).get('stops_and_targets') or {}
    new_sat = (merged_plan or {}).get('stops_and_targets') or {}
    old_sz = (old_plan or {}).get('sizing_and_costs') or {}
    new_sz = (merged_plan or {}).get('sizing_and_costs') or {}
    entry_price_keys = (
        'limit_price', 'intended_entry_price', 'region_low', 'region_high',
        'stop_trigger_price', 'elastic_tolerance', 'allow_elastic_repricing', 'style',
    )
    entry_changed = any(old_ep.get(k) != new_ep.get(k) for k in entry_price_keys)
    mmc_changed = old_ep.get('missed_move_cancel') != new_ep.get('missed_move_cancel')
    sat_keys = (
        'stop_level', 'invalidation_level', 'hard_wick_invalidation_level',
        'primary_destination', 'target_levels', 'target_allocations',
    )
    sat_changed = any(old_sat.get(k) != new_sat.get(k) for k in sat_keys)
    sz_keys = ('order_type', 'reference_notional_usd', 'max_dollar_risk_usd')
    sz_changed = any(old_sz.get(k) != new_sz.get(k) for k in sz_keys)
    exec_changed = entry_changed or mmc_changed or sat_changed or sz_changed
    if not exec_changed:
        return 'non_execution_revision'
    if state == 'SIM_ORDER_SUBMITTED' and isinstance(working_order, dict) and working_order.get('working_limit_price') is not None:
        if entry_changed:
            return 'repricing_working_order'
        return 'retained_working_order'
    return 'pre_entry_execution_revision'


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

    def risk_capacity_summary(self) -> Dict[str, Any]:
        return self.store.get_portfolio_risk_summary(
            max_portfolio_risk_usd=self.max_portfolio_risk_usd,
            max_cluster_risk_usd=self.max_cluster_risk_usd,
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

    def __init__(self, store: C05StateStore, *, shared_llm_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
                 portfolio: Optional[PortfolioCoordinator] = None):
        self.store = store
        self.shared_llm_fn = shared_llm_fn
        self.portfolio = portfolio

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
            'portfolio_risk_capacity': self.portfolio.risk_capacity_summary() if self.portfolio is not None else None,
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


def _readiness_plan_digest(plan):
    encoded = json.dumps(plan, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _readiness_metric_record(view, plan, metric, now):
    value = view.metric(metric, now) or {}
    observed, available = value.get('event_ms'), value.get('available_ms')
    if sem._num(value.get('value')) is None or not (
        type(observed) is int and type(available) is int and 0 <= observed <= available <= now
    ):
        return None
    capability = metric['capability']
    lineage = value.get('source_lineage') or {}
    if capability in compiler.READINESS_DEPTH_CAPABILITIES:
        if (lineage.get('symbol') != metric['symbol'] or not value.get('observation_sha256')
                or lineage.get('source') not in ('binance_fapi_rest', 'native_public_orderbook')
                or lineage.get('timestamp_basis') == 'receipt_only'):
            return None
    if capability.startswith('v4.'):
        expected_window = metric['params'].get('window_ms')
        lane, _ = view.hub.resolve_v4_lane_and_window(metric['lane'], capability=capability,
                                                      default_window_ms=expected_window)
        if (value.get('window_ms') != expected_window or value.get('lane') != lane
                or lineage.get('symbol') != metric['symbol'] or lineage.get('source') != 'collector_v4'
                or value.get('quality') not in ('complete', 'observed_contiguous', 'observed_contiguous_not_reconciled',
                                               'verified_zero_trade', 'correction')):
            return None
    policy = plan.get('entry_policy') or {}
    policy_ages = {
        'live.bid': policy.get('max_bbo_age_ms') or 15_000,
        'live.ask': policy.get('max_bbo_age_ms') or 15_000,
        'live.spread_bps': policy.get('max_bbo_age_ms') or 15_000,
        'live.mark': policy.get('max_mark_age_ms') or 60_000,
        'live.index': policy.get('max_index_age_ms') or policy.get('max_mark_age_ms') or 60_000,
        'live.last': policy.get('max_tick_age_ms') or 300_000,
    }
    age = metric['max_age_ms']
    maximum = min(age, policy_ages.get(capability, age))
    if now > observed + maximum:
        return None
    record = {
        'kind': capability, 'symbol': metric['symbol'], 'lane': metric['lane'],
        'unit': compiler.readiness_metric_unit(metric), 'params': metric['params'],
        'observed_ms': observed, 'available_ms': available, 'value': value['value'],
        'valid_until_ms': observed + maximum,
        'source': value.get('source') or value.get('source_lineage'),
    }
    for field in ('observation_sha256', 'base_event_ms', 'window_ms', 'window_ms_actual', 'quality'):
        if field in value:
            record[field] = value[field]
    return record


def _readiness_record_current(hub, plan, ref, rec, now):
    """Verify exact discrete identity and preserve the bounded same-value live quote rule."""
    try:
        if not isinstance(rec, dict) or type(rec.get('valid_until_ms')) is not int or now > rec['valid_until_ms']:
            return False
        if ref == 'entry_sequence':
            current = hub.entry_sequence_status(plan, now)
            return bool(current and current['satisfied'] and current['witnesses'] == rec.get('witnesses'))
        metric = next((m for m in plan.get('metrics') or () if f"metric:{m['id']}" == ref), None)
        if metric is None:
            return False
        current = _readiness_metric_record(V2MetricView(hub), plan, metric, now)
        if not current:
            return False
        if metric['capability'].startswith('live.'):
            times = ('observed_ms', 'available_ms', 'valid_until_ms')
            return (current['observed_ms'] >= rec['observed_ms']
                    and current['available_ms'] >= rec['available_ms']
                    and all(current[key] == rec.get(key) for key in current if key not in times))
        return current == rec
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _readiness_evidence_ref(leaf):
    return 'entry_sequence' if leaf['kind'] == 'entry_sequence' else f"metric:{leaf['metric']['id']}"


def _readiness_comparison(leaf, record):
    if not record:
        return False
    if leaf['kind'] == 'entry_sequence':
        return bool(record.get('witnesses'))
    metric = leaf['metric']
    if (record.get('kind'), record.get('symbol'), record.get('lane'), record.get('params'), record.get('unit')) != (
        metric['capability'], metric['symbol'], metric['lane'], metric['params'], leaf['unit']
    ):
        return False
    if leaf.get('op'):
        value = sem._num(record.get('value'))
        return value is not None and compiler.OPS[leaf['op']](Decimal(str(record['value'])), Decimal(str(leaf['value'])))
    return True


def _readiness_evidence_path(node, evidence, worker_checks):
    """Return the first satisfied declared path, keeping qualifications scoped to that path."""
    kind = node['kind']
    if kind in ('all', 'any'):
        matched = []
        for child in node['conditions']:
            refs = _readiness_evidence_path(child, evidence, worker_checks)
            if refs is None:
                if kind == 'all':
                    return None
            elif kind == 'any':
                return refs
            else:
                matched.extend(refs)
        return matched if kind == 'all' else None
    ref = _readiness_evidence_ref(node)
    worker_owned = bool(node.get('recheck'))
    record = (worker_checks if worker_owned else evidence).get(ref)
    return [node] if _readiness_comparison(node, record) else None


def _readiness_worker_checks(hub, plan, tree, now):
    """Refresh only explicitly deterministic comparisons, on the already acquired native book."""
    view = V2MetricView(hub)
    checks = {}
    for leaf in compiler.readiness_evidence_leaves(tree):
        if not leaf.get('recheck'):
            continue
        metric = leaf['metric']
        if metric not in (plan.get('metrics') or ()):
            continue
        record = _readiness_metric_record(view, plan, metric, now)
        if record:
            checks[_readiness_evidence_ref(leaf)] = record
    return checks


def _readiness_revalidated(hub, plan, receipt, now, *, exact_worker_checks=False):
    """Return qualified IDs and the fresh observations used by deterministic checks."""
    if not isinstance(receipt, dict) or receipt.get('evidence_contract_version') != 1:
        return {}
    try:
        requirements = compiler.readiness_requirements(plan)
        valid = {}
        for condition_id, condition in receipt['conditions'].items():
            tree = requirements.get(condition_id)
            if tree is None:
                continue
            evidence = condition['evidence']
            if not all(_readiness_record_current(hub, plan, ref, rec, now) for ref, rec in evidence.items()):
                continue
            # Track exactly the authored branch selected at dispatch.
            # A refreshed number cannot switch to another qualitative premise.
            current_checks = _readiness_worker_checks(hub, plan, tree, now)
            applied_checks = condition['worker_checks_at_confirmation']
            current_checks = {ref: current_checks[ref] for ref in applied_checks if ref in current_checks}
            branch = condition['selected_requirements']
            selected = {}
            for leaf in branch:
                ref = _readiness_evidence_ref(leaf)
                record = (current_checks if leaf.get('recheck') else evidence).get(ref)
                if not _readiness_comparison(leaf, record):
                    break
                selected[ref] = record
            else:
                if selected and (not exact_worker_checks or current_checks == applied_checks):
                    valid[condition_id] = selected
        return valid
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return {}


def _readiness_receipt_evidence_current(hub, plan, receipt, now):
    return set(_readiness_revalidated(hub, plan, receipt, now, exact_worker_checks=True)) == set(receipt['conditions'])


def _active_readiness_ids(store, prec, now, hub=None, observation_records=None):
    receipt = store.get_meta(f"readiness_adjudication:{prec['plan_id']}")
    if (
        not isinstance(receipt, dict) or type(receipt.get('confirmed_ms')) is not int
        or type(receipt.get('valid_until_ms')) is not int
        or not receipt['confirmed_ms'] <= now <= receipt['valid_until_ms']
        or receipt.get('plan_sha256') != _readiness_plan_digest(prec['plan'])
        or receipt.get('regime_revision') != store.current_regime_revision()
        or receipt.get('cluster_revision') != store.current_cluster_revision(prec['cluster_id'])
        or hub is None
    ):
        return ()
    records = _readiness_revalidated(hub, prec['plan'], receipt, now)
    if observation_records is not None:
        observation_records.update(records)
    return tuple(records)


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
        portfolio: Optional[PortfolioCoordinator] = None,
    ):
        self.store = store
        self.hub = hub
        self.shadow = shadow
        self.portfolio = portfolio
        self.max_tokens_24h = int(max_tokens_24h)
        self.max_usd_24h = float(max_usd_24h)
        self.p0_reserve_fraction = float(p0_reserve_fraction)
        self.tier3_llm_fn = tier3_llm_fn
        # P3: Persist wake cooldowns & episode outcomes in SQLite runtime_meta across restarts
        persisted_cd = self.store.get_meta('tier3_wake_cooldowns') or {}
        self._last_wake_by_plan: Dict[str, Tuple[int, Optional[float], str]] = {
            str(k): (int(v[0]), (float(v[1]) if v[1] is not None else None), str(v[2]))
            for k, v in persisted_cd.items()
            if isinstance(v, (list, tuple)) and len(v) == 3
        }
        persisted_ep = self.store.get_meta('tier3_episode_state') or {}
        self._episode_state: Dict[str, Dict[str, Any]] = {
            str(k): dict(v) for k, v in persisted_ep.items() if isinstance(v, dict)
        }
        self._in_flight: Dict[str, str] = {}

    @staticmethod
    def _episode_slot_key(plan_id: str, episode_key: str) -> str:
        return f'{plan_id}::{episode_key}'

    @staticmethod
    def _is_routine_reason(reason: Optional[str]) -> bool:
        r = str(reason or '')
        return r in (
            'reassessment_deadline_reached',
            'monitor_only_reassessment_due',
            'position_management_horizon_reached',
            'offline_gap_deadline_or_uncertainty',
            'monitor_only_promotion_review',
            'monitor_only_entry_sequence_completed',
        )

    def _has_material_change(
        self,
        prec: Dict[str, Any],
        *,
        prev_price: Optional[float],
        prev_regime_rev: Optional[int],
        prev_plan_rev: Optional[int],
        price: Optional[float],
    ) -> bool:
        """Detect material new evidence overriding routine reassessment deduplication (WP2/WP4)."""
        if prev_plan_rev is not None and int(prec['plan_revision']) != int(prev_plan_rev):
            return True
        dep = prec.get('dependency') or {}
        is_idio = (dep.get('btc_sensitivity') == 'low_idiosyncratic' and dep.get('eth_sensitivity') == 'low_idiosyncratic')
        cur_reg = self.store.current_regime_revision()
        if prev_regime_rev is not None and cur_reg != int(prev_regime_rev) and not is_idio:
            return True
        wakes = (prec.get('plan') or {}).get('wake_triggers') or {}
        min_move_bps = float(wakes.get('material_change_bps') or (50.0 if prec['state'] in OPEN_POSITION_STATES else 0.0))
        if min_move_bps > 0 and prev_price and price and prev_price > 0:
            move_bps = abs(price - prev_price) / prev_price * 10_000.0
            if move_bps >= min_move_bps:
                return True
        # For open positions, critical proximity to protective stop or final target is always material
        if prec['state'] in OPEN_POSITION_STATES and price and price > 0:
            pos = self.store.get_open_position(prec['plan_id'])
            sat = (prec.get('plan') or {}).get('stops_and_targets') or {}
            stop_lv = (pos or {}).get('stop_level') or sat.get('stop_level')
            if stop_lv is not None and float(stop_lv) > 0:
                stop_dist_bps = abs(price - float(stop_lv)) / float(stop_lv) * 10_000.0
                prev_stop_dist = (abs(prev_price - float(stop_lv)) / float(stop_lv) * 10_000.0) if prev_price else 9999.0
                if stop_dist_bps <= 35.0 and prev_stop_dist > 35.0:
                    return True
        return False

    def record_episode_outcome(
        self,
        plan_id: str,
        *,
        episode_key: str,
        outcome: str,
        price: Optional[float] = None,
        reason: Optional[str] = None,
        next_eligible_ms: Optional[int] = None,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Persist episode-aware consultation outcome & bounded retry backoff (WP2/WP4)."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        prec = self.store.get_plan(plan_id)
        is_open = bool(prec and prec['state'] in OPEN_POSITION_STATES)
        wakes = ((prec or {}).get('plan') or {}).get('wake_triggers') or {}
        cooldown = int(wakes.get('adaptive_cooldown_ms') or 0)
        skey = self._episode_slot_key(plan_id, episode_key)
        prev = self._episode_state.get(skey) or {}
        prev_fails = int(prev.get('consecutive_failures') or 0)

        if outcome in ('deferred_evidence', 'rejected', 'expired'):
            fails = prev_fails + 1
            if outcome == 'deferred_evidence':
                base_ms = 15_000
                cap_ms = 120_000 if is_open else 300_000
            else:
                base_ms = 30_000 if is_open else 60_000
                cap_ms = min(max(cooldown, 120_000), 300_000) if is_open else max(cooldown, 600_000)
            delay_ms = min(cap_ms, base_ms * (2 ** min(fails - 1, 5)))
            eff_next = int(next_eligible_ms) if next_eligible_ms is not None else (now + delay_ms)
        elif outcome == 'completed_continue':
            fails = 0
            default_cd = max(cooldown, 60_000) if is_open else max(cooldown, 300_000)
            eff_next = int(next_eligible_ms) if next_eligible_ms is not None else (now + default_cd)
        else:
            fails = 0
            eff_next = int(next_eligible_ms) if next_eligible_ms is not None else now

        rec = {
            'plan_id': plan_id,
            'episode_key': episode_key,
            'last_ts_ms': now,
            'last_price': float(price) if price is not None else prev.get('last_price'),
            'last_outcome': outcome,
            'last_reason': reason or prev.get('last_reason'),
            'consecutive_failures': fails,
            'next_eligible_ms': eff_next,
            'regime_rev_seen': self.store.current_regime_revision(),
            'plan_rev_seen': int(prec['plan_revision']) if prec else prev.get('plan_rev_seen'),
        }
        self._episode_state[skey] = rec
        # Keep bounded size (prune oldest if > 256)
        if len(self._episode_state) > 256:
            oldest = sorted(self._episode_state.items(), key=lambda kv: int(kv[1].get('last_ts_ms') or 0))
            for old_k, _ in oldest[:-256]:
                self._episode_state.pop(old_k, None)
        try:
            self.store.set_meta('tier3_episode_state', self._episode_state, ts_ms=now)
        except Exception:
            pass
        return rec

    def _schedule_continue_reassessment(
        self,
        prec: Dict[str, Any],
        response: Dict[str, Any],
        *,
        current_price: Optional[float],
        now_ms: int,
    ) -> Dict[str, Any]:
        """Compute & persist bounded reassessment schedule after a successful `continue` (WP4).

        - Honors explicit LLM-authored `next_reassessment_ts`, `next_reassessment_in_ms`,
          or `reassess_on_material_change_only=True`.
        - Uses a context-sensitive bounded fallback when the response omits scheduling.
        - NEVER silently extends `entry_expiry_ts` or `position_management_horizon_ts`,
          never revives terminal strategies, and never alters trading rules.
        """
        pid = prec['plan_id']
        plan = prec.get('plan') or {}
        clocks = plan.get('clocks') or {}
        wakes = plan.get('wake_triggers') or {}
        is_open = prec['state'] in OPEN_POSITION_STATES
        is_mon = (prec['state'] == 'MONITOR_ONLY')
        cooldown = int(wakes.get('adaptive_cooldown_ms') or 0)
        ceiling = clocks.get('position_management_horizon_ts') if is_open else clocks.get('entry_expiry_ts')
        ceiling_i = int(ceiling) if ceiling is not None else None

        mat_only = bool(response.get('reassess_on_material_change_only'))
        explicit_ts = response.get('next_reassessment_ts')
        explicit_delta = response.get('next_reassessment_in_ms')
        next_ts: Optional[int] = None
        basis = 'bounded_fallback_continue'

        if mat_only:
            basis = 'llm_material_change_only'
            next_ts = None
        elif isinstance(explicit_ts, (int, float)) and not isinstance(explicit_ts, bool) and int(explicit_ts) > now_ms:
            next_ts = int(explicit_ts)
            basis = 'llm_scheduled_ts'
        elif isinstance(explicit_delta, (int, float)) and not isinstance(explicit_delta, bool) and int(explicit_delta) > 0:
            next_ts = now_ms + int(explicit_delta)
            basis = 'llm_scheduled_delta'
        elif is_mon:
            # WP04: Event-driven default for MONITOR_ONLY when no explicit timer is requested
            mat_only = True
            basis = 'monitor_only_material_change_default'
            next_ts = None
        else:
            if is_open:
                delay_ms = min(3_600_000, max(900_000, cooldown if cooldown > 0 else 900_000))
            else:
                delay_ms = min(5_400_000, max(900_000, cooldown if cooldown > 0 else 1_800_000))
            next_ts = now_ms + delay_ms
            basis = 'bounded_fallback_continue'

        # Never silently schedule past strategy expiry / horizon when that ceiling is still ahead!
        if next_ts is not None and ceiling_i is not None and ceiling_i > now_ms and next_ts > ceiling_i:
            next_ts = ceiling_i

        sched = {
            'plan_id': pid,
            'plan_revision': prec['plan_revision'],
            'acknowledged_deadline_ts': clocks.get('reassessment_deadline_ts'),
            'acknowledged_at_ms': now_ms,
            'next_reassessment_ts': next_ts,
            'material_change_only': mat_only,
            'basis': basis,
            'price_at_ack': float(current_price) if current_price is not None else None,
            'regime_rev_at_ack': self.store.current_regime_revision(),
        }
        self.store.set_reassessment_schedule(pid, sched, ts_ms=now_ms)
        # WP3.1: Acknowledge any active persistent management/wake expression latches for this plan
        # so unchanged persistent REASSESS expressions stop looping until reset, scheduled time, or material change!
        latches = dict(self.store.get_meta('tier3_rule_latches') or {})
        latch_prefix = f'{pid}:'
        changed = False
        cur_reg = self.store.current_regime_revision()
        for lkey, lval in list(latches.items()):
            if lkey.startswith(latch_prefix) and isinstance(lval, dict) and lval.get('active'):
                nl = dict(lval)
                nl['acknowledged_at_ms'] = now_ms
                nl['ack_price'] = float(current_price) if current_price is not None else nl.get('ack_price')
                nl['ack_regime_rev'] = cur_reg
                nl['ack_plan_rev'] = int(prec['plan_revision'])
                nl['next_reassess_ts'] = next_ts
                nl['material_change_only'] = mat_only
                nl['urgent_stop_prox_fired'] = False
                latches[lkey] = nl
                changed = True
        if changed:
            self.store.set_meta('tier3_rule_latches', latches, ts_ms=now_ms)
        return sched

    def _priority_for(self, prec: Dict[str, Any], reason: str) -> str:
        # NEVER promote noisy pre-entry plans to P0!
        if prec['state'] in OPEN_POSITION_STATES:
            return 'P0'
        if reason in ('btc_regime_shock', 'imminent_entry', 'tier2_routed'):
            return 'P1'
        return 'P2'

    def should_throttle_wake(
        self,
        prec: Dict[str, Any],
        *,
        episode_key: str,
        price: Optional[float],
        now_ms: int,
        reason: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Episode-aware anti-thrashing for BOTH pre-entry and OPEN_POSITION states (WP2).

        - Prevents repeated identical consultations after `continue`, rejections, expirations,
          or temporary evidence insufficiency.
        - Preserves immediate handling of genuinely new urgent developments and material new evidence.
        - NEVER auto-suspends or auto-cancels valid plans solely due to consultation count!
        """
        pid = prec['plan_id']
        if pid in self._in_flight:
            return True, 'in_flight_consultation_exists'
        wakes = prec['plan'].get('wake_triggers') or {}
        cooldown = int(wakes.get('adaptive_cooldown_ms') or 0)
        min_move_bps = float(wakes.get('material_change_bps') or 0.0)
        is_open = prec['state'] in OPEN_POSITION_STATES

        # 1. Per-episode outcome backoff / deduplication (applies to OPEN_POSITION_STATES too!)
        skey = self._episode_slot_key(pid, episode_key)
        ep_rec = self._episode_state.get(skey)
        if ep_rec is not None:
            next_elig = int(ep_rec.get('next_eligible_ms') or 0)
            last_out = str(ep_rec.get('last_outcome') or '')
            if reason == 'monitor_only_entry_sequence_completed' and last_out in ('completed_continue', 'completed_action'):
                if not self._has_material_change(
                    prec, prev_price=ep_rec.get('last_price'), prev_regime_rev=ep_rec.get('regime_rev_seen'),
                    prev_plan_rev=ep_rec.get('plan_rev_seen'), price=price,
                ):
                    return True, 'entry_sequence_episode_already_reviewed'
            if now_ms < next_elig:
                # Allow material new evidence to override routine/completed/rejected cooldowns
                # (for deferred_evidence, let backoff hold unless a genuinely different urgent episode arrives)
                if last_out != 'deferred_evidence' and self._has_material_change(
                    prec,
                    prev_price=ep_rec.get('last_price'),
                    prev_regime_rev=ep_rec.get('regime_rev_seen'),
                    prev_plan_rev=ep_rec.get('plan_rev_seen'),
                    price=price,
                ):
                    return False, None
                if last_out == 'deferred_evidence':
                    return True, 'evidence_deferral_backoff'
                if last_out in ('rejected', 'expired'):
                    return True, f'episode_failure_backoff:{last_out}'
                if is_open:
                    return True, 'open_position_episode_dedup'
                return True, 'episode_dedup_cooldown'

        # 2. Plan-level cooldown / material-change gate
        prev = self._last_wake_by_plan.get(pid)
        if prev is not None:
            prev_ts, prev_px, prev_ep = prev
            if is_open:
                # For OPEN_POSITION_STATES, never blanket-block genuinely NEW urgent episodes!
                # Deduplicate identical routine episode repeats within cooldown unless material change occurred.
                if prev_ep == episode_key and self._is_routine_reason(reason):
                    eff_cd = max(cooldown, 60_000)
                    if (now_ms - prev_ts) < eff_cd:
                        if not self._has_material_change(
                            prec, prev_price=prev_px, prev_regime_rev=None, prev_plan_rev=None, price=price,
                        ):
                            return True, 'open_position_episode_dedup'
            else:
                # A shared regime assessment or an imminent entry is a new
                # decision episode even if an unrelated routine review just ran.
                if prev_ep != episode_key and self._priority_for(prec, reason) == 'P1':
                    return False, None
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
        snapshot = {
            'plan_revision': prec['plan_revision'],
            'market_regime_revision': self.store.current_regime_revision(),
            'correlated_cluster_revision': self.store.current_cluster_revision(prec['cluster_id']),
            'symbol_price_band': [band_lo, band_hi],
            'data_freshness_ok': bool(data_freshness_ok),
            'deadline_ms': deadline_ms if deadline_ms is not None else (now_ms + 300_000),
        }
        plan = prec['plan']
        if prec['state'] in ACTIVE_PRE_ENTRY_STATES and compiler.readiness_qualitative_ids(plan):
            evidence = {}
            view = V2MetricView(self.hub)
            scope = {ref for tree in compiler.readiness_requirements(plan).values()
                     for leaf in compiler.readiness_evidence_leaves(tree)
                     if (ref := _readiness_evidence_ref(leaf)) != 'entry_sequence'}
            for metric in plan.get('metrics') or ():
                ref = f"metric:{metric['id']}"
                if ref not in scope:
                    continue
                try:
                    record = _readiness_metric_record(view, plan, metric, now_ms)
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if record:
                    evidence[ref] = record
            sequence = self.hub.entry_sequence_status(plan, now_ms)
            if sequence and sequence['satisfied']:
                source = plan['strategy_source']['entry_sequence']
                evidence['entry_sequence'] = {
                    'kind': 'closed_entry_sequence', 'symbol': prec['symbol'],
                    'witnesses': sequence['witnesses'],
                    'valid_until_ms': sequence['witnesses'][-1]['close_ms'] + source['completion_ttl_ms'],
                }
            snapshot.update(
                readiness_evidence=evidence,
                readiness_binding={'plan_id': prec['plan_id'], 'plan_sha256': _readiness_plan_digest(plan), 'issued_ms': now_ms},
            )
        return snapshot

    def _readiness_status(self, plan, current, now):
        evidence = current.get('readiness_evidence') or {}
        normal_checkpoint = (self.store.get_meta('application_restrictive_checkpoint') or {}).get('state')
        details = {}
        for condition, tree in compiler.readiness_requirements(plan).items():
            if tree is None:
                details[condition] = {'status': 'unresolved', 'reason': 'authoritative_C04_evidence_declaration_missing'}
                continue
            status = {}
            for leaf in compiler.readiness_evidence_leaves(tree):
                ref = _readiness_evidence_ref(leaf)
                if ref in evidence:
                    state = 'available' if _readiness_comparison(leaf, evidence[ref]) else 'comparison_failed'
                elif leaf['kind'] == 'entry_sequence':
                    state = 'awaiting_sequence'
                else:
                    metric = leaf['metric']
                    capability = metric['capability']
                    native = self.hub.native_client is not None
                    budget = self.hub.native_budget_status() or {}
                    if capability in compiler.READINESS_DEPTH_CAPABILITIES and self.hub.latest_l2_record(
                        metric['symbol'], now_ms=now, max_age_ms=metric['max_age_ms'],
                    ):
                        state = 'insufficient_qualified_depth'
                    elif capability.startswith('v4.'):
                        state = 'scheduled' if self.hub.collector_v4_path is not None else 'unavailable'
                    elif native and (budget.get('degraded') or normal_checkpoint in ('soft_exceeded', 'hard_exceeded')):
                        state = 'budget_exhausted'
                    else:
                        state = 'scheduled' if native else 'unavailable'
                status[ref] = state
            available = _readiness_evidence_path(tree, evidence, evidence) is not None
            details[condition] = {'status': 'available' if available else 'waiting', 'observations': status,
                                  'requirements': tree}
        return details


    def _readiness_receipt(self, prec, plan, snapshot, response, *, now, request_id):
        """Bind the professional judgment to dispatch evidence issued by this host."""
        authored = compiler.readiness_requirements(prec['plan'])
        supplied = response.get('readiness_adjudications', [])
        if not isinstance(supplied, list) or len(supplied) > min(32, len(authored)):
            raise ValueError('invalid readiness adjudication list')
        if not supplied:
            return None
        binding = snapshot.get('readiness_binding') or {}
        issued_ms = binding.get('issued_ms')
        if (binding.get('plan_id') != prec['plan_id'] or binding.get('plan_sha256') != _readiness_plan_digest(prec['plan'])
                or type(issued_ms) is not int or not 0 <= issued_ms <= now):
            raise ValueError('readiness evidence belongs to a different plan or decision time')
        evidence = snapshot.get('readiness_evidence') or {}
        conditions = {}
        expiry = int(snapshot['deadline_ms'])
        for item in supplied:
            if not isinstance(item, dict) or set(item) != {'condition_id', 'evidence_ids', 'finding'}:
                raise ValueError('readiness adjudication requires condition_id, evidence_ids and finding')
            condition_id, refs, finding = item['condition_id'], item['evidence_ids'], item['finding']
            if not isinstance(condition_id, str) or condition_id not in authored or condition_id in conditions:
                raise ValueError('condition_id must be a unique authored qualitative readiness condition')
            tree = authored[condition_id]
            if tree is None:
                raise ValueError(f'{condition_id}: C04 readiness evidence is unresolved; publish an authoritative evidence declaration')
            if not isinstance(finding, str) or not finding.strip() or len(finding) > 1000:
                raise ValueError('readiness adjudication requires a bounded decision-specific finding')
            if (not isinstance(refs, list) or len(refs) > 16 or any(not isinstance(ref, str) for ref in refs)
                    or len(set(refs)) != len(refs)):
                raise ValueError('readiness adjudication requires unique named dispatch evidence')
            leaves = list(compiler.readiness_evidence_leaves(tree))
            allowed_refs = {_readiness_evidence_ref(leaf) for leaf in leaves if not leaf.get('recheck')}
            worker_refs = {_readiness_evidence_ref(leaf) for leaf in leaves if leaf.get('recheck')}
            records = {}
            for ref in refs:
                if ref not in allowed_refs:
                    raise ValueError(f'{condition_id}: {ref} is not authorized qualitative evidence for this requirement')
                rec = evidence.get(ref)
                if not rec or now > rec['valid_until_ms']:
                    raise ValueError('cited readiness evidence was absent at dispatch or has expired')
                if not _readiness_record_current(self.hub, prec['plan'], ref, rec, now):
                    if ref == 'entry_sequence':
                        raise ValueError('cited entry sequence is no longer the active closed sequence')
                    raise ValueError('cited readiness observation is no longer eligible or has been corrected')
                if not _readiness_record_current(self.hub, plan, ref, rec, now):
                    raise ValueError('proposed change does not preserve the cited readiness observation')
                records[ref] = rec
            dispatch_checks = {ref: evidence[ref] for ref in worker_refs if ref in evidence}
            path = _readiness_evidence_path(tree, records, dispatch_checks)
            if path is None:
                raise ValueError(f'{condition_id}: dispatch evidence does not satisfy the authored readiness requirement')
            stable = {_readiness_evidence_ref(leaf): records[_readiness_evidence_ref(leaf)]
                      for leaf in path if not leaf.get('recheck')}
            # Recheck the selected comparisons, using the record actually
            # available now rather than prolonging the dispatch observation.
            worker_now = _readiness_worker_checks(self.hub, plan, tree, now)
            used_at_dispatch = {}
            used_at_confirmation = {}
            for leaf in path:
                if leaf.get('recheck'):
                    ref = _readiness_evidence_ref(leaf)
                    if not _readiness_comparison(leaf, worker_now.get(ref)):
                        raise ValueError(f'{condition_id}: current book is unavailable, too thin, stale or above the authored cost bound')
                    used_at_dispatch[ref] = dispatch_checks[ref]
                    used_at_confirmation[ref] = worker_now[ref]
            expiry = min([expiry, *(rec['valid_until_ms'] for rec in stable.values())])
            conditions[condition_id] = {'finding': finding.strip(), 'evidence': stable, 'selected_requirements': path,
                                        'worker_checks_at_dispatch': used_at_dispatch,
                                        'worker_checks_at_confirmation': used_at_confirmation}
        return {
            'evidence_contract_version': 1,
            'conditions': conditions, 'request_id': request_id,
            'source_plan_id': prec['plan_id'], 'source_plan_revision': prec['plan_revision'],
            'confirmed_ms': now, 'valid_until_ms': expiry, 'plan_sha256': _readiness_plan_digest(plan),
            'regime_revision': self.store.current_regime_revision(),
            'cluster_revision': self.store.current_cluster_revision(prec['cluster_id']),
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
        # WP1.5: Separate pre-entry thesis invalidation from open-position stop protection & closed-bar semantics!
        # - For OPEN positions: protective `stop_level` governs deterministic exit (if breached, Tier 1 closes to
        #   SIM_CLOSED -> terminal_state rejects). An intrabar dip past `invalidation_level` while still above
        #   `stop_level` MUST NOT block protective/management Tier 3 responses!
        # - For pre-entry plans with closed-bar-only `invalidation_expr`: only `hard_wick_invalidation_level`
        #   applies intrabar; do not falsely reject on a transient spot wick!
        plan_obj = prec.get('plan') or {}
        sat = plan_obj.get('stops_and_targets') or {}
        if prec['state'] not in OPEN_POSITION_STATES:
            expiry_ms = (plan_obj.get('clocks') or {}).get('entry_expiry_ts')
            if type(expiry_ms) is int and now_ms >= expiry_ms:
                hard_reasons.append('entry_expired_during_latency')
            inv_expr = plan_obj.get('invalidation_expr')
            metrics_map = {m['id']: m for m in (plan_obj.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
            inv_uses_closed_only = bool(
                inv_expr is not None
                and compiler._expr_uses_capability_prefix(inv_expr, metrics_map, ('bar.', 'math.', 'v4.'))
                and not compiler._expr_uses_capability_prefix(inv_expr, metrics_map, ('live.',))
            )
            source = plan_obj.get('strategy_source') or {}
            source_typed_invalidation = (source.get('typed_conditions') or {}).get('invalidation') is not None
            if source.get('closed_invalidation') or source_typed_invalidation:
                inv_uses_closed_only = True
                if inv_expr is not None and engine.eval_expr(inv_expr, metrics_map, V2MetricView(self.hub), now_ms, temporal_mode='forward_transition', activation_ms=prec.get('created_ms')) is True:
                    hard_reasons.append('closed_bar_invalidation_confirmed_during_latency')
            eff_inv_lv = sat.get('hard_wick_invalidation_level') if inv_uses_closed_only else sat.get('invalidation_level')
            if current_price is not None and eff_inv_lv is not None:
                crossed = (current_price <= float(eff_inv_lv)) if prec['direction'] == 'long' else (current_price >= float(eff_inv_lv))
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

    def request_targeted_c04_refresh_for_plan(
        self,
        plan_id: str,
        *,
        reason: str,
        now_ms: Optional[int] = None,
        cooldown_ms: int = 900_000,
        max_refresh_count: int = 3,
        ttl_ms: int = 3_600_000,
        allow_recursive: bool = False,
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Persistently enqueue a bounded, non-recursive targeted C04 refresh for a MONITOR_ONLY plan."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        prec = self.store.get_plan(plan_id)
        if prec is None:
            raise C05StateError(f'unknown plan_id: {plan_id}')
        plan = prec.get('plan') or {}
        et = plan.get('entry_and_triggers') or {}
        has_exec = bool(
            et.get('entry_price')
            or et.get('trigger_price')
            or et.get('limit_price')
            or (isinstance(et.get('entry_region'), dict) and et['entry_region'].get('low') is not None and et['entry_region'].get('high') is not None and prec['state'] != 'MONITOR_ONLY')
        )
        if has_exec:
            return {'accepted': False, 'enqueued': False, 'reason': 'executable_scenario_already_present', 'execution_authorized': False}
        return self.store.enqueue_targeted_c04_refresh(
            plan_id,
            symbol=prec.get('symbol') or plan.get('symbol') or '',
            plan_revision=int(prec.get('plan_revision') or 1),
            reason=reason,
            packet={'context': extra_context or {}, 'plan_state': prec['state']},
            now_ms=now,
            cooldown_ms=cooldown_ms,
            max_refresh_count=max_refresh_count,
            ttl_ms=ttl_ms,
            allow_recursive=allow_recursive,
        )

    def apply_response(
        self,
        plan_id: str,
        *,
        snapshot: Dict[str, Any],
        response: Dict[str, Any],
        current_price: Optional[float],
        data_freshness_ok: bool = True,
        now_ms: Optional[int] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically validate 6-field staleness + remaining opportunity + risk invariants and commit action."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        prec = self.store.get_plan(plan_id)
        if prec is None:
            raise C05StateError(f'unknown plan_id: {plan_id}')
        action = response.get('action')
        v = self.validate_6_fields(prec, snapshot, current_price=current_price, data_freshness_ok=data_freshness_ok, now_ms=now)
        if v['status'] != 'valid':
            # WP04: Non-mutating 'continue' on non-open watch/monitor plans is exempt from price_moved_outside_band when no hard invalidation exists
            if (
                action == 'continue'
                and prec['state'] not in OPEN_POSITION_STATES
                and v.get('status') == 'relevance_reevaluate'
                and not v.get('hard_reasons')
                and v.get('relevance_reasons') == ['price_moved_outside_band']
            ):
                v = {'status': 'valid', 'hard_reasons': [], 'relevance_reasons': [], 'exempted_continue_band': True}
            else:
                return {'applied': False, 'validation': v, 'execution_authorized': False}
        allowed = {'continue', 'confirm_qualitative', 'revise_plan', 'promote_monitor_only', 'suspend', 'resume', 'cancel', 'shadow_manage_action', 'request_evidence', 'fork_new_plan'}
        if action not in allowed:
            raise C05StateError(f'unsupported Tier 3 action: {action!r}')

        if action == 'continue':
            sched = self._schedule_continue_reassessment(prec, response, current_price=current_price, now_ms=now)
            return {
                'applied': True,
                'action': 'continue',
                'plan_revision': prec['plan_revision'],
                'reassessment_schedule': sched,
                'validation': v,
                'execution_authorized': False,
            }
        if action == 'confirm_qualitative':
            # Recalculate decision-critical remaining opportunity before applying delayed pre-entry confirmation!
            if prec['state'] in ACTIVE_PRE_ENTRY_STATES and current_price is not None:
                guard = sem.evaluate_missed_move_guard(
                    prec['plan'], direction=prec['direction'] or 'long', current_price=current_price,
                    working_order=self.store.get_meta(f'working_order:{plan_id}') or None,
                )
                if guard['breached'] is True:
                    return {
                        'applied': False,
                        'validation': {'status': 'hard_incompatible', 'hard_reasons': ['remaining_opportunity_eroded_during_latency'],
                                       'relevance_reasons': [], 'missed_move_reason': guard['reason']},
                        'remaining_r_ratio': guard['remaining_r'],
                        'execution_authorized': False,
                    }
            receipt = None
            if 'readiness_adjudications' in response:
                if response.get('verdict') != 'confirm':
                    return {'applied': False, 'validation': {'status': 'readiness_adjudication_requires_confirmation'},
                            'execution_authorized': False}
                try:
                    receipt = self._readiness_receipt(prec, prec['plan'], snapshot, response, now=now, request_id=request_id)
                except ValueError as exc:
                    return {'applied': False, 'validation': {'status': 'invalid_readiness_adjudication', 'reason': str(exc)},
                            'execution_authorized': False}
            with self.store.atomic():
                current = self.store.get_plan(plan_id)
                if current['plan_revision'] != snapshot['plan_revision']:
                    return {'applied': False, 'validation': {'status': 'plan_revision_changed'}, 'execution_authorized': False}
                # Re-bind at commit: an observation superseded between receipt
                # generation and this transaction must not be stored as active.
                if receipt and (
                    receipt['regime_revision'] != self.store.current_regime_revision()
                    or receipt['cluster_revision'] != self.store.current_cluster_revision(current['cluster_id'])
                ):
                    return {'applied': False, 'validation': {'status': 'confirmation_evidence_context_changed'},
                            'execution_authorized': False}
                if receipt and not _readiness_receipt_evidence_current(self.hub, current['plan'], receipt, now):
                    return {'applied': False, 'validation': {'status': 'invalid_readiness_adjudication',
                            'reason': 'cited readiness observation superseded before confirmation commit'},
                            'execution_authorized': False}
                if receipt and current['state'] in ('ARMED', 'CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED'):
                    receipt_key = f'readiness_adjudication:{plan_id}'
                    previous = self.store.get_meta(receipt_key) or {}
                    if request_id is not None and previous.get('request_id') == request_id:
                        return {'applied': False, 'validation': {'status': 'duplicate_readiness_reply'},
                                'execution_authorized': False}
                    self.store.set_meta(receipt_key, receipt, ts_ms=now)
                self.store.record_event_idempotent(
                    f't3conf:{plan_id}:{prec["plan_revision"]}:{now}', 'QUALITATIVE_CONFIRMED',
                    plan_id=plan_id, payload={'verdict': response.get('verdict'), 'reason': response.get('reason'),
                                              'readiness_adjudication': receipt}, ts_ms=now,
                )
            return {'applied': True, 'action': 'confirm_qualitative', 'verdict': response.get('verdict'), 'execution_authorized': False}
        if action == 'revise_plan':
            updates = response.get('updates') or {}
            if isinstance(updates, dict) and 'strategy_source' in updates and updates['strategy_source'] != prec['plan'].get('strategy_source'):
                return {'applied': False, 'validation': {'status': 'immutable_strategy_source'}, 'execution_authorized': False}
            # WP1 1.01/1.02: Use the EXACT same schema-aware deep-merge helper for validation
            # and persistence so the validated strategy is guaranteed identical to what is saved.
            merged_plan = store_mod.merge_plan_updates(
                prec['plan'],
                updates,
                drop_none_keys=False,
                bump_dependency_revision=('market_dependency_profile' in updates and isinstance(updates.get('market_dependency_profile'), dict)),
            )
            if merged_plan.get('disposition') != prec['plan'].get('disposition'):
                return {'applied': False, 'validation': {'status': 'immutable_disposition_use_transition'},
                        'execution_authorized': False}
            has_open = self.store.get_open_position(plan_id) is not None
            revision_receipt = None
            if not has_open and 'readiness_adjudications' in response:
                try:
                    revision_receipt = self._readiness_receipt(prec, merged_plan, snapshot, response, now=now, request_id=request_id)
                except ValueError as exc:
                    return {'applied': False, 'validation': {'status': 'invalid_readiness_adjudication', 'reason': str(exc)},
                            'execution_authorized': False}
            val_res = compiler.validate_plan_v2(
                merged_plan, bundle_id=prec['bundle_id'], decision_ms=now, now_ms=now,
                has_open_position=has_open, direction=prec.get('direction'),
                confirmed_source_ids=(revision_receipt or {}).get('conditions', ()),
            )
            if not val_res['valid']:
                return {
                    'applied': False,
                    'validation': {'status': 'invalid_revision_contract', 'errors': val_res['errors']},
                    'execution_authorized': False,
                }
            # C05-WORKING-ORDER-GUARD-07: Distinguish non-execution revisions, retained resting orders,
            # repricing, and pre-entry execution revisions without weakening risk or missed-move guards.
            wo_cur = self.store.get_meta(f'working_order:{plan_id}') if prec['state'] == 'SIM_ORDER_SUBMITTED' else None
            exec_ctx = _classify_revision_execution_context(
                prec['plan'], merged_plan, state=prec['state'], working_order=wo_cur,
            )
            if prec['state'] in ACTIVE_PRE_ENTRY_STATES and current_price is not None and exec_ctx != 'non_execution_revision':
                wo_for_guard = wo_cur if exec_ctx == 'retained_working_order' else None
                guard_m = sem.evaluate_missed_move_guard(
                    merged_plan, direction=prec['direction'] or 'long', current_price=current_price,
                    working_order=wo_for_guard,
                )
                if guard_m['breached'] is True and str(guard_m['reason']).startswith('remaining_r_below_guard'):
                    return {
                        'applied': False,
                        'validation': {
                            'status': 'hard_incompatible',
                            'hard_reasons': ['revised_remaining_r_below_guard'],
                            'relevance_reasons': [],
                            'missed_move_reason': guard_m['reason'],
                            'execution_context': exec_ctx,
                            'basis': (guard_m.get('detail') or {}).get('basis'),
                        },
                        'remaining_r_ratio': guard_m['remaining_r'],
                        'execution_context': exec_ctx,
                        'execution_authorized': False,
                    }
            # Revision and replacement receipt commit under the same plan CAS.
            with self.store.atomic():
                if revision_receipt is not None and (
                    revision_receipt['regime_revision'] != self.store.current_regime_revision()
                    or revision_receipt['cluster_revision'] != self.store.current_cluster_revision(prec['cluster_id'])
                    or not _readiness_receipt_evidence_current(self.hub, merged_plan, revision_receipt, now)
                ):
                    return {'applied': False, 'validation': {'status': 'revision_evidence_context_changed'},
                            'execution_authorized': False}
                updated = self.store.revise_plan_in_place(
                    plan_id, expected_revision=snapshot['plan_revision'],
                    updates=updates,
                    reason=response.get('reason') or 'tier3_revision',
                    is_protective=False,
                    max_cluster_risk_usd=(self.portfolio.max_cluster_risk_usd if self.portfolio is not None else None),
                    ts_ms=now,
                )
                if revision_receipt is not None:
                    self.store.set_meta(f'readiness_adjudication:{plan_id}', revision_receipt, ts_ms=now)
            # Keep working_order limit synced when an explicit repricing revision updates the resting limit price.
            if exec_ctx == 'repricing_working_order' and isinstance(wo_cur, dict):
                new_lim = sem.resting_price(merged_plan, prec['direction'] or 'long')
                if new_lim is not None and float(new_lim) != float(wo_cur['working_limit_price']):
                    wo_upd = dict(wo_cur)
                    wo_upd['working_limit_price'] = float(new_lim)
                    wo_upd['last_reprice_ms'] = now
                    wo_upd['reprice_count'] = int(wo_upd.get('reprice_count') or 0) + 1
                    wo_upd.pop('last_reprice_defer_sig', None)
                    self.store.set_meta(f'working_order:{plan_id}', wo_upd, ts_ms=now)
            if isinstance(updates.get('clocks'), dict) and 'reassessment_deadline_ts' in updates['clocks']:
                self.store.clear_reassessment_schedule(plan_id, ts_ms=now)
            return {'applied': True, 'action': 'revise_plan', 'plan_revision': updated['plan_revision'], 'execution_context': exec_ctx, 'execution_authorized': False}
        if action == 'promote_monitor_only':
            # RC5 §18: Promote MONITOR_ONLY -> ARMED ONLY with valid economics, consistency & risk headroom.
            if prec['state'] != 'MONITOR_ONLY':
                return {
                    'applied': False,
                    'validation': {'status': 'hard_incompatible', 'hard_reasons': [f'not_monitor_only:{prec["state"]}'], 'relevance_reasons': []},
                    'execution_authorized': False,
                }
            # WP1 1.01/1.02: Reuse shared schema-aware merge helper across all mutation paths.
            updates = response.get('updates') or response.get('plan') or {}
            if isinstance(updates, dict) and 'strategy_source' in updates and updates['strategy_source'] != prec['plan'].get('strategy_source'):
                return {'applied': False, 'validation': {'status': 'immutable_strategy_source'}, 'execution_authorized': False}
            merged_plan = store_mod.merge_plan_updates(prec['plan'], updates, drop_none_keys=True)
            merged_plan['disposition'] = 'prepare'
            merged_plan['execution_authorized'] = False
            eff_dir = response.get('direction') or merged_plan.get('direction') or prec.get('direction')
            if eff_dir != (merged_plan.get('direction') or prec.get('direction')):
                return {'applied': False, 'validation': {'status': 'promotion_direction_conflicts_with_plan'},
                        'execution_authorized': False}
            try:
                receipt = self._readiness_receipt(prec, merged_plan, snapshot, response, now=now, request_id=request_id)
            except ValueError as exc:
                return {'applied': False, 'validation': {'status': 'invalid_readiness_adjudication', 'reason': str(exc)},
                        'execution_authorized': False}
            val_res = compiler.validate_plan_v2(
                merged_plan, bundle_id=prec['bundle_id'], decision_ms=now, now_ms=now,
                has_open_position=False, direction=eff_dir,
                confirmed_source_ids=(receipt or {}).get('conditions', ()),
            )
            if not val_res['valid']:
                return {
                    'applied': False,
                    'validation': {'status': 'invalid_promotion_contract', 'errors': val_res['errors']},
                    'execution_authorized': False,
                }
            typed = (merged_plan.get('strategy_source') or {}).get('typed_conditions') or {}
            if typed.get('invalidation') is not None or typed.get('readiness') is not None:
                metrics = {metric['id']: metric for metric in merged_plan.get('metrics') or ()}
                view = V2MetricView(self.hub)
                required_verdicts = (
                    ('invalidation', 'invalidation_expr', False),
                    ('readiness', 'confirmation_expr', True),
                )
                for condition, expression, required in required_verdicts:
                    if typed.get(condition) is None:
                        continue
                    expr = merged_plan.get(expression)
                    verdict = engine.eval_expr(expr, metrics, view, now) if expr is not None else condition == 'readiness'
                    if verdict is not required:
                        return {
                            'applied': False,
                            'validation': {'status': f'c04_{condition}_not_verified_at_promotion'},
                            'execution_authorized': False,
                        }
            sequence_status = self.hub.entry_sequence_status(merged_plan, now)
            if sequence_status is not None and not sequence_status['satisfied']:
                return {
                    'applied': False,
                    'validation': {'status': 'entry_sequence_unconfirmed', 'entry_sequence_status': sequence_status},
                    'execution_authorized': False,
                }
            if current_price is not None:
                guard_p = sem.evaluate_missed_move_guard(merged_plan, direction=eff_dir, current_price=current_price)
                if guard_p['breached'] is True:
                    return {
                        'applied': False,
                        'validation': {'status': 'hard_incompatible', 'hard_reasons': ['promotion_missed_move_breached'],
                                       'relevance_reasons': [], 'missed_move_reason': guard_p['reason']},
                        'remaining_r_ratio': guard_p['remaining_r'],
                        'execution_authorized': False,
                    }
            # RC5-F11: Single atomic transaction covers parent supersession, child creation,
            # promotion event, AND compact decision evidence (zero orphaned events on rollback!).
            promo_key = f"{merged_plan.get('opportunity_id', prec['symbol'])}:promo:{snapshot['plan_revision']}"
            new_pid = compiler._plan_key(prec['bundle_id'], promo_key, merged_plan.get('scenario_id'))
            reason = response.get('reason') or 'tier3_promote_monitor_only'
            ev_id = f'promo:{plan_id}:{new_pid}'
            with self.store._tx() as conn:
                # Check capacity and conflicts inside the promotion transaction. Entry still reserves atomically.
                req_risk = float((merged_plan.get('sizing_and_costs') or {}).get('max_dollar_risk_usd') or 0.0)
                child_cluster = (merged_plan.get('cluster_ids') or [None])[0] if isinstance(merged_plan.get('cluster_ids'), list) else merged_plan.get('cluster_id')
                if self.portfolio is not None:
                    cap_sum = self.portfolio.risk_capacity_summary()
                    conflict_group = merged_plan.get('conflict_group')
                    if conflict_group and conflict_group in cap_sum['active_conflict_groups']:
                        return {
                            'applied': False,
                            'validation': {'status': 'active_conflict_group', 'conflict_group': conflict_group},
                            'execution_authorized': False,
                        }
                    rem_port = cap_sum.get('remaining_portfolio_risk_usd')
                    if rem_port is not None and req_risk > float(rem_port) + 1e-6:
                        return {
                            'applied': False,
                            'validation': {'status': 'portfolio_capacity_insufficient', 'requested_risk_usd': req_risk,
                                           'remaining_usd': rem_port},
                            'execution_authorized': False,
                        }
                    if child_cluster and cap_sum.get('max_cluster_risk_usd') is not None:
                        cl_rem = ((cap_sum.get('cluster_risk') or {}).get(child_cluster) or {}).get('remaining_risk_usd', cap_sum['max_cluster_risk_usd'])
                        if req_risk > float(cl_rem) + 1e-6:
                            return {
                                'applied': False,
                                'validation': {'status': 'cluster_capacity_insufficient', 'cluster_id': child_cluster,
                                               'requested_risk_usd': req_risk, 'remaining_usd': cl_rem},
                                'execution_authorized': False,
                            }
                cur_row = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
                if cur_row is None or cur_row['state'] != 'MONITOR_ONLY' or int(cur_row['plan_revision']) != int(snapshot['plan_revision']):
                    return {
                        'applied': False,
                        'validation': {'status': 'hard_incompatible', 'hard_reasons': ['monitor_only_state_or_revision_changed'], 'relevance_reasons': []},
                        'execution_authorized': False,
                    }
                if receipt is not None and (
                    receipt['regime_revision'] != self.store.current_regime_revision()
                    or receipt['cluster_revision'] != self.store.current_cluster_revision(prec['cluster_id'])
                ):
                    return {'applied': False, 'validation': {'status': 'promotion_evidence_context_changed'},
                            'execution_authorized': False}
                # Re-bind at commit: superseded evidence must not promote the
                # monitor-only plan into an executable child.
                if receipt is not None and not _readiness_receipt_evidence_current(self.hub, merged_plan, receipt, now):
                    return {'applied': False, 'validation': {'status': 'invalid_readiness_adjudication',
                            'reason': 'cited readiness observation superseded before promotion commit'},
                            'execution_authorized': False}
                dup_child = conn.execute('SELECT plan_id FROM plans WHERE plan_id=?', (new_pid,)).fetchone()
                if dup_child is not None:
                    return {
                        'applied': False,
                        'validation': {'status': 'duplicate_promotion', 'existing_plan_id': new_pid},
                        'execution_authorized': False,
                    }
                conn.execute(
                    "UPDATE plans SET state='SUPERSEDED', plan_revision=plan_revision+1, updated_ms=?, thesis_change_reason=? WHERE plan_id=?",
                    (now, reason, plan_id),
                )
                self.store._cancel_obsolete_host_requests_unlocked(
                    conn,
                    plan_id,
                    reason=f'plan_promoted:{new_pid}',
                    now_ms=now,
                    exclude_request_id=request_id,
                )
                lineage_id = cur_row['exposure_lineage_id'] or plan_id
                conn.execute(
                    """
                    INSERT INTO plans (
                        plan_id, bundle_id, parent_plan_id, exposure_lineage_id, plan_revision,
                        symbol, direction, cluster_id, conflict_group, state, profile_tier,
                        thesis_change_reason, owner_authorized_risk_usd, regime_revision_seen,
                        cluster_revision_seen, plan_json, dependency_json, decision_ledger_json,
                        created_ms, updated_ms
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, 'ARMED', 'sentinel', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_pid, prec['bundle_id'], plan_id, lineage_id,
                        prec['symbol'], eff_dir, child_cluster, merged_plan.get('conflict_group'),
                        reason, req_risk,
                        self.store.current_regime_revision(), self.store.current_cluster_revision(child_cluster),
                        json.dumps(merged_plan, separators=(',', ':')),
                        json.dumps(merged_plan.get('market_dependency_profile') or {}, separators=(',', ':')),
                        json.dumps([{'ts_ms': now, 'action': 'PROMOTED_FROM_MONITOR_ONLY', 'parent_plan_id': plan_id, 'reason': reason}], separators=(',', ':')),
                        now, now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO events(event_id, plan_id, position_id, ts_ms, event_type, epistemic_class, payload_json)
                    VALUES (?, ?, NULL, ?, 'MONITOR_ONLY_PROMOTED', 'observed_live_shadow_decision', ?)
                    """,
                    (ev_id, new_pid, now, json.dumps({'parent_plan_id': plan_id, 'risk_usd': req_risk, 'reason': reason,
                                                      'readiness_adjudication': receipt}, separators=(',', ':'))),
                )
                if receipt:
                    receipt = {**receipt, 'cluster_revision': self.store.current_cluster_revision(child_cluster)}
                    self.store.set_meta(f'readiness_adjudication:{new_pid}', receipt, ts_ms=now)
                import c05_decision_evidence as _de
                ev_rec = _de.build_decision_evidence(
                    'monitor_only_promoted', plan_id=new_pid, symbol=prec['symbol'],
                    plan_revision=1, state_from='MONITOR_ONLY', state_to='ARMED',
                    reason=reason, price=current_price,
                    evaluation_ms=now, transition_ms=now,
                    metrics={'risk_usd': req_risk, 'parent_plan_id': plan_id,
                             'confirmed_readiness_ids': sorted((receipt or {}).get('conditions', ()))},
                )
                self.store._insert_decision_evidence(conn, ev_rec, evidence_id=f'de-{ev_id}', ts_ms=now)
            return {'applied': True, 'action': 'promote_monitor_only', 'state': 'ARMED',
                    'plan_id': new_pid, 'parent_plan_id': plan_id, 'plan_revision': 1, 'execution_authorized': False}
        if action == 'suspend':
            updated = self.store.transition_plan(plan_id, 'SUSPENDED', expected_revision=snapshot['plan_revision'], reason=response.get('reason') or 'tier3_suspend', ts_ms=now)
            return {'applied': True, 'action': 'suspend', 'state': updated['state'], 'execution_authorized': False}
        if action == 'resume':
            if prec['state'] != 'SUSPENDED':
                return {'applied': False, 'validation': {'status': 'not_suspended'}, 'execution_authorized': False}
            if self.store.get_open_position(plan_id):
                target_st = 'SIM_POSITION_OPEN'
            elif prec['plan'].get('disposition') == 'monitor_only':
                target_st = 'MONITOR_ONLY'
            elif prec['plan'].get('disposition') == 'prepare':
                target_st = 'ARMED'
            else:
                return {'applied': False, 'validation': {'status': 'resume_requires_prepared_plan'},
                        'execution_authorized': False}
            updated = self.store.transition_plan(plan_id, target_st, expected_revision=snapshot['plan_revision'], reason=response.get('reason') or 'tier3_resume', ts_ms=now)
            return {'applied': True, 'action': 'resume', 'state': updated['state'], 'execution_authorized': False}
        if action == 'cancel':
            updated = self.store.transition_plan(
                plan_id, 'CANCELLED', expected_revision=snapshot['plan_revision'],
                reason=response.get('reason') or 'tier3_cancel', ts_ms=now,
                exclude_request_id=request_id,
            )
            return {'applied': True, 'action': 'cancel', 'state': updated['state'], 'execution_authorized': False}
        if action == 'request_evidence':
            requested_metrics = response.get('metric_ids', [])
            definitions = compiler.readiness_metric_specifications(prec['plan'])
            if (not isinstance(requested_metrics, list) or len(requested_metrics) > 16
                    or any(not isinstance(ref, str) or ref not in definitions for ref in requested_metrics)):
                return {'applied': False, 'validation': {'status': 'unsupported_evidence_request',
                        'reason': 'Use metric_ids declared by the authoritative C04 readiness requirement'},
                        'execution_authorized': False}
            for sym in response.get('symbols') or ():
                self.hub.add_dependency_symbol(sym)
            result = {'applied': True, 'action': 'request_evidence',
                      'requested_symbols': list(response.get('symbols') or ()), 'execution_authorized': False}
            if requested_metrics:
                current = self.snapshot_6_fields(prec, price=current_price, now_ms=now)
                states = self._readiness_status(prec['plan'], current, now)
                result['requested_metrics'] = {
                    ref: next((item['observations'][f'metric:{ref}'] for item in states.values()
                               if f'metric:{ref}' in item.get('observations', {})), 'unavailable')
                    for ref in requested_metrics
                }
            return result
        if action == 'shadow_manage_action':
            pos = self.store.get_open_position(plan_id)
            if pos is None:
                return {'applied': False, 'reason': 'no_open_position', 'execution_authorized': False}
            sub = response.get('manage_action')
            if sub in ('reduce', 'exit'):
                req_frac = 1.0 if sub == 'exit' else float(response.get('fraction', 0.5))
                # A response price is a reference for simulation. Qualified L2
                # supplies its own execution price and never receives synthetic slippage.
                explicit_reference = response.get('exit_price')
                if explicit_reference is not None:
                    ref_px = sem._num(explicit_reference)
                    if ref_px is None or ref_px <= 0:
                        raise C05StateError('exit_price must be a finite positive reference')
                else:
                    ref_px = float(current_price or pos['entry_avg_price'])
                fees = sem.resolve_plan_fee_and_slippage(prec['plan'])
                tk_m = self.hub.latest_tick(prec['symbol']) or {}
                bbo_ok = bool(tk_m.get('bbo_genuine')) and tk_m.get('bid') is not None and tk_m.get('ask') is not None
                l2_m = self.hub.latest_l2(prec['symbol'], now_ms=now, max_age_ms=15_000)
                use_bbo = bbo_ok and explicit_reference is None
                fill = shadow_mod.compute_market_fill_price(
                    direction=pos['direction'], is_entry=False, reference_price=ref_px,
                    notional_usd=pos['qty_remaining'] * req_frac * ref_px,
                    requested_base_qty=pos['qty_remaining'] * req_frac,
                    l2_book=l2_m, symbol=prec['symbol'],
                    synthetic_slippage_bps=fees['synthetic_slippage_bps'],
                    best_bid=(float(tk_m['bid']) if use_bbo else None),
                    best_ask=(float(tk_m['ask']) if use_bbo else None),
                    plan_assumed_slippage_bps=fees['assumed_slippage_bps'],
                )
                if explicit_reference is not None and fill['slippage_model'] == 'synthetic_fallback':
                    fill['reference_price_basis'] = 'explicit_response_price'
                eff_frac = (
                    req_frac * fill['filled_fraction']
                    if fill.get('slippage_model') == 'l2_depth_partial'
                    else req_frac
                )
                ex = self.shadow.exit_position(
                    position_id=pos['position_id'], event_id=f't3exit:{pos["position_id"]}:{now}',
                    exit_price=fill['fill_price'], fraction=eff_frac, reason=response.get('reason') or f'tier3_{sub}',
                    maker_bps=fees['maker_bps'], taker_bps=fees['taker_bps'],
                    slippage_model=fill['slippage_model'], slippage_bps=fill['slippage_bps'],
                    liquidity_measured=fill.get('liquidity_measured'),
                    fully_covered=fill.get('fully_covered'),
                    filled_fraction=fill.get('filled_fraction'),
                    filled_quantity=fill.get('filled_quantity'),
                    requested_fraction=req_frac,
                    residual_unfilled_notional_usd=fill.get('residual_notional_usd'),
                    reference_price_basis=fill.get('reference_price_basis'),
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
            raw_child = response.get('new_plan')
            if not isinstance(raw_child, dict):
                return {'applied': False, 'validation': {'status': 'invalid_fork_contract', 'errors': [{'path': 'new_plan', 'message': 'must be dict'}]}, 'execution_authorized': False}
            if prec['plan'].get('disposition') == 'monitor_only' and raw_child.get('disposition') == 'prepare':
                return {'applied': False, 'validation': {'status': 'monitor_only_requires_promotion'},
                        'execution_authorized': False}
            child_bundle = raw_child.get('bundle_id') or prec['bundle_id']
            if raw_child.get('symbol') != prec['symbol']:
                return {'applied': False, 'validation': {'status': 'invalid_fork_contract', 'errors': [{'path': 'symbol', 'message': f"fork symbol must match parent {prec['symbol']!r}"}]}, 'execution_authorized': False}
            has_open = self.store.get_open_position(plan_id) is not None
            source = prec['plan'].get('strategy_source')
            if 'strategy_source' in raw_child and raw_child['strategy_source'] != source:
                return {'applied': False, 'validation': {'status': 'immutable_strategy_source'}, 'execution_authorized': False}
            if source is not None:
                raw_child = {**raw_child, 'strategy_source': source}
            val_fork = compiler.validate_plan_v2(
                raw_child, bundle_id=child_bundle, decision_ms=now, now_ms=now, has_open_position=has_open,
            )
            if not val_fork['valid']:
                return {
                    'applied': False,
                    'validation': {'status': 'invalid_fork_contract', 'errors': val_fork['errors']},
                    'execution_authorized': False,
                }
            forked = self.store.fork_plan_with_position_continuity(
                plan_id, expected_revision=snapshot['plan_revision'],
                new_plan=raw_child,
                thesis_change_reason=response.get('thesis_change_reason') or 'tier3_thesis_fork',
                open_position_action=response.get('open_position_action', 'transfer'),
                max_cluster_risk_usd=(self.portfolio.max_cluster_risk_usd if self.portfolio is not None else None),
                exclude_request_id=request_id,
                ts_ms=now,
            )
            return {'applied': True, 'action': 'fork_new_plan', 'fork': forked, 'execution_authorized': False}
        raise C05StateError(f'unhandled action: {action}')

    def prepare_async_consultation(
        self,
        plan_id: str,
        *,
        reason: str,
        episode_key: str,
        est_tokens: int = 2000,
        est_usd: float = 0.02,
        now_ms: Optional[int] = None,
        allow_refresh: bool = True,
        max_tick_age_ms: Optional[int] = 300_000,
        check_host_queue: bool = True,
    ) -> Dict[str, Any]:
        """Validate pre-dispatch eligibility, reserve budget, snapshot 6 staleness fields, and build a host packet.

        WP1: Never reserves consultation budget or dispatches a consultation guaranteed to fail
        freshness or lifecycle validation (`data_freshness_ok=False`, terminal state, expired pre-entry,
        or existing equivalent in-flight request). Attempts selective single-symbol refresh when
        practical and defers recoverable evidence gaps with bounded backoff while keeping deterministic
        Tier 1 protection active.
        """
        live_clock = (now_ms is None)
        now = store_mod._now_ms() if live_clock else int(now_ms)
        prec = self.store.get_plan(plan_id)
        if prec is None or prec['state'] in TERMINAL_STATES:
            return {'ready': False, 'status': 'skipped_terminal_or_missing', 'stage': 'preparation', 'execution_authorized': False}
        # Pre-dispatch expiry check for pre-entry plans (open positions never expire via entry_expiry_ts)
        clocks = (prec.get('plan') or {}).get('clocks') or {}
        if prec['state'] in ACTIVE_PRE_ENTRY_STATES and clocks.get('entry_expiry_ts') and now >= int(clocks['entry_expiry_ts']):
            return {'ready': False, 'status': 'obsolete_entry_expired', 'stage': 'preparation', 'execution_authorized': False}
        if reason == 'monitor_only_entry_sequence_completed':
            seq_status = self.hub.entry_sequence_status(prec['plan'], now)
            if (
                prec['state'] != 'MONITOR_ONLY' or not seq_status or not seq_status['satisfied']
                or episode_key not in (f"monitor_sequence:{seq_status['witnesses'][0]['close_ms']}", f"monitor_sequence:{seq_status['witnesses'][0]['close_ms']}:{seq_status['witnesses'][-1]['close_ms']}")
            ):
                return {'ready': False, 'status': 'obsolete_entry_sequence', 'stage': 'preparation', 'execution_authorized': False}
        # Existing equivalent in-flight request check BEFORE budget reservation
        if check_host_queue:
            existing_hreq = self.store.get_active_host_request('tier3_consult', plan_id=plan_id)
            if existing_hreq is not None:
                return {'ready': False, 'status': 'duplicate_in_flight', 'request_id': existing_hreq['request_id'], 'stage': 'preparation', 'execution_authorized': False}
        sym = prec['symbol']
        tk = self.hub.latest_tick(sym)
        price = tk['last'] if tk else None
        throttled, why = self.should_throttle_wake(prec, episode_key=episode_key, price=price, now_ms=now, reason=reason)
        if throttled:
            return {'ready': False, 'status': 'throttled', 'reason': why, 'stage': 'preparation', 'execution_authorized': False}

        # WP1 + WP04: Pre-dispatch evidence freshness eligibility gate with source-specific ceilings!
        ep_c = (prec.get('plan') or {}).get('entry_policy') or {}
        bbo_lim_c = int(ep_c.get('max_bbo_age_ms') or 15_000)
        mark_lim_c = int(ep_c.get('max_mark_age_ms') or 60_000)
        idx_lim_c = int(ep_c.get('max_index_age_ms') or mark_lim_c)
        eval_now_arg = None if live_clock else now
        fresh_eval = self.hub.evaluate_freshness_eligibility(
            sym, now_ms=eval_now_arg, decision_ms=eval_now_arg, max_tick_age_ms=max_tick_age_ms,
            max_bbo_age_ms=bbo_lim_c, max_mark_age_ms=mark_lim_c, max_index_age_ms=idx_lim_c,
        )
        if not fresh_eval['ok'] and allow_refresh and self.hub.native_client is not None:
            prio_ref = 'critical' if prec['state'] in OPEN_POSITION_STATES else 'normal'
            ref_now = None if live_clock else now
            p_res = self.hub.poll_native_ticks([sym], include_funding=False, now_ms=ref_now, priority=prio_ref)
            if not p_res.get('updated') and prio_ref == 'critical':
                self.hub.poll_native_ticks([sym], include_funding=False, now_ms=ref_now, priority='emergency')
            tk = self.hub.latest_tick(sym)
            price = tk['last'] if tk else price
            if live_clock:
                now = store_mod._now_ms()
            fresh_eval = self.hub.evaluate_freshness_eligibility(
                sym, now_ms=(None if live_clock else now), decision_ms=(None if live_clock else now),
                max_tick_age_ms=max_tick_age_ms,
                max_bbo_age_ms=bbo_lim_c, max_mark_age_ms=mark_lim_c, max_index_age_ms=idx_lim_c,
            )
        if live_clock and fresh_eval.get('decision_ms') is not None:
            now = int(fresh_eval['decision_ms'])

        prio = self._priority_for(prec, reason)
        if not fresh_eval['ok']:
            # Defer recoverable evidence insufficiency with bounded backoff — ZERO budget charge!
            ep_rec = self.record_episode_outcome(
                plan_id, episode_key=episode_key, outcome='deferred_evidence', price=price, reason=reason, now_ms=now,
            )
            return {
                'ready': False,
                'status': 'deferred_ineligible_evidence',
                'stage': 'preparation',
                'recoverable': bool(fresh_eval.get('recoverable', True)),
                'reason': fresh_eval['summary'],
                'plan_id': plan_id,
                'symbol': sym,
                'priority': prio,
                'episode_key': episode_key,
                'wake_reason': reason,
                'next_retry_ms': ep_rec.get('next_eligible_ms'),
                'consecutive_failures': ep_rec.get('consecutive_failures'),
                'freshness_diagnostics': fresh_eval,
                'recovery_action': 'bounded_backoff_preserve_tier1_protection',
                'execution_authorized': False,
            }

        snap = self.snapshot_6_fields(prec, price=price, data_freshness_ok=True, now_ms=now)
        plan_obj = prec['plan'] or {}
        requirements = self._readiness_status(plan_obj, snap, now) if prec['state'] in ACTIVE_PRE_ENTRY_STATES else {}
        promotion_review = reason in ('monitor_only_promotion_review', 'monitor_only_entry_sequence_completed',
                                      'readiness_evidence_renewal')
        if promotion_review and not compiler.readiness_path_available(
            plan_obj, (condition for condition, item in requirements.items() if item['status'] == 'available')
        ):
            return {'ready': False, 'status': 'readiness_evidence_pending', 'requirements': requirements,
                    'diagnostics': compiler.readiness_diagnostics(plan_obj),
                    'entry_sequence_status': self.hub.entry_sequence_status(plan_obj, now),
                    'execution_authorized': False}

        resv = self.store.reserve_consultation_budget(
            priority=prio, plan_id=plan_id, est_tokens=est_tokens, est_usd=est_usd,
            max_tokens_24h=self.max_tokens_24h, max_usd_24h=self.max_usd_24h,
            p0_reserve_fraction=self.p0_reserve_fraction, stage='tier3', purpose=reason, ts_ms=now,
        )
        if not resv['approved']:
            fb = self._execute_fallback(prec, price=price, reason=resv['reason'], now_ms=now)
            return {'ready': False, 'status': 'budget_fallback', 'budget': resv, 'fallback': fb, 'execution_authorized': False}
        fresh = fresh_eval['freshness']
        # WP5 5.08: Compact yet decision-complete consultation packet (thesis, metrics, benchmarks, authority)
        eval_metrics = {}
        try:
            mv = V2MetricView(self.hub)
            for mdef in (plan_obj.get('metrics') or ()):
                if isinstance(mdef, dict) and mdef.get('id'):
                    mres = mv.metric(mdef, now)
                    eval_metrics[mdef['id']] = (mres.get('value') if isinstance(mres, dict) else None)
        except Exception:
            eval_metrics = {}
        bench_ctx = {}
        bench_max_age = max_tick_age_ms if max_tick_age_ms is not None else 300_000
        for bsym in ('BTCUSDT', 'ETHUSDT'):
            bfresh = self.hub.evaluate_freshness_eligibility(
                bsym, now_ms=eval_now_arg, decision_ms=eval_now_arg, max_tick_age_ms=bench_max_age,
            )
            if not bfresh['ok'] and allow_refresh and self.hub.native_client is not None:
                try:
                    self.hub.poll_native_ticks([bsym], include_funding=False, now_ms=eval_now_arg, priority='normal')
                    if live_clock:
                        now = store_mod._now_ms()
                    bfresh = self.hub.evaluate_freshness_eligibility(
                        bsym, now_ms=(None if live_clock else now), decision_ms=(None if live_clock else now),
                        max_tick_age_ms=bench_max_age,
                    )
                except Exception:
                    pass
            btk = self.hub.latest_tick(bsym)
            if btk:
                obs_ms = btk.get('observation_end_ms') if btk.get('observation_end_ms') is not None else btk.get('ts_ms')
                age_ms = (now - int(obs_ms)) if (type(obs_ms) is int and obs_ms > 0) else None
                bench_ctx[bsym] = {
                    'last': btk.get('last'),
                    'mark': btk.get('mark'),
                    'available_ms': btk.get('available_ms'),
                    'observation_end_ms': obs_ms,
                    'mark_available_ms': btk.get('mark_available_ms'),
                    'age_ms': age_ms,
                    'stale': (not bool(bfresh.get('ok'))),
                    'source': btk.get('last_source') or (btk.get('source_lineage') or {}).get('source'),
                }
        wake_events = []
        if isinstance(tk, dict):
            observed = tk.get('observation_end_ms')
            available = tk.get('available_ms')
            if type(observed) is int and type(available) is int and 0 < observed <= available <= now:
                wake_events.append({
                    'event_id': f'{sym}:price:{observed}', 'symbol': sym, 'category': 'price',
                    'event_ms': observed, 'available_ms': available, 'qualified': True,
                    'metric': 'last', 'value': tk.get('last'),
                })
        activation = prec.get('created_ms')
        wake_package = build_adaptive_wake_package(
            prec, wake_events, now_ms=now, activation_ms=activation,
            max_age_ms=bench_max_age,
        )
        packet = {
            'plan_id': plan_id, 'plan_revision': prec['plan_revision'], 'state': prec['state'],
            'adaptive_wake_evidence': wake_package,
            'original_thesis': (plan_obj.get('strategy_source') or {}).get('thesis') or plan_obj.get('hypothesis') or plan_obj.get('thesis'),
            'plan': plan_obj, 'position': self.store.get_open_position(plan_id),
            'exposure_lineage_risk': self.store.get_lineage_risk_summary(prec['exposure_lineage_id']),
            'portfolio_risk_capacity': self.portfolio.risk_capacity_summary() if self.portfolio is not None else None,
            'decision_ledger': prec['decision_ledger'][-8:], 'wake_reason': reason,
            'episode_key': episode_key,
            'live_tick': tk, 'evaluated_metrics': eval_metrics,
            'benchmark_context': bench_ctx,
            'evidence_freshness': fresh,
            'reassessment_schedule': self.store.get_reassessment_schedule(plan_id) or None,
            'latest_bulletin': self.store.latest_bulletin(),
            'decision_authority': {
                'allowed_actions': sorted(('continue', 'confirm_qualitative', 'revise_plan', 'promote_monitor_only', 'suspend', 'resume', 'cancel', 'shadow_manage_action', 'request_evidence', 'fork_new_plan')),
                'continue_scheduling_fields': ['next_reassessment_ts', 'next_reassessment_in_ms', 'reassess_on_material_change_only'],
                'execution_authorized': False,
            },
            'staleness_snapshot': snap, 'priority': prio,
            'execution_authorized': False,
        }
        if prec['state'] in ACTIVE_PRE_ENTRY_STATES:
            entry_sequence = self.hub.entry_sequence_status(plan_obj, now)
            if entry_sequence is not None:
                packet['entry_sequence_status'] = entry_sequence
            packet['decision_authority']['readiness_diagnostics'] = compiler.readiness_diagnostics(plan_obj)
            if 'readiness_evidence' in snap:
                packet['decision_authority']['readiness_adjudications'] = {
                    'condition_ids': sorted(requirements),
                    'evidence_ids': sorted(snap['readiness_evidence']),
                    'requirements': requirements,
                    'fields': ['condition_id', 'evidence_ids', 'finding'],
                }
        return {
            'ready': True, 'plan_id': plan_id, 'priority': prio, 'budget_id': resv['budget_id'],
            'snapshot': snap, 'packet': packet, 'price_at_dispatch': price, 'dispatched_ms': now,
            'episode_key': episode_key, 'reason': reason, 'freshness_diagnostics': fresh_eval,
            'execution_authorized': False,
        }

    def commit_async_consultation(
        self,
        *,
        plan_id: str,
        budget_id: Optional[str],
        snapshot: Dict[str, Any],
        response: Dict[str, Any],
        episode_key: str = 'async_host',
        reason: str = 'tier3_async',
        priority: str = 'P1',
        dispatched_ms: Optional[int] = None,
        price_at_dispatch: Optional[float] = None,
        latency_ms: Optional[float] = None,
        model: Optional[str] = None,
        now_ms: Optional[int] = None,
        request_id: Optional[str] = None,
        defer_telemetry: bool = False,
    ) -> Dict[str, Any]:
        """Reconcile budget honestly, log LLM telemetry, validate 6-field staleness, and commit response."""
        live_clock = (now_ms is None)
        now = store_mod._now_ms() if live_clock else int(now_ms)
        prec = self.store.get_plan(plan_id)
        if prec is None:
            raise C05StateError(f'unknown plan_id: {plan_id}')
        # Honest usage accounting: keep None when host does not expose provider token/USD billing!
        act_tok = response.get('actual_tokens') if isinstance(response, dict) else None
        act_usd = response.get('actual_usd') if isinstance(response, dict) else None
        prompt_tok = (
            response.get('prompt_tokens') if isinstance(response, dict) and response.get('prompt_tokens') is not None
            else (response.get('input_tokens') if isinstance(response, dict) else None)
        )
        comp_tok = (
            response.get('completion_tokens') if isinstance(response, dict) and response.get('completion_tokens') is not None
            else (response.get('output_tokens') if isinstance(response, dict) else None)
        )
        usage_basis = 'measured_host' if (act_tok is not None or act_usd is not None or prompt_tok is not None or comp_tok is not None) else 'estimated_unmeasured_host'
        if budget_id:
            self.store.reconcile_consultation_budget(
                budget_id, actual_tokens=act_tok, actual_usd=act_usd, billed=True, usage_basis=usage_basis,
            )
        # WP3.2: Atomic tick + freshness + live-clock snapshot inside ONE hub lock!
        tk_after, fresh_eval = self.hub.snapshot_tick_and_freshness(
            prec['symbol'], now_ms=(None if live_clock else now), decision_ms=(None if live_clock else now),
        )
        if live_clock and fresh_eval.get('decision_ms') is not None:
            now = int(fresh_eval['decision_ms'])
        if not defer_telemetry and self.hub.bandwidth_ledger is not None:
            try:
                out_b = len(json.dumps(response, ensure_ascii=False).encode('utf-8')) if isinstance(response, dict) else None
                self.hub.bandwidth_ledger.record_llm_call(
                    'c05_tier3', reason, model=(model or (response.get('model') if isinstance(response, dict) else None)),
                    prompt_tokens=prompt_tok, completion_tokens=comp_tok,
                    latency_ms=latency_ms, estimated_usd=act_usd, run_id=plan_id, output_bytes=out_b,
                    request_id=request_id, episode_key=episode_key, usage_basis=usage_basis,
                    dedup_key=(f'llm:{request_id}:{plan_id}' if request_id else None),
                    ts_ms=now,
                )
            except Exception:
                pass
        self._last_wake_by_plan[plan_id] = (dispatched_ms or now, price_at_dispatch, episode_key)
        try:
            self.store.set_meta(
                'tier3_wake_cooldowns',
                {k: [v[0], v[1], v[2]] for k, v in self._last_wake_by_plan.items()},
                ts_ms=now,
            )
        except Exception:
            pass
        px_after = tk_after['last'] if tk_after else price_at_dispatch
        tk_ok = bool(fresh_eval['ok'])
        # WP3.2: Never let a caller-supplied responded_ms move evaluation backwards before authoritative apply time `now`.
        raw_resp_ms = response.get('responded_ms') if isinstance(response, dict) else None
        now_after = max(now, int(raw_resp_ms)) if (isinstance(raw_resp_ms, (int, float)) and not isinstance(raw_resp_ms, bool)) else now
        applied = self.apply_response(
            plan_id, snapshot=snapshot, response=response, current_price=px_after, data_freshness_ok=tk_ok, now_ms=now_after,
            request_id=request_id,
        )
        if not applied.get('applied') and isinstance(applied.get('validation'), dict):
            if 'data_freshness_failed' in (applied['validation'].get('hard_reasons') or ()):
                applied['validation']['freshness_diagnostics'] = {
                    'stage': 'application',
                    'snapshot_data_freshness_ok': snapshot.get('data_freshness_ok'),
                    'live_freshness': fresh_eval,
                }
        # WP2/WP4: Persist episode outcome so continue/rejection never re-fires an unchanged loop!
        if applied.get('applied'):
            act_name = response.get('action') if isinstance(response, dict) else None
            if act_name == 'continue':
                sched = applied.get('reassessment_schedule') or {}
                next_elig = sched.get('next_reassessment_ts')
                if next_elig is None and sched.get('material_change_only'):
                    # Long hold; material change still overrides immediately in should_throttle_wake
                    next_elig = now_after + 86_400_000
                self.record_episode_outcome(
                    plan_id, episode_key=episode_key, outcome='completed_continue',
                    price=px_after, reason=reason, next_eligible_ms=next_elig, now_ms=now_after,
                )
            else:
                self.record_episode_outcome(
                    plan_id, episode_key=episode_key, outcome='completed_action',
                    price=px_after, reason=reason, now_ms=now_after,
                )
        else:
            self.record_episode_outcome(
                plan_id, episode_key=episode_key, outcome='rejected',
                price=px_after, reason=reason, now_ms=now_after,
            )
        return {
            'status': 'completed', 'priority': priority, 'budget_id': budget_id,
            'usage_basis': usage_basis, 'result': applied, 'freshness_diagnostics': fresh_eval,
            'execution_authorized': False,
        }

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
        prep = self.prepare_async_consultation(
            plan_id, reason=reason, episode_key=episode_key, est_tokens=est_tokens, est_usd=est_usd, now_ms=now_ms,
            check_host_queue=(not callable(self.tier3_llm_fn)),
        )
        if not prep.get('ready'):
            return prep
        now = prep['dispatched_ms']
        prec = self.store.get_plan(plan_id)
        price = prep['price_at_dispatch']
        if not callable(self.tier3_llm_fn):
            self.store.reconcile_consultation_budget(prep['budget_id'], billed=False)
            fb = self._execute_fallback(prec, price=price, reason='llm_unavailable', now_ms=now)
            return {'status': 'llm_unavailable_fallback', 'fallback': fb, 'execution_authorized': False}

        self._in_flight[plan_id] = prep['budget_id']
        t0 = time.perf_counter()
        try:
            resp = self.tier3_llm_fn(prep['packet'])
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return self.commit_async_consultation(
                plan_id=plan_id, budget_id=prep['budget_id'], snapshot=prep['snapshot'], response=resp,
                episode_key=episode_key, reason=reason, priority=prep['priority'],
                dispatched_ms=now, price_at_dispatch=price, latency_ms=lat_ms, now_ms=now,
            )
        except Exception as exc:
            self.store.reconcile_consultation_budget(
                prep['budget_id'], actual_tokens=None, actual_usd=None, billed=True, usage_basis='estimated_unmeasured_host',
            )
            if self.hub.bandwidth_ledger is not None:
                try:
                    self.hub.bandwidth_ledger.record_llm_call(
                        'c05_tier3', reason, latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                        run_id=plan_id, error=f'{type(exc).__name__}:{str(exc)[:120]}', ts_ms=now,
                    )
                except Exception:
                    pass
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
            if act in ('exit_position', 'reduce_position') and price is not None:
                req_frac = 1.0 if act == 'exit_position' else float(fb.get('reduce_fraction', 0.5))
                fees = sem.resolve_plan_fee_and_slippage(prec['plan'])
                tk_fb = self.hub.latest_tick(prec['symbol']) or {}
                bbo_ok = bool(tk_fb.get('bbo_genuine')) and tk_fb.get('bid') is not None and tk_fb.get('ask') is not None
                fill = shadow_mod.compute_market_fill_price(
                    direction=pos['direction'], is_entry=False, reference_price=float(price),
                    notional_usd=pos['qty_remaining'] * req_frac * float(price),
                    requested_base_qty=pos['qty_remaining'] * req_frac,
                    l2_book=self.hub.latest_l2(prec['symbol'], now_ms=now_ms, max_age_ms=15_000),
                    symbol=prec['symbol'],
                    synthetic_slippage_bps=fees['synthetic_slippage_bps'],
                    best_bid=(float(tk_fb['bid']) if bbo_ok else None),
                    best_ask=(float(tk_fb['ask']) if bbo_ok else None),
                    plan_assumed_slippage_bps=fees['assumed_slippage_bps'],
                )
                eff_frac = (
                    req_frac * fill['filled_fraction']
                    if fill.get('slippage_model') == 'l2_depth_partial'
                    else req_frac
                )
                ev_prefix = 'fbexit' if act == 'exit_position' else 'fbred'
                return self.shadow.exit_position(
                    position_id=pos['position_id'], event_id=f'{ev_prefix}:{pos["position_id"]}:{now_ms}',
                    exit_price=fill['fill_price'], fraction=eff_frac, reason=f'fallback:{reason}',
                    maker_bps=fees['maker_bps'], taker_bps=fees['taker_bps'],
                    slippage_model=fill['slippage_model'], slippage_bps=fill['slippage_bps'],
                    liquidity_measured=fill.get('liquidity_measured'),
                    fully_covered=fill.get('fully_covered'),
                    filled_fraction=fill.get('filled_fraction'),
                    filled_quantity=fill.get('filled_quantity'),
                    requested_fraction=req_frac,
                    residual_unfilled_notional_usd=fill.get('residual_notional_usd'),
                    reference_price_basis=fill.get('reference_price_basis'),
                    ts_ms=now_ms,
                )
            if act == 'tighten_to_breakeven':
                mres = self.store.apply_move_protection_atomic(
                    prec['plan_id'],
                    position_id=pos['position_id'],
                    event_id=f'fbbe:{pos["position_id"]}:{now_ms}',
                    new_stop_level=float(pos['entry_avg_price']),
                    reason=f'fallback_be:{reason}',
                    expected_revision=prec['plan_revision'],
                    ts_ms=now_ms,
                )
                return {'action': 'tighten_to_breakeven', 'new_stop': pos['entry_avg_price'], 'result': mres}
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
        # Track active MONITOR_ONLY trigger_expr & deadline episodes so unchanged ticks do not spam MONITOR_ONLY_WAKE
        self._monitor_trigger_active: Dict[str, bool] = {}
        self._monitor_deadline_active: Dict[str, str] = {}
        self._funding_schedule_keys: Dict[str, Tuple[Any, Any, Any]] = {}
        self._funding_due_recorded: set = set()
        # WP05: Rate-limit rapid protection-flap rows in decision_evidence while keeping raw accounting exact
        self._last_prot_ev_ms: Dict[str, Tuple[str, int]] = {}

    def _evaluate_live_tick_price(
        self,
        plan: Dict[str, Any],
        tk: Optional[Dict[str, Any]],
        *,
        now_ms: int,
        is_monitor_only: bool = False,
    ) -> Dict[str, Any]:
        """Unified source-specific freshness & eligibility gate for pre-entry / monitor live `tk['last']` (WP04).

        - Checks `se.timing(obs, avail, decision_ms=now_ms, now_ms=now_ms)` on the actual timestamp
          matching `tk['last']`'s price basis (`bbo_mid`, `mark_reference`, `mini_ticker_last`, `explicit_last`).
        - Never widens freshness ceilings; never treats missing, future, clock-inconsistent, or stale
          ticks as current or false/zero; returns `eligible=False, price=None` on any failure.
        """
        ep = (plan.get('entry_policy') or {}) if isinstance(plan, dict) else {}
        if tk is None or tk.get('last') is None:
            return {
                'eligible': False, 'price': None, 'observed_price': None,
                'reason': 'missing_live_tick', 'source': None, 'price_basis': None,
                'observation_end_ms': None, 'available_ms': None, 'decision_ms': now_ms,
                'market_age_ms': None, 'max_age_ms': None,
            }
        basis = str(tk.get('last_price_basis') or 'explicit_last')
        raw_bbo_lim = ep.get('max_bbo_age_ms')
        bbo_lim = int(raw_bbo_lim) if (type(raw_bbo_lim) is int and raw_bbo_lim >= 0) else 15_000
        raw_mark_lim = ep.get('max_mark_age_ms')
        mark_lim = int(raw_mark_lim) if (type(raw_mark_lim) is int and raw_mark_lim >= 0) else (30_000 if is_monitor_only else bbo_lim)
        if basis == 'bbo_mid' and tk.get('bbo_observation_ms') is not None and tk.get('bbo_available_ms') is not None:
            obs = tk['bbo_observation_ms']
            avail = tk['bbo_available_ms']
            src = tk.get('bbo_source') or tk.get('last_source')
            max_age_ms = bbo_lim
        elif basis == 'mark_reference' and tk.get('mark_observation_ms') is not None and tk.get('mark_available_ms') is not None:
            obs = tk['mark_observation_ms']
            avail = tk['mark_available_ms']
            src = tk.get('mark_source') or tk.get('last_source')
            max_age_ms = mark_lim
        else:
            obs = next((v for v in (tk.get('last_observation_ms'), tk.get('observation_end_ms'), tk.get('ts_ms')) if v is not None), None)
            avail = next((v for v in (tk.get('last_available_ms'), tk.get('available_ms'), tk.get('ts_ms')) if v is not None), None)
            src = tk.get('last_source') or (tk.get('source_lineage') or {}).get('source')
            max_age_ms = (30_000 if is_monitor_only else bbo_lim)
        obs_px = float(tk['last'])
        if type(obs) is not int or type(avail) is not int or obs <= 0 or avail <= 0:
            return {
                'eligible': False, 'price': None, 'observed_price': obs_px,
                'reason': 'invalid_or_missing_tick_timestamps', 'source': src, 'price_basis': basis,
                'observation_end_ms': None, 'available_ms': None, 'decision_ms': now_ms,
                'market_age_ms': None, 'max_age_ms': max_age_ms,
            }
        tm = se.timing(int(obs), int(avail), decision_ms=now_ms, now_ms=now_ms)
        m_age = tm.get('market_age_ms')
        if tm.get('clock_inconsistent'):
            reason = 'received_after_decision' if tm.get('received_after_decision') else 'clock_inconsistent'
            elig = False
        elif tm.get('eligible_at_decision') is not True:
            reason = 'received_after_decision' if tm.get('received_after_decision') else 'ineligible_at_decision'
            elig = False
        elif m_age is None or int(m_age) < 0 or int(m_age) > int(max_age_ms):
            reason = 'stale_market_age'
            elig = False
        else:
            reason = 'ok'
            elig = True
        return {
            'eligible': elig,
            'price': (obs_px if elig else None),
            'observed_price': obs_px,
            'reason': reason,
            'source': src,
            'price_basis': basis,
            'observation_end_ms': int(obs),
            'available_ms': int(avail),
            'decision_ms': now_ms,
            'market_age_ms': m_age,
            'max_age_ms': int(max_age_ms),
        }

    def _build_transition_evidence(
        self,
        *,
        prec: Dict[str, Any],
        now_ms: int,
        price: Optional[float] = None,
        tk_eval: Optional[Dict[str, Any]] = None,
        rule: Optional[str] = None,
        threshold: Optional[Any] = None,
        observed_value: Optional[Any] = None,
        metrics: Optional[Dict[str, Any]] = None,
        closed_bar_checks: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Build compact material transition evidence dict for atomic persistence in `transition_plan()`."""
        import c05_decision_evidence as _de
        tk_raw = self.hub.latest_tick(prec['symbol'])
        px_snap, tk_ts, tk_refs = _de.extract_tick_evidence(tk_raw)
        ev_obs = (tk_eval or {}).get('observation_end_ms') or tk_ts.get('observation_end_ms')
        ev_avail = (tk_eval or {}).get('available_ms') or tk_ts.get('available_ms')
        ev_metrics = dict(metrics or {})
        if closed_bar_checks:
            ev_metrics['live_reference_price'] = price
            tk_refs = [*closed_bar_checks, *tk_refs]
            if len(closed_bar_checks) == 1:
                check = closed_bar_checks[0]
                ev_obs, ev_avail = check['close_ms'], check['available_ms']
                price = float(check['close'])

        if rule is not None:
            ev_metrics['rule'] = rule
        if threshold is not None:
            ev_metrics['threshold'] = threshold
        if observed_value is not None:
            ev_metrics['observed_value'] = observed_value
        if tk_eval is not None:
            ev_metrics['price_eligible'] = bool(tk_eval.get('eligible'))
            if tk_eval.get('source') is not None:
                ev_metrics['price_source'] = tk_eval.get('source')
            if tk_eval.get('market_age_ms') is not None:
                ev_metrics['price_age_ms'] = tk_eval.get('market_age_ms')
        ev_ts: Dict[str, int] = {'evaluation_ms': now_ms}
        if isinstance(ev_obs, int):
            ev_ts['observation_end_ms'] = ev_obs
        if isinstance(ev_avail, int):
            ev_ts['available_ms'] = ev_avail
        return {
            'price_ref': price,
            'price_snapshot': px_snap,
            'metrics': ev_metrics,
            'evidence_timestamps': ev_ts,
            'source_refs': tk_refs,
        }

    def _get_exit_l2(self, symbol: str, now_ms: int, *, notional_usd: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Return fresh L2 (<= 15s) for an actual exit, with bounded depth escalation on partial coverage (WP1.3/WP5)."""
        book = self.hub.latest_l2(symbol, now_ms=now_ms, max_age_ms=15_000)
        if book is None and self.hub.native_client is not None:
            self.hub.fetch_native_l2(symbol, limit=50, now_ms=now_ms, priority='critical')
            book = self.hub.latest_l2(symbol, now_ms=now_ms, max_age_ms=15_000)
        if isinstance(book, dict) and notional_usd is not None and notional_usd > 0 and self.hub.native_client is not None:
            bids_n = len(book.get('bids') or ())
            asks_n = len(book.get('asks') or ())
            if max(bids_n, asks_n) <= 50 and (bids_n > 0 or asks_n > 0):
                import c04_economics as _econ
                sl = _econ.compute_native_l2_slippage(book, symbol, notionals_usd=(notional_usd,), operating_size_usd=notional_usd)
                tiers = sl.get('tiers') or ()
                if tiers and (not tiers[0]['buy'].get('fullyCoveredByObservedDepth') or not tiers[0]['sell'].get('fullyCoveredByObservedDepth')):
                    self.hub.fetch_native_l2(symbol, limit=100, now_ms=now_ms, priority='critical')
                    book = self.hub.latest_l2(symbol, now_ms=now_ms, max_age_ms=15_000) or book
        return book if isinstance(book, dict) else None

    @staticmethod
    def _executable_bbo_age(tk: Dict[str, Any], now_ms: int) -> Optional[int]:
        if not tk.get('bbo_genuine') or tk.get('bid') is None or tk.get('ask') is None:
            return None
        obs, avail = tk.get('bbo_observation_ms'), tk.get('bbo_available_ms')
        if type(obs) is not int or type(avail) is not int or not 0 < obs <= avail <= now_ms:
            return None
        return now_ms - obs

    def _execute_market_exit_with_liquidity(
        self,
        *,
        prec: Dict[str, Any],
        pos: Dict[str, Any],
        tk: Optional[Dict[str, Any]],
        price: float,
        requested_fraction: float,
        event_id: str,
        reason: str,
        now_ms: int,
        legacy_event_ids: Iterable[str] = (),
        rule_id: Optional[str] = None,
        reference_price_basis_override: Optional[str] = None,
        force_synthetic: bool = False,
    ) -> Dict[str, Any]:
        """Execute a market/stop/management exit respecting actual L2 filled_fraction & residual qty (WP1.3)."""
        plan = prec['plan']
        fees = sem.resolve_plan_fee_and_slippage(plan)
        bbo_age = self._executable_bbo_age(tk or {}, now_ms)
        bbo_ok = not force_synthetic and bbo_age is not None and bbo_age <= 15_000
        best_bid = float(tk['bid']) if bbo_ok else None
        best_ask = float(tk['ask']) if bbo_ok else None
        target_notional = float(pos['qty_remaining']) * float(requested_fraction) * float(price)
        l2_book = None if force_synthetic else self._get_exit_l2(prec['symbol'], now_ms, notional_usd=target_notional)
        fill = shadow_mod.compute_market_fill_price(
            direction=pos['direction'],
            is_entry=False,
            reference_price=float(price),
            notional_usd=target_notional,
            requested_base_qty=float(pos['qty_remaining']) * float(requested_fraction),
            l2_book=l2_book,
            symbol=prec['symbol'],
            synthetic_slippage_bps=fees['synthetic_slippage_bps'],
            best_bid=best_bid,
            best_ask=best_ask,
            plan_assumed_slippage_bps=fees['assumed_slippage_bps'],
        )
        # Honor partial L2 coverage honestly: NEVER silently turn partial L2 into a 100% fill!
        if fill.get('slippage_model') == 'l2_depth_partial':
            eff_frac = float(requested_fraction) * fill['filled_fraction']
        else:
            eff_frac = float(requested_fraction)

        res = self.shadow.exit_position(
            position_id=pos['position_id'],
            event_id=event_id,
            legacy_event_ids=legacy_event_ids,
            exit_price=fill['fill_price'],
            fraction=eff_frac,
            reason=reason,
            maker_bps=fees['maker_bps'],
            taker_bps=fees['taker_bps'],
            slippage_model=fill['slippage_model'],
            slippage_bps=fill['slippage_bps'],
            liquidity_measured=fill.get('liquidity_measured'),
            fully_covered=fill.get('fully_covered'),
            filled_fraction=fill.get('filled_fraction'),
            filled_quantity=fill.get('filled_quantity'),
            requested_fraction=requested_fraction,
            residual_unfilled_notional_usd=fill.get('residual_notional_usd'),
            reference_price_basis=reference_price_basis_override or fill.get('reference_price_basis'),
            ts_ms=now_ms,
        )
        return {'fill': fill, 'result': res, 'effective_fraction': eff_frac}

    def evaluate_position_protection_health(
        self,
        pos: Dict[str, Any],
        prec: Dict[str, Any],
        *,
        now_ms: int,
        max_bbo_age_ms: int = 15_000,
        max_mark_age_ms: int = 15_000,
        max_last_age_ms: int = 15_000,
    ) -> Dict[str, Any]:
        """Classify active position protection evidence honestly into healthy | degraded | unobservable (WP2.4).

        Strictly separates reference prices (`mark`) from executable BBO (`bid`/`ask`),
        never manufactures BBO quotes, and never treats stale cached ticks as current.
        """
        sym = prec['symbol']
        tk = self.hub.latest_tick(sym)
        if tk is None:
            return {
                'position_id': pos['position_id'],
                'plan_id': prec['plan_id'],
                'symbol': sym,
                'status': 'unobservable',
                'bbo_ok': False,
                'mark_ok': False,
                'last_ok': False,
                'bbo_age_ms': None,
                'mark_age_ms': None,
                'last_age_ms': None,
                'trigger_price': None,
                'stop_trigger_basis': None,
                'reference_price_basis_override': None,
                'execution_uncertainty': True,
                'reason': 'no_market_tick_available',
                'checked_ms': now_ms,
            }
        # 1. Genuine executable BBO freshness
        bbo_age = self._executable_bbo_age(tk, now_ms)
        bbo_ok = bbo_age is not None and bbo_age <= max_bbo_age_ms
        # 2. Genuine mark reference freshness
        mark_ok = False
        mark_age = None
        if tk.get('mark_genuine') and tk.get('mark') is not None:
            m_obs = tk.get('mark_observation_ms')
            m_av = tk.get('mark_available_ms')
            if m_obs is not None and m_av is not None:
                mt = se.timing(int(m_obs), int(m_av), decision_ms=now_ms, now_ms=now_ms)
                mark_age = mt.get('market_age_ms')
                if mt.get('eligible_at_decision') is True and not mt.get('clock_inconsistent') and mark_age is not None and 0 <= int(mark_age) <= int(max_mark_age_ms):
                    mark_ok = True
        # 3. Genuine non-mark executed last (e.g. @miniTicker 1s trade last or explicit tick)
        last_ok = False
        last_age = None
        if tk.get('last_price_basis') in ('mini_ticker_last', 'explicit_last') and tk.get('last') is not None:
            l_obs = tk.get('last_observation_ms') if tk.get('last_observation_ms') is not None else tk.get('observation_end_ms')
            l_av = tk.get('last_available_ms') if tk.get('last_available_ms') is not None else tk.get('available_ms')
            if l_obs is not None and l_av is not None:
                lt = se.timing(int(l_obs), int(l_av), decision_ms=now_ms, now_ms=now_ms)
                last_age = lt.get('market_age_ms')
                if lt.get('eligible_at_decision') is True and not lt.get('clock_inconsistent') and last_age is not None and 0 <= int(last_age) <= int(max_last_age_ms):
                    last_ok = True

        direction = pos['direction']
        if bbo_ok:
            exec_px = float(tk['bid']) if direction == 'long' else float(tk['ask'])
            return {
                'position_id': pos['position_id'],
                'plan_id': prec['plan_id'],
                'symbol': sym,
                'status': 'healthy',
                'bbo_ok': True,
                'mark_ok': mark_ok,
                'last_ok': last_ok,
                'bbo_age_ms': bbo_age,
                'mark_age_ms': mark_age,
                'last_age_ms': last_age,
                'trigger_price': exec_px,
                'mid_price': float(tk['last']),
                'stop_trigger_basis': 'bbo_executable_side',
                'reference_price_basis_override': None,
                'execution_uncertainty': False,
                'mark_stale': not mark_ok,
                'reason': 'fresh_executable_bbo',
                'checked_ms': now_ms,
            }
        if last_ok:
            return {
                'position_id': pos['position_id'],
                'plan_id': prec['plan_id'],
                'symbol': sym,
                'status': 'degraded',
                'bbo_ok': False,
                'mark_ok': mark_ok,
                'last_ok': True,
                'bbo_age_ms': bbo_age,
                'mark_age_ms': mark_age,
                'last_age_ms': last_age,
                'trigger_price': float(tk['last']),
                'mid_price': float(tk['last']),
                'stop_trigger_basis': 'executed_last_no_bbo',
                'reference_price_basis_override': None,
                'execution_uncertainty': True,
                'reason': 'bbo_absent_or_stale_using_fresh_executed_last',
                'checked_ms': now_ms,
            }
        if mark_ok:
            return {
                'position_id': pos['position_id'],
                'plan_id': prec['plan_id'],
                'symbol': sym,
                'status': 'degraded',
                'bbo_ok': False,
                'mark_ok': True,
                'last_ok': False,
                'bbo_age_ms': bbo_age,
                'mark_age_ms': mark_age,
                'last_age_ms': last_age,
                'trigger_price': float(tk['mark']),
                'mid_price': float(tk['mark']),
                'stop_trigger_basis': 'mark_degraded_fallback',
                'reference_price_basis_override': 'mark_degraded_fallback',
                'execution_uncertainty': True,
                'reason': 'bbo_absent_or_stale_using_fresh_mark_fallback',
                'checked_ms': now_ms,
            }
        return {
            'position_id': pos['position_id'],
            'plan_id': prec['plan_id'],
            'symbol': sym,
            'status': 'unobservable',
            'bbo_ok': False,
            'mark_ok': False,
            'last_ok': False,
            'bbo_age_ms': bbo_age,
            'mark_age_ms': mark_age,
            'last_age_ms': last_age,
            'trigger_price': None,
            'mid_price': None,
            'stop_trigger_basis': None,
            'reference_price_basis_override': None,
            'execution_uncertainty': True,
            'reason': 'all_price_sources_stale_or_ineligible',
            'checked_ms': now_ms,
        }

    def _is_reassessment_due(
        self,
        prec: Dict[str, Any],
        *,
        clocks: Dict[str, Any],
        now_ms: int,
        price: Optional[float],
        include_horizon: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """Check whether a plan's reassessment deadline is genuinely due (canonical WP2.2 evaluator)."""
        eff = sem.evaluate_effective_reassessment_schedule(
            self.store, prec, now_ms=now_ms, current_price=price, include_horizon=include_horizon,
        )
        return bool(eff['due']), eff.get('episode_key')

    def step(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Process one deterministic tick across all active plans & open positions."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        actions: List[Dict[str, Any]] = []
        wake_candidates: List[Dict[str, Any]] = []
        sequence_diagnostics = []
        entry_eligible_batch: List[Tuple[Dict[str, Any], float, Optional[Dict[str, Any]]]] = []

        # 1. Process OPEN positions first (decision-critical safety priority!)
        prot_health_map = dict(self.store.get_meta('position_protection_health') or {})
        prot_health_dirty = False
        unobs_open_positions: List[Dict[str, Any]] = []
        for prec in self.store.list_plans(states=OPEN_POSITION_STATES):
            pid = prec['plan_id']
            pos = self.store.get_open_position(pid)
            if pos is None:
                continue
            plan = prec['plan']
            clocks = plan.get('clocks') or {}
            sat = plan.get('stops_and_targets') or {}
            stop_lv = pos.get('stop_level') or sat.get('stop_level') or sat.get('invalidation_level')
            # WP2.4 + WP05: Explicit position-level protection health (healthy | degraded | unobservable)
            # Preserves exact raw availability accounting while decoupling high-frequency flap rows from decision_evidence.
            ep_p = plan.get('entry_policy') or {}
            max_bbo_ms = int(ep_p.get('max_bbo_age_ms') or 15_000)
            phealth = self.evaluate_position_protection_health(
                pos, prec, now_ms=now, max_bbo_age_ms=max_bbo_ms, max_mark_age_ms=max_bbo_ms, max_last_age_ms=max_bbo_ms,
            )
            prev_ph = prot_health_map.get(pos['position_id']) if isinstance(prot_health_map.get(pos['position_id']), dict) else None
            prev_st = (prev_ph or {}).get('status')
            cur_st = phealth['status']
            unobs_since = (prev_ph or {}).get('unobservable_since_ms')
            unobs_cum = int((prev_ph or {}).get('unobservable_duration_ms') or 0)
            unobs_ep_cnt = int((prev_ph or {}).get('unobservable_episode_count') or 0)
            longest_unobs = int((prev_ph or {}).get('longest_unobservable_ms') or 0)
            prev_chk = (prev_ph or {}).get('checked_ms')
            last_closed_blind_ms = 0
            if cur_st == 'unobservable':
                if prev_st != 'unobservable':
                    unobs_since = now
                    unobs_ep_cnt += 1
                elif unobs_since is None:
                    unobs_since = now
                if prev_st == 'unobservable' and prev_chk is not None and now > int(prev_chk):
                    unobs_cum += (now - int(prev_chk))
                cur_blind_ms = max(0, now - int(unobs_since))
                if cur_blind_ms > longest_unobs:
                    longest_unobs = cur_blind_ms
            else:
                if prev_st == 'unobservable':
                    if prev_chk is not None and now > int(prev_chk):
                        unobs_cum += (now - int(prev_chk))
                    if unobs_since is not None and now > int(unobs_since):
                        last_closed_blind_ms = now - int(unobs_since)
                        if last_closed_blind_ms > longest_unobs:
                            longest_unobs = last_closed_blind_ms
                unobs_since = None
            phealth['unobservable_since_ms'] = unobs_since
            phealth['unobservable_duration_ms'] = unobs_cum
            phealth['unobservable_episode_count'] = unobs_ep_cnt
            phealth['longest_unobservable_ms'] = longest_unobs
            phealth['since_ms'] = int((prev_ph or {}).get('since_ms') or now) if prev_st == cur_st else now
            prot_health_map[pos['position_id']] = phealth
            prot_health_dirty = True
            if cur_st == 'unobservable':
                unobs_open_positions.append({
                    'position_id': pos['position_id'],
                    'plan_id': pid,
                    'symbol': prec['symbol'],
                    'since_ms': unobs_since,
                    'duration_ms': max(0, now - int(unobs_since or now)),
                    'reason': phealth.get('reason'),
                })
                # Bounded critical escalation ONLY if blind interval persists >= 30s (deduped per unobs_since episode)
                if unobs_since is not None and (now - int(unobs_since)) >= 30_000:
                    wake_candidates.append({
                        'plan_id': pid,
                        'reason': 'protection_unobservable_sustained',
                        'episode_key': f'prot_unobs:{pos["position_id"]}:{int(unobs_since)}',
                    })
            if prev_st != cur_st and (cur_st != 'healthy' or prev_st is not None):
                ev_kind = (
                    'protection_recovered' if cur_st == 'healthy'
                    else ('protection_degraded' if cur_st == 'degraded' else 'protection_unobservable')
                )
                act_name = (
                    'PROTECTION_RECOVERED' if cur_st == 'healthy'
                    else ('PROTECTION_DEGRADED' if cur_st == 'degraded' else 'PROTECTION_UNOBSERVABLE')
                )
                # WP05: Record decision_evidence on material episode boundaries (first occurrence, sustained blind
                # recovery >= 10s, or >= 60s since last evidence write) so rapid flaps never crowd out cancellations/fills!
                last_ev_st, last_ev_ts = self._last_prot_ev_ms.get(pos['position_id'], (None, 0))
                is_material_prot_ev = (
                    last_ev_st is None
                    or (cur_st == 'healthy' and last_closed_blind_ms >= 10_000)
                    or (now - last_ev_ts) >= 60_000
                )
                actions.append({
                    'plan_id': pid, 'position_id': pos['position_id'], 'symbol': prec['symbol'],
                    'action': act_name, 'reason': str(phealth.get('reason') or cur_st),
                    'protection_health': phealth,
                    'episode_duplicate': not is_material_prot_ev,
                })
                if is_material_prot_ev:
                    self._last_prot_ev_ms[pos['position_id']] = (cur_st, now)
                    try:
                        import c05_decision_evidence as _de
                        self.store.record_decision_evidence(
                            _de.build_decision_evidence(
                                ev_kind, plan_id=pid, symbol=prec['symbol'], plan_revision=prec['plan_revision'],
                                state_from=prec['state'], state_to=prec['state'],
                                reason=str(phealth.get('reason') or cur_st),
                                price=phealth.get('trigger_price'), evaluation_ms=now, transition_ms=now,
                                metrics={
                                    'bbo_age_ms': phealth.get('bbo_age_ms'),
                                    'mark_age_ms': phealth.get('mark_age_ms'),
                                    'unobservable_duration_ms': unobs_cum,
                                    'unobservable_episode_count': unobs_ep_cnt,
                                    'longest_unobservable_ms': longest_unobs,
                                },
                            ),
                            evidence_id=f'ev:prot:{pos["position_id"]}:{cur_st}:{now}',
                            ts_ms=now,
                        )
                    except Exception:
                        pass
            # Announcements establish expected boundaries. Settlement data is reconciled separately.
            fund = self.hub.latest_funding(prec['symbol'])
            if fund is None:
                fund = self.store.get_meta(f"funding_schedule:{prec['symbol']}")
            if fund is not None and 0 < fund['observation_end_ms'] <= fund['available_ms'] <= now:
                symbol = prec['symbol']
                boundary = fund['next_funding_time_ms']
                funding_key = (boundary, fund.get('cadence_hours'), fund.get('cadence_source'))
                if self._funding_schedule_keys.get(symbol) != funding_key:
                    schedule = {name: fund.get(name) for name in (
                        'next_funding_time_ms', 'cadence_hours', 'cadence_source',
                        'observation_end_ms', 'available_ms',
                    )}
                    prior = self.store.get_meta(f'funding_schedule:{symbol}')
                    if isinstance(prior, dict) and prior.get('next_funding_time_ms') != boundary:
                        for held in self.store.list_positions(status='OPEN'):
                            if held['symbol'] != symbol:
                                continue
                            seen = max(held['opened_ms'], prior.get('available_ms') or 0)
                            due, _, count = shadow_mod._funding_boundaries(prior, seen, fund['observation_end_ms'])
                            for previous in due:
                                self.store.record_event_idempotent(
                                    f'fund_due:{held["position_id"]}:{previous}', 'SIM_FUNDING_EXPECTED',
                                    plan_id=held['plan_id'], position_id=held['position_id'], ts_ms=previous,
                                    payload={'settlement_status': 'unresolved', 'schedule': prior,
                                             'boundary_list_truncated': count > len(due)},
                                )
                    self.store.set_meta(f'funding_schedule:{symbol}', schedule, ts_ms=now)
                    self._funding_schedule_keys[symbol] = funding_key
                due_key = (pos['position_id'], boundary)
                if pos['opened_ms'] < boundary <= now and due_key not in self._funding_due_recorded:
                    self.store.record_event_idempotent(
                        f'fund_due:{pos["position_id"]}:{boundary}', 'SIM_FUNDING_EXPECTED',
                        plan_id=pid, position_id=pos['position_id'], ts_ms=boundary,
                        payload={'settlement_status': 'unresolved', 'schedule': funding_key},
                    )
                    self._funding_due_recorded.add(due_key)

            # When unobservable: NEVER execute stop/target on stale cache; STILL check TIME_STOP & management horizon!
            if cur_st == 'unobservable':
                metrics_unobs = {m['id']: m for m in (plan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
                view_unobs = V2MetricView(self.hub)
                for mr in (plan.get('management_rules') or ()):
                    if isinstance(mr, dict) and mr.get('action') == 'TIME_STOP' and mr.get('when') is not None:
                        if engine.eval_expr(mr['when'], metrics_unobs, view_unobs, now) is True:
                            actions.append({
                                'plan_id': pid,
                                'position_id': pos['position_id'],
                                'action': 'TIME_STOP_DEFERRED_UNOBSERVABLE',
                                'rule_id': mr.get('id'),
                                'reason': phealth.get('reason'),
                                'unobservable_duration_ms': unobs_cum,
                            })
                            wake_candidates.append({
                                'plan_id': pid,
                                'reason': 'time_stop_deferred_unobservable',
                                'episode_key': f'unobs_timestop:{pos["position_id"]}',
                            })
                eff_unobs = sem.evaluate_effective_reassessment_schedule(
                    self.store, prec, now_ms=now, current_price=None, include_horizon=True, open_position=pos,
                )
                if eff_unobs['due'] and eff_unobs.get('episode_key'):
                    wake_candidates.append({
                        'plan_id': pid,
                        'reason': eff_unobs['reason'] or 'reassessment_deadline_reached',
                        'episode_key': eff_unobs['episode_key'],
                    })
                continue

            tk = self.hub.latest_tick(prec['symbol'])
            price = float(phealth['trigger_price'])
            is_mark_degraded = (phealth.get('stop_trigger_basis') == 'mark_degraded_fallback')
            # Deterministic protective stop check (respects partial L2 filled_fraction & degraded mark-only fallback!)
            if stop_lv is not None:
                hit_stop = (price <= float(stop_lv)) if pos['direction'] == 'long' else (price >= float(stop_lv))
                if hit_stop:
                    ex_out = self._execute_market_exit_with_liquidity(
                        prec=prec, pos=pos, tk=tk, price=price,
                        requested_fraction=1.0,
                        event_id=f't1stop:{pos["position_id"]}:{now}',
                        reason='tier1_protective_stop_mark_degraded' if is_mark_degraded else 'tier1_protective_stop',
                        now_ms=now,
                        reference_price_basis_override=phealth.get('reference_price_basis_override'),
                        force_synthetic=is_mark_degraded,
                    )
                    res = ex_out['result']
                    actions.append({
                        'plan_id': pid, 'action': 'stop_exit', 'result': res,
                        'protection_health': cur_st,
                        'execution_uncertainty': bool(phealth.get('execution_uncertainty')),
                        'partial_liquidity': not ex_out['fill'].get('fully_covered', True),
                    })
                    continue
            # Executable management rules (Kleene 3-valued AST `when` expressions!)
            # Wrap triggered management rule actions inside one atomic SQLite transaction so
            # compound PARTIAL_EXIT + MOVE_PROTECTION commits or rolls back atomically (WP1.4).
            metrics_map = {m['id']: m for m in (plan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
            ep_open = plan.get('entry_policy') or {}
            sz_open = plan.get('sizing_and_costs') or {}
            ro_open = sem.remaining_opportunity(
                plan, direction=pos['direction'], current_price=price, open_position=pos,
            )
            rem_r_open = ro_open.get('r')
            dist_bps_open = distance_to_entry_bps(plan, price)
            view = V2MetricView(self.hub, plan_metrics={'remaining_r_ratio': rem_r_open, 'distance_to_entry_bps': dist_bps_open})
            mgmt_rules_all = [mr for mr in (plan.get('management_rules') or ()) if isinstance(mr, dict) and mr.get('when') is not None]
            mgmt_evals = [(mr, engine.eval_expr(mr['when'], metrics_map, view, now)) for mr in mgmt_rules_all]
            # WP3.1: Clear persistent REASSESS latches whenever their expression resets to False
            latches_all = dict(self.store.get_meta('tier3_rule_latches') or {})
            latches_dirty = False
            for mr, ev_res in mgmt_evals:
                if mr.get('action') == 'REASSESS' and ev_res is False:
                    lkey = f'{pid}:mgmt:{mr.get("id") or ""}'
                    if lkey in latches_all and latches_all[lkey].get('active'):
                        # RC7-S1-002: preserve the activation generation across
                        # reset so the next genuine edge gets a fresh episode.
                        _prev_gen = latches_all[lkey].get('edge_gen')
                        _gen = int(_prev_gen) if type(_prev_gen) is int and _prev_gen >= 1 else 1
                        latches_all[lkey] = {'active': False, 'reset_ms': now, 'edge_gen': _gen}
                        latches_dirty = True
            triggered_mgmt = [mr for mr, ev_res in mgmt_evals if ev_res is True]
            if triggered_mgmt:
                with self.store.atomic():
                    rule_prog_all = dict(self.store.get_meta('mgmt_rule_exit_progress') or {})
                    rule_prog_dirty = False
                    for mr in triggered_mgmt:
                        if pos is None:
                            break
                        act = mr['action']
                        rid = str(mr.get('id') or '')
                        if act in ('PARTIAL_EXIT', 'REDUCE', 'EXIT', 'TIME_STOP'):
                            prog_key = f'{pos["position_id"]}:{rid}'
                            prog = dict(rule_prog_all.get(prog_key) or {})
                            if prog.get('completed'):
                                continue
                            if act in ('EXIT', 'TIME_STOP'):
                                req_frac = 1.0
                                ev_id = f'mgmt_exit:{pos["position_id"]}:{rid}' if int(prog.get('slices') or 0) == 0 else f'mgmt_exit:{pos["position_id"]}:{rid}:s{int(prog.get("slices") or 0)}:{now}'
                            else:
                                raw_frac = float(mr.get('fraction', 0.5))
                                target_qty = float(prog.get('target_qty') or (
                                    float(pos['qty_initial']) * raw_frac
                                    if str(mr.get('quantity_basis') or 'remaining').lower() == 'initial'
                                    else float(pos['qty_remaining']) * raw_frac
                                ))
                                already_qty = float(prog.get('exited_qty') or 0.0)
                                rem_rule_qty = max(0.0, target_qty - already_qty)
                                if rem_rule_qty <= 1e-9:
                                    prog['completed'] = True
                                    rule_prog_all[prog_key] = prog
                                    rule_prog_dirty = True
                                    continue
                                req_frac = min(1.0, rem_rule_qty / max(1e-12, float(pos['qty_remaining'])))
                                slice_idx = int(prog.get('slices') or 0)
                                ev_id = f'mgmt_exit:{pos["position_id"]}:{rid}' if slice_idx == 0 else f'mgmt_exit:{pos["position_id"]}:{rid}:s{slice_idx}:{now}'
                            ex_out = self._execute_market_exit_with_liquidity(
                                prec=prec, pos=pos, tk=tk, price=price,
                                requested_fraction=req_frac,
                                event_id=ev_id,
                                legacy_event_ids=(f't1mgmt:{pos["position_id"]}:{rid}',) if int(prog.get('slices') or 0) == 0 else (),
                                reason=f'mgmt:{rid}',
                                now_ms=now,
                                rule_id=rid,
                            )
                            res = ex_out['result']
                            if res.get('status') != 'duplicate_ignored':
                                exited_now = float(res.get('exit_qty') or 0.0)
                                new_slices = int(prog.get('slices') or 0) + 1
                                new_exited = round(float(prog.get('exited_qty') or 0.0) + exited_now, 10)
                                prog_target = float(prog.get('target_qty') or (float(pos['qty_remaining']) * req_frac))
                                prog.update({
                                    'target_qty': prog_target,
                                    'exited_qty': new_exited,
                                    'slices': new_slices,
                                    'completed': bool(res.get('status') == 'closed' or new_exited >= prog_target - 1e-7),
                                })
                                rule_prog_all[prog_key] = prog
                                rule_prog_dirty = True
                                actions.append({'plan_id': pid, 'action': act, 'rule_id': rid, 'result': res})
                            if res.get('status') == 'closed':
                                pos = None
                                break
                            prec = self.store.get_plan(pid) or prec
                            pos = self.store.get_open_position(pid) or pos
                        elif act == 'MOVE_PROTECTION':
                            target_stop = sem.compute_move_protection_stop(plan, pos, mr)
                            if target_stop is not None:
                                mres = self.store.apply_move_protection_atomic(
                                    pid,
                                    position_id=pos['position_id'],
                                    event_id=f'mgmt_move:{pos["position_id"]}:{rid}',
                                    legacy_event_ids=(f't1move:{pos["position_id"]}:{rid}',),
                                    new_stop_level=float(target_stop),
                                    reason=f'mgmt:{rid}',
                                    expected_revision=prec['plan_revision'],
                                    rule_id=rid,
                                    ts_ms=now,
                                )
                                if mres.get('applied'):
                                    prec = mres['plan'] or prec
                                    pos = mres['position'] or pos
                                    plan = prec['plan']
                                    sat = (plan.get('stops_and_targets') or {})
                                    actions.append({'plan_id': pid, 'action': 'MOVE_PROTECTION', 'new_stop_level': float(target_stop)})
                        elif act == 'REASSESS':
                            # WP3.1: Edge-triggered latch for persistent REASSESS expressions!
                            # Acknowledged by applied `continue`; re-arms on reset, scheduled due,
                            # material price/regime/plan move, or urgent protective stop proximity (<=35 bps).
                            lkey = f'{pid}:mgmt:{rid}'
                            lrec = dict(latches_all.get(lkey) or {})
                            # RC7-S1-002: durable monotonically increasing episode
                            # generation, incremented ONLY on a genuine
                            # inactive->active activation edge (persisted in the
                            # latch record, so it survives worker restarts).
                            # Unknown (None) evidence never reaches this branch
                            # and never resets the latch. Legacy records without
                            # edge_gen normalize to generation 1.
                            _was_active = bool(lrec.get('active'))
                            _gen_raw = lrec.get('edge_gen')
                            edge_gen = int(_gen_raw) if type(_gen_raw) is int and _gen_raw >= 1 else 0
                            if not _was_active:
                                if edge_gen < 1 and lrec.get('reset_ms') is not None:
                                    edge_gen = 1
                                edge_gen += 1
                                lrec['edge_gen'] = edge_gen
                            elif edge_gen < 1:
                                edge_gen = 1
                                lrec['edge_gen'] = 1
                                latches_dirty = True
                            ack_ms = lrec.get('acknowledged_at_ms')
                            emit_wake = True
                            eff_reason = f'mgmt_reassess:{rid}'
                            eff_ep = f'mgmt:{rid}:g{edge_gen}'
                            if lrec.get('active') and ack_ms is not None:
                                emit_wake = False
                                cur_reg = self.store.current_regime_revision()
                                dep = prec.get('dependency') or {}
                                is_idio = (dep.get('btc_sensitivity') == 'low_idiosyncratic' and dep.get('eth_sensitivity') == 'low_idiosyncratic')
                                wakes_m = plan.get('wake_triggers') or {}
                                mat_bps = float(wakes_m.get('material_change_bps') or 50.0)
                                ack_px = lrec.get('ack_price')
                                move_bps = (abs(price - float(ack_px)) / float(ack_px) * 10_000.0) if (ack_px and float(ack_px) > 0) else 0.0
                                cur_stop = (pos or {}).get('stop_level') or sat.get('stop_level')
                                stop_dist_bps = (abs(price - float(cur_stop)) / float(cur_stop) * 10_000.0) if (cur_stop and float(cur_stop) > 0) else 9999.0
                                urgent_stop = (stop_dist_bps <= 35.0 and not lrec.get('urgent_stop_prox_fired'))
                                sched_due = (lrec.get('next_reassess_ts') is not None and now >= int(lrec['next_reassess_ts']))
                                mat_changed = (
                                    (lrec.get('ack_plan_rev') is not None and int(prec['plan_revision']) != int(lrec['ack_plan_rev']))
                                    or (not is_idio and lrec.get('ack_regime_rev') is not None and cur_reg != int(lrec['ack_regime_rev']))
                                    or (mat_bps > 0 and move_bps >= mat_bps)
                                )
                                if urgent_stop:
                                    emit_wake = True
                                    eff_reason = f'mgmt_reassess:{rid}:urgent_stop_proximity'
                                    eff_ep = f'mgmt:{rid}:g{edge_gen}:stop_prox:{now // 60_000}'
                                    lrec['urgent_stop_prox_fired'] = True
                                    latches_dirty = True
                                elif sched_due:
                                    emit_wake = True
                                    eff_ep = f'mgmt:{rid}:g{edge_gen}:sched:{int(lrec["next_reassess_ts"])}'
                                    lrec['acknowledged_at_ms'] = None
                                    latches_dirty = True
                                elif mat_changed:
                                    emit_wake = True
                                    eff_ep = f'mgmt:{rid}:g{edge_gen}:mat:{now // 60_000}'
                                    lrec['acknowledged_at_ms'] = None
                                    latches_dirty = True
                            if not lrec.get('active'):
                                lrec['active'] = True
                                lrec['triggered_ms'] = now
                                latches_dirty = True
                            latches_all[lkey] = lrec
                            if emit_wake:
                                wake_candidates.append({'plan_id': pid, 'reason': eff_reason, 'episode_key': eff_ep})
                    if rule_prog_dirty:
                        self.store.set_meta('mgmt_rule_exit_progress', rule_prog_all, ts_ms=now)
            if latches_dirty:
                self.store.set_meta('tier3_rule_latches', latches_all, ts_ms=now)
            if pos is None:
                continue
            # WP1.5: Explicit open-position invalidation_expr evaluation (reassess | deterministic_exit | pre_entry_only)
            open_inv_expr = plan.get('invalidation_expr')
            if open_inv_expr is not None:
                wa_open = plan.get('worker_autonomy') or {}
                inv_policy = str(
                    wa_open.get('open_position_invalidation_policy')
                    or sat.get('open_position_invalidation_policy')
                    or 'reassess'
                ).lower()
                if inv_policy != 'pre_entry_only':
                    open_inv_val = engine.eval_expr(open_inv_expr, metrics_map, view, now)
                    if open_inv_val is True:
                        if inv_policy == 'deterministic_exit':
                            ex_inv = self._execute_market_exit_with_liquidity(
                                prec=prec, pos=pos, tk=tk, price=price,
                                requested_fraction=1.0,
                                event_id=f't1openinv:{pos["position_id"]}:{now}',
                                reason='open_position_invalidation_exit',
                                now_ms=now,
                            )
                            actions.append({'plan_id': pid, 'action': 'OPEN_POSITION_INVALIDATION_EXIT', 'result': ex_inv['result']})
                            if ex_inv['result'].get('status') == 'closed':
                                continue
                            prec = self.store.get_plan(pid) or prec
                            pos = self.store.get_open_position(pid)
                        else:
                            # Default 'reassess': latch once per trigger observation so open-pos invalidation
                            # is never silently discarded AND never auto-liquidated without authored exit authority!
                            inv_latch_all = dict(self.store.get_meta('open_pos_invalidation_latch') or {})
                            # Anchor episode to latest closed bar observation on invalidation lane if closed-bar based
                            inv_obs_ms = now
                            for mid_i in ws1.expr_refs(open_inv_expr):
                                mi = metrics_map.get(mid_i)
                                if isinstance(mi, dict) and str(mi.get('capability') or '').startswith(('bar.', 'math.')) and mi.get('lane'):
                                    bh = self.hub.bar_history(str(mi.get('symbol') or prec['symbol']), str(mi['lane']), closed_only=True)
                                    if bh:
                                        inv_obs_ms = int(bh[-1]['observation_end_ms'])
                                        break
                            prev_latch = inv_latch_all.get(pos['position_id'])
                            if prev_latch != inv_obs_ms:
                                inv_latch_all[pos['position_id']] = inv_obs_ms
                                self.store.set_meta('open_pos_invalidation_latch', inv_latch_all, ts_ms=now)
                                try:
                                    import c05_decision_evidence as _de
                                    self.store.record_decision_evidence(
                                        _de.build_decision_evidence(
                                            'open_position_invalidation_triggered',
                                            plan_id=pid, symbol=prec['symbol'],
                                            plan_revision=prec['plan_revision'],
                                            state_from=prec['state'], state_to=prec['state'],
                                            reason='open_position_invalidation_expr_triggered',
                                            price=price, evaluation_ms=now, transition_ms=now,
                                            metrics={'stop_level': stop_lv, 'policy': inv_policy},
                                        ),
                                        evidence_id=f'ev:openinv:{pos["position_id"]}:{inv_obs_ms}',
                                        ts_ms=now,
                                    )
                                except Exception:
                                    pass
                            wake_candidates.append({
                                'plan_id': pid,
                                'reason': 'open_position_invalidation_expr_triggered',
                                'episode_key': f'open_inv:{inv_obs_ms}',
                            })
            if pos is None:
                continue
            # Final destination target check if open position reached final target_levels[-1]
            t_levels = sat.get('target_levels') or []
            if t_levels:
                final_tgt = float(t_levels[-1])
                hit_tgt = (price >= final_tgt) if pos['direction'] == 'long' else (price <= final_tgt)
                if hit_tgt:
                    ex_tgt = self._execute_market_exit_with_liquidity(
                        prec=prec, pos=pos, tk=tk, price=price,
                        requested_fraction=1.0,
                        event_id=f't1tgt:{pos["position_id"]}:{now}',
                        reason='tier1_final_target',
                        now_ms=now,
                    )
                    actions.append({'plan_id': pid, 'action': 'target_exit', 'result': ex_tgt['result']})
                    continue
            # Independent position_management_horizon_ts / reassessment_deadline_ts checks via canonical schedule!
            # NOTE: entry_expiry_ts NEVER closes an active open position!
            eff_open = sem.evaluate_effective_reassessment_schedule(
                self.store, prec, now_ms=now, current_price=price, include_horizon=True, open_position=pos,
            )
            if eff_open['due'] and eff_open.get('episode_key'):
                wake_candidates.append({
                    'plan_id': pid,
                    'reason': eff_open['reason'] or 'reassessment_deadline_reached',
                    'episode_key': eff_open['episode_key'],
                })

        # WP05: Explicit protection degraded mode when any open position cannot be observed
        prev_pdm = self.store.get_meta('protection_degraded_mode')
        if unobs_open_positions:
            b_st_pdm = self.hub.native_budget_status() or {}
            budget_conflict = bool(b_st_pdm.get('stopped') or b_st_pdm.get('critical_exhausted'))
            pdm_since = (
                int(prev_pdm['since_ms'])
                if isinstance(prev_pdm, dict) and prev_pdm.get('active') and prev_pdm.get('since_ms') is not None
                else now
            )
            prot_degraded_mode = {
                'active': True,
                'reason': 'protection_unobservable_budget_conflict' if budget_conflict else 'open_position_protection_unobservable',
                'budget_conflict': budget_conflict,
                'unobservable_positions': unobs_open_positions,
                'since_ms': pdm_since,
                'checked_ms': now,
            }
            self.store.set_meta('protection_degraded_mode', prot_degraded_mode, ts_ms=now)
        else:
            prot_degraded_mode = {'active': False, 'reason': None, 'budget_conflict': False, 'unobservable_positions': [], 'checked_ms': now}
            if isinstance(prev_pdm, dict) and prev_pdm.get('active'):
                prot_degraded_mode['cleared_ms'] = now
                self.store.set_meta('protection_degraded_mode', prot_degraded_mode, ts_ms=now)

        # 1b. Evaluate MONITOR_ONLY plans for invalidation, reassessment deadlines & promotion wakes (RC5 D-05/§18)
        # Never auto-promote directly on a single condition: emit a wake_candidate for LLM reassessment
        # (promotion requires `promote_monitor_only` with valid compiled economics & portfolio headroom).
        for mrec in self.store.list_plans(states=('MONITOR_ONLY',)):
            mpid = mrec['plan_id']
            mplan = mrec['plan']
            mclocks = mplan.get('clocks') or {}
            # WP3.1: Deterministic entry_expiry_ts expiration for MONITOR_ONLY plans (eliminates zombie monitoring/wakes)
            if mclocks.get('entry_expiry_ts') is not None and now >= int(mclocks['entry_expiry_ts']):
                ev_mexp = self._build_transition_evidence(
                    prec=mrec, now_ms=now, rule='entry_expiry_ts',
                    threshold=int(mclocks['entry_expiry_ts']), observed_value=now,
                )
                self.store.transition_plan(
                    mpid, 'EXPIRED_ENTRY', expected_revision=mrec['plan_revision'],
                    reason='monitor_only_entry_expiry_ts_reached', evidence=ev_mexp, evaluation_ms=now, ts_ms=now,
                )
                actions.append({
                    'plan_id': mpid, 'symbol': mrec['symbol'], 'plan_revision': mrec['plan_revision'],
                    'action': 'EXPIRED_ENTRY', 'from_state': 'MONITOR_ONLY', 'to': 'EXPIRED_ENTRY',
                    'reason': 'monitor_only_entry_expiry_ts_reached', 'rule': 'entry_expiry_ts',
                    'threshold': int(mclocks['entry_expiry_ts']), 'observed_value': now, 'eligible': True,
                    'evidence_recorded': True,
                })
                continue
            mtk = self.hub.latest_tick(mrec['symbol'])
            mtk_eval = self._evaluate_live_tick_price(mplan, mtk, now_ms=now, is_monitor_only=True)
            mprice = mtk_eval['price']
            mmetrics = {m['id']: m for m in (mplan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
            mview = V2MetricView(self.hub)
            # Invalidation check (non-resurrectable!)
            # Respect closed-bar invalidation_expr semantics: when invalidation_expr is authored using
            # closed bar/math/V4 metrics (no live.*), NEVER let an intrabar spot wick bypass it!
            minv_expr = mplan.get('invalidation_expr')
            closed_bar_checks = []
            minv_ast = engine.eval_expr(minv_expr, mmetrics, mview, now, trace=closed_bar_checks, temporal_mode='forward_transition', activation_ms=mrec.get('created_ms')) if minv_expr else None
            minv_uses_closed_only = bool(
                minv_expr is not None
                and compiler._expr_uses_capability_prefix(minv_expr, mmetrics, ('bar.', 'math.', 'v4.'))
                and not compiler._expr_uses_capability_prefix(minv_expr, mmetrics, ('live.',))
            )
            source = mplan.get('strategy_source') or {}
            minv_uses_closed_only |= bool(source.get('closed_invalidation') or (source.get('typed_conditions') or {}).get('invalidation') is not None)
            minv_lv = (mplan.get('stops_and_targets') or {}).get('invalidation_level')
            minv_hard_wick = (mplan.get('stops_and_targets') or {}).get('hard_wick_invalidation_level')
            eff_minv_px_lv = minv_hard_wick if minv_uses_closed_only else minv_lv
            # WP04: Gate live price invalidation on fresh, eligible live tick (stale/missing is unknown, NOT invalid!)
            minv_px = (
                mprice is not None and eff_minv_px_lv is not None and mrec.get('direction') in ('long', 'short')
                and ((mprice <= float(eff_minv_px_lv)) if mrec['direction'] == 'long' else (mprice >= float(eff_minv_px_lv)))
            )
            if minv_ast is True or minv_px:
                inv_rule = 'invalidation_expr' if minv_ast is True else ('hard_wick_invalidation_level' if minv_uses_closed_only else 'invalidation_level')
                ev_minv = self._build_transition_evidence(
                    prec=mrec, now_ms=now, price=mprice, tk_eval=(mtk_eval if minv_px else None),
                    rule=inv_rule, threshold=(float(eff_minv_px_lv) if minv_ast is not True and minv_px else None),
                    observed_value=(True if minv_ast is True else mprice),
                    closed_bar_checks=closed_bar_checks if minv_ast is True else None,
                )
                self.store.transition_plan(
                    mpid, 'INVALIDATED', expected_revision=mrec['plan_revision'],
                    reason='monitor_only_invalidation_triggered', evidence=ev_minv, evaluation_ms=now, ts_ms=now,
                )
                actions.append({
                    'plan_id': mpid, 'symbol': mrec['symbol'], 'plan_revision': mrec['plan_revision'],
                    'action': 'INVALIDATED', 'from_state': 'MONITOR_ONLY', 'to': 'INVALIDATED',
                    'reason': 'monitor_only_invalidation_triggered', 'rule': inv_rule,
                    'price': mprice, 'eligible': True, 'evidence_recorded': True,
                })
                continue
            mwakes = mplan.get('wake_triggers') or {}
            # WP5 5.10: Gate MONITOR_ONLY promotion wakes against authored confirmation_expr when present
            # so noisy price touches without required structural/OI/L2 preconditions do not spam Tier 3!
            mconf_expr = mplan.get('confirmation_expr')
            mconf_val = engine.eval_expr(mconf_expr, mmetrics, mview, now) if mconf_expr else True
            mconf_gate_ok = (mconf_val is True) if mwakes.get('require_confirmation_true') else (mconf_val is not False)
            mconf_mode = str((mplan.get('entry_policy') or {}).get('confirmation_mode') or 'mandatory').lower()
            if mconf_mode == 'advisory' and not mwakes.get('require_confirmation_true'):
                mconf_gate_ok = True
            forward_anchors = [
                v for v in (
                    mrec.get('created_ms'),
                    source.get('sequence_start_ms'),
                    source.get('published_ms'),
                )
                if type(v) is int and v > 0
            ]
            forward_anchor_ms = max(forward_anchors) if forward_anchors else None
            sequence_status = self.hub.entry_sequence_status(mplan, now, activation_ms=forward_anchor_ms)
            if sequence_status:
                source_stages = mplan['strategy_source']['entry_sequence']['stages']
                stage_id = sequence_status.get('awaiting_stage') or source_stages[-1]['id']
                stage = next(item for item in source_stages if item['id'] == stage_id)
                lane = sequence_stage_lane(stage['when'])
                bar = self.hub.latest_bar(mrec['symbol'], lane, closed_only=True)
                previous = self.__dict__.setdefault('_sequence_audit', {})
                stamp = (mrec['plan_revision'], stage_id, (bar or {}).get('ct'), (bar or {}).get('available_ms'),
                         sequence_status['satisfied'], mconf_val)
                if previous.get(mpid) != stamp and bar and bar['ct'] <= bar['available_ms'] <= now:
                    previous[mpid] = stamp
                    sequence_diagnostics.append({'plan_id': mpid, 'symbol': mrec['symbol'], 'plan_revision': mrec['plan_revision'],
                                    'action': 'MONITOR_SEQUENCE_OBSERVED', 'stage': stage_id, 'lane': lane,
                                    'close_ms': bar['ct'], 'available_ms': bar['available_ms'],
                                    'sequence_satisfied': sequence_status['satisfied'], 'confirmation_state': mconf_val,
                                    'wake_disposition': 'candidate' if sequence_status['satisfied'] and mconf_gate_ok else 'gate_pending'})
            if sequence_status is not None:
                # WP01: Sequence-required plans MUST NOT fall back to numeric trigger_expr before the full ordered sequence completes.
                if sequence_status['satisfied'] and mconf_gate_ok:
                    trig_fired = True
                    trigger_reason = 'entry_sequence_completed'
                    wake_reason = 'monitor_only_entry_sequence_completed'
                    witnesses = sequence_status.get('witnesses') or []
                    first_ct = witnesses[0]['close_ms'] if witnesses else 0
                    last_ct = witnesses[-1]['close_ms'] if witnesses else 0
                    wake_episode = f"monitor_sequence:{first_ct}:{last_ct}"
                else:
                    trig_fired = False
                    trigger_reason = 'entry_sequence_pending'
                    wake_reason = 'monitor_only_entry_sequence_completed'
                    wake_episode = 'monitor_sequence_pending'
            else:
                # WP01: Unsequenced watch-only trigger_expr must satisfy forward_transition eligibility watermark.
                trig_expr = mwakes.get('trigger_expr')
                trig_checks = []
                trig_fired = (
                    trig_expr is not None
                    and engine.eval_expr(
                        trig_expr, mmetrics, mview, now,
                        trace=trig_checks,
                        temporal_mode='forward_transition',
                        activation_ms=forward_anchor_ms,
                    ) is True
                    and mconf_gate_ok
                )
                trigger_reason = 'trigger_expr_true'
                wake_reason = 'monitor_only_promotion_review'
                elig_cts = [int(c['close_ms']) for c in trig_checks if c.get('eligible') and c.get('close_ms') is not None]
                wake_episode = f"monitor_only_trigger:{max(elig_cts)}" if elig_cts else 'monitor_only_trigger'
            episode_consumed = (
                trig_fired
                and self.store.is_targeted_refresh_episode_consumed(mpid, int(mrec.get('plan_revision') or 1), wake_episode)
            )
            if episode_consumed:
                trig_fired = False
            was_trig_active = bool(self._monitor_trigger_active.get(mpid))
            self._monitor_trigger_active[mpid] = trig_fired
            if trig_fired:
                wake_candidates.append({
                    'plan_id': mpid, 'reason': wake_reason,
                    'episode_key': wake_episode, 'from_state': 'MONITOR_ONLY',
                    'plan_revision': mrec['plan_revision'],
                })
                actions.append({
                    'plan_id': mpid, 'symbol': mrec['symbol'], 'action': 'MONITOR_ONLY_WAKE', 'reason': trigger_reason,
                    'episode_duplicate': was_trig_active,
                })
            else:
                m_due, m_due_ep = self._is_reassessment_due(mrec, clocks=mclocks, now_ms=now, price=mprice)
                if m_due and m_due_ep:
                    full_ep = f'monitor_only_{m_due_ep}'
                    was_dl_dup = (self._monitor_deadline_active.get(mpid) == full_ep)
                    self._monitor_deadline_active[mpid] = full_ep
                    wake_candidates.append({
                        'plan_id': mpid, 'reason': 'monitor_only_reassessment_due',
                        'episode_key': full_ep, 'from_state': 'MONITOR_ONLY',
                    })
                    actions.append({
                        'plan_id': mpid, 'symbol': mrec['symbol'], 'action': 'MONITOR_ONLY_WAKE', 'reason': 'reassessment_deadline_reached',
                        'episode_duplicate': was_dl_dup,
                    })
                else:
                    self._monitor_deadline_active.pop(mpid, None)

        # 2. Process pre-entry ARMED / CONDITION_SATISFIED / ENTRY_ELIGIBLE / SIM_ORDER_SUBMITTED plans
        for prec in self.store.list_plans(states=('ARMED', 'CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED')):
            pid = prec['plan_id']
            plan = prec['plan']
            clocks = plan.get('clocks') or {}
            # Independent entry_expiry_ts check (pre-entry only; operates even when live tick is missing/stale!)
            if clocks.get('entry_expiry_ts') and now >= clocks['entry_expiry_ts']:
                ev_exp = self._build_transition_evidence(
                    prec=prec, now_ms=now, rule='entry_expiry_ts',
                    threshold=int(clocks['entry_expiry_ts']), observed_value=now,
                )
                self.store.transition_plan(
                    pid, 'EXPIRED_ENTRY', expected_revision=prec['plan_revision'],
                    reason='entry_expiry_ts_reached', evidence=ev_exp, evaluation_ms=now, ts_ms=now,
                )
                actions.append({
                    'plan_id': pid, 'symbol': prec['symbol'], 'plan_revision': prec['plan_revision'],
                    'action': 'EXPIRED_ENTRY', 'from_state': prec['state'], 'to': 'EXPIRED_ENTRY',
                    'reason': 'entry_expiry_ts_reached', 'rule': 'entry_expiry_ts',
                    'threshold': int(clocks['entry_expiry_ts']), 'observed_value': now, 'eligible': True,
                    'evidence_recorded': True,
                })
                continue
            tk = self.hub.latest_tick(prec['symbol'])
            # WP04: Unified source-specific freshness gate BEFORE any live price-dependent decision!
            tk_eval = self._evaluate_live_tick_price(plan, tk, now_ms=now, is_monitor_only=False)
            price = tk_eval['price']
            sat = plan.get('stops_and_targets') or {}
            ep = plan.get('entry_policy') or {}
            inv_lv = sat.get('invalidation_level')
            metrics_map = {m['id']: m for m in (plan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
            wo_cur = self.store.get_meta(f'working_order:{pid}') if prec['state'] == 'SIM_ORDER_SUBMITTED' else None
            rlo, rhi = entry_region_with_elastic_bounds(plan)
            if price is not None:
                # RC5 D-01/§11: Shared semantics for remaining-R and missed-move guard (ONLY on fresh eligible price!)
                mm_guard = sem.evaluate_missed_move_guard(
                    plan, direction=prec['direction'] or 'long', current_price=price, working_order=wo_cur,
                )
                rem_r = mm_guard['remaining_r']
                dist_bps = distance_to_entry_bps(plan, price)
                view = V2MetricView(self.hub, plan_metrics={'remaining_r_ratio': rem_r, 'distance_to_entry_bps': dist_bps})
            else:
                mm_guard = {'breached': False, 'reason': None, 'remaining_r': None, 'detail': {}}
                rem_r = None
                dist_bps = None
                view = V2MetricView(self.hub, plan_metrics={})

            # Invalidation check (non-resurrectable!)
            # Closed-bar invalidation_expr operates EVEN when live tick is missing/stale!
            # Live-price invalidation (`inv_px`) operates ONLY when `price` is fresh & eligible!
            inv_expr = plan.get('invalidation_expr')
            inv_uses_closed_only = bool(
                inv_expr is not None
                and compiler._expr_uses_capability_prefix(inv_expr, metrics_map, ('bar.', 'math.', 'v4.'))
                and not compiler._expr_uses_capability_prefix(inv_expr, metrics_map, ('live.',))
            )
            source = plan.get('strategy_source') or {}
            typed_conditions = source.get('typed_conditions') or {}
            source_invalidation = bool(source.get('closed_invalidation') or typed_conditions.get('invalidation') is not None)
            inv_uses_closed_only |= source_invalidation
            can_eval_inv_ast = bool(
                inv_expr is not None
                and (price is not None or inv_uses_closed_only)
                and all(mid in metrics_map for mid in ws1.expr_refs(inv_expr))
            )
            closed_bar_checks = []
            inv_ast = engine.eval_expr(inv_expr, metrics_map, view, now, trace=closed_bar_checks, temporal_mode='forward_transition', activation_ms=prec.get('created_ms')) if can_eval_inv_ast else None
            inv_initial = engine.eval_expr(inv_expr, metrics_map, view, now, temporal_mode='initial_assessment') if (can_eval_inv_ast and inv_ast is None) else inv_ast
            eff_inv_px_lv = sat.get('hard_wick_invalidation_level') if inv_uses_closed_only else inv_lv
            inv_px = (
                price is not None and eff_inv_px_lv is not None
                and ((price <= float(eff_inv_px_lv)) if prec['direction'] == 'long' else (price >= float(eff_inv_px_lv)))
            )
            if inv_ast is True or inv_px:
                inv_rule = 'invalidation_expr' if inv_ast is True else ('hard_wick_invalidation_level' if inv_uses_closed_only else 'invalidation_level')
                ev_inv = self._build_transition_evidence(
                    prec=prec, now_ms=now, price=price, tk_eval=(tk_eval if inv_px else None),
                    rule=inv_rule, threshold=(float(eff_inv_px_lv) if inv_ast is not True and inv_px else None),
                    observed_value=(True if inv_ast is True else price),
                    closed_bar_checks=closed_bar_checks if inv_ast is True else None,
                )
                self.store.transition_plan(
                    pid, 'INVALIDATED', expected_revision=prec['plan_revision'],
                    reason='tier1_invalidation_triggered', evidence=ev_inv, evaluation_ms=now, ts_ms=now,
                )
                actions.append({
                    'plan_id': pid, 'symbol': prec['symbol'], 'plan_revision': prec['plan_revision'],
                    'action': 'INVALIDATED', 'from_state': prec['state'], 'to': 'INVALIDATED',
                    'reason': 'tier1_invalidation_triggered', 'rule': inv_rule,
                    'threshold': (float(eff_inv_px_lv) if inv_px and eff_inv_px_lv is not None else None),
                    'observed_value': (price if inv_px else True), 'price': price, 'eligible': True,
                    'evidence_recorded': True,
                })
                continue

            # Missed-move protection guard (ONLY on fresh eligible live price; NEVER on stale/missing tick!)
            if price is not None and mm_guard['breached'] is True:
                mm_reason = str(mm_guard.get('reason') or 'missed_move_cancel_triggered')
                mm_detail = mm_guard.get('detail') or {}
                mmc_cfg = sem._mmc(plan)
                if 'max_chase_level' in mm_reason:
                    mm_rule = 'max_chase_level'
                    mm_thresh = mmc_cfg.get('max_chase_level') if mmc_cfg.get('max_chase_level') is not None else ep.get('max_chase_level')
                elif 'destination_reached' in mm_reason:
                    mm_rule = 'destination_reached_before_fill'
                    mm_thresh = mm_detail.get('destination')
                else:
                    mm_rule = 'min_remaining_r_ratio'
                    mm_thresh = mmc_cfg.get('min_remaining_r_ratio') if mmc_cfg.get('min_remaining_r_ratio') is not None else ep.get('min_remaining_r_ratio')
                ev_cancel = self._build_transition_evidence(
                    prec=prec, now_ms=now, price=price, tk_eval=tk_eval,
                    rule=mm_rule, threshold=mm_thresh, observed_value=price,
                    metrics={
                        'remaining_r': rem_r,
                        'basis': mm_detail.get('basis'),
                        'destination': mm_detail.get('destination'),
                    },
                )
                self.store.transition_plan(
                    pid, 'CANCELLED', expected_revision=prec['plan_revision'],
                    reason=mm_reason, evidence=ev_cancel, evaluation_ms=now, ts_ms=now,
                )
                actions.append({
                    'plan_id': pid, 'symbol': prec['symbol'], 'plan_revision': prec['plan_revision'],
                    'from_state': prec['state'], 'to': 'CANCELLED', 'state': 'CANCELLED',
                    'action': 'CANCELLED_MISSED_MOVE',
                    'reason': mm_reason, 'missed_move_reason': mm_reason,
                    'rule': mm_rule, 'threshold': mm_thresh, 'observed_value': price, 'price': price,
                    'source': tk_eval.get('source'), 'price_basis': tk_eval.get('price_basis'),
                    'observation_end_ms': tk_eval.get('observation_end_ms'),
                    'available_ms': tk_eval.get('available_ms'),
                    'decision_ms': now, 'market_age_ms': tk_eval.get('market_age_ms'),
                    'eligible': True, 'evidence_recorded': True,
                    'remaining_r': rem_r,
                    'basis': mm_detail.get('basis'),
                    'destination': mm_detail.get('destination'),
                })
                continue

            # Authored Tier-3 wake expression (suppress on same-tick activation transition unless opted in)
            wakes = plan.get('wake_triggers') or {}
            trig_expr = wakes.get('trigger_expr')
            can_eval_trig = bool(
                trig_expr is not None
                and all(mid in metrics_map for mid in ws1.expr_refs(trig_expr))
            )
            pending_authored_wake = (
                can_eval_trig
                and engine.eval_expr(trig_expr, metrics_map, view, now) is True
            )

            # Dynamic monitoring profile update & region check ONLY when live price is fresh & eligible!
            if price is not None:
                new_tier = compute_profile_tier(prec['direction'] or 'long', price, rlo, rhi, has_open_position=False)
                if new_tier != prec['profile_tier']:
                    self.store.update_profile_tier(pid, new_tier, ts_ms=now)
                    prec['profile_tier'] = new_tier
                in_region = (rlo <= price <= rhi)
            else:
                new_tier = prec['profile_tier']
                in_region = False
            conf_expr = plan.get('confirmation_expr')
            can_eval_conf = bool(
                conf_expr is not None
                and all(mid in metrics_map for mid in ws1.expr_refs(conf_expr))
            )
            conf_val = engine.eval_expr(conf_expr, metrics_map, view, now) if can_eval_conf else (True if conf_expr is None else None)
            conf_mode = str(ep.get('confirmation_mode') or 'mandatory').lower()
            sequence_status = self.hub.entry_sequence_status(plan, now)
            sequence_ok = sequence_status is None or sequence_status['satisfied']
            invalidation_available = not source_invalidation or (inv_ast is False) or (inv_ast is None and inv_initial is False)
            confirmation_ok = conf_val is True or conf_mode == 'advisory'
            source_readiness_ok = compiler.readiness_preserved(plan, metrics_map)
            if not source_readiness_ok and compiler.readiness_qualitative_ids(plan):
                active_ids = _active_readiness_ids(self.store, prec, now, hub=self.hub)
                source_readiness_ok = compiler.readiness_preserved(plan, metrics_map, active_ids)
                if not source_readiness_ok and price is not None and sequence_ok and invalidation_available and confirmation_ok:
                    wake_candidates.append({
                        'plan_id': pid, 'reason': 'readiness_evidence_renewal',
                        'episode_key': 'readiness_evidence_renewal',
                    })
            entry_gates_ok = sequence_ok and invalidation_available and confirmation_ok and source_readiness_ok
            # Emit authored wake immediately only when the plan is NOT undergoing its initial activation transition.
            will_activate = (prec['state'] in ('ARMED', 'CONDITION_SATISFIED') and in_region and entry_gates_ok)
            if pending_authored_wake:
                if will_activate and not bool(wakes.get('wake_on_activation', False)):
                    actions.append({'plan_id': pid, 'action': 'WAKE_SUPPRESSED_ON_ACTIVATION', 'episode_duplicate': True})
                else:
                    wake_candidates.append({'plan_id': pid, 'reason': 'authored_wake_expr', 'episode_key': 'wake_expr',
                                            'plan_revision': prec['plan_revision']})
            # RC5-F02: Material contradictory confirmation on a resting order blocks unauthorized
            # new fills on the SAME tick AND subsequent ticks until validly reassessed or recovered!
            allow_conf_recovery = bool(ep.get('allow_confirmation_recovery', True))
            wo_flag_key = f'working_order:{pid}'
            wo_flag = self.store.get_meta(wo_flag_key) or {} if prec['state'] == 'SIM_ORDER_SUBMITTED' else {}
            if prec['state'] == 'SIM_ORDER_SUBMITTED':
                # Preserve existing booked exposure and its reservation. Pause
                # new simulated fills while other open exposure is unobservable.
                if prot_degraded_mode['active'] and 'protection_pause_ms' not in wo_flag:
                    wo_flag['protection_pause_ms'] = prot_degraded_mode['since_ms']
                    self.store.set_meta(wo_flag_key, wo_flag, ts_ms=now)
                elif not prot_degraded_mode['active'] and 'protection_pause_ms' in wo_flag:
                    wo_flag.pop('protection_pause_ms')
                    wo_flag['protection_resumed_ms'] = now
                    self.store.set_meta(wo_flag_key, wo_flag, ts_ms=now)
                # Pause once on a mandatory gate loss. On recovery, ignore
                # bars printed during the paused interval, including across restart.
                guarded_plan = (sequence_status is not None or source_invalidation or typed_conditions.get('readiness') is not None
                                or compiler.readiness_obligations_unresolved(plan))
                gate_was_blocked = bool(wo_flag.get('strategy_gate_blocked'))
                if guarded_plan and not entry_gates_ok and not gate_was_blocked:
                    wo_flag['strategy_gate_blocked'] = True
                    self.store.set_meta(wo_flag_key, wo_flag, ts_ms=now)
                if conf_val is False and conf_mode != 'advisory':
                    is_new_contradiction = not bool(wo_flag.get('confirmation_contradicted'))
                    if is_new_contradiction:
                        wo_flag['confirmation_contradicted'] = True
                        wo_flag['confirmation_contradicted_ms'] = now
                        wo_flag['confirmation_block_episode_id'] = int(wo_flag.get('confirmation_block_episode_id') or 0) + 1
                        self.store.set_meta(wo_flag_key, wo_flag, ts_ms=now)
                    # WP5 5.03: Only wake LLM if contradiction persists beyond authored persistence threshold
                    # (defaults to 0 ms when not set so existing immediate-wake tests preserve behavior;
                    # authored contradiction_reassess_ms > 0 allows deterministic recovery without premature wakes).
                    wa = plan.get('worker_autonomy') or {}
                    persist_ms = int(wa.get('contradiction_reassess_ms') or ep.get('contradiction_reassess_ms') or 0)
                    contradicted_since = int(wo_flag.get('confirmation_contradicted_ms') or now)
                    if persist_ms <= 0 or (now - contradicted_since) >= persist_ms:
                        wake_candidates.append({
                            'plan_id': pid, 'reason': 'confirmation_contradicted', 'episode_key': 'conf_contradicted',
                        })
                    if conf_mode != 'advisory':
                        # WP1 1.04: Keep portfolio_reservations ACTIVE while SIM_ORDER_SUBMITTED!
                        actions.append({
                            'plan_id': pid, 'action': 'FILL_BLOCKED_CONFIRMATION_CONTRADICTED',
                            'confirmation_mode': conf_mode,
                            'episode_duplicate': not is_new_contradiction,
                        })
                        if is_new_contradiction:
                            try:
                                import c05_decision_evidence as _de
                                self.store.record_decision_evidence(
                                    _de.build_decision_evidence(
                                        'confirmation_contradicted', plan_id=pid, symbol=prec['symbol'],
                                        plan_revision=prec['plan_revision'], state_from=prec['state'], state_to=prec['state'],
                                        reason='mandatory_confirmation_contradicted',
                                        price=price, evaluation_ms=now, transition_ms=now,
                                        metrics={'confirmation_mode': conf_mode},
                                    ),
                                    evidence_id=f'ev:conf_contra:{pid}:{wo_flag["confirmation_block_episode_id"]}',
                                    ts_ms=now,
                                )
                            except Exception:
                                pass
                        continue
                elif conf_val is True and wo_flag.get('confirmation_contradicted'):
                    if allow_conf_recovery and not wo_flag.get('require_llm_resume'):
                        wo_flag['confirmation_contradicted'] = False
                        wo_flag['confirmation_recovered_ms'] = now
                        wo_flag['awaiting_reassessment_logged'] = False
                        self.store.set_meta(wo_flag_key, wo_flag, ts_ms=now)
                        actions.append({
                            'plan_id': pid, 'action': 'CONFIRMATION_RECOVERED',
                            'confirmation_mode': conf_mode,
                            'episode_duplicate': False,
                        })
                    elif conf_mode != 'advisory':
                        is_dup_await = bool(wo_flag.get('awaiting_reassessment_logged'))
                        if not is_dup_await:
                            wo_flag['awaiting_reassessment_logged'] = True
                            self.store.set_meta(wo_flag_key, wo_flag, ts_ms=now)
                        actions.append({
                            'plan_id': pid, 'action': 'FILL_BLOCKED_AWAITING_REASSESSMENT',
                            'episode_duplicate': is_dup_await,
                        })
                        continue
                elif conf_val is None and wo_flag.get('confirmation_contradicted') and conf_mode != 'advisory':
                    # Contradiction stays latched while confirmation evidence is unavailable/unknown.
                    actions.append({
                        'plan_id': pid, 'action': 'FILL_BLOCKED_CONFIRMATION_CONTRADICTED',
                        'confirmation_mode': conf_mode,
                        'episode_duplicate': True,
                    })
                    continue
                if guarded_plan and not entry_gates_ok:
                    continue
                if guarded_plan and gate_was_blocked:
                    wo_flag['strategy_gate_blocked'] = False
                    wo_flag['strategy_gate_resumed_ms'] = now
                    self.store.set_meta(wo_flag_key, wo_flag, ts_ms=now)
            # Legacy working orders may fill on qualified bar evidence after the
            # activation quote ages out. Authored strategy guards remain live.
            if prec['state'] == 'SIM_ORDER_SUBMITTED' or (price is not None and entry_gates_ok and in_region):
                if prec['state'] == 'ARMED':
                    evidence = None
                    if sequence_status:
                        witnesses = sequence_status['witnesses']
                        evidence = {
                            'metrics': {'entry_sequence_satisfied': True},
                            'source_refs': witnesses,
                            'evidence_timestamps': {
                                'observation_end_ms': witnesses[-1]['close_ms'],
                                'available_ms': max(item['available_ms'] for item in witnesses),
                            },
                        }
                    prec = self.store.transition_plan(pid, 'CONDITION_SATISFIED', expected_revision=prec['plan_revision'], reason='region_and_confirmation_met', profile_tier=new_tier, evidence=evidence, ts_ms=now)
                if prec['state'] == 'CONDITION_SATISFIED':
                    prec = self.store.transition_plan(pid, 'ENTRY_ELIGIBLE', expected_revision=prec['plan_revision'], reason='entry_eligible', profile_tier='decision_critical', ts_ms=now)
                entry_eligible_batch.append((prec, price, (tk.get('bar') if tk else None)))

        # 3. Resolve simultaneous competing entries through PortfolioCoordinator
        if entry_eligible_batch:
            # WP05: When protection_degraded_mode is active (an open position is unobservable), block NEW
            # pre-entry exposure while still allowing already-submitted working orders to evaluate qualified bars!
            if prot_degraded_mode.get('active'):
                kept_batch = []
                for item_b in entry_eligible_batch:
                    prec_b = item_b[0]
                    if prec_b['state'] == 'SIM_ORDER_SUBMITTED':
                        kept_batch.append(item_b)
                    else:
                        actions.append({
                            'plan_id': prec_b['plan_id'],
                            'symbol': prec_b['symbol'],
                            'action': 'ENTRY_BLOCKED_PROTECTION_DEGRADED',
                            'reason': prot_degraded_mode.get('reason'),
                        })
                entry_eligible_batch = kept_batch
        if entry_eligible_batch:
            resolved = self.portfolio.resolve_competing_entries([x[0] for x in entry_eligible_batch])
            by_pid = {x[0]['plan_id']: x for x in entry_eligible_batch}
            if resolved['needs_joint_consultation']:
                for prec in resolved['ordered']:
                    wake_candidates.append({'plan_id': prec['plan_id'], 'reason': 'competing_entries_joint_consultation', 'episode_key': 'competing_entries'})
            else:
                for prec in resolved['ordered']:
                    _, price, tick_bar = by_pid[prec['plan_id']]
                    plan = prec['plan']
                    ep = plan['entry_policy']
                    sz = plan.get('sizing_and_costs') or {}
                    notional = float(sz['reference_notional_usd'])
                    order_type = sz.get('order_type', 'limit')
                    stop_lv = (plan.get('stops_and_targets') or {}).get('stop_level') or (plan.get('stops_and_targets') or {}).get('invalidation_level')
                    if order_type in ('limit', 'stop_limit'):
                        protection_pause = None
                        lim_px = sem.resting_price(plan, prec['direction']) or float(ep['region_high'] if prec['direction'] == 'long' else ep['region_low'])
                        wo_key = f'working_order:{prec["plan_id"]}'
                        wo = self.store.get_meta(wo_key) or {}
                        # Atomically reserve portfolio risk + persist working_order + transition to SIM_ORDER_SUBMITTED (WP1.4)
                        if not wo.get('activated_ms'):
                            if price is None:
                                continue
                            with self.store.atomic():
                                resv = self.portfolio.try_reserve_for_entry(prec, ts_ms=now)
                                if not resv['reserved']:
                                    actions.append({'plan_id': prec['plan_id'], 'action': 'entry_blocked_capacity', 'reason': resv['reason']})
                                    continue
                                wo = {
                                    'activated_ms': now,
                                    'order_type': order_type,
                                    'working_limit_price': lim_px,
                                    'initial_limit_price': lim_px,
                                    'stop_trigger_price': float(ep['stop_trigger_price']) if ep.get('stop_trigger_price') is not None else None,
                                    'stop_triggered_ms': None,
                                }
                                self.store.set_meta(wo_key, wo, ts_ms=now)
                                if prec['state'] == 'ENTRY_ELIGIBLE':
                                    prec = self.store.transition_plan(
                                        prec['plan_id'], 'SIM_ORDER_SUBMITTED',
                                        expected_revision=prec['plan_revision'],
                                        reason=f'passive_{order_type}_order_activated',
                                        profile_tier='decision_critical', ts_ms=now,
                                    )
                        else:
                            resv = self.portfolio.try_reserve_for_entry(prec, ts_ms=now)
                            if not resv['reserved']:
                                actions.append({'plan_id': prec['plan_id'], 'action': 'entry_blocked_capacity', 'reason': resv['reason']})
                                continue
                            lim_px = float(wo['working_limit_price'])
                            notional = float(wo.get('working_notional_usd') or notional)
                            protection_pause = wo.get('protection_pause_ms')
                            if ep.get('allow_elastic_repricing') is True and order_type == 'limit' and protection_pause is None:
                                tk_sym = self.hub.latest_tick(prec['symbol']) or {}
                                reprice_px = price if price is not None else (float(tk_sym['last']) if tk_sym.get('last') is not None else None)
                                if reprice_px is None:
                                    continue
                                tick_sz = ep.get('tick_size') or tk_sym.get('tick_size')
                                vol_bps = tk_sym.get('volatility_bps')
                                bb = tk_sym.get('bid')
                                ba = tk_sym.get('ask')
                                # RC5-P02 + RC6-V06: Require genuine executable BBO with a valid explicit integer timestamp
                                # (never treat synthetic mark-derived ticks or bool/float/str/<=0/future timestamps as fresh BBO!).
                                bbo_gen = (tk_sym.get('bbo_genuine') is not False) and (tk_sym.get('evidence_kind') != 'mark_index_only')
                                raw_ts = tk_sym.get('bbo_available_ms') if (bbo_gen and tk_sym.get('bbo_available_ms') is not None) else (
                                    (tk_sym.get('available_ms') if tk_sym.get('available_ms') is not None else tk_sym.get('ts_ms')) if bbo_gen else None
                                )
                                max_age_raw = ep.get('max_bbo_age_ms')
                                max_bbo_age = max_age_raw if (type(max_age_raw) is int and max_age_raw >= 0) else 15_000
                                ts_valid = bbo_gen and type(raw_ts) is int and raw_ts > 0
                                bbo_age_ms = (now - raw_ts) if ts_valid else None
                                try:
                                    bb_f = float(bb) if (bbo_gen and bb is not None and not isinstance(bb, bool)) else None
                                    ba_f = float(ba) if (bbo_gen and ba is not None and not isinstance(ba, bool)) else None
                                except (TypeError, ValueError):
                                    bb_f = None
                                    ba_f = None
                                bbo_age_ok = (
                                    bbo_gen
                                    and bb_f is not None and ba_f is not None
                                    and math.isfinite(bb_f) and math.isfinite(ba_f)
                                    and bb_f > 0 and ba_f > 0
                                    and bbo_age_ms is not None
                                    and 0 <= bbo_age_ms <= max_bbo_age
                                )
                                cap_sum = self.portfolio.risk_capacity_summary() if self.portfolio is not None else {}
                                cl_id = prec.get('cluster_id')
                                cl_rem = (
                                    ((cap_sum.get('cluster_risk') or {}).get(cl_id) or {}).get('remaining_risk_usd', cap_sum.get('max_cluster_risk_usd'))
                                    if cl_id and cap_sum.get('max_cluster_risk_usd') is not None else None
                                )
                                # RC5-P01: Read actual `positions.notional_usd` column (not nonexistent `filled_notional_usd`).
                                pos_cur = self.store.get_open_position(prec['plan_id'])
                                filled_not = float((pos_cur or {}).get('notional_usd') or 0.0)
                                rprop = sem.propose_reprice(
                                    plan, direction=prec['direction'], current_price=reprice_px,
                                    working_limit=lim_px,
                                    tick_size=(float(tick_sz) if tick_sz else None),
                                    volatility_bps=(float(vol_bps) if vol_bps else None),
                                    best_bid=bb_f,
                                    best_ask=ba_f,
                                    bbo_fresh=(price is not None and bbo_age_ok),
                                    notional_usd=notional,
                                    filled_notional_usd=filled_not,
                                    qty_step=(float(sz['qty_step']) if sz.get('qty_step') else None),
                                    min_notional_usd=(float(sz['min_notional_usd']) if sz.get('min_notional_usd') else None),
                                    portfolio_remaining_usd=cap_sum.get('remaining_portfolio_risk_usd'),
                                    cluster_remaining_usd=cl_rem,
                                )
                                if rprop['action'] == 'reprice':
                                    old_lim = lim_px
                                    old_not = notional
                                    lim_px = float(rprop['new_limit'])
                                    if rprop.get('adjusted_notional_usd') is not None:
                                        notional = float(rprop['adjusted_notional_usd'])
                                    wo['working_limit_price'] = lim_px
                                    wo['working_notional_usd'] = notional
                                    if rprop.get('adjusted_qty') is not None:
                                        wo['working_qty'] = float(rprop['adjusted_qty'])
                                    wo['last_reprice_ms'] = now
                                    wo['reprice_count'] = int(wo.get('reprice_count') or 0) + 1
                                    wo.pop('last_reprice_defer_sig', None)
                                    self.store.set_meta(wo_key, wo, ts_ms=now)
                                    ev_payload = {
                                        'plan_id': prec['plan_id'], 'action': 'ELASTIC_REPRICE',
                                        'old_limit': old_lim, 'new_limit': lim_px,
                                        'old_notional_usd': old_not, 'new_notional_usd': notional,
                                        'filled_notional_usd': filled_not,
                                        'adjusted_rem_notional_usd': rprop.get('adjusted_rem_notional_usd'),
                                        'quantity_reduced': bool(rprop.get('quantity_reduced')),
                                        'original_loss_usd': rprop.get('original_loss_usd'),
                                        'new_loss_usd': rprop.get('new_loss_usd'),
                                        'best_bid': rprop.get('best_bid'), 'best_ask': rprop.get('best_ask'),
                                        'passive_verified': rprop.get('passive_verified'),
                                        'bound': rprop.get('bound'), 'remaining_r': rprop.get('remaining_r'),
                                        'reason': rprop.get('reason'),
                                    }
                                    actions.append(ev_payload)
                                    try:
                                        import c05_decision_evidence as _de
                                        self.store.record_decision_evidence(
                                            _de.build_decision_evidence(
                                                'elastic_reprice', plan_id=prec['plan_id'],
                                                symbol=prec['symbol'], plan_revision=prec['plan_revision'],
                                                state_from=prec['state'], state_to=prec['state'],
                                                reason=str(rprop.get('reason') or 'bounded_passive_follow'),
                                                price=price, evaluation_ms=now, transition_ms=now,
                                                metrics=ev_payload,
                                            ),
                                            ts_ms=now,
                                        )
                                    except Exception:
                                        pass
                                elif rprop['action'] == 'reassess':
                                    defer_reason = str(rprop.get('reason') or '')
                                    defer_sig = f'{defer_reason}:{lim_px:.10g}'
                                    is_dup_defer = (wo.get('last_reprice_defer_sig') == defer_sig)
                                    if not is_dup_defer:
                                        wo['last_reprice_defer_sig'] = defer_sig
                                        wo['last_reprice_defer_ms'] = now
                                        self.store.set_meta(wo_key, wo, ts_ms=now)
                                    # WP5 5.01: Routine failed elastic repricing (e.g. R-guard / stale BBO / risk cap)
                                    # deterministically holds the valid resting limit price unless the strategy explicitly
                                    # opted into wake_on_reprice_defer=True.
                                    wa_rp = plan.get('worker_autonomy') or {}
                                    routine_hold_reasons = (
                                        'repriced_economics_below_guard',
                                        'bbo_missing_or_stale_for_passive_reprice',
                                        'reprice_exceeds_risk_cap',
                                        'reprice_reduces_below_min_notional',
                                    )
                                    wake_on_defer = bool(wa_rp.get('wake_on_reprice_defer') or ep.get('wake_on_reprice_defer'))
                                    if wake_on_defer or not any(defer_reason.startswith(rr) for rr in routine_hold_reasons):
                                        if not is_dup_defer:
                                            wake_candidates.append({
                                                'plan_id': prec['plan_id'], 'reason': f'elastic_reprice_reassess:{defer_reason}',
                                                'episode_key': 'elastic_bound_reached',
                                            })
                                    actions.append({
                                        'plan_id': prec['plan_id'], 'action': 'ELASTIC_REPRICE_DEFERRED',
                                        'reason': rprop.get('reason'),
                                        'original_loss_usd': rprop.get('original_loss_usd'),
                                        'candidate_loss_usd': rprop.get('candidate_loss_usd'),
                                        'auto_held_resting_limit': not wake_on_defer,
                                        'episode_duplicate': is_dup_defer,
                                    })

                        # Candidate executed bars from independent hub bar history (never evicted by quote churn!)
                        hub_bars = self.hub.bar_history(prec['symbol'], '1m', closed_only=False)
                        # Only accept bars with real executed OHLC evidence (never quote_only)
                        cand_bars = [
                            b for b in hub_bars
                            if b.get('evidence_kind') != 'quote_only'
                            and 0 < b['observation_end_ms'] <= b['available_ms'] <= now
                        ]
                        if not cand_bars and price is not None and isinstance(tick_bar, dict) and tick_bar.get('evidence_kind') != 'quote_only':
                            cand_bars = [tick_bar]
                        if protection_pause is not None:
                            # Pre-pause evidence may settle an earlier simulated
                            # fill. A bar learned during the outage cannot.
                            cand_bars = [
                                b for b in cand_bars
                                if type(b.get('observation_end_ms')) is int
                                and type(b.get('available_ms')) is int
                                and 0 < b['observation_end_ms'] <= b['available_ms'] < protection_pause
                            ]
                            if not cand_bars or (order_type == 'stop_limit' and wo.get('stop_triggered_ms') is None):
                                actions.append({'plan_id': prec['plan_id'], 'symbol': prec['symbol'],
                                                'action': 'ENTRY_BLOCKED_PROTECTION_DEGRADED'})
                                continue

                        # F-01: Stop-limit trigger semantics — must trigger stop_trigger_price BEFORE limit fill!
                        eligibility_floor = max(
                            int(wo['activated_ms']),
                            int(wo.get('strategy_gate_resumed_ms') or 0),
                            int(wo.get('protection_resumed_ms') or 0),
                        )
                        effective_activation_ms = max(int(wo['activated_ms']), eligibility_floor)
                        if order_type == 'stop_limit':
                            trig_px = wo.get('stop_trigger_price')
                            if wo.get('stop_triggered_ms') is None:
                                triggered = False
                                if trig_px is not None:
                                    # Check fresh eligible live price OR post-activation bar reaching stop_trigger_price
                                    if price is not None and ((prec['direction'] == 'long' and price >= float(trig_px)) or (prec['direction'] == 'short' and price <= float(trig_px))):
                                        triggered = True
                                    else:
                                        for cb in cand_bars:
                                            if cb.get('t') is not None and int(cb['t']) < effective_activation_ms:
                                                continue
                                            if (prec['direction'] == 'long' and float(cb['h']) >= float(trig_px)) or (prec['direction'] == 'short' and float(cb['l']) <= float(trig_px)):
                                                triggered = True
                                                break
                                if not triggered:
                                    # WP1 1.04: Keep portfolio_reservations ACTIVE while working stop-limit rests!
                                    actions.append({'plan_id': prec['plan_id'], 'action': 'stop_limit_waiting_trigger', 'stop_trigger_price': trig_px})
                                    continue
                                wo['stop_triggered_ms'] = now
                                self.store.set_meta(wo_key, wo, ts_ms=now)
                                actions.append({'plan_id': prec['plan_id'], 'action': 'stop_limit_triggered', 'stop_trigger_price': trig_px, 'triggered_ms': now})
                            effective_activation_ms = max(int(wo['stop_triggered_ms']), eligibility_floor)

                        if not cand_bars:
                            # WP1 1.04: Keep portfolio_reservations ACTIVE while waiting for bar evidence!
                            actions.append({
                                'plan_id': prec['plan_id'],
                                'action': 'limit_waiting_bar_evidence',
                                'reason': 'quote_only_no_executed_bar_evidence',
                                'fill_confidence': 'unverified_quote_only',
                            })
                            continue

                        # Evaluate chronologically against post-activation executed bars (ignoring pre-activation bars!)
                        matched_bar = None
                        lres = None
                        last_status = 'not_reached'
                        for cb in cand_bars:
                            # Backward-compatible test bars without open timestamp 't' evaluate directly
                            act_guard = effective_activation_ms if cb.get('t') is not None else None
                            r_try = shadow_mod.evaluate_passive_limit_fill(
                                direction=prec['direction'] or 'long', limit_price=lim_px,
                                bar=cb, order_activated_ms=act_guard,
                            )
                            last_status = r_try['fill_status']
                            if r_try['filled']:
                                matched_bar = cb
                                lres = r_try
                                break
                        if lres is None or not lres['filled']:
                            # WP1 1.04: Keep portfolio_reservations ACTIVE while passive limit order rests unfilled!
                            actions.append({'plan_id': prec['plan_id'], 'action': last_status, 'working_limit_price': lim_px})
                            continue
                        fill_px, is_maker, sl_model, sl_bps, f_conf = lres['fill_price'], True, 'passive_limit', 0.0, lres['fill_confidence']
                        pos_open = self.store.get_open_position(prec['plan_id'])
                        filled_cur = float((pos_open or {}).get('notional_usd') or 0.0)
                        fill_notional = round(max(0.0, notional - filled_cur), 6) if filled_cur > 0 else notional
                        if filled_cur > 0 and fill_notional <= 1e-6:
                            actions.append({'plan_id': prec['plan_id'], 'action': 'already_filled_target', 'working_limit_price': lim_px})
                            continue
                        bar_id = matched_bar.get('t') if matched_bar.get('t') is not None else now
                        fill_event_id = f't1fill:{prec["plan_id"]}:{effective_activation_ms}:{bar_id}'
                    else:
                        if price is None:
                            actions.append({'plan_id': prec['plan_id'], 'symbol': prec['symbol'], 'action': 'entry_blocked_stale_price', 'reason': 'market_entry_requires_fresh_price'})
                            continue
                        fees_m = sem.resolve_plan_fee_and_slippage(plan)
                        tk_m = self.hub.latest_tick(prec['symbol']) or {}
                        quote_age = self._executable_bbo_age(tk_m, now)
                        max_quote_age = ep.get('max_bbo_age_ms')
                        max_quote_age = max_quote_age if type(max_quote_age) is int and max_quote_age >= 0 else 15_000
                        bbo_m_ok = quote_age is not None and quote_age <= max_quote_age
                        fill_book = self.hub.latest_l2_record(prec['symbol'], now_ms=now, max_age_ms=15_000)
                        mres = shadow_mod.compute_market_fill_price(
                            direction=prec['direction'] or 'long', is_entry=True, reference_price=price,
                            notional_usd=notional,
                            l2_book=fill_book['book'] if fill_book else None,
                            symbol=prec['symbol'],
                            synthetic_slippage_bps=fees_m['synthetic_slippage_bps'],
                            best_bid=(float(tk_m['bid']) if bbo_m_ok else None),
                            best_ask=(float(tk_m['ask']) if bbo_m_ok else None),
                            plan_assumed_slippage_bps=fees_m['assumed_slippage_bps'],
                        )
                        fill_px, is_maker, sl_model, sl_bps, f_conf = mres['fill_price'], False, mres['slippage_model'], mres['slippage_bps'], mres['fill_confidence']
                        fill_notional = round(notional * float(mres.get('filled_fraction', 1.0)), 6)
                        fill_event_id = f't1fill:{prec["plan_id"]}:{prec["plan_revision"]}:{now}'
                    with self.store.atomic():
                        current = self.store.get_plan(prec['plan_id'])
                        if current['plan_revision'] != prec['plan_revision']:
                            actions.append({'plan_id': prec['plan_id'], 'action': 'FILL_BLOCKED_PLAN_CHANGED'})
                            continue
                        fill_readiness = {}
                        if compiler.readiness_qualitative_ids(plan) or compiler.readiness_obligations_unresolved(plan):
                            metrics = {metric['id']: metric for metric in plan.get('metrics') or ()}
                            active_ids = _active_readiness_ids(self.store, current, now, hub=self.hub,
                                                               observation_records=fill_readiness)
                            if not compiler.readiness_preserved(plan, metrics, active_ids):
                                actions.append({'plan_id': prec['plan_id'], 'action': 'FILL_BLOCKED_READINESS_EVIDENCE'})
                                continue
                            if not is_maker:
                                book_ids = {record['observation_sha256']
                                            for records in fill_readiness.values() for record in records.values()
                                            if record['kind'] in compiler.READINESS_DEPTH_CAPABILITIES}
                                if book_ids and (not fill_book or book_ids != {fill_book['observation_sha256']}):
                                    actions.append({'plan_id': prec['plan_id'], 'action': 'FILL_BLOCKED_BOOK_CHANGED'})
                                    continue
                        if not is_maker:
                            resv = self.portfolio.try_reserve_for_entry(current, ts_ms=now)
                            if not resv['reserved']:
                                actions.append({'plan_id': prec['plan_id'], 'action': 'entry_blocked_capacity', 'reason': resv['reason']})
                                continue
                        filled = self.shadow.open_or_fill_position(
                            plan_id=prec['plan_id'], event_id=fill_event_id,
                            fill_price=fill_px, fill_notional_usd=fill_notional, target_notional_usd=notional,
                            stop_level=stop_lv, is_maker=is_maker,
                            maker_bps=float(sz.get('assumed_maker_bps', 2.0)), taker_bps=float(sz.get('assumed_taker_bps', 5.0)),
                            slippage_model=sl_model, slippage_bps=sl_bps, fill_confidence=f_conf,
                            require_active_reservation=True, ts_ms=now,
                        )
                        if fill_readiness:
                            self.store.record_event_idempotent(
                                f'{fill_event_id}:readiness', 'SHADOW_FILL_READINESS', plan_id=prec['plan_id'],
                                payload={'readiness_observations': fill_readiness}, ts_ms=now,
                            )
                    actions.append({'plan_id': prec['plan_id'], 'action': 'SIM_FILL', 'result': filled})

        if prot_health_map:
            open_position_ids = {p['position_id'] for p in self.store.list_positions(status='OPEN')}
            stale_ids = prot_health_map.keys() - open_position_ids
            for position_id in stale_ids:
                del prot_health_map[position_id]
            prot_health_dirty = prot_health_dirty or bool(stale_ids)
        if prot_health_dirty:
            self.store.set_meta('position_protection_health', prot_health_map, ts_ms=now)

        # Separate live observation cursor & worker continuity cursor from verified historical watermark:
        # NEVER overwrite last_seen_ms while unresolved historical recovery intervals remain!
        self.store.set_meta('live_observation_cursor_ms', now, ts_ms=now)
        self.store.set_meta('worker_continuity_cursor_ms', now, ts_ms=now)
        unresolved_rec = self.store.get_meta('unresolved_recovery_intervals') or {}
        if not unresolved_rec:
            self.store.set_meta('last_seen_ms', now, ts_ms=now)
        return {'now_ms': now, 'actions': actions, 'wake_candidates': wake_candidates, 'sequence_diagnostics': sequence_diagnostics,
                'execution_authorized': False}


class C05Runtime:
    """Unified single-process Architecture D coordinator (`execution_authorized=False`)."""

    def __init__(
        self,
        db_path: Any,
        *,
        collector_v4_path: Optional[Any] = None,
        native_client: Optional[Any] = None,
        bandwidth_ledger_path: Optional[Any] = None,
        funding_info_cache_path: Optional[Any] = None,
        market_cache_path: Optional[Any] = None,
        run_id: Optional[str] = None,
        max_portfolio_risk_usd: float = 1000.0,
        max_cluster_risk_usd: Optional[float] = 500.0,
        max_tokens_24h: int = 200_000,
        max_usd_24h: float = 5.0,
        p0_reserve_fraction: float = 0.20,
        shared_llm_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        tier3_llm_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ):
        self.store = C05StateStore(db_path)
        self.hub = SharedEvidenceHub(
            collector_v4_path=collector_v4_path, native_client=native_client,
            bandwidth_ledger_path=bandwidth_ledger_path,
            funding_info_cache_path=funding_info_cache_path,
            market_cache_path=market_cache_path,
            run_id=run_id,
        )
        self.shadow = shadow_mod.ShadowExecutionEngine(self.store)
        self.portfolio = PortfolioCoordinator(self.store, max_portfolio_risk_usd=max_portfolio_risk_usd, max_cluster_risk_usd=max_cluster_risk_usd)
        self.tier1 = Tier1Worker(self.store, self.hub, self.portfolio, self.shadow)
        self.tier2 = Tier2Sentinel(self.store, shared_llm_fn=shared_llm_fn, portfolio=self.portfolio)
        self.tier3 = Tier3ConsultationManager(
            self.store, self.hub, self.shadow,
            max_tokens_24h=max_tokens_24h, max_usd_24h=max_usd_24h,
            p0_reserve_fraction=p0_reserve_fraction, tier3_llm_fn=tier3_llm_fn,
            portfolio=self.portfolio,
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
        pre_commit_fence: Optional[Dict[str, Any]] = None,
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
            portfolio_risk_capacity=self.portfolio.risk_capacity_summary(),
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
                require_authoritative_capacity=True,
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
            pre_commit_fence=pre_commit_fence,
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

    def reconcile_funding_settlements(self, funding_events_by_symbol, *, now_ms):
        """Book admissible settlement evidence for recorded open or closed simulated exposures."""
        outcomes = []
        for position in self.store.list_positions():
            rows = funding_events_by_symbol.get(position['symbol'], ())
            qualified = shadow_mod._qualified_funding_events(rows, position['opened_ms'], now_ms)
            for boundary, event in sorted(qualified.items()):
                if position['closed_ms'] is not None and boundary >= position['closed_ms']:
                    continue
                outcomes.append(self.shadow.accrue_funding(
                    position_id=position['position_id'], settlement_ts_ms=boundary,
                    rate_pct=event['rate_pct'], mark_price=event['mark_price'],
                    cadence_hours=event.get('cadence_hours'), cadence_source=event.get('cadence_source'),
                    available_ms=event.get('available_ms', boundary),
                    source=event.get('source'),
                ))
        return outcomes

    def recover_from_offline(self, *, now_ms: int, bars_by_symbol: Dict[str, List[Dict[str, Any]]],
                             v4_integrity_ok: bool = True, btc_eth_move_bps: Optional[float] = None,
                             has_1m_disambiguation: Optional[bool] = None,
                             benchmark_coverage: Optional[Dict[str, Dict[str, Any]]] = None,
                             prior_verified_intervals: Optional[Dict[str, List[List[int]]]] = None,
                             funding_events_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]] = None) -> Dict[str, Any]:
        last_seen = self.store.get_meta('last_seen_ms', now_ms)
        rec_wm = self.store.get_meta('recovery_watermark_ms')
        eff_start = min(int(last_seen), int(rec_wm)) if rec_wm is not None else int(last_seen)
        funding_schedules = {}
        for position in self.store.list_positions(status='OPEN'):
            symbol = position['symbol']
            funding_start = max(eff_start, int(position['opened_ms']))
            retained = self.store.get_meta(f'funding_schedule:{symbol}')
            current = self.hub.latest_funding(symbol)
            eligible_schedules = [
                evidence for evidence in (retained, current)
                if isinstance(evidence, dict)
                and type(evidence.get('observation_end_ms')) is int
                and type(evidence.get('available_ms')) is int
                and 0 < evidence['observation_end_ms'] <= evidence['available_ms'] <= funding_start
            ]
            if eligible_schedules:
                funding_schedules[position['position_id']] = max(
                    eligible_schedules, key=lambda evidence: evidence['available_ms'],
                )
        return shadow_mod.recover_offline_gap(
            self.store, last_seen_ms=eff_start, now_ms=now_ms,
            bars_by_symbol=bars_by_symbol, v4_integrity_ok=v4_integrity_ok,
            btc_eth_move_bps=btc_eth_move_bps, has_1m_disambiguation=has_1m_disambiguation,
            benchmark_coverage=benchmark_coverage,
            prior_verified_intervals=prior_verified_intervals,
            funding_events_by_symbol=funding_events_by_symbol,
            funding_schedule_by_position=funding_schedules,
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
            'protection_degraded_mode': self.store.get_meta('protection_degraded_mode') or {'active': False},
        }

    # --- WP16: Opt-in progressive publication wrappers (batch ingest_handover stays default) ---

    def open_progressive_run(
        self,
        run_id: str,
        *,
        bundle_id: str,
        c04_run_id: Optional[str] = None,
        expected_candidates: Optional[int] = None,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        return self.store.open_progressive_run(
            run_id,
            bundle_id=bundle_id,
            c04_run_id=c04_run_id,
            expected_candidates=expected_candidates,
            ts_ms=ts_ms,
        )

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
        return self.store.publish_progressive_candidate(
            run_id=run_id,
            bundle_id=bundle_id,
            candidate_id=candidate_id,
            plan=plan,
            plan_revision=plan_revision,
            c04_run_id=c04_run_id,
            expected_plan_revision=expected_plan_revision,
            reserve_risk=reserve_risk,
            max_portfolio_risk_usd=max_portfolio_risk_usd,
            max_cluster_risk_usd=max_cluster_risk_usd,
            now_ms=now_ms,
            ts_ms=ts_ms,
        )

    def finalize_progressive_run(
        self,
        run_id: str,
        *,
        status: str = 'completed',
        error_summary: Optional[str] = None,
        release_reservations: bool = True,
        ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        return self.store.finalize_progressive_run(
            run_id,
            status=status,
            error_summary=error_summary,
            release_reservations=release_reservations,
            ts_ms=ts_ms,
        )


# ---------------------------------------------------------------------------
# WP15: Adaptive Execution Intelligence (wake evidence, coalescing, revalidation)
# ---------------------------------------------------------------------------

ADAPTIVE_WAKE_CATEGORIES = (
    'price',
    'flow',
    'profile',
    'positioning',
    'btc_macro_shock',
    'reassessment_deadline',
)


def _is_event_qualified(
    ev: Dict[str, Any],
    *,
    now_ms: int,
    activation_ms: Optional[int] = None,
    max_age_ms: int = 300_000,
    temporal_mode: str = 'forward_transition',
) -> Tuple[bool, Optional[str]]:
    """Validate event temporal eligibility, closure, and freshness for adaptive wakes."""
    if ev.get('qualified') is not True or ev.get('is_closed') is False:
        return False, 'unqualified_or_incomplete'
    ev_ms = ev.get('event_ms')
    avail_ms = ev.get('available_ms')
    if type(ev_ms) is not int or type(avail_ms) is not int:
        return False, 'missing_timestamp'
    if avail_ms < ev_ms:
        return False, 'availability_before_event'
    if avail_ms > now_ms:
        return False, 'clock_skew_future'
    if temporal_mode == 'forward_transition' and type(activation_ms) is int and ev_ms <= activation_ms:
        return False, 'pre_activation'
    if max_age_ms > 0 and (now_ms - ev_ms) > max_age_ms:
        return False, 'stale_event'
    return True, None


def build_adaptive_wake_package(
    plan_rec: Dict[str, Any],
    events: Iterable[Dict[str, Any]],
    *,
    now_ms: int,
    activation_ms: Optional[int] = None,
    max_age_ms: int = 300_000,
    max_items_per_category: int = 5,
    budget_summary: Optional[Dict[str, Any]] = None,
    temporal_mode: str = 'forward_transition',
) -> Dict[str, Any]:
    """Build a compact, bounded, qualified-only wake evidence package for C05 consultation.

    Never triggers a full C04 redo and enforces `execution_authorized=False`.
    """
    plan = plan_rec.get('plan') if isinstance(plan_rec.get('plan'), dict) else plan_rec
    pid = str(plan_rec.get('plan_id') or plan.get('plan_id') or '')
    sym = str(plan_rec.get('symbol') or plan.get('symbol') or '')
    rev = int(plan_rec.get('plan_revision') or plan.get('plan_revision') or 1)
    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    dropped: List[Dict[str, Any]] = []
    seen_ids = set()
    dup_count = 0

    for raw in events:
        if not isinstance(raw, dict):
            continue
        eid = raw.get('event_id')
        if eid is not None:
            if eid in seen_ids:
                dup_count += 1
                continue
            seen_ids.add(eid)
        ok, reason = _is_event_qualified(
            raw,
            now_ms=int(now_ms),
            activation_ms=activation_ms,
            max_age_ms=max_age_ms,
            temporal_mode=temporal_mode,
        )
        if not ok:
            dropped.append({'event_id': eid, 'category': raw.get('category'), 'reason': reason})
            continue
        cat = str(raw.get('category') or 'price').strip().lower()
        if cat not in ADAPTIVE_WAKE_CATEGORIES:
            cat = 'price'
        bucket = by_cat.setdefault(cat, [])
        compact = {
            'event_id': eid,
            'category': cat,
            'symbol': raw.get('symbol') or sym,
            'event_ms': int(raw['event_ms']),
            'available_ms': int(raw.get('available_ms', raw['event_ms'])),
            'metric': raw.get('metric'),
            'value': raw.get('value'),
            'delta_bps': raw.get('delta_bps'),
            'summary': str(raw.get('summary') or '')[:240],
        }
        bucket.append(compact)

    # Sort each bucket newest-first and cap size for compact consultation payloads.
    for cat in list(by_cat.keys()):
        by_cat[cat].sort(key=lambda x: x['event_ms'], reverse=True)
        by_cat[cat] = by_cat[cat][:max(1, int(max_items_per_category))]

    return {
        'schema': 'openbot-c05-adaptive-wake-package-v1',
        'plan_id': pid,
        'symbol': sym,
        'plan_revision': rev,
        'temporal_mode': temporal_mode,
        'built_ms': int(now_ms),
        'evidence_by_category': by_cat,
        'qualified_event_count': sum(len(v) for v in by_cat.values()),
        'duplicate_events_dropped': dup_count,
        'unqualified_dropped': dropped,
        'budget_snapshot': dict(budget_summary) if isinstance(budget_summary, dict) else None,
        'no_full_c04_redo': True,
        'execution_authorized': False,
    }


def authored_adaptive_wake(plan_rec, hub, *, now_ms, last_event_ms=None):
    """Evaluate a single authored market comparison using its original units."""
    plan = plan_rec['plan']
    expr = (plan.get('wake_triggers') or {}).get('trigger_expr') or {}
    if expr.get('kind') != 'cmp':
        return None
    metric = next((item for item in plan.get('metrics', ()) if item['id'] == expr['metric']), None)
    if not metric or metric['symbol'] != plan_rec['symbol']:
        return None
    capability = metric['capability']
    category = {
        'v4.flow_delta_fraction': 'flow',
        'v4.delta_displacement': 'flow',
        'v4.profile_poc': 'profile',
        'v4.profile_vah': 'profile',
        'v4.profile_val': 'profile',
        'snapshot.oi_change_pct': 'positioning',
    }.get(capability)
    if category is None:
        return None
    view = V2MetricView(hub)
    record = view.metric(metric, now_ms)
    if record is None or sem._num(record.get('value')) is None:
        return {'wake': False, 'reason': 'authored_evidence_unavailable'}
    if not compiler.OPS[expr['op']](Decimal(record['value']), Decimal(expr['value'])):
        return {'wake': False, 'reason': 'authored_evidence_unavailable'}
    lineage = record.get('source_lineage') or {}
    if category in ('flow', 'profile'):
        if (lineage.get('source') != 'collector_v4' or lineage.get('symbol') != metric['symbol']
                or not lineage.get('proof_sha256') or lineage.get('gaps_in_window')
                or record.get('quality') not in ('complete', 'observed_contiguous',
                                                 'observed_contiguous_not_reconciled', 'verified_zero_trade',
                                                 'correction')):
            return {'wake': False, 'reason': 'collector_evidence_unqualified'}
    elif (lineage.get('source') not in ('binance_open_interest_history', 'binance_open_interest_history_cache')
          or lineage.get('symbol') != metric['symbol'] or record.get('base_event_ms') is None):
        return {'wake': False, 'reason': 'positioning_evidence_unqualified'}
    observed = record['event_ms']
    episode = f"authored:{plan_rec['plan_revision']}:{metric['id']}:{observed}"
    event = {
        'event_id': episode, 'symbol': metric['symbol'], 'category': category,
        'event_ms': observed, 'available_ms': record['available_ms'], 'qualified': True,
        'metric': capability, 'value': record['value'],
    }
    decision = evaluate_adaptive_wake_triggers(
        plan_rec, [event], now_ms=now_ms, activation_ms=plan_rec.get('created_ms'),
        last_event_ms=last_event_ms, seen_event_ids=set(), max_age_ms=metric['max_age_ms'],
        authored_event_id=episode,
    )
    if decision['wake']:
        decision.update(episode_key=episode, event_ms=observed)
        decision['wake_package']['valid_until_ms'] = observed + metric['max_age_ms']
        decision['wake_package']['evidence_by_category'][category][0].update(
            condition=expr, unit=compiler.readiness_metric_unit(metric), source_lineage=lineage,
            **{field: record[field] for field in ('base_event_ms', 'window_ms_actual', 'window_ms', 'quality')
               if field in record},
        )
    return decision


def evaluate_adaptive_wake_triggers(
    plan_rec: Dict[str, Any],
    events: Iterable[Dict[str, Any]],
    *,
    now_ms: int,
    activation_ms: Optional[int] = None,
    last_event_ms: Optional[int] = None,
    seen_event_ids: Optional[set] = None,
    authored_event_id: Optional[str] = None,
    material_price_bps: float = 40.0,
    material_btc_shock_bps: float = 150.0,
    material_flow_abs: float = 1.0,
    material_profile_score: float = 1.0,
    material_positioning_abs: float = 1.0,
    max_age_ms: int = 300_000,
    coalesce_window_ms: int = 60_000,
    budget_summary: Optional[Dict[str, Any]] = None,
    p0_reserve_fraction: float = 0.20,
    temporal_mode: str = 'forward_transition',
) -> Dict[str, Any]:
    """Evaluate strategy-specific adaptive wake triggers with deduplication, coalescing, and budget awareness.

    Returns a deterministic decision dict including `wake`, `priority`, `reasons`,
    `coalesce_key`, `coalesced_count`, `wake_package`, `full_c04_redo_requested=False`,
    and `execution_authorized=False`.

    Supply the plan revision's admitted event IDs from durable caller state.
    Persist returned IDs only after the corresponding wake is durably admitted.
    """
    state = str(plan_rec.get('state') or '')
    plan = plan_rec.get('plan') if isinstance(plan_rec.get('plan'), dict) else plan_rec
    pid = str(plan_rec.get('plan_id') or plan.get('plan_id') or '')
    sym = str(plan_rec.get('symbol') or plan.get('symbol') or '')
    rev = int(plan_rec.get('plan_revision') or plan.get('plan_revision') or 1)
    if state in TERMINAL_STATES:
        return {
            'wake': False,
            'reason': 'terminal_state_suppressed',
            'plan_id': pid,
            'state': state,
            'coalesced_count': 0,
            'full_c04_redo_requested': False,
            'execution_authorized': False,
        }

    if seen_event_ids is None:
        return {
            'wake': False,
            'deferred': True,
            'reason': 'deduplication_state_missing',
            'plan_id': pid,
            'full_c04_redo_requested': False,
            'execution_authorized': False,
        }

    wakes_cfg = plan.get('wake_triggers') or {}
    eff_price_bps = float(wakes_cfg.get('material_change_bps') or material_price_bps)
    seen = set(seen_event_ids)
    material_events: List[Dict[str, Any]] = []
    reasons: List[str] = []
    dropped: List[Dict[str, Any]] = []
    deduped = 0

    for ev in events:
        if not isinstance(ev, dict):
            continue
        eid = ev.get('event_id')
        cat = str(ev.get('category') or '').strip().lower()
        if not isinstance(eid, str) or not eid.strip():
            dropped.append({'event_id': None, 'category': cat, 'reason': 'missing_event_identity'})
            continue
        if cat not in ADAPTIVE_WAKE_CATEGORIES:
            dropped.append({'event_id': eid, 'category': cat, 'reason': 'unsupported_category'})
            continue
        expected_symbol = 'BTCUSDT' if cat == 'btc_macro_shock' else sym
        if not expected_symbol or ev.get('symbol') != expected_symbol:
            dropped.append({'event_id': eid, 'category': cat, 'reason': 'symbol_mismatch'})
            continue
        if eid in seen:
            deduped += 1
            continue
        ok, bad_reason = _is_event_qualified(
            ev,
            now_ms=int(now_ms),
            activation_ms=activation_ms,
            max_age_ms=max_age_ms,
            temporal_mode=temporal_mode,
        )
        if not ok:
            dropped.append({'event_id': eid, 'category': ev.get('category'), 'reason': bad_reason})
            continue
        if type(last_event_ms) is int and int(ev['event_ms']) <= last_event_ms:
            dropped.append({'event_id': eid, 'category': ev.get('category'), 'reason': 'out_of_order_delayed'})
            continue

        triggered_tag = None
        if eid == authored_event_id and cat in ('flow', 'profile', 'positioning'):
            triggered_tag = f'authored_{cat}_condition'
        elif cat == 'btc_macro_shock':
            bps = abs(float(ev.get('delta_bps') or ev.get('value') or 0.0))
            if bps >= material_btc_shock_bps:
                triggered_tag = 'btc_macro_shock'
        elif cat == 'price':
            bps = abs(float(ev.get('delta_bps') or 0.0))
            if bps >= eff_price_bps:
                triggered_tag = 'material_price_move'
        elif cat == 'flow':
            val = abs(float(ev.get('value') or ev.get('delta') or 0.0))
            if val >= material_flow_abs:
                triggered_tag = 'material_flow_shift'
        elif cat == 'profile':
            val = abs(float(ev.get('value') or ev.get('score') or 0.0))
            if val >= material_profile_score:
                triggered_tag = 'material_profile_shift'
        elif cat == 'positioning':
            val = abs(float(ev.get('value') or ev.get('delta') or 0.0))
            if val >= material_positioning_abs:
                triggered_tag = 'material_positioning_shift'
        elif cat == 'reassessment_deadline':
            triggered_tag = 'reassessment_deadline'

        if triggered_tag:
            seen.add(eid)
            material_events.append(ev)
            if triggered_tag not in reasons:
                reasons.append(triggered_tag)

    if not material_events:
        return {
            'wake': False,
            'reason': 'no_qualified_material_trigger',
            'plan_id': pid,
            'symbol': sym,
            'plan_revision': rev,
            'deduped_count': deduped,
            'dropped_count': len(dropped),
            'dropped': dropped,
            'coalesced_count': 0,
            'full_c04_redo_requested': False,
            'execution_authorized': False,
        }

    # Priority: BTC macro shock / open-position protective -> P1/P0; routine -> P2.
    if 'btc_macro_shock' in reasons or state in OPEN_POSITION_STATES:
        priority = 'P0' if state in OPEN_POSITION_STATES else 'P1'
    else:
        priority = 'P2'

    # Budget & P0 reserve awareness.
    if isinstance(budget_summary, dict):
        remaining_frac = budget_summary.get('remaining_fraction')
        if remaining_frac is None:
            used = float(budget_summary.get('used_usd') or 0.0)
            cap = float(budget_summary.get('max_usd_24h') or 0.0)
            remaining_frac = ((cap - used) / cap) if cap > 0 else 1.0
        remaining_frac = float(remaining_frac)
        if remaining_frac <= 0.0:
            return {
                'wake': False,
                'deferred': True,
                'reason': 'budget_exhausted',
                'priority': priority,
                'plan_id': pid,
                'reasons': reasons,
                'coalesced_count': len(material_events),
                'full_c04_redo_requested': False,
                'execution_authorized': False,
            }
        if priority == 'P2' and remaining_frac <= float(p0_reserve_fraction):
            return {
                'wake': False,
                'deferred': True,
                'reason': 'reserved_for_p0',
                'priority': priority,
                'plan_id': pid,
                'reasons': reasons,
                'coalesced_count': len(material_events),
                'full_c04_redo_requested': False,
                'execution_authorized': False,
            }

    # Coalesce storm events inside the rolling window into a single episode key.
    win = max(1, int(coalesce_window_ms))
    bucket_id = int(now_ms) // win
    coalesce_key = f'{pid}:r{rev}:{"+".join(sorted(reasons))}:w{bucket_id}'
    pkg = build_adaptive_wake_package(
        plan_rec,
        material_events,
        now_ms=int(now_ms),
        activation_ms=activation_ms,
        max_age_ms=max_age_ms,
        budget_summary=budget_summary,
        temporal_mode=temporal_mode,
    )
    return {
        'wake': True,
        'deferred': False,
        'priority': priority,
        'plan_id': pid,
        'symbol': sym,
        'plan_revision': rev,
        'reasons': reasons,
        'coalesce_key': coalesce_key,
        'material_event_ids': [event['event_id'] for event in material_events],
        'coalesced_count': len(material_events),
        'deduped_count': deduped,
        'dropped_count': len(dropped),
        'wake_package': pkg,
        'full_c04_redo_requested': False,
        'execution_authorized': False,
    }


def revalidate_adaptive_candidate(
    plan: Dict[str, Any],
    *,
    now_ms: int,
    current_price: Optional[float] = None,
    reference_price: Optional[float] = None,
    max_slippage_bps: float = 50.0,
    evidence_fresh: bool = True,
    max_evidence_age_ms: int = 300_000,
    evidence_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Intake/post-refresh revalidation of evidence, slippage, and expiry without mutating stale state."""
    if plan.get('execution_authorized') is not False:
        return {
            'valid': False,
            'reason': 'execution_authorized_violation',
            'mutated': False,
            'execution_authorized': False,
        }
    clocks = plan.get('clocks') or {}
    e_exp = clocks.get('entry_expiry_ts')
    r_dl = clocks.get('reassessment_deadline_ts')
    if type(e_exp) is int and int(now_ms) >= e_exp:
        return {'valid': False, 'reason': 'plan_expired', 'mutated': False, 'execution_authorized': False}
    if plan.get('disposition') == 'monitor_only' and type(r_dl) is int and int(now_ms) >= r_dl:
        return {
            'valid': False,
            'reason': 'reassessment_deadline_expired',
            'mutated': False,
            'execution_authorized': False,
        }
    if not evidence_fresh:
        return {'valid': False, 'reason': 'stale_evidence', 'mutated': False, 'execution_authorized': False}
    if type(evidence_ms) is int and (int(now_ms) - evidence_ms) > int(max_evidence_age_ms):
        return {'valid': False, 'reason': 'evidence_age_exceeded', 'mutated': False, 'execution_authorized': False}
    slippage_bps = None
    if current_price is not None and reference_price is not None and reference_price > 0:
        slippage_bps = abs(float(current_price) - float(reference_price)) / float(reference_price) * 10_000.0
        if slippage_bps > float(max_slippage_bps):
            return {
                'valid': False,
                'reason': 'slippage_exceeded',
                'slippage_bps': round(slippage_bps, 4),
                'max_slippage_bps': float(max_slippage_bps),
                'mutated': False,
                'execution_authorized': False,
            }
    return {
        'valid': True,
        'reason': 'ok',
        'slippage_bps': round(slippage_bps, 4) if slippage_bps is not None else None,
        'mutated': False,
        'execution_authorized': False,
    }


def benchmark_batch_vs_progressive(
    store: C05StateStore,
    candidates: List[Dict[str, Any]],
    *,
    run_prefix: str = 'bench',
    compile_delay_ms: float = 5.0,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Controlled, strictly labeled SYNTHETIC timing benchmark comparing batch vs progressive publication.

    Reports separately:
    - `time_to_first_validated_plan_ms`
    - `time_to_first_actionable_plan_ms` (never mislabels `MONITOR_ONLY` as actionable!)
    - `total_wall_time_ms`
    """
    base_now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    delay_s = max(0.0, float(compile_delay_ms) / 1000.0)

    # 1. Batch baseline on isolated cloned list
    b_t0 = time.perf_counter()
    b_validated: List[Dict[str, Any]] = []
    for cand in candidates:
        if delay_s > 0:
            time.sleep(delay_s)
        b_validated.append(cand)
    b_commit = store.commit_handover_plans(
        bundle_id=f'{run_prefix}-batch',
        c04_run_id=f'{run_prefix}-c04-batch',
        state_revision=1,
        plans=b_validated,
        ts_ms=base_now,
    )
    b_end = time.perf_counter()
    b_total_ms = round((b_end - b_t0) * 1000.0, 3)
    b_first_val_ms = b_total_ms
    b_has_actionable = any(p.get('disposition') == 'prepare' for p in b_validated)
    b_first_act_ms = b_total_ms if b_has_actionable else None

    # 2. Progressive mode on identical frozen candidate list (distinct plan_ids via suffix)
    p_run_id = f'{run_prefix}-prog'
    p_t0 = time.perf_counter()
    p_first_val_ms: Optional[float] = None
    p_first_act_ms: Optional[float] = None
    p_results: List[Dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        if delay_s > 0:
            time.sleep(delay_s)
        p_plan = copy.deepcopy(cand)
        p_plan['plan_id'] = f"{cand['plan_id']}-prog"
        p_plan['exposure_lineage_id'] = p_plan['plan_id']
        res = store.publish_progressive_candidate(
            run_id=p_run_id,
            bundle_id=f'{run_prefix}-prog-bundle',
            candidate_id=f'cand-{idx}',
            plan=p_plan,
            plan_revision=1,
            ts_ms=base_now,
        )
        p_results.append(res)
        elapsed_ms = round((time.perf_counter() - p_t0) * 1000.0, 3)
        if p_first_val_ms is None and res.get('plan_available'):
            p_first_val_ms = elapsed_ms
        if p_first_act_ms is None and res.get('actionable'):
            p_first_act_ms = elapsed_ms
    store.finalize_progressive_run(p_run_id, status='completed', ts_ms=base_now)
    p_total_ms = round((time.perf_counter() - p_t0) * 1000.0, 3)

    return {
        'benchmark_kind': 'synthetic_controlled_timing',
        'candidate_count': len(candidates),
        'per_candidate_compile_delay_ms': float(compile_delay_ms),
        'batch': {
            'time_to_first_validated_plan_ms': b_first_val_ms,
            'time_to_first_actionable_plan_ms': b_first_act_ms,
            'total_wall_time_ms': b_total_ms,
            'committed_plan_count': len(b_commit.get('plan_ids') or []),
        },
        'progressive': {
            'time_to_first_validated_plan_ms': p_first_val_ms,
            'time_to_first_actionable_plan_ms': p_first_act_ms,
            'total_wall_time_ms': p_total_ms,
            'published_count': sum(1 for r in p_results if r.get('plan_available')),
            'actionable_count': sum(1 for r in p_results if r.get('actionable')),
        },
        'execution_authorized': False,
    }

