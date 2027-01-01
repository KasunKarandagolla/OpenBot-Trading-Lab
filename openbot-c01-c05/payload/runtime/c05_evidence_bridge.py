"""Thin Shared Market Evidence & C04->C05 Integration Bridge (OpenBot v1.3.2-dev).

Connects C05 WP1 typed specialist demands (`c05_basis`) and plan compilation
(`c05_schema` / `c05_engine`) to the v1.3.2 Shared Market Evidence Layer
(`basis_specialist`, `c03_acquisition`, `c04_economics`) WITHOUT modifying
any C05 WP1 core engine file.

Hard invariants:
- Zero live network calls; explicit fixture callbacks only.
- Reports health of the shared atomic `daily.json` + `daily.lock` ledger and
  `c05_reserve_http` protected allowance as C01-C04 (`caller_role='c05'`).
- Enforces the 3 evidence-need classes (`native_sufficient`,
  `specialist_enhanced`, `specialist_required`) with zero silent downgrade
  for `specialist_required`.
- Enforces strict non-resurrection for invalidated, expired, cancelled, or
  superseded plan revisions/episodes.
"""
from __future__ import annotations

import copy
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import basis_specialist as bs
import c03_acquisition as acq
import c04_economics as econ
import c04_handover as c04h
import c05_basis
import c05_replay
import c05_schema

EVIDENCE_NEED_CLASSES = ("native_sufficient", "specialist_enhanced", "specialist_required")

CAPABILITY_TO_BASIS_TOOL = {
    "basis.profile_poc": "orderflow_read",
    "basis.profile_vah": "orderflow_read",
    "basis.profile_val": "orderflow_read",
    "basis.flow_delta": "orderflow_read",
    "basis.flow_buy": "orderflow_read",
    "basis.flow_sell": "orderflow_read",
    "basis.footprint_level_delta": "orderflow_read",
    "basis.book_impact_bps": "orderbook_read",
    "basis.book_spread_bps": "orderbook_read",
    "basis.oi_quantity": "market_derivatives",
    "basis.funding_rate": "market_derivatives",
}

BOOK_CAPABILITIES = frozenset({"basis.book_impact_bps", "basis.book_spread_bps"})

TERMINAL_REASONS = frozenset({
    "invalidated",
    "expired",
    "cancelled",
    "superseded",
    "operational_cancel",
    "sequence_exhausted",
    "deferred",
})


def c05_basis_health(private_root: Any, settings: Optional[Dict[str, Any]] = None, *, now_s: Optional[float] = None) -> Dict[str, Any]:
    """Basis is permanently retired from active runtime dependencies (zero probes)."""
    return {
        "state": "retired",
        "status": "retired",
        "active": False,
        "probe_executed": False,
        "reason": "basis_permanently_excluded",
        "remaining_research": 0,
        "remaining_total": 0,
        "checked_ms": int((now_s if now_s is not None else time.time()) * 1000),
    }


def c05_demand_identity_key(demand_dict: Dict[str, Any], *, ttl_bucket: Optional[int] = None) -> str:
    """Canonical cross-component deduplication key via basis_specialist.operation_identity_key()."""
    cap = str(demand_dict.get("capability") or "")
    tool_name = CAPABILITY_TO_BASIS_TOOL.get(cap, cap)
    params = demand_dict.get("params") if isinstance(demand_dict.get("params"), dict) else {}
    window = params.get("window") if isinstance(params.get("window"), dict) else {}
    is_live = demand_dict.get("window_end_ms") is None
    return bs.operation_identity_key(
        venue=demand_dict.get("venue") or "binance",
        market=demand_dict.get("market") or "usdm_perpetual",
        symbol=demand_dict.get("symbol") or "",
        tool_name=tool_name,
        lane=window.get("lane"),
        start_ms=demand_dict.get("window_start_ms"),
        end_ms=demand_dict.get("window_end_ms"),
        bucket=params.get("bucket_size"),
        size=params.get("notional_quote"),
        side=params.get("side"),
        method_version=demand_dict.get("method_version") or c05_basis.METHOD,
        unit_convention=params.get("basis") or "quote",
        is_live_snapshot=is_live,
        ttl_bucket=ttl_bucket if is_live else None,
    )


