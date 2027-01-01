"""Adversarial end-to-end verification suite for Jackal Final Integrated Intelligence (1.4.0-rc7-dev14-c2.2-g2-r1).

Covers WP1 (causal structural primitives & on-demand views), WP2 (3-valued query_market_structure,
ordered sequences, 32-hex ResultStore handles, MCP dispatch), and WP3 (C01->C02 pre-SQLite index,
C03 pre-dossier triage & automatic structural dossier, C04 frozen_structure & deterministic temporal
feasibility, and structural_index_enabled=False compatibility).
"""
from __future__ import annotations

import json
import re
import sqlite3
import tempfile
from pathlib import Path

import pytest

import c03_mcp
import c03_research
import c04_economics
import c04_frozen
import c04_tool_schema
import structural_evidence as se


def _make_bars(specs, *, start_ms=1_700_006_400_000, step_ms=3_600_000):
    """Build contiguous closed OHLCV bar dicts from (o, h, l, c, qv) tuples."""
    rows = []
    for i, (o, h, l, c, qv) in enumerate(specs):
        t = start_ms + i * step_ms
        ct = t + step_ms - 1
        rows.append({
            "t": t, "ct": ct,
            "o": float(o), "h": float(h), "l": float(l), "c": float(c),
            "v": float(qv) / max(float(c), 1e-9), "qv": float(qv),
            "tb": 0.5 * float(qv) / max(float(c), 1e-9), "tq": 0.5 * float(qv),
        })
    return rows


# ---------------------------------------------------------------------------
# WP1: Exact synthetic vectors, causality, prefix invariance & origin grouping
# ---------------------------------------------------------------------------

def test_wp1_fvg_bullish_bearish_lifecycle_and_strict_causality():
    # Bar 0: h=100, Bar 1: impulse up, Bar 2: l=105 -> Bullish FVG [100, 105] formed at bar 2
    # Bar 3: l=104 (partially_traversed), Bar 4: l=99, c=101 (fully_traversed, not closed through)
    # Bar 5: c=98 (closed_through), Bar 6: c=97 (post_close_through_retained=1)
    specs = [
        (98, 100, 97, 99, 1000),
        (99, 106, 99, 105.5, 3000),
        (105.5, 108, 105, 107, 1500),
        (107, 107.5, 104, 106, 1200),
        (106, 106, 99, 101, 2000),
        (101, 102, 97.5, 98, 2500),
        (98, 99, 96, 97, 1800),
    ]
    rows = _make_bars(specs)

    # Prefix cut at bar 2: FVG MUST be untouched (zero look-ahead from bars 3..6)
    res_at_2 = se.compute_symbol_lane_structure(rows, symbol="SYNUSDT", lane="1h", cutoff_ms=rows[2]["ct"])
    fvgs_2 = res_at_2["fvgs"]["active_below"] + res_at_2["fvgs"]["active_above"] + res_at_2["fvgs"]["active_containing"]
    assert len(fvgs_2) == 1
    g2 = fvgs_2[0]
    assert g2["direction"] == "up"
    assert g2["price_low"] == 100.0 and g2["price_high"] == 105.0
    assert g2["state"] == "untouched"
    assert g2["mitigation_fraction"] == 0.0
    assert g2["formed_ms"] == rows[2]["ct"]
    assert g2["confirmed_ms"] == rows[2]["ct"]
    assert g2["origin_event_id"] == se.make_origin_event_id("futures", "SYNUSDT", "1h", rows[1]["ct"])

    # Prefix cut at bar 3: partially_traversed (105 -> 104 = 20%)
    res_at_3 = se.compute_symbol_lane_structure(rows, symbol="SYNUSDT", lane="1h", cutoff_ms=rows[3]["ct"])
    g3 = (res_at_3["fvgs"]["active_below"] + res_at_3["fvgs"]["active_containing"])[0]
    assert g3["state"] == "partially_traversed"
    assert abs(g3["mitigation_fraction"] - 0.2) < 1e-6

    # Prefix cut at bar 4: fully_traversed (l=99 <= 100, but close=101 >= 100)
    res_at_4 = se.compute_symbol_lane_structure(rows, symbol="SYNUSDT", lane="1h", cutoff_ms=rows[4]["ct"])
    assert res_at_4["fvgs"]["active_count"] == 0
    assert len(res_at_4["fvgs"]["recent_closed_through"]) == 0

    # Prefix cut at bar 6: closed_through at bar 5 + 1 retained bar
    res_at_6 = se.compute_symbol_lane_structure(rows, symbol="SYNUSDT", lane="1h", cutoff_ms=rows[6]["ct"])
    ct = res_at_6["fvgs"]["recent_closed_through"]
    assert len(ct) == 1
    assert ct[0]["state"] == "closed_through"
    assert ct[0]["closed_through_ms"] == rows[5]["ct"]
    assert ct[0]["post_close_through_retained_bars"] == 1

    # On-demand iFVG derives directly from closed-through gap
    ifvg = se.derive_ifvg_context(res_at_6["fvgs"])
    assert ifvg["count"] == 1
    assert ifvg["candidates"][0]["inverse_side"] == "down"


