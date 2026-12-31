"""Offline unit and regression tests for WP3 Bandwidth and Resource Accounting (Jackal Session 1)."""
from __future__ import annotations

import concurrent.futures
import sys
from pathlib import Path

import pytest

RUNTIME_DIR = Path(__file__).resolve().parents[1] / "runtime"
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import qualification_resources as qr
import shared_evidence as se

HF2_SOFT = qr.TEMP_HF2_SOFT_BYTES      # 220_000_000
HF2_HARD = qr.TEMP_HF2_HARD_BYTES      # 235_000_000
HF2_RESERVE = qr.TEMP_HF2_RESERVE_BYTES  # 15_000_000
BASE_MS = 1_798_727_693_726  # 2026-12-31T14:34:53.726Z (HF2 first degradation)


def _make_ledger(tmp_path: Path, name: str = "bw.sqlite3", **kwargs) -> se.DailyBandwidthLedger:
    return se.DailyBandwidthLedger(
        tmp_path / name,
        soft_bytes=kwargs.pop("soft_bytes", HF2_SOFT),
        hard_bytes=kwargs.pop("hard_bytes", HF2_HARD),
        core_reserve_bytes=kwargs.pop("core_reserve_bytes", HF2_RESERVE),
        **kwargs,
    )


def _seed_samples(ledger: se.DailyBandwidthLedger, producer: str, endpoint: str,
                  requested_bytes: int, actuals: list[int], start_ms: int) -> None:
    for idx, act in enumerate(actuals):
        res = ledger.reserve_budget(
            producer,
            requested_bytes,
            endpoint=endpoint,
            now_ms=start_ms + idx * 1_000,
            adaptive_estimate=False,
        )
        ledger.reconcile_reservation(
            res["reservation_id"],
            bytes_rx=act,
            bytes_tx=0,
            now_ms=start_ms + idx * 1_000 + 200,
            transport="ws" if producer == "c05_ws" else "rest",
            endpoint=endpoint,
        )


def test_adaptive_estimator_cold_start_and_hf2_endpoint_reduction(tmp_path: Path):
    ledger = _make_ledger(tmp_path)
    # Cold start (< min_samples=5): preserves exact caller bytes_est.
    for i, act in enumerate([384, 381, 384, 381]):
        r = ledger.reserve_budget("c05_rest", 524_441, endpoint="/fapi/v1/premiumIndex", now_ms=BASE_MS + i * 200)
        assert r["reserved_bytes"] == 524_441
        assert r["estimate_basis"] == "caller_requested_insufficient_samples"
        ledger.reconcile_reservation(r["reservation_id"], bytes_rx=act, bytes_tx=0, now_ms=BASE_MS + i * 200 + 100)

    # A failed response must NOT count toward the 5-sample warm threshold.
    rf = ledger.reserve_budget("c05_rest", 524_441, endpoint="/fapi/v1/premiumIndex", now_ms=BASE_MS + 800)
    assert rf["reserved_bytes"] == 524_441
    ledger.reconcile_reservation(rf["reservation_id"], bytes_rx=120, bytes_tx=0, failed=True, now_ms=BASE_MS + 850)

    # 5th successful sample warms the estimator on the following call.
    r4 = ledger.reserve_budget("c05_rest", 524_441, endpoint="/fapi/v1/premiumIndex", now_ms=BASE_MS + 900)
    assert r4["reserved_bytes"] == 524_441
    ledger.reconcile_reservation(r4["reservation_id"], bytes_rx=384, bytes_tx=0, now_ms=BASE_MS + 950)

    # Warmed (>= 5 successful samples): floor clamps tiny endpoint to 2,048 B instead of 524,441 B.
    r5 = ledger.reserve_budget("c05_rest", 524_441, endpoint="/fapi/v1/premiumIndex", now_ms=BASE_MS + 1_000)
    assert r5["estimate_basis"] == "adaptive_endpoint_measured"
    assert r5["requested_bytes"] == 524_441
    assert r5["reserved_bytes"] == se.ADAPTIVE_ESTIMATE_MIN_FLOOR_BYTES
    assert r5["reserved_bytes"] > 384 * 5  # conservative margin above max observed

    # Warm ws:market modeled on HF2 evidence (max=8,885 B).
    _seed_samples(ledger, "c05_ws", "ws:market", 524_288, [4_272, 5_340, 6_408, 7_698, 8_885], BASE_MS + 2_000)
    rw = ledger.reserve_budget("c05_ws", 524_288, endpoint="ws:market", now_ms=BASE_MS + 12_000)
    assert rw["estimate_basis"] == "adaptive_endpoint_measured"
    assert rw["reserved_bytes"] < 20_000  # >25x smaller than static 524,288 B
    assert rw["reserved_bytes"] >= int(8_885 * se.ADAPTIVE_ESTIMATE_SAFETY_MULTIPLIER)

    # Opt-out adaptive_estimate=False always uses caller bytes_est.
    roff = ledger.reserve_budget(
        "c05_ws", 524_288, endpoint="ws:market", now_ms=BASE_MS + 12_100, adaptive_estimate=False
    )
    assert roff["reserved_bytes"] == 524_288
    assert roff["estimate_basis"] == "caller_requested_disabled"