def check_non_resurrection(
    plan_state: Optional[Dict[str, Any]],
    *,
    expected_plan_id: Optional[str] = None,
    expected_revision: Optional[int] = None,
    expected_episode: Optional[int] = None,
) -> Dict[str, Any]:
    """Reject responses targeting invalidated, expired, cancelled, or superseded plans/episodes."""
    if plan_state is None:
        return {"accepted": all(x is None for x in (expected_plan_id,expected_revision,expected_episode)), "reason": "missing_plan_state" if any(x is not None for x in (expected_plan_id,expected_revision,expected_episode)) else None}
    if not isinstance(plan_state, dict):
        return {"accepted": False, "reason": "invalid_plan_state"}
    if expected_plan_id is not None and plan_state.get("plan_id") != expected_plan_id:
        return {"accepted": False, "reason": "plan_id_mismatch"}
    if expected_revision is not None:
        if plan_state.get("plan_revision") != expected_revision:
            return {"accepted": False, "reason": "plan_revision_superseded"}
    if expected_episode is not None:
        if plan_state.get("episode") != expected_episode:
            return {"accepted": False, "reason": "episode_superseded"}
    if plan_state.get("phase") == "terminal":
        tr = plan_state.get("terminal_reason") or "terminal"
        return {"accepted": False, "reason": f"plan_terminal:{tr}"}
    if plan_state.get("terminal_reason") in TERMINAL_REASONS or plan_state.get("terminal_reason"):
        return {"accepted": False, "reason": f"plan_terminal:{plan_state.get('terminal_reason')}"}
    if plan_state.get("first_invalidation") is not None:
        return {"accepted": False, "reason": "plan_invalidated"}
    if plan_state.get("expired_at_ms") is not None:
        return {"accepted": False, "reason": "plan_expired"}
    if plan_state.get("cancelled") is True or plan_state.get("superseded") is True:
        return {"accepted": False, "reason": "plan_cancelled_or_superseded"}
    return {"accepted": True, "reason": None}


def accept_specialist_response(
    plan_state: Dict[str, Any],
    response: Any,
    *,
    expected_plan_id: Optional[str] = None,
    expected_revision: Optional[int] = None,
    expected_episode: Optional[int] = None,
) -> Dict[str, Any]:
    """Gate a late-arriving async specialist response against current C05 plan state."""
    guard = check_non_resurrection(
        plan_state,
        expected_plan_id=expected_plan_id,
        expected_revision=expected_revision,
        expected_episode=expected_episode,
    )
    if not guard["accepted"]:
        return {
            "accepted": False,
            "status": "rejected_non_resurrection",
            "reason": guard["reason"],
            "observation": None,
        }
    return {
        "accepted": True,
        "status": "accepted",
        "reason": None,
        "observation": response,
    }


def _decimal_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    d = Decimal(str(val)).normalize()
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _native_l2_fallback_for_book_demand(
    metric: Dict[str, Any],
    demand_dict: Dict[str, Any],
    now_ms: int,
    *,
    native_orderbook: Optional[Dict[str, Any]] = None,
    native_client: Any = None,
    operating_size_usd: Optional[float] = None,
    depth_limit: int = 500,
) -> Dict[str, Any]:
    """Qualified native /fapi/v1/depth fallback for live trigger-time liquidity checks."""
    cap = metric["capability"]
    sym = metric["symbol"]
    params = metric.get("params") or {}
    notional = float(params.get("notional_quote") or operating_size_usd or 100000.0)
    side = str(params.get("side") or "buy").lower()

    if native_orderbook is not None:
        event=native_orderbook.get("E",native_orderbook.get("T"))
        if (native_orderbook.get("symbol")!=sym or type(event) is not int or
            not 0<=now_ms-event<=metric.get("max_age_ms",5000)):
            return {"status":"unavailable","accepted":False,"reason":"fixture_book_identity_or_clock_unverified","fallback_used":False,"observation":None}
        l2 = econ.compute_native_l2_slippage(
            native_orderbook,
            sym,
            notionals_usd=[notional],
            operating_size_usd=notional,
            observed_ms=event,
        )
    else:
        return {
            "status": "unavailable",
            "accepted": False,
            "fallback_used": False,
            "reason": "native_l2_source_not_provided",
            "observation": None,
        }

    if l2.get("status") != "measured":
        return {
            "status": "unavailable",
            "accepted": False,
            "fallback_used": True,
            "reason": l2.get("reason") or "native_l2_unmeasured",
            "l2_result": l2,
            "observation": None,
        }

    live_observed_ms = l2.get("live_observed_ms")
    if cap == "basis.book_spread_bps":
        val = l2.get("spread_bps")
    else:
        tiers = l2.get("tiers") or []
        tier = tiers[0] if tiers else {}
        side_est = (l2.get("executionEstimate") or {}).get(side) or (tier.get(side) if isinstance(tier, dict) else None) or {}
        val = side_est.get("adverseSlippageBpsFromMid") if isinstance(side_est, dict) else None

    if val is None:
        return {
            "status": "unavailable",
            "accepted": False,
            "fallback_used": True,
            "reason": "native_l2_insufficient_depth",
            "l2_result": l2,
            "observation": None,
        }

    return {
        "status": "qualified_native_l2",
        "accepted": True,
        "fallback_used": True,
        "source_kind": "native_l2_depth",
        "provenance_non_equivalent": True,
        "live_observed_ms": live_observed_ms,
        "value": _decimal_str(round(float(val), 6)),
        "capability": cap,
        "symbol": sym,
        "l2_result": l2,
        "operation_key": c05_demand_identity_key(demand_dict),
    }


