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
import json
import math
import threading
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import c05_compiler as compiler
import c05_engine as engine
import c05_schema as ws1
import c05_semantics as sem
import c05_shadow as shadow_mod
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
        run_id: Optional[str] = None,
    ):
        self.collector_v4_path = Path(collector_v4_path).resolve() if collector_v4_path else None
        self.native_client = native_client
        self.bandwidth_ledger_path = Path(bandwidth_ledger_path).resolve() if bandwidth_ledger_path else None
        self.funding_info_cache_path = Path(funding_info_cache_path).resolve() if funding_info_cache_path else (
            (self.bandwidth_ledger_path.parent / 'funding_info_cache.json') if self.bandwidth_ledger_path else None
        )
        self.market_cache_path = Path(market_cache_path).resolve() if market_cache_path else None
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
        self._load_funding_info_cache()

    @property
    def bandwidth_ledger(self) -> Optional[se.DailyBandwidthLedger]:
        return self._bw_ledger

    def _native_get(self, path: str, params: Optional[Dict[str, Any]] = None, *, tag: str = '', priority: str = 'normal') -> Any:
        """Invoke native_client.get forwarding priority when supported (RC6-V02), compatible with legacy/mock clients."""
        if self.native_client is None:
            raise RuntimeError('native_client_not_configured')
        try:
            return self.native_client.get(path, params or {}, tag=tag, priority=priority)
        except TypeError:
            return self.native_client.get(path, params or {}, tag=tag)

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

    def discover_strategy_dependencies(self, store: C05StateStore) -> Dict[str, Any]:
        """Discover exact symbol, timeframe, warmup, OI, mark/index, L2, and V4 requirements from active plans."""
        with self._lock:
            all_syms = {'BTCUSDT', 'ETHUSDT'} | set(self._extra_symbols)
        passive_1m: set = set()
        book_ticker_syms: set = set()
        bar_reqs: Dict[Tuple[str, str], int] = {}
        oi_snap_syms: set = set()
        oi_period_reqs: Dict[Tuple[str, str], int] = {}
        mark_index_syms: set = set()
        l2_syms: set = set()
        l2_marketable_syms: set = set()
        l2_depth_limits: Dict[str, int] = {}
        l2_required_notionals: Dict[str, float] = {}
        v4_reqs: Dict[str, set] = {}
        v4_win_reqs: Dict[str, set] = {}
        monitor_only_syms: set = set()

        def _bump_bar(sym: str, lane: str, need: int) -> None:
            k = (str(sym), str(lane))
            bar_reqs[k] = min(500, max(bar_reqs.get(k, 0), int(need)))

        open_pos_syms = {p['symbol'] for p in store.list_positions(status='OPEN')}
        book_ticker_syms.update(open_pos_syms)
        l2_marketable_syms.update(open_pos_syms)

        for p in store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES):
            psym = p['symbol']
            pstate = p['state']
            ptier = str(p.get('profile_tier') or 'sentinel')
            is_mon = (pstate == 'MONITOR_ONLY')
            if is_mon:
                monitor_only_syms.add(psym)
            all_syms.add(psym)
            plan = p.get('plan') or {}
            sz = plan.get('sizing_and_costs') or {}
            order_type = str(sz.get('order_type') or 'limit').lower()
            cb_counts = self._collect_consecutive_bars_counts(plan)
            # WP2 2.06/2.12: Maturity-tiered streaming — @bookTicker ONLY when in active execution / trigger proximity
            # or open position; far-from-entry / MONITOR_ONLY plans use lightweight @markPrice@1s!
            if (
                pstate in OPEN_POSITION_STATES
                or pstate in ('CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED')
                or (pstate == 'ARMED' and ptier in ('active', 'decision_critical'))
            ):
                book_ticker_syms.add(psym)
            # WP2 2.04: Demand-driven L2 — only open positions, explicit L2 metrics, or marketable active orders
            if (not is_mon) and pstate in ACTIVE_PRE_ENTRY_STATES and ptier in ('active', 'decision_critical') and order_type not in ('limit', 'stop_limit'):
                l2_marketable_syms.add(psym)
            # WP2 2.02: Subscribe @kline_1m for ALL ARMED/ENTRY_ELIGIBLE/SIM_ORDER_SUBMITTED passive limits!
            if (not is_mon) and pstate in ACTIVE_PRE_ENTRY_STATES and order_type in ('limit', 'stop_limit'):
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
                if cap in ('live.bid', 'live.ask', 'live.spread_bps'):
                    if not is_mon:
                        book_ticker_syms.add(msym)
                if cap in ('live.mark', 'live.index', 'snapshot.funding_rate', 'snapshot.funding_rate_bps', 'snapshot.funding_next_ms', 'snapshot.oi_usd'):
                    mark_index_syms.add(msym)
                if cap in ('snapshot.oi_quantity', 'snapshot.oi_usd', 'snapshot.oi_change_pct'):
                    oi_snap_syms.add(msym)
                if cap in ('snapshot.depth_impact_bps', 'l2.rt_slippage_bps'):
                    l2_syms.add(msym)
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
        mark_price_ws_syms = sorted(all_syms - book_ticker_syms)
        return {
            'all_symbols': sorted(all_syms),
            'monitor_only_symbols': sorted(monitor_only_syms),
            'book_ticker_symbols': sorted(book_ticker_syms),
            'mark_price_symbols': mark_price_ws_syms,
            'passive_bar_symbols': sorted(passive_1m),
            'bar_requirements': bar_reqs,
            'oi_snapshot_symbols': sorted(oi_snap_syms),
            'oi_period_requirements': oi_period_reqs,
            'mark_index_symbols': sorted(mark_index_syms),
            'l2_symbols': sorted(l2_syms),
            'l2_marketable_symbols': sorted(l2_marketable_syms),
            'l2_depth_limits': l2_depth_limits,
            'l2_required_notionals': l2_required_notionals,
            'v4_requirements': {s: sorted(ls) for s, ls in v4_reqs.items()},
            'v4_window_requirements': {s: sorted(ws) for s, ws in v4_win_reqs.items()},
        }

    def subscribed_symbols(self, store: C05StateStore) -> List[str]:
        return self.discover_strategy_dependencies(store)['all_symbols']

    def book_ticker_symbols(self, store: C05StateStore) -> List[str]:
        """High-frequency `@bookTicker` subset: active/near-entry plans and open positions only."""
        return self.discover_strategy_dependencies(store)['book_ticker_symbols']

    def mark_price_symbols(self, store: C05StateStore) -> List[str]:
        """Lightweight `@markPrice@1s` subset: MONITOR_ONLY, far-from-entry plans, and passive benchmarks."""
        return self.discover_strategy_dependencies(store)['mark_price_symbols']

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
                    bars = [
                        {
                            't': int(r['start_ms']), 'ct': int(r['end_ms']),
                            'interval_ms': int(r['end_ms']) - int(r['start_ms']),
                            'o': float(r['open']), 'h': float(r['high']), 'l': float(r['low']), 'c': float(r['close']),
                            'v': float(r['buy']) + float(r['sell']), 'qv': float(r['quote']),
                            'closed': True, 'quality': str(r.get('quality') or 'complete'),
                            'source': f'collector_v4_{v4_lane}',
                        }
                        for r in (res.get('rows') or ())
                        if r.get('quality') not in ('missing', 'unavailable', 'quarantined', 'incomplete', 'partial')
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
            if mark_index_only:
                if existing is not None:
                    # RC6-V06: Update ONLY mark/index fields with independent timestamps & sources.
                    # NEVER overwrite genuine BBO or fabricate synthetic bid/ask from mark!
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
                    # WP5: Advance top-level tick liveness timestamps on newer mark/index frames so
                    # @markPrice@1s-tiered symbols stay fresh without triggering redundant REST bookTicker polls,
                    # while keeping genuine BBO timestamps/values strictly untouched (RC6-V06)!
                    if obs >= int(existing.get('observation_end_ms') or 0):
                        existing['ts_ms'] = max(int(existing.get('ts_ms') or 0), obs)
                        existing['observation_end_ms'] = obs
                        existing['available_ms'] = max(int(existing.get('available_ms') or 0), avail)
                        tm_up = se.timing(existing['observation_end_ms'], existing['available_ms'], decision_ms=existing['available_ms'], now_ms=existing['available_ms'])
                        existing['delivery_latency_ms'] = tm_up['delivery_latency_ms']
                        existing['clock_inconsistent'] = tm_up['clock_inconsistent']
                    if (not existing.get('bbo_genuine')) or (avail - int(existing.get('bbo_available_ms') or existing.get('available_ms') or 0)) > 5_000:
                        existing['last'] = float(mark if mark is not None else last)
                        existing['last_source'] = src_name
                    return copy.deepcopy(existing)
                # First tick for symbol is mark/index-only: explicitly bbo_genuine=False, bid/ask=None!
                rec_m = {
                    'symbol': symbol,
                    'last': float(mark if mark is not None else last),
                    'last_source': src_name,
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

            rec = {
                'symbol': symbol,
                'last': float(last),
                'last_source': src_name,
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
        with self._lock:
            existing = self._l2_books.get(symbol)
            if existing is not None and obs < int(existing['observation_end_ms']):
                return
            self._l2_books[symbol] = {
                'book': copy.deepcopy(book),
                'observation_end_ms': obs,
                'available_ms': avail,
                'delivery_latency_ms': tmeta['delivery_latency_ms'],
                'clock_inconsistent': tmeta['clock_inconsistent'],
                'source_lineage': copy.deepcopy(source_lineage or {'source': 'native_public_orderbook', 'symbol': symbol}),
            }

    def ingest_funding_info(self, records: Iterable[Dict[str, Any]], *, fetched_ms: Optional[int] = None) -> int:
        """Store Binance `/fapi/v1/fundingInfo` adjusted funding cadences (hours)."""
        now = store_mod._now_ms() if fetched_ms is None else int(fetched_ms)
        loaded = 0
        with self._lock:
            for r in records or ():
                if not isinstance(r, dict):
                    continue
                sym = r.get('symbol')
                hrs = r.get('fundingIntervalHours')
                if sym and isinstance(hrs, (int, float)) and not isinstance(hrs, bool) and hrs > 0:
                    self._funding_info[str(sym)] = float(hrs)
                    loaded += 1
            self._funding_info_fetched_ms = now
        return loaded

    def _load_funding_info_cache(self) -> None:
        p = self.funding_info_cache_path
        if p is None:
            return
        try:
            import market_cache as _mc
            # Read with generous outer TTL to restore cache; refresh_funding_info enforces actual TTL.
            cached = _mc.read_cached_json_with_ttl(p, ttl_s=7 * 86_400)
            obj = (cached or {}).get('payload') if cached else None
            fetched = (cached or {}).get('fetched_ms') if cached else None
            if isinstance(obj, dict) and fetched:
                fi_map = obj.get('funding_info') if isinstance(obj.get('funding_info'), dict) else obj
                with self._lock:
                    for k, v in fi_map.items():
                        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                            self._funding_info[str(k)] = float(v)
                    self._funding_info_fetched_ms = int(fetched)
        except Exception:
            pass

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
            if (not force) and self._funding_info_fetched_ms is not None and (now - self._funding_info_fetched_ms) < max_age_ms:
                return False
            if (not force) and self._funding_info_next_retry_ms > 0 and now < self._funding_info_next_retry_ms:
                return False
            self._funding_info_last_attempt_ms = now
        try:
            raw = self._native_get('/fapi/v1/fundingInfo', {}, tag='c05_funding_info', priority=priority)
            if isinstance(raw, list):
                self.ingest_funding_info(raw, fetched_ms=now)
                with self._lock:
                    self._funding_info_fail_count = 0
                    self._funding_info_next_retry_ms = 0
                self._save_funding_info_cache(ttl_s=max(1, int(max_age_ms // 1000)))
                self._sync_native_bandwidth(
                    ts_ms=now, note='c05_funding_info', transport='rest',
                    dedup_key=f'funding_info:{now}:{uuid.uuid4().hex[:12]}',
                )
                return True
        except Exception:
            pass
        with self._lock:
            self._funding_info_fail_count += 1
            backoff_ms = min(600_000, 30_000 * (2 ** min(self._funding_info_fail_count - 1, 5)))
            self._funding_info_next_retry_ms = now + backoff_ms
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

    def funding_cadence(self, symbol: str, *, allow_documented_exchange_default: bool = False) -> Tuple[Optional[float], str]:
        """Resolve funding cadence aligned with C03 (S4-04): NEVER silently default omitted symbols to 8h!

        Distinguishes:
        - `verified_from_fundingInfo`: explicitly present in `/fapi/v1/fundingInfo`.
        - `inferred_from_fundingRate_history`: inferred from consecutive settled timestamps.
        - `unverified_omitted_from_fundingInfo`: `fundingInfo` fetched but symbol omitted (cadence=None unless explicit default opt-in).
        - `documented_exchange_default_unverified`: 8h ONLY when caller explicitly passes `allow_documented_exchange_default=True`.
        - `unknown_fundingInfo_not_fetched`: `fundingInfo` not yet retrieved.
        """
        with self._lock:
            if symbol in self._funding_info:
                return (self._funding_info[symbol], 'verified_from_fundingInfo')
            if symbol in self._funding_inferred:
                return (self._funding_inferred[symbol], 'inferred_from_fundingRate_history')
            if self._funding_info_fetched_ms is not None:
                if allow_documented_exchange_default:
                    return (8.0, 'documented_exchange_default_unverified')
                return (None, 'unverified_omitted_from_fundingInfo')
        return (None, 'unknown_fundingInfo_not_fetched')

    def ingest_funding_snapshot(
        self,
        symbol: str,
        *,
        last_funding_rate: float,
        mark_price: float,
        next_funding_time_ms: int,
        index_price: Optional[float] = None,
        cadence_hours: Optional[float] = None,
        cadence_source: Optional[str] = None,
        observation_ms: Optional[int] = None,
        available_ms: Optional[int] = None,
    ) -> None:
        now = store_mod._now_ms()
        obs = now if observation_ms is None else int(observation_ms)
        avail = now if available_ms is None else int(available_ms)
        if cadence_hours is not None:
            cad_val: Optional[float] = float(cadence_hours)
            cad_src = cadence_source or 'supplied'
        else:
            cad_val, cad_src = self.funding_cadence(symbol)
        with self._lock:
            existing = self._funding_state.get(symbol)
            if existing is not None and obs < int(existing['observation_end_ms']):
                return
            self._funding_state[symbol] = {
                'symbol': symbol,
                'rate_pct': float(last_funding_rate) * 100.0,
                'mark_price': float(mark_price),
                'index_price': float(index_price) if index_price is not None else None,
                'next_funding_time_ms': int(next_funding_time_ms),
                'cadence_hours': cad_val,
                'cadence_source': cad_src,
                'cadence_verified': cad_src == 'verified_from_fundingInfo',
                'observation_end_ms': obs,
                'available_ms': avail,
            }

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
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        updated, errors = [], []
        for sym in sorted({str(s) for s in symbols if s}):
            try:
                raw = self._native_get('/fapi/v1/openInterest', {'symbol': sym}, tag=f'c05_oi_{sym}', priority=priority)
                avail = store_mod._now_ms() if now_ms is None else int(now_ms)
                obs = int(raw['time']) if type(raw.get('time')) is int and raw['time'] > 0 else avail
                self.ingest_oi_snapshot(sym, open_interest_qty=float(raw['openInterest']), observation_ms=obs, available_ms=avail)
                updated.append(sym)
            except Exception as exc:
                errors.append({'symbol': sym, 'endpoint': '/fapi/v1/openInterest', 'error': str(exc)[:160]})
        delta_b = self._sync_native_bandwidth(ts_ms=now_ms, note='c05_rest_oi')
        return {'ok': bool(updated) or not symbols, 'updated': updated, 'errors': errors, 'bytes_recorded': delta_b}

    def poll_native_oi_hist(self, symbol: str, lane: str, *, limit: int = 30, now_ms: Optional[int] = None, priority: str = 'normal') -> Dict[str, Any]:
        """Selective `/futures/data/openInterestHist` acquisition ONLY for strategies declaring `math.oi_change_fraction`."""
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'count': 0}
        try:
            raw = self._native_get(
                '/futures/data/openInterestHist',
                {'symbol': str(symbol), 'period': str(lane), 'limit': min(500, max(2, int(limit)))},
                tag=f'c05_oih_{symbol}_{lane}',
                priority=priority,
            )
            avail = store_mod._now_ms() if now_ms is None else int(now_ms)
            cnt = 0
            if isinstance(raw, list):
                for row in raw:
                    if not isinstance(row, dict) or row.get('timestamp') is None or row.get('sumOpenInterest') is None:
                        continue
                    self.ingest_oi_period(
                        symbol, lane,
                        timestamp_ms=int(row['timestamp']),
                        sum_open_interest=float(row['sumOpenInterest']),
                        sum_open_interest_value=(float(row['sumOpenInterestValue']) if row.get('sumOpenInterestValue') is not None else None),
                        available_ms=avail,
                    )
                    cnt += 1
            self._sync_native_bandwidth(ts_ms=avail, note=f'c05_rest_oih_{lane}')
            return {'ok': True, 'symbol': symbol, 'lane': lane, 'count': cnt}
        except Exception as exc:
            return {'ok': False, 'symbol': symbol, 'lane': lane, 'error': str(exc)[:160]}

    def latest_funding(self, symbol: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            f = self._funding_state.get(symbol)
            return copy.deepcopy(f) if f else None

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
        """Record incremental measured bytes from native_client into DailyBandwidthLedger."""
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
                    run_id=self.run_id, dedup_key=eff_key, transport=transport,
                )
            except TypeError:
                self._bw_ledger.record_bytes('native', delta, ts_ms=ts_ms, bytes_basis='measured', note=note)
            return delta
        except Exception:
            return 0

    def record_ws_bytes(self, byte_count: int, *, ts_ms: Optional[int] = None, note: str = 'c05_ws_payload') -> None:
        """Accumulate WebSocket UTF-8 payload bytes in memory with non-blocking background flushes."""
        if type(byte_count) is not int or byte_count <= 0:
            return
        with self._lock:
            self._ws_bytes_total += byte_count
        if self._bw_ledger is not None:
            try:
                self._bw_ledger.record_bytes_buffered('native', byte_count, ts_ms=ts_ms, bytes_basis='measured', note=note, non_blocking=True)
            except Exception:
                pass

    def flush_bandwidth(self, *, ts_ms: Optional[int] = None) -> int:
        if self._bw_ledger is None:
            return 0
        try:
            return int(self._bw_ledger.flush_buffered(ts_ms=ts_ms))
        except Exception:
            return 0

    def poll_native_ticks(
        self,
        symbols: Iterable[str],
        *,
        include_funding: bool = False,
        mark_index_symbols: Optional[Iterable[str]] = None,
        now_ms: Optional[int] = None,
        priority: str = 'normal',
    ) -> Dict[str, Any]:
        """Targeted live native REST acquisition reusing C03BoundedClient + measured bandwidth accounting."""
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        syms = sorted({str(s) for s in symbols if s})
        mi_set = {str(s) for s in (mark_index_symbols or ())}
        updated: List[str] = []
        errors: List[Dict[str, str]] = []
        if include_funding:
            self.refresh_funding_info(now_ms=now_ms, priority=priority)
        for sym in syms:
            try:
                raw = self._native_get('/fapi/v1/ticker/bookTicker', {'symbol': sym}, tag=f'c05_bt_{sym}', priority=priority)
                avail = store_mod._now_ms() if now_ms is None else int(now_ms)
                bid = float(raw['bidPrice'])
                ask = float(raw['askPrice'])
                mid = (bid + ask) / 2.0
                obs = int(raw['time']) if type(raw.get('time')) is int and raw['time'] > 0 else avail
                mark = None
                idx_px = None
                if include_funding or sym in mi_set:
                    try:
                        pm = self._native_get('/fapi/v1/premiumIndex', {'symbol': sym}, tag=f'c05_pm_{sym}', priority=priority)
                        mark = float(pm.get('markPrice', mid))
                        if pm.get('indexPrice') is not None:
                            idx_px = float(pm['indexPrice'])
                        pm_obs = int(pm['time']) if type(pm.get('time')) is int and pm['time'] > 0 else avail
                        if pm.get('lastFundingRate') is not None and pm.get('nextFundingTime'):
                            cad_h, cad_src = self.funding_cadence(sym)
                            self.ingest_funding_snapshot(
                                sym,
                                last_funding_rate=float(pm['lastFundingRate']),
                                mark_price=mark,
                                index_price=idx_px,
                                next_funding_time_ms=int(pm['nextFundingTime']),
                                cadence_hours=cad_h,
                                cadence_source=cad_src,
                                observation_ms=pm_obs,
                                available_ms=avail,
                            )
                    except Exception as exc:
                        errors.append({'symbol': sym, 'endpoint': '/fapi/v1/premiumIndex', 'error': str(exc)[:160]})
                self.ingest_tick(
                    sym, last=mid, bid=bid, ask=ask, mark=mark, index=idx_px,
                    observation_ms=obs, available_ms=avail,
                    source_lineage={'source': 'binance_fapi_rest', 'path': '/fapi/v1/ticker/bookTicker', 'symbol': sym},
                )
                updated.append(sym)
            except Exception as exc:
                errors.append({'symbol': sym, 'endpoint': '/fapi/v1/ticker/bookTicker', 'error': str(exc)[:160]})
        delta_b = self._sync_native_bandwidth(ts_ms=now_ms, note='c05_rest_tick_poll')
        return {'ok': bool(updated) or not syms, 'updated': updated, 'errors': errors, 'bytes_recorded': delta_b}

    def poll_native_premium_index(
        self,
        symbols: Iterable[str],
        *,
        include_funding: bool = False,
        now_ms: Optional[int] = None,
        priority: str = 'normal',
    ) -> Dict[str, Any]:
        """Independent `/fapi/v1/premiumIndex` acquisition that NEVER triggers redundant `bookTicker` calls (WP2 2.01)."""
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        syms = sorted({str(s) for s in symbols if s})
        updated: List[str] = []
        errors: List[Dict[str, str]] = []
        if include_funding:
            self.refresh_funding_info(now_ms=now_ms, priority=priority)
        for sym in syms:
            try:
                pm = self._native_get('/fapi/v1/premiumIndex', {'symbol': sym}, tag=f'c05_pm_only_{sym}', priority=priority)
                if not isinstance(pm, dict):
                    raise ValueError('invalid_premium_index_payload')
                avail = store_mod._now_ms() if now_ms is None else int(now_ms)
                mark = float(pm['markPrice']) if pm.get('markPrice') is not None else None
                idx_px = float(pm['indexPrice']) if pm.get('indexPrice') is not None else None
                pm_obs = int(pm['time']) if type(pm.get('time')) is int and pm['time'] > 0 else avail
                if pm.get('lastFundingRate') is not None and pm.get('nextFundingTime'):
                    cad_h, cad_src = self.funding_cadence(sym)
                    self.ingest_funding_snapshot(
                        sym,
                        last_funding_rate=float(pm['lastFundingRate']),
                        mark_price=float(mark if mark is not None else 0.0),
                        index_price=idx_px,
                        next_funding_time_ms=int(pm['nextFundingTime']),
                        cadence_hours=cad_h,
                        cadence_source=cad_src,
                        observation_ms=pm_obs,
                        available_ms=avail,
                    )
                if mark is not None or idx_px is not None:
                    self.ingest_tick(
                        sym,
                        last=float(mark if mark is not None else idx_px),
                        mark=mark,
                        index=idx_px,
                        observation_ms=pm_obs,
                        available_ms=avail,
                        source_lineage={'source': 'binance_fapi_rest', 'path': '/fapi/v1/premiumIndex', 'symbol': sym},
                        mark_index_only=True,
                    )
                    updated.append(sym)
            except Exception as exc:
                errors.append({'symbol': sym, 'endpoint': '/fapi/v1/premiumIndex', 'error': str(exc)[:160]})
        delta_b = self._sync_native_bandwidth(ts_ms=now_ms, note='c05_rest_premium_index')
        return {'ok': bool(updated) or not syms, 'updated': updated, 'errors': errors, 'bytes_recorded': delta_b}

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
                source_lineage={'source': 'binance_fapi_rest', 'path': '/fapi/v1/depth', 'limit': int(limit), 'symbol': symbol},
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

    def evidence_freshness(self, symbol: str, *, now_ms: Optional[int] = None, decision_ms: Optional[int] = None) -> Dict[str, Any]:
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
        out: Dict[str, Any] = {'symbol': symbol, 'now_ms': now, 'decision_ms': dec}
        if tk:
            t_bbo = (
                {
                    **se.timing(tk['bbo_observation_ms'], tk['bbo_available_ms'], decision_ms=dec, now_ms=now),
                    'genuine': True,
                    'source': tk.get('bbo_source'),
                }
                if tk.get('bbo_genuine') is True and tk.get('bbo_observation_ms') is not None and tk.get('bbo_available_ms') is not None
                else {'genuine': False, 'source': None}
            )
            t_mark = (
                {
                    **se.timing(tk['mark_observation_ms'], tk['mark_available_ms'], decision_ms=dec, now_ms=now),
                    'genuine': bool(tk.get('mark_genuine', True)),
                    'source': tk.get('mark_source'),
                }
                if tk.get('mark') is not None and tk.get('mark_observation_ms') is not None and tk.get('mark_available_ms') is not None
                else None
            )
            t_idx = (
                {
                    **se.timing(tk['index_observation_ms'], tk['index_available_ms'], decision_ms=dec, now_ms=now),
                    'source': tk.get('index_source'),
                }
                if tk.get('index') is not None and tk.get('index_observation_ms') is not None and tk.get('index_available_ms') is not None
                else None
            )
            out['tick'] = {
                **se.timing(tk['observation_end_ms'], tk['available_ms'], decision_ms=dec, now_ms=now),
                'source_lineage': tk.get('source_lineage'),
                'bbo': t_bbo,
                'mark': t_mark,
                'index': t_idx,
            }
        else:
            out['tick'] = None
        if l2:
            out['l2'] = {
                **se.timing(l2['observation_end_ms'], l2['available_ms'], decision_ms=dec, now_ms=now),
                'source_lineage': l2.get('source_lineage'),
            }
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

    def evaluate_freshness_eligibility(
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
    ) -> Dict[str, Any]:
        """Evaluate freshness eligibility with exact per-component provenance diagnostics (WP1/WP6)."""
        fresh = self.evidence_freshness(symbol, now_ms=now_ms, decision_ms=decision_ms)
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
                    'delivery_latency_ms': tk.get('delivery_latency_ms'),
                    'required_max_age_ms': max_tick_age_ms,
                    'recoverable': True,
                })
            elif tk.get('eligible_at_decision') is not True:
                failures.append({
                    'component': 'tick',
                    'reason': 'received_after_decision' if tk.get('received_after_decision') else 'ineligible_at_decision',
                    'source': tk_src,
                    'observation_end_ms': tk.get('observation_end_ms'),
                    'available_ms': tk.get('available_ms'),
                    'decision_ms': tk.get('decision_ms'),
                    'market_age_ms': tk.get('market_age_ms'),
                    'delivery_latency_ms': tk.get('delivery_latency_ms'),
                    'required_max_age_ms': max_tick_age_ms,
                    'recoverable': True,
                })
            elif max_tick_age_ms is not None and tk.get('market_age_ms') is not None and int(tk['market_age_ms']) > int(max_tick_age_ms):
                failures.append({
                    'component': 'tick',
                    'reason': 'stale_market_age',
                    'source': tk_src,
                    'observation_end_ms': tk.get('observation_end_ms'),
                    'available_ms': tk.get('available_ms'),
                    'decision_ms': tk.get('decision_ms'),
                    'market_age_ms': tk.get('market_age_ms'),
                    'delivery_latency_ms': tk.get('delivery_latency_ms'),
                    'required_max_age_ms': max_tick_age_ms,
                    'recoverable': True,
                })
            if require_bbo:
                bbo = tk.get('bbo') or {}
                eff_bbo_max_age = max_bbo_age_ms if max_bbo_age_ms is not None else max_tick_age_ms
                bbo_age = bbo.get('market_age_ms')
                bbo_stale = (
                    eff_bbo_max_age is not None
                    and bbo_age is not None
                    and int(bbo_age) > int(eff_bbo_max_age)
                )
                if not bbo.get('genuine'):
                    bbo_fail_reason = 'missing_or_non_genuine'
                elif bbo.get('clock_inconsistent'):
                    bbo_fail_reason = 'received_after_decision' if bbo.get('received_after_decision') else 'clock_inconsistent'
                elif bbo.get('eligible_at_decision') is not True:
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
            'summary': summary or 'ok',
            'recoverable': all(f.get('recoverable', True) for f in failures) if failures else True,
            'freshness': fresh,
        }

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
                        return {'value': str(bar[bmap[name]]), 'event_ms': obs, 'available_ms': avail, 'delivery_latency_ms': tm['delivery_latency_ms']}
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
                                'available_ms': avail,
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
            if r.get('status') == 'bar_approximated':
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
            if (t - int(cur_r['observation_end_ms'])) > max_age or int(prev_r['observation_end_ms']) >= int(cur_r['observation_end_ms']):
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
            params = m.get('params') or {}
            hist = [
                b for b in self.hub.bar_history(sym, lane, closed_only=True)
                if not b.get('clock_inconsistent') and int(b['available_ms']) <= t and int(b['observation_end_ms']) <= t
            ]
            if len(hist) < 2 or (t - int(hist[-1]['observation_end_ms'])) > max_age:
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
        else:
            if is_open:
                delay_ms = min(3_600_000, max(900_000, cooldown if cooldown > 0 else 900_000))
            elif is_mon:
                delay_ms = min(7_200_000, max(1_800_000, cooldown if cooldown > 0 else 1_800_000))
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
        request_id: Optional[str] = None,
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
            self.store.record_event_idempotent(
                f't3conf:{plan_id}:{prec["plan_revision"]}:{now}', 'QUALITATIVE_CONFIRMED',
                plan_id=plan_id, payload={'verdict': response.get('verdict'), 'reason': response.get('reason')}, ts_ms=now,
            )
            return {'applied': True, 'action': 'confirm_qualitative', 'verdict': response.get('verdict'), 'execution_authorized': False}
        if action == 'revise_plan':
            updates = response.get('updates') or {}
            # WP1 1.01/1.02: Use the EXACT same schema-aware deep-merge helper for validation
            # and persistence so the validated strategy is guaranteed identical to what is saved.
            merged_plan = store_mod.merge_plan_updates(
                prec['plan'],
                updates,
                drop_none_keys=False,
                bump_dependency_revision=('market_dependency_profile' in updates and isinstance(updates.get('market_dependency_profile'), dict)),
            )
            has_open = self.store.get_open_position(plan_id) is not None
            val_res = compiler.validate_plan_v2(
                merged_plan, bundle_id=prec['bundle_id'], decision_ms=now, now_ms=now,
                has_open_position=has_open, direction=prec.get('direction'),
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
            # Deterministic runtime independently evaluates risk-reduction; LLM is_protective cannot bypass!
            updated = self.store.revise_plan_in_place(
                plan_id, expected_revision=snapshot['plan_revision'],
                updates=updates,
                reason=response.get('reason') or 'tier3_revision',
                is_protective=False,
                max_cluster_risk_usd=(self.portfolio.max_cluster_risk_usd if self.portfolio is not None else None),
                ts_ms=now,
            )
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
            merged_plan = store_mod.merge_plan_updates(prec['plan'], updates, drop_none_keys=True)
            merged_plan['disposition'] = 'prepare'
            merged_plan['execution_authorized'] = False
            eff_dir = response.get('direction') or merged_plan.get('direction') or prec.get('direction')
            val_res = compiler.validate_plan_v2(
                merged_plan, bundle_id=prec['bundle_id'], decision_ms=now, now_ms=now,
                has_open_position=False, direction=eff_dir,
            )
            if not val_res['valid']:
                return {
                    'applied': False,
                    'validation': {'status': 'invalid_promotion_contract', 'errors': val_res['errors']},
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
            # Advisory portfolio + cluster headroom check (reservation occurs atomically at ENTRY_ELIGIBLE).
            req_risk = float((merged_plan.get('sizing_and_costs') or {}).get('max_dollar_risk_usd') or 0.0)
            child_cluster = (merged_plan.get('cluster_ids') or [None])[0] if isinstance(merged_plan.get('cluster_ids'), list) else merged_plan.get('cluster_id')
            if self.portfolio is not None:
                cap_sum = self.portfolio.risk_capacity_summary()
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
            # RC5-F11: Single atomic transaction covers parent supersession, child creation,
            # promotion event, AND compact decision evidence (zero orphaned events on rollback!).
            promo_key = f"{merged_plan.get('opportunity_id', prec['symbol'])}:promo:{snapshot['plan_revision']}"
            new_pid = compiler._plan_key(prec['bundle_id'], promo_key, merged_plan.get('scenario_id'))
            reason = response.get('reason') or 'tier3_promote_monitor_only'
            ev_id = f'promo:{plan_id}:{new_pid}'
            with self.store._tx() as conn:
                cur_row = conn.execute('SELECT * FROM plans WHERE plan_id=?', (plan_id,)).fetchone()
                if cur_row is None or cur_row['state'] != 'MONITOR_ONLY' or int(cur_row['plan_revision']) != int(snapshot['plan_revision']):
                    return {
                        'applied': False,
                        'validation': {'status': 'hard_incompatible', 'hard_reasons': ['monitor_only_state_or_revision_changed'], 'relevance_reasons': []},
                        'execution_authorized': False,
                    }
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
                    (ev_id, new_pid, now, json.dumps({'parent_plan_id': plan_id, 'risk_usd': req_risk, 'reason': reason}, separators=(',', ':'))),
                )
                import c05_decision_evidence as _de
                ev_rec = _de.build_decision_evidence(
                    'monitor_only_promoted', plan_id=new_pid, symbol=prec['symbol'],
                    plan_revision=1, state_from='MONITOR_ONLY', state_to='ARMED',
                    reason=reason, price=current_price,
                    evaluation_ms=now, transition_ms=now,
                    metrics={'risk_usd': req_risk, 'parent_plan_id': plan_id},
                )
                self.store._insert_decision_evidence(conn, ev_rec, evidence_id=f'de-{ev_id}', ts_ms=now)
            return {'applied': True, 'action': 'promote_monitor_only', 'state': 'ARMED',
                    'plan_id': new_pid, 'parent_plan_id': plan_id, 'plan_revision': 1, 'execution_authorized': False}
        if action == 'suspend':
            updated = self.store.transition_plan(plan_id, 'SUSPENDED', expected_revision=snapshot['plan_revision'], reason=response.get('reason') or 'tier3_suspend', ts_ms=now)
            return {'applied': True, 'action': 'suspend', 'state': updated['state'], 'execution_authorized': False}
        if action == 'resume':
            target_st = 'SIM_POSITION_OPEN' if self.store.get_open_position(plan_id) else 'ARMED'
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
            raw_child = response.get('new_plan')
            if not isinstance(raw_child, dict):
                return {'applied': False, 'validation': {'status': 'invalid_fork_contract', 'errors': [{'path': 'new_plan', 'message': 'must be dict'}]}, 'execution_authorized': False}
            child_bundle = raw_child.get('bundle_id') or prec['bundle_id']
            if raw_child.get('symbol') != prec['symbol']:
                return {'applied': False, 'validation': {'status': 'invalid_fork_contract', 'errors': [{'path': 'symbol', 'message': f"fork symbol must match parent {prec['symbol']!r}"}]}, 'execution_authorized': False}
            has_open = self.store.get_open_position(plan_id) is not None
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

        # WP1: Pre-dispatch evidence freshness eligibility gate BEFORE reserving consultation budget!
        eval_now_arg = None if live_clock else now
        fresh_eval = self.hub.evaluate_freshness_eligibility(
            sym, now_ms=eval_now_arg, decision_ms=eval_now_arg, max_tick_age_ms=max_tick_age_ms,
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

        resv = self.store.reserve_consultation_budget(
            priority=prio, plan_id=plan_id, est_tokens=est_tokens, est_usd=est_usd,
            max_tokens_24h=self.max_tokens_24h, max_usd_24h=self.max_usd_24h,
            p0_reserve_fraction=self.p0_reserve_fraction, stage='tier3', purpose=reason, ts_ms=now,
        )
        if not resv['approved']:
            fb = self._execute_fallback(prec, price=price, reason=resv['reason'], now_ms=now)
            return {'ready': False, 'status': 'budget_fallback', 'budget': resv, 'fallback': fb, 'execution_authorized': False}
        fresh = fresh_eval['freshness']
        snap = self.snapshot_6_fields(prec, price=price, data_freshness_ok=True, now_ms=now)
        # WP5 5.08: Compact yet decision-complete consultation packet (thesis, metrics, benchmarks, authority)
        plan_obj = prec['plan'] or {}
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
        packet = {
            'plan_id': plan_id, 'plan_revision': prec['plan_revision'], 'state': prec['state'],
            'original_thesis': plan_obj.get('hypothesis') or plan_obj.get('thesis'),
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
        prompt_tok = response.get('prompt_tokens') if isinstance(response, dict) else None
        comp_tok = response.get('completion_tokens') if isinstance(response, dict) else None
        usage_basis = 'measured_host' if (act_tok is not None or act_usd is not None) else 'estimated_unmeasured_host'
        if budget_id:
            self.store.reconcile_consultation_budget(
                budget_id, actual_tokens=act_tok, actual_usd=act_usd, billed=True, usage_basis=usage_basis,
            )
        if self.hub.bandwidth_ledger is not None:
            try:
                out_b = len(json.dumps(response, ensure_ascii=False).encode('utf-8')) if isinstance(response, dict) else None
                self.hub.bandwidth_ledger.record_llm_call(
                    'c05_tier3', reason, model=(model or (response.get('model') if isinstance(response, dict) else None)),
                    prompt_tokens=prompt_tok, completion_tokens=comp_tok,
                    latency_ms=latency_ms, estimated_usd=act_usd, run_id=plan_id, output_bytes=out_b, ts_ms=now,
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
        tk_after = self.hub.latest_tick(prec['symbol'])
        px_after = tk_after['last'] if tk_after else price_at_dispatch
        fresh_eval = self.hub.evaluate_freshness_eligibility(
            prec['symbol'], now_ms=(None if live_clock else now), decision_ms=(None if live_clock else now),
        )
        if live_clock and fresh_eval.get('decision_ms') is not None:
            now = int(fresh_eval['decision_ms'])
        tk_ok = bool(fresh_eval['ok'])
        now_after = int(response.get('responded_ms', now)) if isinstance(response, dict) else now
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
        # Track active MONITOR_ONLY trigger_expr & deadline episodes so unchanged ticks do not spam MONITOR_ONLY_WAKE
        self._monitor_trigger_active: Dict[str, bool] = {}
        self._monitor_deadline_active: Dict[str, str] = {}

    def _get_exit_l2(self, symbol: str, now_ms: int) -> Optional[Dict[str, Any]]:
        """Return fresh L2 (<= 15s) for an actual exit, fetching once on demand at critical priority if absent (WP5)."""
        book = self.hub.latest_l2(symbol, now_ms=now_ms, max_age_ms=15_000)
        if book is None and self.hub.native_client is not None:
            self.hub.fetch_native_l2(symbol, limit=50, now_ms=now_ms, priority='critical')
            book = self.hub.latest_l2(symbol, now_ms=now_ms, max_age_ms=15_000)
        return book

    def _is_reassessment_due(
        self,
        prec: Dict[str, Any],
        *,
        clocks: Dict[str, Any],
        now_ms: int,
        price: Optional[float],
    ) -> Tuple[bool, Optional[str]]:
        """Check whether a plan's reassessment deadline is genuinely due (honoring WP4 continue schedules)."""
        dl = clocks.get('reassessment_deadline_ts')
        if not dl or now_ms < int(dl):
            return False, None
        pid = prec['plan_id']
        sched = self.store.get_reassessment_schedule(pid)
        if not sched or sched.get('acknowledged_deadline_ts') != dl:
            return True, f'reassess_deadline:{int(dl)}'
        # Check whether material new evidence overrides the acknowledged continue schedule
        dep = prec.get('dependency') or {}
        is_idio = (dep.get('btc_sensitivity') == 'low_idiosyncratic' and dep.get('eth_sensitivity') == 'low_idiosyncratic')
        cur_reg = self.store.current_regime_revision()
        if sched.get('regime_rev_at_ack') is not None and cur_reg != int(sched['regime_rev_at_ack']) and not is_idio:
            return True, f'reassess_material_regime:{cur_reg}'
        wakes = (prec.get('plan') or {}).get('wake_triggers') or {}
        min_move_bps = float(wakes.get('material_change_bps') or (50.0 if prec['state'] in OPEN_POSITION_STATES else 75.0))
        px_ack = sched.get('price_at_ack')
        if min_move_bps > 0 and px_ack and price and float(px_ack) > 0:
            move_bps = abs(price - float(px_ack)) / float(px_ack) * 10_000.0
            if move_bps >= min_move_bps:
                return True, f'reassess_material_move:{int(sched.get("acknowledged_at_ms") or dl)}'
        if sched.get('material_change_only'):
            return False, None
        next_ts = sched.get('next_reassessment_ts')
        if next_ts is not None and now_ms < int(next_ts):
            return False, None
        eff_key_ts = int(next_ts) if next_ts is not None else int(dl)
        return True, f'reassess_deadline:{eff_key_ts}'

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
            # Cadence-matched funding settlement accrual while position is OPEN
            fund = self.hub.latest_funding(prec['symbol'])
            if fund is not None and fund.get('next_funding_time_ms') and now >= int(fund['next_funding_time_ms']):
                if pos.get('last_funding_ms') is None or int(fund['next_funding_time_ms']) > int(pos['last_funding_ms']):
                    fres = self.shadow.accrue_funding(
                        position_id=pos['position_id'],
                        settlement_ts_ms=int(fund['next_funding_time_ms']),
                        rate_pct=float(fund['rate_pct']),
                        mark_price=float(fund['mark_price']),
                        cadence_hours=fund.get('cadence_hours'),
                        cadence_source=fund.get('cadence_source'),
                    )
                    if fres.get('status') == 'accrued':
                        actions.append({'plan_id': pid, 'action': 'funding_accrued', 'result': fres})
            # Deterministic protective stop check (uses fresh L2 <= 15s else explicit synthetic_fallback)
            if stop_lv is not None:
                hit_stop = (price <= float(stop_lv)) if pos['direction'] == 'long' else (price >= float(stop_lv))
                if hit_stop:
                    fill = shadow_mod.compute_market_fill_price(
                        direction=pos['direction'], is_entry=False, reference_price=price,
                        notional_usd=pos['qty_remaining'] * price,
                        l2_book=self._get_exit_l2(prec['symbol'], now),
                        symbol=prec['symbol'],
                    )
                    res = self.shadow.exit_position(
                        position_id=pos['position_id'], event_id=f't1stop:{pos["position_id"]}:{now}',
                        exit_price=fill['fill_price'], fraction=1.0, reason='tier1_protective_stop',
                        slippage_model=fill['slippage_model'], slippage_bps=fill['slippage_bps'], ts_ms=now,
                    )
                    actions.append({'plan_id': pid, 'action': 'stop_exit', 'result': res})
                    continue
            # Executable management rules (Kleene 3-valued AST `when` expressions!)
            metrics_map = {m['id']: m for m in (plan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
            ep_open = plan.get('entry_policy') or {}
            sz_open = plan.get('sizing_and_costs') or {}
            ro_open = sem.remaining_opportunity(
                plan, direction=pos['direction'], current_price=price, open_position=pos,
            )
            rem_r_open = ro_open.get('r')
            dist_bps_open = distance_to_entry_bps(plan, price)
            view = V2MetricView(self.hub, plan_metrics={'remaining_r_ratio': rem_r_open, 'distance_to_entry_bps': dist_bps_open})
            for mr in plan.get('management_rules') or ():
                if mr.get('when') is None:
                    continue
                if engine.eval_expr(mr['when'], metrics_map, view, now) is True:
                    act = mr['action']
                    if act in ('PARTIAL_EXIT', 'REDUCE', 'EXIT', 'TIME_STOP'):
                        frac = 1.0 if act in ('EXIT', 'TIME_STOP') else float(mr.get('fraction', 0.5))
                        fill = shadow_mod.compute_market_fill_price(
                            direction=pos['direction'], is_entry=False, reference_price=price,
                            notional_usd=pos['qty_remaining'] * frac * price,
                            l2_book=self._get_exit_l2(prec['symbol'], now),
                            symbol=prec['symbol'],
                        )
                        res = self.shadow.exit_position(
                            position_id=pos['position_id'], event_id=f't1mgmt:{pos["position_id"]}:{mr["id"]}',
                            exit_price=fill['fill_price'], fraction=frac, reason=f'mgmt:{mr["id"]}',
                            slippage_model=fill['slippage_model'], slippage_bps=fill['slippage_bps'], ts_ms=now,
                        )
                        actions.append({'plan_id': pid, 'action': act, 'rule_id': mr['id'], 'result': res})
                        if res['status'] == 'closed':
                            pos = None
                            break
                        prec = self.store.get_plan(pid) or prec
                        pos = self.store.get_open_position(pid) or pos
                    elif act == 'MOVE_PROTECTION':
                        target_stop = mr.get('new_stop_level')
                        sp = mr.get('stop_policy')
                        if target_stop is None and sp is None and isinstance(mr.get('target'), str) and mr['target'] in compiler.STOP_POLICY_MODES:
                            sp = {'mode': mr['target'], 'offset_bps': float(mr.get('offset_bps') or 0.0)}
                        if target_stop is None and isinstance(sp, dict):
                            mode = sp.get('mode')
                            off_bps = float(sp.get('offset_bps') or 0.0)
                            if mode == 'breakeven':
                                base_px = float(pos['entry_avg_price'])
                            elif mode == 'breakeven_plus_fees':
                                # P3: Use actual entry fee basis (maker for passive_limit, taker for market/stop) + taker exit fee!
                                try:
                                    pos_assump = json.loads(pos.get('assumptions_json') or '{}')
                                except Exception:
                                    pos_assump = {}
                                entry_fee_bps = (
                                    float(pos_assump['applied_fee_bps'])
                                    if pos_assump.get('applied_fee_bps') is not None
                                    else (
                                        float(sz_open.get('assumed_maker_bps', 2.0))
                                        if pos_assump.get('slippage_model') == 'passive_limit'
                                        else float(sz_open.get('assumed_taker_bps', 5.0))
                                    )
                                )
                                exit_fee_bps = float(sz_open.get('assumed_taker_bps', 5.0))
                                fee_pad_bps = entry_fee_bps + exit_fee_bps + off_bps
                                base_px = float(pos['entry_avg_price']) * (1.0 + fee_pad_bps / 10_000.0 if pos['direction'] == 'long' else 1.0 - fee_pad_bps / 10_000.0)
                                off_bps = 0.0
                            elif mode == 'entry_mid':
                                base_px = (float(ep_open.get('region_low', pos['entry_avg_price'])) + float(ep_open.get('region_high', pos['entry_avg_price']))) / 2.0
                            else:
                                base_px = None
                            if base_px is not None:
                                target_stop = round(base_px * (1.0 + off_bps / 10_000.0 if pos['direction'] == 'long' else 1.0 - off_bps / 10_000.0), 8)
                        if target_stop is not None:
                            ev_key = f't1move:{pos["position_id"]}:{mr["id"]}'
                            if self.store.record_event_idempotent(ev_key, 'MOVE_PROTECTION', plan_id=pid, position_id=pos['position_id'], payload={'new_stop': float(target_stop)}, ts_ms=now):
                                prec = self.store.revise_plan_in_place(
                                    pid, expected_revision=prec['plan_revision'],
                                    updates={'stops_and_targets': {**sat, 'stop_level': float(target_stop)}},
                                    reason=f'mgmt:{mr["id"]}', is_protective=True, ts_ms=now,
                                )
                                sat = (prec['plan'].get('stops_and_targets') or {})
                                actions.append({'plan_id': pid, 'action': 'MOVE_PROTECTION', 'new_stop_level': float(target_stop)})
                    elif act == 'REASSESS':
                        wake_candidates.append({'plan_id': pid, 'reason': f'mgmt_reassess:{mr["id"]}', 'episode_key': f'mgmt:{mr["id"]}'})
            if pos is None:
                continue
            # Final destination target check if open position reached final target_levels[-1]
            t_levels = sat.get('target_levels') or []
            if t_levels:
                final_tgt = float(t_levels[-1])
                hit_tgt = (price >= final_tgt) if pos['direction'] == 'long' else (price <= final_tgt)
                if hit_tgt:
                    fill = shadow_mod.compute_market_fill_price(
                        direction=pos['direction'], is_entry=False, reference_price=price,
                        notional_usd=pos['qty_remaining'] * price,
                        l2_book=self._get_exit_l2(prec['symbol'], now),
                        symbol=prec['symbol'],
                    )
                    res = self.shadow.exit_position(
                        position_id=pos['position_id'], event_id=f't1tgt:{pos["position_id"]}:{now}',
                        exit_price=fill['fill_price'], fraction=1.0, reason='tier1_final_target',
                        slippage_model=fill['slippage_model'], slippage_bps=fill['slippage_bps'], ts_ms=now,
                    )
                    actions.append({'plan_id': pid, 'action': 'target_exit', 'result': res})
                    continue
            # Independent position_management_horizon_ts / reassessment_deadline_ts checks
            # NOTE: entry_expiry_ts NEVER closes an active open position!
            if clocks.get('position_management_horizon_ts') and now >= clocks['position_management_horizon_ts']:
                wake_candidates.append({
                    'plan_id': pid, 'reason': 'position_management_horizon_reached',
                    'episode_key': f"horizon_deadline:{int(clocks['position_management_horizon_ts'])}",
                })
            else:
                due, due_ep = self._is_reassessment_due(prec, clocks=clocks, now_ms=now, price=price)
                if due and due_ep:
                    wake_candidates.append({'plan_id': pid, 'reason': 'reassessment_deadline_reached', 'episode_key': due_ep})

        # 1b. Evaluate MONITOR_ONLY plans for invalidation, reassessment deadlines & promotion wakes (RC5 D-05/§18)
        # Never auto-promote directly on a single condition: emit a wake_candidate for LLM reassessment
        # (promotion requires `promote_monitor_only` with valid compiled economics & portfolio headroom).
        for mrec in self.store.list_plans(states=('MONITOR_ONLY',)):
            mpid = mrec['plan_id']
            mplan = mrec['plan']
            mclocks = mplan.get('clocks') or {}
            mtk = self.hub.latest_tick(mrec['symbol'])
            mmetrics = {m['id']: m for m in (mplan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
            mview = V2MetricView(self.hub)
            # Invalidation check (non-resurrectable!)
            # Respect closed-bar invalidation_expr semantics: when invalidation_expr is authored using
            # closed bar/math/V4 metrics (no live.*), NEVER let an intrabar spot wick bypass it!
            minv_expr = mplan.get('invalidation_expr')
            minv_ast = engine.eval_expr(minv_expr, mmetrics, mview, now) if minv_expr else None
            minv_uses_closed_only = bool(
                minv_expr is not None
                and compiler._expr_uses_capability_prefix(minv_expr, mmetrics, ('bar.', 'math.', 'v4.'))
                and not compiler._expr_uses_capability_prefix(minv_expr, mmetrics, ('live.',))
            )
            minv_lv = (mplan.get('stops_and_targets') or {}).get('invalidation_level')
            minv_hard_wick = (mplan.get('stops_and_targets') or {}).get('hard_wick_invalidation_level')
            eff_minv_px_lv = minv_hard_wick if minv_uses_closed_only else minv_lv
            minv_px = (
                mtk is not None and eff_minv_px_lv is not None and mrec.get('direction') in ('long', 'short')
                and ((mtk['last'] <= float(eff_minv_px_lv)) if mrec['direction'] == 'long' else (mtk['last'] >= float(eff_minv_px_lv)))
            )
            if minv_ast is True or minv_px:
                self.store.transition_plan(mpid, 'INVALIDATED', expected_revision=mrec['plan_revision'], reason='monitor_only_invalidation_triggered', ts_ms=now)
                actions.append({'plan_id': mpid, 'action': 'INVALIDATED', 'from_state': 'MONITOR_ONLY'})
                continue
            mwakes = mplan.get('wake_triggers') or {}
            # WP5 5.10: Gate MONITOR_ONLY promotion wakes against authored confirmation_expr when present
            # so noisy price touches without required structural/OI/L2 preconditions do not spam Tier 3!
            mconf_expr = mplan.get('confirmation_expr')
            mconf_val = engine.eval_expr(mconf_expr, mmetrics, mview, now) if mconf_expr else True
            mconf_gate_ok = (mconf_val is True) if mwakes.get('require_confirmation_true') else (mconf_val is not False)
            trig_fired = bool(mwakes.get('trigger_expr') is not None and engine.eval_expr(mwakes['trigger_expr'], mmetrics, mview, now) is True and mconf_gate_ok)
            was_trig_active = bool(self._monitor_trigger_active.get(mpid))
            self._monitor_trigger_active[mpid] = trig_fired
            if trig_fired:
                wake_candidates.append({
                    'plan_id': mpid, 'reason': 'monitor_only_promotion_review',
                    'episode_key': 'monitor_only_trigger', 'from_state': 'MONITOR_ONLY',
                })
                actions.append({
                    'plan_id': mpid, 'action': 'MONITOR_ONLY_WAKE', 'reason': 'trigger_expr_true',
                    'episode_duplicate': was_trig_active,
                })
            else:
                m_due, m_due_ep = self._is_reassessment_due(mrec, clocks=mclocks, now_ms=now, price=(mtk['last'] if mtk else None))
                if m_due and m_due_ep:
                    full_ep = f'monitor_only_{m_due_ep}'
                    was_dl_dup = (self._monitor_deadline_active.get(mpid) == full_ep)
                    self._monitor_deadline_active[mpid] = full_ep
                    wake_candidates.append({
                        'plan_id': mpid, 'reason': 'monitor_only_reassessment_due',
                        'episode_key': full_ep, 'from_state': 'MONITOR_ONLY',
                    })
                    actions.append({
                        'plan_id': mpid, 'action': 'MONITOR_ONLY_WAKE', 'reason': 'reassessment_deadline_reached',
                        'episode_duplicate': was_dl_dup,
                    })
                else:
                    self._monitor_deadline_active.pop(mpid, None)

        # 2. Process pre-entry ARMED / CONDITION_SATISFIED / ENTRY_ELIGIBLE / SIM_ORDER_SUBMITTED plans
        for prec in self.store.list_plans(states=('ARMED', 'CONDITION_SATISFIED', 'ENTRY_ELIGIBLE', 'SIM_ORDER_SUBMITTED')):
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
            metrics_map = {m['id']: m for m in (plan.get('metrics') or ()) if isinstance(m, dict) and 'id' in m}
            wo_cur = self.store.get_meta(f'working_order:{pid}') if prec['state'] == 'SIM_ORDER_SUBMITTED' else None
            # RC5 D-01/§11: Shared semantics for remaining-R and missed-move guard!
            # Evaluates resting limits at working/intended limit price + maker fee against explicit destination;
            # evaluates immediate/marketable entries at current market price + taker fee.
            mm_guard = sem.evaluate_missed_move_guard(
                plan, direction=prec['direction'] or 'long', current_price=price, working_order=wo_cur,
            )
            rem_r = mm_guard['remaining_r']
            rlo, rhi = entry_region_with_elastic_bounds(plan)
            dist_bps = distance_to_entry_bps(plan, price)
            view = V2MetricView(self.hub, plan_metrics={'remaining_r_ratio': rem_r, 'distance_to_entry_bps': dist_bps})

            # Invalidation check (non-resurrectable!)
            # Respect closed-bar invalidation_expr semantics: when invalidation_expr uses closed bar/math/V4
            # metrics (no live.*), do NOT let an intrabar spot wick bypass closed-bar discipline!
            inv_expr = plan.get('invalidation_expr')
            inv_ast = engine.eval_expr(inv_expr, metrics_map, view, now) if inv_expr else None
            inv_uses_closed_only = bool(
                inv_expr is not None
                and compiler._expr_uses_capability_prefix(inv_expr, metrics_map, ('bar.', 'math.', 'v4.'))
                and not compiler._expr_uses_capability_prefix(inv_expr, metrics_map, ('live.',))
            )
            eff_inv_px_lv = sat.get('hard_wick_invalidation_level') if inv_uses_closed_only else inv_lv
            inv_px = (eff_inv_px_lv is not None and ((price <= float(eff_inv_px_lv)) if prec['direction'] == 'long' else (price >= float(eff_inv_px_lv))))
            if inv_ast is True or inv_px:
                self.store.transition_plan(pid, 'INVALIDATED', expected_revision=prec['plan_revision'], reason='tier1_invalidation_triggered', ts_ms=now)
                actions.append({'plan_id': pid, 'action': 'INVALIDATED'})
                continue

            # Missed-move protection guard (max_chase_level, destination_reached_before_fill, or min_remaining_r_ratio)
            if mm_guard['breached'] is True:
                self.store.transition_plan(pid, 'CANCELLED', expected_revision=prec['plan_revision'], reason='missed_move_cancel_triggered', ts_ms=now)
                actions.append({
                    'plan_id': pid, 'action': 'CANCELLED_MISSED_MOVE',
                    'remaining_r': rem_r, 'missed_move_reason': mm_guard['reason'],
                    'basis': (mm_guard.get('detail') or {}).get('basis'),
                    'destination': (mm_guard.get('detail') or {}).get('destination'),
                })
                continue

            # Authored Tier-3 wake expression (suppress on same-tick activation transition unless opted in)
            wakes = plan.get('wake_triggers') or {}
            pending_authored_wake = (
                wakes.get('trigger_expr') is not None
                and engine.eval_expr(wakes['trigger_expr'], metrics_map, view, now) is True
            )

            # Dynamic monitoring profile update (persisted without burning plan_revision!)
            new_tier = compute_profile_tier(prec['direction'] or 'long', price, rlo, rhi, has_open_position=False)
            if new_tier != prec['profile_tier']:
                self.store.update_profile_tier(pid, new_tier, ts_ms=now)
                prec['profile_tier'] = new_tier
            in_region = (rlo <= price <= rhi)
            conf_val = engine.eval_expr(plan.get('confirmation_expr'), metrics_map, view, now) if plan.get('confirmation_expr') else True
            # Emit authored wake immediately only when the plan is NOT undergoing its initial activation transition.
            will_activate = (prec['state'] in ('ARMED', 'CONDITION_SATISFIED') and in_region and conf_val is True)
            if pending_authored_wake:
                if will_activate and not bool(wakes.get('wake_on_activation', False)):
                    actions.append({'plan_id': pid, 'action': 'WAKE_SUPPRESSED_ON_ACTIVATION', 'episode_duplicate': True})
                else:
                    wake_candidates.append({'plan_id': pid, 'reason': 'authored_wake_expr', 'episode_key': 'wake_expr'})
            # RC5-F02: Material contradictory confirmation on a resting order blocks unauthorized
            # new fills on the SAME tick AND subsequent ticks until validly reassessed or recovered!
            conf_mode = str(ep.get('confirmation_mode') or 'mandatory').lower()
            allow_conf_recovery = bool(ep.get('allow_confirmation_recovery', True))
            wo_flag_key = f'working_order:{pid}'
            wo_flag = self.store.get_meta(wo_flag_key) or {} if prec['state'] == 'SIM_ORDER_SUBMITTED' else {}
            if prec['state'] == 'SIM_ORDER_SUBMITTED':
                if conf_val is False:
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
            # Already-submitted working passive order stays eligible for bar fill evaluation
            if prec['state'] == 'SIM_ORDER_SUBMITTED' or (in_region and conf_val is True):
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
                    _, price, tick_bar = by_pid[prec['plan_id']]
                    resv = self.portfolio.try_reserve_for_entry(prec, ts_ms=now)
                    if not resv['reserved']:
                        actions.append({'plan_id': prec['plan_id'], 'action': 'entry_blocked_capacity', 'reason': resv['reason']})
                        continue
                    plan = prec['plan']
                    ep = plan['entry_policy']
                    sz = plan.get('sizing_and_costs') or {}
                    notional = float(sz['reference_notional_usd'])
                    order_type = sz.get('order_type', 'limit')
                    stop_lv = (plan.get('stops_and_targets') or {}).get('stop_level') or (plan.get('stops_and_targets') or {}).get('invalidation_level')
                    if order_type in ('limit', 'stop_limit'):
                        # RC5 D-14/§17: Anchor initial working limit to explicit limit_price / intended_entry_price / core edge.
                        # When allow_elastic_repricing=True, bounded passive repricing works WITH explicit limit_price!
                        lim_px = sem.resting_price(plan, prec['direction']) or float(ep['region_high'] if prec['direction'] == 'long' else ep['region_low'])

                        wo_key = f'working_order:{prec["plan_id"]}'
                        wo = self.store.get_meta(wo_key) or {}
                        # Persist working order activation timestamp on first submission
                        if not wo.get('activated_ms'):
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
                            lim_px = float(wo['working_limit_price'])
                            notional = float(wo.get('working_notional_usd') or notional)
                            if ep.get('allow_elastic_repricing') is True and order_type == 'limit':
                                tk_sym = self.hub.latest_tick(prec['symbol']) or {}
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
                                    plan, direction=prec['direction'], current_price=price,
                                    working_limit=lim_px,
                                    tick_size=(float(tick_sz) if tick_sz else None),
                                    volatility_bps=(float(vol_bps) if vol_bps else None),
                                    best_bid=bb_f,
                                    best_ask=ba_f,
                                    bbo_fresh=bbo_age_ok,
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
                        cand_bars = [b for b in hub_bars if b.get('evidence_kind') != 'quote_only']
                        if not cand_bars and isinstance(tick_bar, dict) and tick_bar.get('evidence_kind') != 'quote_only':
                            cand_bars = [tick_bar]

                        # F-01: Stop-limit trigger semantics — must trigger stop_trigger_price BEFORE limit fill!
                        effective_activation_ms = int(wo['activated_ms'])
                        if order_type == 'stop_limit':
                            trig_px = wo.get('stop_trigger_price')
                            if wo.get('stop_triggered_ms') is None:
                                triggered = False
                                if trig_px is not None:
                                    # Check live price OR post-activation bar reaching stop_trigger_price
                                    if (prec['direction'] == 'long' and price >= float(trig_px)) or (prec['direction'] == 'short' and price <= float(trig_px)):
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
                            effective_activation_ms = int(wo['stop_triggered_ms'])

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
                        mres = shadow_mod.compute_market_fill_price(
                            direction=prec['direction'] or 'long', is_entry=True, reference_price=price,
                            notional_usd=notional,
                            l2_book=self.hub.latest_l2(prec['symbol'], now_ms=now, max_age_ms=15_000),
                            symbol=prec['symbol'],
                        )
                        fill_px, is_maker, sl_model, sl_bps, f_conf = mres['fill_price'], False, mres['slippage_model'], mres['slippage_bps'], mres['fill_confidence']
                        fill_notional = round(notional * float(mres.get('filled_fraction', 1.0)), 6)
                        fill_event_id = f't1fill:{prec["plan_id"]}:{prec["plan_revision"]}:{now}'
                    filled = self.shadow.open_or_fill_position(
                        plan_id=prec['plan_id'], event_id=fill_event_id,
                        fill_price=fill_px, fill_notional_usd=fill_notional, target_notional_usd=notional,
                        stop_level=stop_lv, is_maker=is_maker,
                        maker_bps=float(sz.get('assumed_maker_bps', 2.0)), taker_bps=float(sz.get('assumed_taker_bps', 5.0)),
                        slippage_model=sl_model, slippage_bps=sl_bps, fill_confidence=f_conf,
                        require_active_reservation=True, ts_ms=now,
                    )
                    actions.append({'plan_id': prec['plan_id'], 'action': 'SIM_FILL', 'result': filled})

        # Separate live observation cursor from verified historical recovery watermark:
        # NEVER overwrite last_seen_ms while unresolved historical recovery intervals remain!
        self.store.set_meta('live_observation_cursor_ms', now, ts_ms=now)
        unresolved_rec = self.store.get_meta('unresolved_recovery_intervals') or {}
        if not unresolved_rec:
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
                             has_1m_disambiguation: Optional[bool] = None,
                             benchmark_coverage: Optional[Dict[str, Dict[str, Any]]] = None,
                             prior_verified_intervals: Optional[Dict[str, List[List[int]]]] = None) -> Dict[str, Any]:
        last_seen = self.store.get_meta('last_seen_ms', now_ms)
        rec_wm = self.store.get_meta('recovery_watermark_ms')
        eff_start = min(int(last_seen), int(rec_wm)) if rec_wm is not None else int(last_seen)
        return shadow_mod.recover_offline_gap(
            self.store, last_seen_ms=eff_start, now_ms=now_ms,
            bars_by_symbol=bars_by_symbol, v4_integrity_ok=v4_integrity_ok,
            btc_eth_move_bps=btc_eth_move_bps, has_1m_disambiguation=has_1m_disambiguation,
            benchmark_coverage=benchmark_coverage,
            prior_verified_intervals=prior_verified_intervals,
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
