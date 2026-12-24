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
import threading
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import c05_compiler as compiler
import c05_engine as engine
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
    ):
        self.collector_v4_path = Path(collector_v4_path).resolve() if collector_v4_path else None
        self.native_client = native_client
        self.bandwidth_ledger_path = Path(bandwidth_ledger_path).resolve() if bandwidth_ledger_path else None
        self._bw_ledger = se.DailyBandwidthLedger(self.bandwidth_ledger_path) if self.bandwidth_ledger_path else None
        self._lock = threading.RLock()
        self._live_ticks: Dict[str, Dict[str, Any]] = {}
        self._tick_history: Dict[str, List[Dict[str, Any]]] = {}
        self._executed_bars: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._v4_metrics: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._v4_history: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self._l2_books: Dict[str, Dict[str, Any]] = {}
        self._funding_state: Dict[str, Dict[str, Any]] = {}
        self._funding_info: Dict[str, float] = {}
        self._funding_info_fetched_ms: Optional[int] = None
        self._extra_symbols: set = set()
        self._v4_outage: bool = False
        self._last_native_bytes_recorded: int = 0
        self._ws_bytes_total: int = 0

    @property
    def bandwidth_ledger(self) -> Optional[se.DailyBandwidthLedger]:
        return self._bw_ledger

    def set_v4_outage(self, outage: bool) -> None:
        with self._lock:
            self._v4_outage = bool(outage)

    def add_dependency_symbol(self, symbol: str) -> None:
        """Permit selective acquisition of extra dependency symbols beyond active plans + BTC/ETH."""
        with self._lock:
            self._extra_symbols.add(str(symbol))

    def subscribed_symbols(self, store: C05StateStore) -> List[str]:
        with self._lock:
            syms = {'BTCUSDT', 'ETHUSDT'} | set(self._extra_symbols)
        for p in store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES):
            syms.add(p['symbol'])
        return sorted(syms)

    def passive_bar_symbols(self, store: C05StateStore) -> List[str]:
        """Targeted subset of symbols actually requiring live executed-bar (1m kline) evidence.

        Never subscribes to unnecessary symbols: includes only symbols with active
        passive (`limit`/`stop_limit`) pre-entry plans or plans declaring `bar.*`/`math.*` metrics.
        """
        syms: set = set()
        for p in store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES):
            plan = p.get('plan') or {}
            sz = plan.get('sizing_and_costs') or {}
            if p['state'] in ACTIVE_PRE_ENTRY_STATES and sz.get('order_type') in ('limit', 'stop_limit'):
                syms.add(p['symbol'])
            for m in plan.get('metrics') or ():
                cap = str(m.get('capability') or '')
                if cap.startswith(('bar.', 'math.')):
                    syms.add(m.get('symbol') or p['symbol'])
        return sorted(syms)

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
                if len(hist) > 64:
                    del hist[:-64]
        return copy.deepcopy(bar_rec)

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
    ) -> Dict[str, Any]:
        """Targeted bounded native REST kline acquisition for symbols needing executed bars."""
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        syms = sorted({str(s) for s in symbols if s})
        updated: List[str] = []
        errors: List[Dict[str, str]] = []
        for sym in syms:
            try:
                raw = self.native_client.get(
                    '/fapi/v1/klines', {'symbol': sym, 'interval': lane, 'limit': int(limit)}, tag=f'c05_kl_{sym}_{lane}'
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
        max_bars: int = 500,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Acquire missing historical bars over `[last_seen_ms, now_ms]` for offline recovery.

        Reuses Collector V4 WAL rows first (0 MB network); uses bounded native `/fapi/v1/klines`
        fallback only for uncovered symbols when `native_client` is configured.
        """
        out: Dict[str, List[Dict[str, Any]]] = {}
        syms = sorted({str(s) for s in symbols if s})
        uncovered: List[str] = []
        # 1. Reuse retained Collector V4 WAL rows first (0 MB network)
        if not self._v4_outage and self.collector_v4_path is not None:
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
                            'o': float(r['open']), 'h': float(r['high']), 'l': float(r['low']), 'c': float(r['close']),
                            'v': float(r['buy']) + float(r['sell']), 'qv': float(r['quote']),
                            'closed': True, 'source': f'collector_v4_{v4_lane}',
                        }
                        for r in (res.get('rows') or ())
                        if r.get('quality') not in ('missing', 'unavailable', 'quarantined')
                    ]
                    if bars:
                        out[sym] = bars
                    else:
                        uncovered.append(sym)
            except Exception:
                uncovered = list(syms)
        else:
            uncovered = list(syms)

        # 2. Bounded native REST kline fallback for uncovered symbols
        if uncovered and self.native_client is not None:
            for sym in uncovered:
                try:
                    raw = self.native_client.get(
                        '/fapi/v1/klines',
                        {'symbol': sym, 'interval': lane, 'startTime': int(last_seen_ms), 'endTime': int(now_ms), 'limit': min(int(max_bars), 1000)},
                        tag=f'c05_gap_{sym}_{lane}',
                    )
                    bars = []
                    if isinstance(raw, list):
                        for k in raw:
                            if not isinstance(k, list) or len(k) < 11:
                                continue
                            ct = int(k[6])
                            if ct <= now_ms:
                                bars.append({
                                    't': int(k[0]), 'ct': ct,
                                    'o': float(k[1]), 'h': float(k[2]), 'l': float(k[3]), 'c': float(k[4]),
                                    'v': float(k[5]), 'qv': float(k[7]), 'closed': True, 'source': 'binance_fapi_rest',
                                })
                    if bars:
                        out[sym] = bars
                except Exception:
                    pass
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
        ts_ms: Optional[int] = None,
        observation_ms: Optional[int] = None,
        available_ms: Optional[int] = None,
        source_lineage: Optional[Dict[str, Any]] = None,
        bar: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Ingest a live tick preserving separate exchange observation_ms and local available_ms."""
        base_now = store_mod._now_ms() if ts_ms is None else int(ts_ms)
        obs = base_now if observation_ms is None else int(observation_ms)
        avail = (max(base_now, obs) if available_ms is None else int(available_ms))
        tmeta = se.timing(obs, avail, decision_ms=avail, now_ms=avail)
        rec = {
            'symbol': symbol,
            'last': float(last),
            'bid': float(bid if bid is not None else last),
            'ask': float(ask if ask is not None else last),
            'mark': float(mark if mark is not None else last),
            'ts_ms': obs,
            'observation_end_ms': obs,
            'available_ms': avail,
            'delivery_latency_ms': tmeta['delivery_latency_ms'],
            'clock_inconsistent': tmeta['clock_inconsistent'],
            'evidence_kind': 'executed_bar' if (isinstance(bar, dict) and bar.get('evidence_kind') != 'quote_only') else 'quote_only',
            'source_lineage': copy.deepcopy(source_lineage or {'source': 'live_tick_input', 'symbol': symbol}),
            'bar': copy.deepcopy(bar) if bar else None,
        }
        with self._lock:
            self._live_ticks[symbol] = rec
            hist = self._tick_history.setdefault(symbol, [])
            if hist and hist[-1]['observation_end_ms'] == obs:
                hist[-1] = rec
            elif not hist or obs > hist[-1]['observation_end_ms']:
                hist.append(rec)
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

    def refresh_funding_info(self, *, now_ms: Optional[int] = None, max_age_ms: int = 3_600_000) -> bool:
        """Fetch `/fapi/v1/fundingInfo` periodically when native_client is configured."""
        if self.native_client is None:
            return False
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        with self._lock:
            if self._funding_info_fetched_ms is not None and (now - self._funding_info_fetched_ms) < max_age_ms:
                return False
        try:
            raw = self.native_client.get('/fapi/v1/fundingInfo', {}, tag='c05_funding_info')
            if isinstance(raw, list):
                self.ingest_funding_info(raw, fetched_ms=now)
                self._sync_native_bandwidth(ts_ms=now, note='c05_funding_info')
                return True
        except Exception:
            pass
        return False

    def funding_cadence(self, symbol: str) -> Tuple[Optional[float], str]:
        """Resolve funding cadence using unified C03/C05 provenance without blind 8h defaults."""
        with self._lock:
            if symbol in self._funding_info:
                return (self._funding_info[symbol], 'verified_from_fundingInfo')
            if self._funding_info_fetched_ms is not None:
                return (8.0, 'documented_default_omitted_from_fundingInfo')
        return (None, 'unknown_fundingInfo_not_fetched')

    def ingest_funding_snapshot(
        self,
        symbol: str,
        *,
        last_funding_rate: float,
        mark_price: float,
        next_funding_time_ms: int,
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
            self._funding_state[symbol] = {
                'symbol': symbol,
                'rate_pct': float(last_funding_rate) * 100.0,
                'mark_price': float(mark_price),
                'next_funding_time_ms': int(next_funding_time_ms),
                'cadence_hours': cad_val,
                'cadence_source': cad_src,
                'observation_end_ms': obs,
                'available_ms': avail,
            }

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
        quality: str = 'complete',
        source_lineage: Optional[Dict[str, Any]] = None,
    ) -> None:
        obs = int(available_ms) if observation_end_ms is None else int(observation_end_ms)
        avail = int(available_ms)
        tmeta = se.timing(obs, avail, decision_ms=avail, now_ms=avail)
        rec = {
            'symbol': symbol,
            'lane': lane,
            'values': copy.deepcopy(values),
            'observation_end_ms': obs,
            'available_ms': avail,
            'delivery_latency_ms': tmeta['delivery_latency_ms'],
            'clock_inconsistent': tmeta['clock_inconsistent'],
            'quality': quality,
            'source_lineage': copy.deepcopy(source_lineage or {'source': 'collector_v4', 'symbol': symbol, 'lane': lane}),
        }
        with self._lock:
            self._v4_metrics[(symbol, lane)] = rec
            hist = self._v4_history.setdefault((symbol, lane), [])
            if hist and hist[-1]['observation_end_ms'] == obs:
                hist[-1] = rec
            elif not hist or obs > hist[-1]['observation_end_ms']:
                hist.append(rec)
                if len(hist) > 8:
                    del hist[:-8]

    _V4_LANE_MS = {'benchmark': 60_000, 'flow': 300_000, 'profile': 900_000, 'focus': 60_000, 'daily': 86_400_000}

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

    def refresh_v4_symbol(self, symbol: str, *, now_ms: Optional[int] = None, window_ms: int = 3_600_000) -> Dict[str, Any]:
        """Populate hub V4 flow + profile metrics directly from live Collector V4 WAL cards."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        out: Dict[str, Any] = {'symbol': symbol, 'flow': None, 'profile': None}
        with self._lock:
            if self._v4_outage or self.collector_v4_path is None:
                return out
        fc = self.read_v4_live_card(symbol, 'flow', now - window_ms, now, now, now_ms=now)
        if not (fc and fc.get('status') == 'evaluated' and fc.get('availability_known')):
            step_f = self._V4_LANE_MS['flow']
            fc = self.read_v4_live_card(symbol, 'flow', now - window_ms - step_f, now - step_f, now - step_f, now_ms=now)
        if fc and fc.get('status') == 'evaluated' and fc.get('availability_known'):
            df = fc.get('delta_fraction')
            df_val = (float(df[0]) / float(df[1])) if (isinstance(df, (list, tuple)) and len(df) == 2 and df[1]) else None
            avail = int(fc['availability_ms'])
            obs_end = int(fc.get('observation_end_ms') or fc.get('end_ms') or avail)
            vals = {}
            if df_val is not None:
                vals['flow_delta_fraction'] = round(df_val, 8)
            lineage = {
                'source': 'collector_v4', 'lane': 'flow', 'symbol': symbol,
                'proof_sha256': fc.get('proof_sha256'), 'gaps_in_window': fc.get('gaps_in_window'),
                'availability_basis': fc.get('availability_basis'), 'shard_health': fc.get('shard_health'),
            }
            self.ingest_v4_metrics(
                symbol, 'flow', vals, available_ms=avail, observation_end_ms=obs_end,
                quality=str(fc.get('quality') or 'unknown'), source_lineage=lineage,
            )
            out['flow'] = {'observation_end_ms': obs_end, 'available_ms': avail, 'quality': fc.get('quality'), 'values': vals, 'source_lineage': lineage}
        pc = self.read_v4_live_card(symbol, 'profile', now - window_ms, now, now, now_ms=now)
        if not (pc and pc.get('status') == 'evaluated' and pc.get('availability_known')):
            step_p = self._V4_LANE_MS['profile']
            pc = self.read_v4_live_card(symbol, 'profile', now - window_ms - step_p, now - step_p, now - step_p, now_ms=now)
        if pc and pc.get('status') == 'evaluated' and pc.get('availability_known'):
            ppd = pc.get('profile_prices_display') or {}
            avail = int(pc['availability_ms'])
            obs_end = int(pc.get('observation_end_ms') or pc.get('end_ms') or avail)
            vals = {}
            for k_src, k_dst in (('poc', 'profile_poc'), ('vah', 'profile_vah'), ('val', 'profile_val')):
                if ppd.get(k_src) is not None:
                    vals[k_dst] = float(ppd[k_src])
            lineage = {
                'source': 'collector_v4', 'lane': 'profile', 'symbol': symbol,
                'proof_sha256': pc.get('proof_sha256'), 'gaps_in_window': pc.get('gaps_in_window'),
                'availability_basis': pc.get('availability_basis'), 'shard_health': pc.get('shard_health'),
            }
            self.ingest_v4_metrics(
                symbol, 'profile', vals, available_ms=avail, observation_end_ms=obs_end,
                quality=str(pc.get('quality') or 'unknown'), source_lineage=lineage,
            )
            out['profile'] = {'observation_end_ms': obs_end, 'available_ms': avail, 'quality': pc.get('quality'), 'values': vals, 'source_lineage': lineage}
        return out

    def _sync_native_bandwidth(self, *, ts_ms: Optional[int] = None, note: str = 'c05_native_poll') -> int:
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
            self._bw_ledger.record_bytes('native', delta, ts_ms=ts_ms, bytes_basis='measured', note=note)
            return delta
        except Exception:
            return 0

    def record_ws_bytes(self, byte_count: int, *, ts_ms: Optional[int] = None, note: str = 'c05_ws_payload') -> None:
        """Accumulate WebSocket UTF-8 payload bytes in memory (zero per-frame SQLite transactions)."""
        if type(byte_count) is not int or byte_count <= 0:
            return
        with self._lock:
            self._ws_bytes_total += byte_count
        if self._bw_ledger is not None:
            try:
                self._bw_ledger.record_bytes_buffered('native', byte_count, ts_ms=ts_ms, bytes_basis='measured', note=note)
            except Exception:
                pass

    def flush_bandwidth(self, *, ts_ms: Optional[int] = None) -> int:
        if self._bw_ledger is None:
            return 0
        try:
            return int(self._bw_ledger.flush_buffered(ts_ms=ts_ms))
        except Exception:
            return 0

    def poll_native_ticks(self, symbols: Iterable[str], *, include_funding: bool = False, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Targeted live native REST acquisition reusing C03BoundedClient + measured bandwidth accounting."""
        if self.native_client is None:
            return {'ok': False, 'reason': 'native_client_not_configured', 'updated': [], 'errors': []}
        syms = sorted({str(s) for s in symbols if s})
        updated: List[str] = []
        errors: List[Dict[str, str]] = []
        if include_funding:
            self.refresh_funding_info(now_ms=now_ms)
        for sym in syms:
            try:
                raw = self.native_client.get('/fapi/v1/ticker/bookTicker', {'symbol': sym}, tag=f'c05_bt_{sym}')
                avail = store_mod._now_ms() if now_ms is None else int(now_ms)
                bid = float(raw['bidPrice'])
                ask = float(raw['askPrice'])
                mid = (bid + ask) / 2.0
                obs = int(raw['time']) if type(raw.get('time')) is int and raw['time'] > 0 else avail
                mark = mid
                if include_funding:
                    try:
                        pm = self.native_client.get('/fapi/v1/premiumIndex', {'symbol': sym}, tag=f'c05_pm_{sym}')
                        mark = float(pm.get('markPrice', mid))
                        pm_obs = int(pm['time']) if type(pm.get('time')) is int and pm['time'] > 0 else avail
                        if pm.get('lastFundingRate') is not None and pm.get('nextFundingTime'):
                            cad_h, cad_src = self.funding_cadence(sym)
                            self.ingest_funding_snapshot(
                                sym,
                                last_funding_rate=float(pm['lastFundingRate']),
                                mark_price=mark,
                                next_funding_time_ms=int(pm['nextFundingTime']),
                                cadence_hours=cad_h,
                                cadence_source=cad_src,
                                observation_ms=pm_obs,
                                available_ms=avail,
                            )
                    except Exception as exc:
                        errors.append({'symbol': sym, 'endpoint': '/fapi/v1/premiumIndex', 'error': str(exc)[:160]})
                self.ingest_tick(
                    sym, last=mid, bid=bid, ask=ask, mark=mark,
                    observation_ms=obs, available_ms=avail,
                    source_lineage={'source': 'binance_fapi_rest', 'path': '/fapi/v1/ticker/bookTicker', 'symbol': sym},
                )
                updated.append(sym)
            except Exception as exc:
                errors.append({'symbol': sym, 'endpoint': '/fapi/v1/ticker/bookTicker', 'error': str(exc)[:160]})
        delta_b = self._sync_native_bandwidth(ts_ms=now_ms, note='c05_rest_tick_poll')
        return {'ok': bool(updated) or not syms, 'updated': updated, 'errors': errors, 'bytes_recorded': delta_b}

    def fetch_native_l2(self, symbol: str, *, limit: int = 50, now_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """On-demand L2 orderbook snapshot via existing C03BoundedClient (preserving mobile data)."""
        if self.native_client is None:
            return None
        try:
            book = self.native_client.get('/fapi/v1/depth', {'symbol': symbol, 'limit': int(limit)}, tag=f'c05_l2_{symbol}')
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
        """Combined rolling 24h bandwidth across Collector V4 + native REST/WS + LLM telemetry."""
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
            return self._bw_ledger.rolling_summary(
                window_ms=se.DAY_MS, now_ms=now, v4_summary=v4_sum, daily_target_bytes=daily_target_bytes,
            )
        native_stats = self.native_client.stats() if (self.native_client and callable(getattr(self.native_client, 'stats', None))) else None
        return se.combined_bandwidth(v4_summary=v4_sum, native_summary=native_stats, daily_target_bytes=daily_target_bytes)

    def evidence_freshness(self, symbol: str, *, now_ms: Optional[int] = None, decision_ms: Optional[int] = None) -> Dict[str, Any]:
        """Full temporal provenance & eligibility snapshot for a symbol across tick, L2, and V4 lanes."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        dec = now if decision_ms is None else int(decision_ms)
        with self._lock:
            tk = copy.deepcopy(self._live_ticks.get(symbol))
            l2 = copy.deepcopy(self._l2_books.get(symbol))
            v4_flow = copy.deepcopy(self._v4_metrics.get((symbol, 'flow')))
            v4_prof = copy.deepcopy(self._v4_metrics.get((symbol, 'profile')))
        out: Dict[str, Any] = {'symbol': symbol, 'now_ms': now, 'decision_ms': dec}
        if tk:
            out['tick'] = {
                **se.timing(tk['observation_end_ms'], tk['available_ms'], decision_ms=dec, now_ms=now),
                'source_lineage': tk.get('source_lineage'),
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

    def latest_tick(self, symbol: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            tk = self._live_ticks.get(symbol)
            return copy.deepcopy(tk) if tk else None

    def latest_l2(self, symbol: str, *, now_ms: Optional[int] = None, max_age_ms: Optional[int] = None) -> Optional[Dict[str, Any]]:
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
        return rec['book']

    _V4_LANE_ALIAS = {'1m': 'benchmark', '5m': 'flow', '15m': 'profile', '1d': 'daily'}

    def latest_v4(self, symbol: str, lane: Optional[str]) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._v4_outage:
                return None
            if lane is not None:
                norm_lane = self._V4_LANE_ALIAS.get(lane, lane)
                if (symbol, lane) in self._v4_metrics:
                    return copy.deepcopy(self._v4_metrics[(symbol, lane)])
                if (symbol, norm_lane) in self._v4_metrics:
                    return copy.deepcopy(self._v4_metrics[(symbol, norm_lane)])
                return None
            for (s, _l), val in self._v4_metrics.items():
                if s == symbol:
                    return copy.deepcopy(val)
            return None

    def v4_history(self, symbol: str, lane: Optional[str]) -> List[Dict[str, Any]]:
        with self._lock:
            if self._v4_outage:
                return []
            if lane is not None:
                norm_lane = self._V4_LANE_ALIAS.get(lane, lane)
                hist = self._v4_history.get((symbol, lane)) or self._v4_history.get((symbol, norm_lane)) or []
                return copy.deepcopy(hist)
            for (s, _l), hist in self._v4_history.items():
                if s == symbol:
                    return copy.deepcopy(hist)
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
            obs = int(tk.get('observation_end_ms', tk['ts_ms']))
            avail = int(tk.get('available_ms', tk['ts_ms']))
            tm = se.timing(obs, avail, decision_ms=t, now_ms=t)
            if tm['clock_inconsistent'] or tm['eligible_at_decision'] is not True:
                return None
            if tm['market_age_ms'] is None or tm['market_age_ms'] > max_age:
                return None
            field = cap.split('.', 1)[1]
            if field == 'spread_bps':
                mid = (tk['bid'] + tk['ask']) / 2.0
                val = ((tk['ask'] - tk['bid']) / mid * 10_000.0) if mid > 0 else 0.0
            else:
                val = tk.get(field)
            if val is None:
                return None
            return {'value': str(val), 'event_ms': obs, 'available_ms': avail, 'delivery_latency_ms': tm['delivery_latency_ms']}
        if cap.startswith('v4.'):
            rec = self.hub.latest_v4(sym, m.get('lane'))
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
            return {'value': str(val), 'event_ms': obs, 'available_ms': avail, 'delivery_latency_ms': tm['delivery_latency_ms']}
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
                    import c03_math as _cm
                    import analytical_microstructure as _am
                    n_len = int(params['length']) if params.get('length') is not None else None
                    val = None
                    if cap == 'math.atr' and n_len and len(bars) >= n_len + 1:
                        r = _cm.wilder_atr(bars, n_len, cutoff_ms=obs)
                        val = r.get('atr') if r.get('status') == 'ok' else None
                    elif cap == 'math.range_atr_ratio' and n_len and len(bars) >= n_len + 2:
                        r = _cm.wilder_atr(bars[:-1], n_len, cutoff_ms=int(bars[-2]['ct']))
                        a = r.get('atr') if r.get('status') == 'ok' else None
                        if a and a > 0:
                            val = (float(last_b['h']) - float(last_b['l'])) / float(a)
                    elif cap == 'math.signed_efficiency' and n_len and len(bars) >= n_len + 1:
                        r = _cm.signed_efficiency(bars, n_len, cutoff_ms=obs)
                        val = r.get('signed_efficiency') if r.get('status') == 'ok' else None
                    elif cap == 'math.quote_volume_ratio' and n_len and len(bars) >= n_len + 1:
                        qvs = [float(b['qv']) for b in bars[-(n_len + 1):] if b.get('qv') is not None]
                        if len(qvs) == n_len + 1:
                            import statistics as _st
                            base_v = _st.median(qvs[:-1]) if params.get('baseline') == 'median' else _st.mean(qvs[:-1])
                            val = (qvs[-1] / base_v) if base_v > 0 else None
                    elif cap.startswith('math.bar_vp_') and n_len and len(bars) >= n_len:
                        r = _am.approximate_volume_profile(
                            bars[-n_len:], bins=int(params.get('bins', 24)),
                            value_area_pct=float(params.get('value_area_fraction', '0.7')),
                            cutoff_ms=obs, use_quote_volume=True,
                        )
                        if r.get('status') == 'bar_approximated':
                            val = r.get(cap.rsplit('_', 1)[1])
                    elif cap == 'math.vwap':
                        if params.get('anchor') == 'rolling' and n_len and len(bars) >= n_len:
                            seg = bars[-n_len:]
                            tot_qv = sum(float(b['qv']) for b in seg)
                            tot_v = sum(float(b['v']) for b in seg)
                            val = (tot_qv / tot_v) if tot_v > 0 else None
                        elif params.get('anchor') in ('daily_utc', 'weekly_utc'):
                            r = _am.anchored_session_vwap(bars, anchor_kind=params['anchor'], cutoff_ms=obs)
                            val = r.get('vwap') if r.get('status') == 'ok' else None
                    if val is not None:
                        return {'value': str(val), 'event_ms': obs, 'available_ms': avail}
            if self.wp1_view is not None:
                return self.wp1_view.metric(m, t)
            return None
        if cap == 'snapshot.depth_impact_bps':
            l2 = self.hub.latest_l2(sym, now_ms=t, max_age_ms=max_age)
            if l2 is not None:
                import c04_economics as _econ
                params = m.get('params') or {}
                side = params.get('side', 'buy')
                notional = float(params.get('notional_quote', '10000'))
                sl = _econ.compute_native_l2_slippage(l2, sym, notionals_usd=(notional,), operating_size_usd=notional)
                if sl.get('status') in ('measured', 'insufficient_depth') and sl.get('tiers'):
                    side_obj = sl['tiers'][0]['buy' if side == 'buy' else 'sell']
                    bps = side_obj.get('adverseSlippageBpsFromMid')
                    if bps is not None and side_obj.get('fullyCoveredByObservedDepth'):
                        return {'value': str(bps), 'event_ms': t, 'available_ms': t}
            if self.wp1_view is not None:
                return self.wp1_view.metric(m, t)
            return None
        if cap in ('snapshot.funding_rate', 'snapshot.funding_next_ms'):
            fund = self.hub.latest_funding(sym)
            if fund is not None:
                obs = int(fund['observation_end_ms'])
                avail = int(fund['available_ms'])
                tm = se.timing(obs, avail, decision_ms=t, now_ms=t)
                if not tm['clock_inconsistent'] and tm['eligible_at_decision'] is True and (tm['market_age_ms'] is not None and tm['market_age_ms'] <= max_age):
                    val = (fund['rate_pct'] / 100.0) if cap == 'snapshot.funding_rate' else fund['next_funding_time_ms']
                    return {'value': str(val), 'event_ms': obs, 'available_ms': avail, 'delivery_latency_ms': tm['delivery_latency_ms']}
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
            hist = [
                r for r in self.hub.v4_history(sym, m.get('lane'))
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
            if not bk:
                return None
            lane = m.get('lane') or '1m'
            hist = [
                b for b in self.hub.bar_history(sym, lane, closed_only=True)
                if b.get(bk) is not None
                and not b.get('clock_inconsistent')
                and int(b['available_ms']) <= t
                and int(b['observation_end_ms']) <= t
            ]
            if len(hist) < 2:
                return None
            prev_r, cur_r = hist[-2], hist[-1]
            if (t - int(cur_r['observation_end_ms'])) > max_age or int(prev_r['observation_end_ms']) >= int(cur_r['observation_end_ms']):
                return None
            a, b = Decimal(str(prev_r[bk])), Decimal(str(cur_r[bk]))
            x = Decimal(level)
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
            # Recalculate decision-critical remaining opportunity before applying delayed pre-entry confirmation!
            if prec['state'] in ACTIVE_PRE_ENTRY_STATES and current_price is not None:
                ep = prec['plan'].get('entry_policy') or {}
                mmc = ep.get('missed_move_cancel') or {}
                sat = prec['plan'].get('stops_and_targets') or {}
                sz = prec['plan'].get('sizing_and_costs') or {}
                rt_bps = float(sz.get('assumed_taker_bps', 5.0)) * 2.0
                rem_r = compute_dynamic_remaining_r(
                    direction=prec['direction'] or 'long', current_price=current_price,
                    invalidation_level=sat.get('invalidation_level'),
                    target_level=(sat.get('target_levels') or [None])[0],
                    round_trip_cost_bps=rt_bps,
                )
                chase_hit = (
                    mmc.get('max_chase_level') is not None
                    and ((current_price > float(mmc['max_chase_level'])) if prec['direction'] == 'long' else (current_price < float(mmc['max_chase_level'])))
                )
                rem_hit = (
                    mmc.get('min_remaining_r_ratio') is not None
                    and rem_r is not None
                    and rem_r < float(mmc['min_remaining_r_ratio'])
                )
                if chase_hit or rem_hit:
                    return {
                        'applied': False,
                        'validation': {'status': 'hard_incompatible', 'hard_reasons': ['remaining_opportunity_eroded_during_latency'], 'relevance_reasons': []},
                        'remaining_r_ratio': rem_r,
                        'execution_authorized': False,
                    }
            self.store.record_event_idempotent(
                f't3conf:{plan_id}:{prec["plan_revision"]}:{now}', 'QUALITATIVE_CONFIRMED',
                plan_id=plan_id, payload={'verdict': response.get('verdict'), 'reason': response.get('reason')}, ts_ms=now,
            )
            return {'applied': True, 'action': 'confirm_qualitative', 'verdict': response.get('verdict'), 'execution_authorized': False}
        if action == 'revise_plan':
            updates = response.get('updates') or {}
            # Validate merged revised plan against V2 contract using CURRENT decision clock (S3-05)!
            merged_plan = copy.deepcopy(prec['plan'])
            for uk, uv in updates.items():
                merged_plan[uk] = copy.deepcopy(uv)
            has_open = self.store.get_open_position(plan_id) is not None
            val_res = compiler.validate_plan_v2(
                merged_plan, bundle_id=prec['bundle_id'], decision_ms=now, now_ms=now, has_open_position=has_open,
            )
            if not val_res['valid']:
                return {
                    'applied': False,
                    'validation': {'status': 'invalid_revision_contract', 'errors': val_res['errors']},
                    'execution_authorized': False,
                }
            # Pre-entry economic eligibility check (NEVER bypassed by LLM-supplied is_protective=True!)
            if prec['state'] in ACTIVE_PRE_ENTRY_STATES and current_price is not None:
                ep_m = merged_plan.get('entry_policy') or {}
                mmc_m = ep_m.get('missed_move_cancel') or {}
                sat_m = merged_plan.get('stops_and_targets') or {}
                sz_m = merged_plan.get('sizing_and_costs') or {}
                rem_r = compute_dynamic_remaining_r(
                    direction=prec['direction'] or 'long', current_price=current_price,
                    invalidation_level=sat_m.get('invalidation_level'),
                    target_level=(sat_m.get('target_levels') or [None])[0],
                    round_trip_cost_bps=float(sz_m.get('assumed_taker_bps', 5.0)) * 2.0,
                )
                if mmc_m.get('min_remaining_r_ratio') is not None and rem_r is not None and rem_r < float(mmc_m['min_remaining_r_ratio']):
                    return {
                        'applied': False,
                        'validation': {'status': 'hard_incompatible', 'hard_reasons': ['revised_remaining_r_below_guard'], 'relevance_reasons': []},
                        'remaining_r_ratio': rem_r,
                        'execution_authorized': False,
                    }
            # Deterministic runtime independently evaluates risk-reduction; LLM is_protective cannot bypass!
            updated = self.store.revise_plan_in_place(
                plan_id, expected_revision=snapshot['plan_revision'],
                updates=updates,
                reason=response.get('reason') or 'tier3_revision',
                is_protective=False,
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
    ) -> Dict[str, Any]:
        """Reserve budget, snapshot 6 staleness fields, and build a non-blocking host packet.

        Shared by both background-thread consultations AND durable SQLite `host_requests`
        so Tier 1 deterministic monitoring NEVER blocks waiting on an LLM call.
        """
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        prec = self.store.get_plan(plan_id)
        if prec is None or prec['state'] in TERMINAL_STATES:
            return {'ready': False, 'status': 'skipped_terminal_or_missing', 'execution_authorized': False}
        tk = self.hub.latest_tick(prec['symbol'])
        price = tk['last'] if tk else None
        throttled, why = self.should_throttle_wake(prec, episode_key=episode_key, price=price, now_ms=now)
        if throttled:
            return {'ready': False, 'status': 'throttled', 'reason': why, 'execution_authorized': False}
        prio = self._priority_for(prec, reason)
        resv = self.store.reserve_consultation_budget(
            priority=prio, plan_id=plan_id, est_tokens=est_tokens, est_usd=est_usd,
            max_tokens_24h=self.max_tokens_24h, max_usd_24h=self.max_usd_24h,
            p0_reserve_fraction=self.p0_reserve_fraction, stage='tier3', purpose=reason, ts_ms=now,
        )
        if not resv['approved']:
            fb = self._execute_fallback(prec, price=price, reason=resv['reason'], now_ms=now)
            return {'ready': False, 'status': 'budget_fallback', 'budget': resv, 'fallback': fb, 'execution_authorized': False}
        fresh = self.hub.evidence_freshness(prec['symbol'], now_ms=now, decision_ms=now)
        tk_ok = bool(fresh.get('tick') and fresh['tick'].get('eligible_at_decision') is True and not fresh['tick'].get('clock_inconsistent'))
        snap = self.snapshot_6_fields(prec, price=price, data_freshness_ok=tk_ok, now_ms=now)
        packet = {
            'plan_id': plan_id, 'plan_revision': prec['plan_revision'], 'state': prec['state'],
            'plan': prec['plan'], 'position': self.store.get_open_position(plan_id),
            'exposure_lineage_risk': self.store.get_lineage_risk_summary(prec['exposure_lineage_id']),
            'portfolio_risk_capacity': self.portfolio.risk_capacity_summary() if self.portfolio is not None else None,
            'decision_ledger': prec['decision_ledger'][-8:], 'wake_reason': reason,
            'episode_key': episode_key,
            'live_tick': tk, 'evidence_freshness': fresh,
            'latest_bulletin': self.store.latest_bulletin(),
            'staleness_snapshot': snap, 'priority': prio,
            'execution_authorized': False,
        }
        return {
            'ready': True, 'plan_id': plan_id, 'priority': prio, 'budget_id': resv['budget_id'],
            'snapshot': snap, 'packet': packet, 'price_at_dispatch': price, 'dispatched_ms': now,
            'episode_key': episode_key, 'reason': reason, 'execution_authorized': False,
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
    ) -> Dict[str, Any]:
        """Reconcile budget honestly, log LLM telemetry, validate 6-field staleness, and commit response."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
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
        tk_after = self.hub.latest_tick(prec['symbol'])
        px_after = tk_after['last'] if tk_after else price_at_dispatch
        fresh_after = self.hub.evidence_freshness(prec['symbol'], now_ms=now, decision_ms=now)
        tk_ok = bool(fresh_after.get('tick') and fresh_after['tick'].get('eligible_at_decision') is True and not fresh_after['tick'].get('clock_inconsistent'))
        now_after = int(response.get('responded_ms', now)) if isinstance(response, dict) else now
        applied = self.apply_response(
            plan_id, snapshot=snapshot, response=response, current_price=px_after, data_freshness_ok=tk_ok, now_ms=now_after,
        )
        return {
            'status': 'completed', 'priority': priority, 'budget_id': budget_id,
            'usage_basis': usage_basis, 'result': applied, 'execution_authorized': False,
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
                        l2_book=self.hub.latest_l2(prec['symbol'], now_ms=now, max_age_ms=15_000),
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
            metrics_map = {m['id']: m for m in (plan.get('metrics') or ())}
            ep_open = plan.get('entry_policy') or {}
            sz_open = plan.get('sizing_and_costs') or {}
            t_open = (sat.get('target_levels') or [None])[0]
            rem_r_open = compute_dynamic_remaining_r(
                direction=pos['direction'], current_price=price,
                invalidation_level=(pos.get('stop_level') or sat.get('invalidation_level')),
                target_level=t_open,
                round_trip_cost_bps=float(sz_open.get('assumed_taker_bps', 5.0)) * 2.0,
            )
            rlo_o, rhi_o = (float(ep_open.get('region_low', price)), float(ep_open.get('region_high', price)))
            mid_o = (rlo_o + rhi_o) / 2.0
            dist_bps_open = abs(price - mid_o) / mid_o * 10_000.0 if mid_o > 0 else 0.0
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
                            l2_book=self.hub.latest_l2(prec['symbol'], now_ms=now, max_age_ms=15_000),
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
                            sp = {'mode': mr['target'], 'offset_bps': 0.0}
                        if target_stop is None and isinstance(sp, dict):
                            mode = sp.get('mode')
                            off_bps = float(sp.get('offset_bps') or 0.0)
                            if mode == 'breakeven':
                                base_px = float(pos['entry_avg_price'])
                            elif mode == 'breakeven_plus_fees':
                                fee_pad_bps = float(sz_open.get('assumed_taker_bps', 5.0)) * 2.0 + off_bps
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
                        l2_book=self.hub.latest_l2(prec['symbol'], now_ms=now, max_age_ms=15_000),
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
                wake_candidates.append({'plan_id': pid, 'reason': 'position_management_horizon_reached', 'episode_key': 'horizon_deadline'})
            elif clocks.get('reassessment_deadline_ts') and now >= clocks['reassessment_deadline_ts']:
                wake_candidates.append({'plan_id': pid, 'reason': 'reassessment_deadline_reached', 'episode_key': 'reassess_deadline'})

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

            # Dynamic monitoring profile update (persisted without burning plan_revision!)
            new_tier = compute_profile_tier(prec['direction'] or 'long', price, rlo, rhi, has_open_position=False)
            if new_tier != prec['profile_tier']:
                self.store.update_profile_tier(pid, new_tier, ts_ms=now)
                prec['profile_tier'] = new_tier
            in_region = (rlo <= price <= rhi)
            conf_val = engine.eval_expr(plan.get('confirmation_expr'), metrics_map, view, now) if plan.get('confirmation_expr') else True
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
                        # S3-09: Working limit price stays anchored to explicit limit_price or core region,
                        # NEVER silently worsened by elastic eligibility bounds unless allow_elastic_repricing=True!
                        core_lim = float(ep['region_high'] if prec['direction'] == 'long' else ep['region_low'])
                        lim_px = float(ep['limit_price']) if ep.get('limit_price') is not None else core_lim
                        if ep.get('allow_elastic_repricing') is True and ep.get('limit_price') is None:
                            elo, ehi = entry_region_with_elastic_bounds(plan)
                            mmc = ep.get('missed_move_cancel') or {}
                            cand = ehi if prec['direction'] == 'long' else elo
                            if mmc.get('max_chase_level') is not None:
                                cand = min(cand, float(mmc['max_chase_level'])) if prec['direction'] == 'long' else max(cand, float(mmc['max_chase_level']))
                            lim_px = cand

                        wo_key = f'working_order:{prec["plan_id"]}'
                        wo = self.store.get_meta(wo_key) or {}
                        # Persist working order activation timestamp on first submission
                        if not wo.get('activated_ms'):
                            wo = {
                                'activated_ms': now,
                                'order_type': order_type,
                                'working_limit_price': lim_px,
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
                                    self.store.release_portfolio_risk(prec['plan_id'], ts_ms=now)
                                    actions.append({'plan_id': prec['plan_id'], 'action': 'stop_limit_waiting_trigger', 'stop_trigger_price': trig_px})
                                    continue
                                wo['stop_triggered_ms'] = now
                                self.store.set_meta(wo_key, wo, ts_ms=now)
                                actions.append({'plan_id': prec['plan_id'], 'action': 'stop_limit_triggered', 'stop_trigger_price': trig_px, 'triggered_ms': now})
                            effective_activation_ms = int(wo['stop_triggered_ms'])

                        if not cand_bars:
                            self.store.release_portfolio_risk(prec['plan_id'], ts_ms=now)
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
                            self.store.release_portfolio_risk(prec['plan_id'], ts_ms=now)
                            actions.append({'plan_id': prec['plan_id'], 'action': last_status, 'working_limit_price': lim_px})
                            continue
                        fill_px, is_maker, sl_model, sl_bps, f_conf = lres['fill_price'], True, 'passive_limit', 0.0, lres['fill_confidence']
                        fill_notional = notional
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