class C05EvidenceBridge:
    """Routes C05 typed demands through the shared v1.3.2 Market Evidence Layer.

    - Forces `caller_role='c05'` on `BasisRoute` so C05 shares `daily.json` +
      `daily.lock` and draws from `c05_reserve_http` when research quota is full.
    - Deduplicates via `basis_specialist.operation_identity_key()`.
    - Enforces `native_sufficient` / `specialist_enhanced` / `specialist_required`
      and strict non-resurrection.
    """

    def __init__(
        self,
        private_root: Any,
        run_id: str,
        settings: Optional[Dict[str, Any]] = None,
        *,
        opener: Any = None,
        ledger: Any = None,
        clock: Callable[[], float] = time.time,
        native_client: Any = None,
        ttl_bucket_ms: int = 5000,
    ):
        self.private_root = Path(private_root)
        self.run_id = str(run_id)
        self.settings = copy.deepcopy(settings or {})
        self.settings["caller_role"] = "c05"
        self.opener = opener
        self.ledger = ledger
        self.clock = clock
        self.native_client = native_client
        self.ttl_bucket_ms = max(1, int(ttl_bucket_ms))
        self._route: Optional[bs.BasisRoute] = None
        self._op_cache: Dict[str, Dict[str, Any]] = {}

    def health(self, *, now_s: Optional[float] = None) -> Dict[str, Any]:
        """Read-only Basis route health without network probes or secret exposure."""
        return c05_basis_health(
            self.private_root,
            self.settings,
            now_s=self.clock() if now_s is None else now_s,
        )

    def _get_route(self) -> bs.BasisRoute:
        raise RuntimeError("C05_LIVE_ROUTE_NOT_QUALIFIED")

    def _build_basis_args(self, demand_dict: Dict[str, Any]) -> Dict[str, Any]:
        params=dict(demand_dict.get("params") or {})
        args={"exchange":"binance","market":"futures","symbol":demand_dict["symbol"]}
        if params.get("notional_quote") is not None:args["notionalQuote"]=float(params["notional_quote"])
        # This is a diagnostic fixture descriptor, not a live provider converter.
        if demand_dict.get("window_start_ms") is not None:
            args["fixture_window"]=[demand_dict["window_start_ms"],demand_dict["window_end_ms"]]
        return args

    def fulfill_demand(
        self,
        metric: Dict[str, Any],
        now_ms: int,
        *,
        need_class: str = "specialist_enhanced",
        plan_state: Optional[Dict[str, Any]] = None,
        plan_state_provider: Optional[Callable[[], Dict[str, Any]]] = None,
        expected_plan_id: Optional[str] = None,
        expected_revision: Optional[int] = None,
        expected_episode: Optional[int] = None,
        native_orderbook: Optional[Dict[str, Any]] = None,
        operating_size_usd: Optional[float] = None,
        specialist_executor: Optional[Callable[[bs.BasisRoute, str, Dict[str, Any], str], Any]] = None,
    ) -> Dict[str, Any]:
        """Fulfill a typed C05 specialist metric demand through the shared layer."""
        if need_class not in EVIDENCE_NEED_CLASSES:
            raise ValueError(f"invalid evidence need class: {need_class!r}")

        # 1. Pre-dispatch non-resurrection check (spend zero HTTP if already terminal)
        current_state = plan_state_provider() if plan_state_provider is not None else plan_state
        pre_guard = check_non_resurrection(
            current_state,
            expected_plan_id=expected_plan_id,
            expected_revision=expected_revision,
            expected_episode=expected_episode,
        )
        if not pre_guard["accepted"]:
            return {
                "status": "rejected_non_resurrection",
                "accepted": False,
                "need_class": need_class,
                "reason": pre_guard["reason"],
                "http_spent": False,
                "fallback_used": False,
                "observation": None,
            }

        # 2. Canonical C05 typed demand
        dem = c05_basis.demand(metric, now_ms)
        if dem is None:
            return {
                "status": "unreachable_window",
                "accepted": False,
                "need_class": need_class,
                "reason": "demand_window_unreachable",
                "http_spent": False,
                "fallback_used": False,
                "observation": None,
            }

        cap = metric["capability"]
        tool_name = CAPABILITY_TO_BASIS_TOOL.get(cap, cap)
        ttl_bucket = now_ms // self.ttl_bucket_ms if dem["window_end_ms"] is None else None
        op_key = c05_demand_identity_key(dem, ttl_bucket=ttl_bucket)

        # 3. native_sufficient fast path for live book checks (zero Basis HTTP spend)
        if need_class == "native_sufficient" and cap in BOOK_CAPABILITIES:
            fb = _native_l2_fallback_for_book_demand(
                metric,
                dem,
                now_ms,
                native_orderbook=native_orderbook,
                native_client=self.native_client,
                operating_size_usd=operating_size_usd,
            )
            fb["need_class"] = need_class
            fb["http_spent"] = False
            fb["operation_key"] = op_key
            post=check_non_resurrection(plan_state_provider() if plan_state_provider else plan_state,expected_plan_id=expected_plan_id,expected_revision=expected_revision,expected_episode=expected_episode)
            if not post["accepted"]:return {"accepted":False,"status":"rejected_non_resurrection","reason":post["reason"],"observation":None}
            fb["production_routable"]=False
            return fb

        # 4. In-process cross-component operation dedup cache hit
        if op_key in self._op_cache:
            cached = copy.deepcopy(self._op_cache[op_key])
            cached["need_class"]=need_class
            post_state = plan_state_provider() if plan_state_provider is not None else plan_state
            post_guard = check_non_resurrection(
                post_state,
                expected_plan_id=expected_plan_id,
                expected_revision=expected_revision,
                expected_episode=expected_episode,
            )
            if not post_guard["accepted"]:
                return {
                    "status": "rejected_non_resurrection",
                    "accepted": False,
                    "need_class": need_class,
                    "reason": post_guard["reason"],
                    "http_spent": False,
                    "fallback_used": False,
                    "observation": None,
                }
            cached["cache_hit"] = True
            cached["http_spent"] = False
            return cached

        # 5. Route through shared BasisRoute (caller_role='c05', shared daily.json + daily.lock)
        basis_error: Optional[str] = None
        http_spent = False
        try:
            if specialist_executor is None:
                raise RuntimeError("C05_LIVE_ROUTE_NOT_QUALIFIED")
            # Injected fixture callbacks receive no live route, credentials or transport.
            raw_resp=specialist_executor(None,tool_name,self._build_basis_args(dem),op_key)
            if not isinstance(raw_resp,dict) or raw_resp.get("isError") is not False or not isinstance(raw_resp.get("items"),list) or not raw_resp["items"]:
                raise RuntimeError("C05_FIXTURE_RESPONSE_UNQUALIFIED")

            # 6. Post-response non-resurrection check (blocks late async resurrection!)
            post_state = plan_state_provider() if plan_state_provider is not None else plan_state
            post_guard = check_non_resurrection(
                post_state,
                expected_plan_id=expected_plan_id,
                expected_revision=expected_revision,
                expected_episode=expected_episode,
            )
            if not post_guard["accepted"]:
                return {
                    "status": "rejected_non_resurrection",
                    "accepted": False,
                    "need_class": need_class,
                    "reason": post_guard["reason"],
                    "http_spent": http_spent,
                    "fallback_used": False,
                    "operation_key": op_key,
                    "observation": None,
                }

            result = {
                "status": "qualified_fixture",
                "accepted": True,
                "need_class": need_class,
                "source_kind": "synthetic_fixture",
                "provenance_non_equivalent": True,
                "production_routable": False,
                "http_spent": http_spent,
                "cache_hit": False,
                "fallback_used": False,
                "operation_key": op_key,
                "demand": dem,
                "observation": raw_resp,
            }
            self._op_cache[op_key] = copy.deepcopy(result)
            return result
        except Exception as exc:
            basis_error = str(exc)

        # 7. Basis failed/unavailable: enforce strict evidence-need policy
        if need_class == "specialist_required":
            return {
                "status": "unresolved",
                "accepted": False,
                "need_class": need_class,
                "reason": f"specialist_required_unavailable:{basis_error}",
                "http_spent": http_spent,
                "fallback_used": False,
                "operation_key": op_key,
                "observation": None,
            }

        # specialist_enhanced or native_sufficient: allow qualified native /fapi/v1/depth ONLY for book checks
        if cap in BOOK_CAPABILITIES:
            fb = _native_l2_fallback_for_book_demand(
                metric,
                dem,
                now_ms,
                native_orderbook=native_orderbook,
                native_client=self.native_client,
                operating_size_usd=operating_size_usd,
            )
            fb["need_class"] = need_class
            fb["http_spent"] = http_spent
            fb["basis_error"] = basis_error
            fb["operation_key"] = op_key
            post=check_non_resurrection(plan_state_provider() if plan_state_provider else plan_state,expected_plan_id=expected_plan_id,expected_revision=expected_revision,expected_episode=expected_episode)
            if not post["accepted"]:return {"accepted":False,"status":"rejected_non_resurrection","reason":post["reason"],"observation":None}
            fb["production_routable"]=False
            return fb

        return {
            "status": "unavailable",
            "accepted": False,
            "need_class": need_class,
            "reason": f"basis_unavailable_no_native_equivalent:{basis_error}",
            "http_spent": http_spent,
            "fallback_used": False,
            "operation_key": op_key,
            "observation": None,
        }