def test_wp1_swings_right_confirmation_delay_single_fire_break_and_origin_namespace():
    # Construct clear k=2 swing high at bar 2 (h=110), confirmed only at bar 4 (ct[4])
    # Bar 5 closes at 112 -> first closed break! Bar 6 closes at 115 -> must NOT double-count break!
    specs = [
        (100, 102, 99, 101, 1000),
        (101, 105, 100, 104, 1000),
        (104, 110, 103, 108, 2000),  # swing high candidate
        (108, 108.5, 102, 103, 1000),
        (103, 106, 101, 105, 1000),  # confirms bar 2 swing high at k=2
        (105, 113, 104, 112, 3000),  # closed break above 110
        (112, 116, 111, 115, 2500),  # subsequent close above 110 (must not double-fire)
    ]
    rows = _make_bars(specs)

    # At bar 3, k=2 swing high at bar 2 is NOT confirmed yet!
    r3 = se.compute_symbol_lane_structure(rows, symbol="AAAUSDT", lane="1h", cutoff_ms=rows[3]["ct"], swing_k=2)
    assert r3["swings"]["summary"]["count"] == 0

    # At bar 4, swing high IS confirmed with confirmed_ms == rows[4]["ct"]
    r4 = se.compute_symbol_lane_structure(rows, symbol="AAAUSDT", lane="1h", cutoff_ms=rows[4]["ct"], swing_k=2, input_available_ms=rows[4]["ct"] + 5000)
    assert r4["swings"]["summary"]["count"] == 1
    sw = r4["swings"]["recent"][0]
    assert sw["formed_ms"] == rows[2]["ct"]
    assert sw["confirmed_ms"] == rows[4]["ct"]
    assert sw["available_ms"] == rows[4]["ct"] + 5000  # availability never precedes input arrival

    # At bar 6, exactly ONE closed break up (never double-counted on bar 6)
    r6_a = se.compute_symbol_lane_structure(rows, symbol="AAAUSDT", lane="1h", cutoff_ms=rows[6]["ct"], swing_k=2)
    r6_b = se.compute_symbol_lane_structure(rows, symbol="BBBUSDT", lane="1h", cutoff_ms=rows[6]["ct"], swing_k=2)
    breaks_a = r6_a["breaks"]["recent_closed_breaks"]
    assert len(breaks_a) == 1
    assert breaks_a[0]["direction"] == "up"
    assert breaks_a[0]["formed_ms"] == rows[5]["ct"]
    # Cross-symbol origin_event_id namespacing: same timestamp, distinct symbols -> distinct IDs
    assert breaks_a[0]["origin_event_id"] != r6_b["breaks"]["recent_closed_breaks"][0]["origin_event_id"]
    assert "AAAUSDT" in breaks_a[0]["origin_event_id"]
    assert "BBBUSDT" in r6_b["breaks"]["recent_closed_breaks"][0]["origin_event_id"]

    # On-demand OB origin slice & dealing range & breaker context
    ob = se.derive_ob_origin_geometry(rows, origin_bar_close_ms=rows[5]["ct"], cutoff_ms=rows[6]["ct"], lookback_bars=2)
    assert ob["status"] == "ok" and len(ob["preceding_candles"]) == 2
    dr = se.derive_dealing_range_position(105.0, 100.0, 110.0)
    assert dr["status"] == "ok" and dr["zone"] == "equilibrium" and dr["relative_position"] == 0.5
    brk = se.derive_breaker_context(r6_a["breaks"])
    assert brk["count"] == 1