def test_adaptive_estimator_expands_on_overrun_and_caps_at_requested(tmp_path: Path):
    ledger = _make_ledger(tmp_path)
    _seed_samples(ledger, "collector", "/v4/pull", 497_297, [8_158, 9_500, 12_000, 18_000, 24_081], BASE_MS)

    # Normal warm estimate is conservatively bounded above 24,081 B.
    r_warm = ledger.reserve_budget("collector", 497_297, endpoint="/v4/pull", now_ms=BASE_MS + 10_000)
    assert r_warm["reserved_bytes"] < 100_000

    # Simulate tail spike exceeding reserved_bytes.
    rec = ledger.reconcile_reservation(
        r_warm["reservation_id"], bytes_rx=326_265, bytes_tx=0, now_ms=BASE_MS + 10_500
    )
    assert rec["overrun_bytes"] == 326_265 - r_warm["reserved_bytes"]
    assert rec["over_reserved_bytes"] == 0

    # Next reservation detects overrun and applies spike multiplier, capped at caller requested_bytes.
    r_after = ledger.reserve_budget("collector", 497_297, endpoint="/v4/pull", now_ms=BASE_MS + 11_000)
    assert r_after["estimate_basis"] == "adaptive_endpoint_measured_spike"
    assert r_after["reserved_bytes"] == 497_297


def test_concurrency_atomic_admission_respects_hf2_soft_and_hard_caps(tmp_path: Path):
    db_path = tmp_path / "concurrent.sqlite3"
    ledger = se.DailyBandwidthLedger(
        db_path, soft_bytes=HF2_SOFT, hard_bytes=HF2_HARD, core_reserve_bytes=HF2_RESERVE
    )
    # Seed 215 MB used so only 5 MB normal headroom remains.
    seed = ledger.reserve_budget("c05_rest", 215_000_000, now_ms=BASE_MS)
    ledger.reconcile_reservation(seed["reservation_id"], bytes_rx=215_000_000, bytes_tx=0, now_ms=BASE_MS + 100)

    def _attempt(i: int):
        led = se.DailyBandwidthLedger(
            db_path, soft_bytes=HF2_SOFT, hard_bytes=HF2_HARD, core_reserve_bytes=HF2_RESERVE
        )
        try:
            return led.reserve_budget("c05_rest", 1_000_000, priority="normal", now_ms=BASE_MS + 200)
        except se.BudgetRestrictedError:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_attempt, range(12)))

    admitted = [r for r in results if r is not None]
    assert len(admitted) == 5
    snap = ledger.budget_snapshot(now_ms=BASE_MS + 200)
    assert snap["projected_app_bytes_24h"] == HF2_SOFT
    assert snap["remaining_normal_bytes"] == 0
    assert snap["remaining_critical_bytes"] == HF2_RESERVE
    assert snap["wire_cap_compliance_proven_by_app_payload"] is False