def _extract_v132_metadata(dossier: Dict[str, Any], scenario: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate and preserve additive v1.3.2 metadata without mutating C05 core contracts."""
    ev_need = dossier.get("evidence_need")
    if ev_need is not None and ev_need not in EVIDENCE_NEED_CLASSES:
        raise ValueError(f"invalid v1.3.2 evidence_need on {dossier.get('opportunity_id')}: {ev_need!r}")

    wake_detail = dossier.get("wake_detail")
    if wake_detail is not None and not isinstance(wake_detail, dict):
        raise ValueError(f"invalid v1.3.2 wake_detail on {dossier.get('opportunity_id')}: expected dict")

    scen_ev_need = scenario.get("evidence_need") if isinstance(scenario, dict) else None
    if scen_ev_need is not None and scen_ev_need not in EVIDENCE_NEED_CLASSES:
        raise ValueError(f"invalid v1.3.2 scenario evidence_need: {scen_ev_need!r}")

    slippage_meta = None
    if isinstance(scenario, dict):
        slip = scenario.get("native_l2_slippage") or scenario.get("slippage_measurement")
        if isinstance(slip, dict):
            slippage_meta = {
                "status": slip.get("status"),
                "live_observed_ms": slip.get("live_observed_ms"),
                "source_kind": slip.get("source_kind") or "native_l2_depth",
            }
    if slippage_meta is None and isinstance(dossier.get("native_l2_slippage"), dict):
        slip = dossier["native_l2_slippage"]
        slippage_meta = {
            "status": slip.get("status"),
            "live_observed_ms": slip.get("live_observed_ms"),
            "source_kind": slip.get("source_kind") or "native_l2_depth",
        }

    return {
        "evidence_need": scen_ev_need or ev_need or "native_sufficient",
        "dossier_evidence_need": ev_need,
        "wake_detail": copy.deepcopy(wake_detail) if wake_detail is not None else None,
        "slippage_meta": slippage_meta,
    }


def _build_packet_from_in_memory(
    draft: Dict[str, Any],
    receipt: Dict[str, Any],
    opportunity: Dict[str, Any],
    scenario: Optional[Dict[str, Any]],
    receipt_row: Dict[str, Any],
    raw_hashes: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Construct a C05 offline source packet from an in-memory v1.3.2 C04 draft."""
    common = {k: draft[k] for k in ("source_run_id", "source_cutoff_ms", "decision_ms")}
    opp_id = opportunity["opportunity_id"]
    if scenario:
        source = {
            **common,
            "c04_run_id": draft["c04_run_id"],
            "opportunity_id": opp_id,
            "opportunity_revision": opportunity["revision"],
            "scenario_id": scenario["scenario_id"],
            "base_state_revision": draft["base_state_revision"],
            "bound_state_revision": None,
            "draft_sha256": c05_schema.c04_digest(draft),
            "receipt_sha256": c05_schema.c04_digest(receipt),
            "dossier_sha256": c05_schema.c04_digest(opportunity),
            "conditions_sha256": c05_schema._conditions_digest(opportunity, scenario),
            "source_handover_sha256": draft["source_handover_sha256"],
            "snapshot_sha256": None,
            "publication_sha256": None,
            "handles": [],
        }
    else:
        source = {
            **common,
            "bound_state_revision": None,
            "context_sha256": c05_schema.c04_digest(opportunity),
            "boundary_id": opp_id,
            "handles": [],
            "target_refs": [],
        }
    return copy.deepcopy({
        "schema": "openbot-c05-offline-source-v1",
        "mode": c05_schema.MODE,
        "source": source,
        "dossier": opportunity,
        "scenario": scenario,
        "receipt_row": receipt_row,
        "raw_hashes": raw_hashes or {},
        "asserted_handles": sorted(c05_schema.collect_dossier_handles(opportunity)),
        "owner_assumptions": None,
    })


def compile_c04_draft_to_c05_plans(
    draft_or_bundle_dir: Any,
    *,
    validation_receipt: Optional[Dict[str, Any]] = None,
    at_ms: Optional[int] = None,
    plan_builder: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Validate a v1.3.2 C04 draft (directory bundle or in-memory dict) and compile C05 plans.

    Preserves additive v1.3.2 metadata (`evidence_need`, `wake_detail`,
    `native_l2_slippage.live_observed_ms`) alongside verified C05 packets/plans
    without breaking C05 WP1 schemas or modifying C05 core modules.
    """
    builder = plan_builder or c05_replay.fixture_plan
    packets: List[Dict[str, Any]] = []

    if isinstance(draft_or_bundle_dir, (str, Path)):
        bundle = c05_schema.FixtureBundle(Path(draft_or_bundle_dir))
        draft = bundle.draft
        packets = list(bundle.packets())
    elif isinstance(draft_or_bundle_dir, dict):
        raise ValueError("Unpinned in-memory draft prohibited: supply verified offline bundle directory")
    else:
        raise TypeError("draft_or_bundle_dir must be a Path/str bundle directory or a C04 draft dict")

    eval_ms = int(draft["decision_ms"] if at_ms is None else at_ms)
    compiled: List[Dict[str, Any]] = []
    valid_count = 0
    invalid_count = 0

    for packet in packets:
        dossier = packet["dossier"]
        scenario = packet["scenario"]
        v132_meta = _extract_v132_metadata(dossier, scenario)
        c05_schema.verify_packet(packet)
        plan = builder(packet)
        v_receipt = c05_schema.validate_plan(plan, packet, eval_ms)
        if v_receipt.get("valid_shape"):
            valid_count += 1
        else:
            invalid_count += 1
        compiled.append({
            "opportunity_id": dossier["opportunity_id"],
            "scenario_id": scenario["scenario_id"] if scenario else None,
            "symbol": dossier["symbol"],
            "disposition": plan.get("disposition"),
            "kind": plan.get("kind"),
            "packet": packet,
            "plan": plan,
            "validation_receipt": v_receipt,
            "v132_metadata": v132_meta,
        })

    return {
        "schema": "openbot-c04-to-c05-bridge-compilation-v1",
        "mode":"offline_fixture","production_routable":False,
        "source_run_id": draft["source_run_id"],
        "c04_run_id": draft["c04_run_id"],
        "decision_ms": draft["decision_ms"],
        "evaluated_at_ms": eval_ms,
        "total_plans": len(compiled),
        "valid_count": valid_count,
        "invalid_count": invalid_count,
        "compiled": compiled,
    }