# ---------------------------------------------------------------------------
# WP2: Three-valued query_market_structure, denominators & ordered sequences
# ---------------------------------------------------------------------------

def test_wp2_three_valued_query_unknown_never_false_and_pagination():
    # Build 3 symbols: SYM_MATCH (has break up), SYM_NONMATCH (break down), SYM_UNKNOWN (no bars)
    up_specs = [(100 + i * 0.2, 101 + i * 0.2, 99 + i * 0.2, 100.5 + i * 0.2, 1000) for i in range(40)]
    # Add a clear swing high then break up
    up_specs[20] = (105, 115, 104, 106, 2000)
    up_specs[38] = (108, 118, 107, 117, 5000)
    up_specs[39] = (117, 119, 116, 118, 4000)

    dn_specs = [(200 - i * 0.2, 201 - i * 0.2, 199 - i * 0.2, 199.5 - i * 0.2, 1000) for i in range(40)]
    dn_specs[20] = (195, 196, 185, 194, 2000)
    dn_specs[38] = (190, 191, 180, 181, 5000)
    dn_specs[39] = (181, 182, 179, 180, 4000)

    rows_up = _make_bars(up_specs)
    rows_dn = _make_bars(dn_specs)
    cutoff = rows_up[-1]["ct"]

    idx = se.build_structural_index(
        {"SYM_UP": {"1h": rows_up}, "SYM_DN": {"1h": rows_dn}, "SYM_MISSING": {"1h": []}},
        cutoff_ms=cutoff,
        lanes=("1h",),
        input_available_ms=cutoff,
    )

    q = se.query_market_structure(
        idx,
        lanes=["1h"],
        filters=[{"field": "latest_break_dir", "op": "eq", "value": "up"}],
        limit=1,
    )
    den = q["denominators"]
    assert den["total"] == 3
    assert den["matched"] == 1
    assert den["non_matched"] == 1
    assert den["unknown"] == 1
    assert den["evaluated"] == den["matched"] + den["non_matched"]
    assert den["total"] == den["evaluated"] + den["unknown"]
    assert q["rows"][0]["symbol"] == "SYM_UP"

    # Missing enrichment field must evaluate to Unknown, NOT Non-match
    q_oi = se.query_market_structure(
        idx,
        lanes=["1h"],
        filters=[{"field": "oi_change_pct", "op": "gt", "value": 1.0}],
        enrichment_by_symbol={"SYM_UP": {"oi_change_pct": 2.5}, "SYM_DN": {"oi_change_pct": None}},
    )
    assert q_oi["denominators"]["matched"] == 1
    assert q_oi["denominators"]["non_matched"] == 0
    assert q_oi["denominators"]["unknown"] == 2


# ---------------------------------------------------------------------------
# WP3: Deterministic C04 temporal feasibility & MCP + C04 schema integration
# ---------------------------------------------------------------------------