def test_large_partial_failed_cancellation_and_idempotent_reconcile(tmp_path: Path):
    ledger = _make_ledger(tmp_path)

    # Large response below hard limit settles cleanly and reports over-reservation.
    r_large = ledger.reserve_budget("collector", 2_000_000, endpoint="/v4/pull", now_ms=BASE_MS)
    rec_large = ledger.reconcile_reservation(
        r_large["reservation_id"], bytes_rx=1_500_000, bytes_tx=10_000, now_ms=BASE_MS + 50
    )
    assert rec_large["actual_bytes"] == 1_510_000
    assert rec_large["over_reserved_bytes"] == 490_000
    assert rec_large["overrun_bytes"] == 0
    assert rec_large["estimate_ratio"] == pytest.approx(2_000_000 / 1_510_000, rel=1e-3)

    # Duplicate reconcile is idempotent.
    rec_dup = ledger.reconcile_reservation(
        r_large["reservation_id"], bytes_rx=999_999, bytes_tx=0, now_ms=BASE_MS + 60
    )
    assert rec_dup["status"] == "already_reconciled"

    # Failed partial response tracks failed_bytes separately.
    r_fail = ledger.reserve_budget("c05_rest", 524_288, endpoint="/fapi/v1/depth", now_ms=BASE_MS + 100)
    rec_fail = ledger.reconcile_reservation(
        r_fail["reservation_id"], bytes_rx=1_200, bytes_tx=180, failed=True, error_kind="http_502", now_ms=BASE_MS + 150
    )
    assert rec_fail["failed_bytes"] == 1_380
    assert rec_fail["actual_bytes"] == 1_380

    # Cancellation (release_only=True) frees full reservation without charging events.
    r_cancel = ledger.reserve_budget("c05_ws", 524_288, endpoint="ws:market", now_ms=BASE_MS + 200)
    rec_cancel = ledger.reconcile_reservation(
        r_cancel["reservation_id"], release_only=True, now_ms=BASE_MS + 250
    )
    assert rec_cancel["status"] == "released"
    assert rec_cancel["actual_bytes"] == 0

    snap = ledger.budget_snapshot(now_ms=BASE_MS + 300)
    assert snap["active_inflight_count"] == 0
    assert snap["failed_bytes_24h"] == 1_380
    assert snap["native_local_bytes_24h"] == 1_380  # collector excluded from native_local_bytes_24h


def test_stale_reservation_expiry_recovery_and_late_reconcile(tmp_path: Path):
    ledger = _make_ledger(tmp_path)
    leaked = ledger.reserve_budget(
        "c05_ws", HF2_SOFT - 100_000, endpoint="ws:market", now_ms=BASE_MS, ttl_ms=5_000
    )
    # Before expiry, normal request is denied.
    with pytest.raises(se.BudgetRestrictedError):
        ledger.reserve_budget("c05_rest", 200_000, endpoint="/fapi/v1/depth", now_ms=BASE_MS + 4_000)

    # After expiry, reservation is automatically reclaimed.
    recovered = ledger.reserve_budget(
        "c05_rest", 200_000, endpoint="/fapi/v1/depth", now_ms=BASE_MS + 6_000
    )
    assert recovered["reclaimed_expired_count"] == 1
    snap = ledger.budget_snapshot(now_ms=BASE_MS + 6_100)
    assert snap["expired_reservations_24h"] == 1

    # Late reconcile on the expired reservation still records actual measured bytes cleanly.
    late = ledger.reconcile_reservation(
        leaked["reservation_id"], bytes_rx=5_340, bytes_tx=0, now_ms=BASE_MS + 6_200, transport="ws"
    )
    assert late["status"] == "reconciled"
    assert late["actual_bytes"] == 5_340
    snap2 = ledger.budget_snapshot(now_ms=BASE_MS + 6_300)
    assert snap2["native_local_bytes_24h"] == 5_340


def test_rolling_24h_window_rollover_and_restart_persistence(tmp_path: Path):
    db_path = tmp_path / "rollover.sqlite3"
    ledger = se.DailyBandwidthLedger(
        db_path, soft_bytes=HF2_SOFT, hard_bytes=HF2_HARD, core_reserve_bytes=HF2_RESERVE
    )
    _seed_samples(ledger, "c05_ws", "ws:market", 524_288, [6_000, 6_200, 6_400], BASE_MS)
    big = ledger.reserve_budget("c05_rest", 219_900_000, now_ms=BASE_MS + 5_000)
    ledger.reconcile_reservation(big["reservation_id"], bytes_rx=219_900_000, bytes_tx=0, now_ms=BASE_MS + 5_100)

    # Reopen (restart simulation): state persists and normal headroom remains tight.
    reopened = se.DailyBandwidthLedger(
        db_path, soft_bytes=HF2_SOFT, hard_bytes=HF2_HARD, core_reserve_bytes=HF2_RESERVE
    )
    snap_before = reopened.budget_snapshot(now_ms=BASE_MS + 10_000)
    assert snap_before["measured_app_payload_bytes_24h"] == 219_918_600
    assert snap_before["over_reservation_ratio_24h"] is not None

    # After rolling 24h window elapses, old bytes and old adaptive samples expire cleanly.
    after_24h = BASE_MS + se.DAY_MS + 20_000
    snap_after = reopened.budget_snapshot(now_ms=after_24h)
    assert snap_after["measured_app_payload_bytes_24h"] == 0
    assert snap_after["remaining_normal_bytes"] == HF2_SOFT
    assert snap_after["remaining_critical_bytes"] == HF2_HARD
    r_cold = reopened.reserve_budget("c05_ws", 524_288, endpoint="ws:market", now_ms=after_24h)
    assert r_cold["estimate_basis"] == "caller_requested_insufficient_samples"


