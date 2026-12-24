"""Continuous Adaptive C05 Worker Loop & OpenBot Host Bridge (P06-A, Architecture D).

Runs a lightweight single-process event loop reusing `C05Runtime`,
`SharedEvidenceHub`, `C03BoundedClient`, `CollectorV4Reader`, and
`DailyBandwidthLedger`:

- Adaptive monitoring cadence driven by highest active `profile_tier`
  (`decision_critical` -> `active` -> `developing` -> `sentinel`).
- Targeted live native acquisition (optional Binance public `@bookTicker`
  WebSocket with measured wire-byte accounting + REST fallback via
  `C03BoundedClient`, plus on-demand L2 depth only when active/decision-critical).
- Scheduled short-lived WAL Collector V4 flow/profile refreshes (0 MB network).
- Automatic BTC/ETH rolling shock detection bumping `regime_revision` at
  detection time before any shared LLM reasoning completes.
- Strict non-blocking operation: Tier 1 deterministic stops, invalidations,
  management rules, and tick ingestion NEVER stall waiting on Tier 2/3 LLM
  consultations or overlapping handover compilations.
- Durable OpenBot host bridge (`host_requests` queue in SQLite + CLI
  `poll-requests` / `claim-request` / `host-prompt` / `submit-response` +
  optional signed webhook nudge) connecting real OpenBot host agents
  (`start_task` / `send_message`) without fabricating host invocation or
  unmeasured provider billing.

Hard structural lock: `execution_authorized=False` everywhere.
"""
from __future__ import annotations

import argparse
from collections import deque
import concurrent.futures
import copy
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
import urllib.request
import uuid

import c03_acquisition as acq
import c05_compiler as compiler
import c05_runtime as rt_mod
import c05_state_store as store_mod
import shared_evidence as se
from c05_state_store import (
    ACTIVE_PRE_ENTRY_STATES,
    C05StateError,
    OPEN_POSITION_STATES,
    TERMINAL_STATES,
)

TIER_INTERVAL_S = {
    'decision_critical': 1.5,
    'active': 5.0,
    'developing': 15.0,
    'sentinel': 30.0,
}

TIER_RANK = {'decision_critical': 0, 'active': 1, 'developing': 2, 'sentinel': 3}
BINANCE_FAPI_WS_BASE = 'wss://fstream.binance.com/stream?streams='


class BinanceBookTickerWS:
    """Optional background daemon thread streaming Binance USD-M `@bookTicker` into SharedEvidenceHub.

    Records exact received UTF-8 frame byte length into `hub.record_ws_bytes()`
    so mobile-data accounting is 100% measured (never estimated).
    """

    def __init__(self, hub: rt_mod.SharedEvidenceHub, symbols_fn: Callable[[], List[str]], *, reconnect_delay_s: float = 3.0):
        self.hub = hub
        self.symbols_fn = symbols_fn
        self.reconnect_delay_s = float(reconnect_delay_s)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.connected = False
        self.frames_received = 0
        self.bytes_received = 0
        self.last_error: Optional[str] = None
        self._active_streams: Tuple[str, ...] = ()

    def start(self) -> bool:
        try:
            import websockets  # noqa: F401
        except ImportError:
            self.last_error = 'websockets_package_not_installed'
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_thread, name='c05-binance-ws', daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)

    def _run_thread(self) -> None:
        import asyncio
        asyncio.run(self._loop())

    async def _loop(self) -> None:
        import asyncio
        import websockets

        while not self._stop.is_set():
            syms = sorted({s.lower() for s in (self.symbols_fn() or ('btcusdt', 'ethusdt'))})
            streams = tuple(f'{s}@bookTicker' for s in syms)
            url = BINANCE_FAPI_WS_BASE + '/'.join(streams)
            self._active_streams = streams
            try:
                async with websockets.connect(url, open_timeout=10, ping_interval=20, ping_timeout=15) as ws:
                    self.connected = True
                    self.last_error = None
                    while not self._stop.is_set():
                        # Reconnect cleanly if subscribed symbol set changed
                        cur_syms = sorted({s.lower() for s in (self.symbols_fn() or ('btcusdt', 'ethusdt'))})
                        if tuple(f'{s}@bookTicker' for s in cur_syms) != self._active_streams:
                            break
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        avail_ms = store_mod._now_ms()
                        raw_bytes = raw.encode('utf-8') if isinstance(raw, str) else bytes(raw)
                        self.frames_received += 1
                        self.bytes_received += len(raw_bytes)
                        self.hub.record_ws_bytes(len(raw_bytes), ts_ms=avail_ms, note='binance_ws_bookTicker')
                        msg = json.loads(raw_bytes)
                        data = msg.get('data') if isinstance(msg, dict) else None
                        if isinstance(data, dict) and data.get('s') and data.get('b') and data.get('a'):
                            bid = float(data['b'])
                            ask = float(data['a'])
                            mid = (bid + ask) / 2.0
                            obs = int(data['E']) if type(data.get('E')) is int and data['E'] > 0 else avail_ms
                            self.hub.ingest_tick(
                                str(data['s']), last=mid, bid=bid, ask=ask, mark=mid,
                                observation_ms=obs, available_ms=avail_ms,
                                source_lineage={'source': 'binance_fapi_ws', 'stream': f"{str(data['s']).lower()}@bookTicker"},
                            )
            except Exception as exc:
                self.connected = False
                self.last_error = f'{type(exc).__name__}:{str(exc)[:140]}'
                for _ in range(int(max(1, self.reconnect_delay_s * 5))):
                    if self._stop.is_set():
                        break
                    await asyncio.sleep(0.2)
            finally:
                self.connected = False