def test_wp3_c04_deterministic_temporal_feasibility():
    # Decision at 10:05 UTC on 15m lane; next 15m close is 10:14:59.999, 2nd close is 10:29:59.999
    base_hour = (1_700_000_000_000 // 3_600_000) * 3_600_000
    decision_ms = base_hour + 5 * 60_000  # :05

    # Impossible: requires 2 closed 15m bars (earliest :29:59.999), expiry at :20:00
    imp = se.evaluate_temporal_feasibility(
        decision_ms=decision_ms,
        expiry_ms=base_hour + 20 * 60_000,
        pending_closed_bars=2,
        lane="15m",
    )
    assert imp["feasible"] is False
    assert imp["reason"] == "mathematically_impossible_before_expiry"

    # Feasible: expiry at :35:00
    ok = se.evaluate_temporal_feasibility(
        decision_ms=decision_ms,
        expiry_ms=base_hour + 35 * 60_000,
        pending_closed_bars=2,
        lane="15m",
    )
    assert ok["feasible"] is True

    # Verify evaluate_scenarios_batch surfaces deterministic rejection without touching normal economics
    batch = c04_economics.evaluate_scenarios_batch([{
        "id": "sc_impossible",
        "symbol": "BTCUSDT",
        "direction": "long",
        "entry_low": 100.0,
        "entry_high": 100.5,
        "invalidation": 98.0,
        "target_1": 104.0,
        "target_2": 108.0,
        "max_dollar_risk_usd": 100.0,
        "decision_ms": decision_ms,
        "expiry_ms": base_hour + 20 * 60_000,
        "pending_closed_bars": 2,
        "lane": "15m",
    }])
    assert batch["ok_count"] == 1
    item = batch["results"][0]
    assert item["temporal_feasible"] is False
    assert item["rejected_mathematically_impossible"] is True


def test_wp3_mcp_and_c04_schema_registration_and_disable_flag():
    # Verify query_market_structure is advertised by c03_mcp
    names = {t["name"] for t in c03_mcp.advertised_tools()}
    assert "query_market_structure" in names

    # Verify frozen_structure is in C04 allowlist schema
    assert "frozen_structure" in c04_tool_schema.SCHEMAS
    sc = c04_tool_schema.schema_for("frozen_structure")
    assert "symbol" in sc["required"]

    # Verify C03 Research with structural_index_enabled=False cleanly disables without error
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        kl_dir = td_p / "klines"
        kl_dir.mkdir()
        base_specs = [(100 + i * 0.5, 102 + i * 0.5, 99 + i * 0.5, 101 + i * 0.5, 1000) for i in range(40)]
        rows_1h = _make_bars(base_specs, step_ms=3_600_000)
        cutoff = rows_1h[-1]["ct"]
        rows_4h = _make_bars(base_specs, start_ms=cutoff + 1 - 40 * 14_400_000, step_ms=14_400_000)
        rows_15m = _make_bars(base_specs, start_ms=cutoff + 1 - 40 * 900_000, step_ms=900_000)
        import comp01_core as core
        import c03_evidence as ev_mod
        core.save_klines_csv(str(kl_dir / "klines_BTCUSDT_1h.csv"), rows_1h)
        core.save_klines_csv(str(kl_dir / "klines_BTCUSDT_4h.csv"), rows_4h)
        core.save_klines_csv(str(kl_dir / "klines_BTCUSDT_15m.csv"), rows_15m)
        man_p = td_p / "manifest.json"
        ev_mod.prepare_manifest(str(kl_dir), ["BTCUSDT"], cutoff, str(man_p))

        # Enabled path: real 32-hex ResultStore handle, cache hit, automatic structural_context in dossier
        out_on = td_p / "out_on"
        r_on = c03_research.Research({"manifest": str(man_p), "output_dir": str(out_on), "structural_index_enabled": True})
        try:
            q1 = r_on.query_market_structure(lanes=["1h"], limit=5)
            assert q1["status"] == "ok"
            assert re.fullmatch(r"[0-9a-f]{32}", q1["handle"])
            assert q1["cache_hit"] is False
            # Second identical call hits normalized query cache
            q2 = r_on.query_market_structure(lanes=["1h"], limit=5)
            assert q2["cache_hit"] is True
            assert q2["handle"] == q1["handle"]
            # Real MCP dispatch path
            mcp_res = c03_mcp.dispatch(r_on, {"method": "tools/call", "params": {"name": "query_market_structure", "arguments": {"lanes": ["1h"], "limit": 5}}})
            assert not mcp_res.get("isError")
            # Pre-dossier triage + automatic structural_context in candidate_dossier
            r_on.comparative_triage([{"symbol": "BTCUSDT", "lane": "1h"}])
            dos = r_on.candidate_dossier("BTCUSDT", lane="1h")
            assert dos["dossier"]["pre_dossier_triage_recorded"] is True
            assert "structural_context" in dos["dossier"]
            assert dos["dossier"]["structural_context"]["symbol"] == "BTCUSDT"
        finally:
            r_on.close()

        # Disabled flag path: cleanly returns disabled without requiring structural artifacts
        out_off = td_p / "out_off"
        r_off = c03_research.Research({"manifest": str(man_p), "output_dir": str(out_off), "structural_index_enabled": False})
        try:
            q_off = r_off.query_market_structure(lanes=["1h"])
            assert q_off["status"] == "disabled"
            dos_off = r_off.candidate_dossier("BTCUSDT", lane="1h")
            assert "structural_context" not in dos_off["dossier"]
        finally:
            r_off.close()