def test_hf2_protected_15mb_reserve_and_hard_limit_enforcement(tmp_path: Path):
    ledger = _make_ledger(tmp_path)
    # Spend exactly 220 MB (soft limit).
    r0 = ledger.reserve_budget("c05_rest", HF2_SOFT, now_ms=BASE_MS)
    ledger.reconcile_reservation(r0["reservation_id"], bytes_rx=HF2_SOFT, bytes_tx=0, now_ms=BASE_MS + 10)

    # Normal denied at 220 MB.
    with pytest.raises(se.BudgetRestrictedError) as exc_norm:
        ledger.reserve_budget("c05_rest", 1_024, priority="normal", now_ms=BASE_MS + 20)
    assert exc_norm.value.reason == "soft_budget_exceeded"

    # Critical and emergency admitted inside the protected 15 MB reserve (220..235 MB).
    rc = ledger.reserve_budget("c05_rest", 10_000_000, priority="critical", now_ms=BASE_MS + 30)
    ledger.reconcile_reservation(rc["reservation_id"], bytes_rx=10_000_000, bytes_tx=0, now_ms=BASE_MS + 40)
    re_ = ledger.reserve_budget("c05_rest", 5_000_000, priority="emergency", now_ms=BASE_MS + 50)
    ledger.reconcile_reservation(re_["reservation_id"], bytes_rx=5_000_000, bytes_tx=0, now_ms=BASE_MS + 60)

    # Hard cap 235 MB blocks even emergency traffic.
    with pytest.raises(se.BudgetRestrictedError) as exc_hard:
        ledger.reserve_budget("c05_rest", 1_024, priority="emergency", now_ms=BASE_MS + 70)
    assert exc_hard.value.reason == "hard_budget_exceeded"


def test_qualification_resources_hf2_temporary_limits_and_validation():
    start_ms = BASE_MS - 3_600_000
    end_ms = BASE_MS + 3_600_000
    # At HF2 combined rolling ~184.6 MB, observation continues under 220/235/15 MB policy.
    res_ok = qr.assess_observation(
        now_ms=BASE_MS,
        start_ms=start_ms,
        end_ms=end_ms,
        rolling_summary={"measured_payload_bytes": 184_625_201},
        measure_payload=lambda s, e: 1_000_000 if s >= start_ms else 0,
        accounting_usable=True,
        open_positions=False,
        work_in_flight=False,
        mobile_limit_bytes=HF2_HARD,
        payload_ceiling_bytes=HF2_SOFT,
    )
    assert res_ok["action"] == "continue_observation"
    assert res_ok["mobile_limit_bytes"] == HF2_HARD
    assert res_ok["payload_ceiling_bytes"] == HF2_SOFT
    assert res_ok["unmeasured_traffic_reserve_bytes"] == HF2_RESERVE
    assert res_ok["payload_headroom_to_reserve_bytes"] == HF2_SOFT - 184_625_201

    # At 220 MB, reserve triggers and preserves open positions.
    res_rsv = qr.assess_observation(
        now_ms=BASE_MS,
        start_ms=start_ms,
        end_ms=end_ms,
        rolling_summary={"measured_payload_bytes": HF2_SOFT},
        measure_payload=lambda s, e: 0,
        accounting_usable=True,
        open_positions=True,
        work_in_flight=False,
        mobile_limit_bytes=HF2_HARD,
        payload_ceiling_bytes=HF2_SOFT,
    )
    assert res_rsv["reason"] == "unmeasured_traffic_reserve_reached"
    assert res_rsv["action"] == "preserve_protection_and_in_flight"

    # Invalid bounds raise ValueError.
    with pytest.raises(ValueError):
        qr.assess_observation(
            now_ms=BASE_MS,
            start_ms=start_ms,
            end_ms=end_ms,
            rolling_summary={"measured_payload_bytes": 0},
            measure_payload=lambda s, e: 0,
            accounting_usable=True,
            open_positions=False,
            work_in_flight=False,
            mobile_limit_bytes=HF2_SOFT,
            payload_ceiling_bytes=HF2_HARD,
        )