class C05WorkerLoop:
    """Non-blocking continuous Architecture D worker loop with durable OpenBot host bridge."""

    def __init__(
        self,
        runtime: rt_mod.C05Runtime,
        *,
        c05_inbox_dir: Optional[Any] = None,
        compiler_fn: Optional[Callable[[Dict[str, Any]], List[Dict[str, Any]]]] = None,
        enable_public_network: bool = False,
        enable_ws: bool = False,
        v4_refresh_interval_s: float = 60.0,
        l2_refresh_interval_s: float = 10.0,
        funding_refresh_interval_s: float = 300.0,
        shock_threshold_bps: float = 200.0,
        shock_window_ms: int = 900_000,
        shock_cooldown_ms: int = 300_000,
        webhook_url: Optional[str] = None,
        webhook_secret: Optional[str] = None,
        tier_intervals_s: Optional[Dict[str, float]] = None,
        max_bg_workers: int = 3,
    ):
        self.runtime = runtime
        self.c05_inbox_dir = Path(c05_inbox_dir).resolve() if c05_inbox_dir else None
        self.compiler_fn = compiler_fn
        self.enable_public_network = bool(enable_public_network)
        self.enable_ws = bool(enable_ws and enable_public_network)
        self.v4_refresh_interval_s = float(v4_refresh_interval_s)
        self.l2_refresh_interval_s = float(l2_refresh_interval_s)
        self.funding_refresh_interval_s = float(funding_refresh_interval_s)
        self.shock_threshold_bps = float(shock_threshold_bps)
        self.shock_window_ms = int(shock_window_ms)
        self.shock_cooldown_ms = int(shock_cooldown_ms)
        self.webhook_url = webhook_url
        self.webhook_secret = webhook_secret
        self.tier_intervals_s = {**TIER_INTERVAL_S, **(tier_intervals_s or {})}

        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(max_bg_workers)), thread_name_prefix='c05-bg')
        self._bg_lock = threading.Lock()
        self._bg_futures: Dict[str, concurrent.futures.Future] = {}
        self._bg_results: List[Dict[str, Any]] = []
        self._stop_event = threading.Event()
        self._ws_client: Optional[BinanceBookTickerWS] = None

        self._last_v4_refresh_ms: int = 0
        self._last_l2_refresh_ms: Dict[str, int] = {}
        self._last_funding_refresh_ms: int = 0
        self._last_shock_ms: int = 0
        self._bench_history: Dict[str, deque] = {'BTCUSDT': deque(maxlen=600), 'ETHUSDT': deque(maxlen=600)}
        self.ticks_executed: int = 0
        self.last_tick_summary: Optional[Dict[str, Any]] = None

    def close(self) -> None:
        self._stop_event.set()
        if self._ws_client is not None:
            self._ws_client.stop()
        self._executor.shutdown(wait=True, cancel_futures=False)

    def current_monitoring_tier(self) -> str:
        """Compute highest active monitoring tier across open positions and armed plans."""
        if self.runtime.store.list_positions(status='OPEN'):
            return 'decision_critical'
        plans = self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES)
        if not plans:
            return 'sentinel'
        best = min(plans, key=lambda p: TIER_RANK.get(p.get('profile_tier', 'sentinel'), 99))
        return best.get('profile_tier') or 'sentinel'

    def current_tick_interval_s(self) -> float:
        return float(self.tier_intervals_s.get(self.current_monitoring_tier(), 15.0))

    def _notify_webhook(self, req: Dict[str, Any], *, delivery_id: Optional[str] = None, now_s: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Signed webhook nudge matching OpenBot's exact webhook-routine HMAC contract.

        Headers:
          - `x-openbot-timestamp`: Unix seconds (within 300s of host clock)
          - `x-openbot-delivery-id`: unique ID per event (letter/digit first)
          - `x-openbot-signature`: `sha256=<HMAC-SHA256("<ts>.<delivery_id>.<body_bytes>")>`
        Never blocks Tier 1 execution and never logs the signing secret.
        """
        if not self.webhook_url:
            return None
        ts_s = int(time.time()) if now_s is None else int(now_s)
        occ_iso = datetime.fromtimestamp(ts_s, tz=timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
        did = delivery_id or f"c05-{req['request_id']}-{uuid.uuid4().hex[:8]}"
        body_obj = {
            'type': f"c05.{req['kind']}",
            'occurredAt': occ_iso,
            'data': {
                'request_id': req['request_id'],
                'kind': req['kind'],
                'priority': req['priority'],
                'plan_id': req.get('plan_id'),
                'bundle_id': req.get('bundle_id'),
                'db_path': str(self.runtime.store.path),
                'deadline_ms': req.get('deadline_ms'),
                'attempt_count': int(req.get('attempt_count') or 0),
                'execution_authorized': False,
            },
        }
        payload = json.dumps(body_obj, separators=(',', ':')).encode('utf-8')
        headers = {
            'Content-Type': 'application/json',
            'x-openbot-timestamp': str(ts_s),
            'x-openbot-delivery-id': did,
        }
        if self.webhook_secret:
            msg = f'{ts_s}.{did}.'.encode('utf-8') + payload
            sig = hmac.new(self.webhook_secret.encode('utf-8'), msg, hashlib.sha256).hexdigest()
            headers['x-openbot-signature'] = f'sha256={sig}'
        try:
            r = urllib.request.Request(self.webhook_url, data=payload, headers=headers, method='POST')
            with urllib.request.urlopen(r, timeout=5.0) as resp:
                return {'delivered': 200 <= resp.status < 300, 'status': resp.status, 'delivery_id': did}
        except Exception as exc:
            return {'delivered': False, 'error': f'{type(exc).__name__}:{str(exc)[:120]}', 'delivery_id': did}

    def _dispatch_webhook(self, req: Dict[str, Any], *, now_ms: Optional[int] = None) -> None:
        """Send webhook nudge off the Tier 1 thread and persist delivery status for retry recovery."""
        def _send():
            res = self._notify_webhook(req)
            if isinstance(res, dict):
                self.runtime.store.record_webhook_result(
                    req['request_id'],
                    delivered=bool(res.get('delivered')),
                    error=res.get('error'),
                    ts_ms=now_ms,
                )
        self._executor.submit(_send)

    # --- Host Request Queue Producers (Non-blocking!) ---
    def enqueue_handover_for_host(self, handover_path: Any, *, c05_decision_ms: Optional[int] = None, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Enqueue a C04->C05 handover for real OpenBot host compilation (never marks consumed prematurely!)."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        ho = json.loads(Path(handover_path).read_text(encoding='utf-8'))
        if ho.get('schema') != 'openbot-c05-wp2-handover-v1' or ho.get('execution_authorized') is not False:
            raise C05StateError('invalid or unauthorized c05 handover file')
        bid = ho['bundle_id']
        # Skip if already durably consumed in SQLite
        with self.runtime.store._ro() as conn:
            row = conn.execute("SELECT status FROM handover_intake WHERE bundle_id=?", (bid,)).fetchone()
            if row is not None and row['status'] == 'CONSUMED':
                return {'status': 'duplicate_ignored', 'bundle_id': bid, 'execution_authorized': False}
        surviving = [
            {'plan_id': p['plan_id'], 'symbol': p['symbol'], 'direction': p['direction'], 'state': p['state'], 'cluster_id': p['cluster_id']}
            for p in self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)
        ]
        batches = compiler.plan_compilation_batches(
            ho, shared_regime_context=self.runtime.store.latest_bulletin() or {},
            surviving_plans_summary=surviving,
        )
        dec_ms = max(now, int(ho['decision_ms'])) if c05_decision_ms is None else int(c05_decision_ms)
        packet = {
            'handover': ho,
            'batches': batches,
            'c05_decision_ms': dec_ms,
            'surviving_plans_summary': surviving,
            'portfolio_risk_capacity': self.runtime.portfolio.risk_capacity_summary(),
            'execution_authorized': False,
        }
        enq = self.runtime.store.enqueue_host_request(
            kind='c05_compile', bundle_id=bid, priority='P1', packet=packet, deadline_ms=now + 600_000, ts_ms=now,
        )
        if enq['enqueued'] and self.webhook_url:
            self._dispatch_webhook(enq['request'], now_ms=now)
        return {'status': 'enqueued' if enq['enqueued'] else 'already_pending', 'request_id': enq['request']['request_id'], 'bundle_id': bid, 'batch_count': len(batches), 'execution_authorized': False}

    def enqueue_tier2_for_host(
        self,
        *,
        shock_summary: str,
        btc_move_bps: float,
        eth_move_bps: float,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Register shock at DETECTION time (bumping regime_revision immediately), then enqueue Tier 2 host request."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        regime_rev = self.runtime.store.register_market_shock(shock_summary, detected_ms=now)
        active = self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)
        packet = {
            'regime_revision': regime_rev,
            'detected_ms': now,
            'shock_summary': shock_summary,
            'btc_move_bps': round(float(btc_move_bps), 3),
            'eth_move_bps': round(float(eth_move_bps), 3),
            'active_plans': [
                {'plan_id': p['plan_id'], 'symbol': p['symbol'], 'direction': p['direction'], 'state': p['state'], 'dependency': p['dependency']}
                for p in active
            ],
            'portfolio_risk_capacity': self.runtime.portfolio.risk_capacity_summary(),
            'execution_authorized': False,
        }
        enq = self.runtime.store.enqueue_host_request(
            kind='tier2_shock', bundle_id=f'shock-rev-{regime_rev}', priority='P1',
            packet=packet, deadline_ms=now + 300_000, ts_ms=now,
        )
        if enq['enqueued'] and self.webhook_url:
            self._dispatch_webhook(enq['request'], now_ms=now)
        return {'status': 'enqueued', 'regime_revision': regime_rev, 'request_id': enq['request']['request_id'], 'execution_authorized': False}

    def enqueue_tier3_for_host(
        self,
        plan_id: str,
        *,
        reason: str,
        episode_key: str,
        est_tokens: int = 2000,
        est_usd: float = 0.02,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Reserve budget, snapshot 6 staleness fields, and durably enqueue a Tier 3 host request (zero Tier 1 stall)."""
        prep = self.runtime.tier3.prepare_async_consultation(
            plan_id, reason=reason, episode_key=episode_key, est_tokens=est_tokens, est_usd=est_usd, now_ms=now_ms,
        )
        if not prep.get('ready'):
            return prep
        enq = self.runtime.store.enqueue_host_request(
            kind='tier3_consult', plan_id=plan_id, budget_id=prep['budget_id'], priority=prep['priority'],
            staleness_snapshot=prep['snapshot'], packet=prep['packet'],
            deadline_ms=prep['snapshot']['deadline_ms'], ts_ms=prep['dispatched_ms'],
        )
        if not enq['enqueued']:
            # Duplicate active request -> release redundant budget reservation cleanly
            self.runtime.store.reconcile_consultation_budget(prep['budget_id'], billed=False)
            return {'status': 'duplicate_in_flight', 'request_id': enq['request']['request_id'], 'execution_authorized': False}
        if self.webhook_url:
            self._dispatch_webhook(enq['request'], now_ms=prep['dispatched_ms'])
        return {
            'status': 'enqueued', 'request_id': enq['request']['request_id'],
            'priority': prep['priority'], 'budget_id': prep['budget_id'], 'execution_authorized': False,
        }

    # --- Host Response Submission (Real OpenBot Host -> Validated C05 Commit!) ---
    def submit_host_response(
        self,
        request_id: str,
        response: Dict[str, Any],
        *,
        usage: Optional[Dict[str, Any]] = None,
        host_meta: Optional[Dict[str, Any]] = None,
        expected_claim_epoch: Optional[int] = None,
        now_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Validate and commit a real OpenBot host response for c05_compile, tier2_shock, or tier3_consult."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        req = self.runtime.store.get_host_request(request_id)
        if req is None:
            raise C05StateError(f'unknown host_request: {request_id}')
        if req['status'] not in ('pending', 'claimed'):
            return {'status': 'already_finalized', 'request_status': req['status'], 'request_id': request_id, 'execution_authorized': False}
        if expected_claim_epoch is not None and int(req['claim_epoch']) != int(expected_claim_epoch):
            return {
                'status': 'stale_claim_rejected',
                'request_id': request_id,
                'expected_claim_epoch': int(expected_claim_epoch),
                'actual_claim_epoch': int(req['claim_epoch']),
                'execution_authorized': False,
            }
        lat_ms = float(now - int(req['claimed_ms'] or req['created_ms']))
        kind = req['kind']
        pkt = req['packet']
        u = usage or {}
        model = (host_meta or {}).get('model') or u.get('model')
        out_bytes = len(json.dumps(response, ensure_ascii=False).encode('utf-8'))

        if kind == 'c05_compile':
            ho = pkt['handover']
            raw_plans = response.get('plans') if isinstance(response, dict) else response
            if not isinstance(raw_plans, list):
                self.runtime.store.fail_host_request(request_id, error='response must contain plans list', ts_ms=now)
                raise C05StateError('c05_compile response must contain a plans list')
            by_oid = {}
            for p in raw_plans:
                if isinstance(p, dict) and p.get('opportunity_id'):
                    by_oid.setdefault(p['opportunity_id'], []).append(p)

            def _from_host(batch):
                out = []
                for o in batch['opportunities']:
                    out.extend(by_oid.get(o['opportunity_id'], []))
                return out

            res = self.runtime.ingest_handover(
                ho, compiler_fn=_from_host, c05_decision_ms=int(pkt['c05_decision_ms']), ts_ms=now,
            )
            if self.runtime.hub.bandwidth_ledger is not None:
                try:
                    self.runtime.hub.bandwidth_ledger.record_llm_call(
                        'c05_compile', f"compile:{ho['bundle_id']}", model=model,
                        prompt_tokens=u.get('prompt_tokens'), completion_tokens=u.get('completion_tokens'),
                        latency_ms=lat_ms, estimated_usd=u.get('actual_usd'), run_id=ho['bundle_id'],
                        output_bytes=out_bytes, ts_ms=now,
                    )
                except Exception:
                    pass
            if res.get('status') not in ('consumed', 'duplicate_ignored'):
                self.runtime.store.fail_host_request(request_id, error=f"compile_validation_failed:{res.get('rejected_plans')}", ts_ms=now)
                return {'status': 'validation_failed', 'request_id': request_id, 'compile_result': res, 'execution_authorized': False}
            self.runtime.store.complete_host_request(
                request_id, response=response, usage=usage, host_meta=host_meta,
                expected_claim_epoch=expected_claim_epoch, ts_ms=now,
            )
            return {
            'status': 'committed', 'kind': kind, 'request_id': request_id,
            'compile_result': res, 'shared_c05_thread': self.runtime.store.update_c05_thread_state(increment_turns=True, ts_ms=now),
            'execution_authorized': False,
        }

        if kind == 'tier2_shock':
            regime_rev = int(pkt['regime_revision'])
            active = self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES | OPEN_POSITION_STATES)
            dep_by_id = {p['plan_id']: p['dependency'] for p in active}
            routing = response.get('per_plan_routing') or {}
            routed_tier3: List[str] = []
            for pid, act in routing.items():
                if pid not in dep_by_id:
                    continue
                if act == 'trigger_tier3_reassessment':
                    dep = dep_by_id[pid]
                    is_idio = (dep.get('btc_sensitivity') == 'low_idiosyncratic' and dep.get('eth_sensitivity') == 'low_idiosyncratic')
                    if not is_idio or response.get('override_idiosyncratic_reason'):
                        routed_tier3.append(pid)
            bulletin = {
                'regime_revision': regime_rev,
                'detected_ms': pkt['detected_ms'],
                'what_changed': response.get('what_changed') or pkt['shock_summary'],
                'why_it_matters': response.get('why_it_matters') or '',
                'affected_dependencies': response.get('affected_dependencies') or [],
                'per_plan_routing': routing,
                'routed_tier3_plan_ids': sorted(routed_tier3),
            }
            self.runtime.store.publish_market_bulletin(regime_rev, bulletin, published_ms=now)
            if self.runtime.hub.bandwidth_ledger is not None:
                try:
                    self.runtime.hub.bandwidth_ledger.record_llm_call(
                        'c05_tier2', f'shock:{regime_rev}', model=model,
                        prompt_tokens=u.get('prompt_tokens'), completion_tokens=u.get('completion_tokens'),
                        latency_ms=lat_ms, estimated_usd=u.get('actual_usd'), run_id=f'shock:{regime_rev}',
                        output_bytes=out_bytes, ts_ms=now,
                    )
                except Exception:
                    pass
            enqueued_t3 = []
            for pid in sorted(routed_tier3):
                enqueued_t3.append(self.enqueue_tier3_for_host(
                    pid, reason='tier2_routed', episode_key=f'shock:{regime_rev}', now_ms=now,
                ))
            self.runtime.store.complete_host_request(
                request_id, response=response, usage=usage, host_meta=host_meta,
                expected_claim_epoch=expected_claim_epoch, ts_ms=now,
            )
            return {
                'status': 'committed', 'kind': kind, 'request_id': request_id,
                'bulletin': bulletin, 'enqueued_tier3': enqueued_t3,
                'shared_c05_thread': self.runtime.store.update_c05_thread_state(increment_turns=True, ts_ms=now),
                'execution_authorized': False,
            }

        if kind == 'tier3_consult':
            merged_resp = dict(response)
            if u.get('actual_tokens') is not None:
                merged_resp.setdefault('actual_tokens', u['actual_tokens'])
            if u.get('actual_usd') is not None:
                merged_resp.setdefault('actual_usd', u['actual_usd'])
            if u.get('prompt_tokens') is not None:
                merged_resp.setdefault('prompt_tokens', u['prompt_tokens'])
            if u.get('completion_tokens') is not None:
                merged_resp.setdefault('completion_tokens', u['completion_tokens'])
            res = self.runtime.tier3.commit_async_consultation(
                plan_id=req['plan_id'],
                budget_id=req['budget_id'],
                snapshot=req['staleness_snapshot'],
                response=merged_resp,
                episode_key=pkt.get('episode_key') or 'host_bridge',
                reason=pkt.get('wake_reason') or 'tier3_host',
                priority=req['priority'],
                dispatched_ms=req['created_ms'],
                price_at_dispatch=(pkt.get('live_tick') or {}).get('last'),
                latency_ms=lat_ms,
                model=model,
                now_ms=now,
            )
            self.runtime.store.complete_host_request(
                request_id, response=response, usage=usage, host_meta=host_meta,
                expected_claim_epoch=expected_claim_epoch, ts_ms=now,
            )
            return {
                'status': 'committed', 'kind': kind, 'request_id': request_id,
                'consultation_result': res,
                'shared_c05_thread': self.runtime.store.update_c05_thread_state(increment_turns=True, ts_ms=now),
                'execution_authorized': False,
            }

        raise C05StateError(f'unhandled request kind: {kind}')

    # --- Non-blocking Async Dispatch Helpers ---
    def _dispatch_bg(self, key: str, fn: Callable[[], Dict[str, Any]]) -> bool:
        with self._bg_lock:
            existing = self._bg_futures.get(key)
            if existing is not None and not existing.done():
                return False
            fut = self._executor.submit(fn)
            self._bg_futures[key] = fut

            def _done(f: concurrent.futures.Future):
                try:
                    res = f.result()
                except Exception as exc:
                    res = {'bg_key': key, 'error': f'{type(exc).__name__}:{str(exc)[:180]}'}
                with self._bg_lock:
                    self._bg_results.append({'bg_key': key, 'result': res, 'completed_ms': store_mod._now_ms()})
                    if len(self._bg_results) > 128:
                        self._bg_results = self._bg_results[-128:]

            fut.add_done_callback(_done)
            return True

    def drain_bg_results(self) -> List[Dict[str, Any]]:
        with self._bg_lock:
            out = list(self._bg_results)
            self._bg_results.clear()
            return out

    def pending_bg_keys(self) -> List[str]:
        with self._bg_lock:
            return sorted(k for k, f in self._bg_futures.items() if not f.done())

    def _scan_inbox(self, now_ms: int) -> List[Dict[str, Any]]:
        """Non-blocking scan of `c05_inbox_dir` for new authoritative C04->C05 handovers."""
        if self.c05_inbox_dir is None or not self.c05_inbox_dir.is_dir():
            return []
        events: List[Dict[str, Any]] = []
        for fp in sorted(self.c05_inbox_dir.glob('*.json')):
            try:
                ho = json.loads(fp.read_text(encoding='utf-8'))
            except Exception:
                continue
            if not isinstance(ho, dict) or ho.get('schema') != 'openbot-c05-wp2-handover-v1':
                continue
            bid = ho.get('bundle_id')
            if not bid:
                continue
            with self.runtime.store._ro() as conn:
                row = conn.execute('SELECT status FROM handover_intake WHERE bundle_id=?', (bid,)).fetchone()
                if row is not None and row['status'] == 'CONSUMED':
                    continue
            if callable(self.compiler_fn):
                dispatched = self._dispatch_bg(
                    f'compile:{bid}',
                    lambda _ho=ho, _now=now_ms: self.runtime.ingest_handover(
                        _ho, compiler_fn=self.compiler_fn, c05_decision_ms=max(_now, int(_ho['decision_ms'])), ts_ms=_now,
                    ),
                )
                if dispatched:
                    events.append({'action': 'bg_compile_dispatched', 'bundle_id': bid})
            else:
                enq = self.enqueue_handover_for_host(fp, c05_decision_ms=max(now_ms, int(ho['decision_ms'])), now_ms=now_ms)
                if enq.get('status') == 'enqueued':
                    events.append({'action': 'host_compile_enqueued', 'bundle_id': bid, 'request_id': enq['request_id']})
        return events

    def _check_benchmark_shock(self, now_ms: int) -> Optional[Dict[str, Any]]:
        """Track rolling BTC/ETH price history and detect material market shocks automatically."""
        moves: Dict[str, float] = {}
        for sym in ('BTCUSDT', 'ETHUSDT'):
            tk = self.runtime.hub.latest_tick(sym)
            if tk is None:
                continue
            hist = self._bench_history[sym]
            hist.append((int(tk['observation_end_ms']), float(tk['last'])))
            while hist and (now_ms - hist[0][0]) > self.shock_window_ms:
                hist.popleft()
            if len(hist) >= 2 and hist[0][1] > 0:
                moves[sym] = (hist[-1][1] - hist[0][1]) / hist[0][1] * 10_000.0
        btc_bps = moves.get('BTCUSDT', 0.0)
        eth_bps = moves.get('ETHUSDT', 0.0)
        if max(abs(btc_bps), abs(eth_bps)) < self.shock_threshold_bps:
            return None
        if (now_ms - self._last_shock_ms) < self.shock_cooldown_ms:
            return None
        self._last_shock_ms = now_ms
        summary = f'Benchmark move detected: BTC {btc_bps:+.1f} bps, ETH {eth_bps:+.1f} bps'
        if callable(self.runtime.tier2.shared_llm_fn):
            # Register shock immediately on main thread (detection time!), run shared LLM in background!
            self._dispatch_bg(
                f'tier2:{now_ms}',
                lambda: self.runtime.handle_market_shock(
                    shock_summary=summary, btc_move_bps=btc_bps, eth_move_bps=eth_bps,
                    deterministic_rules_suffice=False, auto_route_tier3=True, now_ms=now_ms,
                ),
            )
            return {'detected': True, 'mode': 'bg_callback', 'btc_move_bps': btc_bps, 'eth_move_bps': eth_bps}
        enq = self.enqueue_tier2_for_host(
            shock_summary=summary, btc_move_bps=btc_bps, eth_move_bps=eth_bps, now_ms=now_ms,
        )
        return {'detected': True, 'mode': 'host_queue', **enq, 'btc_move_bps': btc_bps, 'eth_move_bps': eth_bps}

    def run_once(self, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """Execute one complete non-blocking operational cycle."""
        now = store_mod._now_ms() if now_ms is None else int(now_ms)
        syms = self.runtime.hub.subscribed_symbols(self.runtime.store)

        # 1. Targeted live acquisition (native REST fallback if no fresh WS tick, + on-demand L2 for critical symbols)
        acq_info: Dict[str, Any] = {'polled_symbols': [], 'l2_refreshed': [], 'v4_refreshed': []}
        if self.enable_public_network and self.runtime.hub.native_client is not None:
            need_rest = []
            for s in syms:
                tk = self.runtime.hub.latest_tick(s)
                if tk is None or (now - int(tk['available_ms'])) > int(self.current_tick_interval_s() * 1500):
                    need_rest.append(s)
            if need_rest:
                include_fund = (now - self._last_funding_refresh_ms) >= int(self.funding_refresh_interval_s * 1000)
                poll = self.runtime.hub.poll_native_ticks(need_rest, include_funding=include_fund, now_ms=now)
                acq_info['polled_symbols'] = poll.get('updated') or []
                if include_fund and poll.get('updated'):
                    self._last_funding_refresh_ms = now
            # Targeted L2 ONLY for open positions or active/decision_critical plans (preserves mobile data)
            crit_syms = {p['symbol'] for p in self.runtime.store.list_positions(status='OPEN')}
            for p in self.runtime.store.list_plans(states=ACTIVE_PRE_ENTRY_STATES):
                if p.get('profile_tier') in ('active', 'decision_critical'):
                    crit_syms.add(p['symbol'])
            for s in sorted(crit_syms):
                if (now - self._last_l2_refresh_ms.get(s, 0)) >= int(self.l2_refresh_interval_s * 1000):
                    if self.runtime.hub.fetch_native_l2(s, limit=50, now_ms=now) is not None:
                        self._last_l2_refresh_ms[s] = now
                        acq_info['l2_refreshed'].append(s)

        # 2. Scheduled short-lived Collector V4 WAL refresh (0 MB network)
        if self.runtime.hub.collector_v4_path is not None and (now - self._last_v4_refresh_ms) >= int(self.v4_refresh_interval_s * 1000):
            for s in syms:
                ref = self.runtime.hub.refresh_v4_symbol(s, now_ms=now)
                if ref.get('flow') or ref.get('profile'):
                    acq_info['v4_refreshed'].append(s)
            self._last_v4_refresh_ms = now

        # 3. Recover interrupted stale claims, retry failed webhooks for pending requests, then expire past-deadline requests
        requeued_claims = self.runtime.store.requeue_stale_claims(lease_timeout_ms=300_000, now_ms=now)
        retried_webhooks: List[str] = []
        if self.webhook_url:
            for rq in requeued_claims:
                self._dispatch_webhook(rq, now_ms=now)
                retried_webhooks.append(rq['request_id'])
            for pending_rq in self.runtime.store.list_pending_webhook_retries(retry_after_ms=60_000, max_attempts=5, now_ms=now):
                if pending_rq['request_id'] not in retried_webhooks:
                    self._dispatch_webhook(pending_rq, now_ms=now)
                    retried_webhooks.append(pending_rq['request_id'])
        expired_reqs = self.runtime.store.expire_stale_host_requests(now_ms=now)
        expired_fallbacks = []
        for er in expired_reqs:
            if er.get('budget_id'):
                self.runtime.store.reconcile_consultation_budget(er['budget_id'], billed=False)
            if er['kind'] == 'tier3_consult' and er.get('plan_id'):
                prec = self.runtime.store.get_plan(er['plan_id'])
                if prec and prec['state'] not in TERMINAL_STATES:
                    tk = self.runtime.hub.latest_tick(prec['symbol'])
                    fb = self.runtime.tier3._execute_fallback(prec, price=(tk['last'] if tk else None), reason='host_request_expired', now_ms=now)
                    expired_fallbacks.append({'request_id': er['request_id'], 'plan_id': er['plan_id'], 'fallback': fb})

        # 4. Run Tier 1 deterministic step (ALWAYS non-blocking!)
        t1 = self.runtime.step_tick(now_ms=now, auto_consult_wakes=False)

        # 5. Dispatch any Tier 3 wakes non-blockingly (background thread OR durable host_requests queue)
        dispatched_wakes = []
        for wk in t1.get('wake_candidates') or ():
            pid = wk['plan_id']
            if callable(self.runtime.tier3.tier3_llm_fn):
                ok = self._dispatch_bg(
                    f'tier3:{pid}',
                    lambda _pid=pid, _wk=wk, _now=now: self.runtime.tier3.consult(
                        _pid, reason=_wk['reason'], episode_key=_wk['episode_key'], now_ms=_now,
                    ),
                )
                dispatched_wakes.append({'plan_id': pid, 'mode': 'bg_callback', 'dispatched': ok})
            else:
                enq = self.enqueue_tier3_for_host(pid, reason=wk['reason'], episode_key=wk['episode_key'], now_ms=now)
                dispatched_wakes.append({'plan_id': pid, 'mode': 'host_queue', **enq})

        # 6. Check automatic BTC/ETH shock detection
        shock = self._check_benchmark_shock(now)

        # 7. Scan inbox for overlapping C04->C05 handovers (never interrupts surviving plans/positions!)
        inbox_events = self._scan_inbox(now)

        self.ticks_executed += 1
        summary = {
            'now_ms': now,
            'tick_number': self.ticks_executed,
            'monitoring_tier': self.current_monitoring_tier(),
            'next_interval_s': self.current_tick_interval_s(),
            'acquisition': acq_info,
            'tier1_actions': t1.get('actions') or [],
            'dispatched_wakes': dispatched_wakes,
            'shock_event': shock,
            'inbox_events': inbox_events,
            'requeued_claims': [r['request_id'] for r in requeued_claims],
            'retried_webhooks': retried_webhooks,
            'expired_fallbacks': expired_fallbacks,
            'pending_bg_keys': self.pending_bg_keys(),
            'execution_authorized': False,
        }
        self.last_tick_summary = summary
        return summary

    def run_continuous(self, *, max_ticks: Optional[int] = None, duration_s: Optional[float] = None) -> Dict[str, Any]:
        """Run the adaptive continuous worker loop until stopped, `max_ticks`, or `duration_s`."""
        self._stop_event.clear()
        if self.enable_ws:
            self._ws_client = BinanceBookTickerWS(
                self.runtime.hub, lambda: self.runtime.hub.subscribed_symbols(self.runtime.store),
            )
            self._ws_client.start()
        t0 = time.monotonic()
        history: List[Dict[str, Any]] = []
        try:
            while not self._stop_event.is_set():
                step = self.run_once()
                history.append(step)
                if max_ticks is not None and self.ticks_executed >= max_ticks:
                    break
                if duration_s is not None and (time.monotonic() - t0) >= duration_s:
                    break
                sleep_s = self.current_tick_interval_s()
                if duration_s is not None:
                    rem = max(0.0, duration_s - (time.monotonic() - t0))
                    sleep_s = min(sleep_s, rem)
                if sleep_s > 0:
                    self._stop_event.wait(timeout=sleep_s)
        finally:
            if self._ws_client is not None:
                self._ws_client.stop()
        return {
            'ticks_executed': self.ticks_executed,
            'elapsed_s': round(time.monotonic() - t0, 3),
            'ws_frames_received': self._ws_client.frames_received if self._ws_client else 0,
            'ws_bytes_received': self._ws_client.bytes_received if self._ws_client else 0,
            'ws_last_error': self._ws_client.last_error if self._ws_client else None,
            'last_tick': history[-1] if history else None,
            'runtime_status': self.runtime.status(),
            'bandwidth_24h': self.runtime.hub.shared_bandwidth_summary(),
            'budget_24h': self.runtime.store.budget_summary_24h(),
            'pending_host_requests': len(self.runtime.store.list_host_requests(statuses=('pending', 'claimed'))),
            'execution_authorized': False,
        }


def render_host_prompt(req: Dict[str, Any]) -> str:
    """Render a compact, strict-JSON prompt for a real OpenBot host agent (`start_task` or `send_message`)."""
    kind = req['kind']
    pkt = req['packet']
    if kind == 'c05_compile':
        return (
            "You are performing C05 Architecture D Strategy Compilation (`openbot-c05-plan-v2`, `execution_authorized=false`).\n"
            "Return ONLY a single valid JSON object: `{\"plans\": [ ... ]}` with one individualized `openbot-c05-plan-v2` object per opportunity "
            "(dispositions: `prepare`, `monitor_only`, `suspend`, or `reject`; three independent clocks > `c05_decision_ms`; "
            "explicit `entry_policy`, `stops_and_targets`, `sizing_and_costs` with `fee_source=\"assumed_config\"` & `verified_account_fees=null`, "
            "`market_dependency_profile`, Kleene 3-valued `metrics`/`confirmation_expr`/`invalidation_expr`/`management_rules` "
            "(every executable rule `PARTIAL_EXIT`, `MOVE_PROTECTION`, `REDUCE`, `EXIT`, `TIME_STOP` MUST include a structured `when` AST expression, never free-text `trigger` alone; use canonical decimal strings without trailing `.0`), "
            "`worker_autonomy`, `wake_triggers` with `adaptive_cooldown_ms`, `fallback_behavior`, and `execution_authorized=false`).\n\n"
            f"REQUEST_ID: {req['request_id']}\n"
            f"INPUT_PACKET_JSON:\n{json.dumps(pkt, indent=2, ensure_ascii=False)}"
        )
    if kind == 'tier2_shock':
        return (
            "You are performing C05 Tier 2 Shared Market Sentinel reasoning (`execution_authorized=false`).\n"
            "Evaluate the detected benchmark shock and return ONLY a single valid JSON `MarketRegimeBulletin` object:\n"
            "`{\"what_changed\": str, \"why_it_matters\": str, \"affected_dependencies\": [str], "
            "\"per_plan_routing\": {\"<plan_id>\": \"no_action\"|\"context_update_only\"|\"trigger_tier3_reassessment\"|\"authorized_deterministic_action\"}}`.\n"
            "Route `trigger_tier3_reassessment` ONLY to plans whose dependency profile is genuinely impacted; never blanket-wake `low_idiosyncratic` plans without explicit justification.\n\n"
            f"REQUEST_ID: {req['request_id']}\n"
            f"INPUT_PACKET_JSON:\n{json.dumps(pkt, indent=2, ensure_ascii=False)}"
        )
    return (
        "You are performing C05 Tier 3 Scoped Strategy Consultation (`execution_authorized=false`).\n"
        "Reason strictly on the supplied plan, position, evidence freshness, live tick, and market bulletin. "
        "Return ONLY a single valid JSON object with one authorized `action` from: "
        "`continue`, `confirm_qualitative`, `revise_plan`, `suspend`, `resume`, `cancel`, `shadow_manage_action`, `request_evidence`, `fork_new_plan`, "
        "plus a concise `reason` string (and required fields for that action, e.g. `verdict` for `confirm_qualitative`, `updates` for `revise_plan`, `manage_action` for `shadow_manage_action`).\n"
        "Do NOT call external tools or emit prose outside the JSON object.\n\n"
        f"REQUEST_ID: {req['request_id']}\n"
        f"INPUT_PACKET_JSON:\n{json.dumps(pkt, indent=2, ensure_ascii=False)}"
    )


def _load_webhook_secret(args: argparse.Namespace) -> Optional[str]:
    sf = getattr(args, 'webhook_secret_file', None)
    if sf:
        p = Path(sf)
        if p.is_file():
            return p.read_text(encoding='utf-8').strip() or None
    env_name = getattr(args, 'webhook_secret_env', None) or 'C05_WEBHOOK_SECRET'
    val = os.environ.get(env_name, '').strip()
    return val or None


def _build_worker_from_args(args: argparse.Namespace) -> C05WorkerLoop:
    native_client = None
    if getattr(args, 'enable_public_network', False):
        ledger_p = Path(args.db).resolve().parent / 'c05_native_ledger.json'
        native_client = acq.public_client(
            max_attempts=2000, weight_cap=600, ledger_path=ledger_p, run_id='c05-worker-live',
        )
    runtime = rt_mod.C05Runtime(
        args.db,
        collector_v4_path=getattr(args, 'collector_v4', None),
        native_client=native_client,
        bandwidth_ledger_path=getattr(args, 'bandwidth_ledger', None),
    )
    return C05WorkerLoop(
        runtime,
        c05_inbox_dir=getattr(args, 'c05_inbox', None),
        enable_public_network=bool(getattr(args, 'enable_public_network', False)),
        enable_ws=bool(getattr(args, 'enable_ws', False)),
        v4_refresh_interval_s=float(getattr(args, 'v4_refresh_s', 60.0)),
        webhook_url=getattr(args, 'webhook_url', None),
        webhook_secret=_load_webhook_secret(args),
    )


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description='OpenBot C05 Architecture D Continuous Worker & Host Bridge')
    sub = p.add_subparsers(dest='cmd', required=True)

    sp_run = sub.add_parser('run', help='Run continuous C05 worker loop')
    sp_run.add_argument('--db', required=True)
    sp_run.add_argument('--collector-v4')
    sp_run.add_argument('--bandwidth-ledger')
    sp_run.add_argument('--c05-inbox')
    sp_run.add_argument('--enable-public-network', action='store_true')
    sp_run.add_argument('--enable-ws', action='store_true')
    sp_run.add_argument('--v4-refresh-s', type=float, default=60.0)
    sp_run.add_argument('--webhook-url')
    sp_run.add_argument('--webhook-secret-env', default='C05_WEBHOOK_SECRET')
    sp_run.add_argument('--webhook-secret-file')
    sp_run.add_argument('--max-ticks', type=int)
    sp_run.add_argument('--duration-s', type=float)

    sp_st = sub.add_parser('status', help='Show runtime, bandwidth, budget, and pending host requests')
    sp_st.add_argument('--db', required=True)
    sp_st.add_argument('--collector-v4')
    sp_st.add_argument('--bandwidth-ledger')

    sp_enq = sub.add_parser('enqueue-handover', help='Enqueue a C04->C05 handover for host compilation')
    sp_enq.add_argument('--db', required=True)
    sp_enq.add_argument('--handover', required=True)

    sp_poll = sub.add_parser('poll-requests', help='List pending/claimed OpenBot host LLM requests')
    sp_poll.add_argument('--db', required=True)
    sp_poll.add_argument('--status', default='pending')
    sp_poll.add_argument('--kind')

    sp_claim = sub.add_parser('claim-request', help='Claim a pending host request for an OpenBot agent')
    sp_claim.add_argument('--db', required=True)
    sp_claim.add_argument('--request-id', required=True)
    sp_claim.add_argument('--claimant', required=True)

    sp_pr = sub.add_parser('host-prompt', help='Render standalone JSON prompt for a host request')
    sp_pr.add_argument('--db', required=True)
    sp_pr.add_argument('--request-id', required=True)

    sp_rq = sub.add_parser('requeue-stale-claims', help='Recover interrupted claimed requests back to pending')
    sp_rq.add_argument('--db', required=True)
    sp_rq.add_argument('--lease-timeout-s', type=float, default=300.0)

    sp_ts = sub.add_parser('thread-status', help='Show single-agent (Jackal) shared C05 thread state')
    sp_ts.add_argument('--db', required=True)

    sp_st_th = sub.add_parser('set-thread', help='Bind or rotate the single shared Jackal C05 thread')
    sp_st_th.add_argument('--db', required=True)
    sp_st_th.add_argument('--thread-id')
    sp_st_th.add_argument('--agent-id')
    sp_st_th.add_argument('--agent-name')
    sp_st_th.add_argument('--rotate-reason')
    sp_st_th.add_argument('--compact-after-turns', type=int)

    sp_sub = sub.add_parser('submit-response', help='Validate and commit a host LLM JSON response')
    sp_sub.add_argument('--db', required=True)
    sp_sub.add_argument('--request-id', required=True)
    sp_sub.add_argument('--response-file', required=True)
    sp_sub.add_argument('--bandwidth-ledger')
    sp_sub.add_argument('--model')
    sp_sub.add_argument('--claimant')
    sp_sub.add_argument('--claim-epoch', type=int)

    a = p.parse_args(argv)
    worker = _build_worker_from_args(a)
    try:
        if a.cmd == 'run':
            out = worker.run_continuous(max_ticks=a.max_ticks, duration_s=a.duration_s)
        elif a.cmd == 'status':
            out = {
                'runtime': worker.runtime.status(),
                'monitoring_tier': worker.current_monitoring_tier(),
                'budget_24h': worker.runtime.store.budget_summary_24h(),
                'bandwidth_24h': worker.runtime.hub.shared_bandwidth_summary(),
                'pending_host_requests': worker.runtime.store.list_host_requests(statuses=('pending', 'claimed')),
                'execution_authorized': False,
            }
        elif a.cmd == 'enqueue-handover':
            out = worker.enqueue_handover_for_host(a.handover)
        elif a.cmd == 'poll-requests':
            statuses = [s.strip() for s in a.status.split(',') if s.strip()]
            reqs = worker.runtime.store.list_host_requests(statuses=statuses, kind=a.kind)
            out = {'count': len(reqs), 'requests': reqs, 'shared_c05_thread': worker.runtime.store.get_c05_thread_state(), 'execution_authorized': False}
        elif a.cmd == 'claim-request':
            claimed = worker.runtime.store.claim_host_request(a.request_id, claimant=a.claimant)
            out = {'claimed': claimed is not None, 'request': claimed, 'execution_authorized': False}
        elif a.cmd == 'host-prompt':
            req = worker.runtime.store.get_host_request(a.request_id)
            if req is None:
                raise C05StateError(f'unknown request_id: {a.request_id}')
            print(render_host_prompt(req))
            return 0
        elif a.cmd == 'requeue-stale-claims':
            rq = worker.runtime.store.requeue_stale_claims(lease_timeout_ms=int(a.lease_timeout_s * 1000))
            out = {'requeued_count': len(rq), 'request_ids': [r['request_id'] for r in rq], 'requests': rq, 'execution_authorized': False}
        elif a.cmd == 'thread-status':
            out = {'shared_c05_thread': worker.runtime.store.get_c05_thread_state(), 'execution_authorized': False}
        elif a.cmd == 'set-thread':
            out = {
                'shared_c05_thread': worker.runtime.store.update_c05_thread_state(
                    thread_id=a.thread_id, agent_id=a.agent_id, agent_name=a.agent_name,
                    rotate_reason=a.rotate_reason, context_compact_after_turns=a.compact_after_turns,
                ),
                'execution_authorized': False,
            }
        elif a.cmd == 'submit-response':
            resp = json.loads(Path(a.response_file).read_text(encoding='utf-8'))
            host_meta = {'claimant': a.claimant, 'model': a.model, 'usage_source': 'unavailable_from_openbot_host'}
            out = worker.submit_host_response(a.request_id, resp, host_meta=host_meta, expected_claim_epoch=a.claim_epoch)
        else:
            raise ValueError(f'unknown command: {a.cmd}')
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    finally:
        worker.close()


if __name__ == '__main__':
    raise SystemExit(main())
