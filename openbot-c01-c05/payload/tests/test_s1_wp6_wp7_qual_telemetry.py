"""Tests for Jackal Session 1 WP6 (4H Data Qualification & Chart Evidence Contract)
and WP7 (Lightweight Telemetry).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import analytical_microstructure as am
import c04_diagnostics as c04d
import collector_v4 as cv4
import diagnostic_spans as ds


# ---------------------------------------------------------------------------
# WP6: 4H Flow Qualification Classifier (Non-Authoritative Diagnostics)
# ---------------------------------------------------------------------------

def test_wp6_boot_rollover_full_minutes_keeps_unqualified_status():
    detail = cv4.classify_card_qualification(
        agg_quality="partial",
        partial_reasons=["degraded_row_quality", "flow_source_discontinuity"],
        expected_minutes=240,
        observed_minutes=240,
        shards_seen=[1],
        boots_seen=["boot-a", "boot-b"],
        cross_boot_overlap=False,
        windows_complete=True,
        minutes_complete=True,
        all_multipart_complete=True,
        unresolved_gap_count=0,
        grid=[7, 16, 1],
        truncated=False,
        agg_count=5163,
        off_tick_count=0,
        degraded_rows=[{"quality": "partial", "raw_quality": "partial", "quality_code": 4}],
    )
    assert detail["schema"] == cv4.QUALIFICATION_DETAIL_SCHEMA
    assert detail["is_fully_qualified"] is False
    assert detail["coverage_ratio"] == 1.0
    assert detail["missing_minutes"] == 0
    assert detail["single_boot_transition_only"] is True
    assert detail["full_minutes_despite_boot_rollover"] is True
    assert detail["degradation_category"] == "boot_rollover_full_minutes"
    assert detail["collector_root_cause_hint"] == "collector_boot_rollover_bucket_partial"
    assert detail["display_only_eligible"] is True
    assert detail["off_tick_rate"] == 0.0


@pytest.mark.parametrize("obs_min", [239, 238, 237])
def test_wp6_boot_rollover_partial_minutes_not_display_eligible(obs_min: int):
    detail = cv4.classify_card_qualification(
        agg_quality="partial",
        partial_reasons=["incomplete_minute_coverage", "degraded_row_quality", "flow_source_discontinuity"],
        expected_minutes=240,
        observed_minutes=obs_min,
        shards_seen=[0],
        boots_seen=["boot-a", "boot-b"],
        cross_boot_overlap=False,
        windows_complete=True,
        minutes_complete=False,
        all_multipart_complete=True,
        unresolved_gap_count=0,
        grid=[7, 16, 1],
        truncated=False,
        agg_count=1000,
        off_tick_count=4,
        degraded_rows=[{"quality": "partial", "raw_quality": "partial", "quality_code": 4}],
    )
    assert detail["is_fully_qualified"] is False
    assert detail["missing_minutes"] == 240 - obs_min
    assert detail["degradation_category"] == "boot_rollover_partial_minutes"
    assert detail["display_only_eligible"] is False
    assert detail["off_tick_count"] == 4
    assert detail["off_tick_rate"] == 0.004


@pytest.mark.parametrize(
    "agg_quality,partial_reasons,grid,gaps,truncated,expected_cat",
    [
        ("quarantined", ["quarantined_rows"], [7, 16, 1], 0, False, "quarantined"),
        ("partial", ["degraded_row_quality", "mixed_grids", "flow_source_discontinuity"], None, 0, False, "mixed_grids"),
        ("partial", ["truncated_result"], [7, 16, 1], 0, True, "truncated"),
        ("partial", ["unresolved_shard_gaps"], [7, 16, 1], 2, False, "gapped_or_incomplete"),
        ("partial", ["physical_partition_conflict"], [7, 16, 1], 0, False, "physical_partition_conflict"),
    ],
)
def test_wp6_legitimate_degradations_strictly_rejected(
    agg_quality: str,
    partial_reasons: list[str],
    grid: list[int] | None,
    gaps: int,
    truncated: bool,
    expected_cat: str,
):
    detail = cv4.classify_card_qualification(
        agg_quality=agg_quality,
        partial_reasons=partial_reasons,
        expected_minutes=240,
        observed_minutes=240,
        shards_seen=[1],
        boots_seen=["boot-a", "boot-b"],
        cross_boot_overlap=False,
        windows_complete=True,
        minutes_complete=True,
        all_multipart_complete=True,
        unresolved_gap_count=gaps,
        grid=grid,
        truncated=truncated,
        agg_count=100,
        off_tick_count=0,
        degraded_rows=[{"quality": "partial", "raw_quality": "partial"}],
    )
    assert detail["is_fully_qualified"] is False
    assert detail["display_only_eligible"] is False
    assert detail["degradation_category"] == expected_cat


def test_wp6_fully_qualified_card_classification():
    detail = cv4.classify_card_qualification(
        agg_quality="observed_contiguous_not_reconciled",
        partial_reasons=[],
        expected_minutes=240,
        observed_minutes=240,
        shards_seen=[0],
        boots_seen=["boot-a"],
        cross_boot_overlap=False,
        windows_complete=True,
        minutes_complete=True,
        all_multipart_complete=True,
        unresolved_gap_count=0,
        grid=[7, 16, 1],
        truncated=False,
        agg_count=5000,
        off_tick_count=0,
        degraded_rows=[],
    )
    assert detail["is_fully_qualified"] is True
    assert detail["degradation_category"] == "none"
    assert detail["collector_root_cause_hint"] is None
    assert detail["display_only_eligible"] is True


# ---------------------------------------------------------------------------
# WP6: Session 2 Chart-Evidence Contract & Fixture
# ---------------------------------------------------------------------------

def test_wp6_sample_chart_evidence_fixture_contract():
    fx = am.sample_chart_evidence_fixture("btcusdt")
    assert fx["schema"] == am.CHART_EVIDENCE_SCHEMA
    assert fx["symbol"] == "BTCUSDT"
    assert fx["read_only"] is True
    assert fx["execution_authorized"] is False
    assert fx["historical_resting_l2_reconstructed"] is False
    assert fx["fixture"] is True
    assert fx["production_routable"] is False

    assert fx["qualification"]["flow_qualified"] is True
    assert fx["qualification"]["profile_qualified"] is True

    assert fx["grid"] == {"price_scale": 1, "qty_scale": 3, "tick_units": 1, "consistent": True}
    assert fx["footprint"]["available"] is True
    assert fx["footprint"]["level_count"] == 4
    prices = [lv["price_units"] for lv in fx["footprint"]["levels"]]
    assert prices == sorted(prices)
    assert fx["footprint"]["levels"][0]["delta_units"] == 8000

    assert fx["volume_profile"]["available"] is True
    assert fx["volume_profile"]["poc_display"] == 95020.0
    assert fx["volume_profile"]["vah_display"] == 95030.0
    assert fx["volume_profile"]["val_display"] == 95010.0

    assert fx["vwap"]["available"] is True
    assert fx["vwap"]["source"] == "collector_v4_exact_integer_fraction"
    assert fx["vwap"]["vwap_price"] is not None

    assert fx["cvd_oi_freshness"]["cvd_points"] == 2
    assert fx["cvd_oi_freshness"]["oi_points"] == 1
    assert fx["cvd_oi_freshness"]["cvd_oi_alignment_skew_ms"] == 0

    caps = fx["session2_capabilities"]
    assert caps["can_render_footprint"] is True
    assert caps["can_render_volume_profile"] is True
    assert caps["can_render_vwap"] is True
    assert caps["can_render_cvd"] is True
    assert caps["can_render_oi"] is True
    assert caps["can_reconstruct_resting_l2"] is False


def test_wp6_chart_evidence_preserves_unqualified_and_no_fabrication():
    flow_card = {
        "symbol": "0GUSDT",
        "status": "insufficient",
        "quality": "partial",
        "expected_minutes": 240,
        "observed_minutes": 240,
        "grid": [7, 16, 1],
        "partial_reasons": ["degraded_row_quality", "flow_source_discontinuity"],
        "qualification_detail": {"degradation_category": "boot_rollover_full_minutes", "display_only_eligible": True},
    }
    contract = am.build_chart_evidence_contract("0GUSDT", flow_card=flow_card, profile_card=None)
    assert contract["qualification"]["flow_qualified"] is False
    assert contract["qualification"]["flow_disqualification"] is not None
    assert contract["qualification"]["flow_qualification_detail"]["degradation_category"] == "boot_rollover_full_minutes"
    assert contract["footprint"]["available"] is False
    assert contract["footprint"]["levels"] == []
    assert contract["volume_profile"]["available"] is False
    assert "profile_levels_unavailable" in contract["missing_inputs"]
    assert "profile_card_missing" in contract["missing_inputs"]


def test_wp6_chart_evidence_grid_mismatch_and_anchored_vwap():
    flow_card = {"symbol": "ETHUSDT", "status": "evaluated", "quality": "observed_contiguous_not_reconciled", "grid": [2, 3, 1]}
    prof_card = {
        "symbol": "ETHUSDT",
        "status": "evaluated",
        "quality": "observed_contiguous_not_reconciled",
        "grid": [1, 3, 1],
        "profile_available": True,
        "profile": {"poc": 30000, "vah": 30100, "val": 29900, "levels_raw": [(30000, 10, 5, 2)]},
    }
    vwap_series = {"status": "ok", "anchor_kind": "utc_day", "weighting": "quote_volume_weighted", "vwap": 3001.25, "points": [{"vwap": 3001.25}]}
    contract = am.build_chart_evidence_contract("ETHUSDT", flow_card=flow_card, profile_card=prof_card, vwap_series=vwap_series)
    assert contract["grid"] is None
    assert "grid_mismatch_between_flow_and_profile" in contract["missing_inputs"]
    assert contract["footprint"]["available"] is False
    assert contract["volume_profile"]["available"] is False
    assert contract["vwap"]["available"] is True
    assert contract["vwap"]["source"] == "anchored_session_vwap"
    assert contract["vwap"]["anchor_kind"] == "utc_day"


# ---------------------------------------------------------------------------
# WP7: Lightweight Telemetry (SpanRecorder, summarize_spans, C04 helper)
# ---------------------------------------------------------------------------

def test_wp7_span_utc_correlation_redaction_and_null_preservation(tmp_path: Path):
    out = tmp_path / "spans.jsonl"
    rec = ds.SpanRecorder(out, run_id="run-1", component="c04", correlation_id="corr-abc")
    with rec.span("tool_call", category="tool", capture_resources=True, meta={"api_key": "SECRET123", "nested": {"Authorization": "Bearer xyz"}, "safe": 42}) as sp:
        sp["estimated_bytes"] = 2048
        sp["measured_bytes"] = 512

    assert len(rec.records) == 1
    r = rec.records[0]
    assert r["correlation_id"] == "corr-abc"
    assert r["category"] == "tool"
    assert r["started_utc"].endswith("+00:00")
    assert r["ended_utc"].endswith("+00:00")
    assert r["elapsed_ms"] >= 0.0
    assert r["estimated_bytes"] == 2048
    assert r["measured_bytes"] == 512
    # Unavailable provider fields strictly remain None/null
    assert r["provider_model"] is None
    assert r["prompt_tokens"] is None
    assert r["completion_tokens"] is None
    assert r["cached_tokens"] is None
    assert r["reasoning_tokens"] is None
    assert r["provider_latency_ms"] is None
    # Sensitive keys redacted
    assert r["meta"]["api_key"] == "[REDACTED]"
    assert r["meta"]["nested"]["Authorization"] == "[REDACTED]"
    assert r["meta"]["safe"] == 42
    # JSONL contains no secret text
    raw = out.read_text(encoding="utf-8")
    assert "SECRET123" not in raw
    assert "Bearer xyz" not in raw


def test_wp7_interval_union_and_first_actionable_plan():
    spans = [
        {"component": "c04", "category": "tool", "stage": "c04", "phase": "read_a", "started_ms": 1000, "ended_ms": 4000, "elapsed_ms": 3000.0, "estimated_bytes": 1000, "outcome": "ok"},
        {"component": "c04", "category": "cache", "stage": "c04", "phase": "read_b", "started_ms": 2000, "ended_ms": 5000, "elapsed_ms": 3000.0, "measured_bytes": 250, "outcome": "ok"},
        {"component": "c04", "category": "host", "stage": "c04", "phase": "first_actionable_plan", "started_ms": 9000, "ended_ms": 10000, "elapsed_ms": 1000.0, "outcome": "ok"},
    ]
    s = ds.summarize_spans(spans, window_start_ms=0, window_end_ms=10000)
    assert s["sum_task_elapsed_ms"] == 7000.0
    assert s["merged_instrumented_wall_ms"] == 5000  # [1000,5000]=4000 + [9000,10000]=1000
    assert s["unattributed_external_wait_or_host_turn_ms"] == 5000
    assert s["first_actionable_plan_ms"] == 10000
    assert s["first_actionable_plan_offset_ms"] == 10000
    assert s["network_bytes"] == {
        "estimated_total": 1000,
        "measured_total": 250,
        "estimated_span_count": 1,
        "measured_span_count": 1,
    }
    assert all(v is None for v in s["provider_telemetry"].values())
    assert "NOT labeled as inference" in s["note"]
    assert set(s["by_category"].keys()) == {"cache", "host", "tool"}


def test_wp7_bounded_retention_and_file_cap(tmp_path: Path):
    out = tmp_path / "capped.jsonl"
    rec = ds.SpanRecorder(out, run_id="run-cap", max_records=5, max_file_bytes=400)
    for i in range(12):
        rec.record("step", started_ms=1000 + i * 10, ended_ms=1005 + i * 10, category="workspace")
    st = rec.stats()
    assert st["retained_records"] == 5
    assert st["dropped_records_count"] == 7
    assert st["file_bytes_cap_hits"] > 0


def test_wp7_c04_diagnostics_telemetry_preserves_hf2_nulls():
    llm_records = [
        {"model": None, "prompt_tokens": None, "completion_tokens": None, "cached_tokens": None, "reasoning_tokens": None, "latency_ms": 29767.0, "input_bytes": 23217, "output_bytes": 668, "usage_source": "unavailable_from_openbot_host"},
        {"model": None, "prompt_tokens": None, "completion_tokens": None, "cached_tokens": None, "reasoning_tokens": None, "latency_ms": 28235.0, "input_bytes": 12000, "output_bytes": 665, "usage_source": "unavailable_from_openbot_host"},
    ]
    spans = [
        {"component": "c04", "category": "workspace", "phase": "setup", "started_ms": 1000, "ended_ms": 3000, "outcome": "ok"},
    ]
    out = c04d.summarize_c04_telemetry(spans, llm_records=llm_records, window_start_ms=0, window_end_ms=10000)
    assert out["llm_record_count"] == 2
    assert out["provider_model"] is None
    assert out["prompt_tokens_total"] is None
    assert out["completion_tokens_total"] is None
    assert out["cached_tokens_total"] is None
    assert out["reasoning_tokens_total"] is None
    assert out["latency_ms_total"] == 58002.0
    assert out["input_bytes_total"] == 35217
    assert out["output_bytes_total"] == 1333
    assert out["unattributed_external_wait_or_host_turn_ms"] == 8000
    assert out["unattributed_label"] == "unattributed_external_wait_or_host_turn_not_inference"


def test_wp7_low_overhead_in_memory():
    rec = ds.SpanRecorder(run_id="perf", max_records=2000)
    t0 = time.monotonic()
    for i in range(1000):
        rec.record("op", started_ms=i, ended_ms=i + 1, category="tool")
    elapsed_s = time.monotonic() - t0
    assert elapsed_s < 1.0
    assert len(rec.records) == 1000
